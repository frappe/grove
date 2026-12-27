# `playbooks/` — how a box gets built

One Ansible project per **kind of box**, named after the doctype whose boxes its playbooks run
against. `grove.utils.ansible_project_dir("Gateway Server")` is literally
`playbooks/gateway_server`, so a folder name is not a convention you can rename freely.

```
playbooks/
  gateway_server/     gateway.yml  deploy_agent.yml  deploy_tls.yml  retire_exporter.yml  config.yml  memory.yml  fail2ban.yml  blocked_ips.yml  stop.yml   + config.json.j2, systemd/
  ingress_server/     ingress.yml  deploy_agent.yml  config.yml
  inference_server/   provision.yml  serve.yml  reconfigure.yml  container_state.yml  teardown.yml  deploy_tls.yml
  machine/            grow_root.yml  scan_gpus.yml     — box-level, no role layered on yet
  monitoring_agent/   agent.yml  config.yml  exporters.yml  push_targets.yml  vector.yml
  gateway_store/      store.yml  password.yml  stop.yml  ping.yml     — Redis only, shared by a Network's gateways
  roles/              grove_user  remove_cloud_user  auditd  dcgm_exporter  node_exporter  fleet_tls  grove_https  grove_tcp  install_gateway_agent  openresty  redis  redis_exporter  pathway_memory  vector  fail2ban  blocked_ips
```

A project's own `roles/` is searched first, then `playbooks/roles/`. So a shared role is written once
and named from anywhere, with no copy and no symlink to keep pointing.

Some plays deliberately live in a project that is not the doctype they run for, because they are the
same work on either kind of box: `deploy_tls.yml` and `retire_exporter.yml` sit under `gateway_server/`
and an **Ingress** Server runs them with `project="Gateway Server"` (a standalone Inference Server has its own, because
its nginx needs a reload that pathway does not), and `exporters.yml` and `vector.yml` belong to Monitoring Agent but
run against the fleet's boxes (`exporters.yml` on Inference Servers, `vector.yml` on Gateway Servers,
Gateway Stores and Ingress Servers).

## How a play is actually run

Never from a shell. A doctype that stands on a box mixes in `AnsibleHost` and calls:

```python
self.run_playbook("deploy_agent.yml", extravars={...})
self.run_playbook("exporters.yml", project="Monitoring Agent")   # a shared play
```

Callers name a playbook — never a path, a server type or a Machine. `project=` is only for a play
that belongs to one doctype but runs against another's boxes.

`ansible_runner.run_play` then:

1. Loads the **Machine** behind the doc and refuses without a `public_ip`.
2. Builds a **single-host inventory** from it (`ssh_user`, `ssh_port`).
3. Pins `ansible_python_interpreter=/usr/bin/python3` when the Machine has a `cloud_provider`, because
   cloud GPU images ship several pythons and auto-discovery lands on one without `python3-apt`/cffi,
   which crashes the `apt` module. Extra-vars are highest precedence, and an explicit one still wins.
4. Runs Ansible's `PlaybookExecutor` **in-process** with a custom stdout callback, which is what
   writes the tracking docs live rather than after the fact.

There is no `ansible-playbook` subprocess in this path. (`Ansible.run()` exists for ad-hoc use and is
not what buttons call — it has no Frappe tracking.)

## What you read afterwards

- **Ansible Play** — one run, its status and `rc`. `rc == 0` is success; the callers turn that into
  Active or Broken.
- **Ansible Task** — one row per task, created **as it starts**. Handler tasks included: without that
  hook, a failure inside a handler produced a play that failed with no row saying why.

## Conventions in the plays themselves

- **Idempotent, and honest about it.** `creates:` guards on anything expensive (a generated key,
  predownloaded weights); a rendered script's *content* is what decides whether a container is
  replaced.
- **`extravars` write config files whole.** `agent.env` is generated from them, so a caller that omits
  one variable does not leave the old value — it writes a **blank**. That is fatal for the admin token
  and silently wrong for a hostname, which is why `tests/test_gateway_agent.py` asserts that every
  variable a template renders is one the button passes.
- **Restart vs reload is a real distinction.** Identity and secrets (`agent.env`) make it a different
  process → restart. Tunables (`config.json`) are re-read on `SIGUSR1` → reload, so live token streams
  are untouched. A new binary reloads too: `SIGHUP` forks a child that inherits the listening sockets
  and serves at once while the old process drains, so Deploy Agent is not a traffic event. A changed
  `agent.env` still restarts — the child reads its environment from systemd, not from the parent.
