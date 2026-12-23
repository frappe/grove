"""An Insights workbook as plain dicts: native ClickHouse queries over datum, their charts and dashboards,
keyed so `apply.py` can upsert them by title. After Atlas's scripts/insights."""

PERCENT = {"decimals": 1, "suffix": "%"}
COUNT = {"decimals": 0}
SECONDS = {"decimals": 0, "suffix": " s"}
BYTES = {"decimals": 0, "suffix": " B"}
PER_SECOND = {"decimals": 1, "suffix": "/s"}
PER_MINUTE = {"decimals": 0, "suffix": "/min"}
MEGABITS_PER_SECOND = {"decimals": 2, "suffix": " Mb/s"}
MEBIBYTES_PER_SECOND = {"decimals": 2, "suffix": " MiB/s"}
MEBIBYTES = {"decimals": 1, "suffix": " MiB"}
MILLISECONDS = {"decimals": 0, "suffix": " ms"}
MICROSECONDS = {"decimals": 0, "suffix": " µs"}
RATIO = {"decimals": 2}


class Workbook:
	"""Queries, charts and dashboards keyed by a short stable key. Titles double as the upsert key on the site."""

	def __init__(self, title: str, data_source: str, time_zone: str) -> None:
		self.title = title
		self.data_source = data_source
		self.time_zone = time_zone
		self.queries: dict[str, dict] = {}
		self.charts: dict[str, dict] = {}
		self.dashboards: dict[str, dict] = {}

	def query(self, key: str, title: str, sql: str) -> str:
		"""Add a native query and return its key."""
		self.queries[key] = {
			"title": title,
			"sort_order": len(self.queries),
			"use_live_connection": 1,
			"is_native_query": 1,
			"is_script_query": 0,
			"is_builder_query": 0,
			"operations": [{"type": "sql", "raw_sql": sql, "data_source": self.data_source}],
		}
		return key

	def chart(self, key: str, title: str, query: str, chart_type: str, config: dict, info: str = "") -> str:
		"""Add a chart of `query` (a query key) and return its key."""
		config.setdefault("filters", {"logical_operator": "And", "filters": []})
		self.charts[key] = {
			"title": title,
			"sort_order": len(self.charts),
			"query": query,
			"chart_type": chart_type,
			"config": config,
			"info": info or None,
		}
		return key

	def add(self, key: str, title: str, sql: str, chart_type: str, config: dict, info: str = "") -> str:
		"""Add the query `q-<key>` and its chart `c-<key>`; return the chart key."""
		query = self.query(f"q-{key}", title, sql)
		return self.chart(f"c-{key}", title, query, chart_type, config, info)

	def filter_links(self, charts: list[str], column: str) -> dict:
		"""Route one dashboard filter to `column` of each chart's query."""
		return {chart: f"`{self.charts[chart]['query']}`.`{column}`" for chart in charts}

	def use_site_time(self, charts: list[str], column: str) -> None:
		"""Answer `column` of each chart's query on the Insights site's clock. Insights filters and
		shows a Datetime as the site's wall time and converts nothing, and datum stores UTC: left as
		it is, "last 1 hour" cuts a window the zone's offset ahead of every row."""
		shifted = f"{column} + toIntervalSecond(timeZoneOffset(toTimeZone({column}, '{self.time_zone}')))"
		for query in {self.charts[chart]["query"] for chart in charts}:
			operation = self.queries[query]["operations"][0]
			operation["raw_sql"] = (
				f"SELECT * REPLACE ({shifted} AS {column}) FROM (\n{operation['raw_sql']}\n)"
			)

	def export(self) -> dict:
		return {
			"title": self.title,
			"queries": self.queries,
			"charts": self.charts,
			"dashboards": self.dashboards,
		}


def measure(name: str, column: str, aggregation: str, data_type: str = "Decimal") -> dict:
	return {"measure_name": name, "column_name": column, "data_type": data_type, "aggregation": aggregation}


def dimension(column: str, data_type: str = "String", **extra) -> dict:
	return {"dimension_name": column, "column_name": column, "data_type": data_type, **extra}


def time_series(
	value: dict, number_format: dict, granularity: str = "minute", split_values: int = 12, **y_axis
) -> dict:
	"""A line chart of `value` over `ts`, one line per `series` value."""
	return {
		"x_axis": {"dimension": dimension("ts", "Datetime", granularity=granularity)},
		"y_axis": {
			"series": [{"measure": value}],
			"show_area": y_axis.get("stack", False),
			"smooth": False,
			"show_data_points": False,
			**y_axis,
		},
		"split_by": {"dimension": dimension("series"), "max_split_values": split_values},
		"number_formats": {value["measure_name"]: number_format},
		"limit": 10000,
	}


