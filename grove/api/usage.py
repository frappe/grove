# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

from decimal import Decimal

import frappe
from frappe.utils import add_days, flt, now_datetime

from grove.access import limit_scopes, limits_in_force, team_limits
from grove.api.keys import key_rows
from grove.api.teams import get_team
from grove.utils import site_datetime, utc_timestamp, utc_today

USAGE_FIELDS = ("requests", "tokens", "cost")
PULLS_PER_HOUR = 5
# The longest named period, Last Month, reaches back 61 days: a key revoked before this has no usage to show.
REVOKED_KEY_LISTED_DAYS = 65


@frappe.whitelist()
def usage(
	teams: list[str] | str,
	from_date: str | None = None,
	to_date: str | None = None,
	period: str | None = None,
	month: str | None = None,
	key_hash: str | None = None,
	pulled_after: str | None = None,
	pulled_until: str | None = None,
):
	from grove.billing.doctype.usage_record.usage_record import money_rows

	# The records are summed in SQL, past the permission system: their read is checked here.
	frappe.has_permission("Usage Record", "read", throw=True)
	if isinstance(teams, str):
		teams = [teams]
	window = read_window(from_date, to_date, period, month, pulled_after, pulled_until)
	known = frappe.get_list("Grove Team", {"name": ("in", teams)}, pluck="name")
	api_key = None
	if key_hash:
		api_key = _key_of(key_hash, known)
	table, params = money_rows({"team": known, "api_key": api_key}, **window)
	rows = []
	if known:
		rows = frappe.db.sql(  # nosemgrep
			f"""select team, day, model, sum(requests) as requests, sum(tokens) as tokens,
			sum(cost) as cost, max(pulled_at) as as_of,
			dense_rank() over (order by team, model) as place from {table}
			group by team, day, model order by day, model""",
			params,
			as_dict=True,
		)
	for row in rows:
		row.day = str(row.day)
	# By team and model as the database sorts them: the totals add floats, and a tie keeps the order.
	per_model = summed(sorted(rows, key=lambda row: row.place), "model", "team")
	totals = {team: {"requests": 0, "tokens": 0, "cost": 0.0} for team in known}
	for row in per_model:
		for field in USAGE_FIELDS:
			totals[row["team"]][field] += row[field]
	return {
		"teams": teams,
		"from_date": str(window["from_date"]) if "from_date" in window else None,
		"to_date": str(window["to_date"]) if "to_date" in window else None,
		"as_of": utc_timestamp(max(row.as_of for row in rows)) if rows else None,
		"model_summary": _totals_by_model(per_model),
		"daily_summary": summed(rows, "day", "model"),
		**totals,
	}


@frappe.whitelist()
def figures(team: str):
	from grove.billing.pricing import remembered_figures

	team = get_team(team)
	return remembered_figures(team, lambda: read_figures(team))


def read_figures(team):
	"""The team's limits are read once, for its spend and for its keys."""
	spend = spend_of(team)
	listed = frappe.get_list(
		"Grove API Key",
		filters={"team": team},
		or_filters={
			"status": "active",
			"revoked_at": (">", add_days(now_datetime(), -REVOKED_KEY_LISTED_DAYS)),
		},
		order_by="creation desc",
		pluck="name",
	)
	return {
		"spend": spend,
		"keys": key_rows(listed, limits={team: spend["limits"]}),
		"usage": usage([team], period="This Month"),
		"awaiting_first_request": bool(frappe.db.get_value("Grove Team", team, "awaiting_first_request")),
	}


def spend_of(team):
	from grove.billing.pricing import committed, month_spent_by
	from grove.grove.doctype.grove_api_key.grove_api_key import capped

	doc = team_limits(team)
	tiers = {team: doc.tier}
	scopes = limit_scopes(tiers)
	return {
		"month_spent": flt(month_spent_by("team", [team]).get(team, 0), 9),
		"capped": capped(team),
		"committed": committed(team, lock=False),
		"spend_limit": None if doc.key_cap_window == "Total" else flt(doc.spend_limit, 9),
		"limits": limits_in_force(tiers, scopes)[team],
		"limit_scope": scopes[team],
		"suspended": bool(doc.suspended),
		"log_payloads": bool(doc.log_payloads),
		"allowed_ips": frappe.get_doc("Grove Team", team).allowed_ip_rows,
		"key_cap_window": doc.key_cap_window or "Monthly",
	}


