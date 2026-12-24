"""A Frame that is asleep when Home Assistant starts must not fail setup."""
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.samsung_frame_art_director import _run_slideshow_job
from custom_components.samsung_frame_art_director.api import (
    AuthenticationRejectedError,
    DeviceUnavailableError,
    PairingTimeoutError,
    SamsungFrameClient,
)
from custom_components.samsung_frame_art_director.const import CONF_ENABLE_ART_SETTINGS, DOMAIN

PLAYER = "media_player.samsung_frame"
BRIGHTNESS = "number.samsung_frame_art_mode_brightness"


@pytest.fixture
def entry(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Samsung Frame",
        unique_id="duid-1",
        data={"host": "192.0.2.1", "port": 8002, "token": "tok", "duid": "duid-1"},
        options={CONF_ENABLE_ART_SETTINGS: True},
    )
    config_entry.add_to_hass(hass)
    return config_entry


class _TV:
    """The calls that would reach the TV; it starts asleep."""

    def __init__(self) -> None:
        self.connect = AsyncMock(side_effect=DeviceUnavailableError("offline"))
        self.awake = AsyncMock(return_value=False)
        self.state = AsyncMock(return_value={"status": "on", "content_id": "x"})
        self.blocking = AsyncMock(return_value=5)

    def wake(self) -> None:
        self.awake.return_value = True
        self.connect.side_effect = None


@pytest.fixture
def tv():
    fake = _TV()
    with (
        patch.object(SamsungFrameClient, "async_connect_and_pair", fake.connect),
        patch.object(SamsungFrameClient, "async_is_awake", fake.awake, create=True),
        patch.object(SamsungFrameClient, "async_get_state", fake.state),
        patch.object(SamsungFrameClient, "_async_run_blocking_contained", fake.blocking),
        patch.object(SamsungFrameClient, "is_connected", True),
    ):
        yield fake


async def _setup(hass, entry) -> None:
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _checks(hass, freezer, count: int) -> None:
    """Let the wake check run a number of times."""
    for _ in range(count):
        freezer.tick(timedelta(seconds=31))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)


def _reauth_flows(hass) -> list[str]:
    return [flow["context"]["source"] for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)]


async def test_asleep_at_start_loads_without_asking_the_tv(hass, entry, tv):
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(PLAYER).state == "unavailable"
    assert hass.states.get(BRIGHTNESS) is None
    assert await hass.data["image"].get_entity("image.samsung_frame_art_preview").async_image() is None
    tv.state.assert_not_awaited()
    tv.blocking.assert_not_awaited()


async def test_an_awake_tv_that_fails_validation_still_fails_setup(hass, entry, tv):
    """A lasting fault stays visible instead of looking like a sleeping TV."""
    tv.awake.return_value = True
    tv.connect.side_effect = DeviceUnavailableError("Art channel failed")
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.parametrize("error", [PairingTimeoutError("no answer"), AuthenticationRejectedError("rejected")])
@pytest.mark.parametrize("awake", [True, False])
async def test_a_missing_approval_still_starts_reauth(hass, entry, tv, error, awake):
    tv.awake.return_value = awake
    tv.connect.side_effect = error
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert _reauth_flows(hass) == ["reauth"]


async def test_waiting_only_uses_the_tokenless_check(hass, entry, tv, freezer):
    await _setup(hass, entry)
    tv.awake.reset_mock()
    await _checks(hass, freezer, 3)
    assert tv.awake.await_count == 3
    assert tv.connect.await_count == 1  # the one at setup
    tv.state.assert_not_awaited()
    assert entry.state is ConfigEntryState.LOADED


async def test_recovers_once_the_tv_is_awake_twice_in_a_row(hass, entry, tv, freezer):
    await _setup(hass, entry)
    tv.wake()
    await _checks(hass, freezer, 1)
    assert tv.connect.await_count == 1
    tv.awake.return_value = False
    await _checks(hass, freezer, 1)
    tv.awake.return_value = True
    await _checks(hass, freezer, 1)
    assert tv.connect.await_count == 1

    await _checks(hass, freezer, 1)
    assert tv.connect.await_count == 2
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(PLAYER).state == "on"
    assert hass.states.get(BRIGHTNESS).state == "5"

    tv.awake.reset_mock()
    await _checks(hass, freezer, 2)
    tv.awake.assert_not_awaited()


