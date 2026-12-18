"""QTrans 驗證測試。

涵蓋：匯入、設定、金鑰加密與遷移、引擎回應解析、SSE 串流、取消機制、
長文切塊、熱鍵對應、語言判斷、歷史紀錄、朗讀切塊。
"""
import json
import os
import sys
import time
import pathlib
import tempfile
import threading
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, PROJECT)

_tmp = tempfile.mkdtemp(prefix="qtrans-test-")
os.environ["XDG_CONFIG_HOME"] = _tmp
os.environ.pop("APPDATA", None)

import qt_stub
qt_stub.install()

PASS, FAIL = [], []


def check(name, fn):
    try:
        fn()
        PASS.append(name)
    except Exception as exc:
        FAIL.append((name, f"{type(exc).__name__}: {exc}", traceback.format_exc()))


def run(group):
    for name, fn in group:
        check(name, fn)


def _patch(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    return lambda: setattr(obj, name, old)


class FakeResp:
    def __init__(self, payload=None, status=200, text="", headers=None):
        self._payload, self.status_code = payload, status
        self.text = text or json.dumps(payload or {})
        self.headers = headers or {}

    def close(self):
        pass

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeStream:
    """模擬 requests 的串流回應。

    刻意忠實重現兩個真實行為，否則測試會漏掉編碼問題：
      1. iter_lines() 吐的是「位元組」，不是字串。
      2. SSE 的 Content-Type 不帶 charset 時，requests 會把 encoding
         退回 ISO-8859-1 —— 用它解 UTF-8 中文就會變成亂碼。
    早期版本的假串流直接吐 str，繞過了解碼層，所以沒抓到那個 bug。
    """

    def __init__(self, lines, status=200, text="", headers=None,
                 encoding="ISO-8859-1"):
        self._lines = [ln.encode("utf-8") if isinstance(ln, str) else ln
                       for ln in lines]
        self.status_code, self.text = status, text
        self.headers = headers or {"Content-Type": "text/event-stream"}
        self.encoding = encoding
        self.closed = False

    def iter_lines(self, decode_unicode=False):
        for raw in self._lines:
            # decode_unicode=True 會沿用 self.encoding，正是當初的坑
            yield raw.decode(self.encoding, "replace") if decode_unicode else raw

    def close(self):
        self.closed = True


class FakeSession:
    """假的連線池。engines 現在統一走 request()，但保留 get/post 以防萬一。"""

    def __init__(self, get=None, post=None):
        self._get, self._post = get, post
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method.upper(), url))
        if method.upper() == "GET":
            return self._get(url, **kw)
        return self._post(url, **kw)

    def get(self, url, **kw):
        return self._get(url, **kw)

    def post(self, url, **kw):
        return self._post(url, **kw)


# ---------------------------------------------------------------- 1. 匯入
MODULES = ["keyvault", "config", "engines", "capture", "history", "tts", "icons",
           "worker", "ui_popup", "ui_main", "startup", "ui_settings",
           "hotkeys", "app", "ocr", "ui_snip", "explain"]
for _m in MODULES:
    check(f"匯入 qtrans.{_m}", lambda m=_m: __import__(f"qtrans.{m}", fromlist=["x"]))

if FAIL:
    print("匯入階段就失敗，後續測試略過\n")
    for n, msg, tb in FAIL:
        print(f"✗ {n}\n{tb}")
    sys.exit(1)

from qtrans import config as cfgmod
from qtrans import capture, engines, hotkeys, keyvault, tts
from qtrans import app as appmod
from qtrans.history import History


# ------------------------------------------------- 2. 金鑰保險箱 (keyvault)
def t_vault_prefix():
    assert keyvault.is_encrypted("dpapi:v1:abc")
    assert not keyvault.is_encrypted("sk-plain-key")
    assert not keyvault.is_encrypted("")


def t_vault_empty():
    assert keyvault.encrypt("") == ""
    assert keyvault.decrypt("") == ("", "")


def t_vault_plaintext_passthrough():
    """舊版明文設定檔要能無痛讀取（遷移路徑）。"""
    plain, err = keyvault.decrypt("sk-old-plaintext-key")
    assert plain == "sk-old-plaintext-key" and err == ""


def t_vault_roundtrip_with_fake_dpapi():
    """用假的 DPAPI 後端驗證加解密邏輯（Linux 上沒有真的 DPAPI）。"""
    store = {}

    def fake_protect(raw):
        store["last"] = raw
        return b"ENC" + raw[::-1]

    def fake_unprotect(cipher):
        assert cipher.startswith(b"ENC")
        return cipher[3:][::-1]

    restores = [_patch(keyvault, "AVAILABLE", True),
                _patch(keyvault, "_protect", fake_protect),
                _patch(keyvault, "_unprotect", fake_unprotect)]
    try:
        enc = keyvault.encrypt("sk-secret-12345")
        assert keyvault.is_encrypted(enc), enc
        assert "sk-secret-12345" not in enc, "明文洩漏在密文裡"
        plain, err = keyvault.decrypt(enc)
        assert plain == "sk-secret-12345" and err == "", (plain, err)
    finally:
        for r in restores:
            r()


def t_vault_no_double_encrypt():
    """已經是密文的值不可以再被加密一次（存檔兩次就會解不開）。"""
    restores = [_patch(keyvault, "AVAILABLE", True),
                _patch(keyvault, "_protect", lambda raw: b"ENC" + raw)]
    try:
        once = keyvault.encrypt("abc")
        twice = keyvault.encrypt(once)
        assert once == twice, "重複加密了"
    finally:
        for r in restores:
            r()


def t_vault_decrypt_failure_is_graceful():
    """換電腦後解密失敗必須回傳錯誤訊息，而不是丟出例外。"""
    def boom(cipher):
        raise keyvault.VaultError("DPAPI 解密失敗：測試")

    restores = [_patch(keyvault, "AVAILABLE", True),
                _patch(keyvault, "_unprotect", boom)]
    try:
        plain, err = keyvault.decrypt("dpapi:v1:AAAA")
        assert plain == "" and "解密失敗" in err, (plain, err)
    finally:
        for r in restores:
            r()


def t_vault_corrupt_base64():
    restores = [_patch(keyvault, "AVAILABLE", True)]
    try:
        plain, err = keyvault.decrypt("dpapi:v1:!!!not-base64!!!")
        assert plain == "" and "損毀" in err, (plain, err)
    finally:
        for r in restores:
            r()


def t_vault_non_windows_honest():
    """非 Windows 不假裝有加密：encrypt 不加前綴。"""
    restore = _patch(keyvault, "AVAILABLE", False)
    try:
        assert keyvault.encrypt("abc") == "abc"
        assert not keyvault.is_encrypted(keyvault.encrypt("abc"))
    finally:
        restore()


run([("金鑰：前綴判斷", t_vault_prefix),
     ("金鑰：空值", t_vault_empty),
     ("金鑰：舊版明文可讀", t_vault_plaintext_passthrough),
     ("金鑰：加解密往返", t_vault_roundtrip_with_fake_dpapi),
     ("金鑰：不重複加密", t_vault_no_double_encrypt),
     ("金鑰：解密失敗優雅降級", t_vault_decrypt_failure_is_graceful),
     ("金鑰：Base64 損毀", t_vault_corrupt_base64),
     ("金鑰：非 Windows 誠實標示", t_vault_non_windows_honest)])


# ---------------------------------------------------------------- 3. 設定
def t_defaults():
    cfg = cfgmod.load()
    assert cfg["engine"] == "google_free", cfg["engine"]
    assert cfg["hotkeys"]["popup"]["key"] == "Q"
    assert cfg["engines"]["gemini"]["model"]
    assert cfg["stream_llm"] is True


def t_merge_keeps_defaults():
    cfgmod.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    cfgmod.CONFIG_PATH.write_text(
        json.dumps({"target_lang": "ja", "popup": {"width": 999}}), encoding="utf-8")
    cfg = cfgmod.load()
    assert cfg["target_lang"] == "ja"
    assert cfg["popup"]["width"] == 999
    assert cfg["popup"]["font_size"] == 13, "巢狀預設值沒補回來"
    assert cfg["engine"] == "google_free"
    cfgmod.CONFIG_PATH.unlink()


def t_save_roundtrip():
    cfg = cfgmod.load()
    cfg["target_lang"] = "ko"
    cfgmod.save(cfg)
    assert cfgmod.load()["target_lang"] == "ko"
    raw = cfgmod.CONFIG_PATH.read_text(encoding="utf-8")
    # 預設提示詞含中文，存檔必須維持可讀，不能變成 \uXXXX
    assert "臺灣用語" in raw, "中文被轉成跳脫字元"
    assert "\\u" not in raw
    cfgmod.CONFIG_PATH.unlink()


def t_corrupt_config():
    cfgmod.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    cfgmod.CONFIG_PATH.write_text("{ 壞掉的 json", encoding="utf-8")
    assert cfgmod.load()["engine"] == "google_free", "設定檔損毀時應回退預設值"
    cfgmod.CONFIG_PATH.unlink()


def t_config_encrypts_keys_on_disk():
    """最關鍵的一項：金鑰絕不以明文落地，但記憶體中仍是明文可用。"""
    restores = [_patch(keyvault, "AVAILABLE", True),
                _patch(keyvault, "_protect", lambda raw: b"ENC" + raw[::-1]),
                _patch(keyvault, "_unprotect", lambda c: c[3:][::-1])]
    try:
        cfg = cfgmod.load()
        cfg["engines"]["gemini"]["api_key"] = "AIza-SECRET-KEY"
        cfg["engines"]["deepl"]["api_key"] = "deepl-SECRET"
        cfgmod.save(cfg)

        raw = cfgmod.CONFIG_PATH.read_text(encoding="utf-8")
        assert "AIza-SECRET-KEY" not in raw, "Gemini 金鑰明文落地了"
        assert "deepl-SECRET" not in raw, "DeepL 金鑰明文落地了"
        assert "dpapi:v1:" in raw, "金鑰沒有被加密"

        # 呼叫端手上那份 dict 不可以被改成密文（還要拿去發請求）
        assert cfg["engines"]["gemini"]["api_key"] == "AIza-SECRET-KEY", \
            "save() 污染了呼叫端的 dict"

        back = cfgmod.load()
        assert back["engines"]["gemini"]["api_key"] == "AIza-SECRET-KEY"
        assert back["engines"]["deepl"]["api_key"] == "deepl-SECRET"
        assert cfgmod.last_decrypt_errors == []
        cfgmod.CONFIG_PATH.unlink()
    finally:
        for r in restores:
            r()


def t_config_migrates_plaintext():
    """舊版明文設定檔：第一次讀進來照舊可用，存檔後就被加密。"""
    restores = [_patch(keyvault, "AVAILABLE", True),
                _patch(keyvault, "_protect", lambda raw: b"ENC" + raw[::-1]),
                _patch(keyvault, "_unprotect", lambda c: c[3:][::-1])]
    try:
        cfgmod.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        cfgmod.CONFIG_PATH.write_text(json.dumps(
            {"engines": {"gemini": {"api_key": "OLD-PLAINTEXT-KEY"}}}), encoding="utf-8")

        cfg = cfgmod.load()
        assert cfg["engines"]["gemini"]["api_key"] == "OLD-PLAINTEXT-KEY", "舊金鑰讀不到"

        cfgmod.save(cfg)
        raw = cfgmod.CONFIG_PATH.read_text(encoding="utf-8")
        assert "OLD-PLAINTEXT-KEY" not in raw, "遷移後明文還留在檔案裡"
        assert cfgmod.load()["engines"]["gemini"]["api_key"] == "OLD-PLAINTEXT-KEY"
        cfgmod.CONFIG_PATH.unlink()
    finally:
        for r in restores:
            r()


def t_config_reports_decrypt_errors():
    """解不開的金鑰要被清空並記錄，供介面提示使用者重新輸入。"""
    def boom(cipher):
        raise keyvault.VaultError("測試用解密失敗")

    restores = [_patch(keyvault, "AVAILABLE", True),
                _patch(keyvault, "_unprotect", boom)]
    try:
        cfgmod.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        cfgmod.CONFIG_PATH.write_text(json.dumps(
            {"engines": {"gemini": {"api_key": "dpapi:v1:QUFBQQ=="}}}), encoding="utf-8")
        cfg = cfgmod.load()
        assert cfg["engines"]["gemini"]["api_key"] == "", "解不開的金鑰沒被清空"
        assert len(cfgmod.last_decrypt_errors) == 1
        assert "Gemini" in cfgmod.last_decrypt_errors[0][0]
        cfgmod.CONFIG_PATH.unlink()
    finally:
        for r in restores:
            r()


run([("設定：預設值", t_defaults), ("設定：巢狀合併", t_merge_keeps_defaults),
     ("設定：存取往返", t_save_roundtrip), ("設定：損毀時回退", t_corrupt_config),
     ("設定：金鑰加密落地", t_config_encrypts_keys_on_disk),
     ("設定：明文自動遷移", t_config_migrates_plaintext),
     ("設定：回報解密失敗", t_config_reports_decrypt_errors)])


# ---------------------------------------------------------------- 4. 連線池
def t_lazy_session():
    engines.close_http()
    assert engines._session is None, "連線池應該延遲建立"
    s1 = engines.http()
    assert engines._session is not None
    assert engines.http() is s1, "連線池應該重複使用"
    engines.close_http()
    assert engines._session is None


run([("連線池：延遲建立並重用", t_lazy_session)])


# ---------------------------------------------------------------- 5. 切塊
def t_chunks_short():
    assert engines.Engine._chunks("hello", 100) == ["hello"]


def t_chunks_roundtrip_lines():
    text = "\n".join(f"第 {i} 行的內容測試" * 5 for i in range(40))
    parts = engines.Engine._chunks(text, 200)
    assert "".join(parts) == text, "多行切塊後無法還原原文"


def t_chunks_roundtrip_longline():
    text = "這是一個沒有換行的超長句子，用來測試切塊是否會掉字。" * 60 + "\n"
    parts = engines.Engine._chunks(text, 150)
    assert "".join(parts) == text, (
        f"超長行切塊掉字：原文 {len(text)} 字，切回來 {len(''.join(parts))} 字")


run([("切塊：短文不切", t_chunks_short),
     ("切塊：多行可還原", t_chunks_roundtrip_lines),
     ("切塊：超長單行可還原", t_chunks_roundtrip_longline)])


# ---------------------------------------------------------------- 6. 引擎
BASE_CFG = cfgmod._deep_merge(cfgmod.load(), {
    # 大多數測試在意的是「解析對不對」，不是重試。把重試關掉，
    # 測試才不會真的去睡好幾秒。重試另有專門的測試。
    "retry": {"attempts": 0},
    "auto_fallback": False,
})


def t_google_parse():
    payload = {
        "sentences": [{"trans": "你好，"}, {"trans": "世界。"},
                      {"translit": "Nǐ hǎo, shìjiè."}],
        "dict": [{"pos": "interjection", "terms": ["你好", "哈囉", "喂"]},
                 {"pos": "noun", "terms": ["問候"]}],
        "src": "en",
    }
    restore = _patch(engines, "http",
                     lambda: FakeSession(get=lambda *a, **k: FakeResp(payload)))
    try:
        res = engines.GoogleFree(BASE_CFG).translate("Hello, world.", "auto", "zh-TW")
    finally:
        restore()
    assert res.text == "你好，世界。", repr(res.text)
    assert res.detected_lang == "en"
    assert res.transliteration == "Nǐ hǎo, shìjiè."
    assert res.dictionary[0][1][:2] == ["你好", "哈囉"]


def t_google_429():
    restore = _patch(engines, "http",
                     lambda: FakeSession(get=lambda *a, **k: FakeResp({}, status=429)))
    try:
        engines.GoogleFree(BASE_CFG).translate("x", "auto", "zh-TW")
    except engines.EngineError as exc:
        assert "429" in str(exc)
        return
    finally:
        restore()
    raise AssertionError("429 應該要丟出 EngineError")


def t_google_multichunk():
    calls = []

    def fake_get(url, params=None, **k):
        q = dict((kk, vv) for kk, vv in params if kk == "q")["q"]
        calls.append(q)
        return FakeResp({"sentences": [{"trans": f"[{len(calls)}]"}], "src": "en"})

    restore = _patch(engines, "http", lambda: FakeSession(get=fake_get))
    try:
        res = engines.GoogleFree(BASE_CFG).translate("word " * 900, "auto", "zh-TW")
    finally:
        restore()
    assert len(calls) > 1, "長文沒有被切成多段"
    assert res.text == "".join(f"[{i+1}]" for i in range(len(calls)))


def t_deepl_parse():
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"deepl": {"api_key": "k"}}})
    seen = {}

    def fake_post(url, **k):
        seen["url"] = url
        seen["body"] = json.loads(k["data"].decode())
        return FakeResp({"translations": [
            {"detected_source_language": "EN", "text": "你好"}]})

    restore = _patch(engines, "http", lambda: FakeSession(post=fake_post))
    try:
        res = engines.DeepL(cfg).translate("Hello", "auto", "zh-TW")
    finally:
        restore()
    assert res.text == "你好" and res.detected_lang == "en"
    assert seen["body"]["target_lang"] == "ZH-HANT", seen["body"]
    assert "source_lang" not in seen["body"], "auto 時不應送 source_lang"
    assert "api-free.deepl.com" in seen["url"]


def t_deepl_pro_url():
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"deepl": {"api_key": "k", "pro": True}}})
    assert "api.deepl.com" in engines.DeepL(cfg)._url()


