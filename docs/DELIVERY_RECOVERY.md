# Delivery recovery and account cutover (operator-controlled)

This path is deliberately fail-closed. The checked-in DJ HOT WAX X/Bluesky
queue remains synthetic, demo-only and text-only. It is **not** the requested
Instagram/X integration, does not replace the existing Instagram/X desktop bots,
and has never been tested against a real account. Do not turn on a real bot
using this fixture.

## Bind an inspected ledger

1. Stop all previous publishing workers for the accounts, on every host. Keep a
   backup of the original schedule, local database and recent remote post
   history. Compare old bot delivery history, uncertain rows, and scheduled
   content/IDs against the proposed queue. Don't use a new blank database as a
   shortcut around earlier deliveries. There is no automatic import from
   separate bot databases. Existing legacy ledger hashes are backfilled only
   for exact ID/fingerprint matches in the provided schedule; any remaining
   missing hashes block binding. If old history cannot be reconciled safely,
   do not cut over.
2. Configure `settings.accounts` exactly matching the scheduled platform set:
   X uses its stable account/user ID; Bluesky uses the DID; Mastodon uses
   HTTPS server origin followed by `#` and its local account ID. IDs must be
   verified separately against the actual account; do not use a display name.
   Use one persistent local ledger per account set, not shared/network storage,
   symlink/hardlink aliases, or a deleted/recreated lock file.
3. With reviewed non-demo config and existing ledger, run this **local-only**
   maintenance operation. The nonsecret evidence reference should identify
   the retained, operator-reviewed historical records. This is an attestation,
   not automatic verification of other bots or external hosts.

```sh
python social_media_scheduler.py --config schedule.local.json --bind-ledger --confirm-inactive --evidence "local-history-review-REPLACE"
```

Binding is immutable for the ledger; conflicting identity sets are rejected.
For a separately authorized real invocation, supply the matching environment
attestation variables (`SCHEDULER_X_ACCOUNT`, `SCHEDULER_BLUESKY_ACCOUNT`,
`SCHEDULER_MASTODON_ACCOUNT`), in addition to the regular locally stored
credentials. Before each publish, the live adapter checks the actual provider
account response: X /2/users/me with users.read and user-context access;
Mastodon /api/v1/accounts/verify_credentials with read:accounts; Bluesky
session DID. Unexpected identity or missing identity evidence fails closed
before the post request; identity mismatch pauses the provider. The manual
configuration is still responsible for choosing the correct intended brand
and approving the content. These endpoints and real API permissions need a
separate authorized live acceptance test. No account IDs, credentials or real
provider responses were used in this draft's synthetic tests.

## Restore an interrupted attempt only after remote verification

A durable claim is recorded before provider I/O. If the process crashes after
that claim, including after remote success but before local receipt, the row
remains sending. It is never automatically retried, irrespective of age.
Uncertain records are similarly blocked. The OS lock prevents this scheduler
from going through publish/reconciliation simultaneously; the operator must
also confirm old workers and any noncooperating publishers are stopped.

Read the current exact updated_at timestamp without database migration:

```sh
python social_media_scheduler.py --config schedule.local.json --status
```

Independently inspect the intended account, post content, date and delivery
history. If evidence is unavailable or ambiguous, **do not reconcile**. For a
verified posted result, record its remote ID; for confirmed absence, enter
absent only after checking the account and confirming the previous publisher
can no longer complete. Evidence is a nonsecret local reference, not private
screenshots, credentials or response bodies.

```sh
python social_media_scheduler.py --config schedule.local.json --reconcile-id launch-001 --outcome posted --expected-updated-at "EXACT_TIMESTAMP_FROM_STATUS" --remote-id "VERIFIED_REMOTE_ID" --confirm-inactive --evidence "local-confirmed-post-reference"
python social_media_scheduler.py --config schedule.local.json --reconcile-id launch-001 --outcome absent --expected-updated-at "EXACT_TIMESTAMP_FROM_STATUS" --confirm-inactive --evidence "local-confirmed-absence-reference"
```

Choose **one**, not both. The maintenance operation locks out active workers,
compares the exact timestamp/fingerprint/status atomically, preserves the
original content key, and stores a durable audit entry. Posted becomes sent;
confirmed absence becomes failed (original ID explicitly retryable). A stale
review or changed row is refused. Neither maintenance operation sends a post.
An authorized subsequent retry must use the same original ID; creating a new
ID or changing the original text/time is blocked.

## Provider circuits and health

- 401/403 (including account mismatch): provider/account is parked
  indefinitely; other due rows for that provider are not claimed. Other
  providers remain independent. Correct and verify the underlying account,
  credentials or permissions before an explicit local resume.
- 429: persist Retry-After seconds/date (minimum one minute; default five
  minutes if malformed/missing). A valid wait beyond 24 hours becomes a manual
  hold; don't truncate it into an earlier request. No provider calls are made
  during an active pause. The resume CLI refuses an ordinary rate-limit pause
  before its deadline. After the wait, an untouched due row may be attempted
  under the reviewed lateness limit. Previously failed rows still require
  explicit retry.
- Resume is local-only and audited; it does not retry a row:

```sh
python social_media_scheduler.py --config schedule.local.json --resume-provider twitter --confirm-inactive --evidence "local-verified-remediation-reference"
```

- Capture scheduler stdout/stderr and exit codes in your existing OS monitor.
  Exit 1 flags unresolved ledger rows or active provider pauses even after a
  row becomes overdue; exit 2 flags configuration/lock/local problems.
  Status is read-only and lists unresolved rows and active circuit waits. With explicit config and a finite lateness window, it also reports due pending and unsatisfied overdue slots (including never-claimed slots). Missing/uninitialized state returns unhealthy without creating a file; an existing empty ledger with no missed slots can report healthy. A slot with matching sent evidence is not reported missed.
  There is no automatic messaging, deployment or recovery by age.
- A missing/unreadable or ambiguous provider response is not proof of delivery.
  The original ID must be reviewed. Only a valid nonblank remote ID is marked
  sent. Provider API/schema compatibility remains subject to independently
  authorized acceptance testing.

The offline tests use temporary SQLite databases and fake publishers/HTTP
responses, including subprocess abrupt exit before and after synthetic
publication, worker lock refusal, explicit reconciliation and repeated retry,
provider auth/rate-limit isolation, missing/mismatched binding, and a simulated
wrong-provider account response. They do not publish, contact a provider or
access any real accounts.
