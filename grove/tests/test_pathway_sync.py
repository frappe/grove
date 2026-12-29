# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""What Grove pushes to a proxy. Pure — the docs are mocked, no site.

Every field here is read by something that cannot be changed in the same deploy: the Go agent
unmarshals it, and it lives in its own repo on a box that is updated separately. So the shape is
asserted rather than assumed. The contract is plan_agent_state_sync.md at the repo root.
"""

import unittest
import unittest.mock
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

import frappe

import grove
from grove import access
from grove.pathway import projection, routes, run, snapshot
from grove.pathway.run import Target, Unit
from grove.serving.vllm import VllmEngine
from grove.tests.model_rows import modality_rows, model_row, reasoning_effort_rows


def replica(name, model="qwen3-35b", server="INF-1", status="Active", max_num_seqs=0, model_deployment=None):
	return frappe._dict(
		name=name,
		model=model,
		model_key=model,
		engine_url=f"https://10.0.0.9/e/{name.lower()}",
		status=status,
		inference_server=server,
		max_num_seqs=max_num_seqs,
		model_deployment=model_deployment,
	)


def deployment(name="qwen3-35b-ap-south-1", max_num_seqs=0, engine_image=None):
	return frappe._dict(name=name, max_num_seqs=max_num_seqs, engine_image=engine_image)


def pod(name, model="qwen3-35b", max_num_seqs=0):
	return frappe._dict(
		name=name, model=model, model_key=model, engine_url="http://1.2.3.4:8080", max_num_seqs=max_num_seqs
	)


class TestGatewayRoutes(unittest.TestCase):
	def routes(self, replicas=(), pods=(), models=("qwen3-35b",), deployments=()):
		"""No box here names an ingress, so every route is direct. The ingress rows have their own
		file: test_gateway_routes."""

		def get_all(doctype, filters=None, **kwargs):
			if doctype == "Model Replica":
				return [r for r in replicas if r.status == (filters or {}).get("status")]
			if doctype == "Model":
				return [frappe._dict(model_row(m)) for m in models]
			if doctype == "Model Modality Row":
				return [frappe._dict(row) for row in modality_rows([model_row(m) for m in models])]
			if doctype == "Model Reasoning Effort Row":
				return [frappe._dict(row) for row in reasoning_effort_rows([model_row(m) for m in models])]
			if doctype == "Pod":
				return list(pods)
			if doctype == "Model Deployment":
				return list(deployments)
			if doctype in ("Ingress Server", "Inference Server", "Model Provider", "Denied Tool"):
				return []
			if doctype == "Engine Image":
				return []
			raise AssertionError(f"unexpected get_all({doctype})")

		doc = unittest.mock.Mock()
		doc.get_password.return_value = "internal-key"
		with (
			unittest.mock.patch.object(frappe, "get_all", side_effect=get_all),
			unittest.mock.patch(
				"grove.pathway.routes.published_routes", side_effect=lambda table, models: table
			),
			unittest.mock.patch.object(
				frappe,
				"db",
				frappe._dict(
					get_value=lambda *args: "grove.example.com", get_single_value=lambda *args: "in"
				),
			),
			unittest.mock.patch.object(frappe, "get_doc", return_value=doc),
		):
			return routes.gateway_routes("in")

	def test_an_active_deployment_names_itself_and_its_box(self):
		[route] = self.routes([replica("MD-00007")])["qwen3-35b"]
		self.assertEqual(route["deployment"], "MD-00007")
		self.assertEqual(route["server"], "INF-1")
		self.assertEqual(route["engine_url"], "https://10.0.0.9/e/md-00007")

	def test_two_deployments_of_one_model_on_one_box_stay_distinct(self):
		routes = self.routes([replica("MD-00007"), replica("MD-00008")])["qwen3-35b"]
		self.assertEqual([r["deployment"] for r in routes], ["MD-00007", "MD-00008"])
		self.assertEqual({r["server"] for r in routes}, {"INF-1"})
		self.assertEqual(len({r["engine_url"] for r in routes}), 2)

	def test_a_pod_is_its_own_placement(self):
		[route] = self.routes(pods=[pod("POD-1")])["qwen3-35b"]
		self.assertEqual(route["deployment"], "POD-1")
		self.assertEqual(route["server"], "POD-1")

	def test_only_active_deployments_are_routed(self):
		self.assertEqual(self.routes([replica("MD-00007", status="Broken")]), {})

	def test_a_model_with_no_engine_is_absent_not_sent_empty(self):
		self.assertNotIn("qwen3-35b", self.routes(models=["qwen3-35b"]))

	def test_the_rows_are_ordered_by_deployment(self):
		routes = self.routes([replica("MD-00008"), replica("MD-00007")])["qwen3-35b"]
		self.assertEqual([r["deployment"] for r in routes], ["MD-00007", "MD-00008"])

	def test_a_route_carries_the_engines_concurrency_cap(self):
		[route] = self.routes([replica("MD-00007", max_num_seqs=64)])["qwen3-35b"]
		self.assertEqual(route["capacity"], 64)

	def test_a_pod_carries_its_own_cap(self):
		[route] = self.routes(pods=[pod("POD-1", max_num_seqs=16)])["qwen3-35b"]
		self.assertEqual(route["capacity"], 16)

	def test_an_unset_cap_falls_back_to_the_assumed_one(self):
		[route] = self.routes([replica("MD-00007")])["qwen3-35b"]
		self.assertEqual(route["capacity"], VllmEngine.default_concurrency)


class TestRouteModalities(unittest.TestCase):
	"""What a model takes and gives rides on its route rows.

	Stamped per row because deploy:<model> is the only thing pushed per model — a separate record
	would mean a new namespace for two short lists. The gateway refuses a request for a surface
	the outputs do not cover, so a wrong value here is a 404 on a working model."""

	def routes(self, models, replicas=(), pods=()):
		rows = [model_row(name, **lists) for name, lists in models.items()]

		def get_all(doctype, **kwargs):
			if doctype == "Model":
				return [frappe._dict(row) for row in rows]
			if doctype == "Model Modality Row":
				return [frappe._dict(row) for row in modality_rows(rows)]
			if doctype == "Model Replica":
				return list(replicas)
			if doctype == "Pod":
				return list(pods)
			return []

		with (
			unittest.mock.patch.object(frappe, "get_all", get_all),
			unittest.mock.patch(
				"grove.pathway.routes.published_routes", side_effect=lambda table, models: table
			),
			unittest.mock.patch.object(
				frappe,
				"get_doc",
				lambda *a: frappe._dict(get_password=lambda *_a, **_k: "k"),
			),
			unittest.mock.patch.object(routes, "ingress_targets", lambda geography: {}),
			unittest.mock.patch.object(frappe, "db", frappe._dict(get_single_value=lambda *args: "in")),
		):
			return routes.gateway_routes("in")

	def test_a_deployment_row_carries_what_its_model_takes_and_gives(self):
		routes = self.routes(
			{"qwen3-4b": {"input_modalities": ["text", "image"]}},
			replicas=[replica("MD-1", model="qwen3-4b")],
		)
		row = routes["qwen3-4b"][0]
		self.assertEqual((row["input_modalities"], row["output_modalities"]), (["text", "image"], ["text"]))

	def test_a_pod_row_carries_it_too(self):
		routes = self.routes(
			{"nemotron-asr": {"input_modalities": ["audio"], "output_modalities": ["transcription"]}},
			pods=[pod("test-nemo-asr", model="nemotron-asr")],
		)
		row = routes["nemotron-asr"][0]
		self.assertEqual((row["input_modalities"], row["output_modalities"]), (["audio"], ["transcription"]))

	def test_a_model_that_declares_nothing_sends_empty_lists_not_null(self):
		routes = self.routes(
			{"qwen3-4b": {"input_modalities": [], "output_modalities": []}},
			replicas=[replica("MD-1", model="qwen3-4b")],
		)
		row = routes["qwen3-4b"][0]
		self.assertEqual((row["input_modalities"], row["output_modalities"]), ([], []))


class TestEffectiveGroups(unittest.TestCase):
	"""model_group:<name> — one push per group, however many keys its members hold. The gateway reads
	exactly these two fields."""

	def groups(self, groups=(), rows=()):
		def get_all(doctype, **kwargs):
			if doctype == "Model Group":
				return list(groups)
			if doctype == "Grove Model Row":
				return list(rows)
			raise AssertionError(f"unexpected get_all({doctype})")

		with unittest.mock.patch.object(frappe, "get_all", side_effect=get_all):
			return snapshot.effective_groups()

	def test_a_group_carries_its_name_and_models(self):
		[group] = self.groups(
			["acme"],
			[frappe._dict(parent="acme", model_key="qwen3-35b", parentfield="models")],
		)
		self.assertEqual(group, {"name": "acme", "models": "qwen3-35b"})

	def test_models_are_one_sorted_comma_list(self):
		"""The agent splits on commas (pathway, internal/domain/access.go `ModelSet`): the join is the wire format."""
		[group] = self.groups(
			["acme"],
			[
				frappe._dict(parent="acme", model_key="b", parentfield="models"),
				frappe._dict(parent="acme", model_key="a", parentfield="models"),
			],
		)
		self.assertEqual(group["models"], "a,b")

	def test_a_group_that_grants_nothing_is_still_pushed_as_blank(self):
		[group] = self.groups(["acme"])
		self.assertEqual(group["models"], "")

	def test_the_records_are_ordered_by_name(self):
		groups = self.groups(["b", "a"])
		self.assertEqual([g["name"] for g in groups], ["a", "b"])


class TestEffectiveKeys(unittest.TestCase):
	"""key:<hash> — the credential and the policy behind it, with the team's models riding on each
	key; its verdicts, settings and rate limits ride the team's own record."""

	def keys(
		self,
		keys=(),
		rows=(),
		groups=(),
		teams=None,
		default_tier=None,
		names=None,
		models=(),
		group_docs=None,
	):
		"""`rows` and `groups` are the teams' Allow/Deny and membership rows; `models` the docs the
		rows name (none: every row is a model of ours, reaching every key); `group_docs` the
		groups with their geography (none: every group named is the keys' `in`)."""
		self.calls, seen = {}, {}
		teams = [frappe._dict(name="T-1")] if teams is None else teams
		if group_docs is None:
			group_docs = [
				frappe._dict(name=g, geography="in") for g in dict.fromkeys(r.model_group for r in groups)
			]

		def get_all(doctype, filters=None, **kwargs):
			self.calls[doctype] = self.calls.get(doctype, 0) + 1
			seen[doctype] = filters
			if doctype == "Grove API Key":
				return list(keys)
			if doctype == "Grove Team":
				return list(teams)
			if doctype == "Grove Model Row":
				return list(rows)
			if doctype == "Model Group Row":
				return [row for row in groups if row.get("parenttype", "Grove Team") == filters["parenttype"]]
			if doctype == "Model":
				return list(models)
			if doctype == "Model Group":
				return list(group_docs)
			raise AssertionError(f"unexpected get_all({doctype})")

		with (
			unittest.mock.patch.object(frappe, "get_all", side_effect=get_all),
			unittest.mock.patch.object(access, "default_tier", return_value=default_tier),
		):
			projected = snapshot.effective_keys(names)
		self.filters = seen
		return projected

	def key(self, name="KEY-1", key_hash="abc", team="T-1", **fields):
		return frappe._dict(
			{
				"name": name,
				"key_hash": key_hash,
				"team": team,
				"status": "active",
				"geography": "in",
				"cap": 0,
				**fields,
			}
		)

	def test_a_key_carries_its_teams_groups_and_deltas_and_none_of_its_verdicts(self):
		[key] = self.keys(
			[self.key()],
			[
				frappe._dict(parent="T-1", model_key="qwen3-4b", parentfield="allow"),
				frappe._dict(parent="T-1", model_key="qwen3-35b", parentfield="deny"),
			],
			[frappe._dict(parent="T-1", model_group="acme")],
			teams=[frappe._dict(name="T-1", key_cap_window="Total")],
		)
		self.assertEqual(
			key,
			{
				"key_hash": "abc",
				"prefix": "KEY-1",
				"team": "T-1",
				"status": "active",
				"group": "acme",
				"allow": "qwen3-4b",
				"deny": "qwen3-35b",
				"geography": "in",
				"budget": 0,
				"budget_window": "total",
			},
		)

	def test_the_lists_are_sorted_comma_joins(self):
		[key] = self.keys(
			[self.key()],
			[
				frappe._dict(parent="T-1", model_key="b", parentfield="allow"),
				frappe._dict(parent="T-1", model_key="a", parentfield="allow"),
			],
			[
				frappe._dict(parent="T-1", model_group="zeta"),
				frappe._dict(parent="T-1", model_group="acme"),
			],
		)
		self.assertEqual(key["allow"], "a,b")
		self.assertEqual(key["group"], "acme,zeta")

	def test_a_keys_own_groups_join_its_teams(self):
		[key] = self.keys(
			[self.key()],
			groups=[
				frappe._dict(parent="T-1", model_group="acme"),
				frappe._dict(parenttype="Grove API Key", parent="KEY-1", model_group="raven"),
			],
		)
		self.assertEqual(key["group"], "acme,raven")

	def test_the_same_group_twice_is_one_membership(self):
		[key] = self.keys(
			[self.key()],
			[],
			[
				frappe._dict(parent="T-1", model_group="acme"),
				frappe._dict(parent="T-1", model_group="acme"),
			],
		)
		self.assertEqual(key["group"], "acme")

	def test_a_key_that_grants_nothing_is_still_pushed_as_blank(self):
		[key] = self.keys([self.key()])
		self.assertEqual((key["group"], key["allow"], key["deny"]), ("", "", ""))
		self.assertEqual(key["budget_window"], "month")
		self.assertFalse({"limits", "key_limits"} & set(key), "limits ride the team's record")

	def test_one_row_query_covers_every_key(self):
		keys = self.keys(
			[self.key("KEY-1", "abc"), self.key("KEY-2", "abd", team="T-2")],
			[
				frappe._dict(parent="T-1", model_key="m1", parentfield="allow"),
				frappe._dict(parent="T-2", model_key="m2", parentfield="allow"),
			],
			[
				frappe._dict(parent="T-1", model_group="acme"),
				frappe._dict(parent="T-2", model_group="beta"),
			],
			teams=[frappe._dict(name=t) for t in ("T-1", "T-2")],
		)
		self.assertEqual([k["allow"] for k in keys], ["m1", "m2"])
		self.assertEqual([k["group"] for k in keys], ["acme", "beta"])
		self.assertEqual(
			self.calls,
			{
				"Grove API Key": 1,
				"Grove Team": 1,
				"Grove Model Row": 1,
				"Model Group Row": 2,
				"Model Group": 1,
			},
		)

	def test_what_is_one_geographys_rides_only_on_the_keys_there(self):
		"""A group and a vendor's doc are one geography's; a model of ours has none and is every key's."""
		keys = self.keys(
			[self.key("KEY-1", "abc", geography="in"), self.key("KEY-2", "abd", geography="eu")],
			[
				frappe._dict(parent="T-1", model="M-IN", model_key="openai/gpt-5", parentfield="allow"),
				frappe._dict(parent="T-1", model="M-OURS", model_key="frappe/qwen3-4b", parentfield="allow"),
				frappe._dict(parent="T-1", model="M-EU", model_key="openai/gpt-5-eu", parentfield="deny"),
			],
			[
				frappe._dict(parent="T-1", model_group="acme"),
				frappe._dict(parent="T-1", model_group="europa"),
			],
			models=[
				frappe._dict(name="M-IN", geography="in"),
				frappe._dict(name="M-OURS", geography=None),
				frappe._dict(name="M-EU", geography="eu"),
			],
			group_docs=[
				frappe._dict(name="acme", geography="in"),
				frappe._dict(name="europa", geography="eu"),
			],
		)
		self.assertEqual(
			[(k["group"], k["allow"], k["deny"]) for k in keys],
			[("acme", "frappe/qwen3-4b,openai/gpt-5", ""), ("europa", "frappe/qwen3-4b", "openai/gpt-5-eu")],
		)

	def test_a_key_carries_its_cap_in_nano_usd(self):
		[key] = self.keys([self.key(cap=Decimal("7.5"))])
		self.assertEqual(key["budget"], 7_500_000_000)

	def test_every_key_carries_its_pin(self):
		keys = self.keys([self.key("KEY-1", "abc", geography="eu"), self.key("KEY-2", "abd", geography=None)])
		self.assertEqual(keys[0]["geography"], "eu")
		self.assertEqual(keys[1]["geography"], "")

	def test_a_key_with_no_hash_or_no_team_is_dropped(self):
		self.assertEqual(self.keys([self.key(key_hash=None), self.key("KEY-2", "abd", team="T-gone")]), [])

	def test_only_live_keys_are_asked_for(self):
		self.keys([self.key()])
		self.assertEqual(self.filters["Grove API Key"], {"status": "active"})

	def test_named_keys_narrow_every_read_to_them_and_their_teams(self):
		self.keys([self.key()], names=["KEY-1"])
		self.assertEqual(self.filters["Grove API Key"], {"status": "active", "name": ("in", ["KEY-1"])})
		self.assertEqual(self.filters["Grove Team"], {"name": ("in", ["T-1"])})
		self.assertEqual(
			self.filters["Grove Model Row"], {"parenttype": "Grove Team", "parent": ("in", ["T-1"])}
		)
		# The last membership read is the keys' own rows, narrowed to the keys named.
		self.assertEqual(
			self.filters["Model Group Row"], {"parenttype": "Grove API Key", "parent": ("in", ["KEY-1"])}
		)

	def test_no_names_is_no_key_and_no_query(self):
		self.assertEqual(self.keys([self.key()], names=[]), [])
		self.assertEqual(self.calls, {})


