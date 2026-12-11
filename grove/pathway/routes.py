# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt
"""deploy:<model> tables: what a gateway routes to inside its Geography, and what an ingress owns
behind it. Capacity IS the gateway's admission cap, so it resolves through the deployment in one
place — `active_replicas` — for both planes."""

import frappe

from grove.billing.pricing import PriceBook
from grove.grove.doctype.model.model import get_modalities, get_reasoning_efforts
from grove.grove.doctype.model_endpoint.model_endpoint import ENDPOINT_PATHS, get_endpoints
from grove.grove.doctype.model_fallback.model_fallback import get_fallbacks
from grove.grove.doctype.model_provider.model_provider import API_URL_FIELDS
from grove.infrastructure.net import private_url
from grove.naming import short_name
from grove.serving.base import engine_class

REPLICA_FIELDS = [
	"name",
	"model",
	"model_key",
	"engine_url",
	"inference_server",
	"max_num_seqs",
	"model_deployment",
]


def ingress_targets(geography):
	"""{Inference Server name: the ingress row its engines fold into, or None}. None means the box
	is owned by an ingress the gateway cannot use right now. Those engines are dropped, NOT dialled
	directly: a box that names an ingress is reached through it or not at all. One row per (model,
	ingress) rather than per replica: the gateway learns that Mumbai has two ingresses, never
	which boxes are behind them. No Fleet Zone is the pre-TLS setup where everything is dialled by
	IP, so ownership is ignored rather than taking the fleet dark."""
	zone = frappe.db.get_value("Geography", geography, "fleet_zone")
	if not zone:
		return {}
	ingresses = {
		row["name"]: row
		for row in frappe.get_all(
			"Ingress Server", filters={"status": "Active", "geography": geography}, fields=["name", "region"]
		)
	}
	targets = {}
	for server in frappe.get_all(
		"Inference Server", filters={"ingress": ("is", "set")}, fields=["name", "ingress"]
	):
		ingress = ingresses.get(server["ingress"])
		if not ingress:
			targets[server["name"]] = None
			continue
		targets[server["name"]] = {
			# No path: access.lua appends the client's request_uri, as it does for an engine, and
			# the ingress appends it again onto its own replica's URL.
			"engine_url": f"https://{short_name(ingress['name'])}.{zone}",
			# The gateway presents this to prove it is a gateway. It is NOT the admin token.
			"internal_key": frappe.get_doc("Ingress Server", ingress["name"]).get_password(
				"data_token", raise_exception=False
			)
			or "",
			"healthy": True,
			"region": ingress["region"] or "",
			"deployment": short_name(ingress["name"]),
			"server": short_name(ingress["name"]),
			"kind": "ingress",
		}
	return targets


def resolve_deployment(replica, by_name):
	"""The image lives on its deployment; the cap may be overridden per replica, where blank means
	inherit. `max_num_seqs` IS the gateway's admission cap: a blank left unresolved would advertise
	`engine_class.default_concurrency` while the engine actually runs the deployment's number, and
	the ingress's per-replica gate would then 429 traffic the gateway thought it had room for."""
	deployment = by_name.get(replica.get("model_deployment")) or {}
	replica["engine_image"] = deployment.get("engine_image")
	replica["max_num_seqs"] = replica.get("max_num_seqs") or deployment.get("max_num_seqs")
	return replica


def capacity(row, kinds):
	"""What this placement's engine runs at once. Past it the engine queues, where the gateway can
	neither see the wait nor spend it elsewhere — admission control, not a hint. No image reads as
	vllm, which is what every placement predating the field is."""
	kind = kinds.get(row.get("engine_image")) or "vllm"
	return int(row.get("max_num_seqs") or engine_class(kind).default_concurrency)


def active_replicas(**filters):
	"""→ (replicas, kinds), each cap resolved through its deployment. Both planes build from this, so
	they can never disagree about one engine's cap: the gateway's is advisory, the ingress's is the
	gate. Images and deployments are read once per snapshot, not per route row."""
	kinds = {
		image["name"]: image["engine_kind"]
		for image in frappe.get_all("Engine Image", fields=["name", "engine_kind"])
	}
	by_name = {
		deployment["name"]: deployment
		for deployment in frappe.get_all("Model Deployment", fields=["name", "engine_image", "max_num_seqs"])
	}
	replicas = [
		resolve_deployment(replica, by_name)
		for replica in frappe.get_all(
			"Model Replica", filters={"status": "Active", **filters}, fields=REPLICA_FIELDS
		)
	]
	return replicas, kinds


