"""The kiosk browser, controlled over Chromium's local debugging port."""

import aiohttp

_TIMEOUT = aiohttp.ClientTimeout(total=10)


class BrowserError(Exception):
    """The browser did not answer or could not open the page."""


class Browser:
    """The page the kiosk shows."""

    def __init__(self, session: aiohttp.ClientSession, port: int) -> None:
        """Initialize the browser."""
        self._session = session
        self._targets_url = f"http://127.0.0.1:{port}/json/list"

    async def open(self, url: str) -> None:
        """Open a URL; the URL already shown is loaded again."""
        try:
            async with self._session.get(self._targets_url, timeout=_TIMEOUT) as reply:
                reply.raise_for_status()
                targets = await reply.json(content_type=None)
            page = next((t for t in targets if t.get("type") == "page"), None)
            if page is None:
                raise BrowserError("the browser shows no page")
            async with self._session.ws_connect(
                page["webSocketDebuggerUrl"],
                timeout=aiohttp.ClientWSTimeout(ws_receive=10, ws_close=5),
            ) as socket:
                await socket.send_json(
                    {"id": 1, "method": "Page.navigate", "params": {"url": url}}
                )
                while (reply := await socket.receive_json()).get("id") != 1:
                    pass
        except (aiohttp.ClientError, TimeoutError, TypeError, ValueError) as err:
            raise BrowserError(f"the browser did not answer: {err!r}") from err
        error = reply.get("error", {}).get("message") or reply.get("result", {}).get(
            "errorText"
        )
        if error:
            raise BrowserError(error)
