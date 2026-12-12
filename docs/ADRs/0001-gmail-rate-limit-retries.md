---
id: "0001"
title: Retry Gmail rate limits and minimize quota cost per fetched mail
status: accepted
date: 2026-12-12
amended: []
topics: [gmail, quota, rate-limit, fetch, retries]
paths:
  - pigeon/gmail/fetch.py
  - pigeon/gmail/actions.py
summary: >-
  Every Gmail request retries 429, 403 rate-limit and 5xx errors with exponential
  backoff (GMAIL_REQUEST_RETRIES = 6), and the fetcher avoids threads.get when a mail
  starts its thread and memoizes thread and Sent lookups per run, to stay under
  Gmail's per-user units-per-minute quota.
---

# ADR 0001: Retry Gmail rate limits and minimize quota cost per fetched mail

## Context

The first backfill run (`uv run pigeon run --dry-run`, up to `backfill_max` = 200 mails
over 30 days) crashed with:

```
HttpError 403 ... "Quota exceeded for quota metric 'Total Query Cost' and limit
'Units per minute per user'" ... reason: rateLimitExceeded
```

`GmailFetcher.fetch_recent` issued, per mail and back to back:

| Call | Quota units |
|---|---|
| `messages.get` (format=full) | 5 |
| `threads.get` (format=metadata, to know who started the thread) | 10 |
| `messages.list` (`in:sent to:<sender>`, for `has_sent_to`) | 5 |

About 20 units per mail with no pacing exceeds Gmail's per-user per-minute budget on any
large fetch. `_execute` in both `GmailFetcher` and `GmailActions` called
`request.execute()` with no retries, so the first throttle aborted the whole run.

The limit is a transient per-minute limit, not a daily quota or a project
misconfiguration.

## Decision

1. **Retry at the request seam.** `GmailFetcher._execute` and `GmailActions._execute` call
   `request.execute(num_retries=GMAIL_REQUEST_RETRIES)`. The constant (6) lives in
   `pigeon/gmail/fetch.py` and `actions.py` imports it. googleapiclient's built-in
   `_should_retry_response` retries 5xx, 429 and 403 with reason `rateLimitExceeded` or
   `userRateLimitExceeded`, sleeping `random() * 2**attempt` seconds between attempts.
2. **Cut cost per mail.**
   - When `message.id == thread_id`, the message is the first in its thread (Gmail
     assigns a thread the id of its first message), so `thread_started_by_user` is derived
     from the message's own normalized `From` with no `threads.get` call.
   - `_thread_started_by_user` and `has_sent_to` results are memoized in dicts on the
     fetcher instance. A fetcher is built per run (`cli._cmd_run`, `api.fetch_mails`), so
     a remembered negative never outlives the run. The persistent `sent_cache` table
     still stores only positive answers, because the user may write to a sender later.

## Alternatives considered

- **Custom retry loop with `Retry-After` handling or a token-bucket pacer.** More control,
  but more code; the library retry already classifies the right errors. Revisit if
  retries prove insufficient.
- **Gmail batch requests.** Batching does not reduce quota units, only HTTP round trips.
- **Lowering `backfill_max`.** Hides the problem and loses mail coverage; remains a manual
  escape hatch (`PIGEON_BACKFILL_MAX`).

## Consequences

- Large fetches may pause for tens of seconds under quota pressure instead of crashing.
- Retry sleeps happen while holding the shared Gmail `RLock`, so concurrent API actions
  wait too. Accepted: they would hit the same per-user quota anyway.
- After 6 failed attempts the `HttpError` still propagates and the run fails.
- New Gmail calls must go through `_execute` to inherit retries; never call
  `request.execute()` directly in `pigeon/gmail/`.
- Tests: `tests/test_fetch.py` and `tests/test_actions.py` assert the retry budget is
  passed, the thread-starter shortcut, and per-run memoization.

## References

- PR #4 (`fix/gmail-rate-limit`), merge commit `e6ceb08`.
