"""
Наблюдение за игрой: когда собраны предметы (для разбора) и, если включён голос, подсказки вслух.

Источник — Live Client Data API: данные, которые сама игра официально отдаёт приложениям на этом
компьютере (https://127.0.0.1:2999): твоё золото, предметы, счёт, события матча. Программа ничего не
читает из памяти игры, не нажимает кнопки и не показывает то, чего не видно тебе самому.
По умолчанию голос выключен: программа молчит и ничего не рисует поверх игры.
"""
import threading
from collections import Counter

import builds
from lcu import LCU
from sources import champ_ru, ddragon, is_boots, profiles
from util import log, log_error, mmss, plural
from voice import en, plain

URL = "https://127.0.0.1:2999"
MODES = {"CLASSIC", "PRACTICETOOL"}      # в Swiftplay и ARAM объекты появляются в другое время
CONTROL_WARD, YELLOW = 2055, 3340
QUEST_ITEMS = {3865, 3866, 3867, 3869, 3870, 3871, 3876, 3877}   # предметы саппорта растут сами, а не за золото

# Время появления объектов — по 182 играм патчей 16.23–16.24
DRAGON_FIRST, DRAGON_AGAIN, ELDER_AGAIN = 300, 300, 360
GRUBS_AT, HERALD_AT, BARON_FIRST, BARON_AGAIN = 480, 900, 1200, 360

FAR = (78, 56)            # окно первого напоминания: за столько секунд до появления (от, до)
NEAR = (28, 13)           # второе: пора быть на месте
MIN_GAP = 5               # секунд между обычными фразами
GOLD_IDLE = 1800          # столько золота без дела — пора на базу
FED_MAX, WARD_MAX = 3, 4  # столько таких напоминаний за игру

DRAGON_RU = {"far": "Дракон", "soul": "Дракон на душу", "elder": "Древний дракон"}


def names_of(p):
    """Все варианты имени игрока: в разных полях игра пишет его то с тегом, то без."""
    res = set()
    for k in ("riotId", "riotIdGameName", "summonerName"):
        v = p.get(k)
        if v:
            res |= {v, v.split("#")[0]}
    return res


