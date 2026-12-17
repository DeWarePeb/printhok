"""A fake xTool M2 on a local plain WebSocket, speaking the V2 envelope.

Enough of the device for the transport and client tests: the parity
handshake with and without a token, button pairing, the heartbeat, the M2
status routes and job control, the camera snap with its file_stream download,
and pushes sent on demand.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from aiohttp import WSMsgType, web

from backend.app.services import xtool_wsv2

TOKEN = "tok-printhok"
SESSION = "sess-1"
# A JPEG as far as anyone here looks: the start-of-image marker, then filler.
PICTURE = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 10


class FakeXtool:
    def __init__(self) -> None:
        self.mode = "Idle"
        self.task_id = ""
        self.single_time = "100"
        self.accept_token = TOKEN
        # Pairing: how many auth-status polls before the "button" is pressed,
        # or a code to refuse them with (410 timeout, 503 blocked).
        self.button_after_polls = 2
        self.auth_status_code = 0
        self.parity_code_without_token: int | None = None
        self.answer_pings = True
        self.requests: list[dict[str, Any]] = []
        self.controls: list[str] = []
        self.refuse_actions: set[str] = set()
        # The camera: what a snap returns, the window the download handshake
        # allows, how big each FILE_DATA packet is, and what was asked.
        self.picture = PICTURE
        self.packet_size = 1000
        self.chunk = 300
        self.wrong_digest = False
        self.snap_names: list[str] = []
        self.file_requests: list[tuple[int, int, int]] = []
        self.file_socket_ids: list[str] = []
        self.instruction_ids: list[str] = []
        self.finished: list[dict[str, Any]] = []
        self._auth_polls = 0
        self._ws: web.WebSocketResponse | None = None
        self._runner: web.AppRunner | None = None
        self.port = 0

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get(xtool_wsv2.PATH, self._handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001

    async def stop(self) -> None:
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        if self._runner is not None:
            await self._runner.cleanup()

    async def push(self, event: dict[str, Any]) -> None:
        assert self._ws is not None
        await self._ws.send_bytes(xtool_wsv2.encode_json(event))

    async def drop(self) -> None:
        if self._ws is not None:
            await self._ws.close()

    def urls(self) -> list[str]:
        return [r["url"] for r in self.requests]

    async def _handler(self, request: web.Request) -> web.WebSocketResponse:
        if request.query.get("function") == "file_stream":
            return await self._file_handler(request)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self._ws = ws
        self.instruction_ids.append(request.query.get("id", ""))
        buffer = b""
        async for msg in ws:
            if msg.type != WSMsgType.BINARY:
                continue
            buffer += msg.data
            frames, buffer = xtool_wsv2.decode_frames(buffer)
            for _type, payload in frames:
                req = json.loads(payload)
                answer = self._answer(req)
                if answer is not None:
                    await ws.send_bytes(xtool_wsv2.encode_json(answer))
        return ws

    async def _file_handler(self, request: web.Request) -> web.WebSocketResponse:
        """Answer each FILE_REQUEST with FILE_DATA packets of ``chunk`` bytes."""
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.file_socket_ids.append(request.query.get("id", ""))
        buffer = b""
        async for msg in ws:
            if msg.type != WSMsgType.BINARY:
                continue
            frames, buffer = xtool_wsv2.decode_frames(buffer + msg.data)
            for protocol_type, payload in frames:
                if protocol_type != xtool_wsv2.PROTOCOL_FILE_TRANSFER or payload[0] != xtool_wsv2.FILE_OP_REQUEST:
                    continue
                channel = payload[1]
                offset = int.from_bytes(payload[2:7], "big")
                window = int.from_bytes(payload[7:10], "big")
                self.file_requests.append((channel, offset, window))
                # A keep-alive first, as the device sends now and then.
                await ws.send_bytes(xtool_wsv2.encode_frame(b"\x82", xtool_wsv2.PROTOCOL_FILE_TRANSFER))
                end = offset + window
                while offset < end:
                    piece = self.picture[offset : min(end, offset + self.chunk)]
                    packet = bytes([xtool_wsv2.FILE_OP_DATA, channel]) + offset.to_bytes(5, "big") + piece
                    await ws.send_bytes(xtool_wsv2.encode_frame(packet, xtool_wsv2.PROTOCOL_FILE_TRANSFER))
                    offset += len(piece)
        return ws

    def _answer(self, req: dict[str, Any]) -> dict[str, Any] | None:
        url = req.get("url")
        txn = req.get("transactionId")
        if url == xtool_wsv2.PING_URL:
            if not self.answer_pings:
                return None
            return {"type": "response", "transactionId": txn, "code": 0, "data": {}}
        self.requests.append(req)
        code, data = 0, {}
        if url == xtool_wsv2.PARITY_URL:
            token = (req.get("data") or {}).get("token")
            if token and token == self.accept_token:
                data = {"sessionToken": SESSION, "token": TOKEN}
            elif self.parity_code_without_token is not None:
                code = self.parity_code_without_token
            else:
                code = 406
        elif url == xtool_wsv2.AUTH_STATUS_URL:
            self._auth_polls += 1
            if self.auth_status_code:
                code = self.auth_status_code
            elif self._auth_polls >= self.button_after_polls:
                data = {"sessionToken": SESSION, "token": TOKEN}
            else:
                data = {"authState": "WAITING_BUTTON_CONFIRM"}
        elif url == "/v1/platform/device/state/sync":
            data = {"curMode": {"mode": self.mode, "subMode": "", "taskId": self.task_id}}
        elif url == "/v1/project/peripheral/lid":
            data = {"state": False}
        elif url == "/v1/project/process/statistics":
            data = {"singleTime": self.single_time, "totalTime": "9000", "standbyTime": "100", "count": "4"}
        elif url == "/v1/platform/device/machine-info":
            data = {"sn": "MLMK-TEST", "deviceName": "xTool M2", "firmware": {"package_version": "40.141.015"}}
        elif url == "/v1/platform/camera/snap":
            name = (req.get("params") or {}).get("name", "")
            self.snap_names.append(name)
            data = {"filename": f"/tmp/{name}_1734000000.jpg"}
        elif url == xtool_wsv2.FILE_DOWNLOAD_URL:
            digest = hashlib.md5(self.picture).hexdigest()  # noqa: S324
            data = {
                "filesize": len(self.picture),
                "digesttype": 1,
                "digestdata": "0" * 32 if self.wrong_digest else digest,
                "packetsize": self.packet_size,
            }
        elif url == xtool_wsv2.FILE_FINISH_URL:
            self.finished.append(req.get("data") or {})
        elif url == "/v1/project/laser-head/info":
            data = {"type": "LASER", "power": 10}
        elif url == "/v1/project/device/control":
            action = (req.get("params") or {}).get("action")
            if action in self.refuse_actions:
                code = -1
            else:
                self.controls.append(action)
        return {"type": "response", "transactionId": txn, "code": code, "msg": "" if code == 0 else "no", "data": data}


def process_notice(action: str, task_id: str = "c0ffee00-1234") -> dict[str, Any]:
    return {
        "type": "request",
        "method": "NOTIFY-RECORD",
        "data": [{"name": "/v1/platform/device/process", "content": {"action": action, "taskId": task_id}}],
    }


def state_report(mode: str, task_id: str = "") -> dict[str, Any]:
    return {
        "type": "request",
        "method": "REPORT",
        "data": {"/v1/platform/device/state": {"mode": mode, "taskId": task_id}},
    }
