"""The Grove dashboard: what Vector ships from every gateway, store and ingress box to the Region's datum.
Boxes push as `grove:<machine>`, the roster as `grove:region-<region>`; every series carries `machine`."""

from workbook import (
	BYTES,
	COUNT,
	MEBIBYTES,
	MEBIBYTES_PER_SECOND,
	MEGABITS_PER_SECOND,
	MICROSECONDS,
	MILLISECONDS,
	PER_MINUTE,
	PER_SECOND,
	PERCENT,
	RATIO,
	SECONDS,
	Layout,
	Workbook,
	dimension,
	measure,
	numbers,
	percent_series,
	table,
	time_series,
)

LOOKBACK = "INTERVAL 14 DAY"
BOXES = "resource_id LIKE 'grove:%' AND resource_id NOT LIKE 'grove:region-%'"
HOST = "labels['machine']"
ROSTER = "grove_machine_info"
STALE_AFTER = "INTERVAL 5 MINUTE"
STATE_COLORS = {
	"Reporting": "#16a34a",
	"Not Responding": "#dc2626",
	"Quiet": "#9ca3af",
	"Terminated": "#9ca3af",
}


def gauge_sql(
	metric: str,
	series: str = HOST,
	where: str = "",
	value: str = "value",
	aggregate: str = "max",
	having: str = "",
) -> str:
	"""One row per sample time, box and series of a gauge, folding any extra labels with `aggregate`.
	`value` in `where` would read the aggregate's alias, so a test of the reading goes in `having`.
	The reading is Nullable: a chart's split sums each series a minute, and a sum of no rows is 0
	unless the column can hold NULL, so a box with no sample would read 0 in place of a gap."""
	return f"""SELECT ts, {HOST} AS host, {series} AS series, toNullable({aggregate}({value})) AS value
FROM samples
WHERE metric = '{metric}' AND {BOXES} AND ts > now() - {LOOKBACK} {where}
GROUP BY ts, host, series{f" HAVING {having}" if having else ""}"""


def rate_sql(metrics: list[str], series: str = HOST, where: str = "", scale: str = "1") -> str:
	"""Per-second increase of counters, summed over their extra labels per box and series; a reset reads 0.
	Nullable for the same reason as `gauge_sql`: a minute with no sample is a gap, not 0."""
	names = ", ".join(f"'{metric}'" for metric in metrics)
	return f"""WITH deltas AS (
  SELECT ts, metric, labels,
    value - lagInFrame(value, 1, value) OVER w AS increase,
    dateDiff('millisecond', lagInFrame(ts, 1, ts) OVER w, ts) / 1000 AS seconds
  FROM samples
  WHERE metric IN ({names}) AND {BOXES} AND ts > now() - {LOOKBACK} {where}
  WINDOW w AS (PARTITION BY resource_id, metric, labels ORDER BY ts ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)
)
SELECT ts, {HOST} AS host, {series} AS series,
  toNullable(sum(if(seconds > 0 AND increase >= 0, increase / seconds * {scale}, 0))) AS value
FROM deltas
GROUP BY ts, host, series"""


def pivot_sql(metrics: dict[str, str], value: str, where: str = "", having: str = "") -> str:
	"""Gauges sampled together, pivoted into columns per box and time so `value` can combine them."""
	columns = ",\n    ".join(
		f"maxIf(value, metric = '{metric}') AS {alias}" for alias, metric in metrics.items()
	)
	names = ", ".join(f"'{metric}'" for metric in metrics.values())
	return f"""SELECT ts, host, host AS series, {value} AS value
FROM (
  SELECT ts, {HOST} AS host,
    {columns}
  FROM samples
  WHERE metric IN ({names}) AND {BOXES} AND ts > now() - {LOOKBACK} {where}
  GROUP BY ts, host
)
{f"WHERE {having}" if having else ""}"""


CPU_BUSY = f"""WITH totals AS (
  SELECT ts, {HOST} AS host, labels['cpu'] AS cpu,
    sumIf(value, labels['mode'] = 'idle') AS idle, sum(value) AS total
  FROM samples
  WHERE metric = 'host_cpu_seconds_total' AND {BOXES} AND ts > now() - {LOOKBACK}
  GROUP BY ts, host, cpu
),
deltas AS (
  SELECT ts, host,
    idle - lagInFrame(idle, 1, idle) OVER w AS idle_delta,
    total - lagInFrame(total, 1, total) OVER w AS total_delta
  FROM totals
  WINDOW w AS (PARTITION BY host, cpu ORDER BY ts ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)
)
SELECT ts, host, host AS series, 100 * (1 - sum(idle_delta) / nullIf(sum(total_delta), 0)) AS value
FROM deltas
GROUP BY ts, host
HAVING sum(total_delta) > 0"""

HIT_RATIO = f"""WITH deltas AS (
  SELECT ts, {HOST} AS host, metric, greatest(value - lagInFrame(value, 1, value) OVER w, 0) AS increase
  FROM samples
  WHERE metric IN ('redis_keyspace_hits_total', 'redis_keyspace_misses_total') AND {BOXES} AND ts > now() - {LOOKBACK}
  WINDOW w AS (PARTITION BY resource_id, metric ORDER BY ts ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)
)
SELECT ts, host, host AS series, 100 * sumIf(increase, metric = 'redis_keyspace_hits_total') / nullIf(sum(increase), 0) AS value
FROM deltas
GROUP BY ts, host
HAVING sum(increase) > 0"""

# Time Redis spent on a command over the calls it took, between two scrapes.
COMMAND_LATENCY = f"""WITH deltas AS (
  SELECT ts, {HOST} AS host, labels['cmd'] AS command, metric,
    greatest(value - lagInFrame(value, 1, value) OVER w, 0) AS increase
  FROM samples
  WHERE metric IN ('redis_commands_duration_seconds_total', 'redis_commands_total') AND {BOXES} AND ts > now() - {LOOKBACK}
  WINDOW w AS (PARTITION BY resource_id, metric, labels ORDER BY ts ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)
)
SELECT ts, host, command AS series,
  1e6 * sumIf(increase, metric = 'redis_commands_duration_seconds_total')
    / nullIf(sumIf(increase, metric = 'redis_commands_total'), 0) AS value
FROM deltas
GROUP BY ts, host, command
HAVING sumIf(increase, metric = 'redis_commands_total') > 0"""

