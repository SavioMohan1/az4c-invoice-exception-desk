"""Offline workflow and AP boundary regressions using simulated HTTP responses."""

import argparse
import io
import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError

from app import __main__ as cli
from app.agents import Gemini, Groq, SubQ
from app.approvals import project_text
from app.drafts import hold_draft
from app.evidence import DeskError, duplicate_ids, read_evidence, signed_revisions

PACK = cli.DATA_DIR.resolve()


class Reply(io.StringIO):
    status = 200


class SimulatedTransport:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def open(self, request, timeout):
        body = json.loads(request.data)
        self.calls.append(body)
        answer = next(self.replies)
        if isinstance(answer, int):
            raise HTTPError(request.full_url, answer, "", {"Retry-After": "2"} if answer == 429 else {}, None)
        content = json.dumps(answer)
        if "messages" in body:
            return Reply(json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": content}}]}))
        return Reply(json.dumps({"candidates": [
            {"finishReason": "STOP", "content": {"parts": [{"text": content}]}}
        ]}))


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        scratch = cli.OUT_DIR / "regression"
        scratch.mkdir(parents=True, exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=scratch))
        self.root = Path(folder).resolve()
        self.out = self.root / "out"
        self.erp = self.root / "mock_system"
        self.enterContext(patch.multiple(cli, DATA_DIR=PACK, ERP_DIR=self.erp, OUT_DIR=self.out))
        self.parse_args = argparse.Namespace
        self.enterContext(patch("sys.stdout", new_callable=io.StringIO))

    def model(self, *replies, adapter=Gemini):
        transport = SimulatedTransport(replies)

        def client(trace):
            # Bypass credential initialization. All HTTP requests terminate at the local test double.
            model = adapter.__new__(adapter)
            model.model = "test-model"
            model.endpoint = "https://example.invalid/fixture"
            model.trace = trace
            model.opener = transport
            model.auth_headers = lambda: {}
            return model

        self.enterContext(patch.object(cli, "model_client", side_effect=client))
        return transport

    def run_sample(self, case="UC1-S02", *, output="result.json", auto=False):
        args = self.parse_args(case=PACK / "samples" / f"{case}.json", out=self.out / output, auto_approve=auto)
        cli.cmd_run(args)
        return self.result(output)

    def result(self, output="result.json"):
        return json.loads((self.out / output).read_text(encoding="utf-8"))

    def action(self, result, action, reason=None):
        cli.cmd_approve(self.parse_args(run_id=result["run_id"], action=action, reason=reason,
                                        revision=result["revision"]))
        return self.result()

    def no_erp(self):
        self.assertFalse((self.erp / "erp_payment_status.jsonl").exists())
        self.assertFalse((self.erp / "outbox").exists())

    def ledger(self):
        return [json.loads(s) for s in (self.erp / "erp_payment_status.jsonl").read_text(encoding="utf-8").splitlines()]

    def events(self):
        with closing(sqlite3.connect(self.erp / "approvals.sqlite")) as db:
            rows = db.execute("SELECT event, details FROM events ORDER BY seq").fetchall()
            return [(name, json.loads(details)) for name, details in rows]

    def hold_model(self, count=1, **kwargs):
        return self.model(*([{"route": "matched_goods"}, {"reason_code": "QTY_SHORT",
                                                          "citation": "INV-20041-L2"}] * count), **kwargs)

    def test_pending_approval_resumes_with_new_store_and_creates_hold_draft_once(self):
        transport = self.hold_model(adapter=SubQ)
        initial = self.run_sample()
        run_id = initial["run_id"]
        self.assertEqual(initial["lifecycle"], "pending_review")
        self.no_erp()
        (self.out / "result.json").unlink()
        cli.cmd_resume(self.parse_args(run_id=run_id))
        self.assertEqual(self.result(), initial)
        approved = self.action(initial, "approve")
        retry = self.action(approved, "approve")
        self.assertEqual(retry, approved)
        self.assertEqual(approved["run_id"], run_id)
        self.assertEqual(approved["lifecycle"], "approved")
        self.assertTrue(approved["needs_human"])
        self.assertEqual(len(self.ledger()), 1)
        draft = (self.erp / "outbox" / "INV-20041.md").read_text(encoding="utf-8")
        self.assertIn("INV-20041-L2", draft)
        self.assertIn("Expected at most", draft)
        self.assertIn("Observed", draft)
        self.assertIn("proof of delivery", draft)
        self.assertIn("AP-POL §3.2", draft)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual([name for name, _ in self.events()], ["policy_reviewed", "pending_review", "approved"])

    def test_reject_is_final_and_idempotent(self):
        self.hold_model()
        pending = self.run_sample()
        rejected = self.action(pending, "reject", "Return to receiving")
        self.assertEqual(rejected["lifecycle"], "rejected")
        self.assertEqual(self.action(rejected, "reject"), rejected)
        self.assertEqual(self.run_sample(auto=True), rejected)
        with self.assertRaises(DeskError):
            self.action(rejected, "approve")
        self.no_erp()

    def test_change_logs_reason_rereviews_and_requires_another_approval(self):
        self.hold_model(2)
        original = self.run_sample()
        with self.assertRaisesRegex(DeskError, "requires a reason"):
            self.action(original, "change")
        changed = self.action(original, "change", "Check Stores posting")
        self.assertEqual(changed["lifecycle"], "changes_requested")
        with self.assertRaises(DeskError):
            self.action(changed, "approve")
        cli.cmd_resume(self.parse_args(run_id=original["run_id"]))
        revision = self.result()
        self.assertEqual(revision["revision"], 2)
        self.assertEqual(revision["run_id"], original["run_id"])
        self.assertNotEqual(revision["trace_id"], original["trace_id"])
        self.assertEqual(revision["reason_code"], "QTY_SHORT")
        self.assertEqual(revision["lifecycle"], "pending_review")
        self.no_erp()
        with self.assertRaisesRegex(DeskError, "revision changed"):
            self.action(original, "approve")
        self.assertEqual(self.action(revision, "approve")["lifecycle"], "approved")
        self.assertIn(("changes_requested", {"source": "manual", "reason": "Check Stores posting",
                                              "revision": 1, "erp_status": "awaiting_review"}), self.events())

    def test_stale_evidence_refuses_payment(self):
        self.model({"route": "matched_goods"}, {"reason_code": "CLEAN_MATCH", "citation": "PO-7583"})
        initial = self.run_custom("UC1-C23")
        evidence = read_evidence(PACK, "INV-23217")
        with patch.object(cli, "read_evidence", return_value=replace(evidence, grn_ids=())):
            with self.assertRaisesRegex(DeskError, "Evidence changed"):
                self.action(initial, "approve")
        self.assertEqual(self.result(), initial)
        self.no_erp()

    def run_custom(self, case, auto=False):
        source = PACK / "code" / "tests" / "cases" / f"{case}.json"
        cli.cmd_run(self.parse_args(case=source, out=self.out / "result.json", auto_approve=auto))
        return self.result()

    def test_clean_payment_over_threshold_auto_approves_with_audit(self):
        self.model({"route": "matched_goods"}, {"reason_code": "CLEAN_MATCH", "citation": "PO-7583"})
        approved = self.run_custom("UC1-C23", auto=True)
        self.assertTrue(approved["needs_human"])
        self.assertEqual(approved["lifecycle"], "approved")
        self.assertEqual([name for name, _ in self.events()], ["policy_reviewed", "pending_review", "approved"])
        self.assertEqual(self.events()[-1][1]["source"], "auto")
        self.assertEqual(self.ledger()[0]["status"], "pay")
        self.assertFalse((self.erp / "outbox").exists())

    def test_clean_auto_release_preserves_prior_ledger_and_deduplicates(self):
        transport = self.model(*([{"route": "matched_goods"}, {"reason_code": "CLEAN_MATCH",
                                                              "citation": "PO-7855"}] * 2))
        self.erp.mkdir()
        path = self.erp / "erp_payment_status.jsonl"
        prior = {"invoice_id": "INV-OTHER", "status": "pay", "reason": "CLEAN_MATCH", "time": "2026-01-01"}
        path.write_text(json.dumps(prior) + "\n", encoding="utf-8")
        first = self.run_sample("UC1-S01")
        self.assertEqual(first["lifecycle"], "finalized")
        self.assertEqual(self.run_sample("UC1-S01"), first)
        self.assertEqual(len(transport.calls), 2)
        other = self.run_sample("UC1-S01", output="another.json")
        self.assertEqual(other["erp_status"], "already_recorded")
        self.assertEqual(len(self.ledger()), 2)
        self.assertEqual(self.ledger()[0], prior)

    def test_approved_escalation_creates_erp_without_draft(self):
        self.model({"route": "matched_goods"}, {"reason_code": "UNKNOWN_PO", "citation": "PO-6915"}, adapter=Groq)
        result = self.run_custom("UC1-C09", auto=True)
        self.assertEqual(result["lifecycle"], "approved")
        self.assertEqual(self.ledger()[0]["status"], "escalate")
        self.assertFalse((self.erp / "outbox").exists())

    def test_projection_retry_recovers_committed_hold_after_ledger_export(self):
        self.hold_model()
        initial = self.run_sample()

        def fail_outbox(path, value):
            if path.suffix == ".md":
                raise OSError("simulated interrupted outbox write")
            project_text(path, value)

        with patch("app.approvals.project_text", side_effect=fail_outbox):
            with self.assertRaisesRegex(DeskError, "is saved"):
                self.action(initial, "approve")
        self.assertEqual(self.result(), initial)
        self.assertEqual(len(self.ledger()), 1)
        cli.cmd_resume(self.parse_args(run_id=initial["run_id"]))
        self.assertEqual(self.result()["lifecycle"], "approved")
        self.assertTrue((self.erp / "outbox" / "INV-20041.md").is_file())
        self.assertEqual(len(self.ledger()), 1)

    def test_concurrent_approvals_and_retry_share_one_ledger_entry(self):
        self.hold_model(2)
        one = self.run_sample()
        two = self.run_sample(output="second.json")

        def approve(run):
            return cli.approve_run(cli.approval_store(), run["run_id"], "approve")

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(approve, (one, two, one, two)))
        self.assertCountEqual([r["erp_status"] for r in results],
                              ["recorded", "recorded", "already_recorded", "already_recorded"])
        self.assertEqual(len(self.ledger()), 1)
        self.assertEqual(len(list((self.erp / "outbox").glob("*.md"))), 1)

    def test_concurrent_rejection_and_approval_have_only_one_winner(self):
        self.hold_model()
        initial = self.run_sample()

        def review_action(action):
            try:
                return cli.approve_run(cli.approval_store(), initial["run_id"], action)["lifecycle"]
            except DeskError:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            states = list(pool.map(review_action, ("approve", "reject")))
        self.assertEqual(states.count("conflict"), 1)
        if self.result()["lifecycle"] == "approved":
            self.assertIn("approved", states)
            self.assertEqual(len(self.ledger()), 1)
        else:
            self.assertIn("rejected", states)
            self.no_erp()

    def test_exact_approval_threshold_for_clean_payment(self):
        self.model({"route": "matched_goods"}, {"reason_code": "CLEAN_MATCH", "citation": "PO-7855"})
        evidence = read_evidence(PACK, "INV-21834")
        with patch.object(cli, "read_evidence", return_value=replace(evidence, total=Decimal("500000.00"))):
            result = self.run_sample("UC1-S01")
        self.assertFalse(result["needs_human"])
        self.assertEqual(result["lifecycle"], "finalized")

    def test_rate_limit_and_disagreement_retry_with_bounded_backoff(self):
        transport = self.model(429, {"route": "vendor_risk"}, {"route": "matched_goods"},
                               {"reason_code": "QTY_SHORT", "citation": "INV-20041-L2"})
        with patch("app.agents.sleep") as sleep:
            result = self.run_sample()
        self.assertEqual(result["lifecycle"], "pending_review")
        sleep.assert_called_once_with(2)
        self.assertEqual(len(transport.calls), 4)
        self.no_erp()

    def test_provider_exhaustion_leaves_no_live_state(self):
        transport = self.model(503, 503, 503)
        with patch("app.agents.sleep") as sleep, self.assertRaisesRegex(DeskError, "HTTP 503"):
            self.run_sample()
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2])
        self.assertEqual(len(transport.calls), 3)
        self.assertFalse(self.erp.exists())

    def test_eval_never_creates_approval_state_or_erp(self):
        self.hold_model()
        folder = self.root / "cases"
        expected = folder / "expected"
        expected.mkdir(parents=True)
        for source, target in [(PACK / "samples", folder), (PACK / "samples" / "expected", expected)]:
            (target / "UC1-S02.json").write_bytes((source / "UC1-S02.json").read_bytes())
        cli.cmd_eval(self.parse_args(cases=folder, jobs=1))
        payload = json.loads((self.out / "eval" / "UC1-S02.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["lifecycle"], "evaluation")
        self.assertFalse(self.erp.exists())
        self.assertNotIn("run_id", payload)


class PolicyBoundaries(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = read_evidence(PACK, "INV-21834")
        line = replace(base.lines[0], reference_unit_price=Decimal("100.00"), invoice_unit_price=Decimal("100.00"),
                       qty=1, total_invoiced_qty_for_po_line=1, received_qty=1, line_gst=Decimal("18.00"))
        cls.evidence = replace(base, lines=(line,), subtotal=Decimal("100"), gst_amount=Decimal("18"),
                               total=Decimal("118"), days_since_bank_change=31)

    def test_price_tolerance_both_sides_and_quantity_without_tolerance(self):
        line = self.evidence.lines[0]
        for value, expected in [("98.00", "CLEAN_MATCH"), ("102.00", "CLEAN_MATCH"),
                                ("97.99", "PRICE_VARIANCE"), ("102.01", "PRICE_VARIANCE")]:
            with self.subTest(value=value):
                changed = replace(line, invoice_unit_price=Decimal(value))
                self.assertEqual(replace(self.evidence, lines=(changed,)).reasons(), [expected])
        split = replace(line, total_invoiced_qty_for_po_line=2)
        self.assertEqual(replace(self.evidence, gst_amount=Decimal("36"),
                                 lines=(split, replace(split, line_id="SYNTHETIC"))).reasons(),
                         ["QTY_SHORT"])

    def test_gst_header_boundary_and_bank_amount_window(self):
        for value, reason in [("17.00", "CLEAN_MATCH"), ("19.00", "CLEAN_MATCH"),
                              ("16.99", "GST_MISMATCH"), ("19.01", "GST_MISMATCH")]:
            self.assertEqual(replace(self.evidence, gst_amount=Decimal(value)).reasons(), [reason])
        for age, total, reason in [
            (30, "500000.01", "BANK_CHANGE_RISK"), (31, "500000.01", "CLEAN_MATCH"),
            (1, "500000.01", "BANK_CHANGE_RISK"), (0, "500000.01", "CLEAN_MATCH"),
            (30, "500000.00", "CLEAN_MATCH"), (-1, "500000.01", "CLEAN_MATCH"),
        ]:
            self.assertEqual(replace(self.evidence, days_since_bank_change=age, total=Decimal(total)).reasons(),
                             [reason])

    def test_duplicate_seven_day_window_independent_of_number(self):
        records = [
            ("NEW", "V-1", "A-0001", "2026-09-20", 500),
            ("WITHIN", "V-1", "B999", "2026-09-13", 500),
            ("OUTSIDE", "V-1", "C999", "2026-09-12", 500),
            ("NORMALIZED", "V-1", "a /0001", "2026-06-01", 500),
            ("OTHER_VENDOR", "V-2", "A-0001", "2026-09-20", 500),
            ("OTHER_TOTAL", "V-1", "A-0001", "2026-09-20", 500.01),
        ]
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE invoices (invoice_id TEXT, vendor_id TEXT, vendor_invoice_no TEXT,
                       invoice_date TEXT, total NUMERIC)""")
            db.executemany("INSERT INTO invoices VALUES (?, ?, ?, ?, ?)", records)
            invoice = db.execute("SELECT * FROM invoices WHERE invoice_id = 'NEW'").fetchone()
            matching = duplicate_ids(db, invoice, Decimal("500"), date(2026, 9, 20))
        self.assertEqual(matching, ("NORMALIZED", "WITHIN"))

    def test_signed_agreement_starts_on_its_effective_day(self):
        self.assertEqual(signed_revisions(PACK, "V-1001", date(2026, 9, 14)), {})
        revision = signed_revisions(PACK, "V-1001", date(2026, 9, 15))["IT-2017"]
        self.assertEqual((revision.agreement_id, revision.price), ("AGR-3107", Decimal("627.89")))

    def test_drafts_include_specific_facts_for_each_hold_type(self):
        examples = [
            ("INV-24150", "INV-24150-L1", "No goods receipt", "proof of delivery", "§6.1"),
            ("INV-28432", "INV-28432-L1", "411.23", "423.57", "§3.3"),
            ("INV-22858", "INV-22858-L2", "18% GST", "Observed 12%", "§3.5"),
            ("INV-28673", "INV-28673-L1", "at most 8 units", "Observed 11 units", "§3.2"),
        ]
        for invoice, *terms in examples:
            with self.subTest(invoice=invoice):
                evidence = read_evidence(PACK, invoice)
                draft = hold_draft(evidence, evidence.reasons())
                for term in terms:
                    self.assertIn(term, draft)


if __name__ == "__main__":
    unittest.main()
