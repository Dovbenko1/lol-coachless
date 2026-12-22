"""
Логика билда: угрозы во вражеской команде, оппонент по линии, итоговая сборка и набор для магазина.
Здесь нет обращений к клиенту — только расчёт по данным из sources.py.
"""
import itertools
import time
import uuid

from sources import (BOOTS, POTIONS, ROLE_NAMES, ddragon, is_boots, opgg_meta, opgg_profile, parallel, profiles)
from util import log

PAGE_NAME = "Meta Build"          # видимое название страницы рун и набора предметов


# Чемпионы с сильным лечением (2 — очень сильное). Антихил берём при сумме >= 2.
HEALERS = {
    "Aatrox": 2, "Soraka": 2, "Yuumi": 2, "Vladimir": 2, "Sylas": 2, "DrMundo": 2,
    "Warwick": 2, "Swain": 2, "Briar": 2, "Illaoi": 1, "Olaf": 1, "Nami": 1, "Sona": 1,
    "Volibear": 1, "Trundle": 1, "Fiddlesticks": 1, "Maokai": 1, "Zac": 2, "Nasus": 1,
    "Gwen": 1, "Kayn": 1, "Belveth": 1, "Viego": 1, "Senna": 1, "Milio": 1,
    "Seraphine": 1, "Udyr": 1, "Renekton": 1, "Irelia": 1, "Ambessa": 1,
    "Taric": 1, "Fiora": 1, "XinZhao": 1, "Zaahen": 1, "Hecarim": 1,
}

# Чемпионы с большим количеством жёсткого контроля. Стойкость берём, если таких >= 3.
CC_HEAVY = {
    "Leona", "Nautilus", "Amumu", "Malphite", "Sejuani", "Lissandra", "Ashe", "Zyra",
    "Rell", "Alistar", "Thresh", "Blitzcrank", "Rammus", "Maokai", "Zac", "Ornn", "Sion",
    "Lux", "Neeko", "Veigar", "Vi", "JarvanIV", "Skarner", "Taric", "Braum", "Galio",
    "Nunu", "Poppy", "Rakan", "Morgana", "Annie", "Cassiopeia", "Chogath", "Bard",
    "Renata", "Pantheon", "Malzahar", "Syndra", "Hecarim", "Kennen", "MonkeyKing",
    "Seraphine", "Vex", "TwistedFate", "Warwick", "Nami", "Fiddlesticks", "Swain", "Ivern", "Anivia", "Gragas",
}

# Сильные щиты (2 — очень сильные). Serpent's Fang при сумме >= 2.
SHIELDERS = {
    "Lulu": 2, "Janna": 2, "Karma": 2, "Milio": 2, "Seraphine": 1, "Lux": 1, "Orianna": 1,
    "Ivern": 1, "Rakan": 1, "Renata": 1, "Sona": 1, "Taric": 1, "Braum": 1, "Sett": 1,
    "Yone": 1, "Riven": 1, "Shen": 1, "Mordekaiser": 1, "Camille": 1, "Skarner": 1, "Sion": 1,
    "Nautilus": 1, "Rell": 1, "Kalista": 1, "Kindred": 1,
}
# Бойцы, которые наносят урон в основном автоатаками (плюс все стрелки по тегу Riot).
AUTO_ATTACKERS = {
    "MasterYi", "Jax", "Tryndamere", "Fiora", "Kayle", "Belveth", "Warwick", "XinZhao",
    "Yasuo", "Yone", "Shyvana", "Nilah", "Irelia", "Udyr", "Gwen", "Viego", "Trundle",
}
# Маги с мгновенным бурстом (ассасины определяются по тегу Riot).
BURST_MAGES = {"Syndra", "Veigar", "Annie", "Brand", "Zoe", "Lux", "Vex", "Ahri", "Diana", "Gragas"}
# Невидимость (2 — постоянная). Контрольные варды и Oracle Lens при сумме >= 2.
STEALTH = {
    "Evelynn": 2, "Twitch": 2, "Shaco": 2, "Rengar": 1, "Khazix": 1, "Akali": 1, "MonkeyKing": 1,
    "Pyke": 1, "Vayne": 1, "Talon": 1, "Neeko": 1, "Senna": 1, "Qiyana": 1, "Wukong": 1,
}

