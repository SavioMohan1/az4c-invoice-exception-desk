"""Durable approval state and recoverable mock ERP projections."""

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from .evidence import DeskError, Evidence, record_id


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def fingerprint(evidence: Evidence) -> str:
    return hashlib.sha256(json.dumps(evidence.model_data(), default=str, sort_keys=True).encode()).hexdigest()


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        pending = Path(temp.name)
        try:
            temp.write(text)
            temp.close()
            pending.replace(path)
        finally:
            temp.close()
            pending.unlink(missing_ok=True)


def write_json(path: Path, value: dict) -> None:
    write_atomic(path, json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n")


def project_text(path: Path, value: str) -> None:
    if path.is_symlink():
        raise DeskError("Projection destination cannot be a symbolic link")
    if not path.exists() or path.read_text(encoding="utf-8") != value:
        write_atomic(path, value)


class ApprovalStore:
    def __init__(self, erp: Path, out: Path):
        self.erp = erp
        self.out = out
        self.ledger = erp / "erp_payment_status.jsonl"

    @contextmanager
    def transaction(self):
        self.erp.mkdir(parents=True, exist_ok=True)
        database = self.erp / "approvals.sqlite"
        if database.is_symlink() or self.erp.resolve() != self.erp or self.out.resolve() != self.out:
            raise DeskError("Approval directories must be local paths inside code")
        with closing(sqlite3.connect(database, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, invoice_id TEXT NOT NULL, data_dir TEXT NOT NULL,
                output TEXT NOT NULL UNIQUE, evidence_hash TEXT NOT NULL, draft TEXT,
                result TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL, time TEXT NOT NULL,
                event TEXT NOT NULL, details TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS ledger (
                seq INTEGER PRIMARY KEY, invoice_id TEXT NOT NULL, entry TEXT NOT NULL, draft TEXT
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS invoice_ledger ON ledger(invoice_id)")
            db.execute("CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY)")
            if db.execute("INSERT OR IGNORE INTO metadata VALUES ('imported')").rowcount:
                if self.ledger.exists():
                    for line in self.ledger.read_text(encoding="utf-8").splitlines():
                        if line.strip():
                            entry = json.loads(line)
                            db.execute("INSERT INTO ledger(invoice_id, entry) VALUES (?, ?)",
                                       (record_id(entry["invoice_id"]), line))
            yield db

    @staticmethod
    def _event(db, run_id, event, **details):
        db.execute("INSERT INTO events(run_id, time, event, details) VALUES (?, ?, ?, ?)",
                   (run_id, datetime.now(UTC).isoformat(), event, encode(details)))

    @staticmethod
    def _load(db, run_id):
        row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise DeskError("Unknown run ID")
        return row, json.loads(row["result"])

    def read(self, run_id):
        with self.transaction() as db:
            return self._load(db, run_id)

    @staticmethod
    def _existing_run(db, data_dir, output, invoice_id, case_id):
        row = db.execute("SELECT * FROM runs WHERE output = ?", (output,)).fetchone()
        if row is None:
            return None
        result = json.loads(row["result"])
        if (row["invoice_id"], result["case_id"], row["data_dir"]) != (invoice_id, case_id, str(data_dir)):
            raise DeskError("Result path already belongs to a different run. Choose a new path")
        return result

    def find(self, data_dir, output, invoice_id, case_id):
        if (self.erp / "approvals.sqlite").exists():
            with self.transaction() as db:
                return self._existing_run(db, data_dir, output, invoice_id, case_id)
        return None

    def _finalize(self, db, invoice_id, result, draft, state):
        previous = db.execute(
            "SELECT entry FROM ledger WHERE invoice_id = ? ORDER BY seq", (invoice_id,)
        ).fetchall()
        status = result["decision"]
        reason = result["reason_code"]
        if previous:
            if any((entry["status"], entry["reason"]) != (status, reason)
                   for entry in (json.loads(row["entry"]) for row in previous)):
                raise DeskError("Existing mock ERP disposition conflicts with this decision")
            result["erp_status"] = "already_recorded"
        else:
            entry = {"invoice_id": invoice_id, "status": status, "reason": reason,
                     "time": datetime.now(UTC).isoformat(), "trace_id": result["trace_id"],
                     "run_id": result["run_id"]}
            db.execute("INSERT INTO ledger(invoice_id, entry, draft) VALUES (?, ?, ?)",
                       (invoice_id, encode(entry), draft))
            result["erp_status"] = "recorded"
        result["lifecycle"] = state

    def create(self, data_dir, output, evidence, result, draft):
        run_id = result["trace_id"]
        with self.transaction() as db:
            existing = self._existing_run(db, data_dir, output, evidence.invoice_id, result["case_id"])
            if existing is not None:
                return existing
            result = {**result, "run_id": run_id, "revision": 1,
                      "lifecycle": "pending_review", "erp_status": "awaiting_approval"}
            self._event(db, run_id, "policy_reviewed", review=result.copy())
            if not result["needs_human"]:
                self._finalize(db, evidence.invoice_id, result, draft, "finalized")
            db.execute("INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (run_id, evidence.invoice_id, str(data_dir), output, fingerprint(evidence), draft, encode(result)))
            self._event(db, run_id, result["lifecycle"], erp_status=result["erp_status"])
        return result

    def act(self, run_id, action, *, reason=None, source="manual", checked_evidence=None, checked_trace):
        with self.transaction() as db:
            row, result = self._load(db, run_id)
            if checked_trace != result["trace_id"]:
                raise DeskError("The run revision changed. Inspect the current result before acting")
            state = result["lifecycle"]
            if ((state, action) in {("approved", "approve"), ("rejected", "reject")}
                    or (state == "changes_requested" and action == "change"
                        and result.get("approval_note") == reason)):
                return result
            if state != "pending_review" and not (state == "changes_requested" and action == "reject"):
                raise DeskError(f"Cannot {action} a run in state {state}")
            if action == "approve":
                if checked_evidence != row["evidence_hash"]:
                    raise DeskError("Evidence changed. Request changes and resume a fresh review before approving")
                self._finalize(db, row["invoice_id"], result, row["draft"], "approved")
            elif action == "reject":
                result.update(lifecycle="rejected", erp_status="not_recorded")
            elif action == "change":
                if not reason or not reason.strip() or len(reason) > 500:
                    raise DeskError("Change requires a reason of 1 to 500 characters")
                result.update(lifecycle="changes_requested", erp_status="awaiting_review")
            else:
                raise DeskError("Unknown approval action")
            if reason:
                result["approval_note"] = reason
            db.execute("UPDATE runs SET result = ? WHERE id = ?", (encode(result), run_id))
            self._event(db, run_id, result["lifecycle"], source=source, reason=reason,
                        revision=result["revision"], erp_status=result["erp_status"])
            return result

    def revise(self, run_id, previous_trace, evidence, review, draft):
        with self.transaction() as db:
            _, previous = self._load(db, run_id)
            if previous["lifecycle"] != "changes_requested" or previous["trace_id"] != previous_trace:
                raise DeskError("Run changed during review. Inspect it with resume")
            result = {**review, "run_id": run_id, "revision": previous["revision"] + 1,
                      "lifecycle": "pending_review", "erp_status": "awaiting_approval"}
            db.execute("UPDATE runs SET evidence_hash = ?, draft = ?, result = ? WHERE id = ?",
                       (fingerprint(evidence), draft, encode(result), run_id))
            self._event(db, run_id, "review_resubmitted", review=result, previous_trace_id=previous_trace)
            return result

    def project(self, run_id):
        """Export after commit, using a fresh lock so stale retries cannot overwrite newer state."""
        with self.transaction() as db:
            row, result = self._load(db, run_id)
            if result["lifecycle"] in {"approved", "finalized"}:
                entries = db.execute("SELECT entry FROM ledger ORDER BY seq").fetchall()
                project_text(self.ledger, "".join(entry["entry"] + "\n" for entry in entries))
                drafts = db.execute("SELECT draft FROM ledger WHERE invoice_id = ? AND draft IS NOT NULL",
                                    (row["invoice_id"],)).fetchall()
                for draft in drafts:
                    outbox = self.erp / "outbox"
                    if outbox.resolve() != outbox:
                        raise DeskError("Outbox must be a local path inside code")
                    project_text(outbox / f"{record_id(row['invoice_id'])}.md", draft["draft"])
            destination = self.out / row["output"]
            if not destination.is_relative_to(self.out) or destination.resolve() != destination:
                raise DeskError("Result must use a direct path inside code/out")
            project_text(destination, json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
            return result
