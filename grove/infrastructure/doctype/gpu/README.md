# grove/infrastructure/doctype/gpu: card identity and names

## Purpose

`GPU` is the source of truth for the hardware that exists. This file is about identity: which string names a card, and what happens when the answer changes. It does not cover the ranking of boxes, the lease or the claim race. For those, see [`grove/placement/README.md`](../../../placement/README.md).

Main sections:

- [Doctypes](#doctypes)
- [Claim](#claim)
- [Identifiers](#identifiers)
- [Discovery](#discovery)
- [Scan reconciliation](#scan-reconciliation)
- [GPU Type catalogue](#gpu-type-catalogue)
- [Card order](#card-order)
- [Interconnect](#interconnect)
- [Capability checks](#capability-checks)
- [Not built](#not-built)

## Doctypes

| Doctype | Owns |
|---|---|
| `GPU` | One card. See [GPU fields](#gpu-fields). |
| `GPU Type` | One record per card type. It holds `vram_gb`, `compute_capability`, and every spelling that a source has reported. |
| `GPU Type Alias` | Child table of `GPU Type`. One reported spelling (`alias`). |
| `Machine GPU` | Child table. The grid on the Machine form. Each reconcile rewrites it. |

`Machine GPU` is a read-only mirror that the Machine form shows. `Model Replica GPU` holds the cards that a Model Replica was given. Both link to the card and copy their other columns from it (`fetch_from`) each time their parent is saved.

### GPU fields

The name of a `GPU` is a random hash. Every field is read only in Desk.

| Field | Content | Written by |
|---|---|---|
| `machine` | The Machine that the card is in. | The reconcile, at insert. |
| `gpu_type` | A Link to the `GPU Type`. | The reconcile. |
| `device_id` | The id that the container runtime gets. See [`device_id` forms](#device_id-forms). | The reconcile. |
| `gpu_index` | The CUDA slot: 0, 1, 2. | The reconcile. |
| `vram_gb` | A copy of `GPU Type.vram_gb`. | The reconcile and `GPUType.on_update`. |
| `compute_capability` | A copy of `GPU Type.compute_capability`. | The reconcile and `GPUType.on_update`. |
| `held_by` | The Model Replica that holds the card, or blank. | `claim` and `release`. |

## Claim

The claim is the `held_by` field on the card. A Model Replica takes it by compare-and-swap. The claim is not a row of its own.

`gpu.py` holds the three functions that change it:

| Function | Work |
|---|---|
| `claim(gpu, replica)` | One `UPDATE` sets `held_by` to the replica, only where `held_by` is blank. A read-back follows. The result is `True` only when the replica holds the card. |
| `release(gpu, replica)` | One `UPDATE` clears `held_by`, only where `held_by` is that replica. Thus a replica cannot release the card of a different replica. |
| `release_if_stale(gpu)` | It clears `held_by` when the holder is not in `Draft`, `Provisioning`, `Active` or `Broken`, or no longer exists. |

These callers use them:

- `ModelReplica.claim_gpus` claims every card that the Model Replica pins. If one claim fails, it releases the cards that it took and raises `GPUUnavailable`.
- `claim_gpus` runs when the Model Replica is inserted, at **Start**, at the start of a deploy, and after each play that leaves a claim-holding status.
- `ModelReplica.release_gpus` releases every card that the Model Replica holds. It runs when a play leaves the replica `Inactive` or `Terminated`, and when the replica is deleted.
- `InferenceServer.terminate_replicas` clears `held_by` directly when the box becomes `Terminated`.

For the statuses and the race between two placements, see [Concurrent placements on one card](../../../placement/README.md#concurrent-placements-on-one-card).

### Why the claim is a column

A claim row would need a name that comes from the card that it holds. Every candidate name is bad:

- A UUID makes a docname that a person cannot read.
- A CUDA index cannot express a MIG slice.
- A truncated UUID is shorter, but it can collide silently, and the collision depends on the data.

A column needs no name. A column also has these properties:

- It cannot exist longer than the card.
- It cannot name a card that does not exist.
- It goes away when a scan prunes the row.

The last property is the reason that the [scan reconciliation](#scan-reconciliation) rules are important. If a `GPU` row is deleted, its claim is deleted too. Every `Model Replica GPU` row that points at it is then left without a target.

## Identifiers

A card has three identifiers. They have different jobs, and you cannot use one in place of another.

| | GPU docname | `device_id` | `gpu_index` |
|---|---|---|---|
| Is | A random hash. | `GPU-70d1…`, or a bare index as a placeholder. | The CUDA slot: 0, 1, 2. |
| For | Grove's own references: the lease, the claim, every pin. | The container runtime, and pass 1 of the scan match. | People: grids, the **Add Replica** dialog, error messages, ordering. Also pass 2 of the scan match. |
| Stable across | Each scan that matches the card. | A reseat, a re-scan, a reorder. | A stop/start on rented hardware. |

### How Grove pins a card

Grove pins a card with `docker run --gpus '"device=<device_id,…>"'`. The template is `vllm-container-run.sh.j2`. The value is the `device_id` of each card that the Model Replica pins, in the order of its `Model Replica GPU` rows. The container toolkit accepts "a comma-separated list of GPU UUID(s) or index(es)". Inside the container, CUDA gives the devices new numbers, `0..N-1`.

A Model Replica that pins no card runs with `--gpus all`.

Grove does not set `CUDA_VISIBLE_DEVICES`. The Ansible variable that carries the device list has the name `vllm_cuda_visible_devices`, but the template uses it only for `--gpus`. Keep it this way, for two reasons:

- Older vLLM versions crash on a UUID in that variable. `device_id_to_physical_device_id` called `int(physical_device_id)` (vllm-project/vllm#32569). Through the runtime, vLLM sees only plain indexes, with any engine image that is pinned.
- `CUDA_DEVICE_ORDER` has the default `FASTEST_FIRST`, but `nvidia-smi` lists cards by PCI bus. Thus on a box with mixed cards, one index means two different cards, depending on which tool you ask. A UUID does not.

### `device_id` forms

| Form | When |
|---|---|
| `GPU-<uuid>` | A whole card. The scan reads it from the `uuid` column of `nvidia-smi --query-gpu`. |
| `MIG-<uuid>` | A MIG slice. No code writes this form: see [Not built](#not-built). A driver below R470 wants `MIG-<GPU-UUID>/<GI>/<CI>` instead. |
| `0`, `1` | A placeholder: no driver has been asked yet. `aws.parse_gpus` writes it at provision, where AWS has no UUID to give. |

A placeholder is a slot number that is used in place of an identity. Only `is_placeholder_device_id` makes this decision. Its rule: the value contains only digits. `parse_nvidia_smi` also writes the index when a scan line has no UUID.

## Discovery

Two sources create `GPU` records. Both go through `reconcile_gpus`.

| Source | When | What it reports per card |
|---|---|---|
| The instance type (`Machine.sync_instance_type`) | At provision, at launch, at **Sync** and after a change of instance type. It seeds cards only while the Machine has none. | The slot, the model name, the VRAM, and a placeholder `device_id`. No compute capability. |
| **Scan GPUs** on the Machine (`scan_machine_gpus`) | An operator starts it. | The slot, the model name, the VRAM, the UUID and the compute capability. |

A scan runs these steps:

1. `Machine.scan_gpus` refuses a Machine with no public IP. Then it puts `scan_machine_gpus` in the `long` queue.
2. The play `scan_gpus.yml` runs `nvidia-smi --query-gpu=index,name,memory.total,uuid,memory.used,memory.free,compute_cap --format=csv,noheader,nounits`.
3. `parse_nvidia_smi` reads one card per line. It rounds the memory from MiB to whole GB.
4. `reconcile_gpus` applies the cards. See [Scan reconciliation](#scan-reconciliation).
5. `parse_interconnect` writes `Machine.gpu_interconnect`. See [Interconnect](#interconnect).

Rules for a scan:

- If the play fails, or `nvidia-smi` reports no card, the job throws and changes no `GPU` record.
- The Machine form shows **Scan GPUs** only for a Machine that has a public IP and no Cloud Provider. `Machine.scan_gpus` itself does not refuse a Machine with a Cloud Provider.
- Thus the cards of a cloud box keep their placeholder `device_id` until someone calls `scan_gpus` on it. Grove then pins those cards by index.
- **GPU Memory** on the Machine runs the same play and shows the used and free memory of each card. It stores nothing.

## Scan reconciliation

`plan_reconcile(existing, scanned, slot_is_identity)` is a pure function and makes every decision. It makes two passes:

1. Match by exact `device_id`. A real UUID matches only itself. Thus two cards that swapped slots keep their own rows.
2. Match by slot (`gpu_index`). Grove upgrades a card that matches here in place: the same row gets a new `device_id`. Thus the claim and every Model Replica pin stay.

The design depends on which cards can match in pass 2:

- A placeholder can always match. It was never an identity. The first real scan sees the same card correctly for the first time.
- On a rented box, every card can match. This is `slot_is_identity`. It is true when the Machine has a `cloud_provider`.

`reconcile_gpus` applies the result:

1. A matched card gets the scanned `device_id`, `gpu_type` and `gpu_index`. Its row and its `held_by` stay.
2. A scanned card with no match becomes a new `GPU`.
3. An existing card with no match is deleted, with `force`.
4. `_refresh_from_types` copies `vram_gb` and `compute_capability` from each `GPU Type` to the cards of the Machine.
5. `_mirror_onto_machine` writes the `Machine GPU` rows again and saves the Machine.

### Rented hardware

A stop and start of an EC2 instance moves the instance to a different underlying host. AWS recommends this same action as the fix for a faulty GPU. The instance comes back with a different physical card at the same index. The UUID that was the identity before the stop now names a card that this account no longer has.

Without the slot rule, a scan after that stop prunes the old row and inserts a new row. The card is good, but the records are wrong:

- `Model Replica GPU.gpu` of the Model Replica points at a deleted record. Thus the Model Replica cannot be saved.
- If the Model Replica is deployed, `gpu_count` comes from the child rows, but the device list comes from the cards that still exist. Thus vLLM gets one device and an instruction to shard across two.

On bare metal the opposite is true, so the strict rule stays. A UUID that stops answering means that the card was removed. If Grove put a different card into that row, a Model Replica would point at a card that nobody selected.

`grove/tests/test_gpu_reconcile.py` tests both directions against the same input. That pair of tests makes the slot rule a property of the box, and not a looser rule for all boxes.

Slot identity does not keep every card. Grove still prunes a card at a slot that the scan no longer reports. If it did not, an instance resized to fewer GPUs would offer cards that it does not have.

## GPU Type catalogue

The sources name one card in different ways (`Tesla T4`, `T4`, `NVIDIA T4`), and each source reports its own VRAM figure. Without one record, one T4 shows 15 GB and another T4 shows 16 GB. `ensure_gpu_type()` maps them to one record. It removes the leading words `NVIDIA` and `Tesla`, collapses whitespace, and keeps the remaining text as written.

- The name is the display text. Grove does not make a slug from it, because a slug would put `rtx-pro-6000-blackwell-server-edition` in every grid. There is no `display_name` field and no `vendor` field.
- An alias has priority over the derived name. Grove matches the reported text against the aliases before it derives the name. An operator adds an alias by hand to send a spelling to a different record. This is the only way that `NVIDIA H100 80GB HBM3` resolves to `H100`.
- `ensure_gpu_type()` adds each new spelling to the aliases of the record that it resolves to.
- A source writes `vram_gb` only while the record has none, and never overwrites it. The sources disagree. If the last write won, the figure would depend on which box had the most recent scan. Correct the figure on the `GPU Type` record, and `GPUType.on_update` writes it to the cards of that type.
- A MIG slice resolves to its own type, not to the type of its parent card. If Grove called the slice an A100, it would offer a Model Replica 80 GB that does not exist.
- If no record matches, `ensure_gpu_type()` creates one and does not raise an error. A scan that finds a new card type must record it and continue. A failure would leave the box with no inventory.
- A card with no reported model name gets no `GPU Type`.

## Card order

`cards_on` orders cards by `machine, gpu_index`. `fitting_gpus` returns cards in the order that it gets them, and does not sort them. Thus "take the first N" means the first N slots. A sort of docnames would pin cards by hash.

## Interconnect

`Machine.gpu_interconnect` shows how the cards of a box connect to each other: `PCIe`, `NVLink`, or `Mixed`. It is a fact about the Machine, not about the `GPU Type`. An H100 ships as SXM (NVLink) and as PCIe. A PCIe A100 box can have bridges between pairs of cards only.

`scan_gpus.yml` runs `nvidia-smi topo -m` as a second task. A failure of that task does not fail the scan. `parse_interconnect` reads the GPU×GPU cells. It ignores NIC rows, affinity columns and the legend. `NV#` is an NVLink path. Any other value (`PIX`/`PXB`/`PHB`/`NODE`/`SYS`) is a PCIe hop.

| Pairs with an NVLink path | Result |
|---|---|
| Every pair | `NVLink` |
| No pair | `PCIe` |
| Some pairs | `Mixed`. A Model Replica that spans the box still crosses PCIe. |

A blank value has one of these meanings:

- No scan has asked. Grove seeded the box from its instance type and never scanned it.
- The box has one card, so there is no GPU-to-GPU path to describe.
- The `topo` task gave no output.

No check uses this field. It lets an operator who places a multi-card Model Replica see the link that tensor parallel would use. The Machine form shows the field only for an Inference machine with more than one card.

## Capability checks

Capacity and capability are different questions. A T4 has room for a 9 GB model and still cannot serve it. Almost every current model repo states `bfloat16`, and that needs compute capability 8.0. vLLM does not fall back to a different dtype. It raises an error and exits on the box, minutes after the play starts.

Three values take part:

- `GPU Type.compute_capability` is the figure of the card type. A scan reads it from `nvidia-smi --query-gpu=compute_cap`. A scan writes it only while the record has none, like `vram_gb`. Thus a correction stays after the next scan.
- `Model.torch_dtype` is the dtype that the repo asks for. **Fetch Architecture** reads it.
- `placement_errors` of the vLLM engine compares the two.

| Check | Needs | Skipped when |
|---|---|---|
| weights in bfloat16 | cc ≥ 8.0 | the compute capability is unknown (0), or no dtype is known |
| `kv_cache_dtype: fp8` | cc ≥ 8.9 | the compute capability is unknown (0) |

The checks run in these places:

| Place | Compute capability that the engine gets |
|---|---|
| The save of a Model Replica (`set_serve_command`) | The lowest figure among the cards that it pins. A card with 0 is ignored. |
| The save of a Model Deployment | None. Thus the two checks do not run. |
| The scheduler (`ModelDeployment._rejection`) | None. See [Compute capability in the scheduler](../../../placement/README.md#compute-capability-in-the-scheduler). |

Thus Grove refuses a Model Replica on a card that is too old when the replica is saved, before any play runs.

The error message names a fix that works. `dtype` is an `OVERRIDABLE` setting, so the fix is `float16` on the Model Deployment. If only one older box needs it, set `float16` on that one Model Replica. A check that can only refuse would only move the failure to an earlier time.

`0` means that no scan has reported the figure of the card type. An unknown value skips the check, in the same way as a blank CPU architecture. If Grove refused in that case, no placement could use a box that the provider seeded until a person connected to it with SSH.

Two rules apply to the fetched values:

- In a multimodal repo, the dtype is on the language model (`text_config.dtype`). Also, transformers 4.57 renamed `torch_dtype` to `dtype`. Thus `config_dtype` reads both spellings in both places.
- The copied columns of a card do not refresh when its `GPU Type` changes. Thus `GPUType.on_update` writes them to the cards, and each reconcile copies them again. A Model Replica copies the figures from its cards each time it is saved.

## Not built

MIG enumeration is not built.

- `scan_gpus.yml` queries `--query-gpu`, which reports the parent card. Thus a MIG box would show one 80 GB A100 where there are seven 10 GB slices. The fit check would pass and the engine would fail.
- The work needs `nvidia-smi -L`, written against captured output from real hardware. It also needs the driver version check in [`device_id` forms](#device_id-forms).
