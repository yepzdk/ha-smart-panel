"""The Linux agent against a real Home Assistant with mobile_app and Smart Panel."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress
from http import HTTPStatus
from pathlib import Path
from typing import Any

from aiohttp import ClientSession
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import (
    ClientSessionGenerator,
    WebSocketGenerator,
)
from smart_panel_agent.agent import Agent, Config, StateFile
from smart_panel_agent.display import DisplayError, DisplayState, parse_state
from smart_panel_agent.protocol import parse_command

from custom_components.smart_panel.commands import Extra, encode_extras
from custom_components.smart_panel.const import DOMAIN
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er

SCREEN = "switch.smart_panel_genie_screen"
BRIGHTNESS = "number.smart_panel_genie_brightness"


class FakeDisplay:
    """A monitor that remembers what it was told."""

    def __init__(self) -> None:
        self.on = True
        self.brightness: int | None = 100
        self.broken = False
        self.refused = 0
        self.touch = asyncio.Event()

    async def read(self) -> DisplayState:
        return DisplayState(screen_off=not self.on, brightness=self.brightness)

    async def set_power(self, on: bool) -> None:
        if self.broken:
            self.refused += 1
            raise DisplayError("no answer")
        self.on = on

    async def set_brightness(self, value: int) -> None:
        self.brightness = value

    async def touched(self) -> None:
        await self.touch.wait()
        self.touch.clear()
        self.on = True


class FakeBrowser:
    """A browser that remembers what it opened."""

    def __init__(self) -> None:
        self.opened: list[str] = []

    async def open(self, url: str) -> None:
        self.opened.append(url)


class Panel:
    """A running agent with its fake hardware."""

    def __init__(self, url: str, token: str, state_file: Path) -> None:
        self.url = url
        self.token = token
        self.state_file = state_file
        self.display = FakeDisplay()
        self.browser = FakeBrowser()
        self.reboots = 0
        self._task: asyncio.Task[None] | None = None

    async def _reboot(self) -> None:
        self.reboots += 1

    async def start(self, session: ClientSession) -> None:
        config = Config(
            ha_url=self.url,
            token=self.token,
            name="smart-panel-genie",
            start_path="/kitchen/home",
            manufacturer="Raspberry Pi",
            model="4 Model B",
            os_version="Debian 13",
        )
        store = StateFile(self.state_file)
        agent = Agent(config, store, session, self.display, self.browser, self._reboot)
        self._task = asyncio.create_task(agent.run())

    async def stop(self) -> None:
        assert self._task is not None
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task


async def _until(hass: HomeAssistant, condition: Any) -> None:
    """Wait for something the agent does over the network."""
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)
            await hass.async_block_till_done()


@pytest.fixture
async def session(socket_enabled: None) -> AsyncIterator[ClientSession]:
    """Return a client session of the agent's own."""
    async with ClientSession() as client:
        yield client


@pytest.fixture
async def panel(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    hass_client: ClientSessionGenerator,
    hass_access_token: str,
    session: ClientSession,
    tmp_path: Path,
) -> AsyncIterator[Panel]:
    """Start an agent, add it to Smart Panel and wait for its first report."""
    url = str((await hass_client()).make_url("")).rstrip("/")
    hass.config_entries.async_update_entry(
        setup_integration, options={**setup_integration.options, "ha_url": url}
    )
    running = Panel(url, hass_access_token, tmp_path / "state.json")
    await running.start(session)
    await _until(hass, lambda: _registrations(hass))
    yield running
    await running.stop()


def _registrations(hass: HomeAssistant) -> list[Any]:
    return [
        entry
        for entry in hass.config_entries.async_entries("mobile_app")
        if entry.data["app_id"] == "dk.yepzdk.smart_panel_agent"
    ]


