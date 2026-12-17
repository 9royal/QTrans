"""驗證剪貼簿的「整組格式備份還原」真的沒問題。

為什麼需要這支工具：這次修正動到的是 Win32 剪貼簿 API，寫錯的後果
不是「功能沒用」，而是「把使用者的剪貼簿弄壞」—— 比原本的問題嚴重。
而這段程式碼只能在 Windows 上跑，開發時測不到。所以在真正開始用之前，
先用這支工具確認一次。

它會：
  1. 列出你現在剪貼簿裡有哪些格式
  2. 做一次快照，然後故意把剪貼簿覆蓋掉
  3. 還原，再列一次格式
  4. 逐一比對：格式有沒有少、內容有沒有變

用法：
  1. 先去 Word 或 Excel 複製一段「有格式」的東西（不要只複製純文字）
  2. 雙擊「檢查剪貼簿.bat」
"""
from __future__ import annotations

import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

_buf = io.StringIO()


def say(line: str = "") -> None:
    print(line, flush=True)
    _buf.write(line + "\n")


def finish(code: int = 0) -> None:
    try:
        (ROOT / "CLIPBOARD-CHECK.txt").write_text(_buf.getvalue(), encoding="utf-8")
        say()
        say(f"報告已寫入：{ROOT / 'CLIPBOARD-CHECK.txt'}")
        say("請回對話告訴 Claude「跑好了」。")
    except Exception as exc:
        print(f"報告寫入失敗：{exc}")
    print()
    try:
        input("按 Enter 關閉...")
    except Exception:
        pass
    sys.exit(code)


say("剪貼簿備份還原　驗證工具")
say("=" * 58)
say(f"平台：{sys.platform}　Python {sys.version.split()[0]}")
say()

if sys.platform != "win32":
    say("這支工具只能在 Windows 上執行。")
    finish(1)

try:
    from qtrans import capture
except Exception as exc:
    say(f"無法載入 qtrans.capture：{exc}")
    finish(1)

if not hasattr(capture, "_clipboard_snapshot"):
    say("這個版本的 capture.py 還沒有全格式備份功能。")
    say("請先更新程式（git pull）再跑一次。")
    finish(1)


# ------------------------------------------------------------ 格式名稱
import ctypes
from ctypes import wintypes

_user32 = ctypes.windll.user32
_user32.GetClipboardFormatNameW.argtypes = [wintypes.UINT, wintypes.LPWSTR, ctypes.c_int]
_user32.GetClipboardFormatNameW.restype = ctypes.c_int

STANDARD = {
    1: "CF_TEXT（純文字）",
    2: "CF_BITMAP（點陣圖，會跳過）",
    3: "CF_METAFILEPICT（中繼檔，會跳過）",
    7: "CF_OEMTEXT",
    8: "CF_DIB（點陣圖資料）",
    9: "CF_PALETTE（調色盤，會跳過）",
    13: "CF_UNICODETEXT（Unicode 文字）",
    14: "CF_ENHMETAFILE（中繼檔，會跳過）",
    15: "CF_HDROP（檔案清單）",
    16: "CF_LOCALE（地區設定）",
    17: "CF_DIBV5",
}


def fmt_name(fmt: int) -> str:
    if fmt in STANDARD:
        return STANDARD[fmt]
    buf = ctypes.create_unicode_buffer(256)
    if _user32.GetClipboardFormatNameW(fmt, buf, 256) > 0:
        return buf.value
    return f"（未命名格式 {fmt}）"


def describe(snapshot) -> list[str]:
    if snapshot is None:
        return ["<開不起來>"]
    return [f"{fmt:>6}  {len(data):>9,} bytes  {fmt_name(fmt)}" for fmt, data in snapshot]


# ------------------------------------------------------------ 開始
say("[1/4] 讀取目前剪貼簿的內容")
say()
say("      如果你還沒複製東西，請現在去 Word 或 Excel 複製一段有格式的內容，")
say("      再回來按 Enter。（直接按 Enter 就用現在剪貼簿裡的東西。）")
say()
try:
    input("      準備好了就按 Enter...")
