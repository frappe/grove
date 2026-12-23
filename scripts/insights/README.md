# Grove Insights workbook

The Grove dashboard on [Insights](https://github.com/frappe/insights), generated from the series Vector ships to
the Region's datum (`grove/playbooks/README.md` → Vector → datum) and applied to the Insights site through
[frappectl](https://github.com/frappe/frappectl). After Atlas's `scripts/insights`.

| File | Owns |
| --- | --- |
| `workbook.py` | `Workbook`, `Layout`, chart config helpers, number formats |
| `grove_dashboard.py` | The SQL and layout of the Grove dashboards, one a component: fleet roster and headline numbers, client requests a minute, how long callers waited and what of it was the gateway's, rate limits off pathway's access lines (refusals, a team's limit by model, a key's own, and what a fallback took), hosts, redis on the stores (memory, commands and their latency, errors, keys, slow log, persistence, its own log), error lines joined by `rid` to their request's access and payload lines, raw log lines |
| `generate_workbook.py` | Entry point. Prints the workbook as JSON. |
| `apply.py` | Upserts queries, charts and the dashboards by title into one Insights Workbook, then loads every chart once with `--check` |
| `test_workbook.py` | Every reference in the generated workbook resolves |

## Apply

Once: `uv tool install frappectl`, then `frappectl auth login <insights site> --oauth --name dashboard --writable`
in a terminal of your own (OAuth opens a browser). Make an empty workbook in Insights and note its name from
the URL.

```sh
python3 scripts/insights/apply.py --workbook <name> --check
```

The first run creates every member; later runs update them in place by title, so URLs stay. A member whose
title this file no longer generates is listed and left alone. `--data-source` names the Insights data source
of the Region's datum (default `mumbai_telemetry`); `--dry-run` prints the writes without making them.

## Shape

Boxes push under `grove:<machine>`, the roster under `grove:region-<region>`, and every series carries
`machine`, `server` and `region` labels; log lines carry `product: grove`, `service` (log directory) and
`source` (file). Each chart's query answers `ts, host, series, value` so the dashboard's Period filter
routes to `ts` and its Machine filter to `host`. Datum caps one write a minute per token and route, so
Vector batches for 60 s and a chart lags by up to a minute. A box's samples land 60 to 75 s apart, so some
minutes hold none: gauge and rate readings are Nullable (`gauge_sql`, `rate_sql`), which makes such a minute a
gap in the line. A chart's split sums each series a minute, and a sum of no rows of a plain number is 0.

Period is a Datetime filter: a range to the minute, or a span such as the last 15 minutes that ends when
the chart is read. Insights runs it on the site's clock and converts nothing, and datum stores UTC, so every
query the filter reaches answers `ts` shifted to the site's time zone (`Workbook.use_site_time`); chart axes
and the picker read that zone. `apply.py` reads the zone from the site, `generate_workbook.py` takes
`--time-zone`. Rate Limited Keys is per UTC day: a day is listed once the Period covers its start.

Insights has no tabs or folding rows, so each component is a dashboard of its own, as a Grafana folder holds
them: Machine (the fleet first, then its hosts' CPU, memory, disk and network), Gateway (the headline numbers of the
last 15 minutes, then rate, errors, duration), Rate Limits, Redis and Logs. A page is titled sections of rows, two
charts a row and a chart alone in its row across it (the `GATEWAY`, `HOSTS`, ... maps in `grove_dashboard.py`), its
tables last. Every page opens with its own Period filter; Machine is on the pages whose charts all cover the same
boxes. Beside the filters a row links the other pages; `apply.py` fills each address once the page exists on the
site. `apply.py` finds a dashboard by its title (`PAGES`): rename one in this file, not on the site, or the next
run makes a second one beside it. `apply.py` names
a dashboard, chart or query of the workbook this file no longer generates and leaves it; `--prune` deletes it.

A payload line holds a whole prompt, about half a megabyte, so the tables answer only the first 2,000
characters of `prompt` and `output` and leave both out of `all_attributes`. Datum keeps the whole line.

Datum sorts a box's lines by `service`, then time. Vector ships `payload.log` as `pathway-payload` and the
other two files as `pathway`, and every read of a file names its service (`log_file`): a chart of access
lines then opens no prompt. Without it a 7-day chart took 13 s; the lines shipped before the split are
still stored together, so a span reaching back past it stays slow until datum drops them (30 days).
Errors with their Request looks for a request's lines only in the minute before an error and the five
after, for the same reason.

The Redis page's Replication section needs nothing from Grove to know which store is the replica: Redis
reports its own role, and a master's exporter names each replica it feeds by address. Bytes Behind is the
master's offset less the one that replica last acknowledged, read at each scrape, so a lag shorter than
the scrape interval does not show; Full Resyncs counts the times the whole data set was sent.

The Gateway page's durations are kept apart by what moves them. Time to First Byte is streamed answers
only, Whole Answer Time the rest, each by model: one percentile over both, or over every model, follows the
mix of traffic and not anything's speed. A streamed request is one whose line says `stream: true`, or, on
a line from a gateway older than that key, one whose answer came in more than one read. Gateway Time before
First Byte is what the gateway added (the wait for the first byte less the client's upload and the hop's
dial, send and wait), and Client Upload the wait for the body: pathway's `latency.gateway_ms` on an older
line holds both. The headline numbers and their percentages count requests for a model, not model lists,
balance reads or scanners. A client that left is its own chart, not an upstream failure.

Insights cuts a cell to one line and has no row to open, so a table names the columns that wrap instead
(`wrap` of `table`): what the upstream answered (`body`), `err`, `error` and `reason` on the error tables, and
`output` beside an error's request. A cell with no space in it does not wrap and runs over its neighbour.

Test: `cd scripts/insights && python3 -m unittest`.
