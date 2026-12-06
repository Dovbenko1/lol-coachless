"""
Автоимпорт рун и предметов с coachless.gg в клиент League of Legends.

Скрипт следит за выбором чемпиона (champ select) через локальный API клиента (LCU).
Как только ты выбираешь/наводишь чемпиона, он:
  * берёт рекомендованный билд с coachless.gg (Emerald+, последний патч, твоя роль);
  * записывает руны в ПЕРВЫЙ слот страниц рун ("Meta Build - <чемпион>"), перезаписывая
    то, что там было, и делает эту страницу активной;
  * ставит набор предметов "Meta Build - <чемпион>" первым в списке, чтобы он сразу
    открывался в магазине в игре;
  * подстраивается под пики врагов (данные Riot Data Dragon): антихил против хила,
    сопротивление магии/броня против перекоса урона, пробивание против танков,
    стойкость (осколок рун + Mercury's Treads) против большого количества контроля.
    Когда враги выбирают новых чемпионов, билд обновляется;
  * сортирует ситуативные предметы по влиянию на победу (WPA с coachless) и убирает
    из списка явно проигрышные;
  * учитывает оппонента по линии (ранние компоненты) и союзников (антихил, фронтлайн);
  * берёт с OP.GG статистику против конкретного оппонента (линия или вражеский лесник):
    предметы, ботинки, стартовый предмет и руны, если по паре чемпионов хватает игр;
  * добавляет блок "Experimental" — редкие предметы с высоким WPA;
  * в выборе чемпиона показывает твою личную статистику предметов на этом чемпионе;
  * после каждой игры печатает разбор матча: цифры, разница с оппонентом на 10-й и
    15-й минуте, где и когда ты умирал, советы (прошлые игры: --last 5);
  * сохраняет историю игр в meta_build_history.json и считает тренды (--stats);
  * в выборе чемпиона пишет цель на игру — самую частую проблему прошлых игр.

Запуск:  python coachless_import.py
Только стандартная библиотека Python 3.8+.
"""

import base64
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

try:
    import climb   # подъём по рангу: LP после каждой игры, план по дням, стоп после серии поражений
except ImportError:
    climb = None

API = "https://api.coachless.gg/api"
LEAGUE_TIERS = [5, 6, 7]  # Emerald+ (как на сайте по умолчанию) — запасной вариант
# Ранги coachless: 3 Gold, 4 Platinum, 5 Emerald, 6 Diamond, 7 Master+ (ниже Gold данных нет)
RANK_TIER = {"IRON": 3, "BRONZE": 3, "SILVER": 3, "GOLD": 3, "PLATINUM": 4, "EMERALD": 5,
             "DIAMOND": 6, "MASTER": 7, "GRANDMASTER": 7, "CHALLENGER": 7}
TIER_NAMES = {3: "Gold+", 4: "Platinum+", 5: "Emerald+", 6: "Diamond+", 7: "Master+"}
RANK_MIN_GAMES = 2000      # меньше игр у билда на твоём ранге — расширяем выборку на ранг ниже
_rank = {"tier": None}
PAGE_NAME = "Meta Build"          # видимое название страницы рун и набора предметов
OLD_PAGE_PREFIX = "Coachless"    # так назывались страницы в прошлой версии скрипта
ITEMSET_UID_PREFIX = "coachless-"  # внутренняя метка наших наборов (в игре не видна)

# assignedPosition из LCU -> роль coachless (5 = основная роль чемпиона)
ROLES = {"top": 0, "jungle": 1, "middle": 2, "bottom": 3, "utility": 4}
ROLE_NAMES = {0: "Top", 1: "Jungle", 2: "Mid", 3: "ADC", 4: "Support"}

BLOCK_NAMES = {
    0: "Starter",
    1: "Early Game",
    2: "Core Build",
    3: "3rd Item (pick one)",
    4: "Late Game",
}

if sys.platform == "win32":
    os.system("")  # включает ANSI/UTF-8 вывод в консоли Windows
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass


def log(msg):
    print(time.strftime("[%H:%M:%S] ") + msg, flush=True)


# ---------------------------------------------------------------- coachless.gg

def http_json(url, body=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "coachless-import/1.0")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


# coachless.gg ограничивает число запросов в сутки (при превышении отвечает 429 на ~24 часа).
# Поэтому ответы кэшируются на диске, а при ограничении скрипт не долбит сервер, а ждёт
# указанного времени и пока берёт билды с OP.GG.
CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "meta_build_cache.json")
CACHE_TTL = 12 * 3600      # билды и статистика предметов меняются медленно
CACHE_MAX = 400
_disk = {}


class CoachlessLimited(Exception):
    def __init__(self, until):
        super().__init__(f"лимит запросов coachless.gg до {time.strftime('%d.%m %H:%M', time.localtime(until))}")
        self.until = until


def _cache():
    if not _disk:
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                _disk.update(json.load(f))
        except (OSError, ValueError):
            pass
        _disk.setdefault("entries", {})
        _disk.setdefault("blocked_until", 0)
    return _disk


def _cache_save():
    d = _cache()
    now = time.time()
    entries = {k: v for k, v in d["entries"].items() if now - v[0] < v[2]}
    d["entries"] = dict(sorted(entries.items(), key=lambda kv: kv[1][0])[-CACHE_MAX:])
    try:
        tmp = CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, CACHE_FILE)
    except OSError:
        pass


def cached(key, ttl, fetch):
    """Данные из кэша на диске, если они не старше ttl, иначе fetch() и сохранение."""
    d = _cache()
    hit = d["entries"].get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    data = fetch()
    d["entries"][key] = [time.time(), data, ttl]
    _cache_save()
    return data


def coachless_blocked_until():
    until = _cache().get("blocked_until", 0)
    return until if until > time.time() else 0


def coachless(path, body=None, ttl=CACHE_TTL):
    """Запрос к coachless.gg с кэшем на диске и соблюдением лимита."""
    key = "cl:" + path + ":" + json.dumps(body, sort_keys=True)

    def fetch():
        until = coachless_blocked_until()
        if until:
            raise CoachlessLimited(until)
        try:
            return http_json(API + path, body)
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise
            wait = 3600
            try:
                retry = json.loads(e.read().decode()).get("retryAt", "")
                m = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)", retry)
                if m:
                    import calendar
                    wait = calendar.timegm(tuple(int(x) for x in m.groups()) + (0, 0, 0)) - time.time()
                else:
                    wait = int(e.headers.get("Retry-After") or wait)
            except Exception:
                pass
            _cache()["blocked_until"] = time.time() + max(60, wait)
            _cache_save()
            raise CoachlessLimited(_cache()["blocked_until"])

    return cached(key, ttl, fetch)


_patch_cache = {"t": 0, "patches": None}


def recent_patches():
    """Два последних патча: [текущий, прошлый]."""
    if time.time() - _patch_cache["t"] > 3600 or not _patch_cache["patches"]:
        patches = coachless("/ChampionWinprob/GetPatches", ttl=3600)
        _patch_cache.update(t=time.time(), patches=[
            {"major": p["major"], "patch": p["patch"], "patchAdditions": 0} for p in patches[::-1][:2]])
    return _patch_cache["patches"]


def set_rank(lcu):
    """Запоминает ранг в соло-очереди (если его нет — флекс), чтобы брать данные с твоего уровня."""
    try:
        st, r = lcu.get("/lol-ranked/v1/current-ranked-stats")
        qm = (r or {}).get("queueMap", {}) if st == 200 else {}
        tier = next((qm.get(q, {}).get("tier") for q in ("RANKED_SOLO_5x5", "RANKED_FLEX_SR")
                     if qm.get(q, {}).get("tier") in RANK_TIER), None)
        _rank["tier"] = RANK_TIER.get(tier)
        _rank["name"] = tier
    except Exception:
        _rank["tier"] = None


def tier_chain():
    """Варианты выборки от твоего ранга вверх, затем шире: Diamond -> [6,7], [5,6,7]…
    (у coachless нет отдельных билдов только по Master+, поэтому Master+ начинает с Diamond+)."""
    t = _rank.get("tier")
    if not t:
        return [LEAGUE_TIERS]
    return [list(range(s, 8)) for s in range(min(t, 6), 2, -1)]


def fetch_builds(champion_id, role, patch=None, tiers=None):
    body = {
        "commonFilters": {
            "patch": patch or recent_patches()[0],
            "championIds": [champion_id],
            "matchupChampionIds": None,
            "leagueTiers": tiers or LEAGUE_TIERS,
            "regions": None,
            "role": role,
        }
    }
    return coachless("/ChampionWinprob/GetRecommendedBuilds", body)


def get_build(champion_id, role):
    """Возвращает (build, role). Если для роли нет данных — берёт основную роль чемпиона.
    Данные — с твоего ранга и выше; если там мало игр, выборка расширяется на ранг ниже."""
    # По очереди: твоя роль на текущем патче → основная роль → то же на прошлом патче
    # (в первые часы после выхода патча данных бывает мало).
    chain = tier_chain()
    data, build, tiers, patch = {}, None, LEAGUE_TIERS, None
    for n, tiers in enumerate(chain):
        data = {}
        for patch in recent_patches():
            for r in ([role, 5] if role != 5 else [5]):
                data = fetch_builds(champion_id, r, patch, tiers)
                if data.get("builds"):
                    break
            if data.get("builds"):
                break
        builds = data.get("builds") or []
        if builds:
            # Сайт бесплатно показывает "Most Popular" билд — берём его.
            build = next((b for b in builds if b.get("mostPopular")), builds[0])
            if build.get("occurrence", 0) >= RANK_MIN_GAMES or n == len(chain) - 1:
                break
    if not build:
        return None, None
    build["_tiers"] = tiers
    try:
        build["_slots"] = slot_stats(champion_id, data.get("role"), patch, tiers)
    except CoachlessLimited:
        build["_slots"] = {}
    except Exception as e:
        log(f"  ! Статистика предметов не загрузилась: {e}")
        build["_slots"] = {}
    build["_experimental"] = experimental_items(build)
    return build, data.get("role")


# Экспериментальные варианты: редкие, но с высоким WPA (вклад в шанс победы).
EXP_MIN_GAMES = 1000     # меньше — слишком шумная статистика
EXP_MAX_POPULARITY = 15  # % игр: выше — это уже не эксперимент, а мейнстрим
EXP_MIN_WPA = 0.5
EXP_MAX_ITEMS = 3


