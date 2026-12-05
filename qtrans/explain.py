"""解釋模式：把文字、截圖或照片交給 LLM，請它說明內容（不是翻譯）。

和翻譯共用引擎設定（金鑰、模型），但提示詞不同，而且圖片是「直接給模型看」，
不先做 OCR —— 圖表、示意圖、實驗裝置照片的重點常常不在文字上，
先轉成文字反而把最需要解釋的部分丟掉了。

只有 LLM 引擎能做解釋：Gemini、Claude、ChatGPT、OpenAI 相容端點。
"""
from __future__ import annotations

import base64
import json
import threading
from typing import Callable

from . import config as cfgmod
from . import engines as enginesmod

LLM_IDS = ("gemini", "claude", "chatgpt", "openai")

DEFAULT_EXPLAIN_PROMPT = (
    "你是一位耐心、講求正確的老師。請用 {target_name} 說明與解釋下面的內容，"
    "讓沒有背景知識的讀者也看得懂（繁體中文請用臺灣用語）。\n"
    "- 先用一兩句話講出這段內容在說什麼、重點是什麼。\n"
    "- 解釋關鍵的專有名詞、概念、公式或背景。\n"
    "- 內容是外文時，附上關鍵句子的翻譯。\n"
    "- 是圖片時，連同圖表、圖示、照片中的物品一起說明。\n"
    "- 內容有錯誤、過時或容易誤解的地方，請直接指出。\n"
    "- 用 Markdown 條列，精簡清楚，不要客套開場或結尾。\n"
    "<content>\n{text}\n</content>"
)

IMAGE_PLACEHOLDER = "（內容在附上的圖片裡）"


def build_prompt(cfg: dict, text: str, target: str) -> str:
    template = ((cfg.get("explain") or {}).get("prompt") or "").strip() or DEFAULT_EXPLAIN_PROMPT
    return template.replace("{target_name}", cfgmod.llm_lang_name(target)).replace(
        "{text}", text or IMAGE_PLACEHOLDER)


def available(cfg: dict) -> list[str]:
    out = []
    for eid in LLM_IDS:
        cls = enginesmod.ENGINES.get(eid)
        if not cls or cls(cfg).unavailable_reason():
            continue
        if eid == "openai":
            # 相容端點的預設網址就是 OpenAI 官方，沒填金鑰也會被當成「可用」。
            # 那種情況送出去只會拿到 401，不如老實說沒有可用的 AI 引擎。
            opts = (cfg.get("engines") or {}).get("openai") or {}
            if ("api.openai.com" in (opts.get("base_url") or "")
                    and not (opts.get("api_key") or "").strip()):
                continue
        out.append(eid)
    return out


def chain(cfg: dict, preferred: str = "") -> list[str]:
    """決定要依序嘗試哪些 LLM。

    優先順序：彈窗或主視窗目前選的引擎（若是 LLM）→ 設定裡指定的解釋引擎
    → 備援順序中其他可用的 LLM。翻譯引擎選的是 Google／DeepL 時，
    就直接從後兩者開始，不必讓使用者先手動切換。
    """
    usable = available(cfg)
    order: list[str] = []
    configured = ((cfg.get("explain") or {}).get("engine") or "auto").lower()
    for eid in (preferred, configured if configured != "auto" else ""):
        if eid in usable and eid not in order:
            order.append(eid)
    if cfg.get("auto_fallback", True) or not order:
        for eid in list(cfg.get("fallback_order") or []) + list(LLM_IDS):
            if eid in usable and eid not in order:
                order.append(eid)
    return order


