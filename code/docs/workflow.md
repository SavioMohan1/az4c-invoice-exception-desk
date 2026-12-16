# Workflow

```mermaid
flowchart TD
    A["Case specifies invoice ID"] --> B["Read pack SQLite and signed agreements"]
    B --> C["Calculate policy checks and reason priority"]
    C --> D["Model orchestrator routes to one specialist"]
    D --> E["Validate the specialist reason and citation"]
    E -->|Provider or validation failure| F["Save failure trace"]
    E -->|Evaluation| G["Save result and score"]
    E -->|Clean payment at or below ₹500,000| H["Commit final status and ledger entry"]
    E -->|Approval required| I["Save pending review and stable run ID"]
    I -->|Approve or auto-approve| J["Re-read evidence and verify revision"]
    J -->|Same evidence| H
    J -->|Changed evidence| I
    I -->|Reject| M["Save rejected state and audit"]
    I -->|Request changes| N["Save change reason and freeze review"]
    N -->|Resume| B
    H --> P["Export result and mock ERP ledger"]
    P -->|Hold| Q["Export deterministic vendor draft"]
    H -. "Resume after interrupted export" .-> P
```

The audit follows the stable run ID through each review. Resubmitting a change creates a new model trace and returns the run to pending review even if the refreshed recommendation is a clean payment. Evaluation exits before the approval database. SQLite commits a final disposition before the file exports so export retries can recover from the committed outcome.
