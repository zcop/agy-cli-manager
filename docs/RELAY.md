# Linux relay

[Project overview](../README.md) · [Account guide](../GUIDE.md) · [Command and API reference](REFERENCE.md)

The optional relay keeps the AGY chat window open when the manager switches
accounts. The chat window is the **frontend**. A separate **backend worker**
runs AGY in your project, uses the active saved account and saves the conversation.

- [Start a chat](#start-a-chat) with one account.
- [Use `agy` for every relay chat](#automatic-startup-in-bash) in interactive Bash on Linux.
- [Share history](#share-history-between-accounts) to resume a conversation across accounts.
- [Choose a failover preset](../GUIDE.md#set-up-failover) or [build an automatic rule](#build-an-automatic-rule).
- [Request a graceful switch](#graceful-switching) or [enable failover on exhaustion](#failover-on-exhaustion).
- [Save relay settings](#save-relay-settings) for future launches.
- [Use chat commands](#chat-commands), [resume a chat](#resume-a-chat) or [review tool requests](#tool-approvals).
- [Recover a paused switch or interrupted turn](#recovery).

## Start a chat

Use a normal Linux user account. The relay needs AGY on your `PATH`,
`/usr/bin/python3`, Bubblewrap at `/usr/bin/bwrap`, and permission to create
user and network namespaces. AGY 1.5.30 with file-backed profiles is the
tested configuration. Desktop Secret Service integration still needs verification.

In the dashboard, open **Relay** with `F6`. Choose **Check requirements**.
If needed, choose **Enable relay**. Both actions work before sign-in.
You can also check from the terminal.

```bash
agy-cli-manager relay doctor
agy-cli-manager features
agy-cli-manager current
```

`relay doctor` checks executable locations and directory permissions. It
works even when the relay is disabled. It reads no credentials, creates no
manager files and opens no sockets. A failed check returns exit code 1.
The launcher tests namespace isolation at startup and stops if it fails.
Some distributions restrict namespaces or require an administrator to install
Bubblewrap. The manager never requests sudo or changes these policies.

If needed, run `agy-cli-manager features enable relay`. To select a profile,
replace `work` with an account name. Skip login if you already saved it.
You can also import an existing login with `agy-cli-manager import-current work`.

```bash
agy-cli-manager login work
agy-cli-manager switch work
```

Open the dashboard in a **trusted project directory**. Choose **Relay →
Start AGY with relay**. Check the folder and the active account, then choose
**Start chat**. The highlighted account can differ from the active one.
Use `/quit` to return. Dashboard checks pause while the chat uses your
terminal. A separate background monitor keeps running if already started.

For a direct launch from the same folder, run

```bash
agy-cli-manager relay run
```

Enter `/relay help` in the chat. Exit with `/quit`. The relay runs only for
this launch. **Relay → Active sessions** shows open chats across folders.
Select **Refresh** for the latest activity. Closing a separate dashboard or
stopping the background monitor leaves relay chats open.
Installation alone leaves `agy`, shell startup files, firewall and certificate
store unchanged. It starts no service.

### Automatic startup in Bash

Choose **Relay → Automatic startup → Enable** in the dashboard. The shortcut
is `6`. The dialog selects **Cancel** by default. Use Tab to select **Enable**
and press Enter. For the terminal equivalent, preview the change and then enable it.

```bash
agy-cli-manager relay auto-start enable --preview
agy-cli-manager relay auto-start enable
```

Enabling adds a managed `agy` function to `~/.bashrc`. It uses the installation
or checkout that enabled it and the same manager root. No `sudo` is needed.
Keep that installation in place. Disable automatic startup before moving it.
Check the [saved configuration](REFERENCE.md#automatic-relay-startup) with
`agy-cli-manager relay auto-start status`.

1. Leave the dashboard open, press **Ctrl+D** on the main screen to detach, or run
   `agy-cli-manager monitor start`. A [user service](../GUIDE.md#keep-monitoring-in-the-background)
   can start the monitor at login.
2. Open a new interactive Bash terminal or run `source ~/.bashrc` once
   in each existing Bash terminal where you want to use the relay.
   Run `type -t agy`. Expect `function`. If you see `file`, this shell
   still launches the executable directly.
3. Go to a trusted project folder and type `agy`. Look for **agy-cli-manager ·
   Local relay** above the AGY banner. To verify routing without sending
   a prompt, run `agy-cli-manager relay status` in another terminal
   in the same folder. Opening the chat should increase `frontends` by one.
   A backend worker can stay idle until the first prompt.

The frontend shows your project path using an empty directory inside the
sandbox. Only the backend works in the real project. For paths reserved by
the sandbox, the launcher prints **Backend project** and AGY shows `/work`.

Choose a color scheme once. New relay chats share the choice across
projects and accounts. Use `/theme` to change it and `/quit` to save.
The relay keeps the color preferences and AGY's completed setup flag
in `relay/appearance.json` under the manager root.

**Workspace trust** is separate. Choose **Yes, I trust this folder** only
in a project you trust. After you quit, the relay remembers AGY's decision
for that exact directory. Other projects and subfolders ask separately.
If AGY shows a fallback `/work` path, the relay skips saving trust.
Backend permissions stay unchanged. To ask again, close the chat and run
`agy-cli-manager relay forget-trust` from that folder.

If you see your Google sign-in without the local relay notice, exit
with `/quit`. Standalone AGY can treat `/relay help`
as a model prompt and run tools. Launch with `agy-cli-manager relay run`
to use the relay from a terminal opened before setup.

Each launch starts a private relay in the current project with the
[saved defaults](#save-relay-settings). Starting the manager alone opens
no AGY chat or relay server. Use `/quit` to close a chat and type `agy`
to open another.

**If the manager stops**, open chats stay connected. The Bash function
refuses new launches until the dashboard or monitor is running again.
It also stops on errors if the relay is disabled or the installation
is missing. It never falls back to standalone AGY.

**Scope.** Already open terminals keep their previous command definitions.
Other shells, scripts, `command agy` and an explicit path to the executable
bypass the function. These can connect directly to Google.

**Undo.** Choose **Relay → Automatic startup → Disable** or run
`agy-cli-manager relay auto-start disable`. This removes only the managed
block. Reopen Bash. Disabling the relay feature alone leaves the function
in place.

### What can access your data

| Component | Access |
|---|---|
| Frontend | Runs in an empty workspace with a temporary home, local key and read-only conversation snapshots. Its HTTP listener is local to the sandbox. It has no direct internet route. |
| Relay | Runs separately from the frontend. They communicate through a private Unix socket under `/tmp`. |
| Backend | Runs on the host with your file permissions. It can edit project files, execute tools and send prompts, history, attachments and project context to Google using the account's network settings. |
| Manager | Stores profiles under `~/.agy-cli-manager` by default. Switching can update the live profile under `~/.gemini` and the configured keyring. |

**Only the frontend is sandboxed.** Avoid putting secrets in prompts.
Print-mode prompts can appear in process arguments. In print mode, AGY
receives `@file` as literal text. The backend decides how to use it.

The relay stores chat mappings and turn metadata under `<root>/relay/`.
The journal omits prompts and answers. AGY keeps its own history and logs.
Frontend diagnostics use a 512 KiB memory buffer that disappears on exit.
Passing `--log-file` with a writable sandbox path bypasses filtering and this limit.

## Share history between accounts

For account switching, save at least two profiles and enable shared history.
A single-account relay can keep its private history.

In the dashboard, choose **Failover → Shared chat history**. Review the
folder and profile count. Use Tab to select **Share**, then Enter to confirm.
The same menu offers **Unlink** after sharing is enabled.

**Every linked account can read and update the same conversations.**
Resuming under another account can send earlier messages to Google under
that account. Only link profiles that should share this data. The migration
itself is local. Credentials, settings, logs and summary indexes stay separate.

1. Close AGY workers using the affected saved profiles.
2. Preview the live directory and counts with `agy-cli-manager share-history --json`.
3. Review the target, normally `~/.gemini/antigravity-cli/conversations/`.
4. Run `agy-cli-manager share-history --apply`. Keep the reported backup.

The manager copies chats to the live directory, preserves private originals
under `<root>/history-backup-*/` and links saved homes to the shared directory.
New and reimported profiles inherit the link. Duplicate IDs, unexpected links
and SQLite sidecar files in private history can block migration.

If interrupted, keep the staging directory and backups. Close AGY in the affected
profiles and preview again. When `resuming` is true, repeat `agy-cli-manager share-history --apply`
with the same manager root. The manager verifies its copies before continuing.
If it cannot establish ownership, preserve both copies for manual review.

To remove the links, close the workers and run
`agy-cli-manager share-history --detach --apply`. Repeat that command if
detach was interrupted. Chats remain in live storage. Profiles can create new
private history. Detach before moving the live directory or reverting to an
older manager. Disabling the relay leaves the links in place. The manager's
`share-history` command works independently, including during recovery.
The original `relay share-history` command remains available with relay enabled.

## Graceful switching

An explicit `/relay switch` always waits for current work, including tools
and approvals, to finish. It never adds a `continue` prompt. All workspaces
using the same manager root share one active account and one threshold
rule. If you use `--root PATH`, put it before the subcommand in every terminal.

**The relay waits for your request by default.** Interactive AGY shows a local warning when the
manager's [quota policy](../GUIDE.md#quota-policy) matches. The warning names
the low pools, their limiting windows when known and the remaining percentages.
You can keep working or request a switch with `/relay switch`. The warning
adds no backend prompt. Print and structured output omit it.

The manager checks credentials and quota, decides whether to stay, warn or
switch, and selects the replacement. It applies the credentials and handles
rollback and recovery. The relay reports AGY errors, checks whether a chat
can resume, and coordinates workers across workspaces. Manager Manual mode
always prevents automatic account changes.

### Choose which pools to watch

Use `F` in the dashboard or `agy-cli-manager quota-policy` to select pools.
For example, this rule warns once either pool reaches 10% remaining.
Use the exact names from `agy-cli-manager quota-pools`.

```bash
agy-cli-manager quota-policy --enabled on --pool "Gemini Models" --pool "Claude and GPT models" --match any --threshold 10
agy-cli-manager relay graceful --preview
```

| Selection | Warn or request a switch when | Required on the standby |
| --- | --- | --- |
| Single pool | The selected pool is low | That pool is available |
| ANY | At least one selected pool is low | Every selected pool is available |
| ALL | Every selected pool is low | At least one selected pool is available |

A pool is low when any fresh limit with a future reset reaches the threshold.
Availability requires every reported limit to be fresh, unexpired and above
the threshold. Missing or stale data cannot prove either condition. With ALL,
AGY can reject a prompt for one model while another pool remains usable.
Check `/relay usage` or [change models](#choose-a-model) with `/model`.

Without a configured pool policy, the relay uses its family rule. The default
is either Gemini window at 10% or less. Disabling quota switching suppresses
warnings and automatic requests. An explicit `/relay switch` remains available
and checks the standby's family quota.

For example, refresh usage for your active account and a saved standby named
`backup`. Both refreshes contact Google. Then enter `/relay switch` in chat.

```bash
agy-cli-manager refresh-usage
agy-cli-manager refresh-usage backup
```

Manual requests use cached readings and can be made before the active account
is low. The standby needs valid credentials, shared history and enough quota
under the applicable rule. The manager rechecks eligibility before switching.

## Build an automatic rule

For a guided setup, [choose a preset](../GUIDE.md#set-up-failover).
To change just the threshold rule, use `relay graceful`. Automatic switching
requires manager Auto mode, shared history and an enabled
[quota policy](../GUIDE.md#quota-policy). The last command below previews
a rule without saving it or making a live check.

```bash
agy-cli-manager switch-mode
agy-cli-manager quota-policy
agy-cli-manager relay graceful --mode auto --wait hold --preview
```

Remove `--preview` to save. The first frontend to observe a match when a
prompt arrives or a turn finishes requests one switch for the whole manager
root. The manager rechecks the rule and verifies a standby before switching.

| Setting | Options |
|---|---|
| `--mode` | `manual` warns and waits for your request. `auto` requests a switch when the rule matches. |
| `--family` | Family rule only. Use `gemini` or `other` for Claude and GPT. |
| `--window` | Family rule only. Use `short` for five hours, `weekly` or `either`. |
| `--threshold` | Family rule only. Percentage remaining, from 0 to 100. |
| `--wait hold` | Keep new prompts local while current turns finish. A successful switch runs held prompts on the new account. Disconnecting drops them. |
| `--wait idle` | Accept more work on the current account until all workers are idle together. Continuous traffic can postpone the switch indefinitely. |
| `--wait immediate` | Interrupt other running chats as soon as the relay observes a match and the manager verifies a standby. Requires `--mode auto`. |

Use `agy-cli-manager relay graceful --mode auto --wait immediate` to change
the timing without changing [resume settings](#choose-when-agy-continues).
**A switch can interrupt tools in other workspaces.** Check for side effects
before repeating work. A manual `/relay switch` still waits. If quota runs
out while waiting, [failover on exhaustion](#failover-on-exhaustion) can
interrupt the remaining tasks if enabled.

The family rule requires both standby windows to exceed the manager's family
threshold and, for automatic requests, the relay threshold. A selected pool
policy takes precedence over those family settings for threshold switches.
While a relay is open, a matching pool rule found by a dashboard refresh
or the log watcher waits for a relay turn boundary. The manager rechecks
quota before changing accounts. Closing the last frontend restores standalone
handling on the next check.

With `auto-refresh` enabled the relay can check active usage between turns,
normally at most once every five minutes, and check one stale standby at most
once per minute. There is no periodic relay polling loop.

Use `agy-cli-manager relay graceful --json` to inspect the rule. Changing
`--mode` back to `manual` cancels a pending automatic request. To request or
cancel a graceful switch from another terminal, run `agy-cli-manager relay switch`
or `agy-cli-manager relay switch --cancel`. Cancelling suppresses the current
automatic quota reading. A new reading or a changed pool policy can trigger
the rule again. Changing the pool selection cancels a pending request at the
next turn boundary.

## Failover on exhaustion

Failover is off by default. To allow interruption on verified exhaustion
for one launch, run the following command.

```bash
agy-cli-manager relay run --failover
```

**AGY may still accept prompts at 0%.** The reported percentage can hide
a small remaining balance. Before sending a prompt, the relay follows
your [threshold rule](#build-an-automatic-rule) even at 0%. For example,
with **Notify me and wait**, your prompt goes to the active account.
**Balanced** waits for running tasks to finish. **Aggressive** can still
interrupt them at the configured threshold.

Exhaustion failover requires a backend quota error, shared history, manager
Auto mode, an enabled quota policy, `auto-refresh` and a verified standby.
An individual or weekly quota error triggers a fresh usage check even if
cached usage looked healthy. A generic HTTP 429 alone does not trigger a
switch. Verification uses a 15-second timeout and a one-minute cooldown.
Disabling `log-watch` skips the fallback scan of new backend log lines.

With a configured pool policy, its ANY or ALL condition must also match.
The standby must satisfy the pool policy **and** have verified quota in
both windows of the interrupted model's family. A healthy unrelated pool
alone cannot resume that work.

The manager must confirm zero quota for the affected family. The default is
Gemini. Known Claude and GPT models use the other family. Unknown model
families disable automatic exhaustion switching. With Secret Service,
independent or unverified AGY sessions can block credential replacement.

**One frontend can interrupt busy workers across all workspaces.** The relay
stops them and confirms shutdown before replacing credentials. One successful
failover also satisfies any pending graceful request.

### Save relay settings

Choose **Relay → Relay settings** in the [dashboard](../GUIDE.md#dashboard) or press `L`.
Use Up/Down or `j`/`k` to select a setting.
Press Space or Left/Right to change the value. With **Automatic resume**
selected, move down to **Include tasks that used tools** to change the
checkbox. Press `D` to restore the defaults in the draft. Save with `S`
or discard changes with Esc.

Run `agy-cli-manager relay settings` to see the same choices in a terminal.
These commands save automatic resume with the checkbox cleared and start a chat.

```bash
agy-cli-manager relay settings --failover on --continuation automatic
agy-cli-manager relay run
```

Changes apply to future launches in every workspace using this manager
root. Open frontends keep their settings. The [threshold rule](#build-an-automatic-rule)
stays independent. Use `agy-cli-manager relay settings --reset` to turn
failover off and restore the defaults. See the
[command reference](REFERENCE.md#relay-launch-defaults) for JSON output.

### Chat stream

In **Relay settings → Chat stream**, choose what appears in interactive chats.

- **Compact** (default) shows replies and short labels like `· File read`.
- **Chat** shows live actions such as `· Reading AGENTS.md · 11 lines` and
  `· Searching the web · done`. It labels familiar commands like Git checks
  and tests without printing arguments. AGY can show filenames and thinking text.
- **Full** shows all updates for troubleshooting. Tool arguments and results
  can reveal secrets and file contents to anyone viewing the chat.

Save Chat for new sessions.

```bash
agy-cli-manager relay settings --stream chat
```

Use `agy-cli-manager relay run --stream full` for one diagnostic session.
All three views keep your backend and failover choices. In offline tests
with AGY 1.5.31, only the ACP backend sent thinking text. **Chat** sends
it to AGY's native thinking display. AGY controls how much you see.
It can save this text in the temporary frontend history, but leaves it
out of the answer and the next prompt. **Full** prints it as ordinary text.

To use ACP for one chat, run `agy-cli-manager relay run --decisions --stream chat`.
This enables [decision forwarding](#tool-approvals) and requires manual
resume after a switch.

Displaying an update cannot run or approve a tool. Print and JSON output
keep their usual format. Long tool results and command lists can slow the
display and fill the frontend history sooner.

### Follow-ups

In **Relay settings** (`L`), choose how to send a message while AGY works.
Press `S` to save. The choice applies to new interactive chats.

- **Unchecked** (recommended default). AGY queues messages in the frontend. Press Up to
  edit a queued message before the current reply finishes.
- **Send follow-ups immediately**. Start typing plain text during a task.
  In **Send now**, press Enter to send it directly to the running backend
  or Esc to cancel. AGY decides when to use it. It can combine the message
  with a tool result in the same turn.

Try it for one launch or save it for new chats.

```bash
agy-cli-manager relay run --follow-up immediate
agy-cli-manager relay settings --follow-up immediate
```

Use `--follow-up queue` to return to the editable queue. Immediate mode
uses [ACP approvals](#tool-approvals) in a foreground Linux terminal.
Resume manually after failover. Your saved automatic resume choice still
applies when you return to Queue.

Only **Send now** bypasses the frontend queue. It accepts one line of text
up to 2,048 UTF-8 bytes. Direct messages skip the frontend transcript.
Commands starting with `/`, `!` or `@`, attachments and existing drafts
stay with AGY's editor. Opening a native menu can keep typing in that
editor for the rest of the task. Immediate also asks AGY to release queued
messages as soon as it can. AGY may wait until the reply ends.

If the task ends or asks for approval, the input box closes. Unsent drafts
are discarded. If delivery is unclear, check the conversation before
retrying. The manager never resends the message automatically.

### Task time limit

**Unlimited** is the default. After a minute without a visible update,
the relay can show one reminder per turn. It avoids interrupting streamed
answers. A queued message waits locally for the account switch.
The idle worker timer starts only after a reply finishes.

To limit work per prompt, change **Task time limit** in Relay settings.
Questions, approvals and terminal confirmations pause the clock.
If AGY resumes automatically after a switch, it uses the remaining time.
At the limit, the relay stops the worker and asks you to review the turn.

Save a one-hour limit for new chats or remove it for one launch.

```bash
agy-cli-manager relay settings --task-timeout-seconds 3600
agy-cli-manager relay run --task-timeout-seconds 0
```

### Choose when AGY continues

**Only interrupted chats can resume automatically.** This includes the chat
that hit the quota limit and other chats interrupted by exhaustion or an
[immediate threshold switch](#build-an-automatic-rule).
Idle chats and chats that finished before the switch wait for your next message.

Each open AGY window follows its own **After failover** setting.

- **Manual resume** (`--continuation manual`) waits for you to review the
  interruption and resume the task.
- **Automatic resume** (`--continuation automatic`, the default with failover)
  sends one `continue` to each eligible interrupted chat after a successful
  switch. By default, AGY must have saved your prompt without starting a
  reply or using a tool.

Under **Automatic resume**, check **Include tasks that used tools** to also
resume interrupted tasks where a tool was running or had finished. This is
optional. **AGY may repeat an action**, so we recommend it only for work
that's safe to repeat, such as running tests. If AGY was publishing a release
or sending a message, check whether the action succeeded before resuming.

To include tool work for one launch, run

```bash
agy-cli-manager relay run --failover --include-tool-work
```

On `relay run`, use `--failover` or `--no-failover` to override the saved
choice for one frontend. With failover enabled, `--include-tool-work` selects
automatic resume and checks the box. `--continuation automatic` alone clears
the box for that launch. These flags leave the defaults unchanged.
With failover disabled, the frontend never sends an automatic prompt.
It can still be interrupted by an immediate threshold switch or by
another frontend triggering failover.

Automatic resumption requires an existing shared chat, an ordinary text prompt,
and matching worker events and saved history. The replacement resumes the
same conversation ID. AGY records the extra `continue` in history. The relay
never replays the original prompt or makes a second automatic attempt.

- [Graceful switches](#graceful-switching) wait for current work to finish
  and never send `continue`. A prompt blocked before generation stays local.
- Partial replies, pending decisions, interrupted first turns, slash
  commands and uncertain history require [review](#recovery). A failed tool
  also requires review unless AGY already moved on to another tool.
- With `--decisions`, the relay always waits for your review after a switch.
  It ignores the saved choice and rejects any command-line request to
  resume automatically. The active backend profile controls permissions.

Failed or unavailable switches [pause new work](#recovery).

## Choose a model

Use `/model` to choose a model and effort. Its menu keeps the list from
when you opened AGY. After an account switch, you can stay in the chat.

1. Enter `/relay models` to see the active account's model IDs.
2. Enter `/relay model ID` with an ID from the list. This overrides the
   picker for this session. AGY's banner may still show the old model.
3. Check the backend selection with `/relay model`. If the switch
   interrupted a task, review its progress before continuing.

Use `/relay model default` and `/relay effort default` to follow the picker
again. The relay checks the model and effort before sending a prompt or
an automatic `continue`. If unavailable, the message stays local.

The manager runs `agy models` under the active saved profile. This can
contact Google. It caches the list for up to 15 minutes per account.
Use `/relay models refresh` to check again now. With Bash routing enabled,
`agy models` also lists IDs in your terminal.
The isolated frontend receives the model IDs and display names. It starts
with the saved profile's preference, then the live AGY preference, then
the first available model. If discovery fails, only **Backend default**
appears. You can retry with `/relay models refresh`.
Print and stream-JSON clients keep their existing launch flags.

## Chat commands

Use the `/relay` prefix to address the relay. Native AGY may handle other
slash commands locally. Changes in a frontend menu do not necessarily reach
the backend.

If AGY's `/usage` panel keeps loading, press **Esc**. The isolated frontend
has no Google login. Use `/relay usage` for an instant reading or
`/relay usage refresh` to ask the manager to check Google. A failed check
leaves the saved reading and its timestamp intact.

| In chat | Effect |
|---|---|
| `/model` | Choose a [model and effort](#choose-a-model) for the next prompt. |
| `/relay models` | List current account models. Add `refresh` to bypass the cache. |
| `/relay usage` | Show saved quota left by pool and time to reset. `due` means the reset time has passed. `?` means unknown. |
| `/relay usage refresh` | Check the active account online without sending a chat prompt. |
| `/relay switch` | Request a graceful account switch or retry a paused switch. |
| `/relay switch status` | Show the switch state, pause reason, quota policy and whether the selected pools match. |
| `/relay switch cancel` | Withdraw a request or lift a recoverable switch pause. Account checks still apply. |
| `/relay current` | Show the selected backend ID and cancel a failed selection. |
| `/relay resume` or `/relay resume ID` | List up to ten recent mapped chats or select one by ID or unique prefix. |
| `/relay new` or `/relay clear` | Start a new chat on the next prompt. Saved chats remain available. |
| `/relay compact` | Ask the backend to summarize the current chat. This can consume quota. |
| `/relay model ID` or `/relay effort LEVEL` | Set an override for this launch. Omit the value to inspect it or use `default` to clear it. |
| `/relay stop` | Stop the worker between turns. Discard prompts and compaction requests while stopped. |
| `/relay restart` | Restore the connection if offline. A fresh worker starts on your next prompt. |
| `/relay cancel` | Interrupt an unanswered picker if AGY has returned to the prompt. |

Put relay options before `--` and AGY arguments after it. Use `agy-cli-manager models`
to check model IDs. Each interactive or stream-JSON frontend keeps one worker
for up to 300 idle seconds. Set `--worker-idle-seconds 0` to disable reuse.
Print and compaction requests use one-time workers. Closing the frontend
stops its worker. Idle workers hold credentials in memory until they exit.

```bash
agy-cli-manager relay run --worker-idle-seconds 60 -- --effort high
agy-cli-manager relay run -- -p /usage
```

## Resume a chat

Use native `/resume` to load a transcript. The frontend receives read-only
snapshots from the ten most recently modified mapped chats in this workspace,
up to 32 MiB total. The backend saves the actual messages. For an older or
larger chat, list the IDs and load one full snapshot under `/tmp`.

```bash
agy-cli-manager relay history
agy-cli-manager relay run -- --conversation ID
agy-cli-manager relay run -- --continue
```

`--continue` opens the most recently modified chat. Use `/relay resume ID` to
change where the next message goes while leaving the current screen intact.
Check `/relay current` if unsure. A failed selection blocks
new prompts until you choose a valid chat, use `/relay current` or start a new
one. Only one worker can write a given chat at a time.

Exit with `/quit`. AGY treats `.q` as a chat message. If a turn was interrupted,
review the chat and any tool effects before acknowledging it. Acknowledging
keeps the saved message in history. The relay sends only your next prompt.

For persistent workspace labels use `agy-cli-manager relay run --titles`,
rename a chat with `/rename` and exit normally with `/quit`. Use `--titles`
on subsequent launches to restore labels. Titles of up to 200 printable
characters appear in `relay history` and its JSON output. Treat them as
sensitive. A crash or redirect can prevent a rename from being saved.

## Tool approvals

**Plan mode is unavailable.** The relay rejects `--mode`, `--sandbox`,
`--settings`, `--agent` and permission overrides such as
`--dangerously-skip-permissions` before launch. The active saved profile
controls backend permissions. Already allowed operations can run without
a picker. If AGY finishes without a reply, the relay shows a local notice.
An empty answer alone cannot tell you whether a tool ran. Check what
changed before retrying. The relay does not repeat the request.

Use `agy-cli-manager relay run --decisions` for experimental approvals and
questions. Resume interrupted tasks manually. AGY's approval events lack
the step numbers the relay uses to verify saved progress.

**In an interactive Linux terminal**, the manager opens a review dialog
over the chat. Read the exact operation and scroll to the end. Tab selects
**Allow once** and Enter confirms. **Cancel** is selected by default.
Esc cancels. Either choice returns you to the chat. Ordinary questions
still appear in AGY.

The manager takes over the keyboard and screen for review and for
[immediate follow-ups](#follow-ups). A private connection
delivers your choice to the waiting worker. Chat text cannot approve a tool.
Review details may contain sensitive arguments.

You can leave a decision open. A graceful switch waits for it. Cancellation,
a disconnect, worker failure or an immediate switch invalidates the request.
An old approval cannot authorize a replacement worker.

**Dashboard fallback.** If the manager cannot take over the terminal, AGY
shows a permission picker instead. The spinner can keep moving while the
worker waits for you.

- **Deny** rejects once. Skipping a permission cancels it.
- If the relay cannot read a selection, it asks once more. Choose **Review**
  to send the same request to the manager or **Deny** to stop. A blank
  reply or a second unreadable choice cancels the request.
- **Review in manager** pauses AGY. Open **Relay →
  Approvals** (`7`) in the dashboard. Match the short ID to the chat, then
  press Enter to review the operation. Scroll to the end and select
  **Allow once** to approve. **Cancel** is selected by default.
- Press `R` to refresh the list. Esc leaves the list without claiming a
  request. Once you open a request, Esc cancels it. Only one reviewer
  can open each request.
- You can also run the displayed `agy-cli-manager relay confirm REQUEST_ID`
  command in another terminal as the same user. Type `ALLOW` to approve
  once or press Enter to cancel.
- **Questions** support one selection from 2–20 options. Press Esc to skip.
  Unsupported or skipped questions pause the turn for review. Free-form
  answers, multiple selections, persistent grants and effort overrides are unavailable.

Decision mode accepts up to four inline PNG or JPEG images with a regular
text prompt, totaling 2 MiB decoded. The complete request including history
must fit within 4,000,000 bytes, or 32 MiB in interactive Full mode.
The backend may save and send images to Google.
Interactive image paste and live Google tool approvals remain unverified.

## Recovery

In another terminal, use the same project directory and manager root.
The following commands read local state and accept `--json`.

```bash
agy-cli-manager relay status
agy-cli-manager relay workers
agy-cli-manager relay sessions
```

**Backend AGY crashed.** The chat stays open. If a task was running,
review the pending request and any tool effects before continuing.
If the worker was idle, the next interaction shows a notice. A new
worker starts when needed.

**Relay crashed.** The interactive chat stays open. Its launcher restarts
the relay automatically. Your chat selection, model, effort and `/relay stop`
setting survive. A new prompt sent during restart can wait locally until
the relay is ready. The next interaction shows “Relay restarted”.

**After a crash, you decide what to send next.** Recovery never sends
`continue` or replays a prompt or approval. Check `agy-cli-manager relay sessions`
and any tool effects. A tool in a separate session may still be running.
If a request is pending, acknowledge it after review. Then type your next prompt.

**Relay is not running.** If recovery fails or the relay crashes again
within 30 seconds, enter `/relay restart` in the same chat. Other messages
are discarded while offline. If restart fails, run `agy-cli-manager relay doctor`
in another terminal.

**Launcher crashed.** If the foreground `agy-cli-manager relay run`
process dies, the sandbox closes and its temporary files are removed.
Closing the dashboard has no effect on the chat.

**Switch paused.** If no standby qualifies, current jobs can finish. The
relay stops idle workers and refuses new prompts across all workspaces.
A shutdown failure or credential rollback also pauses new work. Check
`/relay switch status`. Refresh a standby with `agy-cli-manager refresh-usage NAME`
and retry with `/relay switch`, or use `/relay switch cancel` to keep the current
account if usable. Held prompts from a failed switch are discarded. Send a
fresh prompt after recovery.

**Quota still at zero.** Use `/relay switch status` to check for a pending or
paused switch. A reading of 0% alone follows the threshold rule. If AGY
actually rejected the prompt, review the interrupted task before retrying.
Run `agy-cli-manager refresh-usage` to check the active account.

**Chat unavailable.** If the active account has no copy of a mapped chat,
return to the account that saved it or start a fresh chat with `/relay new`.

**Credentials unconfirmed.** If a switch was interrupted, check
`agy-cli-manager status` and the pending target in `relay status`.
Run `agy-cli-manager switch NAME` to reapply the intended account.
Cancellation and frontend restarts cannot clear this condition.

**Turn interrupted.** Check the [task time limit](#task-time-limit) if the worker timed out.
To interrupt a busy turn, get its request ID from `relay workers` and run
`agy-cli-manager relay cancel REQUEST_ID`. Cancellation cannot undo tool
effects. Once the worker has stopped, review the conversation and file changes.
Use `agy-cli-manager relay acknowledge REQUEST_ID` only after review. This
releases the pending turn without replaying it. Send a new prompt to continue.
