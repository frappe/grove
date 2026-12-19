# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""The monthly spend limit holds against what the month's keys spent, not only their caps: each live
key's cap or its month's spend, whichever is more, plus what revoked keys spent, with what the
boxes count this moment where that is more (`pricing.committed` over `usage.peek_team`). So moving a spent cap
to another key, or revoking and minting afresh, frees nothing."""

import unittest
import unittest.mock
from decimal import Decimal

import frappe
from frappe.tests import IntegrationTestCase

from grove.api import keys, teams, usage
from grove.billing.pricing import committed, usd, usd_rounded_up
from grove.grove.doctype.grove_api_key import grove_api_key
from grove.infrastructure.doctype.geography.test_geography import make_test_geography
from grove.tests.test_api_permissions import billed_record, tier
from grove.utils import utc_today

LAST_MONTH = frappe.utils.add_months(utc_today(), -1)


class SpendLimitCase(IntegrationTestCase):
	"""A team per test on a tier of its own, Administrator at the API, the boxes faked: `self.peek`
	is what `usage.peek_team` answers, {key: USD the boxes count this month}."""

	counter = 0

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		make_test_geography()
		frappe.db.set_single_value("Grove Settings", "default_tier", "")
		cls.peek = cls.enterClassContext(
			unittest.mock.patch("grove.pathway.usage.peek_team", return_value={})
		)

	def setUp(self):
		self.peek.reset_mock()
		self.peek.return_value, self.peek.side_effect = {}, None

	def team(self, spend_limit=10):
		SpendLimitCase.counter += 1
		name = f"spend-{SpendLimitCase.counter}"
		teams.provision_team(name)
		teams.update_team(name, tier=tier(f"{name}-tier", spend_limit=spend_limit))
		return name

	def key(self, team, cap=0, title=None):
		"""A key of `team`, titled apart from its siblings: a team's live titles are distinct."""
		return keys.provision_key(team, title=title or f"key-{frappe.generate_hash(length=6)}", cap=cap)[
			"name"
		]

	def refused(self, fn, *words):
		with self.assertRaises(frappe.ValidationError) as caught:
			fn()
		for word in words:
			self.assertIn(word, str(caught.exception))


class TestWhatTheMonthSpentBindsTheLimit(SpendLimitCase):
	def test_a_lowered_cap_frees_only_what_the_key_did_not_spend(self):
		team = self.team(spend_limit=10)
		first, second = self.key(team, cap=10), self.key(team)
		billed_record(first, team, utc_today(), 6)
		self.assertEqual(keys.update_key(team, first, cap=0)["cap"], 0)
		self.assertEqual(usage.figures(team)["spend"]["committed"], 6.0)
		self.refused(lambda: keys.update_key(team, second, cap=5), "add up to 11 of a spend limit of 10")
		self.assertEqual(keys.update_key(team, second, cap=4)["cap"], 4)

	def test_a_revoked_key_frees_its_cap_and_never_its_spend(self):
		team = self.team(spend_limit=10)
		first, second = self.key(team, cap=10), self.key(team, cap=0)
		billed_record(first, team, utc_today(), 6)
		keys.revoke_key(team, first)
		self.assertEqual(usage.figures(team)["spend"]["capped"], 0.0)
		self.refused(lambda: self.key(team, cap=5), "add up to 11")
		self.assertEqual(keys.update_key(team, second, cap=4)["cap"], 4)
		self.refused(lambda: self.key(team, cap=1), "add up to 11")
		self.key(team, cap=0)
		self.assertEqual(usage.figures(team)["spend"]["committed"], 10.0)

	def test_a_key_counts_its_cap_or_its_spend_whichever_is_more(self):
		team = self.team(spend_limit=10)
		first, second = self.key(team, cap=3), self.key(team)
		billed_record(first, team, utc_today(), 5)  # over its own cap: in flight when the cap was hit
		self.assertEqual(committed(team), 5.0)
		self.refused(lambda: keys.update_key(team, second, cap=6), "add up to 11")
		self.assertEqual(keys.update_key(team, second, cap=5)["cap"], 5)

	def test_last_months_spend_is_last_months(self):
		team = self.team(spend_limit=10)
		first = self.key(team, cap=2)
		billed_record(first, team, LAST_MONTH, 9)
		billed_record(first, team, utc_today(), 1)
		self.assertEqual(committed(team), 2.0)
		self.assertEqual(keys.update_key(team, first, cap=10)["cap"], 10)

	def test_what_the_boxes_hold_counts_before_any_pull_lands_it(self):
		team = self.team(spend_limit=10)
		first, second = self.key(team, cap=10), self.key(team)
		keys.update_key(team, first, cap=0)
		self.peek.return_value = {first: Decimal("6")}
		self.refused(lambda: keys.update_key(team, second, cap=5), "add up to 11")
		self.assertEqual(keys.update_key(team, second, cap=4)["cap"], 4)
		keys.revoke_key(team, first)
		self.refused(lambda: self.key(team, cap=1), "add up to 11")

	def test_a_total_a_hair_over_the_limit_reads_over_it_to_the_cent(self):
		team = self.team(spend_limit=10)
		first, second = self.key(team, cap=6), self.key(team, cap=3)
		self.peek.return_value = {first: Decimal("6.003218734")}
		for raise_it in (
			lambda: keys.update_key(team, second, cap=4),
			lambda: keys.update_caps(team, {second: 4}),
		):
			self.refused(raise_it, "add up to 10.01 of a spend limit of 10.")

	def test_a_keys_month_is_the_records_or_the_boxes_whichever_is_more(self):
		"""The records lag the boxes by up to an hour and the boxes lose what a restore or a dead
		spool line left behind; everything recorded was counted on a box first, so a sum would
		double."""
		team = self.team(spend_limit=10)
		first = self.key(team, cap=1)
		billed_record(first, team, utc_today(), 4)
		self.assertEqual(committed(team, box_spent={first: Decimal("2")}), 4.0)
		self.assertEqual(committed(team, box_spent={first: Decimal("7")}), 7.0)


