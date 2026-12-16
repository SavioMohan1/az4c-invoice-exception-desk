# How I used AI coding tools

I used OpenAI Codex to review the assignment and the invoice data pack, outline the agent design, set up the Gemini Developer API credential, and create the GitHub repository. Codex also prepared project hooks that pass Codex events to AZ4C's supplied logger with the tool labeled `codex`.

For the first Codex CLI build, I used Codex to implement the SQLite evidence and AP policy
checks, Gemini routing and specialist review, mock ERP guard, and sample scoring. The AZ4C
setup checker confirmed activity recording from `code/`. Codex attempted UC1-S01 live with
the configured Gemini API and received HTTP 402 before the specialist call. A separate
local run with stubbed Gemini replies passed all five UC1-S01 scoring fields and verified
the mock ERP entry in an isolated directory.

I used Codex to add SubQ Savant 1.4 as an opt-in local demo provider using the same output
validation, retry and trace code as Gemini. Gemini remains the default for this app's AZ4C
submission. A live SubQ run of UC1-S01 passed all five scoring checks and recorded the
payment in the mock ERP after the orchestrator and goods-matching specialist calls.
UC1-S04 failed routing validation in the first evaluation. After clarifying the routing
and rounding instructions, a fresh evaluation passed all five supplied cases and left
the mock ERP ledger unchanged.

For the approval milestone, I used Codex to implement the local SQLite review and audit
store, approval and change-request commands, recoverable ERP and outbox exports, and
the shared SubQ and Groq adapter. Codex inspected the source tables and agreements,
then drafted 26 custom cases with written source rationales. It also built synthetic
boundary regressions and simulated model transport for local workflow verification.
I left the trusted Codex hook configuration in place.

The first live custom SubQ evaluation scored 96.2% over 26 cases. The bank-risk
case UC1-C08 had two timeouts and one specialist disagreement. Codex used the trace
to clarify the bank-risk rules, narrow that specialist's input and extend SubQ's
per-request timeout. Fresh live SubQ evaluations scored 100% on all 5 public cases
and all 26 custom cases. The approval, recovery and concurrency tests ran separately
with simulated HTTP responses. Groq was exercised with simulated transport. Gemini
remained the grading default.

I used Codex to capture a live SubQ approval run and prepare the walkthrough.
Local speech synthesis narrated the recorded commands and outputs. The walkthrough
identifies SubQ as the demo provider.
