# Copyright (c) 2026, Frappe and contributors
# See license.txt

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from grove.grove.doctype.allowed_ip.allowed_ip import AllowedIP
from grove.grove.doctype.grove_settings.grove_settings import GroveSettings
from grove.infrastructure import tls


class TestLineageStaleness(unittest.TestCase):
	"""Whether certbot is holding a staging certificate for the zone. It exits 0 and keeps what it has
	when a valid certificate is not due for renewal, so without this check Issue reports success and
	leaves the boxes on a certificate no client trusts."""

	def setUp(self):
		self.config = tempfile.mkdtemp()
		os.makedirs(os.path.join(self.config, "renewal"))
		patcher = patch.object(tls, "certbot_dir", lambda kind: self.config)
		patcher.start()
		self.addCleanup(patcher.stop)
		self.addCleanup(shutil.rmtree, self.config, True)

	def write_renewal(self, server):
		path = os.path.join(self.config, "renewal", "grove.example.com.conf")
		with open(path, "w") as handle:
			handle.write(f"[renewalparams]\nserver = {server}\nauthenticator = dns-route53\n")

	def stale(self):
		return tls.is_lineage_stale("grove.example.com")

	def test_nothing_issued_yet_is_not_stale(self):
		self.assertFalse(self.stale())

	def test_a_staging_certificate_is_stale(self):
		self.write_renewal("https://acme-staging-v02.api.letsencrypt.org/directory")
		self.assertTrue(self.stale())

	def test_a_production_certificate_is_kept(self):
		self.write_renewal("https://acme-v02.api.letsencrypt.org/directory")
		self.assertFalse(self.stale())


class TestRenewalIsPerGeography(unittest.TestCase):
	def test_each_issued_zone_renews_and_one_failing_does_not_stop_the_rest(self):
		issued = [
			frappe._dict(name="in", fleet_zone="in.example.com"),
			frappe._dict(name="eu", fleet_zone="eu.example.com"),
		]
		renewed, pushed = [], []

		def run_certbot(settings, arguments, geography):
			if geography == "in":
				raise RuntimeError("rate limited")
			renewed.append((geography, arguments))

		with (
			patch.object(frappe, "get_single"),
			patch.object(frappe, "get_all", return_value=issued),
			patch.object(frappe, "db", SimpleNamespace(rollback=lambda: None)),
			patch.object(frappe, "log_error"),
			patch.object(tls, "run_certbot", side_effect=run_certbot),
			patch.object(tls, "store_certificate", return_value=True),
			patch.object(tls, "push_to_proxies", side_effect=pushed.append),
			patch.object(tls.failure, "report") as report,
		):
			tls.renew_fleet_certificate()
		self.assertEqual(renewed, [("eu", ["renew", "--cert-name", "eu.example.com"])])
		self.assertEqual(pushed, ["eu"])
		self.assertEqual(report.call_args.args[:2], ("Geography", "in"))

	def test_a_certificate_reaches_only_its_geographys_boxes(self):
		queried = []
		with patch.object(
			frappe, "get_all", side_effect=lambda doctype, filters, pluck: queried.append(filters) or []
		):
			tls.push_to_proxies("eu")
		self.assertEqual(len(queried), 3)
		self.assertEqual({filters["geography"] for filters in queried}, {"eu"})


class TestRealtimeMaxDurationValidation(unittest.TestCase):
	def test_valid_and_invalid_go_durations(self):
		from grove.grove.doctype.grove_settings.grove_settings import GO_DURATION_PATTERN

		for valid in ("0", "30m", "1h", "1h30m", "250ms"):
			self.assertRegex(valid, GO_DURATION_PATTERN)
		for invalid in ("1 hour", "-5m", "\u0661h", "9999999999999h"):
			self.assertNotRegex(invalid, GO_DURATION_PATTERN)


class TestAdminAllowedIPs(unittest.TestCase):
	def row(self, ip_range):
		return SimpleNamespace(
			ip_range=ip_range, idx=1, parenttype="Grove Settings", parentfield="admin_allowed_ips"
		)

	def test_an_address_is_kept_as_the_range_pathway_reads(self):
		for typed, kept in (
			(" 203.0.113.7 ", "203.0.113.7/32"),
			("2001:DB8:0:0::1", "2001:db8::1/128"),
			("2001:db8::/32", "2001:db8::/32"),
		):
			with self.subTest(typed):
				row = self.row(typed)
				AllowedIP.set_cidr_range(row)
				self.assertEqual(kept, row.ip_range)

	def test_what_pathway_cannot_read_is_refused(self):
		"""pathway refuses to start on one, so it must never reach agent.env. An IPv4-mapped range it
		reads, and then matches against nobody."""
		for ip_range in ("", "gateway.example.com", "203.0.113.7/24", "fe80::1%eth0", "::ffff:203.0.113.7"):
			with (
				self.subTest(ip_range),
				patch.object(frappe, "get_meta", return_value=SimpleNamespace(get_label=lambda field: field)),
				patch.object(frappe, "throw", side_effect=ValueError),
				self.assertRaises(ValueError),
			):
				AllowedIP.set_cidr_range(self.row(ip_range))

	def test_the_boxes_are_sent_one_comma_list(self):
		rows = [self.row("203.0.113.0/24"), self.row("198.51.100.7/32"), self.row("203.0.113.0/24")]
		variables = GroveSettings.admin_variables.fget(SimpleNamespace(admin_allowed_ips=rows))
		self.assertEqual({"admin_allowed_ips": "198.51.100.7/32,203.0.113.0/24"}, variables)
		self.assertEqual(
			"", GroveSettings.admin_variables.fget(SimpleNamespace(admin_allowed_ips=[]))["admin_allowed_ips"]
		)


class TestAdminAllowedIPsAreSaved(IntegrationTestCase):
	def test_a_save_keeps_each_row_as_a_range_or_refuses_it(self):
		settings = frappe.get_single("Grove Settings")
		settings.set("admin_allowed_ips", [{"ip_range": "203.0.113.7"}])
		settings.save()
		self.assertEqual("203.0.113.7/32", settings.admin_variables["admin_allowed_ips"])
		settings.set("admin_allowed_ips", [{"ip_range": "gateway.example.com"}])
		self.assertRaisesRegex(frappe.ValidationError, "Admin Allowed IPs row 1", settings.save)


class TestServiceDiscoveryToken(IntegrationTestCase):
	"""Site-backed: the check reads the Password field and whether it changed on this save."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.addClassCleanup(frappe.clear_document_cache, "Grove Settings", "Grove Settings")

	def save_with_token(self, token):
		settings = frappe.get_single("Grove Settings")
		settings.sd_token = token
		settings.save()

	def test_a_short_or_unsafe_token_is_refused(self):
		for token in ("short", "an&ampersand-long-enough", "a#hash-long-enough-too"):
			with self.subTest(token), self.assertRaises(frappe.ValidationError):
				self.save_with_token(token)

	def test_a_long_url_safe_token_is_taken(self):
		self.save_with_token("0f3a-b21c_9d.e~4a7b-0f3a")
		self.assertEqual(
			frappe.get_single("Grove Settings").get_password("sd_token"), "0f3a-b21c_9d.e~4a7b-0f3a"
		)

	def test_a_save_that_leaves_the_token_alone_is_not_checked(self):
		frappe.get_single("Grove Settings").save()


if __name__ == "__main__":
	unittest.main()
