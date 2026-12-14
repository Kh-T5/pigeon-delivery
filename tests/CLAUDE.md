# tests/: backend test suite

pytest suite for `pigeon/`: 347 tests, all passing, about 2 s. Test files are Python, so `.claude/rules/python.md` applies to them too.

## Commands

- All: `uv run pytest -q`
- One file or test: `uv run pytest tests/test_pipeline.py::test_name -q`, or `-k <expr>`
- Lint: `uv run ruff check .`

Run the full suite and ruff before every commit that touches Python.

## Layout

One file per backend module: `test_<module>.py` covers `pigeon/<module>.py` (`test_actions`, `test_auth`, `test_fetch` cover `gmail/*`; `test_accounts` covers `accounts/*`; `test_factory`, `test_provider_gmail`, `test_provider_imap`, `test_message` and `test_unsubscribe` cover `providers/*`; `test_definitions` covers `agents/*`; `test_schema` and `test_swarm_run` cover `swarm/*`; `test_cli` covers the `accounts` subcommands and the CLI wiring; `test_api` drives FastAPI through `TestClient`).

`fixtures/`:
- `inbox.json`: a synthetic inbox (`MailItem`-shaped dicts) used by `test_pipeline.py` and `pigeon run --fixture`.
- `gmail_messages/*.json`: raw Gmail API payloads (plain, html_only, multipart_alternative, latin1, malformed, oneclick, get_only) used by `test_fetch.py`.

## Conventions

- **No network, ever.** Gmail and Anthropic go through hand-written fakes (`FakeClient`, `FakeGmail`, `FakeSwarm`, `FakeFetcher`, `FakeActions`, `FakeCreds`, `FakeProvider`) or `monkeypatch`. IMAP and SMTP go through `FakeImap`, `FakeImapConnection` and `FakeSmtp`. The real macOS Keychain is never touched: keyring is faked. No mocking library is used. Nothing enforces this automatically, so a new test that hits a real API is a bug.
- Every `Store` is built on `tmp_path`. Never touch the real `pigeon.db`, `accounts.json`, `tokens/` or `.env`.
- There is no `conftest.py`, so fixtures are duplicated across files. Moving shared fakes or the `store` fixture into `conftest.py` is welcome, as its own `test:` or `refactor(tests):` commit.
- Fake the seam that exists (`BatchRunner` Protocol, `Deps` in `api.py`). Do not patch deep internals.

## Gaps

- `cli.py` has tests only for the `accounts` subcommands; the run and approve paths are thin.
- No coverage measurement and no network guard (for example a socket-blocking fixture).
- No integration markers for live Gmail or Claude runs.
