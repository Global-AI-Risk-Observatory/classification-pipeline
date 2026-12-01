"""Stage 1: filing (Markdown from the data provider, or HTML / inline XBRL) -> one document record + ordered text blocks.

A document is identified by the hash of its normalised text, not of its bytes:
the same filing downloaded twice differs in raw bytes (e.g. Cloudflare rewrites
e-mail addresses with a per-request token) but must be processed only once.
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Iterator

import lxml.html

_WS = re.compile(r"[\s ﻿​]+")
_HIDDEN = re.compile(r"display\s*:\s*none", re.I)
# "Item 1A. Risk Factors" as a title-only block: the item number, then nothing
# or a delimiter and the title. "Item 7 of this report ..." and "Item 405 of
# Regulation S-K ..." are running sentences, not headings.
_ITEM = re.compile(r"^Item\s+(\d{1,2}[A-C]?(?:\(T\))?)\s*(?:[.:|–—-]\s*(.*))?$", re.I)
# A table-of-contents row matches _ITEM too, but ends in a page-number cell.
_TOC_PAGE = re.compile(r"\| \d+$")
# Page furniture: a block that is only a page number ("12", "F-7", "Page 12",
# "iv") or the "Table of Contents" link printed on every page.
_FURNITURE = re.compile(r"^(?:(?:Page\s+)?(?:[A-Z]-)?(?:\d{1,4}|[ivx]{1,5})|Table of Contents)$", re.I)
# A file embedded in the filing as text (an image, a font, an attached PDF): base64, i.e. long
# runs of letters and digits without a space. Such a block is no prose; a glossary term found in
# it ("AI", "ML", "bot") is a coincidence of the encoding.
_B64_RUN = re.compile(r"[A-Za-z0-9+/=]{60,}")
_B64_LONG = 1000
# Block kinds that are kept in the block list, so the text hash is stable, but are not text:
# retrieve never searches them and never puts them in a passage.
NOT_TEXT = ("furniture", "embedded")
# An embedded file is megabytes of encoding; the block keeps its place and its size, not its content.
_EMBEDDED_NOTE = "[embedded file: {} characters]"
_NOT_B64 = re.compile(r"[^A-Za-z0-9+/]")
_PDF_START = "JVBERi"  # "%PDF-" in base64
_PDF_MAX_PAGES = 500

# A filing the provider renders as a list of its HTML or XML elements instead of as paragraphs:
# one line per element, "- **span** (class="...", style="..."): word", nested by indentation,
# often one word per line. `_element_lines` puts the words back into lines of text.
_ELEMENT = re.compile(r"^(\s*)- \*\*([A-Za-z][\w:.-]*)\*\*(?: \((.*?)\))?(?:: (.*))?$")
# An element whose attributes run over several lines (a title with a line break in it):
# its opening line, and the line that closes the attributes.
_ELEMENT_OPEN = re.compile(r"^(\s*)- \*\*([A-Za-z][\w:.-]*)\*\* \(")
_ATTRS_CLOSE = re.compile(r"\"\)(?:: (.*))?$")
_ELEMENT_SHARE = 0.5  # of the non-empty lines; below it the filing is read as ordinary Markdown
_INLINE = {"span", "a", "b", "i", "u", "em", "strong", "font", "sup", "sub", "small", "nobr", "mark", "abbr", "label"}
# Elements without prose, with everything nested in them: styles, scripts, page metadata, images.
_NO_PROSE = {"style", "script", "noscript", "meta", "head", "title", "link", "base", "img", "svg", "path"}
# A line of a wrapped paragraph is at least this long; a shorter one is a heading, a table cell or a paragraph's last line.
_WRAPPED_MIN = 40
_PARAGRAPH_MAX = 3000
_SENTENCE_END = re.compile(r"[.!?:;…][\"')\]»”’]*$")
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_TEXT_TAGS = _HEADINGS | {"p", "li"}
_BLOCK_TAGS = _TEXT_TAGS | {"div", "table", "tr", "ul", "ol"}
_EMPHASIS = ("b", "strong", "i", "em")
_MAX_HEADING_CHARS = 300

# Markdown as the data provider renders a filing: one paragraph per line, blank
# lines between them, tables as pipe tables, headings as fully bold paragraphs.
_MD_RULE = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?$")
_MD_HASH = re.compile(r"^#{1,6}\s+")
_MD_BULLET = re.compile(r"^(?:[•·▪◦‣-]|\d{1,3}[.)])\s+")
_MD_BOLD = re.compile(r"^(\*\*\*?|__)(?=\S).+(?<=\S)\1$")
_MD_MARKS = re.compile(r"\*{1,3}|_{2,3}")
# Cover-page lines of an SEC annual report; a Markdown filing carries no XBRL facts.
_MD_FORM = re.compile(r"^FORM\s+(\d{1,2}-[A-Z]{1,2}(?:/A)?)$", re.I)
_MD_PERIOD = re.compile(r"^For the fiscal year ended\s+([A-Za-z]+)\s+(\d{1,2})\s*,\s*(\d{4})\b", re.I)
_MD_COVER_BLOCKS = 60

# Inline XBRL "document and entity information" facts -> document fields.
_DEI = {
    "company": "dei:EntityRegistrantName",
    "cik": "dei:EntityCentralIndexKey",
    "form": "dei:DocumentType",
    "period_end": "dei:DocumentPeriodEndDate",
    "fiscal_year": "dei:DocumentFiscalYearFocus",
    "ticker": "dei:TradingSymbol",
    "exchange": "dei:SecurityExchangeName",
    "filer_category": "dei:EntityFilerCategory",
}


def _norm(text: str) -> str:
    return _WS.sub(" ", text).strip()


def is_embedded(text: str) -> bool:
    """True for a block that is an embedded file: one base64 run of `_B64_LONG` characters, or mostly base64 runs."""
    runs = [len(m) for m in _B64_RUN.findall(text)]
    return bool(runs) and (max(runs) >= _B64_LONG or sum(runs) > len(text) / 2)


def _element_lines(text: str) -> list[str] | None:
    """The text lines of a filing rendered as an element list, or None for ordinary Markdown.

    The text of an inline element (`_INLINE`) and a text line under an element continue the
    line being collected; any other element starts a new one. Attributes are dropped.
    """
    lines = [line for line in text.splitlines() if line.strip()]
    parsed = [_ELEMENT.match(line) if line.lstrip().startswith("- **") else None for line in lines]
    if not lines or sum(1 for m in parsed if m) < _ELEMENT_SHARE * len(lines):
        return None
    out: list[str] = []
    words: list[str] = []
    skip = None  # indentation of the `_NO_PROSE` element being skipped
    in_attrs = False  # inside attributes that run over several lines

    def flush() -> None:
        line = _norm(" ".join(words))
        words.clear()
        if line:
            out.append(line)

    for line, m in zip(lines, parsed):
        if in_attrs:
            close = _ATTRS_CLOSE.search(line)
            if close:
                in_attrs = False
                if close.group(1):
                    words.append(close.group(1))
            continue
        indent = len(m.group(1)) if m else len(line) - len(line.lstrip())
        if skip is not None and indent > skip:
            continue
        skip = None
        if m is None:
            opening = _ELEMENT_OPEN.match(line)
            if opening is None:
                words.append(line.strip())
                continue
            tag, attrs, piece, in_attrs = opening.group(2).lower(), "", None, True
        else:
            tag, attrs, piece = m.group(2).lower(), m.group(3) or "", m.group(4)
        if tag in _NO_PROSE:
            skip = indent
            continue
        if tag not in _INLINE:
            flush()
        if piece:
            words.append(piece)
    flush()
    return out


def _join_wrapped(lines: list[str]) -> list[str]:
    """Join the lines of a wrapped paragraph: a full-width line that does not end a sentence continues in the next."""
    out: list[str] = []
    last = 0  # length of the line added last
    for line in lines:
        if (
            out and last >= _WRAPPED_MIN and len(out[-1]) < _PARAGRAPH_MAX
            and not _SENTENCE_END.search(out[-1]) and not _MD_BULLET.match(line)
            and not is_embedded(line) and not is_embedded(out[-1])
        ):
            hyphenated = out[-1].endswith("-") and out[-1][-2:-1].isalpha() and line[:1].islower()
            out[-1] = out[-1][:-1] + line if hyphenated else out[-1] + " " + line
        else:
            out.append(line)
        last = len(line)
    return out


def _pdf_paragraphs(block: str) -> list[str]:
    """The paragraphs of a PDF attached to the filing as base64; [] if it is no PDF, has no text or cannot be read."""
    start = block.find(_PDF_START)
    if start < 0 or start > 2000:
        return []
    try:
        from pypdf import PdfReader
    except ImportError:  # the `pdf` extra is not installed: the attachment stays an embedded file
        return []
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    data = _NOT_B64.sub("", block[start:])
    data = data[: len(data) - 1] if len(data) % 4 == 1 else data + "=" * (-len(data) % 4)
    lines: list[str] = []
    try:
        for page in PdfReader(io.BytesIO(base64.b64decode(data))).pages[:_PDF_MAX_PAGES]:
            try:
                lines += [_norm(line) for line in (page.extract_text() or "").splitlines()]
            except Exception:
                continue  # one unreadable page does not cost the others
    except Exception:
        return []
    return [p for p in _join_wrapped([line for line in lines if line]) if not is_embedded(p)]


def _metadata(root) -> dict:
    meta = {}
    for field, name in _DEI.items():
        hits = root.xpath("//*[@name=$n]", n=name)
        meta[field] = _norm(hits[0].text_content()) if hits else None
    if meta["period_end"]:
        for fmt in ("%B %d, %Y", "%Y-%m-%d"):
            try:
                meta["period_end"] = datetime.strptime(meta["period_end"], fmt).date().isoformat()
                break
            except ValueError:
                pass
    if meta["fiscal_year"] and meta["fiscal_year"].isdigit():
        meta["fiscal_year"] = int(meta["fiscal_year"])
    return meta


def _strip_invisible(root) -> None:
    drop = [
        el
        for el in root.iter()
        if isinstance(el.tag, str)
        and (el.tag in ("script", "style", "ix:header") or _HIDDEN.search(el.get("style") or ""))
    ]
    for el in drop:
        if el.getparent() is not None:
            el.drop_tree()
    for br in root.iter("br"):
        br.tail = " " + (br.tail or "")


def _is_emphasis_only(el, text: str) -> bool:
    """True for a short paragraph that is entirely bold/italic (a sub-heading)."""
    if len(text) > _MAX_HEADING_CHARS:
        return False
    emphasised = _norm(" ".join(e.text_content() for e in el.iter(*_EMPHASIS)))
    return bool(emphasised) and len(emphasised) >= len(text.replace(" ", "")) * 0.95


def _own_text(el) -> str:
    """Text of `el` without its block-level descendants."""
    parts = [el.text or ""]
    for child in el:
        if isinstance(child.tag, str):
            parts.append(" " if child.tag in _BLOCK_TAGS else _own_text(child))
        parts.append(child.tail or "")
    return "".join(parts)


def _raw_blocks(body) -> Iterator[tuple[str, str, int | None]]:
    """Yield (kind, text, level) in document order. kind: heading | text | row | furniture.

    `level` is 1-6 for an <h1>-<h6> heading and None for every other block.
    """
    for el in body.iter():
        tag = el.tag
        if not isinstance(tag, str):
            continue
        if tag == "tr":
            if next(el.iterdescendants("table"), None) is not None:
                continue  # layout wrapper: its inner rows and paragraphs are emitted
            cells = [_norm(c.text_content()) for c in el if c.tag in ("td", "th")]
            text, kind = " | ".join(c for c in cells if c), "row"
        elif tag in _TEXT_TAGS or tag == "div":
            row = next(el.iterancestors("tr"), None)
            if row is not None and next(row.iterdescendants("table"), None) is None:
                continue  # already covered by its table row
            nested = tag in ("div", "li") and any(
                isinstance(d.tag, str) and d.tag in _BLOCK_TAGS for d in el.iterdescendants()
            )
            if nested and tag == "div":
                continue  # container; children are emitted
            if nested:  # list item: its children are emitted, only its own text is left
                text, kind = _norm(_own_text(el)), "text"
            else:
                text = _norm(el.text_content())
                kind = "heading" if tag in _HEADINGS or _is_emphasis_only(el, text) else "text"
        else:
            continue
        level = int(tag[1]) if tag in _HEADINGS else None
        if _FURNITURE.match(text):
            kind = "furniture"  # kept so the text hash is stable; retrieve skips it
        if text:
            yield kind, text, level if kind == "heading" else None


# --- Chinese filings -------------------------------------------------------------------------
# A filing written in Chinese (`is_unspaced`) comes from a PDF: the provider's Markdown keeps the
# line breaks of the page as spaces inside a paragraph and as <br> inside a table cell, prints the
# running header and the page number of every page as a paragraph, and breaks a paragraph in two
# where the page or the column ends. The rules below apply to such a filing only.
_HAN = "㐀-鿿"
_HAN_CHAR = re.compile(f"[{_HAN}]")
_HAN_SHARE = 0.2  # of the characters that are not spaces; below it the filing is read as before
_WIDE = _HAN + "　-〿＀-￯"  # Chinese characters, Chinese and full-width punctuation
_WIDE_GAP = re.compile(rf"(?<=[{_WIDE}])[ \t]+(?=[{_WIDE}])")
_BR = re.compile(r"\s*<br\s*/?>\s*", re.I)
# A page number ("52 / 208", "第 5 页", "- 12 -") or the note the converter leaves for a picture.
_HAN_FURNITURE = re.compile(
    r"^(?:\d{1,4}\s*/\s*\d{1,4}|第\s*\d{1,4}\s*页(?:\s*共\s*\d{1,4}\s*页)?|[-–—]\s*\d{1,4}\s*[-–—]"
    r"|==>\s*picture.*intentionally omitted\s*<==)$"
)
# The running header of a page names the report ("某某股份有限公司 2025 年年度报告全文", with or
# without the page number). It is furniture only if the same line stands on many pages.
_REPORT_NAME = re.compile(r"年度报告|年度報告|年报|年報|Annual Report", re.I)
_HEADER_MAX_CHARS = 80
_HEADER_MIN_PAGES = 5
_DIGITS = re.compile(r"\d+")
# A numbered heading: "第三节 管理层讨论与分析", "（一）公司发展战略", "三、经营情况", "(4) 收入", "2、…".
_HAN_NUMBERED = re.compile(
    r"^(?:第\s*[一二三四五六七八九十百零〇\d]+\s*[节章部分条項项]"
    r"|[（(]\s*[一二三四五六七八九十\d]{1,3}\s*[）)]"
    r"|[一二三四五六七八九十]{1,3}\s*[、.．]"
    r"|\d{1,2}\s*[、．]"
    r"|[①②③④⑤⑥⑦⑧⑨⑩])"
)
_HAN_HEADING_MAX = 40
# A Chinese sentence, clause list or quotation ends here; a paragraph that ends otherwise goes on.
_HAN_END = re.compile(r"[。！？；：…!?;:.][”’」』）)》】\"']*$")
_HAN_SPLIT_MIN = 25  # a paragraph broken by the page is at least this long; a shorter line is a label
_HAN_OPEN = "，、"  # a comma at the end of a line: the sentence goes on
_HAN_CONTINUES = "，。、；：）》」』”’"  # a line that starts with one of these continues a sentence


def is_unspaced(text: str) -> bool:
    """True for a filing written mainly in Chinese, a script without spaces between words."""
    letters = sum(1 for ch in text if not ch.isspace())
    return bool(letters) and len(_HAN_CHAR.findall(text)) >= _HAN_SHARE * letters


def _unbreak(text: str) -> str:
    """Take the page's line breaks out of Chinese text: <br> and the spaces between Chinese characters."""
    text = _BR.sub(lambda m: "" if _between_wide(text, m.start(), m.end()) else " ", text)
    return _WIDE_GAP.sub("", text)