class TestEffectiveTeams(unittest.TestCase):
	"""team:<name> — what is the team's and read beside each of its keys: its suspension, payload
	logging, cap message and its tier's rate limit rows, once per team however many keys it holds."""

	def teams(
		self, teams, limits=(), tiers=(), default_tier=None, names=None, models=(), geography="", ips=()
	):
		"""`models` are the docs the limit rows link; `tiers` are (name, limit scope) pairs; `ips`
		are (team, range) pairs."""
		self.filters = {}
		addresses = [frappe._dict(parent=team, ip_range=ip_range) for team, ip_range in ips]
		answers = {"Grove Team": teams, "Model": models, "Tier": tiers, "Allowed IP": addresses}

		def get_all(doctype, filters=None, **kwargs):
			self.filters[doctype] = filters
			if doctype in ("Model Limit", "Key Limit"):
				table = "key_limits" if doctype == "Key Limit" else "limits"
				return [
					row
					for row in limits
					if row.parentfield == table and row.get("parenttype", "Tier") == filters["parenttype"]
				]
			return list(answers[doctype])

		with (
			unittest.mock.patch.object(frappe, "get_all", side_effect=get_all),
			unittest.mock.patch.object(access, "default_tier", return_value=default_tier),
		):
			return snapshot.effective_teams(names, geography)

	def team(self, name="T-1", **fields):
		fields = {"suspended": 0, "log_payloads": 0, "cap_message": None, "tier": None, **fields}
		return frappe._dict({"name": name, **fields})

	def tier_row(self, tier="Growth", **fields):
		row = {"parent": tier, "parentfield": "limits", "metric": "requests", "window": "1m", "value": 60}
		return frappe._dict({**row, **fields})

	def test_a_team_carries_its_verdicts_and_its_tiers_rows_sorted_by_name(self):
		"""pathway, internal/transport/http/admin.go `adminTeam`: team, limited, log_payloads, secrets,
		cap_message, allowed_ips, limits, key_limits. It refuses a field it does not know, and a
		`secrets` other than `redact` or blank."""
		trial = self.team("T-1", suspended=1, log_payloads=1, secrets="Redact", cap_message="trial over")
		teams = self.teams(
			[self.team("T-2", tier="Growth"), trial],
			limits=[self.tier_row(), self.tier_row(model_key="openai/gpt-6-luna", value=6)],
			ips=[("T-1", "203.0.113.0/24"), ("T-1", "198.51.100.7/32")],
		)
		self.assertEqual(
			teams,
			[
				{
					"team": "T-1",
					"limited": True,
					"log_payloads": True,
					"secrets": "redact",
					"cap_message": "trial over",
					"allowed_ips": "198.51.100.7/32,203.0.113.0/24",
					"limits": "requests:1m:20,total_tokens:1m:100000",
					"key_limits": "",
				},
				{
					"team": "T-2",
					"limited": False,
					"log_payloads": False,
					"secrets": "",
					"cap_message": "",
					"allowed_ips": "",
					"limits": "requests:1m:60,requests:1m:6:openai/gpt-6-luna",
					"key_limits": "",
				},
			],
		)

	def test_limits_are_one_sorted_comma_list_with_the_model_last(self):
		"""pathway, internal/domain/limit.go `ParseLimits`: metric:window:value[:model], comma-joined;
		the model last so a key holding a colon still splits there."""
		[team] = self.teams(
			[self.team(tier="Growth")],
			limits=[
				self.tier_row(metric="total_tokens", window="1h", value=50000),
				self.tier_row(model_key="openai/gpt-6-luna", value=10),
				self.tier_row(value=200),
			],
		)
		self.assertEqual(
			team["limits"], "requests:1m:200,total_tokens:1h:50000,requests:1m:10:openai/gpt-6-luna"
		)

	def test_a_cap_on_sessions_open_at_once_goes_out_with_its_window_blank(self):
		"""pathway, internal/domain/limit.go `LimitSessions` (requests and realtime sessions open at
		once): concurrent_sessions::value[:model], in either list. It refuses the metric with a window, and any other without one."""
		sessions = {"metric": "concurrent_sessions", "window": None}
		teams = self.teams(
			[self.team("T-1", tier="Growth"), self.team("T-2", tier="Trial")],
			limits=[
				self.tier_row(value=200),
				self.tier_row(**sessions, value=5),
				self.tier_row(**sessions, model_key="morph/transcribe-live", value=2),
				self.tier_row("Trial", parentfield="key_limits", **sessions, value=1),
			],
			tiers=[("Growth", "Model"), ("Trial", "Key")],
		)
		self.assertEqual(
			[(team["limits"], team["key_limits"]) for team in teams],
			[
				("concurrent_sessions::5,requests:1m:200,concurrent_sessions::2:morph/transcribe-live", ""),
				("", "concurrent_sessions::1"),
			],
		)

	def test_a_teams_own_rows_are_laid_over_its_tiers_row_by_row(self):
		own = [
			self.tier_row("T-1", parenttype="Grove Team", value=9),
			self.tier_row("T-1", parenttype="Grove Team", model_key="openai/gpt-6-luna", value=0),
		]
		teams = self.teams(
			[self.team("T-1", tier="Growth"), self.team("T-2", tier="Growth")],
			limits=[self.tier_row(), self.tier_row(window="1h", value=600), *own],
		)
		self.assertEqual(
			[team["limits"] for team in teams],
			[
				"requests:1h:600,requests:1m:9,requests:1m:0:openai/gpt-6-luna",
				"requests:1h:600,requests:1m:60",
			],
		)

	def test_a_tier_counting_per_key_sends_its_per_key_table_as_key_limits_alone(self):
		rows = [
			self.tier_row(),
			self.tier_row("Trial"),
			self.tier_row("Trial", parentfield="key_limits", value=6),
			self.tier_row("T-2", parenttype="Grove Team", value=9),
			self.tier_row("T-2", parenttype="Grove Team", parentfield="key_limits", window="1h", value=2),
		]
		teams = self.teams(
			[self.team("T-1", tier="Growth"), self.team("T-2", tier="Trial"), self.team("T-3", tier="Trial")],
			limits=rows,
			tiers=[("Growth", "Model"), ("Trial", "Key")],
		)
		self.assertEqual(
			[(team["limits"], team["key_limits"]) for team in teams],
			[("requests:1m:60", ""), ("", "requests:1h:2,requests:1m:6"), ("", "requests:1m:6")],
		)

	def test_a_team_with_no_tier_runs_under_the_default_tier(self):
		[team] = self.teams([self.team()], limits=[self.tier_row()], default_tier="Growth")
		self.assertEqual(team["limits"], "requests:1m:60")

	def test_a_row_reaches_only_the_gateways_of_its_models_geography(self):
		"""A row linking a vendor's doc holds in that doc's geography; one linking a model of ours,
		or none, holds in every one."""
		rows = [
			self.tier_row(),
			self.tier_row(model="M-IN", model_key="openai/gpt-6-luna", value=6),
			self.tier_row(model="M-EU", model_key="openai/gpt-6-luna", value=9),
			self.tier_row(model="M-OURS", model_key="frappe/qwen3-4b", value=4),
		]
		models = [
			frappe._dict(name="M-IN", geography="in"),
			frappe._dict(name="M-EU", geography="eu"),
			frappe._dict(name="M-OURS", geography=None),
		]
		pushed = {
			geography: self.teams([self.team(tier="Growth")], rows, models=models, geography=geography)[0][
				"limits"
			]
			for geography in ("in", "eu", "")
		}
		everywhere = "requests:1m:60,requests:1m:4:frappe/qwen3-4b"
		self.assertEqual(
			pushed,
			{
				"in": everywhere + ",requests:1m:6:openai/gpt-6-luna",
				"eu": everywhere + ",requests:1m:9:openai/gpt-6-luna",
				"": everywhere,
			},
		)
		self.assertEqual(self.filters["Model"], {"name": ("in", ["M-EU", "M-IN", "M-OURS"])})

	def test_a_tier_with_no_rows_is_pushed_blank(self):
		[team] = self.teams([self.team(tier="Open")])
		self.assertEqual(team["limits"], "")

	def test_named_teams_narrow_the_read_and_no_names_is_no_query(self):
		self.teams([self.team()], names=["T-1"])
		self.assertEqual(self.filters["Grove Team"], {"name": ("in", ["T-1"])})
		self.assertEqual(self.teams([self.team()], names=[]), [])
		self.assertEqual(self.filters, {})

	def test_a_tier_edit_rehashes_the_teams_under_it_alone(self):
		teams = [self.team("T-1", tier="Growth"), self.team("T-2", tier="Open")]
		before = snapshot.bucketed_section(self.teams(teams, [self.tier_row()]), "team")["buckets"]
		after = snapshot.bucketed_section(self.teams(teams, [self.tier_row(value=90)]), "team")["buckets"]
		changed = {label for label in before if before[label]["hash"] != after[label]["hash"]}
		self.assertEqual(changed, {snapshot.bucket_of("T-1")})


