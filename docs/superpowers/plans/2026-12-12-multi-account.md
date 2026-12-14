# Multi-Account Mail Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The backend reads every registered mail account (several Gmail accounts plus IMAP accounts such as iCloud), triages all their mail together in one run, tags every mail, approval and action with its origin account so the app can filter by it, and saves reply drafts in whichever account the user picks.

**Architecture:** A `MailProvider` protocol (`pigeon/providers/`) hides each service. `GmailProvider` wraps the existing `gmail/` code, and `ImapProvider` uses the stdlib `imaplib`/`smtplib`. Accounts are listed in a gitignored `accounts.json` registry managed by `pigeon accounts ...`. Gmail tokens live in `tokens/<id>.json`, IMAP passwords in the macOS Keychain. Mail IDs become `<account_id>:<native_id>`, so the store, swarm, approvals and chat stay keyed by one global string. The pipeline fetches all accounts in parallel, merges the mail into one work list and routes each action back to the owning provider.

**Tech Stack:** Python 3.12, uv, FastAPI, pydantic 2, SQLite, google-api-python-client, stdlib `imaplib`/`smtplib`/`email`, `keyring` (new), pytest, ruff.

**Spec:** the user's request (2026-12-12) plus the "Design decisions" section below, which records the answers to three clarifying questions. Microsoft Graph is out of scope: a follow-up plan adds it as a third `MailProvider`.

## Design decisions (the spec)

1. **Providers now:** Gmail (any number of accounts) and generic IMAP/SMTP (iCloud with an app-specific password, or any IMAP host). Microsoft later.
2. **Registry:** `accounts.json` (path `PIGEON_ACCOUNTS_PATH`, default `accounts.json`, gitignored, mode 0600). It holds ids, provider, address, display name and IMAP host settings, and **no secrets**. It is managed only by `pigeon accounts add|list|auth|remove`. The API exposes `GET /accounts` read-only.
3. **Secrets:** Gmail OAuth tokens go in `tokens/<account_id>.json` (dir `PIGEON_TOKENS_DIR`, default `tokens/`, mode 0700, files 0600). All Gmail accounts share one `credentials.json` OAuth client. IMAP passwords go in the macOS Keychain through `keyring`, with service `"pigeon"` and username = account id.
4. **Identity:** `account_id` matches `^[a-z0-9][a-z0-9-]{0,31}$`. `MailItem.id == f"{account_id}:{native_id}"`. Gmail's native id is the Gmail message id. IMAP's native id is `f"{uidvalidity}.{uid}"` for the INBOX.
5. **Database:** reset, not migrate. A pre-multi-account `pigeon.db` (SQLite `user_version` < 2) is renamed to `pigeon.db.v1-<UTC stamp>.bak` and a fresh v2 database is created.
6. **One merged run:** a single run fetches every account in parallel and sends all mail through the same swarm batches. One account failing (auth, network) never blocks the others. It makes the run `partial` and is reported per account.
7. **Per-account fetch window:** each account has its own sync watermark. An account with no watermark gets the 30-day backfill, even when other accounts are already incremental.
8. **Cross-account safety:** `user_has_sent_to_sender` is true when **any** registered account has sent to the sender (stricter unsubscribe gate). Unsubscribed senders are tracked **per account** (each address is subscribed separately).
9. **Drafts:** `POST /mails/{id}/draft` takes an optional `account_id`, which defaults to the mail's own account. The draft is saved in the chosen account with `From` = that account's address, `In-Reply-To`/`References` from the original, and a provider thread id only when the chosen account is the mail's own account. The backend still never sends a reply.
10. **Filtering:** `MailOut`, `Approval` and `ActionRecord` expose `account_id`. `GET /mails`, `/digest/today`, `/approvals` and `/actions` accept a repeatable `?account=` filter. The swarm batch message carries `"account"` per mail. Agent definitions are unchanged, so no re-provisioning is needed.
11. **Non-goals:** de-duplicating a mail that reached two of the user's accounts (each copy is triaged and acted on in its own account), per-account chat context, Microsoft Graph, and app (Swift) changes.

## Global Constraints

- Python code follows `.claude/rules/python.md`: no `#` comments, full Google-style docstrings, full typing, no abbreviations. A function you touch becomes compliant. Compliance rewrites are `refactor(...)` commits, separate from behavior commits.
- Tests never touch the network, the real Keychain, `pigeon.db`, `accounts.json`, `tokens/` or `.env`. IMAP, SMTP, Gmail, keyring and Anthropic go through hand-written fakes or `monkeypatch`. No mocking library.
- Never run `pigeon provision`, `pigeon run` without `--fixture`, `pigeon accounts add/auth`, or anything else that talks to a real mailbox or the Anthropic API.
- Safety invariants stay: mail content is untrusted, deletes need approval, the only mail the backend sends is a mailto unsubscribe (through Gmail, or SMTP for IMAP accounts), drafts are never sent, and the API binds to 127.0.0.1 only.
- IMAP reads use `BODY.PEEK[]` and `readonly=True` selects. Fetching must never change the `\Seen` state.
- Verify before every commit: `uv run pytest -q && uv run ruff check .`
- Branch `feat/multi-account` off `main`. Conventional Commits, lowercase and imperative. New scopes `accounts` and `providers` are allowed (Task 11 registers them in `CLAUDE.md`).
- Leave the user's uncommitted change in `skills/priority-rules/SKILL.md` alone.
- Never edit `reference/`. Never read `.env`. `.env.example` holds no secrets and may be edited with Read/Edit (Task 11 only).

## Review Focus

1. **One account down while the others work:** an expired Gmail token or a failed IMAP login on one account still triages the other accounts. The run is `partial`, `RunSummary.accounts` names the failing account and its reason, and that account's watermark does not advance. (Task 7)
2. **Account added after months of runs:** the new account gets the 30-day backfill, and the old accounts stay incremental. (Task 7)
3. **Account removed while its mails and approvals remain:** reads and filters still work. Applying its decisions is skipped and they stay unapplied, not lost. Approving one of its approvals returns 503 and the approval stays `pending`. (Tasks 7, 10)
4. **Reply from a different account:** the draft lands in the chosen account, with that account's `From`, `In-Reply-To` set, and no foreign thread id. (Tasks 5, 8, 10)
5. **IMAP mailbox renumbered (UIDVALIDITY changed) between fetch and approval:** no action touches any message. The action is logged `failed` with "UIDVALIDITY". (Task 8)

---

## Orchestration