# Что докупать против конкретной угрозы — под класс твоего чемпиона.
#   adc      — стрелки и крит-бойцы (физ. урон с автоатак)
#   ad        — бойцы и ассасины с физическим уроном
#   ap        — маги и чемпионы с магическим уроном
#   tank      — танки
#   enchanter — саппорты-баферы (Сорака, Джанна, Лулу…)
# Порядок ключей — приоритет: первыми идут предметы против самых опасных угроз.
COUNTER_ITEMS = {
    "heal":     {"adc": [3033], "ad": [6609], "ap": [3165], "tank": [3075], "enchanter": []},
    "burst_ad": {"adc": [3026, 6673], "ad": [3026, 3053], "ap": [3157], "tank": [], "enchanter": [3190]},
    "burst_ap": {"adc": [3156], "ad": [3156, 3053], "ap": [3102], "tank": [], "enchanter": [3190]},
    "magic":    {"adc": [3156, 3091], "ad": [3156], "ap": [3102],
                 "tank": [4401, 3065, 2504], "enchanter": [3190]},
    "phys":     {"adc": [3026], "ad": [6333], "ap": [3157],
                 "tank": [3143, 3110, 3075], "enchanter": [3190]},
    "tanks":    {"adc": [3036], "ad": [3071, 6694], "ap": [3135, 6653], "tank": [], "enchanter": []},
    "shields":  {"adc": [6695], "ad": [6695], "ap": [], "tank": [], "enchanter": []},
    "aa":       {"adc": [], "ad": [3143], "ap": [], "tank": [3110, 3143], "enchanter": []},
    "cc":       {"adc": [3139], "ad": [], "ap": [], "tank": [], "enchanter": [3222]},
    "frontline": {"adc": [], "ad": [3053, 6333], "ap": [], "tank": [], "enchanter": []},
    "stealth":  {c: [2055, 3364] for c in ("adc", "ad", "ap", "tank", "enchanter")},
}
COUNTERS_MAX = 5
# Предметы саппортов-баферов: по ним узнаём enchanter-а.
ENCHANTER_ITEMS = {6616, 4005, 2065, 3504, 6617, 3107, 3222, 6620}
THREAT_LABELS = {"heal": "Healing", "magic": "AP heavy", "phys": "AD heavy", "tanks": "Tanks",
                 "cc": "Lots of CC", "burst_ad": "AD burst", "burst_ap": "AP burst",
                 "shields": "Shields", "aa": "Auto-attackers", "stealth": "Stealth",
                 "frontline": "No frontline"}
THREAT_RU = {"heal": "лечение", "magic": "много магического урона", "phys": "много физического урона",
             "tanks": "танки", "cc": "много контроля", "burst_ad": "физический бурст",
             "burst_ap": "магический бурст", "shields": "щиты", "aa": "автоатакующие",
             "stealth": "невидимость", "frontline": "в твоей команде нет танка"}
SHARD_TENACITY = 5013


def champ_class(c):
    """Запасной вариант: класс по тегам Riot (используется, если по билду не понять)."""
    tags = c.get("tags") or []
    info = c.get("info") or {}
    main = tags[0] if tags else ""
    if main == "Marksman":
        return "adc"
    if main == "Tank" or (main == "Support" and "Tank" in tags):
        return "tank"
    return "ap" if info.get("magic", 0) > info.get("attack", 0) else "ad"


def build_class(build, champ):
    """Класс по предметам, которые билд реально покупает (надёжнее тегов Riot):
    Bel'Veth/Qiyana — физ. урон, Kayle/Teemo/Gwen — магический, Pyke — физ. и т.д."""
    items = ddragon()["items"]
    picks = []
    for b in build.get("itemBlocks", []):
        if b["type"] in (2, 3):  # основной билд и 3-й предмет
            picks += [it["itemId"] for it in b["items"]]
    full = [items[i] for i in picks
            if i in items and not is_boots(i) and items[i].get("gold", {}).get("total", 0) >= 2000]
    if sum(1 for i in picks if i in ENCHANTER_ITEMS) >= 2:
        return "enchanter"
    tags = [set(it.get("tags", [])) for it in full]
    ap = sum(1 for t in tags if "SpellDamage" in t)
    ad = sum(1 for t in tags if "Damage" in t)
    crit = sum(1 for t in tags if "CriticalStrike" in t)
    tanky = sum(1 for t in tags if t & {"Health", "Armor", "SpellBlock"} and not t & {"Damage", "SpellDamage"})
    marksman = champ and (champ.get("tags") or [""])[0] == "Marksman"
    if ap > ad:
        return "ap"
    if ad > 0:
        return "adc" if crit >= 2 or marksman else "ad"
    if tanky >= 2:
        return "tank"
    return champ_class(champ) if champ else "ad"


def _main_tag(c):
    return (c.get("tags") or [""])[0]


def ap_share(c):
    """Доля магического урона чемпиона: измеренная по реальным играм, если профиль есть,
    иначе по его билду или данным Riot."""
    prof = profiles().get(int(c["key"]))
    if prof:
        return prof["ap"]
    cls = _classes.get(int(c["key"]))
    if cls:
        return 1.0 if cls in ("ap", "enchanter") else 0.0
    info = c.get("info") or {}
    return 1.0 if info.get("magic", 0) > info.get("attack", 0) else 0.0


def _is_ap(c):
    return ap_share(c) >= 0.5


def _is_tank(c):
    cls = _classes.get(int(c["key"]))
    if cls:
        return cls == "tank"
    return _main_tag(c) == "Tank" or (c.get("info") or {}).get("defense", 0) >= 8


