"""
Советы в выборе чемпиона: кого взять и кого забанить.

Оценка пика = твой винрейт на чемпионе (со сглаживанием: пара удачных игр не делает его лучшим)
            + матчап против врага на твоей роли (OP.GG, Emerald+, десятки тысяч игр)
            + небольшая поправка за состав команды (урон одного типа, нет танка, много контроля).
Ценность бана = как часто чемпиона берут × насколько он тебе мешает: матчап против твоих чемпионов,
                его сила в мете и твой личный счёт против него.
"""
import time

import builds
import history
import sources
from lcu import actions
from sources import champ_name, champ_ru, ddragon
from util import log, log_error, out

ROLE_KEYS = history.ORDER                      # номер роли -> ключ роли в истории
HALF_LIFE = 45 * 86400                         # игра полуторамесячной давности весит вдвое меньше
NORMAL_WEIGHT = 0.6                            # обычные игры говорят о ранкеде меньше
PRIOR_GAMES = 20                               # «вес» общего винрейта чемпиона против твоего личного
UNFAMILIAR = 0.05                              # штраф за чемпиона, на котором ты почти не играл
MATCHUP_PRIOR = 200
RECORD_PRIOR = 100                             # личный счёт против чемпиона — в основном удача (проверено на истории),
                                               # поэтому 1-8 сдвигает оценку всего на ~3%
POOL_MIN = 3                                   # столько игр на роли — и чемпион в твоём пуле
POOL_MAX = 8
SHOW_PICKS, SHOW_BANS = 4, 4
WARN_GAP = 0.06                                # насколько хуже лучшего должен быть пик, чтобы предупредить


def _solo_like(r):
    return r.get("sr") and r.get("queue") in (420, 440, 400, 430, 480, 490, 700)


def _cid(r):
    return r.get("cid") or ddragon()["names"].get(r.get("champ"))


def champ_records(role, now=None, hist=None):
    """{чемпион: {"w", "g" (со старением), "wins", "games" (как есть)}} по играм на роли."""
    now = now or time.time()
    res = {}
    for r in hist if hist is not None else history.load():
        if not _solo_like(r) or r.get("role") != ROLE_KEYS[role]:
            continue
        cid = _cid(r)
        if not cid:
            continue
        w = 0.5 ** (max(0, now - r["ts"] / 1000) / HALF_LIFE) * (1 if r.get("queue") in (420, 440) else NORMAL_WEIGHT)
        s = res.setdefault(cid, {"w": 0.0, "g": 0.0, "wins": 0, "games": 0})
        s["w"] += w * bool(r["win"])
        s["g"] += w
        s["wins"] += bool(r["win"])
        s["games"] += 1
    return res


def enemy_records(hist=None):
    """{чемпион врага: (побед, игр)} и общий винрейт."""
    res, w, g = {}, 0, 0
    for r in hist if hist is not None else history.load():
        if not _solo_like(r) or not r.get("foes"):
            continue
        w, g = w + bool(r["win"]), g + 1
        for f in r["foes"]:
            a, b = res.get(f, (0, 0))
            res[f] = (a + bool(r["win"]), b + 1)
    return res, (w / g if g else 0.5)


def my_role():
    """Роль, на которой ты играешь чаще всего (по последним играм)."""
    recs = [r["role"] for r in history.load()[-60:] if _solo_like(r) and r.get("role") in ROLE_KEYS]
    return ROLE_KEYS.index(max(set(recs), key=recs.count)) if recs else 1


def global_wr(cid, role, meta):
    m = meta.get(role, {}).get(cid)
    return m["win"] / m["play"] if m and m.get("play") else None


def base_estimate(cid, role, rec, meta):
    """Шанс победы на чемпионе без учёта составов: твой результат + общий винрейт."""
    prior = global_wr(cid, role, meta)
    prior = (0.48 if prior is None else prior) - UNFAMILIAR * max(0.0, 1 - rec.get("games", 0) / 10)
    return (rec.get("w", 0) + PRIOR_GAMES * prior) / (rec.get("g", 0) + PRIOR_GAMES)


def matchup_delta(counters, enemy):
    """Насколько чаще чемпион побеждает против этого соперника, чем в среднем."""
    if not counters or enemy not in counters:
        return 0.0
    play = sum(v[0] for v in counters.values())
    base = sum(v[1] for v in counters.values()) / play if play else 0.5
    p, w = counters[enemy]
    return (w + MATCHUP_PRIOR * base) / (p + MATCHUP_PRIOR) - base


