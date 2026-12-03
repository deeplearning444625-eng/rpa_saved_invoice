"""AI Powered Automation (Google Gemini): explain failed jobs, and read packing plans whose columns are in odd places.

Setup:   py setup_ai.py   (saves GEMINI_API_KEY in .env and tests it). Uses plain HTTPS - no extra package.
Get a free key at https://aistudio.google.com/apikey
Optional .env:  AI_MODEL (default gemini-3.5-flash) · AI_LANG=en|km · AI_SEND_SCREENSHOT=1|0
Only the last lines of a job log (+ the error screenshot) or the first rows of the Excel sheet are sent.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
try:
    from dotenv import load_dotenv
    load_dotenv(ROOT.parent / ".env")  # shared .env of the Streamlit app (never overrides real environment variables)
    load_dotenv(ROOT / ".env")
except Exception:  # noqa: BLE001
    pass

DEFAULT_MODEL = "gemini-3.5-flash"
FALLBACK_MODEL = "gemini-2.5-flash"  # used once if the main model name is not found (HTTP 404)
BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

LANGS = {"en": "English", "km": "Khmer (ភាសាខ្មែរ)"}
KEYS = {"inv": "invoice number", "po": "PO number", "qty": "ordered quantity", "nw": "net weight kgs",
        "gw": "gross weight kgs", "size": "carton size (L x W x H)", "cw": "carton weight", "ctn": "carton number",
        "cust": "Gps Customer Number (customer code)", "country": "country"}


def status() -> tuple[bool, str]:
    """(ready, why-not). Only an API key is needed - no extra Python package (works on any Python version)."""
    if not os.getenv("GEMINI_API_KEY", "").strip():
        return False, "AI is not set up - run  py setup_ai.py  once, then restart the dashboard"
    return True, ""


def _post(model: str, payload: dict) -> dict:
    """One generateContent call to the Gemini API over plain HTTPS. Retries a busy/rate-limited answer twice."""
    import urllib.error
    import urllib.parse
    import urllib.request
    base = os.getenv("GEMINI_BASE_URL", BASE_URL).rstrip("/")
    url = f"{base}/models/{urllib.parse.quote(model, safe='')}:generateContent"
    body = json.dumps(payload).encode("utf-8")
    headers = {"content-type": "application/json", "x-goog-api-key": os.getenv("GEMINI_API_KEY", "").strip()}
    for attempt in range(3):
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(3 * (attempt + 1))  # free tier: per-minute limit or model busy -> wait and try again
                continue
            try:
                msg = json.loads(e.read())["error"]["message"]
            except Exception:  # noqa: BLE001
                msg = str(e.reason)
            raise RuntimeError(f"HTTP {e.code}: {msg}") from None
    raise RuntimeError("HTTP error: no answer after retries")


def _ask(system: str, content, max_tokens: int = 700, json_mode: bool = False) -> str:
    """Ask Gemini. `content` = text, or a list of Gemini parts ({'text':..} / {'inline_data':{..}})."""
    parts = [{"text": content}] if isinstance(content, str) else content
    gen_cfg: dict = {
        # Gemini 'thinking' tokens count against this limit, so leave head-room; the prompts already cap the answer length
        "maxOutputTokens": max_tokens + 2048,
    }
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"
    payload = {"system_instruction": {"parts": [{"text": system}]},
               "contents": [{"role": "user", "parts": parts}],
               "generationConfig": gen_cfg}
    model = os.getenv("AI_MODEL", "").strip() or DEFAULT_MODEL
    try:
        data = _post(model, payload)
    except RuntimeError as e:
        if str(e).startswith("HTTP 404") and model != FALLBACK_MODEL:
            data = _post(FALLBACK_MODEL, payload)
        else:
            raise
    cands = data.get("candidates") or []
    if not cands:
        why = (data.get("promptFeedback") or {}).get("blockReason", "no answer returned")
        raise RuntimeError(f"Gemini gave no answer ({why})")
    out = "".join(p.get("text", "") for p in (cands[0].get("content") or {}).get("parts") or []
                  if not p.get("thought")).strip()
    if not out:
        raise RuntimeError(f"Gemini gave an empty answer (finish reason: {cands[0].get('finishReason', '?')})")
    return out


def explain_failure(log_tail: str, screenshot: Path | None, lang: str = "en") -> str:
    system = (
        "You support an RPA bot (Python + Playwright) that creates packing plans in Infor Nexus. "
        "You get the end of one failed job's log and maybe a screenshot taken at the failure. Explain for the "
        "operator, in plain words: 1) what failed, 2) the most likely cause, 3) one to three concrete things to do. "
        "Max 120 words, no headings, no markdown. Only use what the log or screenshot shows - if it is not enough "
        "to be sure, say what is missing. Answer in " + LANGS.get(lang, "English") + ".")
    content: list[dict] = []
    if screenshot and screenshot.is_file() and screenshot.stat().st_size < 4_500_000 \
            and os.getenv("AI_SEND_SCREENSHOT", "1") != "0":
        content.append({"inline_data": {"mime_type": "image/png",
                                        "data": base64.b64encode(screenshot.read_bytes()).decode()}})
    content.append({"text": "Job log (end):\n" + log_tail[-9000:]})
    return _ask(system, content)


def _sheet_text(raw: bytes) -> tuple[str, list[str]]:
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter
    wb = load_workbook(BytesIO(raw), data_only=True, read_only=True)
    out, names = [], []
    for ws in wb.worksheets[:3]:
        names.append(ws.title)
        out.append(f"### Sheet '{ws.title}'")
        for r, row in enumerate(ws.iter_rows(min_row=1, max_row=25, max_col=60, values_only=True), 1):
            cells = [f"{get_column_letter(c)}={str(v).strip()[:40]}" for c, v in enumerate(row, 1)
                     if v is not None and str(v).strip()]
            if cells:
                out.append(f"row {r}: " + " | ".join(cells))
    return "\n".join(out)[:14000], names


def map_columns(raw: bytes) -> dict | None:
    """Ask the AI where the header row and the columns are. -> {'sheet','header_row','columns':{key: 'H'}} or None."""
    text, names = _sheet_text(raw)
    system = (
        "You read a buyer's packing plan spreadsheet (first rows given as 'row N: COLUMN=value'). Find the sheet, "
        "the header row number and the column letter for each field. Fields: "
        + "; ".join(f"{k} = {v}" for k, v in KEYS.items())
        + ". Leave a field out if the sheet has no such column. Reply with JSON only, e.g. "
          '{"sheet":"Sheet1","header_row":6,"columns":{"po":"H","nw":"AU","size":"AW"}}')
    reply = _ask(system, text, max_tokens=500, json_mode=True)
    m = re.search(r"\{.*\}", reply, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
        cols = {k: str(v).upper() for k, v in d["columns"].items() if k in KEYS and re.fullmatch(r"[A-Za-z]{1,3}", str(v))}
        out = {"sheet": d["sheet"], "header_row": int(d["header_row"]), "columns": cols}
    except Exception:  # noqa: BLE001
        return None
    if out["sheet"] not in names or not 1 <= out["header_row"] <= 200 or "po" not in cols or not ("size" in cols or "nw" in cols):
        return None
    return out
