---
id: "0003"
title: Triage several mail accounts through a provider abstraction
status: accepted
date: 2026-12-14
amended: [2026-12-14]
topics: [accounts, providers, imap, gmail, smtp, keychain, secrets, store, schema, migration, unsubscribe, quota, api]
paths:
  - pigeon/accounts/**
  - pigeon/providers/**
  - pigeon/store.py
  - pigeon/pipeline.py
  - pigeon/policy.py
  - pigeon/api.py
  - pigeon/cli.py
  - pigeon/swarm/schema.py
summary: >-
  The backend reads every registered mail account (Gmail and generic IMAP/SMTP) through a
  MailProvider protocol, with mail ids `<account_id>:<native_id>` and one merged run. Secrets
  stay out of the registry (Gmail tokens per account, IMAP passwords in the Keychain), and a
  failing account makes the run partial without blocking the others.
---

# ADR 0003: Triage several mail accounts through a provider abstraction

## Context

Pigeon was built for one Gmail account. The user now has several Gmail accounts and an
iCloud account reached over IMAP. Each account must be triaged, tagged and acted on in
its own mailbox, and the app must be able to filter by account. Microsoft Graph is
expected later as a third mail service.

The design is recorded in `docs/superpowers/plans/2026-12-12-multi-account.md`
(section "Design decisions"). Three constraints shape it:

- The store, swarm, approvals and chat all key mails by one global string. Changing that
  key per account would touch every layer.
- The project is V0 and has not yet had a live run against a real mailbox, so there is no
  data worth migrating.
- Gmail's per-user quota is shared across all calls made by one OAuth client (ADR 0001),
  and IMAP servers cap concurrent sessions per account.

## Decision

1. **A `MailProvider` protocol** in `pigeon/providers/base.py` hides each service. It
   offers fetch, `has_sent_to`, `prepare` and the mutations the pipeline needs.
   `GmailProvider` wraps the existing `pigeon/gmail/` code, and `ImapProvider` uses stdlib
   `imaplib` and `smtplib`. Microsoft Graph will be a third implementation. Mail ids become
   `<account_id>:<native_id>` (Gmail message id, or `<uidvalidity>.<uid>` for IMAP INBOX),
   so the store, swarm, approvals and chat keep one global key. The pipeline routes each
   action back to the provider that owns the mail's account prefix.
2. **Account registry in `accounts.json`.** The file is gitignored, mode 0600, and holds
   ids, provider, address, display name and IMAP host settings, but no secrets. Only
   `pigeon accounts add|list|auth|remove` writes it, so the file never drifts from the
   validation rules (`account_id` matches `^[a-z0-9][a-z0-9-]{0,31}$`). The API exposes
   `GET /accounts` read-only, so the app can list accounts without the ability to change
   them over HTTP.
3. **Secrets stay in per-account stores.**
   - Gmail OAuth tokens go in `tokens/<account_id>.json` (directory 0700, files 0600). All
     Gmail accounts share one `credentials.json` OAuth client.
   - IMAP passwords go in the macOS Keychain through `keyring`, service `"pigeon"`, username
     = account id. Nothing in `accounts.json`, `.env` or a plain file holds a password.
4. **Database reset instead of migration.** A `pigeon.db` with SQLite `user_version` < 2 is
   renamed to `pigeon.db.v1-<UTC stamp>.bak` and a fresh v2 database is created. V0 has not
   had a live run, so there is nothing to preserve, and a reset is far less code than a
   migration that would have to backfill `account_id` on every table. The `.bak` file keeps
   the old data available by hand.
5. **Outbound mail, kept to one purpose.** For IMAP accounts the mailto unsubscribe is sent
   over SMTP from that account's own address. Gmail accounts keep sending through the Gmail
   API. This is still the only mail the backend sends. Reply drafts are still never sent.
6. **Cross-account safety.**
   - "The user has sent to this sender" is true if **any** registered account has sent to
     that address. This makes the unsubscribe gate stricter, not looser.
   - Unsubscribed senders are tracked **per account**, since each address is subscribed
     separately.
   - The Sent lookup is fail-safe. Accounts whose fetch failed in the run are skipped, and
     a provider is not asked again after its first error in the run. A skipped or failed
     account counts as "has sent", so the unsubscribe gate does not fire. This deviates from
     the plan, which would ask every account. Reason: one attempt per sender against a down
     IMAP account would repeat the login until the server locks the account (iCloud does
     this). IMAP and SMTP connections also use a connect timeout, so a hung server cannot
     stall a run.
7. **Providers are built fresh per run or request.** This deviates from the plan's "one
   provider per account id, cached" design. `build_deps` builds new providers on every
   `providers()` and `provider_for()` call and does not cache them. Reasons: per-run memos
   (such as "never sent to") never outlive one run, a credential change or a remove and
   re-add under the same account id takes effect at once, and no stale connection survives
   a restart. Each provider is closed with `MailProvider.close()` (through
   `close_providers` in `pigeon/providers/factory.py`) after its run, approval or draft,
   which respects IMAP session limits. The cost is re-authenticating once per run, which is
   cheap next to a triage run.
8. **One merged run, one failure never blocks the others.** A single run builds its
   provider set once and passes the same set to fetch and to apply. `Deps.fetch` has the
   type `Callable[[ProviderSet, dict[str, str]], FetchResult]`, taking the providers and the
   unavailable-account errors, instead of the plan's `Callable[[], FetchResult]`. Reason:
   each IMAP account then opens one session per run, not one for fetch and another for
   apply. A single run fetches every account in parallel, sends all mail through the same
   swarm batches, and tags each mail with its `account_id`. If one account fails (expired
   token, failed IMAP login, network), the run is `partial`, `RunSummary.accounts` names the
   account and its reason, and that account's watermark does not advance. Each account keeps
   its own fetch watermark, so an account added later gets the 30-day backfill without
   resetting the others.

## Alternatives considered

- **Migrate v1 data to v2 in place.** Keeps old mails and decisions, but needs a backfill of
  `account_id` on every table for data that no live run has produced. Rejected for V0; the
  `.bak` file covers the rare case of needing the old rows.
- **Store secrets in `accounts.json` or `.env`.** Simpler to read and write, but a plaintext
  password or refresh token next to the registry is what the 0600 and gitignore rules exist
  to avoid. `.env` also holds the Anthropic key, which must not be shared with mail secrets.
  Rejected.
- **IMAP passwords in plain files.** Rejected for the same reason. The Keychain is already
  the macOS store for the user's credentials.
- **One run per account.** Simpler to reason about, but it multiplies swarm batches and
  Anthropic cost per run and splits the digest. Rejected: one merged run keeps the digest in
  one place, and failure isolation is handled per account instead.
- **Cache providers per account id for the server's lifetime.** Avoids re-authenticating,
  but per-run memos would then survive across runs, a stale negative "never sent to" could
  hide a new send, and a changed token would need a restart. Rejected in favor of fresh
  providers per run.
- **Per-account Sent lookup without cross-account sharing.** Each account checks only its own
  Sent folder. Rejected because the unsubscribe gate must not fire for a sender the user has
  already written to from another account.

## Consequences

- **ADR 0001 quota impact.** "Has the user sent to this sender" checks every Gmail account
  that has no positive answer yet. For a sender nobody has written to, that is one Sent
  search per Gmail account, so Gmail Sent-search quota grows by the number of Gmail
  accounts. Mitigations: the lookup stays memoized per run, positive answers persist in
  the `sent_cache` table, accounts whose fetch failed are skipped, and a provider that
  errored once is not asked again in that run. ADR 0001's retry and memo rules still apply
  to every provider call.
- A down or unreachable account is treated as having sent to every sender in that run. The
  unsubscribe gate therefore stays closed for it, which can hold back an unsubscribe proposal
  until the account recovers. This is the fail-safe trade-off chosen over an extra login per
  sender.
- IMAP and SMTP connections use a connect timeout. A slow or hung server fails the account
  for that run instead of blocking the whole run.
- Fetches for different accounts run concurrently, so each account's retry sleeps (ADR 0001)
  are independent. Per-user Gmail quota is still shared per OAuth client, so heavy backfills
  on several Gmail accounts may slow each other down.
- Removing an account from the registry keeps its mails, decisions and approvals in the store.
  Reads and filters still work. Applying its decisions is skipped and they stay unapplied, not
  lost. Approving one of its approvals returns 503 and the approval stays `pending`.
- The database file changes shape on first start. Any local data from v1 is kept only in the
  `.bak` file.
- New code that calls Gmail goes through `GmailProvider`, and IMAP code goes through
  `ImapProvider`. Pipeline code never calls a provider's SDK or socket directly.
- IMAP reads use `BODY.PEEK[]` and `readonly=True` selects, so fetching never changes `\Seen`.
- Tests stay offline. Providers, keyring and SMTP are replaced by hand-written fakes.
- `docs/api-contract.md` documents `GET /accounts`, the `?account=` filters and the `account_id`
  fields. Those changes land in the same PR as the code.

## References

- `docs/superpowers/plans/2026-12-12-multi-account.md` (design decisions and implementation plan).
- ADR 0001, `docs/ADRs/0001-gmail-rate-limit-retries.md` (Gmail quota and retries).
- ADR 0002, `docs/ADRs/0002-stop-runs-on-account-errors.md` (run progress and account errors).
- `docs/api-contract.md` (HTTP contract for the new routes and fields).
- PR #12 (`feat/multi-account`).

## Amend 2026-12-14

**What changed.** Decision 6 and the matching Consequences bullet said that a down or skipped
account counts as "has sent", so the unsubscribe gate stays closed and can hold back a
proposal until the account recovers. The code did this by setting `user_has_sent_to_sender`
to true on every mail when any account's Sent folder could not be checked. That value was
persisted. Every ad candidate then got the false approval reason "user has written to this
sender". The claim that the gate could hold back a proposal was also wrong: decided mails
are never checked again. Those two statements are superseded by this section.

**New decision.** `Signals.sent_unchecked_accounts: list[str]` lists the accounts whose Sent
mail could not be checked: a failed or unavailable fetch, or a sent lookup that raised.
`user_has_sent_to_sender` is true only when a checked account reports a real sent mail to the
sender. `policy.evaluate_unsubscribe` adds one reason per unchecked account, "sent mail of
account <id> could not be checked". It never returns AUTO while the list is non-empty. The
gate only became stricter and more truthful.

**Not re-evaluated.** A mail is not checked again on a later run. Its approval stays pending,
and the user decides with a truthful reason. Two options were rejected. Re-checking the sender
on later runs needs more state and more logic. Holding the proposal back until the account
recovers would leave mails waiting indefinitely.

**Smaller changes in the same PR.**

- `pigeon accounts auth <id>` for Gmail refuses a token for a different address than the
  registered one. The OAuth result is written to a `.pending` file and moved into place only
  when the address matches.
- The action_log row "account <id> not available" is written once per mail, not on every run.
  Decisions stay unapplied until the account returns.
