import datetime
import io
import os
import sys
import tempfile
import tracemalloc
import unittest
import zipfile
from unittest import mock

import xlwt
from openpyxl import Workbook

import app

STDOUT_FD = 1


SALES_ROWS = [
    ["Item", "Qty", "Price", "Date", "Paid"],
    ["Pen", 3, 1.5, datetime.datetime(2024, 1, 15), True],
    ["Ink", None, 0.25, datetime.datetime(2024, 2, 1, 9, 30), False],
]
LOG_ROWS = [[row] for row in range(app.MAX_SHEET_ROWS + 5)]
SHEETS = (("Sales", SALES_ROWS), ("Secret", [["hidden text"]]), ("Internal", [["very hidden text"]]),
          ("Blank", []), ("Log", LOG_ROWS))
# Sheet states as openpyxl names them, and the matching BOUNDSHEET values.
HIDDEN_SHEETS = {"Secret": "hidden", "Internal": "veryHidden"}
XLS_SHEET_VISIBILITY = {"hidden": 1, "veryHidden": 2}


def build_xls() -> bytes:
    workbook = xlwt.Workbook()
    date_style = xlwt.easyxf(num_format_str="YYYY-MM-DD HH:MM")
    for name, rows in SHEETS:
        sheet = workbook.add_sheet(name)
        for row_index, row in enumerate(rows):
            for column, value in enumerate(row):
                if isinstance(value, datetime.datetime):
                    sheet.write(row_index, column, value, date_style)
                elif value is not None:
                    sheet.write(row_index, column, value)
        if name in HIDDEN_SHEETS:
            sheet.visibility = XLS_SHEET_VISIBILITY[HIDDEN_SHEETS[name]]
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def build_xlsx() -> bytes:
    workbook = Workbook()
    workbook.remove(workbook.active)
    for name, rows in SHEETS:
        sheet = workbook.create_sheet(name)
        for row in rows:
            sheet.append(row)
        if name in HIDDEN_SHEETS:
            sheet.sheet_state = HIDDEN_SHEETS[name]
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


class XlsTest(unittest.TestCase):
    def test_xls_renders_like_xlsx(self):
        result = app.extract(build_xls(), "budget.xls")

        self.assertEqual(result["format"], "xls")
        markdown = result["md_content"]
        self.assertTrue(markdown.startswith(
            "## Sales\n\n"
            "| Item | Qty | Price | Date | Paid |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| Pen | 3 | 1.5 | 2024-01-15 00:00:00 | True |\n"
            "| Ink |  | 0.25 | 2024-02-01 09:30:00 | False |\n\n"
            "## Log\n\n"
            "| 0 |\n| --- |\n| 1 |\n"))
        self.assertNotIn("hidden", markdown)
        self.assertNotIn("## Blank", markdown)
        self.assertIn(f"| {app.MAX_SHEET_ROWS - 1} |", markdown)
        self.assertNotIn(f"| {app.MAX_SHEET_ROWS} |", markdown)
        self.assertEqual(markdown, app.extract(build_xlsx(), "budget.xlsx")["md_content"])

    def test_hidden_and_very_hidden_sheets_are_skipped(self):
        for filename, data in (("budget.xls", build_xls()), ("budget.xlsx", build_xlsx())):
            with self.subTest(filename):
                markdown = app.extract(data, filename)["md_content"]

                self.assertIn("## Sales", markdown)
                self.assertNotIn("## Secret", markdown)
                self.assertNotIn("## Internal", markdown)
                self.assertNotIn("hidden text", markdown)

    def test_xls_warnings_stay_off_the_result_stream(self):
        # A size that is not a whole number of sectors makes xlrd warn but
        # still read the workbook.
        data = build_xls() + b"\x00" * 100

        with tempfile.TemporaryFile() as capture:
            sys.stdout.flush()
            saved = os.dup(STDOUT_FD)
            os.dup2(capture.fileno(), STDOUT_FD)
            try:
                result = app.extract(data, "padded.xls")
                sys.__stdout__.flush()
            finally:
                os.dup2(saved, STDOUT_FD)
                os.close(saved)
            capture.seek(0)
            written = capture.read()

        self.assertEqual(written, b"")
        self.assertTrue(result["md_content"].startswith("## Sales"))

    def test_xlsx_saved_with_xls_name_is_read_as_xlsx(self):
        xlsx = build_xlsx()

        result = app.extract(xlsx, "budget.xls")

        self.assertEqual(result, app.extract(xlsx, "budget.xlsx"))

    def test_corrupt_workbooks_raise(self):
        cases = {
            "truncated.xls": build_xls()[:2048],
            "garbage.xls": b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 1024,
        }
        for filename, data in cases.items():
            with self.subTest(filename), self.assertRaises(Exception):
                app.extract(data, filename)


