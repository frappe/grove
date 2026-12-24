# `billing/` — what a call cost

Usage is counted under Usage Counters, priced by the Model Pricing the gateway charged, landed as Usage
Records by the drain (`../pathway/usage.py`, `reconcile.py` next to it). Counting never reads
pricing; no spend is stored, every money figure is read off the records. The pushes
and the drain are in [`../README.md`](../README.md).

## Files

| File | Owns |
|---|---|
| `pricing.py` | The counter table (`CounterTable`: the Usage Counter rows, their units, parts and bases, validated before a push), prices per counter (`PriceBook`: by the pricing id the gateway charged), `month_spent_by` (this month's spend of a team or a key, off the records and the corrections; never stored). |
| `report/revenue/` | Revenue report: what each drain was billed, cut by model, API key, team or day. |
| `report/vendor_reconciliation/` | Vendor Reconciliation report: per UTC day and model, what Grove charged users beside what the vendor billed Grove. |
| `usage_report.py` | The hourly push of AI cost to Central (`UsageReport`): one line per team, model and UTC landing day, signed, confirmed into `Usage Report Day`. |
| `usage_evidence.py` | How each pushed line was derived (`DayEvidence`): per team and model of a landing day, the requests, tokens and cost per pricing at its rates, a digest of the records summed, and the corrections among them. |
| `vendor.py` | What a vendor billed Grove, read live off its billing API (`vendor_figures`): Baseten's usage and cost APIs, paged, at most 90 days. |

## Doctypes

| Doctype | Owns |
|---|---|
| `Usage Counter` | One counter usage is counted and priced under, named by its key. A root row has a unit (Mtok or request) and may be a part of a container root; a derived row is a root plus `min_prompt_tokens`, counted instead of its base when the whole prompt exceeds it and billed at the base's rate when a pricing holds none. Never edited after insert; never deleted while a Usage Record names it. Shipped in the catalog; the roots are pushed inside every pricing, a derived row inside the pricings that rate it. Grove Control reads. |
| `Model Pricing` | A model's SELL price: one Enabled doc per model, one rate per counter. Enabling one disables the last; the next push carries it to every gateway, which tags each request with the id it charged. A Disabled draft is editable; once enabled it is never edited, disabled by hand or re-enabled, and its form is read only. Duplicate starts a new Disabled draft with its own window. A counter with no row bills 0, except a derived counter, which then bills at its base counter's row; a derived row needs that base row, and a part's variant its container's. A model cannot be published without one, so free on purpose is a pricing with rates 0; enabling one never publishes. The Model form shows a banner while no pricing is enabled. Carries its model's Geography, fetched, so the pricings of one key — a doc per geography — tell apart in the list. |
| `Model Pricing Rate` | One counter's sell rate (child). |
| `Usage Record` | One key's usage in one drain of one store on one UTC day — the day the gateway served it, off the gateway's clock, so a day or a month here is the gateway's own (unique on drain id + key + `day`), inserted by the pull and never updated: the key and its team, the store (Link), the drain id, the day, requests, `total_tokens` (prompt and completion once each, no part again: a cheap read beside the JSON), `cost` (Grove's price) and `gateway_cost`. Every record is audited and counts as revenue. The per-model detail — pricing, requests, counters and Grove's cost — is one hidden JSON field (`usage`) the form renders as a table, so a record is one row however many models it touched. One entry per pricing the gateway charged at (its `p:` tags); a gateway serves no model without one, and its `m:` metrics are not read. A Grove correction is a record too, the one kind no drain wrote: `cost_discrepancy` names the decision (unique: one correction per decision), `cost` is the delta, its one `usage` entry carries the pricing and its model key with no requests or tokens, `day` is the UTC day it was resolved, and the drain id and store are blank. Every money read (`usage_record.money_rows`, `pricing.month_spent_by`) sums it with the rest. |
| `Stuck Usage` | Usage on one store the pull keeps failing to record. For a team: the gateway holds the usage and re-sends it every pull; this row says which keys, since when, how many attempts, the last error and payload — one open row per (team, store), resolved by the pull that lands it, which lists the Usage Records it wrote on the row; **Pull Now** pulls just that team. For a dead line (`dead_line` set, team blank when unreadable): the gateway has dropped it and this row is the only copy; **Mark Resolved** closes it. An open row is never deleted; Log Settings clears resolved ones, and their list, after 90 days. |
| `Stuck Usage Record` | One Usage Record the pull that resolved a Stuck Usage row wrote (child): the record, its key and its day. The row owns the list, so a purged row takes it along and a record never points at a row that is gone. |
| `Cost Discrepancy` | One Usage Record and pricing where the gateway's cost differs from Grove's price of the same counters. Logged by the pull, which decides only a dead line's (the box charged none of it: gateway corrected, its whole price owed, `Reconciler.audit`); a person decides the rest: **Grove is wrong** lands a `Usage Record` of the delta that names the row; **Gateway is wrong** writes a Pending `Gateway Spend Adjustment`, and the projection tick moves the gateway's `spent` for that key on that store by minus the delta (`/spend-adjust` through the store's writers, once per discrepancy). Either way the row keeps the decision alone: `resolution` and `resolved_on` (site time); blank is open. The money is a record of its own, a `Usage Record` naming the row for Grove's side and a `Gateway Spend Adjustment` for the gateway's, and the Usage Record it audited is never changed. System Manager only. |
| `Gateway Spend Adjustment` | The gateway side of a Cost Discrepancy resolved as the gateway's error: the store, the key, and the USD its spend counter for the key is owed (minus the delta). Pending until a box answers the projection tick's `/spend-adjust`, then Applied with the counter the box reported and when (with none when the store answers that it no longer holds the key: revoked since the pull, nothing left to lift). One per decision (unique on the Cost Discrepancy), written by **Gateway is wrong** or by the pull for a dead line, moved to Applied by the tick, never edited by hand. System Manager reads; nobody edits or deletes. |
| `Usage Report Day` | The usage report's outbox: one row per team, model and UTC landing day (unique), with the value last sent (nano-USD), its `as_of`, when it was sent and confirmed, and its `status`: Pending (sent again next run), Confirmed (Central took this value) or Refused (Central rejected it with `retry` false; sent again only when the value changes), with Central's last `reason`. The value is always recomputed from the Usage Records; the row only says whether the day still has to go. Written by the report alone, past the ORM, through `UsageReportDays`; rows of days older than the report window are deleted by the next run. System Manager reads. |

## Prices and caps

Money is decided in the control plane. The gateway holds its own copy — rates per pricing on its
routes, each key's budget on its record, its own spend counter per key — and gates on it. Grove
keeps its own spend per key, and every pull compares the two charges. One rate table, joined at
evaluation and never snapshotted onto usage:

- **SELL** — `Model Pricing`, one **Enabled** doc per Model with one rate per counter. Enabling one
  retires the predecessor in the same save, and the next push carries it to the gateways. Each
  gateway switches when its push lands and tags every request's counters with the pricing id it
  charged, so the pull bills the same rates whichever side of the switch a request fell on. A
  Disabled draft is editable. Never disabled by hand, never re-enabled, never edited once enabled:
  a wrong price is a new pricing plus a credit in Central. `enabled_on` is the day it was enabled.

**No pricing, no serving.** A model is routed only while it is **Published**
(`routes.published_routes`), and Published is ticked by hand: the save refuses a model with no
Enabled pricing or with nothing serving it. Enabling a pricing never publishes, nor does a replica
going Active; a model nothing serves any more is unpublished on its own and re-ticked by hand.
Free on purpose is a pricing with rates 0 — a self-hosted ASR, an internal model — so a missing
pricing always means a model not yet on sale. The Model form shows a banner while it has none, and
another once Published while no grant names it (`Model.is_granted`: a user's Allow, or a Model Group
with a user in it) — routed, but every key is told access not allowed and `/v1/models` omits it.

Usage is recorded whatever the price. A counter with no sell row bills 0, and nothing is logged.
Every counter a model emits needs a row (vLLM emits `prompt_tokens`,
`cached_tokens` with `--enable-prompt-tokens-details`, `completion_tokens`). A duration-shaped
transcription or a realtime session (`101`) emits `audio_seconds` beside `request_count`, priced per
minute when the model carries an `audio_seconds` rate. A streamed transcription (`stream=true`) is
reported in tokens with no duration, so a model sold by the minute carries a `prompt_tokens` rate
too, at what the vendor charges a token of audio: one request is counted in seconds or in tokens,
never both. A `text`, `srt` or `vtt` answer carries no usage at all and bills nothing.

The counters are the `Usage Counter` table, shipped in the catalog (`catalog/catalog.json`,
inserted when missing) and pushed to the gateways inside each pricing, so the two sides count
under the same rows. A **root** counter is a bucket the gateway fills from the response; a
**derived** one is a root plus a condition, counted instead of its base when the request's whole
prompt exceeds `min_prompt_tokens`. Today's rows:

| counter | rate unit | from the response |
|---|---|---|
| `prompt_tokens` | USD / Mtok | the whole prompt; its rate charges what the four counters below left of it (guard: cached + writes > prompt → all plain) |
| `cached_tokens` | USD / Mtok | Anthropic `cache_read_input_tokens`, OpenAI/vLLM `prompt_tokens_details.cached_tokens` |
| `cache_write_tokens` | USD / Mtok | Anthropic 5-minute writes: `cache_creation_input_tokens` − 1h; OpenAI `prompt_tokens_details.cache_write_tokens` |
| `cache_write_1h_tokens` | USD / Mtok | Anthropic `cache_creation.ephemeral_1h_input_tokens` |
| `audio_tokens` | USD / Mtok | audio in the prompt: `prompt_tokens_details.audio_tokens`, a transcription's `input_token_details.audio_tokens`; capped at what the cache left |
| `completion_tokens` | USD / Mtok | the whole completion, `completion_tokens` / `output_tokens`; its rate charges what audio output left of it |
| `completion_audio_tokens` | USD / Mtok | audio in the completion: `completion_tokens_details.audio_tokens`; capped at the completion |
| `request_count` | USD / request | every request the upstream took (2xx or a realtime 101), finished or cut short; a refusal, a 5xx or no answer is not a request |
| `audio_seconds` | USD / minute | duration-shaped transcriptions (`usage.seconds` or `verbose_json` `duration`) and hijacked realtime sessions (`101`, connected seconds rounded up) |
| `*_above_272k` | USD / Mtok | derived from `prompt_tokens`, `cached_tokens`, `cache_write_tokens` and `completion_tokens` at 272 000: that counter's tokens of a request whose prompt exceeds it |

**The prompt rate charges the uncached part.** Counting records what the vendor reports; charging
subtracts (`pricing.cost`, pathway `domain.Cost`). A counter's rate is charged on what its parts
left of it, and each part at its own rate, so a token bills once:

`part_of` on a root row names its container (`cached_tokens`, `cache_write_tokens`,
`cache_write_1h_tokens` and `audio_tokens` are parts of `prompt_tokens`; `completion_audio_tokens`
of `completion_tokens`). A derived counter's parts are its base's parts at the same threshold.

A part with no row bills 0, like any counter: a pricing with no `cached_tokens` row gives cached
tokens away, and an audio-out model needs a `completion_audio_tokens` row.

**Above 272k.** A vendor that charges a higher rate for the whole request once the prompt passes
272 000 tokens (OpenAI) is priced with the `_above_272k` rows. Two rules:

- **Counting**, in pathway, from the pushed table. A request whose prompt (plain, cached, written
  and audio together) is strictly past a derived counter's threshold is counted under that counter
  instead of its base. The table is the pricing's own: every root, and the derived rows the
  pricing rates (`CounterTable.get_priced`), so a pricing with no 272k rates never splits. A root
  with no derived row at that threshold stays where it is: hour writes and audio have one rate at
  any prompt size, so a long request's are counted in `prompt_tokens`, its audio output in
  `completion_tokens`, and only the rest above 272k. That keeps a summed drain priced as its
  requests would be apart.
- **Charging**, the same on both sides (`pricing.cost`, pathway `domain.CounterTable.Cost`). A
  counter bills at its own rate. A derived counter the pricing holds no row for bills at its base's
  rate: a drain counted under an older table, which split for every pricing, prices as the box
  charged it.

A derived row needs its base row (`Model Pricing` refuses it otherwise): a shorter prompt bills
there. A part is bracketed exactly like its container or not at all (`CounterTable.validate`,
run before every push): otherwise a request could land a part's variant inside a container
variant whose parts do not subtract it.

A new bracket or a new vendor fee is rows, not a release: a derived counter is a doc; a new root
is a doc plus the one parser line in pathway that fills its bucket from the response.

**Revenue and usage reads.** The `Revenue` report (Desk) sums what each drain was charged —
Grove's cost in each record's per-model detail, the corrections Grove made among them — grouped by model, API key, team or day over a date range,
with a total row; export from the report toolbar. The `Vendor Reconciliation` report (Desk, prepared: it runs in the background and the latest run is shown) takes a vendor (a select of those with a billing read: Baseten) and a UTC day range that ends yesterday at the latest (today's figures still move on both sides) and shows, per model or per day and model (Group By), Grove's requests, input, cached and output tokens and charged cost beside the vendor's own requests, tokens and billed subtotal, with the margin and a total row; a vendor cell that disagrees with Grove's reads red. The vendor side is read live from the vendor's billing API by `vendor.py`, once per vendor account across the vendor's Model Provider records, with the enabled keys whose **Used For** names Billing (none: the report refuses, naming the vendor) — a key's **Account**, or the key itself when it names none, so two keys of one account (a rotation) read once and two accounts in one record both read (Baseten only so far, at most 90 days a range, the retention here); the Grove side is one grouped query over the records' per-model detail, a Grove correction's cost among them on the day it was resolved. A model only the vendor saw gets a row under its upstream id. `api.usage.usage(teams, from_date, to_date | period | month | pulled_after, pulled_until, key_hash)` gives a control client requests and cost (what was charged; a Grove correction adds its cost under its model on the day it was resolved)
per team and model (periods: Last 7 Days, Last 30 Days, This Month, Last Month),
and the per-model summary again per UTC day (`daily_summary`, for a chart; a day with no usage has no entry),
with `as_of` = when the newest usage in the range was pulled. `pulled_after`/`pulled_until` (RFC 3339 UTC, until exclusive) read by when a record or a correction landed (`creation`) instead of by day: Central's invoice is every record landed since its last one, so a drain that lands late goes on the next invoice and nothing is billed twice. Each is one grouped SQL statement
over `usage_record.money_rows`: `JSON_TABLE` of the records (one column per Usage Counter), on
the (team, day) and (api_key, day) indexes: nothing is summed in Python.

**Nothing here is deleted.** No role holds `delete` on Grove Team, Grove API Key, Usage Record, Stuck Usage, Cost Discrepancy, Model Pricing, Model or Model Provider
(`tests/test_delete_permissions.py` pins the list). A key is revoked (stamped `revoked_at`; `figures` stops listing it after `REVOKED_KEY_LISTED_DAYS`, 65) and a pricing is superseded. The one exception is a team that asks: with `Grove Team.clear_revoked_keys` ticked, the daily `grove_api_key.clear_revoked` deletes its keys revoked more than `clear_revoked_keys_after_days` ago, and only those no Usage Record, Stuck Usage, Cost Discrepancy, Gateway Spend Adjustment or Key Transfer names.
DocPerm does not bind Administrator or `ignore_permissions`. Two exceptions, both through Log Settings and never by hand: a resolved Stuck Usage row is
history and is cleared after 90 days; a Usage Record served more than 90 days ago (its UTC `day`, `usage_record.RETENTION_DAYS`) is purged in chunks, except one a Cost Discrepancy names (`usage_record`), which stays as that correction's evidence; the correction itself is a record like any other and goes with its day.
No money read needs a record that old (`month_spent` is this month's, an invoice is a landing window), so what goes is history: the usage API and the Revenue report stop at the retention.

**Postpaid, under the tier.** AI is billed in arrears by Central. Grove meters, prices and gates;
it holds no money that must not run out. What gates is:

- **Each key's `cap`.** The gateway holds `budget` = `cap` in nano-USD on the key's
  record, counts the key's spend per UTC month on the same record (`spent:<YYYY-MM>`; a new month
  is a field not yet written, which reads 0, so nothing resets and nothing runs at midnight), and
  refuses at `spent >= budget` (402, saying the team's `cap_message` when it has one). A team whose **Key Cap Window** is Total has its keys pushed
  with `budget_window: total`: the box counts their spend in one field (`spent:total`) that never
  turns over, so a key spent is spent for good — a trial team's budget. Such a team has no
  spend limit: its caps are for life, so the month binds nothing, the checks below skip it and
  `figures` reports `spend_limit` null; the revokes bound it instead. Every key is pinned to one geography, so all its spend lands
  on one store and that store gates it exactly. A key is minted at 0 and refused until
  `api.keys.update_key(cap=)` gives it one.
- **The team's `Tier`**, named by Central from the team's trust tier (`api.teams.update_team`, by
  Central's Webhook at `api.teams.team_webhook`, signed with the control credential and locking an
  address out for five minutes after three bad signatures, and `api.teams.rename_tier` when a label changes; `Beginner`
  … `Elite`, the catalog seeds the ladder and owns its rate limit rows; the operator edits
  `spend_limit` in Desk): its `spend_limit` (USD a month; the team's own `spend_limit_override`,
  set in Desk, raises it, never lowers it, until the tier's limit is above it, by a tier change or the tier's own edit) and the rate limits the team runs under
  per model, counted for the team as a whole however many keys it holds (a key's own rows are a
  second gate beneath; see `grove/doctype/README.md`). What the month has spoken for stays within the spend limit:
  each live key's cap or what it spent this month, whichever is more, plus what revoked keys spent
  (`pricing.committed`), so the keys together never outspend the tier on any mix of stores, and
  moving a spent cap to another key or revoking and minting afresh frees nothing. Only a raise, a
  mint or a revive is checked, a key's month being the records or what its box counts, whichever
  is more (`usage.peek_team`: each key's own counter, the one its cap is gated on, read in one call
  per store with no lock; refused rather than stale while a store cannot be read or pushes are
  paused). A tier's spend limit cannot be lowered while a Monthly team on it holds an active key. A team moved to a lower tier keeps its keys: the lower limit
  refuses a new cap or a raise until the caps fit; a revoke frees the key's cap, never its spend.
  A team with no tier runs under the default tier (Grove Settings), and a tier Central names
  before Grove has one is created as a copy of it.
  Central also sets **`suspended`**.
- **`suspended`**, set by Central when an invoice goes unpaid or by Desk's Suspend Keys on the team
  (then marked `suspended_at_grove`, which Central's sync cannot lift), pushed as `limited` on the
  team's record: every key of the team answers 402 whatever its cap says.

**What Central reads.** `api.usage.figures(team)`: `spend` (`month_spent`, this UTC month's
records of every key the team held, revoked ones too, plus what Grove corrected, nothing
stored; `capped`, Σ live caps; `committed`, what the month has spoken for, the figure a raise is
checked against; `spend_limit`; `limits`, the team's rate limits in force, its tier's rows with its own laid over them; `limit_scope`, `Model` or `Key`, how its tier counts them; `suspended`), `keys` (live first, newest first within each, with its cap, `month_spent` and `limits`, the rows its team runs under, always a list), `usage` (this month, every key) and `awaiting_first_request` (the team's own field: ticked until its first usage lands, then never again), read together and kept in the site
cache until something moves them — a drain lands, a key, the team or its tier saved — and 30 minutes
at most, so every console page shows one moment; a correction or a switch of the default tier waits
those minutes out.
`api.usage.pull_usage(team)` drains the team now and answers its figures afresh (2 an hour per team,
then 429). `api.usage.usage(...)` reads any other window.
Credit, invoices and payment are Central's: it bills what landed since its last invoice from
`api.usage.usage(pulled_after=, pulled_until=)`, its Credit Wallet used first. Grove holds no money.

**What Grove pushes to Central.** Every hour (`usage_report.report_usage`, `hourly_long`) Grove
POSTs `central.billing.api.metering.report` at Grove Settings' **Central URL**: per team (the
`subject`, Central's team name), model (`dimension`; `""` for a correction that names none) and
UTC **landing day** (the UTC date a record was created in Grove, not the day it was served), the
day's cost so far: meter `cost`, `value` in nano-USD (may be negative after a correction),
`amount` in USD, currency `USD`. The value is summed in SQL as a decimal off `money_rows` over the
day's UTC bounds turned to site time (never `date(creation)`), never through the float `usage()`
API. `as_of` is taken before the records are read. A run goes day by day, oldest first, holding
one landing day's lines at a time and committing the outbox after each batch, so a run killed part
way (the first one reads the whole window) keeps the days it sent and the next run goes on from
the newest day in the outbox. Batches hold at most 1,000 lines, signed as
base64 HMAC-SHA256 of the raw body with **Central Report Secret** (`X-Central-Service: ai`,
`X-Central-Signature`). Central sets the secret with `api.control.set_report_secret(secret)`
(control clients only, POST). A run reads only the landing days whose value can still change: the
last **Resend Days** (default 3, at least 1; a site with none stored uses the default), the days still Pending, and every day since the newest
day in the outbox (a pause or a failed run left those unsent); with an empty outbox it reads the
whole window. Every writer stamps a Usage Record as it is written, so an older landing day cannot
change; a Confirmed or Refused day past the resend days is never read again. Of what it reads, a run
sends a line when its day has no outbox row, is Pending, has a value other than the one last sent,
or is one of the resend days:
Grove commits a whole gateway answer at once, so a record stamped 23:59:50 UTC can appear after
midnight, and Central keeps the line with the newer `as_of`. A line is Confirmed only when no
rejection in Central's reply could name it (`CentralReply`): a rejection names a line by `subject`,
`day` and `dimension` (a null `dimension` names the blank model), and a field it leaves out (an
older Central sends only `subject` and `reason`) or a blank `subject` or `day` matches every line,
so all of them stay Pending. A rejection that is not an object, or whose `subject` is not a string,
holds the whole batch Pending. One whose `day` is not a string holds its subject's model on every
day, and one whose `dimension` is not a string holds every model of its subject's day. None of
these names a line exactly, so none refuses one. A line rejected with `retry` true, or without
`retry`, or by a rejection that does not name it exactly is sent again next run; one that every
matching rejection names exactly with `retry` false is Refused and sent again only when its value
changes. A refused call (bad signature, bad `as_of`), a 5xx, no answer, or a reply with no
`message.rejected` list fails the run and leaves the batch unconfirmed for the next hour. **Pause
Usage Report** stops it; with no Central URL or secret it sends nothing.

**Each line carries its evidence.** A line also sends `evidence`: how its value was derived,
read by `usage_evidence.DayEvidence` over the same landing window (`usage_record.landing_window`)
and team filter as the value, with the run's one `PriceBook`. It is recomputed with the value
each run and is never part of the line's key or of the compare that decides whether a line is due,
so a change in evidence alone sends nothing. Central keeps it in the signed report body for a
dispute and ignores keys it does not know; Grove ignores keys it does not know in Central's reply
(`underived`, for one). Times are UTC strings ending `Z`; costs are decimal strings in USD.

```json
{"v": 1, "requests": 4, "tokens_in": 301010, "tokens_out": 57,
 "pricings": [{"id": "<Model Pricing>", "requests": 3,
   "counters": {"prompt_tokens": 1010, "completion_tokens": 50},
   "rates": {"prompt_tokens": "0.3", "completion_tokens": "1.2"}, "cost": "1.750000000"}],
 "records": {"count": 2, "sha256": "<hex>", "first_at": "2026-11-20T10:00:00Z", "last_at": "2026-11-20T11:00:00Z"},
 "corrections": {"count": 1, "cost": "-0.500000000", "discrepancies": ["<Cost Discrepancy>"]},
 "truncated": false}
```

| Key | What it holds |
| --- | --- |
| `requests` | Requests of the usage records (a correction has none). |
| `tokens_in`, `tokens_out` | The whole prompt and completion tokens: `prompt_tokens` and `completion_tokens` with their long-prompt rows, never their cached or audio parts again. |
| `pricings` | Per pricing the gateway charged at, usage records only: its requests, its non-zero counters, the sell rates it holds (USD per unit, `{}` for a pricing Grove does not hold) and its cost. |
| `records` | Every record summed, corrections included: the count, SHA-256 of their names sorted by byte order (`utf8mb4_bin`, not the table's case-blind collation) and joined by `,`, and the first and last landing time. |
| `corrections` | The Grove corrections among the records: count, cost, and at most 20 Cost Discrepancy names. The line's cost is the pricings' cost plus this. |
| `truncated` | True when part was left out: the digest (the joined names reached the server's `group_concat_max_len`, so `sha256` is omitted), or the counters and rates of every pricing (more than 8 pricings, then only the 8 costliest are kept, or over 8 KB of canonical JSON). |

**The 30-day window.** A landing day older than 30 days (`usage_report.WINDOW_DAYS`) is never sent,
and its outbox row is deleted. The Usage Record purge does not ask the outbox, so a day the purge
has partly taken must never be sent again: a newer `as_of` would replace Central's correct value
with a smaller one. The window must stay well inside the purge horizon (`RETENTION_DAYS`, 90).

**Two spends, one input.** The gateway's `spent:<month>` per key and store, and Grove's records
per key, are each priced at the same pricing id; neither side writes the other's. A key on
a flushed Redis starts its month's counter at 0 and so gets exactly its cap again; nothing raises
it back, and nothing detects a flushed Redis or a drain lost inside the gateway: the per-drain
compare below cannot see either.

**The drain.** The gateway counts each key's usage in `usage:<prefix>:<YYYY-MM-DD>`, one bucket per
UTC day it served the key, named off the clock that names the key's `spent:<month>`. A pull GETs
`/usage`: the gateway sets every live bucket aside under a new drain id and returns it with every
earlier one Grove has not acknowledged, as `{drain id: {key: {day: hash}}}` (`?keys=` narrows both
to one team's keys). Grove inserts one Usage Record per key per day, on the hash's day — so a day
or a month in Grove is the gateway's own, however late the pull — unique on drain id + key +
`day`. It bills the record to the key, commits, then POSTs `/usage/ack` with the (drain id, key, days) of every
team that landed. Every other one comes back next pull; a re-sent one records nothing twice. A day
of `""` (a gateway from before it bucketed by day) lands today. The acked counters are kept
for Grove Settings' **Usage Retention** (rendered into each gateway's `config.json`, default
`72h`). A record is one row: the key, the store (a Link — a key used in several geographies gets
a record per store per drain), the drain id, the day, and the totals: requests, `total_tokens`
(prompt and completion once each, `CounterTable.whole`: the cheap read, no JSON unnest), `cost`
(what Grove billed) and `gateway_cost`; the per-model detail — pricing, requests, the
counters, Grove's cost — is one hidden JSON field the form renders as a table. The gateway's own view
of the key (`key_spent`, `key_balance`) rides the same hash and is not recorded.

**When the store goes down.** New requests fail closed (503). A request already running when it
went down still finishes, and its usage goes to a local spool file on the gateway (`usage_spool`)
instead of being lost; the gateway replays it into the store once the store answers, each line
once (a request-id marker). A line that still fails with the store healthy becomes a **dead line**
and rides the next pull (`dead` in the `/usage` answer): Grove lands it like any usage under the
drain id `dead:<request id>` and, since the box charged none of it, decides a Cost Discrepancy of
its whole price as the gateway's error, so the next tick lifts the key's counter to meet the records
(a revoked key's or a past month's is billed and owed nothing: that counter gates nobody now); or
keeps it as a Stuck Usage row when it cannot be read or names a key Grove does not hold. Either way it acks the line so the
gateway drops it. The pull's Pathway Sync row shows `spool:N dead:N` while a gateway still holds any.

**What a pull audits** (`Cost Discrepancy`, one row per Usage Record and pricing): the gateway's
`p:<pricing>:cost` against Grove's price of the same counters at that pricing, beyond one nano-USD
per counter per request (the gateway truncates per counter). A price change never raises one: both
sides price each request at the pricing the gateway tagged it with. Nothing but a dead line's is corrected on its own.
A System Manager decides which side is wrong:

| button | does |
|---|---|
| Grove is wrong | The row is stamped `Grove corrected` / `resolved_on`, and a `Usage Record` of the delta alone lands under the pricing's model on today's UTC day, naming the row (`cost_discrepancy`), which every money read (usage API, Revenue, `month_spent`) sums from then on, so Grove's spend meets the gateway's; the Usage Record it audited is untouched |
| Gateway is wrong | The row is stamped `Gateway corrected` / `resolved_on`, a Pending `Gateway Spend Adjustment` is written, and nothing is sent from the button. The next projection tick sends `POST /spend-adjust` through the store's writers in turn: the gateway's `spent` for that key on that store moves by minus the delta, applied once under the discrepancy's name, and the answer marks the adjustment Applied with the counter the box reported. A tick that fails leaves it Pending for the next; a store that no longer holds the key (revoked since) answers 404 and the row is Applied with no counter; a decided row takes neither button |

A refund or a charge the customer is owed is a credit in Central, separate from both. A drain
from a gateway that predates tagging has no drain id: it is priced by the day and audited for
nothing. Translations and realtime sessions carry no usage: `request_count` only.
