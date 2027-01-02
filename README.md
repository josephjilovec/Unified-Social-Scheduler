# Unified Social Scheduler

A small Python CLI for scheduling text posts to Mastodon, Bluesky, and X (Twitter) from one JSON file. It previews by default, uses official publishing APIs when explicitly enabled, and records delivery results in a local SQLite database to avoid duplicate attempts. No server or paid scheduler is required; platform API access or charges may still apply.

## 1. Install

Install [Python 3.10 or newer](https://www.python.org/downloads/) and optionally [Git](https://git-scm.com/downloads). Clone the repository or download **Code → Download ZIP** on GitHub and unzip it.

```sh
git clone https://github.com/josephjilovec/Unified-Social-Scheduler.git
cd Unified-Social-Scheduler
python -m venv .venv
```

Activate the virtual environment:

| Windows PowerShell | macOS / Linux |
| --- | --- |
| `.\.venv\Scripts\Activate.ps1` | `source .venv/bin/activate` |

If Windows blocks activation, use `.\.venv\Scripts\python.exe` instead of `python` in subsequent commands. On macOS/Linux, use `python3` to create the environment if `python` is unavailable.

```sh
python -m pip install -r requirements.txt
python social_media_scheduler.py
python -m unittest discover -s tests -v
```

The included configuration previews three example posts. You do not need any account or credentials for this test, and it does **not** publish or create a delivery database.

## 2. Configure your platforms (optional, for real posting)

Copy `.env.example` to `.env` in the same directory as your schedule. Fill only the credentials for platforms you use. Alternatively, set these names in your shell environment; environment variables override the file. Never commit credentials.

| Platform | Environment variables | How to obtain access |
| --- | --- | --- |
| Mastodon | `MASTODON_BASE_URL`, `MASTODON_ACCESS_TOKEN` | Use your own server's HTTPS origin (e.g. https://mastodon.social). In your account preferences, open Development, create an application and grant `write:statuses` and `read:accounts`; copy its user access token. [API documentation](https://docs.joinmastodon.org/methods/statuses/) |
| Bluesky | `BLUESKY_HANDLE`, `BLUESKY_APP_PASSWORD`, optional `BLUESKY_PDS_URL` | Enter your full handle (e.g. name.bsky.social), create an [app password](https://bsky.app/settings/app-passwords), and paste it into the local file. The default PDS is https://bsky.social; self-hosted accounts must supply their own HTTPS PDS origin. [API documentation](https://docs.bsky.app/docs/api/com-atproto-repo-create-record) |
| X | `X_USER_ACCESS_TOKEN` | Create a developer app with write access and use the [OAuth 2.0 authorization-code flow with PKCE](https://docs.x.com/fundamentals/authentication/oauth-2-0/user-access-token) to obtain a **user-context** access token with tweet.read, tweet.write and users.read scopes. An app-only bearer token, consumer API key, or OAuth 1.0a token alone does not work. [Create Post API](https://docs.x.com/x-api/posts/create-or-edit-post). Token acquisition and refresh are external to this scheduler; renew expired tokens before running. |

The scheduler accepts text only; platform limits, API access tiers, permissions, and rate limits still apply. Bluesky text is sent without rich-text facets (links and mentions may not be interactive). The application does not log credential prefixes or response bodies.

## 3. Create a schedule

Copy `scheduler_config.json` to `schedule.local.json`, remove all demo records, change `demo_only` to false, and add your own posts. Start with a single test post on an account you control.

```json
{
  "settings": {"timezone": "America/Phoenix", "demo_only": false, "accounts": {"mastodon": "https://example.test#example-account-id"}, "max_lateness_minutes": 60},
  "scheduled_posts": [
    {
      "id": "launch-001",
      "platform": "mastodon",
      "time": "2027-01-15 09:30",
      "content": "My test post"
    }
  ]
}
```

Change the example date to your desired time. A naive time uses the configured IANA timezone; explicit ISO 8601 offsets and UTC timestamps ending in Z are also supported. Ambiguous/nonexistent DST times require an explicit offset. Supported platforms: mastodon, bluesky, twitter (x is an alias). Use a unique, stable ID per post; never reuse an ID for different text, platform, or time.

```sh
python social_media_scheduler.py --config schedule.local.json
```

Only posts due at the moment of execution appear in the preview. Future posts are not sent. For an immediate smoke test, use a timestamp in the past.

## 4. Publish and automate

Before any live run, complete the [account binding, historical cutover and operator recovery checklist](docs/DELIVERY_RECOVERY.md). Live mode now fails closed for an unbound ledger, mismatched account attestation or unexpected provider account identity. The examples are placeholders, not live account IDs. Only after verified binding and separately authorized publishing:

```sh
python social_media_scheduler.py --config schedule.local.json --live
python social_media_scheduler.py --config schedule.local.json --status
```

Each invocation checks once and exits. For unattended operation, use your operating system scheduler (e.g. Windows Task Scheduler or cron) to invoke it every minute or five minutes. In Windows Task Scheduler, specify the virtual environment's full `python.exe` path as Program, the full script path and `--config` with the full config path and `--live` as Arguments, and the repository directory as Start in. On Linux/macOS, a cron example (replace all paths):

```cron
*/5 * * * * /absolute/path/Unified-Social-Scheduler/.venv/bin/python /absolute/path/Unified-Social-Scheduler/social_media_scheduler.py --config /absolute/path/Unified-Social-Scheduler/schedule.local.json --live
```

The machine must be running and connected. For legacy schedules, overdue posts are attempted as catch-up posts unless a maximum lateness is configured. Use a finite window and inspect the preview before enabling an existing schedule.

## 5. Delivery state and troubleshooting

The SQLite ledger (`scheduler_state.sqlite3` beside the schedule, or override with `--state PATH`) stores post IDs and fingerprints, a normalized platform/text hash, status, remote IDs and safe error summaries. Keep a single persistent ledger for each account/schedule set; deleting or changing it can cause duplicate posts. Concurrent invocations using the same ledger atomically claim records.

- **sent:** API confirmed a post ID; never automatically sent again.
- **failed:** API rejected the request or credentials are missing. Correct the issue.
- **uncertain:** A timeout, ambiguous HTTP error or invalid API response may mean the platform published the post. Inspect the account first.
- **sending:** Another process is publishing, or a process stopped before recording the result. Do not retry while that process may still be active. If permanently interrupted, verify inactivity and the remote account, then use the explicit reconciliation command below. Never bypass the original record with a new ID or retry by age.

After confirming a failed post was not published and fixing its cause, retry that original ID explicitly. An uncertain or interrupted sending record first requires operator-verified reconciliation; see [recovery instructions](docs/DELIVERY_RECOVERY.md).

```sh
python social_media_scheduler.py --config schedule.local.json --live --retry launch-001
```

No failures are silently retried. An equivalent text under a different ID on the same platform is also blocked (including uncertain or sending attempts); resolve the original record rather than inventing a new ID. Intentional repeated copy requires a separate deliberate editorial decision, not a new ID. A ledger migration preserves old records and backfills text hashes when the original ID and fingerprint are available in a loaded schedule. It cannot reconstruct old content absent from that schedule; retain the old schedule and ledger. Do not share one ledger across unrelated accounts. A network failure after remote publication cannot be made perfectly atomic with a local database; this design prioritizes avoiding duplicate posts over automatic delivery. Exit codes: 0 = successful/preview, 1 = unresolved delivery, 2 = invalid configuration or local error.

HTTP 401/403 pauses the bound provider until explicit remediation; 429 persists a bounded Retry-After wait (or a conservative fallback; extreme waits require operator review). Other platforms remain independent. --status reads without migration and exits nonzero on unresolved or paused delivery. Configure your OS scheduler to capture the exit status/log and notify you; this repository does not send notifications. Run the offline suite after any update:

```sh
python -m unittest discover -s tests -v
```

The suite exercises timestamp parsing, scheduling, duplicate prevention, retry handling and the three API payloads using mocks. Real account publishing requires your own authorized credentials and a manual live smoke test. No real posts are sent by the test suite.

## License

MIT.

### Overdue delivery window
Use `--max-lateness-minutes 60` in your unattended preview or live command to skip items scheduled more than one hour ago. The option overrides the optional `settings.max_lateness_minutes` in a schedule. For older configurations with neither value, all due posts are eligible. A skipped item is not recorded as delivered. After inspecting the target account and schedule, a single due ID can be explicitly selected with `--retry ID`. Date-only values are rejected. Unexpected publisher failures are recorded as uncertain without exposing provider exception details. See [engineering audit](docs/ENGINEERING_AUDIT_2026-12-31.md).


## 6. Brand queue: one-week offline review

The brand queue validator accepts seven local calendar days and exactly one distinct text post per declared platform per day. It validates source/review metadata, conservative character limits, unique namespaced IDs, timezones, and case/whitespace/Unicode-normalized copy. It rejects unreviewed drafts, non-text assets and verbatim cross-platform repeats. It does not judge semantic similarity or validate actual API/account permissions.

```sh
python brand_queue.py examples/dj_hot_wax_week.json
python brand_queue.py examples/dj_hot_wax_week.json --export dj_hot_wax.preview.json
python social_media_scheduler.py --config dj_hot_wax.preview.json
```

The first two commands replay each scheduled time twice against the actual scheduler with a fake publisher and an in-memory ledger. They also test a stale item, an ambiguous provider result, an automatic rerun, and equivalent content with a new ID. The example has seven days of sample DJ HOT WAX copy for X and Bluesky (14 simulated text deliveries), all marked demo; it is not a list of verified live accounts. The exported config is permanently marked demo-only and a live invocation refuses it. Export never overwrites an existing file. Neither replay requires credentials, accesses network services, or publishes anything.

For AI Media Shorts, use only reviewed text metadata; copy it into the queue manually using the [handoff guide](docs/BRAND_QUEUE_HANDOFF.md). Instagram/Facebook and photo/video uploads remain separate and unsupported by this text scheduler; do not substitute another platform or silently fall back to text. Keep existing bots disabled for any account being migrated, compare their recent local delivery history, and explicitly review the resulting schedule before creating a separately approved non-demo configuration.
