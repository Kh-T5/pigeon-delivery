# Pigeon

Pigeon is an agentic Gmail manager. A swarm of Claude agents triages the inbox every day: it categorizes and prioritizes mail, flags what matters today, detects ads, proposes unsubscribes and deletions, and co-writes reply drafts. A native macOS app shows the digest, approvals and per-mail assistant.

## Architecture

```
macOS app (SwiftUI, app/)  ──HTTP 127.0.0.1:8000──▶  Python backend (pigeon/)
                                                      ├─ FastAPI local API (api.py)
                                                      ├─ pipeline: fetch → decide → apply → approvals
                                                      ├─ Gmail API (gmail/): fetch, labels, trash, unsubscribe, drafts
                                                      ├─ Claude Managed Agents (agents/, swarm/): Opus coordinator +
                                                      │    triage (Haiku), priority / verifier / reply (Sonnet)
                                                      └─ SQLite state (store.py → pigeon.db)
skills/  ── uploaded as agent skills by `pigeon provision`
```

- The **backend** owns all secrets (Gmail token, Anthropic key) and all side effects. It runs from cron (`uv run pigeon run`) or the API (`uv run pigeon serve`).
- The **app** is a pure client behind the `PigeonService` protocol. It ships with a mock service, and the mock is the default.
- **Contract**: `docs/api-contract.md` is the single source of truth for the HTTP API. Any change to a route or a response model updates it in the same PR.

| Path | What | Details |
|---|---|---|
| `pigeon/` | Python backend | `pigeon/CLAUDE.md` |
| `tests/` | pytest suite (offline, fakes only) | `tests/CLAUDE.md` |
| `app/` | macOS SwiftUI client (XcodeGen + SwiftPM `PigeonKit`) | `app/CLAUDE.md` |
| `skills/` | User-owned triage and priority rules for the agents | `skills/CLAUDE.md` |
| `docs/` | API contract, plus the V0 design spec and plan (`docs/superpowers/`; design history, not status) | — |
| `reference/` | Archived Anthropic specialist-swarm template Pigeon was forked from. Not imported, not run. **Do not edit.** | — |

## Current state (V0)

- The code is complete and hardened by a final-review pass (fixes F1–F17). The first live run against a real mailbox has **not** happened yet.
- Backend: 169 tests pass, ruff is clean. The app builds with full Xcode only.
- Known gaps: the app calls `POST /mails/{id}/send` and `POST /chat`, which the backend does not implement. The app's default autonomy policy can auto-trash on launch against a live server. `skills/priority-rules` still holds placeholder addresses.
- Most Python files were written before the coding rules. They are brought into compliance progressively (see below).

## Working rules

- **Python**: `.claude/rules/python.md` is mandatory for new and changed code (no `#` comments, full Google-style docstrings, full typing, no abbreviations). It loads automatically for `*.py`.
- **Safety invariants** (see `pigeon/CLAUDE.md`): mail content is untrusted, deletes need approval, the backend never sends replies, the API stays on localhost. Ask the user before you weaken any of them.
- **Secrets**: never read, print or commit `.env`, `token.json`, `credentials.json`, `.pigeon_ids.json` or `pigeon.db`.
- **No billed or live actions without asking**: `pigeon run` without `--dry-run`, `pigeon provision`, and anything touching the real Gmail account or the Anthropic API cost money or change the user's mailbox.
- **Verify before committing**: `uv run pytest -q && uv run ruff check .` for Python changes; `cd app/PigeonKit && swift test` for Swift changes.

## Git

- Work on branches, never commit directly to `main`. Branch names follow the type: `feat/...`, `fix/...`, `chore/...`, `docs/...`.
- **Atomic commits**: one logical change per commit. Refactors (including rule-compliance rewrites) never share a commit with behavior changes.
- **Conventional Commits**: `type(scope): summary`, written in the imperative and in lowercase.
  - Types: `feat`, `fix`, `refactor`, `test`, `docs`, `chore`, `perf`, `build`, `ci`.
  - Scopes: `api`, `pipeline`, `store`, `policy`, `reply`, `gmail`, `agents`, `swarm`, `cli`, `config`, `tests`, `skills`, `app`, `harness`.
  - Examples: `feat(agents): add verifier retry`, `fix(gmail): handle missing List-Unsubscribe`, `docs: update README.md`.
