"""The dashboard's sections, one package each.

A module owns everything for one section, so that it can be switched off,
removed or edited without touching the others. This is being built up in
steps: a module's routes move here first (actions.py, partials.py), its
services, templates and static files follow, and a registry then includes only
the modules that are switched on (app.settings: modules.disabled).

Module ids (a package name here, and the name used in dashboard.yaml):

  chat             the Hermes page: chat, sessions, slash commands
  status           version, model, stats, stack
  connections      messaging platforms and the gateway restart
  cost             the Cost card
  daily            Daily Overview
  projects         Projects, with their widgets
  memory           the Memory card
  skills           the Skills card
  tasks            scheduled (cron) tasks
  activity         the Activity card
  repos            the Repos tab
  board            the Board, its API and send-to-agent
  economics        the Economics tab
  agents           other machines' agents, shown read-only (mirrors)
  external_agents  activity reported by Claude Code and Codex

A module may import app's shared code (app.deps, app.config, app.settings,
app.hermes_cli, ...) and, for now, the services under app/services. It must
not import another module's package.
"""
