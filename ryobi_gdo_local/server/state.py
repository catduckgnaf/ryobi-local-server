"""
In-memory state store for the Ryobi GDO local server.

Manages device state and broadcasts WebSocket updates to connected HA clients.
State is persisted to a JSON file so it survives restarts.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
from typing import Any

import aiofiles

from .models import NO_BATTERY, GarageDoorState, fan_module_keys

LOGGER = logging.getLogger(__name__)

_STATE_FILE = os.environ.get("STATE_FILE", "ryobi_state.json")
# Live travel readings are not saved, so changing only these skips the disk write.
_UNPERSISTED_FIELDS = frozenset({"door_position", "max_door_position"})


class StateStore:
    """Thread-safe async state store with WebSocket broadcast support."""

    def __init__(self) -> None:
        """Initialize an empty state store."""
        # device_id -> GarageDoorState
        self._devices: dict[str, GarageDoorState] = {}
        # Set of active WebSocket responses (aiohttp WebSocketResponse)
        self._ws_clients: set[Any] = set()
        # Physical hardware WebSocket connections (device_id -> ws)
        self._device_sockets: dict[str, Any] = {}
        self._lock = asyncio.Lock()
        self._takeover_sessions: set[str] = set()
        # Optional cloud mirror (beta): device_id -> {connected, last_error, since}
        self.mirror_status: dict[str, dict[str, Any]] = {}
        self.cloud_mirror_enabled = False
        self.cloud_mirror_status_only = False
        self.require_physical = False

    # ------------------------------------------------------------------
    # Device management
    # ------------------------------------------------------------------

    def add_device(self, device: GarageDoorState) -> None:
        """Register a device (called at startup from config)."""
        self._devices[device.device_id] = device
        LOGGER.info("Device registered: %s (%s)", device.device_id, device.device_name)

    def get_device(self, device_id: str) -> GarageDoorState | None:
        """Return device state or None if unknown."""
        return self._devices.get(device_id)

    def list_devices(self) -> list[GarageDoorState]:
        """Return all registered devices."""
        return list(self._devices.values())

    def register_device_ws(self, device_id: str, ws: Any) -> None:
        """Register a physical hardware WebSocket connection."""
        self._device_sockets[device_id] = ws
        LOGGER.info("Physical hardware WebSocket connected for device %s", device_id)

    def unregister_device_ws(self, ws: Any) -> None:
        """Remove physical hardware WebSocket if disconnected."""
        for dev_id, dev_ws in list(self._device_sockets.items()):
            if dev_ws == ws:
                del self._device_sockets[dev_id]
                LOGGER.info("Physical hardware WebSocket disconnected for device %s", dev_id)

    def is_device_ws(self, ws: Any) -> bool:
        """Return True if the websocket belongs to physical hardware."""
        return ws in self._device_sockets.values()

    # ------------------------------------------------------------------
    # State updates
    # ------------------------------------------------------------------

    async def handle_device_push(self, device_id: str, raw_params: dict[str, Any]) -> None:
        """Parse incoming push notifications from the physical hardware opener."""
        updates: dict[str, Any] = {}
        if raw_params.get("msgType") == 17:
            try:
                data = base64.b64decode(raw_params["moduleMsg"], validate=True)
            except (KeyError, ValueError, TypeError, binascii.Error):
                return
            if raw_params.get("moduleType") == 5 and raw_params.get("portId") == 7 and len(data) == 14:
                # Sparse frames leave untouched sensor fields at 0xfe.
                if data[1] in (0, 1):
                    updates["safety"] = bool(data[1])
                if data[3] in (0, 1):
                    updates["light_state"] = bool(data[3])
                if data[5] != 0xfe:
                    updates["door_state_raw"] = data[5]
                    updates["door_moving"] = data[5] == 3
                    # Same enum as the cloud doorState: 0 closed, 1 open,
                    # 2 closing, 3 opening, 4 fault. Confirmed live 2026-11-01 ET:
                    # 22:48 opening 3 -> open 1 (position 1 -> 94), 22:53 closing
                    # 2 -> closed 0 (position 94 -> 0).
                    updates["door_state"] = (
                        str(data[5]) if data[5] in (0, 1, 2, 3, 4) else "unknown")
                # Live position and the opener's stored upper travel limit.
                if data[7] not in (0xfe, 0xff):
                    updates["door_position"] = data[7]
                if 0 < data[9] < 0xfe:
                    updates["max_door_position"] = data[9]
                if data[10] in (0, 1):
                    updates["vacation_mode"] = bool(data[10])
                if data[13] in (0, 1):
                    updates["motion"] = bool(data[13])
            elif raw_params.get("moduleType") == 6 and raw_params.get("portId") == 8 and len(data) == 1:
                # Ryobi's chargeLevel is a signed byte, min -1. Confirmed live
                # 2026-12-13 ET: 0xff (-1) with no battery fitted, 0x64 (100)
                # the moment a charged battery went in.
                level = data[0] - 256 if data[0] > 127 else data[0]
                if level == NO_BATTERY or 0 <= level <= 100:
                    updates["battery_level"] = level
            elif raw_params.get("moduleType") == 1 and raw_params.get("portId") == 3 and data:
                if data[0] in (0, 1):
                    updates["park_assist"] = bool(data[0])
            if updates:
                await self.update_state(device_id, updates)
            return
        for key, val_obj in raw_params.items():
            if key in ("varName", "topic", "id") or not isinstance(val_obj, dict):
                continue
            val = val_obj.get("value")
            if val is None:
                continue

            parts = key.split(".")
            attr = parts[1] if len(parts) > 1 else key

            if "garageDoor" in key:
                if attr == "doorState":
                    updates["door_state"] = str(val)
                elif attr == "doorPosition":
                    updates["door_position"] = int(val)
                elif attr == "maxDoorPosition":
                    updates["max_door_position"] = int(val)
                elif attr == "motorStatus":
                    updates["motor_status"] = int(val)
                elif attr == "motionSensor":
                    updates["motion"] = bool(val)
                elif attr == "sensorFlag":
                    updates["safety"] = bool(val)
                elif attr == "vacationMode":
                    updates["vacation_mode"] = bool(val)

            elif "garageLight" in key:
                if attr == "lightState":
                    updates["light_state"] = bool(val)

            elif "backupCharger" in key:
                if attr in ("chargeLevel", "batteryLevel"):
                    level = int(val)
                    if level == NO_BATTERY or 0 <= level <= 100:
                        updates["battery_level"] = level

            elif "wifiModule" in key:
                if attr == "rssi":
                    updates["wifi_rssi"] = int(val)

            elif "parkAssistLaser" in key:
                if attr == "moduleState":
                    updates["park_assist"] = bool(val)

            elif "inflator" in key:
                if attr == "moduleState":
                    updates["inflator"] = bool(val)

            elif "btSpeaker" in key:
                if attr == "moduleState":
                    updates["bt_speaker"] = bool(val)
                elif attr in ("micEnable", "micEnabled"):
                    updates["mic_status"] = bool(val)

            elif "fan" in key:
                module_key = parts[0] if "." in key else "fan"
                pushed = updates.setdefault("_fan_push", {})
                entry = pushed.setdefault(module_key, {})
                if attr == "speed":
                    speed = int(val)
                    entry["speed"] = speed
                    entry["moduleState"] = 1 if speed > 0 else 0
                elif attr == "moduleState":
                    entry["moduleState"] = 1 if val else 0

        fan_push = updates.pop("_fan_push", None)
        if fan_push:
            device = self.get_device(device_id)
            if device is not None:
                updates["fans"] = self._merge_fans(device, fan_push)

        if updates:
            LOGGER.info("Physical device [%s] pushed updates: %s", device_id, updates)
            await self.update_state(device_id, updates)

    async def update_state(self, device_id: str, updates: dict[str, Any]) -> bool:
        """
        Apply a partial state update to a device and broadcast via WebSocket.

        ``updates`` is a flat dict of field names matching GarageDoorState attributes,
        e.g. {"door_state": "1", "light_state": True}.

        Returns True if the device was found and updated.
        """
        async with self._lock:
            device = self._devices.get(device_id)
            if device is None:
                LOGGER.warning("update_state: unknown device %s", device_id)
                return False

            changed = False
            persist = False
            for key, value in updates.items():
                if hasattr(device, key):
                    old = getattr(device, key)
                    if old != value:
                        setattr(device, key, value)
                        changed = True
                        persist = persist or key not in _UNPERSISTED_FIELDS
                        LOGGER.debug("State change [%s] %s: %s -> %s", device_id, key, old, value)
                else:
                    LOGGER.warning("Unknown state field '%s' for device %s", key, device_id)

            if changed:
                # The opener reports position about every 1.5 s while moving.
                if persist:
                    await self._persist()
                await self._broadcast(device)

        return True

    def _merge_fans(self, device: GarageDoorState, pushed: dict[str, dict[str, int]]) -> dict[str, dict[str, int]]:
        """Apply per-port fan updates onto the stored fan map."""
        fans = {key: dict(value) for key, value in device.fans.items()}
        keys = fan_module_keys(device.modules)
        for module_key, attrs in pushed.items():
            target = module_key if module_key in keys else None
            if target is None and keys:
                suffix = module_key.rsplit("_", 1)[-1]
                for key in keys:
                    if key.rsplit("_", 1)[-1] == suffix:
                        target = key
                        break
            if target is None:
                target = keys[0] if keys else module_key
            current = dict(fans.get(target, {}))
            current.update(attrs)
            fans[target] = current
        self._sync_first_fan(device, fans, keys)
        return fans

    @staticmethod
    def _sync_first_fan(device: GarageDoorState, fans: dict[str, dict[str, int]], keys: list[str]) -> None:
        """Keep the original fan fields aligned with the first port."""
        if not keys or keys[0] not in fans:
            return
        first = fans[keys[0]]
        device.fan = bool(int(first.get("moduleState", 0) or 0))
        device.fan_speed = int(first.get("speed", 0) or 0)

    def _fan_command_updates(
        self, device: GarageDoorState, attr: str, value: Any, port_id: Any
    ) -> tuple[dict[str, Any], int | None]:
        """Return state updates for one fan port, and the port to forward."""
        keys = fan_module_keys(device.modules)
        target = None
        if port_id is not None:
            port = str(port_id)
            for key in keys:
                if key.rsplit("_", 1)[-1] == port:
                    target = key
                    break
        if target is None and keys:
            target = keys[0]
        resolved_port = None
        if target and "_" in target and target.rsplit("_", 1)[-1].isdigit():
            resolved_port = int(target.rsplit("_", 1)[-1])
        elif port_id is not None:
            try:
                resolved_port = int(port_id)
            except (TypeError, ValueError):
                resolved_port = None

        if attr == "speed":
            try:
                speed = int(value)
            except (TypeError, ValueError):
                speed = 0
            attrs = {"speed": speed, "moduleState": 1 if speed > 0 else 0}
        else:
            on = value is True or value == 1 or str(value).lower() in ("1", "true", "on")
            attrs = {"moduleState": 1 if on else 0}
            if not on:
                attrs["speed"] = 0

        if target is None:
            on = bool(attrs.get("moduleState"))
            speed = int(attrs.get("speed", device.fan_speed if on else 0))
            return {"fan": on, "fan_speed": speed}, resolved_port

        fans = self._merge_fans(device, {target: attrs})
        if not attrs.get("moduleState"):
            fans[target]["speed"] = 0
        elif int(fans[target].get("speed", 0) or 0) <= 0 and attr != "speed":
            fans[target]["speed"] = 1
        self._sync_first_fan(device, fans, keys)
        return {"fans": fans, "fan": device.fan, "fan_speed": device.fan_speed}, resolved_port

    async def apply_command(
        self,
        device_id: str,
        module: str,
        attr: str,
        value: Any,
        port_id: Any = None,
    ) -> bool:
        """
        Apply a command (from WebSocket gdoModuleCommand) to local state and forward to hardware.

        Maps module + attr pairs to GarageDoorState fields.
        """
        field_map = {
            ("garageLight", "lightState"): "light_state",
            ("garageDoor", "lightState"): "light_state",
            ("garageDoor", "doorState"): "door_state",
            ("garageDoor", "doorCommand"): "door_state",
            ("garageDoor", "vacationMode"): "vacation_mode",
            ("parkAssistLaser", "moduleState"): "park_assist",
            ("inflator", "moduleState"): "inflator",
            ("btSpeaker", "moduleState"): "bt_speaker",
            ("btSpeaker", "micEnable"): "mic_status",
            ("fan", "moduleState"): "fan",
            ("fan", "speed"): "fan_speed",
        }
        device = self.get_device(device_id)
        if device is None:
            LOGGER.warning("apply_command: unknown device %s", device_id)
            return False

        device_ws = self._device_sockets.get(device_id)
        if device_ws is not None and device_ws.closed:
            # A dead opener socket must not look connected.
            self.unregister_device_ws(device_ws)
            device_ws = None
        if device_ws and not device_ws.closed:
            encoded = None
            if attr == "lightState" and module in ("garageLight", "garageDoor"):
                if value in (True, 1, "1", "true", "on"):
                    encoded = "/wH///8="
                elif value in (False, 0, "0", "false", "off"):
                    encoded = "/wD///8="
            elif module == "garageDoor" and attr in ("doorState", "doorCommand"):
                if str(value).lower() in ("1", "true", "open"):
                    encoded = "////Af8="
                elif str(value).lower() in ("0", "false", "close"):
                    # Inferred from OPEN ff ff ff 01 ff (byte 3 = 1), verified live
                    # 2026-11-01 23:09 ET: telemetry open 1 -> closing 2 -> closed 0.
                    # and light uses 01 on / 00 off in byte 1, so CLOSE is byte 3 = 0.
                    # Matches the JSON doorCommand 0 = close used by ryobi_gdo.
                    encoded = "////AP8="
            elif module == "garageDoor" and attr == "vacationMode":
                if value in (True, 1, "1", "true", "on"):
                    encoded = "Af////8="
                elif value in (False, 0, "0", "false", "off"):
                    encoded = "AP////8="
            if encoded is None:
                LOGGER.warning("Uncaptured physical command rejected: %s.%s", module, attr)
                return False
            try:
                await device_ws.send_str(json.dumps({
                    "jsonrpc": "2.0", "id": 0, "method": "gdoModuleCommand",
                    "params": {"msgType": 16, "moduleType": 5, "portId": 7,
                               "moduleMsg": encoded, "topic": device_id},
                }))
                return True  # Only telemetry may update hardware state.
            except Exception as err:
                LOGGER.warning("Command transport failed for %s: %s", device_id, err)
                return False

        if self.require_physical:
            return False

        fan_port: int | None = None
        if module == "fan":
            updates, fan_port = self._fan_command_updates(device, attr, value, port_id)
            if attr == "speed":
                try:
                    norm_value = int(value)
                except (TypeError, ValueError):
                    norm_value = 0
            else:
                norm_value = value is True or value == 1 or str(value).lower() in ("1", "true", "on")
        else:
            field = field_map.get((module, attr))
            if field is None:
                LOGGER.warning("No field mapping for module=%s attr=%s", module, attr)
                return False

            if field == "door_state":
                norm_value = str(value)
            elif isinstance(value, str):
                norm_value = value.lower() in ("1", "true", "on", "open")
            elif isinstance(value, int):
                norm_value = bool(value)
            else:
                norm_value = value
            updates = {field: norm_value}

        return await self.update_state(device_id, updates)

    # ------------------------------------------------------------------
    # WebSocket client management
    # ------------------------------------------------------------------

    def add_ws_client(self, ws: Any) -> None:
        """Register a connected WebSocket client."""
        self._ws_clients.add(ws)
        LOGGER.debug("WS client connected (total: %d)", len(self._ws_clients))

    def remove_ws_client(self, ws: Any) -> None:
        """Unregister a disconnected WebSocket client."""
        self._ws_clients.discard(ws)
        LOGGER.debug("WS client disconnected (total: %d)", len(self._ws_clients))

    async def _broadcast(self, device: GarageDoorState) -> None:
        """Push a wskAttributeUpdateNtfy message to all connected WS clients."""
        if not self._ws_clients:
            return

        # Build the attributes-changed payload matching the real Ryobi push format
        state = device.to_ha_data()
        payload: dict[str, Any] = {
            "method": "wskAttributeUpdateNtfy",
            "params": {
                "varName": device.device_id,
                "topic": f"{device.device_id}.wskAttributeUpdateNtfy",
            },
        }

        # Add each changed attribute as a dotted key entry
        dtm = device.build_device_type_map()
        for module_key, module_data in dtm.items():
            for attr_key, attr_data in module_data.get("at", {}).items():
                param_key = f"{module_key}.{attr_key}"
                payload["params"][param_key] = attr_data

        msg = json.dumps(payload)
        dead: set[Any] = set()
        for ws in list(self._ws_clients):
            try:
                await ws.send_str(msg)
            except Exception:  # pylint: disable=broad-except
                dead.add(ws)

        for ws in dead:
            self.remove_ws_client(ws)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    async def _persist(self) -> None:
        """Save current state to JSON file."""
        try:
            data: dict[str, Any] = {}
            for device_id, dev in self._devices.items():
                data[device_id] = {
                    "device_name": dev.device_name,
                    "door_state": dev.door_state,
                    "motor_status": dev.motor_status,
                    "light_state": dev.light_state,
                    "battery_level": dev.battery_level,
                    "wifi_rssi": dev.wifi_rssi,
                    "safety": dev.safety,
                    "motion": dev.motion,
                    "vacation_mode": dev.vacation_mode,
                    "park_assist": dev.park_assist,
                    "bt_speaker": dev.bt_speaker,
                    "mic_status": dev.mic_status,
                    "inflator": dev.inflator,
                    "ext_cord": dev.ext_cord,
                    "fans": dev.fans,
                    "modules": dev.modules,
                }
            async with aiofiles.open(_STATE_FILE, "w") as f:
                await f.write(json.dumps(data, indent=2))
        except Exception as err:  # pylint: disable=broad-except
            LOGGER.warning("Failed to persist state: %s", err)

    async def load_persisted(self) -> None:
        """Load state from JSON file into existing devices (updates known fields)."""
        if not os.path.exists(_STATE_FILE):
            return
        try:
            async with aiofiles.open(_STATE_FILE) as f:
                raw = await f.read()
            data: dict[str, Any] = json.loads(raw)
            for device_id, saved in data.items():
                dev = self._devices.get(device_id)
                if dev is None:
                    LOGGER.warning(
                        "Persisted state has unknown device %s, skipping. "
                        "It is left over in %s from an earlier device_id.",
                        device_id,
                        _STATE_FILE,
                    )
                    continue
                for field_name, value in saved.items():
                    # Older snapshots mixed up these fields. Wait for fresh telemetry.
                    # Battery is re-sent by the opener on every connect; an old
                    # value could say a battery is fitted after it was removed.
                    if field_name in ("door_position", "max_door_position", "battery_level"):
                        continue
                    if field_name == "modules" and isinstance(value, dict) and value:
                        dev.modules.update(value)
                    elif hasattr(dev, field_name) and field_name not in ("device_id", "modules"):
                        setattr(dev, field_name, value)
            LOGGER.info("Loaded persisted state from %s", _STATE_FILE)
        except Exception as err:  # pylint: disable=broad-except
            LOGGER.warning("Failed to load persisted state: %s", err)
