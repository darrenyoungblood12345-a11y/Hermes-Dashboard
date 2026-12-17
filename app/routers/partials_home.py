"""HTML fragment routes for the Home page sections.

The routes live in their sections' packages (app/modules/<id>/partials.py).
This file only puts them together as the one router main.py includes, until a
registry of modules takes its place."""
from fastapi import APIRouter

from app.modules.activity import partials as activity_partials
from app.modules.cost import partials as cost_partials
from app.modules.daily import partials as daily_partials
from app.modules.memory import partials as memory_partials
from app.modules.projects import partials as projects_partials
from app.modules.skills import partials as skills_partials
from app.modules.status import partials as status_partials
from app.modules.tasks import partials as tasks_partials

# Each section's router has the /partials prefix itself, so this one adds
# none. In the order their routes were in here (no two sections' routes match
# the same address, so the order changes no answer: tests/test_route_table.py).
router = APIRouter()
router.include_router(cost_partials.router)
router.include_router(daily_partials.router)
router.include_router(skills_partials.router)
# The Stack card's, and also the Hermes page's Version, Model and Stats cards
# (they were in partials_hermes.py): a section's fragments are one router.
router.include_router(status_partials.router)
router.include_router(projects_partials.router)
router.include_router(memory_partials.router)
router.include_router(tasks_partials.router)
router.include_router(activity_partials.router)
