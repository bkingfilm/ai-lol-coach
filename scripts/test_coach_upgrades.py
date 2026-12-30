"""全面回归自测：
1. 国服最新版本公告零 Token 同步、娱乐模式截断与按需英雄过滤（meta_sync）；
2. 26.x 当前赛季野怪时间轴（05:00 小龙 / 08:00 虚空巢虫 / 15:00 先锋 / 20:00 男爵）；
3. 2999 实时三路外塔与水晶追踪（含小兵补刀推塔归属）、蓝量/技能等级/视野装备/对位差与 tacticalAction 战术拍板；
4. 隐私脱敏、BP 选人回合与隐患体检、本人战绩匹配、音频增益与豆包超长 JSON 压缩；
5. 三档教练状态机（被动=彻底静音且不问复盘 / 均衡=关键节点与团战突变 / 主动=灰屏买装路线、防恋战撤退、破塔转线、催回城与中期主动罗盘）。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.lol_coach_mcp import dragon, meta_sync, server  # noqa: E402


def test_meta_sync_selective_filtering() -> None:
    dragon.ensure_champs()
    mock_html = """
    <html><body>
    <div>26.24版本更新公告</div>
    <div>英雄</div>
    <div>诺克萨斯 之手 德莱厄斯</div>
    <div>被动 - 出血</div>
    <div>每层流血伤害：13 - 30 (+30%额外攻击力) → 13 - 30 (+25%额外攻击力)</div>
    <div>暗夜猎手 薇恩</div>
    <div>Q - 闪避突袭</div>
    <div>额外伤害：75 / 85 / 95 / 105 / 115%攻击力 → 85 / 95 / 105 / 115 / 125%攻击力</div>
    <div>装备</div>
    <div>冰脉护手</div>
    <div>技能急速：15 → 20</div>
    <div>海克斯大乱斗</div>
    <div>九尾妖狐 阿狸</div>
    <div>Q - 欺诈宝珠</div>
    <div>大乱斗专属伤害：100 → 999</div>
    </body></html>
    """
    parsed = meta_sync.parse_cn_patch_html(mock_html, "26.24")
    assert "诺克萨斯之手" in parsed["championChanges"], parsed
    assert "暗夜猎手" in parsed["championChanges"], parsed
    # 海克斯大乱斗章节必须被严格截断，绝不混入排位教练
    assert "九尾妖狐" not in parsed["championChanges"], parsed
    assert any("冰脉护手" in it for it in parsed["itemChanges"]), parsed

    # 验证按需注入：不在本局出场且非玩家常用的英雄 0 Token 注入
    saved_mem = meta_sync._MEM_KNOWLEDGE
    try:
        meta_sync._MEM_KNOWLEDGE = {
            "publicPatch": "26.24",
            "clientPatch": "16.24.1",
            "patchesLoaded": ["26.24"],
            "objectiveRules": dict(meta_sync.DEFAULT_OBJECTIVE_RULES),
            "seasonDigest": meta_sync.SEASON_26_CORE_DIGEST,
            "recentSystemAndItems": "[26.24版本] 装备:冰脉护手(技能急速:15→20)",
            "championChanges": parsed["championChanges"],
        }
        digest = meta_sync.build_startup_digest(["九尾妖狐"])
        assert "20:00男爵" in digest and "分路任务" in digest
        assert "暗夜猎手" not in digest and "诺克萨斯之手" not in digest

        digest_main = meta_sync.build_startup_digest(["诺克萨斯之手"])
        assert "诺克萨斯之手" in digest_main and "暗夜猎手" not in digest_main

        match_notes = meta_sync.match_patch_notes_for_state({
            "liveGame": {
                "localPlayer": {"championName": "九尾妖狐"},
                "teams": [{"relation": "enemyTeam", "players": [{"championName": "暗夜猎手"}]}],
            }
        })
        assert len(match_notes) == 1 and "暗夜猎手" in match_notes[0], match_notes
    finally:
        meta_sync._MEM_KNOWLEDGE = saved_mem


def test_2999_live_game_enrichment_structures_and_privacy() -> None:
    # 构造带真实昵称、4条小龙触发龙魂、小兵补刀推掉红方中一塔、破水晶、以及12条击杀刷屏的 2999 原始数据
    events = [
        {"EventID": 1, "EventName": "DragonKill", "EventTime": 330.0, "KillerName": "SecretPlayerMe#CN1", "DragonType": "Fire"},
        {"EventID": 2, "EventName": "DragonKill", "EventTime": 660.0, "KillerName": "SecretAllyJg", "DragonType": "Water"},
        {"EventID": 3, "EventName": "DragonKill", "EventTime": 990.0, "KillerName": "SecretAllyJg", "DragonType": "Earth"},
        {"EventID": 4, "EventName": "DragonKill", "EventTime": 1320.0, "KillerName": "SecretAllyJg", "DragonType": "Hextech"},
        # 小兵补刀推掉红方(T2)中路一塔(C_05)与二塔(C_04)，必须通过建筑编号准确计入我方(ORDER)推塔并推进战线到高地塔
        {"EventID": 5, "EventName": "TurretKilled", "EventTime": 780.0, "KillerName": "Minion_T100L1S01", "TurretKilled": "Turret_T2_C_05_A"},
        {"EventID": 6, "EventName": "TurretKilled", "EventTime": 1150.0, "KillerName": "SecretPlayerMe#CN1", "TurretKilled": "Turret_T2_C_04_A"},
        {"EventID": 7, "EventName": "TurretKilled", "EventTime": 1480.0, "KillerName": "SecretPlayerMe#CN1", "TurretKilled": "Turret_T2_C_03_A"},
        {"EventID": 8, "EventName": "InhibKilled", "EventTime": 1500.0, "KillerName": "SecretPlayerMe#CN1", "InhibKilled": "Barracks_T2_C1"},
    ]
    for idx in range(12):
        events.append({
            "EventID": 20 + idx,
            "EventName": "ChampionKill",
            "EventTime": 1510.0 + idx * 5,
            "KillerName": "SecretPlayerMe#CN1",
            "VictimName": "SecretEnemyMid#KR1",
            "Assisters": ["SecretAllyJg"],
        })

    raw_2999 = {
        "gameData": {"gameTime": 1625.0, "mapName": "Map11", "mapTerrain": "Hextech", "gameMode": "CLASSIC"},
        "activePlayer": {
            "riotId": "SecretPlayerMe#CN1",
            "summonerName": "SecretPlayerMe",
            "level": 14,
            "currentGold": 1850.6,
            "abilities": {
                "Q": {"abilityLevel": 5},
                "W": {"abilityLevel": 3},
                "E": {"abilityLevel": 1},
                "R": {"abilityLevel": 2},
            },
            "championStats": {
                "currentHealth": 1420.4,
                "maxHealth": 1980.0,
                "resourceType": "MANA",
                "resourceValue": 180.0,
                "resourceMax": 1000.0,
                "attackDamage": 72.0,
                "abilityPower": 385.0,
                "armor": 82.0,
                "magicResist": 51.0,
                "moveSpeed": 385.0,
            },
            "fullRunes": {
                "keystone": {"displayName": "电刑"},
                "primaryRuneTree": {"displayName": "主宰"},
                "secondaryRuneTree": {"displayName": "巫术"},
            },
        },
        "allPlayers": [
            {
                "riotId": "SecretPlayerMe#CN1",
                "summonerName": "SecretPlayerMe",
                "championName": "Ahri",
                "rawChampionName": "game_character_displayname_Ahri",
                "team": "ORDER",
                "position": "MIDDLE",
                "level": 14,
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 7, "deaths": 2, "assists": 6, "creepScore": 195, "wardScore": 24},
                "items": [
                    {"itemID": 6655, "displayName": "卢登的伙伴", "price": 2900, "count": 1, "slot": 0},
                    {"itemID": 3020, "displayName": "法师之靴", "price": 1100, "count": 1, "slot": 1},
                    {"itemID": 2055, "displayName": "控制守卫", "price": 75, "count": 1, "slot": 2},
                    {"itemID": 3364, "displayName": "神谕透镜", "price": 0, "count": 1, "slot": 6},
                ],
                "summonerSpells": {
                    "summonerSpellOne": {"displayName": "闪现"},
                    "summonerSpellTwo": {"displayName": "点燃"},
                },
            },
            {
                "riotId": "SecretAllyJg#CN1",
                "summonerName": "SecretAllyJg",
                "championName": "LeeSin",
                "rawChampionName": "game_character_displayname_LeeSin",
                "team": "ORDER",
                "position": "",
                "level": 13,
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 4, "deaths": 3, "assists": 10, "creepScore": 150, "wardScore": 30},
                "items": [{"itemID": 6630, "displayName": "焚天", "price": 3100, "count": 1, "slot": 0}],
                "summonerSpells": {
                    "summonerSpellOne": {"displayName": "闪现"},
                    "summonerSpellTwo": {"displayName": "惩戒"},
                },
            },
            {
                "riotId": "SecretEnemyMid#KR1",
                "summonerName": "SecretEnemyMid",
                "championName": "Zed",
                "rawChampionName": "game_character_displayname_Zed",
                "team": "CHAOS",
                "position": "MIDDLE",
                "level": 15,
                "isDead": True,
                "respawnTimer": 27.8,
                "scores": {"kills": 11, "deaths": 4, "assists": 2, "creepScore": 210, "wardScore": 15},
                "items": [
                    {"itemID": 6692, "displayName": "星蚀", "price": 2900, "count": 1, "slot": 0},
                    {"itemID": 3142, "displayName": "幽梦之灵", "price": 2800, "count": 1, "slot": 1},
                ],
                "summonerSpells": {
                    "summonerSpellOne": {"displayName": "闪现"},
                    "summonerSpellTwo": {"displayName": "点燃"},
                },
            },
        ],
        "events": {"Events": events},
    }

    live = server.normalize_live_game(raw_2999)
    orig_get_state = server.get_live_game_state
    try:
        server.get_live_game_state = lambda: {
            "schemaVersion": server.SCHEMA_VERSION,
            "collectedAt": server.now_iso(),
            "phase": "in_game",
            "availability": {"leagueClientApi": True, "riotClientApi": True, "liveClientDataApi": True},
            "liveGame": live,
        }
        summary = server.sanitize_output(server.get_live_game_summary())
    finally:
        server.get_live_game_state = orig_get_state

    dumped = json.dumps(summary, ensure_ascii=False)
    for secret in ("SecretPlayerMe", "SecretAllyJg", "SecretEnemyMid", "#CN1", "#KR1"):
        assert secret not in dumped, f"检测到隐私昵称泄露: {secret}"

    lg = summary["liveGame"]
    assert lg["aliveCount"] == {"myTeam": 2, "enemyTeam": 0}
    assert lg["mapTerrain"] == "海克斯峡谷"

    # 验证小兵补刀推塔归属、三路战线与破水晶倒计时（1500+300-1625 = 175秒）
    assert lg["objectivesSummary"]["myTurrets"] == 3, lg["objectivesSummary"]
    assert lg["objectivesSummary"]["myInhibsTaken"] == 1, lg["objectivesSummary"]
    assert lg["laneStructures"]["enemyFrontline"] == {
        "上路": "一塔",
        "中路": "门牙塔(水晶已破)",
        "下路": "一塔",
    }, lg["laneStructures"]
    assert lg["laneStructures"]["downInhibitors"][0]["respawnsInSec"] == 175

    # 验证玩家蓝量、技能等级、视野装备与对位差
    lp = lg["localPlayer"]
    assert lp["health"]["pct"] == 72
    assert lp["resource"] == {"type": "MANA", "current": 180, "max": 1000, "pct": 18}
    assert lp["abilities"]["ultLearned"] is True and lp["abilities"]["R"] == 2
    assert lp["visionGear"] == {"trinket": "神谕透镜", "hasControlWard": True}
    assert lp["laneMatchup"]["opponent"] == "影流之主" and lp["laneMatchup"]["levelDiff"] == -1

    # 验证 26.x 当前赛季野怪刷新时间轴（08:00 巢虫、15:00 先锋、20:00 男爵）
    early_timers = server.objective_timers(420.0, [])  # 07:00
    t_map = {t["name"]: t["spawnsInSec"] for t in early_timers}
    assert t_map["虚空巢虫"] == 60, t_map     # 08:00 首刷
    assert t_map["男爵"] == 780, t_map        # 20:00 首刷
    mid_timers = server.objective_timers(780.0, [])    # 13:00
    assert any(t["name"] == "峡谷先锋" and t["spawnsInSec"] == 120 for t in mid_timers), mid_timers  # 15:00 首刷

    # 验证龙魂后远古巨龙计时与 tacticalAction 战术指令
    elder_timer = next(t for t in lg["objectiveTimers"] if t["name"] == "远古巨龙")
    assert elder_timer["spawnsInSec"] == 55
    assert len(lg["tacticalAction"]) >= 1, lg["tacticalAction"]


def test_champ_select_and_match_matching() -> None:
    dragon.ensure_champs()
    cs = server.normalize_champ_select({
        "timer": {"phase": "FINALIZATION", "adjustedTimeLeftInPhase": 15000},
        "localPlayerCellId": 2,
        "myTeam": [
            {"cellId": 0, "championId": 122, "assignedPosition": "top", "spell1Id": 4, "spell2Id": 12},
            {"cellId": 1, "championId": 64, "assignedPosition": "jungle", "spell1Id": 4, "spell2Id": 14},
            {"cellId": 2, "championId": 238, "assignedPosition": "middle", "spell1Id": 4, "spell2Id": 14},
            {"cellId": 3, "championId": 222, "assignedPosition": "bottom", "spell1Id": 4, "spell2Id": 7},
            {"cellId": 4, "championId": 555, "assignedPosition": "utility", "spell1Id": 4, "spell2Id": 14},
        ],
        "theirTeam": [{"cellId": 5, "championId": 103, "assignedPosition": "middle"}],
        "bans": {"myTeamBans": [157], "theirTeamBans": [350]},
        "actions": [[{"type": "pick", "actorCellId": 2, "championId": 238, "completed": False, "isInProgress": True}]],
    })
    warnings = cs["teamCheck"]["warnings"]
    assert any("惩戒" in w for w in warnings), warnings
    assert any("菜刀队" in w for w in warnings), warnings
    assert cs["myTurnAction"] == "pick"
    assert cs["myPositionZh"] == "中单"
    assert cs["laneOpponentChampion"] is not None

    fake_game = {
        "gameId": 987654,
        "queueId": 420,
        "gameMode": "CLASSIC",
        "gameDuration": 1820,
        "participantIdentities": [
            {"participantId": 1, "player": {"puuid": "stranger-puuid", "summonerId": 111}},
            {"participantId": 7, "player": {"puuid": "my-real-puuid", "summonerId": 777}},
        ],
        "participants": [
            {"participantId": 1, "championId": 54, "spell1Id": 4, "spell2Id": 12, "stats": {"win": False, "kills": 0, "deaths": 10, "assists": 1}},
            {"participantId": 7, "championId": 103, "spell1Id": 4, "spell2Id": 14, "stats": {"win": True, "kills": 12, "deaths": 2, "assists": 9, "item0": 3020}},
        ],
    }
    picked = server._find_match_participant(fake_game, "my-real-puuid", 777)
    norm = server.normalize_match(fake_game, picked)
    assert norm["championId"] == 103 and norm["result"] == "win"

    # 验证敌方挂机重开局（LCU 底层常把未重开方 stats.win 置为 True，必须优先按重开判定而非胜利）
    remake_enemy_raw = {
        "gameId": 11621267790,
        "queueId": 420,
        "gameMode": "CLASSIC",
        "gameDuration": 75,
        "gameCreation": 1798600000000,
        "participantIdentities": [
            {"participantId": 1, "player": {"puuid": "enemy-puuid", "summonerId": 101}},
            {"participantId": 6, "player": {"puuid": "my-real-puuid", "summonerId": 777}},
        ],
        "participants": [
            {
                "participantId": 1,
                "teamId": 100,
                "championId": 41,
                "stats": {"win": False, "gameEndedInEarlySurrender": True, "teamEarlySurrendered": True},
            },
            {
                "participantId": 6,
                "teamId": 200,
                "championId": 64,
                "stats": {"win": True, "gameEndedInEarlySurrender": True, "teamEarlySurrendered": False},
            },
        ],
    }
    picked_rmk = server._find_match_participant(remake_enemy_raw, "my-real-puuid", 777)
    norm_rmk = server.normalize_match(remake_enemy_raw, picked_rmk)
    assert norm_rmk["result"] == "remake", norm_rmk

    orig_lcu_get = server.lcu_get
    try:
        def _fake_remake_lcu(path: str):
            if path == "/lol-gameflow/v1/gameflow-phase":
                return True, "EndOfGame", None
            if path == "/lol-summoner/v1/current-summoner":
                return True, {"puuid": "my-real-puuid", "summonerId": 777}, None
            if "/matches" in path:
                return True, {"games": {"games": [{"gameId": 11621267790, "gameMode": "CLASSIC"}]}}, None
            if path == "/lol-match-history/v1/games/11621267790":
                return True, remake_enemy_raw, None
            if "/game-timelines/" in path:
                return True, {"frames": []}, None
            return False, None, "not_mocked"

        server.lcu_get = _fake_remake_lcu
        rep_enemy_rmk = server.get_last_game_report()["lastGame"]
        assert rep_enemy_rmk["result"] == "重开" and rep_enemy_rmk["isRemake"] is True, rep_enemy_rmk
        assert rep_enemy_rmk["remakeReason"] == "敌方少人重开", rep_enemy_rmk
    finally:
        server.lcu_get = orig_lcu_get


def test_three_tier_proactive_modes_and_engines() -> None:
    import voice_coach as vc
    from doubao_coach import DoubaoCoach

    # 1) 旧版 config 布尔值向后兼容迁移验证
    assert vc.normalize_coach_mode(None, False) == "passive"
    assert vc.normalize_coach_mode(None, True) == "balanced"
    assert vc.normalize_coach_mode("active", False) == "active"

    # 2) 音频增益与豆包压缩保留新增战术字段
    tone = vc.synth_tone_pcm16(880.0, 20, 20000)
    assert len(vc.scale_pcm16(tone, 3.0)) == len(tone)

    huge_state = {
        "phase": "in_game",
        "liveGame": {
            "gameTimeText": "22:10",
            "tacticalAction": ["进攻窗口：场上5打3，男爵已在场，优先动资源"],
            "laneStructures": {"enemyFrontline": {"上路": "一塔", "中路": "二塔", "下路": "一塔"}},
            "localPlayer": {
                "championName": "九尾妖狐",
                "combatStats": {"attackDamage": 80, "abilityPower": 420},
                "items": [{"itemId": 6655, "name": "卢登的伙伴", "slot": i} for i in range(6)],
            },
            "teams": [
                {
                    "side": "blue",
                    "relation": "myTeam",
                    "players": [
                        {
                            "championName": f"英雄{p}",
                            "position": "MIDDLE",
                            "positionZh": "中单",
                            "score": {"kills": 5, "deaths": 3, "assists": 8, "creepScore": 220, "visionScore": 35},
                            "items": [{"itemId": 3000 + i, "name": f"测试长名字传说装备第{i}号", "slot": i} for i in range(6)],
                            "summonerSpells": {"spell1": "闪现", "spell2": "传送"},
                        }
                        for p in range(5)
                    ],
                },
                {
                    "side": "red",
                    "relation": "enemyTeam",
                    "players": [
                        {
                            "championName": f"敌方英雄{p}",
                            "position": "TOP",
                            "positionZh": "上单",
                            "score": {"kills": 4, "deaths": 5, "assists": 6, "creepScore": 200, "visionScore": 25},
                            "items": [{"itemId": 4000 + i, "name": f"敌方测试长名字传说装备第{i}号", "slot": i} for i in range(6)],
                            "summonerSpells": {"spell1": "闪现", "spell2": "点燃"},
                        }
                        for p in range(5)
                    ],
                },
            ],
            "recentEvents": [{"timeText": "21:50", "type": "ChampionKill", "actorChampion": "九尾妖狐(我方)", "targetChampion": "影流之主(敌方)"} for _ in range(10)],
        },
    }
    compacted = DoubaoCoach._compact_state(huge_state)
    assert len(compacted) <= 2200, len(compacted)
    parsed = json.loads(compacted.split("\n[本局英雄技能冷却]")[0])
    assert parsed["live"]["call"][0].startswith("进攻窗口"), parsed

    slim_compacted = vc.compact_state_for_llm(huge_state, slim_proactive=True)
    assert len(slim_compacted) <= 850, len(slim_compacted)
    assert "myTeam" not in json.loads(slim_compacted)["live"]

    # 3) 语音会话仅暴露 3 个按需查询工具，省掉 80%+ Schema 常驻开销
    vtools = vc.openai_tools()
    assert {t["name"] for t in vtools} == {"get_current_items", "get_champion_info", "get_recent_match"}, vtools
    filtered_shop = dragon.shop_items(query="护甲")
    assert 1 <= filtered_shop["count"] < 60, filtered_shop["count"]

    orig_call = vc.call_tool

    async def _verify_modes() -> None:
        # --- A. 被动档（passive）：开局不打扰、龙刷不打扰、退局重置连接但绝不触发赛后自动复盘 ---
        t_passive = vc.ProactiveTracker(mode="passive")
        base_live_state = {
            "phase": "in_game",
            "liveGame": {
                "gameTimeSec": 1220,
                "gameTimeText": "20:20",
                "aliveCount": {"myTeam": 5, "enemyTeam": 5},
                "laneStructures": {"enemyFrontline": {"上路": "一塔", "中路": "一塔", "下路": "一塔"}, "enemyOuterTurretsStanding": ["上路", "中路", "下路"]},
                "localPlayer": {"championName": "九尾妖狐", "positionZh": "中单", "isDead": False, "respawnTimerSec": 0, "health": {"pct": 80}, "economy": {"currentGold": 1800, "itemsGold": 5000}},
                "economySummary": {"mostFedEnemy": {"championName": "影流之主", "itemsGold": 5200}},
                "objectiveTimers": [{"name": "男爵", "spawnsInSec": 50, "spawnsInText": "00:50", "lastKilledSec": -1}],
                "teams": [{"relation": "enemyTeam", "players": []}],
            },
        }
        vc.call_tool = lambda name, args=None: base_live_state
        p1 = await t_passive.poll(can_speak=True, log=lambda m: None)
        assert p1["prompt"] is None and t_passive.was_in_game is True

        vc.call_tool = lambda name, args=None: {"phase": "post_game", "liveGame": None}
        await t_passive.poll(can_speak=True, log=lambda m: None)
        p_exit = await t_passive.poll(can_speak=True, log=lambda m: None)
        assert p_exit["reset_ws"] is True and t_passive.review_pending is False

        vc.call_tool = lambda name, args=None: {"phase": "post_game", "lastGame": {"gameId": 999, "endedAt": "01:00", "endedMinutesAgo": 1}}
        p_after = await t_passive.poll(can_speak=True, log=lambda m: None)
        assert p_after["prompt"] is None, "被动档严禁主动问赛后复盘"

        # --- B. 均衡档（balanced）：开局方针 → 资源刷新提醒 → 团战人数优势进攻令 → 退局赛后复盘 ---
        t_bal = vc.ProactiveTracker(mode="balanced")
        vc.call_tool = lambda name, args=None: base_live_state
        b1 = await t_bal.poll(can_speak=True, log=lambda m: None)
        assert b1["prompt"] and "分路任务" in b1["prompt"], b1

        t_bal.last_speak = 0.0
        b2 = await t_bal.poll(can_speak=True, log=lambda m: None)
        assert b2["prompt"] and "男爵" in b2["prompt"] and "1800" in b2["prompt"], b2

        # 下一帧打出 5 打 2 人数优势 → 均衡档也必须触发进攻指令
        t_bal.last_speak = 0.0
        adv_state = json.loads(json.dumps(base_live_state))
        adv_state["liveGame"]["gameTimeSec"] = 1265
        adv_state["liveGame"]["aliveCount"] = {"myTeam": 5, "enemyTeam": 2}
        adv_state["liveGame"]["objectiveTimers"] = [{"name": "男爵", "spawnsInSec": 0, "spawnsInText": "已刷新/在场"}]
        vc.call_tool = lambda name, args=None: adv_state
        b3 = await t_bal.poll(can_speak=True, log=lambda m: None)
        assert b3["prompt"] and "5打2" in b3["prompt"] and "男爵" in b3["prompt"], b3

        vc.call_tool = lambda name, args=None: {"phase": "post_game", "liveGame": None}
        await t_bal.poll(can_speak=True, log=lambda m: None)
        b_exit = await t_bal.poll(can_speak=True, log=lambda m: None)
        assert b_exit["reset_ws"] is True and t_bal.review_pending is True

        def _post_game_mock(name, args=None):
            if name == "get_last_game_report":
                return {"phase": "post_game", "lastGame": {"gameId": 556677, "endedAt": "01:30", "endedMinutesAgo": 1}}
            return {"phase": "post_game", "liveGame": None}

        vc.call_tool = _post_game_mock
        b_rev = await t_bal.poll(can_speak=True, log=lambda m: None)
        assert b_rev["prompt"] and "赛后复盘" in b_rev["prompt"] and t_bal.review_pending is False

        # 重开局退局测试：严禁开口念 0:0 / 小龙先锋 / 经济差复盘，必须静默跳过并记入已处理 gameId
        t_rmk = vc.ProactiveTracker(mode="balanced")
        vc.call_tool = lambda name, args=None: base_live_state
        await t_rmk.poll(can_speak=True, log=lambda m: None)
        vc.call_tool = lambda name, args=None: {"phase": "post_game", "liveGame": None}
        await t_rmk.poll(can_speak=True, log=lambda m: None)
        await t_rmk.poll(can_speak=True, log=lambda m: None)
        assert t_rmk.review_pending is True
        rmk_logs: list[str] = []
        remake_report = {
            "phase": "post_game",
            "lastGame": {
                "gameId": 11621267790,
                "endedAt": "11:09",
                "endedMinutesAgo": 1,
                "durationText": "01:15",
                "result": "重开",
                "isRemake": True,
                "remakeReason": "我方少人重开",
                "teamScore": "0:0",
                "me": {"champion": "流光镜影"},
                "objectives": {},
                "goldDiff": {},
            },
        }
        vc.call_tool = lambda name, args=None: remake_report if name == "get_last_game_report" else {"phase": "post_game", "liveGame": None}
        rmk_res = await t_rmk.poll(can_speak=True, log=rmk_logs.append)
        assert rmk_res["prompt"] is None, f"重开局严禁开口自动复盘: {rmk_res}"
        assert t_rmk.review_pending is False and t_rmk.last_reviewed_game == 11621267790
        assert any("我方少人重开" in line and "无需复盘" in line for line in rmk_logs), rmk_logs

        # 重开局快照压缩测试：玩家主动按键时也不灌入 0:0 比分与空龙塔字段
        rmk_compact = json.loads(vc.compact_state_for_llm(remake_report))
        assert rmk_compact["lastGame"]["result"] == "重开"
        assert "objectives" not in rmk_compact["lastGame"] and "goldDiff" not in rmk_compact["lastGame"], rmk_compact

        # --- C. 主动档（active）：灰屏买装与路线 → 破一塔转线指令 → 防恋战撤退 → 空窗期主动罗盘 ---
        t_act = vc.ProactiveTracker(mode="active")
        s0 = json.loads(json.dumps(base_live_state))
        s0["liveGame"]["objectiveTimers"] = [{"name": "男爵", "spawnsInSec": 180, "spawnsInText": "03:00"}]
        vc.call_tool = lambda name, args=None: s0
        a1 = await t_act.poll(can_speak=True, log=lambda m: None)
        assert a1["prompt"] and "对局刚开始" in a1["prompt"]

        # 玩家刚阵亡进入 28 秒灰屏 → 立即触发灰屏买装与出门路线指导
        t_act.last_speak = 0.0
        s_dead = json.loads(json.dumps(s0))
        s_dead["liveGame"]["gameTimeSec"] = 1240
        s_dead["liveGame"]["localPlayer"]["isDead"] = True
        s_dead["liveGame"]["localPlayer"]["respawnTimerSec"] = 28
        vc.call_tool = lambda name, args=None: s_dead
        a_dead = await t_act.poll(can_speak=True, log=lambda m: None)
        assert a_dead["prompt"] and "灰屏" in a_dead["prompt"], a_dead

        # 玩家复活并拔掉所在中路一塔 → 立即触发转线换塔指令
        t_act.last_speak = 0.0
        s_t1 = json.loads(json.dumps(s0))
        s_t1["liveGame"]["gameTimeSec"] = 1290
        s_t1["liveGame"]["laneStructures"]["enemyFrontline"]["中路"] = "二塔"
        s_t1["liveGame"]["laneStructures"]["enemyOuterTurretsStanding"] = ["上路", "下路"]
        vc.call_tool = lambda name, args=None: s_t1
        a_rot = await t_act.poll(can_speak=True, log=lambda m: None)
        assert a_rot["prompt"] and "中路敌方一塔刚拔掉" in a_rot["prompt"] and "上路" in a_rot["prompt"], a_rot

        # 敌方曾阵亡 2 人，下一帧 2 人复活剩余 6 秒且玩家残血 → 立即触发防恋战撤退
        t_act.last_speak = 0.0
        s_pre_rev = json.loads(json.dumps(s_t1))
        s_pre_rev["liveGame"]["gameTimeSec"] = 1320
        s_pre_rev["liveGame"]["teams"] = [{"relation": "enemyTeam", "players": [
            {"championName": "影流之主", "isDead": True, "respawnTimerSec": 18},
            {"championName": "盲僧", "isDead": True, "respawnTimerSec": 16},
        ]}]
        vc.call_tool = lambda name, args=None: s_pre_rev
        await t_act.poll(can_speak=False, log=lambda m: None)  # 更新基线

        s_rev_soon = json.loads(json.dumps(s_pre_rev))
        s_rev_soon["liveGame"]["gameTimeSec"] = 1330
        s_rev_soon["liveGame"]["localPlayer"]["health"]["pct"] = 45
        s_rev_soon["liveGame"]["teams"][0]["players"][0]["respawnTimerSec"] = 6
        s_rev_soon["liveGame"]["teams"][0]["players"][1]["respawnTimerSec"] = 5
        vc.call_tool = lambda name, args=None: s_rev_soon
        a_overstay = await t_act.poll(can_speak=True, log=lambda m: None)
        assert a_overstay["prompt"] and "10 秒内复活" in a_overstay["prompt"], a_overstay

        # 中后期 90 秒无对话空窗期 → 触发场边主教练主动指路（且同一平静期不重复空烧第二次）
        t_act.last_speak = -100.0
        t_act.last_user_activity = -100.0
        s_quiet = json.loads(json.dumps(s_t1))
        s_quiet["liveGame"]["gameTimeSec"] = 1450
        s_quiet["liveGame"]["localPlayer"]["economy"]["currentGold"] = 600
        vc.call_tool = lambda name, args=None: s_quiet
        a_compass = await t_act.poll(can_speak=True, log=lambda m: None)
        assert a_compass["prompt"] and "场边主教练" in a_compass["prompt"], a_compass
        assert a_compass.get("slim") is True

        # 战局无任何新变化时，哪怕再过 100 秒也不对空气复读第二次罗盘
        t_act.last_speak = -100.0
        s_quiet2 = json.loads(json.dumps(s_quiet))
        s_quiet2["liveGame"]["gameTimeSec"] = 1550
        vc.call_tool = lambda name, args=None: s_quiet2
        a_compass_repeat = await t_act.poll(can_speak=True, log=lambda m: None)
        assert a_compass_repeat["prompt"] is None, "无战事变化时罗盘不应重复空烧 Token"

        # 训练模式（PRACTICETOOL）作弊加 40000 金币时，绝不催花钱、绝不跑空窗罗盘
        t_prac = vc.ProactiveTracker(mode="active")
        s_prac = json.loads(json.dumps(s_t1))
        s_prac["liveGame"]["gameMode"] = "PRACTICETOOL"
        s_prac["liveGame"]["gameTimeSec"] = 900
        s_prac["liveGame"]["localPlayer"]["economy"]["currentGold"] = 40000
        vc.call_tool = lambda name, args=None: s_prac
        await t_prac.poll(can_speak=True, log=lambda m: None)  # 消化开局问候
        t_prac.last_speak = -200.0
        t_prac.last_user_activity = -200.0
        await t_prac.poll(can_speak=True, log=lambda m: None)
        p_prac_check = await t_prac.poll(can_speak=True, log=lambda m: None)
        assert p_prac_check["prompt"] is None, f"训练模式不应空烧催回城或罗盘: {p_prac_check}"

        # 会话历史滑窗与一次性工具/触发词自动清理验证
        dummy_coach = vc.VoiceCoach("test-dummy", coach_mode="active", log=lambda m: None)
        deleted_ids: list[str] = []

        async def _fake_send(payload: dict) -> None:
            if payload.get("type") == "conversation.item.delete":
                deleted_ids.append(payload["item_id"])

        dummy_coach._send = _fake_send  # type: ignore[method-assign]
        dummy_coach._transient_item_ids.extend(["proactive_trig_000001", "tool_out_000002"])
        for idx in range(9):
            dummy_coach._track_dialogue_item(f"dlg_{idx}")
        await dummy_coach._on_response_done({"response": {"output": []}})
        assert "proactive_trig_000001" in deleted_ids and "tool_out_000002" in deleted_ids
        assert len(dummy_coach._dialogue_item_ids) == vc.MAX_DIALOGUE_ITEMS
        assert "dlg_0" in deleted_ids and "dlg_2" in deleted_ids

    try:
        asyncio.run(_verify_modes())
    finally:
        vc.call_tool = orig_call

    # 5) 上传前 API 密钥安全扫描门禁校验
    import scripts.prepublish_check as sec_gate
    sec_errors = sec_gate.scan_git_workspace()
    assert not sec_errors, f"检测到敏感信息风险: {sec_errors}"


def test_combat_lock_build_plan_roles_and_log_persistence() -> None:
    import tempfile
    from pathlib import Path
    import voice_coach as vc

    # A. 禁说「好的」与禁提已删「秒表」写入三家共用底座指令
    inst = vc.build_instructions("复杂", voice="coral", has_tools=True)
    assert "严禁出现“好的”二字" in inst and "秒表/完美时机" in inst, inst
    assert "『稳住节奏』" in inst and "『给XX路施压』" in inst, inst

    # B. 本地对话日志落盘与密钥自动脱敏
    with tempfile.TemporaryDirectory() as tmpd:
        fake_tok = "sk-" + ("dummy" * 4)
        lp = vc.append_runtime_log(f"你: 你怎么看出来他有点肥？ {fake_tok}", log_dir=Path(tmpd))
        assert lp is not None and lp.exists()
        txt = lp.read_text(encoding="utf-8")
        assert "你怎么看出来他有点肥" in txt and fake_tok not in txt and "***REDACTED***" in txt, txt

    # C. 赛后 5 人位置消歧：无惩戒游走上单潘森不得占打野位，带工资装的芮尔/牛头必须识别为辅助
    enemy_parts = [
        {"participantId": 6, "spell1Id": 4, "spell2Id": 14, "timeline": {"lane": "JUNGLE", "role": "NONE"}, "stats": {"totalMinionsKilled": 124}},
        {"participantId": 7, "spell1Id": 4, "spell2Id": 11, "timeline": {"lane": "JUNGLE", "role": "NONE"}, "stats": {"neutralMinionsKilled": 147}},
        {"participantId": 8, "spell1Id": 4, "spell2Id": 14, "timeline": {"lane": "MIDDLE", "role": "SOLO"}, "stats": {"totalMinionsKilled": 225}},
        {"participantId": 9, "spell1Id": 4, "spell2Id": 7, "timeline": {"lane": "BOTTOM", "role": "DUO_CARRY"}, "stats": {"totalMinionsKilled": 152}},
        {"participantId": 10, "spell1Id": 4, "spell2Id": 3, "timeline": {"lane": "BOTTOM", "role": "DUO_SUPPORT"}, "stats": {"item0": 3877, "totalMinionsKilled": 23}},
    ]
    resolved = server._resolve_match_team_positions(enemy_parts)
    assert resolved == {6: "TOP", 7: "JUNGLE", 8: "MIDDLE", 9: "BOTTOM", 10: "UTILITY"}, resolved

    # D. 背包散件连贯合成锁定：诺手包里已有 钢铁印章(3133/1100g)+十字镐(1037)+考尔菲德的战锤(3133/1050g) 时必须死锁合成死亡之舞
    recipes = dragon.item_recipe_map()
    name_to_id = {v["name"]: k for k, v in recipes.items()}
    bag = [
        {"itemId": name_to_id["挺进破坏者"], "name": "挺进破坏者", "slot": 0},
        {"itemId": name_to_id["水银之靴"], "name": "水银之靴", "slot": 1},
        {"itemId": name_to_id["钢铁印章"], "name": "钢铁印章", "slot": 2},
        {"itemId": name_to_id["十字镐"], "name": "十字镐", "slot": 3},
        {"itemId": name_to_id["考尔菲德的战锤"], "name": "考尔菲德的战锤", "slot": 4},
    ]
    plan = meta_sync.plan_coherent_build(
        "诺克萨斯之手",
        "打野",
        bag,
        [{"championName": "沙漠玫瑰", "itemsGold": 14000}, {"championName": "离群之刺", "itemsGold": 11000}],
    )
    assert "锁定在合:死亡之舞" in plan and "差275g合成" in plan and "要魔抗出:自然之力" in plan, plan

    # E. 大逆风(-6400金)打野诺手：非龙魂小龙刷前绝不叫他去小龙坑埋伏或推兵线，必须建议放龙换发育
    tips_def = server.build_tactical_guidance(
        game_time_sec=1100,
        local_player={"positionZh": "打野", "level": 13, "isDead": False, "economy": {"currentGold": 800}, "health": {"pct": 85}},
        my_players=[],
        enemy_players=[{"championName": "离群之刺", "isDead": False, "positionZh": "中单"}],
        alive_count={"myTeam": 5, "enemyTeam": 4},
        objective_timers_list=[{"name": "小龙", "spawnsInSec": 50, "spawnsInText": "00:50"}],
        lane_structures={"enemyOuterTurretsStanding": ["下路"]},
        economy_summary={"teamItemsGoldDiff": -6400, "mostFedEnemy": {"championName": "离群之刺", "level": 16, "itemsGold": 12000}},
        objectives_summary={"enemyDragons": 1, "myDragons": 1, "dragonSoulClaimed": False},
    )
    joined_tips = " ".join(tips_def)
    assert "放龙" in joined_tips or "放掉" in joined_tips, tips_def
    assert "推完眼前兵线" not in joined_tips, tips_def

    # F. 正在打架掉血时（in_combat），严禁触发残血/巨款催回城！脱战稳定后才允许提醒
    orig_call = vc.call_tool
    try:
        async def _check_combat_lock() -> None:
            tr = vc.ProactiveTracker(mode="active")
            f1 = {
                "phase": "in_game",
                "liveGame": {
                    "gameMode": "CLASSIC",
                    "gameTimeSec": 600,
                    "gameTimeText": "10:00",
                    "aliveCount": {"myTeam": 5, "enemyTeam": 5},
                    "economySummary": {"teamItemsGoldDiff": 0, "mostFedEnemy": {"championName": "盲僧", "level": 8, "itemsGold": 3200}},
                    "objectivesSummary": {"enemyDragons": 0, "myDragons": 0},
                    "laneStructures": {"enemyFrontline": {"上路": "一塔", "中路": "一塔", "下路": "一塔"}, "enemyOuterTurretsStanding": ["中路"], "downInhibitors": []},
                    "objectiveTimers": [],
                    "localPlayer": {"championName": "诺克萨斯之手", "positionZh": "打野", "level": 8, "isDead": False, "health": {"pct": 75}, "economy": {"currentGold": 2500, "itemsGold": 3100}, "score": {"kills": 2, "deaths": 1, "assists": 1, "creepScore": 70}},
                    "teams": [{"relation": "enemyTeam", "players": [{"championName": "盲僧", "isDead": False}]}],
                    "recentEvents": [],
                },
            }
            vc.call_tool = lambda name, args=None: f1
            await tr.poll(can_speak=True, log=lambda m: None)  # 开局问候
            tr.last_speak = -200.0
            # 帧2：正在激烈打架，血量从 75% 暴跌到 20%，且刚发生击杀事件 → 必须挂起交战锁，严禁催回城！
            f2 = json.loads(json.dumps(f1))
            f2["liveGame"]["gameTimeSec"] = 604
            f2["liveGame"]["localPlayer"]["health"]["pct"] = 20
            f2["liveGame"]["recentEvents"] = [{"type": "ChampionKill", "timeSec": 602}]
            vc.call_tool = lambda name, args=None: f2
            r_fight1 = await tr.poll(can_speak=True, log=lambda m: None)
            f2["liveGame"]["gameTimeSec"] = 608
            r_fight2 = await tr.poll(can_speak=True, log=lambda m: None)
            assert r_fight1["prompt"] is None and r_fight2["prompt"] is None, f"打架中途严禁瞎叫回城: {r_fight1} / {r_fight2}"

        asyncio.run(_check_combat_lock())
    finally:
        vc.call_tool = orig_call

    # G. 2999 装备价格必须取商店完整总价而非合成差价（挺进破坏者 raw.price=750 -> 实际总价 >=3000）
    stride_norm = server.normalize_live_item({"itemID": 6631, "displayName": "挺进破坏者", "price": 750, "count": 1, "slot": 0}, 0)
    assert stride_norm and stride_norm["totalPrice"] >= 3000, stride_norm

    # H. 新版地图物件名未匹配旧数字后缀（tier="防御塔"）时，按上/中/下外塔到内塔物理顺序精准递进，绝不失明报假一塔
    tower_evs = [
        {"type": "TurretKilled", "timeSec": 760, "structure": {"kind": "防御塔", "tier": "防御塔", "lane": "上路", "ownerSide": "enemyTeam"}},
        {"type": "TurretKilled", "timeSec": 890, "structure": {"kind": "防御塔", "tier": "防御塔", "lane": "中路", "ownerSide": "enemyTeam"}},
        {"type": "TurretKilled", "timeSec": 960, "structure": {"kind": "防御塔", "tier": "防御塔", "lane": "下路", "ownerSide": "enemyTeam"}},
        {"type": "TurretKilled", "timeSec": 1080, "structure": {"kind": "防御塔", "tier": "防御塔", "lane": "中路", "ownerSide": "enemyTeam"}},
    ]
    ls = server.summarize_lane_structures(1150.0, tower_evs)
    assert ls["enemyOuterTurretsStanding"] == [], ls
    assert ls["enemyFrontline"] == {"上路": "二塔", "中路": "高地塔", "下路": "二塔"}, ls
    assert ls["destroyedEnemyTurrets"] == {"上路": ["一塔"], "中路": ["一塔", "二塔"], "下路": ["一塔"]}, ls

    # I. 三件套诺手（挺进+反甲+亡板）绝不倒退推第一件穿甲幽梦，且时间刺客识别为法伤、明确列出真魔抗自然之力与棘刺背心无魔抗提示
    three_items_bag = [
        {"itemId": name_to_id["挺进破坏者"], "name": "挺进破坏者", "slot": 0},
        {"itemId": name_to_id["荆棘之甲"], "name": "荆棘之甲", "slot": 1},
        {"itemId": name_to_id["亡者的板甲"], "name": "亡者的板甲", "slot": 2},
        {"itemId": name_to_id["轻灵之靴"], "name": "轻灵之靴", "slot": 3},
    ]
    ekko_ap = [{"championName": "时间刺客", "itemsGold": 8500, "items": [{"itemId": name_to_id["影焰"], "name": "影焰"}]}]
    late_plan = meta_sync.plan_coherent_build("诺克萨斯之手", "打野", three_items_bag, ekko_ap)
    assert "常规下一件:幽梦之灵" not in late_plan, late_plan
    assert "防法伤" in late_plan and "要魔抗出:" in late_plan and "棘刺背心是纯护甲无魔抗" in late_plan, late_plan

    # J. 玩家赛后刚按键提问时，自动赛后复盘必须礼让不抢话，杜绝 active response 撞车报错
    tr_post = vc.ProactiveTracker(mode="active")
    tr_post.review_pending = True
    tr_post.notify_user_activity()
    orig_c2 = vc.call_tool
    try:
        vc.call_tool = lambda name, args=None: {"phase": "post_game", "liveGame": None}
        r_yield = asyncio.run(tr_post.poll(can_speak=True, log=lambda m: None))
        assert r_yield["prompt"] is None, f"玩家刚提问后 18 秒内自动复盘严禁插嘴撞车: {r_yield}"
    finally:
        vc.call_tool = orig_c2


if __name__ == "__main__":
    test_meta_sync_selective_filtering()
    test_2999_live_game_enrichment_structures_and_privacy()
    test_champ_select_and_match_matching()
    test_three_tier_proactive_modes_and_engines()
    test_combat_lock_build_plan_roles_and_log_persistence()
    print("ALL_UPGRADE_TESTS_PASSED")
