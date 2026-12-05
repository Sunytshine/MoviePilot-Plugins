"""Persist an incrementally filled workbook as atomic Excel snapshots."""
from __future__ import annotations

import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from unicodedata import east_asian_width
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from .hashing import _open_regular, checked_path

MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_TEMPLATE = Path(__file__).with_name("report-template.xlsx")
_SHEET = "xl/worksheets/sheet1.xml"
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_EXCEL_ESCAPE = re.compile(r"_(?=x[0-9a-fA-F]{4}_)")
_REPORT_NAME = re.compile(r"ed2k-(?:\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:-\d+)?|\d{8}-\d{6}-[a-f0-9]{32})\.xlsx")


def _row_height(name, link):
    def lines(value, width):
        return sum(max(1, (sum(2 if east_asian_width(c) in "WF" else 1 for c in line) + width - 1) // width)
                   for line in value.split("\n"))

    return min(400, 14 * max(lines(name, 38), lines(link, 90)))


def _directory(data_path, *, create=False):
    directory = Path(data_path).resolve(strict=True) / "ed2k-reports"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.resolve(strict=True) != directory or not directory.is_dir():
        raise ValueError("Invalid report directory")
    return directory


def report_names(data_path):
    try:
        directory = _directory(data_path)
    except FileNotFoundError:
        return []
    found = []
    with os.scandir(directory) as entries:
        for entry in entries:
            try:
                if _REPORT_NAME.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                    found.append((entry.stat(follow_symlinks=False).st_mtime_ns, entry.name))
            except FileNotFoundError:
                continue
    return [name for _, name in sorted(found, reverse=True)]


def _report_path(data_path, filename):
    if not _REPORT_NAME.fullmatch(filename):
        raise ValueError("Invalid report name")
    directory = _directory(data_path)
    return checked_path(str(directory / filename), (directory,), extensions={".xlsx"})


def validate_report(data_path, filename):
    _report_path(data_path, filename)


def remove_report(data_path, filename):
    _report_path(data_path, filename).unlink()


def read_report(data_path, filename):
    with _open_regular(_report_path(data_path, filename)) as stream:
        return stream.read()


def report_stamp(data_path, filename):
    info = _report_path(data_path, filename).stat()
    return f"{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def available_name(data_path, started, reserved=()):
    directory = _directory(data_path, create=True)
    stem = started.strftime("ed2k-%Y-%m-%d_%H-%M-%S")
    candidate, number = f"{stem}.xlsx", 1
    while candidate in reserved or (directory / candidate).exists() or (directory / candidate).is_symlink():
        number += 1
        candidate = f"{stem}-{number}.xlsx"
    return candidate


class Report:
    def __init__(self, data_path, started, *, filename=None):
        if filename is not None and not _REPORT_NAME.fullmatch(filename):
            raise ValueError("Invalid report name")
        self.directory = _directory(data_path, create=True)
        self.filename = filename or available_name(data_path, started)
        self.path = self.directory / self.filename
        self.rows = []
        with ZipFile(_TEMPLATE) as template:
            sheet = ET.fromstring(template.read(_SHEET))
            self.parts = {name: template.read(name) for name in template.namelist() if name != _SHEET}
        data = sheet.find(_NS + "sheetData")
        first_row = data.find(_NS + "row[@r='6']")
        self.styles = [first_row.find(_NS + f"c[@r='{col}6']").attrib["s"] for col in "BC"]
        data.remove(first_row)
        # Fragments below inherit the spreadsheet namespace from sheetData.
        data.set("xmlns", _NS[1:-1])
        data.append(ET.Comment("ed2kRows"))
        self.prefix, self.suffix = ET.tostring(sheet, encoding="utf-8", xml_declaration=True).split(b"<!--ed2kRows-->")

    def append(self, filename, link):
        self.add_rows([(filename, link)])
        try:
            self.write()
        except Exception:
            self.rows.pop()
            raise

    def add_rows(self, rows):
        for filename, link in rows:
            self.rows.append(self._fragment(len(self.rows) + 6, filename, link))

    def _fragment(self, index, filename, link):
        row = ET.Element("row", r=str(index), customHeight="1", ht=str(_row_height(filename, link)))
        for column, style, value in zip("BC", self.styles, (filename, link)):
            cell = ET.SubElement(row, "c", r=f"{column}{index}", s=style, t="inlineStr")
            node = ET.SubElement(ET.SubElement(cell, "is"), "t", {_SPACE: "preserve"})
            node.text = _EXCEL_ESCAPE.sub("_x005F_", _INVALID_XML.sub("\ufffd", value))
        return ET.tostring(row, encoding="utf-8")

    def write(self):
        """Publish one complete XLSX snapshot without truncating the previous one."""
        temporary = None
        try:
            with NamedTemporaryFile(dir=self.directory, prefix=".ed2k-", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                with ZipFile(stream, "w", ZIP_DEFLATED, compresslevel=1) as workbook:
                    for name, data in self.parts.items():
                        workbook.writestr(name, data)
                    workbook.writestr(_SHEET, b"".join([self.prefix, *self.rows, self.suffix]))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