def gateway_routes(geography):
	"""deploy:<model key> table for every gateway in `geography`, built only from what runs inside
	it: our own models, and the vendor docs whose provider record sits in this geography — a
	model in two geographies is two docs under one key, each with its own upstream id and
	pricing. A model with no Active engine is simply absent; the push prunes its key, so it drops
	out of Redis and /v1/models next tick."""
	if not geography:
		return {}
	replicas, kinds = active_replicas(geography=geography)
	models = models_in(geography)
	key_of = {m.name: m.model_key for m in models}
	vendors = vendor_endpoints(geography)
	upstream = {m.name: upstream_model(m, m.provider_name in vendors) for m in models}
	endpoints = get_endpoints([m.name for m in models])
	engine_rows = replica_rows(replicas, kinds, ingress_targets(geography)) + pod_rows(geography, kinds)
	routes = {}
	for model, row in engine_rows:
		routes.setdefault(key_of[model], []).append({**row, "upstream_model": upstream.get(model, "")})
	add_vendor_routes(routes, models, vendors, upstream, endpoints)
	stamp_paths(routes, models, endpoints)
	stamp_modalities(routes, models)
	stamp_reasoning_efforts(routes, models)
	stamp_fallbacks(routes, geography)
	routes = published_routes(routes, models)
	for rows in routes.values():
		rows.sort(key=lambda r: r["deployment"])  # stable hash whatever the query order
	return routes


def replica_rows(replicas, kinds, targets):
	"""(model, row) per replica dialled directly, then one per (model, ingress) its owned replicas
	fold into, capacities summed. A replica behind an ingress the gateway cannot use is dropped."""
	direct, folded = [], {}
	for replica in replicas:
		cap = capacity(replica, kinds)
		if replica.inference_server not in targets:
			direct.append((replica.model, direct_row(replica, cap)))
			continue
		target = targets[replica.inference_server]
		if target is None:
			continue
		row = folded.setdefault((replica.model, target["server"]), {**target, "capacity": 0})
		row["capacity"] += cap
	return direct + [(model, row) for (model, _ingress), row in folded.items()]


def direct_row(replica, cap):
	internal_key = frappe.get_doc("Model Replica", replica.name).get_password("internal_api_key") or ""
	return {
		"engine_url": replica.engine_url,
		"internal_key": internal_key,
		"healthy": True,
		"capacity": cap,
		"deployment": replica.name,
		"server": replica.inference_server or replica.name,
		"kind": "direct",
	}


def pod_rows(geography, kinds):
	"""(model, row) per Running Pod with a model and an engine URL; pods serve the one Pod Geography."""
	if geography != frappe.db.get_single_value("Grove Settings", "pod_geography"):
		return []
	pods = frappe.get_all(
		"Pod",
		filters={"status": "Running"},
		fields=["name", "model", "engine_url", "max_num_seqs", "engine_image"],
	)
	rows = []
	for pod in pods:
		if not (pod.model and pod.engine_url):
			continue
		internal_key = frappe.get_doc("Pod", pod.name).get_password("api_key") or ""
		row = {
			"engine_url": pod.engine_url,
			"internal_key": internal_key,
			"healthy": True,
			"capacity": capacity(pod, kinds),
			"deployment": pod.name,
			"server": pod.name,
			"kind": "direct",
		}
		rows.append((pod.model, row))
	return rows


def stamp_paths(routes, models, endpoints):
	"""The gated paths each model answers on, on every row of it: a vendor row carries those of its
	own API, a row we run every one. The gateway refuses any other gated path before the dial.
	Sorted, so reordering the table pushes nothing."""
	by_key = {m.model_key: endpoints[m.name] for m in models}
	for key, rows in routes.items():
		for row in rows:
			row["paths"] = sorted(
				path
				for dialect, path in by_key[key]
				if row.get("kind") != "provider" or dialect == row["dialect"]
			)


def stamp_fallbacks(routes, geography):
	"""The operator's stand-ins on every row of the model, in Priority order. Never sorted: the
	order is the ranking. A model with no Model Fallback carries no field."""
	for key, fallbacks in get_fallbacks(geography).items():
		for row in routes.get(key, ()):
			row["fallbacks"] = fallbacks


def stamp_modalities(routes, models):
	"""What each model takes and gives, on every row of it — deploy:<model> is the only thing
	pushed per model, and a record of its own would be a new namespace for two short lists. The
	gateway reads the inputs for a fallback; the outputs it only carries, now that a row has `paths`."""
	modalities = get_modalities([m.name for m in models])
	by_key = {m.model_key: modalities[m.name] for m in models}
	for key, rows in routes.items():
		for row in rows:
			row.update(by_key[key])