def t_gemini_parse():
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"gemini": {"api_key": "k"}}})
    seen = {}

    def fake_post(url, **k):
        seen["url"], seen["headers"] = url, k["headers"]
        seen["body"] = json.loads(k["data"].decode())
        return FakeResp({"candidates": [{"content": {"parts": [{"text": "```\n你好\n```"}]}}]})

    restore = _patch(engines, "http", lambda: FakeSession(post=fake_post))
    try:
        res = engines.Gemini(cfg).translate("Hello", "auto", "zh-TW")
    finally:
        restore()
    assert res.text == "你好", f"markdown 圍籬沒拆掉：{res.text!r}"
    assert seen["headers"]["x-goog-api-key"] == "k"
    prompt = seen["body"]["contents"][0]["parts"][0]["text"]
    assert "Hello" in prompt and "Traditional Chinese (Taiwan)" in prompt


def t_gemini_blocked():
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"gemini": {"api_key": "k"}}})
    restore = _patch(engines, "http", lambda: FakeSession(
        post=lambda *a, **k: FakeResp({"promptFeedback": {"blockReason": "SAFETY"}})))
    try:
        engines.Gemini(cfg).translate("x", "auto", "zh-TW")
    except engines.EngineError as exc:
        assert "SAFETY" in str(exc)
        return
    finally:
        restore()
    raise AssertionError("被擋下時應丟出可讀的錯誤")


def t_prompt_with_braces():
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"gemini": {"api_key": "k"}}})
    engines.Gemini(cfg)._build_prompt("def f(): return {'a': 1}", "zh-TW")


def t_openai_parse():
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"openai": {"api_key": "k"}}})
    seen = {}

    def fake_post(url, **k):
        seen["url"], seen["headers"] = url, k["headers"]
        return FakeResp({"choices": [{"message": {"content": "  你好  "}}]})

    restore = _patch(engines, "http", lambda: FakeSession(post=fake_post))
    try:
        res = engines.OpenAICompatible(cfg).translate("Hello", "auto", "zh-TW")
    finally:
        restore()
    assert res.text == "你好"
    assert seen["url"].endswith("/chat/completions")
    assert seen["headers"]["Authorization"] == "Bearer k"


def t_libre_parse():
    # 預設不帶網址（公開實例常掛），測試自己指定一個
    cfg = cfgmod._deep_merge(BASE_CFG, {
        "engines": {"libretranslate": {"url": "https://lt.example.com"}}})
    restore = _patch(engines, "http", lambda: FakeSession(
        post=lambda *a, **k: FakeResp(
            {"translatedText": "你好", "detectedLanguage": {"language": "en"}})))
    try:
        res = engines.LibreTranslate(cfg).translate("Hello", "auto", "zh-TW")
    finally:
        restore()
    assert res.text == "你好" and res.detected_lang == "en"


def t_listing():
    rows = engines.listing(BASE_CFG)
    reasons = dict((r[0], r[2]) for r in rows)
    assert set(reasons) == {"google_free", "deepl", "libretranslate", "gemini", "openai",
                            "claude", "chatgpt"}
    assert reasons["google_free"] == "", "Google 免金鑰應永遠可用"
    assert reasons["deepl"] and reasons["gemini"], "沒金鑰的引擎應標示原因"
    assert reasons["claude"] and reasons["chatgpt"], "沒金鑰的引擎應標示原因"
    assert reasons["openai"] == "", "OpenAI 相容端點有預設網址就算可用"
    assert reasons["libretranslate"], "LibreTranslate 預設無網址，應標示未設定"


def t_build_fallback():
    assert isinstance(engines.build("不存在的引擎", BASE_CFG), engines.GoogleFree)


def t_stream_flags():
    assert engines.Gemini.supports_stream and engines.OpenAICompatible.supports_stream
    assert not engines.GoogleFree.supports_stream
    assert not engines.DeepL.supports_stream


run([("引擎：Google 解析", t_google_parse), ("引擎：Google 429", t_google_429),
     ("引擎：Google 長文多段", t_google_multichunk),
     ("引擎：DeepL 解析", t_deepl_parse), ("引擎：DeepL Pro 端點", t_deepl_pro_url),
     ("引擎：Gemini 解析", t_gemini_parse), ("引擎：Gemini 被擋", t_gemini_blocked),
     ("引擎：提示詞含大括號", t_prompt_with_braces),
     ("引擎：OpenAI 解析", t_openai_parse),
     ("引擎：LibreTranslate 解析", t_libre_parse),
     ("引擎：清單與可用狀態", t_listing), ("引擎：未知 id 回退", t_build_fallback),
     ("引擎：串流能力標記", t_stream_flags)])


# ---------------------------------------------------------------- 7. SSE 串流
def t_gemini_stream():
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"gemini": {"api_key": "k"}}})
    lines = [
        'data: {"candidates":[{"content":{"parts":[{"text":"你"}]}}]}',
        "",
        'data: {"candidates":[{"content":{"parts":[{"text":"好，"}]}}]}',
        'data: {"candidates":[{"content":{"parts":[{"text":"世界。"}]}}]}',
    ]
    seen, tokens = {}, []
    stream = FakeStream(lines)

    def fake_post(url, **k):
        seen["url"], seen["stream"] = url, k.get("stream")
        return stream

    restore = _patch(engines, "http", lambda: FakeSession(post=fake_post))
    try:
        res = engines.Gemini(cfg).translate_stream(
            "Hello, world.", "auto", "zh-TW", on_token=tokens.append)
    finally:
        restore()
    assert "alt=sse" in seen["url"], seen["url"]
    assert "streamGenerateContent" in seen["url"]
    assert seen["stream"] is True, "沒有啟用 requests 的串流模式"
    assert tokens == ["你", "好，", "世界。"], tokens
    assert res.text == "你好，世界。", repr(res.text)
    assert stream.closed, "串流結束後沒有關閉連線"


def t_gemini_stream_strips_fence():
    """串流收到 markdown 圍籬時，最終結果要清乾淨。"""
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"gemini": {"api_key": "k"}}})
    lines = ['data: {"candidates":[{"content":{"parts":[{"text":"```\\n你好\\n```"}]}}]}']
    restore = _patch(engines, "http", lambda: FakeSession(
        post=lambda *a, **k: FakeStream(lines)))
    try:
        res = engines.Gemini(cfg).translate_stream(
            "Hello", "auto", "zh-TW", on_token=lambda t: None)
    finally:
        restore()
    assert res.text == "你好", repr(res.text)


def t_openai_stream():
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"openai": {"api_key": "k"}}})
    lines = [
        'data: {"choices":[{"delta":{"content":"你"}}]}',
        'data: {"choices":[{"delta":{"content":"好"}}]}',
        'data: {"choices":[{"delta":{}}]}',          # 空 delta 要被忽略
        "data: [DONE]",
        'data: {"choices":[{"delta":{"content":"不該出現"}}]}',
    ]
    tokens, seen = [], {}

    def fake_post(url, **k):
        seen["body"] = json.loads(k["data"].decode())
        return FakeStream(lines)

    restore = _patch(engines, "http", lambda: FakeSession(post=fake_post))
    try:
        res = engines.OpenAICompatible(cfg).translate_stream(
            "Hello", "auto", "zh-TW", on_token=tokens.append)
    finally:
        restore()
    assert seen["body"]["stream"] is True
    assert tokens == ["你", "好"], tokens
    assert res.text == "你好"


def t_stream_cancellation():
    """舊請求被取消時要立刻停止讀取，不可以繼續吐 token。"""
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"gemini": {"api_key": "k"}}})
    cancel = threading.Event()
    tokens = []

    def on_token(piece):
        tokens.append(piece)
        cancel.set()        # 收到第一段就模擬「使用者選了新的文字」

    lines = [f'data: {{"candidates":[{{"content":{{"parts":[{{"text":"{i}"}}]}}}}]}}'
             for i in range(20)]
    stream = FakeStream(lines)
    restore = _patch(engines, "http", lambda: FakeSession(post=lambda *a, **k: stream))
    try:
        engines.Gemini(cfg).translate_stream(
            "x", "auto", "zh-TW", on_token=on_token, cancel=cancel)
    except engines.Cancelled:
        assert len(tokens) == 1, f"取消後還繼續讀了 {len(tokens)} 段"
        assert stream.closed, "取消時沒有關閉連線（會繼續燒額度）"
        return
    finally:
        restore()
    raise AssertionError("取消時應丟出 Cancelled")


def t_stream_http_error():
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"gemini": {"api_key": "k"}}})
    stream = FakeStream([], status=400, text="bad key")
    restore = _patch(engines, "http", lambda: FakeSession(post=lambda *a, **k: stream))
    try:
        engines.Gemini(cfg).translate_stream("x", "auto", "zh-TW", on_token=lambda t: None)
    except engines.EngineError as exc:
        assert "400" in str(exc)
        assert stream.closed, "錯誤回應沒有關閉連線"
        return
    finally:
        restore()
    raise AssertionError("HTTP 400 應丟出 EngineError")


def t_stream_fallback_for_non_llm():
    """不支援串流的引擎呼叫 translate_stream 要退回一次性翻譯。"""
    restore = _patch(engines, "http", lambda: FakeSession(
        get=lambda *a, **k: FakeResp({"sentences": [{"trans": "你好"}], "src": "en"})))
    try:
        res = engines.GoogleFree(BASE_CFG).translate_stream(
            "Hello", "auto", "zh-TW", on_token=lambda t: None)
    finally:
        restore()
    assert res.text == "你好"


run([("串流：Gemini 逐字", t_gemini_stream),
     ("串流：Gemini 清除圍籬", t_gemini_stream_strips_fence),
     ("串流：OpenAI 逐字與 [DONE]", t_openai_stream),
     ("串流：取消立即停止", t_stream_cancellation),
     ("串流：HTTP 錯誤關閉連線", t_stream_http_error),
     ("串流：非 LLM 引擎退回一次性", t_stream_fallback_for_non_llm)])


# ---------------------------------------------------------------- 8. 熱鍵
def t_describe():
    assert hotkeys.describe({"ctrl": True, "key": "Q"}) == "Ctrl+Q"
    assert hotkeys.describe({"ctrl": True, "shift": True, "key": "q"}) == "Ctrl+Shift+Q"
    assert hotkeys.describe({"key": ""}) == "（停用）"
    assert hotkeys.describe(None) == "（停用）"


def t_vk_mods():
    assert hotkeys._to_vk({"key": "Q"}) == 0x51
    assert hotkeys._to_vk({"key": "q"}) == 0x51
    assert hotkeys._to_vk({"key": "F5"}) == 0x74
    assert hotkeys._to_vk({"key": ""}) is None
    assert hotkeys._to_mods({"ctrl": True, "shift": True}) == 0x0002 | 0x0004
    assert hotkeys._to_mods({}) == 0, "沒有修飾鍵必須回傳 0，才會被跳過"


def t_default_hotkeys_registrable():
    hk = cfgmod.DEFAULTS["hotkeys"]
    for action in ("popup", "main", "speak"):
        b = hk[action]
        assert hotkeys._to_vk(b) is not None, f"{action} 的按鍵無法對應 vk"
        assert hotkeys._to_mods(b) != 0, f"{action} 沒有修飾鍵，會被跳過"


run([("熱鍵：顯示字串", t_describe), ("熱鍵：vk 與修飾鍵", t_vk_mods),
     ("熱鍵：預設值可註冊", t_default_hotkeys_registrable)])


# ---------------------------------------------------------------- 9. 語言
def t_guess_lang():
    for text, want in [("這是一段中文句子，用來測試。", "zh"),
                       ("This is an English sentence.", "en"),
                       ("これは日本語の文です", "ja"),
                       ("이것은 한국어 문장입니다", "ko")]:
        got = appmod.guess_lang(text)
        assert got == want, f"{text!r} -> {got}（預期 {want}）"


def t_guess_lang_empty():
    appmod.guess_lang("")
    appmod.guess_lang("12345 !!! ???")


def t_same_lang():
    assert appmod.same_lang("zh", "zh-TW")
    assert appmod.same_lang("ZH-tw", "zh-CN")
    assert not appmod.same_lang("en", "zh-TW")
    assert not appmod.same_lang("", "zh-TW")


run([("語言：判斷中英日韓", t_guess_lang), ("語言：空字串不炸", t_guess_lang_empty),
     ("語言：同語言比對", t_same_lang)])


# ------------------------------------------------- 10. 送出前決定目標語言
class _FakeApp:
    """只取 QTransApp 的 _resolve_target 方法來測，不建立整個 Qt 應用。"""

    def __init__(self, cfg):
        self.cfg = cfg

    _resolve_target = appmod.QTransApp._resolve_target


def t_resolve_target_llm_swaps():
    """中文原文 + 目標繁中 + LLM 引擎 → 送出前就改成備用語言。"""
    cfg = dict(BASE_CFG, auto_swap_target=True, alt_target_lang="en")
    app = _FakeApp(cfg)
    assert app._resolve_target("這是中文句子。", "gemini", "zh-TW") == "en"


def t_resolve_target_llm_keeps():
    cfg = dict(BASE_CFG, auto_swap_target=True, alt_target_lang="en")
    app = _FakeApp(cfg)
    assert app._resolve_target("This is English.", "gemini", "zh-TW") == "zh-TW"


def t_resolve_target_non_llm_untouched():
    """Google／DeepL 會自己回報來源語言，不要在送出前亂改。"""
    cfg = dict(BASE_CFG, auto_swap_target=True, alt_target_lang="en")
    app = _FakeApp(cfg)
    assert app._resolve_target("這是中文句子。", "google_free", "zh-TW") == "zh-TW"


def t_resolve_target_respects_switch():
    cfg = dict(BASE_CFG, auto_swap_target=False, alt_target_lang="en")
    app = _FakeApp(cfg)
    assert app._resolve_target("這是中文句子。", "gemini", "zh-TW") == "zh-TW"


def t_resolve_target_alt_same_as_target():
    """備用語言和目標語言相同時不可以換（會變成無意義的同語言翻譯）。"""
    cfg = dict(BASE_CFG, auto_swap_target=True, alt_target_lang="zh-CN")
    app = _FakeApp(cfg)
    assert app._resolve_target("這是中文句子。", "gemini", "zh-TW") == "zh-TW"


run([("目標語言：LLM 自動對調", t_resolve_target_llm_swaps),
     ("目標語言：LLM 不需對調", t_resolve_target_llm_keeps),
     ("目標語言：非 LLM 不動", t_resolve_target_non_llm_untouched),
     ("目標語言：尊重關閉開關", t_resolve_target_respects_switch),
     ("目標語言：備用與目標相同時不換", t_resolve_target_alt_same_as_target)])


# ---------------------------------------------------------------- 11. 歷史
def t_history():
    h = History(max_items=5)
    h.clear()
    for i in range(12):
        h.add(f"source {i}", f"結果 {i}", "en", "zh-TW", "Google")
    rows = h.recent(50)
    assert len(rows) == 5, f"筆數上限沒生效，實際 {len(rows)} 筆"
    assert rows[0].source == "source 11"
    assert h.recent(50, "結果 11")[0].result == "結果 11"
    assert h.recent(50, "不存在的關鍵字") == []
    h.add("", "空的", "en", "zh-TW", "G")
    h.add("有原文", "", "en", "zh-TW", "G")
    assert len(h.recent(50)) == 5, "空白內容不該被寫入"
    h.clear()
    assert h.recent(50) == []
    h.close()


run([("歷史：新增/上限/搜尋/清空", t_history)])


# ---------------------------------------------------------------- 12. 朗讀
def t_tts_split():
    text = "這是一段沒有空白的中文長句用來測試朗讀切塊是否正確。" * 30
    parts = tts._split(text)
    assert parts and all(len(p) <= 180 for p in parts)
    assert "".join(parts) == text, "中文長句切塊掉字"


def t_tts_split_words():
    text = " ".join(["word"] * 200)
    parts = tts._split(text)
    assert all(len(p) <= 180 for p in parts)
    assert " ".join(parts).split() == text.split(), "英文切塊掉字"


run([("朗讀：中文切塊", t_tts_split), ("朗讀：英文切塊", t_tts_split_words)])



# ------------------------------------------------- 13. 自動重試
def _no_sleep():
    """把重試的等待換成不會真的睡的版本，測試才跑得快。"""
    return _patch(engines.Engine, "_wait", lambda self, sec: None)


RETRY_CFG = cfgmod._deep_merge(cfgmod.load(), {
    "retry": {"attempts": 3, "base_seconds": 0.01, "max_seconds": 0.02},
    "auto_fallback": False,
    "engines": {"gemini": {"api_key": "k"}},
})


def t_retry_503_then_success():
    """Gemini 回 503（模型過載）時要自動重試，不該直接把錯誤丟給使用者。"""
    seq = [FakeResp({}, status=503), FakeResp({}, status=503),
           FakeResp({"candidates": [{"content": {"parts": [{"text": "你好"}]}}]})]
    calls = []

    def fake_post(url, **k):
        calls.append(url)
        return seq[min(len(calls) - 1, len(seq) - 1)]

    restores = [_no_sleep(), _patch(engines, "http",
                                    lambda: FakeSession(post=fake_post))]
    try:
        res = engines.Gemini(RETRY_CFG).translate("Hello", "auto", "zh-TW")
    finally:
        for r in restores:
            r()
    assert len(calls) == 3, f"應重試到第 3 次才成功，實際打了 {len(calls)} 次"
    assert res.text == "你好"


def t_retry_429_then_success():
    seq = [FakeResp({}, status=429),
           FakeResp({"sentences": [{"trans": "你好"}], "src": "en"})]
    calls = []

    def fake_get(url, **k):
        calls.append(url)
        return seq[min(len(calls) - 1, len(seq) - 1)]

    restores = [_no_sleep(), _patch(engines, "http",
                                    lambda: FakeSession(get=fake_get))]
    try:
        res = engines.GoogleFree(RETRY_CFG).translate("Hello", "auto", "zh-TW")
    finally:
        for r in restores:
            r()
    assert len(calls) == 2 and res.text == "你好"


