"""The kiosk browser, controlled over Chromium's local debugging port."""

import json
from typing import Any

import aiohttp

_TIMEOUT = aiohttp.ClientTimeout(total=10)

# A popover, so that it also lies over the dialogs that are open on the page.
_LAYER = """
(() => {
  document.getElementById(ID)?.remove();
  if (!(OPACITY > 0)) return;
  const layer = document.createElement("div");
  layer.id = ID;
  layer.popover = "manual";
  layer.style.cssText = "position:fixed;inset:0;width:100vw;height:100vh;max-width:none;" +
    "max-height:none;margin:0;padding:0;border:0;background:#000;touch-action:none;" +
    `opacity:${OPACITY};` + (TOUCH ? "cursor:none" : "pointer-events:none");
  document.documentElement.append(layer);
  layer.showPopover();
  if (TOUCH) return new Promise((touched) => layer.addEventListener("pointerup", () => touched(), { once: true }));
})()
"""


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
        result = await self._call("Page.navigate", {"url": url})
        if error := result.get("errorText"):
            raise BrowserError(error)

    async def cover(self) -> None:
        """Make the page black, and return when it is touched."""
        await self._layer("smart-panel-cover", 1, touch=True)

    async def uncover(self) -> None:
        """Show the page again."""
        await self._layer("smart-panel-cover", 0)

    async def shade(self, darkness: float) -> None:
        """Make the page darker: 0 is as it is, 1 is black."""
        await self._layer("smart-panel-shade", darkness)

    async def _layer(
        self, element_id: str, opacity: float, *, touch: bool = False
    ) -> None:
        script = (
            _LAYER.replace("ID", json.dumps(element_id))
            .replace("OPACITY", f"{opacity:.3f}")
            .replace("TOUCH", json.dumps(touch))
        )
        result = await self._call(
            "Runtime.evaluate",
            {"expression": script, "awaitPromise": True},
            timeout=None if touch else 10,
        )
        if details := result.get("exceptionDetails"):
            raise BrowserError(details.get("text", "the page refused the script"))

    async def _call(
        self, method: str, params: dict[str, Any], timeout: float | None = 10
    ) -> dict[str, Any]:
        """Call a method of the debugging protocol on the page; None waits forever."""
        try:
            async with self._session.get(self._targets_url, timeout=_TIMEOUT) as reply:
                reply.raise_for_status()
                targets = await reply.json(content_type=None)
            page = next((t for t in targets if t.get("type") == "page"), None)
            if page is None:
                raise BrowserError("the browser shows no page")
            async with self._session.ws_connect(
                page["webSocketDebuggerUrl"],
                timeout=aiohttp.ClientWSTimeout(ws_receive=timeout, ws_close=5),
            ) as socket:
                await socket.send_json({"id": 1, "method": method, "params": params})
                while (reply := await socket.receive_json()).get("id") != 1:
                    pass
        except (aiohttp.ClientError, TimeoutError, TypeError, ValueError) as err:
            raise BrowserError(f"the browser did not answer: {err!r}") from err
        if error := reply.get("error", {}).get("message"):
            raise BrowserError(error)
        return reply["result"]
