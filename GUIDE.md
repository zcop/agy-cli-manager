# User guide

The manager saves your Antigravity CLI (AGY) sign-ins as **profiles**.
The **active** profile is the account AGY uses at startup. Other enabled
profiles are **standbys** you can switch to.

**First time here?** [Install the manager](#installation), then
[save your first account](#save-your-first-account).

| I want to… | Where to go |
| --- | --- |
| See how much quota I have left | [Check usage](#check-usage) or [open the dashboard](#dashboard) |
| Keep checking quota after I close the terminal | [Detach the dashboard](#keep-monitoring-in-the-background) |
| Type `agy` to open a relay chat | [Set up automatic startup](#automatic-startup-in-bash) |
| Choose a different Google account | [Add a second account](#add-a-second-account) and [switch accounts](#switch-accounts) |
| Switch automatically when quota runs low | [Set up failover](#set-up-failover) |
| Keep my chat open through a switch on Linux | [Use the relay](#keep-your-chat-open-with-the-linux-relay) |
| Fix a problem | [Troubleshooting](#if-something-goes-wrong) |

Run `agy-cli-manager` commands in **your terminal**. Type commands starting
with `/` inside **AGY**. Use `/quit` to leave AGY and return to your terminal.

## Installation

Use the same user account on your computer that you use for AGY.
Check that you have Python 3.10+ and AGY installed.

```bash
python3 --version
agy --version
```

**Upgrading from v0.2.0?** Upgrade before login or switching. That version
can delete files under `~/.gemini`, `~/.local`, `~/.cache` and `~/.config`.

### Latest published release

Use **either pipx or uv**. If you have neither, [install from source](#from-a-checkout-or-wheel).

**pipx**

```bash
pipx install https://github.com/zcop/agy-cli-manager/releases/latest/download/agy-cli-manager.tar.gz
pipx ensurepath
```

**uv**

```bash
uv tool install --python 3.12 https://github.com/zcop/agy-cli-manager/releases/latest/download/agy-cli-manager.tar.gz
uv tool update-shell
```

Open a **new terminal** and run `agy-cli-manager --help`. Installation
leaves `agy` unchanged and starts no background service.

- See the command list? [Save your first account](#save-your-first-account).
- Want the menus and presets shown here? Check `agy-cli-manager setup --help`.
  If your build lacks `setup` or `quota-pools`, [install from source](#from-a-checkout-or-wheel).
  For example, `v0.3.0-beta.1` predates the setup menu.
- To upgrade, repeat your install command with `pipx install --force` or
  `uv tool install --force --refresh`.

### From a checkout or wheel

Use the same branch as this guide. On GitHub, choose **Code → Download ZIP**
and extract the archive, or use your existing checkout. Open a terminal in
the folder containing `pyproject.toml`.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
agy-cli-manager --help
```

For a [release wheel](https://github.com/zcop/agy-cli-manager/releases),
replace the final `.` in the install command with the path to the `.whl`
file. In a new terminal, run `. .venv/bin/activate` again from that folder.

## Save your first account

**1. Choose when to switch.** Close AGY sessions with `/quit`. If the
dashboard is open, press `Q` to return to the terminal. New installations
default to Auto. Start in Manual mode so only you can switch accounts
while you check your profiles.

```bash
agy-cli-manager init
agy-cli-manager switch-mode manual
```

**2. Save one sign-in.** Choose one method below. `work` is a local name.
If you choose another name, substitute it throughout this guide.

- **Already signed in to AGY?** Run `agy-cli-manager import-current work`.
- **Need to sign in?** Run `agy-cli-manager login work`. AGY opens in your
  terminal. Finish signing in, then enter `/quit` in AGY. Wait for
  `logged-in: work` in the terminal.
- **Have a saved profile on disk?** Run `agy-cli-manager add work /path/to/profile`
  with the path to the `.gemini` directory or its parent.

**3. Check the result.** The manager activates the first profile you save.

```bash
agy-cli-manager current
agy-cli-manager list
```

`current` should print `work`. In the output of `list`, look for the
`*` beside your active profile.

```text
* work [active, enabled] proxy=-
```

**You're ready.** Start `agy` as usual in your project. You can
[check quota](#check-usage) or [open the dashboard](#dashboard) with just
one account. Add a [second account](#add-a-second-account) to switch.

## Check usage

A live check can contact Google. In Auto mode it can also trigger a switch.
To check `work` now, run

```bash
agy-cli-manager refresh-usage work
```

Percentages show **quota remaining**. For example, `gemini_5h=64.00%` means
64% left in the five-hour window. A dash means a reading is missing.

Use `agy-cli-manager quota-pools work` for saved limits and reset times.
Check `cached_at` after a failed refresh. Add `--refresh` for a live check.
Omit the profile name to check the active account.

## Dashboard

Run `agy-cli-manager` in a terminal. After the walkthrough, look for
`Active: work` and `Switch: manual` at the top.

1. Use ↑/↓ or `k`/`j` to highlight a profile. The `>` follows the cursor.
   Moving it leaves the active account unchanged. Use ←/→ to page through details.
2. Press `V` to see saved quota and reset times. Press `U` for a live check.
   Press `Esc` to return. In the main list, `[64%/48%]` means 64% left in the
   five-hour window and 48% left for the week.
3. Click a menu or press **Tab**. Use ←/→ to move between menus, ↑/↓ to
   choose an action and Enter to run it. **Esc closes the menu.** If you
   opened a menu with a function key, press that key again to close it.
4. On the main screen, press `Q` to quit or `Ctrl+D` to
   [keep monitoring in the background](#keep-monitoring-in-the-background) on Unix.

**With the menu closed, Enter activates the highlighted account.**
Clicking a row only highlights it. Close ordinary AGY sessions before switching.

![Settings dropdown over the account list with Manage features highlighted and the CLI-only proxy option dimmed](docs/dashboard-settings.svg)

<details>
<summary>All dashboard shortcuts by menu</summary>

These keys also work with the menu closed.

| Menu | Shortcuts |
| --- | --- |
| `F2` Accounts | `N` Sign in · `I` Import current sign-in · `A` Activate · `R` Switch to a standby |
| | `E` Enable or disable · `M` Start a one-hour cooldown and deselect if active · `C` Clear cooldown and errors · `D` Remove with confirmation |
| `F3` Quota | `V` View saved limits · `U` Refresh usage · `F` Edit [quota policy](#quota-policy) · `B` Toggle policy |
| `F4` Failover | `1` [Set up failover](#set-up-failover) · `?` Preview next switch · `W` Toggle Manual/Auto · `H` Shared chat history |
| `F5` Settings | `G` [Manage features](#optional-features) · `S` Change sort order · `T` Change redraw interval · `Y` Acknowledge AGY restart |
| `F6` Relay | `2` Start AGY with relay · `L` [Relay settings](docs/RELAY.md#save-relay-settings) · `3` Active sessions · `7` [Approvals](docs/RELAY.md#tool-approvals) · `4` Check requirements · `5` Enable or disable relay · `6` [Automatic startup](#automatic-startup-in-bash) |

</details>

The dashboard redraws local data every 5, 10, 15 or 30 seconds. The manager
can also check usage with Google, normally every 30 minutes per account,
even in Manual mode. To turn off **auto-refresh**, press `G`, highlight
the feature, press Space to uncheck it and save with `S`.

### Automatic startup in Bash

On Linux, set this up once to open relay chats by typing `agy`.

1. Open **F6 → Automatic startup**. Tab to **Enable** and press Enter.
   This adds an `agy` function to `~/.bashrc`.
2. Close the dialog. Press **Ctrl+D** to leave the manager running.
3. Open a new Bash terminal or run `source ~/.bashrc` in your current one.
   Check that `type -t agy` prints `function`. Run `agy` in a trusted project.
   Look for **agy-cli-manager · Local relay** above the AGY banner.

**If it prints `file`**, use `agy-cli-manager relay run` in that terminal.
Detaching leaves the current shell unchanged. Standalone AGY can send
`/relay help` to the model as a prompt.

Use `/model` to choose a model. After an account switch, enter
`/relay models` and pick an ID with `/relay model ID`.
Check the [backend selection](docs/RELAY.md#choose-a-model) with `/relay model`.

After reboot, start the dashboard or [background monitor](#keep-monitoring-in-the-background)
again. A user service can do this at login. If the manager stops, `agy`
reports an error. Restart the manager and retry. Open chats stay connected.

To undo, choose **F6 → Automatic startup → Disable** and reopen Bash.
See [terminal setup and limits](docs/RELAY.md#automatic-startup-in-bash).
Missing this menu? [Install from the current checkout](#from-a-checkout-or-wheel).

### Keep monitoring in the background

Press **Ctrl+D**. Wait for “Detached” before closing the terminal.
Run `agy-cli-manager` to restore your view. Press **Q** to stop and quit.

| Without the dashboard | Command |
| --- | --- |
| Start | `agy-cli-manager monitor start` |
| Check | `agy-cli-manager monitor status` |
| Stop | `agy-cli-manager monitor stop` |

Missing `monitor`? [Install from source](#from-a-checkout-or-wheel).
An open dashboard can resume checks.
The monitor follows your [feature settings](#optional-features) and switch policy.
No relay or `sudo` needed. It stops on reboot and may stop at logout.

<details>
<summary>Start at login with systemd (Linux, optional)</summary>

Quit the dashboard. Stop any running monitor. Run the commands below in Bash.
Create this [user service](https://www.freedesktop.org/software/systemd/man/262/systemd.service.html) once.
For a custom folder, add `--root PATH` before each `monitor` below.

```bash
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/agy-cli-manager.service <<EOF
[Service]
Type=forking
Environment="AGY_BINARY=$(type -P agy)"
ExecStart="$(command -v agy-cli-manager)" monitor start
ExecStop="$(command -v agy-cli-manager)" monitor stop
Restart=on-failure

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now agy-cli-manager.service
agy-cli-manager monitor status
```

To stop and disable it, run
`systemctl --user disable --now agy-cli-manager.service`.

</details>

## Add a second account

Leave `work` active. Close AGY, then open a separate sign-in for `backup`
from your terminal.

```bash
agy-cli-manager login backup
```

When AGY opens, sign in with a **different Google account** and enter
`/quit`. Run `agy-cli-manager list`. Your first account should still be active.

```text
- backup [standby, enabled] proxy=-
* work [active, enabled] proxy=-
```

If you're unsure which sign-in you saved, compare `agy-cli-manager whoami work`
and `agy-cli-manager whoami backup`. These can query AGY if the identity
isn't saved.

## Switch accounts

**For standalone AGY**, close it with `/quit` before switching.
A running session can keep using the previous account from memory.
In your terminal, run

```bash
agy-cli-manager switch backup
agy-cli-manager current
```

When `current` prints `backup`, start `agy` again. To go back, exit AGY and
run `agy-cli-manager switch work` before reopening it. Use
`agy-cli-manager switch-next` to let the manager choose a standby.

**If you started a [relay chat](#keep-your-chat-open-with-the-linux-relay)**,
enter `/relay switch` inside AGY. It waits for running tasks to finish.
All relay chats using this manager switch together.

## Set up failover

Failover means switching to a standby when the active account runs low or
runs out of quota. After [adding a second account](#add-a-second-account),
choose the path that matches how you want to work.

| How you start AGY | What happens after a switch |
| --- | --- |
| [Standalone AGY](#automatic-switching-in-standalone-agy) | Restart AGY yourself. No relay or shared history required. |
| [Linux relay](#keep-your-chat-open-with-the-linux-relay) | The chat stays open. Switching requires sharing conversations between profiles. |

### Automatic switching in standalone AGY

Close AGY. In Manual mode, refresh both accounts and preview the decision.

```bash
agy-cli-manager refresh-usage work
agy-cli-manager refresh-usage backup
agy-cli-manager ensure-active --preview
```

The preview uses saved readings. In Manual mode, look for **Warn and wait
for a manual switch** if either Gemini limit is at **10% remaining** or
below. If both limits are healthy, expect **Keep the current selection**.
You can [change the rule](#quota-policy) before turning on Auto.

To allow automatic switches on future checks, run

```bash
agy-cli-manager switch-mode auto
```

Keep the dashboard open or [detach it](#keep-monitoring-in-the-background)
for scheduled checks. To apply the rule to saved
readings **now**, run `agy-cli-manager ensure-active`. After a switch, check
`agy-cli-manager current` and restart AGY. To stop automatic switching, run
`agy-cli-manager switch-mode manual`.

### Watch for exhaustion in standalone AGY

Between quota checks, the dashboard or background monitor watches for new `Individual quota reached`
entries in AGY logs. In Auto mode these can trigger a switch. Keep
`log-watch` and the quota policy enabled.

- For log watching alone, run `agy-cli-manager watch` in another terminal.
- After a log-triggered switch, restart AGY, then press `Y` in the dashboard
  or run `agy-cli-manager ack-restart`. This prevents repeated switches from
  the old session's errors.
- To inspect new events once, `agy-cli-manager watch --once --no-rotate --json`
  reads them without switching and marks them as read.

### Keep your chat open with the Linux relay

**1. Check your system and accounts.** Choose **Relay → Check requirements**
or run `agy-cli-manager relay doctor`. See [relay requirements](docs/RELAY.md#start-a-chat)
for Bubblewrap and permissions. If disabled, choose **Relay → Enable relay**.

You can [try one account](docs/RELAY.md#start-a-chat) with private history.
To switch accounts, even manually, [add a standby](#add-a-second-account)
and [refresh usage](#check-usage) for both profiles. Close AGY and relay
sessions before continuing.

**2. Preview shared history.** Choose **Failover → Shared chat history**.
Check the folder, profile count and number of chats to copy.

**Sharing applies to every saved profile, including ones you add later.**
All linked profiles can read and update the same chats. Resuming under
another account can send earlier messages to Google under that account.
For separate histories, use [ordinary AGY](#switch-accounts).

Choose **Share** only if you agree. **Cancel** is selected by default.
From the terminal, preview with `agy-cli-manager share-history`.
Add `--apply` to confirm.

Look for `Shared history enabled.` Keep the reported backup. See
[sharing and recovery](docs/RELAY.md#share-history-between-accounts) for
how to unlink profiles later.

**3. Choose how to switch.** In the dashboard press `1`, or run
`agy-cli-manager setup` in a terminal. Use ↑/↓ to choose a preset and
Enter to review it. The manager must verify a standby before switching.

| Preset | At 10% remaining | At confirmed exhaustion | Interrupted work |
| --- | --- | --- | --- |
| Manual | Warn you | Notify you | You decide when to switch and resume. |
| **Balanced (recommended)** | Hold new prompts until running tasks finish, then switch | Switch immediately | Resume eligible tasks that haven't started a reply or used a tool. |
| Aggressive | Interrupt running tasks and switch | Switch immediately | Also resume eligible tasks that used tools. **AGY may repeat an action.** |

**A 0% reading can hide a small remaining balance.** The relay still follows
the threshold rule. Confirmed exhaustion requires AGY to report a quota
error and a fresh check to show zero for the affected model family.

For **Custom**, use ↑/↓ to select a setting and ←/→ to change it. Press
Enter to review. If you see **Required**, press `Q` to exit setup, fix the
issue and reopen setup. **S applies the preset.** Esc goes back.
To preview Balanced from the terminal without saving, use
`agy-cli-manager setup --preset balanced --preview`.

Presets also set the switching mode and threshold **outside the relay**.
They enable the quota policy and keep your pool selection or model family
and time window. Automatic presets enable scheduled usage checks.

**4. Start a relay chat.** With [automatic startup](#automatic-startup-in-bash),
run `agy` in a trusted project folder. For a single launch, open the dashboard there.
Choose **Relay → Start AGY with relay**. Check the folder and active account.
Choose **Start chat**. Use `/quit` to return to the dashboard.

You can also launch directly from the project folder with

```bash
agy-cli-manager relay run
```

To check before sending a prompt, open another terminal in the same folder.
Run `agy-cli-manager relay status`. With one relay chat, expect `frontends 1`.
In chat, use `/relay usage` for saved quota or `/relay usage refresh` for
a live check. Use `/relay switch` to request a switch and `/relay help`
to list commands.
Press `L` in the dashboard to choose a [chat stream](docs/RELAY.md#chat-stream)
or set a [task time limit](docs/RELAY.md#task-time-limit).
Tasks and approvals can wait indefinitely by default.

By default you can edit queued messages. To send a [follow-up](docs/RELAY.md#follow-ups)
during a task, press `L`, check **Send follow-ups immediately** and save with `S`.
Open a new chat. Type while AGY works, then press Enter in **Send now**.
This mode requires manual resume after failover.

For approvals in the same terminal, run `agy-cli-manager relay run --decisions`.
Review the operation, use Tab to select **Allow once**, then press Enter.
Esc cancels. See [tool approvals](docs/RELAY.md#tool-approvals) for the dashboard fallback.

The relay checks the threshold when a prompt arrives or a task finishes.
An immediate switch can interrupt work in other projects. After a successful
switch, automatic resume sends one `continue` prompt to each
[eligible interrupted chat](docs/RELAY.md#choose-when-agy-continues).
Idle and completed chats stay idle. A manual `/relay switch` waits for
running tasks to finish and never sends `continue`.

New thresholds can affect open chats. Relaunch for new exhaustion and
resume settings. See [relay settings](docs/RELAY.md#save-relay-settings)
or [custom setup](docs/REFERENCE.md#failover-setup).

## Quota policy

Press `?` in the dashboard or run `agy-cli-manager ensure-active --preview`
to see the current decision without refreshing usage or switching accounts.

To change just the default Gemini threshold for standalone AGY, use
`agy-cli-manager switch-policy --gemini-threshold 15` for 15% remaining.

A **pool** is a group of models that share a quota. Selecting named pools
replaces the default Gemini rule. To choose pools in the dashboard, follow
these steps.

1. Press `V` to find your pool names. If none appear, press `U` to refresh.
   Press `Esc` to return, then `F` to edit the policy.
2. Use ↑/↓ and Space to select pools. `A` selects all and `C` clears the
   checkboxes. Keep at least one checked. Press `M` to choose **ANY** or **ALL**.
3. Use `+` or `-` for the threshold and `[` or `]` for the maximum age of
   readings. Press `S` to save or `Esc` to cancel. On the main screen, `B`
   toggles the policy without losing your choices.

| Rule | Trigger a warning or switch when | A standby needs |
| --- | --- | --- |
| ANY | At least one selected pool is low | Enough quota in **every** selected pool |
| ALL | Every selected pool is low | Enough quota in **at least one** selected pool |

Suppose Gemini has 9% left and Claude/GPT has 60%. At a 10% threshold,
**ANY** triggers now. **ALL** waits until both are low, even if Gemini
runs out. A pool is low when any current limit is at or below the threshold.
A standby needs fresh, unexpired readings above the threshold for every
limit in a qualifying pool.

To save a rule from the terminal, use the exact name shown by
`agy-cli-manager quota-pools`. This example watches one pool at 10% with
readings up to 30 minutes old. Repeat `--pool` to include more pools.

```bash
agy-cli-manager quota-policy --enabled on --match any --pool "Gemini Models" --threshold 10 --max-age-seconds 1800
```

## If something goes wrong

| What you see | What to do |
| --- | --- |
| `current` prints `-` | Check `agy-cli-manager list`. [Save a profile](#save-your-first-account) if empty. Otherwise close AGY and select a usable profile with `agy-cli-manager switch work`. |
| AGY still uses the old account | Close AGY. Check `agy-cli-manager current`. If the selection is correct, run `agy-cli-manager apply-active` and reopen AGY. |
| Missing quota or an unexpected switch decision | In the dashboard, press `U` for each account. Wait for each check to finish, then press `?` to see the reason. |
| No eligible standby | Run `agy-cli-manager verify-accounts`. Check for a cooldown or quota reset, or add another account. |
| A relay switch or task is paused | Check `agy-cli-manager relay status`. [Review saved work](docs/RELAY.md#recovery) before retrying. |
| The manager lists accounts instead of opening the dashboard | Run `agy-cli-manager features enable dashboard`, then `agy-cli-manager`. |

In standalone Auto mode with no eligible standby, a low but nonzero reading
leaves the account active. At zero, the default Gemini rule can clear the
selection and put the account in cooldown. Check the preview before applying
the rule.

## Optional features

Account management is always available. Run `agy-cli-manager features` to
see the four optional features. All start enabled. In the dashboard press
`G`, select features with the arrows and Space, then press `S` to save.

- **dashboard** opens the account list and menus when you run `agy-cli-manager`.
- **auto-refresh** allows scheduled usage checks. Manual checks still work
  when it's off. `agy-cli-manager refresh-due` checks at most one due account,
  preferring the active account and skipping disabled profiles.
- **log-watch** lets the manager detect new quota errors in AGY logs.
- **relay** allows you to start relay chats. [Automatic startup](#automatic-startup-in-bash)
  is a separate choice. Disable it to restore standalone `agy` in new Bash terminals.
  Running `agy-cli-manager features disable relay` cancels a queued graceful
  switch. Shared history links and standalone switching settings stay in place.
  Restore the feature with `agy-cli-manager features enable relay`.

## Profiles and credentials

Keep `~/.agy-cli-manager` private. It holds credentials, runtime files and
settings. Run `agy-cli-manager status` to check `live_dir`, normally `~/.gemini`.
Even separate manager directories can use the same live AGY directory.
Put `--root` before the command, as in `agy-cli-manager --root ~/other-manager status`.
Use `agy-cli-manager set-live-dir PATH` to change the live directory or omit
`PATH` to clear the setting. [Detach shared history](docs/RELAY.md#share-history-between-accounts)
before moving it.

On Linux, `agy-cli-manager credential-status --json` shows where credentials
are stored. In `auto` mode the manager uses Secret Service when `secret-tool`,
a D-Bus session and the AGY credential are available. Otherwise it uses
the token file. Choose explicitly with `agy-cli-manager credential-backend file`
or `agy-cli-manager credential-backend secret-service`. With Secret Service,
close AGY before using `agy-cli-manager capture-active` to save a renewed
credential into the active profile. Relay support for desktop keyrings
still needs verification.

### Account maintenance

- Exclude a standby with `agy-cli-manager disable backup`. Restore it with
  `agy-cli-manager enable backup`.
- **Account proxies** is grayed out in the dashboard. Use `agy-cli-manager proxy-list`
  or set one with `agy-cli-manager proxy-set work http://127.0.0.1:8080 --label local`.
  Remove it with `agy-cli-manager proxy-clear work`. Enabled proxies apply to
  relay workers and relay quota checks. Standalone checks ignore them.
- Run `agy-cli-manager remove backup` and type the standby's exact name to
  confirm. The copy under `<root>/removed-accounts/` still contains credentials.
  Restore it with `agy-cli-manager add backup PATH` using the recovery directory.
  Removing a profile leaves its Google authorization in place.

[Project overview](README.md) · [Linux relay](docs/RELAY.md) · [CLI and Python reference](docs/REFERENCE.md)
