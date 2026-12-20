# `cloud_provider/` — talking to the outside

Thin clients over provider APIs, plus the two things built on top: provisioning and reconciliation.
Nothing here reads or writes a doctype except `reconcile.py`.

| File | What it is |
|---|---|
| `base.py` | `CloudClient` — the contract, and `CloudClientError`. A `Cloud Provider` doc builds its own client (`client(region)`). |
| `aws.py` | `EC2Client`. |
| `runpod.py` | `RunPodClient`. |
| `dns.py` | `Route53Client`, and the two-tier record design. **Deliberately not a `CloudClient`** — see below. |
| `provisioner.py` | Turning a doc's wishes into a running instance. A spawn retries only the provider's create call, up to the Pod's `provision_retries`, `SPAWN_RETRY_DELAY` apart; every lifecycle call leaves a `Pod Activity` row, and `fail()` writes the terminal one. A pod whose engine answers its health path but fails the warmup request is left `Loading` with a blank `engine_url` — a Pod's Broken, since the route table needs both — and a Failure doc says why. That is for the bring-up only: `reconcile.sync_all` re-decides on the health path alone, so the pod flips back to Running; the Failure doc is what survives. |
| `schedule.py` | The hourly job: keeps each Pod inside its daily Up From / Down From window — one scheduled spawn per window (`scheduled_for` marks the day, so a spawn that gave up or a Stop pressed by hand holds), a terminate whenever a live pod is outside it. Jobs are de-duplicated per pod. |
| `reconcile.py` | The `*/5` job: the provider owns whether an instance is up, so this closes the drift lifecycle jobs leave behind. |

## Why Route53 is not a CloudClient

`CloudClient` is **one account in one region**, and every method on it is abstract. Route53 is global,
and adding its methods to that contract would break `RunPodClient`, which cannot implement any of
them. So `Route53Client` stands alone and the doctype assembles its arguments.

## Gateway DNS: one multivalue set per Geography

A Geography's gateways share one record set at its endpoint (`Geography.endpoint`, e.g. `eu.<zone>`),
so each geography is its own set:

```
in.<zone>   A, MULTIVALUE ANSWER, one row per GATEWAY in that geography, each with its own check
  SetId=gw1-ap-south-1  HealthCheckId=hc-1   → 13.x.x.x
  SetId=gw2-ap-south-1  HealthCheckId=hc-2   → 13.y.y.y
```

One record per IP is the escape from "one health check per record": a multivalue row carries a single
value and a single check, and Route53 drops the unhealthy rows out of the answer. With **every** row
unhealthy it still answers with up to eight of them, so the last gateway is never dropped from DNS —
a gateway in maintenance still receives clients, and they get its 503 with Retry-After.

**Ownership.** A Gateway Server owns its own name record, its multivalue row and its endpoint health
check, which is created once and kept on the box's current address and name (`GatewayServer.ensure_health_check`:
**Sync DNS Records** after a stop/start moves it, else it would probe the old IP for good) and probes
pathway's `/healthz` on :80. An ingress gets only its own name record.

## A Geography that moved: more than one endpoint

A **Geography Endpoint Move** (a Grove Job) changes a Geography's zone and endpoint with the gateways live. The
endpoint it left stays a row in the Geography's **Endpoints** table, with the hosted zone it lives in, and keeps
answering:

```
<new endpoint>   in <new zone>   the primary; each gateway writes its own row (as above)
<old endpoint>   in <old zone>   same gateways, same health checks; the Geography writes the set
```

- **The Geography owns the other endpoints' rows** (`Geography.sync_other_endpoints`). Every gateway
  DNS sync ends with it, so a new address or a new gateway reaches the old endpoint too. The set is
  replaced in one change batch (`replace_gateway_rows`): rows whose identifier is no longer a gateway
  are deleted as listed and the live ones upserted, so the name is never empty and a row written
  under a doc name since renamed does not linger. A CNAME would be simpler and is not possible: none
  is allowed at a zone apex, and an alias cannot cross hosted zones.
- **A gateway leaving** drops out of the other endpoints before its health check is deleted
  (`GatewayServer.remove_dns_records`): those rows name the check too.
- **The move, per box** (`Server.rename_to_zone`, then `move_records`): Machine and server renamed
  under the new zone, the instance named after its Machine at the cloud provider
  (`Machine.sync_instance_name`: the EC2 `Name` tag, which was written only at launch), records
  written there (the health check's name follows), the certificate deployed and the Admin URL moved
  to the new name (gateways and ingresses), one verified GET at the new name, then the box's A record
  in the old zone deleted as listed (`delete_records_at`). Gateways go first, so the new endpoint
  resolves seconds after the Geography starts handing it out; a caller that got it in the minute
  before the first gateway holds the new certificate fails verification until it lands. Vector is
  updated afterwards, as the move's last rows, on each box whose name or Machine's name changed.
- **What a gateway's routes name** — an ingress (`<short name>.<zone>`, built from the live zone at
  every push) and a Standalone Inference Server (each replica's stored Engine URL). Their A records
  are written under the new zone before the Geography switches (`NamedHost.sync_record_in`), and the
  records in the old zone go only after every gateway has been pushed routes with the new names.
  An Inference Server behind an ingress and a Monitoring Agent have no record: they are renamed and
  nothing else.
- **Remove** on a row deletes that endpoint's A sets as listed, drops the row and reissues the
  certificate without the name. A hosted zone already deleted is tolerated there, since a name on the
  certificate that can no longer be proven fails every renewal.

Not followed by the move: the old hosted zone and its delegation are deleted by hand, and
`agent.env` on a gateway or an ingress takes the new names at the next Deploy Agent — pathway
answers on any host name meanwhile, so nothing waits on it.

## Rules Route53 enforces that the code is shaped around

- **A DELETE must repeat the record exactly as written** — value, TTL, routing policy, health check.
  A DELETE that does not match leaves the record in place, which is a black hole for whatever share
  of customers resolve to a box that is gone. Rows whose old shape cannot be reconstructed are listed
  and deleted **verbatim**.
- **A routing policy cannot be UPSERTed into another one.** A box whose row at the shared name was
  written as a latency record finds the *same* record set under a different policy: it is deleted and
  written again in one change batch, not updated (`get_other_policy_deletes`). Two batches would leave
  the name empty in between, and resolvers cache that NXDOMAIN for the zone's negative TTL (900s).
- **A health check cannot be deleted while a record still names it.** Rows come off first, always.
  Getting this backwards leaks a billed check on every terminate and nothing surfaces it.
- **`CallerReference` is the idempotency token for a health check.** A crash between the create and
  the `db_set` that remembers the id would orphan a billed check answering to nobody *and* block its
  own retry forever, so `HealthCheckAlreadyExists` is recovered by scanning for the reference.

`HEALTH_CHECK_INTERVAL` / `HEALTH_CHECK_FAILURES` beside `TTL` (the shared row's) are the whole failover knob: 30×2 + 60s
TTL is ~120s of stale answers at base price; a 10s interval is ~80s at +$1/mo per check. A changed
failure count reaches a check that already exists at its box's next DNS sync (`update_health_check`
sends it); the interval is fixed at the create, so changing it means new checks.
`NAME_TTL` (300s) is a box's own name: dialled by the control plane, never failed over. Since a DELETE
repeats it, changing it needs **Sync DNS** on every live box first, or their deletes miss.
