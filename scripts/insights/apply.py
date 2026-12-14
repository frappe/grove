"""Upsert the Grove workbook into Insights through frappectl: queries and charts by title inside one workbook,
its dashboards by title. A member keeps its site name across runs, so its URL stays. Run it from a terminal that
holds a writable frappectl profile for the Insights site:

    python3 scripts/insights/apply.py --workbook 10 --check
"""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from generate_workbook import DATA_SOURCE, build

QUERY, CHART, DASHBOARD = "Insights Query v3", "Insights Chart v3", "Insights Dashboard v3"


class Site:
	"""frappectl against one profile; every answer parsed as JSON."""

	def __init__(self, profile: str, dry_run: bool) -> None:
		self.profile = profile
		self.dry_run = dry_run

	def call(self, *args: str, payload: dict | None = None):
		command = ["frappectl", "-s", self.profile, *args, "--json"]
		if self.dry_run and args[0] == "doc" and args[1] in ("create", "update", "delete"):
			print("would run:", " ".join(command[3:-1]), json.dumps(payload)[:160])
			return {}
		with tempfile.TemporaryDirectory() as folder:
			if payload:
				document = Path(folder, "document.json")
				document.write_text(json.dumps(payload))
				command += ["--input", str(document)]
			proc = subprocess.run(command, capture_output=True, text=True)
		if proc.returncode != 0:
			sys.exit(f"{' '.join(args[:4])} failed: {proc.stderr.strip()[:600]}")
		return json.loads(proc.stdout) if proc.stdout.strip() else {}

	@property
	def time_zone(self) -> str:
		"""The site's own time zone: the clock its Datetime filters run on."""
		return self.call("method", "call", "insights.api.get_site_info")["time_zone"]

	def members(self, doctype: str, workbook: str) -> dict[str, str]:
		"""Site name of every member of the workbook, by title."""
		rows = self.call(
			"doc", "list", doctype, "-f", f"workbook={workbook}", "--fields", "name,title", "--all"
		)
		return {row["title"]: row["name"] for row in rows}

	def upsert(self, doctype: str, workbook: str, payload: dict, existing: dict[str, str]) -> str:
		"""Update the member of this title, or create it; answer with its site name."""
		name = existing.get(payload["title"])
		if name:
			self.call("doc", "update", doctype, name, "--force", payload=payload)
			return name
		created = self.call("doc", "create", doctype, payload={**payload, "workbook": workbook})
		return created.get("name", f"<new {doctype}>")


def apply(site: Site, workbook: str, data_source: str, prune: bool = False) -> dict[str, list[str]]:
	"""Push every member; answer with each dashboard's site name and the charts placed on it."""
	export = build(data_source, site.time_zone).export()
	site.call("doc", "update", "Insights Workbook", workbook, "--force", payload={"title": export["title"]})

	queries = site.members(QUERY, workbook)
	query_names = {
		key: site.upsert(QUERY, workbook, query, queries) for key, query in export["queries"].items()
	}

	charts = site.members(CHART, workbook)
	chart_names = {}
	for key, chart in export["charts"].items():
		chart_names[key] = site.upsert(
			CHART, workbook, {**chart, "query": query_names[chart["query"]]}, charts
		)

	# A page links the others by site name, which a new one has only once it is created: a run that
	# creates one lays the pages out a second time.
	placed, linked = lay_out(site, workbook, export["dashboards"], chart_names, query_names)
	if not linked and not site.dry_run:
		placed, _ = lay_out(site, workbook, export["dashboards"], chart_names, query_names)

	report_extras(site, site.members(DASHBOARD, workbook), export["dashboards"], DASHBOARD, prune)
	report_extras(site, charts, export["charts"], CHART, prune)
	report_extras(site, queries, export["queries"], QUERY, prune)
	return placed


