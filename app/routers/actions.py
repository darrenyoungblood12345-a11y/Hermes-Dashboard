"""Phase 3 mutating actions. Every endpoint returns the refreshed HTML
fragment for the section it affects, so HTMX swaps show the new state.

The routes live in their sections' packages (app/modules/<id>/actions.py).
This file only puts them together as the one router main.py includes, until a
registry of modules takes its place."""
from fastapi import APIRouter

from app.modules.agents import actions as agents_actions
from app.modules.board import actions as board_actions
from app.modules.connections import actions as connections_actions
from app.modules.daily import actions as daily_actions
from app.modules.projects import actions as projects_actions
from app.modules.status import actions as status_actions
from app.modules.tasks import actions as tasks_actions

# Other code imports these from here: web chat's /cron
# (services/slash_commands.py), the Board's send and the Economics tab's
# actions (board_send.py, actions_economics.py), and the Repos tab's "Scan
# now" (actions_repos.py).
from app.modules.tasks.actions import perform_cron_action, run_cron_job  # noqa: F401
from app.routers._shared import _form_error  # noqa: F401

# Each section's router has the /actions prefix itself, so this one adds none.
# In the order their first route was in here (no two sections' routes match
# the same address, so the order changes no answer: tests/test_route_table.py).
router = APIRouter()
router.include_router(tasks_actions.router)
router.include_router(agents_actions.router)
router.include_router(status_actions.router)
router.include_router(connections_actions.router)
router.include_router(daily_actions.router)
router.include_router(projects_actions.router)
router.include_router(board_actions.router)
