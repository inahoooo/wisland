# -*- coding: utf-8 -*-
"""wisland 入口：创建服务、页面、灵动岛，把信号连成"活动"提示。"""
from __future__ import annotations

import os
import sys
import time
import traceback
import winreg
from pathlib import Path
from types import SimpleNamespace

from PySide6 import QtCore, QtGui, QtWidgets

from .core import bg
from .core.config import CONFIG_PATH, DATA_DIR, ROOT, cfg, expand

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


class Actions(QtCore.QObject):
    """跨页面的动作（热键 / 快捷按钮共用）。"""

    def __init__(self, ctx):
        super().__init__()
        self.ctx = ctx
        self._trans_req = -1
        self._trans_show_page = False

    def translate_clipboard(self, show_page: bool = False):
        text = QtGui.QGuiApplication.clipboard().text().strip()
        if not text:
            self.ctx.island.activity({"glyph": _G().TRANSLATE, "title": "剪贴板里没有文字"}, 2.0)
            return
        self.translate_text(text, show_page)

    def translate_text(self, text: str, show_page: bool = False):
        from .ui.theme import G
        text = text.strip()[:4000]
        if not text:
            return
        rid = self.ctx.translate.translate(text)
        self._trans_req = rid
        self._trans_show_page = show_page
        self.ctx.pages["trans"].start(text, rid)
        isl = self.ctx.island
        if show_page:
            isl.expand("trans")
        elif not isl.expanded:
            isl.activity({"glyph": G.TRANSLATE, "title": "翻译中…", "sub": text[:30]}, 20)

    def on_translated(self, rid: int, out: str):
        from .ui.theme import G
        isl = self.ctx.island
        if rid != self._trans_req or isl.expanded:
            return
        first = " ".join(out.split())
        isl.activity({"glyph": G.TRANSLATE, "title": first[:60], "sub": ""}, min(12.0, 3.5 + len(first) * 0.12))

    def on_trans_failed(self, rid: int, err: str):
        from .ui.theme import G
        if rid == self._trans_req and not self.ctx.island.expanded:
            self.ctx.island.activity({"glyph": G.TRANSLATE, "title": "翻译失败", "sub": err}, 4)


def _G():
    from .ui.theme import G
    return G


def _registered_autostart() -> str:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return winreg.QueryValueEx(k, "wisland")[0]
    except OSError:
        return ""


def autostart_enabled() -> bool:
    return _registered_autostart().casefold() == _autostart_cmd().casefold()


def _autostart_cmd() -> str:
    pyw = ROOT / "runtime" / "pythonw.exe"
    if pyw.is_file():
        return f'"{pyw}" -B "{ROOT / "run.pyw"}"'
    wscript = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "wscript.exe")
    return f'"{wscript}" "{ROOT / "wisland.vbs"}"'


def fix_autostart():
    """旧版本直接用 .venv/Scripts/pythonw.exe 自启：在 uv 创建的环境里会弹出终端窗口，
    关掉窗口灵动岛也会退出。检测到旧的命令就改成通过 wisland.vbs 启动。"""
    cur = _registered_autostart().casefold()
    old_python = str(ROOT / ".venv" / "Scripts" / "pythonw.exe").casefold()
    if old_python in cur and str(ROOT / "run.pyw").casefold() in cur:
        try:
            set_autostart(True)
        except OSError:
            pass


def set_autostart(on: bool):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, "wisland", 0, winreg.REG_SZ, _autostart_cmd())
        elif _registered_autostart():
            # 不能只判断 autostart_enabled()：它要求注册的命令与当前版本一致。
            # 从安装版换成源码版（或反过来）之后，注册项指向旧路径、autostart_enabled()
            # 返回 False，菜单显示「未勾选」，可开机时那条旧命令照样会跑。
            # 只要注册项还在，关掉就该删掉它。
            try:
                winreg.DeleteValue(k, "wisland")
            except OSError:
                pass


# ================================================================ 单实例锁
# 只用 QLockFile 是不够的：它只能回答「锁文件在不在」，不能回答「那个进程还活着吗」。
# 进程若是被外因弄死（实测过：进程 45 线程活着，但岛窗口被销毁，锁仍被它持有），
# 之后每次启动都只会打印「wisland 已在运行」然后退出，用户看到的就是双击毫无反应。
# 所以锁里要同时记录 pid 和窗口句柄，重建时据此判断：
#   pid 还在 且 岛窗口还在 → 真的是重复启动，退出
#   pid 还在 但 岛窗口没了 → 空转的僵尸，杀掉它抢锁
#   pid 不在了            → 陈旧锁，直接抢
def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.OpenProcess(0x1000, False, int(pid))     # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return True
            return code.value == 259                        # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return False


