#!/usr/bin/env python3
"""End-to-end smoke test for a built WordCraft PWA bundle.

Checks user-visible outcomes without relying on upstream internal logs or debug hooks:
  1. Static checks (served under /WebWordCraft/ to match GitHub Pages):
     - Required files, <meta charset> / offline-lock / splash markup ordering,
       manifest JSON, icons, HTTP MIME types, SRI hashes on <link> and <script>
       tags, .wasm MIME + magic header, reachable JS module import graph,
       and SHA-256 of files with stable names.
  2. Browser checks (Playwright + Chromium):
     - WebGL2 preflight on about:blank (InfraError with single retry on infra
       failures only; never retries app assertions).
     - Live WebAssembly boot, splash dismissal, non-blank canvas verification,
       pixel-verified DOCX document opening on distinct colors per stage with
       stale-state detection.
     - Unified health(stage) gate: pageerror, crash, error-only fatal console
       patterns (WASM panics / RuntimeError), critical HTTP >=400,
       and critical requestfailed across every poll loop, stage boundary, and
       2s idle settle before close.
     - Service Worker activation, full core precache, offline reload + document open.
     - Offline-only mode: local cross-origin no-cors probe, server hit-log leak
       check, cold SW restart, reload persistence with CSP + document open, unlock,
       and draggable pill position persistence.
     - Service Worker lifecycle: simulated update + toast + SKIP_WAITING + old
       cache eviction, update deferral in Offline-only, fail-open on missing
       core entry in Offline-only, and online REPAIR_CORE cache restoration.
     - Diagnostics bundle saved to --artifacts-dir (post-open screenshot on
       success; full diagnostics + screenshot on failure) and $GITHUB_STEP_SUMMARY.

Usage:
  python3 scripts/smoke_test.py --dist dist
  python3 scripts/smoke_test.py --dist dist --skip-browser
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import html.parser
import http.server
import io
import json
import os
import re
import shutil
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

REQUIRED_FILES = (
    "index.html",
    "manifest.webmanifest",
    "sw.js",
    "build-info.json",
)

APP_PREFIX = "/WebWordCraft"
PROBE_PATH = "/__smoke_test_probe.txt"
PROBE_BODY = b"WordCraft smoke test probe\n"
TEST_DOC_NAME = "smoke-test.docx"
TEST_DOC_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

# Distinct stage colors with three distinct non-0/255 channels so they cannot collide
# with UI chrome or greys and catch stale state across stages.
STAGE_COLORS: dict[str, tuple[int, int, int]] = {
    "online": (0xE0, 0x1B, 0x8C),       # #E01B8C
    "offline": (0x1B, 0xE0, 0x8C),      # #1BE08C
    "offline-only": (0x8C, 0x1B, 0xE0), # #8C1BE0
}
COLOR_TOLERANCE = 10
MIN_DOC_MATCH_RATIO = 0.20
MIN_NON_BLANK_COLORS = 12

FATAL_CONSOLE_RE = re.compile(
    r"panicked at|RuntimeError:",
    re.IGNORECASE,
)

DEFAULT_TOTAL_TIMEOUT_S = 780.0
MAX_AUTO_BASE_TIMEOUT_MS = 300_000
SLOW_BOOT_WARN_S = 60.0
SLOW_OPEN_WARN_S = 20.0

SRI_ALGORITHMS = {
    "sha256": hashlib.sha256,
    "sha384": hashlib.sha384,
    "sha512": hashlib.sha512,
}


class InfraError(RuntimeError):
    """Browser launch, renderer crash, or missing WebGL2 environment failure."""


def _escape_gha_data(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_gha_prop(value: str) -> str:
    return _escape_gha_data(value).replace(":", "%3A").replace(",", "%2C")


def emit_warning(msg: str, title: str | None = None) -> None:
    print(f"[WARN] {msg}")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        if title:
            print(f"::warning title={_escape_gha_prop(title)}::{_escape_gha_data(msg)}")
        else:
            print(f"::warning::{_escape_gha_data(msg)}")


def emit_error(msg: str, title: str | None = None) -> None:
    print(f"[ERROR] {msg}", file=sys.stderr)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        if title:
            print(f"::error title={_escape_gha_prop(title)}::{_escape_gha_data(msg)}")
        else:
            print(f"::error::{_escape_gha_data(msg)}")


# ---------------------------------------------------------------------------
# Pure-stdlib test document generator & PNG decoder
# ---------------------------------------------------------------------------


def make_test_document(rgb: tuple[int, int, int]) -> bytes:
    """Build a minimal solid-color .docx in memory using only stdlib.

    Uses bundled Inter in styles.xml so WordCraft does not open a missing-font modal.
    """
    hex_rgb = f"{rgb[0]:02X}{rgb[1]:02X}{rgb[2]:02X}"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
            '<Override PartName="/word/settings.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"/>'
            "</Types>",
        )
        z.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>",
        )
        z.writestr(
            "word/_rels/document.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/settings" Target="settings.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            "</Relationships>",
        )
        z.writestr(
            "word/settings.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:settings xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:displayBackgroundShape/>"
            "</w:settings>",
        )
        z.writestr(
            "word/styles.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:docDefaults><w:rPrDefault><w:rPr>"
            '<w:rFonts w:ascii="Inter" w:hAnsi="Inter" w:cs="Inter" w:eastAsia="Inter"/>'
            "</w:rPr></w:rPrDefault></w:docDefaults>"
            "</w:styles>",
        )
        z.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f'<w:background w:color="{hex_rgb}"/>'
            '<w:body><w:tbl><w:tblPr><w:tblW w:w="9500" w:type="dxa"/></w:tblPr>'
            '<w:tr><w:trPr><w:trHeight w:val="9500" w:hRule="exact"/></w:trPr>'
            f'<w:tc><w:tcPr><w:tcW w:w="9500" w:type="dxa"/><w:shd w:val="clear" w:color="auto" w:fill="{hex_rgb}"/></w:tcPr>'
            "<w:p/></w:tc></w:tr></w:tbl>"
            '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/><w:pgMar w:top="720" w:right="720" w:bottom="720" w:left="720"/></w:sectPr>'
            "</w:body></w:document>",
        )
    return buf.getvalue()


def decode_png(data: bytes) -> tuple[int, int, int, bytes]:
    """Decode an 8-bit non-interlaced RGB (2) or RGBA (6) PNG using only stdlib.

    Supports multiple IDAT chunks and all five PNG scanline filter types (0-4).
    Returns (width, height, bpp, pixels) where bpp is 3 (RGB) or 4 (RGBA).
    """
    if len(data) < 8 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Not a valid PNG (bad signature)")

    pos = 8
    width = height = bit_depth = color_type = interlace = -1
    idat_parts: list[bytes] = []
    n = len(data)
    while pos + 8 <= n:
        length, ctype = struct.unpack(">I4s", data[pos : pos + 8])
        pos += 8
        chunk_end = pos + length
        if chunk_end + 4 > n:
            raise ValueError(f"Truncated PNG chunk {ctype!r}")
        cdata = data[pos:chunk_end]
        pos = chunk_end + 4
        if ctype == b"IHDR":
            if length != 13:
                raise ValueError(f"Invalid IHDR length {length}")
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", cdata)
            if comp != 0 or filt != 0:
                raise ValueError(f"Unsupported PNG compression/filter method: {comp}/{filt}")
        elif ctype == b"IDAT":
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            break

    if width <= 0 or height <= 0:
        raise ValueError("Missing or invalid PNG IHDR")
    if bit_depth != 8:
        raise ValueError(f"Unsupported PNG bit depth: {bit_depth}")
    if color_type == 2:
        bpp = 3
    elif color_type == 6:
        bpp = 4
    else:
        raise ValueError(f"Unsupported PNG color type: {color_type} (expected 2 or 6)")
    if interlace != 0:
        raise ValueError(f"Unsupported interlaced PNG (interlace={interlace})")
    if not idat_parts:
        raise ValueError("PNG has no IDAT chunks")

    raw = zlib.decompress(b"".join(idat_parts))
    row_bytes = width * bpp
    expected_len = height * (1 + row_bytes)
    if len(raw) != expected_len:
        raise ValueError(f"Unexpected decompressed PNG size: {len(raw)} != {expected_len}")

    out = bytearray(height * row_bytes)
    prev = bytearray(row_bytes)
    src_off = 0
    dst_off = 0
    for _ in range(height):
        ftype = raw[src_off]
        src_off += 1
        row = bytearray(raw[src_off : src_off + row_bytes])
        src_off += row_bytes

        if ftype == 0:
            pass
        elif ftype == 1:
            for i in range(bpp, row_bytes):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(row_bytes):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(bpp):
                row[i] = (row[i] + (prev[i] >> 1)) & 0xFF
            for i in range(bpp, row_bytes):
                row[i] = (row[i] + ((row[i - bpp] + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(bpp):
                row[i] = (row[i] + prev[i]) & 0xFF
            for i in range(bpp, row_bytes):
                a = row[i - bpp]
                b = prev[i]
                c = prev[i - bpp]
                p = a + b - c
                pa = abs(p - a)
                pb = abs(p - b)
                pc = abs(p - c)
                if pa <= pb and pa <= pc:
                    pr = a
                elif pb <= pc:
                    pr = b
                else:
                    pr = c
                row[i] = (row[i] + pr) & 0xFF
        else:
            raise ValueError(f"Unsupported PNG scanline filter type: {ftype}")

        out[dst_off : dst_off + row_bytes] = row
        dst_off += row_bytes
        prev = row

    return width, height, bpp, bytes(out)


def count_color_matches(
    bpp: int,
    pixels: bytes,
    target_rgb: tuple[int, int, int],
    tol: int = COLOR_TOLERANCE,
) -> int:
    """Count pixels whose R, G, B channels are all within +-tol of target_rgb."""
    tr, tg, tb = target_rgb
    r_lo, r_hi = tr - tol, tr + tol
    g_lo, g_hi = tg - tol, tg + tol
    b_lo, b_hi = tb - tol, tb + tol
    rs = pixels[0::bpp]
    gs = pixels[1::bpp]
    bs = pixels[2::bpp]
    matches = 0
    for r, g, b in zip(rs, gs, bs):
        if r_lo <= r <= r_hi and g_lo <= g <= g_hi and b_lo <= b <= b_hi:
            matches += 1
    return matches


def count_distinct_colors(
    width: int,
    height: int,
    bpp: int,
    pixels: bytes,
    sample_step: int = 4,
    limit: int = 32,
) -> int:
    """Count distinct RGB colors on a strided grid, stopping early once limit is reached."""
    seen: set[tuple[int, int, int]] = set()
    row_stride = width * bpp
    for y in range(0, height, sample_step):
        row_off = y * row_stride
        for x in range(0, width, sample_step):
            off = row_off + x * bpp
            seen.add((pixels[off], pixels[off + 1], pixels[off + 2]))
            if len(seen) >= limit:
                return len(seen)
    return len(seen)


# ---------------------------------------------------------------------------
# JS comment/string-aware relative import extractor (pure stdlib)
# ---------------------------------------------------------------------------

_REGEX_PREV_PUNCT = set("=(,[!:;&|?{}+-~*/%^<>")
_REGEX_PREV_KEYWORDS = frozenset(
    {"return", "case", "throw", "in", "of", "typeof", "void", "delete", "new", "yield", "await"}
)


def extract_relative_js_imports(source: str) -> set[str]:
    """Tokenize JS enough to strip comments, strings, templates, and regexes, then extract
    relative .js/.mjs ES module specifiers from import/export statements and dynamic import().
    """
    tokens: list[tuple[str, str]] = []
    n = len(source)
    i = 0

    def prev_allows_regex() -> bool:
        if not tokens:
            return True
        kind, val = tokens[-1]
        if kind == "PUNCT":
            return val in _REGEX_PREV_PUNCT
        if kind == "IDENT":
            return val in _REGEX_PREV_KEYWORDS
        return False

    while i < n:
        ch = source[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            nl = source.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            end = source.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch == "/" and prev_allows_regex():
            i += 1
            in_class = False
            while i < n:
                c = source[i]
                if c == "\\":
                    i += 2
                    continue
                if c == "[":
                    in_class = True
                elif c == "]":
                    in_class = False
                elif c == "/" and not in_class:
                    i += 1
                    while i < n and source[i].isalpha():
                        i += 1
                    break
                elif c in "\r\n":
                    break
                i += 1
            tokens.append(("REGEX", ""))
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            buf: list[str] = []
            while i < n:
                c = source[i]
                if c == "\\":
                    if i + 1 < n:
                        buf.append(source[i + 1])
                        i += 2
                    else:
                        i += 1
                    continue
                if c == quote:
                    i += 1
                    break
                buf.append(c)
                i += 1
            tokens.append(("STRING", "".join(buf)))
            continue
        if ch == "`":
            i += 1
            while i < n:
                c = source[i]
                if c == "\\":
                    i += 2
                    continue
                if c == "`":
                    i += 1
                    break
                i += 1
            tokens.append(("TEMPLATE", ""))
            continue
        if ch.isalpha() or ch in ("_", "$"):
            start = i
            i += 1
            while i < n and (source[i].isalnum() or source[i] in ("_", "$")):
                i += 1
            tokens.append(("IDENT", source[start:i]))
            continue
        if ch.isdigit():
            i += 1
            while i < n and (source[i].isalnum() or source[i] in "._"):
                i += 1
            tokens.append(("NUMBER", ""))
            continue
        tokens.append(("PUNCT", ch))
        i += 1

    def is_rel_js(spec: str) -> bool:
        return (spec.startswith("./") or spec.startswith("../")) and (
            spec.endswith(".js") or spec.endswith(".mjs")
        )

    specs: set[str] = set()
    tlen = len(tokens)
    for idx, (kind, val) in enumerate(tokens):
        if kind != "IDENT":
            continue
        prev_is_dot = idx > 0 and tokens[idx - 1] == ("PUNCT", ".")
        if prev_is_dot:
            continue
        if val == "import":
            if idx + 1 < tlen and tokens[idx + 1][0] == "STRING":
                spec = tokens[idx + 1][1]
                if is_rel_js(spec):
                    specs.add(spec)
            elif (
                idx + 2 < tlen
                and tokens[idx + 1] == ("PUNCT", "(")
                and tokens[idx + 2][0] == "STRING"
            ):
                spec = tokens[idx + 2][1]
                if is_rel_js(spec):
                    specs.add(spec)
        elif val == "from":
            if idx + 1 < tlen and tokens[idx + 1][0] == "STRING":
                if idx > 0 and (
                    tokens[idx - 1][0] == "IDENT"
                    or tokens[idx - 1] in (("PUNCT", "}"), ("PUNCT", "*"))
                ):
                    spec = tokens[idx + 1][1]
                    if is_rel_js(spec):
                        specs.add(spec)
    return specs


# ---------------------------------------------------------------------------
# HTML Validator
# ---------------------------------------------------------------------------


class HtmlValidator(html.parser.HTMLParser):
    """Collect SRI pairs, manifest link, register script, offline-lock order, splash placement,
    and module entry points (<script type=module> and <link rel=modulepreload>)."""

    def __init__(self, expected_register_script: str) -> None:
        super().__init__()
        self.expected_register_script = expected_register_script
        self.items: list[tuple[str, str]] = []
        self.has_manifest = False
        self.has_register_script = False
        self._in_head = False
        self._in_body = False
        self._in_inline_module = False
        self._inline_buf: list[str] = []
        self._tag_index = 0
        self.charset_order: int | None = None
        self.offline_lock_order: int | None = None
        self.first_module_order: int | None = None
        self.splash_in_body_count = 0
        self.splash_total_count = 0
        self.module_srcs: list[str] = []
        self.modulepreloads: list[str] = []
        self.inline_module_scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._tag_index += 1
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "head":
            self._in_head = True
        elif t == "body":
            self._in_body = True
        if t == "meta" and self._in_head and "charset" in attr_map and self.charset_order is None:
            self.charset_order = self._tag_index
        if attr_map.get("id") == "wordcraft-splash":
            self.splash_total_count += 1
            if self._in_body:
                self.splash_in_body_count += 1
        if t == "link":
            rel = attr_map.get("rel", "").lower()
            href = attr_map.get("href", "")
            if rel == "manifest" and href == "./manifest.webmanifest":
                self.has_manifest = True
            if rel == "modulepreload" and href:
                self.modulepreloads.append(href)
            if href and attr_map.get("integrity"):
                self.items.append((href, attr_map["integrity"]))
        elif t == "script":
            if self._in_head and attr_map.get("id") == "wordcraft-offline-lock" and self.offline_lock_order is None:
                self.offline_lock_order = self._tag_index
            is_module = attr_map.get("type", "").lower() == "module"
            src = attr_map.get("src", "")
            if is_module:
                if self.first_module_order is None:
                    self.first_module_order = self._tag_index
                if src:
                    self.module_srcs.append(src)
                else:
                    self._in_inline_module = True
                    self._inline_buf = []
            if src == self.expected_register_script:
                self.has_register_script = True
            if src and attr_map.get("integrity"):
                self.items.append((src, attr_map["integrity"]))

    def handle_data(self, data: str) -> None:
        if self._in_inline_module:
            self._inline_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "head":
            self._in_head = False
        elif t == "body":
            self._in_body = False
        elif t == "script" and self._in_inline_module:
            self.inline_module_scripts.append("".join(self._inline_buf))
            self._inline_buf = []
            self._in_inline_module = False


# ---------------------------------------------------------------------------
# Subpath HTTP Server with hit logging, dynamic sw.js override, & cross-origin probe
# ---------------------------------------------------------------------------


@dataclass
class ServerHit:
    ts: float
    host: str
    method: str
    path: str
    status: int


class _IPv6ThreadingHTTPServer(http.server.ThreadingHTTPServer):
    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()


class SmokeTestServer:
    """Serves dist/ under /WebWordCraft/, returns 404 outside it (except probe),
    logs every hit for Offline-only leak detection, supports rewriting CORE_CACHE_SUFFIX
    in sw.js for SW update tests, and exposes a distinct local origin for cross-origin probes."""

    def __init__(self, dist_dir: Path) -> None:
        self.root_resolved = dist_dir.resolve()
        self._lock = threading.Lock()
        self._hits: list[ServerHit] = []
        self._sw_suffix_override: str | None = None
        self._servers: list[http.server.ThreadingHTTPServer] = []

        outer = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            extensions_map = {
                **http.server.SimpleHTTPRequestHandler.extensions_map,
                ".wasm": "application/wasm",
                ".webmanifest": "application/manifest+json",
                ".js": "text/javascript",
                ".mjs": "text/javascript",
                ".txt": "text/plain; charset=utf-8",
            }

            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(outer.root_resolved), **kwargs)

            def _record(self, status: int) -> None:
                host = self.headers.get("Host", "")
                outer._record_hit(host, self.command, self.path, status)

            def list_directory(self, path):
                self._record(403)
                self.send_error(403, "Directory listing disabled")
                return None

            def _serve_probe(self) -> None:
                self._record(200)
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(PROBE_BODY)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(PROBE_BODY)

            def _serve_sw(self) -> None:
                sw_path = outer.root_resolved / "sw.js"
                if not sw_path.is_file() or sw_path.is_symlink():
                    self._record(404)
                    self.send_error(404, "Not found")
                    return
                raw_text = sw_path.read_text(encoding="utf-8")
                override = outer.get_sw_suffix_override()
                if override is not None:
                    new_text, count = re.subn(
                        r'const CORE_CACHE_SUFFIX = "[^"]+";',
                        f'const CORE_CACHE_SUFFIX = "{override}";',
                        raw_text,
                        count=1,
                    )
                    if count != 1:
                        self._record(500)
                        self.send_error(500, "Failed to rewrite CORE_CACHE_SUFFIX in sw.js")
                        return
                    payload = new_text.encode("utf-8")
                else:
                    payload = raw_text.encode("utf-8")
                self._record(200)
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(payload)

            def _handle_request(self) -> None:
                path_only = self.path.split("?", 1)[0]
                if path_only in (PROBE_PATH, f"{APP_PREFIX}{PROBE_PATH}"):
                    self._serve_probe()
                    return
                if path_only == APP_PREFIX:
                    self._record(301)
                    self.send_response(301)
                    self.send_header("Location", f"{APP_PREFIX}/")
                    self.end_headers()
                    return
                if not path_only.startswith(f"{APP_PREFIX}/"):
                    self._record(404)
                    self.send_error(404, f"Not found (outside {APP_PREFIX}/ subpath)")
                    return

                subpath = path_only[len(APP_PREFIX) :]
                if subpath == "/sw.js":
                    self._serve_sw()
                    return

                orig_path = self.path
                query = f"?{orig_path.split('?', 1)[1]}" if "?" in orig_path else ""
                self.path = subpath + query
                try:
                    local_path = Path(self.translate_path(self.path))
                    cur = local_path
                    while True:
                        if cur.is_symlink():
                            self._record(403)
                            self.send_error(403, "Symlinks disabled")
                            return
                        if cur == outer.root_resolved or cur == cur.parent:
                            break
                        cur = cur.parent
                    resolved = local_path.resolve()
                    if resolved != outer.root_resolved and outer.root_resolved not in resolved.parents:
                        self._record(403)
                        self.send_error(403, "Path outside dist directory")
                        return
                except OSError:
                    self._record(404)
                    self.send_error(404, "Not found")
                    return

                self._recorded_status = False
                if self.command == "HEAD":
                    super().do_HEAD()
                else:
                    super().do_GET()

            def send_response(self, code, message=None):
                if getattr(self, "_recorded_status", True) is False:
                    self._recorded_status = True
                    logged_path = (
                        self.path
                        if self.path.startswith(APP_PREFIX) or self.path.startswith(PROBE_PATH)
                        else f"{APP_PREFIX}{self.path}"
                    )
                    outer._record_hit(self.headers.get("Host", ""), self.command, logged_path, code)
                super().send_response(code, message)

            def do_GET(self):
                self._handle_request()

            def do_HEAD(self):
                self._handle_request()

            def do_POST(self):
                path_only = self.path.split("?", 1)[0]
                if path_only in (PROBE_PATH, f"{APP_PREFIX}{PROBE_PATH}"):
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    if length > 0:
                        self.rfile.read(min(length, 65536))
                    self._serve_probe()
                    return
                self._record(404)
                self.send_error(404, "Not found")

            def log_message(self, format, *args):
                pass

        primary = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = primary.server_address[1]
        self._servers.append(primary)
        threading.Thread(target=primary.serve_forever, daemon=True).start()

        try:
            ipv6_srv = _IPv6ThreadingHTTPServer(("::1", self.port), Handler)
            self._servers.append(ipv6_srv)
            threading.Thread(target=ipv6_srv.serve_forever, daemon=True).start()
        except OSError:
            pass

        self.origin = f"http://127.0.0.1:{self.port}"
        self.app_base_url = f"{self.origin}{APP_PREFIX}"

        candidate_cross = f"http://localhost:{self.port}{PROBE_PATH}"
        if self._probe_reachable(candidate_cross):
            self.cross_origin = f"http://localhost:{self.port}"
            self.cross_origin_probe_url = candidate_cross
        else:
            secondary = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            sec_port = secondary.server_address[1]
            self._servers.append(secondary)
            threading.Thread(target=secondary.serve_forever, daemon=True).start()
            self.cross_origin = f"http://127.0.0.1:{sec_port}"
            self.cross_origin_probe_url = f"{self.cross_origin}{PROBE_PATH}"

    @staticmethod
    def _probe_reachable(url: str) -> bool:
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _record_hit(self, host: str, method: str, path: str, status: int) -> None:
        with self._lock:
            self._hits.append(ServerHit(time.monotonic(), host, method, path, status))

    def hit_count(self) -> int:
        with self._lock:
            return len(self._hits)

    def hits_since(self, index: int) -> list[ServerHit]:
        with self._lock:
            return list(self._hits[index:])

    def recent_hits(self, limit: int = 50) -> list[dict]:
        with self._lock:
            tail = self._hits[-limit:]
        return [
            {"host": h.host, "method": h.method, "path": h.path, "status": h.status}
            for h in tail
        ]

    def set_sw_suffix_override(self, suffix: str | None) -> None:
        with self._lock:
            self._sw_suffix_override = suffix

    def get_sw_suffix_override(self) -> str | None:
        with self._lock:
            return self._sw_suffix_override

    def find_offline_leaks(self, start_index: int) -> list[ServerHit]:
        """Return any server hits recorded since start_index that are NOT allowlisted
        browser-internal fetches (sw.js update checks, manifest, or icons)."""
        leaks: list[ServerHit] = []
        allowed_exact = {
            f"{APP_PREFIX}/sw.js",
            f"{APP_PREFIX}/manifest.webmanifest",
            "/favicon.ico",
        }
        icon_prefix = f"{APP_PREFIX}/icons/"
        cross_host = urllib.parse.urlparse(self.cross_origin).netloc.lower()
        for hit in self.hits_since(start_index):
            path_only = hit.path.split("?", 1)[0]
            if hit.host.lower() == cross_host:
                leaks.append(hit)
                continue
            if hit.method == "GET" and (
                path_only in allowed_exact or path_only.startswith(icon_prefix) or path_only.endswith(".ico")
            ):
                continue
            leaks.append(hit)
        return leaks

    def close(self) -> None:
        for srv in self._servers:
            srv.shutdown()
            srv.server_close()


def http_get_url(url: str) -> tuple[int, str, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", "") if exc.headers else "", b""


def http_get(base_url: str, rel_path: str) -> tuple[int, str, bytes]:
    cleaned = rel_path.removeprefix("./").lstrip("/")
    return http_get_url(f"{base_url}/{cleaned}")


# ---------------------------------------------------------------------------
# Static checks
# ---------------------------------------------------------------------------


def _resolve_rel_js(root: Path, base_dir: Path, spec: str) -> Path | None:
    target = (base_dir / spec).resolve()
    if target != root and root not in target.parents:
        return None
    return target


def check_module_imports(
    dist_dir: Path,
    base_url: str,
    core_set: set[str],
    collector: HtmlValidator,
) -> int:
    """Walk the reachable JS import graph from index.html.

    Reachable import failures (missing file, bad HTTP/MIME, missing from CORE_ASSETS)
    are fatal. Unreachable *.js files in dist/ are also scanned, with mismatches
    emitted as warnings.
    """
    root = dist_dir.resolve()
    queue: deque[Path] = deque()
    reachable: set[Path] = set()
    checked = 0

    def enqueue(target: Path, importer_label: str, spec: str) -> None:
        nonlocal checked
        if target != root and root not in target.parents:
            raise AssertionError(f"{importer_label} imports {spec} outside dist/")
        rel = target.relative_to(root).as_posix()
        assert target.is_file(), f"{importer_label} imports {spec}, but {rel} is missing from dist/"
        st, ct, _ = http_get(base_url, rel)
        assert st == 200 and "javascript" in ct, f"{importer_label} imports {spec}: {rel} HTTP {st} ({ct})"
        assert f"./{rel}" in core_set, f"./{rel} (imported by {importer_label}) missing from CORE_ASSETS"
        checked += 1
        if target not in reachable:
            reachable.add(target)
            queue.append(target)

    for src in collector.module_srcs:
        if src.startswith("./") or src.startswith("../"):
            enqueue((root / src).resolve(), "index.html (<script type=module>)", src)
    for href in collector.modulepreloads:
        if (href.startswith("./") or href.startswith("../")) and (href.endswith(".js") or href.endswith(".mjs")):
            enqueue((root / href).resolve(), "index.html (<link rel=modulepreload>)", href)
    for script_body in collector.inline_module_scripts:
        for spec in sorted(extract_relative_js_imports(script_body)):
            enqueue((root / spec).resolve(), "index.html (inline module)", spec)

    while queue:
        js_path = queue.popleft()
        if js_path.is_symlink():
            continue
        text = js_path.read_text(encoding="utf-8", errors="replace")
        importer = js_path.relative_to(root).as_posix()
        for spec in sorted(extract_relative_js_imports(text)):
            enqueue((js_path.parent / spec).resolve(), importer, spec)

    all_js = sorted(set(root.rglob("*.js")) | set(root.rglob("*.mjs")))
    for js_path in all_js:
        if js_path.name == "sw.js" or js_path.is_symlink() or js_path in reachable:
            continue
        text = js_path.read_text(encoding="utf-8", errors="replace")
        importer = js_path.relative_to(root).as_posix()
        for spec in sorted(extract_relative_js_imports(text)):
            target = _resolve_rel_js(root, js_path.parent, spec)
            if target is None:
                emit_warning(f"Unreachable JS {importer} imports {spec} outside dist/")
                continue
            rel = target.relative_to(root).as_posix()
            if not target.is_file():
                emit_warning(f"Unreachable JS {importer} imports missing {rel}")
                continue
            st, ct, _ = http_get(base_url, rel)
            if st != 200 or "javascript" not in ct:
                emit_warning(f"Unreachable JS {importer} imports {rel}: HTTP {st} ({ct})")
            elif f"./{rel}" not in core_set:
                emit_warning(f"Unreachable JS {importer} imports ./{rel} which is not in CORE_ASSETS")

    return checked


def verify_sri(data: bytes, integrity: str, target: str) -> None:
    matched = False
    for token in integrity.split():
        if "-" not in token:
            continue
        algo, expected_b64 = token.split("-", 1)
        hasher_fn = SRI_ALGORITHMS.get(algo.lower())
        if not hasher_fn:
            continue
        actual_b64 = base64.b64encode(hasher_fn(data).digest()).decode("ascii")
        if actual_b64 == expected_b64:
            matched = True
            break
    assert matched, f"SRI mismatch for {target} (expected {integrity})"


def run_static_checks(dist_dir: Path, server: SmokeTestServer) -> tuple[dict, set[str]]:
    base_url = server.app_base_url
    for name in REQUIRED_FILES:
        path = dist_dir / name
        if not path.is_file():
            raise AssertionError(f"Missing required file: {path}")

    # Confirm subpath isolation: paths outside /WebWordCraft/ must return 404.
    for outside in ("/index.html", "/sw.js"):
        st_out, _, _ = http_get_url(f"{server.origin}{outside}")
        assert st_out == 404, f"Expected 404 outside {APP_PREFIX}/ for {outside}, got HTTP {st_out}"

    build_info = json.loads((dist_dir / "build-info.json").read_text(encoding="utf-8"))
    register_script = build_info.get("register_script", "./pwa-register.js")
    reg_file = dist_dir / register_script.removeprefix("./")
    if not reg_file.is_file():
        raise AssertionError(f"Missing register script: {reg_file}")

    status, _, html_bytes = http_get(base_url, "index.html")
    assert status == 200, f"index.html returned HTTP {status}"
    collector = HtmlValidator(register_script)
    collector.feed(html_bytes.decode("utf-8"))
    assert collector.has_manifest, "manifest link missing from index.html"
    assert collector.has_register_script, f"{register_script} script missing from index.html"
    assert collector.offline_lock_order is not None, "#wordcraft-offline-lock script missing from <head>"
    if collector.charset_order is not None:
        assert collector.charset_order < collector.offline_lock_order, (
            "<meta charset> must appear before #wordcraft-offline-lock"
        )
    if collector.first_module_order is not None:
        assert collector.offline_lock_order < collector.first_module_order, (
            "#wordcraft-offline-lock must appear before upstream <script type=module>"
        )
    assert collector.splash_total_count == 1 and collector.splash_in_body_count == 1, (
        f"Expected #wordcraft-splash once inside <body>, got total={collector.splash_total_count}, "
        f"in_body={collector.splash_in_body_count}"
    )
    assert collector.items, "Expected at least one SRI integrity attribute in index.html"

    checked_register_sri = False
    for target, integrity in collector.items:
        st, _, data = http_get(base_url, target)
        assert st == 200, f"{target} returned HTTP {st}"
        verify_sri(data, integrity, target)
        if target == register_script:
            checked_register_sri = True
    assert checked_register_sri, f"{register_script} is missing an SRI integrity attribute"

    st, ct, manifest_bytes = http_get(base_url, "manifest.webmanifest")
    assert st == 200 and "manifest+json" in ct, f"manifest HTTP {st} ({ct})"
    manifest = json.loads(manifest_bytes)
    assert manifest.get("icons"), "manifest has no icons"
    for icon in manifest["icons"]:
        st_i, ct_i, _ = http_get(base_url, icon["src"])
        assert st_i == 200 and "image/png" in ct_i, f"icon {icon['src']} HTTP {st_i} ({ct_i})"

    st, ct, sw_bytes = http_get(base_url, "sw.js")
    assert st == 200 and "javascript" in ct, f"sw.js HTTP {st} ({ct})"
    sw = sw_bytes.decode("utf-8")

    m_core = re.search(r"const CORE_ASSETS = (\[.*?\]);", sw, re.S)
    assert m_core, "CORE_ASSETS missing from sw.js"
    core_assets = json.loads(m_core.group(1))
    core_set = set(core_assets)
    wasm_count = 0
    for asset in core_assets:
        st_a, ct_a, data_a = http_get(base_url, asset)
        assert st_a == 200, f"{asset} returned HTTP {st_a}"
        if asset.endswith(".wasm"):
            wasm_count += 1
            assert "application/wasm" in ct_a, f"{asset} served with wrong MIME type {ct_a}"
            assert data_a[:4] == b"\x00asm", f"{asset} missing WASM magic header"
    assert wasm_count >= 1, "Expected at least one .wasm asset in CORE_ASSETS"

    import_count = check_module_imports(dist_dir, base_url, core_set, collector)

    # Files with stable names must be precached and pinned to this build's SHA-256.
    m_unhashed = re.search(r"const UNHASHED_CORE_HASHES = (\{.*?\});", sw, re.S)
    assert m_unhashed, "UNHASHED_CORE_HASHES missing from sw.js"
    unhashed = json.loads(m_unhashed.group(1))
    for rel in ("./index.html", "./manifest.webmanifest"):
        assert rel in core_set, f"{rel} missing from CORE_ASSETS"
        assert rel in unhashed, f"{rel} missing from UNHASHED_CORE_HASHES"
    for rel, expected_sha in unhashed.items():
        st_u, _, data_u = http_get(base_url, rel)
        assert st_u == 200, f"{rel} returned HTTP {st_u}"
        assert hashlib.sha256(data_u).hexdigest() == expected_sha, f"SHA-256 mismatch for {rel}"

    print(
        f"[OK] Static, MIME, SRI, WASM, and reachable module-import checks passed for WordCraft "
        f"v{build_info['version']} ({build_info['core_assets_count']} core assets, "
        f"{wasm_count} wasm, {import_count} reachable imports)"
    )
    return build_info, core_set


# ---------------------------------------------------------------------------
# Unified WASM-scaled timeout budget
# ---------------------------------------------------------------------------


@dataclass
class TimeBudget:
    wasm_mib: float
    base_ms: int
    boot_ms: int
    canvas_ms: int
    splash_ms: int
    open_doc_s: float
    sw_ready_ms: int
    sw_activate_ms: int
    sw_cache_ms: int
    ui_ms: int

    @classmethod
    def compute(cls, dist_dir: Path, timeout_ms: int | None) -> "TimeBudget":
        wasm_bytes = sum(p.stat().st_size for p in dist_dir.rglob("*.wasm") if p.is_file())
        wasm_mib = wasm_bytes / (1024 * 1024)
        if timeout_ms is None:
            base_ms = min(MAX_AUTO_BASE_TIMEOUT_MS, int(round((90.0 + 3.0 * wasm_mib) * 1000)))
        else:
            base_ms = max(10_000, int(timeout_ms))
        return cls(
            wasm_mib=wasm_mib,
            base_ms=base_ms,
            boot_ms=base_ms,
            canvas_ms=max(15_000, int(base_ms * 0.25)),
            splash_ms=max(10_000, int(base_ms * 0.20)),
            open_doc_s=max(25.0, (base_ms / 1000.0) * 0.35),
            sw_ready_ms=max(45_000, int(base_ms * 0.65)),
            sw_activate_ms=max(15_000, int(base_ms * 0.25)),
            sw_cache_ms=max(45_000, int(base_ms * 0.60)),
            ui_ms=max(15_000, int(base_ms * 0.20)),
        )


# ---------------------------------------------------------------------------
# Unified health monitor & diagnostics bundle
# ---------------------------------------------------------------------------



@dataclass
class BrowserMonitor:
    page: object
    server: SmokeTestServer
    core_paths: set[str]
    browser_version: str
    total_timeout_s: float
    global_deadline: float
    stage: str = "init"
    crashed: bool = False
    is_offline: bool = False
    _allow_probe_failures: int = 0
    _allow_sw_deferral: int = 0
    _canvas_fallback_warned: bool = False
    page_errors: list[tuple[str, str]] = field(default_factory=list)
    console_log: list[tuple[str, str, str]] = field(default_factory=list)
    fatal_console_errors: list[tuple[str, str]] = field(default_factory=list)
    console_warnings: list[tuple[str, str]] = field(default_factory=list)
    failed_responses: list[tuple[str, int, str]] = field(default_factory=list)
    fatal_responses: list[tuple[str, int, str]] = field(default_factory=list)
    request_failures: list[tuple[str, str, str, str]] = field(default_factory=list)
    fatal_request_failures: list[tuple[str, str, str, str]] = field(default_factory=list)
    timings: list[tuple[str, float, float]] = field(default_factory=list)

    def remaining_s(self, cap_s: float | None = None) -> float:
        rem = self.global_deadline - time.monotonic()
        if rem <= 0:
            raise AssertionError(
                f"[{self.stage}] Global smoke test deadline ({self.total_timeout_s:.0f}s) exceeded"
            )
        return rem if cap_s is None else min(cap_s, rem)

    def remaining_ms(self, cap_ms: int | None = None) -> int:
        cap_s = None if cap_ms is None else cap_ms / 1000.0
        return max(1_000, int(self.remaining_s(cap_s) * 1000))

    def attach(self) -> None:
        self.page.on("pageerror", self._on_pageerror)
        self.page.on("crash", self._on_crash)
        self.page.on("console", self._on_console)
        self.page.on("response", self._on_response)
        self.page.on("requestfailed", self._on_requestfailed)

    @contextlib.contextmanager
    def allow_probe_failures(self):
        self._allow_probe_failures += 1
        try:
            yield
        finally:
            self._allow_probe_failures -= 1

    @contextlib.contextmanager
    def allow_sw_deferral(self):
        self._allow_sw_deferral += 1
        try:
            yield
        finally:
            self._allow_sw_deferral -= 1

    @contextlib.contextmanager
    def timed_stage(self, name: str, budget_s: float):
        self.stage = name
        t0 = time.monotonic()
        try:
            yield
        finally:
            elapsed = time.monotonic() - t0
            self.timings.append((name, elapsed, budget_s))
            print(f"[TIME] {name}: {elapsed:.2f}s (budget {budget_s:.1f}s)")
            if elapsed > budget_s * 0.50:
                emit_warning(
                    f"Stage '{name}' took {elapsed:.1f}s (>50% of {budget_s:.1f}s budget)",
                    title="Slow smoke stage",
                )

    def _is_critical_url(self, url: str) -> bool:
        parsed = urllib.parse.urlparse(url)
        if f"{parsed.scheme}://{parsed.netloc}" != self.server.origin:
            return False
        path = parsed.path
        if not path.startswith(f"{APP_PREFIX}/"):
            return False
        if path == f"{APP_PREFIX}/sw.js" and (self.is_offline or self._allow_sw_deferral > 0):
            return False
        if path in self.core_paths:
            return True
        if path.endswith((".js", ".mjs", ".wasm")):
            return True
        return False

    def _on_pageerror(self, err) -> None:
        self.page_errors.append((self.stage, str(err)))

    def _on_crash(self, _page=None) -> None:
        self.crashed = True

    def _on_console(self, msg) -> None:
        text = msg.text
        mtype = msg.type
        self.console_log.append((self.stage, mtype, text))
        if mtype != "error":
            return
        if FATAL_CONSOLE_RE.search(text):
            self.fatal_console_errors.append((self.stage, text))
            return
        if self._allow_probe_failures > 0:
            return
        if self.is_offline and (
            "ERR_INTERNET_DISCONNECTED" in text
            or ("Failed to update a ServiceWorker" in text and "sw.js" in text)
        ):
            return
        if self._allow_sw_deferral > 0 and (
            "Offline-only mode active: update deferred" in text
            or "Failed to update a ServiceWorker" in text
        ):
            return
        self.console_warnings.append((self.stage, text))
        emit_warning(f"[{self.stage}] console.error: {text}", title="Console error (non-fatal)")

    def _on_response(self, resp) -> None:
        if resp.status < 400:
            return
        url = resp.url
        self.failed_responses.append((self.stage, resp.status, url))
        if self._is_critical_url(url):
            self.fatal_responses.append((self.stage, resp.status, url))
        elif (
            url.startswith(self.server.origin)
            and self._allow_probe_failures == 0
            and PROBE_PATH not in url
        ):
            emit_warning(f"[{self.stage}] Non-critical HTTP {resp.status} for {url}", title="Non-critical HTTP error")

    def _on_requestfailed(self, req) -> None:
        url = req.url
        failure = str(req.failure or "unknown")
        self.request_failures.append((self.stage, req.method, url, failure))
        if self._allow_probe_failures > 0 or PROBE_PATH in url:
            return
        if self._is_critical_url(url):
            self.fatal_request_failures.append((self.stage, req.method, url, failure))
        elif url.startswith(self.server.origin):
            if self.is_offline and url.endswith("/sw.js"):
                return
            if self._allow_sw_deferral > 0 and url.endswith("/sw.js"):
                return
            emit_warning(
                f"[{self.stage}] Non-critical requestfailed: {req.method} {url} ({failure})",
                title="Non-critical request failure",
            )

    def health(self, stage: str | None = None) -> None:
        """Unified health gate: called inside every wait/poll loop and at every stage end."""
        st = stage or self.stage
        if time.monotonic() >= self.global_deadline:
            raise AssertionError(
                f"[{st}] Global smoke test deadline ({self.total_timeout_s:.0f}s) exceeded"
            )
        if self.crashed:
            raise AssertionError(f"[{st}] Chromium renderer process crashed")
        if self.page_errors:
            raise AssertionError(f"[{st}] Uncaught page error(s): {self.page_errors}")
        if self.fatal_console_errors:
            raise AssertionError(f"[{st}] Fatal console message(s): {self.fatal_console_errors}")
        if self.fatal_responses:
            raise AssertionError(f"[{st}] Critical HTTP error(s): {self.fatal_responses}")
        if self.fatal_request_failures:
            raise AssertionError(f"[{st}] Critical request failure(s): {self.fatal_request_failures}")

    def dump_diagnostics(
        self,
        artifacts_dir: Path,
        error: BaseException,
        *,
        emit_annotations: bool = True,
    ) -> None:
        """Best-effort capture of failure diagnostics & screenshot without masking error."""
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        diag: dict[str, object] = {
            "stage": self.stage,
            "error_type": type(error).__name__,
            "error": str(error),
            "browser_version": self.browser_version,
            "crashed": self.crashed,
            "timings": [
                {"stage": s, "elapsed_s": round(e, 2), "budget_s": round(b, 1)}
                for s, e, b in self.timings
            ],
            "page_errors": [{"stage": s, "error": e} for s, e in self.page_errors],
            "fatal_console_errors": [{"stage": s, "text": t} for s, t in self.fatal_console_errors],
            "console_warnings": [{"stage": s, "text": t} for s, t in self.console_warnings],
            "failed_responses": [
                {"stage": s, "status": code, "url": u} for s, code, u in self.failed_responses
            ],
            "request_failures": [
                {"stage": s, "method": m, "url": u, "failure": f}
                for s, m, u, f in self.request_failures
            ],
            "console_tail": [
                f"[{s}][{t}] {txt}" for s, t, txt in self.console_log[-200:]
            ],
            "recent_server_hits": self.server.recent_hits(60),
        }

        try:
            self.page.set_default_timeout(4000)
        except Exception:
            pass

        try:
            self.page.screenshot(path=str(artifacts_dir / "failure.png"), timeout=5000)
            diag["screenshot"] = "failure.png"
        except Exception as exc:
            diag["screenshot_error"] = str(exc)

        try:
            dom_state = self.page.evaluate(
                """() => {
                    const loadingEl = document.getElementById('wordcraft_loading');
                    const splashEl = document.getElementById('wordcraft-splash');
                    const splashStatus = document.getElementById('wordcraft-splash-status');
                    const pill = document.getElementById('wordcraft-net-pill');
                    const toast = document.getElementById('wordcraft-pwa-toast');
                    return {
                        url: window.location.href,
                        title: document.title,
                        loadingText: loadingEl ? loadingEl.textContent.trim() : null,
                        splashPresent: Boolean(splashEl),
                        splashStatus: splashStatus ? splashStatus.textContent.trim() : null,
                        pillMode: pill ? pill.dataset.mode : null,
                        pillChecked: pill ? pill.getAttribute('aria-checked') : null,
                        toastPresent: Boolean(toast),
                    };
                }"""
            )
            diag["dom"] = dom_state
        except Exception as exc:
            diag["dom_error"] = str(exc)

        try:
            sw_state = self.page.evaluate(
                """async () => {
                    const work = async () => {
                        if (!('serviceWorker' in navigator)) return { supported: false };
                        const reg = await navigator.serviceWorker.getRegistration('./');
                        const keys = await caches.keys();
                        const counts = {};
                        for (const k of keys) {
                            const c = await caches.open(k);
                            counts[k] = (await c.keys()).length;
                        }
                        return {
                            controlled: Boolean(navigator.serviceWorker.controller),
                            active: reg && reg.active ? reg.active.state : null,
                            waiting: reg && reg.waiting ? reg.waiting.state : null,
                            installing: reg && reg.installing ? reg.installing.state : null,
                            caches: counts,
                        };
                    };
                    return await Promise.race([
                        work(),
                        new Promise((resolve) => setTimeout(() => resolve({ timedOut: true }), 3000)),
                    ]);
                }"""
            )
            diag["sw"] = sw_state
        except Exception as exc:
            diag["sw_error"] = str(exc)

        try:
            (artifacts_dir / "diagnostics.json").write_text(
                json.dumps(diag, indent=2), encoding="utf-8"
            )
        except Exception:
            pass

        try:
            lines = [
                "WordCraft Smoke Test Failure Diagnostics",
                f"Stage: {self.stage}",
                f"Error: {type(error).__name__}: {error}",
                f"Browser: {self.browser_version}",
                f"Crashed: {self.crashed}",
                "",
                "--- DOM ---",
                json.dumps(diag.get("dom", diag.get("dom_error")), indent=2),
                "",
                "--- Service Worker & Caches ---",
                json.dumps(diag.get("sw", diag.get("sw_error")), indent=2),
                "",
                "--- Timings ---",
                *[f"  {s}: {e:.2f}s / {b:.1f}s" for s, e, b in self.timings],
                "",
                "--- Page Errors ---",
                *[f"  [{s}] {e}" for s, e in self.page_errors],
                "",
                "--- Fatal Console Errors ---",
                *[f"  [{s}] {t}" for s, t in self.fatal_console_errors],
                "",
                "--- Failed Responses ---",
                *[f"  [{s}] {c} {u}" for s, c, u in self.failed_responses],
                "",
                "--- Request Failures ---",
                *[f"  [{s}] {m} {u} ({f})" for s, m, u, f in self.request_failures],
                "",
                "--- Last 200 Console Lines ---",
                *[f"  [{s}][{t}] {txt}" for s, t, txt in self.console_log[-200:]],
            ]
            (artifacts_dir / "diagnostics.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        except Exception:
            pass

        if emit_annotations:
            emit_error(f"{type(error).__name__}: {error}", title=f"Smoke test failed ({self.stage})")
            write_step_summary(
                passed=False,
                version=None,
                browser_version=self.browser_version,
                timings=self.timings,
                error=error,
                stage=self.stage,
                diag=diag,
            )


def write_step_summary(
    *,
    passed: bool,
    version: str | None,
    browser_version: str,
    timings: list[tuple[str, float, float]],
    error: BaseException | None = None,
    stage: str | None = None,
    diag: dict | None = None,
) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    try:
        lines: list[str] = []
        if passed:
            lines.append(f"### WebWordCraft Smoke Test: PASSED (v{version})")
        else:
            lines.append(f"### WebWordCraft Smoke Test: FAILED at `{stage}`")
            lines.append(f"- **Error:** `{type(error).__name__}: {error}`")
            if diag and isinstance(diag.get("dom"), dict):
                dom = diag["dom"]
                if dom.get("loadingText"):
                    lines.append(f"- **Loading text:** `{dom['loadingText']}`")
        lines.append(f"- **Browser:** `Chromium {browser_version}`")
        if timings:
            lines.append("")
            lines.append("| Stage | Elapsed | Budget |")
            lines.append("|---|---:|---:|")
            for s, e, b in timings:
                lines.append(f"| `{s}` | {e:.2f}s | {b:.1f}s |")
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Browser helpers
# ---------------------------------------------------------------------------


def launch_browser(playwright, headless: bool):
    args = [
        "--use-gl=angle",
        "--use-angle=swiftshader",
        "--enable-webgl",
        "--enable-unsafe-swiftshader",
        "--ignore-gpu-blocklist",
    ]
    if os.environ.get("PLAYWRIGHT_USE_BUNDLED") != "1" and (
        shutil.which("google-chrome") or shutil.which("google-chrome-stable")
    ):
        try:
            return playwright.chromium.launch(headless=headless, channel="chrome", args=args)
        except Exception as exc:
            print(f"[INFO] System Chrome launch failed ({exc}); falling back to Playwright Chromium")
    try:
        return playwright.chromium.launch(headless=headless, args=args)
    except Exception as exc:
        raise InfraError(f"Failed to launch Chromium: {exc}") from exc


def run_webgl2_preflight(page, browser_version: str) -> None:
    """Verify WebGL2 is functional on about:blank before loading WordCraft."""
    try:
        page.goto("about:blank", timeout=10_000)
        info = page.evaluate(
            """() => {
                const c = document.createElement('canvas');
                const gl = c.getContext('webgl2');
                if (!gl) return { ok: false, reason: 'canvas.getContext("webgl2") returned null' };
                const dbg = gl.getExtension('WEBGL_debug_renderer_info');
                return {
                    ok: true,
                    version: gl.getParameter(gl.VERSION),
                    renderer: dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER),
                };
            }"""
        )
    except Exception as exc:
        raise InfraError(f"WebGL2 preflight crashed/failed: {exc}") from exc
    if not info or not info.get("ok"):
        raise InfraError(f"WebGL2 preflight failed: {info}")
    print(f"[INFO] Browser: Chromium {browser_version} | WebGL2: {info['version']} ({info['renderer']})")


def poll_until(
    page,
    monitor: BrowserMonitor,
    predicate,
    timeout_s: float,
    interval_ms: int = 250,
    label: str = "condition",
):
    """Poll predicate() until truthy, checking monitor.health() and global deadline on every tick."""
    effective_s = monitor.remaining_s(timeout_s)
    deadline = min(time.monotonic() + effective_s, monitor.global_deadline)
    while True:
        monitor.health()
        try:
            val = predicate()
        except Exception as exc:
            msg = str(exc)
            if "Execution context was destroyed" in msg or "Cannot find context" in msg:
                val = False
            else:
                raise
        if val:
            return val
        if time.monotonic() >= deadline:
            monitor.health()
            raise AssertionError(f"[{monitor.stage}] Timed out after {effective_s:.1f}s waiting for {label}")
        page.wait_for_timeout(interval_ms)


def get_canvas_rect(page, monitor: BrowserMonitor) -> dict:
    """Locate #wordcraft_canvas or fall back to the largest visible <canvas> with a warning."""
    info = page.evaluate(
        """() => {
            const toRect = (el) => {
                const r = el.getBoundingClientRect();
                return { x: r.left, y: r.top, width: r.width, height: r.height, cw: el.width, ch: el.height };
            };
            const primary = document.getElementById('wordcraft_canvas');
            if (primary) {
                const r = toRect(primary);
                if (r.width > 0 && r.height > 0) return { found: true, fallback: false, rect: r };
            }
            let best = null;
            let bestArea = 0;
            for (const c of document.querySelectorAll('canvas')) {
                const r = toRect(c);
                const area = r.width * r.height;
                if (area > bestArea) {
                    bestArea = area;
                    best = r;
                }
            }
            if (best) return { found: true, fallback: true, rect: best };
            return { found: false, fallback: false, rect: null };
        }"""
    )
    if not info or not info["found"]:
        raise AssertionError(f"[{monitor.stage}] No sized <canvas> element found on page")
    if info["fallback"] and not monitor._canvas_fallback_warned:
        monitor._canvas_fallback_warned = True
        emit_warning(
            "#wordcraft_canvas not found; fell back to largest <canvas> element",
            title="Canvas ID fallback",
        )
    rect = info["rect"]
    vp = page.viewport_size or {"width": 1280, "height": 800}
    x = max(0.0, float(rect["x"]))
    y = max(0.0, float(rect["y"]))
    w = min(float(rect["width"]), float(vp["width"]) - x)
    h = min(float(rect["height"]), float(vp["height"]) - y)
    assert w > 0 and h > 0, f"[{monitor.stage}] Clipped canvas rect has zero area: {rect}"
    return {"x": x, "y": y, "width": w, "height": h}


