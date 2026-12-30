from __future__ import annotations

import base64
import hashlib
import json
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

from . import dragon, meta_sync


SCHEMA_VERSION = "0.1.0"
MCP_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}
READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "openWorldHint": False,
    "idempotentHint": True,
}


PHASE_MAP = {
    "None": "none",
    "Lobby": "lobby",
    "Matchmaking": "lobby",
    "ReadyCheck": "lobby",
    "ChampSelect": "champ_select",
    "GameStart": "loading",
    "InProgress": "in_game",
    "WaitingForStats": "post_game",
    "PreEndOfGame": "post_game",
    "EndOfGame": "post_game",
}

_CLIENT_CONTEXT_CACHE: dict[str, Any] | None = None
_CLIENT_CONTEXT_CACHE_AT = 0.0
_CLIENT_ONLINE_TTL = 120.0   # 客户端在线时端口和 token 不变，长缓存避免频繁拉起 PowerShell
_CLIENT_OFFLINE_TTL = 3.5    # 未启动时短缓存，防同一轮连刷多次子进程

DROP_KEYS = {
    "authorization",
    "commandLine",
    "executablePath",
    "lockfile",
    "path",
    "remotingAuthToken",
    "riotClientAuthToken",
    "token",
}

NULL_KEYS = {
    "actor",
    "displayName",
    "riotId",
    "summonerName",
    "target",
}

SENSITIVE_TEXT_PATTERNS = [
    re.compile(r"Basic\s+[A-Za-z0-9+/=]+", re.IGNORECASE),
    re.compile(r"--(?:remoting-auth-token|riotclient-auth-token)=[^\s\"]+", re.IGNORECASE),
    re.compile(r"[A-Za-z]:\\[^\s\"]+"),
]


class ToolError(Exception):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def fmt_mmss(seconds: Any) -> str | None:
    """秒数格式化成 mm:ss。时间换算只在代码里做，绝不留给模型算。"""
    if seconds is None:
        return None
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return None
    return f"{total // 60:02d}:{total % 60:02d}"


def run_powershell(script: str) -> str:
    utf8_script = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; " + script
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", utf8_script],
        capture_output=True,
        timeout=8,
        creationflags=0x08000000,  # CREATE_NO_WINDOW: GUI/exe 模式下不闪黑框
    )
    if result.returncode != 0 or not result.stdout:
        return ""
    try:
        return result.stdout.decode("utf-8").strip()
    except UnicodeDecodeError:
        return result.stdout.decode("gb18030", errors="ignore").strip()


def get_lcu_command_line() -> str:
    return run_powershell(
        "(Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -eq 'LeagueClientUx.exe' } | "
        "Select-Object -First 1 -ExpandProperty CommandLine)"
    )


def extract_arg(command_line: str, name: str) -> str | None:
    match = re.search(rf"--{re.escape(name)}=([^\"\s]+)|--{re.escape(name)}=\"([^\"]+)\"", command_line)
    if not match:
        return None
    return match.group(1) or match.group(2)


def invalidate_client_context() -> None:
    global _CLIENT_CONTEXT_CACHE, _CLIENT_CONTEXT_CACHE_AT
    _CLIENT_CONTEXT_CACHE = None
    _CLIENT_CONTEXT_CACHE_AT = 0.0


def get_client_context(force: bool = False) -> dict[str, Any]:
    global _CLIENT_CONTEXT_CACHE, _CLIENT_CONTEXT_CACHE_AT
    if not force and _CLIENT_CONTEXT_CACHE is not None:
        ttl = _CLIENT_ONLINE_TTL if _CLIENT_CONTEXT_CACHE.get("running") else _CLIENT_OFFLINE_TTL
        if time.monotonic() - _CLIENT_CONTEXT_CACHE_AT < ttl:
            return _CLIENT_CONTEXT_CACHE
    command_line = get_lcu_command_line()
    if not command_line:
        _CLIENT_CONTEXT_CACHE = {
            "running": False,
            "appPort": None,
            "remotingAuthToken": None,
            "riotClientPort": None,
            "riotClientAuthToken": None,
        }
        _CLIENT_CONTEXT_CACHE_AT = time.monotonic()
        return _CLIENT_CONTEXT_CACHE
    _CLIENT_CONTEXT_CACHE = {
        "running": True,
        "appPort": extract_arg(command_line, "app-port"),
        "remotingAuthToken": extract_arg(command_line, "remoting-auth-token"),
        "riotClientPort": extract_arg(command_line, "riotclient-app-port"),
        "riotClientAuthToken": extract_arg(command_line, "riotclient-auth-token"),
    }
    _CLIENT_CONTEXT_CACHE_AT = time.monotonic()
    return _CLIENT_CONTEXT_CACHE


def basic_auth(token: str) -> str:
    raw = f"riot:{token}".encode("ascii")
    return "Basic " + base64.b64encode(raw).decode("ascii")


_NO_PROXY_SSL_CONTEXT = ssl._create_unverified_context()
_LOCAL_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=_NO_PROXY_SSL_CONTEXT),
)


def get_json(url: str, token: str | None = None, timeout: float = 4.0) -> Any:
    """直连本机 127.0.0.1 回环接口，强制绕过系统代理与 HTTPS_PROXY 环境变量（防 Clash 拦截或超时）。"""
    headers = {}
    if token:
        headers["Authorization"] = basic_auth(token)
    request = urllib.request.Request(url, headers=headers)
    with _LOCAL_OPENER.open(request, timeout=timeout) as response:
        body = response.read().decode("utf-8")
    if body == "":
        return None
    return json.loads(body)


def try_get_json(url: str, token: str | None = None, timeout: float = 4.0) -> tuple[bool, Any, str | None]:
    try:
        return True, get_json(url, token, timeout), None
    except urllib.error.HTTPError as exc:
        return False, None, f"http_{exc.code}"
    except Exception as exc:
        return False, None, str(exc)


def lcu_get(path: str) -> tuple[bool, Any, str | None]:
    ctx = get_client_context()
    if not ctx["running"]:
        return False, None, "league_client_not_running"
    if not ctx["appPort"] or not ctx["remotingAuthToken"]:
        return False, None, "league_client_auth_not_found"
    ok, data, err = try_get_json(f"https://127.0.0.1:{ctx['appPort']}{path}", ctx["remotingAuthToken"])
    if not ok and err and not err.startswith("http_"):
        # 客户端可能重启换了端口，刷新一次进程上下文再重试一次
        invalidate_client_context()
        ctx = get_client_context(force=True)
        if ctx["running"] and ctx["appPort"] and ctx["remotingAuthToken"]:
            return try_get_json(f"https://127.0.0.1:{ctx['appPort']}{path}", ctx["remotingAuthToken"])
    return ok, data, err


def live_get(path: str, timeout: float = 1.2, retries: int = 1) -> tuple[bool, Any, str | None]:
    """读取 127.0.0.1:2999 Live Client Data API（现已重新开放）。支持二次重试防对局刚启动或瞬断。"""
    last_err: str | None = None
    attempts = max(1, retries)
    for idx in range(attempts):
        ok, data, err = try_get_json(f"https://127.0.0.1:2999{path}", None, timeout=timeout)
        if ok:
            return True, data, None
        last_err = err
        if err and err.startswith("http_"):
            # HTTP 404/400 等表示端口已响应但接口未就绪，稍等再试一次
            if idx + 1 < attempts:
                time.sleep(0.25)
                continue
            break
        if idx + 1 < attempts:
            time.sleep(0.2)
    return False, None, last_err


def stable_phase(raw_phase: Any) -> str:
    if not isinstance(raw_phase, str):
        return "unknown"
    return PHASE_MAP.get(raw_phase, "unknown")


def hash_puuid(puuid: str | None) -> str | None:
    if not puuid:
        return None
    return "sha256:" + hashlib.sha256(puuid.encode("utf-8")).hexdigest()


def is_sensitive_key(key: str) -> bool:
    normalized = key.replace("_", "").replace("-", "").lower()
    return any(item.lower() == normalized for item in DROP_KEYS)


def sanitize_text(value: str) -> str:
    sanitized = value
    for pattern in SENSITIVE_TEXT_PATTERNS:
        sanitized = pattern.sub("[redacted]", sanitized)
    return sanitized


def sanitize_output(value: Any) -> Any:
    if isinstance(value, list):
        return [sanitize_output(item) for item in value]
    if isinstance(value, dict):
        sanitized = {}
        for key, item in value.items():
            if is_sensitive_key(key):
                continue
            if key in NULL_KEYS:
                sanitized[key] = None
                continue
            sanitized[key] = sanitize_output(item)
        return sanitized
    if isinstance(value, str):
        return sanitize_text(value)
    return value


