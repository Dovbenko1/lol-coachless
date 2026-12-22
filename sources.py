"""
Данные для билдов: coachless.gg, OP.GG и Riot Data Dragon.

Все ответы кэшируются на диске (meta_build_cache.json), запросы идут параллельно, а при сбое
сети берётся последняя сохранённая копия. Лимит запросов coachless.gg соблюдается строго.
"""
import atexit
import calendar
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from util import HERE, log, write_atomic

API = "https://api.coachless.gg/api"
LEAGUE_TIERS = [5, 6, 7]  # Emerald+ (как на сайте по умолчанию) — запасной вариант
# Ранги coachless: 3 Gold, 4 Platinum, 5 Emerald, 6 Diamond, 7 Master+ (ниже Gold данных нет)
RANK_TIER = {"IRON": 3, "BRONZE": 3, "SILVER": 3, "GOLD": 3, "PLATINUM": 4, "EMERALD": 5,
             "DIAMOND": 6, "MASTER": 7, "GRANDMASTER": 7, "CHALLENGER": 7}
TIER_NAMES = {3: "Gold+", 4: "Platinum+", 5: "Emerald+", 6: "Diamond+", 7: "Master+"}
RANK_MIN_GAMES = 2000      # меньше игр у билда на твоём ранге — расширяем выборку на ранг ниже
_rank = {"tier": None}

# assignedPosition из LCU -> роль coachless (5 = основная роль чемпиона)
ROLES = {"top": 0, "jungle": 1, "middle": 2, "bottom": 3, "utility": 4}
ROLE_NAMES = {0: "Top", 1: "Jungle", 2: "Mid", 3: "ADC", 4: "Support"}

BOOTS = {3006, 3009, 3020, 3047, 3111, 3158, 3005, 3010, 3013}
POTIONS = {2003, 2031, 2033}


# ---------------------------------------------------------------- сеть и кэш

_pool = ThreadPoolExecutor(6, thread_name_prefix="net")
_slots_pool = ThreadPoolExecutor(4, thread_name_prefix="slots")   # отдельный: slot_stats вызывают и из _pool


def parallel(fn, args):
    """Выполняет fn(arg) для всех args одновременно. Ошибки отдельных запросов — None."""
    def safe(a):
        try:
            return fn(a)
        except Exception:
            return None
    return list(_pool.map(safe, args))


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
CACHE_FILE = os.path.join(HERE, "meta_build_cache.json")
CACHE_TTL = 12 * 3600      # билды и статистика предметов меняются медленно
CACHE_MAX = 600
STALE_MAX = 4 * 86400      # если источник не отвечает, годится копия не старше этого
_disk = {}
_cache_lock = threading.RLock()
_key_locks = {}


class CoachlessLimited(Exception):
    def __init__(self, until):
        super().__init__(f"лимит запросов coachless.gg до {time.strftime('%d.%m %H:%M', time.localtime(until))}")
        self.until = until