# --------------------------------------------------------------------------
def _ask_gemini(eng, prompt, image, on_token, cancel) -> tuple[str, str]:
    key = (eng.opts.get("api_key") or "").strip()
    model = (eng.opts.get("model") or "gemini-3.8-flash").strip()
    parts = []
    if image is not None:
        parts.append({"inline_data": {"mime_type": image.mime,
                                      "data": base64.b64encode(image.encoded).decode("ascii")}})
    parts.append({"text": prompt})
    payload = {"contents": [{"role": "user", "parts": parts}],
               "generationConfig": {"temperature": 0.3}}
    resp = eng._open_stream(
        f"{eng.BASE}/models/{model}:streamGenerateContent?alt=sse",
        {"x-goog-api-key": key, "Content-Type": "application/json"}, payload)
    out: list[str] = []
    blocked = ""
    for data in eng._sse_payloads(resp, cancel):
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        reason = (chunk.get("promptFeedback") or {}).get("blockReason")
        if reason:
            blocked = reason
            continue
        for cand in chunk.get("candidates") or []:
            for part in ((cand.get("content") or {}).get("parts") or []):
                piece = part.get("text") or ""
                if piece:
                    out.append(piece)
                    on_token(piece)
    if not out and blocked:
        raise enginesmod.EngineError(f"內容被模型拒絕處理（{blocked}）。")
    return "".join(out), f"Gemini · {model}"


def _ask_claude(eng, prompt, image, on_token, cancel) -> tuple[str, str]:
    content: list = []
    if image is not None:
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": image.mime,
            "data": base64.standard_b64encode(image.encoded).decode("ascii")}})
    content.append({"type": "text", "text": prompt})
    message = eng.complete(content, cancel, on_token)
    return eng._text_of(message), eng._label(message)


def _ask_openai(eng, prompt, image, on_token, cancel, official: bool) -> tuple[str, str]:
    key = (eng.opts.get("api_key") or "").strip()
    if official:
        if not key:
            raise enginesmod.EngineError("尚未設定 ChatGPT（OpenAI）API 金鑰。")
        base = eng.BASE
        model = (eng.opts.get("model") or eng.DEFAULT_MODEL).strip()
    else:
        base = (eng.opts.get("base_url") or "https://api.openai.com/v1").strip().rstrip("/")
        model = (eng.opts.get("model") or "gpt-4o-mini").strip()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    content: list = [{"type": "text", "text": prompt}]
    if image is not None:
        url = f"data:{image.mime};base64," + base64.b64encode(image.encoded).decode("ascii")
        content.append({"type": "image_url", "image_url": {"url": url}})
    payload = {"model": model, "stream": True,
               "messages": [{"role": "user", "content": content}]}
    if official:
        effort = (eng.opts.get("reasoning_effort") or "").strip()
        if effort:
            payload["reasoning_effort"] = effort
    resp = eng._open_stream(f"{base}/chat/completions", headers, payload)
    out: list[str] = []
    for data in eng._sse_payloads(resp, cancel):
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        for choice in chunk.get("choices") or []:
            piece = (choice.get("delta") or {}).get("content") or ""
            if piece:
                out.append(piece)
                on_token(piece)
    label = "ChatGPT" if official else "OpenAI 相容"
    return "".join(out), f"{label} · {model}"


def ask(engine_id: str, cfg: dict, prompt: str, image=None,
        on_token: Callable[[str], None] = lambda _p: None,
        cancel: threading.Event | None = None) -> tuple[str, str]:
    """送出一次解釋請求（串流）。回傳 (說明文字, 顯示用的引擎名稱)。"""
    cls = enginesmod.ENGINES.get(engine_id)
    if engine_id not in LLM_IDS or cls is None:
        raise enginesmod.EngineError(f"{engine_id} 不支援解釋功能。")
    eng = cls(cfg, cancel)
    reason = eng.unavailable_reason()
    if reason:
        raise enginesmod.EngineError(reason)
    if engine_id == "gemini":
        text, label = _ask_gemini(eng, prompt, image, on_token, cancel)
    elif engine_id == "claude":
        text, label = _ask_claude(eng, prompt, image, on_token, cancel)
    else:
        text, label = _ask_openai(eng, prompt, image, on_token, cancel,
                                  official=(engine_id == "chatgpt"))
    text = (text or "").strip()
    if not text:
        raise enginesmod.EngineError("模型沒有回傳任何內容。", retryable=True)
    return text, label
