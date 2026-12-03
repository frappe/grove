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

## Source of truth

Grove is the source of truth. A box holds a copy of the state that Grove pushes, and the box never edits that copy. The only data that a gateway creates is usage counters. For this reason the Redis of a gateway runs AOF with `appendfsync everysec`, and a crash loses at most 1 second of counts. Grove can push everything else again. Thus Grove never reads state back from a box to decide what is true.

## Two planes

| Box | Grove pushes | Holds tenant state |
|---|---|---|
| Gateway Server | Groups, keys, the global route table. | Yes |
| Ingress Server | One thing: the replica table for the boxes in its own Network. | No |

### Gateway Store

The Redis of a gateway is the Gateway Store of its Network. Setup puts a new gateway on the Active store of the Network, and every deploy keeps it there. `Gateway Server.gateway_store` records the store.

Gateways on one store share `inflight:<engine>`. Thus a standalone box that all of them dial directly has one cap across the gateways, not one cap per gateway. The gateways share everything else in the store too. If a store is dead, its gateways fail closed. Gateways on different stores still count separately.

### Maintenance

Maintenance is a `config.json` key. During maintenance a gateway answers new requests with 503 and lets the running requests finish. `GET /grove-admin/in-flight` counts the running requests. Use maintenance for the connection drain of a gateway before something restarts it.

### Separation of the planes

A flag does not enforce the split. The state that each box gets enforces it. The Ingress Server doctype has no tenant fields. In ingress mode, pathway mounts no endpoint that accepts tenant state.

A box behind an ingress contributes a route row that names the ingress. The row never names the address of the box. Thus the replica topology stays inside its VPC. Several deployments behind one ingress become one row.

The `capacity` on that row is the sum of the capacities of its replicas. The value is advisory: the gateway reads it only to choose between ingresses. The ingress applies the exact gate for each replica. For this reason 2 gateways cannot together overload one replica.

## State push

### Admin API

pathway serves an admin API at `<box>/grove-admin/{state,state-hash,usage}`. Each request must carry the token in the `X-Grove-Admin-Token` header.

A push carries desired state:

- `POST state` carries any subset of the 4 sections: groups, teams, keys, routes.
- A section that Grove sends is whole. pathway deletes each record that the section does not name.
- Each section has a hash. pathway stores the hashes in `grove:state_hash` and returns them from `GET state-hash`.

### Hash gate

