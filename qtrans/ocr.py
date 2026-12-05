"""圖片文字辨識（OCR）：截圖翻譯與照片翻譯共用。

流程刻意拆成兩段：「圖片 → 文字」在這裡做，「文字 → 譯文」交回原本的翻譯
流程。好處是串流、引擎備援、歷史紀錄、彈窗與主視窗全部沿用，不必為圖片
另外寫一套；使用者也看得到辨識出來的原文，辨識錯了一眼就知道。

三種辨識方式：

  windows —— Windows 10/11 內建 OCR（Windows.Media.Ocr）。離線、免費、快，
             但需要安裝對應語言的 OCR 元件；照片、手寫、斜拍的效果普通。
  gemini  —— 用已設定的 Gemini 金鑰做視覺辨識。照片、手寫、多欄排版、
             直書都辨識得很好，但要連網、會用到 API 額度。
  openai  —— OpenAI 相容端點的視覺模型（gpt-4o-mini、本地的 llava 等）。

  claude / chatgpt —— 用已設定的 Claude 或 ChatGPT 金鑰做視覺辨識。

「auto」：依序試 Gemini → Claude → ChatGPT（有金鑰的才試），
都沒有或都失敗再退回 Windows 內建 OCR。

這個模組不依賴 Qt：圖片在主執行緒先轉成 ImagePayload（PNG/JPEG 與 BGRA 原始
像素各一份），這裡只處理位元組，所以能在沒有 Qt 的測試環境驗證。
"""
from __future__ import annotations

import base64
import json
import re
import sys
import threading
from dataclasses import dataclass

from . import engines as enginesmod

IS_WINDOWS = sys.platform == "win32"

OCR_PROMPT = (
    "Transcribe ALL text visible in this image exactly as written, in its original language.\n"
    "Rules:\n"
    "- Output ONLY the transcribed text. Do not translate, summarize, describe or explain.\n"
    "- Follow natural reading order. Keep paragraphs and line breaks; join lines that are\n"
    "  just visual wrapping of the same sentence.\n"
    "- Keep list numbering, math symbols and units as they appear.\n"
    "- Ignore decorative UI elements such as icons, but keep button and menu labels.\n"
    "- If there is no readable text, output exactly: [NO_TEXT]"
)

NO_TEXT_MARK = "[NO_TEXT]"

ENGINE_LABELS = {
    "auto": "自動（有雲端金鑰用雲端視覺，否則用 Windows 內建）",
    "windows": "Windows 內建 OCR（離線、免費）",
    "gemini": "Gemini 視覺辨識（照片、手寫效果最好）",
    "claude": "Claude 視覺辨識（Anthropic）",
    "chatgpt": "ChatGPT 視覺辨識（OpenAI）",
    "openai": "OpenAI 相容端點（需支援圖片的模型）",
}

CLOUD_IDS = ("gemini", "claude", "chatgpt", "openai")


class OcrError(RuntimeError):
    pass


@dataclass
class ImagePayload:
    """一張已經準備好送辨識的圖片。

    encoded / mime  —— 給雲端模型用（PNG 或 JPEG）。
    bgra            —— 給 Windows OCR 用的原始像素（預乘 alpha 的 BGRA8）。
    """
    encoded: bytes
    mime: str
    bgra: bytes
    width: int
    height: int


@dataclass
class OcrResult:
    text: str
    engine: str     # 顯示用名稱


# --------------------------------------------------------------------------
# 文字整理
# --------------------------------------------------------------------------
# 中日韓文字與全形標點。Windows OCR 會把每個漢字當成一個「字詞」，
# 行文字變成「光 合 作 用 是 …」，要把這些多餘的空白拿掉。
_CJK_CLASS = (r"　-〿぀-ヿ㐀-䶿一-鿿"
              r"가-힯豈-﫿＀-￯")
_CJK_GAP = re.compile(rf"(?<=[{_CJK_CLASS}])[ \t]+(?=[{_CJK_CLASS}])")


def tidy_line(line: str) -> str:
    """拿掉漢字之間多餘的空白；英文單字之間的空白保留。"""
    return _CJK_GAP.sub("", line.strip())


def tidy_text(text: str) -> str:
    """整理模型或 OCR 回傳的整段文字。"""
    text = (text or "").replace("\r\n", "\n").strip()
    # 模型偶爾會包 markdown 圍籬
    fence = re.match(r"^```[a-zA-Z]*\n(.*)\n```$", text, re.S)
    if fence:
        text = fence.group(1).strip()
    if text.strip() == NO_TEXT_MARK:
        return ""
    lines = [tidy_line(ln) for ln in text.split("\n")]
    # 連續空行壓成一行
    out: list[str] = []
    for ln in lines:
        if not ln and out and not out[-1]:
            continue
        out.append(ln)
    return "\n".join(out).strip()