def wait_for_app_ready(page, monitor: BrowserMonitor, budget: TimeBudget) -> None:
    """Wait until WordCraft removes #wordcraft_loading, sizes its canvas, and dismisses splash."""
    boot_start = time.monotonic()
    poll_until(
        page,
        monitor,
        lambda: page.evaluate("() => !document.getElementById('wordcraft_loading')"),
        timeout_s=budget.boot_ms / 1000.0,
        interval_ms=250,
        label="#wordcraft_loading removal",
    )

    def canvas_sized() -> bool:
        res = page.evaluate(
            """() => {
                const primary = document.getElementById('wordcraft_canvas');
                if (primary && primary.width > 0 && primary.height > 0 && (primary.width !== 300 || primary.height !== 150)) {
                    return 'primary';
                }
                for (const c of document.querySelectorAll('canvas')) {
                    if (c.width > 0 && c.height > 0 && (c.width !== 300 || c.height !== 150)) {
                        return 'fallback';
                    }
                }
                return null;
            }"""
        )
        if res == "fallback" and not monitor._canvas_fallback_warned:
            monitor._canvas_fallback_warned = True
            emit_warning(
                "#wordcraft_canvas not found; fell back to largest <canvas> element",
                title="Canvas ID fallback",
            )
        return bool(res)

    poll_until(
        page,
        monitor,
        canvas_sized,
        timeout_s=budget.canvas_ms / 1000.0,
        interval_ms=200,
        label="canvas resize",
    )

    poll_until(
        page,
        monitor,
        lambda: page.evaluate("() => !document.getElementById('wordcraft-splash')"),
        timeout_s=budget.splash_ms / 1000.0,
        interval_ms=200,
        label="#wordcraft-splash dismissal",
    )

    boot_elapsed = time.monotonic() - boot_start
    if boot_elapsed > SLOW_BOOT_WARN_S:
        emit_warning(
            f"[{monitor.stage}] Slow boot: {boot_elapsed:.1f}s (>{SLOW_BOOT_WARN_S:.0f}s threshold)",
            title="Slow boot",
        )


