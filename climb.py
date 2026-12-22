"""
Подъём по рангу: после каждой игры в Ranked Solo записывает LP в историю, показывает
прогресс по плану и останавливает после серии поражений.

LP считается от Master 0: Grandmaster 1900 LP = 1900, Diamond I 50 LP = −50, Diamond II 50 LP = −150.

Прогресс по дням:  python coachless_import.py --plan
"""
import datetime
import json
import os
import time

import history
from util import HERE, out, plural

# План: дата старта (ГГГГ-ММ-ДД), сколько дней, LP на старте и цель. Свой план кладётся
# в climb_plan.json рядом со скриптом, например:
#   {"start": "2026-11-24", "days": 30, "start_lp": 0, "target": 1600, "daily_games": 11}
# Без этого файла строка про план не показывается, остальное (LP, стоп-правило) работает.
PLAN_FILE = os.path.join(HERE, "climb_plan.json")
PLAN_START = None
PLAN_DAYS = 30
PLAN_START_LP = 0
PLAN_TARGET = 1600
DAILY_GAMES = 10           # норма ранкед-игр в день
STOP_AFTER = 2             # столько поражений подряд в одной сессии — стоп
BREAK_MIN = 60             # перерыв после стопа, минут
SESSION_GAP = 90 * 60      # перерыв дольше этого (секунд) — новая сессия

try:
    with open(PLAN_FILE, encoding="utf-8") as _f:
        _plan = json.load(_f)
    PLAN_START = _plan.get("start", PLAN_START)
    PLAN_DAYS = int(_plan.get("days", PLAN_DAYS))
    PLAN_START_LP = int(_plan.get("start_lp", PLAN_START_LP))
    PLAN_TARGET = int(_plan.get("target", PLAN_TARGET))
    DAILY_GAMES = int(_plan.get("daily_games", DAILY_GAMES))
    if PLAN_START:
        datetime.date.fromisoformat(PLAN_START)   # неверная дата — план просто не показывается
except (OSError, ValueError, TypeError, AttributeError):
    PLAN_START = None

SOLO = 420
TIERS = ["IRON", "BRONZE", "SILVER", "GOLD", "PLATINUM", "EMERALD", "DIAMOND"]
APEX = {"MASTER", "GRANDMASTER", "CHALLENGER"}
DIVS = {"I": 1, "II": 2, "III": 3, "IV": 4}


def abs_lp(tier, division, lp):
    """LP от Master 0 (ниже Master — отрицательные)."""
    tier = (tier or "").upper()
    if tier in APEX:
        return int(lp)
    if tier in TIERS and division in DIVS:
        return -((len(TIERS) - 1 - TIERS.index(tier)) * 4 + DIVS[division]) * 100 + int(lp)
    return None


def ranked_now(lcu):
    """{'lp': LP от Master 0, 'games': игр за сезон, 'text': 'MASTER 0 LP'} или None."""
    try:
        st, r = lcu.get("/lol-ranked/v1/current-ranked-stats")
        q = ((r or {}).get("queueMap") or {}).get("RANKED_SOLO_5x5") or {} if st == 200 else {}
    except Exception:
        return None
    tier, div, lp = q.get("tier"), q.get("division"), q.get("leaguePoints")
    value = abs_lp(tier, div, lp) if lp is not None else None
    if value is None:
        return None
    apex = (tier or "").upper() in APEX
    text = f"{tier.capitalize()} {lp} LP" if apex else f"{tier.capitalize()} {div} {lp} LP"
    return {"lp": value, "games": (q.get("wins") or 0) + (q.get("losses") or 0), "text": text}


def lp_change(lcu, game_id):
    """Сколько LP дала эта игра по данным самого клиента, или None. Эти данные есть только сразу после игры."""
    found = []
    for path in ("/lol-ranked/v1/current-lp-change-notification", "/lol-ranked/v1/notifications"):
        try:
            st, d = lcu.get(path)
        except Exception:
            return None
        if st == 200:
            found += d if isinstance(d, list) else [d]
    return next((n["leaguePointsDelta"] for n in found if isinstance(n, dict) and n.get("gameId") == game_id
                 and isinstance(n.get("leaguePointsDelta"), int)), None)


