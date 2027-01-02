# Engineering audit — first scheduling repair cycle (2026-12-31)

Baseline main: 88f49bff89ed79d6271cb7fef4b7e2d84556a202. The provided project-specific brief ended after overdue-post handling; later project requirements have not been assumed.

## Architecture and verified boundaries
JSON schedule → timezone parser and unique post IDs → CLI dry-run or explicit live publishing → SQLite delivery claim → HTTPS adapter for Mastodon, Bluesky and X → ledger result. This is a one-shot scheduler (external job runner required), not a background service. API integration tested with mocks only.

| Priority | Finding | State |
|---|---|---|
| P1 | No explicit cutoff for late backlog | Added optional max-lateness window; defaults preserve existing behavior; tested |
| P1 | Unexpected publisher exceptions left sending indefinitely and could expose details | Safely mark uncertain; test non-replay and redaction |
| P2 | Date-only strings silently became midnight | Reject; test |
| P1 | Process interruption after posting remains ambiguous | Existing fail-closed ledger; manual account verification required |
| P2 | Stable IDs do not prevent duplicates under different IDs or separate ledgers | Document limitations; content dedup and account scoping future |
| P2 | Live endpoint permissions/quotas and provider contract not verified | Manual authorized smoke tests only after explicit opt-in |

## Verification
Python 3.12.16: python -m unittest discover -s tests -v. Baseline 12/12 passed. After repairs 15/15 passed. Tests exercise DST ambiguity and offsets, config validation, concurrent claim, retry, dry-run, no duplicate by stable ID, mocked adapters and HTTP errors, late window and unexpected failure. No live publication/network credentials used.

## External reviewer plan
Fresh environment, install requirements, run unittest discovery; run demo config preview and confirm ledger is unchanged. Validate same ledger in concurrent runs; exercise DST, process interruption, intentional stale skip and explicit retry. With authorization, separately send one disposable post per platform to controlled accounts and reconcile returned IDs. Document token scope, rate limits and API response evidence without exposing secrets.

Proposed next version 1.2.0-alpha.1 (preserve compatibility, require release review). Scorecard: offline tests PASS 15/15; overdue/date validation PASS; provider error protection PASS; live credentials and API behavior UNVERIFIED; process-recovery workflow, external validation and dependency lock OPEN.
