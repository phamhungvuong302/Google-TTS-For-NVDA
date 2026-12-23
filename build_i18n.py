from __future__ import annotations

import argparse
import ast
import codecs
import contextlib
import copy
import difflib
import gettext
import html
import json
import os
import re
import shutil
import string
import struct
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

try:
    import markdown

    _MARKDOWN_AVAILABLE = True
except ImportError:
    markdown = None  # type: ignore[assignment]
    _MARKDOWN_AVAILABLE = False

try:
    import nh3

    _NH3_AVAILABLE = True
except ImportError:
    nh3 = None  # type: ignore[assignment]
    _NH3_AVAILABLE = False

try:
    import lxml.etree
    import lxml.html

    _LXML_AVAILABLE = True
except ImportError:
    lxml = None  # type: ignore[assignment]
    _LXML_AVAILABLE = False

ADDON_DIR = Path(__file__).resolve().parent / "googleTtsForNvda"
LOCALE_DIR = ADDON_DIR / "locale"
DOC_DIR = ADDON_DIR / "doc"
MANIFEST_SOURCE = ADDON_DIR / "manifest.ini"
POT_PATH = LOCALE_DIR / "nvda.pot"
DOC_POT_PATH = DOC_DIR / "readme.pot"
DOC_EN_PATH = DOC_DIR / "en" / "readme.html"
TRANSLATABLE_DOC_TAGS = frozenset(
    {
        "title",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "p",
        "li",
        "th",
        "td",
        "dt",
        "dd",
        "caption",
        "blockquote",
        "summary",
        "figcaption",
    }
)
DOC_STRUCTURAL_CONTAINER_TAGS = frozenset(
    {
        "ul",
        "ol",
        "dl",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "div",
        "section",
        "article",
        "aside",
        "details",
        "figure",
        "header",
        "footer",
        "nav",
        "main",
    }
)


def _relative_to_addon(path: Path) -> Path:
    try:
        return path.relative_to(ADDON_DIR)
    except ValueError:
        return path


def _build_default_nvda_locale_dirs() -> tuple[Path, ...]:
    dirs: list[Path] = []
    seen: set[str] = set()
    for variable_name in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        root = os.environ.get(variable_name)
        if root:
            candidate = Path(root) / "NVDA" / "locale"
            key = os.path.normcase(str(candidate))
            if key not in seen:
                seen.add(key)
                dirs.append(candidate)
    for fallback in (Path(r"C:\Program Files\NVDA\locale"), Path(r"C:\Program Files (x86)\NVDA\locale")):
        key = os.path.normcase(str(fallback))
        if key not in seen:
            seen.add(key)
            dirs.append(fallback)
    return tuple(dirs)


DEFAULT_NVDA_LOCALE_DIRS = _build_default_nvda_locale_dirs()
WINDOWS_GETTEXT_MSGMERGE_RELATIVE_PATH = Path("Poedit") / "GettextTools" / "bin" / "msgmerge.exe"
WINDOWS_GETTEXT_MSGFMT_RELATIVE_PATH = Path("Poedit") / "GettextTools" / "bin" / "msgfmt.exe"
MANIFEST_KEYS = ("summary", "description", "changelog")
PLACEHOLDER_RE = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")
# Unnamed percent interpolations (e.g. %s, %d, %dMB, %10.2f, %-5s, % d, but not %%, 50%+a, or 50% a)
RE_UNNAMED_PERCENT = re.compile(
    r"""
    (?:
        (?:(?<!\d)%|%(?![+\- ]))
        [#0+\-]*
        \d*
        (?:\.\d+)?
        [hlL]?
        [diouxXeEfFgGcrsa]
    |
        (?<!\d)%
        (?=[#0+\- ]*\ )
        [#0+\- ]+
        \d*
        (?:\.\d+)?
        [hlL]?
        [diouxXeEfFgGcrsa]
        (?![A-Za-z])
    )
    """,
    flags=re.VERBOSE,
)
# Named percent interpolations (e.g. %(name)s, %(count)02d, %(name)-10s)
RE_NAMED_PERCENT = re.compile(r"%\([^()]+\)[#0+\- ]*\d*(?:\.\d+)?[hlL]?[diouxXeEfFgGcrsa]")
# Brace format interpolations (e.g. {name}, {name!r}, {name:format}, {0})
RE_FORMAT = re.compile(r"\{([^{}:!]*)(?:![^{}:]*)?(?::[^{}]*)?\}")
ALL_VOID_HTML_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
DANGEROUS_HTML_TAGS = frozenset(
    {
        "script",
        "iframe",
        "object",
        "embed",
        "style",
        "form",
        "input",
        "button",
        "svg",
        "base",
        "link",
        "meta",
        "applet",
        "audio",
        "video",
        "source",
    }
)
_EVENT_HANDLER_NAME_RE = re.compile(r"^on[a-z]+$")
_DOC_MATHML_TAGS = frozenset(
    {
        "math",
        "mrow",
        "mfrac",
        "mi",
        "mn",
        "mo",
        "msub",
        "msup",
        "msqrt",
        "mroot",
        "msubsup",
        "mover",
        "munder",
        "munderover",
        "mtext",
        "mspace",
        "mtable",
        "mtr",
        "mtd",
        "mfenced",
        "mphantom",
        "menclose",
        "mpadded",
        "mstyle",
    }
)
_KNOWN_HTML_AND_MATHML_TAGS = (
    frozenset(
        {
            "a",
            "abbr",
            "address",
            "area",
            "article",
            "aside",
            "audio",
            "b",
            "base",
            "bdi",
            "bdo",
            "blockquote",
            "body",
            "br",
            "button",
            "canvas",
            "caption",
            "cite",
            "code",
            "col",
            "colgroup",
            "data",
            "datalist",
            "dd",
            "del",
            "details",
            "dfn",
            "dialog",
            "div",
            "dl",
            "dt",
            "em",
            "embed",
            "fieldset",
            "figcaption",
            "figure",
            "footer",
            "form",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "head",
            "header",
            "hgroup",
            "hr",
            "html",
            "i",
            "iframe",
            "img",
            "input",
            "ins",
            "kbd",
            "label",
            "legend",
            "li",
            "link",
            "main",
            "map",
            "mark",
            "menu",
            "meta",
            "meter",
            "nav",
            "noscript",
            "object",
            "ol",
            "optgroup",
            "option",
            "output",
            "p",
            "param",
            "picture",
            "pre",
            "progress",
            "q",
            "rp",
            "rt",
            "rtc",
            "ruby",
            "s",
            "samp",
            "script",
            "search",
            "section",
            "select",
            "slot",
            "small",
            "source",
            "span",
            "strong",
            "style",
            "sub",
            "summary",
            "sup",
            "svg",
            "table",
            "tbody",
            "td",
            "template",
            "textarea",
            "tfoot",
            "th",
            "thead",
            "time",
            "title",
            "tr",
            "track",
            "u",
            "ul",
            "var",
            "video",
            "wbr",
            "applet",
        }
    )
    | _DOC_MATHML_TAGS
)


_SAFE_DOC_HEAD_META_NAMES = frozenset({"viewport", "description", "author", "generator", "robots"})


class _HtmlTagScanner(HTMLParser):
    """HTMLParser-based scanner for tags, attributes, hrefs, and comment syntax."""

    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=False)
        self._source = source
        self._line_offsets: list[int] = [0]
        idx = 0
        while True:
            nl = source.find("\n", idx)
            if nl == -1:
                break
            idx = nl + 1
            self._line_offsets.append(idx)
        self.open_tags: list[str] = []
        self.close_tags: list[str] = []
        self.tokens: list[tuple[bool, str]] = []
        self.hrefs: list[str] = []
        self.html_root_dir: str | None = None
        self.found_event_handler = False
        self.found_inline_style = False
        self.unsafe_attr_alerts: list[str] = []
        self.unsafe_meta_tag = False
        self._in_head = False
        self.malformed_comments = 0
        self.valid_comments = 0
        self.stray_close_comments = 0
        self._data_chunks: list[str] = []

    def _flush_data_buffer(self) -> None:
        if not self._data_chunks:
            return
        data = "".join(self._data_chunks)
        self._data_chunks.clear()
        self.malformed_comments += data.count("<!--")
        self.stray_close_comments += data.count("-->") + data.count("--!>")

    def _source_offset(self) -> int:
        lineno, col = self.getpos()
        if 1 <= lineno <= len(self._line_offsets):
            return self._line_offsets[lineno - 1] + col
        return len(self._source)

    def _is_safe_doc_head_meta(self, attrs: list[tuple[str, str | None]]) -> bool:
        if not self._in_head or not attrs:
            return False
        cleaned_attrs: dict[str, str] = {}
        for raw_name, raw_val in attrs:
            attr_name = _CONTROL_WS_RE.sub("", html.unescape(raw_name).strip().lower())
            cleaned_attrs[attr_name] = html.unescape(raw_val or "").strip()
        keys = set(cleaned_attrs)
        if keys == {"charset"}:
            return bool(cleaned_attrs["charset"])
        if keys <= {"name", "content"} and "name" in keys:
            return cleaned_attrs["name"].lower() in _SAFE_DOC_HEAD_META_NAMES
        return False

    def _inspect_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> str:
        tag_lower = tag.lower()
        if tag_lower == "head":
            self._in_head = True
        elif tag_lower == "body":
            self._in_head = False
        if tag_lower == "meta" and not self._is_safe_doc_head_meta(attrs):
            self.unsafe_meta_tag = True
        self.open_tags.append(tag_lower)
        self.tokens.append((False, tag_lower))
        for raw_name, raw_val in attrs:
            attr_name = html.unescape(raw_name).strip().lower()
            attr_val = raw_val or ""
            cleaned_attr = _CONTROL_WS_RE.sub("", attr_name)
            if tag_lower == "html" and self.html_root_dir is None and cleaned_attr == "dir":
                self.html_root_dir = attr_val.strip().lower()
            if tag_lower == "a" and cleaned_attr == "href":
                self.hrefs.append(attr_val)
            if _EVENT_HANDLER_NAME_RE.match(cleaned_attr):
                self.found_event_handler = True
            elif cleaned_attr == "style":
                self.found_inline_style = True
            elif cleaned_attr == "srcdoc":
                self.unsafe_attr_alerts.append(f"disallowed <{tag_lower}> srcdoc attribute")
            elif (
                cleaned_attr in ("src", "href", "action", "formaction", "xlink:href", "poster")
                and not (tag_lower == "a" and cleaned_attr == "href")
                and _is_unsafe_href(attr_val, unescape_first=True)
            ):
                self.unsafe_attr_alerts.append(
                    f"unsafe <{tag_lower}> {cleaned_attr} scheme: {html.unescape(attr_val).strip()!r}"
                )
        return tag_lower

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._flush_data_buffer()
        self._inspect_starttag(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._flush_data_buffer()
        tag_lower = self._inspect_starttag(tag, attrs)
        if tag_lower not in ALL_VOID_HTML_TAGS:
            self.close_tags.append(tag_lower)
            self.tokens.append((True, tag_lower))

    def handle_endtag(self, tag: str) -> None:
        self._flush_data_buffer()
        tag_lower = tag.lower()
        if tag_lower == "head":
            self._in_head = False
        self.close_tags.append(tag_lower)
        self.tokens.append((True, tag_lower))

    def handle_comment(self, data: str) -> None:
        self._flush_data_buffer()
        start = self._source_offset()
        expected = f"<!--{data}-->"
        if self._source[start : start + len(expected)] == expected:
            self.valid_comments += 1
        else:
            self.malformed_comments += 1

    def handle_entityref(self, name: str) -> None:
        self._flush_data_buffer()

    def handle_charref(self, name: str) -> None:
        self._flush_data_buffer()

    def handle_decl(self, decl: str) -> None:
        self._flush_data_buffer()

    def handle_pi(self, data: str) -> None:
        self._flush_data_buffer()

    def unknown_decl(self, data: str) -> None:
        self._flush_data_buffer()

    def handle_data(self, data: str) -> None:
        self._data_chunks.append(data)

    def close(self) -> None:
        super().close()
        self._flush_data_buffer()


def _scan_html_markup(text: str) -> _HtmlTagScanner:
    scanner = _HtmlTagScanner(text)
    scanner.feed(text)
    scanner.close()
    return scanner


def _extract_hrefs(text: str) -> list[str]:
    return _scan_html_markup(text).hrefs


TRANSLATABLE_SOURCE_DIRS = (
    ADDON_DIR / "globalPlugins" / "googleTtsForNvda",
    ADDON_DIR / "synthDrivers" / "googleTtsForNvda",
)
SKIPPED_SOURCE_PARTS = {"WasmTtsEngine", "cld2", "websocketClientRepo", "__pycache__"}
CHECK_LANGUAGE = "language"
CHECK_MANIFEST = "manifest"
CHECK_DOCS = "docs"
CHECK_UI = "ui"
CHECK_PLACEHOLDERS = "placeholders"
CHECK_SORT = "sort"
CHECK_OBSOLETE = "obsolete"
CHECK_FUZZY = "fuzzy"
CHECK_ORDER = (
    CHECK_LANGUAGE,
    CHECK_MANIFEST,
    CHECK_DOCS,
    CHECK_UI,
    CHECK_PLACEHOLDERS,
    CHECK_SORT,
    CHECK_OBSOLETE,
    CHECK_FUZZY,
)
CHECK_LABELS = {
    CHECK_LANGUAGE: "NVDA language code",
    CHECK_MANIFEST: "manifest",
    CHECK_DOCS: "documentation",
    CHECK_UI: "UI strings",
    CHECK_PLACEHOLDERS: "placeholders and format specifiers",
    CHECK_SORT: "language sorting",
    CHECK_OBSOLETE: "obsolete source strings",
    CHECK_FUZZY: "fuzzy translations",
}
DEFAULT_UI_CHECKS = frozenset(
    {
        CHECK_LANGUAGE,
        CHECK_MANIFEST,
        CHECK_UI,
        CHECK_PLACEHOLDERS,
        CHECK_SORT,
        CHECK_OBSOLETE,
        CHECK_FUZZY,
    }
)
DEFAULT_DOC_CHECKS = frozenset(
    {
        CHECK_LANGUAGE,
        CHECK_DOCS,
        CHECK_PLACEHOLDERS,
        CHECK_OBSOLETE,
        CHECK_FUZZY,
    }
)
DEFAULT_CHECKS = set(DEFAULT_UI_CHECKS)
ALL_CHECKS = set(DEFAULT_UI_CHECKS) | set(DEFAULT_DOC_CHECKS)
RTL_LANG_CODES = frozenset({"ar", "ckb", "fa", "he", "ps", "sd", "ug", "ur", "yi"})


def _atomic_write_bytes(target_path: Path, content: bytes, prefix: str = ".tmp-") -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target_path.parent,
            prefix=prefix,
            suffix=".tmp",
            delete=False,
        ) as stream:
            temp_path = Path(stream.name)
            stream.write(content)
        temp_path.replace(target_path)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _atomic_write_text(target_path: Path, content: str, prefix: str = ".tmp-") -> None:
    _atomic_write_bytes(target_path, content.encode("utf-8"), prefix=prefix)


def _split_lf(text: str) -> list[str]:
    """Split text on CR/LF newlines only, preserving Unicode line separators (e.g. U+2028) inside lines."""
    if not text:
        return []
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized.endswith("\n"):
        normalized = normalized[:-1]
        if not normalized:
            return [""]
    return normalized.split("\n")


_PO_SIMPLE_ESCAPES = {
    "\\": "\\",
    '"': '"',
    "'": "'",
    "?": "?",
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}


def _decode_po_string(token: str) -> str:
    if len(token) < 2 or not (token.startswith('"') and token.endswith('"')):
        raise ValueError(f"malformed PO string {token!r}: expected double-quoted string")
    out: list[str] = []
    byte_buf = bytearray()

    def flush_bytes() -> None:
        if byte_buf:
            try:
                out.append(byte_buf.decode("utf-8"))
            except UnicodeDecodeError as exc:
                raise ValueError(f"malformed PO string {token!r}: invalid UTF-8 byte escape sequence") from exc
            byte_buf.clear()

    idx = 0
    length = len(token)
    segments = 0
    while idx < length:
        while idx < length and token[idx] in (" ", "\t"):
            idx += 1
        if idx >= length:
            break
        if token[idx] != '"':
            raise ValueError(f"malformed PO string {token!r}: unexpected character {token[idx]!r}")
        idx += 1
        segments += 1
        closed = False
        while idx < length:
            ch = token[idx]
            if ch == '"':
                closed = True
                idx += 1
                break
            if ch in ("\n", "\r"):
                raise ValueError(f"malformed PO string {token!r}: unescaped {ch!r}")
            if ch != "\\":
                if ch == "\x00":
                    raise ValueError(f"malformed PO string {token!r}: embedded NUL byte")
                flush_bytes()
                out.append(ch)
                idx += 1
                continue
            idx += 1
            if idx >= length:
                raise ValueError(f"malformed PO string {token!r}: trailing backslash")
            esc = token[idx]
            if esc in _PO_SIMPLE_ESCAPES:
                flush_bytes()
                out.append(_PO_SIMPLE_ESCAPES[esc])
                idx += 1
            elif esc in "01234567":
                end = idx + 1
                while end < length and end - idx < 3 and token[end] in "01234567":
                    end += 1
                val = int(token[idx:end], 8)
                if val == 0:
                    raise ValueError(f"malformed PO string {token!r}: embedded NUL byte")
                if val > 0xFF:
                    raise ValueError(f"malformed PO string {token!r}: octal escape out of range")
                byte_buf.append(val)
                idx = end
            elif esc == "x":
                hex_start = idx + 1
                hex_end = hex_start
                while hex_end < length and token[hex_end] in "0123456789abcdefABCDEF":
                    hex_end += 1
                if hex_end == hex_start:
                    raise ValueError(f"malformed PO string {token!r}: invalid hex escape")
                val = int(token[hex_start:hex_end], 16)
                if val == 0:
                    raise ValueError(f"malformed PO string {token!r}: embedded NUL byte")
                if val > 0xFF:
                    raise ValueError(f"malformed PO string {token!r}: hex escape out of range")
                byte_buf.append(val)
                idx = hex_end
            else:
                raise ValueError(f"malformed PO string {token!r}: unknown escape \\{esc}")
        if not closed:
            raise ValueError(f"malformed PO string {token!r}: unclosed string literal")
        if idx < length and token[idx] not in (" ", "\t"):
            raise ValueError(f"malformed PO string {token!r}: unexpected character {token[idx]!r}")
    if segments == 0:
        raise ValueError(f"malformed PO string {token!r}: expected double-quoted string")
    flush_bytes()
    return "".join(out)


def _match_po_keyword(line: str, keyword: str) -> str | None:
    prefix_len = len(keyword)
    if line == keyword:
        return ""
    if line.startswith(keyword) and line[prefix_len : prefix_len + 1] in (" ", "\t", '"'):
        return line[prefix_len:].strip()
    return None


@dataclass(frozen=True)
class _PoRecord:
    msgctxt: str | None
    msgid: str
    msgid_plural: str | None
    msgstr: str
    plural_msgstrs: tuple[str, ...]
    is_fuzzy: bool


def _file_has_utf8_bom(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return stream.read(3) == b"\xef\xbb\xbf"
    except OSError:
        return False


_PO_PLURAL_MSGSTR_RE = re.compile(r"^msgstr\s*\[\s*(\d+)\s*\](?:\s*(.*))?$")


@dataclass
class _PoEntryState:
    msgctxt_parts: list[str] = field(default_factory=list)
    msgid_parts: list[str] = field(default_factory=list)
    msgid_plural_parts: list[str] = field(default_factory=list)
    msgstr_parts: list[str] = field(default_factory=list)
    plural_map: dict[int, list[str]] = field(default_factory=dict)
    has_msgctxt: bool = False
    has_msgctxt_string: bool = False
    has_msgid: bool = False
    has_msgid_string: bool = False
    has_msgid_plural: bool = False
    has_msgid_plural_string: bool = False
    has_singular_msgstr: bool = False
    has_singular_msgstr_string: bool = False
    active: str | None = None
    active_plural_idx: int | None = None
    is_fuzzy: bool = False


def _iter_po_full_records(path: Path) -> list[_PoRecord]:
    entries: list[_PoRecord] = []
    state = _PoEntryState()
    next_fuzzy = False

    def _validate_active_field_has_string() -> None:
        if state.active == "msgctxt" and not state.has_msgctxt_string:
            raise ValueError(f"missing string literal after msgctxt in PO file {path.name}")
        if state.active == "msgid" and not state.has_msgid_string:
            raise ValueError(f"missing string literal after msgid in PO file {path.name}")
        if state.active == "msgid_plural" and not state.has_msgid_plural_string:
            raise ValueError(f"missing string literal after msgid_plural in PO file {path.name}")
        if state.active == "msgstr" and not state.has_singular_msgstr_string:
            raise ValueError(f"missing string literal after msgstr in PO file {path.name}")
        if (
            state.active == "msgstr_plural"
            and state.active_plural_idx is not None
            and not state.plural_map.get(state.active_plural_idx)
        ):
            raise ValueError(f"missing string literal after msgstr[{state.active_plural_idx}] in PO file {path.name}")

    def commit(*, reset_next_fuzzy: bool = False) -> None:
        nonlocal state, next_fuzzy
        _validate_active_field_has_string()
        if state.has_msgid:
            if not state.has_singular_msgstr and not state.plural_map:
                msgid_preview = "".join(state.msgid_parts)[:60]
                raise ValueError(f"missing msgstr for msgid {msgid_preview!r} in PO file {path.name}")
            if state.has_msgid_plural and state.has_singular_msgstr:
                raise ValueError(f"msgid_plural requires msgstr[N] instead of msgstr in PO file {path.name}")
            if state.plural_map and not state.has_msgid_plural:
                raise ValueError(f"msgstr[...] requires msgid_plural in PO file {path.name}")
            if state.plural_map:
                sorted_indices = sorted(state.plural_map)
                if sorted_indices != list(range(len(sorted_indices))):
                    raise ValueError(f"non-contiguous msgstr[N] indices {sorted_indices} in PO file {path.name}")
            ctx = "".join(state.msgctxt_parts) if state.has_msgctxt else None
            msgid = "".join(state.msgid_parts)
            msgid_plural = "".join(state.msgid_plural_parts) if state.has_msgid_plural else None
            if state.has_singular_msgstr:
                msgstr = "".join(state.msgstr_parts)
                plural_msgstrs: tuple[str, ...] = ()
            else:
                msgstr = "".join(state.plural_map.get(0, ()))
                plural_msgstrs = tuple("".join(state.plural_map[idx]) for idx in sorted(state.plural_map))
            entries.append(_PoRecord(ctx, msgid, msgid_plural, msgstr, plural_msgstrs, state.is_fuzzy))
        elif state.has_msgctxt:
            raise ValueError(f"msgctxt without msgid in PO file {path.name}")
        state = _PoEntryState()
        if reset_next_fuzzy:
            next_fuzzy = False

    for raw_line in _split_lf(path.read_text(encoding="utf-8-sig")):
        line = raw_line.strip()
        if not line:
            if state.has_msgctxt or state.has_msgid:
                commit(reset_next_fuzzy=True)
            continue
        if line.startswith("#~"):
            commit(reset_next_fuzzy=True)
            continue
        if line.startswith("#"):
            if state.has_msgctxt or state.has_msgid:
                if state.has_singular_msgstr or state.plural_map:
                    commit(reset_next_fuzzy=True)
                else:
                    raise ValueError(f"unexpected comment inside incomplete PO entry in {path.name}: {line!r}")
            if line.startswith("#,") and "fuzzy" in {flag.strip() for flag in line[2:].split(",")}:
                next_fuzzy = True
            continue
        if (rest := _match_po_keyword(line, "msgctxt")) is not None:
            commit()
            state.active = "msgctxt"
            state.has_msgctxt = True
            if rest:
                state.msgctxt_parts.append(_decode_po_string(rest))
                state.has_msgctxt_string = True
            continue
        if line.startswith('"') and state.active == "msgctxt":
            state.msgctxt_parts.append(_decode_po_string(line))
            state.has_msgctxt_string = True
            continue
        if (rest := _match_po_keyword(line, "msgid_plural")) is not None:
            _validate_active_field_has_string()
            if not state.has_msgid:
                raise ValueError(f"msgid_plural without msgid in PO file {path.name}: {line!r}")
            if state.has_msgid_plural:
                raise ValueError(f"duplicate msgid_plural in PO file {path.name}: {line!r}")
            if state.has_singular_msgstr or state.plural_map:
                raise ValueError(f"msgid_plural after msgstr in PO file {path.name}: {line!r}")
            state.has_msgid_plural = True
            state.active = "msgid_plural"
            if rest:
                state.msgid_plural_parts.append(_decode_po_string(rest))
                state.has_msgid_plural_string = True
            continue
        if line.startswith('"') and state.active == "msgid_plural":
            state.msgid_plural_parts.append(_decode_po_string(line))
            state.has_msgid_plural_string = True
            continue
        plural_match = _PO_PLURAL_MSGSTR_RE.match(line)
        if plural_match:
            _validate_active_field_has_string()
            if not state.has_msgid:
                raise ValueError(f"msgstr[...] without msgid in PO file {path.name}: {line!r}")
            if state.has_singular_msgstr:
                raise ValueError(f"mixed msgstr and msgstr[...] in PO file {path.name}: {line!r}")
            plural_idx = int(plural_match.group(1))
            if plural_idx in state.plural_map:
                raise ValueError(f"duplicate msgstr[{plural_idx}] in PO file {path.name}: {line!r}")
            state.plural_map[plural_idx] = []
            state.active = "msgstr_plural"
            state.active_plural_idx = plural_idx
            rest = (plural_match.group(2) or "").strip()
            if rest:
                state.plural_map[plural_idx].append(_decode_po_string(rest))
            continue
        if line.startswith('"') and state.active == "msgstr_plural" and state.active_plural_idx is not None:
            state.plural_map[state.active_plural_idx].append(_decode_po_string(line))
            continue
        if (rest := _match_po_keyword(line, "msgid")) is not None:
            if state.has_msgid:
                commit()
            else:
                _validate_active_field_has_string()
            state.active = "msgid"
            state.has_msgid = True
            state.is_fuzzy = next_fuzzy
            next_fuzzy = False
            if rest:
                state.msgid_parts.append(_decode_po_string(rest))
                state.has_msgid_string = True
            continue
        if (rest := _match_po_keyword(line, "msgstr")) is not None:
            _validate_active_field_has_string()
            if not state.has_msgid:
                raise ValueError(f"msgstr without preceding msgid in PO file {path.name}: {line!r}")
            if state.has_singular_msgstr or state.plural_map:
                raise ValueError(f"duplicate msgstr in PO file {path.name}: {line!r}")
            state.active = "msgstr"
            state.has_singular_msgstr = True
            if rest:
                state.msgstr_parts.append(_decode_po_string(rest))
                state.has_singular_msgstr_string = True
            continue
        if line.startswith('"') and state.active == "msgid":
            state.msgid_parts.append(_decode_po_string(line))
            state.has_msgid_string = True
            continue
        if line.startswith('"') and state.active == "msgstr":
            state.msgstr_parts.append(_decode_po_string(line))
            state.has_singular_msgstr_string = True
            continue
        raise ValueError(f"unexpected line in PO file {path.name}: {line!r}")
    commit(reset_next_fuzzy=True)
    return entries


def _iter_po_records(path: Path) -> list[tuple[str | None, str, str, bool]]:
    return [(rec.msgctxt, rec.msgid, rec.msgstr, rec.is_fuzzy) for rec in _iter_po_full_records(path)]


def _build_mo_catalog_from_po(po_path: Path) -> dict[str, str]:
    """Build binary .mo entries preserving msgctxt (\\x04) and plural forms (\\x00)."""
    entries: dict[str, str] = {}
    for rec in _iter_po_full_records(po_path):
        if rec.is_fuzzy and not (rec.msgctxt is None and rec.msgid == ""):
            continue
        if rec.plural_msgstrs:
            if not rec.plural_msgstrs[0]:
                continue
            key = rec.msgid if rec.msgid_plural is None else f"{rec.msgid}\x00{rec.msgid_plural}"
            if rec.msgctxt is not None:
                key = f"{rec.msgctxt}\x04{key}"
            entries[key] = "\x00".join(rec.plural_msgstrs)
        else:
            if not rec.msgstr:
                continue
            key = f"{rec.msgctxt}\x04{rec.msgid}" if rec.msgctxt is not None else rec.msgid
            entries[key] = rec.msgstr
    return entries


def _iter_po_entries(path: Path) -> list[tuple[str, str, bool]]:
    return [(msgid, msgstr, is_fuzzy) for _ctx, msgid, msgstr, is_fuzzy in _iter_po_records(path)]


def _parse_po_details(path: Path) -> tuple[dict[str, str], dict[str, str], set[str]]:
    """Parse a PO file once into (all_entries, compiled_entries, fuzzy_msgids)."""
    all_entries: dict[str, str] = {}
    compiled_entries: dict[str, str] = {}
    fuzzy_msgids: set[str] = set()
    uncontextualized_msgids: set[str] = set()
    for ctx, msgid, msgstr, is_fuzzy in _iter_po_records(path):
        is_header = ctx is None and msgid == ""
        if is_fuzzy and not is_header:
            fuzzy_msgids.add(msgid)
        if ctx is not None and (msgid == "" or msgid in uncontextualized_msgids):
            continue
        if ctx is None:
            uncontextualized_msgids.add(msgid)
        all_entries[msgid] = msgstr
        if is_fuzzy and not is_header:
            if ctx is None:
                compiled_entries.pop(msgid, None)
        elif msgstr:
            compiled_entries[msgid] = msgstr
        elif ctx is None:
            compiled_entries.pop(msgid, None)
    return all_entries, compiled_entries, fuzzy_msgids


def _parse_po(
    path: Path,
    *,
    include_untranslated: bool = False,
    include_fuzzy: bool = True,
) -> dict[str, str]:
    all_entries, compiled_entries, _fuzzy_msgids = _parse_po_details(path)
    if include_fuzzy:
        if include_untranslated:
            return all_entries
        return {msgid: msgstr for msgid, msgstr in all_entries.items() if msgstr}
    if include_untranslated:
        return {
            msgid: (compiled_entries.get(msgid, "") if msgid != "" else msgstr) for msgid, msgstr in all_entries.items()
        }
    return compiled_entries


def _po_fuzzy_msgids(path: Path) -> set[str]:
    return {
        msgid
        for ctx, msgid, _msgstr, is_fuzzy in _iter_po_records(path)
        if is_fuzzy and not (ctx is None and msgid == "")
    }


def _translatable_source_messages() -> dict[str, list[str]]:
    messages: dict[str, list[str]] = {}
    for key, value in _manifest_values().items():
        if not value:
            continue
        messages.setdefault(value, []).append(f"manifest.ini:{key}")
    for source_dir in TRANSLATABLE_SOURCE_DIRS:
        for path in sorted(source_dir.rglob("*.py")):
            if any(part in SKIPPED_SOURCE_PARTS for part in path.relative_to(source_dir).parts):
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
            except SyntaxError as exc:
                raise ValueError(f"Could not parse {_relative_to_addon(path)}: {exc}") from exc
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not (isinstance(node.func, ast.Name) and node.func.id == "_"):
                    continue
                if (
                    not node.args
                    or not isinstance(node.args[0], ast.Constant)
                    or not isinstance(node.args[0].value, str)
                ):
                    continue
                message = node.args[0].value
                if not message:
                    continue
                location = f"{_relative_to_addon(path).as_posix()}:{node.lineno}"
                refs = messages.setdefault(message, [])
                if location not in refs:
                    refs.append(location)
    return messages


def _manifest_version() -> str:
    text = MANIFEST_SOURCE.read_text(encoding="utf-8-sig")
    raw_version = _extract_manifest_field(text, "version")
    if raw_version is None:
        if re.search(r"^version[ \t]*=", text, re.MULTILINE):
            raise ValueError(f"Manifest version is empty in {_relative_to_addon(MANIFEST_SOURCE)}")
        raise ValueError(f"Manifest version could not be read from {_relative_to_addon(MANIFEST_SOURCE)}")
    version = raw_version.strip()
    if not version:
        raise ValueError(f"Manifest version is empty in {_relative_to_addon(MANIFEST_SOURCE)}")
    return version


def _po_escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\a", "\\a")
        .replace("\b", "\\b")
        .replace("\f", "\\f")
        .replace("\v", "\\v")
        .replace("\t", "\\t")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )


