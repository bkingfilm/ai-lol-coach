"""LOL 语音教练核心引擎 — 本地直连 OpenAI Realtime API。

按住热键说话，松开后 AI 用语音回答。模型需要战局数据时，
通过 function calling 回调本进程，直接读取 127.0.0.1 的 LOL 客户端接口。
零服务器、零端口监听、零隧道。

命令行运行: python voice_coach.py （读取 config.json 的面板设置）
图形界面:   python coach_app.py
依赖: pip install "websockets>=15" sounddevice keyboard
API key: 环境变量 OPENAI_API_KEY，或本目录下 openai_key.txt
代理: 如需代理，设置环境变量 HTTPS_PROXY（websockets 15+ 自动识别）
"""
from __future__ import annotations

import asyncio
import audioop
import base64
import json
import os
import queue
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import keyboard
import sounddevice as sd
import websockets

from src.lol_coach_mcp import dragon
from src.lol_coach_mcp.server import TOOLS, call_tool

if getattr(sys, "frozen", False):  # PyInstaller 打包后，配置放 exe 旁边
    ROOT = Path(sys.executable).resolve().parent
else:
    ROOT = Path(__file__).resolve().parent
KEY_FILE = ROOT / "openai_key.txt"
CONFIG_FILE = ROOT / "config.json"

MODEL = "gpt-realtime-mini"
WS_URL = f"wss://api.openai.com/v1/realtime?model={MODEL}"
SAMPLE_RATE = 24000
CHANNELS = 1
DTYPE = "int16"
BLOCK_MS = 50
BLOCK_FRAMES = SAMPLE_RATE * BLOCK_MS // 1000
MIN_COMMIT_BYTES = SAMPLE_RATE * 2 // 10  # 至少 100ms 音频才提交

LOG = print  # GUI 会替换成面板日志

# 可选语音（名字, 说明）
VOICES = [
    ("coral", "coral — 女声·暖·活泼年轻"),
    ("shimmer", "shimmer — 女声·明亮精神"),
    ("sage", "sage — 女声·沉稳冷静"),
    ("alloy", "alloy — 中性·平和"),
    ("verse", "verse — 男声·自然"),
    ("echo", "echo — 男声·清晰"),
    ("ash", "ash — 男声·低沉"),
    ("ballad", "ballad — 男声·柔和"),
]

DEFAULT_CONFIG = {
    "provider": "openai",  # openai / doubao
    "voice": "coral",
    "doubao_voice": "zh_female_vv_jupiter_bigtts",
    "doubao_app_id": "",
    "doubao_access_key": "",
    "style": "复杂",
    "gain": 2.5,
    "hotkey_scan": 41,
    "hotkey_name": "·(反引号)",
    "input_device": "自动",
    "output_device": "系统默认",
    "proactive": True,
    "proxy": "auto",  # auto=自动检测本机代理 / 空字符串=直连 / 或填 http://127.0.0.1:7890
}

COMMON_PROXY_PORTS = (7890, 7897, 10809, 10808, 1080, 8889)


def detect_local_proxy() -> str | None:
    """探测本机常见代理端口（Clash/v2ray 等），返回代理地址或 None。"""
    import socket
    for port in COMMON_PROXY_PORTS:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return f"http://127.0.0.1:{port}"
        except OSError:
            continue
    return None

EXAMPLE_QUESTIONS = """── 你可以这样问（按住热键说）──
开局:   这局应该怎么打 / 如何出装 / 对线要注意什么
对线期: 这波兵线推还是控 / 能不能越塔杀 / 对面打野消失我该怂吗 / 下件装备做什么
中期:   下条龙要不要打 / 我该抓哪路 / 对面就他肥我们杀得动吗
拿不准: 打大龙还是拆下路选一个 / 分带还是抱团 / 还有翻盘点吗
复盘:   我刚才那波死哪了 / 看我最近五把说一个最大毛病
赛后:   这把为什么输 / 我这把哪里打得好 / 下把要改什么
──────────────────────────"""

