"""全面回归自测：2999 实时数据增强、脱敏英雄归属、龙魂/远古龙/先锋/男爵计时、BP 体检、本人战绩匹配、音频增益与主动巡检。"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.lol_coach_mcp import dragon, server  # noqa: E402


def test_2999_live_game_enrichment_and_privacy() -> None:
    # 构造带真实召唤师昵称、4条小龙触发龙魂、以及12条团战击杀刷屏后的 2999 原始数据
    events = [
        {"EventID": 1, "EventName": "DragonKill", "EventTime": 330.0, "KillerName": "SecretPlayerMe#CN1", "DragonType": "Fire"},
        {"EventID": 2, "EventName": "DragonKill", "EventTime": 660.0, "KillerName": "SecretAllyJg", "DragonType": "Water"},
        {"EventID": 3, "EventName": "DragonKill", "EventTime": 990.0, "KillerName": "SecretAllyJg", "DragonType": "Earth"},
        {"EventID": 4, "EventName": "DragonKill", "EventTime": 1320.0, "KillerName": "SecretAllyJg", "DragonType": "Hextech"},
    ]
    # 追加 12 条团战击杀事件（旧版截断 8 条会导致小龙刷新事件丢失）
    for idx in range(12):
        events.append({
            "EventID": 10 + idx,
            "EventName": "ChampionKill",
            "EventTime": 1350.0 + idx * 5,
            "KillerName": "SecretPlayerMe#CN1",
            "VictimName": "SecretEnemyMid#KR1",
            "Assisters": ["SecretAllyJg"],
        })

    raw_2999 = {
        "gameData": {"gameTime": 1625.0, "mapName": "Map11", "gameMode": "CLASSIC"},
        "activePlayer": {
            "riotId": "SecretPlayerMe#CN1",
            "summonerName": "SecretPlayerMe",
            "level": 14,
            "currentGold": 1850.6,
            "championStats": {
                "currentHealth": 1420.4,
                "maxHealth": 1980.0,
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
                    {"itemID": 3340, "displayName": "侦查守卫", "price": 0, "count": 1, "slot": 6},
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
    # 模拟 get_live_game_summary 的脱敏总输出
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
    # 1) 隐私铁律：任何玩家昵称/RiotId 绝不能出现在输出里
    for secret in ("SecretPlayerMe", "SecretAllyJg", "SecretEnemyMid", "#CN1", "#KR1"):
        assert secret not in dumped, f"检测到隐私昵称泄露: {secret}"

    lg = summary["liveGame"]
    # 2) 存活统计与复活秒数
    assert lg["aliveCount"] == {"myTeam": 2, "enemyTeam": 0}, lg["aliveCount"]
    # 3) 经济差与头号威胁（我方 4000+3100=7100，敌方 5700，差值 +1400）
    eco = lg["economySummary"]
    assert eco["myTeamItemsGold"] == 7100, eco
    assert eco["enemyTeamItemsGold"] == 5700, eco
    assert eco["teamItemsGoldDiff"] == 1400, eco
    assert eco["mostFedEnemy"]["itemsGold"] == 5700, eco
    assert lg["localPlayer"]["economy"] == {"currentGold": 1851, "itemsGold": 4000, "totalGold": 5851}
    assert lg["localPlayer"]["health"]["pct"] == 72
    assert lg["localPlayer"]["activeRunes"]["keystone"] == "电刑"

    # 4) 龙魂后自动切换远古巨龙（1320 + 360 = 1680，当前 1625 → 剩余 55 秒）且未被 12 条击杀刷屏挤掉
    assert lg["objectivesSummary"]["myDragons"] == 4
    assert lg["objectivesSummary"]["dragonSoulClaimed"] is True
    elder_timer = next(t for t in lg["objectiveTimers"] if t["name"] == "远古巨龙")
    assert elder_timer["spawnsInSec"] == 55, elder_timer

    # 5) 事件脱敏英雄归属可读
    last_ev = lg["recentEvents"][-1]
    assert last_ev["actor"] is None and last_ev["target"] is None
    assert "(我方)" in (last_ev["actorChampion"] or ""), last_ev
    assert "(敌方)" in (last_ev["targetChampion"] or ""), last_ev
    assert len(last_ev["assistChampions"]) == 1 and "(我方)" in last_ev["assistChampions"][0]


def test_champ_select_and_match_matching() -> None:
    dragon.ensure_champs()
    # 选人测试：5个纯物理英雄且无人带惩戒
    cs = server.normalize_champ_select({
        "timer": {"phase": "FINALIZATION", "adjustedTimeLeftInPhase": 15000},
        "localPlayerCellId": 2,
        "myTeam": [
            {"cellId": 0, "championId": 122, "assignedPosition": "top", "spell1Id": 4, "spell2Id": 12},     # 诺手
            {"cellId": 1, "championId": 64, "assignedPosition": "jungle", "spell1Id": 4, "spell2Id": 14},   # 盲僧漏带惩戒
            {"cellId": 2, "championId": 238, "assignedPosition": "middle", "spell1Id": 4, "spell2Id": 14},  # 劫
            {"cellId": 3, "championId": 222, "assignedPosition": "bottom", "spell1Id": 4, "spell2Id": 7},   # 金克丝
            {"cellId": 4, "championId": 555, "assignedPosition": "utility", "spell1Id": 4, "spell2Id": 14}, # 派克
        ],
        "theirTeam": [{"cellId": 5, "championId": 54}],
        "bans": {"myTeamBans": [157], "theirTeamBans": [350]},
        "actions": [],
    })
    warnings = cs["teamCheck"]["warnings"]
    assert any("惩戒" in w for w in warnings), warnings
    assert any("菜刀队" in w for w in warnings), warnings
    me = next(p for p in cs["myTeam"] if p["isLocalPlayer"])
    assert me["championName"] is not None
    assert me["spellsZh"] == ["闪现", "点燃"], me["spellsZh"]
    assert len(cs["bans"]["myTeamBansZh"]) == 1

    # 战绩本人匹配测试：本人在 participantId=7，绝不能错拿 1 号路人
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
    assert norm["championId"] == 103 and norm["result"] == "win", norm
    assert norm["score"]["kills"] == 12


def test_audio_and_engines() -> None:
    import voice_coach as vc
    from doubao_coach import DoubaoCoach

    # 1) 纯 Python 音频增益饱和防爆音（无 audioop 依赖，Python 3.11 ~ 3.14 通用）
    tone = vc.synth_tone_pcm16(880.0, 20, 20000)
    boosted = vc.scale_pcm16(tone, 3.0)
    assert len(boosted) == len(tone) and len(boosted) > 0

    # 2) 男/女音色人设匹配与工具开关
    inst_male = vc.build_instructions("复杂", voice="verse", has_tools=True)
    inst_doubao = vc.build_instructions("复杂", voice="zh_female_vv_jupiter_bigtts", has_tools=False)
    assert "男生" in inst_male and "get_current_items" in inst_male
    assert "年轻女生" in inst_doubao and "get_current_items" not in inst_doubao

    # 3) 豆包 RAG 超长 JSON 结构化压缩（绝不截断出非法残缺 JSON）
    huge_state = {
        "phase": "in_game",
        "liveGame": {
            "gameTimeText": "28:10",
            "localPlayer": {
                "championName": "九尾妖狐",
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
            "recentEvents": [{"timeText": "27:50", "type": "ChampionKill", "actorChampion": "九尾妖狐(我方)", "targetChampion": "影流之主(敌方)"} for _ in range(10)],
        },
    }
    compacted = DoubaoCoach._compact_state(huge_state)
    assert len(compacted) <= 3600
    json_part = compacted.split("\n[本局英雄技能冷却]")[0]
    parsed = json.loads(json_part)
    assert parsed["phase"] == "in_game"

    # 4) ProactiveTracker 状态机验证（进局问候 → 远古龙刷新提醒 → 连续两次退局重置会话 → 赛后自动复盘）
    tracker = vc.ProactiveTracker()
    orig_call = vc.call_tool

    async def _run_tracker_flow() -> None:
        state_in_game = {
            "phase": "in_game",
            "liveGame": {
                "gameTimeSec": 1625,
                "gameTimeText": "27:05",
                "localPlayer": {"championName": "九尾妖狐", "economy": {"currentGold": 1600}},
                "objectiveTimers": [{"name": "远古巨龙", "spawnsInSec": 55, "spawnsInText": "00:55", "lastKilledSec": 1320}],
            },
        }
        vc.call_tool = lambda name, args=None: state_in_game
        r1 = await tracker.poll(can_speak=True, log=lambda m: None)
        assert r1["prompt"] and "九尾妖狐" in r1["prompt"], r1

        tracker.last_speak = 0.0  # 快进冷却
        r2 = await tracker.poll(can_speak=True, log=lambda m: None)
        assert r2["prompt"] and "远古巨龙" in r2["prompt"] and "1600" in r2["prompt"], r2

        # 对局结束：连续两次确认后触发 reset_ws 和 review_pending
        vc.call_tool = lambda name, args=None: {"phase": "post_game", "liveGame": None}
        r3 = await tracker.poll(can_speak=True, log=lambda m: None)
        assert not r3["reset_ws"]
        r4 = await tracker.poll(can_speak=True, log=lambda m: None)
        assert r4["reset_ws"] is True and tracker.review_pending is True

        # 重连后拿到新战绩自动触发赛后复盘
        def _post_game_mock(name, args=None):
            if name == "get_last_game_report":
                return {"phase": "post_game", "lastGame": {"gameId": 556677, "endedAt": "01:30", "endedMinutesAgo": 1}}
            return {"phase": "post_game", "liveGame": None}

        vc.call_tool = _post_game_mock
        r5 = await tracker.poll(can_speak=True, log=lambda m: None)
        assert r5["prompt"] and "赛后复盘" in r5["prompt"] and tracker.review_pending is False

    try:
        asyncio.run(_run_tracker_flow())
    finally:
        vc.call_tool = orig_call


if __name__ == "__main__":
    test_2999_live_game_enrichment_and_privacy()
    test_champ_select_and_match_matching()
    test_audio_and_engines()
    print("ALL_UPGRADE_TESTS_PASSED")
