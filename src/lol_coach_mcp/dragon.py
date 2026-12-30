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
_CHAMPS: dict | None = None       # key(英文) -> {name, id, title, info, tags}
_CHAMP_BY_ID: dict | None = None  # 数字 id -> 中文名
_CHAMP_LOWER: dict | None = None  # 小写英文名/称号/人名 -> 中文名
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
    global _CHAMPS, _CHAMP_BY_ID, _CHAMP_LOWER
    if _CHAMPS is not None:
        return
    ensure_loaded()
    if not _VERSION:
        _CHAMPS, _CHAMP_BY_ID, _CHAMP_LOWER = {}, {}, {}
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
        lower_map: dict[str, str] = {}
        for eng_key, c in champs.items():
            zh_name = c.get("name") or eng_key
            lower_map[eng_key.lower()] = zh_name
            if c.get("id"):
                lower_map[str(c["id"]).lower()] = zh_name
            if c.get("name"):
                lower_map[str(c["name"]).lower()] = zh_name
            if c.get("title"):
                lower_map[str(c["title"]).lower()] = zh_name
        _CHAMP_LOWER = lower_map
    except Exception:
        _CHAMPS, _CHAMP_BY_ID, _CHAMP_LOWER = {}, {}, {}


def champion_name(champ_id) -> str | None:
    ensure_champs()
    try:
        cid = int(champ_id)
        if cid <= 0:
            return None
        return (_CHAMP_BY_ID or {}).get(cid)
    except (TypeError, ValueError):
        return None


def champion_id_by_name(name_or_id) -> int | None:
    """将英雄数字 ID、中文称号（如 诺克萨斯之手）、真名（如 德莱厄斯）或英文名统一解析为数字 ID。"""
    if name_or_id is None:
        return None
    try:
        cid = int(name_or_id)
        if cid > 0:
            return cid
    except (TypeError, ValueError):
        pass
    ensure_champs()
    target = str(name_or_id).strip()
    if not target:
        return None
    low = target.lower()
    for eng_key, c in (_CHAMPS or {}).items():
        if low in (
            eng_key.lower(),
            str(c.get("id") or "").lower(),
            str(c.get("name") or "").lower(),
            str(c.get("title") or "").lower(),
        ):
            try:
                return int(c["key"])
            except (TypeError, ValueError):
                return None
    zh = resolve_champion_zh(target)
    if zh and zh != target:
        return champion_id_by_name(zh)
    return None


def resolve_champion_zh(name_or_id, raw_name: str | None = None) -> str | None:
    """把数字 ID、英文内部名（含 game_character_displayname_Xxx）或别称统一解析为中文英雄名。"""
    if name_or_id is not None:
        by_id = champion_name(name_or_id)
        if by_id:
            return by_id
    ensure_champs()
    lookup = _CHAMP_LOWER or {}
    for candidate in (raw_name, name_or_id):
        if not candidate or not isinstance(candidate, str):
            continue
        cleaned = candidate.strip()
        if not cleaned:
            continue
        if "displayname_" in cleaned.lower():
            cleaned = cleaned.rsplit("_", 1)[-1]
        hit = lookup.get(cleaned.lower())
        if hit:
            return hit
    return str(name_or_id).strip() if isinstance(name_or_id, str) and name_or_id.strip() else None


def champion_profile(champ_id) -> dict | None:
    """返回英雄的伤害倾向与职业标签，供选人阶段做零成本阵容体检。"""
    ensure_champs()
    try:
        cid = int(champ_id)
    except (TypeError, ValueError):
        return None
    if cid <= 0:
        return None
    for c in (_CHAMPS or {}).values():
        if int(c.get("key", 0)) == cid:
            info = c.get("info") or {}
            tags = c.get("tags") or []
            atk = int(info.get("attack") or 0)
            mag = int(info.get("magic") or 0)
            if mag - atk >= 2 or ("Mage" in tags and mag >= atk):
                dmg = "AP"
            elif atk - mag >= 2 or ("Marksman" in tags and atk >= mag):
                dmg = "AD"
            else:
                dmg = "AP" if mag > atk else ("AD" if atk > mag else "MIX")
            return {"name": c.get("name"), "title": c.get("title"), "damageType": dmg, "tags": tags}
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


def item_price(item_id) -> int:
    """返回装备总价（金币），用于根据 2999 装备栏实时估算双方装备经济差。"""
    if not item_id:
        return 0
    try:
        iid = int(item_id)
    except (TypeError, ValueError):
        return 0
    if _CLIENT_ITEM_PRICES and iid in _CLIENT_ITEM_PRICES:
        return _CLIENT_ITEM_PRICES[iid]
    ensure_loaded()
    entry = (_ITEMS or {}).get(str(iid))
    if entry:
        total = (entry.get("gold") or {}).get("total")
        if isinstance(total, (int, float)):
            return int(total)
    return 0