def _cache():
    with _cache_lock:
        if not _disk:
            try:
                with open(CACHE_FILE, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    _disk.update(data)
            except (OSError, ValueError):
                pass
            if not isinstance(_disk.get("entries"), dict):
                _disk["entries"] = {}
            _disk.setdefault("blocked_until", 0)
        return _disk


SAVE_DELAY = 2             # секунд: много ответов подряд записываются в файл один раз
_save_timer = [None]


def _cache_save():
    """Сохранит кэш на диск чуть позже — одним разом за все ответы, пришедшие подряд."""
    with _cache_lock:
        if _save_timer[0] is None:
            _save_timer[0] = threading.Timer(SAVE_DELAY, _cache_flush)
            _save_timer[0].daemon = True
            _save_timer[0].start()


@atexit.register
def _cache_flush():
    with _cache_lock:
        if _save_timer[0] is None:
            return   # новых данных нет
        _save_timer[0].cancel()
        _save_timer[0] = None
        d = _cache()
        now = time.time()
        # просроченные записи держим ещё несколько дней: пригодятся, если источник не ответит
        entries = {k: v for k, v in d["entries"].items() if now - v[0] < v[2] + STALE_MAX}
        d["entries"] = dict(sorted(entries.items(), key=lambda kv: kv[1][0])[-CACHE_MAX:])
        try:
            write_atomic(CACHE_FILE, json.dumps(d, ensure_ascii=False, separators=(",", ":")))
        except OSError:
            pass


def cached(key, ttl, fetch, stale_ok=True):
    """Данные из кэша на диске, если они не старше ttl, иначе fetch() и сохранение.
    Если источник не ответил, отдаёт последнюю сохранённую копию (не старше 4 суток)."""
    with _cache_lock:
        lock = _key_locks.setdefault(key, threading.Lock())
    with lock:   # два потока не запрашивают одно и то же дважды
        hit = _cache()["entries"].get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        try:
            data = fetch()
        except Exception:
            if stale_ok and hit and time.time() - hit[0] < ttl + STALE_MAX:
                return hit[1]
            raise
        with _cache_lock:
            _cache()["entries"][key] = [time.time(), data, ttl]
            _cache_save()
        return data


# ---------------------------------------------------------------- coachless.gg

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
                    wait = calendar.timegm(tuple(int(x) for x in m.groups()) + (0, 0, 0)) - time.time()
                else:
                    wait = int(e.headers.get("Retry-After") or wait)
            except Exception:
                pass
            with _cache_lock:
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
    return coachless("/ChampionWinprob/GetRecommendedBuilds",
                     {"commonFilters": _filters(champion_id, role, patch or recent_patches()[0], tiers)})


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
    build = dict(build)   # не меняем то, что лежит в кэше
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
    def one(slot):
        key, slots = slot
        rows = coachless("/ChampionWinprob/GetGlobalItemStatistics", {
            "commonFilters": _filters(champion_id, role, patch, tiers), "itemSlots": slots, "itemType": 1,
            "keystone": None, "starterId": None, "firstPurchaseId": None, "firstLegendaryId": None,
            "secondLegendaryId": None, "loadFirstEpicPurchase": False, "includeSupportItems": role == 4,
        })
        return key, {int(r["itemId"]): r for r in rows}
    return dict(_slots_pool.map(one, (("1", [1]), ("2", [2]), ("3", [3]), ("late", [4, 5, 6]))))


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
            if i in items and not is_boots(i) and items[i].get("gold", {}).get("total", 0) >= 2000][:EXP_MAX_ITEMS]


# ---------------------------------------------------------------- Riot Data Dragon

DDRAGON = "https://ddragon.leagueoflegends.com"
DD_FILE = os.path.join(HERE, "ddragon_cache.json")
DD_CHECK = 3600            # как часто проверять, не вышел ли новый патч
_dd = {"t": 0, "ver": None, "champs": {}, "items": {}, "runes": {}, "names": {}}
_dd_lock = threading.RLock()


def _dd_download(ver):
    """Из файлов Riot берём только нужные поля: вместо 2 МБ — около 200 КБ."""
    with ThreadPoolExecutor(4) as ex:   # свой пул: ddragon() вызывают и из задач общего пула
        champs, ru, items, trees = ex.map(http_json, (
            f"{DDRAGON}/cdn/{ver}/data/en_US/champion.json", f"{DDRAGON}/cdn/{ver}/data/ru_RU/champion.json",
            f"{DDRAGON}/cdn/{ver}/data/en_US/item.json", f"{DDRAGON}/cdn/{ver}/data/en_US/runesReforged.json"))
    ru = {c["key"]: c["name"] for c in ru["data"].values()}
    return {
        "ver": ver,
        "champs": {c["key"]: {"key": c["key"], "id": c["id"], "name": c["name"], "ru": ru.get(c["key"], c["name"]),
                              "tags": c.get("tags") or [], "info": c.get("info") or {},
                              "stats": {"attackrange": (c.get("stats") or {}).get("attackrange", 0)}}
                   for c in champs["data"].values()},
        "items": {k: {f: v[f] for f in ("name", "gold", "tags", "into", "from", "maps") if f in v}
                  for k, v in items["data"].items() if v.get("maps", {}).get("11")},
        "runes": {str(r["id"]): r["name"] for t in trees for s in t["slots"] for r in s["runes"]},
    }


