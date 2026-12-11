# Copyright (c) 2026, Frappe and contributors
# See license.txt

import frappe
from frappe.tests import IntegrationTestCase

from grove.grove.doctype.model_fallback.model_fallback import MAX_FALLBACKS, get_fallbacks
from grove.grove.doctype.model_provider.test_model_provider import (
	keyed_provider,
	our_model,
	provider,
	vendor_model,
)
from grove.infrastructure.doctype.geography.test_geography import make_test_geography


class TestModelFallback(IntegrationTestCase):
	"""The operator's stand-ins for a model: ranked by Priority, each able to answer for it."""

	counter = 0

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.here, cls.away = make_test_geography("fallback-here"), make_test_geography("fallback-away")
		openai, anthropic = "https://openai.fallback.test", "https://anthropic.fallback.test"
		vendors = {
			"openai": {"base_url": openai},
			"anthropic": {"anthropic_base_url": anthropic},
			"dual": {"base_url": openai, "anthropic_base_url": anthropic},
		}
		for name, urls in vendors.items():
			vendor = keyed_provider(f"_T-fallback-{name}", geography=cls.here, **urls)
			setattr(cls, name, vendor.name)
		cls.keyless = provider("_T-fallback-keyless", geography=cls.here, base_url=openai).insert().name
		cls.elsewhere = keyed_provider("_T-fallback-away", geography=cls.away, base_url=openai).name

	def model(self, vendor=None):
		TestModelFallback.counter += 1
		model_id = f"fallback-probe-{TestModelFallback.counter}"
		doc = vendor_model(model_id, vendor) if vendor else our_model(model_id)
		return doc.insert().name

	def fallback(self, model, *stand_ins, geography=None):
		"""`stand_ins` are Model names, or (Model name, priority)."""
		pairs = [stand_in if isinstance(stand_in, tuple) else (stand_in, None) for stand_in in stand_ins]
		rows = [{"model": name, "priority": priority} for name, priority in pairs]
		fields = {"model": model, "geography": geography or self.here, "fallbacks": rows}
		return frappe.get_doc({"doctype": "Model Fallback", **fields})

	@staticmethod
	def key(model):
		return frappe.db.get_value("Model", model, "model_key")

	def pushed(self, model):
		return get_fallbacks(self.here).get(self.key(model))

	def test_the_gateway_gets_them_in_priority_order_whatever_the_row_order(self):
		model, second, first, third = (self.model() for _ in range(4))
		doc = self.fallback(model, (second, 2), (first, 1), (third, 30)).insert()
		ranked = [self.key(first), self.key(second), self.key(third)]
		self.assertEqual(self.pushed(model), ranked)
		self.assertEqual([row.model for row in doc.fallbacks], [first, second, third])
		self.assertEqual([row.idx for row in doc.fallbacks], [1, 2, 3])
		self.assertNotIn(self.key(model), get_fallbacks(self.away))

		doc.fallbacks[2].priority = 1
		doc.fallbacks[0].priority = 5
		doc.save()
		self.assertEqual(self.pushed(model), [self.key(third), self.key(second), self.key(first)])

	def test_a_blank_priority_goes_last(self):
		model, ranked, blank, later = (self.model() for _ in range(4))
		doc = self.fallback(model, blank, (ranked, 4), later).insert()
		self.assertEqual(
			[(row.model, row.priority) for row in doc.fallbacks], [(ranked, 4), (blank, 5), (later, 6)]
		)

	def test_a_priority_is_used_once(self):
		model, one, other = (self.model() for _ in range(3))
		with self.assertRaisesRegex(frappe.ValidationError, "Priority 2 is used twice"):
			self.fallback(model, (one, 2), (other, 2)).insert()

	def test_a_model_stands_in_once_and_never_for_itself(self):
		model, stand_in = self.model(), self.model()
		with self.assertRaisesRegex(frappe.ValidationError, "stand in for itself"):
			self.fallback(model, model).insert()
		with self.assertRaisesRegex(frappe.ValidationError, "twice"):
			self.fallback(model, stand_in, stand_in).insert()

	def test_the_list_holds_more_than_a_request_tries_up_to_its_cap(self):
		model, *stand_ins = (self.model() for _ in range(MAX_FALLBACKS + 2))
		with self.assertRaisesRegex(frappe.ValidationError, f"at most {MAX_FALLBACKS}"):
			self.fallback(model, *stand_ins).insert()
		self.fallback(model, *stand_ins[:MAX_FALLBACKS]).insert()
		self.assertEqual(len(self.pushed(model)), MAX_FALLBACKS)

	def test_a_vendor_model_of_another_geography_is_refused_on_either_side(self):
		here, away = self.model(self.openai), self.model(self.elsewhere)
		with self.assertRaises(frappe.ValidationError):
			self.fallback(here, away).insert()
		with self.assertRaises(frappe.ValidationError):
			self.fallback(away, here).insert()

	def test_a_stand_in_shares_an_endpoint_with_the_model(self):
		chat, messages, both = self.model(self.openai), self.model(self.anthropic), self.model(self.dual)
		with self.assertRaisesRegex(frappe.ValidationError, f"{self.key(messages)} shares no endpoint"):
			self.fallback(chat, both, messages).insert()
		self.fallback(chat, both, self.model()).insert()
		self.fallback(messages, both).insert()

	def test_a_model_nothing_can_dial_here_neither_has_nor_is_a_stand_in(self):
		undialled, chat = self.model(self.keyless), self.model(self.openai)
		with self.assertRaisesRegex(frappe.ValidationError, "shares no endpoint"):
			self.fallback(chat, undialled).insert()
		with self.assertRaisesRegex(frappe.ValidationError, "answers on no endpoint"):
			self.fallback(undialled, chat).insert()

	def test_the_operator_is_told_which_endpoint_a_stand_in_leaves_out(self):
		ours, chat, both = self.model(), self.model(self.openai), self.model(self.dual)
		frappe.clear_messages()
		self.fallback(ours, both).insert()
		self.assertEqual(frappe.get_message_log(), [])
		self.fallback(both, chat, ours).insert()
		[message] = frappe.get_message_log()
		self.assertIn(f"anthropic /v1/messages: {self.key(ours)}<br>", message["message"] + "<br>")
		self.assertNotIn("openai /v1/chat/completions", message["message"])

	def test_one_list_per_model_per_geography(self):
		model, stand_in = self.model(), self.model()
		self.fallback(model, stand_in).insert()
		with self.assertRaises(frappe.UniqueValidationError):
			self.fallback(model, stand_in).insert()
		self.fallback(model, stand_in, geography=self.away).insert()

	def test_a_list_saved_without_a_geography_is_the_default_ones(self):
		doc = frappe.get_doc(
			{"doctype": "Model Fallback", "model": self.model(), "fallbacks": [{"model": self.model()}]}
		).insert()
		self.assertEqual(doc.geography, frappe.db.get_value("Geography", {"is_default": 1}))
