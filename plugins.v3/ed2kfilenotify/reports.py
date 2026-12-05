"""Fill the packaged workbook template and stage a private notification attachment."""
from __future__ import annotations

import io
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from unicodedata import east_asian_width
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_TEMPLATE = Path(__file__).with_name("report-template.xlsx")
_SHEET = "xl/worksheets/sheet1.xml"
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_EXCEL_ESCAPE = re.compile(r"_(?=x[0-9a-fA-F]{4}_)")
_REPORT_NAME = re.compile(r"ed2k-\d{8}-\d{6}-[a-f0-9]{32}\.xlsx")
_RETENTION_SECONDS = 24 * 60 * 60


def report_filename():
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"ed2k-{stamp}-{uuid4().hex}.xlsx"


def _row_height(name, link):
    def lines(value, width):
        return sum(max(1, (sum(2 if east_asian_width(c) in "WF" else 1 for c in line) + width - 1) // width)
                   for line in value.split("\n"))

    return min(400, 14 * max(lines(name, 38), lines(link, 90)))


def make_report(rows):
    """Store cells as inline text: filenames that look like formulas stay literal."""
    raw = io.BytesIO()
    with ZipFile(_TEMPLATE) as template, ZipFile(raw, "w", ZIP_DEFLATED) as output:
        sheet = ET.fromstring(template.read(_SHEET))
        data = sheet.find(_NS + "sheetData")
        first_row = data.find(_NS + "row[@r='6']")
        styles = [first_row.find(_NS + f"c[@r='{col}6']").attrib["s"] for col in "BC"]
        data.remove(first_row)
        for index, (filename, link) in enumerate(rows, 6):
            row = ET.SubElement(data, _NS + "row", r=str(index), customHeight="1",
                                ht=str(_row_height(filename, link)))
            for column, style, value in zip("BC", styles, (filename, link)):
                cell = ET.SubElement(row, _NS + "c", r=f"{column}{index}", s=style, t="inlineStr")
                node = ET.SubElement(ET.SubElement(cell, _NS + "is"), _NS + "t", {_SPACE: "preserve"})
                node.text = _EXCEL_ESCAPE.sub("_x005F_", _INVALID_XML.sub("\ufffd", value))
        for part in template.namelist():
            contents = ET.tostring(sheet, encoding="utf-8", xml_declaration=True) if part == _SHEET else template.read(part)
            output.writestr(part, contents)
    return raw.getvalue()


def save_attachment(data_path, filename, payload):
    if not _REPORT_NAME.fullmatch(filename):
        raise ValueError("Invalid report name")
    directory = Path(data_path).resolve(strict=True) / "ed2k-reports"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Invalid report directory")
    cutoff = time.time() - _RETENTION_SECONDS
    with os.scandir(directory) as entries:
        for entry in entries:
            if not _REPORT_NAME.fullmatch(entry.name):
                continue
            try:
                if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                    Path(entry.path).unlink()
            except OSError:
                continue
    path = directory / filename
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
        stream.write(payload)
    return path
