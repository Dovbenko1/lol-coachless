"""
Разбор матчей после игры: что получилось, над чем поработать, тренды и цель на следующую игру.
Каждый матч сохраняется в историю (history.py) — по ней строятся советы по пикам и отчёт.
"""
import history
from client import BACKUP_DIR, my_puuid
from sources import champ_name, ddragon, is_boots
from util import log, mmss, out, plural

QUEUES = {420: "Ranked Solo", 440: "Ranked Flex", 400: "Normal Draft", 430: "Normal Blind",
          480: "Swiftplay", 490: "Quickplay", 450: "ARAM", 700: "Clash", 720: "ARAM Clash", 900: "URF",
          1900: "URF", 1700: "Arena", 1710: "Arena", 1740: "Arena", 1750: "Arena", 2400: "ARAM: Mayhem",
          3270: "ARAM: Mayhem", 3140: "Practice Tool"}
SR_MODES = {"CLASSIC", "SWIFTPLAY"}   # обычное Ущелье: URF и другие режимы в тренды не идут
POS_TO_ROLE = {"top": "top", "jungle": "jungle", "middle": "mid", "bottom": "adc", "utility": "support"}
ROLE_RU = {"top": "Top", "jungle": "Jungle", "mid": "Mid", "adc": "ADC", "support": "Support", "lane": "Lane"}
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


def guess_role(p, team):
    """Роль игрока по косвенным признакам (в данных матча линии указаны ненадёжно)."""
    if history.SMITE in (p.get("spell1Id"), p.get("spell2Id")):
        return "jungle"
    if p is min(team, key=_cs):
        return "support"
    champ = ddragon()["champs"].get(p["championId"]) or {}
    if (champ.get("tags") or [""])[0] == "Marksman":
        return "adc"
    lane = (p.get("timeline") or {}).get("lane")
    return {"TOP": "top", "MIDDLE": "mid"}.get(lane, "lane")


ALL_GAMES = 200            # больше клиент не отдаёт
NEW_GAMES = 20


def match_list(lcu, n=NEW_GAMES, timeout=60):
    """Последние матчи из клиента. Клиент запоминает ответ на первый запрос и какое-то время отдаёт
    его же, сколько игр ни попроси. Поэтому при запуске первым идёт запрос всех 200 игр: раньше
    программа начинала с трёх, и в истории оставались дыры."""
    st, data = lcu.get(f"/lol-match-history/v1/products/lol/current-summoner/matches?begIndex=0&endIndex={n - 1}",
                       timeout=timeout)
    return ((data or {}).get("games") or {}).get("games") or [] if st == 200 and isinstance(data, dict) else []


def is_practice(g):
    """Тренировка, своя игра или игра с ботами: для статистики не годится. Clash клиент тоже называет
    «своей» игрой, но это настоящий матч."""
    queue = g.get("queueId") or 0
    return 800 <= queue < 900 or (g.get("gameType") == "CUSTOM_GAME" and queue not in (700, 720))


def newest_game(lcu):
    return max(match_list(lcu), key=lambda g: g.get("gameCreation", 0), default=None)


# ---- тренды и цели

def recent_records(n=20, role=None):
    """Последние n игр на Ущелье 5 на 5 (если по роли набралось 3+ игр — только по ней)."""
    hist = [r for r in history.load() if r.get("sr")]
    if role:
        same = [r for r in hist if r.get("role") == role]
        if len(same) >= 3:
            hist = same
    return hist[-n:]


PERSONAL_MIN_GAMES = 5   # игр на чемпионе, чтобы показывать статистику
PERSONAL_MIN_ITEM = 2    # игр с предметом


def personal_items(champ_name):
    """Строка вида 'Твои предметы на Nocturne (8 игр, 5-3): Eclipse 4-1, Hubris 1-2'."""
    recs = [r for r in history.load() if r.get("champ") == champ_name and r.get("items") is not None]
    if len(recs) < PERSONAL_MIN_GAMES:
        return None
    items = ddragon()["items"]
    stat = {}
    for r in recs:
        for i in set(r["items"]):
            it = items.get(i)
            if it and not is_boots(i) and it.get("gold", {}).get("total", 0) >= 2000:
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


COST_GAMES = 150     # по скольким последним играм считаем цену ошибки
COST_PRIOR = 12      # сглаживание: ошибка с парой игр не выглядит решающей


RESULTS = GOAL_SKIP | {"dragons"}   # это скорее итог проигранной игры, чем её причина
SURE_GAMES = 15      # столько игр с ошибкой и без неё нужно, чтобы верить разнице в победах