class TestSnapshotHashes(unittest.TestCase):
	"""The gate the whole sync stands on: same state → same hashes (or every tick re-pushes the
	fleet), and one record's change → exactly its own bucket moves (or one key minted re-ships
	the population)."""

	def key(self, key_hash, team="T-1"):
		return {"key_hash": key_hash, "prefix": "K-" + key_hash, "team": team, "status": "active"}

	def test_bucket_of_is_a_two_hex_label(self):
		label = snapshot.bucket_of("anything")
		self.assertRegex(label, r"^[0-9a-f]{2}$")
		self.assertEqual(label, snapshot.bucket_of("anything"))

	def test_the_same_content_hashes_the_same(self):
		records = [self.key("aa"), self.key("bb")]
		one = snapshot.bucketed_section(records, "key_hash")
		two = snapshot.bucketed_section(list(records), "key_hash")
		self.assertEqual(one, two)

	def test_a_changed_record_moves_only_its_own_bucket(self):
		keys = [self.key(f"k{i}") for i in range(32)]
		before = snapshot.bucketed_section(keys, "key_hash")["buckets"]
		keys[0] = {**keys[0], "team": "T-2"}
		after = snapshot.bucketed_section(keys, "key_hash")["buckets"]
		moved = [b for b in before if before[b]["hash"] != after[b]["hash"]]
		self.assertEqual(moved, [snapshot.bucket_of("k0")])

	def test_a_flat_section_carries_its_hash(self):
		section = snapshot.flat_section({"table": {"m": []}})
		self.assertIn("hash", section)
		self.assertEqual(section["table"], {"m": []})