def comp_adjust(cid, allies, enemies):
    """Небольшая поправка за составы: [(поправка, причина)]."""
    champs, prof = ddragon()["champs"], sources.profiles()
    me = champs.get(cid)
    res = []
    if not me:
        return res
    mates = [champs[a] for a in allies if a in champs]
    if len(mates) >= 3:
        share = builds.magic_share(mates)
        ap = builds.ap_share(me) >= 0.5
        if share >= 0.6:
            res.append((-0.012, "в команде уже много магического урона") if ap else (0.008, "добавит физический урон"))
        elif share <= 0.25:
            res.append((0.012, "добавит магический урон") if ap else (-0.008, "вся команда на физическом уроне"))
        if len(mates) >= 4 and builds._is_tank(me) and not any(builds._is_tank(c) for c in mates):
            res.append((0.008, "в команде нет танка"))
    cc = sum((prof.get(e) or {}).get("cc", 0) for e in enemies)
    if cc >= 6 and me["id"] in ("MasterYi", "Belveth", "Fiora", "Yasuo", "Yone", "Tryndamere", "Jax", "Viego"):
        res.append((-0.012, "у врагов много контроля"))
    return res


def rank_picks(role, enemies, allies, pickable, meta, counters, records, pool=None, min_games=POOL_MIN):
    """[{"cid", "est", "rec", "why": [...]}] по убыванию оценки."""
    odds = builds.role_odds(enemies) if enemies else {}
    res = []
    ids = pool or [c for c, r in records.items() if r["games"] >= min_games]
    for cid in ids:
        if pickable is not None and cid not in pickable:
            continue
        rec = records.get(cid, {})
        est, why = base_estimate(cid, role, rec, meta), []
        for e, p in odds.items():
            if p[role] < 0.2:
                continue
            d = matchup_delta(counters.get(cid), e) * p[role]
            est += d
            if abs(d) >= 0.007:
                why.append(f"{100 * d:+.0f}% против {champ_name(e)}")
        for d, text in comp_adjust(cid, allies, enemies):
            est += d
            why.append(text)
        res.append({"cid": cid, "est": est, "rec": rec, "why": why})
    return sorted(res, key=lambda x: -x["est"])


def rank_bans(role, meta, counters, records, foes, my_wr, skip=()):
    """[{"cid", "value", "why"}] — чьё отсутствие сильнее всего поднимет твой шанс победить."""
    pool = {c: r for c, r in records.items() if r["games"] >= POOL_MIN and counters.get(c)}
    total = sum(r["g"] for r in pool.values())
    picks, lanes = {}, {}
    for r, rows in meta.items():
        for cid, m in rows.items():
            picks[cid] = picks.get(cid, 0) + m["pick"]
            lanes.setdefault(cid, {})[r] = m
    res = []
    for cid, pick in picks.items():
        if cid in skip:
            continue
        plays = sum(m["play"] for m in lanes[cid].values())
        strength = sum(m["win"] for m in lanes[cid].values()) / plays - 0.5 if plays else 0
        mine = lanes[cid].get(role)
        lane = 0.0
        if mine and plays and total:
            share = mine["play"] / plays   # какая часть его игр — на твоей роли
            lane = -share * sum(p["g"] * matchup_delta(counters[c], cid) for c, p in pool.items()) / total
        w, g = foes.get(cid, (0, 0))
        personal = my_wr - (w + RECORD_PRIOR * my_wr) / (g + RECORD_PRIOR)
        why = []
        if g >= 5 and personal >= 0.018:
            why.append(f"твой счёт против него {w}-{g - w}")
        if lane >= 0.008:
            worst = min(pool, key=lambda c: matchup_delta(counters[c], cid) * (pool[c]["g"] ** 0.5))
            p, x = counters[worst].get(cid, (0, 0))
            why.append(f"неудобен для {champ_name(worst)}" + (f" ({100 * x / p:.0f}%)" if p >= 200 else ""))
        if strength >= 0.012:
            why.append(f"сильный в мете ({50 + 100 * strength:.0f}%)")
        if not why:
            why.append(f"берут в {100 * pick:.0f}% игр")
        res.append({"cid": cid, "value": pick * (strength + lane + personal), "why": why})
    return sorted((x for x in res if x["value"] > 0), key=lambda x: -x["value"])


# ---------------------------------------------------------------- состояние выбора чемпиона

