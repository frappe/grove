# grove/billing: usage, prices and caps

## Purpose

The gateway counts usage under Usage Counters. Grove prices that usage at the Model Pricing that the gateway charged at, and writes it as Usage Records. The usage pull writes the records (`../pathway/usage.py`, with `reconcile.py` next to it). Counting never reads a rate: the gateway reads only the counter table that the pricing carries. Grove stores no spend on a key or a team and holds no money. It sums every money figure from the records, and Central owns credit, invoices and payment.

The pushes and the usage pull are described in [`../README.md`](../README.md).

Main sections:

- [Money model](#money-model): which side decides money, and which side gates.
- [Sell price](#sell-price): Model Pricing and the publishing rule.
- [Usage counters](#usage-counters): the counter rows, the charging rule, the rounding and the 272k rows.
- [Caps and limits](#caps-and-limits): the key cap, the team's Tier and suspension.
- [Usage pull](#usage-pull): how usage becomes Usage Records, and what a failure leaves.
- [Cost audit](#cost-audit): Cost Discrepancy and Gateway Spend Adjustment.
- [Layout](#layout) and [Doctypes](#doctypes): the files and the records.
- [Operation](#operation): the scheduled jobs, the reports and the API that a control client reads.
- [Failure behavior](#failure-behavior): a store that is down, dead lines, Stuck Usage and a flushed store.
- [Constraints](#constraints): deletion and retention.

## Money model

Grove decides money. The gateway holds its own copy and gates on it. The copy has three parts:

- The rates and the counter table of each pricing, on the gateway's routes.
- The budget of each key, on the key's record.
- The gateway's own spend counter per key, on the same record.

Grove's spend per key is the sum of its Usage Records. Each usage pull compares what the gateway charged with Grove's price of the same counters, per record and pricing. Both sides price at the pricing id that the gateway tagged the request with.

A push never writes the gateway's spend counter. Grove moves that counter only with a [Gateway Spend Adjustment](#gateway-spend-adjustment). The gateway never writes a Usage Record.

There is one rate table: the sell price on Model Pricing. Grove prices usage when the usage pull records it. A record stores the pricing id and the cost, not the rates.

Grove meters, prices and gates. Grove has no code for credit, invoices or payment: those belong to Central. A control client that invoices reads the records that Grove inserted in a time window, with `api.usage.usage(pulled_after=, pulled_until=)`.

## Sell price

Model Pricing holds the sell price of one Model. Each rate is one Model Pricing Rate row: a counter, and a rate in USD per unit of that counter.

- A Model has at most one **Enabled** Model Pricing. A pricing has at most one rate row per counter.
- A rate cannot be blank or negative. A rate of 0 is a price: the counter is free.
- A new pricing is **Disabled**. A pricing that was never enabled is a draft, and a draft is editable.
- The save that first sets **Enabled** writes the UTC day into `enabled_on`.
- After that save, nobody changes the Model or the rates, disables the pricing by hand, or enables it again. Its form is read only.
- **Duplicate** copies the Model and the rates into a new Disabled draft. It does not copy `status` or `enabled_on`.
- To correct a wrong price, enable a new pricing and give a credit in Central.
- Model Pricing carries the Geography of its Model as a fetched field. A vendor model can have one Model doc per geography under one model key. This field tells the pricings of one key apart in the list.
- **Load Pricing** on the Model form inserts the rates of the catalog as a Disabled draft. The button shows only while the catalog has rates for the model key and the Model has no Model Pricing.

### How a price reaches a request

1. An operator enables a Model Pricing. The same save disables the Enabled predecessor of the same Model.
2. The next push carries the pricing, on the route rows of the Model, to each gateway that routes the Model.
3. Each gateway switches to the pricing when it receives the push.
4. The gateway tags the counters of every request with the pricing id that it charged (`p:<pricing>:<counter>`).
5. The usage pull prices the tagged counters at the rates of that pricing. Grove keeps the rates of a Disabled pricing for this.

Thus Grove bills the same rates as the gateway, whether a request came before or after the switch.

### Rates that a pricing must hold

- Grove records usage whatever the rates are.
- A counter with no rate row bills 0, and Grove logs nothing.
- A derived counter with no rate row is the exception. It bills at the row of its base counter.
- A derived row needs the row of its base counter. A derived row of a part needs the matching derived row of its container. The reasons are in [Above 272k](#above-272k).
- A part with no row bills 0, like any counter. A pricing with no `cached_tokens` row gives cached tokens away. A model with audio output needs a `completion_audio_tokens` row.
- Thus every counter that a model emits needs a row. vLLM emits `prompt_tokens`, `completion_tokens`, and `cached_tokens` when it runs with `--enable-prompt-tokens-details`.
- A transcription that reports a duration moves no priced counter except `request_count`. Audio is priced by the token.
- A response with no usage object moves `request_count` only. A realtime session is one such case: the gateway reads no usage from an upgraded connection.

The counters, parts and derived rows are defined in [Usage counters](#usage-counters).

### Publishing rule

Gateways do not serve a model that has no pricing.

- Grove pushes the routes of a model only while the model is **Published** and has an Enabled pricing (`routes.published_routes`).
- An operator ticks **Published** by hand. The save refuses a model that has no Enabled pricing, or that nothing serves.
- A model is served when it has an Active Model Replica, a Running Pod, or a Model Provider with a base URL.
- Enabling a pricing never publishes a model. A replica that goes Active never publishes a model.
- Grove unpublishes a model when a change of a replica, a Pod or an Inference Server leaves nothing that serves it (`model.sync_published`). An operator must tick it again by hand.
- A model cannot be published without a pricing, so a model that is free on purpose has a pricing with rates of 0. Examples are a self-hosted ASR model and an internal model.
- Thus a missing pricing always means a model that is not yet on sale.

The Model form shows two banners:

- One banner shows while the model has no Enabled pricing.
- A second banner shows while the model is Published and no grant names it (`Model.is_granted`). A grant is an Allow row of a team, or a Model Group that lists the model.

In the second case the gateways route the model, but they answer 403 to every key (`access not allowed for model`). `/v1/models` omits the model.

## Usage counters

The counters are the rows of the Usage Counter doctype.

- The rows ship in the catalog (`catalog/catalog.json`). After install and after each migrate, Grove inserts a row that the site does not hold (`catalog.seed.insert_missing`). It never updates or deletes a row that the site holds.
- The name of a row is the key of the counter (`counter_name`).
- Grove pushes the rows to the gateways inside each pricing, so both sides count under the same rows. Every pricing carries the root rows. A pricing carries a derived row only when it rates that row.
- No role holds `delete` on Usage Counter. The System Manager role can create and edit a row. No code refuses an edit of a saved row, and no code checks whether a Usage Record carries the counter.
- The Grove Control role can read the rows.

There are two kinds of counter:

- A root counter is a bucket that the gateway fills from the response. It has a unit (Mtok or request). It can be a part of a different root (`part_of`), which is its container.
- A derived counter is a root plus a condition. It names a root as its base (`base_counter`) and a threshold above 0 (`min_prompt_tokens`). It takes the unit of its base and has no `part_of` of its own.

The gateway counts under a derived counter, and not under its base, when the whole prompt of the request exceeds `min_prompt_tokens`. A derived counter bills at the rate of its base when a pricing holds no rate for it.

### Counter rows

The catalog ships these 12 rows:

| Counter | Rate unit | Source in the response |
|---|---|---|
| `prompt_tokens` | USD / Mtok | The whole prompt. If cached tokens plus written tokens exceed the prompt, the gateway counts the whole prompt as plain. |
| `cached_tokens` | USD / Mtok | Anthropic shape: `cache_read_input_tokens`. OpenAI shape (also vLLM): `prompt_tokens_details.cached_tokens`. |
| `cache_write_tokens` | USD / Mtok | Anthropic shape: `cache_creation_input_tokens` minus the 1h writes. OpenAI shape: `prompt_tokens_details.cache_write_tokens`. |
| `cache_write_1h_tokens` | USD / Mtok | Anthropic shape: `cache_creation.ephemeral_1h_input_tokens`. |
| `audio_tokens` | USD / Mtok | Audio in the prompt: `prompt_tokens_details.audio_tokens` plus `input_token_details.audio_tokens` (a transcription). Capped at what the cache left. |
| `completion_tokens` | USD / Mtok | The whole completion: `completion_tokens` or `output_tokens`. |
| `completion_audio_tokens` | USD / Mtok | Audio in the completion: `completion_tokens_details.audio_tokens`. Capped at the completion. |
| `request_count` | USD / request | Every request that the upstream took (2xx, or a realtime 101), finished or cut short. Any other status, or no answer, is not a request. |
| `*_above_272k` (4 rows) | USD / Mtok | Derived from `prompt_tokens`, `cached_tokens`, `cache_write_tokens` and `completion_tokens` at 272 000. See [Above 272k](#above-272k). |

Mtok is 1 000 000 tokens.

### Charging rule

Counting records what the upstream reports. Charging subtracts (`pricing.cost`, pathway `domain.CounterTable.Cost`). Thus the prompt rate charges the part of the prompt that no part counter holds. To price a set of counters, both sides do these steps for each counter:

1. Take the amount of the counter.
2. Subtract the amounts of its parts.
3. If the result is above 0, charge it at the rate of the counter: amount × rate ÷ unit.

Each part is a counter too, so it is charged at its own rate. Thus each token bills one time.

`part_of` on a root row names its container:

| Container | Parts |
|---|---|
| `prompt_tokens` | `cached_tokens`, `cache_write_tokens`, `cache_write_1h_tokens`, `audio_tokens` |
| `completion_tokens` | `completion_audio_tokens` |

The parts of a derived counter are the derived rows of its base's parts at the same threshold.

### Rounding

The two sides use the same rule and round at different points:

| Side | Unit | Rounding |
|---|---|---|
| Gateway | Whole nano-USD (10⁻⁹ USD) | It prices each request. It truncates amount × rate ÷ unit for each counter. |
| Grove | Exact decimal USD | It prices the summed counters of one pricing in one record. It rounds that sum to the nearest nano-USD. |

- Grove sends each rate to the gateway as whole nano-USD per unit (`pricing.nano`).
- The `cost` of a Usage Record is the sum of the rounded costs of its entries. Thus the record total is exactly the sum of what `usage` stores.
- `cost` and `gateway_cost` are Float fields with 9 decimals.
- The gateway can charge less than Grove by under 1 nano-USD per root counter per request. The [Cost audit](#cost-audit) allows that difference.

### Above 272k

Some vendors, for example OpenAI, charge a higher rate for the whole request when the prompt passes 272 000 tokens. The `_above_272k` rows price such a vendor. Counting and charging each have their own rules.

Counting occurs in pathway, from the pushed table (`metering.UsageFields`):

- The prompt size is the plain, cached, written and audio tokens together.
- If the prompt size is strictly past the threshold of a derived counter, pathway counts the request under that counter. It does not count it under the base.
- The table is the pricing's own: every root, and the derived rows that the pricing rates (`CounterTable.get_priced`). Thus a pricing with no 272k rates never splits.
- A root with no derived row at that threshold stays where it is. Hour writes and audio have one rate at any prompt size.
- Thus, for a long request, pathway counts the hour writes and the audio in `prompt_tokens`, and the audio output in `completion_tokens`. It counts only the remaining tokens above 272k.
- This keeps the price of a summed usage drain equal to the price of its requests one by one.

Charging is the same on both sides (`pricing.cost`, pathway `domain.CounterTable.Cost`):

- A counter bills at its own rate.
- A derived counter that the pricing holds no row for bills at the rate of its base.

Two checks protect these rules:

- A derived row needs its base row, because a shorter prompt bills at the base row. Model Pricing refuses a derived row without it.
- A part is bracketed exactly like its container, or not at all (`CounterTable.validate`). A bracket is a threshold at which a counter has a derived row. Model Pricing runs the check on the rows that the pricing rates. Grove runs it on the whole table each time it builds the routes of a gateway.

Without the second check, a request could be counted under a derived row of a part, inside a derived row of the container. The parts of that container row would not subtract it.

### Add a counter

- A derived counter is one Usage Counter doc. It needs no release: pathway counts from the pushed table, and Grove reads the columns of its SQL from the Usage Counter rows.
- A new root is one doc, plus a pathway change that fills its bucket from the response (`metering.UsageFields`).

## Caps and limits

Three things limit a key: the cap of the key, the Tier of the team, and `suspended` on the team.

### Key cap

- The gateway holds `budget` on the key's record. `budget` is the key's `cap` in nano-USD.
- The gateway counts the key's spend per UTC month on the same record, in `spent:<YYYY-MM>`.
- A new month is a field that is not yet written, and such a field reads 0. Thus nothing resets, and nothing runs at midnight.
- The gateway refuses a request when `spent >= budget`. It answers 402 with the team's `cap_message`, or with `key credits exhausted` when the team has none.
- Every key is pinned to one geography, and a gateway of a different geography answers 403. Each store of that geography keeps its own counter for the key and gates on it.
- Thus one store gates the key exactly only when the geography has one store. `usage.peek_team` adds the counters of all stores of the geography.
- The default cap is 0. `api.keys.provision_key(cap=)` can set a cap at mint.
- The gateway refuses a key with a cap of 0. `api.keys.update_key(cap=)` or `api.keys.update_caps(caps=)` gives it a cap.

### Key Cap Window

The **Key Cap Window** of a team is Monthly or Total. The default is Monthly. The field is set one time, and only a System Manager can create a team with Total. For a team with Total:

- Grove pushes the keys of the team with `budget_window: total`.
- The gateway counts their spend in one field (`spent:total`) that never starts again. Thus a key that spent its cap stays spent. This is the budget of a trial team.
- The team has no spend limit. Its caps are for life, so the month limits nothing.
- The [spend limit check](#spend-limit-check) skips the team, and `figures` reports `spend_limit` as null.
- Nothing limits the sum of the caps of the team.

The rules for the field are in [Key cap window](../grove/doctype/README.md#key-cap-window) in `grove/doctype/README.md`.

### Team tier

Central names the Tier of a team. The catalog ships six tiers, from `Beginner` to `Elite`. Central sends a tier name through these endpoints:

| Endpoint | Use |
|---|---|
| `api.teams.update_team` | Central sets the tier, `suspended` and `log_payloads` of a team. |
| `api.teams.team_webhook` | Central's Webhook calls it to set the tier and `suspended`. See [Webhook signature](#webhook-signature). |
| `api.teams.rename_tier` | Central calls it when a label changes. Grove renames the Tier if the old name exists and the new name does not. |

A Tier holds these things:

- `spend_limit`, in USD a month. The default is 0.
- **Limits Count Per** (`limit_scope`): Model or Key.
- The rate limit rows: `limits` for Model, `key_limits` for Key.

The catalog inserts each of its tiers when the site does not hold it, with its spend limit, its scope and its rows. It never changes a tier that the site holds. An operator edits a tier in Desk.

With Model, the gateway counts a rate limit per model for the team as a whole, however many keys the team holds. With Key, it counts under each key on its own, for all models together. See [Tier](../grove/doctype/README.md#tier) in `grove/doctype/README.md`.

Other rules:

- A team with no tier runs under the default tier (Grove Settings).
- If Grove Settings has no default tier, such a team has a spend limit of 0. Its rate limits are 20 requests and 100 000 tokens a minute.
- If Central names a tier that Grove does not have, Grove creates it as a copy of the default tier.
- Central also sets `suspended`.

#### Webhook signature

`api.teams.team_webhook` is a guest POST endpoint. The header `X-Grove-Control-Key` names a control user by its `api_key`. Frappe's Webhook header carries the HMAC-SHA256 of the raw body, signed with the `api_secret` of that user. After three bad signatures from one address, Grove answers 429 to that address. The count ends 5 minutes after the first bad signature.

### Spend limit check

The committed amount is the part of the spend limit that the month has already used or reserved (`pricing.committed`). It is the sum of these amounts:

- For each live key: its cap, or what it spent this month, whichever is more.
- For each revoked key: what it spent this month.

Each check keeps the committed amount within the `spend_limit` of the tier. The results are:

- At each raise, the caps and the month's spend of all keys together fit the tier, on any mix of stores.
- If you move a spent cap to a different key, nothing becomes free.
- If you revoke a key and mint a new one, nothing becomes free. A revoke frees the cap of the key, never its spend.

Grove checks only these changes of a live key on a Monthly team:

- A raise of a cap, and a mint with a cap above 0 (`GroveAPIKey.validate_cap`).
- A batch of caps in which one cap is raised (`api.keys.update_caps`). Grove checks the batch one time and saves the lowered caps first.
- A transfer of a key to a Monthly team (`GroveAPIKey.transfer`).

A revoked key stays revoked. The check runs these steps:

1. Grove locks the team row before the key's own row. Thus two raises on one team wait in a queue and do not deadlock.
2. Under that lock, Grove reads what the gateways count for each key of the team (`usage.peek_team`).
3. For each key, Grove takes the month's spend as the records or the gateway's count, whichever is more.
4. Grove computes the committed amount with the proposed cap.
5. If the committed amount is more than the spend limit, Grove refuses the change.

The refusal reads `This month's spend and caps would add up to <total> of a spend limit of <limit>.`

`usage.peek_team` reads each key's own counter, which is the counter that gates its cap. It sends one `GET /grove-admin/spent` per store and takes no lock. If a store cannot be read, or **Pause Projection** is set, Grove refuses the change. It does not use a stale figure.

Rules for a change of tier or limit:

- A tier's spend limit cannot be lowered while a Monthly team on it holds an active key.
- A team that moves to a lower tier keeps its keys and their caps. The lower limit refuses a new cap or a raise until the caps fit.
- The check never refuses a mint at 0 or a lowered cap.

### Suspension

`suspended` is set in two ways:

- Central sets it, for example when an invoice is unpaid.
- **Suspend Keys** on the team in Desk sets it. Then the team is also marked `suspended_at_grove`, and Central's sync cannot lift it. **Resume Keys** clears both fields.

Grove pushes `suspended` as `limited` on the team's record. Every key of the team then answers 402 with `key credits exhausted`, whatever its cap says.

While a team is suspended, the key endpoints of `api.keys` refuse the team (`changes_keys`). `transfer_key` is the exception.

The full rules are in [Suspension](../grove/doctype/README.md#suspension) in `grove/doctype/README.md`.

## Usage pull

The gateway counts the usage of each key in the hash `usage:<prefix>:<YYYY-MM-DD>` on its store. `<prefix>` is the name of the Grove API Key. There is one hash per UTC day on which the gateway served the key. The day comes from the same clock that names the key's `spent:<month>`. The gateway stamps each hash with `team`: the team on the key's record when it counted the requests.

`pathway.usage.pull_all` runs the usage pull. These callers start it:

| Caller | Scope |
|---|---|
| The scheduler (`hourly_long`) | Every store. **Pause Usage Pull** of Grove Settings stops this caller only. |
| **Pull Usage** on a Gateway Server | The store of that gateway, through that gateway. |
| **Pull Now** on a Stuck Usage row | The keys of that team, on the stores of their geographies. |
| `api.usage.pull_usage(team)` | The keys of that team, on the stores of their geographies. |

A usage pull runs these steps:

1. Grove takes the database advisory lock of the `Usage` run type. A scheduled run waits up to 30 seconds for it, and the other callers wait up to 60 seconds.
2. For each store, Grove sends `GET /grove-admin/usage` to the Active writers of the store, in name order, until one answers. The timeout is 120 seconds.
3. The gateway sets every live hash aside under a new drain id.
4. The gateway answers `{"drains": ..., "dead": ..., "spool": ...}`. `drains` has the form `{drain id: {key: {day: hash}}}`. It holds the new usage drain and every earlier one that Grove has not acknowledged.
5. Grove selects the team of each hash: the `team` stamp, or the team of the key when the hash has no stamp.
6. For each team, inside a savepoint, Grove locks the Grove Team row and inserts one Usage Record per drain id, key and day. See [Work per team](#work-per-team).
7. Grove commits.
8. Grove sends `POST /grove-admin/usage/ack` to the gateway that answered. The body names the (drain id, key, days) of every hash that Grove recorded or skipped, and the ids of the dead lines.
9. The gateway keeps each acknowledged hash for the usage retention. Then the hash expires.

The record holds its cost from the insert. There is no later billing step, and Grove moves no balance.

More rules:

- `?keys=` on `GET /grove-admin/usage` narrows both the new usage drain and the earlier ones to the named keys. Grove sends the key names of one team.
- A day or a month in Grove is the gateway's own day or month, however late the usage pull is.
- At the next usage pull, the gateway returns again every hash that Grove did not acknowledge, under the same drain id. A Usage Record is unique on drain id + key + `day`, so usage that comes again is not recorded twice.
- Grove acknowledges a hash of a key that it does not hold, and writes no record for it.
- A push that moves a key to a different team changes only the key's record. The gateway sets the hash of that day aside at the first request that it counts for the key after the move. That hash gets a drain id of its own, and a new hash starts. Thus the usage before the move stays with the old team.
- Grove records a hash with a day of `""` on the day that its usage drain started. The drain id starts with that day (`20060102T150405Z-<8 hex digits>`). If the id has no day, Grove uses today's UTC date.
- The gateway keeps the acknowledged hashes for the **Usage Retention** of Grove Settings. Grove renders the value into the `config.json` of each gateway. The default is `72h`.
- The hash also holds each counter as a flat field (for example `prompt_tokens`, `total_tokens`, `audio_seconds` and `cost`), and the gateway's own view of the key (`key_spent`, `key_balance`). Grove records none of these fields.
- The detail of the Pathway Sync row reads `pulled:N`, then `stuck:N` when the work of N teams failed. `pulled` counts the hashes and the dead lines of the answer. For `spool:N dead:N`, see [Store is down](#store-is-down).

### Work per team

Step 6 does this work for one team, in one savepoint:

1. Grove locks the Grove Team row (`pricing.lock_team`).
2. Grove skips each (drain id, key, day) that a record already holds.
3. Grove inserts the other records in one statement, each with its cost.
4. For a key that expires from its first use, Grove sets `expires_at`.
5. Grove clears `awaiting_first_request` on the team.
6. Grove audits each new record. See [Cost audit](#cost-audit).
7. Grove clears the figures cache of the team.
8. Grove resolves the open Stuck Usage row of the team on that store.

Steps 1 to 7 run one time for each drain id and day of the team. Step 8 runs one time, at the end.

### What a failure leaves

| Failure | Result |
|---|---|
| Grove does not get the lock in time | The run does nothing and writes no Pathway Sync doc. |
| The store has no Active writer | The Pathway Sync doc gets a failed row: `No Active Gateway Store Writer`. |
| No writer answers | One failed row per writer. Hashes that a gateway already set aside come back at the next usage pull. |
| The gateway is on no Gateway Store | Grove records nothing, the row fails, and Grove acknowledges nothing. |
| The work of one team fails | Grove rolls back that team only. See [Stuck Usage](#stuck-usage). |
| Any other error before the commit | Grove rolls back the whole answer of that store. The row fails, and Grove acknowledges nothing. |
| The ack fails | The records stay. The row detail ends with `ack failed`. See the text below. |

After a failed ack, the gateway sends the same hashes at the next usage pull. Grove finds their records, inserts nothing, and acknowledges them.

The work of a team fails, for example, when a `p:` field names a pricing or a counter that Grove does not hold. The hashes of that team stay unacknowledged, and the other teams continue.

### Usage records

A Usage Record is the usage of one key, in one usage drain, on one UTC day. The usage pull inserts it, and no code updates it. Grove audits every record that the usage pull inserts, and every record counts as revenue. A record is one row, however many models it touched.

| Field | Content |
|---|---|
| `api_key` | The key that the record is billed to. |
| `team` | The team that Grove selected for the hash: the gateway's `team` stamp, or the team of the key. |
| `gateway_store` | A Link to the store that Grove drained. |
| `drain_id` | The gateway's id of the usage drain. A dead line has `dead:<request id>`. |
| `day` | The UTC day on which the gateway served the usage, by the gateway's clock. |
| `request_count` | The `request_count` of the hash: every request of the key in that hash. |
| `total_tokens` | The prompt and the completion of all entries, each one time, with no part again (`CounterTable.whole`). It is a cheap read, with no JSON unnest. |
| `cost` | Grove's price: the sum of `grove_cost` of the entries. |
| `gateway_cost` | What the gateway charged: the sum of its `p:<pricing>:cost` fields. |
| `usage` | The detail as one hidden JSON field. The form renders it as a table. |

The unique key is (`drain_id`, `api_key`, `day`). The store is not in the key, because a drain id belongs to one store.

`usage` has one entry per pricing that the gateway charged at (its `p:` fields). An entry holds `model` (the model key of the pricing), `pricing`, `requests`, one value per counter, and `grove_cost`.

- Grove reads `request_count`, `team` and the `p:` fields of a hash. It ignores every other field.
- A hash with no `p:` field gives a record with its `request_count`, a cost of 0 and no entry. Grove audits nothing in such a record.
- A gateway serves no model without a pricing, so a current gateway tags every request.

A Grove correction is a Usage Record too. It is the only kind that no usage drain wrote:

- `cost_discrepancy` names the decision. It is unique, so there is one correction per decision.
- `cost` is the delta.
- Its one `usage` entry carries the pricing and its model key, with no requests and no tokens.
- `day` is the UTC day on which the discrepancy was resolved.
- `drain_id`, `gateway_store`, `request_count`, `total_tokens` and `gateway_cost` are not set.

Every money read (`usage_record.money_rows`, `pricing.month_spent_by`) sums a correction with the other records.

## Cost audit

Each usage pull audits what the gateway charged. It writes one Cost Discrepancy row per Usage Record and pricing where the two sides differ by more than the tolerance.

- The pull compares the gateway's `p:<pricing>:cost` with Grove's price of the same counters at that pricing.
- The tolerance is 1 nano-USD per root counter per request of the entry (`CounterTable.tolerance`). With the 8 root counters of the catalog, the tolerance is 8 nano-USD per request.
- The reason for the tolerance is that the gateway truncates each counter of each request. See [Rounding](#rounding).
- A difference above the tolerance in either direction is a discrepancy.
- A price change never causes a discrepancy. Both sides price each request at the pricing that the gateway tagged it with.
- Grove corrects nothing on its own, except the discrepancy of a [dead line](#dead-lines).
- Cost Discrepancy is for the System Manager role only.

A Cost Discrepancy row holds `usage_record`, `team`, `api_key`, `pricing`, `gateway_store`, `gateway_value`, `grove_value` and `delta`. `delta` is the gateway's value minus Grove's value.

### Decide a discrepancy

A System Manager decides which side is wrong. Both buttons are in the **Resolve** menu of an open row:

| Button | Result |
|---|---|
| **Grove is wrong** | Grove inserts a Usage Record of the delta that names the row. See [Grove is wrong](#grove-is-wrong). |
| **Gateway is wrong** | Grove writes a Pending Gateway Spend Adjustment, and the projection run sends it. See [Gateway is wrong](#gateway-is-wrong). |

With both buttons, the row keeps only the decision: `resolution` and `resolved_on` (site time). A blank `resolution` means that the row is open. A decided row accepts neither button. The money is a record of its own, and the audited Usage Record never changes.

A refund, or a charge that the customer is owed, is a credit in Central. It is separate from both corrections.

### Grove is wrong

1. Grove locks the Grove Team row.
2. Grove inserts a Usage Record that holds only the delta. The record is under the model key of the pricing, on today's UTC day. It names the row in `cost_discrepancy`.
3. Grove stamps the row `Grove corrected` and sets `resolved_on`.
4. From then on, every money read (usage API, Revenue, `month_spent`) sums that record.

Thus Grove's spend meets the gateway's spend. The audited Usage Record does not change. The correction does not clear the figures cache. See [Team figures](#team-figures).

### Gateway is wrong

1. Grove inserts a Pending Gateway Spend Adjustment of minus the delta. Grove refuses if the row names no store.
2. Grove stamps the row `Gateway corrected` and sets `resolved_on`. The button sends nothing to a gateway.
3. The next projection run sends `POST /grove-admin/spend-adjust` to the writers of the store, in turn, until one answers.
4. The gateway adds the amount to its spend counter for that key on that store. It applies an id one time.
5. The answer marks the adjustment Applied, with the counter that the gateway reported.

The body of the request is `{"key": <key hash>, "delta": <nano-USD>, "id": <name of the Cost Discrepancy>}`. The answer is `{"spent": <nano-USD>, "applied": true|false}`.

More rules:

- The gateway moves the counter of the UTC month in which it applies the adjustment, or `spent:total` for a key with a Total window. It does not use the month of the audited record.
- The gateway remembers an id for 7 days. If Grove sends the same id again after that time, the gateway applies it again.
- If a projection run fails, or **Pause Projection** is set, the adjustment stays Pending for the next run.
- If the store no longer holds the key, because the key was revoked since the usage pull, the gateway answers 404. Grove then marks the adjustment Applied with no counter, because nothing is left to move.

### Gateway Spend Adjustment

A Gateway Spend Adjustment is the gateway side of a Cost Discrepancy that was resolved as the gateway's error.

- It holds the Cost Discrepancy, the team, the store and the key. `adjustment` is the USD that the gateway's spend counter for the key is owed (minus the delta).
- There is one per decision. It is unique on the Cost Discrepancy.
- **Gateway is wrong** writes it. The usage pull writes it for a dead line.
- It stays Pending until a gateway answers the `/grove-admin/spend-adjust` of the projection run. Then the projection run moves it to Applied, with `gateway_spent` (the counter that the gateway reported) and `applied_on`.
- The System Manager role can read it. No role holds `write` or `delete` on it, and every field is read only.

## Layout

| File | Owns |
|---|---|
| `pricing.py` | The counter table, the prices, the committed amount, the month's spend and the figures cache. See the list below. |
| `vendor.py` | What a vendor billed Grove, read live from its billing API (`vendor_figures`): Baseten's usage and cost APIs, paged, at most 90 days. |
| `doctype/` | The eight doctypes of [Doctypes](#doctypes). |
| `report/revenue/` | Revenue report: what each usage drain was billed, grouped by model, API key, team or day. |
| `report/vendor_reconciliation/` | Vendor Reconciliation report: per UTC day and model, what Grove charged users beside what the vendor billed Grove. |

`pricing.py` holds:

- `CounterTable`: the Usage Counter rows, with their units, parts and bases, and the `validate` check.
- `cost` and `nano`: the charging rule, and the conversion of USD to whole nano-USD.
- `PriceBook`: the rates of every Model Pricing, Enabled or Disabled, by pricing id.
- `lock_team` and `committed`: the team row lock and the [committed amount](#spend-limit-check).
- `month_spent_by`: the spend of a team or a key this UTC month. Grove sums it from the records and the corrections and never stores it.
- `remembered_figures` and `forget_figures`: the cache of the [team figures](#team-figures).

## Doctypes

| Doctype | Owns |
|---|---|
| `Usage Counter` | One counter that usage is counted and priced under. See [Usage counters](#usage-counters). |
| `Model Pricing` | The sell price of a model: at most one Enabled doc per model, one rate per counter. See [Sell price](#sell-price). |
| `Model Pricing Rate` | The sell rate of one counter (child). |
| `Usage Record` | The usage of one key in one usage drain on one UTC day. See [Usage records](#usage-records). |
| `Stuck Usage` | Usage on one store that the usage pull fails to record again and again. See [Stuck Usage](#stuck-usage). |
| `Stuck Usage Record` | One Usage Record that the usage pull lists when it resolves a Stuck Usage row (child). See [Stuck Usage](#stuck-usage). |
| `Cost Discrepancy` | One Usage Record and pricing where the gateway's cost differs from Grove's price of the same counters. See [Cost audit](#cost-audit). |
| `Gateway Spend Adjustment` | The gateway side of a Cost Discrepancy resolved as the gateway's error. See [Gateway Spend Adjustment](#gateway-spend-adjustment). |

## Operation

### Scheduled jobs

| Job | Schedule | Work |
|---|---|---|
| `pathway.usage.pull_all` | `hourly_long` | The [usage pull](#usage-pull) of every store. |
| `pathway.projection.sync_projection` | Each minute | With the push, it sends every Pending Gateway Spend Adjustment. |
| Log Settings of Frappe | Daily | It purges old Usage Records and resolved Stuck Usage rows. See [Retention](#retention). |

### Revenue report

The `Revenue` report is in Desk, for the System Manager role. It sums what each usage drain was charged. That is Grove's cost in the detail of each record, with the corrections that Grove made among them.

- Group the rows by model, API key, team or day.
- Select a date range. You can also filter by model key, API key or team.
- The report has a total row.
- Export from the report toolbar.

### Vendor Reconciliation report

The `Vendor Reconciliation` report is in Desk, for the System Manager role. It is a prepared report: it runs in the background, and Desk shows the latest run.

The report takes these inputs:

- A vendor. The select lists the vendors that have a billing read. Only Baseten has one so far.
- A UTC day range that ends yesterday at the latest, because today's figures still move on both sides. A range is at most 90 days (`vendor.RANGE_DAYS`).
- **Group By**: per model, or per day and model.

The report shows these figures side by side:

- Grove's requests, input tokens, cached tokens, output tokens and charged cost.
- The vendor's own requests, tokens and billed subtotal.
- The margin, and a total row.

A vendor cell of requests shows red when it differs from Grove's cell. A vendor cell of tokens shows red when it differs by more than 1 percent of the larger value. A model that only the vendor saw gets a row under its upstream id.

The two sides come from these sources:

- `vendor.py` reads the vendor side live from the vendor's billing API. It reads one time per vendor account, across the Model Provider records of the vendor.
- It reads with the enabled keys whose **Used For** names Billing. If there is none, the report refuses and names the vendor.
- The account is the **Account** of a key, or the key itself when it names none. Thus two keys of one account (a rotation) are read one time, and two accounts in one record are both read.
- The Grove side is one grouped query over the detail of the records. It includes the cost of a Grove correction on the day it was resolved.

### Usage API

`api.usage.usage(teams, from_date, to_date | period | month | pulled_after, pulled_until, key_hash)` gives a control client the requests, the tokens and the cost of the teams. The answer has these keys:

| Key | Content |
|---|---|
| One key per team name | `{requests, tokens, cost}` of that team. |
| `model_summary` | `{model, requests, tokens, cost}` per model key, for all the teams together. The highest cost is first. |
| `daily_summary` | The same figures per UTC day and model key, for a chart. A day with no usage has no entry. |
| `as_of` | The time when the newest usage in the range was pulled. |
| `teams`, `from_date`, `to_date` | The request as Grove read it. |

- The cost is what was charged. A Grove correction adds its cost under its model, on the day it was resolved.
- The periods are Last 7 Days, Last 30 Days, This Month and Last Month. The default is This Month.
- `key_hash` narrows the read to one key of those teams.
- `pulled_after`/`pulled_until` are RFC 3339 UTC times, and the until time is exclusive. Both are necessary. They read by the time when Grove inserted a record or a correction (`creation`), not by day.

A client that invoices every record that Grove inserted since its last invoice bills nothing twice. A usage drain that arrives late goes on the next invoice.

The reads sum in SQL over `usage_record.money_rows`. That is a `JSON_TABLE` of the records, with one column per Usage Counter. The table has indexes on (team, day) and (api_key, day). `api.usage.usage` runs two grouped statements, and adds the grouped rows into the team totals and the model summary in Python.

### Team figures

`api.usage.figures(team)` is what Central reads for one team:

| Key | Content |
|---|---|
| `spend` | The money figures of the team. See the next table. |
| `keys` | The keys, live keys first, and the newest first within each group. Each key has its cap, `month_spent` and `limits`. |
| `usage` | `api.usage.usage` of this UTC month, for every key. |
| `awaiting_first_request` | The team's own field. It is ticked until Grove records the first usage of the team, and never again after that. |

`limits` on a key holds the rows that its team runs under. It is always a list.

`spend` holds these fields:

| Field | Content |
|---|---|
| `month_spent` | This UTC month's records of every key that the team held, revoked keys too, plus what Grove corrected. Nothing is stored. |
| `capped` | The sum of the live caps. |
| `committed` | The [committed amount](#spend-limit-check), from the records only. The check of a raise also reads the gateways' counts. |
| `spend_limit` | The spend limit of the team's tier. Null for a team with a Total window. |
| `limits` | The team's rate limits in force: the rows of its tier, with the team's own rows laid over them. |
| `limit_scope` | `Model` or `Key`: how its tier counts the limits. |
| `suspended` | Whether the team is suspended. |
| `log_payloads` | Whether the gateway logs the prompts and outputs of the team. |
| `key_cap_window` | `Monthly` or `Total`. |

Grove reads all figures together and keeps them in the site cache. Thus every console page shows one moment. The cache holds the figures until one of these events:

- Grove records a usage drain of the team.
- A key, the team or its tier is saved.
- 30 minutes pass. This is the maximum.
- The UTC day changes.

A correction, or a switch of the default tier, does not clear the cache. It shows after those minutes.

`api.usage.pull_usage(team)` pulls the usage of the team now, in the web request, and answers `{sync, figures}`:

- The figures are new only when the pull recorded usage of the team, or the cache was already clear.
- The limit is 5 pulls an hour per team (`PULLS_PER_HOUR`), then the answer is 429. The hour starts at the first pull.

`api.usage.usage(...)` reads any other window.

## Failure behavior

### Store is down

- New requests fail closed with 503.
- A request that is running when the store goes down still finishes. Its usage goes to a local spool file on the gateway (`usage_spool`).
- The spool has a size limit (`usage_spool_max_bytes`, default 1 GiB). Past the limit, the gateway logs the usage and drops it.
- The gateway tries a replay every 5 seconds. When the store answers again, the replay puts the spool into the store. A request-id marker, kept for 7 days, makes sure that each line is counted one time.
- Replayed usage counts on the UTC day and month of the replay, not of the request.
- The Pathway Sync row of the usage pull shows `spool:N dead:N` when one of the two numbers is not 0. `spool` counts the lines that wait. `dead` counts the lines that the gateway set aside as dead since it started.

### Dead lines

A dead line is a spool line that the store refused 5 times while it answered, or a spool line that the gateway cannot parse. The gateway sends its dead lines with every usage pull, in `dead` of the answer. Grove handles a dead line in these steps:

1. Grove records it like any usage, under the drain id `dead:<request id>` and the team of the key. The day is the UTC day on which the gateway spooled the line.
2. The gateway's spend counter never moved for it. Thus Grove decides a Cost Discrepancy of its whole price as the gateway's error, per pricing (`Reconciler.audit`).
3. Grove acknowledges the line, and the gateway drops it.
4. The next projection run lifts the counter of the key to meet the records.

Two cases differ:

- A dead line of a revoked key, or of a past month, is recorded and owed nothing. That counter gates nobody now.
- If Grove cannot read the line, or the line names a key that Grove does not hold, Grove keeps it as a Stuck Usage row. Grove still acknowledges the line.

### Stuck Usage

A Stuck Usage row is usage on one store that the usage pull fails to record again and again. There are two kinds:

| Kind | Where the usage is | How the row closes |
|---|---|---|
| Usage of a team | The gateway holds the usage and sends it again at every usage pull. | The usage pull that records the usage resolves the row. **Pull Now** pulls only that team. |
| A dead line (`dead_line` set) | The gateway dropped it. The row is the only copy. | **Mark Resolved** closes the row. |

Only a System Manager sees the two buttons, and only on an open row.

A row for a team follows these rules:

- The row says which keys (`api_keys`), since when (`first_failed`, `last_failed`), how many attempts, the last error and the last payload.
- There is one open row per (team, store). Each failed usage pull updates it.
- The usage pull that resolves the row lists on it the Usage Records of the drain ids and keys that it recorded.
- Each entry of the list is a Stuck Usage Record child row: the record, its key and its day.
- The row owns the list. Thus a purged row takes its list with it.

On a row for a dead line, the team is blank. `dead_line` holds the request id of the line, and `last_payload` holds the line.

An open row is never purged. Log Settings clears resolved rows, and their lists, after 90 days.

### Flushed store

If a store is flushed, the counter of each key for the month starts at 0. Thus the key gets exactly its cap again. Nothing raises the counter back. Nothing detects a flushed store, or a usage drain that is lost inside the gateway. The comparison per usage drain in [Cost audit](#cost-audit) cannot see either one.

## Constraints

### Deletion

No role holds `delete` on these doctypes: Grove Team, Grove API Key, Usage Record, Stuck Usage, Cost Discrepancy, Gateway Spend Adjustment, Model Pricing, Model and Model Provider. `tests/test_delete_permissions.py` protects the list. A key is revoked, and a pricing is superseded. DocPerm does not bind Administrator or `ignore_permissions`.

### Retention

There are two exceptions to the deletion rule. Both run through Log Settings, never by hand:

- A resolved Stuck Usage row is history. Log Settings clears it 90 days after `resolved_on`.
- A Usage Record is purged when it was served more than 90 days ago and was also inserted more than 90 days ago. The two ages come from its UTC `day` and its `creation`.

`hooks.py` gives Log Settings the 90 days for both doctypes (`default_log_clearing_doctypes`). An operator can change the days in Log Settings. `usage_record.RETENTION_DAYS` and `stuck_usage.RETENTION_DAYS` are the defaults of the two purge functions, also 90. Grove deletes the Usage Records in chunks of 10 000 rows (`usage_record.PURGE_CHUNK`).

A Usage Record that a Cost Discrepancy names (`usage_record`) is not purged. It stays as the evidence of that correction. The correction itself is a record like any other, and it goes with its day.

No money read needs a record that old. `month_spent` covers this month, and an invoice covers the records that Grove inserted in a time window. Thus only history is removed. The usage API and the Revenue report stop at the retention.