# Redis says its own role, so the exporter needs no telling which store is the replica: a master
# reports each replica it feeds by address. Its offset less the one that replica last acknowledged.
REPLICA = f"concat({HOST}, ' to ', labels['slave_ip'])"
REPLICA_BEHIND = f"""SELECT ts, host, series, toNullable(greatest(master_offset - replica_offset, 0)) AS value
FROM (
  SELECT ts, {HOST} AS host, {REPLICA} AS series, max(value) AS replica_offset
  FROM samples
  WHERE metric = 'redis_connected_slave_offset_bytes' AND {BOXES} AND ts > now() - {LOOKBACK}
  GROUP BY ts, host, series
) AS replicas
INNER JOIN (
  SELECT ts, {HOST} AS host, max(value) AS master_offset
  FROM samples
  WHERE metric = 'redis_master_repl_offset' AND {BOXES} AND ts > now() - {LOOKBACK}
  GROUP BY ts, host
) AS masters USING (ts, host)"""

# A count, not a rate: summed over any span it is how many times the whole data set was sent.
FULL_RESYNCS = f"""SELECT ts, {HOST} AS host, {HOST} AS series,
  toNullable(greatest(value - lagInFrame(value, 1, value) OVER w, 0)) AS value
FROM samples
WHERE metric = 'redis_replica_resyncs_full' AND {BOXES} AND ts > now() - {LOOKBACK}
WINDOW w AS (PARTITION BY resource_id ORDER BY ts ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)"""

# Redis writes `pid:role day month year time level text`; the level is one character. A store on the
# packaged redis-server ships its log as service `redis`, one on Grove's own unit as `store-redis`.
REDIS_LOG = f"""SELECT ts, attributes['machine'] AS host,
  transform(splitByChar(' ', message)[6], ['#', '*', '-', '.'], ['warning', 'notice', 'verbose', 'debug'], 'other') AS kind,
  message, 1 AS lines
FROM logs
WHERE product = 'grove' AND service IN ('redis', 'store-redis') AND ts > now() - {LOOKBACK}
ORDER BY ts DESC
LIMIT 500"""

# The roster's newest minute says which boxes should be pushing; a box's own newest sample says whether it is.
# ClickHouse fills an unmatched LEFT JOIN row with defaults, so a box with no sample reads `o.host = ''`.
ROSTER_NOW = f"""roster AS (
  SELECT {HOST} AS host, argMax(labels['status'], ts) AS status, argMax(labels['vector'], ts) = '1' AS vector
  FROM samples
  WHERE metric = '{ROSTER}' AND ts > now() - INTERVAL 1 DAY
    AND ts > (SELECT max(ts) FROM samples WHERE metric = '{ROSTER}' AND ts > now() - INTERVAL 1 DAY) - INTERVAL 2 MINUTE
  GROUP BY host
),
own AS (
  SELECT {HOST} AS host, max(ts) AS last_seen,
    argMaxIf(value, ts, metric = 'host_memory_available_bytes') AS memory_available,
    argMaxIf(value, ts, metric = 'host_memory_total_bytes') AS memory_total,
    argMaxIf(value, ts, metric = 'host_filesystem_used_ratio' AND labels['mountpoint'] = '/') AS root_used,
    argMaxIf(value, ts, metric = 'host_load5') AS load5,
    argMaxIf(value, ts, metric = 'host_logical_cpus') AS cpus
  FROM samples
  WHERE {BOXES} AND ts > now() - INTERVAL 1 DAY
    AND metric IN ('host_load5', 'host_memory_available_bytes', 'host_memory_total_bytes', 'host_filesystem_used_ratio', 'host_logical_cpus')
  GROUP BY host
)"""

MACHINES = f"""WITH {ROSTER_NOW}
SELECT r.host AS host, r.status AS status, if(r.vector, 'yes', 'no') AS vector,
  multiIf(r.status = 'Terminated', 'Terminated', NOT (r.status = 'Active' AND r.vector), 'Quiet',
    o.host = '' OR o.last_seen < now() - {STALE_AFTER}, 'Not Responding', 'Reporting') AS state,
  if(o.host = '', NULL, dateDiff('second', o.last_seen, now())) AS since_seconds,
  if(o.host = '', NULL, 100 * (1 - o.memory_available / nullIf(o.memory_total, 0))) AS memory_percent,
  if(o.host = '', NULL, 100 * o.root_used) AS root_percent,
  if(o.host = '', NULL, o.load5 / nullIf(o.cpus, 0)) AS load_per_core
FROM roster AS r LEFT JOIN own AS o ON o.host = r.host"""

FLEET_NOW = f"""WITH {ROSTER_NOW}
SELECT
  countIf(r.status = 'Active' AND r.vector) AS expected,
  countIf(r.status = 'Active' AND r.vector AND o.last_seen > now() - {STALE_AFTER}) AS reporting,
  expected - reporting AS stale,
  (SELECT count() / 300 FROM samples WHERE {BOXES} AND ts > now() - INTERVAL 5 MINUTE) AS samples_per_second,
  (SELECT count() / 300 FROM logs WHERE product = 'grove' AND ts > now() - INTERVAL 5 MINUTE) AS log_lines_per_second,
  (SELECT count() FROM logs WHERE product = 'grove' AND level = 'error' AND ts > now() - INTERVAL 1 HOUR) AS errors_last_hour
FROM roster AS r LEFT JOIN own AS o ON o.host = r.host"""

REDIS_PERSISTENCE = f"""SELECT {HOST} AS host,
  argMaxIf(value, ts, metric = 'redis_up') AS up,
  argMaxIf(value, ts, metric = 'redis_rdb_last_bgsave_status') AS last_bgsave_ok,
  argMaxIf(value, ts, metric = 'redis_rdb_changes_since_last_save') AS changes_since_save,
  dateDiff('second', toDateTime(toUInt32(argMaxIf(value, ts, metric = 'redis_rdb_last_save_timestamp_seconds'))), now()) AS seconds_since_save,
  argMaxIf(value, ts, metric = 'redis_aof_enabled') AS aof_enabled,
  argMaxIf(value, ts, metric = 'redis_aof_last_write_status') AS aof_last_write_ok,
  round(argMaxIf(value, ts, metric = 'redis_uptime_in_seconds') / 86400, 1) AS uptime_days,
  dateDiff('second', max(ts), now()) AS since_seconds
FROM samples
WHERE {BOXES} AND ts > now() - INTERVAL 1 DAY AND metric IN ('redis_up', 'redis_rdb_last_bgsave_status',
  'redis_rdb_changes_since_last_save', 'redis_rdb_last_save_timestamp_seconds', 'redis_aof_enabled',
  'redis_aof_last_write_status', 'redis_uptime_in_seconds')
GROUP BY host"""

