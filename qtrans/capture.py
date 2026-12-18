"""擷取「目前選取的文字」。

做法與 QTranslate 相同：先備份剪貼簿 -> 放入哨兵字串 -> 模擬 Ctrl+C
-> 輪詢剪貼簿直到內容改變 -> 取出文字 -> 還原剪貼簿。

重點：熱鍵被 RegisterHotKey 攔下時，使用者手上可能仍按著 Ctrl，
送出 Ctrl+C 前必須先把所有修飾鍵「鬆開」，否則會變成 Ctrl+Shift+C 之類的組合。
"""
from __future__ import annotations

import sys
import threading
import time

import pyperclip

IS_WINDOWS = sys.platform == "win32"
SENTINEL = "\x00\x01QTRANS-EMPTY\x01\x00"

if IS_WINDOWS:
    import ctypes

    _user32 = ctypes.windll.user32
    KEYEVENTF_KEYUP = 0x0002
    VK_CONTROL, VK_LCONTROL, VK_RCONTROL = 0x11, 0xA2, 0xA3
    VK_SHIFT, VK_LSHIFT, VK_RSHIFT = 0x10, 0xA0, 0xA1
    VK_MENU, VK_LMENU, VK_RMENU = 0x12, 0xA4, 0xA5
    VK_LWIN, VK_RWIN = 0x5B, 0x5C
    VK_C = 0x43

    _MODIFIERS = (VK_CONTROL, VK_LCONTROL, VK_RCONTROL, VK_SHIFT, VK_LSHIFT,
                  VK_RSHIFT, VK_MENU, VK_LMENU, VK_RMENU, VK_LWIN, VK_RWIN)

    # restype 一定要宣告：預設的 c_int 會把 c_short 的回傳值解讀錯誤
    _user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _user32.GetAsyncKeyState.restype = ctypes.c_short

    def _release_modifiers() -> None:
        for vk in _MODIFIERS:
            _user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)

    def _any_modifier_down() -> bool:
        """使用者此刻是否按著任何修飾鍵。

        用來判斷「他正在用鍵盤做事」。自動取字若在這種時候插進去，
        會把他的按鍵序列打斷 —— 最嚴重的情況是他正要按 Ctrl+C，
        我們卻先送出 Ctrl 的 keyup，於是他的 C 變成單獨的字元輸入，
        把選取的文字整段取代掉。
        """
        for vk in (VK_CONTROL, VK_SHIFT, VK_MENU, VK_LWIN, VK_RWIN):
            if _user32.GetAsyncKeyState(vk) & 0x8000:
                return True
        return False

    _user32.GetForegroundWindow.restype = ctypes.c_void_p
    _user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]

    def _foreground_class() -> str:
        try:
            hwnd = _user32.GetForegroundWindow()
            buf = ctypes.create_unicode_buffer(256)
            _user32.GetClassNameW(hwnd, buf, 256)
            return buf.value or ""
        except Exception:
            return ""

    _user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    _user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
    _k32p = ctypes.windll.kernel32
    _k32p.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    _k32p.OpenProcess.restype = ctypes.c_void_p
    _k32p.QueryFullProcessImageNameW.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)]
    _k32p.QueryFullProcessImageNameW.restype = ctypes.c_int
    _k32p.CloseHandle.argtypes = [ctypes.c_void_p]
    _k32p.CloseHandle.restype = ctypes.c_int
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    def _foreground_process() -> str:
        """前景視窗所屬程式的執行檔名（小寫，例如 excel.exe）；查不到回傳空字串。"""
        try:
            hwnd = _user32.GetForegroundWindow()
            if not hwnd:
                return ""
            pid = ctypes.c_ulong(0)
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value:
                return ""
            h = _k32p.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid.value)
            if not h:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = ctypes.c_ulong(len(buf))
                if not _k32p.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    return ""
                return buf.value.replace("/", "\\").rsplit("\\", 1)[-1].lower()
            finally:
                _k32p.CloseHandle(h)
        except Exception:
            return ""

    class _GUITHREADINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_ulong), ("flags", ctypes.c_ulong),
                    ("hwndActive", ctypes.c_void_p), ("hwndFocus", ctypes.c_void_p),
                    ("hwndCapture", ctypes.c_void_p), ("hwndMenuOwner", ctypes.c_void_p),
                    ("hwndMoveSize", ctypes.c_void_p), ("hwndCaret", ctypes.c_void_p),
                    ("rcCaret", ctypes.c_long * 4)]

    _user32.GetGUIThreadInfo.argtypes = [ctypes.c_ulong, ctypes.POINTER(_GUITHREADINFO)]
    _user32.GetGUIThreadInfo.restype = ctypes.c_int

    def _focus_class() -> str:
        """前景程式裡實際拿到鍵盤焦點的控制項類別（例如重新命名框是 Edit）。"""
        try:
            hwnd = _user32.GetForegroundWindow()
            if not hwnd:
                return ""
            tid = _user32.GetWindowThreadProcessId(hwnd, None)
            info = _GUITHREADINFO()
            info.cbSize = ctypes.sizeof(_GUITHREADINFO)
            if not _user32.GetGUIThreadInfo(tid, ctypes.byref(info)) or not info.hwndFocus:
                return ""
            buf = ctypes.create_unicode_buffer(256)
            _user32.GetClassNameW(info.hwndFocus, buf, 256)
            return buf.value or ""
        except Exception:
            return ""

    def _send_copy() -> None:
        _user32.keybd_event(VK_CONTROL, 0, 0, 0)
        _user32.keybd_event(VK_C, 0, 0, 0)
        _user32.keybd_event(VK_C, 0, KEYEVENTF_KEYUP, 0)
        _user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)