class TestDelta(unittest.TestCase):
	"""What a non-forced run sends: the sections the box does not already hold, and nothing
	when it holds everything — the no-op tick that keeps the log quiet."""

	def snapshot(self, keys=()):
		return {
			"groups": snapshot.flat_section({"records": [], "catalog": ""}),
			"keys": snapshot.bucketed_section(list(keys), "key_hash"),
		}

	def hashes(self, snapshot):
		out = {}
		for section, content in snapshot.items():
			if "buckets" in content:
				for label, bucket in content["buckets"].items():
					out[f"{section}:{label}"] = bucket["hash"]
			else:
				out[section] = content["hash"]
		return out

	def key(self, key_hash, team="T-1"):
		return {"key_hash": key_hash, "prefix": "K", "team": team, "status": "active"}

	def test_a_box_holding_everything_gets_nothing(self):
		desired = self.snapshot([self.key("aa")])
		self.assertEqual(snapshot.snapshot_delta(desired, self.hashes(desired)), {})

	def test_a_wiped_box_gets_everything(self):
		desired = self.snapshot([self.key("aa")])
		self.assertEqual(snapshot.snapshot_delta(desired, {}), desired)

	def test_only_the_changed_bucket_is_sent(self):
		old = self.snapshot([self.key("aa"), self.key("bb")])
		new = self.snapshot([self.key("aa", team="T-2"), self.key("bb")])
		delta = snapshot.snapshot_delta(new, self.hashes(old))
		self.assertEqual(list(delta), ["keys"])
		self.assertEqual(list(delta["keys"]["buckets"]), [snapshot.bucket_of("aa")])

	def test_a_bucket_the_box_still_holds_but_no_longer_exists_is_sent_empty(self):
		old = self.snapshot([self.key("aa")])
		delta = snapshot.snapshot_delta(self.snapshot(), self.hashes(old))
		self.assertEqual(delta["keys"]["buckets"][snapshot.bucket_of("aa")], {"records": []})

	def test_a_partial_tick_prunes_only_among_the_buckets_it_rebuilt(self):
		old = self.snapshot([self.key("aa"), self.key("bb")])
		labels = {"keys": {snapshot.bucket_of("bb")}}
		delta = snapshot.snapshot_delta(self.snapshot(), self.hashes(old), labels=labels)
		self.assertEqual(delta, {"keys": {"buckets": {snapshot.bucket_of("bb"): {"records": []}}}})

	def test_a_partial_tick_still_sends_a_rebuilt_bucket_the_box_lacks(self):
		new = self.snapshot([self.key("aa")])
		delta = snapshot.snapshot_delta(new, {}, labels={"keys": {snapshot.bucket_of("aa")}})
		self.assertEqual(list(delta["keys"]["buckets"]), [snapshot.bucket_of("aa")])

	def test_a_changed_flat_section_is_sent_whole(self):
		desired = self.snapshot()
		remote = {**self.hashes(desired), "groups": "stale"}
		self.assertEqual(snapshot.snapshot_delta(desired, remote), {"groups": desired["groups"]})


