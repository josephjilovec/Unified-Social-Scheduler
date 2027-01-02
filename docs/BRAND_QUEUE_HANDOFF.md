# Brand queue and media handoff

This is an offline consolidation path, not an automated publishing integration. It allows an existing bot, artist website, or AI Media Shorts workflow to prepare a reviewable text schedule without sharing media, account credentials, or delivery state. The unified queue is the single proposed schedule per brand/account set; don't enable overlapping bots against the same account.

## Input

The checked-in `examples/dj_hot_wax_week.json` is a synthetic fixture using the DJ HOT WAX naming convention and broad user-provided musical interests (pop, jazz, Cuban and Greek music). It does not represent confirmed releases, bookings, real accounts, or approved public posts. X and Bluesky are supported text adapters; this does not assert the artist has a Bluesky account. Instagram needs a separate approved adapter and is intentionally rejected.

- `brand.id`: stable lowercase slug; `brand.name`: display branding.
- `week_start`: first local calendar date; `timezone`: IANA timezone.
- `platforms`: explicit supported text platforms. Give exactly one slot per listed platform per day, for seven days.
- `max_lateness_minutes`: 60 by default, 0–1440 allowed. A missed slot stays skipped; don't publish old content automatically.
- `posts[]`: unique per-platform stable `id`, timestamp, distinct `content`, `review_status` (`demo` or human-verified `approved`), `source_ref` (nonsecret opaque provenance), and `asset_kind: "text"`. A generated draft must not be marked approved automatically. The program validates the declaration, not the real-world approval itself.

## AI Media Shorts bridge

The existing AI Media Shorts connector accepts companion JSON fields `title`, `caption`, `tags` and `summary`. Review a local sidecar from the approved media pool, then manually compose a text-only adaptation from the caption/title and tags, ensuring the wording, rights, and intended public audience are approved. Populate `content` with the final reviewed copy, set `source_ref` to a safe asset/catalog ID, and mark `review_status: "approved"` only after actual human review. Do not copy private file paths, metadata from raw or protected media, account credentials, or media bytes. The queue intentionally does not open sidecars or media by itself, does not call the AI Media Shorts connectors, and does not attach imagery/audio/video to posts.

## Review gate

1. Run `python brand_queue.py path/to/brand-week.json`; inspect the per-platform count, review count, and replay safeguards. Review each actual post with local dates and content.
2. Optionally export to a new file with `--export preview.json`; this is always demo-only.
3. Inspect a preview and local account-specific history. Reconcile the old bots and existing ledger before even considering a live configuration. A renamed ID cannot bypass an earlier equivalent delivery or ambiguous attempt.
4. Any approved live text publication requires a separate explicit non-demo configuration and authenticated official provider access; never automatically change the exported demo flag or trigger publishing. Media posts remain in the independently reviewed media workflow. Don't delete media or alter existing delivery state as part of this handoff.

The replay uses synthetic remote IDs in memory, and is not evidence of a real API delivery or audience response. It doesn't verify the full historical content across other bots/ledgers, so migrating old history needs human review. Exact normalized text detection does not catch semantically similar rewrites. Uncertain/interrupted delivery now requires explicit verified reconciliation before retrying the same ID. The [delivery recovery checklist](DELIVERY_RECOVERY.md) describes the bound account identity, old history, and operational gates.
