"""
Запись в клиент League: страница рун, набор предметов для магазина, заклинания призывателя.
"""
import json
import os
import shutil
import time

from builds import PAGE_NAME, build_item_set
from sources import ddragon
from util import HERE, log

OLD_PAGE_PREFIX = "Coachless"      # так назывались страницы в прошлой версии скрипта
ITEMSET_UID_PREFIX = "coachless-"  # внутренняя метка наших старых наборов (в игре не видна)
SHARD_TENACITY = 5013
SHARD_ROWS = ((5008, 5005, 5007), (5008, 5010, 5001), (5011, 5013, 5001))   # допустимые осколки по рядам
SMITE, FLASH = 11, 4
SPELL_NAMES = {1: "Cleanse", 3: "Exhaust", 4: "Flash", 6: "Ghost", 7: "Heal", 11: "Smite", 12: "Teleport",
               14: "Ignite", 21: "Barrier"}
# чем заменить Smite не в лесу, если OP.GG не подсказал: топ, мид — Teleport, стрелок — Barrier, саппорт — Ignite
SPELL_DEFAULT = {0: 12, 2: 12, 3: 21, 4: 14}

_summoner = {}
_install = {}


def summoner_id(lcu):
    if "id" not in _summoner:
        st, me = lcu.get("/lol-summoner/v1/current-summoner")
        if st != 200:
            raise RuntimeError("не удалось получить профиль призывателя")
        _summoner["id"] = me["summonerId"]
    return _summoner["id"]


def my_puuid(lcu):
    if "puuid" not in _summoner:
        st, me = lcu.get("/lol-summoner/v1/current-summoner")
        if st != 200:
            return None
        _summoner["puuid"] = me.get("puuid")
    return _summoner["puuid"]


def forget_summoner():
    """Клиент перезапущен — мог смениться аккаунт или папка игры."""
    _summoner.clear()
    _install.clear()


# ---------------------------------------------------------------- руны

def page_title(champ_name):
    return f"{PAGE_NAME} - {champ_name}"[:25]


def fix_shards(shards):
    """Осколок, которого нет в своём ряду (устаревшие данные), заменяет на первый допустимый."""
    shards = list(shards)[:3] + [0] * (3 - len(shards))
    return [s if s in row else row[0] for s, row in zip(shards, SHARD_ROWS)]


def target_page(pages):
    """Куда писать руны: наша страница, если она уже есть, иначе первая из изменяемых."""
    custom = sorted((p for p in pages if p.get("isEditable") and p.get("isDeletable")),
                    key=lambda p: p.get("order", 0))
    ours = next((p for p in custom if p.get("name", "").startswith(PAGE_NAME)), None)
    return ours or (custom[0] if custom else None), custom


def apply_runes(lcu, build, champ_name, threats=()):
    """Записывает руны в страницу «Meta Build» (если её нет — в первую) и делает её активной."""
    runes = build["runes"]
    shards = fix_shards(runes["selectedShards"])
    if "cc" in threats:
        shards[2] = SHARD_TENACITY  # нижний ряд: стойкость и сопротивление замедлению
    page = {
        "name": page_title(champ_name),
        "primaryStyleId": runes["primaryTree"],
        "subStyleId": runes["secondaryTree"],
        "selectedPerkIds": list(runes["selectedRunes"]) + shards,
        "current": True,
    }
    st, pages = lcu.get("/lol-perks/v1/pages")
    target, custom = target_page(pages if st == 200 and isinstance(pages, list) else [])
    # Старые страницы прошлых версий скрипта больше не нужны — удаляем.
    for p in custom:
        if p is not target and p.get("name", "").startswith(OLD_PAGE_PREFIX):
            lcu.request("DELETE", f"/lol-perks/v1/pages/{p['id']}")

    if target:
        st, res = lcu.request("PUT", f"/lol-perks/v1/pages/{target['id']}",
                              {**target, **page, "id": target["id"], "order": target.get("order", 0)})
        if st not in (200, 201, 204):
            log(f"  ! Не удалось перезаписать страницу рун ({st}): {res}")
            return False
        lcu.request("PUT", "/lol-perks/v1/currentpage", target["id"])
    else:
        st, res = lcu.request("POST", "/lol-perks/v1/pages", page)
        if st not in (200, 201):
            log(f"  ! Руны не записаны ({st}): {res}")
            return False
    # клиент принимает и неполные страницы — проверяем, что в игру пойдут правильные руны
    st, cur = lcu.get("/lol-perks/v1/currentpage")
    if st == 200 and isinstance(cur, dict) and cur.get("isValid") is False:
        log("  ! Клиент считает страницу рун неполной — проверь руны вручную.")
        return False
    return True


