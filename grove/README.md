# `grove/`: the control plane

## Purpose

Grove is a Frappe app that owns infrastructure state and tenancy. A Go binary, `pathway`, serves inference traffic and has its own repository. Grove is never on a request path. Grove provisions boxes and pushes state to them.

Main sections:

- [Source of truth](#source-of-truth)
- [Two planes](#two-planes)
- [State push](#state-push)
- [Redis keys](#redis-keys)
- [Access and models](#access-and-models)
- [Vendor routes](#vendor-routes)
- [Prices and caps](#prices-and-caps)
- [The catalog (`catalog/`)](#the-catalog-catalog)
- [Layout](#layout)
- [Operation](#operation)
- [Failure behavior](#failure-behavior)
- [Constraints](#constraints)

## Related documents

Read this file with [`../CLAUDE.md`](../CLAUDE.md), which holds the rules. Each directory has its own README:

- [`grove/doctype/`](grove/doctype/README.md)
- [`billing/`](billing/README.md)
- [`infrastructure/`](infrastructure/README.md)
- [`cloud_provider/`](infrastructure/cloud_provider/README.md)
- [`playbooks/`](playbooks/README.md)
- [`tests/`](tests/README.md)
- [`serving/`](serving/README.md)
- [`placement/`](placement/README.md)

## Source of truth

Grove is the source of truth. A box holds a copy of the state that Grove pushes, and the box never edits that copy. A gateway creates only counters: the usage buckets, the spend counter of each key, the rate limit counters and the provider key counters. For this reason the `redis` role sets `appendonly yes` and `appendfsync everysec` on a store, so that Redis writes the counts to disk each second. Grove can push everything else again. Grove reads from a box only its state hashes, its counters and its in-flight count. Grove never reads pushed state back from a box to decide what is true.

## Two planes

| Box | Grove pushes | Holds tenant state |
|---|---|---|
| Gateway Server | The groups, the teams, the keys, and the route table of its Geography. | Yes |
| Ingress Server | One thing: the replica table of the Inference Servers that name it in `ingress`. | No |

### Gateway Store

The Redis of a gateway is the Gateway Store of its Network. Provision puts a gateway on the Active store of the Network of its Machine. Provision fails if that Network has no Active store. **Deploy Agent** keeps the gateway on the store that it has. `Gateway Server.gateway_store` records the store.

Gateways on one store share `inflight:<engine url>`. Thus a standalone box that all of them dial directly has one cap across the gateways, not one cap per gateway. The gateways share everything else in the store too. If a store does not answer, its gateways answer 503 to requests and to `/healthz`. Gateways on different stores still count separately.

### Maintenance

Maintenance is the `maintenance` key of `config.json` on a gateway or an ingress. During maintenance pathway answers new requests with 503 and lets the running requests finish. `GET /grove-admin/in-flight` answers `{maintenance, in_flight}`. `in_flight` is the number of running requests. Use maintenance for the connection drain of a box before something restarts it.

**Start Maintenance** and **End Maintenance** set `is_in_maintenance` on the doc and run `config.yml`. Grove then reads `in-flight` up to 10 times, 1 second apart, until the box reports the new value. If the box keeps the old value, the job fails. See [Pause switches](#pause-switches) for what the buttons offer.

### Separation of the planes

A flag does not enforce the split. The state that each box gets enforces it. The Ingress Server doctype has no tenant fields, and Grove sends an ingress only the `routes` section. In ingress mode, pathway mounts only `state`, `state-hash`, `routes` and `in-flight`. It does not mount the endpoints for keys, groups, usage or spend. The request chain of an ingress has no stage that reads a key record.

A replica on an Inference Server that names an ingress reaches the gateway as a route row that names the ingress (`kind: "ingress"`). The row never names the address of the box. Thus the replica topology stays inside its Network. All replicas of one model behind one ingress become one row.

Two cases change this:

- If the ingress is not Active in the Geography of the gateway, Grove drops the replica from the table. Grove does not make it a direct row.
- If the Geography has no `fleet_zone`, Grove ignores `ingress`, and every replica is a direct row.

The `capacity` on that row is the sum of the capacities of its replicas. The gateway counts its in-flight requests on the row against this sum, and it does not pick a row that has no room. The ingress applies the gate for each replica, from the `capacity` of that replica in its own table. Thus the ingress, not the gateways, keeps a replica inside its capacity. Both tables take the capacity from one function (`active_replicas` in `pathway/routes.py`).

## State push

### Admin API

pathway serves an admin API under `<box>/grove-admin/`. Each request must carry the admin token of the box in the `X-Grove-Admin-Token` header. pathway answers 403 to a wrong token.

Grove calls these endpoints:

| Endpoint | Boxes | Grove use |
|---|---|---|
| `GET state-hash` | Gateway, ingress | Reads the hashes that the box holds. |
| `POST state` | Gateway, ingress | Pushes desired state. |
| `GET in-flight` | Gateway, ingress | Reads `{maintenance, in_flight}`. See [Maintenance](#maintenance). |
| `POST spend-adjust` | Gateway | Sends one spend adjustment `{key, delta, id}`. See [Projection run](#projection-run). |
| `GET usage` | Gateway | Reads the usage drain. `?keys=a,b` limits the answer to those keys. See [Usage pull](#usage-pull). |
| `POST usage/ack` | Gateway | Acknowledges what Grove recorded, as `{acks, dead}`. |
| `GET spent?ids=` | Gateway | Reads the spend counter of each key hash. The cap check and **Gateway check** use it. |
| `GET provider-keys?ids=` | Gateway | Reads and clears the provider key counters. See [Provider Key Stats](#provider-key-stats). |

pathway also mounts `routes`, `keys` and `groups`. Grove does not call them.

A push carries desired state:

- `POST state` carries any subset of the 4 sections: groups, teams, keys, routes.
- `groups` and `routes` go whole. `teams` and `keys` go as buckets, and each bucket that Grove sends is whole.
- pathway deletes each record that a sent section or a sent bucket does not name.
- Each flat section and each bucket has a hash that Grove computes. pathway stores the hashes in `grove:state_hash` and returns them from `GET state-hash`.
- pathway answers 400 to a payload that it does not accept, and 500 if the store fails. In both cases nothing changes on the box.

### Hash gate

The projection run pushes only the sections and buckets whose hash the box does not hold. A box with a wiped Redis holds no hashes, so the next projection run pushes everything again. This is the repair path. See [Lost store](#lost-store).

Each minute the projection run does this:

```
every minute            Grove                                    box (pathway + Redis)
                          │                                        │
  build snapshot,         │──── GET /grove-admin/state-hash ──────▶│
  hash each section       │◀··· hashes the box holds ··············│
  and bucket              │                                        │
                          │  compare - all equal? stop. no log.    │
                          │                                        │
                          │──── POST /state (drift only) ─────────▶│  one MULTI:
                          │                                        │  upsert named, DEL unnamed,
                          │                                        │  store hashes - or 500 and
                          │                                        │  nothing lands
```

### Buckets

`teams` and `keys` are each split into 256 buckets (`pathway.snapshot.bucket_of`). The bucket of a record is the first 2 hex characters of the SHA-256 of its id: the team name, or the `key_hash`. Grove hashes each bucket independently. Thus one new key causes a push of one bucket, not of all keys.

Grove compares each hash separately. Thus the cost on the wire follows what changed, not the size of the fleet.

```
        desired (computed)      held (grove:state_hash)
        groups   aa11…          groups   aa11…     same → skip
        routes   bb22…          routes   bb22…     same → skip
        keys:3f  7d90…          keys:3f  9f3a…     DIFFERS → ship bucket 3f only
        keys:ef  dd44…          keys:ef  dd44…     same → skip

  minted key hashes into ONE bucket → one bucket in the push, not the population.
  wiped Redis → held column empty → every row differs → full re-push next run.
```

Each builder sorts its records before it hashes them. See [Constraints](#constraints).

## Redis keys

| Redis key | Written by | Holds |
|---|---|---|
| `key:<sha256(secret)>` | State push (keys) and pathway | The policy of one key, and its spend counter. See [Key record](#key-record). |
| `team:<Grove Team>` | State push (teams) | What belongs to the team: its settings and its rate limit rows. See [Team record](#team-record). |
| `model_group:<name>` | State push (groups) | The model grant for everyone in the group: `models`, a comma list of model keys. |
| `deploy:<model>` | State push (routes) | The route rows of one model key. See [Route table of a gateway](#route-table-of-a-gateway). |
| `grove:state_hash` | State push | The hashes of what the box holds, per section and bucket. |
| `usage:<prefix>:<YYYY-MM-DD>` | pathway | The live counters of one key for one UTC day. See [Usage buckets](#usage-buckets). |
| `drained:<drain>:<prefix>:<day>`, `drain:unacked` | pathway | One day bucket of a key, set aside under a drain id, and the set of the buckets that Grove has not acknowledged. See [Drained buckets](#drained-buckets). |
| `sticky:<session>` | pathway | The engine that a session maps to, for prefix-cache reuse. |
| `inflight:<engine url>` | pathway | The requests that run on one engine URL at this moment. |
| `health:<target>` | pathway | The consecutive failures behind passive ejection. The TTL is 60 seconds. |
| `pk:<key id>` | pathway | The counters of one provider key. See [Provider key counters](#provider-key-counters). |
| `lim:<holder>:<metric>:<window>:<bucket>` | pathway | One rate limit counter. `<holder>` is `team:<team>:<model>` or `key:<prefix>`. |
| `adjust:<id>` | pathway | The mark of a spend adjustment that the store applied. pathway keeps it for 7 days. |

### Key record

`key:<sha256(secret)>` holds the policy of one key. Grove pushes only the keys whose status is `active`. A revoked key is absent from its bucket, so the push deletes its record. Grove sends these fields:

- `status`: always `active`.
- `prefix`: the name of the Grove API Key. The usage buckets carry it.
- `team`
- `group`: a comma list. It holds the groups of the key's team and the key's own groups, and of both only the groups that are in the key's geography.
- `allow` and `deny`: the model keys of the Allow and Deny rows of the key's team that reach the key's geography. A self-hosted model is a model that Grove's own engines serve. It reaches every geography.
- `geography`
- `budget`: the cap of the key, in nano-USD.
- `budget_window`: `total` if the **Key Cap Window** of the team is Total. If not, `month`.

pathway writes one field of its own: the spend counter. It is `spent:<YYYY-MM>`, the spend of this month. For a key with `budget_window` `total`, it is `spent:total`. A push never clears it.

### Team record

`team:<Grove Team>` holds what belongs to the team. pathway reads it beside each key of the team. It has these fields:

- `limited`: the **Suspended** value of the team.
- `log_payloads`
- `cap_message`
- `limits` and `key_limits`: the rate limit rows of the team. Grove fills one of them and sends the other one blank.

Grove takes the base rows from one source:

1. The Tier of the team.
2. If the team has no Tier, the **Default Tier** of Grove Settings.
3. If there is no default tier, `DEFAULT_LIMITS` in `access.py`: 20 requests per minute and 100,000 total tokens per minute.

Grove then lays the team's own rows over the base rows. A team row replaces the base row that has the same model, metric and window. A row with the value 0 means no limit for that row.

A gateway gets only the rows that reach its Geography. A row with no model, or with a self-hosted model, reaches every Geography. A row with a vendor model reaches the Geography of that Model doc.

Each row goes out as `metric:window:value`, with `:<model key>` after it if the row names a model. The rows are a comma list.

The rows go out as `limits` or as `key_limits`. The **Limits Count Per** field of the Tier selects which one. Each scope has its own table of rows. With no tier, the rows go out as `limits`.

| Field | How pathway counts |
|---|---|
| `limits` | Per model, for the team as a whole. |
| `key_limits` | Under each key of the team on its own, with every model together. These rows name no model. |

### Usage buckets

`usage:<prefix>:<YYYY-MM-DD>` holds the live counters of one key for one UTC day on which pathway served the key. This day is the `day` that the Usage Record of the key carries.

| Field | Use |
|---|---|
| `request_count` | The usage pull reads it as the number of requests of the key. |
| `p:<pricing>:<counter>` and `p:<pricing>:cost` | The usage pull records and bills these fields. `<pricing>` is the name of the Model Pricing that the gateway charged. |
| `team` | The team that the key record named when pathway counted the requests. See [Drained buckets](#drained-buckets). |
| Every other field | Flat counters of the gateway, such as `total_tokens`, `cost`, `key_spent` and `key_balance`. The usage pull does not read them. |

### Drained buckets

`drained:<drain>:<prefix>:<day>` holds one day bucket of a key, set aside under a drain id. `drain:unacked` is the set of the pairs of drain id and bucket that Grove has not acknowledged. pathway sets a bucket aside in 2 cases:

- A usage drain (`GET usage`). pathway sets every live bucket aside under one new drain id.
- The first request that pathway counts for a key after a push moved the key to another team. pathway sets the old bucket aside under a drain id of its own. Then it starts a new bucket that carries the new `team`. The push itself writes only the key record.

Every bucket carries `team`, and Grove records the usage of a bucket under that team.

pathway sends the bucket again until Grove acknowledges that pair of drain id and bucket. After the acknowledgement, pathway keeps the bucket for `usage_retention`.

## Access and models

### Access records

Grove pushes access as 2 records: the group record and the key record.

- An edit of a group changes one record, for any number of members.
- The key record carries everything else.

pathway resolves the 2 records at request time. It takes the union of every group that the key names. Then it applies the allow and deny rows of the key.

The policy belongs to the team: `Grove Team.model_groups`, `allow`, `deny`. A key can be revoked and minted again at any time. A team cannot.

The record of a key carries the part of the policy that reaches the geography of the key. A Model Group and a Model doc of a vendor each belong to one geography. A self-hosted model belongs to every key.

A key can add groups of its own to the groups of the team. Set them with `Grove API Key.model_groups` or `provision_key(model_groups=)`. An example is the trial catalog of a product. A hand-over of the key clears these groups.

The model policy of the team is not in the team record. Grove stamps it on each key of the team. Thus an edit of the models of a team changes one record per key. The other values of the team (suspension, payload logging, the cap message, the rate limit rows) are in the [Team record](#team-record).

### Model ids

A model id always has the form `<provider>/<name>`, for example `frappe/qwen3.5-4b`. This id is the key of the Model. It is not the doc name of the Model, which is a hash. `<name>` is a Model ID record. There is one Model ID record per id, whichever provider serves it.

A model has one key. The route key and the grant both use that key. The bare form of the id, without the provider, does not work. Routing uses `deploy:<key>`, and pathway matches access against the string that the caller sent. Thus a route key with no matching grant gets a 403 before pathway looks at the routes.

One key can have several Model docs, one per provider record. For example, `openai/gpt-5` under the `in` record and under the `eu` record are 2 Models. Each has its own upstream id and pricing. The table of a gateway carries only the Models of its own geography.

| What | Names |
|---|---|
| A Link: pricing, replica, grant row | A doc |
| Routes, grants, rate limit rows, `available_models` | The key |
| A usage bucket | The name of the Model Pricing (`p:<pricing>:...`). Grove resolves it to the model key for the Usage Record. |

A grant row names a doc. The doc of a vendor reaches the id for the team's keys in the geography of that doc. A self-hosted doc reaches the id for every key. Availability is by geography.

### Route table of a gateway

`gateway_routes` in `pathway/routes.py` builds the table of one Geography from these sources:

- The Active Model Replicas whose Inference Server is in the Geography. Model Deployment has no geography field.
- The Running Pods that have a model and an engine URL, only for the **Pod Geography** of Grove Settings.
- The vendor rows of the Model Providers of the Geography. See [Provider row](#provider-row).

Grove then keeps only the rows of a Model that is **Published** and has an Enabled Model Pricing (`published_routes`). Thus a gateway never holds a route for a model without a price. Each row carries that pricing as `pricing`, with `id`, `rates` and `counters`. The table of an ingress has no such filter and no pricing.

### Modalities

The Model has 2 multi-select fields: **Input Modalities** and **Output Modalities**. Each field is a list of `Modality` records. Each `Modality` record is marked as an input, an output, or both (**Is Input**, **Is Output**). The catalog seeds these records:

| `Modality` | Input | Output |
|---|---|---|
| `Text` | Yes | Yes |
| `Image` | Yes | Yes |
| `Video` | Yes | No |
| `File` | Yes | No |
| `Embeddings` | No | Yes |

The catalog does not seed `Audio` or `Transcription`. An operator adds them for a speech-to-text model. `Transcription` is the transcript of such a model.

The name of a record starts with a capital letter, whatever the operator typed. The gateway, the engine and `available_models` get the name in lowercase (`text`). A blank list means `Text`.

Each row of `deploy:<key>` carries both lists as `input_modalities` and `output_modalities`. The gateway reads the outputs to find the paths that the model answers on. The gateway reads the inputs only for a fallback model. It passes over a fallback that does not take an image or a file that the request carries.

| Output | Paths that need it |
|---|---|
| `text` | `/v1/chat/completions`, `/v1/messages` |
| `embeddings` | `/v1/embeddings` |
| `transcription` | `/v1/audio/transcriptions`, `/v1/audio/translations` |

The gateway answers 404 on one of these paths if the model does not give the output that the path needs. A row with no output list answers on every path.

`api.catalog.available_models(team, geography)` lists the published models that the policy of the team reaches in the geography. A blank geography means the default geography. The list does not count the own groups of a key. It returns these values for each model:

- `name`: the model key.
- `model_id`: the id without the provider.
- `input_modalities` and `output_modalities`.
- `display_name`: the `display_name` of the Model ID, for a dashboard to show. If it is blank, the value is the id.
- `provider`: the provider name.
- `provider_display_name`: for a dashboard to show. If it is blank, the value is the provider name.
- `zero_data_retention`: whether the provider keeps nothing of a request. The Self Hosted provider always keeps nothing.
- `geography`: the geography of the provider record.
- `dialects`: the client surfaces that reach the model, `openai`, `anthropic` or both.

Grove starts a vLLM engine with these flags:

- `--language-model-only`, if the model takes only text and gives only text.
- `--runner pooling` (a pooling model), if the model gives `embeddings`.

A model that gives no text answers only on `/openai` (`get_dialects` in `pathway/routes.py`). The catalog prices the 2 embedding models of OpenAI on `prompt_tokens` only.

## Vendor routes

### Provider row

The provider is more than a prefix of the model id. Grove can dial a `Model Provider` that has a base URL and at least one enabled key for API calls. The base URL is the **OpenAI Base URL**, the **Anthropic Base URL**, or both. The models of such a record that are Published and have an Enabled Model Pricing route directly to that vendor. The route is a `kind: "provider"` row, and `vendor` on the row is the provider name. Grove writes one row per model for each base URL that is set, with `dialect` `openai` or `anthropic`. The row has no placement of Grove: `deployment` and `server` are blank, and `capacity` is 0.

The row carries these values:

- `engine_url`: the base URL of that front.
- `credentials`: the enabled `Model Provider Key` documents of the record whose `used_for` is not `Billing`, as `[{id, secret}]`. The id is the name of the key. The oldest key is first.
- The **Key Selection** of the record (`round_robin`).
- `internal_key`: blank on a provider row. It is the single-key form, and only an engine row uses it.
- `headers`: the **Extra Headers** rows of the record.
- `upstream_model`. See [Upstream model id](#upstream-model-id).
- `denied_tools`: every `Denied Tool` row under the **Provider Name** of the vendor, sorted. See [Denied tools](#denied-tools).

### Denied tools

A `Denied Tool` row names a `tools[].type` or a top-level request field. The vendor would run that tool on its own side and bill it outside the token counts. Nothing meters such a charge.

If a request names a denied tool, the gateway answers 400 before it dials the vendor. The `route` stage makes this check on the bytes that the client sent. Thus a search or a code run never reaches the vendor.

`Denied Tool` is one doctype for all geographies. Its key is the **Provider Name**, not a Model Provider link, because the list belongs to the vendor.

Grove always writes `denied_tools` on the row. Thus a deleted `Denied Tool` row is a change that the next projection run pushes.

When a tool gets a price, do these steps:

1. Delete its `Denied Tool` row.
2. Remove it from the catalog. If you do not, the next migrate inserts the row again.

[Denied tools in the catalog](#denied-tools-in-the-catalog) says which tools the catalog lists.

### Provider keys

The gateway uses the keys in turn. Each gateway process has one cursor per list of keys, and every model of one Model Provider record carries the same list. Thus requests draw evenly on the limits that the keys share.

| Vendor answer | Gateway action |
|---|---|
| A rate limit (429) | It uses the next key. It tries each key once, then goes around the keys one more time. |
| A rejected key (401), an exhausted account (402), or a refusal of the model or the region (403) | It skips that key for the rest of the request. |

An exhausted account that the vendor reports under a 400 or a 429 counts as a 402. Examples are the "credit balance" message of Anthropic and `insufficient_quota` of OpenAI.

If no key is left, the gateway looks at the last refusal. For a rejected key or an exhausted account, it answers with its own 502 `upstream unavailable`. The client gets neither the words of the vendor nor which refusal it was. Both go to the error log of the gateway. The gateway relays a refusal of the model or the region as the vendor sent it.

### Provider key counters

The gateway counts what each key answered in these counters: `requests`, `ok`, `rate_limited`, `unauthorized`, `unpaid`, `forbidden`, `rejected`, `failed`, `last_used`, `last_rate_limited`.

- `rejected` is `unauthorized`, `unpaid` and `forbidden` together.
- `failed` counts a 5xx, no status at all, or a good answer that the vendor started and did not finish.
- If the client leaves before the vendor answers, the gateway counts the hop nowhere. The access line has it.
- If the client leaves in the middle of an answer, the gateway counts the hop as that answer.

### Provider Key Stats

Every 6 hours `grove.pathway.key_stats.pull_all` reads the counters from every store into Provider Key Stats. It writes one row per key per store. The row holds what the key answered since the previous pull, in one `stats` JSON field. The `last_*` seconds are stored as site time. A key that the store did not dial leaves no row.

The gateway clears the counters when it answers the pull. Thus a pull that Grove does not record loses those 6 hours of counters. Nothing deletes the rows. See [Log retention](#log-retention).

### Fetch Models

**Fetch Models** adds the models of a vendor as unpublished Models:

1. Grove asks `/v1/models` of the vendor on one front. If the **OpenAI Base URL** is set, Grove asks it with a Bearer token. If not, Grove asks the Anthropic front with `x-api-key` and `anthropic-version`, in pages of up to 1,000 that continue with `after_id`.
2. The dialog lists only the models that the record does not hold.
3. The operator ticks models. For each ticked model, the dialog asks for the Grove id, which is a Model ID. The field is prefilled with the id of the vendor, with each `/` replaced by `-`. The operator picks a Model ID of the site, or types a new one, which Grove creates.
4. Grove adds the ticked models as unpublished Models. If the Grove id differs from the spelling of the vendor, Grove keeps that spelling as `Upstream Model ID`. For example, `org/Model` becomes `org-model`.

Grove asks only one front because the Anthropic shim of a dual vendor, such as DeepSeek, has no list.

### Upstream model id

The model name that pathway asks the upstream for is the `upstream_model` of the route. Grove computes it in one place (`upstream_model` in `pathway/routes.py`):

| Case | Sent upstream |
|---|---|
| `Upstream Model ID` is set on the Model | That string, for every route kind. It is the only thing that reaches a container image that advertises its own name. |
| A vendor, with no override | The bare id (`claude-4-5`), because the namespace of Grove is not the namespace of the vendor. |
| A self-hosted model | Nothing. The value is blank, because the `--served-model-name` of the engine is the full Grove id. |

Access, routing, metering and `/v1/models` all use the id that the caller sent. Thus the rewrite never separates a grant from a route. Usage is recorded against the Grove model, whatever name the vendor uses.

## Prices and caps

These topics are in [`billing/`](billing/README.md):

- The counter table.
- The sell prices.
- The monthly caps.
- What Grove audits in a usage drain.
- The Revenue report.
- The Vendor Reconciliation report, which sets what Grove charged beside what the vendor billed.

## The catalog (`catalog/`)

`catalog/catalog.json` holds the providers, the vendor models and their prices, and the tier ladder with its rate limits. These records are not in `fixtures/`. A migrate deletes every fixture doc and inserts it again. That removes the API key of the doc and resets what the operator set.

### Catalog files

| File | Content |
|---|---|
| `catalog.json` | The records that a site starts with. See [Content of the file](#content-of-the-file). It holds no secret and no `published` value. |
| `seed.insert_missing` | Inserts what the site does not have. It runs after install and after every migrate. See [Seed](#seed). |
| `export.write` | Rewrites the file from a site. You run it by hand. See [Export](#export). |

### Content of the file

The file holds:

- The counter table.
- The `Modality` records.
- The geography `Main`.
- The provider records: the vendors that Grove sells, and the Self Hosted provider `frappe`.
- The vendor models with their rates.
- The fleet skeleton: the `aws` account and `ap-south-1`.
- The denied tools of each vendor.
- The model group `catalog`.
- The tiers with their rate limits, and the default tier.

The vendors and their models are:

| Vendor | Models |
|---|---|
| openai | `gpt-6-luna`, `gpt-6-sol`, `text-embedding-3-small`, `text-embedding-3-large` |
| anthropic | `claude-sonnet-5-5` |
| baseten | `deepseek-v4.1-flash` |
| morph | `glm-5.3-flash`, `deepseek-v4.1-flash-1017`, `ergo` |
| deepseek, its own front | No model of its own yet. |
| frappe (Self Hosted) | No model in the file. |

A provider entry carries its `display_name`, its base URLs and its `extra_headers` rows. A model entry carries the `display_name` of its Model ID. This value fills a blank `display_name` and never overwrites what an operator set.

Before you add a vendor or a model, go through [`docs/provider_onboarding_checklist.md`](../docs/provider_onboarding_checklist.md).

### Seed

`seed.insert_missing()` runs after install and after every migrate. It inserts only what the site does not have:

| Record | Inserted when |
|---|---|
| Usage Counter | The site has no counter with that `counter_name`. |
| `Modality`, Geography, cloud account, region | The site has no doc with that name. The cloud account has no key, and the operator fills it. |
| Provider | The site has no record with that `provider_name` in any geography. |
| `Denied Tool` pair | The site does not have the pair. |
| Model | The site has no Model with that provider record and Model ID. See [Seeded models](#seeded-models). |
| Model Group | The site has no group with that name. See [Seeded model groups](#seeded-model-groups). |
| Tier | The site has no tier with that name. `insert_tier` runs after the models, so that it can resolve the model key of a row. |
| **Default Tier** in Grove Settings | The field is blank. |

The seed never deletes. It fills only 2 blank values: the **Default Tier**, and the `display_name` of a Model ID. It changes nothing else that a site holds, because that belongs to the operator.

### Seeded models

The seed inserts a model under the provider record of the geography that the provider entry names. If the entry names no geography, that is the default geography. If the site has no record of the provider there and has exactly one record of that provider, the seed uses that record. If the site has several records and none there, the seed stops with an error.

### Denied tools in the catalog

`denied_tools` lists what a vendor bills outside the token counts, and only that:

| Vendor | Listed |
|---|---|
| anthropic | Web search: `web_search_20250305`, `web_search_20260209`. Code execution: 4 `code_execution_<date>` versions. |
| openai | `web_search_options`, `web_search`, `web_search_preview`, `file_search`, `code_interpreter`, `image_generation`. |
| deepseek, baseten | The 2 web search types of Anthropic. |
| morph | Nothing. |

A server tool that is priced in tokens alone is not listed, and the gateway lets it through. Examples are the web fetch, tool search and MCP connector of Anthropic, and the `mcp` of OpenAI. A tool that the client runs also goes through.

DeepSeek and Baseten carry the 2 web search types for these reasons:

- The Anthropic front of DeepSeek runs web search. A probe on 2026-10-09 got `server_tool_use` blocks back. The price list of DeepSeek names no rate for it.
- Baseten charges for its tools.

[Denied tools](#denied-tools) says what the gateway does with the list.

### Seeded geographies

The seed inserts a geography with `endpoint` and `fleet_zone` blank, for the operator to fill. The geography is the default only if the site has no default. Until the operator fills the fields, a box in the geography serves port 80 without encryption. `api.keys.provision_key` refuses the geography until then.

### Seeded model groups

If the site has no doc with the name of a model group, the seed inserts the group. The group gets the models that the file lists for it, by key. It is in the geography where those models were inserted. It is the default group of that geography only if the geography has none.

The file has one group, `catalog`. It grants 8 of the 9 models in the file. The model that it does not grant is `morph/deepseek-v4.1-flash-1017`. A model that you add to the file later does not join a group that the site already holds.

### Pricing from the catalog

The operator loads pricing for each model by hand. **Load Pricing** on the Model form (`Model.load_pricing`) inserts the rates of the catalog as a Disabled `Model Pricing`. The button shows while the catalog prices the model and no pricing names the model. The operator decides when to enable the pricing and when to publish the model.

### Export

Run `bench --site <site> execute grove.catalog.export.write` to rewrite the file from the site. The file then holds:

- The counter table and the `Modality` records.
- Every provider once per provider name, with no API key. The geography of a vendor is set to `Main`.
- Every denied tool.
- Vendor models only, one entry per model key, each with the rows of its Enabled pricing. An entry never has a `published` value.
- The one geography `Main`.
- The name and the type of every cloud account, with no key.
- Every region, moved to `Main`.
- Every tier, with its spend limit, its **Limits Count Per** value and its rows.
- The default tier.
- Every model group, with the exported models that it grants. A group has no `is_default` and no geography.

If the site holds one model key in several geographies, the file gets the doc of the default geography.

## Layout

| File or folder | Owns |
|---|---|
| `pathway/run.py` | `Target` and `SyncRun`, which every run shares. Every path that reaches a box goes through this file. See [Sync runs](#sync-runs). |
| `hooks.py` | The scheduled jobs, the `auth_hooks` entry, the seed after install and after migrate, and the log retention. See [Scheduled jobs](#scheduled-jobs). |
| `pathway/projection.py` | `Projection`: every push to every box. If a push left no Pathway Sync row, the push did not happen. |
| `pathway/usage.py` | `Usage` reads the usage drain of each store and writes one Usage Record per key, per usage drain and per UTC day. See [Usage pull](#usage-pull). |
| `pathway/reconcile.py` | `Reconciler` writes the Usage Records of one team for one usage drain and one UTC day, and audits the charge of the gateway. |
| `pathway/key_stats.py` | `KeyStats` reads the provider key counters of each store into Provider Key Stats. See [Provider Key Stats](#provider-key-stats). |
| `pathway/data_models.py` | The types of a usage pull answer: `Drain`, `DrainAnswer`. |
| `billing/` | Its own Frappe module: usage counters, sell prices, monthly caps, usage records, the Revenue report and the Vendor Reconciliation report. See [`billing/README.md`](billing/README.md). |
| `infrastructure/` | Its own Frappe module: machines, servers, networks, geographies, and what builds and changes a box (provider clients, plays, certificates, datum tokens, resizes). See [`infrastructure/README.md`](infrastructure/README.md). |
| `catalog/` | What a site starts with. See [The catalog (`catalog/`)](#the-catalog-catalog). |
| `pathway/snapshot.py` | The desired state that Grove pushes to a box, and the hash gate that decides which sections go. |
| `pathway/routes.py` | The `deploy:<model>` tables. A gateway gets the table of its Geography. An ingress gets the table of the boxes that it owns. |
| `access.py` | The model grants and the rate limit rows of a team, as the push carries them. `get_reachable_models` lists what a team can call. |
| `grove/doctype/` | The doctypes of the Grove module: teams, keys, models, providers, tiers, sync logs. See [`grove/doctype/README.md`](grove/doctype/README.md). |
| `placement/` | The choice of a box and its GPUs for a replica. See [`placement/README.md`](placement/README.md). |
| `playbooks/` | The Ansible plays and roles that build a box. See [`playbooks/README.md`](playbooks/README.md). |
| `serving/` | One class per engine kind: what starts the engine, what environment it needs, and what proves that it serves. See [`serving/README.md`](serving/README.md). |
| `naming.py` | The name of a Machine and its `short_name`. See [Machine names](#machine-names). |
| `monitoring.py` | The scrape targets that a Monitoring Agent pulls. |
| `log_relay.py` | The stream of an engine log onto an open form. |
| `failure.py` | `@reports_failure`: a long job that dies reports the error on its doc and raises it again. With `mark_broken=True`, it also sets the status Broken on a doc that is Installing or Provisioning. |
| `notifications.py` | What Desk counts as open for a doctype. |
| `api/` | The whitelisted endpoints that the control clients (Central, Press) call. See [Control client API](#control-client-api). |
| `auth.py` | `hook` keeps every signed-in caller that is not an operator inside `/api/method/grove.api.`. See [Site access](#site-access). |
| `grove/page/usage/` | The Usage page (`/app/usage`, System Manager). See [Usage page](#usage-page). |
| `utils.py` | Small helpers: slugs, playbook paths, checks of labels and hostnames, UTC dates. |
| `public/js/` | Form scripts that several doctypes share, such as the maintenance buttons. |
| `fixtures/` | One fixture: the Role `Grove Control`. |
| `patches/` | Data patches. |
| `tests/` | Tests that are not about one doctype. See [`tests/README.md`](tests/README.md). |

### Machine names

`naming.py` gives a Machine the name `<prefix><n>-<region>.<geography zone>`, for example `gw2-ap-south-1.local.frappe.dev`. The **Machine Type** selects the prefix: `gw`, `ing`, `inf`, `mon` or `store`. The number comes from a series per prefix and region that never uses a number again. The server doc of the Machine takes the same name.

If the Geography of the Region has no `fleet_zone`, the name has no domain.

The `short_name` of a Machine is the first label of its name. It is the DNS label under the zone. Grove also passes it to the plays as `gateway_id` or `ingress_id`, and a route row for an ingress carries it as `deployment` and `server`.

### Control client API

`api/` holds the whitelisted endpoints that the control clients (Central, Press) call. There is one module per subject:

| Module | Subject |
|---|---|
| `control` | Enrollment |
| `teams` | Teams |
| `keys` | Keys |
| `catalog` | Geographies, models |
| `usage` | Usage, figures, pulls |

Each endpoint has 2 gates. Neither gate replaces the other.

1. `control.for_control_clients` checks the role.
2. Grove checks what the endpoint gives out or changes against the doc permissions of the caller. It uses `frappe.get_list`, a load with `check_permission`, or a plain save. The check runs before the endpoint reads a cache, sums in SQL, asks a store, or writes without a save.

`tests/test_api_permissions.py` tests each gate with the other gate off.

`create_control_client_key` has only the role gate, because it touches only the User of the caller.

A control client reaches these endpoints and nothing else on the site. See [Site access](#site-access).

What belongs to one client only is not code in Grove. Examples are the trial policy of Press and the pool of pre-minted trial keys of Central. The client sends it with each mint (`keys.provision_key`): the title, the geography, the cap, the expiry, and the model groups of the key. `provision_key` has no parameter for **Expiry From First Use**.

The endpoints that change keys refuse a suspended team: `provision_key`, `update_key`, `update_caps`, `revoke_key` and `revoke_keys`. `transfer_key` does not have this check.

`keys.transfer_key` gives the key of a trial to the team that converted. For what moves, see [Transfer](grove/doctype/README.md#transfer) in `grove/doctype/README.md`.

### Site access

`hook` in `auth.py` is an `auth_hooks` entry. Only an operator has full access to the site.

| Caller | Access |
|---|---|
| An operator (System Manager) | The whole site. |
| Every other signed-in caller: a control client, or a user with any other role or no role | Only the paths under `/api/method/grove.api.`. Grove refuses every other path. |
| A guest | Frappe decides. Frappe serves a guest only what is whitelisted for guests. |

The reason for the hook is that Frappe lets any signed-in user call everything that is whitelisted. The hook keeps these for operators: the whitelisted methods of Grove itself, `/api/resource`, `frappe.client`, Desk buttons and pages.

The control role has write permission on `Grove Team` and `Grove API Key` so that the endpoints run under permission checks. No endpoint writes a field that belongs to the operator (`suspended_at_grove`), so the field stays out of the reach of a client.

Grove whitelists these calls for guests: `control.create_control_client` (enrollment), `teams.team_webhook` (it checks its own HMAC signature), and `monitoring.targets` (it checks its own token). A test fixes this list.

### Usage page

The Usage page is at `/app/usage` and needs the System Manager role. It shows:

- The usage of the whole fleet by team, key and model over a window.
- Each team against its tier.
- Each key against its cap. The figure is the spend of this UTC month. For a key of a Total team, it is the spend since the mint, as far back as the Usage Records go.
- Each gateway with its row in the last projection run and in the last usage pull, and the state of the 2 pause switches.
- The counters of every vendor key, under their requests per UTC day of the pull. The requests are stacked by outcome, key or provider.

The page reads all of this from `money_rows`, `key_rows`, `month_spent_by`, Pathway Sync and Provider Key Stats. Only **Gateway check** dials the boxes (`peek` in `usage.py`, which calls `pathway.usage.peek_team`), and only when the operator clicks the button. It sets what the boxes count for each key of one team beside what the Usage Records of Grove hold.

The page is a Frappe UI page (`"type": "Frappe UI"` in `usage.json`). `usage.vue` is beside `usage.json`, and `bench build` builds it. The reads are in `usage.py`, and each read needs the System Manager role.

The pickers of the page are frappe-ui Selects that use one `filter_options` read. They are not Links that search, because the Combobox of frappe-ui closes when an option gets focus inside a shadow root.

The Grove Team form and the Grove API Key form link to the page with a filter.

## Operation

### Scheduled jobs

`hooks.py` schedules these jobs:

| When | Job | Note |
|---|---|---|
| `*/1` | `pathway.projection.sync_projection` | Pushes to each box the state that the box does not hold. See [Projection run](#projection-run). |
| `*/1` | `datum.push_roster` | Posts one roster sample per Machine to datum. See [Roster](playbooks/README.md#roster). |
| `*/5` | `cloud_provider.reconcile.sync_all` | Reads each live Pod and Machine from its provider again. Then it corrects the security group ingress of each Network. |
| `*/5` | `gateway_store.backup_all` | Takes one snapshot of each Active store into a backup bucket. See [Store backup](#store-backup). |
| `0 */6` | `pathway.key_stats.pull_all` | Writes one Provider Key Stats row per key per store. See [Provider Key Stats](#provider-key-stats). |
| `hourly` | `grove_api_key.revoke_expired` | Revokes every live key that is past its `expires_at`. See [Key expiry](#key-expiry). |
| `hourly` | `datum.refresh_tokens` | Mints the datum token of a box again before the token expires. See [Datum token refresh](#datum-token-refresh). |
| `hourly_long` | `pathway.usage.pull_all` | Reads the usage drain of each store, records it and bills it. See [Usage pull](#usage-pull). |
| `hourly_long` | `tls.renew_fleet_certificate` | Runs `certbot renew` for each Geography that holds a certificate. Grove pushes the certificate to the boxes only if it changed. |
| `hourly_long` | `cloud_provider.schedule.run_due_pods` | Starts or terminates each Pod that has a daily window (`provision_at`, `terminate_at`). |

`hooks.py` also sets these:

- `catalog.seed.insert_missing` runs after install and after each migrate. See [Seed](#seed).
- `default_log_clearing_doctypes` names 5 doctypes for Log Settings. See [Log retention](#log-retention).

### Log retention

`default_log_clearing_doctypes` in `hooks.py` names 5 doctypes, each with a number of days. Log Settings clears a doctype only if its controller defines `clear_old_logs`. Three of the 5 controllers define it:

| Doctype | Days | What `clear_old_logs` deletes |
|---|---|---|
| Pathway Sync | 60 | Each run that is more than 60 days old, with its rows. |
| Stuck Usage | 90 | Each resolved row that was resolved more than 90 days ago. An open row stays. |
| Usage Record | 90 | Each record that was served and that landed more than 90 days ago. A record that a Cost Discrepancy names stays. |

The number of days is the default. An operator can change it in Log Settings.

The hook also names Pod Activity and Provider Key Stats, each with 60 days. Their controllers do not define `clear_old_logs`. Thus nothing deletes their rows.

### Projection run

`pathway.projection.sync_projection` runs every minute. A stamp bounds its work, and the hashes gate what it sends:

1. It reads the hashes of every box.
2. It rebuilds only the team buckets and key buckets that a save moved since the oldest `last_synced_at` of the stores, less 120 seconds. See [Sync stamp](#sync-stamp) and [Full rebuild](#full-rebuild).
3. It pushes to each box only what the box does not hold. See [Hash gate](#hash-gate).
4. It sends each store the spend adjustments that the store is owed. These are the Pending `Gateway Spend Adjustment` rows.

If the fleet is in sync, the run writes no Pathway Sync doc and builds no key record.

#### Full rebuild

The run rebuilds every bucket of a section in these cases:

- A gateway unit has no `last_synced_at`, or its box holds no bucket hash.
- A save moved more than 32 buckets of the section (`FULL_ABOVE`).
- For `teams`: a Tier or Grove Settings was saved since the stamp.
- The run is a manual push. See [Manual pushes](#manual-pushes).

Apart from the [manual paths](#manual-pushes), nothing else pushes. A doctype hook, a provision and a pod lifecycle only write state. The projection run carries that state to the boxes within 1 minute.

### Sync stamp

Each Gateway Store, each gateway that is not yet on a store, and each Ingress Server carries `last_synced_at`. The stamp is the read time of the last projection run in which the box took a push or already held the state. A stale stamp means that the box is unreachable or rejects pushes. The failed Pathway Sync rows say why.

### Store writers

A projection run and a usage pull reach a store through its writers:

- A gateway that is not yet on a store: the run dials it directly.
- A Gateway Store: the run dials the gateways marked **Gateway Store Writer**. It tries them in name order until one succeeds. Every failed attempt still writes its row.
- The other gateways on the store: the run never pushes to them. They read what the writer wrote.

If a store has Active gateways and no Active writer, the run writes a failed row that names the store. A run does not hand the writer role to another gateway.

Grove sets **Gateway Store Writer** when a provision or a **Deploy Agent** of a gateway succeeds (`record_store`):

- A writer that stays on its store stays a writer.
- A gateway becomes a writer if its store has no Active writer at that moment.

### Usage pull

`pathway.usage.pull_all` runs every hour. `Usage` in `pathway/usage.py` does the work:

1. It reads the usage drain of each store once, through the first writer of the store that answers. For a pull of one team, it reads only the keys of that team, from the stores of the geographies of those keys.
2. It writes one Usage Record per key, per usage drain and per UTC day, and bills it.
3. It acknowledges the usage that it recorded.

Grove selects the team for each usage hash in this order:

1. The team that the box stamped on the hash (`team`). This is the team that the record of the key named when pathway counted the requests. Thus a key that moves to a different team leaves its earlier usage with the team that was charged.
2. If the hash has no stamp, the team of the key.

If Grove does not hold the key, Grove acknowledges the hash and does not record it.

The answer of a store also carries dead lines. A dead line is usage that a box spooled while its store was down and then could not replay. Grove records a dead line as usage under the drain id `dead:<request id>`.

Grove records usage only under a Gateway Store. The row of a gateway that is on no store fails.

`reconcile.py` records each team that the usage pull touches:

- Grove prices the records and inserts the ones that it does not hold. One record is one drain id, one key and one UTC day.
- Grove starts the expiry of each key that expires from first use. See [Key expiry](#key-expiry).
- Grove audits the charge of the gateway.
- Grove forgets the figures of the team.

You can also start a usage pull by hand:

- **Pull Usage** on a Gateway Server.
- **Pull Now** on a Stuck Usage row.
- `api.usage.pull_usage(team)`, for one team. It answers `{sync, figures}`, with the `figures` of the team read afresh.

`api.usage.pull_usage` is limited to 5 pulls per hour per team (`PULLS_PER_HOUR`). Grove counts the pulls in the site cache, and the hour starts at the first pull. Grove refuses the next pull with a rate limit error. The other paths are not limited.

A scheduled usage pull waits up to 30 seconds for a run in flight, then skips. A manual usage pull waits up to 60 seconds.

For failures, see [Failed usage pull](#failed-usage-pull) and [Usage that Grove cannot record](#usage-that-grove-cannot-record).

### Store backup

`gateway_store.backup_all` runs every 5 minutes. It takes one `redis-cli --rdb` snapshot of each Active store, over SSH. The snapshot goes into the backup bucket of the store's Geography (**Store Backups** tab) under `gateway-store/<store>/<utc stamp>.rdb`. The **Last Backup Key** of the doc points at the snapshot.

Nothing in Grove loads a snapshot back. Thus a lost disk still loses the usage since the last usage pull and the spend counter of every key.

The job skips a Geography that has no backup bucket. Grove does not delete old snapshots. Use a bucket lifecycle rule to prune them. If the snapshot of one store fails, Grove logs the error, reports it on the store, and continues with the next store.

### Key expiry

`grove_api_key.revoke_expired` runs every hour. It revokes every live key that is past its `expires_at`. The expiry rule (**Expiry**: 1, 7, 14 or 30 days, or Never) counts from the mint. If the key has **Expiry From First Use**, the rule counts from the usage pull that lands its first Usage Record. The next projection run deletes the key from the boxes.

### Datum token refresh

`datum.refresh_tokens` runs every hour. It runs `vector.yml` again on every Active Gateway Server, Gateway Store and Ingress Server that has `is_vector_setup` and meets one of these conditions:

- Its `datum_token_expires_at` is within 1 day.
- Its `datum_token_expires_at` is blank. A blank value means that the expiry is unknown.

`datum_token_expires_at` is the time of the mint plus the `expires_in` that Central gave.

Thus Grove mints the datum token again before it expires. Vector pushes with this token. Central mints the token. Grove does not store the token of a box. The refresh is one job per box.

### Manual pushes

These are the only manual paths:

- **Full Sync** on a Gateway Server.
- **Sync Replicas** on an Ingress Server.
- **Force Sync All** on the Pathway Sync list.

A manual push sends the whole snapshot and skips the hash gate. It waits up to 60 seconds for a run in flight.

**Check State** on a Gateway Server shows which sections a run would push. It pushes nothing.

### Pause switches

Grove Settings has 2 switches (`SyncRun.pause_field`):

| Switch | Stops |
|---|---|
| **Pause Projection** | The scheduled push. |
| **Pause Usage Pull** | The hourly usage pull and the 6-hourly key stats read. |

**Start Maintenance** on a Gateway Server or an Ingress Server offers to tick **Pause Projection**, if it is not ticked. **End Maintenance** offers to untick it, if it is ticked. A switch stops only the scheduled runs. The manual paths still work while a switch is on.

While **Pause Projection** is on, a lowered cap does not reach the boxes. For this reason Grove refuses each action that reads the spend counters of the stores (`peek_team`):

- A raise of the cap of a live key, if the **Key Cap Window** of the team is not Total.
- A mint with a cap above 0, for the same teams.
- **Gateway check** on the Usage page.

### Sync runs

`pathway/run.py` holds what every run shares:

- `Target` is the admin API of one box.
- `SyncRun` is one run. It takes the lock, dials the boxes in turn, and records the rows in the order asked.

A Pathway Sync doc is the log of one run. Its `sync_type` is `Projection`, `Usage` or `Key Stats`. Its `trigger` is `Scheduled` or `Manual`.

A run dials one box at a time. It dials the writers of a store in turn. A run (`SyncRun`) has these steps:

1. It stops if it is a scheduled run and its pause switch is on.
2. It takes the lock. If it cannot, it stops.
3. It resolves its units (`units()`, `Target.resolve`). A unit is one store with its writers, one gateway on no store, or one ingress.
4. It reads what the work needs before it dials a box (`prepare()`).
5. It dials each unit (`work()`: `Target.dial`, `in_turn`) and settles the answer of the unit at the moment the answer arrives (`settle()`).
6. It writes the rows on one Pathway Sync doc in the order of the units (`record()`). If no unit left a row, it writes no doc.

The status of the doc is Success if every unit that left a row succeeded, Failed if none did, and Partial for the rest.

Runs of one sync type serialize on one MariaDB advisory lock (`Pathway Sync.acquire_lock`). The name of the lock is `grove_pathway_sync:<sync_type>:<site>`. Thus a slow run cannot write stale state after a newer run of that type. Runs of different types do not wait for each other.

## Failure behavior

| Failure | Behavior |
|---|---|
| A store is dead. | Its gateways fail closed. See [Gateway Store](#gateway-store). |
| A store is lost or wiped. | The next projection run rebuilds everything for it. See [Lost store](#lost-store). |
| A box is unreachable or rejects pushes. | Its `last_synced_at` goes stale. See [Sync stamp](#sync-stamp). |
| A store has no Active writer. | The run writes a failed row that names the store. See [Store writers](#store-writers). |
| A usage pull fails. | Nothing is lost. See [Failed usage pull](#failed-usage-pull). |
| Grove cannot record the usage of one team. | Only that team waits. See [Usage that Grove cannot record](#usage-that-grove-cannot-record). |
| Grove does not record a key stats pull. | Those 6 hours of counters are lost. See [Provider Key Stats](#provider-key-stats). |
| A vendor refuses a provider key. | The gateway uses another key. If no key is left, it answers 502 or relays the refusal. See [Provider keys](#provider-keys). |

### Lost store

There is no separate repair job. The hashes are on the box, so a lost store also loses the hashes. The next projection run reads this as a box with no key hash and rebuilds everything for it.

A lost disk also loses data that Grove cannot push again. See [Store backup](#store-backup).

### Failed usage pull

A failed usage pull loses nothing. The box sends every pair again that Grove did not acknowledge.

If Grove cannot record the answer of a store at all, Grove rolls back, the row of that gateway fails, and Grove acknowledges nothing. Thus the box sends the usage again.

A failed acknowledgement also loses nothing. The box sends the usage again, and Grove does not insert a record that it already holds for that drain id, key and UTC day.

### Usage that Grove cannot record

One team whose usage fails holds back only that team. Grove records each team that a usage pull touches in its own savepoint.

Grove cannot record the share of a team in these cases:

- The pricing id is unknown.
- This Grove does not know a priced counter, because the gateway is newer.
- There is a bug.

Then Grove does this:

1. It rolls back that team alone.
2. It does not acknowledge the usage of that team. Thus the gateway keeps the usage and sends it again with every usage pull.
3. It acknowledges the usage of every other team.
4. It logs one open Stuck Usage row per team and store. The row holds the keys, the first and last failure, the attempts, the last error and the payload.

Each failing usage pull updates the row. The usage pull that records the usage resolves the row. **Pull Now** on the row pulls only that team.

Until then the usage is only on the gateway, so a Redis flush loses it. Log Settings clears a resolved row 90 days after it was resolved. See [Log retention](#log-retention).

A dead line that Grove cannot read is a different case. Grove keeps the line in a Stuck Usage row of its own (`dead_line`) and acknowledges it, so that row is the only copy. **Mark Resolved** closes such a row.

## Constraints

Sort the records before you hash them:

- Each builder sorts its records by an immutable unique id before it hashes them. The ids are the `key_hash` of a key, the name of a team or a group, and the `deployment` of a route row.
- The same database state must serialize to the same bytes, whatever order the query returns. If it does not, Grove pushes to the fleet again because of row order.
- The order means nothing on the wire. It exists only for the hash.

Other rules, with the section that holds the detail:

- Only the projection run and the manual paths push. Other code only writes state. See [Projection run](#projection-run) and [Manual pushes](#manual-pushes).
- When a tool gets a price, remove it in 2 places. See [Denied tools](#denied-tools).
- Before you add a vendor or a model, go through the checklist. See [Content of the file](#content-of-the-file).