def _po_quoted_lines(value: str) -> list[str]:
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized:
        return ['""']
    parts = re.findall(r"[^\n]*\n|[^\n]+", normalized)
    if len(parts) == 1:
        return [f'"{_po_escape(normalized)}"']
    return ['""'] + [f'"{_po_escape(part)}"' for part in parts]


def _append_po_string(lines: list[str], keyword: str, value: str) -> None:
    quoted_lines = _po_quoted_lines(value)
    lines.append(f"{keyword} {quoted_lines[0]}")
    lines.extend(quoted_lines[1:])


_PO_HEADER_ORDERED_KEYS = (
    "Project-Id-Version",
    "Report-Msgid-Bugs-To",
    "POT-Creation-Date",
    "PO-Revision-Date",
    "Last-Translator",
    "Language-Team",
    "Language",
    "MIME-Version",
    "Content-Type",
    "Content-Transfer-Encoding",
    "Plural-Forms",
)
_PO_HEADER_CANONICAL_KEYS = {key.casefold(): key for key in _PO_HEADER_ORDERED_KEYS}
_PO_HEADER_OPTIONAL_DEFAULTS = (
    ("Report-Msgid-Bugs-To", ""),
    ("POT-Creation-Date", "YEAR-MO-DA HO:MI+ZONE"),
    ("PO-Revision-Date", "YEAR-MO-DA HO:MI+ZONE"),
    ("Last-Translator", "FULL NAME <EMAIL@ADDRESS>"),
    ("Language-Team", "LANGUAGE <LL@li.org>"),
)


def _format_po_header_lines(
    header_dict: dict[str, str],
    language: str,
    comments: list[str] | None = None,
) -> list[str]:
    version = _manifest_version()
    resolved = dict(header_dict)
    resolved["Project-Id-Version"] = f"Google TTS For NVDA {version}"
    for key, default_value in _PO_HEADER_OPTIONAL_DEFAULTS:
        resolved.setdefault(key, default_value)
    resolved["Language"] = language
    resolved["MIME-Version"] = "1.0"
    resolved["Content-Type"] = "text/plain; charset=UTF-8"
    resolved["Content-Transfer-Encoding"] = "8bit"

    lines: list[str] = list(comments) if comments else []
    lines.extend(['msgid ""', 'msgstr ""'])
    for key in _PO_HEADER_ORDERED_KEYS:
        if key in resolved:
            lines.append(f'"{_po_escape(key)}: {_po_escape(resolved[key])}\\n"')
    for key, value in resolved.items():
        if key not in _PO_HEADER_ORDERED_KEYS:
            lines.append(f'"{_po_escape(key)}: {_po_escape(value)}\\n"')
    return lines


def _build_po_header(
    comments: list[str] | None = None,
    language: str = "",
) -> list[str]:
    return _format_po_header_lines({}, language=language, comments=comments)


def _read_po_header_block(po_path: Path) -> tuple[list[str], str] | None:
    """Read leading header comments and msgstr payload from the initial msgid "" entry."""
    if not po_path.is_file():
        return None
    try:
        lines = _split_lf(po_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError):
        return None
    comments: list[str] = []
    in_header_msgid = False
    has_msgid_string = False
    in_header_msgstr = False
    has_msgstr_string = False
    header_parts: list[str] = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            if in_header_msgstr:
                break
            if in_header_msgid:
                return None
            continue
        if line.startswith("#"):
            if in_header_msgstr:
                break
            if in_header_msgid:
                return None
            if not line.startswith(("#:", "#,", "#|", "#~")):
                comments.append(line)
            continue
        if not in_header_msgid:
            rest = _match_po_keyword(line, "msgid")
            if rest is None:
                return None
            if rest:
                try:
                    if _decode_po_string(rest) != "":
                        return None
                except ValueError:
                    return None
                has_msgid_string = True
            in_header_msgid = True
            continue
        if not in_header_msgstr:
            if line.startswith('"'):
                try:
                    if _decode_po_string(line) != "":
                        return None
                except ValueError:
                    return None
                has_msgid_string = True
                continue
            if not has_msgid_string:
                return None
            rest = _match_po_keyword(line, "msgstr")
            if rest is None:
                return None
            in_header_msgstr = True
            if rest:
                try:
                    header_parts.append(_decode_po_string(rest))
                except ValueError:
                    return None
                has_msgstr_string = True
            continue
        if line.startswith('"'):
            try:
                header_parts.append(_decode_po_string(line))
            except ValueError:
                return None
            has_msgstr_string = True
            continue
        break
    if not in_header_msgstr or not has_msgstr_string:
        return None
    return comments, "".join(header_parts)


def _extract_po_header_comments(po_path: Path) -> list[str]:
    header = _read_po_header_block(po_path)
    return header[0] if header is not None else []


def _default_po_comments(description: str = "translation") -> list[str]:
    return [
        f"# Google TTS For NVDA {description}.",
        "# Copyright (C) 2026 Google TTS For NVDA contributors",
        "# This file is distributed under the same license as the add-on.",
        "#",
    ]


def _merge_po_header(
    old_header_str: str,
    language: str,
    comments: list[str] | None = None,
    default_comments: list[str] | None = None,
) -> list[str]:
    resolved_comments = comments if comments else (default_comments or _default_po_comments("translation"))
    if not old_header_str:
        return _format_po_header_lines({}, language=language, comments=resolved_comments)

    header_dict: dict[str, str] = {}
    for hline in _split_lf(old_header_str):
        if ":" in hline:
            k, v = hline.split(":", 1)
            raw_key = k.strip()
            if raw_key:
                header_dict[_PO_HEADER_CANONICAL_KEYS.get(raw_key.casefold(), raw_key)] = v.strip()
    return _format_po_header_lines(header_dict, language=language, comments=resolved_comments)


def _format_po_document(
    header_lines: list[str],
    entries: list[tuple[str, list[str], str, bool]],
) -> str:
    lines = list(header_lines)
    for msgid, comment_lines, msgstr, is_fuzzy in entries:
        if not msgid:
            continue
        lines.append("")
        lines.extend(comment_lines)
        if is_fuzzy:
            lines.append("#, fuzzy")
        _append_po_string(lines, "msgid", msgid)
        _append_po_string(lines, "msgstr", msgstr)
    return "\n".join(lines) + "\n"


def _write_pot(messages: dict[str, list[str]], pot_path: Path | None = None) -> Path:
    target_pot = POT_PATH if pot_path is None else pot_path
    header_lines = _build_po_header(comments=_default_po_comments("translation template"))
    entries = [
        (msgid, [f"#: {location}" for location in sorted(set(locations))], "", False)
        for msgid, locations in sorted(messages.items(), key=lambda item: item[0].lower())
    ]
    _atomic_write_text(target_pot, _format_po_document(header_lines, entries), prefix=".nvda-pot-")
    return target_pot


def _find_gettext_tool(
    name: str,
    windows_rel_path: Path,
    configured_path: Path | None = None,
) -> Path | None:
    if configured_path is not None:
        path = configured_path.expanduser().resolve()
        return path if path.is_file() else None
    found = shutil.which(name)
    if found:
        return Path(found).resolve()
    candidates: list[Path] = []
    seen_candidates: set[str] = set()

    def _add_candidate(candidate: Path) -> None:
        key = os.path.normcase(str(candidate))
        if key not in seen_candidates:
            seen_candidates.add(key)
            candidates.append(candidate)

    for variable_name in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        root = os.environ.get(variable_name)
        if root:
            _add_candidate(Path(root) / windows_rel_path)
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        _add_candidate(Path(local_app_data) / "Programs" / windows_rel_path)
    for path in candidates:
        if path.is_file():
            return path.resolve()
    return None


def _find_msgmerge(configured_path: Path | None = None) -> Path | None:
    return _find_gettext_tool("msgmerge", WINDOWS_GETTEXT_MSGMERGE_RELATIVE_PATH, configured_path)


def _find_msgfmt(configured_path: Path | None = None) -> Path | None:
    return _find_gettext_tool("msgfmt", WINDOWS_GETTEXT_MSGFMT_RELATIVE_PATH, configured_path)


def _gettext_c_env() -> dict[str, str]:
    return {**os.environ, "LANG": "C", "LANGUAGE": "C", "LC_ALL": "C", "LC_MESSAGES": "C"}