_classes = {}   # id врага -> класс по его билду (заполняется в analyze_enemies)


# Пороги проверены на 356 командах из реальных игр: при доле от 0.55 магический урон команды
# в среднем 65%, при доле до 0.32 — всего 32%.
MAGIC_HEAVY = 0.55
PHYS_HEAVY = 0.32


def magic_share(enemies):
    """Ожидаемая доля магического урона команды (танки и саппорты наносят меньше — вес вдвое ниже)."""
    magic = total = 0.0
    for c in enemies:
        w = 0.5 if _is_tank(c) or _main_tag(c) == "Support" else 1.0
        magic += w * ap_share(c)
        total += w
    return magic / total if total else 0.5


def analyze_enemies(enemy_ids, ally_ids=(), my_class="ad"):
    """Угрозы во вражеской команде (и пробелы в своей). Возвращает (угрозы, имена врагов, заметки)."""
    champs = ddragon()["champs"]
    enemies = [champs[e] for e in enemy_ids if e in champs]
    allies = [champs[a] for a in ally_ids if a in champs]
    notes = []
    if not enemies:
        return [], [], notes
    names = [c["name"] for c in enemies]
    threats = set()
    fresh = [e for e in enemy_ids if e in champs and e not in _classes]
    for e, cls in zip(fresh, parallel(enemy_class, fresh)):   # все враги — одним параллельным заходом
        if cls:
            _classes[e] = cls

    heal = sum(HEALERS.get(c["id"], 0) for c in enemies)
    ally_adc = any(_main_tag(c) == "Marksman" for c in allies)
    if heal >= 4 or (heal >= 2 and (my_class == "adc" or not ally_adc)):
        threats.add("heal")
    elif heal >= 2:
        notes.append("Антихил против умеренного лечения оставляю стрелку твоей команды.")

    if len(enemies) >= 3:
        share = magic_share(enemies)
        if share >= MAGIC_HEAVY:
            threats.add("magic")
        elif share <= PHYS_HEAVY:
            threats.add("phys")

    tanks = sum(1 for c in enemies if _is_tank(c))
    if tanks >= 2:
        threats.add("tanks")

    if sum(1 for c in enemies if c["id"] in CC_HEAVY) >= 3:
        threats.add("cc")

    burst = [c for c in enemies if (_main_tag(c) == "Assassin" or c["id"] in BURST_MAGES) and not _is_tank(c)]
    if len(burst) >= 2:
        ap = sum(1 for c in burst if _is_ap(c))
        if ap * 2 >= len(burst):
            threats.add("burst_ap")
        if ap * 2 <= len(burst):
            threats.add("burst_ad")

    if sum(SHIELDERS.get(c["id"], 0) for c in enemies) >= 2:
        threats.add("shields")

    if sum(1 for c in enemies if _main_tag(c) == "Marksman" or c["id"] in AUTO_ATTACKERS) >= 3:
        threats.add("aa")

    if sum(STEALTH.get(c["id"], 0) for c in enemies) >= 2:
        threats.add("stealth")

    # своя команда: если никто не может стоять впереди, бойцу нужны живучие предметы
    if my_class == "ad" and len(allies) >= 3 and not any("Tank" in (c.get("tags") or []) for c in allies):
        threats.add("frontline")

    order = list(COUNTER_ITEMS)
    return sorted(threats, key=order.index), names, notes


def counter_items(threats, my_class, already):
    items, valid = [], ddragon()["items"]
    for t in threats:
        for i in COUNTER_ITEMS[t].get(my_class, []):
            if i in valid and i not in items and i not in already:
                items.append(i)
    return items[:COUNTERS_MAX]


# ---- оппонент по линии

_profiles = {}


def _profile(champion_id):
    if champion_id not in _profiles:
        try:
            _profiles[champion_id] = opgg_profile(champion_id)
        except Exception:
            return None, None   # сбой не запоминаем: в следующий раз попробуем снова
    return _profiles[champion_id]


def main_role(champion_id):
    """Основная роль чемпиона (0 top … 4 support) по данным OP.GG."""
    return _profile(champion_id)[0]


def enemy_class(champion_id):
    """Класс врага по тому, что он реально собирает (ap / ad / adc / tank / enchanter) или None."""
    return _profile(champion_id)[1]


def role_odds(champ_ids):
    """{чемпион: {роль: вероятность}} для одной команды: перебираем все расстановки по ролям и
    взвешиваем их тем, как часто каждый чемпион играет на этой роли (мета OP.GG)."""
    ids = [c for c in dict.fromkeys(champ_ids) if c][:5]
    meta = opgg_meta()
    rate = {c: [meta.get(r, {}).get(c, {}).get("rate", 0) or 0.01 for r in range(5)] for c in ids}
    odds = {c: [0.0] * 5 for c in ids}
    total = 0.0
    for perm in itertools.permutations(range(5), len(ids)):
        w = 1.0
        for c, r in zip(ids, perm):
            w *= rate[c][r]
        total += w
        for c, r in zip(ids, perm):
            odds[c][r] += w
    return {c: {r: v / total for r, v in enumerate(vs)} for c, vs in odds.items()} if total else {}


