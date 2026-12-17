"""Synthetic notification streams, with no Home Assistant or BLE adapter."""

import asyncio
import json
import sys
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bleak.exc import BleakError

# Load the protocol and client together without importing HA in __init__.py.
package = ModuleType("wallbox_test_ble")
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components/wallbox_ble")]
sys.modules[package.__name__] = package
bapi = import_module("wallbox_test_ble.bapi")
PULSAR_MAX_LAYOUT = bapi.PULSAR_MAX_LAYOUT
ResponseParser = bapi.ResponseParser
WallboxBleClient = import_module("wallbox_test_ble.client").WallboxBleClient


@pytest.mark.parametrize("cuts", [(120,), (90, 120)])
@pytest.mark.parametrize("copies", [1, 2])
def test_fragmented_reads(cuts, copies):
    obj = {"id": 1, "r": {"st": 0, "cp": 0, "text": ""}}
    obj["r"]["text"] = "x" * (136 - len(json.dumps(obj)))
    data = json.dumps(obj).encode()
    chunks = [data[i:j] for i, j in zip((0, *cuts), (*cuts, len(data)))]
    parser = ResponseParser()
    parser.reset(read_id=1)
    assert [r for part in chunks for _ in range(copies) for r in parser.feed(part)] == [obj]


def test_legitimate_repetition_is_preserved():
    parser = ResponseParser()
    parser.reset(read_id=1)
    parts = [b'{"id":1,"r":"', b"abc", b"abc", b'"}']
    assert [r for part in parts for r in parser.feed(part)] == [{"id": 1, "r": "abcabc"}]


@pytest.mark.parametrize("rid", [b"2", b"true", b"1.0", b'"1"'])
def test_unrelated_or_invalid_id(rid):
    parser = ResponseParser()
    parser.reset(read_id=1)
    parts = [b'{"id":' + rid + b',"r":', b'{"st":0}}']
    assert not [r for part in parts for _ in range(2) for r in parser.feed(part)]


def test_incomplete_pair_does_not_dispatch():
    parser = ResponseParser()
    parser.reset(read_id=1)
    a, b = b'{"id":1,"r":', b'{"st":0}}'
    assert not [r for part in [a, a, b, b" "] for r in parser.feed(part)]


@pytest.fixture
def client():
    box = WallboxBleClient(SimpleNamespace(address="test"))
    box._client = SimpleNamespace(is_connected=True, write_gatt_char=AsyncMock())
    box._layout = PULSAR_MAX_LAYOUT
    box._connected = True
    return box


@pytest.mark.parametrize("met", ["read_pin", "set_pin", "w_cha", "s_alo"])
async def test_auth_and_writes_never_reconstructed(client, met):
    def notify(*args, **kwargs):
        for chunk in [b'{"id":1,"r":', b'{"st":0}}']:
            for _ in range(2):
                client._handle_notify(None, chunk)

    client._client.write_gatt_char.side_effect = notify
    with pytest.raises(BleakError, match="timeout"):
        await client.send(met, timeout=0.01)


async def test_partial_timeout_cannot_poison_next_read(client):
    write = client._client.write_gatt_char
    write.side_effect = lambda *a, **kw: client._handle_notify(None, b'{"id":1,"r":')
    with pytest.raises(BleakError, match="timeout"):
        await client.send("r_dat", timeout=0.01)
    assert not client._pending
    write.side_effect = lambda *a, **kw: client._handle_notify(None, b'{"id":2,"r":7}')
    assert await client.read("r_dat") == 7


@pytest.mark.parametrize(
    "old",
    [
        [b'{"id":1,"r":42}'],
        [b'{"id":1,', b'"r":42}'],
        [b'{"id":1,', b'{"id":1,', b'"r":42}', b'"r":42}'],
    ],
)
async def test_late_reply_before_paired_read(client, old):
    with pytest.raises(BleakError, match="timeout"):
        await client.send("r_dat", timeout=0.01)

    def notify(*args, **kwargs):
        for chunk in old + [b'{"id":2,"r":'] * 2 + [b'{"st":4}}'] * 2:
            client._handle_notify(None, chunk)

    client._client.write_gatt_char.side_effect = notify
    assert await client.send("r_dat", timeout=0.1) == {"id": 2, "r": {"st": 4}}


@pytest.mark.parametrize("rid", [b"true", b"1.0", b"[]"])
async def test_invalid_raw_id_cannot_confirm_write(client, rid):
    def notify(*args, **kwargs):
        client._handle_notify(None, b'{"id":' + rid + b',"r":7}')
        client._handle_notify(None, b'{"id":1,"r":8}')

    client._client.write_gatt_char.side_effect = notify
    assert (await client.send("w_cha", 1, timeout=0.1))["r"] == 8


async def test_disconnect_while_waiting_for_lock(client):
    write = client._client.write_gatt_char
    async with client._lock:
        task = asyncio.create_task(client.send("r_dat", timeout=0.1))
        await asyncio.sleep(0)
        await client.disconnect()
    with pytest.raises(BleakError, match="connected"):
        await task
    write.assert_not_awaited()
    assert not client._pending


async def test_cancelled_read_drops_partial_frame(client):
    started = asyncio.Event()

    def partial(*args, **kwargs):
        client._handle_notify(None, b'{"id":1,"r":')
        started.set()

    write = client._client.write_gatt_char
    write.side_effect = partial
    task = asyncio.create_task(client.read("r_dat"))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not client._pending
    write.side_effect = lambda *a, **kw: client._handle_notify(None, b'{"id":2,"r":8}')
    assert await client.read("r_dat") == 8


async def test_queued_write_does_not_move_to_replacement_connection(client):
    replacement = SimpleNamespace(is_connected=True, write_gatt_char=AsyncMock())
    async with client._lock:
        task = asyncio.create_task(client.send("s_alo", 120, timeout=0.1))
        await asyncio.sleep(0)
        client._client = replacement
    with pytest.raises(BleakError, match="connected"):
        await task
    replacement.write_gatt_char.assert_not_awaited()


async def test_disconnect_during_write_prevents_fallback(client):
    write = client._client.write_gatt_char

    async def disconnect(*args, **kwargs):
        await client.disconnect()
        raise BleakError("link lost")

    write.side_effect = disconnect
    with pytest.raises(BleakError, match="link lost"):
        await client.send("r_dat", timeout=0.1)
    write.assert_awaited_once()
    assert not client._pending
