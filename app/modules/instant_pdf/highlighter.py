"""Stateless in-memory PDF line highlighter using pdfplumber coordinates + PyPDF2 annotations."""

import io
import logging
import re
from typing import Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_WORD_RE = re.compile(r"[a-z0-9]+")
_HTML_TAG_RE = re.compile(r"</?(?:b|i|u|em|strong|span|code|br)\b[^>]*>", re.IGNORECASE)
_STOP_WORDS = frozenset(
    {
        "the", "a", "an", "and", "or", "in", "on", "at", "to", "for", "of", "with", "by", "from",
        "is", "was", "were", "are", "be", "been", "has", "have", "had", "do", "does", "did",
        "but", "if", "as", "it", "its", "this", "that", "these", "those", "not", "may", "can",
    }
)


def _norm_tokens(text: str) -> List[str]:
    cleaned = _HTML_TAG_RE.sub(" ", text or "")
    return _WORD_RE.findall(cleaned.lower())


def _norm_str(text: str) -> str:
    return " ".join(_norm_tokens(text))


def _group_words_into_lines(
    words: List[dict],
    y_tolerance: float = 3.5,
    col_gap_threshold: float = 14.0,
) -> List[Tuple[str, float, float, float, float]]:
    """Group pdfplumber words into visual line/cell segments: (text, x0, top, x1, bottom).

    Splitting segments at wide horizontal gaps (table column gutters) ensures that a
    multi-column PDF table row is matched per cell instead of diluting token recall
    across unrelated adjacent columns.
    """
    if not words:
        return []
    sorted_words = sorted(words, key=lambda w: (round(float(w["top"]), 1), float(w["x0"])))
    lines: List[List[dict]] = []
    cur_line: List[dict] = [sorted_words[0]]
    cur_top = float(sorted_words[0]["top"])

    for w in sorted_words[1:]:
        if abs(float(w["top"]) - cur_top) <= y_tolerance:
            cur_line.append(w)
        else:
            lines.append(cur_line)
            cur_line = [w]
            cur_top = float(w["top"])
    if cur_line:
        lines.append(cur_line)

    result: List[Tuple[str, float, float, float, float]] = []
    for grp in lines:
        grp.sort(key=lambda w: float(w["x0"]))
        segments: List[List[dict]] = [[grp[0]]]
        for w in grp[1:]:
            prev_x1 = float(segments[-1][-1]["x1"])
            gap = float(w["x0"]) - prev_x1
            if gap > col_gap_threshold:
                segments.append([w])
            else:
                segments[-1].append(w)

        for seg in segments:
            txt = " ".join(str(w.get("text", "")).strip() for w in seg if w.get("text"))
            x0 = min(float(w["x0"]) for w in seg)
            top = min(float(w["top"]) for w in seg)
            x1 = max(float(w["x1"]) for w in seg)
            bottom = max(float(w["bottom"]) for w in seg)
            if txt:
                result.append((txt, x0, top, x1, bottom))
    return result


def _line_matches_snippets(line_text: str, norm_snippets: List[str], snippet_token_sets: List[set]) -> bool:
    line_norm = _norm_str(line_text)
    if not line_norm:
        return False
    line_tokens = _norm_tokens(line_text)
    if len(line_tokens) < 2:
        return False

    # 1. Exact or normalized substring match against an individual cited snippet
    # (also handles a single snippet wrapped across multiple visual PDF lines)
    if len(line_norm) >= 14:
        for sn in norm_snippets:
            if line_norm in sn or (len(sn) >= 18 and sn in line_norm):
                return True

    # 2. Strong content-token overlap against an individual snippet (never pooled across
    # unrelated snippets, and ignoring stopwords so short filler phrases don't false-match)
    line_content = {t for t in line_tokens if t not in _STOP_WORDS}
    if len(line_content) < 2:
        return False
    for s_set in snippet_token_sets:
        if not s_set:
            continue
        s_content = s_set - _STOP_WORDS
        overlap = len(line_content & s_content)
        if overlap >= 3 and (overlap / len(line_content)) >= 0.60:
            return True

    return False


def highlight_pdf_lines(
    pdf_bytes: bytes,
    snippets: Sequence[str],
    target_pages: Optional[Sequence[int]] = None,
) -> bytes:
    """
    Return a copy of pdf_bytes with /Highlight annotations drawn directly on lines
    matching the given evidence snippets. Never mutates or persists the original file.
    """
    clean_snippets = [s.strip() for s in snippets if s and s.strip()]
    if not pdf_bytes or not clean_snippets:
        return pdf_bytes

    norm_snippets = [_norm_str(s) for s in clean_snippets if _norm_str(s)]
    snippet_token_sets = [set(_norm_tokens(s)) for s in clean_snippets]

    if not norm_snippets:
        return pdf_bytes

    try:
        import pdfplumber
        from PyPDF2 import PdfReader, PdfWriter
        from PyPDF2.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, NumberObject

        page_rects: Dict[int, List[Tuple[float, float, float, float]]] = {}
        page_filter = set(int(p) for p in target_pages if p and int(p) > 0) if target_pages else None

        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for idx, page in enumerate(pdf.pages, start=1):
                if page_filter and idx not in page_filter:
                    continue
                h = float(page.height)
                words = page.extract_words() or []
                lines = _group_words_into_lines(words)
                rects: List[Tuple[float, float, float, float]] = []
                for line_txt, x0, top, x1, bottom in lines:
                    if _line_matches_snippets(line_txt, norm_snippets, snippet_token_sets):
                        # Convert pdfplumber top-down coords to PDF bottom-up coords
                        y0 = max(0.0, h - bottom - 1.0)
                        y1 = min(h, h - top + 1.0)
                        rects.append((max(0.0, x0 - 1.5), y0, x1 + 1.5, y1))
                if rects:
                    page_rects[idx] = rects

        if not page_rects:
            return pdf_bytes

        reader = PdfReader(io.BytesIO(pdf_bytes))
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)

        for page_num, rects in page_rects.items():
            if 1 <= page_num <= len(writer.pages):
                pdf_page = writer.pages[page_num - 1]
                annots = pdf_page.get("/Annots")
                if annots is None:
                    annots = ArrayObject()
                    pdf_page[NameObject("/Annots")] = annots
                for x0, y0, x1, y1 in rects:
                    annot = DictionaryObject({
                        NameObject("/Type"): NameObject("/Annot"),
                        NameObject("/Subtype"): NameObject("/Highlight"),
                        NameObject("/Rect"): ArrayObject([
                            FloatObject(x0), FloatObject(y0), FloatObject(x1), FloatObject(y1)
                        ]),
                        NameObject("/QuadPoints"): ArrayObject([
                            FloatObject(x0), FloatObject(y1),
                            FloatObject(x1), FloatObject(y1),
                            FloatObject(x0), FloatObject(y0),
                            FloatObject(x1), FloatObject(y0),
                        ]),
                        NameObject("/C"): ArrayObject([
                            FloatObject(0.45), FloatObject(0.92), FloatObject(0.60)
                        ]),
                        NameObject("/CA"): FloatObject(0.42),
                        NameObject("/F"): NumberObject(4),
                    })
                    annots.append(annot)

        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()
    except Exception as exc:
        logger.warning(f"[PDF_HIGHLIGHTER] Highlighting failed; returning original PDF: {exc}")
        return pdf_bytes