DAY_STARTS = 6            # игровой день начинается в 6:00: ночная сессия относится к вечеру


def _day(ts_ms):
    return (datetime.datetime.fromtimestamp(ts_ms / 1000) - datetime.timedelta(hours=DAY_STARTS)).date()


def _solo(hist):
    return [r for r in hist if r.get("queue") == SOLO and r.get("ts")]


def _end_ms(r):
    return r["ts"] + (r.get("mins") or 30) * 60000   # ts — начало игры


def _same_session(a, b):
    """Игра b начата не позже чем через SESSION_GAP после конца игры a."""
    return (b["ts"] - _end_ms(a)) / 1000 <= SESSION_GAP


def _session(solo, upto):
    """Ранкед-игры текущей сессии, заканчивая игрой upto."""
    i = solo.index(upto)
    out = [upto]
    while i > 0 and _same_session(solo[i - 1], solo[i]):
        i -= 1
        out.insert(0, solo[i])
    return out


def after_streak_stat(hist, n=STOP_AFTER):
    """(побед, игр) в играх, сыгранных сразу после n поражений подряд в одной сессии."""
    solo = _solo(hist)
    w = g = 0
    for k in range(n, len(solo)):
        chain = solo[k - n:k + 1]
        same = all(_same_session(chain[j], chain[j + 1]) for j in range(n))
        if same and not any(r.get("win") for r in chain[:n]):
            g += 1
            w += bool(chain[n].get("win"))
    return w, g


# Фокус каждой недели плана (дни 1–7, 8–14, 15–21, 22+): одно новое правило поверх прошлых.
WEEK_FOCUS = [
    "только Sejuani и Bel'Veth; стоп после 2 поражений подряд; 3+ контрольных варда",
    "ни одной смерти за 90 секунд до дракона, Барона или Атакхана",
    "к 10-й минуте не отставать от лесника врага по золоту; на Bel'Veth — Kraken к 11:00",
    "преимущество сразу в объекты; держать норму игр и сон",
]


def week_focus(now=None):
    """Фокус текущей недели плана или None, если план не идёт."""
    if not PLAN_START:
        return None
    day = _day((now or time.time()) * 1000)
    n = (day - datetime.date.fromisoformat(PLAN_START)).days + 1
    if not 1 <= n <= PLAN_DAYS:
        return None
    return f"день {n} из {PLAN_DAYS} — {WEEK_FOCUS[min((n - 1) // 7, len(WEEK_FOCUS) - 1)]}"


def lp_per_game(hist):
    """LP за каждую победу и за каждое поражение, где это известно: записано сразу после игры
    или видно по двум соседним играм."""
    solo = [r for r in _solo(hist) if r.get("lp") is not None and r.get("rg") is not None]
    wins, losses = [], []
    for i, r in enumerate(solo):
        d = r.get("dlp")
        if d is None and i and r["rg"] - solo[i - 1]["rg"] == 1:
            d = r["lp"] - solo[i - 1]["lp"]
        if d is not None and abs(d) <= 60:
            (wins if r.get("win") else losses).append(d)
    return wins, losses


def plan_goal(day):
    """LP по плану на конец дня (день 1 — дата старта) или None."""
    if not PLAN_START:
        return None, None
    start = datetime.date.fromisoformat(PLAN_START)
    n = (day - start).days + 1
    if not 1 <= n <= PLAN_DAYS:
        return None, n
    return PLAN_START_LP + (PLAN_TARGET - PLAN_START_LP) * n / PLAN_DAYS, n


def _lp_before(solo, first_today):
    """LP перед первой игрой дня: LP последней записанной ранкед-игры до неё."""
    i = solo.index(first_today)
    for r in reversed(solo[:i]):
        if r.get("lp") is not None:
            return r["lp"]
    return None


