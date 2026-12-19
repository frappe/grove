# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt
"""Usage aggregation. Pure — the rows are passed in, so no site needed."""

import unittest
from datetime import date
from unittest.mock import patch

from grove.api import usage
from grove.api.usage import _totals_by_model as totals_by_model


def row(model, requests=0, tokens=0, cost=0.0):
	return {"model": model, "requests": requests, "tokens": tokens, "cost": cost}


def grouped(team, day, model, requests, tokens, cost):
	"""A row as the grouped read of `usage` gives it: every sum a float."""
	return {"team": team, "day": day, "model": model, "requests": requests, "tokens": tokens, "cost": cost}


class TestTotalsByModel(unittest.TestCase):
	def test_no_rows_is_no_summary(self):
		self.assertEqual(totals_by_model([]), [])

	def test_rows_for_one_model_are_summed_not_overwritten(self):
		summary = totals_by_model(
			[
				row("qwen3-35b", requests=1, tokens=10, cost=0.5),
				row("qwen3-35b", requests=2, tokens=20, cost=0.25),
			]
		)
		self.assertEqual(summary, [{"model": "qwen3-35b", "requests": 3, "tokens": 30, "cost": 0.75}])

	def test_costliest_comes_first_then_busiest(self):
		summary = totals_by_model(
			[
				row("free-quiet", requests=1),
				row("big", requests=1, cost=9.0),
				row("free-busy", requests=50),
				row("mid", requests=900, cost=1.0),
			]
		)
		self.assertEqual([t["model"] for t in summary], ["big", "mid", "free-busy", "free-quiet"])

	def test_missing_metrics_count_as_zero(self):
		summary = totals_by_model([{"model": "qwen3-35b", "requests": None}])
		self.assertEqual(summary, [{"model": "qwen3-35b", "requests": 0, "tokens": 0, "cost": 0}])


class TestSummed(unittest.TestCase):
	"""One grouped read serves the per-team, per-model and per-day sums."""

	ROWS = (
		grouped("a", "2026-09-01", "big", 1.0, 10.0, 0.1),
		grouped("b", "2026-09-01", "big", 2.0, 20.0, 0.2),
		grouped("a", "2026-09-02", "big", None, 5.0, None),
		grouped("a", "2026-09-02", None, 4.0, 0.0, 0.7),
	)

	def test_days_are_summed_across_teams_in_the_order_read(self):
		"""0.1 and 0.2 make 0.3: added as floats they would not."""
		self.assertEqual(
			usage.summed(self.ROWS, "day", "model"),
			[
				{"day": "2026-09-01", "model": "big", "requests": 3, "tokens": 30, "cost": 0.3},
				{"day": "2026-09-02", "model": "big", "requests": 0, "tokens": 5, "cost": 0.0},
				{"day": "2026-09-02", "model": None, "requests": 4, "tokens": 0, "cost": 0.7},
			],
		)

	def test_a_team_and_a_model_are_summed_exactly(self):
		"""0.1 and 0.7 make 0.8: added as floats they would not."""
		self.assertEqual(
			usage.summed(self.ROWS, "team"),
			[
				{"team": "a", "requests": 5, "tokens": 15, "cost": 0.8},
				{"team": "b", "requests": 2, "tokens": 20, "cost": 0.2},
			],
		)
		[big, _] = usage.summed(self.ROWS, "model")
		self.assertEqual(big, {"model": "big", "requests": 3, "tokens": 35, "cost": 0.3})
		self.assertEqual(usage.summed([], "day", "model"), [])


class TestUsageWindow(unittest.TestCase):
	"""Every way of asking resolves to two UTC days."""

	def window(self, **kwargs):
		with patch.object(usage, "utc_today", return_value=date(2026, 9, 28)):
			return usage.usage_window(
				kwargs.get("from_date"), kwargs.get("to_date"), kwargs.get("period"), kwargs.get("month")
			)

	def test_the_named_periods(self):
		self.assertEqual(self.window(), (date(2026, 9, 1), date(2026, 9, 28)))
		self.assertEqual(self.window(period="Last 7 Days"), (date(2026, 9, 22), date(2026, 9, 28)))
		self.assertEqual(self.window(period="Last 30 Days"), (date(2026, 8, 30), date(2026, 9, 28)))
		self.assertEqual(self.window(period="Last Month"), (date(2026, 8, 1), date(2026, 8, 31)))

	def test_a_month_and_an_explicit_range(self):
		self.assertEqual(self.window(month="2026-02"), (date(2026, 2, 1), date(2026, 2, 28)))
		self.assertEqual(
			self.window(from_date="2026-09-03", to_date="2026-09-05"), (date(2026, 9, 3), date(2026, 9, 5))
		)
		self.assertEqual(self.window(from_date="2026-09-03"), (date(2026, 9, 3), date(2026, 9, 3)))


if __name__ == "__main__":
	unittest.main()