def _between_wide(text: str, start: int, end: int) -> bool:
    return bool(start and end < len(text) and re.match(f"[{_WIDE}]", text[start - 1]) and re.match(f"[{_WIDE}]", text[end]))


def _header_key(line: str) -> str:
    return _DIGITS.sub("#", _WS.sub("", line))


def _running_headers(lines: list[str]) -> set[str]:
    """The lines that name the report and stand on at least `_HEADER_MIN_PAGES` pages, page numbers aside."""
    counts: dict[str, int] = {}
    for line in lines:
        line = _MD_MARKS.sub("", line).strip()
        if line and len(line) <= _HEADER_MAX_CHARS and not line.startswith("|") and _REPORT_NAME.search(line):
            key = _header_key(line)
            counts[key] = counts.get(key, 0) + 1
    return {key for key, n in counts.items() if n >= _HEADER_MIN_PAGES}


def _is_numbered_heading(text: str) -> bool:
    return len(text) <= _HAN_HEADING_MAX and text[-1] not in "。；，、,;" and bool(_HAN_NUMBERED.match(text))


def _goes_on(first: str, second: str) -> bool:
    """True if `second` continues the paragraph `first`, which the page or the column broke in two."""
    return (
        _HAN_SPLIT_MIN <= len(first) < _PARAGRAPH_MAX
        and (bool(_HAN_CHAR.match(first[-1])) or first[-1] in _HAN_OPEN)
        and not _HAN_END.search(first)
        and (bool(_HAN_CHAR.match(second[0])) or second[0] in _HAN_CONTINUES)
        and not _HAN_NUMBERED.match(second)
    )


