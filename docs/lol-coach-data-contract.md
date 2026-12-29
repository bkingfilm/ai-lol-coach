# LOL Coach Data Contract

目标：把 League Client API、Live Client Data API、战绩接口读到的原始数据，整理成稳定、最小、可解释的 JSON，再交给 AI 做教练分析。

原则：

- 只保留教练分析需要的数据，不保存完整原始接口响应。
- 不包含本地认证 token、lockfile 内容、客户端启动参数、机器路径。
- 所有阶段共用同一个顶层结构，缺失的数据用 `null` 或空数组表示。
- 英雄、装备、召唤师技能同时提供客户端原始 ID 与当前版本简体中文名映射，避免模型因记忆过时认错 ID。
- 对局中默认通过本机开放的 `127.0.0.1:2999`（Live Client Data API）读取完整实时状态；仅在加载界面（`loading`）或端口暂未就绪时退回 LCU 十人阵容兜底。

## Top Level

```json
{
  "schemaVersion": "0.1.0",
  "collectedAt": "2026-06-24T16:00:00+08:00",
  "source": {
    "client": "league-client",
    "region": "TENCENT",
    "locale": "zh_CN"
  },
  "phase": "none",
  "summoner": null,
  "lobby": null,
  "champSelect": null,
  "liveGame": null,
  "postGame": null,
  "recentMatches": [],
  "availability": {
    "leagueClientApi": true,
    "riotClientApi": true,
    "liveClientDataApi": false
  }
}
```

## Phase

`phase` 使用稳定枚举，避免直接依赖客户端返回字符串。

- `none`：客户端在线，但没有处于大厅、选人、游戏中或赛后。
- `lobby`：组队大厅。
- `champ_select`：选人阶段。
- `loading`：加载阶段。
- `in_game`：游戏中。
- `post_game`：赛后结算。
- `unknown`：接口返回了未映射状态。

客户端状态映射建议：

| League Client phase | Stable phase |
| --- | --- |
| None | none |
| Lobby | lobby |
| Matchmaking | lobby |
| ReadyCheck | lobby |
| ChampSelect | champ_select |
| GameStart | loading |
| InProgress | in_game |
| WaitingForStats | post_game |
| PreEndOfGame | post_game |
| EndOfGame | post_game |

## Summoner

```json
{
  "summonerId": 0,
  "puuidHash": "sha256:...",
  "displayName": "name",
  "level": 0,
  "profileIconId": 0
}
```

说明：

- `puuidHash` 后续实现时应使用哈希，不把原始 PUUID 交给 AI。
- `displayName` 可用于本机展示；如果要上传给远端 AI，默认应脱敏或置空。

## Lobby

```json
{
  "queueId": 420,
  "gameMode": "CLASSIC",
  "members": [
    {
      "summonerId": 0,
      "isLocalPlayer": true
    }
  ]
}
```

## Champ Select

```json
{
  "timer": {
    "phase": "BAN_PICK",
    "adjustedTimeLeftMs": 25000
  },
  "localPlayerCellId": 1,
  "myTeam": [
    {
      "cellId": 1,
      "isLocalPlayer": true,
      "championId": 0,
      "assignedPosition": "middle",
      "spell1Id": 4,
      "spell2Id": 14,
      "pickIntentChampionId": 0
    }
  ],
  "theirTeam": [
    {
      "cellId": 6,
      "championId": 0
    }
  ],
  "bans": {
    "myTeamBans": [0],
    "theirTeamBans": [0]
  },
  "actions": [
    {
      "type": "pick",
      "actorCellId": 1,
      "championId": 0,
      "completed": false,
      "isInProgress": true
    }
  ]
}
```

教练用途：

- 推荐英雄、禁用目标、符文/召唤师技能方向。
- 识别己方阵容缺口和对线风险。
- 不做自动选英雄、自动禁用、自动操作客户端。

## Live Game (`127.0.0.1:2999` 实时战局)

`get_live_game_summary` 在代码侧预计算好场上存活对比、双方成装经济差、头号肥点威胁、全资源刷新倒计时与脱敏后的事件英雄归属（绝不透传玩家召唤师名/Riot ID）：

