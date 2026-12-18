"""全域熱鍵。

Windows 走原生 API，這點很重要：
  * RegisterHotKey  —— 作業系統「獨佔」該組合鍵，按下後不會再傳給前景程式。
    若改用一般的鍵盤監聽套件，按 Ctrl+Q 會同時觸發翻譯「和」原程式的 Ctrl+Q
    （很多程式是結束），這正是多數自製翻譯小工具難用的原因。
  * WH_KEYBOARD_LL 低階掛鉤 —— 只用來偵測「連按兩下 Ctrl」。
    單按 Ctrl 本來就沒有作用，所以這裡「不」攔截按鍵，一律往下傳遞。

兩者在同一條執行緒的訊息迴圈中運作（掛鉤的回呼必須有訊息迴圈才會被呼叫）。
"""
from __future__ import annotations

import ctypes
import string
import sys
import threading
import time
from typing import Callable

IS_WINDOWS = sys.platform == "win32"

MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN = 0x0001, 0x0002, 0x0004, 0x0008
MOD_NOREPEAT = 0x4000

# 放開 Ctrl 之後，這一下還算不算「輕點」的門檻（秒）。
MAX_TAP_HOLD = 0.4


def is_ctrl_tap(held: float, other_input_since: bool,
                max_hold: float = MAX_TAP_HOLD) -> bool:
    """放開 Ctrl 時，判斷這一下是不是「輕點」。

    這段邏輯抽到模組層級，是因為它曾經漏判而害使用者在 Excel 裡出事：
    舊版只看「期間有沒有按過其他鍵」，而 Excel 最常用的複選是
    「按住 Ctrl 用滑鼠點儲存格」—— 全程不碰鍵盤，鍵盤監聽什麼也沒看到，
    放開 Ctrl 就被算成一次輕點。兩輪下來就誤觸發翻譯，程式送出 Ctrl+C，
    打斷使用者正在做的複選。

    不算輕點的情況有兩種，都代表使用者在拿 Ctrl 搭配別的東西做事：
      ・期間有其他輸入（按鍵，或滑鼠按鍵）
      ・按住太久：真要連按兩下的人每一下約 50–150 毫秒，
        按住複選或按住 Ctrl 滾輪縮放都遠超過這個時間
    """
    if other_input_since:
        return False
    return held <= max_hold

# 可用於熱鍵的按鍵 -> 虛擬鍵碼
VK_TABLE: dict[str, int] = {ch: ord(ch) for ch in string.ascii_uppercase}
VK_TABLE.update({str(d): 0x30 + d for d in range(10)})
VK_TABLE.update({
    "F1": 0x70, "F2": 0x71, "F3": 0x72, "F4": 0x73, "F5": 0x74, "F6": 0x75,
    "F7": 0x76, "F8": 0x77, "F9": 0x78, "F10": 0x79, "F11": 0x7A, "F12": 0x7B,
    "SPACE": 0x20, "`": 0xC0, "\\": 0xDC, "[": 0xDB, "]": 0xDD,
})


def describe(binding: dict | None) -> str:
    """把設定裡的熱鍵描述成 'Ctrl+Shift+Q' 這種人看得懂的字串。"""
    if not binding or not (binding.get("key") or "").strip():
        return "（停用）"
    parts = []
    if binding.get("ctrl"):
        parts.append("Ctrl")
    if binding.get("alt"):
        parts.append("Alt")
    if binding.get("shift"):
        parts.append("Shift")
    if binding.get("win"):
        parts.append("Win")
    parts.append(str(binding["key"]).upper())
    return "+".join(parts)


def _to_vk(binding: dict) -> int | None:
    return VK_TABLE.get(str(binding.get("key", "")).upper().strip())


def _to_mods(binding: dict) -> int:
    mods = 0
    if binding.get("ctrl"):
        mods |= MOD_CONTROL
    if binding.get("alt"):
        mods |= MOD_ALT
    if binding.get("shift"):
        mods |= MOD_SHIFT
    if binding.get("win"):
        mods |= MOD_WIN
    return mods