# --------------------------------------------------------------------------
# Windows 內建 OCR
# --------------------------------------------------------------------------
_WIN_MISSING = (
    "Windows 內建 OCR 需要額外套件，請在 QTrans 資料夾執行：\n"
    "pip install -r requirements.txt\n"
    "（需要 Python 3.11 以上）"
)


def _import_winrt():
    from winrt.windows.media.ocr import OcrEngine                       # noqa: F401
    from winrt.windows.graphics.imaging import (                        # noqa: F401
        BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap)
    from winrt.windows.globalization import Language                    # noqa: F401
    import winrt.windows.foundation                                     # noqa: F401
    import winrt.windows.foundation.collections                         # noqa: F401
    return True


def windows_unavailable_reason() -> str:
    if not IS_WINDOWS:
        return "只有 Windows 有內建 OCR"
    try:
        _import_winrt()
    except Exception:
        return _WIN_MISSING
    return ""


def windows_languages() -> list[tuple[str, str]]:
    """這台電腦已安裝的 OCR 語言：[(BCP-47 代碼, 顯示名稱), ...]。"""
    if windows_unavailable_reason():
        return []
    try:
        from winrt.windows.media.ocr import OcrEngine
        return [(lang.language_tag, lang.display_name)
                for lang in OcrEngine.available_recognizer_languages]
    except Exception:
        return []


def _ensure_apartment() -> None:
    """背景執行緒第一次碰 WinRT 前要先進 COM 的 MTA。

    已經初始化過（或主執行緒是 STA）時會丟例外，忽略即可。
    """
    try:
        from winrt.runtime import ApartmentType, init_apartment
        init_apartment(ApartmentType.MTA)
    except Exception:
        pass


def _windows_engine(lang_tag: str):
    from winrt.windows.globalization import Language
    from winrt.windows.media.ocr import OcrEngine

    if lang_tag:
        engine = OcrEngine.try_create_from_language(Language(lang_tag))
        if engine is None:
            raise OcrError(
                f"這台電腦沒有安裝「{lang_tag}」的 OCR 元件。\n"
                "請到 Windows 設定 → 時間與語言 → 語言與地區，"
                "在該語言的「語言選項」裡安裝「光學字元辨識」。")
        return engine
    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        raise OcrError(
            "Windows 找不到可用的 OCR 語言。\n"
            "請到 Windows 設定 → 時間與語言 → 語言與地區，"
            "替「中文（台灣）」或「English」安裝「光學字元辨識」元件。")
    return engine


def recognize_windows(img: ImagePayload, lang_tag: str = "") -> OcrResult:
    reason = windows_unavailable_reason()
    if reason:
        raise OcrError(reason)

    import asyncio

    from winrt.windows.graphics.imaging import (
        BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap)
    from winrt.windows.media.ocr import OcrEngine

    _ensure_apartment()
    engine = _windows_engine(lang_tag)

    limit = int(OcrEngine.max_image_dimension or 0)
    if limit and (img.width > limit or img.height > limit):
        raise OcrError(f"圖片太大（上限 {limit} 像素），請框選小一點的範圍。")

    bitmap = SoftwareBitmap.create_copy_from_buffer(
        img.bgra, BitmapPixelFormat.BGRA8, img.width, img.height,
        BitmapAlphaMode.PREMULTIPLIED)

    async def _run():
        return await engine.recognize_async(bitmap)

    result = asyncio.run(_run())
    # 逐行重組，而不是直接用 result.text —— 後者把所有行用空白接成一整行，
    # 段落與條列全部消失。
    lines = [tidy_line(line.text) for line in (result.lines or [])]
    lang = getattr(engine.recognizer_language, "language_tag", "") or lang_tag
    label = f"Windows OCR · {lang}" if lang else "Windows OCR"
    return OcrResult(text=tidy_text("\n".join(lines)), engine=label)


# --------------------------------------------------------------------------
# 雲端視覺模型
# --------------------------------------------------------------------------
def _vision(engine_cls, cfg: dict, cancel):
    """借用翻譯引擎的設定、連線池、重試與錯誤訊息。"""
    eng = engine_cls(cfg, cancel)
    reason = eng.unavailable_reason()
    if reason:
        raise OcrError(reason)
    return eng


