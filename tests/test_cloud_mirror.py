"""Cloud mirror (beta): off by default, never disturbs local control.

All offline. The cloud is a fixture socket; no external service is used.
"""
import asyncio
import json
from collections import deque
from contextlib import asynccontextmanager

import pytest
from aiohttp import WSMessage, WSMsgType

from server.app import create_app
from server.main import _load_config
from server.models import GarageDoorState
from server.state import StateStore

DEVICE_ID = "GDO_TEST00001"
OPENER_HEADERS = {"x-tc-varname": DEVICE_ID, "x-tc-transform": "tti-gdo-rpc", "x-tc-apikey": "k"}
BASE_CONFIG = {
    "enforce_token": False,
    "cloud_poll": False,
    "opener_mode": "local",
    "devices": [{"device_id": DEVICE_ID, "name": "Test Garage"}],
}


class Socket:
    """Fixture WebSocket: scripted receives, recorded sends."""

    def __init__(self, messages=()):
        self.inbox: asyncio.Queue = asyncio.Queue()
        for message in messages:
            self.inbox.put_nowait(message)
        self.sent = []
        self.closed = False
        self.fail_send = False

    async def receive(self):
        return await self.inbox.get()

    async def send_str(self, text):
        if self.fail_send:
            raise ConnectionResetError("fixture send failure")
        self.sent.append(json.loads(text))

    async def close(self, **kwargs):
        self.closed = True


def text(payload):
    return WSMessage(WSMsgType.TEXT, json.dumps(payload), "")


def authorized():
    return text({"jsonrpc": "2.0", "method": "authorizedWebSocket",
                 "params": {"authorized": True, "socketId": "cloud"}})


async def settle(condition, rounds=200):
    for _ in range(rounds):
        if condition():
            return True
        await asyncio.sleep(0.005)
    return condition()


def fixture_connect(clouds, opened=None):
    """connect_cloud replacement handing out fixture cloud sockets in order."""
    clouds = deque(clouds)

    @asynccontextmanager
    async def connect(headers, cloud_ip):
        if opened is not None:
            opened.append((headers, cloud_ip))
        if not clouds:
            raise OSError("fixture: no cloud")
        cloud = clouds.popleft()
        if isinstance(cloud, Exception):
            raise cloud
        try:
            yield cloud
        finally:
            await cloud.close()

    return connect


# ---------------------------------------------------------------------------
# Off by default: config and existing responses are unchanged
# ---------------------------------------------------------------------------

def test_cloud_mirror_is_off_by_default(tmp_path, monkeypatch):
    for env in ("OPENER_MODE", "OPENER_CLOUD_RELAY_IP", "RYOBI_CLOUD_MIRROR",
                "RYOBI_CLOUD_MIRROR_STATUS_ONLY", "TTI_CLOUD_IP"):
        monkeypatch.delenv(env, raising=False)
    config = _load_config(str(tmp_path / "absent.yaml"))
    assert config["cloud_mirror"] is False
    assert config["cloud_mirror_status_only"] is False
    assert config["opener_mode"] == "local"


def test_addon_option_defaults_off():
    from pathlib import Path

    import yaml

    addon = yaml.safe_load((Path(__file__).resolve().parents[1] / "ryobi_gdo_local" / "config.yaml").read_text())
    assert addon["options"]["cloud_mirror"] is False
    assert addon["options"]["cloud_mirror_status_only"] is False
    assert addon["options"]["opener_mode"] == "auto"
    assert addon["options"]["cloud_relay"] is False


@pytest.mark.parametrize("value,expected", [
    ("true", True), ("1", True), ("on", True), ("false", False), ("0", False), ("nonsense", False),
])
def test_environment_turns_mirror_on_only_explicitly(value, expected, tmp_path, monkeypatch):
    monkeypatch.delenv("OPENER_MODE", raising=False)
    monkeypatch.delenv("OPENER_CLOUD_RELAY_IP", raising=False)
    monkeypatch.setenv("RYOBI_CLOUD_MIRROR", value)
    assert _load_config(str(tmp_path / "absent.yaml"))["cloud_mirror"] is expected


def test_yaml_string_is_not_truthy(tmp_path, monkeypatch):
    for env in ("OPENER_MODE", "OPENER_CLOUD_RELAY_IP", "RYOBI_CLOUD_MIRROR"):
        monkeypatch.delenv(env, raising=False)
    path = tmp_path / "config.yaml"
    path.write_text('cloud_mirror: "false"\n')
    assert _load_config(str(path))["cloud_mirror"] is False


@pytest.mark.parametrize("mode,relay", [("takeover", False), ("cloud", False), ("auto", True)])
def test_mirror_is_ignored_outside_local_mode(mode, relay, tmp_path, monkeypatch):
    monkeypatch.delenv("OPENER_CLOUD_RELAY_IP", raising=False)
    monkeypatch.setenv("OPENER_MODE", mode)
    monkeypatch.setenv("RYOBI_CLOUD_MIRROR", "true")
    monkeypatch.setenv("TTI_CLOUD_IP", "52.202.193.108")
    path = tmp_path / "config.yaml"
    path.write_text(f"cloud_relay: {str(relay).lower()}\n")
    config = _load_config(str(path))
    assert config["cloud_mirror"] is False


