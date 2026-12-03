# grove/billing: usage, prices and caps

## Purpose

Grove counts usage under Usage Counters, prices it with the Model Pricing that the gateway charged, and writes it as Usage Records. The usage pull writes the records (`../pathway/usage.py`, with `reconcile.py` next to it). Counting never reads pricing. Grove stores no spend and holds no money: it reads every money figure from the records, and Central owns credit, invoices and payment.

The pushes and the usage pull are described in [`../README.md`](../README.md).

Main sections:

- [Money model](#money-model): which side decides money, and which side gates.
- [Sell price](#sell-price): Model Pricing and the publishing rule.
- [Usage counters](#usage-counters): the counter rows, the charging rule and the 272k rows.
- [Caps and limits](#caps-and-limits): the key cap, the team's Tier and suspension.
- [Usage pull](#usage-pull): how usage becomes Usage Records.
- [Cost audit](#cost-audit): Cost Discrepancy and Gateway Spend Adjustment.
- [Layout](#layout) and [Doctypes](#doctypes): the files and the records.
- [Operation](#operation): the reports and the API that a control client reads.
- [Failure behavior](#failure-behavior): a store that is down, dead lines, Stuck Usage and a flushed store.
- [Constraints](#constraints): deletion and retention.

## Money model

Grove decides money. The gateway holds its own copy and gates on it. The copy has three parts:

- The rates per pricing, on the gateway's routes.
- The budget of each key, on the key's record.
- The gateway's own spend counter per key.

Grove keeps its own spend per key, and every usage pull compares the two charges. The gateway's `spent:<month>` per key and store, and Grove's records per key, are each priced at the same pricing id. Neither side writes the figure of the other side.

There is one rate table: the sell price on Model Pricing. Grove joins it to usage at evaluation and never copies it onto usage.

Central bills AI in arrears. Grove meters, prices and gates. Grove holds no money that must not run out. Credit, invoices and payment belong to Central:

- Central bills the records that Grove inserted since its last invoice. It reads them from `api.usage.usage(pulled_after=, pulled_until=)`.
- Central uses its Credit Wallet first.

## Sell price

Model Pricing holds the sell price of one Model. Each rate is one Model Pricing Rate row.

- A Model has one **Enabled** Model Pricing, with one rate per counter.
- `enabled_on` is the day on which the pricing was enabled.
- A **Disabled** draft is editable.
- After a pricing is enabled, nobody edits it, disables it by hand, or enables it again. Its form is read only.
- **Duplicate** starts a new Disabled draft with its own window.
- To correct a wrong price, enable a new pricing and give a credit in Central.
- Model Pricing carries the Geography of its Model as a fetched field. One model key has a Model doc per geography, so this field tells the pricings of one key apart in the list.

### How a price reaches a request

1. An operator enables a Model Pricing. The same save disables the predecessor.
2. The next push carries the pricing to every gateway.
3. Each gateway switches to the pricing when it receives the push.
4. The gateway tags the counters of every request with the pricing id that it charged.
5. The usage pull bills each request at the rates of the tagged pricing.

Thus Grove bills the same rates as the gateway, whether a request came before or after the switch.

### Rates that a pricing must hold

- Grove records usage whatever the price is.
- A counter with no rate row bills 0, and Grove logs nothing.
- A derived counter with no rate row is the exception. It bills at the row of its base counter.
- A derived row needs the row of its base counter. A derived row of a part needs the matching derived row of its container. The reasons are in [Above 272k](#above-272k).
- A part with no row bills 0, like any counter. A pricing with no `cached_tokens` row gives cached tokens away. A model with audio output needs a `completion_audio_tokens` row.
- Thus every counter that a model emits needs a row. vLLM emits `prompt_tokens`, `completion_tokens`, and `cached_tokens` when it runs with `--enable-prompt-tokens-details`.
- A transcription that reports a duration moves no priced counter except `request_count`. Audio is priced by the token.
- Translations and realtime sessions carry no usage. They move `request_count` only.

The counters, parts and derived rows are defined in [Usage counters](#usage-counters).

### Publishing rule

Gateways do not serve a model that has no pricing.

- Gateways route a model only while it is **Published** (`routes.published_routes`).
- An operator ticks **Published** by hand. The save refuses a model that has no Enabled pricing, or that nothing serves.
- Enabling a pricing never publishes a model. A replica that goes Active never publishes a model.
- Grove unpublishes a model that nothing serves any more. An operator must tick it again by hand.
- A model cannot be published without a pricing, so a model that is free on purpose has a pricing with rates of 0. Examples are a self-hosted ASR model and an internal model.
- Thus a missing pricing always means a model that is not yet on sale.

The Model form shows two banners:

- One banner shows while the model has no Enabled pricing.
- A second banner shows while the model is Published and no grant names it (`Model.is_granted`). A grant is an Allow row of a team, or a Model Group that lists the model.

In the second case the gateways route the model, but they tell every key that access is not allowed. `/v1/models` omits the model.

## Usage counters

The counters are the rows of the Usage Counter doctype.

- The rows ship in the catalog (`catalog/catalog.json`). Grove inserts a row when it is missing.
- The name of a row is the key of the counter.
- Grove pushes the rows to the gateways inside each pricing, so both sides count under the same rows. Every pricing carries the root rows. A pricing carries a derived row only when it rates that row.
- Nobody edits a row after insert. Nobody deletes a row while a Usage Record names it.
- The Grove Control role can read the rows.

There are two kinds of counter:

- A root counter is a bucket that the gateway fills from the response. It has a unit (Mtok or request). It can be a part of a container root (`part_of`).
- A derived counter is a root plus a condition. The gateway counts under it, and not under its base, when the whole prompt of the request exceeds `min_prompt_tokens`. It bills at the rate of its base when a pricing holds no rate for it.

### Counter rows

The catalog ships these rows today:

| Counter | Rate unit | Source in the response |
|---|---|---|
| `prompt_tokens` | USD / Mtok | The whole prompt. Its rate charges what the four counters below left of it. Guard: if cached tokens plus writes exceed the prompt, the whole prompt counts as plain. |
| `cached_tokens` | USD / Mtok | Anthropic `cache_read_input_tokens`. OpenAI and vLLM `prompt_tokens_details.cached_tokens`. |
| `cache_write_tokens` | USD / Mtok | Anthropic 5-minute writes: `cache_creation_input_tokens` minus the 1h writes. OpenAI `prompt_tokens_details.cache_write_tokens`. |
| `cache_write_1h_tokens` | USD / Mtok | Anthropic `cache_creation.ephemeral_1h_input_tokens`. |
| `audio_tokens` | USD / Mtok | Audio in the prompt: `prompt_tokens_details.audio_tokens`, or `input_token_details.audio_tokens` of a transcription. Capped at what the cache left. |
| `completion_tokens` | USD / Mtok | The whole completion: `completion_tokens` / `output_tokens`. Its rate charges what audio output left of it. |
| `completion_audio_tokens` | USD / Mtok | Audio in the completion: `completion_tokens_details.audio_tokens`. Capped at the completion. |
| `request_count` | USD / request | Every request that the upstream took (2xx or a realtime 101), finished or cut short. A refusal, a 5xx or no answer is not a request. |
| `*_above_272k` | USD / Mtok | Derived from `prompt_tokens`, `cached_tokens`, `cache_write_tokens` and `completion_tokens` at 272 000. Each holds the tokens of its base for a request whose prompt exceeds 272 000. |

### Charging rule

Counting records what the vendor reports. Charging subtracts (`pricing.cost`, pathway `domain.Cost`). Thus the prompt rate charges the uncached part of the prompt. To price a request, both sides do these steps for each counter:

1. Take the amount of the counter.
2. Subtract the amounts of its parts.
3. Charge what is left at the rate of the counter.

Each part is a counter too, so it is charged at its own rate. Thus each token bills one time.

`part_of` on a root row names its container:

| Container | Parts |
|---|---|
| `prompt_tokens` | `cached_tokens`, `cache_write_tokens`, `cache_write_1h_tokens`, `audio_tokens` |
| `completion_tokens` | `completion_audio_tokens` |

The parts of a derived counter are the parts of its base at the same threshold.

### Above 272k

Some vendors, for example OpenAI, charge a higher rate for the whole request when the prompt passes 272 000 tokens. The `_above_272k` rows price such a vendor. Counting and charging each have their own rules.

Counting occurs in pathway, from the pushed table:

- The prompt size is the plain, cached, written and audio tokens together.
- If the prompt size is strictly past the threshold of a derived counter, pathway counts the request under that counter. It does not count it under the base.
- The table is the pricing's own: every root, and the derived rows that the pricing rates (`CounterTable.get_priced`). Thus a pricing with no 272k rates never splits.
- A root with no derived row at that threshold stays where it is. Hour writes and audio have one rate at any prompt size.
- Thus, for a long request, pathway counts the hour writes and the audio in `prompt_tokens`, and the audio output in `completion_tokens`. It counts only the remaining tokens above 272k.
- This keeps the price of a summed usage drain equal to the price of its requests one by one.

Charging is the same on both sides (`pricing.cost`, pathway `domain.CounterTable.Cost`):

- A counter bills at its own rate.
- A derived counter that the pricing holds no row for bills at the rate of its base.
- Reason: an older counter table split the counts for every pricing. With this rule, a usage drain counted under that table is priced as the gateway charged it.

Two checks protect these rules:

- A derived row needs its base row, because a shorter prompt bills at the base row. Model Pricing refuses a derived row without it.
- A part is bracketed exactly like its container, or not at all (`CounterTable.validate`, run before every push). A bracket is a threshold at which a counter has a derived row.

Without the second check, a request could be counted under a derived row of a part, inside a derived row of the container. The parts of that container row would not subtract it.

### Add a counter

A new bracket or a new vendor fee needs rows, not a release:

- A derived counter is one doc.
- A new root is one doc, plus the one parser line in pathway that fills its bucket from the response.

## Caps and limits

Three things gate a request: the cap of the key, the Tier of the team, and `suspended` on the team.

### Key cap

- The gateway holds `budget` on the key's record. `budget` is the key's `cap` in nano-USD.
- The gateway counts the key's spend per UTC month on the same record, in `spent:<YYYY-MM>`.
- A new month is a field that is not yet written, and such a field reads 0. Thus nothing resets, and nothing runs at midnight.
- The gateway refuses a request when `spent >= budget`. It answers 402, with the team's `cap_message` when the team has one.
- Every key is pinned to one geography. Thus all its spend is on one store, and that store gates the key exactly.
- A key is minted with a cap of 0. The gateway refuses it until `api.keys.update_key(cap=)` gives it a cap.

### Key Cap Window

The **Key Cap Window** of a team is Monthly or Total. For a team with Total:

- Grove pushes the keys of the team with `budget_window: total`.
- The gateway counts their spend in one field (`spent:total`) that never starts again. Thus a key that spent its cap stays spent. This is the budget of a trial team.
- The team has no spend limit. Its caps are for life, so the month limits nothing.
- The [spend limit check](#spend-limit-check) skips the team, and `figures` reports `spend_limit` as null.
- The revokes limit the spend of the team instead.

The rules for the field are in [Key cap window](../grove/doctype/README.md#key-cap-window) in `grove/doctype/README.md`.

### Team tier

Central names the Tier of a team from the team's trust tier. The tier names go from `Beginner` to `Elite`. Central sends a tier name through these endpoints:

| Endpoint | Use |
|---|---|
| `api.teams.update_team` | Central sets the tier of a team. |
| `api.teams.team_webhook` | Central's Webhook calls it. The call is signed with the control credential. After three bad signatures, Grove locks the address out for five minutes. |
| `api.teams.rename_tier` | Central calls it when a label changes. |

A Tier holds two things:

- `spend_limit`, in USD a month. The operator edits it in Desk.
- The rate limits that the team runs under per model. The catalog seeds the ladder of tiers and owns its rate limit rows.

The gateway counts the rate limits for the team as a whole, however many keys the team holds, or under each key on its own. The **Limits Count Per** field of the Tier selects which. See [Tier](../grove/doctype/README.md#tier) in `grove/doctype/README.md`.

Other rules:

- A team with no tier runs under the default tier (Grove Settings).
- If Central names a tier that Grove does not have, Grove creates it as a copy of the default tier.
- Central also sets `suspended`.

### Spend limit check

The committed amount is the part of the spend limit that the month has already used or reserved (`pricing.committed`). It is the sum of these amounts:

- For each live key: its cap, or what it spent this month, whichever is more.
- For each revoked key: what it spent this month.

The committed amount stays within the `spend_limit` of the tier. The results are:

- The keys together never spend more than the tier allows, on any mix of stores.
- If you move a spent cap to a different key, nothing becomes free.
- If you revoke a key and mint a new one, nothing becomes free. A revoke frees the cap of the key, never its spend.

Grove checks only a raise or a mint (`validate_cap`). A revoked key stays revoked. The check runs these steps:

1. Grove locks the team row before the key's own row. Thus two raises on one team wait in a queue and do not deadlock.
2. Under that lock, Grove reads what the gateways count for each key of the team (`usage.peek_team`).
3. For each key, Grove takes the month's spend as the records or the gateway's count, whichever is more.
4. Grove computes the committed amount with the proposed cap.
5. If the committed amount is more than the spend limit, Grove refuses the change.

`usage.peek_team` reads each key's own counter, which is the counter that gates its cap. It reads in one call per store and takes no lock. If a store cannot be read, or pushes are paused, Grove refuses the change. It does not use a stale figure.

Rules for a change of tier or limit:

- A tier's spend limit cannot be lowered while a Monthly team on it holds an active key.
- A team that moves to a lower tier keeps its keys. The lower limit refuses a new cap or a raise until the caps fit.
- A key can always be minted at 0.

### Suspension

`suspended` is set in two ways:

- Central sets it when an invoice goes unpaid.
- **Suspend Keys** on the team in Desk sets it. Then the team is also marked `suspended_at_grove`, and Central's sync cannot lift it.

Grove pushes `suspended` as `limited` on the team's record. Every key of the team then answers 402, whatever its cap says.

The full rules are in [Suspension](../grove/doctype/README.md#suspension) in `grove/doctype/README.md`.

## Usage pull

The gateway counts the usage of each key in `usage:<prefix>:<YYYY-MM-DD>`. There is one bucket per UTC day on which the gateway served the key. The day comes from the same clock that names the key's `spent:<month>`.

A usage pull runs these steps:

1. Grove sends `GET /usage` to the gateway.
2. The gateway sets every live bucket aside under a new drain id.
3. The gateway returns that usage drain, and every earlier usage drain that Grove has not acknowledged. The answer has the form `{drain id: {key: {day: hash}}}`.
4. Grove inserts one Usage Record per key per day, on the day of the hash.
5. Grove bills the record to the key and commits.
6. Grove sends `POST /usage/ack` with the (drain id, key, days) of every team whose usage it recorded.

More rules:

- `?keys=` on `GET /usage` narrows both the new usage drain and the earlier ones to the keys of one team.
- A day or a month in Grove is the gateway's own day or month, however late the usage pull is.
- At the next usage pull, the gateway returns again every usage drain that Grove did not acknowledge. A Usage Record is unique on drain id + key + `day`, so usage that comes again is not recorded twice.
- Grove records a hash with a day of `""` on the day that its usage drain started. The drain id carries that day. If the id has no day, Grove uses today's date.
- The gateway keeps the acknowledged counters for the **Usage Retention** of Grove Settings. Grove renders the value into the `config.json` of each gateway. The default is `72h`.
- The hash also carries the gateway's own view of the key (`key_spent`, `key_balance`). Grove does not record it.

### Usage records

A Usage Record is the usage of one key, in one usage drain of one store, on one UTC day. The usage pull inserts it, and nothing updates it. Every record is audited and counts as revenue. A record is one row, however many models it touched.

| Field | Content |
|---|---|
| The key and its team | The key that the record is billed to, and the team of that key. |
| The store | A Link. A key that is used in several geographies gets one record per store per usage drain. |
| The drain id | The id of the usage drain. |
| `day` | The UTC day on which the gateway served the usage, by the gateway's clock. |
| Requests | The number of requests. |
| `total_tokens` | The prompt and the completion, each one time, with no part again (`CounterTable.whole`). It is a cheap read, with no JSON unnest. |
| `cost` | Grove's price: what Grove billed. |
| `gateway_cost` | What the gateway charged. |
| `usage` | The per-model detail, as one hidden JSON field: pricing, requests, counters and Grove's cost. The form renders it as a table. |

`usage` has one entry per pricing that the gateway charged at (its `p:` tags). A gateway serves no model without a pricing. Grove does not read the gateway's `m:` metrics.

A Grove correction is a Usage Record too. It is the only kind that no usage drain wrote:

- `cost_discrepancy` names the decision. It is unique, so there is one correction per decision.
- `cost` is the delta.
- Its one `usage` entry carries the pricing and its model key, with no requests and no tokens.
- `day` is the UTC day on which the discrepancy was resolved.
- The drain id and the store are blank.

Every money read (`usage_record.money_rows`, `pricing.month_spent_by`) sums a correction with the other records.

## Cost audit

Each usage pull audits what the gateway charged. It writes one Cost Discrepancy row per Usage Record and pricing where the two sides differ.

- The pull compares the gateway's `p:<pricing>:cost` with Grove's price of the same counters at that pricing.
- The tolerance is one nano-USD per counter per request, because the gateway truncates per counter.
- A price change never causes a discrepancy. Both sides price each request at the pricing that the gateway tagged it with.
- Grove corrects nothing on its own, except the discrepancy of a [dead line](#dead-lines).
- A usage drain from a gateway that predates tagging has no drain id. Grove prices it by the day and audits nothing in it.
- Cost Discrepancy is for the System Manager role only.

### Decide a discrepancy

A System Manager decides which side is wrong:

| Button | Result |
|---|---|
| **Grove is wrong** | Grove inserts a Usage Record of the delta that names the row. See [Grove is wrong](#grove-is-wrong). |
| **Gateway is wrong** | Grove writes a Pending Gateway Spend Adjustment, and the projection run sends it. See [Gateway is wrong](#gateway-is-wrong). |

With both buttons, the row keeps only the decision: `resolution` and `resolved_on` (site time). A blank `resolution` means that the row is open. A decided row accepts neither button. The money is a record of its own, and the audited Usage Record never changes.

A refund, or a charge that the customer is owed, is a credit in Central. It is separate from both corrections.

### Grove is wrong

1. Grove stamps the row `Grove corrected` and sets `resolved_on`.
2. Grove inserts a Usage Record that holds only the delta. The record is under the model of the pricing, on today's UTC day. It names the row in `cost_discrepancy`.
3. From then on, every money read (usage API, Revenue, `month_spent`) sums that record.

Thus Grove's spend meets the gateway's spend. The audited Usage Record does not change.

### Gateway is wrong

1. Grove stamps the row `Gateway corrected` and sets `resolved_on`.
2. Grove writes a Pending Gateway Spend Adjustment. The button sends nothing.
3. The next projection run sends `POST /spend-adjust` through the writers of the store, one after the other.
4. The gateway moves its `spent` for that key on that store by minus the delta. It applies the change one time, under the name of the discrepancy.
5. The answer marks the adjustment Applied, with the counter that the gateway reported.

Two cases differ:

- If a projection run fails, the adjustment stays Pending for the next run.
- If the store no longer holds the key, because the key was revoked since the usage pull, the gateway answers 404. Grove then marks the adjustment Applied with no counter, because nothing is left to move.

### Gateway Spend Adjustment

A Gateway Spend Adjustment is the gateway side of a Cost Discrepancy that was resolved as the gateway's error.

- It holds the store, the key, and the USD that the gateway's spend counter for the key is owed (minus the delta).
- There is one per decision. It is unique on the Cost Discrepancy.
- **Gateway is wrong** writes it. The usage pull writes it for a dead line.
- It stays Pending until a gateway answers the `/spend-adjust` of the projection run. Then the projection run moves it to Applied, with the counter that the gateway reported and the time.
- A System Manager can read it. Nobody edits it by hand, and no role can edit or delete it.

## Layout

| File | Owns |
|---|---|
| `pricing.py` | The counter table (`CounterTable`), the prices per counter (`PriceBook`), and `month_spent_by`. See the list below. |
| `report/revenue/` | Revenue report: what each usage drain was billed, grouped by model, API key, team or day. |
| `report/vendor_reconciliation/` | Vendor Reconciliation report: per UTC day and model, what Grove charged users beside what the vendor billed Grove. |
| `vendor.py` | What a vendor billed Grove, read live from its billing API (`vendor_figures`): Baseten's usage and cost APIs, paged, at most 90 days. |

`pricing.py` holds:

- `CounterTable`: the Usage Counter rows, with their units, parts and bases. Grove validates the table before a push.
- `PriceBook`: the prices per counter, by the pricing id that the gateway charged.
- `month_spent_by`: the spend of a team or a key this month. Grove reads it from the records and the corrections and never stores it.

## Doctypes

| Doctype | Owns |
|---|---|
| `Usage Counter` | One counter that usage is counted and priced under. See [Usage counters](#usage-counters). |
| `Model Pricing` | The sell price of a model: one Enabled doc per model, one rate per counter. See [Sell price](#sell-price). |
| `Model Pricing Rate` | The sell rate of one counter (child). |
| `Usage Record` | The usage of one key in one usage drain of one store on one UTC day. See [Usage records](#usage-records). |
| `Stuck Usage` | Usage on one store that the usage pull fails to record again and again. See [Stuck Usage](#stuck-usage). |
| `Stuck Usage Record` | One Usage Record that the usage pull wrote when it resolved a Stuck Usage row (child). See [Stuck Usage](#stuck-usage). |
| `Cost Discrepancy` | One Usage Record and pricing where the gateway's cost differs from Grove's price of the same counters. See [Cost audit](#cost-audit). |
| `Gateway Spend Adjustment` | The gateway side of a Cost Discrepancy resolved as the gateway's error. See [Gateway Spend Adjustment](#gateway-spend-adjustment). |

## Operation

### Revenue report

The `Revenue` report is in Desk. It sums what each usage drain was charged. That is Grove's cost in the per-model detail of each record, with the corrections that Grove made among them.

- Group the rows by model, API key, team or day.
- Select a date range.
- The report has a total row.
- Export from the report toolbar.

### Vendor Reconciliation report

The `Vendor Reconciliation` report is in Desk. It is a prepared report: it runs in the background, and Desk shows the latest run.

The report takes these inputs:

- A vendor. The select lists the vendors that have a billing read. Only Baseten has one so far.
- A UTC day range that ends yesterday at the latest, because today's figures still move on both sides. A range is at most 90 days, which is the retention in Grove.
- **Group By**: per model, or per day and model.

The report shows these figures side by side:

- Grove's requests, input tokens, cached tokens, output tokens and charged cost.
- The vendor's own requests, tokens and billed subtotal.
- The margin, and a total row.

A vendor cell that disagrees with Grove's cell shows red. A model that only the vendor saw gets a row under its upstream id.

The two sides come from these sources:

- `vendor.py` reads the vendor side live from the vendor's billing API. It reads one time per vendor account, across the Model Provider records of the vendor.
- It reads with the enabled keys whose **Used For** names Billing. If there is none, the report refuses and names the vendor.
- The account is the **Account** of a key, or the key itself when it names none. Thus two keys of one account (a rotation) are read one time, and two accounts in one record are both read.
- The Grove side is one grouped query over the per-model detail of the records. It includes the cost of a Grove correction on the day it was resolved.

### Usage API

`api.usage.usage(teams, from_date, to_date | period | month | pulled_after, pulled_until, key_hash)` gives a control client the requests and the cost per team and model.

- The cost is what was charged. A Grove correction adds its cost under its model, on the day it was resolved.
- The periods are Last 7 Days, Last 30 Days, This Month and Last Month.
- `daily_summary` gives the per-model summary again per UTC day, for a chart. A day with no usage has no entry.
- `as_of` is the time when the newest usage in the range was pulled.
- `pulled_after`/`pulled_until` are RFC 3339 UTC times, and the until time is exclusive. They read by the time when Grove inserted a record or a correction (`creation`), not by day.

Central's invoice is every record that Grove inserted since its last invoice. Thus a usage drain that arrives late goes on the next invoice, and nothing is billed twice.

Each read is one grouped SQL statement over `usage_record.money_rows`. That is a `JSON_TABLE` of the records, with one column per Usage Counter. It uses the (team, day) and (api_key, day) indexes. Nothing is summed in Python.

### Team figures

`api.usage.figures(team)` is what Central reads for one team:

| Key | Content |
|---|---|
| `spend` | The money figures of the team. See the next table. |
| `keys` | The keys, live keys first, and the newest first within each group. Each key has its cap, `month_spent` and `limits`. |
| `usage` | The usage of this month, for every key. |
| `awaiting_first_request` | The team's own field. It is ticked until Grove records the first usage of the team, and never again after that. |

`limits` on a key holds the rows that its team runs under. It is always a list.

`spend` holds these fields:

| Field | Content |
|---|---|
| `month_spent` | This UTC month's records of every key that the team held, revoked keys too, plus what Grove corrected. Nothing is stored. |
| `capped` | The sum of the live caps. |
| `committed` | The [committed amount](#spend-limit-check). A raise is checked against this figure. |
| `spend_limit` | The spend limit of the team's tier. |
| `limits` | The team's rate limits in force: the rows of its tier, with the team's own rows laid over them. |
| `limit_scope` | `Model` or `Key`: how its tier counts the limits. |
| `suspended` | Whether the team is suspended. |

Grove reads all figures together and keeps them in the site cache. Thus every console page shows one moment. The cache holds the figures until one of these events:

- Grove records a usage drain.
- A key, the team or its tier is saved.
- 30 minutes pass. This is the maximum.

A correction, or a switch of the default tier, does not clear the cache. It shows after those minutes.

Two more endpoints read usage:

- `api.usage.pull_usage(team)` pulls the usage of the team now and answers its figures afresh. The limit is 5 pulls an hour per team (`PULLS_PER_HOUR`), then the answer is 429.
- `api.usage.usage(...)` reads any other window.

## Failure behavior

### Store is down

- New requests fail closed with 503.
- A request that is running when the store goes down still finishes. Its usage goes to a local spool file on the gateway (`usage_spool`), so it is not lost.
- When the store answers again, the gateway replays the spool into the store. A request-id marker makes sure that each line is replayed one time.
- While a gateway still holds spool lines or dead lines, the Pathway Sync row of the usage pull shows `spool:N dead:N`.

### Dead lines

A dead line is a spool line that still fails while the store is healthy. The gateway sends it with the next usage pull, in `dead` of the `/usage` answer. Grove handles it in these steps:

1. Grove records it like any usage, under the drain id `dead:<request id>`.
2. The gateway charged none of it. Thus Grove decides a Cost Discrepancy of its whole price as the gateway's error (`Reconciler.audit`).
3. The next projection run lifts the counter of the key to meet the records.
4. Grove acknowledges the line, and the gateway drops it.

Two cases differ:

- A dead line of a revoked key, or of a past month, is billed and owed nothing. That counter gates nobody now.
- If Grove cannot read the line, or the line names a key that Grove does not hold, Grove keeps it as a Stuck Usage row. Grove still acknowledges the line.

### Stuck Usage

A Stuck Usage row is usage on one store that the usage pull fails to record again and again. There are two kinds:

| Kind | Where the usage is | How the row closes |
|---|---|---|
| Usage of a team | The gateway holds the usage and sends it again at every usage pull. | The usage pull that records the usage resolves the row. **Pull Now** pulls only that team. |
| A dead line (`dead_line` set) | The gateway dropped it. The row is the only copy. | **Mark Resolved** closes the row. |

A row for a team follows these rules:

- The row says which keys, since when, how many attempts, the last error and the last payload.
- There is one open row per (team, store).
- The usage pull that resolves the row lists on it the Usage Records that it wrote.
- Each entry of the list is a Stuck Usage Record child row: the record, its key and its day.
- The row owns the list. Thus a purged row takes its list with it, and a record never points at a row that is gone.

On a row for a dead line, the team is blank when the line cannot be read.

An open row is never deleted. Log Settings clears resolved rows, and their lists, after 90 days.

### Flushed store

If a store is flushed, the counter of each key for the month starts at 0. Thus the key gets exactly its cap again. Nothing raises the counter back. Nothing detects a flushed store, or a usage drain that is lost inside the gateway. The comparison per usage drain in [Cost audit](#cost-audit) cannot see either one.

## Constraints

### Deletion

No role holds `delete` on these doctypes: Grove Team, Grove API Key, Usage Record, Stuck Usage, Cost Discrepancy, Model Pricing, Model and Model Provider. `tests/test_delete_permissions.py` protects the list. A key is revoked, and a pricing is superseded. DocPerm does not bind Administrator or `ignore_permissions`.

### Retention

There are two exceptions to the deletion rule. Both run through Log Settings, never by hand:

- A resolved Stuck Usage row is history. Log Settings clears it after 90 days.
- A Usage Record that was served more than 90 days ago is purged in chunks. The age comes from its UTC `day`, and the limit is `usage_record.RETENTION_DAYS`.

A Usage Record that a Cost Discrepancy names (`usage_record`) is not purged. It stays as the evidence of that correction. The correction itself is a record like any other, and it goes with its day.

No money read needs a record that old. `month_spent` covers this month, and an invoice covers the records that Grove inserted in a time window. Thus only history is removed. The usage API and the Revenue report stop at the retention.