ODF_CONTENT = """<?xml version="1.0" encoding="UTF-8"?>
{doctype}<office:document-content
 xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
 xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"
 xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
 xmlns:presentation="urn:oasis:names:tc:opendocument:xmlns:presentation:1.0"
 xmlns:xlink="http://www.w3.org/1999/xlink" office:version="1.3">
<office:automatic-styles>{styles}</office:automatic-styles>
<office:body>{body}</office:body>
</office:document-content>"""

MEBIBYTE = 1024 * 1024
# Refusing a bomb must not decompress it, so the traced peak stays far below
# the archive caps.
MAX_REFUSAL_PEAK_BYTES = 8 * MEBIBYTE


def build_zip(members: dict, compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, content in members.items():
            method = zipfile.ZIP_STORED if name == "mimetype" else compression
            archive.writestr(name, content, compress_type=method)
    return output.getvalue()


def build_odf(kind: str, body: str, styles: str = "", doctype: str = "", **members) -> bytes:
    content = ODF_CONTENT.format(doctype=doctype, styles=styles, body=body)
    return build_zip({
        "mimetype": f"application/vnd.oasis.opendocument.{kind}",
        "content.xml": content,
        **members,
    })


class OpenDocumentTest(unittest.TestCase):
    def test_text_document(self):
        body = """<office:text>
<text:tracked-changes><text:changed-region text:id="c1"><text:deletion><text:p>Deleted draft</text:p></text:deletion></text:changed-region></text:tracked-changes>
<text:h text:outline-level="1">Quarterly
  <text:span>Report</text:span></text:h>
<text:p>Revenue grew 12%<text:s text:c="3"/>this
  quarter.<text:note text:note-class="footnote"><text:note-citation>1</text:note-citation><text:note-body><text:p>Audited.</text:p></text:note-body></text:note></text:p>
<text:p/>
<text:h text:outline-level="2">Highlights</text:h>
<text:list>
<text:list-item><text:p>New customers</text:p>
<text:list><text:list-item><text:p>Europe</text:p></text:list-item></text:list>
</text:list-item>
<text:list-item><text:p>Lower costs</text:p></text:list-item>
</text:list>
<text:section text:name="Appendix">
<table:table table:name="Sales">
<table:table-column table:number-columns-repeated="2"/>
<table:table-header-rows><table:table-row><table:table-cell><text:p>Region</text:p></table:table-cell><table:table-cell><text:p>Sales</text:p></table:table-cell></table:table-row></table:table-header-rows>
<table:table-row><table:table-cell><text:p>EU</text:p></table:table-cell><table:table-cell><text:p>40</text:p><office:annotation><text:p>Check this</text:p></office:annotation></table:table-cell></table:table-row>
</table:table>
</text:section>
</office:text>"""

        result = app.extract(build_odf("text", body), "report.odt")

        self.assertEqual(result["format"], "odt")
        self.assertEqual(result["md_content"],
                         "# Quarterly Report\n\n"
                         "Revenue grew 12% this quarter.\n\n"
                         "## Highlights\n\n"
                         "- New customers\n\n"
                         "  - Europe\n\n"
                         "- Lower costs\n\n"
                         "| Region | Sales |\n"
                         "| --- | --- |\n"
                         "| EU | 40 |")

    def test_presentation(self):
        body = """<office:presentation>
<draw:page draw:name="page1">
<draw:frame presentation:class="title"><draw:text-box><text:p>Welcome</text:p></draw:text-box></draw:frame>
<draw:frame presentation:class="outline"><draw:text-box><text:list><text:list-item><text:p>Agenda</text:p><text:list><text:list-item><text:p>Intro</text:p></text:list-item></text:list></text:list-item></text:list></draw:text-box></draw:frame>
<draw:frame><draw:image xlink:href="Pictures/photo.png"/></draw:frame>
<presentation:notes><draw:page-thumbnail/><draw:frame presentation:class="notes"><draw:text-box><text:p>Speak slowly</text:p></draw:text-box></draw:frame><draw:frame presentation:class="page-number"><draw:text-box><text:p>1</text:p></draw:text-box></draw:frame></presentation:notes>
</draw:page>
<draw:page draw:name="page2">
<draw:custom-shape><text:p>Callout</text:p></draw:custom-shape>
<draw:frame presentation:class="title"><draw:text-box><text:p>Numbers</text:p></draw:text-box></draw:frame>
<draw:frame><table:table><table:table-row><table:table-cell><text:p>Q1</text:p></table:table-cell><table:table-cell><text:p>Q2</text:p></table:table-cell></table:table-row><table:table-row><table:table-cell><text:p>10</text:p></table:table-cell><table:table-cell><text:p>20</text:p></table:table-cell></table:table-row></table:table><draw:image xlink:href="Pictures/TablePreview1.svm"/></draw:frame>
</draw:page>
</office:presentation>"""

        result = app.extract(build_odf("presentation", body), "deck.odp")

        self.assertEqual(result["format"], "odp")
        self.assertEqual(result["md_content"],
                         "## Slide 1\n\n"
                         "### Welcome\n\n"
                         "- Agenda\n\n"
                         "  - Intro\n\n"
                         "[Image]\n\n"
                         "> Notes: Speak slowly\n\n"
                         "---\n\n"
                         "## Slide 2\n\n"
                         "### Numbers\n\n"
                         "Callout\n\n"
                         "| Q1 | Q2 |\n"
                         "| --- | --- |\n"
                         "| 10 | 20 |")

    def test_xml_entities_are_not_expanded(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as secret:
            secret.write("local file contents")
        self.addCleanup(os.unlink, secret.name)
        doctype = (f'<!DOCTYPE office:document-content [<!ENTITY inner "expanded entity">'
                   f'<!ENTITY outer SYSTEM "file://{secret.name}">]>\n')
        body = "<office:text><text:p>A &inner; B &outer; C</text:p></office:text>"

        markdown = app.extract(build_odf("text", body, doctype=doctype), "entities.odt")["md_content"]

        self.assertNotIn("expanded entity", markdown)
        self.assertNotIn("local file contents", markdown)

    def test_ods_sheets_skip_hidden_empty_and_filler_cells(self):
        styles = ('<style:style style:name="ta1" style:family="table">'
                  '<style:table-properties table:display="true"/></style:style>'
                  '<style:style style:name="ta2" style:family="table">'
                  '<style:table-properties table:display="false"/></style:style>')
        body = """<office:spreadsheet>
<table:table table:name="Budget" table:style-name="ta1">
<table:table-column table:number-columns-repeated="16384"/>
<table:table-row><table:table-cell><text:p>Item</text:p></table:table-cell><table:table-cell><text:p>Cost</text:p></table:table-cell><table:table-cell table:number-columns-repeated="16382"/></table:table-row>
<table:table-row><table:table-cell><text:p>Rent</text:p></table:table-cell><table:table-cell office:value-type="currency" office:value="1200"><text:p>$1,200.00</text:p></table:table-cell><table:table-cell table:number-columns-repeated="16382"/></table:table-row>
<table:table-row><table:table-cell table:number-columns-repeated="16384"/></table:table-row>
<table:table-row><table:table-cell><text:p>Total</text:p></table:table-cell><table:table-cell/><table:table-cell><text:p>1200</text:p></table:table-cell><table:table-cell table:number-columns-repeated="16381"/></table:table-row>
<table:table-row table:number-rows-repeated="1048572"><table:table-cell table:number-columns-repeated="16384"/></table:table-row>
</table:table>
<table:table table:name="Secret" table:style-name="ta2"><table:table-row><table:table-cell><text:p>hidden</text:p></table:table-cell></table:table-row></table:table>
<table:table table:name="Empty" table:style-name="ta1"><table:table-row table:number-rows-repeated="1048576"><table:table-cell table:number-columns-repeated="16384"/></table:table-row></table:table>
<table:table table:name="Notes" table:style-name="ta1"><table:table-row><table:table-cell><text:p>Done</text:p><office:annotation><text:p>private comment</text:p></office:annotation></table:table-cell></table:table-row></table:table>
</office:spreadsheet>"""

        result = app.extract(build_odf("spreadsheet", body, styles), "budget.ods")

        self.assertEqual(result["format"], "ods")
        self.assertEqual(result["md_content"],
                         "## Budget\n\n"
                         "| Item | Cost |  |\n"
                         "| --- | --- | --- |\n"
                         "| Rent | $1,200.00 |  |\n"
                         "|  |  |  |\n"
                         "| Total |  | 1200 |\n\n"
                         "## Notes\n\n"
                         "| Done |\n"
                         "| --- |")

    def test_ods_repeated_rows_stop_at_row_cap(self):
        repeat = app.MAX_SHEET_ROWS * 4 // 5
        body = ('<office:spreadsheet><table:table table:name="Log">'
                f'<table:table-row table:number-rows-repeated="{repeat}"><table:table-cell><text:p>y</text:p>'
                '</table:table-cell></table:table-row>'
                f'<table:table-row table:number-rows-repeated="{repeat}"><table:table-cell><text:p>z</text:p>'
                '</table:table-cell></table:table-row></table:table></office:spreadsheet>')

        markdown = app.extract(build_odf("spreadsheet", body), "log.ods")["md_content"]

        self.assertEqual(markdown.count("| y |"), repeat)
        self.assertEqual(markdown.count("| z |"), app.MAX_SHEET_ROWS - repeat)

    def test_ods_repeated_cells_stop_at_column_cap(self):
        repeat = app.MAX_SHEET_COLUMNS * 4 // 5
        body = ('<office:spreadsheet><table:table table:name="Wide"><table:table-row>'
                f'<table:table-cell table:number-columns-repeated="{repeat}"><text:p>x</text:p></table:table-cell>'
                f'<table:table-cell table:number-columns-repeated="{repeat}"><text:p>w</text:p></table:table-cell>'
                '</table:table-row></table:table></office:spreadsheet>')

        markdown = app.extract(build_odf("spreadsheet", body), "wide.ods")["md_content"]

        header = markdown.splitlines()[2]
        self.assertEqual(header.count("x"), repeat)
        self.assertEqual(header.count("w"), app.MAX_SHEET_COLUMNS - repeat)

    def test_expanding_documents_are_refused_before_rendering(self):
        long_text = "a" * 1024
        long_cells = ('<table:table-row table:number-rows-repeated="1000">'
                      f'<table:table-cell table:number-columns-repeated="100"><text:p>{long_text}</text:p>'
                      '</table:table-cell></table:table-row>')
        padded_rows = ('<table:table-row table:number-rows-repeated="100">'
                       '<table:table-cell><text:p>x</text:p></table:table-cell>'
                       '<table:table-cell table:number-columns-repeated="16000"/>'
                       '<table:table-cell><text:p>y</text:p></table:table-cell></table:table-row>')
        short_rows = ('<table:table-row><table:table-cell><text:p>x</text:p></table:table-cell>'
                      '<table:table-cell table:number-columns-repeated="16000"/>'
                      '<table:table-cell><text:p>y</text:p></table:table-cell></table:table-row>'
                      '<table:table-row table:number-rows-repeated="999"><table:table-cell><text:p>z</text:p>'
                      '</table:table-cell></table:table-row>')
        sheet = ('<table:table table:name="Sheet"><table:table-row table:number-rows-repeated="10">'
                 f'<table:table-cell table:number-columns-repeated="20"><text:p>{long_text}</text:p>'
                 '</table:table-cell></table:table-row></table:table>')
        depth = 60
        nested_list = ("<text:list><text:list-item>" * depth + "<text:p>x</text:p>" * 10_000
                       + "</text:list-item></text:list>" * depth)
        cases = {
            "repeated long cells": build_odf(
                "spreadsheet", f'<office:spreadsheet><table:table table:name="Long">{long_cells}</table:table></office:spreadsheet>'),
            "rows padded with blank cells": build_odf(
                "spreadsheet", f'<office:spreadsheet><table:table table:name="Wide">{padded_rows}</table:table></office:spreadsheet>'),
            "short rows padded to the widest row": build_odf(
                "spreadsheet", f'<office:spreadsheet><table:table table:name="Ragged">{short_rows}</table:table></office:spreadsheet>'),
            "many sheets each under the limit": build_odf(
                "spreadsheet", f"<office:spreadsheet>{sheet * 8}</office:spreadsheet>"),
            "deeply indented list items": build_odf("text", f"<office:text>{nested_list}</office:text>"),
        }
        for name, data in cases.items():
            with self.subTest(name), mock.patch.object(app, "MAX_MARKDOWN_CHARS", MEBIBYTE):
                tracemalloc.start()
                try:
                    with self.assertRaises(app.MarkdownLimitError):
                        app.extract(data, "expanding.ods")
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                self.assertLess(peak, MAX_REFUSAL_PEAK_BYTES)

    def test_corrupt_documents_raise(self):
        odt = build_odf("text", "<office:text><text:p>Hello</text:p></office:text>")
        cases = {
            "truncated.odt": odt[: len(odt) // 2],
            "malformed.ods": build_zip({"content.xml": "<office:document-content><unclosed>"}),
            "missing-content.odp": build_zip({"mimetype": "application/vnd.oasis.opendocument.presentation"}),
        }
        for filename, data in cases.items():
            with self.subTest(filename), self.assertRaises(Exception):
                app.extract(data, filename)


class ArchiveLimitTest(unittest.TestCase):
    def test_decompression_bomb_is_refused_without_inflating(self):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            with archive.open("content.xml", "w") as member:
                chunk = b" " * MEBIBYTE
                for _ in range(app.MAX_ARCHIVE_MEMBER_BYTES // MEBIBYTE + 1):
                    member.write(chunk)
        bomb = output.getvalue()

        tracemalloc.start()
        try:
            with self.assertRaises(app.ArchiveLimitError):
                app.extract(bomb, "bomb.odt")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, MAX_REFUSAL_PEAK_BYTES)

    def test_archive_with_too_many_members_is_refused(self):
        members = {f"Pictures/{index}.png": b"" for index in range(app.MAX_ARCHIVE_MEMBERS)}
        data = build_odf("text", "<office:text><text:p>Hello</text:p></office:text>", **members)

        with self.assertRaises(app.ArchiveLimitError):
            app.extract(data, "crowded.odt")

    def test_unsupported_compression_is_refused(self):
        data = build_zip({"content.xml": ODF_CONTENT.format(
            doctype="", styles="", body="<office:text><text:p>Hello</text:p></office:text>")},
            compression=zipfile.ZIP_BZIP2)

        with self.assertRaises(app.ArchiveLimitError):
            app.extract(data, "bzip2.odt")


def build_epub(package: str, files: dict, **members) -> bytes:
    container = ('<?xml version="1.0"?><container version="1.0" '
                 'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                 '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                 '</rootfiles></container>')
    return build_zip({
        "mimetype": "application/epub+zip",
        "META-INF/container.xml": container,
        "OEBPS/content.opf": package,
        **{f"OEBPS/{name}": content for name, content in files.items()},
        **members,
    })


def xhtml(body: str) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?><html xmlns="http://www.w3.org/1999/xhtml" '
            f'xmlns:epub="http://www.idpf.org/2007/ops"><head><title>Ignored</title></head><body>{body}</body></html>')


EPUB3_PACKAGE = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Book</dc:title></metadata>
<manifest>
<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
<item id="ch2" href="text/chapter%202.xhtml" media-type="application/xhtml+xml"/>
<item id="ch1" href="text/chapter1.xhtml" media-type="application/xhtml+xml"/>
<item id="ch3" href="text/epilogue.xhtml" media-type="application/xhtml+xml"/>
<item id="remote" href="https://example.com/remote.xhtml" media-type="application/xhtml+xml"/>
<item id="escape" href="../../outside.xhtml" media-type="application/xhtml+xml"/>
<item id="css" href="style.css" media-type="text/css"/>
</manifest>
<spine><itemref idref="nav"/><itemref idref="ch1"/><itemref idref="remote"/><itemref idref="escape"/><itemref idref="css"/><itemref idref="ch2"/><itemref idref="ch3"/></spine>
</package>"""

EPUB3_FILES = {
    "nav.xhtml": xhtml('<nav epub:type="toc"><ol>'
                       '<li><a href="text/chapter1.xhtml">The Beginning</a></li>'
                       '<li><a href="text/chapter%202.xhtml#start">Second Chapter</a>'
                       '<ol><li><a href="text/chapter%202.xhtml#later">Later On</a></li></ol></li>'
                       '<li><a href="text/epilogue.xhtml">Epilogue</a></li></ol></nav>'),
    "text/chapter1.xhtml": xhtml("<h1>The Beginning</h1><p>It was a <b>dark</b> night.</p>"),
    "text/chapter 2.xhtml": xhtml('<section><header><h2 id="start">Second Chapter</h2></header>'
                                  '<p>Later.</p><ul><li>One</li></ul></section>'),
    "text/epilogue.xhtml": xhtml("<p><span>Epilogue</span></p><p>The end.</p>"),
    "style.css": "p { color: red; }",
}


class EpubTest(unittest.TestCase):
    def test_chapters_follow_spine_with_toc_headings(self):
        data = build_epub(EPUB3_PACKAGE, EPUB3_FILES, **{"../outside.xhtml": xhtml("<p>Outside</p>")})

        result = app.extract(data, "book.epub")

        self.assertEqual(result["format"], "epub")
        self.assertEqual(result["md_content"],
                         "# The Beginning\n\n"
                         "It was a **dark** night.\n\n"
                         "# Second Chapter\n\n"
                         "Later.\n\n"
                         "- One\n\n"
                         "# Epilogue\n\n"
                         "The end.")

    def test_epub2_titles_come_from_ncx(self):
        package = """<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0">
<manifest><item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
<item id="a" href="a.html" media-type="application/xhtml+xml"/><item id="b" href="b.html" media-type="application/xhtml+xml"/></manifest>
<spine toc="ncx"><itemref idref="a"/><itemref idref="b"/></spine></package>"""
        ncx = """<?xml version="1.0"?>
<!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN" "http://www.daisy.org/z3986/2005/ncx-2005-1.dtd">
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><navMap>
<navPoint id="p1"><navLabel><text>Part  One</text></navLabel><content src="a.html"/>
<navPoint id="p2"><navLabel><text>Section</text></navLabel><content src="a.html#s"/></navPoint></navPoint>
<navPoint id="p3"><navLabel><text>Part Two</text></navLabel><content src="b.html"/></navPoint>
</navMap></ncx>"""
        files = {"toc.ncx": ncx, "a.html": xhtml("<p>First.</p>"), "b.html": xhtml("<p>Second.</p>")}

        markdown = app.extract(build_epub(package, files), "old.epub")["md_content"]

        self.assertEqual(markdown, "# Part One\n\nFirst.\n\n# Part Two\n\nSecond.")

    def test_non_linear_documents_follow_the_main_text(self):
        package = """<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
<manifest><item id="a" href="a.xhtml" media-type="application/xhtml+xml"/>
<item id="notes" href="notes.xhtml" media-type="application/xhtml+xml"/>
<item id="b" href="b.xhtml" media-type="application/xhtml+xml"/></manifest>
<spine><itemref idref="a"/><itemref idref="notes" linear="no"/><itemref idref="b" linear="yes"/></spine></package>"""
        files = {"a.xhtml": xhtml("<p>First.</p>"), "notes.xhtml": xhtml("<p>Note one.</p>"),
                 "b.xhtml": xhtml("<p>Second.</p>")}

        markdown = app.extract(build_epub(package, files), "notes.epub")["md_content"]

        self.assertEqual(markdown, "First.\n\nSecond.\n\nNote one.")

    def test_encrypted_chapters_are_refused(self):
        encryption = ('<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
                      'xmlns:enc="http://www.w3.org/2001/04/xmlenc#"><enc:EncryptedData>'
                      '<enc:CipherData><enc:CipherReference URI="OEBPS/text/chapter1.xhtml"/>'
                      '</enc:CipherData></enc:EncryptedData></encryption>')
        data = build_epub(EPUB3_PACKAGE, EPUB3_FILES, **{"META-INF/encryption.xml": encryption})

        with self.assertRaises(ValueError):
            app.extract(data, "drm.epub")

    def test_total_decompressed_size_is_capped(self):
        chapter = xhtml(f"<p>{'a' * (600 * 1024)}</p>")
        files = dict(EPUB3_FILES, **{"text/chapter1.xhtml": chapter, "text/chapter 2.xhtml": chapter})

        with mock.patch.object(app, "MAX_ARCHIVE_TOTAL_BYTES", MEBIBYTE), \
                self.assertRaises(app.ArchiveLimitError):
            app.extract(build_epub(EPUB3_PACKAGE, files), "long.epub")

    def test_corrupt_books_raise(self):
        epub = build_epub(EPUB3_PACKAGE, EPUB3_FILES)
        cases = {
            "truncated.epub": epub[: len(epub) // 2],
            "missing-container.epub": build_zip({"mimetype": "application/epub+zip"}),
        }
        for filename, data in cases.items():
            with self.subTest(filename), self.assertRaises(Exception):
                app.extract(data, filename)


class RtfTest(unittest.TestCase):
    def test_paragraphs_and_table_rows(self):
        rtf = (r"{\rtf1\ansi\ansicpg1252\deff0{\fonttbl{\f0 Times New Roman;}}"
               r"{\info{\title Draft title}{\author Someone}}" "\n"
               r"\pard First paragraph with caf\'e9.\par" "\n"
               r"\pard Second \b bold\b0  paragraph.\par" "\n"
               r"\trowd\cellx2000\cellx4000 Region\cell Sales\cell\row" "\n"
               r"\trowd\cellx2000\cellx4000 EU\cell 40\cell\row" "\n"
               r"}")

        result = app.extract(rtf.encode("ascii"), "letter.rtf")

        self.assertEqual(result, {
            "format": "rtf",
            "md_content": "First paragraph with café.\n\n"
                          "Second bold paragraph.\n\n"
                          "Region|Sales|\n\n"
                          "EU|40|",
        })

    def test_literal_bytes_follow_the_declared_code_page(self):
        cases = {
            "declared Cyrillic code page": (rb"{\rtf1\ansi\ansicpg1251 " + "Привет".encode("cp1251") + rb"\par}",
                                            "Привет"),
            "default Western code page": (rb"{\rtf1\ansi " + "café".encode("cp1252") + rb"\par}", "café"),
            "unknown code page": (rb"{\rtf1\ansi\ansicpg99999 " + "café".encode("cp1252") + rb"\par}", "café"),
            "UTF-8 writer": (rb"{\rtf1\ansi\ansicpg1252 " + "café ✓".encode("utf-8") + rb"\par}", "café ✓"),
        }
        for name, (data, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(app.extract(data, "letter.rtf")["md_content"], expected)

    def test_non_rtf_content_raises(self):
        with self.assertRaises(ValueError):
            app.extract(b"%PDF-1.4\n%binary\n", "not-rtf.rtf")


if __name__ == "__main__":
    unittest.main()
