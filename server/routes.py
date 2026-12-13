"""
HTTP and WebSocket route handlers for the Ryobi local server emulator.

Implements the four Ryobi TiwiConnect endpoints:
  POST /api/login           - credential auth → API key
  GET  /api/devices         - list all devices
  GET  /api/devices/{id}    - device detail with deviceTypeMap
  GET  /api/wsrpc           - WebSocket upgrade for real-time push/commands

Plus two management endpoints:
  POST /state               - webhook: push real device state in
  GET  /state               - debug: view current in-memory state as JSON
  GET  /health              - health check
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from typing import Any

import aiohttp
from aiohttp import WSMsgType, web

from .state import StateStore

LOGGER = logging.getLogger(__name__)

# Simple in-process token store: token -> {"username": ..., "expires": ...}
_TOKENS: dict[str, dict] = {}
TOKEN_TTL = 86400  # 24 hours


def _issue_token(username: str) -> str:
    """Issue a new API key token."""
    token = secrets.token_hex(32)
    _TOKENS[token] = {"username": username, "expires": time.time() + TOKEN_TTL}
    return token


def _validate_token(token: str) -> bool:
    """Return True if token is valid and not expired."""
    entry = _TOKENS.get(token)
    if entry is None:
        return False
    if time.time() > entry["expires"]:
        del _TOKENS[token]
        return False
    return True


# ---------------------------------------------------------------------------
# Route factories — each takes the store as a closure
# ---------------------------------------------------------------------------

def make_login_handler(store: StateStore, config: dict):
    """POST /api/login — accepts username+password, returns fake API key."""

    async def handle_login(request: web.Request) -> web.Response:
        try:
            data = await request.post()
        except Exception:
            data = {}

        username = data.get("username", "")
        password = data.get("password", "")

        # If credentials are configured, enforce them; otherwise accept anything
        expected_user = config.get("username", "")
        expected_pass = config.get("password", "")

        if expected_user and (username != expected_user or password != expected_pass):
            LOGGER.warning("Login rejected for user: %s", username)
            return web.json_response({"result": None, "error": "Unauthorized"}, status=401)

        token = _issue_token(username)
        LOGGER.info("Login successful for user: %s", username)

        # Mimic the Ryobi login response shape with local server metadata
        response = {
            "result": {
                "metaData": {
                    "wskAuthAttempts": [{"apiKey": token}],
                    "username": username,
                },
                "status": "OK",
                "server_type": "local",
                "local_server": True,
            }
        }
        return web.json_response(response, headers={"X-Server": "Ryobi-Local-Server"})

    return handle_login


def make_devices_handler(store: StateStore):
    """GET /api/devices — list all registered devices."""

    async def handle_devices(request: web.Request) -> web.Response:
        devices = store.list_devices()
        result = [d.build_list_entry() for d in devices]
        return web.json_response(
            {"result": result, "server_type": "local", "local_server": True},
            headers={"X-Server": "Ryobi-Local-Server"},
        )

    return handle_devices


def make_device_detail_handler(store: StateStore):
    """GET /api/devices/{device_id} — return full device detail."""

    async def handle_device_detail(request: web.Request) -> web.Response:
        device_id = request.match_info.get("device_id", "")
        device = store.get_device(device_id)
        if device is None:
            LOGGER.warning("Device not found: %s", device_id)
            return web.json_response(
                {"result": [], "error": "Device not found"},
                headers={"X-Server": "Ryobi-Local-Server"},
            )
        return web.json_response(
            {"result": [device.build_device_result()], "server_type": "local", "local_server": True,
             **_cloud_mirror_field(store, device_id)},
            headers={"X-Server": "Ryobi-Local-Server"},
        )

    return handle_device_detail


def _cloud_mirror_field(store: StateStore, device_id: str) -> dict[str, Any]:
    """Report the optional cloud mirror; absent (unchanged response) when it is off."""
    if not store.cloud_mirror_enabled:
        return {}
    status = store.mirror_status.get(device_id, {})
    return {"cloud_mirror": {
        "enabled": True,
        "status_only": store.cloud_mirror_status_only,
        "connected": bool(status.get("connected")),
        "last_error": status.get("last_error"),
        "since": status.get("since"),
    }}


def make_wsrpc_handler(store: StateStore, config: dict):
    """
    GET /api/wsrpc — WebSocket upgrade handler.

    Implements:
    - srvWebSocketAuth: authenticate the WS session
    - wskSubscribe: subscribe to device updates (no-op; we push to all)
    - gdoModuleCommand: dispatch command to local state
    """

    async def handle_wsrpc(request: web.Request) -> web.WebSocketResponse:
        opener_id = request.headers.get("x-tc-varname", "")
        has_opener_headers = any(key.lower().startswith("x-tc-") for key in request.headers)
        if config.get("opener_mode") == "takeover" and has_opener_headers:
            from .takeover import MAX_MESSAGE, connect_cloud, run_takeover

            if (not opener_id
                    or store.get_device(opener_id) is None
                    or not request.headers.get("x-tc-apikey")
                    or request.headers.get("x-tc-transform") != "tti-gdo-rpc"):
                raise web.HTTPForbidden(text="Unexpected opener identity")
            active = store._takeover_sessions
            if opener_id in active:
                raise web.HTTPConflict(text="Opener session already active")
            active.add(opener_id)
            ws = web.WebSocketResponse(heartbeat=20, max_msg_size=MAX_MESSAGE, compress=False)
            try:
                await ws.prepare(request)
                headers = {key.lower(): val for key, val in request.headers.items()
                           if key.lower().startswith("x-tc-")}
                async with connect_cloud(headers, config.get("cloud_ip", "")) as cloud:
                    await run_takeover(ws, cloud, opener_id, store)
            except (OSError, ValueError, aiohttp.ClientError):
                LOGGER.warning("Takeover connection failed for %s", opener_id)
            finally:
                active.discard(opener_id)
                await ws.close()
            return ws

        # The cloud pings the opener every 20 seconds.
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)

        # The opener authenticates with x-tc-* headers on the upgrade; apps
        # and HA send srvWebSocketAuth instead.
        opener_id = request.headers.get("x-tc-varname", "")
        mirror = None
        if opener_id:
            LOGGER.info(
                "Opener %s connected (fw %s, transform %s)",
                opener_id, request.headers.get("x-tc-fw"), request.headers.get("x-tc-transform"),
            )
            if store.get_device(opener_id):
                store.register_device_ws(opener_id, ws)
                # The cloud speaks first: it authorizes the socket about three
                # seconds after the upgrade, and the opener registers only
                # after that. Waiting for wskServerRegister deadlocks and the
                # opener drops the session after ~20 seconds (#13).
                await _authorize_opener(ws, opener_id)
                if store.cloud_mirror_enabled:
                    mirror = _start_cloud_mirror(ws, opener_id, request, store, config)
            else:
                LOGGER.warning("Opener %s is not a configured device_id", opener_id)
        else:
            store.add_ws_client(ws)
            LOGGER.info("WebSocket client connected from %s", request.remote)

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and opener_id:
                    if mirror is not None:
                        mirror.from_opener(msg.data)
                    await _handle_opener_message(ws, msg.data, opener_id, store)
                elif msg.type == WSMsgType.TEXT:
                    await _handle_ws_message(ws, msg.data, store, config)
                elif msg.type in (WSMsgType.CLOSED, WSMsgType.ERROR):
                    break
                else:
                    LOGGER.debug("WS %s frame from %s: %r", msg.type.name, request.remote, msg.data)
        finally:
            if mirror is not None:
                await mirror.stop()
            store.unregister_device_ws(ws)
            store.remove_ws_client(ws)
            LOGGER.info("WebSocket client disconnected from %s", request.remote)

        return ws

    return handle_wsrpc


def _start_cloud_mirror(ws, opener_id: str, request: web.Request, store: StateStore, config: dict):
    """Start the optional cloud mirror (beta). Any failure leaves local control alone."""
    try:
        from .mirror import CloudMirror

        headers = {key.lower(): val for key, val in request.headers.items()
                   if key.lower().startswith("x-tc-")}
        mirror = CloudMirror(
            ws, opener_id, headers,
            cloud_ip=config.get("cloud_ip", ""),
            allow_commands=not config.get("cloud_mirror_status_only", False),
            status=store.mirror_status.setdefault(opener_id, {}),
        )
        mirror.start()
        return mirror
    except Exception as err:  # noqa: BLE001 - the mirror is optional
        LOGGER.warning("Cloud mirror for %s not started: %s", opener_id, err)
        return None


async def _authorize_opener(ws: web.WebSocketResponse, opener_id: str) -> None:
    """Send the unsolicited authorization the real cloud sends after upgrade."""
    await ws.send_str(json.dumps({
        "jsonrpc": "2.0",
        "method": "authorizedWebSocket",
        "params": {"authorized": True, "socketId": f"local_{opener_id}"},
    }))
    LOGGER.info("Opener %s authorized locally", opener_id)


async def _handle_opener_message(
    ws: web.WebSocketResponse, raw: str, opener_id: str, store: StateStore
) -> None:
    """
    Handle a notification from the opener itself.

    The opener announces itself (wifiClientStatusSet, srvSetPortStatus,
    srvSetMasterUnitInfo, wskClientRegister, wskServerRegister) and then
    streams srvSetModuleStatus. The cloud answers only wskServerRegister,
    with authorizedWebSocket; it never replies to the notifications.
    """
    try:
        msg: dict[str, Any] = json.loads(raw)
    except (ValueError, TypeError):
        LOGGER.warning("Non-JSON message from opener %s: %s", opener_id, raw)
        return

    method = msg.get("method", "")
    params = msg.get("params") or {}
    if method == "wskServerRegister":
        # Already authorized on connect; the cloud never answers this again.
        LOGGER.info("Opener %s registered", opener_id)
    elif method == "srvSetModuleStatus":
        await store.handle_device_push(opener_id, params)
    elif method == "wifiClientStatusSet":
        updates = {}
        if isinstance(params.get("rssi"), int) and not isinstance(params["rssi"], bool):
            updates["wifi_rssi"] = params["rssi"]
        if isinstance(params.get("ssid"), str):
            updates["wifi_ssid"] = params["ssid"]
        if isinstance(params.get("ipAddr"), str):
            updates["wifi_ip"] = params["ipAddr"]
        if updates:
            await store.update_state(opener_id, updates)
        LOGGER.info(
            "Opener %s Wi-Fi status received: rssi=%s",
            opener_id, params.get("rssi"),
        )
    elif method == "srvSetMasterUnitInfo":
        LOGGER.info(
            "Opener %s unit: app %s, nwp %s, %s ports",
            opener_id, params.get("appVersion"), params.get("nwpVersion"), params.get("portCount"),
        )


async def _handle_ws_message(
    ws: web.WebSocketResponse, raw: str, store: StateStore, config: dict
) -> None:
    """Dispatch a single incoming JSON-RPC WebSocket message."""
    try:
        msg: dict[str, Any] = json.loads(raw)
    except (ValueError, TypeError):
        LOGGER.warning("Received non-JSON WS message: %s", raw)
        return

    method = msg.get("method", "")
    params = msg.get("params", {})
    msg_id = msg.get("id", 1)

    LOGGER.debug("WS message: method=%s params=%s", method, params)

    if method == "srvWebSocketAuth":
        # Validate API key (or accept any if not enforced)
        api_key = params.get("apiKey", "")
        var_name = params.get("varName", "")
        authorized = _validate_token(api_key) or not config.get("enforce_token", False)

        # Send authorizedWebSocket event
        await ws.send_str(
            json.dumps({
                "jsonrpc": "2.0",
                "method": "authorizedWebSocket",
                "params": {"authorized": authorized, "socketId": f"local_{var_name or 'client'}"},
            })
        )

        # Send method response
        await ws.send_str(
            json.dumps({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"authorized": authorized, "varName": var_name, "aCnt": 0},
            })
        )

        # srvWebSocketAuth comes from apps and Home Assistant, never from the
        # physical opener (it authenticates with x-tc-* upgrade headers), so
        # it must not claim the opener's command socket (#10).

        if not authorized:
            LOGGER.warning("WS auth rejected: invalid API key for %s", var_name)

    elif method in ("wskAttributeUpdateNtfy", "gdoModuleMsg", "gdoModuleState"):
        if config.get("opener_mode") == "takeover":
            # Takeover telemetry enters exclusively through the cloud-authorized
            # opener reader, never through an ordinary HA/client connection.
            await ws.send_str(json.dumps({
                "jsonrpc": "2.0", "id": msg_id,
                "error": {"code": -32600, "message": "Hardware telemetry requires authenticated opener"},
            }))
            return
        # Real-time state push from physical opener hardware
        var_name = params.get("varName") or params.get("topic")
        if var_name:
            # Strip topic suffix if present (e.g. c4be84734c7b.wskAttributeUpdateNtfy)
            dev_id = var_name.split(".")[0]
            await store.handle_device_push(dev_id, params)

        await ws.send_str(
            json.dumps({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"result": "OK"},
            })
        )

    elif method == "wskSubscribe":
        # Subscribe acknowledgement — we push to all clients anyway
        topic = params.get("topic", "")
        LOGGER.debug("WS subscribe for topic: %s", topic)
        await ws.send_str(
            json.dumps({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"result": "OK", "topic": topic},
            })
        )

    elif method == "gdoModuleCommand":
        # Commands are accepted only from an authenticated physical opener.
        device_id = params.get("topic", "")
        opener_ws = store._device_sockets.get(device_id)
        if opener_ws is None or opener_ws.closed:
            await ws.send_str(json.dumps({
                "jsonrpc": "2.0", "id": msg_id,
                "error": {"code": -32600, "message": "Command requires authenticated physical opener"},
            }))
            return
        module_type = params.get("moduleType")
        module_msg: dict[str, Any] = params.get("moduleMsg", {})

        # Resolve module name from moduleType or message attribute
        module_type_map = {
            5: "garageDoor",
            6: "backupCharger",
            7: "wifiModule",
            1: "parkAssistLaser",
            4: "inflator",
            2: "btSpeaker",
            3: "fan",
        }
        module_name = module_type_map.get(module_type, "garageDoor")

        # module_msg is like {"lightState": 1} or {"doorCommand": 1}
        for attr, value in module_msg.items():
            # Attribute-level module resolution override
            if attr == "lightState":
                module_name = "garageLight"
            elif attr in ("doorCommand", "doorState", "vacationMode", "sensorFlag"):
                module_name = "garageDoor"
            elif attr in ("micEnable", "micEnabled"):
                module_name = "btSpeaker"

            # Map doorCommand (open=1, close=0) to door_state ("1" / "0")
            if attr == "doorCommand":
                attr = "doorState"
                value = "1" if str(value) in ("1", "true", "open") else "0"

            delivered = await store.apply_command(
                device_id, module_name, attr, value, port_id=params.get("portId")
            )
            if not delivered:
                await ws.send_str(json.dumps({
                    "jsonrpc": "2.0", "id": msg_id,
                    "error": {"code": -32603, "message": f"Command {attr} not delivered to opener"},
                }))
                return

            # Fire outgoing command webhook if configured
            webhook_url = config.get("command_webhook_url", "")
            if webhook_url:
                await _fire_command_webhook(
                    webhook_url=webhook_url,
                    timeout=int(config.get("command_webhook_timeout", 3)),
                    device_id=device_id,
                    module=module_name,
                    attr=attr,
                    value=value,
                )

        # Send command ACK
        await ws.send_str(
            json.dumps({
                "id": msg_id,
                "result": {"result": "OK"},
            })
        )

    else:
        # Unknown method — send generic OK
        LOGGER.debug("Unknown WS method: %s", method)
        await ws.send_str(
            json.dumps({
                "id": msg_id,
                "result": {"result": "OK"},
            })
        )


async def _fire_command_webhook(
    webhook_url: str,
    timeout: int,
    device_id: str,
    module: str,
    attr: str,
    value: Any,
) -> None:
    """
    POST a command to the configured outgoing webhook URL.

    This is how HA commands reach your Pi/ESP to fire a physical relay.
    The Pi/ESP should:
    1. Fire the relay (toggles the door button)
    2. Wait for the reed switch to confirm new state
    3. POST the confirmed new state back to /state

    Payload:
      {
        "device_id": "GDO_XXXXXXXXXX",
        "module":    "garageDoor",
        "attr":      "doorState",
        "value":     "1",
        "command":   "open"   # human-readable helper
      }
    """
    # Build a human-readable command name
    command_name_map = {
        ("garageDoor", "doorState", "1"): "open",
        ("garageDoor", "doorState", "0"): "close",
        ("garageLight", "lightState", True): "light_on",
        ("garageLight", "lightState", False): "light_off",
    }
    command_name = command_name_map.get((module, attr, value), f"{module}.{attr}={value}")

    payload = {
        "device_id": device_id,
        "module": module,
        "attr": attr,
        "value": value,
        "command": command_name,
    }

    LOGGER.info(
        "Firing command webhook: %s -> %s (module=%s attr=%s value=%s)",
        webhook_url, command_name, module, attr, value,
    )

    try:
        async with asyncio.timeout(timeout):
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    webhook_url,
                    json=payload,
                    headers={"Content-Type": "application/json"},
                ) as resp:
                    LOGGER.debug("Command webhook response: %s", resp.status)
    except asyncio.TimeoutError:
        LOGGER.warning("Command webhook timed out after %ds: %s", timeout, webhook_url)
    except Exception as err:  # pylint: disable=broad-except
        LOGGER.warning("Command webhook error: %s", err)


# ---------------------------------------------------------------------------
# Management endpoints
# ---------------------------------------------------------------------------

def make_state_get_handler(store: StateStore):
    """GET /state — debug view of all device states."""

    async def handle_state_get(request: web.Request) -> web.Response:
        data: dict[str, Any] = {}
        for dev in store.list_devices():
            data[dev.device_id] = dev.to_ha_data()
        return web.json_response(data)

    return handle_state_get


def make_state_post_handler(store: StateStore):
    """
    POST /state — webhook for external sensors to push real state in.

    Body (JSON):
    {
      "device_id": "GDO_XXXXXXXXXX",
      "door_state": "0",        // "0"=closed "1"=open "2"=closing "3"=opening
      "light_state": false,
      "battery_level": 85,
      "wifi_rssi": -65,
      "safety": false
    }
    """

    async def handle_state_post(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        device_id = body.get("device_id")
        if not device_id:
            return web.json_response({"error": "Missing device_id"}, status=400)

        # Extract allowed fields (everything except device_id)
        updates = {k: v for k, v in body.items() if k != "device_id"}

        success = await store.update_state(device_id, updates)
        if not success:
            return web.json_response({"error": f"Unknown device: {device_id}"}, status=404)

        LOGGER.info("Webhook state update for %s: %s", device_id, updates)
        return web.json_response({"result": "OK", "device_id": device_id, "updates": updates})

    return handle_state_post


def make_health_handler():
    """GET /health — simple liveness check."""

    async def handle_health(request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    return handle_health


def make_camera_snapshot_handler(store: StateStore):
    """GET /api/camera/{device_id}/snapshot — return snapshot image for camera entity."""

    async def handle_snapshot(request: web.Request) -> web.Response:
        device_id = request.match_info.get("device_id", "")
        # Minimal valid 1x1 GIF / SVG placeholder frame for local security camera
        svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="640" height="480" viewBox="0 0 640 480">
<rect width="100%" height="100%" fill="#1e1e1e"/>
<circle cx="320" cy="200" r="60" fill="#333" stroke="#00bcd4" stroke-width="4"/>
<circle cx="320" cy="200" r="25" fill="#00bcd4"/>
<text x="50%" y="320" fill="#ffffff" font-family="sans-serif" font-size="20" font-weight="bold" text-anchor="middle">Ryobi GDO Security Camera</text>
<text x="50%" y="360" fill="#888888" font-family="sans-serif" font-size="14" text-anchor="middle">Device: {device_id}</text>
</svg>'''
        return web.Response(text=svg, content_type="image/svg+xml")

    return handle_snapshot