def normalize_summoner(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not raw:
        return None
    return {
        "summonerId": int(raw.get("summonerId") or 0),
        "puuidHash": hash_puuid(raw.get("puuid")),
        "displayName": raw.get("displayName") or raw.get("gameName"),
        "level": raw.get("summonerLevel"),
        "profileIconId": raw.get("profileIconId"),
    }


def get_region_locale() -> dict[str, Any]:
    ok, data, _ = lcu_get("/riotclient/region-locale")
    if ok and isinstance(data, dict):
        return {
            "region": data.get("region"),
            "locale": data.get("locale"),
        }
    return {"region": None, "locale": None}


def availability(live_ok: bool | None = None) -> dict[str, bool]:
    ctx = get_client_context()
    if live_ok is None:
        live_ok, _, _ = live_get("/liveclientdata/allgamedata", timeout=0.6, retries=1)
    return {
        "leagueClientApi": bool(ctx["running"] and ctx["appPort"] and ctx["remotingAuthToken"]),
        "riotClientApi": bool(ctx["running"] and ctx["riotClientPort"] and ctx["riotClientAuthToken"]),
        "liveClientDataApi": live_ok,
    }


def empty_state(phase: str = "unknown", live_ok: bool | None = None) -> dict[str, Any]:
    region_locale = get_region_locale()
    ok, summoner, _ = lcu_get("/lol-summoner/v1/current-summoner")
    return {
        "schemaVersion": SCHEMA_VERSION,
        "collectedAt": now_iso(),
        "source": {
            "client": "league-client",
            "region": region_locale["region"],
            "locale": region_locale["locale"],
        },
        "phase": phase,
        "summoner": normalize_summoner(summoner if ok else None),
        "lobby": None,
        "champSelect": None,
        "liveGame": None,
        "postGame": None,
        "recentMatches": [],
        "availability": availability(live_ok),
    }


def get_status() -> dict[str, Any]:
    ctx = get_client_context()
    ok, raw_phase, error = lcu_get("/lol-gameflow/v1/gameflow-phase")
    phase = stable_phase(raw_phase) if ok else "unknown"
    return {
        "running": ctx["running"],
        "phase": phase,
        "patchVersion": dragon.version(),
        "rawPhase": raw_phase if ok else None,
        "ports": {
            "leagueClientApi": int(ctx["appPort"]) if ctx["appPort"] else None,
            "riotClientApi": int(ctx["riotClientPort"]) if ctx["riotClientPort"] else None,
            "liveClientDataApi": 2999,
        },
        "availability": availability(),
        "error": error,
    }


POSITION_ZH = {
    "TOP": "上单", "JUNGLE": "打野", "MIDDLE": "中单", "MID": "中单",
    "BOTTOM": "下路", "BOT": "下路", "UTILITY": "辅助", "SUPPORT": "辅助", "NONE": "未知", "": "未知",
}
CANONICAL_POS_MAP = {
    "TOP": "TOP",
    "JUNGLE": "JUNGLE",
    "MIDDLE": "MIDDLE",
    "MID": "MIDDLE",
    "BOTTOM": "BOTTOM",
    "BOT": "BOTTOM",
    "UTILITY": "UTILITY",
    "SUPPORT": "UTILITY",
}
SMITE_SPELL_ID = 11
SUPPORT_ITEM_IDS = {3865, 3866, 3867, 3869, 3870, 3871, 3876, 3877}
SUPPORT_ITEM_NAMES = (
    "世界地图", "符文罗盘", "异世珍藏", "星界据守",
    "圆梦使者", "扎兹沙克的溃口", "摩天雪橇", "血鸣",
)
_LCU_NAMES: dict[str, dict[int, str]] = {}


def _lcu_names(kind: str) -> dict[int, str]:
    """英雄/装备中文名，取本机客户端自带数据（离线、与客户端版本一致）。"""
    if kind not in _LCU_NAMES:
        path = {"champ": "/lol-game-data/assets/v1/champion-summary.json",
                "item": "/lol-game-data/assets/v1/items.json"}[kind]
        ok, data, _ = lcu_get(path)
        _LCU_NAMES[kind] = {int(x["id"]): x["name"] for x in data if isinstance(x, dict) and "id" in x} if ok and isinstance(data, list) else {}
    return _LCU_NAMES[kind]


def _champ_zh(cid: Any) -> str | None:
    if not cid:
        return None
    try:
        iid = int(cid)
        if iid <= 0:
            return None
        return _lcu_names("champ").get(iid) or dragon.champion_name(iid) or str(iid)
    except (TypeError, ValueError):
        return dragon.resolve_champion_zh(cid) or str(cid)


def _items_zh(stats: dict[str, Any]) -> list[str]:
    names = _lcu_names("item")
    out = []
    for i in range(6):  # item6 是饰品眼，不算出装
        iid = stats.get(f"item{i}")
        if iid:
            out.append(names.get(int(iid)) or dragon.item_name(iid) or str(iid))
    return out


def normalize_champ_select_player(raw: dict[str, Any], local_cell_id: int | None) -> dict[str, Any]:
    cell_id = raw.get("cellId")
    cid = raw.get("championId") or None
    intent_id = raw.get("championPickIntent") or None
    pos = raw.get("assignedPosition") or None
    s1 = raw.get("spell1Id") or None
    s2 = raw.get("spell2Id") or None
    return {
        "cellId": cell_id,
        "isLocalPlayer": cell_id == local_cell_id,
        "championId": cid,
        "championName": _champ_zh(cid),
        "assignedPosition": pos,
        "positionZh": POSITION_ZH.get((pos or "").upper(), pos) if pos else None,
        "spell1Id": s1,
        "spell2Id": s2,
        "spellsZh": [s for s in (dragon.spell_name(s1), dragon.spell_name(s2)) if s],
        "pickIntentChampionId": intent_id,
        "pickIntentChampionName": _champ_zh(intent_id),
    }


def _champ_select_team_check(my_team: list[dict[str, Any]]) -> dict[str, Any]:
    """零成本选人阵容体检：检查打野是否漏带惩戒、伤害结构是否极端偏纯 AD/纯 AP。"""
    has_smite = any(SMITE_SPELL_ID in (p.get("spell1Id"), p.get("spell2Id")) for p in my_team)
    has_jungle_pos = any((p.get("assignedPosition") or "").upper() == "JUNGLE" for p in my_team)
    ad_count = ap_count = mix_count = 0
    for p in my_team:
        cid = p.get("championId") or p.get("pickIntentChampionId")
        prof = dragon.champion_profile(cid) if cid else None
        if not prof:
            continue
        dt = prof.get("damageType")
        if dt == "AD":
            ad_count += 1
        elif dt == "AP":
            ap_count += 1
        else:
            mix_count += 1
    warnings: list[str] = []
    if (len(my_team) == 5 or has_jungle_pos) and not has_smite:
        warnings.append("我方暂无人带惩戒，请确认打野召唤师技能是否漏换")
    picked_total = ad_count + ap_count + mix_count
    if picked_total >= 4 and ap_count == 0 and mix_count == 0:
        warnings.append("我方阵容偏纯物理伤害（菜刀队），敌方叠护甲后中后期极难打，未锁位置建议补法系输出")
    elif picked_total >= 4 and ad_count == 0 and mix_count == 0:
        warnings.append("我方阵容偏纯法术伤害，敌方叠魔抗后团战乏力，注意补持续物理输出或早做百分比法穿")
    return {
        "hasSmite": has_smite,
        "damageCounts": {"ad": ad_count, "ap": ap_count, "mixed": mix_count},
        "warnings": warnings,
    }


def normalize_champ_select(raw: dict[str, Any]) -> dict[str, Any]:
    local_cell_id = raw.get("localPlayerCellId")
    actions = []
    for group in raw.get("actions") or []:
        for action in group:
            cid = action.get("championId") or None
            actions.append(
                {
                    "type": action.get("type") if action.get("type") in {"pick", "ban"} else "unknown",
                    "actorCellId": action.get("actorCellId"),
                    "championId": cid,
                    "championName": _champ_zh(cid),
                    "completed": bool(action.get("completed")),
                    "isInProgress": bool(action.get("isInProgress")),
                }
            )
    bans = raw.get("bans") or {}
    my_bans = [item for item in bans.get("myTeamBans") or [] if item]
    their_bans = [item for item in bans.get("theirTeamBans") or [] if item]
    timer = raw.get("timer") or {}
    my_team = [normalize_champ_select_player(player, local_cell_id) for player in raw.get("myTeam") or []]
    their_team = [normalize_champ_select_player(player, local_cell_id) for player in raw.get("theirTeam") or []]
    my_turn_action = next(
        (
            a["type"]
            for a in actions
            if a.get("actorCellId") == local_cell_id and a.get("isInProgress") and not a.get("completed")
        ),
        None,
    )
    me_entry = next((p for p in my_team if p.get("isLocalPlayer")), None)
    my_pos = (me_entry or {}).get("positionZh")
    opp_champ = None
    if my_pos and my_pos != "未知":
        opp_champ = next(
            (p.get("championName") for p in their_team if p.get("positionZh") == my_pos and p.get("championName")),
            None,
        )
    return {
        "timer": {
            "phase": timer.get("phase"),
            "adjustedTimeLeftMs": timer.get("adjustedTimeLeftInPhase"),
        },
        "localPlayerCellId": local_cell_id,
        "myTurnAction": my_turn_action,
        "myPositionZh": my_pos,
        "laneOpponentChampion": opp_champ,
        "myTeam": my_team,
        "theirTeam": their_team,
        "bans": {
            "myTeamBans": my_bans,
            "theirTeamBans": their_bans,
            "myTeamBansZh": [_champ_zh(x) or str(x) for x in my_bans],
            "theirTeamBansZh": [_champ_zh(x) or str(x) for x in their_bans],
        },
        "teamCheck": _champ_select_team_check(my_team),
        "actions": actions,
    }


_PERK_TABLE: dict[int, dict[str, Any]] = {}
_STYLE_TABLE: dict[int, str] = {}


def get_my_runes() -> dict[str, Any]:
    """玩家当前启用的符文页（选人阶段改的符文页实时生效），含每个符文的中文名和效果简述。"""
    if not _PERK_TABLE:
        ok, perks, _ = lcu_get("/lol-perks/v1/perks")
        for p in perks if ok and isinstance(perks, list) else []:
            _PERK_TABLE[int(p["id"])] = p
        ok, styles, _ = lcu_get("/lol-perks/v1/styles")
        for st in styles if ok and isinstance(styles, list) else []:
            _STYLE_TABLE[int(st["id"])] = st.get("name")
    ok, page, error = lcu_get("/lol-perks/v1/currentpage")
    if not ok or not isinstance(page, dict):
        return {"error": error or "rune_page_unavailable"}

    def perk(pid: int) -> dict[str, Any]:
        p = _PERK_TABLE.get(int(pid)) or {}
        return {"name": p.get("name") or str(pid), "effect": sanitize_text(re.sub(r"<[^>]+>", "", p.get("shortDesc") or ""))}

    ids = page.get("selectedPerkIds") or []
    runes = [perk(i) for i in ids]
    return {
        "pageName": page.get("name"),
        "primaryStyle": _STYLE_TABLE.get(page.get("primaryStyleId"), page.get("primaryStyleId")),
        "subStyle": _STYLE_TABLE.get(page.get("subStyleId"), page.get("subStyleId")),
        "keystone": runes[0] if runes else None,
        "primaryRunes": runes[1:4],
        "secondaryRunes": runes[4:6],
        "statShards": [r["name"] for r in runes[6:9]],
    }


def get_champion_select() -> dict[str, Any]:
    ok_phase, raw_phase, _ = lcu_get("/lol-gameflow/v1/gameflow-phase")
    state = empty_state(stable_phase(raw_phase) if ok_phase else "unknown")
    ok, data, error = lcu_get("/lol-champ-select/v1/session")
    if ok and isinstance(data, dict):
        state["champSelect"] = normalize_champ_select(data)
        try:
            state["champSelect"]["myRunes"] = get_my_runes()  # 玩家当前选的符文
        except Exception:
            pass
        patch_hits = meta_sync.match_patch_notes_for_state(state)
        if patch_hits:
            state["champSelect"]["activePatchChanges"] = patch_hits
    else:
        state["unavailableReason"] = error or "not_in_champion_select"
    return state


def normalize_live_item(raw: dict[str, Any], index: int) -> dict[str, Any] | None:
    item_id = raw.get("itemID") or raw.get("itemId")
    if not item_id:
        return None
    iid = int(item_id)
    count = max(1, int(raw.get("count") or 1))
    # 2999 实时接口返回的 raw["price"] 是最后一步【合成差价】(如挺进破坏者仅报 750 而非总价 3300)，
    # 必须取商店完整总价 dragon.item_price(iid) 与 raw["price"] 的较大值，否则成装经济会被严重低估！
    raw_price = raw.get("price")
    raw_p = int(raw_price) if isinstance(raw_price, (int, float)) and raw_price > 0 else 0
    unit_price = max(dragon.item_price(iid), raw_p)
    return {
        "itemId": iid,
        "name": _lcu_names("item").get(iid) or dragon.item_name(iid) or raw.get("displayName"),
        "slot": raw.get("slot", index),
        "count": count,
        "totalPrice": unit_price * count,
    }


def normalize_live_player(raw: dict[str, Any], active_player: dict[str, Any] | None = None) -> dict[str, Any]:
    scores = raw.get("scores") or {}
    has_active = bool(active_player)
    active_player = active_player or {}
    items = []
    items_gold = 0
    for index, item in enumerate(raw.get("items") or []):
        normalized = normalize_live_item(item, index)
        if normalized:
            # slot 6 为免费饰品槽，只累计真实商店装备价格
            if normalized.get("slot") != 6:
                items_gold += int(normalized.get("totalPrice") or 0)
            items.append(normalized)
    spells = raw.get("summonerSpells") or {}
    sp1 = (spells.get("summonerSpellOne") or {}).get("displayName")
    sp2 = (spells.get("summonerSpellTwo") or {}).get("displayName")
    pos_raw = raw.get("position") or raw.get("teamPosition") or ""
    pos_zh = POSITION_ZH.get(str(pos_raw).upper(), pos_raw or "未知")
    if pos_zh == "未知" and any(s and ("惩戒" in str(s) or "smite" in str(s).lower()) for s in (sp1, sp2)):
        pos_zh = "打野"

    is_dead = bool(raw.get("isDead", False))
    respawn_sec = int(round(float(raw.get("respawnTimer") or 0))) if is_dead else 0
    cur_gold_raw = raw.get("currentGold", active_player.get("currentGold") if has_active else None)
    cur_gold = int(round(float(cur_gold_raw))) if isinstance(cur_gold_raw, (int, float)) else None
    total_gold_raw = raw.get("totalGold", active_player.get("totalGold") if has_active else None)
    if isinstance(total_gold_raw, (int, float)):
        total_gold = int(round(float(total_gold_raw)))
    elif cur_gold is not None:
        total_gold = cur_gold + items_gold
    else:
        total_gold = items_gold

    champ_zh = (
        dragon.resolve_champion_zh(raw.get("championName"), raw.get("rawChampionName"))
        or raw.get("championName")
    )
    result: dict[str, Any] = {
        "riotId": raw.get("riotId") or raw.get("summonerName"),
        "championName": champ_zh,
        "level": raw.get("level", active_player.get("level") if has_active else None),
        "position": pos_raw or None,
        "positionZh": pos_zh,
        "isDead": is_dead,
        "respawnTimerSec": respawn_sec,
        "score": {
            "kills": scores.get("kills"),
            "deaths": scores.get("deaths"),
            "assists": scores.get("assists"),
            "creepScore": scores.get("creepScore"),
            "visionScore": scores.get("wardScore"),
        },
        "economy": {
            "currentGold": cur_gold,
            "itemsGold": items_gold,
            "totalGold": total_gold,
        },
        "items": items,
        "summonerSpells": {
            "spell1": sp1,
            "spell2": sp2,
        },
    }
    if has_active:
        cstats = active_player.get("championStats") or {}
        max_hp = cstats.get("maxHealth")
        cur_hp = cstats.get("currentHealth")
        if isinstance(max_hp, (int, float)) and max_hp > 0 and isinstance(cur_hp, (int, float)):
            result["health"] = {
                "current": int(round(cur_hp)),
                "max": int(round(max_hp)),
                "pct": int(round(cur_hp / max_hp * 100)),
            }
        if cstats:
            result["combatStats"] = {
                "attackDamage": int(round(cstats.get("attackDamage") or 0)),
                "abilityPower": int(round(cstats.get("abilityPower") or 0)),
                "armor": int(round(cstats.get("armor") or 0)),
                "magicResist": int(round(cstats.get("magicResist") or 0)),
                "moveSpeed": int(round(cstats.get("moveSpeed") or 0)),
            }
            rmax = cstats.get("resourceMax")
            rval = cstats.get("resourceValue")
            rtype = str(cstats.get("resourceType") or "").upper()
            if isinstance(rmax, (int, float)) and rmax > 0 and isinstance(rval, (int, float)):
                result["resource"] = {
                    "type": rtype or "RESOURCE",
                    "current": int(round(rval)),
                    "max": int(round(rmax)),
                    "pct": int(round(rval / rmax * 100)),
                }
        raw_abilities = active_player.get("abilities")
        if isinstance(raw_abilities, dict):
            ab_levels: dict[str, Any] = {}
            for sk in ("Q", "W", "E", "R"):
                sk_obj = raw_abilities.get(sk)
                if isinstance(sk_obj, dict) and isinstance(sk_obj.get("abilityLevel"), (int, float)):
                    ab_levels[sk] = int(sk_obj["abilityLevel"])
            if ab_levels:
                ab_levels["ultLearned"] = int(ab_levels.get("R") or 0) > 0
                result["abilities"] = ab_levels
        frunes = active_player.get("fullRunes") or {}
        ks = (frunes.get("keystone") or {}).get("displayName")
        if ks:
            result["activeRunes"] = {
                "keystone": ks,
                "primaryStyle": (frunes.get("primaryRuneTree") or {}).get("displayName"),
                "secondaryStyle": (frunes.get("secondaryRuneTree") or {}).get("displayName"),
            }
    trinket = next((it.get("name") for it in items if it.get("slot") == 6 and it.get("name")), None)
    has_pink = any(it.get("itemId") == 2055 for it in items)
    result["visionGear"] = {"trinket": trinket, "hasControlWard": has_pink}
    return result


def _build_live_player_lookup(all_players: list, my_side: str | None) -> tuple[dict[str, str], dict[str, str]]:
    """将对局内召唤师名/RiotId 映射成脱敏的『英雄名(我方/敌方)』与阵营，零泄露玩家昵称。"""
    label_map: dict[str, str] = {}
    side_map: dict[str, str] = {}
    for p in all_players or []:
        champ = (
            dragon.resolve_champion_zh(p.get("championName"), p.get("rawChampionName"))
            or p.get("championName")
            or "未知英雄"
        )
        p_team = p.get("team")
        if my_side in ("ORDER", "CHAOS"):
            rel = "myTeam" if p_team == my_side else "enemyTeam"
            rel_zh = "我方" if rel == "myTeam" else "敌方"
        else:
            rel = "blue" if p_team == "ORDER" else "red"
            rel_zh = "蓝方" if p_team == "ORDER" else "红方"
        label = f"{champ}({rel_zh})"
        for raw_key in (p.get("summonerName"), p.get("riotId"), p.get("riotIdGameName")):
            if raw_key and isinstance(raw_key, str):
                k = raw_key.strip()
                if k:
                    label_map[k] = label
                    label_map[k.lower()] = label
                    side_map[k] = rel
                    side_map[k.lower()] = rel
                base = _base_name(k)
                if base:
                    label_map.setdefault(base, label)
                    side_map.setdefault(base, rel)
    return label_map, side_map


def _safe_entity_label(raw_name: Any, label_map: dict[str, str]) -> str | None:
    """只返回已映射的英雄标签或地图野怪/防御塔代称，绝不透传原始玩家昵称。"""
    if not raw_name or not isinstance(raw_name, str):
        return None
    s = raw_name.strip()
    if not s:
        return None
    hit = label_map.get(s) or label_map.get(s.lower()) or label_map.get(_base_name(s))
    if hit:
        return hit
    low = s.lower()
    if low.startswith("turret_"):
        return "防御塔"
    if low.startswith(("minion_", "sru_orderminion", "sru_chaosminion")):
        return "小兵"
    if "dragon" in low:
        return "小龙"
    if "baron" in low:
        return "男爵"
    if "herald" in low:
        return "峡谷先锋"
    if "horde" in low:
        return "虚空巢虫"
    return None


TERRAIN_ZH = {
    "Default": "标准峡谷",
    "Infernal": "炼狱峡谷",
    "Mountain": "山脉峡谷",
    "Ocean": "海洋峡谷",
    "Cloud": "云端峡谷",
    "Hextech": "海克斯峡谷",
    "Chemtech": "炼金科技峡谷",
}


def _parse_structure_id(raw_id: Any, my_side: str | None) -> dict[str, str] | None:
    """解析 2999 事件里的防御塔/水晶编号（如 Turret_T1_L_03_A / Turret_T2_C_05_A / Barracks_T1_C1）。
    T1/T100 属于蓝方(ORDER)，T2/T200 属于红方(CHAOS)；建筑被毁意味着对方阵营拿下了这座建筑（即使小兵补刀也绝不漏计）。
    """
    if not raw_id or not isinstance(raw_id, str):
        return None
    s = raw_id.strip()
    if not s:
        return None
    up = s.upper()
    owner_team = None
    if "_T1_" in up or "_T100_" in up or "ORDER" in up:
        owner_team = "ORDER"
    elif "_T2_" in up or "_T200_" in up or "CHAOS" in up:
        owner_team = "CHAOS"

    lane = None
    if re.search(r"_(?:L|L1|TOP)(?:_|$)", up):
        lane = "上路"
    elif re.search(r"_(?:C|C1|MID|MIDDLE)(?:_|$)", up):
        lane = "中路"
    elif re.search(r"_(?:R|R1|BOT|BOTTOM)(?:_|$)", up):
        lane = "下路"

    kind = "水晶" if ("INHIB" in up or "BARRACKS" in up) else "防御塔"
    tier = kind
    if kind == "防御塔":
        if "OUTER" in up:
            tier = "一塔"
        elif "INNER" in up:
            tier = "二塔"
        elif "NEXUS" in up or "SHRINE" in up:
            tier = "门牙塔"
        else:
            m_num = re.search(r"_(?:P)?0?([1-5])(?:_|$)", up)
            idx = int(m_num.group(1)) if m_num else 0
            if lane == "中路" and "_P" not in up:
                tier = {5: "一塔", 4: "二塔", 3: "高地塔", 2: "门牙塔", 1: "门牙塔"}.get(idx, "防御塔")
            else:
                tier = {3: "一塔", 2: "二塔", 1: "高地塔"}.get(idx, "防御塔")

    owner_rel = None
    destroyed_by = None
    if owner_team and my_side in ("ORDER", "CHAOS"):
        owner_rel = "myTeam" if owner_team == my_side else "enemyTeam"
        destroyed_by = "enemyTeam" if owner_rel == "myTeam" else "myTeam"

    owner_zh = {"myTeam": "我方", "enemyTeam": "敌方"}.get(owner_rel or "", "")
    label = f"{owner_zh}{lane or ''}{tier}".strip() or kind
    out: dict[str, str] = {"kind": kind, "tier": tier, "label": label}
    if lane:
        out["lane"] = lane
    if owner_rel:
        out["ownerSide"] = owner_rel
    if destroyed_by:
        out["destroyedBySide"] = destroyed_by
    return out


def normalize_live_event(
    raw: dict[str, Any],
    label_map: dict[str, str] | None = None,
    side_map: dict[str, str] | None = None,
    my_side: str | None = None,
) -> dict[str, Any]:
    label_map = label_map or {}
    side_map = side_map or {}
    killer_raw = raw.get("KillerName") or raw.get("Acer")
    victim_raw = raw.get("VictimName")
    actor_side = None
    if isinstance(killer_raw, str) and killer_raw.strip():
        k = killer_raw.strip()
        actor_side = side_map.get(k) or side_map.get(k.lower()) or side_map.get(_base_name(k))

    raw_struct = raw.get("TurretKilled") or raw.get("InhibKilled") or raw.get("InhibRespawned") or raw.get("InhibRespawningSoon")
    struct_info = _parse_structure_id(raw_struct, my_side)
    if not actor_side and struct_info and raw.get("EventName") in ("TurretKilled", "InhibKilled", "FirstBrick"):
        actor_side = struct_info.get("destroyedBySide")

    assisters = [
        lbl for a in (raw.get("Assisters") or [])
        if (lbl := _safe_entity_label(a, label_map))
    ]
    out: dict[str, Any] = {
        "timeSec": raw.get("EventTime"),
        "timeText": fmt_mmss(raw.get("EventTime")),
        "type": raw.get("EventName") or "unknown",
        "actor": killer_raw,
        "target": victim_raw,
        "actorChampion": _safe_entity_label(killer_raw, label_map),
        "targetChampion": _safe_entity_label(victim_raw, label_map) or (struct_info.get("label") if struct_info else None),
        "actorSide": actor_side,
        "assistants": [],
        "assistChampions": assisters,
    }
    if struct_info:
        out["structure"] = struct_info
    if raw.get("DragonType"):
        out["dragonType"] = raw.get("DragonType")
    if raw.get("Stolen") is not None:
        out["stolen"] = bool(raw.get("Stolen"))
    return out


INHIB_RESPAWN_SEC = 300    # 水晶被破后 5 分钟重生


def summarize_live_objectives(events: list[dict[str, Any]]) -> dict[str, Any]:
    """根据全量对局事件统计双方已拿地图资源数（判断是否听牌/龙魂，小兵推塔也可通过 structure 准确归属）。"""
    counts = {
        "myDragons": 0,
        "enemyDragons": 0,
        "elderKills": 0,
        "myBarons": 0,
        "enemyBarons": 0,
        "myHeralds": 0,
        "enemyHeralds": 0,
        "myVoidgrubs": 0,
        "enemyVoidgrubs": 0,
        "myTurrets": 0,
        "enemyTurrets": 0,
        "myInhibsTaken": 0,
        "enemyInhibsTaken": 0,
    }
    for ev in events:
        etype = ev.get("type")
        side = ev.get("actorSide") or ((ev.get("structure") or {}).get("destroyedBySide"))
        is_my = side == "myTeam"
        is_enemy = side == "enemyTeam"
        if etype == "DragonKill":
            if str(ev.get("dragonType") or "").lower() == "elder":
                counts["elderKills"] += 1
            elif is_my:
                counts["myDragons"] += 1
            elif is_enemy:
                counts["enemyDragons"] += 1
        elif etype == "BaronKill":
            if is_my:
                counts["myBarons"] += 1
            elif is_enemy:
                counts["enemyBarons"] += 1
        elif etype == "HeraldKill":
            if is_my:
                counts["myHeralds"] += 1
            elif is_enemy:
                counts["enemyHeralds"] += 1
        elif etype == "HordeKill":
            if is_my:
                counts["myVoidgrubs"] += 1
            elif is_enemy:
                counts["enemyVoidgrubs"] += 1
        elif etype == "TurretKilled":
            if is_my:
                counts["myTurrets"] += 1
            elif is_enemy:
                counts["enemyTurrets"] += 1
        elif etype == "InhibKilled":
            if is_my:
                counts["myInhibsTaken"] += 1
            elif is_enemy:
                counts["enemyInhibsTaken"] += 1
    counts["dragonSoulClaimed"] = (
        counts["myDragons"] >= 4 or counts["enemyDragons"] >= 4 or counts["elderKills"] > 0
    )
    return counts


def summarize_lane_structures(game_time: Any, events: list[dict[str, Any]]) -> dict[str, Any]:
    """根据全量拆塔与破水晶事件，实时还原上/中/下三路当前最外层存活目标塔及破损水晶复活倒计时。"""
    lanes = ("上路", "中路", "下路")
    tier_order = ("一塔", "二塔", "高地塔")
    fallen: dict[str, dict[str, set[str]]] = {
        "myTeam": {ln: set() for ln in lanes},
        "enemyTeam": {ln: set() for ln in lanes},
    }
    inhib_down_at: dict[tuple[str, str], float] = {}

    try:
        now = float(game_time) if game_time is not None else 0.0
    except (TypeError, ValueError):
        now = 0.0

    for ev in events:
        etype = ev.get("type")
        st = ev.get("structure") or {}
        owner = st.get("ownerSide")
        lane = st.get("lane")
        tier = st.get("tier")
        t_sec = ev.get("timeSec")
        if owner not in ("myTeam", "enemyTeam") or lane not in lanes:
            continue
        if etype == "TurretKilled":
            # 召唤师峡谷同路防御塔物理上只能从外向内依次告破（一塔 -> 二塔 -> 高地塔 -> 门牙塔）：
            # 若客户端新版地图物件名未携带旧数字后缀（tier=="防御塔"），自动按该路外层现存第一座塔顺序递进！
            if tier in tier_order and tier not in fallen[owner][lane]:
                fallen[owner][lane].add(tier)
            else:
                nxt_standing = next((t for t in tier_order if t not in fallen[owner][lane]), None)
                if nxt_standing:
                    fallen[owner][lane].add(nxt_standing)
                else:
                    fallen[owner][lane].add("门牙塔")
        elif etype == "InhibKilled" and isinstance(t_sec, (int, float)):
            # 水晶能被破说明该路一塔/二塔/高地塔必定已全部告破
            for t in tier_order:
                fallen[owner][lane].add(t)
            inhib_down_at[(owner, lane)] = float(t_sec)
        elif etype == "InhibRespawned":
            inhib_down_at.pop((owner, lane), None)

    def _frontline(owner: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for ln in lanes:
            down_set = fallen[owner][ln]
            nxt = next((t for t in tier_order if t not in down_set), None)
            if nxt:
                out[ln] = nxt
            else:
                inhib_broken = (owner, ln) in inhib_down_at and (now - inhib_down_at[(owner, ln)] < INHIB_RESPAWN_SEC)
                out[ln] = "门牙塔(水晶已破)" if inhib_broken else "水晶"
        return out

    destroyed_enemy = {
        ln: [t for t in ("一塔", "二塔", "高地塔", "门牙塔") if t in fallen["enemyTeam"][ln]]
        for ln in lanes
        if fallen["enemyTeam"][ln]
    }
    destroyed_my = {
        ln: [t for t in ("一塔", "二塔", "高地塔", "门牙塔") if t in fallen["myTeam"][ln]]
        for ln in lanes
        if fallen["myTeam"][ln]
    }

    down_inhibs: list[dict[str, Any]] = []
    for (owner, ln), killed_at in sorted(inhib_down_at.items()):
        remain = int(round(INHIB_RESPAWN_SEC - (now - killed_at)))
        if 0 < remain <= INHIB_RESPAWN_SEC:
            down_inhibs.append({
                "ownerSide": owner,
                "ownerZh": "敌方" if owner == "enemyTeam" else "我方",
                "lane": ln,
                "respawnsInSec": remain,
                "respawnsInText": fmt_mmss(remain),
            })

    enemy_front = _frontline("enemyTeam")
    open_outer_lanes = [ln for ln in lanes if enemy_front.get(ln) == "一塔"]
    return {
        "enemyFrontline": enemy_front,
        "myFrontline": _frontline("myTeam"),
        "destroyedEnemyTurrets": destroyed_enemy,
        "destroyedMyTurrets": destroyed_my,
        "enemyOuterTurretsStanding": open_outer_lanes,
        "downInhibitors": down_inhibs,
    }


def objective_timers(game_time: Any, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """基于全量事件与当前赛季官方时间轴（meta_sync）在代码里算好小龙/远古龙/巢虫/先锋/男爵倒计时。"""
    try:
        now = float(game_time)
    except (TypeError, ValueError):
        return []
    rules = meta_sync.objective_rules()
    first_dragon = rules["firstDragonSec"]
    dragon_respawn_base = rules["dragonRespawnSec"]
    elder_respawn = rules["elderRespawnSec"]
    first_grubs = rules["firstVoidgrubsSec"]
    grubs_despawn = rules["voidgrubsDespawnSec"]
    first_herald = rules["firstHeraldSec"]
    herald_despawn = rules["heraldDespawnSec"]
    first_baron = rules["firstBaronSec"]
    baron_respawn = rules["baronRespawnSec"]

    obj_counts = summarize_live_objectives(events)
    timers: list[dict[str, Any]] = []

    def _add_timer(name: str, spawn_at: float, last_kill_at: float | None = None) -> None:
        remain = spawn_at - now
        item: dict[str, Any] = {
            "name": name,
            "spawnsInSec": max(0, int(round(remain))),
            "spawnsInText": fmt_mmss(remain) if remain > 0 else "已刷新/在场",
            "atGameTime": fmt_mmss(spawn_at) if remain > 0 else None,
        }
        if last_kill_at is not None:
            item["lastKilledSec"] = int(last_kill_at)
        timers.append(item)

    # 1) 小龙 / 远古巨龙（任一方满 4 龙或已杀过远古龙 → 下条按 360 秒刷远古巨龙）
    dragon_kills = [
        ev.get("timeSec") for ev in events
        if ev.get("type") == "DragonKill" and ev.get("timeSec") is not None
    ]
    is_elder = obj_counts["dragonSoulClaimed"]
    dragon_name = "远古巨龙" if is_elder else "小龙"
    dragon_respawn = elder_respawn if is_elder else dragon_respawn_base
    last_drake = max(dragon_kills) if dragon_kills else None
    _add_timer(dragon_name, (last_drake + dragon_respawn) if last_drake is not None else first_dragon, last_drake)

    # 2) 虚空巢虫（08:00 单波 3 只，不重生，14:45 退场）
    if now < grubs_despawn:
        horde_kills = [
            ev.get("timeSec") for ev in events
            if ev.get("type") == "HordeKill" and ev.get("timeSec") is not None
        ]
        if not horde_kills:
            _add_timer("虚空巢虫", first_grubs)

    # 3) 峡谷先锋（15:00 首刷，19:45 退场，单次；11:00 起进入预告视野）
    if max(660, first_herald - 240) <= now < herald_despawn:
        herald_kills = [
            ev.get("timeSec") for ev in events
            if ev.get("type") == "HeraldKill" and ev.get("timeSec") is not None
        ]
        if not herald_kills:
            _add_timer("峡谷先锋", first_herald)

    # 4) 纳什男爵（20:00 首刷，死后 6 分钟重生）
    baron_kills = [
        ev.get("timeSec") for ev in events
        if ev.get("type") == "BaronKill" and ev.get("timeSec") is not None
    ]
    last_baron = max(baron_kills) if baron_kills else None
    _add_timer("男爵", (last_baron + baron_respawn) if last_baron is not None else first_baron, last_baron)
    return timers


def _base_name(name: str | None) -> str:
    """riotId「名字#TAG」取名字部分，忽略大小写与空格，用于稳健匹配。"""
    return (name or "").split("#")[0].strip().lower()


def find_local_player(all_players: list, active_player: dict[str, Any]) -> dict[str, Any] | None:
    """在 allPlayers 里找到玩家本人。新旧版客户端字段格式不一致，多种方式匹配。"""
    active_names = {
        active_player.get("summonerName"),
        active_player.get("riotId"),
        active_player.get("riotIdGameName"),
    }
    active_names.discard(None)
    # 1) 精确匹配 riotId / summonerName / riotIdGameName
    for player in all_players:
        if (
            player.get("riotId") in active_names
            or player.get("summonerName") in active_names
            or player.get("riotIdGameName") in active_names
        ):
            return player
    # 2) 去掉 #TAG 后模糊匹配
    active_bases = {_base_name(name) for name in active_names if _base_name(name)}
    for player in all_players:
        bases = {
            _base_name(player.get("riotId")),
            _base_name(player.get("summonerName")),
            _base_name(player.get("riotIdGameName")),
        }
        if active_bases & bases:
            return player
    return None


def _refine_live_team_positions(players: list[dict[str, Any]]) -> None:
    """对 2999 实时队伍位置做惩戒/工资装二次补全与去重，防止非征召或接口缺省时漏认打野和辅助。"""
    taken_zh = {p.get("positionZh") for p in players if p.get("positionZh") in ("上单", "打野", "中单", "下路", "辅助")}
    for p in players:
        if p.get("positionZh") != "未知":
            continue
        sp = p.get("summonerSpells") or {}
        sp_vals = (sp.get("spell1"), sp.get("spell2"))
        has_smite = any(s and ("惩戒" in str(s) or "smite" in str(s).lower()) for s in sp_vals)
        if has_smite and "打野" not in taken_zh:
            p["position"] = "JUNGLE"
            p["positionZh"] = "打野"
            taken_zh.add("打野")
            continue
        has_sup_item = any(
            int(it.get("itemId") or 0) in SUPPORT_ITEM_IDS
            or any(sn in str(it.get("name") or "") for sn in SUPPORT_ITEM_NAMES)
            for it in (p.get("items") or [])
            if isinstance(it, dict)
        )
        if has_sup_item and "辅助" not in taken_zh:
            p["position"] = "UTILITY"
            p["positionZh"] = "辅助"
            taken_zh.add("辅助")


def normalize_live_game(raw: dict[str, Any]) -> dict[str, Any]:
    game_data = raw.get("gameData") or {}
    all_players = raw.get("allPlayers") or []
    active_player = raw.get("activePlayer") or {}
    local_player = find_local_player(all_players, active_player)
    my_side = (local_player or {}).get("team")  # "ORDER" / "CHAOS" / None

    def relation(side_code: str) -> str:
        if my_side not in ("ORDER", "CHAOS"):
            return "unknown"
        return "myTeam" if side_code == my_side else "enemyTeam"

    label_map, side_map = _build_live_player_lookup(all_players, my_side)
    blue = [normalize_live_player(player) for player in all_players if player.get("team") == "ORDER"]
    red = [normalize_live_player(player) for player in all_players if player.get("team") == "CHAOS"]
    _refine_live_team_positions(blue)
    _refine_live_team_positions(red)
    raw_events = ((raw.get("events") or {}).get("Events")) or []
    all_events = [normalize_live_event(event, label_map, side_map, my_side) for event in raw_events]
    game_time = game_data.get("gameTime")
    raw_terrain = str(game_data.get("mapTerrain") or "Default")

    local_normalized = normalize_live_player(local_player or {}, active_player)
    local_normalized["side"] = {"ORDER": "blue", "CHAOS": "red"}.get(my_side)
    my_team_list = blue if my_side == "ORDER" else (red if my_side == "CHAOS" else [])
    matched_me = next(
        (p for p in my_team_list if p.get("championName") and p.get("championName") == local_normalized.get("championName")),
        None,
    )
    if matched_me and local_normalized.get("positionZh") == "未知" and matched_me.get("positionZh") != "未知":
        local_normalized["position"] = matched_me.get("position")
        local_normalized["positionZh"] = matched_me.get("positionZh")
    return {
        "gameTimeSec": game_time,
        "gameTimeText": fmt_mmss(game_time),
        "map": game_data.get("mapName"),
        "mapTerrain": TERRAIN_ZH.get(raw_terrain, raw_terrain),
        "gameMode": game_data.get("gameMode"),
        "localPlayer": local_normalized,
        "teams": [
            {"side": "blue", "relation": relation("ORDER"), "players": blue},
            {"side": "red", "relation": relation("CHAOS"), "players": red},
        ],
        "objectives": {
            "dragon": None,
            "baron": None,
            "herald": None,
            "turrets": [],
        },
        "objectivesSummary": summarize_live_objectives(all_events),
        "laneStructures": summarize_lane_structures(game_time, all_events),
        "objectiveTimers": objective_timers(game_time, all_events),
        "events": all_events[-30:],
    }


def get_live_game_state() -> dict[str, Any]:
    ctx = get_client_context()
    ok_phase, raw_phase, _ = lcu_get("/lol-gameflow/v1/gameflow-phase")
    phase_guess = stable_phase(raw_phase) if ok_phase else "unknown"
    # 客户端在跑且处于对局/加载阶段时做 2 次检查防瞬断；客户端未开或在大厅时单次快速探测
    in_active_flow = bool(ctx.get("running")) and phase_guess in ("in_game", "loading", "unknown")
    ok, data, error = live_get(
        "/liveclientdata/allgamedata",
        timeout=1.2 if in_active_flow else 0.4,
        retries=2 if in_active_flow else 1,
    )
    state = empty_state(phase_guess, live_ok=ok)
    if ok and isinstance(data, dict):
        state["phase"] = "in_game"
        state["source"]["client"] = "mixed"
        state["liveGame"] = normalize_live_game(data)
    else:
        state["unavailableReason"] = error or "live_client_data_api_unavailable"
    return state


def _most_fed(players: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not players:
        return None
    best = max(
        players,
        key=lambda p: (
            int(((p.get("economy") or {}).get("itemsGold")) or 0),
            int(((p.get("score") or {}).get("kills")) or 0),
            int(p.get("level") or 0),
        ),
    )
    sc = best.get("score") or {}
    return {
        "championName": best.get("championName"),
        "positionZh": best.get("positionZh"),
        "level": best.get("level"),
        "kda": f"{sc.get('kills', 0)}/{sc.get('deaths', 0)}/{sc.get('assists', 0)}",
        "itemsGold": (best.get("economy") or {}).get("itemsGold", 0),
    }


POS_TO_LANE_ZH = {
    "上单": "上路",
    "中单": "中路",
    "下路": "下路",
    "辅助": "下路",
}


def build_tactical_guidance(
    *,
    game_time_sec: Any,
    local_player: dict[str, Any],
    my_players: list[dict[str, Any]],
    enemy_players: list[dict[str, Any]],
    alive_count: dict[str, int],
    objective_timers_list: list[dict[str, Any]],
    lane_structures: dict[str, Any],
    economy_summary: dict[str, Any],
    objectives_summary: dict[str, Any] | None = None,
    recent_events: list[dict[str, Any]] | None = None,
) -> list[str]:
    """在 Python 侧结合【团队经济差 + 玩家分路角色 + 敌方大爹是否存活 + 龙魂压力】算死当下行动指令，
    彻底杜绝逆风局盲目叫玩家去小龙坑埋伏送头、或对打野/辅助喊『推完眼前兵线回城』的蠢话。"""
    try:
        gtime = float(game_time_sec or 0)
    except (TypeError, ValueError):
        gtime = 0.0

    tips: list[str] = []
    me_dead = bool(local_player.get("isDead"))
    me_respawn = int(local_player.get("respawnTimerSec") or 0)
    cur_gold = int(((local_player.get("economy") or {}).get("currentGold")) or 0)
    my_level = int(local_player.get("level") or 0)
    hp_pct = ((local_player.get("health") or {}).get("pct"))
    res_obj = local_player.get("resource") or {}
    mana_pct = res_obj.get("pct") if res_obj.get("type") == "MANA" else None
    my_pos = local_player.get("positionZh") or "未知"
    is_jungler = my_pos == "打野"
    is_support = my_pos == "辅助"
    my_alive = int(alive_count.get("myTeam") or 0)
    enemy_alive = int(alive_count.get("enemyTeam") or 0)

    team_gold_diff = int((economy_summary or {}).get("teamItemsGoldDiff") or 0)
    fed = (economy_summary or {}).get("mostFedEnemy") or {}
    fed_name = fed.get("championName")
    fed_level = int(fed.get("level") or 0)
    fed_alive = bool(
        fed_name and any((not p.get("isDead")) and p.get("championName") == fed_name for p in enemy_players)
    )
    enemy_dragons = int((objectives_summary or {}).get("enemyDragons") or 0)
    soul_claimed = bool((objectives_summary or {}).get("dragonSoulClaimed"))

    is_heavy_deficit = (team_gold_diff <= -3500) or (fed_level - my_level >= 3 and team_gold_diff <= -1800)
    is_deficit = is_heavy_deficit or (team_gold_diff <= -2300) or (fed_level - my_level >= 2 and team_gold_diff <= -1200)

    if is_jungler:
        recall_prep = "刷完手头这组安全野怪立刻回城补装"
        safe_farm_dest = "刷自家有外塔保护的半区野怪并反蹲，严禁进黑河道"
    elif is_support:
        recall_prep = "退到安全位置立刻回城补装买真眼"
        safe_farm_dest = "跟紧我方主力做好野区入口防守真眼，严禁单人去河道探草"
    else:
        recall_prep = "清完眼前安全兵线立刻回城补装"
        safe_farm_dest = "在己方安全塔前收线发育，没敌方主力视野绝不过河"

    recent_fight = any(
        ev.get("type") in ("ChampionKill", "DragonKill", "BaronKill", "HeraldKill")
        and isinstance(ev.get("timeSec"), (int, float))
        and (gtime - float(ev["timeSec"]) <= 10.0)
        for ev in (recent_events or [])
    )

    enemy_front = (lane_structures or {}).get("enemyFrontline") or {}
    open_outers = (lane_structures or {}).get("enemyOuterTurretsStanding") or []
    down_inhibs = (lane_structures or {}).get("downInhibitors") or []

    enemy_dead_list = [p for p in enemy_players if p.get("isDead")]
    enemy_jg_dead = next(
        (p for p in enemy_dead_list if p.get("positionZh") == "打野" and int(p.get("respawnTimerSec") or 0) >= 16),
        None,
    )
    soon_reviving_enemies = [
        p for p in enemy_dead_list if 1 <= int(p.get("respawnTimerSec") or 0) <= 10
    ]
    active_objs = [t["name"] for t in (objective_timers_list or []) if t.get("spawnsInSec") == 0]
    upcoming_objs = [
        t for t in (objective_timers_list or [])
        if isinstance(t.get("spawnsInSec"), (int, float)) and 25 <= t["spawnsInSec"] <= 85
    ]

    # 1) 玩家灰屏期：锁定连贯出装路线 + 结合顺逆风给安全的出门去向
    if me_dead:
        bplan = local_player.get("buildPlan") or ""
        buy_tip = "按连贯出装计划补散件/成装" if bplan else (
            f"针对敌方最肥{fed_name}补防装" if fed_name else "把现金换成装备"
        )
        if upcoming_objs:
            u = upcoming_objs[0]
            must_fight = u["name"] in ("远古巨龙", "男爵") or (u["name"] == "小龙" and enemy_dragons >= 3)
            if is_deficit and not must_fight:
                dest = f"我方装备落后({team_gold_diff:+d}金)且非龙魂点，复活后放掉{u['name']}，{safe_farm_dest}"
            elif is_deficit:
                dest = f"复活后等队友齐了隔墙做{u['name']}入口视野，严禁单人脸探河道"
            else:
                dest = f"复活后靠向{u['name']}（{int(u['spawnsInSec'])}秒后刷）占河道视野"
        elif open_outers and not is_deficit:
            if is_jungler:
                dest = f"复活后刷向{open_outers[0]}半区野怪并找机会联动推{open_outers[0]}一塔"
            elif is_support:
                dest = f"复活后带真眼靠向{open_outers[0]}配合队友磨一塔"
            else:
                dest = f"复活后去{open_outers[0]}推线磨一塔镀层/血量"
        else:
            dest = f"复活后{safe_farm_dest}"
        tips.append(f"灰屏整备（{me_respawn}秒复活，现金{cur_gold}金）：商店{buy_tip}，{dest}")
        return tips

    # 2) 防恋战警报：敌方多人 10 秒内即将集体复活，玩家残血或揣着巨款
    if not recent_fight and len(soon_reviving_enemies) >= 2 and (
        (isinstance(hp_pct, int) and hp_pct < 60) or cur_gold >= 1400
    ):
        tips.append(
            f"止损撤退：敌方{len(soon_reviving_enemies)}人将在10秒内复活且带家园卫士，切勿深追恋战，立刻后撤回城补装（现金{cur_gold}金）"
        )

    # 3) 多打少 / 敌方打野阵亡：顺风直接动资源拔塔，大逆风且敌方大爹存活时严禁盲目开坑送团灭
    if my_alive - enemy_alive >= 2 or enemy_jg_dead:
        reason = (
            f"敌方打野{enemy_jg_dead.get('championName')}阵亡({enemy_jg_dead.get('respawnTimerSec')}秒复活)"
            if enemy_jg_dead
            else f"场上人数优势({my_alive}打{enemy_alive})"
        )
        if is_heavy_deficit and fed_alive and (my_alive - enemy_alive) < 2:
            tips.append(
                f"谨慎换资源：{reason}，但我方落后({team_gold_diff:+d}金)且敌方最肥{fed_name}存活，只收安全野区与外线，未见{fed_name}前别硬打坑内龙"
            )
        elif active_objs:
            guard_note = f"（留控制防仍存活的{fed_name}进场）" if (is_deficit and fed_alive) else ""
            tips.append(f"进攻窗口：{reason}，{' / '.join(active_objs)}已在场，优先拿资源或拔最近外塔{guard_note}")
        elif open_outers:
            tips.append(f"推进窗口：{reason}，优先抱团拔敌方{open_outers[0]}一塔吃赏金，拿完即撤")
        else:
            tips.append(f"推进窗口：{reason}，把兵线推过河道反敌方半区野怪并压外塔血量")

    # 4) 少打多避战拦阻
    elif enemy_alive - my_alive >= 2 and len(enemy_players) >= 3:
        tips.append(f"避战警告：我方场上少人({my_alive}打{enemy_alive})，严禁接团或进无视野河道，退守安全塔下止损等队友复活")

    # 5) 关键资源刷新前 25~85 秒调度（区分顺逆风、是否决胜资源、打野/辅助/线上职责）
    if upcoming_objs:
        u = upcoming_objs[0]
        rem = int(u["spawnsInSec"])
        must_contest = u["name"] in ("远古巨龙", "男爵") or (u["name"] == "小龙" and enemy_dragons >= 3) or soul_claimed
        need_recall = (
            cur_gold >= 1500
            or (isinstance(hp_pct, int) and hp_pct < 48)
            or (isinstance(mana_pct, int) and mana_pct < 25)
        )
        if is_deficit and not must_contest:
            exchange_act = "去另一侧刷野或换资源发育" if is_jungler else ("做好自家野区防守真眼保C位发育" if is_support else "在另一侧收安全兵线换经济")
            tips.append(
                f"逆风放龙换发育：{u['name']}还有{rem}秒刷新，我方装备落后({team_gold_diff:+d}金)且非敌方龙魂点，严禁去河道埋伏硬接，果断放掉{exchange_act}"
            )
        elif is_deficit and must_contest:
            if need_recall and rem >= 45 and not recent_fight:
                tips.append(f"决胜团整备：{u['name']}还有{rem}秒刷新，{recall_prep}，出门抱团隔墙做视野切忌单人探草")
            else:
                tips.append(
                    f"决胜资源防守：{u['name']}还有{rem}秒刷新，抱团隔墙点视野，留关键控制盯防敌方{fed_name or '核心输出'}，严禁落单先手白给"
                )
        else:
            if need_recall and rem >= 42 and not recent_fight:
                tips.append(f"战前整备：{u['name']}还有{rem}秒刷新，当前现金{cur_gold}金/状态不满，{recall_prep}再提前占河道视野")
            elif is_jungler:
                tips.append(f"资源控图：{u['name']}还有{rem}秒刷新，刷干净同侧野区留好惩戒，联动中辅占河道入口视野")
            elif is_support:
                tips.append(f"视野布控：{u['name']}还有{rem}秒刷新，带真眼配合打野利用精灵之光点亮河道草丛")
            else:
                tips.append(f"资源准备：{u['name']}还有{rem}秒刷新，先把本路兵线推过河道拿线权，再向河道靠拢")

    # 6) 脱战状态下血蓝见底或高额现金滞留（交战中绝不瞎喊回城）
    if not tips and not recent_fight:
        if isinstance(hp_pct, int) and hp_pct <= 25:
            tips.append(f"残血补给：当前血量仅{hp_pct}%，拉出危险区回城补满状态防被收割")
        elif isinstance(mana_pct, int) and mana_pct <= 14:
            tips.append(f"空蓝补给：当前蓝量仅{mana_pct}%，脱离交战区回城补蓝")
        elif cur_gold >= 2100:
            tips.append(f"巨款换装：兜里已攒{cur_gold}金现金，{recall_prep}")

    # 7) 中期破塔转线、逆风止损与水晶超级兵运营（8 分钟后提供明确去向）
    if gtime >= 480 and len(tips) < 2:
        enemy_down_inhibs = [d["lane"] for d in down_inhibs if d.get("ownerSide") == "enemyTeam"]
        my_down_inhibs = [d["lane"] for d in down_inhibs if d.get("ownerSide") == "myTeam"]
        my_lane = POS_TO_LANE_ZH.get(my_pos)
        if enemy_down_inhibs:
            tips.append(
                f"兵线运营：敌方{'/'.join(enemy_down_inhibs)}水晶已破有超级兵压力，别在该路硬越门牙，转控大龙/小龙或推其余分路外塔"
            )
        elif my_down_inhibs:
            tips.append(f"防守止损：我方{'/'.join(my_down_inhibs)}水晶已破，先清理高地超级兵再抱团守野区入口视野，切勿分散单走")
        elif is_deficit:
            if is_jungler:
                tips.append(
                    f"逆风打野运营：团队装备落后({team_gold_diff:+d}金)，收缩刷自家有塔保护半区野怪，留控制技能反蹲敌方越塔抓机会拿终结赏金"
                )
            elif is_support:
                tips.append(
                    f"逆风视野保护：团队装备落后({team_gold_diff:+d}金)，真眼封住自家野区入口防绕后，团战留控制盯死敌方{fed_name or '突进核心'}"
                )
            else:
                tips.append(
                    f"逆风收线发育：团队装备落后({team_gold_diff:+d}金)，把兵线控在己方安全塔前发育，敌方{fed_name or '主力'}没露头绝不单带过河"
                )
        elif my_lane and enemy_front.get(my_lane) != "一塔" and open_outers:
            tips.append(
                f"转线换塔：你原本所在{my_lane}敌方一塔已拔，避免单线过河深带被抓，优先转去敌方{open_outers[0]}推一塔解放地图"
            )

    return tips[:3]


def get_live_game_summary() -> dict[str, Any]:
    state = get_live_game_state()
    live_game = state.get("liveGame")
    if not live_game:
        return state

    local_player = live_game["localPlayer"]
    teams = []
    my_players: list[dict[str, Any]] = []
    enemy_players: list[dict[str, Any]] = []
    for team in live_game.get("teams") or []:
        rel = team.get("relation")
        raw_players = team.get("players") or []
        if rel == "myTeam":
            my_players = raw_players
        elif rel == "enemyTeam":
            enemy_players = raw_players
        teams.append(
            {
                "side": team.get("side"),
                "relation": rel,  # myTeam=我方 / enemyTeam=敌方
                "players": [
                    {
                        "championName": player.get("championName"),
                        "level": player.get("level"),
                        "position": player.get("position"),
                        "positionZh": player.get("positionZh"),
                        "isDead": player.get("isDead"),
                        "respawnTimerSec": player.get("respawnTimerSec"),
                        "score": player.get("score"),
                        "itemsGold": (player.get("economy") or {}).get("itemsGold", 0),
                        "items": [
                            {"itemId": it.get("itemId"), "name": it.get("name"), "slot": it.get("slot")}
                            for it in (player.get("items") or [])
                        ],
                        "summonerSpells": player.get("summonerSpells"),
                    }
                    for player in raw_players
                ],
            }
        )

    my_items_gold = sum(int(((p.get("economy") or {}).get("itemsGold")) or 0) for p in my_players)
    enemy_items_gold = sum(int(((p.get("economy") or {}).get("itemsGold")) or 0) for p in enemy_players)
    alive_count = {
        "myTeam": sum(1 for p in my_players if not p.get("isDead")),
        "enemyTeam": sum(1 for p in enemy_players if not p.get("isDead")),
    }
    economy_summary = {
        "myTeamItemsGold": my_items_gold,
        "enemyTeamItemsGold": enemy_items_gold,
        "teamItemsGoldDiff": my_items_gold - enemy_items_gold,
        "mostFedEnemy": _most_fed(enemy_players),
        "mostFedAlly": _most_fed(my_players),
    }

    local_summary: dict[str, Any] = {
        "championName": local_player.get("championName"),
        "side": local_player.get("side"),
        "level": local_player.get("level"),
        "position": local_player.get("position"),
        "positionZh": local_player.get("positionZh"),
        "isDead": local_player.get("isDead"),
        "respawnTimerSec": local_player.get("respawnTimerSec"),
        "score": local_player.get("score"),
        "economy": local_player.get("economy"),
        "items": [
            {"itemId": it.get("itemId"), "name": it.get("name"), "slot": it.get("slot")}
            for it in (local_player.get("items") or [])
        ],
        "summonerSpells": local_player.get("summonerSpells"),
    }
    for opt_key in ("health", "resource", "abilities", "visionGear", "combatStats", "activeRunes"):
        if local_player.get(opt_key):
            local_summary[opt_key] = local_player[opt_key]

    my_pos_zh = local_player.get("positionZh")
    if my_pos_zh and my_pos_zh != "未知":
        lane_opp = next((p for p in enemy_players if p.get("positionZh") == my_pos_zh), None)
        if lane_opp:
            my_lv = int(local_player.get("level") or 0)
            opp_lv = int(lane_opp.get("level") or 0)
            my_ig = int(((local_player.get("economy") or {}).get("itemsGold")) or 0)
            opp_ig = int(((lane_opp.get("economy") or {}).get("itemsGold")) or 0)
            local_summary["laneMatchup"] = {
                "opponent": lane_opp.get("championName"),
                "levelDiff": my_lv - opp_lv,
                "itemsGoldDiff": my_ig - opp_ig,
                "opponentIsDead": bool(lane_opp.get("isDead")),
                "opponentRespawnSec": int(lane_opp.get("respawnTimerSec") or 0),
                "opponentItems": [
                    it.get("name") for it in (lane_opp.get("items") or [])
                    if it.get("slot") != 6 and it.get("name")
                ],
            }

    build_plan = meta_sync.plan_coherent_build(
        local_summary.get("championName"),
        local_summary.get("positionZh"),
        local_player.get("items") or [],
        enemy_players,
    )
    if build_plan:
        local_summary["buildPlan"] = build_plan

    lane_structures = live_game.get("laneStructures") or {}
    obj_timers = live_game.get("objectiveTimers") or []
    recent_events = live_game.get("events", [])[-10:]
    tactical_action = build_tactical_guidance(
        game_time_sec=live_game.get("gameTimeSec"),
        local_player=local_summary,
        my_players=my_players,
        enemy_players=enemy_players,
        alive_count=alive_count,
        objective_timers_list=obj_timers,
        lane_structures=lane_structures,
        economy_summary=economy_summary,
        objectives_summary=live_game.get("objectivesSummary"),
        recent_events=recent_events,
    )

    out_live: dict[str, Any] = {
        "gameTimeSec": live_game.get("gameTimeSec"),
        "gameTimeText": live_game.get("gameTimeText"),
        "aliveCount": alive_count,
        "economySummary": economy_summary,
        "objectivesSummary": live_game.get("objectivesSummary"),
        "laneStructures": lane_structures,
        "objectiveTimers": obj_timers,
        "tacticalAction": tactical_action,
        "gameMode": live_game.get("gameMode"),
        "map": live_game.get("map"),
        "mapTerrain": live_game.get("mapTerrain"),
        "localPlayer": local_summary,
        "teams": teams,
        "recentEvents": recent_events,
    }
    out = {
        "schemaVersion": state["schemaVersion"],
        "collectedAt": state["collectedAt"],
        "phase": state["phase"],
        "availability": state["availability"],
        "liveGame": out_live,
    }
    patch_hits = meta_sync.match_patch_notes_for_state(out)
    if patch_hits:
        out_live["activePatchChanges"] = patch_hits
    return out


def _find_match_participant(raw: dict[str, Any], my_puuid: str | None, my_summoner_id: int | None) -> dict[str, Any]:
    participants = raw.get("participants") or []
    if not participants:
        return {}
    if len(participants) == 1:
        return participants[0]
    identities = raw.get("participantIdentities") or []
    target_pid = None
    for ident in identities:
        player = ident.get("player") or {}
        if my_puuid and player.get("puuid") == my_puuid:
            target_pid = ident.get("participantId")
            break
        if my_summoner_id and player.get("summonerId") == my_summoner_id:
            target_pid = ident.get("participantId")
            break
    if target_pid is not None:
        for p in participants:
            if p.get("participantId") == target_pid:
                return p
    if my_puuid:
        for p in participants:
            if p.get("puuid") == my_puuid:
                return p
    return participants[0]


def _is_remake_match(duration: Any, stats: dict[str, Any]) -> bool:
    """判定是否为开局挂机/少人重开局：
    1) 客户端明确标记 gameEndedInEarlySurrender=True（注意：敌方重开时本方 stats.win 常为 True，必须优先判重开）；
    2) 或对局时长不足 300 秒（5 分钟内结束的异常短局）。
    """
    if bool(stats.get("gameEndedInEarlySurrender")):
        return True
    return isinstance(duration, (int, float)) and duration < 300


def normalize_match(raw: dict[str, Any], local_participant: dict[str, Any] | None = None) -> dict[str, Any]:
    participant = local_participant or ((raw.get("participants") or [{}])[0])
    stats = participant.get("stats") or {}
    win = stats.get("win")
    duration = raw.get("gameDuration")
    items = [stats.get(f"item{i}") for i in range(7)]
    perks = [stats.get(f"perk{i}") for i in range(6)]
    cid = participant.get("championId")
    if _is_remake_match(duration, stats):
        res = "remake"
    else:
        res = "win" if win is True else "loss" if win is False else "unknown"
    return {
        "gameId": int(raw.get("gameId") or 0),
        "queueId": raw.get("queueId"),
        "gameMode": raw.get("gameMode"),
        "gameDurationSec": duration,
        "durationText": fmt_mmss(duration),
        "championId": cid,
        "championName": _champ_zh(cid),
        "result": res,
        "score": {
            "kills": stats.get("kills"),
            "deaths": stats.get("deaths"),
            "assists": stats.get("assists"),
            "creepScore": (stats.get("totalMinionsKilled") or 0) + (stats.get("neutralMinionsKilled") or 0),
            "visionScore": stats.get("visionScore"),
        },
        "economy": {
            "goldEarned": stats.get("goldEarned"),
            "goldSpent": stats.get("goldSpent"),
        },
        "damage": {
            "toChampions": stats.get("totalDamageDealtToChampions"),
            "taken": stats.get("totalDamageTaken"),
            "toObjectives": stats.get("damageDealtToObjectives"),
            "toTurrets": stats.get("damageDealtToTurrets"),
        },
        "items": [int(item) for item in items if item],
        "itemsZh": _items_zh(stats),
        "spells": [spell for spell in [participant.get("spell1Id"), participant.get("spell2Id")] if spell],
        "spellsZh": [s for s in (dragon.spell_name(participant.get("spell1Id")), dragon.spell_name(participant.get("spell2Id"))) if s],
        "perks": {
            "primaryStyle": stats.get("perkPrimaryStyle"),
            "subStyle": stats.get("perkSubStyle"),
            "selected": [int(perk) for perk in perks if perk],
        },
    }


def get_recent_match(limit: int = 5) -> dict[str, Any]:
    ok_phase, raw_phase, _ = lcu_get("/lol-gameflow/v1/gameflow-phase")
    state = empty_state(stable_phase(raw_phase) if ok_phase else "unknown")
    ok_me, me, _ = lcu_get("/lol-summoner/v1/current-summoner")
    my_puuid = me.get("puuid") if (ok_me and isinstance(me, dict)) else None
    my_sum_id = int(me.get("summonerId") or 0) if (ok_me and isinstance(me, dict)) else None
    ok, data, error = lcu_get("/lol-match-history/v1/products/lol/current-summoner/matches")
    if not ok or not isinstance(data, dict):
        state["unavailableReason"] = error or "match_history_unavailable"
        return state
    games = (((data.get("games") or {}).get("games")) or [])[: max(1, min(limit, 20))]
    state["recentMatches"] = [
        normalize_match(game, _find_match_participant(game, my_puuid, my_sum_id))
        for game in games
    ]
    return state


# ---------- 赛后报告 ----------

def _position_of(p: dict[str, Any]) -> str:
    """单人分路兜底：带工资装或 DUO_SUPPORT 认辅助；带惩戒认打野；否则看 timeline.lane。"""
    st = p.get("stats") or {}
    tl = p.get("timeline") or {}
    for key in ("teamPosition", "individualPosition", "assignedPosition"):
        raw_pos = str(p.get(key) or st.get(key) or "").upper()
        if raw_pos in CANONICAL_POS_MAP:
            return CANONICAL_POS_MAP[raw_pos]
    if any(int(st.get(f"item{i}") or 0) in SUPPORT_ITEM_IDS for i in range(7)):
        return "UTILITY"
    if SMITE_SPELL_ID in (p.get("spell1Id"), p.get("spell2Id")):
        return "JUNGLE"
    role = str(tl.get("role") or "").upper()
    lane = str(tl.get("lane") or "").upper()
    if role == "DUO_SUPPORT":
        return "UTILITY"
    if lane in CANONICAL_POS_MAP:
        return CANONICAL_POS_MAP[lane]
    return ""


def _resolve_match_team_positions(team_parts: list[dict[str, Any]]) -> dict[int, str]:
    """整队 5 人位置联合消歧：
    解决 LCU 赛后战绩把游走频繁的无惩戒上单/中单（如潘森）误标 timeline.lane=JUNGLE，
    以及把下路双人组里的辅助（牛头/芮尔）统统标为 BOTTOM（下路）导致对位错乱的问题。"""
    if not team_parts:
        return {}
    if len(team_parts) < 5:
        return {int(p.get("participantId") or i): _position_of(p) for i, p in enumerate(team_parts)}

    assigned: dict[int, str] = {}
    used_roles: set[str] = set()

    def _pid(p: dict[str, Any], idx: int) -> int:
        return int(p.get("participantId") or (idx + 1))

    def _total_cs(p: dict[str, Any]) -> int:
        ps = p.get("stats") or {}
        return int(ps.get("totalMinionsKilled") or 0) + int(ps.get("neutralMinionsKilled") or 0)

    # 0) 若客户端直接带了唯一明确的 teamPosition，优先采纳
    for idx, p in enumerate(team_parts):
        st = p.get("stats") or {}
        for key in ("teamPosition", "individualPosition"):
            rp = CANONICAL_POS_MAP.get(str(p.get(key) or st.get(key) or "").upper())
            if rp and rp not in used_roles:
                assigned[_pid(p, idx)] = rp
                used_roles.add(rp)
                break

    # 1) 打野（JUNGLE）：优先认召唤师技能带惩戒的人（若多人带惩戒按野怪击杀数最高者定）
    if "JUNGLE" not in used_roles:
        smite_cands = [
            (idx, p) for idx, p in enumerate(team_parts)
            if _pid(p, idx) not in assigned and SMITE_SPELL_ID in (p.get("spell1Id"), p.get("spell2Id"))
        ]
        if smite_cands:
            j_idx, j_p = max(smite_cands, key=lambda ip: int(((ip[1].get("stats") or {}).get("neutralMinionsKilled")) or 0))
            assigned[_pid(j_p, j_idx)] = "JUNGLE"
            used_roles.add("JUNGLE")

    # 2) 辅助（UTILITY）：优先认背包有辅助装，其次认 timeline.role == DUO_SUPPORT
    if "UTILITY" not in used_roles:
        sup_cands = []
        for idx, p in enumerate(team_parts):
            pid_val = _pid(p, idx)
            if pid_val in assigned:
                continue
            ps = p.get("stats") or {}
            tl = p.get("timeline") or {}
            has_sup_item = any(int(ps.get(f"item{i}") or 0) in SUPPORT_ITEM_IDS for i in range(7))
            is_duo_sup = str(tl.get("role") or "").upper() == "DUO_SUPPORT"
            if has_sup_item or is_duo_sup:
                sup_cands.append((1 if has_sup_item else 0, -_total_cs(p), idx, p))
        if sup_cands:
            sup_cands.sort(reverse=True)
            _, _, s_idx, s_p = sup_cands[0]
            assigned[_pid(s_p, s_idx)] = "UTILITY"
            used_roles.add("UTILITY")

    # 3) 上 / 中 / 下（TOP / MIDDLE / BOTTOM）：按 timeline.lane 归位（无惩戒但被标成 JUNGLE 的游走线暂留空待补齐缺口）
    lane_buckets: dict[str, list[tuple[int, dict[str, Any]]]] = {"TOP": [], "MIDDLE": [], "BOTTOM": []}
    for idx, p in enumerate(team_parts):
        pid_val = _pid(p, idx)
        if pid_val in assigned:
            continue
        raw_ln = CANONICAL_POS_MAP.get(str(((p.get("timeline") or {}).get("lane")) or "").upper(), "")
        if raw_ln in lane_buckets:
            lane_buckets[raw_ln].append((idx, p))

    # 若下路桶同时剩 2 人且辅助尚未选出，补刀低者归辅助、补刀高者归下路
    if "UTILITY" not in used_roles and len(lane_buckets["BOTTOM"]) >= 2:
        bot_sorted = sorted(lane_buckets["BOTTOM"], key=lambda ip: _total_cs(ip[1]))
        s_idx, s_p = bot_sorted[0]
        assigned[_pid(s_p, s_idx)] = "UTILITY"
        used_roles.add("UTILITY")
        lane_buckets["BOTTOM"] = bot_sorted[1:]

    for ln_role in ("TOP", "MIDDLE", "BOTTOM"):
        if ln_role in used_roles or not lane_buckets[ln_role]:
            continue
        best_idx, best_p = max(lane_buckets[ln_role], key=lambda ip: _total_cs(ip[1]))
        assigned[_pid(best_p, best_idx)] = ln_role
        used_roles.add(ln_role)

    # 4) 补齐整队缺失的标准五路位置（例如游走潘森被标成 JUNGLE 后，自动归入本队唯一空缺的 TOP 上单）
    remaining_players = [(idx, p) for idx, p in enumerate(team_parts) if _pid(p, idx) not in assigned]
    missing_roles = [r for r in ("TOP", "MIDDLE", "BOTTOM", "JUNGLE", "UTILITY") if r not in used_roles]
    if remaining_players and missing_roles:
        # 若缺辅助，优先把剩余里补刀最少者填进辅助；若缺打野，把野怪最多者填进打野
        if "UTILITY" in missing_roles and len(remaining_players) > 1:
            s_idx, s_p = min(remaining_players, key=lambda ip: _total_cs(ip[1]))
            assigned[_pid(s_p, s_idx)] = "UTILITY"
            used_roles.add("UTILITY")
            missing_roles.remove("UTILITY")
            remaining_players = [(i, x) for i, x in remaining_players if _pid(x, i) != _pid(s_p, s_idx)]
        if "JUNGLE" in missing_roles and len(remaining_players) > 1:
            j_idx, j_p = max(remaining_players, key=lambda ip: int(((ip[1].get("stats") or {}).get("neutralMinionsKilled")) or 0))
            assigned[_pid(j_p, j_idx)] = "JUNGLE"
            used_roles.add("JUNGLE")
            missing_roles.remove("JUNGLE")
            remaining_players = [(i, x) for i, x in remaining_players if _pid(x, i) != _pid(j_p, j_idx)]
        for (idx, p), role in zip(remaining_players, missing_roles):
            assigned[_pid(p, idx)] = role

    return assigned


MONSTER_ZH = {"DRAGON": "小龙", "BARON_NASHOR": "男爵", "RIFTHERALD": "峡谷先锋",
              "HORDE": "虚空巢虫", "ATAKHAN": "阿塔汗"}


def get_last_game_report() -> dict[str, Any]:
    """上一局赛后报告：输赢、玩家核心数据、10 人出装、资源归属、经济差、阵亡时间点。
    数据来自客户端战绩详情 + 时间线（打完后客户端写入战绩通常要几十秒）。"""
    ok_phase, raw_phase, _ = lcu_get("/lol-gameflow/v1/gameflow-phase")
    state = empty_state(stable_phase(raw_phase) if ok_phase else "unknown")
    ok, me, error = lcu_get("/lol-summoner/v1/current-summoner")
    if not ok or not isinstance(me, dict):
        state["unavailableReason"] = error or "summoner_unavailable"
        return state
    puuid = me.get("puuid")
    ok, hist, error = lcu_get(f"/lol-match-history/v1/products/lol/{puuid}/matches?begIndex=0&endIndex=0")
    games = (((hist or {}).get("games") or {}).get("games") or []) if ok else []
    if not games:
        state["unavailableReason"] = error or "no_recent_game"
        return state
    game_id = games[0].get("gameId")
    ok, d, error = lcu_get(f"/lol-match-history/v1/games/{game_id}")
    if not ok or not isinstance(d, dict):
        state["unavailableReason"] = error or "game_detail_unavailable"
        return state

    pid = next((x["participantId"] for x in d.get("participantIdentities") or []
                if (x.get("player") or {}).get("puuid") == puuid), None)
    parts = {p["participantId"]: p for p in d.get("participants") or []}
    if pid not in parts:
        state["unavailableReason"] = "local_player_not_found"
        return state
    mine = parts[pid]
    team = mine.get("teamId")
    s = mine.get("stats") or {}
    mates = [p for p in parts.values() if p.get("teamId") == team]
    foes = [p for p in parts.values() if p.get("teamId") != team]
    pos_by_pid = {
        **_resolve_match_team_positions(mates),
        **_resolve_match_team_positions(foes),
    }
    lane = pos_by_pid.get(pid) or _position_of(mine)
    team_kills = sum((p.get("stats") or {}).get("kills", 0) for p in mates)
    enemy_kills = sum((p.get("stats") or {}).get("kills", 0) for p in foes)
    team_dmg = sum((p.get("stats") or {}).get("totalDamageDealtToChampions", 0) for p in mates) or 1
    minutes = max((d.get("gameDuration") or 0) / 60, 1)
    end_ms = (d.get("gameCreation") or 0) + (d.get("gameDuration") or 0) * 1000

    def player_row(p: dict[str, Any]) -> dict[str, Any]:
        ps = p.get("stats") or {}
        p_lane = pos_by_pid.get(int(p.get("participantId") or 0)) or _position_of(p)
        return {
            "champion": _champ_zh(p.get("championId")),
            "position": POSITION_ZH.get(p_lane, "未知"),
            "kda": f'{ps.get("kills", 0)}/{ps.get("deaths", 0)}/{ps.get("assists", 0)}',
            "damageToChampions": ps.get("totalDamageDealtToChampions"),
            "damageTaken": ps.get("totalDamageTaken"),
            "gold": ps.get("goldEarned"),
            "cs": (ps.get("totalMinionsKilled") or 0) + (ps.get("neutralMinionsKilled") or 0),
            "level": ps.get("champLevel"),
            "visionScore": ps.get("visionScore"),
            "ccTimeSec": ps.get("timeCCingOthers"),
            "items": _items_zh(ps),
        }

    duration_sec = d.get("gameDuration") or 0
    is_remake = _is_remake_match(duration_sec, s)
    afk_early_surrender = (not is_remake) and bool(s.get("gameEndedInIGNBSurrender"))
    remake_reason: str | None = None
    if is_remake:
        my_early = bool(s.get("teamEarlySurrendered")) or any(
            (p.get("stats") or {}).get("teamEarlySurrendered") for p in mates
        )
        foe_early = any((p.get("stats") or {}).get("teamEarlySurrendered") for p in foes)
        if my_early:
            remake_reason = "我方少人重开"
        elif foe_early:
            remake_reason = "敌方少人重开"
        else:
            remake_reason = "开局少人重开"
    elif afk_early_surrender:
        remake_reason = "中途挂机少人提前投降"

    report: dict[str, Any] = {
        "gameId": game_id,
        "endedAt": datetime.fromtimestamp(end_ms / 1000).strftime("%m-%d %H:%M") if end_ms else None,
        "endedMinutesAgo": round((time.time() * 1000 - end_ms) / 60000) if end_ms else None,
        "mode": (games[0].get("gameMode") or ""),
        "queueId": d.get("queueId"),
        "durationText": fmt_mmss(d.get("gameDuration")),
        "result": "重开" if is_remake else ("胜利" if s.get("win") else "失败"),
        "isRemake": is_remake,
        "afkEarlySurrender": afk_early_surrender,
        "remakeReason": remake_reason,
        "surrender": bool(
            s.get("gameEndedInSurrender")
            or s.get("gameEndedInEarlySurrender")
            or s.get("gameEndedInIGNBSurrender")
        ),
        "teamScore": f"{team_kills}:{enemy_kills}",
        "me": {
            "champion": _champ_zh(mine.get("championId")),
            "position": POSITION_ZH.get(lane, "未知"),
            "kda": f'{s.get("kills", 0)}/{s.get("deaths", 0)}/{s.get("assists", 0)}',
            "killParticipationPct": round((s.get("kills", 0) + s.get("assists", 0)) / max(team_kills, 1) * 100),
            "damageSharePct": round(s.get("totalDamageDealtToChampions", 0) / team_dmg * 100),
            "damageToChampions": s.get("totalDamageDealtToChampions"),
            "damageTaken": s.get("totalDamageTaken"),
            "damageSelfMitigated": s.get("damageSelfMitigated"),
            "gold": s.get("goldEarned"),
            "csPerMin": round(((s.get("totalMinionsKilled") or 0) + (s.get("neutralMinionsKilled") or 0)) / minutes, 1),
            "visionScore": s.get("visionScore"),
            "controlWardsBought": s.get("visionWardsBoughtInGame"),
            "wardsPlaced": s.get("wardsPlaced"),
            "wardsKilled": s.get("wardsKilled"),
            "level": s.get("champLevel"),
            # 以下对应客户端「高级详情」
            "damageBreakdown": {"physical": s.get("physicalDamageDealtToChampions"),
                                "magic": s.get("magicDamageDealtToChampions"),
                                "true": s.get("trueDamageDealtToChampions")},
            "damageTakenBreakdown": {"physical": s.get("physicalDamageTaken"),
                                     "magic": s.get("magicalDamageTaken"),
                                     "true": s.get("trueDamageTaken")},
            "totalHeal": s.get("totalHeal"),
            "ccTimeSec": s.get("timeCCingOthers"),
            "damageToTurrets": s.get("damageDealtToTurrets"),
            "damageToObjectives": s.get("damageDealtToObjectives"),
            "jungleMonsters": s.get("neutralMinionsKilled"),
            "largestKillingSpree": s.get("largestKillingSpree"),
            "largestMultiKill": s.get("largestMultiKill"),
            "firstBlood": bool(s.get("firstBloodKill") or s.get("firstBloodAssist")),
            "longestTimeAliveText": fmt_mmss(s.get("longestTimeSpentLiving")),
            "items": _items_zh(s),
        },
        "myTeam": [player_row(p) for p in mates],
        "enemyTeam": [player_row(p) for p in foes],
    }

    my_total_gold = sum(int(((p.get("stats") or {}).get("goldEarned")) or 0) for p in mates)
    foe_total_gold = sum(int(((p.get("stats") or {}).get("goldEarned")) or 0) for p in foes)
    top_foe_p = max(foes, key=lambda p: int(((p.get("stats") or {}).get("goldEarned")) or 0)) if foes else None
    most_fed_enemy_str = None
    if top_foe_p:
        tfs = top_foe_p.get("stats") or {}
        tf_pos = POSITION_ZH.get(pos_by_pid.get(int(top_foe_p.get("participantId") or 0)) or _position_of(top_foe_p), "未知")
        tf_gold = int(tfs.get("goldEarned") or 0)
        same_ally = next(
            (mp for mp in mates if POSITION_ZH.get(pos_by_pid.get(int(mp.get("participantId") or 0)) or _position_of(mp), "") == tf_pos),
            mine,
        )
        ally_gold = int(((same_ally.get("stats") or {}).get("goldEarned")) or 0)
        most_fed_enemy_str = (
            f"{_champ_zh(top_foe_p.get('championId'))}({tf_pos},"
            f"{tfs.get('kills',0)}/{tfs.get('deaths',0)}/{tfs.get('assists',0)},"
            f"伤{tfs.get('totalDamageDealtToChampions',0)},总金{tf_gold},领先我方同位{tf_gold - ally_gold:+d}金)"
        )

    # 时间线：资源归属、经济差、阵亡时间
    ok, tl, _ = lcu_get(f"/lol-match-history/v1/game-timelines/{game_id}")
    frames = (tl or {}).get("frames") or [] if ok else []
    gd: dict[str, Any] = {"teamFinal": my_total_gold - foe_total_gold}
    if most_fed_enemy_str:
        report["mostFedEnemy"] = most_fed_enemy_str
    if frames:
        def gold_at(minute: int, ids: list[int]) -> int | None:
            if len(frames) <= minute:
                return None
            pf = frames[minute].get("participantFrames") or {}
            return sum((pf.get(str(i)) or {}).get("totalGold", 0) for i in ids)

        mate_ids = [p["participantId"] for p in mates]
        foe_ids = [p["participantId"] for p in foes]
        opp = next(
            (
                p["participantId"]
                for p in foes
                if lane and (pos_by_pid.get(int(p.get("participantId") or 0)) or _position_of(p)) == lane
            ),
            None,
        )
        for m in (10, 15, 20):
            a, b = gold_at(m, mate_ids), gold_at(m, foe_ids)
            if a is not None and b is not None:
                gd[f"team@{m}min"] = a - b
            if opp:
                x, y = gold_at(m, [pid]), gold_at(m, [opp])
                if x is not None and y is not None:
                    gd[f"meVsLaneOpponent@{m}min"] = x - y
        if opp:
            opp_gold = int(((parts[opp].get("stats") or {}).get("goldEarned")) or 0)
            my_gold = int(s.get("goldEarned") or 0)
            gd["meVsLaneOpponentFinal"] = my_gold - opp_gold
            report["laneOpponent"] = _champ_zh(parts[opp].get("championId"))
    report["goldDiff"] = gd

    if frames:

        events = [e for f in frames for e in (f.get("events") or [])]
        objectives: dict[str, dict[str, int]] = {}
        for e in events:
            if e.get("type") == "ELITE_MONSTER_KILL":
                name = MONSTER_ZH.get(e.get("monsterType"), e.get("monsterType"))
                side = "我方" if e.get("killerId") in mate_ids else "敌方"
                objectives.setdefault(name, {"我方": 0, "敌方": 0})[side] += 1
            elif e.get("type") == "BUILDING_KILL" and e.get("buildingType") == "TOWER_BUILDING":
                side = "我方" if e.get("teamId") != team else "敌方"  # teamId=被拆塔的归属方
                objectives.setdefault("防御塔", {"我方": 0, "敌方": 0})[side] += 1
        report["objectives"] = objectives
        deaths = [fmt_mmss((e.get("timestamp") or 0) / 1000) for e in events
                  if e.get("type") == "CHAMPION_KILL" and e.get("victimId") == pid]
        report["myDeathTimes"] = deaths
        report["myDeathsBefore15min"] = sum(1 for e in events if e.get("type") == "CHAMPION_KILL"
                                            and e.get("victimId") == pid and (e.get("timestamp") or 0) < 900000)
    # 只回赛后需要的字段，省 token
    return {"collectedAt": state.get("collectedAt"), "phase": state.get("phase"), "lastGame": report}


def get_ingame_lineup() -> dict[str, Any]:
    """对局加载阶段（loading）或 2999 实时接口暂未就绪时，通过 LCU 读取双方十人阵容兜底。
    正常对局中 127.0.0.1:2999 实时接口已重新开放，应优先使用 get_live_game_summary。"""
    ok_phase, raw_phase, _ = lcu_get("/lol-gameflow/v1/gameflow-phase")
    phase = stable_phase(raw_phase) if ok_phase else "unknown"
    ok, session, error = lcu_get("/lol-gameflow/v1/session")
    if not ok or not isinstance(session, dict):
        return {"phase": phase, "unavailableReason": error or "no_session"}

    game_data = session.get("gameData") or {}
    spells_by_puuid = {
        sel.get("puuid"): (sel.get("spell1Id"), sel.get("spell2Id"))
        for sel in game_data.get("playerChampionSelections") or []
    }

    def build_team(players: list) -> list[dict[str, Any]]:
        out = []
        for p in players or []:
            spell1, spell2 = spells_by_puuid.get(p.get("puuid"), (None, None))
            cid = p.get("championId")
            out.append({
                "champion": _champ_zh(cid) or cid,
                "position": POSITION_ZH.get((p.get("selectedPosition") or "").upper(),
                                            p.get("selectedPosition") or "未知"),
                "summonerSpells": [s for s in (dragon.spell_name(spell1),
                                               dragon.spell_name(spell2)) if s],
            })
        return out

    # 判断玩家在哪队：当前召唤师 puuid 落在哪个 team
    ok_me, me, _ = lcu_get("/lol-summoner/v1/current-summoner")
    my_puuid = me.get("puuid") if (ok_me and isinstance(me, dict)) else None
    team_one = game_data.get("teamOne") or []
    my_team_is_one = any(p.get("puuid") == my_puuid for p in team_one)

    ally_raw = team_one if my_team_is_one else (game_data.get("teamTwo") or [])
    enemy_raw = (game_data.get("teamTwo") or []) if my_team_is_one else team_one
    my_champ = next((_champ_zh(p.get("championId"))
                     for p in ally_raw if p.get("puuid") == my_puuid), None)

    lineup_out = {
        "schemaVersion": SCHEMA_VERSION,
        "collectedAt": now_iso(),
        "phase": phase,
        "patchVersion": dragon.version(),
        "note": "当前处于加载阶段或 2999 实时端口尚未就绪，暂时只有双方英雄阵容和位置，未读到实时KDA/经济。"
                "进入对局后 2999 实时接口会提供完整实时数据；若此刻玩家提问实时战况，请让玩家一句话口述，结合阵容给建议。",
        "gameMode": game_data.get("queue", {}).get("gameMode") if isinstance(
            game_data.get("queue"), dict) else None,
        "myChampion": my_champ,
        "myTeam": build_team(ally_raw),
        "enemyTeam": build_team(enemy_raw),
    }
    patch_hits = meta_sync.match_patch_notes_for_state(lineup_out)
    if patch_hits:
        lineup_out["activePatchChanges"] = patch_hits
    return lineup_out


def analyze_current_game() -> dict[str, Any]:
    live_state = get_live_game_state()
    if live_state.get("liveGame"):
        player = live_state["liveGame"]["localPlayer"]
        score = player["score"]
        tips = []
        deaths = score.get("deaths") or 0
        cs = score.get("creepScore") or 0
        minutes = max((live_state["liveGame"].get("gameTimeSec") or 0) / 60, 1)
        if deaths >= 3:
            tips.append("死亡偏多，先减少主动开战，围绕视野和队友位置接资源团。")
        if cs / minutes < 6:
            tips.append("补刀节奏偏低，下一波优先处理兵线再转河道或支援。")
        if not tips:
            tips.append("当前基础节奏正常，优先根据下一条地图资源提前推线和布视野。")
        return {"phase": "in_game", "advice": tips, "basis": {"localPlayer": player}}

    champ_state = get_champion_select()
    if champ_state.get("champSelect"):
        return {
            "phase": "champ_select",
            "advice": ["当前在选人阶段，优先确认己方缺少的开团、前排、AP/AD 结构，再决定英雄和召唤师技能。"],
            "basis": champ_state["champSelect"],
        }

    status = get_status()
    return {
        "phase": status["phase"],
        "advice": ["当前没有进入选人或游戏中，暂时只能分析最近战绩。"],
        "basis": status,
    }


def search_lol_context(query: str | None = None) -> dict[str, Any]:
    status = get_status()
    title = "LOL 当前游戏状态" if status.get("phase") == "in_game" else "LOL 当前客户端状态"
    return {
        "query": query,
        "results": [
            {
                "id": "current-live-game",
                "title": title,
                "text": f"当前阶段: {status.get('phase')}; Live Client Data API: {status.get('availability', {}).get('liveClientDataApi')}",
            }
        ],
    }


def fetch_lol_context(item_id: str | None = None) -> dict[str, Any]:
    if item_id in (None, "", "current-live-game", "liveGame", "current"):
        payload = sanitize_output(get_live_game_summary())
        return {
            "id": "current-live-game",
            "title": "LOL 当前游戏状态",
            "text": json.dumps(payload, ensure_ascii=False, indent=2),
        }
    return {
        "id": item_id,
        "title": "未找到",
        "text": "只支持 current-live-game。",
    }


def list_resources() -> dict[str, Any]:
    return {
        "resources": [
            {
                "uri": "lol://current-live-game",
                "name": "LOL 当前游戏状态",
                "description": "当前 LOL 游戏内轻量摘要，包括阶段、英雄、KDA、装备、金币、阵容和最近事件。",
                "mimeType": "application/json",
            },
            {
                "uri": "lol://status",
                "name": "LOL 客户端状态",
                "description": "LOL 客户端、本地 API、Live Client Data API 可用性。",
                "mimeType": "application/json",
            },
        ]
    }


def read_resource(uri: str | None) -> dict[str, Any]:
    if uri == "lol://status":
        payload = sanitize_output(get_status())
    elif uri in (None, "lol://current-live-game", "lol://live-game-summary"):
        payload = sanitize_output(get_live_game_summary())
    else:
        raise ToolError(f"Unknown resource: {uri}")
    return {
        "contents": [
            {
                "uri": uri or "lol://current-live-game",
                "mimeType": "application/json",
                "text": json.dumps(payload, ensure_ascii=False, indent=2),
            }
        ]
    }


TOOLS = [
    {
        "name": "get_lol_status",
        "description": "检查 LOL 客户端、本地 API 端口、当前阶段和接口可用性。不返回认证 token。",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_champion_select",
        "description": "读取并整理当前选人阶段数据（含双方中文英雄名、禁用列表、分路、召唤师技能、当前符文页及阵容体检提醒）。未处于选人时返回 unavailableReason。",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_live_game_state",
        "description": "读取并整理 Live Client Data API (127.0.0.1:2999，现已重新开放) 的完整游戏内实时数据。未进游戏时返回 unavailableReason。",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_live_game_summary",
        "description": "读取当前对局最新实时摘要（127.0.0.1:2999 实时接口已重新开放，对局中优先调用本工具）。返回游戏时间、双方存活人数与复活倒计时、10人实时KDA/等级/装备及双方装备经济差、对面最肥威胁、玩家兜里未花金币与血量、大小龙/远古龙/巢虫/先锋/男爵倒计时及带英雄归属的最近事件。每次回答都必须取最新数据，绝不复用旧结果。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "refreshId": {
                    "type": "string",
                    "description": "Optional caller-provided value to force a fresh read, for example the current message time.",
                }
            },
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "refresh_live_game_summary",
        "description": "强制立即重读 127.0.0.1:2999 实时战局摘要，获取当下最新 KDA、经济差、存活状态和资源刷新倒计时，绝不使用历史结果。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "refreshId": {
                    "type": "string",
                    "description": "Optional caller-provided value to force a fresh read, for example the current message time.",
                }
            },
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_recent_match",
        "description": "读取当前玩家最近战绩列表（精确匹配本人数据，含中文英雄名和中文出装）。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "default": 5,
                }
            },
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "analyze_current_game",
        "description": "基于当前稳定 JSON 做基础教练建议。不执行客户端操作。",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_current_items",
        "description": "查询当前版本召唤师峡谷商店真实成装与鞋子。优先传 query 按属性/关键词过滤（如 '重伤'、'护甲'、'魔抗'、'法穿'、'穿甲'、'暴击'、'法术强度'）或传 names 查指定装备完整特效，只推荐返回值里存在的装备。",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
            "query": {"type": "string", "description": "可选：按属性或关键词筛选以节省开销，如 '护甲'、'魔抗'、'重伤'、'穿甲'、'法术强度'、'鞋'"},
            "names": {"type": "array", "items": {"type": "string"},
                      "description": "可选：要看完整特效数值的装备中文名，如 [\"黑色切割者\"]"}}},
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_my_runes",
        "description": "读玩家当前启用的符文页（天赋）：主系/副系、基石、每个符文的中文名和效果、属性碎片。选人阶段玩家改了符文后再问，调这个拿最新的。",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_champion_info",
        "description": "读玩家客户端当前版本某个英雄的技能：被动和QWER的说明、每级冷却、消耗、距离。回答英雄机制、技能、冷却、连招、对线克制相关问题前调用，别用你记忆里的旧技能。",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["champion"], "properties": {
            "champion": {"type": "string", "description": "英雄中文名，如 诺克萨斯之手 或 德莱厄斯"}}},
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_last_game_report",
        "description": "上一局（刚打完的那局）赛后报告：输赢、玩家KDA/参团率/伤害占比/补刀/视野/真眼、10人出装、小龙先锋男爵防御塔归属、10/15/20分钟经济差、玩家每次阵亡的时间点。玩家问复盘、这把为什么输/赢、我哪里打得不好时调用。数字只用返回值里的。",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_ingame_lineup",
        "description": "仅在游戏加载阶段（loading）或 2999 实时接口暂未响应时，通过 LCU 读取双方十人阵容、分路和召唤师技能（中文）作为兜底。正常对局中 2999 实时接口已开放，请优先使用 get_live_game_summary 获取实时战局。",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        "annotations": READ_ONLY_ANNOTATIONS,
    },
]