async def _add(hass: HomeAssistant, client: Any) -> str:
    """Add the agent's registration as a panel and return the panel id."""
    await client.send_json_auto_id({"type": "smart_panel/candidates"})
    candidates = (await client.receive_json())["result"]["candidates"]
    genie = next(c for c in candidates if c["name"] == "smart-panel-genie")
    assert genie["likely_panel"]
    # The push channel opens right after the registration.
    webhook_id = _registrations(hass)[0].data["webhook_id"]
    await _until(hass, lambda: webhook_id in hass.data["mobile_app"]["push_channel"])
    await client.send_json_auto_id(
        {
            "type": "smart_panel/panels/add",
            "mobile_app_entry_id": genie["mobile_app_entry_id"],
        }
    )
    panel_id = (await client.receive_json())["result"]["panel_id"]
    await _until(hass, lambda: (s := hass.states.get(SCREEN)) and s.state == STATE_ON)
    return panel_id


async def test_only_entities_of_a_linux_panel(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, panel: Panel
) -> None:
    """The panel gets the entities it supports and its details from the report."""
    client = await hass_ws_client(hass)
    panel_id = await _add(hass, client)

    device = next(
        d
        for d in dr.async_get(hass).devices
        if d.name == "smart-panel-genie" and any(i[0] == DOMAIN for i in d.identifiers)
    )
    assert (device.manufacturer, device.model) == ("Raspberry Pi", "4 Model B")
    entities = er.async_entries_for_device(er.async_get(hass), device.id)
    assert {entity.translation_key for entity in entities} == {
        "screen",
        "brightness",
        "reload",
        "restart",
        "connectivity",
        "last_seen",
    }

    await client.send_json_auto_id({"type": "smart_panel/panels/subscribe"})
    await client.receive_json()
    panels = (await client.receive_json())["event"]["panels"]
    listed = next(p for p in panels if p["panel_id"] == panel_id)
    assert listed["platform"] == "linux"
    assert listed["latest_app_version"] is None
    assert next(p for p in panels if p is not listed)["platform"] == "android"


async def test_commands_reach_the_hardware(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, panel: Panel
) -> None:
    """Screen, brightness, navigation and restart work, and are reported back."""
    client = await hass_ws_client(hass)
    panel_id = await _add(hass, client)

    # Screen off is muted for Android panels only.
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": SCREEN}, blocking=True
    )
    await _until(hass, lambda: hass.states.get(SCREEN).state == STATE_OFF)
    assert not panel.display.on

    await hass.services.async_call(
        "number", "set_value", {"entity_id": BRIGHTNESS, "value": 40}, blocking=True
    )
    await _until(hass, lambda: hass.states.get(BRIGHTNESS).state == "40")

    for message in (
        {"command": "navigate", "path": "/kitchen/spa"},
        {"command": "reload"},
        {"command": "restart"},
    ):
        await client.send_json_auto_id(
            {"type": "smart_panel/command", "panel_id": panel_id, **message}
        )
        assert (await client.receive_json())["success"]
    await _until(hass, lambda: panel.reboots == 1)
    assert panel.browser.opened == [
        f"{panel.url}/kitchen/spa",
        f"{panel.url}/kitchen/home",
    ]


async def test_a_touch_that_wakes_the_screen_is_reported(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, panel: Panel
) -> None:
    """Home Assistant knows at once that the screen is on."""
    await _add(hass, await hass_ws_client(hass))
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": SCREEN}, blocking=True
    )
    await _until(hass, lambda: hass.states.get(SCREEN).state == STATE_OFF)
    panel.display.touch.set()
    await _until(hass, lambda: hass.states.get(SCREEN).state == STATE_ON)


async def test_android_commands_are_refused(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, panel: Panel
) -> None:
    """A command the agent cannot run gives an error, not silence."""
    client = await hass_ws_client(hass)
    panel_id = await _add(hass, client)
    for command in ("maintenance_on", "auto_brightness", "update_ha_app"):
        await client.send_json_auto_id(
            {"type": "smart_panel/command", "panel_id": panel_id, "command": command}
        )
        response = await client.receive_json()
        assert response["error"]["code"] == "invalid_input", command

    device = dr.async_get(hass).async_get(
        er.async_get(hass).async_get(SCREEN).device_id
    )
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "factory_reset",
            {"device_id": device.id, "confirm": True},
            blocking=True,
        )
    assert err.value.translation_key == "not_supported"