def _join_split(raw: Iterator[tuple[str, str, int | None]]) -> Iterator[tuple[str, str, int | None]]:
    """Put the two halves of a paragraph of a Chinese filing back together.

    A text block that does not end a sentence continues in the next text block (`_goes_on`). Page
    furniture between the two halves (the page number, the running header) is moved behind the
    joined paragraph; a heading, a table row or an embedded file between them ends the paragraph.
    """
    open_text: str | None = None
    held: list[tuple[str, str, int | None]] = []  # furniture met while the paragraph was open
    for kind, text, level in raw:
        if open_text is not None:
            if kind == "furniture":
                held.append((kind, text, level))
                continue
            if kind == "text" and _goes_on(open_text, text):
                open_text += text
                continue
            yield "text", open_text, None
            yield from held
            open_text, held = None, []
        if kind == "text":
            open_text = text
        else:
            yield kind, text, level
    if open_text is not None:
        yield "text", open_text, None
        yield from held


def _md_blocks(text: str) -> Iterator[tuple[str, str, int | None]]:
    """Yield (kind, text, level) per paragraph or table row of a Markdown filing, in document order.

    `level` is the number of `#` of a Markdown heading and None for every other block,
    a bold sub-heading included. A filing rendered as an element list is first put back
    into lines of text (`_element_lines`, `_join_wrapped`). An embedded file becomes an
    "embedded" block; an attached PDF is followed by its paragraphs. A filing in Chinese
    (`is_unspaced`) is read without the line breaks of its pages, and its split paragraphs
    are joined (`_join_split`).
    """
    han = is_unspaced(text)
    stream = _md_stream(text, han)
    return _join_split(stream) if han else stream