async def test_recovers_with_a_disabled_media_player(hass, entry, tv, freezer):
    """The check belongs to the entry, not to an entity a user can disable."""
    er.async_get(hass).async_get_or_create(
        "media_player",
        DOMAIN,
        "duid-1",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    await _setup(hass, entry)
    assert hass.states.get(PLAYER) is None
    tv.wake()
    await _checks(hass, freezer, 2)
    assert tv.connect.await_count == 2


async def test_running_art_operation_delays_the_reload(hass, entry, tv, freezer):
    await _setup(hass, entry)
    tv.wake()
    async with entry.runtime_data.client._art_lock:
        await _checks(hass, freezer, 3)
        assert tv.connect.await_count == 1
    await _checks(hass, freezer, 1)
    assert tv.connect.await_count == 2


async def test_open_repair_flow_delays_the_reload(hass, entry, tv, freezer):
    """A reload aborts the repair the user may be approving on the TV right now."""
    await _setup(hass, entry)
    entry.async_start_reauth(hass)
    await hass.async_block_till_done()
    tv.wake()
    await _checks(hass, freezer, 3)
    assert _reauth_flows(hass) == ["reauth"]
    assert tv.connect.await_count == 1


async def test_token_rejected_after_waking_starts_reauth(hass, entry, tv, freezer):
    await _setup(hass, entry)
    tv.wake()
    tv.connect.side_effect = AuthenticationRejectedError("rejected")
    await _checks(hass, freezer, 2)
    assert _reauth_flows(hass) == ["reauth"]


async def test_power_on_reaches_a_tv_that_was_asleep_at_start(hass, entry, tv):
    """The action that wakes a Frame needs a loaded entry."""
    await _setup(hass, entry)
    with patch(
        "custom_components.samsung_frame_art_director.async_execute_ip_control_action", AsyncMock()
    ) as execute:
        await hass.services.async_call(DOMAIN, "power_on", {"entity_id": PLAYER}, blocking=True)
    (_, target, action), _ = execute.await_args
    assert (target.entry.entry_id, action) == (entry.entry_id, "power_on")


async def test_slideshow_does_not_ask_a_sleeping_tv(hass, entry, tv):
    await _setup(hass, entry)
    with patch.object(SamsungFrameClient, "async_get_artmode_status", AsyncMock(return_value="on")) as status:
        await _run_slideshow_job(hass, entry)
    status.assert_not_awaited()


async def test_check_that_outlives_the_entry_does_not_reload(hass, entry, tv, freezer):
    await _setup(hass, entry)
    tv.wake()
    await _checks(hass, freezer, 1)

    async def _unload_meanwhile():
        await hass.config_entries.async_unload(entry.entry_id)
        return True

    tv.awake.side_effect = _unload_meanwhile
    await _checks(hass, freezer, 1)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert tv.connect.await_count == 1


async def test_unload_stops_the_check(hass, entry, tv, freezer):
    await _setup(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    tv.awake.reset_mock()
    await _checks(hass, freezer, 2)
    tv.awake.assert_not_awaited()


@pytest.mark.parametrize(
    ("port", "answers", "expected"),
    [
        (8002, {8002: {"device": {"PowerState": "on"}}}, True),
        (8002, {8002: {"device": {"PowerState": "standby"}}}, False),
        (8002, {8002: {"device": {"duid": "firmware without a power state"}}}, True),
        (8002, {8002: {"device": {}}}, True),  # answers: setup reports the fault
        (8002, {}, False),
        (None, {8001: {"device": {"PowerState": "on"}}}, True),
        (None, {8002: {"device": {"PowerState": "standby"}}}, False),
    ],
)
async def test_awake_check(hass, port, answers, expected):
    client = SamsungFrameClient(hass, "192.0.2.1", "tok", port=port)

    class _Rest:
        def __init__(self, port):
            self.port = port

        def rest_device_info(self):
            if self.port not in answers:
                raise OSError("no route")
            return answers[self.port]

    with patch.object(client, "_make_tv", side_effect=lambda port=None, timeout=None: _Rest(port)):
        assert await client.async_is_awake() is expected