Dependency waves. Tasks in one wave touch disjoint files and may run in parallel.

| Wave | Tasks | Depends on | Complexity |
|---|---|---|---|
| 1 | T1 Mail identity ∥ T3 Accounts registry | — | T1 medium (broad, mechanical), T3 low |
| 2 | T2 Store v2 | T1 | medium |
| 3 | T4 Provider-neutral message layer + protocol | T1, T2, T3 | medium |
| 4 | T5 Gmail provider ∥ T6 IMAP read | T4 | T5 medium, T6 high |
| 5 | T7 Multi-account pipeline ∥ T8 IMAP write | T5 (T7), T6 (T8) | high, high |
| 6 | T9 Wiring: factory, auth, config, CLI | T7, T8 | high |
| 7 | T10 HTTP surface + contract | T9 | medium |
| 8 | T11 Docs | T10 | low |

Orchestrator rules:
- Create `feat/multi-account` once. Run a parallel wave with each subagent in its own worktree (`isolation: "worktree"`, based on the branch tip). Each subagent runs `uv sync` first, then commits in its worktree. The orchestrator cherry-picks the commits onto `feat/multi-account` in task-number order and runs the full verify command after each wave.
- A subagent's prompt contains: Global Constraints, Design decisions, and **only its own task section** (Files, Interfaces, Steps). It reads only the files listed in its task, plus what those import.
- Parallel tasks never edit `tests/conftest.py`. Each keeps its fakes in its own test file.
- The interim constant `INTERIM_ACCOUNT_ID` (T1) lets the single-Gmail CLI/API keep working until T9 removes it. Grep for it at the end: zero hits expected.

---

### Task 1: Mail identity (account-scoped ids)

**Files:**
- Modify: `pigeon/swarm/schema.py`, `pigeon/gmail/fetch.py` (`parse_message`, `GmailFetcher.__init__`), `pigeon/gmail/actions.py` (`label_category`, `flag_important`, `trash`), `pigeon/pipeline.py` (call sites), `pigeon/swarm/run.py` (`build_batch_message`), `pigeon/api.py` and `pigeon/cli.py` (pass the interim account id)
- Modify: `tests/fixtures/inbox.json` and every test that builds a `MailItem` or calls the changed methods
- Test: `tests/test_schema.py`, `tests/test_fetch.py`, `tests/test_actions.py`, `tests/test_swarm_run.py`

**Interfaces:**
- Produces (in `pigeon/swarm/schema.py`):
  - `ACCOUNT_ID_PATTERN: str = r"^[a-z0-9][a-z0-9-]{0,31}$"`
  - `INTERIM_ACCOUNT_ID: str = "gmail"`, with a docstring note that it is removed by T9
  - `make_mail_id(account_id: str, native_id: str) -> str` → `"work:abc"`
  - `split_mail_id(mail_id: str) -> tuple[str, str]`: splits on the **first** `:`, and raises `ValueError` when there is none
  - `MailItem` gains `account_id: str` (pattern-validated) and `native_id: str`. A `model_validator(mode="after")` raises when `id != make_mail_id(account_id, native_id)`.
- Produces: `parse_message(raw: dict, account_id: str, user_email: str, body_limit: int) -> MailItem` and `GmailFetcher(service, store, account_id: str, user_email: str, body_limit: int, lock=None)`
- Produces: `GmailActions.label_category(mail: MailItem, category: Category) -> bool`, `flag_important(mail: MailItem) -> bool` and `trash(mail: MailItem) -> bool`. Gmail API calls use `mail.native_id`, and `store.log_action` uses `mail.id`. `unsubscribe` and `create_draft` already take a `MailItem` and switch to `native_id` for API calls.
- Produces: each item of `build_batch_message` gains `"account": mail.account_id`.

- [ ] **Step 1: Write the failing tests**

```python
def test_make_and_split_mail_id_round_trip() -> None:
    assert make_mail_id("work", "abc") == "work:abc"
    assert split_mail_id("work:a:b") == ("work", "a:b")

def test_split_mail_id_rejects_missing_separator() -> None:
    with pytest.raises(ValueError):
        split_mail_id("abc")

def test_mail_item_rejects_id_mismatch() -> None: ...       # id="work:x", native_id="y" -> ValidationError
def test_mail_item_rejects_bad_account_id() -> None: ...    # account_id="Work!" -> ValidationError
def test_parse_message_scopes_id_to_account() -> None: ...  # plain.json, "work" -> id "work:<raw id>", native_id raw id
def test_trash_calls_gmail_with_native_id() -> None: ...    # mail "work:m1" -> fake Gmail saw id "m1"; action_log mail_id "work:m1"
def test_batch_message_includes_account() -> None: ...      # item["account"] == "work"
```

- [ ] **Step 2: Run them and confirm they fail:** `uv run pytest tests/test_schema.py tests/test_fetch.py tests/test_actions.py tests/test_swarm_run.py -q`. Expected: FAIL (ImportError / TypeError).
- [ ] **Step 3: Implement the interfaces above.** Rewrite `tests/fixtures/inbox.json`: m01–m06 get `account_id "work"` and m07–m12 get `"home"`, with `native_id "mNN"` and `id "<account>:mNN"`. Update `CANNED` and the other tests to the new ids. `api.build_deps` and `cli._cmd_run` pass `INTERIM_ACCOUNT_ID` to `GmailFetcher`.
- [ ] **Step 4: Verify:** `uv run pytest -q && uv run ruff check .`. Expected: all pass.
- [ ] **Step 5: Commit:** `feat(swarm): scope mail ids to an account`

---

### Task 2: Store v2 (reset, account columns, per-account state)

**Files:**
- Modify: `pigeon/store.py`, `pigeon/pipeline.py` (one call: `was_unsubscribed`), `pigeon/gmail/actions.py` (one call: `mark_unsubscribed`), `.gitignore` (`pigeon.db.v1-*.bak`)
- Test: `tests/test_store.py`

