"""xtool_wsv2: the V2 envelope, the parity handshake, button pairing and the heartbeat."""

import asyncio

import pytest

from backend.app.services import xtool_wsv2
from backend.app.services.xtool_wsv2 import (
    XtoolConnection,
    XtoolFileError,
    XtoolPairingFailed,
    XtoolPairingRequired,
    crc16,
    decode_frames,
    encode_frame,
    encode_json,
)
from backend.tests.unit.services.fake_xtool import PICTURE, SESSION, TOKEN, FakeXtool, state_report

# ------------------------------------------------------------------ framing


def test_crc16_is_crc16_arc():
    # The check value of CRC-16/ARC.
    assert crc16(b"123456789") == 0xBB3D


def test_encode_frame_layout():
    frame = encode_frame(b'{"a":1}')
    assert frame[:2] == b"\xba\xbe"
    assert int.from_bytes(frame[2:5], "big") == 7
    assert frame[5] == 4
    assert int.from_bytes(frame[6:8], "big") == crc16(b'{"a":1}')
    assert int.from_bytes(frame[8:10], "big") == crc16(frame[:8])
    assert frame[10:] == b'{"a":1}'


def test_encode_json_is_compact():
    assert encode_json({"a": 1, "b": "x"})[10:] == b'{"a":1,"b":"x"}'


def test_decode_frames_across_chunks_and_back_to_back():
    one, two = encode_frame(b"first"), encode_frame(b"second")
    stream = one + two
    frames, rest = decode_frames(stream[:13])
    assert frames == [] and rest == stream[:13]
    frames, rest = decode_frames(rest + stream[13:])
    assert frames == [(4, b"first"), (4, b"second")]
    assert rest == b""


def test_decode_frames_skips_a_corrupt_frame_and_resyncs():
    bad = bytearray(encode_frame(b"broken"))
    bad[-1] ^= 0xFF  # payload no longer matches its CRC
    frames, rest = decode_frames(b"\x00junk" + bytes(bad) + encode_frame(b"good"))
    assert frames == [(4, b"good")]
    assert rest == b""


def test_decode_frames_without_payload_crc():
    frame = encode_frame(b"nocrc", with_crc=False)
    assert frame[5] & 0x80 and frame[6:8] == b"\x00\x00"
    assert decode_frames(frame)[0] == [(4, b"nocrc")]


# ------------------------------------------------------------- connection


@pytest.fixture
async def device(monkeypatch):
    monkeypatch.setattr(xtool_wsv2, "SCHEME", "ws")
    fake = FakeXtool()
    await fake.start()
    yield fake
    await fake.stop()


async def test_open_with_a_known_token(device):
    conn = XtoolConnection("127.0.0.1", port=device.port, token=TOKEN)
    try:
        await conn.open()
        assert conn.ready
        parity = device.requests[0]
        assert parity["url"] == "/v1/user/parity"
        assert parity["data"]["userID"] == "mk-guest"
        assert parity["data"]["userKey"] == "bWFrZWJsb2NrLXh0b29s"
        assert parity["data"]["token"] == TOKEN
        answer = await conn.request("/v1/platform/device/state/sync", "POST")
        assert answer["curMode"]["mode"] == "Idle"
        # Every request after the handshake carries the session token.
        assert device.requests[-1]["sessionToken"] == SESSION
    finally:
        await conn.close()


async def test_unknown_client_is_told_to_pair(device):
    conn = XtoolConnection("127.0.0.1", port=device.port)
    with pytest.raises(XtoolPairingRequired):
        await conn.open()
    assert conn.closed.is_set()
    # Without a pairing timeout nobody waits for the button.
    assert "/v1/user/auth-status" not in device.urls()


async def test_pairing_waits_for_the_button(device):
    device.button_after_polls = 2
    conn = XtoolConnection("127.0.0.1", port=device.port)
    try:
        await conn.open(pair_timeout=10)
        assert conn.token == TOKEN
        assert device.urls().count("/v1/user/auth-status") == 2
    finally:
        await conn.close()


@pytest.mark.parametrize(("code", "reason"), [(410, "timeout"), (503, "blocked"), (409, "blocked")])
async def test_pairing_refused(device, code, reason):
    device.auth_status_code = code
    conn = XtoolConnection("127.0.0.1", port=device.port)
    with pytest.raises(XtoolPairingFailed) as info:
        await conn.open(pair_timeout=10)
    assert info.value.reason == reason