class TestSyncTarget(unittest.TestCase):
	"""One box sent its delta, decided before the dial."""

	SNAPSHOT: ClassVar[dict] = {"groups": {"records": [], "catalog": "", "hash": "h1"}}

	def sync(self, delta, post=None):
		calls = {"posted": None}

		def _post(path, payload):
			calls["posted"] = (path, payload)
			if post:
				raise post
			return {"counts": {"groups": 0}}

		with unittest.mock.patch.object(Target, "post", side_effect=_post):
			target = Target("Gateway Server", "gw1", "http://x", "t")
			row = projection.push_target(target, delta)
		return row, calls

	def test_a_box_already_in_sync_is_not_pushed_and_leaves_no_row(self):
		row, calls = self.sync({})
		self.assertIsNone(row)
		self.assertIsNone(calls["posted"])

	def test_drift_is_pushed_to_the_state_endpoint(self):
		row, calls = self.sync(self.SNAPSHOT)
		self.assertEqual(row["success"], 1)
		self.assertEqual(calls["posted"], ("state", self.SNAPSHOT))
		self.assertIn("groups", row["detail"])

	def test_a_hash_read_that_failed_is_the_rows_failure(self):
		# The read ran on the pool before the push; its exception is raised here, so the row reads
		# unreachable exactly as a failed POST would, and nothing is posted.
		import requests

		row, calls = self.sync(requests.ConnectionError("refused"))
		self.assertEqual((row["reachable"], row["success"]), (0, 0))
		self.assertIsNone(calls["posted"])

	def test_an_old_agent_404_is_a_loud_failure(self):
		import requests

		response = unittest.mock.Mock(status_code=404)
		row, _calls = self.sync(self.SNAPSHOT, post=requests.HTTPError(response=response))
		self.assertEqual((row["reachable"], row["success"], row["http_status"]), (1, 0, 404))


class TestAPushCarriesOwedAdjustments(unittest.TestCase):
	SNAPSHOT: ClassVar[dict] = {"groups": {"records": [], "catalog": "", "hash": "h1"}}
	OWED: ClassVar[list] = [
		{"user": "GU-1", "delta": -5, "id": "CD-1"},
		{"user": "GU-2", "delta": 7, "id": "CD-2"},
	]

	def push(self, delta, refused=None, gone=None):
		"""`gone`: {id: the body of a 404 the box answers that adjustment with}."""
		import requests

		posted = []

		def post(path, body):
			posted.append((path, body))
			if refused and body.get("id") == refused:
				raise ConnectionError("box gone")
			if body.get("id") in (gone or {}):
				raise requests.HTTPError(response=unittest.mock.Mock(status_code=404, text=gone[body["id"]]))
			return {"spent": 40}

		with unittest.mock.patch.object(Target, "post", side_effect=post):
			target = Target("Gateway Server", "gw1", "http://x", "t")
			row = projection.push_target(target, delta, self.OWED)
		return row, posted

	def test_state_goes_first_then_each_adjustment(self):
		row, posted = self.push(self.SNAPSHOT)
		self.assertEqual(
			posted, [("state", self.SNAPSHOT), ("spend-adjust", self.OWED[0]), ("spend-adjust", self.OWED[1])]
		)
		self.assertEqual((row["success"], row["adjusted"]), (1, {"CD-1": 40, "CD-2": 40}))
		self.assertEqual([sent["push"] for sent in row["payload"]], ["state", "spend-adjust", "spend-adjust"])

	def test_a_box_holding_the_state_is_still_sent_what_it_is_owed(self):
		row, posted = self.push({})
		self.assertEqual([path for path, _body in posted], ["spend-adjust", "spend-adjust"])
		self.assertEqual((row["success"], row["detail"]), (1, "spend-adjust:2"))

	def test_a_failed_adjustment_fails_the_row_and_keeps_the_answers_before_it(self):
		row, posted = self.push(self.SNAPSHOT, refused="CD-2")
		self.assertEqual(posted[0][0], "state")
		self.assertEqual((row["success"], row["adjusted"]), (0, {"CD-1": 40}))

	def test_a_key_the_store_no_longer_holds_is_owed_no_more_and_the_rest_still_sent(self):
		row, posted = self.push(self.SNAPSHOT, gone={"CD-1": '{"error": "no such key on this store"}'})
		self.assertEqual([path for path, _body in posted], ["state", "spend-adjust", "spend-adjust"])
		self.assertEqual((row["success"], row["adjusted"]), (1, {"CD-1": None, "CD-2": 40}))

	def test_an_old_agents_404_on_an_adjustment_is_still_the_rows_failure(self):
		row, _posted = self.push(self.SNAPSHOT, gone={"CD-1": "404 page not found"})
		self.assertEqual((row["success"], row["http_status"], row["adjusted"]), (0, 404, {}))


