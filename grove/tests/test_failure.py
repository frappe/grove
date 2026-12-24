# Copyright (c) 2026, Frappe and contributors
# See license.txt
"""What happens when a background job fails. The bug these exist for: a Gateway Server provision set
status to Installing, committed, then raised on a missing password. The status stayed Installing
forever — the only record was the RQ job's traceback. Pure: `frappe.local` and the three reporting
calls are patched, so no site and no worker."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from grove import failure


class Recorder:
	"""Stands in for every side effect `report` has, so a test can assert on what was announced."""

	def __init__(self):
		self.toasts, self.notifications, self.statuses = [], [], []

	def patches(self):
		return (
			patch.object(failure, "_toast", lambda dt, n, t, d: self.toasts.append((dt, n, t, d))),
			patch.object(failure, "_notify", lambda dt, n, t, d: self.notifications.append((dt, n, t, d))),
			patch.object(failure, "_mark_broken", lambda dt, n: self.statuses.append((dt, n))),
		)

	def __enter__(self):
		self._active = [p for p in self.patches()]
		for p in self._active:
			p.start()
		self._local = patch.object(failure.frappe, "local", SimpleNamespace())
		self._local.start()
		return self

	def __exit__(self, *exc):
		self._local.stop()
		for p in self._active:
			p.stop()


class TestReportReachesEveryAudience(unittest.TestCase):
	"""Two channels because they miss each other: the toast reaches whoever is still on the page,
	and the notification reaches them after they close it."""

	def test_a_failure_is_announced_two_ways(self):
		with Recorder() as rec:
			failure.report("Gateway Server", "gw-1", "Provision failed", "no admin token")
		self.assertEqual(1, len(rec.toasts))
		self.assertEqual(1, len(rec.notifications))

	def test_every_channel_says_what_went_wrong(self):
		with Recorder() as rec:
			failure.report("Gateway Server", "gw-1", "Provision failed", "no admin token")
		for _, _, title, detail in rec.toasts + rec.notifications:
			self.assertEqual("Provision failed", title)
			self.assertEqual("no admin token", detail)

	def test_a_play_with_no_reference_doc_is_skipped(self):
		with Recorder() as rec:
			failure.report(None, None, "Play failed", "detail")
			failure.report("Gateway Server", None, "Play failed", "detail")
		self.assertEqual([], rec.toasts + rec.notifications)

	def test_reporting_never_marks_broken_unless_asked(self):
		with Recorder() as rec:
			failure.report("Gateway Server", "gw-1", "Deploy agent failed", "boom")
		self.assertEqual([], rec.statuses)

	def test_marking_broken_is_opt_in(self):
		with Recorder() as rec:
			failure.report("Gateway Server", "gw-1", "Provision failed", "boom", mark_broken=True)
		self.assertEqual([("Gateway Server", "gw-1")], rec.statuses)


class TestAFailureNobodyClickedForReachesTheOperators(unittest.TestCase):
	"""A scheduled run's session is Administrator, whom the framework never notifies."""

	def notified(self, operators, session="Administrator"):
		with (
			patch.object(failure, "get_users_with_role", return_value=operators) as asked,
			patch.object(failure, "enqueue_create_notification") as enqueue,
			patch.object(failure.frappe, "session", SimpleNamespace(user=session)),
		):
			failure.report_to_operators("Pathway Sync", "run-1", "5 Pathway Syncs failed in a row", "down")
		asked.assert_called_once_with("System Manager")
		return enqueue

	def test_every_system_manager_is_told(self):
		users, doc = self.notified(["a@x.test", "b@x.test"]).call_args.args
		self.assertEqual(["a@x.test", "b@x.test"], users)
		self.assertEqual(("Alert", "Pathway Sync", "run-1", "down"), tuple(doc[k] for k in KEYS))

	def test_no_operator_means_no_notification(self):
		self.notified([]).assert_not_called()


KEYS = ("type", "document_type", "document_name", "email_content")


