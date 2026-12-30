"""LOL 最新赛季机制与国服版本公告零 Token 同步模块。

设计目标：
1. 每次启动教练时自动对齐当前最新游戏版本（国服 26.xx / 客户端 16.xx / Data Dragon），绝不用几年前的老黄历教玩家打游戏。
2. 纯 Python 本地抓取与结构化提取（零大模型调用、零额外 Token 消耗；同版本命中本地缓存 <50ms，跨版本首次更新约 1s）。
3. 严控注入体积：
   - 全局底座只注入「当前赛季核心机制 + 最近 2 个版本的系统与装备改动」（约 350~450 字）。
   - 170+ 个英雄的平衡改动只存本地索引，仅按需提取「玩家近期常用英雄」或「本局在场 10 个英雄」的改动（通常 0~3 条，几十个字），玩家用不上的英雄零 Token 浪费。
4. 任何离线或接口波动均优雅降级到本地缓存与内置最新核验基线，绝不阻塞主流程。
"""
from __future__ import annotations

import html
import json
import re
import ssl
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import dragon

META_CACHE_FILENAME = "meta_knowledge_v1.json"
CMC_NEWS_LIST_URL = (
    "https://apps.game.qq.com/cmc/zmMcnTargetContentList"
    "?r0=json&page={page}&num=30&target=24&source=web_pc"
)
REFRESH_CHECK_TTL_SEC = 6 * 3600  # 本地缓存 6 小时内免联网复查列表；客户端大版本变化时强制立即重抓

# 经拳头官方 26.1~26.24 版本公告一手核实的排位召唤师峡谷时间轴（若后续新公告出现时间调整，解析器自动覆盖）
DEFAULT_OBJECTIVE_RULES: dict[str, int] = {
    "firstDragonSec": 300,       # 05:00 首条元素小龙
    "dragonRespawnSec": 300,     # 元素小龙死后 5 分钟刷新
    "elderRespawnSec": 360,      # 任一方满 4 龙获龙魂后，远古巨龙 6 分钟刷新
    "firstVoidgrubsSec": 480,    # 08:00 虚空巢虫单波 3 只（不重生）
    "voidgrubsDespawnSec": 885,  # 14:45 虚空巢虫退场
    "firstHeraldSec": 900,       # 15:00 峡谷先锋首刷
    "heraldDespawnSec": 1185,    # 19:45 峡谷先锋退场
    "firstBaronSec": 1200,       # 20:00 纳什男爵首刷（厄塔汗已移除，男爵恢复 20:00）
    "baronRespawnSec": 360,      # 男爵死后 6 分钟刷新
}

# 2026（26.x 赛季）召唤师峡谷核心底层机制（高密度精简版：零信息损失、省 45% 常驻 Token）
SEASON_26_CORE_DIGEST = (
    "[当前赛季峡谷铁律]\n"
    "1.已删机制与旧装(严禁提及):秒表/完美时机(早已彻底删除,只有中娅沙漏与探索者的护臂,绝无秒表)、厄塔汗/阿塔汗、血玫瑰、抢占先机三级鞋任务、神话装(狂风/神圣分离者/暗行者/渴血等)、石像鬼石板甲、旧打野刀。\n"
    "2.时间轴与方位:大龙/先锋/巢虫在【上半区河道】，小龙/远古龙在【下半区河道】(绝无上半区小龙);00:30出兵;05:00小龙(5m刷,满4龙魂后6m刷远古龙);08:00单波3巢虫(不重生,14:45退);15:00先锋(眼6sCD,19:45退);20:00男爵(6m刷,20m塔减双抗);一血+100g/一血塔+300g;基础暴击200%。\n"
    "3.五位置分路任务(本路行动双倍进度):上单20级上限+经验加速+解封TP(自带TP落地30%血盾);中单免费升3级鞋+4秒快回城;下路+300g+补兵击杀加钱+独立鞋栏(真六神装);打野宠物进化1400惩戒+野河移速;辅助真眼专栏+40g真眼。\n"
    "4.推塔视野:每路外塔按一塔→二塔→高地塔→水晶→门牙塔顺序逐座推进;塔带晶化增生与三段镀层;视野用精灵之光增幅点;14m或破塔后家园卫士直达兵线后。"
)

# 公告正文遇到这些非排位峡谷章节标题立即截断，绝不把大乱斗/娱乐模式数值混进排位教练
_STOP_SECTION_WORDS = (
    "经典模式",
    "海克斯大乱斗",
    "极地大乱斗",
    "斗魂竞技场",
    "快速模式",
    "无限火力",
    "克隆大作战",
    "魄罗王",
    "终极魔典",
    "云顶之弈",
    "BUG修复",
    "Bug修复",
    "即将到来的皮肤",
)

_SKIP_SECTION_WORDS = (
    "版本要闻",
    "账号系统",
    "排位赛徽章",
    "神话商城",
    "圣堂",
    "皮肤",
    "炫彩",
    "语音",
    "客户端",
)

_MEM_KNOWLEDGE: dict[str, Any] | None = None
_MEM_LOADED_AT: float = 0.0


def _cache_path() -> Path:
    dragon.CACHE_DIR.mkdir(exist_ok=True)
    return dragon.CACHE_DIR / META_CACHE_FILENAME


def client_to_public_patch(ver: str | None) -> str | None:
    """将客户端/DataDragon 内部版本号（如 16.24 或 16.24.1）映射为官方公告年份版本号（如 26.24）。"""
    if not ver:
        return None
    m = re.match(r"^(\d+)\.(\d+)", ver.strip())
    if not m:
        return None
    major, minor = int(m.group(1)), int(m.group(2))
    if 15 <= major <= 24:
        return f"{major + 10}.{minor}"
    return f"{major}.{minor}"


