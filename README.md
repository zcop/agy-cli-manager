# agy-cli-manager

Manage multiple Antigravity CLI (`agy`) accounts from one terminal.
Keep one account active, see how much quota each profile has left, and switch
manually or let a quota policy choose a standby.

The manager works as a command-line tool, a terminal dashboard and a Python
library. The optional Linux relay can keep a chat open across account changes.
Installing the manager leaves the original `agy` command unchanged and starts
no background service.

**[Get started](GUIDE.md#installation)** · [Download a release](https://github.com/zcop/agy-cli-manager/releases) · [What's new](CHANGELOG.md)

![Terminal dashboard showing the active account, standby profiles and remaining quota](docs/dashboard-screenshot.svg)

## Documentation

| Guide | What you'll find |
| --- | --- |
| [User guide](GUIDE.md) | Install, add accounts, use the dashboard and [configure quota switching](GUIDE.md#quota-policy). |
| [Linux relay](docs/RELAY.md) | Start a chat, share history across accounts and recover from an interrupted switch. |
| [CLI and Python reference](docs/REFERENCE.md) | Use JSON output and the Python API in scripts and other applications. |

Requires Python 3.10+ and a working `agy` installation. The Linux relay also
requires Bubblewrap. See the [MIT license](LICENSE).