def t_no_retry_on_client_error():
    """401/403 是金鑰問題，重試幾次都一樣，要立刻回報而不是拖時間。"""
    calls = []

    def fake_post(url, **k):
        calls.append(url)
        return FakeResp({}, status=403, text="invalid key")

    restores = [_no_sleep(), _patch(engines, "http",
                                    lambda: FakeSession(post=fake_post))]
    try:
        engines.Gemini(RETRY_CFG).translate("x", "auto", "zh-TW")
    except engines.EngineError as exc:
        assert len(calls) == 1, f"不該重試，卻打了 {len(calls)} 次"
        assert not exc.retryable, "403 不該被標成可重試"
        assert "金鑰" in str(exc)
        return
    finally:
        for r in restores:
            r()
    raise AssertionError("403 應丟出 EngineError")


def t_retry_exhausted_is_retryable():
    """重試用完後丟出的錯誤要標記 retryable，備援機制才知道可以換引擎。"""
    restores = [_no_sleep(), _patch(engines, "http", lambda: FakeSession(
        post=lambda *a, **k: FakeResp({}, status=503)))]
    try:
        engines.Gemini(RETRY_CFG).translate("x", "auto", "zh-TW")
    except engines.EngineError as exc:
        assert exc.retryable and exc.status == 503
        assert "503" in str(exc)
        return
    finally:
        for r in restores:
            r()
    raise AssertionError("應丟出 EngineError")


def t_retry_honours_retry_after():
    """伺服器指定了 Retry-After 就該聽它的，而不是用自己的退避時間。"""
    waits = []
    restores = [
        _patch(engines.Engine, "_wait", lambda self, sec: waits.append(sec)),
        _patch(engines, "http", lambda: FakeSession(
            post=lambda *a, **k: FakeResp({}, status=503, headers={"Retry-After": "5"}))),
    ]
    try:
        engines.Gemini(RETRY_CFG).translate("x", "auto", "zh-TW")
    except engines.EngineError:
        pass
    finally:
        for r in restores:
            r()
    assert waits and all(abs(w - 5.0) < 0.01 for w in waits), waits


def t_retry_backoff_grows():
    """沒有 Retry-After 時，等待時間要一次比一次長（指數退避）。"""
    waits = []
    cfg = cfgmod._deep_merge(RETRY_CFG,
                             {"retry": {"base_seconds": 1.0, "max_seconds": 100.0}})
    restores = [
        _patch(engines.Engine, "_wait", lambda self, sec: waits.append(sec)),
        _patch(engines, "http", lambda: FakeSession(
            post=lambda *a, **k: FakeResp({}, status=503))),
    ]
    try:
        engines.Gemini(cfg).translate("x", "auto", "zh-TW")
    except engines.EngineError:
        pass
    finally:
        for r in restores:
            r()
    assert len(waits) == 3, waits
    # 有隨機抖動，所以比大致範圍而非精確值
    assert waits[0] < waits[1] < waits[2], f"退避沒有變長：{waits}"


def t_retry_stops_on_cancel():
    """重試等待中被取消，要立刻停住而不是等完。"""
    cancel = threading.Event()
    cancel.set()
    restore = _patch(engines, "http", lambda: FakeSession(
        post=lambda *a, **k: FakeResp({}, status=503)))
    try:
        engines.Gemini(RETRY_CFG, cancel).translate("x", "auto", "zh-TW")
    except engines.Cancelled:
        return
    finally:
        restore()
    raise AssertionError("已取消時應丟出 Cancelled")


run([("重試：503 後成功", t_retry_503_then_success),
     ("重試：429 後成功", t_retry_429_then_success),
     ("重試：403 不重試", t_no_retry_on_client_error),
     ("重試：耗盡後標記可重試", t_retry_exhausted_is_retryable),
     ("重試：遵守 Retry-After", t_retry_honours_retry_after),
     ("重試：退避時間遞增", t_retry_backoff_grows),
     ("重試：取消立即停止", t_retry_stops_on_cancel)])


# ------------------------------------------------- 14. 引擎備援鏈
def t_fallback_chain_filters():
    """備援鏈只收現在就能用的引擎，而且不含主引擎自己。"""
    cfg = cfgmod._deep_merge(cfgmod.load(), {
        "auto_fallback": True,
        "engines": {"gemini": {"api_key": "k"}},   # deepl 沒金鑰，應被濾掉
    })
    chain = engines.fallback_chain(cfg, "gemini")
    assert "gemini" not in chain, "備援鏈不該包含主引擎"
    assert "deepl" not in chain, "沒金鑰的 DeepL 不該進備援鏈"
    assert "google_free" in chain, chain


def t_fallback_chain_disabled():
    cfg = cfgmod._deep_merge(cfgmod.load(), {"auto_fallback": False})
    assert engines.fallback_chain(cfg, "gemini") == []


def _run_task(cfg, chain, stream=False, text="Hello"):
    """直接跑 _TranslateTask.run()，收集它發出的訊號。"""
    from qtrans.worker import TranslateSignals, _TranslateTask
    sig = TranslateSignals()
    got = {"done": [], "failed": [], "switched": [], "token": []}
    sig.done.connect(lambda rid, res: got["done"].append(res))
    sig.failed.connect(lambda rid, msg: got["failed"].append(msg))
    sig.switched.connect(lambda rid, msg: got["switched"].append(msg))
    sig.token.connect(lambda rid, t: got["token"].append(t))
    task = _TranslateTask(1, cfg, chain, text, "auto", "zh-TW",
                          sig, stream, threading.Event())
    task.run()
    return got


def t_fallback_switches_engine():
    """主引擎 503 重試後仍失敗 → 自動換下一個引擎，並附上說明。"""
    cfg = cfgmod._deep_merge(cfgmod.load(), {
        "retry": {"attempts": 0}, "stream_llm": False,
        "engines": {"gemini": {"api_key": "k"}},
    })

    def fake_post(url, **k):
        return FakeResp({}, status=503)

    def fake_get(url, **k):
        return FakeResp({"sentences": [{"trans": "你好"}], "src": "en"})

    restores = [_no_sleep(), _patch(engines, "http",
                                    lambda: FakeSession(get=fake_get, post=fake_post))]
    try:
        got = _run_task(cfg, ["gemini", "google_free"])
    finally:
        for r in restores:
            r()

    assert not got["failed"], got["failed"]
    assert len(got["done"]) == 1, got
    res = got["done"][0]
    assert res.text == "你好"
    assert res.engine_id == "google_free", res.engine_id
    assert "已自動改用" in res.note, res.note
    assert got["switched"], "應該要先提示正在換引擎"


def t_fallback_continues_after_key_error():
    """主引擎金鑰錯誤時仍要試下一個引擎。

    這裡原本寫成「不可重試就放棄備援」，理由是「金鑰錯了換引擎也沒用」——
    但那個推理是錯的：Gemini 的金鑰過期，不代表 DeepL 或 Groq 不能用。
    結果是主引擎一回 401／400，整串備援就放棄，使用者只看到「翻譯失敗」。
    """
    cfg = cfgmod._deep_merge(cfgmod.load(), {
        "retry": {"attempts": 0}, "stream_llm": False,
        "engines": {"gemini": {"api_key": "bad"}},
    })
    get_calls = []

    def fake_get(*a, **k):
        get_calls.append(1)
        return FakeResp({"sentences": [{"trans": "你好"}], "src": "en"})

    restores = [_no_sleep(), _patch(engines, "http", lambda: FakeSession(
        get=fake_get, post=lambda *a, **k: FakeResp({}, status=401)))]
    try:
        got = _run_task(cfg, ["gemini", "google_free"])
    finally:
        for r in restores:
            r()

    assert get_calls, "401 之後仍然應該試下一個引擎"
    assert got["done"], f"備援引擎應該成功：{got['failed']}"
    assert got["done"][0].text == "你好"
    assert "已自動改用" in got["done"][0].note, got["done"][0].note


def t_all_failed_lists_every_reason():
    """全部引擎都失敗時，要列出每一家各自的原因。

    只講第一個的話，使用者會以為換個引擎就好；全部列出來才看得出
    是某一家壞了還是整個網路不通。
    """
    cfg = cfgmod._deep_merge(cfgmod.load(), {
        "retry": {"attempts": 0}, "stream_llm": False,
        "engines": {"gemini": {"api_key": "bad"}},
    })
    restores = [_no_sleep(), _patch(engines, "http", lambda: FakeSession(
        get=lambda *a, **k: FakeResp({}, status=429),
        post=lambda *a, **k: FakeResp({}, status=401)))]
    try:
        got = _run_task(cfg, ["gemini", "google_free"])
    finally:
        for r in restores:
            r()

    assert got["failed"], "應回報失敗"
    msg = got["failed"][0]
    assert "Gemini" in msg and "Google" in msg, f"沒有列出每個引擎：{msg}"
    assert "401" in msg or "金鑰" in msg, msg
    assert "429" in msg or "頻繁" in msg, msg


def t_libretranslate_public_needs_key():
    """填了公開實例卻沒金鑰，等於沒設定 —— 不該讓它進備援鏈白跑一趟。"""
    cfg = cfgmod._deep_merge(cfgmod.load(), {
        "engines": {"libretranslate": {"url": "https://libretranslate.com"}}})
    reason = engines.LibreTranslate(cfg).unavailable_reason()
    assert reason and "金鑰" in reason, reason
    assert "libretranslate" not in engines.fallback_chain(cfg, "gemini")

    # 自架的實例不該被誤判
    own = cfgmod._deep_merge(cfgmod.load(), {
        "engines": {"libretranslate": {"url": "http://192.168.1.50:5000"}}})
    assert engines.LibreTranslate(own).unavailable_reason() == ""

    # 公開實例有金鑰就可用
    keyed = cfgmod._deep_merge(cfgmod.load(), {
        "engines": {"libretranslate": {"url": "https://libretranslate.com",
                                       "api_key": "k"}}})
    assert engines.LibreTranslate(keyed).unavailable_reason() == ""


def t_fallback_reports_first_error():
    """全部引擎都失敗時，回報的是第一個（主引擎）的原因。"""
    cfg = cfgmod._deep_merge(cfgmod.load(), {
        "retry": {"attempts": 0}, "stream_llm": False,
        "engines": {"gemini": {"api_key": "k"}},
    })
    restores = [_no_sleep(), _patch(engines, "http", lambda: FakeSession(
        get=lambda *a, **k: FakeResp({}, status=429),
        post=lambda *a, **k: FakeResp({}, status=503)))]
    try:
        got = _run_task(cfg, ["gemini", "google_free"])
    finally:
        for r in restores:
            r()
    assert got["failed"] and "503" in got["failed"][0], got["failed"]


def t_no_fallback_after_tokens_emitted():
    """串流已經吐字才失敗，不可以再換引擎 —— 否則畫面會有兩段譯文接在一起。"""
    cfg = cfgmod._deep_merge(cfgmod.load(), {
        "retry": {"attempts": 0}, "stream_llm": True,
        "engines": {"gemini": {"api_key": "k"}},
    })
    lines = ['data: {"candidates":[{"content":{"parts":[{"text":"你"}]}}]}',
             'data: {"bad json']       # 吐了一段之後就壞掉

    get_calls = []
    restores = [_no_sleep(), _patch(engines, "http", lambda: FakeSession(
        get=lambda *a, **k: get_calls.append(1) or FakeResp({"sentences": []}),
        post=lambda *a, **k: FakeStream(lines)))]
    try:
        got = _run_task(cfg, ["gemini", "google_free"], stream=True)
    finally:
        for r in restores:
            r()
    assert got["token"] == ["你"], got["token"]
    assert not get_calls, "已經輸出過內容就不該再換引擎"


run([("備援：只收可用引擎", t_fallback_chain_filters),
     ("備援：可關閉", t_fallback_chain_disabled),
     ("備援：503 自動換引擎", t_fallback_switches_engine),
     ("備援：金鑰錯仍試下一個", t_fallback_continues_after_key_error),
     ("備援：全失敗列出每個原因", t_all_failed_lists_every_reason),
     ("備援：公開 Libre 需金鑰", t_libretranslate_public_needs_key),
     ("備援：全失敗回報主引擎原因", t_fallback_reports_first_error),
     ("備援：已吐字就不換引擎", t_no_fallback_after_tokens_emitted)])


# ------------------------------------------------- 15. 選取即翻譯的過濾
class _SelApp:
    """只取 _handle_mouse_selection 來測，不建立整個 Qt 應用。"""

    class _Badge:
        def __init__(self, outer):
            self.outer = outer

        def pop_at_cursor(self, lifetime_ms=3000, translate=True, explain=True):
            self.outer.badged.append(self.outer._badge_text)
            self.outer.badge_buttons.append((translate, explain))

    def __init__(self, cfg):
        self.cfg = cfg
        self.translated = []
        self.badged = []
        self.badge_buttons = []
        self.spoken = []
        self.debug_lines = []
        self._badge_text = ""
        self.badge = _SelApp._Badge(self)

    def _debug_select(self, message):
        self.debug_lines.append(message)

    def _speak(self, text, lang):
        self.spoken.append((text, lang))

    def _translate_selection(self, text):
        self.translated.append(text)

    _handle_mouse_selection = appmod.QTransApp._handle_mouse_selection


def _sel_cfg(**over):
    base = {"enabled": True, "mode": "icon", "min_chars": 2, "max_chars": 2000,
            "skip_if_target_lang": True, "pre_delay_ms": 180, "debug": False}
    base.update(over)
    return cfgmod._deep_merge(cfgmod.load(),
                              {"select_to_translate": base, "target_lang": "zh-TW"})


def t_sel_disabled_does_nothing():
    app = _SelApp(_sel_cfg(enabled=False))
    app._handle_mouse_selection("Hello world")
    assert not app.badged and not app.translated


def t_sel_shows_badge():
    app = _SelApp(_sel_cfg())
    app._handle_mouse_selection("Hello world")
    assert app.badged == ["Hello world"], app.badged
    assert not app.translated, "圖示模式不該直接翻譯"


def t_sel_translate_mode():
    app = _SelApp(_sel_cfg(mode="translate"))
    app._handle_mouse_selection("Hello world")
    assert app.translated == ["Hello world"]


def t_sel_skips_target_language():
    """框選中文時不該跳出來吵（目標語言就是中文、沒開自動改譯、沒有 AI 可解釋）。"""
    cfg = _sel_cfg(); cfg["auto_swap_target"] = False
    app = _SelApp(cfg)
    app._handle_mouse_selection("這是一段中文")
    assert not app.badged and not app.translated


def t_sel_target_language_offers_explain():
    """有 AI 引擎時，框選中文改成只給「💡 解釋」，不再完全沒反應。"""
    cfg = _sel_cfg()
    cfg["auto_swap_target"] = False
    cfg["engines"]["claude"]["api_key"] = "k"
    app = _SelApp(cfg)
    app._handle_mouse_selection("這是一段中文")
    assert app.badged == ["這是一段中文"], app.badged
    assert app.badge_buttons == [(False, True)], app.badge_buttons
    # 外文：翻譯和解釋都給
    app._handle_mouse_selection("Hello world")
    assert app.badge_buttons[-1] == (True, True)


def t_sel_target_language_explain_can_be_disabled():
    cfg = _sel_cfg(offer_explain_for_target=False)
    cfg["auto_swap_target"] = False
    cfg["engines"]["claude"]["api_key"] = "k"
    app = _SelApp(cfg)
    app._handle_mouse_selection("這是一段中文")
    assert not app.badged


def t_sel_groq_compatible_endpoint_can_explain():
    """OpenAI 相容端點（例如 Groq）有填網址和金鑰，就可以解釋文字。"""
    cfg = _sel_cfg()
    cfg["auto_swap_target"] = False
    cfg["engines"]["openai"].update(base_url="https://api.groq.com/openai/v1",
                                    api_key="k", model="openai/gpt-oss-120b")
    app = _SelApp(cfg)
    app._handle_mouse_selection("這是一段中文")
    assert app.badge_buttons == [(False, True)]


def t_sel_no_explain_button_without_ai():
    app = _SelApp(_sel_cfg())
    app._handle_mouse_selection("Hello world")
    assert app.badge_buttons == [(True, False)], "沒有 AI 引擎時不該出現解釋按鈕"


def t_click_tracker_drag_and_double_click():
    ct = hotkeys.ClickTracker(min_drag=12, cooldown=0.8, multi_click_time=0.5)
    ct.down(0, 0)
    assert ct.up(50, 0, 10.0), "拖曳應該觸發"
    ct.down(100, 100)
    assert not ct.up(100, 100, 12.0), "單擊不觸發"
    ct.down(101, 100)
    assert ct.up(101, 100, 12.2), "雙擊應該觸發"
    ct.down(101, 100)
    assert ct.up(101, 100, 12.4), "三擊（擴大成整段）要再觸發一次，不受冷卻限制"
    # 兩次點擊離太遠或太慢：不是雙擊
    ct.down(300, 300); ct.up(300, 300, 20.0)
    ct.down(300, 300)
    assert not ct.up(300, 300, 21.0)
    ct.down(400, 400); ct.up(400, 400, 30.0)
    ct.down(450, 400)
    assert not ct.up(450, 400, 30.1)


def t_click_tracker_double_click_can_be_disabled():
    ct = hotkeys.ClickTracker(multi_click=False)
    ct.down(0, 0); ct.up(0, 0, 1.0)
    ct.down(0, 0)
    assert not ct.up(0, 0, 1.1)


def t_passive_capture_skips_console(monkey=None):
    old = capture._foreground_class
    capture._foreground_class = lambda: "CASCADIA_HOSTING_WINDOW_CLASS"
    try:
        assert capture.get_selection_passively() == ""
    finally:
        capture._foreground_class = old


