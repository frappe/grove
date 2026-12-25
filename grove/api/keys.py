# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.utils import flt

from grove.access import limits_in_force, team_limits
from grove.api.teams import get_team
from grove.utils import utc_timestamp

KEY_FIELDS = [
	"name",
	"title",
	"status",
	"creation",
	"key_hash",
	"masked",
	"geography",
	"cap",
	"expiry",
	"expires_at",
]


@frappe.whitelist()
def provision_key(
	team: str,
	title: str | None = None,
	geography: str | None = None,
	cap: float | None = None,
	expiry: str | None = None,
	model_groups: list[str] | None = None,
):
	key = frappe.new_doc("Grove API Key")
	key.team, key.title, key.status = get_team(team), title, "active"
	if geography:
		key.geography = geography
	if expiry:
		key.expiry = expiry
	key.set("model_groups", [{"model_group": group} for group in model_groups or []])
	if cap is not None:
		key.cap = cap
	key.insert()
	gateway_url = get_gateway_url(key.geography)
	if not gateway_url:
		frappe.throw(f"{key.geography!r} has no endpoint.")
	return {
		"name": key.name,
		"geography": key.geography,
		"gateway_url": gateway_url,
		"api_key": key.get_password("api_secret"),
	}


@frappe.whitelist()
def update_key(team: str, key: str, cap: float | None = None):
	doc = get_api_key(team, key)
	if cap is not None:
		doc.cap = cap
	doc.save()
	return key_rows([doc.name])[0]


@frappe.whitelist()
def update_caps(team: str, caps: dict[str, float]):
	"""`caps` is {key: USD}. Lowered caps are saved first, so moving a cap from one key to another
	fits the spend limit midway as well; any refusal leaves every cap as it was. What the limit
	holds is this month's spend and the caps together (`pricing.committed`), with what the boxes
	count read under the team row: a cap a key already spent frees nothing when moved. Checked once
	for the batch; no save checks again, and a batch that raises nothing asks no box."""
	from grove.billing.pricing import committed, usd, usd_rounded_up
	from grove.pathway.usage import peek_team

	team = get_team(team)
	# Locked before the keys are read, so a batch waiting on another reads the caps that one saved.
	team_doc = team_limits(team, for_update=True)
	docs = [get_api_key(team, key) for key in caps]
	if revoked := [doc.name for doc in docs if doc.status != "active"]:
		frappe.throw(f"{', '.join(revoked)} is revoked.")
	raised = any(flt(caps[doc.name]) > flt(doc.cap) for doc in docs)
	# A Total team has no spend limit: its caps are for life, the month binds nothing.
	if raised and team_doc.key_cap_window != "Total":
		proposed = {doc.name: flt(caps[doc.name]) for doc in docs}
		total = committed(team, proposed, box_spent=peek_team(team))
		if total > flt(team_doc.spend_limit, 9):
			frappe.throw(
				f"This month's spend and caps would add up to {usd_rounded_up(total)} of a spend limit of "
				f"{usd(team_doc.spend_limit)}."
			)
	for doc in sorted(docs, key=lambda doc: flt(caps[doc.name]) - flt(doc.cap)):
		doc.cap = flt(caps[doc.name])
		doc.flags.cap_checked = True
		doc.save()
	return key_rows([doc.name for doc in docs])


@frappe.whitelist()
def revoke_key(team: str, key: str):
	get_api_key(team, key).revoke()
	return "Revoked. Might take some time to reflect."


@frappe.whitelist()
def revoke_keys(team: str, keys: list[str]):
	docs = [get_api_key(team, key) for key in frappe.parse_json(keys)]
	for doc in docs:
		doc.revoke()
	return [doc.name for doc in docs]


@frappe.whitelist()
def rotate_key(team: str, key: str):
	"""A new secret for a live key, answered once as `api_key`. The old secret stops and the new
	one starts at the gateways with the next push, a minute at most. Asked again after a lost
	reply, it rotates again."""
	doc = get_api_key(team, key)
	secret = doc.rotate()
	return {**key_rows([doc.name])[0], "api_key": secret}


@frappe.whitelist()
def transfer_key(team: str, key: str, to_team: str, title: str | None = None):
	"""What Central sends when a trial converts, so the secret the customer's server holds keeps
	working."""
	to_team = get_team(to_team)
	# A retry after a lost reply finds the key moved already: answered as it is, nothing moves.
	if frappe.db.get_value("Grove API Key", key or "", "team") == to_team:
		return key_rows([key])[0]
	doc = get_api_key(team, key)
	doc.transfer(to_team, title)
	return key_rows([doc.name])[0]


def get_gateway_url(geography):
	host = frappe.db.get_value("Geography", geography, "endpoint")
	return f"https://{host}" if host else None


def get_api_key(team, key, ptype="write"):
	names = frappe.get_list("Grove API Key", filters={"name": key or "", "team": team or ""}, pluck="name")
	if not names:
		frappe.throw("no such API key", frappe.DoesNotExistError)
	return frappe.get_doc("Grove API Key", names[0], check_permission=ptype)


def key_rows(names, limits=None):
	"""The keys named. `limits` is {team: its rows in force}, for a caller that read them."""
	from grove.billing.doctype.usage_record.usage_record import last_used
	from grove.billing.pricing import month_spent_by

	if not names:
		return []
	rows = frappe.get_list(
		"Grove API Key",
		filters={"name": ("in", names)},
		fields=[*KEY_FIELDS, "team"],
		order_by="creation desc",
	)
	month, used = month_spent_by("api_key", names), last_used("api_key", names)
	if limits is None:
		teams = frappe.get_list(
			"Grove Team", filters={"name": ("in", {row.team for row in rows})}, fields=["name", "tier"]
		)
		limits = limits_in_force({row.name: row.tier for row in teams})
	gateway_urls = {geography: get_gateway_url(geography) for geography in {row.geography for row in rows}}
	for row in rows:
		# A client reads `limits` off every key: the rows its team runs under, never missing.
		row["limits"] = limits.get(row.pop("team"), [])
		row["gateway_url"] = gateway_urls[row.geography]
		row["month_spent"] = flt(month.get(row.name, 0), 9)
		row["last_used"] = used.get(row.name)
		row["creation"] = utc_timestamp(row.creation)
		row["expires_at"] = utc_timestamp(row.expires_at) if row.expires_at else None
	rows.sort(key=lambda row: row.status == "revoked")
	return rows
