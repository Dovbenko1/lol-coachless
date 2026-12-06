"""
Своя статистика билдов по базе meta_build.db (её наполняет meta_collector.py).

Идея: для твоего чемпиона и роли берём все собранные игры и даём каждой вес по тому,
насколько её состав врагов похож на твой (магический урон, лечение, контроль, танки,
тот же оппонент по линии). Потом для каждого слота (1-й, 2-й, 3-й готовый предмет,
ботинки) считаем, насколько предмет меняет шанс победы.

Главная поправка: шанс победы сравнивается не со средним 50%, а с тем, какой он был
в момент покупки — по минуте и разнице золота команд. Иначе предметы, которые покупают
«когда уже выигрываешь», выглядели бы сильнее, чем есть.
"""
import json
import math
import os
import sqlite3
import time
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(HERE, "meta_build.db")

PATCHES = 2              # текущий патч и прошлый (с меньшим весом)
OLD_PATCH_WEIGHT = 0.35
# Вес игр по серверу: KR в приоритете (там сильнее игроки и раньше находят лучшие билды),
# EUW добавляет объём, но весит меньше. Сервер, которого нет в списке, — вес 1.
SERVER_WEIGHT = {"KR": 1.0, "EUW1": 0.4}
# Руны из своей базы под состав врагов конкретной игры. False — руны с coachless.gg / OP.GG.
USE_LOCAL_RUNES = True
RUNES_MIN_GAMES = 500    # руны из своей базы — только с таким числом игр на ТЕКУЩЕМ патче
RUNES_POP_SERVER = "KR"  # «популярная» страница рун — как у игроков этого сервера
RUNES_POP_MIN = 150      # ...если там столько игр на текущем патче, иначе по всей базе
MIN_GAMES = 150         # меньше игр на чемпионе в роли — своей статистикой не пользуемся
SIM_WIDTH = 1.0          # ширина «похожести» состава (в стандартных отклонениях)
SAME_OPP_BONUS = 3.0     # игра против того же оппонента по линии весит в 1 + столько раз больше
PRIOR = 25               # сглаживание: столько «нулевых» игр добавляем к каждой оценке
MIN_EFF = 25             # минимальное эффективное число игр у варианта
CORE_EDGE = 0.015        # на столько (1.5% к победе) вариант должен быть лучше популярного
RESID_SD = 0.48          # разброс «победа минус ожидание» в одной игре
DROP = 0.015            # с оценкой ниже −1.5% предмет не советуем
STATE_GAP = 1500        # золото команды: выше — «впереди», ниже минус — «позади»
POTIONS = {2003, 2031, 2033}
BOOTS = {3006, 3009, 3020, 3047, 3111, 3158, 3005, 3010, 3013}
FEATURES = ("ap", "heal", "cc", "tank", "range")

_cache = {}
# Профили чемпионов и кривая «шанс победы по золоту» считаются по всей базе (секунды) и
# меняются медленно — храним их на диске, чтобы в выборе чемпиона не ждать.
DISK_CACHE = os.path.join(HERE, "meta_stats_cache.json")
DISK_TTL = 6 * 3600
WARM_TOP = 4             # сколько чемпионов (с большим числом игр) держать в памяти


def _disk_get(name, patches):
    try:
        with open(DISK_CACHE, encoding="utf-8") as f:
            e = json.load(f).get(name)
    except (OSError, ValueError):
        return None
    if e and e.get("patches") == list(patches) and time.time() - e.get("t", 0) < DISK_TTL:
        return e["data"]
    return None


def _disk_put(name, patches, data):
    try:
        with open(DISK_CACHE, encoding="utf-8") as f:
            allc = json.load(f)
    except (OSError, ValueError):
        allc = {}
    allc[name] = {"t": time.time(), "patches": list(patches), "data": data}
    tmp = DISK_CACHE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(allc, f)
        os.replace(tmp, DISK_CACHE)
    except OSError:
        pass


def available():
    return os.path.exists(DB_FILE)


def _db():
    db = sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True, timeout=10)
    return db


def recent_patches(db):
    rows = db.execute("SELECT patch, MAX(created) c FROM matches GROUP BY patch ORDER BY c DESC LIMIT ?",
                      (PATCHES,)).fetchall()
    return [r[0] for r in rows]


# ---------------------------------------------------------------- профили чемпионов