class TestAPush(unittest.TestCase):
	"""push_target through in_turn: what one box's row carries."""

	def push(self, target, desired):
		with unittest.mock.patch.object(Target, "post", return_value={}):
			return run.in_turn(Unit(None, (target,)), lambda t: projection.push_target(t, desired))

	def test_a_push_carries_its_own_payload(self):
		target = Target("Gateway Server", "gw1", "http://x", "t")
		desired = {"groups": {"records": [{"name": "only-gw1", "key_hash": "secret"}], "hash": "h"}}
		outcome, [row] = self.push(target, desired)
		self.assertIs(outcome, True)
		self.assertEqual((row["server_type"], row["server"], row["success"]), ("Gateway Server", "gw1", 1))
		[sent] = row["payload"]
		self.assertEqual(sent["push"], "state")
		self.assertEqual(sent["body"]["groups"]["records"], [{"name": "only-gw1", "key_hash": "***"}])

	def test_a_box_that_could_not_be_resolved_is_a_failed_row_not_a_call(self):
		target = Target("Gateway Server", "gw1", error="ValidationError: no admin_url")
		outcome, [row] = self.push(target, {"groups": {"hash": "h"}})
		self.assertIs(outcome, False)
		self.assertEqual(
			(row["success"], row["error"], row["payload"]), (0, "ValidationError: no admin_url", [])
		)

	def test_a_box_with_no_admin_url_resolves_to_its_reason(self):
		with unittest.mock.patch.object(frappe, "get_cached_doc", side_effect=ValueError("no admin_url")):
			target = Target.resolve("Gateway Server", "gw1")
		self.assertEqual(target.error, "ValueError: no admin_url")


class TestCheckState(unittest.TestCase):
	"""The Check State button: what a tick would push, said out loud, nothing sent."""

	SNAPSHOT: ClassVar[dict] = {
		"groups": {"records": [], "catalog": "", "hash": "g1"},
		"keys": {"buckets": {"3f": {"records": [{"key_hash": "aa"}], "hash": "k1"}}},
	}

	def check(self, remote):
		with (
			unittest.mock.patch.object(snapshot, "teams_section", return_value={}),
			unittest.mock.patch.object(snapshot, "keys_section", return_value={}),
			unittest.mock.patch.object(snapshot, "gateway_snapshot", return_value=self.SNAPSHOT),
			unittest.mock.patch.object(frappe, "db", frappe._dict(get_value=lambda *_args, **_kwargs: "in")),
			unittest.mock.patch.object(frappe, "get_doc", return_value=None),
			unittest.mock.patch.object(
				Target, "of", return_value=Target("Gateway Server", "gw1", "http://x", "t")
			),
			unittest.mock.patch.object(Target, "remote_hashes", return_value=remote),
			unittest.mock.patch.object(
				Target,
				"post",
				side_effect=AssertionError("check_state must never push"),
			),
		):
			return projection.check_state("Gateway Server", "gw1")

	def test_a_matching_box_reads_in_sync(self):
		result = self.check({"groups": "g1", "keys:3f": "k1"})
		self.assertEqual(result, {"in_sync": True, "drift": []})

	def test_drift_names_the_sections_a_tick_would_push(self):
		result = self.check({"groups": "stale", "keys:3f": "k1"})
		self.assertEqual(result, {"in_sync": False, "drift": ["groups"]})

	def test_a_differing_bucket_reports_its_count(self):
		result = self.check({"groups": "g1"})
		self.assertEqual(result["drift"], ["keys[1]"])


class FakeRun:
	name = "AGS-TEST"

	def __init__(self):
		self.results = []
		self.inserted = False

	def acquire_lock(self, wait=0):
		return True

	def release_lock(self):
		pass

	def append(self, _field, row):
		self.results.append(row)

	def insert(self, ignore_permissions=False):
		self.inserted = True


def resolved(server_type, name):
	return Target(server_type, name, "http://x", "t")