# ---------------------------------------------------------------- заклинания призывателя

def wanted_spells(current, role, recommended=()):
    """(spell1, spell2) с исправлением или None, если менять нечего. Меняем только явную ошибку:
    лес без Smite или Smite не в лесу. Flash остаётся на своей клавише."""
    if role not in (0, 1, 2, 3, 4) or len(current) != 2:
        return None
    a, b = current
    if role == 1:
        if SMITE in (a, b):
            return None
        return (a, SMITE) if a == FLASH else (SMITE, b)
    if SMITE not in (a, b):
        return None
    other = b if a == SMITE else a
    new = next((s for s in recommended if s not in (SMITE, other)), None)
    if new is None:
        new = SPELL_DEFAULT[role] if SPELL_DEFAULT[role] != other else FLASH
    return (new, b) if a == SMITE else (a, new)


def fix_spells(lcu, current, role, recommended=()):
    """Исправляет заклинания в выборе чемпиона. Возвращает названия новых заклинаний или None."""
    new = wanted_spells(current, role, recommended)
    if not new:
        return None
    st, res = lcu.request("PATCH", "/lol-champ-select/v1/session/my-selection",
                          {"spell1Id": new[0], "spell2Id": new[1]})
    if st not in (200, 201, 204):
        log(f"  ! Заклинания не подходят роли, но поменять не удалось ({st}) — проверь их вручную.")
        return None
    return " + ".join(SPELL_NAMES.get(s, str(s)) for s in new)


# ---------------------------------------------------------------- набор предметов

SET_FILE = "MetaBuild.json"   # наш файл в Config/Champions/<чемпион>/Recommended/
BACKUP_DIR = os.path.join(HERE, "backup")


def game_config_dir(lcu):
    if "dir" not in _install:
        st, d = lcu.get("/data-store/v1/install-dir")
        if st != 200 or not isinstance(d, str):
            return None
        _install["dir"] = os.path.join(d, "Config")
    return _install["dir"]


