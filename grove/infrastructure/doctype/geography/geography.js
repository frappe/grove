frappe.ui.form.on("Geography", {
	refresh(frm) {
		if (frm.doc.fleet_zone && !frm.is_new()) {
			frm.add_custom_button(__("Issue Fleet Certificate"), () => {
				frm.call("issue_fleet_certificate").then(() => frm.reload_doc());
			});
		}
		if (!frm.is_new()) {
			frm.add_custom_button(__("Sync Blocked IPs"), () =>
				grove.confirm_call(
					frm,
					__(
						"Push the Blocked IP list to every Active gateway of {0}? Each one's firewall is replaced with the list as it stands now.",
						[frm.doc.name]
					),
					"sync_blocked_ips"
				)
			);
			add_maintenance_button(frm);
		}
		if (frm.doc.is_in_maintenance) {
			frm.set_intro(__("In maintenance — new requests to its gateways get 503."), "orange");
		}
	},
});

function add_maintenance_button(frm) {
	const start = !frm.doc.is_in_maintenance;
	const message = start
		? __(
				"New requests to every Active gateway of {0} get 503 until maintenance ends; running ones finish.",
				[frm.doc.name]
		  )
		: __(
				"Gateways of {0} serve new requests again, except those whose own maintenance is on.",
				[frm.doc.name]
		  );
	frm.add_custom_button(start ? __("Start Maintenance") : __("End Maintenance"), () =>
		grove.confirm_call(frm, message, "set_maintenance", { on: start ? 1 : 0 })
	);
}
