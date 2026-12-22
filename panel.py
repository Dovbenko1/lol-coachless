"""
Окно рядом с клиентом League: пики, баны, билд и разбор матча.

Появляется в выборе чемпиона и после игры, во время игры прячется. Не забирает фокус у клиента,
его можно перетащить мышью; крестик прячет окно до следующего выбора чемпиона.
Вся логика — в основном потоке программы, сюда приходят только готовые данные (post).
"""
import ctypes
import queue
import sys
import tkinter as tk
from tkinter import font as tkfont

from sources import ROLE_NAMES, champ_name, ddragon

BG, HEAD, TEXT, MUTED = "#10161d", "#182029", "#e8eef4", "#93a1af"
ACCENT, GOOD, WARN, BAD = "#4fd1c5", "#7ee2a8", "#fbc66b", "#ff8f8f"
WIDTH = 330              # логических пикселей (умножается на масштаб экрана)
RESULT_SHOW = 120_000    # сколько миллисекунд показывать разбор после игры


if sys.platform == "win32":
    _user = ctypes.windll.user32
    for _f in (_user.FindWindowW, _user.GetParent, _user.GetForegroundWindow):
        _f.restype = ctypes.c_void_p
    _user.GetParent.argtypes = _user.IsWindowVisible.argtypes = _user.IsIconic.argtypes = [ctypes.c_void_p]
    _user.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    _user.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _user.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
    _user.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _user.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _user.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p] + [ctypes.c_int] * 4 + [ctypes.c_uint]


def _client_rect():
    """Рамка окна клиента League или None."""
    user = ctypes.windll.user32
    hwnd = user.FindWindowW("RCLIENT", None)
    if not hwnd or not user.IsWindowVisible(hwnd) or user.IsIconic(hwnd):
        return None

    class RECT(ctypes.Structure):
        _fields_ = [(n, ctypes.c_long) for n in ("left", "top", "right", "bottom")]
    r = RECT()
    return (r.left, r.top, r.right, r.bottom) if user.GetWindowRect(hwnd, ctypes.byref(r)) else None


