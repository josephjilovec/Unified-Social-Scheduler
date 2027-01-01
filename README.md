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
| Mastodon | `MASTODON_BASE_URL`, `MASTODON_ACCESS_TOKEN` | Use your own server's HTTPS origin (e.g. https://mastodon.social). In your account preferences, open Development, create an application and grant `write:statuses`; copy its user access token. [API documentation](https://docs.joinmastodon.org/methods/statuses/) |
| Bluesky | `BLUESKY_HANDLE`, `BLUESKY_APP_PASSWORD`, optional `BLUESKY_PDS_URL` | Enter your full handle (e.g. name.bsky.social), create an [app password](https://bsky.app/settings/app-passwords), and paste it into the local file. The default PDS is https://bsky.social; self-hosted accounts must supply their own HTTPS PDS origin. [API documentation](https://docs.bsky.app/docs/api/com-atproto-repo-create-record) |
| X | `X_USER_ACCESS_TOKEN` | Create a developer app with write access and use the [OAuth 2.0 authorization-code flow with PKCE](https://docs.x.com/fundamentals/authentication/oauth-2-0/user-access-token) to obtain a **user-context** access token with tweet.read, tweet.write and users.read scopes. An app-only bearer token, consumer API key, or OAuth 1.0a token alone does not work. [Create Post API](https://docs.x.com/x-api/posts/create-or-edit-post). Token acquisition and refresh are external to this scheduler; renew expired tokens before running. |

The scheduler accepts text only; platform limits, API access tiers, permissions, and rate limits still apply. Bluesky text is sent without rich-text facets (links and mentions may not be interactive). The application does not log credential prefixes or response bodies.

## 3. Create a schedule

Copy `scheduler_config.json` to `schedule.local.json`, remove all demo records, change `demo_only` to false, and add your own posts. Start with a single test post on an account you control.

```json
{
  "settings": {"timezone": "America/Phoenix", "demo_only": false},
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

After reviewing the preview, enable publishing explicitly:

```sh
python social_media_scheduler.py --config schedule.local.json --live
python social_media_scheduler.py --config schedule.local.json --status
```

Each invocation checks once and exits. For unattended operation, use your operating system scheduler (e.g. Windows Task Scheduler or cron) to invoke it every minute or five minutes. In Windows Task Scheduler, specify the virtual environment's full `python.exe` path as Program, the full script path and `--config` with the full config path and `--live` as Arguments, and the repository directory as Start in. On Linux/macOS, a cron example (replace all paths):

```cron
*/5 * * * * /absolute/path/Unified-Social-Scheduler/.venv/bin/python /absolute/path/Unified-Social-Scheduler/social_media_scheduler.py --config /absolute/path/Unified-Social-Scheduler/schedule.local.json --live
```

The machine must be running and connected. Overdue posts are attempted as catch-up posts, so inspect the preview before enabling a previously dormant schedule.

## 5. Delivery state and troubleshooting

The SQLite ledger (`scheduler_state.sqlite3` beside the schedule, or override with `--state PATH`) stores post IDs and fingerprints, status, remote IDs and safe error summaries. Keep a single persistent ledger for each account/schedule set; deleting or changing it can cause duplicate posts. Concurrent invocations using the same ledger atomically claim records.

- **sent:** API confirmed a post ID; never automatically sent again.
- **failed:** API rejected the request or credentials are missing. Correct the issue.
- **uncertain:** A timeout, ambiguous HTTP error or invalid API response may mean the platform published the post. Inspect the account first.
- **sending:** Another process is publishing, or a process stopped before recording the result. Do not retry while that process may still be active. If permanently interrupted, check the account; only after confirming no publication, schedule the content under a new ID.

After confirming a failed or uncertain post was not published, retry that ID explicitly:

```sh
python social_media_scheduler.py --config schedule.local.json --live --retry launch-001
```

No failures are silently retried. A network failure after remote publication cannot be made perfectly atomic with a local database; this design prioritizes avoiding duplicate posts over automatic delivery. Exit codes: 0 = successful/preview, 1 = unresolved delivery, 2 = invalid configuration or local error.

If HTTP 401/403 appears, verify account permissions, token expiry and API access. For 429, wait according to the platform's limits before retrying. Run the offline suite after any update:

```sh
python -m unittest discover -s tests -v
```

The suite exercises timestamp parsing, scheduling, duplicate prevention, retry handling and the three API payloads using mocks. Real account publishing requires your own authorized credentials and a manual live smoke test. No real posts are sent by the test suite.

## License

MIT.

### Overdue delivery window
Use `--max-lateness-minutes 60` in your unattended preview or live command to skip items scheduled more than one hour ago. The option is intentionally opt-in to preserve existing behavior; without it, all due posts are eligible. A skipped item is not recorded as delivered. After inspecting the target account and schedule, a single due ID can be explicitly selected with `--retry ID`. Date-only values are rejected. Unexpected publisher failures are recorded as uncertain without exposing provider exception details. See [engineering audit](docs/ENGINEERING_AUDIT_2026-12-31.md).
