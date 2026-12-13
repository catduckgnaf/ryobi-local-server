"""Regression fixtures from sanitized opener captures."""
import base64
import json

import pytest

from server.models import GarageDoorState
from server.state import StateStore


class Socket:
    closed = False

    def __init__(self):
        self.messages = []

    async def send_str(self, message):
        self.messages.append(json.loads(message))


@pytest.mark.parametrize("value,encoded", [(True, "/wH///8="), (False, "/wD///8=")])
async def test_light_uses_captured_bytes_without_echoing_state(value, encoded):
    store = StateStore()
    device = GarageDoorState(device_id="fixture", light_state=not value)
    store.add_device(device)
    socket = Socket()
    store.register_device_ws("fixture", socket)

    assert await store.apply_command("fixture", "garageLight", "lightState", value)
    assert socket.messages[-1]["params"] == {
        "msgType": 16, "moduleType": 5, "portId": 7,
        "moduleMsg": encoded, "topic": "fixture",
    }
    assert device.light_state is not value  # only telemetry may change state


async def test_captured_light_status_reaches_ha(tmp_path, monkeypatch):
    from server import state
    from server.routes import _handle_opener_message

    monkeypatch.setattr(state, "_STATE_FILE", str(tmp_path / "state.json"))
    store = StateStore()
    device = GarageDoorState(device_id="fixture")
    store.add_device(device)
    ha = Socket()
    store.add_ws_client(ha)
    status = bytearray([0xfe] * 14)
    status[3] = 1
    await _handle_opener_message(Socket(), json.dumps({
        "method": "srvSetModuleStatus", "params": {
            "msgType": 17, "moduleType": 5, "portId": 7,
            "moduleMsg": base64.b64encode(status).decode(),
        },
    }), "fixture", store)
    assert device.light_state is True
    assert ha.messages[-1]["method"] == "wskAttributeUpdateNtfy"
    assert ha.messages[-1]["params"]["garageLight_7.lightState"] == {"value": 1}


@pytest.mark.parametrize("offset,field,other_field,attribute", [
    (1, "safety", "motion", "sensorFlag"),
    (10, "vacation_mode", "safety", "vacationMode"),
    (13, "motion", "safety", "motionSensor"),
])
async def test_captured_sensor_transitions_reach_ha(
    offset, field, other_field, attribute, tmp_path, monkeypatch,
):
    from server import state
    from server.routes import _handle_opener_message

    monkeypatch.setattr(state, "_STATE_FILE", str(tmp_path / "state.json"))
    store = StateStore()
    device = GarageDoorState(device_id="fixture", **{other_field: True})
    store.add_device(device)
    ha = Socket()
    store.add_ws_client(ha)
    status = bytearray([0xfe] * 14)
    for value, active, message_count in (
        (1, True, 1),
        (0xfe, True, 1),
        (0xff, True, 1),
        (0, False, 2),
    ):
        status[offset] = value
        await _handle_opener_message(Socket(), json.dumps({
            "method": "srvSetModuleStatus", "params": {
                "msgType": 17, "moduleType": 5, "portId": 7,
                "moduleMsg": base64.b64encode(status).decode(),
            },
        }), "fixture", store)
        assert getattr(device, field) is active
        assert getattr(device, other_field) is True
        assert len(ha.messages) == message_count
        assert ha.messages[-1]["method"] == "wskAttributeUpdateNtfy"
        assert ha.messages[-1]["params"][f"garageDoor_7.{attribute}"] == {"value": int(active)}