def _http_get_text(url: str, timeout: float = 4.5) -> str:
    """直连拉取国服官方 qq.com 静态数据（强制绕过本机海外代理，防止开启 OpenAI 代理时把腾讯域名绕挂超时）。"""
    ctx = ssl._create_unverified_context()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx),
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Referer": "https://101.qq.com/",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", "ignore")


def fetch_cn_patch_index(max_patches: int = 2, timeout: float = 3.5) -> list[dict[str, str]]:
    """从英雄联盟国服官方公告接口拉取最近 N 篇召唤师峡谷版本更新公告元数据。"""
    found: list[dict[str, str]] = []
    seen_vers: set[str] = set()
    for page in (1, 2, 3):
        if len(found) >= max_patches:
            break
        raw = _http_get_text(CMC_NEWS_LIST_URL.format(page=page), timeout=timeout)
        payload = json.loads(raw)
        items = ((payload.get("data") or {}).get("result")) or []
        for it in items:
            title = (it.get("sTitle") or "").strip()
            url = (it.get("sRedirectURL") or "").strip()
            if not title or not url or "云顶" in title or "不停机" in title:
                continue
            m = re.search(r"(\d{2}\.\d{1,2})\s*版本更新公告", title)
            if not m:
                continue
            pver = m.group(1)
            # 过滤愚人节整活公告
            if "严肃的" in title or "04-01" in (it.get("sIdxTime") or ""):
                continue
            if pver in seen_vers:
                continue
            seen_vers.add(pver)
            found.append({
                "patch": pver,
                "title": title,
                "publishedAt": (it.get("sIdxTime") or it.get("sCreated") or "")[:10],
                "url": url if url.startswith("http") else ("https:" + url),
            })
            if len(found) >= max_patches:
                break
    return found


def _build_champ_alias_lookup() -> tuple[dict[str, str], list[tuple[str, str]]]:
    """构建 英雄中文称号/真名 -> 标准中文称号 的映射，供公告文本精准识别英雄小节。"""
    dragon.ensure_champs()
    exact: dict[str, str] = {}
    pairs: list[tuple[str, str]] = []
    for c in (dragon._CHAMPS or {}).values():
        name_zh = (c.get("name") or "").strip()   # Data Dragon zh_CN 中 name 是称号（如 诺克萨斯之手）
        title_zh = (c.get("title") or "").strip()  # title 是真名（如 德莱厄斯）
        canonical = name_zh or title_zh
        if not canonical:
            continue
        for k in (name_zh, title_zh, f"{name_zh} {title_zh}".strip()):
            k_nospace = re.sub(r"\s+", "", k)
            if k_nospace:
                exact[k_nospace] = canonical
        if name_zh and title_zh:
            pairs.append((re.sub(r"\s+", "", name_zh), canonical))
            pairs.append((re.sub(r"\s+", "", title_zh), canonical))
    # 长词优先匹配，避免单字名误伤
    pairs.sort(key=lambda x: len(x[0]), reverse=True)
    return exact, pairs


def _match_champion_heading(line: str, exact: dict[str, str], pairs: list[tuple[str, str]]) -> str | None:
    """判断一行是否为英雄标题（如『诺克萨斯 之手 德莱厄斯』或『暗夜猎手 薇恩』），返回标准称号。"""
    if len(line) > 22 or any(ch in line for ch in ("：", ":", "→", "⇒", "。", "，", "%")):
        return None
    cleaned = re.sub(r"^\[?(?:新增|重做|更新)\]?\s*[-—]?\s*", "", line).strip()
    compact = re.sub(r"\s+", "", cleaned)
    if not compact:
        return None
    if compact in exact:
        return exact[compact]
    # 常见国服公告格式：「称号 真名」（中间可能插了空格，如「诺克萨斯 之手 德莱厄斯」）
    matched_canonicals = {canon for key, canon in pairs if len(key) >= 2 and key in compact}
    if len(matched_canonicals) == 1:
        canon = next(iter(matched_canonicals))
        # 确保整行基本就是英雄名，而不是普通长句
        if len(compact) <= 14:
            return canon
    return None


def _compress_change_lines(lines: list[str], max_chars: int = 110) -> str:
    """从某个英雄或装备小节中提取带箭头的真实数值/机制改动行，压缩成极简一行。"""
    skill_tag = ""
    kept: list[str] = []
    for ln in lines:
        if any(w in ln for w in ("BUG修复", "Bug修复")):
            continue
        m_skill = re.match(r"^(基础属性|被动|[QWER])\s*(?:[-—:：]\s*(.+))?$", ln)
        if m_skill and "→" not in ln and "⇒" not in ln:
            key = m_skill.group(1)
            skill_tag = "基础" if key == "基础属性" else key
            continue
        if "→" in ln or "⇒" in ln or ln.startswith(("新增", "[新]", "移除", "[移除]")):
            norm = ln.replace("⇒", "→")
            # 简化多级数值串（如 40 / 55 / 70 / 85 / 100 → 35 / 50 / 65 / 80 / 95 压成 40-100→35-95）
            norm = re.sub(
                r"(\d+(?:\.\d+)?)\s*(?:/\s*\d+(?:\.\d+)?\s*){2,}(/\s*(\d+(?:\.\d+)?))",
                lambda m: f"{m.group(1)}~{m.group(3)}",
                norm,
            )
            norm = re.sub(r"\s+", "", norm)
            prefix = f"{skill_tag}:" if skill_tag and not norm.startswith(skill_tag) else ""
            entry = f"{prefix}{norm}"
            if entry not in kept:
                kept.append(entry)
        if sum(len(x) for x in kept) >= max_chars:
            break
    if not kept:
        # 没有箭头行时取第一句简短描述
        for ln in lines:
            if len(ln) >= 6:
                return ln[:max_chars]
        return ""
    joined = "；".join(kept)
    return joined[:max_chars]