class ClickTracker:
    """判斷一次滑鼠操作是不是「選取文字」，不依賴任何平台 API，方便測試。

    兩種選取方式都要認得：
      * 拖曳：左鍵按下後移動超過 min_drag 像素才放開。
      * 連點：雙擊選一個詞、三擊選一整段。很多人在聊天視窗
        （例如 Claude、LINE、Teams 這類 Electron 程式）習慣這樣選字，
        舊版只認拖曳，所以雙擊選字完全沒反應。

    冷卻時間只擋「兩次獨立的選取靠太近」；三擊是雙擊的延續
    （選取範圍從一個詞擴大成一段），要讓它通過，最後抓到的才是整段。
    """

    def __init__(self, min_drag: int = 12, cooldown: float = 0.8,
                 multi_click: bool = True, multi_click_time: float = 0.5,
                 multi_click_px: int = 6):
        self.min_drag = min_drag
        self.cooldown = cooldown
        self.multi_click = multi_click
        self.multi_click_time = multi_click_time
        self.multi_click_px = multi_click_px
        self._down: tuple[int, int] | None = None
        self._last_click: tuple[int, int, float] | None = None
        self._clicks = 0
        self._last_fire = -1e9
        # 最近一次觸發是「drag」（拖曳）還是「multi」（連點）。
        # 試算表裡連點儲存格只是在移動，不能當成選字。
        self.last_kind = ""

    def down(self, x: int, y: int) -> None:
        self._down = (x, y)

    def up(self, x: int, y: int, now: float) -> bool:
        """放開左鍵。回傳 True 代表這次應該去取選取文字。"""
        if self._down is None:
            return False
        x0, y0 = self._down
        self._down = None
        if max(abs(x - x0), abs(y - y0)) >= self.min_drag:
            self._clicks = 0
            self._last_click = None
            self.last_kind = "drag"
            return self._fire(now)

        # 單純點一下：看看是不是連點
        if not self.multi_click:
            return False
        last = self._last_click
        if (last is not None and now - last[2] <= self.multi_click_time
                and max(abs(x - last[0]), abs(y - last[1])) <= self.multi_click_px):
            self._clicks += 1
        else:
            self._clicks = 1
        self._last_click = (x, y, now)
        if self._clicks >= 2:
            self.last_kind = "multi"
            return self._fire(now, continuation=self._clicks > 2)
        return False

    def _fire(self, now: float, continuation: bool = False) -> bool:
        if not continuation and now - self._last_fire < self.cooldown:
            return False
        self._last_fire = now
        return True