# The service each pathway log file ships under. datum sorts a box's lines by service, so payload.log
# has its own: a read of access lines that names theirs never opens the prompts. Payload lines
# shipped before that are under the old one until datum drops them.
SERVICES = {
	"access.log": "'pathway'",
	"error.log": "'pathway'",
	"payload.log": "'pathway', 'pathway-payload'",
}


def log_file(source: str) -> str:
	"""The lines of one pathway log file."""
	return (
		f"product = 'grove' AND service IN ({SERVICES[source]}) AND source = '{source}' "
		f"AND ts > now() - {LOOKBACK}"
	)


# access.log holds a line per request (`access`) and one per attempt the client never saw (`attempt`).
GATEWAY_LINES = log_file("access.log")
# What clients sent a gateway: its request lines without the control plane's own calls.
CLIENT_REQUESTS = f"""{GATEWAY_LINES} AND message = 'access'
  AND NOT startsWith(attributes['path'], '/grove-admin/')"""
# A request for a model: a POST to an API path, or a realtime upgrade. Not a model list, a balance
# read or a scanner's probe, which together run to a third of a quiet day's lines.
INFERENCE = (
	"(attributes['method'] = 'POST' AND position(attributes['path'], '/v1/') > 0"
	" OR endsWith(attributes['path'], '/v1/realtime'))"
)
# A request an upstream was dialled for and answered.
ANSWERED = "attributes['upstream'] NOT IN ('', '-') AND attributes['status'] = '200'"
# Whether the caller asked for a stream: `stream` on the line, more than one body read on a line
# from a gateway older than that key.
STREAMED = "if(attributes['stream'] != '', attributes['stream'] = 'true', toUInt32OrZero(attributes['hop_chunks']) > 1)"
# The wait for the client's body: `latency.upload_ms`, the `body` stage on an older gateway's line.
UPLOAD_MS = (
	"toFloat64OrZero(if(attributes['latency_upload_ms'] != '', "
	"attributes['latency_upload_ms'], attributes['gateway_body']))"
)
# What the gateway added before the client's first byte: that wait less the client's own upload and
# the hop's dial, send and wait.
BEFORE_FIRST_BYTE_MS = f"""greatest(toFloat64OrZero(attributes['latency_ttfb_ms']) - {UPLOAD_MS}
      - toFloat64OrZero(attributes['hop_connect']) - toFloat64OrZero(attributes['hop_tls'])
      - toFloat64OrZero(attributes['hop_send']) - toFloat64OrZero(attributes['hop_wait']), 0)"""


def requests_sql(series: str, where: str = "", lines: str = CLIENT_REQUESTS) -> str:
	"""Lines a minute per gateway and series: client requests unless `lines` says otherwise."""
	return f"""SELECT toStartOfMinute(ts) AS ts, attributes['machine'] AS host, {series} AS series, count() AS value
FROM logs
WHERE {lines} {where}
GROUP BY ts, host, series"""


def quantiles_sql(value: str, name: str, where: str) -> str:
	"""Median and 95th percentile of `value` a minute per gateway and `name`, over the client requests
	`where` keeps. Nullable as in `gauge_sql`: a minute a model had no request is a gap, not 0 ms."""
	return f"""SELECT ts, host, concat(name, ' ', tupleElement(quantile, 1)) AS series,
  toNullable(tupleElement(quantile, 2)) AS value
FROM (
  SELECT toStartOfMinute(ts) AS ts, attributes['machine'] AS host, {name} AS name,
    arrayZip(['p50', 'p95'], quantiles(0.5, 0.95)({value})) AS quantiles
  FROM logs
  WHERE {CLIENT_REQUESTS} AND {where}
  GROUP BY ts, host, name
)
ARRAY JOIN quantiles AS quantile"""


# Every key pathway writes on a line of each file, as Vector flattens them (`latency.total_ms` → `latency_total_ms`).
ACCESS_KEYS = [
	"method",
	"path",
	"status",
	"key",
	"team",
	"model",
	"fallback",
	"rid",
	"remote",
	"user_agent",
	"version",
	"request_bytes",
	"bytes",
	"stream",
	"tokens_prompt",
	"tokens_completion",
	"tokens_cached",
	"attempts",
	"attempt",
	"moved",
	"to",
	"upstream",
	"upstream_rid",
	"deployment",
	"engine",
	"served_model",
	"upstream_status",
	"upstream_attempts",
	"retry_after",
	"remaining_requests",
	"remaining_tokens",
	"reason",
	"cut",
	"failure_class",
	"latency_total_ms",
	"latency_upload_ms",
	"latency_gateway_ms",
	"latency_upstream_ms",
	"latency_ttfb_ms",
	"latency_vendor_ms",
	"gateway_respond",
	"gateway_other",
	"hop_reused",
	"hop_connect",
	"hop_tls",
	"hop_send",
	"hop_wait",
	"hop_stream",
	"hop_chunks",
	"hop_gap_max",
]
ERROR_KEYS = [
	"rid",
	"path",
	"key",
	"team",
	"model",
	"upstream",
	"upstream_status",
	"upstream_rid",
	"upstream_key",
	"failure_class",
	"reason",
	"err",
	"error",
	"body",
]
# What a line says in sentences. Insights has no row to open, so these wrap: the cell shows all it holds.
ERROR_TEXT = ["reason", "err", "error", "body"]
PAYLOAD_KEYS = [
	"rid",
	"key",
	"team",
	"model",
	"fallback",
	"path",
	"status",
	"prompt_bytes",
	"output_bytes",
	"output_encoding",
	"prompt",
	"output",
]
# A payload line holds a whole prompt, about half a megabyte; 200 of them whole made the page a 150 MB load.
LONG_KEYS = ["prompt", "output"]
PREVIEW_CHARACTERS = 2000
PREVIEW_NOTE = (
	f"Prompt and output show their first {PREVIEW_CHARACTERS:,} characters; prompt_bytes and output_bytes "
	"give the whole size, and datum holds the whole line."
)
LOG_FILES = [
	("access-lines", "Access Lines", "access.log", ACCESS_KEYS, "", []),
	("error-lines", "Error Lines", "error.log", ERROR_KEYS, "", ERROR_TEXT),
	("payload-lines", "Payload Lines", "payload.log", PAYLOAD_KEYS, PREVIEW_NOTE, []),
]


