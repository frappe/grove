# Copyright (c) 2026, developers@frappe.io and Contributors
# See license.txt

from typing import ClassVar
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from grove.billing.doctype.model_pricing.test_model_pricing import enabled_pricing
from grove.catalog import seed
from grove.grove.doctype.model import model as model_module
from grove.grove.doctype.model_endpoint.model_endpoint import ENDPOINT_PATHS, get_endpoints
from grove.grove.doctype.model_id.model_id import ensure_model_id
from grove.grove.doctype.model_provider.test_model_provider import provider
from grove.patches.v1_0 import fill_model_endpoints


class TestPublishing(IntegrationTestCase):
	counter = 0

	def model(self):
		TestPublishing.counter += 1
		model_id = f"publish-{TestPublishing.counter}"
		return frappe.get_doc(
			{"doctype": "Model", "model_id": ensure_model_id(model_id), "hf_repo": f"org/{model_id}"}
		).insert(ignore_permissions=True)

	def served(self, is_served=True):
		return patch.object(model_module, "has_vendor_front", return_value=is_served)

	def test_a_model_is_born_unpublished(self):
		self.assertEqual(self.model().published, 0)

	def test_publishing_refuses_an_unpriced_model(self):
		doc = self.model()
		doc.published = 1
		with self.served(), self.assertRaisesRegex(frappe.ValidationError, "no Enabled Model Pricing"):
			doc.save()

	def test_publishing_refuses_a_model_nothing_serves(self):
		doc = self.model()
		enabled_pricing(doc.name, completion_tokens=0)
		doc.published = 1
		with self.served(False), self.assertRaisesRegex(frappe.ValidationError, "nothing serving it"):
			doc.save()

	def test_a_priced_served_model_publishes_by_hand_only(self):
		doc = self.model()
		enabled_pricing(doc.name, completion_tokens=0)
		with self.served():
			model_module.sync_published(doc.name)
			self.assertEqual(frappe.db.get_value("Model", doc.name, "published"), 0)
			doc.published = 1
			doc.save()
		self.assertEqual(frappe.db.get_value("Model", doc.name, "published"), 1)

	def test_a_model_nothing_serves_any_more_is_unpublished(self):
		doc = self.model()
		frappe.db.set_value("Model", doc.name, "published", 1)
		with self.served(False):
			model_module.sync_published(doc.name)
		self.assertEqual(frappe.db.get_value("Model", doc.name, "published"), 0)