def _dd_set(d):
    items = {int(k): v for k, v in d["items"].items()}
    _dd.update(t=time.time(), ver=d["ver"], champs={int(k): v for k, v in d["champs"].items()},
               items={k: v for k, v in items.items() if v.get("gold", {}).get("purchasable")},
               all_items=items, runes={int(k): v for k, v in d["runes"].items()})
    _dd["names"] = {c["name"]: k for k, c in _dd["champs"].items()}


def ddragon():
    """Чемпионы (по числовому id), предметы и руны. Хранятся на диске, раз в час — проверка патча."""
    if time.time() - _dd["t"] <= DD_CHECK and _dd["champs"]:
        return _dd
    with _dd_lock:
        if time.time() - _dd["t"] <= DD_CHECK and _dd["champs"]:
            return _dd
        disk = None
        try:
            with open(DD_FILE, encoding="utf-8") as f:
                disk = json.load(f)
            if not all(disk.get(k) for k in ("ver", "champs", "items", "runes")):
                disk = None
        except (OSError, ValueError, AttributeError):
            pass
        try:
            ver = http_json(DDRAGON + "/api/versions.json")[0]
            if not disk or disk["ver"] != ver:
                disk = _dd_download(ver)
                write_atomic(DD_FILE, json.dumps(disk, ensure_ascii=False, separators=(",", ":")))
        except Exception:
            if not disk and not _dd["champs"]:
                raise   # нет ни сети, ни копии
        if disk:
            _dd_set(disk)
        else:
            _dd["t"] = time.time() - DD_CHECK + 120   # сеть недоступна — работаем на том, что есть
        return _dd


def is_boots(i):
    return i in BOOTS or "Boots" in (_dd.get("all_items", {}).get(i) or {}).get("tags", ())


def champ_name(cid):
    return (ddragon()["champs"].get(cid) or {}).get("name", str(cid))


def champ_ru(cid):
    c = ddragon()["champs"].get(cid) or {}
    return c.get("ru") or c.get("name", str(cid))


# ---------------------------------------------------------------- измеренные профили чемпионов

PROFILE_FILE = os.path.join(HERE, "champion_profiles.json")
_prof = {}


def profiles():
    """{id: {"ap": доля магического урона, "heal", "cc", "tank" (в минуту), "n"}} — по своей базе
    из ~75 тысяч игр высоких рангов. Точнее тегов Riot: Bel'Veth, например, 9% магического урона."""
    if not _prof:
        try:
            with open(PROFILE_FILE, encoding="utf-8") as f:
                d = json.load(f)
            _prof.update({int(k): dict(zip(d["fields"], v)) for k, v in d["champs"].items()})
        except (OSError, ValueError, KeyError):
            _prof[0] = {}
    return _prof


# ---------------------------------------------------------------- OP.GG (официальный открытый API)

OPGG_MCP = "https://mcp-api.op.gg/mcp"
OPGG_POS = {0: "top", 1: "jungle", 2: "mid", 3: "adc", 4: "support"}
OPGG_POS_ROLE = {"TOP": 0, "JUNGLE": 1, "MID": 2, "ADC": 3, "SUPPORT": 4}
_matchups = {}


def opgg_name(champ):
    """Bel'Veth -> BELVETH, Dr. Mundo -> DR_MUNDO, Nunu & Willump -> NUNU_WILLUMP."""
    n = re.sub(r"[.'’&]", "", champ["name"]).upper().strip()
    return re.sub(r"\s+", "_", n)