The projection run pushes only the sections whose hash the box does not hold. A box with a wiped Redis holds no hashes, so the next projection run pushes everything again. This is the repair path. See [Lost store](#lost-store).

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

`teams` and `keys` are each split into 256 buckets (`pathway.snapshot.bucket_of`). Grove hashes each bucket independently. Thus one new key causes a push of one bucket, not of all keys.

Grove compares each hash separately. Thus the cost on the wire follows what changed, not the size of the fleet.

```
        desired (computed)      held (grove:state_hash)
        groups   aa11…          groups   aa11…     same → skip
        routes   bb22…          routes   bb22…     same → skip
        keys:3f  7d90…          keys:3f  9f3a…     DIFFERS → ship bucket 3f only
        keys:ef  dd44…          keys:ef  dd44…     same → skip

  minted key hashes into ONE bucket → one ~25 KB push, not the population.
  wiped Redis → held column empty → every row differs → full re-push next tick.
```

Each builder sorts its records before it hashes them. See [Constraints](#constraints).

## Redis keys

| Redis key | Written by | Holds |
|---|---|---|
| `key:<sha256(secret)>` | State push (keys) and pathway | The whole policy of one key, and its spend of this month. See [Key record](#key-record). |
| `team:<Grove Team>` | State push (teams) | What belongs to the team: its settings and its rate limit rows. See [Team record](#team-record). |
| `model_group:<name>` | State push (groups) | The model grant for everyone in the group. |
| `deploy:<model>` | State push (routes) | Every placement of one model. |
| `grove:state_hash` | State push | The hashes of what the box holds, per section and bucket. |
| `usage:<prefix>:<YYYY-MM-DD>` | pathway | The live counters of one key for one UTC day. See [Usage buckets](#usage-buckets). |
| `drained:<drain>:<prefix>:<day>`, `drain:unacked` | The usage drain of pathway, or a key push that moves the key to another team | One day bucket of a key, set aside under a drain id. See [Drained buckets](#drained-buckets). |
| `sticky:<session>` | pathway | The engine that a session maps to, for prefix-cache reuse. |
| `inflight:<engine>` | pathway | What runs at this moment. |
| `health:<target>` | pathway | The consecutive failures behind passive ejection. The TTL is 60 seconds. |

### Key record

`key:<sha256(secret)>` holds the whole policy of one key. The state push writes these fields:

- `team`
- `group`: a comma list. It holds the groups of the key's team that are in the key's geography, and the key's own groups.
- `allow` and `deny`: the rows of the key's team that reach the key's geography. A self-hosted model is a model that Grove's own engines serve. It reaches every geography.
- `geography`
- `budget`: the cap of the key.
- `budget_window`

pathway writes one field of its own: `spent:<YYYY-MM>`, the spend of this month.

### Team record

`team:<Grove Team>` holds what belongs to the team. pathway reads it beside each key of the team. It has these fields:

- `limited`
- `log_payloads`
- `cap_message`
- `limits` or `key_limits`: the rate limit rows of the team.

Grove takes the rate limit rows from the first source that exists:

1. The Tier of the team.
2. The default tier.
3. The defaults.

Grove then lays the team's own rows over these rows. A row with the value 0 means no limit for that row.

The rows go out as `limits` or as `key_limits`. The **Limits Count Per** field of the team's Tier selects which one. Each scope has its own table of rows.

| Field | How pathway counts |
|---|---|
| `limits` | Per model, for the team as a whole. |
| `key_limits` | Under each key of the team on its own, with every model together. These rows name no model. |

### Usage buckets

`usage:<prefix>:<YYYY-MM-DD>` holds the live counters of one key for one UTC day on which pathway served the key. This day is the `day` that the Usage Record of the key carries.

| Field | Use |
|---|---|
| `p:<pricing>:<counter>` and `p:<pricing>:cost` | The usage pull records and bills these fields. |
| `m:<metric>:<model>` | These fields belong to the gateway. The usage pull does not read them. |

### Drained buckets

`drained:<drain>:<prefix>:<day>` holds one day bucket of a key, set aside under a drain id. Two things write it:

- The usage drain of pathway.
- A key push that moves the key to another team. The push stamps the bucket that it sets aside with `team`, the team that was charged. Grove records the usage under that team.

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
| Everything on the wire: routes, grants, usage buckets, `available_models` | The key |

A grant row names a doc. The doc of a vendor reaches the id for the team's keys in the geography of that doc. A self-hosted doc reaches the id for every key. Availability is by geography.

### Modalities

The Model has 2 multi-select fields: **Input Modalities** and **Output Modalities**. Each field is a list of `Modality` records. Each `Modality` record is marked as an input, an output, or both. The catalog seeds `Text`, `Image`, `Video`, `File` and `Embeddings`. It does not seed `Audio` or `Transcription`.

| Direction | `Modality` records |
|---|---|
| Input | `Text`, `Image`, `Audio`, `Video`, `File` |
| Output | `Text`, `Image`, `Embeddings`, `Transcription` |

`Transcription` is the transcript of a speech-to-text model.

The name of a record starts with a capital letter, whatever the operator typed. The gateway, the engine and `available_models` get the name in lowercase (`text`). A blank list means `Text`.

Each row of `deploy:<key>` carries both lists as `input_modalities` and `output_modalities`. The gateway reads the outputs to find the surfaces that the model answers on. The gateway only carries the inputs.

| Output | Surface |
|---|---|
| `text` | Chat |
| `embeddings` | `/v1/embeddings` |
| `transcription` | `/v1/audio` |

`available_models` returns these values for each model:

- The 2 modality lists.
- The `display_name` of the Model ID, for a dashboard to show. If it is blank, the value is the id.
- The `provider_display_name` of the provider, for a dashboard to show. If it is blank, the value is the name.
- `zero_data_retention`: whether the provider keeps nothing of a request. The Self Hosted provider always keeps nothing.

Grove starts an engine with these flags:

- `--language-model-only`, if the model takes text and gives text.
- `--runner pooling` (a pooling model), if the model gives `embeddings`.

The embedding model of a vendor answers only on `/openai`. Grove prices it only on `prompt_tokens`, because that is the only counter that its usage carries.

## Vendor routes

### Provider row

The provider is more than a prefix of the model id. If a `Model Provider` has a **Base URL** and a key, its published models route directly to that vendor. The route is a `kind: "provider"` row that names the provider as the placement. The row has no deployment, no pod, and no capacity of Grove to divide.

The row carries these values:

- `credentials`: the enabled `Model Provider Key` documents of the record that are used for API calls, as `[{id, secret}]`. The id is the name of the key. The oldest key is first.
- The **Key Selection** of the record (`round_robin`).
- `internal_key`: blank on a provider row. It is the single-key form, and only an engine row uses it.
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

The gateway uses the keys in turn. It has one cursor per vendor across all models of the vendor. Thus requests draw evenly on the limits that the keys share.

| Vendor answer | Gateway action |
|---|---|
| 429 | It uses the next key. It tries each key once, then goes around the keys one more time. |
| 401, 402 or 403 | It skips that key for the rest of the request. |

An exhausted account that the vendor reports under a 400 or a 429 counts as a 402. Examples are the "credit balance" message of Anthropic and `insufficient_quota` of OpenAI.

The gateway answers a 401, 402 or 403 refusal with its own 502 `upstream unavailable`. The client gets neither the words of the vendor nor which refusal it was. Both go to the error log of the gateway.

### Provider key counters

The gateway counts what each key answered in these counters: `requests`, `ok`, `rate_limited`, `unauthorized`, `unpaid`, `forbidden`, `rejected`, `failed`, `last_used`, `last_rate_limited`.

- `rejected` is `unauthorized`, `unpaid` and `forbidden` together.
- `failed` counts a 5xx, no status at all, or a good answer that the vendor started and did not finish.
- If the client leaves before the vendor answers, the gateway counts the hop nowhere. The access line has it.
- If the client leaves in the middle of an answer, the gateway counts the hop as that answer.

### Provider Key Stats

Every 6 hours `grove.pathway.key_stats.pull_all` reads the counters from every store into Provider Key Stats. It writes one row per key per store. The row holds what the key answered since the previous pull, in one `stats` JSON field. The `last_*` seconds are stored as site time. A key that the store did not dial leaves no row.

The gateway clears the counters when it answers the pull. Thus a pull that Grove does not record loses those 6 hours of counters. Grove keeps the rows for 60 days.

### Fetch Models

**Fetch Models** adds the models of a vendor as unpublished Models:

1. Grove asks `/v1/models` of the vendor on one front. If the OpenAI front is set, Grove asks it with a Bearer token. If not, Grove asks the Anthropic front with `x-api-key` and the version header, and pages with `after_id`.
2. The dialog hides the models that the record already holds.
3. The operator ticks models. For each ticked model, the dialog asks for the Grove id, which is a Model ID. The field is prefilled with the slug of the vendor. The operator picks a Model ID of the site, or types a new one, which Grove creates.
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

The file is written by hand. It is not a dump of a site. It holds:

- The counter table.
- The `Modality` records.
- The geography `Main`.
- The vendors that Grove sells, at the list prices of the vendors (2026-10-03, and 2026-12-02 for Morph).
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

A provider entry carries its `display_name` and its `extra_headers` rows. A model entry carries the `display_name` of its Model ID. This value fills a blank `display_name` and never overwrites what an operator set.

Before you add a vendor or a model, go through [`docs/provider_onboarding_checklist.md`](../docs/provider_onboarding_checklist.md).

### Seed

`seed.insert_missing()` runs after install and after every migrate. It inserts only what the site does not have:

| Record | Inserted when |
|---|---|
| Usage Counter, `Modality` | The site has no doc with that name. |
| Geography, cloud account, region, model | The site has no doc with that name. The cloud account has no key, and the operator fills it. |
| Provider | The site has no record with that name in any geography. |
| `Denied Tool` pair | The site does not have the pair. |
| Tier | The site has no tier with that name. `insert_tier` runs after the models, so that it can check the model key of a row. |
| **Default Tier** in Grove Settings | The field is blank. |

The seed never deletes and never updates. What a site holds belongs to the operator.

### Denied tools in the catalog

`denied_tools` lists what a vendor bills outside the token counts, and only that:

| Vendor | Listed |
|---|---|
| Anthropic | Web search ($10 per 1,000 searches) and code execution (container hours). |
| OpenAI | `web_search_options`, and the priced hosted tools of the Responses API: web search, file search, code interpreter, image generation. |
| DeepSeek, Baseten | The 2 web search types. |

A server tool that is priced in tokens alone is not listed, and the gateway lets it through. Examples are the web fetch, tool search and MCP connector of Anthropic, and the `mcp` of OpenAI. A tool that the client runs also goes through.

DeepSeek and Baseten carry the 2 web search types for these reasons:

- The Anthropic front of DeepSeek runs web search. A probe on 2026-10-09 got `server_tool_use` blocks back. The price list of DeepSeek names no rate for it.
- Baseten charges for its tools.

[Denied tools](#denied-tools) says what the gateway does with the list.

### Seeded geographies

The seed inserts a geography with `endpoint` and `fleet_zone` blank, for the operator to fill. The geography is the default only if the site has no default. Until the operator fills the fields, a box in the geography serves port 80 without encryption. `api.keys.provision_key` refuses the geography until then.

### Seeded model groups

If the site has no doc with the name of a model group, the seed inserts the group. The group gets the models that the file lists for it, by key. It is in the geography where those models were inserted. It is the default group of that geography only if the geography has none.

The file has one group, `catalog`, which grants every model in the file. A model that you add to the file later does not join a group that the site already holds.

### Pricing from the catalog

The operator loads pricing for each model by hand. **Load Pricing** on the Model form (`Model.load_pricing`) inserts the rates of the catalog as a Disabled `Model Pricing`. The button shows while the catalog prices the model and no pricing names the model. The operator decides when to enable the pricing and when to publish the model.

### Export

Run `bench --site <site> execute grove.catalog.export.write` to rewrite the file from the site. The file then holds:

- Every provider once, with no API key. The geography of a vendor is set to `Main`.
- Every denied tool.
- Vendor models only, each with the rows of its Enabled pricing.
- The one geography `Main`.
- The type of every cloud account, with no key.
- Every region.
- Every tier, with its spend limit and rows.
- Every model group, with the exported models that it grants. A group has no `is_default` and no geography.

## Layout

| File or folder | Owns |
|---|---|
| `pathway/run.py` | `Target` and `SyncRun`, which every run shares. Every path that reaches a box goes through this file. See [Sync runs](#sync-runs). |
| `pathway/projection.py` | `Projection`: every push to every box. If a push left no Pathway Sync row, the push did not happen. |
| `pathway/usage.py` | `Usage` reads the usage drain of each store and writes one Usage Record per key, per usage drain and per UTC day. See [Usage pull](#usage-pull). |
| `billing/` | Its own Frappe module: usage counters, sell prices, monthly caps, usage records, the Revenue report and the Vendor Reconciliation report. See [`billing/README.md`](billing/README.md). |
| `infrastructure/` | Its own Frappe module: machines, servers, networks, geographies, and what builds and changes a box (provider clients, plays, certificates, datum tokens, resizes). See [`infrastructure/README.md`](infrastructure/README.md). |
| `catalog/` | What a site starts with. See [The catalog (`catalog/`)](#the-catalog-catalog). |
| `pathway/snapshot.py` | The desired state that Grove pushes to a box, and the hash gate that decides which sections go. |
| `pathway/routes.py` | The `deploy:<model>` tables. A gateway gets the table of its Geography. An ingress gets the table of the boxes that it owns. |
| `access.py` | The models that a team can call, as the CSV that each grant record carries. |
| `serving/` | One class per engine kind: what starts the engine, what environment it needs, and what proves that it serves. See [`serving/README.md`](serving/README.md). |
| `naming.py` | The name of a Machine and its `short_name`. See [Machine names](#machine-names). |
| `monitoring.py` | The scrape targets that a Monitoring Agent pulls. |
| `log_relay.py` | The stream of an engine log onto an open form. |
| `failure.py` | `@reports_failure`: a long job that dies marks its doc Broken and says why. |
| `api/` | The whitelisted endpoints that the control clients (Central, Press) call. See [Control client API](#control-client-api). |
| `auth.py` | `hook` keeps every signed-in caller that is not an operator inside `/api/method/grove.api.`. See [Site access](#site-access). |
| `grove/page/usage/` | The Usage page (`/app/usage`, System Manager). See [Usage page](#usage-page). |
| `utils.py` | Slugs, paths. |

### Machine names

`naming.py` gives a Machine the name `<prefix><n>-<region>.<geography zone>`, for example `gw2-ap-south-1.local.frappe.dev`. The server doc of the Machine takes the same name.

The name has no domain in 2 cases:

- The geography of the box has no zone.
- The box got its name before names had a zone.

The `short_name` of a Machine is the first label of its name. It is the DNS label under the zone. It is also the request-id and the agent id.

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

What belongs to one client only is not code in Grove. Examples are the trial policy of Press and the pool of pre-minted trial keys of Central. The client sends it with each mint: the title, the cap, the expiry, and whether the expiry counts from first use.

`keys.transfer_key` gives the key of a trial to the team that converted. For what moves, see [Transfer](grove/doctype/README.md#transfer) in `grove/doctype/README.md`.

### Site access

`hook` in `auth.py` is an `auth_hooks` entry. Only an operator has full access to the site.

| Caller | Access |
|---|---|
| An operator (System Manager) | The whole site. |
| Every other signed-in caller: a control client, or a user with any other role or no role | Only the paths under `/api/method/grove.api.`. Grove refuses every other path. |
| A guest | Frappe decides. Frappe serves a guest only what is whitelisted for guests. |

The reason for the hook is that Frappe lets any signed-in user call everything that is whitelisted. The hook keeps these for operators: the whitelisted methods of Grove itself, `/api/resource`, `frappe.client`, Desk buttons and pages.

The control role has write permission on `Grove Team` and `Grove API Key` so that the endpoints run under permission checks. A field that belongs to the operator (`suspended_at_grove`) stays out of the reach of a client.

Grove whitelists these calls for guests: `control.create_control_client` (enrollment), `teams.team_webhook` (it checks its own HMAC signature), and `monitoring.targets` (it checks its own token). A test fixes this list.

### Usage page

The Usage page is at `/app/usage` and needs the System Manager role. It shows:

- The usage of the whole fleet by team, key and model over a window.
- Each team against its tier.
- Each key against its cap. The figure is the spend of this UTC month. For a key of a Total team, it is the spend since the mint, as far back as the Usage Records go.
- The last sync of each kind.
- What waits for a person: Stuck Usage, Cost Discrepancy, pending Gateway Spend Adjustment.
- The counters of every vendor key, under their requests per UTC day of the pull. The requests are stacked by outcome, key or provider.

The page reads all of this from `money_rows`, `key_rows`, `month_spent_by` and the log doctypes. Only **Gateway check** dials the boxes (`usage.peek_team`), and only when the operator clicks the button.

The page is a Frappe UI page. `usage.vue` is beside `usage.json`. `bench build` builds it into the `page-island` dist of the framework. Run `yarn install --cwd apps/frappe/ui/vite/island/toolchain` once per bench.

The pickers of the page are frappe-ui Selects that use one `filter_options` read. They are not Links that search. The Combobox of frappe-ui closes when an option gets focus inside a shadow root, because the `ComboboxInput` of reka-ui reads `document.activeElement`. Thus a Link never takes a selection there until reka-ui reads the root node. The reads are in `usage.py`.

The Grove Team form and the Grove API Key form link to the page with a filter.

## Operation

### Scheduled jobs

`hooks.py` schedules these jobs:

| When | Job | Note |
|---|---|---|
| `*/1` | `pathway.projection.sync_projection` | Pushes to each box the state that the box does not hold. See [Projection run](#projection-run). |
| `*/1` | `datum.push_roster` | Posts one roster sample per Machine to datum. See [Roster](playbooks/README.md#roster). |
| `*/5` | `cloud_provider.reconcile.sync_all` | The provider owns whether a pod is up. This job corrects the drift. |
| `0 */6` | `pathway.key_stats.pull_all` | Writes one Provider Key Stats row per key per store. See [Provider Key Stats](#provider-key-stats). |
| hourly | `pathway.usage.pull_all` | Reads the usage drain of each store, records it and bills it. See [Usage pull](#usage-pull). |
| `*/5` | `gateway_store.backup_all` | Takes one snapshot of each Active store into a backup bucket. See [Store backup](#store-backup). |
| hourly | `grove_api_key.revoke_expired` | Revokes every live key that is past its `expires_at`. See [Key expiry](#key-expiry). |
| hourly | `tls.renew_fleet_certificate`, `cloud_provider.schedule.run_due_pods` | The renewal runs certbot only when certbot says that the certificate is due. It pushes only when the certificate changed. |
| hourly | `datum.refresh_tokens` | Mints the datum token of a box again before the token expires. See [Datum token refresh](#datum-token-refresh). |

### Projection run

`pathway.projection.sync_projection` runs every minute. A stamp bounds its work, and the hashes gate what it sends:

1. It reads the hashes of every box.
2. It rebuilds only the team buckets and key buckets that a save moved since the `last_synced_at` of the stores. See [Sync stamp](#sync-stamp).
3. It pushes to each box only what the box does not hold. See [Hash gate](#hash-gate).
4. It sends each store the spend adjustments that the store is owed. These are the Pending `Gateway Spend Adjustment` rows.

If the fleet is in sync, the run logs nothing and builds no key record.

Apart from the [manual paths](#manual-pushes), nothing else pushes. A doctype hook, a provision and a pod lifecycle only write state. The projection run carries that state to the boxes within 1 minute.

### Sync stamp

Each Gateway Store, each gateway that is not yet on a store, and each Ingress Server carries `last_synced_at`. The stamp is the read time of the last projection run in which the box took a push or already held the state. A stale stamp means that the box is unreachable or rejects pushes. The failed Pathway Sync rows say why.

### Store writers

A projection run and a usage pull reach a store through its writers:

- A gateway that is not yet on a store: the run dials it directly.
- A Gateway Store: the run dials the gateways marked **Gateway Store Writer**. It tries them in name order until one succeeds. Every failed attempt still writes its row.
- The other gateways on the store: the run never pushes to them. They read what the writer wrote.

If a store has Active gateways and no Active writer, the run writes a failed row that names the store. Grove does not hand the writer role to another gateway automatically. Grove marks the first gateway that is set up on a store, or moved onto it, as a writer.

### Usage pull

`pathway.usage.pull_all` runs every hour. `Usage` in `pathway/usage.py` does the work:

1. It reads the usage drain of each store once, through the first writer of the store that answers. For a pull of one team, it reads only the keys of that team.
2. It writes one Usage Record per key, per usage drain and per UTC day, and bills it.
3. It acknowledges the usage that it recorded.

Grove selects the team for each usage hash in this order:

1. The team that the box stamped on the hash (`team`). This is the team that the record of the key named when pathway counted the requests. Thus a key that moves to a different team leaves its earlier usage with the team that was charged.
2. If the hash has no stamp, the team of the key.

If Grove does not hold the key, Grove acknowledges the hash and does not record it.

`reconcile.py` records each team that the usage pull touches:

- Grove prices the records.
- Grove audits the charge of the gateway.
- Grove forgets the figures of the team.

You can also start a usage pull by hand:

- **Pull Usage** on a Gateway Server.
- **Pull Now** on a Stuck Usage row.
- `api.usage.pull_usage(team)`, for one team. It answers the `figures` of the team afresh.

`api.usage.pull_usage` is limited to 5 pulls per hour per team (`PULLS_PER_HOUR`). Grove counts the pulls in the site cache. The other paths are not limited.

For failures, see [Failed usage pull](#failed-usage-pull) and [Usage that Grove cannot record](#usage-that-grove-cannot-record).

### Store backup

`gateway_store.backup_all` runs every 5 minutes. It takes one `redis-cli --rdb` snapshot of each Active store, over SSH. The snapshot goes into the backup bucket of the store's Geography (**Store Backups** tab) under `gateway-store/<store>/<utc stamp>.rdb`. The **Last Backup Key** of the doc points at the snapshot.

Nothing loads a snapshot back yet. The restore is to be redrafted. Thus a lost disk still loses the usage since the last usage pull and the spend counter of every key.

The job skips a Geography that has no backup bucket. Use a bucket lifecycle rule to prune old snapshots.

### Key expiry

`grove_api_key.revoke_expired` runs every hour. It revokes every live key that is past its `expires_at`. The expiry rule counts from the mint. If the key was minted to expire from first use, the rule counts from its first usage record. The next projection run prunes the key from the boxes.

### Datum token refresh

`datum.refresh_tokens` runs every hour. It runs `vector.yml` again on every Active Gateway Server, Gateway Store and Ingress Server that meets both conditions:

- The box has `is_vector_setup`.
- Its `datum_token_expires_at` is within 1 day. This field holds the `expires_in` that Central gave at the mint. A blank value means that the expiry is unknown.

Thus Grove mints the datum token again before it expires. Vector pushes with this token. Central signs the token, and it cannot be revoked. The refresh is one job per box.

### Manual pushes

These are the only manual paths:

- **Full Sync** on a Gateway Server.
- **Sync Replicas** on an Ingress Server.
- **Force Sync All** on the Pathway Sync list.

### Pause switches

Grove Settings has 2 switches (`SyncRun.pause_field`):

| Switch | Stops |
|---|---|
| **Pause Projection** | The scheduled push. |
| **Pause Usage Pull** | The hourly usage pull and the 6-hourly key stats read. |

**Start Maintenance** on a Gateway Server or an Ingress Server offers to tick **Pause Projection**. **End Maintenance** offers to untick it. The manual paths still work while a switch is on.

### Sync runs

`pathway/run.py` holds what every run shares:

- `Target` is the admin API of one box.
- `SyncRun` is one run. It takes the lock, dials the boxes in turn, and records the rows in the order asked.

A run dials one box at a time. It dials the writers of a store in turn. A run (`SyncRun`) has these steps:

1. It resolves its units (`units()`, `Target.resolve`).
2. It dials each unit (`work()`: `Target.dial`, `in_turn`).
3. It records the answer of a unit at the moment the answer arrives (`settle()`).

Runs of one sync type serialize on one MariaDB advisory lock (`Pathway Sync.acquire_lock`). Thus a slow run cannot write stale state after a newer run of that type.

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
| A vendor refuses a provider key. | The gateway uses another key or answers 502. See [Provider keys](#provider-keys). |

### Lost store

There is no separate repair job. The hashes are on the box, so a lost store also loses the hashes. The next projection run reads this as a box with no key hash and rebuilds everything for it.

A lost disk also loses data that Grove cannot push again. See [Store backup](#store-backup).

### Failed usage pull

A failed usage pull loses nothing. The box sends every pair again that Grove did not acknowledge.

If Grove cannot record a usage drain, the row of that usage drain fails and Grove acknowledges nothing. Thus the box sends the usage drain again.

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

Until then the usage is only on the gateway, so a Redis flush loses it. Log Settings clears resolved rows after 90 days.

## Constraints

Sort the records before you hash them:

- Each builder sorts its records by an immutable unique id before it hashes them. The ids are `key_hash`, the doc name, and the deployment id.
- The same database state must serialize to the same bytes, whatever order the query returns. If it does not, Grove pushes to the fleet again because of row order.
- The order means nothing on the wire. It exists only for the hash.

Other rules, with the section that holds the detail:

- Only the projection run and the manual paths push. Other code only writes state. See [Projection run](#projection-run) and [Manual pushes](#manual-pushes).
- When a tool gets a price, remove it in 2 places. See [Denied tools](#denied-tools).
- Before you add a vendor or a model, go through the checklist. See [Content of the file](#content-of-the-file).
