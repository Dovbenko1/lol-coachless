"""
Meta Build — помощник для League of Legends.

Следит за клиентом игры и помогает на каждом этапе:
  выбор чемпиона — кого взять и забанить (по твоей истории и статистике матчапов), руны, набор
                   предметов под состав команд, порядок прокачки, проверка заклинаний;
  игра           — молчит и не мешает, только запоминает, когда собраны предметы;
  после игры     — разбор матча, LP, стоп-правило, цель на следующую игру и отчёт за всё время.

Данные: coachless.gg (билды), OP.GG (матчапы и мета), Riot Data Dragon, локальный API клиента.
Игровой процесс программа не меняет и читает только то, что Riot официально отдаёт приложениям.

Запуск:  python coachless_import.py            (или двойной клик по start.bat)
         python coachless_import.py --console  без окна поверх клиента
         python coachless_import.py --report   отчёт по всем играм (откроется в браузере)
         python coachless_import.py --draft [роль]   твой пул и лучшие баны
         python coachless_import.py --last [N] | --stats [N] | --plan
         python coachless_import.py --check    проверить, что всё работает
         python coachless_import.py --voice    послушать голос (по умолчанию он выключен)
         python coachless_import.py --test <championId> [position] [enemyId,…] [allyId,…]
"""
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import builds
import client
import history
import review
import settings
import sources
from lcu import LCU, ClientClosed, actions
from sources import ROLE_NAMES, ROLES, TIER_NAMES, champ_name, ddragon
from util import log, log_error, mmss, out
from voice import Voice

try:
    import climb          # LP после игр, стоп-правило и прогресс по дням
except ImportError:
    climb = None

RETRY_AFTER = 6           # секунд до повтора, если билд не загрузился
IDLE_POLL, SELECT_POLL, GAME_POLL = 1.5, 0.8, 1.5   # как часто смотрим на клиент и игру
QUIET_POLL = 5            # на игру, если голос выключен: нужно лишь время покупки предметов
GAME_PHASE_EVERY = 6      # во время игры клиент почти не трогаем
RESULT_WAIT = 240         # сколько ждать статистику матча после игры
RESULT_POLL = 3           # как часто спрашивать, готова ли она
LIST_AFTER = 45           # через сколько искать матч ещё и в общем списке (он обновляется с задержкой)
RESULT_FRESH = 40 * 60    # игра, законченная раньше, — уже не «только что сыгранная»
HISTORY_TRIES, HISTORY_RETRY = 6, 600   # если клиент отдал не весь список матчей, спросим ещё
IN_GAME = ("InProgress", "GameStart", "Reconnect")


def join_names(ids, sep=", "):
    items = ddragon()["items"]
    return sep.join(items.get(i, {}).get("name", str(i)) for i in ids)


# ---------------------------------------------------------------- билд