def t_passive_capture_skips_spreadsheet_class():
    """Excel 裡連點儲存格不可以觸發自動取字（會跳到資料末端、弄掉複製模式）。"""
    sent = []
    old_cls, old_copy = capture._foreground_class, capture._send_copy
    capture._foreground_class = lambda: "XLMAIN"
    capture._send_copy = lambda: sent.append(1)
    try:
        assert capture.get_selection_passively() == ""
        assert not sent, "在 Excel 裡仍送出了 Ctrl+C"
    finally:
        capture._foreground_class, capture._send_copy = old_cls, old_copy


def t_passive_capture_skips_spreadsheet_process():
    """視窗類別認不出來時（例如 WPS 表格），改看執行檔名。"""
    sent = []
    old_cls, old_proc, old_copy = (capture._foreground_class,
                                   capture._foreground_process, capture._send_copy)
    capture._foreground_class = lambda: "SomethingElse"
    capture._send_copy = lambda: sent.append(1)
    try:
        for exe in ("excel.exe", "et.exe"):
            capture._foreground_process = lambda exe=exe: exe
            assert capture.foreground_is_spreadsheet()
            assert capture.get_selection_passively() == ""
        assert not sent
        capture._foreground_process = lambda: "winword.exe"
        assert not capture.foreground_is_spreadsheet()
    finally:
        capture._foreground_class = old_cls
        capture._foreground_process = old_proc
        capture._send_copy = old_copy


def t_click_tracker_reports_kind():
    ct = hotkeys.ClickTracker()
    ct.down(0, 0); assert ct.up(50, 0, 10.0); assert ct.last_kind == "drag"
    ct.down(0, 0); ct.up(0, 0, 20.0)
    ct.down(0, 0); assert ct.up(0, 0, 20.1); assert ct.last_kind == "multi"


class _SheetApp(_SelApp):
    def __init__(self, cfg):
        super().__init__(cfg)
        self._badge_pending = False
        self.captures = []
        self.explained = []

    def _capture_for_badge(self, action):
        self._badge_pending = False
        self.captures.append(action)

    def _explain(self, text, *a, **k):
        self.explained.append(text)

    class _Popup:
        def show_at_cursor(self):
            pass

    popup = _Popup()
    _deferred_selection = appmod.QTransApp._deferred_selection
    _on_badge_clicked = appmod.QTransApp._on_badge_clicked
    _on_badge_explain = appmod.QTransApp._on_badge_explain


def t_sheet_shows_icon_without_capturing():
    """Excel 拖曳選範圍：只顯示圖示、不取字；按了圖示才取字。"""
    app = _SheetApp(_sel_cfg())
    app._deferred_selection()
    assert app.badged == [""], "試算表裡沒有顯示小圖示"
    assert app._badge_pending
    assert not app.captures, "還沒按圖示就去取字了"
    app._on_badge_clicked()
    assert app.captures == ["badge_translate"]
    assert not app._badge_pending


def t_sheet_explain_button_captures_first():
    app = _SheetApp(_sel_cfg())
    app._deferred_selection()
    app._on_badge_explain()
    assert app.captures == ["badge_explain"]
    assert not app.explained


def t_sheet_auto_modes_do_nothing():
    for mode in ("translate", "speak"):
        cfg = _sel_cfg(); cfg["select_to_translate"]["mode"] = mode
        app = _SheetApp(cfg)
        app._deferred_selection()
        assert not app.badged and not app.captures and not app.translated


def t_sheet_routing_in_hotkey_action():
    """試算表：連點略過；拖曳只顯示圖示，都不排入背景取字。"""
    calls = []

    class A:
        cfg = _sel_cfg()
        def _debug_select(self, m): calls.append(("debug", m))
        def _deferred_selection(self): calls.append(("sheet",))
        def start_snip(self, **k): calls.append(("snip",))
    old = capture.foreground_is_spreadsheet
    capture.foreground_is_spreadsheet = lambda: True
    old_def = capture.foreground_defers_capture
    capture.foreground_defers_capture = lambda: True
    old_pool = appmod.QThreadPool
    class _Pool:
        @staticmethod
        def globalInstance():
            raise AssertionError("試算表裡不該排入背景取字")
    appmod.QThreadPool = _Pool
    try:
        appmod.QTransApp._on_hotkey_action(A(), "mouse_select_click")
        assert ("sheet",) not in calls
        appmod.QTransApp._on_hotkey_action(A(), "mouse_select")
        assert ("sheet",) in calls
    finally:
        capture.foreground_is_spreadsheet = old
        capture.foreground_defers_capture = old_def
        appmod.QThreadPool = old_pool


def t_word_double_click_shows_icon_without_capture():
    """Word／PowerPoint：雙擊選字照樣出圖示，但不在背景取字。"""
    calls = []

    class A:
        cfg = _sel_cfg()
        def _debug_select(self, m): calls.append(("debug", m))
        def _deferred_selection(self): calls.append(("deferred",))
    olds = (capture.foreground_is_spreadsheet, capture.foreground_defers_capture,
            appmod.QThreadPool)
    capture.foreground_is_spreadsheet = lambda: False
    capture.foreground_defers_capture = lambda: True
    class _Pool:
        @staticmethod
        def globalInstance():
            raise AssertionError("Word 裡不該在背景取字")
    appmod.QThreadPool = _Pool
    try:
        appmod.QTransApp._on_hotkey_action(A(), "mouse_select_click")
        appmod.QTransApp._on_hotkey_action(A(), "mouse_select")
        assert calls.count(("deferred",)) == 2
    finally:
        (capture.foreground_is_spreadsheet, capture.foreground_defers_capture,
         appmod.QThreadPool) = olds


def t_office_doc_detection():
    old_cls, old_proc = capture._foreground_class, capture._foreground_process
    try:
        capture._foreground_process = lambda: ""
        for cls in ("OpusApp", "PPTFrameClass", "XLMAIN"):
            capture._foreground_class = lambda c=cls: c
            assert capture.foreground_defers_capture(), cls
        capture._foreground_class = lambda: "Chrome_WidgetWin_1"
        for exe in ("winword.exe", "powerpnt.exe", "wps.exe", "wpp.exe", "et.exe"):
            capture._foreground_process = lambda e=exe: e
            assert capture.foreground_defers_capture(), exe
        capture._foreground_process = lambda: "chrome.exe"
        assert not capture.foreground_defers_capture()
        # Word 不是試算表：連點不該被略過
        capture._foreground_class = lambda: "OpusApp"
        capture._foreground_process = lambda: "winword.exe"
        assert not capture.foreground_is_spreadsheet()
    finally:
        capture._foreground_class, capture._foreground_process = old_cls, old_proc


def t_passive_capture_skips_file_manager():
    """檔案總管裡雙擊開資料夾，不可以送 Ctrl+C 蓋掉使用者複製／剪下的檔案。"""
    sent = []
    old_cls, old_proc, old_copy = (capture._foreground_class,
                                   capture._foreground_process, capture._send_copy)
    capture._send_copy = lambda: sent.append(1)
    old_focus = capture._focus_class
    capture._focus_class = lambda: "DirectUIHWND"
    try:
        capture._foreground_process = lambda: ""
        for cls in ("CabinetWClass", "Progman", "WorkerW", "#32770"):
            capture._foreground_class = lambda c=cls: c
            assert capture.get_selection_passively() == "", cls
        capture._foreground_class = lambda: "SomethingElse"
        capture._foreground_process = lambda: "explorer.exe"
        assert capture.get_selection_passively() == ""
        assert not sent, "在檔案總管裡仍送出了 Ctrl+C"
        capture._foreground_process = lambda: "chrome.exe"
        assert not capture.foreground_is_file_manager()
    finally:
        capture._foreground_class = old_cls
        capture._foreground_process = old_proc
        capture._send_copy = old_copy
        capture._focus_class = old_focus


def t_sel_target_language_shows_both_when_auto_swap():
    """開著「自動改譯為備用語言」時，選中文也要有「譯」（中翻英）和 💡。"""
    cfg = _sel_cfg()
    cfg["engines"]["claude"]["api_key"] = "k"
    app = _SelApp(cfg)
    app._handle_mouse_selection("這是一段中文")
    assert app.badge_buttons[-1] == (True, True), app.badge_buttons


def t_file_manager_rename_box_still_works():
    """桌面／檔案總管的重新命名框是文字輸入框，選字照常反應。"""
    olds = (capture._foreground_class, capture._foreground_process, capture._focus_class)
    try:
        capture._foreground_class = lambda: "WorkerW"
        capture._foreground_process = lambda: "explorer.exe"
        capture._focus_class = lambda: "Edit"
        assert not capture.foreground_is_file_manager()
        capture._focus_class = lambda: "SysListView32"
        assert capture.foreground_is_file_manager()
        capture._focus_class = lambda: "DirectUIHWND"
        assert capture.foreground_is_file_manager()
    finally:
        capture._foreground_class, capture._foreground_process, capture._focus_class = olds


def t_badge_hides_on_click_elsewhere():
    """取消選取（點別的地方）時，小圖示要立刻收起，不等計時器。"""
    class Geo:
        def __init__(self, inside): self.inside = inside
        def contains(self, _p): return self.inside
    class Badge:
        def __init__(self, inside): self.vis, self.inside = True, inside
        def isVisible(self): return self.vis
        def frameGeometry(self): return Geo(self.inside)
        def hide(self): self.vis = False
    class A:
        _badge_pending = True
        _dismiss_badge_on_click = appmod.QTransApp._dismiss_badge_on_click
    a = A(); a.badge = Badge(inside=False)
    appmod.QTransApp._on_hotkey_action(a, "mouse_down")
    assert not a.badge.vis and not a._badge_pending
    b = A(); b.badge = Badge(inside=True)
    appmod.QTransApp._on_hotkey_action(b, "mouse_down")
    assert b.badge.vis, "按在圖示上卻把圖示收掉了"


def t_capture_is_serialized():
    """雙擊接著三擊會連續觸發兩次取字；兩次不可以交錯借用剪貼簿。"""
    import threading as th
    active, overlap = [0], []
    old = capture._get_selection_locked
    def fake(*a, **k):
        active[0] += 1
        if active[0] > 1:
            overlap.append(1)
        time.sleep(0.05)
        active[0] -= 1
        return "x"
    capture._get_selection_locked = fake
    try:
        ts = [th.Thread(target=capture.get_selection) for _ in range(3)]
        for t in ts: t.start()
        for t in ts: t.join()
    finally:
        capture._get_selection_locked = old
    assert not overlap, "兩次取字同時借用了剪貼簿"


def t_clipboard_writes_marked_private():
    """哨兵與還原都要標記成不進 Win+V 歷程記錄、不同步雲端。"""
    import inspect
    src = inspect.getsource(capture)
    for name in ("ExcludeClipboardContentFromMonitorProcessing",
                 "CanIncludeInClipboardHistory", "CanUploadToCloudClipboard"):
        assert name in src, name
    sel = src.split("def _get_selection_locked(")[1].split("\ndef ")[0]
    assert "_write_sentinel()" in sel
    restore = src.split("def _clipboard_restore")[1].split("\n    def ")[0]
    assert "_PRIVATE_MARKS" in restore


def t_sel_skips_too_short_and_long():
    app = _SelApp(_sel_cfg())
    app._handle_mouse_selection("a")
    app._handle_mouse_selection("x" * 5000)
    assert not app.badged


def t_sel_skips_non_text():
    """純數字、符號、路徑不該觸發。"""
    app = _SelApp(_sel_cfg())
    for junk in ("12345", "----", "123.45", "   "):
        app._handle_mouse_selection(junk)
    assert not app.badged, app.badged


run([("選取：關閉時無反應", t_sel_disabled_does_nothing),
     ("選取：顯示圖示", t_sel_shows_badge),
     ("選取：直接翻譯模式", t_sel_translate_mode),
     ("選取：略過目標語言", t_sel_skips_target_language),
     ("選取：中文改給解釋按鈕", t_sel_target_language_offers_explain),
     ("選取：中文解釋按鈕可關閉", t_sel_target_language_explain_can_be_disabled),
     ("選取：Groq 相容端點也能解釋", t_sel_groq_compatible_endpoint_can_explain),
     ("選取：沒 AI 引擎不顯示解釋", t_sel_no_explain_button_without_ai),
     ("選取：雙擊、三擊也算選取", t_click_tracker_drag_and_double_click),
     ("選取：雙擊偵測可關閉", t_click_tracker_double_click_can_be_disabled),
     ("選取：命令列視窗不自動複製", t_passive_capture_skips_console),
     ("選取：Excel 視窗不自動取字", t_passive_capture_skips_spreadsheet_class),
     ("選取：依執行檔名辨識試算表", t_passive_capture_skips_spreadsheet_process),
     ("選取：分辨拖曳與連點", t_click_tracker_reports_kind),
     ("試算表：先顯示圖示、按下才取字", t_sheet_shows_icon_without_capturing),
     ("試算表：解釋鍵也是按下才取字", t_sheet_explain_button_captures_first),
     ("試算表：自動翻譯／朗讀模式不動作", t_sheet_auto_modes_do_nothing),
     ("試算表：連點略過、拖曳只顯示圖示", t_sheet_routing_in_hotkey_action),
     ("Word／PPT：雙擊與拖曳都先出圖示、不取字", t_word_double_click_shows_icon_without_capture),
     ("辨識 Word／PowerPoint／WPS", t_office_doc_detection),
     ("選取：檔案總管／桌面／對話框不自動取字", t_passive_capture_skips_file_manager),
     ("選取：中文也顯示譯（中翻英）＋解釋", t_sel_target_language_shows_both_when_auto_swap),
     ("選取：重新命名框照常反應", t_file_manager_rename_box_still_works),
     ("小圖示：點別處立刻收起", t_badge_hides_on_click_elsewhere),
     ("剪貼簿：取字一次一個，不交錯", t_capture_is_serialized),
     ("剪貼簿：借用時不進歷程記錄", t_clipboard_writes_marked_private),
     ("選取：略過過短過長", t_sel_skips_too_short_and_long),
     ("選取：略過非文字", t_sel_skips_non_text)])



# ------------------------------------------------- 16. 串流中文編碼
def t_stream_chinese_not_mojibake():
    """串流的中文必須完整，不可以變成 Latin-1 亂碼。

    迴歸測試：SSE 的 Content-Type 是 text/event-stream，不帶 charset，
    requests 會把 encoding 退回 ISO-8859-1。若用 iter_lines(decode_unicode=True)
    就會把 UTF-8 的「很」(E5 BE 88) 讀成「å¾ˆ」。
    """
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"gemini": {"api_key": "k"}}})
    want = "很高興認識你"
    lines = [json.dumps({"candidates": [{"content": {"parts": [{"text": ch}]}}]},
                        ensure_ascii=False).join(["data: ", ""])
             for ch in want]
    tokens = []
    restore = _patch(engines, "http", lambda: FakeSession(
        post=lambda *a, **k: FakeStream(lines)))
    try:
        res = engines.Gemini(cfg).translate_stream(
            "nice to meet you", "auto", "zh-TW", on_token=tokens.append)
    finally:
        restore()

    assert res.text == want, f"譯文被弄壞了：{res.text!r}（應為 {want!r}）"
    assert "".join(tokens) == want, f"逐字輸出被弄壞了：{''.join(tokens)!r}"
    assert "å" not in res.text, "出現 Latin-1 亂碼"


def t_stream_chinese_openai_endpoint():
    """Groq 等 OpenAI 相容端點走同一條解碼路徑，一併守住。"""
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"openai": {"api_key": "k"}}})
    want = "很高興認識你"
    lines = ["data: " + json.dumps({"choices": [{"delta": {"content": ch}}]},
                                   ensure_ascii=False) for ch in want]
    lines.append("data: [DONE]")
    restore = _patch(engines, "http", lambda: FakeSession(
        post=lambda *a, **k: FakeStream(lines)))
    try:
        res = engines.OpenAICompatible(cfg).translate_stream(
            "nice to meet you", "auto", "zh-TW", on_token=lambda t: None)
    finally:
        restore()
    assert res.text == want, f"譯文被弄壞了：{res.text!r}"


def t_stream_emoji_and_mixed():
    """跨三、四位元組的字元（含表情符號）也要完整。"""
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"gemini": {"api_key": "k"}}})
    want = "測試🎓日本語한국어"
    lines = ["data: " + json.dumps(
        {"candidates": [{"content": {"parts": [{"text": want}]}}]},
        ensure_ascii=False)]
    restore = _patch(engines, "http", lambda: FakeSession(
        post=lambda *a, **k: FakeStream(lines)))
    try:
        res = engines.Gemini(cfg).translate_stream(
            "x", "auto", "zh-TW", on_token=lambda t: None)
    finally:
        restore()
    assert res.text == want, f"{res.text!r} != {want!r}"


def t_stream_sets_utf8_encoding():
    """_open_stream 要主動把 encoding 設成 utf-8（第二道保險）。"""
    cfg = cfgmod._deep_merge(BASE_CFG, {"engines": {"gemini": {"api_key": "k"}}})
    stream = FakeStream(['data: {"candidates":[{"content":{"parts":[{"text":"好"}]}}]}'])
    assert stream.encoding == "ISO-8859-1", "測試前提：預設是會出事的編碼"
    restore = _patch(engines, "http", lambda: FakeSession(
        post=lambda *a, **k: stream))
    try:
        engines.Gemini(cfg).translate_stream("x", "auto", "zh-TW",
                                             on_token=lambda t: None)
    finally:
        restore()
    assert stream.encoding == "utf-8", f"沒有改成 utf-8，仍是 {stream.encoding}"


run([("編碼：Gemini 串流中文不亂碼", t_stream_chinese_not_mojibake),
     ("編碼：OpenAI 相容串流中文不亂碼", t_stream_chinese_openai_endpoint),
     ("編碼：表情符號與多語系完整", t_stream_emoji_and_mixed),
     ("編碼：串流強制 utf-8", t_stream_sets_utf8_encoding)])