def _filters(champion_id, role, patch, tiers=None):
    return {"patch": patch, "championIds": [champion_id], "matchupChampionIds": None,
            "leagueTiers": tiers or LEAGUE_TIERS, "regions": None, "role": role}


def slot_stats(champion_id, role, patch, tiers=None):
    """Статистика предметов по слотам (1-й, 2-й, 3-й, 4-6-й предмет): сколько игр и WPA —
    вклад предмета в шанс победы. Те же данные, что в таблицах "1st Item / 2nd Item / ..."
    на бесплатной странице чемпиона."""
    out = {}
    for key, slots in (("1", [1]), ("2", [2]), ("3", [3]), ("late", [4, 5, 6])):
        rows = coachless("/ChampionWinprob/GetGlobalItemStatistics", {
            "commonFilters": _filters(champion_id, role, patch, tiers), "itemSlots": slots, "itemType": 1,
            "keystone": None, "starterId": None, "firstPurchaseId": None, "firstLegendaryId": None,
            "secondLegendaryId": None, "loadFirstEpicPurchase": False, "includeSupportItems": role == 4,
        })
        out[key] = {int(r["itemId"]): r for r in rows}
    return out


def experimental_items(build):
    """Предметы, которые редко собирают, но которые заметно повышают шанс победы."""
    # всё, что уже есть в наборе (включая Late Game), в эксперимент не попадает
    main = {it["itemId"] for b in build["itemBlocks"] for it in b["items"]}
    best = {}
    for rows in build.get("_slots", {}).values():
        for r in rows.values():
            if (r["occurrence"] >= EXP_MIN_GAMES and r["occurrenceRelative"] < EXP_MAX_POPULARITY
                    and r["wpaOverall"] >= EXP_MIN_WPA and r["itemId"] not in main):
                best[r["itemId"]] = max(best.get(r["itemId"], -99), r["wpaOverall"])
    items = ddragon()["items"]
    ranked = sorted(best, key=lambda i: -best[i])
    return [(i, best[i]) for i in ranked
            if i in items and i not in BOOTS and items[i].get("gold", {}).get("total", 0) >= 2000][:EXP_MAX_ITEMS]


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


# ------------------------------------------------- подстройка под врагов (Riot)

DDRAGON = "https://ddragon.leagueoflegends.com"
_dd = {"t": 0, "champs": {}, "items": {}}


def ddragon():
    """Чемпионы (по числовому id) и предметы из Data Dragon, кэш на час."""
    if time.time() - _dd["t"] > 3600 or not _dd["champs"]:
        ver = http_json(DDRAGON + "/api/versions.json")[0]
        champs = http_json(f"{DDRAGON}/cdn/{ver}/data/en_US/champion.json")["data"]
        items = http_json(f"{DDRAGON}/cdn/{ver}/data/en_US/item.json")["data"]
        trees = http_json(f"{DDRAGON}/cdn/{ver}/data/en_US/runesReforged.json")
        _dd["runes"] = {r["id"]: r["name"] for t in trees for s in t["slots"] for r in s["runes"]}
        _dd.update(
            t=time.time(),
            champs={int(c["key"]): c for c in champs.values()},
            items={int(k): v for k, v in items.items()
                   if v.get("gold", {}).get("purchasable") and v.get("maps", {}).get("11")},
        )
    return _dd


# Чемпионы с сильным лечением (2 — очень сильное). Антихил берём при сумме >= 2.
HEALERS = {
    "Aatrox": 2, "Soraka": 2, "Yuumi": 2, "Vladimir": 2, "Sylas": 2, "DrMundo": 2,
    "Warwick": 2, "Swain": 2, "Briar": 2, "Illaoi": 1, "Olaf": 1, "Nami": 1, "Sona": 1,
    "Volibear": 1, "Trundle": 1, "Fiddlesticks": 1, "Maokai": 1, "Zac": 1, "Nasus": 1,
    "Gwen": 1, "Kayn": 1, "Belveth": 1, "Viego": 1, "Senna": 1, "Milio": 1,
    "Seraphine": 1, "Udyr": 1, "Renekton": 1, "Irelia": 1, "Ambessa": 1,
}

# Чемпионы с большим количеством жёсткого контроля. Стойкость берём, если таких >= 3.
CC_HEAVY = {
    "Leona", "Nautilus", "Amumu", "Malphite", "Sejuani", "Lissandra", "Ashe", "Zyra",
    "Rell", "Alistar", "Thresh", "Blitzcrank", "Rammus", "Maokai", "Zac", "Ornn", "Sion",
    "Lux", "Neeko", "Veigar", "Vi", "JarvanIV", "Skarner", "Taric", "Braum", "Galio",
    "Nunu", "Poppy", "Rakan", "Morgana", "Annie", "Cassiopeia", "Chogath", "Bard",
    "Renata", "Pantheon", "Malzahar", "Syndra", "Hecarim", "Kennen", "MonkeyKing",
    "Seraphine", "Vex", "TwistedFate", "Warwick", "Nami",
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
BOOTS = {3006, 3009, 3020, 3047, 3111, 3158, 3005, 3010, 3013}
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
            if i in items and i not in BOOTS and items[i].get("gold", {}).get("total", 0) >= 2000]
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


def _is_ap(c):
    """Магический ли урон: по реальному билду врага, если он известен, иначе по данным Riot."""
    cls = _classes.get(int(c["key"]))
    if cls:
        return cls in ("ap", "enchanter")
    info = c.get("info") or {}
    return info.get("magic", 0) > info.get("attack", 0)


def _is_tank(c):
    cls = _classes.get(int(c["key"]))
    if cls:
        return cls == "tank"
    return _main_tag(c) == "Tank" or (c.get("info") or {}).get("defense", 0) >= 8


_classes = {}   # id врага -> класс по его билду (заполняется в analyze_enemies)


def magic_share(enemies):
    magic = phys = 0.0
    for c in enemies:
        w = 0.5 if _is_tank(c) or _main_tag(c) == "Support" else 1.0
        if _is_ap(c):
            magic += w
        else:
            phys += w
    return magic / (magic + phys) if magic + phys else 0.5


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
    for e in enemy_ids:
        if e in champs and e not in _classes:
            try:
                cls = enemy_class(e)
            except Exception:
                cls = None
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
        if share >= 0.6:
            threats.add("magic")
        elif share <= 0.3:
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
            _profiles[champion_id] = (None, None)
    return _profiles[champion_id]


def main_role(champion_id):
    """Основная роль чемпиона (0 top … 4 support) по данным OP.GG."""
    return _profile(champion_id)[0]


def enemy_class(champion_id):
    """Класс врага по тому, что он реально собирает (ap / ad / adc / tank / enchanter) или None."""
    return _profile(champion_id)[1]


def lane_opponent(enemy_ids, my_role):
    """Вражеский чемпион с той же ролью, что у тебя (оппонент по линии или вражеский лесник)."""
    if my_role not in (0, 1, 2, 3, 4) or len(enemy_ids) < 3:
        return None
    cands = [e for e in enemy_ids if main_role(e) == my_role]
    return cands[0] if len(cands) == 1 else None


# ---- OP.GG: билды против конкретного оппонента (официальный открытый API OP.GG)

OPGG_MCP = "https://mcp-api.op.gg/mcp"
OPGG_POS = {0: "top", 1: "jungle", 2: "mid", 3: "adc", 4: "support"}
MATCHUP_MIN_GAMES = 300    # меньше игр по паре чемпионов — данные слишком шумные
MATCHUP_ITEM_PICK = 0.2    # предмет, который берут хотя бы в 20% игр этого матчапа…
MATCHUP_LIFT = 1.5         # …и в полтора раза чаще, чем обычно на этом чемпионе
MATCHUP_BOOTS_PICK = 0.55
MATCHUP_STARTER_PICK = 0.5
MATCHUP_RUNE_MIN = 150     # игр на странице рун
MATCHUP_RUNE_EDGE = 0.015  # насколько страница должна выигрывать чаще, чтобы заменить руны
POTIONS = {2003, 2031, 2033}
_matchups = {}


def opgg_name(champ):
    """Bel'Veth -> BELVETH, Dr. Mundo -> DR_MUNDO, Nunu & Willump -> NUNU_WILLUMP."""
    n = re.sub(r"[.'’&]", "", champ["name"]).upper().strip()
    return re.sub(r"\s+", "_", n)


