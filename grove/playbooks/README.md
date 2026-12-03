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
2. It builds a single-host inventory from the Machine (`public_ip`, `ssh_user` or `root`, `ssh_port` or 22).
3. If the Machine has a `cloud_provider`, it sets `ansible_python_interpreter=/usr/bin/python3`. See [Python interpreter](#python-interpreter).
4. It runs the `PlaybookExecutor` of Ansible in-process with a custom stdout callback. The callback writes the tracking documents during the play, not after it.

This path has no `ansible-playbook` subprocess. `run_play` calls `Ansible.run()`, which returns the Ansible Play document and the return code of Ansible. `run_playbook` returns a `PlayResult`: the name of the Ansible Play and the return code.

### Python interpreter

Cloud GPU images ship more than one Python. Auto-discovery selects one that has no `python3-apt` or cffi, and that crashes the `apt` module. Thus Grove sets the interpreter for a Machine with a `cloud_provider`. Grove passes it as an extra-var, and an explicit `ansible_python_interpreter` extra-var from the caller still wins.

## Layout

There is one Ansible project per kind of box. Each project has the name of the doctype whose boxes its playbooks run against. `grove.utils.ansible_project_dir("Gateway Server")` returns `playbooks/gateway_server`. Thus a folder name is not a free choice, and you cannot rename a folder freely.

```
playbooks/
  gateway_server/     gateway.yml  deploy_agent.yml  deploy_tls.yml  retire_exporter.yml  config.yml  memory.yml  stop.yml   + config.json.j2, logrotate, systemd/
  ingress_server/     ingress.yml  deploy_agent.yml  config.yml   + config.json.j2, logrotate, systemd/
  inference_server/   provision.yml  serve.yml  reconfigure.yml  container_state.yml  teardown.yml  deploy_tls.yml  mirror_weights.yml   + roles/ (gpu_host, engine_proxy, vllm)
  machine/            grow_root.yml  scan_gpus.yml     - box-level plays that use no role
  monitoring_agent/   agent.yml  config.yml  exporters.yml  push_targets.yml  vector.yml   + roles/ (vmagent)
  gateway_store/      store.yml  stop.yml  ping.yml     - Redis only, shared by a Network's gateways
  roles/              grove_user  remove_cloud_user  auditd  dcgm_exporter  node_exporter  fleet_tls  grove_https  install_gateway_agent  openresty  redis  redis_exporter  pathway_memory  vector
```

Ansible searches the `roles/` folder of the project first, and then `playbooks/roles/`. Grove sets that second path in-process. Thus a shared role exists in one place, and any project can name it. No copy and no symlink are necessary. For the vllm role, see [`inference_server/roles/vllm/README.md`](inference_server/roles/vllm/README.md).

### Plays that run on the boxes of a different doctype

Some plays are in the project of one doctype but run on the boxes of a different doctype. This is deliberate, because the work is the same on each kind of box.

| Play | Project | Runs on |
|---|---|---|
| `deploy_tls.yml` | `gateway_server/` | Gateway Server and Ingress Server |
| `retire_exporter.yml` | `gateway_server/` | Gateway Server and Ingress Server |
| `memory.yml` | `gateway_server/` | Gateway Server and Ingress Server |
| `exporters.yml` | `monitoring_agent/` | Inference Server |
| `vector.yml` | `monitoring_agent/` | Gateway Server, Gateway Store and Ingress Server |

An Ingress Server runs the three `gateway_server/` plays with `project="Gateway Server"`. An Inference Server has its own `deploy_tls.yml`, because its nginx needs a reload and pathway does not. Grove runs that play only on a Standalone Inference Server.

## Configuration

A play takes its values as extra-vars. The doctype button passes them. A play writes each config file whole from them: see [Extra-vars write config files whole](#extra-vars-write-config-files-whole).

This table lists the variables that this document names:

| Variable | Default | Meaning |
|---|---|---|
| `ansible_python_interpreter` | `/usr/bin/python3` if the Machine has a `cloud_provider` | The Python that Ansible uses on the box. See [Python interpreter](#python-interpreter). |
| `admin_token` | None. It is required. | The admin token for `agent.env`. See [Required variables](#required-variables). |
| `pathway_memory_restart` | `false` | If `true`, `roles/pathway_memory` restarts pathway after a changed limit. See [Memory limit of pathway](#memory-limit-of-pathway). |
| `redis_version` | `~=8.12.0` | The Redis release line that `roles/redis` installs. See [A store's Redis](#a-stores-redis). |
| `vector_redis_password` | `""` | The password of the store. If it is passed, `vector.yml` installs `redis_exporter`. See [Redis metrics of a store](#redis-metrics-of-a-store). |
| `vector_unshipped_lines` | `[]`. Each box type sets it in `vector_variables`. | Rules for log lines that stay on the box. See [Log lines](#log-lines). |

### Required variables

A play stops at an assertion if a variable that it must have is blank. Thus the play does not leave a box that crash-loops.

| Play | Variables that must not be blank |
|---|---|
| `gateway_server/gateway.yml` | `admin_token` |
| `gateway_server/deploy_agent.yml` | `admin_token`, `gateway_id`, `proxy_hostname` |
| `ingress_server/ingress.yml`, `ingress_server/deploy_agent.yml` | `admin_token`, `data_token` |
| `gateway_store/store.yml` | `redis_password`, `redis_bind_ip` |
| `monitoring_agent/vector.yml` | `vector_metrics_url`, `vector_logs_url`, `vector_token`, `vector_log_files` |
| `monitoring_agent/agent.yml` | `monitoring_remote_write_url`, `monitoring_remote_write_token`, `monitoring_agent`, `monitoring_scrape_password` |
| `monitoring_agent/config.yml` | `monitoring_remote_write_url`, `monitoring_remote_write_token` |
| `inference_server/serve.yml` | `vllm_image` |

`monitoring_agent/agent.yml` also needs `monitoring_sd_url` and `monitoring_sd_token`, unless `monitoring_static_targets` is true. `gateway_server/deploy_agent.yml` also refuses a box whose `pathway.service` has no `RuntimeDirectory=pathway` line. Run Provision on such a box first.

## Operation

### Run a play from Grove

Use the buttons of the doctype. A button passes the extra-vars and records what happened. To read the result, see [Validation](#validation).

To stop a play that runs, use **Stop** on its Ansible Play. The worker reads the status when a task starts and on each retry, and then ends the play as **Stopped**. A stopped play can leave the box half-configured.

### Run a play by hand

Use a shell only if you must. A run from a shell writes no Ansible Play, and it does not update the document of the box. Then do these steps:

1. Go to the folder of the project.
2. Set `ANSIBLE_ROLES_PATH` to the shared roles. The repository has no `ansible.cfg`.
3. Pass the box as an inline inventory.
4. Pass the same extra-vars that the button passes, in a file. See [Required variables](#required-variables).

```bash
cd grove/playbooks/gateway_server
ANSIBLE_ROLES_PATH=../roles ansible-playbook -i '<box ip>,' -u <ssh user> deploy_agent.yml -e @vars.yml
```

Each play sets `become: true`, so the SSH user must be root or have sudo without a password. On a Machine with a `cloud_provider`, also pass `-e ansible_python_interpreter=/usr/bin/python3`.

### Resize a box

Server Resize runs plays before and after a Machine stop and start. For the doctype, see [`grove/infrastructure/README.md`](../infrastructure/README.md).

| Play | What it does |
|---|---|
| `gateway_server/stop.yml` | It stops pathway through systemd. On SIGTERM, pathway does a connection drain. |
| `gateway_store/stop.yml` | It stops the `store-redis` unit through systemd. On SIGTERM, Redis saves the RDB and fsyncs the AOF. |
| `gateway_store/ping.yml` | It waits for Redis to answer. It runs `redis-cli ping` up to 31 times, 2 s apart, until the answer is `PONG`. |
| `gateway_server/memory.yml` | It writes the memory limit for the new RAM, and restarts pathway if the limit changed. See [Memory limit of pathway](#memory-limit-of-pathway). |

Notes about the two `stop.yml` plays:

- Each play stops its service before the Machine stops, so the box is idle at that time. Thus the graceful-stop timer of AWS does not run at the same time as a connection drain.
- `gateway_store/stop.yml` does not use `redis-cli SHUTDOWN`, because the `store-redis` unit has `Restart=always`.
- Both units are enabled, so they start again on boot.
- pathway holds no usage to flush. Each request goes to the store when it ends. If the store refuses it, pathway appends it to a spool file on the disk of the box and sends it again later.

## Validation

After a play runs, read these documents:

| Document | Content |
|---|---|
| Ansible Play | One run, with its status and output. The status is **Success**, **Failure** or **Stopped** when the play ends. |
| Ansible Task | One row per task, with its status and output. Grove creates the row when the task starts. |

`run_playbook` returns the return code of Ansible to the caller. The return code is not a field of the Ansible Play. `rc == 0` means success. A stopped play returns 1. What a caller does with the result differs:

- Setup and Provision set the box to **Active** or **Broken**.
- Other jobs, such as **Deploy Agent**, the Vector install and the memory limit, do not change the status of the box.
- An Ansible Play that ends in **Failure** sends a toast and a notification that name the play.

Handler tasks get an Ansible Task row too. Without that hook, a failure in a handler gives a failed play with no row that shows the cause.

Grove cuts the stored output of a task at 100,000 characters and the output of a play at 1,000,000 characters.

`tests/test_gateway_agent.py` checks the variables of the templates. See [Extra-vars write config files whole](#extra-vars-write-config-files-whole).

## Constraints

Obey these rules when you write or change a play.

### Make each play idempotent

A play must be idempotent. Put a `creates:` guard on each expensive step, such as a generated key or predownloaded weights. The content of the rendered env file and run script decides whether a play replaces a container.

### Extra-vars write config files whole

A play writes each config file whole from `extravars`. For example, a play generates `agent.env` from them. If a caller omits one variable, the play does not keep the old value. It writes a blank value.

- A blank variable from [Required variables](#required-variables) stops the play at an assertion.
- Any other blank value gives no error. For example, Provision writes a blank `GROVE_SELF_HOST` if `proxy_hostname` is absent.

Thus `tests/test_gateway_agent.py` asserts that the button passes every variable that a template renders.

### Restart or reload

A restart and a reload are different actions. `deploy_agent.yml` uses the correct one for each change:

| Change | Action | Reason |
|---|---|---|
| `agent.env` (identity and secrets) | Restart | pathway reads its environment only when systemd starts it. |
| `config.json` (tunables) | `SIGUSR1` | pathway reads the file again. Live token streams continue. |
| A new binary | `systemctl reload-or-restart` | The reload sends `SIGHUP`, and pathway hands over to a child process. |

On `SIGHUP`, pathway starts a child from the binary on disk. The child inherits the listening sockets and serves immediately, while the old process does a connection drain. Thus **Deploy Agent** does not interrupt traffic if only the binary or `config.json` changed.

A changed `agent.env` still causes a restart, because the child inherits the environment of the old process. Only a start by systemd reads `agent.env` again.

The Provision plays (`gateway.yml`, `ingress.yml`) restart pathway for a new binary.

### Certificate renewal is a file copy

`deploy_tls.yml` ships the fleet wildcard certificate and its key. pathway compares the mtime of the certificate file at a handshake and loads the new certificate when the mtime changed.

A restart occurs in one case: a box that was set up before its Geography had a certificate. pathway decides at startup whether to open `:443`. Thus the first certificate run writes the TLS lines into `agent.env` and restarts pathway one time. Each later run finds the lines there and does not restart.

### Use `systemctl reload-or-restart`

For pathway, use `systemctl reload-or-restart`. Do not use `state: reloaded` of the systemd module, because it refuses on an inactive unit. A box with a stopped gateway is the most likely box to receive a new binary. With `state: reloaded`, the deploy fails in the handler: the fix is on disk, but pathway is not started.

The plays of an Inference Server use `state: reloaded` for OpenResty, after `openresty -t` passes.

### Reconcile the running state

Reconcile the running state, not only the file. A task that renders a file that already matches reports unchanged, and then nothing applies the file to the process. Thus a setting can be correct in the config file but not active in the process for the life of the box.

For an example, see the task "enforce persistence on the running redis" in `roles/redis`. A Gateway Store runs this role. The task reads each persistence setting from the running Redis and sets each one that differs.

### Guard cleanup that can fail

Do not assume that a cleanup step succeeds. Put a guard on a cleanup step whose failure is not fatal. For example, the task that stops OpenResty uses `failed_when: false`, because some boxes never had OpenResty.

### Download the pathway binary

A play downloads the pathway binary. A play does not compile it. pathway is in its own repository. The role `install_gateway_agent` fetches a release for `x86_64` or `aarch64` and checks it with a `sha256:` checksum against the `sha256sums.txt` of the release.

- The repository is **Pathway Repo** in Grove Settings.
- The release is the **Pathway Version** of the server. An operator types it before Provision, and a Pathway Update moves it. Thus a rollback is a Pathway Update that names the older tag. A rollback is not a Grove release.

The one exception is a development deploy. `scripts/dev_deploy_pathway.py` builds a pathway working tree into `<bench>/builds/`. Then it ships the build to one Gateway Server with `deploy_agent.yml` (extra-var `agent_binary`).

```bash
env/bin/python apps/grove/scripts/dev_deploy_pathway.py gw1-ap-south-1 ~/pathway --label cut
```

`agent_version` still names the release of the box. The next **Deploy Agent** or Provision puts that release back.

## Memory limit of pathway

The memory limit of pathway is one number in a systemd drop-in. `roles/pathway_memory` writes `/etc/systemd/system/pathway.service.d/memory.conf` with two settings:

| Setting | Value | When it takes effect |
|---|---|---|
| `MemoryMax` | The limit that the **Update Memory Limit** button gives, in MB. A limit of 0 means the RAM of the box less a 512 MB reserve. | At the `daemon-reload`, on the running process. |
| `GOMEMLIMIT` | 90% of the limit. | At the next restart of pathway, because it is an environment variable. |

The role fails if the limit is below 128 MB, or if it is not below the RAM of the box.

The role restarts pathway only if the drop-in changed and it gets `pathway_memory_restart: true`. Server Resize passes it, because the RAM of the box changed. At that time the gateway is in maintenance, and the resize already waited for zero requests in flight.

These operations write the drop-in:

- Provision writes it.
- On a live box, the **Update Memory Limit** button runs `gateway_server/memory.yml`. The button does the same on an Ingress Server.
- Server Resize runs `gateway_server/memory.yml` after the Machine starts again.

The button stores the limit on the document only after the play succeeds.

## A store's Redis

`roles/redis` installs Redis from the APT repository of Redis (`packages.redis.io`), not from the Ubuntu repository.

### Redis version

`redis_version` in the role defaults uses the `~=` operator of pip. The value `~=8.12.0` selects the newest 8.12.x release that the repository has, and never a release of a different line.

`tasks/repository.yml` adds the repository and selects that package. If the repository has no release on that line at or above the floor version, the role fails there. The failure occurs before the role stops anything.

Two stores that were set up on different days can run different patch releases. Thus the `redis_version` of a Gateway Store is the version that the box reported, not the setting. The last task of the role reads it. That task fails the play if the running Redis is not the release that the role selected.

### The `store-redis` unit

The packages supply only the binary. Redis runs as `store-redis`. Grove owns this unit and its files, and the unit runs as the `frappe` account.

| Item | Path | Notes |
|---|---|---|
| Unit | `/etc/systemd/system/store-redis.service` | |
| Config | `/etc/store-redis/redis.conf` | The role writes the whole file from `templates/redis.conf.j2`. A setting that the file does not set has the Redis default. |
| Data | `/var/lib/store-redis` | |
| Log | `/var/log/store-redis/redis.log` | Vector reads it through the `frappe` group. |

Redis listens on port 6379, on `127.0.0.1` and on the private IP of the box (`redis_bind_ip`). The config sets AOF with `appendfsync everysec` and `maxmemory-policy noeviction`.

If the config or the unit changes, the role restarts Redis. The role also reads the persistence settings of the running server and sets each one that differs.

### The packaged `redis-server` unit

The role masks the `redis-server` unit of the packages, before the install that starts it. Without the mask, that unit starts on port 6379 at every boot and every install. It runs as `redis`, on the config and data of the packages. A mask that is set by hand stays through package upgrades.

The `store-redis` unit does not use the package directories `/etc/redis`, `/var/lib/redis` and `/var/log/redis`. The install scripts chown them back to `redis` every time.

### Stores with the packaged Redis

Only Setup (`store.yml`) runs the role. Thus a new store gets `store-redis`. A store that runs the packaged `redis-server` unit keeps it. Nothing moves such a store, and Setup is available only on a **Pending** or **Broken** store.

The role is not for such a store:

- The role copies no data.
- The role masks `redis-server` but does not stop it. The packaged Redis still holds port 6379, so `store-redis` fails to start.

For such a store, these differences apply:

- The backups and the log shipping still read the packaged paths. `CONFS` and `LOGS` in `gateway_store.py` name both sets of paths.
- `stop.yml`, which Server Resize runs, names only `store-redis`. The systemd module of Ansible fails on a unit that does not exist. Thus a Server Resize of such a store fails at this step.

## Monitoring

Two tools collect metrics and logs from the boxes:

| Box | Tool |
|---|---|
| Inference Server | vmagent scrapes the exporters of the box. See [Target discovery](#target-discovery) and [Scraped boxes](#scraped-boxes). |
| Gateway Server, Gateway Store, Ingress Server | Vector pushes host metrics and logs to datum. See [Vector and datum](#vector-and-datum). |

### Target discovery

A Monitoring Agent is one vmagent on its own box (`monitoring_agent/agent.yml`). vmagent holds no target list. It asks Grove for its targets (`grove.monitoring.targets`, http_sd) and sends the **Service Discovery Token** of Grove Settings in the query string. It asks again on an interval (`monitoring_sd_refresh_interval`, default `30s`). Thus a deploy or a new box appears without a new play run.

Grove answers with two lists:

| List | Targets | Labels |
|---|---|---|
| `host` | The Inference Servers that name this Monitoring Agent and are not **Terminated**. Also the node_exporter and the vmagent of the Monitoring Agent box. | `machine`, `region`, `server` |
| `engine` | The **Active** Model Replicas on those Inference Servers. Also the **Running** Pods that name this Monitoring Agent. | `engine`, `instance`, `model`, `deployment`. A Model Replica also has `server`, `machine` and `region`. |

An Inference Server gives one node_exporter target. It gives one GPU exporter target too if its Machine has GPU rows. Grove skips a box that has no address.

vmagent pushes the series to the **Metrics Endpoint** of the Region with remote write. It sends the metrics token of the Monitoring Agent, which **Rotate Token** sets.

If the site runs in developer mode (`is_pushing_targets`), Grove writes the lists onto the box instead (file_sd, `push_targets.yml`). This mode is for a Grove that the box cannot reach: the URL of a development site is a laptop. The entries and the labels are the same. However, the lists are a snapshot. They go stale until you press **Push Targets** again. The button shows only on such a site and only on an **Active** Monitoring Agent.

The Monitoring Agent box installs its own node_exporter, bound to localhost, because no other play installs one there. vmagent scrapes its own box over plain HTTP on `127.0.0.1`.

### Scraped boxes

vmagent scrapes the Inference Servers, the engines on them, the Pods and its own box. A Gateway Server, Gateway Store or Ingress Server ships its host metrics with Vector instead, and has no exporter that vmagent scrapes. See [Vector and datum](#vector-and-datum). The `redis_exporter` of a store is bound to localhost, and the Vector of that store reads it.

The nginx of an Inference Server listens on one port, 443. It publishes the exporters of the box again as paths behind that port (`/metrics/node`, `/metrics/gpu`). An engine is behind the same port at `/e/<slug>/`. On an Inference Server, node_exporter listens on port 9100 on every interface, and the DCGM exporter listens on port 9400. No play closes these ports. The security group of the Network does not open them.

These rules protect the targets:

- An exporter target is HTTPS on port 443 of the box. The certificate is self-signed (`/etc/grove/tls/box.crt`), or the fleet certificate on a Standalone Inference Server that has one. Both scrape jobs skip verification. Thus the scrape is encrypted, but the box is not authenticated.
- An engine target has the scheme and the address of its `engine_url`. A Model Replica is `https://<front of the box>/e/<slug>/metrics`. A Pod is `http://<host>:<port>/metrics`.
- Only the host job authenticates. The two exporter paths are behind basic auth, with the user `grove`.
- The basic auth password is the **Metrics Scrape Password** of Grove Settings. The boxes get its hash, and vmagent gets the password. The **Update Scrape Auth** button of the Inference Server writes the current hash to the box through `exporters.yml`.
- For a `vllm` engine image, the nginx location `/e/<slug>/` has no guard, and that includes `/metrics`. For a `custom` engine image, the whole location needs the bearer key of the engine. The engine job of vmagent sends no credential.

### Vector and datum

A Gateway Server, a Gateway Store and an Ingress Server each run Vector. The play is `monitoring_agent/vector.yml`, and the shared role is `roles/vector`. The role installs a pinned deb (`vector_version`) and uses the unit of the package.

Vector pushes to datum. It uses the two routes that the **Monitoring** tab of the Region names:

| Region field | Data | Format |
|---|---|---|
| **Metrics Endpoint** | `host_metrics`, the `internal_metrics` of Vector and, on a store, the Redis metrics | Prometheus remote write |
| **Logs Endpoint** | The log files of the box. See [Log lines](#log-lines). | One JSON array of datum log lines per request |

Each metric gets the tags `server`, `machine` and `region`. The scrape interval is 15 s.

### Log lines

Vector reads these files:

- On a Gateway Server or an Ingress Server, every `/var/log/pathway/*.log`. On a gateway, `payload.log` is one of them. An ingress writes no `payload.log`. Vector is in the group of the Grove user to read them.
- On a store, every `/var/log/store-redis/*.log` and `/var/log/redis/*.log` (`LOGS` in `gateway_store.py`). Vector is in the `adm` group to read the packaged path.

Vector ignores a file that did not change in the last 24 hours.

The retention of the `payload.log` lines is the retention of datum, not the 7-day rotation on the box. A `payload.log` line can be longer than the 100 KiB default of Vector. Thus the file source reads up to 8 MiB per line, which is below the 12 MiB body that datum takes.

Each box type names its log files and its rules in `vector_variables`:

- A Gateway Server or an Ingress Server names the one glob `/var/log/pathway/*.log`. Its rule keeps `access.log` lines with `path` `/healthz` on the box.
- A store names the two Redis globs and has no rule.

A datum log line has `ts`, `product: grove`, `service`, `source`, `level`, `message` and attributes:

- `ts` is the time at which Vector read the line.
- `service` is the name of the log directory.
- `source` is the file name.
- The attributes always hold `host`, `server`, `machine` and `region`.

Vector parses the slog JSON of pathway:

- `level` is the `level` of the line, as pathway wrote it. A line with no `level` gets `error` if the file is `error.log`, and `info` for any other file.
- `message` is the `msg` of the line.
- Vector deletes the `time` key. Every other key is an attribute. Groups are flattened with `_`. A value that is not a string is JSON-encoded. Prompts and outputs ship whole.

pathway writes the level names of datum: `debug`, `info`, `warning` and `error`. datum refuses a whole batch that holds a level that it does not name, and `warn` is one of those.

Some lines get special handling:

- A line that is not a JSON object ships whole as the `message`. If it is longer than 8192 characters, the `message` is its first 8192 characters and the whole line is the attribute `line`.
- A line that a `vector_unshipped_lines` rule matches stays on the box. A rule matches by file, key and values. A rule can match only a line that is a JSON object.

### Batches and buffers

- A batch holds at most 5,000 events. This is below the 10,000 cap of datum.
- Each sink flushes one time per minute, or earlier when a batch is full. datum takes 12 writes per minute for each token and route.
- The logs sink also flushes at 32 MB and sends one request every 6 seconds. Thus a burst of large payload lines waits in the disk buffer.
- Sink healthchecks are off, because datum answers 405 to a GET.
- Each sink keeps a disk buffer of 512 MiB, because datum buffers nothing. If the buffer is full, the sink drops the newest event and does not stall the sources.

### Host metrics

Host metrics arrive as `host_*` series, not as the `node_*` series of node_exporter.

- The collectors are cpu, disk, filesystem, load, host, memory, network and tcp.
- The per-process and per-cgroup collectors are off, because they make one series per PID or cgroup.
- The network devices `lo`, `veth*` and `docker*` are excluded. The disk devices `loop*` and `ram*` are excluded. Pseudo filesystems such as `tmpfs`, `overlay` and `squashfs` are excluded.

### Redis metrics of a store

On a Gateway Store, the same play installs the `redis_exporter` of oliver006 with the role `roles/redis_exporter`:

- The exporter listens on localhost, port 9121.
- It takes the password of the store from `vector_redis_password`.
- Its env file is for root only.
- Its unit is a `DynamicUser` unit.

Vector scrapes the exporter (`prometheus_scrape`) into the same remote write as `redis_*` series. Vector applies no filter, so every series of the exporter ships.

If no password is passed, there is no exporter and no scrape.

### Box token for datum

The token that Vector sends is a datum token. It is a JWT that Central signs for one `resource_id` (`grove:<machine>`).

- The token is valid for as long as Central says (`expires_in`). It cannot be revoked.
- The token is addressed to the `central_region` of the Region. This is the name that Central uses for the Region.
- Grove mints the token from Central inside the job (`grove.infrastructure.datum.mint_token`). The settings for Central are in the **Central (datum tokens)** section of Grove Settings.
- Grove stores only the time when the token runs out (`datum_token_expires_at`).
- `grove.infrastructure.datum.refresh_tokens` runs every hour. It runs the play again on every **Active** box with `is_vector_setup` whose token has a day or less left, or whose `datum_token_expires_at` is blank.

### Install, update and migrate Vector

- Provision of a Gateway Server or an Ingress Server and Setup of a Gateway Store queue the play as its own job.
- A Gateway Store shows **Install Vector** until `is_vector_setup` is set, and then **Update Vector**. The button runs the play again by hand.
- A Gateway Server or an Ingress Server shows **Update Vector** if `is_vector_setup` is set, and **Migrate to Vector** if it is not.
- All three buttons need an **Active** box.

A failed Vector play does not change the status of the box. Grove sets `is_vector_setup` and `datum_token_expires_at` only after the play succeeds.

**Migrate to Vector** does these steps:

1. It runs `vector.yml`.
2. It runs `gateway_server/retire_exporter.yml`. This play stops and removes the node_exporter and the scrape htpasswd of the box.

Vector comes first, so that the box is never without monitoring.

If `ship_host_metrics` is off, Vector drops the `host_metrics` source and nothing else. The setting is for a box whose provider agent already ships host metrics, such as the Pilot of an Atlas machine. Vector still ships the logs.

### Roster

datum keeps no roster. Thus a quiet `resource_id` looks the same if the box died or if Grove took the box down. Grove writes the roster itself, in the same way as Atlas (`atlas_metal_server_info`).

Every minute, `grove.infrastructure.datum.push_roster` posts one `grove_machine_info{machine, status, vector} 1` per Machine. It does this for each Region that has a **Metrics Endpoint** and at least one Machine:

- The samples go under `grove:region-<region>`.
- The samples go to the JSON route, which is the **Metrics Endpoint** without its `/remote` suffix.
- `vector` is 1 if a Gateway Server, Gateway Store or Ingress Server with `is_vector_setup` is on the Machine. Such a box pushes under `grove:<machine>`.

The rule for a reader (Insights) has two steps:

1. The expected Machines are those whose latest roster row reads Active with `vector` 1.
2. Alert on an expected Machine that has no row of its own in the last few minutes.

Results of this rule:

- A Stopped or Terminated Machine is not in the expected set.
- An Active box that never shipped is in the expected set. Thus a broken pipeline shows.
- There is no hook per action. Thus a new action, such as a resize job, needs no change.

Grove keeps the token of the roster. `Region.ensure_datum_token` holds it on the Region (`datum_token`, encrypted, with `datum_token_expires_at`). It asks Central again only when five minutes are left, or after datum answers 401. It does not ask every minute.