def call_tool(name: str, arguments: dict[str, Any] | None) -> Any:
    arguments = arguments or {}
    if name == "search":
        return sanitize_output(search_lol_context(arguments.get("query")))
    if name == "fetch":
        return sanitize_output(fetch_lol_context(arguments.get("id")))
    if name == "get_lol_status":
        return sanitize_output(get_status())
    if name == "get_champion_select":
        return sanitize_output(get_champion_select())
    if name == "get_live_game_state":
        return sanitize_output(get_live_game_state())
    if name == "get_live_game_summary":
        return sanitize_output(get_live_game_summary())
    if name == "refresh_live_game_summary":
        return sanitize_output(get_live_game_summary())
    if name == "get_recent_match":
        return sanitize_output(get_recent_match(int(arguments.get("limit", 5))))
    if name == "analyze_current_game":
        return sanitize_output(analyze_current_game())
    if name == "get_current_items":
        return dragon.shop_items(arguments.get("names"), query=arguments.get("query"))
    if name == "get_my_runes":
        return sanitize_output(get_my_runes())
    if name == "get_champion_info":
        return dragon.champion_info(str(arguments.get("champion", "")))
    if name == "get_ingame_lineup":
        return sanitize_output(get_ingame_lineup())
    if name == "get_last_game_report":
        return sanitize_output(get_last_game_report())
    raise ToolError(f"Unknown tool: {name}")