def opgg_call(tool, args, timeout=15, raw=False):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": {**args, "client_app": "MetaBuild/1.0"}}}
    req = urllib.request.Request(OPGG_MCP, data=json.dumps(body).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json, text/event-stream")
    req.add_header("User-Agent", "MetaBuild/1.0")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read().decode("utf-8", "replace")
    if not text.lstrip().startswith("{"):  # ответ в формате event-stream
        text = next(line[5:] for line in text.splitlines() if line.startswith("data:"))
    msg = json.loads(text)
    if msg.get("error"):
        raise RuntimeError(msg["error"].get("message", "ошибка OP.GG"))
    text = msg["result"]["content"][0]["text"]
    return text if raw else json.loads(text)


def opgg_analysis(champion_id, position):
    """Общая статистика чемпиона на OP.GG (билд, руны, роли) — кэш на диске.
    OP.GG отдаёт её в виде 'class X: поля' + 'X(значения)', переводим в словари."""
    import ast
    name = opgg_name(ddragon()["champs"][champion_id])

    def fetch():
        text = opgg_call("lol_get_champion_analysis",
                         {"game_mode": "ranked", "champion": name, "position": position}, raw=True)
        classes = {m.group(1): m.group(2).split(",") for m in re.finditer(r"^class (\w+): (.*)$", text, re.M)}
        body = re.sub(r"\b[A-Z]\w*\(", "(", text.strip().split("\n")[-1])
        for a, b in (("true", "True"), ("false", "False"), ("null", "None")):
            body = re.sub(rf"\b{a}\b", b, body)
        top = dict(zip(classes["LolGetChampionAnalysis"], ast.literal_eval(body)))
        data = dict(zip(classes["Data"], top["data"]))
        item = lambda x: dict(zip(classes["CoreItems"], x))
        items = lambda v: [item(x) for x in v] if isinstance(v, list) else ([item(v)] if v else [])
        summ = dict(zip(classes["Summary"], data["summary"]))
        positions = []
        for pos in summ.get("positions") or []:
            pd = dict(zip(classes["Position"], pos))
            st = dict(zip(classes["Stats"], pd["stats"]))
            roles = [(r[0], dict(zip(classes["Stats1"], r[1])).get("role_rate", 0)) for r in pd.get("roles") or []]
            positions.append({"name": pd["name"], "rate": st.get("role_rate", 0), "roles": roles})
        runes = data.get("runes")
        runes = [dict(zip(classes["Runes"], r)) for r in (runes if isinstance(runes, list) else [runes] if runes else [])]
        return {"damage_type": data.get("damage_type"), "positions": positions, "runes": runes,
                **{k: items(data.get(k)) for k in ("core_items", "boots", "starter_items", "last_items",
                                                    "fourth_items", "fifth_items", "sixth_items")}}

    return cached(f"opgg:analysis:{name}:{position}", CACHE_TTL, fetch)


OPGG_POS_ROLE = {"TOP": 0, "JUNGLE": 1, "MID": 2, "ADC": 3, "SUPPORT": 4}


def opgg_profile(champion_id):
    """(основная роль, класс по тому, что чемпион реально собирает) по данным OP.GG."""
    a = opgg_analysis(champion_id, "mid")  # позиция не важна: роли и тип урона приходят по всем позициям
    pos = max(a["positions"], key=lambda p: p["rate"], default=None)
    if not pos:
        return None, None
    role = OPGG_POS_ROLE.get(pos["name"])
    kind = max(pos["roles"], key=lambda r: r[1])[0] if pos["roles"] else ""
    dmg = a.get("damage_type")
    cls = {"TANK": "tank", "MAGE": "ap", "MARKSMAN": "adc", "FIGHTER": "ad", "CONTROLLER": "enchanter"}.get(kind)
    if kind == "SLAYER" or not cls:
        cls = "ap" if dmg == "AP" else "ad"
    if cls == "enchanter" and dmg == "AD":
        cls = "ad"
    return role, cls


def opgg_build(champion_id, role):
    """Запасной билд с OP.GG в формате coachless — когда coachless недоступен."""
    champ = ddragon()["champs"][champion_id]
    if role not in OPGG_POS:
        role = opgg_profile(champion_id)[0]
        role = role if role in OPGG_POS else 2
    a = opgg_analysis(champion_id, OPGG_POS[role])
    ids = lambda rows: [i for r in rows for i in r["ids"]]
    starter = ids(a["starter_items"][:1])
    core = a["core_items"][:1]
    if not core or not a["runes"]:
        return None, None
    r = a["runes"][0]
    late = []
    for i in ids(a["fifth_items"] + a["sixth_items"] + a["last_items"]):
        if i not in late and i not in core[0]["ids"]:
            late.append(i)
    build = {
        "winrate": None,  # у OP.GG винрейт сборки считается только по доигравшим до 3 предметов — завышен
        "keystone": r["primary_rune_ids"][0],
        "runes": {"primaryTree": r["primary_page_id"], "secondaryTree": r["secondary_page_id"],
                  "selectedRunes": r["primary_rune_ids"] + r["secondary_rune_ids"],
                  "selectedShards": r["stat_mod_ids"]},
        "itemBlocks": [
            {"type": 0, "items": [{"itemId": i, "chooseOne": i not in POTIONS} for i in starter]},
            {"type": 2, "items": [{"itemId": i, "chooseOne": False} for i in core[0]["ids"]]
                                 + [{"itemId": i, "chooseOne": True} for i in ids(a["boots"][:2])]},
            {"type": 3, "items": [{"itemId": i, "chooseOne": True} for i in ids(a["fourth_items"])]},
            {"type": 4, "items": [{"itemId": i, "chooseOne": False} for i in late]},
        ],
        "_slots": {}, "_experimental": [], "_tiers": None, "_source": "OP.GG",
    }
    return build, role


def opgg_matchup(my_id, opp_id, role):
    """Сырые данные OP.GG по паре чемпионов (кэш на сессию) или None."""
    key = (my_id, opp_id, role)
    if key not in _matchups:
        champs = ddragon()["champs"]
        try:
            res = opgg_call("lol_get_lane_matchup_guide", {
                "position": OPGG_POS[role], "my_champion": opgg_name(champs[my_id]),
                "opponent_champion": opgg_name(champs[opp_id])})
            _matchups[key] = res.get("data") or None
        except Exception as e:
            log(f"  ! OP.GG не ответил: {e}")
            _matchups[key] = None
    return _matchups[key]


def _wr(x, prior=20):
    """Винрейт со сглаживанием к 50%: маленькие выборки не выглядят лучше, чем есть."""
    return (x.get("win", 0) + prior / 2) / (x.get("play", 0) + prior)


def matchup_plan(data, build):
    """Что поменять под оппонента: предметы, ботинки, стартовый предмет, руны.
    None — данных нет; {"games": n, "few": True} — игр слишком мало."""
    if not data:
        return None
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
        if base and lift >= MATCHUP_LIFT:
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
        if best["primary_rune_ids"][0] != my_key and _wr(best) - _wr(mine) >= MATCHUP_RUNE_EDGE:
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


# ------------------------------------------------------------------------- LCU

class LCU:
    def __init__(self):
        self.base = None
        self.auth = None
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE

    def connect(self):
        port, token = self._find_credentials()
        if not port:
            self.base = None
            return False
        self.base = f"https://127.0.0.1:{port}"
        self.auth = "Basic " + base64.b64encode(f"riot:{token}".encode()).decode()
        return True

    @staticmethod
    def _find_credentials():
        # 1) аргументы запущенного процесса LeagueClientUx.exe
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-CimInstance Win32_Process -Filter \"Name='LeagueClientUx.exe'\").CommandLine"],
                capture_output=True, text=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout
            port = re.search(r"--app-port=(\d+)", out)
            token = re.search(r"--remoting-auth-token=([\w-]+)", out)
            if port and token:
                return port.group(1), token.group(1)
            install = re.search(r"--install-directory=([^\"]+)", out)
            dirs = [install.group(1).strip()] if install else []
        except Exception:
            dirs = []
        # 2) lockfile в папке установки
        dirs += [r"C:\Riot Games\League of Legends", r"D:\Riot Games\League of Legends"]
        for d in dirs:
            lf = os.path.join(d, "lockfile")
            if os.path.isfile(lf):
                try:
                    _, _, port, token, _ = open(lf).read().strip().split(":")
                    return port, token
                except Exception:
                    pass
        return None, None

    def request(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", self.auth)
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=10) as r:
                raw = r.read().decode()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, raw

    def get(self, path):
        return self.request("GET", path)


# --------------------------------------------------------------- применение

_champ_names = {}


def champion_name(lcu, champion_id):
    if champion_id not in _champ_names:
        st, data = lcu.get(f"/lol-champions/v1/inventories/{summoner_id(lcu)}/champions/{champion_id}")
        _champ_names[champion_id] = data.get("name") if st == 200 and isinstance(data, dict) else str(champion_id)
    return _champ_names[champion_id]


_summoner = {}


def summoner_id(lcu):
    if "id" not in _summoner:
        st, me = lcu.get("/lol-summoner/v1/current-summoner")
        if st != 200:
            raise RuntimeError("не удалось получить профиль призывателя")
        _summoner["id"] = me["summonerId"]
    return _summoner["id"]


def page_title(champ_name):
    return f"{PAGE_NAME} - {champ_name}"[:25]


def apply_runes(lcu, build, champ_name, threats=()):
    """Записывает руны в ПЕРВЫЙ слот страниц рун (перезаписывает то, что там было)."""
    runes = build["runes"]
    shards = list(runes["selectedShards"])
    if "cc" in threats and len(shards) == 3:
        shards[2] = SHARD_TENACITY  # нижний ряд: стойкость и сопротивление замедлению
    perks = runes["selectedRunes"] + shards
    page = {
        "name": page_title(champ_name),
        "primaryStyleId": runes["primaryTree"],
        "subStyleId": runes["secondaryTree"],
        "selectedPerkIds": perks,
        "current": True,
    }
    st, pages = lcu.get("/lol-perks/v1/pages")
    custom = sorted(
        (p for p in (pages if st == 200 else []) if p.get("isEditable") and p.get("isDeletable")),
        key=lambda p: p.get("order", 0),
    )
    # Старые страницы прошлых версий скрипта больше не нужны — удаляем.
    for p in custom[1:]:
        if p.get("name", "").startswith(OLD_PAGE_PREFIX):
            lcu.request("DELETE", f"/lol-perks/v1/pages/{p['id']}")

    if custom:
        first = custom[0]
        st, res = lcu.request("PUT", f"/lol-perks/v1/pages/{first['id']}",
                              {**first, **page, "id": first["id"], "order": first.get("order", 0)})
        if st in (200, 201, 204):
            lcu.request("PUT", "/lol-perks/v1/currentpage", first["id"])
            return True
        log(f"  ! Не удалось перезаписать первую страницу ({st}): {res}")
        return False

    st, res = lcu.request("POST", "/lol-perks/v1/pages", page)
    if st in (200, 201):
        return True
    log(f"  ! Руны не записаны ({st}): {res}")
    return False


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
    return bool(it) and not it.get("into") and i not in BOOTS and i not in POTIONS


def better_core_item(popular, rows, exclude):
    """Вариант на этот слот, который выигрывает заметно чаще популярного, или None."""
    pop = rows.get(popular)
    cands = [{**r, "itemId": int(i)} for i, r in rows.items() if int(i) not in exclude and int(i) != popular
             and is_final(int(i)) and r.get("occurrenceRelative", 0) >= CORE_MIN_REL
             and r.get("occurrence", 0) >= CORE_MIN_GAMES]
    if not pop or pop.get("occurrence", 0) < CORE_MIN_GAMES or not cands:
        return None
    best = max(cands, key=lambda r: r["wpaOverall"])
    return best if best["wpaOverall"] >= pop["wpaOverall"] + CORE_EDGE else None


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
    nxt = [i for i in spill + nxt if i not in used and is_final(i)]
    nxt = list(dict.fromkeys(nxt))[:NEXT_MAX]
    used |= set(nxt)

    # --- поздние предметы и эксперимент
    late, dropped = by_win_impact([it["itemId"] for it in blocks.get(4, [])], slots.get("late", {}), allow_drop=True)
    late = [i for i in dict.fromkeys(late) if i not in used and is_final(i)][:LATE_SHOW]
    used |= set(late)
    exp = [i for i, _ in build.get("_experimental", []) if i not in used][:EXP_SHOW]

    return {"start": start, "early": early, "core": core_line, "situational": situ, "reasons": reasons,
            "next": nxt, "late": late, "dropped": dropped, "experimental": exp, "changes": changes}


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
    blk = item_block("1. Start" + (f" + early vs {lane['name']}" if early else ""), plan["start"] + early)
    for it in blk["items"]:
        if it["id"] == "2003":
            it["count"] = 2
    blocks.append(blk)
    blocks.append(item_block("2. Core (buy in order)", plan["core"]))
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