def attribute_sql(key: str) -> str:
	"""A line's value for `key`; a prompt or output cut to its preview."""
	value = f"attributes['{key}']"
	return f"leftUTF8({value}, {PREVIEW_CHARACTERS})" if key in LONG_KEYS else value


# A rate limit refuses with this reason; a capacity 429 ("every replica of ... is at capacity") is not it.
RATE_LIMITED = "attributes['status'] = '429' AND startsWith(attributes['reason'], 'rate limit exceeded')"
# The reason goes on to name the limit: "<value> requests|tokens per <window>", and on newer gateways whose it is.
LIMIT_STARTS = len("rate limit exceeded: ") + 1
# A team's limit holds on one model and its refusal ends "on <model> (team)"; a key's own counts every model together.
ON_MODEL = "endsWith(attributes['reason'], '(team)')"
# A request over a model's limit that a fallback took is answered 200: only its attempt line says so.
MOVED = f"""attributes['rid'] IN (
      SELECT attributes['rid'] FROM logs
      WHERE {GATEWAY_LINES} AND message = 'attempt' AND attributes['moved'] = 'model'
        AND startsWith(attributes['reason'], 'rate limit exceeded'))"""


def limited_sql(model: str, scope: str, moved: str) -> str:
	"""Refusals a day per team, key and `model` under the limits of `scope`, against the requests they count."""
	limited = f"{RATE_LIMITED} AND {scope}"
	return f"""SELECT toStartOfDay(ts) AS ts, attributes['team'] AS team, attributes['key'] AS key, {model} AS model,
    countIf({limited}) AS limited,
    countIf({limited} AND position(attributes['reason'], ' requests per ') > 0) AS by_requests,
    countIf({limited} AND position(attributes['reason'], ' tokens per ') > 0) AS by_tokens,
    arrayStringConcat(arraySort(groupUniqArrayIf(substring(attributes['reason'], {LIMIT_STARTS}), {limited})), '; ') AS limits,
    {moved} AS moved, count() AS requests
  FROM logs
  WHERE {GATEWAY_LINES} AND message = 'access'
  GROUP BY ts, team, key, model"""


# A row per limit that counted: a team's on one model beside the key's requests for that model, and a
# key's own, its model blank, beside everything the key sent.
RATE_LIMITED_KEYS = f"""SELECT *, 100 * limited / requests AS limited_percent
FROM (
  {limited_sql("attributes['model']", ON_MODEL, f"countIf({MOVED})")}
  UNION ALL
  {limited_sql("''", f"NOT {ON_MODEL}", "0")}
)
WHERE limited > 0 OR moved > 0"""


ERROR_ACCESS_KEYS = ["method", "path", "status", "model", "team", "key", "upstream", "reason"]
ERROR_PAYLOAD_KEYS = ["prompt", "output"]


# A request's lines are written when it ends, its error line when the hop failed: the minute of the
# error and the few after it hold them. Looking nowhere else is what keeps this from reading a
# fortnight of prompts for 500 requests.
NEAR_ERRORS = """toStartOfMinute(ts) IN (
      SELECT arrayJoin(arrayMap(minutes -> toStartOfMinute(ts) + toIntervalMinute(minutes), range(-1, 6))) FROM errors)"""


def lines_of_errors_sql(source: str, keys: list[str]) -> str:
	"""The newest line of one log file for each request an error line names, a column per key."""
	columns = ", ".join(f"argMax({attribute_sql(key)}, ts) AS {key}" for key in keys)
	return f"""SELECT attributes['rid'] AS rid, {columns}
  FROM logs
  WHERE {log_file(source)}
    AND {NEAR_ERRORS}
    AND attributes['rid'] IN (SELECT rid FROM errors)
  GROUP BY rid"""


# An error line names its request by `rid`; the access and payload lines of that request carry the same one.
ERROR_REQUESTS = f"""WITH errors AS (
  SELECT ts, attributes['machine'] AS host, level, message, attributes['rid'] AS rid,
    if(attributes['err'] != '', attributes['err'], attributes['error']) AS err, attributes['body'] AS body
  FROM logs
  WHERE {log_file("error.log")} AND attributes['rid'] != ''
  ORDER BY ts DESC
  LIMIT 500
),
access AS (
  {lines_of_errors_sql("access.log", ERROR_ACCESS_KEYS)}
),
payload AS (
  {lines_of_errors_sql("payload.log", ERROR_PAYLOAD_KEYS)}
)
SELECT e.ts AS ts, e.host AS host, e.level AS level, e.message AS message, e.err AS err, e.body AS body, e.rid AS rid,
  {", ".join(f"a.{key} AS {key}" for key in ERROR_ACCESS_KEYS)},
  {", ".join(f"p.{key} AS {key}" for key in ERROR_PAYLOAD_KEYS)}, 1 AS lines
FROM errors AS e
LEFT JOIN access AS a ON a.rid = e.rid
LEFT JOIN payload AS p ON p.rid = e.rid"""


def lines_sql(source: str, keys: list[str]) -> str:
	"""The newest lines of one pathway log file, every box together, one column per key; `all_attributes`
	holds every key but the long ones."""
	columns = ",\n  ".join(f"{attribute_sql(key)} AS {key}" for key in keys)
	long_keys = ", ".join(f"'{key}'" for key in LONG_KEYS)
	return f"""SELECT ts, attributes['machine'] AS host, level, message,
  {columns},
  toJSONString(mapFilter((attribute, text) -> attribute NOT IN ({long_keys}), attributes)) AS all_attributes,
  1 AS lines
FROM logs
WHERE {log_file(source)}
ORDER BY ts DESC
LIMIT 500"""


# What callers of a model got over the last quarter of an hour, in one row: the tiles the gateway page opens with.
GATEWAYS_NOW = f"""SELECT count() / 15 AS requests_per_minute,
  100 * countIf(toUInt16OrZero(attributes['status']) >= 500) / greatest(count(), 1) AS error_percent,
  100 * countIf(attributes['status'] = '429') / greatest(count(), 1) AS limited_percent,
  ifNotFinite(quantileIf(0.95)(toFloat64OrZero(attributes['latency_total_ms']), attributes['latency_total_ms'] != ''), 0) AS p95_ms
FROM logs
WHERE {CLIENT_REQUESTS} AND {INFERENCE} AND ts > now() - INTERVAL 15 MINUTE"""
GATEWAY_READINGS = ["Requests / min", "5xx", "429", "p95"]
FLEET_READINGS = [
	"Expected",
	"Reporting",
	"Not Responding",
	"Samples / s",
	"Log Lines / s",
	"Errors, last hour",
]