def _md_stream(text: str, han: bool) -> Iterator[tuple[str, str, int | None]]:
    """The blocks of `_md_blocks` before split paragraphs are joined; `han`: the filing is in Chinese."""
    elements = _element_lines(text)
    lines = text.splitlines() if elements is None else _join_wrapped(elements)
    headers = _running_headers(lines) if han else set()
    for line in lines:
        line = line.strip()
        if not line or _MD_RULE.match(line):
            continue  # blank line, or the rule under a table's header row
        if han:
            line = _unbreak(line)
        level = None
        if line.startswith("|"):
            cells = [_norm(_MD_MARKS.sub("", c)) for c in line.strip("|").split("|")]
            text_, kind = " | ".join(c for c in cells if c), "row"
        elif _MD_HASH.match(line):
            text_, kind = _norm(_MD_MARKS.sub("", _MD_HASH.sub("", line))), "heading"
            level = len(line) - len(line.lstrip("#"))
        else:
            body = _MD_BULLET.sub("", line)
            text_ = _norm(_MD_MARKS.sub("", body))
            # A short paragraph that is bold from end to end is a sub-heading.
            kind = "heading" if body == line and _MD_BOLD.match(line) and len(text_) <= _MAX_HEADING_CHARS else "text"
        if han and text_:
            text_ = _WIDE_GAP.sub("", text_)
            if kind == "text" and _is_numbered_heading(text_):
                kind = "heading"  # a sub-heading like a bold one: it has no level
        if _FURNITURE.match(text_) or (han and (_HAN_FURNITURE.match(text_) or (kind != "row" and _header_key(text_) in headers))):
            kind = "furniture"
        elif is_embedded(text_):
            # The file keeps its place as a note; an attached PDF is read and its paragraphs follow.
            yield "embedded", _EMBEDDED_NOTE.format(len(text_)), None
            for paragraph in _pdf_paragraphs(text_):
                yield "text", paragraph, None
            continue
        if text_:
            yield kind, text_, level if kind == "heading" else None


