"""The update listener decides about reloads; the config flows only update the entry.

Home Assistant 2026.12 rejects an update listener together with the config
flow's reloading helpers (async_update_reload_and_abort, and
_abort_if_unique_id_configured reloading on update).
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.samsung_frame_art_director import async_update_options
from custom_components.samsung_frame_art_director.api import DeviceUnavailableError
from custom_components.samsung_frame_art_director.const import DOMAIN
from custom_components.samsung_frame_art_director.media_player import (
    async_setup_entry as async_setup_media_player,
)
from custom_components.samsung_frame_art_director.runtime import (
    SamsungFrameRuntimeData,
)

_PKG = "custom_components.samsung_frame_art_director"
_CF = f"{_PKG}.config_flow"
_DATA = {"host": "1.2.3.4", "port": 8002, "name": "Frame", "token": "SAVED"}


def _loaded_entry(hass, data=_DATA):
    """An entry as async_setup_entry leaves it: a client and the data it was set up with."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id="DUID1", data=dict(data))
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    client = MagicMock()
    client.token = data.get("token")
    entry.runtime_data = SamsungFrameRuntimeData(
        client=client,
        setup_data={key: value for key, value in data.items() if key != "token"},
    )
    return entry, client


@pytest.fixture
def no_reload(hass):
    with (
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
        patch(f"{_PKG}._reload_slideshow_timer", AsyncMock()) as timer,
    ):
        yield reload, timer


async def test_changed_options_apply_in_place_without_reload(hass, no_reload):
    reload, timer = no_reload
    entry, client = _loaded_entry(hass)
    hass.config_entries.async_update_entry(entry, options={"slideshow_enabled": True})

    await async_update_options(hass, entry)

    reload.assert_not_called()
    timer.assert_awaited_once_with(hass, entry)
    client.set_resize_mode.assert_called_once()


async def test_new_address_reloads_the_entry(hass, no_reload):
    reload, timer = no_reload
    entry, _ = _loaded_entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "host": "1.2.3.5"})

    await async_update_options(hass, entry)

    reload.assert_called_once_with(entry.entry_id)
    timer.assert_not_awaited()


async def test_token_the_client_refreshed_itself_does_not_reload(hass, no_reload):
    reload, timer = no_reload
    entry, client = _loaded_entry(hass)
    client.token = "REFRESHED"   # the client holds it before it persists it
    hass.config_entries.async_update_entry(entry, data={**entry.data, "token": "REFRESHED"})

    await async_update_options(hass, entry)

    reload.assert_not_called()
    timer.assert_awaited_once_with(hass, entry)


async def test_token_from_a_fresh_pairing_reloads(hass, no_reload):
    reload, _ = no_reload
    entry, _ = _loaded_entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "token": "FRESH"})

    await async_update_options(hass, entry)

    reload.assert_called_once_with(entry.entry_id)


async def _reconfigure(hass, entry, host):
    with patch(
        f"{_CF}.async_probe_device_info",
        AsyncMock(return_value=(8002, {"device": {"duid": "DUID1"}})),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "reconfigure_connection"}
        )
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": host, "name": "Frame"}
        )


async def test_reconfigure_updates_the_entry_and_leaves_the_reload_to_the_listener(hass):
    entry, _ = _loaded_entry(hass)
    with (
        patch.object(
            config_entries.ConfigFlow,
            "async_update_reload_and_abort",
            side_effect=AssertionError("reloading helper used"),
        ),
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        result = await _reconfigure(hass, entry, "1.2.3.5")

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["host"] == "1.2.3.5"
    reload.assert_not_called()   # the entry changed: its update listener reloads it


async def test_reconfigure_without_changes_still_reloads_once(hass):
    entry, _ = _loaded_entry(hass)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        result = await _reconfigure(hass, entry, "1.2.3.4")

    assert result["reason"] == "reconfigure_successful"
    reload.assert_called_once_with(entry.entry_id)


async def test_unreachable_frame_is_a_failed_update_not_an_unexpected_error(hass, caplog):
    entry = MockConfigEntry(domain=DOMAIN, unique_id="DUID1", data=dict(_DATA))
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    client = MagicMock()
    client.async_get_state = AsyncMock(
        side_effect=[
            {"status": "on", "content_id": "MY-ART"},
            DeviceUnavailableError("State refresh failed for 1.2.3.4: timed out"),
        ]
    )
    entry.runtime_data = SamsungFrameRuntimeData(client=client)
    add_entities = MagicMock()
    await async_setup_media_player(hass, entry, add_entities)
    entity = add_entities.call_args.args[0][0]

    with caplog.at_level(logging.DEBUG):
        await entry.runtime_data.coordinator.async_refresh()

    assert entity.available is False
    assert "Unexpected error" not in caplog.text
    assert "State refresh failed for 1.2.3.4" in caplog.text
