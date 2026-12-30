"""豆包（火山引擎）端到端实时语音引擎 — AI 语音教练的国产供应商适配。

协议: wss://openspeech.bytedance.com/api/v3/realtime/dialogue 自定义二进制帧
文档: https://docs.volcengine.com/docs/6561/1594356
形态: push_to_talk 按键说话；按下热键即后台并行预取 2999 实时战局，提问识别完成后通过 ChatRAGText 注入；
      主动提醒与赛后自动复盘通过 ChatTextQuery 文本注入。国内直连，无需代理。
鉴权: 火山控制台的 App ID + Access Token（语音技术控制台，非方舟 ark- key）
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
import time
import uuid

import keyboard
import sounddevice as sd
import websockets

from src.lol_coach_mcp import dragon
from voice_coach import (
    DEAD_MIC_PEAK,
    EXAMPLE_QUESTIONS,
    LOG,
    MIN_HOLD_MS,
    Player,
    ProactiveTracker,
    SmartMicStream,
    _chunk_peak_and_mean,
    append_runtime_log,
    build_instructions,
    compact_state_for_llm,
    fetch_best_context,
    format_state_stamp,
    normalize_coach_mode,
    scale_pcm16,
    sync_startup_version_digest,
    voice_speaking_style,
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
        coach_mode: str | None = None,
        log=None,
    ) -> None:
        self.app_id = app_id
        self.access_key = access_key
        self.voice = voice
        self.speaking_style = voice_speaking_style(voice)
        self.instructions = build_instructions(style, voice=voice, has_tools=False)
        self.gain = gain
        self.ptt_scan = ptt_scan
        self.input_device = input_device
        self.output_device = output_device
        self.coach_mode = normalize_coach_mode(coach_mode, proactive)
        self.proactive = self.coach_mode != "passive"
        self.log = log or LOG

        self.loop: asyncio.AbstractEventLoop | None = None
        self.ws = None
        self.session_id = ""
        self.player: Player | None = None
        self.mic: SmartMicStream | None = None
        self.recording = False
        self.ptt_down = False
        self.responding = False
        self._responding_since = 0.0
        self.peak_level = 0
        self.bytes_sent = 0
        self._talk_started_at = 0.0
        self.mic_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._stopping = False
        self._hooks: list = []
        self._pending_task: asyncio.Task | None = None
        self._pending_at = 0.0
        self._drop_current_tts_sentence = False
        self._tracker = ProactiveTracker(mode=self.coach_mode)

    def set_coach_mode(self, mode: str) -> None:
        self.coach_mode = normalize_coach_mode(mode)
        self.proactive = self.coach_mode != "passive"
        self._tracker.set_mode(self.coach_mode)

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

    def _trigger_prefetch(self) -> None:
        if self._pending_task is not None and not self._pending_task.done():
            self._pending_task.cancel()
        self._pending_at = time.monotonic()
        self._pending_task = asyncio.create_task(asyncio.to_thread(self._fetch_context))

    async def _start_talking(self) -> None:
        if self.ws is None:
            if self.player:
                self.player.beep("warn")
            self.log("（还没连上服务器，稍等两秒再按）")
            return
        if self.responding:
            await self._send(json_frame(515, {}, self.session_id))  # ClientInterrupt
            self.responding = False
        if self.player:
            self.player.clear()
            self.player.beep("start")
        while not self.mic_queue.empty():
            try:
                self.mic_queue.get_nowait()
            except Exception:
                break
        self.peak_level = 0
        self.bytes_sent = 0
        self._talk_started_at = time.monotonic()
        if self.mic is not None:
            self.mic.begin_utterance()
        self.recording = True
        self._tracker.notify_user_activity()
        self._trigger_prefetch()
        self.log("● 录音中…")

    async def _stop_talking(self) -> None:
        try:
            hold_ms = (time.monotonic() - self._talk_started_at) * 1000.0 if self._talk_started_at else 0.0
            self.recording = False
            hw_peak = 0
            mic_desc = "默认麦克风"
            extra_chunks: list[bytes] = []
            if self.mic is not None:
                mic_desc, hw_peak, extra_chunks = self.mic.finish_utterance()
            self._tracker.notify_user_activity()
            if self.ws is None:
                return
            queued_chunks: list[bytes] = []
            while not self.mic_queue.empty():
                queued_chunks.append(self.mic_queue.get_nowait())
            queued_chunks.extend(extra_chunks)

            if hold_ms < MIN_HOLD_MS:
                if self._pending_task and not self._pending_task.done():
                    self._pending_task.cancel()
                await self._send(json_frame(515, {}, self.session_id))
                self.log(f"（按太快松手了：仅按住 {int(hold_ms)} 毫秒，请【按住热键不放】说完再松开）")
                return

            obs_peak = max([self.peak_level, hw_peak] + [_chunk_peak_and_mean(c)[0] for c in queued_chunks])
            if obs_peak <= DEAD_MIC_PEAK:
                if self._pending_task and not self._pending_task.done():
                    self._pending_task.cancel()
                if self.player:
                    self.player.beep("warn")
                await self._send(json_frame(515, {}, self.session_id))
                self.log(
                    f"⚠ 麦克风完全无声音（实测峰值 {obs_peak}，设备: {mic_desc}），"
                    "请检查耳机麦物理静音开关，或点面板「测麦」检查设备。"
                )
                return

            boost = min(10.0, 3600.0 / obs_peak) if obs_peak < 1600 else 1.0
            for chunk in queued_chunks:
                out_c = scale_pcm16(chunk, boost) if boost >= 1.4 else chunk
                self.bytes_sent += len(out_c)
                await self._send(audio_frame(out_c, self.session_id))
            if self._pending_task is None or time.monotonic() - self._pending_at > 5.0:
                self._trigger_prefetch()
            await self._send(json_frame(400, {}, self.session_id))  # EndASR
            self.log("… 思考中")
        except Exception as exc:
            self.log(f"[发送异常] {exc!r}")

    @staticmethod
    def _fetch_context() -> dict | None:
        try:
            return fetch_best_context()
        except Exception:
            return None

    # ---------- 数据注入 ----------

    @staticmethod
    def _hero_skill_brief(champ_name: str | None) -> str:
        """豆包不支持 Function Calling，随 RAG 附一行玩家当前英雄的技能冷却摘要（若有空间）。"""
        if not champ_name:
            return ""
        try:
            info = dragon.champion_info(champ_name)
            spells = info.get("spells")
            if not isinstance(spells, list) or not spells:
                return ""
            parts = [f"{s.get('key')}:{s.get('name')}(CD {s.get('cooldown')}s)" for s in spells if s.get("key")]
            return f"\n[本局英雄技能冷却] {champ_name}: " + " / ".join(parts)
        except Exception:
            return ""

    @classmethod
    def _compact_state(cls, state: dict, *, slim_proactive: bool = False) -> str:
        """统一使用高信噪比压缩编码（通常仅 500~1400 字），玩家主动提问时再按需附一行当前英雄技能冷却。"""
        text = compact_state_for_llm(state, slim_proactive=slim_proactive)
        if not slim_proactive and len(text) < 2800 and isinstance(state, dict):
            champ = (((state.get("liveGame") or {}).get("localPlayer") or {}).get("championName")) or state.get("myChampion")
            brief = cls._hero_skill_brief(champ)
            if brief and len(text) + len(brief) <= 3500:
                text += brief
        return text[:3600]

    async def _inject_rag(self) -> None:
        task = self._pending_task
        self._pending_task = None
        state: dict | None = None
        if task is not None:
            try:
                state = await asyncio.wait_for(task, timeout=4.0)
            except Exception:
                state = None
        if not state:
            state = await asyncio.to_thread(self._fetch_context)
        if not state:
            self.log("（战局数据没抓到，本次按普通聊天回答）")
            return
        stamp = format_state_stamp(state)
        content = self._compact_state(state, slim_proactive=False)
        rag = json.dumps(
            [{
                "title": f"实时战局背景参考（优先正面回答玩家刚才的问题） {stamp}",
                "content": content,
            }],
            ensure_ascii=False,
        )
        await self._send(json_frame(502, {"external_rag": rag}, self.session_id))  # ChatRAGText

    async def _speak_proactively(self, prompt: str, state: dict | None = None, *, slim: bool = True) -> None:
        append_runtime_log(f"[主动触发] {prompt}")
        if state:
            stamp = format_state_stamp(state)
            rag = json.dumps(
                [{
                    "title": f"战局快照 {stamp}",
                    "content": self._compact_state(state, slim_proactive=slim),
                }],
                ensure_ascii=False,
            )
            await self._send(json_frame(502, {"external_rag": rag}, self.session_id))
        await self._send(
            json_frame(501, {"content": f"[场边教练主动插话｜玩家并未说话，首字绝对禁止说『好的/明白/收到/嗯』，直接说结论] {prompt}"},
                       self.session_id)
        )

    async def _watcher(self) -> None:
        while True:
            await asyncio.sleep(self._tracker.poll_interval_sec())
            if self.responding and time.monotonic() - self._responding_since > 45:
                self.responding = False
                if self.player:
                    self.player.clear()
                self.log("⚠ 回答超时已重置，请再问一次。")
            if self.ws is None:
                continue
            can_speak = not self.recording and not self.responding
            action = await self._tracker.poll(
                can_speak=can_speak, log=self.log, mode=self.coach_mode
            )
            if action["reset_ws"]:
                try:
                    if self.ws is not None:
                        await self.ws.close()
                except Exception:
                    pass
                continue
            if action["prompt"]:
                await self._speak_proactively(
                    action["prompt"], action["state"], slim=bool(action.get("slim", True))
                )

    # ---------- 收发 ----------

    async def _send(self, frame: bytes) -> None:
        if self.ws is not None:
            try:
                await asyncio.wait_for(self.ws.send(frame), timeout=5)
            except asyncio.TimeoutError:
                self.log("[发送超时] 网络可能已断，等待自动重连…")

    def _mic_on_data(self, data: bytes) -> None:
        if self.recording and self.loop is not None:
            chunk_peak, _ = _chunk_peak_and_mean(data)
            if chunk_peak > self.peak_level:
                self.peak_level = chunk_peak
            self.loop.call_soon_threadsafe(self.mic_queue.put_nowait, data)

    async def _mic_sender(self) -> None:
        while True:
            chunk = await self.mic_queue.get()
            if self.recording:
                self.bytes_sent += len(chunk)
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
                if self.player and not self._drop_current_tts_sentence:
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
                raw_text = str(payload.get("text") or "").strip()
                # 若豆包首句单独蹦出『好的。/好的！』短废话句，直接物理掐掉该句音频不播放！
                if re.fullmatch(r"(?:好的|好嘞|明白|收到|没问题|了解|嗯)[，,。！!、\s]*", raw_text):
                    self._drop_current_tts_sentence = True
                    continue
                self._drop_current_tts_sentence = False
                clean_text = re.sub(r"^(?:好的|好嘞|明白|收到|没问题|了解|嗯)[，,。！!、\s]*", "", raw_text).strip()
                if clean_text:
                    self.log(f"教练: {clean_text}")
            elif event == 359:  # TTSEnded
                self._drop_current_tts_sentence = False
                self.responding = False
            elif event in (153, 51, 599) and isinstance(payload, dict):
                self.log(f"[错误] {payload.get('error') or payload.get('message') or payload}")
            elif event in (150, 152, 154, 251, 351, 352, 450, 550, 553, 559):
                pass
            elif event is not None and not isinstance(payload, (bytes, bytearray)):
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

        self.mic = SmartMicStream(
            samplerate=MIC_RATE,
            blocksize=MIC_BLOCK,
            device=self.input_device,
            on_audio=self._mic_on_data,
            log=self.log,
        )
        self.mic.start()

        self._hooks.append(keyboard.on_press_key(self.ptt_scan, self._on_ptt_press))
        self._hooks.append(keyboard.on_release_key(self.ptt_scan, self._on_ptt_release))

        try:
            digest = await asyncio.to_thread(sync_startup_version_digest, self.log)
            self.instructions += "\n\n" + digest
        except Exception as exc:
            self.log(f"⚠ 游戏版本知识同步降级为内置基线: {exc}")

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
                                "speaking_style": self.speaking_style,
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
            except BaseException:
                pass
            self.ws = None
            for hook in self._hooks:
                try:
                    keyboard.unhook(hook)
                except Exception:
                    pass
            self._hooks.clear()
            if self.mic is not None:
                self.mic.close()
                self.mic = None
            if self.player:
                self.player.close()
            self.log("引擎已停止。")
