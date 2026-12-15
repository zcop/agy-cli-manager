# User guide

[Project overview](README.md) · [Linux relay](docs/RELAY.md) · [CLI and Python reference](docs/REFERENCE.md)

Start with [installation](#installation) and [save your first account](#save-your-first-account).
Then use the [dashboard](#dashboard) or [switch from the command line](#switch-accounts).
You can [set up failover](#set-up-failover), [check usage](#check-usage),
[set a quota policy](#quota-policy) and [choose which features to use](#optional-features).

## Installation

You need Python 3.10 or newer and a working `agy` command on your `PATH`.
Run the manager as the same user who runs AGY. Login and the dashboard
require an interactive terminal. The optional [Linux relay](docs/RELAY.md)
also needs Bubblewrap.

**Upgrading from v0.2.0?** Upgrade before login or switching. That version
can delete files under `~/.gemini`, `~/.local`, `~/.cache` and `~/.config`.

### Latest published release

Install with pipx, then open a new terminal and run `agy-cli-manager --help`.

```bash
pipx install https://github.com/zcop/agy-cli-manager/releases/latest/download/agy-cli-manager.tar.gz
pipx ensurepath
```

To upgrade an existing installation, repeat the install command with
`pipx install --force`. You can also use uv in its own tool environment.

```bash
uv tool install --python 3.12 https://github.com/zcop/agy-cli-manager/releases/latest/download/agy-cli-manager.tar.gz
uv tool update-shell
```

For an existing uv installation, add `--force --refresh` to `uv tool install`.

### From a checkout or wheel

To use the code in this checkout, run these commands in the repository root.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
agy-cli-manager --help
```

For a [release wheel](https://github.com/zcop/agy-cli-manager/releases),
replace the final `.` in the install command with the path to the downloaded
`.whl` file. Activate the environment in each new terminal or invoke
`.venv/bin/agy-cli-manager` directly.

## Save your first account

Close existing AGY sessions first. The manager keeps one account active at
a time. The standalone manager defaults to automatic switching. Start in
manual mode while you check your profiles.

```bash
agy-cli-manager init
agy-cli-manager switch-mode manual
```

Choose **one** way to save your first account. Replace `work` with a name
you will recognize in the dashboard.

| Starting point | Command |
| --- | --- |
| Already signed in to AGY | `agy-cli-manager import-current work` |
| Need to sign in | `agy-cli-manager login work` |
| Have an existing profile directory | `agy-cli-manager add work /path/to/profile` |

For `login`, complete sign-in in AGY and exit with `/quit` so the manager
can save the profile. For `add`, supply the `.gemini` directory or its parent.
The manager activates the first saved profile. To add a standby, sign in
with a different account and verify the selection.

```bash
agy-cli-manager login backup
agy-cli-manager list
agy-cli-manager current
agy-cli-manager status
```

## Switch accounts

**Close directly launched AGY sessions before switching.** A running AGY
process can keep the previous credentials in memory. Switch to a named
profile, then launch a fresh process.

```bash
agy-cli-manager switch backup
agy
```

Use `agy-cli-manager switch-next` to choose an eligible standby or
`agy-cli-manager apply-active` to restore the selected credentials.
For a chat that stays open through a switch, follow the
[Linux relay guide](docs/RELAY.md#start-a-chat). Use `/relay switch` inside
that chat so the relay can coordinate all workers.

## Dashboard

Run `agy-cli-manager` or `agy-cli-manager dashboard`. Use ↑/↓ or `k`/`j` to
highlight an account and ←/→ to page through its details. Press **Enter**
to activate the highlighted account. Press `Q` to quit the dashboard.

**Tab opens the menu. Esc closes it.** You can also press a menu's function
key once to open it and again to close it. The menu drops over the dashboard
and leaves your selected account and details page in place.

Use Tab or → for the next menu and Shift+Tab or ← for the previous one.
Use ↑/↓ or `k`/`j` to highlight an action and Enter to run it. Tab works
even when a narrow terminal hides the function keys.

![Settings dropdown over the account list with Manage features highlighted and the CLI-only proxy option dimmed](docs/dashboard-settings.svg)

The shortcuts below also work with the menu closed.

| Menu | Direct shortcuts |
| --- | --- |
| `F2` Accounts | `N` Sign in · `I` Import the live profile · `A` Activate · `R` Switch to a standby |
| | `E` Enable or disable · `M` Mark bad with a one-hour cooldown · `C` Clear failure state · `D` Remove a standby with confirmation |
| `F3` Quota | `V` View cached pools · `U` Check live usage · `F` Edit quota policy · `B` Turn the policy on or off |
| `F4` Failover | `1` [Set up failover](#set-up-failover) · `?` Preview the next switch using cached data · `W` Toggle manual or automatic switching · `L` [Relay settings](docs/RELAY.md#save-relay-settings) |
| `F5` Settings | `G` Features · `S` Change sort order · `T` Change local redraw interval · `Y` Acknowledge an AGY restart |

**Account proxies** is grayed out in the dashboard. Use `agy-cli-manager proxy-list`
to inspect saved settings. The relay passes enabled proxies to backend workers
and its quota checks. Standalone usage checks ignore these settings.

## Set up failover

Press `1` in the dashboard or run `agy-cli-manager setup` in a terminal.
Use ↑/↓ to choose a preset and Enter to review it. For **Custom**, use
↑/↓ to select a setting and ←/→ to change it, then press Enter to review.
Press `S` to apply. Esc goes back or cancels. Your saved settings stay
unchanged until you apply.

| Preset | At 10% remaining | Confirmed exhaustion | Interrupted tasks |
| --- | --- | --- | --- |
| Manual | Warn you | Notify you | You decide when to resume. |
| **Balanced (recommended)** | Hold new prompts and let running tasks finish before switching | Switch immediately | Automatically resume eligible tasks before a reply or tool use. |
| Aggressive | Interrupt running tasks and switch immediately | Switch immediately | Also resume eligible tasks that used tools. **AGY may repeat an action.** |

The relay checks the threshold when a prompt arrives or a turn finishes.
The manager verifies a standby before switching. If you selected specific
quota pools, their ANY/ALL rule must also match when a model runs out.
Only [eligible interrupted
chats](docs/RELAY.md#choose-when-agy-continues) can receive `continue`. Idle chats stay idle.
If a task's saved progress is unclear, [review it before resuming](docs/RELAY.md#recovery).

Automatic setup needs the [Linux relay](docs/RELAY.md#start-a-chat) enabled,
a usable active account and standby, and [shared history](docs/RELAY.md#share-history-between-accounts).
Setup never migrates chats. Preview sharing with `agy-cli-manager share-history`.
Every linked account can read the same chats. If that's appropriate, close
the affected AGY workers and run `agy-cli-manager share-history --apply`.

To inspect Balanced from the command line, run

```bash
agy-cli-manager setup --preset balanced --preview
```

Remove `--preview` to save directly. Applying a preset enables the quota
policy and sets the manager's switching mode and threshold **even for
standalone use**. It keeps your selected pools and ANY/ALL rule or your
chosen family and window. Automatic presets enable scheduled usage
checks, which can contact Google. Open relay windows keep their exhaustion
and resume settings. Start a new chat with `agy-cli-manager relay run`
to use all the new defaults. See [custom setup options](docs/REFERENCE.md#failover-setup)
for other thresholds and timing choices.

## Check usage

Percentages show **quota remaining**. The dashboard shows Gemini's five-hour
window first and weekly window second. Open the pool view to see other model
families and individual limits.

```bash
agy-cli-manager quota-pools work --json
agy-cli-manager refresh-usage work
agy-cli-manager quota-pools backup --refresh --timeout-seconds 30 --json
```

The first command reads the cache. The other two request live usage and
can contact Google. Omit the account name to check the active profile.
A failed check can leave older figures on screen. Check their timestamps.

The dashboard redraws local state every 5, 10, 15 or 30 seconds. Scheduled
usage checks run separately, normally every 30 minutes per account.
`agy-cli-manager refresh-due` checks at most one due account, preferring
the active account. Disabled accounts are skipped.

## Quota policy

Press `?` in the dashboard or run this command to check what the manager
would do with the current readings. The preview shows the active account,
any proposed replacement, the reason and any cooldown. It consumes no
quota and leaves the selection unchanged.

```bash
agy-cli-manager ensure-active --preview
```

By default, the manager checks the Gemini family. Use `B` to turn quota
switching off or on without choosing named pools. If a reading is low but
still above zero and no standby qualifies, the manager keeps the active
account. At zero, the default family policy can clear the selection and put
the failed account in cooldown. The preview flags this before you act.

Use `V` to find exact pool names, then `F` to edit the rule. Toggle a pool
with Space, select all with `A` or clear with `C`. Press `M` to change the
match rule, `+` or `-` to adjust the remaining percentage and `[` or `]` to
set the maximum reading age. Press `E` to toggle the policy. Save with `S`
or cancel with Esc.

A pool is low when any fresh, unexpired limit is at or below the threshold.
A missing, expired or stale reading cannot establish that a pool is available.
New pools start unchecked. If a previously selected pool disappears from a
reading, the manager keeps the selection.

| Rule | Switch when | Standby must have |
| --- | --- | --- |
| ANY | Any selected pool is low | All selected pools available |
| ALL | All selected pools are low | At least one selected pool available |

For example, refresh both profiles and switch automatically when the chosen
pool reaches 10% remaining. Replace `Gemini Models` with the name reported
by AGY. Repeat `--pool` to select additional pools.

```bash
agy-cli-manager refresh-usage work
agy-cli-manager refresh-usage backup
agy-cli-manager quota-policy --enabled on --match any --pool "Gemini Models" --threshold 10 --max-age-seconds 1800
agy-cli-manager switch-mode auto
agy-cli-manager ensure-active --preview
agy-cli-manager ensure-active --json
```

In standalone use, `ensure-active` evaluates the policy and can switch
immediately. If no standby satisfies the pool rule, the current selection
stays in place. `agy-cli-manager switch-mode manual` returns control to you.

With a relay open, the manager still evaluates your pool rule and chooses
the standby. The relay shows the manager's warning inside AGY and coordinates
[when chats switch](docs/RELAY.md#build-an-automatic-rule). The relay waits
for `/relay switch` by default. To allow automatic switches at the threshold,
enable Auto mode in both the manager and the relay. Check the effective
rule with `agy-cli-manager relay graceful`.

Use `agy-cli-manager relay run --failover` to let this session trigger an
account switch if quota runs out during a task. **Only interrupted chats
can resume automatically.** Idle and completed chats wait for your next message.

Press `L` in the dashboard and turn on **Failover**. Under
[After failover](docs/RELAY.md#choose-when-agy-continues), choose **Manual resume**
to review interrupted work yourself or **Automatic resume** to let AGY
continue. Check **Include tasks that used tools** only for work that's safe
to repeat. Press `S` to [save the defaults](docs/RELAY.md#save-relay-settings)
for future sessions.

### Watch for exhaustion in standalone AGY

With Auto mode enabled, keep the dashboard open or run `agy-cli-manager watch`
in another terminal. When a new log entry reports `Individual quota reached`,
the watcher can rotate to a standby. Restart AGY, then press `Y` in the
dashboard or run `agy-cli-manager ack-restart`. This prevents repeated
errors from the old session from triggering further rotations.
After a profile change, the watcher ignores unread errors from the previous
session's logs. A newly created session log can trigger a switch immediately.
Use `ack-restart` if AGY reuses a previous log path.

To inspect new log events once without rotating, run
`agy-cli-manager watch --once --no-rotate --json`. For relay sessions, see
[failover on exhaustion](docs/RELAY.md#failover-on-exhaustion).

## Optional features

Account management is always available. The four optional features are
enabled by default. Enabling a feature starts no service. To use only the
account commands, disable the optional features for the current manager root.

```bash
agy-cli-manager features
agy-cli-manager features disable dashboard auto-refresh log-watch relay
```

Run `agy-cli-manager features enable dashboard` to restore the dashboard.
Press `G`, use the arrows and Space to choose features, then `S` to save.
With the dashboard disabled, `agy-cli-manager` lists accounts. Manual
usage checks still work with `auto-refresh` disabled. Disabling features
preserves accounts, cooldowns and switching policies.

To use the standalone manager with the dashboard, scheduled checks and log
watching still available, run `agy-cli-manager features disable relay`.
The manager continues to evaluate quotas and switch accounts according to
its own settings. Disabling relay cancels any queued graceful switch. A
directly launched AGY still needs a restart to pick up new credentials.

Shared conversation links stay in place. Use `agy-cli-manager share-history`
to preview them, even with relay disabled. Read the
[sharing and recovery instructions](docs/RELAY.md#share-history-between-accounts)
before applying changes. Every linked profile can read the same chats.

## Profiles and credentials

Keep `~/.agy-cli-manager` private. It contains saved credentials, runtime
files and state. `--root` selects a different manager directory, for example
`agy-cli-manager --root ~/other-manager status`. Two roots can still use the
same live AGY directory, normally `~/.gemini`. Check `live_dir` before
switching. Use `set-live-dir PATH` to change it or `set-live-dir` to clear it.

On Linux, `agy-cli-manager credential-status --json` shows the configured
and effective credential backend. In `auto` mode the manager uses Secret
Service when `secret-tool`, a D-Bus session and the AGY credential are
available. Otherwise it uses the token file. Choose explicitly with
`agy-cli-manager credential-backend file` or `credential-backend secret-service`.
Close AGY before using `agy-cli-manager capture-active` to save a renewed live
credential into the active profile. Desktop keyring support for the relay
still needs verification.

### Account maintenance

- Temporarily exclude a standby with `agy-cli-manager disable backup`.
  Restore it with `agy-cli-manager enable backup`.
- Configure a proxy for one account with
  `agy-cli-manager proxy-set work http://127.0.0.1:8080 --label local`.
  Use `proxy-show work` to inspect it or `proxy-clear work` to remove it.
- To remove a standby, run `agy-cli-manager remove backup` and type its
  exact name. The recovery copy under `<root>/removed-accounts/` still
  contains credentials. You can restore it with `agy-cli-manager add backup PATH`.
  Removing a profile does not revoke access with Google.
