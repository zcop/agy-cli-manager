# agy-cli-manager

> [!IMPORTANT]
> **agy-cli-manager has merged into [Z AI Hub (zss-ai-hub)](https://github.com/zcop/zss-ai-hub).**
> Follow development and get the latest releases there.

Manage multiple Antigravity CLI (`agy`) accounts from one terminal.
Keep one account active, see how much quota each profile has left, and switch
manually or let a quota policy choose a standby.

The manager works as a command-line tool, a terminal dashboard and a Python
library. The optional Linux relay can keep a chat open across account changes.
Installing the manager leaves the original `agy` command unchanged and starts
no background service.

## Quick install

Requires Python 3.10+ and a working `agy` command. Choose one installer for the latest published release.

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

Open a new terminal and run `agy-cli-manager` to launch the dashboard.
See [first account setup](GUIDE.md#save-your-first-account) or [other installation options](GUIDE.md#installation).

[![Dashboard showing six sample accounts, the active profile and remaining Gemini and Claude/GPT quotas](docs/dashboard-screenshot.svg)](GUIDE.md#dashboard)

## Documentation

| Guide | What you'll find |
| --- | --- |
| [User guide](GUIDE.md) | Install, add accounts, use the dashboard, [choose a failover preset](GUIDE.md#set-up-failover) and [select quota pools](GUIDE.md#quota-policy). |
| [Linux relay](docs/RELAY.md) | Start a chat, share history across accounts and recover from an interrupted switch. Requires Bubblewrap. |
| [CLI and Python reference](docs/REFERENCE.md) | Use JSON output and the Python API in scripts and other applications. |

[Releases](https://github.com/zcop/agy-cli-manager/releases) · [What's new](CHANGELOG.md) · [MIT license](LICENSE)
