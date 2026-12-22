# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""Site-backed — the flag decides whether a model under a provider can be published or deployed at
all, and that is a real insert and a real db write."""

from unittest.mock import Mock, patch

import frappe
from frappe.tests import IntegrationTestCase

from grove.grove.doctype.model_id.model_id import ensure_model_id
from grove.grove.doctype.model_provider import model_provider
from grove.grove.doctype.model_provider.model_provider import self_hosted_provider
from grove.infrastructure.doctype.geography.test_geography import make_test_geography


def self_hosted_provider_name():
	"""What the Self Hosted provider is called: its record is named by hash."""
	return frappe.db.get_value("Model Provider", self_hosted_provider(), "provider_name")


def provider(provider_name, **fields):
	if not fields.get("is_self_hosted"):
		fields.setdefault("geography", make_test_geography())
	return frappe.get_doc({"doctype": "Model Provider", "provider_name": provider_name, **fields})


def add_key(provider, api_key="k", title="key", **fields):
	key = {"model_provider": provider.name, "title": title, "api_key": api_key, **fields}
	return frappe.get_doc({"doctype": "Model Provider Key", **key}).insert()


def keyed_provider(provider_name, api_key="k", **fields):
	doc = provider(provider_name, **fields).insert()
	add_key(doc, api_key)
	return doc


def vendor_model(model_id, provider):
	"""A model nobody hosts: no HF Repo anywhere, which is the point."""
	return frappe.get_doc({"doctype": "Model", "model_id": ensure_model_id(model_id), "provider": provider})


def our_model(model_id):
	"""A model under the Self Hosted provider, named there by leaving the provider blank."""
	return frappe.get_doc(
		{"doctype": "Model", "model_id": ensure_model_id(model_id), "hf_repo": "probe/Repo"}
	)


class TestWhatAVendorModelNeeds(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		"""One provider for the class: the rollback is once at the end, not between tests."""
		super().setUpClass()
		cls.vendor = keyed_provider("_T-probe-vendor", base_url="https://api.probe.test")

	def test_it_needs_no_hf_repo(self):
		doc = vendor_model("probe-sonnet", self.vendor.name).insert()
		self.assertFalse(doc.hf_repo)

	def test_it_is_not_published_until_someone_ticks_it(self):
		doc = vendor_model("probe-published", self.vendor.name).insert()
		self.assertFalse(doc.published)
		doc.published = 1
		with self.assertRaises(frappe.ValidationError):
			doc.save()

	def test_the_host_only_operations_refuse_it_by_name(self):
		doc = vendor_model("probe-buttons", self.vendor.name).insert()
		for operation in (doc.fetch_architecture, doc.mirror_weights):
			with self.subTest(operation.__name__), self.assertRaises(frappe.ValidationError) as caught:
				operation()
			self.assertIn(self.vendor.provider_name, str(caught.exception))

	def test_nothing_of_ours_will_deploy_it(self):
		model = vendor_model("probe-undeployable", self.vendor.name).insert()
		for doc in (
			{"doctype": "Model Deployment", "model": model.name},
			{"doctype": "Pod", "name": "probe-vendor-pod", "model": model.name},
		):
			with self.subTest(doc["doctype"]), self.assertRaises(frappe.ValidationError) as caught:
				frappe.get_doc(doc).insert()
			self.assertIn(self.vendor.provider_name, str(caught.exception))

	def test_one_of_ours_still_needs_a_repo(self):
		with self.assertRaises(frappe.MandatoryError):
			vendor_model("probe-ours", self_hosted_provider()).insert()


class TestTheFlagSaysWhoIsOurs(IntegrationTestCase):
	def test_a_model_under_an_unflagged_provider_is_a_vendors(self):
		theirs = provider("_T-probe-unflagged").insert()
		doc = vendor_model("probe-unflagged-model", theirs.name).insert()
		self.assertFalse(doc.published)
		self.assertFalse(doc.provider_is_self_hosted)

	def test_a_model_under_the_flagged_provider_is_ours(self):
		doc = our_model("probe-ours-mirror").insert()
		self.assertEqual(self_hosted_provider(), doc.provider)
		self.assertTrue(doc.provider_is_self_hosted)


class TestOneProviderIsSelfHosted(IntegrationTestCase):
	def test_a_second_one_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as caught:
			provider("_T-probe-second-ours", is_self_hosted=1).insert()
		self.assertIn(self_hosted_provider_name(), str(caught.exception))

	def test_it_dials_nothing(self):
		with self.assertRaises(frappe.ValidationError) as caught:
			provider("probe-dialer", is_self_hosted=1, base_url="https://api.probe.test").insert()
		self.assertIn("Self Hosted", str(caught.exception))

	def test_it_keeps_nothing_and_a_vendor_says_so_itself(self):
		ours = frappe.get_doc("Model Provider", self_hosted_provider())
		ours.zero_data_retention = 0
		ours.save()
		self.assertTrue(ours.zero_data_retention)
		self.assertFalse(provider("_T-probe-keeper").insert().zero_data_retention)
		self.assertTrue(provider("_T-probe-forgetter", zero_data_retention=1).insert().zero_data_retention)


class TestExtraHeaders(IntegrationTestCase):
	"""One name per test: the class rolls back once at the end, and a sibling refusal would stand
	in for the header one."""

	def headed(self, name, *rows):
		extra_headers = [{"header": header, "value": value} for header, value in rows]
		return provider(name, base_url="https://api.probe.test", extra_headers=extra_headers)

	def test_the_rows_are_read_as_the_dict_the_gateway_gets(self):
		doc = self.headed("_T-probe-headed", ("anthropic-beta", "beta-1"), ("X-Probe", "1")).insert()
		self.assertEqual({"anthropic-beta": "beta-1", "X-Probe": "1"}, doc.headers)
		self.assertEqual({}, provider("_T-probe-bare", base_url="https://api.probe.test").headers)

	def test_anything_but_a_header_a_vendor_could_read_is_refused(self):
		for header, value in (("bad name", "x"), ("X-Probe", "two\nlines")):
			with self.subTest(header), self.assertRaises(frappe.ValidationError) as caught:
				self.headed("_T-probe-misheaded", (header, value)).insert()
			self.assertIn("Extra Headers", str(caught.exception))
		with self.assertRaises(frappe.ValidationError) as caught:
			self.headed("_T-probe-twice-headed", ("X-Probe", "1"), ("x-probe", "2")).insert()
		self.assertIn("listed twice", str(caught.exception))

	def test_the_credential_is_the_gateways(self):
		for name in ("Authorization", "x-api-key", "X-API-KEY"):
			with self.subTest(name), self.assertRaises(frappe.ValidationError) as caught:
				self.headed("_T-probe-keyed", (name, "k")).insert()
			self.assertIn("gateway's to set", str(caught.exception))


class TestExtraBody(IntegrationTestCase):
	"""One name per test, as for the headers."""

	def bodied(self, name, *rows):
		extra_body = [{"field": field, "value": value, "add_if_absent": add} for field, value, add in rows]
		return provider(name, base_url="https://api.probe.test", extra_body=extra_body)

	def test_the_rows_are_read_as_the_list_the_gateway_gets(self):
		doc = self.bodied("_T-probe-bodied", ("inference_geo", '"us"', 1), ("store", "false", 0)).insert()
		self.assertEqual(
			[
				{"field": "inference_geo", "value": "us", "add_if_absent": True},
				{"field": "store", "value": False, "add_if_absent": False},
			],
			doc.body,
		)
		self.assertEqual([], provider("_T-probe-bodiless", base_url="https://api.probe.test").body)

	def test_a_value_that_is_not_json_or_a_field_listed_twice_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as caught:
			self.bodied("_T-probe-misbodied", ("inference_geo", "us", 1)).insert()
		self.assertIn("JSON value", str(caught.exception))
		twice = (("inference_geo", '"us"', 1), ("inference_geo", '"global"', 1))
		with self.assertRaises(frappe.ValidationError) as caught:
			self.bodied("_T-probe-twice-bodied", *twice).insert()
		self.assertIn("listed twice", str(caught.exception))

	def test_the_model_and_the_stream_are_the_gateways(self):
		for field in ("model", "stream"):
			with self.subTest(field), self.assertRaises(frappe.ValidationError) as caught:
				self.bodied("_T-probe-modelled", (field, "true", 1)).insert()
			self.assertIn("gateway's to set", str(caught.exception))


class TestOneNameAcrossGeographies(IntegrationTestCase):
	"""A vendor is one record per geography under one name, so the model id is the same everywhere."""

	def test_a_second_geography_shares_the_name(self):
		first = provider("_T-probe-shared").insert()
		second = provider("_T-probe-shared", geography=make_test_geography("test-2")).insert()
		self.assertEqual(first.provider_name, second.provider_name)
		self.assertNotIn("_T-probe-shared", (first.name, second.name))

	def test_the_display_name_is_the_names_not_the_records(self):
		first = provider("_T-probe-labelled", display_name="Probe Labelled").insert()
		second = provider("_T-probe-labelled", geography=make_test_geography("test-2")).insert()
		self.assertEqual("Probe Labelled", second.display_name)
		second.display_name = "Probe Relabelled"
		second.save()
		self.assertEqual(
			"Probe Relabelled", frappe.db.get_value("Model Provider", first.name, "display_name")
		)

	def test_a_geography_holds_one_record_per_name(self):
		provider("_T-probe-twice").insert()
		with self.assertRaises(frappe.ValidationError) as caught:
			provider("_T-probe-twice").insert()
		self.assertIn("_T-probe-twice", str(caught.exception))

	def test_the_database_refuses_the_pair_too(self):
		"""validate reads before it writes, so two inserts at once both pass it."""
		provider("_T-probe-raced").insert()
		twin = provider("_T-probe-raced")
		twin.flags.ignore_validate = True
		with self.assertRaises(frappe.UniqueValidationError):
			twin.insert()

	def test_a_vendor_cannot_take_our_name(self):
		ours = frappe.db.get_value("Model Provider", self_hosted_provider(), "provider_name")
		with self.assertRaises(frappe.ValidationError):
			provider(ours).insert()

	def test_a_model_moves_only_between_records_of_its_own_name(self):
		first = provider("_T-probe-moves").insert()
		sibling = provider("_T-probe-moves", geography=make_test_geography("test-2")).insert()
		stranger = provider("_T-probe-stranger").insert()
		doc = vendor_model("probe-moved", first.name).insert()
		self.assertEqual("_T-probe-moves/probe-moved", doc.model_key)
		doc.provider = sibling.name
		doc.save()
		doc.provider = stranger.name
		with self.assertRaises(frappe.CannotChangeConstantError):
			doc.save()


class TestWithNoSelfHostedProvider(IntegrationTestCase):
	"""The flag cleared for the class; the rollback puts it back."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.db.set_value("Model Provider", self_hosted_provider(), "is_self_hosted", 0)

	def test_a_blank_provider_has_nothing_to_default_to(self):
		with self.assertRaises(frappe.ValidationError):
			our_model("probe-orphan").insert()

	def test_flagging_a_provider_reaches_the_models_under_it(self):
		ours = provider("_T-probe-newly-ours").insert()
		doc = vendor_model("probe-follows-flag", ours.name).insert()
		self.assertFalse(doc.provider_is_self_hosted)
		ours.is_self_hosted = 1
		ours.save()
		self.assertTrue(frappe.db.get_value("Model", doc.name, "provider_is_self_hosted"))