def problem_stats(role=None):
    """{проблема: (цена, доля побед с ней, игр с ней, доля побед без неё, игр без неё)} по своей истории.
    Цена — на сколько реже ты побеждаешь в играх с этой ошибкой (со сглаживанием)."""
    recs = recent_records(COST_GAMES, role)
    if len(recs) < 20:
        return {}
    won = lambda rs: sum(bool(r["win"]) for r in rs)
    base = won(recs) / len(recs)
    smooth = lambda rs: (won(rs) + COST_PRIOR * base) / (len(rs) + COST_PRIOR)
    res = {}
    for k in PROBLEMS:
        bad = [r for r in recs if k in r.get("tags", [])]
        ok = [r for r in recs if k not in r.get("tags", [])]
        res[k] = (smooth(ok) - smooth(bad), won(bad) / max(len(bad), 1), len(bad), won(ok) / max(len(ok), 1), len(ok))
    return res


def problem_cost(role=None):
    return {k: v[0] for k, v in problem_stats(role).items()}


def pick_tips(spec, tips, stats):
    """Советы в порядке важности: до двух точных (по таймлайну), потом общие; внутри — по твоей истории:
    сначала то, что чаще отнимает победы. Что побед у тебя не отнимает, не показываем."""
    if stats:
        useful = lambda x: not (stats[x[0]][0] < 0 and min(stats[x[0]][2], stats[x[0]][4]) >= SURE_GAMES)
        price = lambda x: -stats[x[0]][0] * (0.3 if x[0] in RESULTS else 1)
        spec, tips = sorted(filter(useful, spec), key=price), sorted(filter(useful, tips), key=price)
    shown = spec[:2]
    keys = {key for key, _ in shown}
    # общий «много смертей» не дублирует точный совет про смерти, а отставание по золоту — отставание к 10-й минуте
    return shown + [(key, text) for key, text in tips
                    if not (key == "deaths" and keys & DEATH_KEYS or key == "opp_gold" and "lane" in keys)]


def own_numbers(key, stats):
    """«С этой ошибкой ты побеждаешь в 38% игр, без неё — в 72%» — если игр хватает и разница заметна."""
    if key not in stats or key in RESULTS:
        return ""
    _, bad, n_bad, ok, n_ok = stats[key]
    if min(n_bad, n_ok) < SURE_GAMES or ok - bad < 0.1:
        return ""
    return f" С этой ошибкой ты побеждаешь в {100 * bad:.0f}% игр, без неё — в {100 * ok:.0f}%."


