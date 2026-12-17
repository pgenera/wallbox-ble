"""Synthetic notification streams, with no Home Assistant or BLE adapter."""

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bleak.exc import BleakError

# Load the protocol and client together without importing HA in __init__.py.
package = ModuleType("wallbox_test_ble")
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components/wallbox_ble")]
sys.modules[package.__name__] = package
from wallbox_test_ble.bapi import PULSAR_MAX_LAYOUT, ResponseParser
from wallbox_test_ble.client import WallboxBleClient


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