def stamp_reasoning_efforts(routes, models):
	"""What efforts each model takes, on every row of it, and the one it runs at as a fallback when
	it has one. Both left off a model that lists none, so its rows push as before."""
	efforts = get_reasoning_efforts([m.name for m in models])
	for model in models:
		if model.name not in efforts:
			continue
		for row in routes.get(model.model_key, ()):
			row["supported_reasoning_efforts"] = efforts[model.name]
			if model.fallback_reasoning_effort:
				row["fallback_reasoning_effort"] = model.fallback_reasoning_effort


def models_in(geography):
	"""Every Model doc a gateway in `geography` may serve: ours, and a vendor's docs under its
	record in this geography — one doc per key here, however many the vendor has elsewhere."""
	return [
		m
		for m in frappe.get_all(
			"Model",
			fields=[
				"name",
				"model_key",
				"model_id",
				"model_id.display_name as display_name",
				"upstream_model_id",
				"fallback_reasoning_effort",
				"published",
				"provider",
				"provider.provider_name as provider_name",
				"provider.display_name as provider_display_name",
				"provider.geography as geography",
				"provider.is_self_hosted as is_self_hosted",
				"provider.zero_data_retention as zero_data_retention",
			],
		)
		if m.is_self_hosted or m.geography == geography
	]


def published_routes(routes, models):
	"""The table the gateways get: only a Published model's rows, each carrying its Enabled
	pricing. Published without one is dropped too — never served unpriced. Rates are nano-USD
	per unit; the gateway tags each request with the pricing id, which is what the pull prices.
	The counter table rides inside each pricing, validated first, as its roots and the derived rows
	that pricing rates. A pricing names a doc, so a model in two geographies is priced in each."""
	book = PriceBook.load()
	counters = book.counters.validate()
	enabled = frappe.get_all("Model Pricing", filters={"status": "Enabled"}, fields=["name", "model"])
	pricing = {
		p.model: {
			"id": p.name,
			"rates": book.nano_rates(p.name),
			"counters": counters.get_priced(book.pricing(p.name).rates).published,
		}
		for p in enabled
	}
	by_key = {m.model_key: m for m in models}
	return {
		key: [{**row, "pricing": pricing[by_key[key].name]} for row in rows]
		for key, rows in routes.items()
		if by_key[key].published and by_key[key].name in pricing
	}


def upstream_model(model, is_vendor):
	"""What the upstream is asked for, or "" to send the id the caller used. An override always
	wins — the one thing that reaches a container image advertising its own name. A vendor
	otherwise gets the bare id, since our namespace is not its; anything we run ourselves gets "",
	because an engine is started under the full Grove id."""
	if model.upstream_model_id:
		return model.upstream_model_id
	return model.model_id if is_vendor else ""


def vendor_endpoints(geography):
	"""Every third party in `geography` we can actually dial, by provider name. A provider is
	dialable as a whole — an address without a key is not a route. Every enabled key for API calls
	goes, under its own id: the gateway picks one per request, swaps it on a per-key refusal, and
	counts what each answered."""
	out = {}
	denied = denied_tools()
	for name in frappe.get_all("Model Provider", filters={"geography": geography}, pluck="name"):
		provider = frappe.get_cached_doc("Model Provider", name)
		fronts = [
			(provider.get(field), dialect) for dialect, field in API_URL_FIELDS.items() if provider.get(field)
		]
		if not fronts:
			continue
		# get_password, not the field: a Password column reads back as asterisks and would pass
		# any truthiness check while carrying nothing.
		credentials = [
			{"id": row.name, "secret": secret}
			for row in provider.gateway_keys
			if (secret := row.get_password("api_key", raise_exception=False))
		]
		if credentials:
			out[provider.provider_name] = {
				"fronts": fronts,
				"credentials": credentials,
				"key_selection": (provider.key_selection or "Round Robin").lower().replace(" ", "_"),
				"headers": provider.headers,
				"denied_tools": denied.get(provider.provider_name, []),
			}
	return out


def denied_tools():
	"""What each vendor would run on its own side, by provider name: the Denied Tool rows, sorted
	so the routes table hashes the same on every tick. A vendor with no row denies nothing."""
	out = {}
	for row in frappe.get_all("Denied Tool", fields=["provider_name", "tool"]):
		out.setdefault(row.provider_name, []).append(row.tool)
	return {name: sorted(tools) for name, tools in out.items()}


