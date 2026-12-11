# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

from grove.access import validate_model_geography
from grove.infrastructure.doctype.geography.geography import default_geography

MAX_FALLBACKS = 10


class ModelFallback(Document):
	"""The operator's stand-ins for one model in one geography, nearest first. The gateway is given
	the list on the model's route rows and uses it only for a request that sends
	`server_fallbacks: true`, handing the request to at most 3 of them (pathway's `MaxFallbacks`)."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from grove.grove.doctype.model_fallback_row.model_fallback_row import ModelFallbackRow

		fallbacks: DF.Table[ModelFallbackRow]
		geography: DF.Link
		model: DF.Link
		model_key: DF.Data | None
	# end: auto-generated types

	def before_validate(self):
		if not self.geography:
			self.geography = default_geography()

	def validate(self):
		validate_model_geography([frappe._dict(model=self.model), *self.fallbacks], self.geography)
		self.set_priorities()
		self.validate_fallbacks()
		self.validate_endpoints()

	def set_priorities(self):
		"""Priority is the order: a blank one goes last, and the rows are kept sorted by it so the
		grid reads top to bottom as the gateway tries them."""
		highest = max((row.priority or 0 for row in self.fallbacks), default=0)
		for row in self.fallbacks:
			if not row.priority:
				highest += 1
				row.priority = highest
		self.fallbacks.sort(key=lambda row: row.priority)
		for idx, row in enumerate(self.fallbacks, start=1):
			row.idx = idx

	def validate_fallbacks(self):
		models = [row.model for row in self.fallbacks]
		if self.model in models:
			frappe.throw("A model cannot stand in for itself.")
		if len(models) != len(set(models)):
			frappe.throw("Fallbacks lists a model twice.")
		if len(models) > MAX_FALLBACKS:
			frappe.throw(f"Fallbacks takes at most {MAX_FALLBACKS} models; the gateway tries 3 per request.")
		priorities = [row.priority for row in self.fallbacks]
		repeated = sorted({priority for priority in priorities if priorities.count(priority) > 1})
		if repeated:
			frappe.throw(
				f"Priority {repeated[0]} is used twice. Each stand-in has its own: the order is the ranking."
			)

	def validate_endpoints(self):
		"""A stand-in is sent the caller's body on the caller's path, so one that shares no endpoint
		with the model here could never answer for it. One that shares some is saved, and the
		operator told which of the model's endpoints it leaves out."""
		from grove.pathway.routes import get_served_endpoints, models_in

		names = [self.model, *(row.model for row in self.fallbacks)]
		models = [model for model in models_in(self.geography) if model.name in names]
		key_of = {model.name: model.model_key for model in models}
		served = get_served_endpoints(models, self.geography)
		own = served.get(self.model, [])
		if not own:
			frappe.throw(f"{key_of.get(self.model, self.model)} answers on no endpoint in {self.geography}.")
		stand_ins = {key_of[row.model]: served[row.model] for row in self.fallbacks}
		strangers = [key for key, endpoints in stand_ins.items() if not set(own) & set(endpoints)]
		if strangers:
			frappe.throw(
				f"{', '.join(strangers)} shares no endpoint with {key_of[self.model]} in "
				f"{self.geography}, so it could never stand in for it."
			)
		gaps = [
			f"{dialect} {path}: {', '.join(covering) or 'no stand-in'}"
			for dialect, path in own
			if len(covering := [key for key, endpoints in stand_ins.items() if (dialect, path) in endpoints])
			< len(stand_ins)
		]
		if gaps:
			frappe.msgprint(
				"Not every stand-in answers on every endpoint of the model. Who stands in where:<br>"
				+ "<br>".join(gaps),
				title="Fallbacks",
				indicator="orange",
			)


def get_fallbacks(geography):
	"""{model key: its stand-ins' keys in Priority order} for every Model Fallback of `geography`."""
	docs = dict(
		frappe.get_all(
			"Model Fallback", filters={"geography": geography}, fields=["name", "model_key"], as_list=True
		)
	)
	rows = frappe.get_all(
		"Model Fallback Row",
		filters={"parenttype": "Model Fallback", "parent": ("in", list(docs))},
		fields=["parent", "model_key"],
		order_by="parent, priority",
	)
	fallbacks = {}
	for row in rows:
		fallbacks.setdefault(docs[row.parent], []).append(row.model_key)
	return fallbacks


def on_doctype_update():
	frappe.db.add_unique("Model Fallback", ["model", "geography"], constraint_name="unique_model_geography")