def profiles(db, patches):
    """Средние показатели каждого чемпиона за минуту игры по всей базе (все роли)."""
    key = ("prof", tuple(patches))
    if key in _cache and time.time() - _cache[key][0] < 3600:
        return _cache[key][1]
    disk = _disk_get("profiles", patches)
    if disk is not None:
        prof = {int(k): v for k, v in disk.items()}
        _cache[key] = (time.time(), prof)
        return prof
    q = ",".join("?" * len(patches))
    rows = db.execute(f"""
        SELECT p.champ, COUNT(*), SUM(p.phys), SUM(p.magic), SUM(p.true_dmg),
               SUM(p.heal * 60.0 / m.duration), SUM(p.cc * 60.0 / m.duration),
               SUM((p.mitig + p.taken) * 60.0 / m.duration)
        FROM parts p JOIN matches m ON m.id = p.match
        WHERE m.patch IN ({q}) AND p.phys IS NOT NULL GROUP BY p.champ""", patches).fetchall()
    prof = {}
    for champ, n, phys, magic, true, heal, cc, tank in rows:
        dmg = (phys or 0) + (magic or 0) + (true or 0)
        prof[champ] = {"n": n, "ap": (magic or 0) / dmg if dmg else 0.5,
                       "heal": heal / n, "cc": cc / n, "tank": tank / n}
    _cache[key] = (time.time(), prof)
    _disk_put("profiles", patches, prof)
    return prof


def team_features(champs, prof, ranged):
    """Вектор состава: доля магического урона, лечение, контроль, танковость, дальники."""
    ps = [prof.get(c) for c in champs]
    ps = [p for p in ps if p]
    if not ps:
        return None
    return {"ap": sum(p["ap"] for p in ps) / len(ps),
            "heal": sum(p["heal"] for p in ps),
            "cc": sum(p["cc"] for p in ps),
            "tank": sum(p["tank"] for p in ps),
            "range": sum(1 for c in champs if c in ranged)}


# ---------------------------------------------------------------- шанс победы по золоту

def win_curve(db, patches):
    """P(победа | минута, разница золота команд) по всей базе — для поправки на состояние игры."""
    key = ("curve", tuple(patches))
    if key in _cache and time.time() - _cache[key][0] < 3600:
        return _cache[key][1]
    disk = _disk_get("curve", patches)
    if disk is not None:
        curve = {tuple(map(int, k.split(","))): tuple(v) for k, v in disk.items()}
        _cache[key] = (time.time(), curve)
        return curve
    q = ",".join("?" * len(patches))
    teams = defaultdict(lambda: [None, None, None])  # match -> [gold100, gold200, win100]
    for mid, team, win, gold in db.execute(
            f"SELECT p.match, p.team, p.win, p.gold FROM parts p JOIN matches m ON m.id = p.match "
            f"WHERE m.patch IN ({q}) AND p.gold IS NOT NULL", patches):
        g = json.loads(gold)
        t = teams[mid]
        k = 0 if team == 100 else 1
        t[k] = [a + b for a, b in zip(t[k], g)] if t[k] else g
        if team == 100:
            t[2] = win
    cells = defaultdict(lambda: [0, 0])
    for g1, g2, win in teams.values():
        if not g1 or not g2 or win is None:
            continue
        for minute in range(5, min(len(g1), len(g2)), 2):
            for side, w in ((g1[minute] - g2[minute], win), (g2[minute] - g1[minute], 1 - win)):
                c = cells[_cell(minute, side)]
                c[0] += w
                c[1] += 1
    _cache[key] = (time.time(), dict(cells))
    _disk_put("curve", patches, {f"{a},{b}": v for (a, b), v in cells.items()})
    return _cache[key][1]


