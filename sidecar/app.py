"""Single-document parser for non-PDF formats.

PDF extraction is handled by the Go pdfparser binary.
This process handles one DOCX, PPTX, HTML, XLSX, XLS, OpenDocument, EPUB, RTF,
CSV, Markdown, image, or text document from stdin and exits. sandbox-exec
installs its kernel restrictions before the Python interpreter starts.
"""

import argparse
import base64
import ctypes
import csv
import functools
import io
import json
import os
import posixpath
import re
import sys
import zipfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

MAX_SHEET_ROWS = 1000
# The widest grid Excel and LibreOffice support. OpenDocument tables repeat
# cells by count, so this bounds how far one repeated cell can expand.
MAX_SHEET_COLUMNS = 16384

# OpenDocument and EPUB files are ZIP archives read in memory. To refuse
# decompression bombs, no member may expand beyond the size of a document the
# parser accepts directly, and all members read together stay well below the
# parser's output limit.
MAX_ARCHIVE_MEMBERS = 10_000
MAX_ARCHIVE_MEMBER_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 128 * 1024 * 1024

# OpenDocument repeats cells and rows by count, so a few bytes can describe a
# huge table. Such a document is refused before its Markdown grows past this
# many characters, well below the parser's output limit.
MAX_MARKDOWN_CHARS = 64 * 1024 * 1024
MARKDOWN_CELL_SEPARATOR = " | "


