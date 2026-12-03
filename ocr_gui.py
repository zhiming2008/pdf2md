#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pdf2md GUI —— 通过 ModelBest 开放平台 API 把 PDF 逐页转成 Markdown。

依赖：pymupdf、pillow、requests（tkinter 随 Python 一起装）
用法：python ocr_gui.py
"""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import sys
import threading
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

# ---------------------------------------------------------------------------
# 依赖检查
# ---------------------------------------------------------------------------

_MISSING: list[str] = []
try:
    import pymupdf
except ImportError:  # pragma: no cover
    _MISSING.append("pymupdf")
try:
    from PIL import Image
except ImportError:  # pragma: no cover
    _MISSING.append("pillow")
try:
    import requests
except ImportError:  # pragma: no cover
    _MISSING.append("requests")
try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # pragma: no cover
    tk = None  # type: ignore

PIP_HINT = "pip install -i https://pypi.tuna.tsinghua.edu.cn/simple " + " ".join(_MISSING)

# ---------------------------------------------------------------------------
# 常量与配置
# ---------------------------------------------------------------------------

APP_TITLE = "PDF → Markdown"
APP_SUB = "MiniCPM-OCR"

DEFAULT_BASE = "https://api.modelbest.cn/v1"
DEFAULT_MODEL = "MiniCPM-OCR-1.0"
DEFAULT_PROMPT = (
    "OCR this page. Transcribe every character you see verbatim, preserving the "
    "original layout and reading order. Never answer, solve, or explain any "
    "problem. Output all mathematical formulas in LaTeX format."
)
DEFAULT_MAX_PIXELS = 1_500_000

# 两种调用方式在界面上的名字，和内部 mode 值对应
MODE_PARSE_LABEL = "文档解析"
MODE_CHAT_LABEL = "对话"
MODE_LABELS = {MODE_PARSE_LABEL: "parse", MODE_CHAT_LABEL: "chat"}
MODE_HINTS = {
    "parse": "服务端做版面分析，不支持自定义提示词",
    "chat": "可自定义提示词，返回内容需清洗",
}

CONFIG_DIR = Path(os.environ.get("APPDATA") or Path.home()) / "pdf2md-gui"
CONFIG_FILE = CONFIG_DIR / "config.json"

# 界面配色
BG = "#f4f5f7"
CARD = "#ffffff"
FG = "#1f2329"
MUTED = "#6b7280"
LINE = "#d8dde4"
ACCENT = "#2563eb"
ACCENT_HOVER = "#1d4ed8"
OK_FG = "#15803d"
WARN_FG = "#b45309"
ERR_FG = "#b91c1c"
MONO = ("Consolas", 9)
UI_FONT = ("Microsoft YaHei UI", 9)
UI_FONT_B = ("Microsoft YaHei UI", 9, "bold")


def load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def save_config(cfg: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 文本清洗（与命令行版 pdf2md.py 同源）
# ---------------------------------------------------------------------------

_RE_SEP = re.compile(r"^\s*-{3,}\s*$")
_RE_FENCE = re.compile(r"^\s*```[\w+-]*\s*$")
_RE_CHATTER = re.compile(
    r"^(of course|certainly|sure|here('s| is)|below is|i'll|i will)\b"
    r"|^(好的|以下是|下面是|我将|为您)|transcri",
    re.I,
)
_RE_TEXTTAG = re.compile(
    r"\\(?:text|textrm|textnormal|textbf|textit|operatorname|mathrm|mathbf|mathsf|mathtt)"
    r"\s*\{([^{}]*)\}"
)
_RE_STRONGMATH = re.compile(
    r"\\(?:frac|dfrac|tfrac|sqrt|sum|prod|int|iint|oint|lim|begin|end|left|right"
    r"|matrix|pmatrix|bmatrix|vmatrix|cases|binom|overline|underline|vec|hat|bar"
    r"|partial|nabla|infty|alpha|beta|gamma|delta|epsilon|theta|lambda|mu|pi"
    r"|sigma|phi|omega|Omega|times|cdot|div|pm|leq|geq|neq|approx)\b"
)
_RE_BLOCKMATH = re.compile(r"\\\[(.*?)\\\]|\$\$(.*?)\$\$", re.S)
_RE_JUNK_HEAD = re.compile(r"^\s*(?:Nolimit|No limit|n/a)\s*$\n?", re.I | re.M)
_RE_OTSL_BLOCK = re.compile(r"<otsl>(.*?)</otsl>", re.S)
_RE_OTSL_TAG = re.compile(r"<(?P<tag>fcel|ecel|lcel|ucel|ched|rhed|nl)\s*/?>")


def _unwrap_block(inner: str) -> str | None:
    """若「公式块」里主要装的是 \text{正文}，返回展开后的纯文本。"""
    if _RE_STRONGMATH.search(inner):
        return None

    texted = sum(len(x) for x in _RE_TEXTTAG.findall(inner))
    shell = _RE_TEXTTAG.sub("", inner)
    shell = re.sub(r"\\[\[\]]", "", shell)
    visible_shell = len(re.sub(r"\s", "", shell))
    if texted == 0 or texted / max(1, texted + visible_shell) < 0.5:
        return None

    out = _RE_TEXTTAG.sub(r"\1", inner)
    out = re.sub(r"\\\[|\\\]", "\n", out)
    # 脱壳后残留的裸变量（u_{11}、U_{D}）补回行内公式标记
    out = re.sub(
        r"(?<![\w$\\)])([A-Za-z])([_^]\{[^{}]*\})+(?![\w$])",
        lambda m: "$" + m.group(0) + "$",
        out,
    )
    out = re.sub(r"\n{2,}", "\n", out)
    return out.strip()


def _unwrap_pseudomath(text: str) -> str:
    """把整段被包成公式的正文还原成普通文本。"""

    def repl(m: re.Match) -> str:
        inner = m.group(1) if m.group(1) is not None else (m.group(2) or "")
        fixed = _unwrap_block(inner)
        if fixed is None:
            return m.group(0)
        return "\n" + fixed + "\n"

    return _RE_BLOCKMATH.sub(repl, text)


def _strip_outer_fence(lines: list[str]) -> list[str]:
    idx = [i for i, ln in enumerate(lines) if ln.strip()]
    if len(idx) >= 2 and _RE_FENCE.match(lines[idx[0]]) and _RE_FENCE.match(lines[idx[-1]]):
        return lines[idx[0] + 1: idx[-1]]
    return lines


def _strip_preamble(lines: list[str]) -> list[str]:
    idx = [i for i, ln in enumerate(lines) if ln.strip()]
    if not idx:
        return lines
    start = idx[0]
    end = start
    while end + 1 < len(lines) and lines[end + 1].strip() and not _RE_SEP.match(lines[end + 1]):
        end += 1
    para = "\n".join(lines[start: end + 1]).strip()
    nxt_is_sep = end + 1 < len(lines) and _RE_SEP.match(lines[end + 1])
    if _RE_CHATTER.search(para) and len(para) <= 400:
        cut = end + 1
        if nxt_is_sep:
            cut += 1
        while cut < len(lines) and not lines[cut].strip():
            cut += 1
        return lines[cut:]
    return lines


def _strip_edge_separators(lines: list[str]) -> list[str]:
    out = list(lines)
    while out and (not out[0].strip() or _RE_SEP.match(out[0])):
        out.pop(0)
    while out and (not out[-1].strip() or _RE_SEP.match(out[-1])):
        out.pop()
    return out


def _normalize_math(text: str) -> str:
    text = re.sub(r"\\\((.+?)\\\)", lambda m: "$" + m.group(1).strip() + "$", text, flags=re.S)
    text = re.sub(
        r"\\\[(.+?)\\\]",
        lambda m: "\n$$\n" + m.group(1).strip() + "\n$$\n",
        text,
        flags=re.S,
    )
    return text


def _unwrap_otsl(text: str) -> str:
    """把 OTSL 表格标记还原成普通文本行。"""
    if "<otsl>" not in text:
        return text

    def conv(m: re.Match) -> str:
        body = m.group(1)
        rows: list[list[str]] = []
        cur: list[str] = []
        pos = 0
        tail = ""
        for tag in _RE_OTSL_TAG.finditer(body):
            chunk = body[pos: tag.start()].strip()
            pos = tag.end()
            if tag.group("tag") == "nl":
                if chunk:
                    cur.append(chunk)
                if any(c.strip() for c in cur):
                    rows.append(cur)
                cur = []
                continue
            if chunk:
                cur.append(chunk)
        tail = body[pos:].strip()
        if tail:
            cur.append(tail)
        if any(c.strip() for c in cur):
            rows.append(cur)

        lines = []
        for r in rows:
            cells = [c for c in r if c.strip()]
            if not cells:
                continue
            lines.append(cells[0] if len(cells) == 1 else " | ".join(cells))
        return "\n\n".join(lines)

    return _RE_OTSL_BLOCK.sub(conv, text)


def clean_output(raw: str, aggressive: bool = True) -> str:
    """清洗模型输出。

    aggressive=True 用于对话模式：模型会加寒暄、围栏，还可能把整段正文包成伪公式。
    aggressive=False 用于文档解析端点：返回的已经是排好版的 Markdown，
    只做去围栏、去 think 残留这类无风险的整理。
    """
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[<\[]\s*\\?/?\s*(?:t)?hink\b\s*[>\]]?", "", text, flags=re.I)
    text = re.sub(r"</?\|?im_(?:start|end)\|?>", "", text)
    text = re.sub(r"^\s*\\?/?\s*think\s*$\n?", "", text, flags=re.I | re.M)
    text = re.sub(r"(?m)^[ \t]*[<>\]\[]+[ \t]*$\n?", "", text)
    text = _RE_JUNK_HEAD.sub("", text)
    text = text.strip("\n")
    if not text.strip():
        return ""
    if aggressive:
        text = _unwrap_pseudomath(text)
        text = _unwrap_otsl(text)
    lines = text.split("\n")
    lines = _strip_outer_fence(lines)
    if aggressive:
        lines = _strip_preamble(lines)
    lines = _strip_edge_separators(lines)
    out = "\n".join(lines)
    out = _normalize_math(out)
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    if aggressive:
        out = re.sub(r"([\u4e00-\u9fff])\s+([，。、；：？！）》」』])", r"\1\2", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


# ---------------------------------------------------------------------------
# PDF 取图
# ---------------------------------------------------------------------------

def looks_blank(pix) -> bool:
    """抽样统计暗像素，判断是否空白页。"""
    samples = pix.samples
    if not samples:
        return True
    step = max(3, (len(samples) // 120_000) * 3)
    total = dark = 0
    for i in range(0, len(samples) - 2, step):
        total += 1
        if samples[i] < 200:
            dark += 1
    return total > 0 and dark / total < 0.0008


def _pil_resize(img, w: int, h: int):
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", None)
    if resample is None:  # 老版本 Pillow
        resample = Image.LANCZOS  # type: ignore[attr-defined]
    return img.resize((w, h), resample)


def _pil_rotate(img, deg: int):
    """按 PDF 的 /Rotate（顺时针）方向转正。"""
    k = (-(deg // 90)) % 4
    if k == 1:
        return img.transpose(Image.Transpose.ROTATE_90)
    if k == 2:
        return img.transpose(Image.Transpose.ROTATE_180)
    if k == 3:
        return img.transpose(Image.Transpose.ROTATE_270)
    return img


def grab_page(doc, page_no: int, max_pixels: float, use_original: bool = True):
    """取一页 PNG，按像素预算控制尺寸。

    返回 (png_bytes, width, height, 来源说明, 是否空白)。
    """
    page = doc[page_no - 1]
    area_pt = max(1.0, page.rect.width * page.rect.height)
    budget_dpi = ((max_pixels * 72.0 * 72.0) / area_pt) ** 0.5
    eff_dpi = max(45, int(min(300, budget_dpi)))

    if use_original:
        try:
            infos = page.get_image_info(xrefs=True)
            big = [
                i for i in infos
                if i.get("xref") and abs(pymupdf.Rect(i["bbox"])) > abs(page.rect) * 0.92
            ]
            if len(big) == 1:
                src_pix = pymupdf.Pixmap(doc, big[0]["xref"])
                if src_pix.n > 4:
                    src_pix = pymupdf.Pixmap(pymupdf.csRGB, src_pix)
                mode = {1: "L", 3: "RGB", 4: "RGBA"}.get(src_pix.n)
                if mode:
                    img = Image.frombytes(mode, (src_pix.width, src_pix.height), src_pix.samples)
                    rot = (page.rotation or 0) % 360
                    note = f"原图 {src_pix.width}x{src_pix.height}"
                    if rot:
                        img = _pil_rotate(img, rot)
                        note += f" 转正{rot}°"
                    w, h = img.size
                    if w * h > max_pixels:
                        ratio = (max_pixels / (w * h)) ** 0.5
                        w, h = max(1, int(w * ratio)), max(1, int(h * ratio))
                        img = _pil_resize(img, w, h)
                        note += f" →{w}x{h}"
                    buf = _png_bytes(img)
                    return buf, w, h, note, _img_blank(img)
        except Exception:  # noqa: BLE001
            pass  # 抽原图失败就退回渲染

    pix = page.get_pixmap(dpi=eff_dpi)
    return pix.tobytes("png"), pix.width, pix.height, f"渲染 {eff_dpi}dpi", looks_blank(pix)


def _png_bytes(img) -> bytes:
    from io import BytesIO

    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _img_blank(img) -> bool:
    """对 PIL 图像做与 looks_blank 等价的抽样。"""
    try:
        small = img.convert("L")
        w, h = small.size
        if w * h > 400_000:
            ratio = (400_000 / (w * h)) ** 0.5
            small = _pil_resize(small, max(1, int(w * ratio)), max(1, int(h * ratio)))
        data = small.tobytes()
    except Exception:  # noqa: BLE001
        return False
    if not data:
        return True
    step = max(3, (len(data) // 60_000) * 3)
    total = dark = 0
    for i in range(0, len(data) - 2, step):
        total += 1
        if data[i] < 200:
            dark += 1
    return total > 0 and dark / total < 0.0008


def parse_pages(spec: str, total: int) -> list[int]:
    """解析页码范围：1-3,5,8- 。空串表示全部。"""
    spec = (spec or "").strip()
    if not spec:
        return list(range(1, total + 1))
    # 连字符两侧的空格先吃掉，否则 "2 - 3" 会被拆成 "2"、"-"、"3"
    spec = re.sub(r"\s*([-~])\s*", r"\1", spec)
    out: set[int] = set()
    for part in re.split(r"[,，;；\s]+", spec):
        if not part:
            continue
        m = re.fullmatch(r"(\d*)[-~](\d*)", part)
        if m:
            if not m.group(1) and not m.group(2):
                continue
            a = int(m.group(1)) if m.group(1) else 1
            b = int(m.group(2)) if m.group(2) else total
            if a > b:
                a, b = b, a
            out.update(range(max(1, a), min(total, b) + 1))
        elif part.isdigit():
            n = int(part)
            if 1 <= n <= total:
                out.add(n)
    return sorted(out)


# ---------------------------------------------------------------------------
# API 客户端
# ---------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, msg: str, status: int | None = None, retriable: bool = False):
        super().__init__(msg)
        self.status = status
        self.retriable = retriable


def _err_message(resp) -> str:
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return (resp.text or "").strip()[:300] or f"HTTP {resp.status_code}"
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        return str(err.get("message") or err.get("code") or err)[:300]
    if isinstance(err, str):
        return err[:300]
    if isinstance(data, dict):
        for k in ("message", "msg", "detail"):
            if data.get(k):
                return str(data[k])[:300]
    return f"HTTP {resp.status_code}"


def _extract_text(data: dict) -> tuple[str, str]:
    """返回 (正文, 结束原因)。"""
    choices = data.get("choices") or []
    if not choices:
        return "", ""
    ch = choices[0] or {}
    msg = ch.get("message") or {}
    content = msg.get("content")
    text = ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                if c.get("type") in ("text", "output_text") and c.get("text"):
                    parts.append(str(c["text"]))
                elif c.get("content"):
                    parts.append(str(c["content"]))
        text = "".join(parts)
    return text, str(ch.get("finish_reason") or "")


class ModelBestClient:
    """ModelBest 开放平台客户端。

    两种调用方式：
      - parse：POST /document-parse，官方文档解析端点，服务端做版面分析。
               不接受自定义提示词，参数只有 model / upright / recognize_seal。
      - chat ：POST /chat/completions，OpenAI 兼容，可以传自定义提示词。
    """

    def __init__(self, base_url: str, api_key: str, model: str,
                 mode: str = "parse", temperature: float = 0.0,
                 timeout: float = 300.0):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.mode = mode
        self.temperature = temperature
        self.timeout = (10.0, timeout)
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "pdf2md-gui/1.0",
        })

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:  # noqa: BLE001
            pass

    def list_models(self) -> list[str]:
        try:
            r = self.session.get(f"{self.base_url}/models", timeout=(10, 30))
        except requests.RequestException as exc:
            raise ApiError(f"网络错误：{exc}", retriable=True) from exc
        if r.status_code == 401:
            raise ApiError("API Key 无效", status=401)
        if r.status_code != 200:
            raise ApiError(_err_message(r), status=r.status_code)
        try:
            data = r.json()
        except ValueError as exc:
            raise ApiError("响应不是合法 JSON") from exc
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        return [str(i.get("id")) for i in items if isinstance(i, dict) and i.get("id")]

    # -- 底层请求 ------------------------------------------------------

    def _post(self, path: str, payload: dict) -> dict:
        try:
            r = self.session.post(f"{self.base_url}{path}", json=payload, timeout=self.timeout)
        except requests.Timeout as exc:
            raise ApiError(f"请求超时（>{self.timeout[1]:.0f}s）", retriable=True) from exc
        except requests.RequestException as exc:
            raise ApiError(f"网络错误：{exc}", retriable=True) from exc

        if r.status_code == 401:
            raise ApiError("API Key 无效", status=401)
        if r.status_code == 403:
            raise ApiError("无权调用该模型", status=403)
        if r.status_code == 404:
            raise ApiError(f"接口不存在（{path}）或模型不可用", status=404)
        if r.status_code == 413:
            raise ApiError("请求体过大，请调低像素上限", status=413)
        if r.status_code == 402:
            raise ApiError("账户额度不足", status=402)
        if r.status_code != 200:
            raise ApiError(
                _err_message(r),
                status=r.status_code,
                retriable=r.status_code in (408, 409, 429, 500, 502, 503, 504),
            )
        try:
            return r.json()
        except ValueError as exc:
            raise ApiError("响应不是合法 JSON", retriable=True) from exc

    # -- 两种模式 ------------------------------------------------------

    def ocr(self, png: bytes, prompt: str) -> tuple[str, dict]:
        data_url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        if self.mode == "chat":
            return self._chat(data_url, prompt)
        return self._parse(data_url)

    def _parse(self, data_url: str) -> tuple[str, dict]:
        payload = {
            "model": self.model,
            "image": data_url,
            "upright": True,
            "recognize_seal": True,
        }
        data = self._post("/document-parse", payload)
        text, _ = _extract_text(data)
        ocr = data.get("ocr") or {}
        blocks = ocr.get("blocks") or []
        failed = [b for b in blocks if isinstance(b, dict) and b.get("status") == "failed"]
        rot = ocr.get("rotation") or {}
        meta = {
            "blocks": len(blocks),
            "failed_blocks": len(failed),
            "rotated": bool(rot.get("applied")),
            "usage": {},
        }
        return text, meta

    def _chat(self, data_url: str, prompt: str) -> tuple[str, dict]:
        # 官方部署文档的示例里图片在文字之前，这里保持同样顺序
        payload = {
            "model": self.model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_url}},
                    {"type": "text", "text": prompt},
                ],
            }],
            "temperature": self.temperature,
            "stream": False,
        }
        data = self._post("/chat/completions", payload)
        text, finish = _extract_text(data)
        return text, {"finish": finish, "usage": data.get("usage") or {}}


# ---------------------------------------------------------------------------
# 任务
# ---------------------------------------------------------------------------

@dataclass
class JobConfig:
    api_key: str
    base_url: str
    model: str
    prompt: str
    pdf: Path
    out_md: Path
    mode: str = "parse"
    pages: str = ""
    max_pixels: int = DEFAULT_MAX_PIXELS
    jobs: int = 3
    use_original: bool = True
    skip_blank: bool = True
    resume: bool = True
    do_clean: bool = True
    temperature: float = 0.0
    timeout: float = 300.0


def parts_dir_for(out_md: Path) -> Path:
    return out_md.parent / f".{out_md.stem}.parts"


def read_part(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return None


def write_part(path: Path, text: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001
        pass


def fmt_dur(sec: float) -> str:
    sec = int(max(0, sec))
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}分{s:02d}秒"
    h, m = divmod(m, 60)
    return f"{h}小时{m:02d}分"


class OcrJob:
    """一次完整的转换任务，跑在独立线程里，通过 emit 汇报进度。"""

    def __init__(self, cfg: JobConfig, emit):
        self.cfg = cfg
        self.emit = emit
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.total = 0
        self.done = 0
        self.results: dict[int, str] = {}
        self.failed: list[tuple[int, str]] = []
        self.t0 = 0.0
        self.total_chars = 0

    # -- 内部 ----------------------------------------------------------

    def _emit(self, **kw) -> None:
        self.emit(kw)

    def _finish_page(self, page: int, text: str | None, *, seconds: float = 0.0,
                     error: str | None = None, blank: bool = False,
                     note: str = "", parts: Path | None = None) -> None:
        with self.lock:
            self.done += 1
            n = self.done
        if error:
            self.failed.append((page, error))
            self._emit(kind="page", page=page, ok=False, chars=0, seconds=seconds,
                       blank=False, error=error, note=note, done=n, total=self.total)
            return
        body = text or ""
        self.results[page] = body
        self.total_chars += len(body)
        if parts is not None:
            write_part(parts / f"page-{page:04d}.md", body)
        self._emit(kind="page", page=page, ok=True, chars=len(body), seconds=seconds,
                   blank=blank, error=None, note=note, done=n, total=self.total)

    def _ocr_one(self, client: ModelBestClient, page: int, png: bytes, prompt: str,
                 retries: int = 3) -> tuple[str, float, str]:
        """调一次 API，带限流/网络重试，返回 (文本, 耗时, 备注)。"""
        delay = 2.0
        last: ApiError | None = None
        for attempt in range(retries):
            if self.stop.is_set():
                raise ApiError("已停止", retriable=False)
            t = time.time()
            try:
                raw, meta = client.ocr(png, prompt)
                dt = time.time() - t
                note = ""
                if meta.get("finish") == "length":
                    note = "输出被截断"
                elif meta.get("failed_blocks"):
                    note = f"{meta['failed_blocks']} 个区域识别失败"
                return raw, dt, note
            except ApiError as exc:
                last = exc
                if not exc.retriable or attempt == retries - 1:
                    raise
                self._emit(kind="retry", page=page, attempt=attempt + 1,
                           msg=str(exc), wait=delay)
                if self.stop.wait(delay):
                    raise ApiError("已停止") from exc
                delay *= 2
        raise last or ApiError("未知错误")

    # -- 主流程 --------------------------------------------------------

    def run(self) -> None:
        cfg = self.cfg
        try:
            doc = pymupdf.open(str(cfg.pdf))
        except Exception as exc:  # noqa: BLE001
            self._emit(kind="fatal", msg=f"无法打开 PDF：{exc}")
            return

        try:
            if doc.page_count == 0:
                self._emit(kind="fatal", msg="PDF 没有页面")
                return
            pages = parse_pages(cfg.pages, doc.page_count)
            if not pages:
                self._emit(kind="fatal", msg="页码范围为空或超出范围")
                return

            self.total = len(pages)
            self.t0 = time.time()
            parts = parts_dir_for(cfg.out_md)
            parts.mkdir(parents=True, exist_ok=True)

            todo: list[int] = []
            for p in pages:
                cached = read_part(parts / f"page-{p:04d}.md") if cfg.resume else None
                if cached is not None:
                    self.results[p] = cached
                    self.total_chars += len(cached)
                else:
                    todo.append(p)
            self.done = len(pages) - len(todo)

            self._emit(kind="start", total=len(pages), todo=len(todo),
                       cached=len(pages) - len(todo), pdf_pages=doc.page_count)

            if not todo:
                self._emit(kind="done", out=str(cfg.out_md), pages=len(pages),
                           chars=self.total_chars, seconds=time.time() - self.t0,
                           failed=[], all_cached=True)
                return

            client = ModelBestClient(cfg.base_url, cfg.api_key, cfg.model,
                                     mode=cfg.mode, temperature=cfg.temperature,
                                     timeout=cfg.timeout)
            try:
                self._run_pages(doc, pages, todo, parts, client)
            finally:
                client.close()

            if self.stop.is_set():
                # 中断时也落盘，方便直接看已完成的部分；一页都没有就别覆盖旧文件
                if self.results:
                    self._write_md(pages)
                self._emit(kind="stopped", done=len(self.results), total=len(pages),
                           seconds=time.time() - self.t0, failed=self.failed)
                return

            out = self._write_md(pages)
            self._emit(kind="done", out=str(out), pages=len(pages),
                       chars=self.total_chars, seconds=time.time() - self.t0,
                       failed=self.failed, all_cached=False)
        except Exception as exc:  # noqa: BLE001
            self._emit(kind="fatal", msg=f"{exc}\n{traceback.format_exc(limit=3)}")
        finally:
            doc.close()

    def _run_pages(self, doc, pages: list[int], todo: list[int],
                   parts: Path, client: ModelBestClient) -> None:
        cfg = self.cfg
        inflight: dict = {}
        it = iter(todo)
        workers = max(1, min(8, cfg.jobs))

        def submit_next() -> bool:
            while not self.stop.is_set():
                try:
                    p = next(it)
                except StopIteration:
                    return False
                t_render = time.time()
                try:
                    png, w, h, note, blank = grab_page(
                        doc, p, cfg.max_pixels, cfg.use_original
                    )
                except Exception as exc:  # noqa: BLE001
                    self._finish_page(p, None, error=f"取页失败：{exc}", parts=parts)
                    continue
                if blank and cfg.skip_blank:
                    self._finish_page(p, "", blank=True, note="空白页",
                                      seconds=time.time() - t_render, parts=parts)
                    continue
                fut = pool.submit(self._ocr_one, client, p, png, cfg.prompt)  # type: ignore[name-defined]
                inflight[fut] = (p, note, w, h)
                return True
            return False

        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            while len(inflight) < workers * 2 and submit_next():
                pass
            while inflight:
                if self.stop.is_set():
                    for f in inflight:
                        f.cancel()
                    break
                finished, _ = wait(list(inflight), timeout=0.25,
                                   return_when=FIRST_COMPLETED)
                for fut in finished:
                    p, note, w, h = inflight.pop(fut)
                    if fut.cancelled():
                        continue
                    try:
                        raw, dt, wnote = fut.result()
                        text = (clean_output(raw, aggressive=(cfg.mode == "chat"))
                                if cfg.do_clean else raw.strip())
                        if not text.strip():
                            self._finish_page(p, None, seconds=dt,
                                              error="模型未返回内容", parts=parts)
                            continue
                        bits = []
                        if wnote:
                            bits.append(wnote)
                        self._finish_page(p, text, seconds=dt,
                                          note=(" ".join(bits)).strip(), parts=parts)
                    except ApiError as exc:
                        self._finish_page(p, None, error=str(exc), parts=parts)
                    except Exception as exc:  # noqa: BLE001
                        self._finish_page(p, None, error=f"内部错误：{exc}", parts=parts)
                while len(inflight) < workers * 2 and submit_next():
                    pass
        finally:
            # 停止时不等在途请求，立刻交回控制权；后台线程会自然结束
            pool.shutdown(wait=not self.stop.is_set(), cancel_futures=True)

    def _write_md(self, pages: list[int]) -> Path:
        cfg = self.cfg
        if len(self.results) == len(pages) and pages:
            page_field = f"{pages[0]}-{pages[-1]}"
        else:
            page_field = f"{len(self.results)}/{len(pages)} 页"
        head = [
            "---",
            f'title: "{cfg.pdf.stem}"',
            f"model: {cfg.model}",
            f"pages: {page_field}",
            f"created: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "---",
            "",
            f"> 由 {cfg.model} 识别，共 {len(self.results)} 页。",
            "",
        ]
        body: list[str] = []
        for p in pages:
            if p not in self.results:
                continue
            content = (self.results[p] or "").strip()
            body.append(f"<!-- page {p} -->")
            body.append("")
            body.append(content if content else "> *（本页无可识别内容）*")
            body.append("")
        text = "\n".join(head + body).rstrip() + "\n"
        cfg.out_md.parent.mkdir(parents=True, exist_ok=True)
        cfg.out_md.write_text(text, encoding="utf-8")
        return cfg.out_md


# ---------------------------------------------------------------------------
# 界面
# ---------------------------------------------------------------------------

class Card(tk.Frame):
    """白底卡片容器。"""

    def __init__(self, master, **kw):
        super().__init__(master, bg=CARD, highlightbackground=LINE,
                         highlightthickness=1, **kw)


def _flat_button(master, text, command, *, primary=False, width=None):
    bg = ACCENT if primary else CARD
    fg = "#ffffff" if primary else FG
    active = ACCENT_HOVER if primary else "#eef1f6"
    btn = tk.Button(
        master, text=text, command=command, font=UI_FONT,
        bg=bg, fg=fg, activebackground=active, activeforeground=fg,
        relief="flat", bd=0, padx=14, pady=6, cursor="hand2",
        highlightthickness=0,
    )
    if width:
        btn.configure(width=width)
    btn.bind("<Enter>", lambda e: btn.configure(bg=active))
    btn.bind("<Leave>", lambda e: btn.configure(bg=bg))
    return btn


class App(tk.Frame):
    def __init__(self, master: tk.Tk):
        super().__init__(master, bg=BG)
        self.master = master
        self.pack(fill="both", expand=True)

        self.cfg = load_config()
        self.q: queue.Queue = queue.Queue()
        self.job: OcrJob | None = None
        self.running = False
        self._test_busy = False

        self._build()
        self._restore()
        self.after(120, self._pump)
        self.master.protocol("WM_DELETE_WINDOW", self._on_close)

    # -- 构建 ----------------------------------------------------------

    def _build(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Card.TCheckbutton", background=CARD, foreground=FG, font=UI_FONT)
        style.map("Card.TCheckbutton",
                  background=[("active", CARD)],
                  foreground=[("disabled", "#b8bfc8")])
        style.configure("TNotebook", background=BG, borderwidth=0, tabmargins=(0, 4, 0, 0))
        style.configure("TNotebook.Tab", padding=(16, 7), font=UI_FONT,
                        background="#e9ecf1", foreground=MUTED)
        style.map("TNotebook.Tab",
                  background=[("selected", CARD)],
                  foreground=[("selected", FG)])
        style.configure("Flat.Horizontal.TProgressbar", troughcolor="#e6e9ee",
                        background=ACCENT, bordercolor="#e6e9ee",
                        lightcolor=ACCENT, darkcolor=ACCENT, thickness=6)

        root = tk.Frame(self, bg=BG)
        root.pack(fill="both", expand=True, padx=16, pady=14)
        root.columnconfigure(0, weight=1)

        # 抬头
        head = tk.Frame(root, bg=BG)
        head.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        tk.Label(head, text=APP_TITLE, font=("Microsoft YaHei UI", 15, "bold"),
                 bg=BG, fg=FG).pack(side="left")
        tk.Label(head, text=APP_SUB, font=("Microsoft YaHei UI", 9),
                 bg=BG, fg=MUTED).pack(side="left", padx=(10, 0), pady=(4, 0))

        # 连接卡片
        conn = Card(root)
        conn.grid(row=1, column=0, sticky="ew")
        conn.columnconfigure(1, weight=1)
        self._label(conn, "API Key", 0)
        self.var_key = tk.StringVar()
        self.ent_key = self._entry(conn, self.var_key, show="•")
        self.ent_key.grid(row=0, column=1, sticky="ew", padx=(0, 8), pady=(12, 4))
        self.btn_test = _flat_button(conn, "测试连接", self._on_test)
        self.btn_test.grid(row=0, column=2, padx=(0, 8), pady=(12, 4))
        self.var_remember = tk.BooleanVar(value=True)
        tk.Checkbutton(conn, text="记住", variable=self.var_remember, font=UI_FONT,
                       bg=CARD, fg=FG, activebackground=CARD, selectcolor=CARD,
                       highlightthickness=0, bd=0).grid(row=0, column=3, padx=(0, 14),
                                                        pady=(12, 4))

        # 高级行：接口地址 + 模型
        adv = tk.Frame(conn, bg=CARD)
        adv.grid(row=1, column=0, columnspan=4, sticky="ew", padx=14, pady=(0, 4))
        adv.columnconfigure(1, weight=2)
        adv.columnconfigure(4, weight=3)
        tk.Label(adv, text="接口地址", font=UI_FONT, bg=CARD, fg=MUTED).grid(row=0, column=0, sticky="w")
        self.var_base = tk.StringVar(value=DEFAULT_BASE)
        self._entry(adv, self.var_base).grid(row=0, column=1, sticky="ew", padx=(8, 16))
        tk.Label(adv, text="模型", font=UI_FONT, bg=CARD, fg=MUTED).grid(row=0, column=3, sticky="w")
        self.var_model = tk.StringVar(value=DEFAULT_MODEL)
        self.cmb_model = ttk.Combobox(adv, textvariable=self.var_model,
                                      values=[DEFAULT_MODEL], font=UI_FONT, height=8)
        self.cmb_model.grid(row=0, column=4, sticky="ew", padx=(8, 0))

        tk.Frame(conn, bg=CARD, height=4).grid(row=2, column=0, columnspan=4)

        adv2 = tk.Frame(conn, bg=CARD)
        adv2.grid(row=3, column=0, columnspan=4, sticky="ew", padx=14, pady=(4, 10))
        tk.Label(adv2, text="调用方式", font=UI_FONT, bg=CARD, fg=MUTED).grid(row=0, column=0, sticky="w")
        self.var_mode = tk.StringVar(value=MODE_PARSE_LABEL)
        self.cmb_mode = ttk.Combobox(
            adv2, textvariable=self.var_mode, state="readonly", font=UI_FONT, width=10,
            values=[MODE_PARSE_LABEL, MODE_CHAT_LABEL],
        )
        self.cmb_mode.grid(row=0, column=1, sticky="w", padx=(8, 12))
        self.lbl_mode_hint = tk.Label(adv2, text="", font=("Microsoft YaHei UI", 8),
                                      bg=CARD, fg=MUTED)
        self.lbl_mode_hint.grid(row=0, column=2, sticky="w")

        tk.Frame(conn, bg=CARD, height=4).grid(row=4, column=0, columnspan=4)

        # 文件卡片
        files = Card(root)
        files.grid(row=2, column=0, sticky="ew", pady=(12, 0))
        files.columnconfigure(1, weight=1)

        self._label(files, "PDF 文件", 0)
        self.var_pdf = tk.StringVar()
        self._entry(files, self.var_pdf).grid(row=0, column=1, sticky="ew", padx=(0, 8), pady=(12, 4))
        _flat_button(files, "浏览", self._pick_pdf, width=6).grid(row=0, column=2, padx=(0, 14), pady=(12, 4))

        self._label(files, "输出文件", 1)
        self.var_out = tk.StringVar()
        self._entry(files, self.var_out).grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=4)
        _flat_button(files, "另存为", self._pick_out, width=6).grid(row=1, column=2, padx=(0, 14), pady=4)

        self._label(files, "提示词", 2)
        self.txt_prompt = tk.Text(files, height=3, font=UI_FONT, bg="#fbfcfd", fg=FG,
                                  relief="flat", highlightthickness=1,
                                  highlightbackground=LINE, highlightcolor=ACCENT,
                                  wrap="word", padx=8, pady=6)
        self.txt_prompt.insert("1.0", DEFAULT_PROMPT)
        self.txt_prompt.grid(row=2, column=1, sticky="ew", padx=(0, 8), pady=4)

        opts = tk.Frame(files, bg=CARD)
        opts.grid(row=3, column=0, columnspan=3, sticky="ew", padx=14, pady=(10, 14))

        def field(parent, text, var, width, col, suffix=""):
            tk.Label(parent, text=text, font=UI_FONT, bg=CARD, fg=MUTED).grid(
                row=0, column=col, sticky="w")
            tk.Entry(parent, textvariable=var, font=UI_FONT, width=width, relief="flat",
                     bg="#fbfcfd", highlightthickness=1, highlightbackground=LINE,
                     highlightcolor=ACCENT).grid(row=0, column=col + 1, padx=(8, 4), ipady=3)
            if suffix:
                tk.Label(parent, text=suffix, font=("Microsoft YaHei UI", 8),
                         bg=CARD, fg="#9aa1ab").grid(
                    row=0, column=col + 2, sticky="w", padx=(6, 20))
            else:
                tk.Frame(parent, bg=CARD, width=20).grid(row=0, column=col + 2)

        self.var_pages = tk.StringVar()
        field(opts, "页码范围", self.var_pages, 10, 0, "留空即全部")
        self.var_pixels = tk.StringVar(value="1.5")
        field(opts, "像素上限", self.var_pixels, 6, 3, "MP")
        tk.Label(opts, text="并发", font=UI_FONT, bg=CARD, fg=MUTED).grid(row=0, column=6, sticky="w")
        self.var_jobs = tk.StringVar(value="3")
        ttk.Combobox(opts, textvariable=self.var_jobs, values=["1", "2", "3", "4", "6", "8"],
                     font=UI_FONT, width=4, state="readonly").grid(row=0, column=7, padx=(8, 0))

        self.var_resume = tk.BooleanVar(value=True)
        self.var_blank = tk.BooleanVar(value=True)
        self.var_clean = tk.BooleanVar(value=True)
        for i, (txt, var) in enumerate([
            ("复用已完成页", self.var_resume),
            ("跳过空白页", self.var_blank),
            ("清洗输出", self.var_clean),
        ]):
            # 用原生控件：ttk 的 clam 主题下指示器会渲染成方框加叉
            tk.Checkbutton(opts, text=txt, variable=var, font=UI_FONT, bg=CARD, fg=FG,
                           activebackground=CARD, activeforeground=FG).grid(
                row=1, column=0 if i == 0 else (3 if i == 1 else 6),
                columnspan=3, sticky="w", pady=(10, 0))

        # 操作栏
        bar = tk.Frame(root, bg=BG)
        bar.grid(row=3, column=0, sticky="ew", pady=(14, 0))
        bar.columnconfigure(2, weight=1)

        self.btn_start = _flat_button(bar, "开始转换", self._on_start, primary=True, width=9)
        self.btn_start.grid(row=0, column=0)
        self.btn_stop = _flat_button(bar, "停止", self._on_stop, width=6)
        self.btn_stop.grid(row=0, column=1, padx=(8, 16))
        self.btn_stop.configure(state="disabled")

        self.pb = ttk.Progressbar(bar, style="Flat.Horizontal.TProgressbar",
                                  mode="determinate", maximum=100)
        self.pb.grid(row=0, column=2, sticky="ew")

        self.var_status = tk.StringVar(value="就绪")
        self.lbl_status = tk.Label(bar, textvariable=self.var_status, font=UI_FONT,
                                   bg=BG, fg=MUTED, anchor="w")
        self.lbl_status.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(8, 0))

        # 日志 / 预览
        self.nb = ttk.Notebook(root)
        self.nb.grid(row=4, column=0, sticky="nsew", pady=(10, 0))
        root.rowconfigure(4, weight=1)

        self.txt_log = self._text_pane(self.nb, MONO)
        self.txt_prev = self._text_pane(self.nb, UI_FONT)
        self.nb.add(self.txt_log.master, text="  日志  ")
        self.nb.add(self.txt_prev.master, text="  预览  ")

        # 底部
        foot = tk.Frame(root, bg=BG)
        foot.grid(row=5, column=0, sticky="ew", pady=(8, 0))
        tk.Label(foot, text="API Key 仅保存在本机", font=("Microsoft YaHei UI", 8),
                 bg=BG, fg="#9aa1ab").pack(side="left")
        tk.Button(foot, text="打开输出目录", font=("Microsoft YaHei UI", 8), bg=BG, fg=MUTED,
                  relief="flat", bd=0, activebackground=BG, cursor="hand2",
                  command=self._open_outdir).pack(side="right")

        self.var_mode.trace_add("write", lambda *_: self._on_mode_change())
        self._on_mode_change()

    def _on_mode_change(self) -> None:
        mode = MODE_LABELS.get(self.var_mode.get(), "parse")
        self.lbl_mode_hint.configure(text=MODE_HINTS.get(mode, ""))
        parse = mode == "parse"
        self.txt_prompt.configure(
            state="disabled" if parse else "normal",
            bg="#f1f3f6" if parse else "#fbfcfd",
            fg="#9aa1ab" if parse else FG,
        )

    def _label(self, parent, text, row):
        tk.Label(parent, text=text, font=UI_FONT, bg=CARD, fg=MUTED).grid(
            row=row, column=0, sticky="w", padx=(14, 10),
            pady=(12, 4) if row == 0 else 4,
        )

    def _entry(self, parent, var, show=None):
        return tk.Entry(parent, textvariable=var, font=UI_FONT, show=show, relief="flat",
                        bg="#fbfcfd", fg=FG, highlightthickness=1,
                        highlightbackground=LINE, highlightcolor=ACCENT,
                        insertbackground=FG)

    def _text_pane(self, parent, font):
        frame = tk.Frame(parent, bg=CARD)
        txt = tk.Text(frame, font=font, bg="#fbfcfd", fg=FG, relief="flat",
                      highlightthickness=0, wrap="word", padx=10, pady=8,
                      insertbackground=FG, state="disabled")
        sb = ttk.Scrollbar(frame, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        return txt

    # -- 状态恢复 ------------------------------------------------------

    def _restore(self) -> None:
        c = self.cfg
        if c.get("api_key") and c.get("remember", True):
            self.var_key.set(c["api_key"])
        self.var_base.set(c.get("base_url") or DEFAULT_BASE)
        self.var_model.set(c.get("model") or DEFAULT_MODEL)
        if c.get("mode") in MODE_LABELS:
            self.var_mode.set(c["mode"])
        if c.get("prompt"):
            self.txt_prompt.delete("1.0", "end")
            self.txt_prompt.insert("1.0", c["prompt"])
        if c.get("max_pixels"):
            self.var_pixels.set(str(c["max_pixels"] / 1_000_000))
        if c.get("jobs"):
            self.var_jobs.set(str(c["jobs"]))
        if c.get("last_pdf") and Path(c["last_pdf"]).exists():
            self.var_pdf.set(c["last_pdf"])
            self._sync_out_from_pdf()

    def _save_cfg(self) -> None:
        c = dict(self.cfg)
        c["remember"] = bool(self.var_remember.get())
        c["api_key"] = self.var_key.get().strip() if self.var_remember.get() else ""
        c["base_url"] = self.var_base.get().strip()
        c["model"] = self.var_model.get().strip()
        c["mode"] = self.var_mode.get()
        c["prompt"] = self.txt_prompt.get("1.0", "end").strip()
        try:
            c["max_pixels"] = int(float(self.var_pixels.get()) * 1_000_000)
        except ValueError:
            c["max_pixels"] = DEFAULT_MAX_PIXELS
        try:
            c["jobs"] = int(self.var_jobs.get())
        except ValueError:
            c["jobs"] = 3
        if self.var_pdf.get().strip():
            c["last_pdf"] = self.var_pdf.get().strip()
        save_config(c)

    # -- 交互 ----------------------------------------------------------

    def _pick_pdf(self) -> None:
        path = filedialog.askopenfilename(
            title="选择 PDF",
            filetypes=[("PDF 文件", "*.pdf"), ("所有文件", "*.*")],
        )
        if path:
            self.var_pdf.set(path)
            self._sync_out_from_pdf()
            try:
                doc = pymupdf.open(path)
                self._log(f"打开 {Path(path).name}，共 {doc.page_count} 页")
                doc.close()
            except Exception as exc:  # noqa: BLE001
                self._log(f"无法读取该 PDF：{exc}", "err")

    def _sync_out_from_pdf(self) -> None:
        pdf = self.var_pdf.get().strip()
        if not pdf:
            return
        p = Path(pdf)
        if p.suffix.lower() == ".pdf":
            self.var_out.set(str(p.with_suffix(".md")))

    def _pick_out(self) -> None:
        cur = self.var_out.get().strip()
        path = filedialog.asksaveasfilename(
            title="保存为",
            defaultextension=".md",
            initialfile=Path(cur).name if cur else "output.md",
            filetypes=[("Markdown", "*.md"), ("所有文件", "*.*")],
        )
        if path:
            self.var_out.set(path)

    def _open_outdir(self) -> None:
        out = self.var_out.get().strip()
        if not out:
            return
        folder = Path(out).parent
        if folder.exists():
            try:
                os.startfile(str(folder))  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass

    # -- 测试连接 ------------------------------------------------------

    def _on_test(self) -> None:
        if self._test_busy:
            return
        key = self.var_key.get().strip()
        if not key:
            messagebox.showwarning("缺少 API Key", "请先填写 API Key。")
            return
        self._test_busy = True
        self.btn_test.configure(state="disabled", text="连接中")
        base = self.var_base.get().strip() or DEFAULT_BASE
        model = self.var_model.get().strip() or DEFAULT_MODEL

        def work():
            client = ModelBestClient(base, key, model)
            try:
                names = client.list_models()
                self.q.put({"kind": "test_ok", "models": names, "model": model})
            except ApiError as exc:
                self.q.put({"kind": "test_err", "msg": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self.q.put({"kind": "test_err", "msg": f"{exc}"})
            finally:
                client.close()

        threading.Thread(target=work, daemon=True).start()

    # -- 启动 / 停止 ---------------------------------------------------

    def _collect(self) -> JobConfig | None:
        key = self.var_key.get().strip()
        pdf = self.var_pdf.get().strip()
        out = self.var_out.get().strip()
        prompt = self.txt_prompt.get("1.0", "end").strip()

        if not key:
            messagebox.showwarning("缺少 API Key", "请先填写 API Key。")
            return None
        if not pdf or not Path(pdf).exists():
            messagebox.showwarning("文件不存在", "请选择有效的 PDF 文件。")
            return None
        mode = MODE_LABELS.get(self.var_mode.get(), "parse")
        if not prompt and mode == "chat":
            messagebox.showwarning("缺少提示词", "对话方式需要填写提示词。")
            return None
        if not out:
            out = str(Path(pdf).with_suffix(".md"))
            self.var_out.set(out)
        try:
            mp = int(float(self.var_pixels.get()) * 1_000_000)
        except ValueError:
            mp = DEFAULT_MAX_PIXELS
        try:
            jobs = int(self.var_jobs.get())
        except ValueError:
            jobs = 3
        return JobConfig(
            api_key=key,
            base_url=self.var_base.get().strip() or DEFAULT_BASE,
            model=self.var_model.get().strip() or DEFAULT_MODEL,
            prompt=prompt,
            pdf=Path(pdf),
            out_md=Path(out),
            mode=MODE_LABELS.get(self.var_mode.get(), "parse"),
            pages=self.var_pages.get().strip(),
            max_pixels=mp,
            jobs=jobs,
            skip_blank=bool(self.var_blank.get()),
            resume=bool(self.var_resume.get()),
            do_clean=bool(self.var_clean.get()),
        )

    def _on_start(self) -> None:
        if self.running:
            return
        cfg = self._collect()
        if cfg is None:
            return
        self._save_cfg()
        self._clear_log()
        self._set_text(self.txt_prev, "")
        self.pb.configure(value=0)
        self.running = True
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.var_status.set("准备中…")
        self.lbl_status.configure(fg=MUTED)

        self.job = OcrJob(cfg, self.q.put)
        threading.Thread(target=self.job.run, daemon=True).start()

    def _on_stop(self) -> None:
        if self.job and self.running:
            self.job.stop.set()
            self.var_status.set("正在停止…")
            self.btn_stop.configure(state="disabled")

    def _on_close(self) -> None:
        if self.running:
            if not messagebox.askokcancel("仍在转换", "任务还没结束，确定退出吗？"):
                return
            if self.job:
                self.job.stop.set()
        self._save_cfg()
        self.master.destroy()

    # -- 事件循环 ------------------------------------------------------

    def _pump(self) -> None:
        try:
            while True:
                ev = self.q.get_nowait()
                self._handle(ev)
        except queue.Empty:
            pass
        self.after(120, self._pump)

    def _handle(self, ev: dict) -> None:
        kind = ev.get("kind")

        if kind == "test_ok":
            self._test_busy = False
            self.btn_test.configure(state="normal", text="测试连接")
            models = ev.get("models") or []
            target = ev.get("model") or ""
            if models:
                self.cmb_model.configure(values=models)
            hit = target in models
            if hit:
                msg = f"连接正常。当前 Key 可用模型 {len(models)} 个，已包含 {target}。"
            elif models:
                msg = (f"连接正常，但可用列表里没有 {target}。共 {len(models)} 个模型，"
                       f"请在下拉框中选择。")
            else:
                msg = "连接正常，但未取到模型列表。"
            self._log(msg, "ok" if hit else "warn")
            messagebox.showinfo("测试连接", msg)
            return

        if kind == "test_err":
            self._test_busy = False
            self.btn_test.configure(state="normal", text="测试连接")
            self._log(f"连接失败：{ev.get('msg')}", "err")
            messagebox.showerror("连接失败", str(ev.get("msg")))
            return

        if kind == "start":
            total = ev["total"]
            cached = ev.get("cached") or 0
            if cached:
                self._log(f"共 {total} 页，其中 {cached} 页已有结果，本次处理 {ev['todo']} 页。")
            else:
                self._log(f"共 {total} 页，开始处理。")
            return

        if kind == "page":
            done, total = ev["done"], ev["total"]
            if total:
                self.pb.configure(value=done / total * 100)
            self._update_status(done, total)
            p = ev["page"]
            if ev.get("ok"):
                if ev.get("blank"):
                    self._log(f"  p{p:<4} 空白页" + (f"  {ev['note']}" if ev.get("note") else ""))
                else:
                    s = f"  p{p:<4} {ev['chars']} 字符  {ev['seconds']:.1f}s"
                    if ev.get("note"):
                        s += f"  {ev['note']}"
                    self._log(s)
            else:
                self._log(f"  p{p:<4} 失败：{ev.get('error')}", "err")
            return

        if kind == "retry":
            self._log(f"  p{ev['page']:<4} 重试 {ev['attempt']}/{3}：{ev['msg']}"
                      f"，{ev['wait']:.0f}s 后再试", "warn")
            return

        if kind == "done":
            self._finish(ok=True, ev=ev)
            return

        if kind == "stopped":
            self._finish(ok=False, ev=ev)
            return

        if kind == "fatal":
            self._finish(ok=False, ev=ev, fatal=True)
            return

    def _update_status(self, done: int, total: int) -> None:
        if not self.job or not self.job.t0:
            return
        elapsed = time.time() - self.job.t0
        left = max(0, total - done)
        # 用实际处理的页数算速度，缓存命中不算耗时
        processed = max(1, done)
        per = elapsed / processed
        remain = per * left
        eta = (datetime.now() + timedelta(seconds=remain)).strftime("%H:%M")
        txt = (f"{done}/{total}  ·  {per:.1f}s/页  ·  "
               f"已用 {fmt_dur(elapsed)}  ·  剩余 {fmt_dur(remain)}  ·  预计 {eta} 完成")
        self.var_status.set(txt)

    def _finish(self, *, ok: bool, ev: dict, fatal: bool = False) -> None:
        self.running = False
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")

        if fatal:
            self.pb.configure(value=0)
            self.var_status.set("失败")
            self.lbl_status.configure(fg=ERR_FG)
            msg = ev.get("msg") or "未知错误"
            self._log(f"中止：{msg}", "err")
            messagebox.showerror("转换失败", msg.splitlines()[0])
            return

        if ok:
            self.pb.configure(value=100)
            pages = ev.get("pages", 0)
            chars = ev.get("chars", 0)
            secs = ev.get("seconds", 0)
            failed = ev.get("failed") or []
            head = (f"完成：{pages} 页 / {chars} 字符 / 用时 {fmt_dur(secs)}"
                    if not ev.get("all_cached")
                    else f"全部命中已有结果：{pages} 页 / {chars} 字符")
            self._log("")
            self._log(head, "ok")
            if failed:
                self._log(f"{len(failed)} 页失败，重跑会重试这些页。", "warn")
                for p, e in failed[:10]:
                    self._log(f"  p{p}: {e}", "err")
            self.var_status.set(head)
            self.lbl_status.configure(fg=OK_FG)
            self._load_preview(ev.get("out", ""))
            self.nb.select(1)
        else:
            done = ev.get("done", 0)
            total = ev.get("total", 0)
            msg = f"已停止：完成 {done}/{total} 页。再次开始会从断点继续。"
            self._log("")
            self._log(msg, "warn")
            self.var_status.set(msg)
            self.lbl_status.configure(fg=WARN_FG)
            self._load_preview(str(self.job.cfg.out_md) if self.job else "")

    def _load_preview(self, path: str) -> None:
        if not path:
            return
        try:
            text = Path(path).read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001
            return
        if len(text) > 200_000:
            text = text[:200_000] + "\n\n…（内容较长，仅显示前 200000 字符）"
        self._set_text(self.txt_prev, text)

    # -- 文本工具 ------------------------------------------------------

    def _log(self, msg: str, level: str = "") -> None:
        color = {"ok": OK_FG, "warn": WARN_FG, "err": ERR_FG}.get(level, FG)
        self.txt_log.configure(state="normal")
        tag = f"lv_{level or 'n'}"
        self.txt_log.tag_configure(tag, foreground=color)
        self.txt_log.insert("end", msg + "\n", tag)
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _clear_log(self) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")

    def _set_text(self, widget: tk.Text, content: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        if content:
            widget.insert("1.0", content)
        widget.configure(state="disabled")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    if _MISSING:
        msg = "缺少依赖：" + "、".join(_MISSING) + "\n\n执行：\n" + PIP_HINT
        if tk is not None:
            r = tk.Tk()
            r.withdraw()
            messagebox.showerror("缺少依赖", msg)
            r.destroy()
        print(msg, file=sys.stderr)
        return 1
    if tk is None:
        print("当前 Python 缺少 tkinter，请安装带 GUI 支持的 Python。", file=sys.stderr)
        return 1

    if sys.platform == "win32":
        try:
            from ctypes import windll

            windll.shcore.SetProcessDpiAwareness(1)
        except Exception:  # noqa: BLE001
            pass

    root = tk.Tk()
    root.title(f"{APP_TITLE} · {APP_SUB}")
    root.configure(bg=BG)

    # 按实际 DPI 缩放，否则在 150%/200% 缩放的屏上字体和控件不成比例
    scale = 1.0
    try:
        dpi = root.winfo_fpixels("1i")
        scale = max(1.0, dpi / 96.0)
        root.tk.call("tk", "scaling", dpi / 72.0)
    except Exception:  # noqa: BLE001
        pass
    root.geometry(f"{int(940 * scale)}x{int(750 * scale)}")
    root.minsize(int(860 * scale), int(660 * scale))

    App(root)

    if "--snapshot" in argv:
        i = argv.index("--snapshot")
        target = argv[i + 1] if i + 1 < len(argv) else "_gui_snap.png"

        def snap() -> None:
            root.lift()
            root.attributes("-topmost", True)
            root.update_idletasks()
            root.update()
            time.sleep(0.35)
            root.update()
            x, y = root.winfo_rootx(), root.winfo_rooty()
            w, h = root.winfo_width(), root.winfo_height()
            try:
                from PIL import ImageGrab

                ImageGrab.grab(bbox=(x - 6, y - 30, x + w + 6, y + h + 6)).save(target)
                print("snapshot ->", target)
            except Exception as exc:  # noqa: BLE001
                print("snapshot failed:", exc)
            root.destroy()

        root.after(1200, snap)
        root.mainloop()
        return 0

    if "--selftest" in argv:
        root.update_idletasks()
        root.update()
        root.after(200, root.destroy)
        root.mainloop()
        print("selftest ok")
        return 0

    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