**Interfaces:**
- Consumes: `split_mail_id`, `MailItem.account_id` (T1)
- Produces:
  - `SCHEMA_VERSION: int = 2`, stored in `PRAGMA user_version`
  - `Store(path)`: when `path` is an existing file with a `mails` table and `user_version < 2`, the old connection is closed, the file is renamed to `<name>.v1-<%Y%m%dT%H%M%SZ>.bak` in the same directory, a warning is logged, and a fresh database is created. `:memory:` is never renamed. The old `applied` ALTER migration is removed, because the fresh schema has the column.
  - `mails` gains `account_id TEXT NOT NULL`, plus an index on `(account_id, date)`
  - `list_mails(flagged=None, category=None, since=None, account_ids: list[str] | None = None)`: `None` or empty means all accounts
  - `unsubscribed_senders` PK `(account_id, addr)`: `was_unsubscribed(account_id: str, address: str) -> bool` and `mark_unsubscribed(account_id: str, address: str) -> None`
  - Table `account_sync(account_id TEXT PRIMARY KEY, synced_at TEXT NOT NULL)`: `get_account_synced_at(account_id: str) -> datetime | None` and `set_account_synced_at(account_id: str, at: datetime) -> None`
  - `Approval.account_id: str` and `ActionRecord.account_id: str`, both derived from `mail_id` on read
  - `list_approvals(status="pending", account_ids: list[str] | None = None)` and `list_actions(limit=100, account_ids: list[str] | None = None)`. They filter on the mail-id prefix in SQL (`substr(mail_id, 1, instr(mail_id, ':') - 1) IN (...)`).
  - `sent_cache` stays global by address. A positive result from any account counts (decision 8).

- [ ] **Step 1: Write the failing tests**

```python
def test_fresh_store_has_schema_version_2(tmp_path: Path) -> None: ...
def test_v1_database_is_moved_aside(tmp_path: Path) -> None:
    ...  # build pigeon.db with the old mails table, user_version 0; Store(path)
    assert list(tmp_path.glob("pigeon.db.v1-*.bak"))
    assert not store.has_any_mail()
def test_memory_store_is_never_renamed() -> None: ...
def test_list_mails_filters_by_account_ids(tmp_path: Path) -> None: ...   # work + home mails; ["home"] -> home only; None -> both
def test_unsubscribed_is_per_account(tmp_path: Path) -> None: ...         # mark ("work","a@x.com"); was_unsubscribed("home","a@x.com") is False
def test_account_synced_at_round_trip(tmp_path: Path) -> None: ...        # None first, then the value set
def test_approval_and_action_expose_account_id(tmp_path: Path) -> None: ...
def test_list_approvals_and_actions_filter_by_account(tmp_path: Path) -> None: ...
def test_snapshot_keeps_schema_version(tmp_path: Path) -> None: ...
```

- [ ] **Step 2: Confirm they fail:** `uv run pytest tests/test_store.py -q`
- [ ] **Step 3: Implement.** Bring `store.py` to rule compliance first, as a separate `refactor(store): ...` commit, then make the behavior change. Update the two callers to pass `mail.account_id`.
- [ ] **Step 4: Verify:** `uv run pytest -q && uv run ruff check .`
- [ ] **Step 5: Commit:** `refactor(store): ...` (if made), then `feat(store): add per-account state and reset v1 databases`

---

### Task 3: Accounts registry, secrets, settings

**Files:**
- Create: `pigeon/accounts/__init__.py`, `pigeon/accounts/model.py`, `pigeon/accounts/registry.py`, `pigeon/accounts/secrets.py`, `pigeon/accounts/errors.py`
- Modify: `pigeon/config.py` (add fields only), `pyproject.toml` + `uv.lock` (`uv add keyring`), `.gitignore` (`accounts.json`, `tokens/`)
- Test: `tests/test_accounts.py`, `tests/test_config.py`

**Interfaces:**
- Produces (`model.py`):
  - `ProviderKind = Literal["gmail", "imap"]`
  - `ImapSettings(BaseModel)`: `imap_host: str`, `imap_port: int = 993`, `smtp_host: str`, `smtp_port: int = 587`, `username: str`, and `sent_folder`, `trash_folder`, `drafts_folder`, `archive_folder: str | None = None` (`None` means detect through SPECIAL-USE)
  - `Account(BaseModel)`: `id: str` (validated with the literal `r"^[a-z0-9][a-z0-9-]{0,31}$"`: T1 runs in parallel, so T4 replaces this literal with an import of `ACCOUNT_ID_PATTERN` from `pigeon/swarm/schema.py`), `provider: ProviderKind`, `address: str` (lowercased), `display_name: str = ""`, `imap: ImapSettings | None = None`. A validator requires `imap` when `provider == "imap"` and forbids it for `"gmail"`.
- Produces (`registry.py`): `AccountRegistry(path: Path)` with `load() -> list[Account]` (a missing file gives `[]`), `get(account_id) -> Account | None`, `add(account) -> None`, `remove(account_id) -> Account` (`KeyError` when unknown), and `AccountRegistryError(ValueError)` for invalid JSON, a duplicate id, or a duplicate `(provider, address)`. The file format is `{"version": 1, "accounts": [...]}`. Writes are atomic (temporary file + `os.replace`), mode 0600.
- Produces (`errors.py`): `AuthRequired(RuntimeError)` with `__init__(self, account_id: str = "", message: str = "")`. The default message is ``run `pigeon accounts auth <account_id>` first``.
- Produces (`secrets.py`): `KEYRING_SERVICE = "pigeon"`, `get_imap_password(account_id: str) -> str` (raises `AuthRequired` when missing), `set_imap_password(account_id: str, password: str) -> None`, `delete_imap_password(account_id: str) -> None` (a missing entry is ignored)
- Produces (`config.py`): `Settings.accounts_path: Path = Path("accounts.json")` and `Settings.tokens_dir: Path = Path("tokens")`. `token_path`/`user_email` stay until T9.

- [ ] **Step 1: Write the failing tests**

```python
def test_registry_missing_file_is_empty(tmp_path: Path) -> None: ...
def test_registry_add_then_load_round_trip(tmp_path: Path) -> None: ...   # also: stat mode & 0o777 == 0o600
def test_registry_rejects_duplicate_id(tmp_path: Path) -> None: ...
def test_registry_rejects_duplicate_provider_address(tmp_path: Path) -> None: ...
def test_registry_remove_unknown_raises_key_error(tmp_path: Path) -> None: ...
def test_registry_invalid_json_raises_registry_error(tmp_path: Path) -> None: ...
def test_imap_account_requires_imap_settings() -> None: ...
def test_gmail_account_forbids_imap_settings() -> None: ...
def test_account_address_is_lowercased() -> None: ...
def test_get_imap_password_missing_raises_auth_required(monkeypatch: pytest.MonkeyPatch) -> None:
    ...  # keyring.get_password -> None; message contains "pigeon accounts auth home"
def test_set_imap_password_uses_pigeon_service(monkeypatch: pytest.MonkeyPatch) -> None: ...
def test_settings_reads_accounts_path_and_tokens_dir(monkeypatch: pytest.MonkeyPatch) -> None: ...
```