def verify_canvas_non_blank(page, monitor: BrowserMonitor, budget: TimeBudget) -> int:
    """Confirm the booted canvas renders a real multi-color UI (not a flat/blank frame)."""
    clip = get_canvas_rect(page, monitor)
    deadline = min(time.monotonic() + min(15.0, budget.canvas_ms / 1000.0), monitor.global_deadline)
    last_colors = 0
    while True:
        monitor.health()
        png_bytes = page.screenshot(clip=clip, scale="css", timeout=10_000)
        w, h, bpp, pixels = decode_png(png_bytes)
        last_colors = count_distinct_colors(w, h, bpp, pixels, sample_step=4, limit=32)
        if last_colors >= MIN_NON_BLANK_COLORS:
            return last_colors
        if time.monotonic() >= deadline:
            monitor.health()
            raise AssertionError(
                f"[{monitor.stage}] Booted canvas appears blank/flat "
                f"(only {last_colors} distinct RGB colors; expected >= {MIN_NON_BLANK_COLORS})"
            )
        page.wait_for_timeout(500)


def verify_document_opened(
    page,
    monitor: BrowserMonitor,
    stage_color: tuple[int, int, int],
    budget: TimeBudget,
    save_full_screenshot: Path | None = None,
) -> dict:
    """Drop a generated solid-color DOCX document of stage_color onto the canvas and verify via pixels.

    1. Assert <=1% of min_matches pixels match stage_color before the drop (guards against stale state).
    2. Dispatch dragenter/dragover/drop on #wordcraft_canvas (or largest <canvas> fallback).
    3. Poll a clipped CSS screenshot every ~1s while jiggling mouse over the canvas and
       calling monitor.health() on every iteration, until (after - before) >= 20% of the
       viewport's pixels match stage_color within +-10 per channel.
    """
    open_start = time.monotonic()
    clip = get_canvas_rect(page, monitor)

    monitor.health()
    before_png = page.screenshot(clip=clip, scale="css", timeout=10_000)
    bw, bh, bpp_b, pixels_b = decode_png(before_png)
    min_matches = int(bw * bh * MIN_DOC_MATCH_RATIO)
    max_before_matches = int(min_matches * 0.01)
    before_matches = count_color_matches(bpp_b, pixels_b, stage_color, tol=COLOR_TOLERANCE)
    assert before_matches <= max_before_matches, (
        f"[{monitor.stage}] Stale state detected: {before_matches} pixel(s) already match "
        f"stage color #{stage_color[0]:02X}{stage_color[1]:02X}{stage_color[2]:02X} before drop "
        f"(max allowed {max_before_matches})"
    )

    doc_b64 = base64.b64encode(make_test_document(stage_color)).decode("ascii")
    drop_info = page.evaluate(
        """([b64, name, mime]) => {
            const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
            const file = new File([bytes], name, { type: mime });
            const dt = new DataTransfer();
            dt.items.add(file);
            let target = document.getElementById('wordcraft_canvas');
            let usedFallback = false;
            if (!target) {
                let bestArea = 0;
                for (const c of document.querySelectorAll('canvas')) {
                    const r = c.getBoundingClientRect();
                    const area = r.width * r.height;
                    if (area > bestArea) {
                        bestArea = area;
                        target = c;
                    }
                }
                usedFallback = Boolean(target);
            }
            if (!target) return { ok: false, usedFallback: false };
            const rect = target.getBoundingClientRect();
            const init = {
                dataTransfer: dt,
                bubbles: true,
                cancelable: true,
                clientX: rect.left + rect.width / 2,
                clientY: rect.top + rect.height / 2,
            };
            for (const type of ['dragenter', 'dragover', 'drop']) {
                target.dispatchEvent(new DragEvent(type, init));
            }
            return { ok: true, usedFallback };
        }""",
        [doc_b64, TEST_DOC_NAME, TEST_DOC_MIME],
    )
    assert drop_info and drop_info["ok"], f"[{monitor.stage}] Could not locate canvas for drop"
    if drop_info["usedFallback"] and not monitor._canvas_fallback_warned:
        monitor._canvas_fallback_warned = True
        emit_warning(
            "#wordcraft_canvas not found during drop; fell back to largest <canvas>",
            title="Canvas ID fallback",
        )

    cx = clip["x"] + clip["width"] / 2.0
    cy = clip["y"] + clip["height"] / 2.0
    effective_open_s = monitor.remaining_s(budget.open_doc_s)
    deadline = min(time.monotonic() + effective_open_s, monitor.global_deadline)
    iteration = 0
    last_matches = 0
    while True:
        tick_start = time.monotonic()
        monitor.health()
        offset = 10 if (iteration % 2 == 0) else -10
        page.mouse.move(cx + offset, cy + offset)
        iteration += 1

        shot = page.screenshot(clip=clip, scale="css", timeout=10_000)
        _, _, bpp, pixels = decode_png(shot)
        last_matches = count_color_matches(bpp, pixels, stage_color, tol=COLOR_TOLERANCE)
        if (last_matches - before_matches) >= min_matches:
            break
        if time.monotonic() >= deadline:
            monitor.health()
            raise AssertionError(
                f"[{monitor.stage}] Dropped {TEST_DOC_NAME} "
                f"(#{stage_color[0]:02X}{stage_color[1]:02X}{stage_color[2]:02X}) did not render on canvas "
                f"within {effective_open_s:.1f}s "
                f"(after={last_matches} px, before={before_matches} px; needed delta >= {min_matches} px)"
            )
        elapsed_tick = time.monotonic() - tick_start
        sleep_ms = max(100, int((1.0 - elapsed_tick) * 1000))
        page.wait_for_timeout(sleep_ms)

    open_elapsed = time.monotonic() - open_start
    if open_elapsed > SLOW_OPEN_WARN_S:
        emit_warning(
            f"[{monitor.stage}] Slow document open: {open_elapsed:.1f}s (>{SLOW_OPEN_WARN_S:.0f}s threshold)",
            title="Slow document open",
        )

    if save_full_screenshot is not None:
        save_full_screenshot.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(save_full_screenshot), timeout=10_000)

    return {
        "color": f"#{stage_color[0]:02X}{stage_color[1]:02X}{stage_color[2]:02X}",
        "matched_px": last_matches,
        "before_px": before_matches,
        "min_px": min_matches,
    }