def add_fleet(workbook: Workbook) -> tuple[str, str]:
	fleet = workbook.add(
		"fleet-now",
		"Fleet Now",
		FLEET_NOW,
		"Number",
		numbers(
			[
				measure("Expected", "expected", "max", "Integer"),
				measure("Reporting", "reporting", "max", "Integer"),
				measure("Not Responding", "stale", "max", "Integer"),
				measure("Samples / s", "samples_per_second", "max"),
				measure("Log Lines / s", "log_lines_per_second", "max"),
				measure("Errors, last hour", "errors_last_hour", "max", "Integer"),
			],
			{"Samples / s": COUNT, "Log Lines / s": {"decimals": 1}},
		),
		"Expected: machines the roster marks Active with Vector. Not Responding: expected but silent for 5 minutes.",
	)
	machines = workbook.add(
		"machines",
		"Machines",
		MACHINES,
		"Table",
		table(
			[dimension("host"), dimension("state"), dimension("status"), dimension("vector")],
			[
				measure("Silent s", "since_seconds", "max", "Integer"),
				measure("Memory %", "memory_percent", "max"),
				measure("Root %", "root_percent", "max"),
				measure("Load / core", "load_per_core", "max"),
			],
			order="state",
			direction="asc",
			status_colors=STATE_COLORS,
		),
		"Every Machine of the Region as the roster last saw it. Quiet: not expected to push (stopped, or no Vector). Not Responding: expected, silent for 5 minutes or never heard.",
	)
	return fleet, machines


def add_gateways_now(workbook: Workbook) -> str:
	return workbook.add(
		"gateways-now",
		"Gateways Now",
		GATEWAYS_NOW,
		"Number",
		numbers(
			[
				measure("Requests / min", "requests_per_minute", "max"),
				measure("5xx", "error_percent", "max"),
				measure("429", "limited_percent", "max"),
				measure("p95", "p95_ms", "max"),
			],
			{"Requests / min": {"decimals": 1}, "5xx": PERCENT, "429": PERCENT, "p95": MILLISECONDS},
		),
		"Requests for a model over the last 15 minutes, every gateway together: how many a minute, the "
		"share answered 5xx, the share answered 429 (a rate limit or no capacity), and the 95th percentile "
		"of their whole time at the gateway. Model lists, balance reads and scanners are not counted.",
	)


def add_requests(workbook: Workbook) -> list[str]:
	"""What was arriving, a minute at a time: the first place to look for why a box moved."""
	counts = time_series(measure("Requests", "value", "sum"), PER_MINUTE, min=0, split_values=20)
	return [
		workbook.add(
			"requests-status",
			"Requests by Status",
			# A bare number as a series name breaks the SQL Insights writes to split the chart.
			requests_sql("concat('HTTP ', attributes['status'])"),
			"Line",
			counts,
			"Client requests a minute by the status the gateway answered: 401 an unknown key, 429 a limit or "
			+ "no capacity, 301 plain HTTP sent on to HTTPS. The control plane's own calls are left out.",
		),
		workbook.add(
			"requests-model",
			"Requests by Model",
			requests_sql("attributes['model']", "AND attributes['model'] NOT IN ('', '-')"),
			"Line",
			counts,
		),
		workbook.add(
			"requests-team",
			"Requests by Team",
			requests_sql("attributes['team']", "AND attributes['team'] NOT IN ('', '-')"),
			"Line",
			counts,
		),
		workbook.add(
			"requests-failures",
			"Upstream Failures",
			requests_sql(
				"attributes['failure_class']",
				"AND attributes['failure_class'] NOT IN ('', '-', 'cancelled')",
				GATEWAY_LINES,
			),
			"Line",
			counts,
			"Hops an upstream failed, by how, attempts the client never saw included. A client that left is "
			+ "under Client Left. Empty while none fail.",
		),
		workbook.add(
			"requests-left",
			"Client Left",
			requests_sql("attributes['model']", "AND attributes['failure_class'] = 'cancelled'"),
			"Line",
			counts,
			"Requests whose client went away before the answer ended, by model: before its first byte (499) "
			+ "or part way through a stream (200). No upstream failed; a stream left before its last frame "
			+ "has no usage to bill.",
		),
	]


def add_durations(workbook: Workbook) -> list[str]:
	"""How long callers waited, and what of it was the gateway's: a model's own speed kept apart from
	the mix of models and from the client's upload."""
	milliseconds = time_series(measure("Time", "value", "max"), MILLISECONDS, min=0, split_values=20)
	on_first_dial = f"{ANSWERED} AND attributes['attempts'] = '1' AND attributes['latency_ttfb_ms'] != ''"
	return [
		workbook.add(
			"requests-first-byte",
			"Time to First Byte, Streamed",
			quantiles_sql(
				"toFloat64OrZero(attributes['latency_ttfb_ms'])",
				"attributes['model']",
				f"{ANSWERED} AND {STREAMED} AND attributes['latency_ttfb_ms'] != ''",
			),
			"Line",
			milliseconds,
			"Median and 95th percentile of the wait for the first byte of a streamed answer, by the model "
			+ "asked for, a minute: the upload, the gateway and the model's own thinking.",
		),
		workbook.add(
			"requests-whole",
			"Whole Answer Time, Not Streamed",
			quantiles_sql(
				"toFloat64OrZero(attributes['latency_total_ms'])",
				"attributes['model']",
				f"{ANSWERED} AND NOT {STREAMED} AND attributes['latency_total_ms'] != ''",
			),
			"Line",
			milliseconds,
			"Median and 95th percentile of a request answered in one piece, by the model asked for, a minute. "
			+ "It grows with the answer's length, so read it per model.",
		),
		workbook.add(
			"gateway-first-byte",
			"Gateway Time before First Byte",
			quantiles_sql(BEFORE_FIRST_BYTE_MS, "attributes['machine']", on_first_dial),
			"Line",
			time_series(measure("Time", "value", "max"), {"decimals": 2, "suffix": " ms"}, min=0),
			"What the gateway itself added before the client's first byte, a minute: that wait less the "
			+ "client's upload and the hop's dial, send and wait. Requests answered on their first dial.",
		),
		workbook.add(
			"gateway-upload",
			"Client Upload",
			quantiles_sql(UPLOAD_MS, "attributes['machine']", ANSWERED),
			"Line",
			milliseconds,
			"The wait for a request's body to arrive from the client, a minute: the client's network and the "
			+ "prompt's size, not the gateway.",
		),
	]