class Live:
    def __init__(self, cfg, voice, builder=None, build=None, goal=None):
        self.cfg, self.voice, self.builder, self.goal = cfg, voice, builder, goal
        self.api = LCU()
        self.api.use(URL, "")
        self.build = build            # билд из выбора чемпиона (что покупать дальше)
        self.asked_build = False
        self.said = {}                # что уже сказано: ключ -> игровое время
        self.count = Counter()
        self.last_at = -99            # игровое время последней фразы
        self.log_lines = []
        self.bought = []              # [(предмет, время)] — когда собран каждый большой предмет
        self.owned = set()
        self.prev = {}
        self.gold_since = None
        self.pending = []             # подсказки на разовое событие: [(важность, ключ, текст, до какого времени)]
        self.ids = None
        self.last_shop = {}
        self.base_at = -999

    # ---- связь с игрой

    def poll(self):
        """Один опрос игры; новые подсказки — голосом."""
        try:
            st, data = self.api.get("/liveclientdata/allgamedata", timeout=3)
        except (ConnectionError, OSError):
            return   # экран загрузки или игра уже закрылась
        if st != 200 or not isinstance(data, dict):
            return
        try:
            tips = self.tick(data)
        except Exception as e:   # формат данных мог измениться — молчим, но не падаем
            if "tick" not in self.said:
                self.said["tick"] = 0
                log_error("подсказки в игре", e)
                log(f"  ! Подсказки в игре: {type(e).__name__}: {e} (подробности — в meta_build.log)")
            return
        for prio, text in tips:
            log(f"  ♪ {mmss(self.prev.get('t', 0))} {plain(text)}")
            self.voice.say(text, prio)

    # ---- разбор данных

    def champ_id(self, p):
        if self.ids is None:
            self.ids = {c["id"].lower(): k for k, c in ddragon()["champs"].items()}
        raw = (p.get("rawChampionName") or "").rsplit("_", 1)[-1].lower()
        return self.ids.get(raw) or ddragon()["names"].get(p.get("championName"))

    def state(self, data):
        """Приводит ответ игры к удобному виду или None, если это не обычное Ущелье."""
        g, me_raw = data.get("gameData") or {}, data.get("activePlayer") or {}
        players = data.get("allPlayers") or []
        if g.get("mapNumber") != 11 or g.get("gameMode") not in MODES or not players:
            return None
        my_names = names_of(me_raw)
        me = next((p for p in players if names_of(p) & my_names), None)
        if not me:
            return None   # режим наблюдателя
        team = me.get("team")
        side = {}
        for p in players:
            for n in names_of(p):
                side[n] = "us" if p.get("team") == team else "them"
        allies = [p for p in players if p.get("team") == team]
        foes = [p for p in players if p.get("team") != team]
        return {"t": float(g.get("gameTime") or 0), "me": me, "allies": allies, "foes": foes, "side": side,
                "gold": float(me_raw.get("currentGold") or 0), "level": me_raw.get("level") or 1,
                "items": Counter(i["itemID"] for i in me.get("items") or [] for _ in range(max(1, i.get("count") or 1))),
                "events": (data.get("events") or {}).get("Events") or [],
                "role": {"JUNGLE": 1, "TOP": 0, "MIDDLE": 2, "BOTTOM": 3, "UTILITY": 4}.get(me.get("position"))}

    @staticmethod
    def objectives(s):
        """{объект: время появления} — только те, что ещё появятся или уже стоят; и счёт драконов."""
        t, drakes = s["t"], {"us": 0, "them": 0}
        dragon, elder, baron, grubs, herald = DRAGON_FIRST, False, BARON_FIRST, 0, False
        for e in s["events"]:
            name, at = e.get("EventName"), e.get("EventTime") or 0
            if name == "DragonKill":
                who = s["side"].get(e.get("KillerName"))
                if e.get("DragonType") != "Elder" and who:
                    drakes[who] += 1
                elder = elder or max(drakes.values()) >= 4 or e.get("DragonType") == "Elder"
                dragon = at + (ELDER_AGAIN if elder else DRAGON_AGAIN)
            elif name == "BaronKill":
                baron = at + BARON_AGAIN
            elif name == "HordeKill":
                grubs += 1
            elif name == "HeraldKill":
                herald = True
        obj = {"dragon": dragon, "baron": baron}
        if t < HERALD_AT - 20 and grubs < 3:
            obj["grubs"] = GRUBS_AT
        if t < BARON_FIRST - 20 and not herald:
            obj["herald"] = HERALD_AT
        return obj, drakes, elder

    # ---- предметы

    @staticmethod
    def remaining(item, inv):
        """Сколько золота не хватает до предмета с учётом компонентов в инвентаре (inv меняется)."""
        if inv.get(item, 0) > 0:
            inv[item] -= 1
            return 0
        it = ddragon()["all_items"].get(item)
        if not it:
            return 10 ** 6
        cost = it.get("gold", {}).get("base", 0)
        for c in it.get("from") or []:
            cost += Live.remaining(int(c), inv)
        return cost

    def next_item(self, s):
        """(предмет, сколько не хватает) — первый из плана, которого ещё нет."""
        plan = (self.build or {}).get("plan")
        if not plan:
            return None, None
        inv = s["items"]
        has_boots = any(is_boots(i) and (ddragon()["all_items"][i].get("gold") or {}).get("total", 0) > 300 for i in inv)
        grown = set()   # предметы, которые уже улучшены или превратились в следующий
        for i in inv:
            grown |= {int(x) for x in (ddragon()["all_items"].get(i) or {}).get("from") or []}
        for i in plan["core"] + plan["next"]:
            if i in inv or i in QUEST_ITEMS or (is_boots(i) and has_boots) or i in grown:
                continue
            return i, self.remaining(i, Counter(inv))
        return None, None

    def ask_build(self, s):
        """Программа запущена посреди игры — собираем план по составам из самой игры (в фоне)."""
        cid = self.champ_id(s["me"])
        if self.build and self.build.get("cid") == cid:
            return
        self.build = None
        if self.asked_build or not self.builder or not cid:
            return
        self.asked_build = True
        foes = tuple(x for x in map(self.champ_id, s["foes"]) if x)
        mates = tuple(x for x in map(self.champ_id, s["allies"]) if x and x != cid)
        role = s["role"] if s["role"] is not None else 5

        def job():
            try:
                self.build = self.builder.gather(cid, role, foes, mates, quiet=True)
            except Exception as e:
                log_error("билд во время игры", e)
        threading.Thread(target=job, daemon=True).start()

    # ---- подсказки

    def tick(self, data):
        """Новые подсказки для текущего состояния игры: [(важность, текст)]."""
        s = self.state(data)
        if not s:
            return []
        t = s["t"]
        if t < self.prev.get("t", 0) - 30:   # новая игра
            self.__init__(self.cfg, self.voice, self.builder, None, self.goal)
        self.track_items(s)
        now = {"t": t, "gold": s["gold"], "items": s["items"], "dead": bool(s["me"].get("isDead")),
               "deaths": (s["me"].get("scores") or {}).get("deaths", 0)}
        if not self.cfg["voice"]:
            self.prev = now
            return []
        self.ask_build(s)
        tips = []
        for name, on in (("objectives_tips", "say_objectives"), ("tempo_tips", "say_tempo"), ("coach_tips", "say_coach"),
                         ("fed_tips", "say_fed"), ("gold_tips", "say_gold"), ("ward_tips", "say_wards")):
            if self.cfg.get(on, True):
                tips += getattr(self, name)(s)
        # разовое событие (смерть, покупка) могло совпасть с более важной фразой — предложим ещё раз
        self.pending = [p for p in self.pending if p[3] >= t and p[1] not in self.said]
        tips += [p[:3] for p in self.pending]
        self.prev = now
        return self.choose(tips, t)

    def choose(self, tips, t):
        """Не больше одной фразы за раз: важная — сразу, обычная — если недавно ничего не звучало."""
        if not tips:
            return []
        prio, key, text = min(tips, key=lambda x: x[0])
        if prio > 2 and t - self.last_at < MIN_GAP:
            return []   # не отмечаем как сказанное — прозвучит при следующем опросе
        self.said[key] = t
        if "золот" in text:
            self.base_at = t          # про базу и золото только что сказали — «пора на базу» подождёт
        self.count[key.split(":")[0]] += 1
        self.last_at = t
        return [(prio, text)]

    def ago(self, key, t):
        return t - self.said.get(key, -10 ** 6)

    def objectives_tips(self, s):
        t, res = s["t"], []
        obj, drakes, elder = self.objectives(s)
        ru = {"dragon": "Дракон", "baron": "Барон", "grubs": "Личинки", "herald": "Герольд"}
        if elder:
            ru["dragon"] = "Древний дракон"
        for name, at in obj.items():
            left = at - t
            if FAR[1] <= left <= FAR[0] and f"far:{name}:{at:.0f}" not in self.said:
                item, need = self.next_item(s)
                if left >= 66 and s["gold"] >= 1000 and not s["me"].get("isDead"):
                    extra = f" Успеешь на базу: {int(s['gold'] // 100 * 100)} золота."
                    text = f"{ru[name]} через минуту с небольшим.{extra}"
                elif left <= 64:
                    text = f"{ru[name]} через минуту."
                else:
                    continue
                if name == "dragon" and not elder:
                    if drakes["them"] == 3:
                        text += " У врага уже три, этот отдавать нельзя."
                    elif drakes["us"] == 3:
                        text += " Это наша душа."
                res.append((3, f"far:{name}:{at:.0f}", text))
            elif NEAR[1] <= left <= NEAR[0] and f"near:{name}:{at:.0f}" not in self.said and not s["me"].get("isDead"):
                res.append((2, f"near:{name}:{at:.0f}", f"{ru[name]} через {int(left // 5 * 5)} секунд."
                            + (" Не умирай, иди к команде." if self.count["near"] < 4 else "")))
        return res

    def tempo_tips(self, s):
        """Окна для действий: кто-то важный мёртв, и есть что забрать."""
        t = s["t"]
        dead = [p for p in s["foes"] if p.get("isDead") and (p.get("respawnTimer") or 0) >= 10]
        alive = [p for p in s["allies"] if not p.get("isDead")]
        if not dead or s["me"].get("isDead"):
            return []
        obj, _, elder = self.objectives(s)
        up = [n for n in ("baron", "dragon", "herald", "grubs") if n in obj and obj[n] <= t]
        ru = {"dragon": "древний дракон" if elder else "дракон", "baron": "Барон", "grubs": "личинки", "herald": "Герольд"}
        res = []
        if len(dead) >= 3 and len(alive) >= 3 and t > 600 and self.ago("window", t) > 60:
            what = ru[up[0]] if up else ("вышки и ингибитор" if t > 1500 else "вышки")
            res.append((1, "window", f"Мертвы {'все пятеро' if len(dead) == 5 else 'четверо' if len(dead) == 4 else 'трое'}"
                                     f" врагов. Свободно: {what}."))
        elif any(p.get("position") == "JUNGLE" for p in dead) and up and len(alive) >= 3 and self.ago("jungler", t) > 100 \
                and next(p for p in dead if p.get("position") == "JUNGLE").get("respawnTimer", 0) >= 14:
            res.append((2, "jungler", f"Лесник врага мёртв, свободно: {ru[up[0]]}."))
        return res

    def coach_tips(self, s):
        t, res = s["t"], []
        deaths = (s["me"].get("scores") or {}).get("deaths", 0)
        if self.goal and 45 <= t <= 100 and "goal" not in self.said:
            res.append((4, "goal", f"Цель на игру: {self.goal['text'].split(' — ')[0]}."))
        if deaths > self.prev.get("deaths", deaths) and t < 600 and deaths >= 2 and f"deaths:{deaths}" not in self.said \
                and deaths <= 3:
            what = "фарми лес и заходи только на верные ганги" if s["role"] == 1 else "играй от башни и жди помощи"
            self.pending.append((3, f"deaths:{deaths}", f"{'Вторая' if deaths == 2 else 'Третья'} смерть. "
                                                        f"До десятой минуты {what}.", t + 20))
        return res

    def fed_tips(self, s):
        t, res = s["t"], []
        if self.count["fed"] >= FED_MAX or t < 360:
            return res
        cls = (self.build or {}).get("class", "ad")
        for p in s["foes"]:
            sc = p.get("scores") or {}
            k, d = sc.get("kills", 0), sc.get("deaths", 0)
            cid = self.champ_id(p)
            if not cid or f"fed:{cid}" in self.said or k - d < 4 or k < (5 if t < 900 else 7 if t < 1500 else 10):
                continue
            magic = (profiles().get(cid) or {}).get("ap", 0) >= 0.5
            options = builds.COUNTER_ITEMS["magic" if magic else "phys"].get(cls) or []
            item = next((i for i in options if i not in s["items"] and i in ddragon()["items"]), None)
            text = f"Осторожно: {champ_ru(cid)}, {k} {plural(k, 'убийство', 'убийства', 'убийств')}."
            if item:
                text += f" Поможет {en(ddragon()['items'][item]['name'])}."
            res.append((4, f"fed:{cid}", text))
        return res[:1]

    def gold_tips(self, s):
        t, gold = s["t"], s["gold"]
        if t < 150:
            return []
        self.gold_since = (self.gold_since or t) if gold >= GOLD_IDLE else None
        item, need = self.next_item(s)
        if item and 0 < need <= gold and f"gold:{item}" not in self.said and need >= 250:
            return [(4, f"gold:{item}", f"Хватает золота на {en(ddragon()['all_items'][item]['name'])}.")]
        if self.gold_since and t - self.gold_since > 45 and self.ago("idle", t) > 210 \
                and t - self.base_at > 100 and not s["me"].get("isDead"):
            return [(4, "idle", f"Не потрачено {int(gold // 100 * 100)} золота. Пора на базу.")]
        return []

    def ward_tips(self, s):
        """После покупок: нет контрольного варда или пора сменить тринкет."""
        t = s["t"]
        shopped = self.prev and self.prev["gold"] - s["gold"] >= 250 and s["items"] != self.prev["items"]
        if not shopped:
            return []
        inv = s["items"]
        if s["role"] in (1, 4) and inv.get(YELLOW) and t > (300 if s["role"] == 1 else 840) and self.count["lens"] < 2 \
                and t - self.last_shop.get("lens", -999) > 200:
            self.last_shop["lens"] = t
            self.pending.append((4, f"lens:{t:.0f}", "Смени жёлтый тотем на сканер.", t + 12))
        elif not inv.get(CONTROL_WARD) and s["gold"] >= 75 and t > 240 and self.count["ward"] < WARD_MAX \
                and t - self.last_shop.get("ward", -999) > 240:
            self.last_shop["ward"] = t
            self.pending.append((4, f"ward:{t:.0f}", "Купи контрольный вард.", t + 12))
        return []

    # ---- заметки для истории

    def track_items(self, s):
        """Запоминает, на какой минуте собран каждый большой предмет."""
        items = ddragon()["all_items"]
        for i in s["items"]:
            it = items.get(i) or {}
            total = (it.get("gold") or {}).get("total", 0)
            if i not in self.owned and (total >= 2000 or (is_boots(i) and total > 300)):
                self.owned.add(i)
                if self.prev:   # при запуске посреди игры время покупки неизвестно
                    self.bought.append([i, int(s["t"])])
        wards = s["items"].get(CONTROL_WARD, 0) - self.prev.get("items", s["items"]).get(CONTROL_WARD, 0)
        self.count["pinks"] += max(0, wards)

    def summary(self):
        """Что записать в историю матча: время покупки предметов и сколько подсказок прозвучало."""
        if not self.prev:
            return None
        said = sum(n for k, n in self.count.items() if k != "pinks")
        return {"items": self.bought, "pinks": self.count["pinks"], "tips": said}
