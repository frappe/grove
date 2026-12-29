# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt
"""Who may call which Model. The policy is the team's: every group it is in grants, its Allow
adds, its Deny removes, and nothing else is reachable. What is one geography's — a Model Group, a
vendor's model doc — reaches only the team's keys in that geography; a model of ours reaches them
all. The precedence is NOT applied here: Grove pushes each group and each key as separate Redis
records, and the GATEWAY resolves the two at request time. That is what stops a one-row edit on a
group from invalidating every key beneath it."""

import frappe
from frappe.utils import flt

LIMIT_TABLES = {"Model": "limits", "Key": "key_limits"}
DEFAULT_LIMITS = (
	{"metric": "requests", "window": "1m", "value": 20},
	{"metric": "total_tokens", "window": "1m", "value": 100_000},
)


def default_tier():
	"""The Tier a team with none runs under, and the one an unseen name is cloned from."""
	return frappe.db.get_single_value("Grove Settings", "default_tier") or None


def tier_spend_limit(tier):
	"""`tier`'s spend limit, the default tier's when blank; without either, 0. Off the doc cache."""
	tier = tier or default_tier()
	return flt(tier and frappe.get_cached_value("Tier", tier, "spend_limit"))


def team_limits(team, for_update=False):
	"""What gates `team`'s keys: `key_cap_window` (what each cap counts: the month, or everything
	since the mint) and `spend_limit`: its tier's (the default tier's when it has none; without
	either, 0: no cap can be set), or the team's own `spend_limit_override` when that is higher."""
	fields = ["suspended", "log_payloads", "secrets", "key_cap_window", "tier", "spend_limit_override"]
	row = (
		frappe.db.get_value("Grove Team", team, fields, as_dict=True, for_update=for_update) or frappe._dict()
	)
	row.spend_limit = max(flt(row.pop("spend_limit_override", 0)), tier_spend_limit(row.tier))
	return row


def model_rows(parenttype, parents=None):
	"""{parent: {parentfield: [model key, ...]}}. A row links a doc; what it grants is the key —
	one grant reaches the id in every geography that serves it."""
	filters = {"parenttype": parenttype}
	if parents is not None:
		filters["parent"] = ("in", list(parents))
	rows = frappe.get_all("Grove Model Row", filters=filters, fields=["parent", "model_key", "parentfield"])
	grouped = {}
	for row in rows:
		grouped.setdefault(row.parent, {}).setdefault(row.parentfield, []).append(row.model_key)
	for fields in grouped.values():
		for models in fields.values():
			models.sort()
	return grouped


def group_rows(parents=None, parenttype="Grove Team"):
	"""{parent: [group, ...]}, sorted: the groups every Grove Team, or every Grove API Key, is in."""
	filters = {"parenttype": parenttype}
	if parents is not None:
		filters["parent"] = ("in", list(parents))
	rows = frappe.get_all("Model Group Row", filters=filters, fields=["parent", "model_group"])
	grouped = {}
	for row in rows:
		grouped.setdefault(row.parent, set()).add(row.model_group)
	return {parent: sorted(names) for parent, names in grouped.items()}


def allowed_ips(teams=None):
	"""{team: [CIDR range, ...]}, sorted: where the keys of every Grove Team, or of `teams`, may be
	used from. A team with no rows is absent: anywhere."""
	filters = {"parenttype": "Grove Team"}
	if teams is not None:
		filters["parent"] = ("in", list(teams))
	grouped = {}
	for row in frappe.get_all("Allowed IP", filters=filters, fields=["parent", "ip_range"]):
		grouped.setdefault(row.parent, set()).add(row.ip_range)
	return {team: sorted(ranges) for team, ranges in grouped.items()}


def group_geographies():
	return {g.name: g.geography for g in frappe.get_all("Model Group", fields=["name", "geography"])}


def team_grants(teams=None):
	"""{team: {parentfield: [(model key, geography), ...]}} off the Allow and Deny rows of every
	Grove Team, or of `teams`. The geography is the model doc's: a vendor's record is one
	geography's; a model of ours has none, and reaches a key in any."""
	filters = {"parenttype": "Grove Team"}
	if teams is not None:
		filters["parent"] = ("in", list(teams))
	rows = frappe.get_all(
		"Grove Model Row", filters=filters, fields=["parent", "parentfield", "model", "model_key"]
	)
	geographies = model_geographies(row.model for row in rows)
	grouped = {}
	for row in rows:
		pair = (row.model_key, geographies.get(row.model) or "")
		grouped.setdefault(row.parent, {}).setdefault(row.parentfield, []).append(pair)
	return grouped


def reaching(rows, geography):
	"""The model keys among `rows` ((key, geography) pairs) a key in `geography` is granted: those
	of its geography and ours, sorted."""
	return sorted({key for key, where in rows if not where or where == geography})


def model_geographies(models):
	names = sorted({model for model in models if model})
	if not names:
		return {}
	docs = frappe.get_all("Model", filters={"name": ("in", names)}, fields=["name", "geography"])
	return {doc.name: doc.geography for doc in docs}