else:  # 非 Windows 的開發備援
    try:
        from pynput.keyboard import Controller, Key

        _kb = Controller()

        def _release_modifiers() -> None:
            for key in (Key.ctrl, Key.ctrl_l, Key.ctrl_r, Key.shift,
                        Key.alt, Key.alt_l, Key.cmd):
                try:
                    _kb.release(key)
                except Exception:
                    pass

        def _send_copy() -> None:
            mod = Key.cmd if sys.platform == "darwin" else Key.ctrl
            with _kb.pressed(mod):
                _kb.press("c")
                _kb.release("c")
        def _any_modifier_down() -> bool:
            return False     # 此平台無法查詢，一律視為沒有按著

        def _foreground_class() -> str:
            return ""

        def _foreground_process() -> str:
            return ""

        def _focus_class() -> str:
            return ""

    except Exception:  # pragma: no cover - 缺少 pynput 時不致讓程式起不來
        def _release_modifiers() -> None:
            pass

        def _any_modifier_down() -> bool:
            return False

        def _foreground_class() -> str:
            return ""

        def _foreground_process() -> str:
            return ""

        def _focus_class() -> str:
            return ""

        def _send_copy() -> None:
            raise RuntimeError("此平台缺少可用的按鍵模擬後端（請安裝 pynput）。")


def decode_clipboard_text(data: bytes) -> str:
    """把 CF_UNICODETEXT 的原始位元組解成字串。

    剪貼簿的文字一定以 NUL 結尾，後面還可能跟著填充位元組，
    所以不能把整塊直接解碼完就當答案。放在模組層級（而不是藏在
    Windows 分支裡）是為了讓它在任何平台上都測得到。
    """
    try:
        return data.decode("utf-16-le", "ignore").split("\x00", 1)[0]
    except Exception:
        return ""


def _read_clipboard() -> str:
    try:
        return pyperclip.paste() or ""
    except Exception:
        return ""


def _write_clipboard(value: str) -> None:
    try:
        pyperclip.copy(value)
    except Exception:
        pass


# ---------------------------------------------------------------- 剪貼簿快照
#
# 借來的東西要原封不動還回去。pyperclip 只看得見純文字，所以舊版的
# 「還原剪貼簿」其實是把使用者複製的內容降級成純文字 —— 從 Word 複製
# 一段有格式的字、從 Excel 複製一片儲存格、複製一張圖，只要中間經過
# 一次取字，貼出來就只剩光禿禿的字，或根本貼不出東西。
#
# 同一份複製內容在剪貼簿裡是以多種格式並存的（CF_UNICODETEXT、CF_HTML、
# RTF、Excel 自己的二進位格式……），貼上的那一端挑它認得的來用。
# 要真的還原，就得整組存下來、整組放回去。

