"""The monitor, controlled over DDC/CI with ddcutil.

The monitor's own power mode is used, not the video output: when the output
goes off, some monitors drop the HDMI connection as they fall asleep, the
compositor sees a new monitor, and the screen comes on again.
"""

import asyncio
from dataclasses import dataclass
import logging
import re

_LOGGER = logging.getLogger(__name__)

_BRIGHTNESS = "10"
_POWER = "D6"
_POWER_ON = 1
_POWER_OFF = 4
_TIMEOUT = 20

_BRIGHTNESS_LINE = re.compile(r"^VCP 10 C (\d+) (\d+)$", re.MULTILINE)
_POWER_LINE = re.compile(r"^VCP D6 SNC x([0-9a-fA-F]+)$", re.MULTILINE)


class DisplayError(Exception):
    """The monitor did not answer or refused a value."""


@dataclass(frozen=True, slots=True)
class DisplayState:
    """What the monitor reports; brightness is 0-255, None when not known."""

    screen_off: bool
    brightness: int | None


class Display:
    """The first monitor ddcutil finds."""

    def __init__(self) -> None:
        """Initialize the display."""
        # Two ddcutil runs at the same time disturb each other on the bus.
        self._lock = asyncio.Lock()

    async def read(self) -> DisplayState:
        """Return the state; a monitor that does not answer counts as off."""
        try:
            async with self._lock:
                output = await _ddcutil("getvcp", _BRIGHTNESS, _POWER, "--brief")
        except DisplayError as err:
            _LOGGER.warning("Could not read the monitor: %s", err)
            return DisplayState(screen_off=True, brightness=None)
        return parse_state(output)

    async def set_power(self, on: bool) -> None:
        """Turn the monitor on or off."""
        async with self._lock:
            await _ddcutil("setvcp", _POWER, str(_POWER_ON if on else _POWER_OFF))

    async def set_brightness(self, value: int) -> None:
        """Set a brightness of 0-255."""
        async with self._lock:
            output = await _ddcutil("getvcp", _BRIGHTNESS, "--brief")
            match = _BRIGHTNESS_LINE.search(output)
            if match is None:
                raise DisplayError("the monitor reports no brightness")
            level = round(value * int(match[2]) / 255)
            await _ddcutil("setvcp", _BRIGHTNESS, str(level))


def parse_state(output: str) -> DisplayState:
    """Return the state in the brief output of `ddcutil getvcp 10 D6`."""
    brightness = None
    if (match := _BRIGHTNESS_LINE.search(output)) and int(match[2]) > 0:
        brightness = round(int(match[1]) * 255 / int(match[2]))
    power = _POWER_LINE.search(output)
    return DisplayState(
        # A monitor without a power mode is on when it answers.
        screen_off=power is not None and int(power[1], 16) != _POWER_ON,
        brightness=brightness,
    )


async def _ddcutil(*arguments: str) -> str:
    """Run ddcutil and return its output."""
    try:
        process = await asyncio.create_subprocess_exec(
            "ddcutil",
            *arguments,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError as err:
        raise DisplayError(f"cannot run ddcutil: {err}") from err
    try:
        async with asyncio.timeout(_TIMEOUT):
            output, _ = await process.communicate()
    except TimeoutError as err:
        process.kill()
        await process.wait()
        raise DisplayError("ddcutil did not finish in time") from err
    text = output.decode(errors="replace").strip()
    if process.returncode != 0:
        raise DisplayError(text or f"ddcutil exited with {process.returncode}")
    return text
