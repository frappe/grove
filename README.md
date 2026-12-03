# Grove

## Purpose

Grove is an inference platform. Grove is the control plane: it provisions boxes and pushes state to them. The data plane is `pathway`, a Go binary that has its own repository. Grove is never on a request path.

## Layout

| Path | Content |
|---|---|
| [`grove/`](grove/README.md) | Start here. The two planes, the state that Grove pushes and its Redis keys, the scheduled jobs, and the constraints. |
| [`grove/grove/doctype/`](grove/grove/doctype/README.md) | The serving, tenancy and log records, grouped by the state that each one owns. |
| [`grove/infrastructure/`](grove/infrastructure/README.md) | The third Frappe module. Boxes and what they depend on: machines, servers, networks, geographies, and the code that builds and changes a box. |
| [`grove/billing/`](grove/billing/README.md) | The second Frappe module. Usage counters, prices, caps, usage records, and the audit of what a gateway charged. |
| [`grove/infrastructure/cloud_provider/`](grove/infrastructure/cloud_provider/README.md) | The provider clients. The DNS records and the Route53 rules that shape them. |
| [`grove/playbooks/`](grove/playbooks/README.md) | How Grove builds a box. How Grove starts and tracks a play. |
| [`grove/serving/`](grove/serving/README.md) | One class per engine kind: how Grove starts an engine and proves that it serves. |
| [`grove/placement/`](grove/placement/README.md) | The choice of a box and its GPUs for a replica. |
| [`grove/tests/`](grove/tests/README.md) | Pure tests and site-backed tests, and the rollback problem between them. |
| [`docs/provider_onboarding_checklist.md`](docs/provider_onboarding_checklist.md) | What to measure before you publish a vendor, or one more of its models. |
| [`scripts/`](scripts/) | Scripts that you run by hand with the Python of the bench. `dev_deploy_pathway.py <gateway> <source>` builds a pathway working tree and sends it to one Gateway Server. |
| [`CLAUDE.md`](CLAUDE.md) | The rules for a change to this repository. |

## Installation

Grove needs Python 3.14 or later and Frappe 16 or later (`pyproject.toml`). Install this app with the [bench](https://github.com/frappe/bench) CLI:

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app $URL_OF_THIS_REPO --branch main
bench install-app grove
```

## Contributing

This app uses `pre-commit` to format and lint the code. [Install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/grove
pre-commit install
```

Pre-commit runs these tools to check and format your code (`.pre-commit-config.yaml`):

- The basic hooks of `pre-commit-hooks`, such as `check-json`, `check-yaml` and `check-merge-conflict`.
- ruff, for lint and for format.
- prettier
- eslint

## CI

This app uses GitHub Actions for CI. `.github/workflows/` holds 2 workflows:

- CI (`ci.yml`): installs this app on a new site and runs `bench run-tests --app grove`. It runs on every push to the `develop` branch and on every pull request.
- Linters (`linter.yml`): runs pre-commit, [Frappe Semgrep Rules](https://github.com/frappe/semgrep-rules) and [pip-audit](https://pypi.org/project/pip-audit/) on every pull request.

## License

MIT. See [`license.txt`](license.txt).