class TestFetchModels(IntegrationTestCase):
	def fetch(self, vendor, answers):
		"""`answers`: {url: one body, or the bodies of successive pages}. Returns (result, calls)."""
		calls = []

		def get(url, headers, params, timeout):
			calls.append((url, headers, dict(params)))
			pages = answers[url]
			body = pages.pop(0) if isinstance(pages, list) else pages
			return Mock(ok=True, status_code=200, json=lambda: body)

		with patch.object(model_provider.requests, "get", side_effect=get):
			return vendor.fetch_models(), calls

	def test_an_openai_front_is_asked_with_a_bearer(self):
		vendor = keyed_provider("_T-probe-lister", base_url="https://api.lister.test/")
		url = "https://api.lister.test/v1/models"
		result, calls = self.fetch(vendor, {url: {"object": "list", "data": [{"id": "b"}, {"id": "a"}]}})
		self.assertEqual(calls, [(url, {"Authorization": "Bearer k"}, {})])
		self.assertEqual(result, {"new": ["a", "b"], "held": []})

	def test_an_anthropic_front_is_asked_with_its_headers_and_paged(self):
		vendor = keyed_provider("_T-probe-pager", anthropic_base_url="https://api.pager.test")
		url = "https://api.pager.test/v1/models"
		result, calls = self.fetch(
			vendor,
			{
				url: [
					{"data": [{"id": "claude-a"}], "has_more": True, "last_id": "claude-a"},
					{"data": [{"id": "claude-b"}], "has_more": False, "last_id": "claude-b"},
				]
			},
		)
		headers = {"x-api-key": "k", "anthropic-version": "2023-06-01"}
		self.assertEqual(
			calls,
			[(url, headers, {"limit": 1000}), (url, headers, {"limit": 1000, "after_id": "claude-a"})],
		)
		self.assertEqual(result["new"], ["claude-a", "claude-b"])

	def test_a_dual_front_is_asked_on_its_openai_side_and_held_ids_are_set_apart(self):
		# DeepSeek's Anthropic shim has no /v1/models; the OpenAI front lists the same vendor.
		vendor = keyed_provider(
			"_T-probe-dual-list",
			base_url="https://api.dual.test",
			anthropic_base_url="https://api.dual.test/anthropic",
		)
		vendor_model("held-plain", vendor.name).insert()
		frappe.get_doc(
			{
				"doctype": "Model",
				"provider": vendor.name,
				"model_id": ensure_model_id("held-dated"),
				"upstream_model_id": "Held-Dated-20250101",
			}
		).insert()
		listing = {"data": [{"id": "held-plain"}, {"id": "Held-Dated-20250101"}, {"id": "fresh"}]}
		result, calls = self.fetch(vendor, {"https://api.dual.test/v1/models": listing})
		self.assertEqual([url for url, _, _ in calls], ["https://api.dual.test/v1/models"])
		self.assertEqual(result, {"new": ["fresh"], "held": ["Held-Dated-20250101", "held-plain"]})

	def test_a_refusal_names_the_provider(self):
		vendor = keyed_provider("_T-probe-refused", base_url="https://api.refused.test")
		answer = Mock(ok=False, status_code=401, text="invalid key")
		with patch.object(model_provider.requests, "get", return_value=answer):
			with self.assertRaises(frappe.ValidationError) as caught:
				vendor.fetch_models()
		self.assertIn("_T-probe-refused answered 401", str(caught.exception))

	def test_a_record_with_nothing_to_dial_is_refused(self):
		vendor = provider("_T-probe-mute").insert()
		with self.assertRaises(frappe.ValidationError):
			vendor.fetch_models()

	def test_picked_ids_become_unpublished_models_under_the_record(self):
		vendor = keyed_provider("_T-probe-adder", base_url="https://api.adder.test")
		picked = {"gpt-4o": "gpt-4o", "GPT 4o Mini": "GPT 4o Mini", "org/Model": "org/Model", "x-2025": "x"}
		keys = vendor.add_models(picked)
		self.assertTrue(frappe.db.exists("Model ID", "gpt-4o-mini"))
		self.assertEqual(
			keys,
			[
				"_T-probe-adder/gpt-4o",
				"_T-probe-adder/gpt-4o-mini",
				"_T-probe-adder/org-model",
				"_T-probe-adder/x",
			],
		)
		rows = frappe.get_all(
			"Model",
			filters={"provider": vendor.name},
			fields=["model_key", "upstream_model_id", "published"],
			order_by="model_key",
		)
		self.assertEqual(
			[(row.model_key, row.upstream_model_id or None, row.published) for row in rows],
			[
				("_T-probe-adder/gpt-4o", None, 0),
				("_T-probe-adder/gpt-4o-mini", "GPT 4o Mini", 0),
				("_T-probe-adder/org-model", "org/Model", 0),
				("_T-probe-adder/x", "x-2025", 0),
			],
		)