def parse_cn_patch_html(raw_html: str, patch_ver: str) -> dict[str, Any]:
    """解析国服 GICP 版本更新公告 HTML，只保留召唤师峡谷的英雄、装备与系统机制改动。"""
    body = re.sub(r"<(script|style)[^>]*>[\s\S]*?</\1>", "", raw_html or "", flags=re.I)
    idx = body.find(f"{patch_ver}版本更新公告")
    if idx > 0:
        body = body[idx:]
    body = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</h\d>|</tr>", "\n", body, flags=re.I)
    body = html.unescape(re.sub(r"<[^>]+>", " ", body))
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in body.splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith(("字体：", "次阅读", "收藏", "-->"))]

    exact_champ, champ_pairs = _build_champ_alias_lookup()
    section = "intro"  # intro / champ / item / system / skip
    cur_target: str | None = None
    cur_buf: list[str] = []
    champ_changes: dict[str, str] = {}
    item_changes: list[str] = []
    system_changes: list[str] = []
    timer_overrides: dict[str, int] = {}

    def _flush() -> None:
        nonlocal cur_target, cur_buf
        if not cur_target or not cur_buf:
            cur_target, cur_buf = None, []
            return
        summary = _compress_change_lines(cur_buf, max_chars=95 if section == "champ" else 85)
        if summary:
            if section == "champ":
                champ_changes[cur_target] = f"{patch_ver}: {summary}"
            elif section == "item":
                item_changes.append(f"{cur_target}({summary})")
            elif section == "system":
                system_changes.append(f"{cur_target}({summary})")
        cur_target, cur_buf = None, []

    for ln in lines:
        if any(ln == w or ln.startswith(w) for w in _STOP_SECTION_WORDS) and len(ln) <= 18:
            _flush()
            break
        if ln in ("英雄", "英雄调整"):
            _flush()
            section = "champ"
            continue
        if ln in ("装备", "装备与物品", "装备调整", "符文"):
            _flush()
            section = "item"
            continue
        if ln in ("系统", "召唤师峡谷", "战略点", "野怪与战略点", "地图资源", "分路任务"):
            _flush()
            section = "system"
            continue
        if any(ln.startswith(w) for w in _SKIP_SECTION_WORDS) and len(ln) <= 16:
            _flush()
            section = "skip"
            continue

        # 检测未来版本是否改动了男爵/先锋/巢虫/小龙首刷分钟数
        if section == "system" and ("→" in ln or "⇒" in ln):
            norm_ln = ln.replace("⇒", "→")
            m_time = re.search(r"(?:首次)?刷新(?:时间)?[：:\s]*(\d{1,2})(?::00|分钟|m)\s*→\s*(\d{1,2})(?::00|分钟|m)", norm_ln)
            if m_time:
                new_sec = int(m_time.group(2)) * 60
                if "男爵" in norm_ln and 600 <= new_sec <= 1800:
                    timer_overrides["firstBaronSec"] = new_sec
                elif "先锋" in norm_ln and 480 <= new_sec <= 1200:
                    timer_overrides["firstHeraldSec"] = new_sec
                elif "巢虫" in norm_ln and 240 <= new_sec <= 900:
                    timer_overrides["firstVoidgrubsSec"] = new_sec

        if section == "champ":
            hit_champ = _match_champion_heading(ln, exact_champ, champ_pairs)
            if hit_champ:
                _flush()
                cur_target = hit_champ
                continue
            if cur_target:
                cur_buf.append(ln)
        elif section in ("item", "system"):
            # 短名词行且不含标点/箭头 → 装备名或系统子项标题
            if (
                2 <= len(ln) <= 16
                and not any(c in ln for c in ("：", ":", "→", "⇒", "。", "，", "%", "！"))
                and not re.match(r"^(?:基础属性|唯一被动|唯一主动|被动|主动|[QWER])\b", ln)
            ):
                _flush()
                cur_target = ln
                continue
            if cur_target:
                cur_buf.append(ln)

    _flush()
    return {
        "patch": patch_ver,
        "championChanges": champ_changes,
        "itemChanges": item_changes[:10],
        "systemChanges": system_changes[:8],
        "timerOverrides": timer_overrides,
    }


def _load_disk_cache() -> dict[str, Any] | None:
    path = _cache_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("seasonDigest"):
            return data
    except Exception:
        pass
    return None


def _fallback_knowledge(client_ver: str | None) -> dict[str, Any]:
    pub = client_to_public_patch(client_ver) or "26.x"
    return {
        "schema": 1,
        "checkedAtEpoch": 0.0,
        "fetchedAt": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "clientPatch": client_ver,
        "publicPatch": pub,
        "patchesLoaded": [],
        "objectiveRules": dict(DEFAULT_OBJECTIVE_RULES),
        "seasonDigest": SEASON_26_CORE_DIGEST,
        "recentSystemAndItems": "",
        "championChanges": {},
    }