# ------------------------------------------------- 17. 引擎可用性與排序
def t_first_available_skips_unconfigured():
    """預設引擎指向沒設定好的引擎時，要自動退到真的能用的那個。"""
    from qtrans import uikit
    cfg = cfgmod.load()      # 乾淨設定：只有 Google 與 OpenAI 端點可用
    assert uikit.first_available_engine(cfg, "gemini") != "gemini", "沒金鑰的 Gemini 不該被選中"
    assert uikit.first_available_engine(cfg, "google_free") == "google_free"


def t_first_available_honours_preferred():
    from qtrans import uikit
    cfg = cfgmod._deep_merge(cfgmod.load(), {"engines": {"gemini": {"api_key": "k"}}})
    assert uikit.first_available_engine(cfg, "gemini") == "gemini"


def t_libretranslate_default_unconfigured():
    """公開實例常掛，預設留空比填了連不上更誠實。"""
    assert cfgmod.DEFAULTS["engines"]["libretranslate"]["url"] == ""
    assert engines.LibreTranslate(cfgmod.load()).unavailable_reason()


def t_fallback_order_respected():
    """備援鏈要照使用者排的順序走。"""
    cfg = cfgmod._deep_merge(cfgmod.load(), {
        "auto_fallback": True,
        "fallback_order": ["openai", "google_free", "gemini", "deepl"],
        "engines": {"gemini": {"api_key": "k"}},
    })
    chain = engines.fallback_chain(cfg, "deepl")
    assert chain[0] == "openai", chain
    assert chain.index("openai") < chain.index("google_free") < chain.index("gemini"), chain


run([("可用性：略過未設定引擎", t_first_available_skips_unconfigured),
     ("可用性：尊重指定引擎", t_first_available_honours_preferred),
     ("可用性：LibreTranslate 預設未設定", t_libretranslate_default_unconfigured),
     ("備援：依使用者排序", t_fallback_order_respected)])


# ------------------------------------------------- 18. 朗讀不播到舊音訊
def t_tts_discards_stale_request():
    """先按朗讀譯文再按朗讀原文，兩個下載同時在跑，
    舊的那個即使晚回來也不可以播出去。"""
    from qtrans import tts as ttsmod
    played = []

    class FakeSpeaker:
        _seq = 2                      # 目前最新的請求是 2
        _player = None
        _folder = None

        def _cleanup(self, keep):
            pass

        _play = ttsmod.Speaker._play

    class FakePlayer:
        def stop(self):
            played.append("stop")

        def setSource(self, url):
            played.append(("setSource", str(url)))

        def play(self):
            played.append("play")

    sp = FakeSpeaker()
    sp._player = FakePlayer()

    sp._play(1, "C:/tmp/tts-1.mp3")   # 過期的請求
    assert played == [], f"過期請求不該播放：{played}"

    sp._play(2, "C:/tmp/tts-2.mp3")   # 最新的請求
    assert "play" in played, played


def t_tts_clears_source_before_replay():
    """必須先 setSource(空) 再設新檔，否則 Qt 會重播記憶體裡的舊音訊。"""
    from qtrans import tts as ttsmod
    calls = []

    class FakePlayer:
        def stop(self):
            pass

        def setSource(self, url):
            calls.append(str(url))

        def play(self):
            pass

    class FakeSpeaker:
        _seq = 1
        _player = FakePlayer()

        def _cleanup(self, keep):
            pass

        _play = ttsmod.Speaker._play

    FakeSpeaker()._play(1, "C:/tmp/tts-1.mp3")
    assert len(calls) == 2, f"應該呼叫兩次 setSource，實際 {len(calls)}：{calls}"
    assert "QUrl()" in calls[0] or calls[0] == "", \
        f"第一次要先清空來源，實際是 {calls[0]!r}"
    assert "tts-1.mp3" in calls[1], f"第二次才設新檔，實際是 {calls[1]!r}"


def t_tts_filenames_rotate():
    """每次朗讀要用不同檔名，不能一直覆寫同一個檔。"""
    import inspect
    from qtrans import tts as ttsmod
    src = inspect.getsource(ttsmod._FetchTask.run)
    assert "qtrans_tts.mp3" not in src, "還在用固定檔名"
    assert "self.seq" in src, "檔名應帶序號"


run([("朗讀：丟棄過期請求", t_tts_discards_stale_request),
     ("朗讀：重播前先清空來源", t_tts_clears_source_before_replay),
     ("朗讀：檔名每次輪替", t_tts_filenames_rotate)])



# ------------------------------------------------- 19. 介面一致性修正
def t_listing_follows_fallback_order():
    """設定裡調整備援順序後，下拉選單的排列也要跟著變。"""
    cfg = cfgmod._deep_merge(cfgmod.load(), {
        "fallback_order": ["libretranslate", "openai", "google_free", "gemini", "deepl"]})
    ids = [row[0] for row in engines.listing(cfg)]
    assert ids[:3] == ["libretranslate", "openai", "google_free"], ids

    cfg2 = cfgmod._deep_merge(cfgmod.load(), {
        "fallback_order": ["deepl", "gemini"]})
    ids2 = [row[0] for row in engines.listing(cfg2)]
    assert ids2[0] == "deepl" and ids2[1] == "gemini", ids2


def t_listing_includes_unlisted_engines():
    """fallback_order 沒列到的引擎不可以憑空消失。"""
    cfg = cfgmod._deep_merge(cfgmod.load(), {"fallback_order": ["deepl"]})
    ids = {row[0] for row in engines.listing(cfg)}
    assert ids == set(engines.ENGINES), ids


class _FakeCombo:
    """足以驗證 fill_engine_combo 行為的假下拉選單。"""

    def __init__(self):
        self.items = []          # [(文字, eid)]
        self.data = {}           # {(idx, role): 值}
        self.index = -1
        self._model = self

    def blockSignals(self, flag):
        pass

    def clear(self):
        self.items.clear()
        self.data.clear()

    def model(self):
        return self._model

    def item(self, idx):
        return None              # 模擬拿不到 QStandardItem 的情況

    def addItem(self, text, eid):
        self.items.append((text, eid))

    def count(self):
        return len(self.items)

    def setItemData(self, idx, value, role):
        self.data[(idx, role)] = value

    def findData(self, eid):
        for i, (_t, e) in enumerate(self.items):
            if e == eid:
                return i
        return -1

    def setCurrentIndex(self, idx):
        self.index = idx


def t_combo_marks_unavailable():
    """未設定的引擎要有明顯標示，不能只靠 setEnabled —— 深色主題下看不出來。"""
    from qtrans import uikit
    box = _FakeCombo()
    cfg = cfgmod.load()          # Gemini、DeepL、LibreTranslate 都沒設定
    uikit.fill_engine_combo(box, cfg, "google_free")

    by_id = {eid: text for text, eid in box.items}
    assert "🔒" in by_id["gemini"], by_id["gemini"]
    assert "未設定" in by_id["gemini"]
    assert "🔒" not in by_id["google_free"], "可用的引擎不該被標記"

    # 灰色前景（ForegroundRole）要有設定，這是 setEnabled 之外的第二道標示
    gemini_idx = box.findData("gemini")
    roles = [role for (idx, role) in box.data if idx == gemini_idx]
    assert len(roles) >= 2, f"未設定的項目應同時有提示與顏色，實際 {roles}"


def t_combo_selects_available():
    from qtrans import uikit
    box = _FakeCombo()
    uikit.fill_engine_combo(box, cfgmod.load(), "google_free")
    assert box.items[box.index][1] == "google_free"


def t_settings_dialog_is_not_modal():
    """設定必須非 modal，否則開著設定時彈窗會卡住點不動。"""
    import inspect
    src = inspect.getsource(appmod.QTransApp.open_settings)
    assert ".exec()" not in src, "還在用 modal 的 exec()，會鎖住其他視窗"
    assert "setModal(False)" in src, "沒有明確設成非 modal"
    assert "dialog.show()" in src


def t_popup_speak_signal_carries_direction():
    """彈窗要能分別朗讀原文與譯文。"""
    import inspect
    from qtrans import ui_popup
    src = inspect.getsource(ui_popup.PopupWindow._build_ui)
    assert "speak_requested.emit(True)" in src, "缺少朗讀原文"
    assert "speak_requested.emit(False)" in src, "缺少朗讀譯文"


def t_app_speak_handles_both():
    import inspect
    src = inspect.getsource(appmod.QTransApp._on_popup_speak)
    assert "source" in src and "result_text" in src, src


def t_runtime_config_rebuilds_services():
    """朗讀與歷史的開關要能即時生效，不該需要重新啟動程式。"""
    import inspect
    src = inspect.getsource(appmod.QTransApp._apply_runtime_config)
    assert "_create_speaker" in src, "朗讀從關到開不會被重建"
    assert "History(" in src, "歷史從關到開不會被重建"
    assert "apply_style" in src, "字型大小不會即時套用"


run([("介面：下拉依備援順序排列", t_listing_follows_fallback_order),
     ("介面：未列出的引擎不消失", t_listing_includes_unlisted_engines),
     ("介面：未設定引擎明確標示", t_combo_marks_unavailable),
     ("介面：自動選可用引擎", t_combo_selects_available),
     ("介面：設定視窗非 modal", t_settings_dialog_is_not_modal),
     ("介面：彈窗可朗讀原文與譯文", t_popup_speak_signal_carries_direction),
     ("介面：朗讀處理兩個方向", t_app_speak_handles_both),
     ("介面：設定即時生效不需重啟", t_runtime_config_rebuilds_services)])



# ------------------------------------------------- 20. 自動取字的時序與降級
def t_capture_has_configurable_predelay():
    """取字前的等待要能調整 —— 滑鼠剛放開時各家程式反應速度差很多。"""
    import inspect
    from qtrans import capture
    sig = inspect.signature(capture.get_selection)
    assert "pre_delay" in sig.parameters, "get_selection 沒有 pre_delay 參數"
    assert sig.parameters["pre_delay"].default == 0.05, "熱鍵路徑的預設不該變"

    sig2 = inspect.signature(capture.get_selection_or_clipboard)
    assert "pre_delay" in sig2.parameters


def t_auto_select_does_not_fall_back_to_clipboard():
    """自動偵測框選時，取不到就是取不到，不可以拿剪貼簿舊內容頂替。"""
    import inspect
    src = inspect.getsource(appmod._CaptureTask.run)
    assert "allow_clipboard" in src, "沒有區分兩種取字方式"

    src2 = inspect.getsource(appmod.QTransApp._on_hotkey_action)
    assert "allow_clipboard=False" in src2, "自動模式仍會退回剪貼簿"
    assert "pre_delay" in src2, "自動模式沒有套用較長的等待"


def t_default_predelay_is_generous():
    """自動模式的預設等待要夠長，否則瀏覽器與 Office 幾乎都抓不到。"""
    sel = cfgmod.DEFAULTS["select_to_translate"]
    assert sel["pre_delay_ms"] >= 150, sel["pre_delay_ms"]


def t_empty_capture_is_logged():
    """取不到文字時要留下記錄，不能靜默返回讓人無從查起。"""
    app = _SelApp(_sel_cfg(debug=True))
    app._handle_mouse_selection("")
    assert app.debug_lines, "取不到文字卻沒有任何記錄"
    assert "沒有取到文字" in app.debug_lines[0], app.debug_lines


def t_filter_reasons_are_logged():
    """每一道過濾都要說明為什麼略過。"""
    app = _SelApp(_sel_cfg(debug=True))
    app._handle_mouse_selection("這是一段中文")      # 目標語言
    assert any("目標語言" in line for line in app.debug_lines), app.debug_lines

    app2 = _SelApp(_sel_cfg(debug=True))
    app2._handle_mouse_selection("12345")            # 沒有字母
    assert any("字母" in line for line in app2.debug_lines), app2.debug_lines


def t_speak_mode_calls_speak():
    """直接朗讀模式要真的去唸，而不是翻譯。"""
    app = _SelApp(_sel_cfg(mode="speak"))
    app._handle_mouse_selection("nice to meet you")
    assert app.spoken, "朗讀模式沒有呼叫朗讀"
    assert app.spoken[0][0] == "nice to meet you"
    assert not app.translated, "朗讀模式不該翻譯"


run([("取字：等待時間可調", t_capture_has_configurable_predelay),
     ("取字：自動模式不退回剪貼簿", t_auto_select_does_not_fall_back_to_clipboard),
     ("取字：自動模式預設等待夠長", t_default_predelay_is_generous),
     ("取字：取不到會留記錄", t_empty_capture_is_logged),
     ("取字：過濾原因會留記錄", t_filter_reasons_are_logged),
     ("取字：朗讀模式確實朗讀", t_speak_mode_calls_speak)])



# ------------------------------------------------- 21. Win32 型別宣告
def t_win32_handle_types_declared():
    """GetModuleHandleW 一定要宣告 restype。

    迴歸測試：ctypes 沒指定 restype 時預設 c_int（32 位元），而 64 位元
    Windows 的 module handle 是 64 位元指標 —— 回傳值被截斷成無效 handle，
    SetWindowsHookExW 收到後回報 ERROR_MOD_NOT_FOUND（126），
    「選取即翻譯」和「連按兩下 Ctrl」就永遠裝不上掛鉤。
    這個 bug 在 Linux 上測不出來，只能靠靜態檢查守住。
    """
    src = pathlib.Path("qtrans/hotkeys.py").read_text(encoding="utf-8")
    assert "GetModuleHandleW.restype" in src, "GetModuleHandleW 沒有宣告 restype"
    assert "GetModuleHandleW.argtypes" in src, "GetModuleHandleW 沒有宣告 argtypes"
    assert "GetCurrentThreadId.restype" in src, "GetCurrentThreadId 沒有宣告 restype"

    # 回傳型別必須是指標大小，不能是 c_int
    idx = src.index("GetModuleHandleW.restype")
    line = src[idx:src.index("\n", idx)]
    assert "HMODULE" in line or "c_void_p" in line, line


def t_hook_install_has_fallback():
    """掛鉤安裝要有退路：模組 handle 不行就試 NULL。"""
    src = pathlib.Path("qtrans/hotkeys.py").read_text(encoding="utf-8")
    assert "_install_hook" in src, "沒有共用的掛鉤安裝函式"
    block = src[src.index("def _install_hook"):]
    block = block[:block.index("\n\n\n")] if "\n\n\n" in block else block[:800]
    assert block.count("SetWindowsHookExW") >= 2, "沒有第二次嘗試"
    assert "None, 0" in block, "沒有退回 NULL 的那條路"


def t_keyboard_hook_failure_is_reported():
    """鍵盤掛鉤裝不上也要回報，不能默默失效。"""
    src = pathlib.Path("qtrans/hotkeys.py").read_text(encoding="utf-8")
    assert "連按兩下 Ctrl 的鍵盤監聽" in src, "鍵盤掛鉤失敗沒有回報"


run([("Win32：module handle 型別正確", t_win32_handle_types_declared),
     ("Win32：掛鉤安裝有退路", t_hook_install_has_fallback),
     ("Win32：鍵盤掛鉤失敗會回報", t_keyboard_hook_failure_is_reported)])



# ------------------------------------------------- 22. 不干擾使用者輸入
def t_auto_capture_never_releases_modifiers():
    """自動取字絕對不可以強制鬆開修飾鍵。

    迴歸測試：這個 bug 會毀掉使用者的資料。框選後按 Ctrl+C 時，自動取字
    若送出 Ctrl 的 keyup，系統就認為 Ctrl 放開了；使用者接著按的 C 變成
    單獨的字元輸入，在可編輯區域會把選取的文字整段取代掉 —— 看起來就像
    「複製卻把字刪掉了」。
    """
    import inspect
    from qtrans import capture

    src = inspect.getsource(capture.get_selection_passively)
    assert "release_modifiers=False" in src, "自動取字仍會強制鬆開修飾鍵"
    assert "abort_if_typing=True" in src, "自動取字沒有偵測使用者是否在打字"

    # 熱鍵路徑必須維持原本行為
    sig = inspect.signature(capture.get_selection)
    assert sig.parameters["release_modifiers"].default is True, \
        "熱鍵路徑需要鬆開修飾鍵，否則會送成 Ctrl+Shift+C"
    assert sig.parameters["abort_if_typing"].default is False


def t_auto_capture_aborts_when_typing():
    """偵測到修飾鍵按著就放棄，而且不可以留下副作用。"""
    from qtrans import capture

    clipboard = {"value": "使用者原本的剪貼簿內容"}
    sent = []

    restores = [
        _patch(capture, "_any_modifier_down", lambda: True),
        _patch(capture, "_read_clipboard", lambda: clipboard["value"]),
        _patch(capture, "_write_clipboard",
               lambda v: clipboard.__setitem__("value", v)),
        _patch(capture, "_send_copy", lambda: sent.append(1)),
        _patch(capture, "_release_modifiers", lambda: sent.append("release")),
    ]
    try:
        text = capture.get_selection_passively()
    finally:
        for r in restores:
            r()

    assert text == "", "放棄時不該回傳內容"
    assert not sent, f"放棄時不該送出任何按鍵：{sent}"
    assert clipboard["value"] == "使用者原本的剪貼簿內容", "剪貼簿被弄髒了"


def t_auto_capture_aborts_if_typing_starts_during_delay():
    """等待期間才開始按鍵也要放棄，並且還原剪貼簿。

    這是最常見的時序：框選完立刻按 Ctrl+C，使用者的按鍵落在等待視窗裡。
    """
    from qtrans import capture

    clipboard = {"value": "原本的內容"}
    state = {"checks": 0}
    sent = []

    def typing_starts_later():
        state["checks"] += 1
        return state["checks"] > 1      # 第一次沒按，等待後才按下

    restores = [
        _patch(capture, "_any_modifier_down", typing_starts_later),
        _patch(capture, "_read_clipboard", lambda: clipboard["value"]),
        _patch(capture, "_write_clipboard",
               lambda v: clipboard.__setitem__("value", v)),
        _patch(capture, "_send_copy", lambda: sent.append(1)),
    ]
    try:
        text = capture.get_selection_passively(pre_delay=0.0)
    finally:
        for r in restores:
            r()

    assert text == ""
    assert not sent, "等待後才發現使用者在打字，仍然送出了 Ctrl+C"
    assert clipboard["value"] == "原本的內容", "放棄時沒有還原剪貼簿"