def stop_text(hist, last_ts_ms):
    w, g = after_streak_stat(hist)
    stat = (f" В твоей истории после {STOP_AFTER} поражений подряд: {w} {plural(w, 'победа', 'победы', 'побед')} "
            f"из {g} {plural(g, 'игры', 'игр', 'игр')} ({100 * w / g:.0f}%)." if g >= 5 else "")
    until = time.strftime("%H:%M", time.localtime(last_ts_ms / 1000 + BREAK_MIN * 60))
    return (f"⛔ СТОП: {STOP_AFTER} поражения подряд.{stat} Перерыв минимум {BREAK_MIN} минут, "
            f"а после второго такого стопа за день — закончи на сегодня.", until)


def after_game(lcu, game_id, log):
    """Вызывается после разбора матча: LP, итог дня, план, стоп-сигнал."""
    hist = history.load()
    rec = next((r for r in hist if r.get("id") == game_id), None)
    if not rec or rec.get("queue") != SOLO:
        return
    solo = _solo(hist)
    prev = next((r for r in reversed(solo[:solo.index(rec)]) if r.get("lp") is not None), None)
    delta = lp_change(lcu, game_id)
    info = ranked_now(lcu)
    # ранговая статистика иногда обновляется на несколько секунд позже истории матчей
    for _ in range(3):
        if not info or not prev or info["games"] > prev.get("rg", -1):
            break
        time.sleep(3)
        info = ranked_now(lcu)
    if info:
        one = prev and prev.get("rg") is not None and info["games"] - prev["rg"] == 1
        # соседние игры: разница надёжнее (повышение ранга в сообщении клиента может выглядеть странно)
        delta = info["lp"] - prev["lp"] if one else delta
        if delta is not None and (delta > 0) != bool(rec.get("win")) and delta != 0:
            delta = None   # победа не отнимает LP: между играми было что-то ещё
        rec = history.update(game_id, lp=info["lp"], rg=info["games"], rank=info["text"],
                             **({"dlp": delta} if delta is not None else {})) or rec
        hist = history.load()
        solo = _solo(hist)
    parts = []
    if rec.get("lp") is not None:
        parts.append(f"{rec['rank']}" + (f" ({rec['dlp']:+d} за игру)" if rec.get("dlp") is not None else ""))
    today = [r for r in solo if _day(r["ts"]) == _day(rec["ts"])]
    w = sum(1 for r in today if r.get("win"))
    day_txt = f"сегодня {w}-{len(today) - w}"
    base = _lp_before(solo, today[0])
    if base is not None and rec.get("lp") is not None:
        day_txt += f", {rec['lp'] - base:+d} LP"
    parts.append(day_txt)
    goal, n = plan_goal(_day(rec["ts"]))
    if goal is not None and rec.get("lp") is not None:
        diff = rec["lp"] - goal
        parts.append(f"план на конец {n}-го дня из {PLAN_DAYS}: {goal:.0f} LP "
                     f"({'опережаешь' if diff >= 0 else 'отстаёшь'} на {abs(diff):.0f})")
    log("  Подъём: " + " · ".join(parts))
    session = _session(solo, rec)
    if len(session) >= STOP_AFTER and not any(r.get("win") for r in session[-STOP_AFTER:]):
        text, until = stop_text(hist, _end_ms(rec))
        log(f"  {text} Следующая игра — не раньше {until}.")
    elif len(today) >= DAILY_GAMES:
        log(f"  ✓ Норма на сегодня выполнена: {len(today)} ранкед-игр. Дальше — только если играется легко.")


LONG_SESSION = 8           # с какой игры подряд проверяем, не устал ли ты
LONG_MIN_GAMES = 12        # меньше таких игр в истории — вывод делать рано
LONG_GAP = 0.08            # насколько хуже должен быть результат, чтобы предупредить


def long_session_stat(solo, start=LONG_SESSION):
    """((побед, игр) в начале сессий, (побед, игр) начиная с игры start)."""
    first, late, n = [0, 0], [0, 0], 0
    for i, r in enumerate(solo):
        n = n + 1 if i and _same_session(solo[i - 1], r) else 1
        s = late if n >= start else first
        s[0] += bool(r.get("win"))
        s[1] += 1
    return tuple(first), tuple(late)


