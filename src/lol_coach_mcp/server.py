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

from . import dragon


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
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        timeout=8,
        creationflags=0x08000000,  # CREATE_NO_WINDOW: GUI/exe 模式下不闪黑框
    )
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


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
SMITE_SPELL_ID = 11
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
    return {
        "timer": {
            "phase": timer.get("phase"),
            "adjustedTimeLeftMs": timer.get("adjustedTimeLeftInPhase"),
        },
        "localPlayerCellId": local_cell_id,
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
    else:
        state["unavailableReason"] = error or "not_in_champion_select"
    return state


def normalize_live_item(raw: dict[str, Any], index: int) -> dict[str, Any] | None:
    item_id = raw.get("itemID") or raw.get("itemId")
    if not item_id:
        return None
    iid = int(item_id)
    count = max(1, int(raw.get("count") or 1))
    raw_price = raw.get("price")
    unit_price = int(raw_price) if isinstance(raw_price, (int, float)) and raw_price > 0 else dragon.item_price(iid)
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
        frunes = active_player.get("fullRunes") or {}
        ks = (frunes.get("keystone") or {}).get("displayName")
        if ks:
            result["activeRunes"] = {
                "keystone": ks,
                "primaryStyle": (frunes.get("primaryRuneTree") or {}).get("displayName"),
                "secondaryStyle": (frunes.get("secondaryRuneTree") or {}).get("displayName"),
            }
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


def normalize_live_event(
    raw: dict[str, Any],
    label_map: dict[str, str] | None = None,
    side_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    label_map = label_map or {}
    side_map = side_map or {}
    killer_raw = raw.get("KillerName") or raw.get("Acer")
    victim_raw = raw.get("VictimName")
    actor_side = None
    if isinstance(killer_raw, str) and killer_raw.strip():
        k = killer_raw.strip()
        actor_side = side_map.get(k) or side_map.get(k.lower()) or side_map.get(_base_name(k))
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
        "targetChampion": _safe_entity_label(victim_raw, label_map),
        "actorSide": actor_side,
        "assistants": [],
        "assistChampions": assisters,
    }
    if raw.get("DragonType"):
        out["dragonType"] = raw.get("DragonType")
    if raw.get("Stolen") is not None:
        out["stolen"] = bool(raw.get("Stolen"))
    return out


DRAGON_RESPAWN_SEC = 300   # 元素小龙死后 5 分钟刷新
ELDER_RESPAWN_SEC = 360    # 龙魂产生后，远古巨龙 6 分钟刷新
BARON_RESPAWN_SEC = 360    # 男爵死后 6 分钟刷新
FIRST_DRAGON_AT_SEC = 300  # 首条小龙 05:00
FIRST_HORDE_AT_SEC = 360   # 虚空巢虫 06:00 首刷（14:00 退场）
FIRST_HERALD_AT_SEC = 840  # 峡谷先锋 14:00 首刷（20:00 退场）
FIRST_BARON_AT_SEC = 1500  # 男爵 25:00 首刷


def summarize_live_objectives(events: list[dict[str, Any]]) -> dict[str, Any]:
    """根据全量对局事件统计双方已拿地图资源数（判断是否听牌/龙魂）。"""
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
    }
    for ev in events:
        etype = ev.get("type")
        side = ev.get("actorSide")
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
    counts["dragonSoulClaimed"] = (
        counts["myDragons"] >= 4 or counts["enemyDragons"] >= 4 or counts["elderKills"] > 0
    )
    return counts


