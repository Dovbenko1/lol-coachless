"""Программа целиком на имитации клиента: выбор чемпиона → игра → разбор."""
import json
import os
import shutil
import time
import unittest

from common import CFG, TMP, cid, record, reset_history, use_fakes
from fake_client import FakeClient, load, session
from test_logic import game

import client
import coachless_import as app
import history
import live
import settings
import sources
import voice

ME = {"puuid": "me", "summonerId": 7}


class FakeVoice:
    def __init__(self):
        self.said = []

    def say(self, text, priority=5, ttl=12):
        self.said.append(text)


class FakePanel:
    def __init__(self):
        self.posts = []

    def post(self, kind, data=None):
        self.posts.append((kind, data))

    def last(self, kind):
        return next((d for k, d in reversed(self.posts) if k == kind), None)


class AppTest(unittest.TestCase):
    def setUp(self):
        use_fakes()
        client.forget_summoner()
        shutil.rmtree(os.path.join(TMP, "game"), True)
        reset_history([record(i, "Master Yi", i % 3 != 0, tags=["obj_deaths"] if i % 3 == 0 else []) for i in range(24)])
        self.srv = FakeClient()
        self.game = FakeClient()
        live.URL = self.game.url
        r = self.srv.routes
        r[("GET", "/lol-summoner/v1/current-summoner")] = ME
        r[("GET", "/lol-gameflow/v1/gameflow-phase")] = "None"
        r[("GET", "/lol-ranked/v1/current-ranked-stats")] = self.rank(51, 100)
        r[("GET", "/lol-match-history/v1/products/lol/current-summoner/matches")] = {"games": {"games": []}}
        r[("GET", "/data-store/v1/install-dir")] = os.path.join(TMP, "game")
        r[("GET", "/lol-perks/v1/pages")] = [{"id": 5, "name": "Meta Build - X", "isEditable": True, "isDeletable": True, "order": 0}]
        r[("GET", "/lol-perks/v1/currentpage")] = {"isValid": True}
        r[("PUT", "/lol-perks/v1/pages/5")] = r[("PUT", "/lol-perks/v1/currentpage")] = (201, None)
        r[("GET", "/lol-item-sets/v1/item-sets/7/sets")] = {"itemSets": [{"title": "Мой набор", "uid": "a"}]}
        r[("PATCH", "/lol-champ-select/v1/session/my-selection")] = (204, None)
        self.app = app.App({**CFG, "voice": True}, FakePanel())
        self.app.voice = FakeVoice()
        self.app.lcu.connect = lambda: self.app.lcu.use(self.srv.url, "x") or True
        self.app.background = lambda: None

    def tearDown(self):
        self.srv.close()
        self.game.close()

    @staticmethod
    def rank(lp, games):
        return {"queueMap": {"RANKED_SOLO_5x5": {"tier": "DIAMOND", "division": "I", "leaguePoints": lp, "wins": games, "losses": 0}}}

    def phase(self, name):
        self.srv.routes[("GET", "/lol-gameflow/v1/gameflow-phase")] = name
        self.app.phase_at = 0

    def select(self, **kw):
        self.srv.routes[("GET", "/lol-champ-select/v1/session")] = session(**kw)
        self.app.step()

    def test_full_game(self):
        a, srv = self.app, self.srv
        a.step()
        self.assertTrue(a.connected)

        # --- бан, затем пик: советы и голос по одному разу
        self.phase("ChampSelect")
        self.select(stage="planning")
        self.assertTrue(a.panel.last("draft")["bans"], "на панели советы видны уже при планировании")
        self.assertFalse(a.voice.said, "а голос ждёт начала банов")
        self.select(stage="ban")
        self.select(stage="ban")
        self.assertEqual(len([t for t in a.voice.said if t.startswith("Бан:")]), 1)
        self.assertTrue(a.panel.last("draft")["bans"])
        self.select(stage="pick", enemies=cid("Rammus", "Yone"))
        self.assertTrue(any("Твой пик" in t for t in a.voice.said))
        self.select(intent=cid("Master Yi"), enemies=cid("Rammus", "Yone"))
        self.assertFalse(srv.writes, "пока чемпион не подтверждён, в клиент ничего не пишем")

        # --- чемпион подтверждён: руны, предметы, заклинания
        self.select(me=cid("Master Yi"), enemies=cid("Rammus", "Yone"), spells=(4, 14))
        page = srv.written("PUT", "/lol-perks/v1/pages/5")[0][2]
        self.assertEqual((page["name"], len(page["selectedPerkIds"]), page["current"]), ("Meta Build - Master Yi", 9, True))
        self.assertEqual(srv.written("PATCH", "/lol-champ-select")[0][2], {"spell1Id": 4, "spell2Id": 11})
        path = os.path.join(TMP, "game", "Config", "Champions", "MasterYi", "Recommended", "MetaBuild.json")
        with open(path, encoding="utf-8") as f:
            items = json.load(f)
        self.assertTrue(items["priority"])
        self.assertIn(6672, [int(i["id"]) for b in items["blocks"] for i in b["items"]])
        n = len(srv.writes)
        self.select(me=cid("Master Yi"), enemies=cid("Rammus", "Yone"), spells=(4, 11))
        self.assertEqual(len(srv.writes), n, "состояние не изменилось — повторно не пишем")
        self.assertIsNotNone(a.panel.last("build"))
        self.assertEqual(a.goal["key"], "obj_deaths")

        # --- игра: подсказки голосом, клиент почти не трогаем
        self.phase("InProgress")
        said = len(a.voice.said)
        for t in range(60, 300, 4):
            self.game.routes[("GET", "/liveclientdata/allgamedata")] = game(t, gold=300)
            a.step()
        new = a.voice.said[said:]
        self.assertTrue(any(t.startswith("Цель на игру") for t in new), new)
        self.assertEqual(len([t for t in new if t.startswith("Дракон")]), 2, new)

        # --- после игры: разбор, заметки из игры, LP
        self.phase("EndOfGame")
        d = load("game.json")
        d["game"]["gameCreation"] = int(time.time() * 1000) - 1000_000
        r = srv.routes
        a.step()   # статистики ещё нет — ждём
        self.assertTrue(a.in_game)
        r[("GET", "/lol-match-history/v1/products/lol/current-summoner/matches")] = {"games": {"games": [d["game"]]}}
        r[("GET", "/lol-match-history/v1/games/1000001")] = d["game"]
        r[("GET", "/lol-match-history/v1/game-timelines/1000001")] = d["timeline"]
        r[("GET", "/lol-ranked/v1/current-ranked-stats")] = self.rank(72, 101)
        a.step()
        rec = next(x for x in history.load() if x["id"] == 1000001)
        self.assertEqual((rec["win"], rec["rank"], rec["lp"]), (True, "Diamond I 72 LP", -28))
        self.assertGreaterEqual(rec["live"]["tips"], 3)
        self.assertFalse(a.in_game)
        self.assertEqual(a.panel.last("result")["id"], 1000001)
        n = len(history.load())
        a.step()
        self.assertEqual(len(history.load()), n, "второй раз матч не разбираем")

    def test_silent_by_default(self):
        """Голос выключен: программа молчит, а время покупки предметов для разбора запоминает."""
        self.assertFalse(settings.DEFAULTS["voice"])
        a = self.app
        a.cfg, a.voice = {**CFG}, voice.Voice(CFG["voice"])
        a.step()
        self.phase("ChampSelect")
        self.select(stage="ban")
        self.select(stage="pick")
        self.phase("InProgress")
        for t, items in ((200, ()), (240, ()), (290, (6672,))):
            self.game.routes[("GET", "/liveclientdata/allgamedata")] = game(t, gold=3000, items=items)
            self.assertEqual(a.step(), app.QUIET_POLL)
        self.assertEqual(a.live.summary(), {"items": [[6672, 290]], "pinks": 0, "tips": 0})
        self.assertIsNone(a.voice._thread, "синтезатор речи даже не запускался")

    def test_finished_game_is_found_while_match_list_is_stale(self):
        a, r = self.app, self.srv.routes
        a.step()
        r[("GET", "/lol-gameflow/v1/session")] = {"gameData": {"gameId": 1000001, "queue": {"mapId": 11}}}
        self.phase("InProgress")
        self.game.routes[("GET", "/liveclientdata/allgamedata")] = game(300)
        a.step()
        self.phase("EndOfGame")
        a.step()                                  # статистики ещё нет
        self.assertTrue(a.in_game)
        d = load("game.json")
        r[("GET", "/lol-match-history/v1/games/1000001")] = d["game"]
        r[("GET", "/lol-match-history/v1/game-timelines/1000001")] = d["timeline"]
        a.step()                                  # в списке матчей игры всё ещё нет, но по номеру она уже отдаётся
        self.assertIn(1000001, [x["id"] for x in history.load()])
        self.assertFalse(a.in_game)

    def test_planned_champion_is_loaded_in_advance(self):
        asked, good = [], sources.get_build
        sources.get_build = lambda c, r: asked.append((c, r)) or good(c, r)
        self.app.step()
        self.phase("ChampSelect")
        self.select(stage="planning", intent=cid("Viego"))
        self.select(stage="ban", intent=cid("Viego"))
        self.app.builder.pool.submit(lambda: None).result(5)
        time.sleep(0.2)
        self.assertEqual(asked.count((cid("Viego"), 1)), 1)
        self.assertFalse(self.srv.writes, "планы — ещё не выбор: в клиент ничего не пишем")

    def test_runes_are_written_only_after_the_pick_is_confirmed(self):
        yi = cid("Master Yi")
        self.app.step()
        self.phase("ChampSelect")
        for stage in ("planning", "ban", "pick"):
            self.select(stage=stage, intent=yi)
        hovered = session(intent=yi)
        hovered["myTeam"][1]["championId"] = yi      # даже если клиент покажет наведённого чемпиона в ячейке
        self.srv.routes[("GET", "/lol-champ-select/v1/session")] = hovered
        self.app.step()
        self.assertFalse(self.srv.writes)
        self.select(me=yi)
        self.assertTrue(self.srv.written("PUT", "/lol-perks"))
        self.assertTrue(self.srv.written("PATCH", "/lol-champ-select"))

    def test_manual_rune_changes_are_kept(self):
        self.app.step()
        self.phase("ChampSelect")
        self.select(me=cid("Master Yi"), spells=(4, 11))
        self.select(me=cid("Master Yi"), spells=(4, 11), enemies=cid("Karthus", "Brand", "Vladimir"))
        self.assertEqual(len([1 for k, _ in self.app.panel.posts if k == "build"]), 2, "набор предметов обновился")
        self.assertEqual(len(self.srv.written("PUT", "/lol-perks/v1/pages/5")), 1, "а руны не переписаны")

    def test_download_failure_is_retried(self):
        a = self.app
        a.step()
        good = sources.get_build
        sources.get_build = sources.opgg_build = lambda *x: (_ for _ in ()).throw(OSError("нет сети"))
        self.phase("ChampSelect")
        self.select(me=cid("Master Yi"))
        self.assertFalse(self.srv.written("PUT", "/lol-perks"))
        sources.get_build = good
        a.builder.retry_at.clear()     # прошло несколько секунд
        self.select(me=cid("Master Yi"))
        self.assertTrue(self.srv.written("PUT", "/lol-perks"))

    def test_survives_client_restart_and_bad_data(self):
        a = self.app
        a.step()
        self.phase("ChampSelect")
        self.srv.routes[("GET", "/lol-champ-select/v1/session")] = {"myTeam": None, "actions": None}
        a.step()                         # странный ответ не роняет программу
        delays, steps = [], [a.step]

        def broken():
            raise KeyError("x")
        a.step = broken
        a.stop.wait = lambda d: (delays.append(d), len(delays) >= 3 and a.stop.set())
        a.run()
        self.assertEqual(delays, [3, 6, 9])
        a.step = steps[0]
        self.srv.close()
        a.phase_at = 0
        a.lcu._local.conn.close()
        with self.assertRaises(app.ClientClosed):
            a.step()

    def test_aram_uses_its_own_build_and_other_modes_are_left_alone(self):
        asked = []
        old, sources.opgg_build = sources.opgg_build, lambda c, r, mode="ranked": asked.append(mode) or sources.get_build(c, r)
        try:
            self.app.step()
            self.srv.routes[("GET", "/lol-gameflow/v1/session")] = {"gameData": {"queue": {"mapId": 12, "gameMode": "ARAM"}}}
            self.phase("ChampSelect")
            self.select(me=cid("Master Yi"), role="", spells=(4, 32))
            self.assertEqual(asked, ["aram"])
            self.assertTrue(self.srv.written("PUT", "/lol-perks"))
            self.assertFalse(self.srv.written("PATCH", "/lol-champ-select"))
            self.phase("None")
            self.app.step()
            self.srv.writes.clear()
            self.srv.routes[("GET", "/lol-gameflow/v1/session")] = {"gameData": {"queue": {"mapId": 30, "gameMode": "CHERRY"}}}
            self.phase("ChampSelect")
            self.select(me=cid("Master Yi"), role="")
            self.assertFalse(self.srv.writes)
        finally:
            sources.opgg_build = old

    def test_switching_champion_updates_runes(self):
        self.app.step()
        self.phase("ChampSelect")
        self.select(me=cid("Master Yi"), spells=(4, 11))
        self.select(me=cid("Bel'Veth"), spells=(4, 11))
        names = [w[2]["name"] for w in self.srv.written("PUT", "/lol-perks/v1/pages/5")]
        self.assertEqual(names, ["Meta Build - Master Yi", "Meta Build - Bel'Veth"])
        self.assertFalse(os.path.exists(os.path.join(TMP, "game", "Config", "Champions", "MasterYi", "Recommended", "MetaBuild.json")))


if __name__ == "__main__":
    unittest.main()
