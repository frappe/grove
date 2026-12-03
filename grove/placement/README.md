# grove/placement: which box gets a Model Replica

## Purpose

This package ranks the boxes that can take a new Model Replica. It also holds the lease that keeps two placements off one card at the same time. `fitting_gpus` selects the free cards of a box that fit a Model Deployment.

The package does not decide whether a box can take the Model Replica. `ModelDeployment._rejection` decides that. The scheduler itself is in `grove/grove/doctype/model_deployment/model_deployment.py`. The claim on a card is in `grove/infrastructure/doctype/gpu/gpu.py`.

Main sections:

- [How ranking works](#how-ranking-works)
- [Card addresses](#card-addresses)
- [Admission is separate from ranking](#admission-is-separate-from-ranking)
- [Policies](#policies)
- [Tuple order](#tuple-order)
- [Candidate field `has_local_weights`](#candidate-field-has_local_weights)
- [Concurrent placements on one card](#concurrent-placements-on-one-card)
- [Layout](#layout)
- [Operation](#operation): the two buttons, add a preference or a policy
- [Failure behavior](#failure-behavior)
- [Constraints](#constraints)

## How ranking works

A policy is a sort key over `Candidate`s. `POLICIES` in `base.py` holds one key function per policy. Each function returns a tuple, and the lower value wins. `ModelDeployment.ranked_placements` is the only place that selects the policy. A blank `placement_policy` means `balanced`.

`ModelDeployment.add_replica` with no box named is the scheduler. It runs these steps:

1. Grove reads every Inference Server that is `Active` and has `is_provisioned` set.
2. `_claims_by_box` reads the cards of their Machines (`cards_on`) and the Model Replicas on those boxes that hold a claim. A card is free when `held_by` is blank, or names a Model Replica that is not among them.
3. For each box, `fitting_gpus` keeps the free cards that fit the Model Deployment. A card fits when it has exactly the `gpu_type` (if the deployment names one) and at least `min_vram_gb` (if the deployment sets one).
4. Grove removes the cards that have a [lease](#purpose-of-the-lease).
5. `_rejection` gives each box a rejection text, or none. See [Admission is separate from ranking](#admission-is-separate-from-ranking).
6. `ranked_placements` sorts the boxes that have no rejection by the key of the policy.
7. `add_replica` tries the boxes in that order. For each box it takes the first `gpus_per_replica` fitting cards, in CUDA index order, and calls `_place`.
8. If a placement raises `GPUUnavailable`, `add_replica` tries the next box. Any other error stops it.

`_place` creates the Model Replica and takes its cards, or does neither:

1. It takes a lease on each card. If one card has a lease, it raises `GPUUnavailable`.
2. Inside a savepoint, it inserts the Model Replica with the cards as `Model Replica GPU` rows. `after_insert` claims the cards.
3. If the insert or a claim fails, it rolls back to the savepoint, releases the leases and raises the error again.
4. It commits. Then `setup()` puts the deploy job in the `long` queue.

`_place` does not release the lease of a placement that succeeded. That lease expires after 60 seconds.

## Card addresses

All code addresses a card by its GPU docname:

- `fitting_gpus` returns docnames.
- A `Candidate` holds docnames.
- The lease key contains the docname.
- A Model Replica pins docnames.

A CUDA index is a term for operators. Grove resolves it exactly once, in `cards_at`, at the place where an operator typed it. For the reason for this split, and for why a rented box identifies its cards by slot, see [`grove/infrastructure/doctype/gpu/README.md`](../infrastructure/doctype/gpu/README.md).

## Admission is separate from ranking

A policy ranks only the boxes that can already take the Model Replica. `ModelDeployment._rejection` decides whether a box is viable. This decision is not pluggable, on purpose. `_rejection` runs these checks in this order, and the first one that fails gives the rejection text:

| Order | The box is rejected when | Rejection text |
|---|---|---|
| 1 | The Machine and the Engine Image both record a CPU architecture, and the two differ. | `runs <box architecture>, and <engine image> is <image architecture>` |
| 2 | A Model Replica on the box in `Provisioning`, `Active` or `Broken` holds no card. | `<n> replica(s) here pin no cards, so what is free cannot be known` |
| 3 | The box has fewer free cards that fit than `gpus_per_replica`. | `<n> free card(s) match this shape, and it needs <gpus_per_replica>`. If the deployment names a type, ` of <gpu_type>` follows. |
| 4 | The engine reports `placement_errors` for the cards that Grove would take. | The errors of the engine, joined with `; `. |

Rules for the checks:

- A Machine with no `cpu_architecture` is an on-prem box. Check 1 does not run for it.
- For check 4, Grove builds the engine with `gpus_per_replica` cards and the lowest `vram_gb` among the cards that it would take.
- The `custom` engine reports no error. The vLLM engine reports the errors in the list below.

The vLLM engine (`serving/vllm.py`) reports an error in these cases:

- The GPU count does not divide evenly by `pipeline_parallel_size`.
- The Model has `attention_heads`, and the tensor parallel size does not divide them.
- The weights are served in bfloat16, and the compute capability is known and below 8.0.
- `kv_cache_dtype` starts with `fp8`, and the compute capability is known and below 8.9.
- The VRAM of the cards is known, and the weights of the Model (`weights_gb`) are larger than the usable VRAM (cards × `vram_gb` × `gpu_memory_utilization`).

### Compute capability in the scheduler

The compute capability of a card does not reach check 4. `_claims_by_box` reads it from the rows of `cards_on`, and `cards_on` does not select the `compute_capability` column. The results are:

- With 1 GPU per replica, the scheduler builds the engine with no compute capability. Thus the two capability checks do not run in the scheduler.
- The Model Replica runs them when Grove inserts it (`ModelReplica.set_serve_command`), with the figures of the cards that it pins. That refusal is not a `GPUUnavailable`. Thus `add_replica` stops with the error of the engine, and does not try the next box.
- With 2 or more GPUs per replica, `_rejection` raises a `TypeError` for each box that passes checks 1 to 3. Then `find_placement` and **Place a Replica** fail. **Add Replica** with a named box does not call `_rejection`.

### When no box is viable

`find_placement` throws one line per box: `<b><inference server></b>: <rejection text>`. If no Inference Server is Active and provisioned, the text is `No Inference Server is Active and provisioned.`

If every viable box raised `GPUUnavailable`, `add_replica` throws `Every box that could take a replica of <deployment> lost its cards to another placement while this one was being made. Try again.`

### Why the split

This split is the safety property. If a policy could skip the architecture check, Docker would pull the container without an error. The container would then fail at exec, deep inside a play. Nothing in the output would name the cause. `ModelReplica._validate_engine_architecture` refuses the same mismatch when a Model Replica is saved. With the split, the worst that a policy can do is choose badly among boxes that all pass the checks.

## Policies

| Policy | Order | For |
|---|---|---|
| `balanced` | warm box → thinnest region → tightest fit → fewest replicas | the default |
| `pack` | warm box → tightest fit → fewest replicas | batch work; region is not weighed at all, so replicas gather |
| `spread` | thinnest region → emptiest box → warm box → fewest replicas | maximum separation |

Each preference reads one field of the `Candidate`:

| Preference | Field | Value |
|---|---|---|
| Warm box | `has_local_weights` | See [Candidate field `has_local_weights`](#candidate-field-has_local_weights). |
| Thinnest region | `replicas_in_region` | The Model Replicas of this Model Deployment in the Region of the box. A `Draft` replica counts. |
| Tightest fit, emptiest box | `surplus` | The free cards that fit, minus `gpus_per_replica`. |
| Fewest replicas | `active_replicas` | The Model Replicas of any deployment on the box in `Provisioning`, `Active` or `Broken`. |

Tightest fit (`surplus`) and emptiest box (`-surplus`) are the best fit and the worst fit of bin packing. It is easy to reverse them. Best fit consolidates, and worst fit distributes:

- With the tightest box, the partly used box wins each time until it is full.
- With the emptiest box, the next Model Replica finds that a different box is emptiest, and goes there.

For this reason, `pack` uses the tightest fit.

Every policy ends in `active_replicas`. Thus two boxes that differ only in that count get different keys. `test_every_policy_ends_in_a_total_order` checks this. Two boxes with equal keys keep the order in which Grove read the Inference Servers.

## Tuple order

The key of a policy is one value per preference, in the order of the policy. Grove sorts the viable boxes by the key, and the lowest key is first. Thus a later element has an effect only where every earlier element ties. For example, `balanced` puts the warm box first. An emptier box never wins over a warm box. It only breaks a tie between two warm boxes.

Thus only the order of the tuple expresses the ranking. There is no weighting, no normalisation and no arithmetic between elements. There are two reasons:

- With a weighted sum, nobody can answer "why did it pick that box" during an incident.
- Each of these preferences is a strict tiebreak. It is not a quantity to trade against the others.

## Candidate field `has_local_weights`

`has_local_weights` is true when both of these conditions are true:

- A Model Replica of the same Model is on this box in `Provisioning`, `Active` or `Broken`. The replica can belong to any Model Deployment.
- The Model has no `weights_s3_uri`.

Grove derives the field only from its own records. Grove never reads it back from a box.

It does not read `Compile Cache`, on purpose. That doctype registers the compile caches in the weights bucket, with one row per model, GPU model, tensor parallel size and image digest. A hit means that any box with that image can pull the cache. It does not mean that this box holds anything. With `Compile Cache`, every box would get the same score, and the score would mean nothing.

The field is false for a Model that has `weights_s3_uri` set. Those weights stream from S3 in the same way on every box, so no box is warmer than another. If the warm-box element had an effect here, every Model Replica would go to one box for no gain.

## Concurrent placements on one card

Ranking decides which box. This section describes what happens when two placements pick the same card at the same time. There are three layers. Only the middle layer, `GPU.held_by`, is authoritative.

| Layer | Where | Owns | Cost if lost |
|---|---|---|---|
| Lease | Redis, `grove:gpu_lease:<gpu>`, TTL `60s` | Nothing. It is a hint that a placement is in progress. | A rival blocks and does not skip. The result is still correct. |
| `GPU.held_by` | MariaDB, a column on the card | The card | Two engines on one card |
| `Model Replica GPU` | MariaDB, child row | Which cards this Model Replica was given. This is config for the run script. | A wrong `--tensor-parallel-size` or device list |

### Claim by compare-and-swap

The card owns its claim. Thus a claim is a single conditional `UPDATE` (`gpu.claim`):

```sql
update `tabGPU` set held_by = %(replica)s, modified = now()
where name = %(gpu)s and (held_by is null or held_by = '')
```

- `UPDATE` reads CURRENT rows, not the snapshot of the transaction. Thus only one caller can see an empty `held_by`, however stale its own view is.
- The read-back that follows shows which caller won. `claim` returns `True` only when `held_by` is the caller.
- `ModelReplica.claim_gpus` claims the cards of a Model Replica one by one. A card that the replica already holds is skipped.
- If a card has a different holder, `claim_gpus` first calls `release_if_stale`. That frees the card when the holder is in no claim-holding status, or no longer exists.
- If one claim fails, `claim_gpus` releases the cards that it took and raises `GPUUnavailable`: `GPU <CUDA index> on <inference server> was taken by <holder> first.`
- `add_replica` catches `GPUUnavailable` and moves to the next box that `ranked_placements()` already ranked.
- The claim uses no explicit lock: no `for_update` and no advisory lock. The `UPDATE` holds the InnoDB lock of the GPU row until its transaction commits.

For the reason that the claim is a column and not a row of its own, see [Claim](../infrastructure/doctype/gpu/README.md#claim).

Kubernetes and Nomad use the same design:

1. Decide on a view that can be stale.
2. Let one authoritative write be the truth.
3. Put the loser back in the queue.

The Nomad documentation says that schedulers run "without locking or reservations", and that the leader rejects conflicting plans. Mesos is the opposite example. It locked resources into exclusive offers. Resource hoarding then caused deadlocks in gang-scheduled jobs. Mesos filed MESOS-1607 to move "from mutual exclusion toward optimistic competition".

### Engine port lock

The engine port is the one explicit lock. It is the exception that shows why the card does not need one. A port is not a column that a compare-and-swap can own. It is the lowest free port, from 8080 up, among the Model Replicas of the box that are not `Terminated`. Thus `_assign_engine_port` does two things:

1. It locks the Inference Server row (`for_update`).
2. It reads the siblings with a locking read. A plain `SELECT` would answer from the snapshot of the transaction and would miss a port that a rival just committed.

The rival waits until the insert of the first Model Replica commits, and then sees the port.

### Purpose of the lease

Two facts about a database claim make the lease necessary.

1. An uncommitted claim blocks rivals. It does not reject them.
   - InnoDB locks the GPU row for an in-flight `UPDATE`.
   - Thus a second placement on the same card does not fail fast. It waits for the entire transaction of the winner and holds a connection.
   - Frappe commits at the end of the request. Without an earlier commit, the wait would be all of `add_replica`, including `setup()`.
   - Thus `_place` commits immediately after the claim, before anything slow. This limits the wait to the insert and the claim.
2. A committed claim is still invisible under `REPEATABLE READ`, which is the MariaDB default.
   - A transaction that read before the claim was committed keeps its snapshot. When it reads again, it still sees the card as free.
   - Thus no isolation level makes an in-flight placement visible. `READ COMMITTED` would help only after the commit.

The lease covers both facts. Grove writes the lease before the row and reads it outside any transaction. The code uses the lease in three places:

- `lease.take` writes one key per card with `SET NX` and a TTL of 60 seconds (`LEASE_TTL`). The value is the name of the Model Deployment. If one card already has a lease, `take` deletes the keys that it wrote and returns `False`.
- `_candidate` removes the cards that have a lease (`lease.leased`) from the free cards of a box. Thus a rival does not rank a box on those cards.
- `_place` raises `GPUUnavailable` when `take` returns `False`: `A placement already in flight holds a card on <machine>.` Thus the rival moves to the next box and never waits in a queue.

`lease.release` deletes the keys. `_place` calls it only when a placement fails. The lease of a successful placement stays until its TTL ends. The reason is fact 2: a rival with an older snapshot still cannot see the claim.

### Authoritative and advisory data

Grove can lose a lease safely. Grove cannot lose a claim safely.

- The lease is in the cache Redis of the bench (`frappe.cache`). A bench configures that Redis with `allkeys-lru`, `appendonly no` and `save ""`. Thus Redis can evict any key, and it persists nothing.
- If Redis is flushed, placement stays correct, but rivals block.
- If ownership were in Redis, a flush would report every card in the fleet as free. The next placement would then double-book all of them, with no error.

Thus the hint is in a place where its loss is cheap. Ownership is in a place that is durable and transactional with the Model Replica that holds it.

### When a Model Replica holds a claim

`CLAIM_HOLDING_STATUSES` = `Draft` + `GPU_CLAIMING_STATUSES` (`Provisioning`, `Active`, `Broken`).

- `Draft` holds. This is the main point: a Model Replica takes its cards at the moment that its row exists (`after_insert`), before any deploy.
- `Provisioning` holds. `deploy_model` takes the claim again before it sets the status, because **Deploy** is also available on an `Inactive` replica.
- `Broken` keeps the cards. With `--restart unless-stopped`, an engine in a crash loop comes back onto its cards.
- `Inactive` and `Terminated` release. A stopped container holds no VRAM.
- `start()` takes the cards again, in the request and before the job. It fails with the `GPUUnavailable` text if a sibling took them in the meantime.
- Deleting a Model Replica releases its cards (`on_trash`).

The status changes through `db.set_value`, which never runs `validate`. Thus each code path that changes the status settles the claims itself:

| Code path | Status | Claims |
|---|---|---|
| `deploy_model`, before the play | `Provisioning` | It calls `claim_gpus()` first. |
| `_land_state`, after a deploy, a reconfigure, a stop, a start or a teardown play | `Active`, `Broken`, `Inactive` or `Terminated` | It calls `sync_gpu_claims()`: claim in a claim-holding status, release in any other. |
| `failure._mark_broken`, when a deploy or reconfigure job raises in `Provisioning` | `Broken` | It changes no claim. `Broken` holds. |
| `InferenceServer.terminate_replicas`, when the box becomes `Terminated` | `Terminated` | It clears `held_by` on the cards directly. |

## Layout

| File | Owns |
|---|---|
| `base.py` | `fitting_gpus` and `POLICIES`: the three sort keys. |
| `data_models.py` | `Candidate`: one box measured against one Model Deployment. `BoxClaims`: the cards and Model Replicas of one box. |
| `lease.py` | The Redis hint that keeps two placements off one card. It is advisory and owns nothing. |

The tests are in `grove/tests/test_placement.py` and `grove/tests/test_lease.py`.

## Operation

### Place a replica

The Model Deployment form has two buttons:

| Button | Call | Result |
|---|---|---|
| **Place a Replica** | `add_replica()` | The scheduler selects the box and the cards. See [How ranking works](#how-ranking-works). |
| **Add Replica** | `add_replica(inference_server, gpus)` | The operator selects an Active box and types CUDA indexes. No check of `_rejection` runs, and nothing is ranked. |

Rules for **Add Replica**:

- The dialog shows the cards of the box and their holders (`InferenceServer.get_gpu_allocation`).
- `cards_at` changes the CUDA indexes to GPU docnames. An index that the box does not have gives `<machine> has no card at CUDA index <n>. Re-scan the box.`
- The validation of the Model Replica still applies: the architecture, the count of cards, cards of this box only, and the `placement_errors` of the engine.
- Blank indexes give a Model Replica that pins no card. Its container runs with `--gpus all`. While it is in `Provisioning`, `Active` or `Broken`, check 2 keeps the scheduler off that box.

### Add a preference

1. Add one element to the tuple of the policy, at the position that its priority needs. The lower value wins.
2. Make the element read only the `Candidate`.

A preference that needs a query reads a value that the caller must measure and put on the `Candidate`. There, Grove measures it once for the whole fleet, and not once per box.

### Add a policy

1. Add one entry to `POLICIES`.
2. Add the same string, verbatim and in lowercase, to the options of the `Model Deployment.placement_policy` Select.

An unknown policy string raises a `KeyError`. It does not fall back to a default. `find_placement` does not change.

## Failure behavior

| What happens | Result |
|---|---|
| Redis is flushed, or evicts the leases | The leases are gone. Rivals block on the locked GPU row. Correctness is not affected. |
| A worker dies in the middle of a placement | The lease expires by TTL. MariaDB rolls back the uncommitted Model Replica and its claim. |
| A worker dies between a status change and the release | The card stays held by a replica that holds no claim. The scheduler counts it as free, and `release_if_stale` frees it at the next claim. |
| A Draft Model Replica is abandoned | Its cards stay held until it is deleted. The GPU table of the box names the holder. |
| Two placements pick the same card | One wins the compare-and-swap. With **Place a Replica**, the other tries the next ranked box. With **Add Replica**, the other gets the error. |
| The insert of the Model Replica fails for a different reason | `_place` rolls back and releases the leases. `add_replica` stops with that error. |

## Constraints

- Ranking imports no frappe. A `Candidate` arrives already measured against the shape of one Model Deployment. Thus the tests of `base.py` are pure: no site, no mocking, no fixtures. `lease.py` is the exception: see [Purpose of the lease](#purpose-of-the-lease).
- `leased()` uses `get`, never `exists`. `RedisWrapper` leaves `set`/`get`/`delete` as the raw client. It overrides `exists()` to run the name through `make_key`, which adds the `db_name` prefix. If you mix them, Grove writes and reads the lease under different keys. Then every card reports free, and the skip does nothing. `test_lease.py` fails if the lease calls `exists()`.
- `LEASE_TTL = 60` is an estimate. The TTL must be longer than a placement plus the stale-read window of a transaction that started immediately before it. No code measures either time.
- Lease keys have no namespace per site. The key contains the docname of the card, which is a random hash. One Grove site per bench is safe. Two sites of one bench would share these keys. If one name existed on both sites, one site would skip the cards of the other.
- There is no fairness and no queue. The placement that claims a card first holds it.
