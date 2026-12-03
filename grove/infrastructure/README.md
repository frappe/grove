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

Grove generates each box name. An operator does not type it. The code is in `grove/naming.py`.

- A Machine name is `<prefix><n>-<region>`. The prefix comes from the Machine Type (`NAME_PREFIX`). Grove counts `<n>` per Region from `tabSeries`.
- The server document on a Machine takes the name of the Machine.
- The first label has the Region as a suffix. The Region is not a separate DNS level. The reason is that `*.<zone>` covers `gw1-ap-south-1.<zone>` and no deeper name.
- If the Geography of a box has a zone, the box name includes the zone (for example `gw2-ap-south-1.<zone>`). Thus the name shows the domain of the box.
- Request ids and pathway ids contain only the first label (`short_name`).
- A box that has only a short name keeps that name.

## Server base class

A doctype for a server on a box extends `Server` (`grove/infrastructure/server.py`). `Server` gives these rules:

- The name of the document is the name of its Machine. If the caller passes a name on insert, that name wins.
- The document calls `run_playbook("x.yml")` with the file name of a playbook. It does not pass a path, a server type or a Machine.
- `Archive` retires the document. See [Archive a box](#archive-a-box).

## Layout

### Files

| File | Owns |
|---|---|
| `server.py` | `Server`: what every doctype for a server on a box shares. This is the name of its Machine, `run_playbook` and `Archive`. |
| `fleet.py` | The behavior that is the same for each named fleet box (Gateway Server, Ingress Server). Also the readers of the fleet-wide settings. |
| `ansible.py` / `ansible_runner.py` | Runs a playbook against a box and tracks the run as documents. |
| `runner.py` | `StepHandler`: a document that runs its step rows, one background job at a time. Pathway Update and Server Resize use it. |
| `tls.py` | The wildcard certificate of the zone of each Geography: issue over DNS-01, renew, and push to the boxes of that Geography. |
| `datum.py` | The datum write token for one box, the hourly token renewal, and the roster. See [datum tokens and the roster](#datum-tokens-and-the-roster). |
| `net.py` | Which address one box uses to reach another box: private inside a Network, public in all other cases. |
| `cloud_provider/` | Provider clients, provisioning and reconciliation. See [`cloud_provider/README.md`](cloud_provider/README.md). |

`../monitoring.py` stays at the app root. The reason is that each Monitoring Agent box holds the URL of its `targets` endpoint.

### Doctypes

| Doctype | Owns |
|---|---|
| `Machine` | An on-prem, bare-metal or VM box. A cloud GPU pod is not a Machine: see `Pod`. [Details](#machine). |
| `GPU` | One physical card or MIG slice, and the claim on it. [Details](#gpu). |
| `GPU Type` | One record per card type, and the figure that each card of that type reports. [Details](#gpu-type). |
| `Machine GPU` | Child table: the grid of cards on the Machine form. A read-only mirror of `GPU` that the reconciling scan rewrites, so the two cannot disagree. |
| `Inference Server` | A Machine that serves engines. All access to the hardware goes through it. [Details](#inference-server). |
| `Gateway Server` | A Machine that serves customer traffic. [Details](#gateway-server). |
| `Gateway Store` | The store that the gateways of one Network share. There is one store per Network. [Details](#gateway-store). |
| `Ingress Server` | The entry point of one VPC. It holds no tenant state. [Details](#ingress-server). |
| `Network` | A VPC, subnet, IGW, route table and three security groups. [Details](#network). |
| `Region` | The region code of a provider and its label, and which gateways are in it. [Details](#region). |
| `Geography` | A residency boundary (`in`, `eu`), its public `endpoint` and its own hosted zone. [Details](#geography). |
| `Cloud Provider` | One account and its credentials. |
| `SSH Key` | The keypair that Grove provisions a box with. |
| `Monitoring Agent` | The scraper. The exporters on a box only listen. The Monitoring Agent polls them. |

### Operation records

These doctypes record what Grove did to a box. They are append-only. No code reads them to make a decision. Read them to find the cause of a result.

| Doctype | Owns |
|---|---|
| `Pathway Update` | Deploys one pathway release to selected servers, one server at a time. See [Pathway Update](#pathway-update). |
| `Server Resize` | Moves one Gateway Server or Gateway Store to a different instance type. See [Server Resize](#server-resize). |
| `Ansible Play` | One playbook run. The callback writes its status, so the status is best-effort. A caller acts on the rc of Ansible, never on this status. |
| `Ansible Task` | One task in a play, created when the task starts. Handler tasks get rows too, or a handler failure leaves a failed play with no row that shows the cause. |

## File details

### datum tokens and the roster

`datum.py` owns the datum write token of a box and the roster.

Box token:

- Central mints the datum write token for one box. Grove asks for it inside the job that writes it to the box.
- Grove does not store the token. Grove stores only its expiry time, as `datum_token_expires_at`.
- An hourly job runs `vector.yml` again on each box whose token has one day left.

Roster:

- `push_roster` runs each minute.
- It posts one `grove_machine_info{machine, status, vector} 1` sample per Machine, under `grove:region-<region>`.
- It posts to the JSON route of the datum of each Region. The sample has the shape that Atlas uses.
- It uses the token that the Region keeps. `Region.ensure_datum_token` asks Central for a new token only when 5 minutes remain, or after datum answers 401.

A reader of the roster uses this rule. It expects rows under `grove:<machine>` only from a Machine whose latest roster row shows Active with vector 1. Thus a quiet box that was stopped or terminated is expected. A quiet box that is dead, or that never sent data, is not expected.

For the Vector role, see the Vector and datum section of [`playbooks/README.md`](../playbooks/README.md).

## Doctype details

### Machine

A Machine is an on-prem, bare-metal or VM box. A cloud GPU pod is not a Machine. See `Pod`.

- `gpu_interconnect` (PCIe, NVLink or Mixed) shows how the cards of the box connect to each other. **Scan GPUs** writes it from the output of `nvidia-smi topo -m`. It is a fact about the box, because one card type ships with both connection types. See [Interconnect](doctype/gpu/README.md#interconnect).
- Each minute, `grove.infrastructure.datum.push_roster` sends the status of the box to the datum of its Region. Thus a reader knows that a stopped or terminated box is expected to be quiet. There is no hook per action, so a new action needs no roster code.

### GPU

One `GPU` record is one physical card or one MIG slice, and the claim on it.

`device_id` is the value that Grove gives to `docker run --gpus`. Grove never uses `CUDA_VISIBLE_DEVICES`. A `device_id` stays the same after a reseat of the card. The index does not. A `device_id` has three forms:

- `GPU-<uuid>` for a whole card.
- `MIG-<uuid>` for a slice. A slice has no index.
- The bare index, on a cloud box that Grove seeded before a driver existed. A scan replaces it.

`held_by` is the claim. It is a column, and a Model Replica takes it by compare-and-swap. Thus the claim cannot exist longer than the card and cannot name a card that no longer exists. It goes away when a scan prunes the row.

| Model Replica status | Claim |
|---|---|
| `Draft`, `Provisioning`, `Active`, `Broken` | held |
| `Inactive`, `Terminated` | released |

For how Grove names a card, and why a rented box identifies its cards by slot, see [`grove/infrastructure/doctype/gpu/README.md`](doctype/gpu/README.md). For the race between two placements, see [`grove/placement/README.md`](../placement/README.md).

### GPU Type

One `GPU Type` record exists per card type. It holds the figure that each card of that type reports.

- The name is the name that a person uses for the card (`T4`, `L40S`, `RTX PRO 6000 Blackwell Server Edition`). The name is the display text, so Grove does not make a slug from it.
- `ensure_gpu_type()` removes the GPU vendor word. Thus `Tesla T4` from nvidia-smi, `T4` from AWS and `NVIDIA T4` from RunPod map to one record. It records each spelling that it gets in `aliases`.
- Grove matches an alias before it derives the name. This is the only way that `NVIDIA H100 80GB HBM3` resolves to `H100`.
- The first scan sets `vram_gb`, and no scan overwrites it. Thus a correction on this record stays after the next scan, and the whole fleet follows it.

For the reasons, see [GPU Type catalogue](doctype/gpu/README.md#gpu-type-catalogue).

### Inference Server

An Inference Server is a Machine that serves engines. All access to the hardware goes through it. A Model Replica talks to its Inference Server, and only the Inference Server knows about a Machine.

A new Inference Server takes the only ingress and the only Monitoring Agent of its Network (`default_to_network_singletons`). This applies when the Network has exactly one of each. If the Network has two or more, the operator selects one.

An Inference Server has an ingress in front of it, or it is **Standalone**. A Standalone server does not use the ingress:

- Gateways dial `<short name>.<its geography's zone>`. The DNS record follows the flag.
- Its nginx serves the fleet wildcard certificate.
- Certificate renewals reach it through `tls.push_to_proxies`.

If a server has no ingress and is not Standalone, the document saves and the form shows a banner. Setup refuses.

### Gateway Server

A Gateway Server is a Machine that serves customer traffic. Its name is used in three places: as `GROVE_GATEWAY_ID`, as its DNS label, and as the first part of each request id that it writes.

Store fields:

- `gateway_store` is the store that Setup put pathway on. Each deploy keeps the gateway on that store. The field is blank only until the first Setup. On a Gateway Server, the button for Setup is **Provision**.
- `is_store_writer` marks the gateways through which Grove pushes state to a store and runs the usage pull. Grove tries them in name order. The other gateways only read the store.
- Grove writes `last_synced_at` only on a gateway that is not on a store. For a gateway on a store, Grove writes the stamp on the store.

Maintenance: `is_in_maintenance` is the only owner of the maintenance state. **Start Maintenance** and **End Maintenance** run these steps:

1. Grove writes the flag to `config.json` on the box. It uses `config.yml` and SIGUSR1.
2. Grove reads the state back from the box for up to 10 seconds. If a read does not connect, Grove reads again.
3. If the box never answers, or keeps the old value, the result is an error.

Each play that writes `config.json` includes the flag. Thus a deploy never changes the maintenance state.

Cache isolation: **Isolate Caches** and **Share Caches** write `isolate_caches` in the same way. When it is on, pathway appends `cachesalt` and `cachekey` to its transforms. This gives one prompt-cache partition per team on the engines and vendors of that box.

Vector:

- Setup also runs Vector and sets `is_vector_setup`. See the Vector and datum section of [`playbooks/README.md`](../playbooks/README.md).
- **Update Vector** runs it again. A box that was set up before Vector shows **Migrate to Vector** instead.
- If `ship_host_metrics` is off, the box sends its logs but not its host metrics. Use this when an agent of the provider already sends the host metrics.

### Gateway Store

A Gateway Store is the one store that the gateways of a Network share. There is one per Network.

Access and contents:

- Port 6379 is open to the VPC of that Network and to nothing outside it. A password that Grove generates protects it.
- The store holds one in-flight counter per Model Replica. This counter is what limits a standalone box across gateways.
- The store also holds the keys that its gateways use. Thus if the store is dead, its gateways cannot serve.

Backups:

- Grove ships the RDB of the store every 5 minutes. `backup` runs `redis-cli --rdb` over SSH, and Grove uploads the result.
- The RDB goes to the backup bucket of the Geography, under `gateway-store/<store>/`. `last_backup_key` on the document points at the newest one.
- No code loads a backup into a store at this time. The restore is to be drafted again.
- After a process crash or a reboot, the store comes back from the AOF and loses at most 1 second of data.

Redis installation:

- Redis comes from the APT repository of Redis. The `redis_version` of the role names the release line (`~=8.12.0`: the newest 8.12.x).
- Redis runs as `store-redis`. This is a unit, a config and directories that Grove owns: `/etc/store-redis`, `/var/lib/store-redis` and `/var/log/store-redis`. It runs as the `frappe` account.
- The `redis-server` unit of the packages is masked, and their directories are not used.
- `redis_version` on the document is the release that the box reported after Setup. Only Setup runs the role. See the section about the Redis of a store in [`playbooks/README.md`](../playbooks/README.md).

Sync stamp: `last_synced_at` is the time when a projection run last confirmed, through any writer, that the store holds the desired state. The next projection run builds again only the key buckets saved after that time. A blank stamp builds all of them again.

Vector works as on a Gateway Server. Setup also runs it, **Install Vector** runs it again, and `ship_host_metrics` and `is_vector_setup` have the same meaning. On a store, the play also installs the redis exporter with the password of the store. Vector scrapes the exporter. The `redis_*` series give memory, clients, evictions and persistence.

### Ingress Server

An Ingress Server is the entry point of one VPC. Gateways dial it by name over a verified certificate. It dials Model Replicas on their private addresses. It holds no tenant state.

`is_in_maintenance` works as on a Gateway Server, because both are `fleet.PathwayHost`. Its `config.yml` writes the key. The requests that gateways send through it get 503.

### Network

A Network is a VPC, a subnet, an IGW, a route table, and the proxy, inference and store security groups. Grove creates these resources. It does not only reference them.

Ingress rules:

- Boxes in one VPC reach each other: ports 80 and 443 of an inference box, and port 6379 of a store.
- From outside the VPC, an inference box accepts only the gateways of its Geography and the Monitoring Agents that scrape it. The rule names each one by its public /32.

Sync: `cloud_provider.reconcile.sync_all` syncs the security groups of every Network again every 5 minutes. It writes only where AWS differs. **Sync Ingress Rules** does the same immediately.

Ports: the front of an inference box is moving from 443 to plain HTTP on 80. The hop is inside the fleet, and nothing verified the self-signed certificate. Thus the rules open both ports (`FRONT_PORTS`) until every box has moved. Then 443 closes. A box in the proxy security group keeps 443, because it faces customers and holds a real certificate.

### Region

A Region is the region code of a provider and its label, and the gateways that are in it. It belongs to one `Geography`. The Geography is fixed after a Network or a Machine names the Region.

The **Monitoring** tab holds the datum of the Region:

- `metrics_url` is the remote write route. The Monitoring Agent and Vector both use it. There is no fleet-wide fallback.
- `logs_url` is the logs route.
- Each box in the Region sends its data to these two routes.
- `central_region` is the name that Central uses for the region of that datum. Grove asks Central to mint tokens for this name. The region codes of Grove and of Central are different lists.

The Region also keeps the datum token of the roster (`datum_token`, `datum_token_expires_at`). `ensure_datum_token` mints a new one when 5 minutes remain.

### Geography

A Geography is a residency boundary (`in`, `eu`). It has a public `endpoint` and its own hosted zone (`fleet_zone`) with the wildcard certificate of that zone.

Zone and certificate:

- **Issue Fleet Certificate** issues the certificate. The renewal runs hourly per Geography, and Grove pushes it only to the boxes of that Geography.
- Each box in the Geography has the name `<box>.<fleet_zone>`.
- The endpoint is one label under that zone, or the zone itself. The certificate covers both.
- Grove checks only that the endpoint has the shape of a hostname. The endpoint is blank until the operator fills it.

Gateways of the Geography:

- They share one DNS set at that endpoint.
- Grove pushes them only the routes from inside the Geography: Model Replicas, ingresses and vendors with this `geography`. If this is the Pod Geography, Grove also pushes every Pod.
- They answer 403 to a key that is pinned to a different Geography.

Other fields:

- One Geography has **Is Default** ticked. If you tick it on one Geography, Grove unticks it on the others. A Grove API Key saved without a Geography is pinned to the default Geography.
- The **Store Backups** tab holds the bucket and the Put/Get key for Gateway Store RDBs. Blank means no backups in this Geography.
- Each box has a read-only `geography` that is copied from its Region. Machine sets it in validate. The other doctypes use `fetch_from`.

Some data still leaves the Geography: token counts go to this Grove site, and every key hash and team name goes to every gateway.

## Operation

### Archive a box

`Archive` refuses while a record depends on the box. Each doctype lists its own dependents in `archive_blockers`:

| Doctype | What blocks Archive |
|---|---|
| Inference Server | Model Replicas on it |
| Ingress Server | Boxes that are routed through it |
| Monitoring Agent | Its targets |
| Gateway Server | It is the last gateway of a Region that still serves |
| Gateway Store | Gateways that are still on it |

If nothing blocks, `Archive` does one of two things:

- For a cloud Machine, it terminates the Machine. The cascade of the termination marks the row Terminated and removes its DNS records.
- For an on-prem box, it only retires the row.

Related rules:

- A cloud Machine launches with Termination Protection on. While the provider reports it on, Terminate refuses before it releases anything. Thus Archive also refuses. A button on the Machine turns it off.
- To retire a bare-metal Machine that no longer exists, use its own `Terminate`. It makes no provider call and runs the same cascade.
- When an Inference Server becomes Terminated, Grove also retires its Model Replicas. The box no longer exists, so no teardown play runs. Grove retires only the Model Replica rows (status and port).

### Pathway Update

A Pathway Update deploys one pathway release to selected servers. It deploys to one `Pathway Update Server` row (child table) at a time. It never starts by itself.

Fields:

- The release is typed on the document and is set once, at insert. The Repo of Grove Settings is copied next to it as a read-only value.
- The **Gateways** and **Ingresses** checkboxes are set once. At insert, each one adds every Active server of that type. They also limit the server types that a row can name.
- An operator can add or delete rows at any time when the update is not running.
- The update and each row record a start time and an end time.

No release is pinned for the whole fleet. An operator types the Pathway Version of a new server while the server is Pending. Provision installs that version. After that, only a Pathway Update changes it.

**Start** makes these checks:

1. No other Pathway Update is running.
2. Grove Settings still names the repo of this update.
3. The Pending servers are Active.
4. The release is published.

Then **Start** runs `_deploy_agent(release=…)` for each Pending row through `runner.StepHandler`. This records the release as the `agent_version` of the server.

**Stop** takes effect between servers. It never stops in the middle of a deploy.

If a deploy fails:

1. The update stops. Grove writes the traceback on the document and in the Error Log, and sends a notification.
2. Grove puts the failed server (gateway or ingress) in maintenance, so that an operator can debug it.
3. When the debug is complete, use **End Maintenance** on that server.
4. **Continue** goes on and passes over the failed rows. To try a failed server again, add it as a new row.

### Server Resize

A Server Resize moves one Gateway Server or Gateway Store to a different instance type. It runs one `Server Resize Step` row (child table) per background job through `runner.StepHandler`.

To make and run a resize:

1. Create the Server Resize on its own form, or with the **Resize Server** button of the server.
2. Start it with its own **Start** button. **Start** works only when the resize is Pending.

Both entry points show the current type of the box with its architecture, vCPUs and RAM. Both let you select the new type from the types that the box can move to.

- `NamedHost.resize_options` gives the list: same architecture, virtualised, current generation, EBS-rooted, offered in the zone of the Network, no GPUs.
- Grove caches the list of the provider for 6 hours per provider/region/architecture/zone. It reads the current type live.
- `instance_type` is an Autocomplete field that this list fills.
- A resize is possible for any server that is not Terminated. The `server` picker on the form lists only those servers.

Insert refuses these cases:

- A type of a different architecture. The image is fixed.
- A bare-metal type.
- The same type.
- A box that is not running.
- A gateway memory limit that the new RAM cannot hold.
- A second resize of the same server.

Steps for a gateway:

1. Enter maintenance.
2. Wait until the box reports maintenance on and `in-flight` 0. The limit is 5 minutes. If a poll does not connect, Grove polls again.
3. Run `stop.yml` to stop pathway.
4. Stop the Machine.
5. Wait until the Machine is Stopped.
6. Change the type at the provider.
7. Start the Machine.
8. Make the server Active again on its addresses (DNS, health check, security groups).
9. Wait for pathway.
10. Run `memory.yml` with a restart.
11. Leave maintenance.

Steps for a store:

1. Put every Active gateway on the store in maintenance, one row per gateway. A gateway that is already in maintenance is Skipped and stays in maintenance.
2. Wait for each of those gateways, as in step 2 for a gateway.
3. Run `stop.yml` to stop redis.
4. Do steps 4 to 8 for a gateway.
5. Run `ping.yml` to check redis.
6. Remove the maintenance from the gateways. This is the last step.

During this time, the server shows Broken. Every dependent of a stopped Machine always shows Broken.

If a step fails:

1. The resize fails. Grove writes the traceback on the document and in the Error Log, and sends a notification.
2. Grove starts the box again on the type that it has at that time.
3. Grove puts the server back.
4. Grove removes the maintenance that this resize set, after pathway answers. The wait has a limit.
5. Grove appends to `error` each action that it could not undo.

Grove never changes the type back.

## Constraints

- Keep a cloud resource id in a read-only `Data` field and write it with `db_set`. Guard the function that creates the resource with `if self.<id>: return` (see `Network.create_network`). This is what lets provisioning run again safely.
- A new doctype for a server on a box must extend `Server`. See [Server base class](#server-base-class).
- Do not let an operator type a box name. See [Box names](#box-names).
