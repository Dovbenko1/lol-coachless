"""Проверка расчётов: python -m unittest discover tests"""
import json
import os
import socket
import threading
import time
import unittest

from common import CFG, NAMES, TMP, cid, fake_build, record, reset_history, use_fakes
from fake_client import FakeClient, load, session

import builds
import climb
import client
import coachless_import as app
import draft
import history
import lcu
import live
import review
import settings
import sources
import voice


class HistoryTest(unittest.TestCase):
    def setUp(self):
        reset_history()

    def test_keeps_lp_and_notes_on_reanalysis(self):
        history.save_many([{"id": 1, "ts": 1, "win": True}])
        history.update(1, lp=-49, rg=10, rank="Diamond I 51 LP", live={"tips": 3})
        history.save_many([{"id": 1, "ts": 1, "win": True, "v": 2}])
        r = history.load()[0]
        self.assertEqual((r["lp"], r["rank"], r["live"], r["v"]), (-49, "Diamond I 51 LP", {"tips": 3}, 2))
        self.assertIsNone(history.update(99, lp=1))

    def test_broken_file_is_not_lost(self):
        with open(history.FILE, "w", encoding="utf-8") as f:
            f.write('[{"id": 1, "ts"')
        self.assertEqual(history.load(), [])
        history.save_many([{"id": 2, "ts": 2}])
        with open(history.FILE + ".broken", encoding="utf-8") as f:
            self.assertEqual(f.read(), '[{"id": 1, "ts"')
        self.assertEqual([r["id"] for r in history.load()], [2])

    def test_parallel_writers(self):
        def work(k):
            for i in range(15):
                history.save_many([{"id": k * 100 + i, "ts": k * 100 + i}])
        ts = [threading.Thread(target=work, args=(k,)) for k in range(4)]
        [t.start() for t in ts], [t.join() for t in ts]
        self.assertEqual(len(history.load()), 60)

    def test_roles_by_quest_item(self):
        team = [{"participantId": i, "stats": {"roleBoundItem": q}} for i, q in enumerate((1220, 1211, 1206, 3006, 2055))]
        self.assertEqual(list(history.team_roles(team).values()), list(history.ORDER))
        team[4]["stats"]["roleBoundItem"] = 0          # одна роль неизвестна — остаётся свободная
        self.assertEqual(history.team_roles(team)[4], "support")
        team[3]["stats"]["roleBoundItem"] = 1206       # два мидера — не гадаем
        self.assertEqual(history.team_roles(team), {})


class ClientConnectionTest(unittest.TestCase):
    def test_reconnects_after_idle_close(self):
        srv = FakeClient()
        srv.routes[("GET", "/x")] = {"ok": 1}
        c = lcu.LCU()
        c.use(srv.url, "t")
        self.assertEqual(c.get("/x"), (200, {"ok": 1}))
        c._local.conn.sock.shutdown(socket.SHUT_RDWR)
        self.assertEqual(c.get("/x"), (200, {"ok": 1}))
        srv.close()
        c._local.conn.close()
        with self.assertRaises(lcu.ClientClosed):
            c.get("/x")

    def test_lockfile_of_dead_process_is_ignored(self):
        with open(os.path.join(TMP, "lockfile"), "w") as f:
            f.write("LeagueClient:999999:5555:secret:https")
        self.assertFalse(lcu.LCU()._from_lockfile(TMP))


