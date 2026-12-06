"""
Сборщик матчей для Meta Build.

Через официальный Riot API скачивает ранговые игры (Solo/Duo) высоких рангов с серверов
EUW и KR (параллельно — у каждого региона свой лимит запросов) и складывает в локальную
базу meta_build.db только то, что нужно для билдов: чемпионы и роли всех 10 игроков, руны,
порядок и время покупок, золото по минутам и победу.

Полные игры (с покупками) собираются только на чемпионах из CHAMPIONS в роли ONLY_ROLE.
Игроков, замеченных на них (обычно это мейнеры), сборщик проверяет в первую очередь
и берёт у них больше игр.

Запуск:  python meta_collector.py            — собирать, пока не закроешь окно
         python meta_collector.py --status   — сколько игр уже собрано

Ключ берётся из riot_key.txt рядом со скриптом. Тестовый ключ живёт 24 часа: когда он
истечёт, сборщик остановится и будет ждать, пока ты вставишь новый ключ в файл.
"""
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))
KEY_FILE = os.path.join(HERE, "riot_key.txt")
DB_FILE = os.path.join(HERE, "meta_build.db")

# Серверы: имя -> (платформа для списков игроков, регион для матчей). Префикс id игры = имя.
SERVERS = {
    "EUW1": ("https://euw1.api.riotgames.com", "https://europe.api.riotgames.com"),
    "KR": ("https://kr.api.riotgames.com", "https://asia.api.riotgames.com"),
}
QUEUE = 420                     # ранговые Solo/Duo
MIN_DURATION = 15 * 60          # ремейки и ранние сдачи искажают статистику
PLAYERS_REFRESH = 24 * 3600     # как часто обновлять список игроков с ladder
PLAYER_REFETCH = 6 * 3600       # не чаще, чем раз в 6 часов спрашивать матчи одного игрока
MATCHES_PER_PLAYER = 20         # у обычного игрока берём последние 20 игр за 2 недели…
MAIN_MATCHES = 100              # …а у замеченного на твоём чемпионе — до 100 игр за 4 недели
MAIN_DAYS = 28
SCOUT_POINTS = 30000     # разведка: столько очков мастерства на чемпионе…
SCOUT_DAYS = 7           # …и игра на нём не позже стольких дней назад = мейнер
QUEUE_LOW = 30                  # меньше игр в очереди — добираем id у следующих игроков
# Ранги, с которых собираем: 7 — Master+, 6 — Diamond.
LADDER = [(7, "challengerleagues"), (7, "grandmasterleagues"), (7, "masterleagues")]
DIAMOND_DIVISIONS = ["I", "II", "III", "IV"]
ROLES = {"TOP": 0, "JUNGLE": 1, "MIDDLE": 2, "BOTTOM": 3, "UTILITY": 4}
HISTORY_FILE = os.path.join(HERE, "meta_build_history.json")
# Собираем полные игры только на этих чемпионах (имена как в игре, на английском).
# Если список пустой — берём TOP_CHAMPS самых частых лесников из твоей истории.
CHAMPIONS = ["Bel'Veth"]
TOP_CHAMPS = 10
ONLY_ROLE = 1                   # и только в лесу (0 top, 1 jungle, 2 mid, 3 adc, 4 support)
EXCLUDE = {"Fiora"}             # эти чемпионы не собираются, даже если ты на них часто играешь
HIST_ROLES = {"top": 0, "jungle": 1, "mid": 2, "adc": 3, "support": 4}
DDRAGON = "https://ddragon.leagueoflegends.com"
CHAMP_NAMES = {}
_log_lock = threading.Lock()


def log(msg, server=None):
    with _log_lock:
        print(time.strftime("[%H:%M:%S] ") + (f"[{server}] " if server else "") + msg, flush=True)


# ---------------------------------------------------------------- ключ и запросы

def read_key():
    try:
        for line in open(KEY_FILE, encoding="utf-8-sig"):
            line = line.strip()
            if line and not line.startswith("#") and line != "RGAPI-...":
                return line
    except OSError:
        pass
    return None


