# grove/tests: pure tests and site-backed tests

## Purpose

This directory holds the tests of Grove. Most of them are pure tests, which need no site. A small number are site-backed tests, which run against a database. This file tells you how to run each kind, what the rollback of a site-backed test covers, and what a test must protect.

## Pure tests

Pure tests are the default. Nearly all tests in this directory are pure tests. They use no site, no network and no SSH. They replace the real dependencies as follows:

- A fake replaces boto3.
- The doc is a `SimpleNamespace` that carries the real methods of the class.
- The test replaces `frappe.db` as a whole. `frappe.db` is a `Local` proxy, and it raises `object is not bound` without a site.

```python
class FakeProxy:
    hostname = GatewayServer.hostname          # the real property, exercised on a fake doc

doc = SimpleNamespace(name="gw1-ap-south-1", public_ip="203.0.113.7")
GatewayServer.set_admin_url(doc)
```

Run the pure tests without a site:

```bash
cd apps/grove
../../env/bin/python -m unittest discover -s grove -t . -p "test_*.py"
```

Outside a bench, expect about nine failures. They come from the site-backed classes below, because their `setUpClass` cannot connect.

## Site-backed tests

Use a site-backed test for behavior that exists only against a database: `autoname`, link updates and real inserts.

```bash
bench --site grove.localhost run-tests --app grove --module grove.tests.test_model_ids
```

### Base class

Subclass `IntegrationTestCase`. Do not subclass `unittest.TestCase`. `IntegrationTestCase` rolls its writes back. Plain `unittest.TestCase` does not.

A test file with the wrong base class committed four probe Models, two invented Model Providers and one malformed record into the dev site. A person had to delete them by hand. If a test inserts a record, check its base class first.

### Rollback scope

The rollback occurs one time per class, not one time per test (`addClassCleanup`). Thus a doc that one test inserts is still there for the next test. Give each test its own names, or insert shared fixtures in `setUpClass`.

### Commits by the code under test

The rollback does not cover data that the code under test commits itself.

`grove.localhost` is connected to the dev gateway, and a test key lands in its default geography. Thus a cap check that reaches the real `usage.peek_team` dials the box. The pull variant of that check committed in the middle of a test. It persisted 27 teams, 12 tiers, a probe user and `Grove Settings.default_tier = ""`. A person had to delete them by hand.

Every suite that mints a capped key patches `usage.peek_team` in `setUpClass`: `cls.enterClassContext(unittest.mock.patch("grove.pathway.usage.peek_team", return_value={}))`.

### The suite that commits

`test_cap_race.py` is the only suite that commits. It races two raises on two connections of its own. Those connections can see only committed rows. Thus the suite commits its team, tier and keys, and its own code deletes them.

## What a test protects

A test in this directory is not for coverage. Each test protects a rule that something outside this repo enforces. You cannot learn that rule from the code.

- Route53 rejects it. A wrong `SetIdentifier` silently replaces the row of a different box. A DELETE that does not repeat a record exactly leaves the record in place. A health check cannot be deleted while a record names it, so the order of the calls is the assertion. `FakeRoute53.calls` is a call log for that purpose.
- Frappe drops it. An `append()` key that is not a field disappears silently. Thus a row ships with no server named on it.
- A template renders it blank. `agent.env` is written whole from extra-vars. Thus `test_gateway_agent.py` asserts that the button passes every variable that a template needs. That test reads the play files themselves, so it also catches the next variable that someone adds.
- The number is deliberate. Examples are `HealthThreshold=1`, `EjectAfter=3` and `total − cached`. A test that names the constant prevents an edit by a person who does not know the reason.

### Test names and docstrings

The name of a test says the rule, for example `test_a_gateway_without_a_check_of_its_own_is_not_a_child`. Do not write a comment that says the rule again. Use a one-line docstring only for a hazard or an external fact. Examples are the tool behavior that an assertion protects, or the reason for the shape of a fixture.

## Role defaults as fixtures

A template test renders a role against the role's own `defaults/main.yml` (`role_defaults`). The test adds only the few variables that the play sets. Do not use a copied dict. A fixture that declares a default again can supply a variable that the play never sets. That is how `vllm_download_glob` reached production undefined.

Two test files render the roles:

- `test_engine_templates.py` renders the vllm role. Only extra-vars assembled from the doctypes drive that role, so the test renders it against those extra-vars.
- `test_monitoring.py` renders every other role against its defaults alone (`test_each_role_defaults_every_variable_its_templates_use`). This includes engine_proxy, because engine_proxy publishes the exporters.

engine_proxy names paths that two other roles own. grove_https owns the certificate and htpasswd paths. openresty owns the log directory. Both roles run before engine_proxy in every play that uses it. Thus their defaults are in scope on the box and in the test.

## Reusable fakes

- `test_gateway_dns.FakeRoute53` records every change batch, every health-check call, and the order. `test_ingress_dns` and `test_region_dns` import it and do not write their own.
- `test_gateway_routes.FakeQuery` answers `frappe.get_all` for the route-table builder from canned rows.
- `internal/repository/memory` in the `pathway` repo is the in-memory store. It has a `Fail[...]` switch per repository, so "the store is unreachable" is a test case.