class TestSyncProjection(unittest.TestCase):
	"""The run: one snapshot built for all gateways, one per ingress, and a log doc only when
	something was actually pushed — a fleet in sync leaves nothing behind."""

	paused = ""
	SNAPSHOT: ClassVar[dict] = {"groups": {"records": [], "hash": "g1"}}
	NOW = datetime(2026, 8, 16, 0, 1)

	def run_projection(
		self, results, proxies=("gw1", "gw2"), entry=None, groups=None, owed=None, remote=None, **kwargs
	):
		doc = FakeRun()
		targets = []
		remote = remote or {}
		self.stamps = []
		self.handed = {}
		self.deltas = {}

		def push_target(target, delta, adjustments=()):
			targets.append((target.server_type, target.name))
			self.handed[target.name] = adjustments
			self.deltas[target.name] = delta
			result = results.get(target.name)
			return result(target) if callable(result) else result

		def set_value(doctype, name, field, value, update_modified=True):
			self.stamps.append((doctype, name, field, value))

		def get_value(_doctype, _name, field, *args, **kwargs):
			return None if field == "last_synced_at" else "store1"

		with (
			unittest.mock.patch.object(run, "new_run", return_value=doc),
			unittest.mock.patch.object(
				run,
				"sync_targets",
				return_value=groups if groups is not None else [(None, [proxy]) for proxy in proxies],
			),
			unittest.mock.patch.object(projection, "active_ingresses", return_value=[]),
			unittest.mock.patch.object(
				projection,
				"read_hashes",
				side_effect=lambda targets: {t: remote.get(t.name, {}) for t in targets},
			),
			unittest.mock.patch.object(snapshot, "teams_section", return_value={"buckets": {}}),
			unittest.mock.patch.object(snapshot, "keys_section", return_value={"buckets": {}}),
			unittest.mock.patch.object(snapshot, "gateway_snapshot", return_value=self.SNAPSHOT),
			unittest.mock.patch.object(Target, "resolve", side_effect=resolved),
			unittest.mock.patch.object(projection, "push_target", side_effect=push_target),
			unittest.mock.patch.object(projection, "pending_adjustments", return_value=owed or {}),
			unittest.mock.patch.object(projection, "mark_corrected") as self.mark_corrected,
			unittest.mock.patch.object(
				frappe,
				"db",
				frappe._dict(
					commit=lambda: None,
					set_value=set_value,
					get_value=get_value,
					get_single_value=lambda _doctype, field: field == self.paused,
				),
			),
			unittest.mock.patch.object(frappe.utils, "now_datetime", lambda: self.NOW),
		):
			name = (entry or projection.sync_projection)(**kwargs)
		return name, doc, targets

	def row(self, success=1):
		return {
			"reachable": 1,
			"success": success,
			"http_status": 0,
			"error": None,
			"duration_ms": 1,
			"detail": "",
			"payload": "",
		}

	def test_a_stores_owed_adjustments_go_with_its_push_and_the_answers_mark_the_rows(self):
		owed = {"store1": [{"user": "GU-1", "delta": -5, "id": "CD-1"}]}
		_name, doc, _targets = self.run_projection(
			{"gw1": {**self.row(), "adjusted": {"CD-1": 40}}},
			groups=[("store1", ["gw1"]), (None, ["gw2"])],
			owed=owed,
		)
		self.assertEqual(self.handed, {"gw1": owed["store1"], "gw2": ()})
		self.mark_corrected.assert_called_once_with({"CD-1": 40})
		[row] = doc.results
		self.assertNotIn("adjusted", row)

	def test_a_named_gateway_is_pushed_what_its_store_is_owed(self):
		owed = {"store1": [{"key": "abc", "delta": -5, "id": "CD-1"}]}
		self.run_projection(
			{"gw1": {**self.row(), "adjusted": {"CD-1": 40}}},
			owed=owed,
			entry=lambda **kwargs: projection.Projection(proxies=["gw1"], **kwargs).run(),
		)
		self.assertEqual(self.handed, {"gw1": owed["store1"]})
		self.mark_corrected.assert_called_once_with({"CD-1": 40})

	def test_a_fleet_in_sync_logs_no_doc(self):
		name, doc, targets = self.run_projection({})
		self.assertIsNone(name)
		self.assertFalse(doc.inserted)
		self.assertEqual(len(targets), 2)

	def test_a_paused_tick_dials_nothing(self):
		self.paused = "pause_projection"
		name, doc, targets = self.run_projection({"gw1": self.row()})
		self.assertIsNone(name)
		self.assertEqual((targets, doc.results), ([], []))

	def test_pausing_the_usage_pull_leaves_the_push_running(self):
		self.paused = "pause_usage_pull"
		_name, _doc, targets = self.run_projection({"gw1": self.row()}, proxies=("gw1",))
		self.assertEqual(targets, [("Gateway Server", "gw1")])

	def test_a_button_still_pushes_while_paused(self):
		self.paused = "pause_projection"
		_name, doc, targets = self.run_projection(
			{"gw1": self.row()}, proxies=("gw1",), entry=projection.full_sync, wait=0
		)
		self.assertEqual(targets, [("Gateway Server", "gw1")])
		self.assertTrue(doc.inserted)

	def test_a_store_is_stamped_with_the_ticks_read_time_never_a_gateway_on_it(self):
		self.run_projection({"gw1": self.row()}, groups=[("store1", ["gw1", "gw2"])])
		self.assertEqual(self.stamps, [("Gateway Store", "store1", "last_synced_at", self.NOW)])

	def test_a_gateway_on_no_store_is_stamped_itself(self):
		self.run_projection({"gw1": self.row()}, proxies=("gw1",))
		self.assertEqual(self.stamps, [("Gateway Server", "gw1", "last_synced_at", self.NOW)])

	def test_an_in_sync_box_is_stamped_and_a_failed_one_is_not(self):
		self.run_projection({"gw2": self.row(success=0)})
		self.assertEqual(self.stamps, [("Gateway Server", "gw1", "last_synced_at", self.NOW)])

	def test_a_store_is_pushed_through_its_first_writer_that_answers(self):
		unreachable = {**self.row(success=0), "reachable": 0}
		_name, doc, targets = self.run_projection(
			{"gw1": unreachable, "gw2": self.row(), "gw3": self.row()},
			groups=[("store1", ["gw1", "gw2", "gw3"])],
		)
		self.assertEqual([name for _, name in targets], ["gw1", "gw2"])
		self.assertEqual([row["server"] for row in doc.results], ["gw1", "gw2"])
		self.assertEqual((doc.targets_total, doc.targets_ok, doc.status), (1, 1, "Success"))

	def test_a_store_whose_writers_all_fail_fails_the_run(self):
		_name, doc, _targets = self.run_projection(
			{"gw1": self.row(success=0), "gw2": self.row(success=0)}, groups=[("store1", ["gw1", "gw2"])]
		)
		self.assertEqual((doc.targets_total, doc.targets_ok, doc.status), (1, 0, "Failed"))

	def test_a_writer_already_holding_the_state_ends_the_group(self):
		_name, _doc, targets = self.run_projection({}, groups=[("store1", ["gw1", "gw2"])])
		self.assertEqual([name for _, name in targets], ["gw1"])

	def test_a_store_with_no_writer_is_reported(self):
		_name, doc, targets = self.run_projection({}, groups=[("store1", [])])
		self.assertEqual(targets, [])
		[row] = doc.results
		self.assertEqual((row["server_type"], row["server"]), ("Gateway Store", "store1"))
		self.assertEqual(doc.status, "Failed")

	def test_a_pushed_box_lands_on_the_run_doc(self):
		name, doc, _targets = self.run_projection({"gw1": self.row()})
		self.assertEqual(name, "AGS-TEST")
		self.assertEqual(doc.status, "Success")
		self.assertEqual((doc.targets_total, doc.targets_ok), (1, 1))
		self.assertEqual(doc.results[0]["server"], "gw1")

	def test_a_failed_push_marks_the_run(self):
		_name, doc, _targets = self.run_projection({"gw1": self.row(success=0), "gw2": self.row()})
		self.assertEqual(doc.status, "Partial")

	def test_a_push_that_raises_fails_its_own_row_and_the_rest_land(self):
		def boom(_target):
			raise RuntimeError("bug in the push")

		_name, doc, _targets = self.run_projection({"gw1": boom, "gw2": self.row()})
		bad, good = doc.results
		self.assertEqual((bad["server"], good["server"]), ("gw1", "gw2"))
		self.assertIn("bug in the push", bad["error"])
		self.assertEqual((doc.targets_total, doc.targets_ok, doc.status), (2, 1, "Partial"))

	def test_full_sync_forces_every_box(self):
		_name, _doc, targets = self.run_projection(
			{"gw1": self.row()},
			proxies=("gw1",),
			entry=projection.full_sync,
			remote={"gw1": {"groups": "g1"}},
		)
		self.assertEqual(targets, [("Gateway Server", "gw1")])
		self.assertEqual(self.deltas["gw1"], self.SNAPSHOT)

	def test_a_forced_push_goes_out_when_the_hash_read_failed(self):
		_name, _doc, targets = self.run_projection(
			{"gw1": self.row()},
			proxies=("gw1",),
			entry=projection.full_sync,
			remote={"gw1": RuntimeError("no hash")},
		)
		self.assertEqual(targets, [("Gateway Server", "gw1")])
		self.assertEqual(self.deltas["gw1"], self.SNAPSHOT)

	def test_a_tick_sends_a_box_only_what_its_hashes_lack(self):
		self.run_projection({}, remote={"gw1": {"groups": "g1"}, "gw2": {"groups": "stale"}})
		self.assertEqual(self.deltas, {"gw1": {}, "gw2": self.SNAPSHOT})

	def test_a_box_whose_hash_read_failed_is_handed_the_failure(self):
		down = ConnectionError("refused")
		self.run_projection({}, remote={"gw1": down})
		self.assertIs(self.deltas["gw1"], down)

	def test_an_empty_proxies_list_means_no_gateway_work(self):
		doc = FakeRun()
		seen = []
		with (
			unittest.mock.patch.object(run, "new_run", return_value=doc),
			unittest.mock.patch.object(
				projection, "read_hashes", side_effect=lambda targets: {t: {} for t in targets}
			),
			unittest.mock.patch.object(snapshot, "ingress_snapshot", return_value={}),
			unittest.mock.patch.object(Target, "resolve", side_effect=resolved),
			unittest.mock.patch.object(
				projection,
				"push_target",
				side_effect=lambda target, *_: seen.append((target.server_type, target.name)) or None,
			),
			unittest.mock.patch.object(projection, "pending_adjustments", return_value={}),
			unittest.mock.patch.object(
				frappe,
				"db",
				frappe._dict(
					commit=lambda: None, set_value=lambda *a, **k: None, get_single_value=lambda *a: 0
				),
			),
			unittest.mock.patch.object(frappe.utils, "now_datetime", lambda: datetime(2026, 8, 16, 0, 1)),
		):
			projection.Projection(proxies=[], ingresses=["ing1"]).run()
		self.assertEqual(seen, [("Ingress Server", "ing1")])