# ---------------------------------------------------------------- Windows
if IS_WINDOWS:
    from ctypes import wintypes   # 只有 Windows 才有這個模組

    LRESULT = ctypes.c_ssize_t
    ULONG_PTR = ctypes.c_size_t

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    WH_KEYBOARD_LL = 13
    WH_MOUSE_LL = 14
    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012
    WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
    WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
    WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0201, 0x0202
    # 左、右、中、側鍵的按下訊息。用來判斷「使用者正拿滑鼠做事」，
    # 不含移動與滾輪：移動太頻繁，而按住 Ctrl 滾滑鼠（縮放）已經被
    # 「按太久不算輕點」那一關擋掉了。
    _MOUSE_BUTTON_MESSAGES = frozenset({
        0x0201,  # WM_LBUTTONDOWN
        0x0204,  # WM_RBUTTONDOWN
        0x0207,  # WM_MBUTTONDOWN
        0x020B,  # WM_XBUTTONDOWN
    })
    VK_LCONTROL, VK_RCONTROL, VK_CONTROL = 0xA2, 0xA3, 0x11
    HC_ACTION = 0

    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wintypes.DWORD),
            ("scanCode", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    class MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("pt", POINT),
            ("mouseData", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

    _user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    _user32.RegisterHotKey.restype = wintypes.BOOL
    _user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.UnregisterHotKey.restype = wintypes.BOOL
    _user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
    _user32.SetWindowsHookExW.restype = wintypes.HHOOK
    _user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
    _user32.UnhookWindowsHookEx.restype = wintypes.BOOL
    _user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    _user32.CallNextHookEx.restype = LRESULT
    _user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    _user32.GetMessageW.restype = ctypes.c_int
    _user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.PostThreadMessageW.restype = wintypes.BOOL

    # 這兩行不能省。ctypes 沒指定 restype 時預設是 c_int（32 位元），
    # 而 64 位元 Windows 的 module handle 是 64 位元指標 —— 回傳值會被
    # 攔腰截斷成無效的 handle，SetWindowsHookExW 收到後回報
    # ERROR_MOD_NOT_FOUND（126），掛鉤就永遠裝不上。
    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    _kernel32.GetCurrentThreadId.argtypes = []
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    def _install_hook(hook_id: int, proc) -> int:
        """安裝低階掛鉤。

        WH_KEYBOARD_LL 與 WH_MOUSE_LL 的掛鉤程序就在本行程內，不需要注入
        DLL，所以 hMod 傳目前的模組或 NULL 都可以。先用模組 handle，
        失敗再退回 NULL，兩條路都走不通才真的是被系統擋下。
        """
        module = _kernel32.GetModuleHandleW(None)
        handle = _user32.SetWindowsHookExW(hook_id, proc, module, 0)
        if not handle:
            handle = _user32.SetWindowsHookExW(hook_id, proc, None, 0)
        return handle

    class HotkeyManager:
        """在自己的執行緒裡註冊熱鍵並跑訊息迴圈。"""

        def __init__(self, on_action: Callable[[str], None]):
            self._on_action = on_action
            self._thread: threading.Thread | None = None
            self._thread_id: int | None = None
            self._ready = threading.Event()
            self._bindings: dict[str, dict] = {}
            self._double_ctrl = False
            self._interval = 0.45
            self._hook = None
            self._hook_ref = None       # 必須保留參考，否則回呼會被 GC
            self._mouse_hook = None
            self._mouse_hook_ref = None
            self._id_to_action: dict[int, str] = {}
            self.failed: list[str] = []  # 註冊失敗（通常是被其他程式占用）
            self.mouse_hook_active = False   # 滑鼠監聽是否真的裝上了

            # 雙擊 Ctrl 的狀態機
            self._ctrl_down = False
            self._other_key_since_ctrl = False
            self._last_ctrl_tap = 0.0
            self._ctrl_down_at = 0.0
            self._max_tap_hold = MAX_TAP_HOLD

            # 選取即翻譯（滑鼠拖曳）的狀態機
            self._watch_mouse = False
            self._min_drag = 12
            self._cooldown = 0.8
            self._drag_from: tuple[int, int] | None = None
            self._last_select_fire = 0.0
            self._clicks = ClickTracker()

        # ------------------------------------------------ 對外
        def start(self, bindings: dict, double_ctrl: bool, interval: float,
                  watch_mouse: bool = False, min_drag_px: int = 12,
                  cooldown: float = 0.8, multi_click: bool = True) -> None:
            self.stop()
            self._bindings = bindings or {}
            self._double_ctrl = bool(double_ctrl)
            self._interval = float(interval or 0.45)
            self._watch_mouse = bool(watch_mouse)
            self._min_drag = max(4, int(min_drag_px))
            self._cooldown = max(0.0, float(cooldown))
            try:
                dbl = max(0.2, _user32.GetDoubleClickTime() / 1000.0)
            except Exception:
                dbl = 0.5
            self._clicks = ClickTracker(self._min_drag, self._cooldown,
                                        bool(multi_click), dbl)
            self.failed = []
            self.mouse_hook_active = False
            self._ready.clear()
            self._thread = threading.Thread(target=self._run, name="qtrans-hotkeys", daemon=True)
            self._thread.start()
            self._ready.wait(timeout=3.0)

        def stop(self) -> None:
            if self._thread and self._thread.is_alive() and self._thread_id:
                _user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
                self._thread.join(timeout=2.0)
            self._thread = None
            self._thread_id = None

        def reload(self, bindings: dict, double_ctrl: bool, interval: float,
                   watch_mouse: bool = False, min_drag_px: int = 12,
                   cooldown: float = 0.8, multi_click: bool = True) -> None:
            self.start(bindings, double_ctrl, interval, watch_mouse,
                       min_drag_px, cooldown, multi_click)

        # ------------------------------------------------ 內部
        def _run(self) -> None:
            self._thread_id = _kernel32.GetCurrentThreadId()
            self._id_to_action = {}

            hotkey_id = 1
            for action, binding in self._bindings.items():
                if not isinstance(binding, dict):
                    continue
                vk = _to_vk(binding)
                mods = _to_mods(binding)
                if vk is None or mods == 0:
                    continue  # 沒設按鍵、或沒有修飾鍵（太容易誤觸）就跳過
                if _user32.RegisterHotKey(None, hotkey_id, mods | MOD_NOREPEAT, vk):
                    self._id_to_action[hotkey_id] = action
                    hotkey_id += 1
                else:
                    self.failed.append(f"{action}（{describe(binding)}）")

            if self._double_ctrl:
                self._hook_ref = HOOKPROC(self._hook_proc)
                self._hook = _install_hook(WH_KEYBOARD_LL, self._hook_ref)
                if not self._hook:
                    self.failed.append(
                        f"連按兩下 Ctrl 的鍵盤監聽（錯誤碼 {ctypes.get_last_error()}）")

            # 選取即翻譯需要滑鼠監聽；雙擊 Ctrl 也需要，但只是為了知道
            # 使用者有沒有在用滑鼠（見 _mouse_proc 的說明）。裝不上時，
            # 只有選取即翻譯要回報失敗 —— 雙擊 Ctrl 少了這層仍然可用，
            # 「按太久不算輕點」那一關已經擋掉大部分誤判。
            if self._watch_mouse or self._double_ctrl:
                self._mouse_hook_ref = HOOKPROC(self._mouse_proc)
                self._mouse_hook = _install_hook(WH_MOUSE_LL, self._mouse_hook_ref)
                self.mouse_hook_active = bool(self._mouse_hook) and self._watch_mouse
                if not self._mouse_hook and self._watch_mouse:
                    self.failed.append(
                        f"選取即翻譯的滑鼠監聽（錯誤碼 {ctypes.get_last_error()}）")

            self._ready.set()

            msg = wintypes.MSG()
            while True:
                ret = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret in (0, -1):
                    break
                if msg.message == WM_HOTKEY:
                    action = self._id_to_action.get(int(msg.wParam))
                    if action:
                        self._fire(action)

            for hid in self._id_to_action:
                _user32.UnregisterHotKey(None, hid)
            if self._hook:
                _user32.UnhookWindowsHookEx(self._hook)
                self._hook = None
            if self._mouse_hook:
                _user32.UnhookWindowsHookEx(self._mouse_hook)
                self._mouse_hook = None
            self._hook_ref = None
            self._mouse_hook_ref = None

        def _mouse_proc(self, n_code, w_param, l_param):
            """偵測「拖曳選取文字」：左鍵按下後移動一段距離才放開。

            和鍵盤掛鉤一樣，這裡絕不攔截事件，一律往下傳 —— 攔了滑鼠會
            讓整台電腦的點擊失效。回呼內只做座標比對，耗時的取字工作
            交給上層丟到背景執行緒。
            """
            try:
                if n_code == HC_ACTION:
                    # 任何滑鼠按鍵動作都代表「使用者正在用 Ctrl 搭配滑鼠做事」，
                    # 不是要連按兩下 Ctrl。Excel 的複選（按住 Ctrl 點儲存格）
                    # 全程不碰鍵盤，鍵盤監聽看不到，所以得由這裡來記一筆，
                    # 否則放開 Ctrl 時會被誤算成一次輕點。
                    if w_param in _MOUSE_BUTTON_MESSAGES:
                        self._other_key_since_ctrl = True
                        self._last_ctrl_tap = 0.0

                    if not self._watch_mouse:
                        # 只為了上面那件事而裝的監聽，不做框選判定。
                        return _user32.CallNextHookEx(
                            self._mouse_hook, n_code, w_param, l_param)

                    if w_param in _MOUSE_BUTTON_MESSAGES:
                        # 讓小圖示在「點別的地方、取消選取」的當下就收起，
                        # 不要等計時器跑完才消失。
                        self._fire("mouse_down")

                    if w_param == WM_LBUTTONDOWN:
                        ms = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                        self._clicks.down(ms.pt.x, ms.pt.y)
                    elif w_param == WM_LBUTTONUP:
                        ms = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                        if self._clicks.up(ms.pt.x, ms.pt.y, time.time()):
                            self._fire("mouse_select_click"
                                       if self._clicks.last_kind == "multi"
                                       else "mouse_select")
            except Exception:
                pass
            return _user32.CallNextHookEx(self._mouse_hook, n_code, w_param, l_param)

        def _hook_proc(self, n_code, w_param, l_param):
            # 這個回呼必須「快」，否則 Windows 會因逾時把掛鉤拆掉。
            # 這裡只做狀態判斷與送出訊號，不做任何耗時工作。
            try:
                if n_code == HC_ACTION:
                    kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    vk = kb.vkCode
                    is_ctrl = vk in (VK_LCONTROL, VK_RCONTROL, VK_CONTROL)
                    if w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                        if is_ctrl:
                            if not self._ctrl_down:
                                self._ctrl_down = True
                                self._other_key_since_ctrl = False
                                self._ctrl_down_at = time.time()
                        else:
                            self._other_key_since_ctrl = True
                    elif w_param in (WM_KEYUP, WM_SYSKEYUP) and is_ctrl:
                        self._ctrl_down = False
                        now = time.time()
                        held = now - self._ctrl_down_at if self._ctrl_down_at else 0.0
                        # 按太久的不算輕點：那是「按住 Ctrl 做事」，例如在
                        # Excel 裡複選儲存格。這種時候使用者沒有要翻譯任何
                        # 東西，插進去送 Ctrl+C 會打斷他的操作。
                        if is_ctrl_tap(held, self._other_key_since_ctrl,
                                       self._max_tap_hold):
                            if now - self._last_ctrl_tap <= self._interval:
                                self._last_ctrl_tap = 0.0
                                self._fire("double_ctrl")
                            else:
                                self._last_ctrl_tap = now
                        else:
                            self._last_ctrl_tap = 0.0
            except Exception:
                pass
            # 永遠往下傳，絕不攔截一般按鍵
            return _user32.CallNextHookEx(self._hook, n_code, w_param, l_param)

        def _fire(self, action: str) -> None:
            try:
                self._on_action(action)
            except Exception:
                pass


# ------------------------------------------------------------ 非 Windows 備援
else:
    class HotkeyManager:  # type: ignore[no-redef]
        """非 Windows 的簡易備援，使用 pynput；無法獨佔按鍵。"""

        def __init__(self, on_action: Callable[[str], None]):
            self._on_action = on_action
            self._listener = None
            self.failed: list[str] = []
            self.mouse_hook_active = False   # 此平台不支援，恆為 False

        def start(self, bindings: dict, double_ctrl: bool, interval: float,
                  watch_mouse: bool = False, min_drag_px: int = 12,
                  cooldown: float = 0.8, multi_click: bool = True) -> None:
            self.stop()
            try:
                from pynput import keyboard
            except Exception:
                self.failed = ["此平台需要安裝 pynput 才能使用全域熱鍵"]
                return

            combos = {}
            for action, binding in (bindings or {}).items():
                if not isinstance(binding, dict) or not binding.get("key"):
                    continue
                mods = []
                if binding.get("ctrl"):
                    mods.append("<ctrl>")
                if binding.get("alt"):
                    mods.append("<alt>")
                if binding.get("shift"):
                    mods.append("<shift>")
                if binding.get("win"):
                    mods.append("<cmd>")
                if not mods:
                    continue
                combo = "+".join(mods + [str(binding["key"]).lower()])
                combos[combo] = (lambda a=action: self._on_action(a))

            if combos:
                self._listener = keyboard.GlobalHotKeys(combos)
                self._listener.daemon = True
                self._listener.start()

        def stop(self) -> None:
            if self._listener is not None:
                try:
                    self._listener.stop()
                except Exception:
                    pass
                self._listener = None

        def reload(self, bindings: dict, double_ctrl: bool, interval: float,
                   watch_mouse: bool = False, min_drag_px: int = 12,
                   cooldown: float = 0.8) -> None:
            self.start(bindings, double_ctrl, interval, watch_mouse,
                       min_drag_px, cooldown)