@pytest.mark.parametrize("index,value,expected", [
    (5, 1, {"door_state": "1", "door_state_raw": 1, "door_moving": False}),
    (5, 3, {"door_state": "3", "door_state_raw": 3, "door_moving": True}),
    (5, 0, {"door_state": "0", "door_state_raw": 0, "door_moving": False}),
    (5, 2, {"door_state": "2", "door_state_raw": 2, "door_moving": False}),
    (5, 9, {"door_state": "unknown", "door_state_raw": 9, "door_moving": False}),
    (7, 94, {"door_position": 94}),
    (7, 0, {"door_position": 0}),
    (7, 0xfe, {"door_position": 18}),
    (7, 0xff, {"door_position": 18}),
    (9, 81, {"door_position": 18, "max_door_position": 81}),
    (9, 0, {"max_door_position": 82}),
    (9, 0xfe, {"max_door_position": 82}),
    (9, 0xff, {"max_door_position": 82}),
])
async def test_sparse_door_status_never_infers_unknown_states(index, value, expected, tmp_path, monkeypatch):
    from server import state

    monkeypatch.setattr(state, "_STATE_FILE", str(tmp_path / "state.json"))
    store = StateStore()
    device = GarageDoorState(
        device_id="fixture", light_state=True, door_position=18, max_door_position=82,
    )
    store.add_device(device)
    data = bytearray([0xfe] * 14)
    data[index] = value
    await store.handle_device_push("fixture", {
        "msgType": 17, "moduleType": 5, "portId": 7,
        "moduleMsg": base64.b64encode(data).decode(),
    })
    for field, wanted in expected.items():
        assert getattr(device, field, "missing") == wanted
    assert device.light_state is True
    # Building the HA representation must also tolerate unknown direction/state.
    dtm = device.build_device_type_map()
    if "door_position" in expected:
        assert dtm["garageDoor_7"]["at"]["doorPosition"]["value"] == expected["door_position"]
    if "max_door_position" in expected:
        assert dtm["garageDoor_7"]["at"]["maxDoorPosition"]["value"] == expected["max_door_position"]
    if expected.get("door_state") == "unknown":
        assert dtm["garageDoor_7"]["at"]["doorState"]["value"] is None


async def test_position_waits_for_live_telemetry_after_restart(tmp_path, monkeypatch):
    from server import state

    state_file = tmp_path / "state.json"
    monkeypatch.setattr(state, "_STATE_FILE", str(state_file))
    state_file.write_text(json.dumps({"fixture": {
        "door_position": 81, "max_door_position": 93, "light_state": True,
        "battery_level": 100,
    }}))
    store = StateStore()
    device = GarageDoorState(device_id="fixture")
    store.add_device(device)
    await store.load_persisted()

    assert device.light_state is True
    assert device.door_position is None
    assert device.max_door_position is None
    assert device.battery_level is None


@pytest.mark.parametrize("module_type,port,data,field,expected", [
    (6, 8, b"\x64", "battery_level", 100),
    # Captured live 2026-12-13 ET with no battery fitted: signed -1, "no battery".
    (6, 8, b"\xff", "battery_level", -1),
    (6, 8, b"\x32", "battery_level", 50),
    (1, 3, b"\x01", "park_assist", True),
])
async def test_captured_accessory_status(module_type, port, data, field, expected, tmp_path, monkeypatch):
    from server import state

    monkeypatch.setattr(state, "_STATE_FILE", str(tmp_path / "state.json"))
    store = StateStore()
    device = GarageDoorState(device_id="fixture", battery_level=None)
    store.add_device(device)
    await store.handle_device_push("fixture", {
        "msgType": 17, "moduleType": module_type, "portId": port,
        "moduleMsg": base64.b64encode(data).decode(),
    })
    assert getattr(device, field) == expected


