"""Invoice Exception Desk CLI. Run from code/ with python -m app."""
import argparse
import json
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

from .agents import Trace, model_client, review
from .approvals import ApprovalStore, fingerprint, write_json
from .drafts import hold_draft
from .evidence import APPROVAL_LIMIT, POLICY_SECTIONS, DeskError, Evidence, amount, read_evidence, record_id

CODE_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = CODE_DIR.parent
ENV_SETTINGS = {
    "DATA_DIR", "INVOICE_MODEL_PROVIDER", "GEMINI_MODEL", "GROQ_MODEL",
    "GEMINI_API_KEY", "GEMINI_BASE_URL", "GROQ_API_KEY", "GROQ_BASE_URL",
    "SUBQ_API_KEY", "SUBQ_BASE_URL",
}


def load_env_file(path: Path) -> None:
    """Load KEY=value lines from code/.env. Variables already set take priority."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            key = key.strip()
            if key in ENV_SETTINGS:
                os.environ.setdefault(key, value.strip())


load_env_file(CODE_DIR / ".env")

DATA_DIR = Path(os.environ.get("DATA_DIR", REPO_DIR))
OUT_DIR = CODE_DIR / "out"
ERP_DIR = CODE_DIR / "mock_system"
ESCALATIONS = {"DUPLICATE", "VENDOR_BLOCKED", "BANK_CHANGE_RISK", "UNKNOWN_PO"}


def review_case(case: dict, data_dir: Path) -> tuple[Evidence, dict, str | None]:
    trace_id = uuid4().hex
    trace = Trace(OUT_DIR / "traces" / f"{trace_id}.jsonl")
    trace.log("run_started", trace_id=trace_id)
    try:
        case_id = record_id(case["case_id"])
        invoice_id = record_id(case["input"]["invoice_id"])
        evidence = read_evidence(data_dir, invoice_id)
        reason, *other_reasons = evidence.reasons()
        trace.log("evidence_loaded", case_id=case_id, invoice_id=invoice_id,
                  line_count=len(evidence.lines), po_id=evidence.po_id, grn_ids=evidence.grn_ids)
        lead_citation = review(model_client(trace), evidence, reason)
        if reason == "CLEAN_MATCH":
            decision = "pay"
        else:
            decision = "escalate" if reason in ESCALATIONS else "hold"
        needs_human = decision != "pay" or evidence.total > APPROVAL_LIMIT
        citations = [lead_citation, *evidence.citations(),
                     *(f"AP-POL §{POLICY_SECTIONS[code]}" for code in (reason, *other_reasons))]
        if any(line.agreement_id for line in evidence.lines):
            citations.append("AP-POL §3.4")
        if other_reasons:
            citations.append("AP-POL §7.1")
        if needs_human:
            citations.append("AP-POL §8.2" if decision == "pay" else "AP-POL §8.1")
        result = {
            "case_id": case_id,
            "decision": decision,
            "reason_code": reason,
            "amount": float(evidence.total),
            "citations": list(dict.fromkeys(citations)),
            "needs_human": needs_human,
            "trace_id": trace_id,
            "other_reasons": other_reasons,
        }
        draft = None
        if decision == "hold":
            result["citations"].append("AP-POL §9.1")
            draft = hold_draft(evidence, [reason, *other_reasons])
        trace.log("decision", decision=decision, reason_code=reason, needs_human=needs_human)
        return evidence, result, draft
    except (DeskError, OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        trace.log("run_failed", error_type=type(exc).__name__)
        message = str(exc) if isinstance(exc, DeskError) else "Could not read or validate evidence, or write outputs"
        raise DeskError(f"{message} (trace {trace_id})") from None


def score_fields(result: dict, expected: dict) -> dict[str, bool]:
    target = expected["amount"]
    try:
        amount_passed = (result["amount"] is None if target is None else
                         abs(amount(result["amount"]) - Decimal(str(target["value"])))
                         <= Decimal(str(target["tolerance"])))
    except (DeskError, InvalidOperation):
        amount_passed = False
    reasons = expected["reason_code"]
    if isinstance(reasons, str):
        reasons = [reasons]
    return {
        "decision": result["decision"] == expected["decision"],
        "reason_code": result["reason_code"] in reasons,
        "amount": amount_passed,
        "must_cite": set(expected["must_cite"]).issubset(result["citations"]),
        "needs_human": result["needs_human"] is expected["needs_human"],
    }


def approval_store() -> ApprovalStore:
    return ApprovalStore(ERP_DIR, OUT_DIR)


def project_run(store: ApprovalStore, run_id: str) -> dict:
    try:
        return store.project(run_id)
    except (OSError, sqlite3.Error, DeskError):
        raise DeskError(f"Run {run_id} is saved. Retry its exports with python -m app resume {run_id}") from None


def approve_run(store: ApprovalStore, run_id: str, action: str, *, note=None,
                source="manual", revision=None) -> dict:
    row, result = store.read(run_id)
    if revision is not None and revision != result["revision"]:
        raise DeskError("The run revision changed. Inspect the current result before acting")
    checked_evidence = None
    if action == "approve" and result["lifecycle"] == "pending_review":
        checked_evidence = fingerprint(read_evidence(Path(row["data_dir"]), row["invoice_id"]))
    store.act(run_id, action, reason=note, source=source, checked_evidence=checked_evidence,
              checked_trace=result["trace_id"])
    return project_run(store, run_id)


def show_result(result: dict) -> None:
    print(f"{result['run_id']} {result['lifecycle']} (revision {result['revision']}) "
          f"{result['case_id']} {result['decision']} {result['reason_code']}")


def cmd_run(args) -> None:
    out = Path(args.out).resolve()
    if not out.is_relative_to(OUT_DIR) or out.suffix != ".json" or out.is_relative_to(OUT_DIR / "traces"):
        raise DeskError("Choose a result JSON path under code/out outside the traces directory")
    case = json.loads(Path(args.case).read_text(encoding="utf-8"))
    store = approval_store()
    data_dir = DATA_DIR.resolve()
    output = Path(os.path.normcase(out.relative_to(OUT_DIR))).as_posix()
    result = store.find(data_dir, output, record_id(case["input"]["invoice_id"]), record_id(case["case_id"]))
    if result is None:
        evidence, review, draft = review_case(case, data_dir)
        result = store.create(data_dir, output, evidence, review, draft)
    run_id = result["run_id"]
    if args.auto_approve and result["lifecycle"] == "pending_review":
        try:
            result = approve_run(store, run_id, "approve", source="auto", revision=result["revision"])
        except (DeskError, OSError, ValueError, sqlite3.Error) as exc:
            if isinstance(exc, DeskError):
                raise DeskError(f"Auto-approval interrupted for run {run_id}. {exc}") from None
            raise DeskError(f"Auto-approval interrupted for run {run_id}. Use resume to inspect it") from None
    else:
        result = project_run(store, run_id)
    show_result(result)


def evaluate_one(expected_dir: Path, case_file: Path) -> dict:
    case = json.loads(case_file.read_text(encoding="utf-8"))
    expected = json.loads((expected_dir / case_file.name).read_text(encoding="utf-8"))
    if case["case_id"] != expected["case_id"]:
        raise DeskError("Input and expected case IDs differ")
    try:
        _, result, _ = review_case(case, DATA_DIR)
        result.update(lifecycle="evaluation", erp_status="not_recorded")
        write_json(OUT_DIR / "eval" / case_file.name, result)
        fields = score_fields(result, expected)
    except DeskError as exc:
        return {"case_id": case["case_id"], "score": 0.0, "fields": {}, "error": str(exc)}
    return {"case_id": case["case_id"], "score": sum(fields.values()) / len(fields),
            "fields": fields, "trace_id": result["trace_id"]}


def cmd_eval(args) -> None:
    cases_dir = Path(args.cases).resolve()
    expected_dir = cases_dir / "expected"
    if not expected_dir.is_dir():
        expected_dir = cases_dir.parent / "expected"
    case_files = sorted(cases_dir.glob("*.json"))
    if not case_files:
        raise DeskError("No JSON cases found")
    evaluate = partial(evaluate_one, expected_dir)
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        per_case = []
        for row in pool.map(evaluate, case_files):
            per_case.append(row)
            if "error" in row:
                print(f"{row['case_id']}: {row['error']}", file=sys.stderr)
            print(f"{row['case_id']}  {row['score']:.2f}", flush=True)
    total = round(100 * sum(c["score"] for c in per_case) / len(per_case), 1)
    print(f"Score: {total}% over {len(per_case)} cases")
    report_path = CODE_DIR / "tests" / "score.json" if cases_dir == CODE_DIR / "tests" / "cases" else OUT_DIR / "score.json"
    write_json(report_path, {"cases": len(per_case), "score": total,
                             "provider": os.environ.get("INVOICE_MODEL_PROVIDER") or "gemini", "per_case": per_case})


def cmd_approve(args) -> None:
    note = args.reason.strip() if args.reason else None
    if note and (len(note) > 500 or any(not char.isprintable() for char in note)):
        raise DeskError("Approval reason must be printable and at most 500 characters")
    show_result(approve_run(approval_store(), record_id(args.run_id), args.action,
                            note=note, revision=args.revision))


def cmd_resume(args) -> None:
    store = approval_store()
    run_id = record_id(args.run_id)
    row, previous = store.read(run_id)
    if previous["lifecycle"] == "changes_requested":
        case = {"case_id": previous["case_id"], "input": {"invoice_id": row["invoice_id"]}}
        evidence, review, draft = review_case(case, Path(row["data_dir"]))
        store.revise(run_id, previous["trace_id"], evidence, review, draft)
    show_result(project_run(store, run_id))


def cmd_score(args) -> None:
    result = json.loads(Path(args.result).read_text(encoding="utf-8"))
    expected = json.loads(Path(args.expected).read_text(encoding="utf-8"))
    if result["case_id"] != expected["case_id"]:
        raise DeskError("Result and expected case IDs differ")
    fields = score_fields(result, expected)
    for field, passed in fields.items():
        print(f"{field}: {'PASS' if passed else 'FAIL'}")
    print(f"{result['case_id']}: {sum(fields.values())}/{len(fields)}")
    if not all(fields.values()):
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app", description="UC1: Invoice exception desk")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="run one case end to end and write the result")
    p.add_argument("--case", required=True, help="case JSON file")
    p.add_argument("--out", required=True, help="where to write the result JSON")
    p.add_argument("--auto-approve", action="store_true", help="explicitly approve the policy result for a local run")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("eval", help="run every case in a folder and print the score")
    p.add_argument("--cases", required=True, help="folder of case JSON files")
    p.add_argument("--jobs", type=int, choices=range(1, 5), default=1,
                   help="concurrent cases, default 1")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("approve", help="record the AP manager review action")
    p.add_argument("run_id")
    p.add_argument("--action", required=True, choices=["approve", "reject", "change"])
    p.add_argument("--reason", help="approval note, required for change")
    p.add_argument("--revision", type=int, help="apply the action only to this reviewed revision")
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("resume", help="refresh a change request or retry saved output exports")
    p.add_argument("run_id")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("score", help="score an existing result against one expected JSON file")
    p.add_argument("--result", required=True)
    p.add_argument("--expected", required=True)
    p.set_defaults(func=cmd_score)

    args = parser.parse_args()
    try:
        args.func(args)
    except (DeskError, OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        print(str(exc) if isinstance(exc, DeskError) else "Could not read, validate or write the requested JSON",
              file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