def pick_goal(role=None):
    """Цель на игру: ошибка, которая за последние 10 игр обошлась дороже всего, — как часто она
    повторяется (минимум в 2 играх и в 30%) и насколько реже ты с ней побеждаешь."""
    recs = recent_records(10, role)
    if role is None and recs:
        roles = [r.get("role") for r in recs]
        role = max(set(roles), key=roles.count)
    top = [(k, c) for k, c in recurring(recs) if k not in GOAL_SKIP]
    cost = problem_cost(role)
    if cost:   # то, что побед не отнимает, целью не ставим; итоги игры (драконы) — только если больше нечего
        top = [kc for kc in top if cost[kc[0]] > 0.01]
        top.sort(key=lambda kc: (kc[0] in RESULTS, -kc[1] * cost[kc[0]]))
    # цель, которая выполнена 3 игры подряд, освоена — переходим к следующей проблеме
    last3 = recs[-GOAL_STREAK:]
    mastered = {k for k, _ in top
                if len(last3) == GOAL_STREAK and all(k not in r.get("tags", []) for r in last3)}
    fresh = [(k, c) for k, c in top if k not in mastered and c >= 2 and (mastered or c >= 0.3 * len(recs))]
    if not fresh:
        return None
    key, cnt = fresh[0]
    done = next((k for k, _ in top if k in mastered and top[0][0] == k), None)
    return {"key": key, "text": PROBLEMS[key][1](role), "count": cnt, "games": len(recs), "mastered": done,
            "cost": round(100 * cost[key]) if cost else None}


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
        out(f"\nДля трендов нужно минимум 3 сыгранные игры (сейчас {len(recs)}).\n")
        return
    wins = [r for r in recs if r["win"]]
    loss = [r for r in recs if not r["win"]]
    out("\n" + line)
    out(f"  ТРЕНДЫ · последние {len(recs)} игр · побед {len(wins)}, поражений {len(loss)} "
          f"({100 * len(wins) / len(recs):.0f}%)")
    out(line)
    top = [(k, c) for k, c in recurring(recs) if c >= 2]
    if top:
        out("  Что повторяется:")
        for key, cnt in top[:5]:
            out(f"   - {PROBLEMS[key][0]} — в {cnt} играх из {len(recs)}")

    def avg(rs, f):
        vals = [r[f] for r in rs if r.get(f) is not None]
        return sum(vals) / len(vals) if vals else 0

    out(f"\n  В среднем:  KDA {avg(recs, 'k'):.1f}/{avg(recs, 'd'):.1f}/{avg(recs, 'a'):.1f}   "
          f"фарм {avg(recs, 'cspm'):.1f}/мин   обзор {avg(recs, 'vpm'):.1f}/мин   "
          f"участие {avg(recs, 'kp'):.0f}%")
    if wins and loss:
        out("\n  Победы против поражений:")
        rows = [("смертей за игру", "d", "{:.1f}"), ("смертей до 10-й минуты", "early", "{:.1f}"),
                ("участие в убийствах, %", "kp", "{:.0f}"), ("фарм в минуту", "cspm", "{:.1f}"),
                ("обзор в минуту", "vpm", "{:.1f}"), ("золото к 10-й против оппонента", "gd10", "{:+.0f}"),
                ("драконов у команды", "drag", "{:.1f}")]
        for name, f, fmt in rows:
            if any(r.get(f) is not None for r in wins) and any(r.get(f) is not None for r in loss):
                out(f"   {name:<32} {fmt.format(avg(wins, f)):>7}  /  {fmt.format(avg(loss, f))}")
    by = {}
    for r in recs:
        w, g = by.get(r["champ"], (0, 0))
        by[r["champ"]] = (w + bool(r["win"]), g + 1)
    out("\n  Чемпионы (победы-поражения):  " + "   ".join(
        f"{c} {w}-{g - w}" for c, (w, g) in sorted(by.items(), key=lambda kv: -kv[1][1])[:6]))
    goal = pick_goal()
    if goal:
        out(f"\n  Главная цель сейчас: {goal['text']}.")
    out(line + "\n")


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
    st, t = lcu.get(f"/lol-match-history/v1/game-timelines/{game_id}", timeout=30)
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
        return {"gold": a.get("totalGold", 0) - b.get("totalGold", 0), "cs": cs(a) - cs(b),
                "xp": a.get("xp", 0) - b.get("xp", 0), "mine": cs(a)}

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
            "xy": (e.get("position") or {}).get("x", 0), "yy": (e.get("position") or {}).get("y", 0),
            "pick": enemies >= 2 and not fight,
            "solo": enemies == 1 and e.get("killerId") == oid and ts < 14 * 60000,
            "obj": (obj["monsterType"], (obj["timestamp"] - ts) // 1000) if obj else None,
        })
    first = next((e.get("killerId") for e in events if e.get("type") == "ELITE_MONSTER_KILL"
                  and e.get("monsterType") == "DRAGON"), None)
    return {"d10": diff(10), "d15": diff(15), "deaths": deaths,
            "fdrag": None if first is None else int(first not in theirs)}


