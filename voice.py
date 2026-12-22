"""
Голос для подсказок в игре — встроенный синтезатор речи Windows (SAPI).

Работает прямо внутри программы через ctypes: не нужны ни PowerShell, ни сторонние библиотеки.
Русский текст читает русский голос (Microsoft Irina), английские названия предметов — английский.
"""
import ctypes
import queue
import sys
import threading
import time

SVSF_IS_XML = 8
_XML = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}


def esc(text):
    return "".join(_XML.get(c, c) for c in str(text))


def en(text):
    """Английское название внутри русской фразы."""
    return f"\x01{text}\x02"


def plain(text):
    """Текст фразы для окна — без пометок языка."""
    return text.replace("\x01", "").replace("\x02", "")


def to_xml(text):
    body = esc(text).replace("\x01", '<lang langid="409">').replace("\x02", "</lang>")
    return f'<lang langid="419">{body}</lang>'


class _Sapi:
    """Минимальная обёртка над ISpVoice. Создаётся и используется в одном потоке."""

    def __init__(self, volume, rate):
        from ctypes import wintypes as w
        ole = ctypes.OleDLL("ole32")

        class GUID(ctypes.Structure):
            _fields_ = [("a", w.DWORD), ("b", w.WORD), ("c", w.WORD), ("d", ctypes.c_ubyte * 8)]

        def guid(s):
            g = GUID()
            ole.CLSIDFromString(ctypes.c_wchar_p(s), ctypes.byref(g))
            return g

        ole.CoInitializeEx(None, 0)
        self.p = ctypes.c_void_p()
        ole.CoCreateInstance(ctypes.byref(guid("{96749377-3391-11D2-9EE3-00C04F797396}")), None, 23,
                             ctypes.byref(guid("{6C44DF74-72B9-4992-A1EC-EF996E0422D4}")), ctypes.byref(self.p))
        vt = ctypes.cast(ctypes.cast(self.p, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))

        def method(n, *args):   # номер метода в таблице ISpVoice
            return ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *args)(vt[n])

        self._output = method(13, ctypes.c_void_p, w.BOOL)
        self._speak = method(20, ctypes.c_wchar_p, w.DWORD, ctypes.POINTER(w.ULONG))
        method(28, ctypes.c_long)(self.p, max(-10, min(10, int(rate))))
        method(30, ctypes.c_ushort)(self.p, max(0, min(100, int(volume))))

    def speak(self, text):
        try:   # каждый раз берём текущее устройство Windows: наушники могли подключить уже после запуска
            self._output(self.p, None, True)
        except OSError:
            pass
        self._speak(self.p, to_xml(text), SVSF_IS_XML, None)


class Voice:
    """Очередь фраз: говорит по одной, устаревшие (не успели прозвучать) пропускает."""

    def __init__(self, enabled=True, volume=75, rate=1, log=None):
        self.enabled = bool(enabled) and sys.platform == "win32"
        self.volume, self.rate, self.log = volume, rate, log
        self.q = queue.PriorityQueue()
        self._n = 0
        self._busy = threading.Event()   # есть непроизнесённые фразы
        self._thread = None

    def say(self, text, priority=5, ttl=12):
        """priority: меньше — важнее. ttl: через сколько секунд фраза уже не нужна."""
        if not self.enabled:
            return
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        self._n += 1
        self._busy.set()
        self.q.put((priority, self._n, time.monotonic() + ttl, text))

    def wait(self, timeout=10):
        """Ждёт, пока прозвучит всё, что в очереди."""
        end = time.monotonic() + timeout
        while self._busy.is_set() and self.enabled and time.monotonic() < end:
            time.sleep(0.05)

    def _run(self):
        try:
            sapi = _Sapi(self.volume, self.rate)
        except Exception as e:   # нет синтезатора речи — работаем молча
            self.enabled = False
            if self.log:
                self.log(f"  ! Голос недоступен ({e}) — подсказки будут только в окне.")
            return
        while True:
            if self.q.empty():
                self._busy.clear()
            _, _, until, text = self.q.get()
            self._busy.set()
            if time.monotonic() > until:
                continue
            try:
                sapi.speak(text)
            except Exception as e:
                if self.log:
                    self.log(f"  ! Не удалось произнести фразу: {e}")
