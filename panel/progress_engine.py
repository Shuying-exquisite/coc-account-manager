# -*- coding: utf-8 -*-
"""复刻上游 cocglxt.top 的「我的进度」计算链：
   categories + catalog  ->  progress rows  ->  cards
算法逐行对齐 upstream/panel2 里的 village-progress-model.js / village-progress-cards-model.js / progress-cards.js
"""
import json
import math
import os

ROOT = os.path.dirname(os.path.abspath(__file__))
CATALOG = json.load(open(os.path.join(ROOT, "upstream", "catalog_cn.json"), encoding="utf-8"))

# ---------------------------------------------------------------- 基础工具

def num(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else 0
    except Exception:
        return 0


def canonical_id(i):
    s = str(i if i is not None else "")
    try:
        n = int(float(s))
    except Exception:
        return s
    if 106000000 <= n < 106100000:
        return str(n - 16000000)
    return {
        "124000000": "93000000", "124000001": "93000001", "124000002": "93000002",
        "124000003": "93000003", "152000011": "103000011", "152000012": "103000012",
        "152000013": "103000013", "161000000": "107000000", "161000001": "107000001",
        "161000008": "107000008",
    }.get(s, s)


MERGED_CAT = {"town_hall": "other", "guardian": "other", "research": "other", "army": "other"}
CRAFTED_IDS = {"1000097", "103000011", "103000012", "103000013"}


def panel_category(e):
    if canonical_id(e.get("id")) in CRAFTED_IDS:
        return "crafted-defense"
    c = e.get("cat") or "other"
    return MERGED_CAT.get(c, c)


def panel_is_super(e):
    if str(e.get("id")).startswith("SUPER_"):
        return True
    tr = (e.get("tr") or e.get("traits") or {})
    return "super" in str(tr.get("troopType") or "").lower()


def panel_is_squad(e):
    if (e.get("cat") or "") != "troop":
        return False
    try:
        i = int(e.get("id"))
        if 4000195 <= i <= 4000206:
            return True
    except Exception:
        pass
    name = str(e.get("name") or "")
    tt = str((e.get("traits") or e.get("tr") or {}).get("troopType") or "")
    return ("小队" in name) or ("squad" in tt.lower())


def technology_resource(e):
    if panel_is_squad(e):
        return "squad"
    producer = num((e.get("unlock") or {}).get("producer_data"))
    if producer in (1000026, 1000029):
        return "dark"
    if producer in (1000006, 1000020):
        return "elixir"
    tr = e.get("traits") or e.get("tr") or {}
    if "dark" in str(tr.get("troopType") or tr.get("spellType") or "").lower():
        return "dark"
    for l in (e.get("levels") or []):
        if "dark" in str(l.get("costResource") or l.get("res") or "").lower():
            return "dark"
    return "elixir"


REQUIREMENTS = {
    "heroHallLevelRequired": "1000071",
    "laboratoryRequired": "1000007",
    "petHouseLevelRequired": "1000068",
    "blacksmithLevelRequired": "1000070",
    "starLabRequired": "1000046",
    "builderHallLevelRequired": "1000034",
}

_LV_LABELS = {
    "hero": "英雄", "pet": "战宠", "troop": "兵种", "spell": "法术", "siege": "攻城机器",
    "defense": "防御建筑", "wall": "城墙", "resource": "资源建筑", "trap": "陷阱",
    "other": "其他", "crafted-defense": "精工防御", "equipment": "英雄装备",
    "nb_hall": "建筑大师大本营", "nb_defense": "夜·防御",
}


def _normal_levels(e):
    return [r for r in (e.get("levels") or []) if not r.get("supercharge")]


_LOOKUP = {canonical_id(k): v for k, v in CATALOG.items()}


def level_cap(e, hall, cache=None, visiting=None):
    """与上游 villageLevelCap 等价：某实体在给定大本等级下能升到的最高级。"""
    if not e or not hall:
        return 0
    cache = cache if cache is not None else {}
    visiting = visiting if visiting is not None else set()
    eid = canonical_id(e.get("id"))
    key = "%s:%s" % (eid, hall)
    if key in cache:
        return cache[key]
    if key in visiting:
        return 0
    visiting.add(key)

    unlock = e.get("unlock") or {}
    unlocked = True
    if unlock.get("producer_data") is not None:
        prod = _LOOKUP.get(canonical_id(unlock.get("producer_data")))
        if num(unlock.get("required_level")) > level_cap(prod, hall, cache, visiting):
            unlocked = False
    if num(unlock.get("hall_level")) > hall:
        unlocked = False

    cap = 0
    if unlocked:
        for row in _normal_levels(e):
            constraints = [(f, pid) for f, pid in REQUIREMENTS.items() if row.get(f) is not None]
            allowed = True
            for field, producer in constraints:
                if num(row.get(field)) > level_cap(_LOOKUP.get(producer), hall, cache, visiting):
                    allowed = False
                    break
            if not constraints:
                req = row.get("townHallRequired")
                if req is None:
                    req = row.get("builderHallRequired")
                if req is None and row.get("requirementKind") != "hero_hall":
                    req = row.get("th")
                if req is not None and num(req) > hall:
                    allowed = False
            if (e.get("cat") in ("town_hall", "nb_hall")) and num(row.get("lv")) > hall:
                allowed = False
            if allowed:
                cap = max(cap, num(row.get("lv")))
    visiting.discard(key)
    cache[key] = cap
    return cap


def _count_of(item):
    if item.get("count") is None:
        return 1
    return max(0, int(num(item.get("count"))))


def _walk(cats):
    for c in cats or []:
        for it in c.get("items") or []:
            yield it
        for it in _walk(c.get("children")):
            yield it


def building_capacity_categories(categories, hall, world="home"):
    """补全「应该有多少栋但玩家没摆出来」的建筑，并把同等级建筑合并计数。"""
    if not hall:
        return categories or []
    owned = {}
    flat = []
    for it in _walk(categories):
        if it.get("catalogMissing") or it.get("locked"):
            continue
        if num(it.get("level")) <= 0 and not (num(it.get("timerSec")) > 0):
            continue
        flat.append(it)
        cid = canonical_id(it.get("id"))
        owned[cid] = owned.get(cid, 0) + _count_of(it)

    # 精工防御：有精工单位说明精制台存在
    inferred_refinery = None
    if world == "home" and not owned.get("1000097"):
        if any(canonical_id(x.get("id")) in ("103000011", "103000012", "103000013")
               and _count_of(x) > 0 for x in flat):
            e = _LOOKUP.get("1000097") or {}
            inferred_refinery = {"id": "1000097", "name": e.get("name") or "精制台",
                                 "level": 1, "count": 1, "pediaCat": e.get("cat") or "defense",
                                 "inferredFromCraftedDefense": True}
            owned["1000097"] = 1

    consumed = {}
    for target in _LOOKUP.values():
        for rule in target.get("mergeRules") or []:
            if num(rule.get("townHallRequired")) > hall:
                continue
            if rule.get("absorbedBy") is not None:
                eid = canonical_id(target.get("id"))
                absorber = canonical_id(rule.get("absorbedBy"))
                if eid == absorber:
                    continue
                src = next((s for s in (rule.get("sources") or [])
                            if canonical_id(s.get("data")) == eid), None)
                amount = max(1, num((src or {}).get("count")) or 1)
                consumed[eid] = consumed.get(eid, 0) + amount
                continue
            amount = sum(_count_of(it) for it in flat
                         if canonical_id(it.get("id")) == canonical_id(target.get("id"))
                         and (num(it.get("level")) >= num(rule.get("targetLevel") or 1)
                              or (num(it.get("timerSec")) > 0
                                  and num(it.get("level")) + 1 >= num(rule.get("targetLevel") or 1))))
            for src in rule.get("sources") or []:
                sid = canonical_id(src.get("data"))
                if sid == canonical_id(target.get("id")):
                    continue
                consumed[sid] = consumed.get(sid, 0) + amount * max(0, num(src.get("count")))

    missing = []
    for e in _LOOKUP.values():
        if not e.get("isBuilding") or not e.get("quantityKnown") or not e.get("max"):
            continue
        if (e.get("unlock") or {}).get("acquisition") == "owned_only":
            continue
        if str(e.get("cat") or "").startswith("nb_") != (world == "builder"):
            continue
        rows = [r for r in (e.get("countByHall") or []) if num(r.get("hall")) <= hall]
        if not rows:
            continue
        row = sorted(rows, key=lambda r: num(r.get("hall")))[-1]
        if row.get("count") is None:
            continue
        eid = canonical_id(e.get("id"))
        capn = max(0, num(row.get("count")) - consumed.get(eid, 0))
        cnt = max(0, capn - owned.get(eid, 0))
        if cnt:
            missing.append({"id": e.get("id"), "name": e.get("name"), "level": 0,
                            "count": cnt, "pediaCat": e.get("cat"), "catalogMissing": True})

    seen = {}

    def derive(vals):
        out = []
        for cat in vals or []:
            items = []
            for item in cat.get("items") or []:
                if item.get("catalogMissing"):
                    continue
                if inferred_refinery and canonical_id(item.get("id")) == "1000097":
                    continue
                e = _LOOKUP.get(canonical_id(item.get("id")))
                if (not e or not e.get("isBuilding") or item.get("modules")
                        or item.get("locked")
                        or (num(item.get("level")) <= 0 and not (num(item.get("timerSec")) > 0))):
                    items.append(dict(item))
                    continue
                key = json.dumps([canonical_id(item.get("id")), num(item.get("level")),
                                  item.get("supercharge") if item.get("supercharge") is not None
                                  else item.get("superchargeLevel") if item.get("superchargeLevel") is not None
                                  else item.get("charges"),
                                  item.get("gearedUp") if item.get("gearedUp") is not None else item.get("gearUp")])
                ups = item.get("upgradeInstances") or (
                    [{"count": _count_of(item), "timerSec": num(item.get("timerSec")),
                      "finishAt": item.get("finishAt")}] if num(item.get("timerSec")) > 0 else [])
                if key in seen:
                    p = seen[key]
                    p["count"] = _count_of(p) + _count_of(item)
                    if ups:
                        p["upgradeInstances"] = (p.get("upgradeInstances") or []) + ups
                        p["upgradingCount"] = (p.get("upgradingCount") or 0) + sum(_count_of(u) for u in ups)
                        p["timerSec"] = max(num(p.get("timerSec")), num(item.get("timerSec")))
                    continue
                nxt = dict(item)
                nxt["count"] = _count_of(item)
                if ups:
                    nxt["upgradeInstances"] = ups
                    nxt["upgradingCount"] = sum(_count_of(u) for u in ups)
                seen[key] = nxt
                items.append(nxt)
            entry = {"items": items}
            if cat.get("key") is not None:
                entry["key"] = cat.get("key")
            if cat.get("children"):
                entry["children"] = derive(cat.get("children"))
            if items or entry.get("children"):
                out.append(entry)
        return out

    result = derive(categories)
    if inferred_refinery:
        result.append({"key": "crafted-refinery-inferred", "items": [inferred_refinery]})
    if missing:
        result.append({"key": "catalog-missing", "items": missing})
    return result


# ---------------------------------------------------------------- 进度行

def _seconds(row, region="cn"):
    v = num(row.get("cnT")) if region == "cn" else 0
    return max(0, v if v > 0 else num(row.get("t")))


def _cost(row, region="cn"):
    if region == "cn":
        c = row.get("cnCost")
        if c is None:
            c = row.get("cnC")
        if c is None:
            c = row.get("cost")
        return max(0, num(c))
    return max(0, num(row.get("cost")))


CAT_LABELS = dict(_LV_LABELS)
CAT_LABELS.update({"supercharge": "充能"})


def progress_rows(categories, hall, world="home", target_hall=None, region="cn", discount=0):
    """与上游 villageProgressRows 等价，返回按 panelCategory 汇总的行。"""
    lookup = _LOOKUP
    cap_cache = {}
    derived = building_capacity_categories(categories, target_hall or hall, world)
    items = [dict(i) for i in _walk(derived)]

    seen = set()
    for it in items:
        if not it.get("catalogMissing") and num(it.get("level")) > 0:
            seen.add(canonical_id(it.get("id")))

    # 未拥有但可达的科研/英雄/战宠也要计入分母
    for e in lookup.values():
        if e.get("isBuilding") or panel_is_super(e) or canonical_id(e.get("id")) in seen:
            continue
        if e.get("cat") not in ("hero", "pet", "troop", "spell", "siege", "equipment",
                                "nb_troop", "nb_hero"):
            continue
        if str(e.get("cat")).startswith("nb_") != (world == "builder"):
            continue
        if e.get("cat") == "equipment" and (
                (e.get("unlock") or {}).get("acquisition") == "owned_only"
                or str(e.get("rarity") or "").lower() == "epic"):
            continue
        if level_cap(e, target_hall or hall, cap_cache) > 0:
            items.append({"id": e.get("id"), "level": 0, "count": 1, "catalogMissing": True})

    groups = {}
    details = []
    processed = set()
    for item in items:
        e = lookup.get(canonical_id(item.get("id")))
        if (not e or panel_is_super(e) or item.get("locked")
                or (not item.get("catalogMissing") and num(item.get("level")) <= 0
                    and not (num(item.get("timerSec")) > 0))):
            continue
        if not e.get("isBuilding"):
            cid = canonical_id(item.get("id"))
            if cid in processed:
                continue
            processed.add(cid)
        key = panel_category(e)
        if key not in CAT_LABELS:
            continue
        if str(key).startswith("nb_") != (world == "builder"):
            continue

        resolved = level_cap(e, target_hall or hall, cap_cache)
        current = num(item.get("level"))
        target = resolved or (num(e.get("max")) if (not item.get("catalogMissing") and current > 0) else 0)
        if not target:
            continue
        count = max(1, int(num(item.get("count")) or 1))

        row = groups.get(key)
        if row is None:
            row = {"key": key, "label": CAT_LABELS[key], "ratioSum": 0.0, "count": 0,
                   "done": 0, "remainSec": 0.0, "spentSec": 0.0}
            groups[key] = row

        spent = remain = 0.0
        for lv in _normal_levels(e):
            if num(lv.get("lv")) > target:
                continue
            t = _seconds(lv, region)
            if num(lv.get("lv")) <= current:
                spent += t
            else:
                remain += t
        ratio = min(1.0, current / target) if target else 0
        done = current >= target

        if key in ("wall", "nb_wall"):
            row.setdefault("metric", "resource")
            row["spentCost"] = row.get("spentCost", 0.0)
            row["remainCost"] = row.get("remainCost", 0.0)
            for lv in _normal_levels(e):
                if num(lv.get("lv")) > target:
                    continue
                c = _cost(lv, region) * count
                if num(lv.get("lv")) <= current:
                    row["spentCost"] += c
                else:
                    row["remainCost"] += c

        row["ratioSum"] += ratio * count
        row["count"] += count
        row["done"] += count if done else 0
        row["spentSec"] += spent * count
        row["remainSec"] += remain * count

        details.append({
            "item": item, "entity": e, "key": key, "target": target, "count": count,
            "progress": {"ratio": ratio, "done": done, "spentSec": spent, "remainSec": remain},
            "targetHall": target_hall or hall,
        })

    out = []
    for row in groups.values():
        total = row.get("spentCost", 0) + row.get("remainCost", 0)
        res_pct = round(100 * row.get("spentCost", 0) / total) if total else (100 if row["done"] == row["count"] else 0)
        base = dict(row)
        base["pct"] = round(100 * row["ratioSum"] / row["count"]) if row["count"] else 0
        if row.get("metric") == "resource":
            base["resourcePct"] = res_pct
        span = row["spentSec"] + row["remainSec"]
        base["timePct"] = res_pct if row.get("metric") == "resource" else (
            round(100 * row["spentSec"] / span) if span else (100 if row["done"] == row["count"] else 0))
        out.append(base)
    return out, details

# ---------------------------------------------------------------- 卡片组装

METAS = {
    "lab": {"label": "实验室", "icon": "1000007"},
    "pet": {"label": "战宠小屋", "icon": "1000068"},
    "builder": {"label": "建筑工人", "icon": "1000015"},
    "equip": {"label": "英雄装备", "icon": "1000070"},
    "wall": {"label": "城墙", "icon": "1000010"},
    "nb_wall": {"label": "城墙", "icon": "1000033"},
    "nb_builder": {"label": "建筑工人", "icon": "1000034"},
    "nb_lab_g": {"label": "星空实验室", "icon": "1000046"},
}

HERO_NAMES = {"barbarian-king": "蛮王", "archer-queen": "女王", "grand-warden": "永王",
              "royal-champion": "闰土", "minion-prince": "王子", "dragon-duke": "公爵"}

CARD_LABELS = {
    "supercharge": "充能", "hero": "英雄", "pet": "战宠", "troop": "兵种", "spell": "法术",
    "siege": "攻城机器", "squad": "小队", "defense": "防御", "wall": "城墙",
    "resource": "资源建筑", "trap": "陷阱", "other": "其他建筑",
    "crafted-defense": "精工防御", "guardian": "守卫", "equipment": "英雄装备",
    "troop:elixir": "圣水兵种", "troop:dark": "暗黑重油兵种", "troop:squad": "小队",
    "spell:elixir": "圣水法术", "spell:dark": "暗黑重油法术", "army": "军队建筑",
}
for _h, _n in HERO_NAMES.items():
    CARD_LABELS["eq_" + _h] = _n

CATEGORY_ORDER = ["troop:elixir", "troop:dark", "troop:squad", "spell:elixir", "spell:dark",
                  "siege", "pet", "hero", "defense", "guardian", "trap", "resource", "other",
                  "crafted-defense", "wall", "supercharge"] + \
                 ["eq_" + h for h in HERO_NAMES] + \
                 ["nb_hero", "nb_hall", "nb_defense", "nb_trap", "nb_resource", "nb_army",
                  "nb_other", "nb_wall", "nb_supercharge", "nb_troop"]


def parent_of(key):
    if key in ("wall", "nb_wall"):
        return key
    if key.startswith("nb_"):
        return "nb_lab_g" if key == "nb_troop" else "nb_builder"
    if key in ("troop", "spell", "siege", "squad") or key.startswith("troop:") or key.startswith("spell:"):
        return "lab"
    if key == "pet":
        return "pet"
    if key == "equipment" or key.startswith("eq_"):
        return "equip"
    return "builder"


def category_of(entity, key):
    if key == "equipment":
        hero = entity.get("hero")
        return "eq_" + hero if hero in HERO_NAMES else None
    if key == "troop":
        return "troop:" + ("squad" if panel_is_squad(entity) else technology_resource(entity))
    if key == "spell":
        return "spell:" + technology_resource(entity)
    if key == "other" and entity.get("cat") == "guardian":
        return "guardian"
    return key


def group_order(world):
    return ["nb_lab_g", "nb_builder", "nb_wall"] if world == "builder" else \
        ["lab", "pet", "builder", "equip", "wall"]


def parallel(tasks, workers):
    slots = [0.0] * max(1, int(num(workers)) or 1)
    for t in sorted([x for x in tasks if x > 0], reverse=True):
        i = min(range(len(slots)), key=lambda k: slots[k])
        slots[i] += t
    return max([0.0] + slots)


def build_cards(categories, world="home", target_hall=None, hall=None, workers=5,
                discount=0, region="cn"):
    hall = hall or target_hall or 11
    rows, details = progress_rows(categories, hall, world, target_hall or hall, region, discount)
    factor = 1 - min(99, num(discount)) / 100

    groups = {}

    def append(key, entry, done_sec, remaining, ratio, done):
        parent = parent_of(key)
        g = groups.get(parent)
        if g is None:
            g = {"key": parent, "parent": METAS.get(parent), "subs": [], "tasks": []}
            groups[parent] = g
        sub = next((s for s in g["subs"] if s["key"] == key), None)
        if sub is None:
            sub = {"key": key, "label": CARD_LABELS.get(key, key), "items": [],
                   "totalCount": 0, "doneCount": 0, "doneSecSum": 0.0,
                   "totalSecSum": 0.0, "ratioSum": 0.0}
            g["subs"].append(sub)
        cnt = entry["count"]
        sub["totalCount"] += cnt
        sub["doneCount"] += cnt if done else 0
        sub["ratioSum"] += ratio * cnt
        sub["doneSecSum"] += done_sec * factor
        sub["totalSecSum"] += (done_sec + remaining) * factor
        sub["timeIntl"] = sub.get("timeIntl", 0.0) + remaining * factor
        (sub["items"] if not done else sub.setdefault("doneItems", [])).append(entry)
        for _ in range(int(cnt)):
            g["tasks"].append(remaining * factor / max(1, cnt))
        return g

    for row in details:
        e = row["entity"]
        item = row["item"]
        key = row["key"]
        cat = category_of(e, key)
        if not cat:
            continue
        target = row["target"]
        count = row["count"]
        prog = row["progress"]

        levels = [l for l in (e.get("levels") or [])
                  if not l.get("supercharge") and num(l.get("lv")) <= target]
        normal = [l for l in levels if num(l.get("lv")) > num(item.get("level"))]
        nxt = normal[0] if normal else None
        res = str(((nxt or {}).get("res") or (nxt or {}).get("costResource") or e.get("costResource") or ""))
        full_cost = sum(_cost(l, region) for l in normal) * count * factor

        entry = {
            "name": e.get("name") or item.get("name") or "",
            "entityId": canonical_id(e.get("id")),
            "from": num(item.get("level")),
            "to": target,
            "count": count,
            "iconLevel": num(item.get("level")),
            "main": not bool(e.get("isBuilding")),
            "res": res,
            "cost": round(full_cost),
            "fullCost": round(full_cost),
            "nextCost": round(_cost(nxt, region) * factor) if nxt else 0,
            "nextSec": round(_seconds(nxt, region) * factor) if nxt else 0,
            "isMax": target > 0 and num(item.get("level")) >= target and not num(item.get("timerSec")),
            "remaining": bool(num(item.get("timerSec")) > 0),
            "upgradeStatus": ({"to": num(item.get("level")) + 1,
                               "remainingSec": num(item.get("timerSec")),
                               "totalSec": round(_seconds(nxt, region) * factor) if nxt else 0,
                               "finishAt": item.get("finishAt")}
                              if num(item.get("timerSec")) > 0 else None),
        }
        append(cat, entry, prog["spentSec"] * count, prog["remainSec"] * count,
               prog["ratio"], prog["done"] and not entry["remaining"])

    cards = []
    for gkey in group_order(world):
        g = groups.get(gkey)
        if not g:
            continue
        rank = lambda k: CATEGORY_ORDER.index(k) if k in CATEGORY_ORDER else len(CATEGORY_ORDER)
        g["subs"].sort(key=lambda s: (rank(s["key"]), s["key"]))
        w = workers if gkey in ("builder", "nb_builder") else 1
        par = parallel(g["tasks"], w)

        children = []
        cnt = done = 0
        done_sec = full_sec = 0.0
        for s in g["subs"]:
            children.append({
                "key": s["key"], "label": s["label"], "count": s["totalCount"],
                "done": s["doneCount"], "doneSecSum": s["doneSecSum"],
                "totalSecSum": s["totalSecSum"], "sec": s.get("timeIntl", par),
                "levelRatioSum": s["ratioSum"],
                "pct": round(100 * s["ratioSum"] / s["totalCount"]) if s["totalCount"] else 0,
                "items": s["items"], "doneItems": s.get("doneItems", []),
            })
            cnt += s["totalCount"]
            done += s["doneCount"]
            done_sec += s["doneSecSum"]
            full_sec += s["totalSecSum"]

        meta = METAS[gkey]
        ratio_sum = sum(s["ratioSum"] for s in g["subs"])
        cards.append({
            "key": gkey, "label": meta["label"], "icon": meta["icon"],
            "count": cnt, "done": done,
            "doneSecSum": done_sec, "totalSecSum": full_sec,
            "sec": par, "serialSec": sum(g["tasks"]),
            "pct": round(100 * ratio_sum / cnt) if cnt else 0,
            "levelRatioSum": ratio_sum,
            "workers": workers if gkey in ("builder", "nb_builder") else 0,
            "children": children,
        })
    return cards
