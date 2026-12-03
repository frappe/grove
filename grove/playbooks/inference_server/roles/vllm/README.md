# roles/vllm: run vLLM in a Docker container

## Purpose

This role runs [vLLM](https://docs.vllm.ai), or a custom engine image, in a Docker container on an Ubuntu box with an NVIDIA GPU. Docker owns the container. Grove runs the role from `serve.yml`, and runs only its config tasks from `reconfigure.yml`. For how Grove runs a play, see [`grove/playbooks/README.md`](../../../README.md). The role does not install or change the NVIDIA driver.

## Requirements

- A working NVIDIA driver is installed, and `nvidia-smi` succeeds. If `nvidia-smi` fails, the role fails.
- Docker and the NVIDIA container toolkit are on the box. The `gpu_host` role installs both and points the `data-root` of Docker at the data volume. Setup on the Inference Server runs the `gpu_host` role.
- The `engine_proxy` role runs in the same play. The vllm role writes a file into its directory and notifies its handlers.
- The play runs with `become: true` (root).
- You have SSH access to the target.
- `ansible-playbook` is on your control machine.

## What the role does

`tasks/main.yml` runs these steps in this order:

1. It fails if `vllm_image` is blank or if `nvidia-smi` fails.
2. It creates `{{ vllm_home }}`, the `keys` directory and the `containers` directory.
3. It checks the free disk space. The play fails if the data path cannot hold the engine image and the weights that are still to download (`vllm_image_gb`, `vllm_weights_gb`).
4. It logs in to the registry, only if `vllm_registry_token` is passed.
5. It starts `docker pull {{ vllm_image }}` in the background.
6. It creates the `torchinductor` and `triton` compile-cache directories and the HF home.
7. It installs `python3-venv`, and then `huggingface_hub[hf_transfer]` and `awscli` in a venv at `{{ vllm_home }}/hf-venv`.
8. It writes the HF token to `{{ vllm_hf_home }}/token`, only if `vllm_hf_token` is passed.
9. It generates and stores an API key, only if `vllm_api_key` is blank.
10. It downloads the model weights with the `hf` command of the venv, only if `vllm_predownload_model` is true. The download runs while the image pull continues. It writes into the box-shared cache that every instance mounts.
11. It waits for the image pull to end.
12. It writes the engine proxy location `/e/{{ vllm_instance }}/` and reloads the engine proxy if the file changed.
13. It runs `tasks/config.yml`.

`tasks/config.yml` is the part that `reconfigure.yml` runs alone:

1. It renders the env file and the run script of the container. It also renders the compile-cache sync script, only if `vllm_cache_bucket` is set.
2. It runs the run script if the env file or the run script changed, or if the pull brought a different image. The run script replaces the container.
3. If no container runs after that, it runs the run script.
4. Health gate: it waits for `vllm_health_path` to return `200`. See [Validation](#validation).
5. It POSTs `vllm_warmup_request`. See [Warmup request](#warmup-request).

The steps are idempotent. `creates:` guards protect the key and the weights. A run that changes no file and pulls no new image does not touch a running container.

The role installs no systemd unit. `--restart unless-stopped` in the run script already covers a crash, a reboot and a dockerd restart. A unit would only be a second owner of the same restart state.

## Configuration

See [`defaults/main.yml`](defaults/main.yml) for the full list. These are the most used variables:

| Variable | Default | Meaning |
|---|---|---|
| `vllm_image` | `""` | Required. The engine image, for example `vllm/vllm-openai:v0.24.0`. |
| `vllm_instance` | `default` | The name of the instance. The container is `vllm-<instance>`. |
| `vllm_port` | `8080` | The port that the container publishes. |
| `vllm_model` | `""` | The argument after the image: an HF repo or the S3 URI of the weights. Leave it blank for a custom image. |
| `vllm_serve_args` | `[]` | The whole flag list: `vllm serve` flags, or the **Startup Command** of a custom image. See [Serve flags](#serve-flags). |
| `vllm_cuda_visible_devices` | none | Required. The GPU ids, comma-separated, for `docker run --gpus`. An empty string means all GPUs. |
| `vllm_served_name` | none | Required. The role only prints it in its last task. The name that clients pass is the `--served-model-name` flag. |
| `vllm_env` | `{}` | Engine environment variables. See [Engine environment variables](#engine-environment-variables). |
| `vllm_api_key` | `""` | If it is blank, the role generates and stores a key. |
| `vllm_hf_token` | `""` | The Hugging Face token. The role stores it and gives it to the weights download. |
| `vllm_predownload_model` | `true` | Download the weights during the play. |
| `vllm_wait_for_healthy` | `true` | Wait until `vllm_health_path` returns `200`. |
| `vllm_health_path` | `/health` | The health gate and the compile-cache push poll this path. Blank means no gate. |
| `vllm_engine_kind` | `vllm` | With `custom`, the engine proxy checks the bearer token against `vllm_api_key`. A blank key refuses every request. |
| `vllm_warmup` | `true` | Send the warmup request after the health gate. |
| `vllm_warmup_request` | `{}` | `{path, body}` of the request. Empty skips the step. See [Warmup request](#warmup-request). |

`vllm_cuda_visible_devices` and `vllm_served_name` have no default. Grove always passes them. A run that does not pass them fails.

### Serve flags

The individual serve flags are not role variables. Examples are `--max-model-len`, `--gpu-memory-utilization`, and the tool and reasoning parsers.

Grove builds the full list in `grove/serving/` from the Model, its Model Deployment and the Model Replica (its overrides, its cards and its port). Grove passes the list as `vllm_serve_args`. The Pod path builds its flags with the same Engine classes.

If you run the role by hand, pass the flags yourself:

```yaml
vllm_serve_args: ["--served-model-name", "qwen3-32b-fp8", "--host", "0.0.0.0", "--port", "8080"]
```

### Engine environment variables

`vllm_env` is a plain dict. The role renders one `KEY=value` line for each entry into the `--env-file` of the container. The role adds these lines itself:

- `TRITON_CACHE_DIR` and `TORCHINDUCTOR_CACHE_DIR`.
- `HF_HUB_OFFLINE=1`, if the weights were downloaded before the start and the model is not a GGUF reference.
- `VLLM_API_KEY`, as the last line.

```yaml
vllm_env:
  VLLM_LOGGING_LEVEL: "DEBUG"
```

In Grove, the **Environment Variables** rows of the Model Deployment and the Model Replica go into `vllm_env`. Grove puts them on top of the values that it derives, such as `VLLM_LOGGING_LEVEL`, the HF token (`HF_TOKEN`) and the long-max-len guard (`VLLM_ALLOW_LONG_MAX_MODEL_LEN`). The attention backend is a serve flag (`--attention-backend`), not an environment variable.

## Operation

### Run the role by hand

Prefer the Grove buttons. For the rules of a run from a shell, see [Run a play by hand](../../../README.md#run-a-play-by-hand).

1. Go to `grove/playbooks/inference_server`.
2. Pass the box as an inline inventory. The folder holds no inventory file.
3. Set `ANSIBLE_ROLES_PATH` to the shared roles, because `serve.yml` also uses `openresty`, `fleet_tls` and `grove_https`.
4. Put the variables in a file. `vllm_serve_args`, `vllm_env` and `vllm_warmup_request` are a list and two dicts, so they cannot be `key=value` arguments.

```yaml
# vars.yml
vllm_image: vllm/vllm-openai:v0.24.0
vllm_model: Qwen/Qwen3-32B
vllm_served_name: qwen3-32b
vllm_cuda_visible_devices: ""
vllm_serve_args: ["--served-model-name", "qwen3-32b", "--host", "0.0.0.0", "--port", "8080"]
```

```bash
cd grove/playbooks/inference_server
ANSIBLE_ROLES_PATH=../roles ansible-playbook -i '<box ip>,' -u <ssh user> serve.yml -e @vars.yml
```

These variables are optional in a run by hand: `scrape_password_hash` and the fleet TLS pair (`fleet_tls_cert`, `fleet_tls_key`). Without them, the play does not write the scrape password file or the fleet certificate.

If `vllm_api_key` is blank, the role stores the API key at `{{ vllm_home }}/keys/{{ vllm_instance }}.key`. Grove always passes its own key, so a run from Grove writes no key file.

To act on the engine of a Model Replica, pass the same `vllm_instance`, `vllm_port` and `vllm_api_key` that Grove passes. `vllm_instance` is the name of the Model Replica in lower case. Each character other than a letter, a digit, `.`, `_` or `-` becomes `-`. A different key replaces the container with a key that Grove does not hold.

### Manage the engine

| Task | How |
|---|---|
| See the container | `docker ps` |
| Read the engine log | `docker logs vllm-<instance>` |
| Change the config | Run the role again, or use **Update Engine Config** on the Model Replica (`reconfigure.yml`). |
| Stop or start the container | **Stop** or **Start** on the Model Replica (`container_state.yml`). |
| Remove the instance | **Tear Down** on the Model Replica (`teardown.yml`). |

The run script at `{{ vllm_home }}/containers/vllm-<instance>.sh` and the env file beside it are the config of the engine. Thus the next run overwrites a change that you make on the box by hand.

`reconfigure.yml` does not check the disk, pull the image, download weights or write the engine proxy location. It needs `vllm_api_key`. Grove refuses **Update Engine Config** on a Model Replica that has no stored key.

### Serve a different model

This procedure applies to any model.

- From Grove: the parsers are fields of the Model. `VllmEngine` reads them each time Grove builds the flag list, thus on each **Deploy** and each **Update Engine Config**.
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

1. Health gate: the role requests `vllm_health_path` until it returns `200`. It makes up to 91 requests, 10 s apart, thus it waits about 15 minutes. The role skips the gate if `vllm_wait_for_healthy` is false or `vllm_health_path` is blank.
2. Warmup request: the role POSTs `vllm_warmup_request` until it returns `200`. It makes up to 3 requests, 5 s apart, each with a timeout of 120 s.

If a step does not get a `200`, the play fails. To look at the engine yourself, use the commands in [Manage the engine](#manage-the-engine).

### Warmup request

A `200` from the health path does not prove that the engine can serve a request. The warmup request is one real inference request. Thus an engine that cannot run a forward pass on this card fails the play at this step, not on a customer request.

`vllm_warmup_request` is `{path, body}`. It comes from the Engine of the Model Replica:

- vLLM derives its own request: `/v1/completions` with one token, or `/v1/embeddings` for an embedding model. A transcription model has no warmup request.
- A custom image names the request on its Engine Image (`warmup_path`, `warmup_body`).

If `vllm_warmup_request` is empty or `vllm_warmup` is false, the role skips the step.
