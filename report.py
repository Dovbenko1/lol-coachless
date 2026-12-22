"""
Отчёт по всем сохранённым играм: одна страница report.html, открывается в браузере без интернета.
Показывает, с чем у тебя связаны победы: чемпионы, цена ошибок, время суток, карта смертей, баны.
"""
import json
import os
import time

import draft
import history
import settings
from review import PROBLEMS, ROLE_RU
from sources import ROLE_NAMES, champ_name
from util import HERE, log_error, write_atomic

TEMPLATE = os.path.join(HERE, "report_template.html")
FILE = os.path.join(HERE, "report.html")
SESSION_GAP = 90 * 60000   # перерыв дольше (мс) — новая сессия


def rows(hist):
    """Записи истории в коротком виде для страницы, по времени, с номером игры в сессии."""
    res, prev_end, n = [], None, 0
    for r in sorted((r for r in hist if draft._solo_like(r) and r.get("ts")), key=lambda r: r["ts"]):
        n = n + 1 if prev_end and r["ts"] - prev_end <= SESSION_GAP else 1
        prev_end = r["ts"] + (r.get("mins") or 30) * 60000
        res.append({"ts": r["ts"], "w": bool(r["win"]), "c": r["champ"], "r": r.get("role"), "k": r["k"], "d": r["d"],
                    "a": r["a"], "cs": r.get("cspm") or 0, "v": r.get("vpm") or 0, "g10": r.get("gd10"),
                    "e": r.get("early"), "od": r.get("objd"), "fd": r.get("fdrag"), "t": r.get("tags") or [],
                    "dth": r.get("dth"), "sd": r.get("side"), "s": n, "rank": r.get("rank")})
    return res


def best_bans(n=8):
    try:
        role = draft.my_role()
        st = {"role": role, "me": 0, "intent": 0, "allies": (), "intents": (), "enemies": (), "banned": (),
              "ban_open": True, "pick_open": False}
        d = draft.Draft(settings.load(create=False))
        meta, ids, records, counters = d.data(role)
        foes, my_wr = draft.enemy_records()
        skip = set(sorted(ids, key=lambda c: -records.get(c, {}).get("g", 0))[:3])
        bans = draft.rank_bans(st["role"], meta, counters, records, foes, my_wr, skip)[:n]
        return ROLE_NAMES[role], [[champ_name(b["cid"]), ", ".join(b["why"])] for b in bans]
    except Exception as e:   # без интернета отчёт всё равно полезен
        log_error("баны для отчёта", e)
        return "", []


def build(path=None, rank=None):
    """Собирает отчёт и возвращает путь к файлу. rank — текущий ранг текстом, если клиент открыт."""
    path = path or FILE
    role, bans = best_bans()
    data = {"now": int(time.time() * 1000), "games": rows(history.load()), "bans": bans, "role": role,
            "rank": rank,
            "problems": {k: v[0] for k, v in PROBLEMS.items()}, "roles": ROLE_RU}
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    with open(TEMPLATE, encoding="utf-8") as f:
        page = f.read()
    write_atomic(path, page.replace("/*DATA*/null", text, 1))
    return path