def opgg_call(tool, args, timeout=15, raw=False):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": {**args, "client_app": "MetaBuild/2.0"}}}
    req = urllib.request.Request(OPGG_MCP, data=json.dumps(body).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json, text/event-stream")
    req.add_header("User-Agent", "MetaBuild/2.0")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read().decode("utf-8", "replace")
    if not text.lstrip().startswith("{"):  # ответ в формате event-stream
        text = next(line[5:] for line in text.splitlines() if line.startswith("data:"))
    msg = json.loads(text)
    if msg.get("error"):
        raise RuntimeError(msg["error"].get("message", "ошибка OP.GG"))
    text = msg["result"]["content"][0]["text"]
    return text if raw else json.loads(text)


def _opgg_text(text):
    """OP.GG отдаёт ответ в виде 'class X: поля' + 'X(значения)'. Возвращает (классы, значения)."""
    import ast
    classes = {m.group(1): m.group(2).split(",") for m in re.finditer(r"^class (\w+): (.*)$", text, re.M)}
    body = text.strip().split("\n")[-1]
    # имена классов убираем только вне кавычек, чтобы не испортить названия вроде "Jarvan (IV)"
    parts = re.split(r'("(?:[^"\\]|\\.)*")', body)
    for n in range(0, len(parts), 2):
        parts[n] = re.sub(r"\b[A-Z]\w*\(", "(", parts[n])
        for a, b in (("true", "True"), ("false", "False"), ("null", "None")):
            parts[n] = re.sub(rf"\b{a}\b", b, parts[n])
    return classes, ast.literal_eval("".join(parts))


def opgg_analysis(champion_id, position, mode="ranked"):
    """Общая статистика чемпиона на OP.GG (билд, руны, роли, прокачка, заклинания) — кэш на диске."""
    name = opgg_name(ddragon()["champs"][champion_id])

    def fetch():
        text = opgg_call("lol_get_champion_analysis",
                         {"game_mode": mode, "champion": name, "position": position}, raw=True)
        classes, values = _opgg_text(text)
        top = dict(zip(classes["LolGetChampionAnalysis"], values))
        data = dict(zip(classes["Data"], top["data"]))

        def fields(*need, no=()):
            """Поля класса по их именам: сам класс называется по первому полю, где встретился,
            и у редких пар «чемпион — роль» имя другое (например, Boots вместо CoreItems)."""
            return next((f for f in classes.values() if all(n in f for n in need) and not any(n in f for n in no)), [])
        item_fields = fields("ids", "ids_names", "pick_rate")
        item = lambda x: dict(zip(item_fields, x))
        items = lambda v: [item(x) for x in v] if isinstance(v, list) else ([item(v)] if v else [])
        summ = dict(zip(classes["Summary"], data["summary"]))
        positions = []
        for pos in summ.get("positions") or []:
            pd = dict(zip(classes["Position"], pos))
            st = dict(zip(classes["Stats"], pd["stats"]))
            roles = [(r[0], dict(zip(classes["Stats1"], r[1])).get("role_rate", 0)) for r in pd.get("roles") or []]
            positions.append({"name": pd["name"], "rate": st.get("role_rate", 0), "roles": roles})
        runes = data.get("runes")
        rune_fields = fields("primary_rune_ids", "stat_mod_ids")
        runes = [dict(zip(rune_fields, r)) for r in (runes if isinstance(runes, list) else [runes] if runes else [])]
        first = lambda v: (v[0] if v else None) if isinstance(v, list) else v
        skills = first(data.get("skills"))
        mastery = first(data.get("skill_masteries"))
        return {"damage_type": data.get("damage_type"), "positions": positions, "runes": runes,
                "skills": dict(zip(fields("order", "pick_rate"), skills)).get("order", []) if skills else [],
                "max": dict(zip(fields("ids", "builds"), mastery)).get("ids", []) if mastery else [],
                "spells": items(data.get("summoner_spells")),
                **{k: items(data.get(k)) for k in ("core_items", "boots", "starter_items", "last_items",
                                                    "fourth_items", "fifth_items", "sixth_items")}}

    return cached(f"opgg2:analysis:{name}:{position if mode == 'ranked' else mode}", CACHE_TTL, fetch)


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


def opgg_build(champion_id, role, mode="ranked"):
    """Билд с OP.GG в формате coachless: запасной, когда coachless недоступен, и основной для ARAM."""
    if mode != "ranked":
        role = 2   # в ARAM ролей нет: OP.GG требует позицию, но на ответ она не влияет
    if role not in OPGG_POS:
        role = opgg_profile(champion_id)[0]
        role = role if role in OPGG_POS else 2
    a = opgg_analysis(champion_id, OPGG_POS[role], mode)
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


def skills_and_spells(champion_id, role, mode="ranked"):
    """{"order": первые уровни, "max": что качать, "spells": [id, id]} или {} — по данным OP.GG."""
    if role not in OPGG_POS:
        return {}
    try:
        a = opgg_analysis(champion_id, OPGG_POS[role], mode)
    except Exception:
        return {}
    return {"order": list(a.get("skills") or [])[:4], "max": list(a.get("max") or [])[:3],
            "spells": list((a.get("spells") or [{}])[0].get("ids") or [])}


def _guide(my_id, opp_id, role):
    champs = ddragon()["champs"]
    res = opgg_call("lol_get_lane_matchup_guide", {
        "position": OPGG_POS[role], "my_champion": opgg_name(champs[my_id]),
        "opponent_champion": opgg_name(champs[opp_id])})
    return res.get("data") or None


def _counters(data):
    return {str(c["champion_id"]): [c.get("play", 0), c.get("win", 0)] for c in data.get("counters") or []
            if c.get("champion_id")}


def opgg_matchup(my_id, opp_id, role):
    """Сырые данные OP.GG по паре чемпионов (кэш на сессию) или None."""
    key = (my_id, opp_id, role)
    if key not in _matchups:
        try:
            _matchups[key] = _guide(my_id, opp_id, role)
        except Exception as e:
            log(f"  ! OP.GG не ответил: {e}")
            return None   # не запоминаем сбой: при следующем изменении пиков попробуем снова
    return _matchups[key]


def opgg_counters(champion_id, role):
    """{id врага: [игр, побед]} — винрейт чемпиона против каждого соперника на своей роли.
    Одним запросом приходят сразу все ~60 матчапов."""
    def fetch():
        champs = ddragon()["champs"]
        # соперник в запросе не важен (список полный), но должен быть живым чемпионом этой роли
        opp = next(c for c in ((64, 234) if role == 1 else (86, 122) if role == 0 else (103, 238) if role == 2
                               else (222, 51) if role == 3 else (412, 117)) if c != champion_id and c in champs)
        data = _guide(champion_id, opp, role)
        res = _counters(data or {})
        if not res:
            raise RuntimeError("OP.GG не отдал список матчапов")
        return res
    got = cached(f"opgg:counters:{champion_id}:{role}", 24 * 3600, fetch)
    return {int(k): v for k, v in got.items()}


META_FIELDS = "{champion,play,win,pick_rate,role_rate,ban_rate,tier}"


def opgg_meta():
    """{роль: {id: {"play", "win", "pick", "rate" (доля игр на этой роли), "ban", "tier"}}} — вся мета
    одним запросом."""
    def fetch():
        text = opgg_call("lol_list_lane_meta_champions", {
            "position": "all", "desired_output_fields": [f"data.positions.{p}[].{META_FIELDS}"
                                                         for p in OPGG_POS.values()]}, raw=True)
        classes, values = _opgg_text(text)
        names = ddragon()["names"]
        order = classes["Positions"]

        def lanes(v):   # вложенные классы с одним полем схлопываются, поэтому ищем уровень с ролями
            if isinstance(v, (tuple, list)) and len(v) == len(order) and all(isinstance(x, list) for x in v):
                return v
            for x in v if isinstance(v, (tuple, list)) else ():
                found = lanes(x)
                if found:
                    return found
            return None
        root = lanes(values) or ()
        fields = next(v for k, v in classes.items() if "champion" in v)
        out = {}
        for pos, rows in zip(order, root):
            role = OPGG_POS_ROLE[pos.upper()]
            out[role] = {}
            for row in rows:
                r = dict(zip(fields, row))
                cid = names.get(r["champion"])
                if cid:
                    out[role][cid] = {"play": r["play"], "win": r["win"], "pick": r["pick_rate"],
                                      "rate": r["role_rate"], "ban": r["ban_rate"], "tier": r["tier"]}
        if not all(out.values()) or len(out) < 5:
            raise RuntimeError("OP.GG не отдал мету по всем ролям")
        return out
    got = cached("opgg:meta", CACHE_TTL, fetch)
    return {int(r): {int(c): v for c, v in rows.items()} for r, rows in got.items()}
