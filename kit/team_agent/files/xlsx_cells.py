"""Container-side helper for small, typed edits to an existing XLSX."""

XLSX_CELLS = r'''
import posixpath
from decimal import Decimal
from xml.dom import minidom
from zipfile import ZipFile

_SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _children(parent, local_name):
    return [node for node in parent.childNodes
            if node.nodeType == node.ELEMENT_NODE and node.localName == local_name]


def _text(element):
    return "".join(node.data for node in element.childNodes if node.nodeType == node.TEXT_NODE)


class XlsxCells:
    def __init__(self, archive):
        self.archive = archive
        relation = self._xml("xl/_rels/workbook.xml.rels")
        targets = {}
        for item in _children(relation.documentElement, "Relationship"):
            if item.getAttribute("Type").endswith("/worksheet") and item.getAttribute("TargetMode") != "External":
                path = item.getAttribute("Target")
                targets[item.getAttribute("Id")] = (path.lstrip("/") if path.startswith("/")
                                                   else posixpath.normpath(posixpath.join("xl", path)))
        book = self._xml("xl/workbook.xml")
        properties = book.getElementsByTagNameNS(_SHEET_NS, "workbookPr")
        self.date_1904 = bool(properties and properties[0].getAttribute("date1904") in ("1", "true"))
        sheets = book.getElementsByTagNameNS(_SHEET_NS, "sheet")
        self.paths = {sheet.getAttribute("name"): targets.get(sheet.getAttributeNS(_REL_NS, "id"))
                      for sheet in sheets}
        self.shared = []
        if "xl/sharedStrings.xml" in archive.namelist():
            strings = self._xml("xl/sharedStrings.xml")
            self.shared = [self._string(item) for item in _children(strings.documentElement, "si")]

    def _xml(self, path):
        if self.archive.getinfo(path).file_size > 12_000_000:
            raise ValueError("Workbook XML exceeds the supported size")
        return minidom.parseString(self.archive.read(path))

    def _string(self, element):
        return "".join(_text(node) for node in element.getElementsByTagNameNS(_SHEET_NS, "t"))

    def _value(self, cell):
        if _children(cell, "f"):
            raise ValueError("Workbook input contains formulas")
        kind = cell.getAttribute("t")
        if kind == "inlineStr":
            return self._string(cell)
        values = _children(cell, "v")
        if not values:
            return None
        value = _text(values[0])
        if kind == "s":
            return self.shared[int(value)]
        if kind in ("str", "d"):
            return value
        if kind in ("", "n"):
            return Decimal(value) if value else None
        raise ValueError("Unsupported workbook input cell type")

    def worksheet(self, name):
        path = self.paths.get(name)
        if not path or not path.startswith("xl/"):
            raise ValueError(f"Missing worksheet: {name}")
        return self._xml(path)

    def rows(self, document, columns):
        sheet_data, = _children(document.documentElement, "sheetData")
        for row in _children(sheet_data, "row"):
            row_number = int(row.getAttribute("r"))
            cells = {cell.getAttribute("r"): cell for cell in _children(row, "c")}
            values = []
            for column in columns:
                cell = cells.get(f"{column}{row_number}")
                values.append(self._value(cell) if cell is not None else None)
            yield row_number, tuple(values)

    def save_numbers(self, name, document, values, output):
        sheet_data, = _children(document.documentElement, "sheetData")
        for row in _children(sheet_data, "row"):
            index = int(row.getAttribute("r"))
            for column, amount in values.get(index, {}).items():
                self._set_number(document, row, index, column, amount)
        sheet_path = self.paths[name]
        updated = document.toxml(encoding="utf-8")
        with ZipFile(output, "w") as result:
            for item in self.archive.infolist():
                result.writestr(item, updated if item.filename == sheet_path else self.archive.read(item))

    def _set_number(self, document, row, index, column, amount):
        coordinate = f"{column}{index}"
        cells = _children(row, "c")
        cell = next((element for element in cells if element.getAttribute("r") == coordinate), None)
        if cell is None:
            if amount is None:
                return
            cell = document.createElementNS(_SHEET_NS, f"{row.prefix}:c" if row.prefix else "c")
            cell.setAttribute("r", coordinate)
            later = next((element for element in cells if (
                len(ref := element.getAttribute("r").rstrip("0123456789")), ref
            ) > (len(column), column)), None)
            row.insertBefore(cell, later)
        if cell.hasAttribute("t"):
            cell.removeAttribute("t")
        for child in list(cell.childNodes):
            if child.nodeType == child.ELEMENT_NODE and child.localName in {"f", "is", "v"}:
                cell.removeChild(child)
        if amount is not None:
            value = document.createElementNS(_SHEET_NS, f"{row.prefix}:v" if row.prefix else "v")
            value.appendChild(document.createTextNode(str(amount)))
            cell.insertBefore(value, cell.firstChild)
'''
