"""Read-only evidence and deterministic AP-POL checks."""

import re
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path


class DeskError(Exception):
    """Failure safe to display without exposing provider or tool internals."""


POLICY_SECTIONS = {
    "DUPLICATE": "4.1",
    "VENDOR_BLOCKED": "5.2",
    "BANK_CHANGE_RISK": "5.1",
    "UNKNOWN_PO": "6.2",
    "MISSING_GRN": "6.1",
    "QTY_SHORT": "3.2",
    "PRICE_VARIANCE": "3.3",
    "GST_MISMATCH": "3.5",
    "CLEAN_MATCH": "3.1",
}
PRECEDENCE = tuple(POLICY_SECTIONS)
APPROVAL_LIMIT = Decimal("500000")
CENT = Decimal("0.01")
PRICE_TOLERANCE = Decimal("0.02")


def record_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", value):
        raise DeskError("Invalid record identifier")
    return value


def amount(value: object) -> Decimal:
    try:
        result = Decimal(str(value))
        if result.is_finite() and 0 <= result < 10**15 and result == result.quantize(CENT):
            return result
    except InvalidOperation:
        pass
    raise DeskError("Invalid monetary value in evidence")


def units(value: object) -> int:
    if type(value) is not int or value < 0:
        raise DeskError("Invalid quantity or rate in evidence")
    return value


def one(db: sqlite3.Connection, query: str, key: str) -> sqlite3.Row | None:
    rows = db.execute(query, (key,)).fetchmany(2)
    if len(rows) > 1:
        raise DeskError("Ambiguous record identifier in evidence")
    return rows[0] if rows else None


@dataclass(frozen=True)
class Revision:
    agreement_id: str
    price: Decimal


def signed_revisions(root: Path, vendor_id: str, invoice_date: date) -> dict[str, Revision]:
    path = root / "docs" / "vendor_agreements" / f"{vendor_id}.md"
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    title = re.search(r"^# Price revision agreement (AGR-[0-9]+)\s*$", text, re.M)
    status = re.search(r"^\*\*Status:\*\* Signed by both parties on (\d{4}-\d{2}-\d{2})\s*$", text, re.M)
    party = re.search(rf"^\*\*Between:\*\* [^\n]+ \({re.escape(vendor_id)}\), GSTIN [A-Z0-9]+\s*$",
                      text, re.M)
    signatures = all(re.search(rf"^\*\*Signed for {party_name}:\*\* \S[^\n]*$", text, re.M)
                     for party_name in ("Kestrel", "the vendor"))
    if not (title and status and party and signatures):
        raise DeskError("Vendor agreement could not be verified")
    if date.fromisoformat(status[1]) > invoice_date:
        return {}
    rows = re.findall(r"^\|\s*(IT-[0-9]+)\s*\|[^|]+\|\s*₹([0-9,.]+)\s*\|\s*(\d{1,2} [A-Za-z]+ \d{4})\s*\|", text, re.M)
    if not rows:
        raise DeskError("Vendor agreement price rows could not be read")
    revisions = {}
    for item, price, effective in rows:
        day, month, year = effective.split()
        months = "January February March April May June July August September October November December".split()
        if date(int(year), months.index(month) + 1, int(day)) <= invoice_date:
            if item in revisions:
                raise DeskError("Ambiguous agreement price")
            revisions[item] = Revision(title[1], amount(price.replace(",", "")))
    return revisions


@dataclass(frozen=True)
class Line:
    line_id: str
    item_code: str
    po_line_no: int
    qty: int
    total_invoiced_qty_for_po_line: int
    received_qty: int | None
    invoice_unit_price: Decimal
    reference_unit_price: Decimal | None
    agreement_id: str | None
    line_amount: Decimal
    gst_rate: int
    master_gst_rate: int
    line_gst: Decimal

    @property
    def quantity_short(self) -> bool:
        return self.received_qty is not None and self.total_invoiced_qty_for_po_line > self.received_qty

    @property
    def price_variance(self) -> bool:
        expected = self.reference_unit_price
        return expected is not None and abs(self.invoice_unit_price - expected) > expected * PRICE_TOLERANCE

    @property
    def gst_rate_mismatch(self) -> bool:
        return self.gst_rate != self.master_gst_rate