def _run_msgfmt_command(msgfmt_path: Path, output_path: Path, po_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(msgfmt_path), "-o", str(output_path), str(po_path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_gettext_c_env(),
        check=False,
    )


_MSGFMT_WARNING_RE = re.compile(r"^(?:cảnh báo|warning):\s|:\s*(?:cảnh báo|warning):\s", re.IGNORECASE)
_PO_CHARSET_RE = re.compile(r"(?<![A-Za-z0-9_-])charset=([^\s;\\]+)", re.IGNORECASE)
_PO_CONTENT_TYPE_LINE_RE = re.compile(r"^Content-Type\s*:\s*(.*)$", re.IGNORECASE)
_PO_CONTENT_TYPE_CHARSET_RE = re.compile(
    r"^Content-Type\s*:.*?(?<![A-Za-z0-9_-])charset=([^\s;\\]+)(.*)$", re.IGNORECASE
)
_MSGMERGE_CHARSET_ERROR_RE = re.compile(
    r"doesn't contain a header entry with a charset specification"
    r"|is not a portable encoding name"
    r"|không phải tên bộ ký tự khả chuyển"
    r"|không chứa mục đầu với đặc tả bộ ký tự",
    re.IGNORECASE,
)


class _MsgmergeCharsetError(RuntimeError):
    """Raised when msgmerge rejects a PO file due to a missing or placeholder charset."""


_PO_PLURAL_FORMS_HEADER_RE = re.compile(r"^Plural-Forms\s*:\s*(.*)$", re.IGNORECASE)
_PO_PLURAL_FORMS_VALUE_RE = re.compile(r"^\s*nplurals\s*=\s*(\d+)\s*;\s*plural\s*=\s*([^;]+?)\s*;?\s*$")


def _po_header_charset(header_text: str) -> str | None:
    for line in _split_lf(header_text):
        match = _PO_CONTENT_TYPE_CHARSET_RE.match(line.strip())
        if match:
            return match.group(1)
    return None


def _po_charset_is_utf8(charset: str | None) -> bool:
    return bool(charset) and charset.strip().upper() == "UTF-8"


def _po_has_charset(po_path: Path) -> bool:
    header = _read_po_header_block(po_path)
    return header is not None and _po_header_charset(header[1]) is not None


def _po_has_utf8_charset(po_path: Path) -> bool:
    header = _read_po_header_block(po_path)
    return header is not None and _po_charset_is_utf8(_po_header_charset(header[1]))


def _validate_po_plural_forms(po_path: Path, header_text: str) -> tuple[int | None, list[str]]:
    plural_values: list[str] = []
    for line in _split_lf(header_text):
        match = _PO_PLURAL_FORMS_HEADER_RE.match(line.strip())
        if match:
            plural_values.append(match.group(1).strip())
    if not plural_values:
        return None, []
    if len(plural_values) > 1:
        return None, [f"{po_path.name}: duplicate Plural-Forms header in PO file."]
    plural_value = plural_values[0]
    parsed = _PO_PLURAL_FORMS_VALUE_RE.match(plural_value)
    if not parsed:
        return None, [f"{po_path.name}: invalid Plural-Forms header: {plural_value!r}."]
    nplurals = int(parsed.group(1))
    plural_expr = parsed.group(2).strip()
    if nplurals <= 0:
        return None, [f"{po_path.name}: Plural-Forms nplurals must be positive, got {nplurals}."]
    try:
        plural_fn = gettext.c2py(plural_expr)
    except ValueError as exc:
        return None, [f"{po_path.name}: invalid Plural-Forms expression {plural_expr!r}: {exc}"]
    for sample in range(201):
        try:
            idx = int(plural_fn(sample))
        except (ValueError, ZeroDivisionError, OverflowError, TypeError) as exc:
            return None, [f"{po_path.name}: invalid Plural-Forms evaluation for n={sample} in {plural_expr!r}: {exc}"]
        if idx < 0 or idx >= nplurals:
            return None, [
                f"{po_path.name}: Plural-Forms expression {plural_expr!r} produced out-of-range index "
                f"{idx} for n={sample} (nplurals={nplurals})."
            ]
    return nplurals, []


def _filter_msgfmt_error_lines(stderr_text: str) -> list[str]:
    """Filter msgfmt warning lines and their indented continuations when real errors exist."""
    raw_lines = _split_lf(stderr_text)
    error_lines: list[str] = []
    skipping_warning = False
    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if not stripped:
            skipping_warning = False
            continue
        if _MSGFMT_WARNING_RE.search(stripped):
            skipping_warning = True
            continue
        if skipping_warning and raw_line[:1] in (" ", "\t"):
            continue
        skipping_warning = False
        error_lines.append(stripped)
    if not error_lines:
        error_lines = [line.strip() for line in raw_lines if line.strip()]
    return error_lines


def _check_po_syntax_with_msgfmt(
    po_path: Path,
    msgfmt_path: Path | None = None,
    *,
    _verified_charset: bool = False,
) -> list[str]:
    """Check the syntax of a PO file using msgfmt."""
    actual_msgfmt = msgfmt_path if msgfmt_path is not None else _find_msgfmt()
    if actual_msgfmt is None or not actual_msgfmt.is_file() or not po_path.is_file():
        return []
    if not _verified_charset and not _po_has_charset(po_path):
        return []
    try:
        result = _run_msgfmt_command(actual_msgfmt, Path(os.devnull), po_path)
        if result.returncode != 0:
            output = result.stderr.strip()
            if output:
                return [f"{po_path.name}: msgfmt syntax error: {line}" for line in _filter_msgfmt_error_lines(output)]
            return [f"{po_path.name}: msgfmt reported syntax error (exit code {result.returncode})"]
        return []
    except Exception as exc:
        return [f"{po_path.name}: could not run msgfmt: {exc}"]


def _validate_po_header_charset(po_path: Path, header_text: str) -> list[str]:
    content_type_lines = [
        stripped for raw_line in _split_lf(header_text) if _PO_CONTENT_TYPE_LINE_RE.match(stripped := raw_line.strip())
    ]
    if not content_type_lines:
        return []
    errors: list[str] = []
    if len(content_type_lines) > 1:
        errors.append(f"{po_path.name}: duplicate Content-Type header in PO file.")
    for line in content_type_lines:
        match = _PO_CONTENT_TYPE_CHARSET_RE.match(line)
        if not match:
            continue
        charset = match.group(1)
        trailing = match.group(2).strip()
        if trailing:
            errors.append(f"{po_path.name}: unexpected trailing parameter in Content-Type header: {trailing!r}.")
        if charset.upper() == "CHARSET":
            errors.append(f'{po_path.name}: PO header has placeholder charset "CHARSET"; expected UTF-8.')
        elif not _po_charset_is_utf8(charset):
            try:
                codecs.lookup(charset)
            except LookupError:
                errors.append(f"{po_path.name}: unknown PO header charset {charset!r}.")
            else:
                errors.append(f"{po_path.name}: unsupported PO header charset {charset!r}; expected UTF-8.")
    return errors


def _validate_po_utf8_file(po_path: Path) -> list[str]:
    if _file_has_utf8_bom(po_path):
        return [f"{po_path.name}: PO file must be UTF-8 without BOM."]
    try:
        po_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return [f"{po_path.name}: PO file is not valid UTF-8: {exc}"]
    except OSError as exc:
        return [f"{po_path.name}: could not read PO file: {exc}"]
    return []


def _check_po_plural_record_counts(
    po_path: Path,
    nplurals: int | None,
    records: list[_PoRecord] | None = None,
) -> list[str]:
    errors: list[str] = []
    target_records = _iter_po_full_records(po_path) if records is None else records
    for rec in target_records:
        if rec.is_fuzzy or not rec.plural_msgstrs:
            continue
        if nplurals is None:
            errors.append(
                f"{po_path.name}: plural entry for {_message_preview(rec.msgid)!r} requires a Plural-Forms header."
            )
        elif len(rec.plural_msgstrs) != nplurals:
            errors.append(
                f"{po_path.name}: plural entry for {_message_preview(rec.msgid)!r} has "
                f"{len(rec.plural_msgstrs)} forms, expected {nplurals}."
            )
    return errors


def _check_po_syntax(po_path: Path, msgfmt_path: Path | None = None) -> list[str]:
    """Check PO syntax using msgfmt when usable, falling back to pure-Python validation."""
    if not po_path.is_file():
        return []
    utf8_errors = _validate_po_utf8_file(po_path)
    if utf8_errors:
        return utf8_errors
    header = _read_po_header_block(po_path)
    header_charset_errors = _validate_po_header_charset(po_path, header[1]) if header is not None else []
    header_has_utf8_charset = (
        header is not None and not header_charset_errors and _po_charset_is_utf8(_po_header_charset(header[1]))
    )
    actual_msgfmt = msgfmt_path if msgfmt_path is not None else _find_msgfmt()
    if actual_msgfmt is not None and actual_msgfmt.is_file() and header_has_utf8_charset:
        assert header is not None
        errors = _check_po_syntax_with_msgfmt(po_path, actual_msgfmt, _verified_charset=True)
        if not errors:
            nplurals, plural_errors = _validate_po_plural_forms(po_path, header[1])
            errors.extend(plural_errors)
            if not plural_errors:
                try:
                    errors.extend(_check_po_plural_record_counts(po_path, nplurals))
                except Exception as exc:
                    errors.append(f"{po_path.name}: PO syntax error: {exc}")
        return errors
    return _check_po_syntax_fallback(po_path, _validated_utf8=True)


def _check_po_newline_parity(po_name: str, source: str, translated: str, label: str) -> list[str]:
    if not translated:
        return []
    errors: list[str] = []
    if source.startswith("\n") != translated.startswith("\n"):
        errors.append(f"{po_name}: leading newline mismatch between msgid and {label} for {_message_preview(source)!r}")
    if source.endswith("\n") != translated.endswith("\n"):
        errors.append(
            f"{po_name}: trailing newline mismatch between msgid and {label} for {_message_preview(source)!r}"
        )
    return errors


def _check_po_syntax_fallback(po_path: Path, *, _validated_utf8: bool = False) -> list[str]:
    """Pure-Python PO syntax validation when msgfmt is unavailable."""
    if not po_path.is_file():
        return []
    if not _validated_utf8:
        utf8_errors = _validate_po_utf8_file(po_path)
        if utf8_errors:
            return utf8_errors
    errors: list[str] = []
    seen_keys: set[tuple[str | None, str]] = set()
    declared_nplurals: int | None = None
    has_plural_header_errors = False
    try:
        records = _iter_po_full_records(po_path)
        for rec in records:
            key = (rec.msgctxt, rec.msgid)
            if key in seen_keys:
                errors.append(f"{po_path.name}: duplicate message definition for {_message_preview(rec.msgid)!r}")
            else:
                seen_keys.add(key)
            if rec.msgctxt is None and rec.msgid == "":
                errors.extend(_validate_po_header_charset(po_path, rec.msgstr))
                nplurals, plural_errors = _validate_po_plural_forms(po_path, rec.msgstr)
                if plural_errors:
                    has_plural_header_errors = True
                    errors.extend(plural_errors)
                if nplurals is not None:
                    declared_nplurals = nplurals
                continue
            if rec.is_fuzzy:
                continue
            if rec.plural_msgstrs:
                if rec.msgid_plural is not None:
                    errors.extend(_check_po_newline_parity(po_path.name, rec.msgid, rec.msgid_plural, "msgid_plural"))
                for idx, plural_str in enumerate(rec.plural_msgstrs):
                    errors.extend(_check_po_newline_parity(po_path.name, rec.msgid, plural_str, f"msgstr[{idx}]"))
            else:
                errors.extend(_check_po_newline_parity(po_path.name, rec.msgid, rec.msgstr, "msgstr"))
        if not has_plural_header_errors:
            errors.extend(_check_po_plural_record_counts(po_path, declared_nplurals, records=records))
    except Exception as exc:
        errors.append(f"{po_path.name}: PO syntax error: {exc}")
    return errors


_OBSOLETE_MSGID_RE = re.compile(r"^\s*#~\s*msgid\b")
_OBSOLETE_MSGCTXT_RE = re.compile(r"^\s*#~\s*msgctxt\b")


def _purge_obsolete_po_entries(text: str) -> tuple[str, int]:
    if not text.strip():
        return "", 0
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = re.split(r"\n[ \t]*\n+", normalized.strip())
    kept: list[str] = []
    removed = 0
    for paragraph in paragraphs:
        lines = paragraph.split("\n")
        if not any(line.lstrip().startswith("#~") for line in lines):
            kept.append(paragraph)
            continue
        obs_msgids = sum(1 for line in lines if _OBSOLETE_MSGID_RE.match(line))
        if obs_msgids:
            removed += obs_msgids
        elif any(_OBSOLETE_MSGCTXT_RE.match(line) for line in lines):
            removed += 1
        kept_lines: list[str] = []
        pending_comments: list[str] = []
        for line in lines:
            stripped_line = line.lstrip()
            if stripped_line.startswith("#~"):
                pending_comments.clear()
                continue
            if stripped_line.startswith("#"):
                pending_comments.append(line)
                continue
            if pending_comments:
                kept_lines.extend(pending_comments)
                pending_comments.clear()
            kept_lines.append(line)
        if kept_lines:
            kept.append("\n".join(kept_lines))
    if not kept:
        return "", removed
    return "\n\n".join(kept).rstrip() + "\n", removed


def _run_msgmerge(
    msgmerge_path: Path,
    po_path: Path,
    pot_path: Path,
    output_path: Path,
    label: str,
) -> int:
    clean_input_path: Path | None = None
    merge_input_path = po_path
    pre_removed = 0
    try:
        has_bom = _file_has_utf8_bom(po_path)
        raw_text = po_path.read_text(encoding="utf-8-sig")
        if "#~" in raw_text:
            cleaned_text, pre_removed = _purge_obsolete_po_entries(raw_text)
        else:
            cleaned_text = raw_text
        if has_bom or cleaned_text != raw_text:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=output_path.parent,
                prefix=".msgmerge-clean-",
                suffix=".po",
                delete=False,
            ) as tmp_in:
                clean_input_path = Path(tmp_in.name)
                tmp_in.write(cleaned_text)
            merge_input_path = clean_input_path
        result = subprocess.run(
            [
                str(msgmerge_path),
                "--no-fuzzy-matching",
                "--output-file",
                str(output_path),
                str(merge_input_path),
                str(pot_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_gettext_c_env(),
            check=False,
        )
    finally:
        if clean_input_path is not None:
            clean_input_path.unlink(missing_ok=True)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip() or f"exit code {result.returncode}"
        if _MSGMERGE_CHARSET_ERROR_RE.search(detail):
            raise _MsgmergeCharsetError(f"msgmerge failed for {label}: {detail}")
        raise RuntimeError(f"msgmerge failed for {label}: {detail}")
    merged_text = output_path.read_text(encoding="utf-8-sig")
    merged_text, removed_count = _purge_obsolete_po_entries(merged_text)
    output_path.write_text(merged_text, encoding="utf-8", newline="\n")
    return pre_removed + removed_count


def _verify_merged_po(
    output_path: Path,
    required_msgids: set[str],
    old_msgids: set[str],
    entity_name: str,
    category: str = "catalog",
    string_type: str = "source",
) -> tuple[int, int]:
    merged_catalog = _parse_po(output_path, include_untranslated=True)
    actual_msgids = set(merged_catalog) - {""}
    if actual_msgids != required_msgids:
        missing = sorted(required_msgids - actual_msgids)
        unexpected = sorted(actual_msgids - required_msgids)
        raise RuntimeError(
            f"Merged {category} verification failed for {entity_name}: "
            f"missing={len(missing)}, unexpected={len(unexpected)}"
        )
    new_msgids = required_msgids - old_msgids
    nonempty_new = sorted(msgid for msgid in new_msgids if merged_catalog.get(msgid, ""))
    if nonempty_new:
        raise RuntimeError(
            f"Merged {category} verification failed for {entity_name}: "
            f"{len(nonempty_new)} new {string_type} strings received non-empty translations"
        )
    preserved = len(required_msgids & old_msgids)
    return preserved, len(new_msgids)


_CONTROL_WS_RE = re.compile(r"[\s\x00-\x1f]+")
_UNSAFE_HREF_SCHEMES = ("javascript:", "data:", "vbscript:")


def _is_unsafe_href(url: str, *, unescape_first: bool = False) -> bool:
    candidate = html.unescape(url) if unescape_first else url
    return _CONTROL_WS_RE.sub("", candidate).lower().startswith(_UNSAFE_HREF_SCHEMES)


def _update_po_from_template(
    language_dir: Path,
    msgmerge_path: Path | None,
    required_messages: dict[str, list[str]],
) -> tuple[int, int, int]:
    if language_dir.name == "en":
        raise ValueError("en: English is the source language; cannot update PO file.")
    po_path = language_dir / "LC_MESSAGES" / "nvda.po"

    def _build_ui_entries() -> list[tuple[str, list[str]]]:
        return [
            (msgid, [f"#: {loc}" for loc in sorted(set(locations))])
            for msgid, locations in sorted(required_messages.items(), key=lambda item: item[0].lower())
            if msgid
        ]

    return _merge_po_from_template(
        po_path=po_path,
        pot_path=POT_PATH,
        language=language_dir.name,
        msgmerge_path=msgmerge_path,
        ensure_pot=lambda: _write_pot(required_messages),
        build_entries=_build_ui_entries,
        default_comments=_default_po_comments("translation"),
        init_prefix=".nvda-po-init-",
        update_prefix=".nvda-po-update-",
        category="catalog",
        string_type="source",
    )


def _merge_po_from_template(
    *,
    po_path: Path,
    pot_path: Path,
    language: str,
    msgmerge_path: Path | None,
    ensure_pot: Callable[[], Path],
    build_entries: Callable[[], list[tuple[str, list[str]]]],
    default_comments: list[str],
    init_prefix: str,
    update_prefix: str,
    category: str,
    string_type: str,
    pre_seed_cb: Callable[[], None] | None = None,
) -> tuple[int, int, int]:
    existed_before = po_path.is_file()
    created_dirs: list[Path] = []
    seeded_blank_po = False
    if not existed_before:
        if pre_seed_cb is not None:
            pre_seed_cb()
        if not po_path.is_file():
            missing_parent = po_path.parent
            while not missing_parent.exists() and missing_parent != missing_parent.parent:
                created_dirs.append(missing_parent)
                missing_parent = missing_parent.parent
            po_path.parent.mkdir(parents=True, exist_ok=True)
            if not pot_path.is_file():
                ensure_pot()
            pot_text = pot_path.read_text(encoding="utf-8-sig")
            po_text = pot_text.replace('"Language: \\n"', f'"Language: {_po_escape(language)}\\n"', 1)
            _atomic_write_text(po_path, po_text, prefix=init_prefix)
            seeded_blank_po = True

    temporary_path: Path | None = None
    try:
        old_uncontextualized: dict[str, str] = {}
        old_uncontextualized_fuzzy: set[str] = set()
        for ctx, msgid, msgstr, is_fuzzy in _iter_po_records(po_path):
            if ctx is not None:
                continue
            old_uncontextualized[msgid] = msgstr
            if is_fuzzy and msgid:
                old_uncontextualized_fuzzy.add(msgid)
            elif msgid:
                old_uncontextualized_fuzzy.discard(msgid)
        if not pot_path.is_file():
            ensure_pot()
        entry_specs = build_entries()
        required_msgids = {msgid for msgid, _ in entry_specs if msgid}
        old_msgids = set() if seeded_blank_po else (set(old_uncontextualized) - {""})
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=po_path.parent,
            prefix=update_prefix,
            suffix=".tmp",
            delete=False,
        ) as temporary_stream:
            temporary_path = Path(temporary_stream.name)

        use_internal_merger = msgmerge_path is None or not _po_has_utf8_charset(po_path)
        if not use_internal_merger and msgmerge_path is not None:
            try:
                removed_count = _run_msgmerge(msgmerge_path, po_path, pot_path, temporary_path, language)
            except _MsgmergeCharsetError:
                use_internal_merger = True
        if use_internal_merger:
            old_comments = _extract_po_header_comments(po_path)
            header_lines = _merge_po_header(
                old_uncontextualized.get("", ""),
                language=language,
                comments=old_comments,
                default_comments=default_comments,
            )
            merged_entries = [
                (
                    msgid,
                    comment_lines,
                    old_uncontextualized.get(msgid, ""),
                    msgid in old_uncontextualized_fuzzy,
                )
                for msgid, comment_lines in entry_specs
            ]
            temporary_path.write_text(
                _format_po_document(header_lines, merged_entries),
                encoding="utf-8",
                newline="\n",
            )
            _, pre_obsolete = _purge_obsolete_po_entries(po_path.read_text(encoding="utf-8-sig"))
            removed_count = len(old_msgids - required_msgids) + pre_obsolete

        preserved_count, new_count = _verify_merged_po(
            temporary_path,
            required_msgids,
            old_msgids,
            language,
            category=category,
            string_type=string_type,
        )
        temporary_path.replace(po_path)
        temporary_path = None
        return preserved_count, new_count, removed_count
    except Exception:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
            temporary_path = None
        if not existed_before:
            po_path.unlink(missing_ok=True)
            for created_dir in created_dirs:
                with contextlib.suppress(OSError):
                    created_dir.rmdir()
        raise
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _root_brace_field(field_name: str) -> str:
    return field_name.split(".", 1)[0].split("[", 1)[0]


def _format_set(message: str) -> set[str]:
    fields: set[str] = set()
    try:
        for _literal, field_name, _format_spec, _conversion in string.Formatter().parse(message):
            if field_name:
                fields.add("{" + _root_brace_field(field_name) + "}")
    except ValueError:
        return set(PLACEHOLDER_RE.findall(message))
    return fields


_STD_FORMAT_SPEC_RE = re.compile(r"^(?:[^}\n]?[<>=^])?[+\- ]?z?#?0?\d*[_,]?(?:\.\d+[_,]?)?[bcdeEfFgGnosxX%]?$")
_URL_PERCENT_RE = re.compile(r"(?:https?|ftps?)://(?:[^\s<>\"'()]|\([^()\s]*\))+|mailto:[^\s<>\"')]+")
_INT_FORMAT_TYPES = frozenset({"b", "c", "d", "o", "x", "X"})
_FLOAT_FORMAT_TYPES = frozenset({"e", "E", "f", "F", "g", "G", "%"})


_ALIGN_SPEC_RE = re.compile(r"^(?:[^}\n]?([<>=^]))")


def _spec_has_numeric_only_flags(simplified_spec: str) -> bool:
    align_match = _ALIGN_SPEC_RE.match(simplified_spec)
    if align_match:
        if align_match.group(1) == "=":
            return True
        rest = simplified_spec[align_match.end() :]
    else:
        rest = simplified_spec
    if not rest:
        return False
    return rest[0] in "+- z#0" or "," in rest or "_" in rest


def _brace_presentation_family(format_spec: str, conversion: str | None) -> str:
    simplified = re.sub(r"\{[^{}]*\}", "1", format_spec) if format_spec else ""
    spec_type = simplified[-1] if simplified and simplified[-1] in "bcdeEfFgGnosxX%" else ""
    if conversion in ("r", "s", "a"):
        if spec_type not in ("", "s") or _spec_has_numeric_only_flags(simplified):
            return "invalid_str_conv"
        return "str"
    if not simplified:
        return "any"
    if spec_type in _INT_FORMAT_TYPES:
        return "int"
    if spec_type in _FLOAT_FORMAT_TYPES:
        return "float"
    if spec_type == "n":
        return "num"
    if spec_type == "s":
        return "str"
    if _spec_has_numeric_only_flags(simplified):
        return "num"
    return "any"


def _collect_brace_field_families(text: str) -> dict[str, set[str]]:
    families: dict[str, set[str]] = {}
    auto_idx = 0
    for _literal, field_name, format_spec, conversion in string.Formatter().parse(text):
        if field_name is None:
            continue
        if field_name == "":
            key = f"#{auto_idx}"
            auto_idx += 1
        else:
            key = "{" + field_name + "}"
        families.setdefault(key, set()).add(_brace_presentation_family(format_spec or "", conversion))
    return families


def _brace_family_compatible(src_families: set[str], dst_family: str) -> bool:
    if dst_family == "any":
        return True
    if dst_family == "invalid_str_conv":
        return False
    if dst_family == "str":
        return "str" in src_families or "any" in src_families
    if dst_family == "int":
        return "int" in src_families
    if dst_family == "float":
        return bool(src_families & {"float", "int"})
    if dst_family == "num":
        return bool(src_families & {"num", "int", "float"})
    return False


def _strip_escaped_and_url_percents(text: str) -> str:
    return _URL_PERCENT_RE.sub(
        lambda m: re.sub(r"%[0-9A-Fa-f]{2}", "", m.group(0)),
        text.replace("%%", ""),
    )


def _has_stray_percent(text: str) -> bool:
    cleaned = _strip_escaped_and_url_percents(text)
    cleaned = RE_NAMED_PERCENT.sub("", cleaned)
    cleaned = RE_UNNAMED_PERCENT.sub("", cleaned)
    return "%" in cleaned


def _collect_brace_fields(
    text: str,
    brace_formats: set[str],
    unnumbered: list[int],
    format_specs: list[str] | None = None,
) -> None:
    for _literal, field_name, format_spec, conversion in string.Formatter().parse(text):
        if field_name is None:
            continue
        if conversion is not None and conversion not in ("r", "s", "a"):
            raise ValueError(f"invalid conversion specifier !{conversion}")
        root_name = _root_brace_field(field_name)
        if root_name:
            brace_formats.add("{" + field_name + "}")
        else:
            unnumbered[0] += 1
        if format_spec:
            if format_specs is not None:
                format_specs.append(format_spec)
            _collect_brace_fields(format_spec, brace_formats, unnumbered, format_specs)


def _has_invalid_standard_format_spec(text: str) -> bool:
    specs: list[str] = []
    try:
        _collect_brace_fields(text, set(), [0], specs)
    except ValueError:
        return True
    for spec in specs:
        simplified = re.sub(r"\{[^{}]*\}", "1", spec)
        if not _STD_FORMAT_SPEC_RE.match(simplified):
            return True
    return False


def _get_interpolations(text: str) -> tuple[list[str], set[str], set[str], int]:
    cleaned_percent = _strip_escaped_and_url_percents(text)
    unnamed_percent = RE_UNNAMED_PERCENT.findall(cleaned_percent)
    named_percent = set(RE_NAMED_PERCENT.findall(cleaned_percent))
    brace_formats: set[str] = set()
    unnumbered_count = [0]
    try:
        _collect_brace_fields(text, brace_formats, unnumbered_count)
    except ValueError:
        brace_formats.clear()
        unnumbered_count[0] = 0
        cleaned_braces = text.replace("{{", "").replace("}}", "")
        for m in RE_FORMAT.finditer(cleaned_braces):
            raw_field = m.group(1)
            if _root_brace_field(raw_field):
                brace_formats.add("{" + raw_field + "}")
            else:
                unnumbered_count[0] += 1
    return unnamed_percent, named_percent, brace_formats, unnumbered_count[0]


def _has_malformed_braces(text: str) -> bool:
    try:
        _collect_brace_fields(text, set(), [0])
    except ValueError:
        return True
    return False


def _check_format_interpolations(msgid: str, msgstr: str) -> list[str]:
    if not msgstr.strip():
        return []
    id_unnamed, id_named, id_braces, id_empty = _get_interpolations(msgid)
    str_unnamed, str_named, str_braces, str_empty = _get_interpolations(msgstr)
    alerts: list[str] = []

    if (id_braces or id_empty) and not _has_malformed_braces(msgid):
        if _has_malformed_braces(msgstr):
            alerts.append("malformed brace format string: unmatched '{', '}', or invalid conversion")
        elif not _has_invalid_standard_format_spec(msgid) and _has_invalid_standard_format_spec(msgstr):
            alerts.append("invalid brace format specifier")
        else:
            try:
                id_families = _collect_brace_field_families(msgid)
                str_families = _collect_brace_field_families(msgstr)
            except ValueError:
                id_families = {}
                str_families = {}
            for field_key, dst_fams in sorted(str_families.items()):
                src_fams = id_families.get(field_key)
                if not src_fams:
                    continue
                for dst_fam in sorted(dst_fams):
                    if not _brace_family_compatible(src_fams, dst_fam):
                        alerts.append(f"incompatible brace format specifier for {field_key}")
                        break

    if (id_unnamed or id_named) and not _has_stray_percent(msgid) and _has_stray_percent(msgstr):
        alerts.append("unescaped '%' in percent-formatted string")

    if id_unnamed != str_unnamed:
        if id_unnamed:
            alerts.append(f"unnamed percent interpolations differ: expected {id_unnamed}, got {str_unnamed}")
        else:
            alerts.append(f"unexpected presence of unnamed percent interpolations: {str_unnamed}")

    missing_named = id_named - str_named
    if missing_named:
        alerts.append(f"missing named percent interpolation: {sorted(missing_named)}")
    extra_named = str_named - id_named
    if extra_named:
        alerts.append(f"extra named percent interpolation: {sorted(extra_named)}")

    missing_braces = id_braces - str_braces
    if missing_braces:
        alerts.append(f"missing brace format interpolation: {sorted(missing_braces)}")
    extra_braces = str_braces - id_braces
    if extra_braces:
        alerts.append(f"extra brace format interpolation: {sorted(extra_braces)}")

    if id_empty != str_empty:
        if id_empty:
            alerts.append(f"unnumbered brace format count mismatch: expected {id_empty}, got {str_empty}")
        else:
            alerts.append(f"unexpected presence of unnumbered brace format: got {str_empty}")

    return alerts


def _html_security_alerts_from_scan(
    scanner: _HtmlTagScanner,
    *,
    include_hrefs: bool = True,
    allow_doc_head_meta: bool = False,
) -> list[str]:
    alerts: list[str] = []
    for tag in sorted(set(scanner.open_tags + scanner.close_tags)):
        if tag in DANGEROUS_HTML_TAGS:
            if tag == "meta" and allow_doc_head_meta and not scanner.unsafe_meta_tag:
                continue
            alerts.append(f"disallowed HTML tag: <{tag}>")
    if scanner.found_event_handler:
        alerts.append("disallowed inline event handler in HTML tag")
    if scanner.found_inline_style:
        alerts.append("disallowed inline style attribute in HTML tag")
    alerts.extend(scanner.unsafe_attr_alerts)
    if include_hrefs:
        for href in sorted(html.unescape(h).strip() for h in scanner.hrefs):
            if _is_unsafe_href(href):
                alerts.append(f"unsafe <a> href scheme: {href!r}")
    return alerts


def _check_html_security_alerts(text: str, *, allow_doc_head_meta: bool = False) -> list[str]:
    return _html_security_alerts_from_scan(
        _scan_html_markup(text),
        include_hrefs=True,
        allow_doc_head_meta=allow_doc_head_meta,
    )


def _check_doc_html_security(html_text: str, source_name: str) -> list[str]:
    return [
        f"{source_name}: HTML security issue: {alert}"
        for alert in _check_html_security_alerts(html_text, allow_doc_head_meta=True)
    ]


def _check_html_tag_interpolations(
    msgid: str,
    msgstr: str,
    *,
    strict_unknown_tags: bool = True,
) -> list[str]:
    if not msgstr.strip():
        return []
    alerts: list[str] = []

    msgid_scan = _scan_html_markup(msgid)
    msgstr_scan = _scan_html_markup(msgstr)

    if msgstr_scan.malformed_comments > 0 or (
        msgstr_scan.stray_close_comments > 0 and msgstr_scan.stray_close_comments != msgid_scan.stray_close_comments
    ):
        open_comments = msgstr_scan.valid_comments + msgstr_scan.malformed_comments
        close_comments = msgstr_scan.valid_comments + msgstr_scan.stray_close_comments
        alerts.append(f"unbalanced HTML comment: {open_comments} open vs {close_comments} close")

    # 1. Disallowed dangerous tags and event handlers check
    alerts.extend(_html_security_alerts_from_scan(msgstr_scan, include_hrefs=False))

    if strict_unknown_tags:
        relevant_tags: set[str] | None = None
    else:
        closed_tags = set(msgid_scan.close_tags) | set(msgstr_scan.close_tags)
        relevant_tags = set(_KNOWN_HTML_AND_MATHML_TAGS) | closed_tags

    def _is_relevant(tag_name: str) -> bool:
        return relevant_tags is None or tag_name in relevant_tags

    open_tags = [t for t in msgstr_scan.open_tags if _is_relevant(t)]
    close_tags = [t for t in msgstr_scan.close_tags if _is_relevant(t)]

    # 2. Balanced count check for each tag
    all_tag_names = set(open_tags + close_tags) - ALL_VOID_HTML_TAGS
    for tag in sorted(all_tag_names):
        o = open_tags.count(tag)
        c = close_tags.count(tag)
        if o != c:
            alerts.append(f"unbalanced <{tag}> tag: {o} open vs {c} close")

    # 3. Stack-based nesting order check
    stack: list[str] = []
    for is_close, tag_name in msgstr_scan.tokens:
        if not _is_relevant(tag_name):
            continue
        if tag_name in ALL_VOID_HTML_TAGS:
            if is_close:
                alerts.append(f"unexpected closing tag for void element </{tag_name}>")
            continue
        if not is_close:
            stack.append(tag_name)
        else:
            if not stack:
                alerts.append(f"closing </{tag_name}> tag without matching opening tag")
            else:
                top = stack.pop()
                if top != tag_name:
                    alerts.append(f"mismatched closing tag: expected </{top}>, got </{tag_name}>")

    id_open = [t for t in msgid_scan.open_tags if _is_relevant(t)]
    str_open = open_tags

    # 4. Missing tags and unexpected extra tags
    missing_tags = set(id_open) - set(str_open)
    if missing_tags:
        alerts.append(f"missing HTML tag: {sorted(missing_tags)}")

    extra_tags = set(str_open) - set(id_open)
    if extra_tags:
        alerts.append(f"unexpected HTML tag: {sorted(extra_tags)}")

    # 5. Strict tags count check
    for strict_tag in ("a", "code", "kbd"):
        id_cnt = id_open.count(strict_tag)
        str_cnt = str_open.count(strict_tag)
        if id_cnt != str_cnt:
            alerts.append(f"<{strict_tag}> tag count mismatch: expected {id_cnt}, got {str_cnt}")

    for other_tag in ("strong", "em", "b", "i"):
        id_cnt = id_open.count(other_tag)
        str_cnt = str_open.count(other_tag)
        if str_cnt < id_cnt:
            alerts.append(f"missing <{other_tag}> tag: expected at least {id_cnt}, got {str_cnt}")

    # 6. Href check and scheme safety check
    id_hrefs = sorted(html.unescape(h).strip() for h in msgid_scan.hrefs)
    str_hrefs = sorted(html.unescape(h).strip() for h in msgstr_scan.hrefs)
    if id_hrefs != str_hrefs:
        alerts.append(f"<a> href mismatch: expected {id_hrefs}, got {str_hrefs}")

    for href in str_hrefs:
        if _is_unsafe_href(href):
            alerts.append(f"unsafe <a> href scheme: {href!r}")

    return alerts


def _message_preview(message: str, limit: int = 120) -> str:
    preview = message.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    if len(preview) > limit:
        preview = preview[: limit - 3] + "..."
    return preview


def _check_string_interpolations(
    msgid: str,
    msgstr: str,
    target_label: str,
    lang_name: str,
    *,
    context_phrase: str | None = None,
    always_check_html: bool = False,
) -> list[str]:
    alerts: list[str] = []
    scope = f"in {context_phrase} " if context_phrase else ""
    for err in _check_format_interpolations(msgid, msgstr):
        alerts.append(f"{lang_name}: placeholder mismatch {scope}for {target_label}: {err}")
    if always_check_html or "<" in msgid or "<" in msgstr:
        for err in _check_html_tag_interpolations(msgid, msgstr, strict_unknown_tags=always_check_html):
            alerts.append(f"{lang_name}: HTML tag issue {scope}for {target_label}: {err}")
    return alerts


def _plural_zero_info(po_path: Path | None) -> tuple[bool, bool]:
    """Return (form0_used_for_non_one, is_nplurals_one) from the PO Plural-Forms header."""
    if po_path is None or not po_path.is_file():
        return False, False
    header = _read_po_header_block(po_path)
    if header is None:
        return False, False
    nplurals, plural_errors = _validate_po_plural_forms(po_path, header[1])
    if plural_errors or nplurals is None:
        return False, False
    if nplurals == 1:
        return True, True
    for line in _split_lf(header[1]):
        match = _PO_PLURAL_FORMS_HEADER_RE.match(line.strip())
        if match:
            parsed = _PO_PLURAL_FORMS_VALUE_RE.match(match.group(1).strip())
            if parsed:
                try:
                    plural_fn = gettext.c2py(parsed.group(2).strip())
                except ValueError:
                    return False, False
                return any(int(plural_fn(sample)) == 0 for sample in range(201) if sample != 1), False
    return False, False


def _check_catalog(
    language_dir: Path,
    catalog: dict[str, str],
    checks: set[str] | None = None,
    required_messages: dict[str, list[str]] | None = None,
    fuzzy_msgids: set[str] | None = None,
    *,
    compiled_catalog: dict[str, str] | None = None,
    po_path: Path | None = None,
) -> list[str]:
    active_checks = DEFAULT_UI_CHECKS if checks is None else checks
    completeness_catalog = catalog if compiled_catalog is None else compiled_catalog
    plural_records: dict[str, _PoRecord] = {}
    if po_path is not None and po_path.is_file():
        for rec in _iter_po_full_records(po_path):
            if rec.msgctxt is None and rec.msgid and rec.plural_msgstrs:
                plural_records[rec.msgid] = rec
    plural_zero_non_one, plural_is_one = _plural_zero_info(po_path) if plural_records else (False, False)
    errors: list[str] = []
    checked_msgids: set[str] = set()
    if CHECK_MANIFEST in active_checks:
        manifest_values = _manifest_values()
        for key in MANIFEST_KEYS:
            msgid = manifest_values.get(key)
            if not msgid:
                errors.append(f"{language_dir.name}: manifest field {key!r} could not be read.")
                continue
            msgstr = completeness_catalog.get(msgid, "")
            if not msgstr.strip():
                errors.append(
                    f"{language_dir.name}: missing translation for manifest {key}: {_message_preview(msgid)!r}"
                )
                continue
            if CHECK_PLACEHOLDERS in active_checks:
                errors.extend(_check_string_interpolations(msgid, msgstr, f"manifest {key}", language_dir.name))
                checked_msgids.add(msgid)
    if CHECK_PLACEHOLDERS in active_checks:
        for msgid, msgstr in catalog.items():
            if msgid and msgid not in checked_msgids:
                plural_rec = plural_records.get(msgid)
                if plural_rec is not None and plural_rec.msgid_plural is not None and plural_zero_non_one:
                    singular_errs = _check_string_interpolations(
                        msgid, msgstr, repr(_message_preview(msgid)), language_dir.name
                    )
                    if singular_errs:
                        plural_errs = _check_string_interpolations(
                            plural_rec.msgid_plural,
                            msgstr,
                            repr(_message_preview(plural_rec.msgid_plural)),
                            language_dir.name,
                        )
                        if plural_errs:
                            errors.extend(plural_errs if plural_is_one else singular_errs)
                else:
                    errors.extend(
                        _check_string_interpolations(msgid, msgstr, repr(_message_preview(msgid)), language_dir.name)
                    )
    if CHECK_UI in active_checks and required_messages is not None:
        for msgid, locations in sorted(required_messages.items()):
            plural_rec = plural_records.get(msgid)
            if plural_rec is not None and not plural_rec.is_fuzzy:
                missing_plural = [idx for idx, text in enumerate(plural_rec.plural_msgstrs) if not text.strip()]
                if missing_plural:
                    for idx in missing_plural:
                        errors.append(
                            f"{language_dir.name}: missing plural translation msgstr[{idx}] for "
                            f"{_message_preview(msgid)!r} at {', '.join(locations[:3])}"
                        )
                    continue
            if not completeness_catalog.get(msgid, "").strip():
                errors.append(
                    f"{language_dir.name}: missing translation for {_message_preview(msgid)!r} "
                    f"at {', '.join(locations[:3])}"
                )
    if CHECK_OBSOLETE in active_checks and required_messages is not None:
        current_msgids = set(required_messages)
        for msgid in sorted(catalog):
            if not msgid or msgid in current_msgids:
                continue
            errors.append(f"{language_dir.name}: obsolete source string in nvda.po: {_message_preview(msgid)!r}")
    if CHECK_FUZZY in active_checks and fuzzy_msgids:
        for msgid in sorted(fuzzy_msgids):
            errors.append(f"{language_dir.name}: fuzzy translation requires review for {_message_preview(msgid)!r}")
    return errors


def _check_po_extra_interpolations(
    po_path: Path,
    lang_name: str,
    checked_catalog: dict[str, str],
    *,
    context_phrase: str | None = None,
    always_check_html: bool = False,
) -> list[str]:
    """Validate placeholders on plural forms (msgstr[1..]) and shadowed msgctxt entries."""
    if not po_path.is_file():
        return []
    errors: list[str] = []
    for rec in _iter_po_full_records(po_path):
        if not rec.msgid:
            continue
        if rec.msgstr and checked_catalog.get(rec.msgid) != rec.msgstr:
            label = (
                f"{rec.msgctxt!r}:{_message_preview(rec.msgid)!r}"
                if rec.msgctxt is not None
                else repr(_message_preview(rec.msgid))
            )
            errors.extend(
                _check_string_interpolations(
                    rec.msgid,
                    rec.msgstr,
                    label,
                    lang_name,
                    context_phrase=context_phrase,
                    always_check_html=always_check_html,
                )
            )
        plural_source = rec.msgid_plural if rec.msgid_plural is not None else rec.msgid
        for plural_idx, plural_str in enumerate(rec.plural_msgstrs[1:], start=1):
            if plural_str:
                errors.extend(
                    _check_string_interpolations(
                        plural_source,
                        plural_str,
                        f"{_message_preview(plural_source)!r} [plural {plural_idx}]",
                        lang_name,
                        context_phrase=context_phrase,
                        always_check_html=always_check_html,
                    )
                )
    return errors


def _compile_mo(catalog: dict[str, str], output_path: Path) -> None:
    mo_catalog = dict(catalog)
    header = mo_catalog.get("", "")
    header_charset = _po_header_charset(header)
    if header_charset is None:
        if header and not header.endswith("\n"):
            header += "\n"
        mo_catalog[""] = header + "Content-Type: text/plain; charset=UTF-8\n"
    elif not _po_charset_is_utf8(header_charset):
        replaced_lines: list[str] = []
        for line in _split_lf(header):
            if _PO_CONTENT_TYPE_CHARSET_RE.match(line.strip()):
                replaced_lines.append(_PO_CHARSET_RE.sub("charset=UTF-8", line, count=1))
            else:
                replaced_lines.append(line)
        trailing_newline = "\n" if header.endswith("\n") else ""
        mo_catalog[""] = "\n".join(replaced_lines) + trailing_newline

    encoded_entries = sorted((key.encode("utf-8"), mo_catalog[key].encode("utf-8")) for key in mo_catalog)
    ids = [k for k, _ in encoded_entries]
    strs = [v for _, v in encoded_entries]

    key_table_offset = 7 * 4
    value_table_offset = key_table_offset + len(encoded_entries) * 8
    string_offset = value_table_offset + len(encoded_entries) * 8

    key_offsets: list[tuple[int, int]] = []
    current_offset = string_offset
    for value in ids:
        key_offsets.append((len(value), current_offset))
        current_offset += len(value) + 1

    value_offsets: list[tuple[int, int]] = []
    for value in strs:
        value_offsets.append((len(value), current_offset))
        current_offset += len(value) + 1

    data = bytearray()
    data.extend(
        struct.pack(
            "<IIIIIII",
            0x950412DE,
            0,
            len(encoded_entries),
            key_table_offset,
            value_table_offset,
            0,
            0,
        )
    )
    for length, offset in key_offsets:
        data.extend(struct.pack("<II", length, offset))
    for length, offset in value_offsets:
        data.extend(struct.pack("<II", length, offset))
    for value in ids:
        data.extend(value + b"\0")
    for value in strs:
        data.extend(value + b"\0")

    _atomic_write_bytes(output_path, bytes(data), prefix=".nvda-mo-")


def _compile_mo_file(
    po_path: Path,
    output_mo_path: Path,
    catalog: dict[str, str],
    msgfmt_path: Path | None = None,
) -> None:
    """Compile a PO file to MO, preferring msgfmt if available with pure-Python fallback."""
    actual_msgfmt = msgfmt_path if msgfmt_path is not None else _find_msgfmt()
    if actual_msgfmt is not None and actual_msgfmt.is_file() and po_path.is_file() and _po_has_utf8_charset(po_path):
        tmp_mo: Path | None = None
        try:
            output_mo_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=output_mo_path.parent,
                prefix=f".tmp-{output_mo_path.name}.",
                suffix=".mo",
                delete=False,
            ) as tmp_handle:
                tmp_mo = Path(tmp_handle.name)
            res = _run_msgfmt_command(actual_msgfmt, tmp_mo, po_path)
            if res.returncode == 0 and tmp_mo.is_file():
                tmp_mo.replace(output_mo_path)
                tmp_mo = None
                return
            stderr_text = res.stderr.strip()
            if not _MSGMERGE_CHARSET_ERROR_RE.search(stderr_text):
                detail = "; ".join(_filter_msgfmt_error_lines(stderr_text)) or f"exit code {res.returncode}"
                raise ValueError(f"{po_path.name}: msgfmt failed: {detail}")
        except OSError:
            pass
        finally:
            if tmp_mo is not None:
                tmp_mo.unlink(missing_ok=True)
    fallback_catalog = _build_mo_catalog_from_po(po_path) if po_path.is_file() else catalog
    _compile_mo(fallback_catalog, output_mo_path)


