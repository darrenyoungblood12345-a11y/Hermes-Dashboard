"""What a Home or Hermes section shows when its data can't be loaded."""
from app.db import StateDbUnavailable


def section_error_message(exc: Exception) -> str:
    """Our own failures (missing session store, hermes CLI errors) carry a
    message meant for the page. Anything else is named by its type only, so
    exception text (paths, tokens) never reaches the page."""
    if isinstance(exc, (StateDbUnavailable, RuntimeError)):
        return str(exc)[:300]
    return f"Unexpected {type(exc).__name__} — see the dashboard log for details."