def read_sw_and_caches(page) -> dict:
    return page.evaluate(
        """async () => {
            const reg = await navigator.serviceWorker.getRegistration('./');
            const keys = await caches.keys();
            const counts = {};
            for (const k of keys) {
                const c = await caches.open(k);
                counts[k] = (await c.keys()).length;
            }
            return {
                activeState: reg && reg.active ? reg.active.state : null,
                waitingState: reg && reg.waiting ? reg.waiting.state : null,
                installingState: reg && reg.installing ? reg.installing.state : null,
                controlled: Boolean(navigator.serviceWorker.controller),
                caches: counts,
            };
        }"""
    )


def find_core_caches(caches_map: dict[str, int], suffix: str) -> list[tuple[str, int]]:
    return [
        (k, cnt)
        for k, cnt in caches_map.items()
        if k.startswith("wordcraft-") and k.endswith(f"-{suffix}")
    ]


# ---------------------------------------------------------------------------
# Main browser test suite (with single retry on InfraError only)
# ---------------------------------------------------------------------------


def _run_browser_checks_once(
    dist_dir: Path,
    server: SmokeTestServer,
    build_info: dict,
    core_set: set[str],
    budget: TimeBudget,
    artifacts_dir: Path,
    total_timeout_s: float,
    attempt: int,
) -> tuple[str, list[tuple[str, float, float]]]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise SystemExit(
            "error: playwright is not installed (pip install -r requirements-test.txt). "
            "Pass --skip-browser to run static checks only."
        ) from exc

    app_url = f"{server.app_base_url}/"
    core_paths = {f"{APP_PREFIX}/{asset.removeprefix('./')}" for asset in core_set}
    expected_suffix = build_info["core_cache_suffix"]
    expected_count = build_info["core_assets_count"]
    manifest_size = (dist_dir / "manifest.webmanifest").stat().st_size
    global_deadline = time.monotonic() + total_timeout_s

    with sync_playwright() as p:
        browser = None
        monitor: BrowserMonitor | None = None
        try:
            browser = launch_browser(p, headless=True)
            browser_version = browser.version
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()

            run_webgl2_preflight(page, browser_version)

            monitor = BrowserMonitor(
                page=page,
                server=server,
                core_paths=core_paths,
                browser_version=browser_version,
                total_timeout_s=total_timeout_s,
                global_deadline=global_deadline,
            )
            monitor.attach()

            # ----------------------------------------------------------------
            # Stage 1: Online boot, non-blank canvas, pixel-verified doc open
            # ----------------------------------------------------------------
            with monitor.timed_stage(
                "online-boot",
                budget_s=min(
                    total_timeout_s,
                    (budget.boot_ms + budget.canvas_ms + budget.splash_ms) / 1000.0 + budget.open_doc_s,
                ),
            ):
                print(f"[1/5] Booting WordCraft WASM under {APP_PREFIX}/ and opening generated {TEST_DOC_NAME}...")
                page.goto(app_url, wait_until="domcontentloaded", timeout=monitor.remaining_ms(budget.boot_ms))
                wait_for_app_ready(page, monitor, budget)
                distinct_colors = verify_canvas_non_blank(page, monitor, budget)
                open_res = verify_document_opened(
                    page,
                    monitor,
                    STAGE_COLORS["online"],
                    budget,
                    save_full_screenshot=artifacts_dir / "online-opened.png",
                )
                monitor.health("online-boot")
                print(
                    f"[OK] Online boot ready ({distinct_colors}+ canvas colors), pixel-verified "
                    f"{open_res['color']} ({open_res['matched_px']} px >= {open_res['min_px']})"
                )

            # ----------------------------------------------------------------
            # Stage 2: Service Worker activation & full core precache
            # ----------------------------------------------------------------
            with monitor.timed_stage(
                "sw-precache",
                budget_s=min(
                    total_timeout_s,
                    (budget.sw_ready_ms + budget.sw_activate_ms + budget.sw_cache_ms) / 1000.0,
                ),
            ):
                print("[2/5] Waiting for Service Worker activation and full core precache...")
                js_ready_ms = monitor.remaining_ms(budget.sw_ready_ms)
                js_activate_ms = monitor.remaining_ms(budget.sw_activate_ms)
                js_cache_ms = monitor.remaining_ms(budget.sw_cache_ms)
                sw_info = page.evaluate(
                    """async ([coreSuffix, coreCount, readyMs, activateMs, cacheMs]) => {
                        const withTimeout = (promise, ms, label) =>
                            Promise.race([
                                promise,
                                new Promise((_, reject) =>
                                    setTimeout(() => reject(new Error(label + ' timed out after ' + ms + 'ms')), ms)
                                ),
                            ]);
                        const reg = await withTimeout(navigator.serviceWorker.ready, readyMs, 'serviceWorker.ready');
                        if (reg.active && reg.active.state !== 'activated') {
                            await withTimeout(
                                new Promise((resolve) => {
                                    const sw = reg.active;
                                    const onState = () => {
                                        if (sw.state === 'activated' || sw.state === 'redundant') {
                                            sw.removeEventListener('statechange', onState);
                                            resolve();
                                        }
                                    };
                                    sw.addEventListener('statechange', onState);
                                    onState();
                                }),
                                activateMs,
                                'serviceWorker activation'
                            );
                        }
                        const deadline = Date.now() + cacheMs;
                        const readCaches = async () => {
                            const keys = await caches.keys();
                            const counts = {};
                            for (const k of keys) {
                                const c = await caches.open(k);
                                counts[k] = (await c.keys()).length;
                            }
                            return counts;
                        };
                        let counts = await readCaches();
                        while (Date.now() < deadline) {
                            const ready = Object.entries(counts).some(
                                ([k, n]) => k.startsWith('wordcraft-') && k.endsWith('-' + coreSuffix) && n === coreCount
                            );
                            if (ready && navigator.serviceWorker.controller) break;
                            await new Promise((r) => setTimeout(r, 250));
                            counts = await readCaches();
                        }
                        return {
                            activeState: reg.active ? reg.active.state : null,
                            controlled: Boolean(navigator.serviceWorker.controller),
                            caches: counts,
                        };
                    }""",
                    [expected_suffix, expected_count, js_ready_ms, js_activate_ms, js_cache_ms],
                )
                assert sw_info["activeState"] == "activated", f"SW not activated: {sw_info}"
                assert sw_info["controlled"], f"Page is not controlled by the Service Worker: {sw_info}"
                matching = find_core_caches(sw_info["caches"], expected_suffix)
                assert matching, f"Expected cache ending with -{expected_suffix} in {sw_info['caches']}"
                cache_name, cached_count = matching[0]
                assert cached_count == expected_count, (
                    f"Expected {expected_count} cached files in {cache_name}, got {cached_count}"
                )
                monitor.health("sw-precache")
                print(f"[OK] Service Worker active and controlling; {cache_name} ({cached_count} assets) ready")

            # ----------------------------------------------------------------
            # Stage 3: Full offline reload + pixel-verified doc open
            # ----------------------------------------------------------------
            with monitor.timed_stage(
                "offline-boot",
                budget_s=min(
                    total_timeout_s,
                    (budget.boot_ms + budget.canvas_ms + budget.splash_ms) / 1000.0 + budget.open_doc_s,
                ),
            ):
                print(f"[3/5] Switching offline, reloading from Service Worker cache, and opening {TEST_DOC_NAME}...")
                monitor.is_offline = True
                context.set_offline(True)
                page.goto(app_url, wait_until="domcontentloaded", timeout=monitor.remaining_ms(budget.boot_ms))
                wait_for_app_ready(page, monitor, budget)
                verify_canvas_non_blank(page, monitor, budget)
                open_res = verify_document_opened(page, monitor, STAGE_COLORS["offline"], budget)

                offline_manifest = page.evaluate(
                    """async () => {
                        const r = await fetch('./manifest.webmanifest', { cache: 'no-cache' });
                        return { status: r.status, size: (await r.arrayBuffer()).byteLength };
                    }"""
                )
                assert offline_manifest == {"status": 200, "size": manifest_size}, (
                    f"Offline fetch of manifest.webmanifest mismatch: {offline_manifest} (expected size {manifest_size})"
                )
                monitor.health("offline-boot")
                print(
                    f"[OK] Offline reload booted from cache and pixel-verified "
                    f"{open_res['color']} ({open_res['matched_px']} px)"
                )

            # ----------------------------------------------------------------
            # Stage 4: Offline-only toggle, local cross-origin probe, server leak check,
            # cold SW restart, reload persistence, unlock, and pill drag persistence
            # ----------------------------------------------------------------
            with monitor.timed_stage(
                "offline-only",
                budget_s=min(
                    total_timeout_s,
                    (budget.boot_ms * 3 + budget.ui_ms * 4) / 1000.0 + budget.open_doc_s,
                ),
            ):
                print("[4/5] Testing Offline-only toggle, cross-origin probe, server leak check, and pill drag...")
                context.set_offline(False)
                monitor.is_offline = False
                page.goto(app_url, wait_until="domcontentloaded", timeout=monitor.remaining_ms(budget.boot_ms))
                wait_for_app_ready(page, monitor, budget)
                verify_canvas_non_blank(page, monitor, budget)

                pre_cross_hits = server.hit_count()
                unblocked_cross = page.evaluate(
                    """async (url) => {
                        try {
                            await fetch(url, { mode: 'no-cors' });
                            return true;
                        } catch {
                            return false;
                        }
                    }""",
                    server.cross_origin_probe_url,
                )
                assert unblocked_cross, (
                    f"Cross-origin probe {server.cross_origin_probe_url} failed while online (unblocked)"
                )
                assert any(
                    PROBE_PATH in h.path and h.status == 200 for h in server.hits_since(pre_cross_hits)
                ), f"Expected 200 hit for cross-origin probe {server.cross_origin_probe_url} while online"

                poll_until(
                    page,
                    monitor,
                    lambda: page.evaluate(
                        "() => { const b = document.getElementById('wordcraft-net-pill'); "
                        "return Boolean(b && b.getAttribute('aria-disabled') === 'false'); }"
                    ),
                    timeout_s=budget.ui_ms / 1000.0,
                    label="#wordcraft-net-pill enabled",
                )
                page.click("#wordcraft-net-pill")
                poll_until(
                    page,
                    monitor,
                    lambda: page.evaluate(
                        "() => document.getElementById('wordcraft-net-pill')?.getAttribute('aria-checked') === 'true'"
                    ),
                    timeout_s=budget.ui_ms / 1000.0,
                    label="#wordcraft-net-pill checked",
                )

                page.wait_for_timeout(300)
                offline_hit_start = server.hit_count()

                with monitor.allow_probe_failures():
                    lock_probe = page.evaluate(
                        """async ([probePath, crossUrl]) => {
                            const probe = '.' + probePath;
                            const blocked = {};
                            for (const [label, fn] of [
                                ['uncached_get', () => fetch(probe)],
                                ['uncached_post', () => fetch(probe, { method: 'POST', body: 'x' })],
                                ['cross_origin_no_cors', () => fetch(crossUrl, { mode: 'no-cors' })],
                            ]) {
                                try {
                                    await fn();
                                    blocked[label] = false;
                                } catch {
                                    blocked[label] = true;
                                }
                            }
                            try {
                                new WebSocket('wss://localhost/');
                                blocked.websocket = false;
                            } catch {
                                blocked.websocket = true;
                            }
                            blocked.sendBeacon = navigator.sendBeacon ? navigator.sendBeacon(probe, 'x') === false : true;
                            const cachedResp = await fetch('./manifest.webmanifest', { cache: 'no-cache' });
                            return {
                                blocked,
                                cachedStatus: cachedResp.status,
                                cachedSize: (await cachedResp.arrayBuffer()).byteLength,
                            };
                        }""",
                        [PROBE_PATH, server.cross_origin_probe_url],
                    )
                assert all(lock_probe["blocked"].values()), f"Expected all network calls blocked: {lock_probe}"
                assert lock_probe["cachedStatus"] == 200 and lock_probe["cachedSize"] == manifest_size, (
                    f"Cached core asset failed in Offline-only mode: {lock_probe}"
                )
                monitor.health("offline-only")

                cdp = context.new_cdp_session(page)
                cdp.send("ServiceWorker.enable")
                cdp.send("ServiceWorker.stopAllWorkers")
                with monitor.allow_probe_failures():
                    cold_blocked = page.evaluate(
                        """async (probePath) => {
                            try {
                                await fetch('.' + probePath);
                                return false;
                            } catch {
                                return true;
                            }
                        }""",
                        PROBE_PATH,
                    )
                assert cold_blocked, "Cold-restarted Service Worker failed to block uncached fetch in Offline-only mode"
                monitor.health("offline-only")

                page.goto(app_url, wait_until="domcontentloaded", timeout=monitor.remaining_ms(budget.boot_ms))
                wait_for_app_ready(page, monitor, budget)
                verify_canvas_non_blank(page, monitor, budget)
                with monitor.allow_probe_failures():
                    persisted = page.evaluate(
                        """async ([probePath, crossUrl]) => {
                            const pill = document.getElementById('wordcraft-net-pill');
                            const csp = document.getElementById('wordcraft-offline-csp');
                            let sameBlocked = false;
                            let crossBlocked = false;
                            try { await fetch('.' + probePath); } catch { sameBlocked = true; }
                            try { await fetch(crossUrl, { mode: 'no-cors' }); } catch { crossBlocked = true; }
                            return {
                                checked: pill ? pill.getAttribute('aria-checked') : null,
                                hasCsp: Boolean(csp && csp.content.includes("connect-src 'self'")),
                                sameBlocked,
                                crossBlocked,
                            };
                        }""",
                        [PROBE_PATH, server.cross_origin_probe_url],
                    )
                assert persisted == {
                    "checked": "true",
                    "hasCsp": True,
                    "sameBlocked": True,
                    "crossBlocked": True,
                }, f"Offline-only persistence check failed: {persisted}"
                open_res = verify_document_opened(page, monitor, STAGE_COLORS["offline-only"], budget)
                monitor.health("offline-only")

                leaks = server.find_offline_leaks(offline_hit_start)
                assert not leaks, (
                    "Unallowlisted HTTP request(s) leaked to server during Offline-only mode: "
                    + ", ".join(f"{h.method} {h.host}{h.path} ({h.status})" for h in leaks)
                )

                page.click("#wordcraft-net-pill")
                poll_until(
                    page,
                    monitor,
                    lambda: page.evaluate(
                        "() => document.getElementById('wordcraft-net-pill')?.getAttribute('aria-checked') === 'false'"
                    ),
                    timeout_s=budget.ui_ms / 1000.0,
                    label="#wordcraft-net-pill unchecked",
                )
                restored_status = page.evaluate(
                    "async (probePath) => (await fetch('.' + probePath)).status", PROBE_PATH
                )
                assert restored_status == 200, f"Expected HTTP 200 after disabling Offline-only, got {restored_status}"
                monitor.health("offline-only")

                before_box = page.locator("#wordcraft-net-pill").bounding_box()
                assert before_box, "Pill bounding box missing"
                cx = before_box["x"] + before_box["width"] / 2
                cy = before_box["y"] + before_box["height"] / 2
                page.mouse.move(cx, cy)
                page.mouse.down()
                page.mouse.move(cx + 160, cy - 120, steps=8)
                page.mouse.up()
                after_drag = page.locator("#wordcraft-net-pill").bounding_box()
                assert after_drag and abs(after_drag["x"] - (before_box["x"] + 160)) < 10, (
                    f"Pill did not move as expected: before={before_box}, after={after_drag}"
                )
                drag_state = page.evaluate(
                    """() => {
                        const key = window.__wordcraftOffline ? window.__wordcraftOffline.storageKey : '';
                        return {
                            stored: key ? window.localStorage.getItem(key) : null,
                            checked: document.getElementById('wordcraft-net-pill')?.getAttribute('aria-checked'),
                        };
                    }"""
                )
                assert drag_state["stored"] != "1" and drag_state["checked"] == "false", (
                    f"Dragging the pill should not toggle Offline-only mode: {drag_state}"
                )

                page.goto(app_url, wait_until="domcontentloaded", timeout=monitor.remaining_ms(budget.boot_ms))
                wait_for_app_ready(page, monitor, budget)
                poll_until(
                    page,
                    monitor,
                    lambda: page.evaluate("() => Boolean(document.getElementById('wordcraft-net-pill'))"),
                    timeout_s=budget.ui_ms / 1000.0,
                    label="#wordcraft-net-pill mounted after reload",
                )
                after_reload = page.locator("#wordcraft-net-pill").bounding_box()
                assert (
                    after_reload
                    and abs(after_reload["x"] - after_drag["x"]) < 5
                    and abs(after_reload["y"] - after_drag["y"]) < 5
                ), f"Pill position did not persist across reload: dragged={after_drag}, reloaded={after_reload}"
                monitor.health("offline-only")
                print(
                    f"[OK] Offline-only passed (0 leaks, pixel-verified {open_res['color']} "
                    f"{open_res['matched_px']} px, unlock + pill drag persisted)"
                )

            # ----------------------------------------------------------------
            # Stage 5: SW lifecycle (update, Offline-only deferral, fail-open, repair)
            # ----------------------------------------------------------------
            with monitor.timed_stage(
                "sw-lifecycle",
                budget_s=min(
                    total_timeout_s,
                    (budget.boot_ms * 3 + budget.sw_cache_ms * 2 + budget.ui_ms * 3) / 1000.0,
                ),
            ):
                print("[5/5] Testing SW lifecycle (update flow, Offline-only deferral, fail-open, cache repair)...")

                # 5a. Simulated SW update online -> toast -> click Reload (SKIP_WAITING) ->
                # new cache populated, old cache deleted, app boots cleanly.
                upd1_suffix = f"{expected_suffix}-upd1"
                server.set_sw_suffix_override(upd1_suffix)
                page.evaluate(
                    """async () => {
                        const reg = await navigator.serviceWorker.getRegistration('./');
                        if (!reg) throw new Error('No ServiceWorkerRegistration found');
                        await reg.update();
                    }"""
                )
                poll_until(
                    page,
                    monitor,
                    lambda: page.evaluate("() => Boolean(document.getElementById('wordcraft-pwa-toast'))"),
                    timeout_s=(budget.sw_cache_ms + budget.ui_ms) / 1000.0,
                    label="#wordcraft-pwa-toast after SW update",
                )
                page.evaluate("() => { window.__beforeSwReload = true; }")
                page.locator("#wordcraft-pwa-toast button", has_text="Reload").click()
                poll_until(
                    page,
                    monitor,
                    lambda: page.evaluate("() => document.readyState !== 'loading' && !window.__beforeSwReload"),
                    timeout_s=(budget.sw_activate_ms + budget.boot_ms) / 1000.0,
                    label="page reload after SKIP_WAITING",
                )
                wait_for_app_ready(page, monitor, budget)
                verify_canvas_non_blank(page, monitor, budget)

                def update_caches_ready():
                    info = read_sw_and_caches(page)
                    new_c = find_core_caches(info["caches"], upd1_suffix)
                    old_c = find_core_caches(info["caches"], expected_suffix)
                    if (
                        info["controlled"]
                        and new_c
                        and new_c[0][1] == expected_count
                        and not old_c
                    ):
                        return info
                    return None

                upd1_info = poll_until(
                    page,
                    monitor,
                    update_caches_ready,
                    timeout_s=budget.sw_activate_ms / 1000.0,
                    label="new cache populated and old cache evicted",
                )
                upd1_cache_name = find_core_caches(upd1_info["caches"], upd1_suffix)[0][0]
                monitor.health("sw-lifecycle")
                print(f"[OK] SW update flow succeeded ({upd1_cache_name} populated, -{expected_suffix} evicted)")

                # 5b. Update deferral in Offline-only mode.
                poll_until(
                    page,
                    monitor,
                    lambda: page.evaluate(
                        "() => { const b = document.getElementById('wordcraft-net-pill'); "
                        "return Boolean(b && b.getAttribute('aria-disabled') === 'false'); }"
                    ),
                    timeout_s=budget.ui_ms / 1000.0,
                    label="#wordcraft-net-pill enabled before deferral check",
                )
                page.click("#wordcraft-net-pill")
                poll_until(
                    page,
                    monitor,
                    lambda: page.evaluate(
                        "() => document.getElementById('wordcraft-net-pill')?.getAttribute('aria-checked') === 'true'"
                    ),
                    timeout_s=budget.ui_ms / 1000.0,
                    label="#wordcraft-net-pill checked before deferral check",
                )

                upd2_suffix = f"{expected_suffix}-upd2"
                server.set_sw_suffix_override(upd2_suffix)
                with monitor.allow_sw_deferral():
                    page.evaluate(
                        """async () => {
                            const reg = await navigator.serviceWorker.getRegistration('./');
                            if (!reg) throw new Error('No ServiceWorkerRegistration found');
                            try { await reg.update(); } catch {}
                        }"""
                    )
                    settle_deadline = time.monotonic() + 3.0
                    while time.monotonic() < settle_deadline:
                        monitor.health("sw-lifecycle")
                        page.wait_for_timeout(300)
                        st = read_sw_and_caches(page)
                        if st["installingState"] is None:
                            break
                    page.wait_for_timeout(1500)
                    monitor.health("sw-lifecycle")

                deferred_state = read_sw_and_caches(page)
                toast_present = page.evaluate("() => Boolean(document.getElementById('wordcraft-pwa-toast'))")
                assert not toast_present, "Update toast appeared despite Offline-only mode being active"
                assert not find_core_caches(deferred_state["caches"], upd2_suffix), (
                    f"Deferred update cache -{upd2_suffix} should not exist: {deferred_state['caches']}"
                )
                prev_cache = find_core_caches(deferred_state["caches"], upd1_suffix)
                assert prev_cache and prev_cache[0][1] == expected_count, (
                    f"Expected previous cache -{upd1_suffix} intact ({expected_count}), got {deferred_state['caches']}"
                )
                with monitor.allow_probe_failures():
                    still_locked = page.evaluate(
                        """async (probePath) => {
                            const checked = document.getElementById('wordcraft-net-pill')?.getAttribute('aria-checked');
                            let blocked = false;
                            try { await fetch('.' + probePath); } catch { blocked = true; }
                            return { checked, blocked };
                        }""",
                        PROBE_PATH,
                    )
                assert still_locked == {"checked": "true", "blocked": True}, (
                    f"Offline-only did not stay locked after deferred SW update: {still_locked}"
                )
                server.set_sw_suffix_override(upd1_suffix)
                monitor.health("sw-lifecycle")
                print(f"[OK] SW update properly deferred in Offline-only (-{upd2_suffix} rejected)")

                # 5c-1. Fail-open when a boot-critical core entry is missing while Offline-only is ON.
                deleted_failopen = page.evaluate(
                    """async (cacheName) => {
                        const cache = await caches.open(cacheName);
                        const keys = await cache.keys();
                        const target =
                            keys.find((req) => req.url.endsWith('.js') && !req.url.includes('pwa-register')) ||
                            keys.find((req) => req.url.endsWith('/index.html')) ||
                            keys[0];
                        if (!target) return { ok: false, remaining: keys.length };
                        const deleted = await cache.delete(target);
                        return { ok: deleted, url: target.url, remaining: (await cache.keys()).length };
                    }""",
                    upd1_cache_name,
                )
                assert deleted_failopen["ok"] and deleted_failopen["remaining"] == expected_count - 1, (
                    f"Failed to delete core entry for fail-open test: {deleted_failopen}"
                )

                page.goto(app_url, wait_until="domcontentloaded", timeout=monitor.remaining_ms(budget.boot_ms))
                wait_for_app_ready(page, monitor, budget)
                verify_canvas_non_blank(page, monitor, budget)

                def fail_open_recovered():
                    st = page.evaluate(
                        """() => {
                            const pill = document.getElementById('wordcraft-net-pill');
                            const key = window.__wordcraftOffline ? window.__wordcraftOffline.storageKey : '';
                            return {
                                checked: pill ? pill.getAttribute('aria-checked') : null,
                                stored: key ? window.localStorage.getItem(key) : null,
                            };
                        }"""
                    )
                    sw = read_sw_and_caches(page)
                    c = find_core_caches(sw["caches"], upd1_suffix)
                    return bool(st["checked"] == "false" and st["stored"] != "1" and c and c[0][1] == expected_count)

                poll_until(
                    page,
                    monitor,
                    fail_open_recovered,
                    timeout_s=budget.sw_cache_ms / 1000.0,
                    label="Offline-only fail-open unlock and core cache recovery",
                )
                failopen_probe_status = page.evaluate(
                    "async (probePath) => (await fetch('.' + probePath)).status", PROBE_PATH
                )
                assert failopen_probe_status == 200, (
                    f"Expected HTTP 200 probe after Offline-only fail-open, got {failopen_probe_status}"
                )
                monitor.health("sw-lifecycle")
                print("[OK] Offline-only fail-open unlocked cleanly and recovered missing core entry")

                # 5c-2. Online cache repair (REPAIR_CORE): delete an unrequested core entry
                # (icon-512.png, not fetched during desktop page boot) and reload online.
                deleted_repair = page.evaluate(
                    """async (cacheName) => {
                        const cache = await caches.open(cacheName);
                        const keys = await cache.keys();
                        const target =
                            keys.find((req) => req.url.endsWith('/icons/icon-512.png')) ||
                            keys.find((req) => req.url.endsWith('/icons/icon-maskable-512.png')) ||
                            keys.find((req) => !req.url.endsWith('/index.html'));
                        if (!target) return { ok: false, remaining: keys.length };
                        const deleted = await cache.delete(target);
                        return { ok: deleted, url: target.url, remaining: (await cache.keys()).length };
                    }""",
                    upd1_cache_name,
                )
                assert deleted_repair["ok"] and deleted_repair["remaining"] == expected_count - 1, (
                    f"Failed to delete core entry for REPAIR_CORE test: {deleted_repair}"
                )

                page.goto(app_url, wait_until="domcontentloaded", timeout=monitor.remaining_ms(budget.boot_ms))
                wait_for_app_ready(page, monitor, budget)
                verify_canvas_non_blank(page, monitor, budget)

                def repair_restored():
                    sw = read_sw_and_caches(page)
                    c = find_core_caches(sw["caches"], upd1_suffix)
                    return bool(c and c[0][1] == expected_count)

                poll_until(
                    page,
                    monitor,
                    repair_restored,
                    timeout_s=budget.sw_cache_ms / 1000.0,
                    label=f"REPAIR_CORE restoring {expected_count} entries in {upd1_cache_name}",
                )
                monitor.health("sw-lifecycle")
                print(
                    f"[OK] Online REPAIR_CORE restored {deleted_repair['url'].rsplit('/', 1)[-1]} "
                    f"({expected_count}/{expected_count} cached)"
                )

            # ----------------------------------------------------------------
            # Final 2s idle settle check before close
            # ----------------------------------------------------------------
            monitor.stage = "idle-settle"
            settle_end = time.monotonic() + 2.0
            while time.monotonic() < settle_end:
                monitor.health("idle-settle")
                page.wait_for_timeout(250)
            monitor.health("idle-settle")

            return browser_version, monitor.timings

        except BaseException as exc:
            will_retry = attempt == 1 and isinstance(exc, InfraError)
            target_dir = (artifacts_dir / "attempt1") if will_retry else artifacts_dir
            if monitor is not None:
                monitor.dump_diagnostics(target_dir, exc, emit_annotations=not will_retry)
            elif will_retry:
                try:
                    target_dir.mkdir(parents=True, exist_ok=True)
                    (target_dir / "diagnostics.txt").write_text(
                        f"Attempt 1 InfraError (will retry): {type(exc).__name__}: {exc}\n",
                        encoding="utf-8",
                    )
                except Exception:
                    pass
            else:
                try:
                    target_dir.mkdir(parents=True, exist_ok=True)
                    (target_dir / "diagnostics.txt").write_text(
                        f"Startup failure: {type(exc).__name__}: {exc}\n",
                        encoding="utf-8",
                    )
                except Exception:
                    pass
                emit_error(f"{type(exc).__name__}: {exc}", title="Smoke test failed (startup)")
                write_step_summary(
                    passed=False,
                    version=None,
                    browser_version=browser.version if browser is not None else "unknown",
                    timings=[],
                    error=exc,
                    stage="startup",
                )
            raise
        finally:
            server.set_sw_suffix_override(None)
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass


def run_browser_checks(
    dist_dir: Path,
    server: SmokeTestServer,
    build_info: dict,
    core_set: set[str],
    budget: TimeBudget,
    artifacts_dir: Path,
    total_timeout_s: float,
) -> None:
    print(
        f"[INFO] Timeout budget: {budget.base_ms / 1000.0:.1f}s base, {total_timeout_s:.0f}s total deadline "
        f"(wasm size {budget.wasm_mib:.1f} MiB, open_doc {budget.open_doc_s:.1f}s, "
        f"sw_ready {budget.sw_ready_ms / 1000.0:.1f}s, sw_cache {budget.sw_cache_ms / 1000.0:.1f}s)"
    )
    for attempt in (1, 2):
        try:
            browser_version, timings = _run_browser_checks_once(
                dist_dir=dist_dir,
                server=server,
                build_info=build_info,
                core_set=core_set,
                budget=budget,
                artifacts_dir=artifacts_dir,
                total_timeout_s=total_timeout_s,
                attempt=attempt,
            )
            write_step_summary(
                passed=True,
                version=build_info["version"],
                browser_version=browser_version,
                timings=timings,
            )
            return
        except InfraError as exc:
            if attempt == 1:
                emit_warning(
                    f"Infrastructure failure on attempt 1 ({exc}); retrying once...",
                    title="Smoke infra retry",
                )
                continue
            raise


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke-test a built WordCraft PWA dist/ directory.")
    parser.add_argument("--dist", type=Path, default=Path("dist"), help="Built dist directory")
    parser.add_argument(
        "--skip-browser",
        action="store_true",
        help="Run static, MIME, and SRI checks only without launching Chromium",
    )
    parser.add_argument(
        "--timeout-ms",
        type=int,
        default=None,
        help="Base timeout budget in milliseconds (default: auto-scaled 90s + 3s/MiB, capped at 300s)",
    )
    parser.add_argument(
        "--total-timeout-s",
        type=float,
        default=DEFAULT_TOTAL_TIMEOUT_S,
        help=f"Global deadline in seconds for the full browser smoke run (default: {int(DEFAULT_TOTAL_TIMEOUT_S)})",
    )
    parser.add_argument(
        "--artifacts-dir",
        type=Path,
        default=Path("smoke-artifacts"),
        help="Directory for post-open screenshots and failure diagnostics (default: smoke-artifacts)",
    )
    args = parser.parse_args()

    dist_dir = args.dist.resolve()
    if not dist_dir.is_dir():
        raise SystemExit(f"error: dist directory not found: {dist_dir}")

    server = SmokeTestServer(dist_dir)
    try:
        build_info, core_set = run_static_checks(dist_dir, server)
        if not args.skip_browser:
            budget = TimeBudget.compute(dist_dir, args.timeout_ms)
            run_browser_checks(
                dist_dir=dist_dir,
                server=server,
                build_info=build_info,
                core_set=core_set,
                budget=budget,
                artifacts_dir=args.artifacts_dir,
                total_timeout_s=args.total_timeout_s,
            )
    finally:
        server.close()

    print("ALL SMOKE TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