@dataclass(frozen=True)
class Evidence:
    invoice_id: str
    vendor_id: str
    vendor_status: str
    days_since_bank_change: int | None
    duplicate_invoice_ids: tuple[str, ...]
    prior_payment_ids: tuple[str, ...]
    po_id: str | None
    po_exists: bool
    grn_ids: tuple[str, ...]
    subtotal: Decimal
    gst_amount: Decimal
    total: Decimal
    lines: tuple[Line, ...]

    @property
    def summed_line_gst(self) -> Decimal:
        return sum((line.line_gst for line in self.lines), Decimal(0))

    @property
    def gst_total_mismatch(self) -> bool:
        return abs(self.gst_amount - self.summed_line_gst) > 1

    def reasons(self) -> list[str]:
        flags = {
            "DUPLICATE": bool(self.duplicate_invoice_ids or self.prior_payment_ids),
            "VENDOR_BLOCKED": self.vendor_status == "blocked",
            "BANK_CHANGE_RISK": (
                self.days_since_bank_change is not None
                and 1 <= self.days_since_bank_change <= 30
                and self.total > APPROVAL_LIMIT
            ),
            "UNKNOWN_PO": not self.po_exists,
            "MISSING_GRN": self.po_exists and not self.grn_ids,
            "QTY_SHORT": any(line.quantity_short for line in self.lines),
            "PRICE_VARIANCE": any(line.price_variance for line in self.lines),
            "GST_MISMATCH": self.gst_total_mismatch or any(line.gst_rate_mismatch for line in self.lines),
        }
        return [reason for reason in PRECEDENCE if flags.get(reason)] or ["CLEAN_MATCH"]

    def citations(self) -> list[str]:
        ids = [self.invoice_id, self.vendor_id, self.po_id, *self.grn_ids,
               *self.duplicate_invoice_ids, *self.prior_payment_ids]
        for line in self.lines:
            ids.extend((line.line_id, line.agreement_id))
        return list(dict.fromkeys(value for value in ids if value is not None))

    def model_data(self) -> dict:
        return asdict(self)


def duplicate_ids(db: sqlite3.Connection, invoice: sqlite3.Row, total: Decimal,
                  invoice_date: date) -> tuple[str, ...]:
    def normalize(number: str) -> str:
        return re.sub(r"[\s/\-]", "", number).casefold()

    candidates = db.execute("""SELECT invoice_id, vendor_invoice_no, invoice_date, total
        FROM invoices WHERE vendor_id = ? AND invoice_id <> ? ORDER BY invoice_id
        """, (invoice["vendor_id"], invoice["invoice_id"]))
    return tuple(record_id(row["invoice_id"]) for row in candidates
                 if amount(row["total"]) == total and (
                     normalize(row["vendor_invoice_no"]) == normalize(invoice["vendor_invoice_no"])
                     or abs((date.fromisoformat(row["invoice_date"]) - invoice_date).days) <= 7))