except Exception:
    pass
say()

before = capture._clipboard_snapshot()
if before is None:
    say("  ✗ 剪貼簿開不起來（可能被其他程式鎖住）。")
    say("    關掉剪貼簿管理工具或遠端桌面後再試一次。")
    finish(1)

if not before:
    say("  ! 剪貼簿是空的。這樣測不出東西，請先複製一段內容再跑一次。")
    finish(1)

say(f"  找到 {len(before)} 種格式：")
say()
for line in describe(before):
    say("    " + line)
say()

text_before = capture._text_from_snapshot(before)
if text_before:
    preview = " ".join(text_before.split())[:60]
    say(f"  其中的純文字：{preview!r}")
else:
    say("  （裡面沒有純文字，可能是圖片或檔案）")
say()

# ------------------------------------------------------------ 覆蓋
say("[2/4] 故意把剪貼簿覆蓋掉（模擬取字的過程）")
capture._write_clipboard("這是覆蓋用的測試字串，看到它代表還原失敗。")
after_overwrite = capture._clipboard_snapshot()
say(f"  覆蓋後剩下 {len(after_overwrite or [])} 種格式")
say()

# ------------------------------------------------------------ 還原
say("[3/4] 還原")
ok = capture._clipboard_restore(before)
say(f"  還原函式回報：{'成功' if ok else '失敗'}")
after = capture._clipboard_snapshot()
say(f"  還原後有 {len(after or [])} 種格式：")
say()
for line in describe(after):
    say("    " + line)
say()

# ------------------------------------------------------------ 比對
say("[4/4] 逐一比對")
say()

before_map = dict(before)
after_map = dict(after or [])

missing = [f for f in before_map if f not in after_map]
extra = [f for f in after_map if f not in before_map]
changed = [f for f in before_map
           if f in after_map and before_map[f] != after_map[f]]

problems = 0

if missing:
    problems += 1
    say(f"  ✗ 少了 {len(missing)} 種格式：")
    for f in missing:
        say(f"      {f}  {fmt_name(f)}")
else:
    say("  ✓ 沒有任何格式遺失")

if changed:
    # CF_LOCALE 之類的格式由系統重新產生，內容有差是正常的。
    real = [f for f in changed if f != 16]
    if real:
        problems += 1
        say(f"  ✗ {len(real)} 種格式的內容變了：")
        for f in real:
            say(f"      {f}  {fmt_name(f)}："
                f"{len(before_map[f]):,} → {len(after_map[f]):,} bytes")
    else:
        say("  ✓ 內容都一致（CF_LOCALE 由系統重產，不計）")
else:
    say("  ✓ 每一種格式的內容都一模一樣")

if extra:
    say(f"  ! 多出 {len(extra)} 種格式（通常是系統自動補的，不影響貼上）：")
    for f in extra:
        say(f"      {f}  {fmt_name(f)}")

text_after = capture._text_from_snapshot(after)
if text_before and text_after != text_before:
    problems += 1
    say(f"  ✗ 純文字對不上：{text_after[:40]!r}")
elif text_before:
    say("  ✓ 純文字一致")

say()
say("=" * 58)
if problems:
    say("  結論：還原不完整，請勿使用這個版本")
    say("=" * 58)
    say()
    say("  請把這份報告回報給 Claude。在修好之前，")
    say("  可以先在設定裡關掉「選取即翻譯」，改用 Ctrl+Q，")
    say("  並且避免在複製重要格式內容之後馬上用翻譯功能。")
else:
    say("  結論：還原完整，可以正常使用")
    say("=" * 58)
    say()
    say("  現在剪貼簿裡還是你原本複製的東西 —— 可以直接去貼上看看，")
    say("  格式應該完全沒有變。")

finish(1 if problems else 0)
