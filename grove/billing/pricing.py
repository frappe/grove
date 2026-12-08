"""Prices per counter, and what each key spent at them this month. One rate table, joined at
evaluation and never snapshotted onto usage: SELL on `Model Pricing`. A drain is priced by the
pricing id the gateway tagged each request with, so both sides price the same counters at the same
rates. No spend is stored on a key or a team: `month_spent_by` sums this month off the records and
the corrections."""

from decimal import Decimal

import frappe

from grove.utils import utc_today

NANO = 10**9
# What `month_spent_by` sums by, and for a key field the table that holds the key.
MONTH_SPENT_BY = {"team": None, "api_key": "Grove API Key", "subscription_key": "Grove Subscription Key"}

UNITS = {"Mtok": 1_000_000, "request": 1}
FIGURES_SECONDS = 30 * 60


class CounterTable:
	"""Every Usage Counter the site holds: roots first, each group in catalog order. Built from rows
	(`name` or `counter_name`), so the catalog's rows serve the pure tests. Each pricing is pushed
	with its own rows (`get_priced`)."""

	FIELDS = ("name", "label", "unit", "part_of", "base_counter", "min_prompt_tokens")

	def __init__(self, rows):
		rows = [frappe._dict(row, name=row.get("name") or row["counter_name"]) for row in rows]
		self.rows = sorted(rows, key=lambda r: bool(r.base_counter))
		self.by_name = {row.name: row for row in self.rows}
		self.variants = {
			(row.base_counter, row.min_prompt_tokens): row.name for row in self.rows if row.base_counter
		}

	@classmethod
	def load(cls):
		return cls(frappe.get_all("Usage Counter", fields=cls.FIELDS, order_by="creation"))

	def __contains__(self, counter):
		return counter in self.by_name

	@property
	def names(self):
		return [row.name for row in self.rows]

	@property
	def roots(self):
		return [row.name for row in self.rows if not row.base_counter]

	def get_priced(self, rated):
		"""The rows a pricing carries: every root, and the derived rows in `rated`. A pricing with no
		272k rate never splits at 272k."""
		return CounterTable([row for row in self.rows if not row.base_counter or row.name in rated])

	@property
	def whole(self):
		"""The root token counters that are not a part of another — prompt and completion once each,
		never their cached or audio parts again — and the derived rows counted instead of them for a
		long prompt. Their sum is a record's whole tokens."""
		roots = [r.name for r in self.rows if r.unit == "Mtok" and not r.base_counter and not r.part_of]
		return roots + [r.name for r in self.rows if r.base_counter in roots]

	def base(self, counter):
		return self.by_name[counter].base_counter or None

	def divisor(self, counter):
		row = self.by_name[counter]
		return UNITS[row.unit or self.by_name[row.base_counter].unit]

	def parts(self, counter):
		"""The counters charged out of this one. A derived counter's are its base's parts at its
		own threshold — the ones that moved with it."""
		row = self.by_name[counter]
		if not row.base_counter:
			return [r.name for r in self.rows if r.part_of == counter]
		base_parts = self.parts(row.base_counter)
		return [v for v in (self.variants.get((p, row.min_prompt_tokens)) for p in base_parts) if v]

	def tolerance(self, request_count):
		"""The gateway truncates each counter's nano-USD per request, so it can undercharge by under
		one nano per root per request: a request is charged under a root or its one variant, never
		both. Beyond that is a discrepancy, not rounding."""
		return Decimal((request_count or 0) * len(self.roots)) / NANO

	def validate(self):
		"""A part is never bracketed, or bracketed at exactly its container's thresholds. Otherwise
		a request could land a part's variant inside a container variant whose parts do not
		subtract it — a double charge. → self, so a push can read the validated table."""
		thresholds = {}
		for row in self.rows:
			if row.base_counter:
				thresholds.setdefault(row.base_counter, set()).add(row.min_prompt_tokens)
		for row in self.rows:
			own, container = thresholds.get(row.name), thresholds.get(row.part_of)
			if row.part_of and own and own != (container or set()):
				frappe.throw(
					f"{row.name} is bracketed at {sorted(own)} but {row.part_of} at {sorted(container or ())}: "
					"a part is bracketed exactly like its container, or not at all."
				)
		return self

	@property
	def published(self):
		"""The rows as the gateway reads them, only the keys that are set, in table order."""
		rows = []
		for row in self.rows:
			entry = {"name": row.name, "divisor": self.divisor(row.name)}
			if row.part_of:
				entry["part_of"] = row.part_of
			if row.base_counter:
				entry["base"], entry["min_prompt_tokens"] = row.base_counter, row.min_prompt_tokens
			rows.append(entry)
		return rows


