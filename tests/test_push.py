"""Tests for the Risco Plus real-time updates from Risco Cloud."""

from datetime import timedelta
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.core import HomeAssistant

from custom_components.risco_plus.const import PUSH_FALLBACK_INTERVAL
from custom_components.risco_plus.push import RiscoCloudPushListener


def _listener() -> RiscoCloudPushListener:
    coordinator = MagicMock(async_request_refresh=AsyncMock())
    events_coordinator = MagicMock(async_request_refresh=AsyncMock())
    return RiscoCloudPushListener(
        MagicMock(), MagicMock(), MagicMock(), coordinator, events_coordinator
    )


def _msg(**data) -> str:
    return json.dumps(data)


async def test_runtime_update_refreshes_only_on_change() -> None:
    """A new status time reads the state again, the same one does not."""
    listener = _listener()
    state = listener._coordinator.async_request_refresh
    events = listener._events_coordinator.async_request_refresh

    await listener._handle(_msg(LastStatusUpdate="2026-12-17T16:00:00Z"))
    assert state.await_count == 1
    await listener._handle(_msg(LastStatusUpdate="2026-12-17T16:00:00Z"))
    assert state.await_count == 1
    await listener._handle(_msg(LastStatusUpdate="2026-12-17T16:00:05Z"))
    assert state.await_count == 2
    events.assert_not_awaited()

    await listener._handle(_msg(LastEventUpdated="2026-12-17T16:00:06Z"))
    assert events.await_count == 1
    assert state.await_count == 2


@pytest.mark.parametrize(
    "data",
    [
        "not json",
        "[1, 2]",
        _msg(IsOffline=True, LastStatusUpdate="2026-12-17T16:00:00Z"),
        _msg(),
    ],
)
async def test_runtime_update_ignored(data: str) -> None:
    """Unreadable, offline or empty messages change nothing."""
    listener = _listener()
    await listener._handle(data)
    listener._coordinator.async_request_refresh.assert_not_awaited()
    listener._events_coordinator.async_request_refresh.assert_not_awaited()


class _Content:
    def __init__(self, lines: list[str]) -> None:
        self._lines = [f"{line}\n".encode() for line in lines]

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for line in self._lines:
            yield line


async def test_listen_reads_the_stream() -> None:
    """The stream is opened with the session and its messages are handled."""
    listener = _listener()
    resp = MagicMock(
        raise_for_status=MagicMock(),
        content=_Content(
            [
                ": keep-alive",
                "",
                "event: runtimeUpdate",
                "data: " + _msg(LastStatusUpdate="2026-12-17T16:00:00Z"),
                "",
                "event: other",
                "data: " + _msg(LastStatusUpdate="2026-12-17T16:10:00Z"),
                "",
                "event: runtimeUpdate",
                "data: " + _msg(LastEventUpdated="2026-12-17T16:00:01Z"),
                "",
            ]
        ),
    )
    context = MagicMock(
        __aenter__=AsyncMock(return_value=resp), __aexit__=AsyncMock(return_value=None)
    )
    risco = listener._risco
    risco._session = MagicMock(get=MagicMock(return_value=context))
    risco._session_id = "session"
    risco._access_token = "token"
    risco.site_id = 42

    await listener._listen()

    url = risco._session.get.call_args.args[0]
    assert "/site/42/" in url
    assert risco._session.get.call_args.kwargs["params"] == {"sessionToken": "session"}
    # one refresh when the stream opens, one for the runtimeUpdate
    assert listener._coordinator.async_request_refresh.await_count == 2
    assert listener._events_coordinator.async_request_refresh.await_count == 1


@pytest.mark.parametrize("options", [{"cloud_push_updates": True}])
async def test_push_option_starts_listener(
    hass: HomeAssistant, two_zone_cloud, cloud_config_entry, events
) -> None:
    """With the option on, the listener starts and polling becomes a safety net."""
    with (
        patch("custom_components.risco_plus.RiscoCloud.login", return_value=True),
        patch("custom_components.risco_plus.RiscoCloud.close"),
        patch("custom_components.risco_plus.RiscoCloud.get_events", return_value=[]),
        patch(
            "custom_components.risco_plus.push.RiscoCloudPushListener.start"
        ) as start,
    ):
        assert await hass.config_entries.async_setup(cloud_config_entry.entry_id)
        await hass.async_block_till_done()
    start.assert_called_once()
    coordinator = cloud_config_entry.runtime_data.cloud_data.coordinator
    assert coordinator.update_interval == timedelta(seconds=PUSH_FALLBACK_INTERVAL)


async def test_push_option_off_by_default(
    hass: HomeAssistant, two_zone_cloud, setup_risco_cloud
) -> None:
    """Without the option nothing changes: normal polling, no listener."""
    coordinator = setup_risco_cloud.runtime_data.cloud_data.coordinator
    assert coordinator.update_interval == timedelta(seconds=30)
