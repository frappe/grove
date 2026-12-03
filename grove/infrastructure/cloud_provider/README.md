# grove/infrastructure/cloud_provider: provider clients and DNS

## Purpose

This package holds thin clients for the provider APIs. It also holds the three features built on them: Pod provisioning, the Pod schedule and reconciliation. The clients (`base.py`, `aws.py`, `runpod.py`, `dns.py`) do not read or write a doctype. `provisioner.py`, `schedule.py` and `reconcile.py` do.

## Provisioning

`provisioner.py` brings up a Pod on RunPod (`PodProvisioner`). It refuses a Cloud Provider of a different type. A Machine does not use this module: `Machine.launch` calls the `CloudClient` directly.

A spawn has these steps:

1. It asks the provider to create the pod. Only this call is retried. It makes up to `provision_retries` + 1 calls (the default is 3 retries, thus 4 calls), with `SPAWN_RETRY_DELAY` (30 s) between calls.
2. It waits until the provider reports the pod ready (300 s, polled each 5 s).
3. If the Pod has a health path, it polls the engine each `ENGINE_POLL_INTERVAL` (15 s) for up to `ENGINE_READY_TIMEOUT` (1500 s). The Pod is `Loading` until the engine answers, then `Running` with an `engine_url`.
4. If the engine has a warmup request and the Pod is `Running`, it sends that request one time, with a timeout of `WARMUP_TIMEOUT` (120 s).

Each lifecycle call writes a `Pod Activity` row. Each failed create call writes its own `Failure` row. `fail()` writes the final row of a call that failed. `fail()` sets the Pod to `Stopped` only if the provider gave no pod id. With a pod id, the status waits for the next reconciliation.

The engine of a Pod can answer its health path and still fail the warmup request. In that case:

- Grove sets the Pod back to `Loading` with a blank `engine_url`. A Pod has no Broken status. `Loading` has the same effect, because the route table takes only a `Running` Pod that has an `engine_url`.
- Grove reports the cause with `failure.report`: a toast and a notification. It writes no document for it.

This applies to the bring-up only. `reconcile.sync_all` decides again from the health path alone, so the Pod changes back to `Running`.

## Pod schedule

`schedule.py` is an hourly job (`run_due_pods`, on `hourly_long`). It keeps each Pod inside its daily **Up From** / **Down From** window. It reads only the Pods that have the two times set. A window can cross midnight.

- Inside the window, it queues one spawn per window. `scheduled_for` holds the date on which the window opened. The job does nothing if the Pod has a provider pod id or if `scheduled_for` is already that date. Thus a spawn that stopped its retries stays stopped, and a **Stop** that an operator pressed stays in effect.
- Outside the window, it queues a terminate for each Pod that has a provider pod id and is not `Terminated`.
- Jobs are de-duplicated per Pod and per method (job id `pod-<method>-<pod>`). A spawn job has a timeout of 2100 s. A terminate job has a timeout of 600 s.

The job runs one time each hour. Thus a Pod can start or stop up to one hour after the time in its window.

## Reconciliation

`reconcile.sync_all` runs every 5 minutes. It has three parts, and one failure does not stop the other documents:

1. `sync_pods`: reads each Pod that has a provider pod id and is not `Terminated`, and sets its status from the provider and the health path.
2. `sync_machines`: runs `Machine.sync` on each Machine that has an instance id and is not `Terminated`.
3. `sync_networks`: runs `Network.sync_inference_ingress` on each Network that has inference or store security groups. It brings their rules in line with the current addresses.

## Route53 client

`Route53Client` is not a `CloudClient`, on purpose. `CloudClient` is one account in one region, and Route53 is global. Thus `Route53Client` is a separate class. `NamedHost.dns_client` builds it from the credentials of the **DNS Provider** in Grove Settings, and the doctype passes the record values to each call.

`EC2Client` is the only `CloudClient`. `RunPodClient` is a separate class and does not implement that contract.

## Gateway DNS records

There is one multivalue set per Geography. The gateways of a Geography share one record set at its endpoint (`Geography.endpoint`, for example `eu.<zone>`). Thus each Geography is its own set:

```
in.<zone>   A, MULTIVALUE ANSWER, one row per GATEWAY in that geography, each with its own check
  SetId=gw1-ap-south-1  HealthCheckId=hc-1   → 13.x.x.x
  SetId=gw2-ap-south-1  HealthCheckId=hc-2   → 13.y.y.y
```

The `SetId` is the document name of the Gateway Server. The TTL of each row is `TTL` (60 s).

Route53 permits one health check per record. One record per IP is the way around this limit:

- A multivalue row holds one value and one health check.
- Route53 removes the unhealthy rows from the answer.
- If every row is unhealthy, Route53 still answers with up to 8 of them. Thus DNS never drops the last gateway.
- A gateway in maintenance answers 503 on `/healthz`, so its row becomes unhealthy. A client that still reaches it gets a 503 with `Retry-After`.

### Record ownership

A Gateway Server owns three items:

- Its own name record.
- Its multivalue row.
- Its endpoint health check. The health check probes `/healthz` of pathway with HTTP on port 80.

Grove writes the two records in one change batch. Grove creates the health check once (`GatewayServer.ensure_health_check`). After that, each run of `sync_dns_records` sets the health check to the `public_ip` of the Gateway Server. These paths run `sync_dns_records`:

- **Provision**.
- **Sync DNS Records**.
- A Server Resize, after the Machine starts again.

No other code moves the health check. If the address of a gateway changes and none of these paths runs, the health check probes the old IP.

An Ingress Server, a Gateway Store and a Standalone Inference Server each get only their own name record.

## Layout

| File | Owns |
|---|---|
| `base.py` | `CloudClient`, the contract that `EC2Client` implements, and `CloudClientError`. `build_cloud_client` knows only `aws`. |
| `aws.py` | `EC2Client`. |
| `runpod.py` | `RunPodClient` and `RunPodError`. It is not a `CloudClient`. |
| `dns.py` | `Route53Client` and the DNS records. See [Route53 client](#route53-client) and [Gateway DNS records](#gateway-dns-records). |
| `provisioner.py` | The lifecycle of a Pod on RunPod. See [Provisioning](#provisioning). |
| `schedule.py` | The hourly job that keeps each Pod inside its daily window. See [Pod schedule](#pod-schedule). |
| `reconcile.py` | The `*/5` job. The provider owns whether an instance is up, so this job closes the drift. See [Reconciliation](#reconciliation). |

A `Cloud Provider` document builds its own client with `client(region)`. It returns a `RunPodClient` for a RunPod provider and the `CloudClient` of the region for all others.

## Configuration

`HEALTH_CHECK_INTERVAL` (30 s), `HEALTH_CHECK_FAILURES` (3) and `TTL` (60 s) together are the only failover setting. `TTL` is the TTL of the shared row.

- The values in the code give 30 s × 3 + 60 s = about 150 s of stale answers.
- An interval of 10 s and 2 failures would give 10 s × 2 + 60 s = about 80 s.

Grove reads the interval and the failure count only when it creates a health check. No Grove code changes them on a health check that already exists. `update_health_check_ip` changes only the IP address. If you change the constants, you must change the existing health checks in Route53 yourself.

`NAME_TTL` (300 s) is the TTL of the own name of a box. Grove dials that name, and it never fails over. A DELETE repeats the TTL. Thus before you change `NAME_TTL`, use **Sync DNS Records** on every live box. If you do not, their deletes do not match.

## Constraints

Route53 enforces these rules, and the code follows them.

### DELETE requests

A DELETE must repeat the record exactly as written: the value, the TTL, the routing policy and the health check.

- Grove builds each DELETE from the same arguments as the UPSERT: the current fields of the document and the constants in `dns.py`.
- If a DELETE does not match, Route53 answers `InvalidChangeBatch` and the record stays in place. `remove_dns_records` ignores that error, because it is also the answer for a record that is already gone. Nothing reports the record that stays.
- That record then sends a share of the customers to a box that no longer exists.

### Routing policy changes

An UPSERT cannot change one routing policy into another. A row of a box at the shared name can exist with a different routing policy, for example as a latency record.

- On each UPSERT, `get_other_policy_deletes` lists the record sets at the shared name. It selects the `A` rows that have the `SetId` of this box and a different routing policy.
- Grove deletes those rows verbatim, as listed, and writes the multivalue row in the same change batch.
- Two batches would leave the name empty between them, and resolvers cache that NXDOMAIN for the negative TTL of the zone.

### Health check deletion

Route53 does not delete a health check while a record still names it. Thus `GatewayServer.remove_dns_records` deletes the two records first and the health check second. A health check that is already gone (`NoSuchHealthCheck`) is not an error.

### Health check creation

`CallerReference` is the idempotency token for a health check. Grove builds it as `grove-<short name>-<creation time of the document>`. A crash can occur between the create call and the `db_set` that stores the id. That crash would leave a billed health check that nothing uses. It would also block its own retry permanently. Thus Grove recovers from `HealthCheckAlreadyExists`: it scans the health checks for the reference.