def nano(usd):
	"""USD → whole nano-USD, the gateway's unit. A float is read as its decimal text, so 0.3 is
	300 000 000 and not one short."""
	return int(Decimal(str(usd)) * NANO)


def cost(counts, rates, counters):
	"""USD for `{counter: amount}` at `{counter: USD per unit}` under `counters`. A counter's rate
	is charged on what its parts left of it. A derived counter with no rate bills at its base's;
	any other counter with usage and no rate bills 0 — the Model form flags a model with no enabled
	pricing. Never raises."""
	total = Decimal(0)
	for counter, amount in counts.items():
		if counter not in counters:
			continue
		rate = rates.get(counter, rates.get(counters.base(counter)))
		amount = (amount or 0) - sum(counts.get(part) or 0 for part in counters.parts(counter))
		if amount > 0 and rate is not None:
			total += Decimal(amount) * rate / counters.divisor(counter)
	return total


class PriceBook:
	"""Every sell rate the site holds, by pricing id, read once per run. A Disabled pricing is in
	it: a gateway charges at it until the push carrying its successor lands."""

	def __init__(self, counters, pricings):
		self.counters = counters
		self.pricings = pricings

	@classmethod
	def load(cls):
		counters = CounterTable.load()
		keys = dict(frappe.get_all("Model", fields=["name", "model_key"], as_list=True))
		pricings = frappe.get_all("Model Pricing", fields=["name", "model"])
		book = cls(counters, {p.name: frappe._dict(model_key=keys[p.model], rates={}) for p in pricings})
		if not pricings:
			return book
		rates = frappe.get_all(
			"Model Pricing Rate",
			filters={"parent": ("in", list(book.pricings))},
			fields=["parent", "counter", "rate"],
			parent_doctype="Model Pricing",
		)
		for row in rates:
			book.pricings[row.parent].rates[row.counter] = Decimal(str(row.rate))
		return book

	def pricing(self, pricing_id):
		"""The pricing a gateway charged at. Unknown is a bug on one side, so it raises."""
		if pricing_id not in self.pricings:
			frappe.throw(f"The gateway charged at pricing {pricing_id!r}, which Grove does not hold.")
		return self.pricings[pricing_id]

	def nano_rates(self, pricing_id):
		"""{counter: nano-USD per unit} — what a route row carries to the gateway."""
		return {counter: nano(rate) for counter, rate in self.pricing(pricing_id).rates.items()}

	def pricing_cost(self, pricing_id, counts):
		return cost(counts, self.pricing(pricing_id).rates, self.counters)


def lock_team(team):
	"""The team row, held until this transaction ends. The pull and a correction take it before
	landing money, and a cap check reads the team FOR UPDATE, so the check sees a drain landed
	whole or not at all."""
	frappe.db.get_value("Grove Team", team, "name", for_update=True)


def usd(amount):
	"""An amount for a message: as many decimals as it has, up to nano, so a cap of a few cents or a
	few millionths reads as itself rather than as 0.00."""
	return f"{float(amount):.9f}".rstrip("0").rstrip(".") or "0"


def committed(team, caps=None, lock=True, box_spent=None):
	"""USD of the team's spend limit the month has spoken for: each live key's cap or what it spent
	this month, whichever is more, plus what its revoked keys spent — a revoke frees a cap, never
	the spend. `caps` are proposed caps by key name; one for a key with no row yet counts as given.
	A key's month is `box_spent` (`usage.peek_team`) or the records, whichever is more — the
	records lag the boxes by up to an hour, the boxes lose what a restore or a dead spool line left
	behind, and everything recorded was counted on a box first, so a sum would double. `lock` reads
	the keys FOR UPDATE, so two raises serialized on the team row see each other's caps rather than
	the snapshot taken before the lock."""
	query = "select name, cap, status from `tabGrove API Key` where team = %s"
	if lock:
		query += " for update"
	keys = frappe.db.sql(query, [team], as_dict=True)
	spent = month_spent_by("api_key", [k.name for k in keys])
	proposed = caps or {}
	box_spent = box_spent or {}
	total = Decimal(0)
	for k in keys:
		recorded = spent.get(k.name, Decimal(0))
		counted = Decimal(str(box_spent.get(k.name, 0)))
		cap = Decimal(0)
		if k.status == "active":
			cap = Decimal(str(proposed.get(k.name, k.cap) or 0))
		total += max(cap, recorded, counted)
	live = {k.name for k in keys if k.status == "active"}
	unclaimed = [cap for name, cap in proposed.items() if name not in live]
	total += sum((Decimal(str(cap or 0)) for cap in unclaimed), Decimal(0))
	return float(round(total, 9))


