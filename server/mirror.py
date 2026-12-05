"""Optional cloud mirror for an opener that is attached locally (beta, off by default).

The opener connects to this server exactly as in ``local`` mode and is
controlled locally. When ``cloud_mirror`` is on, the server also opens its own
session to the Ryobi cloud with the opener's ``x-tc-*`` headers and keeps it
open, so the Ryobi app keeps working:

* opener messages are copied up to the cloud (telemetry and registration);
* ``gdoModuleCommand`` messages from the cloud (the app) are passed down to the
  opener unchanged, unless ``cloud_mirror_status_only`` is set.

The mirror never touches the local session. It never registers or unregisters
the opener socket, never closes it, and never blocks the local reader: messages
are handed over through a bounded queue and dropped when the cloud is slow or
down. Cloud failures are logged and retried with backoff.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import socket
from datetime import datetime, timezone
from typing import Any

from aiohttp import WSMsgType

from .takeover import CLOUD_HOST, MAX_MESSAGE, connect_cloud

LOGGER = logging.getLogger(__name__)

# Messages the opener sends once when it connects. The cloud session can come
# up (or come back) later, so the latest copy of each is replayed after the
# cloud authorizes the mirror session.
HELLO_METHODS = (
    "wifiClientStatusSet",
    "srvSetPortStatus",
    "srvSetMasterUnitInfo",
    "wskClientRegister",
    "wskServerRegister",
)
QUEUE_SIZE = 256
AUTH_TIMEOUT = 15.0
BACKOFF_START = 5.0
BACKOFF_MAX = 300.0
STABLE_AFTER = 60.0
MAX_PENDING_IDS = 64


def _resolve_cloud_ip(configured: str) -> str:
    """Return a public IPv4 for the cloud, or raise ValueError.

    A configured address wins. Otherwise the name is resolved now; on a LAN
    whose DNS points tti.tiwiconnect.com at this server the answer is private
    and is refused, so the mirror can never connect to itself.
    """
    candidates = [configured] if configured else []
    if not candidates:
        try:
            infos = socket.getaddrinfo(CLOUD_HOST, 443, socket.AF_INET, socket.SOCK_STREAM)
        except OSError as err:
            raise ValueError(f"cannot resolve {CLOUD_HOST}: {err}") from err
        candidates = [info[4][0] for info in infos]
    for candidate in candidates:
        try:
            address = ipaddress.IPv4Address(candidate)
        except ipaddress.AddressValueError:
            continue
        if address.is_global and not address.is_multicast:
            return str(address)
    raise ValueError(
        "no public address for the Ryobi cloud (set cloud_ip or TTI_CLOUD_IP; "
        f"{CLOUD_HOST} resolves to this LAN)"
    )


class CloudMirror:
    """One best-effort cloud session for one locally attached opener socket."""

    def __init__(
        self,
        opener: Any,
        device_id: str,
        headers: dict[str, str],
        *,
        cloud_ip: str = "",
        allow_commands: bool = True,
        status: dict[str, Any] | None = None,
        connect=None,
    ) -> None:
        self.opener = opener
        self.device_id = device_id
        self.headers = headers
        self.cloud_ip = cloud_ip
        self.allow_commands = allow_commands
        self.status = status if status is not None else {}
        self._connect = connect
        self._queue: asyncio.Queue[str] = asyncio.Queue(maxsize=QUEUE_SIZE)
        self._hello: dict[str, str] = {}
        self._cloud_ids: list[Any] = []
        self._dropped = 0
        self._task: asyncio.Task | None = None
        self._set_status(connected=False)

    # ------------------------------------------------------------------
    # Called from the local opener reader. Must never raise or block.
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name=f"cloud-mirror-{self.device_id}")

    def from_opener(self, raw: str) -> None:
        """Queue one opener message for the cloud; drop it if the cloud lags."""
        try:
            if len(raw.encode("utf-8")) > MAX_MESSAGE:
                return
            try:
                payload = json.loads(raw)
            except (ValueError, TypeError):
                return
            if not isinstance(payload, dict):
                return
            method = payload.get("method")
            if method in HELLO_METHODS:
                self._hello[method] = raw
            elif method is None and "id" in payload:
                # A reply. Only replies to commands that came from the cloud go
                # up; replies to Home Assistant commands stay local.
                if payload["id"] not in self._cloud_ids:
                    return
                self._cloud_ids.remove(payload["id"])
            try:
                self._queue.put_nowait(raw)
            except asyncio.QueueFull:
                self._dropped += 1
                if self._dropped in (1, 100) or self._dropped % 1000 == 0:
                    LOGGER.warning(
                        "Cloud mirror for %s is behind; dropped %d opener message(s)",
                        self.device_id, self._dropped,
                    )
        except Exception as err:  # noqa: BLE001 - the local session must not see mirror errors
            LOGGER.debug("Cloud mirror for %s ignored a message: %r", self.device_id, err)

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._set_status(connected=False)

    # ------------------------------------------------------------------
    # Mirror loop
    # ------------------------------------------------------------------

    def _set_status(self, **values: Any) -> None:
        self.status.update(values)
        self.status["since"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    async def _run(self) -> None:
        delay = BACKOFF_START
        loop = asyncio.get_running_loop()
        while not getattr(self.opener, "closed", False):
            started = loop.time()
            try:
                cloud_ip = _resolve_cloud_ip(self.cloud_ip)
                async with (self._connect or connect_cloud)(self.headers, cloud_ip) as cloud:
                    await self._session(cloud)
                error = "cloud closed the session"
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - any cloud failure is retried
                error = str(err) or type(err).__name__
            self._set_status(connected=False, last_error=error)
            if loop.time() - started >= STABLE_AFTER:
                delay = BACKOFF_START
            LOGGER.warning(
                "Cloud mirror for %s down (%s); local control unaffected, retrying in %.0f s",
                self.device_id, error, delay,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX)

    async def _session(self, cloud: Any) -> None:
        await asyncio.wait_for(self._await_authorization(cloud), AUTH_TIMEOUT)
        # Anything queued while the cloud was down is stale; the opener's
        # status frames are sparse updates, and the replayed registration plus
        # the next telemetry give the cloud current state.
        while not self._queue.empty():
            self._queue.get_nowait()
        for method in HELLO_METHODS:  # the order the opener sends them
            if method in self._hello:
                await cloud.send_str(self._hello[method])
        self._set_status(connected=True, last_error=None)
        LOGGER.info(
            "Cloud mirror for %s connected (%s)", self.device_id,
            "status and app commands" if self.allow_commands else "status only",
        )
        up = asyncio.create_task(self._pump_up(cloud))
        down = asyncio.create_task(self._pump_down(cloud))
        try:
            done, _ = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in (up, down):
                task.cancel()
            await asyncio.gather(up, down, return_exceptions=True)

    async def _await_authorization(self, cloud: Any) -> None:
        while True:
            message = await cloud.receive()
            if message.type != WSMsgType.TEXT:
                raise ValueError("cloud closed before authorization")
            payload = json.loads(message.data)
            if isinstance(payload, dict) and payload.get("method") == "authorizedWebSocket":
                params = payload.get("params")
                if not isinstance(params, dict) or params.get("authorized") is not True:
                    raise ValueError("cloud authorization rejected")
                # The opener was already authorized locally; this one stays here.
                return

    async def _pump_up(self, cloud: Any) -> None:
        while True:
            raw = await self._queue.get()
            await cloud.send_str(raw)

    async def _pump_down(self, cloud: Any) -> None:
        while True:
            message = await cloud.receive()
            if message.type != WSMsgType.TEXT:
                return
            if len(message.data.encode("utf-8")) > MAX_MESSAGE:
                continue
            try:
                payload = json.loads(message.data)
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            method = payload.get("method")
            if method != "gdoModuleCommand":
                LOGGER.debug("Cloud mirror for %s: cloud sent %s (not forwarded)", self.device_id, method)
                continue
            params = payload.get("params")
            if not isinstance(params, dict) or params.get("topic") not in (None, self.device_id):
                LOGGER.warning("Cloud mirror for %s: ignored a command for another device", self.device_id)
                continue
            if not self.allow_commands:
                LOGGER.info("Cloud mirror for %s: app command ignored (status only)", self.device_id)
                continue
            if getattr(self.opener, "closed", False):
                return
            if "id" in payload:
                self._cloud_ids.append(payload["id"])
                del self._cloud_ids[:-MAX_PENDING_IDS]
            LOGGER.info("Cloud mirror for %s: passing an app command to the opener", self.device_id)
            try:
                await self.opener.send_str(message.data)
            except Exception as err:  # noqa: BLE001 - the local reader owns the opener's lifetime
                LOGGER.warning("Cloud mirror for %s could not reach the opener: %s", self.device_id, err)