async def test_wifi_push_updates_state(tmp_path, monkeypatch):
    from server import state
    from server.routes import _handle_opener_message

    monkeypatch.setattr(state, "_STATE_FILE", str(tmp_path / "state.json"))
    store = StateStore()
    device = GarageDoorState(device_id="fixture")
    store.add_device(device)
    await _handle_opener_message(Socket(), json.dumps({
        "method": "wifiClientStatusSet", "params": {
            "rssi": -68, "ssid": "fixture-network", "ipAddr": "192.0.2.10",
        },
    }), "fixture", store)
    assert device.wifi_rssi == -68
    assert getattr(device, "wifi_ssid", None) == "fixture-network"
    assert device.wifi_ip == "192.0.2.10"
    wifi = next(v for k, v in device.build_device_type_map().items() if k.startswith("wifiModule"))
    assert wifi["at"]["ssid"]["value"] == "fixture-network"
    assert wifi["at"]["ipAddr"]["value"] == "192.0.2.10"


@pytest.mark.parametrize("module,attr,value,encoded", [
    ("garageDoor", "doorState", "1", "////Af8="),
    ("garageDoor", "doorState", "0", "////AP8="),
    ("garageDoor", "doorCommand", 0, "////AP8="),
    ("garageDoor", "doorCommand", 1, "////Af8="),
    ("garageDoor", "vacationMode", 1, "Af////8="),
    ("garageDoor", "vacationMode", 0, "AP////8="),
    ("garageDoor", "vacationMode", 2, None),
    ("fan", "speed", 3, None),
])
async def test_only_captured_commands_are_forwarded(module, attr, value, encoded):
    store = StateStore()
    initial_vacation_mode = attr == "vacationMode" and value == 0
    device = GarageDoorState(device_id="fixture", vacation_mode=initial_vacation_mode)
    store.add_device(device)
    socket = Socket()
    store.register_device_ws("fixture", socket)
    result = await store.apply_command("fixture", module, attr, value)
    assert result is (encoded is not None)
    assert len(socket.messages) == (1 if encoded else 0)
    if encoded:
        assert socket.messages[0]["params"] == {
            "msgType": 16, "moduleType": 5, "portId": 7,
            "moduleMsg": encoded, "topic": "fixture",
        }
    assert device.door_state == "0"
    assert device.fan_speed == 0
    assert device.vacation_mode is initial_vacation_mode


async def test_position_only_updates_broadcast_without_disk_write(tmp_path, monkeypatch):
    from server import state

    monkeypatch.setattr(state, "_STATE_FILE", str(tmp_path / "state.json"))
    store = StateStore()
    device = GarageDoorState(device_id="fixture")
    store.add_device(device)
    ha = Socket()
    store.add_ws_client(ha)
    writes = []
    real_persist = store._persist

    async def counting_persist():
        writes.append(1)
        await real_persist()

    monkeypatch.setattr(store, "_persist", counting_persist)

    await store.update_state("fixture", {"door_position": 40, "max_door_position": 81})
    assert (device.door_position, device.max_door_position) == (40, 81)
    assert writes == []
    assert ha.messages[-1]["method"] == "wskAttributeUpdateNtfy"

    await store.update_state("fixture", {"door_position": 81, "door_state": "1"})
    assert writes == [1]


@pytest.mark.parametrize("data", [b"\x65", b"\x80", b"\xfe"])
async def test_battery_out_of_range_is_ignored(data, tmp_path, monkeypatch):
    from server import state

    monkeypatch.setattr(state, "_STATE_FILE", str(tmp_path / "state.json"))
    store = StateStore()
    device = GarageDoorState(device_id="fixture", battery_level=75)
    store.add_device(device)
    await store.handle_device_push("fixture", {
        "msgType": 17, "moduleType": 6, "portId": 8,
        "moduleMsg": base64.b64encode(data).decode(),
    })
    assert device.battery_level == 75


def test_unknown_battery_and_rssi_are_not_invented():
    dtm = GarageDoorState(device_id="fixture").build_device_type_map()
    charger = next(v for k, v in dtm.items() if k.startswith("backupCharger"))
    wifi = next(v for k, v in dtm.items() if k.startswith("wifiModule"))
    assert charger["at"]["chargeLevel"]["value"] is None
    assert wifi["at"]["rssi"]["value"] is None