def _md_metadata(blocks: list[dict]) -> dict:
    """Form, fiscal period, ticker and exchange from the cover page; everything else comes from the manifest."""
    meta = dict.fromkeys(_DEI)
    for b in blocks[:_MD_COVER_BLOCKS]:
        form, period = _MD_FORM.match(b["text"]), _MD_PERIOD.match(b["text"])
        if form and not meta["form"]:
            meta["form"] = form.group(1).upper()
        if period and not meta["period_end"]:
            try:
                day = datetime.strptime(" ".join(period.groups()), "%B %d %Y").date()
            except ValueError:
                continue
            # The fiscal year is taken to be the year the period ends in.
            meta["period_end"], meta["fiscal_year"] = day.isoformat(), day.year
    # "Title of each class | Trading Symbol(s) | Name of each exchange ...": the first security listed.
    rows = [b["text"].split(" | ") for b in blocks[:_MD_COVER_BLOCKS] if b["kind"] == "row"]
    for header, first in zip(rows, rows[1:]):
        symbol = [i for i, c in enumerate(header) if "trading symbol" in c.lower()]
        exchange = [i for i, c in enumerate(header) if "exchange" in c.lower()]
        if symbol and exchange and len(first) == len(header):
            if first[symbol[0]].lower() not in ("none", "n/a"):
                meta["ticker"], meta["exchange"] = first[symbol[0]], first[exchange[0]]
            break
    return meta


