"""
Подключение к локальному API клиента League (LCU) — быстро и почти без нагрузки.

  * порт и пароль берутся из lockfile клиента (раньше каждые 3 секунды запускался PowerShell);
  * старый lockfile от закрытого клиента распознаётся по номеру процесса;
  * соединение остаётся открытым между запросами: 1 мс вместо 24 мс на запрос.
"""
import base64
import ctypes
import http.client
import json
import os
import re
import ssl
import string
import subprocess
import sys
import threading
import time

WINDOWS = sys.platform == "win32"
CLIENT_EXE = "LeagueClient.exe"
CLIENT_UX_EXE = "LeagueClientUx.exe"
PRODUCT_YAML = (r"C:\ProgramData\Riot Games\Metadata\league_of_legends.live"
                r"\league_of_legends.live.product_settings.yaml")
INSTALLS_JSON = r"C:\ProgramData\Riot Games\RiotClientInstalls.json"
POWERSHELL_EVERY = 60    # запасной способ поиска клиента запускаем не чаще раза в минуту


# ---------------------------------------------------------------- процессы Windows

def _kernel32():
    from ctypes import wintypes as w
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = w.HANDLE
    k.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    k.GetExitCodeProcess.argtypes = (w.HANDLE, ctypes.POINTER(w.DWORD))
    k.QueryFullProcessImageNameW.argtypes = (w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD))
    k.CloseHandle.argtypes = (w.HANDLE,)
    k.CreateToolhelp32Snapshot.restype = w.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = (w.DWORD, w.DWORD)
    return k


def process_path(pid):
    """Путь к программе процесса; "" — процесс есть, но путь закрыт; None — такого процесса нет."""
    from ctypes import wintypes as w
    k = _kernel32()
    h = k.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return "" if ctypes.get_last_error() == 5 else None   # 5 — нет доступа, но процесс живой
    try:
        code = w.DWORD()
        if k.GetExitCodeProcess(h, ctypes.byref(code)) and code.value != 259:   # 259 — ещё работает
            return None
        buf, size = ctypes.create_unicode_buffer(1024), w.DWORD(1024)
        return buf.value if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) else ""
    finally:
        k.CloseHandle(h)


def find_process(exe):
    """Номер процесса по имени файла или None (снимок процессов — доли миллисекунды)."""
    from ctypes import wintypes as w

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", w.DWORD),
                    ("cntThreads", w.DWORD), ("th32ParentProcessID", w.DWORD),
                    ("pcPriClassBase", w.LONG), ("dwFlags", w.DWORD), ("szExeFile", w.WCHAR * 260)]

    k = _kernel32()
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = (w.HANDLE, ctypes.POINTER(Entry))
    snap = k.CreateToolhelp32Snapshot(2, 0)
    if not snap or snap == w.HANDLE(-1).value:
        return None
    try:
        e = Entry()
        e.dwSize = ctypes.sizeof(Entry)
        ok = k.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            if e.szExeFile.lower() == exe.lower():
                return e.th32ProcessID
            ok = k.Process32NextW(snap, ctypes.byref(e))
    finally:
        k.CloseHandle(snap)
    return None


# ---------------------------------------------------------------- поиск клиента

def parse_lockfile(text):
    """'LeagueClient:20108:62122:пароль:https' -> (pid, port, пароль) или None."""
    parts = text.strip().split(":")
    if len(parts) != 5 or not parts[1].isdigit() or not parts[2].isdigit():
        return None
    return int(parts[1]), parts[2], parts[3]


def install_dirs():
    """Возможные папки игры: сначала то, что записал сам Riot Client, потом обычные места."""
    dirs = []
    try:
        with open(PRODUCT_YAML, encoding="utf-8") as f:
            m = re.search(r'product_install_full_path:\s*"?([^"\n]+)', f.read())
        if m:
            dirs.append(m.group(1).strip())
    except OSError:
        pass
    try:
        with open(INSTALLS_JSON, encoding="utf-8") as f:
            dirs += list((json.load(f).get("associated_client") or {}))
    except (OSError, ValueError, AttributeError):
        pass
    if WINDOWS:
        dirs += [rf"{d}:\Riot Games\League of Legends" for d in string.ascii_uppercase[2:8]]
    else:
        dirs.append("/Applications/League of Legends.app/Contents/LoL")
    out = []
    for d in dirs:
        d = os.path.normpath(d)
        if d not in out:
            out.append(d)
    return out


