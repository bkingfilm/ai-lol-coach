"""千问（阿里云百炼 Qwen-Omni Realtime）版语音教练。

复用 VoiceCoach 的全部逻辑（热键、按下预取 2999 实时数据、主动提醒、选人体检、赛后复盘、工具调用），
只替换和 OpenAI 不同的地方：
- 地址/鉴权：百炼 WebSocket，Authorization: Bearer <DashScope API Key>，国内直连不走代理
- 音频：上行 16kHz PCM（麦克风直接按 16k 采），下行 24kHz PCM（与播放器一致）
- 工具：嵌套格式 {"type":"function","function":{...}}
- 最新战局：通过 session.update 改写 instructions 注入（整段替换，天然只有一份最新数据）
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime

import voice_coach as vc
from voice_coach import VoiceCoach
from src.lol_coach_mcp import dragon

QWEN_KEY_URL = "https://bailian.console.aliyun.com/?tab=model#/api-key"

# 有业务空间 ID → 走新地址用最新 3.8；没有 → 老地址用 3.5-plus
MODEL_NEW = "qwen3.8-omni-flash-realtime"
MODEL_OLD = "qwen3.5-omni-plus-realtime"

QWEN_VOICES = [
    ("Tina", "甜甜 — 女声·默认"),
    ("Serena", "苏瑶 — 女声·温柔"),
    ("Cindy", "林欣宜 — 女声·台湾腔"),
    ("Ethan", "晨煦 — 男声·阳光"),
    ("Raymond", "林川野 — 男声·沉稳"),
    ("Dylan", "晓东 — 男声·北京话"),
    ("Sunny", "晴儿 — 女声·四川话"),
]


def qwen_tools() -> list[dict]:
    out = []
    for t in vc.openai_tools():
        out.append({
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("parameters", {"type": "object", "properties": {}}),
            },
        })
    return out


class QwenCoach(VoiceCoach):
    PROVIDER_NAME = "千问"
    MIC_RATE = 16000

    def __init__(self, api_key: str, *, workspace: str = "", voice: str = "Tina", **kw) -> None:
        kw.pop("proxy", None)
        super().__init__(api_key, voice=voice, proxy="", **kw)  # 国内服务，强制直连
        self.workspace = (workspace or "").strip()
        self.model = MODEL_NEW if self.workspace else MODEL_OLD
        self._state_text = ""
        self._last_sent_instructions = ""
        self._proactive_dirty = False

    def _ws_url(self) -> str:
        if self.workspace:
            return (f"wss://{self.workspace}.cn-beijing.maas.aliyuncs.com"
                    f"/api-ws/v1/realtime?model={self.model}")
        return f"wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model={self.model}"

    def _ws_headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"}

    def _full_instructions(self) -> str:
        if not self._state_text:
            return self.instructions
        return self.instructions + "\n\n" + self._state_text

    async def _configure_session(self) -> None:
        self._state_text = ""
        self._last_sent_instructions = self.instructions
        self._proactive_dirty = False
        self.log(f"（模型 {self.model}）")
        await self._send({
            "type": "session.update",
            "session": {
                "modalities": ["text", "audio"],
                "instructions": self.instructions,
                "turn_detection": None,  # 按键说话
                "voice": self.voice,
                "input_audio_format": "pcm16",
                "output_audio_format": "pcm16",
                "audio": {
                    "input": {"format": {"type": "pcm", "sample_rate": 16000}},
                    "output": {"voice": self.voice,
                               "format": {"type": "pcm", "sample_rate": vc.SAMPLE_RATE}},
                },
                "input_audio_transcription": {"model": "qwen3-asr-flash-realtime"},
                "tools": qwen_tools(),
            },
        })

    def _build_state_block(self, state: dict | None, *, slim_proactive: bool = False) -> str:
        compact_body = vc.compact_state_for_llm(state, slim_proactive=slim_proactive)
        stamp = vc.format_state_stamp(state)
        note = (
            "仅供场边主动提醒｜死命令：绝对不准说『好的/明白/收到/嗯』，首字直奔结论"
            if slim_proactive
            else "背景参考，第一句直接回答玩家语音问题｜死命令：绝对不准说『好的/明白/收到/嗯』"
        )
        return f"[战局参考快照({note})｜{datetime.now().strftime('%H:%M:%S')}｜{stamp}]\n{compact_body}"

    async def _inject_fresh_state(self, state: dict | None = None, *, slim_proactive: bool = False) -> None:
        """最新压缩战局写进 instructions（内容未变时跳过冗余 session.update）。"""
        try:
            if state is None:
                state = await asyncio.to_thread(self._fetch_context)
            self._state_text = self._build_state_block(state, slim_proactive=slim_proactive)
            full_inst = self._full_instructions()
            self._proactive_dirty = False
            if full_inst != self._last_sent_instructions:
                self._last_sent_instructions = full_inst
                await self._send({"type": "session.update", "session": {"instructions": full_inst}})
        except Exception as exc:
            self.log(f"（同步战局数据失败: {exc}）")

    async def _speak_proactively(self, prompt: str, state: dict | None = None, *, slim: bool = True) -> None:
        """千问单次 session.update 合并注入快照与主动提醒，等 response.done 后再静默还原干净底座（省掉 2/3 重复更新流量）。"""
        vc.append_runtime_log(f"[主动触发] {prompt}")
        try:
            if state is None:
                state = await asyncio.to_thread(self._fetch_context)
            self._state_text = self._build_state_block(state, slim_proactive=slim)
        except Exception:
            pass
        proactive_inst = (
            self._full_instructions()
            + f"\n\n[场边教练主动插话｜玩家并未说话，首字绝对禁止说『好的/明白/收到/嗯』，不调工具直接用两句话以内说结论] {prompt}"
        )
        self._last_sent_instructions = proactive_inst
        self._proactive_dirty = True
        self.responding = True
        self._responding_since = __import__("time").monotonic()
        await self._send({"type": "session.update", "session": {"instructions": proactive_inst}})
        await self._send({"type": "response.create"})

    async def _on_response_done(self, event: dict) -> None:
        await super()._on_response_done(event)
        if self._proactive_dirty:
            self._proactive_dirty = False
            clean_inst = self._full_instructions()
            self._last_sent_instructions = clean_inst
            await self._send({"type": "session.update", "session": {"instructions": clean_inst}})