if IS_WINDOWS:
    from ctypes import wintypes as _wt

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    # 這些格式是 GDI 物件，或由來源程式自己負責繪製，不是一塊記憶體。
    # GlobalLock 對它們沒有意義，硬要複製只會拿到垃圾。跳過它們的代價
    # 是「複製的點陣圖還原不回來」，比起把整個剪貼簿弄壞要好得多。
    _HANDLE_FORMATS = frozenset({
        2,      # CF_BITMAP
        3,      # CF_METAFILEPICT
        9,      # CF_PALETTE
        14,     # CF_ENHMETAFILE
        0x80,   # CF_OWNERDISPLAY
        0x82,   # CF_DSPBITMAP
        0x83,   # CF_DSPMETAFILEPICT
        0x8E,   # CF_DSPENHMETAFILE
    })

    # 剪貼簿裡可能躺著一張幾十 MB 的圖。全部照搬會讓每一次取字都多吃
    # 這麼多記憶體，所以設個上限；超過就只留下放得進預算的格式
    # （文字格式小，一定留得住）。
    _SNAPSHOT_BUDGET = 24 * 1024 * 1024

    _k32 = ctypes.windll.kernel32

    # restype 一律明寫。不寫的話 ctypes 預設 c_int，64 位元的 handle
    # 會被攔腰截成 32 位元 —— 這個坑在 hotkeys.py 已經踩過一次了。
    _user32.OpenClipboard.argtypes = [_wt.HWND]
    _user32.OpenClipboard.restype = _wt.BOOL
    _user32.CloseClipboard.argtypes = []
    _user32.CloseClipboard.restype = _wt.BOOL
    _user32.EmptyClipboard.argtypes = []
    _user32.EmptyClipboard.restype = _wt.BOOL
    _user32.EnumClipboardFormats.argtypes = [_wt.UINT]
    _user32.EnumClipboardFormats.restype = _wt.UINT
    _user32.GetClipboardData.argtypes = [_wt.UINT]
    _user32.GetClipboardData.restype = _wt.HANDLE
    _user32.SetClipboardData.argtypes = [_wt.UINT, _wt.HANDLE]
    _user32.SetClipboardData.restype = _wt.HANDLE

    _k32.GlobalLock.argtypes = [_wt.HGLOBAL]
    _k32.GlobalLock.restype = _wt.LPVOID
    _k32.GlobalUnlock.argtypes = [_wt.HGLOBAL]
    _k32.GlobalUnlock.restype = _wt.BOOL
    _k32.GlobalSize.argtypes = [_wt.HGLOBAL]
    _k32.GlobalSize.restype = ctypes.c_size_t
    _k32.GlobalAlloc.argtypes = [_wt.UINT, ctypes.c_size_t]
    _k32.GlobalAlloc.restype = _wt.HGLOBAL
    _k32.GlobalFree.argtypes = [_wt.HGLOBAL]
    _k32.GlobalFree.restype = _wt.HGLOBAL

    def _open_clipboard(retries: int = 10, delay: float = 0.02) -> bool:
        """剪貼簿同一時間只能被一個程式開著，搶不到就等一下再試。

        Office 和剪貼簿管理工具會短暫佔用它，第一次失敗是常態，
        不是錯誤。
        """
        for _ in range(retries):
            if _user32.OpenClipboard(None):
                return True
            time.sleep(delay)
        return False

    def _clipboard_snapshot():
        """把剪貼簿現有的每一種格式都存成 bytes。

        回傳 [(格式代號, 內容), ...]；開不起來就回傳 None。
        None 和空的 list 是兩回事：None 是「我沒看到裡面有什麼，
        所以別亂動」，空 list 是「裡面確實是空的」。還原的做法不同。
        """
        if not _open_clipboard():
            return None
        try:
            items = []
            total = 0
            fmt = _user32.EnumClipboardFormats(0)
            while fmt:
                if fmt not in _HANDLE_FORMATS:
                    handle = _user32.GetClipboardData(fmt)
                    # handle 可能是 NULL：那是「延遲呈現」的格式，
                    # 來源程式要等到有人索取才生出內容。跳過。
                    if handle:
                        size = _k32.GlobalSize(handle)
                        if size and total + size <= _SNAPSHOT_BUDGET:
                            ptr = _k32.GlobalLock(handle)
                            if ptr:
                                try:
                                    items.append((fmt, ctypes.string_at(ptr, size)))
                                    total += size
                                finally:
                                    _k32.GlobalUnlock(handle)
                fmt = _user32.EnumClipboardFormats(fmt)
            return items
        except Exception:
            return None
        finally:
            _user32.CloseClipboard()

    _user32.RegisterClipboardFormatW.argtypes = [_wt.LPCWSTR]
    _user32.RegisterClipboardFormatW.restype = _wt.UINT

    def _register(name: str) -> int:
        try:
            return int(_user32.RegisterClipboardFormatW(name))
        except Exception:
            return 0

    # 告訴 Windows「這次寫入不是使用者的複製」：不進 Win+V 剪貼簿歷程記錄、
    # 不同步到雲端剪貼簿、剪貼簿管理工具也略過。不加的話，每選一次字，
    # 歷程記錄就多出一筆空白（哨兵）和一筆重複的舊內容。
    _CF_EXCLUDE = _register("ExcludeClipboardContentFromMonitorProcessing")
    _CF_NO_HISTORY = _register("CanIncludeInClipboardHistory")
    _CF_NO_CLOUD = _register("CanUploadToCloudClipboard")
    _PRIVATE_MARKS = tuple(
        (fmt, data) for fmt, data in (
            (_CF_EXCLUDE, b"\x00"),
            (_CF_NO_HISTORY, (0).to_bytes(4, "little")),
            (_CF_NO_CLOUD, (0).to_bytes(4, "little")),
        ) if fmt)

    def _set_items(items) -> None:
        """在已開啟的剪貼簿裡寫入 [(格式, bytes), ...]。"""
        for fmt, data in items:
            buf = _k32.GlobalAlloc(GMEM_MOVEABLE, max(1, len(data)))
            if not buf:
                continue
            ptr = _k32.GlobalLock(buf)
            if not ptr:
                _k32.GlobalFree(buf)
                continue
            if data:
                ctypes.memmove(ptr, data, len(data))
            _k32.GlobalUnlock(buf)
            # SetClipboardData 成功之後，這塊記憶體的所有權就歸系統，
            # 絕對不能再 free；只有失敗時才該自己收掉。
            if not _user32.SetClipboardData(fmt, buf):
                _k32.GlobalFree(buf)

    def _write_sentinel() -> bool:
        """寫入哨兵字串，並標記成「不進歷程記錄」。"""
        if not _open_clipboard():
            return False
        try:
            _user32.EmptyClipboard()
            _set_items([(CF_UNICODETEXT, (SENTINEL + "\x00").encode("utf-16-le"))]
                       + list(_PRIVATE_MARKS))
            return True
        except Exception:
            return False
        finally:
            _user32.CloseClipboard()

    def _clipboard_restore(snapshot) -> bool:
        """把快照整組放回剪貼簿。成功回傳 True。

        放回去的是使用者原本就複製過的東西，歷程記錄裡早已有一筆，
        所以同樣加上「不進歷程記錄」的標記，免得重複。
        """
        if snapshot is None:
            return False
        if not _open_clipboard():
            return False
        try:
            _user32.EmptyClipboard()
            present = {fmt for fmt, _ in snapshot}
            _set_items(list(snapshot)
                       + [m for m in _PRIVATE_MARKS if m[0] not in present])
            return True
        except Exception:
            return False
        finally:
            _user32.CloseClipboard()

    def _text_from_snapshot(snapshot) -> str:
        """從快照裡挖出純文字，省掉另外再開一次剪貼簿。"""
        if not snapshot:
            return ""
        for fmt, data in snapshot:
            if fmt == CF_UNICODETEXT:
                return decode_clipboard_text(data)
        return ""

