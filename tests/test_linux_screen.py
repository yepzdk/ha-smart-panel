"""The Linux agent's screen: the monitor and the page together."""

import asyncio

import pytest
from smart_panel_agent.browser import BrowserError
from smart_panel_agent.display import DisplayError, DisplayState
from smart_panel_agent.screen import Method, Screen


class FakeMonitor:
    """A monitor that remembers what it was told."""

    def __init__(self) -> None:
        self.on = True
        self.brightness: int | None = 100
        self.broken = False

    async def read(self) -> DisplayState:
        return DisplayState(screen_off=not self.on, brightness=self.brightness)

    async def set_power(self, on: bool) -> None:
        if self.broken:
            raise DisplayError("not supported")
        self.on = on

    async def set_brightness(self, value: int) -> None:
        self.brightness = value


class FakePage:
    """A page that a test can touch and reload."""

    def __init__(self) -> None:
        self.darkness = 0.0
        self.touch: asyncio.Future[None] | None = None

    @property
    def covered(self) -> bool:
        return self.touch is not None

    async def cover(self) -> None:
        self.touch = asyncio.get_running_loop().create_future()
        await self.touch

    async def uncover(self) -> None:
        self.touch = None

    async def shade(self, darkness: float) -> None:
        self.darkness = darkness

    def reload(self) -> None:
        assert self.touch is not None
        touch, self.touch = self.touch, None
        self.darkness = 0.0
        touch.set_exception(BrowserError("the page is gone"))


async def test_the_first_touch_only_wakes_the_screen() -> None:
    """The page stays covered until the monitor is on again."""
    monitor, page = FakeMonitor(), FakePage()
    screen = Screen(monitor, page)
    await screen.set_power(False)
    await asyncio.sleep(0)
    assert (monitor.on, page.covered) == (False, True)

    page.touch.set_result(None)
    async with asyncio.timeout(1):
        await screen.touched()
    assert (monitor.on, page.covered) == (True, False)
    assert not (await screen.read()).screen_off


async def test_turning_on_from_home_assistant_uncovers_the_page() -> None:
    """No touch is waited for afterwards."""
    monitor, page = FakeMonitor(), FakePage()
    screen = Screen(monitor, page)
    await screen.set_power(False)
    await asyncio.sleep(0)
    await screen.set_power(True)
    assert (monitor.on, page.covered) == (True, False)


async def test_a_second_off_keeps_the_one_cover() -> None:
    """The automation can send the command again."""
    page = FakePage()
    screen = Screen(FakeMonitor(), page)
    await screen.set_power(False)
    await asyncio.sleep(0)
    touch = page.touch
    await screen.set_power(False)
    await asyncio.sleep(0)
    assert page.touch is touch
    await screen.close()


async def test_a_reloaded_page_is_covered_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new page has no cover of its own."""
    monkeypatch.setattr("smart_panel_agent.screen._RETRY_DELAY", 0)
    page = FakePage()
    screen = Screen(FakeMonitor(), page)
    await screen.set_power(False)
    await asyncio.sleep(0)
    page.reload()
    async with asyncio.timeout(1):
        while not page.covered:
            await asyncio.sleep(0)
    await screen.close()


async def test_the_cover_follows_the_monitor() -> None:
    """The agent restarted while it was off, then someone pressed its button."""
    monitor, page = FakeMonitor(), FakePage()
    monitor.on = False
    screen = Screen(monitor, page)
    await screen.read()
    await asyncio.sleep(0)
    assert page.covered
    monitor.on = True
    await screen.read()
    assert not page.covered


async def test_a_monitor_that_does_not_answer_leaves_the_page_alone() -> None:
    """It counts as off, but the page can be in use."""
    monitor, page = FakeMonitor(), FakePage()
    monitor.on, monitor.brightness = False, None
    await Screen(monitor, page).read()
    await asyncio.sleep(0)
    assert not page.covered


async def test_a_monitor_that_cannot_turn_off_or_dim() -> None:
    """The page does both, and the monitor is left alone."""
    monitor, page = FakeMonitor(), FakePage()
    monitor.broken = True
    screen = Screen(monitor, page, Method.PAGE, Method.PAGE)
    await screen.set_brightness(51)
    await screen.set_power(False)
    await asyncio.sleep(0)
    assert page.covered
    assert page.darkness == pytest.approx(0.8)
    assert monitor.brightness == 100
    assert await screen.read() == DisplayState(screen_off=True, brightness=51)
    await screen.close()


async def test_a_reloaded_page_is_dimmed_again_with_the_next_report() -> None:
    """A new page is bright."""
    page = FakePage()
    screen = Screen(FakeMonitor(), page, dimming=Method.PAGE)
    await screen.set_brightness(51)
    page.darkness = 0.0
    assert (await screen.read()).brightness == 51
    assert page.darkness == pytest.approx(0.8)
