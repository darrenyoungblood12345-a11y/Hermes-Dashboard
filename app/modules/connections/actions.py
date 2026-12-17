"""The Connections card's actions: switch a messaging platform on or off, and
Apply, which restarts the gateway so it runs the switches."""
import time

from fastapi import APIRouter, Form, Request

from app.deps import templates
from app.hermes_cli import set_config, start_hermes
from app.services import platforms as platforms_service

router = APIRouter(prefix="/actions")

# How long Apply waits for `hermes gateway restart` (platforms.py has why).
# Read at call time by _restart_gateway, as is start_hermes.
GATEWAY_RESTART_FAIL_FAST_S = platforms_service.GATEWAY_RESTART_FAIL_FAST_S


def _render_connections(request: Request, error: str | None = None, restarted: bool = False,
                        record: bool = True):
    from app.services.connections import get_connections_summary

    # Every connections action records its outcome: a failure or the
    # restart stays on the card through the 60 s poll until the next action
    # (the restart note for RESTART_NOTE_TTL_S at most). A restart under way
    # stays until Hermes has done it (platforms.gateway_restart_ended).
    if record:
        platforms_service.last_action_error = error
        platforms_service.restart_refusal = None
        platforms_service.gateway_restarted_at = time.time() if restarted else None
    platforms_service.get_platform_statuses.cache_clear()
    return templates.TemplateResponse(request, "partials/connections.html", {
        "summary": get_connections_summary(),
        **platforms_service.connections_card_state(),
        "announce": True,
    })


KNOWN_PLATFORMS = {"discord", "telegram", "slack", "whatsapp", "signal"}


@router.post("/connections/{platform}/toggle")
def connection_toggle(request: Request, platform: str, enabled: str = Form(...)):
    if platform not in KNOWN_PLATFORMS:
        return _render_connections(request, error=f"Unknown platform: {platform}")
    value = "true" if enabled == "true" else "false"
    try:
        was_enabled = platforms_service.configured_enabled(platform)
        set_config(f"platforms.{platform}.enabled", value)
        # The first toggle since the gateway started: the gateway runs this.
        platforms_service.record_toggle(platform, was_enabled)
        error = None
    except Exception as e:
        error = f"toggle failed: {str(e)[:200]}"
    return _render_connections(request, error=error)


@router.post("/connections/apply")
def connection_apply(request: Request, force: str = Form(""), refusal: str = Form("")):
    """Apply: restart the gateway so it runs the toggles. Hermes v0.23 refuses
    to restart a gateway that runs live sessions (chat turns, cron runs,
    background delegations) unless told `--yes`, and says which: the card
    shows that and offers "Restart anyway" (*force*, for the *refusal* it
    showed, by its id). A card rendered before it posted the id agrees to
    nothing: it is asked again."""
    if force == "1":
        _restart_anyway(refusal)
    else:
        _restart_gateway(forced=False)
    return _render_connections(request, record=False)


def _restart_anyway(refusal_id: str) -> None:
    """"Restart anyway" (platforms.restart_anyway), only while a restart is
    still pending, with this module's CLI and fail-fast wait."""
    platforms_service.restart_anyway(refusal_id, start=start_hermes, wait_s=GATEWAY_RESTART_FAIL_FAST_S)


def _restart_gateway(forced: bool) -> str | None:
    """`hermes gateway restart` (platforms.restart_gateway), with this
    module's CLI and fail-fast wait."""
    return platforms_service.restart_gateway(forced, start=start_hermes, wait_s=GATEWAY_RESTART_FAIL_FAST_S)