else:  # 非 Windows：沒有這套 API，退回純文字行為
    def _clipboard_snapshot():
        return None

    def _write_sentinel() -> bool:
        return False

    def _clipboard_restore(snapshot) -> bool:
        return False

    def _text_from_snapshot(snapshot) -> str:
        return ""


class UserIsTyping(RuntimeError):
    """使用者正在用鍵盤做事，這次自動取字必須放棄。"""


# 同一時間只能有一次取字在借用剪貼簿。三擊是雙擊的延續，會在第一次
# 取字還沒還原前就觸發第二次；兩次交錯時，第二次備份到的是第一次寫進去
# 的哨兵或選字，最後「還原」回去的就不是使用者原本複製的東西 ——
# 使用者複製的內容就這樣不見了。所以一律排隊。
_CAPTURE_LOCK = threading.Lock()


def get_selection(timeout: float = 0.7, restore: bool = True,
                  pre_delay: float = 0.05, release_modifiers: bool = True,
                  abort_if_typing: bool = False) -> str:
    """見 _get_selection_locked。前一次取字還沒做完時，排隊等它還原剪貼簿。"""
    if not _CAPTURE_LOCK.acquire(timeout=3.0):
        return ""
    try:
        return _get_selection_locked(timeout, restore, pre_delay,
                                     release_modifiers, abort_if_typing)
    finally:
        _CAPTURE_LOCK.release()


