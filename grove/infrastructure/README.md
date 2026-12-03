# grove/infrastructure: boxes and the servers on them

## Purpose

This module holds the Machines that Grove runs on, the servers on those Machines, and the Networks and Geographies that contain them. It also holds the code that builds, names and changes a box. It does not describe what Grove pushes to a box (see [`../README.md`](../README.md)) or how to write a play (see [`../playbooks/README.md`](../playbooks/README.md)).

Main sections:

- [Box names](#box-names)
- [Server base class](#server-base-class)
- [Layout](#layout): the index of files and doctypes
- [File details](#file-details)
- [Doctype details](#doctype-details)
- [Operation](#operation): Archive, Pathway Update and Server Resize
- [Constraints](#constraints)

## Box names

Grove generates each box name. The code is in `grove/naming.py`. A caller that passes a name on insert keeps that name.

- A Machine name is `<prefix><n>-<region>`. The prefix comes from the Machine Type (`NAME_PREFIX`: `gw`, `ing`, `inf`, `mon`, `store`). Grove counts `<n>` per prefix and Region from `tabSeries`. A number is never used again.
- The server document on a Machine takes the name of the Machine.
- The first label has the Region as a suffix. The Region is not a separate DNS level. The reason is that `*.<zone>` covers `gw1-ap-south-1.<zone>` and no deeper name.
- If the Geography of a box has a zone, the box name includes the zone (for example `gw2-ap-south-1.<zone>`). Thus the name shows the domain of the box.
- The ids that Grove gives to pathway (`gateway_id`, `ingress_id`) contain only the first label (`short_name`).
- `Server.autoname` accepts a name of one label, or one label under the zone of the Geography. It refuses any other name.

## Server base class

A doctype for a server on a box extends `Server` (`grove/infrastructure/server.py`). `Server` gives these rules:

- The name of the document is the name of its Machine. If the caller passes a name on insert, that name wins.
- The document calls `run_playbook("x.yml")` with the file name of a playbook. It does not pass a path, a server type or a Machine.
- **Archive** retires the document. See [Archive a box](#archive-a-box).

## Layout

### Files

| File | Owns |
|---|---|
| `server.py` | `Server`: what every doctype for a server on a box shares. This is the name of its Machine, `run_playbook` and **Archive**. |
| `fleet.py` | `NamedHost`, `FleetHost` and `PathwayHost`: the behavior that named fleet boxes share. Also the readers of the pathway repo and release. See [Fleet classes](#fleet-classes). |
| `ansible.py` / `ansible_runner.py` | Runs a playbook against a box and tracks the run as documents. |
| `data_models.py` | `PlayResult`: the play name and the return code that `run_playbook` returns. |
| `runner.py` | `StepHandler`: a document that runs its step rows, one background job at a time. Pathway Update and Server Resize use it. |
| `tls.py` | The wildcard certificate of the zone of each Geography: issue over DNS-01, renew, and push to the boxes of that Geography. |
| `datum.py` | The datum write token for one box, the hourly token renewal, and the roster. See [datum tokens and the roster](#datum-tokens-and-the-roster). |
| `net.py` | Which address one box uses to reach another box: private inside a Network, public in all other cases. |
| `cloud_provider/` | Provider clients, Pod provisioning and reconciliation. See [`cloud_provider/README.md`](cloud_provider/README.md). |

`../monitoring.py` stays at the app root. The reason is that each Monitoring Agent box holds the URL of its `targets` endpoint.

### Doctypes

| Doctype | Owns |
|---|---|
| `Machine` | An on-prem, bare-metal or VM box. A cloud GPU pod is not a Machine: see `Pod`. [Details](#machine). |
| `GPU` | One card of a Machine, and the claim on it. [Details](#gpu). |
| `GPU Type` | One record per card type, and the figures that each card of that type takes from it. [Details](#gpu-type). |
| `GPU Type Alias` | Child table of `GPU Type`: one spelling that a source reported for the card type. |
| `Machine GPU` | Child table: the grid of cards on the Machine form. A read-only mirror of `GPU` that the reconciling scan rewrites, so the two cannot disagree. |
| `Inference Server` | A Machine that serves engines. All access to the hardware goes through it. [Details](#inference-server). |
| `Gateway Server` | A Machine that serves customer traffic. [Details](#gateway-server). |
| `Gateway Store` | The store that the gateways of one Network share. [Details](#gateway-store). |
| `Ingress Server` | The entry point of one VPC. It holds no tenant state. [Details](#ingress-server). |
| `Network` | A VPC, subnet, IGW, route and three security groups. [Details](#network). |
| `Region` | The region code of a provider, its label and its datum routes. [Details](#region). |
| `Geography` | A residency boundary (`in`, `eu`), its public `endpoint` and its own hosted zone. [Details](#geography). |
| `Cloud Provider` | One account and its credentials. |
| `SSH Key` | One public key. Grove puts every SSH Key on each Machine and Pod that it launches. |
| `Monitoring Agent` | The scraper. The exporters on a box only listen. The Monitoring Agent polls them. |

### Operation records

These doctypes record what Grove did to a box. Read them to find the cause of a result.

| Doctype | Owns |
|---|---|
| `Pathway Update` | Deploys one pathway release to selected servers, one server at a time. Its rows are `Pathway Update Server`. See [Pathway Update](#pathway-update). |
| `Server Resize` | Moves one Gateway Server or Gateway Store to a different instance type. Its rows are `Server Resize Step`. See [Server Resize](#server-resize). |
| `Ansible Play` | One playbook run. The callback writes its status. A caller acts on the return code of Ansible, not on this status. |
| `Ansible Task` | One task in a play, created when the task starts. Handler tasks get rows too, or a handler failure leaves a failed play with no row that shows the cause. |

Code reads these records in three cases:

- The worker reads the status of its Ansible Play at the start of each task and at each retry. The status **Stopping**, which the **Stop** button sets, ends the play.
- `task_result` reads the output of one Ansible Task. The GPU scan and the Redis version of a Gateway Store come from it.
- A Pathway Update and a Server Resize run from their own rows. A Pathway Update refuses to start while a different one runs. A Server Resize refuses an insert while the server has a different one that is Pending or Running.

## File details

### Fleet classes

`fleet.py` has three mixin classes. Each one extends the class before it.

| Class | Used by | Gives |
|---|---|---|
| `NamedHost` | Gateway Store | The fleet name and its DNS record, Setup, the Vector install and **Resize Server**. |
| `FleetHost` | Inference Server | The admin URL, **Ping**, the pathway version checks and the fleet certificate deploy. |
| `PathwayHost` | Gateway Server, Ingress Server | `config.json`, maintenance, **Deploy Agent** and the memory limit. |

### datum tokens and the roster

`datum.py` owns the datum write token of a box and the roster.

Box token:

- Central mints the datum write token for one box. Grove asks for it inside the job that writes it to the box.
- Grove does not store the token. Grove stores only its expiry time, as `datum_token_expires_at`.
- An hourly job runs `vector.yml` again on each **Active** box that has `is_vector_setup` set. It selects a box if the token has one day or less left, or if the expiry time is blank.

Roster:

- `push_roster` runs each minute, for each Region that has a **Metrics Endpoint**.
- It posts one `grove_machine_info{machine, status, vector} 1` sample per Machine, under `grove:region-<region>`.
- It posts to the JSON route of the datum of the Region. The sample has the shape that Atlas uses.
- It uses the token that the Region keeps. `Region.ensure_datum_token` asks Central for a new token only when 5 minutes or less remain, or after datum answers 401.

A reader of the roster uses this rule. It expects rows under `grove:<machine>` only from a Machine whose latest roster row shows Active with vector 1. Thus a quiet box that was stopped or terminated is expected. A quiet box that is dead, or that never sent data, is not expected.

For the Vector role, see the Vector and datum section of [`playbooks/README.md`](../playbooks/README.md).

## Doctype details

### Machine

A Machine is an on-prem, bare-metal or VM box. A cloud GPU pod is not a Machine. See `Pod`.

- `gpu_interconnect` (PCIe, NVLink or Mixed) shows how the cards of the box connect to each other. **Scan GPUs** writes it from the output of `nvidia-smi topo -m`. It is a fact about the box, because one card type ships with both connection types. See [Interconnect](doctype/gpu/README.md#interconnect).
- **Scan GPUs** shows only on a Machine that has a public IP and no Cloud Provider. A cloud Machine gets its cards from its instance type, and only while it has no `GPU` record.
- Each minute, `grove.infrastructure.datum.push_roster` sends the status of the box to the datum of its Region. Thus a reader knows that a stopped or terminated box is expected to be quiet. There is no hook per action, so a new action needs no roster code.
- When a Machine becomes Stopped or Pending, Grove sets each **Active** server on it to **Broken**. When it becomes Terminated, Grove sets each **Active** server on it to **Terminated**.

### GPU

One `GPU` record is one card of a Machine, and the claim on it.

`device_id` is the value that Grove gives to `docker run --gpus`. Grove never sets `CUDA_VISIBLE_DEVICES`. A `device_id` has two forms:

- The UUID that `nvidia-smi` reports (`GPU-<uuid>`). It stays the same after a reseat of the card. The index does not.
- The bare index. Grove writes it when it seeds the cards of a cloud box from the instance type, and when `nvidia-smi` reports no UUID.

A scan replaces a bare index with the UUID of the card in the same slot. The form shows **Scan GPUs** only on a Machine without a Cloud Provider. Thus no button replaces the bare index on a cloud box.

`held_by` is the claim. It is a column, and a Model Replica takes it by compare-and-swap. Thus the claim cannot exist longer than the card and cannot name a card that no longer exists. It goes away when a scan prunes the row.

| Model Replica status | Claim |
|---|---|
| `Draft`, `Provisioning`, `Active`, `Broken` | held |
| `Inactive`, `Terminated` | released |

For how Grove names a card, and why a rented box identifies its cards by slot, see [`grove/infrastructure/doctype/gpu/README.md`](doctype/gpu/README.md). For the race between two placements, see [`grove/placement/README.md`](../placement/README.md).

### GPU Type

One `GPU Type` record exists per card type. It holds `vram_gb` and `compute_capability`, and each card of that type takes the two figures from it.

- The name is the name that a person uses for the card (`T4`, `L40S`, `RTX PRO 6000 Blackwell Server Edition`). The name is the display text, so Grove does not make a slug from it.
- `ensure_gpu_type()` removes the leading words `NVIDIA` and `Tesla`. Thus `Tesla T4` from nvidia-smi and `T4` from the instance type of AWS map to one record. It records each spelling that it gets in `aliases`.
- Grove matches an alias before it derives the name. Thus an alias that an operator adds by hand is the only way that `NVIDIA H100 80GB HBM3` resolves to `H100`.
- A source fills `vram_gb` or `compute_capability` only while the figure is 0. No scan overwrites a figure that is set. Thus a correction on this record stays after the next scan. A save of the record writes the two figures onto every card of the type.

For the reasons, see [GPU Type catalogue](doctype/gpu/README.md#gpu-type-catalogue). For how the scheduler uses `compute_capability`, see [Compute capability in the scheduler](../placement/README.md#compute-capability-in-the-scheduler).

### Inference Server

An Inference Server is a Machine that serves engines. All access to the hardware goes through it. A Model Replica talks to its Inference Server, and only the Inference Server knows about a Machine.

On insert, a new Inference Server takes the ingress and the Monitoring Agent of its Network (`default_to_network_singletons`). Grove decides each field alone:

- It fills the field if the Network has exactly one such box that is not Terminated.
- It keeps a value that the operator already set.
- It does not fill the ingress of a Standalone server.
- If the Network has two or more, the operator selects one.

An Inference Server has an ingress in front of it, or it is **Standalone**. It cannot have both, and the ingress must be in the Network of the box. A Standalone server does not use the ingress:

- Gateways dial `https://<short name>.<its geography's zone>` if the Geography has a zone and Grove Settings has a **DNS Provider**. If not, gateways dial `https://<machine IP>`.
- The DNS record follows the flag. Grove writes the record when the flag is ticked and after Setup. Grove removes it when the flag is cleared or the server becomes Terminated.
- Its nginx serves the fleet wildcard certificate after the Geography has one. Before that, it serves the self-signed certificate of the box.
- Certificate renewals reach it through `tls.push_to_proxies`.
- The flag is fixed after Setup. A Standalone server cannot be renamed.

If a server has no ingress and is not Standalone, the document saves and the form shows a banner. Setup refuses.

### Gateway Server

A Gateway Server is a Machine that serves customer traffic. Its short name is `GROVE_GATEWAY_ID` and its DNS label. Its document name is the `SetIdentifier` of its row in the shared DNS set. On a Gateway Server, the Setup button has the label **Provision**.

Store fields:

- `gateway_store` is the store that Provision put pathway on. Provision takes an **Active** store of the Network of the Machine and refuses if there is none. Each deploy keeps the gateway on that store. The field is blank only until the first Provision.
- `is_store_writer` (**Gateway Store Writer**) marks the gateways through which a scheduled run pushes state to a store and runs the usage pull. Grove tries the **Active** writers in name order until one succeeds. A scheduled run does not dial the other gateways of the store.
- If a store has no **Active** writer, the next gateway that Grove provisions or deploys on it becomes a writer.
- Grove writes `last_synced_at` only on a gateway that is not on a store. For a gateway on a store, Grove writes the stamp on the store.

Maintenance: `is_in_maintenance` is the only owner of the maintenance state. **Start Maintenance** and **End Maintenance** run these steps:

1. Grove asks the box for its in-flight state. If the box does not answer, the button fails and nothing changes.
2. Grove sets `is_in_maintenance` on the document. The button can also set **Pause Projection** in Grove Settings.
3. A job writes the flag to `config.json` on the box. It uses `config.yml` and SIGUSR1.
4. The job reads the state back from the box up to 10 times, 1 second apart. If a read does not connect, it reads again.
5. If the box never answers, or keeps the old value, the job fails. The document keeps the new value.

Each play that writes `config.json` includes the flag. Thus a deploy never changes the maintenance state. A gateway in maintenance answers 503 with `Retry-After` to a new request and 503 on `/healthz`.

Cache isolation: **Isolate Caches** and **Share Caches** write `isolate_caches` with the same job. The job reads back only the maintenance state. When `isolate_caches` is on, pathway appends `cachesalt` and `cachekey` to its transforms. This gives one prompt-cache partition per team on the engines and vendors of that box.

Vector:

- Provision also queues the Vector install, which sets `is_vector_setup`. See the Vector and datum section of [`playbooks/README.md`](../playbooks/README.md).
- **Update Vector** runs it again. A box that has no `is_vector_setup` shows **Migrate to Vector** instead. That button also runs `retire_exporter.yml`.
- If `ship_host_metrics` is off, the box sends its logs but not its host metrics. Use this when an agent of the provider already sends the host metrics.

### Gateway Store

A Gateway Store is the store that the gateways of a Network share. Grove expects one per Network but does not enforce it. If a Network has two **Active** stores, Provision of a gateway takes the first one that the query returns.

Access and contents:

- Port 6379 is open to the VPC of that Network and to nothing outside it. A password that Grove generates protects it.
- The store holds one in-flight counter per engine URL that its gateways route to. This counter is what limits a standalone box across gateways.
- The store also holds the state that Grove pushes: keys, teams, groups and routes. Thus if the store is dead, its gateways cannot serve.

Backups:

- Every 5 minutes, Grove ships the RDB of each **Active** store whose Geography has a backup bucket. `backup` runs `redis-cli --rdb` over SSH, and Grove uploads the result.
- The RDB goes to the backup bucket of the Geography, as `gateway-store/<store>/<UTC time>.rdb`. `last_backup_key` on the document points at the newest one.
- A failed backup goes to the Error Log and to a notification.
- No code loads a backup into a store.
- After a process crash or a reboot, the store comes back from the AOF and loses at most 1 second of data.

Redis installation:

- Redis comes from the APT repository of Redis. The `redis_version` of the role names the release line (`~=8.12.0`: the newest 8.12.x).
- Redis runs as `store-redis`. This is a unit, a config and directories that Grove owns: `/etc/store-redis`, `/var/lib/store-redis` and `/var/log/store-redis`. It runs as the `frappe` account.
- The role masks the `redis-server` unit of the packages, and `store-redis` does not use their directories.
- `redis_version` on the document is the release that the box reported after Setup. Only Setup runs the role. See the section about the Redis of a store in [`playbooks/README.md`](../playbooks/README.md).

Sync stamp: `last_synced_at` is the time when a projection run last confirmed, through any writer, that the store holds the desired state. The next projection run builds again only the key buckets saved after that time. A blank stamp builds all of them again.

Vector: Setup also queues the Vector install. The button is **Install Vector** until `is_vector_setup` is set, and then **Update Vector**. `ship_host_metrics` and `is_vector_setup` have the same meaning as on a Gateway Server. On a store, the play also installs the redis exporter with the password of the store, and Vector scrapes the exporter into `redis_*` series.

### Ingress Server

An Ingress Server is the entry point of one VPC. It dials Model Replicas on their private addresses, and it holds no tenant state. Gateways dial it at `https://<short name>.<fleet_zone>` and present its `data_token`. Grove builds these routes only for a Geography that has a `fleet_zone`. A gateway does not verify the certificate of this hop, because `upstream_tls_verify` of pathway is false and Grove passes no value for it.

`is_in_maintenance` works as on a Gateway Server, because both are `fleet.PathwayHost`. Its `config.yml` writes the key. The requests that gateways send through it get 503.

### Network

A Network is a VPC, a subnet, an IGW, a default route, and the proxy, inference and store security groups. Grove creates these resources. It does not only reference them.

Creation:

- Grove selects the address ranges. The VPC gets the first unused /16 of `10.0.0.0/8`, and the subnet gets the first /24 of that /16.
- **Create Network** creates the VPC, the subnet and the IGW. It adds a `0.0.0.0/0` route to the default route table of the VPC. Then it creates the security groups. It refuses a Network that already has a VPC id.
- **Create Security Groups** creates only the groups whose field is blank.

Ingress rules:

| Security group | Port | Open to |
|---|---|---|
| All three | 22 | `0.0.0.0/0`. The sync never changes this rule. |
| Proxy | 80, 443 | `0.0.0.0/0`. The sync never changes this group. |
| Inference | 80, 443 (`FRONT_PORTS`) | The VPC range, the gateways of the Geography, and the Monitoring Agents that scrape a box here. |
| Store | 6379 | The VPC range. |

The rule of the inference group names each source outside the VPC range by its public /32:

- Each Gateway Server of the Geography that is not Terminated. A gateway in the same VPC is also in the list, because it dials the public address of the box.
- Each Monitoring Agent that an Inference Server of this Network names, if the agent is not in this Network and is not Terminated.

Sync: every 5 minutes, `cloud_provider.reconcile.sync_all` syncs the inference and store security groups of every Network that has them. It writes only where AWS differs. **Sync Ingress Rules** does the same immediately.

Ports: the nginx of an inference box listens only on 443, with TLS. The rules open both 80 and 443 to the same sources. The Monitoring Agent scrapes on 443.

### Region

A Region is the region code of a provider and its label. It belongs to one `Geography`. The Geography is fixed after a Network or a Machine names the Region.

The **Monitoring** tab holds the datum of the Region:

- `metrics_url` (**Metrics Endpoint**) is the remote write route. The Monitoring Agent and Vector both use it. There is no fleet-wide fallback.
- `logs_url` (**Logs Endpoint**) is the logs route.
- Each box in the Region sends its data to these two routes.
- `central_region` is the name that Central uses for the region of that datum. Grove asks Central to mint tokens for this name. The region codes of Grove and of Central are different lists.

The Region also keeps the datum token of the roster (`datum_token`, `datum_token_expires_at`). `ensure_datum_token` mints a new one when 5 minutes or less remain.

### Geography

A Geography is a residency boundary (`in`, `eu`). It has a public `endpoint` and its own hosted zone (`fleet_zone`) with the wildcard certificate of that zone.

Zone and certificate:

- **Issue Fleet Certificate** issues the certificate for the zone and `*.<zone>`. The renewal job runs hourly for each Geography that holds a certificate. Grove pushes a changed certificate only to the boxes of that Geography.
- Each box in the Geography has the DNS name `<short name>.<fleet_zone>`.
- The endpoint is one label under that zone, or the zone itself. The certificate covers both.
- `endpoint` and `fleet_zone` are mandatory. Grove checks only that each has the shape of a hostname.
- Grove refuses a change of `endpoint` or `fleet_zone` while the Geography has a Gateway Server that is not Terminated.

Gateways of the Geography:

- They share one DNS set at that endpoint.
- Grove pushes them only the routes from inside the Geography: Model Replicas, ingresses and vendors with this `geography`. If this is the **Pod Geography** of Grove Settings, Grove also pushes every Pod.
- They answer 403 to a key that is pinned to a different Geography.

Other fields:

- One Geography has **Is Default** ticked. If you tick it on one Geography, Grove unticks it on the others. A Grove API Key saved without a Geography is pinned to the default Geography.
- The **Store Backups** tab holds the bucket and the access key for Gateway Store RDBs. Blank means no backups in this Geography.
- Each box has a read-only `geography` that is copied from its Region. Machine sets it in validate. The other doctypes use `fetch_from`.

Some data still leaves the Geography: usage figures go to this Grove site, and every key hash and team name goes to every gateway.

## Operation

### Archive a box

**Archive** refuses while a record depends on the box. Each doctype lists its own dependents in `archive_blockers`:

| Doctype | What blocks Archive |
|---|---|
| Inference Server | Model Replicas on it that are not Terminated |
| Ingress Server | Inference Servers that are routed through it and are not Terminated |
| Monitoring Agent | Inference Servers and Pods that name it and are not Terminated |
| Gateway Server | It is the last gateway of a Region that still has an Ingress Server or Inference Server |
| Gateway Store | Gateways on it that are not Terminated |

If nothing blocks, **Archive** does one of two things:

- For a cloud Machine, it terminates the Machine. The termination sets each **Active** server on the Machine to Terminated. Then Archive sets the server to Terminated if it is not Terminated yet.
- For an on-prem box, it only sets the server to Terminated.

A server that becomes Terminated removes its DNS records. It skips the removal if its address field is blank.

Related rules:

- A cloud Machine launches with **Termination Protection** on, which is the default of the field. While the provider reports it on, Terminate refuses before it releases anything. Thus Archive also refuses. **Disable Termination Protection** on the Machine turns it off.
- To retire a bare-metal Machine that no longer exists, use its own **Terminate** (group **Danger**). It makes no provider call and runs the same cascade.
- When an Inference Server becomes Terminated, Grove also retires its Model Replicas. The box no longer exists, so no teardown play runs. Grove sets each Model Replica to Terminated with port 0, releases its GPU claims and runs `sync_published` on its Model.

### Pathway Update

A Pathway Update deploys one pathway release to selected servers. It deploys to one `Pathway Update Server` row (child table) at a time. It never starts by itself.

Fields:

- The release is typed on the document and is set once, at insert. The **Pathway Repo** of Grove Settings is copied next to it as a read-only value.
- The **Gateways** and **Ingresses** checkboxes are set once. At insert, each one adds every Active server of that type. They also limit the server types that a row can name.
- An operator can add or delete rows at any time when the update is not running. A server can have only one Pending row.
- The update and each row record a start time and an end time.

No release is pinned for the whole fleet. An operator types the Pathway Version of a new server while the server is Pending. Provision installs that version. After that, only a Pathway Update changes it.

**Start** makes these checks:

1. The update has at least one Pending row.
2. No other Pathway Update is running.
3. Grove Settings still names the repo of this update.
4. The servers of the Pending rows are Active.
5. The release is published.

Then **Start** runs `_deploy_agent(release=…)` for each Pending row through `runner.StepHandler`, one row per background job. A deploy that succeeds records the release as the `agent_version` of the server.

**Stop** takes effect between servers. It never stops in the middle of a deploy. The update shows Pending until the current deploy ends, and then Stopped.

If a deploy fails:

1. The update stops with the status Failure. Grove writes the traceback on the document and in the Error Log, and sends a notification.
2. Grove puts the failed server (gateway or ingress) in maintenance, so that an operator can debug it.
3. When the debug is complete, use **End Maintenance** on that server.
4. **Continue** goes on and passes over the failed rows. To try a failed server again, add it as a new row.

**Continue** also starts a Stopped update again. An update that has a failed row ends as Failure.

### Server Resize

A Server Resize moves one Gateway Server or Gateway Store to a different instance type. It runs one `Server Resize Step` row (child table) per background job through `runner.StepHandler`.

To make and run a resize:

1. Create the Server Resize on its own form, or with the **Resize Server** button of the server.
2. Start it with its own **Start** button. **Start** works only when the resize is Pending.

Both entry points show the current type of the box with its architecture, vCPUs and RAM. Both let you select the new type from the types that the box can move to.

- `NamedHost.resize_options` gives the list: same architecture, virtualised, current generation, EBS-rooted, offered in the zone of the Network, no GPUs.
- Grove caches the list of the provider for 6 hours per provider/region/architecture/zone. It reads the current type live.
- `instance_type` is an Autocomplete field that this list fills.
- The `server` picker on the form lists only the servers that are not Terminated.

Insert refuses these cases:

- A server that is Terminated.
- A second resize of the same server while one is Pending or Running.
- A Machine that has no instance, is not Active, or is bare metal.
- The same type.
- A type of a different architecture. The image is fixed.
- A bare-metal type.
- A gateway memory limit that the new RAM cannot hold.

Steps for a gateway:

1. Enter maintenance. If the gateway is already in maintenance, the step is Skipped.
2. Wait until the box reports maintenance on and `in_flight` 0. Grove polls up to 60 times, 5 seconds apart. If a poll does not connect, Grove polls again. If the limit ends, the step fails.
3. Run `stop.yml` to stop pathway.
4. Stop the Machine.
5. Wait until the Machine is Stopped. Grove polls up to 120 times, 5 seconds apart.
6. Change the type at the provider.
7. Start the Machine.
8. Make the server Active again and run `sync_dns_records`. If the public IP changed, sync the security groups of every Network.
9. Wait until pathway answers, with the same limit as step 2.
10. Run `memory.yml` with a restart.
11. Leave maintenance. The step is Skipped if step 1 was Skipped, and the gateway stays in maintenance.

Steps for a store:

1. Put every Active gateway on the store in maintenance, one row per gateway. A gateway that is already in maintenance is Skipped and stays in maintenance.
2. Wait for each of those gateways, as in step 2 for a gateway.
3. Run `stop.yml` to stop redis.
4. Do steps 4 to 8 for a gateway.
5. Run `ping.yml` to check redis.
6. Remove the maintenance from the gateways that step 1 put in maintenance. This is the last step.

During this time, the server shows Broken. Each **Active** server on a stopped Machine becomes Broken.

If a step fails:

1. The resize fails. Grove writes the traceback on the document and in the Error Log, and sends a notification.
2. If the Machine is Stopped, Grove starts it again on the type that it has at that time.
3. If the Machine is Active, Grove makes the server Active again, as in step 8 for a gateway.
4. Grove removes the maintenance that this resize set. Before that, it waits for pathway to answer, for up to 60 polls that are 5 seconds apart.
5. Grove appends to `error` each action that it could not undo.
6. Grove sets each Pending step to Skipped.

Grove never changes the type back.

## Constraints

- Keep a cloud resource id in a read-only `Data` field and write it with `db_set`. Guard the function that creates the resource with a check of that field. `Network.create_network` refuses when the VPC id is set. `Network.create_security_groups` skips each group whose field is set. This is what makes a second run safe.
- A new doctype for a server on a box must extend `Server`. See [Server base class](#server-base-class).
- Do not let an operator type a box name. See [Box names](#box-names).
