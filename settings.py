"""
Настройки Meta Build. Лежат в settings.json рядом со скриптом; если файла нет — он создаётся
со значениями по умолчанию. Если строку удалить, вернётся значение по умолчанию.
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
FILE = os.path.join(HERE, "settings.json")

DEFAULTS = {
    # --- голос (выключен)
    "voice": False,          # говорить подсказки вслух в игре и в выборе чемпиона
    "voice_volume": 75,      # громкость голоса, 0–100
    "voice_rate": 1,         # скорость речи, от -5 (медленно) до 5 (быстро)
    "voice_draft": True,     # называть лучшие пики и баны в выборе чемпиона
    # --- о чём говорить в игре, если голос включён
    "say_objectives": True,  # дракон, личинки, Герольд, Барон — за минуту и за 25 секунд
    "say_gold": True,        # хватает золота на следующий предмет / пора на базу
    "say_wards": True,       # контрольный вард, смена тринкета на сканер
    "say_fed": True,         # раскормленный враг и чем от него защититься
    "say_tempo": True,       # вражеский лесник мёртв / мертвы трое — что забрать
    "say_coach": True,       # ранние смерти: пора играть безопаснее
    # --- выбор чемпиона
    "panel": True,           # окно поверх клиента с пиками, банами и билдом
    "draft": True,           # советы по пикам и банам
    "pool": {},              # свой пул, например {"jungle": ["Master Yi", "Bel'Veth"]}; пусто — из истории
    "never_ban": [],         # кого не предлагать банить
    "auto_spells": "fix",    # "fix" — менять заклинания, только если они не подходят роли
                             # (Smite не в лесу / лес без Smite), "off" — не трогать
    "fix_foreign_sets": True,  # снимать приоритет с чужих глобальных наборов (OP.GG) в магазине
}


def load(path=FILE, create=True):
    data = {}
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except FileNotFoundError:
        if create:
            try:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(DEFAULTS, f, ensure_ascii=False, indent=2)
            except OSError:
                pass
    except (OSError, ValueError) as e:
        print(f"settings.json не читается ({e}) — беру настройки по умолчанию.")
    out = dict(DEFAULTS)
    for k, v in data.items():
        # значение не того типа (например, "да" вместо true) не ломает программу
        if k in DEFAULTS and (isinstance(v, type(DEFAULTS[k]))
                              or (isinstance(DEFAULTS[k], int) and not isinstance(DEFAULTS[k], bool)
                                  and isinstance(v, (int, float)) and not isinstance(v, bool))):
            out[k] = v
    return out
