"""The screen as Smart Panel sees it: the monitor and the page together.

A touch screen still takes touches while its backlight is off. So a black cover
lies over the page while the screen is off: it takes the first touch, which
wakes the screen and presses nothing under the finger.

Not every monitor can turn off or dim when asked. For those, the cover alone
makes the screen dark, and a shade over the page dims it.
"""

import asyncio
from contextlib import suppress
from enum import StrEnum
import logging
from typing import Protocol

from .browser import BrowserError
from .display import DisplayError, DisplayState

_LOGGER = logging.getLogger(__name__)

_RETRY_DELAY = 5
_FULL = 255


class Method(StrEnum):
    """How to turn the screen off, or dim it."""

    MONITOR = "monitor"
    PAGE = "page"


class MonitorControl(Protocol):
    """The monitor."""

    async def read(self) -> DisplayState: ...
    async def set_power(self, on: bool) -> None: ...
    async def set_brightness(self, value: int) -> None: ...


class PageControl(Protocol):
    """The page in the kiosk browser."""

    async def cover(self) -> None: ...
    async def uncover(self) -> None: ...
    async def shade(self, darkness: float) -> None: ...


class Screen:
    """Turns the screen on and off and dims it, in the ways the monitor allows."""

    def __init__(
        self,
        monitor: MonitorControl,
        page: PageControl,
        power: Method = Method.MONITOR,
        dimming: Method = Method.MONITOR,
    ) -> None:
        """Initialize the screen."""
        self._monitor = monitor
        self._page = page
        self._power = power
        self._dimming = dimming
        self._off = False
        self._brightness = _FULL
        self._touch = asyncio.Event()
        self._guard: asyncio.Task[None] | None = None

    async def read(self) -> DisplayState:
        """Return the state, and dim the page again in case it was reloaded."""
        state = DisplayState(screen_off=self._off, brightness=self._brightness)
        if self._dimming is Method.PAGE:
            with suppress(BrowserError):
                await self._shade()
        if Method.MONITOR in (self._power, self._dimming):
            monitor = await self._monitor.read()
            # Without a brightness the monitor did not answer, and "off" is a guess.
            if self._power is Method.MONITOR and monitor.brightness is not None:
                await self._follow(monitor.screen_off)
            state = DisplayState(
                screen_off=monitor.screen_off
                if self._power is Method.MONITOR
                else self._off,
                brightness=monitor.brightness
                if self._dimming is Method.MONITOR
                else self._brightness,
            )
        return state

    async def set_power(self, on: bool) -> None:
        """Turn the screen on or off."""
        await self._follow(not on)
        self._off = not on
        if self._power is Method.MONITOR:
            await self._monitor.set_power(on)

    async def set_brightness(self, value: int) -> None:
        """Set a brightness of 0-255."""
        if self._dimming is Method.MONITOR:
            await self._monitor.set_brightness(value)
            return
        self._brightness = value
        await self._shade()

    async def touched(self) -> None:
        """Return when a touch has turned the screen on."""
        await self._touch.wait()
        self._touch.clear()

    async def close(self) -> None:
        """Leave the page as it was."""
        await self._stop_guard()

    async def _follow(self, off: bool) -> None:
        """Cover the page while the screen is off, also after a restart."""
        if not off:
            await self._stop_guard()
        elif self._guard is None or self._guard.done():
            self._guard = asyncio.create_task(self._wait_for_touch())

    async def _shade(self) -> None:
        await self._page.shade(1 - self._brightness / _FULL)

    async def _wait_for_touch(self) -> None:
        """Keep the page covered until a touch, also when the page is reloaded."""
        while True:
            try:
                await self._page.cover()
                break
            except BrowserError as err:
                _LOGGER.debug("Could not cover the page: %s", err)
                await asyncio.sleep(_RETRY_DELAY)
        _LOGGER.info("A touch turns the screen on")
        self._off = False
        if self._power is Method.MONITOR:
            try:
                await self._monitor.set_power(True)
            except DisplayError as err:
                _LOGGER.error("Could not turn the screen on: %s", err)
        # Last: the end of the same touch must not reach the page.
        with suppress(BrowserError):
            await self._page.uncover()
        self._touch.set()

    async def _stop_guard(self) -> None:
        if self._guard is None:
            return
        self._guard.cancel()
        with suppress(asyncio.CancelledError):
            await self._guard
        self._guard = None
        with suppress(BrowserError):
            await self._page.uncover()