@frappe.whitelist()
def pull_usage(team: str):
	from grove.pathway.usage import pull_all

	# TODO: this needs to trigger it but not sync it in the web thread
	_count_pull(get_team(team))
	sync = pull_all(trigger="Manual", wait=60, team=team)
	return {"sync": sync, "figures": figures(team)}


def _count_pull(team):
	"""The hour starts at the first pull."""
	key = frappe.cache.make_key(f"usage_pull:{team}")
	count = frappe.cache.incr(key)
	# Checked every call, not only on the first: a counter left without a TTL would block forever.
	if frappe.cache.ttl(key) < 0:
		frappe.cache.expire(key, 60 * 60)
	if count > PULLS_PER_HOUR:
		frappe.throw(f"{PULLS_PER_HOUR} usage pulls an hour per team.", frappe.RateLimitExceededError)


def read_window(from_date, to_date, period, month, pulled_after, pulled_until):
	"""What a read covers, as `money_rows` takes it: the UTC days asked for, or the landing window
	`pulled_after`..`pulled_until` (RFC 3339 UTC) as site-time datetimes."""
	if pulled_after or pulled_until:
		if not (pulled_after and pulled_until):
			frappe.throw("A landing window needs both pulled_after and pulled_until.")
		return {"since": site_datetime(pulled_after), "until": site_datetime(pulled_until)}
	first, last = usage_window(from_date, to_date, period, month)
	return {"from_date": first, "to_date": last}


def usage_window(from_date, to_date, period, month):
	from frappe.utils import add_days, add_months, get_first_day, get_last_day, getdate

	today = utc_today()
	if from_date or to_date:
		return getdate(from_date or to_date), getdate(to_date or from_date)
	if month:
		first = get_first_day(f"{month}-01")
		return first, get_last_day(first)
	last_month = add_months(get_first_day(today), -1)
	windows = {
		"Last 7 Days": (add_days(today, -6), today),
		"Last 30 Days": (add_days(today, -29), today),
		"This Month": (get_first_day(today), today),
		"Last Month": (last_month, get_last_day(last_month)),
	}
	period = period or "This Month"
	if period not in windows:
		frappe.throw(f"Unknown period {period!r}: one of {', '.join(windows)}.")
	return windows[period]


def summed(rows, *by):
	"""`rows` added up per `by`, in the order met. A sum of SQL's arrives as a float: each is added
	as the decimal it prints as, so a sum of sums is the float the one sum would have been."""
	sums = {}
	for row in rows:
		key = tuple(row[field] for field in by)
		if key not in sums:
			sums[key] = dict(zip(by, key, strict=True)) | dict.fromkeys(USAGE_FIELDS, Decimal(0))
		for field in USAGE_FIELDS:
			sums[key][field] += Decimal(str(row[field] or 0))
	return [
		{
			**total,
			"requests": int(total["requests"]),
			"tokens": int(total["tokens"]),
			"cost": float(total["cost"]),
		}
		for total in sums.values()
	]


def _totals_by_model(rows):
	per_model = {}
	for row in rows:
		totals = per_model.setdefault(row["model"], {"model": row["model"], **dict.fromkeys(USAGE_FIELDS, 0)})
		for f in USAGE_FIELDS:
			totals[f] += row.get(f) or 0

	return sorted(per_model.values(), key=lambda totals: (-totals["cost"], -totals["requests"]))


def _key_of(key_hash, teams):
	name = None
	if teams:
		name = frappe.db.get_value("Grove API Key", {"key_hash": key_hash, "team": ("in", teams)})
	if not name:
		frappe.throw("No such API key for these teams.", frappe.DoesNotExistError)
	return name