async def test_a_failed_command_does_not_stop_the_agent(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, panel: Panel
) -> None:
    """After a monitor error the switch shows the real state and commands work."""
    await _add(hass, await hass_ws_client(hass))
    panel.display.broken = True
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": SCREEN}, blocking=True
    )
    await _until(hass, lambda: panel.display.refused == 1)
    panel.display.broken = False
    await hass.services.async_call(
        "number", "set_value", {"entity_id": BRIGHTNESS, "value": 7}, blocking=True
    )
    await _until(hass, lambda: hass.states.get(BRIGHTNESS).state == "7")
    assert hass.states.get(SCREEN).state == STATE_ON


async def test_restart_keeps_the_registration(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    panel: Panel,
    session: ClientSession,
) -> None:
    """A restarted agent uses its old registration and still knows its link."""
    await _add(hass, await hass_ws_client(hass))
    webhook_id = _registrations(hass)[0].data["webhook_id"]
    assert panel.state_file.stat().st_mode & 0o777 == 0o600

    await panel.stop()
    channels = hass.data["mobile_app"]["push_channel"]
    await _until(hass, lambda: webhook_id not in channels)
    panel.display.on = False
    await panel.start(session)
    await _until(hass, lambda: webhook_id in channels)
    await _until(hass, lambda: hass.states.get(SCREEN).state == STATE_OFF)
    assert len(_registrations(hass)) == 1


async def test_android_report_does_not_fit_a_linux_panel(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    hass_client_no_auth: ClientSessionGenerator,
    panel: Panel,
) -> None:
    """Each platform's report is checked against its own fields."""
    await _add(hass, await hass_ws_client(hass))
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    linux = next(p for p in entry.runtime_data.panels.values() if p.platform == "linux")
    before = linux.status
    client = await hass_client_no_auth()
    response = await client.post(
        f"/api/webhook/{entry.data['webhook_id']}",
        json={"ref": linux.ref, "event": "x", "screen_off": True},
    )
    assert response.status == HTTPStatus.OK
    assert linux.status == before


def test_parse_command_reads_what_smart_panel_encodes() -> None:
    """Extras survive the encoding, with the colons of a URL."""
    extras = [
        Extra("ref", "000123"),
        Extra("url", "http://192.168.1.10:8123/api/webhook/abc"),
        Extra("brightness", "128", typed=False),
    ]
    command = parse_command(
        {
            "message": "command_broadcast_intent",
            "data": {
                "intent_action": "dk.yepzdk.hapanel.LINK",
                "intent_extras": encode_extras(extras),
            },
        }
    )
    assert command is not None
    assert command.action == "LINK"
    assert command.extras == {extra.name: extra.value for extra in extras}


@pytest.mark.parametrize(
    "notification",
    [
        {"message": "Dinner is ready"},
        {"message": "command_broadcast_intent"},
        {"message": "command_broadcast_intent", "data": {"intent_action": "other.X"}},
    ],
)
def test_other_notifications_are_not_commands(notification: dict[str, Any]) -> None:
    """A normal message to the device does nothing."""
    assert parse_command(notification) is None


@pytest.mark.parametrize(
    ("output", "state"),
    [
        ("VCP 10 C 21 100\nVCP D6 SNC x01", DisplayState(False, 54)),
        ("VCP 10 C 100 100\nVCP D6 SNC x04", DisplayState(True, 255)),
        ("VCP 10 C 0 100", DisplayState(False, 0)),
        ("VCP 10 ERR\nVCP D6 SNC x01", DisplayState(False, None)),
    ],
)
def test_parse_state_of_the_monitor(output: str, state: DisplayState) -> None:
    """The output of ddcutil --brief, as the Dell P2720D gives it."""
    assert parse_state(output) == state
