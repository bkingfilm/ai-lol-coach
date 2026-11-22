"""Riot Data Dragon 静态数据：当前版本号 + 简体中文装备表。

首次联网拉取后缓存到本地，之后离线也能用（可能落后一个小版本）。
所有函数失败时优雅降级，绝不让主流程崩溃。
"""
from __future__ import annotations

import json
import ssl
import sys
import urllib.request
from pathlib import Path

if getattr(sys, "frozen", False):
    CACHE_DIR = Path(sys.executable).resolve().parent / "ddragon_cache"
else:
    CACHE_DIR = Path(__file__).resolve().parents[2] / "ddragon_cache"

_ITEMS: dict | None = None
_VERSION: str | None = None
_CHAMPS: dict | None = None       # key(英文) -> {name, id}
_CHAMP_BY_ID: dict | None = None  # 数字 id -> 中文名
_SPELLS = {  # 召唤师技能 ID -> 中文名（固定不变，硬编码免联网）
    1: "净化", 3: "虚弱", 4: "闪现", 6: "幽灵疾步", 7: "治疗", 11: "惩戒",
    12: "传送", 13: "清晰术", 14: "点燃", 21: "屏障", 32: "标记",
}


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    return ssl.create_default_context()


def _fetch_json(url: str, timeout: float):
    try:
        context = _ssl_context()
        with urllib.request.urlopen(url, timeout=timeout, context=context) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except ssl.SSLError:
        pass
    except Exception as exc:
        if "CERTIFICATE_VERIFY_FAILED" not in str(exc):
            raise
    # 系统 CA 证书缺失时的兜底：ddragon 是 Riot 公开静态数据，降级为不校验
    context = ssl._create_unverified_context()
    with urllib.request.urlopen(url, timeout=timeout, context=context) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ensure_loaded() -> None:
    global _ITEMS, _VERSION
    if _ITEMS is not None:
        return
    CACHE_DIR.mkdir(exist_ok=True)
    version = None
    try:
        version = _fetch_json("https://ddragon.leagueoflegends.com/api/versions.json", 8)[0]
    except Exception:
        cached = sorted(CACHE_DIR.glob("items_zh_*.json"), reverse=True)
        if cached:
            version = cached[0].stem.replace("items_zh_", "")
    if version is None:
        _ITEMS, _VERSION = {}, None
        return
    cache_file = CACHE_DIR / f"items_zh_{version}.json"
    try:
        if cache_file.exists():
            data = json.loads(cache_file.read_text(encoding="utf-8"))
        else:
            data = _fetch_json(
                f"https://ddragon.leagueoflegends.com/cdn/{version}/data/zh_CN/item.json", 20
            )
            cache_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        _ITEMS, _VERSION = data.get("data", {}), version
    except Exception:
        _ITEMS, _VERSION = {}, version


def version() -> str | None:
    """优先报客户端实际版本（腾讯服可能和 ddragon 差一点），客户端没开退回 ddragon。"""
    patch = client_patch()
    if patch:
        return patch
    ensure_loaded()
    return _VERSION


def ensure_champs() -> None:
    global _CHAMPS, _CHAMP_BY_ID
    if _CHAMPS is not None:
        return
    ensure_loaded()
    if not _VERSION:
        _CHAMPS, _CHAMP_BY_ID = {}, {}
        return
    cache_file = CACHE_DIR / f"champs_zh_{_VERSION}.json"
    try:
        if cache_file.exists():
            data = json.loads(cache_file.read_text(encoding="utf-8"))
        else:
            data = _fetch_json(
                f"https://ddragon.leagueoflegends.com/cdn/{_VERSION}/data/zh_CN/champion.json", 20
            )
            cache_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        champs = data.get("data", {})
        _CHAMPS = champs
        _CHAMP_BY_ID = {int(c["key"]): c["name"] for c in champs.values()}
    except Exception:
        _CHAMPS, _CHAMP_BY_ID = {}, {}


def champion_name(champ_id) -> str | None:
    ensure_champs()
    try:
        return (_CHAMP_BY_ID or {}).get(int(champ_id))
    except (TypeError, ValueError):
        return None