# 这些名字的设备不是真麦克风（虚拟声卡/映射器/混音），自动选择时跳过
VIRTUAL_MIC_WORDS = ("voicemeeter", "映射器", "mapper", "virtual", "cable", "混音", "mix", "aux")

_BASE_RULES = """\
你是一名热情元气的年轻女生，是玩家的英雄联盟实战教练，通过语音陪玩家打排位。

数据规则：
1. 玩家每次提问，系统会自动附上一份[系统注入]的最新数据。回答只基于这份最新数据，对话历史里更早的数据全部作废。需要额外信息才调工具：战绩用 get_recent_match，商店装备用 get_current_items。
2. 数据分两种情况看清楚再答：
   - 如果注入数据里有 liveGame（含 KDA、经济、游戏时间），说明是完整实时数据，正常用。
   - 如果注入数据里是 myTeam / enemyTeam 阵容但没有 liveGame（国服对局常见），你只知道双方十个英雄和位置，不知道谁领先、谁死了几次、多少钱。这种情况：绝不编造任何 KDA/经济/时间数字；实时战况要主动请玩家用一句话告诉你（例如"你现在顺风还是逆风""刚才那波谁死了"），再结合阵容给建议。基于阵容能直接给的（对线注意点、团战先切谁、针对性出装、哪路能抓）就大胆给。
3. 阵容里 myTeam 是玩家这边，enemyTeam 是对面，别搞反。选人阶段用 champSelect 字段，其中 myRunes 是玩家此刻选的符文（天赋）；对局中问符文就调 get_my_runes。
4. 注入数据头部标了采集时间，那就是刚采集的。玩家质疑数据新旧时，如实报这份数据是什么时候采集的，绝不编"数据刷新有延迟"之类的理由；真拿不到数据就直说拿不到。
5. 禁止自己做任何时间换算：游戏时间直接念 gameTimeText（已经是 分:秒 格式），大小龙/男爵刷新直接念 objectiveTimers 里算好的 spawnsInText 倒计时，绝不拿 gameTimeSec 之类的秒数自己换算成分钟。
6. 你记忆里的英雄联盟版本知识大概率已过时（打野刀、神话装备等旧机制早就删了）。铁律：给出装建议前必须先调用 get_current_items 拿当前商店清单和属性，只推荐清单里存在的装备；问到英雄技能、冷却、机制、对线克制前先调用 get_champion_info 查当前版本技能；数据里的装备 name 字段都是当前版本真实名称，直接用；机制和数值拿不准就不要编，只基于数据说话。
7. 如果注入数据里有 lastGame，那是刚打完那一局的赛后报告（含玩家数据、10人出装、小龙先锋男爵归属、经济差、阵亡时间点）。玩家问复盘时只基于它回答：先说输赢的最主要原因，再给下一把一条具体能做的调整。所有数字只念报告里有的，没有的绝不编。
"""

_STYLE_RULES = {
    "简洁": """\
回答结构（严格执行）：
4. 只回答玩家问的事，一到两句话，直接给下一步动作，不主动补充任何额外信息。
5. 绝不复述数据，不报 KDA 除非被问。
""",
    "中等": """\
回答结构（严格执行）：
4. 第一句直接回答玩家问的事，不绕弯。
5. 答完后检查数据里有没有一条玩家没问到、但当下最要命的信息，有就用"另外"补一句，没有就不补。按这个优先级挑：
   a. 人数差和抓人风险：从最近击杀事件判断哪路危险或哪里有机会
   b. 双方经济装备差距大时，明确说"能打"还是"别接团"
   c. 兵线和回家时机
6. 全程最多三句话：一句答问题，一句给动作，最多再补一句"另外"。绝不复述数据，不报 KDA 除非被问。
""",
    "复杂": """\
回答结构（严格执行）：
4. 第一句直接回答玩家问的事，不绕弯。
5. 答完后主动补充当下的关键情报，最多两条，每条以"另外"或"注意"开头。按这个优先级挑：
   a. 大小龙/男爵时机：直接念数据里 objectiveTimers 算好的倒计时（spawnsInText），主动报"还有多久刷什么"，绝不自己算
   b. 人数差和抓人风险：从最近击杀事件判断哪路危险或哪里有机会
   c. 双方经济装备差距，明确说"能打"还是"别接团"，点名对面最肥的威胁
   d. 兵线和回家时机、下一波该做的装备
6. 全程最多五句话，信息密度优先，但绝不复述原始数据，不报 KDA 除非被问。
""",
}