LANE_SURE = 0.65   # с такой вероятностью считаем, что враг играет на твоей роли


def lane_opponent(enemy_ids, my_role):
    """Вражеский чемпион с той же ролью, что у тебя (оппонент по линии или вражеский лесник)."""
    if my_role not in (0, 1, 2, 3, 4) or not enemy_ids:
        return None
    try:
        odds = role_odds(enemy_ids)
    except Exception:   # меты нет — по основной роли, как раньше
        cands = [e for e in enemy_ids if main_role(e) == my_role]
        return cands[0] if len(cands) == 1 and len(enemy_ids) >= 3 else None
    best = max(odds, key=lambda c: odds[c][my_role], default=None)
    return best if best and odds[best][my_role] >= LANE_SURE else None


# ---- статистика против конкретного оппонента (OP.GG)

MATCHUP_MIN_GAMES = 300    # меньше игр по паре чемпионов — данные слишком шумные
MATCHUP_ITEM_MIN = 300     # столько покупок предметов в паре нужно, чтобы сравнивать частоты
MATCHUP_ITEM_PICK = 0.2    # предмет, который берут хотя бы в 20% игр этого матчапа…
MATCHUP_LIFT = 1.5         # …и в полтора раза чаще, чем обычно на этом чемпионе
MATCHUP_BOOTS_PICK = 0.55
MATCHUP_STARTER_PICK = 0.5
MATCHUP_RUNE_MIN = 150     # игр на странице рун
MATCHUP_RUNE_EDGE = 0.015  # насколько страница должна выигрывать чаще, чтобы заменить руны


def _wr(x, prior=20):
    """Винрейт со сглаживанием к 50%: маленькие выборки не выглядят лучше, чем есть."""
    return (x.get("win", 0) + prior / 2) / (x.get("play", 0) + prior)


def _clearly_better(a, b, edge):
    """Вариант a выигрывает чаще b не случайно: разница больше edge и 1.64 стандартной ошибки."""
    se = (0.25 / max(a.get("play", 0), 1) + 0.25 / max(b.get("play", 0), 1)) ** 0.5
    return _wr(a) - _wr(b) >= max(edge, 1.64 * se)


def matchup_plan(data, build, opp_id=None):
    """Что поменять под оппонента: предметы, ботинки, стартовый предмет, руны.
    None — данных нет; {"games": n, "few": True} — игр слишком мало."""
    if not data:
        return None
    # Сколько игр сыграно в паре, видно в списке матчапов. Раньше считали по заклинаниям, а там
    # OP.GG отдаёт лишь малую часть игр (44 вместо 1346) — и матчап отбрасывался как «мало игр».
    pair = next((c for c in data.get("counters") or [] if opp_id and c.get("champion_id") == opp_id), None)
    if pair:
        games, wins = pair.get("play", 0), pair.get("win", 0)
    else:
        spells = data.get("summoner_spells") or []
        games = sum(s.get("play", 0) for s in spells)
        wins = sum(s.get("win", 0) for s in spells)
    plan = {"games": games, "winrate": wins / games if games else None,
            "tip": (data.get("opponent_champion_tip") or "").strip(), "few": games < MATCHUP_MIN_GAMES}
    if plan["few"]:
        return plan

    items = ddragon()["items"]
    legendary = lambda i: (i in items and i not in BOOTS
                           and items[i].get("gold", {}).get("total", 0) >= 2000)
    # предметы основного билда (core) не повторяем; варианты 3-го предмета — можно:
    # если матчап выбирает один из них, он поднимается наверх
    have = {it["itemId"] for b in build["itemBlocks"] if b["type"] == 2 for it in b["items"]}
    # Обычная частота предмета на этом чемпионе — по статистике слотов coachless (доля покупок),
    # частота против оппонента — по OP.GG (доля покупок в этом матчапе).
    base = {}
    for rows in (build.get("_slots") or {}).values():
        for i, r in rows.items():
            base[i] = base.get(i, 0) + r.get("occurrence", 0)
    base_total = sum(base.values()) or 1
    last = [x for x in data.get("last_items") or [] if len(x.get("ids") or []) == 1]
    mu_total = sum(x.get("play", 0) for x in last) or 1
    add, lifts = [], {}
    for x in last:
        i = x["ids"][0]
        if not legendary(i) or i in have or x.get("pick_rate", 0) < MATCHUP_ITEM_PICK:
            continue
        share_mu = x.get("play", 0) / mu_total
        share_base = base.get(i, 0) / base_total
        lift = share_mu / share_base if share_base else 9.9
        if base and mu_total >= MATCHUP_ITEM_MIN and lift >= MATCHUP_LIFT:
            add.append(i)
            lifts[i] = (x.get("pick_rate", 0), lift)
    plan["lifts"] = lifts
    plan["items"] = sorted(add, key=lambda i: -lifts[i][1])[:3]

    boots = data.get("boots") or []
    plan["boots"] = (boots[0]["ids"][0] if boots and boots[0].get("ids")
                     and boots[0].get("pick_rate", 0) >= MATCHUP_BOOTS_PICK else None)
    starters = data.get("starter_items") or []
    first = next((i for i in (starters[0].get("ids") or []) if i not in POTIONS), None) if starters else None
    plan["starter"] = first if starters and starters[0].get("pick_rate", 0) >= MATCHUP_STARTER_PICK else None

    # Руны: меняем ключевую руну, только если в этом матчапе страница с другой ключевой
    # заметно чаще выигрывает, чем страница с ключевой из основного билда.
    plan["runes"] = None
    my_key = (build.get("runes") or {}).get("selectedRunes", [None])[0]
    known = ddragon().get("runes", {})
    pages = [r for r in data.get("runes") or [] if r.get("play", 0) >= MATCHUP_RUNE_MIN
             and len(r.get("primary_rune_ids") or []) == 4 and len(r.get("secondary_rune_ids") or []) == 2
             and len(r.get("stat_mod_ids") or []) == 3
             and all(i in known for i in r["primary_rune_ids"] + r["secondary_rune_ids"])]
    same = [r for r in pages if r["primary_rune_ids"][0] == my_key]
    if pages and same:
        best, mine = max(pages, key=_wr), max(same, key=lambda r: r["play"])
        if best["primary_rune_ids"][0] != my_key and _clearly_better(best, mine, MATCHUP_RUNE_EDGE):
            plan["runes"] = {
                "primaryTree": best["primary_page_id"], "secondaryTree": best["secondary_page_id"],
                "selectedRunes": best["primary_rune_ids"] + best["secondary_rune_ids"],
                "selectedShards": best["stat_mod_ids"],
                "_info": (best["primary_rune_ids"][0], my_key, best["win"] / best["play"],
                          mine["win"] / mine["play"], best["play"]),
            }
    return plan