def recognize_gemini(img: ImagePayload, cfg: dict,
                     cancel: threading.Event | None = None) -> OcrResult:
    eng = _vision(enginesmod.Gemini, cfg, cancel)
    key = (eng.opts.get("api_key") or "").strip()
    model = (eng.opts.get("model") or "gemini-3.8-flash").strip()
    payload = {
        "contents": [{"role": "user", "parts": [
            {"inline_data": {"mime_type": img.mime,
                             "data": base64.b64encode(img.encoded).decode("ascii")}},
            {"text": OCR_PROMPT},
        ]}],
        "generationConfig": {"temperature": 0},
    }
    data = eng._post_json(
        f"{eng.BASE}/models/{model}:generateContent",
        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
        data=json.dumps(payload).encode("utf-8"),
        timeout=max(int(eng.timeout), 30),
    )
    try:
        parts = data["candidates"][0]["content"]["parts"]
        out = "".join(p.get("text", "") for p in parts)
    except (KeyError, IndexError, TypeError) as exc:
        blocked = (data.get("promptFeedback") or {}).get("blockReason")
        if blocked:
            raise OcrError(f"圖片被模型拒絕處理（{blocked}）。") from exc
        raise OcrError(f"回應格式不符：{str(data)[:300]}") from exc
    return OcrResult(text=tidy_text(out), engine=f"Gemini 視覺 · {model}")


def recognize_claude(img: ImagePayload, cfg: dict,
                     cancel: threading.Event | None = None) -> OcrResult:
    eng = _vision(enginesmod.Claude, cfg, cancel)
    content = [
        {"type": "image", "source": {
            "type": "base64", "media_type": img.mime,
            "data": base64.standard_b64encode(img.encoded).decode("ascii")}},
        {"type": "text", "text": OCR_PROMPT},
    ]
    message = eng.complete(content, cancel)
    served = getattr(message, "model", "") or eng._model()
    return OcrResult(text=tidy_text(eng._text_of(message)), engine=f"Claude 視覺 · {served}")


def recognize_openai(img: ImagePayload, cfg: dict,
                     cancel: threading.Event | None = None,
                     official: bool = False) -> OcrResult:
    """official=True 走 ChatGPT（OpenAI 官方）的金鑰與模型，否則走相容端點。"""
    cls = enginesmod.ChatGPT if official else enginesmod.OpenAICompatible
    eng = _vision(cls, cfg, cancel)
    key = (eng.opts.get("api_key") or "").strip()
    if official:
        base = cls.BASE
        model = (eng.opts.get("model") or cls.DEFAULT_MODEL).strip()
    else:
        base = (eng.opts.get("base_url") or "https://api.openai.com/v1").strip().rstrip("/")
        model = (eng.opts.get("model") or "gpt-4o-mini").strip()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data_url = f"data:{img.mime};base64," + base64.b64encode(img.encoded).decode("ascii")
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": OCR_PROMPT},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]}],
    }
    if official:
        # GPT-5 系列是推理模型，不接受 temperature
        effort = (eng.opts.get("reasoning_effort") or "").strip()
        if effort:
            payload["reasoning_effort"] = effort
    else:
        payload["temperature"] = 0
    data = eng._post_json(f"{base}/chat/completions", headers=headers,
                          data=json.dumps(payload).encode("utf-8"),
                          timeout=max(int(eng.timeout), 30))
    try:
        out = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise OcrError(f"回應格式不符：{str(data)[:300]}") from exc
    if isinstance(out, list):     # 少數相容端點回傳內容片段陣列
        out = "".join(p.get("text", "") for p in out if isinstance(p, dict))
    label = "ChatGPT 視覺" if official else "OpenAI 相容"
    return OcrResult(text=tidy_text(out or ""), engine=f"{label} · {model}")


# --------------------------------------------------------------------------
# 選擇與備援
# --------------------------------------------------------------------------
def _available(engine_id: str, cfg: dict) -> bool:
    if engine_id == "windows":
        return not windows_unavailable_reason()
    if engine_id == "gemini":
        return not enginesmod.Gemini(cfg).unavailable_reason()
    if engine_id == "claude":
        return not enginesmod.Claude(cfg).unavailable_reason()
    if engine_id == "chatgpt":
        return not enginesmod.ChatGPT(cfg).unavailable_reason()
    if engine_id == "openai":
        return not enginesmod.OpenAICompatible(cfg).unavailable_reason()
    return False