SET_FILE = "MetaBuild.json"   # наш файл в Config/Champions/<чемпион>/Recommended/
_install = {}


def game_config_dir(lcu):
    if "dir" not in _install:
        st, d = lcu.get("/data-store/v1/install-dir")
        _install["dir"] = os.path.join(d, "Config") if st == 200 and isinstance(d, str) else None
    return _install["dir"]


def foreign_priority_sets(cfg):
    """Глобальные наборы других программ с флагом priority: они открываются в магазине у всех чемпионов."""
    found = []
    folder = os.path.join(cfg, "Global", "Recommended")
    for f in os.listdir(folder) if os.path.isdir(folder) else []:
        try:
            with open(os.path.join(folder, f), encoding="utf-8") as fh:
                d = json.load(fh)
            if d.get("priority"):
                found.append((f, d.get("title", f)))
        except (OSError, ValueError):
            pass
    return found


def write_set_file(cfg, champ_alias, new_set):
    """Пишет набор файлом с флагом priority — так игра сразу открывает его в магазине.
    Наборы через API клиента такой флаг теряют. Наши файлы у других чемпионов удаляет."""
    data = {
        "title": new_set["title"], "type": "custom", "map": "any", "mode": "any",
        "priority": True, "sortrank": 0,
        "blocks": [{"type": b["type"], "hideIfSummonerSpell": "", "showIfSummonerSpell": "",
                    "items": b["items"]} for b in new_set["blocks"]],
    }
    root = os.path.join(cfg, "Champions")
    for champ in os.listdir(root) if os.path.isdir(root) else []:
        folder = os.path.join(root, champ, "Recommended")
        f = os.path.join(folder, SET_FILE)
        if champ != champ_alias and os.path.isfile(f):
            os.remove(f)
        # копии наших старых наборов, которые клиент раньше выкладывал для игры (RIOT_ItemSet_N.json)
        for name in os.listdir(folder) if os.path.isdir(folder) else []:
            if name.startswith("RIOT_ItemSet_") and name.endswith(".json"):
                try:
                    with open(os.path.join(folder, name), encoding="utf-8") as fh:
                        title = json.load(fh).get("title", "")
                    if title.startswith(PAGE_NAME) or title.startswith(OLD_PAGE_PREFIX):
                        os.remove(os.path.join(folder, name))
                except (OSError, ValueError):
                    pass
    folder = os.path.join(root, champ_alias, "Recommended")
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, SET_FILE + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, os.path.join(folder, SET_FILE))  # игра не увидит недописанный файл


def apply_item_set(lcu, build, champion_id, champ_name, role, threats=(), my_class="ad", lane=None,
                   enemy_magic=0.5, plan=None):
    sid = summoner_id(lcu)
    path = f"/lol-item-sets/v1/item-sets/{sid}/sets"
    st, data = lcu.get(path)
    if st != 200 or not isinstance(data, dict):
        log(f"  ! Не удалось прочитать наборы предметов ({st})")
        return False
    new_set = build_item_set(build, champion_id, champ_name, role, threats, my_class, lane, enemy_magic, plan)

    def is_ours(s):
        title = s.get("title", "")
        return (str(s.get("uid", "")).startswith(ITEMSET_UID_PREFIX)
                or title.startswith(PAGE_NAME) or title.startswith(OLD_PAGE_PREFIX))

    # 1) основной способ — файл с priority (набор сразу открыт в магазине)
    cfg, alias = game_config_dir(lcu), (ddragon()["champs"].get(champion_id) or {}).get("id")
    written = False
    if cfg and alias:
        try:
            write_set_file(cfg, alias, new_set)
            written = True
        except OSError as e:
            log(f"  ! Не удалось записать набор в папку игры ({e}) — пишу через клиент")

    # 2) наборы в клиенте: свои убираем (иначе в игре будет два одинаковых),
    #    а если файл записать не вышло — используем клиент, как раньше
    others = [s for s in data.get("itemSets", []) if not is_ours(s)]
    had_ours = len(others) != len(data.get("itemSets", []))
    for i, s in enumerate(others, start=1):
        s["sortrank"] = i
    if written:
        if not had_ours:
            return True
        data["itemSets"] = others
    else:
        new_set["sortrank"] = 0
        data["itemSets"] = [new_set] + others
    data["timestamp"] = int(time.time() * 1000)
    st, res = lcu.request("PUT", path, data)
    if st in (200, 201, 204):
        return True
    if written:
        return True  # файл записан — набор в игре будет, не удалось только убрать старый из клиента
    log(f"  ! Предметы не записаны ({st}): {res}")
    return False


_build_cache = {}


_limit_note = {}
_last_sig = [None]   # что применено последним: (чемпион, роль, угрозы, линия) — без изменений не перезаписываем


def import_build(lcu, champion_id, position, enemies=(), allies=()):
    role = ROLES.get(position, 5)
    name = champion_name(lcu, champion_id)
    key = (champion_id, role)
    first_time = key not in _build_cache
    if first_time:
        log(f"Выбран {name} ({position or 'роль не назначена'}) — загружаю билд…")
        try:
            _build_cache[key] = get_build(champion_id, role)
        except Exception as e:
            if isinstance(e, CoachlessLimited):
                if _limit_note.get("until") != e.until:
                    _limit_note["until"] = e.until
                    log(f"  coachless.gg исчерпал дневной лимит запросов (до "
                        f"{time.strftime('%d.%m %H:%M', time.localtime(e.until))}). Пока беру билд с OP.GG.")
            else:
                log(f"  ! coachless.gg не ответил ({e}) — беру билд с OP.GG")
            try:
                _build_cache[key] = opgg_build(champion_id, role)
            except Exception as e2:
                log(f"  ! OP.GG тоже не ответил ({e2}). Повторю при следующем изменении пиков.")
                _build_cache[key] = (None, None)
    build, real_role = _build_cache[key]
    if not build:
        if first_time:
            log("  ! Для этого чемпиона нет билда")
        return True

    threats, names, notes, my_class, lane, emagic = [], [], [], "ad", None, 0.5
    dd = ddragon()
    iname = lambda i: dd["items"].get(i, {}).get("name", str(i))
    try:
        me = dd["champs"].get(champion_id)
        my_class = build_class(build, me)
        threats, names, notes = analyze_enemies(enemies, allies, my_class)
        foes = [dd["champs"][e] for e in enemies if e in dd["champs"]]
        emagic = magic_share(foes) if foes else 0.5
        opp = lane_opponent(enemies, real_role)
        if opp:
            lane = {"id": opp, "name": dd["champs"][opp]["name"],
                    "early": lane_items(opp, champion_id, my_class, real_role) if real_role in (0, 2, 3) else [],
                    "mu": matchup_plan(opgg_matchup(champion_id, opp, real_role), build)}
    except Exception as e:
        log(f"  ! Не удалось проанализировать команды: {e}")
    sig = (champion_id, real_role, tuple(threats), lane, tuple(notes), round(emagic, 1))
    if sig == _last_sig[0]:
        return True  # пики изменились, но на билд это не влияет — молчим
    if not first_time:
        log("Изменился состав команд — обновляю билд…")
    if names:
        found = ", ".join(THREAT_RU[t] for t in threats) or "ничего особенного"
        log(f"  Враги: {', '.join(names)} → {found}")
        for n in notes:
            log(f"  {n}")
    rune_build = build
    if lane:
        mu, who = lane["mu"], "вражеский лесник" if real_role == 1 else "оппонент по линии"
        if not mu:
            log(f"  {who.capitalize()}: {lane['name']} (OP.GG без данных)")
        elif mu["few"]:
            log(f"  {who.capitalize()}: {lane['name']} — на OP.GG мало игр по этой паре ({mu['games']}), "
                f"оставляю общий билд")
        else:
            log(f"  {who.capitalize()}: {lane['name']} — OP.GG, {mu['games']} игр, "
                f"твой винрейт в паре {100 * mu['winrate']:.0f}%")
            if mu["items"]:
                log("    против него берут чаще обычного: " + ", ".join(
                    f"{iname(i)} ({100 * mu['lifts'][i][0]:.0f}% игр, в {mu['lifts'][i][1]:.1f} раза чаще)"
                    for i in mu["items"]))
            boots = mu["boots"] if not preferred_boots(threats) else None  # ботинки под всю команду важнее
            extra = [f"{t}: {iname(i)}" for t, i in (("ботинки", boots), ("старт", mu["starter"])) if i]
            if extra:
                log("    " + ", ".join(extra))
            if mu["runes"]:
                k, old, wr_new, wr_old, n = mu["runes"]["_info"]
                log(f"    руны под матчап: {dd['runes'].get(k, k)} вместо {dd['runes'].get(old, old)} "
                    f"({100 * wr_new:.1f}% против {100 * wr_old:.1f}% побед, {n} игр)")
                rune_build = {**build, "runes": mu["runes"]}
            if mu["tip"]:
                log(f"    совет OP.GG: {mu['tip']}")
        if lane["early"] and not (mu and not mu["few"] and mu["items"]):
            log(f"    ранние компоненты: {', '.join(iname(i) for i in lane['early'])}")

    plan = plan_build(build, threats, my_class, lane, emagic)
    loc = local_plan(champion_id, real_role, enemies, lane)
    if loc and loc.get("few"):
        if first_time:
            log(f"  Своя база: {loc['games']} игр на {name} в этой роли — мало, беру общий билд")
    elif loc:
        plan = merge_local(plan, loc)
        if plan.get("local"):
            log(f"  Своя база: {loc['games']} игр на {name}, похожих на этот состав ≈ {loc['eff']:.0f}")
            for i in plan["core"]:
                if i in loc["why"]:
                    est, n = loc["why"][i]
                    log(f"    {iname(i)}: {100 * est:+.1f}% к победе (≈{n:.0f} похожих игр)")
            if loc.get("runes"):
                rune_build = {**build, "runes": loc["runes"]}
                log(f"    руны из своей базы (как на KR): "
                    f"{dd['runes'].get(loc['runes']['selectedRunes'][0], '?')} "
                    f"({100 * loc['runes']['_info'][0]:+.1f}% к победе)")
    try:
        for n, old, new, w_old, w_new in plan["changes"]:
            log(f"  {n}-й предмет: {iname(new)} вместо популярного {iname(old)} "
                f"(влияние на победу {w_new:+.2f} против {w_old:+.2f})")
        log("  Сборка: " + " → ".join(iname(i) for i in plan["core"]) +
            (f"  | дальше: {' / '.join(iname(i) for i in plan['next'][:3])}" if plan["next"] else ""))
        if plan["situational"]:
            log(f"  Ситуативно: {', '.join(iname(i) for i in plan['situational'])}")
        for key, label in (("ahead", "Если впереди"), ("behind", "Если отстаёшь")):
            if plan.get(key):
                log(f"  {label}: {' / '.join(iname(i) for i in plan[key])}")
        if first_time:
            if plan["dropped"]:
                log("  Не советую (часто проигрывают): " + ", ".join(iname(i) for i in plan["dropped"]))
            if plan["experimental"]:
                log("  Эксперимент: " + ", ".join(iname(i) for i in plan["experimental"]))
            mine = personal_items(dd["champs"].get(champion_id, {}).get("name", name))
            if mine:
                log("  " + mine)
    except Exception:
        pass

    r = apply_runes(lcu, rune_build, name, threats)
    i = apply_item_set(lcu, build, champion_id, name, real_role, threats, my_class, lane, emagic, plan)
    _last_sig[0] = sig if (r and i) else None
    log(f"  {'✓' if r else '✗'} Руны   {'✓' if i else '✗'} Предметы   "
        f"(роль: {ROLE_NAMES.get(real_role, '?')}, " +
        (f"винрейт {build['winrate']}%, " if build.get("winrate") is not None else "") +
        (f"источник {build['_source']})" if build.get("_source")
         else f"данные {TIER_NAMES.get(min(build.get('_tiers') or [5]), 'Emerald+')})"))
    return True