def lane_items(opp_id, my_id, my_class, role):
    """Ранние компоненты против оппонента по линии."""
    champs = ddragon()["champs"]
    opp, me = champs.get(opp_id), champs.get(my_id)
    if not opp or not me:
        return []
    items = [1033 if _is_ap(opp) else 1029]  # Null-Magic Mantle / Cloth Armor
    if HEALERS.get(opp["id"], 0):
        items.append({"ap": 3916, "tank": 3076}.get(my_class, 3123))  # ранний антихил-компонент
    melee = (me.get("stats") or {}).get("attackrange", 0) < 300
    ranged = (opp.get("stats") or {}).get("attackrange", 0) >= 300
    if role == 0 and melee and ranged:
        items.insert(0, 1054)  # Doran's Shield против пока
    return items


def preferred_boots(threats):
    if "magic" in threats or "cc" in threats or "burst_ap" in threats:
        return 3111  # Mercury's Treads
    if "phys" in threats or "aa" in threats or "burst_ad" in threats:
        return 3047  # Plated Steelcaps
    return None


# ---------------------------------------------------------------- сборка

# Сортировка ситуативных предметов по влиянию на победу.
WPA_MIN_GAMES = 500   # меньше игр — оценка шумная, предмет оставляем в конце списка как есть
WPA_DROP = -1.5       # с такой оценкой (и от 1000 игр) предмет убираем из Late Game
WPA_KEEP = 4          # но в блоке всегда остаётся хотя бы столько предметов
LATE_MAX = 6          # длинные списки перегружают магазин в игре


def by_win_impact(items, stats, allow_drop=False):
    """(отсортированные предметы, убранные предметы). Сначала надёжные по убыванию WPA,
    затем предметы без надёжной статистики в исходном порядке."""
    ok = lambda i: i in stats and stats[i]["occurrence"] >= WPA_MIN_GAMES
    reliable = sorted((i for i in items if ok(i)), key=lambda i: -stats[i]["wpaOverall"])
    rest = [i for i in items if not ok(i)]
    dropped = []
    if allow_drop:
        bad = [i for i in reliable if stats[i]["wpaOverall"] <= WPA_DROP and stats[i]["occurrence"] >= 1000]
        while bad and len(reliable) + len(rest) > WPA_KEEP:
            worst = bad.pop()  # с конца — самый слабый
            reliable.remove(worst)
            dropped.append(worst)
    return reliable + rest, dropped


def itemset_uid(champion_id):
    # постоянный UUID на чемпиона (формат как у наборов Riot), чтобы перезаписывать один и тот же набор
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"metabuild/itemset/{champion_id}"))


