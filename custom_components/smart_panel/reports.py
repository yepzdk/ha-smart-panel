"""Status reports posted by the panels."""

from collections.abc import Awaitable, Callable
import logging

from aiohttp.web import Request, Response
import voluptuous as vol

from homeassistant.core import HomeAssistant

from .models import SmartPanelConfigEntry
from .panels import async_handle_report, validate_report

_LOGGER = logging.getLogger(__name__)

type WebhookHandler = Callable[
    [HomeAssistant, str, Request], Awaitable[Response | None]
]


def make_webhook_handler(entry: SmartPanelConfigEntry) -> WebhookHandler:
    """Return the webhook handler for a config entry.

    Every request is answered with HTTP 200 and an empty body; reports that
    are not valid JSON or carry an unknown ref are ignored.
    """

    async def handle_webhook(
        hass: HomeAssistant, webhook_id: str, request: Request
    ) -> Response | None:
        try:
            body = await request.json()
        except ValueError:
            _LOGGER.debug("Ignoring report that is not valid JSON")
            return None

        ref = body.get("ref") if isinstance(body, dict) else None
        panel = entry.runtime_data.panel_by_ref(ref) if isinstance(ref, str) else None
        if panel is None:
            _LOGGER.debug("Ignoring report for unknown ref %s", ref)
            return None

        try:
            report = validate_report(panel.platform, body)
        except vol.Invalid as err:
            _LOGGER.warning("Ignoring invalid report from panel %s: %s", ref, err)
            return None

        async_handle_report(hass, entry, report)
        return None

    return handle_webhook
