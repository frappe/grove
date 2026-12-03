# grove/grove/doctype: serving, tenancy and log doctypes

## Purpose

This directory holds about thirty doctypes in three families: serving, tenancy and logs. For each doctype, this file says which state the doctype owns. Grove's rule is that each piece of state has exactly one owner, and everything else derives from it.

Two other modules hold the remaining doctypes:

- [`billing/`](../../billing/README.md) holds what a call cost: counters, prices, caps and usage records.
- [`infrastructure/`](../../infrastructure/README.md) holds a box and what it stands on: machines, servers, networks, geographies, and the plays and resizes that run on them.

Main sections:

- [Serving doctypes](#serving-doctypes): what answers a request.
- [Tenancy doctypes](#tenancy-doctypes): who can call what.
- [Log doctypes](#log-doctypes): what happened, and to which box.
- [Migration patches](#migration-patches): the patches that this file names.
- [Constraints](#constraints): the conventions that all these doctypes follow.

## Serving doctypes

These doctypes own what answers a request.

| Doctype | Owns |
|---|---|
| `Model` | A model as one Model Provider record serves it. [Details](#model) |
| `Model ID` | One model id, such as `deepseek-v4.1-flash`. There is one record per id, whoever serves it. [Details](#model-id) |
| `Denied Tool` | One tool that the gateway refuses to send to a vendor. [Details](#denied-tool) |
| `Modality` | One kind of input or output of a model, such as `Text`, `Image` or `Embeddings`. The catalog seeds the records. |
| `Model Modality Row` | One `Modality` in the **Input Modalities** or **Output Modalities** of a Model (child). |
| `Compile Cache` | One torch.compile cache in the weights bucket: one row per image digest, GPU, tensor parallel size and model. If you delete a row, Grove deletes its S3 prefix. |
| `Model Provider Key` | One credential of a vendor, linked to one Model Provider record. [Details](#model-provider-key) |
| `Model Provider Header` | One header that the gateway adds to every request to the fronts of the parent record (child of Model Provider). [Details](#model-provider-header) |
| `Provider Key Stats` | What one key answered on one store since the pull before. [Details](#provider-key-stats) |
| `Model Provider` | Who serves a model: the Self Hosted provider or a vendor. [Details](#model-provider) |
| `Model Deployment` | The logical service: one Model on one hardware shape. [Details](#model-deployment) |
| `Model Replica` | One replica of a Model Deployment: which box, which cards, which port. [Details](#model-replica) |
| `Model Replica GPU` | The GPUs that the replica was given (child). They set `--tensor-parallel-size` and the CUDA pinning in the run script. This row is not the claim. |
| `Pod` | A standalone RunPod vLLM instance. [Details](#pod) |
| `Pod Env` / `Pod Port` | The environment of that pod and its port pool (children). |
| `Engine Image` | The container image that an engine is spawned from, and what only the image knows. [Details](#engine-image) |
| `Engine Image Provider` | A registry and the credentials to pull from it. One record per registry. |

### Model

A Model is one model as one Model Provider record serves it.

Identity:

- The doc name is a hash.
- **Model Key** is `<provider name>/<model id>`. It is what a caller sends, the route key and the usage bucket.
- Grove sets the Model Key from the Model ID that is linked at creation. After that the key is frozen.
- A Link to a Model always means the doc. The key means the id.
- Every doctype that links a Model carries the key as a fetched column: pricing, deployment, replica, pod, grant row and discrepancy.

Provider:

- **Provider** links one Model Provider record.
- A vendor with one record per Geography has one Model doc per record, all under one key. Each doc has its own Upstream Model ID and its own Model Pricing. A Model is unique on provider + model id.
- **Geography** is fetched from the record. Thus you can tell two docs of one key apart in a list and in a link picker.
- Grove reads the name of the provider from the record and never stores it on the Model.
- The save refuses a link to a record whose name is not the prefix of the key. Thus the link can move only between records of the same name.

Weights:

- A Model under the Self Hosted provider names an HF repo. An engine serves that repo under the key, and the S3 mirror is filled from it.
- A Model that a vendor serves names no repo, because there is no engine to start.

Publishing:

- `published` is the serving gate. The gateways hold a route only while it is set. It is not an access gate.
- An operator ticks it by hand. Nothing publishes a model on its own.
- The save refuses a model with no Enabled Model Pricing.
- The save also refuses a model that nothing serves. A live deployment, a running pod, or a front on its own provider record serves a model.
- Grove unpublishes a model that nothing serves any more.

See also the [publishing rule](../../billing/README.md#publishing-rule) in `billing/`.

**Load Pricing** inserts the rates that `catalog/catalog.json` holds for the key, as a Disabled Model Pricing. The button works only while no Model Pricing names the doc.

### Model ID

A Model ID is one model id, for example `deepseek-v4.1-flash` or `claude-sonnet-5-5`. It is the part of a Model Key that follows the prefix of the provider. There is one record per id, whoever serves it.

- The name is the id. Grove slugifies it one time, at insert. For example, `Claude Sonnet 4.5` becomes `claude-sonnet-4.5`. The name has no slash.
- **Display Name** (for example `DeepSeek V4.1 Flash`) is what the dashboard of a customer shows for the model. `api.catalog.available_models` sends it as `display_name`. If it is blank, the endpoint sends the id.
- This record is the place for data that belongs to the model and not to one provider.
- Every Model links one Model ID (`model_id`). Thus a Model cannot name an id that the site has no record of.
- `ensure_model_id` makes the record, and fills a blank Display Name from the catalog. Its callers are the catalog, a pick in **Fetch Models**, and the `create_model_ids` patch.

### Denied Tool

A Denied Tool is one tool that a vendor runs on its own side and bills outside the token counts. The gateway refuses to send such a tool to the vendor.

- A row holds a `tools[].type` (for example `web_search_20250305`) or a top-level request field (for example `web_search_options`). It also holds the **Provider Name** of the vendor.
- The name of the row is that pair.
- The rows go on every provider route row of the vendor, as `denied_tools`. The gateway answers 400 to a request that names one, before the dial.
- The row is keyed by the Provider Name, not by a Model Provider link. The list belongs to the vendor, and a vendor has one record per Geography.
- When the tool is priced, delete the row and also remove it from `catalog/catalog.json`. If you do not, the next migrate seeds it back.

### Model Provider Key

A Model Provider Key is one credential of a vendor. It is a document of its own, linked to one **Model Provider** record.

- The link is set one time. The form of the record lists its keys under Connections.
- The secret is set one time too. The name of the key is the id that the gateway picks, rotates and counts under. Thus a rotated secret is a new key, and the old key is disabled.
- The secret itself is never named anywhere.
- Frappe's own set-once check guards the secret. The check compares the masked values, so it does not catch a new secret of the same length.
- **Title** is mandatory, and there is one per provider (a unique index). The usage page and every link to the key show it.
- No role can delete a key, because its stats link it. The doctype grants no delete.
- **Disabled** retires a key. A disabled key is used for nothing: Grove pushes it to no gateway and reads no billing with it.

**Used For** says the job of the key:

| Value | Job |
|---|---|
| `API Calls` | Grove pushes the key to the gateways. |
| `Billing` | Grove holds the key for the billing API of the vendor only, and pushes it to no gateway. This is an admin key that cannot serve a request. |
| `API Calls and Billing` | One secret that does both. |

`ModelProvider.gateway_keys` and `.billing_keys` are the two readers.

### Model Provider Header

A Model Provider Header is one header that the gateway adds to every request to the fronts of the parent record. It is a child of Model Provider.

- The row holds `header` and `value`. The gateway sends them as they are.
- A header name is an RFC 7230 token, and it is listed one time. A value is one line.
- Grove refuses `Authorization` and `x-api-key`. The credential comes from the keys, and the gateway sets it after these headers.
- The rows go on every provider route row of the record, as `headers`.

### Provider Key Stats

A Provider Key Stats row holds what one key answered on one store since the pull before.

- The 6-hourly pull writes the row, and nothing updates it.
- The answers are in `stats`. It is indented JSON, shown as code.
- The key is a link (**Model Provider Key**, `key_id`), beside its Model Provider. The store is a link too.
- Grove reads the Title of the key from the key and never copies it to this row.
- The gateway clears its counters when it answers. A store that did not dial the key leaves no row.

### Model Provider

A Model Provider says who serves a model.

Kinds of provider:

- The provider with **Self Hosted** ticked is Grove's own. Grove names the Models with a blank provider under it. Only its models can be deployed.
- Every other provider is a vendor. The gateway dials a vendor through its URL fields.
- A vendor routes when it has a **Base URL** and at least one enabled `Model Provider Key` used for API calls. Then its published models route straight to the vendor, and nothing is deployed for them.

Names:

- **Provider Name** is the namespace in which every model under the provider is named. It is set one time. The doc name is a hash.
- **Provider Name** is a Select. Its options are the vendors that pathway knows (`vendor.known`: anthropic, baseten, deepseek, morph, openai), and `frappe` for Grove's own.
- A gateway refuses a push that names any other vendor. Thus a new vendor ships in pathway first, and is added to the options of the field with it.
- **Display Name** (for example `OpenAI`) is what the dashboard of a customer shows for the provider. `api.catalog.available_models` sends it as `provider_display_name`. If it is blank, the endpoint sends the name.
- The Display Name belongs to the Provider Name. Thus a save writes it on every record of the name, and a new record takes it.

Geographies:

- A vendor has one record per `Geography` that it processes in. All the records have the same Provider Name. Provider Name and Geography are unique together.
- Each gateway dials the record of its own geography. Thus `openai/gpt-5` is one key everywhere. A regional front (eu.api.openai.com) is a second record, not a second provider.
- A model routes in a geography when it has a doc under the record of that geography. The catalog is per record, so a regional upstream id or price belongs to that doc.
- "EU" differs by vendor. OpenAI and Mistral include EEA/CH. Vertex is EU member states only.

Other fields and buttons:

- **Extra Headers** are `Model Provider Header` rows. The gateway adds them to every request to the fronts of this record. Examples are `anthropic-beta` and a header of the vendor's own. The credential and the version header belong to the gateway and win over these rows.
- **Fetch Models** lists the `/v1/models` of the vendor. It asks the OpenAI front first, or else the Anthropic front. It adds the ticked ids as unpublished Models under the record.
- **Zero Data Retention** says that the provider keeps nothing of a request after it is answered. It is the arrangement of a vendor, and an operator ticks it by hand. It is always on for the Self Hosted provider.
- `api.catalog.available_models` carries Zero Data Retention per model. Thus the dashboard of a team shows which providers keep nothing.

### Model Deployment

A Model Deployment is the logical service: one Model on one hardware shape.

- It owns the image, the GPUs per replica, and the tuning that every replica of it runs.
- Its name is `MD-{#####}`, from a counter. Several deployments of one model are normal: a second shape, or a rollout that runs the old and the new side by side.
- The name carries neither the model nor the shape. `gpus_per_replica` is editable and a name is not. A name such as `4xh100` would become wrong the first time someone changed the shape.
- A deployment is deliberately not scoped to a region. `deploy:<model>` is global, so replicas in different regions already stand in for each other. One deployment rolls a model out everywhere.
- `placement_policy` names the sort key by which `find_placement` ranks boxes (`grove/placement/`). It only orders the boxes that can already take the replica. It never admits a box that cannot.

### Model Replica

A Model Replica is one replica of a Model Deployment. It owns which box, which cards and which port.

- Its name is `<model id>-<region>-<server>-<n>`, for example `qwen3-8b-ap-south-1-inf3-00007`.
- At deploy time, it derives its arguments again from the Engine that its deployment builds.
- A `custom` image runs its own entrypoint and does not enforce a key. Thus it is gated at the proxy of the box instead.
- It takes as many cards as its deployment declares. Thus replicas of one deployment are interchangeable, and capacity is plain arithmetic: `replicas x capacity`.

Tuning:

- A replica carries tuning only where it overrides its deployment. A blank field or 0 means that the replica inherits.
- `kv_cache_dtype`, `gpu_memory_utilization`, `max_num_seqs` and `attention_backend` are prefilled. Thus a new replica starts as an explicit override, and an edit of the deployment does not move it.
- To give ownership of such a field back to the deployment, clear the field.

### Pod

A Pod is a standalone RunPod vLLM instance. It is fully self-contained.

- It has its own spawn, sync, restart and terminate.
- It registers its own endpoint with the gateways of the `pod_geography` in Grove Settings. Every pod serves in that one geography. If `pod_geography` is blank, no pod is routed.
- It sends its stored `serve_command`. Thus you must save the Pod before you spawn it again.
- Every lifecycle call leaves a `Pod Activity` row.

`provision_at` and `terminate_at` (**Up From** and **Down From**) are a daily window. The hourly job in `infrastructure/cloud_provider/schedule.py` keeps the pod inside the window:

- While the pod is inside the window and not provisioned, the job spawns it, one time per day.
- While the pod is outside the window and live, the job terminates it.
- A spawn asks the provider again `provision_retries` times. This applies to the create call only.

### Engine Image

An Engine Image is the container image that an engine is spawned from. It also holds what only the image knows:

- Its `engine_kind`.
- For a `custom` image, the warmup request (path + body) that proves that the engine serves.

Both placements read these values. Thus the same image warms up the same way wherever it runs.

## Tenancy doctypes

These doctypes own who can call what.

| Doctype | Owns |
|---|---|
| `Grove Team` | The team of a control client, with its tier, its model access and its limit overrides. [Details](#grove-team) |
| `Tier` | What a team on it can do: a spend limit and rate limits. [Details](#tier) |
| `Model Group` | A named set of models in one Geography. [Details](#model-group) |
| `Grove Model Row` | One model in a grant (child): the Model doc and its fetched `model_key`. [Details](#grove-model-row) |
| `Model Group Row` | One group that a team is in, or that a key is in on top of its team (child). |
| `Key Limit` | One rate limit that a key runs under, with every model together (child). [Details](#key-limit) |
| `Model Limit` | One rate limit on its parent per model (child). [Details](#model-limit) |
| `Grove API Key` | One credential and the whole policy behind it. [Details](#grove-api-key) |
| `Grove Settings` | Single. The settings for the whole fleet. [Details](#grove-settings) |

In this section, a self-hosted model is a Model under the Self Hosted provider.

### Grove Team

A Grove Team is the team of a control client. The client is Central (`TEAM-00520` is the doc name) or Press (`Press Team`). The name of the doc is the id that the client has for the team.

- Every `grove.api` call names the team by that id, and `api.teams.provision_team` upserts by it.
- Grove keeps nothing else about who the team is: no email and no login. Contacts belong to the client.
- A team holds as many keys as it wants.
- Cap and geography stay on the key. See [Grove API Key](#grove-api-key).

#### Tier and rules from Central

- The team owns its `tier` and the rules that Central sets for it. Central sets them through `api.teams.update_team`.
- The next sync from Central overwrites an edit in Desk.
- An operator picks the tier in Desk only when the team is made. After that the field is read-only.
- The [Tier](#tier) names `spend_limit` (USD a month) and the rate limits that the team runs under per model.
- What the keys of the team spent this month, and the live caps, together stay within `spend_limit` (`pricing.committed`).
- The gateway counts the rate limits for the team as a whole, however many keys the team holds.
- A team with a blank tier runs under the default tier in Grove Settings.

A tier change arrives through Central's Frappe Webhook at `api.teams.team_webhook`:

- The endpoint is a guest endpoint.
- `X-Grove-Control-Key` names the control user by its `api_key`. The endpoint checks the HMAC of the body against the `api_secret` of that user.
- The body carries `observed_at`, the time when Central read the value. Grove keeps it as `last_reported_at`.
- A delivery whose `observed_at` is not newer is a retried or reordered delivery. Grove ignores it.
- Grove also ignores a team that it does not know, because AI is off for that team.

#### Suspension

- `suspended` is set when an invoice goes unpaid. Grove pushes it as `limited` on the record of the team, and the gateway then refuses every key of the team.
- While it is set, Grove refuses a mint, a cap change and a revoke from a control client (`api.keys.changes_keys`).
- `api.teams.archive_team` is how a client closes a team. It still revokes every live key (`revoke_keys`) while the team is suspended.
- **Suspend Keys** on the form (`set_suspended_at_grove`) sets `suspended` too. It also sets `suspended_at_grove`, which says that the hold is Grove's.
- Central's sync cannot lift Grove's hold. `validate` keeps `suspended` on while `suspended_at_grove` is ticked.
- **Resume Keys** clears both fields. Central puts its own `suspended` back at its next sync.

#### Key cap window

`key_cap_window` says what the cap of each key of the team counts:

| Value | The cap counts |
|---|---|
| **Monthly** | The spend of this UTC month. |
| **Total** | Everything since the key was minted. Thus a spent key stays spent. This is for a trial team. |

- An operator sets the field when the team is made. It is fixed after that.
- Reason: the gateway keeps a different counter per window, so a change would start the count of every key again.
- `before_insert` refuses an insert by a control client that names Total. Thus the teams that a control client makes are Monthly.
- Grove pushes the field on every key of the team, as `budget_window`.

A Total team has no spend limit. Its caps are for life, so the [committed amount](../../billing/README.md#spend-limit-check) of the month limits nothing:

- `needs_cap_check` and `api.keys.update_caps` skip the check.
- `figures` reports `spend_limit` as null.
- The revokes limit the spend of the team instead.

The gateway side is in [Key Cap Window](../../billing/README.md#key-cap-window) in `billing/`.

#### Other team fields

- `cap_message` is what the gateway answers at 402 when the cap of one of the team's keys is spent. It replaces the gateway's own "key credits exhausted". An example is "upgrade to go on" for a trial team.
- An operator sets `cap_message` in Desk, and Grove pushes it on the record of the team. If it is blank, the gateway keeps its own text. A key of a suspended team gets the gateway's text too, because that hold is not the cap.
- `awaiting_first_request` is ticked on a new team. `Reconciler.team` clears it when Grove records the first usage of the team's keys. Nothing sets it again.
- `api.usage.figures` reports `awaiting_first_request`. Central's console shows its first-request steps while the field is ticked.
- `log_payloads` says whether the gateways store the prompts and outputs of the team's keys. It is on by default. The team sets it from Central's console (`api.teams.update_team`), and `api.usage.figures` reports it.

#### Model access

What the keys of a team can call is set on the team, not on the key. Reason: a key is revoked and minted again at will.

- The fields are `model_groups`, `allow` and `deny`. They are `Model Group Row` and `Grove Model Row` tables.
- A Model Group and a vendor model belong to one geography. They reach only the keys of the team in that geography.
- A self-hosted model reaches every key.
- The code is `access.team_grants` and `access.reaching`. `snapshot.effective_keys` stamps the slice of each key on the record of the key. Thus the gateway reads the key alone.
- `before_insert` puts a new team in the default group of every geography.
- Grove refuses a model that is in both Allow and Deny.

#### Limit overrides

`limits` (`Model Limit` rows) and `key_limits` (`Key Limit` rows, with no model) are the team's own rate limits. They are the Limit Overrides that an operator sets in Desk.

- Grove lays the rows of the team over the table of the same name on its tier (`access.limits_in_force`).
- A team row stands in for the tier row with the same model, metric and window. The other rows of the tier hold.
- A row with a value of 0 lifts the limit for its model, metric and window.
- Only the table of the tier's scope is shown and in force.
- `limit_scope` on the team is a read-only virtual field. It answers the scope of the team's tier (`access.limit_scopes`). For a team with no tier, it answers the scope of the default tier.

#### Team record on the gateway

The gateway holds one record per team (`snapshot.effective_teams`, the `teams` section of the push).

- The record holds `limited`, `log_payloads`, `cap_message` and the rate limit rows of the team.
- Grove sends the rate limit rows as `limits` or as `key_limits`, by the scope of the tier.
- The gateway reads the record beside each key of the team. Thus Grove sends a suspension, or the rows of a tier, one time per team.
- Grove builds the record per geography. A gateway gets the rows that hold in its own geography (`access.limits_reaching`).
- The grants of the team still go on each key, sliced by the geography of the key.
- `budget_window` goes on each key too. It names which of the key's own counters the cap reads.

### Tier

A Tier says what a team on it can do. Its name is the label of Central's trust tier: `Beginner`, `Emerging`, `Intermediate`, `Advance`, `Power` or `Elite`.

- Central names the tier of a team (`Grove Team.tier`, through `api.teams.update_team`).
- The System Manager role edits a Tier. The Grove Control role reads, creates and renames.
- A tier that a team names cannot be deleted.

#### Spend limit

- `spend_limit` is in USD a month. It covers the keys of the team: their caps and what they spent. See the [spend limit check](../../billing/README.md#spend-limit-check) in `billing/`.
- A value of 0 lets no cap be set.
- Grove refuses a save that lowers `spend_limit` while a Monthly team on the tier holds an active key. For the default tier, the teams that name no tier count too.
- `spend_limit` belongs to Grove. An operator tunes it in Desk.

#### Rate limits per model

`limits` holds `Model Limit` rows. They are the rate limits that the team runs under per model. The gateway counts them for the team as a whole (`lim:team:<team>:<model>:…`), however many keys the team holds.

- A row that links no model applies to every model, each on its own window.
- A row that links a model stands in for the blank row for that model, in the geography of that Model doc.
- A row with a value of 0 means no limit on its model, metric and window. If the row names a model, it lifts the blank row for that model alone.
- A tier with no rows is explicit: it is uncapped.

#### Limit scope

`limit_scope` (**Limits Count Per**) says who the limits are counted for. There are two values, and each has its own table:

| Value | Table | Counting |
|---|---|---|
| **Model** | `limits` | Per model, for the team as a whole. |
| **Key** | `key_limits` (`Key Limit` rows, with no model) | Under each key of the tier's teams on its own, with every model together (`lim:key:<prefix>:…`). This is for a trial tier, where every key is a different customer. |

- The table that is not picked is hidden and not in force.
- An empty `key_limits` under Key is uncapped, like any tier with no rows.
- An operator tunes the scope in Desk.
- A tier that the catalog inserts takes the scope of the catalog file, and its rows go in that table.
- The own rows of a team are laid over the rows of the tier, row by row. See [Limit overrides](#limit-overrides).

#### Catalog and default tier

- An operator tunes the rate limit rows in Desk. `catalog.json` ships the rows for a tier that the site lacks (`seed.insert_tier`). It never rewrites a tier that the site holds.
- The catalog file names a model by key, and by `geography` when the row belongs to one geography. The load links every Model doc of that key there (`seed.tier_rows`).
- `Grove Settings.default_tier` is what a team with no tier runs under.
- When Central names a tier that Grove does not have, Grove clones the default tier (`ensure`).
- If there is no default tier, the hard-coded rate limits and a spend limit of 0 apply.

#### Changes to a tier

- An edit reaches every team on the tier at once. The save forgets the cached figures of each team, so its console shows the new limits.
- An edit reaches the gateways at the next push, on the record of each team.
- When Central renames a label, `api.teams.rename_tier` renames the Tier, and every link follows.
- If Grove never saw the old label, there is nothing to rename. If Grove already has the new name, Grove leaves that tier alone and does not merge.

### Model Group

A Model Group is a named set of models in one **Geography**. The Geography is required and set one time. If it is left blank, it becomes the default Geography.

Members:

- A vendor model in a group is the Model doc of that geography. Thus the row is the doc, and the price, that the members of the group reach.
- A self-hosted model can go in any group, because it serves wherever a replica runs.
- The gateways still get every group as a key list.

Membership:

- There is no member table. A `Grove Team` lists the groups that it is in. A `Grove API Key` lists the groups that it is in on top of its team's groups.
- A key reaches the union of two sets: the groups of its team in the geography of the key, and its own groups.
- One group per geography has **Is Default** ticked. Grove puts it on every new team that names no group of its own. Thus the caller that provisions a team or mints a key sends no model list.
- A team that is taken out of every group reaches nothing until a group is added.

`api.catalog.available_models(team, geography)` lists what the keys of the team in that geography reach. A control client shows this list.

- The source is `access.get_reachable_models(team, geography)`. It takes the groups of the team there and the Allow that reaches there, less the Deny.
- The own groups of a key belong to the key alone. The list does not include them.

### Grove Model Row

A Grove Model Row is one model in a grant (child).

- It holds the Model doc, and the `model_key` fetched beside it.
- `model_key` is the id that a caller sends and that the gateway matches. The projection reads it without a join.
- `model_key` is not in the grid, because the title of the doc already names the model.

### Key Limit

A Key Limit is one rate limit that a key runs under, with every model together. It is a child of the `key_limits` of a Tier or of a Grove Team.

- The row holds `metric`, `window` and `value`, and no model. A `value` of 0 means no limit there.
- There is one row per metric and window.
- On the wire, the row is `metric:window:value`. The gateway refuses a per-key row that names a model.

### Model Limit

A Model Limit is one rate limit on its parent per model. It is a child of the `limits` of a Tier. On a Grove Team, it is one of the team's own rows that are laid over the rows of the tier.

| Field | Values |
|---|---|
| `model` | Blank, or a Link to one Model doc. See the list below. |
| `metric` | `requests` or `total_tokens`. |
| `window` | `1m`, `1h`, `1d` or `1M`. A window resets on the UTC clock. |
| `value` | The limit. 0 means no limit there. |

The rules for `model` are:

- A blank `model` means every model, each counted on its own.
- A Link means that model alone. The row stands in for the blank row on its metric and window.
- A linked row applies only where the Model doc is. The doc of a vendor belongs to one geography, so the row reaches the gateways of that geography alone. A self-hosted model reaches all gateways.
- `model_key` is fetched beside the Link.

Other rules:

- A table holds one row per Model doc, metric and window (`access.validate_limit_rows`).
- On the wire, the row is `metric:window:value[:model_key]`. The model is last, so a key that holds a colon still splits.
- The gateway refuses a push that carries a metric or a window that it does not know. Thus a new option ships in pathway first.

### Grove API Key

A Grove API Key is one credential and the whole policy behind it.

#### Key identity

- The key is unique by `key_hash`. The unique index makes the uniqueness of the 192 random bits a guarantee. Every lookup by hash uses that index.
- The key belongs to one `team` (Grove Team) and works in one `geography`. Both are set one time.
- A blank `geography` becomes the default Geography. Gateways in other geographies answer 403.
- The spend counters and the rate counters of the key are on the store of that geography. That is what lets the store gate the key exactly.
- A team spans geographies by minting a key in each.

#### What a key can call

- A key can call what its team allows (`Grove Team.model_groups`, `allow`, `deny`), sliced to the geography of the key. See [Model access](#model-access).
- A Model Group and the Model doc of a vendor reach the keys of their geography. A self-hosted model reaches every key.
- The caller that mints a key sends no model list.
- The caller can name groups of the key's geography (`model_groups`, `provision_key(model_groups=)`). The key is in those groups on top of the groups of its team. An example is the trial catalog of a product.

#### Cap

- `cap` is what the key can spend over the `key_cap_window` of its team. Grove pushes it as `budget`, with `budget_window`.
- The gateway counts the spend of the key per UTC month, or in one total since the mint. It refuses the key with 402 when the spend reaches the cap.
- The cap is 0 until a cap is set, and the gateway refuses the key until then.
- Across the keys of the team, the committed amount never exceeds the `spend_limit` of the team (`pricing.committed`).
- Grove checks this on a raise and on a mint, with the counts from `usage.peek_team`. The steps and the rules are in the [spend limit check](../../billing/README.md#spend-limit-check) in `billing/`.
- Grove reads what the key spent this month from the records and the corrections (`pricing.month_spent_by`). It never stores that figure.
- The gateway's `/v1/key/balance` answers a key with its own cap less the spend of its window. It answers nothing about the team.

#### Rate limits of a key

A key holds no rate limit rows of its own. The rows are on the record of its team: the rows of its tier, with the team's own rows laid over them (`access.limits_in_force`).

- A team with no tier gets the rows of the default tier.
- If there is no default tier, the team gets `access.DEFAULT_LIMITS`: 20 requests and 100 000 tokens a minute, per model.
- The `limit_scope` of the tier decides how Grove sends the rows. As `limits`, they are counted for the team as a whole (`lim:team:<team>:<model>:…`). As `key_limits`, they are counted for this key alone, with every model together (`lim:key:<prefix>:…`).
- The rows are a sorted `metric:window:value[:model_key]` list.
- The limits are counted per Gateway Store. Requests are counted when they are admitted, and tokens when the answer reports them.
- A request over a limit gets 429 with `Retry-After`. The answer names the model and whose limit it was.
- The Rate Limited Keys table of the Insights dashboard counts those answers per key and UTC day. It reads the access lines that Vector ships.
- A tier with no rows is uncapped.

#### Title

- `title` is a label that tells the keys of a team apart. It is set one time, at the mint.
- A unique index on (title, team) makes a title usable one time per team, ever. Revoked keys count too.
- Reason: Press titles the key of a trial site by the site, and a site must never get a second key.
- A blank title is no title. Grove stores it as NULL, and the index never counts NULL as a duplicate.

#### Expiry

- `expiry` is the rule by which the key retires. It is set at the mint (`provision_key(expiry=)`) and fixed after that. The values are Never, or 1, 7, 14 or 30 days.
- `expires_at` is the moment that the rule names.
- `revoke_expired` runs hourly and revokes every live key that is past `expires_at`. The next projection run prunes the key from the gateways. Thus an expired key answers for one hour at most.
- `expiry_from_first_use` makes the rule count from the first Usage Record of the key. It is set on the doc at insert. `provision_key` does not take it.
- With that field, `expires_at` stays empty until `grove_api_key.start_expiry` sets it, one time. `pathway/reconcile.py` calls that function when it inserts the Usage Records.
- Thus a key that is minted ahead and held in stock does not age before its first use. Central's trial pool is such a stock.
- `extend_expiry(days)` on the doc moves `expires_at` by `days` from now, or from its moment, whichever is later. It leaves a key without a moment as it is, and it refuses a revoked key. No endpoint calls it.
- `figures` lists all three fields.

#### Transfer

`api.keys.transfer_key(team, key, to_team, title)` hands a key to a different team. Central sends it when a trial converts, so that the secret on the customer's server keeps working. A transfer runs these steps:

1. One save moves the team and the title.
2. The same save removes the rules of the trial. It clears the key's own groups and lifts the expiry to Never.
3. A `Key Transfer` row records the save.
4. The next projection run pushes the key again.
5. At that push, the gateway sets the earlier usage of the key aside, stamped `team` with the old team. `pathway/usage.py` records that usage under the old team.

Thus what the key spent before the move stays with the old team. `month_spent_by("api_key")` sums only the records under the team that holds the key now.

More rules:

- Cap and geography stay as minted.
- The key is counted against the new team like a mint. Its cap must be within the spend limit of a Monthly team.
- If the receiving team already holds the key, Grove answers with the key as it is.
- Grove refuses a transfer between two teams of the same cap window. The gateway keeps the spend of a key under one field per window, so the spend would follow the key.

#### Key endpoints

| Endpoint | Action |
|---|---|
| `api.keys.provision_key` | Mints a key. It hands the secret out one time. |
| `api.usage.figures(team)` | Lists the keys of a team, masked. See the list below. |
| `api.keys.update_key` | Changes the cap. |
| `api.keys.update_caps` | Sets several caps of a team in one call. See the note below. |
| `api.keys.revoke_key` | Takes `team` and the name of the key. It is refused when a different team holds the key. |
| `api.keys.revoke_keys(team, keys)` | Revokes several keys in one call (an archive). It is refused whole for a key that the team does not hold. |

A revoked key stays revoked. Mint a new one.

`api.keys.update_caps` saves the lowered caps first. Grove refuses the whole batch when the total would pass the spend limit. A batch that raises nothing is checked against nothing.

`api.usage.figures(team)` lists the keys as follows:

- Each key is masked to the prefix and four characters, never the end. The text is `masked`, which Grove keeps on the key at mint. Thus a listing decrypts nothing.
- Each key has its geography and endpoint, its cap and `month_spent`, and its `key_hash`. The `key_hash` narrows `api.usage.usage`.
- `spend.limits` is the limits in force of the team.

### Grove Settings

Grove Settings is a Single. It holds the settings for the whole fleet:

- Pod Geography: where every pod serves.
- Default Tier: what a team with no tier runs under, and what an unseen tier name is cloned from.
- Usage Retention: how long a gateway keeps acknowledged usage. Grove renders it into the `config.json` of the gateway.
- DNS provider: it owns the zone of every geography.
- ACME email.
- pathway release and repo.
- Monitoring: the Service Discovery Token that every Monitoring Agent presents. It has at least 16 URL-safe characters, and Grove checks it when it is set.
- The weights bucket and its two key pairs: engine read, and Mirror write.
- Central's URL and Central Token. With these, Grove mints the datum token of each box (`grove.infrastructure.datum`).

The Central Token is a secret of Grove's own. Grove sends it as `X-Grove-Token`. Central's AI Settings holds its SHA-256.

## Log doctypes

These doctypes own what happened, and to which box. They are append-only. Grove never reads them to decide anything. Read them to find out why something happened.

| Doctype | Owns |
|---|---|
| `Pathway Sync` | One push run. Its list view holds **Force Sync All**, the force-push for the whole fleet. |
| `Pathway Sync Row` | One target in that run (child). It names the doctype and the box, because a Gateway Server and an Ingress Server take different pushes. |
| `Key Transfer` | One hand-over of a `Grove API Key` between teams. [Details](#key-transfer) |
| `Pod Activity` | One lifecycle call on a Pod, with its trigger, outcome, duration and the error of the provider. [Details](#pod-activity) |

### Key Transfer

A Key Transfer is one hand-over of a `Grove API Key` between teams.

- The row holds the key, the team that it left, the team that it went to, and the title that it had before. `creation` is the time, and `owner` is the user.
- `GroveAPIKey.transfer` writes the row in the save that moves the key. A refused move leaves no row.
- Grove keeps the row for good, and never reads it to decide anything.
- Change tracking is off on `Grove API Key`, so a save of a key leaves no Version.

The Usage page uses the rows in three ways:

- It tags the row of a moved key with where the key came from.
- It lists the key, marked Transferred, under the team that it left. It does this with or without usage in the period.
- It offers that team the keys that it handed over, because their usage before the move stays under that team.

### Pod Activity

A Pod Activity is one lifecycle call on a Pod: a spawn attempt, a restart, a stop, a start or a terminate.

- The row holds the trigger (a button or the hourly job), the outcome, the duration and the error of the provider.
- `PodProvisioner` writes the row. Grove never reads it to decide anything.

## Migration patches

This file names these patches:

| Patch | Action |
|---|---|
| `create_model_ids` | Calls `ensure_model_id` to make the Model ID records. |
| `move_grove_users_to_central_teams` | Moves a site that still has Grove Users to teams. [Details](#move-from-grove-users) |
| `rename_central_team` | Renames the doctype `Central Team` to Grove Team (2026-10-22). Reason: a team at Grove belongs to any control client. |
| `set_awaiting_first_request` | Ticks `awaiting_first_request` on a team with no Usage Record, and clears it on every other team. |
| `move_tier_limits_per_key` | On every existing tier, moves the rows that name no model to `key_limits`, and sets `limit_scope` to Key. |
| `patches/v1_0/log_past_key_transfers.py` | Fills in a Key Transfer row for each earlier move, from the Versions that the moves left. |

### Move from Grove Users

`move_grove_users_to_central_teams` does these changes:

- It makes one team per Grove User. The team is named by the reference of the user, or else by its old name.
- Each key gets the geography, groups, grants and limits of the user.
- Each key gets its spend from the records.
- Every key starts at a cap of 0.

## Constraints

All these doctypes follow the conventions below.

### Replica names

The name of a replica says what it serves and where (`grove/naming.py`). The form is `<model id>-<region>-<server>-<n>`, for example `qwen3-8b-ap-south-1-inf3-00007`.

- The region goes in as its provider codes it. There is no shortening rule, because `ap-south-1`, `asia-south1` and `southeastasia` share none.
- The box gives only the part of its name that is not the region (`inf3`).
- The number comes from the `MD-` series. The series stays `MD-` because it is a counter key, not a label.
- The name is also the container name of the engine (`vllm-<name>`) and its path on the proxy of the box. Thus a replica is never renamed after insert.

### Deployment names

The name of a deployment is `MD-{#####}` (`grove/naming.py`).

- It comes from the same `MD-` series as the replica numbers. Thus one number is handed out one time, and an `MD-` name never means two things.
- Replicas that predate the descriptive form are still named `MD-00010`. A route row's `deployment=` carries a replica name.
- The name says neither the model nor the shape, because `gpus_per_replica` is editable and a name is not.

### Connections badges

A connections badge counts live rows. `grove/notifications.py` names the "open" filter per doctype. The total stays in the count.

- The Machine link of a Network shows the Active rows.
- The Model Replica link of a Model Deployment shows the Active rows.
- The Activity link of a Pod shows the failed rows.

### Buttons

- A long button enqueues: `frappe.enqueue_doc(..., queue="long")`. The worker method carries `@failure.reports_failure`, so a crash marks the doc Broken with the reason on it.
- A button that changes a box or a record confirms first: `grove.confirm_call(frm, message, method)` (`public/js/confirm_call.js`). The message says what happens.
- Reads stay one click: Ping, Check State, GPU Memory and AWS Sync.

### Shared form code

Form code that two doctypes share is in `public/js/`. `app_include_js` (hooks.py) lists the files, so every Desk page loads them:

- Archive (`confirm_call.js`).
- The pathway and TLS buttons (`server_buttons.js`).
- The log pane (`log_stream.js`).
- The GPU table.
- The resize prompt.

### Child table rows

A child table row names the thing that it is about. Frappe silently drops an `append()` key that is not a field. That is how a row full of numbers, with no server on it, was shipped.
