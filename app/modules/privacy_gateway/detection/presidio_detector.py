"""Offline Microsoft Presidio + spaCy NER + NER-anchored address & person detector.

CRITICAL SECURITY & NETWORK RULES:
1. Must NEVER perform external network calls (no spaCy downloads, no Presidio
   UrlRecognizer/tldextract DNS fetches).
2. Does NOT rely exclusively on regex for names and physical addresses:
   uses local spaCy NER + Presidio SpacyRecognizer combined with contextual rules.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Dict, List, Optional, Sequence, Tuple

from presidio_analyzer import AnalyzerEngine, RecognizerRegistry
from presidio_analyzer.nlp_engine import NerModelConfiguration, SpacyNlpEngine
from presidio_analyzer.predefined_recognizers import (
    CreditCardRecognizer,
    EmailRecognizer,
    IbanRecognizer,
    PhoneRecognizer,
)
import spacy

from ..exceptions import PrivacyConfigurationError, PrivacyDetectionError
from ..schemas import CanonicalEntityType, EntityDetection
from .base import BaseDetector, get_entity_profile, luhn_checksum_valid

logger = logging.getLogger(__name__)

# Address cues used together with local spaCy NER LOCATION/GPE/FAC spans
_ADDRESS_CUE_RE = re.compile(
    r"(?i)\b(?:street|st|road|rd|avenue|ave|lane|ln|sector|block|phase|layout|nagar|"
    r"colony|apartment|apt|flat|floor|flr|tower|towers|plot|house|bldg|building|marg|"
    r"chowk|enclave|vihar|puram|salai|cross|main|highway|park|residing|address)\b"
)
_POSTAL_CODE_RE = re.compile(r"\b(?:[1-9]\d{5}|\d{5}(?:-\d{4})?)\b")
_STREET_UNIT_PREFIX_RE = re.compile(
    r"(?i)(?:(?:flat|apt|apartment|unit|suite|plot|house|door|bldg|floor|flr|block|sector)\s*#?\s*[a-z0-9\-/]{1,12}[\s,]*|\b\d{1,5}[a-z]?(?:/\d{1,4})?\s+)"
)
_CLUSTER_BARRIER_RE = re.compile(
    r"(?i)(?:[.;\n]|\b(?:or|and|vs|versus)\b|(?:[1-9]\d{5}|\d{5}(?:-\d{4})?)\s+(?:or|and|,)?\s*\d)"
)
_PERSON_LABEL_CTX_RE = re.compile(
    r"(?i)(?:\bmy\s+name\s+is\b|\b(?:customer|patient|employee|applicant|user|client|full|contact)\s+name\s*:?|\bname\s*:|नाम(?:\s+है|\s*:)?)\s+"
    r"([A-Za-z][A-Za-z.'\-]{1,30}(?:\s+[A-Za-z][A-Za-z.'\-]{1,30}){0,3})"
)
# Capitalized proper name immediately following a person role noun or honorific (e.g. "Customer Arun Kumar")
_ROLE_PERSON_CTX_RE = re.compile(
    r"\b(?:Customer|Client|Patient|Employee|Applicant|User|Mr\.?|Mrs\.?|Ms\.?|Dr\.?|Prof\.?)\s+"
    r"([A-Z][A-Za-z.'\-]{1,30}(?:\s+[A-Z][A-Za-z.'\-]{1,30}){1,2})\b"
)
_ORG_SUFFIXES = frozenset(
    {
        "inc",
        "llc",
        "ltd",
        "corp",
        "corporation",
        "gmbh",
        "pvt",
        "limited",
        "bank",
        "technologies",
        "solutions",
        "systems",
        "services",
        "towers",
        "group",
        "holdings",
    }
)
_PERSON_STOPWORDS = frozenset(
    {
        "unknown",
        "anonymous",
        "customer",
        "employee",
        "patient",
        "user",
        "admin",
        "email",
        "phone",
        "address",
        "date",
        "secret",
        "none",
        "null",
        "page",
        "source",
        "cafe",
        "café",
        "naive",
        "naïve",
        "hotel",
        "restaurant",
        "report",
        "invoice",
    }
)
_NAME_PARTICLES = frozenset({"de", "del", "della", "der", "van", "von", "bin", "binti", "al", "la", "le"})


_ENGINE_LOCK = threading.Lock()
_ENGINE_CACHE: Dict[Tuple[str, Tuple[str, ...]], Tuple[object, AnalyzerEngine]] = {}


def _silence_presidio_debug_leaks() -> None:
    """Prevent Presidio internal DEBUG logs from emitting raw token context windows."""
    presidio_logger = logging.getLogger("presidio-analyzer")
    if presidio_logger.level == logging.NOTSET or presidio_logger.level < logging.WARNING:
        presidio_logger.setLevel(logging.WARNING)


def _load_offline_spacy_and_presidio(
    spacy_model_name: str,
    supported_languages: Tuple[str, ...],
) -> Tuple[object, AnalyzerEngine]:
    """Load local spaCy model + strictly offline Presidio AnalyzerEngine once (thread-safe)."""
    _silence_presidio_debug_leaks()
    cache_key = (spacy_model_name, supported_languages)
    cached = _ENGINE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    with _ENGINE_LOCK:
        cached = _ENGINE_CACHE.get(cache_key)
        if cached is not None:
            return cached

        try:
            models_cfg = [{"lang_code": lang, "model_name": spacy_model_name} for lang in supported_languages]
            ner_cfg = NerModelConfiguration(
                labels_to_ignore=[
                    "CARDINAL",
                    "ORDINAL",
                    "MONEY",
                    "PERCENT",
                    "QUANTITY",
                    "TIME",
                    "WORK_OF_ART",
                    "LAW",
                    "LANGUAGE",
                    "PRODUCT",
                    "EVENT",
                    "FAC",
                    "NORP",
                    "NRP",
                ]
            )
            nlp_engine = SpacyNlpEngine(models=models_cfg, ner_model_configuration=ner_cfg)
            nlp_engine.load()

            primary_lang = supported_languages[0]
            nlp_map = getattr(nlp_engine, "nlp", None) or {}
            nlp = nlp_map.get(primary_lang)
            if nlp is None:
                raise PrivacyConfigurationError(
                    f"Required offline spaCy model '{spacy_model_name}' did not register language '{primary_lang}'."
                )

            registry = RecognizerRegistry(supported_languages=list(supported_languages))
            registry.add_nlp_recognizer(nlp_engine=nlp_engine)

            # Explicitly register ONLY offline predefined recognizers (excludes UrlRecognizer/tldextract)
            for recognizer in (
                CreditCardRecognizer(),
                EmailRecognizer(),
                PhoneRecognizer(supported_regions=("IN", "US", "GB")),
                IbanRecognizer(),
            ):
                registry.add_recognizer(recognizer)

            analyzer = AnalyzerEngine(
                nlp_engine=nlp_engine,
                registry=registry,
                supported_languages=list(supported_languages),
            )
            loaded = (nlp, analyzer)
            _ENGINE_CACHE[cache_key] = loaded
            return loaded
        except PrivacyConfigurationError:
            raise
        except Exception as exc:
            raise PrivacyConfigurationError(
                f"Required offline spaCy/Presidio model '{spacy_model_name}' failed to load: {type(exc).__name__}"
            ) from exc


class PresidioDetector(BaseDetector):
    """Offline Microsoft Presidio + spaCy NER hybrid detector."""

    name = "presidio_ner"

    _PRESIDIO_ENTITY_MAP: Dict[str, str] = {
        "PERSON": CanonicalEntityType.PERSON.value,
        "EMAIL_ADDRESS": CanonicalEntityType.EMAIL_ADDRESS.value,
        "PHONE_NUMBER": CanonicalEntityType.PHONE_NUMBER.value,
        "CREDIT_CARD": CanonicalEntityType.CREDIT_CARD.value,
        "IBAN_CODE": CanonicalEntityType.BANK_ACCOUNT.value,
    }

    def __init__(
        self,
        *,
        spacy_model_name: str = "en_core_web_sm",
        supported_languages: Sequence[str] = ("en",),
        presidio_required: bool = True,
    ) -> None:
        self.spacy_model_name = spacy_model_name
        self.supported_languages = tuple(supported_languages) or ("en",)
        self.presidio_required = presidio_required

    def warmup(self) -> None:
        """Eagerly load local spaCy + Presidio engine into process cache."""
        _load_offline_spacy_and_presidio(self.spacy_model_name, self.supported_languages)

    def detect(
        self,
        text: str,
        *,
        enabled_entities: Optional[Sequence[str]] = None,
    ) -> List[EntityDetection]:
        if not text:
            return []

        try:
            nlp, analyzer = _load_offline_spacy_and_presidio(
                self.spacy_model_name,
                self.supported_languages,
            )
        except Exception as exc:
            if self.presidio_required:
                raise PrivacyDetectionError(
                    "Presidio/spaCy offline NER engine unavailable.",
                    detector=self.name,
                ) from exc
            logger.warning("Presidio/spaCy unavailable and not required; skipping NER stage.")
            return []

        enabled_set = set(enabled_entities) if enabled_entities is not None else None

        def is_enabled(entity_type: str) -> bool:
            return enabled_set is None or entity_type in enabled_set

        lang = self.supported_languages[0]
        target_entities: List[str] = ["PERSON", "LOCATION"]
        for p_type, mapped in self._PRESIDIO_ENTITY_MAP.items():
            if p_type not in target_entities and is_enabled(mapped):
                target_entities.append(p_type)
        if not target_entities:
            target_entities = ["PERSON", "LOCATION"]

        chunks: List[Tuple[int, str]] = []
        max_chunk = 3200
        min_split = 1200
        n = len(text)
        if n <= max_chunk:
            chunks.append((0, text))
        else:
            pos = 0
            while pos < n:
                end = min(n, pos + max_chunk)
                if end < n:
                    split_at = -1
                    for sep in ("\n\n", "\n", ". ", "! ", "? "):
                        idx = text.rfind(sep, pos + min_split, end)
                        if idx != -1:
                            split_at = idx + len(sep)
                            break
                    if split_at == -1:
                        ws_idx = text.rfind(" ", pos + min_split, end)
                        if ws_idx != -1:
                            split_at = ws_idx + 1
                    if split_at > pos:
                        end = split_at
                chunks.append((pos, text[pos:end]))
                pos = end

        detections: List[EntityDetection] = []
        for chunk_offset, chunk_text in chunks:
            if not chunk_text or not chunk_text.strip():
                continue
            try:
                # Execute spaCy NLP pipeline ONCE per bounded chunk so LemmaContextAwareEnhancer
                # stays linear in document length instead of O(M * N_tokens).
                nlp_artifacts = analyzer.nlp_engine.process_text(chunk_text, lang)
                presidio_results = analyzer.analyze(
                    text=chunk_text,
                    language=lang,
                    entities=target_entities,
                    nlp_artifacts=nlp_artifacts,
                )
                doc = getattr(nlp_artifacts, "tokens", None)
                if not isinstance(doc, spacy.tokens.Doc):
                    doc = nlp(chunk_text)
            except Exception as exc:
                raise PrivacyDetectionError(
                    f"Offline Presidio/spaCy detection failed: {type(exc).__name__}",
                    detector=self.name,
                ) from exc

            chunk_detections: List[EntityDetection] = []

            # 1. Process direct Presidio entities (PERSON, EMAIL, PHONE, CARD, IBAN)
            for res in presidio_results:
                mapped_type = self._PRESIDIO_ENTITY_MAP.get(res.entity_type)
                if not mapped_type or not is_enabled(mapped_type):
                    continue

                span_text = chunk_text[res.start : res.end]
                cleaned = span_text.strip()
                if not cleaned or res.start >= res.end:
                    continue

                lead_ws = len(span_text) - len(span_text.lstrip())
                trail_ws = len(span_text) - len(span_text.rstrip())
                start = res.start + lead_ws
                end = res.end - trail_ws
                if start >= end:
                    continue
                cleaned = chunk_text[start:end]

                if mapped_type == CanonicalEntityType.PERSON.value:
                    if not self._is_valid_person_span(cleaned, from_unlabeled_ner=True):
                        continue
                elif mapped_type == CanonicalEntityType.CREDIT_CARD.value:
                    digits = re.sub(r"\D", "", cleaned)
                    if not luhn_checksum_valid(digits):
                        continue

                cat, sens, prio, is_secret = get_entity_profile(mapped_type)
                chunk_detections.append(
                    EntityDetection(
                        entity_type=mapped_type,
                        category=cat,
                        sensitivity=sens,
                        start=start + chunk_offset,
                        end=end + chunk_offset,
                        confidence=min(1.0, float(res.score)),
                        source=self.name,
                        is_secret=is_secret,
                        priority=prio,
                        metadata={"presidio_entity": res.entity_type},
                    )
                )

            # 2. Context-assisted PERSON fallback (supports mixed-script & labeled fields)
            if is_enabled(CanonicalEntityType.PERSON.value):
                existing_person_spans = [
                    (d.start - chunk_offset, d.end - chunk_offset)
                    for d in chunk_detections
                    if d.entity_type == CanonicalEntityType.PERSON.value
                ]
                for pdet in self._detect_labeled_person_with_nlp(chunk_text, doc, existing_person_spans):
                    chunk_detections.append(
                        pdet.model_copy(
                            update={
                                "start": pdet.start + chunk_offset,
                                "end": pdet.end + chunk_offset,
                            }
                        )
                    )

            # 3. NER-anchored Physical Address assembly using spaCy GPE/LOC/FAC + address cues
            if is_enabled(CanonicalEntityType.PHYSICAL_ADDRESS.value):
                for adet in self._detect_ner_anchored_addresses(chunk_text, doc, presidio_results):
                    chunk_detections.append(
                        adet.model_copy(
                            update={
                                "start": adet.start + chunk_offset,
                                "end": adet.end + chunk_offset,
                            }
                        )
                    )

            detections.extend(chunk_detections)

        return detections

    def _is_valid_person_span(self, candidate: str, *, from_unlabeled_ner: bool = False) -> bool:
        stripped = candidate.strip()
        if len(stripped) < 2 or len(stripped) > 80:
            return False
        if any(ch.isdigit() for ch in stripped) or "@" in stripped or "://" in stripped:
            return False
        raw_tokens = [t.strip(".,") for t in stripped.split() if t.strip(".,")]
        if not raw_tokens:
            return False
        lowered_tokens = [t.lower() for t in raw_tokens]
        if any(t in _PERSON_STOPWORDS for t in lowered_tokens):
            return False
        if from_unlabeled_ner:
            # Guard small English NER against tagging random lowercase adjectives/nouns ("Café naïve")
            last_tok = raw_tokens[-1]
            if last_tok.islower() and last_tok.lower() not in _NAME_PARTICLES:
                return False
            if len(raw_tokens) == 1 and stripped.islower() and len(stripped) < 4:
                return False
        return True

    def _detect_labeled_person_with_nlp(
        self,
        text: str,
        doc: object,
        existing_spans: List[Tuple[int, int]],
    ) -> List[EntityDetection]:
        out: List[EntityDetection] = []
        stop_pos = {"VERB", "AUX", "ADP", "CCONJ", "SCONJ", "PUNCT", "NUM"}

        for m in _PERSON_LABEL_CTX_RE.finditer(text):
            raw_start, raw_end = m.start(1), m.end(1)
            trimmed_end = raw_start
            for tok in doc:  # type: ignore[attr-defined]
                if tok.idx >= raw_start and (tok.idx + len(tok.text)) <= raw_end:
                    if tok.text.lower() in {"and", "or", "is", "at", "from", "with", "email", "phone"}:
                        break
                    if tok.pos_ in stop_pos and tok.text not in {".", "-"}:
                        break
                    trimmed_end = tok.idx + len(tok.text)

            if trimmed_end <= raw_start:
                continue
            cand = text[raw_start:trimmed_end].strip()
            if not self._is_valid_person_span(cand, from_unlabeled_ner=False):
                continue
            if any(not (trimmed_end <= s or raw_start >= e) for s, e in existing_spans):
                continue

            cat, sens, prio, is_secret = get_entity_profile(CanonicalEntityType.PERSON.value)
            out.append(
                EntityDetection(
                    entity_type=CanonicalEntityType.PERSON.value,
                    category=cat,
                    sensitivity=sens,
                    start=raw_start,
                    end=raw_start + len(cand),
                    confidence=0.82,
                    source="presidio_ner+context_label",
                    is_secret=is_secret,
                    priority=prio,
                    metadata={"context_boosted": True},
                )
            )
            existing_spans.append((raw_start, raw_start + len(cand)))

        for m in _ROLE_PERSON_CTX_RE.finditer(text):
            raw_start, raw_end = m.start(1), m.end(1)
            cand = text[raw_start:raw_end].strip()
            words = [w.lower().strip(".,") for w in cand.split()]
            if not cand or any(w in _ORG_SUFFIXES for w in words):
                continue
            if not self._is_valid_person_span(cand, from_unlabeled_ner=False):
                continue
            if any(not (raw_end <= s or raw_start >= e) for s, e in existing_spans):
                continue
            cat, sens, prio, is_secret = get_entity_profile(CanonicalEntityType.PERSON.value)
            out.append(
                EntityDetection(
                    entity_type=CanonicalEntityType.PERSON.value,
                    category=cat,
                    sensitivity=sens,
                    start=raw_start,
                    end=raw_end,
                    confidence=0.80,
                    source="presidio_ner+role_context",
                    is_secret=is_secret,
                    priority=prio,
                    metadata={"context_boosted": True},
                )
            )
            existing_spans.append((raw_start, raw_end))
        return out

    def _detect_ner_anchored_addresses(
        self,
        text: str,
        doc: object,
        presidio_results: Sequence[object],
    ) -> List[EntityDetection]:
        """Assemble full PHYSICAL_ADDRESS spans anchored on NER entities + address cues/postal codes."""
        loc_spans: List[Tuple[int, int]] = []
        segment_ner_spans: List[Tuple[int, int]] = []
        for ent in getattr(doc, "ents", ()):
            segment_ner_spans.append((ent.start_char, ent.end_char))
            if ent.label_ in ("GPE", "LOC", "FAC"):
                loc_spans.append((ent.start_char, ent.end_char))
        for res in presidio_results:
            if getattr(res, "entity_type", "") == "LOCATION":
                loc_spans.append((res.start, res.end))

        # Supplement anchors when small English NER mislabels foreign cities/states as ORG/PERSON
        # right before a postal code inside a structural street/flat address phrase.
        for line_offset, line in self._iter_lines_with_offsets(text):
            if _ADDRESS_CUE_RE.search(line):
                for pm in _POSTAL_CODE_RE.finditer(line):
                    p_start = line_offset + pm.start()
                    p_end = line_offset + pm.end()
                    # Check if comma-separated NER tokens precede this postal code
                    left_ctx = text[max(line_offset, p_start - 70) : p_start]
                    if "," in left_ctx:
                        nearby_ner = [
                            (s, e)
                            for s, e in segment_ner_spans
                            if line_offset <= s < p_end and e <= p_end and (p_start - min(e, p_start)) <= 40
                        ]
                        if nearby_ner:
                            loc_spans.extend(nearby_ner)
                        else:
                            loc_spans.append((p_start, p_end))

        if not loc_spans:
            return []

        results: List[EntityDetection] = []
        for line_start, line in self._iter_lines_with_offsets(text):
            line_end = line_start + len(line)
            line_locs = [(s, e) for s, e in loc_spans if s >= line_start and e <= line_end]
            if line_locs:
                results.extend(self._extract_address_spans_in_segment(text, line_start, line_end, line_locs))

        return results

    @staticmethod
    def _iter_lines_with_offsets(text: str) -> List[Tuple[int, str]]:
        out: List[Tuple[int, str]] = []
        offset = 0
        for line in text.splitlines(keepends=True):
            out.append((offset, line))
            offset += len(line)
        if not out and text:
            out.append((0, text))
        return out

    def _cluster_locations(
        self,
        text: str,
        line_locs: List[Tuple[int, int]],
    ) -> List[List[Tuple[int, int]]]:
        """Group location spans on the same line that belong to the same physical address."""
        sorted_locs = sorted(set(line_locs))
        clusters: List[List[Tuple[int, int]]] = [[sorted_locs[0]]]
        for span in sorted_locs[1:]:
            prev_end = clusters[-1][-1][1]
            cur_start = span[0]
            gap_text = text[prev_end:cur_start] if cur_start >= prev_end else ""
            if (cur_start - prev_end) <= 45 and not _CLUSTER_BARRIER_RE.search(gap_text):
                clusters[-1].append(span)
            else:
                clusters.append([span])
        return clusters

    def _extract_address_spans_in_segment(
        self,
        text: str,
        seg_start: int,
        seg_end: int,
        line_locs: List[Tuple[int, int]],
    ) -> List[EntityDetection]:
        segment = text[seg_start:seg_end]
        has_cue = bool(_ADDRESS_CUE_RE.search(segment))
        postal_matches = [
            (seg_start + pm.start(), seg_start + pm.end()) for pm in _POSTAL_CODE_RE.finditer(segment)
        ]
        if not has_cue and not postal_matches:
            return []

        out: List[EntityDetection] = []
        clusters = self._cluster_locations(text, line_locs)
        prev_cluster_limit = seg_start

        for idx, cluster in enumerate(clusters):
            first_loc_start = cluster[0][0]
            last_loc_end = max(e for _, e in cluster)

            # Upper boundary is right before the next cluster (or segment end)
            next_loc_start = clusters[idx + 1][0][0] if idx + 1 < len(clusters) else seg_end

            cand_end = last_loc_end
            for p_abs_start, p_abs_end in postal_matches:
                if 0 <= p_abs_start - last_loc_end <= 25 and p_abs_end <= next_loc_start:
                    cand_end = max(cand_end, p_abs_end)

            # Look left ONLY within `[prev_cluster_limit : first_loc_start]`
            left_slice = text[prev_cluster_limit:first_loc_start]
            prefix_matches = list(
                re.finditer(
                    r"(?i)(?:\b(?:address|residence|location)\s*:|\b(?:lives|residing|located|staying)\s+at\s+|\bship\s+to\s+)",
                    left_slice,
                )
            )
            barrier_matches = list(
                re.finditer(
                    r"(?i)(?:[.;\n]|\b(?:or|and|is|at|from|near|to)\b)\s+",
                    left_slice,
                )
            )

            anchor_offset = 0
            if prefix_matches:
                anchor_offset = max(anchor_offset, prefix_matches[-1].end())
            if barrier_matches:
                anchor_offset = max(anchor_offset, barrier_matches[-1].end())

            tail_after_barrier = left_slice[anchor_offset:]
            unit_matches = list(_STREET_UNIT_PREFIX_RE.finditer(tail_after_barrier))
            if anchor_offset > 0:
                cand_start = prev_cluster_limit + anchor_offset
            elif unit_matches:
                cand_start = prev_cluster_limit + anchor_offset + unit_matches[0].start()
            else:
                cand_start = first_loc_start

            raw_addr = text[cand_start:cand_end]
            lead = len(raw_addr) - len(raw_addr.lstrip(" ,:-"))
            trail = len(raw_addr) - len(raw_addr.rstrip(" .,;\r\n"))
            final_start = cand_start + lead
            final_end = cand_end - trail
            prev_cluster_limit = max(prev_cluster_limit, final_end)

            if final_end - final_start < 8:
                continue

            final_str = text[final_start:final_end]
            if not (_ADDRESS_CUE_RE.search(final_str) or (_POSTAL_CODE_RE.search(final_str) and "," in final_str)):
                continue

            cat, sens, prio, is_secret = get_entity_profile(CanonicalEntityType.PHYSICAL_ADDRESS.value)
            score = 0.86 if (_ADDRESS_CUE_RE.search(final_str) and _POSTAL_CODE_RE.search(final_str)) else 0.78
            out.append(
                EntityDetection(
                    entity_type=CanonicalEntityType.PHYSICAL_ADDRESS.value,
                    category=cat,
                    sensitivity=sens,
                    start=final_start,
                    end=final_end,
                    confidence=score,
                    source="presidio_ner+address_context",
                    is_secret=is_secret,
                    priority=prio,
                    metadata={"ner_location_count": len(cluster)},
                )
            )

        return out