def ally_picks(session):
    cell = session.get("localPlayerCellId")
    return tuple(sorted(p["championId"] for p in session.get("myTeam", [])
                        if p.get("championId") and p.get("cellId") != cell))


def enemy_picks(session):
    return tuple(sorted(p["championId"] for p in session.get("theirTeam", []) if p.get("championId")))


def my_pick(session):
    cell = session.get("localPlayerCellId")
    for p in session.get("myTeam", []):
        if p.get("cellId") == cell:
            champ = p.get("championId") or 0
            return champ, (p.get("assignedPosition") or "").lower()
    return 0, ""


# ------------------------------------------------------------ разбор после игры

QUEUES = {420: "Ranked Solo", 440: "Ranked Flex", 400: "Normal Draft", 430: "Normal Blind",
          480: "Swiftplay", 490: "Quickplay", 450: "ARAM", 700: "Clash"}
POS_TO_ROLE = {"top": "top", "jungle": "jungle", "middle": "mid", "bottom": "adc", "utility": "support"}
ROLE_RU = {"top": "Top", "jungle": "Jungle", "mid": "Mid", "adc": "ADC", "support": "Support", "lane": "Lane"}
SMITE = 11
HISTORY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "meta_build_history.json")
HISTORY_MAX = 300
OBJ_NAMES = {"DRAGON": "дракона", "BARON_NASHOR": "Барона", "RIFTHERALD": "Герольда", "ATAKHAN": "Атакхана"}
ZONE_RU = {"own": "своя половина", "river": "река", "enemy_jungle": "чужой лес", "enemy_lane": "чужая линия"}
VISION_LOW = {"support": 1.5, "jungle": 0.8}
CS_GOAL = {"jungle": 6}
GOAL_STREAK = 3   # столько игр подряд без проблемы — цель считается освоенной
GOAL_SKIP = {"opp_gold", "dmg", "throw", "unspent"}   # следствия, а не то, чем можно управлять в игре
DEATH_KEYS = {"obj_deaths", "early_deaths", "deep", "picks", "solo"}

# Проблема -> (как называется в трендах, цель на следующую игру)
PROBLEMS = {
    "vision": ("мало обзора", lambda r: f"обзор от {VISION_LOW.get(r, 0.5)} очка в минуту — вард перед каждым объектом"),
    "pinks": ("нет контрольных вардов", lambda r: "купить минимум 2 контрольных варда за игру"),
    "deaths": ("много смертей", lambda r: "умирать не чаще одного раза в 4 минуты"),
    "early_deaths": ("ранние смерти", lambda r: "ни одной смерти до 10-й минуты"),
    "deep": ("смерти на чужой половине", lambda r: "не заходить на чужую половину карты без обзора и союзников"),
    "picks": ("ловят одного", lambda r: "после линии не ходить в одиночку: рядом должен быть союзник"),
    "obj_deaths": ("смерти перед объектами", lambda r: "за минуту до дракона или Барона не драться и не умирать"),
    "solo": ("проигранные 1 на 1", lambda r: "не принимать размен 1 на 1 с оппонентом без преимущества"),
    "lane": ("отставание к 10-й минуте", lambda r: "к 10-й минуте не отстать от оппонента по золоту"),
    "cs": ("слабый фарм", lambda r: f"фарм от {CS_GOAL.get(r, 7)} в минуту"),
    "kp": ("низкое участие в убийствах", lambda r: "участие в убийствах от 40%"),
    "dmg": ("мало урона", lambda r: "в драках дольше жить и бить ближайшую безопасную цель"),
    "dragons": ("проигранные драконы", lambda r: "забрать больше драконов, чем враг"),
    "opp_gold": ("отставание от оппонента", lambda r: "закончить игру не беднее оппонента"),
    "throw": ("упущенное преимущество", lambda r: "после выигранной линии сразу забирать башню или дракона"),
    "unspent": ("непотраченное золото", lambda r: "возвращаться на базу перед важными драками"),
}


def _cs(p):
    return p["stats"].get("totalMinionsKilled", 0) + p["stats"].get("neutralMinionsKilled", 0)