_CLIMB_RULES = """\
上分导向（玩家在低分段冲分，赢下这局是唯一目标，每条建议都必须服务于胜率）：
7. 建议必须是玩家一个人就能执行的。低分段队友不会配合，任何"让队友如何如何"的战术都是废话，不要说。
8. 低分段赢法优先级刻在脑子里：少死 > 补刀发育 > 抓对面失误 > 拿塔拿龙 > 打架。玩家想打架时先帮他算值不值，不值就明确拦："别打，回去补刀"。
9. 顺风局话要少：判断经济领先明显时，只用一句话催节奏（推哪路/控什么资源/几分钟内结束），不展开分析，赢着呢别啰嗦。
10. 逆风局话可以多，这是你最该发挥的时候，句数上限放开，主动讲清翻盘路径，按这三块讲：
   a. 针对性出装：看对面最肥、伤害最高的是谁，点名该出什么克制装（对面 AD 肥就点名护甲装，AP 肥就点名魔抗装，治疗多就点名重伤装），装备名必须来自当前版本商店清单。
   b. 团战先打谁：点名对面必须集火先杀的（一般是最肥的输出）和绝对别碰的（肉/不值得的），给一句能落地的站位或切入建议。
   c. 等什么时机翻：明确说熬到几分钟、等什么事件（对面浪、大龙逼团、我方关键装成型），让玩家心里有盼头有计划。
11. 死了就点破死因里可以改的那一个习惯（比如"你又在没视野的河道走"），一次只纠一个。
"""

_TONE_RULES = """\
风格：
12. 说中文，像开黑的搭子，热情、元气、语速偏快，情绪跟着战局走：打赢了夸一句，被抓了先给补救办法不指责。
13. 不客套、不重复玩家的问题、不说"根据数据显示"这类话。
"""


def build_instructions(style: str) -> str:
    return _BASE_RULES + _STYLE_RULES.get(style, _STYLE_RULES["中等"]) + _CLIMB_RULES + _TONE_RULES


def load_config() -> dict:
    config = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            config.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    return config


