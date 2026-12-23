"""The generated workbook is internally consistent: every reference resolves, titles are unique, SQL is rendered."""

import json
import unittest

from generate_workbook import build


class TestTheGroveWorkbook(unittest.TestCase):
	def setUp(self):
		self.export = build().export()

	def test_every_chart_reads_a_query_of_the_workbook(self):
		for key, chart in self.export["charts"].items():
			self.assertIn(chart["query"], self.export["queries"], key)

	def test_every_dashboard_item_names_a_chart_and_links_follow_queries(self):
		for dashboard in self.export["dashboards"].values():
			for item in dashboard["items"]:
				if item["type"] == "chart":
					self.assertIn(item["chart"], self.export["charts"])
				for chart, link in item.get("links", {}).items():
					self.assertIn(chart, self.export["charts"])
					self.assertEqual(self.export["charts"][chart]["query"], link.split("`")[1])

	def test_readings_name_a_measure_of_their_number_chart(self):
		for dashboard in self.export["dashboards"].values():
			for item in dashboard["items"]:
				if item.get("reading"):
					config = self.export["charts"][item["chart"]]["config"]
					self.assertIn(
						item["reading"], [column["measure_name"] for column in config["number_columns"]]
					)

	def test_every_chart_is_on_a_dashboard_and_once_at_most_on_each(self):
		placed = set()
		for key, dashboard in self.export["dashboards"].items():
			charts = [i["chart"] for i in dashboard["items"] if i["type"] == "chart" and not i.get("reading")]
			self.assertEqual(len(charts), len(set(charts)), key)
			placed |= {item["chart"] for item in dashboard["items"] if item["type"] == "chart"}
		self.assertEqual(placed, set(self.export["charts"]))

	def test_each_component_has_a_dashboard_that_opens_with_its_period(self):
		titles = [dashboard["title"] for dashboard in self.export["dashboards"].values()]
		self.assertEqual(
			titles,
			[
				"Grove - Machine",
				"Grove - Gateway",
				"Grove - Rate Limits",
				"Grove Gateway Store - Redis",
				"Grove Gateway - Logs",
			],
		)
		for key, dashboard in self.export["dashboards"].items():
			first = dashboard["items"][0]
			self.assertEqual((first["type"], first["filter_name"]), ("filter", "Period"), key)
			self.assertTrue(first["links"], key)

	def test_the_first_dashboard_is_the_fleet_then_its_hosts(self):
		items = self.export["dashboards"]["grove"]["items"]
		order = [i.get("chart") or i.get("text") for i in sorted(items, key=lambda i: i["layout"]["y"])]
		fleet, machines, cpu = order.index("<h3>Fleet</h3>"), order.index("c-machines"), order.index("c-cpu")
		self.assertLess(fleet, machines)
		self.assertLess(machines, cpu)
		self.assertNotIn("c-requests-status", order)

	def test_each_dashboard_links_every_other_beside_its_filters(self):
		pages = self.export["dashboards"]
		for key, dashboard in pages.items():
			[links] = [i for i in dashboard["items"] if i["type"] == "text" and "dashboard:" in i["text"]]
			self.assertEqual(links["layout"]["y"], 0, key)
			for other, page in pages.items():
				link = f'<a href="dashboard:{other}">{page["title"].split(" - ")[-1]}</a>'
				self.assertEqual(link in links["text"], other != key, f"{key} to {other}")

	def test_a_row_is_two_charts_side_by_side_or_one_across(self):
		items = self.export["dashboards"]["gateway"]["items"]
		layouts = {item["chart"]: item["layout"] for item in items if item["type"] == "chart"}
		status, model = layouts["c-requests-status"], layouts["c-requests-model"]
		self.assertEqual((status["x"], status["w"], model["x"], model["w"]), (0, 10, 10, 10))
		self.assertEqual(status["y"], model["y"])
		self.assertEqual((layouts["c-requests-team"]["x"], layouts["c-requests-team"]["w"]), (0, 20))

	def test_no_item_overlaps_another(self):
		for key, dashboard in self.export["dashboards"].items():
			cells = set()
			for item in dashboard["items"]:
				box = item["layout"]
				taken = {
					(x, y)
					for x in range(box["x"], box["x"] + box["w"])
					for y in range(box["y"], box["y"] + box["h"])
				}
				self.assertLessEqual(box["x"] + box["w"], 20, key)
				self.assertFalse(cells & taken, f"{key}: {item}")
				cells |= taken

	def test_titles_are_unique_per_doctype(self):
		for doctype in ("queries", "charts", "dashboards"):
			titles = [member["title"] for member in self.export[doctype].values()]
			self.assertEqual(len(titles), len(set(titles)), doctype)

	def test_sql_is_rendered_and_scoped_to_grove(self):
		for key, query in self.export["queries"].items():
			sql = query["operations"][0]["raw_sql"]
			self.assertNotIn("{", sql, key)
			self.assertTrue("grove" in sql, key)

	def test_rate_limited_keys_count_only_the_key_limit_429(self):
		sql = self.export["queries"]["q-rate-limited-keys"]["operations"][0]["raw_sql"]
		self.assertIn("'429'", sql)
		self.assertIn("'rate limit exceeded'", sql)

	def test_rate_limited_keys_split_by_the_limit_that_refused(self):
		sql = self.export["queries"]["q-rate-limited-keys"]["operations"][0]["raw_sql"]
		self.assertIn("' requests per '", sql)
		self.assertIn("' tokens per '", sql)
		self.assertIn("substring(attributes['reason'], 22)", sql)

	def test_rate_limited_keys_name_the_model_of_a_team_limit_alone(self):
		sql = self.export["queries"]["q-rate-limited-keys"]["operations"][0]["raw_sql"]
		self.assertIn("attributes['model'] AS model", sql)
		self.assertIn("'' AS model", sql)
		self.assertIn("AND endsWith(attributes['reason'], '(team)')", sql)
		self.assertIn("AND NOT endsWith(attributes['reason'], '(team)')", sql)

	def test_rate_limited_keys_count_what_a_fallback_took(self):
		sql = self.export["queries"]["q-rate-limited-keys"]["operations"][0]["raw_sql"]
		self.assertIn("message = 'attempt' AND attributes['moved'] = 'model'", sql)
		self.assertIn("limited > 0 OR moved > 0", sql)

	def test_errors_join_their_request_by_rid(self):
		sql = self.export["queries"]["q-error-requests"]["operations"][0]["raw_sql"]
		for source in ("error.log", "access.log", "payload.log"):
			self.assertIn(f"source = '{source}'", sql)
		self.assertEqual(sql.count("ON "), 2)
		self.assertIn("a.rid = e.rid", sql)
		self.assertIn("p.rid = e.rid", sql)

	def test_an_error_shows_all_the_upstream_answered(self):
		for key in ("c-error-lines", "c-error-requests"):
			config = self.export["charts"][key]["config"]
			columns = [row["column_name"] for row in config["rows"]]
			self.assertIn("body", config["text_wrap"], key)
			self.assertLessEqual(set(config["text_wrap"]), set(columns), key)
			sql = self.export["queries"][key.replace("c-", "q-")]["operations"][0]["raw_sql"]
			self.assertIn("attributes['body'] AS body", sql, key)
		self.assertIn("output", self.export["charts"]["c-error-requests"]["config"]["text_wrap"])
		for key in ("c-access-lines", "c-payload-lines"):
			self.assertNotIn("text_wrap", self.export["charts"][key]["config"], key)

	def test_no_table_answers_a_whole_prompt_or_output(self):
		for key in ("q-payload-lines", "q-error-requests"):
			sql = self.export["queries"][key]["operations"][0]["raw_sql"]
			for long_key in ("prompt", "output"):
				self.assertIn(f"leftUTF8(attributes['{long_key}'], 2000)", sql, key)
				self.assertEqual(sql.count(f"attributes['{long_key}']"), 1, key)
		sql = self.export["queries"]["q-payload-lines"]["operations"][0]["raw_sql"]
		self.assertIn("attribute NOT IN ('prompt', 'output'), attributes)) AS all_attributes", sql)
		self.assertNotIn("toJSONString(attributes)", sql)

	def test_redis_command_latency_is_time_over_calls(self):
		sql = self.export["queries"]["q-redis-latency"]["operations"][0]["raw_sql"]
		self.assertIn("sumIf(increase, metric = 'redis_commands_duration_seconds_total')", sql)
		self.assertIn("nullIf(sumIf(increase, metric = 'redis_commands_total'), 0)", sql)
		self.assertIn("labels['cmd'] AS command", sql)

	def test_a_minute_with_no_sample_is_a_gap(self):
		keys = (
			"q-root",
			"q-network",
			"q-redis-memory",
			"q-redis-commands",
			"q-requests-first-byte",
			"q-requests-whole",
		)
		for key in keys:
			sql = self.export["queries"][key]["operations"][0]["raw_sql"]
			self.assertRegex(sql, r"toNullable\(.+\) AS value\n", key)

	def test_redis_keys_drop_empty_databases_after_grouping(self):
		sql = self.export["queries"]["q-redis-key-count"]["operations"][0]["raw_sql"]
		self.assertTrue(sql.endswith("GROUP BY ts, host, series HAVING value > 0\n)"), sql)
		self.assertNotIn("value >", sql.split("GROUP BY")[0])

	def test_a_replica_is_measured_from_its_master(self):
		behind = self.export["queries"]["q-redis-replica-behind"]["operations"][0]["raw_sql"]
		self.assertIn("greatest(master_offset - replica_offset, 0)", behind)
		self.assertIn("labels['slave_ip']", behind)
		# A count between two scrapes, so a span's sum is how many resyncs it held.
		resyncs = self.export["queries"]["q-redis-resyncs"]["operations"][0]["raw_sql"]
		self.assertIn("greatest(value - lagInFrame(value, 1, value) OVER w, 0)", resyncs)
		self.assertIn("c-redis-replica-ack", self.export["dashboards"]["redis"]["items"][0]["links"])

	def test_redis_log_reads_the_redis_folder_and_names_the_level(self):
		sql = self.export["queries"]["q-redis-log"]["operations"][0]["raw_sql"]
		self.assertIn("service IN ('redis', 'store-redis')", sql)
		self.assertIn("['#', '*', '-', '.'], ['warning', 'notice', 'verbose', 'debug']", sql)
		links = self.export["dashboards"]["redis"]["items"][0]["links"]
		self.assertEqual(links["c-redis-log"], "`q-redis-log`.`ts`")

	def test_request_charts_count_client_requests_a_minute(self):
		for key in ("status", "model", "team", "left", "first-byte", "whole"):
			sql = self.export["queries"][f"q-requests-{key}"]["operations"][0]["raw_sql"]
			self.assertIn("toStartOfMinute(ts) AS ts", sql, key)
			self.assertIn("message = 'access'", sql, key)
			self.assertIn("NOT startsWith(attributes['path'], '/grove-admin/')", sql, key)

	def sql(self, key):
		return self.export["queries"][key]["operations"][0]["raw_sql"]

	def test_a_read_of_access_lines_names_the_service_payload_lines_are_not_under(self):
		# datum sorts a box's lines by service; payload.log ships as `pathway-payload`.
		reads = 0
		for key, query in self.export["queries"].items():
			sql = query["operations"][0]["raw_sql"]
			reads += sql.count("source = 'access.log'")
			self.assertEqual(
				sql.count("source = 'access.log'"),
				sql.count("service IN ('pathway') AND source = 'access.log'"),
				key,
			)
		self.assertGreater(reads, 10)
		# A payload line shipped before the move is still under the old service.
		self.assertIn(
			"service IN ('pathway', 'pathway-payload') AND source = 'payload.log'",
			self.sql("q-payload-lines"),
		)

	def test_a_client_that_left_is_not_an_upstream_failure(self):
		self.assertIn("NOT IN ('', '-', 'cancelled')", self.sql("q-requests-failures"))
		self.assertIn("attributes['failure_class'] = 'cancelled'", self.sql("q-requests-left"))

	def test_durations_keep_streamed_answers_apart_and_read_per_model(self):
		streamed = "if(attributes['stream'] != '', attributes['stream'] = 'true', toUInt32OrZero(attributes['hop_chunks']) > 1)"
		first_byte, whole = self.sql("q-requests-first-byte"), self.sql("q-requests-whole")
		self.assertIn(f"AND {streamed}", first_byte)
		self.assertIn(f"AND NOT {streamed}", whole)
		for sql in (first_byte, whole):
			self.assertIn("attributes['model'] AS name", sql)
			self.assertIn("concat(name, ' ', tupleElement(quantile, 1)) AS series", sql)

	def test_the_gateways_own_time_leaves_out_the_upload_and_the_hop(self):
		sql = self.sql("q-gateway-first-byte")
		for taken_out in (
			"latency_upload_ms",
			"gateway_body",
			"hop_connect",
			"hop_tls",
			"hop_send",
			"hop_wait",
		):
			self.assertIn(taken_out, sql)
		self.assertIn("attributes['attempts'] = '1'", sql)

	def test_the_tiles_count_requests_for_a_model_only(self):
		sql = self.sql("q-gateways-now")
		self.assertIn("attributes['method'] = 'POST' AND position(attributes['path'], '/v1/') > 0", sql)
		self.assertIn("endsWith(attributes['path'], '/v1/realtime')", sql)

	def test_an_errors_request_is_looked_for_in_the_minutes_around_it(self):
		sql = self.sql("q-error-requests")
		self.assertEqual(sql.count("toStartOfMinute(ts) IN ("), 2)
		self.assertEqual(sql.count("range(-1, 6)"), 2)

	def test_the_period_filter_keeps_a_time_and_its_charts_answer_on_the_sites_clock(self):
		timed = set()
		for key, dashboard in self.export["dashboards"].items():
			period = dashboard["items"][0]
			self.assertEqual(
				(period["filter_type"], period["default_operator"], period["default_value"]),
				("Datetime", "within", "last 24 hours"),
				key,
			)
			timed |= {self.export["charts"][chart]["query"] for chart in period["links"]}
		shift = "REPLACE (ts + toIntervalSecond(timeZoneOffset(toTimeZone(ts, 'Asia/Kolkata'))) AS ts)"
		for key, query in self.export["queries"].items():
			# Once: a query two charts read is not shifted twice.
			self.assertEqual(query["operations"][0]["raw_sql"].count(shift), int(key in timed), key)

	def test_the_export_is_json(self):
		json.dumps(self.export)


if __name__ == "__main__":
	unittest.main()
