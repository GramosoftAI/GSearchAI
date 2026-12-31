import re
import os
import logging
from typing import List, Dict, Any, Optional, Tuple

logger = logging.getLogger(__name__)

STOP_WORDS = {
    'the', 'a', 'an', 'and', 'or', 'in', 'on', 'at', 'to', 'for', 'of', 'with', 'by', 'from',
    'is', 'was', 'were', 'are', 'it', 'this', 'that', 'these', 'those', 'be', 'been', 'has', 'have',
    'had', 'do', 'does', 'did', 'but', 'if', 'as', 'what', 'which', 'who', 'when', 'where', 'why', 'how',
    'so', 'than', 'then', 'too', 'very', 'can', 'will', 'just', 'should', 'now', 'also', 'such', 'into',
    'its', 'their', 'they', 'them', 'there', 'here', 'more', 'most', 'some', 'any', 'all', 'both', 'each',
    'include', 'includes', 'including', 'following', 'follow', 'arising', 'many', 'advantages'
}

_HEADER_LINE_RE = re.compile(
    r'^(?:Topic|Section|Source File|Document(?:\s+[^:]+)?):\s*.*$',
    re.IGNORECASE,
)
_LIST_PREFIX_RE = re.compile(r'^\s*(?:\d{1,3}[.)]|[-*•])\s+')
_ABBREV_DOT_RE = re.compile(
    r'\b(Rs|No|Nos|Dr|Mr|Mrs|Ms|St|Sr|Jr|Prof|vs|etc|approx|fig|rev|ref|inc|ltd|corp|dept|p\.m|a\.m|e\.g|i\.e)\.\s+',
    re.IGNORECASE,
)
_STANDALONE_NUM_RE = re.compile(r'(?<![a-zA-Z])\d+(?:[.,]\d+)?(?![a-zA-Z])')


def _split_sentences(text: str, min_len: int = 1) -> List[str]:
    """Split text into sentences without breaking common abbreviations such as Rs. or No."""
    if not text:
        return []
    masked = _ABBREV_DOT_RE.sub(lambda m: f"{m.group(1)}\x00 ", text)
    parts = re.split(r'(?<=[.!?])\s+', masked)
    return [p.replace('\x00', '.').strip() for p in parts if len(p.strip()) >= min_len]


def _clean_unit_text(text: str) -> str:
    """Strip chunk metadata headers, markdown emphasis, table pipes, and list prefixes."""
    if not text:
        return ""
    cleaned_lines = []
    for raw_line in text.splitlines():
        s = raw_line.strip()
        if not s or s == "---" or _HEADER_LINE_RE.match(s):
            continue
        # Skip markdown table divider rows such as |---|---|
        if "|" in s and all(c in "|-: " for c in s):
            continue
        if s.startswith("|") or s.endswith("|") or "|" in s:
            cells = [c.strip() for c in s.strip("|").split("|") if c.strip()]
            s = " ".join(cells)
            if not s:
                continue
        cleaned_lines.append(s)
    joined = " ".join(cleaned_lines).strip()
    joined = re.sub(r'</?(?:b|i|u|em|strong|span|code|br)\b[^>]*>', '', joined, flags=re.IGNORECASE)
    joined = re.sub(r'\*\*([^*]+)\*\*', r'\1', joined)
    joined = re.sub(r'__([^_]+)__', r'\1', joined)
    joined = _LIST_PREFIX_RE.sub('', joined).strip()
    return joined


