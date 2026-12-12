---
id: "0002"
title: Stop runs on Anthropic account errors and report run progress and cost
status: accepted
date: 2026-12-12
amended: []
topics: [anthropic, billing, credit, errors, swarm, pipeline, cli, progress, cost, exit-code, dry-run]
paths:
  - pigeon/swarm/run.py
  - pigeon/pipeline.py
  - pigeon/cli.py
summary: >-
  A credit, authentication or permission error from the Anthropic API (HTTP refusal or
  in-session billing_error) raises SwarmAccountError: the run stops, the remaining mails stay
  undecided, the run is closed `failed`, and `pigeon run` exits 1. Runs log timestamped
  fetch and per-batch progress with the batch list cost. A 40-mail batch costs about $1.30-1.75
  and takes 4-6 minutes; dry runs pay again every time.
---

# ADR 0002: Stop runs on Anthropic account errors and report run progress and cost

## Context

The first real dry run, once the Gmail rate limit was fixed (ADR 0001), looked hung. It
fetched 148 mails in about 75 s, then ran 4 batches of up to 40 mails, one after another:

| Batch | Duration | List cost | Outcome |
|---|---|---|---|
| 1 | 4 min 25 s | $1.51 | ok |
| 2 | 6 min 30 s | $1.74 | ok |
| 3 | 5 min 05 s | $1.30 | ok |
| 4 | 2 min 40 s | $0.82 | `session.error` `billing_error`, then idle `retries_exhausted` |

Most of each batch is the Opus coordinator reasoning before it delegates (about 2.5 to
3 minutes). The CLI printed only agent thread events, so about 18 minutes passed with
almost no output.

Batch 4 failed because the Anthropic credit balance ran out. The runner treated
`retries_exhausted` as a format problem and sent a pointless "Your output was rejected"
correction prompt. The pipeline would have tried every later batch, and each one fails
the same way. Once the balance is already zero, the error is not a session event at all:
`sessions.create` raises HTTP 400 `invalid_request_error` with the message "Your credit
balance is too low to access the Anthropic API". The pipeline's generic `except Exception`
swallowed it batch after batch. The run was then closed `partial`, and the CLI exited 0.

Dry runs never record decisions in the real store, so every dry run pays again for the
same mails.

## Decision

1. **Account errors are fatal for the run.** `pigeon.swarm.run.SwarmAccountError` is
   raised when:
   - a `session.error` event has `error.type` in `FATAL_ERROR_TYPES`
     (`billing_error`, `authentication_error`, `permission_error`), raised from
     `SwarmRunner._turn` before any correction prompt is sent; or
   - any Anthropic API call in a batch raises `APIStatusError` that `is_account_error`
     accepts: `AuthenticationError`, `PermissionDeniedError`, a body `error.type` in
     `FATAL_ERROR_TYPES`, or a message that mentions "credit balance".
2. **The pipeline stops.** `run_pipeline` catches `SwarmAccountError` before its generic
   handler. It marks the failing batch and every remaining mail undecided, sends no
   further batch, and closes the run `failed` with a digest that starts with
   `Run stopped: <message>`. Other batch errors keep the old behavior: that batch is
   undecided and the run continues, ending `partial`.
3. **The status is exposed.** `RunSummary.status` (`ok`, `partial` or `failed`) is part of
   the `POST /runs` response (see `docs/api-contract.md`). `pigeon run` exits 1 when the
   status is `failed` (`cli.run_exit_code`), so cron sees the failure. A `partial` run
   still exits 0, because its undecided mails are retried on the next run.
4. **Progress and cost are visible.** `pigeon run` sends the `pigeon` logger's INFO lines
   to stderr with timestamps: the fetch mode and window, then the number of mails fetched
   and the time taken, then `batch i/N started` and `batch i/N finished in Xs: d decided,
   u undecided`. `SwarmRunner` remembers the last `session.usage` list cost and prints
   `[cost] batch list cost $X.YY` after each batch. Other libraries' loggers keep their
   default verbosity.

## Alternatives considered

- **Pre-flight credit check before fetching.** The API has no cheap balance endpoint, and
  the first `sessions.create` fails fast anyway.
- **Treat every `retries_exhausted` as fatal.** Too broad: it also covers transient
  model errors, which the existing correction retry may recover from.
- **Run batches in parallel** (for example 3 at a time) to cut a 20-minute backfill to
  about 7 minutes. Deferred: it is independent of correctness and needs its own
  rate-limit thinking. A good candidate for a later ADR.

## Consequences

- A run with no credit stops on batch 1 within a second of the fetch, at no cost, and
  prints the reason. Exit code 1.
- Partial results of earlier batches in the same run are kept: their decisions are saved,
  and applied on a live run.
- Budget reasoning: a 40-mail batch is about $1.30-1.75 at list price (the session cap
  `session_budget_cents` is 300 per batch). A full backfill of about 150-200 mails is
  about $6-9 per run, live or dry. Cap test runs with `PIGEON_BACKFILL_MAX=40` (one batch).
- The "credit balance" substring match depends on the API's wording. If the wording
  changes, the error falls back to the old per-batch handling (the run ends `partial`),
  not to a crash. `tests/test_swarm_run.py` pins the current message.
- `RunSummary` gained a field. The Swift client ignores unknown keys.

## References

- ADR 0001 (Gmail rate limits), which made the swarm phase reachable.
- Validation: three dry runs on 2026-12-12 with zero credit. The last one stopped on
  batch 1 with `Run stopped: 400 Your credit balance is too low...`.