# MCP stdio 标准传输是行分隔 JSON；Content-Length 帧（LSP 风格）只作为兼容旧测试脚本保留。
# 按收到的格式回复：收到什么格式就用什么格式写回。
_USE_CONTENT_LENGTH_FRAMING = False


def read_message() -> dict[str, Any] | None:
    global _USE_CONTENT_LENGTH_FRAMING
    while True:
        line = sys.stdin.buffer.readline()
        if line == b"":
            return None
        line_text = line.decode("utf-8", errors="replace").strip()
        if line_text == "":
            continue
        if line_text.lower().startswith("content-length:"):
            _USE_CONTENT_LENGTH_FRAMING = True
            length = int(line_text.partition(":")[2].strip())
            while True:
                header_line = sys.stdin.buffer.readline()
                if header_line in (b"", b"\r\n", b"\n"):
                    break
            if length <= 0:
                continue
            body = sys.stdin.buffer.read(length)
            return json.loads(body.decode("utf-8"))
        _USE_CONTENT_LENGTH_FRAMING = False
        return json.loads(line_text)


def write_message(message: dict[str, Any]) -> None:
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if _USE_CONTENT_LENGTH_FRAMING:
        sys.stdout.buffer.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii"))
        sys.stdout.buffer.write(body)
    else:
        sys.stdout.buffer.write(body + b"\n")
    sys.stdout.buffer.flush()