async def test_device_detail_unchanged_when_mirror_off(aiohttp_client):
    client = await aiohttp_client(await create_app(BASE_CONFIG))
    body = await (await client.get(f"/api/devices/{DEVICE_ID}")).json()
    assert set(body) == {"result", "server_type", "local_server"}


async def test_local_opener_never_contacts_cloud_when_off(aiohttp_client, monkeypatch):
    from server import mirror

    started = []
    monkeypatch.setattr(mirror.CloudMirror, "start", lambda self: started.append(self))
    client = await aiohttp_client(await create_app(BASE_CONFIG))
    ws = await client.ws_connect("/api/wsrpc", headers=OPENER_HEADERS)
    assert (await ws.receive_json(timeout=2))["method"] == "authorizedWebSocket"
    await ws.send_json({"jsonrpc": "2.0", "method": "wskServerRegister", "params": None})
    await asyncio.sleep(0.05)
    assert started == []
    await ws.close()


async def test_device_detail_reports_mirror_when_on(aiohttp_client):
    app = await create_app({**BASE_CONFIG, "cloud_mirror": True})
    client = await aiohttp_client(app)
    body = await (await client.get(f"/api/devices/{DEVICE_ID}")).json()
    assert body["cloud_mirror"]["enabled"] is True
    assert body["cloud_mirror"]["connected"] is False
    assert body["result"][0]["varName"] == DEVICE_ID


# ---------------------------------------------------------------------------
# Mirror behavior
# ---------------------------------------------------------------------------

def make_mirror(opener, clouds, **kwargs):
    from server.mirror import CloudMirror

    opened = []
    mirror = CloudMirror(opener, DEVICE_ID, {"x-tc-varname": DEVICE_ID},
                         cloud_ip="52.202.193.108",
                         connect=fixture_connect(clouds, opened), **kwargs)
    return mirror, opened


async def test_telemetry_up_and_registration_replayed(monkeypatch):
    opener = Socket()
    cloud = Socket([authorized()])
    mirror, opened = make_mirror(opener, [cloud])
    register = json.dumps({"jsonrpc": "2.0", "method": "wskServerRegister", "params": None})
    unit = json.dumps({"jsonrpc": "2.0", "method": "srvSetMasterUnitInfo", "params": {"portCount": 8}})
    mirror.from_opener(unit)
    mirror.from_opener(register)
    mirror.start()
    assert await settle(lambda: mirror.status.get("connected"))
    assert [m["method"] for m in cloud.sent] == ["srvSetMasterUnitInfo", "wskServerRegister"]
    status = {"jsonrpc": "2.0", "method": "srvSetModuleStatus", "params": {"moduleMsg": "AAAA"}}
    mirror.from_opener(json.dumps(status))
    assert await settle(lambda: len(cloud.sent) == 3)
    assert cloud.sent[-1] == status
    # The cloud's own authorization is never sent to the already-authorized opener.
    assert opener.sent == []
    assert opened[0][1] == "52.202.193.108"
    await mirror.stop()
    assert not opener.closed


async def test_app_command_reaches_opener_and_reply_goes_up():
    opener = Socket()
    command = {"jsonrpc": "2.0", "id": 77, "method": "gdoModuleCommand",
               "params": {"msgType": 16, "moduleType": 5, "portId": 7,
                          "moduleMsg": "////Af8=", "topic": DEVICE_ID}}
    cloud = Socket([authorized(), text(command)])
    mirror, _ = make_mirror(opener, [cloud])
    mirror.start()
    assert await settle(lambda: opener.sent)
    assert opener.sent == [command]
    mirror.from_opener(json.dumps({"jsonrpc": "2.0", "id": 77, "result": {}}))
    # A reply to a Home Assistant command (id 0) stays local.
    mirror.from_opener(json.dumps({"jsonrpc": "2.0", "id": 0, "result": {}}))
    assert await settle(lambda: any(m.get("id") == 77 for m in cloud.sent))
    await asyncio.sleep(0.02)
    assert not any(m.get("id") == 0 for m in cloud.sent)
    await mirror.stop()


async def test_status_only_drops_app_commands():
    opener = Socket()
    command = {"jsonrpc": "2.0", "id": 5, "method": "gdoModuleCommand",
               "params": {"moduleMsg": "////Af8=", "topic": DEVICE_ID}}
    cloud = Socket([authorized(), text(command)])
    mirror, _ = make_mirror(opener, [cloud], allow_commands=False)
    mirror.start()
    assert await settle(lambda: mirror.status.get("connected"))
    await asyncio.sleep(0.05)
    assert opener.sent == []
    await mirror.stop()