def add_hosts(workbook: Workbook) -> list[str]:
	network_series = f"concat({HOST}, if(metric = 'host_network_receive_bytes_total', ' rx', ' tx'))"
	disk_series = f"concat({HOST}, if(metric = 'host_disk_read_bytes_total', ' read', ' write'))"
	return [
		workbook.add("cpu", "CPU Busy", CPU_BUSY, "Line", percent_series("CPU")),
		workbook.add(
			"memory",
			"Memory Used",
			pivot_sql(
				{"available": "host_memory_available_bytes", "total": "host_memory_total_bytes"},
				"100 * (1 - available / nullIf(total, 0))",
				having="total > 0",
			),
			"Line",
			percent_series("Memory"),
		),
		workbook.add(
			"load",
			"Load per Core",
			pivot_sql(
				{"load5": "host_load5", "cpus": "host_logical_cpus"},
				"load5 / nullIf(cpus, 0)",
				having="cpus > 0",
			),
			"Line",
			time_series(measure("Load", "value", "avg"), RATIO, min=0),
			"5-minute load average divided by logical CPUs; above 1 the box is queueing.",
		),
		workbook.add(
			"root",
			"Root Filesystem Used",
			gauge_sql(
				"host_filesystem_used_ratio", where="AND labels['mountpoint'] = '/'", value="100 * value"
			),
			"Line",
			percent_series("Root"),
		),
		workbook.add(
			"network",
			"Network",
			rate_sql(
				["host_network_receive_bytes_total", "host_network_transmit_bytes_total"],
				network_series,
				scale="8 / 1e6",
			),
			"Line",
			time_series(measure("Throughput", "value", "avg"), MEGABITS_PER_SECOND, min=0),
		),
		workbook.add(
			"disk",
			"Disk I/O",
			rate_sql(
				["host_disk_read_bytes_total", "host_disk_written_bytes_total"],
				disk_series,
				scale="1 / 1048576",
			),
			"Line",
			time_series(measure("I/O", "value", "avg"), MEBIBYTES_PER_SECOND, min=0),
		),
		workbook.add(
			"tcp",
			"TCP Connections Established",
			gauge_sql(
				"host_tcp_connections_total",
				where="AND lower(labels['state']) = 'established'",
				aggregate="sum",
			),
			"Line",
			time_series(measure("Connections", "value", "avg"), COUNT, min=0),
		),
	]


def add_redis(workbook: Workbook) -> tuple[list[str], str]:
	lookup_series = f"concat({HOST}, if(metric = 'redis_keyspace_hits_total', ' hits', ' misses'))"
	series = [
		workbook.add(
			"redis-memory",
			"Redis Memory Used",
			gauge_sql("redis_memory_used_bytes", value="value / 1048576"),
			"Line",
			time_series(measure("Memory", "value", "avg"), MEBIBYTES, min=0),
			"What Redis holds in memory. A store has no maxmemory and never evicts, so the box's RAM is the ceiling: "
			+ "read it against Memory Used under Hosts.",
		),
		workbook.add(
			"redis-ops",
			"Redis Commands",
			rate_sql(["redis_commands_processed_total"]),
			"Line",
			time_series(measure("Commands", "value", "avg"), PER_SECOND, min=0),
		),
		workbook.add(
			"redis-clients",
			"Redis Connected Clients",
			gauge_sql("redis_connected_clients"),
			"Line",
			time_series(measure("Clients", "value", "avg"), COUNT, min=0),
		),
		workbook.add(
			"redis-hits",
			"Redis Hit Ratio",
			HIT_RATIO,
			"Line",
			percent_series("Hits"),
			"Share of lookups that found their key. Read it against Redis Hits and Misses: on a quiet store a "
			+ "handful of misses moves it far.",
		),
		workbook.add(
			"redis-lookups",
			"Redis Hits and Misses",
			rate_sql(["redis_keyspace_hits_total", "redis_keyspace_misses_total"], lookup_series, scale="60"),
			"Line",
			time_series(measure("Lookups", "value", "avg"), PER_MINUTE, min=0),
			"Lookups a minute that found their key and that did not. A miss is a key the store does not hold, "
			+ "such as an API key nobody minted.",
		),
		workbook.add(
			"redis-commands",
			"Redis Commands by Name",
			rate_sql(["redis_commands_total"], "labels['cmd']", scale="60"),
			"Line",
			time_series(measure("Commands", "value", "sum"), PER_MINUTE, min=0, split_values=20),
			"Which commands the store was running, a minute.",
		),
		workbook.add(
			"redis-latency",
			"Redis Command Latency",
			COMMAND_LATENCY,
			"Line",
			time_series(measure("Latency", "value", "avg"), MICROSECONDS, min=0, split_values=20),
			"Average time Redis spent on one call of each command, inside Redis: no network, no queueing "
			+ "at the gateway. A command nobody called in the minute has no point.",
		),
		workbook.add(
			"redis-errors",
			"Redis Errors by Type",
			rate_sql(["redis_errors_total"], "labels['err']", scale="60"),
			"Line",
			time_series(measure("Errors", "value", "sum"), PER_MINUTE, min=0, split_values=20),
			"Error replies a minute by their prefix, such as NOAUTH or WRONGTYPE. Empty while Redis refuses nothing.",
		),
		workbook.add(
			"redis-keys",
			"Redis Expired Keys",
			rate_sql(["redis_expired_keys_total"], scale="60"),
			"Line",
			time_series(measure("Keys", "value", "avg"), PER_MINUTE, min=0),
			"Keys Redis dropped at their TTL, such as rate-limit windows that ended. "
			+ "It follows traffic; flat at zero on an idle store.",
		),
		workbook.add(
			"redis-key-count",
			"Redis Keys",
			gauge_sql("redis_db_keys", f"concat({HOST}, ' ', labels['db'])", having="value > 0"),
			"Line",
			time_series(measure("Keys", "value", "avg"), COUNT, min=0),
			"Keys each database holds. An empty database has no line: the exporter reports all sixteen.",
		),
		workbook.add(
			"redis-slowlog",
			"Redis Slow Log Length",
			gauge_sql("redis_slowlog_length"),
			"Line",
			time_series(measure("Entries", "value", "max"), COUNT, min=0),
			"Entries in Redis's slow log: commands that ran over slowlog-log-slower-than. A step up is a "
			+ "slow command; the log keeps its newest entries, so the line flattens at its cap.",
		),
		workbook.add(
			"redis-replica-behind",
			"Redis Replica Bytes Behind",
			REPLICA_BEHIND,
			"Line",
			time_series(measure("Behind", "value", "max"), BYTES, min=0),
			"How far each replica trails its master, as the master counts it at each scrape. Near zero is "
			+ "healthy; the whole data set while a full resync runs. No line while no replica is attached.",
		),
		workbook.add(
			"redis-replica-ack",
			"Redis Replica Last Acknowledgement",
			gauge_sql("redis_connected_slave_lag_seconds", REPLICA),
			"Line",
			time_series(measure("Since", "value", "max"), SECONDS, min=0),
			"Seconds since the master last heard from each replica. A replica acknowledges every second, "
			+ "so more than a few is a stalled or cut link.",
		),
		workbook.add(
			"redis-resyncs",
			"Redis Full Resyncs",
			FULL_RESYNCS,
			"Line",
			time_series(measure("Resyncs", "value", "sum"), COUNT, min=0),
			"Times a master sent a replica its whole data set: the replica restarted, or fell further "
			+ "behind than the master's backlog holds.",
		),
	]
	persistence = workbook.add(
		"redis-persistence",
		"Redis Persistence",
		REDIS_PERSISTENCE,
		"Table",
		table(
			[dimension("host")],
			[
				measure("Up", "up", "max", "Integer"),
				measure("Last bgsave OK", "last_bgsave_ok", "max", "Integer"),
				measure("Changes since save", "changes_since_save", "max", "Integer"),
				measure("Since save s", "seconds_since_save", "max", "Integer"),
				measure("AOF", "aof_enabled", "max", "Integer"),
				measure("AOF write OK", "aof_last_write_ok", "max", "Integer"),
				measure("Uptime days", "uptime_days", "max"),
				measure("Silent s", "since_seconds", "max", "Integer"),
			],
			order="host",
			direction="asc",
		),
		"The newest reading of each store's redis_exporter. 1 is good for Up and the OK columns.",
	)
	return series, persistence


