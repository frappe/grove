frappe.provide("grove");

grove.confirm_call = function (frm, message, method, args) {
	frappe.confirm(message, () => frm.call(method, args).then(() => frm.reload_doc()));
};

grove.add_archive_button = function (frm, message) {
	frm.add_custom_button(
		__("Archive"),
		() =>
			grove.confirm_call(
				frm,
				message ||
					__(
						"Archive {0}? Its Machine is terminated — the box and everything on its disk are gone — and this server leaves the fleet. Refused while anything still depends on it.",
						[frm.doc.name]
					),
				"archive"
			),
		__("Danger")
	);
};

// Start or end maintenance on a pathway box. Starting offers to pause the every-minute push to
// its Geography's boxes; ending offers to resume it when it is paused.
grove.toggle_maintenance = async function (frm, start_message) {
	const start = !frm.doc.is_in_maintenance;
	const geography = frm.doc.geography;
	const paused =
		geography &&
		(await frappe.db.get_value("Geography", geography, "pause_projection")).message
			?.pause_projection;
	const message = start ? start_message : __("{0} serves new requests again.", [frm.doc.name]);
	const fields = [{ fieldtype: "HTML", options: `<p>${message}</p>` }];
	if (start && geography && !paused) {
		fields.push({
			fieldname: "pause_projection",
			fieldtype: "Check",
			label: __("Pause Projection"),
			description: __(
				"Also stop the every-minute push to every box of {0}. Key mints and cap changes there are refused while it is paused.",
				[geography]
			),
		});
	}
	if (!start && paused) {
		fields.push({
			fieldname: "resume_projection",
			fieldtype: "Check",
			label: __("Resume Projection"),
			default: 1,
			description: __(
				"Projection is paused in {0}. Start the every-minute push to its boxes again.",
				[geography]
			),
		});
	}
	frappe.prompt(
		fields,
		(values) => {
			const args = { on: start ? 1 : 0 };
			if (values.pause_projection) args.pause_projection = 1;
			if (values.resume_projection) args.pause_projection = 0;
			frm.call("set_maintenance", args).then(() => frm.reload_doc());
		},
		start ? __("Start Maintenance") : __("End Maintenance"),
		start ? __("Start") : __("End")
	);
};
