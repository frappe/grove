# grove/placement: which box gets a Model Replica

## Purpose

This package ranks the boxes that can take a new Model Replica, and it keeps two placements off one card. It does not decide whether a box can take the Model Replica. `ModelDeployment._rejection` decides that.

Main sections:

- [How ranking works](#how-ranking-works)
- [Card addresses](#card-addresses)
- [Admission is separate from ranking](#admission-is-separate-from-ranking)
- [Policies](#policies)
- [Tuple order](#tuple-order)
- [Candidate field `has_local_weights`](#candidate-field-has_local_weights)
- [Concurrent placements on one card](#concurrent-placements-on-one-card)
- [Layout](#layout)
- [Operation](#operation): add a preference or a policy
- [Failure behavior](#failure-behavior)
- [Constraints](#constraints)

## How ranking works

A policy is a sort key over `Candidate`s. `POLICIES` in `base.py` holds one tuple per policy. The lower value wins. `ModelDeployment.ranked_placements` is the only place that selects the policy.

## Card addresses

All code addresses a card by its GPU docname:

- `fitting_gpus` returns docnames.
- A `Candidate` holds docnames.
- The lease key contains the docname.
- A Model Replica pins docnames.

A CUDA index is a term for operators. Grove resolves it exactly once, in `cards_at`, at the place where an operator typed it. For the reason for this split, and for why a rented box identifies its cards by slot, see [`grove/infrastructure/doctype/gpu/README.md`](../infrastructure/doctype/gpu/README.md).

## Admission is separate from ranking

A policy ranks only the boxes that can already take the Model Replica. `ModelDeployment._rejection` decides whether a box is viable. This decision is not pluggable, on purpose. A box is viable when it passes these checks:

- The architecture of the engine image matches the box.
- The box has enough free cards.
- The cards meet the `gpu_type` and `min_vram_gb` of the Model Deployment.
- The engine reports no `placement_errors`.

This split is the safety property. If a policy could skip the architecture check, Docker would pull the container without an error. The container would then fail at exec, deep inside a play. Nothing in the output would name the cause. `_validate_engine_architecture` exists to stop exactly this failure. With the split, the worst that a policy can do is choose badly among boxes that all work.

## Policies

| Policy | Order | For |
|---|---|---|
| `balanced` | warm box → thinnest region → tightest fit → fewest replicas | the default |
| `pack` | warm box → tightest fit → fewest replicas | batch work; region is not weighed at all, so replicas gather |
| `spread` | thinnest region → emptiest box → warm box → fewest replicas | maximum separation |

Tightest fit (`surplus`) and emptiest box (`-surplus`) are the best fit and the worst fit of bin packing. It is easy to reverse them. Best fit consolidates, and worst fit distributes:

- With the tightest box, the partly used box wins each time until it is full.
- With the emptiest box, the next Model Replica finds that a different box is emptiest, and goes there.

For this reason, `pack` uses the tightest fit.

Every policy ends in `active_replicas`, which breaks a tie that remains. Thus two boxes that are equal in everything that a policy reads still have a deterministic order. Without it, placement would move between the two boxes from run to run. `test_every_policy_ends_in_a_total_order` checks this.

## Tuple order

The key of a policy is one number per preference, in the order of the policy. The winner is the `min`. Thus a later element has an effect only where every earlier element ties. For example, `balanced` puts the warm box first. An emptier box never wins over a warm box. It only breaks a tie between two warm boxes.

Thus only the order of the tuple expresses the ranking. There is no weighting, no normalisation and no arithmetic between elements. There are two reasons:

- With a weighted sum, nobody can answer "why did it pick that box" during an incident.
- In practice, each of these preferences is a strict tiebreak. It is not a quantity to trade against the others.

## Candidate field `has_local_weights`

`has_local_weights` means that a sibling Model Replica of the same Model is already on this box. Grove derives it only from its own state. Grove never reads it back from a box. This is the Grove rule for desired state.

It does not read `Compile Cache`, on purpose. That doctype registers the shared S3 bucket, with a key of image digest, GPU and TP. A hit means that any box with that image can pull the cache. It does not mean that this box holds anything. With `Compile Cache`, every box would get the same score, and the score would mean nothing.

It is also false for a Model that has `weights_s3_uri` set. Those weights stream from S3 in the same way on every box, so no box is warmer than another. If the warm-box element had an effect here, every Model Replica would go to one box for no gain.

## Concurrent placements on one card

Ranking decides which box. This section describes what happens when two placements pick the same card at the same time. There are three layers. Only the middle layer, `GPU.held_by`, is authoritative.

| Layer | Where | Owns | Cost if lost |
|---|---|---|---|
| Lease | Redis, `grove:gpu_lease:<gpu>`, TTL `60s` | Nothing. It is a hint that a placement is in progress. | A rival blocks and does not skip. The result is still correct. |
| `GPU.held_by` | MariaDB, a column on the card | The card | Two engines on one card |
| `Model Replica GPU` | MariaDB, child row | Which cards this Model Replica was given. This is config for the run script. | A wrong `--tensor-parallel-size` |

### Claim by compare-and-swap

The card owns its claim. Thus a claim is a single conditional `UPDATE`:

```sql
update `tabGPU` set held_by = %(replica)s, modified = now()
where name = %(gpu)s and (held_by is null or held_by = '')
```

- `UPDATE` reads CURRENT rows, not the snapshot of the transaction. Thus only one caller can see an empty `held_by`, however stale its own view is.
- The read-back that follows shows which caller won.
- `add_replica` treats a `False` as "the card went to someone else". It moves to the next box that `ranked_placements()` already ranked.
- The claim takes no lock at any point.

For the reason that the claim is a column and not a row of its own, see [Claim](../infrastructure/doctype/gpu/README.md#claim).

Kubernetes and Nomad use the same design:

1. Decide on a view that can be stale.
2. Let one authoritative write be the truth.
3. Put the loser back in the queue.

The Nomad documentation says that schedulers run "without locking or reservations", and that the leader rejects conflicting plans. Mesos is the opposite example. It locked resources into exclusive offers. Resource hoarding then caused deadlocks in gang-scheduled jobs. Mesos filed MESOS-1607 to move "from mutual exclusion toward optimistic competition".

### Engine port lock

The engine port is the one lock. It is the exception that shows why the card does not need a lock. A port is not a column that a compare-and-swap can own. It is the lowest gap in a set of siblings. Thus `_assign_engine_port` does two things:

1. It locks the Inference Server row (`for_update`).
2. It reads the siblings with a locking read. A plain `SELECT` would answer from the snapshot of the transaction and would miss a port that a rival just committed.

The rival waits some milliseconds for the insert to commit, and then sees the port.

### Purpose of the lease

Two facts about a database claim make the lease necessary. Both were measured on a real bench, not assumed.

1. An uncommitted claim blocks rivals. It does not reject them.
   - InnoDB locks the GPU row for an in-flight `UPDATE`.
   - Thus a second placement on the same card does not fail fast. It waits for the entire transaction of the winner and holds a connection.
   - Frappe commits at the end of the request. Without an earlier commit, the wait would be all of `add_replica`, including `setup()`.
   - Thus `_place` commits immediately after the claim, before anything slow. This limits the wait to the update.
2. A committed claim is still invisible under `REPEATABLE READ`, which is the MariaDB default here.
   - A transaction that read before the claim was committed keeps its snapshot. When it reads again, it still sees the card as free.
   - Thus no isolation level makes an in-flight placement visible. `READ COMMITTED` would help only after the commit.

The lease covers both facts. Grove writes the lease before the row and reads it outside any transaction. Thus a rival sees the lease immediately, skips the card, and never waits in a queue.

### Authoritative and advisory data

Grove can lose a lease safely. Grove cannot lose a claim safely.

- Redis here is `allkeys-lru` with `appendonly no` and `save ""`. Redis can evict any key, and it persists nothing.
- If Redis is flushed, placement stays correct, but rivals block.
- If ownership were in Redis, a flush would report every card in the fleet as free. The next placement would then double-book all of them, with no error.

Thus the hint is in a place where its loss is cheap. Ownership is in a place that is durable and transactional with the Model Replica that holds it.

### When a Model Replica holds a claim

`CLAIM_HOLDING_STATUSES` = `Draft` + `GPU_CLAIMING_STATUSES` (`Provisioning`, `Active`, `Broken`).

- `Draft` holds. This is the main point: a Model Replica takes its cards at the moment that its row exists, before any deploy.
- `Provisioning` holds, because `deploy_model` checks the claim before it changes the status.
- `Broken` keeps the cards. With `--restart unless-stopped`, an engine in a crash loop comes back onto its cards.
- `Inactive` releases, because a stopped container holds no VRAM. `start()` takes the cards again. It fails with a clear error if a sibling took them in the meantime.

The status changes through `db.set_value`, which never runs `validate`. Thus the controller does not settle the claims. `sync_gpu_claims()` settles them after each status change.

## Layout

| File | Owns |
|---|---|
| `base.py` | `fitting_gpus` and `POLICIES`: the three sort keys. |
| `data_models.py` | `Candidate`: one box measured against one Model Deployment. `BoxClaims`: the cards and Model Replicas of one box. |
| `lease.py` | The Redis hint that keeps two placements off one card. It is advisory and owns nothing. |

## Operation

### Add a preference

1. Add one element to the tuple of the policy, at the position that its priority needs. The lower value wins.
2. Make the element read only the `Candidate`.

A preference that needs a query reads a value that the caller must measure and put on the `Candidate`. There, Grove measures it once for the whole fleet, and not once per box.

### Add a policy

1. Add one entry to `POLICIES`.
2. Use the `Model Deployment.placement_policy` Select option as the policy string, verbatim and in lowercase.

An unknown policy string raises an error. It does not fall back to a default. `find_placement` does not change.

## Failure behavior

| What happens | Result |
|---|---|
| Redis is flushed, or evicts the leases | The leases are gone. Rivals block on the locked GPU row. Correctness is not affected. |
| A worker dies in the middle of a placement | The lease expires by TTL. The savepoint rolled the Model Replica back. |
| A worker dies after the claim and before the release | The card stays held. `release_if_stale` frees it when the next placement wants it. |
| A Draft Model Replica is abandoned | Its cards stay held until it is deleted. The allocation panel names the holder. |
| Two placements pick the same card | One wins the compare-and-swap. The other takes the next ranked box. |

## Constraints

- Ranking imports no frappe. A `Candidate` arrives already measured against the shape of one Model Deployment. Thus the tests of `base.py` are pure: no site, no mocking, no fixtures. `lease.py` is the exception: see [Purpose of the lease](#purpose-of-the-lease).
- `leased()` uses `get`, never `exists`. `RedisWrapper` leaves `set`/`get`/`delete` as the raw client. It overrides `exists()` to run the name through `make_key`, which adds the `db_name` prefix. If you mix them, Grove writes and reads the lease under different keys. Then every card reports free, and the skip does nothing. Unit tests do not find this error. Only a test against live Redis finds it.
- `LEASE_TTL = 60` is an estimate. The TTL must be longer than a placement plus the stale-read window of a transaction that started immediately before it. No code measures either time.
- Lease keys have no namespace per site. The key contains the docname of the card. The docname is unique across a fleet but not across benches. One Grove site per bench is safe. Two sites would share these keys. If one name existed on both sites, one site would skip the cards of the other.
- There is no fairness. Optimistic competition has no concept of fairness. The autoscaler of slab 4 places in a loop, so it wins against the button press of an operator every time. This is the documented disadvantage of Omega, and this code does not solve it.