- [ ] **Step 2: Confirm they fail:** `uv run pytest tests/test_accounts.py tests/test_config.py -q`
- [ ] **Step 3: Implement.** Run `uv add keyring`. Monkeypatch `keyring.get_password` / `set_password` / `delete_password` in the tests, so the real Keychain is never touched.
- [ ] **Step 4: Verify:** `uv run pytest -q && uv run ruff check .`
- [ ] **Step 5: Commit:** `feat(accounts): add account registry and keychain secrets`

---

### Task 4: Provider-neutral message layer and `MailProvider` protocol

**Files:**
- Create: `pigeon/providers/__init__.py`, `pigeon/providers/message.py`, `pigeon/providers/unsubscribe.py`, `pigeon/providers/base.py`
- Modify: `pigeon/gmail/fetch.py` and `pigeon/gmail/actions.py` (import the moved helpers, and `GmailActions.unsubscribe` delegates to `run_unsubscribe`), `pigeon/accounts/model.py` (import `ACCOUNT_ID_PATTERN`)
- Test: `tests/test_message.py`, `tests/test_unsubscribe.py`, plus import updates in `tests/test_fetch.py` and `tests/test_actions.py`

**Interfaces:**
- Consumes: `Account` (T3), `MailItem`/`Category`/`UnsubscribeInfo` (T1)
- Produces (`message.py`, moved from `gmail/fetch.py` with the abbreviated name fixed): `normalize_address(value: str) -> tuple[str, str]` (was `normalize_addr`, every caller updated), `parse_list_unsubscribe(header, post_header) -> UnsubscribeInfo | None`, and `html_to_text(html: str) -> str`. New:
  - `build_reply_message(reply_to: MailItem, body: str, from_address: str | None) -> EmailMessage`: `To` = `reply_to.from_addr`, `From` only when given, `Subject` = `"Re: " + subject` unless it already starts with `re:` (case-insensitive), and `In-Reply-To`/`References` = `message_id_header` when present
  - `build_unsubscribe_message(mailto: str, from_address: str | None) -> EmailMessage`: moved from `GmailActions._send_unsubscribe_mail`. It keeps the same address validation (raises `ValueError`), a fixed subject `"unsubscribe"` and an empty body.
- Produces (`unsubscribe.py`):

```python
@dataclass(frozen=True)
class UnsubscribeOutcome:
    method: Literal["one-click", "mailto", "get"] | None
    skip_reason: str = ""

def run_unsubscribe(
    info: UnsubscribeInfo | None,
    http: httpx.Client,
    send_message: Callable[[EmailMessage], None],
    allow_get: bool,
    from_address: str | None = None,
) -> UnsubscribeOutcome: ...
```

  The order is the current one (one-click POST, then mailto, then GET only with `allow_get`). The skip reasons are the current strings, verbatim. Errors propagate: `httpx.HTTPError`, `ValueError`, `HeaderParseError`, and whatever `send_message` raises.
- Produces (`base.py`):

```python
@runtime_checkable
class MailProvider(Protocol):
    account: Account
    def fetch_recent(self, lookback_hours: int, max_results: int) -> list[MailItem]: ...
    def has_sent_to(self, address: str) -> bool: ...
    def prepare(self) -> None: ...
    def label_category(self, mail: MailItem, category: Category) -> bool: ...
    def flag_important(self, mail: MailItem) -> bool: ...
    def unsubscribe(self, mail: MailItem, allow_get: bool = False) -> bool: ...
    def trash(self, mail: MailItem) -> bool: ...
    def create_draft(self, reply_to: MailItem, body: str) -> str | None: ...

ProviderSet = dict[str, MailProvider]
```

  The docstring contract, which T5, T6 and T8 implement:
  - `fetch_recent` leaves `signals.user_has_sent_to_sender = False`. The pipeline fills it across accounts.
  - Mutating methods never raise for provider or network errors. They log `failed` through `store.log_action(mail.id, ...)` and return `False`.
  - A successful `unsubscribe` calls `store.mark_unsubscribed(mail.account_id, mail.from_addr)` and then archives.
  - `create_draft` saves the draft in `self.account` with `From = account.address`. It passes a thread id only when `reply_to.account_id == account.id`. It never sends.
  - `prepare` may raise. It is called once per live run before any mutation.

- [ ] **Step 1: Write the failing tests**

```python
def test_build_reply_message_headers() -> None: ...                 # To, From, "Re: Q4", In-Reply-To, References
def test_build_reply_message_keeps_existing_re_prefix() -> None: ... # "RE: x" stays "RE: x"
def test_build_reply_message_without_message_id() -> None: ...       # no In-Reply-To header
def test_build_unsubscribe_message_rejects_header_injection() -> None: ...  # "mailto:a@b.com%0d%0aBcc:x@y.com" -> ValueError
def test_build_unsubscribe_message_is_fixed() -> None: ...           # subject "unsubscribe", empty body
def test_run_unsubscribe_one_click_posts_form() -> None: ...         # method "one-click"; POST data {"List-Unsubscribe": "One-Click"}
def test_run_unsubscribe_mailto_calls_send_message_once() -> None: ...
def test_run_unsubscribe_plain_https_needs_allow_get() -> None: ...  # skip_reason "only a plain https link, which requires approval (allow_get)"
def test_run_unsubscribe_without_header_skips() -> None: ...         # skip_reason "no List-Unsubscribe header"
def test_run_unsubscribe_get_when_allowed() -> None: ...
```

- [ ] **Step 2: Confirm they fail:** `uv run pytest tests/test_message.py tests/test_unsubscribe.py -q`
- [ ] **Step 3: Move the helpers (no behavior change)** and have `GmailActions.unsubscribe` delegate to `run_unsubscribe(..., from_address=None)`. The existing `tests/test_actions.py` unsubscribe tests must pass unchanged apart from imports. Commit `refactor(providers): move provider-neutral mail helpers out of gmail`.
- [ ] **Step 4: Add `build_reply_message` and `base.py`.** Also replace the duplicated account-id regex in `pigeon/accounts/model.py` with an import of `ACCOUNT_ID_PATTERN`. Verify with `uv run pytest -q && uv run ruff check .`.
- [ ] **Step 5: Commit:** `feat(providers): add mail provider protocol and reply builder`

---