class KeyRejected(Exception):
    pass


class RateLimiter:
    """Следит за лимитами Riot отдельно для каждого хоста (у каждого региона свой лимит)."""

    def __init__(self):
        self.limits = {}   # host -> [(count, seconds)]
        self.calls = {}    # host -> deque времени запросов
        self.lock = threading.Lock()

    def wait(self, host):
        while True:
            with self.lock:
                limits = self.limits.get(host) or [(20, 1), (100, 120)]
                calls = self.calls.setdefault(host, deque())
                now = time.time()
                longest = max(s for _, s in limits)
                while calls and calls[0] < now - longest:
                    calls.popleft()
                pause = 0
                for count, sec in limits:
                    count = max(1, int(count * 0.95))  # небольшой запас
                    recent = [t for t in calls if t > now - sec]
                    if len(recent) >= count:
                        pause = max(pause, recent[-count] + sec - now)
                if pause <= 0:
                    calls.append(now)
                    return
            time.sleep(min(pause + 0.05, 30))

    def update(self, host, headers):
        raw = headers.get("X-App-Rate-Limit")
        if raw:
            try:
                with self.lock:
                    self.limits[host] = [tuple(int(x) for x in part.split(":")) for part in raw.split(",")]
            except ValueError:
                pass


class Riot:
    def __init__(self):
        self.key = read_key()
        self.rl = RateLimiter()
        self.key_lock = threading.Lock()

    def get(self, base, path, params=None, server=None):
        url = base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        for attempt in range(6):
            self.rl.wait(base)
            key = self.key
            req = urllib.request.Request(url, headers={"X-Riot-Token": key or "",
                                                       "User-Agent": "MetaBuild-collector/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    self.rl.update(base, r.headers)
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                self.rl.update(base, e.headers)
                if e.code in (401, 403):
                    raise KeyRejected(key)
                if e.code == 404:
                    return None
                if e.code == 429:
                    wait = int(e.headers.get("Retry-After") or 10)
                    log(f"  лимит Riot, пауза {wait} с", server)
                    time.sleep(wait + 1)
                    continue
                if e.code >= 500:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                log(f"  сеть: {e}, повтор", server)
                time.sleep(10 * (attempt + 1))
        return None

    def wait_new_key(self, bad_key):
        """Ждёт, пока в riot_key.txt появится другой ключ (одно сообщение на оба сервера)."""
        with self.key_lock:
            if self.key != bad_key:   # другой поток уже дождался нового ключа
                return
            log("Ключ Riot не принят (тестовый ключ живёт 24 часа). Возьми новый на "
                "developer.riotgames.com и вставь в riot_key.txt — сборщик продолжит сам.")
            while True:
                time.sleep(15)
                new = read_key()
                if new and new != bad_key:
                    self.key = new
                    log("Новый ключ найден, продолжаю (новому ключу нужна ~1 минута, чтобы заработать).")
                    time.sleep(60)
                    return


# ---------------------------------------------------------------- твои чемпионы

def my_targets():
    """({championId: {роль}}, [(имя, игр в истории, [роль])]) или None.
    Чемпионы — из CHAMPIONS, а если он пустой — самые частые лесники из meta_build_history.json."""
    counts = {}
    try:
        for rec in json.load(open(HISTORY_FILE, encoding="utf-8")):
            name = rec.get("champ")
            if name and name not in EXCLUDE and HIST_ROLES.get(rec.get("role")) == ONLY_ROLE:
                counts[name] = counts.get(name, 0) + 1
    except (OSError, ValueError):
        pass
    top = list(CHAMPIONS) if CHAMPIONS else sorted(counts, key=lambda n: -counts[n])[:TOP_CHAMPS]
    if not top:
        return None
    try:
        with urllib.request.urlopen(DDRAGON + "/api/versions.json", timeout=20) as r:
            ver = json.loads(r.read())[0]
        with urllib.request.urlopen(f"{DDRAGON}/cdn/{ver}/data/en_US/champion.json", timeout=20) as r:
            champs = json.loads(r.read())["data"]
    except Exception as e:
        log(f"Не удалось загрузить список чемпионов ({e}) — собираю игры всех лесников")
        return None
    by_name = {c["name"]: int(c["key"]) for c in champs.values()}
    CHAMP_NAMES.update({v: k for k, v in by_name.items()})
    missing = [n for n in top if n not in by_name]
    if missing:
        log(f"Не нашёл чемпионов: {', '.join(missing)} — проверь написание в CHAMPIONS")
    top = [n for n in top if n in by_name]
    return {by_name[n]: {ONLY_ROLE} for n in top}, [(n, counts.get(n, 0), [ONLY_ROLE]) for n in top]


def is_target(targets, champ, role):
    if role != ONLY_ROLE:
        return False
    if targets is None:
        return True
    return champ in targets


# ---------------------------------------------------------------- база

SCHEMA = """
CREATE TABLE IF NOT EXISTS matches (
    id TEXT PRIMARY KEY, patch TEXT, duration INTEGER, created INTEGER, tier INTEGER);
CREATE TABLE IF NOT EXISTS parts (
    match TEXT, pid INTEGER, team INTEGER, champ INTEGER, role INTEGER, win INTEGER,
    runes TEXT, items TEXT, buys TEXT, gold TEXT,
    phys INTEGER, magic INTEGER, true_dmg INTEGER, heal INTEGER, cc INTEGER, mitig INTEGER, taken INTEGER,
    PRIMARY KEY (match, pid));
CREATE INDEX IF NOT EXISTS parts_champ ON parts (champ, role);
CREATE TABLE IF NOT EXISTS players (
    puuid TEXT PRIMARY KEY, tier INTEGER, seen INTEGER, fetched INTEGER DEFAULT 0, hits INTEGER DEFAULT 0,
    server TEXT DEFAULT 'EUW1');
CREATE TABLE IF NOT EXISTS todo (
    id TEXT PRIMARY KEY, tier INTEGER, added INTEGER);
CREATE TABLE IF NOT EXISTS skipped (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


def open_db():
    db = sqlite3.connect(DB_FILE, timeout=60)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    cols = {r[1] for r in db.execute("PRAGMA table_info(players)")}
    if "hits" not in cols:
        db.execute("ALTER TABLE players ADD COLUMN hits INTEGER DEFAULT 0")
    if "server" not in cols:
        db.execute("ALTER TABLE players ADD COLUMN server TEXT DEFAULT 'EUW1'")
    if "scouted" not in cols:
        db.execute("ALTER TABLE players ADD COLUMN scouted INTEGER DEFAULT 0")
    db.execute("CREATE INDEX IF NOT EXISTS players_pick ON players (server, fetched)")
    db.execute("CREATE INDEX IF NOT EXISTS players_scout ON players (server, scouted)")
    db.commit()
    return db


def meta_get(db, k, default=None):
    row = db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return row[0] if row else default


def meta_set(db, k, v):
    db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (k, str(v)))


def _key(server, k):
    return k if server == "EUW1" else f"{server}:{k}"   # у EUW старые ключи без префикса


# ---------------------------------------------------------------- игроки

def _save_players(db, found, now, server):
    for puuid, tier in found:
        db.execute("INSERT INTO players (puuid, tier, seen, server) VALUES (?, ?, ?, ?) "
                   "ON CONFLICT(puuid) DO UPDATE SET tier=excluded.tier, seen=excluded.seen",
                   (puuid, tier, now, server))
    db.commit()


def refresh_players(api, db, server):
    """Master+ берём целиком раз в сутки; Diamond — по 2 страницы за круг, чтобы сразу качать игры."""
    platform = SERVERS[server][0]
    now = int(time.time())
    if now - int(meta_get(db, _key(server, "players_at"), 0)) >= PLAYERS_REFRESH:
        log("Обновляю список игроков Master+…", server)
        found = []
        for tier, path in LADDER:
            data = api.get(platform, f"/lol/league/v4/{path}/by-queue/RANKED_SOLO_5x5", server=server)
            found += [(e["puuid"], tier) for e in (data or {}).get("entries", []) if e.get("puuid")]
        _save_players(db, found, now, server)
        meta_set(db, _key(server, "players_at"), now)
        meta_set(db, _key(server, "diamond_cursor"), "0:1")   # дальше по кругу обновляем Diamond
        db.commit()
        log(f"  игроков Master+: {len(found)}", server)
    cursor = meta_get(db, _key(server, "diamond_cursor"), "0:1")
    if cursor == "done":
        return
    div, page = (int(x) for x in cursor.split(":"))
    for _ in range(2):
        data = api.get(platform, f"/lol/league/v4/entries/RANKED_SOLO_5x5/DIAMOND/{DIAMOND_DIVISIONS[div]}",
                       {"page": page}, server=server)
        if data:
            _save_players(db, [(e["puuid"], 6) for e in data if e.get("puuid")], now, server)
            page += 1
        else:
            div, page = div + 1, 1
        if div >= len(DIAMOND_DIVISIONS):
            meta_set(db, _key(server, "diamond_cursor"), "done")
            db.commit()
            n = db.execute("SELECT COUNT(*) FROM players WHERE tier=6 AND server=?", (server,)).fetchone()[0]
            log(f"  игроков Diamond: {n}", server)
            return
    meta_set(db, _key(server, "diamond_cursor"), f"{div}:{page}")
    db.commit()


def fill_todo(api, db, server):
    """Берёт id свежих игр у игроков, которых давно не спрашивали: сначала тех, кого видели
    на твоих чемпионах (у них — больше игр), потом Master+, потом Diamond."""
    region = SERVERS[server][1]
    now = int(time.time())
    # «Подтверждённый» мейнер — его реально видели на твоём чемпионе (hits от игр).
    # Найденный только разведкой (hits=1, scouted>0) сначала проверяется короткой выборкой:
    # если в ней будет игра на твоём чемпионе, hits вырастет и он станет подтверждённым.
    rows = db.execute("SELECT puuid, tier, hits, scouted FROM players WHERE server = ? AND fetched < ? "
                      "AND seen >= ? ORDER BY (hits >= 2 OR (hits > 0 AND scouted = 0)) DESC, hits > 0 DESC, "
                      "tier DESC, hits DESC, fetched LIMIT 10",
                      (server, now - PLAYER_REFETCH, now - 3 * PLAYERS_REFRESH)).fetchall()
    added = 0
    got = []   # сначала все запросы к Riot, потом одна короткая запись: пока поток пишет,
    for puuid, tier, hits, scouted in rows:   # другие потоки ждут, поэтому сеть внутри записи держать нельзя
        confirmed = hits >= 2 or (hits > 0 and not scouted)
        count, days = (MAIN_MATCHES, MAIN_DAYS) if confirmed else (MATCHES_PER_PLAYER, 14)
        got.append((puuid, tier, api.get(region, f"/lol/match/v5/matches/by-puuid/{puuid}/ids",
                                         {"queue": QUEUE, "type": "ranked", "start": 0, "count": count,
                                          "startTime": now - days * 86400}, server=server) or []))
    for puuid, tier, ids in got:
        db.execute("UPDATE players SET fetched=? WHERE puuid=?", (now, puuid))
        for mid in ids:
            if db.execute("SELECT 1 FROM matches WHERE id=? UNION SELECT 1 FROM skipped WHERE id=? "
                          "UNION SELECT 1 FROM todo WHERE id=?", (mid, mid, mid)).fetchone():
                continue
            db.execute("INSERT INTO todo VALUES (?, ?, ?)", (mid, tier, now))
            added += 1
    db.commit()
    return len(rows), added


# ---------------------------------------------------------------- разбор игры

def wanted(m, targets):
    """Подходит ли игра и есть ли в ней твой чемпион в твоей роли: (годится, [puuid игроков на нём])."""
    info = m["info"]
    parts = info.get("participants") or []
    if (info.get("queueId") != QUEUE or info.get("gameDuration", 0) < MIN_DURATION or len(parts) != 10
            or any(p.get("teamPosition") not in ROLES for p in parts)):
        return False, []
    return True, [p["puuid"] for p in parts
                  if p.get("puuid") and is_target(targets, p["championId"], ROLES[p["teamPosition"]])]


def parse_match(m, tl):
    """Возвращает (строка matches, [строки parts]) или None, если игра не подходит.
    Без таймлайна (tl=None) — «лёгкая» игра: без покупок и золота, только для профилей чемпионов."""
    info = m["info"]
    if info.get("queueId") != QUEUE or info.get("gameDuration", 0) < MIN_DURATION:
        return None
    parts = info["participants"]
    if len(parts) != 10 or any(p.get("teamPosition") not in ROLES for p in parts):
        return None
    patch = ".".join(info["gameVersion"].split(".")[:2])

    buys = {p["participantId"]: [] for p in parts}
    gold = {p["participantId"]: [] for p in parts}
    for fr in (tl["info"]["frames"] if tl else []):
        for pid, pf in fr.get("participantFrames", {}).items():
            if int(pid) in gold:
                gold[int(pid)].append(pf.get("totalGold", 0))
        for e in fr.get("events", []):
            pid = e.get("participantId")
            if pid not in buys:
                continue
            if e["type"] == "ITEM_PURCHASED":
                buys[pid].append([e["itemId"], e["timestamp"] // 1000])
            elif e["type"] == "ITEM_UNDO" and e.get("beforeId") and not e.get("afterId"):
                # отмена покупки: убираем последнюю покупку этого предмета
                for k in range(len(buys[pid]) - 1, -1, -1):
                    if buys[pid][k][0] == e["beforeId"]:
                        del buys[pid][k]
                        break

    rows = []
    for p in parts:
        perks = p.get("perks") or {}
        styles = perks.get("styles") or []
        prim = next((s for s in styles if s.get("description") == "primaryStyle"), styles[0] if styles else {})
        sub = next((s for s in styles if s.get("description") == "subStyle"), styles[1] if len(styles) > 1 else {})
        sp = perks.get("statPerks") or {}
        runes = ([prim.get("style"), sub.get("style")]
                 + [s.get("perk") for s in prim.get("selections", [])]
                 + [s.get("perk") for s in sub.get("selections", [])]
                 + [sp.get("offense"), sp.get("flex"), sp.get("defense")])
        items = [p.get(f"item{i}", 0) for i in range(6)]
        pid = p["participantId"]
        rows.append((m["metadata"]["matchId"], pid, p["teamId"], p["championId"], ROLES[p["teamPosition"]],
                     int(bool(p["win"])), json.dumps(runes, separators=(",", ":")),
                     json.dumps([i for i in items if i], separators=(",", ":")),
                     json.dumps(buys[pid], separators=(",", ":")) if tl else None,
                     json.dumps(gold[pid], separators=(",", ":")) if tl else None,
                     # профиль чемпиона: какой урон наносит, сколько лечит, контролирует и танкует
                     p.get("physicalDamageDealtToChampions", 0), p.get("magicDamageDealtToChampions", 0),
                     p.get("trueDamageDealtToChampions", 0),
                     p.get("totalHeal", 0) + p.get("totalHealsOnTeammates", 0),
                     p.get("timeCCingOthers", 0), p.get("damageSelfMitigated", 0), p.get("totalDamageTaken", 0)))
    return (m["metadata"]["matchId"], patch, info["gameDuration"], info["gameCreation"] // 1000), rows


def process_todo(api, db, targets, server, limit=20):
    """Качает игры этого сервера из очереди. Таймлайн (второй запрос) — только если в игре твой
    чемпион в твоей роли; остальные игры сохраняются «лёгкими» для профилей чемпионов."""
    region = SERVERS[server][1]
    rows = db.execute("SELECT id, tier FROM todo WHERE substr(id, 1, ?) = ? ORDER BY tier DESC, added LIMIT ?",
                      (len(server) + 1, server + "_", limit)).fetchall()
    full = light = 0
    now = int(time.time())
    for mid, tier in rows:
        m = api.get(region, f"/lol/match/v5/matches/{mid}", server=server)
        ok, mains = wanted(m, targets) if m else (False, [])
        tl = api.get(region, f"/lol/match/v5/matches/{mid}/timeline", server=server) if ok and mains else None
        parsed = parse_match(m, tl) if ok and (tl or not mains) else None
        if parsed:
            match_row, part_rows = parsed
            db.execute("INSERT OR IGNORE INTO matches VALUES (?, ?, ?, ?, ?)", match_row + (tier,))
            db.executemany("INSERT OR IGNORE INTO parts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", part_rows)
            if tl:
                full += 1
                # этих игроков спрашиваем в первую очередь: они играют на твоих чемпионах
                for puuid in mains:
                    db.execute("INSERT INTO players (puuid, tier, seen, hits, server) VALUES (?, ?, ?, 1, ?) "
                               "ON CONFLICT(puuid) DO UPDATE SET hits = hits + 1, seen = excluded.seen",
                               (puuid, tier, now, server))
            else:
                light += 1
        else:
            db.execute("INSERT OR IGNORE INTO skipped VALUES (?)", (mid,))
        db.execute("DELETE FROM todo WHERE id=?", (mid,))
        db.commit()
    return full, light


def todo_count(db, server):
    return db.execute("SELECT COUNT(*) FROM todo WHERE substr(id, 1, ?) = ?",
                      (len(server) + 1, server + "_")).fetchone()[0]


# ---------------------------------------------------------------- запуск

def target_counts(db, targets):
    """{(чемпион, сервер): полных игр} на твоих чемпионах в твоей роли."""
    out = {}
    for champ, role, srv, cnt in db.execute(
            "SELECT champ, role, substr(match, 1, instr(match, '_') - 1), COUNT(*) FROM parts "
            "WHERE buys IS NOT NULL GROUP BY 1, 2, 3"):
        if targets is not None and is_target(targets, champ, role):
            out[(champ, srv)] = out.get((champ, srv), 0) + cnt
    return out


def status(db, targets=None):
    total = db.execute("SELECT COUNT(*) FROM matches").fetchone()[0]
    by_srv = dict(db.execute("SELECT substr(id, 1, instr(id, '_') - 1), COUNT(*) FROM matches GROUP BY 1"))
    log(f"Собрано игр: {total} (" + ", ".join(f"{s}: {by_srv.get(s, 0)}" for s in SERVERS) + ")")
    if targets:
        cnt = target_counts(db, targets)
        for c in targets:
            per = {s: cnt.get((c, s), 0) for s in SERVERS}
            log(f"  {CHAMP_NAMES.get(c, c)} в лесу: {sum(per.values())} полных игр ("
                + ", ".join(f"{s}: {n}" for s, n in per.items()) + ")")
    for patch, n in db.execute("SELECT patch, COUNT(*) FROM matches GROUP BY patch "
                               "ORDER BY MAX(created) DESC LIMIT 3"):
        log(f"  патч {patch}: {n}")
    log(f"  в очереди: " + ", ".join(f"{s} {todo_count(db, s)}" for s in SERVERS)
        + f"; размер базы: {os.path.getsize(DB_FILE) / 1e6:.1f} МБ")


def scout(api, server, state):
    """Ищет мейнеров твоих чемпионов по очкам мастерства. Запросы идут на сервер платформы
    (euw1 / kr), у которого свой лимит, — сбор игр (europe / asia) от этого не замедляется.
    Кто играл на чемпионе за последние SCOUT_DAYS дней и набрал SCOUT_POINTS очков,
    становится «мейнером»: у него берётся до MAIN_MATCHES игр в первую очередь."""
    db = open_db()
    base = SERVERS[server][0]
    checked = found = 0
    while not state["stop"]:
        try:
            targets = state["targets"]
            if not targets:
                time.sleep(600)
                continue
            rows = db.execute("SELECT puuid FROM players WHERE server=? AND scouted=0 AND hits=0 "
                              "ORDER BY tier DESC LIMIT 20", (server,)).fetchall()
            db.commit()
            if not rows:
                time.sleep(1800)
                continue
            now = time.time()
            res = []
            for (puuid,) in rows:
                main = False
                for cid in targets:
                    m = api.get(base, f"/lol/champion-mastery/v4/champion-masteries/by-puuid/{puuid}"
                                      f"/by-champion/{cid}", server=server)
                    if m and m.get("championPoints", 0) >= SCOUT_POINTS and                             now * 1000 - m.get("lastPlayTime", 0) < SCOUT_DAYS * 86400 * 1000:
                        main = True
                        break
                res.append((int(now), 1 if main else 0, puuid))
                checked += 1
                found += main
            # запись — одним коротким куском, уже после всех запросов к Riot
            db.executemany("UPDATE players SET scouted=?, hits=MAX(hits, ?) WHERE puuid=?", res)
            db.commit()
            if checked % 500 < len(rows):
                log(f"разведка: проверено {checked} игроков, найдено мейнеров {found}", server)
        except KeyRejected as e:
            _rollback(db)
            api.wait_new_key(e.args[0])
        except Exception as e:
            _rollback(db)
            log(f"Ошибка разведки: {e!r}, продолжаю через минуту", server)
            time.sleep(60)


def worker(api, server, state):
    """Сбор с одного сервера (у каждого сервера свой поток и свой лимит запросов)."""
    db = open_db()
    done, t0 = 0, time.time()
    while not state["stop"]:
        try:
            targets = state["targets"]
            refresh_players(api, db, server)
            if todo_count(db, server) < QUEUE_LOW:
                asked, added = fill_todo(api, db, server)
                if not asked and not added:
                    log("Все игроки недавно проверены, жду новые игры…", server)
                    time.sleep(600)
                    continue
            full, light = process_todo(api, db, targets, server)
            done += full
            if full or light:
                rate = done / max(1, time.time() - t0) * 3600
                total = sum(target_counts(db, targets).values()) if targets else 0
                log(f"+{full} игр с твоими чемпионами (+{light} без них), всего на твоих: {total} "
                    f"(~{rate:.0f} в час с этого сервера)", server)
        except KeyRejected as e:
            _rollback(db)
            api.wait_new_key(e.args[0])
        except Exception as e:
            # Незавершённую транзакцию обязательно откатываем: иначе соединение держит старый
            # снимок базы и каждая следующая запись снова получает «database is locked».
            _rollback(db)
            log(f"Ошибка: {e!r}, продолжаю через минуту", server)
            time.sleep(60)


def _rollback(db):
    try:
        db.rollback()
    except sqlite3.Error:
        pass


def main():
    db = open_db()
    if "--status" in sys.argv:
        res = my_targets()
        status(db, res[0] if res else None)
        return
    api = Riot()
    if not api.key:
        log(f"Нет ключа Riot API. Вставь его в {KEY_FILE}")
        api.wait_new_key(None)
    log("Сборщик матчей Meta Build (" + ", ".join(SERVERS) + "). Закрой окно, чтобы остановить "
        "(собранное сохраняется).")
    state = {"targets": None, "stop": False}
    res = my_targets()
    if res:
        state["targets"], shown = res
        log("Собираю полные игры в лесу на: " + ", ".join(n for n, _, _ in shown))
    else:
        log("Чемпионы не заданы — собираю игры всех лесников")
    status(db, state["targets"])
    threads = [threading.Thread(target=f, args=(api, s, state), daemon=True)
               for s in SERVERS for f in (worker, scout)]
    for t in threads:
        t.start()
    try:
        while True:
            time.sleep(6 * 3600)   # список чемпионов из истории может поменяться
            res = my_targets()
            if res:
                state["targets"] = res[0]
    except KeyboardInterrupt:
        state["stop"] = True
        log("Остановлено.")


if __name__ == "__main__":
    main()