def cover_metadata(text: str) -> dict:
    """What the cover page of a Markdown filing states: form, fiscal period, ticker, exchange (None where absent)."""
    return _md_metadata(_assemble(_md_blocks(text))[0])


SECTION_MODES = ("items", "items_or_headings")
# A chapter level must open at least this many headings, so that a title heading printed once
# at the top of a report does not become the only section of the whole report.
_MIN_CHAPTERS = 3
_MAX_SECTION_CHARS = 120


def chapter_level(levels: list[int]) -> int | None:
    """The heading level that divides a filing into chapters: the shallowest one used at least `_MIN_CHAPTERS` times."""
    counts = {lv: levels.count(lv) for lv in set(levels)}
    return min((lv for lv, n in counts.items() if n >= _MIN_CHAPTERS), default=None)


def _chapters(blocks: list[dict], levels: list[int | None]) -> dict:
    """Make each chapter heading (see `chapter_level`) open a section; for a filing without SEC Items."""
    level = chapter_level([lv for lv in levels if lv is not None])
    sections: dict[str, dict] = {}
    section = None
    for b, lv in zip(blocks, levels):
        if level is not None and lv == level:
            section = b["text"][:_MAX_SECTION_CHARS]
            sections.setdefault(section, {"title": None, "n_words": 0})
        b["section"] = section
        if section:
            sections[section]["n_words"] += len(b["text"].split())
    return sections