def _normalize_for_substring(text: str) -> str:
    """Normalize whitespace and slash/punctuation spacing for substring checks."""
    s = _clean_unit_text(text).lower()
    s = re.sub(r'\s*/\s*', '/', s)
    s = re.sub(r'[^a-z0-9/\s]+', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def _tokenize_content(text: str) -> List[str]:
    """Tokenize into lowercase non-stopword content tokens (splitting slashes/hyphens)."""
    raw = re.findall(r'[a-zA-Z0-9]+', (text or "").lower())
    return [t for t in raw if (len(t) >= 2 and t not in STOP_WORDS)]


def _extract_bigrams(tokens: List[str]) -> set:
    if len(tokens) < 2:
        return set()
    return {(tokens[i], tokens[i + 1]) for i in range(len(tokens) - 1)}


def _split_answer_units(answer: str) -> List[str]:
    """Split an answer into individual bullet/sentence units for attribution."""
    units: List[str] = []
    for raw_line in (answer or "").splitlines():
        cleaned = _clean_unit_text(raw_line)
        if len(cleaned) < 4:
            continue
        sents = _split_sentences(cleaned, min_len=6)
        if sents:
            units.extend(sents)
        else:
            units.append(cleaned)
    return units


def _compute_unit_coverages(answer_units: List[str], chunk_text: str) -> Tuple[List[float], List[bool]]:
    """Compute per-answer-unit coverage score and whether the chunk meaningfully covers each unit."""
    c_tokens_list = _tokenize_content(_clean_unit_text(chunk_text))
    c_tokens = set(c_tokens_list)
    c_bigrams = _extract_bigrams(c_tokens_list)
    scores: List[float] = []
    meaningful: List[bool] = []
    for au in answer_units:
        a_tokens = _tokenize_content(au)
        a_set = set(a_tokens)
        if not a_set:
            scores.append(0.0)
            meaningful.append(False)
            continue
        a_bigrams = _extract_bigrams(a_tokens)
        overlap = len(a_set & c_tokens)
        recall = overlap / len(a_set)
        bigram_hits = len(a_bigrams & c_bigrams)
        scores.append(recall + 0.15 * bigram_hits)
        meaningful.append((overlap >= 2 and recall >= 0.35) or (len(a_set) <= 3 and overlap >= 1 and recall >= 0.65))
    return scores, meaningful


def _is_refusal_answer(answer: str) -> bool:
    if not answer:
        return False
    low = answer.lower()
    markers = (
        "couldn't find",
        "could not find",
        "don't have information",
        "do not have information",
        "don't have enough",
        "do not have enough",
        "in my current knowledge base",
        "not in my current knowledge base",
        "not mentioned in the provided",
        "no relevant information",
        "no information about",
        "not available in the provided",
        "unable to find",
    )
    return any(m in low for m in markers)


def clean_display_name(raw_source: str, url: str = "", chunk_id: str = "") -> str:
    """Extracts a clean, human-readable document or source name."""
    if url and url.startswith("http"):
        return url
    if raw_source:
        name = os.path.basename(str(raw_source))
        if name.startswith("PDF: "):
            name = name[5:]
        elif name.startswith("Spreadsheet: "):
            name = name[13:]
        return name
    return f"Document Chunk {chunk_id[:8]}" if chunk_id else "Reference Source"


def extract_citation_evidence(
    chunk_text: str,
    answer: str = "",
    query: str = "",
    chunk_index: int = 0,
    default_page: int = 1
) -> Dict[str, Any]:
    """
    Identifies precise context-level traceability for a chunk:
    1. Scans all paragraphs and units (sentences/list items) across the chunk.
    2. When `answer` is provided, grounds strictly against `answer` (preventing
       query-keyword false positives on unused sections).
    3. Captures ALL matched supporting units (e.g. multi-item bullet/numbered lists)
       along with exact 1-based line bounds and a grounding score.
    """
    if not chunk_text or not chunk_text.strip():
        return {
            "paragraph": 1,
            "paragraph_number": 1,
            "para_in_chunk": 1,
            "line_start": 1,
            "line_end": 1,
            "supporting_text": "",
            "supporting_snippets": [],
            "snippet": "",
            "matched_count": 0,
            "grounding_score": 0.0,
            "covered_answer_tokens": set(),
            "covered_answer_bigrams": set(),
        }

    lines = chunk_text.splitlines()
    raw_paras = [p.strip() for p in re.split(r'\n\s*\n', chunk_text) if p.strip()]
    if not raw_paras:
        raw_paras = [chunk_text.strip()]

    has_answer = bool(answer and answer.strip() and not _is_refusal_answer(answer))
    reference_text = answer.strip() if has_answer else (query or "").strip()
    ref_tokens_list = _tokenize_content(reference_text)
    ref_token_set = set(ref_tokens_list)
    ref_bigrams = _extract_bigrams(ref_tokens_list)
    ref_norm_substr = _normalize_for_substring(reference_text)
    ref_num_set = set(_STANDALONE_NUM_RE.findall(reference_text))

    # Build candidate units across ALL non-header paragraphs in the chunk
    candidate_units: List[Dict[str, Any]] = []
    for p_idx, para in enumerate(raw_paras):
        para_clean = _clean_unit_text(para)
        if not para_clean:
            continue

        para_lines = [l.strip() for l in para.splitlines() if l.strip() and not _HEADER_LINE_RE.match(l.strip()) and l.strip() != "---"]
        is_table_para = any("|" in l for l in para_lines)
        is_list_or_structured = (
            is_table_para
            or (
                len(para_lines) > 1
                and (
                    any(_LIST_PREFIX_RE.match(l) for l in para_lines)
                    or (any(':' in l for l in para_lines) and para_clean.count('.') <= 2)
                )
            )
        )

        if is_list_or_structured:
            raw_units = [
                l for l in para_lines
                if not ("|" in l and all(ch in "|-: " for ch in l))
            ]
        else:
            raw_units = _split_sentences(para_clean, min_len=9)
            if not raw_units:
                raw_units = [para_clean]

        for u_raw in raw_units:
            u_clean = _clean_unit_text(u_raw)
            if len(u_clean) < 4:
                continue
            u_tokens = _tokenize_content(u_clean)
            u_set = set(u_tokens)
            u_bigrams = _extract_bigrams(u_tokens)

            overlap_tokens = u_set & ref_token_set
            overlap_bigrams = u_bigrams & ref_bigrams
            token_recall = len(overlap_tokens) / max(1, len(u_set))
            u_norm = _normalize_for_substring(u_clean)
            exact_match = len(u_norm) >= 12 and u_norm in ref_norm_substr

            if has_answer:
                is_matched = (
                    exact_match
                    or (len(overlap_bigrams) >= 1 and len(overlap_tokens) >= 2)
                    or (len(overlap_tokens) >= 3 and token_recall >= 0.40)
                    or (len(u_set) <= 3 and len(overlap_tokens) >= 1 and token_recall >= 0.65)
                )
                # Enforce numeric consistency on structured table rows / numeric units
                # so distinct rows sharing grade/label tokens (e.g. Rs. 240/360 vs Rs. 150/225) do not cross-match.
                if is_matched and not exact_match and ("|" in u_raw or is_table_para) and ref_num_set:
                    u_nums = set(_STANDALONE_NUM_RE.findall(u_clean))
                    if u_nums:
                        matched_nums = len(u_nums & ref_num_set)
                        required_nums = 2 if len(u_nums) >= 2 else 1
                        if matched_nums < required_nums or (matched_nums / len(u_nums)) < 0.5:
                            is_matched = False
            else:
                is_matched = len(overlap_tokens) >= 1

            # Score combines bigram precision, exact phrase bonus, and token coverage
            unit_score = (
                (10.0 if exact_match else 0.0)
                + (len(overlap_bigrams) * 3.0)
                + (len(overlap_tokens) * 1.0)
                + (token_recall * 2.0)
            )

            candidate_units.append({
                "para_idx": p_idx,
                "raw": u_raw,
                "clean": u_clean,
                "overlap_tokens": overlap_tokens,
                "overlap_bigrams": overlap_bigrams,
                "token_recall": token_recall,
                "exact_match": exact_match,
                "is_matched": is_matched,
                "score": unit_score,
            })

    matched_units = [u for u in candidate_units if u["is_matched"]]

    # Aggregate paragraph scores and overall chunk grounding score
    para_scores: Dict[int, float] = {}
    for u in (matched_units if matched_units else candidate_units):
        para_scores[u["para_idx"]] = para_scores.get(u["para_idx"], 0.0) + u["score"]

    if para_scores:
        best_p_idx = max(para_scores.keys(), key=lambda idx: para_scores[idx])
    else:
        best_p_idx = 0

    supporting_snippets: List[str] = []
    seen_snips = set()
    for u in matched_units:
        snip = u["clean"]
        if snip and snip not in seen_snips:
            seen_snips.add(snip)
            supporting_snippets.append(snip)

    if matched_units:
        clean_supporting_text = "\n".join(supporting_snippets)
        covered_tokens = set().union(*(u["overlap_tokens"] for u in matched_units))
        covered_bigrams = set().union(*(u["overlap_bigrams"] for u in matched_units))
        grounding_score = sum(u["score"] for u in matched_units)
    elif has_answer:
        # Answer was provided and NO unit in this chunk grounded the answer
        clean_supporting_text = ""
        covered_tokens = set()
        covered_bigrams = set()
        grounding_score = 0.0
    else:
        # Query-only fallback (pre-answer metadata)
        fallback = candidate_units[0]["clean"] if candidate_units else _clean_unit_text(raw_paras[0])
        clean_supporting_text = fallback
        if fallback:
            supporting_snippets = [fallback]
        covered_tokens = set()
        covered_bigrams = set()
        grounding_score = 0.0

    # 3. Line Number Pinpointing (1-based index)
    line_start = 1
    line_end = 1
    if supporting_snippets:
        norm_snips = [_normalize_for_substring(s) for s in supporting_snippets if _normalize_for_substring(s)]
        snip_token_sets = [set(_tokenize_content(s)) for s in supporting_snippets]
        matched_line_indices = []
        for l_idx, line in enumerate(lines):
            raw_l = line.strip()
            if not raw_l or _HEADER_LINE_RE.match(raw_l):
                continue
            l_norm = _normalize_for_substring(raw_l)
            if not l_norm:
                continue
            l_toks = set(_tokenize_content(raw_l))
            if len(l_norm) >= 12 and any(l_norm in sn or (len(sn) >= 16 and sn in l_norm) for sn in norm_snips):
                matched_line_indices.append(l_idx + 1)
                continue
            if l_toks and any(
                (len(l_toks & s_toks) >= 2 and (len(l_toks & s_toks) / len(l_toks)) >= 0.60)
                for s_toks in snip_token_sets
                if s_toks
            ):
                matched_line_indices.append(l_idx + 1)
        if matched_line_indices:
            line_start = matched_line_indices[0]
            line_end = matched_line_indices[-1]

    global_para_num = (chunk_index * 2) + best_p_idx + 1

    return {
        "paragraph": global_para_num,
        "paragraph_number": global_para_num,
        "para_in_chunk": best_p_idx + 1,
        "line_start": line_start,
        "line_end": line_end,
        "supporting_text": clean_supporting_text,
        "supporting_snippets": supporting_snippets,
        "snippet": clean_supporting_text[:300],
        "matched_count": len(matched_units),
        "grounding_score": grounding_score,
        "covered_answer_tokens": covered_tokens,
        "covered_answer_bigrams": covered_bigrams,
    }


def enrich_chunk_citations(
    chunks: List[Any],
    answer: str = "",
    query: str = ""
) -> List[Dict[str, Any]]:
    """
    Transforms retrieved chunks into rich context-level citation objects with:
    - paragraph
    - lines (line_start, line_end)
    - text (supporting_text, snippet, full chunk text)
    - metadata (page, section, score, source name, kb_id)

    When `answer` is provided and substantive, filters out tangential/ungrounded
    chunks that did not actually support the generated answer.
    """
    raw_entries: List[Dict[str, Any]] = []
    seen_chunk_ids = set()

    for idx, c in enumerate(chunks or []):
        chunk_id = str(getattr(c, "chunk_id", f"chunk_{idx}"))
        if chunk_id in seen_chunk_ids:
            continue
        seen_chunk_ids.add(chunk_id)

        prov = getattr(c, "provenance_metadata", {}) or {}
        raw_source = (
            getattr(c, "source", "")
            or prov.get("source", "")
            or getattr(c, "metadata", {}).get("source", "")
            or ""
        )
        url = (
            prov.get("url", "")
            or prov.get("source_url", "")
            or getattr(c, "metadata", {}).get("url", "")
            or getattr(c, "metadata", {}).get("source_url", "")
            or ""
        )
        c_kb_id = str(getattr(c, "kb_id", "") or prov.get("kb_id", ""))

        clean_name = clean_display_name(raw_source, url, chunk_id)
        if getattr(c, "is_stitched_neighbor", False):
            clean_name = f"{clean_name} (Neighbor Context)"

        chunk_text = getattr(c, "text", "") or ""
        c_pos = getattr(c, "position", 0) or idx
        page_num = (
            prov.get("page_number")
            or prov.get("page")
            or getattr(c, "page", None)
            or 1
        )
        section_name = (
            getattr(c, "section", "")
            or prov.get("section", "")
            or prov.get("project_name", "")
            or ""
        )

        evidence = extract_citation_evidence(
            chunk_text=chunk_text,
            answer=answer,
            query=query,
            chunk_index=int(c_pos),
            default_page=int(page_num) if isinstance(page_num, int) else 1
        )

        score_val = round(
            float(
                getattr(c, "final_relevance_score", 0.0)
                or getattr(c, "hybrid_score", 0.0)
                or 0.0
            ),
            3
        )

        raw_entries.append({
            "citation": {
                "id": chunk_id,
                "chunk_id": chunk_id,
                "source": clean_name,
                "name": clean_name,
                "kb_id": c_kb_id,
                "score": score_val,
                "position": c_pos,
                "section": section_name,
                "page": int(page_num) if isinstance(page_num, (int, str)) and str(page_num).isdigit() else 1,
                "paragraph": evidence["paragraph"],
                "paragraph_number": evidence["paragraph_number"],
                "line_start": evidence["line_start"],
                "line_end": evidence["line_end"],
                "supporting_text": evidence["supporting_text"],
                "supporting_snippets": evidence.get("supporting_snippets", []),
                "snippet": evidence["snippet"],
                "text": chunk_text,
                "s3_path": getattr(c, "s3_path", None) or prov.get("s3_path"),
                "content_type": getattr(c, "content_type", "original"),
                "reason": getattr(c, "reason", "RELEVANT_CONTEXT")
            },
            "evidence": evidence,
        })

    has_answer = bool(answer and answer.strip() and not _is_refusal_answer(answer))
    if not has_answer or not raw_entries:
        return [entry["citation"] for entry in raw_entries]

    # Filter to chunks that genuinely support the generated answer
    grounded = [e for e in raw_entries if e["evidence"]["matched_count"] > 0 and e["evidence"]["grounding_score"] > 0]
    if not grounded:
        # Safety fallback if answer was heavily paraphrased: keep top chunk only
        return [raw_entries[0]["citation"]]

    # Prune tangential/incidental overlaps using Marginal Answer-Sentence Attribution:
    # a secondary chunk is only kept if it meaningfully improves coverage of at least
    # one answer sentence/bullet AND contributes >= 2 genuinely new uncovered answer tokens.
    grounded_sorted = sorted(
        grounded,
        key=lambda e: (e["evidence"]["grounding_score"], e["citation"]["score"]),
        reverse=True,
    )
    answer_units = _split_answer_units(answer)
    best_unit_cov = [0.0] * len(answer_units)
    covered_tokens_so_far = set()
    selected: List[Dict[str, Any]] = []

    for entry in grounded_sorted:
        ev = entry["evidence"]
        new_tokens = ev["covered_answer_tokens"] - covered_tokens_so_far
        unit_covs, unit_meaningful = _compute_unit_coverages(answer_units, entry["citation"]["text"])

        if selected:
            if len(new_tokens) < 2:
                continue
            improves_any_unit = any(
                unit_meaningful[i]
                and (
                    unit_covs[i] > best_unit_cov[i] + 0.05
                    or (best_unit_cov[i] < 0.45 and unit_covs[i] >= 0.40)
                )
                for i in range(len(answer_units))
            )
            if not improves_any_unit:
                continue

        selected.append(entry["citation"])
        covered_tokens_so_far |= ev["covered_answer_tokens"]
        for i in range(len(answer_units)):
            if unit_covs[i] > best_unit_cov[i]:
                best_unit_cov[i] = unit_covs[i]

    return selected if selected else [grounded_sorted[0]["citation"]]