- **A certificate renewal is a file copy.** `deploy_tls.yml` ships the fleet wildcard and nothing else;
  pathway watches the file's mtime and uses the new one on the next handshake. The one restart is a box
  set up before its Geography had a certificate: pathway decides at startup whether to open :443, so the
  first certificate writes the TLS lines into `agent.env` and restarts once; every later run finds them.
- **`systemctl reload-or-restart`, not the systemd module's `state: reloaded`.** That refuses on an
  inactive unit — and a box with a stopped gateway is the likeliest one to be having a binary shipped
  to it, so the deploy would fail on the handler with the fix already on disk, unstarted.
- **Reconcile the *running* state, not just the file.** A `blockinfile` that already matches reports
  unchanged and never notifies its handler again, so a setting can sit correct in the config and inert
  in the process for the life of the box. See "enforce persistence on the running redis" in
  `roles/redis`, which a Gateway Store runs.
- **Pathway's memory cap is one number, in a drop-in.** `roles/pathway_memory` writes
  `pathway.service.d/memory.conf` with `MemoryMax`: the limit the Update Memory Limit button was
  given, or 0 for the box's RAM less a 512 MB reserve for everything else on it. Setup writes it
  too; on a live box the button runs `gateway_server/memory.yml` (Ingress Servers too), and the doc
  records the limit only once the play succeeds. The same file sets `GOMEMLIMIT` to 90% of the cap.
  `MemoryMax` lands on the running process at the `daemon-reload`; `GOMEMLIMIT` is environment, so
  it is read at pathway's next restart, which the role causes only when passed
  `pathway_memory_restart: true` — Resize Server does, on a box in maintenance with nothing in
  flight, because its RAM just changed.
- **Non-fatal cleanup is guarded, not assumed.** Stopping OpenResty on a box that never had it uses
  `failed_when: false`.
- **The binary is downloaded, never compiled.** The agent lives in its own repo; `install_gateway_agent`
  fetches a release with a `sha256:` checksum. Which release is the server's own Pathway Version (typed
  before Provision, moved by a Pathway Update), so a rollback is a Pathway Update naming the older tag
  — not a control-plane release. The one exception is a dev deploy:
  `scripts/dev_deploy_pathway.py` builds a pathway working tree into `<bench>/builds/` and ships it to
  one Gateway Server through the same play. `agent_version` still names the box's release, and the
  next Deploy Agent or Provision puts that release back.

## Resizing a box

`Server Resize` (see `doctype/README.md`) runs the plays around a Machine stop/start. The two
`stop.yml`s stop the service through systemd — pathway's SIGTERM drains, redis's saves the RDB and
fsyncs the AOF — so the box is stopped idle and AWS's graceful-stop timer never races a drain. Neither
is `redis-cli SHUTDOWN`: the packaged unit has `Restart=always`. Both units are enabled and come back
on boot; `gateway_store/ping.yml` is the wait for redis to answer, `redis-cli ping` until `PONG`.
Pathway holds no usage to flush: each request lands in the store as it ends, or on the box's disk
spool when the store refuses.

## A store's Redis