def t_hotkey_capture_still_releases():
    """熱鍵路徑的行為不可以被這次修正改掉。"""
    from qtrans import capture

    clipboard = {"value": "舊的"}
    events = []

    restores = [
        _patch(capture, "_read_clipboard",
               lambda: "選取的文字" if events else clipboard["value"]),
        _patch(capture, "_write_clipboard",
               lambda v: clipboard.__setitem__("value", v)),
        _patch(capture, "_send_copy", lambda: events.append("copy")),
        _patch(capture, "_release_modifiers", lambda: events.append("release")),
        _patch(capture, "_any_modifier_down", lambda: True),   # 按著熱鍵
    ]
    try:
        text = capture.get_selection(timeout=0.2, pre_delay=0.0)
    finally:
        for r in restores:
            r()

    assert "release" in events, "熱鍵路徑沒有鬆開修飾鍵"
    assert "copy" in events, "熱鍵路徑沒有送出 Ctrl+C"
    assert text == "選取的文字", text


run([("輸入安全：自動取字不碰修飾鍵", t_auto_capture_never_releases_modifiers),
     ("輸入安全：打字中就放棄", t_auto_capture_aborts_when_typing),
     ("輸入安全：等待中才打字也放棄", t_auto_capture_aborts_if_typing_starts_during_delay),
     ("輸入安全：熱鍵路徑行為不變", t_hotkey_capture_still_releases)])


# ================================================================ 記錄檔隱私
# 除錯記錄檔曾經把框選到的文字前 40 字寫進去。使用者一天框選幾百次，
# 裡面什麼都有，而這個檔案是明文、不輪替、還鼓勵「傳給別人看」。
# 實際的記錄檔裡真的出現過 API 金鑰，所以這幾項是回歸測試：
# 以後若有人想在記錄裡「順便看一下內容比較好查」，會先被擋下來。

def t_debug_log_never_contains_selected_text():
    secret = "sk-ant-usr-NOT-A-REAL-KEY-abcdefghijklmnop"
    app = _SelApp(_sel_cfg(debug=True))
    app._handle_mouse_selection(secret)
    joined = "\n".join(app.debug_lines)
    assert secret not in joined, f"記錄檔寫入了框選到的文字：{joined!r}"
    assert "sk-ant" not in joined, f"記錄檔寫入了文字片段：{joined!r}"
    assert str(len(secret)) in joined, "長度應該要記，否則診斷不了"


def t_debug_log_skip_reasons_carry_no_text():
    app = _SelApp(_sel_cfg(debug=True, min_chars=50))
    app._handle_mouse_selection("MySecretPassword123")
    joined = "\n".join(app.debug_lines)
    assert "MySecretPassword123" not in joined, joined
    assert "略過" in joined, "略過的理由還是要記下來"


def t_debug_log_miss_message_does_not_blame_delay():
    # 實測 525 次框選中有 244 次取不到字，而失敗是成串出現的 ——
    # 典型是使用者在拖檔案或拉視窗，不是等待時間不夠。舊訊息
    # 直接建議「調高等待時間」，會把人帶往錯的方向。
    app = _SelApp(_sel_cfg(debug=True))
    app._handle_mouse_selection("")
    joined = "\n".join(app.debug_lines)
    assert "本來就不是在選文字" in joined, joined
    assert joined.index("本來就不是在選文字") < joined.index("放開滑鼠後等待"), \
        "最可能的原因要排在調參數建議前面"


run([("記錄檔隱私：不寫入框選到的文字", t_debug_log_never_contains_selected_text),
     ("記錄檔隱私：略過理由也不帶文字", t_debug_log_skip_reasons_carry_no_text),
     ("記錄檔正確性：失敗訊息不先怪等待時間", t_debug_log_miss_message_does_not_blame_delay)])


# ================================================================ 品牌符號
# Ro 是作者簽名，放在使用者看得到的介面上。它純屬裝飾，所以這一組
# 測試的重點不是「畫得好不好看」，而是「畫不出來時程式照樣能用」。

from qtrans import brand as brandmod


def t_brand_white_version_flips_only_the_figure():
    black, white = brandmod.MARK_SVG, brandmod.MARK_SVG_WHITE
    assert black.count('class="fig"') == 4, "人形與腿應該是 4 條路徑"
    flipped = [l for l in white.splitlines() if 'class="fig"' in l]
    assert len(flipped) == 4
    for line in flipped:
        assert 'fill="#ffffff"' in line, line
        assert '#231816' not in line, line


def t_brand_white_version_keeps_the_football_readable():
    # 足球的五邊形必須留著深色，否則反白後整顆球變成一塊白斑。
    white = brandmod.MARK_SVG_WHITE
    non_fig_dark = [l for l in white.splitlines()
                    if '#231816' in l and 'class="fig"' not in l]
    assert non_fig_dark, "足球的五邊形被一起轉白了"
    assert 'stroke="#ffffff" stroke-width="3.5"' in white, "反白版少了分離用的白框"


def t_brand_aspect_ratio_is_fixed():
    assert abs(brandmod.ASPECT - 520 / 334) < 1e-9


def t_brand_degrades_without_qtsvg():
    # 測試環境的 Qt 替身沒有 QtSvg，正好等同於使用者裝了精簡版 PySide6。
    # 這種時候要安靜地不顯示，不能讓翻譯程式整個起不來。
    assert brandmod.ro_pixmap(18) is None
    assert brandmod.ro_label(18) is None


def t_brand_never_raises():
    for h in (1, 18, 56, 512):
        for dark in (True, False):
            brandmod.ro_pixmap(h, dark=dark)      # 不得拋例外
    brandmod.ro_label(0)
    brandmod.ro_label(18, opacity=1.0)


def t_brand_ui_guards_against_missing_mark():
    # 三個放置點都必須檢查 None。少一個，QtSvg 不在的機器上就開不了視窗。
    import inspect
    from qtrans import ui_main, ui_settings

    main_src = inspect.getsource(ui_main.MainWindow._build_ui)
    assert "ro_label" in main_src, "主視窗沒有放上 Ro"
    assert "if mark is not None" in main_src, "主視窗沒有檢查 Ro 畫得出來"

    about_src = inspect.getsource(ui_main.MainWindow._about)
    assert "ro_pixmap" in about_src, "關於視窗沒有放上 Ro"
    assert "if pm is not None" in about_src, "關於視窗沒有備援圖示"

    # 設定視窗的版面直接建在 __init__ 裡，沒有獨立的 _build_ui。
    set_src = inspect.getsource(ui_settings.SettingsDialog.__init__)
    assert "ro_label" in set_src, "設定視窗沒有放上 Ro"
    assert "if mark is not None" in set_src, "設定視窗沒有檢查 Ro 畫得出來"


run([("品牌：反白版只翻轉人形", t_brand_white_version_flips_only_the_figure),
     ("品牌：反白版的足球仍看得出來", t_brand_white_version_keeps_the_football_readable),
     ("品牌：長寬比固定不變形", t_brand_aspect_ratio_is_fixed),
     ("品牌：缺少 QtSvg 時安靜降級", t_brand_degrades_without_qtsvg),
     ("品牌：任何尺寸都不拋例外", t_brand_never_raises),
     ("品牌：三個放置點都有防呆", t_brand_ui_guards_against_missing_mark)])


# ---------------------------------------------------------- 截圖／圖片翻譯
from qtrans import ocr as ocrmod


def _img():
    return ocrmod.ImagePayload(encoded=b"\x89PNGfake", mime="image/png",
                               bgra=b"\x00" * 16, width=2, height=2)


def _ocr_cfg(engine="auto", gemini_key="", openai_base=""):
    cfg = cfgmod.load()
    cfg["ocr"] = {"engine": engine, "windows_lang": ""}
    cfg["engines"]["gemini"]["api_key"] = gemini_key
    cfg["engines"]["openai"]["base_url"] = openai_base
    cfg["retry"] = {"attempts": 0}
    return cfg


def t_ocr_tidy_cjk_spaces():
    """Windows OCR 會把每個漢字隔一個空白，英文單字間的空白要保留。"""
    assert ocrmod.tidy_line("光 合 作 用 是 植 物") == "光合作用是植物"
    assert ocrmod.tidy_line("Hello world 你 好") == "Hello world 你好"
    assert ocrmod.tidy_line("溫 度 25 ° C") == "溫度 25 ° C"
    assert ocrmod.tidy_line("（ 一 ） 實 驗 目 的") == "（一）實驗目的"


def t_ocr_tidy_text():
    assert ocrmod.tidy_text("```\nline1\nline2\n```") == "line1\nline2"
    assert ocrmod.tidy_text("[NO_TEXT]") == ""
    assert ocrmod.tidy_text("a\n\n\n\nb") == "a\n\nb"
    assert ocrmod.tidy_text("  \r\nA\r\nB  ") == "A\nB"


def t_ocr_default_config():
    cfg = cfgmod.load()
    assert cfg["ocr"]["engine"] == "auto"
    hk = cfg["hotkeys"]["ocr"]
    assert hk["ctrl"] and hk["alt"] and hk["key"] == "Q"
    assert hotkeys.describe(hk) == "Ctrl+Alt+Q"


def t_ocr_windows_unavailable_off_windows():
    """在非 Windows 上要誠實說不能用，而且不可以拋例外。"""
    if sys.platform != "win32":
        assert ocrmod.windows_unavailable_reason()
        assert ocrmod.windows_languages() == []


def t_ocr_chain_auto():
    restore = _patch(ocrmod, "windows_unavailable_reason", lambda: "")
    try:
        assert ocrmod.chain(_ocr_cfg("auto", gemini_key="k")) == ["gemini", "windows"]
        assert ocrmod.chain(_ocr_cfg("auto")) == ["windows"], "沒有金鑰就只能用 Windows"
    finally:
        restore()
    restore = _patch(ocrmod, "windows_unavailable_reason", lambda: "沒裝")
    try:
        assert ocrmod.chain(_ocr_cfg("auto", gemini_key="k")) == ["gemini"]
        assert ocrmod.chain(_ocr_cfg("auto")) == []
    finally:
        restore()


def t_ocr_chain_explicit_no_fallback():
    """使用者明確指定的辨識方式，失敗要讓他知道，不能默默換掉。"""
    assert ocrmod.chain(_ocr_cfg("windows", gemini_key="k")) == ["windows"]
    assert ocrmod.chain(_ocr_cfg("openai")) == ["openai"]


def t_ocr_nothing_available_message():
    restore = _patch(ocrmod, "windows_unavailable_reason", lambda: "沒裝")
    try:
        ocrmod.recognize(_img(), _ocr_cfg("auto"))
    except ocrmod.OcrError as exc:
        assert "Gemini" in str(exc) and "requirements" in str(exc)
    else:
        raise AssertionError("沒有任何辨識方式時應該要說明怎麼設定")
    finally:
        restore()


def t_ocr_gemini_payload_and_parse():
    sent = {}

    def fake_post(url, **kw):
        sent["url"] = url
        sent["body"] = json.loads(kw["data"].decode("utf-8"))
        sent["headers"] = kw["headers"]
        return FakeResp({"candidates": [{"content": {"parts": [
            {"text": "光 合 作 用\nPhotosynthesis"}]}}]})

    restore = _patch(engines, "http", lambda: FakeSession(post=fake_post))
    try:
        res = ocrmod.recognize(_img(), _ocr_cfg("gemini", gemini_key="KEY"))
    finally:
        restore()
    assert res.text == "光合作用\nPhotosynthesis"
    assert ":generateContent" in sent["url"]
    assert sent["headers"]["x-goog-api-key"] == "KEY"
    parts = sent["body"]["contents"][0]["parts"]
    inline = parts[0]["inline_data"]
    assert inline["mime_type"] == "image/png"
    import base64
    assert base64.b64decode(inline["data"]) == b"\x89PNGfake"
    assert "Transcribe" in parts[1]["text"]
    assert "Gemini" in res.engine


def t_ocr_gemini_blocked():
    restore = _patch(engines, "http", lambda: FakeSession(
        post=lambda *a, **k: FakeResp({"promptFeedback": {"blockReason": "SAFETY"}})))
    try:
        ocrmod.recognize(_img(), _ocr_cfg("gemini", gemini_key="KEY"))
    except ocrmod.OcrError as exc:
        assert "SAFETY" in str(exc)
    else:
        raise AssertionError("被拒絕時要回報原因")
    finally:
        restore()


def t_ocr_openai_payload():
    sent = {}

    def fake_post(url, **kw):
        sent["url"] = url
        sent["body"] = json.loads(kw["data"].decode("utf-8"))
        return FakeResp({"choices": [{"message": {"content": "Hello"}}]})

    restore = _patch(engines, "http", lambda: FakeSession(post=fake_post))
    try:
        res = ocrmod.recognize(_img(), _ocr_cfg("openai", openai_base="http://localhost:11434/v1"))
    finally:
        restore()
    assert res.text == "Hello"
    assert sent["url"] == "http://localhost:11434/v1/chat/completions"
    content = sent["body"]["messages"][0]["content"]
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


def t_ocr_auto_falls_back_to_windows():
    """Gemini 失敗（例如額度用完）時，auto 模式改用 Windows OCR。"""
    calls = []
    r1 = _patch(ocrmod, "windows_unavailable_reason", lambda: "")
    r2 = _patch(ocrmod, "recognize_windows",
                lambda img, lang="": calls.append(lang) or ocrmod.OcrResult("ok", "Windows OCR"))
    r3 = _patch(engines, "http", lambda: FakeSession(
        post=lambda *a, **k: FakeResp({}, status=403)))
    try:
        res = ocrmod.recognize(_img(), _ocr_cfg("auto", gemini_key="KEY"))
    finally:
        r3(); r2(); r1()
    assert res.text == "ok" and calls == [""]


def t_ocr_all_fail_lists_each():
    r1 = _patch(ocrmod, "windows_unavailable_reason", lambda: "")
    r2 = _patch(ocrmod, "recognize_windows",
                lambda img, lang="": (_ for _ in ()).throw(ocrmod.OcrError("沒有中文元件")))
    r3 = _patch(engines, "http", lambda: FakeSession(
        post=lambda *a, **k: FakeResp({}, status=403)))
    try:
        ocrmod.recognize(_img(), _ocr_cfg("auto", gemini_key="KEY"))
    except ocrmod.OcrError as exc:
        msg = str(exc)
        assert "Gemini" in msg and "沒有中文元件" in msg, msg
    else:
        raise AssertionError("全部失敗要拋錯")
    finally:
        r3(); r2(); r1()


def t_ocr_cancel_stops_before_request():
    ev = threading.Event()
    ev.set()
    try:
        ocrmod.recognize(_img(), _ocr_cfg("gemini", gemini_key="KEY"), ev)
    except engines.Cancelled:
        pass
    else:
        raise AssertionError("已取消就不該再送出請求")


def t_ocr_windows_path_with_fake_winrt():
    """用假的 WinRT 模組跑一次 Windows OCR 的程式路徑，抓拼字與呼叫順序錯誤。

    真正的 WinRT 只有 Windows 有；這裡確認的是「我們怎麼呼叫它」：
    像素格式、尺寸、await、逐行重組與漢字空白清除。
    """
    import types
    calls = {}

    class Lang:
        def __init__(self, tag):
            self.language_tag, self.display_name = tag, tag

    class Line:
        def __init__(self, text):
            self.text = text

    class Result:
        lines = [Line("光 合 作 用"), Line("Hello world")]

    class Engine:
        recognizer_language = Lang("zh-Hant-TW")

        def recognize_async(self, bitmap):
            calls["bitmap"] = bitmap

            async def _co():
                return Result()
            return _co()

    class OcrEngine:
        max_image_dimension = 10000
        available_recognizer_languages = [Lang("zh-Hant-TW"), Lang("en-US")]

        @staticmethod
        def try_create_from_user_profile_languages():
            return Engine()

        @staticmethod
        def try_create_from_language(lang):
            calls["lang"] = lang.language_tag
            return None if lang.language_tag == "xx" else Engine()

    class SoftwareBitmap:
        @staticmethod
        def create_copy_from_buffer(buf, fmt, w, h, alpha):
            return ("bitmap", bytes(buf), fmt, w, h, alpha)

    mods = {
        "winrt": types.ModuleType("winrt"),
        "winrt.runtime": types.ModuleType("winrt.runtime"),
        "winrt.windows": types.ModuleType("winrt.windows"),
        "winrt.windows.media": types.ModuleType("winrt.windows.media"),
        "winrt.windows.media.ocr": types.ModuleType("winrt.windows.media.ocr"),
        "winrt.windows.graphics": types.ModuleType("winrt.windows.graphics"),
        "winrt.windows.graphics.imaging": types.ModuleType("winrt.windows.graphics.imaging"),
        "winrt.windows.globalization": types.ModuleType("winrt.windows.globalization"),
        "winrt.windows.foundation": types.ModuleType("winrt.windows.foundation"),
        "winrt.windows.foundation.collections": types.ModuleType("winrt.windows.foundation.collections"),
    }
    mods["winrt.runtime"].ApartmentType = types.SimpleNamespace(MTA=1)
    mods["winrt.runtime"].init_apartment = lambda t: calls.setdefault("apartment", t)
    mods["winrt.windows.media.ocr"].OcrEngine = OcrEngine
    img_mod = mods["winrt.windows.graphics.imaging"]
    img_mod.SoftwareBitmap = SoftwareBitmap
    img_mod.BitmapPixelFormat = types.SimpleNamespace(BGRA8=87)
    img_mod.BitmapAlphaMode = types.SimpleNamespace(PREMULTIPLIED=0)
    mods["winrt.windows.globalization"].Language = Lang

    saved = {k: sys.modules.get(k) for k in mods}
    sys.modules.update(mods)
    r1 = _patch(ocrmod, "IS_WINDOWS", True)
    try:
        assert ocrmod.windows_unavailable_reason() == ""
        assert ocrmod.windows_languages() == [("zh-Hant-TW", "zh-Hant-TW"), ("en-US", "en-US")]
        res = ocrmod.recognize_windows(_img())
        assert res.text == "光合作用\nHello world", res.text
        assert "zh-Hant-TW" in res.engine
        bm = calls["bitmap"]
        assert bm[2] == 87 and bm[3] == 2 and bm[4] == 2 and bm[1] == b"\x00" * 16
        assert calls["apartment"] == 1
        ocrmod.recognize_windows(_img(), "en-US")
        assert calls["lang"] == "en-US"
        try:
            ocrmod.recognize_windows(_img(), "xx")
        except ocrmod.OcrError as exc:
            assert "光學字元辨識" in str(exc)
        else:
            raise AssertionError("語言元件沒裝要說明怎麼裝")
        big = ocrmod.ImagePayload(b"", "image/png", b"", 20000, 10)
        try:
            ocrmod.recognize_windows(big)
        except ocrmod.OcrError as exc:
            assert "太大" in str(exc)
        else:
            raise AssertionError("超過尺寸上限要提示")
    finally:
        r1()
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


