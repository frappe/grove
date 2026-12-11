# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

# The paths the gateway gates, under the API each belongs to (pathway's `endpointOutputs`). A new
# path goes here, in the Path options and in pathway.
ENDPOINT_PATHS = {
	"openai": (
		"/v1/chat/completions",
		"/v1/embeddings",
		"/v1/audio/transcriptions",
		"/v1/audio/translations",
	),
	"anthropic": ("/v1/messages",),
}

# What a blank table is filled with, by Output Modality: where the gateway let a model answer
# when it read the outputs instead of this table.
OUTPUT_ENDPOINTS = {
	"Text": (("openai", "/v1/chat/completions"), ("anthropic", "/v1/messages")),
	"Embeddings": (("openai", "/v1/embeddings"),),
	"Transcription": (("openai", "/v1/audio/transcriptions"), ("openai", "/v1/audio/translations")),
}


class ModelEndpoint(Document):
	"""One endpoint a Model answers on: an API and a path under it."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		dialect: DF.Literal["", "openai", "anthropic"]
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		path: DF.Literal[
			"",
			"/v1/chat/completions",
			"/v1/embeddings",
			"/v1/audio/transcriptions",
			"/v1/audio/translations",
			"/v1/messages",
		]
	# end: auto-generated types


def get_endpoints(models):
	"""{Model doc: [(API, path), ...]} in the order written. Every doc named is there."""
	rows = frappe.get_all(
		"Model Endpoint",
		filters={"parenttype": "Model", "parent": ("in", list(models))},
		fields=["parent", "dialect", "path"],
		order_by="idx",
	)
	endpoints = {model: [] for model in models}
	for row in rows:
		endpoints.setdefault(row.parent, []).append((row.dialect, row.path))
	return endpoints
