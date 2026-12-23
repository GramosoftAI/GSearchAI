"""Document structure analyzer: extracts headings, sections, and atomic tables per page."""

from dataclasses import dataclass, field
import re
from typing import List, Optional

from ..context.lifecycle import EphemeralTable
from ..extractors.base import ExtractedDocument


_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+)$")
_UPPER_HEADING_RE = re.compile(r"^[A-Z0-9][A-Z0-9\s\-:&/,]{3,80}$")
_TABLE_BLOCK_RE = re.compile(r"((?:^[ \t]*\|.*\|[ \t]*$\n?)+)", re.MULTILINE)


@dataclass
class AnalyzedSection:
    page_number: int
    heading: Optional[str]
    content: str
    is_table: bool = False


@dataclass
class AnalyzedDocument:
    filename: str
    page_count: int
    sections: List[AnalyzedSection] = field(default_factory=list)
    tables: List[EphemeralTable] = field(default_factory=list)
    ocr_pages: List[int] = field(default_factory=list)


class DocumentAnalyzer:
    """Identifies headings, sections, and Markdown tables while preserving page boundaries."""

    @staticmethod
    def analyze(extracted: ExtractedDocument) -> AnalyzedDocument:
        sections: List[AnalyzedSection] = []
        tables: List[EphemeralTable] = []
        current_heading: Optional[str] = None

        for page in extracted.pages:
            # Record structured tables from pdfplumber if present
            for tbl in page.tables:
                tables.append(
                    EphemeralTable(
                        page_number=page.page_number,
                        table_index=tbl.table_index,
                        headers=tbl.headers,
                        markdown=tbl.markdown,
                        row_count=len(tbl.rows),
                    )
                )

            md_text = (page.markdown or page.text or "").strip()
            if not md_text:
                continue

            # Split page into prose segments and atomic Markdown table blocks
            last_end = 0
            for match in _TABLE_BLOCK_RE.finditer(md_text):
                prose = md_text[last_end : match.start()].strip()
                if prose:
                    current_heading = DocumentAnalyzer._split_prose_into_sections(
                        prose=prose,
                        page_number=page.page_number,
                        current_heading=current_heading,
                        out_sections=sections,
                    )
                table_md = match.group(1).strip()
                if table_md:
                    sections.append(
                        AnalyzedSection(
                            page_number=page.page_number,
                            heading=current_heading,
                            content=table_md,
                            is_table=True,
                        )
                    )
                last_end = match.end()

            trailing = md_text[last_end:].strip()
            if trailing:
                current_heading = DocumentAnalyzer._split_prose_into_sections(
                    prose=trailing,
                    page_number=page.page_number,
                    current_heading=current_heading,
                    out_sections=sections,
                )

        return AnalyzedDocument(
            filename=extracted.filename,
            page_count=extracted.page_count,
            sections=sections,
            tables=tables,
            ocr_pages=list(extracted.ocr_pages),
        )

    @staticmethod
    def _split_prose_into_sections(
        prose: str,
        page_number: int,
        current_heading: Optional[str],
        out_sections: List[AnalyzedSection],
    ) -> Optional[str]:
        buffer: List[str] = []
        for raw_line in prose.splitlines():
            line = raw_line.strip()
            md_match = _HEADING_RE.match(line)
            is_upper = bool(_UPPER_HEADING_RE.match(line)) and len(line.split()) <= 10
            if md_match or is_upper:
                if buffer:
                    out_sections.append(
                        AnalyzedSection(
                            page_number=page_number,
                            heading=current_heading,
                            content="\n".join(buffer).strip(),
                            is_table=False,
                        )
                    )
                    buffer.clear()
                current_heading = md_match.group(2).strip() if md_match else line
                buffer.append(line)
            else:
                buffer.append(raw_line)

        if buffer:
            text_block = "\n".join(buffer).strip()
            if text_block:
                out_sections.append(
                    AnalyzedSection(
                        page_number=page_number,
                        heading=current_heading,
                        content=text_block,
                        is_table=False,
                    )
                )
        return current_heading