class _Recorder:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *a, **k: self.calls.append((name, a))


class _OcrApp:
    """只取 QTransApp 的圖片相關方法來測。"""

    def __init__(self):
        self.cfg = cfgmod.load()
        self.popup = _Recorder()
        self.popup.current_engine = lambda: "google_free"
        self.popup.current_target = lambda: "zh-TW"
        self.main = _Recorder()
        self.translated = []
        self._ocr_pending = {}
        self._ocr_cancel = None
        self.snips = []

    def _translate(self, text, engine_id, src, tgt, origin, is_retry=False):
        self.translated.append((text, origin))

    def start_snip(self, origin="popup", purpose="translate"):
        self.snips.append(origin if purpose == "translate" else f"{origin}:{purpose}")

    _on_ocr_done = appmod.QTransApp._on_ocr_done
    _on_ocr_failed = appmod.QTransApp._on_ocr_failed
    _on_hotkey_action = appmod.QTransApp._on_hotkey_action


def t_app_ocr_result_goes_to_translation():
    app = _OcrApp()
    app._ocr_pending[7] = "popup"
    app._on_ocr_done(7, ocrmod.OcrResult("Hello", "Windows OCR"))
    assert app.translated == [("Hello", "popup")]
    names = [c[0] for c in app.popup.calls]
    assert "show_loading" in names and "set_ocr_note" in names


def t_app_ocr_empty_shows_error():
    app = _OcrApp()
    app._ocr_pending[3] = "main"
    app._on_ocr_done(3, ocrmod.OcrResult("  ", "Windows OCR"))
    assert app.translated == [], "沒有文字不該送翻譯"
    assert app.main.calls and app.main.calls[0][0] == "show_error"


def t_app_ocr_stale_result_ignored():
    """使用者已經開始下一次截圖或翻譯，上一次的辨識結果不能跳出來蓋掉。"""
    app = _OcrApp()
    app._on_ocr_done(99, ocrmod.OcrResult("old", "x"))
    app._on_ocr_failed(99, "boom")
    assert app.translated == [] and app.popup.calls == [] and app.main.calls == []


def t_app_ocr_hotkey_starts_snip():
    """截圖熱鍵不可以走取選取文字那條路（會送 Ctrl+C、動到剪貼簿）。"""
    app = _OcrApp()
    restore = _patch(appmod, "QThreadPool", None)   # 若誤走擷取流程會直接炸
    try:
        app._on_hotkey_action("ocr")
    finally:
        restore()
    assert app.snips == ["popup"]


def t_app_ocr_hotkey_registered():
    import inspect
    src = inspect.getsource(appmod.QTransApp._start_hotkeys)
    assert '"ocr"' in src, "截圖熱鍵沒有註冊"


def t_ui_snip_image_paths():
    from qtrans import ui_snip
    assert ui_snip.is_image_path("C:/a/B.JPG")
    assert ui_snip.is_image_path("x.webp")
    assert not ui_snip.is_image_path("x.pdf")
    assert not ui_snip.is_image_path("")


run([("圖片：漢字間空白清除", t_ocr_tidy_cjk_spaces),
     ("圖片：整段文字整理", t_ocr_tidy_text),
     ("圖片：預設設定與熱鍵", t_ocr_default_config),
     ("圖片：非 Windows 誠實標示", t_ocr_windows_unavailable_off_windows),
     ("圖片：auto 的嘗試順序", t_ocr_chain_auto),
     ("圖片：指定引擎不備援", t_ocr_chain_explicit_no_fallback),
     ("圖片：沒有可用方式時說明設定", t_ocr_nothing_available_message),
     ("圖片：Gemini 請求格式與解析", t_ocr_gemini_payload_and_parse),
     ("圖片：Gemini 拒絕時回報原因", t_ocr_gemini_blocked),
     ("圖片：OpenAI 相容請求格式", t_ocr_openai_payload),
     ("圖片：Gemini 失敗改用 Windows", t_ocr_auto_falls_back_to_windows),
     ("圖片：全部失敗列出每家原因", t_ocr_all_fail_lists_each),
     ("圖片：取消後不送請求", t_ocr_cancel_stops_before_request),
     ("圖片：Windows OCR 呼叫路徑（假 WinRT）", t_ocr_windows_path_with_fake_winrt),
     ("圖片：辨識結果接上翻譯流程", t_app_ocr_result_goes_to_translation),
     ("圖片：沒辨識到字顯示提示", t_app_ocr_empty_shows_error),
     ("圖片：過期的辨識結果被丟棄", t_app_ocr_stale_result_ignored),
     ("圖片：截圖熱鍵不碰剪貼簿", t_app_ocr_hotkey_starts_snip),
     ("圖片：截圖熱鍵有註冊", t_app_ocr_hotkey_registered),
     ("圖片：圖片副檔名判斷", t_ui_snip_image_paths)])


# ------------------------------------------------- Claude／ChatGPT／解釋模式
from qtrans import explain as explainmod
from qtrans import worker as workermod


def _llm_cfg(**keys):
    cfg = cfgmod.load()
    cfg["retry"] = {"attempts": 0}
    for eid, key in keys.items():
        cfg["engines"][eid]["api_key"] = key
    return cfg


def t_new_engine_defaults():
    cfg = cfgmod.load()
    assert cfg["engines"]["claude"]["model"] == "claude-opus-5-5"
    assert cfg["engines"]["claude"]["effort"] == "low"
    assert cfg["engines"]["chatgpt"]["model"] == "gpt-5.6-luna"
    assert ("engines", "claude", "api_key") in cfgmod.SECRET_PATHS
    assert ("engines", "chatgpt", "api_key") in cfgmod.SECRET_PATHS
    assert engines.Claude.is_llm and engines.Claude.supports_stream
    assert engines.ChatGPT.is_llm and engines.ChatGPT.supports_stream
    assert engines.ChatGPT(cfg).unavailable_reason(), "沒金鑰要標示未設定"


def t_old_config_gets_new_engines_in_fallback():
    """舊設定檔的備援順序沒有新引擎，載入時要補上，不然填了金鑰也不會備援。"""
    cfgmod.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    backup = cfgmod.CONFIG_PATH.read_text(encoding="utf-8") if cfgmod.CONFIG_PATH.exists() else None
    try:
        cfgmod.CONFIG_PATH.write_text(json.dumps(
            {"fallback_order": ["deepl", "gemini"]}), encoding="utf-8")
        order = cfgmod.load()["fallback_order"]
        assert order[:2] == ["deepl", "gemini"], "使用者原本的順序不能被打亂"
        assert "claude" in order and "chatgpt" in order
        assert cfgmod.DEFAULTS["fallback_order"].count("claude") == 1, "不可以改到預設值"
    finally:
        if backup is None:
            cfgmod.CONFIG_PATH.unlink()
        else:
            cfgmod.CONFIG_PATH.write_text(backup, encoding="utf-8")


def t_chatgpt_stream_payload():
    sent = {}

    def fake_post(url, **kw):
        sent["url"], sent["headers"] = url, kw["headers"]
        sent["body"] = json.loads(kw["data"].decode("utf-8"))
        return FakeStream(['data: {"choices":[{"delta":{"content":"你"}}]}',
                           'data: {"choices":[{"delta":{"content":"好"}}]}',
                           "data: [DONE]"])

    got = []
    restore = _patch(engines, "http", lambda: FakeSession(post=fake_post))
    try:
        res = engines.ChatGPT(_llm_cfg(chatgpt="sk-x")).translate_stream(
            "Hello", "auto", "zh-TW", got.append)
    finally:
        restore()
    assert res.text == "你好" and got == ["你", "好"]
    assert sent["url"] == "https://api.openai.com/v1/chat/completions"
    assert sent["headers"]["Authorization"] == "Bearer sk-x"
    body = sent["body"]
    assert body["model"] == "gpt-5.6-luna" and body["stream"] is True
    assert body["reasoning_effort"] == "low"
    assert "temperature" not in body, "GPT-5 系列推理模型不接受 temperature"
    assert "ChatGPT" in res.engine


def t_chatgpt_ignores_compatible_endpoint():
    """ChatGPT 一律走官方網址，不受相容端點設定影響（那裡常是本地模型）。"""
    sent = {}
    cfg = _llm_cfg(chatgpt="sk-x")
    cfg["engines"]["openai"]["base_url"] = "http://localhost:11434/v1"

    def fake_post(url, **kw):
        sent["url"] = url
        return FakeResp({"choices": [{"message": {"content": "ok"}}]})

    restore = _patch(engines, "http", lambda: FakeSession(post=fake_post))
    try:
        engines.ChatGPT(cfg).translate("hi", "auto", "zh-TW")
    finally:
        restore()
    assert sent["url"].startswith("https://api.openai.com/")


class _FakeClaudeStream:
    def __init__(self, pieces, final):
        self.pieces, self.final = pieces, final
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.closed = True
        return False

    @property
    def text_stream(self):
        yield from self.pieces

    def get_final_message(self):
        return self.final


def _claude_message(text, stop="end_turn", model="claude-opus-5-5", category=None):
    import types
    return types.SimpleNamespace(
        content=[types.SimpleNamespace(type="thinking", thinking=""),
                 types.SimpleNamespace(type="text", text=text)],
        stop_reason=stop, model=model,
        stop_details=types.SimpleNamespace(category=category) if category else None)


def _fake_claude(pieces, final, record):
    import types

    def stream(**params):
        record.update(params)
        record["stream"] = _FakeClaudeStream(pieces, final)
        return record["stream"]

    beta = types.SimpleNamespace(messages=types.SimpleNamespace(stream=stream))
    return lambda *a, **k: types.SimpleNamespace(beta=beta)


def t_claude_stream_params():
    rec, got = {}, []
    restore = _patch(engines, "_claude_client",
                     _fake_claude(["你", "好"], _claude_message("你好"), rec))
    try:
        res = engines.Claude(_llm_cfg(claude="sk-ant")).translate_stream(
            "Hello", "auto", "zh-TW", got.append)
    finally:
        restore()
    assert res.text == "你好" and got == ["你", "好"]
    assert rec["model"] == "claude-opus-5-5"
    assert rec["output_config"] == {"effort": "low"}
    assert rec["fallbacks"] == "default" and rec["betas"] == ["server-side-fallback-2026-07-01"]
    assert "temperature" not in rec and "thinking" not in rec
    assert rec["max_tokens"] >= 4000
    assert "Hello" in rec["messages"][0]["content"]
    assert "claude-opus-5-5" in res.engine


def t_claude_reports_fallback_model():
    """拒答備援換了模型時，標示實際完成的模型。"""
    rec = {}
    restore = _patch(engines, "_claude_client", _fake_claude(
        ["ok"], _claude_message("ok", model="claude-opus-4-8"), rec))
    try:
        res = engines.Claude(_llm_cfg(claude="k")).translate("x", "auto", "zh-TW")
    finally:
        restore()
    assert "claude-opus-4-8" in res.engine


def t_claude_refusal():
    restore = _patch(engines, "_claude_client", _fake_claude(
        [], _claude_message("", stop="refusal", category="cyber"), {}))
    try:
        engines.Claude(_llm_cfg(claude="k")).translate("x", "auto", "zh-TW")
    except engines.EngineError as exc:
        assert "cyber" in str(exc)
    else:
        raise AssertionError("拒答要回報原因")
    finally:
        restore()


def t_claude_cancel_closes_stream():
    rec = {}
    ev = threading.Event()

    def on_token(_p):
        ev.set()            # 收到第一段就模擬使用者選了新文字

    restore = _patch(engines, "_claude_client",
                     _fake_claude(["a", "b", "c"], _claude_message("abc"), rec))
    try:
        engines.Claude(_llm_cfg(claude="k")).translate_stream("x", "auto", "zh-TW",
                                                               on_token, ev)
    except engines.Cancelled:
        pass
    else:
        raise AssertionError("取消後要停止")
    finally:
        restore()
    assert rec["stream"].closed, "取消時要關閉串流"


def t_claude_no_key():
    try:
        engines.Claude(_llm_cfg()).translate("x", "auto", "zh-TW")
    except engines.EngineError as exc:
        assert "金鑰" in str(exc)
    else:
        raise AssertionError


def t_claude_error_mapping():
    try:
        import anthropic
        import httpx2 as httpx
    except Exception:
        return      # 沒裝 SDK 的環境略過；對應邏輯在有 SDK 的環境測
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")

    def make(cls, code):
        return cls("boom", response=httpx.Response(code, request=req), body=None)

    e = engines._claude_error(make(anthropic.AuthenticationError, 401))
    assert "金鑰" in str(e) and not e.retryable
    e = engines._claude_error(make(anthropic.RateLimitError, 429))
    assert e.retryable and e.status == 429
    e = engines._claude_error(make(anthropic.InternalServerError, 500))
    assert e.retryable
    e = engines._claude_error(make(anthropic.NotFoundError, 404))
    assert "模型" in str(e)
    e = engines._claude_error(anthropic.APIConnectionError(request=req))
    assert e.retryable


def t_ocr_chain_includes_claude_chatgpt():
    restore = _patch(ocrmod, "windows_unavailable_reason", lambda: "")
    try:
        cfg = _llm_cfg(claude="k", chatgpt="k")
        cfg["ocr"] = {"engine": "auto"}
        assert ocrmod.chain(cfg) == ["claude", "chatgpt", "windows"]
    finally:
        restore()


def t_ocr_claude_image_block():
    rec = {}
    restore = _patch(engines, "_claude_client",
                     _fake_claude(["Hi"], _claude_message("Hi"), rec))
    try:
        cfg = _llm_cfg(claude="k")
        cfg["ocr"] = {"engine": "claude"}
        res = ocrmod.recognize(_img(), cfg)
    finally:
        restore()
    content = rec["messages"][0]["content"]
    assert content[0]["type"] == "image"
    assert content[0]["source"]["media_type"] == "image/png"
    assert res.text == "Hi" and "Claude" in res.engine


def t_explain_prompt():
    cfg = cfgmod.load()
    p = explainmod.build_prompt(cfg, "Mitochondria", "zh-TW")
    assert "Mitochondria" in p and "Traditional Chinese" in p
    assert explainmod.IMAGE_PLACEHOLDER in explainmod.build_prompt(cfg, "", "zh-TW")
    cfg["explain"] = {"prompt": "給國中生：{text} 用 {target_name}"}
    assert explainmod.build_prompt(cfg, "DNA", "en") == "給國中生：DNA 用 English"


def t_explain_chain():
    cfg = _llm_cfg(gemini="g", claude="c")
    cfg["engines"]["openai"]["base_url"] = ""
    cfg["explain"] = {"engine": "auto"}
    assert explainmod.chain(cfg, "claude")[0] == "claude"
    assert explainmod.chain(cfg, "google_free")[0] == "gemini", "不是 LLM 時依備援順序挑"
    assert "google_free" not in explainmod.chain(cfg, "google_free")
    cfg["explain"] = {"engine": "claude"}
    assert explainmod.chain(cfg, "google_free")[0] == "claude"
    empty = _llm_cfg()
    empty["engines"]["openai"]["base_url"] = ""
    assert explainmod.chain(empty, "google_free") == []
    # 相容端點留著官方預設網址但沒金鑰：不能算可用（送出去只會 401）
    assert explainmod.chain(_llm_cfg(), "google_free") == []
    local = _llm_cfg()
    local["engines"]["openai"]["base_url"] = "http://localhost:11434/v1"
    assert explainmod.chain(local, "google_free") == ["openai"], "本地模型不需要金鑰"


def t_explain_gemini_with_image():
    sent = {}

    def fake_post(url, **kw):
        sent["url"] = url
        sent["body"] = json.loads(kw["data"].decode("utf-8"))
        return FakeStream(['data: {"candidates":[{"content":{"parts":[{"text":"這是"}]}}]}',
                           'data: {"candidates":[{"content":{"parts":[{"text":"細胞"}]}}]}'])

    got = []
    restore = _patch(engines, "http", lambda: FakeSession(post=fake_post))
    try:
        text, label = explainmod.ask("gemini", _llm_cfg(gemini="g"), "說明", _img(), got.append)
    finally:
        restore()
    assert text == "這是細胞" and got == ["這是", "細胞"]
    parts = sent["body"]["contents"][0]["parts"]
    assert "inline_data" in parts[0] and parts[1]["text"] == "說明"
    assert "streamGenerateContent" in sent["url"]


