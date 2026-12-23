"""Per-config-entry runtime state for Samsung Frame Art Director."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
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
    # The TV was asleep or off at setup; the entry reloads once it is awake.
    waiting_for_tv: bool = False
    timer_unsub: Callable[[], None] | None = None
    slideshow_running: bool = False


type SamsungFrameConfigEntry = ConfigEntry[SamsungFrameRuntimeData]