`roles/redis` installs Redis from Redis's own APT repository (`packages.redis.io`), not Ubuntu's.
`redis_version` in its defaults is pip's `~=`: `~=8.12.0` takes the newest 8.12.x the repository has,
never 8.14. `tasks/repository.yml` adds the repository and picks that package; a
line with nothing at the floor fails there, before anything is stopped. The repository's signing key
comes from `packages.redis.io/keys/deb` and is pinned by SHA-256 (`redis_key_sha256`): Redis revoked the
key before it as compromised on 2026-12-16, and a keyring file holding anything else is replaced. `store.yml` runs this role before `auditd`: a store set up before the change fails every apt cache refresh until it holds the new key. Two stores set up on different
days can be on different patch releases, so a Gateway Store's `redis_version` is what the box reported
(the role's last task), not the setting.

The packages are there for the binary. Redis itself runs as `store-redis`: Grove's own unit, as the
`frappe` account, on Grove's own files:

| | Path |
|---|---|
| unit | `/etc/systemd/system/store-redis.service`, restarted 2 s after any exit, without a limit |
| config | `/etc/store-redis/redis.conf`, written whole by the role (`templates/redis.conf.j2`); what it does not set is Redis's own default |
| data | `/var/lib/store-redis` |
| log | `/var/log/store-redis/redis.log`, which Vector reads through the `frappe` group |

The packages' own `redis-server` unit is masked, before the install that would start it: left alone it
comes up on 6379 at every boot and install, as `redis`, on the packages' config and data. A mask set by
hand outlives package upgrades. Their `/etc/redis`, `/var/lib/redis` and `/var/log/redis` are not used:
the install scripts chown those back to `redis` every time. A config or unit that changed restarts
Redis; persistence is checked on the running server as well.

Only Setup (`store.yml`) runs the whole role, so this is what a new store gets. A store set up before it keeps
the packaged Redis: nothing moves it, and Setup is offered on a Pending or Broken store alone. The role
is not for such a store. It copies no data, and with the packaged Redis still holding port 6379
`store-redis` fails to start. For those stores the backups and log shipping still read the packaged
paths (`CONFS`, `LOGS` in `gateway_store.py` name both), while `stop.yml`, which Server Resize runs,
names `store-redis` and finds nothing to stop there.

A replica (a Gateway Store with **Replica Of**) runs the same play with one more extra-var,
`redis_replica_of`, its master's private address. The config then carries `replicaof` and `masterauth`
(the master's password, which is the replica's own too); a store that follows no one renders the same
file as before, so nothing restarts it. `store.yml` then waits up to a minute for
`master_link_status:up` and fails the Setup without it. The master is not touched: no config, no
restart. It forks once to send the first copy.

`password.yml` runs the role's `password` tasks alone, on a store that is serving. One
`ACL SETUSER default resetpass >new >old` tells the running Redis which passwords to accept: both while
`redis_former_password` is passed, the new one alone without it. On a replica `masterauth` is set the
same way. Nothing restarts, so no client is dropped, and a client holding the old password keeps
working until it is taken away. The config file then takes the new password alone: what a restart
comes up with, and what Setup would write, so a later Setup finds nothing to restart for.

## Monitoring

One vmagent per fleet (`monitoring_agent/agent.yml`), on its own box. It holds no target list: it asks
Grove (`grove.monitoring.targets`, http_sd) for the boxes, engines and pods that name this agent and
re-asks on the interval, so a deploy or a new box appears with nothing re-run. With **Push Targets
Manually** ticked, Grove writes the lists onto the box instead (file_sd, `push_targets.yml`) for a Grove
the box cannot reach — same entries and labels (`machine`, `region`, `server`, `engine`), but a snapshot
that goes stale until Push Targets is pressed again. The agent box installs its own node_exporter, bound
to localhost, since no Setup play would, and scrapes itself.

Only inference boxes are scraped; a Gateway Server, Gateway Store or Ingress Server ships its host
metrics with Vector instead (below) and carries no exporter the fleet scrapes (a store's redis exporter
is bound to localhost and read by its own Vector). An inference box answers on one port and
its exporters are re-published as paths behind it (`/metrics/node`, `/metrics/gpu`), so it needs nothing
open but 22 and that port; the exporters still listen on 9100/9400, just not from outside. Every target
is https on the box's TLS front with a self-signed certificate, so both scrape jobs skip verification:
the scrape is encrypted, the box is not authenticated. Only the host job authenticates — the two
exporter paths sit behind basic auth (the Scrape Password, rotated by the Inference Server's Update
Scrape Auth button through `exporters.yml`), because an exporter answers anyone who reaches it. An
engine's `/metrics` under `/e/<slug>/` is guarded by nothing, exactly as when its port was open: vLLM's
auth middleware covers `/v1`, not `/metrics`.

### Vector → datum

Every Gateway Server, Gateway Store and Ingress Server runs Vector (`monitoring_agent/vector.yml`, shared role
`roles/vector`, pinned deb, the package's own unit plus one drop-in, `vector.service.d/restart.conf`: the
packaged unit gives up for good after 5 failed starts in 10 s, so a box whose disk filled stayed without
Vector after the space came back; with the drop-in systemd retries every 30 s without a limit). It pushes to **datum**, the write door in front of
ClickHouse, at the two routes its Region's Monitoring tab names: `host_metrics` plus Vector's own
`internal_metrics` by Prometheus remote write (`Metrics Endpoint`), and every
`/var/log/pathway/*.log` (`payload.log` included — the box's 7-day rotation is not the retention
story any more, datum's is; its lines run past Vector's 100 KiB default, so the file source reads up to 32 MiB a line, pathway's own body limit, and drops a longer one whole, counted in `vector_component_discarded_events_total`; datum caps no log body) and `/var/log/redis/*.log` (Vector sits in `adm` for them), and on every box auditd's `/var/log/audit/audit.log` (`vector_host_log_files`, the role's own default: `roles/auditd` is in every Setup play, its log 0640 to `adm`), as datum log lines (`Logs Endpoint`: `ts`,
`product: grove`, `service` = log directory (`payload.log`'s with `-payload` after it: datum sorts a box's lines by service, so the prompts are stored apart from the access lines and a chart of those reads none), `source` = file name; pathway's slog JSON is parsed, so
`ts` is its `time`, when the line was written (a line without one, and redis's, keep when Vector read it; an audit record leaves at auditd's own `msg=audit(<seconds>.<millis>:<event>)` stamp, since the file is first read from its start, and under `service` `audit`),
`level` is its `level` as written (pathway writes datum's names, `info`, `warning`, `error`: datum answers 422 to a batch
holding a level it does not name, `warn` among them, and Vector drops that batch whole), `message` is its `msg` and every other key is an attribute, groups flattened with `_`,
prompts and outputs whole, beside `host`, `server`, `machine`, `region`; a line that is not JSON keeps datum's
8 KiB message cap and ships whole as attribute `line`; a line a `vector_unshipped_lines` rule matches, by file, key and
values, stays on the box). Each box type names its own log files and rules in `vector_variables`: a pathway
box its three logs, keeping `access.log` lines with `path` `/healthz`; a store redis's log. Batches stay under datum's 10,000
cap and each sink flushes once a minute (datum takes 12 writes a minute per token and route); the logs sink also flushes at 32 MB and sends one request every 6 seconds, so a burst of large payload lines waits in the disk buffer and datum does not answer 429. Sink
healthchecks are off (datum answers 405 to a GET), and each sink keeps a disk buffer because datum
buffers nothing, dropping the newest event when it is full rather than stalling the sources. Host metrics arrive as `host_*` series, not node_exporter's `node_*` (cpu, disk, filesystem, load, host, memory,
network, tcp; not the per-process and per-cgroup collectors, which were four fifths of the volume; snap
loop devices and squashfs mounts and the loopback are excluded). On a Gateway
Store the same play lays oliver006's `redis_exporter` (`roles/redis_exporter`, localhost 9121, the store's
password from `vector_redis_password`, root-only env file, `DynamicUser` unit) and Vector scrapes it
(`prometheus_scrape`) into the same remote write as `redis_*` series: memory against maxmemory, clients,
evictions, ops, hit ratio, bgsave and AOF status. No password passed, no exporter and no scrape.