def objective_timers(game_time: Any, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """基于全量事件在代码里算好小龙/远古龙/巢虫/先锋/男爵刷新倒计时，绝不让模型心算。"""
    try:
        now = float(game_time)
    except (TypeError, ValueError):
        return []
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
    dragon_respawn = ELDER_RESPAWN_SEC if is_elder else DRAGON_RESPAWN_SEC
    last_drake = max(dragon_kills) if dragon_kills else None
    _add_timer(dragon_name, (last_drake + dragon_respawn) if last_drake is not None else FIRST_DRAGON_AT_SEC, last_drake)

    # 2) 虚空巢虫（13:45 前有效）
    if now < 825:
        horde_kills = [
            ev.get("timeSec") for ev in events
            if ev.get("type") == "HordeKill" and ev.get("timeSec") is not None
        ]
        if not horde_kills:
            _add_timer("虚空巢虫", FIRST_HORDE_AT_SEC)

    # 3) 峡谷先锋（14:00 首刷，19:45 退场，单次）
    if 600 <= now < 1185:
        herald_kills = [
            ev.get("timeSec") for ev in events
            if ev.get("type") == "HeraldKill" and ev.get("timeSec") is not None
        ]
        if not herald_kills:
            _add_timer("峡谷先锋", FIRST_HERALD_AT_SEC)

    # 4) 男爵（25:00 首刷，死后 6 分钟刷）
    baron_kills = [
        ev.get("timeSec") for ev in events
        if ev.get("type") == "BaronKill" and ev.get("timeSec") is not None
    ]
    last_baron = max(baron_kills) if baron_kills else None
    _add_timer("男爵", (last_baron + BARON_RESPAWN_SEC) if last_baron is not None else FIRST_BARON_AT_SEC, last_baron)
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
    raw_events = ((raw.get("events") or {}).get("Events")) or []
    all_events = [normalize_live_event(event, label_map, side_map) for event in raw_events]
    game_time = game_data.get("gameTime")

    local_normalized = normalize_live_player(local_player or {}, active_player)
    local_normalized["side"] = {"ORDER": "blue", "CHAOS": "red"}.get(my_side)
    return {
        "gameTimeSec": game_time,
        "gameTimeText": fmt_mmss(game_time),
        "map": game_data.get("mapName"),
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
    if local_player.get("health"):
        local_summary["health"] = local_player["health"]
    if local_player.get("combatStats"):
        local_summary["combatStats"] = local_player["combatStats"]
    if local_player.get("activeRunes"):
        local_summary["activeRunes"] = local_player["activeRunes"]

    return {
        "schemaVersion": state["schemaVersion"],
        "collectedAt": state["collectedAt"],
        "phase": state["phase"],
        "availability": state["availability"],
        "liveGame": {
            "gameTimeSec": live_game.get("gameTimeSec"),
            "gameTimeText": live_game.get("gameTimeText"),
            "aliveCount": alive_count,
            "economySummary": economy_summary,
            "objectivesSummary": live_game.get("objectivesSummary"),
            "objectiveTimers": live_game.get("objectiveTimers") or [],
            "gameMode": live_game.get("gameMode"),
            "map": live_game.get("map"),
            "localPlayer": local_summary,
            "teams": teams,
            "recentEvents": live_game.get("events", [])[-10:],
        },
    }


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


def normalize_match(raw: dict[str, Any], local_participant: dict[str, Any] | None = None) -> dict[str, Any]:
    participant = local_participant or ((raw.get("participants") or [{}])[0])
    stats = participant.get("stats") or {}
    win = stats.get("win")
    duration = raw.get("gameDuration")
    items = [stats.get(f"item{i}") for i in range(7)]
    perks = [stats.get(f"perk{i}") for i in range(6)]
    cid = participant.get("championId")
    if isinstance(duration, (int, float)) and duration < 300:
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
    """分路：时间线 lane 优先；短局 lane 常为 NONE，带惩戒的认作打野。"""
    lane = (p.get("timeline") or {}).get("lane") or ""
    if lane in POSITION_ZH and lane and lane != "NONE":
        return lane
    if SMITE_SPELL_ID in (p.get("spell1Id"), p.get("spell2Id")):
        return "JUNGLE"
    return ""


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
    lane = _position_of(mine)
    mates = [p for p in parts.values() if p.get("teamId") == team]
    foes = [p for p in parts.values() if p.get("teamId") != team]
    team_kills = sum((p.get("stats") or {}).get("kills", 0) for p in mates)
    enemy_kills = sum((p.get("stats") or {}).get("kills", 0) for p in foes)
    team_dmg = sum((p.get("stats") or {}).get("totalDamageDealtToChampions", 0) for p in mates) or 1
    minutes = max((d.get("gameDuration") or 0) / 60, 1)
    end_ms = (d.get("gameCreation") or 0) + (d.get("gameDuration") or 0) * 1000

    def player_row(p: dict[str, Any]) -> dict[str, Any]:
        ps = p.get("stats") or {}
        return {
            "champion": _champ_zh(p.get("championId")),
            "position": POSITION_ZH.get(_position_of(p), "未知"),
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

    report: dict[str, Any] = {
        "gameId": game_id,
        "endedAt": datetime.fromtimestamp(end_ms / 1000).strftime("%m-%d %H:%M") if end_ms else None,
        "endedMinutesAgo": round((time.time() * 1000 - end_ms) / 60000) if end_ms else None,
        "mode": (games[0].get("gameMode") or ""),
        "queueId": d.get("queueId"),
        "durationText": fmt_mmss(d.get("gameDuration")),
        "result": "胜利" if s.get("win") else ("重开" if (d.get("gameDuration") or 0) < 300 else "失败"),
        "surrender": bool(s.get("gameEndedInSurrender") or s.get("gameEndedInEarlySurrender")),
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

    # 时间线：资源归属、经济差、阵亡时间
    ok, tl, _ = lcu_get(f"/lol-match-history/v1/game-timelines/{game_id}")
    frames = (tl or {}).get("frames") or [] if ok else []
    if frames:
        def gold_at(minute: int, ids: list[int]) -> int | None:
            if len(frames) <= minute:
                return None
            pf = frames[minute].get("participantFrames") or {}
            return sum((pf.get(str(i)) or {}).get("totalGold", 0) for i in ids)

        mate_ids = [p["participantId"] for p in mates]
        foe_ids = [p["participantId"] for p in foes]
        opp = next((p["participantId"] for p in foes if lane and _position_of(p) == lane), None)
        gd: dict[str, Any] = {}
        for m in (10, 15, 20):
            a, b = gold_at(m, mate_ids), gold_at(m, foe_ids)
            if a is not None and b is not None:
                gd[f"team@{m}min"] = a - b
            if opp:
                x, y = gold_at(m, [pid]), gold_at(m, [opp])
                if x is not None and y is not None:
                    gd[f"meVsLaneOpponent@{m}min"] = x - y
        report["goldDiff"] = gd
        if opp:
            report["laneOpponent"] = _champ_zh(parts[opp].get("championId"))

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

    return {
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
        "description": "获取玩家客户端当前版本召唤师峡谷商店的真实装备清单（中文名/价格/属性/特效名）。给任何出装建议之前必须先调用，只推荐清单里存在的装备，属性以返回值为准，你记忆里的旧版本装备和数值可能早已改动。要某几件装备特效的完整数值，传 names。",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
            "names": {"type": "array", "items": {"type": "string"},
                      "description": "可选：要看完整说明的装备中文名，如 [\"黑色切割者\", \"收集者\"]"}}},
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
        return dragon.shop_items(arguments.get("names"))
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
