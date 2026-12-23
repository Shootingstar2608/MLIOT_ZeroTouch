"""Render the maintained Vietnamese implementation plan to a readable DOCX.

Run from the repository root with the project's [docs] extra installed.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re

from docx import Document
from docx.enum.section import WD_ORIENT, WD_SECTION_START
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

ROOT = Path(__file__).resolve().parents[1]


def inline(paragraph, text: str, *, size: float | None = None) -> None:
    for part in re.split(r"(`[^`]+`|\*\*[^*]+\*\*)", text):
        if not part:
            continue
        code = part.startswith('`') and part.endswith('`')
        bold = part.startswith('**') and part.endswith('**')
        run = paragraph.add_run(part[1:-1] if code else part[2:-2] if bold else part)
        if code:
            run.font.name = 'Consolas'
        run.bold = bold
        if size:
            run.font.size = Pt(size)


def configure_section(section, landscape=False):
    section.orientation = WD_ORIENT.LANDSCAPE if landscape else WD_ORIENT.PORTRAIT
    section.page_width, section.page_height = ((Cm(29.7), Cm(21)) if landscape
                                              else (Cm(21), Cm(29.7)))
    section.top_margin = section.bottom_margin = Cm(1.65)
    section.left_margin = section.right_margin = Cm(1.65)


def add_table(document, lines):
    rows = [[cell.strip() for cell in line.strip().strip('|').split('|')]
            for line in lines if not re.match(r'^\s*\|[\s:|\-]+\|\s*$', line)]
    wide = len(rows[0]) >= 6
    if wide:
        configure_section(document.add_section(WD_SECTION_START.NEW_PAGE), True)
    table = document.add_table(rows=1, cols=len(rows[0]))
    table.style = 'Table Grid'
    table.autofit = False
    width = 26.4 if wide else 17.7
    columns = len(rows[0])
    widths = ([1.5] + [(width-1.5)/(columns-1)]*(columns-1)) if wide else [width/columns]*columns
    for col, value in zip(table.columns, widths):
        col.width = Cm(value)
    for ri, row in enumerate(rows):
        cells = table.rows[0].cells if ri == 0 else table.add_row().cells
        for ci, cell in enumerate(cells):
            cell.width = Cm(widths[ci])
            paragraph = cell.paragraphs[0]
            paragraph.paragraph_format.space_after = Pt(4)
            paragraph.paragraph_format.space_before = Pt(4)
            inline(paragraph, row[ci] if ci < len(row) else '', size=9 if wide else 9.5)
            if ri == 0:
                for run in paragraph.runs:
                    run.bold = True
                    run.font.color.rgb = RGBColor.from_string('FFFFFF')
                shading = OxmlElement('w:shd')
                shading.set(qn('w:fill'), '17365D')
                cell._tc.get_or_add_tcPr().append(shading)
        trpr = table.rows[ri]._tr.get_or_add_trPr()
        if ri == 0:
            trpr.append(OxmlElement('w:tblHeader'))
        trpr.append(OxmlElement('w:cantSplit'))
    document.add_paragraph()
    if wide:
        configure_section(document.add_section(WD_SECTION_START.NEW_PAGE))


def build(source: Path, target: Path) -> None:
    document = Document()
    configure_section(document.sections[0])
    normal = document.styles['Normal']
    normal.font.name = 'Arial'
    normal.font.size = Pt(10.5)
    normal.paragraph_format.space_after = Pt(6)
    normal.paragraph_format.line_spacing = 1.12
    for name in ('Heading 1', 'Heading 2', 'Heading 3'):
        document.styles[name].font.name = 'Arial'
        document.styles[name].font.color.rgb = RGBColor.from_string('17365D')
    header = document.sections[0].header.paragraphs[0]
    header.text = 'VNPT TRACK 2  |  KHUNG CHUNG & PHÂN CÔNG TRIỂN KHAI'
    header.style = document.styles['Caption']
    footer = document.sections[0].footer.paragraphs[0]
    footer.add_run('Nhóm 5 người • 23–30/12/2026  |  Trang ')
    field = OxmlElement('w:fldSimple')
    field.set(qn('w:instr'), 'PAGE')
    footer._p.append(field)
    document.core_properties.title = 'Kế hoạch code và phân công Track 2 — Nhóm 5 người'
    document.core_properties.subject = 'Shared scaffold, file ownership, contracts, acceptance and PR workflow'
    document.core_properties.author = 'Nhóm VNPT Track 2'
    lines = source.read_text(encoding='utf-8').splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith('```'):
            i += 1
            while i < len(lines) and not lines[i].startswith('```'):
                paragraph = document.add_paragraph()
                paragraph.paragraph_format.space_after = Pt(1)
                paragraph.paragraph_format.line_spacing = 1
                run = paragraph.add_run(lines[i])
                run.font.name = 'Consolas'
                run.font.size = Pt(8)
                i += 1
        elif line.startswith('|'):
            table_lines = []
            while i < len(lines) and lines[i].startswith('|'):
                table_lines.append(lines[i])
                i += 1
            add_table(document, table_lines)
            continue
        elif re.match(r'^#{1,3} ', line):
            level = len(line)-len(line.lstrip('#'))
            document.add_heading(line[level+1:], level=0 if level == 1 else level-1)
        elif line.startswith('- '):
            inline(document.add_paragraph(style='List Bullet'), line[2:])
        elif re.match(r'^\d+\. ', line):
            inline(document.add_paragraph(style='List Number'), re.sub(r'^\d+\. ', '', line))
        elif line.strip():
            inline(document.add_paragraph(), line)
        i += 1
    target.parent.mkdir(parents=True, exist_ok=True)
    document.save(target)
    print(target)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=ROOT/'docs/IMPLEMENTATION_PLAN.md')
    parser.add_argument('--output', type=Path, default=ROOT/'docs/KE_HOACH_CODE_TRACK2_NHOM_5_NGUOI.docx')
    args = parser.parse_args()
    build(args.source, args.output)
