# grove/infrastructure/cloud_provider: provider clients and DNS

## Purpose

This package holds thin clients for the provider APIs. It also holds the two features built on them: provisioning and reconciliation. The clients (`base.py`, `aws.py`, `runpod.py`, `dns.py`) do not read or write a doctype. `provisioner.py`, `schedule.py` and `reconcile.py` do.

## Provisioning

`provisioner.py` turns the settings of a document into a running instance.

- A spawn retries only the create call of the provider. It retries up to the `provision_retries` of the Pod, with `SPAWN_RETRY_DELAY` between attempts.
- Each lifecycle call writes a `Pod Activity` row. `fail()` writes the final row.

The engine of a Pod can answer its health path and still fail the warmup request. In that case:

- The Pod stays `Loading` with a blank `engine_url`. For a Pod, this is the same as Broken, because the route table needs a Running status and an `engine_url`.
- A Failure document gives the cause.

This applies to the bring-up only. `reconcile.sync_all` decides again from the health path alone, so the Pod changes back to Running. Only the Failure document remains.

## Pod schedule

`schedule.py` is the hourly job. It keeps each Pod inside its daily **Up From** / **Down From** window.

- Inside the window, it schedules one spawn per window. `scheduled_for` marks the day. Thus a spawn that stopped its retries stays stopped, and a **Stop** that an operator pressed stays in effect.
- Outside the window, it terminates a live Pod each time that it finds one.
- Jobs are de-duplicated per Pod.

## Route53 client

`Route53Client` is not a `CloudClient`, on purpose. `CloudClient` is one account in one region, and each of its methods is abstract. Route53 is global. If its methods were in that contract, `RunPodClient` would break, because it cannot implement any of them. Thus `Route53Client` is a separate class, and the doctype assembles its arguments.

## Gateway DNS records

There is one multivalue set per Geography. The gateways of a Geography share one record set at its endpoint (`Geography.endpoint`, for example `eu.<zone>`). Thus each Geography is its own set:

```
in.<zone>   A, MULTIVALUE ANSWER, one row per GATEWAY in that geography, each with its own check
  SetId=gw1-ap-south-1  HealthCheckId=hc-1   → 13.x.x.x
  SetId=gw2-ap-south-1  HealthCheckId=hc-2   → 13.y.y.y
```

Route53 permits one health check per record. One record per IP is the way around this limit:

- A multivalue row holds one value and one health check.
- Route53 removes the unhealthy rows from the answer.
- If every row is unhealthy, Route53 still answers with up to 8 of them. Thus DNS never drops the last gateway.
- A gateway in maintenance still receives clients. They get its 503 with Retry-After.

### Record ownership

A Gateway Server owns three items:

- Its own name record.
- Its multivalue row.
- Its endpoint health check. The health check probes `/healthz` of pathway on port 80.

Grove creates the health check once and keeps it on the current address of the box (`GatewayServer.ensure_health_check`). After a stop and start, use **Sync DNS Records** to move it. If you do not, it probes the old IP permanently.

An ingress gets only its own name record.

## Layout

| File | Owns |
|---|---|
| `base.py` | `CloudClient`, which is the contract, and `CloudClientError`. A `Cloud Provider` document builds its own client with `client(region)`. |
| `aws.py` | `EC2Client`. |
| `runpod.py` | `RunPodClient`. |
| `dns.py` | `Route53Client` and the DNS records. See [Route53 client](#route53-client) and [Gateway DNS records](#gateway-dns-records). |
| `provisioner.py` | Turns the settings of a document into a running instance. See [Provisioning](#provisioning). |
| `schedule.py` | The hourly job that keeps each Pod inside its daily window. See [Pod schedule](#pod-schedule). |
| `reconcile.py` | The `*/5` job. The provider owns whether an instance is up, so this job closes the drift that lifecycle jobs leave. |

## Configuration

`HEALTH_CHECK_INTERVAL`, `HEALTH_CHECK_FAILURES` and `TTL` together are the only failover setting. `TTL` is the TTL of the shared row.

- 30×3 + 60s TTL gives ~150s of stale answers at base price.
- 10×2 gives ~50s at +$1/mo per check.

If you change them, you must also call `update_health_check` on the health checks that already exist. No code reconciles that.

`NAME_TTL` (300s) is the TTL of the own name of a box. Grove dials that name, and it never fails over. A DELETE repeats the TTL. Thus before you change `NAME_TTL`, use **Sync DNS Records** on every live box. If you do not, their deletes do not match.

## Constraints

Route53 enforces these rules, and the code follows them.

### DELETE requests

A DELETE must repeat the record exactly as written: the value, the TTL, the routing policy and the health check.

- If a DELETE does not match, the record stays in place.
- That record then sends a share of the customers to a box that no longer exists.
- If Grove cannot construct the old shape of a row again, Grove lists the row and deletes it verbatim.

### Routing policy changes

An UPSERT cannot change one routing policy into another. A row of a box at the shared name can exist as a latency record. The box then finds the same record set with a different policy.

- Grove deletes the row and writes it again in one change batch (`get_other_policy_deletes`). It does not update the row.
- Two batches would leave the name empty between them. Resolvers cache that NXDOMAIN for the negative TTL of the zone (900s).

### Health check deletion

Route53 does not delete a health check while a record still names it. Always remove the rows first. If the order is wrong, every terminate leaves a billed health check, and nothing shows it.

### Health check creation

`CallerReference` is the idempotency token for a health check. A crash can occur between the create call and the `db_set` that stores the id. That crash would leave a billed health check that nothing uses. It would also block its own retry permanently. Thus Grove recovers from `HealthCheckAlreadyExists`: it scans for the reference.