class SettingsTest(unittest.TestCase):
    def test_wrong_types_fall_back(self):
        path = os.path.join(TMP, "s.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"panel": "нет", "voice_volume": 40, "pool": {"jungle": ["Zac"]}, "lost": 1}, f)
        s = settings.load(path)
        self.assertEqual((s["panel"], s["voice_volume"], s["pool"], "lost" in s), (True, 40, {"jungle": ["Zac"]}, False))


class ClientWriteTest(unittest.TestCase):
    def test_spells(self):
        w = client.wanted_spells
        self.assertEqual(w((4, 14), 1), (4, 11))        # лес без Smite
        self.assertEqual(w((14, 4), 1), (11, 4))        # Flash остаётся на своей клавише
        self.assertEqual(w((4, 11), 4, [4, 14]), (4, 14))
        self.assertIsNone(w((4, 11), 1))
        self.assertIsNone(w((4, 12), 0))
        self.assertIsNone(w((4, 11), None))             # роль неизвестна — не трогаем

    def test_own_rune_page_is_preferred(self):
        page = lambda i, name, order, edit=True: {"id": i, "name": name, "order": order, "isEditable": edit, "isDeletable": edit}
        pages = [page(1, "Моя", 0), page(2, "Meta Build - Yi", 1), page(3, "Пресет", 2, False)]
        self.assertEqual(client.target_page(pages)[0]["id"], 2)
        self.assertEqual(client.target_page(pages[:1])[0]["id"], 1)
        self.assertIsNone(client.target_page(pages[2:])[0])

    def test_shards(self):
        self.assertEqual(client.fix_shards([5008, 5008, 5002]), [5008, 5008, 5011])

    def test_foreign_set_is_demoted_with_copy(self):
        folder = os.path.join(TMP, "cfg", "Global", "Recommended")
        os.makedirs(folder)
        path = os.path.join(folder, "!other.json")
        with open(path, "w") as f:
            json.dump({"title": "Other", "priority": True, "blocks": [1]}, f)
        self.assertEqual(client.demote_foreign_sets(os.path.join(TMP, "cfg")), ["Other"])
        with open(path) as f:
            self.assertEqual(json.load(f), {"title": "Other", "priority": False, "blocks": [1]})
        with open(os.path.join(client.BACKUP_DIR, "foreign-set !other.json")) as f:
            self.assertTrue(json.load(f)["priority"])
        self.assertEqual(client.demote_foreign_sets(os.path.join(TMP, "cfg")), [])


class BuildTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        use_fakes()

    def test_misfit_items(self):
        wits, frozen, dominik = 3091, 3110, 3036
        self.assertTrue(builds.misfit(wits, ["phys"], "ad", 0.2))        # защита от магии против AD-состава
        self.assertFalse(builds.misfit(wits, ["magic"], "ad", 0.6))
        self.assertTrue(builds.misfit(frozen, ["magic"], "tank", 0.8))
        self.assertTrue(builds.misfit(dominik, [], "ad", 0.5))
        self.assertFalse(builds.misfit(dominik, ["tanks"], "ad", 0.5))

    def test_plan_does_not_contradict_itself(self):
        b, _ = fake_build(cid("Bel'Veth"), 1)
        for magic in (0.2, 0.5, 0.8):
            p = builds.plan_build(b, [], "ad", None, magic)
            shown = p["core"] + p["next"] + p["situational"] + p["late"] + p["experimental"]
            self.assertEqual(len(shown), len(set(shown)))
            self.assertFalse(set(p["dropped"]) & set(shown))
            self.assertGreaterEqual(len(p["core"]), 3)

    def test_snowball_item_is_never_the_next_purchase(self):
        b, _ = fake_build(cid("Bel'Veth"), 1)
        for blk in b["itemBlocks"]:
            if blk["type"] in (3, 4):
                blk["items"] = [{"itemId": 3041}] + blk["items"]
        p = builds.plan_build(b)
        self.assertNotIn(3041, p["core"] + p["next"] + p["late"] + p["situational"] + p["experimental"])
        self.assertEqual(p["stacks"], [3041])
        titles = [x["type"] for x in builds.build_item_set(b, 200, "Bel'Veth", 1, plan=p)["blocks"]]
        self.assertIn("Only if far ahead", titles)

    def test_matchup_uses_pair_games(self):
        data = {"counters": [{"champion_id": 64, "play": 1346, "win": 667}], "summoner_spells": [{"play": 44, "win": 20}]}
        b, _ = fake_build(cid("Bel'Veth"), 1)
        mu = builds.matchup_plan(data, b, 64)
        self.assertEqual((mu["games"], mu["few"]), (1346, False))
        self.assertAlmostEqual(mu["winrate"], 667 / 1346)
        self.assertTrue(builds.matchup_plan(data, b, 11)["few"])

    def test_role_odds(self):
        odds = builds.role_odds(cid("Yone", "Ahri", "Lee Sin"))
        self.assertGreater(odds[cid("Yone")][0], 0.8)     # мид занят Ари, значит Йоне — на топе
        self.assertEqual(builds.lane_opponent(cid("Yone", "Ahri", "Lee Sin"), 1), cid("Lee Sin"))
        self.assertIsNone(builds.lane_opponent((cid("Yone"),), 2))
        self.assertIsNone(builds.lane_opponent((), 1))


class DraftTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        use_fakes()

    def setUp(self):
        reset_history([record(i, "Master Yi", i % 3 != 0) for i in range(24)]
                      + [record(100 + i, "Bel'Veth", i % 2 == 0) for i in range(16)]
                      + [record(200 + i, "Viego", i == 0) for i in range(6)])
        self.d = draft.Draft(CFG)

    def suggest(self, **kw):
        return self.d.suggest(draft.parse_session(session(**kw)))

    def test_best_pick_and_reasons(self):
        tips = self.suggest()
        self.assertEqual(tips["picks"][0]["cid"], cid("Master Yi"))
        self.assertEqual([p["cid"] for p in tips["picks"]][-1], cid("Viego"))
        self.assertTrue(all(0.3 < p["est"] < 0.7 for p in tips["picks"]))

    def test_bad_matchup_lowers_estimate(self):
        est = lambda t: next(p["est"] for p in t["picks"] if p["cid"] == cid("Master Yi"))
        self.assertLess(est(self.suggest(enemies=(cid("Rammus"),))), est(self.suggest()) - 0.03)

    def test_taken_champions_are_not_offered(self):
        tips = self.suggest(enemies=(cid("Master Yi"),), bans=(cid("Bel'Veth"),))
        self.assertFalse({cid("Master Yi"), cid("Bel'Veth")} & {p["cid"] for p in tips["picks"]})

    def test_bans_skip_own_pool_and_ally_picks(self):
        tips = self.suggest(stage="ban", allies=(cid("Rammus"),))
        ids = {b["cid"] for b in tips["bans"]}
        self.assertTrue(ids)
        self.assertFalse(ids & {cid("Master Yi"), cid("Bel'Veth"), cid("Rammus")})
        self.assertIn(cid("Rammus"), {b["cid"] for b in self.suggest(stage="ban")["bans"]})

    def test_never_ban_and_warning(self):
        self.d.cfg = {**CFG, "never_ban": ["Rammus"]}
        self.assertNotIn(cid("Rammus"), {b["cid"] for b in self.suggest(stage="ban")["bans"]})
        self.assertEqual(self.suggest(intent=cid("Viego"))["warn"]["cid"], cid("Viego"))
        self.assertIsNone(self.suggest(intent=cid("Master Yi"))["warn"])
        self.assertIsNone(self.suggest(me=cid("Viego"))["warn"], "после подтверждения советовать поздно")

    def test_ban_of_an_ally_is_not_offered_again(self):
        s = session(stage="ban")
        s["actions"][0].append({"actorCellId": 3, "type": "ban", "completed": True, "championId": cid("Rammus")})
        tips = self.d.suggest(draft.parse_session(s))
        self.assertNotIn(cid("Rammus"), {b["cid"] for b in tips["bans"]})

    def test_recorded_select(self):
        """Запись с настоящего клиента: планы, бан Sion, наведение на Viego, Master Yi, Bel'Veth, Master Yi,
        и он подтверждён."""
        rows = [(draft.parse_session(s), app.my_pick(s)) for s in load("select.json")]
        self.assertEqual([st["intent"] for st, _ in rows], [0, 234, 234, 234, 234, 11, 200, 11, 0])
        self.assertEqual([st["ban_now"] for st, _ in rows], [False, False, True] + [False] * 6)
        self.assertEqual([st["pick_now"] for st, _ in rows], [False] * 4 + [True] * 4 + [False])
        self.assertEqual([st["banned"] for st, _ in rows], [()] * 3 + [(14,)] * 6)
        self.assertEqual([p[0] for _, p in rows], [0] * 8 + [11], "наведение — ещё не выбор")

    def test_autofill_role_without_history(self):
        tips = self.suggest(role="top", stage="ban")
        self.assertTrue(tips["picks"])
        self.assertFalse({p["cid"] for p in tips["picks"]} & {b["cid"] for b in tips["bans"]})

    def test_fixed_pool(self):
        self.d.cfg = {**CFG, "pool": {"jungle": ["Evelynn", "Lee Sin", "Rammus"]}}
        self.assertEqual({p["cid"] for p in self.suggest()["picks"]}, set(cid("Evelynn", "Lee Sin", "Rammus")))


def game(t=0.0, events=(), gold=0, items=(), me=None, foes=None, mode="CLASSIC"):
    """Ответ Live Client Data API: я — Master Yi (лес) в синей команде."""
    pos = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
    ours = ("Garen", "MasterYi", "Ahri", "Jinx", "Thresh")
    theirs = ("Yone", "LeeSin", "Sylas", "Ashe", "Lulu")
    people = []
    for side, names in (("ORDER", ours), ("CHAOS", theirs)):
        for i, n in enumerate(names):
            people.append({"riotId": f"{n}{side}#EUW", "riotIdGameName": n + side, "summonerName": f"{n}{side}#EUW",
                           "rawChampionName": "game_character_displayname_" + n, "championName": n, "team": side,
                           "position": pos[i], "isDead": False, "respawnTimer": 0, "items": [],
                           "scores": {"kills": 0, "deaths": 0, "assists": 0}})
    people[1]["items"] = [{"itemID": i, "count": 1} for i in items]
    people[1].update(me or {})
    for i, x in (foes or {}).items():
        people[5 + i].update(x)
    return {"activePlayer": {"riotId": "MasterYiORDER#EUW", "currentGold": gold, "level": 5}, "allPlayers": people,
            "events": {"Events": list(events)}, "gameData": {"gameMode": mode, "gameTime": t, "mapNumber": 11}}


class LiveTest(unittest.TestCase):
    def setUp(self):
        self.build = {"cid": cid("Master Yi"), "class": "ad", "plan": {"core": [6672, 3047, 3124], "next": [3153]}}
        self.l = live.Live({**CFG, "voice": True}, None, None, self.build)

    def said(self, times, **kw):
        return [voice.plain(x[1]) for t in times for x in self.l.tick(game(t, **kw))]

    def test_dragon_is_announced_twice(self):
        texts = self.said(range(200, 300))
        self.assertEqual(len([x for x in texts if x.startswith("Дракон")]), 2, texts)

    def test_dragon_respawn_and_elder(self):
        kill = lambda at, who, kind="Fire": {"EventName": "DragonKill", "EventTime": at, "KillerName": who, "DragonType": kind}
        s = self.l.state(game(700, [kill(400, "MasterYiORDER")]))
        obj, drakes, elder = live.Live.objectives(s)
        self.assertEqual((obj["dragon"], drakes, elder), (700, {"us": 1, "them": 0}, False))
        s = self.l.state(game(1900, [kill(400 + 300 * i, "LeeSinCHAOS") for i in range(4)]))
        obj, drakes, elder = live.Live.objectives(s)
        self.assertEqual((obj["dragon"], drakes["them"], elder), (1300 + 360, 4, True))

    def test_last_dragon_warning(self):
        ev = [{"EventName": "DragonKill", "EventTime": 300 * i, "KillerName": "LeeSinCHAOS", "DragonType": "Fire"} for i in (1, 2, 3)]
        self.assertTrue(any("отдавать нельзя" in x for x in self.said(range(1120, 1160), events=ev)))

    def test_grubs_and_herald_do_not_repeat(self):
        ev = [{"EventName": "HordeKill", "EventTime": 500, "KillerName": "MasterYiORDER"}] * 3
        obj, _, _ = live.Live.objectives(self.l.state(game(600, ev)))
        self.assertNotIn("grubs", obj)
        self.assertEqual(obj["herald"], 900)
        ev += [{"EventName": "HeraldKill", "EventTime": 950, "KillerName": "MasterYiORDER"}]
        self.assertNotIn("herald", live.Live.objectives(self.l.state(game(960, ev)))[0])

    def test_gold_for_item_counts_components(self):
        full = sources.ddragon()["all_items"][6672]
        part = int(full["from"][0])
        cost = full["gold"]["total"]
        have = sources.ddragon()["all_items"][part]["gold"]["total"]
        self.assertEqual(self.l.next_item(self.l.state(game(600)))[1], cost)
        self.assertEqual(self.l.next_item(self.l.state(game(600, items=[part])))[1], cost - have)
        self.assertEqual(self.l.next_item(self.l.state(game(600, items=[6672])))[0], 3047)
        self.assertEqual(self.l.next_item(self.l.state(game(600, items=[6672, 3111])))[0], 3124)   # любые ботинки подходят
        self.assertEqual(len([x for x in self.said(range(400, 460), gold=cost + 10) if "Хватает" in x]), 1)

    def test_fed_enemy_and_window(self):
        fed = {0: {"scores": {"kills": 8, "deaths": 1, "assists": 0}}}
        texts = self.said(range(700, 710), foes=fed)
        self.assertTrue(any("8 убийств" in x for x in texts), texts)
        dead = {i: {"isDead": True, "respawnTimer": 25} for i in range(3)}
        self.assertTrue(any(x.startswith("Мертвы трое") for x in self.said(range(1300, 1303), foes=dead)))

    def test_second_early_death(self):
        self.l.tick(game(400, me={"scores": {"kills": 0, "deaths": 1, "assists": 0}}))
        texts = self.said((402, 404, 406), me={"scores": {"kills": 0, "deaths": 2, "assists": 0}, "isDead": True})
        self.assertEqual(len([x for x in texts if "Вторая смерть" in x]), 1)

    def test_silent_outside_summoners_rift(self):
        self.assertEqual(self.said(range(200, 300), mode="ARAM"), [])
        self.assertEqual(self.l.tick({"gameData": {}, "allPlayers": []}), [])

    def test_new_game_resets_memory(self):
        self.said(range(200, 300))
        self.assertTrue(self.l.said)
        self.l.tick(game(3))
        self.assertFalse(self.l.said)


class VoiceTest(unittest.TestCase):
    def test_xml(self):
        x = voice.to_xml("a<b & " + voice.en("Kraken Slayer"))
        self.assertIn("a&lt;b &amp; ", x)
        self.assertIn('<lang langid="409">Kraken Slayer</lang>', x)
        self.assertEqual(voice.plain("на " + voice.en("X")), "на X")


class CacheTest(unittest.TestCase):
    def test_stale_copy_when_source_is_down(self):
        self.assertEqual(sources.cached("t:1", 100, lambda: {"v": 1}), {"v": 1})
        self.assertEqual(sources.cached("t:1", 100, self.fail), {"v": 1})      # свежее — без запроса
        sources._disk["entries"]["t:1"][0] -= 200
        self.assertEqual(sources.cached("t:1", 100, self.down), {"v": 1})      # источник лежит — старая копия
        sources._disk["entries"]["t:1"][0] -= sources.STALE_MAX
        with self.assertRaises(OSError):
            sources.cached("t:1", 100, self.down)

    @staticmethod
    def down():
        raise OSError("нет сети")

    def test_same_request_is_not_sent_twice(self):
        calls = []

        def fetch():
            calls.append(1)
            time.sleep(0.05)
            return 5
        ts = [threading.Thread(target=sources.cached, args=("t:2", 100, fetch)) for _ in range(5)]
        [t.start() for t in ts], [t.join() for t in ts]
        self.assertEqual(len(calls), 1)


class ReviewTest(unittest.TestCase):
    def setUp(self):
        reset_history()
        client.forget_summoner()

    def fake(self):
        d = load("game.json")

        class F:
            def get(self, path, timeout=10):
                if "current-summoner" in path and "matches" not in path:
                    return 200, {"puuid": "me", "summonerId": 1}
                if "game-timelines" in path:
                    return 200, d["timeline"]
                if "/games/" in path:
                    return 200, d["game"]
                return 200, {"games": {"games": [d["game"]]}}
        return F()

    def test_practice_and_bot_games_are_not_counted(self):
        for queue, kind, want in ((420, "MATCHED_GAME", False), (900, "MATCHED_GAME", False), (850, "MATCHED_GAME", True),
                                  (700, "CUSTOM_GAME", False), (3110, "CUSTOM_GAME", True), (3140, "CUSTOM_GAME", True)):
            self.assertEqual(review.is_practice({"queueId": queue, "gameType": kind}), want, (queue, kind))
        f = self.fake()
        f.get("/games/")[1].update(queueId=3110, gameType="CUSTOM_GAME")
        self.assertEqual(review.analyze_game(f, 1000001, quiet=True), {})
        self.assertEqual(review.backfill_history(f), 0)
        self.assertFalse(history.load())

    def test_real_game(self):
        r = review.analyze_game(self.fake(), 1000001, quiet=True)
        self.assertEqual((r["champ"], r["role"], r["win"], r["opp"], r["k"], r["d"], r["a"]),
                         ("Master Yi", "jungle", True, NAMES["Sylas"], 5, 1, 3))
        self.assertEqual((r["patch"], r["fdrag"], r["gd10"], len(r["dth"]), r["ro"]), ("16.24", 1, 1427, 1, 1))
        self.assertEqual(len(history.load()), 1)

    def test_backfill_once(self):
        self.assertEqual(review.backfill_history(self.fake()), 1)
        self.assertEqual(review.backfill_history(self.fake()), 0)

    def test_goal_is_the_costliest_mistake(self):
        # обзор плохой во всех играх, но проигрывает команда именно со смертями перед объектами
        reset_history([record(i, "Master Yi", i % 2 == 0, tags=["vision"] + ([] if i % 2 == 0 else ["obj_deaths"]))
                       for i in range(40)])
        self.assertEqual(review.pick_goal("jungle")["key"], "obj_deaths")
        self.assertIsNone(review.pick_goal("support") if len(review.recent_records(10, "support")) == 0 else None)


class PersonalAdviceTest(unittest.TestCase):
    """Советы опираются на твою историю, а не на общие правила."""

    def setUp(self):
        # с obj_deaths — почти всегда поражение, с deep — чаще победа, dragons бывает только в поражениях
        reset_history([record(i, "Master Yi", i % 2 == 0, tags=(["deep"] if i % 4 != 1 else [])
                              + (["obj_deaths", "dragons"] if i % 2 else [])) for i in range(60)])
        self.stats = review.problem_stats("jungle")

    def test_costliest_first_and_harmless_hidden(self):
        spec = [("deep", "a"), ("lane", "b"), ("obj_deaths", "c")]
        self.assertEqual([k for k, _ in review.pick_tips(spec, [("dragons", "d")], self.stats)],
                         ["obj_deaths", "lane", "dragons"])
        self.assertEqual([k for k, _ in review.pick_tips(spec, [], {})], ["deep", "lane"])   # истории мало

    def test_own_numbers(self):
        self.assertIn("в 0% игр, без неё — в 100%", review.own_numbers("obj_deaths", self.stats))
        self.assertEqual(review.own_numbers("dragons", self.stats), "")
        self.assertEqual(review.own_numbers("vision", self.stats), "")

    def test_goal_is_something_you_control(self):
        self.assertEqual(review.pick_goal("jungle")["key"], "obj_deaths")


class ClimbTest(unittest.TestCase):
    """LP после игры, стоп-правило и предупреждение в очереди."""

    def setUp(self):
        self.srv = FakeClient()
        self.lcu = lcu.LCU()
        self.lcu.use(self.srv.url, "x")
        self.said = []
        self.srv.routes[("GET", "/lol-ranked/v1/current-ranked-stats")] = {"queueMap": {"RANKED_SOLO_5x5": {
            "tier": "DIAMOND", "division": "I", "leaguePoints": 72, "wins": 60, "losses": 41}}}

    def tearDown(self):
        self.srv.close()

    def games(self, *wins, ago=600):
        """Последние игры подряд; последняя закончилась ago секунд назад."""
        end = time.time() - ago
        reset_history([record(i + 1, "Master Yi", w, ts=int((end - (len(wins) - i) * 2000) * 1000), mins=30)
                       for i, w in enumerate(wins)])
        return len(wins)

    def note(self, game_id, delta):
        self.srv.routes[("GET", "/lol-ranked/v1/current-lp-change-notification")] = {
            "gameId": game_id, "leaguePointsDelta": delta, "queueType": "RANKED_SOLO_5x5"}

    def test_lp_change_from_client(self):
        n = self.games(True, True)
        self.note(n, 21)
        climb.after_game(self.lcu, n, self.said.append)
        self.assertIn("Diamond I 72 LP (+21 за игру)", self.said[0])
        self.assertEqual(history.load()[-1]["dlp"], 21)
        self.assertEqual(climb.lp_per_game(history.load()), ([21], []))

    def test_foreign_or_odd_notification_is_ignored(self):
        n = self.games(True)
        for args in ((777, 21), (n, -18)):      # другая игра; победа не может отнять LP
            self.note(*args)
            climb.after_game(self.lcu, n, self.said.append)
            self.assertNotIn("dlp", history.load()[-1])

    def test_difference_between_neighbour_games(self):
        n = self.games(True, False)
        history.update(1, lp=-4, rg=100, rank="Diamond I 96 LP")
        climb.after_game(self.lcu, n, self.said.append)
        self.assertIn("(-24 за игру)", self.said[0])

    def test_stop_after_two_losses(self):
        n = self.games(True, False, False)
        climb.after_game(self.lcu, n, self.said.append)
        self.assertTrue(any("СТОП" in t for t in self.said), self.said)
        n = self.games(False, False, True)
        self.said.clear()
        climb.after_game(self.lcu, n, self.said.append)
        self.assertFalse(any("СТОП" in t for t in self.said), self.said)

    def test_warning_when_queueing_after_losses(self):
        self.games(True, False, False)
        climb.queue_warning(self.said.append)
        self.assertTrue(self.said)
        self.said.clear()
        self.games(True, False, True)
        climb.queue_warning(self.said.append)
        self.assertEqual(self.said, [])


class ReportTest(unittest.TestCase):
    def test_page(self):
        import report
        use_fakes()
        reset_history([record(i, "Master Yi", i % 2 == 0, foes=cid("Yone", "Lee Sin")) for i in range(30)])
        path = report.build(os.path.join(TMP, "r.html"), rank="</script><b>")
        with open(path, encoding="utf-8") as f:
            page = f.read()
        self.assertNotIn("/*DATA*/null", page)
        self.assertEqual(page.count("</script>"), 1)
        self.assertIn('"c":"Master Yi"', page)


if __name__ == "__main__":
    unittest.main()
