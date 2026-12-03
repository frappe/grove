# grove/infrastructure/doctype/gpu: card identity and names

## Purpose

`GPU` is the source of truth for the hardware that exists. This file is about identity: which string names a card, and what happens when the answer changes. It does not cover placement, leasing or the claim race. For those, see [`grove/placement/README.md`](../../../placement/README.md).

Main sections:

- [Doctypes](#doctypes)
- [Claim](#claim)
- [Identifiers](#identifiers)
- [Scan reconciliation](#scan-reconciliation)
- [GPU Type catalogue](#gpu-type-catalogue)
- [Card order](#card-order)
- [Interconnect](#interconnect)
- [Capability checks](#capability-checks)
- [Not built](#not-built)

## Doctypes

| Doctype | Owns |
|---|---|
| `GPU` | One physical card or MIG slice. It holds `device_id`, `gpu_index`, `gpu_type` and `held_by`. `held_by` is the claim. |
| `GPU Type` | One record per card type. It holds the one VRAM figure for the type, and every spelling that the fleet has reported. |
| `GPU Type Alias` | Child table. One reported spelling. |
| `Machine GPU` | Child table. The grid on the Machine form. The scan rewrites it. |

`Machine GPU` is a read-only mirror that the Machine form shows. `Model Replica GPU` holds the cards that a Model Replica was given. Both fetch their values from the card, so neither can disagree with it.

## Claim

The claim is the `held_by` field on the card. A Model Replica takes it by compare-and-swap. The claim is not a row of its own.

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

A card has two identifiers. They have different jobs, and you cannot use one in place of the other.

| | `device_id` | `gpu_index` |
|---|---|---|
| Is | `GPU-70d1…`, `MIG-41b3…`, or a bare index as a placeholder | the CUDA slot: 0, 1, 2 |
| For | identity and addressing: the container runtime, the lease, the claim, every pin | people: grids, the **Add Replica** dialog, error messages, ordering |
| Stable across | a reseat, a re-scan, a reorder | a stop/start on rented hardware |

### How Grove pins a card

Grove pins a card with `docker run --gpus '"device=<device_id,…>"'`. The template is `vllm-container-run.sh.j2`. The container toolkit accepts "a comma-separated list of GPU UUID(s) or index(es)". Inside the container, CUDA gives the devices new numbers, `0..N-1`.

Grove does not use `CUDA_VISIBLE_DEVICES`. Keep it this way, for two reasons:

- Older vLLM versions crash on a UUID in that variable. `device_id_to_physical_device_id` called `int(physical_device_id)` (vllm-project/vllm#32569). Through the runtime, vLLM sees only plain indexes, with any engine image that is pinned.
- `CUDA_DEVICE_ORDER` has the default `FASTEST_FIRST`, but `nvidia-smi` lists cards by PCI bus. Thus on a box with mixed cards, one index means two different cards, depending on which tool you ask. A UUID does not.

### `device_id` forms

| Form | When |
|---|---|
| `GPU-<uuid>` | A whole card, from `nvidia-smi --query-gpu=…,uuid`. |
| `MIG-<uuid>` | A slice, on driver R470+. Below that, the runtime wants `MIG-<GPU-UUID>/<GI>/<CI>`, so the short form addresses nothing there. |
| `0`, `1` | A placeholder: no driver has been asked yet. `aws.py` writes it at provision, where AWS has no UUID to give. |

A placeholder is a slot number that is used in place of an identity. Only `is_placeholder_device_id` makes this decision. Its rule: the value contains only digits.

## Scan reconciliation

`plan_reconcile(existing, scanned, slot_is_identity)` is a pure function and makes every decision. `reconcile_gpus` only applies the result. `plan_reconcile` makes two passes:

1. Match by exact `device_id`. A real UUID matches only itself. Thus two cards that swapped slots keep their own rows.
2. Match by slot. Grove upgrades a card that matches here in place: the same row gets a new `device_id`. Thus the claim and every Model Replica pin stay.

The design depends on which cards can match in pass 2:

- A placeholder can always match. It was never an identity. The first real scan sees the same card correctly for the first time.
- On a rented box, every card can match. This is `slot_is_identity`, which Grove sets from `Machine.cloud_provider`.

### Rented hardware

A stop and start of an EC2 instance moves the instance to a different underlying host. AWS recommends this same action as the fix for a faulty GPU. The instance comes back with a different physical card at the same index. The UUID that was the identity before the stop now names a card that this account no longer has.

Without the slot rule, that scan prunes the old row and inserts a new row. The card is good, but the records are wrong:

- `Model Replica GPU.gpu` of the Model Replica points at a deleted record. Thus the Model Replica cannot be saved.
- If the Model Replica is deployed, `gpu_count` comes from the child rows, but the device list comes from the cards that still exist. Thus vLLM gets one device and an instruction to shard across two.

On bare metal the opposite is true, so the strict rule stays. A UUID that stops answering means that the card was removed. If Grove put a different card into that row, a Model Replica would point at a card that nobody selected.

`test_gpu_reconcile.py` tests both directions against the same input. That pair of tests makes the slot rule a property of the box, and not a looser rule for all boxes.

Slot identity does not keep every card. Grove still prunes a card at a slot that the scan no longer reports. If it did not, an instance resized to fewer GPUs would offer cards that it does not have.

## GPU Type catalogue

Three sources name one card in three ways (`Tesla T4`, `T4`, `NVIDIA T4`), and each source writes its own VRAM figure. Without one record, one T4 shows 15 GB and another T4 shows 16 GB. `ensure_gpu_type()` maps them to one record. It removes the GPU vendor word, collapses whitespace, and keeps the remaining text as written.

- The name is the display text. Grove does not make a slug from it, because a slug would put `rtx-pro-6000-blackwell-server-edition` in every grid. There is no `display_name` field and no `vendor` field.
- An alias has priority over the derived name. Grove matches aliases before it derives the name. This is the only way that `NVIDIA H100 80GB HBM3` resolves to `H100`. The alias table records every spelling that Grove gets.
- Grove sets `vram_gb` once and never overwrites it. The sources disagree. If the last write won, the figure would depend on which box had the most recent scan. Correct the figure on the `GPU Type` record, and the fleet follows.
- A MIG slice resolves to its own type, not to the type of its parent card. If Grove called the slice an A100, it would offer a Model Replica 80 GB that does not exist.
- If no record matches, `ensure_gpu_type()` creates one and does not raise an error. A scan that finds a new card type must record it and continue. A failure would leave the box with no inventory.

## Card order

`cards_on` orders cards by `machine, gpu_index`. `fitting_gpus` returns cards in the order that it gets them, and does not sort them. Thus "take the first N" means the first N slots. A sort of docnames would pin cards by hash.

## Interconnect

`Machine.gpu_interconnect` shows how the cards of a box connect to each other: `PCIe`, `NVLink`, or `Mixed`. It is a fact about the Machine, not about the `GPU Type`. An H100 ships as SXM (NVLink) and as PCIe. A PCIe A100 box can have bridges between pairs of cards only.

`scan_gpus.yml` runs `nvidia-smi topo -m` as a second task. `parse_interconnect` reads the GPU×GPU cells. It ignores NIC rows, affinity columns and the legend. `NV#` is an NVLink path. Any other value (`PIX`/`PXB`/`PHB`/`NODE`/`SYS`) is a PCIe hop.

| Pairs with an NVLink path | Result |
|---|---|
| Every pair | `NVLink` |
| No pair | `PCIe` |
| Some pairs | `Mixed`. A Model Replica that spans the box still crosses PCIe. |

A blank value has one of two meanings:

- No scan has asked. Grove seeded the box from its instance type and never scanned it.
- The box has one card, so there is no GPU-to-GPU path to describe.

No check uses this field at this time. It lets an operator who places a multi-card Model Replica see the link that tensor parallel would use.

## Capability checks

Capacity and capability are different questions. A T4 has room for a 9 GB model and still cannot serve it. Almost every current model repo states `bfloat16`, and that needs compute capability 8.0. vLLM does not fall back to a different dtype. It raises an error and exits on the box, minutes after the play starts.

Three values take part:

- `GPU Type.compute_capability` is the figure of the card. Grove reads it from `nvidia-smi --query-gpu=compute_cap`. Grove sets it once, like `vram_gb`, and never overwrites it. Thus a correction stays after the next scan.
- `Model.torch_dtype` is the dtype that the repo asks for. **Fetch Architecture** reads it.
- `placement_errors` compares the two. The scheduler rejects the box before Grove pulls anything.

| Check | Needs | Skipped when |
|---|---|---|
| weights in bfloat16 | cc ≥ 8.0 | the card is unscanned (0) or the Model has no dtype |
| `kv_cache_dtype: fp8` | cc ≥ 8.9 | the card is unscanned (0) |

The error message names a fix that works. `dtype` is an `OVERRIDABLE` setting, so the fix is `float16` on the Model Deployment. If only one older box needs it, set `float16` on that one Model Replica. A check that can only refuse would only move the failure to an earlier time.

`0` means that no scan has asked the card. An unknown value skips the check, in the same way as a blank CPU architecture. If Grove refused in that case, no placement could use a box that the provider seeded until a person connected to it with SSH.

Two rules apply to the fetched values:

- In a multimodal repo, the dtype is on the language model (`text_config.dtype`). Also, transformers 4.57 renamed `torch_dtype` to `dtype`. Thus `config_dtype` reads both spellings in both places.
- The fetched columns of a card do not refresh when its `GPU Type` changes. Thus `GPU Type.on_update` writes them to the cards, and a scan reads them again. Without this, a corrected figure would never reach the cards, and the checks read the cards.

## Not built

MIG enumeration is not built.

- `scan_gpus.yml` queries `--query-gpu`, which reports the parent card. Thus a MIG box would show one 80 GB A100 where there are seven 10 GB slices. The fit check would pass and the engine would fail.
- The work needs `nvidia-smi -L`, written against captured output from real hardware. It also needs the driver version check in [`device_id` forms](#device_id-forms).
- This fleet has no MIG box.

Nothing else is outstanding here. The [capability check](#capability-checks) is built.