# ---------- 本机客户端数据（首选：与玩家客户端版本永远一致，含完整属性） ----------

import re as _re
import time as _time

_CLIENT_ITEMS: list | None = None
_CLIENT_ITEM_PRICES: dict[int, int] | None = None
_ITEM_RECIPES: dict[int, dict] | None = None
_CLIENT_CHAMPS: dict | None = None   # 中文名/称号 -> id
_CLIENT_PATCH: str | None = None
_CLIENT_PATCH_AT: float = 0.0
_CLIENT_ITEMS_PATCH: str | None = None


def item_recipe_map() -> dict[int, dict]:
    """返回全商店装备合成树 {itemId: {name, price, from:[int], to:[int], isBoots:bool, statsText:str}}，
    供出装规划器精准识别玩家包里散件正在合成哪件核心大件。"""
    global _ITEM_RECIPES
    if _ITEM_RECIPES:
        return _ITEM_RECIPES
    recipes: dict[int, dict] = {}
    raw_client = _lcu("/lol-game-data/assets/v1/items.json")
    if isinstance(raw_client, list) and raw_client:
        for it in raw_client:
            iid = it.get("id")
            if not isinstance(iid, int) or not (1000 <= iid < 10000):
                continue
            cats = [str(c) for c in (it.get("categories") or [])]
            recipes[iid] = {
                "name": it.get("name") or str(iid),
                "price": int(it.get("priceTotal") or 0),
                "from": [int(x) for x in (it.get("from") or []) if str(x).isdigit()],
                "to": [int(x) for x in (it.get("to") or []) if str(x).isdigit()],
                "isBoots": "Boots" in cats,
                "inStore": bool(it.get("inStore", True)),
                "desc": _plain(it.get("description") or ""),
            }
    if not recipes:
        ensure_loaded()
        for k, entry in (_ITEMS or {}).items():
            if not (k.isdigit() and 1000 <= int(k) < 10000):
                continue
            iid = int(k)
            gold = entry.get("gold") or {}
            tags = [str(t) for t in (entry.get("tags") or [])]
            recipes[iid] = {
                "name": entry.get("name") or k,
                "price": int(gold.get("total") or 0),
                "from": [int(x) for x in (entry.get("from") or []) if str(x).isdigit()],
                "to": [int(x) for x in (entry.get("into") or []) if str(x).isdigit()],
                "isBoots": "Boots" in tags,
                "inStore": bool(gold.get("purchasable", True)),
                "desc": _plain(entry.get("description") or ""),
            }
    if recipes:
        _ITEM_RECIPES = recipes
    return recipes


def _lcu(path: str):
    from . import server  # 延迟导入，避免循环依赖
    ok, data, _ = server.lcu_get(path)
    return data if ok else None


def _plain(html: str) -> str:
    text = _re.sub(r"<br\s*/?>", " ", html or "")
    text = _re.sub(r"<[^>]+>", "", text)
    return _re.sub(r"\s+", " ", text).strip()


def client_patch() -> str | None:
    """客户端实际游戏版本，如 16.23（腾讯服）。缓存 120 秒减少热键问答时的重复请求。"""
    global _CLIENT_PATCH, _CLIENT_PATCH_AT
    now = _time.monotonic()
    if _CLIENT_PATCH and now - _CLIENT_PATCH_AT < 120:
        return _CLIENT_PATCH
    raw = _lcu("/lol-patch/v1/game-version")
    _CLIENT_PATCH_AT = now
    m = _re.match(r"(\d+)\.(\d+)", raw) if isinstance(raw, str) else None
    if m:
        _CLIENT_PATCH = f"{m.group(1)}.{m.group(2)}"
    return _CLIENT_PATCH


def _client_sr_items() -> list:
    """召唤师峡谷商店装备：4 位数 id（斗魂/大乱斗等变体是 6 位数）、在售、非奥恩升级、≥900 金。"""
    global _CLIENT_ITEMS, _CLIENT_ITEMS_PATCH, _CLIENT_ITEM_PRICES
    patch = client_patch()
    if _CLIENT_ITEMS is None or _CLIENT_ITEMS_PATCH != patch:  # 版本变了就重读
        _CLIENT_ITEMS_PATCH = patch
        data = _lcu("/lol-game-data/assets/v1/items.json")
        if not isinstance(data, list):
            return []
        _CLIENT_ITEM_PRICES = {
            int(it["id"]): int(it.get("priceTotal") or 0)
            for it in data if isinstance(it, dict) and isinstance(it.get("id"), int)
        }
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


