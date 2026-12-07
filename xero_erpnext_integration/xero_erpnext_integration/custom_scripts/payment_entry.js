frappe.ui.form.on("Payment Entry", {
	refresh(frm) {
		const can_send =
			frm.doc.docstatus === 1 &&
			frm.doc.payment_type === "Receive" &&
			frm.doc.party_type === "Customer" &&
			!frm.doc.custom_xero_payment_id;
		if (can_send) {
			frm.add_custom_button(__("Send to Xero"), () => send_payment_to_xero(frm));
		}
		if (frm.doc.custom_xero_payment_id) {
			frm.dashboard.set_headline_alert(__("This payment is in Xero"), "green");
		}
	},
});

function send_payment_to_xero(frm) {
	frappe.call({
		method: "xero_erpnext_integration.xero_erpnext_integration.apis.payment_entry.send_payment_to_xero",
		args: { payment_entry: frm.doc.name },
		freeze: true,
		freeze_message: __("Sending to Xero..."),
		callback(r) {
			if (r.message && r.message.status === "success") {
				frappe.show_alert({ message: __("Payment sent to Xero"), indicator: "green" });
				frm.reload_doc();
			}
		},
	});
}