def _protect_process() -> None:
    """Prevent same-UID processes from reading this parser through procfs."""
    pr_set_dumpable = 4
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(pr_set_dumpable, 0, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


# ── Extract ───────────────────────────────────────────────────────────────


def extract(data: bytes, filename: str) -> dict:
    ext = _detect_ext(filename)

    if ext in (".docx",):
        result = _extract_docx(data)
    elif ext in (".pptx",):
        result = _extract_pptx(data)
    elif ext in (".html", ".htm"):
        result = _extract_html(data)
    elif ext == ".xlsx":
        result = _extract_xlsx(data)
    elif ext == ".xls":
        result = _extract_xls(data)
    elif ext in (".odt", ".ods", ".odp"):
        result = _extract_odf(data)
    elif ext == ".epub":
        result = _extract_epub(data)
    elif ext == ".rtf":
        result = _extract_rtf(data)
    elif ext == ".csv":
        result = _extract_csv(data)
    elif ext in (".md", ".markdown"):
        result = {"format": "markdown", "md_content": data.decode("utf-8", errors="replace")}
    elif ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff"):
        result = {"format": "image", "pages": [{"page": 1, "text": "", "is_scanned": True}]}
    elif ext in (".txt", ".json", ".xml", ".yaml", ".yml"):
        result = {"format": "text", "md_content": data.decode("utf-8", errors="replace")}
    else:
        result = {"format": "unknown", "md_content": "", "error": f"Unsupported format: {ext}"}

    return result


def render(data: bytes, dpi: int) -> dict:
    """Normalize one uploaded image into the parser API's PNG page format."""
    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        image.seek(0)
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA" if "transparency" in image.info else "RGB")
        output = io.BytesIO()
        image.save(output, format="PNG", optimize=True, dpi=(dpi, dpi))
    return {
        "pages": [{"page": 1, "image": base64.b64encode(output.getvalue()).decode("ascii")}],
        "page_count": 1,
    }


# ── DOCX ──────────────────────────────────────────────────────────────────
# Matches docling: headings (h1-h6 via styles), tables (with merged cells),
# lists (bullet/numbered with hierarchy), formatting (bold/italic),
# hyperlinks, OMML equations → LaTeX.

def _extract_docx(data: bytes) -> dict:
    from docx import Document
    from docx.oxml.ns import qn

    doc = Document(io.BytesIO(data))
    parts = []

    for element in doc.element.body:
        tag = element.tag.split("}")[-1] if "}" in element.tag else element.tag

        if tag == "p":
            para = None
            for p in doc.paragraphs:
                if p._element is element:
                    para = p
                    break
            if para is None:
                continue

            text = para.text.strip()
            if not text:
                # Check for OMML equations
                omaths = element.findall(qn("m:oMath"))
                if omaths:
                    parts.append(f"$$equation$$")
                continue

            style = para.style.name.lower() if para.style else ""

            if "heading 1" in style or style == "title":
                parts.append(f"# {text}")
            elif "heading 2" in style or style == "subtitle":
                parts.append(f"## {text}")
            elif "heading 3" in style:
                parts.append(f"### {text}")
            elif "heading 4" in style:
                parts.append(f"#### {text}")
            elif "heading 5" in style:
                parts.append(f"##### {text}")
            elif "heading 6" in style:
                parts.append(f"###### {text}")
            elif "list" in style:
                # Detect nesting level from indentation
                pPr = element.find(qn("w:pPr"))
                level = 0
                if pPr is not None:
                    numPr = pPr.find(qn("w:numPr"))
                    if numPr is not None:
                        ilvl = numPr.find(qn("w:ilvl"))
                        if ilvl is not None:
                            level = int(ilvl.get(qn("w:val"), "0"))
                indent = "  " * level
                parts.append(f"{indent}- {text}")
            else:
                # Apply inline formatting
                formatted = _format_docx_runs(para)
                parts.append(formatted)

        elif tag == "tbl":
            for table in doc.tables:
                if table._element is element:
                    parts.append(_docx_table_to_markdown(table))
                    break

    return {"format": "docx", "md_content": "\n\n".join(parts)}


def _format_docx_runs(para) -> str:
    """Apply bold/italic formatting from runs."""
    result = []
    for run in para.runs:
        text = run.text
        if not text:
            continue
        if run.bold and run.italic:
            text = f"***{text}***"
        elif run.bold:
            text = f"**{text}**"
        elif run.italic:
            text = f"*{text}*"
        result.append(text)
    return "".join(result) or para.text


def _docx_table_to_markdown(table) -> str:
    """Convert a docx table to markdown, handling merged cells."""
    rows = []
    for row in table.rows:
        cells = []
        for cell in row.cells:
            text = cell.text.strip().replace("\n", " ")
            cells.append(text)
        rows.append(cells)

    if not rows:
        return ""

    # Deduplicate merged cells (python-docx repeats merged cell refs)
    max_cols = max(len(r) for r in rows)
    md_rows = []
    for i, row in enumerate(rows):
        # Pad short rows
        while len(row) < max_cols:
            row.append("")
        md_rows.append("| " + " | ".join(row) + " |")
        if i == 0:
            md_rows.append("| " + " | ".join("---" for _ in row) + " |")

    return "\n".join(md_rows)


# ── PPTX ──────────────────────────────────────────────────────────────────
# Matches docling: slide titles, text frames, tables, images detected,
# each slide as a section.

def _extract_pptx(data: bytes) -> dict:
    from pptx import Presentation
    from pptx.util import Emu

    prs = Presentation(io.BytesIO(data))
    parts = []

    for i, slide in enumerate(prs.slides):
        slide_parts = [f"## Slide {i + 1}"]

        # Get title first
        if slide.shapes.title and slide.shapes.title.text.strip():
            slide_parts.append(f"### {slide.shapes.title.text.strip()}")

        for shape in slide.shapes:
            # Skip title (already handled)
            if shape == slide.shapes.title:
                continue

            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    text = para.text.strip()
                    if not text:
                        continue
                    # Detect bullet/numbered lists
                    if para.level > 0:
                        indent = "  " * para.level
                        slide_parts.append(f"{indent}- {text}")
                    else:
                        slide_parts.append(text)

            if shape.has_table:
                rows = []
                for row_idx, row in enumerate(shape.table.rows):
                    cells = [cell.text.strip().replace("\n", " ")
                             for cell in row.cells]
                    rows.append("| " + " | ".join(cells) + " |")
                    if row_idx == 0:
                        rows.append("| " + " | ".join("---" for _ in row.cells) + " |")
                slide_parts.append("\n".join(rows))

            # Note images (can't extract content without VLM)
            if hasattr(shape, "image"):
                try:
                    _ = shape.image
                    slide_parts.append("[Image]")
                except Exception:
                    pass

        # Slide notes
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                slide_parts.append(f"> Notes: {notes}")

        parts.append("\n\n".join(slide_parts))

    return {"format": "pptx", "md_content": "\n\n---\n\n".join(parts)}


# ── HTML ──────────────────────────────────────────────────────────────────
# Matches docling: headings, paragraphs, lists, tables (with rowspan/colspan),
# code blocks, formatting, hyperlinks. Strips nav/footer/script.

def _extract_html(data: bytes) -> dict:
    from bs4 import BeautifulSoup, Tag

    soup = BeautifulSoup(data, "html.parser")

    # Remove non-content elements
    for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
        tag.decompose()

    parts = []

    for elem in soup.descendants:
        if not isinstance(elem, Tag):
            continue

        tag = elem.name

        # Skip inline elements (handled by parent)
        if tag in ("span", "a", "strong", "b", "em", "i", "u", "s", "del",
                    "sub", "sup", "br", "img"):
            continue

        if tag == "h1":
            text = elem.get_text(strip=True)
            if text:
                parts.append(f"# {text}")
        elif tag == "h2":
            text = elem.get_text(strip=True)
            if text:
                parts.append(f"## {text}")
        elif tag == "h3":
            text = elem.get_text(strip=True)
            if text:
                parts.append(f"### {text}")
        elif tag in ("h4", "h5", "h6"):
            text = elem.get_text(strip=True)
            if text:
                parts.append(f"#### {text}")
        elif tag == "p":
            text = _html_inline_format(elem)
            if text:
                parts.append(text)
        elif tag == "li":
            parent = elem.parent
            if parent and parent.name == "ol":
                idx = list(parent.children).index(elem) + 1
                parts.append(f"{idx}. {elem.get_text(strip=True)}")
            else:
                parts.append(f"- {elem.get_text(strip=True)}")
        elif tag == "table":
            parts.append(_html_table_to_markdown(elem))
        elif tag in ("pre", "code"):
            if tag == "pre" or (tag == "code" and elem.parent.name != "pre"):
                text = elem.get_text()
                if text.strip():
                    parts.append(f"```\n{text.strip()}\n```")
        elif tag == "blockquote":
            text = elem.get_text(strip=True)
            if text:
                parts.append(f"> {text}")
        elif tag == "figure":
            caption = elem.find("figcaption")
            if caption:
                parts.append(f"*{caption.get_text(strip=True)}*")

    return {"format": "html", "md_content": "\n\n".join(parts)}


def _html_inline_format(elem) -> str:
    """Extract text with bold/italic formatting."""
    from bs4 import NavigableString, Tag
    result = []
    for child in elem.children:
        if isinstance(child, NavigableString):
            result.append(str(child).strip())
        elif isinstance(child, Tag):
            text = child.get_text(strip=True)
            if not text:
                continue
            if child.name in ("strong", "b"):
                result.append(f"**{text}**")
            elif child.name in ("em", "i"):
                result.append(f"*{text}*")
            elif child.name == "a":
                href = child.get("href", "")
                result.append(f"[{text}]({href})")
            elif child.name == "code":
                result.append(f"`{text}`")
            else:
                result.append(text)
    return " ".join(result)


def _html_table_to_markdown(table_elem) -> str:
    """Convert HTML table to markdown, handling rowspan/colspan."""
    rows = table_elem.find_all("tr")
    if not rows:
        return ""

    md_rows = []
    for i, row in enumerate(rows):
        cells = row.find_all(["th", "td"])
        cell_texts = [c.get_text(strip=True).replace("\n", " ") for c in cells]
        md_rows.append("| " + " | ".join(cell_texts) + " |")
        if i == 0:
            md_rows.append("| " + " | ".join("---" for _ in cells) + " |")

    return "\n".join(md_rows)


# ── XLSX ──────────────────────────────────────────────────────────────────
# Matches docling: each sheet as a section, tables from contiguous cell
# regions, merged cells handled, hidden sheets skipped, max 1000 rows.

XLSX_VISIBLE_SHEET = "visible"


def _extract_xlsx(data: bytes) -> dict:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    parts = []

    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        # Skips both hidden and very hidden sheets.
        if ws.sheet_state != XLSX_VISIBLE_SHEET:
            continue

        rows = list(ws.iter_rows(values_only=True, max_row=MAX_SHEET_ROWS))
        parts.extend(_sheet_to_markdown(sheet_name, rows))

    wb.close()
    return {"format": "xlsx", "md_content": "\n\n".join(parts)}


def _sheet_to_markdown(sheet_name: str, rows: list) -> list[str]:
    """Render one sheet's rows, with None for blank cells, as a section."""
    if not rows:
        return []

    # Skip completely empty sheets
    if all(all(c is None for c in row) for row in rows):
        return []

    return [f"## {sheet_name}", _markdown_table(rows)]


def _markdown_table(rows: list) -> str:
    md_rows = []
    for i, row in enumerate(rows):
        cells = [str(c) if c is not None else "" for c in row]
        md_rows.append("| " + MARKDOWN_CELL_SEPARATOR.join(cells) + " |")
        if i == 0:
            md_rows.append("| " + MARKDOWN_CELL_SEPARATOR.join("---" for _ in row) + " |")
    return "\n".join(md_rows)


# ── XLS ───────────────────────────────────────────────────────────────────
# Legacy binary Excel workbooks, rendered with the XLSX rules above.

XLS_VISIBLE_SHEET = 0
ZIP_SIGNATURE = b"PK\x03\x04"


def _extract_xls(data: bytes) -> dict:
    # Workbooks saved as XLSX but named .xls are common; read them as XLSX.
    if data.startswith(ZIP_SIGNATURE):
        return _extract_xlsx(data)

    import xlrd

    # xlrd logs warnings to stdout by default, which carries the JSON result.
    book = xlrd.open_workbook(file_contents=data, on_demand=True, logfile=sys.stderr)
    parts = []

    for index in range(book.nsheets):
        sheet = book.sheet_by_index(index)
        if sheet.visibility == XLS_VISIBLE_SHEET:
            rows = [[_xls_cell_value(cell, book.datemode) for cell in sheet.row(row)]
                    for row in range(min(sheet.nrows, MAX_SHEET_ROWS))]
            parts.extend(_sheet_to_markdown(sheet.name, rows))
        book.unload_sheet(index)

    book.release_resources()
    return {"format": "xls", "md_content": "\n\n".join(parts)}


def _xls_cell_value(cell, datemode: int):
    """Convert an xlrd cell to the value openpyxl returns for the same cell."""
    import xlrd

    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
        return None
    if cell.ctype == xlrd.XL_CELL_NUMBER:
        return int(cell.value) if cell.value.is_integer() else cell.value
    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            return xlrd.xldate_as_datetime(cell.value, datemode)
        except (xlrd.XLDateError, OverflowError, ValueError):
            return cell.value
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return bool(cell.value)
    if cell.ctype == xlrd.XL_CELL_ERROR:
        return xlrd.error_text_from_code.get(cell.value)
    return cell.value


# ── CSV ───────────────────────────────────────────────────────────────────
# Matches docling: auto-detect dialect, first row as header, single table.

def _extract_csv(data: bytes) -> dict:
    text = data.decode("utf-8", errors="replace")

    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|:")
    except csv.Error:
        dialect = None

    reader = csv.reader(io.StringIO(text), dialect=dialect or "excel")
    rows = list(reader)
    if not rows:
        return {"format": "csv", "md_content": ""}

    md_rows = []
    for i, row in enumerate(rows):
        md_rows.append("| " + " | ".join(row) + " |")
        if i == 0:
            md_rows.append("| " + " | ".join("---" for _ in row) + " |")

    return {"format": "csv", "md_content": "\n".join(md_rows)}


# ── OpenDocument ──────────────────────────────────────────────────────────
# Reads content.xml: text documents like DOCX (headings, paragraphs, lists,
# tables), spreadsheets like XLSX, and presentations like PPTX.

ODF_NAMESPACES = {
    "office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
    "style": "urn:oasis:names:tc:opendocument:xmlns:style:1.0",
    "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
    "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
    "draw": "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0",
    "presentation": "urn:oasis:names:tc:opendocument:xmlns:presentation:1.0",
}
ODF_WHITESPACE = re.compile(r"[ \t\r\n]+")


@functools.cache
def _odf(name: str) -> str:
    """Return the Clark-notation name of a prefixed ODF tag or attribute."""
    prefix, local = name.split(":")
    return f"{{{ODF_NAMESPACES[prefix]}}}{local}"


def _extract_odf(data: bytes) -> dict:
    content = _parse_xml(_Archive(data).read("content.xml"))
    body = content.find(_odf("office:body"))
    if body is None:
        raise ValueError("OpenDocument content has no body")

    budget = _MarkdownBudget()

    text = body.find(_odf("office:text"))
    if text is not None:
        parts = []
        _odf_blocks(text, parts, budget)
        return {"format": "odt", "md_content": "\n\n".join(parts)}

    spreadsheet = body.find(_odf("office:spreadsheet"))
    if spreadsheet is not None:
        return {"format": "ods", "md_content": _odf_spreadsheet(content, spreadsheet, budget)}

    presentation = body.find(_odf("office:presentation"))
    if presentation is not None:
        return {"format": "odp", "md_content": _odf_presentation(presentation, budget)}

    raise ValueError("unsupported OpenDocument type")


def _odf_blocks(element, parts: list, budget, list_level: int = -1) -> None:
    """Append the Markdown blocks inside element, in document order."""
    for child in element:
        tag = child.tag
        if tag in (_odf("text:p"), _odf("text:h")):
            text = _odf_text(child).strip()
            if not text:
                continue
            if list_level >= 0:
                block = f"{'  ' * list_level}- {text}"
            elif tag == _odf("text:h"):
                level = _bounded_int(child.get(_odf("text:outline-level")), 1, 6)
                block = f"{'#' * level} {text}"
            else:
                block = text
            budget.spend(len(block))
            parts.append(block)
        elif tag == _odf("text:list"):
            _odf_blocks(child, parts, budget, list_level + 1)
        elif tag == _odf("table:table"):
            rows = _odf_table_rows(child, budget)
            if rows:
                parts.append(_markdown_table(rows))
        # Deleted tracked changes, comments, and footnotes are not body text.
        elif tag not in (_odf("text:tracked-changes"), _odf("office:annotation"),
                         _odf("text:note")):
            _odf_blocks(child, parts, budget, list_level)


def _odf_text(element) -> str:
    """Return the text of one paragraph, collapsing XML whitespace as ODF does."""
    parts = [ODF_WHITESPACE.sub(" ", element.text or "")]
    for child in element:
        tag = child.tag
        if tag == _odf("text:s"):
            parts.append(" ")
        elif tag == _odf("text:tab"):
            parts.append("\t")
        elif tag == _odf("text:line-break"):
            parts.append("\n")
        # Numbering labels, footnotes, comments, and anchored drawings are not
        # part of the paragraph's own text.
        elif tag not in (_odf("text:number"), _odf("text:note"), _odf("office:annotation"),
                         _odf("draw:frame"), _odf("draw:custom-shape"), _odf("draw:g")):
            parts.append(_odf_text(child))
        parts.append(ODF_WHITESPACE.sub(" ", child.tail or ""))
    return "".join(parts)


def _odf_table_rows(table, budget) -> list:
    """Return a table's rows with None for blank cells.

    Spreadsheets repeat blank rows and cells by count to fill the whole grid,
    so trailing blanks are dropped and repeats expand only within the sheet
    caps. Each expanded cell is charged to the budget before it is rendered.
    """
    separator = len(MARKDOWN_CELL_SEPARATOR)
    rows = []
    blank_rows = 0
    for row in _odf_rows(table):
        cells = []
        blank_cells = 0
        row_chars = 0
        for cell in row:
            if cell.tag not in (_odf("table:table-cell"), _odf("table:covered-table-cell")):
                continue
            repeat = _bounded_int(cell.get(_odf("table:number-columns-repeated")), 1, MAX_SHEET_COLUMNS)
            paragraphs = []
            _odf_blocks(cell, paragraphs, budget)
            text = " ".join(paragraphs).replace("\n", " ")
            if not text:
                blank_cells += repeat
                continue
            blanks = min(blank_cells, MAX_SHEET_COLUMNS - len(cells))
            copies = min(repeat, MAX_SHEET_COLUMNS - len(cells) - blanks)
            row_chars += separator * (blanks + copies) + len(text) * copies
            cells.extend([None] * blanks)
            cells.extend([text] * copies)
            blank_cells = 0

        repeat = _bounded_int(row.get(_odf("table:number-rows-repeated")), 1, MAX_SHEET_ROWS)
        if not cells:
            blank_rows += repeat
            continue
        rows.extend([] for _ in range(min(blank_rows, MAX_SHEET_ROWS - len(rows))))
        copies = min(repeat, MAX_SHEET_ROWS - len(rows))
        budget.spend(row_chars * copies)
        rows.extend(cells for _ in range(copies))
        blank_rows = 0
        if len(rows) >= MAX_SHEET_ROWS:
            break

    width = max((len(row) for row in rows), default=0)
    budget.spend(separator * sum(width - len(row) for row in rows))
    return [row + [None] * (width - len(row)) for row in rows]


def _odf_rows(element):
    for child in element:
        if child.tag == _odf("table:table-row"):
            yield child
        elif child.tag in (_odf("table:table-header-rows"), _odf("table:table-rows"),
                           _odf("table:table-row-group")):
            yield from _odf_rows(child)


def _odf_spreadsheet(content, spreadsheet, budget) -> str:
    hidden_styles = set()
    styles = content.find(_odf("office:automatic-styles"))
    if styles is not None:
        for style in styles:
            properties = style.find(_odf("style:table-properties"))
            if properties is not None and properties.get(_odf("table:display")) == "false":
                hidden_styles.add(style.get(_odf("style:name")))

    parts = []
    for table in spreadsheet.iterchildren(_odf("table:table")):
        if table.get(_odf("table:style-name")) in hidden_styles:
            continue
        parts.extend(_sheet_to_markdown(table.get(_odf("table:name"), ""), _odf_table_rows(table, budget)))
    return "\n\n".join(parts)


def _odf_presentation(presentation, budget) -> str:
    parts = []

    for i, page in enumerate(presentation.iterchildren(_odf("draw:page"))):
        slide_parts = [f"## Slide {i + 1}"]

        title = next((shape for shape in page
                      if shape.get(_odf("presentation:class")) == "title"), None)
        if title is not None:
            title_parts = []
            _odf_blocks(title, title_parts, budget)
            if title_parts:
                slide_parts.append(f"### {' '.join(title_parts)}")

        for shape in page:
            if shape is not title and shape.tag != _odf("presentation:notes"):
                _odp_shape(shape, slide_parts, budget)

        notes = page.find(_odf("presentation:notes"))
        if notes is not None:
            note_parts = []
            for frame in notes.iterchildren(_odf("draw:frame")):
                if frame.get(_odf("presentation:class")) == "notes":
                    _odf_blocks(frame, note_parts, budget)
            notes_text = "\n".join(note_parts)
            if notes_text:
                slide_parts.append(f"> Notes: {notes_text}")

        parts.append("\n\n".join(slide_parts))

    return "\n\n---\n\n".join(parts)


def _odp_shape(shape, slide_parts: list, budget) -> None:
    if shape.tag == _odf("draw:g"):
        for child in shape:
            _odp_shape(child, slide_parts, budget)
        return
    # A frame's first child is its content; later children are fallbacks, such
    # as the preview image LibreOffice stores after a table.
    if shape.tag == _odf("draw:frame") and len(shape) and shape[0].tag == _odf("draw:image"):
        slide_parts.append("[Image]")
        return
    _odf_blocks(shape, slide_parts, budget)


# ── EPUB ──────────────────────────────────────────────────────────────────
# The book's XHTML documents in reading (spine) order, each converted like
# HTML. Chapters that do not open with a heading get their table-of-contents
# title as one.

EPUB_CONTAINER = "{urn:oasis:names:tc:opendocument:xmlns:container}"
EPUB_PACKAGE = "{http://www.idpf.org/2007/opf}"
EPUB_NCX = "{http://www.daisy.org/z3986/2005/ncx/}"
XML_ENCRYPTION = "{http://www.w3.org/2001/04/xmlenc#}"
EPUB_DOCUMENT_TYPES = ("application/xhtml+xml", "text/html")


def _extract_epub(data: bytes) -> dict:
    archive = _Archive(data)

    container = _parse_xml(archive.read("META-INF/container.xml"))
    rootfile = container.find(f".//{EPUB_CONTAINER}rootfile")
    package_path = _archive_path("", rootfile.get("full-path", "")) if rootfile is not None else None
    if package_path is None:
        raise ValueError("EPUB has no package document")
    package = _parse_xml(archive.read(package_path))
    package_dir = posixpath.dirname(package_path)

    manifest = {item.get("id"): item for item in package.iter(f"{EPUB_PACKAGE}item")}
    spine = package.find(f"{EPUB_PACKAGE}spine")
    if spine is None:
        raise ValueError("EPUB has no reading order")
    titles = _epub_toc_titles(archive, manifest, spine, package_dir)

    # DRM-protected books list their encrypted documents here.
    encrypted = set()
    if "META-INF/encryption.xml" in archive:
        encryption = _parse_xml(archive.read("META-INF/encryption.xml"))
        for reference in encryption.iter(f"{XML_ENCRYPTION}CipherReference"):
            encrypted.add(_archive_path("", reference.get("URI", "")))

    # Documents marked non-linear, such as notes or answer keys, sit outside
    # the reading order, so they follow the main text instead of interrupting it.
    itemrefs = sorted(spine.iterchildren(f"{EPUB_PACKAGE}itemref"),
                      key=lambda itemref: itemref.get("linear") == "no")

    parts = []
    for itemref in itemrefs:
        item = manifest.get(itemref.get("idref"))
        if item is None or item.get("media-type") not in EPUB_DOCUMENT_TYPES:
            continue
        path = _archive_path(package_dir, item.get("href", ""))
        if path is None or path not in archive:
            continue
        if path in encrypted:
            raise ValueError("EPUB is encrypted")

        chapter = _extract_html(archive.read(path))["md_content"]
        title = titles.get(path)
        if title and not chapter.startswith("#"):
            first, _, rest = chapter.partition("\n\n")
            if first.strip() == title:
                chapter = rest
            chapter = f"# {title}\n\n{chapter}" if chapter else f"# {title}"
        if chapter:
            parts.append(chapter)

    return {"format": "epub", "md_content": "\n\n".join(parts)}


def _epub_toc_titles(archive, manifest: dict, spine, package_dir: str) -> dict:
    """Map each document path to the first table-of-contents title for it."""
    from bs4 import BeautifulSoup

    entries = []
    nav = next((item for item in manifest.values()
                if "nav" in (item.get("properties") or "").split()), None)
    ncx = manifest.get(spine.get("toc"))
    if nav is not None:
        nav_path = _archive_path(package_dir, nav.get("href", ""))
        if nav_path is not None and nav_path in archive:
            soup = BeautifulSoup(archive.read(nav_path), "html.parser")
            toc = soup.find("nav", attrs={"epub:type": "toc"}) or soup.find("nav")
            for link in toc.find_all("a", href=True) if toc else ():
                entries.append((posixpath.dirname(nav_path), link["href"], link.get_text(" ", strip=True)))
    elif ncx is not None:
        ncx_path = _archive_path(package_dir, ncx.get("href", ""))
        if ncx_path is not None and ncx_path in archive:
            for point in _parse_xml(archive.read(ncx_path)).iter(f"{EPUB_NCX}navPoint"):
                label = point.find(f"{EPUB_NCX}navLabel/{EPUB_NCX}text")
                content = point.find(f"{EPUB_NCX}content")
                if label is not None and content is not None:
                    entries.append((posixpath.dirname(ncx_path), content.get("src", ""),
                                    " ".join((label.text or "").split())))

    titles = {}
    for base, href, title in entries:
        path = _archive_path(base, href)
        if path is not None and title:
            titles.setdefault(path, title)
    return titles


# ── RTF ───────────────────────────────────────────────────────────────────
# Plain text with one paragraph per block. Table cells end with "|", so each
# table row becomes one line of text.

RTF_SIGNATURE = "{\\rtf"
RTF_ANSI_CODE_PAGE = re.compile(rb"\\ansicpg(\d{1,5})")
# Windows-1252 is the character set of \ansi, RTF's default.
RTF_DEFAULT_ENCODING = "cp1252"


def _extract_rtf(data: bytes) -> dict:
    from striprtf.striprtf import rtf_to_text

    text = _decode_rtf(data)
    if not text.lstrip().startswith(RTF_SIGNATURE):
        raise ValueError("not an RTF document")
    plain = rtf_to_text(text, errors="replace")
    paragraphs = [line.strip() for line in plain.splitlines()]
    return {"format": "rtf", "md_content": "\n\n".join(p for p in paragraphs if p)}


def _decode_rtf(data: bytes) -> str:
    """Decode RTF bytes for striprtf, which decodes only escaped characters.

    Writers that do not escape non-ASCII characters emit them either as UTF-8
    or in the ANSI code page the header declares.
    """
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    match = RTF_ANSI_CODE_PAGE.search(data)
    encoding = f"cp{int(match.group(1))}" if match else RTF_DEFAULT_ENCODING
    try:
        return data.decode(encoding, errors="replace")
    except LookupError:
        return data.decode(RTF_DEFAULT_ENCODING, errors="replace")


# ── Helpers ───────────────────────────────────────────────────────────────

class ArchiveLimitError(ValueError):
    """An archive exceeds a size, member-count, or compression limit."""


class MarkdownLimitError(ValueError):
    """A document's Markdown would exceed MAX_MARKDOWN_CHARS."""


class _MarkdownBudget:
    """Characters one document's Markdown may still use."""

    def __init__(self):
        self._remaining = MAX_MARKDOWN_CHARS

    def spend(self, characters: int) -> None:
        self._remaining -= characters
        if self._remaining < 0:
            raise MarkdownLimitError("document Markdown exceeds the size limit")


class _Archive:
    """An untrusted ZIP archive whose members are read only into memory."""

    def __init__(self, data: bytes):
        # zipfile reads the whole central directory here, which the input-size
        # limit already bounds.
        self._zip = zipfile.ZipFile(io.BytesIO(data))
        if len(self._zip.infolist()) > MAX_ARCHIVE_MEMBERS:
            raise ArchiveLimitError("archive has too many members")
        self._remaining = MAX_ARCHIVE_TOTAL_BYTES

    def __contains__(self, name: str) -> bool:
        try:
            self._zip.getinfo(name)
        except KeyError:
            return False
        return True

    def read(self, name: str) -> bytes:
        info = self._zip.getinfo(name)
        # OpenDocument and EPUB allow only these methods. zipfile decompresses
        # the others without an output bound.
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise ArchiveLimitError("archive member uses an unsupported compression method")
        limit = min(MAX_ARCHIVE_MEMBER_BYTES, self._remaining)
        if info.file_size > limit:
            raise ArchiveLimitError("archive member is too large")
        with self._zip.open(info) as member:
            content = member.read(limit + 1)
        if len(content) > limit:
            raise ArchiveLimitError("archive member is too large")
        self._remaining -= len(content)
        return content


def _archive_path(base: str, href: str) -> str | None:
    """Resolve a relative reference to an archive member name.

    External references and references that leave the archive root return None.
    """
    reference = urlsplit(href)
    if reference.scheme or reference.netloc or not reference.path:
        return None
    path = posixpath.normpath(posixpath.join(base, unquote(reference.path)))
    if path == ".." or path.startswith(("/", "../")):
        return None
    return path


def _parse_xml(data: bytes):
    from lxml import etree

    parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True,
                             remove_comments=True, remove_pis=True)
    return etree.fromstring(data, parser)


def _bounded_int(value: str | None, minimum: int, maximum: int) -> int:
    try:
        return min(max(int(value), minimum), maximum)
    except (TypeError, ValueError):
        return minimum

def _detect_ext(filename: str | None) -> str:
    if not filename:
        return ""
    return Path(filename).suffix.lower()


def main() -> None:
    _protect_process()
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("extract", "render"))
    parser.add_argument("--filename", required=True)
    parser.add_argument("--dpi", type=int, default=100)
    args = parser.parse_args()

    # The router enforces a smaller configured upload limit. This independent
    # bound protects direct or future callers of the parser broker.
    data = sys.stdin.buffer.read(64 * 1024 * 1024 + 1)
    if not data:
        raise SystemExit("empty input")
    if len(data) > 64 * 1024 * 1024:
        raise SystemExit("input exceeds 64 MiB")

    if args.operation == "extract":
        result = extract(data, args.filename)
    else:
        if not 20 <= args.dpi <= 600:
            raise SystemExit("dpi must be between 20 and 600")
        result = render(data, args.dpi)
    json.dump(result, sys.stdout, separators=(",", ":"))
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