def _extract_manifest_field(text: str, key: str) -> str | None:
    """Extract a top-level INI manifest field while skipping triple-quoted multiline values."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    pos = 0
    length = len(normalized)
    while pos < length:
        line_end = normalized.find("\n", pos)
        if line_end == -1:
            line_end = length
        line = normalized[pos:line_end]
        stripped = line.lstrip(" \t")
        if stripped.startswith("["):
            break
        if not stripped or stripped.startswith("#") or "=" not in line:
            pos = line_end + 1
            continue
        eq_idx = line.find("=")
        field_name = line[:eq_idx].strip()
        value_start = pos + eq_idx + 1
        while value_start < line_end and normalized[value_start] in (" ", "\t"):
            value_start += 1
        if normalized.startswith('"""', value_start) or normalized.startswith("'''", value_start):
            quote = normalized[value_start : value_start + 3]
            scan = value_start + 3
            end_idx = normalized.find(quote, scan)
            while end_idx != -1:
                after_quote = end_idx + 3
                close_line_end = normalized.find("\n", after_quote)
                if close_line_end == -1:
                    close_line_end = length
                trailing = normalized[after_quote:close_line_end].lstrip(" \t")
                if not trailing or trailing.startswith("#"):
                    if field_name == key:
                        return normalized[scan:end_idx]
                    pos = length if close_line_end == length else close_line_end + 1
                    break
                end_idx = normalized.find(quote, end_idx + 1)
            else:
                pos = length
            continue
        if field_name == key:
            value_rest = normalized[value_start:line_end]
            if value_rest and value_rest[0] in ('"', "'"):
                quote_char = value_rest[0]
                close_idx = value_rest.find(quote_char, 1)
                while close_idx != -1:
                    trailing = value_rest[close_idx + 1 :].lstrip(" \t")
                    if not trailing or trailing.startswith("#"):
                        return value_rest[1:close_idx]
                    close_idx = value_rest.find(quote_char, close_idx + 1)
            unquoted = value_rest.split("#", 1)[0].strip()
            if unquoted:
                return unquoted
        pos = line_end + 1
    return None


def _manifest_values() -> dict[str, str]:
    text = MANIFEST_SOURCE.read_text(encoding="utf-8-sig")
    values: dict[str, str] = {}
    for key in MANIFEST_KEYS:
        extracted = _extract_manifest_field(text, key)
        if extracted is not None:
            values[key] = extracted
    return values


def _quote_manifest_value(value: str) -> str:
    cleaned = value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
    if '"' not in cleaned:
        return f'"{cleaned}"'
    if "'" not in cleaned:
        return f"'{cleaned}'"
    return _format_multiline_manifest_value(cleaned)


def _format_multiline_manifest_value(value: str) -> str:
    formatted = value.replace("\r\n", "\n").replace("\r", "\n")
    if '"""' not in formatted:
        if formatted.endswith('"'):
            formatted += "\n"
        return f'"""{formatted}"""'
    if "'''" not in formatted:
        if formatted.endswith("'"):
            formatted += "\n"
        return f"'''{formatted}'''"
    raise ValueError("Manifest value cannot contain both triple double-quotes and triple single-quotes.")


def _write_translated_manifest(language_dir: Path, catalog: dict[str, str]) -> None:
    values = _manifest_values()
    lines: list[str] = []
    if "summary" in values:
        summary = catalog.get(values["summary"])
        if not summary or not summary.strip():
            summary = values["summary"]
        lines.append(f"summary = {_quote_manifest_value(summary)}\n")
    for key in ("description", "changelog"):
        if key in values:
            translated = catalog.get(values[key])
            if not translated or not translated.strip():
                translated = values[key]
            lines.append(f"{key} = {_format_multiline_manifest_value(translated)}\n")
    _atomic_write_text(language_dir / "manifest.ini", "".join(lines), prefix=".manifest-")


def _supported_nvda_languages(locale_dir: Path) -> set[str] | None:
    if not locale_dir.is_dir():
        return None
    return {path.name for path in locale_dir.iterdir() if path.is_dir()}


def _supported_nvda_languages_from_dirs(locale_dirs: list[Path]) -> tuple[set[str] | None, list[Path]]:
    supported: set[str] = set()
    found_dirs: list[Path] = []
    for locale_dir in locale_dirs:
        languages = _supported_nvda_languages(locale_dir)
        if languages is None:
            continue
        found_dirs.append(locale_dir)
        supported.update(languages)
    if not found_dirs:
        return None, []
    supported.add("en")
    return supported, found_dirs


def _normalize_language_code(language: str) -> str:
    raw = language.strip().replace("-", "_")
    if not raw:
        return ""
    parts = [part for part in raw.split("_") if part]
    if not parts:
        return ""
    normalized: list[str] = [parts[0].lower()]
    for part in parts[1:]:
        if len(part) == 4 and part.isalpha():
            normalized.append(part.title())
        else:
            normalized.append(part.upper())
    return "_".join(normalized)


_WINDOWS_RESERVED_DIR_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)
_INVALID_LOCALE_DIR_CHARS_RE = re.compile(r'[\s\x00-\x1f<>:"/\\|?*]')


