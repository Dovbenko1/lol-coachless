"""Общая подготовка тестов: свои временные файлы и запрет выхода в сеть.

Настоящие история, кэш и настройки не затрагиваются, клиент и игра — имитация.
Интернет нужен только один раз, если рядом ещё нет ddragon_cache.json."""
import atexit
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.dirname(os.path.abspath(__file__))]
TMP = tempfile.mkdtemp(prefix="metabuild-test-")
atexit.register(shutil.rmtree, TMP, True)

import util                                                                       # noqa: E402
util.LOG_FILE = os.path.join(TMP, "test.log")
import client                                                                     # noqa: E402
import history                                                                    # noqa: E402
import settings                                                                   # noqa: E402
import sources                                                                    # noqa: E402
from fake_client import load                                                      # noqa: E402

history.FILE = os.path.join(TMP, "history.json")
settings.FILE = os.path.join(TMP, "settings.json")
sources.CACHE_FILE = os.path.join(TMP, "cache.json")
client.BACKUP_DIR = os.path.join(TMP, "backup")
sources.ddragon()
NAMES = sources.ddragon()["names"]
CFG = {**settings.DEFAULTS, "voice": False, "panel": False}


def no_network(*a, **k):
    raise OSError("сеть в тестах отключена")


sources.http_json = sources.opgg_call = no_network


def cid(*names):
    ids = tuple(NAMES[n] for n in names)
    return ids if len(ids) > 1 else ids[0]


def fake_build(champion_id, role):
    d = load("build_belveth.json")
    b = {**d["build"], "_slots": {k: {int(i): v for i, v in rows.items()} for k, rows in d["build"]["_slots"].items()},
         "_experimental": []}
    return b, 1 if role == 5 else role


def fake_meta():
    row = lambda play, wr, pick, rate, tier=2: {"play": play, "win": int(play * wr), "pick": pick, "rate": rate,
                                                "ban": 0.05, "tier": tier}
    return {
        0: {cid("Garen"): row(90000, .51, .07, .9), cid("Yone"): row(40000, .49, .05, .4), cid("Trundle"): row(9000, .5, .01, .5)},
        1: {cid("Master Yi"): row(60000, .495, .04, .97), cid("Bel'Veth"): row(60000, .51, .03, .98),
            cid("Evelynn"): row(50000, .505, .03, .99), cid("Lee Sin"): row(120000, .5, .1, .97),
            cid("Viego"): row(90000, .49, .06, .95), cid("Rammus"): row(20000, .54, .05, .95),
            cid("Trundle"): row(9000, .5, .01, .5)},
        2: {cid("Ahri"): row(90000, .51, .07, .97), cid("Yone"): row(60000, .5, .06, .6)},
        3: {cid("Jinx"): row(120000, .51, .12, .99), cid("Ashe"): row(70000, .5, .08, .8)},
        4: {cid("Thresh"): row(120000, .51, .1, .99), cid("Lulu"): row(80000, .51, .07, .99)},
    }


def fake_counters(champion_id, role):
    if champion_id == cid("Master Yi"):
        return {cid("Rammus"): [4000, 1700], cid("Lee Sin"): [9000, 4600], cid("Evelynn"): [5000, 2500]}
    if champion_id == cid("Bel'Veth"):
        return {cid("Rammus"): [3000, 1500], cid("Lee Sin"): [8000, 3700], cid("Evelynn"): [5000, 2700]}
    return {cid("Rammus"): [3000, 1500], cid("Lee Sin"): [8000, 4000]}


def use_fakes():
    sources.get_build, sources.opgg_meta, sources.opgg_counters = fake_build, fake_meta, fake_counters
    import builds
    builds.opgg_meta = fake_meta


def record(n, champ, win, role="jungle", foes=(), **extra):
    """Запись истории n-й игры (чем больше n, тем позже)."""
    ts = int((__import__("time").time() - 40 * 86400) * 1000) + n * 3600_000
    return {"id": n, "ts": ts, "win": win, "champ": champ, "role": role, "queue": 420, "sr": True, "mins": 30, "k": 5,
            "d": 5, "a": 5, "kp": 50, "cspm": 6.5, "share": 20, "vpm": 1.0, "pinks": 1, "gd10": 100, "gd15": 0, "early": 1,
            "deep": 0, "drag": 2, "edrag": 1, "tags": [], "items": [], "v": 2, "cid": NAMES[champ],
            "foes": list(foes), "allies": [], "objd": 0, "fdrag": 1, "dth": [], "side": 100, **extra}


def reset_history(recs=()):
    if os.path.exists(history.FILE):
        os.remove(history.FILE)
    history._mem.update(sig=None, data=[])
    history.save_many(list(recs))
