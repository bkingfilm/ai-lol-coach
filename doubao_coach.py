"""豆包（火山引擎）端到端实时语音引擎 — AI 语音教练的国产供应商适配。

协议: wss://openspeech.bytedance.com/api/v3/realtime/dialogue 自定义二进制帧
文档: https://docs.volcengine.com/docs/6561/1594356
形态: push_to_talk 按键说话；战局数据通过 ChatRAGText 在每次提问后注入；
      主动提醒通过 ChatTextQuery 文本注入。国内直连，无需代理。
鉴权: 火山控制台的 App ID + Access Token（语音技术控制台，非方舟 ark- key）
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid

import keyboard
import sounddevice as sd
import websockets

from src.lol_coach_mcp import dragon
from src.lol_coach_mcp.server import call_tool
from voice_coach import (
    EXAMPLE_QUESTIONS,
    LOG,
    Player,
    build_instructions,
    pick_input_device,
)

DOUBAO_WS_URL = "wss://openspeech.bytedance.com/api/v3/realtime/dialogue"
MIC_RATE = 16000          # 豆包要求 16k int16 单声道输入
MIC_BLOCK = 320           # 20ms 一包
OUT_RATE = 24000          # 输出配置为 pcm_s16le 24k，与 Player 一致

DOUBAO_VOICES = [
    ("zh_female_vv_jupiter_bigtts", "vv — 女声·活泼灵动（默认）"),
    ("zh_female_xiaohe_jupiter_bigtts", "xiaohe — 女声·甜美台湾腔"),
    ("zh_male_yunzhou_jupiter_bigtts", "yunzhou — 男声·清爽沉稳"),
    ("zh_male_xiaotian_jupiter_bigtts", "xiaotian — 男声·清爽磁性"),
]

# ---------- 二进制帧编解码 ----------


def _frame(type_flags: int, serialization: int, event: int,
           payload: bytes, session_id: str | None = None) -> bytes:
    parts = [bytes([0x11, type_flags, serialization << 4, 0x00]),
             event.to_bytes(4, "big")]
    if session_id is not None:
        sid = session_id.encode()
        parts += [len(sid).to_bytes(4, "big"), sid]
    parts += [len(payload).to_bytes(4, "big"), payload]
    return b"".join(parts)


def json_frame(event: int, obj: dict, session_id: str | None = None) -> bytes:
    return _frame(0x14, 1, event, json.dumps(obj, ensure_ascii=False).encode(), session_id)


def audio_frame(audio: bytes, session_id: str) -> bytes:
    return _frame(0x24, 0, 200, audio, session_id)


def parse_frame(frame: bytes) -> dict:
    """解析服务端帧，返回 {event, msg_type, payload(bytes|dict)}。"""
    out: dict = {"msg_type": frame[1] >> 4, "event": None, "payload": None}
    flags = frame[1] & 0x0F
    serialization = frame[2] >> 4
    pos = 4
    if out["msg_type"] == 0xF:  # 错误帧: code + payload
        out["code"] = int.from_bytes(frame[pos:pos + 4], "big")
        pos += 4
        size = int.from_bytes(frame[pos:pos + 4], "big")
        pos += 4
        try:
            out["payload"] = json.loads(frame[pos:pos + size])
        except Exception:
            out["payload"] = {"error": frame[pos:pos + size].decode("utf-8", "replace")}
        return out
    if flags & 0x04:
        out["event"] = int.from_bytes(frame[pos:pos + 4], "big")
        pos += 4
    if out["event"] is not None and out["event"] >= 50:  # 连接/会话类事件带 id 字段
        id_len = int.from_bytes(frame[pos:pos + 4], "big")
        pos += 4 + id_len
    size = int.from_bytes(frame[pos:pos + 4], "big")
    pos += 4
    payload = frame[pos:pos + size]
    if serialization == 1 and payload:
        try:
            out["payload"] = json.loads(payload)
        except Exception:
            out["payload"] = payload
    else:
        out["payload"] = payload
    return out


# ---------- 引擎 ----------


class DoubaoCoach:
    """接口与 voice_coach.VoiceCoach 对齐: run() / stop() / log / proactive / player.gain。"""

    def __init__(
        self,
        app_id: str,
        access_key: str,
        *,
        voice: str = "zh_female_vv_jupiter_bigtts",
        style: str = "复杂",
        gain: float = 2.5,
        ptt_scan: int = 41,
        input_device: int | None = None,
        output_device: int | None = None,
        proactive: bool = True,
        log=None,
    ) -> None:
        self.app_id = app_id
        self.access_key = access_key
        self.voice = voice
        self.instructions = build_instructions(style)
        self.gain = gain
        self.ptt_scan = ptt_scan
        self.input_device = input_device
        self.output_device = output_device
        self.proactive = proactive
        self.log = log or LOG

        self.loop: asyncio.AbstractEventLoop | None = None
        self.ws = None
        self.session_id = ""
        self.player: Player | None = None
        self.recording = False
        self.ptt_down = False
        self.responding = False
        self._responding_since = 0.0
        self.peak_level = 0
        self.mic_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._stopping = False
        self._hooks: list = []
        self._pending_task: asyncio.Task | None = None

    # ---------- 热键 ----------

    def _submit(self, coro) -> None:
        """安全地把协程投递到引擎事件循环，循环已关闭时静默丢弃，绝不炸掉键盘监听线程。"""
        if self.loop is None or self.loop.is_closed():
            coro.close()
            return
        try:
            asyncio.run_coroutine_threadsafe(coro, self.loop)
        except RuntimeError:
            coro.close()

    def _on_ptt_press(self, event) -> None:
        if self.ptt_down:
            return
        self.ptt_down = True
        self._submit(self._start_talking())

    def _on_ptt_release(self, event) -> None:
        self.ptt_down = False
        self._submit(self._stop_talking())

    async def _start_talking(self) -> None:
        if self.ws is None:
            self.log("（还没连上服务器，稍等两秒再按）")
            return
        if self.responding:
            await self._send(json_frame(515, {}, self.session_id))  # ClientInterrupt
            self.responding = False
        if self.player:  # 无论何时按下热键，立即掐断正在播放的语音
            self.player.clear()
        self.peak_level = 0
        self.recording = True
        self.log("● 录音中…")

    async def _stop_talking(self) -> None:
        try:
            self.recording = False
            if self.ws is None:
                return
            while not self.mic_queue.empty():
                await self._send(audio_frame(self.mic_queue.get_nowait(), self.session_id))
            if self.peak_level < 300:
                self.log("⚠ 几乎没收到声音（麦克风可能没开/离太远）。")
            await self._send(json_frame(400, {}, self.session_id))  # EndASR
            self.log("… 思考中")
            # 后台预取最新战局，注入时会等它完成（修复：识别比抓数据快导致注入扑空）
            self._pending_task = asyncio.ensure_future(
                asyncio.to_thread(self._fetch_context))
        except Exception as exc:
            self.log(f"[发送异常] {exc!r}")

    @staticmethod
    def _fetch_context() -> dict | None:
        """按阶段抓当下最有用的数据。国服对局内 2999 不可用，退回 LCU 阵容。"""
        try:
            state = call_tool("get_live_game_summary", {})
            if state.get("liveGame"):
                return state  # 外服/接口可用时有完整实时数据
            if state.get("phase") == "in_game":
                return call_tool("get_ingame_lineup", {})  # 国服对局：只有阵容
            if state.get("phase") == "champ_select":
                return call_tool("get_champion_select", {})
            report = call_tool("get_last_game_report", {})  # 结算页/大厅：刚打完那局的赛后报告
            ago = ((report or {}).get("lastGame") or {}).get("endedMinutesAgo")
            if ago is not None and ago <= 60:
                return report
            return state
        except Exception:
            return None

    # ---------- 数据注入 ----------

    @staticmethod
    def _compact_state(state: dict) -> str:
        text = json.dumps(state, ensure_ascii=False)
        if len(text) > 3600:  # ChatRAGText 上限 4K 字符，留余量
            live = (state or {}).get("liveGame") or {}
            live.pop("recentEvents", None)
            text = json.dumps(state, ensure_ascii=False)[:3600]
        return text

    async def _inject_rag(self) -> None:
        task = getattr(self, "_pending_task", None)
        self._pending_task = None
        state: dict | None = None
        if task is not None:
            try:
                state = await asyncio.wait_for(task, timeout=6)  # 等数据抓完再注入
            except Exception:
                state = None
        if not state:
            self.log("（战局数据没抓到，本次按普通聊天回答）")
            return
        live = state.get("liveGame") or {}
        seconds = live.get("gameTimeSec") or 0
        if seconds:
            stamp = f"游戏时间{int(seconds // 60)}分{int(seconds % 60):02d}秒"
        elif state.get("myTeam") is not None:  # 国服对局阵容
            stamp = "对局中(仅阵容,无实时数据)"
        elif state.get("champSelect"):
            stamp = "选人阶段"
        else:
            stamp = f"当前阶段{state.get('phase', '未知')}"
        content = self._compact_state(state)
        if state.get("myTeam") is not None:  # 国服对局阵容（无实时数据）
            content = ("注意：这是国服对局，你能看到双方英雄阵容，但拿不到实时KDA/经济/血量。"
                       "实时战况让玩家口述，绝不编造具体数字，基于阵容给建议。\n" + content)
        rag = json.dumps(
            [{
                "title": f"当前最新实时数据 {stamp} 版本{dragon.version() or '未知'}",
                "content": content,
            }],
            ensure_ascii=False,
        )
        await self._send(json_frame(502, {"external_rag": rag}, self.session_id))  # ChatRAGText

    async def _speak_proactively(self, prompt: str, state: dict | None = None) -> None:
        brief = ""
        if state and state.get("liveGame"):
            live = state["liveGame"]
            seconds = live.get("gameTimeSec") or 0
            brief = (f"（当前游戏时间{int(seconds // 60)}分{int(seconds % 60):02d}秒，"
                     f"你方{json.dumps((live.get('localPlayer') or {}).get('championName'), ensure_ascii=False)}）")
        await self._send(
            json_frame(501, {"content": f"[系统主动提醒，非玩家提问]{brief} {prompt}"},
                       self.session_id)
        )

    async def _watcher(self) -> None:
        was_in_game = False
        miss_count = 0
        announced: set = set()
        last_speak = 0.0
        while True:
            await asyncio.sleep(20)
            if self.responding and time.monotonic() - self._responding_since > 45:
                self.responding = False
                if self.player:
                    self.player.clear()
                self.log("⚠ 回答超时已重置，请再问一次。")
            if self.ws is None or not self.proactive:
                continue
            try:
                state = await asyncio.to_thread(call_tool, "get_live_game_summary", {})
            except Exception:
                continue
            live = (state or {}).get("liveGame")
            prompts: list[str] = []
            if live and not was_in_game:
                announced.clear()
                prompts.append(
                    "对局刚开始。三句话以内打招呼：说明你全程盯着实时战局，"
                    "并明确告诉玩家开局就可以问你「这局应该怎么打」和「如何出装」，祝上分。"
                )
            if live:
                was_in_game = True
                miss_count = 0
            elif was_in_game:
                # 对局结束（连续两次确认，防实时接口瞬断误判）→ 重开会话清空上一局记忆
                miss_count += 1
                if miss_count >= 2:
                    was_in_game = False
                    miss_count = 0
                    self.log("对局已结束，教练记忆已重置，下一局全新开始。")
                    try:
                        if self.ws is not None:
                            await self.ws.close()
                    except Exception:
                        pass
                    continue
            if live:
                game_time = live.get("gameTimeSec") or 0
                if game_time and 250 <= game_time <= 300 and "first_dragon" not in announced:
                    announced.add("first_dragon")
                    prompts.append("第一条小龙 5 分钟就刷，提醒玩家提前准备。")
                for ev in live.get("recentEvents") or []:
                    ev_type, ev_time = ev.get("type"), ev.get("timeSec")
                    if ev_time is None:
                        continue
                    if ev_type == "DragonKill":
                        respawn, name = ev_time + 300, "小龙"
                    elif ev_type == "BaronKill":
                        respawn, name = ev_time + 360, "男爵"
                    else:
                        continue
                    remain = respawn - game_time
                    key = (ev_type, int(ev_time))
                    if 30 <= remain <= 80 and key not in announced:
                        announced.add(key)
                        prompts.append(f"{name}大约 {int(remain)} 秒后刷新，提醒玩家提前准备。")
            now = time.monotonic()
            if prompts and not self.recording and not self.responding and now - last_speak > 45:
                last_speak = now
                await self._speak_proactively(prompts[0], state)

    # ---------- 收发 ----------

    async def _send(self, frame: bytes) -> None:
        if self.ws is not None:
            try:
                await asyncio.wait_for(self.ws.send(frame), timeout=5)
            except asyncio.TimeoutError:
                self.log("[发送超时] 网络可能已断，等待自动重连…")

    def _mic_callback(self, indata, frames, time_info, status) -> None:
        if self.recording and self.loop is not None:
            data = bytes(indata)
            samples = memoryview(data).cast("h")
            step = max(1, len(samples) // 50)
            for i in range(0, len(samples), step):
                v = abs(samples[i])
                if v > self.peak_level:
                    self.peak_level = v
            self.loop.call_soon_threadsafe(self.mic_queue.put_nowait, data)

    async def _mic_sender(self) -> None:
        while True:
            chunk = await self.mic_queue.get()
            if self.recording:
                await self._send(audio_frame(chunk, self.session_id))

    async def _receiver(self) -> None:
        async for raw in self.ws:
            if isinstance(raw, str):
                continue
            try:
                msg = parse_frame(raw)
            except Exception:
                continue
            event, payload = msg.get("event"), msg.get("payload")
            if msg.get("msg_type") == 0xF:
                self.log(f"[错误 {msg.get('code')}] {payload}")
                continue
            if event == 352 and isinstance(payload, (bytes, bytearray)):  # TTSResponse
                if self.player:
                    self.player.feed(bytes(payload))
            elif event == 150:  # SessionStarted
                self.log("✔ 已连接豆包，按住热键说话，松开等回答。")
                self.log(EXAMPLE_QUESTIONS)
            elif event == 451 and isinstance(payload, dict):  # ASRResponse
                results = payload.get("results") or []
                if results and not results[0].get("is_interim"):
                    self.log(f"你: {results[0].get('text', '')}")
            elif event == 459:  # ASREnded
                if isinstance(payload, dict) and payload.get("no_content"):
                    self.log("⚠ 服务端没听清你的话（大概率是麦克风没收到声音），"
                             "去面板「麦克风」下拉里换一个再试。")
                    continue
                await self._inject_rag()
            elif event == 350 and isinstance(payload, dict):  # TTSSentenceStart
                self.responding = True
                self._responding_since = time.monotonic()
                text = payload.get("text", "")
                if text:
                    self.log(f"教练: {text}")
            elif event == 359:  # TTSEnded
                self.responding = False
            elif event in (153, 51, 599) and isinstance(payload, dict):
                self.log(f"[错误] {payload.get('error') or payload.get('message') or payload}")
            elif event in (150, 152, 154, 251, 351, 352, 450, 550, 553, 559):
                pass  # 已处理或无需展示的事件（154=每轮用量统计，无需打扰用户）
            elif event is not None and not isinstance(payload, (bytes, bytearray)):
                # 未知事件全部打出来，便于排查豆包线问题
                self.log(f"[豆包事件 {event}] {json.dumps(payload, ensure_ascii=False)[:200]}")

    def stop(self) -> None:
        self._stopping = True
        if self.loop is not None:
            def _cancel() -> None:
                for task in asyncio.all_tasks(self.loop):
                    task.cancel()
            self.loop.call_soon_threadsafe(_cancel)

    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.player = Player(gain=self.gain, device=self.output_device)

        input_dev = self.input_device if self.input_device is not None else pick_input_device()
        mic = sd.RawInputStream(
            samplerate=MIC_RATE, channels=1, dtype="int16",
            blocksize=MIC_BLOCK, device=input_dev, callback=self._mic_callback,
        )
        mic.start()

        self._hooks.append(keyboard.on_press_key(self.ptt_scan, self._on_ptt_press))
        self._hooks.append(keyboard.on_release_key(self.ptt_scan, self._on_ptt_release))

        try:
            patch = await asyncio.to_thread(dragon.version)
            if patch:
                self.log(f"游戏版本已同步: {patch}")
                self.instructions += f"\n当前游戏版本是 {patch}，你记忆里晚于该版本的机制可能已改动。"
        except Exception:
            pass

        headers = {
            "X-Api-App-ID": self.app_id,
            "X-Api-Access-Key": self.access_key,
            "X-Api-Resource-Id": "volc.speech.dialog",
            "X-Api-App-Key": "PlgvMymc7f3tQnJ6",
            "X-Api-Connect-Id": str(uuid.uuid4()),
        }
        self.log("热键已注册，正在连接豆包（国内直连，无需代理）…")
        try:
            while not self._stopping:
                try:
                    async with websockets.connect(
                        DOUBAO_WS_URL,
                        additional_headers=headers,
                        max_size=1 << 24,
                        proxy=None,  # 国内服务，绕过一切代理
                        ping_interval=15,
                        ping_timeout=10,
                    ) as ws:
                        self.ws = ws
                        await self._send(json_frame(1, {}))  # StartConnection
                        self.session_id = str(uuid.uuid4())
                        await self._send(json_frame(100, {
                            "asr": {"extra": {"end_smooth_window_ms": 800}},
                            "dialog": {
                                "bot_name": "教练",
                                "system_role": self.instructions,
                                "speaking_style": "热情元气的年轻女生，语速偏快，像开黑搭子。",
                                "extra": {
                                    "input_mod": "push_to_talk",
                                    "model": "1.2.1.1",
                                    "strict_audit": False,
                                },
                            },
                            "tts": {
                                "speaker": self.voice,
                                "audio_config": {
                                    "channel": 1,
                                    "format": "pcm_s16le",
                                    "sample_rate": OUT_RATE,
                                },
                            },
                        }, self.session_id))
                        sender = asyncio.ensure_future(self._mic_sender())
                        watcher = asyncio.ensure_future(self._watcher())
                        try:
                            await self._receiver()
                        finally:
                            sender.cancel()
                            watcher.cancel()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._stopping:
                        break
                    self.ws = None
                    self.responding = False
                    self.log(f"豆包连接失败（{exc}），3 秒后重连…")
                    await asyncio.sleep(3)
        except asyncio.CancelledError:
            pass
        finally:
            try:
                if self.ws is not None:
                    await self._send(json_frame(102, {}, self.session_id))   # FinishSession
                    await self._send(json_frame(2, {}))                      # FinishConnection
            except BaseException:  # 停止时任务已被取消，告别失败也必须继续清理热键和麦克风
                pass
            self.ws = None
            for hook in self._hooks:
                try:
                    keyboard.unhook(hook)
                except Exception:
                    pass
            self._hooks.clear()
            try:
                mic.stop()
                mic.close()
            except Exception:
                pass
            if self.player:
                self.player.close()
            self.log("引擎已停止。")