def get_served_endpoints(models, geography):
	"""{model doc name: the (API, path) rows that reach it in `geography`}, as the gateway routes
	it: the endpoints the model lists, on every API for a model of ours and on a vendor's fronts
	for its own. `models` carry `provider_name` and `is_self_hosted` as `models_in` reads them."""
	fronts = {
		name: [dialect for _, dialect in vendor["fronts"]]
		for name, vendor in vendor_endpoints(geography).items()
	}
	endpoints = get_endpoints([model.name for model in models])
	return {
		model.name: [
			(dialect, path)
			for dialect, path in endpoints[model.name]
			if model.is_self_hosted or dialect in fronts.get(model.provider_name, ())
		]
		for model in models
	}


def get_dialects(served):
	"""{model doc name: the client APIs that reach it}, off `get_served_endpoints`."""
	return {
		model: [api for api in ENDPOINT_PATHS if any(dialect == api for dialect, _ in rows)]
		for model, rows in served.items()
	}


def add_vendor_routes(routes, models, vendors, upstream, endpoints):
	"""One row per published Model per front the third party runs that the model lists an endpoint
	on — two for a dual-front vendor (DeepSeek's /anthropic), so one provider record serves both
	surfaces. No capacity of ours to
	divide — the vendor's own 429 is the only cap — so capacity stays 0. A vendor is no placement
	of ours, so `deployment` and `server` stay blank and `vendor` names it. The keys ride
	`credentials`, never `internal_key`: that is the single-key spelling every engine row keeps.
	`denied_tools` is always written, so a row deleted here is a change the gateway sees."""
	for model in models:
		if not model.published or model.provider_name not in vendors:
			continue
		vendor = vendors[model.provider_name]
		for engine_url, dialect in vendor["fronts"]:
			if not any(listed == dialect for listed, _ in endpoints[model.name]):
				continue
			routes.setdefault(model.model_key, []).append(
				{
					"engine_url": engine_url,
					"internal_key": "",
					"credentials": vendor["credentials"],
					"key_selection": vendor["key_selection"],
					"healthy": True,
					"capacity": 0,
					"deployment": "",
					"server": "",
					"vendor": model.provider_name,
					"kind": "provider",
					"upstream_model": upstream.get(model.name, ""),
					"headers": vendor["headers"],
					"dialect": dialect,
					"denied_tools": vendor["denied_tools"],
				}
			)


def owned_boxes(ingress_name):
	"""{Inference Server name: private ip} for the boxes that name this ingress. Ownership is
	explicit rather than derived from the Network: `inflight:<engine>` lives in each box's own
	Redis, so a replica counted by two ingresses is silently admitted to twice its --max-num-seqs.
	A box with no private address is left out, not dialled publicly — fail closed, rather than
	customer traffic quietly crossing the internet to a box meant to be private."""
	servers = frappe.get_all(
		"Inference Server", filters={"ingress": ingress_name}, fields=["name", "machine"]
	)
	if not servers:
		return {}
	rows = frappe.get_all(
		"Machine",
		filters={"name": ("in", [s["machine"] for s in servers if s["machine"]])},
		fields=["name", "private_ip"],
	)
	machines = {machine["name"]: machine for machine in rows}
	return {
		server["name"]: machines[server["machine"]]["private_ip"]
		for server in servers
		if server["machine"] in machines and machines[server["machine"]]["private_ip"]
	}


def replicas_for_ingress(ingress_name):
	"""deploy:<model> for ONE ingress: every Active replica it owns, dialled privately. The same
	shape the gateway's table has, so the agent's handler is reused whole. An ingress is told about
	its own boxes and no others, so replica topology never leaves its own Network. The payload is
	the whole table, so anything it does not name is pruned and /pick answers 503. Pods are absent
	by construction: no Machine, so no ingress."""
	owned = owned_boxes(ingress_name)
	routes = {}
	if not owned:
		return routes

	replicas, kinds = active_replicas(inference_server=("in", list(owned)))
	for replica in replicas:
		engine_url = private_url(replica.engine_url, owned[replica.inference_server])
		if not engine_url:
			continue
		internal_key = frappe.get_doc("Model Replica", replica.name).get_password("internal_api_key") or ""
		routes.setdefault(replica.model_key, []).append(
			{
				"engine_url": engine_url,
				"internal_key": internal_key,
				"healthy": True,
				"capacity": capacity(replica, kinds),
				"deployment": replica.name,
			}
		)
	for rows in routes.values():
		rows.sort(key=lambda r: r["deployment"])
	return routes
