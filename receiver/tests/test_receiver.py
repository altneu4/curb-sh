"""
Receiver tests that need no database: the wire-format decoder, the sample
flattening, and the HTTP app itself (with the DB layer swapped for fakes).

The app test deliberately goes through `with TestClient(app)`, which runs the
lifespan startup/shutdown -- that's what catches a FastAPI/Starlette upgrade
breaking how the app starts, not just how it handles a request.
"""

import struct
import zlib

import msgpack
import pytest
from fastapi.testclient import TestClient

from app import main
from app.db import repository
from app.protocol.compressed_message import DecodeError, decode


def encode_like_device(payload: dict) -> bytes:
    """Mirror of compressed-message.lua's create(): msgpack -> zlib -> CRC32 trailer."""
    compressed = zlib.compress(msgpack.packb(payload))
    return compressed + struct.pack(">I", zlib.crc32(compressed) & 0xFFFFFFFF)


SAMPLE_PAYLOAD = {
    "h": "hub-123",
    "s": [
        {
            "t": 1_700_000_000,
            "p": 60,
            "g": [
                {
                    "t": 1.2, "f": 60.0, "tg": 1.1, "v": 121.5, "ts": 1.1,
                    "c": [
                        {"i": 5.0, "w": 590.0, "var": 40.0, "p": 0.97},
                        "none",
                        {"i": 0.1, "w": -11.8, "var": 0.0, "p": 0.5},
                    ],
                },
            ],
        },
        {"p": 60, "g": []},  # no "t" -- deprecated format, must be skipped
    ],
}


# --- protocol -----------------------------------------------------------------

def test_decode_roundtrip():
    assert decode(encode_like_device(SAMPLE_PAYLOAD), verify_crc=True) == SAMPLE_PAYLOAD


def test_decode_rejects_bad_crc_when_verifying():
    raw = bytearray(encode_like_device(SAMPLE_PAYLOAD))
    raw[-1] ^= 0xFF
    with pytest.raises(DecodeError, match="CRC32 mismatch"):
        decode(bytes(raw), verify_crc=True)
    # ...but still decodes when CRC checking is off (the default).
    assert decode(bytes(raw)) == SAMPLE_PAYLOAD


@pytest.mark.parametrize("raw", [b"", b"abcd", b"not zlib at all!"])
def test_decode_rejects_garbage(raw):
    with pytest.raises(DecodeError):
        decode(raw)


# --- sample flattening -------------------------------------------------------

def test_build_sample_rows_skips_empty_clamps_and_untimestamped_samples():
    group_rows, circuit_rows = repository.build_sample_rows("SN1", SAMPLE_PAYLOAD["s"])
    assert len(group_rows) == 1
    # Circuit 1 is "none" and is skipped, but circuit 2 keeps its own index.
    assert [(r[2], r[3]) for r in circuit_rows] == [(0, 0), (0, 2)]
    # watts goes through untouched -- no unit conversion or PF correction.
    assert [r[5] for r in circuit_rows] == [590.0, -11.8]


# --- HTTP app ----------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    calls = {"pool": [], "devices": [], "samples": [], "diagnostics": []}

    async def fake_init_pool():
        calls["pool"].append("init")

    async def fake_close_pool():
        calls["pool"].append("close")

    async def fake_upsert_device(serial_number, hub_id=None, secret=None):
        calls["devices"].append((serial_number, hub_id, secret))

    async def fake_insert_samples(serial_number, samples):
        calls["samples"].append((serial_number, samples))

    async def fake_insert_diagnostics(serial_number, diag):
        calls["diagnostics"].append((serial_number, diag))

    monkeypatch.setattr(main, "init_pool", fake_init_pool)
    monkeypatch.setattr(main, "close_pool", fake_close_pool)
    monkeypatch.setattr(repository, "upsert_device", fake_upsert_device)
    monkeypatch.setattr(repository, "insert_samples", fake_insert_samples)
    monkeypatch.setattr(repository, "insert_diagnostics", fake_insert_diagnostics)

    with TestClient(main.app) as c:
        yield c, calls
    assert calls["pool"] == ["init", "close"], "lifespan startup/shutdown didn't run"


def test_healthz(client):
    c, _ = client
    assert c.get("/healthz").json() == {"ok": True}


def test_post_samples(client):
    c, calls = client
    r = c.post(
        "/v3/samples/SN1",
        content=encode_like_device(SAMPLE_PAYLOAD),
        auth=("SN1", "s3cret"),
    )
    assert r.status_code == 200
    assert r.json() == {"messages": 0}
    assert calls["devices"] == [("SN1", "hub-123", "s3cret")]
    assert calls["samples"] == [("SN1", SAMPLE_PAYLOAD["s"])]


def test_post_samples_bad_body_is_400(client):
    c, calls = client
    r = c.post("/v3/samples/SN1", content=b"garbage-garbage")
    assert r.status_code == 400
    assert calls["samples"] == []


def test_post_diagnostics(client):
    c, calls = client
    r = c.post("/v3/diagnostics/SN1", content=encode_like_device({"uptime": 42}))
    assert r.status_code == 200
    assert calls["diagnostics"] == [("SN1", {"uptime": 42})]


def test_stubs_never_queue_anything(client):
    c, _ = client
    assert c.get("/v3/hub_config/SN1").status_code == 204
    assert c.get("/v3/messages/SN1").json() == {"number_of_available_hub_messages": 0}
    assert c.post("/v3/messages/SN1", content=b"x").status_code == 201