def limit_entries(parenttype, parents=None):
	"""{(parent, table): rows}. A row's `geography` is its model doc's; blank holds everywhere."""
	filters = {"parenttype": parenttype}
	if parents is not None:
		filters["parent"] = ("in", list(parents))
	fields = ["parent", "parentfield", "metric", "window", "value"]
	per_model, per_key = {**filters, "parentfield": "limits"}, {**filters, "parentfield": "key_limits"}
	rows = frappe.get_all("Model Limit", filters=per_model, fields=[*fields, "model", "model_key"])
	rows += frappe.get_all("Key Limit", filters=per_key, fields=fields)
	geographies = model_geographies(row.model for row in rows)
	grouped = {}
	for row in rows:
		row.geography = geographies.get(row.model)
		grouped.setdefault((row.parent, row.parentfield), []).append(row)
	return {table: sorted_limits(entries) for table, entries in grouped.items()}


def limits_reaching(rows, geography):
	return [row for row in rows if not row["geography"] or row["geography"] == geography]


def limit_scopes(teams):
	"""{team: "Model" | "Key"} for `teams` ({team: tier}; blank is the default tier)."""
	scopes = dict(frappe.get_all("Tier", fields=["name", "limit_scope"], as_list=True))
	fallback = default_tier()
	return {team: scopes.get(named or fallback) or "Model" for team, named in teams.items()}


def limits_in_force(teams, scopes=None):
	"""{team: rows} for `teams` ({team: tier}): the table its tier's scope names, the team's own
	rows laid over it by model, metric and window. No tier at all: DEFAULT_LIMITS. `scopes` is
	`limit_scopes(teams)`, for a caller that read it."""
	scopes = scopes or limit_scopes(teams)
	own, by_tier = limit_entries("Grove Team", list(teams)), limit_entries("Tier")
	fallback = default_tier()
	rows = {}
	for team, named in teams.items():
		tier, table = named or fallback, LIMIT_TABLES[scopes[team]]
		base = by_tier.get((tier, table), []) if tier else sorted_limits(DEFAULT_LIMITS)
		slots = {limit_slot(row): row for row in [*base, *own.get((team, table), [])]}
		rows[team] = sorted(slots.values(), key=limit_slot)
	return rows


def limit_slot(row):
	return (row["model_key"], row["geography"], row["metric"], row["window"])


def sorted_limits(rows):
	return sorted(
		(
			{
				"model_key": r.get("model_key") or "",
				"geography": r.get("geography") or "",
				"metric": r.get("metric"),
				"window": r.get("window") or "",
				"value": r.get("value"),
			}
			for r in rows
		),
		key=limit_slot,
	)


def validate_limit_window(row):
	"""Sessions open at once count on no window; every other metric counts on one."""
	if row.metric == "concurrent_sessions" and row.window:
		frappe.throw(f"Limit row {row.idx}: concurrent_sessions takes no window.")
	if row.metric != "concurrent_sessions" and not row.window:
		frappe.throw(f"Limit row {row.idx}: {row.metric} needs a window.")


def validate_limit_rows(rows):
	seen = set()
	for row in rows:
		model, model_key = row.get("model") or "", row.get("model_key")
		validate_limit_window(row)
		if (row.value or 0) < 0:
			frappe.throw(f"Limit row {row.idx}: the value cannot be below zero.")
		if model_key and not model:
			frappe.throw(f"Limit row {row.idx}: link the model, {model_key!r} is only its key.")
		slot = (model, row.metric, row.window or "")
		if slot in seen:
			frappe.throw(
				f"Two limits on {row.metric}"
				+ (f" per {row.window}" if row.window else "")
				+ (f" for {model_key}." if model else ".")
			)
		seen.add(slot)


def get_reachable_models(team, geography):
	"""What a key of `team` in `geography` may call off the team's policy alone: every grant of the
	team's groups there and the Allow that reaches there, less the Deny that does. A key's own
	groups are not counted. For showing a person their models; the gateway never reads this."""
	where = group_geographies()
	groups = [g for g in group_rows([team]).get(team, []) if where.get(g) == geography]
	granted = set()
	if groups:
		for group in model_rows("Model Group", groups).values():
			granted.update(group.get("models", []))
	own = team_grants([team]).get(team, {})
	granted.update(reaching(own.get("allow", []), geography))
	return sorted(granted - set(reaching(own.get("deny", []), geography)))


def validate_model_geography(rows, geography):
	"""A vendor's doc is one geography's, so a grant row names the doc, and the price, reached
	there. Ours serve wherever a replica runs."""
	models = frappe.get_all(
		"Model",
		filters={"name": ("in", [row.model for row in rows]), "provider_is_self_hosted": 0},
		fields=["model_key", "geography"],
	)
	elsewhere = sorted(m.model_key for m in models if m.geography != geography)
	if elsewhere:
		frappe.throw(f"{', '.join(elsewhere)} is not a model in {geography}.")
