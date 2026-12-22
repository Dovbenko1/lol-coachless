"""Общие мелочи: вывод в окно и в файл meta_build.log, склонения, время."""
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(HERE, "meta_build.log")
LOG_MAX = 400_000        # больше — старый файл уходит в meta_build.log.1
_lock = threading.Lock()

if sys.platform == "win32":
    os.system("")        # включает ANSI/UTF-8 вывод в консоли Windows
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _to_file(text):
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX:
            os.replace(LOG_FILE, LOG_FILE + ".1")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    except OSError:
        pass


def out(text=""):
    """Строка в окно и в файл журнала."""
    with _lock:
        try:
            print(text, flush=True)
        except (OSError, ValueError):   # окно закрыто или запущено без консоли
            pass
        _to_file(text)


def log(msg):
    out(time.strftime("[%H:%M:%S] ") + msg)


def log_error(where, exc):
    """Подробности сбоя — только в файл, в окно — короткая строка."""
    import traceback
    with _lock:
        _to_file(time.strftime("[%d.%m %H:%M:%S] ") + where + "\n"
                 + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))


def plural(n, one, few, many):
    """plural(42, "очко", "очка", "очков") -> "очка"."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def mmss(sec):
    return f"{int(sec) // 60}:{int(sec) % 60:02d}"


def write_atomic(path, text):
    """Пишет файл целиком: сбой посреди записи не оставит половину файла."""
    tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
