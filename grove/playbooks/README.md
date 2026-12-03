# grove/playbooks: how a box is built

## Purpose

This folder holds the Ansible projects that build and change a box. There is one project per kind of box. Grove runs each play in-process from a doctype and records the run in Ansible Play and Ansible Task documents. Grove does not run a play from a shell, and the plays do not compile pathway.

Main sections:

- [How Grove runs a play](#how-grove-runs-a-play)
- [Layout](#layout)
- [Configuration](#configuration)
- [Operation](#operation)
- [Validation](#validation)
- [Constraints](#constraints)
- [Memory limit of pathway](#memory-limit-of-pathway)
- [A store's Redis](#a-stores-redis)
- [Monitoring](#monitoring)

## How Grove runs a play

Grove does not run a play from a shell. A doctype that has a box behind it mixes in `AnsibleHost` and calls `run_playbook`:

```python
self.run_playbook("deploy_agent.yml", extravars={...})
self.run_playbook("exporters.yml", project="Monitoring Agent")   # a shared play
```

A caller names a playbook. A caller does not name a path, a server type or a Machine. Use `project=` only for a play that belongs to one doctype but runs against the boxes of a different doctype.

Then `ansible_runner.run_play` does these steps:

1. It loads the Machine behind the document. If the Machine has no `public_ip`, it refuses to run.
2. It builds a single-host inventory from the Machine (`ssh_user`, `ssh_port`).
3. If the Machine has a `cloud_provider`, it sets `ansible_python_interpreter=/usr/bin/python3`. See [Python interpreter](#python-interpreter).
4. It runs the `PlaybookExecutor` of Ansible in-process with a custom stdout callback. The callback writes the tracking documents during the play, not after it.

This path has no `ansible-playbook` subprocess. `run_play` calls `Ansible.run()`, which returns the Ansible Play document and the return code of Ansible.

### Python interpreter

Cloud GPU images ship more than one Python. Auto-discovery selects one that has no `python3-apt` or cffi, and that crashes the `apt` module. Thus Grove sets the interpreter for a Machine with a `cloud_provider`. Extra-vars have the highest precedence, and an explicit `ansible_python_interpreter` extra-var from the caller still wins.

## Layout

There is one Ansible project per kind of box. Each project has the name of the doctype whose boxes its playbooks run against. `grove.utils.ansible_project_dir("Gateway Server")` returns `playbooks/gateway_server`. Thus a folder name is not a free choice, and you cannot rename a folder freely.

```
playbooks/
  gateway_server/     gateway.yml  deploy_agent.yml  deploy_tls.yml  retire_exporter.yml  config.yml  memory.yml  stop.yml   + config.json.j2, logrotate, systemd/
  ingress_server/     ingress.yml  deploy_agent.yml  config.yml   + config.json.j2, logrotate, systemd/
  inference_server/   provision.yml  serve.yml  reconfigure.yml  container_state.yml  teardown.yml  deploy_tls.yml  mirror_weights.yml
  machine/            grow_root.yml  scan_gpus.yml     - box-level, no role layered on yet
  monitoring_agent/   agent.yml  config.yml  exporters.yml  push_targets.yml  vector.yml
  gateway_store/      store.yml  stop.yml  ping.yml     - Redis only, shared by a Network's gateways
  roles/              grove_user  remove_cloud_user  auditd  dcgm_exporter  node_exporter  fleet_tls  grove_https  install_gateway_agent  openresty  redis  redis_exporter  pathway_memory  vector
```

Ansible searches the `roles/` folder of the project first, and then `playbooks/roles/`. Thus a shared role exists in one place, and any project can name it. No copy and no symlink are necessary.

### Plays that run on the boxes of a different doctype

Some plays are in the project of one doctype but run on the boxes of a different doctype. This is deliberate, because the work is the same on each kind of box.

| Play | Project | Runs on |
|---|---|---|
| `deploy_tls.yml` | `gateway_server/` | Gateway Server and Ingress Server |
| `retire_exporter.yml` | `gateway_server/` | Gateway Server and Ingress Server |
| `exporters.yml` | Monitoring Agent | Inference Server |
| `vector.yml` | Monitoring Agent | Gateway Server, Gateway Store and Ingress Server |

An Ingress Server runs the two `gateway_server/` plays with `project="Gateway Server"`. A standalone Inference Server has its own `deploy_tls.yml`, because its nginx needs a reload and pathway does not.

## Configuration

A play takes its values as extra-vars. The doctype button passes them. A play writes each config file whole from them: see [Extra-vars write config files whole](#extra-vars-write-config-files-whole).

This table lists the variables that this document names:

| Variable | Default | Meaning |
|---|---|---|
| `ansible_python_interpreter` | `/usr/bin/python3` if the Machine has a `cloud_provider` | The Python that Ansible uses on the box. See [Python interpreter](#python-interpreter). |
| `admin_token` | None. It is required. | The admin token for `agent.env`. See [Run a play by hand](#run-a-play-by-hand). |
| `pathway_memory_restart` | Not passed | If `true`, `roles/pathway_memory` restarts pathway. See [Memory limit of pathway](#memory-limit-of-pathway). |
| `redis_version` | `~=8.12.0` | The Redis release line that `roles/redis` installs. See [A store's Redis](#a-stores-redis). |
| `vector_redis_password` | Not passed | The password of the store. If it is passed, `vector.yml` installs `redis_exporter`. See [Redis metrics of a store](#redis-metrics-of-a-store). |
| `vector_unshipped_lines` | Set per box type in `vector_variables` | Rules for log lines that stay on the box. See [Log lines](#log-lines). |

## Operation

### Run a play from Grove

Use the buttons of the doctype. A button passes the extra-vars and records what happened. To read the result, see [Validation](#validation).

### Run a play by hand

Use a shell only if you must. Then do these steps:

1. Run the play from the bench, so that the paths resolve.
2. Pass the same extra-vars that the button passes. `admin_token` is the most important one.

If `admin_token` is absent, the play stops at an assertion. Thus the play does not leave a box that crash-loops.

### Resize a box

Server Resize runs plays before and after a Machine stop and start. For the doctype, see [`grove/infrastructure/README.md`](../infrastructure/README.md).

| Play | What it does |
|---|---|
| `gateway_server/stop.yml` | It stops pathway through systemd. On SIGTERM, pathway does a connection drain. |
| `gateway_store/stop.yml` | It stops Redis through systemd. On SIGTERM, Redis saves the RDB and fsyncs the AOF. |
| `gateway_store/ping.yml` | It waits for Redis to answer. It runs `redis-cli ping` until the answer is `PONG`. |

Notes about the two `stop.yml` plays:

- Each play stops its service before the Machine stops, so the box is idle at that time. Thus the graceful-stop timer of AWS does not run at the same time as a connection drain.
- `gateway_store/stop.yml` does not use `redis-cli SHUTDOWN`, because the `store-redis` unit has `Restart=always`.
- Both units are enabled, so they start again on boot.
- pathway holds no usage to flush. Each request goes to the store when it ends, or to the disk spool of the box if the store refuses it.

## Validation

After a play runs, read these documents:

| Document | Content |
|---|---|
| Ansible Play | One run, with its status and `rc`. `rc == 0` means success. The callers turn the result into **Active** or **Broken**. |
| Ansible Task | One row per task. Grove creates the row when the task starts. |

Handler tasks get an Ansible Task row too. Without that hook, a failure in a handler gives a failed play with no row that shows the cause.

`tests/test_gateway_agent.py` checks the variables of the templates. See [Extra-vars write config files whole](#extra-vars-write-config-files-whole).

## Constraints

Obey these rules when you write or change a play.

### Make each play idempotent

A play must be idempotent. Put a `creates:` guard on each expensive step, such as a generated key or predownloaded weights. The content of a rendered script decides whether a play replaces a container.

### Extra-vars write config files whole

A play writes each config file whole from `extravars`. For example, a play generates `agent.env` from them. If a caller omits one variable, the play does not keep the old value. It writes a blank value. A blank admin token is fatal. A blank hostname is wrong and gives no error.

Thus `tests/test_gateway_agent.py` asserts that the button passes every variable that a template renders.

### Restart or reload

A restart and a reload are different actions. Use the correct one for each change:

| Change | Action | Reason |
|---|---|---|
| `agent.env` (identity and secrets) | Restart | The change makes pathway a different process. |
| `config.json` (tunables) | Reload | pathway reads the file again on `SIGUSR1`. Live token streams continue. |
| A new binary | Reload | pathway hands over to a child process on `SIGHUP`. |

On `SIGHUP`, pathway forks a child. The child inherits the listening sockets and serves immediately, while the old process does a connection drain. Thus **Deploy Agent** does not interrupt traffic.

A changed `agent.env` still causes a restart, because the child reads its environment from systemd, not from the parent.

### Certificate renewal is a file copy

`deploy_tls.yml` ships the fleet wildcard certificate and nothing else. pathway watches the mtime of the file and uses the new certificate on the next handshake.

A restart occurs in one case: a box that was set up before its Geography had a certificate. pathway decides at startup whether to open `:443`. Thus the first certificate run writes the TLS lines into `agent.env` and restarts pathway one time. Each later run finds the lines there.

### Use `systemctl reload-or-restart`

Use `systemctl reload-or-restart`. Do not use `state: reloaded` of the systemd module, because it refuses on an inactive unit. A box with a stopped gateway is the most likely box to receive a new binary. With `state: reloaded`, the deploy fails in the handler: the fix is on disk, but pathway is not started.

### Reconcile the running state

Reconcile the running state, not only the file. A `blockinfile` task that already matches reports unchanged and does not notify its handler again. Thus a setting can be correct in the config file but not active in the process for the life of the box.

For an example, see the task "enforce persistence on the running redis" in `roles/redis`. A Gateway Store runs this role.

### Guard cleanup that can fail

Do not assume that a cleanup step succeeds. Put a guard on a cleanup step whose failure is not fatal. For example, the task that stops OpenResty uses `failed_when: false`, because some boxes never had OpenResty.

### Download the pathway binary

A play downloads the pathway binary. A play does not compile it. pathway is in its own repository. The role `install_gateway_agent` fetches a release and checks it with a `sha256:` checksum.

The Pathway Version of the server selects the release. An operator types it before Provision, and a Pathway Update moves it. Thus a rollback is a Pathway Update that names the older tag. A rollback is not a Grove release.

The one exception is a development deploy. `scripts/dev_deploy_pathway.py` builds a pathway working tree into `<bench>/builds/`. Then it ships the build to one Gateway Server through the same play.

`agent_version` still names the release of the box. The next **Deploy Agent** or Provision puts that release back.

## Memory limit of pathway

The memory limit of pathway is one number in a systemd drop-in. `roles/pathway_memory` writes `pathway.service.d/memory.conf` with two settings:

| Setting | Value | When it takes effect |
|---|---|---|
| `MemoryMax` | The limit that the **Update Memory Limit** button gives. A limit of 0 means the RAM of the box less a 512 MB reserve for everything else on it. | At the `daemon-reload`, on the running process. |
| `GOMEMLIMIT` | 90% of the limit. | At the next restart of pathway, because it is an environment variable. |

The role restarts pathway only if it gets `pathway_memory_restart: true`. **Resize Server** passes it, because the RAM of the box changed. At that time the box is in maintenance and has no request in flight.

These operations write the drop-in:

- Setup writes it.
- On a live box, the **Update Memory Limit** button runs `gateway_server/memory.yml`. The button does the same on an Ingress Server.

The document records the limit only after the play succeeds.

## A store's Redis

`roles/redis` installs Redis from the APT repository of Redis (`packages.redis.io`), not from the Ubuntu repository.

### Redis version

`redis_version` in the role defaults uses the `~=` operator of pip. The value `~=8.12.0` selects the newest 8.12.x release that the repository has, and never 8.14.

`tasks/repository.yml` adds the repository and selects that package. If the repository has no release on that line at or above the floor version, the role fails there. The failure occurs before the role stops anything.

Two stores that were set up on different days can run different patch releases. Thus the `redis_version` of a Gateway Store is the version that the box reported, not the setting. The last task of the role reads it.

### The `store-redis` unit

The packages supply only the binary. Redis runs as `store-redis`. Grove owns this unit and its files, and the unit runs as the `frappe` account.

| Item | Path | Notes |
|---|---|---|
| Unit | `/etc/systemd/system/store-redis.service` | |
| Config | `/etc/store-redis/redis.conf` | The role writes the whole file from `templates/redis.conf.j2`. A setting that the file does not set has the Redis default. |
| Data | `/var/lib/store-redis` | |
| Log | `/var/log/store-redis/redis.log` | Vector reads it through the `frappe` group. |

If the config or the unit changes, the role restarts Redis. The role also checks persistence on the running server.

### The packaged `redis-server` unit

The role masks the `redis-server` unit of the packages, before the install that starts it. Without the mask, that unit starts on port 6379 at every boot and every install. It runs as `redis`, on the config and data of the packages. A mask that is set by hand stays through package upgrades.

Grove does not use the package directories `/etc/redis`, `/var/lib/redis` and `/var/log/redis`. The install scripts chown them back to `redis` every time.

### Stores with the packaged Redis

Only Setup (`store.yml`) runs the role. Thus a new store gets `store-redis`. A store that was set up before this role keeps the packaged Redis. Nothing moves such a store, and Setup is available only on a **Pending** or **Broken** store.

The role is not for such a store:

- The role copies no data.
- The packaged Redis still holds port 6379, so `store-redis` fails to start.

For such a store, these differences apply:

- The backups and the log shipping still read the packaged paths. `CONFS` and `LOGS` in `gateway_store.py` name both sets of paths.
- `stop.yml`, which Server Resize runs, names `store-redis` and finds nothing to stop there.

## Monitoring

Two tools collect metrics and logs from the boxes:

| Box | Tool |
|---|---|
| Inference Server | vmagent scrapes the exporters of the box. See [Target discovery](#target-discovery) and [Scraped boxes](#scraped-boxes). |
| Gateway Server, Gateway Store, Ingress Server | Vector pushes host metrics and logs to datum. See [Vector and datum](#vector-and-datum). |

### Target discovery

Each fleet has one vmagent (`monitoring_agent/agent.yml`) on its own box. vmagent holds no target list. It asks Grove for the boxes, engines and pods that name this Monitoring Agent (`grove.monitoring.targets`, http_sd). It asks again on the interval. Thus a deploy or a new box appears without a new play run.

If the site runs in developer mode (`is_pushing_targets`), Grove writes the lists onto the box instead (file_sd, `push_targets.yml`). This mode is for a Grove that the box cannot reach: the URL of a development site is a laptop. The entries and the labels are the same (`machine`, `region`, `server`, `engine`). However, the lists are a snapshot. They go stale until you press **Push Targets** again.

The Monitoring Agent box installs its own node_exporter, bound to localhost, because no Setup play installs one there. vmagent scrapes its own box.

### Scraped boxes

vmagent scrapes only Inference Servers. A Gateway Server, Gateway Store or Ingress Server ships its host metrics with Vector instead, and has no exporter that the fleet scrapes. See [Vector and datum](#vector-and-datum). The `redis_exporter` of a store is bound to localhost, and the Vector of that store reads it.

An Inference Server answers on one port. It publishes its exporters again as paths behind that port (`/metrics/node`, `/metrics/gpu`). Thus the box needs no open port except 22 and that port. The exporters still listen on ports 9100 and 9400, but not from outside the box.

These rules protect the targets:

- Every target is HTTPS on the TLS front of the box, with a self-signed certificate. Thus both scrape jobs skip verification. The scrape is encrypted, but the box is not authenticated.
- Only the host job authenticates. The two exporter paths are behind basic auth, because an exporter answers any client that reaches it.
- The basic auth password is the Scrape Password. The **Update Scrape Auth** button of the Inference Server rotates it through `exporters.yml`.
- The `/metrics` of an engine, under `/e/<slug>/`, has no guard. The auth middleware of vLLM covers `/v1`, not `/metrics`.

### Vector and datum

Every Gateway Server, Gateway Store and Ingress Server runs Vector. The play is `monitoring_agent/vector.yml`, and the shared role is `roles/vector`. The role installs a pinned deb and uses the unit of the package.

Vector pushes to datum, the write service in front of ClickHouse. It uses the two routes that the **Monitoring** tab of the Region names:

| Region field | Data | Format |
|---|---|---|
| **Metrics Endpoint** | `host_metrics` and the `internal_metrics` of Vector | Prometheus remote write |
| **Logs Endpoint** | The log files of the box. See [Log lines](#log-lines). | datum log lines |

### Log lines

Vector reads these files:

- On a pathway box, every `/var/log/pathway/*.log`. `payload.log` is one of them. Vector is in the group of the Grove user to read them.
- On a store, every `/var/log/store-redis/*.log` and `/var/log/redis/*.log` (`LOGS` in `gateway_store.py`). Vector is in the `adm` group to read the packaged path.

The retention of the `payload.log` lines is the retention of datum, not the 7-day rotation on the box. A `payload.log` line can be longer than the 100 KiB default of Vector. Thus the file source reads up to 8 MiB per line, which is below the 12 MiB body that datum takes.

Each box type names its log files and its rules in `vector_variables`:

- A pathway box names its three logs. Its rule keeps `access.log` lines with `path` `/healthz` on the box.
- A store names the log of Redis.

A datum log line has `ts`, `product: grove`, `service`, `source`, `level`, `message` and attributes:

- `service` is the log directory.
- `source` is the file name.

Vector parses the slog JSON of pathway:

- `level` is the `level` of the line, as pathway wrote it.
- `message` is the `msg` of the line.
- Every other key is an attribute. Groups are flattened with `_`. Prompts and outputs ship whole.
- The attributes also hold `host`, `server`, `machine` and `region`.

pathway writes the level names of datum: `info`, `warning` and `error`. datum answers 422 to a batch that holds a level that it does not name, and `warn` is one of those. Vector then drops the whole batch.

Some lines get special handling:

- A line that is not JSON keeps the 8 KiB message cap of datum. Vector ships the whole line as the attribute `line`.
- A line that a `vector_unshipped_lines` rule matches stays on the box. A rule matches by file, key and values.

### Batches and buffers

- Batches stay below the 10,000 cap of datum.
- Each sink flushes one time per minute. datum takes 12 writes per minute for each token and route.
- The logs sink also flushes at 32 MB and sends one request every 6 seconds. Thus a burst of large payload lines waits in the disk buffer, and datum does not answer 429.
- Sink healthchecks are off, because datum answers 405 to a GET.
- Each sink keeps a disk buffer, because datum buffers nothing. If the buffer is full, the sink drops the newest event and does not stall the sources.

### Host metrics

Host metrics arrive as `host_*` series, not as the `node_*` series of node_exporter.

- The collectors are cpu, disk, filesystem, load, host, memory, network and tcp.
- The per-process and per-cgroup collectors are off. They were four fifths of the volume.
- Snap loop devices, squashfs mounts and the loopback are excluded.

### Redis metrics of a store

On a Gateway Store, the same play installs the `redis_exporter` of oliver006 with the role `roles/redis_exporter`:

- The exporter listens on localhost, port 9121.
- It takes the password of the store from `vector_redis_password`.
- Its env file is for root only.
- Its unit is a `DynamicUser` unit.

Vector scrapes the exporter (`prometheus_scrape`) into the same remote write as `redis_*` series. The series are memory against maxmemory, clients, evictions, ops, hit ratio, bgsave and AOF status.

If no password is passed, there is no exporter and no scrape.

### Box token for datum

The token that Vector sends is a datum token. It is a JWT that Central signs for one `resource_id` (`grove:<machine>`).

- The token is valid for as long as Central says (`expires_in`, 7 days today). It cannot be revoked.
- The token is addressed to the `central_region` of the Region. This is the name that Central uses for the Region.
- Grove mints the token from Central inside the job (`grove.infrastructure.datum.mint_token`). The settings for Central are in the Central section of Grove Settings.
- Grove stores only the time when the token runs out (`datum_token_expires_at`).
- `grove.infrastructure.datum.refresh_tokens` runs every hour. It runs the play again on every box with `is_vector_setup` whose token has a day or less left.

### Install, update and migrate Vector

- Setup chains the play as its own job.
- **Install Vector** runs the play again by hand. After the first install, the button is **Update Vector**.
- A Gateway Server or Ingress Server that was set up before Vector shows **Migrate to Vector** instead, until `is_vector_setup` is set.

**Migrate to Vector** does these steps:

1. It runs `vector.yml`.
2. It runs `gateway_server/retire_exporter.yml`. This play stops and removes the node_exporter and the scrape htpasswd that the old play installed.

Vector comes first, so that the box is never without monitoring.

If `ship_host_metrics` is off, Vector drops the `host_metrics` source and nothing else. The Pilot of an Atlas machine already ships host metrics, and nothing else ships the logs.

### Roster

datum keeps no roster. Thus a quiet `resource_id` looks the same if the box died or if Grove took the box down. Grove writes the roster itself, in the same way as Atlas (`atlas_metal_server_info`).

Every minute, `grove.infrastructure.datum.push_roster` posts one `grove_machine_info{machine, status, vector} 1` per Machine to the datum of each Region:

- The samples go under `grove:region-<region>`.
- The samples go to the JSON route, which is beside the remote-write route.
- `vector` is 1 if a box with `is_vector_setup` pushes under `grove:<machine>`.

The rule for a reader (Insights) has two steps:

1. The expected Machines are those whose latest roster row reads Active with `vector` 1.
2. Alert on an expected Machine that has no row of its own in the last few minutes.

Results of this rule:

- A Stopped or Terminated Machine is not in the expected set.
- An Active box that never shipped is in the expected set. Thus a broken pipeline shows.
- There is no hook per action. Thus a new action, such as a resize job, needs no change.

Grove keeps the token of the roster. `Region.ensure_datum_token` holds it on the Region (`datum_token`, encrypted, with `datum_token_expires_at`). It asks Central again only when five minutes are left, or after datum answers 401. It does not ask every minute.
