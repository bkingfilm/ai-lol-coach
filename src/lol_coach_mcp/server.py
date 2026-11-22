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


def get_client_context() -> dict[str, Any]:
    global _CLIENT_CONTEXT_CACHE, _CLIENT_CONTEXT_CACHE_AT
    if _CLIENT_CONTEXT_CACHE and time.monotonic() - _CLIENT_CONTEXT_CACHE_AT < 5:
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


def get_json(url: str, token: str | None = None, timeout: float = 4.0) -> Any:
    headers = {}
    if token:
        headers["Authorization"] = basic_auth(token)
    request = urllib.request.Request(url, headers=headers)
    context = ssl._create_unverified_context()
    with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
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
    return try_get_json(f"https://127.0.0.1:{ctx['appPort']}{path}", ctx["remotingAuthToken"])


def live_get(path: str, timeout: float = 1.0) -> tuple[bool, Any, str | None]:
    return try_get_json(f"https://127.0.0.1:2999{path}", None, timeout=timeout)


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
        live_ok, _, _ = live_get("/liveclientdata/allgamedata")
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


def normalize_champ_select_player(raw: dict[str, Any], local_cell_id: int | None) -> dict[str, Any]:
    cell_id = raw.get("cellId")
    return {
        "cellId": cell_id,
        "isLocalPlayer": cell_id == local_cell_id,
        "championId": raw.get("championId") or None,
        "assignedPosition": raw.get("assignedPosition") or None,
        "spell1Id": raw.get("spell1Id") or None,
        "spell2Id": raw.get("spell2Id") or None,
        "pickIntentChampionId": raw.get("championPickIntent") or None,
    }


