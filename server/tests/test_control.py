import asyncio
import sys
import tempfile
import time
import uuid
from pathlib import Path

import aiohttp
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from fake_board import FakeXiaozhi
from bothouse_iot.app import App
from bothouse_iot.config import Board, Config, load


@pytest.fixture
async def devices():
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        address = Path(directory) / "control.sock"
        board = Board(device="02:00:00:00:00:01", role="demo", project="sim", name="Demo", control_owner="owner-1")
        other = Board(device="02:00:00:00:00:02", role="other", project="other", name="Other")
        app = App(Config(path=address.parent / "sim.toml", listen="127.0.0.1", port=0,
                         boards=[board, other], control_socket=address))
        await app.start_devices()
        fake = FakeXiaozhi(f"http://127.0.0.1:{app.xz.port}/xiaozhi/ota/", device=board.device)
        try:
            await fake.connect()
            async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(address))) as client:
                async def call(action="status", **fields):
                    payload = dict(source="owner", owner_id="owner-1", project="sim", role="demo", action=action,
                                   request_id=uuid.uuid4().hex, expires_at_ms=time.time_ns() // 1_000_000 + 8000)
                    payload.update(fields)
                    async with client.post("http://localhost/v1/control", json=payload) as response:
                        result = await response.json()
                        assert result["ok"] == (response.status == 200)
                        return result

                yield app, fake, call
        finally:
            await fake.close()
            await app.close()
        assert not address.exists()


def test_disabled_and_explicit_binding(tmp_path):
    path = tmp_path / "sim.toml"
    path.write_text('[device]\nlisten="127.0.0.1"\n[[boards]]\nrole="demo"\nproject="sim"\ndevice="demo"\n')
    assert load(path).control_socket is None
    path.write_text(path.read_text() + f'[control]\nenabled=true\nsocket="{tmp_path}/control.sock"\n')
    with pytest.raises(ValueError, match="control_owner"):
        App(load(path))


async def test_restricted_entry(devices):
    app, fake, call = devices
    assert app.cfg.control_socket.stat().st_mode & 0o777 == 0o600
    async with aiohttp.ClientSession() as client:
        async with client.post(f"http://127.0.0.1:{app.xz.port}/v1/control", json={}) as response:
            assert response.status == 404
    for fields in ({"source": "viewer"}, {"owner_id": "other"}, {"role": "other"}, {"project": "other"}):
        assert (await call("set_volume", volume=30, **fields))["code"] == "forbidden"
    for bad in (-1, 101, True, 1.5, "30"):
        assert (await call("set_volume", volume=bad))["code"] == "invalid"
    assert (await call("set_volume", volume=30, step=5))["code"] == "invalid"
    assert (await call("set_volume", volume=30, expires_at_ms=1))["code"] == "expired"
    assert not fake.mcp_calls("self.audio_speaker.set_volume")


async def test_fresh_read_reversible_and_mismatch(devices):
    app, fake, call = devices
    assert (await call())["volume"] == 70
    fake.volume = 46
    result = await call("set_volume", volume=30, request_id="one")
    assert result["verified"] and result["previous"] == 46 and result["volume"] == fake.volume == 30
    assert (await call("set_volume", volume=20, request_id="one"))["code"] == "duplicate"
    assert (await call("set_volume", volume=result["previous"]))["volume"] == 46
    fake.ignore_volume_write = True
    result = await call("set_volume", volume=30)
    assert result["code"] == "mismatch" and result["volume"] == 46
    assert app.xz.volumes()["demo"] == 46


async def test_offline_never_replayed(devices):
    app, fake, call = devices
    await fake.close()
    assert (await call("set_volume", volume=10, request_id="lost"))["code"] == "offline"
    await fake.connect()
    assert (await call("set_volume", volume=10, request_id="lost"))["code"] == "duplicate"
    assert (await call())["volume"] == 70
    assert not fake.mcp_calls("self.audio_speaker.set_volume")


async def test_stop_preempts_volume_lock_and_cancels_pending_audio(devices):
    app, fake, call = devices
    board = app.xz.by_role["demo"]
    await app._from_bothouse({"type": "reply", "reply_ctx": "demo", "content": "pending"})
    assert "demo" in app._audio_wait
    async with board.volume_lock:
        app.xz.send([{"role": "demo", "play_id": "playing", "event": "start", "text": "demo"}])
        await asyncio.wait_for(fake.start_received.wait(), timeout=1)
        result = await asyncio.wait_for(call("stop"), timeout=1)
        assert result["code"] == "stopped_local" and not result["verified"]
        await asyncio.wait_for(fake.stop_received.wait(), timeout=1)
    assert board.play is None and "demo" not in app._audio_wait


async def test_cached_value_cannot_authorize_write(devices, monkeypatch):
    app, fake, call = devices
    assert (await call())["volume"] == 70
    monkeypatch.setattr("bothouse_iot.xiaozhi.MCP_TIMEOUT", 0.05)
    fake.mcp_answer = False
    assert (await call("set_volume", volume=30))["code"] == "unreadable"
    assert not fake.mcp_calls("self.audio_speaker.set_volume")