def item_block(name, items):
    return {"type": name, "items": [{"id": str(i), "count": 1} for i in items]}


# Что собирать, если отстаёшь: защита от основного типа урона врагов (правила, не статистика).
BEHIND_ITEMS = {
    "adc": {"magic": [3156, 3026, 6673], "phys": [3026, 6673, 3156]},
    "ad":  {"magic": [3156, 3053, 3026], "phys": [6333, 3053, 3026]},
    "ap":  {"magic": [3102, 3157], "phys": [3157, 3102]},
}
DAMAGE_TAGS = {"Damage", "SpellDamage", "CriticalStrike", "AttackSpeed", "ArmorPenetration", "MagicPenetration"}
DEFENSE_TAGS = {"Health", "Armor", "SpellBlock"}


def ahead_behind(build, my_class, enemy_magic, exclude):
    """(предметы «если впереди», предметы «если отстаёшь») для бойцов, стрелков и магов."""
    if my_class not in BEHIND_ITEMS:
        return [], []
    items = ddragon()["items"]
    late = build.get("_slots", {}).get("late", {})
    cands = []
    for b in build["itemBlocks"]:
        if b["type"] in (3, 4):
            cands += [it["itemId"] for it in b["items"] if it["itemId"] not in cands]
    pure = [i for i in cands if i in items and i not in exclude
            and set(items[i].get("tags", [])) & DAMAGE_TAGS and not set(items[i].get("tags", [])) & DEFENSE_TAGS]
    def score(i):  # лучшая оценка WPA предмета на 3-м или позднем слоте (None — мало данных)
        vals = [r[i]["wpaOverall"] for r in (build.get("_slots", {}).get("3", {}), late)
                if i in r and r[i].get("occurrence", 0) >= WPA_MIN_GAMES]
        return max(vals) if vals else None
    pure = [i for i in pure if score(i) is None or score(i) > WPA_DROP]  # проигрышные не советуем
    pure.sort(key=lambda i: -(score(i) if score(i) is not None else -9))
    side = "magic" if enemy_magic >= 0.5 else "phys"
    behind = [i for i in BEHIND_ITEMS[my_class][side] if i in items and i not in exclude]
    return pure[:3], behind[:3]


# Сколько предметов показывать в блоках набора — короткий набор быстрее открывается
# в магазине и его проще читать во время игры.
NEXT_MAX = 4
SITU_MAX = 5
LATE_SHOW = 5
EXP_SHOW = 2
CORE_MIN_REL = 15     # % игр: вариант 1-го/2-го предмета должен быть достаточно популярным…
CORE_MIN_GAMES = 2000
CORE_EDGE = 1.0       # …и выигрывать заметно чаще популярного, чтобы его заменить


def is_final(i):
    """Готовый предмет (не компонент, не ботинки, не зелье)."""
    it = ddragon()["items"].get(i)
    return bool(it) and not it.get("into") and not is_boots(i) and i not in POTIONS


def better_core_item(popular, rows, exclude):
    """Вариант на этот слот, который выигрывает заметно чаще популярного, или None."""
    pop = rows.get(popular)
    cands = [{**r, "itemId": int(i)} for i, r in rows.items() if int(i) not in exclude and int(i) != popular
             and int(i) not in SNOWBALL and is_final(int(i)) and r.get("occurrenceRelative", 0) >= CORE_MIN_REL
             and r.get("occurrence", 0) >= CORE_MIN_GAMES]
    if not pop or pop.get("occurrence", 0) < CORE_MIN_GAMES or not cands:
        return None
    best = max(cands, key=lambda r: r["wpaOverall"])
    return best if best["wpaOverall"] >= pop["wpaOverall"] + CORE_EDGE else None


PURE_PEN = {3036, 3033, 6694}   # предметы, которые нужны в основном против брони
SNOWBALL = {3041}   # Mejai's: берут, когда уже ведут, поэтому в статистике он выглядит лучше, чем есть


def misfit(i, threats, my_class, enemy_magic):
    """Предмет хорош в среднем, но не в этой игре: защита не от того урона или пробивание без танков.
    Статистика «в среднем» завышает такие предметы — их покупают как раз тогда, когда они нужны."""
    tags = set((ddragon()["items"].get(i) or {}).get("tags", []))
    mr, armor = "SpellBlock" in tags, "Armor" in tags
    if mr and not armor and enemy_magic <= PHYS_HEAVY:
        return True
    if armor and not mr and enemy_magic >= 0.65:
        return True
    return my_class == "ad" and i in PURE_PEN and "tanks" not in threats and not (i == 3033 and "heal" in threats)


def fit_first(ids, threats, my_class, enemy_magic, keep=2):
    """Подходящие предметы — вперёд, неподходящие — в конец (и убираем, если есть из чего выбрать)."""
    good = [i for i in ids if not misfit(i, threats, my_class, enemy_magic)]
    return good if len(good) >= keep else good + [i for i in ids if i not in good]


