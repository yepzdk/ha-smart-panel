"""Start the agent with its settings from the environment (see the service)."""

import asyncio
from contextlib import suppress
import logging
import os
from pathlib import Path
import platform
import signal
import socket
import sys

import aiohttp

from .agent import Agent, AgentError, Config, StateFile
from .browser import Browser, BrowserError
from .display import Display
from .screen import Method, Screen

_MODEL_FILE = Path("/sys/firmware/devicetree/base/model")


def _config() -> Config:
    """Read the settings; the token comes from systemd as a credential."""
    token = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "token").read_text().strip()
    model = platform.machine()
    if _MODEL_FILE.exists():
        model = _MODEL_FILE.read_text().rstrip("\0\n")
    manufacturer, _, rest = model.partition(" Pi ")
    if rest:
        manufacturer, model = f"{manufacturer} Pi", rest
    else:
        manufacturer = "Linux"
    return Config(
        ha_url=os.environ["HA_URL"].rstrip("/"),
        token=token,
        name=os.environ.get("PANEL_NAME") or socket.gethostname(),
        start_path=os.environ.get("START_PATH") or "/",
        manufacturer=manufacturer,
        model=model,
        os_version=platform.freedesktop_os_release()["PRETTY_NAME"],
    )


async def _reboot() -> None:
    """Restart the machine; a polkit rule lets the agent's user do this."""
    process = await asyncio.create_subprocess_exec("systemctl", "reboot")
    if await process.wait() != 0:
        raise OSError("systemctl reboot was refused")


async def _main() -> None:
    task = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    store = StateFile(Path(os.environ["STATE_DIRECTORY"]) / "state.json")
    async with aiohttp.ClientSession() as session:
        browser = Browser(session, int(os.environ.get("DEBUG_PORT") or 9222))
        screen = Screen(
            Display(),
            browser,
            power=Method(os.environ.get("SCREEN_POWER") or Method.MONITOR),
            dimming=Method(os.environ.get("SCREEN_DIMMING") or Method.MONITOR),
        )
        # An agent that was killed can have left the page covered.
        with suppress(BrowserError):
            await browser.uncover()
        try:
            await Agent(_config(), store, session, screen, browser, _reboot).run()
        finally:
            await screen.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        asyncio.run(_main())
    except asyncio.CancelledError:
        pass
    except ExceptionGroup as group:
        if (known := group.subgroup(AgentError)) is None:
            raise
        sys.exit(str(known.exceptions[0]))