class Builder:
    """Собирает билд под чемпиона, роль и состав команд и записывает его в клиент."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.cache = {}        # (чемпион, роль) -> (билд, реальная роль)
        self.retry_at = {}
        self.last_sig = None   # что уже применено: повторно не пишем, если билд не изменился
        self.preloaded = set()
        self.runes_sig = None  # какие руны уже записаны: если они те же, твои ручные правки не трогаем
        self.limit_note = None
        self.mode = "sr"       # "sr" — Ущелье, "aram", None — режим, где руны и билды не нужны
        self.pool = ThreadPoolExecutor(3, thread_name_prefix="build")

    def new_select(self):
        self.cache.clear()
        self.retry_at.clear()
        self.last_sig = self.runes_sig = None

    def load(self, champion_id, role, quiet=False):
        """(билд, роль) с coachless.gg, при сбое — с OP.GG, или None, если не загрузился."""
        key = (champion_id, role)
        if key in self.cache:
            return self.cache[key]
        if time.time() < self.retry_at.get(key, 0):
            return None
        say = (lambda m: None) if quiet else log
        got = None
        try:
            got = (sources.opgg_build(champion_id, role, "aram") if self.mode == "aram"
                   else sources.get_build(champion_id, role))
        except sources.CoachlessLimited as e:
            if self.limit_note != e.until:
                self.limit_note = e.until
                say(f"  coachless.gg исчерпал дневной лимит запросов (до "
                    f"{time.strftime('%d.%m %H:%M', time.localtime(e.until))}). Пока беру билд с OP.GG.")
        except Exception as e:
            say(f"  ! {'OP.GG' if self.mode == 'aram' else 'coachless.gg'} не ответил ({e})")
        if (not got or not got[0]) and self.mode != "aram":
            try:
                got = sources.opgg_build(champion_id, role)
            except Exception as e:
                say(f"  ! OP.GG тоже не ответил ({e}). Повторю через несколько секунд.")
                got = None
        if not got:
            self.retry_at[key] = time.time() + RETRY_AFTER
            return None
        self.cache[key] = got
        return got

    def preload(self, champion_id, position):
        """Чемпион пока только в планах: заранее качаем его билд, чтобы при выборе всё появилось сразу."""
        role = ROLES.get(position, 5)
        if self.mode != "sr" or (champion_id, role) in self.preloaded:
            return
        self.preloaded.add((champion_id, role))

        def job():
            try:
                sources.get_build(champion_id, role)
                sources.skills_and_spells(champion_id, role)
            except Exception:
                pass   # не вышло — загрузится при выборе
        self.pool.submit(job)

    def gather(self, champion_id, role, enemies=(), allies=(), quiet=False):
        """Всё о билде: угрозы, оппонент, план сборки, руны, прокачка. None — данных нет."""
        aram = self.mode == "aram"
        role = 2 if aram else role
        skills_job = self.pool.submit(sources.skills_and_spells, champion_id, role, "aram" if aram else "ranked")
        got = self.load(champion_id, role, quiet)
        if not got or not got[0]:
            return None
        build, real_role = got
        dd = ddragon()
        me = dd["champs"].get(champion_id) or {}
        r = {"cid": champion_id, "name": me.get("name", str(champion_id)), "build": build, "role": real_role,
             "threats": [], "names": [], "notes": [], "class": "ad", "lane": None, "emagic": 0.5}
        try:
            r["class"] = builds.build_class(build, me)
            r["threats"], r["names"], r["notes"] = builds.analyze_enemies(enemies, allies, r["class"])
            foes = [dd["champs"][e] for e in enemies if e in dd["champs"]]
            r["emagic"] = builds.magic_share(foes) if foes else 0.5
            opp = None if aram else builds.lane_opponent(enemies, real_role)
            if opp:
                data = sources.opgg_matchup(champion_id, opp, real_role)
                r["lane"] = {
                    "id": opp, "name": dd["champs"][opp]["name"],
                    "early": (builds.lane_items(opp, champion_id, r["class"], real_role)
                              if real_role in (0, 2, 3) else []),
                    "mu": builds.matchup_plan(data, build, opp)}
        except Exception as e:
            log_error("анализ команд", e)
            if not quiet:
                log(f"  ! Не удалось проанализировать команды: {e}")
        plan = builds.plan_build(build, r["threats"], r["class"], r["lane"], r["emagic"])
        r["runes"] = build
        mu = (r["lane"] or {}).get("mu")
        if mu and not mu["few"] and mu["runes"]:
            r["runes"] = {**build, "runes": mu["runes"]}
        r["local"] = loc = None if aram else builds.local_plan(champion_id, real_role, enemies, r["lane"])
        if loc and not loc.get("few"):
            plan = builds.merge_local(plan, loc)
            if plan.get("local") and loc.get("runes"):
                r["runes"] = {**build, "runes": loc["runes"]}
        try:
            r["skills"] = skills_job.result(timeout=8) if real_role == role else \
                sources.skills_and_spells(champion_id, real_role)
        except Exception:
            r["skills"] = {}
        plan["skills"] = r["skills"]
        r["plan"] = plan
        return r

    # ---- вывод в окно

    def describe(self, r, first_time):
        dd = ddragon()
        plan, lane, build = r["plan"], r["lane"], r["build"]
        if r["names"]:
            found = ", ".join(builds.THREAT_RU[t] for t in r["threats"]) or "ничего особенного"
            log(f"  Враги: {', '.join(r['names'])} → {found}")
            for n in r["notes"]:
                log(f"  {n}")
        if lane:
            mu, who = lane["mu"], "Вражеский лесник" if r["role"] == 1 else "Оппонент по линии"
            if not mu:
                log(f"  {who}: {lane['name']} (OP.GG без данных)")
            elif mu["few"]:
                log(f"  {who}: {lane['name']} — на OP.GG мало игр по этой паре ({mu['games']}), "
                    f"оставляю общий билд")
            else:
                log(f"  {who}: {lane['name']} — OP.GG, {mu['games']} игр, "
                    f"винрейт в паре {100 * mu['winrate']:.0f}%")
                if mu["items"]:
                    log("    против него берут чаще обычного: " + ", ".join(
                        f"{join_names([i])} ({100 * mu['lifts'][i][0]:.0f}% игр, в {mu['lifts'][i][1]:.1f} раза чаще)"
                        for i in mu["items"]))
                boots = mu["boots"] if not builds.preferred_boots(r["threats"]) else None  # ботинки под всю команду важнее
                extra = [f"{t}: {join_names([i])}" for t, i in (("ботинки", boots), ("старт", mu["starter"])) if i]
                if extra:
                    log("    " + ", ".join(extra))
                if mu["runes"]:
                    k, old, wr_new, wr_old, n = mu["runes"]["_info"]
                    log(f"    руны под матчап: {dd['runes'].get(k, k)} вместо {dd['runes'].get(old, old)} "
                        f"({100 * wr_new:.1f}% против {100 * wr_old:.1f}% побед, {n} игр)")
                if mu["tip"]:
                    log(f"    совет OP.GG: {mu['tip']}")
            if lane["early"] and not (mu and not mu["few"] and mu["items"]):
                log(f"    ранние компоненты: {join_names(lane['early'])}")
        loc = r["local"]
        if loc and loc.get("few"):
            if first_time:
                log(f"  Своя база: {loc['games']} игр на {r['name']} в этой роли — мало, беру общий билд")
        elif loc and plan.get("local"):
            log(f"  Своя база: {loc['games']} игр на {r['name']}, похожих на этот состав ≈ {loc['eff']:.0f}")
            for i in plan["core"]:
                if i in loc["why"]:
                    est, n = loc["why"][i]
                    log(f"    {join_names([i])}: {100 * est:+.1f}% к победе (≈{n:.0f} похожих игр)")
            if loc.get("runes"):
                log(f"    руны из своей базы (как на KR): {dd['runes'].get(loc['runes']['selectedRunes'][0], '?')} "
                    f"({100 * loc['runes']['_info'][0]:+.1f}% к победе)")
        for n, old, new, w_old, w_new in plan["changes"]:
            log(f"  {n}-й предмет: {join_names([new])} вместо популярного {join_names([old])} "
                f"(влияние на победу {w_new:+.2f} против {w_old:+.2f})")
        log(f"  Сборка: {join_names(plan['core'], ' → ')}" +
            (f"  | дальше: {join_names(plan['next'][:3], ' / ')}" if plan["next"] else ""))
        if plan["situational"]:
            log(f"  Ситуативно: {join_names(plan['situational'])}")
        for key, label in (("ahead", "Если впереди"), ("behind", "Если отстаёшь")):
            if plan.get(key):
                log(f"  {label}: {join_names(plan[key], ' / ')}")
        if first_time:
            sk = r["skills"]
            if sk.get("max"):
                log(f"  Прокачка: {' > '.join(sk['max'])}" +
                    (f", первые уровни {'-'.join(sk['order'])}" if sk.get("order") else ""))
            if plan["dropped"]:
                log(f"  Не советую (часто проигрывают): {join_names(plan['dropped'])}")
            if plan["experimental"]:
                log(f"  Эксперимент: {join_names(plan['experimental'])}")
            mine = review.personal_items(r["name"])
            if mine:
                log("  " + mine)

    def apply(self, lcu, champion_id, position, enemies=(), allies=(), spells=None):
        """Билд в клиент: руны, предметы, заклинания. Возвращает собранные данные, False — нужен повтор,
        None — ничего не изменилось."""
        role = 2 if self.mode == "aram" else ROLES.get(position, 5)
        first_time = (champion_id, role) not in self.cache
        if first_time and time.time() >= self.retry_at.get((champion_id, role), 0):
            log(f"Выбран {champ_name(champion_id)} ({'ARAM' if self.mode == 'aram' else position or 'роль не назначена'}) — загружаю билд…")
        r = self.gather(champion_id, role, enemies, allies)
        if not r:
            if (champion_id, role) in self.cache:
                if first_time:
                    log("  ! Для этого чемпиона нет билда")
                return None
            return False
        sig = (champion_id, r["role"], tuple(r["plan"]["core"]), tuple(r["plan"]["next"]),
               tuple(r["plan"]["situational"]), tuple(r["threats"]), (r["lane"] or {}).get("id"),
               tuple(r["runes"]["runes"]["selectedRunes"]))
        if sig == self.last_sig:
            return None   # пики изменились, но на билд это не влияет — молчим
        if not first_time:
            log("Изменился состав команд — обновляю билд…")
        try:
            self.describe(r, first_time)
        except Exception as e:   # вывод не должен мешать записи билда
            log_error("описание билда", e)
        runes_sig = (champion_id, tuple(r["runes"]["runes"]["selectedRunes"]), "cc" in r["threats"])
        ok_runes = runes_sig == self.runes_sig or client.apply_runes(lcu, r["runes"], r["name"], r["threats"])
        self.runes_sig = runes_sig if ok_runes else None
        ok_items = client.apply_item_set(lcu, r["build"], champion_id, r["name"], r["role"], r["threats"], r["class"],
                                         r["lane"], r["emagic"], r["plan"], self.cfg["fix_foreign_sets"])
        r["spells_fixed"] = None
        if spells and self.mode == "sr" and self.cfg["auto_spells"] == "fix":
            r["spells_fixed"] = client.fix_spells(lcu, spells, ROLES.get(position), r["skills"].get("spells") or ())
            if r["spells_fixed"]:
                log(f"  ✓ Заклинания не подходили роли — поменял на {r['spells_fixed']}")
        r["ok"] = (ok_runes, ok_items)
        self.last_sig = sig if ok_runes and ok_items else None
        b = r["build"]
        log(f"  {'✓' if ok_runes else '✗'} Руны   {'✓' if ok_items else '✗'} Предметы   "
            f"({'ARAM' if self.mode == 'aram' else 'роль: ' + ROLE_NAMES.get(r['role'], '?')}, " +
            (f"винрейт {b['winrate']}%, " if b.get("winrate") is not None else "") +
            (f"источник {b['_source']})" if b.get("_source")
             else f"данные {TIER_NAMES.get(min(b.get('_tiers') or [5]), 'Emerald+')})"))
        return r


# ---------------------------------------------------------------- выбор чемпиона: кто что взял

def ally_picks(session):
    cell = session.get("localPlayerCellId")
    return tuple(sorted(p["championId"] for p in session.get("myTeam") or []
                        if p.get("championId") and p.get("cellId") != cell))


def enemy_picks(session):
    return tuple(sorted(p["championId"] for p in session.get("theirTeam") or [] if p.get("championId")))


def my_cell(session):
    cell = session.get("localPlayerCellId")
    return next((p for p in session.get("myTeam") or [] if p.get("cellId") == cell), {})


def my_pick(session):
    """(мой чемпион, роль). Пока идёт мой ход, чемпион только наведён — это ещё не выбор: руны, предметы
    и заклинания записываются лишь после подтверждения. В ARAM чемпион в руках сразу."""
    p = my_cell(session)
    choosing = not session.get("benchEnabled") and any(
        a.get("actorCellId") == p.get("cellId") and a.get("type") == "pick" and a.get("isInProgress")
        and not a.get("completed") for a in actions(session))
    return 0 if choosing else p.get("championId") or 0, (p.get("assignedPosition") or "").lower()


# ---------------------------------------------------------------- программа

class App:
    def __init__(self, cfg, panel=None):
        self.cfg, self.panel = cfg, panel
        self.lcu = LCU()
        self.voice = Voice(cfg["voice"], cfg["voice_volume"], cfg["voice_rate"], log)
        self.builder = Builder(cfg)
        self.connected = False
        self.phase = None
        self.phase_at = 0
        self.stop = threading.Event()
        self.shown = set()         # матчи, разбор которых уже показан
        self.in_game = False       # была ли игра, после которой ждём статистику
        self.game_id = None        # номер идущей игры: по нему разбор находится сразу после конца
        self.wait_since = 0
        self.last_pos = ""         # твоя роль в последнем выборе чемпиона
        self.goal = None           # цель на текущую игру
        self.selecting = False
        self.applied = None        # состояние выбора чемпиона, для которого билд уже записан
        self.goal_shown = False
        self.queue_warned = False
        self.build = None          # последний собранный билд — для подсказок в игре
        self.live = None
        self.draft = None
        self.backfilling = threading.Lock()
        if cfg["draft"]:
            from draft import Draft
            self.draft = Draft(cfg)

    def show(self, kind, data=None):
        if self.panel:
            self.panel.post(kind, data)

    # ---- основной цикл

    def run(self):
        log("Meta Build: жду клиент League of Legends…  (Ctrl+C — выход)")
        threading.Thread(target=builds.warm_local, daemon=True).start()
        fails = 0
        while not self.stop.is_set():
            try:
                delay = self.step()
                fails = 0
            except ClientClosed:
                if self.connected:
                    log("Клиент закрыт. Жду повторного запуска…")
                    self.show("status", "Клиент закрыт")
                self.connected, self.applied, self.selecting = False, None, False
                delay = 3
            except Exception as e:   # любая неожиданность не должна останавливать программу
                fails += 1
                log_error("основной цикл", e)
                if fails in (1, 10):
                    log(f"  ! Сбой: {type(e).__name__}: {e}. Продолжаю работу (подробности — в meta_build.log).")
                delay = min(30, 3 * fails)
            self.stop.wait(delay)

    def step(self):
        """Один шаг цикла. Возвращает, через сколько секунд сделать следующий."""
        if not self.connected:
            if not (self.lcu.connect() and self.lcu.get("/lol-summoner/v1/current-summoner")[0] == 200):
                return 3
            self.on_connect()
        now = time.time()
        if self.phase not in IN_GAME or now - self.phase_at >= GAME_PHASE_EVERY:
            st, phase = self.lcu.get("/lol-gameflow/v1/gameflow-phase")
            self.phase_at = now
            if st == 200 and phase != self.phase:
                self.phase = phase
                self.on_phase(phase)
        if self.phase == "ChampSelect":
            return self.select_step()
        if self.selecting:
            self.leave_select()
        if self.phase in IN_GAME:
            self.in_game, self.wait_since = True, 0
            self.live_step()
            return GAME_POLL if self.cfg["voice"] else QUIET_POLL
        if self.in_game:
            self.result_step()
            return RESULT_POLL
        return IDLE_POLL

    def on_phase(self, phase):
        if phase == "Matchmaking":
            if climb and not self.queue_warned:
                self.queue_warned = True
                climb.queue_warning(self.alert)
        elif phase not in ("ReadyCheck", "ChampSelect"):
            self.queue_warned = False
        if phase in ("Lobby", "None", "Matchmaking", "ReadyCheck"):
            self.show("idle", {"goal": self.goal})
        if phase in IN_GAME:
            self.game_id = self.current_game() or self.game_id
            self.show("game", None)

    def alert(self, text):
        """Сообщение о подъёме: в консоль и на панель, а стоп-сигнал — ещё и голосом."""
        log(text)
        self.show("alert", text.strip())
        if "СТОП" in text:
            self.voice.say("Стоп. Несколько поражений подряд. Сделай перерыв хотя бы на час.", 2, 30)

    def on_connect(self):
        self.connected, self.phase = True, None
        client.forget_summoner()
        try:
            sources.set_rank(self.lcu)
        except ClientClosed:
            raise
        except Exception as e:   # без ранга билды берутся по Emerald+
            log_error("ранг", e)
        until = sources.coachless_blocked_until()
        if until:
            log(f"coachless.gg ограничил запросы до {time.strftime('%d.%m %H:%M', time.localtime(until))} "
                f"— до этого билды берутся с OP.GG.")
        rank = sources._rank
        if rank.get("tier"):
            log(f"Ранг: {rank['name'].capitalize()} — билды по данным "
                f"{TIER_NAMES[min(sources.tier_chain()[0])]} (если игр мало — шире).")
        log("Подключился к клиенту. Жду выбора чемпиона…")
        self.show("status", "Подключено")
        # программа запущена на экране после игры — разберём эту игру
        self.in_game = self.lcu.get("/lol-gameflow/v1/gameflow-phase")[1] in ("WaitForStats", "PreEndOfGame", "EndOfGame")
        self.game_id = self.current_game() if self.in_game else None
        self.wait_since = 0
        threading.Thread(target=self.background, daemon=True).start()

    def background(self):
        """Фоном: дочитать историю матчей и заранее скачать всё для твоих основных чемпионов."""
        if not self.backfilling.acquire(blocking=False):
            return
        try:
            busy = lambda: self.phase == "ChampSelect" or self.phase in IN_GAME
            for _ in range(HISTORY_TRIES):
                games = review.match_list(self.lcu, review.ALL_GAMES, 90)
                review.backfill_history(self.lcu, games, busy, lambda n: log(
                    f"История: добавлено или уточнено игр — {n}."))
                if self.draft:
                    self.draft.warm()   # после чтения истории: по ней определяется твой пул
                if len(games) >= review.ALL_GAMES // 2:
                    break
                # клиент отдал короткий список (запомнил чей-то прошлый запрос) — попросим ещё раз позже
                if self.stop.wait(HISTORY_RETRY) or not self.connected:
                    break
        except ClientClosed:
            pass
        except Exception as e:
            log_error("фоновая подготовка", e)
        finally:
            self.backfilling.release()

    # ---- выбор чемпиона

    def leave_select(self):
        self.selecting, self.applied, self.goal_shown = False, None, False
        self.builder.new_select()
        if self.draft:
            self.draft.reset()

    def select_step(self):
        st, session = self.lcu.get("/lol-champ-select/v1/session")
        if st != 200 or not isinstance(session, dict):
            return SELECT_POLL
        if not self.selecting:
            self.selecting = True
            self.build = self.live = None
            self.builder.mode = self.game_mode()
            if self.builder.mode is None:
                log("В этом режиме руны и билды не нужны — просто разберу игру после матча.")
        if self.builder.mode is None:
            return IDLE_POLL
        champ, pos = my_pick(session)
        if self.draft and self.builder.mode == "sr":
            tips = self.draft.update(self.lcu, session)
            if tips:
                self.show("draft", tips)
                if self.cfg["voice_draft"] and tips.get("speak"):
                    self.voice.say(tips["speak"], ttl=20)
        state = (champ, pos, enemy_picks(session), ally_picks(session))
        intent = my_cell(session).get("championPickIntent")
        if intent and not champ:
            self.builder.preload(intent, pos)
        if not champ or state == self.applied:
            return SELECT_POLL
        if not (self.applied and self.applied[0] == champ):
            time.sleep(0.4)   # небольшая пауза, если листаешь чемпионов
            st, session = self.lcu.get("/lol-champ-select/v1/session")
            if st != 200 or (*my_pick(session), enemy_picks(session), ally_picks(session)) != state:
                return 0.2
        me = my_cell(session)
        r = self.builder.apply(self.lcu, champ, pos, state[2], state[3],
                               (me.get("spell1Id") or 0, me.get("spell2Id") or 0))
        if r is False:
            return SELECT_POLL   # не загрузилось — повторим
        self.applied, self.last_pos = state, pos
        if r:
            self.build = r
            self.show("build", r)
        if not self.goal_shown:
            self.goal_shown = True
            self.show_goal(pos)
        return SELECT_POLL

    def game_mode(self):
        """"sr" — Ущелье Призывателей, "aram" — Воющая бездна, None — остальные режимы (Arena и т.п.)."""
        st, d = self.lcu.get("/lol-gameflow/v1/session")
        queue = ((d or {}).get("gameData") or {}).get("queue") or {} if st == 200 and isinstance(d, dict) else {}
        map_id = queue.get("mapId") or ((d or {}).get("map") or {}).get("id") if st == 200 and isinstance(d, dict) else 0
        return {0: "sr", 11: "sr", 12: "aram", 14: "aram"}.get(map_id or 0)

    def show_goal(self, pos):
        self.goal = goal = review.pick_goal(review.POS_TO_ROLE.get(pos))
        if goal and goal.get("mastered"):
            log(f"  ✓ «{review.PROBLEMS[goal['mastered']][0]}» — без этой ошибки {review.GOAL_STREAK} "
                f"игры подряд. Новая цель:")
        if goal:
            why = f"; с ней ты побеждаешь на {goal['cost']}% реже" if (goal.get("cost") or 0) >= 5 else ""
            log(f"  ★ Цель на игру: {goal['text']}. "
                f"(«{review.PROBLEMS[goal['key']][0]}» — в {goal['count']} из последних {goal['games']} игр{why})")
            self.show("goal", goal["text"])
        focus = climb.week_focus() if climb else None
        if focus:
            log(f"  ◆ План: {focus}")

    # ---- игра

    def live_step(self):
        if self.live is None:
            from live import Live
            self.live = Live(self.cfg, self.voice, self.builder, self.build, self.goal)
        self.live.poll()

    # ---- после игры

    def result_step(self):
        """Ждёт статистику матча и печатает разбор."""
        self.wait_since = self.wait_since or time.time()
        gid = self.finished_game()
        if gid:
            self.shown.add(gid)
            self.analyze(gid)
            self.in_game, self.game_id, self.last_pos, self.goal, self.live = False, None, "", None, None
        elif time.time() - self.wait_since > RESULT_WAIT:
            self.in_game, self.game_id, self.live = False, None, None   # статистика так и не появилась

    def current_game(self):
        """Номер идущей (или только что законченной) игры или None."""
        st, d = self.lcu.get("/lol-gameflow/v1/session")
        return ((d or {}).get("gameData") or {}).get("gameId") or None if st == 200 and isinstance(d, dict) else None

    def finished_game(self):
        """Номер законченной игры, если её статистика уже готова. Сначала спрашиваем саму игру по номеру:
        общий список матчей клиент обновляет с задержкой до пяти минут."""
        if self.game_id and self.game_id not in self.shown:
            st, g = self.lcu.get(f"/lol-match-history/v1/games/{self.game_id}")
            if st == 200 and isinstance(g, dict) and g.get("participants"):
                return self.game_id
            if time.time() - self.wait_since < LIST_AFTER:
                return None
        newest = review.newest_game(self.lcu)
        return newest["gameId"] if newest and self.just_played(newest) else None

    def just_played(self, g):
        end = g.get("gameCreation", 0) / 1000 + g.get("gameDuration", 0)
        return g["gameId"] not in self.shown and abs(time.time() - end) < RESULT_FRESH

    @staticmethod
    def show_timings(notes):
        """Когда были собраны предметы — этого нет в истории матчей, только в самой игре."""
        big = [(i, t) for i, t in notes["items"] if not sources.is_boots(i)]
        if big:
            log("  Предметы: " + ", ".join(f"{join_names([i])} — {mmss(t)}" for i, t in big[:6]))

    def analyze(self, gid):
        try:
            prev_trend = review.trend_state()
            rec = review.analyze_game(self.lcu, gid, self.last_pos, self.goal)
            if not rec:
                return
            if self.live:
                notes = self.live.summary()
                if notes:
                    history.update(gid, live=notes)
                    self.show_timings(notes)
            trend = review.trend_line(prev_trend)
            if trend:
                log(trend + "  Подробный отчёт: python coachless_import.py --report")
            self.show("result", rec)
        except (ClientClosed, TimeoutError):
            raise
        except Exception as e:
            log_error("разбор матча", e)
            log(f"  ! Не удалось разобрать матч: {e}")
            return
        if climb:
            try:
                climb.after_game(self.lcu, gid, self.alert)
            except ClientClosed:
                raise
            except Exception as e:   # подъём — дополнение: разбор и билды работают и без него
                log_error("подъём", e)
                log(f"  ! Подъём: не удалось посчитать LP ({e})")


# ---------------------------------------------------------------- запуск

def single_instance():
    """Две копии программы перезаписывали бы руны друг друга."""
    if sys.platform != "win32":
        return True
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    single_instance.handle = kernel.CreateMutexW(None, False, "MetaBuildLeagueHelper")
    return ctypes.get_last_error() != 183   # ERROR_ALREADY_EXISTS


def need_client():
    lcu = LCU()
    if not lcu.connect():
        sys.exit("Клиент League не найден — запусти его и попробуй снова.")
    return lcu


def cmd_test(args):
    lcu = need_client()
    sources.set_rank(lcu)
    ids = lambda n: tuple(int(x) for x in args[n].split(",") if x) if len(args) > n else ()
    Builder(settings.load(create=False)).apply(lcu, int(args[0]), args[1] if len(args) > 1 else "", ids(2), ids(3))


def cmd_last(args):
    lcu = need_client()
    n = int(args[0]) if args else 1
    games = [g for g in review.match_list(lcu, max(n, review.NEW_GAMES)) if not review.is_practice(g)]
    for g in sorted(games, key=lambda g: g.get("gameCreation", 0))[-n:]:
        review.analyze_game(lcu, g["gameId"])


def refresh_history():
    """Дочитывает историю из открытого клиента. Возвращает текущий ранг или None."""
    lcu = LCU()
    try:
        if lcu.connect():
            out("Читаю историю матчей из клиента…")
            review.backfill_history(lcu)
            return (climb.ranked_now(lcu) or {}).get("text") if climb else None
    except (ConnectionError, OSError):
        pass   # клиент закрыт — покажем то, что уже сохранено
    return None


def cmd_stats(args):
    refresh_history()
    review.print_trends(int(args[0]) if args else 20)


def cmd_plan(args):
    if climb:
        climb.print_plan()
    else:
        out("Нет файла climb.py рядом со скриптом.")


def cmd_report(args):
    rank = refresh_history()
    import report
    path = report.build(rank=rank)
    out(f"Отчёт готов: {path}")
    if "--no-open" not in args:
        import os
        os.startfile(path)


def cmd_draft(args):
    lcu = LCU()
    if lcu.connect():
        sources.set_rank(lcu)
    from draft import Draft
    Draft(settings.load(create=False)).print_pool(args[0] if args else None)


def cmd_voice(args):
    v = Voice(True, settings.load(create=False)["voice_volume"], settings.load(create=False)["voice_rate"], log)
    from voice import en
    v.say(f"Голос работает. Дракон через минуту. Хватает золота на {en('Kraken Slayer')}.")
    v.wait(15)


def cmd_check(args):
    """Самопроверка: что работает, а что нет."""
    import json
    import os
    bad = []

    def line(name, fn):
        t = time.time()
        try:
            res, ok = fn(), True
        except Exception as e:
            res, ok = f"{type(e).__name__}: {e}", False
            bad.append(name)
        out(f"  {'✓' if ok else '✗'} {name:<22} {res}   ({time.time() - t:.1f} с)")

    def client_ok():
        lcu = LCU()
        if not lcu.connect():
            raise RuntimeError("не запущен")
        sources.set_rank(lcu)
        return f"найден, ранг {(sources._rank.get('name') or 'не определён').capitalize()}"

    def settings_ok():
        if not os.path.exists(settings.FILE):
            return "по умолчанию (файл появится при первом запуске)"
        with open(settings.FILE, encoding="utf-8-sig") as f:
            d = json.load(f)
        lost = [k for k in d if k not in settings.DEFAULTS]
        names = ddragon()["names"]
        lost += [n for v in d.get("pool", {}).values() for n in v if n not in names]
        lost += [n for n in d.get("never_ban", []) if n not in names]
        return "в порядке" + (f", но не понимаю: {', '.join(lost)}" if lost else "")

    def history_ok():
        h = history.load()
        return f"{len(h)} игр, с подробностями — {sum(r.get('v', 1) >= history.VERSION for r in h)}"

    def coachless_ok():
        until = sources.coachless_blocked_until()
        if until:
            return f"дневной лимит до {time.strftime('%d.%m %H:%M', time.localtime(until))} — билды с OP.GG"
        return f"патч {sources.recent_patches()[0]['major']}.{sources.recent_patches()[0]['patch']}"

    def voice_ok():
        v = Voice(True, 0, 1)
        v.say("проверка")
        v.wait(5)
        if not v.enabled:
            raise RuntimeError("в Windows нет синтезатора речи")
        return "работает (послушать: --voice)"

    out("\n  ПРОВЕРКА META BUILD")
    line("Настройки", settings_ok)
    line("Клиент League", client_ok)
    line("История матчей", history_ok)
    line("Data Dragon", lambda: f"патч {ddragon()['ver']}")
    line("coachless.gg", coachless_ok)
    line("OP.GG", lambda: f"мета по {sum(map(len, sources.opgg_meta().values()))} чемпионам на линиях")
    if settings.load(create=False)["voice"]:
        line("Голос", voice_ok)
    out("  Всё работает.\n" if not bad else f"  Не работает: {', '.join(bad)}.\n")


COMMANDS = {"--test": cmd_test, "--last": cmd_last, "--stats": cmd_stats, "--plan": cmd_plan,
            "--report": cmd_report, "--draft": cmd_draft, "--voice": cmd_voice, "--check": cmd_check}


def main():
    if not single_instance():
        log("Meta Build уже запущен — второе окно не нужно.")
        time.sleep(3)
        return
    cfg = settings.load()
    panel = None
    if cfg["panel"] and "--console" not in sys.argv:
        try:
            from panel import Panel
            panel = Panel(cfg)
        except Exception as e:   # нет графической среды — работаем в консоли
            log_error("панель", e)
            log(f"  ! Окно поверх клиента не открылось ({e}) — работаю только в консоли.")
    app = App(cfg, panel)
    try:
        if panel:
            threading.Thread(target=app.run, daemon=True).start()
            panel.run()
            app.stop.set()
        else:
            app.run()
    except KeyboardInterrupt:
        app.stop.set()
        log("Выход.")


if __name__ == "__main__":
    cmd = COMMANDS.get(sys.argv[1]) if len(sys.argv) > 1 else None
    if cmd:
        cmd(sys.argv[2:])
    else:
        main()