The token is datum's: a JWT Central signs for one `resource_id` (`grove:<machine>`), good for as long
as Central says (`expires_in`, 7 days today) with no revocation, addressed to the Region's `central_region`
(Central's own name for it). Grove mints it from Central (`grove.infrastructure.datum.mint_token`, Grove Settings → Central)
inside the job and stores only when it runs out (`datum_token_expires_at`); `grove.infrastructure.datum.refresh_tokens`,
hourly, re-runs the play on every box with `is_vector_setup` whose token has a day or less left. Setup chains the play as its own job; **Install Vector** (then **Update
Vector**) re-runs it by hand. A Gateway or Ingress Server set up before Vector shows **Migrate to Vector**
instead until `is_vector_setup`: vector.yml, then `gateway_server/retire_exporter.yml` stops and removes the
node_exporter and scrape htpasswd its old play installed — Vector first, so the box is never unwatched. `ship_host_metrics` off drops the `host_metrics` source and nothing else:
an Atlas machine's Pilot already ships those, and nobody else ships the logs.

The roster's token is the one Grove keeps: `Region.ensure_datum_token` holds it on the Region (`datum_token`,
encrypted, with `datum_token_expires_at`) and asks Central again only with five minutes left, or after datum
answers 401 — not once a minute.

datum keeps no roster, so a quiet `resource_id` looks the same whether the box died or Grove took it
down. Grove writes the roster itself, Atlas's way (`atlas_metal_server_info`): every minute
`grove.infrastructure.datum.push_roster` posts one `grove_machine_info{machine, status, vector} 1` per Machine under
`grove:region-<region>` to each Region's datum (the JSON route beside the remote-write one), `vector` 1 when a
box with `is_vector_setup` pushes under `grove:<machine>`. Reader rule (Insights): expected = Machines
whose latest roster row reads Active with vector 1; alert on one with no row of its own in the last few
minutes. Stopped and Terminated drop out of expected; an Active box that never shipped is in it, so a
broken pipeline shows. No per-action hook, so a new action (a resize job) needs nothing.

## fail2ban

