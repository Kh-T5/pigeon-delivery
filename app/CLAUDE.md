# app/: macOS native client (SwiftUI)

Owned by the UI engineer. Before you make a non-trivial change here, check with the user. Python rules do not apply here.

## Build

- **Full Xcode is required.** The Command Line Tools alone fail on `#Preview` macros (`PreviewsMacros` plugin not found) and on `import Testing`. Check with `xcode-select -p`: it should point to `Xcode.app`.
- Swift 6.0 language mode (strict concurrency), macOS 15.0 deployment target.
- `app/project.yml` is the **XcodeGen** spec: `cd app && xcodegen` generates `Pigeon.xcodeproj`, which is gitignored and never committed. Edit `project.yml`, not the project file.
- Package tests: `cd app/PigeonKit && swift test` (Swift Testing: `@Test`, `#expect`, `#require`).
- App build: `cd app && xcodegen && xcodebuild -scheme Pigeon -destination 'platform=macOS' build`. Without a "Mac Development" certificate for the project's team, add `CODE_SIGNING_ALLOWED=NO CODE_SIGN_IDENTITY=""` for an unsigned check build (`scripts/check.sh --app` does this).

## Structure

- `Pigeon/` (app target): `PigeonApp.swift` (window, 3-column `NavigationSplitView` with an inspector; runs autopilot then reloads on launch), `AppSettings.swift` (`@Observable`, UserDefaults-backed; `makeService()` picks the HTTP or mock service), `SettingsView.swift` (tabs Général / Autonomie / Serveur), `AutonomySettings.swift`. The sandbox entitlement is `network.client` only.
- `PigeonKit/` (local SwiftPM package, one `PigeonKit` library product):
  - `PigeonCore`: `PigeonService` protocol, **the only boundary between the UI and the backend**. Also `Models.swift` (domain models), `Autonomy.swift` (`AutonomyPolicy`), `AppModel.swift` (one `@MainActor @Observable` model shared by every view), `MockService.swift` (fixture actor).
  - `PigeonHTTP`: `PigeonHTTPService` (URLSession), `RequestBuilder`, `Wire.swift` (snake_case DTOs mapped to Core models), `WireDate`, `UTF8ChunkDecoder` (streamed chat), `PigeonHTTPError`, `Constants` (timeouts).
  - `PigeonMailboxes`: sidebar, digest, approvals, actions and mail list panes.
  - `PigeonMessage`: message view, reply assistant / general chat panel, draft section with a 5 s undo before sending.

## Talking to the backend

- Base URL `http://127.0.0.1:8000`, editable in Settings > Serveur. The backend's `TrustedHostMiddleware` accepts only `127.0.0.1` / `localhost`.
- **`useMockData` defaults to `true`**, so the app starts on fixtures until the user turns it off.
- There is no auth header, and the app does not launch the Python server. The user runs `uv run pigeon serve`.
- The server contract is `docs/api-contract.md` (English, authoritative). `app/CONTRACT.md` (French) is the UI's original wish list and is partly outdated.
- DTOs are lenient: unknown fields are ignored, missing ones get defaults. A backend field rename still breaks things silently, so keep `Wire.swift` in sync with `pigeon/api.py`.

## Contract mismatches (current)

- The app calls `POST /mails/{id}/send` and `POST /chat`. **The backend has neither route.** A 404 from `/send` is rewritten to "not available yet" by matching the error string.
- The backend offers `POST /approvals/batch`. The app ignores it and sends N concurrent single POSTs.
- Multi-account: mail ids are now `<account_id>:<native_id>`, and `MailOut`, `Approval` and `ActionRecord` carry `account_id`. The app does not yet send `account_id` (in `POST /mails/{id}/draft`) or use the repeatable `?account=` filter on `/digest/today`, `/mails`, `/approvals` and `/actions`. It does not call `GET /accounts` either. Until it does, the app shows every account's mail mixed together and drafts go to the mail's own account.

## Conventions

- Views stay thin over `AppModel`. Every backend access goes through `PigeonService`, and new endpoints are added to both `PigeonHTTPService` and `MockService`.
- Swift 6 concurrency: `Sendable` types, `async/await`, `AsyncThrowingStream` for streams, `withTaskGroup` for fan-out. No completion handlers.
- Formatting helpers stay free of SwiftUI so they can be unit-tested.
- UI strings are in French.
- Monochrome styling (`.tint(.primary)`).

## Known risks

- **Autopilot runs on every launch.** The default `.assisted` policy has `applyToGmail: true` and `autoDelete: true` (threshold 0.9). Against a live server, the app can trash pending delete approvals without confirmation.
- `lastError` is shown only inside the reply conversation, so reload, approval and run failures are invisible elsewhere.
- The `.custom` autonomy level ("Personnalisé") does nothing. `reload()` re-fetches every list on each navigation. A hidden button handles ⌘L.
- There are no UI tests.
- Commit scope: `feat(app): ...`, `fix(app): ...`.