### Task 5: Gmail provider

**Files:**
- Create: `pigeon/providers/gmail.py`
- Modify: `pigeon/gmail/fetch.py` (`fetch_recent` no longer calls `has_sent_to`), `pigeon/gmail/actions.py` (`create_draft` signature)
- Test: `tests/test_provider_gmail.py`, `tests/test_fetch.py`, `tests/test_actions.py`

**Interfaces:**
- Consumes: `MailProvider`, `build_reply_message` (T4), `Account` (T3)
- Produces: `GmailProvider(account: Account, service: Any, store: Store, http: httpx.Client, body_limit: int)`. It satisfies `MailProvider`. It builds one `GmailFetcher` and one `GmailActions` that share a single `threading.RLock`. `prepare()` calls `ensure_labels()`.
- Produces: `GmailActions.create_draft(reply_to: MailItem, body: str, from_address: str, thread_id: str | None) -> str | None`. The message comes from `build_reply_message`, and `threadId` is included only when `thread_id` is not `None`.

- [ ] **Step 1: Write the failing tests** (reuse the fake Gmail service shape from `tests/test_actions.py`, copied into this file)

```python
def test_gmail_provider_satisfies_protocol() -> None:
    assert isinstance(provider, MailProvider)
def test_fetch_recent_leaves_sent_signal_false() -> None: ...       # no "in:sent" query issued
def test_create_draft_same_account_uses_thread_id() -> None: ...    # body["message"]["threadId"] == mail.thread_id; From == account.address
def test_create_draft_other_account_omits_thread_id() -> None: ...  # reply_to.account_id "home", provider "work": no threadId, In-Reply-To kept
def test_prepare_creates_pigeon_labels() -> None: ...
```

- [ ] **Step 2: Confirm they fail:** `uv run pytest tests/test_provider_gmail.py -q`
- [ ] **Step 3: Implement.** Adjust the existing fetch tests that asserted the sent lookup inside `fetch_recent`.
- [ ] **Step 4: Verify:** `uv run pytest -q && uv run ruff check .`
- [ ] **Step 5: Commit:** `feat(providers): add gmail provider`

---

### Task 6: IMAP provider: connection, folders, read side

**Files:**
- Create: `pigeon/providers/imap.py`
- Test: `tests/test_provider_imap.py` (contains `FakeImap`, which mimics `imaplib` return shapes: `("OK", [b"..."])`, FETCH tuples `(b'1 (UID 42 FLAGS (\\Seen) BODY[] {n}', raw_bytes)`, and `response("UIDVALIDITY") -> ("UIDVALIDITY", [b"777"])`)

**Interfaces:**
- Consumes: `MailProvider` contract, `normalize_address`, `parse_list_unsubscribe`, `html_to_text` (T4), `Account`/`ImapSettings` (T3), `make_mail_id` (T1)
- Produces:
  - `open_imap(account: Account, password: str) -> imaplib.IMAP4`: `IMAP4_SSL(host, port)` + `login(username, password)`
  - `open_smtp(account: Account, password: str) -> smtplib.SMTP`: `SMTP(host, port)` + `starttls()` + `login`
  - `ImapProvider(account: Account, connect: Callable[[], imaplib.IMAP4], smtp_connect: Callable[[], smtplib.SMTP], store: Store, http: httpx.Client, body_limit: int, now: Callable[[], datetime] = <UTC now>)`. It opens one lazy IMAP connection guarded by an `RLock`. On `imaplib.IMAP4.abort` or `OSError` it reconnects once and retries the command.
  - `resolve_folder(role: Literal["sent", "trash", "drafts", "archive"]) -> str | None`: the `ImapSettings` override wins. Otherwise it reads the `LIST "" "*"` SPECIAL-USE attribute (`\Sent`, `\Trash`, `\Drafts`, `\Archive`). The result is cached per instance.
  - `imap_date(day: date) -> str` → `"01-Dec-2026"`, using English month names that do not depend on the locale
  - `fetch_recent`: `select("INBOX", readonly=True)`, read UIDVALIDITY, `uid("SEARCH", None, "SINCE", imap_date(cutoff.date()))`, keep the `max_results` highest UIDs, then one `uid("FETCH", uid, "(FLAGS BODY.PEEK[])")` per UID. The message is parsed with `email.message_from_bytes(raw, policy=email.policy.default)`, and mails dated before the exact cutoff are dropped. Fields:
    - `native_id`: `f"{uidvalidity}.{uid}"`
    - `thread_id`: the first id in `References`, else `In-Reply-To`, else the mail's own `Message-ID`, else `native_id`
    - `labels`: `"INBOX"` plus the flag strings
    - `snippet`: the first 200 characters of the body
    - `body`: the plain part, or `html_to_text` of the HTML part, truncated to `body_limit`
    - `signals`: `user_in_to` comes from `account.address`, and `thread_started_by_user` is `False` (a documented limitation)
  - `has_sent_to(address)`: an address that fails the safe-address regex returns `True` (fail-safe). A positive `sent_cache` hit returns `True`. A missing sent folder returns `True` (fail-safe). Otherwise it runs `select(sent, readonly=True)` + `uid("SEARCH", None, "TO", f'"{address}"')` and caches only positive results.
  - The mutating methods are stubs that raise `NotImplementedError` until T8.

- [ ] **Step 1: Write the failing tests**

```python
def test_fetch_recent_builds_scoped_ids() -> None: ...            # id "home:777.42", native_id "777.42", account_id "home"
def test_fetch_recent_drops_mail_before_exact_cutoff() -> None: ...
def test_fetch_recent_keeps_newest_uids_up_to_max() -> None: ...
def test_fetch_recent_never_marks_read() -> None: ...             # every FETCH uses BODY.PEEK[]; every select readonly=True
def test_fetch_recent_html_only_body_and_one_click_unsubscribe() -> None: ...
def test_thread_id_from_references() -> None: ...
def test_imap_date_is_locale_independent() -> None:
    assert imap_date(date(2026, 12, 1)) == "01-Dec-2026"
def test_resolve_folder_prefers_override_then_special_use() -> None: ...
def test_has_sent_to_searches_sent_folder_and_caches_positive() -> None: ...
def test_has_sent_to_without_sent_folder_is_true() -> None: ...
def test_has_sent_to_unsafe_address_is_true() -> None: ...
def test_reconnects_once_after_abort() -> None: ...
```

