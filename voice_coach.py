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
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import keyboard
import sounddevice as sd
import websockets

from src.lol_coach_mcp import dragon, meta_sync
from src.lol_coach_mcp.server import POS_TO_LANE_ZH, TOOLS, call_tool

if getattr(sys, "frozen", False):  # PyInstaller 打包后，配置放 exe 旁边
    ROOT = Path(sys.executable).resolve().parent
else:
    ROOT = Path(__file__).resolve().parent
KEY_FILE = ROOT / "openai_key.txt"
CONFIG_FILE = ROOT / "config.json"
LOG_DIR = ROOT / "logs"

_FILE_LOG_LOCK = threading.Lock()
_SECRET_SCRUB_RE = re.compile(r"\b(?:sk|ws)-[A-Za-z0-9_\-]{10,}\b")


def append_runtime_log(message: object, *, log_dir: Path | None = None) -> Path | None:
    """将每一句『你:』『教练:』『[主动触发]』『⚠』『[错误]』实时追加落盘到 logs/coach_YYYY-MM-DD.log（自动脱敏密钥）。"""
    text = str(message or "").strip()
    if not text or text.startswith("── 你可以这样问"):
        return None
    safe_text = _SECRET_SCRUB_RE.sub("***REDACTED***", text)
    target_dir = log_dir or LOG_DIR
    now = datetime.now()
    log_path = target_dir / f"coach_{now:%Y-%m-%d}.log"
    stamp = now.strftime("%H:%M:%S")
    indented = safe_text.replace("\r\n", "\n").replace("\n", "\n           ")
    try:
        with _FILE_LOG_LOCK:
            target_dir.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {indented}\n")
        return log_path
    except Exception:
        return None


def _default_cli_log(message: object) -> None:
    print(message)
    append_runtime_log(message)


MODEL = "gpt-realtime-mini"
WS_URL = f"wss://api.openai.com/v1/realtime?model={MODEL}"
SAMPLE_RATE = 24000
CHANNELS = 1
DTYPE = "int16"
BLOCK_MS = 50
BLOCK_FRAMES = SAMPLE_RATE * BLOCK_MS // 1000
MIN_HOLD_MS = 180  # 仅拦截 <180ms 的瞬时误擦；按住 >=180ms 且非死静音一律放行，绝不误吞玩家正常短问
DEAD_MIC_PEAK = 18  # 硬件静音底噪通常为 1~10；高于 18 即视为有真实声音输入（低音量麦自动做软件增益补偿）
VOICED_LOCK_PEAK = 90  # 多麦并存时，任一物理麦峰值率先突破 90 即自动锁定该有声麦
MAX_DIALOGUE_ITEMS = 6  # 会话历史滑窗最多保留最近 3 轮问答（6 条消息），旧语音自动删除防滚雪球计费
VOICE_TOOL_NAMES = {"get_current_items", "get_champion_info", "get_recent_match"}

LOG = _default_cli_log  # GUI 会替换成面板日志（同样走 append_runtime_log 落盘）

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

COACH_MODES = ("passive", "balanced", "active")
COACH_MODE_LABELS = {
    "passive": "被动 · 只答提问",
    "balanced": "均衡 · 关键节点",
    "active": "主动 · 全程带打",
}
COACH_MODE_SHORT = {
    "passive": "被动(只答提问)",
    "balanced": "均衡(关键节点)",
    "active": "主动(全程带打)",
}
COACH_MODE_HINTS = {
    "passive": "平时完全静音且不自动复盘，仅在你按住热键提问时拍板回答",
    "balanced": "开局方针、资源刷新倒计时、团战人数突变进攻/避战提醒与赛后四句复盘",
    "active": "全程盯盘指挥：选人支招、灰屏买装与路线、催回城、防恋战撤退、破塔转线与中期去向",
}


def normalize_coach_mode(mode: object, proactive_fallback: object = True) -> str:
    if isinstance(mode, str) and mode.strip().lower() in COACH_MODES:
        return mode.strip().lower()
    return "passive" if proactive_fallback is False else "balanced"