def percent_series(name: str) -> dict:
	"""A 0 to 100 line chart with the usual 80% warning line."""
	return time_series(
		measure(name, "value", "avg"),
		PERCENT,
		min=0,
		max=100,
		reference_lines=[
			{"axis": "y", "id": "warn", "label": "80%", "value": 80, "color": "#e03636", "dashed": True}
		],
	)


def table(
	rows: list[dict],
	values: list[dict],
	order: str | None = None,
	direction: str = "desc",
	limit: int = 100,
	status_colors: dict[str, str] | None = None,
	status_column: str = "state",
	wrap: list[str] | None = None,
) -> dict:
	"""A sorted table; `status_colors` paints `status_column` cells by text, and a column in `wrap`
	shows its whole text over as many lines as it takes, where any other is cut to one."""
	config: dict = {"rows": rows, "columns": [], "values": values, "limit": limit, "show_row_totals": False}
	if wrap:
		config["text_wrap"] = dict.fromkeys(wrap, True)
	if order:
		config["order_by"] = [{"column": {"type": "column", "column_name": order}, "direction": direction}]
	if status_colors:
		config["conditional_formatting"] = {
			"columns": [],
			"formats": [
				{
					"mode": "text_rules",
					"column": {"type": "column", "column_name": status_column},
					"color": color,
					"operator": "equals_text",
					"value": text,
				}
				for text, color in status_colors.items()
			],
		}
	return config


def numbers(readings: list[dict], formats: dict[str, dict]) -> dict:
	"""Number cards, one per reading; the dashboard places each by its measure name."""
	return {
		"number_columns": readings,
		"number_column_options": [{} for _ in readings],
		"number_formats": {
			reading["measure_name"]: formats.get(reading["measure_name"], COUNT) for reading in readings
		},
	}


class Layout:
	"""Place dashboard items left to right in Insights' 20-column grid, row by row."""

	def __init__(self, workbook: Workbook, key: str, title: str) -> None:
		self.items: list = []
		self.x = 0
		self.y = 0
		self.row_height = 0
		workbook.dashboards[key] = {"title": title, "vertical_compact_layout": 1, "items": self.items}

	def place(self, item: dict, width: int, height: int) -> None:
		if self.x + width > 20:
			self.new_row()
		item["layout"] = {"i": f"item-{len(self.items)}", "x": self.x, "y": self.y, "w": width, "h": height}
		self.items.append(item)
		self.x += width
		self.row_height = max(self.row_height, height)

	def new_row(self) -> None:
		if self.x:
			self.y += self.row_height
		self.x, self.row_height = 0, 0

	def heading(self, *texts: str) -> None:
		"""A row of headings sharing the width: one for a section, two for a pair of lanes."""
		self.new_row()
		for text in texts:
			self.place({"type": "text", "text": f"<h3>{text}</h3>"}, 20 // len(texts), 2)
		self.new_row()

	def links(self, pages: dict[str, str], here: str) -> None:
		"""The workbook's dashboards by a short name each, in what is left of the row, this one in bold.
		`apply.py` turns each `dashboard:<key>` into that dashboard's address on the site."""
		row = " · ".join(
			f"<b>{name}</b>" if key == here else f'<a href="dashboard:{key}">{name}</a>'
			for key, name in pages.items()
		)
		self.place({"type": "text", "text": f"<p>{row}</p>"}, 20 - self.x, 2)

	def chart(self, chart: str, width: int = 10, height: int = 12) -> None:
		self.place({"type": "chart", "chart": chart}, width, height)

	def readings(self, chart: str, names: list[str], width: int = 4, height: int = 5) -> None:
		"""One number card per reading of a Number chart, then a new row."""
		for name in names:
			self.place({"type": "chart", "chart": chart, "reading": name}, width, height)
		self.new_row()

	def filter(self, name: str, filter_type: str, links: dict, **defaults) -> None:
		icon = {"Date": "calendar", "Datetime": "calendar", "String": "type"}.get(filter_type, "hash")
		item = {
			"type": "filter",
			"filter_name": name,
			"filter_type": filter_type,
			"icon": icon,
			"links": links,
			**defaults,
		}
		self.place(item, 4, 2)