def t_explain_chatgpt_with_image():
    sent = {}

    def fake_post(url, **kw):
        sent["body"] = json.loads(kw["data"].decode("utf-8"))
        return FakeStream(['data: {"choices":[{"delta":{"content":"OK"}}]}', "data: [DONE]"])

    restore = _patch(engines, "http", lambda: FakeSession(post=fake_post))
    try:
        text, label = explainmod.ask("chatgpt", _llm_cfg(chatgpt="k"), "說明", _img())
    finally:
        restore()
    content = sent["body"]["messages"][0]["content"]
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert "temperature" not in sent["body"] and text == "OK"


def t_explain_rejects_non_llm():
    try:
        explainmod.ask("google_free", cfgmod.load(), "x")
    except engines.EngineError:
        pass
    else:
        raise AssertionError


def t_explain_task_no_engine_message():
    sig = workermod.TranslateSignals()
    failed = []
    sig.failed.connect(lambda rid, msg: failed.append(msg))
    workermod._ExplainTask(1, cfgmod.load(), [], "p", None, "x", "zh-TW",
                           sig, threading.Event()).run()
    assert failed and "金鑰" in failed[0]


def t_explain_task_fallback():
    sig = workermod.TranslateSignals()
    done = []
    sig.done.connect(lambda rid, res: done.append(res))
    calls = []

    def fake_ask(eid, cfg, prompt, image, on_token, cancel):
        calls.append(eid)
        if eid == "gemini":
            raise engines.EngineError("額度用完", retryable=True)
        return "說明內容", "Claude · x"

    restore = _patch(explainmod, "ask", fake_ask)
    try:
        workermod._ExplainTask(2, cfgmod.load(), ["gemini", "claude"], "p", None, "DNA",
                               "zh-TW", sig, threading.Event()).run()
    finally:
        restore()
    assert calls == ["gemini", "claude"]
    assert done[0].text == "說明內容" and done[0].engine_id == "claude"
    assert "已自動改用" in done[0].note and done[0].source_text == "DNA"


class _ExplainApp(_OcrApp):
    def __init__(self):
        super().__init__()
        self._pending = {}
        self._explain_reqs = set()
        self._explain_ctx = None
        self.history = None
        self.translator = _Recorder()
        self.explained = []
        self.popup.mode = "explain"

    def _explain(self, text, image, engine_id, tgt, origin):
        self.explained.append((text, image, engine_id, tgt, origin))

    _on_translation_done = appmod.QTransApp._on_translation_done
    _on_translation_failed = appmod.QTransApp._on_translation_failed
    _on_popup_retranslate = appmod.QTransApp._on_popup_retranslate
    _finish_explain = appmod.QTransApp._finish_explain


def t_app_explain_result_skips_translation_logic():
    app = _ExplainApp()
    app._pending[5] = "popup"
    app._explain_reqs.add(5)
    res = engines.Result(text="說明", engine="Claude", source_text="中文內容",
                         target_lang="zh-TW")
    app._on_translation_done(5, res)
    assert ("show_result", (res,)) in app.popup.calls
    assert app.translated == [], "原文是中文也不可以被當成翻譯自動改譯英文"
    assert not app._explain_reqs


def t_app_explain_failure_title():
    app = _ExplainApp()
    app._pending[6] = "main"
    app._explain_reqs.add(6)
    titles = []
    app.main.show_error = lambda msg, title="": titles.append(title)
    app._on_translation_failed(6, "boom")
    assert titles == ["解釋失敗"]


def t_app_popup_engine_switch_reexplains():
    app = _ExplainApp()
    app._explain_ctx = {"text": "", "image": "IMG"}
    app._last_source = ""
    app._on_popup_retranslate("chatgpt", "en")
    assert app.explained == [("", "IMG", "chatgpt", "en", "popup")]


class _ModeApp(_ExplainApp):
    def __init__(self):
        super().__init__()
        self.ocr_started = []

    def _start_ocr(self, image, origin):
        self.ocr_started.append((image, origin))

    def _translate(self, text, engine_id, src, tgt, origin, is_retry=False):
        self.translated.append((text, engine_id, tgt, origin))

    _on_popup_mode_switch = appmod.QTransApp._on_popup_mode_switch
    _on_badge_explain = appmod.QTransApp._on_badge_explain


def t_app_popup_switch_to_explain_text():
    app = _ModeApp()
    app._last_source = "Hello world"
    app._on_popup_mode_switch("explain")
    assert app.explained == [("Hello world", None, "google_free", "zh-TW", "popup")]


def t_app_popup_switch_to_translate():
    app = _ModeApp()
    app._explain_ctx = {"text": "Bonjour", "image": None}
    app._on_popup_mode_switch("translate")
    assert app.translated == [("Bonjour", "google_free", "zh-TW", "popup")]
    # 圖片解釋切回翻譯：先辨識文字
    app = _ModeApp()
    app._last_source = ""
    app._explain_ctx = {"text": "", "image": "IMG"}
    app._on_popup_mode_switch("translate")
    assert app.ocr_started == [("IMG", "popup")] and not app.translated


def t_app_badge_explain():
    app = _ModeApp()
    app._badge_text = "量子糾纏"
    app._on_badge_explain()
    assert app.explained == [("量子糾纏", None, "", "zh-TW", "popup")]


def t_app_explain_hotkeys():
    import inspect
    src = inspect.getsource(appmod.QTransApp._start_hotkeys)
    assert '"explain"' in src and '"explain_snip"' in src
    app = _OcrApp()
    app._on_hotkey_action("explain_snip")
    assert app.snips == ["popup:explain"]
    hk = cfgmod.load()["hotkeys"]
    assert hotkeys.describe(hk["explain"]) == "Ctrl+Alt+E"
    assert hotkeys.describe(hk["explain_snip"]) == "Ctrl+Alt+W"
    combos = [hotkeys.describe(hk[k]) for k in ("popup", "main", "speak", "ocr",
                                                "explain", "explain_snip")]
    assert len(set(combos)) == len(combos), f"預設熱鍵重複：{combos}"


run([("Claude／ChatGPT：預設值與金鑰加密", t_new_engine_defaults),
     ("Claude／ChatGPT：舊設定補進備援順序", t_old_config_gets_new_engines_in_fallback),
     ("ChatGPT：串流請求格式", t_chatgpt_stream_payload),
     ("ChatGPT：不受相容端點網址影響", t_chatgpt_ignores_compatible_endpoint),
     ("Claude：串流參數（effort、拒答備援、不送 temperature）", t_claude_stream_params),
     ("Claude：標示實際完成的模型", t_claude_reports_fallback_model),
     ("Claude：拒答回報原因", t_claude_refusal),
     ("Claude：取消時關閉串流", t_claude_cancel_closes_stream),
     ("Claude：沒金鑰的提示", t_claude_no_key),
     ("Claude：SDK 錯誤對應", t_claude_error_mapping),
     ("圖片：auto 也會用 Claude／ChatGPT", t_ocr_chain_includes_claude_chatgpt),
     ("圖片：Claude 視覺請求格式", t_ocr_claude_image_block),
     ("解釋：提示詞變數", t_explain_prompt),
     ("解釋：引擎挑選順序", t_explain_chain),
     ("解釋：Gemini 圖片直接給模型看", t_explain_gemini_with_image),
     ("解釋：ChatGPT 圖片請求格式", t_explain_chatgpt_with_image),
     ("解釋：非 LLM 引擎拒絕", t_explain_rejects_non_llm),
     ("解釋：沒有金鑰時說明怎麼設定", t_explain_task_no_engine_message),
     ("解釋：失敗自動改用下一個 AI", t_explain_task_fallback),
     ("解釋：結果不走翻譯的自動改譯", t_app_explain_result_skips_translation_logic),
     ("解釋：失敗訊息標題", t_app_explain_failure_title),
     ("解釋：彈窗換引擎重新解釋", t_app_popup_engine_switch_reexplains),
     ("解釋：彈窗切到解釋", t_app_popup_switch_to_explain_text),
     ("解釋：彈窗切回翻譯（含圖片）", t_app_popup_switch_to_translate),
     ("解釋：選取小圖示的解釋按鈕", t_app_badge_explain),
     ("解釋：熱鍵註冊且不重複", t_app_explain_hotkeys)])


# ============================================================ Excel 誤觸發
# 使用者回報：在 Excel 裡操作時會莫名跳到資料末端。
# 原因是「按住 Ctrl 用滑鼠點選儲存格」—— Excel 最常用的複選方式 ——
# 全程不碰鍵盤，所以舊版的「期間有沒有按過其他鍵」判斷不到，
# 放開 Ctrl 就被算成一次輕點，兩輪就誤觸發翻譯並送出 Ctrl+C。

from qtrans.hotkeys import is_ctrl_tap, MAX_TAP_HOLD


def t_ctrl_tap_accepts_a_real_tap():
    assert is_ctrl_tap(0.08, False), "正常輕點（80 毫秒）必須算數"
    assert is_ctrl_tap(0.15, False), "稍慢的輕點也要算"


def t_ctrl_tap_rejects_held_ctrl():
    # Excel 複選：按住 Ctrl 點好幾下儲存格，一按就是好幾秒。
    assert not is_ctrl_tap(0.8, False), "按住 0.8 秒不是輕點"
    assert not is_ctrl_tap(3.0, False), "按住 3 秒更不是"


def t_ctrl_tap_rejects_other_input():
    # Ctrl+C、Ctrl+V，或按住 Ctrl 點滑鼠：期間有別的輸入就不算。
    assert not is_ctrl_tap(0.05, True), "期間有其他輸入就不算，再快也一樣"


def t_ctrl_tap_boundary_is_inclusive():
    assert is_ctrl_tap(MAX_TAP_HOLD, False), "剛好在門檻上要算數"
    assert not is_ctrl_tap(MAX_TAP_HOLD + 0.01, False), "超過一點就不算"


def t_ctrl_tap_threshold_is_adjustable():
    assert is_ctrl_tap(0.6, False, max_hold=1.0)
    assert not is_ctrl_tap(0.6, False, max_hold=0.3)


def t_mouse_activity_blocks_ctrl_tap():
    """滑鼠按鍵必須記進「其他輸入」，否則 Excel 複選又會誤判。"""
    import inspect
    from qtrans import hotkeys as hk

    src = inspect.getsource(hk)
    assert "_MOUSE_BUTTON_MESSAGES" in src, "沒有定義要監看的滑鼠按鍵訊息"
    proc = src.split("def _mouse_proc")[1].split("def ")[0]
    assert "_other_key_since_ctrl = True" in proc, \
        "_mouse_proc 沒有把滑鼠動作記成其他輸入"
    assert "_last_ctrl_tap = 0.0" in proc, \
        "_mouse_proc 應該同時作廢上一次累積的輕點"


def t_double_ctrl_also_installs_mouse_hook():
    """只開雙擊 Ctrl 時也要裝滑鼠監聽，否則看不到滑鼠點選。"""
    import inspect
    from qtrans import hotkeys as hk

    run_src = inspect.getsource(hk).split("def _run")[1].split("def ")[0]
    assert "self._watch_mouse or self._double_ctrl" in run_src, \
        "雙擊 Ctrl 啟用時沒有一併裝上滑鼠監聽"
    # 但失敗只該由選取即翻譯回報 —— 雙擊 Ctrl 少了它仍然可用。
    assert "and self._watch_mouse" in run_src, \
        "滑鼠監聽裝不上時，不該讓只用雙擊 Ctrl 的人看到錯誤"


run([("Excel：正常輕點算數", t_ctrl_tap_accepts_a_real_tap),
     ("Excel：按住 Ctrl 不算輕點", t_ctrl_tap_rejects_held_ctrl),
     ("Excel：期間有其他輸入不算", t_ctrl_tap_rejects_other_input),
     ("Excel：門檻邊界含等於", t_ctrl_tap_boundary_is_inclusive),
     ("Excel：門檻可調整", t_ctrl_tap_threshold_is_adjustable),
     ("Excel：滑鼠動作擋下輕點", t_mouse_activity_blocks_ctrl_tap),
     ("Excel：雙擊 Ctrl 也裝滑鼠監聽", t_double_ctrl_also_installs_mouse_hook)])


# ============================================================ 剪貼簿不可降級
# 使用者回報：複製貼上後格式不見了。
# 舊版用 pyperclip 備份還原剪貼簿，而 pyperclip 只看得見純文字 ——
# 所以「還原」實際上是把使用者複製的 RTF、HTML、Excel 儲存格全部抹掉，
# 只留下字。這是資料損毀，不是不方便。

from qtrans.capture import decode_clipboard_text


def t_clipboard_text_decodes_utf16():
    assert decode_clipboard_text("Hello\x00".encode("utf-16-le")) == "Hello"


def t_clipboard_text_handles_chinese():
    assert decode_clipboard_text("光合作用\x00".encode("utf-16-le")) == "光合作用"


def t_clipboard_text_stops_at_nul():
    # GlobalSize 回報的長度常常大於實際字串，後面是填充位元組。
    raw = "abc\x00".encode("utf-16-le") + b"\x00" * 16
    assert decode_clipboard_text(raw) == "abc", "NUL 之後的填充必須丟掉"


def t_clipboard_text_survives_garbage():
    for bad in (b"", b"\x01", b"\xff\xfe\xff", b"\x00"):
        decode_clipboard_text(bad)      # 不得拋例外


def t_capture_snapshots_every_format():
    """取字必須整組格式備份，不能只存純文字。"""
    import inspect
    from qtrans import capture as cap

    src = inspect.getsource(cap)
    assert "_clipboard_snapshot" in src and "_clipboard_restore" in src, \
        "沒有全格式快照機制"

    sel = src.split("def _get_selection_locked(")[1].split("\ndef ")[0]
    assert "_clipboard_snapshot()" in sel, "get_selection 沒有做全格式快照"
    assert "_clipboard_restore(snapshot)" in sel, \
        "get_selection 沒有用全格式還原"
    # 還原失敗時才降級成純文字，順序不能顛倒。
    put_back = sel.split("def _put_it_back")[1].split("\n\n")[0]
    assert put_back.index("_clipboard_restore") < put_back.index("_write_clipboard"), \
        "必須先試全格式還原，失敗才退回純文字"


def t_capture_skips_gdi_handle_formats():
    """點陣圖之類的 GDI handle 不是記憶體區塊，硬複製會拿到垃圾。"""
    import inspect
    from qtrans import capture as cap

    src = inspect.getsource(cap)
    assert "_HANDLE_FORMATS" in src, "沒有排除 GDI handle 類格式"
    for cf in ("2,", "3,", "9,", "14,"):      # BITMAP / METAFILEPICT / PALETTE / ENHMETAFILE
        assert cf in src.split("_HANDLE_FORMATS")[1].split("})")[0], \
            f"排除清單少了格式 {cf.rstrip(',')}"


def t_capture_has_a_size_budget():
    """剪貼簿裡可能有幾十 MB 的圖，不能無上限照搬。"""
    import inspect
    from qtrans import capture as cap

    src = inspect.getsource(cap)
    assert "_SNAPSHOT_BUDGET" in src, "全格式備份沒有設大小上限"
    snap = src.split("def _clipboard_snapshot")[1].split("\n    def ")[0]
    assert "_SNAPSHOT_BUDGET" in snap, "上限沒有真的用在快照迴圈裡"


def t_capture_does_not_free_handed_over_memory():
    """SetClipboardData 成功後所有權歸系統，再 free 會毀掉剪貼簿。"""
    import inspect
    from qtrans import capture as cap

    src = inspect.getsource(cap)
    restore = src.split("def _set_items")[1].split("\n    def ")[0]
    assert "_set_items(" in src.split("def _clipboard_restore")[1].split("\n    def ")[0], \
        "還原沒有走 _set_items"
    assert "if not _user32.SetClipboardData(fmt, buf):" in restore, \
        "沒有檢查 SetClipboardData 的結果"
    after = restore.split("if not _user32.SetClipboardData(fmt, buf):")[1]
    assert "GlobalFree" in after.split("\n")[1], \
        "只有在 SetClipboardData 失敗時才該 GlobalFree"


run([("剪貼簿：UTF-16 解碼", t_clipboard_text_decodes_utf16),
     ("剪貼簿：中文解碼", t_clipboard_text_handles_chinese),
     ("剪貼簿：NUL 之後的填充要丟掉", t_clipboard_text_stops_at_nul),
     ("剪貼簿：壞資料不拋例外", t_clipboard_text_survives_garbage),
     ("剪貼簿：整組格式一起備份", t_capture_snapshots_every_format),
     ("剪貼簿：跳過 GDI handle 格式", t_capture_skips_gdi_handle_formats),
     ("剪貼簿：備份有大小上限", t_capture_has_a_size_budget),
     ("剪貼簿：交出去的記憶體不再釋放", t_capture_does_not_free_handed_over_memory)])


# ---------------------------------------------------------------- 結果
print(f"\n通過 {len(PASS)} 項，失敗 {len(FAIL)} 項\n")
for name in PASS:
    print(f"  ✓ {name}")
if FAIL:
    print()
    for name, msg, tb in FAIL:
        print(f"  ✗ {name}\n      {msg}")
    print("\n" + "=" * 62)
    for name, msg, tb in FAIL:
        print(f"\n--- {name} ---\n{tb}")
sys.exit(1 if FAIL else 0)


# ---------------------------------------------------------------- 結果
print(f"\n通過 {len(PASS)} 項，失敗 {len(FAIL)} 項\n")
for name in PASS:
    print(f"  ✓ {name}")
if FAIL:
    print()
    for name, msg, tb in FAIL:
        print(f"  ✗ {name}\n      {msg}")
    print("\n" + "=" * 62)
    for name, msg, tb in FAIL:
        print(f"\n--- {name} ---\n{tb}")
sys.exit(1 if FAIL else 0)
