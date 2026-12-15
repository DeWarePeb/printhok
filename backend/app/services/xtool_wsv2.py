"""xTool's V2 control protocol (TLS WebSocket), as the M2 laser speaks it.

The transport half of the ``xtool`` provider: one connection to the device's
instruction channel, with nothing of Printhok in it, so it can be tested on
its own. ``xtool_client.py`` builds the printer client on top.

Ported from the ``xtool`` Home Assistant integration
(https://github.com/thecodingdad/ha-xtool, MIT, Copyright (c) 2026
thecodingdad), ``custom_components/xtool/protocols/ws_v2/protocol.py``: the
frame envelope, the CRC, the parity handshake with button pairing and the
heartbeat. Its ``docs/PROTOCOL.md`` (section "M2 protocol") describes the
device side.

What goes over the wire:

- ``wss://<ip>:28900/websocket?id=<session>&function=instruction``, with the
  device's self-signed certificate and Studio's ``Origin: atomm://renderer``.
- Every JSON message in a 10-byte envelope: ``BA BE``, the payload length in
  3 bytes, the protocol type (4 = JSON; bit 7 set = no payload CRC), the
  CRC-16/ARC of the payload and the CRC-16/ARC of the first 8 header bytes.
- Requests ``{type:"request", method, url, params, data, timestamp,
  transactionId}``; the answer is ``type:"response"`` with the same
  ``transactionId`` (at the top or under ``data``), a ``code`` (0 = OK) and
  ``data``. Anything else that arrives is a push from the device.
- The first request has to be ``GET /v1/user/parity``. It answers with a
  ``sessionToken`` that goes on every later request, and the device may hand
  out a permanent ``token`` that this client must present next time. Code 406
  (or ``authState`` DENIED / WAITING_BUTTON_CONFIRM) means the device wants
  its button pressed; ``/v1/user/auth-status`` is then asked once a second
  until it answers 0 with the token, 410 (the device stopped waiting) or
  409 / 503 (pairing blocked, most often because another client polled).
- ``GET /v1/user/ping`` with the fixed transactionId 65510 every 3 s; no answer
  within 11 s and the connection counts as dead.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

PORT = 28900
# "ws" only for the fake device in the tests; the laser speaks TLS.
SCHEME = "wss"
PATH = "/websocket"
ORIGIN = "atomm://renderer"

HEARTBEAT_SECONDS = 3.0
HEARTBEAT_TIMEOUT = 11.0
REQUEST_TIMEOUT = 10.0
CONNECT_TIMEOUT = 15.0
AUTH_STATUS_TIMEOUT = 20.0

PING_URL = "/v1/user/ping"
PARITY_URL = "/v1/user/parity"
AUTH_STATUS_URL = "/v1/user/auth-status"

# Studio's guest identity and first-message key (base64 of "makeblock-xtool").
USER_ID = "mk-guest"
USER_KEY = "bWFrZWJsb2NrLXh0b29s"

PAIRING_REQUIRED = 406
PAIRING_TIMED_OUT = 410
PAIRING_BLOCKED = (409, 503)

PING_TRANSACTION_ID = 65510
TRANSACTION_ID_WRAP = 65500

FRAME_MAGIC = b"\xba\xbe"
FRAME_HEADER_LEN = 10
PROTOCOL_JSON = 4


# --------------------------------------------------------------- framing


def _crc16_table() -> list[int]:
    table = []
    for byte in range(256):
        crc = byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
        table.append(crc)
    return table


_CRC16_TABLE = _crc16_table()


def crc16(data: bytes) -> int:
    """CRC-16/ARC (poly 0xA001 reflected, init 0), as the device checks it."""
    crc = 0
    for b in data:
        crc = (_CRC16_TABLE[(crc ^ b) & 0xFF] ^ (crc >> 8)) & 0xFFFF
    return crc


def encode_frame(payload: bytes, protocol_type: int = PROTOCOL_JSON, with_crc: bool = True) -> bytes:
    """Wrap one payload in the device's envelope."""
    length = len(payload)
    if length > 0xFFFFFF:
        raise ValueError("payload too large for a V2 frame")
    header = bytearray(FRAME_HEADER_LEN)
    header[0:2] = FRAME_MAGIC
    header[2:5] = length.to_bytes(3, "big")
    header[5] = (protocol_type & 0x7F) | (0 if with_crc else 0x80)
    header[6:8] = (crc16(payload) if with_crc else 0).to_bytes(2, "big")
    header[8:10] = crc16(bytes(header[0:8])).to_bytes(2, "big")
    return bytes(header) + payload


