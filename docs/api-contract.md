# Pigeon HTTP API

Served by `uv run pigeon serve` on `http://127.0.0.1:8000`. JSON everywhere except the chat endpoint. No authentication and no `/api` prefix. Requests whose `Host` header is not `127.0.0.1` or `localhost` (any port) get `400`. The Gmail token and the Anthropic key stay on the server.

Conventions:

- Dates are ISO 8601 with a timezone, e.g. `2026-12-09T07:00:12.345678Z`.
- Error bodies are `{"detail": "..."}` (FastAPI). Malformed requests return `422`.
- `run_id` is a string (a 32-character hex id).
- Mail ids are account-scoped: `<account_id>:<native_id>`, for example `work:18c2f`. The colon is path-safe and the id is used as-is in paths such as `/mails/work:18c2f`. `account_id` matches `^[a-z0-9][a-z0-9-]{0,31}$`.
- `?account=` is a repeatable query filter (`?account=work&account=home`) on `GET /digest/today`, `GET /mails`, `GET /approvals` and `GET /actions`. An unknown account id matches nothing and is not an error, because the mails of a removed account stay filterable.
- `503` on an endpoint that needs one account's mailbox or the swarm means setup is incomplete: ``"run `pigeon accounts auth <id>` first"`` (the account has no stored token or password, or the token expired or was revoked and cannot be refreshed; the server never opens the sign-in itself), ``"run `pigeon provision` first"``, or, on `POST /approvals/{id}`, an account that is no longer registered. Read-only endpoints and rejecting an approval never need either. `POST /runs` is different: a missing login of one account is reported in `RunSummary.accounts` and makes the run `partial`, never a `503`.

## Shared shapes

`Decision`:

```json
{
  "mail_id": "work:m1", "category": "work", "priority": 90, "flag_today": true,
  "needs_reply": true, "priority_reason": "Boss asks for an answer by Friday",
  "summary": "Q4 budget question", "triage_ad_confidence": 0.0,
  "verifier_ad_confidence": null, "delete_candidate": false, "delete_reason": null
}
```

`category` is one of `personal, work, transactional, notification, newsletter, ad, other`.

`MailOut` (mail without `body` and without the provider `native_id`, plus its decision, `null` when undecided):

```json
{
  "id": "work:m1", "account_id": "work", "thread_id": "t1", "from_name": "Ann", "from_addr": "ann@example.com",
  "to": ["me@example.com"], "cc": [], "subject": "Q4 budget",
  "date": "2026-12-08T09:00:00Z", "snippet": "Can you confirm...", "labels": ["INBOX"],
  "message_id_header": "<abc@mail.example.com>",
  "list_unsubscribe": {"https_url": "https://example.com/u", "mailto": null, "one_click": true},
  "signals": {
    "user_has_sent_to_sender": false, "user_in_to": true, "thread_started_by_user": false,
    "has_list_unsubscribe": true, "one_click": true, "sent_unchecked_accounts": []
  },
  "decision": { "...": "Decision, or null" },
  "parked": false
}
```

`parked` is `true` when the mail failed triage repeatedly (3 attempts, or 7 days after the first attempt) and the pipeline no longer sends it to the swarm.

`MailDetailOut` is `MailOut` plus `"body": "full text"`.

`Approval`:

```json
{
  "id": 7, "mail_id": "work:m3", "account_id": "work", "kind": "delete", "reasons": ["stale build notification"],
  "status": "pending", "created_at": "2026-12-09T07:00:12Z", "resolved_at": null
}
```

`kind` is `delete` or `unsubscribe`. `status` is `pending`, `approved`, `rejected`, `done` or `failed`. An approved action ends as `done` or `failed`.

`ActionRecord`:

```json
{
  "id": 41, "mail_id": "work:m3", "account_id": "work", "action": "trash", "status": "ok", "detail": "",
  "at": "2026-12-09T07:05:00Z"
}
```

