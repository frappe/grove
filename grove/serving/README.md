# grove/serving: one class per engine kind

## Purpose

This package holds one class per engine kind, behind one contract (`Engine`). A placement is a Pod, or a Model Replica through its Model Deployment. A placement builds an engine and asks it what to run, what environment it needs, and what proves that it serves. The Pod, Model Deployment and Model Replica code does not branch on `engine_kind`: `engine_class` in `base.py` is the one place that selects a class.

Main sections:

- [Engine contract](#engine-contract)
- [Serve flags of `VllmEngine`](#serve-flags-of-vllmengine)
- [Context length](#context-length)
- [Layout](#layout)
- [Configuration](#configuration)
- [Operation](#operation)
- [Validation](#validation)
- [Constraints](#constraints)

## Engine contract

`Engine` in `base.py` is an abstract class. Its constructor takes every tuning value of a placement as a keyword argument. An engine ignores the values that it does not use.

`build_engine(engine_kind, model_name, model, **tuning)` builds one engine:

- `model_name` is the `model_key` of the placement.
- `model` is the launch config of the Model, as a plain mapping.
- An unknown kind raises `EngineError`.
- An unknown keyword raises `TypeError`.

Two functions build engines: the `engine` property of a Pod, and `engine_for` of a Model Deployment. A Model Replica asks its Model Deployment. Both read the kind and the warmup fields of the Engine Image with `engine_tuning`. A blank Engine Image reads as kind `vllm`.

Every member of `Engine` is either abstract, or placement arithmetic and Model facts that all engines share. A member can be abstract only if every engine can answer it. These are the abstract members:

| Member | `VllmEngine` | `CustomEngine` |
|---|---|---|
| `repo` | The `weights_s3_uri` of the Model. If it is blank, the `hf_repo`. | `""` |
| `args` | The `vllm serve` flags. See [Serve flags of `VllmEngine`](#serve-flags-of-vllmengine). | The **Startup Command**, split into arguments. |
| `command` | `repo` and `args` as one shell-quoted string. `""` if `repo` is blank. | `args` as one shell-quoted string, or `""`. |
| `env(...)` | See [Configuration](#configuration). | `HF_HUB_DISABLE_TELEMETRY=1`, and `HF_HOME` if the placement passes a path. |
| `placement_errors` | See [`placement_errors`](#placement_errors). | `[]` |
| `health_path` | `/health` | `""` |
| `warmup_request` | See [`warmup_request`](#warmup_request). | From the Engine Image, or `{}`. |
| `has_api_key` | `True` | `False` |

`CustomEngine` answers most members with an empty value: `""`, `{}`, `[]` or `False`. These empty values are the design. They put the answer in the place that asks the question, so a caller does not branch on the engine kind.

These members are the same for all engines:

| Member | Value |
|---|---|
| `tensor_parallel_size` | The GPU count divided by `pipeline_parallel_size`, rounded down, and at least 1. |
| `weights_gb` | The `weights_gb` of the Model, or 0. |
| `is_streaming` | True if the Model has a `weights_s3_uri`. |
| `default_concurrency` | 1024, a class attribute. `pathway/routes.py` uses it as the capacity of a route if **Max Num Seqs** is blank. |
| Constructor defaults | Port 8080, `max_model_len` 8192, `gpu_memory_utilization` 0.9. `dtype`, `kv_cache_dtype` and `attention_backend` default to `auto`. |

The callers use the answers in these ways:

- A Pod, a Model Deployment and a Model Replica each call `placement_errors` when the document is saved. If the list is not empty, the save is refused. Each stores `command` in `serve_command`.
- A Model Deployment also calls `placement_errors` when it looks for a placement. It does this for each candidate box that has enough free cards, with the VRAM of those cards. The compute capability of the cards does not reach this call. See [Compute capability in the scheduler](../placement/README.md#compute-capability-in-the-scheduler).
- For a Model Replica, `_vllm_extravars` in `model_replica.py` passes `repo` as `vllm_model`, `args` as `vllm_serve_args`, and `warmup_request` as `vllm_warmup_request`. The `serve.yml` and `reconfigure.yml` plays get these extra-vars.
- For a Pod, the provisioner sends `serve_command` to the cloud provider as the arguments of the container. If `serve_command` is blank, it sends the **Startup Command**.
- The **Health Path** of a Model Deployment or a Pod has priority. `health_path` of the engine applies only if that field is blank.
- Only a Pod reads `has_api_key`: `Pod.validate` generates `api_key` if it is true. A Model Replica gets an `internal_api_key` for every engine kind when Grove deploys it.

### `placement_errors`

`placement_errors` is abstract. It returns a list of messages. An empty list means that the engine can start on this GPU split.

`VllmEngine` has these rules:

| Rule | The check is skipped if |
|---|---|
| The GPU count divides by `pipeline_parallel_size` with no remainder. | Never. |
| The `attention_heads` of the Model divide by the tensor-parallel size. | The Model has no `attention_heads`. |
| Weights that are served in `bfloat16` need a GPU compute capability of 8.0 or more. | The compute capability is unknown, or the dtype is not `bfloat16`. |
| A `kv_cache_dtype` that starts with `fp8` needs a compute capability of 8.9 or more. | The compute capability is unknown. |
| The `weights_gb` of the Model is not more than the usable VRAM. | The VRAM of one GPU is unknown, or `weights_gb` is 0. |

Details of these rules:

- The dtype of the weights is the `dtype` of the placement. If that is `auto`, it is the `torch_dtype` of the Model.
- The usable VRAM is the GPU count times the VRAM of one GPU times `gpu_memory_utilization`.
- A Model Replica passes the lowest compute capability and the lowest VRAM of its pinned cards. A Pod passes no compute capability and no `dtype`, so the two capability rules never apply to a Pod.

`CustomEngine` returns `[]`. The rules of vLLM assume an engine that shards and loads the way vLLM does. It is possible that a custom image does neither. Thus do not move these rules into `Engine`: a shared implementation would refuse custom images that serve correctly.

### `warmup_request`

`warmup_request` is the smallest real request that the engine can serve, as `{"path": ..., "body": {...}}`. `{}` means that there is no warmup step. A Pod and a Model Replica of the same image send the same request.

`VllmEngine` derives the request from the Model and ignores the fields of the Engine Image:

| Output modalities of the Model | Request |
|---|---|
| Include `transcription` | `{}`, no warmup |
| Include `embeddings` | `POST /v1/embeddings` with `{"model": <model_name>, "input": "ping"}` |
| Anything else | `POST /v1/completions` with `{"model": <model_name>, "prompt": "ping", "max_tokens": 1}` |

`CustomEngine` reads the request from the Engine Image (`warmup_path`, `warmup_body`). The request that proves that an engine serves is a fact about the image, not about the placement.

- If `warmup_path` is blank, the answer is `{}`, also when `warmup_body` is set.
- If `warmup_body` is blank, the body is `{}`.
- `health_path` of `CustomEngine` is `""`. Thus a custom image with no `warmup_path` has no warmup and no health gate, unless the placement sets **Health Path**.

### `args` and `repo`

Both are on the contract because the on-prem run script (`vllm-container-run.sh.j2`) renders them into separate slots:

- It renders `repo` after the image name, without quotes.
- It renders each element of `args` inside single quotes. Thus an argument with a space stays one argument.

Do not merge the two into one string. For `CustomEngine`, `args` is the **Startup Command** of an operator, split with `shlex.split`.

The template does not escape a single quote inside an argument, and no code refuses one. An argument that contains a single quote ends the quotes in the run script.

## Serve flags of `VllmEngine`

`VllmEngine.args` always starts with these flags, in this order:

1. `--served-model-name <model_name>`
2. `--host 0.0.0.0`
3. `--port <port>`
4. `--tensor-parallel-size <tensor_parallel_size>`
5. `--gpu-memory-utilization <gpu_memory_utilization>`
6. `--max-model-len <tokens>`
7. `--enable-prompt-tokens-details`
8. `--enable-log-requests`
9. `--enable-log-outputs`
10. `--fingerprint-mode none`

Then it adds these flags, in this order, each only if its condition is true:

| Flag | Condition |
|---|---|
| `--pipeline-parallel-size` | `pipeline_parallel_size` is more than 1. |
| `--dtype` | `dtype` is not `auto`. |
| `--kv-cache-dtype` | `kv_cache_dtype` is not `auto`. |
| `--max-num-batched-tokens` | The value is not 0. |
| `--max-num-seqs` | The value is not 0. |
| `--attention-backend` | `attention_backend` is not `auto`. |
| `--language-model-only` | The input modalities and the output modalities of the Model are both only `text`. |
| `--enable-prefix-caching` | The Model has `enable_prefix_caching`. |
| `--runner pooling` | The output modalities of the Model include `embeddings`. |
| `--enable-auto-tool-choice` | The Model has `enable_auto_tool_choice`, and it is not an embedding model. |
| `--tool-call-parser` | The Model has a `tool_call_parser`, and it is not an embedding model. |
| `--reasoning-parser` | The Model has `thinking` and a `reasoning_parser`, and it is not an embedding model. |
| `--load-format runai_streamer` | The Model has a `weights_s3_uri`. |
| `--model-loader-extra-config` | See below. |

`--model-loader-extra-config` follows `--load-format runai_streamer`. Its value is a JSON object with up to two keys:

- `concurrency`, if `weights_gb` is known. The value is `weights_gb` divided by 4, rounded up.
- `distributed: true`, if the tensor-parallel size is more than 1.

If the object is empty, the flag is absent.

The **Extra Serve Args** come last: those of the Model Deployment, then those of the Model Replica. vLLM uses the last occurrence of a repeated flag, so an extra argument can replace a derived flag.

The attention backend is a flag, not an environment variable.

## Context length

**Max Model Len** on a Pod, a Model Deployment or a Model Replica is a `Data` field. `parse_context_length` in `base.py` converts the typed value to tokens.

| Typed | Tokens |
|---|---|
| `32k` | 32768 |
| `128k` | 131072 |
| `1m` | 1048576 |
| a bare number | the same number |
| blank | 0, and the engine then uses 8192 (`DEFAULT_MAX_MODEL_LEN`) |

The suffixes are `k` and `m`. Uppercase letters and spaces around the value are accepted. The multiplier is 1024 and never 1000. 1024 gives the number that the `config.json` of a repo declares. A bare number is already tokens, so a stored bare number reads back unchanged.

A Model Replica has the same field as an override of the field on its Model Deployment:

- Blank on the Model Replica means inherit: the Model Replica uses the value of the Model Deployment.
- Blank on the Model Deployment, or on a Pod, means 8192 tokens. `VllmEngine` always passes `--max-model-len`.

Grove parses the value once, in `Engine.__init__`. Thus both placements get it from the one builder that they already share.

- Each `validate` writes the parsed number back to the field. Thus the stored value is the value that reaches `--max-model-len`. The suffix is only the way that the value was typed.
- Blank stays blank.
- A value that is not a context length, or that is zero or negative, raises `EngineError` while the document is saved. It does not reach `--max-model-len` and fail minutes later inside a play. No doctype code catches `EngineError`, so the save fails with that exception.

## Layout

| File | Owns |
|---|---|
| `base.py` | `Engine`, which is the contract. `EngineError`, `engine_class`, `build_engine`, `parse_context_length`, and the defaults `DEFAULT_PORT`, `DEFAULT_MAX_MODEL_LEN` and `DEFAULT_GPU_MEMORY_UTILIZATION`. |
| `vllm.py` | `VllmEngine`: an image whose entrypoint takes `vllm serve` arguments. |
| `custom.py` | `CustomEngine`: an image that serves itself. |

## Configuration

`VllmEngine.env()` returns these variables, in this order:

| Variable | Value | Present if |
|---|---|---|
| `VLLM_LOGGING_LEVEL` | `INFO` | Always. |
| `HF_HUB_DISABLE_TELEMETRY` | `1` | Always. |
| `VLLM_NO_USAGE_STATS` | `1` | Always. |
| `SAFETENSORS_LOAD_STRATEGY` | `prefetch` | Always. |
| The entries of `streaming_env` | As passed | The Model has a `weights_s3_uri`. |
| `HF_TOKEN` | `hf_token` | The caller passes `hf_token`. |
| `VLLM_ALLOW_LONG_MAX_MODEL_LEN` | `1` | The placement has **Allow Long Max Model Len**. |
| `HF_HOME`, `HF_XET_HIGH_PERFORMANCE` | `hf_home`, `1` | The caller passes `hf_home`. |
| `VLLM_CACHE_ROOT`, `TRITON_CACHE_DIR`, `TORCHINDUCTOR_CACHE_DIR` | `cache_root`, `<cache_root>/triton`, `<cache_root>/torchinductor` | The caller passes `cache_root`. |
| `VLLM_API_KEY` | `api_key` | The caller passes `api_key`. |

The two placements call `env()` differently:

- A Pod passes all five arguments. The paths are on the volume of the Pod.
- A Model Replica passes only `hf_token` and `streaming_env`. On a box, the env file template of the vLLM role writes `TRITON_CACHE_DIR`, `TORCHINDUCTOR_CACHE_DIR` and `VLLM_API_KEY`.

Then the rows of the operator go on top of the result, and a row has priority over a derived value. The rows are the **Environment Variables** of the Model Deployment, then those of the Model Replica. For a Pod, they are its **Env Vars**.

`VLLM_LOGGING_LEVEL` is `INFO`.

- At INFO, vLLM logs the received request and the generated output. Only the prompt text needs DEBUG. `VllmEngine` always passes `--enable-log-requests` and `--enable-log-outputs`.
- DEBUG also enables the size and alignment asserts of inductor, and the per-op skip lines of the custom-op dispatcher. These cost real throughput on a card whose kernels fall back.
- To raise the level for one Model Deployment, add an **Environment Variables** row.

## Operation

### Add an engine

1. Add one file with a subclass of `Engine` that implements the eight abstract members.
2. Add one entry to the dict of `engine_class` in `base.py`.
3. Add the same string as an option of the `engine_kind` Select of Engine Image. The dict key is that option, verbatim and in lowercase. The options are `vllm` and `custom`.

`Pod`, `Model Deployment`, `Model Replica` and `pathway/routes.py` do not change.

One file outside this package does branch on the kind: `engine-location.conf.j2` of the vLLM role. For kind `custom`, the engine proxy on the box checks the bearer key of each request. For any other kind, the proxy checks no key, because vLLM checks `VLLM_API_KEY` itself. Change that template if a new engine does not check the key.

## Validation

`grove/tests/test_engine.py` and `grove/tests/test_vllm_engine.py` test this package. They are plain `unittest` tests that need no site. Run them from the app folder, which is the folder that holds `grove/`:

```sh
python3 -m unittest grove.tests.test_engine grove.tests.test_vllm_engine
```

## Constraints

### No frappe import

No code here imports frappe. The launch config of the Model arrives as a plain mapping. The function `launch_config` in `grove/grove/doctype/model/model.py` reads it, so that this package stays free of frappe. The tuning of the placement arrives as keyword arguments. Thus the two test files of this package are pure: no site, no mocking.

### Key order in `env()`

The order of the keys in `env()` has an effect on the boxes.

- `docker --env-file` is line-ordered, and the env file template of the vLLM role iterates `.items()`.
- If you change the order of the keys, the env file of each Model Replica renders differently at its next `serve.yml` or `reconfigure.yml` run. This fires `notify: recreate vllm container` and replaces the container.
- No test asserts the order of the keys. The tests assert only which keys are present.

The order of the flags in `VllmEngine.args` has the same effect through the run script. `test_the_whole_command_is_what_the_fleet_is_already_running` in `tests/test_vllm_engine.py` asserts that order.

A change to a value has the same effect. Each container is replaced by its next serve or reconfigure, not all at the same time. Thus treat a default in this code as a fleet-wide setting.
