# grove/tests: pure tests and site-backed tests

## Purpose

This directory holds the tests of Grove that are not about one doctype. Most of them are pure tests, which need no site. Nine files are site-backed tests, which run against a database. The tests of one doctype are beside the doctype, and most of those are site-backed. This file tells you how to run each kind, what the rollback of a site-backed test covers, and what a test must protect.

## Pure tests

Pure tests are the default. Nearly all tests in this directory are pure tests. They use no site, no network and no SSH. They replace the real dependencies as follows:

- A fake replaces boto3.
- The doc is a `SimpleNamespace` or a small fake class. The test calls the real methods of the doctype class on it.
- The test replaces `frappe.db` as a whole. `frappe.db` is a `Local` proxy, and it raises `object is not bound` without a site.

```python
class FakeProxy:
    hostname = GatewayServer.hostname          # the real properties, exercised on a fake doc
    fleet_zone = GatewayServer.fleet_zone
    short_name = GatewayServer.short_name

    def __init__(self, name="gw1-ap-south-1", public_ip="203.0.113.7", admin_url=None, geography="in"):
        self.name, self.public_ip, self.admin_url, self.geography = name, public_ip, admin_url, geography

zone = SimpleNamespace(get_value=lambda doctype, name, field: "example.dev")   # the zone of the Geography
with patch.object(frappe, "db", zone):
    doc = FakeProxy()
    GatewayServer.set_admin_url(doc)   # doc.admin_url is https://gw1-ap-south-1.example.dev/grove-admin
```

Run the pure tests without a site:

```bash
cd apps/grove
../../env/bin/python -m unittest discover -s grove -t . -p "test_*.py"
```

Without a site, the site-backed classes fail, because their `setUpClass` cannot connect.

## Site-backed tests

Use a site-backed test for behavior that exists only against a database: `autoname`, link updates and real inserts. These files in this directory are site-backed: `test_api_permissions.py`, `test_cap_race.py`, `test_catalog.py`, `test_credits.py`, `test_key_stats.py`, `test_model_ids.py`, `test_spend_limit.py`, `test_sync_retention.py` and `test_usage_pull.py`.

```bash
bench --site grove.localhost run-tests --app grove --module grove.tests.test_model_ids
```

### Base class

Subclass `IntegrationTestCase` (`from frappe.tests import IntegrationTestCase`). Do not subclass `unittest.TestCase`. `IntegrationTestCase` rolls its writes back. Plain `unittest.TestCase` does not, so its inserts stay in the site. If a test inserts a record, check its base class first.

### Rollback scope

The rollback occurs one time per class, not one time per test (`addClassCleanup`). Thus a doc that one test inserts is still there for the next test. Give each test its own names, or insert shared fixtures in `setUpClass`.

### Commits by the code under test

The rollback does not cover data that the code under test commits itself.

Two paths matter here:

- A usage pull and a projection run commit (`land_drains` in `pathway/usage.py`, `SyncRun.record` in `pathway/run.py`). A test that reaches the real run keeps what the run wrote.
- A cap check reads the spend counters of the stores (`grove.pathway.usage.peek_team`). On a site that has a real gateway, the check dials the box.

Every suite that raises a cap or mints a capped key patches `peek_team` in `setUpClass`: `cls.enterClassContext(unittest.mock.patch("grove.pathway.usage.peek_team", return_value={}))`.

### The suite that commits

`test_cap_race.py` is the only suite that commits. It races two raises of a cap on two connections of its own. Those connections can see only committed rows. Thus the suite commits its fixtures, and its own code deletes them (`delete_fixtures`).

## What a test protects

A test in this directory is not for coverage. Each test protects a rule that something outside this repo enforces. You cannot learn that rule from the code.

- Route53 rejects it. A wrong `SetIdentifier` silently replaces the row of a different box. A DELETE that does not repeat a record exactly leaves the record in place. A health check cannot be deleted while a record names it, so the order of the calls is the assertion. `FakeRoute53.calls` is a call log for that purpose.
- Frappe drops it. An `append()` key that is not a field disappears silently. Thus a row ships with no server named on it.
- A template renders it blank. `agent.env` is written whole from extra-vars. Thus `test_gateway_agent.py` asserts that the button passes every variable that a template needs. That test reads the play files themselves, so it also catches the next variable that someone adds.
- The number is deliberate. Examples are `HEALTH_CHECK_FAILURES` (the `FailureThreshold` of a health check), `projection.LOOKBACK`, `projection.FULL_ABOVE` and `usage.PULLS_PER_HOUR`. A test that names the constant prevents an edit by a person who does not know the reason.

### Test names and docstrings

The name of a test says the rule, for example `test_two_raises_at_once_pass_one_at_a_time`. Do not write a comment that says the rule again. Use a one-line docstring only for a hazard or an external fact. Examples are the tool behavior that an assertion protects, or the reason for the shape of a fixture.

## Role defaults as fixtures

A template test renders a role against the role's own `defaults/main.yml` (`role_defaults`). The test adds only the few variables that the play sets. Do not use a copied dict. A fixture that declares a default again can supply a variable that the play never sets.

Two test files render the roles:

- `test_engine_templates.py` renders the vllm role and engine_proxy. It lays the extra-vars that Grove builds from the doctypes over the defaults of the roles.
- `test_monitoring.py` renders every other role that has templates against its defaults alone (`test_each_role_defaults_every_variable_its_templates_use`). This includes engine_proxy.

engine_proxy names paths that two other roles own. grove_https owns the certificate and htpasswd paths. openresty owns the log directory. Both roles run before engine_proxy in every play that uses it. Thus their defaults are in scope on the box and in the test.

## Reusable fakes

- `test_gateway_dns.FakeRoute53` records every change batch, every health-check call, and the order. `test_ingress_dns` imports it and does not write its own.
- `test_gateway_routes.FakeQuery` answers `frappe.get_all` for the route-table builder from canned rows. `test_provider_routes` and `test_ingress_replicas` each have a `FakeQuery` of their own.
- `internal/repository/memory` in the `pathway` repo is the in-memory store. Its `Fail` map names the repositories that return an error, so "the store is unreachable" is a test case.