class TestAFailedTickIsLogged(unittest.TestCase):
	"""The scheduler swallows a job's exception and keeps no log of this one, so the tick logs its
	own."""

	def test_a_tick_that_throws_lands_in_the_error_log_and_still_raises(self):
		with (
			unittest.mock.patch.object(projection.Projection, "run", side_effect=ValueError("no route")),
			unittest.mock.patch.object(frappe, "log_error") as log_error,
			self.assertRaises(ValueError),
		):
			projection.sync_projection()
		log_error.assert_called_once_with(title="Pathway projection failed")


class TestSyncTargets(unittest.TestCase):
	"""Which gateways a run reaches: each Redis once, a store only through the gateways marked to."""

	def targets(self, gateways):
		rows = [
			frappe._dict(name=name, gateway_store=store, is_store_writer=writer)
			for name, store, writer in gateways
		]
		with unittest.mock.patch.object(frappe, "get_all", return_value=rows) as get_all:
			groups = run.sync_targets()
		self.assertEqual(get_all.call_args.kwargs["filters"], {"status": "Active"})
		return groups

	def test_a_gateway_not_yet_on_a_store_is_reached_directly(self):
		self.assertEqual(self.targets([("gw1", None, 0)]), [(None, ["gw1"])])

	def test_a_store_is_reached_through_its_writers_only(self):
		groups = self.targets([("gw1", "store1", 1), ("gw2", "store1", 0), ("gw3", "store1", 1)])
		self.assertEqual(groups, [("store1", ["gw1", "gw3"])])

	def test_a_store_with_no_writer_is_an_empty_group(self):
		self.assertEqual(self.targets([("gw1", "store1", 0)]), [("store1", [])])

	def test_gateways_not_yet_on_a_store_first_then_stores(self):
		groups = self.targets([("gw1", "store1", 1), ("gw2", None, 0)])
		self.assertEqual(groups, [(None, ["gw2"]), ("store1", ["gw1"])])


class TestTheTickIsTheOnlyAutomaticPush(unittest.TestCase):
	"""Projection is the cron tick's job. Every other caller is an operator pressing a button —
	an inline push in a lifecycle hook is the drift this replaced."""

	BUTTONS: ClassVar[dict] = {
		"pathway/projection.py",
		"infrastructure/doctype/gateway_server/gateway_server.py",
		"infrastructure/doctype/ingress_server/ingress_server.py",
		"grove/doctype/pathway_sync/pathway_sync.py",
	}

	def test_nothing_but_the_buttons_names_full_sync(self):
		root = Path(grove.__file__).parent
		found = {
			str(path.relative_to(root))
			for path in root.rglob("*.py")
			if "tests" not in path.parts and "full_sync" in path.read_text()
		}
		self.assertEqual(found, self.BUTTONS)


if __name__ == "__main__":
	unittest.main()


class TestCapacityResolvesThroughTheDeployment(unittest.TestCase):
	"""`max_num_seqs` IS the gateway's admission cap, and it lives on the deployment with a
	blank-means-inherit override on the replica. So the route table has to resolve it.

	Unresolved, a blank replica would advertise `default_concurrency` while its engine actually
	runs the deployment's number — the gateway would admit against a cap the engine never had, and
	the ingress's authoritative per-replica gate would 429 traffic the gateway thought it had
	room for. That is a silent wrong number, not a crash."""

	def capacity(self, replicas, deployments):
		routes = TestGatewayRoutes().routes(replicas, deployments=deployments)
		return [route["capacity"] for route in routes["qwen3-35b"]]

	def test_a_replica_that_overrides_nothing_reports_its_deployments_cap(self):
		self.assertEqual(
			self.capacity(
				[replica("MD-00007", model_deployment="T1")],
				[deployment("T1", max_num_seqs=256)],
			),
			[256],
		)

	def test_a_replica_that_overrides_reports_its_own(self):
		self.assertEqual(
			self.capacity(
				[replica("MD-00007", max_num_seqs=64, model_deployment="T1")],
				[deployment("T1", max_num_seqs=256)],
			),
			[64],
		)

	def test_siblings_of_one_deployment_are_capped_independently(self):
		self.assertEqual(
			sorted(
				self.capacity(
					[
						replica("MD-00007", model_deployment="T1"),
						replica("MD-00008", max_num_seqs=32, model_deployment="T1"),
					],
					[deployment("T1", max_num_seqs=256)],
				)
			),
			[32, 256],
		)

	def test_a_deployment_that_names_no_cap_still_leaves_a_number_on_the_route(self):
		self.assertEqual(
			self.capacity([replica("MD-00007", model_deployment="T1")], [deployment("T1")]),
			[VllmEngine.default_concurrency],
		)


class TestDial(unittest.TestCase):
	def test_a_bug_in_the_work_is_a_failed_row_with_its_reason(self):
		def work(_row):
			raise RuntimeError("bug")

		row = Target("Gateway Server", "gw1", "http://x", "t").dial(work, payload=[])
		self.assertEqual(
			(row["reachable"], row["success"], row["error"], row["payload"]), (1, 0, "RuntimeError: bug", [])
		)

	def test_a_box_that_could_not_be_resolved_keeps_its_fields_and_is_never_dialled(self):
		target = Target("Gateway Server", "gw1", error="no admin_url")
		row = target.dial(lambda _row: self.fail("dialled"), had_data=0)
		self.assertEqual((row["success"], row["error"], row["had_data"]), (0, "no admin_url", 0))