def result_response(message_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def error_response(message_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": message}}


def handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    message_id = message.get("id")
    params = message.get("params") or {}

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else MCP_PROTOCOL_VERSION
        return result_response(
            message_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "lol-coach-mcp", "version": SCHEMA_VERSION},
            },
        )
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return result_response(message_id, {"tools": TOOLS})
    if method == "resources/list":
        return result_response(message_id, list_resources())
    if method == "resources/read":
        try:
            return result_response(message_id, read_resource(params.get("uri")))
        except Exception as exc:
            return error_response(message_id, -32000, str(exc))
    if method == "tools/call":
        try:
            tool_result = call_tool(params.get("name"), params.get("arguments"))
            return result_response(
                message_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(tool_result, ensure_ascii=False, indent=2),
                        }
                    ]
                },
            )
        except Exception as exc:
            return error_response(message_id, -32000, str(exc))
    if message_id is None:
        return None
    return error_response(message_id, -32601, f"Method not found: {method}")


def main() -> None:
    while True:
        try:
            message = read_message()
        except (json.JSONDecodeError, ValueError):
            # 一条坏消息不应终止整个服务器
            continue
        if message is None:
            # stdin EOF：客户端已断开，正常退出
            return
        response = handle_message(message)
        if response is not None:
            write_message(response)


if __name__ == "__main__":
    main()
