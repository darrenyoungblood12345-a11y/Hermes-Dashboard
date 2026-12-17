"""HTML fragment routes for the Hermes page sections.

The routes live in their sections' packages (app/modules/<id>/partials.py).
This file only puts them together as the one router main.py includes, until a
registry of modules takes its place."""
from fastapi import APIRouter

from app.modules.agents import partials as agents_partials
from app.modules.chat import partials as chat_partials
from app.modules.connections import partials as connections_partials

# Each section's router has the /partials prefix itself, so this one adds
# none. In the order their routes were in here (no two sections' routes match
# the same address, so the order changes no answer: tests/test_route_table.py).
# The Version, Model and Stats cards (app/modules/status) come in with
# partials_home's router, which holds that section's Stack card.
router = APIRouter()
router.include_router(connections_partials.router)
router.include_router(agents_partials.router)
router.include_router(chat_partials.router)
