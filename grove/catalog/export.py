"""Rewrites `catalog.json` from a site. Run by hand:
`bench --site <site> execute grove.catalog.export.write`."""

import json
from pathlib import Path

import frappe

from grove.access import LIMIT_TABLES, limit_entries, model_rows
from grove.billing.pricing import CounterTable
from grove.catalog.seed import CATALOG, get_model_key
from grove.grove.doctype.model.model import get_modality_names, get_reasoning_efforts
from grove.grove.doctype.model_endpoint.model_endpoint import get_endpoints
from grove.infrastructure.doctype.geography.geography import default_geography

MAIN = "Main"
PROVIDER_FIELDS = (
	"provider_name",
	"display_name",
	"is_self_hosted",
	"zero_data_retention",
	"base_url",
	"anthropic_base_url",
)
MODEL_FIELDS = ("model_id", "upstream_model_id", "fallback_reasoning_effort")


def write(path=None):
	"""Sorted and indented, so a second export of an unchanged site is an empty diff."""
	models = get_models()
	catalog = {
		"counters": get_counters(),
		"geographies": [{"name": MAIN}],
		"modalities": get_modalities(),
		"reasoning_efforts": get_reasoning_effort_records(),
		"cloud_providers": get_cloud_providers(),
		"regions": get_regions(),
		"providers": get_providers(),
		"denied_tools": get_denied_tools(),
		"models": models,
		"model_groups": get_model_groups(models),
		"tiers": get_tiers(),
		"default_tier": frappe.db.get_single_value("Grove Settings", "default_tier") or "",
	}
	Path(path or CATALOG).write_text(json.dumps(catalog, indent=1, sort_keys=True) + "\n")


def get_tiers():
	rows = limit_entries("Tier")
	tiers = frappe.get_all("Tier", fields=["name", "spend_limit", "limit_scope"], order_by="name")
	return [
		{
			"name": t.name,
			"spend_limit": t.spend_limit,
			"limit_scope": t.limit_scope or "Model",
			"limits": [
				tier_row(row) for row in rows.get((t.name, LIMIT_TABLES[t.limit_scope or "Model"]), [])
			],
		}
		for t in tiers
	]


def tier_row(row):
	return {field: value for field, value in row.items() if value != ""}


def get_counters():
	"""Every counter in table order: roots first, so a load inserts a base before what derives
	from it. A derived row carries no unit — it takes its base's."""
	rows = []
	for row in CounterTable.load().rows:
		entry = {"counter_name": row.name, "label": row.label}
		if row.base_counter:
			entry["base_counter"] = row.base_counter
			entry["min_prompt_tokens"] = row.min_prompt_tokens
		else:
			entry["unit"] = row.unit
			entry["part_of"] = row.part_of
		rows.append({k: v for k, v in entry.items() if v})
	return rows


def get_modalities():
	"""Every modality, with its description when it has one. The two checks are kept at 0."""
	rows = frappe.get_all(
		"Modality", fields=["name", "description", "is_input", "is_output"], order_by="name"
	)
	return [{k: v for k, v in row.items() if k != "description" or v} for row in rows]


def get_reasoning_effort_records():
	"""Every reasoning effort, lowest rank first, with its description when it has one."""
	rows = frappe.get_all("Reasoning Effort", fields=["name", "rank", "description"], order_by="rank, name")
	return [{k: v for k, v in row.items() if k != "description" or v} for row in rows]


def get_cloud_providers():
	"""The account's type only: no key, no access key id."""
	return frappe.get_all("Cloud Provider", fields=["name", "provider_type"], order_by="name")


def get_regions():
	"""Every region, moved to Main."""
	rows = frappe.get_all("Region", fields=["name", "label", "cloud_provider"], order_by="name")
	return [{k: v for k, v in row.items() if v} | {"geography": MAIN} for row in rows]


def get_providers():
	"""One entry per provider name, a vendor's moved to Main, with its Extra Headers rows. No key."""
	providers = {}
	for row in frappe.get_all("Model Provider", fields=["name", *PROVIDER_FIELDS], order_by="creation"):
		entry = {field: row[field] for field in PROVIDER_FIELDS if row[field]}
		if not row.is_self_hosted:
			entry["geography"] = MAIN
		if headers := get_extra_headers(row.name):
			entry["extra_headers"] = headers
		providers.setdefault(row.provider_name, entry)
	return [providers[name] for name in sorted(providers)]


def get_extra_headers(provider):
	return frappe.get_all(
		"Model Provider Header",
		filters={"parent": provider},
		fields=["header", "value"],
		order_by="idx",
		parent_doctype="Model Provider",
	)


def get_denied_tools():
	return frappe.get_all("Denied Tool", fields=["provider_name", "tool"], order_by="provider_name, tool")


def get_models():
	"""Vendor models only, one entry per key. Never `published`. A key held in several geographies
	exports once: the default geography's doc, else whichever sorts first."""
	rows = frappe.get_all(
		"Model",
		filters={"provider_is_self_hosted": 0},
		fields=[
			"name",
			"model_key",
			"provider.provider_name as provider_name",
			"model_id.display_name as display_name",
			"geography",
			*MODEL_FIELDS,
		],
		order_by="model_key, geography",
	)
	default = default_geography()
	modalities = get_modality_names([row.name for row in rows])
	efforts = get_reasoning_efforts([row.name for row in rows])
	endpoints = get_endpoints([row.name for row in rows])
	entries = {}
	for row in sorted(rows, key=lambda row: (row.model_key, row.geography != default)):
		if row.model_key in entries:
			continue
		entry = {"provider": row.provider_name, "rates": get_rates(row.name), **modalities[row.name]}
		entry.update({field: row[field] for field in (*MODEL_FIELDS, "display_name") if row[field]})
		if row.name in efforts:
			entry["supported_reasoning_efforts"] = efforts[row.name]
		entry["endpoints"] = [{"dialect": dialect, "path": path} for dialect, path in endpoints[row.name]]
		entries[row.model_key] = entry
	return list(entries.values())


def get_model_groups(models):
	"""Every group with the exported models it grants, by key: ours are not in the file. Never
	`is_default`, nor its geography: a group lands where its models do."""
	exported = {get_model_key(model) for model in models}
	granted = model_rows("Model Group")
	groups = []
	for group in frappe.get_all("Model Group", fields=["name", "description"], order_by="name"):
		entry = {k: v for k, v in group.items() if v}
		entry["models"] = [key for key in granted.get(group.name, {}).get("models", []) if key in exported]
		groups.append(entry)
	return groups


def get_rates(model):
	pricing = frappe.db.get_value("Model Pricing", {"model": model, "status": "Enabled"})
	if not pricing:
		return []
	return frappe.get_all(
		"Model Pricing Rate",
		filters={"parent": pricing},
		fields=["counter", "rate"],
		order_by="idx",
		parent_doctype="Model Pricing",
	)
