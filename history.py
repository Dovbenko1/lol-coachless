"""
История матчей (meta_build_history.json) и роли игроков.

Файл пишется целиком во временный и затем подменяется, поэтому сбой или закрытие окна
посреди записи его не портит. Все части программы меняют историю через этот модуль:
записи из разных потоков не затирают друг друга.
"""
import json
import os
import shutil
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
FILE = os.path.join(HERE, "meta_build_history.json")
MAX = 3000          # ~0.6 КБ на игру
VERSION = 2         # версия записи: старые записи пересчитываются, пока матч ещё есть в клиенте
SOLO = 420
KEEP = ("lp", "dlp", "rg", "rank", "live")   # это дописывают другие модули — при пересчёте не терять

_lock = threading.RLock()
_mem = {"sig": None, "data": []}


def _sig():
    st = os.stat(FILE)
    return FILE, st.st_mtime_ns, st.st_size


def load():
    """Список записей по времени (копия списка; сами записи не менять — только через update)."""
    with _lock:
        try:
            sig = _sig()
            if sig != _mem["sig"]:
                with open(FILE, encoding="utf-8") as f:
                    data = json.load(f)
                _mem.update(sig=sig, data=data if isinstance(data, list) else [])
        except FileNotFoundError:
            _mem.update(sig=None, data=[])
        except ValueError:   # файл испорчен: сохраняем его копию, чтобы новая запись не стёрла прошлое
            try:
                shutil.copy2(FILE, FILE + ".broken")
            except OSError:
                pass
            _mem.update(sig=sig, data=_mem["data"] if (_mem["sig"] or [None])[0] == FILE else [])
        except OSError:
            if (_mem["sig"] or [None])[0] != FILE:
                return []
        return list(_mem["data"])


def _write(data):
    data = sorted(data, key=lambda r: r.get("ts", 0))[-MAX:]
    tmp = FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, FILE)
        _mem.update(sig=_sig(), data=data)
    except OSError:
        pass


def backup_once(folder):
    """Копия истории перед первым пересчётом старых записей — на случай, если что-то пойдёт не так."""
    path = os.path.join(folder, "history-before-v2.json")
    if os.path.exists(path) or not any(r.get("v", 1) < VERSION for r in load()):
        return None
    try:
        os.makedirs(folder, exist_ok=True)
        shutil.copy2(FILE, path)
        return path
    except OSError:
        return None


def save_many(recs):
    """Добавляет или обновляет записи по id; LP и заметки из игры у старых записей сохраняются."""
    if not recs:
        return
    with _lock:
        by = {r.get("id"): r for r in load()}
        for rec in recs:
            old = by.get(rec["id"]) or {}
            by[rec["id"]] = {**{k: old[k] for k in KEEP if k in old}, **rec}
        _write(list(by.values()))


def update(game_id, **fields):
    """Дописывает поля в запись матча. Возвращает обновлённую запись или None."""
    with _lock:
        data = load()
        for n, r in enumerate(data):
            if r.get("id") == game_id:
                data[n] = {**r, **fields}
                _write(data)
                return data[n]
    return None


# ---------------------------------------------------------------- роли

# С сезона 2026 у каждой роли свой квест, и предмет квеста виден в данных матча (roleBoundItem).
# Проверено на 182 играх: в каждой команде ровно по одному игроку на роль.
QUEST = {1200: "top", 1220: "top", 1221: "top", 1222: "top",
         1204: "jungle", 1205: "jungle", 1209: "jungle", 1210: "jungle", 1211: "jungle",
         1201: "mid", 1206: "mid", 1202: "adc", 1207: "adc",
         1203: "support", 1208: "support", 2055: "support"}   # у саппорта в этом слоте контрольные варды
ORDER = ("top", "jungle", "mid", "adc", "support")
SMITE = 11


def quest_role(p):
    """Роль игрока по предмету квеста (у стрелка в этом слоте ботинки) или None."""
    if SMITE in (p.get("spell1Id"), p.get("spell2Id")):
        return "jungle"
    item = (p.get("stats") or {}).get("roleBoundItem") or 0
    return QUEST.get(item) or ("adc" if item else None)


def team_roles(team):
    """{participantId: роль}, если роли всей команды определились однозначно, иначе {}."""
    roles = {p["participantId"]: quest_role(p) for p in team}
    unknown = [k for k, r in roles.items() if r is None]
    free = [r for r in ORDER if r not in roles.values()]
    if len(unknown) == 1 and len(free) == 1:
        roles[unknown[0]] = free[0]
    return roles if len(team) == 5 and sorted(map(str, roles.values())) == sorted(ORDER) else {}