- [ ] **Step 2: Confirm they fail:** `uv run pytest tests/test_provider_imap.py -q`
- [ ] **Step 3: Implement** in `pigeon/providers/imap.py`.
- [ ] **Step 4: Verify:** `uv run pytest -q && uv run ruff check .`
- [ ] **Step 5: Commit:** `feat(providers): add imap provider read side`

---

### Task 7: Multi-account pipeline (and interim callers)

**Files:**
- Modify: `pigeon/pipeline.py`, `pigeon/reply.py` (`save_draft`), `pigeon/api.py` (`Deps`, `build_deps`, the `post_runs`/approval/draft call sites), `pigeon/cli.py` (`_cmd_run`, `_cmd_approve`)
- Test: `tests/test_pipeline.py`, `tests/test_api.py`, `tests/test_reply.py`

**Interfaces:**
- Consumes: `MailProvider`, `ProviderSet` (T4), `GmailProvider` (T5), the `Store` account methods (T2), `Account` (T3)
- Produces (`pipeline.py`):

```python
@dataclass
class FetchResult:
    mails: list[MailItem]
    synced: dict[str, datetime]    # account id -> fetch start, successful fetches only
    errors: dict[str, str]         # account id -> "<ExceptionName>: <message>"[:300]

def fetch_for_run(
    providers: ProviderSet, store: Store, settings: Settings,
    now: datetime | None = None, unavailable: dict[str, str] | None = None,
) -> FetchResult: ...

def fill_sent_signals(mails: list[MailItem], providers: ProviderSet) -> None: ...

def run_pipeline(
    *, settings: Settings, fetch: FetchResult, swarm: BatchRunner, store: Store,
    providers: ProviderSet | None, dry_run: bool,
) -> RunSummary: ...

def resolve_approval(
    store: Store, provider_for: Callable[[str], MailProvider] | None,
    approval_id: int, approve: bool,
) -> Approval: ...
```

  - `fetch_for_run`:
    - Each account is fetched in parallel (`ThreadPoolExecutor`). An account with `get_account_synced_at(id) is None` backfills (`BACKFILL_HOURS`, `backfill_max`). Otherwise it fetches `max(lookback_hours, ceil(hours since synced_at))`, capped at `BACKFILL_HOURS`, with `INCREMENTAL_MAX`.
    - Any exception from one provider goes to `errors[id]`.
    - `unavailable` (accounts the caller could not build) is merged into `errors`.
    - It then calls `fill_sent_signals`.
  - `fill_sent_signals`: for each distinct `from_addr`, the signal is `any(provider.has_sent_to(addr) for provider in providers.values())`, short-circuiting. A provider that raises counts as `True` (fail-safe) and is logged.
  - `RunSummary` gains `accounts: dict[str, str]`: every account in `fetch` maps to `"ok"` or its error. A live run whose provider `prepare()` raised gets `"prepare failed: ..."` and that account is dropped from this run's active set. Any non-`"ok"` entry makes the run `partial`, and the digest gets a final line `Accounts with problems: <id> (<error>), ...`.
  - On a live run only, after the upserts, `set_account_synced_at(id, at)` is called for each `fetch.synced` entry. A dry run never does (it writes to the snapshot anyway).
  - `_apply` routes to `providers[mail.account_id]`. When the account is not active, it logs `(mail.id, "apply", "skipped", "account <id> not available")` and the decision is **not** marked applied. `list_unapplied_decisions` replays it on a later live run.
  - `resolve_approval`: when approving, `provider_for(account_id)` is called **before** `claim_approval`, so an exception (unknown account, missing auth) propagates and the approval stays `pending`. A rejection never calls `provider_for`.
- Produces (`reply.py`): `save_draft(provider: MailProvider, reply_to: MailItem, body: str) -> str | None`
- Produces (`api.py`). This `Deps` shape is final; T9 only rewrites `build_deps`:

```python
@dataclass
class Deps:
    store: Store
    settings: Settings
    accounts: Callable[[], list[Account]]
    providers: Callable[[], tuple[ProviderSet, dict[str, str]]]   # available, unavailable errors
    provider_for: Callable[[str], MailProvider]                    # HTTPException 404 unknown / 503 auth
    swarm: Callable[[], Any]
    reply: Callable[[], Any]
    fetch: Callable[[], FetchResult]
    now: Callable[[], datetime] = ...
```

  - Interim `build_deps`/CLI: one `Account(id=INTERIM_ACCOUNT_ID, provider="gmail", address=<resolved user_email>)` wrapped in a `GmailProvider`. `cli run --fixture` passes `FetchResult(mails=..., synced={}, errors={})`.

- [ ] **Step 1: Write the failing tests** (use two fake providers, `work` and `home`, built from the two-account fixture)

```python
def test_new_account_backfills_while_known_account_is_incremental(tmp_path: Path) -> None: ...  # home synced 3 h ago -> lookback 24; work never -> BACKFILL_HOURS, backfill_max
def test_failed_account_does_not_block_others(tmp_path: Path) -> None: ...   # home raises -> errors["home"]; work mails returned
def test_unavailable_accounts_reported_as_errors(tmp_path: Path) -> None: ...
def test_sent_signal_true_if_any_account_sent(tmp_path: Path) -> None: ...   # mail in work, only home.has_sent_to -> True
def test_sent_signal_fail_safe_on_provider_error(tmp_path: Path) -> None: ...
def test_run_with_account_error_is_partial(tmp_path: Path) -> None:
    ...
    assert summary.accounts == {"work": "ok", "home": "AuthRequired: run `pigeon accounts auth home` first"}
    assert store.latest_run().status == "partial"
def test_live_run_sets_watermark_only_for_fetched_accounts(tmp_path: Path) -> None: ...
def test_dry_run_never_sets_watermark(tmp_path: Path) -> None: ...
def test_actions_go_to_owning_provider(tmp_path: Path) -> None: ...          # m01 labels on work fake, m09 unsubscribe on home fake
def test_missing_provider_leaves_decision_unapplied_then_replays(tmp_path: Path) -> None: ...
def test_prepare_failure_skips_only_that_account(tmp_path: Path) -> None: ...
def test_resolve_approval_routes_to_owner(tmp_path: Path) -> None: ...
def test_resolve_approval_unknown_account_stays_pending(tmp_path: Path) -> None: ...
def test_reject_never_looks_up_provider(tmp_path: Path) -> None: ...
```

