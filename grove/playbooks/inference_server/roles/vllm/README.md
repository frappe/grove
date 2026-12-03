# roles/vllm: run vLLM in a Docker container

## Purpose

This role runs [vLLM](https://docs.vllm.ai) from an engine image on an Ubuntu box with an NVIDIA GPU, and Docker owns the container. The role is tuned for Blackwell GPUs (`sm_120`, RTX PRO 6000 / B-series) that serve FP8 models. Grove runs it from `serve.yml`. For how Grove runs a play, see [`grove/playbooks/README.md`](../../../README.md). The role does not install or change the NVIDIA driver.

## Requirements

- A working NVIDIA driver is installed, and `nvidia-smi` succeeds. If the GPU is not visible, the role fails immediately.
- Docker and the NVIDIA container toolkit are on the box. The `gpu_host` role installs both and points the `data-root` of Docker at the data volume. Setup on the Inference Server runs the `gpu_host` role.
- The play runs with `become: true` (root).
- You have SSH access to the target.
- `ansible-playbook` is on your control machine.

## What the role does

1. It pulls `{{ vllm_image }}`. It logs in to the registry first only if registry credentials are passed.
2. It creates the inductor, triton and torch cache directories. Optionally, it writes an HF token.
3. It generates and stores an API key, unless you supply `vllm_api_key`.
4. Optionally, it downloads the model weights before the engine starts. It uses the `hf` command of a venv on the box (`{{ vllm_home }}/hf-venv`) and writes into the box-shared cache that every instance mounts.
5. It renders the env file and the run script of the container. If either file changed, it replaces the container. Then it waits for `vllm_health_path` to return `200`.
6. It POSTs `vllm_warmup_request` one time. See [Warmup request](#warmup-request).

All steps are idempotent. `creates:` guards protect the key and the weights. The content of the run script decides whether the role replaces the container.

The role installs no systemd unit. `--restart unless-stopped` in the run script already covers a crash, a reboot and a dockerd restart. A unit would only be a second owner of the same restart state.

## Configuration

See [`defaults/main.yml`](defaults/main.yml) for the full list. These are the most used variables:

| Variable | Default | Meaning |
|---|---|---|
| `vllm_image` | `""` | Required. The engine image, for example `vllm/vllm-openai:v0.24.0`. |
| `vllm_model` | `""` | Any HF repo that vLLM supports. Leave it blank for a custom image, which runs its own entrypoint. |
| `vllm_served_name` | none | The name that clients pass as `model`. |
| `vllm_serve_args` | `[]` | The whole flag list: `vllm serve` flags, or the **Startup Command** of a custom image. See [Serve flags](#serve-flags). |
| `vllm_env` | `{}` | Engine environment variables. The role renders them as the `--env-file` of the container. See [Engine environment variables](#engine-environment-variables). |
| `vllm_api_key` | `""` | If it is blank, the role generates and stores a key. |
| `vllm_hf_token` | `""` | For gated models and faster downloads. |
| `vllm_predownload_model` | `true` | Fetch the weights during the play. |
| `vllm_wait_for_healthy` | `true` | Block until `vllm_health_path` returns `200`. |
| `vllm_health_path` | `/health` | The deploy gate and the compile-cache push poll this path. Blank means no gate. |
| `vllm_engine_kind` | `vllm` | With `custom`, the engine proxy checks the bearer token, because the image checks nothing. |
| `vllm_warmup` | `true` | POST one real request after the health gate. |
| `vllm_warmup_request` | `{}` | `{path, body}` of the request. Empty skips the step. See [Warmup request](#warmup-request). |

### Serve flags

The individual serve flags are not role variables. Examples are `--max-model-len`, `--gpu-memory-utilization`, and the tool and reasoning parsers.

Grove builds the full list in `grove/serving/` from three sources: the Model, its Model Deployment, and the overrides of the Model Replica. Grove passes the list as `vllm_serve_args`. The Pod path uses the same Engine, so the two paths cannot differ.

If you run the role by hand, pass the flags yourself:

```yaml
vllm_serve_args: ["--served-model-name", "qwen3-32b-fp8", "--host", "0.0.0.0", "--port", "8080"]
```

### Engine environment variables

`vllm_env` is a plain dict. The role renders one `KEY=value` per line. Put an engine workaround for one box here. For example, Blackwell needed `VLLM_USE_DEEP_GEMM=0`. The image builds DeepGEMM, and DeepGEMM has no recipe for the FP8 layout of that GPU.

```yaml
vllm_env:
  VLLM_USE_DEEP_GEMM: "0"
```

In Grove, these are the **Environment Variables** rows of the Model Deployment and the Model Replica. Grove puts them on top of the values that it derives, such as the HF token (`HF_TOKEN`) and the long-max-len guard (`VLLM_ALLOW_LONG_MAX_MODEL_LEN`). The attention backend is a serve flag (`--attention-backend`), not an environment variable.

## Operation

### Run the role by hand

Prefer the Grove buttons. For the rules of a run from a shell, see [Run a play by hand](../../../README.md#run-a-play-by-hand).

1. Go to `grove/playbooks/inference_server`.
2. Pass the box as an inline inventory. The folder holds no inventory file.
3. Set `ANSIBLE_ROLES_PATH` to the shared roles, because `serve.yml` also uses `openresty`, `fleet_tls` and `grove_https`.
4. Pass the same extra-vars that Grove passes: the `vllm_*` variables, `scrape_password_hash` and the fleet TLS pair.

```bash
cd grove/playbooks/inference_server
ANSIBLE_ROLES_PATH=../roles ansible-playbook -i '<box ip>,' -u <ssh user> serve.yml \
  -e vllm_image=vllm/vllm-openai:v0.24.0      # plus the other extra-vars
```

The role stores the API key at `{{ vllm_home }}/keys/{{ vllm_instance }}.key`.

When you run the role by hand, you must pass the serve flags yourself. See [Serve flags](#serve-flags).

### Manage the engine

| Task | How |
|---|---|
| See the container | `docker ps` |
| Read the engine log | `docker logs vllm-<instance>` |
| Change the config | Run the role again, or use **Update Engine Config** in Grove. |

The run script at `{{ vllm_home }}/containers/vllm-<instance>.sh` is the config of the engine. Thus the next run overwrites a change that you make on the box by hand.

### Serve a different model

This procedure applies to any model, for example a model that is not Qwen.

- From Grove: edit the Model. The parsers are Model fields, and `VllmEngine` reads them live.
- By hand: put the parsers in `vllm_serve_args`.

```yaml
vllm_model: meta-llama/Llama-3.3-70B-Instruct
vllm_serve_args:
  - "--served-model-name"
  - "llama-3.3-70b"
  - "--tool-call-parser"
  - "llama3_json"
vllm_hf_token: "hf_..."          # gated repo
```

## Validation

The play checks the engine in two steps before it ends:

1. Health gate: the role waits for `vllm_health_path` to return `200`.
2. Warmup request: the role POSTs `vllm_warmup_request` one time.

To look at the engine yourself, use the commands in [Manage the engine](#manage-the-engine).

### Warmup request

A `200` from the health path means only that the API server bound its port. The warmup request is the first request that makes the GPU run a forward pass. Thus a kernel that cannot run on this card fails the play at this step, not on a customer request.

`vllm_warmup_request` is `{path, body}`. It comes from the Engine of the Model Replica:

- vLLM derives its own request.
- A custom image names the request on its Engine Image.

If `vllm_warmup_request` is empty, the role skips the step.
