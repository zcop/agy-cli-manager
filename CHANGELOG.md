# Changelog

[Project overview](README.md) · [User guide](GUIDE.md)

## v0.3.0 Beta 2 - 2026-12-15

- Preview failover with `agy-cli-manager setup`. Choose Manual, Balanced, Aggressive or Custom. The manager makes switching decisions even when the relay is disabled.
- Browse account actions and quota pools in the updated dashboard. On Unix, use Ctrl+D to keep scheduled checks running after closing the terminal.
- Treat a displayed 0% as a threshold reading. The relay checks for a quota error and verifies remaining quota before exhaustion failover.
- Keep the Linux chat open if the relay crashes. Restore chat selection and settings automatically, or enter `/relay restart` if the relay stays offline.
- Wait for your next prompt after a crash. Review any pending request and tool effects before continuing. Crash recovery never sends `continue` or replays approvals.

## v0.3.0 Beta 1 - 2026-12-14

- Add an optional [Linux relay](docs/RELAY.md) that keeps the native AGY frontend open while backend workers change accounts. The standalone manager continues to work without the relay.
- Coordinate manual and automatic graceful switches across workspaces. On verified exhaustion, optional failover can resume eligible conversations with one `continue`.
- Pause new work if no replacement qualifies or activation fails. Preserve uncertain turns for review and prevent replay of held prompts after recovery.
- Add workspace chat history, restartable history sharing with backups, and optional tool decision forwarding. Reject unsupported execution and permission overrides before launch.
- Add independent controls for the dashboard, scheduled usage checks, log watcher and relay. Show selected quota pools with matching colors in the dashboard.
- Move setup and everyday commands to the [user guide](GUIDE.md) and document [CLI, JSON and Python integrations](docs/REFERENCE.md).

## v0.2.5 - 2026-12-13

- Fix weekly Gemini quota appearing in the five-hour column. The dashboard, CLI and failover now use the same quota response.
- Prefer `agy usage --json` on agy 1.5.22 and newer. Older clients use `agy -p /usage`. Native usage does not include plan or prompt-credit metadata, so those optional fields are null.
- Show remaining percentages even when reset times are missing. Warn when a fresh result omits a selected failover pool, without changing the saved policy.
- Refresh incomplete legacy caches once before the next scheduled check and keep disabled accounts out of automatic refresh.
- Keep account overviews consistent, move global counts to the footer and reserve more space for the account list.
- Add uv installation instructions and a permanent latest-release source archive for pipx, uv and pip.

## v0.2.4 - 2026-11-23

- query the daily Cloud Code backend and fill missing family quota from per-model buckets, preferring current limits and later resets
- use two overview columns on wide terminals and page extra details while reserving account-list space
- add confirmed standby account removal (`D` in the TUI, `remove` CLI, and Python API) with private recovery copies and active-account protection
- normalize UTC `Z` timestamps before ISO parsing so quota discovery also works on Python 3.10
- add quota failover settings (`F`) with pool checkboxes, ANY/ALL rules, remaining thresholds, cache freshness, and explicit save/cancel
- add a main-screen quota toggle (`B`) and pool overview, plus `quota-policy` CLI/Python interfaces
- apply fresh pool policy to failover and quota log events; retain the current account when no proven usable replacement exists
- add a scrollable Quota Pools view (`V`) with explicit `agy /usage` refresh (`U`), discovered pool names, remaining percentages, and independent reset times
- expose cached pool metadata through `quota-pools [name] [--refresh] --json` and Python APIs, including separate Gemini 4 Argon tracking
- isolate file-backed login from the desktop keyring and inherited XDG directories to preserve the active account
- hold the manager lock during interactive login until shared Secret Service credentials are restored

## v0.2.3 - 2026-10-03

- parse and persist separate Gemini and Claude/GPT-OSS quota families
- show five-hour and weekly quota for both model families in the TUI
- add family-aware failover selection with `--family gemini|other`
- treat either five-hour or weekly exhaustion as blocking for the requested family
- support independent Gemini and Other-family failover thresholds
- keep quota cooldowns scoped to the depleted family instead of disabling the whole account
- expose persisted model-family usage in status snapshots used by the TUI and JSON API
- add `resolve-route` for configurable account-first, family-first, or strict-family routing decisions
- add optional Linux Secret Service support for keyring-only `agy` credentials
- add atomic keyring/file/runtime activation with rollback before active state is published
- add `credential-status`, `credential-backend`, and `capture-active` commands
- isolate named `agy` probes from the global Linux keyring

## v0.2.2 - 2026-09-21

- add `agy-cli-manager watch` to tail Antigravity CLI logs and fail over on `Individual quota reached`
- poll those logs from the dashboard in auto mode and record `trigger=log-watch`
- persist log cursors in `log-watch.json` so historical quota errors are not replayed
- replace the watch diagram with a simple 3-step `gpt-image-2` image in `docs/quota-log-watch.png`
- use `msvcrt` file locking on Windows so the manager can import without `fcntl`
- arm a log-triggered switch only once per producing `agy` session so leftover quota lines cannot burn standby accounts
- initialize existing logs at EOF; only files created after watcher start are read from offset 0
- lock and atomically replace `log-watch.json` so dashboard and `watch` cannot clobber cursors
- add `agy-cli-manager ack-restart` (dashboard `Y`) to clear `restart_required` after `agy` is restarted
- persist an `initialized` marker so the first log created after an empty start is read from offset 0

### Fixes

- reject account names that escape the accounts directory or resolve through an account symlink
- write manager state atomically and keep status reads from overwriting concurrent switches
- preserve an explicitly cleared live directory across state reloads
- finish failover cleanly when every standby account is missing usable authentication
- allow a new `agy` session to fail over immediately, even within the previous switch's deduplication window
- run named model and identity probes in the selected account's own home without changing the shared runtime
- refresh quota against the selected account's saved profile so a concurrent switch cannot copy another account's token into it
- run interactive login in a temporary home so failed login leaves the live account intact and adding a standby does not silently activate it

## v0.2.1 - 2026-07-15

- preserve the explicit profile name supplied during login

## v0.2.0 - 2026-07-01

- add account model discovery via Python API and `agy-cli-manager models --json`
- add `refresh-due` for non-interactive due-account usage refresh
- improve identity detection with local Antigravity log parsing
- expand README with first-run setup, API usage, and a sanitized dashboard screenshot
- add MIT license