def _resolve_target_directories(
    requested_languages: list[str] | None,
    base_dir: Path,
    folder_type_name: str,
    en_source_msg: str,
    allow_create: bool = False,
    include_en: bool = False,
    create_dirs: bool = True,
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    if requested_languages:
        target: list[str] = []
        dirs_to_create: list[tuple[str, Path]] = []
        for raw in requested_languages:
            codes = [c.strip() for c in raw.split(",")] if "," in raw else [raw]
            for language in codes:
                norm = _normalize_language_code(language)
                if not norm:
                    errors.append("empty language code.")
                    continue
                if (
                    norm in (".", "..")
                    or norm.startswith(".")
                    or norm.endswith(".")
                    or _INVALID_LOCALE_DIR_CHARS_RE.search(norm)
                    or norm.split(".", 1)[0].rstrip(".").upper() in _WINDOWS_RESERVED_DIR_NAMES
                ):
                    errors.append(f"{norm}: invalid language code.")
                    continue
                if norm == "en":
                    if include_en:
                        if "en" not in target:
                            target.append("en")
                    else:
                        errors.append(f"en: {en_source_msg}")
                    continue
                target_dir = base_dir / norm
                try:
                    resolved_parent = target_dir.resolve().parent
                    resolved_base = base_dir.resolve()
                except OSError:
                    errors.append(f"{norm}: invalid language code.")
                    continue
                if resolved_parent != resolved_base:
                    errors.append(f"{norm}: invalid language code.")
                    continue
                if not target_dir.is_dir():
                    if allow_create:
                        dirs_to_create.append((norm, target_dir))
                    else:
                        errors.append(f"{norm}: {folder_type_name} folder is missing: {_relative_to_addon(target_dir)}")
                        continue
                if norm not in target:
                    target.append(norm)
        # Validate every requested code before creating missing directories on disk.
        if allow_create and create_dirs and not errors:
            for norm, target_dir in dirs_to_create:
                if target_dir.is_dir():
                    continue
                try:
                    target_dir.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    errors.append(f"{norm}: could not create {folder_type_name} folder: {exc}")
                    target = [lang for lang in target if lang != norm]
        return target, errors

    all_langs = _child_directories(base_dir)
    if include_en and (base_dir / "en").is_dir():
        return ["en"] + all_langs, []
    return all_langs, []


def _child_directories(parent: Path) -> list[str]:
    if not parent.is_dir():
        return []
    return sorted(path.name for path in parent.iterdir() if path.is_dir() and path.name != "en")


def _language_dirs(
    requested_languages: list[str] | None,
    allow_create: bool = False,
    *,
    create_dirs: bool = True,
) -> tuple[list[Path], list[str]]:
    names, errors = _resolve_target_directories(
        requested_languages,
        base_dir=LOCALE_DIR,
        folder_type_name="translation",
        en_source_msg="English is the source language; choose another locale to translate.",
        allow_create=allow_create,
        include_en=False,
        create_dirs=create_dirs,
    )
    return [LOCALE_DIR / name for name in names], errors


def _addon_languages() -> list[str]:
    return _child_directories(LOCALE_DIR)


def _addon_doc_languages() -> list[str]:
    return _child_directories(DOC_DIR)


def _doc_target_languages(
    requested_languages: list[str] | None,
    allow_create: bool = False,
    include_en: bool = False,
    *,
    create_dirs: bool = True,
) -> tuple[list[str], list[str]]:
    return _resolve_target_directories(
        requested_languages,
        base_dir=DOC_DIR,
        folder_type_name="documentation",
        en_source_msg="English is the documentation source; choose another locale to translate.",
        allow_create=allow_create,
        include_en=include_en,
        create_dirs=create_dirs,
    )


def _is_rtl_language(language: str) -> bool:
    base = language.strip().replace("-", "_").split("_")[0].lower()
    return base in RTL_LANG_CODES


def _format_html_attrs(attrs: list[tuple[str, str | None]] | dict[str, str | None]) -> str:
    items = attrs.items() if isinstance(attrs, dict) else attrs
    parts: list[str] = []
    for k, v in items:
        if v is None:
            parts.append(f" {k}")
        else:
            escaped_v = html.escape(v, quote=True)
            parts.append(f' {k}="{escaped_v}"')
    return "".join(parts)


_OPTIONAL_DOC_CLOSE_TRIGGERS: dict[str, frozenset[str]] = {
    "p": frozenset(
        {
            "p",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "ul",
            "ol",
            "li",
            "dl",
            "dt",
            "dd",
            "table",
            "tr",
            "th",
            "td",
            "blockquote",
            "pre",
            "hr",
            "div",
            "section",
            "article",
            "aside",
            "details",
            "figure",
            "header",
            "footer",
            "nav",
            "main",
        }
    ),
    "li": frozenset({"li"}),
    "dt": frozenset({"dt", "dd"}),
    "dd": frozenset({"dt", "dd"}),
    "th": frozenset({"th", "td", "tr", "thead", "tbody", "tfoot"}),
    "td": frozenset({"th", "td", "tr", "thead", "tbody", "tfoot"}),
    "tr": frozenset({"tr", "thead", "tbody", "tfoot"}),
}


def _close_optional_doc_tags(stack: list[str], tag_lower: str, flush_cb: Callable[[], None]) -> None:
    while stack:
        top = stack[-1]
        triggers = _OPTIONAL_DOC_CLOSE_TRIGGERS.get(top)
        if triggers is None or tag_lower not in triggers:
            break
        if top in TRANSLATABLE_DOC_TAGS:
            flush_cb()
        stack.pop()


class _BaseDocHtmlParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.current_data: list[str] = []

    def _in_translatable(self) -> bool:
        return bool(self.stack and self.stack[-1] in TRANSLATABLE_DOC_TAGS)

    def _emit_raw(self, text: str) -> None:
        pass

    def _flush_segment(self) -> None:
        pass

    def _on_enter_translatable(self) -> None:
        pass

    def _on_return_to_translatable(self) -> None:
        pass

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        _close_optional_doc_tags(self.stack, tag_lower, self._flush_segment)
        if tag_lower in DOC_STRUCTURAL_CONTAINER_TAGS:
            if self._in_translatable():
                self._flush_segment()
            self.stack.append(tag_lower)
            self._emit_raw(f"<{tag}{_format_html_attrs(attrs)}>")
        elif tag_lower in TRANSLATABLE_DOC_TAGS:
            if self._in_translatable():
                self._flush_segment()
            self.stack.append(tag_lower)
            self._on_enter_translatable()
            self._emit_raw(f"<{tag}{_format_html_attrs(attrs)}>")
        else:
            rendered = f"<{tag}{_format_html_attrs(attrs)}>"
            if self._in_translatable():
                self.current_data.append(rendered)
            else:
                self._emit_raw(rendered)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        _close_optional_doc_tags(self.stack, tag_lower, self._flush_segment)
        attr_str = _format_html_attrs(attrs)
        rendered = f"<{tag}{attr_str}>" if tag_lower in ALL_VOID_HTML_TAGS else f"<{tag}{attr_str}></{tag}>"
        if self._in_translatable():
            self.current_data.append(rendered)
        else:
            self._emit_raw(rendered)

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower in ALL_VOID_HTML_TAGS:
            return
        if tag_lower in self.stack:
            while self.stack:
                top = self.stack.pop()
                if top in TRANSLATABLE_DOC_TAGS:
                    self._flush_segment()
                if top == tag_lower:
                    self._emit_raw(f"</{tag}>")
                    break
            if self._in_translatable():
                self._on_return_to_translatable()
        elif self._in_translatable():
            self.current_data.append(f"</{tag}>")
        else:
            self._emit_raw(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self._in_translatable():
            self.current_data.append(data)
        else:
            self._emit_raw(data)

    def handle_entityref(self, name: str) -> None:
        entity = f"&{name};"
        if self._in_translatable():
            self.current_data.append(entity)
        else:
            self._emit_raw(entity)

    def handle_charref(self, name: str) -> None:
        charref = f"&#{name};"
        if self._in_translatable():
            self.current_data.append(charref)
        else:
            self._emit_raw(charref)

    def handle_comment(self, data: str) -> None:
        comment = f"<!--{data}-->"
        if self._in_translatable():
            self.current_data.append(comment)
        else:
            self._emit_raw(comment)


class _DocHtmlExtractor(_BaseDocHtmlParser):
    def __init__(self) -> None:
        super().__init__()
        self.segments: list[tuple[int, str]] = []
        self.current_start_line = 0

    def _flush_segment(self) -> None:
        text = "".join(self.current_data).strip()
        if text:
            self.segments.append((self.current_start_line, text))
        self.current_data = []

    def _on_enter_translatable(self) -> None:
        self.current_start_line = self.getpos()[0]

    def _on_return_to_translatable(self) -> None:
        self.current_start_line = self.getpos()[0]

    def close(self) -> None:
        super().close()
        if self.current_data and self._in_translatable():
            self._flush_segment()


def _extract_doc_segments(html_text: str) -> list[tuple[int, str]]:
    extractor = _DocHtmlExtractor()
    extractor.feed(html_text)
    extractor.close()
    return extractor.segments


class _DocHtmlRebuilder(_BaseDocHtmlParser):
    def __init__(self, catalog: dict[str, str], target_lang: str, is_rtl: bool) -> None:
        super().__init__()
        self.catalog = catalog
        self.target_lang = target_lang
        self.is_rtl = is_rtl
        self.output: list[str] = []

    def _emit_raw(self, text: str) -> None:
        self.output.append(text)

    def _flush_segment(self) -> None:
        raw = "".join(self.current_data)
        self.current_data = []
        stripped = raw.strip()
        if not stripped:
            self.output.append(raw)
            return

        l_ws = raw[: len(raw) - len(raw.lstrip())]
        r_ws = raw[len(raw.rstrip()) :]

        cand = self.catalog.get(stripped)
        translated = cand if (cand is not None and cand.strip()) else stripped
        self.output.append(f"{l_ws}{translated}{r_ws}")

    def handle_decl(self, decl: str) -> None:
        self.output.append(f"<!{decl}>")

    def handle_pi(self, data: str) -> None:
        self.output.append(f"<?{data}>")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "html":
            attr_dict = dict(attrs)
            attr_dict["lang"] = self.target_lang.replace("_", "-")
            if self.is_rtl:
                attr_dict["dir"] = "rtl"
            elif "dir" in attr_dict:
                del attr_dict["dir"]
            self.output.append(f"<{tag}{_format_html_attrs(attr_dict)}>")
            return
        super().handle_starttag(tag, attrs)

    def close(self) -> None:
        super().close()
        if self.current_data:
            self._flush_segment()


def _doc_segment_locations(segments: list[tuple[int, str]], html_path: Path) -> tuple[str, dict[str, list[int]]]:
    en_rel = _relative_to_addon(html_path).as_posix()
    aggregated: dict[str, list[int]] = {}
    for line_no, segment in segments:
        aggregated.setdefault(segment, []).append(line_no)
    return en_rel, aggregated


def _format_doc_location(en_rel: str, line_numbers: list[int] | None) -> str:
    if not line_numbers:
        return en_rel
    return " ".join(f"{en_rel}:{ln}" for ln in line_numbers)


def _write_doc_pot(pot_path: Path | None = None) -> Path:
    target_pot = DOC_POT_PATH if pot_path is None else pot_path
    if not DOC_EN_PATH.is_file():
        raise RuntimeError(f"English source document not found: {_relative_to_addon(DOC_EN_PATH)}")
    html_text = DOC_EN_PATH.read_text(encoding="utf-8-sig")
    try:
        segments = _extract_doc_segments(html_text)
    except Exception as exc:
        raise RuntimeError(f"Could not parse {_relative_to_addon(DOC_EN_PATH)}: {exc}") from exc

    en_rel, aggregated = _doc_segment_locations(segments, DOC_EN_PATH)
    header_lines = _build_po_header(comments=_default_po_comments("documentation translation template"))
    entries = [
        (msgid, [f"#: {_format_doc_location(en_rel, line_numbers)}"], "", False)
        for msgid, line_numbers in aggregated.items()
    ]
    _atomic_write_text(target_pot, _format_po_document(header_lines, entries), prefix=".doc-pot-")
    return target_pot


def _doc_segment_signature(s: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    tags = tuple(_scan_html_markup(s).open_tags)
    nums = tuple(re.findall(r"\b\d+(?:\.\d+)*\b", s))
    return (tags, nums)


def _match_doc_segment_indices(en_segs: list[str], lang_segs: list[str]) -> list[tuple[int, int]]:
    if len(en_segs) == len(lang_segs):
        return [(idx, idx) for idx in range(len(en_segs))]
    pairs: list[tuple[int, int]] = []
    en_sigs = [_doc_segment_signature(s) for s in en_segs]
    lang_sigs = [_doc_segment_signature(s) for s in lang_segs]
    matcher = difflib.SequenceMatcher(None, en_sigs, lang_sigs)
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            pairs.extend(zip(range(i1, i2), range(j1, j2), strict=True))
    return pairs


def _match_doc_segments(en_segs: list[str], lang_segs: list[str]) -> list[tuple[str, str]]:
    return [(en_segs[i], lang_segs[j]) for i, j in _match_doc_segment_indices(en_segs, lang_segs)]


def _check_doc_segments(
    language: str,
    en_segs: list[str],
    lang_segs: list[str],
    doc_name: str,
    active_checks: set[str] | frozenset[str],
) -> list[str]:
    errors: list[str] = []
    if len(en_segs) != len(lang_segs) and CHECK_DOCS in active_checks:
        errors.append(
            f"{language}: segment count mismatch in {doc_name}: expected {len(en_segs)}, found {len(lang_segs)}"
        )
    if CHECK_PLACEHOLDERS in active_checks:
        matched_lang_indices: set[int] = set()
        for en_idx, lang_idx in _match_doc_segment_indices(en_segs, lang_segs):
            matched_lang_indices.add(lang_idx)
            en_seg = en_segs[en_idx]
            lang_seg = lang_segs[lang_idx]
            errors.extend(
                _check_string_interpolations(
                    en_seg,
                    lang_seg,
                    repr(_message_preview(en_seg)),
                    language,
                    context_phrase=doc_name,
                    always_check_html=True,
                )
            )
        for lang_idx, lang_seg in enumerate(lang_segs):
            if lang_idx in matched_lang_indices:
                continue
            for alert in _check_html_security_alerts(lang_seg):
                errors.append(f"{language}: HTML tag issue in {doc_name} for {_message_preview(lang_seg)!r}: {alert}")
    return errors


def _extract_po_from_doc_html(en_html_path: Path, lang_html_path: Path, language: str, output_po_path: Path) -> bool:
    if language == "en" or not en_html_path.is_file() or not lang_html_path.is_file():
        return False
    try:
        if en_html_path.resolve() == lang_html_path.resolve():
            return False
    except Exception:
        pass
    try:
        en_ext_segments = _extract_doc_segments(en_html_path.read_text(encoding="utf-8-sig"))
        lang_ext_segments = _extract_doc_segments(lang_html_path.read_text(encoding="utf-8-sig"))

        en_segs = [s for _, s in en_ext_segments]
        lang_segs = [s for _, s in lang_ext_segments]

        catalog: dict[str, str] = {en: "" for en in en_segs}
        for en, lang in _match_doc_segments(en_segs, lang_segs):
            if not catalog[en] and lang.strip():
                catalog[en] = lang

        header_lines = _build_po_header(comments=_default_po_comments("documentation translation"), language=language)
        en_rel, aggregated = _doc_segment_locations(en_ext_segments, en_html_path)
        entries = [
            (msgid, [f"#: {_format_doc_location(en_rel, line_numbers)}"], catalog.get(msgid, ""), False)
            for msgid, line_numbers in aggregated.items()
        ]
        _atomic_write_text(output_po_path, _format_po_document(header_lines, entries), prefix=".extract-po-")
        return True
    except Exception:
        return False


def _rebuild_doc_html(catalog: dict[str, str], language: str) -> tuple[str, bool]:
    en_html = DOC_EN_PATH.read_text(encoding="utf-8-sig")
    is_rtl = _is_rtl_language(language)
    rebuilder = _DocHtmlRebuilder(catalog, target_lang=language, is_rtl=is_rtl)
    rebuilder.feed(en_html)
    rebuilder.close()
    return "".join(rebuilder.output), is_rtl


def _build_doc_from_po(language: str, po_path: Path, output_html_path: Path) -> tuple[bool, str]:
    if language == "en":
        return False, f"{language}: cannot build English documentation from PO"
    if not DOC_EN_PATH.is_file():
        return False, f"{language}: English source document missing: {_relative_to_addon(DOC_EN_PATH)}"
    try:
        if output_html_path.resolve() == DOC_EN_PATH.resolve():
            return False, f"{language}: cannot overwrite English source document"
    except Exception:
        pass
    try:
        catalog = _parse_po(po_path, include_fuzzy=False)
    except Exception as exc:
        return False, f"{language}: could not parse {_relative_to_addon(po_path)}: {exc}"
    security_errors: list[str] = []
    for msgid, msgstr in catalog.items():
        if not msgid or not msgstr:
            continue
        for alert in _check_html_security_alerts(msgstr):
            security_errors.append(f"{_message_preview(msgid)!r}: {alert}")
    if security_errors:
        return (
            False,
            f"{language}: documentation PO contains disallowed HTML markup: {'; '.join(security_errors)}",
        )
    try:
        rebuilt_html, is_rtl = _rebuild_doc_html(catalog, language)
        lxml_errors = _check_html_content_with_lxml(rebuilt_html, str(_relative_to_addon(output_html_path)))
        if lxml_errors:
            return False, f"{language}: rebuilt documentation HTML has syntax errors: {'; '.join(lxml_errors)}"
        _atomic_write_text(output_html_path, rebuilt_html, prefix=".build-doc-")
    except Exception as exc:
        return False, f"{language}: failed to rebuild documentation: {exc}"
    direction = "rtl" if is_rtl else "ltr"
    return (
        True,
        f"Generated {_relative_to_addon(output_html_path)} from readme.po (lang={language}, dir={direction})",
    )


def _remove_stale_doc_mo_files(doc_dir: Path) -> None:
    _check_or_clean_stale_doc_mo_files("", doc_dir, check_only=False)


def _update_doc_po_from_template(
    language: str,
    msgmerge_path: Path | None,
) -> tuple[int, int, int]:
    if language == "en":
        raise ValueError("en: English is the documentation source; cannot update PO file.")
    doc_dir = DOC_DIR / language
    _remove_stale_doc_mo_files(doc_dir)
    po_path = doc_dir / "readme.po"
    html_path = doc_dir / "readme.html"
    md_path = doc_dir / "readme.md"

    def _pre_seed_doc_po() -> None:
        md_ok = True
        if md_path.is_file():
            md_ok, _ = _convert_md_file_to_html(md_path, html_path, language)
        if md_ok and html_path.is_file():
            _extract_po_from_doc_html(DOC_EN_PATH, html_path, language, po_path)

    def _build_doc_entries() -> list[tuple[str, list[str]]]:
        pot_catalog = _parse_po(DOC_POT_PATH, include_untranslated=True)
        doc_segments: list[tuple[int, str]] = []
        if DOC_EN_PATH.is_file():
            with contextlib.suppress(Exception):
                doc_segments = _extract_doc_segments(DOC_EN_PATH.read_text(encoding="utf-8-sig"))
        en_rel, doc_locations = _doc_segment_locations(doc_segments, DOC_EN_PATH)
        return [
            (msgid, [f"#: {_format_doc_location(en_rel, doc_locations.get(msgid))}"]) for msgid in pot_catalog if msgid
        ]

    return _merge_po_from_template(
        po_path=po_path,
        pot_path=DOC_POT_PATH,
        language=language,
        msgmerge_path=msgmerge_path,
        ensure_pot=_write_doc_pot,
        build_entries=_build_doc_entries,
        default_comments=_default_po_comments("documentation translation"),
        init_prefix=".readme-po-init-",
        update_prefix=".readme-po-update-",
        category="doc catalog",
        string_type="documentation",
        pre_seed_cb=_pre_seed_doc_po,
    )


# ---------------------------------------------------------------------------
# Markdown <-> HTML documentation conversion
# ---------------------------------------------------------------------------

_DOC_MARKDOWN_EXTENSIONS: tuple[str, ...] = (
    "markdown.extensions.extra",
    "pymdownx.highlight",
    "pymdownx.superfences",
    "markdown.extensions.toc",
    "mdx_truly_sane_lists",
    "mdx_gh_links",
)

_DOC_MARKDOWN_EXTENSIONS_CONFIG: dict[str, dict[str, object]] = {
    "mdx_gh_links": {
        "user": "phamhungvuong302",
        "repo": "Google-TTS-For-NVDA",
    },
    "pymdownx.highlight": {
        "use_pygments": False,
    },
    "pymdownx.superfences": {
        "preserve_tabs": True,
    },
}

_LXML_ALLOWED_HTML5_AND_MATHML_TAGS = (
    DOC_STRUCTURAL_CONTAINER_TAGS
    | TRANSLATABLE_DOC_TAGS
    | _DOC_MATHML_TAGS
    | frozenset({"mark", "time", "wbr", "bdi", "bdo", "ruby", "rt", "rtc", "rp", "data", "hgroup"})
)
_LXML_UNKNOWN_TAG_RE = re.compile(r"^Tag ([a-zA-Z][a-zA-Z0-9-]*) invalid$")


def _create_doc_attribute_filter() -> dict[str, set[str]]:
    """Create attribute filter exceptions for HTML sanitization."""
    if not _NH3_AVAILABLE or nh3 is None:
        return {}
    allowed_attributes: dict[str, set[str]] = copy.deepcopy(nh3.ALLOWED_ATTRIBUTES)

    attributes_with_anchors = {"h1", "h2", "h3", "h4", "h5", "h6", "td"}
    attributes_with_class = {"div", "span", "a", "th", "td", "code", "pre"}

    # Allow IDs for anchors
    for attr in attributes_with_anchors:
        allowed_attributes.setdefault(attr, set()).add("id")

    # Allow class for styling
    for attr in attributes_with_class:
        allowed_attributes.setdefault(attr, set()).add("class")

    # Allow rel and target on anchor tags
    allowed_attributes.setdefault("a", set()).update({"rel", "target"})

    allowed_attributes.setdefault("math", set()).add("display")
    return allowed_attributes


def _doc_attribute_filter(tag: str, attr: str, value: str) -> str | None:
    """Filter HTML attributes during sanitization."""
    if tag == "math" and attr == "display":
        return value if value == "block" else None
    return value


def _create_doc_tag_filter(*, allow_document_title: bool = False) -> set[str]:
    """Allowed HTML tags for documentation, explicitly supporting MathML and <kbd>."""
    if not _NH3_AVAILABLE or nh3 is None:
        return set()
    allowed = nh3.ALLOWED_TAGS | _DOC_MATHML_TAGS | {"kbd"}
    if allow_document_title:
        allowed.add("title")
    return allowed


_DOC_SANITIZE_FILTERS_CACHE: tuple[int, dict[str, set[str]], set[str], set[str]] | None = None


def _get_doc_sanitize_filters(*, allow_document_title: bool = False) -> tuple[set[str], dict[str, set[str]]]:
    global _DOC_SANITIZE_FILTERS_CACHE
    if not _NH3_AVAILABLE or nh3 is None:
        return set(), {}
    nh3_id = id(nh3)
    if _DOC_SANITIZE_FILTERS_CACHE is None or _DOC_SANITIZE_FILTERS_CACHE[0] != nh3_id:
        _DOC_SANITIZE_FILTERS_CACHE = (
            nh3_id,
            _create_doc_attribute_filter(),
            _create_doc_tag_filter(allow_document_title=False),
            _create_doc_tag_filter(allow_document_title=True),
        )
    _cached_id, attrs, body_tags, doc_tags = _DOC_SANITIZE_FILTERS_CACHE
    return (doc_tags if allow_document_title else body_tags), attrs


def _check_html_content_with_lxml(html_content: str, source_name: str = "HTML") -> list[str]:
    """Validate HTML content syntax when an XML/HTML parser is available."""
    if not _LXML_AVAILABLE or lxml is None:
        return []
    try:
        parser = lxml.etree.HTMLParser()
        lxml.html.fromstring(html_content, parser=parser)
        errors: list[str] = []
        for entry in parser.error_log:
            if entry.level_name in ("ERROR", "FATAL"):
                if entry.type_name == "HTML_UNKNOWN_TAG":
                    tag_match = _LXML_UNKNOWN_TAG_RE.match(entry.message.strip())
                    if tag_match and tag_match.group(1).lower() in _LXML_ALLOWED_HTML5_AND_MATHML_TAGS:
                        continue
                errors.append(
                    f"{source_name}:{entry.line}:{entry.column}: HTML syntax error ({entry.type_name}): {entry.message}"
                )
        return errors
    except Exception as exc:
        return [f"{source_name}: lxml failed to parse HTML: {exc}"]


RE_INLINE_MARKDOWNLINT_COMMENT = re.compile(r"[ \t]*<!--\s*markdownlint.*?-->")


def _preprocess_markdown_text(md_text: str) -> str:
    """Preprocess markdown lines such as removing inline linter comments outside fenced code blocks."""
    cleaned_lines: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in _split_lf(md_text):
        event, fence_char, fence_len, _ = _update_code_fence(line.strip(), fence_char, fence_len)
        if event in ("open", "close") or fence_char:
            cleaned_lines.append(line)
        else:
            cleaned_lines.append(RE_INLINE_MARKDOWNLINT_COMMENT.sub("", line))
    return "\n".join(cleaned_lines)


_FENCE_LINE_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_MD_CLOSING_HASHES_RE = re.compile(r"\s+#+$")
_MD_HEADING_ANCHOR_RE = re.compile(r"\s+\{#([A-Za-z0-9_.:-]+)\}$")
_MD_TITLE_COMMENT_RE = re.compile(r"^<!--\s*(?:KC:)?title:\s*(.+?)\s*-->$", re.IGNORECASE)


def _parse_atx_heading(stripped: str) -> tuple[int, str, str | None] | None:
    """Parse an ATX markdown heading line into (level, text, anchor_id)."""
    match = _MD_HEADING_RE.match(stripped)
    if not match:
        return None
    level = len(match.group(1))
    heading_text = _MD_CLOSING_HASHES_RE.sub("", match.group(2).strip()).strip()
    anchor_id: str | None = None
    anchor_match = _MD_HEADING_ANCHOR_RE.search(heading_text)
    if anchor_match:
        anchor_id = anchor_match.group(1)
        heading_text = heading_text[: anchor_match.start()].strip()
    return level, heading_text, anchor_id


def _update_code_fence(stripped: str, fence_char: str, fence_len: int) -> tuple[str, str, int, str]:
    """Track fenced code block transitions ('open', 'close', or 'none')."""
    fence_match = _FENCE_LINE_RE.match(stripped)
    if not fence_match:
        return "none", fence_char, fence_len, ""
    marker, info_rest = fence_match.groups()
    if not fence_char:
        if marker[0] == "`" and "`" in info_rest:
            return "none", "", 0, ""
        return "open", marker[0], len(marker), info_rest.strip()
    if marker[0] == fence_char and len(marker) >= fence_len and not info_rest.strip():
        return "close", "", 0, ""
    return "none", fence_char, fence_len, ""


def _get_title_from_markdown(md_text: str) -> str:
    """Extract document title from markdown heading or title comment."""
    fence_char = ""
    fence_len = 0
    in_html_comment = False
    for line in _split_lf(md_text):
        stripped = line.strip()
        event, fence_char, fence_len, _ = _update_code_fence(stripped, fence_char, fence_len)
        if event in ("open", "close") or fence_char:
            continue
        if in_html_comment:
            if "-->" in stripped:
                in_html_comment = False
            continue
        if not stripped:
            continue
        m = _MD_TITLE_COMMENT_RE.match(stripped)
        if m:
            return m.group(1).strip()
        if stripped.startswith("<!--"):
            if "-->" not in stripped:
                in_html_comment = True
            continue
        parsed_heading = _parse_atx_heading(stripped)
        if parsed_heading is not None:
            return parsed_heading[1]
    return ""


_RESOLVED_DOC_MARKDOWN_EXTENSIONS: list[str] | None = None


def _get_active_doc_markdown_extensions() -> list[object]:
    """Return active markdown extensions, validating available string extensions once and caching them."""
    global _RESOLVED_DOC_MARKDOWN_EXTENSIONS
    if not _MARKDOWN_AVAILABLE or markdown is None:
        return []
    if _RESOLVED_DOC_MARKDOWN_EXTENSIONS is None:
        resolved: list[str] = []
        for ext_name in _DOC_MARKDOWN_EXTENSIONS:
            try:
                markdown.markdown(
                    "",
                    extensions=[ext_name],
                    extension_configs=_DOC_MARKDOWN_EXTENSIONS_CONFIG,
                )
                resolved.append(ext_name)
            except Exception:
                continue
        _RESOLVED_DOC_MARKDOWN_EXTENSIONS = resolved

    active_extensions: list[object] = list(_RESOLVED_DOC_MARKDOWN_EXTENSIONS)
    try:
        from l2m4m import LaTeX2MathMLExtension

        active_extensions.append(LaTeX2MathMLExtension())
    except ImportError:
        pass
    return active_extensions


_TABLE_CELL_STYLE_ALIGN_RE = re.compile(
    r'<(th|td)\b([^>]*?)\s+style=(["\'])\s*text-align:\s*(left|center|right)\s*;?\s*\3([^>]*)>',
    re.IGNORECASE,
)


def _rewrite_table_cell_align_styles(html_text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        tag, before, _quote, align, after = match.groups()
        attrs = before + after
        if re.search(r"\balign\s*=", attrs, re.IGNORECASE):
            return f"<{tag}{attrs}>"
        return f'<{tag}{attrs} align="{align.lower()}">'

    return _TABLE_CELL_STYLE_ALIGN_RE.sub(_replace, html_text)


def _sanitize_doc_html(html_text: str, *, allow_document_title: bool = False) -> str:
    if not _NH3_AVAILABLE or nh3 is None:
        return html_text
    allowed_tags, allowed_attributes = _get_doc_sanitize_filters(allow_document_title=allow_document_title)
    return nh3.clean(
        html_text,
        tags=allowed_tags,
        attributes=allowed_attributes,
        attribute_filter=_doc_attribute_filter,
        link_rel=None,
        strip_comments=False,
    )


def _generate_doc_html_body(md: str) -> str:
    """Convert Markdown text to sanitized HTML."""
    if not (_MARKDOWN_AVAILABLE and markdown is not None and _NH3_AVAILABLE and nh3 is not None):
        return _fallback_markdown_to_html_body(md)

    active_extensions = _get_active_doc_markdown_extensions()

    html_output = markdown.markdown(
        text=md,
        extensions=active_extensions,
        extension_configs=_DOC_MARKDOWN_EXTENSIONS_CONFIG,
    )
    html_output = _rewrite_table_cell_align_styles(html_output)
    return _sanitize_doc_html(html_output)


def _scan_backtick_span(text: str, start: int) -> tuple[int, int]:
    """Scan a backtick span starting at `start`; return (tick_end, close_start or -1)."""
    length = len(text)
    tick_end = start
    while tick_end < length and text[tick_end] == "`":
        tick_end += 1
    fence_len = tick_end - start
    search = tick_end
    while search < length:
        if text[search] == "`":
            run_end = search
            while run_end < length and text[run_end] == "`":
                run_end += 1
            if run_end - search == fence_len:
                return tick_end, search
            search = run_end
        else:
            search += 1
    return tick_end, -1


def _format_inline_code_span(code_text: str) -> str:
    max_ticks = max((len(m.group(0)) for m in re.finditer(r"`+", code_text)), default=0)
    fence = "`" * (max_ticks + 1)
    if code_text and (code_text.startswith("`") or code_text.endswith("`")):
        code_text = f" {code_text} "
    return f"{fence}{code_text}{fence}"


def _consume_backtick_span(text: str, pos: int) -> tuple[str, int]:
    """Consume a backtick-delimited inline code span (or unmatched backtick run) starting at pos."""
    tick_end, close_start = _scan_backtick_span(text, pos)
    if close_start != -1:
        close_end = close_start + (tick_end - pos)
        return text[pos:close_end], close_end
    return text[pos:tick_end], tick_end


def _escape_table_cell_pipes(text: str) -> str:
    parts: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        if text[pos] == "`":
            chunk, pos = _consume_backtick_span(text, pos)
            parts.append(chunk)
            continue
        if text[pos] == "\\":
            bs_end = pos
            while bs_end < length and text[bs_end] == "\\":
                bs_end += 1
            if bs_end < length and text[bs_end] == "|":
                parts.append("\\\\" * (bs_end - pos) + r"\|")
                pos = bs_end + 1
            else:
                parts.append(text[pos:bs_end])
                pos = bs_end
            continue
        parts.append(r"\|" if text[pos] == "|" else text[pos])
        pos += 1
    return "".join(parts)


def _format_md_link_target(url: str) -> str:
    if any(ch.isspace() or ch in "()<>" for ch in url):
        safe = url.replace("<", "%3C").replace(">", "%3E")
        return f"<{safe}>"
    return url


class _DocHtmlToMarkdown(HTMLParser):
    _BLOCK_CONTAINER_START_TAGS = frozenset(
        {
            "p",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "blockquote",
            "li",
            "dt",
            "dd",
            "ul",
            "ol",
            "dl",
            "table",
            "pre",
            "hr",
        }
    )
    _PROSE_BLOCK_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6", "p", "blockquote"})
    _END_TAG_IMPLICIT_CHILDREN: dict[str, tuple[str, ...]] = {
        **{container: ("p",) for container in DOC_STRUCTURAL_CONTAINER_TAGS},
        "li": ("p",),
        "dd": ("p",),
        "dt": ("p",),
        "blockquote": ("p",),
        "ul": ("p", "li"),
        "ol": ("p", "li"),
        "dl": ("p", "dt", "dd"),
        "tr": ("p", "td", "th"),
        "thead": ("p", "td", "th", "tr"),
        "tbody": ("p", "td", "th", "tr"),
        "tfoot": ("p", "td", "th", "tr"),
        "table": ("p", "td", "th", "tr"),
    }
    _PRESERVED_PROSE_ENTITIES = frozenset(
        {"rarr", "larr", "uarr", "darr", "copy", "nbsp", "trade", "lt", "gt", "amp", "quot"}
    )
    _CHARREF_PROSE_ESCAPES = {"<": "&lt;", ">": "&gt;", "&": "&amp;"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.output: list[str] = []
        self.stack: list[str] = []
        self.list_stack: list[dict[str, Any]] = []
        self.current_buf: list[str] = []
        self._emphasis_stack: list[tuple[str, int]] = []
        self.link_stack: list[str | None] = []
        self.title: str = ""
        self.in_pre: bool = False
        self.pre_lang: str = ""
        self.pre_buf: list[str] = []
        self.in_inline_code: bool = False
        self.inline_code_buf: list[str] = []
        self.in_table: bool = False
        self.table_depth: int = 0
        self.table_rows: list[list[str]] = []
        self.table_alignments: list[str | None] = []
        self.current_table_row: list[str] = []
        self.ignored_depth: int = 0

    def _in_cell(self) -> bool:
        return "td" in self.stack or "th" in self.stack

    def _quote_prefix(self) -> str:
        return "> " if "blockquote" in self.stack else ""

    def _blockquote_is_innermost_over_li(self) -> bool:
        if "blockquote" not in self.stack:
            return False
        if "li" not in self.stack:
            return True
        last_bq = len(self.stack) - 1 - self.stack[::-1].index("blockquote")
        last_li = len(self.stack) - 1 - self.stack[::-1].index("li")
        return last_bq > last_li

    def _outer_list_quote_prefix(self) -> str:
        for tag in self.stack:
            if tag in ("ul", "ol"):
                return ""
            if tag == "blockquote":
                return "> "
        return ""

    def _inner_list_quote_prefix(self) -> str:
        seen_list = False
        for tag in self.stack:
            if tag in ("ul", "ol"):
                seen_list = True
            elif seen_list and tag == "blockquote":
                return "> "
        return ""

    def _flush_buf(self) -> str:
        text = "".join(self.current_buf)
        self.current_buf = []
        self._emphasis_stack.clear()
        return text

    def _ensure_buf_space(self) -> None:
        if (
            self.current_buf
            and "".join(self.current_buf).strip()
            and not self.current_buf[-1].endswith((" ", "\t", "\n"))
        ):
            self.current_buf.append(" ")

    def _close_inline_code(self) -> None:
        if not self.in_inline_code:
            return
        self.in_inline_code = False
        self._pop_stack_to("code")
        code_text = "".join(self.inline_code_buf)
        self.inline_code_buf = []
        self.current_buf.append(_format_inline_code_span(code_text))

    def _consume_li_bullet(self, info: dict[str, Any], q_prefix: str, indent: str) -> str:
        if info.get("type") == "ol":
            bullet = f"{q_prefix}{indent}{info['index']}. "
            info["index"] = int(str(info["index"])) + 1
        else:
            bullet = f"{q_prefix}{indent}* "
        info["li_bullet_emitted"] = True
        return bullet

    def _emit_li_line(self, text: str, *, leading_newline: bool = False) -> None:
        if not text:
            return
        q_prefix = self._outer_list_quote_prefix()
        if self.list_stack:
            info = self.list_stack[-1]
            indent = "  " * (len(self.list_stack) - 1)
            if not info.get("li_bullet_emitted", False):
                prefix = self._consume_li_bullet(info, q_prefix, indent)
                self.output.append(f"{prefix}{text}\n")
            else:
                nl = f"{q_prefix.rstrip()}\n" if leading_newline else ""
                self.output.append(f"{nl}{q_prefix}{indent}  {text}\n")
        else:
            self.output.append(f"\n\n{self._quote_prefix()}{text}\n\n")

    def _flush_pending_li_text(self) -> None:
        text = self._flush_buf().strip()
        if text:
            self._emit_li_line(text)

    def _emit_blockquote_lines(self, text: str) -> None:
        lines = [f"> {line}" for line in _split_lf(text)]
        if "li" in self.stack and self.list_stack:
            for line in lines:
                self._emit_li_line(line)
        else:
            self.output.append("\n\n" + "\n".join(lines) + "\n\n")

    def _flush_blockquote_text(self) -> None:
        text = self._flush_buf().strip()
        if text:
            self._emit_blockquote_lines(text)

    def _flush_block_context(self, parent_tag: str | None) -> None:
        if parent_tag == "blockquote":
            self._flush_blockquote_text()
        elif "li" in self.stack and self.list_stack:
            self._flush_pending_li_text()
        elif parent_tag == "dd":
            lead = self._flush_buf().strip()
            if lead:
                self.output.append(f":   {lead}\n\n")
        else:
            pending = self._flush_buf().strip()
            if pending:
                self.output.append(f"\n\n{pending}\n\n")

    def _emit_pre_block(self) -> None:
        self.in_pre = False
        code_text = "".join(self.pre_buf).strip("\r\n")
        self.pre_buf = []
        lang = self.pre_lang
        self.pre_lang = ""
        if self._in_cell():
            inline_text = re.sub(r"[\r\n]+", " ", code_text).strip()
            if inline_text:
                self._ensure_buf_space()
                self.current_buf.append(_format_inline_code_span(inline_text))
            return

        max_ticks = max((len(m.group(0)) for m in re.finditer(r"`+", code_text)), default=0)
        fence = "`" * max(3, max_ticks + 1)
        if self.list_stack:
            q_prefix = self._outer_list_quote_prefix()
            inner_q = self._inner_list_quote_prefix()
            info = self.list_stack[-1]
            indent = "  " * (len(self.list_stack) - 1)
            if not info.get("li_bullet_emitted", False):
                bullet = self._consume_li_bullet(info, q_prefix, indent)
                self.output.append(f"{bullet}\n")
            block_indent = f"{q_prefix}{indent}  {inner_q}"
            blank_line = f"{q_prefix}{indent}  {inner_q.rstrip()}" if inner_q else q_prefix.rstrip()
            lines = [
                f"{block_indent}{line}" if line else blank_line
                for line in f"{fence}{lang}\n{code_text}\n{fence}".split("\n")
            ]
            self.output.append("\n" + "\n".join(lines) + "\n\n")
            return
        q_prefix = self._quote_prefix()
        if q_prefix:
            lines = [
                f"{q_prefix}{line}" if line else ">" for line in f"{fence}{lang}\n{code_text}\n{fence}".split("\n")
            ]
            self.output.append("\n\n" + "\n".join(lines) + "\n\n")
            return
        self.output.append(f"\n\n{fence}{lang}\n{code_text}\n{fence}\n\n")

    def _emit_markdown_table(self) -> None:
        if self._in_cell():
            for open_cell in ("td", "th"):
                if open_cell in self.stack:
                    self.handle_endtag(open_cell)
        if self.current_table_row:
            self.table_rows.append(self.current_table_row)
            self.current_table_row = []
        self.in_table = False
        if self.table_rows:
            max_cols = max(len(row) for row in self.table_rows)
            if max_cols > 0:
                lines = []
                header = self.table_rows[0]
                padded_header = header + [""] * (max_cols - len(header))
                lines.append("| " + " | ".join(padded_header) + " |")
                sep_cells: list[str] = []
                for c_idx in range(max_cols):
                    c_align = self.table_alignments[c_idx] if c_idx < len(self.table_alignments) else None
                    if c_align == "center":
                        sep_cells.append(":---:")
                    elif c_align == "right":
                        sep_cells.append("---:")
                    elif c_align == "left":
                        sep_cells.append(":---")
                    else:
                        sep_cells.append("---")
                lines.append("| " + " | ".join(sep_cells) + " |")
                for row in self.table_rows[1:]:
                    padded_row = row + [""] * (max_cols - len(row))
                    lines.append("| " + " | ".join(padded_row) + " |")
                self.output.append("\n\n" + "\n".join(lines) + "\n\n")
        self.table_rows = []
        self.table_alignments = []

    def _close_optional_tags_md(self, tag_lower: str) -> None:
        while self.stack:
            top = self.stack[-1]
            triggers = _OPTIONAL_DOC_CLOSE_TRIGGERS.get(top)
            if triggers is None or tag_lower not in triggers:
                break
            self.handle_endtag(top)

    def _close_open_children_before(self, parent_tag: str, child_tags: tuple[str, ...]) -> None:
        while parent_tag in self.stack:
            parent_idx = len(self.stack) - 1 - self.stack[::-1].index(parent_tag)
            top = self.stack[-1]
            if top not in child_tags or (len(self.stack) - 1) <= parent_idx:
                break
            self.handle_endtag(top)

    def _pop_stack_to(self, tag_lower: str) -> bool:
        if tag_lower not in self.stack:
            return False
        idx = len(self.stack) - 1 - self.stack[::-1].index(tag_lower)
        popped = self.stack[idx:]
        del self.stack[idx:]
        for popped_tag in popped:
            if popped_tag == "a" and self.link_stack:
                self.link_stack.pop()
        return True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower in ("script", "style"):
            self.ignored_depth += 1
            return
        if self.ignored_depth > 0:
            return
        attr_dict = dict(attrs)
        if self.in_pre:
            if tag_lower == "code":
                cls = attr_dict.get("class") or ""
                m = re.search(r"(?:^|\s)(?:language-|lang-)([A-Za-z0-9_+#.-]+)(?=\s|$)", cls)
                if m:
                    self.pre_lang = m.group(1)
            elif tag_lower == "br":
                self.pre_buf.append("\n")
            return

        if not self._in_cell() and tag_lower in self._BLOCK_CONTAINER_START_TAGS:
            self._close_optional_tags_md(tag_lower)

        parent_tag = self.stack[-1] if self.stack else None
        in_cell = self._in_cell()
        if in_cell and tag_lower in ("th", "td", "tr"):
            self._close_optional_tags_md(tag_lower)
            parent_tag = self.stack[-1] if self.stack else None
            in_cell = self._in_cell()

        if self.in_inline_code and tag_lower in self._BLOCK_CONTAINER_START_TAGS:
            self._close_inline_code()

        if tag_lower in ("h1", "h2", "h3", "h4", "h5", "h6", "p", "blockquote", "dt", "dd", "title", "caption"):
            if in_cell:
                self._ensure_buf_space()
            elif tag_lower in self._PROSE_BLOCK_TAGS:
                self._flush_block_context(parent_tag)
            else:
                pending = self._flush_buf().strip()
                if pending:
                    self.output.append(f"\n\n{pending}\n\n")
            self.stack.append(tag_lower)
            return

        if tag_lower in ("ul", "ol"):
            if not in_cell:
                self._flush_block_context(parent_tag)
                start_index = 1
                if tag_lower == "ol":
                    raw_start = attr_dict.get("start")
                    if raw_start is not None:
                        try:
                            parsed_start = int(raw_start.strip())
                            if parsed_start >= 0:
                                start_index = parsed_start
                        except ValueError:
                            pass
                self.list_stack.append({"type": tag_lower, "index": start_index, "li_bullet_emitted": False})
            self.stack.append(tag_lower)
            return

        if tag_lower == "li":
            if in_cell:
                self._ensure_buf_space()
            else:
                self.current_buf = []
                if self.list_stack:
                    self.list_stack[-1]["li_bullet_emitted"] = False
            self.stack.append(tag_lower)
            return

        if tag_lower == "table":
            if self.in_table:
                self.table_depth += 1
            else:
                if not in_cell:
                    self._flush_block_context(parent_tag)
                self.in_table = True
                self.table_depth = 1
                self.table_rows = []
                self.table_alignments = []
                self.current_table_row = []
            self.stack.append(tag_lower)
            return

        if tag_lower == "tr":
            if not in_cell and self.table_depth <= 1:
                self.current_table_row = []
            self.stack.append(tag_lower)
            return

        if tag_lower in ("th", "td"):
            if self.table_depth <= 1:
                self.current_buf = []
                if len(self.table_rows) == 0:
                    align = (attr_dict.get("align") or "").lower()
                    if not align:
                        style = attr_dict.get("style") or ""
                        m = re.search(r"text-align:\s*(left|center|right)", style, re.IGNORECASE)
                        if m:
                            align = m.group(1).lower()
                    self.table_alignments.append(align if align in ("left", "center", "right") else None)
            else:
                self._ensure_buf_space()
            self.stack.append(tag_lower)
            return

        if tag_lower == "pre":
            if not in_cell:
                self._flush_block_context(parent_tag)
            self.in_pre = True
            self.pre_lang = ""
            self.pre_buf = []
            self.stack.append(tag_lower)
            return

        if self.in_inline_code:
            return

        if tag_lower not in ALL_VOID_HTML_TAGS:
            self.stack.append(tag_lower)

        if tag_lower in ("strong", "b"):
            self._emphasis_stack.append(("**", len(self.current_buf)))
        elif tag_lower in ("em", "i"):
            self._emphasis_stack.append(("*", len(self.current_buf)))
        elif tag_lower == "code":
            self.in_inline_code = True
            self.inline_code_buf = []
        elif tag_lower == "kbd":
            self.current_buf.append("<kbd>")
        elif tag_lower == "a":
            raw_href = attr_dict.get("href")
            href = "#" if raw_href is not None and _is_unsafe_href(raw_href, unescape_first=True) else raw_href
            self.link_stack.append(href)
            if href is not None:
                self.current_buf.append("[")
        elif tag_lower == "hr":
            if not in_cell:
                self._flush_block_context(parent_tag)
                self.output.append("\n\n---\n\n")
        elif tag_lower == "br":
            self.current_buf.append(" " if in_cell else "  \n")
        elif tag_lower == "img":
            alt = attr_dict.get("alt") or ""
            raw_src = attr_dict.get("src") or ""
            src = "" if _is_unsafe_href(raw_src, unescape_first=True) else _format_md_link_target(raw_src)
            self.current_buf.append(f"![{alt}]({src})")

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower in ("script", "style"):
            self.ignored_depth = max(0, self.ignored_depth - 1)
            return
        if self.ignored_depth > 0:
            return
        if tag_lower in ALL_VOID_HTML_TAGS:
            return

        if self.in_pre:
            if tag_lower == "pre":
                self._pop_stack_to("pre")
                self._emit_pre_block()
            return

        if tag_lower != "code" and self.in_inline_code:
            if tag_lower in self._BLOCK_CONTAINER_START_TAGS:
                self._close_inline_code()
            else:
                return

        if tag_lower == "a":
            href = self.link_stack[-1] if self.link_stack else None
            if not self._pop_stack_to("a") and self.link_stack:
                self.link_stack.pop()
            if href is not None and not self.in_inline_code:
                self.current_buf.append(f"]({_format_md_link_target(href)})")
            return

        implicit_children = self._END_TAG_IMPLICIT_CHILDREN.get(tag_lower)
        if implicit_children:
            self._close_open_children_before(tag_lower, implicit_children)

        self._pop_stack_to(tag_lower)
        in_cell = self._in_cell()

        if tag_lower in ("h1", "h2", "h3", "h4", "h5", "h6"):
            if in_cell:
                return
            level = int(tag_lower[1])
            text = re.sub(r"\s+", " ", self._flush_buf()).strip()
            if text:
                heading = f"{'#' * level} {text}"
                if "li" in self.stack and self.list_stack:
                    inner_q = self._inner_list_quote_prefix()
                    self._emit_li_line(f"{inner_q}{heading}", leading_newline=True)
                else:
                    q_prefix = self._quote_prefix()
                    self.output.append(f"\n\n{q_prefix}{heading}\n\n")
        elif tag_lower == "p":
            if in_cell:
                return
            text = self._flush_buf().strip()
            if text:
                if self._blockquote_is_innermost_over_li():
                    self._emit_blockquote_lines(text)
                elif "dd" in self.stack:
                    self.output.append(f":   {text}\n\n")
                elif "dt" in self.stack:
                    self.output.append(f"\n\n{text}\n")
                elif "li" in self.stack and self.list_stack:
                    self._emit_li_line(text, leading_newline=True)
                else:
                    self.output.append(f"\n\n{text}\n\n")
        elif tag_lower == "dt":
            if in_cell:
                return
            text = self._flush_buf().strip()
            if text:
                self.output.append(f"\n\n{text}\n")
        elif tag_lower == "dd":
            if in_cell:
                return
            text = self._flush_buf().strip()
            if text:
                self.output.append(f":   {text}\n\n")
        elif tag_lower == "li":
            if in_cell:
                return
            self._flush_pending_li_text()
        elif tag_lower in ("ul", "ol"):
            if in_cell:
                return
            if self.list_stack:
                self.list_stack.pop()
            if not self.list_stack:
                self.output.append("\n")
        elif tag_lower == "caption":
            if in_cell:
                return
            text = self._flush_buf().strip()
            if text:
                self.output.append(f"\n\n{text}\n\n")
        elif tag_lower in ("th", "td"):
            if self.table_depth <= 1:
                if self.in_inline_code:
                    self._close_inline_code()
                raw_cell = self._flush_buf().strip().replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
                self.current_table_row.append(_escape_table_cell_pipes(raw_cell))
        elif tag_lower == "tr":
            if not in_cell and self.table_depth <= 1:
                if self.current_table_row:
                    self.table_rows.append(self.current_table_row)
                self.current_table_row = []
        elif tag_lower == "table":
            if self.table_depth > 1:
                self.table_depth -= 1
            else:
                self.table_depth = 0
                self._emit_markdown_table()
        elif tag_lower == "blockquote":
            if in_cell:
                return
            self._flush_blockquote_text()
        elif tag_lower == "code":
            self._close_inline_code()
        elif tag_lower == "pre":
            self._emit_pre_block()
        elif tag_lower == "title":
            self.title = self._flush_buf().strip()
        elif not self.in_inline_code:
            if tag_lower in ("strong", "b", "em", "i"):
                expected_marker = "**" if tag_lower in ("strong", "b") else "*"
                match_pos = next(
                    (
                        i
                        for i in range(len(self._emphasis_stack) - 1, -1, -1)
                        if self._emphasis_stack[i][0] == expected_marker
                    ),
                    None,
                )
                if match_pos is not None:
                    marker, start_idx = self._emphasis_stack.pop(match_pos)
                    inner = "".join(self.current_buf[start_idx:])
                    core = inner.strip()
                    if core:
                        lead_len = len(inner) - len(inner.lstrip())
                        trail_len = len(inner) - len(inner.rstrip())
                        lead = inner[:lead_len]
                        trail = inner[len(inner) - trail_len :] if trail_len else ""
                        self.current_buf[start_idx:] = [f"{lead}{marker}{core}{marker}{trail}"]
                    else:
                        self.current_buf[start_idx:] = [inner]
                else:
                    self.current_buf.append(expected_marker)
            elif tag_lower == "kbd":
                self.current_buf.append("</kbd>")

    def handle_data(self, data: str) -> None:
        if self.ignored_depth > 0:
            return
        if self.in_pre:
            self.pre_buf.append(data)
        elif self.in_inline_code:
            self.inline_code_buf.append(data)
        else:
            self.current_buf.append(data)

    def handle_entityref(self, name: str) -> None:
        if self.ignored_depth > 0:
            return
        if self.in_pre:
            self.pre_buf.append(html.unescape(f"&{name};"))
        elif self.in_inline_code:
            self.inline_code_buf.append(html.unescape(f"&{name};"))
        elif name in self._PRESERVED_PROSE_ENTITIES:
            self.current_buf.append(f"&{name};")
        else:
            self.current_buf.append(html.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        if self.ignored_depth > 0:
            return
        ch = html.unescape(f"&#{name};")
        if self.in_pre:
            self.pre_buf.append(ch)
        elif self.in_inline_code:
            self.inline_code_buf.append(ch)
        else:
            self.current_buf.append(self._CHARREF_PROSE_ESCAPES.get(ch, ch))

    def close(self) -> None:
        super().close()
        if self.in_inline_code:
            self._close_inline_code()
        if self.in_pre:
            self._emit_pre_block()
        if self.in_table:
            self._emit_markdown_table()
        if self.current_buf:
            text = self._flush_buf().strip()
            if text:
                if self.list_stack:
                    self._emit_li_line(text)
                else:
                    q_prefix = self._quote_prefix()
                    self.output.append(f"\n\n{q_prefix}{text}\n\n")

    def get_markdown(self) -> str:
        text = "".join(self.output).replace("\r\n", "\n").replace("\r", "\n")
        out_lines: list[str] = []
        blank_run = 0
        fence_char = ""
        fence_len = 0
        fence_prefix = ""
        first_h = ""
        for line in text.split("\n"):
            if not fence_char:
                stripped_prefix = line.lstrip(" \t>")
                candidate_prefix = line[: len(line) - len(stripped_prefix)]
                event, new_char, new_len, _ = _update_code_fence(stripped_prefix.strip(), "", 0)
                if event == "open":
                    blank_run = 0
                    fence_char = new_char
                    fence_len = new_len
                    fence_prefix = candidate_prefix
                    out_lines.append(line)
                    continue
                if not line:
                    blank_run += 1
                    if blank_run <= 1:
                        out_lines.append(line)
                else:
                    blank_run = 0
                    out_lines.append(line)
                    if not first_h:
                        parsed_heading = _parse_atx_heading(line.strip())
                        if parsed_heading is not None:
                            first_h = parsed_heading[1]
            else:
                out_lines.append(line)
                if line.startswith(fence_prefix):
                    event, fence_char, fence_len, _ = _update_code_fence(
                        line[len(fence_prefix) :].rstrip(" \t"), fence_char, fence_len
                    )
                    if event == "close":
                        fence_prefix = ""
        result = "\n".join(out_lines).strip() + "\n"
        if self.title and first_h != self.title:
            safe_title = re.sub(r"\s+", " ", self.title).strip().replace("-->", "--&gt;")
            result = f"<!-- title: {safe_title} -->\n\n" + result
        return result


_EXPLICIT_HTML_ENTITY_RE = re.compile(r"&(?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]+);")
_INLINE_LINK_TARGET_PAT = r'(?:<([^<>\r\n]+)>|((?:[^()\s]|\([^()\s]*\))*))(?:\s+(?:"([^"]*)"|\'([^\']*)\'))?'
_INLINE_IMAGE_RE = re.compile(rf"!\[([^\[\]]*)\]\({_INLINE_LINK_TARGET_PAT}\)")
_INLINE_LINK_RE = re.compile(rf"\[((?:[^\[\]]|\[[^\[\]]*\])+)\]\({_INLINE_LINK_TARGET_PAT}\)")
_MD_BACKSLASH_ESCAPE_RE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!~|<>])")


def _unescape_explicit_html_entities(text: str) -> str:
    return _EXPLICIT_HTML_ENTITY_RE.sub(lambda m: html.unescape(m.group(0)), text)


def _mask_html_entities(text: str, token_prefix: str) -> tuple[str, list[str]]:
    entity_tokens: list[str] = []

    def _save_entity(m: re.Match[str]) -> str:
        raw = m.group(0)
        if html.unescape(raw) == raw:
            return raw
        entity_tokens.append(raw)
        return f"\x00{token_prefix}{len(entity_tokens) - 1}\x00"

    return _EXPLICIT_HTML_ENTITY_RE.sub(_save_entity, text), entity_tokens


def _unmask_tokens(text: str, token_prefix: str, tokens: list[str]) -> str:
    for idx, tok in enumerate(tokens):
        text = text.replace(f"\x00{token_prefix}{idx}\x00", tok)
    return text


def _escape_html_preserving_entities(text: str, *, quote: bool = False) -> str:
    protected, entity_tokens = _mask_html_entities(text, "TITLEENT")
    return _unmask_tokens(html.escape(protected, quote=quote), "TITLEENT", entity_tokens)


def _sanitize_href(url: str) -> str:
    if _is_unsafe_href(url, unescape_first=True):
        return "#"
    return html.escape(_unescape_explicit_html_entities(url), quote=True)


def _protect_code_and_kbd(text: str) -> tuple[str, list[tuple[str, str]], list[tuple[str, str]]]:
    code_tokens: list[tuple[str, str]] = []
    kbd_tokens: list[tuple[str, str]] = []
    out: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        if text[pos] == "`":
            tick_end, close_start = _scan_backtick_span(text, pos)
            if close_start != -1:
                inner = text[tick_end:close_start]
                if len(inner) >= 2 and inner[0] == " " and inner[-1] == " " and inner.strip(" "):
                    inner = inner[1:-1]
                code_tokens.append((f"<code>{html.escape(inner, quote=False)}</code>", inner))
                out.append(f"\x00CODE{len(code_tokens) - 1}\x00")
                pos = close_start + (tick_end - pos)
                continue
            out.append(text[pos:tick_end])
            pos = tick_end
            continue

        if text[pos : pos + 5].lower() == "<kbd>":
            close_match = re.search(r"</kbd>", text[pos + 5 :], re.IGNORECASE)
            if close_match is not None:
                kbd_raw = text[pos + 5 : pos + 5 + close_match.start()]
                kbd_tokens.append((f"<kbd>{_escape_html_preserving_entities(kbd_raw)}</kbd>", kbd_raw))
                out.append(f"\x00KBD{len(kbd_tokens) - 1}\x00")
                pos = pos + 5 + close_match.end()
                continue

        out.append(text[pos])
        pos += 1
    return "".join(out), code_tokens, kbd_tokens


def _unmask_plain_tokens(
    text: str,
    code_tokens: list[tuple[str, str]],
    kbd_tokens: list[tuple[str, str]],
    *,
    escape_for_attr: bool = False,
) -> str:
    if escape_for_attr:
        escaped = _escape_html_preserving_entities(text, quote=True)
        for idx, (_html_tok, plain) in enumerate(code_tokens):
            escaped = escaped.replace(f"\x00CODE{idx}\x00", html.escape(plain, quote=True))
        for idx, (_html_tok, raw_kbd) in enumerate(kbd_tokens):
            escaped = escaped.replace(f"\x00KBD{idx}\x00", _escape_html_preserving_entities(raw_kbd, quote=True))
        return escaped
    for idx, (_html_tok, plain) in enumerate(code_tokens):
        text = text.replace(f"\x00CODE{idx}\x00", plain)
    for idx, (_html_tok, raw_kbd) in enumerate(kbd_tokens):
        text = text.replace(f"\x00KBD{idx}\x00", raw_kbd)
    return text


def _apply_balanced_em(pattern: str, text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        inner = match.group(1)
        if inner.count("<strong>") != inner.count("</strong>"):
            return match.group(0)
        return f"<em>{inner}</em>"

    return re.sub(pattern, _replace, text)


def _format_plain_inline(text: str) -> str:
    esc_tokens: list[str] = []

    def _save_escape(m: re.Match[str]) -> str:
        esc_tokens.append(html.escape(m.group(1), quote=False))
        return f"\x00ESC{len(esc_tokens) - 1}\x00"

    text = _MD_BACKSLASH_ESCAPE_RE.sub(_save_escape, text)
    protected, entity_tokens = _mask_html_entities(text, "ENT")
    text = html.escape(protected, quote=False)

    text = re.sub(
        r"(?<!\*)\*\*\*(?!\s)((?:[^*]|\*(?!\*\*))+?)(?<!\s)\*\*\*(?!\*)",
        r"<strong><em>\1</em></strong>",
        text,
    )
    text = re.sub(
        r"(?<![\w_])___(?!\s)((?:[^_]|_(?!__))+?)(?<!\s)___(?![\w_])",
        r"<strong><em>\1</em></strong>",
        text,
    )
    text = re.sub(
        r"(?<!\*)\*\*(?!\s)((?:[^*]|\*(?!\*)|(?<=[^\s*])\*(?=\*\*(?!\*)))+?)(?<!\s)\*\*(?!\*)",
        r"<strong>\1</strong>",
        text,
    )
    text = re.sub(
        r"(?<![\w_])__(?!\s)((?:[^_]|_(?!_)|(?<=[^\s_])_(?=__(?!_)))+?)(?<!\s)__(?![\w_])",
        r"<strong>\1</strong>",
        text,
    )
    text = _apply_balanced_em(r"(?<!\*)\*(?!\s)([^*]+?)(?<!\s)\*(?!\*)", text)
    text = _apply_balanced_em(r"(?<![\w_])_(?!\s)([^_]+?)(?<!\s)_(?![\w_])", text)

    text = _unmask_tokens(text, "ENT", entity_tokens)
    return _unmask_tokens(text, "ESC", esc_tokens)


def _extract_markdown_target_and_title(
    match: re.Match[str],
    code_tokens: list[tuple[str, str]],
    kbd_tokens: list[tuple[str, str]],
) -> tuple[str, str]:
    raw_url = match.group(2) if match.group(2) is not None else (match.group(3) or "")
    safe_url = _sanitize_href(_unmask_plain_tokens(raw_url, code_tokens, kbd_tokens))
    raw_title = match.group(4) if match.group(4) is not None else match.group(5)
    title_attr = (
        f' title="{_unmask_plain_tokens(raw_title, code_tokens, kbd_tokens, escape_for_attr=True)}"'
        if raw_title
        else ""
    )
    return safe_url, title_attr


def _format_inline_markdown(text: str) -> str:
    text, code_tokens, kbd_tokens = _protect_code_and_kbd(text)

    img_tokens: list[str] = []

    def replace_image(m: re.Match[str]) -> str:
        alt_text = _unmask_plain_tokens(m.group(1), code_tokens, kbd_tokens, escape_for_attr=True)
        img_url, title_attr = _extract_markdown_target_and_title(m, code_tokens, kbd_tokens)
        img_tokens.append(f'<img src="{img_url}" alt="{alt_text}"{title_attr}>')
        return f"\x00IMG{len(img_tokens) - 1}\x00"

    text = _INLINE_IMAGE_RE.sub(replace_image, text)

    link_tokens: list[str] = []

    def replace_link(m: re.Match[str]) -> str:
        link_text = _format_plain_inline(m.group(1))
        link_url, title_attr = _extract_markdown_target_and_title(m, code_tokens, kbd_tokens)
        link_tokens.append(f'<a href="{link_url}"{title_attr}>{link_text}</a>')
        return f"\x00LINK{len(link_tokens) - 1}\x00"

    text = _INLINE_LINK_RE.sub(replace_link, text)
    text = _format_plain_inline(text)

    text = _unmask_tokens(text, "LINK", link_tokens)
    text = _unmask_tokens(text, "IMG", img_tokens)
    text = _unmask_tokens(text, "KBD", [html_tok for html_tok, _ in kbd_tokens])
    return _unmask_tokens(text, "CODE", [html_tok for html_tok, _ in code_tokens])


def _strip_outer_table_pipes(line: str) -> str:
    cleaned = line.strip()
    if cleaned.startswith("|"):
        cleaned = cleaned[1:]
    if cleaned.endswith("|"):
        backslashes = 0
        idx = len(cleaned) - 2
        while idx >= 0 and cleaned[idx] == "\\":
            backslashes += 1
            idx -= 1
        if backslashes % 2 == 0:
            cleaned = cleaned[:-1]
    return cleaned


def _split_table_row(line: str) -> list[str]:
    cleaned = _strip_outer_table_pipes(line)
    cells: list[str] = []
    buf: list[str] = []
    idx = 0
    length = len(cleaned)
    while idx < length:
        ch = cleaned[idx]
        if ch == "`":
            chunk, idx = _consume_backtick_span(cleaned, idx)
            buf.append(chunk)
            continue
        if ch == "\\" and idx + 1 < length:
            nxt = cleaned[idx + 1]
            if nxt == "|":
                buf.append("|")
                idx += 2
                continue
            if nxt == "\\":
                buf.append("\\\\")
                idx += 2
                continue
        if ch == "|":
            cells.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        idx += 1
    cells.append("".join(buf).strip())
    return cells


_TABLE_SEP_CELL_RE = re.compile(r"^(:?)-{1,}(:?)$")


def _parse_table_separator(line: str) -> list[str | None] | None:
    stripped = line.strip()
    if not stripped or "|" not in stripped:
        return None
    cleaned = _strip_outer_table_pipes(stripped)
    cells = [c.strip() for c in cleaned.split("|")]
    if not cells:
        return None
    alignments: list[str | None] = []
    for cell in cells:
        m = _TABLE_SEP_CELL_RE.match(cell)
        if not m:
            return None
        left, right = m.groups()
        if left and right:
            alignments.append("center")
        elif right:
            alignments.append("right")
        elif left:
            alignments.append("left")
        else:
            alignments.append(None)
    return alignments


def _render_table_html(
    headers: list[str],
    alignments: list[str | None],
    rows: list[list[str]],
) -> str:
    max_row_cols = max((len(r) for r in rows), default=0)
    num_cols = max(len(headers), len(alignments), max_row_cols)
    parts: list[str] = ["\t<table>\n", "\t\t<thead>\n"]

    def _append_row(row: list[str], cell_tag: str) -> None:
        parts.append("\t\t\t<tr>\n")
        for i in range(num_cols):
            cell_text = row[i] if i < len(row) else ""
            align = alignments[i] if i < len(alignments) else None
            align_attr = f' align="{align}"' if align else ""
            formatted = _format_inline_markdown(cell_text)
            parts.append(f"\t\t\t\t<{cell_tag}{align_attr}>{formatted}</{cell_tag}>\n")
        parts.append("\t\t\t</tr>\n")

    _append_row(headers, "th")
    parts.append("\t\t</thead>\n")
    if rows:
        parts.append("\t\t<tbody>\n")
        for row in rows:
            _append_row(row, "td")
        parts.append("\t\t</tbody>\n")
    parts.append("\t</table>\n")
    return "".join(parts)


_HR_LINE_RE = re.compile(r"^(?:-\s*){3,}$|^(?:\*\s*){3,}$|^(?:_\s*){3,}$")


def _next_nonblank_line(lines: list[str], start_idx: int) -> str | None:
    for probe in range(start_idx, len(lines)):
        if lines[probe].strip():
            return lines[probe]
    return None


_MD_LIST_LINE_RE = re.compile(r"^(?:\s*[*+-]\s+|\s*\d+\.\s+)")
_MD_UL_RE = re.compile(r"^(\s*)[*+-]\s+(.*)$")
_MD_OL_RE = re.compile(r"^(\s*)\d+\.\s+(.*)$")
_MD_DL_DEF_RE = re.compile(r"^:\s+(.*)$")
_MD_TABLE_STOP_PREFIX_RE = re.compile(r"^(?:`{3,}|~{3,}|#{1,6}\s+)")


def _fallback_markdown_to_html_body(md_text: str, *, _quote_depth: int = 0) -> str:
    """Fallback pure-Python Markdown body generator used when optional HTML conversion packages are unavailable."""
    lines = _split_lf(md_text)
    body_parts: list[str] = []
    in_code_block = False
    code_block_in_list = False
    code_fence_char = ""
    code_fence_len = 0
    code_block_prefix = ""
    code_block_lines: list[str] = []
    code_block_lang = ""
    in_html_comment = False
    in_quote = False
    quote_lines: list[str] = []
    in_list = False
    list_items: list[tuple[int, str, str, list[str]]] = []
    in_dl = False
    dl_items: list[tuple[str, list[str]]] = []
    paragraph_lines: list[str] = []

    def emit_code_block() -> None:
        nonlocal in_code_block, code_block_in_list, code_fence_char, code_fence_len
        nonlocal code_block_prefix, code_block_lines, code_block_lang
        if in_code_block:
            escaped_code = html.escape("\n".join(code_block_lines))
            escaped_lang = html.escape(code_block_lang, quote=True)
            class_attr = f' class="language-{escaped_lang}"' if code_block_lang else ""
            rendered_pre = f"<pre><code{class_attr}>{escaped_code}</code></pre>"
            if code_block_in_list and list_items:
                list_items[-1][3].append(rendered_pre)
            else:
                body_parts.append(f"\t{rendered_pre}\n")
            code_block_lines = []
            code_block_lang = ""
            code_fence_char = ""
            code_fence_len = 0
            code_block_prefix = ""
            code_block_in_list = False
            in_code_block = False

    def flush_paragraph() -> None:
        nonlocal paragraph_lines
        if paragraph_lines:
            segments: list[list[str]] = [[]]
            for p_idx, p_line in enumerate(paragraph_lines):
                has_hard_break = p_idx < len(paragraph_lines) - 1 and p_line.endswith("  ")
                trimmed = p_line.strip()
                if trimmed:
                    segments[-1].append(trimmed)
                if has_hard_break and segments[-1]:
                    segments.append([])
            formatted_segments = [_format_inline_markdown(" ".join(seg)) for seg in segments if seg]
            if formatted_segments:
                body_parts.append(f"\t<p>{'<br>'.join(formatted_segments)}</p>\n")
            paragraph_lines = []

    def flush_quote() -> None:
        nonlocal in_quote, quote_lines
        if in_quote:
            inner_md = "\n".join(quote_lines)
            if inner_md.strip():
                if _quote_depth < 16:
                    rendered_inner = _fallback_markdown_to_html_body(inner_md, _quote_depth=_quote_depth + 1)
                    if rendered_inner.strip():
                        indented_lines: list[str] = []
                        in_pre_block = False
                        for inner_line in _split_lf(rendered_inner.rstrip("\n")):
                            if in_pre_block:
                                indented_lines.append(f"{inner_line}\n")
                            elif inner_line:
                                indented_lines.append(f"\t{inner_line}\n")
                            else:
                                indented_lines.append("\n")
                            lower_line = inner_line.lower()
                            if "<pre" in lower_line and "</pre>" not in lower_line:
                                in_pre_block = True
                            elif "</pre>" in lower_line:
                                in_pre_block = False
                        body_parts.append(f"\t<blockquote>\n{''.join(indented_lines)}\t</blockquote>\n")
                else:
                    formatted = _format_inline_markdown(" ".join(q for q in quote_lines if q))
                    body_parts.append(f"\t<blockquote>\n\t\t<p>{formatted}</p>\n\t</blockquote>\n")
            quote_lines = []
            in_quote = False

    def flush_list() -> None:
        nonlocal in_list, list_items
        if in_list:
            if list_items:
                stack: list[tuple[int, str]] = []

                def _item_body(formatted: str, extra_blocks: list[str], tabs: str) -> str:
                    if not extra_blocks:
                        return formatted
                    blocks_html = "".join(f"\n{tabs}\t{blk}" for blk in extra_blocks)
                    return f"{formatted}{blocks_html}"

                def _open_list(tag: str, formatted: str, extra_blocks: list[str], indent: int, *, nested: bool) -> None:
                    tabs = "\t" * (len(stack) + 1)
                    prefix = "\n" if nested else ""
                    body_parts.append(
                        f"{prefix}{tabs}<{tag}>\n{tabs}\t<li>{_item_body(formatted, extra_blocks, tabs + chr(9))}"
                    )
                    stack.append((indent, tag))

                def _close_list() -> None:
                    _top_indent, top_tag = stack.pop()
                    tabs = "\t" * (len(stack) + 1)
                    body_parts.append(f"</li>\n{tabs}</{top_tag}>\n")

                for indent, tag, item_text, extra_blocks in list_items:
                    formatted = _format_inline_markdown(item_text)
                    if not stack:
                        _open_list(tag, formatted, extra_blocks, indent, nested=False)
                    elif indent > stack[-1][0]:
                        _open_list(tag, formatted, extra_blocks, indent, nested=True)
                    else:
                        while len(stack) > 1 and indent < stack[-1][0]:
                            _close_list()
                        if indent > stack[-1][0]:
                            _open_list(tag, formatted, extra_blocks, indent, nested=True)
                        elif stack[-1][1] != tag and (
                            indent == stack[-1][0] or (len(stack) == 1 and indent < stack[-1][0])
                        ):
                            _close_list()
                            _open_list(tag, formatted, extra_blocks, indent, nested=False)
                        else:
                            tabs = "\t" * (len(stack) + 1)
                            body_parts.append(f"</li>\n{tabs}<li>{_item_body(formatted, extra_blocks, tabs)}")
                while stack:
                    _close_list()
            list_items = []
            in_list = False

    def flush_dl() -> None:
        nonlocal in_dl, dl_items
        if in_dl:
            if dl_items:
                body_parts.append("\t<dl>\n")
                for term, defs in dl_items:
                    term_fmt = _format_inline_markdown(term)
                    body_parts.append(f"\t\t<dt>{term_fmt}</dt>\n")
                    for definition in defs:
                        def_fmt = _format_inline_markdown(definition)
                        body_parts.append(f"\t\t<dd>{def_fmt}</dd>\n")
                body_parts.append("\t</dl>\n")
            dl_items = []
            in_dl = False

    def flush_all() -> None:
        emit_code_block()
        flush_quote()
        flush_list()
        flush_dl()
        flush_paragraph()

    idx = 0
    num_lines = len(lines)
    while idx < num_lines:
        line = lines[idx]
        stripped = line.strip()

        if in_html_comment:
            idx += 1
            if "-->" in stripped:
                in_html_comment = False
            continue

        if not in_code_block and idx + 1 < num_lines and "|" in line:
            alignments = _parse_table_separator(lines[idx + 1])
            if alignments is not None:
                flush_all()
                headers = _split_table_row(line)
                idx += 2
                table_rows: list[list[str]] = []
                while idx < num_lines:
                    r_line = lines[idx]
                    r_stripped = r_line.strip()
                    if not r_stripped or "|" not in r_line:
                        break
                    if (
                        _MD_TABLE_STOP_PREFIX_RE.match(r_stripped)
                        or r_stripped.startswith(">")
                        or _MD_LIST_LINE_RE.match(r_line)
                    ):
                        break
                    table_rows.append(_split_table_row(r_line))
                    idx += 1
                body_parts.append(_render_table_html(headers, alignments, table_rows))
                continue

        idx += 1

        fence_event, new_char, new_len, fence_info = _update_code_fence(stripped, code_fence_char, code_fence_len)
        if fence_event == "open":
            if in_list and list_items and line.startswith(("  ", "\t")):
                flush_quote()
                flush_dl()
                flush_paragraph()
                code_block_in_list = True
            else:
                flush_all()
                code_block_in_list = False
            in_code_block = True
            code_fence_char = new_char
            code_fence_len = new_len
            code_block_prefix = line[: len(line) - len(line.lstrip(" \t"))]
            code_block_lines = []
            code_block_lang = fence_info
            continue
        if fence_event == "close":
            emit_code_block()
            continue

        if in_code_block:
            if code_block_prefix:
                if line.startswith(code_block_prefix):
                    code_block_lines.append(line[len(code_block_prefix) :])
                elif not line.strip():
                    code_block_lines.append("")
                else:
                    code_block_lines.append(line)
            else:
                code_block_lines.append(line)
            continue

        if (
            stripped.startswith("<!--")
            and (not paragraph_lines)
            and (stripped.endswith("-->") or "-->" not in stripped)
        ):
            flush_all()
            if "-->" not in stripped:
                in_html_comment = True
            continue

        if not stripped:
            nxt = _next_nonblank_line(lines, idx)
            if in_quote and nxt is not None and nxt.lstrip().startswith(">"):
                quote_lines.append("")
                continue
            if in_list and nxt is not None:
                nxt_stripped = nxt.strip()
                is_next_list_item = bool(_MD_LIST_LINE_RE.match(nxt))
                is_indented_cont = (
                    nxt.startswith(("  ", "\t"))
                    and not re.match(r"^(?:#{1,6}\s+|:\s+|>\s?)", nxt_stripped)
                    and not _HR_LINE_RE.match(nxt_stripped)
                )
                if is_next_list_item or is_indented_cont:
                    continue
            if (in_dl or paragraph_lines) and nxt is not None and _MD_DL_DEF_RE.match(nxt.strip()):
                continue
            flush_all()
            continue

        if _HR_LINE_RE.match(stripped):
            flush_all()
            body_parts.append("\t<hr>\n")
            continue

        parsed_heading = _parse_atx_heading(stripped)
        if parsed_heading is not None:
            flush_all()
            level, h_text, anchor_id = parsed_heading
            formatted_h = _format_inline_markdown(h_text)
            id_attr = f' id="{html.escape(anchor_id, quote=True)}"' if anchor_id else ""
            body_parts.append(f"\t<h{level}{id_attr}>{formatted_h}</h{level}>\n")
            continue

        if stripped.startswith(">"):
            flush_list()
            flush_dl()
            flush_paragraph()
            in_quote = True
            inner_q_line = line.lstrip(" \t")[1:]
            if inner_q_line.startswith(" "):
                inner_q_line = inner_q_line[1:]
            quote_lines.append(inner_q_line)
            continue

        list_match = _MD_UL_RE.match(line)
        list_tag = "ul"
        if not list_match:
            list_match = _MD_OL_RE.match(line)
            list_tag = "ol"
        if list_match:
            flush_quote()
            flush_dl()
            flush_paragraph()
            in_list = True
            indent = len(list_match.group(1))
            list_items.append((indent, list_tag, list_match.group(2).strip(), []))
            continue

        dl_match = _MD_DL_DEF_RE.match(stripped)
        if dl_match:
            if paragraph_lines:
                flush_quote()
                flush_list()
                term = paragraph_lines.pop()
                if paragraph_lines:
                    flush_dl()
                    flush_paragraph()
                in_dl = True
                dl_items.append((term.strip(), [dl_match.group(1).strip()]))
                continue
            elif in_dl and dl_items:
                dl_items[-1][1].append(dl_match.group(1).strip())
                continue

        if in_dl and dl_items and (line.startswith("   ") or line.startswith("\t")):
            dl_items[-1][1][-1] = f"{dl_items[-1][1][-1]} {stripped}"
            continue

        if in_list and (line.startswith("  ") or line.startswith("\t")):
            if list_items:
                prev_lvl, prev_type, prev_txt, prev_blocks = list_items[-1]
                list_items[-1] = (prev_lvl, prev_type, f"{prev_txt} {stripped}", prev_blocks)
            continue

        if in_quote:
            if idx < num_lines and _MD_DL_DEF_RE.match(lines[idx].strip()):
                flush_quote()
            else:
                quote_lines.append(line.lstrip(" \t"))
                continue

        if in_list:
            flush_list()
        paragraph_lines.append(line)

    flush_all()
    return "".join(body_parts)


def _markdown_to_doc_html(
    md_text: str,
    language: str = "en",
    is_rtl: bool | None = None,
    title: str | None = None,
) -> str:
    """Convert Markdown to documentation HTML."""
    if is_rtl is None:
        is_rtl = _is_rtl_language(language)

    md_cleaned = _preprocess_markdown_text(md_text)
    doc_title = title or _get_title_from_markdown(md_cleaned) or "Google TTS For NVDA"
    html_body = _generate_doc_html_body(md_cleaned)

    lang_attr = html.escape(language.replace("_", "-"), quote=True)
    dir_attr = ' dir="rtl"' if is_rtl else ""
    title_escaped = _escape_html_preserving_entities(doc_title)

    html_lines = [
        "<!DOCTYPE html>",
        f'<html lang="{lang_attr}"{dir_attr}>',
        "<head>",
        '\t<meta charset="UTF-8">',
        '\t<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"\t<title>{title_escaped}</title>",
        "</head>",
        "<body>",
        html_body.rstrip(),
        "</body>",
        "</html>\n",
    ]
    return "\n".join(html_lines)


def _convert_html_file_to_md(html_path: Path, md_path: Path) -> tuple[bool, str]:
    if not html_path.is_file():
        return False, f"HTML file not found: {_relative_to_addon(html_path)}"
    try:
        raw_html = html_path.read_text(encoding="utf-8-sig")
        lxml_errors = _check_html_content_with_lxml(raw_html, str(_relative_to_addon(html_path)))
        if lxml_errors:
            return False, f"HTML file has syntax errors: {'; '.join(lxml_errors)}"
        raw_html = _rewrite_table_cell_align_styles(raw_html)
        raw_html = _sanitize_doc_html(raw_html, allow_document_title=True)
        converter = _DocHtmlToMarkdown()
        converter.feed(raw_html)
        converter.close()
        md_text = converter.get_markdown()
        _atomic_write_text(md_path, md_text, prefix=".convert-md-")
        return True, f"Generated {_relative_to_addon(md_path)} from {_relative_to_addon(html_path)}"
    except Exception as exc:
        return False, f"Failed to convert {_relative_to_addon(html_path)} to Markdown: {exc}"


def _convert_md_file_to_html(md_path: Path, html_path: Path, language: str) -> tuple[bool, str]:
    if not md_path.is_file():
        return False, f"Markdown file not found: {_relative_to_addon(md_path)}"
    try:
        md_text = md_path.read_text(encoding="utf-8-sig")
        is_rtl = _is_rtl_language(language)
        html_text = _markdown_to_doc_html(md_text, language=language, is_rtl=is_rtl)
        lxml_errors = _check_html_content_with_lxml(html_text, str(_relative_to_addon(html_path)))
        if lxml_errors:
            return False, f"Generated HTML has syntax errors: {'; '.join(lxml_errors)}"
        _atomic_write_text(html_path, html_text, prefix=".convert-html-")
        direction = "rtl" if is_rtl else "ltr"
        return (
            True,
            f"Generated {_relative_to_addon(html_path)} from {_relative_to_addon(md_path)} (lang={language}, dir={direction})",
        )
    except Exception as exc:
        return False, f"Failed to convert {_relative_to_addon(md_path)} to HTML: {exc}"


def _build_doc_for_language(language: str) -> tuple[bool, str]:
    """Build doc/<language>/readme.html from readme.po or readme.md."""
    if language == "en":
        return False, f"{language}: readme.html is the English source document"
    doc_dir = DOC_DIR / language
    _remove_stale_doc_mo_files(doc_dir)
    po_path = doc_dir / "readme.po"
    md_path = doc_dir / "readme.md"
    html_path = doc_dir / "readme.html"

    # Priority 1: Compile from PO file
    if po_path.is_file():
        return _build_doc_from_po(language, po_path, html_path)

    # Priority 2: Compile from Markdown file
    if md_path.is_file():
        return _convert_md_file_to_html(md_path, html_path, language)

    # Priority 3: Keep existing HTML file
    if html_path.is_file():
        return False, f"{language}: readme.html already exists (no readme.po or readme.md source to compile)"

    return False, f"{language}: no readme.po, readme.md, or readme.html found"


def _html_root_has_rtl_dir(html_text: str) -> bool:
    return _scan_html_markup(html_text).html_root_dir == "rtl"


def _check_or_clean_stale_doc_mo_files(language: str, doc_dir: Path, *, check_only: bool) -> list[str]:
    if not doc_dir.is_dir():
        return []
    errors: list[str] = []
    for stale_mo in sorted(doc_dir.glob("*.mo")):
        if check_only:
            errors.append(f"{language}: unexpected .mo file in documentation folder: {_relative_to_addon(stale_mo)}")
        else:
            stale_mo.unlink(missing_ok=True)
    return errors


def _check_doc_folder_health(language: str, check_only: bool, *, will_rebuild_docs: bool = False) -> list[str]:
    doc_dir = DOC_DIR / language
    errors = _check_or_clean_stale_doc_mo_files(language, doc_dir, check_only=check_only)
    html_path = doc_dir / "readme.html"
    po_path = doc_dir / "readme.po"
    md_path = doc_dir / "readme.md"
    if not html_path.is_file() and not po_path.is_file() and not md_path.is_file():
        errors.append(f"{language}: missing documentation file: {_relative_to_addon(html_path)}")
    elif html_path.is_file() and _is_rtl_language(language):
        if not (will_rebuild_docs and (po_path.is_file() or md_path.is_file())):
            try:
                content = html_path.read_text(encoding="utf-8-sig", errors="replace")
                if not _html_root_has_rtl_dir(content):
                    errors.append(
                        f'{language}: RTL documentation missing dir="rtl" attribute in {_relative_to_addon(html_path)}'
                    )
            except OSError as exc:
                errors.append(f"{language}: could not read {_relative_to_addon(html_path)}: {exc}")
    return errors


def _validate_doc_html_against_en(
    language: str,
    source_path: Path,
    doc_name: str,
    active_checks: set[str] | frozenset[str],
    render_html: Callable[[str], str] | None = None,
    *,
    check_security: bool = True,
) -> list[str]:
    try:
        raw_text = source_path.read_text(encoding="utf-8-sig")
        html_text = render_html(raw_text) if render_html is not None else raw_text
        source_rel = str(_relative_to_addon(source_path))
        errors = _check_html_content_with_lxml(html_text, source_rel)
        if check_security:
            errors.extend(_check_doc_html_security(html_text, source_rel))
        en_segs = [s for _, s in _extract_doc_segments(DOC_EN_PATH.read_text(encoding="utf-8-sig"))]
        lang_segs = [s for _, s in _extract_doc_segments(html_text)]
        errors.extend(_check_doc_segments(language, en_segs, lang_segs, doc_name, active_checks))
        return errors
    except Exception as exc:
        return [f"{language}: could not validate {_relative_to_addon(source_path)}: {exc}"]


def _check_doc_language(
    language: str,
    supported_languages: set[str] | None = None,
    checks: set[str] | None = None,
    check_only: bool = True,
    msgfmt_path: Path | None = None,
) -> list[str]:
    """Check documentation translation for a specific language (missing, obsolete, fuzzy, RTL, language code, HTML tags, placeholders)."""
    active_checks = DEFAULT_DOC_CHECKS if checks is None else checks
    check_security = CHECK_PLACEHOLDERS in active_checks or not check_only
    doc_dir = DOC_DIR / language
    po_path = doc_dir / "readme.po"
    md_path = doc_dir / "readme.md"
    html_path = doc_dir / "readme.html"
    errors: list[str] = []

    if language == "en":
        if not html_path.is_file():
            errors.append(f"en: missing English source document: {_relative_to_addon(html_path)}")
        if po_path.is_file():
            errors.append(
                f"en: unexpected readme.po in English source documentation folder: {_relative_to_addon(po_path)}"
            )
        if CHECK_DOCS in active_checks:
            errors.extend(_check_or_clean_stale_doc_mo_files("en", doc_dir, check_only=True))
        if html_path.is_file():
            try:
                en_html_text = html_path.read_text(encoding="utf-8-sig")
                en_rel = str(_relative_to_addon(html_path))
                errors.extend(_check_html_content_with_lxml(en_html_text, en_rel))
                if check_security:
                    errors.extend(_check_doc_html_security(en_html_text, en_rel))
                if CHECK_PLACEHOLDERS in active_checks:
                    for _line_no, seg in _extract_doc_segments(en_html_text):
                        for tag_err in _check_html_tag_interpolations(seg, seg):
                            errors.append(
                                f"en: HTML tag issue in English source document for {_message_preview(seg)!r}: {tag_err}"
                            )
            except Exception as exc:
                errors.append(f"en: could not parse English source document: {exc}")
        return errors

    if CHECK_LANGUAGE in active_checks and supported_languages is not None and language not in supported_languages:
        errors.append(f"{language}: language code is not present in the NVDA locale folder.")
        return errors

    if CHECK_DOCS in active_checks:
        health_errors = _check_doc_folder_health(language, check_only, will_rebuild_docs=not check_only)
        errors.extend(health_errors)
        if any("missing documentation file" in e for e in health_errors):
            return errors

    if not DOC_EN_PATH.is_file():
        errors.append(f"{language}: English source document missing: {_relative_to_addon(DOC_EN_PATH)}")
        return errors

    if po_path.is_file():
        syntax_errors = _check_po_syntax(po_path, msgfmt_path)
        if syntax_errors:
            errors.extend(syntax_errors)
            return errors
        try:
            catalog, compiled_catalog, parsed_fuzzy_msgids = _parse_po_details(po_path)
            fuzzy_msgids = parsed_fuzzy_msgids if CHECK_FUZZY in active_checks else set()
        except Exception as exc:
            errors.append(f"{language}: could not parse {_relative_to_addon(po_path)}: {exc}")
            return errors

        if CHECK_FUZZY in active_checks:
            for f_id in sorted(fuzzy_msgids):
                errors.append(
                    f"{language}: fuzzy documentation string in readme.po requires review: {_message_preview(f_id)!r}"
                )

        try:
            expected_msgids = {seg for _, seg in _extract_doc_segments(DOC_EN_PATH.read_text(encoding="utf-8-sig"))}
        except Exception as exc:
            errors.append(f"en: could not parse English source document: {exc}")
            return errors

        po_msgids = set(catalog.keys()) - {""}

        if CHECK_DOCS in active_checks:
            for m in sorted(expected_msgids - po_msgids):
                errors.append(f"{language}: missing documentation string in readme.po: {_message_preview(m)!r}")

        for m in sorted(expected_msgids & po_msgids):
            msgstr = compiled_catalog.get(m, "")
            if (CHECK_DOCS in active_checks) and not msgstr.strip():
                errors.append(f"{language}: untranslated documentation string in readme.po: {_message_preview(m)!r}")

        if CHECK_PLACEHOLDERS in active_checks:
            for m in sorted(po_msgids):
                msgstr = catalog.get(m, "")
                if msgstr:
                    errors.extend(
                        _check_string_interpolations(
                            m,
                            msgstr,
                            repr(_message_preview(m)),
                            language,
                            context_phrase="readme.po",
                            always_check_html=True,
                        )
                    )

        if CHECK_OBSOLETE in active_checks:
            for m in sorted(po_msgids - expected_msgids):
                errors.append(f"{language}: obsolete documentation string in readme.po: {_message_preview(m)!r}")
        if CHECK_PLACEHOLDERS in active_checks:
            errors.extend(
                _check_po_extra_interpolations(
                    po_path,
                    language,
                    catalog,
                    context_phrase="readme.po",
                    always_check_html=True,
                )
            )
        if not errors and (CHECK_DOCS in active_checks or check_security):
            try:
                rebuilt_preview, _ = _rebuild_doc_html(compiled_catalog, language)
                po_rel = str(_relative_to_addon(po_path))
                errors.extend(_check_html_content_with_lxml(rebuilt_preview, po_rel))
                if check_security:
                    errors.extend(_check_doc_html_security(rebuilt_preview, po_rel))
            except Exception as exc:
                errors.append(f"{language}: could not validate rebuilt documentation HTML from readme.po: {exc}")

    elif md_path.is_file():
        errors.extend(
            _validate_doc_html_against_en(
                language,
                md_path,
                "readme.md",
                active_checks,
                render_html=lambda text: _markdown_to_doc_html(
                    text, language=language, is_rtl=_is_rtl_language(language)
                ),
                check_security=check_security,
            )
        )

    elif html_path.is_file():
        errors.extend(
            _validate_doc_html_against_en(
                language,
                html_path,
                "readme.html",
                active_checks,
                check_security=check_security,
            )
        )

    elif CHECK_DOCS not in active_checks and (active_checks & {CHECK_OBSOLETE, CHECK_FUZZY, CHECK_PLACEHOLDERS}):
        errors.append(f"{language}: missing documentation file: {_relative_to_addon(html_path)}")

    return errors


def _check_language_files(
    language_dir: Path,
    supported_languages: set[str] | None = None,
    checks: set[str] | None = None,
    check_only: bool = True,
    msgfmt_path: Path | None = None,
) -> list[str]:
    active_checks = DEFAULT_UI_CHECKS if checks is None else checks
    language = language_dir.name
    errors: list[str] = []
    if CHECK_LANGUAGE in active_checks and supported_languages is not None and language not in supported_languages:
        errors.append(f"{language}: language code is not present in the NVDA locale folder.")
        return errors
    manifest_path = language_dir / "manifest.ini"
    if check_only and CHECK_MANIFEST in active_checks and not manifest_path.is_file():
        errors.append(f"{language}: missing localized manifest file: {_relative_to_addon(manifest_path)}")
    po_path = language_dir / "LC_MESSAGES" / "nvda.po"
    if not po_path.is_file():
        errors.append(f"{language}: missing translation file: {_relative_to_addon(po_path)}")
    else:
        errors.extend(_check_po_syntax(po_path, msgfmt_path))
    if CHECK_DOCS in active_checks:
        errors.extend(_check_doc_folder_health(language, check_only, will_rebuild_docs=False))
    if CHECK_SORT in active_checks:
        errors.extend(_check_language_sort_file(language_dir))
    return errors


def _check_language_sort_file(language_dir: Path) -> list[str]:
    path = language_dir / "languageSort.json"
    if not path.exists():
        return []
    language = language_dir.name
    errors: list[str] = []
    if _file_has_utf8_bom(path):
        return [f"{language}: languageSort.json must be UTF-8 without BOM."]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"{language}: languageSort.json could not be parsed: {exc}"]
    if not isinstance(data, dict):
        return [f"{language}: languageSort.json must contain a JSON object."]
    letter_order = data.get("letterOrder")
    if not isinstance(letter_order, list) or not letter_order:
        errors.append(f"{language}: languageSort.json field 'letterOrder' must be a non-empty list.")
    else:
        seen_letters: set[str] = set()
        for index, item in enumerate(letter_order):
            if not isinstance(item, str) or not item:
                errors.append(f"{language}: languageSort.json letterOrder[{index}] must be a non-empty string.")
                continue
            normalized_item = unicodedata.normalize("NFC", item.casefold())
            if len(normalized_item) != 1:
                errors.append(
                    f"{language}: languageSort.json letterOrder[{index}] must normalize to a single character."
                )
                continue
            if normalized_item in seen_letters:
                errors.append(f"{language}: languageSort.json repeats letter {item!r} in letterOrder.")
            seen_letters.add(normalized_item)
    strip_prefixes = data.get("stripPrefixes", [])
    if not isinstance(strip_prefixes, list) or any(not isinstance(item, str) or not item for item in strip_prefixes):
        errors.append(f"{language}: languageSort.json field 'stripPrefixes' must be a list of non-empty strings.")
    ignored_marks = data.get("ignoreCombiningMarks", [])
    if not isinstance(ignored_marks, list):
        errors.append(
            f"{language}: languageSort.json field 'ignoreCombiningMarks' must be a list of combining mark names."
        )
    else:
        for item in ignored_marks:
            if not isinstance(item, str) or not item:
                errors.append(f"{language}: languageSort.json combining mark names must be non-empty strings.")
                continue
            if _combining_mark_from_name(item) is None:
                errors.append(f"{language}: languageSort.json has unknown combining mark name: {item!r}.")
    allowed_fields = {"stripPrefixes", "letterOrder", "ignoreCombiningMarks"}
    for key in data:
        if key not in allowed_fields:
            errors.append(f"{language}: languageSort.json has unknown field {key!r}.")
    return errors


def _combining_mark_from_name(name: str) -> str | None:
    normalized_name = name.upper()
    for candidate in (f"COMBINING {normalized_name}", f"COMBINING {normalized_name} ACCENT"):
        try:
            return unicodedata.lookup(candidate)
        except KeyError:
            continue
    return None


def _describe_checks_generic(checks: set[str], order: tuple[str, ...], labels: dict[str, str]) -> str:
    active = [labels[name] for name in order if name in checks]
    return ", ".join(active) if active else "none"


def _describe_checks(checks: set[str]) -> str:
    return _describe_checks_generic(checks, CHECK_ORDER, CHECK_LABELS)


def _format_run_summary(
    languages_str: str,
    described_checks: str,
    check_only: bool,
    found_locale_dirs: list[Path],
    has_language_check: bool,
) -> None:
    print("")
    print(f"Selected locales: {languages_str}")
    print(f"Checks: {described_checks}")
    print(f"Action: {'check only' if check_only else 'build generated files'}")
    if has_language_check:
        if found_locale_dirs:
            locale_paths = "; ".join(str(path) for path in found_locale_dirs)
            print(f"NVDA locale source: {locale_paths}")
        else:
            print("NVDA locale source: not found; language-code support check will be skipped")
    print("")


def _print_run_summary(
    language_dirs: list[Path],
    checks: set[str],
    check_only: bool,
    found_locale_dirs: list[Path],
) -> None:
    languages = ", ".join(path.name for path in language_dirs) if language_dirs else "none"
    _format_run_summary(languages, _describe_checks(checks), check_only, found_locale_dirs, CHECK_LANGUAGE in checks)


DOC_CHECK_ORDER = (
    CHECK_LANGUAGE,
    CHECK_DOCS,
    CHECK_PLACEHOLDERS,
    CHECK_OBSOLETE,
    CHECK_FUZZY,
)
DOC_CHECK_LABELS = {
    CHECK_LANGUAGE: "NVDA language code",
    CHECK_DOCS: "documentation and RTL direction",
    CHECK_PLACEHOLDERS: "HTML tags, links, and placeholders",
    CHECK_OBSOLETE: "obsolete documentation strings",
    CHECK_FUZZY: "fuzzy translations",
}


def _describe_doc_checks(checks: set[str]) -> str:
    return _describe_checks_generic(checks, DOC_CHECK_ORDER, DOC_CHECK_LABELS)


def _print_doc_run_summary(
    languages: list[str],
    checks: set[str],
    check_only: bool,
    found_locale_dirs: list[Path],
) -> None:
    lang_str = ", ".join(languages) if languages else "none"
    _format_run_summary(lang_str, _describe_doc_checks(checks), check_only, found_locale_dirs, CHECK_LANGUAGE in checks)


def _parse_checks(
    values: list[str] | None,
    strict: bool,
    default_checks: set[str] | frozenset[str] | None = None,
    valid_checks: set[str] | frozenset[str] | None = None,
) -> set[str]:
    checks = set(default_checks if default_checks is not None else DEFAULT_CHECKS)
    if strict and (valid_checks is None or CHECK_UI in valid_checks):
        checks.add(CHECK_UI)
    if not values:
        return checks
    checks = set()
    allowed_pool = ALL_CHECKS if valid_checks is None else valid_checks
    allowed_names = set(allowed_pool) | {"all"}
    for raw_value in values:
        for item in raw_value.split(","):
            name = item.strip().lower()
            if not name:
                continue
            if name not in allowed_names:
                raise ValueError(f"unknown check {name!r}; choose from {', '.join(sorted(allowed_names))}")
            if name == "all":
                checks.update(allowed_pool)
            else:
                checks.add(name)
    if not checks:
        raise ValueError(f"at least one check must be specified; choose from {', '.join(sorted(allowed_names))}")
    return checks


class _MenuBack:
    pass


_MENU_BACK = _MenuBack()


def _prompt_number(prompt: str, minimum: int, maximum: int) -> int:
    while True:
        raw_value = input(prompt).strip()
        try:
            value = int(raw_value)
        except ValueError:
            print(f"Enter a number from {minimum} to {maximum}.")
            continue
        if minimum <= value <= maximum:
            return value
        print(f"Enter a number from {minimum} to {maximum}.")


def _prompt_language_code(allow_back: bool = False) -> str | None:
    prompt = "Language code (0 to go back): " if allow_back else "Language code: "
    while True:
        raw = input(prompt).strip()
        if allow_back and raw == "0":
            return None
        language = _normalize_language_code(raw)
        if language:
            return language
        print("Enter a language code.")


def _prompt_languages(languages: list[str], allow_back: bool = True) -> list[str] | None | _MenuBack:
    print("")
    print("Locales:")
    print("  1. All addon locales")
    for index, language in enumerate(languages, start=2):
        print(f"  {index}. {language}")
    manual_choice = len(languages) + 2
    print(f"  {manual_choice}. Enter language code manually")
    if allow_back:
        print("  0. Go back")
        min_choice = 0
    else:
        min_choice = 1
    choice = _prompt_number(f"Choose {min_choice}-{manual_choice}: ", min_choice, manual_choice)
    if choice == 0:
        return _MENU_BACK
    if choice == 1:
        return None
    if choice == manual_choice:
        code = _prompt_language_code(allow_back=allow_back)
        if code is None:
            return _MENU_BACK
        return [code]
    return [languages[choice - 2]]


def _prompt_checks_generic(
    default_checks: set[str] | frozenset[str],
    default_label: str,
    numbered_checks: list[tuple[str, str]],
    available_checks_str: str,
    allow_back: bool = True,
    valid_checks: set[str] | frozenset[str] | None = None,
) -> set[str] | _MenuBack:
    print("")
    print("Check mode:")
    print(f"  1. {default_label}")
    for index, (_check, label) in enumerate(numbered_checks, start=2):
        print(f"  {index}. {label}")
    custom_choice = len(numbered_checks) + 2
    print(f"  {custom_choice}. Custom checks")
    if allow_back:
        print("  0. Go back")
        min_choice = 0
    else:
        min_choice = 1
    mode = _prompt_number(f"Choose {min_choice}-{custom_choice}: ", min_choice, custom_choice)
    if mode == 0:
        return _MENU_BACK
    if mode == 1:
        return set(default_checks)
    if mode == custom_choice:
        print(f"Available checks: {available_checks_str}")
        if allow_back:
            print("Enter 0 to go back.")
        while True:
            raw_checks = input("Checks, separated by commas: ").strip()
            if allow_back and raw_checks == "0":
                return _MENU_BACK
            try:
                return _parse_checks(
                    [raw_checks],
                    strict=False,
                    default_checks=default_checks,
                    valid_checks=valid_checks,
                )
            except ValueError as exc:
                print(f"Error: {exc}")
                print(f"Enter valid checks ({available_checks_str}) or 0 to go back.")
    return {numbered_checks[mode - 2][0]}


def _prompt_checks(default_checks: set[str], allow_back: bool = True) -> set[str] | _MenuBack:
    default_label = (
        "Default checks (all UI categories)"
        if default_checks == DEFAULT_UI_CHECKS
        else f"Default checks ({_describe_checks(default_checks)})"
    )
    return _prompt_checks_generic(
        default_checks=default_checks,
        default_label=default_label,
        numbered_checks=[
            (CHECK_LANGUAGE, "NVDA language code only"),
            (CHECK_MANIFEST, "Manifest only"),
            (CHECK_DOCS, "Documentation only"),
            (CHECK_UI, "UI strings only"),
            (CHECK_PLACEHOLDERS, "Placeholders and format specifiers only"),
            (CHECK_SORT, "Language sorting only"),
            (CHECK_OBSOLETE, "Obsolete source strings only"),
            (CHECK_FUZZY, "Fuzzy translations only"),
        ],
        available_checks_str="language, manifest, docs, ui, placeholders, sort, obsolete, fuzzy, all",
        allow_back=allow_back,
    )


def _prompt_doc_checks(
    default_checks: set[str] | frozenset[str] | None = None,
    allow_back: bool = True,
) -> set[str] | _MenuBack:
    base_checks = set(default_checks) if default_checks is not None else set(DEFAULT_DOC_CHECKS)
    return _prompt_checks_generic(
        default_checks=base_checks,
        default_label="Default checks (all doc categories)",
        numbered_checks=[
            (CHECK_LANGUAGE, "NVDA language code only"),
            (CHECK_DOCS, "Documentation and RTL direction only"),
            (CHECK_PLACEHOLDERS, "HTML tags, links, and placeholders only"),
            (CHECK_OBSOLETE, "Obsolete documentation strings only"),
            (CHECK_FUZZY, "Fuzzy translations only"),
        ],
        available_checks_str="language, docs, placeholders, obsolete, fuzzy, all",
        allow_back=allow_back,
        valid_checks=DEFAULT_DOC_CHECKS,
    )


def _prompt_locale_choice(pool: list[str]) -> list[str] | None | _MenuBack:
    if pool:
        return _prompt_languages(pool, allow_back=True)
    code = _prompt_language_code(allow_back=True)
    return [code] if code else _MENU_BACK


def _prompt_build_or_check_action() -> int:
    print("")
    print("Action:")
    print("  1. Check only")
    print("  2. Build generated files")
    print("  0. Go back")
    return _prompt_number("Choose 0-2: ", 0, 2)


def _menu_result(
    selected_languages: list[str] | None,
    checks: set[str] | frozenset[str],
    *,
    check_only: bool = False,
    extract_template: bool = False,
    update_po: bool = False,
    build_docs: bool = False,
    extract_doc_template: bool = False,
    update_doc_po: bool = False,
    check_docs: bool = False,
    html_to_md: bool = False,
    md_to_html: bool = False,
) -> tuple[list[str] | None, set[str], bool, bool, bool, bool, bool, bool, bool, bool, bool]:
    return (
        selected_languages,
        set(checks),
        check_only,
        extract_template,
        update_po,
        build_docs,
        extract_doc_template,
        update_doc_po,
        check_docs,
        html_to_md,
        md_to_html,
    )


def _interactive_options(
    default_checks: set[str],
) -> tuple[list[str] | None, set[str], bool, bool, bool, bool, bool, bool, bool, bool, bool] | None:
    try:
        while True:
            languages = _addon_languages()
            doc_languages = _addon_doc_languages()

            print("Google TTS For NVDA translation tools")
            print("")
            print("Task:")
            print("  1. Check or build UI translations (nvda.mo, manifest.ini)")
            print("  2. Generate UI string template (locale\\nvda.pot)")
            print("  3. Update UI PO files from the template (locale\\<lang>\\LC_MESSAGES\\nvda.po)")
            print("  4. Check or build documentation translations (doc\\<lang>\\readme.html)")
            print("  5. Generate documentation string template (doc\\readme.pot)")
            print("  6. Update documentation PO files from the template (doc\\<lang>\\readme.po)")
            print("  7. Convert documentation HTML to Markdown (doc\\<lang>\\readme.html -> readme.md)")
            print("  8. Convert documentation Markdown to HTML (doc\\<lang>\\readme.md -> readme.html)")
            print("  0. Exit")
            task = _prompt_number("Choose 0-8: ", 0, 8)
            if task == 0:
                return None
            if task == 2:
                return _menu_result(None, default_checks, extract_template=True)
            if task == 3:
                selected_languages = _prompt_locale_choice(languages)
                if isinstance(selected_languages, _MenuBack):
                    continue
                return _menu_result(selected_languages, default_checks, update_po=True)
            if task == 4:
                selected_languages = _prompt_locale_choice(doc_languages)
                if isinstance(selected_languages, _MenuBack):
                    continue
                checks = _prompt_doc_checks(DEFAULT_DOC_CHECKS, allow_back=True)
                if isinstance(checks, _MenuBack):
                    continue
                action = _prompt_build_or_check_action()
                if action == 0:
                    continue
                return _menu_result(selected_languages, checks, build_docs=action != 1, check_docs=action == 1)
            if task == 5:
                return _menu_result(None, default_checks, extract_doc_template=True)
            if task == 6:
                selected_languages = _prompt_locale_choice(doc_languages)
                if isinstance(selected_languages, _MenuBack):
                    continue
                return _menu_result(selected_languages, default_checks, update_doc_po=True)
            if task in (7, 8):
                conv_languages = (["en"] if (DOC_DIR / "en").is_dir() else []) + doc_languages
                selected_languages = _prompt_locale_choice(conv_languages)
                if isinstance(selected_languages, _MenuBack):
                    continue
                return _menu_result(selected_languages, default_checks, html_to_md=task == 7, md_to_html=task == 8)

            selected_languages = _prompt_locale_choice(languages)
            if isinstance(selected_languages, _MenuBack):
                continue
            checks = _prompt_checks(default_checks, allow_back=True)
            if isinstance(checks, _MenuBack):
                continue
            action = _prompt_build_or_check_action()
            if action == 0:
                continue
            return _menu_result(selected_languages, checks, check_only=action == 1)
    except (EOFError, KeyboardInterrupt):
        return None


def _print_errors(errors: list[str]) -> int:
    for error in errors:
        print(f"[ERROR] {error}")
    return 1 if errors else 0


def _resolve_nvda_locale_support(
    nvda_locale_dirs: list[Path] | None,
    checks: set[str],
) -> tuple[set[str] | None, list[Path]]:
    locale_dirs = nvda_locale_dirs or list(DEFAULT_NVDA_LOCALE_DIRS)
    supported_languages, found_locale_dirs = _supported_nvda_languages_from_dirs(locale_dirs)
    if CHECK_LANGUAGE in checks and supported_languages is None:
        print("[WARN] NVDA locale folder was not found; language-code support check is skipped.")
    return supported_languages, found_locale_dirs


def _print_msgmerge_discovery(configured_msgmerge: Path | None, *, resolved_path: Path | None = None) -> Path | None:
    msgmerge_path = resolved_path if resolved_path is not None else _find_msgmerge(configured_msgmerge)
    if msgmerge_path:
        print(f"msgmerge: {msgmerge_path}")
    else:
        print("[INFO] msgmerge was not found; using internal PO merger.")
    print("")
    return msgmerge_path


def _run_extract_template(write_template: Callable[[], Path], label: str) -> int:
    try:
        template_path = write_template()
        print(f"Updated {label}: {_relative_to_addon(template_path)}")
        return 0
    except (RuntimeError, ValueError, OSError) as exc:
        return _print_errors([str(exc)])


def _run_update_po_batch(
    targets: list[Any],
    *,
    template_path: Path,
    template_label: str,
    configured_msgmerge: Path | None,
    resolved_msgmerge: Path | None,
    update_target: Callable[[Any, Path | None], tuple[int, int, int]],
    po_path_for: Callable[[Any], Path],
    preserved_label: str,
    added_label: str,
) -> int:
    print(f"Updated {template_label}: {_relative_to_addon(template_path)}")
    msgmerge_path = _print_msgmerge_discovery(configured_msgmerge, resolved_path=resolved_msgmerge)
    all_errors: list[str] = []
    for target in targets:
        try:
            preserved, added, removed = update_target(target, msgmerge_path)
        except (OSError, RuntimeError, ValueError) as exc:
            all_errors.append(str(exc))
            continue
        po_path = po_path_for(target)
        print(f"Updated {_relative_to_addon(po_path)}")
        print(f"  Preserved current {preserved_label}: {preserved}")
        print(f"  Added untranslated {added_label}: {added}")
        print(f"  Removed obsolete entries: {removed}")
    return _print_errors(all_errors)


def _run_doc_conversion(selected_languages: list[str] | None, *, to_markdown: bool) -> int:
    target_languages, selection_errors = _doc_target_languages(selected_languages, allow_create=False, include_en=True)
    if selection_errors:
        return _print_errors(selection_errors)
    all_errors: list[str] = []
    converted_count = 0
    for lang in target_languages:
        doc_dir = DOC_DIR / lang
        html_file = doc_dir / "readme.html"
        md_file = doc_dir / "readme.md"
        src_file, dst_file = (html_file, md_file) if to_markdown else (md_file, html_file)
        if not src_file.is_file():
            if selected_languages is not None:
                kind = "HTML" if to_markdown else "Markdown"
                all_errors.append(f"{lang}: documentation {kind} not found: {_relative_to_addon(src_file)}")
            continue
        success, msg = (
            _convert_html_file_to_md(html_file, md_file)
            if to_markdown
            else _convert_md_file_to_html(md_file, html_file, lang)
        )
        if success:
            print(f"Converted {_relative_to_addon(src_file)} -> {_relative_to_addon(dst_file)}")
            converted_count += 1
        else:
            all_errors.append(msg)
    if selected_languages is None and converted_count == 0 and not all_errors:
        src_kind = "HTML" if to_markdown else "Markdown"
        dst_kind = "Markdown" if to_markdown else "HTML"
        print(f"[INFO] No documentation {src_kind} files found to convert to {dst_kind}.")
    return _print_errors(all_errors)


def main() -> int:
    parser = argparse.ArgumentParser(description="Update, build, and check Google TTS For NVDA translations.")
    parser.add_argument("--menu", action="store_true", help="Show an interactive numbered menu.")
    parser.add_argument(
        "--check",
        "--check-ui",
        dest="check",
        action="store_true",
        help="Only check UI translations and packaging; do not write generated files.",
    )
    parser.add_argument(
        "--extract-template",
        "--extract-ui-template",
        dest="extract_template",
        action="store_true",
        help="Generate locale\\nvda.pot with the current English UI strings and exit.",
    )
    parser.add_argument(
        "--update-po",
        "--update-ui-po",
        dest="update_po",
        action="store_true",
        help="Regenerate locale\\nvda.pot and merge it into selected or all locale UI PO files.",
    )
    parser.add_argument(
        "--build-ui",
        "--build",
        dest="build_ui",
        action="store_true",
        help="Build UI translations (nvda.mo, manifest.ini) for selected or all languages.",
    )
    parser.add_argument(
        "--check-docs",
        "--check-doc",
        dest="check_docs",
        action="store_true",
        help="Only check documentation translations; do not write generated files.",
    )
    parser.add_argument(
        "--extract-doc-template",
        "--extract-docs-template",
        dest="extract_doc_template",
        action="store_true",
        help="Generate doc\\readme.pot with the current English documentation strings and exit.",
    )
    parser.add_argument(
        "--update-doc-po",
        "--update-docs-po",
        dest="update_doc_po",
        action="store_true",
        help="Regenerate doc\\readme.pot and merge it into selected or all locale documentation PO files.",
    )
    parser.add_argument(
        "--build-docs",
        "--build-doc",
        dest="build_docs",
        action="store_true",
        help="Build doc\\<lang>\\readme.html from readme.po for selected or all languages.",
    )
    parser.add_argument(
        "--html-to-md",
        "--html2md",
        "--doc-to-md",
        dest="html_to_md",
        action="store_true",
        help="Convert documentation readme.html to readme.md for selected or all languages.",
    )
    parser.add_argument(
        "--md-to-html",
        "--md2html",
        "--doc-from-md",
        dest="md_to_html",
        action="store_true",
        help="Convert documentation readme.md to readme.html for selected or all languages.",
    )
    parser.add_argument(
        "--msgmerge",
        type=Path,
        help="Path to msgmerge for --update-po and --update-doc-po. Defaults to PATH or standard Windows gettext installation paths.",
    )
    parser.add_argument(
        "--msgfmt",
        type=Path,
        help="Path to msgfmt for PO syntax checking and MO compilation. Defaults to PATH or standard Windows gettext installation paths.",
    )
    parser.add_argument(
        "-l",
        "--language",
        action="append",
        help="Only update, build, or check this language code. Can be used more than once.",
    )
    parser.add_argument(
        "--all-languages",
        action="store_true",
        help="Update, build, or check every add-on locale without opening the interactive menu.",
    )
    parser.add_argument(
        "--nvda-locale-dir",
        type=Path,
        action="append",
        help=(
            "NVDA locale folder used to validate supported language codes. "
            "Can be used more than once. Defaults to Program Files and Program Files (x86)."
        ),
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Compatibility alias; UI strings are already checked by default.",
    )
    parser.add_argument(
        "--checks",
        action="append",
        help=(
            "Comma-separated checks to run: all, language, manifest, docs, ui, placeholders, sort, obsolete, fuzzy. "
            "Defaults to UI checks (all except docs) for UI commands, or documentation checks for doc commands."
        ),
    )
    args = parser.parse_args()
    if args.language and args.all_languages:
        parser.error("--language and --all-languages cannot be used together.")
    msgfmt_path = _find_msgfmt(args.msgfmt) if args.msgfmt is not None else None
    if args.msgfmt is not None and msgfmt_path is None:
        parser.error(f"--msgfmt path does not exist or is not a valid file: {args.msgfmt}")

    resolved_msgmerge = _find_msgmerge(args.msgmerge) if args.msgmerge is not None else None
    if args.msgmerge is not None and resolved_msgmerge is None:
        parser.error(f"--msgmerge path does not exist or is not a valid file: {args.msgmerge}")

    selected_languages = None if args.all_languages else args.language
    check_only = args.check
    extract_template = args.extract_template
    update_po = args.update_po
    build_ui = args.build_ui
    build_docs = args.build_docs
    extract_doc_template = args.extract_doc_template
    update_doc_po = args.update_doc_po
    check_docs = args.check_docs
    html_to_md = args.html_to_md
    md_to_html = args.md_to_html
    action_flags = [
        ("--check", check_only),
        ("--extract-template", extract_template),
        ("--update-po", update_po),
        ("--build-ui", build_ui),
        ("--check-docs", check_docs),
        ("--extract-doc-template", extract_doc_template),
        ("--update-doc-po", update_doc_po),
        ("--build-docs", build_docs),
        ("--html-to-md", html_to_md),
        ("--md-to-html", md_to_html),
    ]
    chosen_actions = [flag for flag, enabled in action_flags if enabled]
    using_menu = args.menu or len(sys.argv) == 1
    if args.menu:
        if chosen_actions:
            parser.error(f"--menu cannot be combined with {chosen_actions[0]}.")
        if args.language:
            parser.error("--menu cannot be combined with --language.")
        if args.all_languages:
            parser.error("--menu cannot be combined with --all-languages.")
    if using_menu:
        try:
            checks = _parse_checks(args.checks, args.strict)
        except ValueError as exc:
            parser.error(str(exc))
        build_ui = False
        menu_options = _interactive_options(checks)
        if menu_options is None:
            return 0
        (
            selected_languages,
            checks,
            check_only,
            extract_template,
            update_po,
            build_docs,
            extract_doc_template,
            update_doc_po,
            check_docs,
            html_to_md,
            md_to_html,
        ) = menu_options
        if not check_only and not any(
            (
                extract_template,
                update_po,
                build_docs,
                extract_doc_template,
                update_doc_po,
                check_docs,
                html_to_md,
                md_to_html,
            )
        ):
            build_ui = True
    else:
        if len(chosen_actions) > 1:
            parser.error(f"{chosen_actions[0]} cannot be combined with {chosen_actions[1]}.")
        is_doc_check_mode = check_docs or build_docs
        try:
            checks = _parse_checks(
                args.checks,
                args.strict,
                default_checks=DEFAULT_DOC_CHECKS if is_doc_check_mode else DEFAULT_UI_CHECKS,
                valid_checks=DEFAULT_DOC_CHECKS if is_doc_check_mode else None,
            )
        except ValueError as exc:
            parser.error(str(exc))

    if args.msgmerge is not None and not update_po and not update_doc_po:
        parser.error("--msgmerge can only be used with --update-po or --update-doc-po.")

    msgfmt_kwargs: dict[str, Path] = (
        {"msgfmt_path": msgfmt_path} if args.msgfmt is not None and msgfmt_path is not None else {}
    )

    if check_docs or build_docs:
        doc_check_only = bool(check_docs)
        target_languages, selection_errors = _doc_target_languages(
            selected_languages, allow_create=False, include_en=True
        )
        if not doc_check_only and selection_errors:
            return _print_errors(selection_errors)
        if not DOC_EN_PATH.is_file():
            return _print_errors([f"English source document missing: {_relative_to_addon(DOC_EN_PATH)}"])
        supported_languages, found_locale_dirs = _resolve_nvda_locale_support(args.nvda_locale_dir, checks)
        if not doc_check_only:
            try:
                pot_path = _write_doc_pot()
                print(f"Updated documentation string template: {_relative_to_addon(pot_path)}")
            except (RuntimeError, ValueError, OSError) as exc:
                return _print_errors([str(exc)])
        _print_doc_run_summary(target_languages, checks, check_only=doc_check_only, found_locale_dirs=found_locale_dirs)
        all_errors = list(selection_errors) if doc_check_only else []
        for lang in target_languages:
            doc_dir = DOC_DIR / lang
            html_path = doc_dir / "readme.html"
            errors = _check_doc_language(
                lang,
                supported_languages=supported_languages,
                checks=checks,
                check_only=doc_check_only,
                **msgfmt_kwargs,
            )
            if errors:
                all_errors.extend(errors)
                continue
            if lang == "en":
                print(f"Checked {_relative_to_addon(doc_dir)}")
                print("  Passed: English source document")
                continue
            if doc_check_only:
                print(f"Checked {_relative_to_addon(doc_dir)}")
                print(f"  Passed: {_describe_doc_checks(checks)}")
                continue
            try:
                built, msg = _build_doc_for_language(lang)
            except (OSError, RuntimeError, ValueError) as exc:
                all_errors.append(f"{lang}: failed to build documentation: {exc}")
                continue
            if built:
                print(f"Updated {_relative_to_addon(doc_dir)}")
                print(f"  Passed: {_describe_doc_checks(checks)}")
                print("  Generated: readme.html")
            elif (
                html_path.is_file() and not (doc_dir / "readme.po").is_file() and not (doc_dir / "readme.md").is_file()
            ):
                print(f"Checked {_relative_to_addon(doc_dir)}")
                print(f"  Passed: {_describe_doc_checks(checks)}")
            else:
                all_errors.append(msg)
        return _print_errors(all_errors)

    if extract_doc_template:
        return _run_extract_template(_write_doc_pot, "documentation string template")

    if update_doc_po:
        if not using_menu and not args.all_languages and selected_languages is None:
            parser.error("--update-doc-po requires --language or --all-languages.")
        target_languages, selection_errors = _doc_target_languages(
            selected_languages, allow_create=True, include_en=False, create_dirs=False
        )
        if selection_errors:
            return _print_errors(selection_errors)
        try:
            pot_path = _write_doc_pot()
        except (RuntimeError, ValueError, OSError) as exc:
            return _print_errors([str(exc)])
        return _run_update_po_batch(
            target_languages,
            template_path=pot_path,
            template_label="documentation string template",
            configured_msgmerge=args.msgmerge,
            resolved_msgmerge=resolved_msgmerge,
            update_target=_update_doc_po_from_template,
            po_path_for=lambda lang: DOC_DIR / lang / "readme.po",
            preserved_label="translations",
            added_label="doc strings",
        )

    if html_to_md or md_to_html:
        if not using_menu and not args.all_languages and selected_languages is None:
            flag_name = "--html-to-md" if html_to_md else "--md-to-html"
            parser.error(f"{flag_name} requires --language or --all-languages.")
        return _run_doc_conversion(selected_languages, to_markdown=bool(html_to_md))

    if extract_template:
        return _run_extract_template(lambda: _write_pot(_translatable_source_messages()), "source string template")

    if update_po:
        if not using_menu and not args.all_languages and selected_languages is None:
            parser.error("--update-po requires --language or --all-languages.")
        language_dirs, selection_errors = _language_dirs(selected_languages, allow_create=True, create_dirs=False)
        if selection_errors:
            return _print_errors(selection_errors)
        try:
            required_messages = _translatable_source_messages()
            template_path = _write_pot(required_messages)
        except (ValueError, OSError) as exc:
            return _print_errors([str(exc)])
        return _run_update_po_batch(
            language_dirs,
            template_path=template_path,
            template_label="source string template",
            configured_msgmerge=args.msgmerge,
            resolved_msgmerge=resolved_msgmerge,
            update_target=lambda language_dir, msgmerge: _update_po_from_template(
                language_dir, msgmerge, required_messages
            ),
            po_path_for=lambda language_dir: language_dir / "LC_MESSAGES" / "nvda.po",
            preserved_label="source strings",
            added_label="source strings",
        )

    language_dirs, selection_errors = _language_dirs(selected_languages)
    if not check_only and selection_errors:
        return _print_errors(selection_errors)
    supported_languages, found_locale_dirs = _resolve_nvda_locale_support(args.nvda_locale_dir, checks)
    try:
        source_messages = (
            _translatable_source_messages()
            if CHECK_UI in checks or CHECK_OBSOLETE in checks or not check_only
            else None
        )
    except (ValueError, OSError) as exc:
        return _print_errors([str(exc)])
    all_errors = list(selection_errors)
    if not check_only:
        try:
            template_path = _write_pot(
                source_messages if source_messages is not None else _translatable_source_messages()
            )
            print(f"Updated source string template: {_relative_to_addon(template_path)}")
        except (ValueError, OSError) as exc:
            return _print_errors([str(exc)])
    _print_run_summary(language_dirs, checks, check_only, found_locale_dirs)
    compile_msgfmt_path = msgfmt_path if msgfmt_path is not None else (None if check_only else _find_msgfmt())
    for language_dir in language_dirs:
        file_errors = _check_language_files(
            language_dir,
            supported_languages,
            checks,
            check_only,
            **msgfmt_kwargs,
        )
        if file_errors:
            all_errors.extend(file_errors)
            continue
        po_path = language_dir / "LC_MESSAGES" / "nvda.po"
        try:
            check_catalog, compiled_catalog, parsed_fuzzy_msgids = _parse_po_details(po_path)
            fuzzy_msgids = parsed_fuzzy_msgids if CHECK_FUZZY in checks else None
        except Exception as exc:
            all_errors.append(f"{language_dir.name}: could not parse {_relative_to_addon(po_path)}: {exc}")
            continue
        errors = _check_catalog(
            language_dir,
            check_catalog,
            checks,
            source_messages,
            fuzzy_msgids,
            compiled_catalog=compiled_catalog,
            po_path=po_path,
        )
        if CHECK_PLACEHOLDERS in checks:
            errors.extend(_check_po_extra_interpolations(po_path, language_dir.name, check_catalog))
        if errors:
            all_errors.extend(errors)
            continue
        if not check_only:
            try:
                _compile_mo_file(
                    po_path,
                    language_dir / "LC_MESSAGES" / "nvda.mo",
                    compiled_catalog,
                    msgfmt_path=compile_msgfmt_path,
                )
                _write_translated_manifest(language_dir, compiled_catalog)
                generated_items = ["LC_MESSAGES/nvda.mo", "manifest.ini"]
                print(f"Updated {_relative_to_addon(language_dir)}")
                print(f"  Passed: {_describe_checks(checks)}")
                print(f"  Generated: {', '.join(generated_items)}")
            except (OSError, ValueError) as exc:
                all_errors.append(f"{language_dir.name}: failed to write generated files: {exc}")
        else:
            print(f"Checked {_relative_to_addon(language_dir)}")
            print(f"  Passed: {_describe_checks(checks)}")
    return _print_errors(all_errors)


if __name__ == "__main__":
    raise SystemExit(main())