def parse_session(session):
    """Что уже известно в выборе чемпиона."""
    cell = session.get("localPlayerCellId")
    mine = {"ban": [], "pick": []}
    bans = session.get("bans") or {}
    banned = {b for k in ("myTeamBans", "theirTeamBans") for b in bans.get(k) or []}
    for a in actions(session):
        if a.get("actorCellId") == cell and a.get("type") in mine:
            mine[a["type"]].append(a)
        if a.get("type") == "ban" and a.get("completed"):
            banned.add(a.get("championId") or 0)   # общий список клиент заполняет с опозданием
    team, them = session.get("myTeam") or [], session.get("theirTeam") or []
    me = next((p for p in team if p.get("cellId") == cell), {})
    mates = [p for p in team if p.get("cellId") != cell]
    # на стадии планирования клиент уже помечает бан как начатый, но банить ещё нельзя
    planning = (session.get("timer") or {}).get("phase") == "PLANNING"
    now = lambda kind: not planning and any(a.get("isInProgress") and not a.get("completed") for a in mine[kind])
    return {
        "role": sources.ROLES.get((me.get("assignedPosition") or "").lower()),
        "me": me.get("championId") or 0,
        "intent": me.get("championPickIntent") or 0,
        "allies": tuple(sorted(p["championId"] for p in mates if p.get("championId"))),
        "intents": tuple(sorted(p.get("championPickIntent") or p.get("championId") or 0 for p in mates)),
        "enemies": tuple(sorted(p["championId"] for p in them if p.get("championId"))),
        "banned": tuple(sorted(b for b in banned if b > 0)),
        "ban_open": any(not a.get("completed") for a in mine["ban"]),
        "ban_now": now("ban"),
        "pick_open": any(not a.get("completed") for a in mine["pick"]),
        "pick_now": now("pick"),
        "phase": (session.get("timer") or {}).get("phase"),
        "bench": bool(session.get("benchEnabled")),   # ARAM: советы по пикам Ущелья не подходят
    }


