# Hermes OS Dashboard

A self-hosted web dashboard for the Hermes agent. It shows
what your agent has been doing and lets you work with it from a browser: chat, past sessions, cost and usage,
scheduled tasks, memory, skills, projects, a Board for handing work to agents, and more.

The dashboard never edits Hermes's files. It reads your Hermes home (`~/.hermes`) and acts through the
`hermes` program.

**Status: early snapshot (0.1.0).** See "Not there yet" below before you rely on it.

## What you need

- Hermes v0.23 or newer, already set up and used at least once
- Python 3.11 or newer
- [uv](https://docs.astral.sh/uv/)
- Linux or macOS

## Install and run

Clone this repository, then from its folder:

```bash
uv sync
bin/hermes-dashboard doctor
bin/hermes-dashboard serve
```

`doctor` checks your setup and says what to fix. `serve` starts the dashboard at <http://127.0.0.1:5050>.

To run it in the background (a systemd user unit on Linux, a launchd agent on macOS):

```bash
bin/hermes-dashboard service show      # prints what would be installed
bin/hermes-dashboard service install
```

## Settings

All settings live in one file, `~/.hermes/dashboard/dashboard.yaml`. Every key is optional.
`bin/hermes-dashboard config show` prints the settings in effect.

```yaml
server:
  host: 127.0.0.1        # the address to listen on
  port: 5050
  trusted_network: false # true: you say only you can reach the address
hermes:
  bin: ""                # the hermes program; empty: where `service install` found it, else on PATH
  web_ui_url: ""         # a link to Hermes's own web UI, if you run it
agent:
  label: Hermes          # how the pages name your agent
  where: this machine
```

A setting the dashboard can't use keeps its default, and `doctor` lists it.

## Security

**There is no sign-in yet.** By default the dashboard listens on this machine only. If you make it listen on
another address, anyone who can reach that address can read your chats and memory and run your agent. Only do
that on a private network you trust, such as a VPN.

## Not there yet

- Switching sections on and off from the settings file. The `modules` keys are read but not applied yet.
- Sign-in.
- The setup guides some pages point to (`deploy/*.md`) are not included yet.
- Tests are not included yet.
- No license has been chosen yet.