class TestGranted(IntegrationTestCase):
	"""A route is not a grant: a published model no team's Allow or Model Group names reaches no key."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.model = (
			frappe.get_doc(
				{
					"doctype": "Model",
					"model_id": ensure_model_id("probe-granted"),
					"hf_repo": "org/probe-granted",
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		cls.group = (
			frappe.get_doc({"doctype": "Model Group", "__newname": "probe-granted-group"}).insert().name
		)
		cls.team = (
			frappe.get_doc({"doctype": "Grove Team", "__newname": "probe-granted"})
			.insert(ignore_permissions=True)
			.name
		)

	def is_granted(self):
		return frappe.get_doc("Model", self.model).is_granted

	def test_a_grant_is_an_allow_or_a_group_naming_it(self):
		self.assertFalse(self.is_granted())
		team = frappe.get_doc("Grove Team", self.team)
		team.model_groups = []
		team.append("deny", {"model": self.model})
		team.save()
		self.assertFalse(self.is_granted(), "a deny is not a grant")
		group = frappe.get_doc("Model Group", self.group)
		group.append("models", {"model": self.model})
		group.save()
		self.assertTrue(self.is_granted(), "a group names it, whoever is in it")
		group.models = []
		group.save()
		team.deny = []
		team.append("allow", {"model": self.model})
		team.save()
		self.assertTrue(self.is_granted(), "the team's own allow")
		team.allow = []
		team.save()
		self.assertFalse(self.is_granted())


class TestLoadPricing(IntegrationTestCase):
	RATES: ClassVar[list] = [
		{"counter": "prompt_tokens", "rate": 2.5},
		{"counter": "completion_tokens", "rate": 15},
	]

	def model(self, model_id):
		return frappe.get_doc(
			{"doctype": "Model", "model_id": ensure_model_id(model_id), "hf_repo": f"org/{model_id}"}
		).insert(ignore_permissions=True)

	def test_the_catalogs_rates_land_as_one_disabled_draft(self):
		doc = self.model("catalog-priced-7b")
		with patch.object(seed, "get_rates", return_value=self.RATES):
			self.assertTrue(doc.has_catalog_pricing)
			name = doc.load_pricing()
			self.assertIsNone(doc.load_pricing())
			self.assertFalse(doc.has_catalog_pricing)
		pricing = frappe.get_doc("Model Pricing", name)
		self.assertEqual(
			(pricing.status, [(row.counter, row.rate) for row in pricing.rates]),
			("Disabled", [("prompt_tokens", 2.5), ("completion_tokens", 15)]),
		)
		self.assertEqual(frappe.db.count("Model Pricing", {"model": doc.name}), 1)

	def test_a_model_the_catalog_does_not_price_throws(self):
		doc = self.model("catalog-unpriced-7b")
		self.assertFalse(doc.has_catalog_pricing)
		with self.assertRaisesRegex(frappe.ValidationError, "no pricing"):
			doc.load_pricing()


class TestModalities(IntegrationTestCase):
	counter = 0

	@classmethod
	def setUpClass(cls):
		"""Audio and Transcription, which the catalog does not seed."""
		super().setUpClass()
		for name, is_input, is_output in (("Audio", 1, 0), ("Transcription", 0, 1)):
			if not frappe.db.exists("Modality", name):
				modality = {"doctype": "Modality", "name": name, "is_input": is_input, "is_output": is_output}
				frappe.get_doc(modality).insert()

	def model(self, **lists):
		TestModalities.counter += 1
		model_id = f"modalities-{TestModalities.counter}"
		rows = {fieldname: [{"modality": word} for word in words] for fieldname, words in lists.items()}
		return frappe.get_doc(
			{"doctype": "Model", "model_id": ensure_model_id(model_id), "hf_repo": f"org/{model_id}", **rows}
		).insert(ignore_permissions=True)

	def lists(self, doc):
		lists = model_module.get_modalities([doc.name])[doc.name]
		return lists["input_modalities"], lists["output_modalities"]

	def test_a_blank_list_is_text(self):
		self.assertEqual(self.lists(self.model()), (["text"], ["text"]))
		self.assertEqual(self.lists(self.model(output_modalities=["Embeddings"])), (["text"], ["embeddings"]))

	def test_the_lists_hold_what_was_picked_in_its_order(self):
		doc = self.model(input_modalities=["Image", "Text", "File"], output_modalities=["Text", "Image"])
		self.assertEqual(self.lists(doc), (["image", "text", "file"], ["text", "image"]))

	def test_a_word_goes_only_in_the_list_it_is_for(self):
		with self.assertRaisesRegex(frappe.ValidationError, "not Embeddings"):
			self.model(input_modalities=["Text", "Embeddings"])
		with self.assertRaisesRegex(frappe.ValidationError, "not Audio"):
			self.model(output_modalities=["Audio"])

	def test_a_word_is_picked_once(self):
		with self.assertRaisesRegex(frappe.ValidationError, "once; not Text"):
			self.model(input_modalities=["Text", "Text"])

	def test_the_launch_config_carries_both_lists(self):
		doc = self.model(input_modalities=["Audio"], output_modalities=["Transcription"])
		config = model_module.launch_config(doc.name)
		self.assertEqual(
			(config["input_modalities"], config["output_modalities"]), (["audio"], ["transcription"])
		)


CHAT, MESSAGES = ("openai", "/v1/chat/completions"), ("anthropic", "/v1/messages")


class TestEndpoints(IntegrationTestCase):
	"""Where a model answers: its Endpoints rows, filled from the outputs when left blank."""

	counter = 0

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Modality", "Transcription"):
			frappe.get_doc({"doctype": "Modality", "name": "Transcription", "is_output": 1}).insert()
		openai, anthropic = "https://openai.endpoints.test", "https://anthropic.endpoints.test"
		cls.openai_only = provider("_T-endpoints-openai", base_url=openai).insert().name
		cls.dual = provider("_T-endpoints-dual", base_url=openai, anthropic_base_url=anthropic).insert().name
		cls.bare = provider("_T-endpoints-bare").insert().name

	def model(self, vendor=None, outputs=(), endpoints=()):
		TestEndpoints.counter += 1
		model_id = f"endpoints-{TestEndpoints.counter}"
		fields = {"provider": vendor} if vendor else {"hf_repo": f"org/{model_id}"}
		fields["output_modalities"] = [{"modality": word} for word in outputs]
		fields["endpoints"] = [{"dialect": dialect, "path": path} for dialect, path in endpoints]
		return frappe.get_doc({"doctype": "Model", "model_id": ensure_model_id(model_id), **fields}).insert(
			ignore_permissions=True
		)

	def rows(self, doc):
		return get_endpoints([doc.name])[doc.name]

	def test_a_blank_table_is_filled_from_the_outputs_on_the_apis_the_provider_runs(self):
		self.assertEqual(self.rows(self.model()), [CHAT, MESSAGES])
		self.assertEqual(self.rows(self.model(self.dual)), [CHAT, MESSAGES])
		self.assertEqual(self.rows(self.model(self.openai_only)), [CHAT])
		self.assertEqual(self.rows(self.model(self.bare)), [])
		embeddings = self.model(self.dual, outputs=["Embeddings"])
		self.assertEqual(self.rows(embeddings), [("openai", "/v1/embeddings")])
		speech = self.model(outputs=["Transcription"])
		self.assertEqual(
			self.rows(speech), [("openai", "/v1/audio/transcriptions"), ("openai", "/v1/audio/translations")]
		)

	def test_the_operators_rows_are_kept_and_only_an_emptied_table_is_filled_again(self):
		doc = self.model(self.dual, endpoints=[MESSAGES])
		self.assertEqual(self.rows(doc), [MESSAGES])
		doc.endpoints = []
		doc.save()
		self.assertEqual(self.rows(doc), [CHAT, MESSAGES])

	def test_a_provider_given_a_url_later_moves_no_model(self):
		doc = self.model(self.openai_only)
		self.addCleanup(frappe.db.set_value, "Model Provider", self.openai_only, "anthropic_base_url", None)
		frappe.db.set_value("Model Provider", self.openai_only, "anthropic_base_url", "https://later.test")
		doc.reload().save()
		self.assertEqual(self.rows(doc), [CHAT])

	def test_a_path_goes_under_its_own_api_once(self):
		with self.assertRaisesRegex(frappe.ValidationError, "not a path of the anthropic API"):
			self.model(endpoints=[("anthropic", "/v1/embeddings")])
		with self.assertRaisesRegex(frappe.ValidationError, "twice"):
			self.model(endpoints=[CHAT, CHAT])

	def test_the_form_offers_the_paths_the_check_knows(self):
		meta = frappe.get_meta("Model Endpoint")

		def options(fieldname):
			return [option for option in meta.get_field(fieldname).options.split("\n") if option]

		self.assertEqual(options("dialect"), list(ENDPOINT_PATHS))
		self.assertEqual(
			sorted(options("path")), sorted(path for paths in ENDPOINT_PATHS.values() for path in paths)
		)

	def test_publishing_a_vendor_model_needs_an_endpoint_its_provider_runs(self):
		doc = self.model(self.openai_only, endpoints=[MESSAGES])
		enabled_pricing(doc.name, completion_tokens=0)
		doc.reload().published = 1
		with self.assertRaisesRegex(frappe.ValidationError, "lists no endpoint on an API"):
			doc.save()
		doc.reload().published = 1
		doc.append("endpoints", {"dialect": "openai", "path": "/v1/chat/completions"})
		doc.save()
		self.assertEqual(frappe.db.get_value("Model", doc.name, "published"), 1)

	def test_the_patch_fills_a_model_with_no_rows_and_touches_nothing_else(self):
		blank, kept = self.model(self.dual), self.model(self.dual, endpoints=[MESSAGES])
		frappe.db.delete("Model Endpoint", {"parent": blank.name})
		modified = frappe.db.get_value("Model", blank.name, "modified")
		fill_model_endpoints.execute()
		self.assertEqual(self.rows(blank), [CHAT, MESSAGES])
		self.assertEqual(self.rows(kept), [MESSAGES])
		self.assertEqual(frappe.db.get_value("Model", blank.name, "modified"), modified)


class TestReasoningEfforts(IntegrationTestCase):
	counter = 0

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		for rank, word in enumerate(("none", "low", "high")):
			if not frappe.db.exists("Reasoning Effort", word):
				frappe.get_doc({"doctype": "Reasoning Effort", "name": word, "rank": rank}).insert()

	def model(self, *efforts):
		TestReasoningEfforts.counter += 1
		model_id = f"efforts-{TestReasoningEfforts.counter}"
		return frappe.get_doc(
			{
				"doctype": "Model",
				"model_id": ensure_model_id(model_id),
				"hf_repo": f"org/{model_id}",
				"supported_reasoning_efforts": [{"reasoning_effort": word} for word in efforts],
			}
		).insert(ignore_permissions=True)

	def test_they_are_listed_lowest_rank_first_whatever_the_pick_order(self):
		doc = self.model("high", "none", "low")
		self.assertEqual(model_module.get_reasoning_efforts([doc.name]), {doc.name: ["none", "low", "high"]})

	def test_a_model_with_none_is_absent(self):
		self.assertEqual(model_module.get_reasoning_efforts([self.model().name]), {})

	def test_an_effort_is_picked_once(self):
		with self.assertRaisesRegex(frappe.ValidationError, "once; not low"):
			self.model("low", "low")

	def test_the_fallback_effort_is_one_the_model_lists(self):
		doc = self.model("none", "low")
		doc.fallback_reasoning_effort = "low"
		doc.save(ignore_permissions=True)
		doc.fallback_reasoning_effort = "high"
		with self.assertRaisesRegex(frappe.ValidationError, "high is not one of"):
			doc.save(ignore_permissions=True)

	def test_an_unknown_effort_is_refused(self):
		with self.assertRaises(frappe.LinkValidationError):
			self.model("ultra")