async def test_parity_blocked_outright(device):
    device.parity_code_without_token = 503
    conn = XtoolConnection("127.0.0.1", port=device.port)
    with pytest.raises(XtoolPairingFailed) as info:
        await conn.open(pair_timeout=10)
    assert info.value.reason == "blocked"


async def test_pushes_reach_the_handler(device):
    seen = []
    conn = XtoolConnection("127.0.0.1", port=device.port, token=TOKEN, on_push=seen.append)
    try:
        await conn.open()
        await device.push(state_report("WorkPlay", "t1"))
        for _ in range(50):
            if seen:
                break
            await asyncio.sleep(0.02)
        assert seen and seen[0]["data"]["/v1/platform/device/state"]["mode"] == "WorkPlay"
    finally:
        await conn.close()


async def test_heartbeat_keeps_an_answering_device(device, monkeypatch):
    monkeypatch.setattr(xtool_wsv2, "HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setattr(xtool_wsv2, "HEARTBEAT_TIMEOUT", 0.3)
    conn = XtoolConnection("127.0.0.1", port=device.port, token=TOKEN)
    try:
        await conn.open()
        await asyncio.sleep(0.5)
        assert conn.ready
    finally:
        await conn.close()


async def test_missing_heartbeat_closes_the_connection(device, monkeypatch):
    monkeypatch.setattr(xtool_wsv2, "HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setattr(xtool_wsv2, "HEARTBEAT_TIMEOUT", 0.2)
    device.answer_pings = False
    conn = XtoolConnection("127.0.0.1", port=device.port, token=TOKEN)
    await conn.open()
    await asyncio.wait_for(conn.wait_closed(), 2)
    assert "heartbeat" in (conn.close_reason or "")


async def test_device_closing_fails_waiting_requests(device):
    conn = XtoolConnection("127.0.0.1", port=device.port, token=TOKEN)
    await conn.open()
    await device.drop()
    await asyncio.wait_for(conn.wait_closed(), 2)
    with pytest.raises(ConnectionError):
        await conn.request("/v1/platform/device/state/sync", "POST")


# ------------------------------------------------------------ file_stream


async def test_a_file_comes_over_the_file_socket_a_window_at_a_time(device):
    conn = XtoolConnection("127.0.0.1", port=device.port, token=TOKEN)
    await conn.open()
    try:
        data = await conn.download_file("/tmp/far_1.jpg")
        assert data == PICTURE
        handshake = next(r for r in device.requests if r["url"] == xtool_wsv2.FILE_DOWNLOAD_URL)
        assert handshake["method"] == "PUT"
        assert handshake["data"]["filename"] == "/tmp/far_1.jpg"
        assert handshake["data"]["filetype"] == 5 and handshake["data"]["digesttype"] == 1
        channel = handshake["data"]["channel"]
        # The device allowed 1000-byte windows: each next one is asked at the bytes received.
        size = len(PICTURE)
        assert device.file_requests == [(channel, 0, 1000), (channel, 1000, 1000), (channel, 2000, size - 2000)]
        # The file socket is a second socket of the same session.
        assert device.file_socket_ids == device.instruction_ids[-1:]
        assert device.finished == [{"code": 0, "message": "file transfer finish", "channel": channel}]
        # The next download gets the next channel.
        await conn.download_file("/tmp/far_2.jpg")
        assert device.file_requests[-1][0] == channel + 1
    finally:
        await conn.close()


async def test_a_file_that_fails_its_md5_is_refused_without_a_finish(device):
    device.wrong_digest = True
    conn = XtoolConnection("127.0.0.1", port=device.port, token=TOKEN)
    await conn.open()
    try:
        with pytest.raises(XtoolFileError, match="MD5"):
            await conn.download_file("/tmp/far_1.jpg")
        assert device.finished == []
    finally:
        await conn.close()


async def test_a_file_bigger_than_allowed_is_not_fetched(device):
    conn = XtoolConnection("127.0.0.1", port=device.port, token=TOKEN)
    await conn.open()
    try:
        with pytest.raises(XtoolFileError, match="allowed"):
            await conn.download_file("/tmp/far_1.jpg", max_bytes=100)
        assert device.file_requests == []
    finally:
        await conn.close()


async def test_a_download_needs_a_connection():
    conn = XtoolConnection("127.0.0.1", port=1, token=TOKEN)
    with pytest.raises(ConnectionError):
        await conn.download_file("/tmp/far_1.jpg")