def _get_selection_locked(timeout: float = 0.7, restore: bool = True,
                          pre_delay: float = 0.05, release_modifiers: bool = True,
                          abort_if_typing: bool = False) -> str:
    """送出 Ctrl+C 取得選取文字；沒有選取時回傳空字串。

    pre_delay
        送出 Ctrl+C 之前的等待時間。按熱鍵時使用者早就選好字了，50 毫秒就夠；
        但「滑鼠放開就自動取字」的情況不同 —— 瀏覽器、Office、PDF 閱讀器在
        放開左鍵的瞬間還沒更新完選取狀態，太快送會什麼都複製不到。

    release_modifiers
        送 Ctrl+C 前先把修飾鍵全部鬆開。熱鍵路徑一定要這樣做（使用者手指
        還在 Ctrl+Q 上，不鬆開會送成 Ctrl+Shift+C）；但自動路徑絕對不能，
        因為使用者根本沒按熱鍵，硬送 keyup 只會打斷他正在輸入的組合鍵。

    abort_if_typing
        偵測到使用者正按著修飾鍵就放棄這次取字。自動路徑專用。
    """
    if abort_if_typing and _any_modifier_down():
        raise UserIsTyping()

    # 整組格式一起存。只存純文字的話，還原等於把使用者複製的
    # 格式、公式、圖片全部抹掉。
    snapshot = _clipboard_snapshot()
    backup = _text_from_snapshot(snapshot) if snapshot is not None else _read_clipboard()

    def _put_it_back() -> None:
        # 全格式還原失敗時，至少把純文字放回去 —— 比留下哨兵字串好。
        if not _clipboard_restore(snapshot):
            _write_clipboard(backup)

    if not _write_sentinel():
        _write_clipboard(SENTINEL)

    if release_modifiers:
        _release_modifiers()
    time.sleep(max(0.0, pre_delay))

    # 等待期間使用者可能才開始按鍵（例如框選完隨即按 Ctrl+C）。
    # 這時插進去會毀掉他的輸入，所以還原剪貼簿後安靜退場。
    if abort_if_typing and _any_modifier_down():
        _put_it_back()
        raise UserIsTyping()

    try:
        _send_copy()
    except Exception:
        _put_it_back()
        raise

    text = ""
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.03)
        current = _read_clipboard()
        if current and current != SENTINEL:
            text = current
            break

    if restore:
        _put_it_back()
    return text.strip()


def get_selection_or_clipboard(timeout: float = 0.7,
                               pre_delay: float = 0.05) -> str:
    """先試選取文字，沒有就退回使用剪貼簿現有內容。

    這個降級只適合「使用者主動按熱鍵」的情境 —— 他按了就是想翻譯某個東西，
    拿剪貼簿裡的內容來頂還算合理。自動偵測框選時千萬別用這個：沒抓到卻拿
    上次複製的舊內容去翻，使用者只會看到莫名其妙的譯文。
    """
    backup = _read_clipboard()
    text = get_selection(timeout=timeout, restore=True, pre_delay=pre_delay)
    if text:
        return text
    return (backup or "").strip()


# 命令列視窗：在這裡送 Ctrl+C 可能是「中斷正在執行的程式」而不是複製。
# 自動取字（使用者沒按熱鍵）絕對不能冒這個險。
CONSOLE_CLASSES = frozenset({
    "ConsoleWindowClass",              # 傳統 cmd / PowerShell 主控台
    "CASCADIA_HOSTING_WINDOW_CLASS",   # Windows Terminal
    "mintty",                          # Git Bash
    "PuTTY", "VirtualConsoleClass",    # PuTTY、ConEmu
})


