"""Deterministic vendor drafts from validated evidence."""

from .evidence import Evidence


def hold_draft(evidence: Evidence, reasons: list[str]) -> str:
    invoice = evidence.invoice_id
    po = evidence.po_id
    entries = []
    for reason in reasons:
        if reason == "MISSING_GRN":
            lines = ", ".join(line.line_id for line in evidence.lines)
            entries.append(
                f"- {lines}: Expected a posted goods receipt for {po}. No goods receipt "
                "is recorded. Please send proof of delivery referencing the PO so Stores can post the receipt. "
                "(AP-POL §6.1)"
            )
        if reason == "QTY_SHORT":
            for line in evidence.lines:
                if line.quantity_short:
                    entries.append(
                        f"- {line.line_id} ({line.item_code}, {po} line {line.po_line_no}): "
                        f"Expected at most {line.received_qty} units based on the recorded receipts. "
                        f"Observed {line.qty} units on this line and {line.total_invoiced_qty_for_po_line} "
                        "invoiced against the PO line. Please send a corrected invoice or proof of delivery "
                        "for the balance. (AP-POL §3.2)"
                    )
        if reason == "PRICE_VARIANCE":
            for line in evidence.lines:
                expected = line.reference_unit_price
                if line.price_variance:
                    source = f"signed agreement {line.agreement_id}, AP-POL §3.4" if line.agreement_id else f"{po}"
                    entries.append(
                        f"- {line.line_id} ({line.item_code}): Expected ₹{expected:.2f} per unit "
                        f"within ±2% ({source}). Observed ₹{line.invoice_unit_price:.2f} per unit. "
                        "Please send a corrected invoice or a credit note for any overcharge. (AP-POL §3.3)"
                    )
        if reason == "GST_MISMATCH":
            for line in evidence.lines:
                if line.gst_rate_mismatch:
                    entries.append(
                        f"- {line.line_id} ({line.item_code}): Expected {line.master_gst_rate}% GST "
                        f"from the item master. Observed {line.gst_rate}%. "
                        "Please send a corrected invoice. (AP-POL §3.5)"
                    )
            if evidence.gst_total_mismatch:
                lines = ", ".join(line.line_id for line in evidence.lines)
                entries.append(
                    f"- Invoice GST total ({lines}): Expected ₹{evidence.summed_line_gst:.2f} from the line GST "
                    f"amounts, within ₹1. Observed ₹{evidence.gst_amount:.2f}. "
                    "Please send a corrected invoice. (AP-POL §3.5)"
                )
    return "\n".join([
        f"# Draft to vendor {evidence.vendor_id}",
        "",
        f"**Subject:** Invoice {invoice} on hold",
        "",
        f"Please reference {invoice} and {po} in your reply.",
        "",
        *entries,
        "",
        "Accounts Payable",
        "Kestrel Auto Components Pvt Ltd",
        "",
        "Draft policy reference: AP-POL §9.1",
        "",
    ])