def normalize_champ_select(raw: dict[str, Any]) -> dict[str, Any]:
    local_cell_id = raw.get("localPlayerCellId")
    actions = []
    for group in raw.get("actions") or []:
        for action in group:
            actions.append(
                {
                    "type": action.get("type") if action.get("type") in {"pick", "ban"} else "unknown",
                    "actorCellId": action.get("actorCellId"),
                    "championId": action.get("championId") or None,
                    "completed": bool(action.get("completed")),
                    "isInProgress": bool(action.get("isInProgress")),
                }
            )
    bans = raw.get("bans") or {}
    timer = raw.get("timer") or {}
    return {
        "timer": {
            "phase": timer.get("phase"),
            "adjustedTimeLeftMs": timer.get("adjustedTimeLeftInPhase"),
        },
        "localPlayerCellId": local_cell_id,
        "myTeam": [normalize_champ_select_player(player, local_cell_id) for player in raw.get("myTeam") or []],
        "theirTeam": [normalize_champ_select_player(player, local_cell_id) for player in raw.get("theirTeam") or []],
        "bans": {
            "myTeamBans": [item for item in bans.get("myTeamBans") or [] if item],
            "theirTeamBans": [item for item in bans.get("theirTeamBans") or [] if item],
        },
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
    return {
        "itemId": int(item_id),
        "name": dragon.item_name(item_id) or raw.get("displayName"),
        "slot": raw.get("slot", index),
    }


def normalize_live_player(raw: dict[str, Any], active_player: dict[str, Any] | None = None) -> dict[str, Any]:
    scores = raw.get("scores") or {}
    active_player = active_player or {}
    items = []
    for index, item in enumerate(raw.get("items") or []):
        normalized = normalize_live_item(item, index)
        if normalized:
            items.append(normalized)
    spells = raw.get("summonerSpells") or {}
    return {
        "riotId": raw.get("riotId") or raw.get("summonerName"),
        "championName": raw.get("championName"),
        "level": raw.get("level"),
        "position": raw.get("position") or raw.get("teamPosition"),
        "score": {
            "kills": scores.get("kills"),
            "deaths": scores.get("deaths"),
            "assists": scores.get("assists"),
            "creepScore": scores.get("creepScore"),
            "visionScore": scores.get("wardScore"),
        },
        "economy": {
            "currentGold": raw.get("currentGold", active_player.get("currentGold")),
            "totalGold": raw.get("totalGold", active_player.get("totalGold")),
        },
        "items": items,
        "summonerSpells": {
            "spell1": (spells.get("summonerSpellOne") or {}).get("displayName"),
            "spell2": (spells.get("summonerSpellTwo") or {}).get("displayName"),
        },
    }


def normalize_live_event(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "timeSec": raw.get("EventTime"),
        "timeText": fmt_mmss(raw.get("EventTime")),
        "type": raw.get("EventName") or "unknown",
        "actor": raw.get("KillerName") or raw.get("Acer"),
        "target": raw.get("VictimName"),
        "assistants": [],
    }


DRAGON_RESPAWN_SEC = 300  # 小龙死后 5 分钟刷新
BARON_RESPAWN_SEC = 360  # 男爵死后 6 分钟刷新
FIRST_DRAGON_AT_SEC = 300  # 首条小龙 5 分钟刷
FIRST_BARON_AT_SEC = 1500  # 男爵 25 分钟刷


def objective_timers(game_time: Any, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """在代码里算好大小龙/男爵的刷新倒计时，模型直接念，绝不让它自己做算术。"""
    try:
        now = float(game_time)
    except (TypeError, ValueError):
        return []
    timers = []
    for name, ev_type, first_at, respawn_after in (
        ("小龙", "DragonKill", FIRST_DRAGON_AT_SEC, DRAGON_RESPAWN_SEC),
        ("男爵", "BaronKill", FIRST_BARON_AT_SEC, BARON_RESPAWN_SEC),
    ):
        kills = [
            ev.get("timeSec") for ev in events
            if ev.get("type") == ev_type and ev.get("timeSec") is not None
        ]
        spawn_at = (max(kills) + respawn_after) if kills else first_at
        remain = spawn_at - now
        if remain > 0:
            timers.append(
                {
                    "name": name,
                    "spawnsInSec": int(remain),
                    "spawnsInText": fmt_mmss(remain),
                    "atGameTime": fmt_mmss(spawn_at),
                }
            )
        else:
            timers.append({"name": name, "spawnsInSec": 0, "spawnsInText": "已刷新/在场", "atGameTime": None})
    return timers


def _base_name(name: str | None) -> str:
    """riotId「名字#TAG」取名字部分，忽略大小写与空格，用于稳健匹配。"""
    return (name or "").split("#")[0].strip().lower()


def find_local_player(all_players: list, active_player: dict[str, Any]) -> dict[str, Any] | None:
    """在 allPlayers 里找到玩家本人。新旧版客户端字段格式不一致，多种方式匹配。"""
    active_names = {active_player.get("summonerName"), active_player.get("riotId")}
    active_names.discard(None)
    # 1) 精确匹配 riotId / summonerName
    for player in all_players:
        if player.get("riotId") in active_names or player.get("summonerName") in active_names:
            return player
    # 2) 去掉 #TAG 后模糊匹配
    active_bases = {_base_name(name) for name in active_names if _base_name(name)}
    for player in all_players:
        bases = {_base_name(player.get("riotId")), _base_name(player.get("summonerName"))}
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

    blue = [normalize_live_player(player) for player in all_players if player.get("team") == "ORDER"]
    red = [normalize_live_player(player) for player in all_players if player.get("team") == "CHAOS"]
    events = ((raw.get("events") or {}).get("Events")) or []
    local_normalized = normalize_live_player(local_player or {}, active_player)
    local_normalized["side"] = {"ORDER": "blue", "CHAOS": "red"}.get(my_side)
    return {
        "gameTimeSec": game_data.get("gameTime"),
        "gameTimeText": fmt_mmss(game_data.get("gameTime")),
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
        "events": [normalize_live_event(event) for event in events[-30:]],
    }


def get_live_game_state() -> dict[str, Any]:
    ok_phase, raw_phase, _ = lcu_get("/lol-gameflow/v1/gameflow-phase")
    ok, data, error = live_get("/liveclientdata/allgamedata")  # 只请求一次实时接口
    state = empty_state(stable_phase(raw_phase) if ok_phase else "unknown", live_ok=ok)
    if ok and isinstance(data, dict):
        state["phase"] = "in_game"
        state["source"]["client"] = "mixed"
        state["liveGame"] = normalize_live_game(data)
    else:
        state["unavailableReason"] = error or "live_client_data_api_unavailable"
    return state


def get_live_game_summary() -> dict[str, Any]:
    state = get_live_game_state()
    live_game = state.get("liveGame")
    if not live_game:
        return state

    local_player = live_game["localPlayer"]
    teams = []
    for team in live_game.get("teams") or []:
        teams.append(
            {
                "side": team.get("side"),
                "relation": team.get("relation"),  # myTeam=我方 / enemyTeam=敌方
                "players": [
                    {
                        "championName": player.get("championName"),
                        "level": player.get("level"),
                        "position": player.get("position"),
                        "score": player.get("score"),
                        "items": player.get("items"),
                        "summonerSpells": player.get("summonerSpells"),
                    }
                    for player in team.get("players") or []
                ],
            }
        )

    return {
        "schemaVersion": state["schemaVersion"],
        "collectedAt": state["collectedAt"],
        "phase": state["phase"],
        "availability": state["availability"],
        "liveGame": {
            "gameTimeSec": live_game.get("gameTimeSec"),
            "gameTimeText": live_game.get("gameTimeText"),
            "objectiveTimers": objective_timers(
                live_game.get("gameTimeSec"), live_game.get("events") or []
            ),
            "gameMode": live_game.get("gameMode"),
            "map": live_game.get("map"),
            "localPlayer": {
                "championName": local_player.get("championName"),
                "side": local_player.get("side"),
                "level": local_player.get("level"),
                "position": local_player.get("position"),
                "score": local_player.get("score"),
                "economy": local_player.get("economy"),
                "items": local_player.get("items"),
                "summonerSpells": local_player.get("summonerSpells"),
            },
            "teams": teams,
            "recentEvents": live_game.get("events", [])[-8:],
        },
    }


def normalize_match(raw: dict[str, Any], local_participant: dict[str, Any] | None = None) -> dict[str, Any]:
    participant = local_participant or ((raw.get("participants") or [{}])[0])
    stats = participant.get("stats") or {}
    win = stats.get("win")
    items = [stats.get(f"item{i}") for i in range(7)]
    perks = [stats.get(f"perk{i}") for i in range(6)]
    return {
        "gameId": int(raw.get("gameId") or 0),
        "queueId": raw.get("queueId"),
        "gameMode": raw.get("gameMode"),
        "gameDurationSec": raw.get("gameDuration"),
        "championId": participant.get("championId"),
        "result": "win" if win is True else "loss" if win is False else "unknown",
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
        "spells": [spell for spell in [participant.get("spell1Id"), participant.get("spell2Id")] if spell],
        "perks": {
            "primaryStyle": stats.get("perkPrimaryStyle"),
            "subStyle": stats.get("perkSubStyle"),
            "selected": [int(perk) for perk in perks if perk],
        },
    }


def get_recent_match(limit: int = 5) -> dict[str, Any]:
    ok_phase, raw_phase, _ = lcu_get("/lol-gameflow/v1/gameflow-phase")
    state = empty_state(stable_phase(raw_phase) if ok_phase else "unknown")
    ok, data, error = lcu_get("/lol-match-history/v1/products/lol/current-summoner/matches")
    if not ok or not isinstance(data, dict):
        state["unavailableReason"] = error or "match_history_unavailable"
        return state
    games = (((data.get("games") or {}).get("games")) or [])[: max(1, min(limit, 20))]
    state["recentMatches"] = [normalize_match(game) for game in games]
    return state


POSITION_ZH = {
    "TOP": "上单", "JUNGLE": "打野", "MIDDLE": "中单", "MID": "中单",
    "BOTTOM": "下路", "BOT": "下路", "UTILITY": "辅助", "SUPPORT": "辅助", "": "未知",
}


# ---------- 赛后报告 ----------

_LCU_NAMES: dict[str, dict[int, str]] = {}


def _lcu_names(kind: str) -> dict[int, str]:
    """英雄/装备中文名，取本机客户端自带数据（离线、与客户端版本一致）。"""
    if kind not in _LCU_NAMES:
        path = {"champ": "/lol-game-data/assets/v1/champion-summary.json",
                "item": "/lol-game-data/assets/v1/items.json"}[kind]
        ok, data, _ = lcu_get(path)
        _LCU_NAMES[kind] = {int(x["id"]): x["name"] for x in data} if ok and isinstance(data, list) else {}
    return _LCU_NAMES[kind]


def _champ_zh(cid: Any) -> str:
    try:
        return _lcu_names("champ").get(int(cid)) or dragon.champion_name(cid) or str(cid)
    except (TypeError, ValueError):
        return str(cid)


def _items_zh(stats: dict[str, Any]) -> list[str]:
    names = _lcu_names("item")
    out = []
    for i in range(6):  # item6 是饰品眼，不算出装
        iid = stats.get(f"item{i}")
        if iid:
            out.append(names.get(int(iid)) or dragon.item_name(iid) or str(iid))
    return out


SMITE_SPELL_ID = 11


def _position_of(p: dict[str, Any]) -> str:
    """分路：时间线 lane 优先；短局 lane 常为 NONE，带惩戒的认作打野。"""
    lane = (p.get("timeline") or {}).get("lane") or ""
    if lane in POSITION_ZH and lane:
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
    """国服对局中通过 LCU 读双方阵容（2999 实时接口国服不可用时的替代方案）。
    拿不到实时 KDA/经济，但能拿到双方十个英雄、位置、召唤师技能。"""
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
            out.append({
                "champion": dragon.champion_name(p.get("championId")) or p.get("championId"),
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
    my_champ = next((dragon.champion_name(p.get("championId"))
                     for p in ally_raw if p.get("puuid") == my_puuid), None)

    return {
        "schemaVersion": SCHEMA_VERSION,
        "collectedAt": now_iso(),
        "phase": phase,
        "patchVersion": dragon.version(),
        "note": "国服对局：只有双方英雄阵容和位置，没有实时KDA/经济/血量。"
                "实时战况请让玩家口述，你结合阵容给建议。",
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
        "description": "读取并整理当前选人阶段数据。未处于选人时返回 unavailableReason。",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_live_game_state",
        "description": "读取并整理 Live Client Data API 的游戏内实时数据。未进游戏时返回 unavailableReason。",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_live_game_summary",
        "description": "Fresh read of the current in-game LOL summary. Call again for every user request; do not reuse an earlier result. Returns collectedAt so stale data can be detected. Read-only, no account names or auth data.",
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
        "description": "Force a fresh read of the current LOL Live Client Data API now. Use this when the user asks for latest/current/now game advice. Never answer from a previous tool result.",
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
        "description": "读取最近战绩并输出稳定摘要。",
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
        "description": "国服对局中读取双方十个英雄的真实阵容、位置和召唤师技能（中文）。国服拿不到实时KDA/经济/血量，这些实时战况要让玩家口述。玩家在游戏中提问时优先用这个，据此给对线、团战、出装、抓人建议。",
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
