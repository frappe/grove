# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import base64
import hashlib
import hmac

import frappe
from frappe.auth import LoginAttemptTracker
from frappe.integrations.doctype.webhook.webhook import WEBHOOK_SECRET_HEADER
from frappe.model.rename_doc import rename_doc
from frappe.utils import get_datetime
from frappe.utils.password import get_decrypted_password

from grove.access import team_limits
from grove.api.control import CONTROL_ROLE, WEBHOOK_SECRET

CONTROL_KEY_HEADER = "X-Grove-Control-Key"


@frappe.whitelist()
def provision_team(team: str):
	try:
		doc = frappe.get_doc("Grove Team", team)
	except frappe.DoesNotExistError:
		# get_doc already logged a red "not found" for the response.
		frappe.clear_last_message()
		doc = frappe.get_doc({"doctype": "Grove Team", "__newname": team})

	doc.save()
	return {"team": doc.name}


@frappe.whitelist()
def update_team(
	team: str,
	suspended: bool | None = None,
	tier: str | None = None,
	observed_at: str | None = None,
	log_payloads: bool | None = None,
	secrets: str | None = None,
):
	from grove.grove.doctype.tier.tier import ensure

	# Checked at the load: an older report is answered below without a save.
	doc = frappe.get_doc("Grove Team", get_team(team), check_permission="write")
	reported = doc.last_reported_at
	if observed_at and reported and get_datetime(observed_at) <= get_datetime(reported):
		return {"team": doc.name, "ignored": "not newer", **team_limits(doc.name)}
	if tier:
		ensure(tier)
	fields = (
		("suspended", suspended),
		("tier", tier),
		("last_reported_at", observed_at),
		("log_payloads", log_payloads),
		("secrets", secrets),
	)
	for field, value in fields:
		if value is not None:
			doc.set(field, value)
	doc.save()
	return {"team": doc.name, **team_limits(doc.name)}


@frappe.whitelist()
def set_allowed_ips(team: str, allowed_ips: list[dict]):
	"""`allowed_ips` is every `ip_range` the team's keys may be used from, each with a `note`;
	none is anywhere."""
	doc = frappe.get_doc("Grove Team", get_team(team), check_permission="write")
	rows = [{"ip_range": row.get("ip_range"), "note": row.get("note")} for row in allowed_ips]
	doc.set("allowed_ips", rows)
	doc.save()
	return {"team": doc.name, "allowed_ips": doc.allowed_ip_rows}


@frappe.whitelist()
def archive_team(team: str):
	return frappe.get_doc("Grove Team", get_team(team)).revoke_keys()


@frappe.whitelist(allow_guest=True, methods=["POST"], rate_limit=None)  # nosemgrep
def team_webhook(
	team: str | None = None,
	tier: str | None = None,
	suspended: bool | None = None,
	observed_at: str | None = None,
):
	user = _webhook_user()
	frappe.set_user(user)
	if not team or not frappe.db.exists("Grove Team", team):
		return None
	return update_team(team, suspended=suspended, tier=tier, observed_at=observed_at)


def _webhook_user() -> str:
	"""The control user whose webhook secret signed this request, or refused. `X-Grove-Control-Key`
	names it by its `api_key`; Frappe's Webhook header carries the HMAC-SHA256 of the raw body.
	Three bad signatures in a row from one address lock it out for five minutes (429), before any lookup."""
	attempts = LoginAttemptTracker(f"webhook:{frappe.local.request_ip}", max_consecutive_login_attempts=2)
	if not attempts.is_user_allowed():
		frappe.throw("Too many bad webhook signatures from this address.", frappe.TooManyRequestsError)
	user = _get_signing_user()
	if not user:
		attempts.add_failure_attempt()
		frappe.throw("Invalid webhook signature.", frappe.AuthenticationError)
	attempts.add_success_attempt()
	return user


def _get_signing_user() -> str | None:
	"""The enabled control user named by `X-Grove-Control-Key` whose secret signed the body, else None."""
	key = frappe.get_request_header(CONTROL_KEY_HEADER)
	if not key:
		return None
	user = frappe.db.get_value("User", {"api_key": key, "enabled": 1}, "name")
	if not user or CONTROL_ROLE not in frappe.get_roles(user):
		return None
	# `api_secret` signs for a client minted before the webhook secret, until Frappe hashes it.
	secrets = (
		get_decrypted_password("User", user, field, raise_exception=False)
		for field in (WEBHOOK_SECRET, "api_secret")
	)
	return user if any(secret and is_signed_with(secret) for secret in secrets) else None


def is_signed_with(secret: str) -> bool:
	digest = hmac.new(secret.encode(), frappe.request.get_data(), hashlib.sha256).digest()
	signature = base64.b64encode(digest).decode()
	return hmac.compare_digest(signature, str(frappe.get_request_header(WEBHOOK_SECRET_HEADER)))


@frappe.whitelist()
def rename_tier(old: str, new: str):
	tiers = frappe.get_list("Tier", filters={"name": ["in", [old, new]]}, pluck="name")
	if old == new or old not in tiers or new in tiers:
		return
	rename_doc("Tier", old, new, ignore_permissions=True, show_alert=False)


def get_team(team):
	"""`team`, when Grove knows it and the caller may read it. A team out of the caller's reach is
	no team to it."""
	if not team or not frappe.get_list("Grove Team", filters={"name": team}, limit=1):
		frappe.throw(f"No Grove Team {team!r}.")
	return team
