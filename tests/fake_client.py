"""Имитация клиента League и самой игры для тестов: обычный HTTP-сервер на этом компьютере."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def load(name):
    with open(os.path.join(DATA, name), encoding="utf-8") as f:
        return json.load(f)


class FakeClient:
    """routes: {(метод, путь без параметров): ответ или функция(тело) -> (код, ответ)}."""

    def __init__(self):
        self.routes, self.writes = {}, []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def handle_any(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                path = self.path.split("?")[0]
                if self.command != "GET":
                    fake.writes.append((self.command, path, body))
                r = fake.routes.get((self.command, path), (404, {"message": "нет"}))
                if callable(r):
                    r = r(body)
                code, data = r if isinstance(r, tuple) else (200, r)
                raw = b"" if data is None else json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            do_GET = do_PUT = do_POST = do_PATCH = do_DELETE = handle_any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def written(self, method, prefix):
        return [w for w in self.writes if w[0] == method and w[1].startswith(prefix)]


def session(me=0, role="jungle", enemies=(), allies=(), stage="pick", bans=(), spells=(4, 14), intent=0):
    """Состояние выбора чемпиона, как его отдаёт настоящий клиент: я — ячейка 1 синей команды.
    stage: "planning", "ban" или "pick"; me — чемпион подтверждён, intent — только наведён (в ячейке его ещё нет).
    На стадии планирования мой бан уже помечен как начатый."""
    team = [{"cellId": i, "championId": 0, "championPickIntent": 0, "assignedPosition": p}
            for i, p in enumerate(("top", role, "middle", "bottom", "utility"))]
    team[1].update(championId=me, championPickIntent=intent, spell1Id=spells[0], spell2Id=spells[1])
    for slot, c in zip((0, 2, 3, 4), allies):
        team[slot]["championId"] = c
    return {
        "localPlayerCellId": 1, "myTeam": team, "benchEnabled": False,
        "theirTeam": [{"cellId": 5 + i, "championId": c} for i, c in enumerate(enemies)],
        "bans": {"myTeamBans": list(bans), "theirTeamBans": []},
        "timer": {"phase": "PLANNING" if stage == "planning" else "BAN_PICK"},
        "actions": [[{"actorCellId": 1, "type": "ban", "completed": stage == "pick", "isInProgress": stage != "pick"}],
                    [{"actorCellId": 1, "type": "pick", "completed": bool(me),
                      "isInProgress": stage == "pick" and not me, "championId": me or intent}]],
    }