def chain(cfg: dict) -> list[str]:
    """依設定決定要依序嘗試哪些辨識方式。

    指定了某一種就只用那一種（使用者明確選的，失敗要讓他知道，
    不要默默換掉）；auto 才做備援。
    """
    choice = ((cfg.get("ocr") or {}).get("engine") or "auto").lower()
    if choice in ("windows",) + CLOUD_IDS:
        return [choice]
    # 雲端視覺模型先（照片、手寫準），都沒有或都失敗再用離線的 Windows OCR
    return [eid for eid in ("gemini", "claude", "chatgpt", "windows") if _available(eid, cfg)]


def recognize(img: ImagePayload, cfg: dict,
              cancel: threading.Event | None = None) -> OcrResult:
    order = chain(cfg)
    if not order:
        raise OcrError(
            "沒有可用的文字辨識方式。請擇一設定：\n"
            "・到「設定 → 翻譯引擎」填入 Gemini、Claude 或 ChatGPT 金鑰（照片效果最好）\n"
            "・或執行 pip install -r requirements.txt 啟用 Windows 內建 OCR")

    lang_tag = ((cfg.get("ocr") or {}).get("windows_lang") or "").strip()
    errors: list[tuple[str, Exception]] = []
    for engine_id in order:
        if cancel is not None and cancel.is_set():
            raise enginesmod.Cancelled()
        try:
            if engine_id == "windows":
                return recognize_windows(img, lang_tag)
            if engine_id == "gemini":
                return recognize_gemini(img, cfg, cancel)
            if engine_id == "claude":
                return recognize_claude(img, cfg, cancel)
            if engine_id == "chatgpt":
                return recognize_openai(img, cfg, cancel, official=True)
            if engine_id == "openai":
                return recognize_openai(img, cfg, cancel)
        except enginesmod.Cancelled:
            raise
        except Exception as exc:
            errors.append((ENGINE_LABELS.get(engine_id, engine_id), exc))

    if len(errors) == 1:
        raise OcrError(str(errors[0][1]))
    lines = ["所有辨識方式都失敗：", ""]
    lines += [f"・{label}：{exc}" for label, exc in errors]
    raise OcrError("\n".join(lines))


# --------------------------------------------------------------------------
# 自我檢測：python -m qtrans.ocr
# --------------------------------------------------------------------------
def _self_test() -> int:
    """在使用者的電腦上確認 Windows OCR 真的能用。

    Windows OCR 是 WinRT API，開發環境（Linux 容器）沒辦法實測，
    只能靠這個指令在實機驗證：畫一張有中英文的圖，丟給 OCR 看認不認得。
    """
    print(f"平台        ：{sys.platform}")
    print(f"Python      ：{sys.version.split()[0]}")
    reason = windows_unavailable_reason()
    if reason:
        print(f"\n✗ Windows 內建 OCR 無法使用：\n{reason}")
        print("\n（截圖翻譯仍可改用 Gemini 視覺辨識：設定 → 截圖與圖片）")
        return 1

    langs = windows_languages()
    print("已安裝的 OCR 語言：")
    for tag, name in langs:
        print(f"  ・{name}（{tag}）")
    if not any(tag.lower().startswith("zh") for tag, _ in langs):
        print("\n⚠ 沒有中文 OCR 元件，中文截圖會辨識不出來。安裝方式：")
        print("  設定 → 時間與語言 → 語言與地區 → 中文（台灣）→ 語言選項 → 光學字元辨識")

    try:
        from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QPainter
    except Exception as exc:
        print(f"\n✗ 無法載入 PySide6：{exc}")
        return 1
    app = QGuiApplication.instance() or QGuiApplication([])   # noqa: F841
    from .ui_snip import prepare_image

    image = QImage(900, 160, QImage.Format_RGB32)
    image.fill(QColor("white"))
    painter = QPainter(image)
    font = QFont("Microsoft JhengHei")
    font.setPixelSize(44)
    painter.setFont(font)
    painter.setPen(QColor("black"))
    painter.drawText(30, 70, "Photosynthesis 光合作用")
    painter.drawText(30, 135, "Hello World 2026")
    painter.end()

    try:
        result = recognize_windows(prepare_image(image))
    except Exception as exc:
        print(f"\n✗ 辨識時發生錯誤：{type(exc).__name__}: {exc}")
        return 1
    print(f"\n使用引擎    ：{result.engine}")
    print("辨識結果    ：")
    for line in result.text.splitlines():
        print(f"  {line}")
    if "Hello" in result.text or "Photosynthesis" in result.text:
        print("\n✓ Windows 內建 OCR 正常。")
        return 0
    print("\n✗ 有執行但沒認出測試文字，請把上面的輸出貼給開發者。")
    return 1


if __name__ == "__main__":
    sys.exit(_self_test())