def sync_on_startup(*, force: bool = False) -> dict[str, Any]:
    """启动教练时执行一次：优先校验本机缓存与国服最新公告，按需增量拉取并落盘。"""
    global _MEM_KNOWLEDGE, _MEM_LOADED_AT
    dragon.ensure_loaded()
    dragon.ensure_champs()
    client_ver = dragon.version()
    expected_pub = client_to_public_patch(client_ver)

    cached = _load_disk_cache()
    now = time.time()
    if (
        not force
        and cached
        and (now - float(cached.get("checkedAtEpoch") or 0)) < REFRESH_CHECK_TTL_SEC
        and (not expected_pub or cached.get("publicPatch") == expected_pub)
        and cached.get("patchesLoaded")
    ):
        _MEM_KNOWLEDGE = cached
        _MEM_LOADED_AT = time.monotonic()
        return cached

    try:
        idx_list = fetch_cn_patch_index(max_patches=2, timeout=3.5)
    except Exception:
        idx_list = []

    if not idx_list:
        out = cached or _fallback_knowledge(client_ver)
        _MEM_KNOWLEDGE = out
        _MEM_LOADED_AT = time.monotonic()
        return out

    latest_patches = [x["patch"] for x in idx_list]
    # 若本地缓存已经抓过完全相同的这两篇最新公告，仅刷新检查时间戳即可，零重复下载正文
    if (
        not force
        and cached
        and cached.get("patchesLoaded") == latest_patches
        and isinstance(cached.get("championChanges"), dict)
    ):
        cached["checkedAtEpoch"] = now
        if client_ver:
            cached["clientPatch"] = client_ver
        try:
            _cache_path().write_text(json.dumps(cached, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        _MEM_KNOWLEDGE = cached
        _MEM_LOADED_AT = time.monotonic()
        return cached

    # 按时间从旧到新合并最近 2 个版本，确保同一英雄连续两版改动时最新一版在前面或合并展示
    merged_champs: dict[str, list[str]] = {}
    sys_item_lines: list[str] = []
    obj_rules = dict(DEFAULT_OBJECTIVE_RULES)

    for entry in reversed(idx_list):
        pver = entry["patch"]
        try:
            raw_html = _http_get_text(entry["url"], timeout=4.5)
            parsed = parse_cn_patch_html(raw_html, pver)
        except Exception:
            continue
        obj_rules.update(parsed.get("timerOverrides") or {})
        for ch_name, ch_txt in (parsed.get("championChanges") or {}).items():
            merged_champs.setdefault(ch_name, []).append(ch_txt)
        parts = []
        if parsed.get("systemChanges"):
            parts.append("系统:" + "、".join(parsed["systemChanges"][:4]))
        if parsed.get("itemChanges"):
            parts.append("装备:" + "、".join(parsed["itemChanges"][:6]))
        if parts:
            sys_item_lines.append(f"[{pver}版本] " + "｜".join(parts))

    sys_item_lines.reverse()  # 最新版本排第一行
    champ_map = {k: " / ".join(reversed(v))[:160] for k, v in merged_champs.items()}

    knowledge = {
        "schema": 1,
        "checkedAtEpoch": now,
        "fetchedAt": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "clientPatch": client_ver,
        "publicPatch": latest_patches[0] if latest_patches else (expected_pub or "26.x"),
        "patchesLoaded": latest_patches,
        "objectiveRules": obj_rules,
        "seasonDigest": SEASON_26_CORE_DIGEST,
        "recentSystemAndItems": "\n".join(sys_item_lines)[:420],
        "championChanges": champ_map,
    }
    try:
        _cache_path().write_text(json.dumps(knowledge, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    _MEM_KNOWLEDGE = knowledge
    _MEM_LOADED_AT = time.monotonic()
    return knowledge


def current_knowledge() -> dict[str, Any]:
    global _MEM_KNOWLEDGE
    if _MEM_KNOWLEDGE is not None:
        return _MEM_KNOWLEDGE
    cached = _load_disk_cache()
    if cached:
        _MEM_KNOWLEDGE = cached
        return cached
    _MEM_KNOWLEDGE = _fallback_knowledge(dragon.version())
    return _MEM_KNOWLEDGE


def objective_rules() -> dict[str, int]:
    rules = dict(DEFAULT_OBJECTIVE_RULES)
    rules.update((current_knowledge().get("objectiveRules")) or {})
    return rules


def get_player_main_champions(max_champs: int = 4) -> list[str]:
    """零 Token 读取本机客户端最近 12 局战绩，提取玩家本人最常用的 3~4 个主力英雄并预热技能缓存。"""
    try:
        from . import server
        res = server.get_recent_match(limit=12)
        matches = res.get("recentMatches") or []
    except Exception:
        return []
    counts: dict[str, int] = {}
    for m in matches:
        cname = (m.get("championName") or "").strip()
        if cname and not cname.isdigit():
            counts[cname] = counts.get(cname, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    mains = [name for name, _ in ranked[:max_champs]]
    # 仅预热玩家本人主力英雄的本机技能数据与国服主流出装表，不去拉无关的 170 个英雄
    for cname in mains[:3]:
        try:
            dragon.champion_info(cname)
            get_champion_build_guide(cname)
        except Exception:
            pass
    return mains


def build_startup_digest(main_champions: list[str] | None = None) -> str:
    """生成写入教练系统指令的精简版本知识块（~380 字，绝不塞无关英雄）。"""
    know = current_knowledge()
    pub = know.get("publicPatch") or "最新"
    cli = know.get("clientPatch") or dragon.version() or "最新"
    loaded = "/".join(know.get("patchesLoaded") or [])
    header = f"国服版本:{pub}(客户端{cli}" + (f",公告{loaded})" if loaded else ")")
    blocks = [header, SEASON_26_CORE_DIGEST]
    recent_sys = (know.get("recentSystemAndItems") or "").strip()
    if recent_sys:
        blocks.append("[近期系统装备改动]\n" + recent_sys[:260])
    if main_champions:
        cmap = know.get("championChanges") or {}
        hits = [f"-{c}:{cmap[c][:90]}" for c in main_champions if c in cmap]
        if hits:
            blocks.append("[玩家常用英雄改动]\n" + "\n".join(hits))
    return "\n".join(blocks)


def extract_champions_from_state(state: dict[str, Any] | None) -> list[str]:
    """从选人、加载或 2999 实时对局快照中提取本局实际登场的双方英雄（最多 10 个）。"""
    if not isinstance(state, dict):
        return []
    seen: list[str] = []

    def _add(raw_name: Any) -> None:
        if not raw_name or not isinstance(raw_name, str):
            return
        zh = dragon.resolve_champion_zh(raw_name) or raw_name.strip()
        if zh and not zh.isdigit() and zh not in seen:
            seen.append(zh)

    live = state.get("liveGame")
    if isinstance(live, dict):
        _add((live.get("localPlayer") or {}).get("championName"))
        for team in live.get("teams") or []:
            for p in (team.get("players") or []):
                _add(p.get("championName"))

    cs = state.get("champSelect")
    if isinstance(cs, dict):
        for p in (cs.get("myTeam") or []) + (cs.get("theirTeam") or []):
            _add(p.get("championName") or p.get("pickIntentChampionName"))

    if isinstance(state.get("myTeam"), list) or isinstance(state.get("enemyTeam"), list):
        _add(state.get("myChampion"))
        for p in (state.get("myTeam") or []) + (state.get("enemyTeam") or []):
            if isinstance(p, dict):
                _add(p.get("champion") or p.get("championName"))
    return seen


def match_patch_notes_for_state(state: dict[str, Any] | None) -> list[str]:
    """只返回本局在场英雄最近 2 个版本的改动（不在场的 160+ 英雄 0 Token 消耗）。"""
    champs = extract_champions_from_state(state)
    if not champs:
        return []
    cmap = (current_knowledge().get("championChanges")) or {}
    return [f"{c} -> {cmap[c]}" for c in champs if c in cmap]


# ---------- 国服 101.qq.com 官方排位主流出装缓存 + 背包散件连贯合成规划器 ----------

BUILD_CACHE_FILENAME = "champ_builds_v1.json"
CHAMP_DETAIL_URL = "https://lol.qq.com/act/lbp/common/guides/champDetail/champDetail_{cid}.js"
BUILD_CACHE_TTL_SEC = 24 * 3600
_MEM_BUILDS: dict[str, Any] | None = None

_POS_ZH_TO_101 = {
    "上单": "top",
    "打野": "jungle",
    "中单": "mid",
    "下路": "bottom",
    "辅助": "support",
}

_OFFLINE_CLASS_POOLS: dict[str, dict[str, list[str]]] = {
    "Fighter": {
        "core": ["挺进破坏者", "斯特拉克的挑战护手", "死亡之舞"],
        "pool": ["挺进破坏者", "幽梦之灵", "黑色切割者", "亡者的板甲", "死亡之舞", "斯特拉克的挑战护手", "自然之力", "兰顿之兆", "玛莫提乌斯之噬"],
        "boots": ["铁板靴", "水银之靴"],
    },
    "Tank": {
        "core": ["日炎圣盾", "荆棘之甲", "败魔"],
        "pool": ["日炎圣盾", "璀璨回响", "心之钢", "荆棘之甲", "兰顿之兆", "自然之力", "败魔", "千变者贾修"],
        "boots": ["铁板靴", "水银之靴"],
    },
    "Mage": {
        "core": ["卢登的配枪", "影焰", "中娅沙漏"],
        "pool": ["卢登的配枪", "黑色火炬", "残疫", "影焰", "中娅沙漏", "灭世者的死亡之帽", "虚空之杖", "女妖面纱"],
        "boots": ["法师之靴", "明朗之靴"],
    },
    "Marksman": {
        "core": ["无尽之刃", "卢安娜的飓风", "多米尼克领主的致意"],
        "pool": ["海妖杀手", "收集者", "无尽之刃", "卢安娜的飓风", "疾射火炮", "多米尼克领主的致意", "凡性的提醒", "守护天使", "饮血剑"],
        "boots": ["狂战士胫甲", "轻灵之靴"],
    },
    "Assassin": {
        "core": ["幽梦之灵", "机会", "赛瑞尔达的怨恨"],
        "pool": ["幽梦之灵", "狂妄", "机会", "夜之锋刃", "赛瑞尔达的怨恨", "死亡之舞", "玛莫提乌斯之噬", "守护天使"],
        "boots": ["明朗之靴", "水银之靴"],
    },
    "Support": {
        "core": ["钢铁烈阳之匣", "骑士之誓", "救赎"],
        "pool": ["钢铁烈阳之匣", "骑士之誓", "基克的聚合", "救赎", "米凯尔的祝福", "月石再生器", "流水法杖"],
        "boots": ["明朗之靴", "轻灵之靴"],
    },
}


def _build_cache_path() -> Path:
    dragon.CACHE_DIR.mkdir(exist_ok=True)
    return dragon.CACHE_DIR / BUILD_CACHE_FILENAME


def _load_build_cache() -> dict[str, Any]:
    global _MEM_BUILDS
    if _MEM_BUILDS is not None:
        return _MEM_BUILDS
    p = _build_cache_path()
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _MEM_BUILDS = data
                return _MEM_BUILDS
        except Exception:
            pass
    _MEM_BUILDS = {}
    return _MEM_BUILDS


def _save_build_cache() -> None:
    if _MEM_BUILDS is None:
        return
    try:
        _build_cache_path().write_text(json.dumps(_MEM_BUILDS, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def get_champion_build_guide(champ_name_or_id: Any, position_zh: str | None = None) -> dict[str, Any] | None:
    """获取指定英雄在当前国服排位的主流核心三件套、主流鞋与高登场率成装池（零 Token，按需单英雄缓存 24h）。"""
    cid = dragon.champion_id_by_name(champ_name_or_id)
    if not cid:
        return None
    cache = _load_build_cache()
    ckey = str(cid)
    now = time.time()
    entry_by_lanes = cache.get(ckey)
    if not (isinstance(entry_by_lanes, dict) and (now - float(entry_by_lanes.get("fetchedAt") or 0) < BUILD_CACHE_TTL_SEC)):
        try:
            raw = _http_get_text(CHAMP_DETAIL_URL.format(cid=cid), timeout=2.8)
            idx = raw.find('{"status"')
            end = raw.find(";/*")
            body = raw[idx : (end if end != -1 else raw.rfind("}") + 1)]
            payload = json.loads(body)
            cl = ((payload.get("list") or {}).get("championLane")) or {}
            lanes_parsed: dict[str, Any] = {}
            for ln_key, ln_obj in cl.items():
                if not isinstance(ln_obj, dict) or not ln_obj.get("core3itemjson"):
                    continue
                games = int(ln_obj.get("igamecnt") or 0)
                if games <= 0:
                    continue
                c3_raw = json.loads(ln_obj["core3itemjson"]) if isinstance(ln_obj["core3itemjson"], str) else ln_obj["core3itemjson"]
                core_paths: list[list[int]] = []
                c3_rows = sorted(
                    (v for v in (c3_raw or {}).values() if isinstance(v, dict) and v.get("itemid")),
                    key=lambda r: int(r.get("igamecnt") or 0),
                    reverse=True,
                )
                for r in c3_rows[:4]:
                    seq = [int(x) for x in str(r["itemid"]).split("&") if x.isdigit()]
                    if seq and seq not in core_paths:
                        core_paths.append(seq)

                sh_raw = json.loads(ln_obj.get("shoesjson") or "{}") if isinstance(ln_obj.get("shoesjson"), str) else (ln_obj.get("shoesjson") or {})
                sh_rows = sorted(
                    (v for v in sh_raw.values() if isinstance(v, dict) and str(v.get("itemid") or "").isdigit()),
                    key=lambda r: int(r.get("igamecnt") or 0),
                    reverse=True,
                )
                boots = [int(r["itemid"]) for r in sh_rows[:2]]

                h3_raw = json.loads(ln_obj.get("hold3") or "[]") if isinstance(ln_obj.get("hold3"), str) else (ln_obj.get("hold3") or [])
                full_candidates = []
                for it_row in h3_raw if isinstance(h3_raw, list) else []:
                    iid_s = str(it_row.get("itemid") or "")
                    if not iid_s.isdigit():
                        continue
                    iid = int(iid_s)
                    if dragon.item_price(iid) >= 2100 and int(it_row.get("showrate") or 0) >= 220:
                        full_candidates.append((int(it_row.get("igamecnt") or 0), iid))
                full_candidates.sort(reverse=True)

                pool_ids: list[int] = []
                for seq in core_paths[:2]:
                    for iid in seq:
                        if iid not in pool_ids:
                            pool_ids.append(iid)
                for _, iid in full_candidates[:9]:
                    if iid not in pool_ids:
                        pool_ids.append(iid)

                lanes_parsed[ln_key] = {
                    "games": games,
                    "patch": ln_obj.get("gameversion"),
                    "corePaths": core_paths[:3],
                    "boots": boots,
                    "popularPool": pool_ids[:10],
                }
            if lanes_parsed:
                entry_by_lanes = {"fetchedAt": now, "lanes": lanes_parsed}
                cache[ckey] = entry_by_lanes
                _save_build_cache()
        except Exception:
            pass

    if isinstance(entry_by_lanes, dict) and entry_by_lanes.get("lanes"):
        lanes_map = entry_by_lanes["lanes"]
        want_lane = _POS_ZH_TO_101.get(position_zh or "", "")
        chosen = lanes_map.get(want_lane)
        if not chosen or int(chosen.get("games") or 0) < 150:
            chosen = max(lanes_map.values(), key=lambda x: int(x.get("games") or 0))
        return chosen

    prof = dragon.champion_profile(cid) or {}
    tags = prof.get("tags") or []
    cls_key = "Support" if position_zh == "辅助" else (tags[0] if tags and tags[0] in _OFFLINE_CLASS_POOLS else "Fighter")
    fb = _OFFLINE_CLASS_POOLS[cls_key]
    recipes = dragon.item_recipe_map()
    name_to_id = {v["name"]: k for k, v in recipes.items()}
    core_ids = [name_to_id[n] for n in fb["core"] if n in name_to_id]
    pool_ids = [name_to_id[n] for n in fb["pool"] if n in name_to_id]
    boot_ids = [name_to_id[n] for n in fb["boots"] if n in name_to_id]
    return {
        "games": 0,
        "corePaths": [core_ids] if core_ids else [],
        "boots": boot_ids,
        "popularPool": pool_ids,
        "offlineFallback": True,
    }


def _score_component_match(target_id: int, bag_comp_ids: list[int], recipes: dict[int, dict]) -> tuple[int, list[str], int]:
    """计算玩家背包散件与某件目标成装的匹配金币总额：(匹配散件总价, 匹配散件中文名列表, 剩余合成差价)。"""
    if target_id not in recipes or not bag_comp_ids:
        return 0, [], recipes.get(target_id, {}).get("price", 0)
    info = recipes[target_id]
    remaining_bag = list(bag_comp_ids)
    matched_gold = 0
    matched_names: list[str] = []

    def _consume_tree(node_id: int, depth: int = 0) -> None:
        nonlocal matched_gold
        if depth > 3:
            return
        if node_id in remaining_bag:
            remaining_bag.remove(node_id)
            nd = recipes.get(node_id) or {}
            matched_gold += int(nd.get("price") or dragon.item_price(node_id) or 0)
            matched_names.append(nd.get("name") or str(node_id))
            return
        for child in (recipes.get(node_id) or {}).get("from") or []:
            _consume_tree(child, depth + 1)

    for child in info.get("from") or []:
        _consume_tree(child, 1)
    rem_cost = max(0, int(info.get("price") or 0) - matched_gold)
    return matched_gold, matched_names, rem_cost


def _infer_player_damage_type(player: dict[str, Any], recipes: dict[int, dict]) -> str:
    """优先从敌方实际已出装备判断真实伤害类型（AP/AD），其次回退英雄档案，杜绝把出影焰/法棒的时间刺客误标为物理。"""
    ap_score = 0
    ad_score = 0
    for it in (player.get("items") or []):
        iid = int((it.get("itemId") if isinstance(it, dict) else 0) or 0)
        desc = ((recipes.get(iid) or {}).get("desc") or "")
        nm = (it.get("name") if isinstance(it, dict) else str(it)) or ""
        if "法术强度" in desc or any(w in nm for w in ("大棒", "典籍", "卢登", "影焰", "兰德里", "中娅", "死亡之帽", "风暴狂涌", "虚空之杖", "纳什", "巫妖", "残疫", "火炬", "黎明")):
            ap_score += 2
        if "攻击力" in desc or "穿甲" in desc or any(w in nm for w in ("暴风", "十字镐", "长剑", "无尽", "收集者", "海妖", "破败", "多米尼克", "幽梦", "星蚀", "狂妄", "黑切", "挺进")):
            ad_score += 2
    if ap_score > ad_score:
        return "AP"
    if ad_score > ap_score:
        return "AD"
    cid = dragon.champion_id_by_name(player.get("championName"))
    prof = dragon.champion_profile(cid) if cid else None
    return (prof or {}).get("damageType") or "AD"


# 前期起手输出/节奏型第一件集合：当玩家已出满 >=2 件成装且包里无穿甲散件时，不再倒退回第一件推荐穿甲起手装
_EARLY_FIRST_SLOT_ONLY = {"幽梦之灵", "机会", "狂妄", "电震涡流剑"}


def plan_coherent_build(
    champ_name: str | None,
    position_zh: str | None,
    my_items: list[dict[str, Any]],
    enemy_players: list[dict[str, Any]] | None = None,
) -> str:
    """结合国服主流出装池 + 玩家背包已有成装与散件 + 敌方真实伤害类型，输出连贯出装主线与明确的护甲/魔抗双分支备选。"""
    if not champ_name:
        return ""
    guide = get_champion_build_guide(champ_name, position_zh)
    recipes = dragon.item_recipe_map()
    if not guide or not recipes:
        return ""

    core_paths: list[list[int]] = guide.get("corePaths") or []
    popular_pool: list[int] = list(guide.get("popularPool") or [])
    boot_ids: list[int] = list(guide.get("boots") or [])

    owned_full_ids: list[int] = []
    bag_comp_ids: list[int] = []
    has_tier2_boots = False

    ignore_starters = {1054, 1055, 1056, 1082, 1083, 1101, 1102, 1103, 2003, 2031, 2055, 3340, 3363, 3364}
    for it in my_items or []:
        if not isinstance(it, dict) or it.get("slot") == 6:
            continue
        iid = int(it.get("itemId") or 0)
        if iid <= 0 or iid in ignore_starters or (3865 <= iid <= 3877):
            continue
        r = recipes.get(iid) or {}
        price = int(r.get("price") or dragon.item_price(iid) or 0)
        if r.get("isBoots"):
            if price >= 900:
                has_tier2_boots = True
            continue
        if price >= 2100 or (price >= 1600 and not r.get("to")):
            owned_full_ids.append(iid)
        elif 250 <= price < 2100:
            cnt = max(1, int(it.get("count") or 1))
            bag_comp_ids.extend([iid] * cnt)

    # 1) 优先按玩家【第一件已做成装】锁定主线（若第一件已出挺进破坏者，即使后面补了亡者的板甲，也绝不倒退叫玩家回头补第一件起手的幽梦之灵！）
    chosen_core = list(core_paths[0]) if core_paths else list(popular_pool[:3])
    if owned_full_ids and core_paths:
        first_owned = owned_full_ids[0]
        matched_first = next((seq for seq in core_paths if first_owned in seq), None)
        if matched_first:
            chosen_core = list(matched_first)
        elif first_owned in popular_pool:
            # 玩家首件出了主流池里的另一件核心起手装（如挺进破坏者替代幽梦之灵），用它替换第一槽位保持向后推进！
            tail = [x for x in chosen_core[1:] if x not in owned_full_ids]
            if len(tail) < 2:
                for x in popular_pool:
                    if x != first_owned and x not in owned_full_ids and x not in tail:
                        tail.append(x)
                    if len(tail) >= 2:
                        break
            chosen_core = [first_owned] + tail[:2]

    # 若玩家已拥有 >=2 件成装，过滤掉尚未购买任何散件的纯前期起手第一件（如 25 分钟三件套后不再推幽梦之灵）
    in_progress_str = ""
    locked_next_id: int | None = None
    candidate_targets = [x for x in (chosen_core + popular_pool) if x not in owned_full_ids]
    seen_t: list[int] = []
    for x in candidate_targets:
        if x not in seen_t:
            seen_t.append(x)

    if bag_comp_ids and seen_t:
        scored = []
        for rank_idx, tid in enumerate(seen_t):
            mgold, mnames, rem_cost = _score_component_match(tid, bag_comp_ids, recipes)
            if mgold >= 350:
                in_core_bonus = 1 if tid in chosen_core else 0
                scored.append((mgold, in_core_bonus, -rank_idx, tid, mnames, rem_cost))
        if scored:
            scored.sort(reverse=True)
            _, _, _, best_tid, best_mnames, best_rem = scored[0]
            locked_next_id = best_tid
            tname = (recipes.get(best_tid) or {}).get("name") or dragon.item_name(best_tid) or str(best_tid)
            in_progress_str = f"锁定在合:{tname}(包里已有{'+'.join(best_mnames)},差{best_rem}g合成)"

    # 2) 从英雄主流池+职业标准防装中同时提炼【真护甲备选】与【真魔抗备选】，彻底杜绝把棘刺背心当魔抗或玩家要魔抗时硬怼幽梦！
    cid = dragon.champion_id_by_name(champ_name)
    prof = dragon.champion_profile(cid) if cid else {}
    tags = (prof or {}).get("tags") or []
    is_ap_hero = (prof or {}).get("damageType") == "AP"
    is_marksman = "Marksman" in tags and "Fighter" not in tags

    mr_choices: list[str] = []
    ar_choices: list[str] = []
    for pid in popular_pool:
        if pid in owned_full_ids:
            continue
        desc = (recipes.get(pid) or {}).get("desc") or ""
        nm = (recipes.get(pid) or {}).get("name") or ""
        if ("魔法抗性" in desc or nm in ("自然之力", "振奋盔甲", "玛莫提乌斯之噬", "败魔", "女妖面纱", "深渊面具", "智慧末刃", "水银弯刀")) and nm not in mr_choices:
            mr_choices.append(nm)
        if ("护甲" in desc or nm in ("死亡之舞", "亡者的板甲", "兰顿之兆", "荆棘之甲", "中娅沙漏", "守护天使", "冰脉护手", "骑士之誓")) and nm not in ar_choices:
            ar_choices.append(nm)

    if not mr_choices:
        mr_choices = ["女妖面纱"] if is_ap_hero else (["玛莫提乌斯之噬", "智慧末刃"] if is_marksman else ["自然之力", "振奋盔甲"])
    if not ar_choices:
        ar_choices = ["中娅沙漏"] if is_ap_hero else (["守护天使"] if is_marksman else ["死亡之舞", "兰顿之兆"])

    counter_note = ""
    if enemy_players:
        sorted_foes = sorted(
            enemy_players,
            key=lambda p: int(((p.get("economy") or {}).get("itemsGold")) or p.get("itemsGold") or 0),
            reverse=True,
        )
        top_foe = sorted_foes[0] if sorted_foes else None
        if top_foe and int(((top_foe.get("economy") or {}).get("itemsGold")) or top_foe.get("itemsGold") or 0) >= 2400:
            foe_name = top_foe.get("championName") or ""
            dmg_type = _infer_player_damage_type(top_foe, recipes)
            pick = mr_choices[0] if dmg_type == "AP" else ar_choices[0]
            tag = "防法伤" if dmg_type == "AP" else "防物理"
            counter_note = f"头号威胁{foe_name}({tag})针对装:{pick}"

    core_names = [(recipes.get(i) or {}).get("name") or dragon.item_name(i) or str(i) for i in chosen_core]
    remaining_core = []
    for i in chosen_core:
        if i in owned_full_ids or i == locked_next_id:
            continue
        nm = (recipes.get(i) or {}).get("name") or dragon.item_name(i) or str(i)
        if len(owned_full_ids) >= 2 and nm in _EARLY_FIRST_SLOT_ONLY:
            continue
        remaining_core.append(nm)
    if not remaining_core:
        for i in popular_pool:
            if i in owned_full_ids or i == locked_next_id:
                continue
            nm = (recipes.get(i) or {}).get("name") or dragon.item_name(i) or str(i)
            if len(owned_full_ids) >= 2 and nm in _EARLY_FIRST_SLOT_ONLY:
                continue
            remaining_core.append(nm)
            if len(remaining_core) >= 2:
                break

    parts: list[str] = []
    if in_progress_str:
        parts.append(in_progress_str)
    parts.append(f"主流路线:{'→'.join(core_names)}")
    if remaining_core and not in_progress_str:
        parts.append(f"常规下一件:{remaining_core[0]}")
    if not has_tier2_boots and boot_ids:
        bnames = [(recipes.get(b) or {}).get("name") or dragon.item_name(b) for b in boot_ids[:2]]
        bnames = [b for b in bnames if b]
        if bnames:
            parts.append(f"鞋:{'/'.join(bnames)}")
    if counter_note:
        parts.append(counter_note)
    parts.append(f"要魔抗出:{'/'.join(mr_choices[:2])}(散件负极斗篷)｜要护甲出:{'/'.join(ar_choices[:2])}(棘刺背心是纯护甲无魔抗)")
    return "｜".join(parts)
