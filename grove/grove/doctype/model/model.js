frappe.ui.form.on("Model", {
	setup(frm) {
		frm.set_query("input_modalities", () => ({ filters: { is_input: 1 } }));
		frm.set_query("output_modalities", () => ({ filters: { is_output: 1 } }));
	},

	async onload(frm) {
		if (!frm.is_new() || frm.doc.provider) return;
		const { message } = await frappe.db.get_value(
			"Model Provider",
			{ is_self_hosted: 1 },
			"name"
		);
		if (message && message.name) frm.set_value("provider", message.name);
	},

	refresh(frm) {
		frm.trigger("offer_endpoints");
		if (!frm.is_new()) frm.trigger("pricing_headline");
		if (frm.doc.published && frm.doc.__onload && frm.doc.__onload.is_granted === false) {
			frm.dashboard.set_headline(
				__("Published, but no Model Group has {0} — nobody can call it. {1}", [
					frm.doc.model_key,
					`<a href="/app/model-group">${__("Model Groups")}</a>`,
				]),
				"orange"
			);
		}
		if (frm.doc.__onload && frm.doc.__onload.has_catalog_pricing) {
			frm.add_custom_button(__("Load Pricing"), () => {
				frm.call("load_pricing").then((r) => {
					if (r.message) frappe.set_route("Form", "Model Pricing", r.message);
				});
			});
		}
		if (frm.is_new() || !frm.doc.provider_is_self_hosted) return;

		frm.add_custom_button(__("Fetch Architecture"), () => {
			frm.call("fetch_architecture").then(() => frm.reload_doc());
		});

		frm.add_custom_button(__("Mirror Weights To S3"), () => {
			frm.call("mirror_weights");
		});
	},

	offer_endpoints(frm) {
		// The APIs the provider runs, each with its paths; a new doc has none yet and offers all.
		const offered = frm.doc.__onload && frm.doc.__onload.endpoint_paths;
		if (!offered) return;
		frm.fields_dict.endpoints.grid.update_docfield_property("dialect", "options", [
			"",
			...Object.keys(offered),
		]);
		(frm.doc.endpoints || []).forEach((row) => offer_paths(frm, row));
	},

	async pricing_headline(frm) {
		const { message } = await frappe.db.get_value(
			"Model Pricing",
			{ model: frm.doc.name, status: "Enabled" },
			"name"
		);
		if (message && message.name) return;
		const href = `/app/model-pricing/new?model=${encodeURIComponent(frm.doc.name)}`;
		frm.dashboard.set_headline(
			__(
				"No Model Pricing enabled — this model cannot be published. Zero rates serve it free. {0}",
				[`<a href="${href}">${__("Add one")}</a>`]
			),
			"orange"
		);
	},
});

frappe.ui.form.on("Model Endpoint", {
	dialect(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		const paths = offer_paths(frm, row);
		if (paths && !paths.includes(row.path)) {
			frappe.model.set_value(cdt, cdn, "path", paths.length === 1 ? paths[0] : "");
		}
	},
});

function offer_paths(frm, row) {
	const offered = (frm.doc.__onload && frm.doc.__onload.endpoint_paths) || {};
	const paths = offered[row.dialect];
	if (paths)
		frm.set_df_property(
			"endpoints",
			"options",
			["", ...paths],
			frm.doc.name,
			"path",
			row.name
		);
	return paths;
}
