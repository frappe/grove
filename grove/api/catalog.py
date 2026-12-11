# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe

from grove.api.control import for_control_clients
from grove.infrastructure.doctype.geography.geography import default_geography


@frappe.whitelist()
@for_control_clients
def geographies():
	rows = frappe.get_list(
		"Geography", fields=["name", "label", "endpoint", "is_default"], order_by="name asc"
	)
	return [
		{
			"name": r.name,
			"label": r.label or r.name,
			"is_default": bool(r.is_default),
			"endpoint": f"https://{r.endpoint}" if r.endpoint else None,
		}
		for r in rows
	]


@frappe.whitelist()
@for_control_clients
def available_models(team: str, geography: str | None = None):
	"""The published models a key of `team` in `geography` (the default one when none) may call:
	the team's own reach, never another team's, nor the default group's unless the team is in it,
	nor a key's own groups (a trial's). A team the caller cannot read has none. `endpoints` is where
	each answers, `dialects` the APIs of those; `fallbacks` is the operator's stand-ins a request
	gets with `server_fallbacks`, nearest first, only the ones listed here."""
	from grove.access import get_reachable_models
	from grove.grove.doctype.model.model import get_modalities
	from grove.grove.doctype.model_fallback.model_fallback import get_fallbacks
	from grove.pathway.routes import get_dialects, get_served_endpoints, models_in

	geography = geography or default_geography()
	reachable = set(get_reachable_models(team, geography))
	if not reachable:
		return []
	models = [m for m in models_in(geography) if m.published and m.model_key in reachable]
	endpoints = get_served_endpoints(models, geography)
	dialects = get_dialects(endpoints)
	modalities = get_modalities([m.name for m in models])
	listed = {m.model_key for m in models}
	fallbacks = get_fallbacks(geography)
	return [
		{
			"name": m.model_key,
			"model_id": m.model_id,
			"display_name": m.display_name or m.model_id,
			**modalities[m.name],
			"provider": m.provider_name,
			"provider_display_name": m.provider_display_name or m.provider_name,
			"zero_data_retention": bool(m.zero_data_retention),
			"geography": m.geography,
			"dialects": dialects[m.name],
			"endpoints": [{"dialect": dialect, "path": path} for dialect, path in endpoints[m.name]],
			"fallbacks": [key for key in fallbacks.get(m.model_key, []) if key in listed],
		}
		for m in sorted(models, key=lambda m: m.model_key)
	]
