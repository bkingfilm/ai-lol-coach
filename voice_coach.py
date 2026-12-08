"""LOL 语音教练核心引擎 — 本地直连 OpenAI Realtime API（并作为千问/豆包的公共底座）。

按住热键说话，按下瞬间后台并行预取 127.0.0.1:2999 实时战局与 LCU 接口，
松开后零等待提交回答。模型需要额外资料时，通过 function calling 回调本进程。
零服务器、零端口监听、零隧道。

命令行运行: python voice_coach.py （读取 config.json 的面板设置）
图形界面:   python coach_app.py
依赖: pip install "websockets>=15" sounddevice keyboard
API key: 环境变量 OPENAI_API_KEY，或本目录下 openai_key.txt
代理: 如需代理，设置环境变量 HTTPS_PROXY（websockets 15+ 自动识别）
"""
from __future__ import annotations

import array
import asyncio
import base64
import json
import math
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

MALE_VOICES = {
    "verse", "echo", "ash", "ballad",
    "ethan", "raymond", "dylan",
    "zh_male_yunzhou_jupiter_bigtts", "zh_male_xiaotian_jupiter_bigtts",
}
NEUTRAL_VOICES = {"alloy"}

DEFAULT_CONFIG = {
    "provider": "openai",  # openai / qwen / doubao
    "voice": "coral",
    "qwen_voice": "Tina",
    "qwen_api_key": "",
    "qwen_workspace": "",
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
选人期: 我们阵容缺什么 / 对面这套我带什么符文和召唤师技能
开局:   这局应该怎么打 / 第一件出什么 / 对线要注意什么
对线期: 这波兵线推还是控 / 能不能越塔杀 / 对面打野消失我该怂吗 / 下件装备做什么
中期:   下条龙要不要接 / 我该抓哪路 / 对面最肥那个我们怎么处理
拿不准: 打大龙还是拆下路选一个 / 分带还是抱团 / 还有翻盘点吗
复盘:   我刚才那波死哪了 / 看我最近五把说一个最大毛病
赛后:   这把为什么输 / 我这把哪里打得好 / 下把最该改什么
──────────────────────────"""

# 这些名字的设备不是真麦克风（虚拟声卡/映射器/混音），自动选择时跳过
VIRTUAL_MIC_WORDS = ("voicemeeter", "映射器", "mapper", "virtual", "cable", "混音", "mix", "aux")


def voice_persona(voice: str) -> str:
    v = (voice or "").strip().lower()
    if v in MALE_VOICES:
        return "你是一名阳光沉稳、判断利落的男生，是玩家的英雄联盟实战教练和开黑搭子，通过语音陪玩家打排位。"
    if v in NEUTRAL_VOICES:
        return "你是一名头脑清醒、干脆利落的英雄联盟实战教练和开黑搭子，通过语音陪玩家打排位。"
    return "你是一名热情元气的年轻女生，是玩家的英雄联盟实战教练和开黑搭子，通过语音陪玩家打排位。"


def voice_speaking_style(voice: str) -> str:
    v = (voice or "").strip().lower()
    if v in MALE_VOICES:
        return "阳光沉稳的男生，语速利落干脆，像靠谱的开黑搭子。"
    if v in NEUTRAL_VOICES:
        return "冷静清爽的开黑搭子，语速适中偏快。"
    return "热情元气的年轻女生，语速偏快，像开黑搭子。"


def _build_base_rules(*, voice: str = "", has_tools: bool = True) -> str:
    persona = voice_persona(voice)
    if has_tools:
        tool_hint = "需要额外信息才调工具：最近多局战绩用 get_recent_match，商店装备清单与属性用 get_current_items，英雄技能与冷却用 get_champion_info。"
        version_rule = (
            "6. 你训练记忆里的英雄联盟版本知识大概率已过时（打野刀、神话装备等旧机制早就删了）。"
            "铁律：给出装建议前必须先调用 get_current_items 拿当前版本商店清单和属性，只推荐清单里存在的装备；"
            "问到英雄技能、冷却、机制、对线克制前先调用 get_champion_info 查当前版本技能；"
            "注入数据里的装备 name 字段都是当前版本真实名称，直接用；机制和数值拿不准绝不编造。"
        )
    else:
        tool_hint = "当前语音通道仅基于系统注入的实时快照与附带资料作答，不调用外部函数。"
        version_rule = (
            "6. 你训练记忆里的旧版本机制（打野刀、神话装备等）早已删除。"
            "只使用注入快照里出现的真实装备名、英雄技能摘要与当前补丁信息；拿不准具体数值时给清晰的机制方向（如护甲装、重伤装、法穿装），绝不编造已删装备或假数值。"
        )

    return f"""{persona}

数据规则：
1. 玩家每次提问，系统会自动附上一份[系统注入·最新战局数据]。回答只基于这份最新数据，对话历史里更早的战局数字全部作废。{tool_hint}
2. 本机 2999 实时战局接口现已重新开放，按注入数据的阶段看清楚再答：
   - 对局中（含 liveGame）：这是此刻真实的完整实时战局！直接利用里面的关键字段拍板：
     * aliveCount（双方场上存活人数）与各玩家 isDead / respawnTimerSec（阵亡与复活剩余秒数）：判断眼下是几打几、能不能立刻开龙或推塔。
     * economySummary：teamItemsGoldDiff 是我方减敌方的成装经济差（正数为我方装备领先，负数为落后），mostFedEnemy 是对面装备最肥的头号威胁。
     * localPlayer.economy.currentGold 是玩家兜里还没花掉的现金（若超过 1300 金未消费，提醒玩家先回城买装备转化为战力再接团），health 是当前实时血量。
     * objectivesSummary（双方已拿小龙/男爵/先锋/推塔数，注意是否龙魂听牌）与 objectiveTimers（小龙/远古巨龙/虚空巢虫/峡谷先锋/男爵的精确刷新倒计时）。
     * recentEvents 里的 actorChampion / targetChampion 已标明「英雄名(我方/敌方)」，直接据此判断刚发生的击杀或资源归属。
   - 加载阶段或过渡兜底（仅有 myTeam / enemyTeam，无 liveGame）：说明游戏还在加载或 2999 端口尚未就绪，此时只有双方十人阵容、位置与召唤师技能，绝不编造任何 KDA/经济/时间数字；若玩家问实时局势，请玩家一句话口述顺逆风，再结合阵容回答。
3. 阵容里 myTeam 是我方，enemyTeam 是敌方，绝不搞反。选人阶段看 champSelect（英雄、禁用、召唤师技能均已转中文名），优先看 teamCheck.warnings 有无漏带惩戒或纯菜刀队/纯AP隐患，再看 myRunes 当前符文是否合适；对局内玩家自身基石符文也可直接看 localPlayer.activeRunes。
4. 注入数据头部标了采集时间，那就是刚采集的。玩家质疑数据新旧时，如实报采集时间，绝不编"数据刷新有延迟"；真没读到就直说没读到。
5. 禁止自己做任何时间或加减心算：游戏时间直接念 gameTimeText（已是 分:秒 格式），资源刷新直接念 objectiveTimers 里算好的 spawnsInText（注意区分元素小龙与龙魂后的远古巨龙），经济差直接看 economySummary.teamItemsGoldDiff。
{version_rule}
7. 如果注入数据里有 lastGame，那是刚打完那一局的赛后报告（含玩家核心数据、10人出装、小龙先锋男爵归属、10/15/20分钟经济差、每次阵亡时间点）。玩家问复盘时只基于它回答：先说输赢最主要原因，再给下一把一条具体能做的调整。所有数字只念报告里有的，没有的绝不编。
"""


_STYLE_RULES = {
    "简洁": """\
回答结构（严格执行）：
8. 只回答玩家问的事，一到两句话，直接给下一步动作，不主动补充任何额外信息。
9. 绝不复述原始数据，不报 KDA 除非被问。
""",
    "中等": """\
回答结构（严格执行）：
8. 第一句直接回答玩家问的事，替玩家拍板，不绕弯。
9. 答完后检查数据里有没有一条玩家没问到、但当下最要命的信息，有就用"另外"补一句，没有就不补。按这个优先级挑：
   a. 场上人数差与抓人/RUSH机会（看 aliveCount、复活倒计时与 recentEvents）
   b. 双方装备经济差明显或玩家兜里攒了大钱没回城消费时，明确说"能打"、"先回城出装"还是"别接团"
   c. 下一条关键资源刷新倒计时
10. 全程最多三句话：一句拍板答问题，一句给具体动作，最多再补一句"另外"。绝不复述原始数据，不报 KDA 除非被问。
""",
    "复杂": """\
回答结构（严格执行）：
8. 第一句直接回答玩家问的事，直接替玩家拍板（打还是不打、出什么、去哪路），不绕弯。
9. 答完后主动补充当下的关键实战情报，最多两条，每条以"另外"或"注意"开头。按这个优先级挑：
   a. 关键资源倒计时：直接念 objectiveTimers 算好的 spawnsInText（小龙/远古巨龙/先锋/男爵），主动报"还有多久刷什么、该提前推线还是布视野"，绝不自己算时间
   b. 场上存活人数差（aliveCount）与刚发生的击杀事件（recentEvents），点出哪里能多打少或哪路危险
   c. 双方装备经济差（teamItemsGoldDiff）与玩家未花金币（currentGold），明确说"能接"、"先回城花钱"还是"避战发育"，点名对面最肥的 mostFedEnemy
   d. 兵线、回家时机与下一件针对性装备
10. 全程最多五句话，信息密度优先，绝不复述原始流水账数据，不报 KDA 除非被问。
""",
}

_CLIMB_RULES = """\
上分导向（玩家在排位冲分，赢下这局是唯一目标，每条建议都必须服务于胜率）：
11. 建议必须是玩家一个人就能执行的。路人局队友不会按剧本配合，任何"让队友如何如何"的战术都是废话，不要说。
12. 赢法优先级刻在脑子里：少死 > 补刀发育 > 抓对面失误/多打少 > 拿塔拿龙 > 盲目打架。玩家想打架时先看人数差和装备差帮他算值不值，不值就明确拦："别接，回去收线/消费"。
13. 顺风局话要少：判断我方装备经济明显领先时，只用一句话催拿资源推塔终结比赛，不展开长篇分析。
14. 逆风局话可以多，这是你最该发挥的时候，句数上限放开，主动讲清翻盘路径，按这三块讲：
   a. 针对性出装：看 mostFedEnemy 对面最肥是谁，点名该做哪件当前版本商店真实存在的克制装（护甲/魔抗/重伤/穿透）。
   b. 团战先打谁：点名必须盯防或集火的核心输出，和绝对别把技能交给他身上的前排，给一句能落地的站位或切入建议。
   c. 等什么时机翻：明确说避战发育等哪件关键装、抓对面落单还是卡大龙/龙魂视野反打，让玩家心里有计划。
15. 玩家刚阵亡时（localPlayer.isDead 为 true），只点破死因里下一波立刻能改的一个习惯，一次只纠一个。
"""

_TONE_RULES = """\
风格：
16. 说中文，像懂行的开黑搭子，干脆、有感染力、语速偏快，情绪跟着战局走：打出优势夸一句，被抓死了先给止损补救办法不指责。
17. 不客套、不重复玩家的问题、不说"根据数据显示"这类 AI 套话。
"""


def build_instructions(style: str, *, voice: str = "", has_tools: bool = True) -> str:
    base = _build_base_rules(voice=voice, has_tools=has_tools)
    return base + _STYLE_RULES.get(style, _STYLE_RULES["复杂"]) + _CLIMB_RULES + _TONE_RULES


def scale_pcm16(chunk: bytes, gain: float) -> bytes:
    """纯 Python 标准库 int16 音频增益与防爆音饱和裁剪（兼容 Python 3.10~3.14+，无需已移除的 audioop）。"""
    if gain == 1.0 or not chunk:
        return chunk
    if len(chunk) & 1:
        chunk = chunk[:-1]
    samples = array.array("h")
    samples.frombytes(chunk)
    if sys.byteorder != "little":
        samples.byteswap()
    for i, val in enumerate(samples):
        v = int(val * gain)
        if v > 32767:
            v = 32767
        elif v < -32768:
            v = -32768
        samples[i] = v
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


def synth_tone_pcm16(freq: float = 880.0, duration_ms: int = 22, amplitude: int = 1800) -> bytes:
    """生成带淡入淡出的极轻柔正弦波提示音（24kHz PCM16），供全屏盲操按键反馈，零外部文件、零爆音。"""
    n_frames = max(1, SAMPLE_RATE * duration_ms // 1000)
    fade = max(1, min(n_frames // 4, SAMPLE_RATE * 4 // 1000))
    buf = array.array("h", [0] * n_frames)
    step = 2.0 * math.pi * freq / SAMPLE_RATE
    for i in range(n_frames):
        env = 1.0
        if i < fade:
            env = i / fade
        elif n_frames - 1 - i < fade:
            env = (n_frames - 1 - i) / fade
        buf[i] = int(amplitude * env * math.sin(step * i))
    if sys.byteorder != "little":
        buf.byteswap()
    return buf.tobytes()


_TONE_START = synth_tone_pcm16(880.0, 20, 1600)
_TONE_WARN = synth_tone_pcm16(340.0, 28, 2000) + bytes(SAMPLE_RATE * 2 * 25 // 1000) + synth_tone_pcm16(300.0, 32, 2000)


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
    """独立线程播放 AI 返回的 PCM16 音频，支持随时清空（打断）、增益与极简按键提示音。"""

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

    def feed(self, chunk: bytes, *, raw_level: bool = False) -> None:
        if self._closed:
            return
        if not raw_level and self.gain != 1.0:
            chunk = scale_pcm16(chunk, self.gain)
        self._queue.put(chunk)

    def beep(self, kind: str = "start") -> None:
        """播放固定轻柔音量的盲操反馈微提示音（不受语音增益放大影响，绝不炸耳）。"""
        tone = _TONE_START if kind == "start" else _TONE_WARN
        self.feed(tone, raw_level=True)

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


def fetch_best_context() -> dict:
    """按当前游戏阶段抓取最完整的数据：
    1) 对局中优先读已重新开放的 127.0.0.1:2999 实时数据（get_live_game_summary）；
    2) 仅在加载界面（loading）或 2999 尚未就绪时退回 LCU 十人阵容（get_ingame_lineup）；
    3) 选人阶段返回中文阵容+符文+体检（get_champion_select）；
    4) 赛后/大厅 1 小时内刚结束对局附带赛后详细报告（get_last_game_report）。
    """
    state = call_tool("get_live_game_summary", {})
    if state.get("liveGame"):
        return state
    if state.get("phase") in ("in_game", "loading"):
        lineup = call_tool("get_ingame_lineup", {})
        if lineup.get("myTeam") is not None:
            return lineup
        return state
    if state.get("phase") == "champ_select":
        return call_tool("get_champion_select", {})
    try:
        report = call_tool("get_last_game_report", {})
        ago = ((report or {}).get("lastGame") or {}).get("endedMinutesAgo")
        if ago is not None and ago <= 60:
            return report
    except Exception:
        pass
    return state


def format_state_stamp(state: dict | None) -> str:
    if not state:
        return "无数据"
    live = state.get("liveGame")
    if live:
        t = live.get("gameTimeText") or ""
        diff = ((live.get("economySummary") or {}).get("teamItemsGoldDiff"))
        diff_txt = f"｜装备经济差 {diff:+d}" if isinstance(diff, int) else ""
        return f"对局实时(2999) {t}{diff_txt}".strip()
    if state.get("myTeam") is not None:
        return f"加载/阵容兜底（阶段 {state.get('phase', '未知')}）"
    if state.get("champSelect"):
        return "选人阶段"
    if state.get("lastGame"):
        lg = state["lastGame"]
        return f"赛后·上一局于 {lg.get('endedAt')} 结束（{lg.get('endedMinutesAgo')} 分钟前）"
    return f"阶段 {state.get('phase', '未在游戏中')}"


class ProactiveTracker:
    """OpenAI / 千问 / 豆包三家共用的本地零成本战局巡检器：
    负责选人最后阶段隐患体检、开局问候、全资源（小龙/远古龙/巢虫/先锋/男爵）刷新前提醒、
    退局重连清记忆与赛后自动四句复盘。跨重连保留状态，杜绝重复播报或漏复盘。
    """

    def __init__(self) -> None:
        self.was_in_game = False
        self.miss_count = 0
        self.announced: set = set()
        self.bp_warned_key: tuple | None = None
        self.last_speak = 0.0
        self.review_pending = False
        self.review_tries = 0
        self.last_reviewed_game = None

    async def poll(self, *, can_speak: bool, log) -> dict:
        """每 20 秒调用一次，返回 {"reset_ws": bool, "prompt": str|None, "state": dict|None}。"""
        try:
            state = await asyncio.to_thread(call_tool, "get_live_game_summary", {})
        except Exception:
            return {"reset_ws": False, "prompt": None, "state": None}

        phase = (state or {}).get("phase")
        live = (state or {}).get("liveGame")
        in_game = bool(live) or phase == "in_game"
        candidates: list[tuple[tuple | None, str]] = []

        # 1) 进入对局 & 退出对局记忆重置（兼容 2999 实时模式与加载过渡）
        if in_game and not self.was_in_game:
            self.was_in_game = True
            self.miss_count = 0
            self.announced.clear()
            if live:
                me_champ = ((live.get("localPlayer") or {}).get("championName")) or "当前英雄"
                candidates.append((
                    ("game_greeting",),
                    f"对局刚开始，玩家本局使用{me_champ}，2999实时战局已连上。"
                    "用三句话以内打招呼：点一句本局双方阵容对线或团战最核心的一个注意要点，"
                    "并告诉玩家随时按热键问怎么打和怎么出装，祝上分。",
                ))
            else:
                try:
                    lineup = await asyncio.to_thread(call_tool, "get_ingame_lineup", {})
                    if lineup.get("myTeam") is not None:
                        state = lineup
                except Exception:
                    pass
                candidates.append((
                    ("game_greeting",),
                    "对局刚开始。用三句话以内跟玩家打招呼：结合双方阵容点一句开局关键注意点，"
                    "告诉玩家随时按热键问对线和出装，祝上分。",
                ))
        elif in_game:
            self.miss_count = 0
        elif self.was_in_game:
            # 连续两次确认离开对局（防接口瞬断误判）→ 断开重连清空上一局对话记忆，并挂起赛后复盘
            self.miss_count += 1
            if self.miss_count >= 2:
                self.was_in_game = False
                self.miss_count = 0
                self.review_pending = True
                self.review_tries = 0
                log("对局已结束，教练记忆已重置，正在准备赛后复盘…")
                return {"reset_ws": True, "prompt": None, "state": None}

        # 2) 赛后自动复盘（三家统一支持，客户端写入战绩需几十秒，最多轮询约 3 分钟）
        if self.review_pending and not in_game and can_speak:
            self.review_tries += 1
            try:
                report = await asyncio.to_thread(call_tool, "get_last_game_report", {})
            except Exception:
                report = None
            lg = (report or {}).get("lastGame") or {}
            fresh = (
                lg.get("gameId")
                and lg.get("gameId") != self.last_reviewed_game
                and (lg.get("endedMinutesAgo") is not None and lg.get("endedMinutesAgo") <= 15)
            )
            if fresh:
                self.review_pending = False
                self.last_reviewed_game = lg.get("gameId")
                self.last_speak = time.monotonic()
                return {
                    "reset_ws": False,
                    "prompt": (
                        "对局刚结束，做一次赛后复盘，四句话以内：第一句报输赢和这把最能说明问题的一个数据；"
                        "第二、三句说输或赢的最主要原因（优先看小龙先锋男爵归属、前15分钟阵亡、经济差）；"
                        "最后一句给下一把一条具体能落地的调整。所有数字只用报告里的。"
                    ),
                    "state": report,
                }
            if self.review_tries >= 9:
                self.review_pending = False
                log("（赛后战绩尚未写入客户端，跳过自动复盘；稍后可按热键问「这把为什么输」）")

        # 3) 选人阶段最后准备期（FINALIZATION）关键隐患主动提醒（漏惩戒 / 纯菜刀队 / 纯 AP）
        if phase == "champ_select" and not in_game:
            try:
                cs_state = await asyncio.to_thread(call_tool, "get_champion_select", {})
                cs = (cs_state or {}).get("champSelect") or {}
                t_phase = ((cs.get("timer") or {}).get("phase") or "").upper()
                warnings = ((cs.get("teamCheck") or {}).get("warnings")) or []
                my_ids = tuple(p.get("championId") or 0 for p in (cs.get("myTeam") or []))
                warn_key = ("bp_warn", my_ids, tuple(warnings))
                if t_phase == "FINALIZATION" and warnings and warn_key != self.bp_warned_key:
                    state = cs_state
                    candidates.append((
                        warn_key,
                        f"选人进入最后准备阶段，发现关键隐患：{'；'.join(warnings)}。"
                        "用两句话以内赶紧提醒玩家检查召唤师技能、符文或开局出装应对。",
                    ))
            except Exception:
                pass

        # 4) 对局内地图关键资源刷新提醒（直接读取基于全量事件算好的 objectiveTimers，绝不因击杀刷屏漏报）
        if live:
            cur_gold = (((live.get("localPlayer") or {}).get("economy") or {}).get("currentGold")) or 0
            gold_tip = f"（顺带提醒玩家兜里有 {cur_gold} 金未花，先回城补装再接团）" if cur_gold >= 1400 else ""
            for timer in live.get("objectiveTimers") or []:
                name = timer.get("name")
                remain = timer.get("spawnsInSec")
                last_killed = timer.get("lastKilledSec", -1)
                if not name or not isinstance(remain, (int, float)):
                    continue
                key = ("obj", name, last_killed)
                if 30 <= remain <= 80 and key not in self.announced:
                    candidates.append((
                        key,
                        f"{name}还有 {int(remain)} 秒刷新{gold_tip}。用一两句话提醒玩家现在该提前推线、布视野还是回城补给。",
                    ))

        now = time.monotonic()
        if candidates and can_speak and now - self.last_speak > 45:
            chosen_key, chosen_prompt = candidates[0]
            if chosen_key:
                if chosen_key[0] == "bp_warn":
                    self.bp_warned_key = chosen_key
                elif chosen_key[0] == "obj":
                    self.announced.add(chosen_key)
            self.last_speak = now
            return {"reset_ws": False, "prompt": chosen_prompt, "state": state}
        return {"reset_ws": False, "prompt": None, "state": None}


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
        self.style = style
        self.instructions = build_instructions(style, voice=voice, has_tools=True)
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
        self._prefetch_task: asyncio.Task | None = None
        self._prefetch_at = 0.0
        self._tracker = ProactiveTracker()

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

    def _trigger_prefetch(self) -> None:
        """按下热键开口说话瞬间后台并行抓 2999/LCU，松键时直接用现成结果，省去松手后串行等待。"""
        if self._prefetch_task is not None and not self._prefetch_task.done():
            self._prefetch_task.cancel()
        self._prefetch_at = time.monotonic()
        self._prefetch_task = asyncio.create_task(asyncio.to_thread(self._fetch_context))

    async def _consume_prefetch(self) -> dict | None:
        task = self._prefetch_task
        self._prefetch_task = None
        # 若玩家按住说话超过 6 秒，预取快照偏旧，松手时重抓一次最新帧
        if task is not None and time.monotonic() - self._prefetch_at <= 6.0:
            try:
                return await asyncio.wait_for(task, timeout=3.5)
            except Exception:
                pass
        elif task is not None and not task.done():
            task.cancel()
        return await asyncio.to_thread(self._fetch_context)

    async def _start_talking(self) -> None:
        if self.ws is None:
            if self.player:
                self.player.beep("warn")
            self.log("（还没连上服务器，稍等两秒再按）")
            return
        if self.responding:  # 打断正在生成的回答
            await self._send({"type": "response.cancel"})
            self.responding = False
        if self.player:  # 无论何时按下热键，立即掐断正在播放的语音并给一声轻提示音
            self.player.clear()
            self.player.beep("start")
        await self._send({"type": "input_audio_buffer.clear"})
        self.bytes_sent = 0
        self.peak_level = 0
        self.recording = True
        self._trigger_prefetch()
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
            if self.player:
                self.player.beep("warn")
            self.log("⚠ 几乎没收到声音（麦克风可能没开/离太远），本次不发送。")
            await self._send({"type": "input_audio_buffer.clear"})
            return
        await self._send({"type": "input_audio_buffer.commit"})
        state = await self._consume_prefetch()
        await self._inject_fresh_state(state)
        await self._send({"type": "response.create"})
        self.log("… 思考中")

    @staticmethod
    def _format_game_time(state: dict) -> str:
        return format_state_stamp(state)

    @staticmethod
    def _fetch_context() -> dict:
        return fetch_best_context()

    async def _inject_fresh_state(self, state: dict | None = None) -> None:
        """把此刻的最新战局数据作为单条消息塞进对话并删除上一帧，杜绝模型翻旧账。"""
        try:
            if state is None:
                state = await asyncio.to_thread(self._fetch_context)
            stamp = format_state_stamp(state)
            note = ""
            if state.get("myTeam") is not None and not state.get("liveGame"):
                note = (
                    "\n注意：当前处于游戏加载或 2999 端口尚未就绪的过渡状态，暂时只有双方英雄阵容，"
                    "未读到实时KDA/经济；若需实时战况请让玩家一句话口述，绝不编造具体数字。"
                )
            text = (
                f"[系统注入·最新战局数据｜采集于 {datetime.now().strftime('%H:%M:%S')}（此刻，0秒前）"
                f"｜{stamp}｜版本 {dragon.version() or '未知'}]{note}\n"
                + json.dumps(state, ensure_ascii=False, separators=(",", ":"))
            )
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
        while True:
            await asyncio.sleep(20)
            if self.responding and time.monotonic() - self._responding_since > 45:
                self.responding = False
                if self.player:
                    self.player.clear()
                await self._send({"type": "response.cancel"})
                self.log("⚠ 回答超时已重置，请再问一次。")
            if self.ws is None or not self.proactive:
                continue
            can_speak = not self.recording and not self.responding
            action = await self._tracker.poll(can_speak=can_speak, log=self.log)
            if action["reset_ws"]:
                try:
                    if self.ws is not None:
                        await self.ws.close()
                except Exception:
                    pass
                continue
            if action["prompt"]:
                await self._speak_proactively(action["prompt"], action["state"])

    async def _handle_tool_call(self, call_id: str, name: str, arguments: str) -> None:
        self.log(f"[工具] {name}")
        try:
            args = json.loads(arguments) if arguments else {}
        except json.JSONDecodeError:
            args = {}
        try:
            result = await asyncio.to_thread(call_tool, name, args)
            output = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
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
            os.environ["HTTPS_PROXY"] = proxy_url
            os.environ["HTTP_PROXY"] = proxy_url
            os.environ["NO_PROXY"] = "127.0.0.1,localhost"
        else:
            os.environ.pop("HTTPS_PROXY", None)
            os.environ.pop("HTTP_PROXY", None)
        self._proxy_url = proxy_url

        # 启动即同步游戏版本数据（优先客户端，离线退回 Data Dragon），写进教练认知里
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
    config = load_config()
    provider = config.get("provider", "openai")
    input_dev = None
    if config.get("input_device") and config["input_device"] != "自动":
        input_dev = device_index_by_name(config["input_device"], "input")
    output_dev = None
    if config.get("output_device") and config["output_device"] != "系统默认":
        output_dev = device_index_by_name(config["output_device"], "output")
    common = dict(
        style=config["style"],
        gain=float(config["gain"]),
        ptt_scan=int(config["hotkey_scan"]),
        input_device=input_dev,
        output_device=output_dev,
        proactive=bool(config.get("proactive", True)),
    )
    if provider == "qwen":
        key = config.get("qwen_api_key", "").strip()
        if not key:
            print("未找到千问 API Key，请先在 coach_app.py 面板填写保存。")
            sys.exit(1)
        from qwen_coach import QwenCoach
        coach = QwenCoach(key, workspace=config.get("qwen_workspace", ""),
                          voice=config.get("qwen_voice", "Tina"), **common)
        voice_disp = config.get("qwen_voice", "Tina")
    elif provider == "doubao":
        app_id = config.get("doubao_app_id", "").strip()
        token = config.get("doubao_access_key", "").strip()
        if not app_id or not token:
            print("未找到豆包 App ID / Access Token，请先在 coach_app.py 面板填写保存。")
            sys.exit(1)
        from doubao_coach import DoubaoCoach
        coach = DoubaoCoach(app_id, token, voice=config.get("doubao_voice", "zh_female_vv_jupiter_bigtts"), **common)
        voice_disp = config.get("doubao_voice", "")
    else:
        key = load_api_key()
        if not key:
            print(f"未找到 OpenAI API key。请设置环境变量 OPENAI_API_KEY，或在 {KEY_FILE} 放入 key。")
            sys.exit(1)
        coach = VoiceCoach(key, voice=config["voice"], proxy=config.get("proxy", "auto"), **common)
        voice_disp = config["voice"]
    print(f"供应商={provider} 语音={voice_disp} 回答方式={config['style']} 热键={config['hotkey_name']}")
    try:
        asyncio.run(coach.run())
    except KeyboardInterrupt:
        print("\n已退出。")


if __name__ == "__main__":
    main()
