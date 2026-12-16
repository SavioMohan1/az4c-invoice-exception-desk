# Invoice Exception Desk

The desk reads a synthetic invoice, matches it to its PO, goods receipts, item master, vendor, paid records and signed price agreements, and applies AP-POL v4.2. A model routes the record to a specialist for goods matching, vendor risk, or tax and price. Python validates the specialist route, reason and citation and enforces the policy priority and approval rules.

See the [workflow diagram](docs/workflow.md) and the [custom case rationale](tests/CASE_RATIONALE.md).

## Setup

1. Run commands from `code/` with Python 3.12. The application uses only the standard library.
2. Copy `.env.example` to `.env` if you need a local configuration file. Supply the relevant provider's API key and HTTPS base URL. Shell environment variables take precedence over values in `.env`.
3. Leave `INVOICE_MODEL_PROVIDER` unset or set it to `gemini` for grading. Set `GEMINI_API_KEY` and `GEMINI_BASE_URL`. The default model is `gemini-3.5-flash-lite`, chosen for short structured reviews. Set `GEMINI_MODEL` to use another Gemini model with structured JSON output.
4. Keep the unpacked AZ4C data pack locally. From a fresh clone of the public repository, set `DATA_DIR` to that directory. It must contain `data/ap.sqlite` and `docs/`. If you develop inside the unpacked starter repository, the parent of `code/` is the default. The app opens the SQLite database read-only and reuses the same data root when resuming a review.

```powershell
$env:DATA_DIR = 'C:\path\to\unpacked-az4c-invoice-pack'
```

| Provider | Configuration | Use |
| --- | --- | --- |
| Gemini | `GEMINI_API_KEY`, `GEMINI_BASE_URL`, optional `GEMINI_MODEL` | Default for grading |
| Groq | `INVOICE_MODEL_PROVIDER=groq`, `GROQ_API_KEY`, `GROQ_BASE_URL`, `GROQ_MODEL` | Alternative. Select a model with JSON object output. The base URL must end in `/v1`. |
| SubQ | `INVOICE_MODEL_PROVIDER=subq`, `SUBQ_API_KEY`, `SUBQ_BASE_URL` | Local evaluation with Savant 1.4. The base URL must end in `/v1`. |

The models receive validated IDs and structured evidence. Vendor emails and descriptions are excluded from model prompts, and only a signed agreement matched to the invoice vendor, item and effective date can change the reference price. Every accepted review requires two validated responses. Each role gets at most three attempts. Timeouts, connection failures, HTTP 408, 429 and 5xx retry with bounded backoff. Structured-response errors and disagreements retry with a request to recheck the evidence. A persistent error stops the run before finalization.

## Review and approval

```powershell
python -m app run --case "$env:DATA_DIR/samples/UC1-S02.json" --out out/UC1-S02.json
```

The CLI prints the stable run ID and current revision. Use the run ID in the review commands below. Use distinct result paths for distinct runs. Repeating the same case, data root and result path returns the existing run. Choose a new output path for a new run of that case.

A clean payment of ₹5,00,000 or less finalizes automatically. Every hold and escalation, and any payment above ₹5,00,000, starts in `pending_review`. The result retains the original scoring fields. `needs_human` describes the policy requirement and remains true after approval when the rule applies. `lifecycle` and `erp_status` report the current workflow and ledger state. The CLI represents a trusted local AP manager. Use `--revision` to bind an action to the version you reviewed.

```powershell
python -m app approve <run_id> --action approve --revision 1
python -m app approve <run_id> --action reject --revision 1 --reason "Return to receiving"
python -m app approve <run_id> --action change --revision 1 --reason "Verify the Stores posting"
python -m app resume <run_id>
python -m app approve <run_id> --action approve --revision 2
```

Run one action per review. Approval re-reads the authoritative evidence and requires it to match the reviewed snapshot. If the evidence changed, request changes with a reason. The request freezes the prior recommendation and writes an audit event. `resume` then reads the source again, runs a fresh model review and persists a new revision under the same run ID. The new revision requires explicit approval. A change reason is an audit note and the next review derives its disposition from the source data and policy.

For a local demonstration, `--auto-approve` submits an approval for the current policy result through the same gate. It records the action as automatic in the audit.

```powershell
python -m app run --case "$env:DATA_DIR/samples/UC1-S02.json" --out out/UC1-S02-auto.json --auto-approve
```

SQLite in `mock_system/approvals.sqlite` stores reviews, audit events and final ledger entries. On first use it imports existing JSONL entries. Final approval and ledger insertion share a transaction. A retry of a finalized run or another run reaching an identical final disposition reuses the ledger entry. A conflicting final disposition raises an error for manual resolution. The ledger, hold draft and result JSON are file exports. If an export is interrupted, run `python -m app resume <run_id>` to regenerate the saved output. The database is the source of truth, so keep it with the mock system. Rejecting a run writes only the review state, audit and result.

Approved holds produce a deterministic Markdown draft in `mock_system/outbox/<invoice_id>.md`, with the affected lines, expected and observed values, requested next step and AP-POL citations. Escalations record only an internal ERP disposition.

## Tests and traces

```powershell
python -m unittest discover -s tests -v
python -m app eval --cases "$env:DATA_DIR/samples"
python -m app eval --cases tests/cases
python -m app score --result out/eval/UC1-S01.json --expected "$env:DATA_DIR/samples/expected/UC1-S01.json"
```

Set `INVOICE_MODEL_PROVIDER` to choose the live evaluator. Evaluation defaults to one case at a time. Use `--jobs 2` through `--jobs 4` when the provider can handle concurrent cases. Evaluation writes case results under `out/eval/` and a score report to `out/score.json` for the public suite or `tests/score.json` for the custom suite. It performs read-only reviews and skips the approval store and ERP. The checked-in `tests/score-public.json` captures the public SubQ evaluation. The offline workflow tests simulate model HTTP responses and exercise approval, retry, interrupted exports, concurrency and exact AP boundaries.

A result's `trace_id` identifies `out/traces/<trace_id>.jsonl`. Traces record the selected specialist, outcome, attempt status, timing and available token counts. The SQLite `events` table records review snapshots, change notes, resubmissions and final actions. A resubmission has its own trace ID while keeping its original run ID.

The scope is the synthetic pack, the supplied agreement format and a local mock ERP. The ledger allows one final disposition per invoice. A production rollout would add reviewer identity and authorization, a ledger transition policy for corrected invoices and secure delivery of approved drafts.