def queue_warning(log):
    """Предупреждение, если встал в очередь вскоре после серии поражений или играешь слишком долго."""
    hist = history.load()
    solo = _solo(hist)
    if solo and (time.time() * 1000 - _end_ms(solo[-1])) / 1000 <= SESSION_GAP:
        n = len(_session(solo, solo[-1])) + 1
        (w0, g0), (w1, g1) = long_session_stat(solo)
        if n >= LONG_SESSION and g1 >= LONG_MIN_GAMES and g0 and w0 / g0 - w1 / g1 >= LONG_GAP:
            log(f"  Это уже {n}-я ранкед-игра подряд. В таких ты побеждаешь в {100 * w1 / g1:.0f}% ({w1}-{g1 - w1}), "
                f"а в начале сессии — в {100 * w0 / g0:.0f}%. Может, хватит на сегодня?")
    if len(solo) < STOP_AFTER:
        return
    last = solo[-1]
    end_ms = _end_ms(last)
    since = (time.time() * 1000 - end_ms) / 60000
    if since > BREAK_MIN:
        return
    session = _session(solo, last)
    if len(session) >= STOP_AFTER and not any(r.get("win") for r in session[-STOP_AFTER:]):
        text, until = stop_text(hist, end_ms)
        log(f"  {text} С последней игры прошло {max(0, since):.0f} мин — лучше выйти из очереди до {until}.")


def print_plan():
    """Прогресс по дням: игры, победы, LP в конце дня и цель плана."""
    hist = history.load()
    solo = _solo(hist)
    line = "─" * 62
    out("\n" + line)
    head = f"  ПЛАН · с {PLAN_START} · {PLAN_DAYS} дней · {PLAN_START_LP} → {PLAN_TARGET} LP" if PLAN_START \
        else "  ПОДЪЁМ ПО ДНЯМ"
    out(head)
    out(line)
    if not solo:
        out("  Пока нет игр в Ranked Solo.\n" + line)
        return
    start = datetime.date.fromisoformat(PLAN_START) if PLAN_START else _day(solo[0]["ts"])
    days = {}
    for r in solo:
        d = _day(r["ts"])
        if d >= start:
            days.setdefault(d, []).append(r)
    if not days:
        out("  С начала плана ещё не было игр в Ranked Solo.\n" + line)
        return
    out("  день        игр  W-L    LP в конце  по плану  разница" if PLAN_START else "  день   игр  W-L    LP в конце")
    tw = tg = 0
    for d in sorted(days):
        rs = days[d]
        w = sum(1 for r in rs if r.get("win"))
        tw += w
        tg += len(rs)
        lp = next((r["lp"] for r in reversed(rs) if r.get("lp") is not None), None)
        goal, n = plan_goal(d)
        lp_txt = f"{lp:>8d}" if lp is not None else "       —"
        goal_txt = f"{goal:>8.0f}" if goal is not None else "       —"
        diff_txt = f"{lp - goal:>+8.0f}" if lp is not None and goal is not None else "       —"
        if PLAN_START:
            out(f"  {d:%d.%m} (д{n or '-':>2})  {len(rs):>3}  {w:>2}-{len(rs) - w:<3} {lp_txt}  {goal_txt}  {diff_txt}")
        else:
            out(f"  {d:%d.%m}  {len(rs):>3}  {w:>2}-{len(rs) - w:<3} {lp_txt}")
    out(f"\n  Всего: {tg} игр, {tw}-{tg - tw} ({100 * tw / tg:.0f}%).")
    wins, losses = lp_per_game(hist)
    if len(wins) >= 3 and len(losses) >= 3:
        gw, gl = sum(wins) / len(wins), -sum(losses) / len(losses)
        out(f"  Твои LP: за победу {gw:+.1f} ({len(wins)}), за поражение {-gl:+.1f} ({len(losses)}). "
              f"LP стоят на месте при {100 * gl / (gw + gl):.1f}% побед.")
    w, g = after_streak_stat(hist)
    if g:
        out(f"  После {STOP_AFTER} поражений подряд: {w}-{g - w}. Стоп-правило экономит LP.")
    out(line + "\n")
