frappe.ui.form.on("Geography", {
	refresh(frm) {
		// Typed only while no gateway is live. After that a Geography Endpoint Move writes the rows,
		// and a row is only ever taken away by its Remove.
		const grid = frm.fields_dict.endpoints.grid;
		const has_gateways = Boolean(frm.doc.__onload?.has_gateways);
		grid.cannot_add_rows = has_gateways;
		// The grid reads its delete lock off the docfield.
		grid.df.cannot_delete_rows = true;
		grid.toggle_enable("endpoint", !has_gateways);
		grid.toggle_enable("hosted_zone", !has_gateways);
		if (frm.is_new()) return;
		const primary = (frm.doc.endpoints || []).find((row) => row.is_primary);
		if (primary?.hosted_zone) {
			frm.add_custom_button(__("Issue Fleet Certificate"), () => {
				frm.call("issue_fleet_certificate").then(() => frm.reload_doc());
			});
			frm.add_custom_button(__("Move Endpoint"), () =>
				frm.events.move_endpoint(frm, primary)
			);
		}
	},

	// Asks for the new names, then opens the Geography Endpoint Move (a Grove Job) made for them,
	// where Start runs it.
	move_endpoint(frm, primary) {
		frappe.prompt(
			[
				{
					fieldname: "fleet_zone",
					fieldtype: "Data",
					label: __("Hosted Zone"),
					reqd: 1,
					default: primary.hosted_zone,
					description: __(
						"A public Route53 hosted zone in the DNS Provider's account, delegated before Start."
					),
				},
				{
					fieldname: "endpoint",
					fieldtype: "Data",
					label: __("Endpoint"),
					reqd: 1,
					description: __(
						"The zone itself or one label under it. {0} keeps answering until its row is removed.",
						[primary.endpoint]
					),
				},
			],
			async (values) => {
				const { message } = await frm.call("move_endpoint", values);
				frappe.set_route("Form", "Grove Job", message);
			},
			__("Move {0}", [frm.doc.name]),
			__("Create")
		);
	},
});

frappe.ui.form.on("Geography Endpoint", {
	remove_endpoint(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		frappe.confirm(
			__(
				"Remove {0}? Its DNS records are deleted and the certificate is reissued without it.",
				[row.endpoint]
			),
			() =>
				frm
					.call("remove_endpoint", { endpoint: row.endpoint })
					.then(() => frm.reload_doc())
		);
	},
});
