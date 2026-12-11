"""Model rows as `models_in` reads them, for the route tests that mock `frappe.get_all`. A fixture
names its docs by the key for readability; `model_key` is set from the name unless given. What a
model takes and gives rides on the fixture as two lists, text unless given; `modality_rows` turns
them into the child rows the code reads, each naming its Modality record (`Text` for `text`).
Reasoning efforts ride the same way, a list in rank order; `reasoning_effort_rows` makes their rows.
Endpoints are a list of (API, path) under `endpoints`; a fixture without one has what a blank table
is filled with for its outputs, on both APIs. `endpoint_rows` makes their rows."""

from grove.catalog.seed import MODALITY_FIELDS
from grove.grove.doctype.model_endpoint.model_endpoint import OUTPUT_ENDPOINTS


def model_row(name, provider_name="frappe", geography=None, **fields):
	self_hosted = provider_name == "frappe"
	return {
		"name": name,
		"model_key": fields.pop("model_key", name),
		"provider_name": provider_name,
		"is_self_hosted": self_hosted,
		"geography": None if self_hosted else (geography or "in"),
		"published": 1,
		"input_modalities": ["text"],
		"output_modalities": ["text"],
		"supported_reasoning_efforts": [],
		**fields,
	}


def modality_rows(models):
	return [
		{"parent": model["name"], "parentfield": fieldname, "modality": word.capitalize()}
		for model in models
		for fieldname in MODALITY_FIELDS
		for word in model[fieldname]
	]


def endpoint_rows(models):
	"""The rows as `get_endpoints` reads them."""
	return [
		{"parent": model["name"], "dialect": dialect, "path": path}
		for model in models
		for dialect, path in model.get("endpoints", default_endpoints(model))
	]


def default_endpoints(model):
	return [
		pair for word in model["output_modalities"] for pair in OUTPUT_ENDPOINTS.get(word.capitalize(), ())
	]


def reasoning_effort_rows(models):
	"""The rows as `get_reasoning_efforts` reads them, each with its effort's rank: its place in the list."""
	return [
		{"parent": model["name"], "reasoning_effort": word, "rank": rank}
		for model in models
		for rank, word in enumerate(model["supported_reasoning_efforts"])
	]


def placement(model, **fields):
	"""A replica or pod row: links the doc and carries its fetched key."""
	return {"model": model, "model_key": model, **fields}