def lay_out(
	site: Site, workbook: str, pages: dict[str, dict], chart_names: dict, query_names: dict
) -> tuple[dict[str, list[str]], bool]:
	"""Upsert every dashboard; answer with the charts on each, and whether each could link every other."""
	existing = site.members(DASHBOARD, workbook)
	names = {key: existing.get(page["title"], "") for key, page in pages.items()}
	placed = {}
	for page in pages.values():
		items = [rewrite_item(item, chart_names, query_names, names) for item in page["items"]]
		name = site.upsert(DASHBOARD, workbook, {**page, "items": items}, existing)
		placed[name] = sorted({item["chart"] for item in items if item.get("chart")})
	return placed, all(names.values())


def rewrite_item(item: dict, chart_names: dict, query_names: dict, dashboard_names: dict) -> dict:
	"""Chart keys become site names; a filter's `q-key`.`column` links follow their queries; a
	`dashboard:<key>` link becomes that dashboard's address."""
	item = dict(item)
	for key, name in dashboard_names.items():
		if item.get("text"):
			item["text"] = item["text"].replace(f'"dashboard:{key}"', f'"/insights/dashboards/{name}"')
	if item.get("chart"):
		item["chart"] = chart_names[item["chart"]]
	if item.get("links"):
		item["links"] = {
			chart_names[chart]: link.replace(
				f"`{link.split('`')[1]}`", f"`{query_names[link.split('`')[1]]}`"
			)
			for chart, link in item["links"].items()
		}
	return item


def report_extras(
	site: Site, existing: dict[str, str], generated: dict[str, dict], doctype: str, prune: bool
) -> None:
	"""Name the members of the workbook this file no longer generates; delete them only with `prune`."""
	titles = {member["title"] for member in generated.values()}
	for title, name in existing.items():
		if title in titles:
			continue
		if prune:
			site.call("doc", "delete", doctype, name)
			print(f"{'would delete' if site.dry_run else 'deleted'}: {doctype} {name} '{title}'")
		else:
			print(f"not generated, left alone: {doctype} {name} '{title}'")


def check(site: Site, dashboard: str, charts: list[str]) -> list[str]:
	"""Load every chart once as the dashboard would; answer with the ones that fail."""
	failed = []
	for chart in charts:
		proc = subprocess.run(
			[
				"frappectl",
				"-s",
				site.profile,
				"method",
				"call",
				"insights.api.view.get_chart_data",
				"-F",
				f"chart={chart}",
				"-F",
				f"dashboard={dashboard}",
				"--json",
			],
			capture_output=True,
			text=True,
		)
		if proc.returncode != 0 or ('"errors": [' in proc.stdout and '"errors": []' not in proc.stdout):
			failed.append(f"{chart}: {(proc.stderr or proc.stdout).strip()[:300]}")
	return failed


if __name__ == "__main__":
	parser = argparse.ArgumentParser(
		description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
	)
	parser.add_argument("--workbook", required=True, help="name of the Insights Workbook to fill, such as 10")
	parser.add_argument("--profile", default="dashboard", help="frappectl profile of the Insights site")
	parser.add_argument("--data-source", default=DATA_SOURCE)
	parser.add_argument("--check", action="store_true", help="load every chart after the update")
	parser.add_argument(
		"--dry-run", action="store_true", help="read the site, print the writes, write nothing"
	)
	parser.add_argument(
		"--prune",
		action="store_true",
		help="delete the workbook's dashboards, charts and queries this file no longer generates",
	)
	args = parser.parse_args()

	site = Site(args.profile, args.dry_run)
	placed = apply(site, args.workbook, args.data_source, args.prune)
	for dashboard, charts in placed.items():
		print(f"dashboard {dashboard}: {len(charts)} charts")
	if args.check and not args.dry_run:
		failures = [
			failure for dashboard, charts in placed.items() for failure in check(site, dashboard, charts)
		]
		print(f"charts that fail to load: {len(failures)}", *failures, sep="\n")
		sys.exit(1 if failures else 0)