def _compress_stat_text(text: str) -> str:
    """精简装备属性文案中的冗余空格与重复词，零信息损失省 Token。"""
    s = (text or "").replace("法术强度", "法强").replace("攻击速度", "攻速").replace("移动速度", "移速")
    s = s.replace("魔法抗性", "魔抗").replace("生命值", "生命").replace("技能急速", "急速")
    s = s.replace("暴击几率", "暴击").replace("基础法力回复", "回蓝").replace("基础生命回复", "回血")
    return _re.sub(r"\s+", " ", s).strip()


def _item_brief(it: dict) -> str:
    desc = it.get("description") or ""
    stats = _re.search(r"<stats>(.*?)</stats>", desc, _re.S)
    stat_text = _compress_stat_text(_plain(stats.group(1))) if stats else ""
    passives = _re.findall(r"<passive>(.*?)</passive>", desc) + _re.findall(r"<active>(.*?)</active>", desc)
    tail = f"|{'/'.join(_plain(p)[:18] for p in passives[:2])}" if passives else ""
    return f"{it['name']}({it.get('priceTotal')}):{stat_text}{tail}"


def shop_items(names: list | None = None, query: str | None = None) -> dict:
    """当前版本召唤师峡谷商店装备。支持 names 查完整特效，或 query 按属性/关键词过滤大幅省 Token。"""
    items = _client_sr_items()
    kw = (query or "").strip().lower()
    if items:
        if names:
            wanted = [n for n in names if n]
            hit = [it for it in items if any(w in it["name"] or it["name"] in w for w in wanted)]
            return {
                "patchVersion": client_patch(),
                "items": [f"{it['name']}({it.get('priceTotal')}):{_plain(it.get('description'))}" for it in hit]
                or [f"商店无:{'、'.join(wanted)}"],
            }
        seen_names: set[str] = set()
        lines = []
        for it in items:
            nm = it.get("name") or ""
            if not nm or nm in seen_names:
                continue
            cats = it.get("categories") or []
            min_price = 900 if (kw or "Boots" in cats) else 2100
            if (it.get("priceTotal") or 0) < min_price:
                continue
            full_plain = _plain(it.get("description") or "")
            if kw and kw not in nm.lower() and kw not in full_plain.lower():
                continue
            seen_names.add(nm)
            lines.append(_item_brief(it))
        lines.sort()
        return {
            "patchVersion": client_patch(),
            "count": len(lines),
            "items": lines,
        }
    return _ddragon_shop_items(names=names, query=kw)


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


def _ddragon_shop_items(names: list | None = None, query: str = "") -> dict:
    """客户端没开时的兜底：Riot Data Dragon（过滤掉 6 位数娱乐模式变体与重复名，支持 names/query 省 Token）。"""
    ensure_loaded()
    kw = (query or "").strip().lower()
    if names:
        wanted = [n for n in names if n]
        hit_lines = []
        seen_hit: set[str] = set()
        for iid_str, entry in (_ITEMS or {}).items():
            if not (iid_str.isdigit() and 1000 <= int(iid_str) < 10000):
                continue
            gold = entry.get("gold", {})
            nm = entry.get("name", "")
            if not nm or nm in seen_hit or not gold.get("purchasable") or not entry.get("maps", {}).get("11"):
                continue
            if any(w in nm or nm in w for w in wanted):
                seen_hit.add(nm)
                hit_lines.append(f"{nm}({gold.get('total')}):{_plain(entry.get('description', ''))}")
        return {"patchVersion": _VERSION, "items": hit_lines or [f"商店无:{'、'.join(wanted)}"]}

    lines = []
    seen_names: set[str] = set()
    for iid_str, entry in (_ITEMS or {}).items():
        if not (iid_str.isdigit() and 1000 <= int(iid_str) < 10000):
            continue
        gold = entry.get("gold", {})
        total_g = gold.get("total", 0)
        # 无过滤词时只返回成装与二级鞋（total>=1600 或鞋子 tag），过滤掉几十件过渡小散件，省一半 Token
        tags = entry.get("tags") or []
        min_gold = 900 if (kw or "Boots" in tags) else 2100
        if not gold.get("purchasable") or total_g < min_gold:
            continue
        if not entry.get("maps", {}).get("11"):
            continue
        if entry.get("requiredChampion") or entry.get("requiredAlly"):
            continue
        name = entry.get("name", "")
        if not name or name in seen_names:
            continue
        desc_raw = entry.get("description", "") or ""
        full_plain = _plain(desc_raw)
        if kw and kw not in name.lower() and kw not in full_plain.lower():
            continue
        seen_names.add(name)
        stats = _re.search(r"<stats>(.*?)</stats>", desc_raw, _re.S)
        plain = _compress_stat_text(_plain(stats.group(1)) if stats else (entry.get("plaintext", "") or ""))
        lines.append(f"{name}({total_g}):{plain}")
    lines.sort()
    return {
        "patchVersion": _VERSION,
        "count": len(lines),
        "items": lines,
    }