@pytest.mark.parametrize("payload", [
    {"method": "gdoModuleCommand", "params": {"moduleMsg": "////Af8=", "topic": "OTHER"}},
    {"method": "gdoModuleCommand", "params": "bad"},
    {"method": "somethingElse", "params": {}},
    ["not", "an", "object"],
])
async def test_unexpected_cloud_messages_never_reach_opener(payload):
    opener = Socket()
    cloud = Socket([authorized(), text(payload)])
    mirror, _ = make_mirror(opener, [cloud])
    mirror.start()
    assert await settle(lambda: mirror.status.get("connected"))
    await asyncio.sleep(0.05)
    assert opener.sent == []
    await mirror.stop()


@pytest.mark.parametrize("first", [
    [text({"method": "authorizedWebSocket", "params": {"authorized": False}})],
    [WSMessage(WSMsgType.CLOSE, None, "")],
    OSError("fixture: cloud unreachable"),
])
async def test_cloud_failure_retries_and_leaves_opener_alone(first, monkeypatch):
    from server import mirror as mirror_module

    sleeps = []
    real_sleep = asyncio.sleep

    async def fast_sleep(delay):
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(mirror_module.asyncio, "sleep", fast_sleep)
    opener = Socket()
    bad = first if isinstance(first, Exception) else Socket(first)
    good = Socket([authorized()])
    mirror, opened = make_mirror(opener, [bad, good])
    mirror.start()
    for _ in range(500):
        if mirror.status.get("connected"):
            break
        await real_sleep(0)
    assert mirror.status.get("connected") is True
    assert len(opened) == 2
    assert sleeps and sleeps[0] == mirror_module.BACKOFF_START
    assert not opener.closed and opener.sent == []
    await mirror.stop()


async def test_slow_cloud_drops_messages_instead_of_blocking(monkeypatch):
    from server import mirror as mirror_module

    monkeypatch.setattr(mirror_module, "QUEUE_SIZE", 3)
    opener = Socket()
    mirror, _ = make_mirror(opener, [])  # never started: nothing drains the queue
    for n in range(10):
        mirror.from_opener(json.dumps({"method": "srvSetModuleStatus", "params": {"n": n}}))
    assert mirror._queue.qsize() == 3
    assert mirror._dropped == 7
    mirror.from_opener("not json")
    mirror.from_opener("x" * 70000)
    assert mirror._queue.qsize() == 3


async def test_refuses_lan_address_for_cloud():
    from server.mirror import _resolve_cloud_ip

    with pytest.raises(ValueError):
        _resolve_cloud_ip("192.168.250.26")
    assert _resolve_cloud_ip("52.202.193.108") == "52.202.193.108"


async def test_failed_opener_send_does_not_break_mirror():
    opener = Socket()
    opener.fail_send = True
    command = {"jsonrpc": "2.0", "id": 1, "method": "gdoModuleCommand",
               "params": {"moduleMsg": "/wH///8=", "topic": DEVICE_ID}}
    cloud = Socket([authorized(), text(command)])
    mirror, _ = make_mirror(opener, [cloud])
    mirror.start()
    assert await settle(lambda: mirror.status.get("connected"))
    await asyncio.sleep(0.05)
    assert mirror.status.get("connected") is True
    await mirror.stop()


# ---------------------------------------------------------------------------
# End to end through the route: local control is identical with the mirror on
# ---------------------------------------------------------------------------

async def test_local_control_with_mirror_on_and_cloud_down(aiohttp_client, monkeypatch):
    from server import mirror as mirror_module

    attempts = []

    @asynccontextmanager
    async def no_cloud(headers, cloud_ip):
        attempts.append(cloud_ip)
        raise OSError("fixture: internet down")
        yield  # pragma: no cover

    monkeypatch.setattr(mirror_module, "connect_cloud", no_cloud)
    app = await create_app({**BASE_CONFIG, "cloud_mirror": True, "cloud_ip": "52.202.193.108"})
    client = await aiohttp_client(app)
    opener = await client.ws_connect("/api/wsrpc", headers=OPENER_HEADERS)
    assert (await opener.receive_json(timeout=2))["method"] == "authorizedWebSocket"
    await opener.send_json({"jsonrpc": "2.0", "method": "wskServerRegister", "params": None})
    assert await settle(lambda: attempts)

    ha = await client.ws_connect("/api/wsrpc")
    await ha.send_json({"jsonrpc": "2.0", "id": 9, "method": "gdoModuleCommand",
                        "params": {"topic": DEVICE_ID, "moduleType": 5, "moduleMsg": {"lightState": 1}}})
    frame = await opener.receive_json(timeout=2)
    assert frame["params"]["moduleMsg"] == "/wH///8="
    reply = await ha.receive_json(timeout=2)
    assert reply["id"] == 9 and reply["result"] == {"result": "OK"}
    body = await (await client.get(f"/api/devices/{DEVICE_ID}")).json()
    assert body["cloud_mirror"]["connected"] is False
    assert "fixture: internet down" in body["cloud_mirror"]["last_error"]
    await ha.close()
    await opener.close()