def plan_build(build, threats=(), my_class="ad", lane=None, enemy_magic=0.5):
    """Собирает итоговую сборку из всех источников, без повторов:
    start, core (1-й предмет → ботинки → 2-й), situational, next, late, experimental.
    Возвращает словарь; changes — что поменяли относительно популярного билда (для окна)."""
    mu = (lane or {}).get("mu") or {}
    if mu.get("few"):
        mu = {}
    slots = build.get("_slots") or {}
    blocks = {b["type"]: [it for it in b["items"]] for b in build["itemBlocks"]}
    changes = []

    # --- старт: стартовый предмет (под оппонента, если есть данные) + ранние покупки
    pick = [it["itemId"] for it in blocks.get(0, []) if it.get("chooseOne")]
    extra = [it["itemId"] for it in blocks.get(0, []) if not it.get("chooseOne")]
    if mu.get("starter"):
        pick = [mu["starter"]] + [i for i in pick if i != mu["starter"]]
    start = list(dict.fromkeys(pick + extra + [it["itemId"] for it in blocks.get(1, [])]))

    # --- ядро: готовые предметы основного билда по порядку покупки
    core_raw = [it["itemId"] for it in blocks.get(2, []) if not it.get("chooseOne")]
    finals = [i for i in core_raw if is_final(i)]
    core, spill = finals[:2], finals[2:]
    for n, key in ((0, "1"), (1, "2")):
        if n < len(core) and slots.get(key):
            alt = better_core_item(core[n], slots[key], set(core))
            if alt:
                pop = slots[key].get(core[n], {})
                changes.append((n + 1, core[n], alt["itemId"], pop.get("wpaOverall", 0), alt["wpaOverall"]))
                core[n] = alt["itemId"]

    # --- ботинки: под всю вражескую команду, иначе как чаще берут против оппонента, иначе популярные
    boots_opts = [it["itemId"] for it in blocks.get(2, []) if it.get("chooseOne") and it["itemId"] in BOOTS]
    want = preferred_boots(threats) or mu.get("boots")
    if my_class in ("adc", "ap") and want not in boots_opts:
        want = None  # стрелкам и магам оставляем их ботинки, если защитные они почти не берут
    boots = want or (boots_opts[0] if boots_opts else None)
    core_line = core[:1] + ([boots] if boots else []) + core[1:]
    used = set(core) | ({boots} if boots else set())

    # --- ситуативные: предметы против оппонента, против состава врагов, «если отстаёшь»
    situ, reasons = [], []
    for i in mu.get("items", []):
        if i not in used and i not in situ:
            situ.append(i)
    if situ and lane:
        reasons.append(lane["name"])
    counters = counter_items(threats, my_class, used | set(situ))
    situ += counters
    reasons += [THREAT_LABELS[t] for t in threats if t != "frontline"]
    if "frontline" in threats:
        reasons.append("no tank")
    if threats:
        _, behind = ahead_behind(build, my_class, enemy_magic, used | set(situ))
        situ += behind[:max(0, SITU_MAX - len(situ))][:1]
    situ = situ[:SITU_MAX]
    early = [i for i in (lane or {}).get("early", []) if i not in situ and i not in start]
    used |= set(situ)

    # --- следующий предмет: варианты 3-го слота по влиянию на победу (+ «лишние» предметы ядра)
    nxt, _ = by_win_impact([it["itemId"] for it in blocks.get(3, [])], slots.get("3", {}))
    nxt = [i for i in dict.fromkeys(spill + nxt) if i not in used and is_final(i)]
    stacks = [i for i in nxt if i in SNOWBALL]
    nxt = fit_first([i for i in nxt if i not in SNOWBALL], threats, my_class, enemy_magic)[:NEXT_MAX]
    used |= set(nxt)

    # --- поздние предметы и эксперимент
    late, dropped = by_win_impact([it["itemId"] for it in blocks.get(4, [])], slots.get("late", {}), allow_drop=True)
    late = [i for i in dict.fromkeys(late) if i not in used and is_final(i)]
    stacks = list(dict.fromkeys(stacks + [i for i in late if i in SNOWBALL]))
    late = fit_first([i for i in late if i not in SNOWBALL], threats, my_class, enemy_magic)[:LATE_SHOW]
    used |= set(late)
    exp = [i for i, _ in build.get("_experimental", [])
           if i not in used and i not in SNOWBALL and not misfit(i, threats, my_class, enemy_magic)][:EXP_SHOW]
    dropped = [i for i in dropped if i not in used]   # не ругаем то, что сами советуем на другой слот

    return {"start": start, "early": early, "core": core_line, "situational": situ, "reasons": reasons,
            "next": nxt, "late": late, "stacks": stacks, "dropped": dropped, "experimental": exp, "changes": changes}


