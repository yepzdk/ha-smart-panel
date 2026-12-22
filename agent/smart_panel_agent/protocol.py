"""The commands Smart Panel sends, as the Companion app would receive them."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# Smart Panel addresses its commands to the Android panel app.
_ACTION_PREFIX = "dk.yepzdk.hapanel."
_BROADCAST = "command_broadcast_intent"
_STRING_SUFFIX = ":String"


@dataclass(frozen=True, slots=True)
class Command:
    """One command with its extras."""

    action: str
    extras: Mapping[str, str]


def parse_command(notification: Mapping[str, Any]) -> Command | None:
    """Return the command in a notification, or None when it holds none."""
    data = notification.get("data")
    if notification.get("message") != _BROADCAST or not isinstance(data, Mapping):
        return None
    action = data.get("intent_action")
    if not isinstance(action, str) or not action.startswith(_ACTION_PREFIX):
        return None
    extras: dict[str, str] = {}
    # "name:value" or "name:value:String", separated by commas. Smart Panel
    # refuses values with a comma, and only the first colon ends the name.
    for item in str(data.get("intent_extras") or "").split(","):
        name, separator, value = item.partition(":")
        if separator:
            extras[name] = value.removesuffix(_STRING_SUFFIX)
    return Command(action.removeprefix(_ACTION_PREFIX), extras)