def _cell(minute, diff):
    return min(minute // 5, 8), max(-6, min(6, int(round(diff / 1500))))


def expected_win(curve, minute, diff):
    """Сглаженный шанс победы при такой разнице золота (к 50% при малом числе игр)."""
    w, n = curve.get(_cell(minute, diff), (0, 0))
    # если ячейка пустая, грубая логистическая оценка: ~ +8% за 1000 золота
    base = 1 / (1 + math.exp(-diff / 3000))
    return (w + 20 * base) / (n + 20)


# ---------------------------------------------------------------- игры чемпиона

def is_final(i, items):
    it = items.get(i)
    return (bool(it) and not it.get("into") and i not in BOOTS and i not in POTIONS
            and it.get("gold", {}).get("total", 0) >= 1500)


def champion_games(db, champ, role, patches, prof, ranged, items, curve):
    """Все игры чемпиона в роли с составом, покупками по слотам и поправкой на золото."""
    q = ",".join("?" * len(patches))
    mine = db.execute(f"""SELECT p.match, p.pid, p.team, p.win, p.runes, p.buys, m.patch
                          FROM parts p JOIN matches m ON m.id = p.match
                          WHERE p.champ = ? AND p.role = ? AND m.patch IN ({q})
                            AND p.buys IS NOT NULL""",
                      (champ, role, *patches)).fetchall()
    if not mine:
        return []
    ids = [r[0] for r in mine]
    others = defaultdict(list)
    for k in range(0, len(ids), 500):
        chunk = ids[k:k + 500]
        for row in db.execute(f"SELECT match, team, champ, role, gold FROM parts WHERE match IN "
                              f"({','.join('?' * len(chunk))})", chunk):
            others[row[0]].append(row)
    games = []
    for mid, pid, team, win, runes, buys, patch in mine:
        rows = others[mid]
        if any(r[4] is None for r in rows):
            continue
        foes = [r for r in rows if r[1] != team]
        feat = team_features([r[2] for r in foes], prof, ranged)
        if not feat:
            continue
        opp = next((r[2] for r in foes if r[3] == role), None)
        g_my = [json.loads(r[4]) for r in rows if r[1] == team]
        g_en = [json.loads(r[4]) for r in foes]
        n_min = min(len(g) for g in g_my + g_en)
        diff = [sum(g[m] for g in g_my) - sum(g[m] for g in g_en) for m in range(n_min)]

        order, boots, seen = [], None, set()
        for item, sec in json.loads(buys):
            if is_final(item, items) and item not in seen:
                seen.add(item)
                order.append((item, sec))
            elif item in BOOTS and boots is None:   # ботинки 2-го уровня (у них теперь есть улучшения)
                boots = (item, sec)

        def state(sec):
            m = min(sec // 60, n_min - 1) if n_min else 0
            d = diff[m] if diff else 0
            return d, expected_win(curve, m, d)

        slots = {}
        for k, (item, sec) in enumerate(order[:4]):
            d, p0 = state(sec)
            slots[str(k + 1)] = (item, win - p0, d)
        if boots:
            d, p0 = state(boots[1])
            slots["boots"] = (boots[0], win - p0, d)
        games.append({"id": mid, "win": win, "feat": feat, "opp": opp, "runes": json.loads(runes),
                      "slots": slots, "order": [i for i, _ in order], "cur": patch == patches[0],
                      "w0": (1.0 if patch == patches[0] else OLD_PATCH_WEIGHT)
                            * SERVER_WEIGHT.get(mid.split("_")[0], 1.0)})
    return games


# ---------------------------------------------------------------- веса и оценки

def weigh(games, feat_now, opp_now):
    """Вес каждой игры по похожести состава на текущий."""
    if not feat_now:
        for g in games:
            g["w"] = g["w0"]
        return
    sd = {}
    for f in FEATURES:
        vals = [g["feat"][f] for g in games]
        m = sum(vals) / len(vals)
        sd[f] = max(1e-6, math.sqrt(sum((v - m) ** 2 for v in vals) / len(vals)))
    for g in games:
        dist = sum(((g["feat"][f] - feat_now[f]) / sd[f]) ** 2 for f in FEATURES)
        # у случайной игры dist ≈ 2 × число признаков, её вес ≈ e^-1 — похожие весят в разы больше
        w = math.exp(-dist / (2 * SIM_WIDTH ** 2 * len(FEATURES)))
        if opp_now and g["opp"] == opp_now:
            w *= 1 + SAME_OPP_BONUS
        g["w"] = g["w0"] * w


def score(rows):
    """rows: [(вес, остаток)] -> (оценка влияния на победу, эффективное число игр, доля веса)."""
    sw = sum(w for w, _ in rows)
    sw2 = sum(w * w for w, _ in rows)
    if not sw:
        return 0.0, 0.0
    eff = sw * sw / sw2
    # сглаживание к нулю: при малой выборке оценка ближе к «не влияет»
    est = sum(w * r for w, r in rows) / sw * eff / (eff + PRIOR)
    return est, eff


def rank_slot(games, slot, cond=None, state=None):
    """Варианты предмета для слота: [(item, оценка, эфф. игр, доля)] по убыванию оценки."""
    by = defaultdict(list)
    total = 0.0
    for g in games:
        s = g["slots"].get(slot)
        if not s or (cond and not cond(g)):
            continue
        item, resid, diff = s
        if state == "ahead" and diff < STATE_GAP or state == "behind" and diff > -STATE_GAP:
            continue
        by[item].append((g["w"], resid))
        total += g["w"]
    # Оценка — относительно среднего по слоту: до этого слота доходят не все игры,
    # поэтому сравниваем варианты между собой, а не с 50%.
    mean = sum(w * r for rows in by.values() for w, r in rows) / total if total else 0
    out = []
    for item, rows in by.items():
        rows = [(w, r - mean) for w, r in rows]
        est, eff = score(rows)
        if eff >= MIN_EFF:
            out.append((item, est, eff, sum(w for w, _ in rows) / total if total else 0))
    return sorted(out, key=lambda x: -x[1])


def pick(ranked, exclude=()):
    """Лучший вариант, но популярный остаётся, если альтернатива не лучше заметно."""
    cands = [r for r in ranked if r[0] not in exclude]
    if not cands:
        return None
    popular = max(cands, key=lambda r: r[3])
    best = cands[0]
    # Отходим от популярного, только если разница больше двух стандартных ошибок:
    # разброс исхода одной игры ~0.48, поэтому на 70 играх оценка «гуляет» на ±6%.
    se = lambda r: RESID_SD / math.sqrt(max(r[2], 1))
    need = max(CORE_EDGE, 2 * math.sqrt(se(best) ** 2 + se(popular) ** 2))
    return best if best[0] != popular[0] and best[1] - popular[1] >= need else popular


# ---------------------------------------------------------------- руны

def best_runes(games, runes_known):
    """Страница рун: ключевая руна и вторая ветка по влиянию, затем каждый ряд отдельно.
    Только текущий патч: руны часто меняют в патчах, и прошлый патч (его игр больше)
    тянул бы к странице, которая уже ослаблена. От популярной страницы отходим только
    при заметной разнице (то же правило двух стандартных ошибок, что и у предметов).
    «Популярная» страница — как на KR (если там хватает игр), а не как в среднем по базе."""
    games = [g for g in games if g.get("cur", True)]
    if len(games) < RUNES_MIN_GAMES:
        return None
    pop_srv = sum(g["id"].startswith(RUNES_POP_SERVER + "_") for g in games) >= RUNES_POP_MIN
    in_pop = lambda g: not pop_srv or g["id"].startswith(RUNES_POP_SERVER + "_")
    sw = sum(g["w"] for g in games)
    mean = sum(g["w"] * g["win"] for g in games) / sw if sw else 0.5

    def rows_for(key_fn, sub=None):
        by = defaultdict(list)
        for g in games:
            r = g["runes"]
            if len(r) != 11 or None in r or (sub and not sub(g)):
                continue
            by[key_fn(r)].append((g["w"], g["win"] - mean, in_pop(g)))
        res = []
        for k, rows in by.items():
            est, eff = score([(w, x) for w, x, _ in rows])
            if eff >= MIN_EFF:
                res.append((k, est, eff, sum(w for w, _, p in rows if p)))
        return res

    combos = rows_for(lambda r: (r[0], r[2], r[1]))       # (ветка, ключевая, вторая ветка)
    if not combos:
        return None
    best = pick(sorted(combos, key=lambda x: -x[1]))
    tree, keystone, sub_tree = best[0]
    same = lambda g: (g["runes"][0], g["runes"][2], g["runes"][1]) == best[0]
    page = [keystone]
    for k in (3, 4, 5):   # три ряда основной ветки
        opts = sorted(rows_for(lambda r: r[k], same), key=lambda x: -x[1])
        page.append(pick(opts)[0] if opts else None)
    sec = sorted(rows_for(lambda r: tuple(sorted(r[6:8])), same), key=lambda x: -x[1])
    shards = []
    for k in (8, 9, 10):
        opts = sorted(rows_for(lambda r: r[k], same), key=lambda x: -x[1])
        shards.append(pick(opts)[0] if opts else None)
    if None in page or not sec or None in shards or not all(i in runes_known for i in page):
        return None
    # порядок двух рун второй ветки — как у самой частой страницы с этой парой
    pair = pick(sec)[0]
    order = next((g["runes"][6:8] for g in games if same(g) and tuple(sorted(g["runes"][6:8])) == pair),
                 list(pair))
    return {"primaryTree": tree, "secondaryTree": sub_tree, "selectedRunes": page + list(order),
            "selectedShards": shards, "_info": (best[1], best[2])}


# ---------------------------------------------------------------- главное

def warm(items, ranged):
    """Заранее загружает в память игры чемпионов, по которым в базе хватает игр,
    чтобы в выборе чемпиона план считался за доли секунды. Вызывать в фоне."""
    if not available():
        return
    db = _db()
    try:
        patches = recent_patches(db)
        if not patches:
            return
        prof = profiles(db, patches)
        curve = win_curve(db, patches)
        q = ",".join("?" * len(patches))
        pairs = db.execute(f"""SELECT p.champ, p.role FROM parts p JOIN matches m ON m.id = p.match
                               WHERE m.patch IN ({q}) AND p.buys IS NOT NULL
                               GROUP BY p.champ, p.role HAVING COUNT(*) >= ?
                               ORDER BY COUNT(*) DESC LIMIT ?""",
                           (*patches, MIN_GAMES, WARM_TOP)).fetchall()
        for champ, role in pairs:
            key = ("games", champ, role, tuple(patches))
            _cache[key] = (time.time(), champion_games(db, champ, role, patches, prof, ranged, items, curve))
    finally:
        db.close()


def situational(champ, role, enemies, opp, items, ranged, runes_known):
    """План по своей базе или None, если игр мало.
    Возвращает {"games", "eff", "core": [1-й, ботинки, 2-й], "next": [...], "ahead": [...],
    "behind": [...], "runes", "why": {item: (оценка, эфф. игр)}}."""
    if not available():
        return None
    db = _db()
    try:
        patches = recent_patches(db)
        if not patches:
            return None
        prof = profiles(db, patches)
        curve = win_curve(db, patches)
        key = ("games", champ, role, tuple(patches))
        if key in _cache and time.time() - _cache[key][0] < 1800:
            games = _cache[key][1]
        else:
            games = champion_games(db, champ, role, patches, prof, ranged, items, curve)
            _cache[key] = (time.time(), games)
    finally:
        db.close()
    if len(games) < MIN_GAMES:
        return {"games": len(games), "few": True}

    weigh(games, team_features(enemies, prof, ranged), opp)
    why = {}

    def take(slot, exclude=(), cond=None):
        r = pick(rank_slot(games, slot, cond), exclude)
        if r:
            why[r[0]] = (r[1], r[2])
        return r[0] if r else None

    first = take("1")
    second = take("2", {first}, (lambda g: g["slots"].get("1", (None,))[0] == first) if first else None) \
        or take("2", {first})
    boots = take("boots")
    have = {first, second}
    # предметы, с которыми заметно чаще проигрывают, не советуем; если после такой сборки
    # ничего не осталось — берём 3-й предмет по всем играм
    ok3 = lambda rows: [r for r in rows if r[0] not in have and r[1] > -DROP]
    nxt = ok3(rank_slot(games, "3", lambda g: set(g["order"][:2]) == have)) or ok3(rank_slot(games, "3"))
    bad = {r[0] for slot in ("3", "4") for r in rank_slot(games, slot) if r[1] <= -DROP}
    for r in nxt:
        why.setdefault(r[0], (r[1], r[2]))
    ahead = [r for r in rank_slot(games, "3", state="ahead") if r[0] not in have and r[1] > -DROP][:2]
    behind = [r for r in rank_slot(games, "3", state="behind") if r[0] not in have and r[1] > -DROP][:2]
    late = [r for r in rank_slot(games, "4") if r[0] not in have and r[1] > -DROP][:4]
    w = [g["w"] for g in games]
    eff = sum(w) ** 2 / sum(x * x for x in w) if sum(w) else 0
    return {"games": len(games), "eff": eff, "few": False,
            "core": [i for i in (first, boots, second) if i],
            "next": [r[0] for r in nxt[:4]], "late": [r[0] for r in late],
            "ahead": [r[0] for r in ahead], "behind": [r[0] for r in behind],
            "scores": {r[0]: (r[1], r[2]) for lst in (nxt, ahead, behind, late) for r in lst},
            "runes": best_runes(games, runes_known) if USE_LOCAL_RUNES else None, "why": why, "bad": sorted(bad - have)}
