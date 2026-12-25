# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""What a Blocked IP takes, what saving one says, and what the play is handed. Pure: no site."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import frappe

from grove.infrastructure.doctype.blocked_ip.blocked_ip import SYNC_REMINDER, BlockedIP


class FakeBlockedIP(SimpleNamespace):
	validate = BlockedIP.validate
	on_update = BlockedIP.on_update
	on_trash = BlockedIP.on_trash
	remind_to_sync = BlockedIP.remind_to_sync


def refuse(message, *args, **kwargs):
	raise frappe.ValidationError(message)


def stored(ip_range):
	doc = FakeBlockedIP(ip_range=ip_range)
	with patch("frappe.throw", side_effect=refuse):
		doc.validate()
	return doc.ip_range


class TestWhatIsTaken(unittest.TestCase):
	def test_an_address_or_a_range_of_either_version_is_stored_in_one_form(self):
		cases = {
			" 203.0.113.7 ": "203.0.113.7/32",
			"198.51.100.0/24": "198.51.100.0/24",
			"2001:DB8::1": "2001:db8::1/128",
			"2001:db8:0:0::/32": "2001:db8::/32",
		}
		for typed, kept in cases.items():
			with self.subTest(typed):
				self.assertEqual(kept, stored(typed))

	def test_what_is_not_an_address_or_a_range_is_refused(self):
		# The third has host bits set: widening it to its /24 unasked would block 255 other peers.
		for typed in ("", "gw3.example.com", "198.51.100.7/24", "203.0.113.7/33"):
			with self.subTest(typed), self.assertRaises(frappe.ValidationError):
				stored(typed)

	def test_a_range_wide_enough_to_be_a_typo_is_refused(self):
		for typed in ("0.0.0.0/0", "64.0.0.0/2", "::/0", "2000::/3"):
			with self.subTest(typed), self.assertRaisesRegex(frappe.ValidationError, "wider than"):
				stored(typed)

	def test_a_range_the_fleet_itself_uses_is_refused(self):
		ours = ("10.0.61.225", "172.16.0.0/12", "192.168.1.0/24", "127.0.0.1", "169.254.169.254")
		for typed in (*ours, "fd12:3456::/32", "fe80::1", "::1"):
			with self.subTest(typed), self.assertRaisesRegex(frappe.ValidationError, "overlaps"):
				stored(typed)


class TestTheReminder(unittest.TestCase):
	def shown(self, action, log=(), in_import=False):
		doc = FakeBlockedIP(ip_range="203.0.113.7/32")
		with (
			patch("frappe.msgprint") as msgprint,
			patch("frappe.get_message_log", return_value=list(log)),
			patch("frappe.flags", frappe._dict(in_import=in_import)),
			patch("frappe.enqueue") as enqueue,
			patch("frappe.enqueue_doc") as enqueue_doc,
		):
			getattr(doc, action)()
		# Grove alone changes: a Geography's Sync Blocked IPs is the only thing that queues a push.
		enqueue.assert_not_called()
		enqueue_doc.assert_not_called()
		return [call.args[0] for call in msgprint.call_args_list]

	def test_a_save_and_a_delete_both_say_the_list_is_not_on_the_servers_yet(self):
		self.assertEqual([SYNC_REMINDER], self.shown("on_update"))
		self.assertEqual([SYNC_REMINDER], self.shown("on_trash"))
		self.assertIn("Sync Blocked IPs", SYNC_REMINDER)

	def test_many_rows_in_one_request_say_it_once(self):
		self.assertEqual([], self.shown("on_trash", log=[{"message": SYNC_REMINDER}]))

	def test_an_import_does_not_say_it_for_every_row(self):
		self.assertEqual([], self.shown("on_update", in_import=True))


class TestWhatThePlayIsHanded(unittest.TestCase):
	def test_one_sorted_list_an_ip_version(self):
		rows = ["2001:db8::/32", "203.0.113.7/32", "198.51.100.0/24"]
		with patch("frappe.get_all", return_value=rows) as get_all:
			variables = BlockedIP.get_firewall_variables()
		get_all.assert_called_once_with("Blocked IP", pluck="ip_range")
		self.assertEqual(
			{"blocked_ipv4": ["198.51.100.0/24", "203.0.113.7/32"], "blocked_ipv6": ["2001:db8::/32"]},
			variables,
		)

	def test_an_empty_list_is_still_both_lists(self):
		with patch("frappe.get_all", return_value=[]):
			self.assertEqual({"blocked_ipv4": [], "blocked_ipv6": []}, BlockedIP.get_firewall_variables())
