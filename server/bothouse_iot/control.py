"""Local control for a trusted bridge that authenticates the owner."""
from __future__ import annotations

import asyncio
import os
import socket
import time
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web

from .xiaozhi import VOLUME_MAX, VOLUME_MIN

if TYPE_CHECKING:
    from .app import App


FIELDS = {"source", "owner_id", "project", "request_id", "expires_at_ms", "role", "action"}
MAX_TTL_MS = 30_000


class LocalControl:
    def __init__(self, app: App, path: Path):
        self.app = app
        self.path = path
        self.seen: dict[str, int] = {}
        self.inode: int | None = None
        self.runner: web.AppRunner | None = None
        boards = app.cfg.boards
        if not path.is_absolute():
            raise ValueError("control.socket requires an absolute path")
        if not any(board.control_owner for board in boards):
            raise ValueError("control.enabled requires a board with control_owner")
        if len({board.device for board in boards}) != len(boards) or len(app.boards) != len(boards):
            raise ValueError("control requires unique devices and roles")
        for board in boards:
            if not board.device or not board.role:
                raise ValueError("control requires a device and role")
            if not isinstance(board.control_owner, str) or board.control_owner != board.control_owner.strip():
                raise ValueError("invalid control_owner")
            if board.control_owner and app.cfg.listen not in ("127.0.0.1", "::1") and not board.key:
                raise ValueError("control outside loopback requires a per-board key")

    async def start(self) -> None:
        directory = self.path.parent
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.stat()
        if directory.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("control requires a private directory owned by this user")
        service = web.Application(client_max_size=4096)
        service.router.add_post("/v1/control", self.handle)
        self.runner = web.AppRunner(service, access_log=None)
        await self.runner.setup()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(self.path))
            self.inode = self.path.lstat().st_ino
            self.path.chmod(0o600)
            listener.listen()
            await web.SockSite(self.runner, listener).start()
        except BaseException:
            listener.close()
            await self.close()
            raise

    async def close(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None
        if self.inode is not None:
            try:
                if self.path.lstat().st_ino == self.inode:
                    self.path.unlink()
            except FileNotFoundError:
                pass
            self.inode = None

    async def handle(self, request: web.Request) -> web.Response:
        invalid = web.json_response({"ok": False, "code": "invalid"}, status=400)
        if request.content_type != "application/json":
            return invalid
        try:
            data = await request.json()
        except (ValueError, LookupError, RecursionError):
            return invalid
        if not isinstance(data, dict):
            return invalid
        role = data.get("role")
        binding = self.app.boards.get(role) if isinstance(role, str) else None
        if (data.get("source") != "owner" or not binding or not binding.control_owner
                or not binding.project or data.get("project") != binding.project
                or data.get("owner_id") != binding.control_owner):
            return web.json_response({"ok": False, "code": "forbidden"}, status=403)
        action = data.get("action")
        request_id = data.get("request_id")
        expires = data.get("expires_at_ms")
        target = data.get("volume")
        if (not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 128
                or type(expires) is not int or action not in ("status", "set_volume", "stop")):
            return invalid
        if action == "set_volume":
            if type(target) is not int or not VOLUME_MIN <= target <= VOLUME_MAX or data.keys() != FIELDS | {"volume"}:
                return invalid
        elif data.keys() != FIELDS:
            return invalid

        def reply(code: str, status: int = 200, **values) -> web.Response:
            return web.json_response({"request_id": request_id, "role": role, "action": action,
                                      "ok": status == 200, "code": code, **values}, status=status)

        now = time.time_ns() // 1_000_000
        if not 0 < expires - now <= MAX_TTL_MS:
            return reply("expired", 400)
        self.seen = {key: until for key, until in self.seen.items() if until > now}
        if request_id in self.seen:
            return reply("duplicate", 409)
        self.seen[request_id] = now + MAX_TTL_MS
        server = self.app.xz
        board = server.by_role.get(role)
        if board is None or board.device != binding.device or not server.connected(board):
            return reply("offline", 503, online=False)
        if action == "stop":
            self.app.stop_playback(role)
            return reply("stopped_local", online=True, verified=False)
        previous = None
        try:
            async with asyncio.timeout((expires - now) / 1000):
                async with board.volume_lock:
                    previous = await server.read_volume(board)
                    if not server.connected(board):
                        return reply("offline", 503, online=False)
                    if previous is None:
                        return reply("unreadable", 502, online=True)
                    if action == "status":
                        return reply("ok", online=True, volume=previous, verified=True)
                    if time.time_ns() // 1_000_000 >= expires:
                        return reply("expired", 400)
                    actual = previous if previous == target else await server.write_and_read_volume(board, target)
                    if actual is None:
                        return reply("unknown", 502, online=server.connected(board), previous=previous)
                    if actual != target:
                        return reply("mismatch", 409, online=True, previous=previous, volume=actual)
                    return reply("ok", online=True, previous=previous, volume=actual, verified=True)
        except TimeoutError:
            return reply("timeout", 504, online=server.connected(board), previous=previous)
