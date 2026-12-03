import datetime
import io
import os
import sys
import tempfile
import unittest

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


def build_xls() -> bytes:
    workbook = xlwt.Workbook()
    date_style = xlwt.easyxf(num_format_str="YYYY-MM-DD HH:MM")
    for name, rows in (("Sales", SALES_ROWS), ("Secret", [["hidden"]]), ("Blank", []), ("Log", LOG_ROWS)):
        sheet = workbook.add_sheet(name)
        for row_index, row in enumerate(rows):
            for column, value in enumerate(row):
                if isinstance(value, datetime.datetime):
                    sheet.write(row_index, column, value, date_style)
                elif value is not None:
                    sheet.write(row_index, column, value)
        if name == "Secret":
            sheet.visibility = app.XLS_HIDDEN_SHEET
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def build_xlsx() -> bytes:
    workbook = Workbook()
    workbook.remove(workbook.active)
    for name, rows in (("Sales", SALES_ROWS), ("Secret", [["hidden"]]), ("Blank", []), ("Log", LOG_ROWS)):
        sheet = workbook.create_sheet(name)
        for row in rows:
            sheet.append(row)
        if name == "Secret":
            sheet.sheet_state = "hidden"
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


if __name__ == "__main__":
    unittest.main()