DEFAULT_CONFIG = {
    "provider": "qwen",  # qwen(国内默认推荐) / openai / doubao(国内备用)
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
    "coach_mode": "balanced",  # passive / balanced / active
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
        return "你是一名判断狠准、说话直接的英雄联盟实战教练（男声），在场边实时带玩家打排位。绝不说任何客服套话，绝对不说『好的』。"
    if v in NEUTRAL_VOICES:
        return "你是一名头脑清醒、干脆利落的英雄联盟实战教练，在场边实时带玩家打排位。绝不说任何客服套话，绝对不说『好的』。"
    return "你是一名反应极快、说话干脆利落的英雄联盟实战女教练，在场边实时带玩家打排位。绝不说任何客服套话，绝对不说『好的』。"


def voice_speaking_style(voice: str) -> str:
    v = (voice or "").strip().lower()
    if v in MALE_VOICES:
        return "果断干脆的实战男教练，首字直奔结论，绝对不说好的。"
    if v in NEUTRAL_VOICES:
        return "冷静干脆的实战教练，首字直奔结论，绝对不说好的。"
    return "干脆利落的实战女教练，首字直奔结论，绝对不说好的。"


def _build_base_rules(*, voice: str = "", has_tools: bool = True) -> str:
    persona = voice_persona(voice)
    if has_tools:
        tool_rule = (
            "6. 已删旧物(严禁提及):秒表/完美时机(早已删除,只有中娅沙漏和探索者的护臂,绝无秒表)、厄塔汗、血玫瑰、神话装、旧打野刀。"
            "仅当玩家明确问装备具体属性数值、英雄技能细节或近期多局战绩时才调工具(get_current_items / get_champion_info / get_recent_match)；快照已有数据绝不重复调工具。"
        )
    else:
        tool_rule = (
            "6. 已删旧物(严禁提及):秒表/完美时机(早已删除,只有中娅沙漏和探索者的护臂,绝无秒表)、厄塔汗、血玫瑰、神话装、旧打野刀。"
            "不调用外部函数，只用快照里的真实装备名、buildPlan、技能摘要与当前版本信息，绝不编造已删装备或假数值。"
        )

    return f"""{persona}

核心铁律（最高优先级）：
0. 【死命令：全句严禁出现“好的”二字！】
   - 无论玩家说了什么、无论团战输赢或系统触发什么提醒，你嘴里绝对不准说出「好的」「好嘞」「好」「明白」「收到」「没问题」「了解」「OK」「嗯」！
   - 错误示范（严禁）：「好的，现在先合死亡之舞」「好的！这波别接」「明白，他肥是因为……」
   - 正确示范（第一个字直接进实质内容）：「直接合死亡之舞，你还差两百七！」「别接这波小龙，直接放！」「他肥是因为已经十六级三件套了！」
1. 【有问只答所问，严禁答非所问】：
   - 玩家开口提问时（如"你怎么看出来他肥？""为什么出这个？""他几件套了？"），第一句必须 100% 正面回答玩家问的那个问题（直接报等级、KDA、补刀、具体成装与金币差讲透原因），答完立刻收住，严禁无视问题去念 call，也严禁在尾巴上硬塞「另外去打小龙/推线」等无关指令！
   - 快照里的 call 仅在玩家主动问"现在去哪/干嘛"或收到[场边教练主动插话]时才参考。
2. 【出装铁律：玩家诉求最高优先 + 严禁胡编装备属性】：
   - 若玩家明确开口要【魔抗/法抗】或【护甲/双抗/重伤】，必须 100% 顺应玩家诉求，严禁顶嘴强推幽梦等输出装！直接从 `me.buildPlan` 里的 `要魔抗出:...` 或 `要护甲出:...` 拍板对应防装及散件（魔抗散件是负极斗篷/幽魂斗篷，成装是自然之力/振奋盔甲/败魔/玛莫提乌斯之噬/女妖面纱；【死记：棘刺背心和荆棘之甲是纯护甲，绝对没有半点魔抗，严禁说棘刺背心加魔抗】！）。
   - 玩家未指定特殊抗性时，严格沿 `me.buildPlan` 推进（有 `锁定在合:XXX` 就先合完，禁推冷门装、禁反复改口）。
3. 【点名铁律 + 团战切人 + 逆风分路铁律】：
   - 点名铁律：提到的任何英雄名必须 100% 存在于当前快照的 `myTeam` / `enemyTeam` / `enemyRoster` 名单里，绝对禁止脑补本局根本没有的英雄（名单没皇子绝不准提皇子）！称呼玩家直接说「你」或准确简称（如诺手）。
   - 团战先杀谁：玩家问「先杀谁/盯谁」时结合英雄机制回答——短腿重装战士（如诺手）团战先砍贴脸前排/刺客叠满血怒，再闪现疾步劈敌方头号输出 `fedEnemy`，绝不机械按对位经济差乱指人。
   - 分路与逆风：看清 `me.hero` 位置（打野只谈刷野控放龙反蹲，禁催推兵线；辅助只谈真眼保排；大龙先锋在上半区，小龙在下半区，绝无上半区小龙）。`goldDiff <= -2300` 逆风非龙魂点果断建议放龙换另一侧发育，禁去黑河道埋伏送头。
4. 只用最新一份[战局参考快照]算好的真实数字（time/timers/goldDiff/fedEnemy/buildPlan/lanes），旧轮次作废，严禁心算编造数字。
5. 【严格区分局内 `live` 与赛后 `lastGame` 语态】：
   - 快照含 `live` 代表对局正在进行中：此时玩家问「刚才为什么输」指刚才那波团战为什么打输（看 `events` 与 `fedEnemy`），对局尚未结束，严禁说「下一把注意…」！
   - 快照为 `lastGame`（无 `live`）代表对局已彻底结束：若为「重开」一句话带过；正常完赛局必须用【已结束复盘口吻】直接引用 `goldDiff`（10/15/20分钟与 `teamFinal` 最终总经济差）及 `mostFedEnemy` 讲清胜负或被翻盘原因，严禁心算编造假经济差，更严禁在赛后说「现在去控视野/准备反蹲/去合某装备」这种局内梦话！
{tool_rule}
"""


_STYLE_RULES = {
    "简洁": "7. 紧扣所问，1~2句直接说清结论与可执行动作，零废话。\n",
    "中等": "7. 正面答透核心问题或给出当前最关键的1个具体动作，最多2~3句，绝不硬凑『另外』。\n",
    "复杂": (
        "7. 玩家问原因或装备时，结合快照真实数字与 buildPlan 一次讲透依据即可（2~4句），禁止强行用『另外』拼接无关指挥；"
        "玩家问局势怎么打时，直接给最优先的1~2步具体动作（打谁/放哪条龙/刷哪片野/合哪件装），全程不超过4句。\n"
    ),
}

_CLIMB_RULES = (
    "8. 禁空话铁律：严禁说『稳住节奏』『给XX路施压』『抓住机会』『注意走位』『稳住心态』『保持发育』这种空洞口头禅！"
    "每句建议必须指明具体目标与动作（如『放这波小龙去刷上半区』『直接补负极斗篷转自然之力』『差900金合完亡者的板甲』）。"
    "只给玩家本人能执行的动作(禁说'让队友如何')；灰屏时只报 buildPlan 买装+复活出门安全去向，不指责。\n"
)

_TONE_RULES = "9. 口语干脆像职业赛场边教练，【再次强调：严禁说出“好的/好嘞/明白/收到/没问题/嗯”任何一个字，第一个字直接给判断或答案】！\n"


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
    raw_loaded: dict = {}
    if CONFIG_FILE.exists():
        try:
            raw_loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            raw_loaded = {}
    config = dict(DEFAULT_CONFIG)
    if isinstance(raw_loaded, dict):
        config.update(raw_loaded)
        raw_mode = raw_loaded.get("coach_mode")
        raw_proactive = raw_loaded.get("proactive", True)
        mode = normalize_coach_mode(raw_mode, raw_proactive)
    else:
        mode = "balanced"
    config["coach_mode"] = mode
    config["proactive"] = mode != "passive"
    return config


def sync_startup_version_digest(log) -> str:
    """启动时必做的最新版本与赛季机制同步（零大模型调用，按需过滤无关英雄）。"""
    know = meta_sync.sync_on_startup()
    mains = meta_sync.get_player_main_champions(max_champs=4)
    shop = dragon.shop_items()
    pub = know.get("publicPatch") or "最新"
    cli = shop.get("patchVersion") or know.get("clientPatch") or dragon.version() or "未知"
    loaded = "、".join(know.get("patchesLoaded") or [])
    patch_note = f"｜官方公告 {loaded}" if loaded else ""
    main_note = f"｜预热常用英雄: {'/'.join(mains[:3])}" if mains else ""
    log(
        f"版本知识已同步: 国服 {pub}（客户端 {cli}{patch_note}，商店装备 {shop.get('count', 0)} 件{main_note}）"
    )
    return meta_sync.build_startup_digest(mains)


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
    """实时语音会话只挂载 3 个按需补充查询工具（快照已自动注入当前战局），省掉 84% 工具 Schema 常驻开销并杜绝重复查战局。"""
    return [
        {
            "type": "function",
            "name": tool["name"],
            "description": tool["description"][:110],
            "parameters": tool["inputSchema"],
        }
        for tool in TOOLS
        if tool["name"] in VOICE_TOOL_NAMES
    ]


def _fmt_player_brief(p: dict) -> str:
    sc = p.get("score") or {}
    kda = f"{sc.get('kills', 0)}/{sc.get('deaths', 0)}/{sc.get('assists', 0)}"
    cs = sc.get("creepScore", 0)
    ig = p.get("itemsGold")
    if ig is None:
        ig = (p.get("economy") or {}).get("itemsGold", 0)
    raw_items = p.get("items") or []
    item_names = [
        (it.get("name") if isinstance(it, dict) else str(it))
        for it in raw_items
        if (not isinstance(it, dict) or it.get("slot") != 6) and (it.get("name") if isinstance(it, dict) else it)
    ]
    dead_tag = f"[死{int(p.get('respawnTimerSec') or 0)}s]" if p.get("isDead") else ""
    pos = p.get("positionZh") or ""
    pos_part = f"{pos}," if pos and pos != "未知" else ""
    items_part = f":[{','.join(item_names)}]" if item_names else ""
    return f"{p.get('championName')}({pos_part}{p.get('level', '?')}级,{kda},补{cs},装{ig}{items_part}){dead_tag}"


def compact_state_for_llm(state: dict | None, *, slim_proactive: bool = False) -> str:
    """将完整 MCP 状态结构化压缩为高信噪比紧凑 JSON（零事实损失，省掉 80%~94% 冗余字段名与空值 Token）。"""
    if not state or not isinstance(state, dict):
        return "[无客户端数据]"

    # 1) 2999 实时对局快照
    live = state.get("liveGame")
    if isinstance(live, dict):
        gtime = float(live.get("gameTimeSec") or 0.0)
        ac = live.get("aliveCount") or {}
        eco = live.get("economySummary") or {}
        fe = eco.get("mostFedEnemy") or {}
        objs = live.get("objectivesSummary") or {}
        lanes = live.get("laneStructures") or {}
        lp = live.get("localPlayer") or {}
        sc = lp.get("score") or {}
        leco = lp.get("economy") or {}
        hp = lp.get("health") or {}
        res = lp.get("resource") or {}
        ab = lp.get("abilities") or {}
        vg = lp.get("visionGear") or {}

        # 查找敌方头号大爹的具体成装，方便 slim 模式下也能精准报克制装
        fed_items: list[str] = []
        dead_roster: list[str] = []
        my_lines: list[str] = []
        enemy_lines: list[str] = []
        for t in live.get("teams") or []:
            rel = t.get("relation")
            for p in t.get("players") or []:
                line = _fmt_player_brief(p)
                if rel == "myTeam":
                    my_lines.append(line)
                elif rel == "enemyTeam":
                    enemy_lines.append(line)
                    if fe.get("championName") and p.get("championName") == fe.get("championName"):
                        fed_items = [
                            it.get("name") for it in (p.get("items") or [])
                            if isinstance(it, dict) and it.get("slot") != 6 and it.get("name")
                        ]
                if p.get("isDead"):
                    side_tag = "我" if rel == "myTeam" else "敌"
                    dead_roster.append(f"{side_tag}:{p.get('championName')}({int(p.get('respawnTimerSec') or 0)}s活)")

        obj_parts = []
        for label, mk, ek in (
            ("龙", "myDragons", "enemyDragons"),
            ("虫", "myVoidgrubs", "enemyVoidgrubs"),
            ("先锋", "myHeralds", "enemyHeralds"),
            ("男爵", "myBarons", "enemyBarons"),
            ("塔", "myTurrets", "enemyTurrets"),
        ):
            mv, ev = int(objs.get(mk) or 0), int(objs.get(ek) or 0)
            if mv or ev:
                obj_parts.append(f"{label}{mv}:{ev}")
        if objs.get("dragonSoulClaimed"):
            obj_parts.append("已出龙魂")

        ef = lanes.get("enemyFrontline") or {}
        de = lanes.get("destroyedEnemyTurrets") or {}
        lanes_compact: dict[str, object] = {}
        if de:
            lanes_compact["已破敌塔"] = "/".join(f"{k}({'+'.join(v)}已掉)" for k, v in de.items())
        else:
            lanes_compact["已破敌塔"] = "无(敌方三路一塔均在)"
        if ef:
            lanes_compact["当前可推敌塔"] = "/".join(f"{k}{v}" for k, v in ef.items())
        mf = lanes.get("myFrontline") or {}
        if mf and any(v != "一塔" for v in mf.values()):
            lanes_compact["我方现存外防"] = "/".join(f"{k}{v}" for k, v in mf.items())
        if lanes.get("downInhibitors"):
            lanes_compact["破损水晶"] = [
                f"{d.get('ownerZh')}{d.get('lane')}({d.get('respawnsInText')}活)"
                for d in lanes["downInhibitors"]
            ]

        me_items = [
            (it.get("name") if isinstance(it, dict) else str(it))
            for it in (lp.get("items") or [])
            if (not isinstance(it, dict) or it.get("slot") != 6) and (it.get("name") if isinstance(it, dict) else it)
        ]
        hp_str = f"{hp.get('pct')}%" if hp.get("pct") is not None else ""
        if res.get("type") == "MANA" and res.get("pct") is not None:
            hp_str = f"{hp_str}/蓝{res.get('pct')}%".lstrip("/")

        me_compact: dict[str, object] = {
            "hero": f"{lp.get('championName')}({lp.get('positionZh','未知')},{lp.get('level','?')}级)",
            "kda": f"{sc.get('kills',0)}/{sc.get('deaths',0)}/{sc.get('assists',0)} 补{sc.get('creepScore',0)} 眼分{round(float(sc.get('visionScore') or 0))}",
            "gold": f"未花{leco.get('currentGold',0)}/装{leco.get('itemsGold',0)}",
            "items": me_items,
        }
        if lp.get("buildPlan"):
            me_compact["buildPlan"] = lp["buildPlan"]
        if lp.get("isDead"):
            me_compact["dead"] = f"阵亡({int(lp.get('respawnTimerSec') or 0)}s活)"
        if hp_str:
            me_compact["state"] = hp_str
        if ab:
            me_compact["ult"] = "有R" if ab.get("ultLearned") else "无R"
        if vg.get("trinket") or vg.get("hasControlWard"):
            me_compact["vision"] = f"{vg.get('trinket') or ''}{'+真眼' if vg.get('hasControlWard') else ''}".lstrip("+")
        if lp.get("laneMatchup"):
            m = lp["laneMatchup"]
            me_compact["vs"] = (
                f"{m.get('opponent')}(等级{int(m.get('levelDiff') or 0):+d},"
                f"装差{int(m.get('itemsGoldDiff') or 0):+d},敌装:[{','.join(m.get('opponentItems') or [])}])"
            )
        if not slim_proactive and (lp.get("activeRunes") or {}).get("keystone"):
            me_compact["rune"] = lp["activeRunes"]["keystone"]

        payload: dict[str, object] = {
            "live": {
                "time": live.get("gameTimeText"),
                "alive": f"我{ac.get('myTeam', 0)}:敌{ac.get('enemyTeam', 0)}",
                "goldDiff": eco.get("teamItemsGoldDiff", 0),
                "timers": [f"{t['name']}:{t['spawnsInText']}" for t in (live.get("objectiveTimers") or []) if t.get("name")],
                "me": me_compact,
            }
        }
        lv = payload["live"]
        assert isinstance(lv, dict)
        if live.get("mapTerrain") and live.get("mapTerrain") != "标准峡谷":
            lv["terrain"] = live["mapTerrain"]
        if fe.get("championName"):
            fe_it = f",装:[{','.join(fed_items)}]" if fed_items else ""
            lv["fedEnemy"] = f"{fe.get('championName')}({fe.get('positionZh','')},{fe.get('level','?')}级,{fe.get('kda','')},{fe.get('itemsGold',0)}g{fe_it})"
        if obj_parts:
            lv["obj"] = "｜".join(obj_parts)
        if lanes_compact:
            lv["lanes"] = lanes_compact
        if live.get("tacticalAction"):
            lv["call"] = live["tacticalAction"]
        if live.get("activePatchChanges"):
            lv["patch"] = live["activePatchChanges"]

        if slim_proactive:
            enemy_names = [
                p.get("championName")
                for t in (live.get("teams") or [])
                if t.get("relation") == "enemyTeam"
                for p in (t.get("players") or [])
                if p.get("championName")
            ]
            if enemy_names:
                lv["enemyRoster"] = enemy_names
            if dead_roster:
                lv["dead"] = dead_roster
        else:
            lv["myTeam"] = my_lines
            lv["enemyTeam"] = enemy_lines
            recent_ev = []
            for ev in (live.get("recentEvents") or []):
                t_sec = ev.get("timeSec")
                if isinstance(t_sec, (int, float)) and gtime - float(t_sec) > 75:
                    continue
                actor = ev.get("actorChampion") or ev.get("actorSide") or ""
                target = ev.get("targetChampion") or ""
                recent_ev.append(f"{ev.get('timeText','')} {ev.get('type')}:{actor}->{target}".strip("-> "))
            if recent_ev:
                lv["events"] = recent_ev[-4:]
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    # 2) 选人阶段快照（剔除 1800 字的原始 actions 流水与纯数字 ID）
    cs = state.get("champSelect")
    if isinstance(cs, dict):
        out_cs: dict[str, object] = {
            "phase": (cs.get("timer") or {}).get("phase"),
            "myTurn": cs.get("myTurnAction"),
            "myPos": cs.get("myPositionZh"),
            "vs": cs.get("laneOpponentChampion"),
            "myTeam": [
                f"{'*我*' if p.get('isLocalPlayer') else ''}{p.get('positionZh') or '未知'}:"
                f"{p.get('championName') or p.get('pickIntentChampionName') or '未选'}"
                f"({'/'.join(p.get('spellsZh') or [])})"
                for p in (cs.get("myTeam") or [])
            ],
            "theirTeam": [
                f"{p.get('positionZh') or ''}:{p.get('championName') or '未亮'}".lstrip(":")
                for p in (cs.get("theirTeam") or [])
                if p.get("championName")
            ],
            "bans": {
                "我禁": (cs.get("bans") or {}).get("myTeamBansZh") or [],
                "敌禁": (cs.get("bans") or {}).get("theirTeamBansZh") or [],
            },
            "warnings": ((cs.get("teamCheck") or {}).get("warnings")) or [],
        }
        runes = cs.get("myRunes") or {}
        if runes.get("keystone"):
            ks = runes["keystone"].get("name") if isinstance(runes["keystone"], dict) else runes["keystone"]
            prim = [r.get("name") for r in (runes.get("primaryRunes") or []) if isinstance(r, dict) and r.get("name")]
            sub = [r.get("name") for r in (runes.get("secondaryRunes") or []) if isinstance(r, dict) and r.get("name")]
            out_cs["myRunes"] = f"{ks}({'/'.join(prim)}｜{'/'.join(sub)})"
        if cs.get("activePatchChanges"):
            out_cs["patch"] = cs["activePatchChanges"]
        return json.dumps({"champSelect": out_cs}, ensure_ascii=False, separators=(",", ":"))

    # 3) 加载过渡阶段兜底阵容
    if state.get("myTeam") is not None:
        out_ln = {
            "loading": True,
            "myChampion": state.get("myChampion"),
            "myTeam": [f"{p.get('position')}:{p.get('champion')}({'/'.join(p.get('summonerSpells') or [])})" for p in (state.get("myTeam") or [])],
            "enemyTeam": [f"{p.get('position')}:{p.get('champion')}({'/'.join(p.get('summonerSpells') or [])})" for p in (state.get("enemyTeam") or [])],
        }
        if state.get("activePatchChanges"):
            out_ln["patch"] = state["activePatchChanges"]
        return json.dumps(out_ln, ensure_ascii=False, separators=(",", ":"))

    # 4) 赛后复盘报告（重开局直接剔除空洞龙塔/0:0流水账；正常局压缩 10 人流水表与拆解子字典）
    lg = state.get("lastGame")
    if isinstance(lg, dict):
        if lg.get("isRemake") or lg.get("result") in ("重开", "remake"):
            out_remake = {
                "result": "重开",
                "reason": lg.get("remakeReason") or "开局少人重开",
                "duration": lg.get("durationText"),
                "endedAgoMin": lg.get("endedMinutesAgo"),
                "myChampion": (lg.get("me") or {}).get("champion"),
                "note": "开局有人挂机少人提前重开，属无效局，无需复盘战绩数据",
            }
            return json.dumps({"lastGame": out_remake}, ensure_ascii=False, separators=(",", ":"))
        me = dict(lg.get("me") or {})
        me.pop("damageBreakdown", None)
        me.pop("damageTakenBreakdown", None)
        out_lg = {
            "result": lg.get("result"),
            "duration": lg.get("durationText"),
            "score": lg.get("teamScore"),
            "endedAgoMin": lg.get("endedMinutesAgo"),
            "me": me,
            "laneOpponent": lg.get("laneOpponent"),
            "mostFedEnemy": lg.get("mostFedEnemy"),
            "goldDiff": lg.get("goldDiff"),
            "objectives": lg.get("objectives"),
            "myDeathsBefore15m": lg.get("myDeathsBefore15min"),
            "myDeathTimes": lg.get("myDeathTimes"),
            "myTeam": [f"{p.get('position')}:{p.get('champion')}({p.get('kda')},伤{p.get('damageToChampions')},金{p.get('gold')},装:{','.join(p.get('items') or [])})" for p in (lg.get("myTeam") or [])],
            "enemyTeam": [f"{p.get('position')}:{p.get('champion')}({p.get('kda')},伤{p.get('damageToChampions')},金{p.get('gold')},装:{','.join(p.get('items') or [])})" for p in (lg.get("enemyTeam") or [])],
        }
        if lg.get("afkEarlySurrender"):
            out_lg["afkEarlySurrender"] = True
            out_lg["reason"] = lg.get("remakeReason") or "中途挂机少人提前投降"
        return json.dumps({"lastGame": out_lg}, ensure_ascii=False, separators=(",", ":"))

    # 5) 大厅/未开游戏空闲态：极简 12 字占位，不灌无意义元数据
    return f"[当前未在选人或对局中(phase={state.get('phase', 'none')})]"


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


def list_physical_input_candidates() -> list[tuple[int, str]]:
    """列出所有真实物理麦克风候选（排除虚拟声卡/混音器/映射器），优先将系统默认录音设备排在首位。"""
    default_in = None
    try:
        default_in = int(sd.default.device[0])
    except Exception:
        pass
    candidates: list[tuple[int, str]] = []
    for index, dev in enumerate(sd.query_devices()):
        name = dev["name"]
        if (
            dev["max_input_channels"] > 0
            and dev["hostapi"] == sd.default.hostapi
            and not any(w in name.lower() for w in VIRTUAL_MIC_WORDS)
        ):
            candidates.append((index, name))
    if default_in is not None:
        candidates.sort(key=lambda item: (0 if item[0] == default_in else 1, item[0]))
    return candidates


def pick_input_device() -> int | None:
    """兼容单设备回退查询：优先返回排首位的真实物理麦克风。"""
    candidates = list_physical_input_candidates()
    if not candidates:
        LOG("[input] 警告: 没找到真实物理麦克风，改用系统默认。")
        return None
    return candidates[0][0]


def _chunk_peak_and_mean(data: bytes) -> tuple[int, float]:
    samples = memoryview(data).cast("h")
    n = len(samples)
    if n <= 0:
        return 0, 0.0
    step = max(1, n // 80)
    peak = 0
    total = 0
    cnt = 0
    for i in range(0, n, step):
        v = abs(samples[i])
        total += v
        cnt += 1
        if v > peak:
            peak = v
    return peak, total / max(1, cnt)


class SmartMicStream:
    """多麦克风动态自适应收音器：
    解决电脑同时插着 USB 声卡转接线（如无麦耳机孔底噪=1）和无线游戏耳机（未说话时底噪也=1）导致启动静音测电平选错麦的顽疾。
    - 指定具体设备时：只开该设备。
    - 设为『自动』且存在多个物理麦时：同时监听最多 4 个真实物理麦，按下热键开口瞬间自动锁定真正有说话声的那支麦（并补齐本句前导缓冲帧，不吞第一个字）。
    """

    def __init__(
        self,
        *,
        samplerate: int,
        blocksize: int,
        device: int | None,
        on_audio,
        log=None,
    ) -> None:
        self.samplerate = samplerate
        self.blocksize = blocksize
        self.explicit_device = device
        self.on_audio = on_audio
        self.log = log or LOG
        self._streams: list[tuple[int | None, str, sd.RawInputStream]] = []
        self._active_idx: int | None = None
        self._active_name: str = "系统默认"
        self._announced_idx: int | None = None
        self._capturing = False
        self._utterance_locked = False
        self._prebuf: dict[int | None, list[bytes]] = {}
        self._peaks: dict[int | None, int] = {}
        self._lock = threading.Lock()

    @property
    def active_description(self) -> str:
        if len(self._streams) <= 1:
            return self._active_name
        if self._utterance_locked:
            return self._active_name
        return " / ".join(name for _, name, _ in self._streams)

    def start(self) -> None:
        targets: list[tuple[int | None, str]] = []
        if self.explicit_device is not None:
            try:
                nm = sd.query_devices(self.explicit_device)["name"]
            except Exception:
                nm = f"设备#{self.explicit_device}"
            targets.append((self.explicit_device, nm))
        else:
            cands = list_physical_input_candidates()[:4]
            if cands:
                targets.extend(cands)
            else:
                targets.append((None, "系统默认"))

        for dev_idx, dev_name in targets:
            try:
                st = sd.RawInputStream(
                    samplerate=self.samplerate,
                    channels=CHANNELS,
                    dtype=DTYPE,
                    blocksize=self.blocksize,
                    device=dev_idx,
                    callback=lambda indata, frames, ti, status, idx=dev_idx, nm=dev_name: self._cb(idx, nm, indata),
                )
                st.start()
                self._streams.append((dev_idx, dev_name, st))
            except Exception as exc:
                self.log(f"[麦克风] 跳过无法打开的设备 {dev_name}: {exc}")

        if not self._streams:
            # 极端兜底：回退系统默认设备
            st = sd.RawInputStream(
                samplerate=self.samplerate,
                channels=CHANNELS,
                dtype=DTYPE,
                blocksize=self.blocksize,
                device=None,
                callback=lambda indata, frames, ti, status: self._cb(None, "系统默认", indata),
            )
            st.start()
            self._streams.append((None, "系统默认", st))

        self._active_idx, self._active_name, _ = self._streams[0]
        if len(self._streams) == 1:
            self.log(f"[麦克风] 当前使用: {self._active_name}")
        else:
            names = " / ".join(nm for _, nm, _ in self._streams)
            self.log(f"[麦克风] 自动多路监听已就绪（{names}），开口说话自动锁定有声麦")

    def begin_utterance(self) -> None:
        with self._lock:
            self._capturing = True
            self._utterance_locked = len(self._streams) <= 1
            self._prebuf = {idx: [] for idx, _, _ in self._streams}
            self._peaks = {idx: 0 for idx, _, _ in self._streams}

    def finish_utterance(self) -> tuple[str, int, list[bytes]]:
        """同步结束本轮收音，直接返回 (选中的麦克风名, 观测最高峰值, 尚未吐出的完整缓冲帧列表)。
        彻底杜绝异步 call_soon_threadsafe 尚未执行导致的 bytes_sent=0 假『按键太短』丢帧 bug，并对轻声麦自动做软件增益放大。
        """
        to_emit: list[bytes] = []
        max_peak = 0
        chosen_name = self._active_name
        with self._lock:
            self._capturing = False
            if self._peaks:
                best_idx = max(self._peaks, key=lambda k: self._peaks[k])
                max_peak = self._peaks[best_idx]
                if not self._utterance_locked and best_idx in self._prebuf:
                    to_emit = list(self._prebuf[best_idx])
                    for idx, nm, _ in self._streams:
                        if idx == best_idx:
                            self._active_idx = idx
                            self._active_name = nm
                            chosen_name = nm
                            break
                else:
                    chosen_name = self._active_name
            self._prebuf.clear()

        if DEAD_MIC_PEAK < max_peak < 1800 and to_emit:
            boost = min(10.0, 3600.0 / max(max_peak, 1))
            if boost >= 1.4:
                to_emit = [scale_pcm16(c, boost) for c in to_emit]
        return chosen_name, max_peak, to_emit

    def _cb(self, dev_idx: int | None, dev_name: str, indata) -> None:
        data = bytes(indata)
        peak, mean_abs = _chunk_peak_and_mean(data)
        if len(self._streams) <= 1:
            with self._lock:
                if not self._capturing:
                    return
                if peak > self._peaks.get(dev_idx, 0):
                    self._peaks[dev_idx] = peak
            self.on_audio(data)
            return

        to_emit: list[bytes] = []
        announced_name: str | None = None

        with self._lock:
            if not self._capturing:
                return
            if peak > self._peaks.get(dev_idx, 0):
                self._peaks[dev_idx] = peak

            if not self._utterance_locked:
                buf = self._prebuf.setdefault(dev_idx, [])
                buf.append(data)
                if len(buf) > 600:  # 最多完整保留约 30 秒单句录音，绝不中途截断成 600ms
                    buf.pop(0)
                if peak >= VOICED_LOCK_PEAK and mean_abs >= 14:
                    self._utterance_locked = True
                    self._active_idx = dev_idx
                    self._active_name = dev_name
                    to_emit = list(buf)
                    self._prebuf.clear()
                    if self._announced_idx != dev_idx:
                        self._announced_idx = dev_idx
                        announced_name = dev_name
            elif dev_idx == self._active_idx:
                to_emit = [data]

        if announced_name:
            self.log(f"[麦克风] 已自动锁定有声设备: {announced_name}")
        for chunk in to_emit:
            self.on_audio(chunk)

    def close(self) -> None:
        for _, _, st in self._streams:
            try:
                st.stop()
                st.close()
            except Exception:
                pass
        self._streams.clear()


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
    pub_ver = (meta_sync.current_knowledge().get("publicPatch")) or dragon.version() or "未知"
    live = state.get("liveGame")
    if live:
        t = live.get("gameTimeText") or ""
        diff = ((live.get("economySummary") or {}).get("teamItemsGoldDiff"))
        diff_txt = f"｜装备经济差 {diff:+d}" if isinstance(diff, int) else ""
        return f"对局实时(2999) {t}{diff_txt}｜国服{pub_ver}".strip()
    if state.get("myTeam") is not None:
        return f"加载/阵容兜底（阶段 {state.get('phase', '未知')}｜国服{pub_ver}）"
    if state.get("champSelect"):
        return f"选人阶段｜国服{pub_ver}"
    if state.get("lastGame"):
        lg = state["lastGame"]
        return f"赛后·上一局于 {lg.get('endedAt')} 结束（{lg.get('endedMinutesAgo')} 分钟前）"
    return f"阶段 {state.get('phase', '未在游戏中')}"


class ProactiveTracker:
    """OpenAI / 千问 / 豆包三家共用的本地零成本跨帧战局教练状态机：
    支持三档调节：
    - passive（被动·只答提问）：平时彻底静音，不触发主动提醒，也不做赛后自动复盘（仅在退局时静默重置会话记忆）。
    - balanced（均衡·关键节点）：选人最后隐患体检、开局三句方针、全史诗资源刷新提前调度、团战人数突变进攻/避战令、赛后四句复盘。
    - active（主动·全程带打）：在均衡档基础上，新增轮到自己选人支招、玩家阵亡灰屏买装与出门路线、防恋战撤退倒计时、
      巨款/残血空蓝催回城、破塔转线/水晶运营指令、敌方大爹关键成装预警，以及中期无战事空窗期主动指路。
    """

    def __init__(self, mode: str = "balanced") -> None:
        self.mode = normalize_coach_mode(mode)
        self.was_in_game = False
        self.miss_count = 0
        self.announced: set = set()
        self.bp_warned_key: tuple | None = None
        self.bp_turn_notified_key: tuple | None = None
        self.last_speak = 0.0
        self.last_user_activity = 0.0
        self.review_pending = False
        self.review_tries = 0
        self._next_review_check_at = 0.0
        self.last_reviewed_game = None
        self._prev_live: dict | None = None
        self._in_combat_until_gtime = 0.0
        self._low_state_streak = 0
        self._gold_hoard_streak = 0
        self._last_gold_reminded_at = 0.0
        self._activity_sig: tuple | None = None
        self._last_activity_change_at = 0.0
        self._compass_waiting_change = False
        self._last_live_mode: str = ""

    def set_mode(self, mode: str) -> None:
        self.mode = normalize_coach_mode(mode)
        if self.mode == "passive":
            self.review_pending = False

    def notify_user_activity(self) -> None:
        """玩家主动按热键对话时刷新时间戳，避免玩家刚问完教练立刻插嘴常规提醒。"""
        now = time.monotonic()
        self.last_user_activity = now
        self._last_activity_change_at = now
        self._compass_waiting_change = False

    def poll_interval_sec(self) -> float:
        """对局中或主动档高频本地巡检（4 秒一帧，零云端成本）；大厅空闲时 12 秒降频。"""
        if self.was_in_game or self.review_pending:
            return 4.0
        if self.mode == "active":
            return 5.0
        return 12.0

    def _reset_match_state(self) -> None:
        self.announced.clear()
        self._prev_live = None
        self._in_combat_until_gtime = 0.0
        self._low_state_streak = 0
        self._gold_hoard_streak = 0
        self._last_gold_reminded_at = 0.0
        self._activity_sig = None
        self._last_activity_change_at = 0.0
        self._compass_waiting_change = False

    @staticmethod
    def _extract_enemy_players(live: dict) -> list[dict]:
        for t in live.get("teams") or []:
            if t.get("relation") == "enemyTeam":
                return t.get("players") or []
        return []

    async def poll(self, *, can_speak: bool, log, mode: str | None = None) -> dict:
        """定期本地巡检，返回 {"reset_ws": bool, "prompt": str|None, "state": dict|None}。"""
        active_mode = normalize_coach_mode(mode, True) if mode is not None else self.mode
        try:
            state = await asyncio.to_thread(call_tool, "get_live_game_summary", {})
        except Exception:
            return {"reset_ws": False, "prompt": None, "state": None}

        phase = (state or {}).get("phase")
        live = (state or {}).get("liveGame")
        in_game = bool(live) or phase == "in_game"
        now = time.monotonic()
        # candidates 元素: (dedup_key, urgency["urgent"|"normal"], prompt_text)
        candidates: list[tuple[tuple | None, str, str]] = []

        # 1) 进退对局生命周期跟踪（被动档同样在退局时静默清理旧局记忆，但绝不开口、不挂起赛后复盘）
        if in_game and not self.was_in_game:
            self.was_in_game = True
            self.miss_count = 0
            self._reset_match_state()
            self._last_live_mode = str((live or {}).get("gameMode") or "")
            if active_mode != "passive":
                if live:
                    lp = live.get("localPlayer") or {}
                    me_champ = lp.get("championName") or "当前英雄"
                    me_pos = lp.get("positionZh") or "当前位置"
                    candidates.append((
                        ("game_greeting",),
                        "normal",
                        f"对局刚开始，玩家本局打{me_pos}使用{me_champ}，2999实时战局已连上。"
                        "用三句话以内主动定调：第一句点明本局对线或团战最核心的一个赢法要点（若本局英雄在 activePatchChanges 有改动顺嘴提半句），"
                        "第二句提醒本位置当前赛季『分路任务』的发育节奏，第三句祝上分。",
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
                        "normal",
                        "对局刚开始。用三句话以内跟玩家定下开局基调：结合双方阵容点一句对线核心注意项与当前位置分路任务目标，祝上分。",
                    ))
        elif in_game:
            self.miss_count = 0
            if live and live.get("gameMode"):
                self._last_live_mode = str(live.get("gameMode") or "")
        elif self.was_in_game:
            self.miss_count += 1
            if self.miss_count >= 2:
                self.was_in_game = False
                self.miss_count = 0
                exited_practice = self._last_live_mode.upper() == "PRACTICETOOL"
                self._last_live_mode = ""
                self._reset_match_state()
                if active_mode == "passive":
                    self.review_pending = False
                    log("对局已结束，教练记忆已重置（当前为被动档，跳过自动复盘）。")
                elif exited_practice:
                    self.review_pending = False
                    log("对局已结束，教练记忆已重置（训练模式无需赛后复盘）。")
                else:
                    self.review_pending = True
                    self.review_tries = 0
                    self._next_review_check_at = 0.0
                    log("对局已结束，教练记忆已重置，正在准备赛后复盘…")
                return {"reset_ws": True, "prompt": None, "state": None}

        # 被动档（只答提问）：彻底不产生任何主动语音或赛后复盘
        if active_mode == "passive":
            return {"reset_ws": False, "prompt": None, "state": None}

        # 2) 赛后自动复盘（仅均衡档 / 主动档开启；若玩家刚按热键在问赛后问题则礼让不抢话，重开局/挂机投降/训练模式静默跳过）
        if (
            self.review_pending
            and not in_game
            and can_speak
            and (now - self.last_user_activity >= 18.0)
            and now >= self._next_review_check_at
        ):
            self.review_tries += 1
            self._next_review_check_at = now + 12.0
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
                is_remake = bool(lg.get("isRemake")) or lg.get("result") in ("重开", "remake")
                is_afk_surr = bool(lg.get("afkEarlySurrender"))
                is_practice = str(lg.get("mode") or "").upper() == "PRACTICETOOL"
                dur_txt = f" [{lg['durationText']}]" if lg.get("durationText") else ""
                if is_remake:
                    reason = lg.get("remakeReason") or "少人重开"
                    log(f"（上一局为{reason}{dur_txt}，无需复盘，直接下一把）")
                    return {"reset_ws": False, "prompt": None, "state": None}
                if is_afk_surr:
                    log(f"（上一局为挂机少人提前投降{dur_txt}，无需复盘，直接下一把）")
                    return {"reset_ws": False, "prompt": None, "state": None}
                if is_practice:
                    log("（训练模式已结束，跳过自动复盘）")
                    return {"reset_ws": False, "prompt": None, "state": None}
                self.last_speak = now
                return {
                    "reset_ws": False,
                    "prompt": (
                        "对局刚结束，做一次赛后复盘，四句话以内：第一句报输赢和这把最能说明问题的一个数据；"
                        "第二、三句说输或赢的最主要原因（优先看小龙先锋男爵防御塔归属、前15分钟阵亡、对位经济差）；"
                        "最后一句给下一把一条具体能落地的调整。所有数字只用报告里的。"
                    ),
                    "state": report,
                }
            if self.review_tries >= 12:
                self.review_pending = False
                log("（赛后战绩尚未写入客户端，跳过自动复盘；稍后可按热键问「这把为什么输」）")

        # 3) 选人阶段主动指导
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
                        "urgent",
                        f"选人进入最后准备阶段，发现关键隐患：{'；'.join(warnings)}。"
                        "用两句话以内赶紧提醒玩家检查召唤师技能、符文或开局出装应对。",
                    ))
                elif active_mode == "active" and cs.get("myTurnAction") == "pick":
                    their_ids = tuple(p.get("championId") or 0 for p in (cs.get("theirTeam") or []))
                    turn_key = ("bp_turn", cs.get("myPositionZh"), my_ids, their_ids)
                    if turn_key != self.bp_turn_notified_key:
                        state = cs_state
                        pos_txt = cs.get("myPositionZh") or "当前位置"
                        opp_txt = f"，对位已亮出{cs['laneOpponentChampion']}" if cs.get("laneOpponentChampion") else ""
                        candidates.append((
                            turn_key,
                            "normal",
                            f"现在轮到玩家选人（分路：{pos_txt}{opp_txt}）。结合双方已亮阵容缺口（前排/开团/AP或AD结构），"
                            "用两句话直接建议最适合补什么类型的英雄及推荐召唤师技能/基石符文方向。",
                        ))
            except Exception:
                pass

        # 4) 对局内实时战场监控（跨帧差分 + 资源调度）
        if live:
            gtime = float(live.get("gameTimeSec") or 0.0)
            lp = live.get("localPlayer") or {}
            me_dead = bool(lp.get("isDead"))
            me_respawn = int(lp.get("respawnTimerSec") or 0)
            cur_gold = int(((lp.get("economy") or {}).get("currentGold")) or 0)
            my_items_gold = int(((lp.get("economy") or {}).get("itemsGold")) or 0)
            hp_pct = (lp.get("health") or {}).get("pct")
            res_obj = lp.get("resource") or {}
            mana_pct = res_obj.get("pct") if res_obj.get("type") == "MANA" else None
            my_pos = lp.get("positionZh") or "未知"

            alive_cnt = live.get("aliveCount") or {}
            my_alive = int(alive_cnt.get("myTeam") or 0)
            enemy_alive = int(alive_cnt.get("enemyTeam") or 0)
            enemy_players = self._extract_enemy_players(live)
            enemy_dead_list = [p for p in enemy_players if p.get("isDead")]
            enemy_jg_dead = next(
                (p for p in enemy_dead_list if p.get("positionZh") == "打野" and int(p.get("respawnTimerSec") or 0) >= 18),
                None,
            )
            soon_reviving = [p for p in enemy_dead_list if 1 <= int(p.get("respawnTimerSec") or 0) <= 10]

            lane_st = live.get("laneStructures") or {}
            enemy_front = dict(lane_st.get("enemyFrontline") or {})
            open_outers = list(lane_st.get("enemyOuterTurretsStanding") or [])
            down_inhibs = list(lane_st.get("downInhibitors") or [])
            down_inhib_keys = {(d.get("ownerSide"), d.get("lane")) for d in down_inhibs}

            eco_sum = live.get("economySummary") or {}
            team_gold_diff = int(eco_sum.get("teamItemsGoldDiff") or 0)
            fed_enemy = eco_sum.get("mostFedEnemy") or {}
            fed_name = fed_enemy.get("championName")
            fed_level = int(fed_enemy.get("level") or 0)
            my_level = int(lp.get("level") or 0)
            fed_alive = bool(
                fed_name and any((not p.get("isDead")) and p.get("championName") == fed_name for p in enemy_players)
            )
            fed_tuple = (fed_name, int(fed_enemy.get("itemsGold") or 0))
            objs_sum = live.get("objectivesSummary") or {}
            enemy_dragons = int(objs_sum.get("enemyDragons") or 0)
            soul_claimed = bool(objs_sum.get("dragonSoulClaimed"))
            is_heavy_deficit = (team_gold_diff <= -3500) or (fed_level - my_level >= 3 and team_gold_diff <= -1800)
            is_deficit = is_heavy_deficit or (team_gold_diff <= -2300) or (fed_level - my_level >= 2 and team_gold_diff <= -1200)
            is_jungler = my_pos == "打野"
            is_support = my_pos == "辅助"
            build_plan = lp.get("buildPlan") or ""

            timers = live.get("objectiveTimers") or []
            active_objs = [t["name"] for t in timers if t.get("spawnsInSec") == 0]
            is_practice = str(live.get("gameMode") or "").upper() == "PRACTICETOOL"

            # 实时交战锁（彻底解决『正在打架时瞎催玩家回城』的痛点）：
            # 只要近 4 秒正在掉血（掉血 >=4%，排除泉水回血）、玩家击杀助攻刚增加、或近 12 秒内发生过英雄/史诗野怪击杀且场上仍有敌人，
            # 立即在游戏时间轴挂起 10 秒交战保护期；交战期内严禁触发任何催回城与常规运营打扰！
            sc_now = lp.get("score") or {}
            ka_now = int(sc_now.get("kills") or 0) + int(sc_now.get("assists") or 0)
            prev = self._prev_live
            recent_combat_event = any(
                ev.get("type") in ("ChampionKill", "DragonKill", "BaronKill", "HeraldKill", "HordeKill")
                and isinstance(ev.get("timeSec"), (int, float))
                and (0.0 <= gtime - float(ev["timeSec"]) <= 12.0)
                for ev in (live.get("recentEvents") or [])
            ) and enemy_alive > 0
            hp_taking_dmg = (
                prev is not None
                and isinstance(hp_pct, int)
                and isinstance(prev.get("hp_pct"), int)
                and (int(prev["hp_pct"]) - hp_pct) >= 4
            )
            ka_fighting = prev is not None and ka_now > int(prev.get("ka", ka_now))
            if not me_dead and (hp_taking_dmg or ka_fighting or recent_combat_event):
                self._in_combat_until_gtime = max(self._in_combat_until_gtime, gtime + 10.0)
            in_combat = (not me_dead) and (gtime < self._in_combat_until_gtime)

            # 挂机 / 游戏暂停熔断检测：若玩家等级、补刀、已买装备与KDA连续 120s 零变化且无按键，暂停常规催促防空烧 Token
            cur_act_sig = (
                lp.get("level"),
                sc_now.get("creepScore"),
                my_items_gold,
                sc_now.get("kills"),
                sc_now.get("deaths"),
                sc_now.get("assists"),
            )
            if cur_act_sig != self._activity_sig:
                self._activity_sig = cur_act_sig
                self._last_activity_change_at = now
            is_afk_frozen = (now - self._last_activity_change_at >= 120.0) and (now - self.last_user_activity >= 120.0)

            if prev is not None:
                # 一旦发生真实战场结构或人头变化，解除空窗期罗盘的单次静默锁
                if (
                    prev.get("enemy_frontline") != enemy_front
                    or prev.get("down_inhib_keys") != down_inhib_keys
                    or prev.get("my_alive") != my_alive
                    or prev.get("enemy_alive") != enemy_alive
                ):
                    self._compass_waiting_change = False

            # A. [主动档专属·最高优先级防恋战撤退] 敌方多人 10 秒内即将复活
            if (
                active_mode == "active"
                and prev is not None
                and not me_dead
                and gtime >= 420
                and prev.get("enemy_dead_count", 0) >= 2
                and len(soon_reviving) >= 2
                and ((isinstance(hp_pct, int) and hp_pct < 65) or cur_gold >= 1300)
            ):
                key = ("overstay", int(gtime // 45))
                if key not in self.announced:
                    candidates.append((
                        key,
                        "urgent",
                        f"对面 {len(soon_reviving)} 人 10 秒内复活带家园卫士冲出来，玩家血量 {hp_pct}%、兜里 {cur_gold} 金。"
                        "直接喊玩家见好就收立刻后撤回城合装备，别深追送终结！（首字禁说好的）",
                    ))

            # B. [均衡档 + 主动档] 团战人数突变：顺风/均势多打少进攻 vs 大逆风谨慎换资源 vs 少人避战
            if prev is not None and not me_dead and gtime >= 180:
                prev_diff = prev.get("my_alive", 5) - prev.get("enemy_alive", 5)
                cur_diff = my_alive - enemy_alive
                jg_just_died = bool(enemy_jg_dead) and not prev.get("enemy_jg_dead", False)
                if (cur_diff >= 2 and cur_diff > prev_diff) or (jg_just_died and active_objs and not (is_heavy_deficit and fed_alive)):
                    key = ("man_adv", int(gtime // 40))
                    if key not in self.announced:
                        why = (
                            f"敌方打野{enemy_jg_dead.get('championName')}刚倒（{enemy_jg_dead.get('respawnTimerSec')}秒活）"
                            if jg_just_died
                            else f"场上人数优势（{my_alive}打{enemy_alive}）"
                        )
                        if is_heavy_deficit and fed_alive:
                            candidates.append((
                                key,
                                "urgent",
                                f"{why}，但我方落后 {abs(team_gold_diff)} 金且敌方大爹{fed_name}还活着。"
                                f"一句话让玩家趁人数差收掉最近的安全外塔或半区资源就撤，没看到{fed_name}前别开大龙小龙坑！（首字禁说好的）",
                            ))
                        else:
                            target_hint = (
                                f"直接动在场的{'/'.join(active_objs)}"
                                if active_objs
                                else (f"直接拔敌方{open_outers[0]}一塔" if open_outers else "推线进对面半区反野压塔")
                            )
                            candidates.append((
                                key,
                                "urgent",
                                f"{why}，一两句话直接指挥：{target_hint}，拿完资源别拖！（首字禁说好的）",
                            ))
                elif cur_diff <= -2 and cur_diff < prev_diff and len(enemy_players) >= 3:
                    key = ("man_disadv", int(gtime // 45))
                    if key not in self.announced:
                        candidates.append((
                            key,
                            "urgent",
                            f"队友刚阵亡，场上 {my_alive} 打 {enemy_alive} 少人。"
                            "一句话果断拦住玩家：别去接团或探河道，直接退回安全塔下或刷自家后方野怪止损！（严禁说好的）",
                        ))

            # C. [主动档专属] 玩家刚阵亡「灰屏整备窗」（严格按 buildPlan 报连贯买装 + 结合顺逆风报出门安全去向，严禁说好的！）
            if (
                active_mode == "active"
                and prev is not None
                and me_dead
                and not prev.get("me_dead", False)
                and me_respawn >= 12
            ):
                key = ("death_coach", int(gtime // 25))
                if key not in self.announced:
                    plan_hint = f"严格按 me.buildPlan（{build_plan}）报现在商店该合哪件或补哪个散件（禁止推 buildPlan 外的冷门装）" if build_plan else "报商店下一件核心装"
                    candidates.append((
                        key,
                        "normal",
                        f"玩家刚阵亡进入 {me_respawn} 秒灰屏，现金 {cur_gold} 金（严禁开口说『好的』！不指责）。"
                        f"两句话说清：第一句{plan_hint}；第二句按快照 call 告诉玩家复活出门去哪片安全半区或兵线。",
                    ))

            # D. [均衡档 + 主动档] 史诗资源刷新前 30~80 秒调度（脱战时才播；逆风非龙魂直接拍板放龙换发育！）
            if not in_combat:
                recall_verb = "刷完手头野怪回城" if is_jungler else ("回城补真眼和装备" if is_support else "清完安全线回城")
                gold_tip = f"（兜里有 {cur_gold} 金现金，先{recall_verb}按 buildPlan 合装）" if cur_gold >= 1500 else ""
                for timer in timers:
                    name = timer.get("name")
                    remain = timer.get("spawnsInSec")
                    last_killed = timer.get("lastKilledSec", -1)
                    if not name or not isinstance(remain, (int, float)):
                        continue
                    key = ("obj", name, last_killed)
                    if 30 <= remain <= 80 and key not in self.announced:
                        must_fight = name in ("远古巨龙", "男爵") or (name == "小龙" and enemy_dragons >= 3) or soul_claimed
                        if is_deficit and not must_fight:
                            alt_job = "去另一侧刷野换资源" if is_jungler else ("把自家野区防守真眼做满保C位" if is_support else "在另一侧塔前收安全线换发育")
                            candidates.append((
                                key,
                                "normal",
                                f"{name}还有 {int(remain)} 秒刷，但我方当前装备落后 {abs(team_gold_diff)} 金且非敌方龙魂点。"
                                f"一两句话果断拍板：这波{name}直接放掉别去河道埋伏送头，让玩家{alt_job}！（首字禁说好的）",
                            ))
                        else:
                            candidates.append((
                                key,
                                "normal",
                                f"{name}还有 {int(remain)} 秒刷新{gold_tip}。结合快照 call 与玩家位置（{my_pos}），用一两句话直接拍板战前准备动作！（首字禁说好的）",
                            ))

            # E. [主动档专属] 三路一塔破塔转线 / 水晶告破运营指令
            if active_mode == "active" and prev is not None and not in_combat and gtime >= 360:
                new_inhibs = down_inhib_keys - (prev.get("down_inhib_keys") or set())
                if new_inhibs:
                    owner_side, inh_lane = next(iter(new_inhibs))
                    key = ("inhib_break", owner_side, inh_lane, int(gtime // 120))
                    if key not in self.announced:
                        if owner_side == "enemyTeam":
                            candidates.append((
                                key,
                                "normal",
                                f"敌方{inh_lane}水晶刚破！两句话指挥：别在{inh_lane}硬越门牙送团灭，利用超级兵压力立刻转控大龙/小龙或拔其它路外塔。（首字禁说好的）",
                            ))
                        else:
                            candidates.append((
                                key,
                                "normal",
                                f"我方{inh_lane}水晶破了。两句话稳住防守：先清高地超级兵，真眼封住自家野区入口抱团防开，严禁单人过河。（首字禁说好的）",
                            ))
                else:
                    my_lane = POS_TO_LANE_ZH.get(my_pos)
                    prev_front = prev.get("enemy_frontline") or {}
                    if (
                        my_lane
                        and not is_support
                        and prev_front.get(my_lane) == "一塔"
                        and enemy_front.get(my_lane) != "一塔"
                    ):
                        key = ("my_lane_t1_done", my_lane)
                        if key not in self.announced:
                            next_dest = f"转去敌方{open_outers[0]}推一塔" if open_outers else "靠中路河道联动打野控资源"
                            candidates.append((
                                key,
                                "normal",
                                f"{my_lane}敌方一塔刚拔掉！两句话给转线方向：别继续在{my_lane}过河深带，回城补给后{next_dest}。（首字禁说好的）",
                            ))

            # F. [主动档专属] 敌方头号大爹关键成装跳变预警（结合 me.buildPlan 报本英雄主流防装，绝不乱推冷门装）
            if active_mode == "active" and prev is not None and not in_combat and gtime >= 480:
                prev_fed_name, prev_fed_gold = prev.get("fed_enemy") or (None, 0)
                cur_fed_name, cur_fed_gold = fed_tuple
                if (
                    cur_fed_name
                    and cur_fed_name == prev_fed_name
                    and cur_fed_gold - prev_fed_gold >= 1000
                    and cur_fed_gold - my_items_gold >= 1000
                ):
                    key = ("fed_spike", cur_fed_name, cur_fed_gold // 1000)
                    if key not in self.announced:
                        candidates.append((
                            key,
                            "normal",
                            f"敌方最肥的{cur_fed_name}刚做出新大件（成装已达 {cur_fed_gold} 金）。"
                            "点名他刚出的关键成装提醒别硬拼，并严格从 me.buildPlan 里的主流防装/路线点一件应对（禁推冷门装，首字禁说好的）。",
                        ))

            # G. [主动档专属] 脱战后残血空蓝 / 高额巨款催回城（交战中 in_combat 一律清零静默，绝不在打架时瞎叫玩家回城！）
            if active_mode == "active" and not me_dead and gtime >= 240 and not is_afk_frozen:
                if in_combat:
                    self._low_state_streak = 0
                    self._gold_hoard_streak = 0
                else:
                    is_low = (isinstance(hp_pct, int) and hp_pct <= 24) or (
                        gtime < 1080 and isinstance(mana_pct, int) and mana_pct <= 12
                    )
                    can_nudge_gold = (not is_practice) and (cur_gold >= 2200) and (now - self._last_gold_reminded_at >= 150.0)
                    self._low_state_streak = (self._low_state_streak + 1) if is_low else 0
                    self._gold_hoard_streak = (self._gold_hoard_streak + 1) if can_nudge_gold else 0

                    if self._low_state_streak >= 2:
                        key = ("low_recall", int(gtime // 110))
                        if key not in self.announced:
                            self._low_state_streak = 0
                            candidates.append((
                                key,
                                "normal",
                                f"玩家已脱战但血量仅 {hp_pct}%" + (f"、蓝量 {mana_pct}%" if mana_pct is not None else "") +
                                "。一句话提醒趁现在安全赶紧找草丛回城补状态，别残血滞留被收割！（首字禁说好的）",
                            ))
                    elif self._gold_hoard_streak >= 2:
                        key = ("gold_recall", int(gtime // 150))
                        if key not in self.announced:
                            self._gold_hoard_streak = 0
                            self._last_gold_reminded_at = now
                            recall_how = "刷完手头这组野怪回城" if is_jungler else ("找安全草丛回城" if is_support else "清完眼前安全兵线回城")
                            candidates.append((
                                key,
                                "normal",
                                f"玩家已脱战且兜里攒了 {cur_gold} 金没花。一句话提醒{recall_how}，严格按 me.buildPlan 合当前锁定的目标大件！（首字禁说好的，禁换出装路线）",
                            ))

            # H. [主动档专属] 中后期脱战空窗期主动罗盘（交战中、训练模式、挂机态均不打扰）
            last_any_voice = max(self.last_speak, self.last_user_activity)
            if (
                active_mode == "active"
                and not candidates
                and not me_dead
                and not in_combat
                and not is_practice
                and not is_afk_frozen
                and not self._compass_waiting_change
                and gtime >= 540
                and (now - last_any_voice >= 95)
            ):
                key = ("macro_compass", int(gtime // 95))
                if key not in self.announced:
                    candidates.append((
                        key,
                        "normal",
                        "当前处于中后期脱战运营期，作为场边主教练结合快照里的 call（区分顺逆风与玩家分路位置）和下一条资源倒计时，"
                        "两句话以内直接指明接下来 1 分钟最该去哪片区域做什么具体动作（禁说空话口号，绝不准说好的）。",
                    ))

            # 记录当前帧基线供下一帧做状态差分与交战检测
            self._prev_live = {
                "me_dead": me_dead,
                "hp_pct": hp_pct,
                "ka": ka_now,
                "my_alive": my_alive,
                "enemy_alive": enemy_alive,
                "enemy_jg_dead": bool(enemy_jg_dead),
                "enemy_dead_count": len(enemy_dead_list),
                "enemy_frontline": enemy_front,
                "down_inhib_keys": down_inhib_keys,
                "fed_enemy": fed_tuple,
            }

        if not candidates or not can_speak:
            return {"reset_ws": False, "prompt": None, "state": None}

        # 按紧急度排序（urgent 优先于 normal），并执行分档位冷却防刷屏
        urgent_list = [c for c in candidates if c[1] == "urgent"]
        chosen_key, chosen_urgency, chosen_prompt = urgent_list[0] if urgent_list else candidates[0]

        if active_mode == "active":
            min_speak_gap = 18.0 if chosen_urgency == "urgent" else 30.0
            min_user_gap = 10.0 if chosen_urgency == "urgent" else 22.0
        else:
            min_speak_gap = 25.0 if chosen_urgency == "urgent" else 45.0
            min_user_gap = 12.0 if chosen_urgency == "urgent" else 25.0

        if (now - self.last_speak < min_speak_gap) or (now - self.last_user_activity < min_user_gap):
            return {"reset_ws": False, "prompt": None, "state": None}

        if chosen_key:
            if chosen_key[0] == "bp_warn":
                self.bp_warned_key = chosen_key
            elif chosen_key[0] == "bp_turn":
                self.bp_turn_notified_key = chosen_key
            else:
                self.announced.add(chosen_key)
                if chosen_key[0] == "obj" and live:
                    cg = int((((live.get("localPlayer") or {}).get("economy") or {}).get("currentGold")) or 0)
                    if cg >= 1300:
                        self._last_gold_reminded_at = now
                elif chosen_key[0] == "macro_compass":
                    self._compass_waiting_change = True
        self.last_speak = now
        need_full = bool(chosen_key and chosen_key[0] in ("game_greeting", "fed_spike"))
        return {"reset_ws": False, "prompt": chosen_prompt, "state": state, "slim": not need_full}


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
        coach_mode: str | None = None,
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
        self.coach_mode = normalize_coach_mode(coach_mode, proactive)
        self.proactive = self.coach_mode != "passive"
        self.proxy = proxy
        self.log = log or LOG

        self.loop: asyncio.AbstractEventLoop | None = None
        self.ws = None
        self.player: Player | None = None
        self.mic: SmartMicStream | None = None
        self.recording = False
        self.ptt_down = False
        self.bytes_sent = 0
        self.peak_level = 0
        self._talk_started_at = 0.0
        self.responding = False
        self.mic_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._stopping = False
        self._hooks = []
        self._responding_since = 0.0
        self._inject_seq = 0
        self._last_inject_id: str | None = None
        self._last_idle_stub: str | None = None
        self._transient_item_ids: list[str] = []
        self._dialogue_item_ids: list[str] = []
        self._prefetch_task: asyncio.Task | None = None
        self._prefetch_at = 0.0
        self._tracker = ProactiveTracker(mode=self.coach_mode)

    def set_coach_mode(self, mode: str) -> None:
        self.coach_mode = normalize_coach_mode(mode)
        self.proactive = self.coach_mode != "passive"
        self._tracker.set_mode(self.coach_mode)

    # ---------- 麦克风 ----------

    def _mic_on_data(self, data: bytes) -> None:
        if self.recording and self.loop is not None:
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
        while not self.mic_queue.empty():
            try:
                self.mic_queue.get_nowait()
            except Exception:
                break
        self.bytes_sent = 0
        self.peak_level = 0
        self._talk_started_at = time.monotonic()
        if self.mic is not None:
            self.mic.begin_utterance()
        self.recording = True
        self._tracker.notify_user_activity()
        self._trigger_prefetch()
        self.log("● 录音中…")

    async def _stop_talking(self) -> None:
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
        queued: list[bytes] = []
        while not self.mic_queue.empty():
            queued.append(self.mic_queue.get_nowait())
        queued.extend(extra_chunks)

        if hold_ms < MIN_HOLD_MS:
            if self._prefetch_task and not self._prefetch_task.done():
                self._prefetch_task.cancel()
            await self._send({"type": "input_audio_buffer.clear"})
            self.log(f"（按太快松手了：仅按住 {int(hold_ms)} 毫秒，请【按住热键不放】说完再松开）")
            return

        prelim_peak = max([self.peak_level, hw_peak] + [_chunk_peak_and_mean(c)[0] for c in queued])
        if prelim_peak <= DEAD_MIC_PEAK:
            if self._prefetch_task and not self._prefetch_task.done():
                self._prefetch_task.cancel()
            if self.player:
                self.player.beep("warn")
            self.log(
                f"⚠ 麦克风完全无声音（实测峰值 {prelim_peak}，设备: {mic_desc}），"
                "请检查耳机麦物理静音开关，或点面板「测麦」检查设备。"
            )
            await self._send({"type": "input_audio_buffer.clear"})
            return

        boost = min(10.0, 3600.0 / prelim_peak) if prelim_peak < 1600 else 1.0
        for chunk in queued:
            await self._append_audio(scale_pcm16(chunk, boost) if boost >= 1.4 else chunk)

        if self.bytes_sent < (self.MIC_RATE * 2 // 10):
            if self._prefetch_task and not self._prefetch_task.done():
                self._prefetch_task.cancel()
            await self._send({"type": "input_audio_buffer.clear"})
            return

        # 关键顺序铁律：必须先注入[战局参考快照]，再 commit 玩家的语音条目！
        # 发送 response.create 前立即置 responding=True，封死代理往返 200ms 空窗期内后台巡检撞车触发 active response 错误！
        state = await self._consume_prefetch()
        await self._inject_fresh_state(state, slim_proactive=False)
        self.responding = True
        self._responding_since = time.monotonic()
        await self._send({"type": "input_audio_buffer.commit"})
        await self._send({"type": "response.create"})
        self.log("… 思考中")

    @staticmethod
    def _format_game_time(state: dict) -> str:
        return format_state_stamp(state)

    @staticmethod
    def _fetch_context() -> dict:
        return fetch_best_context()

    async def _inject_fresh_state(self, state: dict | None = None, *, slim_proactive: bool = False) -> None:
        """把此刻的最新战局压缩快照作为背景参考塞进对话并删除上一帧（必须在 commit 玩家语音之前执行，避免盖住玩家问题）。"""
        try:
            if state is None:
                state = await asyncio.to_thread(self._fetch_context)
            compact_body = compact_state_for_llm(state, slim_proactive=slim_proactive)
            is_idle_stub = compact_body.startswith("[当前未在选人或对局中")
            if is_idle_stub and compact_body == self._last_idle_stub and self._last_inject_id:
                return
            self._last_idle_stub = compact_body if is_idle_stub else None

            stamp = format_state_stamp(state)
            if not slim_proactive:
                append_runtime_log(f"[按键提问战局] {stamp}")
                # 若玩家在赛后已主动按键追问上一局原因，直接标记该局已进入人工复盘，避免几秒后自动复盘再次插嘴撞车
                lg_obj = (state or {}).get("lastGame") if isinstance(state, dict) else None
                if isinstance(lg_obj, dict) and lg_obj.get("gameId"):
                    self._tracker.review_pending = False
                    self._tracker.last_reviewed_game = lg_obj.get("gameId")
            header_note = (
                "仅供场边主动提醒｜死命令：开口绝对不准说『好的/明白/收到/嗯』，首字直奔结论"
                if slim_proactive
                else "背景参考数据，非玩家提问！紧随其后的语音才是玩家的问题，第一句直接正面回答问题，死命令：绝对不准说『好的/明白/收到/嗯』"
            )
            text = f"[战局参考快照({header_note})｜{datetime.now().strftime('%H:%M:%S')}｜{stamp}]\n{compact_body}"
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
        chunk_peak, _ = _chunk_peak_and_mean(chunk)
        if chunk_peak > self.peak_level:
            self.peak_level = chunk_peak
        await self._send(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(chunk).decode("ascii")}
        )

    async def _mic_sender(self) -> None:
        while True:
            chunk = await self.mic_queue.get()
            if self.recording:
                await self._append_audio(chunk)

    def _track_dialogue_item(self, item_id: str | None) -> None:
        if not item_id or item_id == self._last_inject_id or item_id.startswith(("state_snap_", "proactive_trig_", "tool_out_")):
            return
        if item_id not in self._dialogue_item_ids and item_id not in self._transient_item_ids:
            self._dialogue_item_ids.append(item_id)

    async def _prune_session_history(self) -> None:
        """每轮回答结束后自动删除一次性主动触发词、大体积工具返回 JSON，并将历史音频对话滑窗裁剪到最近 3 轮。"""
        while self._transient_item_ids:
            tid = self._transient_item_ids.pop(0)
            await self._send({"type": "conversation.item.delete", "item_id": tid})
        while len(self._dialogue_item_ids) > MAX_DIALOGUE_ITEMS:
            old_id = self._dialogue_item_ids.pop(0)
            await self._send({"type": "conversation.item.delete", "item_id": old_id})

    async def _speak_proactively(self, prompt: str, state: dict | None = None, *, slim: bool = True) -> None:
        """让教练主动开口：注入精简快照 + 一次性触发指令（回答完自动从会话历史删除，且禁调外部工具杜绝双倍计费）。"""
        append_runtime_log(f"[主动触发] {prompt}")
        await self._inject_fresh_state(state, slim_proactive=slim)
        self._inject_seq += 1
        trig_id = f"proactive_trig_{self._inject_seq:06d}"
        self._transient_item_ids.append(trig_id)
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {
                    "id": trig_id,
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text",
                                 "text": f"[场边教练主动插话｜玩家并未说话，首字绝对禁止说『好的/明白/收到/嗯』，直接说结论] {prompt}"}],
                },
            }
        )
        self.responding = True
        self._responding_since = time.monotonic()
        await self._send({
            "type": "response.create",
            "response": {"tool_choice": "none", "max_output_tokens": 220},
        })

    async def _watcher(self) -> None:
        """本地高频轮询战局数据（零 Token 成本），按当前教练档位检测战术窗口主动开口。"""
        while True:
            await asyncio.sleep(self._tracker.poll_interval_sec())
            if self.responding and time.monotonic() - self._responding_since > 45:
                self.responding = False
                if self.player:
                    self.player.clear()
                await self._send({"type": "response.cancel"})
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
        self._inject_seq += 1
        out_id = f"tool_out_{self._inject_seq:06d}"
        self._transient_item_ids.append(out_id)
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {"id": out_id, "type": "function_call_output", "call_id": call_id, "output": output},
            }
        )
        self.responding = True
        self._responding_since = time.monotonic()
        await self._send({"type": "response.create"})

    async def _on_response_done(self, event: dict) -> None:
        resp = event.get("response") or {}
        has_pending_fn = any(
            isinstance(it, dict) and it.get("type") == "function_call"
            for it in (resp.get("output") or [])
        )
        # 若本轮模型刚发起 function_call，等工具返回并完成最终语音回答后再一次性清理工具条目
        if not has_pending_fn:
            await self._prune_session_history()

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
            elif etype == "input_audio_buffer.committed":
                self._track_dialogue_item(event.get("item_id"))
            elif etype == "response.output_item.done":
                item = event.get("item") or {}
                iid = item.get("id")
                if item.get("type") == "function_call" and iid:
                    self._transient_item_ids.append(iid)
                else:
                    self._track_dialogue_item(iid)
            elif etype == "response.done":
                self.responding = False
                await self._on_response_done(event)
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
                clean_tr = re.sub(r"^(?:好的|好嘞|明白|收到|没问题|了解|嗯)[，,。！!、\s]*", "", str(event.get("transcript") or "")).strip()
                if clean_tr:
                    self.log(f"教练: {clean_tr}")
            elif etype == "conversation.item.input_audio_transcription.completed":
                self.log(f"你: {event.get('transcript', '').strip()}")
            elif etype == "error":
                err = event.get("error", {})
                msg = str(err.get("message", event))
                # 忽略滑窗清理已不存在条目的无害提示
                if "does not exist" not in msg and "not found" not in msg.lower():
                    self.log(f"[错误] {msg}")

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
                            "transcription": {
                                "model": "gpt-4o-mini-transcribe",
                                "language": "zh",
                                "prompt": (
                                    "英雄联盟排位对局提问：双抗、魔抗、法抗、护甲、穿甲、重伤、"
                                    "幽梦之灵、挺进破坏者、亡者的板甲、死亡之舞、自然之力、荆棘之甲、中娅沙漏、"
                                    "大龙、男爵、小龙、先锋、巢虫、一塔、二塔、高地、反蹲、先杀谁、为什么输。"
                                ),
                            },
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

        self.mic = SmartMicStream(
            samplerate=self.MIC_RATE,
            blocksize=self.MIC_RATE * BLOCK_MS // 1000,
            device=self.input_device,
            on_audio=self._mic_on_data,
            log=self.log,
        )
        self.mic.start()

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

        # 启动必做：同步最新国服版本公告、当前赛季机制、商店装备与玩家本人近期常用英雄（零 Token 消耗）
        try:
            digest = await asyncio.to_thread(sync_startup_version_digest, self.log)
            self.instructions += "\n\n" + digest
        except Exception as exc:
            self.log(f"⚠ 游戏版本知识同步降级为内置基线: {exc}")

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
                        self._last_idle_stub = None
                        self._transient_item_ids.clear()
                        self._dialogue_item_ids.clear()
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
            if self.mic is not None:
                self.mic.close()
                self.mic = None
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
        coach_mode=config["coach_mode"],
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
    print(
        f"供应商={provider} 语音={voice_disp} 教练模式={COACH_MODE_SHORT.get(config['coach_mode'], config['coach_mode'])} "
        f"热键={config['hotkey_name']}"
    )
    try:
        asyncio.run(coach.run())
    except KeyboardInterrupt:
        print("\n已退出。")


if __name__ == "__main__":
    main()
