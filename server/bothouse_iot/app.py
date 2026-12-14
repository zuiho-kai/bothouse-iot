"""设备服务 + bothouse 适配器：把板子接进 bothouse，当一个能收发文字和音频的外部平台。

    板子 ──小智协议(OTA+WS)──▶ XiaozhiServer ──▶ App ──bridge-protocol WS──▶ bothouse ──▶ 绑定项目的 bot
    板子说话：麦克风 Opus → BoardMic 切句 → 转文字（默认交 bothouse [speech]；它没配就退到本机 stt_command）→ message
    bot 回话：reply 文本 / audio → 声音（默认用 bothouse [tts] 发来的 audio；等不到就退到本机 tts_command）→ Opus → 对应板子

协议：bothouse bridge/docs/bridge-protocol.zh-CN.md（register / message / reply / audio / typing / ping）。
一块板绑一个角色、一个 bothouse 项目（配置 [[boards]]），消息里带 project 字段路由到那个项目。
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import uuid
from collections import defaultdict
from typing import Callable

import aiohttp

from . import speech
from .config import Config
from .control import LocalControl
from .dial import Dial
from .mic import BoardMic
from .release import DEFAULT_ASSET, ReleaseFirmware
from .wake import MUTE, PAUSE, UNMUTE, Words, sounds_like_suffix
from .xiaozhi import XiaozhiServer

CAPABILITIES = ["text", "audio", "typing"]
PING_SEC = 25.0               # 协议要求至少 30 秒一次
BACKOFF_MIN, BACKOFF_MAX = 1.0, 60.0   # 协议「断线重连」：起始 1 秒，最大 60 秒
QUIET_LOG_SEC = 600.0         # 一直连不上时，多久才再记一行（不刷屏）
PLAY_TIMEOUT_SEC = 180.0
AUDIO_WAIT_SEC = 20.0         # 回话到了以后等 bothouse [tts] 音频多久；等不到就退到本机合成
NO_STT_MARK = "[speech]"      # bothouse 没配 [speech] 时回的提示里带这个（MsgVoiceNotEnabled）
NOTICE_PREFIXES = ("🎙",)     # bothouse 转写时发的提示（正在转写 / 转写结果），不念出来
_FOOTER = re.compile(r"\n\s*\n\s*\*[^*\n]+\*\s*$")   # bothouse 回复末尾的状态脚注（*模型 · 额度 · 目录*）
_MD = re.compile(r"[*_`#>]+")


def speakable(text: str) -> str:
    """念给板子的文字：去掉 bothouse 的状态脚注和 Markdown 记号。"""
    return _MD.sub("", _FOOTER.sub("", text)).strip()


class App:
    def __init__(self, cfg: Config, log: Callable[[str], None] | None = None):
        self.cfg = cfg
        self.log = log or (lambda s: print(time.strftime("%H:%M:%S ") + s, flush=True))
        self.boards = cfg.by_role()
        self.control = LocalControl(self, cfg.control_socket) if cfg.control_socket else None
        self._play_epoch: dict[str, int] = defaultdict(int)
        self._speakers: list[asyncio.Task] = []
        self.wake = Words([(b.role, b.name) for b in cfg.boards])
        self.xz = XiaozhiServer({b.device: b.role for b in cfg.boards}, token=cfg.token, port=cfg.port, host=cfg.listen,
                                keys={b.device: b.key for b in cfg.boards if b.key}, require_key=cfg.require_key,
                                public_url=cfg.public_url, on_receipt=self._on_receipt, log=self.log)
        self.xz.on_notify = self._on_board_notify
        if cfg.firmware:
            self.xz.firmware = cfg.rel(cfg.firmware)
            self.xz.fw_asked_file = cfg.rel(cfg.data_dir) / "firmware-asked.txt"
        self.release: ReleaseFirmware | None = None
        if cfg.firmware_release:
            self.xz.fw_asked_file = cfg.rel(cfg.data_dir) / "firmware-asked.txt"
            self.release = ReleaseFirmware(cfg.firmware_release, cfg.firmware_asset or DEFAULT_ASSET,
                                           cfg.rel(cfg.data_dir) / "firmware", self._new_firmware, self.log)
        if cfg.require_key:
            for b in cfg.boards:
                if not b.key:
                    self.log(f"[xiaozhi] {b.role} 的板子没配 key，require_key 开着时它连不上（tools/board-nvs.py --ws-token-gen）")
        self.dial = Dial(self.xz, cfg, self.log)
        self.mic = BoardMic(self._on_utterance, self.log, on_voice_start=self._on_voice_start)
        self.xz.on_mic, self.xz.on_mic_end = self.mic.on_packet, self.mic.on_end
        self.loop: asyncio.AbstractEventLoop | None = None
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.registered = asyncio.Event()
        self._receipts: dict[str, asyncio.Future] = {}
        self._queues: dict[str, asyncio.Queue] = {}
        self._subtitle: dict[str, str] = defaultdict(str)
        self._busy: set[str] = set()      # 正在合成或播放的角色（表盘不在这期间回待机）
        self._stop = asyncio.Event()
        self._closed = False
        # 语音默认交给 bothouse；发现 bothouse 没配转写 / 合成时退到本机命令，直到下次重新注册
        self._local_stt = cfg.stt == "command"
        self._local_tts = cfg.tts == "command"
        self._last_wav: dict[str, bytes] = {}
        self._audio_wait: dict[str, asyncio.TimerHandle] = {}
        self._speaker_lock = asyncio.Lock()
        self._playing: tuple[str, str] | None = None
        self._playing_text = ""
        self._last_playback: tuple[str, float] | None = None
        self._muted = False
        self.sent: list[dict] = []        # 发给 bothouse 的消息（测试、排错用）

    # ---------- 起停 ----------
    async def run(self) -> None:
        try:
            await self.start_devices()
            if self.release is not None:
                asyncio.ensure_future(self.release.run(self._stop))
            await self._bothouse_loop()
        finally:
            await self.close()

    async def start_devices(self) -> None:
        self.loop = asyncio.get_running_loop()
        await self.xz.start()
        for role in self.boards:
            self._queues[role] = asyncio.Queue()
            self._speakers.append(asyncio.create_task(self._speaker(role)))
        if self.control:
            await self.control.start()

    def _new_firmware(self, path, tag: str) -> None:
        """Release 里有了新固件：换上，在线的板子各查一次（不一样就让它在空闲时升级）。"""
        self.xz.firmware = path
        self.log(f"[firmware] 用 {tag} 的固件给板子升级：{path.name}")
        self.xz.recheck_firmware()

    def stop(self) -> None:
        self._stop.set()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.stop()
        if self.control:
            await self.control.close()
        for speaker in self._speakers:
            speaker.cancel()
        await asyncio.gather(*self._speakers, return_exceptions=True)
        self._speakers.clear()
        if self.ws is not None:
            await self.ws.close()
        self.mic.close()
        await self.xz.close()

    # ---------- bothouse 连接 ----------
    async def _bothouse_loop(self) -> None:
        backoff, fails, last_log = BACKOFF_MIN, 0, 0.0
        headers = {"Authorization": f"Bearer {self.cfg.bothouse_token}"} if self.cfg.bothouse_token else {}
        async with aiohttp.ClientSession() as http:
            while not self._stop.is_set():
                try:
                    async with http.ws_connect(self.cfg.bothouse_url, headers=headers, heartbeat=None) as ws:
                        self.ws = ws
                        await ws.send_json({"type": "register", "platform": self.cfg.platform, "capabilities": CAPABILITIES,
                                            "metadata": {"description": "bothouse-iot device service",
                                                         "boards": [b.role for b in self.cfg.boards]}})
                        if fails:
                            self.log(f"[bothouse] 重新连上（之前连不上 {fails} 次）")
                        backoff, fails = BACKOFF_MIN, 0
                        await self._session(ws)
                    if not self._stop.is_set():
                        self.log("[bothouse] 连接断开，稍后重连")
                except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as e:
                    fails += 1
                    now = time.monotonic()
                    if fails == 1 or now - last_log >= QUIET_LOG_SEC:   # 第一次和之后每 10 分钟记一行
                        self.log(f"[bothouse] 连不上 {self.cfg.bothouse_url}：{e!r}（第 {fails} 次，按 1→60 秒退避重试，"
                                 f"{int(QUIET_LOG_SEC // 60)} 分钟内不再重复记）")
                        last_log = now
                finally:
                    self.ws = None
                    self.registered.clear()
                if self._stop.is_set():
                    break
                try:
                    await asyncio.wait_for(self._stop.wait(), backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(BACKOFF_MAX, backoff * 2)

    async def _session(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        pinger = asyncio.ensure_future(self._ping(ws))
        try:
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                        break
                    continue
                try:
                    d = json.loads(msg.data)
                except ValueError:
                    continue
                await self._from_bothouse(d)
        finally:
            pinger.cancel()

    async def _ping(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while not ws.closed:
            await asyncio.sleep(PING_SEC)
            await ws.send_json({"type": "ping", "ts": int(time.time() * 1000)})

    async def _from_bothouse(self, d: dict) -> None:
        t = d.get("type")
        if t == "register_ack":
            if d.get("ok"):
                self.registered.set()
                self._local_stt, self._local_tts = self.cfg.stt == "command", self.cfg.tts == "command"
                self.log(f"[bothouse] 注册成功：平台 {self.cfg.platform}，能力 {','.join(CAPABILITIES)}，"
                         f"板子 {', '.join(f'{b.role}→{b.project}' for b in self.cfg.boards) or '无'}")
            else:
                self.log(f"[bothouse] 注册被拒：{d.get('error')}")
            return
        if t == "pong":
            return
        role = self._role_of(d)
        if t == "reply":
            raw = str(d.get("content") or "")
            self.log(f"[bothouse] → {role}：{raw[:80]!r}")
            if role is None:
                return
            if raw.startswith(NOTICE_PREFIXES):
                if NO_STT_MARK in raw and not self._local_stt:
                    await self._stt_fallback(role)
                return
            text = speakable(raw)
            if not text:
                return
            if self._local_tts:
                self._queues[role].put_nowait((text, None))
            else:   # 声音等 bothouse [tts] 发来的 audio，文字先记下当字幕；等不到就本机合成
                self._subtitle[role] = (self._subtitle[role] + " " + text).strip()
                if role not in self._audio_wait:
                    self._audio_wait[role] = asyncio.get_running_loop().call_later(
                        AUDIO_WAIT_SEC, self._tts_fallback, role)
        elif t == "audio":
            if role is None:
                return
            data = base64.b64decode(d.get("data") or "")
            self.log(f"[bothouse] → {role}：音频 {len(data)} 字节（{d.get('format')}）")
            h = self._audio_wait.pop(role, None)
            if h is not None:
                h.cancel()
            if not self._local_tts and data:
                self._busy.add(role)
            self._queues[role].put_nowait((self._subtitle.pop(role, ""), data))
        elif t == "typing_start":
            if role is not None:
                self.dial.set(role, "thinking")
        elif t == "typing_stop":
            if role is not None and role not in self._busy and role not in self._audio_wait and self._queues[role].empty():
                self.dial.set(role, "idle")
        elif t == "error":
            self.log(f"[bothouse] 错误 {d.get('code')}：{d.get('message')}")
        else:
            self.log(f"[bothouse] 收到不处理的消息 {t}")

    def _tts_fallback(self, role: str) -> None:
        """回话到了 AUDIO_WAIT_SEC 秒还没等到 bothouse 的音频：当它没配 [tts]，改用本机合成。"""
        self._audio_wait.pop(role, None)
        text = self._subtitle.pop(role, "")
        cmd = speech.tts_cmd(self.cfg.tts_command)
        if not cmd:
            self.log(f"[speak] bothouse 没发来 {role} 的语音，本机也没有合成命令（配 speech.tts_command），这句只显示不念")
            return
        if not self._local_tts:
            self.log(f"[speak] {int(AUDIO_WAIT_SEC)} 秒没等到 bothouse 的语音（它可能没配 [tts]），改用本机合成：{cmd[0]}")
            self._local_tts = True
        if text:
            self._queues[role].put_nowait((text, None))

    async def _stt_fallback(self, role: str) -> None:
        """bothouse 回了「语音未启用」：它没配 [speech]，改用本机转写，并把刚才那句重转一次。"""
        if not self.cfg.stt_command:
            self.log("[mic] bothouse 没配 [speech]，本机也没有转写命令（配 speech.stt_command），板子说的话发不出去")
            return
        self.log(f"[mic] bothouse 没配 [speech]，改用本机转写：{self.cfg.stt_command[0]}")
        self._local_stt = True
        wav = self._last_wav.pop(role, None)
        if wav is not None:
            await self._utterance(role, wav)

    def _role_of(self, d: dict) -> str | None:
        ctx = d.get("reply_ctx")
        if ctx in self.boards:
            return ctx
        parts = str(d.get("session_key") or "").split(":")
        return parts[1] if len(parts) >= 3 and parts[1] in self.boards else None

    def session_key(self, role: str) -> str:
        return f"{self.cfg.platform}:{role}:{self.boards[role].device.replace(':', '')}"

    async def send_user(self, role: str, text: str = "", wav: bytes | None = None) -> bool:
        """板子这边说了一句：发给这块板绑定的项目。bothouse 没连上时丢掉并记一行。"""
        b = self.boards[role]
        m = {"type": "message", "msg_id": uuid.uuid4().hex, "session_key": self.session_key(role),
             "user_id": b.device.replace(":", ""), "user_name": f"{b.name}的板子", "content": text,
             "reply_ctx": role, "project": b.project}
        if wav is not None:
            m["audio"] = {"mime_type": "audio/wav", "format": "wav", "data": base64.b64encode(wav).decode(),
                          "duration": max(1, round((len(wav) - 44) / 32000))}
        if self.ws is None or self.ws.closed or not self.registered.is_set():
            self.log(f"[bothouse] 没连上，{role} 的板子这句丢掉")
            return False
        await self.ws.send_json(m)
        self.sent.append(m)
        self.dial.set(role, "thinking")
        what = text[:80] if text else f"语音 {len(wav or b'')} 字节"
        self.log(f"[bothouse] ← {role}（项目 {b.project}）：{what}")
        return True

    # ---------- 板子收音 ----------
    def _on_utterance(self, role: str, wav: bytes) -> None:
        """解码线程里调：转到事件循环处理。"""
        if self.loop is not None:
            asyncio.run_coroutine_threadsafe(self._utterance(role, wav), self.loop)

    def _on_voice_start(self) -> None:
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._interrupt_playback)

    def _interrupt_playback(self) -> None:
        if self._playing is None:
            return
        role, pid = self._playing
        self.log(f"[speak] 收到真人开口，打断 {role} 的播放")
        self.xz.stop_all()

    async def _utterance(self, role: str, wav: bytes) -> None:
        self.log(f"[mic] {role} 的板子说完一句（{(len(wav) - 44) / 32000:.1f} 秒）")
        heard_text = None
        if self.cfg.stt_command:
            try:
                heard_text = await asyncio.get_running_loop().run_in_executor(
                    None, speech.transcribe, self.cfg.stt_command, wav)
            except Exception as e:
                self.log(f"[mic] 本地口令转写失败：{e!r}")
        if heard_text and self._is_playback_echo(heard_text):
            self.log(f"[mic] 忽略 {role} 收到的播放回声")
            return
        if heard_text:
            command = self.wake.classify(heard_text, self._muted)
            if command.action == PAUSE:
                self.xz.stop_all()
                self.log("[voice] 口令：暂停")
                return
            if command.action == MUTE:
                self._muted = True
                self.xz.stop_all()
                self.log("[voice] 口令：闭麦")
                return
            if command.action == UNMUTE:
                self._muted = False
                self.log("[voice] 口令：开麦")
                return
            if self._muted:
                self.log("[voice] 闭麦中，忽略非控制口令")
                return
            if command.targets:
                target = command.targets[0]
                role = target
                self.log(f"[voice] 唤醒角色：{target}")
        if self._local_stt:
            if not heard_text:
                return self.log(f"[mic] {role} 这句没转出字")
            await self.send_user(role, text=heard_text)
        elif not self._muted:
            self._last_wav[role] = wav
            await self.send_user(role, wav=wav)

    def _is_playback_echo(self, text: str) -> bool:
        playback_text = self._playing_text
        if self._last_playback and time.monotonic() - self._last_playback[1] < 1.5:
            playback_text = self._last_playback[0]
        if not playback_text:
            return False
        return sounds_like_suffix(text, playback_text)

    # ---------- 放音 ----------
    def _on_board_notify(self, role: str | None, payload: dict) -> None:
        if role is None or payload.get("method") != "notifications/bothouse_touch":
            return
        params = payload.get("params") or {}
        key = params.get("key") if isinstance(params, dict) else None
        if not isinstance(key, int) or not 0 <= key < 6:
            self.log(f"[touch] 忽略 {role} 的无效触摸键事件")
            return
        self.log(f"[touch] {role} 键 {key} → conversation")

    def _on_receipt(self, pid: str, result: str, started=None) -> None:
        fut = self._receipts.get(pid)
        if fut is not None and not fut.done():
            fut.set_result(result)

    def stop_playback(self, role: str) -> None:
        self._play_epoch[role] += 1
        timer = self._audio_wait.pop(role, None)
        if timer:
            timer.cancel()
        self._subtitle.pop(role, None)
        queue = self._queues[role]
        while not queue.empty():
            queue.get_nowait()
        board = self.xz.by_role[role]
        self.xz.stop_board(board)
        if self._playing and self._playing[0] == role:
            play_id = self._playing[1]
            board.cancelled.add(play_id)
            self._on_receipt(play_id, "stopped")
        self._busy.discard(role)
        self.dial.set(role, "idle")

    async def _speaker(self, role: str) -> None:
        q = self._queues[role]
        while True:
            text, audio = await q.get()
            epoch = self._play_epoch[role]
            self._busy.add(role)
            try:
                if audio is None:
                    audio = await asyncio.get_running_loop().run_in_executor(
                        None, speech.synth, speech.tts_cmd(self.cfg.tts_command), text)
                if epoch == self._play_epoch[role]:
                    await self.play(role, text, audio)
            except Exception as e:
                self.log(f"[speak] {role} 这句没播成：{e!r}")
            if q.empty():
                self._busy.discard(role)
                self.dial.set(role, "idle")

    async def play(self, role: str, text: str, audio: bytes) -> str:
        """推一段音频（任何 ffmpeg 读得懂的格式）给 role 的板子，等它播完。返回回执。"""
        epoch = self._play_epoch[role]
        async with self._speaker_lock:
            if epoch != self._play_epoch[role]:
                return "stopped"
            pid = uuid.uuid4().hex
            fut = asyncio.get_running_loop().create_future()
            self._receipts[pid] = fut
            self._playing = (role, pid)
            self._playing_text = text
            try:
                env = await asyncio.get_running_loop().run_in_executor(None, self.dial.envelope, audio)
                if epoch != self._play_epoch[role]:
                    return "stopped"
                self.dial.set(role, "speaking", env)
                self.mic.muted.add(role)
                self.xz.send([{"role": role, "play_id": pid, "event": "start", "text": text},
                              {"role": role, "play_id": pid, "event": "audio", "data": base64.b64encode(audio).decode(),
                               "last": True}])
                r = await asyncio.wait_for(fut, PLAY_TIMEOUT_SEC)
            except asyncio.TimeoutError:
                r = "timeout"
            finally:
                self._receipts.pop(pid, None)
                self.mic.muted.discard(role)
                if self._playing == (role, pid):
                    self._last_playback = (self._playing_text, time.monotonic())
                    self._playing = None
                    self._playing_text = ""
                if self._queues.get(role, asyncio.Queue()).empty():
                    self._busy.discard(role)
                    self.dial.set(role, "idle")
            self.log(f"[speak] {role}：{r}（{text[:40]}）")
            return r