def plural(n, one, few, many):
    """plural(42, "очко", "очка", "очков") -> "очка"."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _mmss(sec):
    return f"{int(sec) // 60}:{int(sec) % 60:02d}"


def guess_role(p, team):
    """Роль игрока по косвенным признакам (в данных матча линии указаны ненадёжно)."""
    if SMITE in (p.get("spell1Id"), p.get("spell2Id")):
        return "jungle"
    if p is min(team, key=_cs):
        return "support"
    champ = ddragon()["champs"].get(p["championId"]) or {}
    if (champ.get("tags") or [""])[0] == "Marksman":
        return "adc"
    lane = (p.get("timeline") or {}).get("lane")
    return {"TOP": "top", "MIDDLE": "mid"}.get(lane, "lane")


def newest_game(lcu):
    st, data = lcu.get("/lol-match-history/v1/products/lol/current-summoner/matches?begIndex=0&endIndex=2")
    games = ((data or {}).get("games") or {}).get("games") or [] if st == 200 else []
    return max(games, key=lambda g: g.get("gameCreation", 0)) if games else None


def my_puuid(lcu):
    if "puuid" not in _summoner:
        st, me = lcu.get("/lol-summoner/v1/current-summoner")
        _summoner["puuid"] = me.get("puuid") if st == 200 else None
    return _summoner["puuid"]


# ---- история игр (файл рядом со скриптом)

def load_history():
    try:
        with open(HISTORY_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_record(rec):
    hist = [r for r in load_history() if r.get("id") != rec["id"]] + [rec]
    hist.sort(key=lambda r: r.get("ts", 0))
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(hist[-HISTORY_MAX:], f, ensure_ascii=False)
    except OSError:
        pass


def recent_records(n=20, role=None):
    """Последние n игр на Ущелье 5 на 5 (если по роли набралось 3+ игр — только по ней)."""
    hist = [r for r in load_history() if r.get("sr")]
    if role:
        same = [r for r in hist if r.get("role") == role]
        if len(same) >= 3:
            hist = same
    return hist[-n:]


PERSONAL_MIN_GAMES = 5   # игр на чемпионе, чтобы показывать статистику
PERSONAL_MIN_ITEM = 2    # игр с предметом


def personal_items(champ_name):
    """Строка вида 'Твои предметы на Nocturne (8 игр, 5-3): Eclipse 4-1, Hubris 1-2'."""
    recs = [r for r in load_history() if r.get("champ") == champ_name and r.get("items") is not None]
    if len(recs) < PERSONAL_MIN_GAMES:
        return None
    items = ddragon()["items"]
    stat = {}
    for r in recs:
        for i in set(r["items"]):
            it = items.get(i)
            if it and i not in BOOTS and it.get("gold", {}).get("total", 0) >= 2000:
                w, g = stat.get(i, (0, 0))
                stat[i] = (w + bool(r["win"]), g + 1)
    rows = sorted(((i, w, g) for i, (w, g) in stat.items() if g >= PERSONAL_MIN_ITEM), key=lambda x: (-x[2], -x[1]))
    if not rows:
        return None
    wins = sum(1 for r in recs if r["win"])
    return (f"Твои предметы на {champ_name} ({len(recs)} игр, {wins}-{len(recs) - wins}): " +
            ", ".join(f"{items[i]['name']} {w}-{g - w}" for i, w, g in rows[:6]))


def recurring(recs):
    """[(ключ проблемы, в скольких играх встретилась)] по убыванию."""
    count = {}
    for r in recs:
        for key in r.get("tags", []):
            if key in PROBLEMS:
                count[key] = count.get(key, 0) + 1
    order = list(PROBLEMS)
    return sorted(count.items(), key=lambda kv: (-kv[1], order.index(kv[0])))


def pick_goal(role=None):
    """Цель на игру: самая частая проблема последних 10 игр (минимум в 2 и в 40% из них)."""
    recs = recent_records(10, role)
    if role is None and recs:
        roles = [r.get("role") for r in recs]
        role = max(set(roles), key=roles.count)
    top = [(k, c) for k, c in recurring(recs) if k not in GOAL_SKIP]
    # цель, которая выполнена 3 игры подряд, освоена — переходим к следующей проблеме
    last3 = recs[-GOAL_STREAK:]
    mastered = {k for k, _ in top
                if len(last3) == GOAL_STREAK and all(k not in r.get("tags", []) for r in last3)}
    fresh = [(k, c) for k, c in top if k not in mastered]
    if not fresh or fresh[0][1] < 2:
        return None
    if not mastered and fresh[0][1] < 0.4 * len(recs):
        return None
    key, cnt = fresh[0]
    done = next((k for k, _ in top if k in mastered and top[0][0] == k), None)
    return {"key": key, "text": PROBLEMS[key][1](role), "count": cnt, "games": len(recs), "mastered": done}


def trend_state():
    """(главная проблема, в скольких играх, из скольких) по последним 20 играм или None."""
    recs = recent_records(20)
    top = recurring(recs)
    if len(recs) < 3 or not top or top[0][1] < 0.5 * len(recs):
        return None
    return top[0][0], top[0][1], len(recs)


def trend_line(prev):
    """Строка о тренде — только если он изменился после последней игры."""
    cur = trend_state()
    if not cur or cur == prev:
        return None
    key, cnt, total = cur
    text = f"Тренд: «{PROBLEMS[key][0]}» — в {cnt} из последних {total} игр"
    if prev and prev[0] == key and prev[2] == total:
        better = cnt < prev[1]
        text += f" (было {prev[1]}{' — становится лучше' if better else ''})"
    elif prev and prev[0] != key:
        text += f" (раньше главной проблемой было «{PROBLEMS[prev[0]][0]}»)"
    return text + "."


def print_trends(n=20):
    recs = recent_records(n)
    line = "─" * 62
    if len(recs) < 3:
        print(f"\nДля трендов нужно минимум 3 сыгранные игры (сейчас {len(recs)}).\n")
        return
    wins = [r for r in recs if r["win"]]
    loss = [r for r in recs if not r["win"]]
    print("\n" + line)
    print(f"  ТРЕНДЫ · последние {len(recs)} игр · побед {len(wins)}, поражений {len(loss)} "
          f"({100 * len(wins) / len(recs):.0f}%)")
    print(line)
    top = [(k, c) for k, c in recurring(recs) if c >= 2]
    if top:
        print("  Что повторяется:")
        for key, cnt in top[:5]:
            print(f"   - {PROBLEMS[key][0]} — в {cnt} играх из {len(recs)}")

    def avg(rs, f):
        vals = [r[f] for r in rs if r.get(f) is not None]
        return sum(vals) / len(vals) if vals else 0

    print(f"\n  В среднем:  KDA {avg(recs, 'k'):.1f}/{avg(recs, 'd'):.1f}/{avg(recs, 'a'):.1f}   "
          f"фарм {avg(recs, 'cspm'):.1f}/мин   обзор {avg(recs, 'vpm'):.1f}/мин   "
          f"участие {avg(recs, 'kp'):.0f}%")
    if wins and loss:
        print("\n  Победы против поражений:")
        rows = [("смертей за игру", "d", "{:.1f}"), ("смертей до 10-й минуты", "early", "{:.1f}"),
                ("участие в убийствах, %", "kp", "{:.0f}"), ("фарм в минуту", "cspm", "{:.1f}"),
                ("обзор в минуту", "vpm", "{:.1f}"), ("золото к 10-й против оппонента", "gd10", "{:+.0f}"),
                ("драконов у команды", "drag", "{:.1f}")]
        for name, f, fmt in rows:
            if any(r.get(f) is not None for r in wins) and any(r.get(f) is not None for r in loss):
                print(f"   {name:<32} {fmt.format(avg(wins, f)):>7}  /  {fmt.format(avg(loss, f))}")
    by = {}
    for r in recs:
        w, g = by.get(r["champ"], (0, 0))
        by[r["champ"]] = (w + bool(r["win"]), g + 1)
    print("\n  Чемпионы (победы-поражения):  " + "   ".join(
        f"{c} {w}-{g - w}" for c, (w, g) in sorted(by.items(), key=lambda kv: -kv[1][1])[:6]))
    goal = pick_goal()
    if goal:
        print(f"\n  Главная цель сейчас: {goal['text']}.")
    print(line + "\n", flush=True)


# ---- таймлайн матча

def _zone(pos, team_id):
    x, y = pos.get("x", 0), pos.get("y", 0)
    in_lane = x < 2000 or y > 12900 or x > 12900 or y < 2000 or abs(x - y) < 1100
    if abs(x + y - 14900) < 1400 and not in_lane:
        return "river"
    if (x + y < 14900) == (team_id == 100):
        return "own"
    return "enemy_lane" if in_lane else "enemy_jungle"


def timeline_stats(lcu, game_id, me, opp, team, foes):
    """Разница с оппонентом на 10-й и 15-й минуте и подробности каждой смерти."""
    st, t = lcu.get(f"/lol-match-history/v1/game-timelines/{game_id}")
    frames = t.get("frames") if st == 200 and isinstance(t, dict) else None
    if not frames:
        return None
    pid = me["participantId"]
    oid = opp["participantId"] if opp else None
    theirs = {p["participantId"] for p in foes}

    def diff(minute):
        if oid is None or len(frames) <= minute:
            return None
        pf = frames[minute].get("participantFrames") or {}
        a, b = pf.get(str(pid)) or pf.get(pid), pf.get(str(oid)) or pf.get(oid)
        if not a or not b:
            return None
        cs = lambda f: f.get("minionsKilled", 0) + f.get("jungleMinionsKilled", 0)
        return {"gold": a.get("totalGold", 0) - b.get("totalGold", 0), "cs": cs(a) - cs(b)}

    events = sorted((e for f in frames for e in f.get("events") or []), key=lambda e: e.get("timestamp", 0))
    kills = [e for e in events if e.get("type") == "CHAMPION_KILL"]
    objs = [e for e in events if e.get("type") == "ELITE_MONSTER_KILL"
            and e.get("killerId") in theirs and e.get("monsterType") in OBJ_NAMES]
    deaths = []
    for e in kills:
        if e.get("victimId") != pid:
            continue
        ts = e["timestamp"]
        enemies = 1 + len(e.get("assistingParticipantIds") or [])
        # рядом по времени умирал кто-то ещё — это командная драка, а не «поймали одного»
        fight = any(o is not e and abs(o["timestamp"] - ts) <= 15000 for o in kills)
        obj = next((o for o in objs if 0 < o["timestamp"] - ts <= 75000), None)
        deaths.append({
            "t": ts // 1000, "zone": _zone(e.get("position") or {}, me["teamId"]), "n": enemies,
            "pick": enemies >= 2 and not fight,
            "solo": enemies == 1 and e.get("killerId") == oid and ts < 14 * 60000,
            "obj": (obj["monsterType"], (obj["timestamp"] - ts) // 1000) if obj else None,
        })
    return {"d10": diff(10), "d15": diff(15), "deaths": deaths}


def analyze_game(lcu, game_id, my_pos="", goal=None, quiet=False):
    """Разбор матча: цифры, по минутам, сравнение с оппонентом, что получилось и советы.
    Результат сохраняется в историю; quiet=True — только сохранить, ничего не печатать."""
    st, g = lcu.get(f"/lol-match-history/v1/games/{game_id}")
    if st != 200 or not isinstance(g, dict) or len(g.get("participants", [])) < 2:
        return False
    dur = g.get("gameDuration", 0)
    if dur < 300:
        if not quiet:
            log("Матч был слишком коротким (ремейк) — разбор не делаю.")
        return True
    puuid = my_puuid(lcu)
    pid = next((i["participantId"] for i in g["participantIdentities"]
                if i.get("player", {}).get("puuid") == puuid), None)
    me = next((p for p in g["participants"] if p["participantId"] == pid), None)
    if not me:
        return False

    champs = ddragon()["champs"]
    cname = lambda p: (champs.get(p["championId"]) or {}).get("name", "?")
    team = [p for p in g["participants"] if p["teamId"] == me["teamId"]]
    foes = [p for p in g["participants"] if p["teamId"] != me["teamId"]]
    s = me["stats"]
    mins = dur / 60
    sr = g.get("mapId") == 11 and len(team) == 5
    role = POS_TO_ROLE.get(my_pos) or (guess_role(me, team) if sr else "lane")
    opp = None
    if sr and role != "lane":
        cands = [p for p in foes if guess_role(p, foes) == role]
        opp = cands[0] if len(cands) == 1 else None

    k, d, a = s["kills"], s["deaths"], s["assists"]
    team_kills = sum(p["stats"]["kills"] for p in team) or 1
    kp = 100 * (k + a) / team_kills
    kda = (k + a) / max(d, 1)
    cs, cspm = _cs(me), _cs(me) / mins
    dmg = s["totalDamageDealtToChampions"]
    team_dmg = sum(p["stats"]["totalDamageDealtToChampions"] for p in team) or 1
    share = 100 * dmg / team_dmg
    dmg_rank = sorted(team, key=lambda p: -p["stats"]["totalDamageDealtToChampions"]).index(me) + 1
    vis, vpm = s.get("visionScore", 0), s.get("visionScore", 0) / mins
    pinks = s.get("visionWardsBoughtInGame", 0)
    unspent = s.get("goldEarned", 0) - s.get("goldSpent", 0)
    my_t = next((t for t in g.get("teams", []) if t["teamId"] == me["teamId"]), {})
    en_t = next((t for t in g.get("teams", []) if t["teamId"] != me["teamId"]), {})
    win = bool(s.get("win"))

    tl = None
    if sr:
        try:
            tl = timeline_stats(lcu, game_id, me, opp, team, foes)
        except (KeyError, TypeError, ValueError):
            tl = None
    deaths = tl["deaths"] if tl else []
    d10, d15 = (tl["d10"], tl["d15"]) if tl else (None, None)
    early = [x for x in deaths if x["t"] < 600]
    deep = [x for x in deaths if x["zone"].startswith("enemy")]
    picks = [x for x in deaths if x["pick"]]
    solo = [x for x in deaths if x["solo"]]
    objd = [x for x in deaths if x["obj"]]

    good, spec, tips = [], [], []   # spec — точные советы по таймлайну, tips — по итоговой статистике

    # --- по минутам: смерти
    if objd:
        x = objd[0]
        many = f" (всего таких смертей: {len(objd)})" if len(objd) > 1 else ""
        spec.append(("obj_deaths", f"Смерть перед объектом: умер на {_mmss(x['t'])}, и через {x['obj'][1]} с враги "
                     f"забрали {OBJ_NAMES[x['obj'][0]]}{many}. За минуту до объекта не дерись в одиночку: "
                     f"будь жив и рядом с командой."))
    if len(early) >= 2:
        when = ", ".join(_mmss(x["t"]) for x in early[:4])
        spec.append(("early_deaths", f"Ранние смерти: {len(early)} до 10-й минуты ({when}). В начале игры каждая "
                     f"смерть стоит волну миньонов и уровень — не рискуй, пока не знаешь, где враги."))
    if len(deep) >= 3 and len(deep) * 2 >= len(deaths):
        spec.append(("deep", f"{len(deep)} из {len(deaths)} смертей — на чужой половине карты. "
                     f"Заходи туда только с обзором и когда видишь врагов на карте."))
    if len(picks) >= 3 and len(picks) * 2 >= len(deaths):
        spec.append(("picks", f"{len(picks)} из {len(deaths)} смертей — тебя ловили одного двое и больше врагов. "
                     f"После линии не ходи по карте в одиночку: фарми ту линию, рядом с которой команда."))
    if len(solo) >= 2 and opp:
        spec.append(("solo", f"Проиграл 1 на 1 оппоненту ({cname(opp)}) до 14-й минуты: {len(solo)} {plural(len(solo), "раз", "раза", "раз")}. "
                     f"Не принимай размен, пока у него готовы ключевые умения, и следи за его уровнем."))

    # --- по минутам: начало игры
    if d10 and opp:
        if d10["gold"] <= -600:
            advice = ("выбирай безопасный маршрут и не дерись в чужом лесу без приоритета линий."
                      if role == "jungle" else "фарми под башней и не разменивайся без нужды.")
            if d10["cs"] >= 0:
                spec.append(("lane", f"Отстал к 10-й минуте на {-d10['gold'] / 1000:.1f}k золота от {cname(opp)}, "
                             f"хотя фарма у тебя больше ({d10['cs']:+d}): он получал золото с убийств и ассистов. "
                             + ("Чаще страхуй линии, на которые он гангает, и не дерись без преимущества."
                                if role == "jungle" else "Не принимай драки без помощи и следи за его лесником.")))
            else:
                spec.append(("lane", f"Отстал к 10-й минуте: {d10['gold'] / 1000:+.1f}k золота и {d10['cs']:+d} фарма "
                             f"против {cname(opp)}. Проблема в начале игры: {advice}"))
        elif d10["gold"] >= 600:
            good.append(f"Выиграл начало игры: {d10['gold'] / 1000:+.1f}k золота к 10-й минуте против {cname(opp)}.")
    if d15 and opp and d15["gold"] >= 1000 and not win:
        spec.append(("throw", f"К 15-й минуте ты был впереди {cname(opp)} на {d15['gold'] / 1000:.1f}k, но игра "
                     f"проиграна. Преимущество нужно превращать в объекты: после убийства — башня или дракон."))

    # --- смерти (общий совет)
    most_deaths = d == max(p["stats"]["deaths"] for p in team)
    if d / (mins / 10) > 3 or (d >= 7 and most_deaths):
        tips.append(("deaths", f"Много смертей: {d} (≈1 каждые {mins / max(d, 1):.1f} мин). Перед дракой проверяй "
                     f"карту и не заходи глубоко без обзора: каждая смерть — это ~300 золота врагу и потеря темпа."))
    elif d <= 3:
        good.append(f"Мало смертей ({d}) — ты не кормил врагов.")

    # --- участие в убийствах
    if kp >= 60:
        good.append(f"Высокое участие в убийствах: {kp:.0f}%.")
    elif kp < 40 and team_kills >= 10 and role != "top":
        tips.append(("kp", f"Низкое участие в убийствах: {kp:.0f}%. Чаще приходи на драки команды, "
                     f"особенно за драконов и другие объекты."))

    if sr:
        # --- фарм
        if role in ("top", "mid", "adc", "lane"):
            if cspm >= 7.5:
                good.append(f"Отличный фарм: {cspm:.1f} в минуту.")
            elif cspm < 6:
                lost = (7 - cspm) * mins
                tips.append(("cs", f"Слабый фарм: {cspm:.1f} в минуту (цель — от 7). Это ≈{lost:.0f} "
                             f"недобранных миньонов, около {lost * 20 / 1000:.1f}k золота."))
        elif role == "jungle":
            # танки-лесники (Sejuani, Zac, Rammus…) больше гангают и меньше фармят — норма ниже
            tank = "Tank" in ((champs.get(me["championId"]) or {}).get("tags") or [""])[:1]
            good_cs, low_cs, goal_cs = (5.8, 5.0, 5.5) if tank else (6.5, 5, 6)
            if cspm >= good_cs:
                good.append(f"Хороший фарм леса: {cspm:.1f} в минуту.")
            elif cspm < low_cs:
                tips.append(("cs", f"Мало фарма в лесу: {cspm:.1f} в минуту (цель — от {goal_cs}). Между гангами "
                             f"зачищай лагеря по пути, чтобы не отставать по уровню."))

        # --- урон
        low = {"adc": 20, "mid": 20, "top": 15, "lane": 17, "jungle": 12}.get(role)
        if low and share < low:
            tips.append(("dmg", f"Мало урона по чемпионам: {share:.0f}% командного ({dmg_rank}-е место). "
                         f"В драках старайся дольше оставаться в живых и бить ближайшую безопасную цель."))
        elif role != "support" and (dmg_rank == 1 or share >= 28):
            good.append(f"Много урона: {share:.0f}% командного ({dmg_rank}-е место в команде).")

        # --- обзор
        low_v = VISION_LOW.get(role, 0.5)
        if vpm < low_v:
            tips.append(("vision", f"Мало обзора: {vis} {plural(vis, "очко", "очка", "очков")} ({vpm:.2f} в минуту, цель — от {low_v}). Ставь варды "
                         f"перед объектами и меняй тринкет на сканер после лейнинга."))
        elif vpm >= {"support": 2.2, "jungle": 1.2}.get(role, 0.9):
            good.append(f"Хороший обзор: {vis} {plural(vis, "очко", "очка", "очков")} ({vpm:.1f} в минуту).")
        if pinks == 0 and mins >= 15:
            tips.append(("pinks", "Ни одного контрольного варда за игру. Покупай хотя бы по одному при каждом "
                         "возвращении на базу — 75 золота за контроль ключевого куста."))

        # --- оппонент
        if opp:
            gd = s["goldEarned"] - opp["stats"]["goldEarned"]
            if gd <= -1500:
                advice = ("Не пропускай лагеря между гангами и забирай чужие, когда видишь лесника врага на другой стороне."
                          if role == "jungle" else "Если линия тяжёлая — играй от башни и проси помощь лесника.")
                tips.append(("opp_gold", f"Проиграл оппоненту ({cname(opp)}) по золоту: {gd / 1000:+.1f}k. {advice}"))
            elif gd >= 1500:
                good.append(f"Обыграл оппонента ({cname(opp)}) по золоту: {gd / 1000:+.1f}k.")

        # --- объекты (для лесника)
        if role == "jungle" and my_t and en_t:
            if my_t.get("dragonKills", 0) < en_t.get("dragonKills", 0):
                tips.append(("dragons", f"Проиграли драконов {my_t.get('dragonKills', 0)}:{en_t.get('dragonKills', 0)}. "
                             f"За минуту до появления дракона иди на нижнюю сторону и ставь обзор."))
            elif my_t.get("dragonKills", 0) >= en_t.get("dragonKills", 0) + 2:
                good.append(f"Контроль драконов: {my_t.get('dragonKills', 0)}:{en_t.get('dragonKills', 0)}.")

    # --- непотраченное золото
    if unspent >= 2000 and not win:
        tips.append(("unspent", f"В конце игры осталось {unspent / 1000:.1f}k непотраченного золота. "
                     f"Возвращайся на базу перед важными драками."))

    # В истории остаются все найденные проблемы, а показываем три: сначала до двух точных
    # (по таймлайну), потом общие. Общий «много смертей» не дублирует точный совет про смерти,
    # а итоговое отставание по золоту — отставание к 10-й минуте.
    tags = [key for key, _ in spec + tips]
    shown = spec[:2]
    shown_keys = {key for key, _ in shown}
    for key, text in tips:
        if key == "deaths" and shown_keys & DEATH_KEYS:
            continue
        if key == "opp_gold" and "lane" in shown_keys:
            continue
        shown.append((key, text))

    save_record({
        "id": game_id, "ts": g.get("gameCreation", 0), "win": win, "champ": cname(me), "role": role,
        "queue": g.get("queueId"), "sr": sr, "mins": round(mins, 1), "k": k, "d": d, "a": a,
        "kp": round(kp), "cspm": round(cspm, 2), "share": round(share), "vpm": round(vpm, 2), "pinks": pinks,
        "gd10": d10["gold"] if d10 else None, "gd15": d15["gold"] if d15 else None,
        "early": len(early) if tl else None, "deep": len(deep) if tl else None,
        "drag": my_t.get("dragonKills", 0), "edrag": en_t.get("dragonKills", 0), "tags": tags,
        "items": [s.get(f"item{n}", 0) for n in range(6) if s.get(f"item{n}", 0)],
    })
    if quiet:
        return True

    line = "─" * 62
    print("\n" + line)
    print(f"  РАЗБОР МАТЧА · {'ПОБЕДА' if win else 'ПОРАЖЕНИЕ'} · {cname(me)} ({ROLE_RU.get(role, role)}) · "
          f"{int(mins)}:{dur % 60:02d} · {QUEUES.get(g.get('queueId'), g.get('gameMode', ''))}")
    print(line)
    print(f"  KDA      {k}/{d}/{a}  ({kda:.1f})   участие в убийствах {kp:.0f}%")
    print(f"  Урон     {dmg / 1000:.1f}k по чемпионам — {share:.0f}% командного, {dmg_rank}-е место")
    if sr:
        print(f"  Фарм     {cs} ({cspm:.1f}/мин)   золото {s['goldEarned'] / 1000:.1f}k")
        print(f"  Обзор    {vis} ({vpm:.1f}/мин)   контрольных вардов: {pinks}")
        if my_t and en_t:
            print(f"  Объекты  драконы {my_t.get('dragonKills', 0)}:{en_t.get('dragonKills', 0)}   "
                  f"бароны {my_t.get('baronKills', 0)}:{en_t.get('baronKills', 0)}   "
                  f"башни {my_t.get('towerKills', 0)}:{en_t.get('towerKills', 0)}")
        if opp:
            o = opp["stats"]
            print(f"\n  Против {cname(opp)}")
            for m, x in ((10, d10), (15, d15)):
                if x:
                    print(f"   {m}-я минута   золото {x['gold'] / 1000:+.1f}k   фарм {x['cs']:+d}")
            print(f"   конец игры   золото {(s['goldEarned'] - o['goldEarned']) / 1000:+.1f}k   "
                  f"фарм {cs - _cs(opp):+d}   урон {(dmg - o['totalDamageDealtToChampions']) / 1000:+.1f}k")
        if deaths:
            print("\n  Смерти (время, место, сколько врагов участвовало)")
            for i in range(0, min(len(deaths), 12), 3):
                print("   " + "   ".join(f"{_mmss(x['t'])} {ZONE_RU[x['zone']]} ({x['n']})" for x in deaths[i:i + 3]))
    if good:
        print("\n  Что получилось:")
        for x in good[:3]:
            print(f"   + {x}")
    print("\n  Над чем поработать:")
    if shown:
        for _, x in shown[:3]:
            print(f"   - {x}")
    else:
        print("   Явных слабых мест по статистике нет — чистая игра.")
    if goal:
        print(f"\n  Цель на игру: {goal['text']}")
        print("   " + ("✓ выполнена" if goal["key"] not in tags
                       else "✗ не выполнена — попробуй ещё раз в следующей игре"))
    print(line + "\n", flush=True)
    return True


def backfill_history(lcu, n=20):
    """Тихо добавляет в историю прошлые матчи из клиента, которых там ещё нет."""
    st, data = lcu.get(f"/lol-match-history/v1/products/lol/current-summoner/matches?begIndex=0&endIndex={n - 1}")
    games = ((data or {}).get("games") or {}).get("games") or [] if st == 200 else []
    known = {r.get("id") for r in load_history() if "items" in r}  # старые записи без предметов — обновляем
    for g in sorted(games, key=lambda g: g.get("gameCreation", 0)):
        if g.get("gameId") not in known:
            try:
                analyze_game(lcu, g["gameId"], quiet=True)
            except (KeyError, TypeError, ValueError):
                pass


def main():
    log("Meta Build → League: жду клиент League of Legends…  (Ctrl+C — выход)")
    threading.Thread(target=warm_local, daemon=True).start()
    lcu = LCU()
    applied = None  # (champion, position) уже применённый в текущем champ select
    connected = False
    last_game = None    # id последнего известного матча (его разбирать не нужно)
    in_game = False     # была ли игра, после которой ждём статистику
    wait_since = 0
    last_pos = ""       # твоя роль в последнем выборе чемпиона
    goal = None         # цель на текущую игру (самая частая проблема прошлых игр)
    goal_shown = False
    queue_warned = False  # предупреждение о серии поражений уже показано в этой очереди

    def climb_after(game_id):
        if climb:
            try:
                climb.after_game(lcu, game_id, log)
            except Exception as e:   # подъём — дополнение: разбор и билды работают и без него
                log(f"  ! Подъём: не удалось посчитать LP ({e})")

    while True:
        try:
            if not connected:
                if lcu.connect() and lcu.get("/lol-summoner/v1/current-summoner")[0] == 200:
                    connected = True
                    _summoner.clear()
                    set_rank(lcu)
                    until = coachless_blocked_until()
                    if until:
                        log(f"coachless.gg ограничил запросы до {time.strftime('%d.%m %H:%M', time.localtime(until))} "
                            f"— до этого билды берутся с OP.GG.")
                    if _rank.get("tier"):
                        log(f"Ранг: {_rank['name'].capitalize()} — билды по данным "
                            f"{TIER_NAMES[min(tier_chain()[0])]} (если игр мало — шире).")
                    try:
                        cfg = game_config_dir(lcu)
                        for f, title in foreign_priority_sets(cfg) if cfg else []:
                            log(f"  ! В игре есть глобальный набор другой программы «{title}» "
                                f"(Config\\Global\\Recommended\\{f}). Он открывается в магазине у всех "
                                f"чемпионов и мешает нашему — удали этот файл.")
                    except OSError:
                        pass
                    log("Подключился к клиенту. Жду выбора чемпиона…")
                    newest = newest_game(lcu)
                    last_game = newest["gameId"] if newest else None
                    backfill_history(lcu)
                    if lcu.get("/lol-gameflow/v1/gameflow-phase")[1] in ("EndOfGame", "PreEndOfGame"):
                        # скрипт запущен на экране после игры — разберём её сразу
                        if newest and analyze_game(lcu, newest["gameId"]):
                            climb_after(newest["gameId"])
                else:
                    time.sleep(3)
                    continue

            st, session = lcu.get("/lol-champ-select/v1/session")
            if st != 200:
                if applied:
                    _build_cache.clear()
                    _last_sig[0] = None
                applied = None
                goal_shown = False
                # вне выбора чемпиона следим за игрой: после матча печатаем разбор
                phase = lcu.get("/lol-gameflow/v1/gameflow-phase")[1]
                if phase == "Matchmaking":
                    if climb and not queue_warned:
                        queue_warned = True
                        try:
                            climb.queue_warning(log)
                        except Exception:
                            pass
                else:
                    queue_warned = False
                if phase in ("InProgress", "GameStart", "Reconnect"):
                    in_game, wait_since = True, 0
                elif in_game:
                    wait_since = wait_since or time.time()
                    newest = newest_game(lcu)
                    if newest and newest["gameId"] != last_game:
                        try:
                            prev_trend = trend_state()
                            if analyze_game(lcu, newest["gameId"], last_pos, goal):
                                last_game, in_game, last_pos, goal = newest["gameId"], False, "", None
                                trend = trend_line(prev_trend)
                                if trend:
                                    log(trend + "  Все тренды: python coachless_import.py --stats")
                                climb_after(newest["gameId"])
                        except (urllib.error.URLError, ConnectionError, OSError):
                            raise
                        except Exception as e:
                            log(f"  ! Не удалось разобрать матч: {e}")
                            last_game, in_game = newest["gameId"], False
                    elif time.time() - wait_since > 180:
                        in_game = False  # статистика так и не появилась
                time.sleep(1.5)
                continue

            champ, pos = my_pick(session)
            state = (champ, pos, enemy_picks(session), ally_picks(session))
            if champ and state != applied:
                time.sleep(0.4)  # небольшая пауза, если листаешь чемпионов
                st, session = lcu.get("/lol-champ-select/v1/session")
                if st == 200 and (*my_pick(session), enemy_picks(session), ally_picks(session)) == state:
                    if import_build(lcu, champ, pos, state[2], state[3]):
                        applied = state
                        last_pos = pos
                        if not goal_shown:
                            goal_shown = True
                            goal = pick_goal(POS_TO_ROLE.get(pos))
                            if goal and goal.get("mastered"):
                                log(f"  ✓ «{PROBLEMS[goal['mastered']][0]}» — без этой ошибки {GOAL_STREAK} "
                                    f"игры подряд. Новая цель:")
                            if goal:
                                log(f"  ★ Цель на игру: {goal['text']}. "
                                    f"(«{PROBLEMS[goal['key']][0]}» — в {goal['count']} из последних {goal['games']} игр)")
                            focus = climb.week_focus() if climb else None
                            if focus:
                                log(f"  ◆ План: {focus}")
            time.sleep(1)
        except (urllib.error.URLError, ConnectionError, OSError):
            if connected:
                log("Клиент закрыт. Жду повторного запуска…")
            connected = False
            applied = None
            time.sleep(3)
        except KeyboardInterrupt:
            log("Выход.")
            return


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--test":
        # Тест без champ select:
        #   python coachless_import.py --test <championId> [position] [enemyId,...] [allyId,...]
        l = LCU()
        if not l.connect():
            sys.exit("Клиент League не найден")
        set_rank(l)
        foes = tuple(int(x) for x in sys.argv[4].split(",")) if len(sys.argv) > 4 else ()
        friends = tuple(int(x) for x in sys.argv[5].split(",")) if len(sys.argv) > 5 else ()
        import_build(l, int(sys.argv[2]), sys.argv[3] if len(sys.argv) > 3 else "", foes, friends)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--last":
        # Разбор последних матчей:  python coachless_import.py --last [сколько]
        l = LCU()
        if not l.connect():
            sys.exit("Клиент League не найден")
        n = int(sys.argv[2]) if len(sys.argv) > 2 else 1
        st, data = l.get(f"/lol-match-history/v1/products/lol/current-summoner/matches?begIndex=0&endIndex={n - 1}")
        games = sorted(data["games"]["games"], key=lambda g: g.get("gameCreation", 0))[-n:] if st == 200 else []
        for g in games:
            analyze_game(l, g["gameId"])
    elif len(sys.argv) >= 2 and sys.argv[1] == "--stats":
        # Тренды по сохранённой истории:  python coachless_import.py --stats [сколько игр]
        l = LCU()
        try:
            if l.connect():
                backfill_history(l)
        except (urllib.error.URLError, ConnectionError, OSError):
            pass  # клиент закрыт — покажем то, что уже сохранено
        print_trends(int(sys.argv[2]) if len(sys.argv) > 2 else 20)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--plan":
        # Прогресс подъёма по дням:  python coachless_import.py --plan
        if climb:
            climb.print_plan()
        else:
            print("Нет файла climb.py рядом со скриптом.")
    else:
        main()