class Panel:
    def __init__(self, cfg):
        self.cfg = cfg
        if sys.platform == "win32":
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)   # чёткий текст при масштабе 125%
            except (AttributeError, OSError):
                pass
        self.q = queue.Queue()
        self.root = tk.Tk()
        self.root.withdraw()
        self.visible = False
        self.hwnd = 0
        self.k = self.root.winfo_fpixels("1i") / 96
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True, "-alpha", 0.96)
        self.root.configure(bg=BG)
        self.root.report_callback_exception = self._callback_error
        self.moved = None          # куда пользователь перетащил окно
        self.hidden = False        # закрыл крестиком — не показываем до следующего выбора
        self.data = {}
        self.timer = None
        self._widgets()
        self._prepare()

    def _widgets(self):
        px = lambda n: int(n * self.k)
        head = tk.Frame(self.root, bg=HEAD)
        head.pack(fill="x")
        self.title = tk.Label(head, text="Meta Build", bg=HEAD, fg=ACCENT, font=("Segoe UI Semibold", 11),
                              padx=px(10), pady=px(6))
        self.title.pack(side="left")
        close = tk.Label(head, text="✕", bg=HEAD, fg=MUTED, font=("Segoe UI", 11), padx=px(12), pady=px(4),
                         cursor="hand2")
        close.pack(side="right")
        close.bind("<Button-1>", lambda e: self._close())
        for w in (head, self.title):
            w.bind("<ButtonPress-1>", self._grab)
            w.bind("<B1-Motion>", self._drag)
        self.text = tk.Text(self.root, bg=BG, fg=TEXT, bd=0, highlightthickness=0, wrap="word", cursor="arrow",
                            padx=px(12), pady=px(8), font=("Segoe UI", 10), spacing3=px(2), width=10, height=1)
        self.text.pack(fill="both", expand=True)
        self.text.bind("<Button-1>", lambda e: "break")
        big = tkfont.Font(family="Segoe UI Semibold", size=11)
        tag = self.text.tag_configure
        tag("h", foreground=MUTED, font=("Segoe UI Semibold", 9), spacing1=px(8), spacing3=px(3))
        tag("name", foreground=TEXT, font=big)
        tag("pct", foreground=ACCENT, font=big)
        tag("muted", foreground=MUTED, font=("Segoe UI", 9))
        tag("good", foreground=GOOD)
        tag("warn", foreground=WARN)
        tag("bad", foreground=BAD)
        tag("item", foreground=TEXT)
        self.text.configure(state="disabled")

    # ---- из других потоков

    def post(self, kind, data=None):
        self.q.put((kind, data))

    # ---- окно

    def _callback_error(self, exc, val, tb):
        if issubclass(exc, KeyboardInterrupt):
            self.root.quit()
            return
        from util import log_error
        log_error("панель", val.with_traceback(tb))

    def _grab(self, e):
        self._at = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())

    def _drag(self, e):
        self.moved = (e.x_root - self._at[0], e.y_root - self._at[1])
        self.root.geometry(f"+{self.moved[0]}+{self.moved[1]}")

    def _close(self):
        self.hidden = True
        self._hide()

    def _prepare(self):
        """Создаёт окно один раз за пределами экрана и делает его неактивируемым: дальше оно
        появляется и прячется средствами Windows, не забирая фокус у клиента или игры."""
        if sys.platform != "win32":
            return
        user = ctypes.windll.user32
        before = user.GetForegroundWindow()
        self.root.geometry(f"{int(WIDTH * self.k)}x300+-3000+-3000")   # сразу нужная ширина: по ней считается высота
        self.root.deiconify()
        self.root.update()
        self.hwnd = user.GetParent(self.root.winfo_id()) or self.root.winfo_id()
        style = user.GetWindowLongW(self.hwnd, -20)
        user.SetWindowLongW(self.hwnd, -20, style | 0x08000000 | 0x00000080)   # NOACTIVATE | TOOLWINDOW
        user.ShowWindow(self.hwnd, 0)
        if before:
            user.SetForegroundWindow(before)

    def _hide(self):
        self.visible = False
        if self.hwnd:
            ctypes.windll.user32.ShowWindow(self.hwnd, 0)
        else:
            self.root.withdraw()

    def _reveal(self):
        self.visible = True
        if self.hwnd:   # поверх всех окон; NOACTIVATE | SHOWWINDOW
            ctypes.windll.user32.SetWindowPos(self.hwnd, -1, *self.rect, 0x0010 | 0x0040)
        else:
            self.root.deiconify()

    def _place(self):
        w = int(WIDTH * self.k)
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        lines = self.text.count("1.0", "end", "update", "ypixels")   # update: иначе высота ещё не посчитана
        body = (lines[0] if isinstance(lines, tuple) else lines or 0) + int(22 * self.k)
        h = min(body + self.title.winfo_reqheight(), sh - int(60 * self.k))
        if self.moved:
            x, y = self.moved
        else:
            r = _client_rect() if sys.platform == "win32" else None
            if r and r[2] + w <= sw:        # справа от клиента есть место
                x, y = r[2], r[1]
            elif r and r[0] >= w:           # слева
                x, y = r[0] - w, r[1]
            else:
                x, y = sw - w - int(6 * self.k), int(40 * self.k)
        x, y = max(0, min(x, sw - w)), max(0, min(y, sh - h))
        self.rect = (x, y, w, h)
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _show(self, parts, title=None):
        self.title.configure(text=title or "Meta Build")
        t = self.text
        t.configure(state="normal")
        t.delete("1.0", "end")
        for text, tag in parts:
            t.insert("end", text, tag)
        t.configure(state="disabled")
        if self.hidden:
            return
        self._place()
        self._reveal()

    # ---- что показывать

    def _pump(self):
        self.root.after(200, self._pump)   # сначала следующий опрос: ошибка отрисовки не остановит панель
        changed = None
        while True:
            try:
                kind, data = self.q.get_nowait()
            except queue.Empty:
                break
            changed = self._take(kind, data) or changed
        if changed:
            getattr(self, "_draw_" + changed)()

    def _take(self, kind, data):
        if self.timer and kind in ("draft", "build", "game", "result"):
            self.root.after_cancel(self.timer)
            self.timer = None
        if kind in ("draft", "build", "goal"):
            if not self.data.get("select"):
                self.data = {"select": True}
                self.hidden = False
            self.data[kind] = data
            return "select"
        if kind == "result":
            self.data = {"result": data}
            self.hidden = False
            return "result"
        if kind == "alert":
            if not (self.data.get("result") or self.data.get("select")):
                self.data = {"result": None}
                self.hidden = False
            self.data.setdefault("alerts", []).append(data)
            return "result" if "result" in self.data else "select"
        if kind in ("game", "status"):
            self.data = {}
            self._hide()
        if kind == "idle" and self.data.get("select"):
            self.data = {}
            self._hide()
        return None

    def _draw_select(self):
        d, parts = self.data, []
        tips, b = d.get("draft") or {}, d.get("build")
        rows = 3 if b else 4      # вместе с билдом список короче, чтобы окно помещалось на экран
        for a in d.get("alerts") or []:
            parts.append((a + "\n", "warn"))
        if tips.get("bans") and tips.get("ban_open"):
            parts.append(("ЗАБАНИТЬ\n", "h"))
            for x in tips["bans"][:rows]:
                parts += [(champ_name(x["cid"]), "name"), ("   " + ", ".join(x["why"][:1 if b else 2]) + "\n", "muted")]
        if tips.get("warn"):
            w = tips["warn"]
            parts.append((f"\n{champ_name(w['cid'])} сейчас слабее: оценка {100 * w['est']:.0f}% против "
                          f"{100 * w['best']['est']:.0f}% у {champ_name(w['best']['cid'])}\n", "warn"))
        if tips.get("picks") and tips.get("pick_open"):
            parts.append(("ЛУЧШИЕ ПИКИ\n", "h"))
            for p in tips["picks"][:rows]:
                r = p["rec"]
                rec = f"{r['wins']}-{r['games'] - r['wins']}" if r.get("games") else "не играл"
                parts += [(f"{100 * p['est']:.0f}%  ", "pct"), (champ_name(p["cid"]), "name"), (f"   {rec}\n", "muted")]
                if p["why"] and not b:
                    parts.append(("        " + "; ".join(p["why"][:2]) + "\n", "muted"))
        if b:
            parts += self._build_parts(b)
        if d.get("goal"):
            parts += [("ЦЕЛЬ НА ИГРУ\n", "h"), (d["goal"] + "\n", "good")]
        role = (b or {}).get("role", tips.get("role"))
        self._show(parts, "Meta Build" + (f" · {ROLE_NAMES[role]}" if role in ROLE_NAMES else ""))

    def _build_parts(self, b):
        items, plan = ddragon()["items"], b["plan"]
        nm = lambda ids, sep: sep.join(items.get(i, {}).get("name", str(i)) for i in ids)
        ok = all(b.get("ok") or (True,))
        parts = [(f"{b['name'].upper()} · {'РУНЫ И ПРЕДМЕТЫ В КЛИЕНТЕ' if ok else 'ЗАПИСАНО НЕ ВСЁ, СМ. КОНСОЛЬ'}\n", "h"),
                 (nm(plan["core"], "  →  ") + "\n", "name")]
        if plan["next"]:
            parts += [("дальше  ", "muted"), (nm(plan["next"][:3], " / ") + "\n", "item")]
        if plan["situational"]:
            parts += [("по ситуации  ", "muted"), (nm(plan["situational"][:3], ", ") + "\n", "item")]
        sk = b.get("skills") or {}
        if sk.get("max"):
            parts += [("прокачка  ", "muted"), (" > ".join(sk["max"]) +
                                                (f"   (старт {'-'.join(sk['order'][:3])})" if sk.get("order") else "") + "\n", "item")]
        lane = b.get("lane")
        if lane:
            mu = lane.get("mu")
            wr = f", побед {100 * mu['winrate']:.0f}%" if mu and not mu["few"] else ""
            parts += [("против  ", "muted"), (f"{lane['name']}{wr}\n", "item")]
        if b.get("spells_fixed"):
            parts.append((f"Заклинания поменял на {b['spells_fixed']}\n", "warn"))
        return parts

    def _draw_result(self):
        d, parts = self.data, []
        for a in d.get("alerts") or []:
            parts.append((a + "\n", "warn"))
        r = d.get("result")
        if r:
            win = r["win"]
            parts += [("ПОБЕДА  " if win else "ПОРАЖЕНИЕ  ", "good" if win else "bad"),
                      (f"{r['champ']}\n", "name"),
                      (f"{r['k']}/{r['d']}/{r['a']}   участие {r['kp']}%   фарм {r['cspm']:.1f}/мин   "
                       f"обзор {r['vpm']:.1f}/мин\n", "muted")]
            if r.get("gd10") is not None:
                parts.append((f"К 10-й минуте: {r['gd10']:+d} золота против {champ_name(r['opp'])}\n",
                              "good" if r["gd10"] >= 0 else "bad"))
            from review import PROBLEMS
            bad = [PROBLEMS[t][0] for t in r.get("tags", []) if t in PROBLEMS][:4]
            parts.append(("НАД ЧЕМ ПОРАБОТАТЬ\n", "h"))
            parts.append(((", ".join(bad) if bad else "явных слабых мест нет — чистая игра") + "\n", "item"))
        self._show(parts, "Meta Build · разбор" if r else "Meta Build")
        if self.timer:
            self.root.after_cancel(self.timer)
        self.timer = self.root.after(RESULT_SHOW, self._expire)

    def _expire(self):
        self.timer = None
        if "result" in self.data:
            self.data = {}
            self._hide()

    def run(self):
        self.root.after(100, self._pump)
        self.root.mainloop()