def _read_json(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def foreign_priority_sets(cfg, alias=None):
    """Наборы других программ с флагом priority: [(путь, название)]. Глобальные открываются
    в магазине у всех чемпионов и перебивают наш (так делает, например, OP.GG)."""
    folders = [os.path.join(cfg, "Global", "Recommended")]
    if alias:
        folders.append(os.path.join(cfg, "Champions", alias, "Recommended"))
    found = []
    for folder in folders:
        for f in os.listdir(folder) if os.path.isdir(folder) else []:
            if f == SET_FILE or not f.lower().endswith(".json"):
                continue
            d = _read_json(os.path.join(folder, f))
            if d and d.get("priority"):
                found.append((os.path.join(folder, f), d.get("title") or f))
    return found


def demote_foreign_sets(cfg, alias=None):
    """Снимает с чужих наборов флаг priority: они остаются в списке магазина, но первым
    открывается наш. Исходный файл сохраняется в backup. Возвращает названия наборов."""
    done = []
    for path, title in foreign_priority_sets(cfg, alias):
        try:
            os.makedirs(BACKUP_DIR, exist_ok=True)
            copy = os.path.join(BACKUP_DIR, "foreign-set " + os.path.basename(path))
            if not os.path.exists(copy):
                shutil.copy2(path, copy)
            d = _read_json(path)
            d["priority"] = False
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(path + ".tmp", path)
            done.append(title)
        except (OSError, TypeError) as e:
            log(f"  ! Чужой набор «{title}» перебивает наш в магазине, а изменить его не удалось ({e}). "
                f"Удали файл {path}")
    return done


def write_set_file(cfg, champ_alias, new_set):
    """Пишет набор файлом с флагом priority — так игра сразу открывает его в магазине.
    Наборы через API клиента такой флаг теряют. Наши файлы у других чемпионов удаляет."""
    data = {
        "title": new_set["title"], "type": "custom", "map": "any", "mode": "any",
        "priority": True, "sortrank": 0,
        "blocks": [{"type": b["type"], "hideIfSummonerSpell": "", "showIfSummonerSpell": "",
                    "items": b["items"]} for b in new_set["blocks"]],
    }
    root = os.path.join(cfg, "Champions")
    for champ in os.listdir(root) if os.path.isdir(root) else []:
        folder = os.path.join(root, champ, "Recommended")
        f = os.path.join(folder, SET_FILE)
        if champ != champ_alias and os.path.isfile(f):
            os.remove(f)
        # копии наших старых наборов, которые клиент раньше выкладывал для игры (RIOT_ItemSet_N.json)
        for name in os.listdir(folder) if os.path.isdir(folder) else []:
            if name.startswith("RIOT_ItemSet_") and name.endswith(".json"):
                title = (_read_json(os.path.join(folder, name)) or {}).get("title") or ""
                if title.startswith(PAGE_NAME) or title.startswith(OLD_PAGE_PREFIX):
                    os.remove(os.path.join(folder, name))
    folder = os.path.join(root, champ_alias, "Recommended")
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, SET_FILE + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, os.path.join(folder, SET_FILE))  # игра не увидит недописанный файл


def _is_ours(s):
    title = s.get("title") or ""
    return (str(s.get("uid", "")).startswith(ITEMSET_UID_PREFIX)
            or title.startswith(PAGE_NAME) or title.startswith(OLD_PAGE_PREFIX))


def apply_item_set(lcu, build, champion_id, champ_name, role, threats=(), my_class="ad", lane=None,
                   enemy_magic=0.5, plan=None, fix_foreign=True):
    new_set = build_item_set(build, champion_id, champ_name, role, threats, my_class, lane, enemy_magic, plan)

    # 1) основной способ — файл с priority (набор сразу открыт в магазине)
    cfg, alias = game_config_dir(lcu), (ddragon()["champs"].get(champion_id) or {}).get("id")
    written = False
    if cfg and alias:
        if fix_foreign:
            for title in demote_foreign_sets(cfg, alias):
                log(f"  Чужой набор «{title}» больше не перебивает наш в магазине (копия — в папке backup).")
        try:
            write_set_file(cfg, alias, new_set)
            written = True
        except OSError as e:
            log(f"  ! Не удалось записать набор в папку игры ({e}) — пишу через клиент")

    # 2) наборы в клиенте: свои убираем (иначе в игре будет два одинаковых),
    #    а если файл записать не вышло — используем клиент, как раньше
    path = f"/lol-item-sets/v1/item-sets/{summoner_id(lcu)}/sets"
    st, data = lcu.get(path)
    if st != 200 or not isinstance(data, dict):
        if not written:
            log(f"  ! Не удалось прочитать наборы предметов ({st})")
        return written
    old = data.get("itemSets") or []
    others = [s for s in old if not _is_ours(s)]
    if written:
        if len(others) == len(old):
            return True
        data["itemSets"] = others
    else:
        data["itemSets"] = [new_set] + others
    for i, s in enumerate(others, start=1):
        s["sortrank"] = i
    data["timestamp"] = int(time.time() * 1000)
    st, res = lcu.request("PUT", path, data)
    if st in (200, 201, 204) or written:
        return True   # файл записан — набор в игре будет, даже если старый из клиента убрать не вышло
    log(f"  ! Предметы не записаны ({st}): {res}")
    return False