def add_redis_log(workbook: Workbook) -> str:
	"""The newest lines of each store's redis log."""
	return workbook.add(
		"redis-log",
		"Redis Log Lines",
		REDIS_LOG,
		"Table",
		table(
			[
				dimension("ts", "Datetime", granularity="second"),
				dimension("host"),
				dimension("kind"),
				dimension("message"),
			],
			[measure("Lines", "lines", "sum", "Integer")],
			order="ts",
			limit=200,
			status_colors={"warning": "#dc2626"},
			status_column="kind",
		),
		"What Redis wrote to its own log: saves, AOF rewrites, restarts, and warnings in red.",
	)


def add_logs(workbook: Workbook) -> list[str]:
	"""One table per pathway log file, newest lines first, a column per key."""
	return [
		workbook.add(
			key,
			title,
			lines_sql(source, keys),
			"Table",
			table(
				[
					dimension("ts", "Datetime", granularity="second"),
					dimension("host"),
					dimension("level"),
				]
				+ [dimension(column) for column in [*keys, "message", "all_attributes"]],
				[measure("Lines", "lines", "sum", "Integer")],
				order="ts",
				limit=200,
				wrap=wrap,
			),
			info,
		)
		for key, title, source, keys, info, wrap in LOG_FILES
	]


def add_error_requests(workbook: Workbook) -> str:
	"""Each error line beside the request it was written for."""
	columns = ["err", "body", "rid", *ERROR_ACCESS_KEYS, *ERROR_PAYLOAD_KEYS]
	return workbook.add(
		"error-requests",
		"Errors with their Request",
		ERROR_REQUESTS,
		"Table",
		table(
			[
				dimension("ts", "Datetime", granularity="second"),
				dimension("host"),
				dimension("level"),
				dimension("message"),
			]
			+ [dimension(column) for column in columns],
			[measure("Lines", "lines", "sum", "Integer")],
			order="ts",
			limit=200,
			wrap=["err", "body", "reason", "output"],
		),
		"Each error.log line that names a request, joined by rid to that request's access line (path, status, "
		"model, key) and payload line (prompt, output), looked for up to 5 minutes after the error: a request "
		"that ran on longer shows neither. body is what the upstream answered. Prompt and output are "
		f"blank unless the team logs prompts, and hold their first {PREVIEW_CHARACTERS:,} characters; err, body, "
		"reason and output show all they hold. A line with no rid is only under Error Lines.",
	)


def add_rate_limits(workbook: Workbook) -> list[str]:
	"""Rate limits a minute at a time: what was refused, on which model, and what a fallback took."""
	counts = time_series(measure("Requests", "value", "sum"), PER_MINUTE, min=0, split_values=20)
	kind = (
		"concat(if(position(attributes['reason'], ' tokens per ') > 0, 'tokens', 'requests'), "
		f"if({ON_MODEL}, ', a team on one model', ', a key'))"
	)
	return [
		workbook.add(
			"limit-refusals",
			"Rate Limit Refusals",
			requests_sql(kind, f"AND {RATE_LIMITED}"),
			"Line",
			counts,
			"Requests a rate limit refused with 429 a minute, by what was counted and whose limit it was. "
			+ "A capacity 429 is not counted.",
		),
		workbook.add(
			"limit-models",
			"Rate Limit Refusals by Model",
			requests_sql("attributes['model']", f"AND {RATE_LIMITED}"),
			"Line",
			counts,
			"The same refusals by the model that was asked for.",
		),
		workbook.add(
			"limit-moved",
			"Moved to a Fallback",
			requests_sql(
				"concat(attributes['model'], ' to ', attributes['to'])",
				"AND attributes['moved'] = 'model' AND startsWith(attributes['reason'], 'rate limit exceeded')",
				f"{GATEWAY_LINES} AND message = 'attempt'",
			),
			"Line",
			counts,
			"Requests over a model's rate limit that a fallback the caller named answered instead, by the "
			+ "model asked for and the one that took it. The client got a 200. Empty while none move.",
		),
	]