def local_plan(champion_id, role, enemies, lane):
    """Своя статистика из meta_build.db (если сборщик матчей запускали) или None."""
    try:
        import meta_stats
    except ImportError:
        return None
    if not meta_stats.available():
        return None
    dd = ddragon()
    ranged = {k for k, c in dd["champs"].items() if c.get("stats", {}).get("attackrange", 0) > 325}
    try:
        return meta_stats.situational(champion_id, role, list(enemies), (lane or {}).get("id"),
                                      dd["items"], ranged, dd.get("runes", {}))
    except Exception as e:
        log(f"  ! Своя статистика не посчиталась: {e}")
        return None


def warm_local():
    """Фоном держит в памяти игры из своей базы, чтобы план в выборе чемпиона
    считался сразу (иначе первый расчёт по большой базе занимает 10+ секунд)."""
    try:
        import meta_stats
    except ImportError:
        return
    while True:
        try:
            if meta_stats.available():
                dd = ddragon()
                ranged = {k for k, c in dd["champs"].items()
                          if c.get("stats", {}).get("attackrange", 0) > 325}
                meta_stats.warm(dd["items"], ranged)
        except Exception:
            pass   # не получилось — посчитается в выборе чемпиона, как раньше
        time.sleep(20 * 60)


def merge_local(plan, loc):
    """Ставит в план ядро, следующий предмет и ветки «впереди/позади» из своей статистики.
    Ситуативные предметы (антихил и т.п.) остаются, но без повторов."""
    core = list(loc["core"])
    if len([i for i in core if i not in BOOTS]) < 2:
        return plan
    if not any(i in BOOTS for i in core):   # своих данных по ботинкам мало — берём из общего плана
        boots = next((i for i in plan["core"] if i in BOOTS), None)
        if boots:
            core.insert(1, boots)
    used = set(core) | set(loc.get("bad", []))   # «плохие» по своей базе не берём и из общего билда
    nxt = [i for i in loc["next"] + plan["next"] if i not in used]
    nxt = list(dict.fromkeys(nxt))[:NEXT_MAX]
    used |= set(nxt)
    ahead = [i for i in loc["ahead"] if i not in used][:2]
    behind = [i for i in loc["behind"] if i not in used and i not in ahead][:2]
    situ = [i for i in plan["situational"] if i not in used]
    used |= set(ahead) | set(behind) | set(situ)
    late = [i for i in loc["late"] + plan["late"] if i not in used]
    late = list(dict.fromkeys(late))[:LATE_SHOW]
    return {**plan, "core": core, "next": nxt, "ahead": ahead, "behind": behind, "situational": situ,
            "late": late, "experimental": [i for i in plan["experimental"] if i not in used | set(late)],
            "changes": [], "local": loc}


def build_item_set(build, champion_id, champ_name, role, threats=(), my_class="ad", lane=None, enemy_magic=0.5,
                   plan=None):
    """Короткий набор для магазина: 5-7 блоков, ~20 предметов, без повторов."""
    plan = plan or plan_build(build, threats, my_class, lane, enemy_magic)
    blocks = []
    early = plan["early"] if lane else []
    skills = plan.get("skills") or {}
    order, top = ">".join(skills.get("order") or []), ">".join(skills.get("max") or [])
    blk = item_block("1. Start" + (f", early vs {lane['name']}" if early else "")
                     + (f" - skills {order}" if order else ""), plan["start"] + early)
    for it in blk["items"]:
        if it["id"] == "2003":
            it["count"] = 2
    blocks.append(blk)
    blocks.append(item_block("2. Core (in order)" + (f" - max {top}" if top else ""), plan["core"]))
    if plan["situational"]:
        label = ", ".join(plan["reasons"][:3]) or "this game"
        blocks.append(item_block(f"3. Situational: vs {label}", plan["situational"]))
    if plan["next"]:
        blocks.append(item_block("4. Next item (best first)", plan["next"]))
    if plan.get("ahead"):
        blocks.append(item_block("If ahead: 3rd item", plan["ahead"]))
    if plan.get("behind"):
        blocks.append(item_block("If behind: 3rd item", plan["behind"]))
    if plan["late"]:
        blocks.append(item_block("5. Late game (best first)", plan["late"]))
    if plan.get("stacks"):
        blocks.append(item_block("Only if far ahead", plan["stacks"]))
    if plan["experimental"]:
        blocks.append(item_block("Experimental: rare, high win rate", plan["experimental"]))

    title_role = ROLE_NAMES.get(role, "")
    return {
        "uid": itemset_uid(champion_id),
        "title": f"{PAGE_NAME} - {champ_name} {title_role}".strip(),
        "type": "custom",
        "map": "any",
        "mode": "any",
        "associatedChampions": [champion_id],
        "associatedMaps": [11, 12],
        "blocks": blocks,
        "preferredItemSlots": [],
        "sortrank": 0,
        "startedFrom": "blank",
    }
