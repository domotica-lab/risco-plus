"""Risco Plus: real-time updates from Risco Cloud (Server-Sent Events).

Risco Cloud keeps an SSE stream open and sends a "runtimeUpdate" message when
the state of the site (armed, disarmed, alarm) or its event log changes.
Tested in the field (LightSYS 2, RW132IP): door, window and motion changes do
NOT send any message, so this does not make zones faster. We only use it as a
signal: on each change the normal coordinators read the state again, in the way
chosen in the options (from the panel or from the cloud copy). This way the
old single-connection IP modules are queried only when something changed,
not every few seconds.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import aiohttp
from pyrisco import RiscoCloud
from pyrisco.cloud.risco_cloud import SSE_URL

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import PUSH_MAX_RECONNECT_DELAY, PUSH_READ_TIMEOUT
from .coordinator import RiscoDataUpdateCoordinator, RiscoEventsDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

RUNTIME_UPDATE = "runtimeUpdate"
USER_AGENT = "pyrisco/1.0"


class RiscoCloudPushListener:
    """Listen to Risco Cloud and refresh the coordinators when something changes."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        risco: RiscoCloud,
        coordinator: RiscoDataUpdateCoordinator,
        events_coordinator: RiscoEventsDataUpdateCoordinator,
    ) -> None:
        """Init the listener."""
        self._hass = hass
        self._entry = entry
        self._risco = risco
        self._coordinator = coordinator
        self._events_coordinator = events_coordinator
        self._last_status: str | None = None
        self._last_event: str | None = None
        self._warned = False
        self._connected_once = False
        self._opened = False

    def start(self) -> None:
        """Start listening in the background (stopped when the entry unloads)."""
        self._entry.async_create_background_task(
            self._hass, self._run(), f"risco_plus_push_{self._entry.entry_id}"
        )

    async def _run(self) -> None:
        """Keep the stream open, reconnecting with growing pauses."""
        attempt = 0
        while True:
            self._opened = False
            try:
                await self._listen()
                error: Exception | None = None
            except asyncio.CancelledError:
                raise
            except aiohttp.ClientResponseError as err:
                if err.status in (401, 403):
                    await self._login_again()
                error = err
            except Exception as err:  # noqa: BLE001 - never stop listening
                error = err
            if self._opened:
                # Risco Cloud closes working streams from time to time (often
                # with an incomplete-payload error): just open it again
                _LOGGER.debug("Risco Cloud push stream closed: %s", error)
                attempt = 0
                delay: float = 1
            else:
                attempt += 1
                delay = self._log_failure(error, attempt)
            await asyncio.sleep(delay)

    def _log_failure(self, error: Exception | None, attempt: int) -> float:
        """Log a connection problem once, then quietly; return the pause."""
        if not self._warned and attempt >= 3:
            _LOGGER.warning(
                "Risco Cloud real-time updates unavailable (%s): retrying, the "
                "state is still read at the normal interval",
                error,
            )
            self._warned = True
        else:
            _LOGGER.debug("Risco Cloud push error (attempt %d): %s", attempt, error)
        return min(2 ** (attempt - 1), PUSH_MAX_RECONNECT_DELAY)

    async def _login_again(self) -> None:
        """Open a new Risco Cloud session (the old one expired)."""
        session = self._risco._session  # noqa: SLF001
        try:
            await self._risco.close()
            await self._risco.login(session)
        except Exception as error:  # noqa: BLE001
            _LOGGER.debug("Risco Cloud login for push failed: %s", error)

    async def _listen(self) -> None:
        """Open the stream and handle its messages until it closes."""
        risco = self._risco
        session: aiohttp.ClientSession = risco._session  # noqa: SLF001
        session_id = risco._session_id  # noqa: SLF001
        if session is None or not session_id:
            await self._login_again()
            session = risco._session  # noqa: SLF001
            session_id = risco._session_id  # noqa: SLF001
        headers = {
            "authorization": f"Bearer {risco._access_token}",  # noqa: SLF001
            "User-Agent": USER_AGENT,
            "sessionToken": session_id,
        }
        async with session.get(
            SSE_URL % risco.site_id,
            headers=headers,
            params={"sessionToken": session_id},
            timeout=aiohttp.ClientTimeout(
                total=None, sock_connect=30, sock_read=PUSH_READ_TIMEOUT
            ),
        ) as resp:
            resp.raise_for_status()
            self._opened = True
            if self._warned or not self._connected_once:
                _LOGGER.info("Risco Cloud real-time updates connected")
                self._warned = False
                self._connected_once = True
            # something may have changed while the stream was closed
            await self._coordinator.async_request_refresh()
            event_type: str | None = None
            data: str | None = None
            async for raw in resp.content:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    data = line[5:].strip()
                elif not line:
                    if event_type == RUNTIME_UPDATE and data:
                        await self._handle(data)
                    event_type = data = None

    async def _handle(self, data: str) -> None:
        """Refresh what changed according to a runtimeUpdate message."""
        try:
            update: dict[str, Any] = json.loads(data)
        except ValueError:
            _LOGGER.debug("Risco Cloud push: unreadable message %s", data)
            return
        if not isinstance(update, dict) or update.get("IsOffline"):
            return
        _LOGGER.debug("Risco Cloud push: %s", update)
        status = update.get("LastStatusUpdate")
        if status and status != self._last_status:
            self._last_status = status
            await self._coordinator.async_request_refresh()
        event = update.get("LastEventUpdated")
        if event and event != self._last_event:
            self._last_event = event
            await self._events_coordinator.async_request_refresh()