def decode_frames(buffer: bytes) -> tuple[list[tuple[int, bytes]], bytes]:
    """Split ``buffer`` into complete frames and the unread tail.

    A frame with a bad header or payload CRC is skipped: the parser moves one
    byte on and looks for the next ``BA BE``, as the device's own parser does.
    """
    frames: list[tuple[int, bytes]] = []
    pos = 0
    n = len(buffer)
    while pos + FRAME_HEADER_LEN <= n:
        if buffer[pos] != 0xBA or buffer[pos + 1] != 0xBE:
            pos += 1
            continue
        length = int.from_bytes(buffer[pos + 2 : pos + 5], "big")
        total = FRAME_HEADER_LEN + length
        if pos + total > n:
            break
        if crc16(buffer[pos : pos + 8]) != int.from_bytes(buffer[pos + 8 : pos + 10], "big"):
            pos += 1
            continue
        type_byte = buffer[pos + 5]
        payload = buffer[pos + FRAME_HEADER_LEN : pos + total]
        if not type_byte & 0x80 and crc16(payload) != int.from_bytes(buffer[pos + 6 : pos + 8], "big"):
            pos += 1
            continue
        frames.append((type_byte & 0x7F, payload))
        pos += total
    return frames, buffer[pos:]


def encode_json(obj: dict[str, Any]) -> bytes:
    """JSON as Studio's ``JSON.stringify`` writes it (no spaces), in a frame."""
    return encode_frame(json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def response_transaction_id(event: dict[str, Any]) -> int | None:
    """The transactionId of a response, at the top or under ``data``."""

    def _coerce(value: Any) -> int | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and value.isdigit():
            return int(value)
        return None

    txn = _coerce(event.get("transactionId"))
    if txn is None and isinstance(event.get("data"), dict):
        txn = _coerce(event["data"].get("transactionId"))
    return txn


# ---------------------------------------------------------------- errors


class XtoolRequestError(RuntimeError):
    """The device answered a request with a non-zero code."""

    def __init__(self, method: str, url: str, code: Any, message: str) -> None:
        super().__init__(f"{method} {url}: code {code} ({message})")
        self.code = code
        self.message = message


class XtoolPairingRequired(ConnectionError):
    """The device does not know this client (any more): it has to be paired."""


class XtoolPairingFailed(ConnectionError):
    """Pairing was tried and did not happen: ``reason`` is timeout or blocked."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"pairing failed: {reason}")
        self.reason = reason


def is_auth_rejection(code: Any, message: Any) -> bool:
    """A reply saying this client is not, or no longer, authorized."""
    return code in (401, 403) or (code == -2 and "need user auth" in str(message).lower())


def _local_timezone() -> str:
    try:
        tz = datetime.now().astimezone().tzinfo
        return str(tz) if tz is not None else ""
    except Exception:  # noqa: BLE001 - only a hint for the device
        return ""


def _no_verify_ssl_context() -> ssl.SSLContext:
    """The device presents a self-signed certificate; there is nothing to verify it against."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


# ------------------------------------------------------------ connection


class XtoolConnection:
    """One instruction-channel connection, from handshake to close.

    Not reused: after ``closed`` is set, make a new one. Everything runs on the
    event loop that called ``open``.
    """

    def __init__(
        self,
        host: str,
        *,
        token: str = "",
        port: int = PORT,
        on_push: Callable[[dict[str, Any]], None] | None = None,
        scheme: str | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.token = token or ""
        self.on_push = on_push
        self._scheme = scheme or SCHEME
        self._session_id = uuid.uuid4().hex
        self._session_token = ""
        self._http: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._rx = bytearray()
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._ping: asyncio.Future[dict[str, Any]] | None = None
        self._txn = 0
        self._tasks: list[asyncio.Task] = []
        self._ready = False
        self.closed = asyncio.Event()
        self.last_message_at: float = 0.0
        self.close_reason: str | None = None

    @property
    def url(self) -> str:
        return f"{self._scheme}://{self.host}:{self.port}{PATH}?id={self._session_id}&function=instruction"

    @property
    def ready(self) -> bool:
        return self._ready and not self.closed.is_set()

    # -------------------------------------------------------------- open

    async def open(self, pair_timeout: float | None = None) -> dict[str, Any]:
        """Connect and run the parity handshake.

        With ``pair_timeout`` the device's request for a button press is
        waited out for that many seconds; without it, that request raises
        ``XtoolPairingRequired``. Returns the handshake answer; ``self.token``
        then holds the token the device wants to see next time.
        """
        self._http = aiohttp.ClientSession()
        try:
            self._ws = await asyncio.wait_for(
                self._http.ws_connect(
                    self.url,
                    ssl=_no_verify_ssl_context() if self._scheme == "wss" else False,
                    # ClientWSTimeout is an old-style attr.s class, whose keyword
                    # arguments the type checker cannot see; aiohttp takes them.
                    timeout=aiohttp.ClientWSTimeout(ws_close=5.0),  # pyright: ignore[reportCallIssue]
                    headers={"Origin": ORIGIN},
                    heartbeat=20.0,
                    max_msg_size=0,
                ),
                CONNECT_TIMEOUT,
            )
        except Exception as exc:
            await self.close(f"connect failed: {exc}")
            raise ConnectionError(f"could not connect to {self.host}:{self.port}: {exc}") from exc
        self.last_message_at = time.monotonic()
        self._tasks.append(asyncio.create_task(self._reader(), name=f"xtool-reader-{self.host}"))
        try:
            result = await self._parity(pair_timeout)
        except BaseException as exc:
            await self.close(f"handshake failed: {exc}")
            raise
        self._ready = True
        self._tasks.append(asyncio.create_task(self._heartbeat(), name=f"xtool-heartbeat-{self.host}"))
        return result

    async def _parity(self, pair_timeout: float | None) -> dict[str, Any]:
        data = {"userID": USER_ID, "userKey": USER_KEY, "timezone": _local_timezone(), "token": self.token}
        deadline = time.monotonic() + pair_timeout if pair_timeout else None
        try:
            result = await self.request(PARITY_URL, "GET", data=data, _handshake=True)
        except XtoolRequestError as exc:
            if exc.code == PAIRING_REQUIRED:
                if deadline is None:
                    raise XtoolPairingRequired("the device wants its button pressed to pair") from exc
                result = await self._await_button(deadline)
            elif exc.code in PAIRING_BLOCKED:
                raise XtoolPairingFailed("blocked") from exc
            else:
                raise
        auth_state = result.get("authState") if isinstance(result, dict) else None
        if auth_state in ("DENIED", "WAITING_BUTTON_CONFIRM"):
            if deadline is None:
                raise XtoolPairingRequired(f"parity: {auth_state}")
            result = await self._await_button(deadline)
        self._session_token = str(result.get("sessionToken") or "") if isinstance(result, dict) else ""
        token = str(result.get("token") or "") if isinstance(result, dict) else ""
        if token:
            self.token = token
        return result if isinstance(result, dict) else {}

    async def _await_button(self, deadline: float) -> dict[str, Any]:
        logger.info("xTool %s: waiting for the button press to pair", self.host)
        while time.monotonic() < deadline:
            await asyncio.sleep(1.0)
            if self.closed.is_set():
                raise ConnectionError("the device closed the connection while waiting for the button")
            try:
                result = await self.request(AUTH_STATUS_URL, "GET", timeout=AUTH_STATUS_TIMEOUT, _handshake=True)
            except XtoolRequestError as exc:
                if exc.code == PAIRING_TIMED_OUT:
                    raise XtoolPairingFailed("timeout") from exc
                if exc.code in PAIRING_BLOCKED:
                    raise XtoolPairingFailed("blocked") from exc
                continue
            except TimeoutError as exc:
                raise XtoolPairingFailed("timeout") from exc
            if isinstance(result, dict) and result.get("authState") in ("DENIED", "WAITING_BUTTON_CONFIRM"):
                continue
            return result if isinstance(result, dict) else {}
        raise XtoolPairingFailed("timeout")

    # ----------------------------------------------------------- request

    def _next_txn(self) -> int:
        self._txn = self._txn + 1 if self._txn < TRANSACTION_ID_WRAP else 1
        return self._txn

    async def request(
        self,
        url: str,
        method: str = "GET",
        *,
        params: dict[str, Any] | None = None,
        data: Any = None,
        timeout: float = REQUEST_TIMEOUT,
        _handshake: bool = False,
    ) -> Any:
        """Send one request and return the ``data`` of its answer."""
        if self._ws is None or self.closed.is_set():
            raise ConnectionError("not connected")
        if not _handshake and not self._ready:
            raise ConnectionError("handshake not finished")
        txn = self._next_txn()
        message: dict[str, Any] = {
            "type": "request",
            "method": method.upper(),
            "url": url,
            "params": params if params is not None else {},
            "data": data if data is not None else {},
            "timestamp": int(time.time() * 1000),
            "transactionId": txn,
        }
        if self._session_token:
            message["sessionToken"] = self._session_token
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[txn] = future
        try:
            await self._ws.send_bytes(encode_json(message))
            response = await asyncio.wait_for(future, timeout)
        except (TimeoutError, ConnectionError):
            raise
        except Exception as exc:
            raise ConnectionError(f"send failed: {exc}") from exc
        finally:
            self._pending.pop(txn, None)
        code = response.get("code", 0)
        if code not in (0, None):
            text = str(response.get("msg") or response.get("message") or "")
            if not _handshake and is_auth_rejection(code, text):
                raise XtoolPairingRequired(f"{method.upper()} {url}: {text or code}")
            raise XtoolRequestError(method.upper(), url, code, text)
        return response.get("data") or {}

    # ------------------------------------------------------------ loops

    async def _reader(self) -> None:
        ws = self._ws
        reason = "closed by the device"
        try:
            assert ws is not None
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    self._feed(msg.data)
                elif msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        event = json.loads(msg.data)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        self._dispatch(event)
                elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                    break
        except asyncio.CancelledError:
            reason = "closed"
            raise
        except Exception as exc:  # noqa: BLE001 - any read error ends this connection
            reason = f"read failed: {exc}"
        finally:
            self._fail_pending(ConnectionError(reason))
            if not self.closed.is_set():
                self._tasks.append(asyncio.get_running_loop().create_task(self.close(reason)))

    def _feed(self, chunk: bytes) -> None:
        self._rx.extend(chunk)
        frames, rest = decode_frames(bytes(self._rx))
        self._rx = bytearray(rest)
        for protocol_type, payload in frames:
            if protocol_type != PROTOCOL_JSON:
                continue
            try:
                event = json.loads(payload.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(event, dict):
                self._dispatch(event)

    def _dispatch(self, event: dict[str, Any]) -> None:
        self.last_message_at = time.monotonic()
        if event.get("type") == "response":
            txn = response_transaction_id(event)
            if txn == PING_TRANSACTION_ID:
                if self._ping is not None and not self._ping.done():
                    self._ping.set_result(event)
                return
            if txn is not None:
                future = self._pending.get(txn)
                if future is not None and not future.done():
                    future.set_result(event)
                return
        if self.on_push is not None:
            try:
                self.on_push(event)
            except Exception:  # noqa: BLE001 - a bad push must not end the connection
                logger.exception("xTool %s: push handler failed", self.host)

    async def _heartbeat(self) -> None:
        loop = asyncio.get_running_loop()
        while not self.closed.is_set():
            await asyncio.sleep(HEARTBEAT_SECONDS)
            if self._ws is None or self.closed.is_set():
                return
            message: dict[str, Any] = {
                "type": "request",
                "method": "GET",
                "url": PING_URL,
                "transactionId": PING_TRANSACTION_ID,
                "data": {},
                "params": {},
                "timestamp": int(time.time() * 1000),
            }
            if self._session_token:
                message["sessionToken"] = self._session_token
            self._ping = loop.create_future()
            try:
                await self._ws.send_bytes(encode_json(message))
                answer = await asyncio.wait_for(self._ping, HEARTBEAT_TIMEOUT)
            except TimeoutError:
                await self.close(f"no heartbeat answer within {HEARTBEAT_TIMEOUT:.0f}s")
                return
            except Exception as exc:  # noqa: BLE001
                await self.close(f"heartbeat failed: {exc}")
                return
            finally:
                self._ping = None
            if is_auth_rejection(answer.get("code"), answer.get("msg") or answer.get("message")):
                await self.close("the device no longer accepts this client")
                return

    def _fail_pending(self, exc: Exception) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(exc)
        self._pending.clear()
        if self._ping is not None and not self._ping.done():
            # Cancelled rather than failed: the heartbeat that waits on it is
            # being cancelled too, and nobody would read the exception.
            self._ping.cancel()

    # ------------------------------------------------------------ close

    async def close(self, reason: str = "closed") -> None:
        if self.closed.is_set():
            return
        self.close_reason = reason
        self._ready = False
        self.closed.set()
        current = asyncio.current_task()
        for task in self._tasks:
            if task is not current and not task.done():
                task.cancel()
        self._fail_pending(ConnectionError(reason))
        ws, http = self._ws, self._http
        self._ws = None
        self._http = None
        try:
            if ws is not None and not ws.closed:
                await ws.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if http is not None and not http.closed:
                await http.close()
        except Exception:  # noqa: BLE001
            pass
        logger.debug("xTool %s connection closed: %s", self.host, reason)

    async def wait_closed(self) -> None:
        await self.closed.wait()