def spell_name(spell_id) -> str | None:
    try:
        return _SPELLS.get(int(spell_id))
    except (TypeError, ValueError):
        return None


def item_name(item_id) -> str | None:
    ensure_loaded()
    entry = (_ITEMS or {}).get(str(item_id))
    return entry.get("name") if entry else None


# ---------- 本机客户端数据（首选：与玩家客户端版本永远一致，含完整属性） ----------

import re as _re

_CLIENT_ITEMS: list | None = None
_CLIENT_CHAMPS: dict | None = None   # 中文名/称号 -> id
_CLIENT_PATCH: str | None = None
_CLIENT_ITEMS_PATCH: str | None = None


def _lcu(path: str):
    from . import server  # 延迟导入，避免循环依赖
    ok, data, _ = server.lcu_get(path)
    return data if ok else None


def _plain(html: str) -> str:
    text = _re.sub(r"<br\s*/?>", " ", html or "")
    text = _re.sub(r"<[^>]+>", "", text)
    return _re.sub(r"\s+", " ", text).strip()


def client_patch() -> str | None:
    """客户端实际游戏版本，如 16.23（腾讯服）。"""
    global _CLIENT_PATCH
    raw = _lcu("/lol-patch/v1/game-version")  # 每次现查：客户端更新版本后立刻跟上
    m = _re.match(r"(\d+)\.(\d+)", raw) if isinstance(raw, str) else None
    if m:
        _CLIENT_PATCH = f"{m.group(1)}.{m.group(2)}"
    return _CLIENT_PATCH


def _client_sr_items() -> list:
    """召唤师峡谷商店装备：4 位数 id（斗魂/大乱斗等变体是 6 位数）、在售、非奥恩升级、≥900 金。"""
    global _CLIENT_ITEMS, _CLIENT_ITEMS_PATCH
    patch = client_patch()
    if _CLIENT_ITEMS is None or _CLIENT_ITEMS_PATCH != patch:  # 版本变了就重读
        _CLIENT_ITEMS_PATCH = patch
        data = _lcu("/lol-game-data/assets/v1/items.json")
        if not isinstance(data, list):
            return []
        ensure_loaded()
        sr_ids = {int(k) for k, v in (_ITEMS or {}).items()
                  if v.get("maps", {}).get("11") and k.isdigit()}  # ddragon 的峡谷标记做交叉校验
        out = []
        for it in data:
            iid = it.get("id", 0)
            if not (1000 <= iid < 10000) or not it.get("inStore"):
                continue
            if it.get("requiredChampion") or it.get("requiredAlly") or (it.get("priceTotal") or 0) < 900:
                continue
            if sr_ids and iid not in sr_ids:
                continue
            out.append(it)
        _CLIENT_ITEMS = out
    return _CLIENT_ITEMS


def _item_brief(it: dict) -> str:
    desc = it.get("description") or ""
    stats = _re.search(r"<stats>(.*?)</stats>", desc, _re.S)
    stat_text = _plain(stats.group(1)) if stats else ""
    passives = _re.findall(r"<passive>(.*?)</passive>", desc) + _re.findall(r"<active>(.*?)</active>", desc)
    tail = f" | 特效: {'、'.join(_plain(p) for p in passives)}" if passives else ""
    return f"{it['name']}（{it.get('priceTotal')}金）: {stat_text}{tail}"


def shop_items(names: list | None = None) -> dict:
    """当前版本召唤师峡谷商店装备。默认给全部装备的属性摘要；传 names 给这些装备的完整说明。"""
    items = _client_sr_items()
    if items:
        if names:
            wanted = [n for n in names if n]
            hit = [it for it in items if any(w in it["name"] or it["name"] in w for w in wanted)]
            return {"patchVersion": client_patch(), "source": "本机客户端",
                    "items": [f"{it['name']}（{it.get('priceTotal')}金）: {_plain(it.get('description'))}"
                              for it in hit] or [f"商店里没有：{'、'.join(wanted)}"]}
        lines = sorted(_item_brief(it) for it in items)
        return {
            "patchVersion": client_patch(),
            "source": "本机客户端（与玩家客户端版本一致）",
            "note": "这是当前版本召唤师峡谷商店的真实装备和属性，出装建议只能从这里挑；要看某件装备特效的具体数值，用 names 参数再查",
            "count": len(lines),
            "items": lines,
        }
    return _ddragon_shop_items()


