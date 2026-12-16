# Automation reference

[README](../README.md) · [User guide](../GUIDE.md) · [Relay guide](RELAY.md)

Use `agy-cli-manager [--root PATH] COMMAND [--json]`. Put `--root` before
the command and `--json` after the subcommand that supports it. The default
manager root is `~/.agy-cli-manager`. Check `live_dir` separately before
switching accounts. Two manager roots can point at the same live AGY home.

Read JSON from standard output and diagnostics from standard error. Inspect
the result even on exit code 0. A routing decision can succeed without
finding an account. Invalid arguments generally exit 2. Treat raw output
as private because it can include identities, paths, proxy URLs and errors.

## Read local state

```bash
agy-cli-manager status --json
agy-cli-manager switch-runtime --json
agy-cli-manager switch-history --limit 10 --json
agy-cli-manager switch-policy --json
agy-cli-manager quota-policy --json
```

`status` reads local data. It reports one `active` account name or `null`
and an `accounts` object keyed by account name. Use `accounts[active]` only
when the active name exists. Each account has separate groups of fields.

| Information | Fields |
| --- | --- |
| Account selection | `enabled`, `status`, `cooldown_until`, `family_cooldowns`, `fail_count`, `last_error` |
| Health | `health_status` (derived), `stored_health_status`, `last_live_check_at`, `last_live_check_error` |
| Refresh scheduling | `next_live_check_at`, `refresh_policy_seconds`, `refresh_fail_count` |
| Quota | `usage_families`, `usage_source`, `quota_pools`, `quota_pools_refreshed_at`, `quota_evaluation` |

For example, `usage_families.gemini.weekly.value` is the percentage
**remaining**. Both `gemini` and `other` have `short` (five-hour) and
`weekly` windows with `status`, `value` and `reset_at`. Preserve `null` as
unknown. Zero is a valid reading. Older callers can read Gemini windows
from `usage_windows` and the short window from `usage_status`, `usage_value`
and `reset_at`.

Use `switch_runtime.status` to coordinate callers after a failover.

| Value | Caller action |
| --- | --- |
| `idle` | Check `active` before starting work. |
| `switching` | Wait and read the state again before submitting work. |
| `ready` | Read the new `active` account and restart any directly launched AGY process that still has the previous credentials. |
| `no_account` | Pause work until an eligible account is available. |

If `pending_relay_switch` is set, pause work until an operator confirms the
active profile with `agy-cli-manager switch NAME`. See [relay recovery](RELAY.md).

## Manage background checks

