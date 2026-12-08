# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""A plan's pool beside the API platform: what Grove pushes for it, where its usage lands, and
which money reads leave it out."""

import json
import unittest
import unittest.mock
from datetime import date
from decimal import Decimal

import frappe
from frappe.tests import IntegrationTestCase

from grove.api import keys, teams, usage
from grove.billing.pricing import committed, forget_figures, month_spent_by, pool_spent, slice_ends, slice_of
from grove.billing.usage_report import UsageReport
from grove.grove.doctype.grove_subscription_key.test_grove_subscription_key import team as plan_team
from grove.infrastructure.doctype.geography.test_geography import make_test_geography
from grove.pathway.snapshot import bucket_names, bucket_of, dirty_buckets, effective_keys, effective_teams
from grove.tests.test_api_permissions import tier
from grove.tests.test_usage_pull import PullCase
from grove.utils import utc_today


def record(team, cost, **key):
	"""A landed Usage Record of `cost` today under one key field, with the model entry a money
	read unnests."""
	frappe.get_doc(
		{
			"doctype": "Usage Record",
			"team": team,
			"day": utc_today(),
			"drain_id": frappe.generate_hash(length=12),
			"request_count": 1,
			"cost": cost,
			"usage": json.dumps([{"model": "pool/probe", "requests": 1, "grove_cost": cost}]),
			**key,
		}
	).insert(ignore_permissions=True)
	forget_figures(team)


class TestSlices(unittest.TestCase):
	def test_a_month_is_four_slices_and_the_last_runs_to_its_end(self):
		ends = {1: date(2026, 12, 8), 2: date(2026, 12, 15), 3: date(2026, 12, 22), 4: date(2027, 1, 1)}
		days = {1: 1, 7: 1, 8: 2, 14: 2, 15: 3, 21: 3, 22: 4, 28: 4, 31: 4}
		for day, number in days.items():
			day = date(2026, 12, day)
			self.assertEqual((slice_of(day), slice_ends(day)), (number, ends[number]), day)


class SubscriptionCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.enterClassContext(unittest.mock.patch("grove.pathway.usage.peek_team", return_value={}))
		make_test_geography()
		frappe.db.set_single_value("Grove Settings", "default_tier", "")


class TestThePoolOnTheWire(SubscriptionCase):
	def test_a_team_carries_its_allowance_and_a_subscription_key_goes_out_pooled(self):
		team = plan_team("pool-wire", can_use_api_platform=1)
		pooled = keys.provision_key(team, title="vm", profile="Subscription")["name"]
		capped = keys.provision_key(team, title="api")["name"]
		[pushed] = effective_teams([team])
		self.assertEqual(pushed["budget"], 20 * 10**9)
		self.assertEqual(effective_teams([plan_team("pool-wire-none", allowance=0)])[0]["budget"], 0)
		wire = {k["prefix"]: k for k in effective_keys([pooled, capped])}
		self.assertEqual(
			[(wire[k]["pooled"], wire[k]["budget"], wire[k]["budget_window"]) for k in (pooled, capped)],
			[(True, 0, "month"), (False, 0, "month")],
		)
		self.assertEqual(wire[pooled]["group"], wire[capped]["group"])

	def test_a_saved_subscription_key_moves_its_bucket(self):
		doc = frappe.get_doc(
			"Grove Subscription Key",
			keys.provision_key(plan_team("pool-bucket"), profile="Subscription")["name"],
		)
		label = bucket_of(doc.key_hash)
		self.assertIn(label, dirty_buckets(frappe.utils.add_days(None, -1)))
		self.assertIn(doc.name, bucket_names({label}))


class TestTheControlApi(SubscriptionCase):
	def test_a_plan_needs_exactly_one_active_store_in_the_default_geography(self):
		geography = make_test_geography("pool-stores")
		team = plan_team("pool-stores", allowance=0)

		def store(name):
			fields = {"doctype": "Gateway Store", "name": name, "geography": geography, "status": "Active"}
			frappe.get_doc(fields).db_insert()

		default = "grove.grove.doctype.grove_team.grove_team.default_geography"
		with unittest.mock.patch(default, return_value=geography):
			with self.assertRaisesRegex(frappe.ValidationError, "exactly one active Gateway Store"):
				teams.set_allowance(team, 20)
			store("pool-stores-1")
			self.assertEqual(teams.set_allowance(team, 20), {"team": team, "allowance": 20})
			store("pool-stores-2")
			with self.assertRaisesRegex(frappe.ValidationError, "exactly one active Gateway Store"):
				teams.set_allowance(team, 50)
			self.assertEqual(teams.set_allowance(team, 0)["allowance"], 0)
		with self.assertRaisesRegex(frappe.ValidationError, "cannot be negative"):
			teams.set_allowance(team, -1)

	def test_a_subscription_key_takes_an_expiry_and_no_cap_and_is_revoked_like_any_key(self):
		team = plan_team("pool-mint")
		for refused in ({"cap": 1}, {"geography": make_test_geography()}, {"model_groups": ["any"]}):
			with self.assertRaisesRegex(frappe.ValidationError, "takes no cap"):
				keys.provision_key(team, profile="Subscription", **refused)
		with self.assertRaisesRegex(frappe.ValidationError, "Unknown profile"):
			keys.provision_key(team, profile="Trial")
		minted = keys.provision_key(team, title="laptop", expiry="7 Days", profile="Subscription")
		[row] = keys.key_rows([minted["name"]])
		self.assertEqual(
			(row.profile, row.title, row.expiry, row.status), ("Subscription", "laptop", "7 Days", "active")
		)
		self.assertTrue(row.expires_at and minted["gateway_url"])
		with self.assertRaises(frappe.DoesNotExistError):
			keys.update_key(team, minted["name"], cap=1)
		keys.revoke_key(team, minted["name"])
		self.assertEqual(keys.key_rows([minted["name"]])[0].status, "revoked")

	def test_a_servers_keys_are_revoked_by_the_server_and_no_others(self):
		team = plan_team("pool-server")
		with self.assertRaisesRegex(frappe.ValidationError, "Only a Subscription key"):
			keys.provision_key(team, cap=1, server="server-a")
		held = [keys.provision_key(team, profile="Subscription", server="server-a")["name"] for _ in "12"]
		other = keys.provision_key(team, profile="Subscription", server="server-b")["name"]
		by_hand = keys.provision_key(team, profile="Subscription")["name"]
		self.assertEqual(keys.key_rows([other])[0].server, "server-b")

		self.assertCountEqual(keys.revoke_keys(team, server="server-a"), held)

		live = [row.name for row in keys.key_rows([*held, other, by_hand]) if row.status == "active"]
		self.assertCountEqual(live, [other, by_hand])
		# Nothing of that server is live now: a second ask revokes nothing.
		self.assertEqual(keys.revoke_keys(team, server="server-a"), [])

	def test_an_api_key_is_minted_or_handed_only_to_a_team_on_the_api_platform(self):
		team = plan_team("pool-no-platform")
		with self.assertRaisesRegex(frappe.ValidationError, "not on the API platform"):
			keys.provision_key(team)
		trial = plan_team("pool-platform-trial", allowance=0, key_cap_window="Total", can_use_api_platform=1)
		handed = keys.provision_key(trial)["name"]
		with self.assertRaisesRegex(frappe.ValidationError, "not on the API platform"):
			keys.transfer_key(trial, handed, team)
		self.assertEqual(frappe.get_doc("Grove Team", team).revoke_keys(), [])


class TestTheMoneyReadsLeaveThePoolOut(SubscriptionCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.team = plan_team(
			"pool-money", tier=tier("pool-money-tier", spend_limit=10), can_use_api_platform=1
		)
		cls.capped = keys.provision_key(cls.team, title="api", cap=4)["name"]
		cls.pooled = keys.provision_key(cls.team, title="vm", profile="Subscription")["name"]
		record(cls.team, 1.5, api_key=cls.capped)
		record(cls.team, 2.25, subscription_key=cls.pooled)

	def test_the_bill_reads_api_usage_and_the_pool_is_asked_for_by_profile(self):
		self.assertEqual(usage.usage([self.team])[self.team]["cost"], 1.5)
		self.assertEqual(usage.usage([self.team], profile="Subscription")[self.team]["cost"], 2.25)
		lines = [line for line in UsageReport.load().get_day_lines(utc_today()) if line.team == self.team]
		self.assertEqual([line.cost for line in lines], [Decimal("1.5")])

	def test_the_spend_limit_counts_api_keys_alone(self):
		self.assertEqual(month_spent_by("team", [self.team]), {self.team: Decimal("1.5")})
		self.assertEqual(month_spent_by("subscription_key", [self.pooled]), {self.pooled: Decimal("2.25")})
		self.assertEqual(committed(self.team, lock=False), 4)

	def test_the_figures_carry_the_pool_beside_the_api_keys(self):
		figures = usage.figures(self.team)
		pool = figures["subscription"]
		self.assertEqual(pool_spent(self.team)[slice_of(utc_today())], Decimal("2.25"))
		self.assertEqual(
			(pool["allowance"], pool["week_limit"], pool["week_spent"], pool["month_spent"]),
			(20, 5, 2.25, 2.25),
		)
		self.assertEqual(pool["week_resets_at"], f"{slice_ends(utc_today())}T00:00:00Z")
		self.assertEqual(
			[(k.name, k.profile, k.month_spent) for k in pool["keys"]], [(self.pooled, "Subscription", 2.25)]
		)
		self.assertEqual([(k.name, k.profile) for k in figures["keys"]], [(self.capped, "API")])
		self.assertEqual((figures["spend"]["month_spent"], figures["can_use_api_platform"]), (1.5, True))

	def test_the_usage_page_shows_the_pool_under_its_subscription_key(self):
		from grove.grove.page.usage import usage as page

		rows = {row["name"]: row for row in page.keys({"team": self.team})}
		self.assertEqual(
			[(rows[key]["profile"], rows[key]["cost"]) for key in (self.capped, self.pooled)],
			[("API", 1.5), ("Subscription", 2.25)],
		)
		self.assertEqual(page.overview({"team": self.team})["totals"]["cost"], 3.75)
		pool = page.overview({"team": self.team, "api_key": self.pooled})["totals"]
		self.assertEqual((pool["cost"], pool["keys"]), (2.25, 1))


class TestPooledUsageLands(PullCase):
	email = "pool-pull@grove.test"
	box = "pool-pull-box"

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.db.set_value("Grove Team", cls.team, "allowance", 20)

	def pooled_key(self):
		return frappe.get_doc({"doctype": "Grove Subscription Key", "team": self.team}).insert().name

	def held(self, **filters):
		return frappe.get_all(
			"Usage Record", filters=filters, fields=["api_key", "subscription_key", "drain_id"]
		)

	def test_a_drain_lands_each_key_under_the_field_of_its_table_and_never_twice(self):
		pooled, capped = self.pooled_key(), self.key()
		drained = {"request_count": "1", f"p:{self.pricing}:completion_tokens": "9"}
		for _ in range(2):
			self.pull({pooled: drained, capped: drained}, drain_id="d-pool")
		self.assertEqual(
			[tuple(row.values()) for row in self.held(drain_id="d-pool", team=self.team)],
			[(capped, None, "d-pool"), (None, pooled, "d-pool")],
		)

	def test_a_pooled_dead_line_lands_and_owes_the_gateway_nothing(self):
		pooled = self.pooled_key()
		dead = [
			{
				"id": "r-pool",
				"line": json.dumps({"prefix": pooled, "fields": {"request_count": 1}}),
				"error": "x",
			}
		]
		self.assertEqual(self.pull({}, dead=dead), (1, {}, ["r-pool"], 0))
		self.assertEqual([row.drain_id for row in self.held(subscription_key=pooled)], ["dead:r-pool"])
		self.assertEqual(frappe.db.count("Cost Discrepancy", {"subscription_key": pooled}), 0)
