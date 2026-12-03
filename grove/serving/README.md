# grove/serving: one class per engine kind

## Purpose

This package holds one class per engine kind, behind one contract. A placement (a Pod or a Model Replica) asks an engine what to run, what environment it needs, and what proves that it serves. It also asks what the routing side can hold the engine to. A placement never branches on `engine_kind` itself.

## Engine contract

Every member of `Engine` is either abstract or arithmetic that all engines really share. A member can be abstract only if every engine can answer it.

`CustomEngine` answers most members with an empty value: `""`, `{}`, `[]` or `False`. These empty values are the design. They put the answer in the place that asks the question, so a caller does not branch on the engine kind.

### `placement_errors`

`placement_errors` is abstract, and `CustomEngine` returns `[]`. The rules of vLLM assume an engine that shards and loads the way vLLM does. The rules are:

- The attention heads divide by the tensor-parallel size.
- The whole model fits in VRAM.

A "neutral" shared implementation would start to fail containers that serve correctly now.

### `warmup_request`

`warmup_request` is the one member that a custom image is asked to state. It does not answer this member with an empty value.

- The value is on the Engine Image (`warmup_path`, `warmup_body`). The request that proves that an engine serves is a fact about the image, not about the placement.
- Thus a Pod and a Model Replica of the same image warm up in the same way.
- `VllmEngine` derives its own request and ignores both fields.
- A custom image that names no path has no warmup. The health gate is then the whole proof.

### `args` and `repo`

Both are on the contract because the on-prem run script renders them into separate slots. It renders the positional argument without quotes and every flag with quotes. The quotes also stop the **Startup Command** of an operator from reaching the shell. Thus do not merge the two into one string.

## Context length

**Max Model Len** on a Pod or a Model Deployment is a `Data` field. `parse_context_length` in `base.py` converts the typed value to tokens.

| Typed | Tokens |
|---|---|
| `32k` | 32768 |
| `128k` | 131072 |
| `1m` | 1048576 |
| a bare number | the same number |

The multiplier is 1024 and never 1000. 1024 gives the number that the `config.json` of a repo declares. It is also the only number that vLLM accepts without `VLLM_ALLOW_LONG_MAX_MODEL_LEN`. A bare number is already tokens, so a stored bare number reads back unchanged.

A Model Replica has the same field as an override of the field on its Model Deployment:

- Blank on the Model Replica means inherit: the Model Replica uses the value of the Model Deployment.
- Blank on the Model Deployment asks for the engine default.

Thus the two fields work together and do not conflict.

Grove parses the value once, in `Engine.__init__`. Thus both placements get it from the one builder that they already share.

- Each `validate` writes the parsed number back to the field. Thus the stored value is the value that reaches `--max-model-len`. The suffix is only the way that the value was typed.
- Blank stays blank. That is how a placement asks for the engine default.
- A value that is not a context length raises `EngineError` while the document is saved. It does not reach `--max-model-len` and fail minutes later inside a play.

## Layout

| File | Owns |
|---|---|
| `base.py` | `Engine`, which is the contract, `EngineError`, and `engine_class` / `build_engine`. |
| `vllm.py` | `VllmEngine`: an image whose entrypoint takes `vllm serve` arguments. |
| `custom.py` | `CustomEngine`: an image that serves itself. |

## Configuration

`VLLM_LOGGING_LEVEL` is `INFO`.

- At INFO, vLLM logs the received request and the generated output. Only the prompt text needs DEBUG.
- DEBUG also enables the size and alignment asserts of inductor, and the per-op skip lines of the custom-op dispatcher. These cost real throughput on a card whose kernels fall back.
- To raise the level for one Model Deployment, add an **Environment Variables** row.

## Operation

### Add an engine

1. Add one file for the engine class.
2. Add one entry to the dict of `engine_class`.
3. Use the `Engine Image.engine_kind` Select option as the kind string, verbatim and in lowercase.

`Pod`, `Model Replica` and `pathway/routes.py` do not change.

## Constraints

### No frappe import

No code here imports frappe. The launch config of the Model arrives as a plain mapping (`Model.launch_config`). The tuning of the placement arrives as keyword arguments. Thus every test in this package is pure: no site, no mocking.

### Key order in `env()`

The order of the keys in `env()` has an effect on the fleet.

- `docker --env-file` is line-ordered, and the on-prem template iterates `.items()`.
- If you change the order of the keys, the env file renders again. This fires `notify: recreate vllm container` and replaces every container in the fleet.
- `VllmEngine.env` inserts the keys in the order that the box already has. A test checks this order.

A change to a value has the same effect on the Model Deployments that hold it. Each container is replaced by its next serve or reconfigure, not all at the same time. Thus treat a default in this code as a fleet-wide setting.
