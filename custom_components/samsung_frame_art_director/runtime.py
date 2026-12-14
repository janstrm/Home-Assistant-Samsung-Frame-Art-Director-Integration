"""Per-config-entry runtime state for Samsung Frame Art Director."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry

if TYPE_CHECKING:
    from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

    from .api import SamsungFrameClient


@dataclass(slots=True)
class SamsungFrameRuntimeData:
    """Resources owned by one loaded Samsung Frame config entry."""

    client: SamsungFrameClient
    coordinator: DataUpdateCoordinator[dict[str, Any]] | None = None
    timer_unsub: Callable[[], None] | None = None
    slideshow_running: bool = False
    # The entry's data, without the token, that the running client was set up with;
    # the update listener reloads the entry when it changes.
    setup_data: dict[str, Any] = field(default_factory=dict)


type SamsungFrameConfigEntry = ConfigEntry[SamsungFrameRuntimeData]