On Unix, `agy-cli-manager monitor start --json` starts the
[background monitor](../GUIDE.md#keep-monitoring-in-the-background) for this
manager root. A second start returns the existing process. If a foreground
dashboard owns the checks, press `Ctrl+D` there to hand them over.

`agy-cli-manager monitor status --json` returns `status` and `pid`.
`agy-cli-manager monitor stop --json` requests a graceful stop and returns
the resulting state. Repeat the status check if a check is still finishing.

| Status | Meaning |
| --- | --- |
| `stopped` | No scheduler owns this root. The PID is `null`. |
| `dashboard` | A foreground dashboard owns the checks. Quit with `Q` there. |
| `running` | The background process runs enabled checks. |
| `stopping` | The background process is finishing its current check. |
| `unknown` | A process holds the lock but its status is unavailable. |

The PID is informational. Use `monitor stop` to stop the background process.
An open dashboard can resume scheduling when the process exits.

## Decide where to send a request

Preview from a local snapshot before applying the policy. The dashboard
`?` key and Python's `preview_failover(paths)` use the same manager logic.

```bash
agy-cli-manager ensure-active --preview --json
agy-cli-manager ensure-active --preview --family gemini --force
```

Preview does not refresh usage, start AGY or write state, even with `--force`.
Execution takes a new snapshot under the manager lock. Check `active`,
`candidate`, `source`, `reason`, `low_readings` and the following actions.

| Preview action | Meaning |
| --- | --- |
| `stay` | No automatic action is due. Check the reason for disabled rules or stale usage. |
| `warn` | Manual mode requires a decision. A candidate is a suggestion. |
| `switch` | The candidate qualifies under the current policy and local credential checks. |
| `await_relay` | An open relay session requires worker coordination. |
| `blocked` | Check `blocked_reason` and any known `reset_at`. If `mark_bad` is true, execution would clear the active selection and apply `cooldown_minutes`. |

Choose one operation before starting work. Each can change the active
profile for all callers using this manager.

- `ensure-active --json` evaluates the manager policy. With an enabled relay
  session open under the same root, an automatic switch returns
  `reason: awaiting_relay` and `triggered: false` before changing credentials
  or cooldowns. This applies to default quotas, explicit families and selected
  pools. Log watching reports the same outcome. Disabling relay restores
  standalone decisions even if an old frontend is still open.
- `ensure-active --family gemini --json` requires a replacement that can
  serve Gemini. With named pools, automatic switching also requires the
  selected ANY or ALL rule to match. Using `--force` together with
  `--family` explicitly evaluates that family instead of named pools.
  A disabled quota rule stays disabled. In manual mode the manager returns
  the current selection unless you pass `--force`. Check `active`,
  `triggered`, `reason` and `switched_to`.
- `resolve-route` chooses an account and a model family. Use this when the
  caller can select a concrete model based on `selected_family`.

```bash
agy-cli-manager resolve-route --family gemini --fallback-strategy same-account-first --json
```

The two families are `gemini` and `other`. Routing tries the current
account with the requested family first. `--fallback-strategy` overrides
the saved strategy for this request.

| Strategy | Next choices, in order |
| --- | --- |
| `same-family-first` (default) | Another account with the requested family, current account with the alternate family, then another account with the alternate family |
| `same-account-first` | Current account with the alternate family, another account with the requested family, then another account with the alternate family |
| `strict-family` | Another account with the requested family only |

Branch on `outcome` before using `active` and `selected_family`.

| Outcome | Meaning |
| --- | --- |
| `active_ready` | The current account can serve the requested family according to local state. |
| `family_fallback` | Use the alternate family on the current account. |
| `account_switch` | The manager activated another account for the requested family. |
| `account_and_family_fallback` | Both the account and family changed. |
| `switch_required` | Manual mode, the quota policy or an open relay session prevented automatic activation. Treat `recommended_account` and `selected_family` as a proposal. |
| `no_route` | Stop. The manager found no eligible route and `selected_family` is `null`. |

Use `--force-switch` only to authorize an account change for this call.
A route can be eligible with unknown usage. A real request can still fail.

## Report a quota failure

For an independently managed request, serialize failure reports and check
that the failed account is still active. `rotate-after-failure` acts on the
account active **at call time**. Let the relay handle its own failures.

```bash
agy-cli-manager rotate-after-failure --reason quota --family gemini \
  --cooldown-minutes 60 --trigger my-app --request-id task-42 --json
```

Specifying `--family` scopes the cooldown to that family. Omitting it
applies an account-wide cooldown. In `auto` mode the manager looks for a
replacement. Automatic reports with `--reason quota` respect the quota
toggle and selected pool trigger. In `manual` mode an explicit failure
report clears the selection and leaves activation
to the operator unless you supply `--force-switch`.

| `outcome` | Next step |
| --- | --- |
| `switched` | Use `active` after checking whether the interrupted task can safely resume. |
| `already_switched` | Use `active`. A recent matching switch was reused and `switched_to` is `null`. |
| `not_triggered` | The quota rule was disabled or did not match. The active account was retained. |
| `awaiting_relay` | The manager left the active account and cooldowns unchanged. Check `/relay switch status` in chat. |
| `no_candidate` | Pause for an eligible account or manual activation. |
| `no_active`, `active_missing` | Recheck the selection and saved profiles. |

The short deduplication window matches the active account, failure reason and family.
`--request-id` is for tracing. Check for completed tool actions before
retrying an interrupted request.

For log-based detection, `watch --once --no-rotate --json` checks new
log data without switching. The watcher normally starts at the end of a
new log. If `log_watch.restart_required` is true after a switch, restart
the directly launched AGY process, then run `ack-restart --json`.

## Schedule usage checks

| Command | Behavior |
| --- | --- |
| `quota-pools [NAME] --json` | Reads cached pools. Add `--refresh` to query AGY. |
| `refresh-usage [NAME] --json` | Runs a live refresh for the named or active account. Returns `usage_families` and nullable plan and credit details. |
| `refresh-due --json` | Refreshes at most one due account, preferring the active account. If `refreshed` is false, inspect `reason` for `no_due_account` or `auto_refresh_disabled`. |
| `models [NAME] --json` | Returns a `models` array for the named or active account. Each entry includes the display `name` and, when AGY supplies it, the model `id`. |

Use `update-meta` when your application already has an observation to save.
For example, this stores a known short-window reading of 42% remaining.

```bash
agy-cli-manager update-meta account1 --short-usage-status known --short-usage-value 42 --json
```

## Manage shared conversation storage

`agy-cli-manager share-history --json` and Python's
`agy_cli_manager.share_history(paths)` preview changes. Use `--apply` or
`apply=True` to publish the shared directory, or add `--detach` or
`detach=True` to remove the links. The manager handles this storage with
relay enabled or disabled. See [history sharing and recovery](RELAY.md#share-history-between-accounts)
for privacy, backups and interrupted operations.

## Failover setup

Use `setup --preset` with `manual`, `balanced`, `aggressive` or `custom`.
See [preset behavior and prerequisites](../GUIDE.md#set-up-failover).
`--preview` checks local data only. **Omit it to save immediately.**

```bash
agy-cli-manager setup --preset balanced --preview --json
agy-cli-manager setup --preset custom --threshold 15 --at-threshold wait \
  --on-exhaustion switch --continuation automatic --preview --json
```

Without a preset, `setup` opens the chooser in a terminal. With `--preview`,
`--json` or redirected input or output, it previews Balanced instead.
Read `current` for the saved preferences and `preset` and `settings` for
the proposed choices. A preview exits 0
even with entries in `blockers`. A blocked save exits 1 and leaves
`applied` false. Review `warnings` even if `applied` is true.
Setup never switches profiles or migrates chats. The manager verifies
standby availability again when a switch is due.

`--preset custom` starts from the current settings. Specify at least one
override to save it.

| Option | Choices |
| --- | --- |
| `--threshold` | Percentage remaining, from 0 to 100 inclusive. |
| `--at-threshold` | `notify` waits for your request. `wait` holds new prompts until current tasks finish. `idle` accepts prompts until all chats are idle. `immediate` interrupts running chats at the next matching check. |
| `--on-exhaustion` | `notify` reports the limit. `switch` requests an immediate switch after an AGY quota error and fresh confirmation. A 0% reading alone follows `--at-threshold`. |
| `--continuation` | `manual` leaves interrupted tasks for review. `automatic` lets eligible tasks resume and requires `--on-exhaustion switch`. |
| `--include-tool-work` | Extend automatic resume to interrupted tasks that used tools. **AGY may repeat actions.** |

The manager applies the switching mode and threshold to standalone use too.
Relay [threshold rules](RELAY.md#build-an-automatic-rule) apply when a prompt
arrives or a turn finishes. [Launch defaults](#relay-launch-defaults) apply
to future sessions.

## Automatic relay startup

```text
agy-cli-manager [--root PATH] relay auto-start [enable|disable|status] [--preview] [--json]
```

On Linux, `enable` adds an `agy` function to `~/.bashrc` for future
interactive Bash sessions. It binds to the selected manager root and
installation. `disable` removes only the managed block. Use `--preview`
to review either change without writing. Omitting the action selects `status`.

```bash
agy-cli-manager relay auto-start enable --preview --json
agy-cli-manager relay auto-start status --json
agy-cli-manager monitor status --json
```

Read `enabled` for the managed block in `startup_file`. `current_install`
indicates whether this installation owns that block. Compare `manager_root`
with the [monitor](#manage-background-checks) you intend to use.
`relay_enabled` and `monitor` report the feature and scheduler separately.
`ready` describes launch readiness. It cannot tell whether a particular
terminal has loaded the function. For changes, `would_change` describes
the proposed edit and `changed` reports an actual write.

Each invocation of the Bash function requires the relay feature and a
[running manager](#manage-background-checks) for the same root. Scripts
can launch the relay directly with `agy-cli-manager relay run -- AGY_ARGS`.
See [Bash setup and scope](RELAY.md#automatic-startup-in-bash).

## Relay launch defaults

Run `agy-cli-manager relay settings --json` to read the saved defaults.
With no settings saved, the command returns

```json
{"failover": false, "continuation": "text"}
```

Set the [interactive chat stream](RELAY.md#chat-stream) with
`relay settings --stream chat`. Choose `compact` for short labels, `chat`
for file names or `full` for diagnostics. Use `relay run --stream full`
for one diagnostic launch. JSON omits `stream` for Compact, the default.

Both `relay settings` and `relay run` accept `--follow-up queue` or
`--follow-up immediate` for [interactive follow-ups](RELAY.md#follow-ups).
JSON omits `follow_up` for Queue, the recommended default. Immediate enables ACP
and requires manual resume after failover. The saved `continuation`
value still describes the preference for Queue.

Use `relay settings --task-timeout-seconds N` to save a
[task time limit](RELAY.md#task-time-limit) or `relay run --task-timeout-seconds N`
to override it for one launch. A positive whole number limits each prompt
in seconds, excluding user decisions. Zero removes the limit. The JSON
field `task_timeout_seconds` is omitted when unlimited.

Use `relay settings --failover on` or `--failover off` to enable or disable
automatic switches when quota runs out. Both `relay settings` and `relay run`
accept `--continuation manual` or `--continuation automatic`. The choice
applies only to interrupted chats. Idle and completed chats stay idle.

With automatic resume, `--include-tool-work` checks **Include tasks that
used tools**. The flag also selects automatic resume on its own. Explicit
`--continuation automatic` without the flag clears the checkbox.

Saved values and JSON stay compatible with older commands.

| Current command options | Older `--continuation` values still accepted | JSON `continuation` |
|---|---|---|
| `--continuation manual` | `off` | `off` |
| `--continuation automatic` (default) | `before-reply-or-tools`, `text` | `text` |
| `--include-tool-work` | `including-tools`, `tools` | `tools` |

See [what happens to an interrupted task](RELAY.md#choose-when-agy-continues)
for examples of each choice.

`relay settings` leaves omitted values unchanged. Use `--reset` alone or with
`--json` to restore all defaults. Combining `--reset` with an update is an error.

These [relay settings](RELAY.md#save-relay-settings) apply to future
relay chats under the same manager root. Use `relay status --json`
to inspect running frontends.

## Monitor the optional relay

Run these commands from the workspace where the relay was launched.

```bash
agy-cli-manager relay status --json
agy-cli-manager relay workers --json
agy-cli-manager relay sessions --json
agy-cli-manager relay history --json
agy-cli-manager relay graceful --mode auto --wait hold --preview --json
```

- `status` counts `frontends`, `workers`, `busy_workers` and `idle_workers`
  in this workspace. Of the `failover_frontends`, the counts
  `text_continuation_frontends` and `tool_continuation_frontends` show how
  many chose [automatic resume](RELAY.md#choose-when-agy-continues) with
  the tool checkbox cleared or checked, respectively.
  Account state and switch decisions span workspaces
  under the same root. Check `active_account`, `quota_fresh`, `switch_pending`
  and `history_migration_pending` before starting work.
- `workers` lists running processes under `workers`. `sessions` maps
  `frontend_id` to `conversation_id` under `sessions`, with `checkpoint_at`,
  `completed_turns` and `pending_request`. `history` returns `conversations`.
  Review uncertain tool effects before acknowledgment. The command
  `relay acknowledge REQUEST_ID --json` returns `replayed: false`.
- `relay forget-trust --json` clears the current folder's saved frontend
  trust and reports whether a record was `removed`. It leaves backend
  settings and chat history intact.
- The preview reports `rule` and `matches` with `saved` set to false.
  `quota_source` is `family`, `pools` or `disabled`. With `pools`, use
  `quota_policy` for the effective threshold and selection. The family
  fields in `rule` stay available as fallback settings. `low_readings`
  identifies the limiting readings when the rule matches. The manager's
  `action` is `stay`, `warn` or `switch`. Status reports `graceful_quota_source`,
  `graceful_matches` and `graceful_action` for the saved configuration.
  A `switch` decision still requires an eligible standby. With
  `--mode auto --wait immediate`, a matching check can interrupt busy
  workers across workspaces. An explicit `relay switch` always waits.
  `graceful_switch` in the status report can be `idle`, `waiting` or
  `blocked`. While waiting, `graceful_wait` indicates whether new prompts
  are held (`hold`) or accepted until all workers are idle (`idle`).
- `relay switch --json` requests a graceful switch. Inspect `status` for
  `switched`, `waiting`, `cancelled` or `blocked`. A blocked request exits
  1. Read `switch_blocked_reason` and `switch_blocked_reset_at` from relay
  status before retrying. Use `relay switch --cancel --json` to cancel a
  pending request. It returns `idle` if nothing is waiting.

## Python API

Import public helpers from `agy_cli_manager`. This example reads cached
quota without launching AGY or changing accounts.

```python
from agy_cli_manager import build_paths, decide_quota_failover, default_root, get_status_snapshot

paths = build_paths(default_root())
snapshot = get_status_snapshot(paths)
account = snapshot["accounts"].get(snapshot["active"])
if account and not snapshot["pending_relay_switch"]:
    window = account["usage_families"]["gemini"]["weekly"]
    print(window["status"], window["value"], window["reset_at"])
    decision = decide_quota_failover(snapshot, allow_automatic=False)
    print(decision.action, decision.low_readings)
```

Use `decide_quota_failover` to evaluate cached readings without changing
accounts. A caller can require a warning with `allow_automatic=False`.
Manager Manual mode always takes precedence. Pass `exhaustion=True` and
the affected `family` to also require a fresh zero for that model family.

The following calls use the same manager state as the CLI. The first
three can change the active account.

| Call | Result |
| --- | --- |
| `ensure_active_account(paths, required_family="gemini")` | Inspect `.active`, `.triggered` and `.reason`. |
| `resolve_route(paths, "gemini", fallback_strategy="strict-family")` | A `RouteResult` with `.outcome`, `.active` and `.selected_family`. |
| `rotate_after_failure(paths, reason="quota", required_family="gemini")` | A `RotationResult` with `.outcome`, `.active` and `.switched_to`. |
| `pick_due_refresh_account(paths)` | A candidate name or `None`. |
| `refresh_due_account(paths)` | A live refresh result or `None`. |
| `get_switch_policy(paths)`, `get_quota_policy(paths)`, `get_features(paths)` | Current policy and feature dictionaries. |
