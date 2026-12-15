# Pigeon

Pigeon is an agentic Gmail manager. A swarm of Claude agents triages the inbox every day: it categorizes and prioritizes mail, flags what matters today, detects ads, proposes unsubscribes and deletions, and co-writes reply drafts. A native macOS app shows the digest, approvals and per-mail assistant.

## Architecture

```
macOS app (SwiftUI, app/)  ──HTTP 127.0.0.1:8000──▶  Python backend (pigeon/)
                                                      ├─ FastAPI local API (api.py)
                                                      ├─ pipeline: fetch → decide → apply → approvals
                                                      ├─ Mail providers (providers/): one per account, Gmail API (gmail/) or IMAP/SMTP
                                                      ├─ Claude Managed Agents (agents/, swarm/): Opus coordinator +
                                                      │    triage (Haiku), priority / verifier / reply (Sonnet)
                                                      └─ SQLite state (store.py → pigeon.db)
skills/  ── uploaded as agent skills by `pigeon provision`
```

- The **backend** owns all secrets (Gmail OAuth tokens, IMAP passwords, Anthropic key) and all side effects. It runs from cron (`uv run pigeon run`) or the API (`uv run pigeon serve`).
- The **app** is a pure client behind the `PigeonService` protocol. It ships with a mock service, and the mock is the default.
- **Contract**: `docs/api-contract.md` is the single source of truth for the HTTP API. Any change to a route or a response model updates it in the same PR.

| Path | What | Details |
|---|---|---|
| `pigeon/` | Python backend | `pigeon/CLAUDE.md` |
| `tests/` | pytest suite (offline, fakes only) | `tests/CLAUDE.md` |
| `app/` | macOS SwiftUI client (XcodeGen + SwiftPM `PigeonKit`) | `app/CLAUDE.md` |
| `skills/` | User-owned triage and priority rules for the agents | `skills/CLAUDE.md` |
| `docs/` | API contract, plus the V0 design spec and plan (`docs/superpowers/`; design history, not status) | — |
| `docs/ADRs/` | Architecture Decision Records; start from `index.yml` | see "Architecture Decision Records" below |
| `reference/` | Archived Anthropic specialist-swarm template Pigeon was forked from. Not imported, not run. **Do not edit.** | — |

## Current state (V0)

- The code is complete and hardened by a final-review pass (fixes F1–F17). The first live run against a real mailbox has **not** happened yet.
- Multi-account (`feat/multi-account`): the backend manages any number of mail accounts. Providers are Gmail and generic IMAP/SMTP (iCloud with an app-specific password, or any IMAP host). One run fetches every account in parallel and sends all mail through the same swarm batches; one failing account makes the run `partial`. Accounts are managed with `pigeon accounts add|list|auth|remove`, which replaces `pigeon auth`. The multi-account code has **not** run against a live mailbox either.
- Database: a pre-multi-account `pigeon.db` (SQLite `user_version` below 2) is reset on first use. It is renamed to `pigeon.db.v1-<UTC stamp>.bak` and a fresh v2 database is created.
- Backend: 360 tests pass, ruff is clean. The app builds with full Xcode only.
- Known gaps: the app and the backend disagree on some routes (see `app/CLAUDE.md`). The app's default autonomy policy can auto-trash on launch against a live server.
- Most Python files were written before the coding rules. They are brought into compliance progressively (see below).

## Working rules

- **Python**: `.claude/rules/python.md` is mandatory for new and changed code (no `#` comments, full Google-style docstrings, full typing, no abbreviations). It loads automatically for `*.py`.
- **Safety invariants** (see `pigeon/CLAUDE.md`): mail content is untrusted, deletes need approval, the backend never sends replies, the API stays on localhost. Ask the user before you weaken any of them.
- **Secrets**: never read, print or commit `.env`, `tokens/`, `credentials.json`, `accounts.json`, `.pigeon_ids.json`, `pigeon.db` or `dry_runs/`. IMAP passwords live in the macOS Keychain (service `pigeon`), never in files.
- **No billed or live actions without asking**: `pigeon run` without `--dry-run`, `pigeon provision`, `pigeon accounts add|auth`, and anything touching a real mail account or the Anthropic API cost money or change the user's mailbox.
- **Verify before committing**: `uv run pytest -q && uv run ruff check .` for Python changes; `cd app/PigeonKit && swift test` for Swift changes. `scripts/check.sh` runs both, like CI (`--app` also builds the app, unsigned).

## Architecture Decision Records (`docs/ADRs/`)

Important architecture decisions are logged as ADRs. They explain *why* the code is the way it is.

- **Reading**: at the start of a task, read `docs/ADRs/index.yml` only. Open an ADR when its `topics` or `paths` match the code you are touching. Do not load every ADR. Respect accepted ADRs; ask the user before you go against one.
- **When to write one**: for a significant decision (architecture, a safety invariant, external API behavior, quota or cost, a cross-module contract), propose an ADR to the user. Write it only once they approve, in the same PR as the change.
- **File**: `docs/ADRs/NNNN-short-slug.md`, numbered sequentially (`0001`, `0002`, ...). It starts with YAML frontmatter, and only then the full record:
  ```yaml
  ---
  id: "NNNN"
  title: Short imperative title
  status: proposed | accepted | deprecated
  date: YYYY-MM-DD
  amended: []            # dates of each Amend section, oldest first
  topics: [keywords]
  paths: [code paths or globs it governs]
  summary: >-
    Two to four lines: the decision and why. Enough to decide whether to open the file.
  ---
  ```
  Body sections: `Context`, `Decision`, `Alternatives considered`, `Consequences`, `References`.
- **Index**: every ADR has an entry in `docs/ADRs/index.yml` (`id`, `file`, `title`, `status`, `date`, `amended`, `topics`, `paths`) mirroring its frontmatter. Update the index in the same commit as the ADR.
- **Changing a decision**: never rewrite an existing ADR's body. Append an `## Amend YYYY-MM-DD` section that says what changed and why, add that date to `amended` in the frontmatter and the index, and update `status`, `summary`, `topics` or `paths` if they changed.

## Git

- **Never commit on `main`.** No commit is ever made on `main`, not even a one-line docs fix. Every contribution, by a person or an agent, is made on its own branch and lands on `main` only through a pull request.
- Branch names follow the type: `feat/...`, `fix/...`, `chore/...`, `docs/...`.
- **Atomic commits**: one logical change per commit. Refactors (including rule-compliance rewrites) never share a commit with behavior changes.
- **Conventional Commits**: `type(scope): summary`, written in the imperative and in lowercase.
  - Types: `feat`, `fix`, `refactor`, `test`, `docs`, `chore`, `perf`, `build`, `ci`.
  - Scopes: `api`, `pipeline`, `store`, `policy`, `reply`, `gmail`, `accounts`, `providers`, `agents`, `swarm`, `cli`, `config`, `tests`, `skills`, `app`, `harness`.
  - Examples: `feat(agents): add verifier retry`, `fix(gmail): handle missing List-Unsubscribe`, `docs: update README.md`.