def match_lines(db: sqlite3.Connection, invoice_id: str, po_id: str | None, po_exists: bool,
                grn_ids: tuple[str, ...], revisions: dict[str, Revision]) -> tuple[Line, ...]:
    rows = db.execute("""SELECT i.line_id, i.po_line_no, i.item_code, i.qty, i.unit_price,
        i.line_amount, i.gst_rate, i.gst_amount, m.gst_rate AS master_rate
        FROM invoice_lines i LEFT JOIN items m ON m.item_code = i.item_code
        WHERE i.invoice_id = ? ORDER BY i.line_no""", (invoice_id,)).fetchall()
    if not rows or len({row["line_id"] for row in rows}) != len(rows):
        raise DeskError("Missing or ambiguous invoice lines")

    po_lines = {}
    received = Counter()
    required = Counter()
    if po_exists:
        for row in db.execute("SELECT line_no, item_code, unit_price FROM po_lines WHERE po_id = ?", (po_id,)):
            line_no = units(row["line_no"])
            if line_no in po_lines:
                raise DeskError("Ambiguous PO line")
            po_lines[line_no] = (record_id(row["item_code"]), amount(row["unit_price"]))
        for grn_id in grn_ids:
            grn_lines = db.execute("SELECT po_line_no, item_code, qty_received FROM grn_lines WHERE grn_id = ?",
                                   (grn_id,)).fetchall()
            if not grn_lines:
                raise DeskError("Receipt has no lines")
            for row in grn_lines:
                line_no = units(row["po_line_no"])
                if line_no not in po_lines or po_lines[line_no][0] != row["item_code"]:
                    raise DeskError("Receipt line does not match its PO line")
                received[line_no] += units(row["qty_received"])
    for row in rows:
        required[row["po_line_no"]] += units(row["qty"])

    lines = []
    for row in rows:
        line_id = record_id(row["line_id"])
        item = record_id(row["item_code"])
        line_no = units(row["po_line_no"])
        qty = units(row["qty"])
        unit_price = amount(row["unit_price"])
        line_amount = amount(row["line_amount"])
        gst_rate = units(row["gst_rate"])
        if po_exists and (line_no not in po_lines or po_lines[line_no][0] != item):
            raise DeskError("Invoice line does not match its PO line")
        revision = revisions.get(item) if po_exists else None
        reference = revision.price if revision else po_lines.get(line_no, (None, None))[1]
        calculated_amount = (unit_price * qty).quantize(CENT, rounding=ROUND_HALF_UP)
        if calculated_amount != line_amount or qty == 0:
            raise DeskError("Invoice line arithmetic is inconsistent")
        lines.append(Line(
            line_id, item, line_no, qty, required[line_no], received[line_no] if grn_ids else None,
            unit_price, reference, revision.agreement_id if revision else None, line_amount,
            gst_rate, units(row["master_rate"]), amount(row["gst_amount"]),
        ))
    return tuple(lines)


def read_evidence(root: Path, invoice_id: str) -> Evidence:
    """Look up one invoice and its AP evidence in a single read-only snapshot."""
    invoice_id = record_id(invoice_id)
    uri = (root / "data" / "ap.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        invoice = one(db, "SELECT * FROM invoices WHERE invoice_id = ?", invoice_id)
        if invoice is None:
            raise DeskError("Invoice does not exist")
        vendor_id = record_id(invoice["vendor_id"])
        vendor = one(db, "SELECT status, bank_account_changed_on FROM vendors WHERE vendor_id = ?", vendor_id)
        if vendor is None or vendor["status"] not in ("active", "blocked"):
            raise DeskError("Missing or invalid vendor status")
        invoice_date = date.fromisoformat(invoice["invoice_date"])
        changed_on = vendor["bank_account_changed_on"]
        bank_age = (invoice_date - date.fromisoformat(changed_on)).days if changed_on else None
        po_id = record_id(invoice["po_id"]) if invoice["po_id"] else None
        po = one(db, "SELECT vendor_id, currency FROM purchase_orders WHERE po_id = ?", po_id) if po_id else None
        if po is not None and (po["vendor_id"] != vendor_id or po["currency"] != "INR"):
            raise DeskError("PO vendor or currency does not match")
        grn_ids = tuple(record_id(row["grn_id"]) for row in db.execute(
            "SELECT grn_id FROM goods_receipts WHERE po_id = ? ORDER BY grn_id", (po_id,)
        )) if po is not None else ()
        if len(set(grn_ids)) != len(grn_ids):
            raise DeskError("Ambiguous goods receipt ID")
        revisions = signed_revisions(root, vendor_id, invoice_date)
        lines = match_lines(db, invoice_id, po_id, po is not None, grn_ids, revisions)
        subtotal, gst, total = (amount(invoice[field]) for field in ("subtotal", "gst_amount", "total"))
        if subtotal != sum(line.line_amount for line in lines) or total != subtotal + gst:
            raise DeskError("Invoice header arithmetic is inconsistent")
        duplicates = duplicate_ids(db, invoice, total, invoice_date)
        payment_ids = tuple(record_id(row["payment_id"]) for row in db.execute(
            "SELECT payment_id FROM payments WHERE invoice_id = ? AND lower(status) = 'paid' ORDER BY payment_id",
            (invoice_id,),
        ))
        return Evidence(invoice_id, vendor_id, vendor["status"], bank_age, duplicates, payment_ids,
                        po_id, po is not None, grn_ids, subtotal, gst, total, lines)