def month_spent_by(field, names):
	"""{name: USD spent this month} by `field` (team, api_key or subscription_key): Σ the Usage
	Records served on a day of this UTC month — the gateway's own day, so the month its
	`spent:<month>` counts — the corrections Grove made on one among them. A revoked key counts:
	what it spent is still the team's. A key's sum is its records under the team holding it now:
	what a handed-over key spent as a trial's stays the trial team's (`GroveAPIKey.transfer`). A
	team's is its API keys' alone: what its Subscription keys spent is `pool_spent`."""
	if field not in MONTH_SPENT_BY:
		raise ValueError(f"month_spent_by sums by one of {tuple(MONTH_SPENT_BY)}, not {field!r}")
	if not names:
		return {}
	first = utc_today().replace(day=1)
	own = "and r.api_key is not null"
	if holder := MONTH_SPENT_BY[field]:
		own = f"and exists (select 1 from `tab{holder}` k where k.name = r.`{field}` and k.team = r.team)"
	spent = frappe.db.sql(
		f"""select r.`{field}`, sum(r.cost) from `tabUsage Record` r
		where r.`{field}` in %(names)s and r.day >= %(first)s {own} group by r.`{field}`""",
		{"names": names, "first": first},
	)
	return {name: Decimal(str(total)) for name, total in spent}


def slice_of(day):
	"""Which of its month's 4 slices a UTC day is in: days 1-7, 8-14, 15-21, 22 to the end. The
	gateway's own rule (`domain.SliceOf`)."""
	return min((day.day - 1) // 7, 3) + 1


def slice_ends(day):
	"""The UTC day the slice of `day` gives way to the next: the 8th, 15th or 22nd, or the 1st."""
	number = slice_of(day)
	return day.replace(day=number * 7 + 1) if number < 4 else frappe.utils.get_first_day(day, d_months=1)


def pool_spent(team):
	"""{slice: USD} `team`'s Subscription keys spent this UTC month, off the records: what the
	dashboard shows. The gate is the box's own count, up to an hour ahead of this."""
	rows = frappe.db.sql(
		"""select day, sum(cost) from `tabUsage Record`
		where team = %s and subscription_key is not null and day >= %s group by day""",
		[team, utc_today().replace(day=1)],
	)
	spent = dict.fromkeys(range(1, 5), Decimal(0))
	for day, total in rows:
		spent[slice_of(day)] += Decimal(str(total))
	return spent


def validate_price_rows(rows, key):
	seen = set()
	for row in rows:
		if row.rate is None:
			frappe.throw(f"Row {row.idx}: a blank rate is not a price — 0 means free.")
		if row.rate < 0:
			frappe.throw(f"Row {row.idx}: a rate cannot be negative.")
		k = key(row)
		if k in seen:
			frappe.throw(f"Row {row.idx} repeats {k} — one rate per counter per date.")
		seen.add(k)


def remembered_figures(team, read):
	"""`read()` for `team`, kept until something moves its figures (`forget_figures`) and
	FIGURES_SECONDS at most: spend, keys and this month's usage read together, so every page
	shows one moment. The UTC day travels with them: a new day, so a new month, reads afresh.
	Read past the per-request memo, so a bust earlier in this request shows."""
	key = f"figures:{team}"
	figures = frappe.cache.get_value(key, use_local_cache=False)
	if not figures or figures["day"] != str(utc_today()):
		figures = {"day": str(utc_today()), **read()}
		frappe.cache.set_value(key, figures, expires_in_sec=FIGURES_SECONDS)
	return figures


def forget_figures(team):
	"""What the console shows right after an action calls this: a drain landed, a key, the team or
	its tier saved. A correction or a switch of the default tier waits FIGURES_SECONDS out instead. Now, and again once this
	transaction commits, since a read in between would keep the old rows."""
	key = f"figures:{team}"
	frappe.cache.delete_value(key)
	frappe.db.after_commit.add(lambda: frappe.cache.delete_value(key))
