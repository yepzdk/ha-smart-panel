"""The agent: takes Smart Panel's commands and reports the panel's state.

It registers with Home Assistant's mobile_app integration as the Companion app
does, and receives commands over the same websocket push channel.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
import json
import logging
import os
from pathlib import Path
from typing import Any, Protocol
import uuid

import aiohttp

from . import VERSION
from .browser import BrowserError
from .display import DisplayError, DisplayState
from .protocol import Command, parse_command

_LOGGER = logging.getLogger(__name__)

# Smart Panel recognizes a Linux panel by this app id.
APP_ID = "dk.yepzdk.smart_panel_agent"

# Smart Panel counts a panel as offline after 35 minutes without a report.
REPORT_INTERVAL = 15 * 60
RETRY_DELAYS = (5, 10, 30, 60)
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)


class AgentError(Exception):
    """The agent cannot work with this Home Assistant or token."""


class DisplayControl(Protocol):
    """The screen."""

    async def read(self) -> DisplayState: ...
    async def set_power(self, on: bool) -> None: ...
    async def set_brightness(self, value: int) -> None: ...
    async def touched(self) -> None: ...


class BrowserControl(Protocol):
    """The kiosk browser."""

    async def open(self, url: str) -> None: ...


@dataclass(frozen=True, slots=True)
class Config:
    """Settings of the agent; they do not change while it runs."""

    ha_url: str
    token: str
    name: str
    # Opened by Reload, and by Navigate without a path.
    start_path: str
    manufacturer: str
    model: str
    os_version: str


@dataclass(slots=True)
class State:
    """What the agent remembers across restarts."""

    device_id: str
    webhook_id: str | None = None
    ref: str | None = None
    status_url: str | None = None


class StateFile:
    """The state, in a file that only the agent can read."""

    def __init__(self, path: Path) -> None:
        """Load the state, or start with a new device id."""
        self._path = path
        try:
            self.state = State(**json.loads(path.read_text()))
        except FileNotFoundError:
            self.state = State(device_id=uuid.uuid4().hex)
            self.save()

    def save(self) -> None:
        """Replace the file in one step, so a power cut cannot leave half of it."""
        temporary = self._path.with_suffix(".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as file:
            json.dump(asdict(self.state), file)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(self._path)


class Agent:
    """One panel's connection to Home Assistant."""

    def __init__(
        self,
        config: Config,
        store: StateFile,
        session: aiohttp.ClientSession,
        display: DisplayControl,
        browser: BrowserControl,
        reboot: Callable[[], Awaitable[None]],
    ) -> None:
        """Initialize the agent."""
        self._config = config
        self._store = store
        self._session = session
        self._display = display
        self._browser = browser
        self._reboot = reboot
        self._commands: asyncio.Queue[Command] = asyncio.Queue()
        self._message_id = 0
        self._failures = 0

    async def run(self) -> None:
        """Work until cancelled; connect again whenever the connection is lost."""
        async with asyncio.TaskGroup() as group:
            group.create_task(self._work())
            group.create_task(self._report_regularly())
            group.create_task(self._report_touches())
            group.create_task(self._stay_connected())

    async def _stay_connected(self) -> None:
        while True:
            try:
                await self._connect()
            except (aiohttp.ClientError, TimeoutError, TypeError, ValueError) as err:
                _LOGGER.warning("Home Assistant connection failed: %r", err)
            delay = RETRY_DELAYS[min(self._failures, len(RETRY_DELAYS) - 1)]
            self._failures += 1
            await asyncio.sleep(delay)

    async def _connect(self) -> None:
        """Listen on the push channel until the connection closes."""
        url = f"{self._config.ha_url}/api/websocket"
        async with self._session.ws_connect(url, heartbeat=30) as socket:
            await socket.receive_json(timeout=15)
            await socket.send_json({"type": "auth", "access_token": self._config.token})
            if (await socket.receive_json(timeout=15))["type"] != "auth_ok":
                raise AgentError("Home Assistant does not accept the token")

            channel = await self._open_channel(socket)
            if channel is None:
                return
            self._failures = 0
            _LOGGER.info("Connected to Home Assistant")
            async for message in socket:
                if message.type is not aiohttp.WSMsgType.TEXT:
                    break
                body = message.json()
                if body.get("type") == "event" and body.get("id") == channel:
                    await self._receive(socket, body["event"])
        _LOGGER.info("Home Assistant closed the connection")

    async def _call(
        self, socket: aiohttp.ClientWebSocketResponse, **message: Any
    ) -> dict[str, Any]:
        """Send a message before the push channel is open; return its result."""
        self._message_id += 1
        await socket.send_json({"id": self._message_id, **message})
        while True:
            body = await socket.receive_json(timeout=15)
            if body.get("id") == self._message_id and body["type"] == "result":
                return body

    async def _open_channel(
        self, socket: aiohttp.ClientWebSocketResponse
    ) -> int | None:
        """Open the push channel and return its id; None to try again later."""
        state = self._store.state
        if state.webhook_id is not None:
            result = await self._subscribe(socket)
            if result["success"]:
                return result["id"]
            # While Home Assistant starts, mobile_app does not know its
            # registrations yet; a new one would then be a duplicate.
            config = await self._call(socket, type="get_config")
            if (
                result["error"]["code"] != "not_found"
                or config["result"]["state"] != "RUNNING"
            ):
                _LOGGER.warning("No push channel yet: %s", result["error"]["message"])
                return None
            _LOGGER.warning("Home Assistant lost the registration; registering again")
        await self._register()
        result = await self._subscribe(socket)
        if not result["success"]:
            _LOGGER.warning("No push channel yet: %s", result["error"]["message"])
            return None
        return result["id"]

    async def _subscribe(
        self, socket: aiohttp.ClientWebSocketResponse
    ) -> dict[str, Any]:
        return await self._call(
            socket,
            type="mobile_app/push_notification_channel",
            webhook_id=self._store.state.webhook_id,
            support_confirm=True,
        )

    async def _register(self) -> None:
        """Register as a mobile_app device that gets pushes over the websocket."""
        config = self._config
        async with self._session.post(
            f"{config.ha_url}/api/mobile_app/registrations",
            headers={"Authorization": f"Bearer {config.token}"},
            json={
                "app_id": APP_ID,
                "app_name": "Smart Panel agent",
                "app_version": VERSION,
                "device_id": self._store.state.device_id,
                "device_name": config.name,
                "manufacturer": config.manufacturer,
                "model": config.model,
                "os_name": "Linux",
                "os_version": config.os_version,
                "supports_encryption": False,
                "app_data": {"push_websocket_channel": True},
            },
            timeout=_HTTP_TIMEOUT,
        ) as reply:
            reply.raise_for_status()
            self._store.state.webhook_id = (await reply.json())["webhook_id"]
        self._store.save()
        _LOGGER.info("Registered with Home Assistant as %s", config.name)

    async def _receive(
        self, socket: aiohttp.ClientWebSocketResponse, notification: dict[str, Any]
    ) -> None:
        """Confirm a notification and queue its command.

        Confirmed before the command runs: Home Assistant closes the channel
        when it waits more than 10 seconds, and a monitor can be slow.
        """
        if confirm_id := notification.get("hass_confirm_id"):
            self._message_id += 1
            await socket.send_json(
                {
                    "id": self._message_id,
                    "type": "mobile_app/push_notification_confirm",
                    "webhook_id": self._store.state.webhook_id,
                    "confirm_id": confirm_id,
                }
            )
        if (command := parse_command(notification)) is not None:
            self._commands.put_nowait(command)

    async def _work(self) -> None:
        """Run the commands one at a time, and report after each."""
        while True:
            command = await self._commands.get()
            _LOGGER.info("Command %s", command.action)
            try:
                await self._execute(command)
            except (BrowserError, DisplayError, OSError, ValueError) as err:
                _LOGGER.error("Command %s failed: %s", command.action, err)
            await self.report(command.action.lower())

    async def _execute(self, command: Command) -> None:
        extras = command.extras
        state = self._store.state
        match command.action:
            case "SCREEN_ON" | "SCREEN_OFF":
                await self._display.set_power(command.action == "SCREEN_ON")
            case "SET_BRIGHTNESS":
                brightness = int(extras["brightness"]) if "brightness" in extras else -1
                if not 0 <= brightness <= 255:
                    raise ValueError("brightness must be 0-255")
                await self._display.set_brightness(brightness)
            case "NAVIGATE":
                path = extras.get("path") or self._config.start_path
                # Without the slash, the path would change the host name.
                if not path.startswith("/"):
                    raise ValueError(f"not a path: {path}")
                await self._browser.open(self._config.ha_url + path)
            case "REBOOT":
                await self._reboot()
            case "LINK":
                state.ref, state.status_url = extras.get("ref"), extras.get("url")
                self._store.save()
            case "UNLINK":
                state.ref = state.status_url = None
                self._store.save()
            case _:
                raise ValueError("not supported on Linux")

    async def _report_regularly(self) -> None:
        while True:
            await self.report("periodic")
            await asyncio.sleep(REPORT_INTERVAL)

    async def _report_touches(self) -> None:
        """Tell Home Assistant when a touch turned the screen on."""
        while True:
            await self._display.touched()
            await self.report("touch")

    async def report(self, event: str) -> None:
        """Send the panel's state to Smart Panel, once it is linked."""
        state = self._store.state
        if state.ref is None or state.status_url is None:
            return
        display = await self._display.read()
        report = {
            "ref": state.ref,
            "event": event,
            "app_version": VERSION,
            "screen_off": display.screen_off,
            "brightness": display.brightness,
            "manufacturer": self._config.manufacturer,
            "model": self._config.model,
            "os_version": self._config.os_version,
        }
        try:
            async with self._session.post(
                state.status_url, json=report, timeout=_HTTP_TIMEOUT
            ) as reply:
                reply.raise_for_status()
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning("Could not send the report: %r", err)
