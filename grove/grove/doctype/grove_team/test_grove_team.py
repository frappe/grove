# Copyright (c) 2026, developers@frappe.io and Contributors
# See license.txt
"""An id per test: IntegrationTestCase rolls back once when the class is done, not between tests, so
anything registered here is still there for the next one."""

import unittest.mock

import frappe
from frappe.tests import IntegrationTestCase

from grove.access import team_limits
from grove.infrastructure.doctype.geography.test_geography import make_test_geography
from grove.pathway import snapshot


def team(name, **fields):
	"""A `spend_limit` given here goes on a Tier of the team's own."""
	if "spend_limit" in fields:
		fields["tier"] = (
			frappe.get_doc(
				{"doctype": "Tier", "__newname": f"{name}-tier", "spend_limit": fields.pop("spend_limit")}
			)
			.insert()
			.name
		)
	return frappe.get_doc(
		{
			"doctype": "Grove Team",
			"__newname": name,
			**fields,
		}
	).insert()


class IntegrationTestGroveTeam(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.enterClassContext(unittest.mock.patch("grove.pathway.usage.peek_team", return_value={}))
		make_test_geography()
		frappe.db.set_single_value("Grove Settings", "default_tier", "")

	def test_a_team_holds_as_many_keys_as_it_likes(self):
		doc = team("team-probe-count", spend_limit=5)
		for _ in range(3):
			frappe.get_doc({"doctype": "Grove API Key", "team": doc.name}).insert()
		self.assertEqual(frappe.db.count("Grove API Key", {"team": doc.name, "status": "active"}), 3)

	def test_a_team_takes_its_tiers_spend_limit_and_blank_takes_the_default(self):
		tier = frappe.get_doc({"doctype": "Tier", "__newname": "team-probe-tier", "spend_limit": 5}).insert()
		doc = team("team-probe-tiered", tier=tier.name)
		self.assertEqual(team_limits(doc.name).spend_limit, 5)
		frappe.get_doc({"doctype": "Grove API Key", "team": doc.name, "cap": 5}).insert()
		untiered = team("team-probe-untiered")
		self.assertEqual(team_limits(untiered.name).spend_limit, 0)
		frappe.db.set_single_value("Grove Settings", "default_tier", tier.name)
		self.addCleanup(frappe.db.set_single_value, "Grove Settings", "default_tier", "")
		self.assertEqual(team_limits(untiered.name).spend_limit, 5)

	def test_a_spend_limit_override_stands_in_for_the_tiers(self):
		from grove.api import keys

		doc = team("team-probe-override", spend_limit=5)
		with self.assertRaisesRegex(frappe.ValidationError, "spend limit of 5"):
			keys.provision_key(doc.name, title="a", cap=8)
		doc.spend_limit_override = 10
		doc.save()
		self.assertEqual(team_limits(doc.name).spend_limit, 10)
		self.assertNotIn("spend_limit_override", team_limits(doc.name))
		keys.provision_key(doc.name, title="a", cap=8)
		doc.spend_limit_override = 0
		doc.save()
		self.assertEqual(team_limits(doc.name).spend_limit, 5)
		for refused in (-1, 3):
			doc.spend_limit_override = refused
			with self.assertRaises(frappe.ValidationError, msg=refused):
				doc.save()

	def test_a_tiers_limit_raised_past_the_override_lets_go_of_it(self):
		doc = team("team-probe-tier-raise", spend_limit=5, spend_limit_override=10)
		tier = frappe.get_doc("Tier", doc.tier)
		for limit, override in ((8, 10), (10, 10), (20, 0)):
			with unittest.mock.patch("frappe.enqueue_doc") as enqueue:
				tier.update({"spend_limit": limit}).save()
			enqueue.assert_called_once_with(
				"Tier", tier.name, "clear_passed_spend_limit_overrides", enqueue_after_commit=True
			)
			self.assertEqual(team_limits(doc.name).spend_limit, max(limit, 10), "in force before the job")
			tier.clear_passed_spend_limit_overrides()
			stored = frappe.db.get_value("Grove Team", doc.name, "spend_limit_override")
			self.assertEqual(stored, override, limit)
		with unittest.mock.patch("frappe.enqueue_doc") as enqueue:
			tier.save()
		enqueue.assert_not_called()

	def test_an_override_a_new_default_tier_passed_is_not_in_force(self):
		doc = team("team-probe-passed", spend_limit_override=10)
		tier = frappe.get_doc({"doctype": "Tier", "__newname": "team-probe-passed", "spend_limit": 20})
		frappe.db.set_single_value("Grove Settings", "default_tier", tier.insert().name)
		self.addCleanup(frappe.db.set_single_value, "Grove Settings", "default_tier", "")
		self.assertEqual(team_limits(doc.name).spend_limit, 20)
		doc.reload().cap_message = "a save that leaves the override alone goes through"
		doc.save()
		self.assertEqual(doc.spend_limit_override, 10)

	def test_allowed_ips_are_kept_as_the_ranges_the_gateway_reads(self):
		rows = [{"ip_range": " 203.0.113.7 ", "note": "office"}, {"ip_range": "198.51.100.0/24"}]
		doc = team("team-probe-ips", allowed_ips=rows)
		self.assertEqual([row.ip_range for row in doc.allowed_ips], ["203.0.113.7/32", "198.51.100.0/24"])
		[pushed] = snapshot.effective_teams([doc.name])
		self.assertEqual(pushed["allowed_ips"], "198.51.100.0/24,203.0.113.7/32")
		doc.set("allowed_ips", [])
		doc.save()
		self.assertEqual(snapshot.effective_teams([doc.name])[0]["allowed_ips"], "")

	def test_a_team_is_pushed_its_tiers_cap_on_realtime_sessions(self):
		tier = frappe.get_doc(
			{"doctype": "Tier", "__newname": "team-probe-sessions", "max_realtime_sessions": 3}
		).insert()
		doc, untiered = team("team-probe-capped", tier=tier.name), team("team-probe-uncapped")
		self.assertEqual(snapshot.effective_teams([doc.name])[0]["max_realtime_sessions"], 3)
		# No cap is no field: a gateway from before the cap refuses one it does not know.
		self.assertNotIn("max_realtime_sessions", snapshot.effective_teams([untiered.name])[0])
		frappe.db.set_single_value("Grove Settings", "default_tier", tier.name)
		self.addCleanup(frappe.db.set_single_value, "Grove Settings", "default_tier", "")
		self.assertEqual(snapshot.effective_teams([untiered.name])[0]["max_realtime_sessions"], 3)
		tier.max_realtime_sessions = -1
		self.assertRaises(frappe.ValidationError, tier.save)

	def test_allowed_ips_the_gateway_would_refuse_are_refused_here(self):
		doc = team("team-probe-bad-ips")
		too_many = [f"203.0.113.{n}" for n in range(51)]
		for refused in (
			["office"],
			["203.0.113.7/24"],
			["203.0.113.0/33"],
			["2001:db8::/32"],
			[""],
			too_many,
		):
			doc.reload().set("allowed_ips", [{"ip_range": ip_range} for ip_range in refused])
			with self.assertRaisesRegex(frappe.ValidationError, "Allowed IPs", msg=refused):
				doc.save()

	def test_a_tier_change_past_the_override_lets_go_of_it(self):
		doc = team("team-probe-outgrown", spend_limit=5, spend_limit_override=10)
		self.assertEqual(doc.spend_limit_override, 10, "kept at insert: no tier changed")
		for name, limit in (("lower", 8), ("higher", 20)):
			tier = {"doctype": "Tier", "__newname": f"team-probe-outgrown-{name}", "spend_limit": limit}
			doc.tier = frappe.get_doc(tier).insert().name
			doc.save()
			expected = (10, 10) if name == "lower" else (0, 20)
			self.assertEqual((doc.spend_limit_override, team_limits(doc.name).spend_limit), expected)

	def test_suspend_keys_pushes_the_team_limited_until_resumed(self):
		from grove.api import usage

		doc = team("team-probe-suspend")

		def limited():
			return {record["limited"] for record in snapshot.effective_teams([doc.name])}

		doc.set_suspended_at_grove(True)
		doc.reload()
		self.assertEqual((doc.suspended, doc.suspended_at_grove, limited()), (1, 1, {True}))
		self.assertTrue(usage.figures(doc.name)["spend"]["suspended"])
		doc.set_suspended_at_grove(False)
		doc.reload()
		self.assertEqual((doc.suspended, doc.suspended_at_grove, limited()), (0, 0, {False}))

	def test_central_cannot_lift_groves_hold_but_grove_lifts_any(self):
		from grove.api import teams

		doc = team("team-probe-hold")
		doc.set_suspended_at_grove(True)
		teams.update_team(doc.name, suspended=False)
		self.assertEqual(doc.reload().suspended, 1, "Central's sync does not lift Grove's hold")
		doc.set_suspended_at_grove(False)
		teams.update_team(doc.name, suspended=True)
		self.assertEqual(doc.reload().suspended, 1, "with no hold, Central's standing is taken")
		doc.set_suspended_at_grove(True)
		doc.reload().set_suspended_at_grove(False)
		self.assertEqual(
			doc.reload().suspended, 0, "Resume Keys clears both; Central re-asserts on its next sync"
		)

	def test_a_spend_limit_cannot_be_negative(self):
		with self.assertRaises(frappe.ValidationError):
			team("team-probe-negative", spend_limit=-1)

	def test_figures_report_the_key_cap_window(self):
		from grove.api import usage

		self.assertEqual(usage.figures(team("team-probe-window").name)["spend"]["key_cap_window"], "Monthly")
		doc = team("team-probe-window-total", key_cap_window="Total")
		self.assertEqual(usage.figures(doc.name)["spend"]["key_cap_window"], "Total")

	def test_a_total_team_has_no_spend_limit(self):
		from grove.api import keys, usage

		doc = team("team-probe-total-limit", spend_limit=1, key_cap_window="Total")
		first = keys.provision_key(doc.name, title="a", cap=5)["name"]
		second = keys.provision_key(doc.name, title="b", cap=5)["name"]
		keys.update_key(doc.name, first, cap=50)
		keys.update_caps(doc.name, {first: 60, second: 60})
		spend = usage.figures(doc.name)["spend"]
		self.assertEqual(
			(spend["spend_limit"], spend["capped"], spend["key_cap_window"]), (None, 120.0, "Total")
		)
		monthly = team("team-probe-monthly-limit", spend_limit=1)
		with self.assertRaisesRegex(frappe.ValidationError, "spend limit of 1"):
			keys.provision_key(monthly.name, title="a", cap=5)