`status` is `ok`, `failed` or `skipped`.

`AccountOut` (no secrets and no IMAP settings):

```json
{"id": "work", "provider": "gmail", "address": "me@example.com", "display_name": "Work"}
```

`provider` is `gmail` or `imap`.

## Endpoints

### GET /accounts

The registered accounts in registry order. Read-only: accounts are managed with `pigeon accounts add|list|auth|remove`. Response: `[AccountOut]`. Errors: `503` the account registry file is invalid.

### GET /digest/today?account=

The digest of the latest run that has finished (a run still in progress is skipped), and the mails flagged for today whose date falls in the last `max(lookback_hours, 24)` hours, highest priority first. `account` (repeatable) filters `flagged`, not the digest text. A run that found no new mail stores the digest `"No new mail since the last run."`.

```json
{
  "run_id": "9f1c...e2",
  "finished_at": "2026-12-09T07:03:41Z",
  "digest": "# Today\n- Ann needs a budget answer...",
  "flagged": [ { "...": "MailOut" } ],
  "run_list_cost_cents": 42,
  "today_list_cost_cents": 130,
  "daily_spend_cap_cents": 500,
  "parked_count": 1
}
```

`run_list_cost_cents` is the list cost of that run, `today_list_cost_cents` the list cost recorded since local midnight (dry runs included), `daily_spend_cap_cents` the daily cap (`0` when disabled) and `parked_count` the number of parked mails.

Errors: `404` no finished run yet.

### GET /mails?flagged=&category=&account=&parked=

All query parameters are optional. `flagged` is `true` or `false`; `category` is one of the categories above; `parked` is `true` or `false` and keeps only parked or only unparked mails. Decided mails come first by priority descending, then undecided mails, newest first. Response: `[MailOut]`. Errors: `422` for an invalid `flagged` or `category`.

### GET /mails/{id}

Response: `MailDetailOut`. Errors: `404` unknown mail.

### GET /approvals?account=

Pending approvals, oldest first. Response: `[Approval]`.

### POST /approvals/{id}

Request: `{"approve": true}`. Approving runs the action in the mail account (trash or unsubscribe); `false` rejects without touching Gmail.

Response: the updated `Approval`, e.g. `"status": "done"`, `"rejected"` or `"failed"`.

Errors: `404` unknown approval, `409` approval is not pending, `503` the account of the mail is not authorized or is no longer registered (approve only; the detail names the account and the approval stays `pending`; `404` always means an unknown approval).

### POST /approvals/batch

Resolves many approvals in one call, sequentially in the given order. One failure never stops the rest, so the response is always `200`.

Request:

```json
{"ids": [7, 8, 999], "approve": true}
```

Response, one entry per id, same order:

```json
[
  {"id": 7, "ok": true, "approval": { "...": "Approval" }, "error": null},
  {"id": 8, "ok": false, "approval": null, "error": "not pending"},
  {"id": 999, "ok": false, "approval": null, "error": "not found"}
]
```

`error` is `"not found"`, `"not pending"`, or another message (for example the `503` detail when the account of the mail is not authorized or no longer registered).

### GET /actions?limit=&account=

Action log, newest first. `limit` defaults to 100 (1 to 1000). Response: `[ActionRecord]`. Errors: `422` for an out-of-range `limit`.

### POST /runs

Fetches mail from Gmail and triages it with the swarm. Blocks until done (up to several minutes).

Request (the body and `dry_run` are required; an empty body is `422`, never a live run):

```json
{"dry_run": true}
```

A dry run never changes the server state. It takes no Gmail actions, and its mails, decisions, approvals, actions and run record go to a separate per-run database file, a snapshot of the store taken when the run starts. The real store is left as it was, so the dry run's decisions are not applied by a later live run. The snapshot path is returned in `dry_run_store`; the newest `PIGEON_DRY_RUN_KEEP` snapshots are kept. Response:

```json
{
  "run_id": "9f1c...e2", "processed": 38, "flagged": 5, "auto_unsubscribed": 2,
  "approvals_added": 4, "undecided": 0, "digest": "# Today\n...",
  "dry_run_store": "dry_runs/20261210T093000Z-1a2b3c4d.db", "status": "ok",
  "parked": 0, "list_cost_cents": 42, "spend_cap_reached": false,
  "accounts": {"work": "ok", "home": "AuthRequired: token expired"}
}
```

`status` is the run's final status: `ok` (every batch ran, nothing undecided), `partial` (some mails left undecided, retried next run) or `failed` (the run was stopped, for example by an Anthropic credit, authentication or permission error; `digest` then starts with `Run stopped:`).

`parked` is the number of mails parked during the run, `list_cost_cents` the list cost of the run in cents and `spend_cap_reached` is `true` when the run stopped before finishing because the day's spend reached the daily cap; the run is then `partial` and the remaining mails are retried by a later run.

`accounts` maps each account id to `ok` or the reason it had a problem (for example a failed login). A run fetches all accounts in parallel; one failing account makes the run `partial` and never blocks the others.

`dry_run_store` is a string: the path of the dry-run database file for a dry run, and `""` for a live run.

Only one run executes at a time, including a `pigeon run` started from the CLI or cron in another process (a run still marked running that started under 2 hours ago). Errors: `409` a run is already in progress (`"run already in progress"`), `422` missing body or `dry_run`, `503` the swarm is not provisioned (``run `pigeon provision` first``) or the account registry file is invalid, `500` unexpected failure. An account that is not authorized or whose login fails never gives a `503`: it appears in `accounts` and the run is `partial`. With no account registered, a live run fetches nothing and returns `processed: 0` with an empty `accounts` and status `ok`.

### POST /mails/{id}/chat

Talks to the Reply Assistant about one mail.

Request: `{"message": "Say yes, but ask for Friday"}`

Response: `200`, `Content-Type: text/plain; charset=utf-8`, streamed. Each chunk is a piece of assistant text, as it arrives. The proposed reply, if any, is wrapped in `<draft>...</draft>`. If the assistant fails mid-way, the stream ends with a line like `[assistant unavailable: ...]`.

Errors: `404` unknown mail, `503` swarm not provisioned.

### POST /mails/{id}/draft

Saves a reply as a draft in the chosen account. Never sends.

Request: `{"body": "Thanks, Friday works.", "account_id": "home"}`. `account_id` is optional and defaults to the account of the mail. A draft saved in another account has that account's address as `From`, carries `In-Reply-To` and `References` of the original, and has no provider thread id.

Response: `{"draft_id": "r-123456", "account_id": "home"}`

Errors: `404` unknown mail, `422` `account_id` is not in the registry (`"unknown account <id>"`), `502` the provider failed to create the draft, `503` the account is not authorized.

## Answers to the app's open questions

- `MailOut`: yes, the `MailItem` fields without `body` and `native_id`, with `account_id`, plus `decision` (`Decision` object or `null`). It also carries `message_id_header`, `list_unsubscribe` and `signals`; the app may ignore them. `signals.sent_unchecked_accounts` lists the accounts whose Sent mail could not be checked for this sender during the fetch (empty in the normal case); `user_has_sent_to_sender` is true only when a checked account found mail sent to the sender. `MailDetailOut` adds `body`.
- `ActionRecord`: fields are `id`, `mail_id`, `account_id`, `action`, `status`, `detail` and `at`. The date is `at`.
- Dates are ISO 8601 with a timezone (UTC).
- There is no server-side `needs_reply` filter. The app filters `GET /mails` on `decision.needs_reply`.
- An unknown `category` is never sent; the value is always one of the seven listed above.
- `run_id` is always a string.
- No authentication and no `/api` prefix.
- Batch approvals: `POST /approvals/batch` now exists, as specified above.
