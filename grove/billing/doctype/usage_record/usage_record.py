# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import add_days, cint

from grove.utils import utc_today

# Whose records a money read sums, by the key field they carry.
PROFILES = {"API": "r.api_key", "Subscription": "r.subscription_key"}

RETENTION_DAYS = 90
# ponytail: chunked DELETEs, each its own transaction, so a day of a lakh keys never holds the table
# in one statement; a table partitioned by day would drop a day at once.
PURGE_CHUNK = 10_000


class UsageRecord(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		api_key: DF.Link | None
		cost: DF.Float
		cost_discrepancy: DF.Link | None
		day: DF.Date
		drain_id: DF.Data | None
		gateway_cost: DF.Float
		gateway_store: DF.Link | None
		request_count: DF.Int
		subscription_key: DF.Link | None
		team: DF.Link | None
		total_tokens: DF.Int
		usage: DF.JSON | None
	# end: auto-generated types

	@staticmethod
	def clear_old_logs(days=RETENTION_DAYS):
		"""Log Settings: records served more than `days` UTC days ago, and landed that long ago too.
		One a Cost Discrepancy names stays: it is that correction's evidence. One that landed late
		stays as long: Central invoices by when a record landed, and a drain not yet acknowledged
		must find the record it left. What goes is history: the usage API and the Revenue report
		stop at the retention."""
		cutoff = add_days(utc_today(), -cint(days))
		while names := frappe.db.sql_list(
			"""select name from `tabUsage Record` where day < %(cutoff)s and creation < %(cutoff)s
			and name not in (select usage_record from `tabCost Discrepancy` where usage_record is not null)
			order by day limit %(chunk)s""",
			{"cutoff": cutoff, "chunk": PURGE_CHUNK},
		):
			frappe.db.delete("Usage Record", {"name": ("in", names)})


def on_doctype_update():
	"""A drain is re-sent until acknowledged: the unique makes landing a bucket twice impossible.
	Every read filters a team or a key over a day range."""
	for older in ("unique_drain_key", "unique_drain_key_billed", "unique_drain_key_day_billed"):
		if frappe.db.has_index("tabUsage Record", older):
			frappe.db.sql_ddl(f"alter table `tabUsage Record` drop index {older}")
	frappe.db.add_unique(
		"Usage Record", ["drain_id", "api_key", "day"], constraint_name="unique_drain_key_day"
	)
	# A NULL never collides, so each key field needs its own.
	frappe.db.add_unique(
		"Usage Record",
		["drain_id", "subscription_key", "day"],
		constraint_name="unique_drain_subscription_key_day",
	)
	frappe.db.add_index("Usage Record", ["team", "day"])
	frappe.db.add_index("Usage Record", ["api_key", "day"])
	frappe.db.add_index("Usage Record", ["subscription_key", "day"])


def tokens_expression(alias="u"):
	from grove.billing.pricing import CounterTable

	return " + ".join(f"{alias}.{counter}" for counter in CounterTable.load().whole) or "0"


def money_rows(filters, from_date=None, to_date=None, since=None, until=None, profile="API"):
	"""The derived table `x` every money read sums over: one row per model entry of a record
	(team, api_key, model, day, pulled_at, requests, tokens, cost). A Grove correction is a record
	too — its delta alone, under its model key, on the day it was resolved — so it counts wherever
	usage does. Narrowed by `filters` (a value or a list; None is skipped) and either a UTC day
	range or a landing window (site-time datetimes, `until` exclusive). `profile` says whose
	records: the API keys', which is what the bill reads, the Subscription keys', which a plan
	covers, or None for both; `api_key` is then the key of either kind. → (sql, params)."""
	given = {field: value for field, value in filters.items() if value is not None}
	keys = [PROFILES[profile]] if profile else list(PROFILES.values())
	columns = {"team": ["r.team"], "api_key": keys, "model": ["u.model"]}
	where = [matches(columns[field], field, value) for field, value in given.items()]
	if profile:
		where.append(f"{keys[0]} is not null")
	where.append(
		"r.creation >= %(since)s and r.creation < %(until)s"
		if since
		else "r.day between %(from_date)s and %(to_date)s"
	)
	return (
		f"""(select r.team, coalesce(r.api_key, r.subscription_key) as api_key, u.model, r.day,
		r.creation as pulled_at, u.requests, {tokens_expression()} as tokens, u.grove_cost as cost
		from `tabUsage Record` r, {usage_table()} where {" and ".join(where)}) x""",
		{**given, "from_date": from_date, "to_date": to_date, "since": since, "until": until},
	)


def matches(columns, field, value):
	"""The condition that any of `columns` holds `field`'s value, or one of its list."""
	operator = "in" if isinstance(value, list | tuple) else "="
	return "(" + " or ".join(f"{column} {operator} %({field})s" for column in columns) + ")"


def usage_table(record="r"):
	"""The JSON_TABLE that unnests a record's per-model `usage` into rows, one column per counter —
	read off the Usage Counter table, so a new counter needs no SQL edit; an entry from before a
	counter existed reads 0 under it, not NULL. Alias the result `u`."""
	from grove.billing.pricing import CounterTable

	counters = ", ".join(
		f"{counter} bigint path '$.{counter}' default '0' on empty"
		for counter in CounterTable.load().names
		if counter != "request_count"
	)
	return (
		f"json_table({record}.`usage`, '$[*]' columns (model varchar(140) path '$.model', "
		f"pricing varchar(140) path '$.pricing', requests bigint path '$.requests', {counters}, "
		f"grove_cost decimal(21,9) path '$.grove_cost')) u"
	)