def analyze_game(lcu, game_id, my_pos="", goal=None, quiet=False, save=True):
    """Разбор матча: цифры, по минутам, сравнение с оппонентом, что получилось и советы.
    Возвращает запись для истории ({} — разбирать нечего, None — данных ещё нет). quiet=True — ничего не печатать."""
    st, g = lcu.get(f"/lol-match-history/v1/games/{game_id}", timeout=30)
    if st == 200 and isinstance(g, dict) and is_practice(g):
        if not quiet:
            log("Тренировка, своя игра или игра с ботами — в статистику не идёт.")
        return {}
    if st != 200 or not isinstance(g, dict) or len(g.get("participants", [])) < 2:
        return None
    dur = g.get("gameDuration", 0)
    if dur < 300:
        if not quiet:
            log("Матч был слишком коротким (ремейк) — разбор не делаю.")
        return {}
    puuid = my_puuid(lcu)
    pid = next((i["participantId"] for i in g["participantIdentities"]
                if i.get("player", {}).get("puuid") == puuid), None)
    me = next((p for p in g["participants"] if p["participantId"] == pid), None)
    if not me:
        return None

    champs = ddragon()["champs"]
    cname = lambda p: (champs.get(p["championId"]) or {}).get("name", "?")
    team = [p for p in g["participants"] if p["teamId"] == me["teamId"]]
    foes = [p for p in g["participants"] if p["teamId"] != me["teamId"]]
    s = me["stats"]
    mins = dur / 60
    sr = g.get("mapId") == 11 and len(team) == 5 and g.get("gameMode", "CLASSIC") in SR_MODES
    mine, their = (history.team_roles(team), history.team_roles(foes)) if sr else ({}, {})
    role = mine.get(pid) or POS_TO_ROLE.get(my_pos) or (guess_role(me, team) if sr else "lane")
    opp = None
    if sr and role != "lane":
        cands = [p for p in foes if (their.get(p["participantId"]) or guess_role(p, foes)) == role]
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
        spec.append(("obj_deaths", f"Смерть перед объектом: умер на {mmss(x['t'])}, и через {x['obj'][1]} с враги "
                     f"забрали {OBJ_NAMES[x['obj'][0]]}{many}. За минуту до объекта не дерись в одиночку: "
                     f"будь жив и рядом с командой."))
    if len(early) >= 2:
        when = ", ".join(mmss(x["t"]) for x in early[:4])
        spec.append(("early_deaths", f"Ранние смерти: {len(early)} до 10-й минуты ({when}). В начале игры каждая "
                     f"смерть стоит волну миньонов и уровень — не рискуй, пока не знаешь, где враги."))
    if len(deep) >= 3 and len(deep) * 2 >= len(deaths):
        spec.append(("deep", f"{len(deep)} из {len(deaths)} смертей — на чужой половине карты. "
                     f"Заходи туда только с обзором и когда видишь врагов на карте."))
    if len(picks) >= 3 and len(picks) * 2 >= len(deaths):
        spec.append(("picks", f"{len(picks)} из {len(deaths)} смертей — тебя ловили одного двое и больше врагов. "
                     f"После линии не ходи по карте в одиночку: фарми ту линию, рядом с которой команда."))
    if len(solo) >= 2 and opp:
        spec.append(("solo", f"Проиграл 1 на 1 оппоненту ({cname(opp)}) до 14-й минуты: {len(solo)} {plural(len(solo), 'раз', 'раза', 'раз')}. "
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
            tips.append(("vision", f"Мало обзора: {vis} {plural(vis, 'очко', 'очка', 'очков')} ({vpm:.2f} в минуту, цель — от {low_v}). Ставь варды "
                         f"перед объектами и меняй тринкет на сканер после лейнинга."))
        elif vpm >= {"support": 2.2, "jungle": 1.2}.get(role, 0.9):
            good.append(f"Хороший обзор: {vis} {plural(vis, 'очко', 'очка', 'очков')} ({vpm:.1f} в минуту).")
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

    tags = [key for key, _ in spec + tips]   # в истории остаются все найденные проблемы, а показываем три
    stats = {} if quiet else problem_stats(role)
    shown = pick_tips(spec, tips, stats)

    in_order = lambda ps, roles: ([p["championId"] for p in sorted(
        ps, key=lambda p: history.ORDER.index(roles[p["participantId"]]))] if roles else [p["championId"] for p in ps])
    rec = {
        "id": game_id, "ts": g.get("gameCreation", 0), "win": win, "champ": cname(me), "role": role,
        "queue": g.get("queueId"), "sr": sr, "mins": round(mins, 1), "k": k, "d": d, "a": a,
        "kp": round(kp), "cspm": round(cspm, 2), "share": round(share), "vpm": round(vpm, 2), "pinks": pinks,
        "gd10": d10["gold"] if d10 else None, "gd15": d15["gold"] if d15 else None,
        "early": len(early) if tl else None, "deep": len(deep) if tl else None,
        "drag": my_t.get("dragonKills", 0), "edrag": en_t.get("dragonKills", 0), "tags": tags,
        "items": [s.get(f"item{n}", 0) for n in range(6) if s.get(f"item{n}", 0)],
        "v": history.VERSION, "cid": me["championId"], "patch": ".".join(str(g.get("gameVersion", "")).split(".")[:2]),
        "side": me["teamId"], "dur": dur, "opp": opp["championId"] if opp else None,
        "foes": in_order(foes, their), "allies": in_order(team, mine), "ro": int(bool(mine and their)),
        "dth": [[x["t"], x["xy"], x["yy"], x["n"], x["pick"] + 2 * x["solo"] + 4 * bool(x["obj"])]
                for x in deaths] if tl else None,
        "objd": len(objd) if tl else None, "fdrag": tl["fdrag"] if tl else None,
        "csd10": d10["cs"] if d10 else None, "xpd10": d10["xp"] if d10 else None,
        "cs10": d10["mine"] if d10 else None, "ff": int(bool(s.get("gameEndedInSurrender"))),
    }
    if save:
        history.save_many([rec])
    if quiet:
        return rec

    line = "─" * 62
    out("\n" + line)
    out(f"  РАЗБОР МАТЧА · {'ПОБЕДА' if win else 'ПОРАЖЕНИЕ'} · {cname(me)} ({ROLE_RU.get(role, role)}) · "
          f"{int(mins)}:{dur % 60:02d} · {QUEUES.get(g.get('queueId'), g.get('gameMode', ''))}")
    out(line)
    out(f"  KDA      {k}/{d}/{a}  ({kda:.1f})   участие в убийствах {kp:.0f}%")
    out(f"  Урон     {dmg / 1000:.1f}k по чемпионам — {share:.0f}% командного, {dmg_rank}-е место")
    if sr:
        out(f"  Фарм     {cs} ({cspm:.1f}/мин)   золото {s['goldEarned'] / 1000:.1f}k")
        out(f"  Обзор    {vis} ({vpm:.1f}/мин)   контрольных вардов: {pinks}")
        if my_t and en_t:
            out(f"  Объекты  драконы {my_t.get('dragonKills', 0)}:{en_t.get('dragonKills', 0)}   "
                  f"бароны {my_t.get('baronKills', 0)}:{en_t.get('baronKills', 0)}   "
                  f"башни {my_t.get('towerKills', 0)}:{en_t.get('towerKills', 0)}")
        if opp:
            o = opp["stats"]
            out(f"\n  Против {cname(opp)}")
            for m, x in ((10, d10), (15, d15)):
                if x:
                    out(f"   {m}-я минута   золото {x['gold'] / 1000:+.1f}k   фарм {x['cs']:+d}")
            out(f"   конец игры   золото {(s['goldEarned'] - o['goldEarned']) / 1000:+.1f}k   "
                  f"фарм {cs - _cs(opp):+d}   урон {(dmg - o['totalDamageDealtToChampions']) / 1000:+.1f}k")
        if deaths:
            out("\n  Смерти (время, место, сколько врагов участвовало)")
            for i in range(0, min(len(deaths), 12), 3):
                out("   " + "   ".join(f"{mmss(x['t'])} {ZONE_RU[x['zone']]} ({x['n']})" for x in deaths[i:i + 3]))
    if good:
        out("\n  Что получилось:")
        for x in good[:3]:
            out(f"   + {x}")
    out("\n  Над чем поработать:")
    if shown:
        for n, (key, x) in enumerate(shown[:3]):
            out(f"   - {x}" + (own_numbers(key, stats) if n == 0 else ""))
    else:
        out("   Явных слабых мест по статистике нет — чистая игра.")
    if goal:
        out(f"\n  Цель на игру: {goal['text']}")
        out("   " + ("✓ выполнена" if goal["key"] not in tags
                       else "✗ не выполнена — попробуй ещё раз в следующей игре"))
    out(line + "\n")
    return rec


BACKFILL_BATCH = 10        # пишем в файл пачками: меньше записей на диск


def backfill_history(lcu, games=None, pause=None, report=None):
    """Тихо добавляет в историю прошлые матчи из клиента и пересчитывает старые записи.
    pause() — вернёт True, пока идёт выбор чемпиона или игра: тогда ждём, чтобы не мешать.
    Возвращает, сколько игр добавлено или обновлено."""
    import time
    if games is None:
        games = match_list(lcu, ALL_GAMES, 90)   # первый раз клиент грузит длинный список с сервера
    known = {r.get("id") for r in history.load() if r.get("v", 1) >= history.VERSION}
    todo = [g["gameId"] for g in sorted(games, key=lambda g: -g.get("gameCreation", 0))
            if g.get("gameId") and g["gameId"] not in known and g.get("gameDuration", 0) >= 300 and not is_practice(g)]
    if todo:
        history.backup_once(BACKUP_DIR)
    batch, done, fails = [], 0, 0
    for gid in todo:
        while pause and pause():
            time.sleep(5)
        try:
            rec = analyze_game(lcu, gid, quiet=True, save=False)
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            rec = None
        if rec:
            batch.append(rec)
            fails = 0
        elif rec is None:
            fails += 1
            if fails >= 5:   # клиент не отдаёт матчи — попробуем в другой раз
                break
        if len(batch) >= BACKFILL_BATCH:
            history.save_many(batch)
            done += len(batch)
            batch = []
        if len(todo) > 20:
            time.sleep(0.05)   # не занимаем клиент целиком
    history.save_many(batch)
    done += len(batch)
    if report and done:
        report(done)
    return done