class Draft:
    def __init__(self, cfg):
        self.cfg = cfg
        self.reset()

    def reset(self):
        self.sig = None
        self.spoken = set()
        self.logged = None
        self.failed_at = 0

    # ---- данные

    def pool(self, role):
        """(чемпионы пула, записи по роли). Пул — из настроек или из истории."""
        records = champ_records(role)
        names = ddragon()["names"]
        fixed = [names[n] for n in self.cfg["pool"].get(ROLE_KEYS[role], []) if n in names]
        if fixed:
            return fixed, records
        ids = [c for c, r in records.items() if r["games"] >= POOL_MIN]
        ids = sorted(ids, key=lambda c: -records[c]["g"])[:POOL_MAX]
        return ids, records

    def data(self, role):
        meta = sources.opgg_meta()
        ids, records = self.pool(role)
        if len(ids) < 3:
            # роль непривычная (автозаполнение): добавляем знакомых чемпионов, которые на ней играют, и лучших в мете
            played = {}
            for r in range(5):
                for c, x in champ_records(r).items():
                    played[c] = played.get(c, 0) + x["games"]
            lane = meta.get(role, {})
            known = sorted((c for c in played if lane.get(c, {}).get("rate", 0) >= 0.05), key=lambda c: -played[c])
            best = sorted((c for c, m in lane.items() if m["tier"] <= 2), key=lambda c: -lane[c]["win"] / lane[c]["play"])
            ids = list(dict.fromkeys(ids + known[:3] + best[:6]))[:POOL_MAX]
        got = sources.parallel(lambda c: sources.opgg_counters(c, role), ids)
        return meta, ids, records, {c: g for c, g in zip(ids, got) if g}

    def warm(self):
        """Заранее качает мету, матчапы и билды твоих основных чемпионов: в выборе чемпиона всё готово сразу."""
        try:
            role = my_role()
            _, ids, records, _ = self.data(role)
            top = sorted(ids, key=lambda c: -records.get(c, {}).get("g", 0))[:3]
            for cid in top:
                sources.get_build(cid, role)
                sources.skills_and_spells(cid, role)
        except sources.CoachlessLimited:
            pass
        except Exception as e:
            log_error("подготовка пула", e)

    # ---- совет

    def suggest(self, st, pickable=None):
        """Совет для состояния st: {"role", "picks", "bans", "warn", ...}."""
        role = st["role"] if st["role"] is not None else my_role()
        meta, ids, records, counters = self.data(role)
        taken = set(st["banned"]) | set(st["enemies"]) | set(st["allies"])
        ok = (set(pickable) if pickable else set(ddragon()["champs"])) - taken
        ok |= {st["me"]} if st["me"] else set()
        picks = rank_picks(role, st["enemies"], st["allies"], ok, meta, counters, records, ids)
        foes, my_wr = enemy_records()
        never = {ddragon()["names"].get(n) for n in self.cfg["never_ban"]}
        skip = taken | set(st["intents"]) | never | set(sorted(ids, key=lambda c: -records.get(c, {}).get("g", 0))[:3]) \
            | {st["me"], st["intent"]} | {p["cid"] for p in picks[:SHOW_PICKS]}   # своих и советуемых не баним
        bans = rank_bans(role, meta, counters, records, foes, my_wr, skip) if st["ban_open"] else []
        warn = None
        cur = st["me"] or st["intent"]
        if cur and picks and st["pick_open"]:
            mine = next((p for p in picks if p["cid"] == cur), None)
            if mine is None:
                mine = (rank_picks(role, st["enemies"], st["allies"], {cur}, meta, {}, records, [cur]) or [None])[0]
            best = picks[0]
            if mine and best["cid"] != cur and best["est"] - mine["est"] >= WARN_GAP:
                warn = {"cid": cur, "est": mine["est"], "rec": mine["rec"], "best": best}
        return {"role": role, "picks": picks[:SHOW_PICKS], "bans": bans[:SHOW_BANS], "warn": warn,
                "ban_open": st["ban_open"], "pick_open": st["pick_open"], "enemies": st["enemies"]}

    def update(self, lcu, session):
        """Новый совет или None, если с прошлого раза ничего не изменилось."""
        st = parse_session(session)
        if st["bench"] or st["phase"] == "GAME_STARTING":
            return None
        sig = tuple(st[k] for k in ("role", "me", "intent", "allies", "intents", "enemies", "banned", "ban_open",
                                    "pick_open", "ban_now", "pick_now"))
        if sig == self.sig or time.time() - self.failed_at < 5:
            return None
        if not (st["ban_open"] or st["pick_open"]):
            self.sig = sig
            return {"done": True, "picks": [], "bans": [], "warn": None}
        try:
            code, ids = lcu.get("/lol-champ-select/v1/pickable-champion-ids")
            tips = self.suggest(st, ids if code == 200 and isinstance(ids, list) and ids else None)
        except ConnectionError:
            raise
        except Exception as e:   # OP.GG не ответил и т.п. — билды работают и без советов
            self.failed_at = time.time()
            log_error("советы по пикам", e)
            return None
        self.sig = sig
        tips["speak"] = self.phrase(st, tips)
        self.print(tips)
        return tips

    def phrase(self, st, tips):
        """Короткая фраза голосом — только когда твоя очередь и только один раз."""
        if st["ban_now"] and "ban" not in self.spoken and tips["bans"]:
            self.spoken.add("ban")
            return "Бан: " + " или ".join(champ_ru(b["cid"]) for b in tips["bans"][:2]) + "."
        if st["pick_now"] and "pick" not in self.spoken and tips["picks"]:
            self.spoken.add("pick")
            best = tips["picks"][:2]
            return "Твой пик. Лучше всего " + ", потом ".join(champ_ru(p["cid"]) for p in best) + "."
        return None

    # ---- вывод

    @staticmethod
    def pick_text(p):
        rec = p["rec"]
        score = f"{rec['wins']}-{rec['games'] - rec['wins']}" if rec.get("games") else "нет игр"
        why = "; ".join(p["why"][:3])
        return f"{champ_name(p['cid'])} ≈{100 * p['est']:.0f}% (у тебя {score}{'; ' + why if why else ''})"

    def print(self, tips):
        lines = []
        if tips["bans"]:
            lines.append("  ⊘ Бан: " + " · ".join(
                champ_name(b["cid"]) + (f" ({', '.join(b['why'][:2])})" if b["why"] else "") for b in tips["bans"][:3]))
        if tips["picks"] and tips["pick_open"]:
            lines.append("  ☆ Пик: " + " · ".join(self.pick_text(p) for p in tips["picks"][:3]))
        if tips["warn"]:
            w = tips["warn"]
            r = w["rec"]
            score = f"{r['wins']}-{r['games'] - r['wins']}" if r.get("games") else "нет игр"
            lines.append(f"  ! {champ_name(w['cid'])}: у тебя {score}, оценка {100 * w['est']:.0f}%. "
                         f"{champ_name(w['best']['cid'])} сейчас лучше — {100 * w['best']['est']:.0f}%.")
        key = "\n".join(lines)
        if lines and key != self.logged:
            self.logged = key
            for line in lines:
                log(line)

    def print_pool(self, role_name=None):
        role = ROLE_KEYS.index(role_name) if role_name in ROLE_KEYS else my_role()
        st = {"role": role, "me": 0, "intent": 0, "allies": (), "intents": (), "enemies": (), "banned": (),
              "ban_open": True, "pick_open": True}
        tips = self.suggest(st)
        out(f"\n  ТВОЙ ПУЛ · {sources.ROLE_NAMES[role]} (оценка шанса победить без учёта составов)")
        for p in tips["picks"]:
            out(f"   {self.pick_text(p)}")
        out("\n  ЛУЧШИЕ БАНЫ")
        for b in tips["bans"]:
            out(f"   {champ_name(b['cid'])}" + (f" — {', '.join(b['why'])}" if b["why"] else ""))
        out()
