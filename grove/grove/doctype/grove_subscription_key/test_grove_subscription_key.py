# Copyright (c) 2026, developers@frappe.io and Contributors
# See license.txt
"""A team id per test: IntegrationTestCase rolls back once when the class is done, not between
tests, so anything registered here is still there for the next one."""

import frappe
from frappe.tests import IntegrationTestCase

from grove.api import keys
from grove.grove.doctype.grove_subscription_key.grove_subscription_key import GroveSubscriptionKey
from grove.infrastructure.doctype.geography.geography import default_geography
from grove.infrastructure.doctype.geography.test_geography import make_test_geography
from grove.keys import KEY_PREFIX, hash_secret, revoke_expired
from grove.pathway.snapshot import effective_keys


def team(name, allowance=20, **fields):
	"""A team on a plan of `allowance`, written past the store rule, which has its own test."""
	if not frappe.db.exists("Grove Team", name):
		frappe.get_doc({"doctype": "Grove Team", "__newname": name, **fields}).insert(ignore_permissions=True)
		frappe.db.set_value("Grove Team", name, "allowance", allowance)
	return name


def key(team_name, **fields):
	return frappe.get_doc({"doctype": "Grove Subscription Key", "team": team(team_name), **fields}).insert()


def projected(key_hash):
	return [k for k in effective_keys() if k["key_hash"] == key_hash]


class IntegrationTestGroveSubscriptionKey(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		make_test_geography()

	def test_a_key_needs_a_plan_and_no_api_platform(self):
		with self.assertRaisesRegex(frappe.ValidationError, "holds no plan"):
			key(team("sub-probe-no-plan", allowance=0))
		doc = key("sub-probe-plan")
		secret = doc.get_password("api_secret")
		self.assertTrue(secret.startswith(KEY_PREFIX))
		self.assertEqual(doc.key_hash, hash_secret(secret))
		self.assertFalse(frappe.db.get_value("Grove Team", doc.team, "can_use_api_platform"))

	def test_a_key_sits_in_the_default_geography_whatever_is_asked(self):
		elsewhere = make_test_geography("sub-probe-elsewhere")
		self.assertNotEqual(elsewhere, default_geography())
		self.assertEqual(key("sub-probe-geography", geography=elsewhere).geography, default_geography())

	def test_a_title_is_used_once_per_team(self):
		key("sub-probe-titles", title="laptop")
		with self.assertRaises(frappe.UniqueValidationError):
			key("sub-probe-titles", title="laptop")
		key("sub-probe-titles-other", title="laptop")

	def test_a_plan_that_ends_leaves_its_keys_to_be_revoked_and_revoked_they_stay(self):
		doc = key("sub-probe-ended")
		frappe.db.set_value("Grove Team", doc.team, "allowance", 0)
		doc.revoke()
		self.assertEqual(projected(doc.key_hash), [])
		doc.status = "active"
		with self.assertRaisesRegex(frappe.ValidationError, "stays revoked"):
			doc.save()

	def test_the_expiry_picked_at_the_mint_retires_the_key_in_the_hourly_sweep(self):
		due, forever = key("sub-probe-expiry", expiry="1 Day"), key("sub-probe-expiry")
		due.reload()
		self.assertEqual(due.expires_at, frappe.utils.add_days(due.creation, 1))
		self.assertIsNone(forever.expires_at)
		frappe.db.set_value(
			"Grove Subscription Key",
			due.name,
			"expires_at",
			frappe.utils.add_days(None, -1),
			update_modified=False,
		)
		revoke_expired()
		statuses = [frappe.db.get_value("Grove Subscription Key", d.name, "status") for d in (due, forever)]
		self.assertEqual(statuses, ["revoked", "active"])


class IntegrationTestAdopt(IntegrationTestCase):
	"""A trial's API key joins a plan's pool under a new record."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		make_test_geography()

	def trial_key(self, name, **fields):
		trial = team(name, allowance=0, key_cap_window="Total", can_use_api_platform=1)
		return frappe.get_doc({"doctype": "Grove API Key", "team": trial, "cap": 2, **fields}).insert()

	def test_the_hash_moves_to_a_new_record_and_the_trials_is_revoked_beside_it(self):
		trial = self.trial_key("sub-adopt-trial", title="site.example.test")
		customer = team("sub-adopt-customer")
		adopted = GroveSubscriptionKey.adopt(trial, customer)
		self.assertEqual(
			(adopted.key_hash, adopted.masked, adopted.get_password("api_secret"), adopted.title),
			(trial.key_hash, trial.masked, trial.get_password("api_secret"), "site.example.test"),
		)
		self.assertEqual(frappe.db.get_value("Grove API Key", trial.name, "status"), "revoked")
		[record] = projected(trial.key_hash)
		self.assertEqual(
			(record["prefix"], record["team"], record["pooled"], record["budget"], record["budget_window"]),
			(adopted.name, customer, True, 0, "month"),
		)
		log = frappe.get_all(
			"Key Transfer",
			filters={"api_key": trial.name},
			fields=["subscription_key", "from_team", "to_team", "from_title"],
		)
		self.assertEqual(
			[tuple(row.values()) for row in log],
			[(adopted.name, "sub-adopt-trial", customer, "site.example.test")],
		)

	def test_a_retry_answers_the_record_that_holds_the_hash_and_moves_nothing(self):
		trial = self.trial_key("sub-adopt-retry-trial")
		customer = team("sub-adopt-retry")
		first = keys.transfer_key(trial.team, trial.name, customer, profile="Subscription", server="server-a")
		again = keys.transfer_key(trial.team, trial.name, customer, profile="Subscription")
		self.assertEqual((first.name, first.profile), (again.name, "Subscription"))
		# The record names the server that holds the secret.
		self.assertEqual((first.server, again.server), ("server-a", "server-a"))
		self.assertEqual(frappe.db.count("Grove Subscription Key", {"team": customer}), 1)
		self.assertEqual(frappe.db.count("Key Transfer", {"api_key": trial.name}), 1)

	def test_a_monthly_teams_key_a_revoked_one_and_a_team_with_no_plan_are_refused(self):
		customer = team("sub-adopt-refusals")
		monthly = frappe.get_doc(
			{"doctype": "Grove API Key", "team": team("sub-adopt-monthly", 0, can_use_api_platform=1)}
		).insert()
		with self.assertRaisesRegex(frappe.ValidationError, "caps keys by the month"):
			GroveSubscriptionKey.adopt(monthly, customer)
		trial = self.trial_key("sub-adopt-refused-trial")
		with self.assertRaisesRegex(frappe.ValidationError, "holds no plan"):
			GroveSubscriptionKey.adopt(trial, team("sub-adopt-no-plan", allowance=0))
		self.assertEqual(frappe.db.get_value("Grove API Key", trial.name, "status"), "active")
		trial.revoke()
		with self.assertRaisesRegex(frappe.ValidationError, "stays revoked"):
			GroveSubscriptionKey.adopt(trial, customer)