def champion_info(name: str) -> dict:
    """英雄当前版本技能：被动 + QWER 的说明、每级冷却、消耗、距离（读本机客户端）。"""
    global _CLIENT_CHAMPS
    if _CLIENT_CHAMPS is None:
        summary = _lcu("/lol-game-data/assets/v1/champion-summary.json") or []
        _CLIENT_CHAMPS = {}
        for c in summary if isinstance(summary, list) else []:
            if c.get("id", -1) > 0:
                _CLIENT_CHAMPS[c["name"]] = c["id"]
                _CLIENT_CHAMPS[c.get("alias", "").lower()] = c["id"]
        try:  # 称号/人名别称（如 德莱厄斯）来自 ddragon 中文数据
            ensure_champs()
            for c in (_CHAMPS or {}).values():
                if c.get("title"):
                    _CLIENT_CHAMPS.setdefault(c["title"], int(c["key"]))
        except Exception:
            pass
    key = (name or "").strip()
    cid = _CLIENT_CHAMPS.get(key) or _CLIENT_CHAMPS.get(key.lower())
    if cid is None:  # 模糊：名字包含 / 被包含
        cid = next((v for k, v in _CLIENT_CHAMPS.items() if key and (key in k or k in key)), None)
    data = _lcu(f"/lol-game-data/assets/v1/champions/{cid}.json") if cid else None
    if not isinstance(data, dict):
        if cid is None:
            return {"error": f"没找到英雄「{name}」，用英雄中文名（如 诺克萨斯之手）"}
        return {"error": "客户端没开，读不到英雄数据"}

    def per_level(values, max_level):
        vals = [round(v, 2) for v in (values or [])[: max_level or 5]]
        return "/".join(f"{v:g}" for v in vals) if vals else None

    spells = []
    for sp in data.get("spells") or []:
        lv = sp.get("maxLevel") or 5
        if (sp.get("spellKey") or "").lower() == "r":
            lv = min(lv, 3)  # 客户端给 R 也报 5 级，实际大招 3 级
        spells.append({
            "key": (sp.get("spellKey") or "").upper(),
            "name": sp.get("name"),
            "cooldown": per_level(sp.get("cooldownCoefficients"), lv),
            "cost": per_level(sp.get("costCoefficients"), lv),
            "range": sp.get("range", [None])[0] if sp.get("range") else None,
            "description": _plain(sp.get("description")),
        })
    passive = data.get("passive") or {}
    return {
        "patchVersion": client_patch(),
        "champion": f"{data.get('name')}（{data.get('title')}）",
        "roles": data.get("roles"),
        "passive": {"name": passive.get("name"), "description": _plain(passive.get("description"))},
        "spells": spells,
        "note": "冷却单位秒，按技能等级 1→满级；技能伤害系数客户端不提供，别编具体伤害数字",
    }


def _ddragon_shop_items() -> dict:
    """客户端没开时的兜底：Riot Data Dragon（联网，按最新版本）。"""
    ensure_loaded()
    lines = []
    for entry in (_ITEMS or {}).values():
        gold = entry.get("gold", {})
        if not gold.get("purchasable") or gold.get("total", 0) < 900:
            continue
        if not entry.get("maps", {}).get("11"):
            continue
        name = entry.get("name", "")
        stats = _re.search(r"<stats>(.*?)</stats>", entry.get("description", "") or "", _re.S)
        plain = _plain(stats.group(1)) if stats else (entry.get("plaintext", "") or "")
        lines.append(f"{name}（{gold['total']}金）: {plain}")
    lines.sort()
    return {
        "patchVersion": _VERSION,
        "source": "Riot Data Dragon（客户端未开时的兜底）",
        "note": "这是当前版本召唤师峡谷商店的真实装备清单，出装建议只能从这里挑",
        "count": len(lines),
        "items": lines,
    }