def _assemble(raw: Iterator[tuple[str, str, int | None]], sections_mode: str = "items") -> tuple[list[dict], dict]:
    """Number the blocks and attach the section and the nearest heading to each.

    The section is the SEC Item a block stands under. In `sections_mode` "items_or_headings",
    a filing without any SEC Item is divided by its chapter headings instead (`_chapters`).
    """
    if sections_mode not in SECTION_MODES:
        raise ValueError(f"sections_mode must be one of {SECTION_MODES}, not {sections_mode!r}")
    blocks, sections, levels = [], {}, []
    section = heading = None
    for kind, text, level in raw:
        if kind not in NOT_TEXT and is_embedded(text):
            kind, text = "embedded", _EMBEDDED_NOTE.format(len(text))  # kept like furniture; retrieve skips it
        item = _ITEM.match(text) if len(text) <= _MAX_HEADING_CHARS else None
        if item and kind == "row" and _TOC_PAGE.search(text):
            item = None  # contents entry; the real heading further down opens the section
        if item:
            section = f"Item {item.group(1).upper()}"
            title = (item.group(2) or "").strip(" |.") or None
            sections[section] = {"title": title, "n_words": 0}
            heading, kind = None, "heading"
        elif kind == "heading":
            heading = text
        if section:
            sections[section]["n_words"] += len(text.split())
        blocks.append(
            {"i": len(blocks), "kind": kind, "section": section, "heading": heading, "text": text}
        )
        levels.append(level if kind == "heading" else None)
    if sections_mode == "items_or_headings" and not sections:
        sections = _chapters(blocks, levels)
    return blocks, sections


def _document(path: Path, meta: dict, blocks: list[dict], sections: dict, body_words: int) -> dict:
    full_text = "\n".join(b["text"] for b in blocks)
    n_words = len(full_text.replace(" | ", " ").split())  # cell separators are not words
    return {
        "doc_id": hashlib.sha256(full_text.encode("utf-8")).hexdigest()[:16],
        "source_files": [Path(path).name],
        **meta,
        "n_blocks": len(blocks),
        "n_words": n_words,
        # Share of the visible body text that ended up in blocks; a low value
        # means the block walker missed markup this filer uses.
        "text_coverage": round(n_words / body_words, 3) if body_words else 0.0,
        "sections": sections,
    }


def parse_markdown(path: Path, sections_mode: str = "items") -> tuple[dict, list[dict]]:
    """Parse one Markdown filing into (document record, blocks); `sections_mode` as in `_assemble`."""
    text = Path(path).read_text(encoding="utf-8")
    blocks, sections = _assemble(_md_blocks(text), sections_mode)
    body_words = len(_MD_MARKS.sub("", "\n".join(l for l in text.splitlines() if not _MD_RULE.match(l.strip()))).replace("|", " ").split())
    return _document(path, _md_metadata(blocks), blocks, sections, body_words), blocks


def parse(path: Path, sections_mode: str = "items") -> tuple[dict, list[dict]]:
    """Parse one filing into (document record, blocks). `.md` is read as Markdown, anything else as HTML.

    `sections_mode` is the filing's region's `sections` (see airo.regions); the default is the US behavior.
    """
    if Path(path).suffix.lower() == ".md":
        return parse_markdown(path, sections_mode)
    root = lxml.html.fromstring(Path(path).read_bytes())
    meta = _metadata(root)
    _strip_invisible(root)
    body = root.find(".//body")
    if body is None:
        body = root

    blocks, sections = _assemble(_raw_blocks(body), sections_mode)
    # text_content() glues "<td>a</td><td>b</td>" into one word; blocks and cells end a word.
    for el in body.iter(*_BLOCK_TAGS, "td", "th"):
        el.text, el.tail = " " + (el.text or ""), " " + (el.tail or "")
    body_words = len(_norm(body.text_content()).split())
    return _document(path, meta, blocks, sections, body_words), blocks


def ingest(paths: list[Path]) -> tuple[list[dict], dict[str, list[dict]]]:
    """Parse many filings, collapsing files with identical text into one document."""
    docs: dict[str, dict] = {}
    blocks: dict[str, list[dict]] = {}
    for path in sorted(paths):
        doc, doc_blocks = parse(path)
        if doc["doc_id"] in docs:
            docs[doc["doc_id"]]["source_files"].append(Path(path).name)
        else:
            docs[doc["doc_id"]] = doc
            blocks[doc["doc_id"]] = doc_blocks
    return list(docs.values()), blocks