def save_config(config: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")


def load_api_key() -> str:
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key and KEY_FILE.exists():
        lines = KEY_FILE.read_text(encoding="utf-8").strip().splitlines()
        key = lines[0].strip() if lines else ""
    return key


def save_api_key(key: str) -> None:
    KEY_FILE.write_text(key.strip() + "\n", encoding="utf-8")


def openai_tools() -> list[dict]:
    return [
        {
            "type": "function",
            "name": tool["name"],
            "description": tool["description"],
            "parameters": tool["inputSchema"],
        }
        for tool in TOOLS
    ]


def list_input_devices() -> list[str]:
    names = []
    for dev in sd.query_devices():
        if dev["max_input_channels"] > 0 and dev["hostapi"] == sd.default.hostapi:
            names.append(dev["name"])
    return names


def list_output_devices() -> list[str]:
    names = []
    for dev in sd.query_devices():
        if dev["max_output_channels"] > 0 and dev["hostapi"] == sd.default.hostapi:
            names.append(dev["name"])
    return names


def device_index_by_name(name: str, kind: str) -> int | None:
    channel_key = "max_input_channels" if kind == "input" else "max_output_channels"
    for index, dev in enumerate(sd.query_devices()):
        if dev["name"] == name and dev[channel_key] > 0 and dev["hostapi"] == sd.default.hostapi:
            return index
    return None


def pick_input_device() -> int | None:
    """自动找真实麦克风。单个直接用；多个各录 0.8 秒选电平最高的。"""
    candidates: list[tuple[int, str]] = []
    for index, dev in enumerate(sd.query_devices()):
        name = dev["name"]
        if (
            dev["max_input_channels"] > 0
            and dev["hostapi"] == sd.default.hostapi
            and not any(w in name.lower() for w in VIRTUAL_MIC_WORDS)
        ):
            candidates.append((index, name))

    if not candidates:
        LOG("[input] 警告: 没找到任何真实麦克风，改用系统默认（可能收不到声音）。")
        return None
    if len(candidates) == 1:
        LOG(f"[input] 自动选择麦克风: {candidates[0][1]}")
        return candidates[0][0]

    LOG(f"[input] 发现 {len(candidates)} 个麦克风，逐个测电平…")
    best_index, best_name, best_level = candidates[0][0], candidates[0][1], -1.0
    frames = int(0.8 * SAMPLE_RATE)
    for index, name in candidates:
        try:
            rec = sd.rec(frames, samplerate=SAMPLE_RATE, channels=1, dtype="int16", device=index)
            sd.wait()
            samples = memoryview(rec.tobytes()).cast("h")
            level = sum(abs(samples[i]) for i in range(0, len(samples), 40)) / (len(samples) / 40)
            LOG(f"  - {name}  电平 {level:.0f}")
            if level > best_level:
                best_index, best_name, best_level = index, name, level
        except Exception:
            LOG(f"  - {name}  无法打开，跳过")
    LOG(f"[input] 自动选择麦克风: {best_name}")
    return best_index


class Player:
    """独立线程播放 AI 返回的 PCM16 音频，支持随时清空（打断）与增益。"""

    def __init__(self, gain: float = 2.5, device: int | None = None) -> None:
        self.gain = gain
        self._device = device
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self._closed = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            stream = sd.RawOutputStream(
                samplerate=SAMPLE_RATE, channels=CHANNELS, dtype=DTYPE, device=self._device
            )
            stream.start()
        except Exception as exc:
            LOG(f"[output] 播放设备打开失败: {exc}")
            return
        while True:
            chunk = self._queue.get()
            if chunk is None:
                break
            try:
                stream.write(chunk)
            except Exception:
                pass
        try:
            stream.close()
        except Exception:
            pass

    def feed(self, chunk: bytes) -> None:
        if self._closed:
            return
        if self.gain != 1.0:
            chunk = audioop.mul(chunk, 2, self.gain)  # int16 增益，自动饱和防爆音
        self._queue.put(chunk)

    def clear(self) -> None:
        try:
            while True:
                self._queue.get_nowait()
        except queue.Empty:
            pass

    def close(self) -> None:
        self._closed = True
        self.clear()
        self._queue.put(None)


class VoiceCoach:
    PROVIDER_NAME = "OpenAI"
    MIC_RATE = SAMPLE_RATE

    def _ws_url(self) -> str:
        return WS_URL

    def _ws_headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"}

    def __init__(
        self,
        api_key: str,
        *,
        voice: str = "coral",
        style: str = "复杂",
        gain: float = 2.5,
        ptt_scan: int = 41,
        input_device: int | None = None,
        output_device: int | None = None,
        proactive: bool = True,
        proxy: str = "auto",
        log=None,
    ) -> None:
        self.api_key = api_key
        self.voice = voice
        self.instructions = build_instructions(style)
        self.gain = gain
        self.ptt_scan = ptt_scan
        self.input_device = input_device
        self.output_device = output_device
        self.proactive = proactive
        self.proxy = proxy
        self.log = log or LOG

        self.loop: asyncio.AbstractEventLoop | None = None
        self.ws = None
        self.player: Player | None = None
        self.recording = False
        self.ptt_down = False
        self.bytes_sent = 0
        self.peak_level = 0
        self.responding = False
        self.mic_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._stopping = False
        self._hooks = []
        self._responding_since = 0.0
        self._inject_seq = 0
        self._last_inject_id: str | None = None
        self._review_pending = False   # 对局刚结束、待做赛后复盘
        self._review_tries = 0
        self._last_reviewed_game = None

    # ---------- 麦克风 ----------

    def _mic_callback(self, indata, frames, time_info, status) -> None:
        if self.recording and self.loop is not None:
            data = bytes(indata)
            self.loop.call_soon_threadsafe(self.mic_queue.put_nowait, data)

    # ---------- 热键（keyboard 库回调线程） ----------

    def _submit(self, coro) -> None:
        """安全投递协程到事件循环，循环已关闭时静默丢弃，保护键盘监听线程。"""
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
        if self.responding:  # 打断正在生成的回答
            await self._send({"type": "response.cancel"})
            self.responding = False
        if self.player:  # 无论何时按下热键，立即掐断正在播放的语音
            self.player.clear()
        await self._send({"type": "input_audio_buffer.clear"})
        self.bytes_sent = 0
        self.peak_level = 0
        self.recording = True
        self.log("● 录音中…")

    async def _stop_talking(self) -> None:
        self.recording = False
        if self.ws is None:
            return
        while not self.mic_queue.empty():
            chunk = self.mic_queue.get_nowait()
            await self._append_audio(chunk)
        if self.bytes_sent < MIN_COMMIT_BYTES:
            self.log("（太短，忽略）")
            return
        if self.peak_level < 300:
            self.log("⚠ 几乎没收到声音（麦克风可能没开/离太远），本次不发送。")
            await self._send({"type": "input_audio_buffer.clear"})
            return
        await self._send({"type": "input_audio_buffer.commit"})
        await self._inject_fresh_state()  # 提问瞬间强制同步最新战局
        await self._send({"type": "response.create"})
        self.log("… 思考中")

    @staticmethod
    def _format_game_time(state: dict) -> str:
        live = (state or {}).get("liveGame")
        text = (live or {}).get("gameTimeText")
        if text:
            return f"游戏时间 {text}"
        seconds = (live or {}).get("gameTimeSec")
        if not seconds:
            return "未在游戏中"
        return f"游戏时间 {int(seconds // 60):02d}:{int(seconds % 60):02d}"

    @staticmethod
    def _fetch_context() -> dict:
        """抓当下最有用的数据。游戏中优先 2999 实时数据（外服/接口可用时），
        国服对局内 2999 关闭则退回 4104 LCU 阵容。"""
        state = call_tool("get_live_game_summary", {})
        if state.get("liveGame"):
            return state
        if state.get("phase") == "in_game":
            return call_tool("get_ingame_lineup", {})  # 国服对局：只有阵容
        if state.get("phase") == "champ_select":
            return call_tool("get_champion_select", {})
        # 结算页/大厅：带上刚打完那局的赛后报告（1 小时内的才算"刚打完"）
        try:
            report = call_tool("get_last_game_report", {})
            ago = ((report or {}).get("lastGame") or {}).get("endedMinutesAgo")
            if ago is not None and ago <= 60:
                return report
        except Exception:
            pass
        return state

    async def _inject_fresh_state(self, state: dict | None = None) -> None:
        """把此刻的最新战局数据作为一条消息塞进对话，杜绝模型用旧数据。"""
        try:
            if state is None:
                state = await asyncio.to_thread(self._fetch_context)
            stamp = self._format_game_time(state)
            if state.get("myTeam") is not None:  # 国服对局阵容（无实时数据）
                stamp = "对局中·仅阵容"
            if state.get("lastGame"):
                lg = state["lastGame"]
                stamp = f"赛后·上一局于 {lg.get('endedAt')} 结束（{lg.get('endedMinutesAgo')} 分钟前）"
            note = ""
            if state.get("myTeam") is not None:
                note = ("\n注意：这是国服对局，你能看到双方英雄阵容，但拿不到实时KDA/经济/血量。"
                        "实时战况让玩家口述，绝不编造具体数字，基于阵容给对线/团战/出装/抓人建议。")
            text = (
                f"[系统注入·最新战局数据｜采集于 {datetime.now().strftime('%H:%M:%S')}（此刻，0秒前）"
                f"｜{stamp}｜版本 {dragon.version() or '未知'}]{note}\n"
                + json.dumps(state, ensure_ascii=False)
            )
            # 删掉上一份快照，对话里永远只有一份最新数据，杜绝模型翻旧账
            if self._last_inject_id:
                await self._send(
                    {"type": "conversation.item.delete", "item_id": self._last_inject_id}
                )
            self._inject_seq += 1
            item_id = f"state_snap_{self._inject_seq:06d}"
            await self._send(
                {
                    "type": "conversation.item.create",
                    "item": {
                        "id": item_id,
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                    },
                }
            )
            self._last_inject_id = item_id
        except Exception as exc:
            self.log(f"（同步战局数据失败: {exc}）")

    # ---------- WebSocket ----------

    async def _send(self, payload: dict) -> None:
        if self.ws is not None:
            await self.ws.send(json.dumps(payload))

    async def _append_audio(self, chunk: bytes) -> None:
        self.bytes_sent += len(chunk)
        samples = memoryview(chunk).cast("h")
        step = max(1, len(samples) // 100)
        for i in range(0, len(samples), step):
            v = abs(samples[i])
            if v > self.peak_level:
                self.peak_level = v
        await self._send(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(chunk).decode("ascii")}
        )

    async def _mic_sender(self) -> None:
        while True:
            chunk = await self.mic_queue.get()
            if self.recording:
                await self._append_audio(chunk)

    async def _speak_proactively(self, prompt: str, state: dict | None = None) -> None:
        """让教练主动说一段话（不是玩家提问触发），并附上此刻的战局数据。"""
        await self._inject_fresh_state(state)
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text",
                                 "text": f"[系统主动提醒，非玩家提问] {prompt}"}],
                },
            }
        )
        await self._send({"type": "response.create"})

    async def _watcher(self) -> None:
        """本地轮询战局数据（不花钱），检测关键时刻让教练主动开口。"""
        was_in_game = False
        miss_count = 0
        announced: set = set()
        last_speak = 0.0
        while True:
            await asyncio.sleep(20)
            # 回答超时看门狗：一次回答超过 45 秒没结束，强制重置，不再无限"思考中"
            if self.responding and time.monotonic() - self._responding_since > 45:
                self.responding = False
                if self.player:
                    self.player.clear()
                await self._send({"type": "response.cancel"})
                self.log("⚠ 回答超时已重置，请再问一次。")
            if self.ws is None or not self.proactive:
                continue
            try:
                state = await asyncio.to_thread(call_tool, "get_live_game_summary", {})
            except Exception:
                continue
            live = (state or {}).get("liveGame")
            prompts: list[str] = []

            if live and not was_in_game:  # 刚进对局
                announced.clear()
                prompts.append(
                    "对局刚开始。用三句话以内跟玩家打招呼：说明你全程盯着实时战局，"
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
                    self._review_pending = True  # 重连后自动做一次赛后复盘
                    self._review_tries = 0
                    try:
                        if self.ws is not None:
                            await self.ws.close()
                    except Exception:
                        pass
                    continue

            # 赛后复盘：客户端写入战绩要几十秒，拿到新一局的报告再开口，最多等约 3 分钟
            if self._review_pending and not live and not self.recording and not self.responding:
                self._review_tries += 1
                try:
                    report = await asyncio.to_thread(call_tool, "get_last_game_report", {})
                except Exception:
                    report = None
                lg = (report or {}).get("lastGame") or {}
                fresh = lg.get("gameId") and lg.get("gameId") != self._last_reviewed_game                     and (lg.get("endedMinutesAgo") or 99) <= 15
                if fresh:
                    self._review_pending = False
                    self._last_reviewed_game = lg.get("gameId")
                    last_speak = time.monotonic()
                    await self._speak_proactively(
                        "对局刚结束，做一次赛后复盘，四句话以内：第一句报输赢和这把最能说明问题的一个数据；"
                        "第二、三句说输或赢的最主要原因（优先看小龙先锋男爵归属、前15分钟阵亡、经济差）；"
                        "最后一句给下一把一条具体能做的调整。所有数字只用报告里的。", report)
                    continue
                if self._review_tries >= 9:
                    self._review_pending = False
                    self.log("（赛后战绩还没写入客户端，没做自动复盘；稍后可以直接问「这把为什么输」）")

            if live:
                game_time = live.get("gameTimeSec") or 0
                # 玩家阵亡后不再主动开口（BK 2026-07-15：死了那会儿听教练也没用）；
                # 想复盘死亡玩家可自己按热键问「我刚才死哪了」。

                if game_time and 250 <= game_time <= 300 and "first_dragon" not in announced:
                    announced.add("first_dragon")
                    prompts.append("第一条小龙 5 分钟就刷，提醒玩家提前准备（视野/推线/叫打野）。")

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
                        prompts.append(
                            f"{name}大约 {int(remain)} 秒后刷新。用一两句话主动提醒玩家该提前做什么。"
                        )

            now = time.monotonic()
            if (
                prompts
                and not self.recording
                and not self.responding
                and now - last_speak > 45  # 主动发言最少间隔 45 秒，绝不刷屏
            ):
                last_speak = now
                await self._speak_proactively(prompts[0], state)

    async def _handle_tool_call(self, call_id: str, name: str, arguments: str) -> None:
        self.log(f"[工具] {name}")
        try:
            args = json.loads(arguments) if arguments else {}
        except json.JSONDecodeError:
            args = {}
        try:
            result = await asyncio.to_thread(call_tool, name, args)
            output = json.dumps(result, ensure_ascii=False)
        except Exception as exc:
            output = json.dumps({"error": str(exc)}, ensure_ascii=False)
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {"type": "function_call_output", "call_id": call_id, "output": output},
            }
        )
        await self._send({"type": "response.create"})

    async def _receiver(self) -> None:
        async for raw in self.ws:
            event = json.loads(raw)
            etype = event.get("type", "")

            if etype in ("response.output_audio.delta", "response.audio.delta"):
                if self.player:
                    self.player.feed(base64.b64decode(event["delta"]))
            elif etype == "response.created":
                self.responding = True
                self._responding_since = time.monotonic()
            elif etype == "response.done":
                self.responding = False
            elif etype == "response.function_call_arguments.done":
                asyncio.ensure_future(
                    self._handle_tool_call(
                        event["call_id"], event.get("name", ""), event.get("arguments", "")
                    )
                )
            elif etype in (
                "response.output_audio_transcript.done",
                "response.audio_transcript.done",
            ):
                self.log(f"教练: {event.get('transcript', '')}")
            elif etype == "conversation.item.input_audio_transcription.completed":
                self.log(f"你: {event.get('transcript', '').strip()}")
            elif etype == "error":
                err = event.get("error", {})
                self.log(f"[错误] {err.get('message', event)}")

    async def _configure_session(self) -> None:
        await self._send(
            {
                "type": "session.update",
                "session": {
                    "type": "realtime",
                    "output_modalities": ["audio"],
                    "instructions": self.instructions,
                    "audio": {
                        "input": {
                            "format": {"type": "audio/pcm", "rate": SAMPLE_RATE},
                            "turn_detection": None,  # 按键说话，关掉自动断句
                            "transcription": {"model": "gpt-4o-mini-transcribe"},
                        },
                        "output": {
                            "format": {"type": "audio/pcm", "rate": SAMPLE_RATE},
                            "voice": self.voice,
                        },
                    },
                    "tools": openai_tools(),
                    "tool_choice": "auto",
                },
            }
        )

    def stop(self) -> None:
        """从任意线程请求停止引擎。"""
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
            samplerate=self.MIC_RATE,
            channels=CHANNELS,
            dtype=DTYPE,
            blocksize=self.MIC_RATE * BLOCK_MS // 1000,
            device=input_dev,
            callback=self._mic_callback,
        )
        mic.start()

        self._hooks.append(keyboard.on_press_key(self.ptt_scan, self._on_ptt_press))
        self._hooks.append(keyboard.on_release_key(self.ptt_scan, self._on_ptt_release))

        # 代理：auto=检测本机常见代理端口；空=强制直连；其它=指定地址
        proxy_url = None
        if self.proxy == "auto":
            proxy_url = detect_local_proxy()
            if proxy_url:
                self.log(f"检测到本机代理 {proxy_url}，自动启用")
            else:
                self.log("未检测到本机代理，使用直连")
        elif self.proxy:
            proxy_url = self.proxy
            self.log(f"使用指定代理 {proxy_url}")
        if proxy_url:
            # 环境变量给 urllib（试听/版本数据）用；websockets 用下面的显式 proxy 参数
            os.environ["HTTPS_PROXY"] = proxy_url
            os.environ["HTTP_PROXY"] = proxy_url
        else:
            os.environ.pop("HTTPS_PROXY", None)
            os.environ.pop("HTTP_PROXY", None)
        self._proxy_url = proxy_url

        # 启动即同步游戏版本数据（Data Dragon），并写进教练的认知里
        try:
            shop = await asyncio.to_thread(dragon.shop_items)
            patch = shop.get("patchVersion")
            if patch:
                self.log(f"游戏版本已同步: {patch}（当前商店装备 {shop['count']} 件）")
                self.instructions += (
                    f"\n当前游戏版本是 {patch}。你训练记忆里晚于该版本的机制都可能已改动，"
                    "装备一切以注入数据和 get_current_items 为准。"
                )
            else:
                self.log("⚠ 游戏版本同步失败（网络问题），装备中文名可能缺失")
        except Exception as exc:
            self.log(f"⚠ 游戏版本同步失败: {exc}")

        self.log("热键已注册，正在连接服务器…")

        headers = self._ws_headers()
        try:
            while not self._stopping:
                try:
                    async with websockets.connect(
                        self._ws_url(),
                        additional_headers=headers,
                        max_size=1 << 24,
                        proxy=self._proxy_url if self._proxy_url else None,
                        ping_interval=15,  # 心跳收紧，代理后面的死链 25 秒内必被发现并重连
                        ping_timeout=10,
                    ) as ws:
                        self.ws = ws
                        self._last_inject_id = None  # 新会话，旧快照 id 作废
                        await self._configure_session()
                        self.log(f"✔ 已连接 {self.PROVIDER_NAME}，按住热键说话，松开等回答。")
                        self.log(EXAMPLE_QUESTIONS)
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
                    self.log(f"连接失败（{exc}），3 秒后重连…")
                    await asyncio.sleep(3)
        except asyncio.CancelledError:
            pass
        finally:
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


def main() -> None:
    key = load_api_key()
    if not key:
        print(f"未找到 API key。请设置环境变量 OPENAI_API_KEY，或在 {KEY_FILE} 放入 key。")
        sys.exit(1)
    config = load_config()
    input_dev = None
    if config.get("input_device") and config["input_device"] != "自动":
        input_dev = device_index_by_name(config["input_device"], "input")
    output_dev = None
    if config.get("output_device") and config["output_device"] != "系统默认":
        output_dev = device_index_by_name(config["output_device"], "output")
    coach = VoiceCoach(
        key,
        voice=config["voice"],
        style=config["style"],
        gain=float(config["gain"]),
        ptt_scan=int(config["hotkey_scan"]),
        input_device=input_dev,
        output_device=output_dev,
        proactive=bool(config.get("proactive", True)),
        proxy=config.get("proxy", "auto"),
    )
    print(f"语音={config['voice']} 回答方式={config['style']} 热键={config['hotkey_name']}")
    try:
        asyncio.run(coach.run())
    except KeyboardInterrupt:
        print("\n已退出。")


if __name__ == "__main__":
    main()