def add_rate_limited_keys(workbook: Workbook) -> str:
	"""Keys a rate limit refused or moved to a fallback, off the access lines."""
	return workbook.add(
		"rate-limited-keys",
		"Rate Limited Keys",
		RATE_LIMITED_KEYS,
		"Table",
		table(
			[
				dimension("ts", "Datetime", granularity="day"),
				dimension("team"),
				dimension("key"),
				dimension("model"),
				dimension("limits"),
			],
			[
				measure("Limited", "limited", "sum", "Integer"),
				measure("By Requests", "by_requests", "sum", "Integer"),
				measure("By Tokens", "by_tokens", "sum", "Integer"),
				measure("Moved", "moved", "sum", "Integer"),
				measure("Requests", "requests", "sum", "Integer"),
				measure("Limited %", "limited_percent", "max"),
			],
			order="Limited",
		),
		"Requests a rate limit refused with 429, per UTC day. A team's limit on one model is a row naming the "
		"model, against the key's requests for it; a key's own limit counts every model together, so its row "
		"names none and is against everything the key sent. Moved is the requests over a model's limit that a "
		"fallback answered: a 200 to the client, and no refusal. "
		"A day is listed once the Period covers its start, so read earlier days over a span in days. "
		"By Requests and By Tokens split the refusals by the limit that refused; limits lists each one hit. "
		"A capacity 429 is not counted. The key is its prefix.",
	)


# Insights has no tabs, so one page holds two lanes: what the gateways saw on the left, Redis on the right,
# and a row asks the same of both (how much, how slow, what failed). Host charts fill the left lane after.
# A dashboard per component, as a Grafana folder holds them. Each is sections of rows: two charts a
# row, a chart alone in its row taking all of it.
GATEWAY = {
	"Rate": [("requests-status", "requests-model"), ("requests-team",)],
	"Errors": [("requests-failures", "requests-left")],
	"Duration": [("requests-first-byte", "requests-whole"), ("gateway-first-byte", "gateway-upload")],
}
RATE_LIMITS = {
	"Refusals": [("limit-refusals", "limit-models")],
	"Fallbacks": [("limit-moved",)],
}
HOSTS = {
	"CPU": [("cpu", "load")],
	"Memory": [("memory",)],
	"Disk": [("root", "disk")],
	"Network": [("network", "tcp")],
}
REDIS = {
	"Commands": [("redis-ops", "redis-commands"), ("redis-latency", "redis-errors")],
	"Memory and keys": [("redis-memory", "redis-key-count"), ("redis-keys",)],
	"Lookups": [("redis-hits", "redis-lookups")],
	"Clients": [("redis-clients", "redis-slowlog")],
	"Replication": [("redis-replica-behind", "redis-replica-ack"), ("redis-resyncs",)],
}
# Each dashboard's title on the site, the fleet and its hosts first. `apply.py` finds a dashboard by its
# title, so one renamed on the site is renamed here too, or the next run makes a second one.
PAGES = {
	"grove": "Grove - Machine",
	"gateway": "Grove - Gateway",
	"rate-limits": "Grove - Rate Limits",
	"redis": "Grove Gateway Store - Redis",
	"logs": "Grove Gateway - Logs",
}


def charts_of(sections: dict[str, list[tuple]]) -> list[str]:
	return [f"c-{key}" for rows in sections.values() for row in rows for key in row]


def page(workbook: Workbook, key: str, timed: list[str], machines: list[str] | None = None) -> Layout:
	"""A dashboard that opens with its filters, Period over `timed` and Machine over `machines`, and
	the way to the others beside them."""
	layout = Layout(workbook, key, PAGES[key])
	layout.filter(
		"Period",
		"Datetime",
		workbook.filter_links(timed, "ts"),
		default_operator="within",
		default_value="last 24 hours",
	)
	# Insights lists a filter's values from its first stored link, and Frappe stores keys sorted, so
	# Machine goes only on a page whose linked charts all cover the same boxes.
	if machines:
		layout.filter("Machine", "String", workbook.filter_links(machines, "host"), default_operator="=")
	layout.links({page: title.split(" - ")[-1] for page, title in PAGES.items()}, key)
	return layout


def place_sections(layout: Layout, sections: dict[str, list[tuple]]) -> None:
	for heading, rows in sections.items():
		layout.heading(heading)
		for row in rows:
			for key in row:
				layout.chart(f"c-{key}", 20 // len(row))
			layout.new_row()


def add_grove_dashboard(workbook: Workbook) -> None:
	now = add_gateways_now(workbook)
	fleet, machines = add_fleet(workbook)
	add_requests(workbook)
	add_durations(workbook)
	add_hosts(workbook)
	_, persistence = add_redis(workbook)
	redis_log = add_redis_log(workbook)
	add_rate_limits(workbook)
	limited = add_rate_limited_keys(workbook)
	error_requests = add_error_requests(workbook)
	logs = add_logs(workbook)

	series = [charts_of(sections) for sections in (GATEWAY, RATE_LIMITS, HOSTS, REDIS)]
	workbook.use_site_time(
		[*(chart for charts in series for chart in charts), redis_log, limited, error_requests, *logs], "ts"
	)
	gateway, rate_limits, hosts, redis = series

	# Machine reaches the host charts and the roster alone: both cover every box that ships.
	overview = page(workbook, "grove", hosts, [*hosts, machines])
	overview.heading("Fleet")
	overview.readings(fleet, FLEET_READINGS, width=3)
	overview.chart(machines, 20, 10)
	place_sections(overview, HOSTS)

	requests = page(workbook, "gateway", gateway, gateway)
	requests.heading("Last 15 minutes")
	requests.readings(now, GATEWAY_READINGS, width=5)
	place_sections(requests, GATEWAY)

	limits = page(workbook, "rate-limits", [*rate_limits, limited], rate_limits)
	place_sections(limits, RATE_LIMITS)
	limits.heading("Keys")
	limits.chart(limited, 20, 10)

	stores = page(workbook, "redis", [*redis, redis_log], redis)
	place_sections(stores, REDIS)
	stores.heading("Persistence and log")
	stores.chart(persistence, 20, 6)
	stores.chart(redis_log, 20, 10)

	lines = page(workbook, "logs", [error_requests, *logs])
	lines.heading("Errors")
	lines.chart(error_requests, 20, 10)
	lines.heading("Lines")
	for chart in logs:
		lines.chart(chart, 20, 14)