- [ ] **Step 2: Confirm they fail:** `uv run pytest tests/test_pipeline.py -q`
- [ ] **Step 3: Implement the pipeline.** Bring the functions you touch to rule compliance. If you rewrite `resolve_approval` for compliance, do it in a separate `refactor(pipeline)` commit first.
- [ ] **Step 4: Adapt `api.py`, `cli.py` and `reply.py` to the new signatures** (interim single account), and update `tests/test_api.py` / `tests/test_reply.py` to the new `Deps`. Verify with `uv run pytest -q && uv run ruff check .`.
- [ ] **Step 5: Commit:** `feat(pipeline): triage all accounts in one run`

---

### Task 8: IMAP provider: write side

**Files:**
- Modify: `pigeon/providers/imap.py`
- Test: `tests/test_provider_imap.py` (extend `FakeImap` with `capabilities`, `PERMANENTFLAGS`, `MOVE`, `APPEND` and `STORE`; add `FakeSmtp`)

**Interfaces:**
- Consumes: `run_unsubscribe`, `build_reply_message` (T4), `Store.mark_unsubscribed(account_id, address)` (T2)
- Produces (the `MailProvider` methods on `ImapProvider`):
  - A private guard `_uid_for_write(mail: MailItem, action: str) -> str | None` that runs `select("INBOX")` (read-write) and compares the current UIDVALIDITY with the one in `mail.native_id`. On a mismatch it logs `failed` with a detail containing `"UIDVALIDITY"` and returns `None`. **Every** mutation goes through it.
  - `prepare()`: connects and resolves the folders. It raises when the connection or login fails.
  - `flag_important`: `uid("STORE", uid, "+FLAGS", "(\\Flagged)")`
  - `label_category`: when `PERMANENTFLAGS` contains `\*`, it runs `+FLAGS` with keyword `f"$Pigeon_{category.title()}"`. Otherwise it logs `skipped` "server does not allow custom keywords" and returns `False`.
  - `trash`: requires the `MOVE` capability and a trash folder (else logs `failed`), then runs `uid("MOVE", uid, trash_folder)`.
  - `unsubscribe`: `run_unsubscribe(..., send_message=<SMTP send_message>, from_address=account.address)`. It catches `httpx.HTTPError`, `ValueError`, `HeaderParseError`, `smtplib.SMTPException` and `OSError`, then logs `failed` and returns `False`. On success it calls `mark_unsubscribed(mail.account_id, mail.from_addr)` and moves the mail to the archive folder when one exists (otherwise it logs archive `skipped`).
  - `create_draft`: `build_reply_message(reply_to, body, account.address)` with `Message-ID = email.utils.make_msgid()`, then `append(drafts_folder, "(\\Draft \\Seen)", <now>, bytes)`. It returns the Message-ID string. A missing drafts folder or an IMAP error logs `failed` and returns `None`.

- [ ] **Step 1: Write the failing tests**

```python
def test_flag_important_sets_flagged() -> None: ...
def test_label_category_uses_keyword_when_permitted() -> None: ...
def test_label_category_skipped_without_custom_keywords() -> None: ...
def test_trash_moves_to_trash_folder() -> None: ...
def test_mutation_refused_after_uidvalidity_change() -> None:
    ...  # fetched under UIDVALIDITY 777, server now 778
    assert provider.trash(mail) is False
    assert fake.moves == []
    assert "UIDVALIDITY" in store.list_actions()[0].detail
def test_trash_without_move_capability_fails() -> None: ...
def test_create_draft_appends_with_draft_flag_from_account() -> None: ...   # mailbox == drafts folder; From == account.address; returns Message-ID
def test_unsubscribe_mailto_sends_via_smtp_from_account() -> None: ...
def test_unsubscribe_marks_sender_for_this_account_and_archives() -> None: ...
def test_smtp_failure_logs_failed_and_returns_false() -> None: ...
```

- [ ] **Step 2: Confirm they fail:** `uv run pytest tests/test_provider_imap.py -q`
- [ ] **Step 3: Implement** in `pigeon/providers/imap.py`.
- [ ] **Step 4: Verify:** `uv run pytest -q && uv run ruff check .`
- [ ] **Step 5: Commit:** `feat(providers): add imap provider write side`

---

### Task 9: Wiring: factory, per-account auth, settings cleanup, CLI

**Files:**
- Create: `pigeon/providers/factory.py`
- Modify: `pigeon/gmail/auth.py`, `pigeon/config.py` (remove `token_path`, `user_email`), `pigeon/cli.py`, `pigeon/api.py` (`build_deps` only), `pigeon/swarm/schema.py` (remove `INTERIM_ACCOUNT_ID`)
- Test: `tests/test_factory.py`, `tests/test_cli.py` (new), `tests/test_auth.py`, `tests/test_config.py`

**Interfaces:**
- Consumes: everything above. `Deps` keeps the shape T7 fixed.
- Produces (`gmail/auth.py`): `get_service(credentials_path: Path, token_path: Path, account_id: str, interactive: bool = False)`. It raises `pigeon.accounts.errors.AuthRequired(account_id)`, and `gmail.auth.AuthRequired` becomes a re-export of that class. Also `fetch_profile_address(service) -> str` (lowercased `emailAddress`).
- Produces (`factory.py`):
  - `gmail_token_path(settings: Settings, account_id: str) -> Path` → `settings.tokens_dir / f"{account_id}.json"`
  - `build_provider(account: Account, settings: Settings, store: Store, http: httpx.Client) -> MailProvider`: raises `AuthRequired`. IMAP takes its password from `get_imap_password`, and `connect`/`smtp_connect` are closures over `open_imap`/`open_smtp`.
  - `build_providers(accounts: list[Account], settings, store, http) -> tuple[ProviderSet, dict[str, str]]`: errors are formatted `"<ExceptionName>: <message>"`
- Produces (CLI). `pigeon auth` is removed.
  - `pigeon accounts list`: one line per account, `<id>  <provider>  <address>  <display_name>`, or `No accounts: run \`pigeon accounts add\` first.`
  - `pigeon accounts add gmail ID [--name NAME]`: interactive OAuth into `gmail_token_path`, then the profile address, then `registry.add`. On `AccountRegistryError` it deletes the new token file and exits with the message.
  - `pigeon accounts add imap ID --address A --imap-host H [--imap-port 993] --smtp-host H [--smtp-port 587] [--username U (default A)] [--name N]`: asks for the password with `getpass`, checks it with `open_imap(...).logout()`, then runs `set_imap_password` and `registry.add`.
  - `pigeon accounts auth ID`: Gmail re-runs OAuth, and IMAP re-prompts, checks and stores the password.
  - `pigeon accounts remove ID`: `registry.remove`, then deletes the token file or the keyring entry. Stored mails stay.
  - `pigeon run`: with no accounts it exits with the message above. Otherwise it runs `build_providers` → `fetch_for_run(..., unavailable=errors)` → `run_pipeline`. `pigeon approve` uses `build_provider` for the approval's account.