class TestWhereTheCheckRuns(SpendLimitCase):
	def test_a_mint_and_a_raise_ask_the_boxes_once_and_a_lower_never(self):
		team = self.team(spend_limit=10)
		first = self.key(team, cap=4)
		self.assertEqual(self.peek.call_count, 1)
		keys.update_key(team, first, cap=6)
		self.assertEqual(self.peek.call_count, 2)
		keys.update_key(team, first, cap=1)
		self.assertEqual(self.peek.call_count, 2)
		self.peek.assert_called_with(team)

	def test_a_batch_asks_once_refuses_whole_and_checks_no_save_again(self):
		team = self.team(spend_limit=10)
		first, second = self.key(team, cap=6), self.key(team, cap=4)
		self.peek.reset_mock()
		self.peek.return_value = {first: Decimal("3")}
		with unittest.mock.patch("grove.billing.pricing.committed") as summed:
			keys.update_caps(team, {first: 2, second: 2})
		summed.assert_not_called()
		self.peek.assert_not_called()
		with unittest.mock.patch.object(grove_api_key, "committed") as per_save:
			rows = keys.update_caps(team, {first: 3, second: 7})
		per_save.assert_not_called()
		self.assertEqual({row.name: row.cap for row in rows}, {first: 3, second: 7})
		self.assertEqual(self.peek.call_count, 1)
		self.refused(
			lambda: keys.update_caps(team, {first: 3, second: 8}), "add up to 11 of a spend limit of 10"
		)
		self.assertEqual({row.name: row.cap for row in usage.figures(team)["keys"]}, {first: 3, second: 7})

	def test_spend_reports_the_figure_a_raise_is_checked_against(self):
		team = self.team(spend_limit=10)
		first, second = self.key(team, cap=3), self.key(team, cap=2)
		billed_record(first, team, utc_today(), 5)
		billed_record(second, team, utc_today(), 1)
		keys.revoke_key(team, second)
		spend = usage.figures(team)["spend"]
		figures = (spend["capped"], spend["month_spent"], spend["committed"], spend["spend_limit"])
		self.assertEqual(figures, (3.0, 6.0, 6.0, 10.0))

	def test_figures_stop_listing_a_key_65_days_after_its_revoke(self):
		team = self.team(spend_limit=10)
		live, recent, old = (self.key(team, cap=1) for _ in range(3))
		for key, days in ((recent, 64), (old, 66)):
			keys.revoke_key(team, key)
			revoked_at = frappe.utils.add_days(frappe.utils.now_datetime(), -days)
			frappe.db.set_value("Grove API Key", key, "revoked_at", revoked_at)
		self.assertEqual({row.name for row in usage.figures(team)["keys"]}, {live, recent})


class TestATiersLimitIsNotLoweredUnderAnActiveKey(SpendLimitCase):
	def set_limit(self, tier_name, spend_limit):
		frappe.get_doc("Tier", tier_name).update({"spend_limit": spend_limit}).save()

	def test_an_active_key_holds_it_up_until_the_revoke(self):
		team = self.team(spend_limit=10)
		self.set_limit(f"{team}-tier", 8)
		key = self.key(team)
		self.refused(lambda: self.set_limit(f"{team}-tier", 5), team, "cannot be lowered")
		self.set_limit(f"{team}-tier", 8)
		self.set_limit(f"{team}-tier", 12)
		keys.revoke_key(team, key)
		self.set_limit(f"{team}-tier", 5)

	def test_a_total_teams_key_does_not_hold_it(self):
		doc = frappe.get_doc(
			{
				"doctype": "Grove Team",
				"__newname": "spend-total",
				"key_cap_window": "Total",
				"tier": tier("spend-total-tier", spend_limit=10),
			}
		).insert()
		self.key(doc.name)
		self.set_limit("spend-total-tier", 5)

	def test_a_team_naming_no_tier_holds_the_default_tiers(self):
		default = tier("spend-default-tier", spend_limit=10)
		frappe.db.set_single_value("Grove Settings", "default_tier", default)
		self.addCleanup(frappe.db.set_single_value, "Grove Settings", "default_tier", "")
		teams.provision_team("spend-untiered")
		self.key("spend-untiered")
		self.refused(lambda: self.set_limit(default, 5), "spend-untiered", "cannot be lowered")


class TestTheMessage(unittest.TestCase):
	def test_amounts_read_as_themselves_to_the_nano(self):
		amounts = (10, 10.5, Decimal("0.0000465"), 0, 0.000000001)
		self.assertEqual([usd(x) for x in amounts], ["10", "10.5", "0.0000465", "0", "0.000000001"])

	def test_an_amount_over_a_limit_reads_up_to_the_cent(self):
		amounts = (10.003218734, 10, 10.07, Decimal("0.0000465"))
		self.assertEqual([usd_rounded_up(x) for x in amounts], ["10.01", "10", "10.07", "0.01"])
