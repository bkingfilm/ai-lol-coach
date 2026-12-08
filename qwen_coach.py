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

    async def _inject_fresh_state(self, state: dict | None = None) -> None:
        """最新战局写进 instructions（每次整段替换，天然只有一份最新数据）。"""
        try:
            if state is None:
                state = await asyncio.to_thread(self._fetch_context)
            stamp = vc.format_state_stamp(state)
            note = ""
            if state and state.get("myTeam") is not None and not state.get("liveGame"):
                note = (
                    "\n注意：当前处于游戏加载或 2999 端口尚未就绪的过渡状态，暂时只有双方英雄阵容；"
                    "若需实时战况请让玩家一句话口述，绝不编造具体数字。"
                )
            self._state_text = (
                f"[系统注入·最新战局数据｜采集于 {datetime.now().strftime('%H:%M:%S')}（此刻，0秒前）"
                f"｜{stamp}｜版本 {dragon.version() or '未知'}]{note}\n"
                + json.dumps(state, ensure_ascii=False, separators=(",", ":"))
            )
            await self._send({"type": "session.update",
                              "session": {"instructions": self._full_instructions()}})
        except Exception as exc:
            self.log(f"（同步战局数据失败: {exc}）")

    async def _speak_proactively(self, prompt: str, state: dict | None = None) -> None:
        """千问没有文本消息条目：临时拼进 instructions 触发回答，触发后立即恢复干净底座防残留污染。"""
        await self._inject_fresh_state(state)
        proactive_inst = (
            self._full_instructions()
            + f"\n\n[系统主动提醒，非玩家提问，现在就直接开口说] {prompt}"
        )
        await self._send({"type": "session.update", "session": {"instructions": proactive_inst}})
        await self._send({"type": "response.create"})
        await self._send({"type": "session.update", "session": {"instructions": self._full_instructions()}})