def _hwnd_file(lock) -> Path:
    """hwnd 记录文件跟着锁文件走，保证两者永远指向同一个实例（测试时可以把锁换到临时目录）。"""
    return Path(lock.fileName()).with_suffix(".hwnd")


def _lock_holder(lock) -> tuple[int, int]:
    """读锁持有者的 (pid, 岛窗口句柄)。
    pid 在 QLockFile 的锁文件第 1 行；hwnd 单独记在旁挂的 .hwnd 文件里，
    不去动 QLockFile 自己的格式（它靠行数校验锁的有效性，多加行会被当成损坏锁）。"""
    pid = 0
    try:
        lines = Path(lock.fileName()).read_text(encoding="utf-8").splitlines()
        if lines and lines[0].strip().isdigit():
            pid = int(lines[0].strip())
    except OSError:
        pass
    hwnd = 0
    try:
        hwnd = int(_hwnd_file(lock).read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        pass
    return pid, hwnd


def _acquire_lock(lock) -> bool:
    """抢单实例锁。抢不到时判断持有者是不是已成僵尸（pid 在但窗口没了）。"""
    if lock.tryLock(100):
        return True
    pid, hwnd = _lock_holder(lock)
    if not _pid_alive(pid):
        print(f"检测到陈旧锁（pid {pid} 已不存在），清理后继续")
    else:
        if hwnd and _window_exists(hwnd):
            print("wisland 已在运行（已把现有的灵动岛提到最前）")
            _nudge_existing(hwnd)
            return False
        # pid 活着但拿不出岛窗口 —— 空转的僵尸实例，谁也用不了它
        print(f"检测到空转实例（pid {pid} 还活着但岛窗口 {hwnd} 已不存在），终止它并接管")
        _kill_pid(pid)
    for _ in range(20):
        try:
            Path(lock.fileName()).unlink()
        except OSError:
            pass
        time.sleep(0.05)
        if lock.tryLock(100):
            return True
    print("wisland 已在运行（锁被占用且无法接管）")
    return False


def _window_visible(hwnd: int) -> bool:
    try:
        import ctypes
        return bool(ctypes.WinDLL("user32", use_last_error=True).IsWindowVisible(int(hwnd)))
    except Exception:  # noqa: BLE001
        return False


def _window_exists(hwnd: int) -> bool:
    try:
        import ctypes
        return bool(ctypes.WinDLL("user32", use_last_error=True).IsWindow(int(hwnd)))
    except Exception:  # noqa: BLE001
        return False


def _kill_pid(pid: int) -> None:
    if pid <= 0 or pid == os.getpid():
        return
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.OpenProcess(0x0001, False, int(pid))         # PROCESS_TERMINATE
        if h:
            try:
                k32.TerminateProcess(h, 1)
            finally:
                k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        pass
    for _ in range(40):
        if not _pid_alive(pid):
            return
        time.sleep(0.05)


def _nudge_existing(hwnd: int) -> None:
    """已经有一个正常实例在跑：把它的岛提到最前，别让用户觉得「双击没反应」。
    岛带 WS_EX_NOACTIVATE，抢焦点会被系统拒绝，所以只做置顶。
    窗口若正被全屏自动隐藏，就不要强行显示 —— 那会破坏它自己的隐藏状态。"""
    try:
        import ctypes
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        if not u32.IsWindowVisible(int(hwnd)):
            return
        u32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        u32.SetWindowPos(int(hwnd), -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)   # HWND_TOPMOST
    except Exception:  # noqa: BLE001
        pass


def _island_alive(island) -> bool:
    """岛窗口还在不在、还可不可见。销毁和「被外力隐藏」都算不正常 —— 后者同样救不回来：
    quitOnLastWindowClosed=False，窗口一旦隐藏就没人再把它显示出来，托盘图标也没有，
    用户只能看到「有进程、但什么都没有」。全屏自动隐藏是唯一合法的隐藏态。

    用原生 IsWindowVisible 而不是 Qt 的 isVisible()：后者只看 Qt 自己的状态标志，
    窗口被外部 ShowWindow(SW_HIDE) 隐藏时它仍然是 True（实测）。"""
    try:
        hwnd = int(island.winId())
    except (RuntimeError, ValueError, AttributeError):
        return False                                  # C++ 对象已被销毁
    if not hwnd or not _window_exists(hwnd):
        return False
    try:
        if getattr(island, "_fs_hidden", False):
            return True                               # 全屏自动隐藏，合法的隐藏
    except RuntimeError:
        return False
    return _window_visible(hwnd)


def write_hwnd(lock, hwnd: int) -> None:
    """把岛窗口句柄记下来，供下一次启动判断「持有者还有没有界面」。"""
    try:
        _hwnd_file(lock).write_text(str(int(hwnd)), encoding="utf-8")
    except OSError:
        pass


def main():
    QtCore.QCoreApplication.setAttribute(QtCore.Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings)
    app = QtWidgets.QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("wisland")
    bg.init()

    lock = QtCore.QLockFile(str(DATA_DIR / "wisland.lock"))
    lock.setStaleLockTime(0)
    if not _acquire_lock(lock):
        return 0
    fix_autostart()

    from .services.audio import AudioService, BrightnessService
    from .services.clash import ClashService
    from .services.clipboard import ClipboardService
    from .services.mailcheck import MailCheckService
    from .services.media import MediaService
    from .services.notify import NotifyService
    from .services.agentwatch import AgentWatchService
    from .services.stocks import StockService
    from .services.system import RadioService, WindowService
    from .services.lyrics import LyricsService
    from .services.translate import TranslateService
    from .services.weather import WeatherService, weather_glyph
    from .ui.island import Island
    from .ui.pages.home import HomePage, MessagesPage
    from .ui.pages.info import StocksPage, WeatherPage
    from .ui.pages.system import ControlsPage, close_on_outside_click, menu_mark, styled_menu
    from .ui.pages.tools import ClipboardPage, TranslatePage
    from .ui.pages.usage import UsagePage
    from .ui.theme import KIND_COLORS, THEME_NAMES, G, theme
    from .ui.widgets import glyph_pixmap

    theme.set_mode(cfg.get("island.theme", "auto"))
    ctx = SimpleNamespace()
    ctx.media = MediaService()
    ctx.audio = AudioService()
    ctx.brightness = BrightnessService()
    ctx.radio = RadioService()
    ctx.windows = WindowService()
    ctx.notify = NotifyService()
    ctx.agentwatch = AgentWatchService()
    ctx.stocks = StockService()
    ctx.weather = WeatherService()
    ctx.clash = ClashService()
    ctx.translate = TranslateService()
    ctx.lyrics = LyricsService()
    ctx.clipboard = ClipboardService()
    ctx.mailcheck = MailCheckService()
    from .live.service import LiveService
    ctx.live = LiveService()
    from .learn.service import LearnService
    ctx.learn = LearnService()
    ctx.actions = Actions(ctx)
    ctx.notify.opener = lambda path: ctx.windows.open_or_focus(path)
    ctx.notify.agent_opener = ctx.agentwatch.open
    ctx.agentwatch.opener = ctx.notify.opener
    ctx.windows.notice.connect(lambda t: ctx.island and ctx.island.activity({"glyph": _G().MESSAGE, "title": t}, 5.0))
    ctx.island = None

    pages = [HomePage(ctx), MessagesPage(ctx), StocksPage(ctx), WeatherPage(ctx), ControlsPage(ctx),
             ClipboardPage(ctx), TranslatePage(ctx), UsagePage(ctx)]
    ctx.pages = {p.key: p for p in pages}
    P = ctx.pages

    def peak():
        try:
            return ctx.audio.peak()
        except Exception:  # noqa: BLE001
            return 0.0

    island = Island(pages, peak_fn=peak)
    ctx.island = island
    compact = island.compact

    # ---------------- 媒体 ----------------
    media_st = {"key": None, "lyr": None, "prev_view": None, "playing": False}
    back_timer = QtCore.QTimer(app, singleShot=True, interval=8000)

    def update_lyrics(m):
        k = ctx.lyrics.key(m) if m.get("title") else None
        if k != media_st["lyr"]:
            media_st["lyr"] = k
            compact.set_lyrics(None)
        if k:
            lyr = ctx.lyrics.get(m)
            if lyr is not None and compact.lyrics is not lyr:
                compact.set_lyrics(lyr)

    def on_lyrics_ready(k):
        if k == media_st["lyr"]:
            update_lyrics(compact.media)
            island._kick()
    ctx.lyrics.ready.connect(on_lyrics_ready)

    def back_to_view():
        # 暂停一段时间后回到原来的收起视图（时间天气 / 小形象）
        if not compact.playing() and media_st["prev_view"] and compact.view == "music":
            compact.set_view(media_st["prev_view"])
            island._kick()
        media_st["prev_view"] = None
    back_timer.timeout.connect(back_to_view)

    def on_media(m):
        compact.set_media(m)
        P["home"].media.set_media(m)
        update_lyrics(m)
        playing = bool(m.get("playing") and m.get("title"))
        key = (m.get("app_id"), m.get("title"), m.get("artist"))
        if cfg.get("media.auto_show", True):
            if playing and (not media_st["playing"] or key != media_st["key"]):
                back_timer.stop()
                if compact.view in ("clock", "pet"):
                    media_st["prev_view"] = compact.view
                    compact.set_view("music")
            elif not playing and media_st["playing"] and media_st["prev_view"]:
                back_timer.start()
        media_st["playing"], media_st["key"] = playing, key
        island._kick()
    ctx.media.changed.connect(on_media)

    def on_cover(img):
        compact.set_cover(img)
        P["home"].media.set_cover(img)
        island._kick()
    ctx.media.cover_changed.connect(on_cover)

    # ---------------- 音量（外部改动也弹出提示，像手机一样） ----------------
    vol_state = {"init": True, "last": None}

    def on_volume(v, muted):
        P["ctl"].set_volume(v, muted)
        P["home"].set_muted(muted)
        key = (round(v, 3), muted)
        if vol_state["init"]:
            vol_state["init"] = False
        elif key != vol_state["last"] and not island.expanded:
            act = {"type": "volume", "glyph": G.MUTE if muted else G.VOLUME, "value": v, "muted": muted}
            if compact.activity and compact.activity.get("type") == "volume":
                compact.update_activity(**act, until=time.monotonic() + 1.8)
            else:
                island.activity(act, 1.8)
            island._kick()
        vol_state["last"] = key
    ctx.audio.volume_changed.connect(on_volume)
    compact.set_view(cfg.get("island.compact_view", "clock"))

    def on_wheel(d):
        v = compact.cycle_view(d)
        cfg.set("island.compact_view", v)
        island._kick()
    island.wheel_compact.connect(on_wheel)
    ctx.brightness.changed.connect(P["ctl"].set_brightness)
    ctx.radio.changed.connect(P["ctl"].set_radio)

    # ---------------- Clash ----------------
    clash_state = {"mode": None}

    def on_clash(d):
        P["ctl"].set_clash(d)
        m = d.get("mode")
        if d.get("ok") and clash_state["mode"] and m != clash_state["mode"] and not island.expanded:
            names = {"rule": "规则模式", "global": "全局模式", "direct": "直连模式"}
            island.activity({"glyph": G.GLOBE, "title": "Clash", "sub": names.get(m, m)}, 2.2)
        if d.get("ok"):
            clash_state["mode"] = m
    ctx.clash.updated.connect(on_clash)


    # ---------------- 消息提醒 ----------------
    def on_notified(n):
        kind = n.get("kind", "other")
        glyph = {"mail": G.MAIL, "qq": G.CHAT, "wechat": G.MESSAGE,
                 "agent": G.AGENT}.get(kind, G.BELL)
        if kind == "agent":
            sub = n.get("detail") or "任务完成"
        else:
            sub = "新邮件" if kind == "mail" else (n.get("sender") or "新消息")
        if not n.get("quiet"):                       # Agent 会话在前台时不打扰
            compact.pet.react("surprise")
            P["home"].pet.face.react("surprise")
            island.activity({"glyph": glyph, "color": KIND_COLORS.get(kind, KIND_COLORS["other"]),
                             "title": n.get("name", kind), "sub": sub}, 4.0)
        if P["msg"].active:
            P["msg"].refresh()

    def on_counts(c):
        compact.badges = dict(c)
        island.nav.set_badge("msg", sum(c.values()))
        if P["msg"].active:
            P["msg"].refresh()
        island._kick()
    ctx.notify.notified.connect(on_notified)
    ctx.notify.counts_changed.connect(on_counts)
    island.flash.connect(ctx.notify.on_flash)
    ctx.mailcheck.new_mail.connect(lambda user, n: ctx.notify.emit_external(
        {"kind": "mail", "name": "邮件", "source": "imap", "time": time.time()}))
    # ---------------- Agent 提醒（DSH 会话日志） ----------------
    ctx.agentwatch.event.connect(ctx.notify.emit_external)

    # ---------------- 股票 ----------------
    ctx.stocks.updated.connect(P["stock"].set_data)

    def on_stock_alert(a):
        pct = a.get("pct") or 0
        col = theme.up() if pct > 0 else theme.down()
        island.activity({"glyph": G.STOCK, "color": col, "title": a.get("name", a.get("code", "")),
                         "sub": a.get("text", ""), "sub_color": col}, 5.0)
    ctx.stocks.alert.connect(on_stock_alert)

    # ---------------- 天气 ----------------
    def on_weather(d):
        P["weather"].set_data(d)
        if d.get("ok") or d.get("temp") is not None:
            g, fam = weather_glyph(d.get("icon"))
            compact.weather = (g, f"{round(d.get('temp', 0))}°", fam)
        island._kick()
    ctx.weather.updated.connect(on_weather)

    # ---------------- 翻译 ----------------
    ctx.translate.finished.connect(ctx.actions.on_translated)
    ctx.translate.failed.connect(ctx.actions.on_trans_failed)

    # ---------------- 实时字幕：收起态显示最新一句 ----------------
    # 收起态两行显示：上面日语、下面中文；有人说话时优先显示，安静几秒后回到原视图（不打断音乐）
    sub_st = {"sid": None}

    def on_partial(jp):
        if jp:
            compact.set_sub(jp=jp)
            island._kick()

    def on_segment(sid, jp):
        if sid != sub_st["sid"]:
            sub_st["sid"] = sid
        compact.set_sub(jp=jp)
        island._kick()

    def on_zh(sid, zh):
        if zh:
            compact.set_sub(zh=zh)
            island._kick()

    def on_running(on):
        compact.set_sub_running(on)
        island._kick()
    ctx.live.partial.connect(on_partial)
    ctx.live.segment.connect(on_segment)
    ctx.live.live_zh.connect(on_zh)
    ctx.live.final_zh.connect(on_zh)
    ctx.live.running_changed.connect(on_running)
    island.play_pause_requested.connect(lambda: ctx.media.play_pause())
    island.prev_requested.connect(lambda: ctx.media.prev())
    island.next_requested.connect(lambda: ctx.media.next())
    ctx.learn.notice.connect(lambda t: island.activity({"glyph": _G().CHECK, "title": t}, 2.6))
    ctx.live.error.connect(lambda m: island.activity({"glyph": G.LIVE, "title": "实时字幕", "sub": m}, 4))

    # ---------------- 热键 ----------------
    def on_hotkey(name):
        if name == "toggle":
            island.toggle()
        elif name == "translate":
            ctx.actions.translate_clipboard()
        elif name == "clipboard":
            island.toggle("clip")
        elif name == "passthrough":
            # 穿透模式下的主入口：临时解除穿透，让鼠标能正常点岛。
            # 不依赖 WH_MOUSE_LL 钩子 —— 钩子会因系统原因静默失效，
            # 而热键走的是 RegisterHotKey，可靠得多。
            if island.passthrough():
                island.hold_passthrough(not island._pt_hold)
            else:
                # 没开穿透时，这个热键就是普通的开关
                island.set_passthrough(True)
                island.activity({"glyph": G.EYE, "title": "可穿透已开"}, 1.6)
    island.hotkey.connect(on_hotkey)

    # ---------------- 菜单 / 托盘 ----------------
    def apply_pages():
        island.refresh_pages()
        if "stock" in island.nav.keys():
            ctx.stocks.start()
        else:
            ctx.stocks.stop()

    def set_page_enabled(key, enabled):
        hidden = list(cfg.get("island.hidden_pages") or [])
        if enabled:
            hidden = [k for k in hidden if k != key]
        elif key not in hidden:
            hidden.append(key)
        cfg.set("island.hidden_pages", hidden)
        if key == "stock":
            apply_pages()
        else:
            island.refresh_pages()

    def reload_cfg():
        cfg.load()
        apply_pages()
        theme.set_mode(cfg.get("island.theme", "auto"))
        island.register_hotkeys()
        P["home"].build_launcher()
        ctx.weather.refresh()
        island.activity({"glyph": G.CHECK, "title": "配置已重新加载"}, 1.8)

    def build_menu(menu: QtWidgets.QMenu):
        menu.setToolTipsVisible(True)
        page_menu = menu.addMenu("显示页面")
        for page in pages:
            if page.key != "home":
                action = page_menu.addAction(page.title)
                action.setCheckable(True)
                action.setChecked(page.key in island.nav.keys())
                action.triggered.connect(lambda checked, k=page.key: set_page_enabled(k, checked))
        menu.addAction("编辑配置 config.json").triggered.connect(lambda: os.startfile(str(CONFIG_PATH)))  # noqa: S606
        menu.addAction("重新加载配置").triggered.connect(reload_cfg)
        tm = menu.addMenu("主题")
        for mode, label in THEME_NAMES:
            a = tm.addAction(("✓  " if cfg.get("island.theme") == mode else "    ") + label)
            a.triggered.connect(lambda _=False, m=mode: (cfg.set("island.theme", m), theme.set_mode(m)))
        em = menu.addMenu("展开方式")
        for mode, label in (("hover", "悬停展开"), ("always", "常驻展开"), ("never", "长关")):
            a = em.addAction(("✓  " if island.expand_mode() == mode else "    ") + label)
            a.triggered.connect(lambda _=False, m=mode: island.set_expand_mode(m))
        pm = menu.addMenu("位置")
        pa = pm.addAction(menu_mark(pm, island.locked()) + "锁定")
        pa.triggered.connect(lambda: island.set_locked(not island.locked()))
        pa.setToolTip("锁住位置：锁定后按住拖动无效")
        # 未勾选项用与 "✓  " 等宽的空白，三行文字才左对齐（等数量的半角空格对不齐）
        pm.addAction(menu_mark(pm, False) + "重置").triggered.connect(island.reset_position)
        pm.addAction(menu_mark(pm, False) + "居中").triggered.connect(island.center_position)
        a = menu.addAction("收起时显示极简细边")
        a.setCheckable(True)
        a.setChecked(island.edge_strip)
        a.triggered.connect(island.set_edge_strip)
        a = menu.addAction(("✓  " if island.passthrough() else "    ") + "可穿透")
        a.triggered.connect(lambda: island.set_passthrough(not island.passthrough()))
        a = menu.addAction(("✓  " if island.capture_visible() else "    ") + "参与截图")
        a.triggered.connect(lambda: island.set_capture_visible(not island.capture_visible()))
        a = menu.addAction(("✓  " if island.obs_capturable() else "    ") + "OBS 采集")
        a.triggered.connect(lambda: island.set_obs_capturable(not island.obs_capturable()))
        a.setToolTip("打开后 OBS 的「窗口采集」才能选到 wisland（要在 OBS 里重新选一次源）")
        a = menu.addAction(("✓  " if autostart_enabled() else "    ") + "开机自启")
        a.triggered.connect(lambda: set_autostart(not autostart_enabled()))
        menu.addAction("打开数据目录").triggered.connect(lambda: os.startfile(str(DATA_DIR)))  # noqa: S606
        menu.addSeparator()
        menu.addAction("退出 wisland").triggered.connect(app.quit)

    menu_state = {"cur": None}          # 当前打开的菜单（同时只允许一个）

    def show_menu(pos):
        old = menu_state["cur"]
        if old is not None:
            # 已经有一个菜单开着：先关掉再开新的，否则右键几次就叠出好几层菜单
            menu_state["cur"] = None
            old.close()
            old.deleteLater()
        m = styled_menu(island)
        build_menu(m)
        menu_state["cur"] = m
        island.locks.add("menu")

        def on_hide():
            island.locks.discard("menu")
            if menu_state["cur"] is m:
                menu_state["cur"] = None
        m.aboutToHide.connect(on_hide)
        m.popup(pos)
    island.menu_requested.connect(show_menu)
    # 导航：「主页」标签放在播放器封面正上方
    def nav_anchor():
        m = P["home"].media
        if m.width() < 10:
            return None
        g = m.mapToGlobal(QtCore.QPoint(m.width() // 2, 0))
        return island.nav.mapFromGlobal(g).x()
    island.nav.anchor_fn = nav_anchor

    # 主页的「保持展开」「可穿透」按钮
    home = P["home"]
    MODE_UI = {"hover": (G.EYE, "悬停展开"), "always": (G.PIN, "常驻展开"), "never": (G.EYE_OFF, "长关")}
    NEXT = {"hover": "always", "always": "never", "never": "hover"}
    # 按钮只在 常驻展开 ↔ 悬停展开 之间切换；长关用双击灵动岛切换
    home.a_pin.clicked.connect(lambda: island.set_expand_mode("hover" if island.expand_mode() == "always" else "always"))
    home.a_pt.clicked.connect(lambda: island.set_passthrough(not island.passthrough()))

    def on_mode(mode):
        # 按钮只表示 常驻展开 / 悬停展开；长关不在按钮上显示
        if mode == "never":
            mode = "hover"
        g, label = MODE_UI.get(mode, MODE_UI["hover"])
        home.a_pin.set_on(mode == "always", g, label)

    def on_pt(on):
        home.a_pt.set_on(on, None, "可穿透")
        # 只更新按钮状态，不动 compact 的视图：切「可穿透」不应改变收起态显示
        # （以前这里会 set_view("pet")，开着时间/天气/音乐时一开穿透就变表情）
    island.mode_changed.connect(on_mode)
    island.passthrough_changed.connect(on_pt)
    on_mode(island.expand_mode())
    home.a_pt.set_on(island.passthrough(), None, "可穿透")
    # 启动时也不因「可穿透」改视图，保持上次的 compact_view（clock / pet / music）
    island.nav.add_right_button(G.GEAR, "设置", lambda: show_menu(QtGui.QCursor.pos()))

    tray = QtWidgets.QSystemTrayIcon(QtGui.QIcon(glyph_pixmap(G.APPS, 32, QtGui.QColor("#4f8cff"))), app)
    tray.setToolTip("wisland 灵动岛")
    tmenu = QtWidgets.QMenu()
    # 托盘菜单同样不抢焦点，得手动挂「点外面就关闭」，否则点别处菜单不会消失
    close_on_outside_click(tmenu)

    def foreground_island():
        island.set_fullscreen_hidden(False)
        island.showNormal()
        island.expand()
        island.raise_()
        island.request_focus()

    def build_apps_menu(menu):
        import psutil
        menu.clear()
        windows = ctx.windows.list_windows()
        for window in windows:
            action = menu.addAction(window["title"].replace("&", "&&"))
            action.triggered.connect(lambda _, h=window["hwnd"]: ctx.windows.activate(h))
        visible = {w["exe"].lower() for w in windows}
        running = {(p.info["name"] or "").lower() for p in psutil.process_iter(["name"])}
        for exe in cfg.get("apps.restore_hotkey") or {}:
            if exe.lower() in running - visible:
                action = menu.addAction(exe)
                action.triggered.connect(lambda _, e=exe: ctx.windows.restore_running(e))
        if not menu.actions():
            menu.addAction("没有可唤醒的窗口").setEnabled(False)

    def build_tray_menu():
        # 托盘菜单和右键菜单共用 build_menu，同一时刻也只留一个
        cur = menu_state["cur"]
        if cur is not None:
            menu_state["cur"] = None
            cur.close()
            cur.deleteLater()
        tmenu.clear()
        tmenu.addAction("唤醒灵动岛").triggered.connect(foreground_island)
        tmenu.addAction("展开 / 收起").triggered.connect(lambda: island.toggle())
        apps_menu = tmenu.addMenu("唤醒应用窗口")
        apps_menu.aboutToShow.connect(lambda: build_apps_menu(apps_menu))
        build_menu(tmenu)

    tmenu.aboutToShow.connect(build_tray_menu)
    tray.setContextMenu(tmenu)
    tray.activated.connect(lambda r: island.toggle() if r == QtWidgets.QSystemTrayIcon.ActivationReason.Trigger else None)
    tray.show()

    # ---------------- 托盘图标可靠性 ----------------
    # 开机自启（HKCU\Run → wscript wisland.vbs）时，Shell 的通知区域可能还没准备好，
    # QSystemTrayIcon 的 Shell_NotifyIcon 会静默失败，图标从此不出现 —— 用户看到的就是
    # 「托盘图标没了」。Qt 只在收到 TaskbarCreated 时才重建，而 explorer 若正常启动
    # 根本不会广播这条消息，于是永远救不回来。
    #
    # 两条加固：
    # 1. 启动后头一分钟每 5 秒 hide/show 一次，逼它重新注册（早期失败多半能救回来）
    # 2. 监听 TaskbarCreated（explorer 重启），收到就重建图标
    def _tray_rebuild():
        tray.hide()
        tray.show()

    _tray_retries = {"n": 0}

    def _tray_retry():
        # 不能用 tray.isVisible() 判断：Shell_NotifyIcon 失败时 Qt 的可见标志仍是 True，
        # 那样条件永远不成立、重试形同虚设。这里无条件重建（hide/show 代价很小）。
        if tray.isSystemTrayAvailable():
            _tray_rebuild()
        _tray_retries["n"] += 1
        if _tray_retries["n"] >= 12:            # 1 分钟后停
            _tray_timer.stop()
    # 前 60 秒：每 5 秒确认一次图标在（失败会重注册）
    _tray_timer = QtCore.QTimer(app, interval=5000, timeout=_tray_retry)
    _tray_timer.start()
    # explorer 重启后通知区域是空的，必须重建图标
    island.taskbar_created.connect(_tray_rebuild)

    # ---------------- 收起态：时间天气与小形象每隔几十秒自动轮换 ----------------
    def auto_cycle():
        if island.expanded or island.passthrough() or compact.view not in ("clock", "pet"):
            return
        compact.set_view("pet" if compact.view == "clock" else "clock")
        island._kick()
    cyc = int(cfg.get("island.auto_cycle_s", 30) or 0)
    if cyc > 0:
        QtCore.QTimer(app, interval=cyc * 1000, timeout=auto_cycle).start()

    # ---------------- 全屏时隐藏 ----------------
    def check_fullscreen():
        if not cfg.get("island.hide_fullscreen", True):
            island.set_fullscreen_hidden(False)
            return
        try:
            island.set_fullscreen_hidden(ctx.windows.foreground_is_fullscreen(int(island.winId())))
        except Exception:  # noqa: BLE001
            pass
    fs_timer = QtCore.QTimer(app, interval=1000, timeout=check_fullscreen)

    # ---------------- 启动 ----------------
    island.show()
    # 记下岛窗口句柄：下次启动时用它判断「占着锁的进程还有没有界面」
    write_hwnd(lock, int(island.winId()))

    # ---------------- 自我看护：岛窗口没了就主动退出 ----------------
    # 实测过一次严重故障：进程 45 个线程全部正常、锁仍被它持有，但岛窗口已经不在
    # 任何窗口枚举里（不是隐藏 —— 隐藏的 Tool 窗口照样枚举得到），此后每次启动都
    # 只打印「wisland 已在运行」就退出，用户看到的就是双击毫无反应、托盘也没有图标。
    # 与其让一个没有界面的进程继续占着锁，不如自己退出，把位置让给下一次启动。
    _self_check = {"miss": 0}

    def _watch_self():
        if _self_check["miss"] < 0:
            return
        if _island_alive(island):
            _self_check["miss"] = 0
            return
        _self_check["miss"] += 1
        # 连续 3 次（约 6 秒）都不正常才退出，避免全屏恢复瞬间的误杀
        if _self_check["miss"] >= 3:
            _self_check["miss"] = -1          # 只触发一次
            print("岛窗口已不存在，wisland 自行退出以免占着单实例锁")
            app.quit()
    _self_timer = QtCore.QTimer(app, interval=2000, timeout=_watch_self)
    _self_timer.start()
    for s in (ctx.media, ctx.audio, ctx.brightness, ctx.radio, ctx.windows, ctx.notify,
              ctx.weather, ctx.clash, ctx.translate, ctx.clipboard, ctx.mailcheck, ctx.learn,
              ctx.agentwatch):
        try:
            if hasattr(s, "start"):
                s.start()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    if "stock" in island.nav.keys():
        ctx.stocks.start()
    fs_timer.start()

    def shutdown():
        ctx.live.stop(wait=True)
        for s in (ctx.media, ctx.audio, ctx.brightness, ctx.radio, ctx.notify, ctx.stocks,
                  ctx.weather, ctx.clash, ctx.translate, ctx.clipboard, ctx.mailcheck, ctx.learn,
                  ctx.agentwatch):
            try:
                s.stop()
            except Exception:  # noqa: BLE001
                pass
        cfg.save()
        lock.unlock()
    app.aboutToQuit.connect(shutdown)
    return app.exec()