class ClientClosed(ConnectionError):
    """Клиент League закрыт или перезапускается (обычные сбои сети и файлов — другие ошибки)."""


def actions(session):
    """Баны и пики из состояния выбора чемпиона одним списком."""
    return [a for g in session.get("actions") or [] for a in (g if isinstance(g, list) else [g])]


class LCU:
    def __init__(self):
        self.base = None
        self.auth = None
        self.ctx = ssl.create_default_context()   # у клиента самоподписанный сертификат на 127.0.0.1
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        self._local = threading.local()   # у каждого потока своё открытое соединение
        self._gen = 0
        self._dir = None
        self._ps_at = 0

    # ---- подключение

    def connect(self):
        port, token = self._find_credentials()
        if not port:
            self.base = None
            return False
        self.use(f"https://127.0.0.1:{port}", token)
        return True

    def use(self, base, token):
        self.base = base
        self.auth = "Basic " + base64.b64encode(f"riot:{token}".encode()).decode()
        self._gen += 1   # соединения со старым клиентом больше не годятся

    def _from_lockfile(self, folder):
        try:
            with open(os.path.join(folder, "lockfile"), encoding="utf-8") as f:
                parsed = parse_lockfile(f.read())
        except (OSError, UnicodeDecodeError):
            return None
        if not parsed:
            return None
        pid, port, token = parsed
        if WINDOWS:
            path = process_path(pid)
            if path is None or (path and os.path.basename(path).lower() != CLIENT_EXE.lower()):
                return None   # lockfile остался от закрытого клиента
        self._dir = folder
        return port, token

    def _find_credentials(self):
        for d in ([self._dir] if self._dir else []) + install_dirs():
            found = self._from_lockfile(d)
            if found:
                return found
        if not WINDOWS:
            return None, None
        # Нестандартная папка: ищем сам процесс клиента и берём lockfile рядом с ним.
        pid = find_process(CLIENT_UX_EXE)
        if not pid:
            return None, None
        path = process_path(pid)
        found = self._from_lockfile(os.path.dirname(path)) if path else None
        if found:
            return found
        return self._from_powershell()

    def _from_powershell(self):
        """Последний способ — аргументы процесса через PowerShell (медленно, поэтому редко)."""
        if time.time() - self._ps_at < POWERSHELL_EVERY:
            return None, None
        self._ps_at = time.time()
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"(Get-CimInstance Win32_Process -Filter \"Name='{CLIENT_UX_EXE}'\").CommandLine"],
                capture_output=True, text=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return None, None
        port = re.search(r"--app-port=(\d+)", out)
        token = re.search(r"--remoting-auth-token=([\w-]+)", out)
        return (port.group(1), token.group(1)) if port and token else (None, None)

    # ---- запросы

    def _conn(self, timeout):
        c = getattr(self._local, "conn", None)
        if c is None or self._local.gen != self._gen:
            if c is not None:
                c.close()
            scheme, host = self.base.split("://")
            c = (http.client.HTTPSConnection(host, timeout=timeout, context=self.ctx) if scheme == "https"
                 else http.client.HTTPConnection(host, timeout=timeout))
            self._local.conn, self._local.gen = c, self._gen
        c.timeout = timeout
        if c.sock is not None:
            try:
                c.sock.settimeout(timeout)
            except OSError:
                c.close()   # соединение уже мертво — следующий запрос откроет новое
        return c

    def request(self, method, path, body=None, timeout=10):
        """(код ответа, данные). Если клиент закрыт — ConnectionError / OSError."""
        if not self.base:
            raise ClientClosed("клиент League не найден")
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": self.auth, "Accept": "application/json", "Content-Type": "application/json"}
        for attempt in (0, 1):
            conn = self._conn(timeout)
            fresh = conn.sock is None
            try:
                conn.request(method, path, body=data, headers=headers)
                r = conn.getresponse()
                raw = r.read().decode("utf-8", "replace")
                status = r.status
                break
            except (http.client.HTTPException, OSError) as e:
                conn.close()
                # клиент мог закрыть простаивающее соединение — один раз повторяем на новом
                if attempt or fresh or isinstance(e, TimeoutError):
                    if isinstance(e, TimeoutError):
                        raise
                    raise ClientClosed(repr(e)) from e
        if not raw:
            return status, None
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, raw

    def get(self, path, timeout=10):
        return self.request("GET", path, timeout=timeout)