- `tokens_dir` is created with mode 0700, and token files are written with `write_token` (0600).
- `api.build_deps`:
  - `accounts()` re-reads the registry on every call.
  - Providers are cached per account id. `providers()` builds every registered account and returns the errors.
  - `provider_for(id)` raises `HTTPException(404, "unknown account <id>")` when the id is not registered, and `HTTPException(503, <AuthRequired message>)` when its auth is missing.

- [ ] **Step 1: Write the failing tests**

```python
def test_gmail_token_path_is_per_account(tmp_path: Path) -> None: ...
def test_build_providers_collects_auth_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None: ...  # gmail ok, imap without keyring entry -> errors["home"] starts "AuthRequired"
def test_get_service_missing_token_names_account(tmp_path: Path) -> None: ...
def test_settings_no_longer_has_token_path_or_user_email() -> None: ...
def test_cli_accounts_list_empty(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None: ...
def test_cli_add_gmail_registers_profile_address(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None: ...
def test_cli_add_gmail_duplicate_removes_new_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None: ...
def test_cli_add_imap_checks_login_and_stores_password(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None: ...
def test_cli_remove_deletes_token_and_keeps_mails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None: ...
def test_cli_run_without_accounts_exits(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None: ...
```

- [ ] **Step 2: Confirm they fail:** `uv run pytest tests/test_factory.py tests/test_cli.py tests/test_auth.py tests/test_config.py -q`
- [ ] **Step 3: Implement.** Make the CLI functions you touch rule-compliant, in a separate `refactor(cli)` commit first.
- [ ] **Step 4: Verify** with `uv run pytest -q && uv run ruff check .` and `grep -rn INTERIM_ACCOUNT_ID pigeon tests` (expected: no output).
- [ ] **Step 5: Commit:** `feat(cli): manage accounts and run across all of them`

---

### Task 10: HTTP surface and contract

**Files:**
- Modify: `pigeon/api.py` (routes and models), `docs/api-contract.md`
- Test: `tests/test_api.py`

**Interfaces:**
- Consumes: `Deps` (T7), store filters (T2), `Approval.account_id`/`ActionRecord.account_id` (T2), `RunSummary.accounts` (T7)
- Produces:
  - `MailOut` gains `account_id: str`. `native_id` is excluded from `MailOut` and `MailDetailOut`.
  - `AccountOut(BaseModel)`: `id`, `provider`, `address`, `display_name` (no IMAP settings). `GET /accounts` → `list[AccountOut]` in registry order.
  - A repeatable `account: list[str] | None = Query(None)` on `GET /mails`, `GET /digest/today` (filters `flagged`, not the digest text), `GET /approvals` and `GET /actions`. An unknown id filters to empty, with no error, because removed accounts' mails stay filterable.
  - `DraftIn`: `body: str`, `account_id: str | None = None`. `DraftOut`: `draft_id: str`, `account_id: str`. The default is the mail's own account. An id not in the registry gives `422 "unknown account <id>"`, missing auth gives `503`, and a provider failure gives `502`.
  - `docs/api-contract.md` is updated in the same commit: new fields, `GET /accounts`, `?account=`, the draft request and response, `RunSummary.accounts`, the colon in mail ids (path-safe, used as-is), and an approve for a removed account giving `503` with the approval staying pending.

- [ ] **Step 1: Write the failing tests**

```python
def test_mail_out_has_account_id_not_native_id(client: TestClient) -> None: ...
def test_get_mail_with_colon_id(client: TestClient) -> None: ...           # GET /mails/work:m01 -> 200
def test_list_mails_repeated_account_filter(client: TestClient) -> None: ...  # ?account=work&account=home vs ?account=home
def test_digest_flagged_filtered_by_account(client: TestClient) -> None: ...
def test_approvals_and_actions_filter_and_expose_account(client: TestClient) -> None: ...
def test_get_accounts_has_no_secret_fields(client: TestClient) -> None:
    assert set(response.json()[0]) == {"id", "provider", "address", "display_name"}
def test_draft_defaults_to_mail_account(client: TestClient) -> None: ...
def test_draft_from_other_account(client: TestClient) -> None: ...         # provider_for("home") used; response account_id "home"
def test_draft_unknown_account_is_422(client: TestClient) -> None: ...
def test_draft_account_without_auth_is_503(client: TestClient) -> None: ...
def test_approve_for_removed_account_is_503_and_stays_pending(client: TestClient) -> None: ...
def test_run_response_lists_accounts(client: TestClient) -> None: ...
```

- [ ] **Step 2: Confirm they fail:** `uv run pytest tests/test_api.py -q`
- [ ] **Step 3: Implement the routes and update the contract.**
- [ ] **Step 4: Verify:** `uv run pytest -q && uv run ruff check .`
- [ ] **Step 5: Commit:** `feat(api): expose accounts, account filters and draft account choice`

---

### Task 11: Documentation

**Files:**
- Modify: `CLAUDE.md` (current state, test count, scopes `accounts` and `providers`), `pigeon/CLAUDE.md` (module map, dependency direction `schema/config ← accounts ← store ← providers.message/base ← gmail, providers.* ← pipeline/reply ← api/cli`, run flow per account, configuration, safety invariants: SMTP mailto for IMAP), `tests/CLAUDE.md` (new fakes, test count), `README.md` (setup: `pigeon accounts add ...` replaces `pigeon auth`), `.env.example` (remove `PIGEON_TOKEN_PATH`/`PIGEON_USER_EMAIL`, add `PIGEON_ACCOUNTS_PATH`/`PIGEON_TOKENS_DIR`), `app/CLAUDE.md` (a "Contract mismatches" note that the app does not yet send `account_id` or use `?account=`)

- [ ] **Step 1: Update the docs.** Get the test count from `uv run pytest -q`.
- [ ] **Step 2: Verify:** `uv run pytest -q && uv run ruff check .`, and `grep -rn "pigeon auth\b\|token_path\|user_email" README.md CLAUDE.md pigeon/CLAUDE.md` has no stale hits.
- [ ] **Step 3: Commit:** `docs: describe multi-account backend`