# 試算表：點儲存格是「移動游標」而不是「選文字」，自動取字在這裡只有壞處：
#   1. 連點儲存格會被當成雙擊選字，背景送出的 Ctrl 會和使用者正在按的
#      方向鍵、Enter 疊在一起，變成 Ctrl+方向鍵 —— 一路跳到資料末端。
#   2. Excel 的「複製 → 選目的地 → 貼上」靠的是 Excel 自己還擁有剪貼簿
#      （虛線框還在跑）。自動取字只要動一下剪貼簿，Excel 就退出複製模式；
#      即使把每種格式原樣放回去，貼上時也只剩外部資料，公式、格式、
#      「保持來源格式」等貼上選項都會不見。這一點無法靠還原補救。
# 所以在試算表裡完全不做自動取字；要翻譯儲存格內容，請用熱鍵。
SPREADSHEET_CLASSES = frozenset({
    "XLMAIN",                          # Microsoft Excel 主視窗
})
SPREADSHEET_PROCESSES = frozenset({
    "excel.exe",                       # Microsoft Excel
    "et.exe",                          # WPS 表格
})


# Word、PowerPoint 也一樣：它們把複製內容的完整格式留在自己手上，
# 等貼上時才交出來。自動取字一碰剪貼簿，「保持來源格式」等貼上選項就沒了。
# 和試算表不同的是，這裡雙擊／三擊確實是在選字，所以連點照樣顯示圖示，
# 只是同樣要等使用者按下圖示才取字。
OFFICE_DOC_CLASSES = frozenset({
    "OpusApp",                         # Microsoft Word
    "PPTFrameClass",                   # Microsoft PowerPoint
})
OFFICE_DOC_PROCESSES = frozenset({
    "winword.exe",                     # Microsoft Word
    "powerpnt.exe",                    # Microsoft PowerPoint
    "wps.exe",                         # WPS 文字
    "wpp.exe",                         # WPS 簡報
})


# 檔案總管、桌面、開啟／另存新檔對話框：雙擊是「開資料夾」，拖曳是「搬檔案」，
# 都不是選字。舊版在這裡會被當成雙擊選字，背景送出的 Ctrl+C 把剛點開的
# 資料夾複製進剪貼簿，蓋掉使用者複製或剪下的檔案；檔案的剪貼簿內容
# 由檔案總管自己保管，就算整組格式放回去，「剪下」狀態也救不回來，
# 於是多點幾層資料夾之後就貼不上了。
FILE_MANAGER_CLASSES = frozenset({
    "CabinetWClass",                   # 檔案總管視窗
    "ExploreWClass",                   # 舊式檔案總管
    "Progman", "WorkerW",              # 桌面
    "#32770",                          # 開啟／另存新檔等系統對話框
})
FILE_MANAGER_PROCESSES = frozenset({
    "explorer.exe",                    # 檔案總管、桌面、工作列
})


# 檔案總管裡唯一真的在選字的地方：重新命名框、網址列、檔名欄。
# 它們是文字輸入框，焦點在這裡時照常反應。
TEXT_INPUT_CLASSES = frozenset({"Edit", "RichEdit20W", "RICHEDIT50W"})


def foreground_is_file_manager() -> bool:
    if not (_foreground_class() in FILE_MANAGER_CLASSES
            or _foreground_process() in FILE_MANAGER_PROCESSES):
        return False
    return _focus_class() not in TEXT_INPUT_CLASSES


def foreground_is_spreadsheet() -> bool:
    if _foreground_class() in SPREADSHEET_CLASSES:
        return True
    return _foreground_process() in SPREADSHEET_PROCESSES


def foreground_defers_capture() -> bool:
    """前景是否為「不可以自動取字、要等使用者按圖示」的 Office 類程式。"""
    cls = _foreground_class()
    if cls in SPREADSHEET_CLASSES or cls in OFFICE_DOC_CLASSES:
        return True
    proc = _foreground_process()
    return proc in SPREADSHEET_PROCESSES or proc in OFFICE_DOC_PROCESSES


def get_selection_passively(timeout: float = 0.7, pre_delay: float = 0.18) -> str:
    """自動偵測框選時專用的取字。

    和熱鍵路徑的差別只有三點，但都攸關「會不會弄壞使用者的東西」：
    不強制鬆開修飾鍵、偵測到使用者在按鍵就放棄，以及在命令列視窗裡不動作。
    """
    if _foreground_class() in CONSOLE_CLASSES:
        return ""
    if foreground_is_file_manager():
        return ""
    if foreground_defers_capture():
        return ""
    try:
        return get_selection(timeout=timeout, restore=True, pre_delay=pre_delay,
                             release_modifiers=False, abort_if_typing=True)
    except UserIsTyping:
        return ""