```json
{
  "gameTimeSec": 600,
  "gameTimeText": "10:00",
  "aliveCount": {
    "myTeam": 5,
    "enemyTeam": 4
  },
  "economySummary": {
    "myTeamItemsGold": 16200,
    "enemyTeamItemsGold": 14800,
    "teamItemsGoldDiff": 1400,
    "mostFedEnemy": {
      "championName": "影流之主",
      "positionZh": "中单",
      "level": 9,
      "kda": "3/1/1",
      "itemsGold": 3400
    },
    "mostFedAlly": {
      "championName": "九尾妖狐",
      "positionZh": "中单",
      "level": 9,
      "kda": "2/1/3",
      "itemsGold": 3600
    }
  },
  "objectivesSummary": {
    "myDragons": 1,
    "enemyDragons": 0,
    "elderKills": 0,
    "myBarons": 0,
    "enemyBarons": 0,
    "myHeralds": 0,
    "enemyHeralds": 0,
    "myVoidgrubs": 3,
    "enemyVoidgrubs": 0,
    "myTurrets": 1,
    "enemyTurrets": 0,
    "myInhibsTaken": 0,
    "enemyInhibsTaken": 0,
    "dragonSoulClaimed": false
  },
  "laneStructures": {
    "enemyFrontline": {
      "上路": "一塔",
      "中路": "二塔",
      "下路": "一塔"
    },
    "myFrontline": {
      "上路": "一塔",
      "中路": "一塔",
      "下路": "一塔"
    },
    "enemyOuterTurretsStanding": ["上路", "下路"],
    "downInhibitors": []
  },
  "objectiveTimers": [
    {
      "name": "小龙",
      "spawnsInSec": 120,
      "spawnsInText": "02:00",
      "atGameTime": "12:00",
      "lastKilledSec": 420
    },
    {
      "name": "峡谷先锋",
      "spawnsInSec": 300,
      "spawnsInText": "05:00",
      "atGameTime": "15:00"
    },
    {
      "name": "男爵",
      "spawnsInSec": 600,
      "spawnsInText": "10:00",
      "atGameTime": "20:00"
    }
  ],
  "tacticalAction": [
    "转线换塔：你原本所在中路敌方一塔已拔，避免单线过河深带被抓，优先转去敌方上路推一塔解放地图"
  ],
  "activePatchChanges": [
    "九尾妖狐 -> 26.24: ..."
  ],
  "map": "Map11",
  "mapTerrain": "标准峡谷",
  "gameMode": "CLASSIC",
  "localPlayer": {
    "championName": "九尾妖狐",
    "side": "blue",
    "level": 9,
    "position": "MIDDLE",
    "positionZh": "中单",
    "isDead": false,
    "respawnTimerSec": 0,
    "health": {
      "current": 1120,
      "max": 1350,
      "pct": 83
    },
    "resource": {
      "type": "MANA",
      "current": 520,
      "max": 840,
      "pct": 62
    },
    "abilities": {
      "Q": 5,
      "W": 1,
      "E": 2,
      "R": 1,
      "ultLearned": true
    },
    "visionGear": {
      "trinket": "侦查守卫",
      "hasControlWard": true
    },
    "laneMatchup": {
      "opponent": "影流之主",
      "levelDiff": 0,
      "itemsGoldDiff": 200,
      "opponentIsDead": false,
      "opponentRespawnSec": 0,
      "opponentItems": ["星蚀"]
    },
    "score": {
      "kills": 2,
      "deaths": 1,
      "assists": 3,
      "creepScore": 78,
      "visionScore": 10
    },
    "economy": {
      "currentGold": 900,
      "itemsGold": 3600,
      "totalGold": 4500
    },
    "items": [
      {
        "itemId": 6655,
        "name": "卢登的伙伴",
        "slot": 0
      }
    ],
    "summonerSpells": {
      "spell1": "闪现",
      "spell2": "点燃"
    }
  },
  "teams": [
    {
      "side": "blue",
      "relation": "myTeam",
      "players": []
    },
    {
      "side": "red",
      "relation": "enemyTeam",
      "players": []
    }
  ],
  "recentEvents": [
    {
      "timeSec": 585,
      "timeText": "09:45",
      "type": "ChampionKill",
      "actor": null,
      "target": null,
      "actorChampion": "九尾妖狐(我方)",
      "targetChampion": "影流之主(敌方)",
      "actorSide": "myTeam",
      "assistants": [],
      "assistChampions": ["盲僧(我方)"]
    }
  ]
}
```

教练用途：

- 当前对线、团战、资源交换和回城/补装建议。
- 基于时间线分析死亡、击杀、目标交换。
- 不提供需要绕过战争迷雾、隐藏信息或客户端内存读取的建议。

## Post Game And Recent Match

```json
{
  "gameId": 0,
  "queueId": 420,
  "gameMode": "CLASSIC",
  "gameDurationSec": 1800,
  "championId": 103,
  "result": "win",
  "score": {
    "kills": 8,
    "deaths": 4,
    "assists": 11,
    "creepScore": 210,
    "visionScore": 26
  },
  "economy": {
    "goldEarned": 13200,
    "goldSpent": 12600
  },
  "damage": {
    "toChampions": 24500,
    "taken": 18100,
    "toObjectives": 4200,
    "toTurrets": 1800
  },
  "items": [6655, 3020, 4645, 3135, 1058, 3364],
  "spells": [4, 14],
  "perks": {
    "primaryStyle": 8200,
    "subStyle": 8100,
    "selected": [8214, 8226, 8210, 8237, 8139, 8135]
  }
}
```

## Minimum Tool Outputs

后续 MCP 工具建议输出：

- `get_lol_status`：只返回 `phase`、接口可用性、端口是否存在，不返回 token。
- `get_champion_select`：返回 `phase`、`summoner`、`champSelect`。
- `get_live_game_state`：返回 `phase`、`summoner`、`liveGame`。
- `get_recent_match`：返回 `summoner`、`recentMatches`。
- `analyze_current_game`：输入稳定 JSON，输出建议文本和依据，不直接调用原始接口。
