# grove/grove/doctype: serving, tenancy and log doctypes

## Purpose

This directory holds 31 doctypes in three families: serving, tenancy and logs. For each doctype, this file says which state the doctype owns. Grove's rule is that each piece of state has exactly one owner, and everything else derives from it.

Two other modules hold the remaining doctypes:

- [`billing/`](../../billing/README.md) holds what a call cost: usage counters, prices, usage records, and the corrections between Grove and a gateway.
- [`infrastructure/`](../../infrastructure/README.md) holds a box and what it stands on: machines, servers, networks, geographies, and the plays and resizes that run on them.

Main sections:

- [Serving doctypes](#serving-doctypes): what answers a request.
- [Tenancy doctypes](#tenancy-doctypes): who can call what.
- [Log doctypes](#log-doctypes): what happened, and to which box.
- [Constraints](#constraints): the conventions that all these doctypes follow.

## Serving doctypes

These doctypes own what answers a request.

| Doctype | Owns |
|---|---|
| `Model` | A model as one Model Provider record serves it. [Details](#model) |
| `Model ID` | One model id, such as `deepseek-v4.1-flash`. There is one record per id, whoever serves it. [Details](#model-id) |
| `Denied Tool` | One tool that the gateway refuses to send to a vendor. [Details](#denied-tool) |
| `Modality` | One kind of input or output of a model, such as `Text`, `Image` or `Embeddings`. **Is Input** and **Is Output** say which list of a Model can hold it. The catalog seeds the records. |
| `Model Modality Row` | One `Modality` in the **Input Modalities** or **Output Modalities** of a Model (child). |
| `Compile Cache` | One torch.compile cache in the weights bucket: one row per image digest, GPU, tensor parallel size and model. [Details](#compile-cache) |
| `Model Provider Key` | One credential of a vendor, linked to one Model Provider record. [Details](#model-provider-key) |
| `Model Provider Header` | One header that the gateway adds to every request to the fronts of the parent record (child of Model Provider). [Details](#model-provider-header) |
| `Provider Key Stats` | What one key answered on one store since the pull before. [Details](#provider-key-stats) |
| `Model Provider` | Who serves a model: the Self Hosted provider or a vendor. [Details](#model-provider) |
| `Model Deployment` | The logical service: one Model on one hardware shape. [Details](#model-deployment) |
| `Model Replica` | One replica of a Model Deployment: which box, which cards, which port. [Details](#model-replica) |
| `Model Replica GPU` | One GPU that the replica was given (child). The rows set `--tensor-parallel-size` and the `--gpus device=` list in the run script. This row is not the claim: `GPU.held_by` is. |
| `Pod` | A standalone RunPod pod that serves one Model, with no Model Replica behind it. [Details](#pod) |
| `Pod Env` | One environment variable of a Pod, a Model Deployment or a Model Replica (child). |
| `Pod Port` | One port that a Pod opens, with its protocol and the external port that the provider gave it (child). |
| `Engine Image` | The container image that an engine is spawned from, and what only the image knows. [Details](#engine-image) |
| `Engine Image Provider` | A registry (**Registry Host**) and the credentials to pull from it (**Username**, **Token**). Its Engine Images share it. No code refuses a second record for one registry. |

### Model

A Model is one model as one Model Provider record serves it.

Identity:

- The doc name is a hash.
- **Model Key** is `<provider name>/<model id>`. It is what a caller sends, the route key and the usage bucket.
- Grove sets the Model Key from the Provider and the Model ID at the first save. After that the key is frozen: a save that would change it is refused.
- A Link to a Model always means the doc. The key means the id.
- These doctypes link a Model and carry the key as a fetched `model_key` column: Model Deployment, Model Replica, Pod, Grove Model Row and Model Limit.

Provider:

- **Provider** links one Model Provider record. If it is blank, Grove sets the Self Hosted provider. If no provider is Self Hosted, the save is refused.
- A vendor with one record per Geography has one Model doc per record, all under one key. Each doc has its own Upstream Model ID and its own Model Pricing. A Model is unique on provider + model id.
- **Geography** is fetched from the record. Thus you can tell two docs of one key apart in a list and in a link picker.
- Grove reads the name of the provider from the record and never stores it on the Model.
- The save refuses a link to a record whose name is not the prefix of the key. Thus the link can move only between records of the same name.

Weights:

- A Model under the Self Hosted provider must name an HF repo (**HF Repo**). An engine serves that repo under the key, and the S3 mirror is filled from it.
- The form hides the launch fields for a Model that a vendor serves, because there is no engine to start.
- **Weights S3 URI** must start with `s3://`. The save refuses it when **HF Repo** is a GGUF ref (`repo:QUANT`).

Modalities:

- **Input Modalities** and **Output Modalities** are `Model Modality Row` tables. A blank list becomes `Text` at save.
- A list holds each `Modality` one time, and only a Modality that is flagged for that list.

Publishing:

- `published` is the serving gate. The gateways hold a route only while it is set and the model has an Enabled Model Pricing. It is not an access gate.
- An operator ticks it by hand. Nothing publishes a model on its own.
- The save that ticks it refuses a model with no Enabled Model Pricing.
- That save also refuses a model that nothing serves. An Active Model Replica, a Running Pod, or a front on its own provider record serves a model.
- Grove unpublishes a model that nothing serves any more (`sync_published`). This check runs when a Model Replica changes status or is deleted, and after a lifecycle call or a **Sync** of a Pod.
- The check does not run when a vendor record loses its fronts. Such a model stays published, but it gets no route.

See also the [publishing rule](../../billing/README.md#publishing-rule) in `billing/`.

Buttons:

| Button | Action |
|---|---|
| **Load Pricing** | Inserts the rates that `catalog/catalog.json` holds for the key, as a Disabled Model Pricing. The form shows the button only while no Model Pricing names the doc. |
| **Fetch Architecture** | Reads `config.json` and the file list of the HF repo. It fills Attention Heads, Hidden Layers, Torch Dtype and Weights (GB). Self-hosted models only. |
| **Mirror Weights To S3** | Runs `mirror_weights.yml` on a box with an Active replica of the model, and then sets **Weights S3 URI**. Self-hosted models only. |

### Model ID

A Model ID is one model id, for example `deepseek-v4.1-flash` or `claude-sonnet-5-5`. It is the part of a Model Key that follows the prefix of the provider. There is one record per id, whoever serves it.

- The name is the id. Grove slugifies it one time, at insert. For example, `Claude Sonnet 4.5` becomes `claude-sonnet-4.5`. The name has no slash.
- **Display Name** (for example `DeepSeek V4.1 Flash`) is what the dashboard of a customer shows for the model. `api.catalog.available_models` sends it as `display_name`. If it is blank, the endpoint sends the id.
- This record is the place for data that belongs to the model and not to one provider.
- Every Model links one Model ID (`model_id`). Thus a Model cannot name an id that the site has no record of.
- `ensure_model_id` makes the record when the site lacks it. If the caller gives a display name, it fills a blank Display Name and never replaces one that is set.
- Its callers are the catalog (`catalog/seed.py`, which gives the display name of the catalog file), a pick in **Fetch Models**, and the `create_model_ids` patch.

### Denied Tool

A Denied Tool is one tool that a vendor runs on its own side and bills outside the token counts. The gateway refuses to send such a tool to the vendor.

- A row holds a `tools[].type` (for example `web_search_20250305`) or a top-level request field (for example `web_search_options`). It also holds the **Provider Name** of the vendor. Both fields are set one time.
- The name of the row is that pair: `<provider name>:<tool>`.
- The rows go on every provider route row of the vendor, as `denied_tools`. The gateway answers 400 to a request that names one, before the dial.
- The row is keyed by the Provider Name, not by a Model Provider link. The list belongs to the vendor, and a vendor has one record per Geography.
- When the tool is priced, delete the row and also remove it from `catalog/catalog.json`. If you do not, the next migrate seeds it back.

### Model Provider Key

A Model Provider Key is one credential of a vendor. It is a document of its own, linked to one **Model Provider** record.

- The link is set one time. The form of the record lists its keys under Connections.
- The secret is set one time too. The name of the key is the id that the gateway picks, rotates and counts under. Thus a rotated secret is a new key, and the old key is disabled.
- The secret itself is never named anywhere.
- Frappe's own set-once check guards the secret. The check compares the masked values, so it does not catch a new secret of the same length.
- **Title** is mandatory. The usage page and every link to the key show it. No code makes a title unique.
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

- The 6-hourly pull writes the row (`pathway/key_stats.py`, a Pathway Sync of type Key Stats), and nothing updates it. The doctype grants read only.
- The answers are in `stats`. It is indented JSON, shown as code.
- `stats` holds the counts `requests`, `ok`, `rate_limited`, `unauthorized`, `unpaid`, `forbidden`, `rejected` and `failed`. It also holds `last_used` and `last_rate_limited` in site time, or null.
- The key is a link (**Model Provider Key**, `key_id`), beside its Model Provider. The store is a link too.
- Grove reads the Title of the key from the key and never copies it to this row.
- The gateway clears its counters when it answers, and Grove does not acknowledge the answer. Thus a pull that Grove fails to record is lost.
- A key with zero requests on a store leaves no row for that store.
- **Pause Usage Pull** in Grove Settings also stops the scheduled pull of these counters.

### Model Provider

A Model Provider says who serves a model.

Kinds of provider:

- The provider with **Self Hosted** ticked is Grove's own. Grove names the Models with a blank provider under it. Only its models can be deployed.
- The save refuses a second Self Hosted provider, and a URL on the Self Hosted provider.
- Every other provider is a vendor. A vendor record must name a **Geography**. The gateway dials a vendor through its URL fields: **OpenAI Base URL** (`base_url`) and **Anthropic Base URL** (`anthropic_base_url`). Each is one front.
- A vendor routes when it has at least one front and at least one enabled `Model Provider Key` used for API calls. Then its published models route straight to the vendor, one route row per front, and nothing is deployed for them.
- All records of one Provider Name are of the same kind: all Self Hosted or all vendor.

Names:

- **Provider Name** is the namespace in which every model under the provider is named. It is set one time. The doc name is a hash.
- **Provider Name** is a Select. Its options are the vendors that pathway knows (`vendor.known`: anthropic, baseten, deepseek, morph, openai), and `frappe` for Grove's own.
- A gateway refuses a push whose vendor route row names any other vendor (400). Thus a new vendor ships in pathway first, and is added to the options of the field with it. `Denied Tool` has the same options.
- **Display Name** (for example `OpenAI`) is what the dashboard of a customer shows for the provider. `api.catalog.available_models` sends it as `provider_display_name`. If it is blank, the endpoint sends the name.
- The Display Name belongs to the Provider Name. Thus a save writes it on every record of the name, and a new record takes it.

Geographies:

- A vendor has one record per `Geography` that it processes in. All the records have the same Provider Name. Provider Name and Geography are unique together.
- Each gateway dials the record of its own geography. Thus `openai/gpt-5` is one key everywhere. A regional front (eu.api.openai.com) is a second record, not a second provider.
- A model routes in a geography when it has a doc under the record of that geography. Each record has its own Model docs, so a regional upstream id or price belongs to that doc.

Other fields and buttons:

- **Extra Headers** are `Model Provider Header` rows. The gateway adds them to every request to the fronts of this record. Examples are `anthropic-beta` and a header of the vendor's own. The gateway sets the credential after these rows, and on Anthropic's own front also `anthropic-version`. Thus the gateway's values win.
- **Key Selection** says how a gateway picks a key for a request. The only option is `Round Robin`. Grove pushes it as `key_selection` (`round_robin`).
- **Fetch Models** lists the `/v1/models` of the vendor, with the first enabled key for API calls. It asks the OpenAI front if the record has one, or else the Anthropic front. Only the System Manager role can use it.
- For each id that you tick, you pick or type a Model ID. Grove adds the ids as unpublished Models under the record. A `/` in the id becomes `-`. If the id of the vendor differs from the Model ID, it goes in **Upstream Model ID**.
- **Zero Data Retention** says that the provider keeps nothing of a request after it is answered. It is the arrangement of a vendor, and an operator ticks it by hand. It is always on for the Self Hosted provider.
- `api.catalog.available_models` carries Zero Data Retention per model. Thus the dashboard of a team shows which providers keep nothing.

### Model Deployment

A Model Deployment is the logical service: one Model on one hardware shape.

- It owns the image, the GPUs per replica, and the tuning that every replica of it runs.
- Its name is `MD-{#####}`, from a counter. Several deployments of one model are normal: a second shape, or a rollout that runs the old and the new side by side.
- The name carries neither the model nor the shape. `gpus_per_replica` is editable and a name is not. A name such as `4xh100` would become wrong the first time someone changed the shape.
- A deployment has no region field and no geography field. Its replicas can run on any Active, provisioned Inference Server. A gateway routes to the Active replicas in its own geography (`routes.gateway_routes`).
- The Model must be under the Self Hosted provider. The save refuses a Model that a vendor serves.
- The Engine Image cannot change while a replica of the deployment is past Draft. Make a new deployment to serve from a different image.
- `gpu_type` and `min_vram_gb` are hard filters on the cards of a box.
- `placement_policy` (`balanced`, `pack` or `spread`) names the sort key by which `ranked_placements` orders boxes (`POLICIES` in `grove/placement/base.py`). It only orders the boxes that can already take the replica. It never admits a box that cannot.
- **Tensor Parallel Size** and **Serve Command** are read-only. The save computes them from the Engine that the deployment builds.

Two buttons add a replica. Each one inserts the Model Replica and starts its deploy. Neither asks for confirmation.

| Button | Action |
|---|---|
| **Place a Replica** | The scheduler picks the box and the cards. If a different placement takes the cards first, it tries the next box in its ranking. |
| **Add Replica** | You pick an Active Inference Server and type the CUDA indices to pin. If you type no index, the replica pins no card. |

### Model Replica

A Model Replica is one replica of a Model Deployment. It owns which box, which cards and which port.

- Its name is `<model id>-<region>-<server>-<n>`, for example `qwen3-8b-ap-south-1-inf3-00007`.
- At deploy time, it derives its arguments again from the Engine that its deployment builds.
- A `custom` image runs its own entrypoint and does not enforce a key. Thus it is gated at the proxy of the box instead. The proxy answers 401 unless the request carries the internal key of the replica as a Bearer token.
- If it names cards, it must name as many as its deployment declares. Thus replicas of one deployment are interchangeable, and capacity is plain arithmetic: `replicas x capacity`. A replica that names no card is the single-GPU, unpinned case.
- Each card must be on the Machine of the replica's Inference Server, and a card is listed one time.
- The save refuses an Engine Image whose CPU architecture differs from that of the Machine. A Machine with no architecture on record is not checked.
- **Engine Port** is the first free port from 8080 on the box. **Engine URL** is `<front of the box>/e/<name in lower case>`.
- Grove makes the **Internal API Key** at the first deploy.

Status and cards:

- The statuses are Draft, Provisioning, Active, Inactive, Terminated and Broken. Only an Active replica is routed.
- A replica holds its cards (`GPU.held_by`) while it is Draft, Provisioning, Active or Broken. It takes them right after insert. It releases them when it becomes Inactive or Terminated, and when it is deleted.

Buttons (each one runs a play on the box in a background job, and leaves an Ansible Play):

| Button | Shown when | Action |
|---|---|---|
| **Deploy** | Draft, Inactive or Broken | Runs `serve.yml`. The replica is Provisioning during the play, then Active, or Broken if the play fails. |
| **Update Engine Config** | Active, Broken or Provisioning | Runs `reconfigure.yml`: renders the env file and the run script again, and replaces the container if either changed. It asks for confirmation. |
| **Stop** | Active or Broken | Runs `container_state.yml` to stop the container. The replica becomes Inactive. It asks for confirmation. |
| **Start** | Inactive | Takes the cards again, then runs `container_state.yml` to start the container. The replica becomes Active. |
| **Tear Down** | Active, Broken or Inactive | Runs `teardown.yml`. The replica becomes Terminated and its port is freed. It asks for confirmation. A Terminated replica has no **Deploy** button. |

Stop, Start and Tear Down change the status only if the play succeeds. The **Logs** tab has **Fetch Engine Logs** and **Start Streaming**, which read `docker logs` of the engine container.

Tuning:

- A replica carries tuning only where it overrides its deployment. A blank field or 0 means that the replica inherits.
- `kv_cache_dtype`, `gpu_memory_utilization`, `max_num_seqs` and `attention_backend` are prefilled. Thus a new replica starts as an explicit override, and an edit of the deployment does not move it.
- To give ownership of such a field back to the deployment, clear the field.
- **Extra Serve Args** of a replica do not replace those of its deployment. Grove appends them after the deployment's.
- **Environment Variables** of a replica are added after the rows of its deployment. A name must be a valid environment variable name, and a value cannot hold a newline or a double quote.

### Pod

A Pod is a standalone RunPod pod that serves one Model. It is fully self-contained: no Machine, no Inference Server and no Model Replica.

- Its Engine Image decides how it starts. A `vllm` image gets the `vllm serve` arguments that Grove derives. A `custom` image gets its own entrypoint and the **Startup Command**.
- The Model must be under the Self Hosted provider.
- The statuses are Pending, Provisioning, Loading, Running, Stopped and Terminated.
- It has its own lifecycle buttons: **Spawn**, **Sync**, **Stop**, **Start**, **Restart** and **Terminate**. **Sync** runs in the request. The others run in a background job.
- **Restart** applies the saved config to the live pod and keeps its volume. Grove refuses it while the provider pod is not running: start it first. Grove also refuses it when the GPU type or the GPU count changed: use **Terminate**, then **Spawn**.
- **Stop**, **Restart** and **Terminate** ask for confirmation.
- A Running pod with an engine URL registers its own endpoint with the gateways of the `pod_geography` in Grove Settings. Every pod serves in that one geography. If `pod_geography` is blank, no pod is routed.
- It sends its stored `serve_command`. The save computes that command. Thus you must save the Pod before a spawn or a restart can use a change of the Model or of the Engine Image.
- **Serve Port** must be in the **Ports** table. A new Pod with no rows gets port 22 (tcp) and port 8080 (http).
- For a `vllm` image, the save makes the **API Key** if it is blank.
- A spawn, a restart, a stop, a start and a terminate each leave `Pod Activity` rows. See [Pod Activity](#pod-activity).

`provision_at` and `terminate_at` (**Up From** and **Down From**) are a daily window. Set both or neither, and they must differ. The window can cross midnight. The hourly job `run_due_pods` in `infrastructure/cloud_provider/schedule.py` keeps the pod inside the window:

- While the pod is inside the window and has no provider pod (`pod_id`), the job spawns it, one time per window. **Scheduled For** holds the date of the window that the job last spawned for.
- While the pod is outside the window and has a provider pod that is not Terminated, the job terminates it.
- If the provider refuses to create the pod, a spawn asks again up to `provision_retries` times, 30 seconds apart. This applies to the create call only.

### Engine Image

An Engine Image is the container image that an engine is spawned from. It also holds what only the image knows:

- Its `engine_kind`: `vllm` or `custom`.
- For a `custom` image, the warmup request (**Warmup Path** and **Warmup Body**) that proves that the engine serves. The body must be a JSON object.
- Its **CPU Architecture** (`amd64` or `arm64`). A replica is refused on a Machine of a different architecture.

Both placements (Model Deployment and Pod) read the kind and the warmup request. Thus the same image warms up the same way wherever it runs.

- **Full Image** is read-only. The save builds it from the **Registry Host** of the Engine Image Provider and the **Image Path**. A path that already starts with the host stays as it is.
- **Fetch Size** reads the manifest of the image from its registry and sets **Size (GB)**. This is the compressed size of the layers for the CPU architecture of the record.

### Compile Cache

A Compile Cache row mirrors one torch.compile cache prefix in the weights bucket.

- The name is `<model slug>-<GPU>-tp<tensor parallel size>-<image digest>`. The S3 prefix is `compile-cache/<image digest>/<GPU>/tp<n>/<model slug>/`.
- **Sync From Bucket** in the list view lists the bucket with the Mirror keys of Grove Settings. It makes or updates one row per prefix, and deletes the rows whose prefix is gone.
- If you delete a row, Grove deletes every object under its prefix. A row that **Sync From Bucket** deletes does not touch the bucket.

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

A Grove Team is the team of a control client, such as Central. The name of the doc is the id that the client has for the team.

- Every `grove.api` call that acts on a team names the team by that id, and `api.teams.provision_team` upserts by it.
- Grove keeps nothing else about who the team is: no email and no login. Contacts belong to the client.
- No code limits how many keys a team holds.
- Cap and geography stay on the key. See [Grove API Key](#grove-api-key).
- The System Manager role and the Grove Control role can create and change a team. No role can delete one.

#### Tier and rules from Central

- The team owns its `tier` and the rules that a control client sets for it: `suspended` and `log_payloads`. The client sets them through `api.teams.update_team`.
- A value that the client sends replaces the value on the team, including an edit that an operator made in Desk.
- If the client names a tier that Grove does not have, Grove makes it first. See [Catalog and default tier](#catalog-and-default-tier).
- An operator picks the tier in Desk only when the team is made. After that the field is read-only in the form.
- The [Tier](#tier) names `spend_limit` (USD a month) and the rate limits that the team runs under.
- What the keys of the team spent this month, and the live caps, together stay within `spend_limit` (`pricing.committed`).
- Under the limit scope **Model**, the gateway counts the rate limits for the team as a whole, however many keys the team holds. See [Limit scope](#limit-scope).
- A team with a blank tier runs under the default tier in Grove Settings.

A change of tier or of `suspended` can also arrive through a Frappe Webhook of Central at `api.teams.team_webhook`:

- The endpoint is a guest endpoint that takes POST only.
- `X-Grove-Control-Key` names the control user by its `api_key`. The user must be enabled and hold the Grove Control role.
- Frappe's webhook signature header carries the HMAC-SHA256 of the raw body, in base64, signed with the `api_secret` of that user. The endpoint checks it. After repeated bad signatures from one address, the endpoint answers 429 for a time.
- The endpoint then runs `update_team` as that user.
- The body carries `observed_at`, the time when Central read the value. Grove keeps it as `last_reported_at`.
- A report whose `observed_at` is not newer than `last_reported_at` is a retried or reordered delivery. `update_team` saves nothing and answers `ignored`.
- The endpoint also ignores a team that Grove does not know.

#### Suspension

- A control client sets `suspended`, for example when an invoice goes unpaid. Grove pushes it as `limited` on the record of the team, and the gateway then answers 402 to every key of the team.
- While it is set, Grove refuses a mint, a cap change and a revoke from a control client (`api.keys.changes_keys`). A transfer is not refused.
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
- `before_insert` refuses an insert that names Total from a user without the System Manager role. Thus the teams that a control client makes are Monthly.
- Grove pushes the field on every key of the team, as `budget_window`.

A Total team has no spend limit. Its caps are for life, so the [committed amount](../../billing/README.md#spend-limit-check) of the month limits nothing:

- `needs_cap_check` and `api.keys.update_caps` skip the check.
- `figures` reports `spend_limit` as null.

The gateway side is in [Key Cap Window](../../billing/README.md#key-cap-window) in `billing/`.

#### Other team fields

- `cap_message` is what the gateway answers at 402 when the cap of one of the team's keys is spent. It replaces the gateway's own "key credits exhausted". An example is "upgrade to go on" for a trial team.
- An operator sets `cap_message` in Desk, and Grove pushes it on the record of the team. If it is blank, the gateway keeps its own text. A key of a suspended team gets the gateway's text too, because that hold is not the cap.
- `awaiting_first_request` is ticked on a new team. `Reconciler.team` clears it when Grove records the first usage of the team's keys. Nothing sets it again.
- `api.usage.figures` reports `awaiting_first_request` to the control client.
- `log_payloads` says whether the gateways store the prompts and outputs of the team's keys. It is on by default. A control client sets it (`api.teams.update_team`), and `api.usage.figures` reports it.

#### Model access

What the keys of a team can call is set on the team, not on the key. Reason: a key is revoked and minted again at will.

- The fields are `model_groups`, `allow` and `deny`. They are `Model Group Row` and `Grove Model Row` tables.
- A Model Group and a vendor model belong to one geography. They reach only the keys of the team in that geography.
- A self-hosted model reaches every key.
- The code is `access.team_grants` and `access.reaching`. `snapshot.effective_keys` stamps the slice of each key on the record of the key. Thus the gateway reads the key alone.
- `before_insert` puts a new team that names no group in the default group of every geography.
- Grove refuses a Model doc that is in both Allow and Deny.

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
- The System Manager role edits a Tier. The Grove Control role can read and create one. It renames one only through `api.teams.rename_tier`, which does not check the rename permission.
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

`api.catalog.available_models(team, geography)` lists the published models that the keys of the team in that geography reach. A blank `geography` means the default Geography. A control client shows this list.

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

- The secret is `gr_` and 48 hex characters (192 random bits). `key_hash` is its SHA-256, and it is the id of the key on the gateways.
- The key is unique by `key_hash`. The unique index makes the uniqueness of the 192 random bits a guarantee. Every lookup by hash uses that index.
- The key belongs to one `team` (Grove Team) and works in one `geography`. Both are set one time.
- A blank `geography` becomes the default Geography. If no Geography is the default, the insert is refused. Gateways in other geographies answer 403.
- The spend counters and the rate counters of the key are on the store of that geography. That is what lets the store gate the key exactly.
- A team spans geographies by minting a key in each.

#### What a key can call

- A key can call what its team allows (`Grove Team.model_groups`, `allow`, `deny`), sliced to the geography of the key. See [Model access](#model-access).
- A Model Group and the Model doc of a vendor reach the keys of their geography. A self-hosted model reaches every key.
- The caller that mints a key sends no model list.
- The caller can name groups of the key's geography (`model_groups`, `provision_key(model_groups=)`). The key is in those groups on top of the groups of its team. An example is the trial catalog of a product. The save refuses a group of a different geography.

#### Cap

- `cap` is what the key can spend over the `key_cap_window` of its team. Grove pushes it as `budget`, with `budget_window`.
- The gateway counts the spend of the key per UTC month, or in one total since the mint. It refuses the key with 402 when the spend reaches the cap.
- The cap is 0 until a cap is set, and the gateway refuses the key until then. A negative cap is refused.
- Across the keys of the team, the committed amount never exceeds the `spend_limit` of the team (`pricing.committed`).
- Grove checks this when the cap of a live key is raised, and at a mint with a cap above 0. It uses the counts from `usage.peek_team`. The steps and the rules are in the [spend limit check](../../billing/README.md#spend-limit-check) in `billing/`.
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
- A tier with no rows is uncapped.

#### Title

- `title` is a label that tells the keys of a team apart. It is set one time, at the mint. Only a transfer can change it.
- A unique index on (title, team) makes a title usable one time per team, ever. Revoked keys count too.
- Reason: Press titles the key of a trial site by the site, and a site must never get a second key.
- A blank title is no title. Grove stores it as NULL, and the index never counts NULL as a duplicate.

#### Expiry

- `expiry` is the rule by which the key retires. It is set at the mint (`provision_key(expiry=)`) and fixed after that. The values are `Never`, `1 Day`, `7 Days`, `14 Days` and `30 Days`. Only a transfer changes it, to `Never`.
- `expires_at` is the moment that the rule names: the creation time of the key plus the days.
- `revoke_expired` runs hourly and revokes every live key that is past `expires_at`. The next projection run prunes the key from the gateways. Thus an expired key answers for about one hour more at most.
- `expiry_from_first_use` makes the rule count from the first Usage Record of the key. It is set on the doc at insert. `provision_key` does not take it.
- With that field, `expires_at` stays empty until `grove_api_key.start_expiry` sets it, one time. `pathway/reconcile.py` calls that function when it inserts the Usage Records.
- Thus a key that is minted ahead and held in stock does not age before its first use.
- `extend_expiry(days)` on the doc moves `expires_at` by `days` from now, or from its moment, whichever is later. It leaves a key without a moment as it is, and it refuses a revoked key. No endpoint and no button calls it.
- `figures` lists all three fields: `expiry`, `expiry_from_first_use` and `expires_at`.

#### Transfer

`api.keys.transfer_key(team, key, to_team, title)` hands a key to a different team. A control client sends it when a trial converts, so that the secret on the customer's server keeps working. A transfer runs these steps:

1. One save moves the team and the title. If the call gives no title, the key keeps its title.
2. The same save removes the rules of the trial. It clears the key's own groups, sets the expiry to `Never`, and clears `expires_at`.
3. Right after the save, `GroveAPIKey.transfer` inserts a `Key Transfer` row.
4. The next projection run pushes the key again, with the new team and the new `budget_window`.
5. The gateway stamps each usage bucket of a key with the team that the record of the key named when the requests were counted. At the first request that it counts under the new team, the gateway sets the earlier bucket aside with the old stamp.
6. The usage pull records that bucket under the old team (`sort_drains` in `pathway/usage.py`).

Thus what the key spent before the move stays with the old team. `month_spent_by("api_key")` sums only the records under the team that holds the key now.

More rules:

- Cap and geography stay as minted.
- The key is counted against the new team like a mint. Its cap must be within the spend limit of a Monthly team.
- If the receiving team already holds the key, Grove answers with the key as it is. Thus a retried call moves nothing.
- Grove refuses a transfer between two teams of the same cap window. The gateway keeps the spend of a key under one field per window, so the spend would follow the key.
- Grove refuses a transfer of a revoked key.
- A suspension of either team does not stop a transfer.

#### Key endpoints

| Endpoint | Action |
|---|---|
| `api.keys.provision_key` | Mints a key. It answers the name, the geography, the `gateway_url` and the secret (`api_key`). No other endpoint answers the secret. |
| `api.usage.figures(team)` | Lists the keys of a team, masked. See the list below. |
| `api.keys.update_key` | Changes the cap. |
| `api.keys.update_caps` | Sets several caps of a team in one call. See the note below. |
| `api.keys.revoke_key` | Takes `team` and the name of the key. It is refused when a different team holds the key. |
| `api.keys.revoke_keys(team, keys)` | Revokes several keys in one call. It is refused whole for a key that the team does not hold. |
| `api.keys.transfer_key` | Hands a key to a different team. See [Transfer](#transfer). |

Every endpoint needs the Grove Control role. Every endpoint except `transfer_key` and `figures` is refused while the team is suspended.

A revoked key stays revoked. Mint a new one.

`provision_key` refuses a geography whose Geography record has no endpoint.

`api.keys.update_caps` takes `caps` as `{key: USD}`. It refuses a batch that names a revoked key. It saves the lowered caps first. Grove refuses the whole batch when the total would pass the spend limit. A batch that raises nothing is checked against nothing.

`api.usage.figures(team)` lists the keys as follows:

- Each key is masked to the prefix and four characters, never the end. The text is `masked`, which Grove keeps on the key at mint. Thus a listing decrypts nothing.
- Each key has its geography and `gateway_url`, its cap and `month_spent`, its `limits`, and its `key_hash`. The `key_hash` narrows `api.usage.usage`.
- `spend.limits` is the limits in force of the team.
- Grove caches the answer per team for up to 30 minutes (`FIGURES_SECONDS`). A save of the team, of one of its keys or of its tier clears it. A usage pull that records usage of the team clears it too.

### Grove Settings

Grove Settings is a Single. It holds the settings for the whole fleet. Only the System Manager role reads or changes it.

| Field | Meaning |
|---|---|
| **Pod Geography** | Where every pod serves. If it is blank, no pod is routed. |
| **Pathway Repo** | The GitHub `owner/name` that each box downloads pathway from. A blank value refuses a provision. The version is on each server, not here. |
| **Default Tier** | What a team with no tier runs under, and what an unseen tier name is cloned from. |
| **Usage Retention** | How long a gateway keeps acknowledged usage. The default is `72h`. Grove renders it into the `config.json` of the box when it is set. |
| **Synthetic Session TTL** | How long pathway pins a caller that names no session to one engine. The default `0` balances every such request. |
| **Upstream Keepalive Timeout** | How long pathway keeps an unused upstream connection. If it is blank, pathway keeps its own default. |
| **Pause Projection** | Stops the scheduled projection run. While it is set, Grove refuses a cap check, and thus a mint with a cap and a raise of a cap. |
| **Pause Usage Pull** | Stops the scheduled usage pull and the scheduled pull of the Provider Key Stats. |
| **DNS Provider** | The Cloud Provider (AWS only) whose credentials own the zone of every geography. |
| **ACME Email** | The account email for the certificates. |
| **Service Discovery Token** | What every Monitoring Agent presents. It has at least 16 URL-safe characters, and Grove checks it when it is set. |
| **Metrics Scrape Password** | The password for the metrics endpoints of the boxes. At most 72 bytes. Grove keeps its bcrypt hash, and only the hash goes to a box. |
| **Extra Labels** | A JSON object of labels that every Monitoring Agent adds, for example `{"env": "prod"}`. |
| **Weights Bucket**, **Region** | The S3 bucket of the weights and the compile caches. |
| Engine key pair | **Engine Access Key ID** and **Engine Secret Access Key**: the read keys that an engine gets. |
| Mirror key pair | **Mirror Access Key ID** and **Mirror Secret Access Key**: the write keys for **Mirror Weights To S3** and for the Compile Cache sync. |
| **Central URL**, **Central Token** | With these, Grove asks Central for the datum token of each Region (`grove.infrastructure.datum`). |

A manual run (**Force Sync All**, or a pull that a control client asks for) is not stopped by the two pause fields.

The Central Token is a secret of Grove's own. Grove sends it as `X-Grove-Token` to `central.api.grove.datum_token`.

## Log doctypes

These doctypes own what happened, and to which box. Grove never reads their rows to decide anything. Read them to find out why something happened.

| Doctype | Owns |
|---|---|
| `Pathway Sync` | One sync run: a projection run, a usage pull or a Provider Key Stats pull. [Details](#pathway-sync) |
| `Pathway Sync Row` | One target in that run (child). It names the doctype and the box, because a run reaches a Gateway Server, an Ingress Server or a Gateway Store. |
| `Key Transfer` | One hand-over of a `Grove API Key` between teams. [Details](#key-transfer) |
| `Pod Activity` | One lifecycle call on a Pod, with its trigger, outcome, duration and the error of the provider. [Details](#pod-activity) |

Retention:

- Grove deletes a Pathway Sync, with its rows, 60 days after it was made (`PathwaySync.clear_old_logs`, through Frappe's Log Settings).
- Grove keeps a Key Transfer for good.
- No code deletes a Pod Activity. See the note in [Pod Activity](#pod-activity).

### Pathway Sync

A Pathway Sync is one run of `grove/pathway/`.

- **Sync Type** is `Projection`, `Usage` or `Key Stats`. **Trigger** is `Scheduled` or `Manual`. **Status** is `Success`, `Partial` or `Failed`.
- Each `Pathway Sync Row` holds the box, whether it was reachable, the HTTP status, the duration, a detail, the error and the payload.
- A run that leaves no row writes no document. Examples are a paused scheduled run and a fleet that is already in sync.
- The doctype also gives the advisory lock of a run. The lock is named by the sync type, so two runs of one type never overlap.
- The list view holds **Force Sync All** (System Manager). It enqueues `pathway.projection.full_sync`, the force-push for the whole fleet.

### Key Transfer

A Key Transfer is one hand-over of a `Grove API Key` between teams.

- The row holds the key, the team that it left, the team that it went to, and the title that it had before. `creation` is the time, and `owner` is the user.
- `GroveAPIKey.transfer` inserts the row right after the save that moves the key, in the same request. A refused move leaves no row.
- Grove keeps the row for good, and never reads it to decide anything. The System Manager role can only read a row.
- A call that names the team that already holds the key writes no row.
- Change tracking is off on `Grove API Key`, so a save of a key leaves no Version.

The Usage page uses the rows in three ways:

- It tags the row of a moved key with where the key came from.
- It lists the key, marked Transferred, under the team that it left. It does this with or without usage in the period.
- It offers that team the keys that it handed over, because their usage before the move stays under that team.

### Pod Activity

A Pod Activity is one lifecycle call on a Pod: a spawn attempt, a restart, a stop, a start or a terminate.

- The row holds the event, the trigger, the outcome (`Success` or `Failure`), the attempt number, the start, the end, the duration and a detail.
- The trigger is `Manual` for a button and `Scheduled` for the hourly job. For a failure, the detail is the error.
- `PodProvisioner` writes the row. Grove never reads it to decide anything.
- `hooks.py` lists Pod Activity for log clearing after 60 days, but the doctype has no `clear_old_logs` method. The same is true of Provider Key Stats.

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
- The `deployment` field of a route row does not carry a deployment name. It carries the name of the Model Replica, of the Pod, or the short name of the Ingress Server. It is blank on a vendor row.
- The name says neither the model nor the shape, because `gpus_per_replica` is editable and a name is not.

### Connections badges

A connections badge counts live rows. `grove/notifications.py` names the "open" filter per doctype. The total stays in the count.

- The Machine link of a Network shows the Active rows.
- The Model Replica link of a Model Deployment shows the Active rows.
- The Activity link of a Pod shows the failed rows.

### Buttons

- A long button enqueues its work on the `long` queue, with `frappe.enqueue` or `frappe.enqueue_doc`.
- The worker function carries `@failure.reports_failure`. A crash writes an Error Log and tells the user who clicked.
- With `mark_broken=True`, a crash also sets the doc to Broken. This applies only while the status is Installing or Provisioning, and only if the doctype has a Broken status.
- A button that stops or removes something confirms first: `grove.confirm_call(frm, message, method, args)` (`public/js/confirm_call.js`). The message says what happens. Examples are **Stop**, **Tear Down**, **Terminate**, **Revoke** and **Archive**.
- A button that starts or adds something does not confirm. Examples are **Deploy**, **Start**, **Spawn** and **Place a Replica**.
- Reads stay one click: **Ping**, **Check State**, **GPU Memory**, and **Sync** in the **AWS** group of a Machine.

### Shared form code

Form code that two doctypes share is in `public/js/`. `app_include_js` (hooks.py) lists the files, so every Desk page loads them:

- `confirm_call.js`: `grove.confirm_call`, the **Archive** button and the maintenance prompt.
- `server_buttons.js`: the pathway, TLS, Vector and maintenance buttons of a server form.
- `log_stream.js`: the log pane.
- `gpu_table.js`: the GPU table.
- `resize_server.js`: the resize prompt.

### Child table rows

A child table row names the thing that it is about. Frappe silently drops an `append()` key that is not a field. Thus a row can be saved full of numbers and with no server on it, and no error says so.
