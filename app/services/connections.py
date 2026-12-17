"""Connections bar summary for the Hermes page."""
from app.services.platforms import get_platform_statuses


def get_connections_summary() -> dict:
    platforms = get_platform_statuses()
    connected = [p for p in platforms if p["status"] == "connected"]
    return {
        "connected_count": len(connected),
        "total": len(platforms),
        "platforms": platforms,
        # A toggle the running gateway doesn't have yet: Apply restarts it.
        "pending_restart": any(p["pending"] for p in platforms),
    }