A Gateway Server answers the internet on 22, 80 and 443. `gateway_server/fail2ban.yml` (shared role
`roles/fail2ban`, Ubuntu's package) lays three jails in `/etc/fail2ban/jail.d/grove.conf`:

| Jail | Counts | Ban |
|---|---|---|
| `sshd` | a line sshd writes for a failed login (the package's filter, `mode = aggressive`; a login as a user the box does not have writes two) | 5 in 10 minutes, so the third login as an unknown user: 1 hour off the SSH port |
| `pathway-admin` | an `access.log` line whose path holds `grove-admin` and whose status is 301, 307, 401, 403, 404 or 405 (`filter.d/pathway-admin.conf`; it names every key up to `status` in pathway's order, so it needs pathway v0.0.41 or later, the first to say `version`, and a key added before `remote` needs the pattern changed with it) | 3 in 10 minutes: 24 hours off every port |
| `pathway-refused` | an `access.log` line on any path whose status is 301, 307, 401, 403, 404 or 405, with a key or without (`filter.d/pathway-refused.conf`, the same pattern without the path) | 10 in 10 minutes: 1 hour off every port |

Every ban grows on a repeat (`bantime.increment`). fail2ban scales a peer's count by its pace rather than
keeping a strict window: on gw1 one refusal every 5 minutes 10 seconds was banned on the third, one every
7 minutes never. Only the control plane asks for `/grove-admin`, so the
second jail cannot meet a customer. What it does not count: a request the admin token let in (200, 400),
so a peer holding the token is not stopped here.

The third jail counts a refusal wherever it was earned: a scanner walking paths like `/wp-login.php` (on
prod one sent 177 such requests in 22 seconds and met no jail), and equally a customer with a revoked key
(401) or a wrong base URL (404). A ban is on the address, so it takes with it every other customer behind
the same egress address, and that customer's own good requests. Not counted: what pathway served or could
not serve (200, 400, 429, 5xx).

Never banned (`ignoreip`): loopback and the control plane, which the role reads on the box from the play's
own SSH session (`SSH_CLIENT`, without sudo, which drops it). So a token rotated on the doc and not yet
deployed never bans Grove. This holds while Grove dials `/grove-admin` from the address it SSHes from; when
the control plane's address changes, run **Setup Fail2ban** again on every gateway. The box's Network is
not on the list: nothing in it dials a gateway (the gateway dials its store and engines), and the proxy
group opens 22, 80 and 443 to every address alike. A ban rejects every TCP packet from the address, replies
included, so a store that earned one would take its gateway's Redis with it.

Setup chains the play as its own job and sets `is_fail2ban_setup`; **Setup Fail2ban** runs it on a box set
up before, or again to re-render the jails. The play checks the configuration (`fail2ban-client --test`)
before the restart, and fails on a box where pathway never started: the jail has no log to read.

On the box: `fail2ban-client status pathway-refused`, `fail2ban-client set pathway-refused unbanip <ip>`,
`/var/log/fail2ban.log`.

## Blocked IPs

`Blocked IP` documents are the addresses and ranges, IPv4 or IPv6, that every Gateway Server drops in
its kernel firewall, whatever the port. An Ingress Server takes no list: its Network's ingress security
group lets in only its geography's gateways. `gateway_server/blocked_ips.yml` (role
`roles/blocked_ips`) lays the whole list as `/etc/grove/blocked_ips.nft` and loads it: one nftables
table, `inet grove_blocked_ips`, with a set of ranges for each IP version and a counter on each drop
rule. Loading replaces the table, so the file is the list: an entry deleted in Grove is gone from the
box on the next sync. `grove-blocked-ips.service` loads the file again at boot.

Nothing syncs by itself. Saving or deleting a Blocked IP changes Grove alone and says so. The list reaches
a serving gateway when someone presses **Sync Blocked IPs** on its Geography, which queues the play for
every Active gateway there, one job a box. Setup chains the same job, so a new gateway starts with the
list as it stands.

The control plane is accepted ahead of the list, read off the play's own SSH session as `roles/fail2ban`
reads it. A Blocked IP that overlaps a private, loopback or link-local network is refused at save, and so
is one wider than a /8 (IPv4) or a /16 (IPv6). nftables holds ranges, which fail2ban's own set cannot, and
the file is checked with `nft -c` before it replaces the last one.

A dropped peer never reaches pathway: it leaves no access-log line, only the count on the rule. A sync
lays the table again, which starts both counts from zero.

On the box: `nft list chain inet grove_blocked_ips input` (the rules and their counts),
`nft list set inet grove_blocked_ips v4`.

## Running one by hand

Prefer the doctype buttons: they pass the extra-vars, and they record what happened. When you do need
a shell, do it from the bench so the paths resolve, and pass the same extra-vars the button does —
notably `admin_token`, or the play asserts its way out rather than leaving a crash-looping box.