class TestTheDecoratorReportsAndReraises(unittest.TestCase):
	def failing_doc(self):
		return SimpleNamespace(doctype="Gateway Server", name="gw-1")

	def test_the_exception_still_reaches_the_worker(self):
		@failure.reports_failure()
		def provision(self):
			raise ValueError("no admin token")

		with Recorder(), self.assertRaises(ValueError):
			provision(self.failing_doc())

	def test_it_reports_against_the_doc_it_was_called_on(self):
		@failure.reports_failure(mark_broken=True)
		def provision(self):
			raise ValueError("no admin token")

		with Recorder() as rec:
			with self.assertRaises(ValueError):
				provision(self.failing_doc())
		doctype, name, title, detail = rec.toasts[0]
		self.assertEqual(("Gateway Server", "gw-1"), (doctype, name))
		self.assertEqual("Provision failed", title)
		self.assertIn("no admin token", detail)
		self.assertEqual([("Gateway Server", "gw-1")], rec.statuses)

	def test_a_module_level_job_names_its_doctype(self):
		@failure.reports_failure(doctype="Model Replica")
		def deploy_model(model_replica):
			raise ValueError("engine did not come up")

		with Recorder() as rec:
			with self.assertRaises(ValueError):
				deploy_model("MD-00007")
		doctype, name, title, _ = rec.toasts[0]
		self.assertEqual(("Model Replica", "MD-00007"), (doctype, name))
		self.assertEqual("Deploy model failed", title)

	def test_a_leading_underscore_does_not_reach_the_operator(self):
		@failure.reports_failure()
		def _deploy_agent(self):
			raise ValueError("boom")

		with Recorder() as rec:
			with self.assertRaises(ValueError):
				_deploy_agent(self.failing_doc())
		self.assertEqual("Deploy agent failed", rec.toasts[0][2])

	def test_success_is_silent(self):
		@failure.reports_failure(mark_broken=True)
		def provision(self):
			return "done"

		with Recorder() as rec:
			self.assertEqual("done", provision(self.failing_doc()))
		self.assertEqual([], rec.toasts + rec.notifications)
		self.assertEqual([], rec.statuses)

	def test_one_failure_is_announced_once(self):
		"""A failed play reports through AnsiblePlay.on_update, and the caller may then raise on the
		same failure. Same worker, same job, so frappe.local remembers and the second half stays
		quiet — one event, one notification."""

		@failure.reports_failure()
		def provision(self):
			failure.report("Gateway Server", "gw-1", "gateway.yml failed", "see the play")
			raise ValueError("rc was 1")

		with Recorder() as rec:
			with self.assertRaises(ValueError):
				provision(self.failing_doc())
		self.assertEqual(1, len(rec.toasts))
		self.assertEqual("gateway.yml failed", rec.toasts[0][2])


class TestMarkingBrokenIsNarrow(unittest.TestCase):
	"""The status write is the part that can do damage, so it refuses more than it accepts."""

	def run_mark(self, current_status, options="Pending\nInstalling\nActive\nBroken\nTerminated"):
		meta = MagicMock()
		meta.get_field.return_value = SimpleNamespace(options=options) if options else None
		db = MagicMock()
		db.get_value.return_value = current_status
		with (
			patch.object(failure.frappe, "get_meta", return_value=meta),
			patch.object(failure.frappe, "db", db),
		):
			failure._mark_broken("Gateway Server", "gw-1")
		return db.set_value.called

	def test_a_box_mid_install_is_marked_broken(self):
		self.assertTrue(self.run_mark("Installing"))
		self.assertTrue(self.run_mark("Provisioning"))

	def test_a_terminated_box_is_left_alone(self):
		self.assertFalse(self.run_mark("Terminated"))

	def test_an_already_active_box_is_left_alone(self):
		self.assertFalse(self.run_mark("Active"))

	def test_a_doctype_with_nowhere_to_go_is_left_alone(self):
		self.assertFalse(self.run_mark("Provisioning", options="Pending\nProvisioning\nActive\nTerminated"))
		self.assertFalse(self.run_mark("Provisioning", options=None))
