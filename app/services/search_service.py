"""Boolean, natural-language, and controlled-vocabulary-aware search parser for objects."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from sqlalchemy import String, and_, cast, exists, func, not_, or_, select
from sqlalchemy.orm import Session

from app.models import (
    Client,
    CollectionObject,
    ConditionReport,
    CustodyReceipt,
    CustomFieldValue,
    Location,
    TreatmentRecord,
    Vocabulary,
    VocabularyTerm,
)

CUSTOM_FIELD_PREFIX = "custom:"

# Field prefix aliases accepted in the search box (e.g. `type:quilt`, `client:"smith"`, `loc:"vault b"`).
_FIELD_ALIASES: dict[str, str] = {
    "type": "object_type",
    "object_type": "object_type",
    "category": "object_type",
    "title": "title",
    "maker": "maker",
    "artist": "maker",
    "creator": "maker",
    "client": "client",
    "client_ref": "client_reference",
    "ref": "client_reference",
    "medium": "medium",
    "material": "medium",
    "materials": "medium",
    "keyword": "keywords",
    "keywords": "keywords",
    "tag": "keywords",
    "tags": "keywords",
    "status": "status",
    "condition": "condition",
    "location": "location",
    "loc": "location",
    "accession": "accession_number",
    "acc": "accession_number",
    "job": "accession_number",
    "credit": "credit_line",
    "credit_line": "credit_line",
    "date": "date",
    "year": "date",
}

_STOP_WORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "of",
        "from",
        "made",
        "with",
        "that",
        "are",
        "is",
        "in",
        "for",
        "by",
        "all",
        "objects",
        "items",
        "records",
        "pieces",
    }
)

_LEADING_FILLER_RE = re.compile(
    r"^\s*(?:show\s+me|find\s+me|list\s+all|show\s+all|find\s+all|search\s+for|show|find|list)\b\s*",
    re.IGNORECASE,
)

# Natural-language date patterns (applied only to unquoted segments).
_DATE_BETWEEN_RE = re.compile(
    r"\b(?:from|between)\s+(\d{3,4})\s+(?:to|and|-|–|\.\.)\s+(\d{3,4})\b",
    re.IGNORECASE,
)
_DATE_RANGE_RE = re.compile(r"\b(\d{4})\s*(?:\.\.|-|–)\s*(\d{4})\b")
_DATE_DECADE_RE = re.compile(r"\b(?:the\s+)?(\d{3}0)s\b", re.IGNORECASE)
_DATE_CENTURY_RE = re.compile(r"\b(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)\s+century\b", re.IGNORECASE)
_DATE_BEFORE_RE = re.compile(r"\b(?:before|earlier\s+than|pre-?)\s*(\d{4})\b", re.IGNORECASE)
_DATE_AFTER_RE = re.compile(r"\b(?:after|since|later\s+than|post-?)\s*(\d{4})\b", re.IGNORECASE)

_STATUS_PHRASES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(not\s+)?intake(?:\s*/\s*pending)?\b", re.IGNORECASE), "Intake / Pending"),
    (re.compile(r"\b(not\s+)?in\s+examination\b", re.IGNORECASE), "In examination"),
    (re.compile(r"\b(not\s+)?proposal\s+sent\b", re.IGNORECASE), "Proposal sent"),
    (re.compile(r"\b(not\s+)?in\s+treatment\b", re.IGNORECASE), "In treatment"),
    (re.compile(r"\b(not\s+)?ready\s+for\s+pickup\b", re.IGNORECASE), "Ready for pickup"),
    (re.compile(r"\b(not\s+)?(?:completed|returned)(?:\s*/\s*returned)?\b", re.IGNORECASE), "Completed / Returned"),
]
_CONSERVATION_RE = re.compile(
    r"\b(not\s+)?(?:needs?\s+conservation|conservation\s+needed|requiring\s+conservation)\b",
    re.IGNORECASE,
)


@dataclass
class VocabExpansion:
    """Result of expanding a search token via enabled Controlled Vocabularies."""

    canonical_terms: list[str] = field(default_factory=list)
    linked_custom_field_ids: set[int] = field(default_factory=set)
    chip_note: str | None = None


@dataclass
class ParsedSearch:
    """Compiled search SQL clause plus human-readable interpretation chips."""

    clause: Any | None
    chips: list[dict[str, str]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Controlled Vocabulary Expansion (Synonyms + Broader -> Narrower Hierarchy)
# ---------------------------------------------------------------------------


def expand_vocabulary_term(
    db: Session,
    raw_term: str,
    *,
    target_field: str | None = None,
) -> VocabExpansion:
    """Expand a search term using active vocabulary synonyms and parent->child hierarchies."""
    clean = (raw_term or "").strip().lower()
    if len(clean) < 2:
        return VocabExpansion()

    stmt = (
        select(VocabularyTerm, Vocabulary)
        .join(Vocabulary, Vocabulary.id == VocabularyTerm.vocabulary_id)
        .where(VocabularyTerm.is_active.is_(True))
    )
    if target_field:
        stmt = stmt.where(Vocabulary.target_field == target_field)
    rows = db.execute(stmt).all()
    if not rows:
        return VocabExpansion()

    # Build per-vocabulary hierarchy maps for descendant expansion
    children_by_parent: dict[int, list[VocabularyTerm]] = {}
    vocab_by_term_id: dict[int, Vocabulary] = {}
    for term_obj, vocab_obj in rows:
        vocab_by_term_id[term_obj.id] = vocab_obj
        if term_obj.parent_id is not None:
            children_by_parent.setdefault(term_obj.parent_id, []).append(term_obj)

    matched_terms: list[VocabularyTerm] = []
    synonym_hits: list[str] = []

    for term_obj, _vocab_obj in rows:
        t_low = term_obj.term.lower()
        syns = [s.strip().lower() for s in (term_obj.synonyms or "").split(",") if s.strip()]
        code_low = (term_obj.code or "").strip().lower()

        if t_low == clean or (code_low and code_low == clean):
            matched_terms.append(term_obj)
        elif any(s == clean or clean in s for s in syns):
            matched_terms.append(term_obj)
            if term_obj.term not in synonym_hits:
                synonym_hits.append(term_obj.term)

    if not matched_terms:
        return VocabExpansion()

    expanded_names: list[str] = []
    seen_lower: set[str] = set()
    custom_field_ids: set[int] = set()
    descendant_count = 0

    def _collect(node: VocabularyTerm, *, is_descendant: bool = False) -> None:
        nonlocal descendant_count
        low = node.term.lower()
        if low in seen_lower:
            return
        seen_lower.add(low)
        expanded_names.append(node.term)
        if is_descendant:
            descendant_count += 1
        v_obj = vocab_by_term_id.get(node.id)
        if v_obj and v_obj.target_field and v_obj.target_field.startswith(CUSTOM_FIELD_PREFIX):
            raw_cid = v_obj.target_field[len(CUSTOM_FIELD_PREFIX) :]
            if raw_cid.isdigit():
                custom_field_ids.add(int(raw_cid))
        for child in children_by_parent.get(node.id, []):
            _collect(child, is_descendant=True)

    for m in matched_terms:
        _collect(m, is_descendant=False)

    chip_note: str | None = None
    if synonym_hits and descendant_count:
        chip_note = f"{raw_term} → {', '.join(synonym_hits[:2])} (+{descendant_count} narrower)"
    elif synonym_hits:
        chip_note = f"{raw_term} → {', '.join(synonym_hits[:2])}"
    elif descendant_count:
        chip_note = f"{matched_terms[0].term} (+{descendant_count} narrower)"

    return VocabExpansion(
        canonical_terms=expanded_names,
        linked_custom_field_ids=custom_field_ids,
        chip_note=chip_note,
    )


# ---------------------------------------------------------------------------
# Natural-Language Pre-Extraction (Unquoted Text Only)
# ---------------------------------------------------------------------------


def _split_quoted_segments(text: str) -> list[tuple[bool, str]]:
    """Split text into [(is_quoted, segment), ...] preserving quoted phrases untouched."""
    segments: list[tuple[bool, str]] = []
    pos = 0
    for m in re.finditer(r'"[^"]*"', text):
        if m.start() > pos:
            segments.append((False, text[pos : m.start()]))
        segments.append((True, m.group(0)))
        pos = m.end()
    if pos < len(text):
        segments.append((False, text[pos:]))
    return segments


def _extract_natural_filters(
    raw_query: str,
) -> tuple[str, list[Any], list[dict[str, str]]]:
    """Extract deterministic date/status/conservation cues from unquoted natural language."""
    extra_clauses: list[Any] = []
    chips: list[dict[str, str]] = []

    rebuilt_parts: list[str] = []
    first_unquoted = True

    for is_quoted, seg in _split_quoted_segments(raw_query):
        if is_quoted:
            rebuilt_parts.append(seg)
            continue

        work = seg
        if first_unquoted:
            first_unquoted = False
            work = _LEADING_FILLER_RE.sub("", work)

        # 1. Status phrases ("intake", "in examination", "proposal sent", "in treatment", "ready for pickup", "completed")
        for pat, status_label in _STATUS_PHRASES:
            def _sub_status(m: re.Match[str], label: str = status_label) -> str:
                negated = bool(m.group(1))
                if negated:
                    extra_clauses.append(
                        or_(CollectionObject.status.is_(None), CollectionObject.status != label)
                    )
                    chips.append({"label": "Exclude status", "value": label})
                else:
                    extra_clauses.append(CollectionObject.status == label)
                    chips.append({"label": "Status", "value": label})
                return " "

            work = pat.sub(_sub_status, work)

        # 2. Conservation cues
        def _sub_cons(m: re.Match[str]) -> str:
            negated = bool(m.group(1))
            cond_expr = or_(
                CollectionObject.needs_conservation.is_(True),
                CollectionObject.condition == "Needs conservation",
            )
            if negated:
                extra_clauses.append(not_(cond_expr))
                chips.append({"label": "Exclude", "value": "Needs conservation"})
            else:
                extra_clauses.append(cond_expr)
                chips.append({"label": "Flag", "value": "Needs conservation"})
            return " "

        work = _CONSERVATION_RE.sub(_sub_cons, work)

        # 3. Date phrases (skip if inside explicit `date:` prefix)
        def _add_date_range(y1: int, y2: int, display: str) -> None:
            lo, hi = (y1, y2) if y1 <= y2 else (y2, y1)
            extra_clauses.append(
                and_(
                    CollectionObject.date_start.is_not(None),
                    or_(
                        CollectionObject.date_end >= lo,
                        and_(CollectionObject.date_end.is_(None), CollectionObject.date_start >= lo),
                    ),
                    CollectionObject.date_start <= hi,
                )
            )
            chips.append({"label": "Date", "value": display})

        if "date:" not in work.lower() and "year:" not in work.lower():
            def _sub_between(m: re.Match[str]) -> str:
                y1, y2 = int(m.group(1)), int(m.group(2))
                _add_date_range(y1, y2, f"{min(y1, y2)}–{max(y1, y2)}")
                return " "

            work = _DATE_BETWEEN_RE.sub(_sub_between, work)

            def _sub_range(m: re.Match[str]) -> str:
                y1, y2 = int(m.group(1)), int(m.group(2))
                _add_date_range(y1, y2, f"{min(y1, y2)}–{max(y1, y2)}")
                return " "

            work = _DATE_RANGE_RE.sub(_sub_range, work)

            def _sub_decade(m: re.Match[str]) -> str:
                y1 = int(m.group(1))
                _add_date_range(y1, y1 + 9, f"{y1}–{y1 + 9}")
                return " "

            work = _DATE_DECADE_RE.sub(_sub_decade, work)

            def _sub_century(m: re.Match[str]) -> str:
                c = int(m.group(1))
                if 1 <= c <= 25:
                    y1, y2 = (c - 1) * 100 + 1, c * 100
                    _add_date_range(y1, y2, f"{y1}–{y2}")
                    return " "
                return m.group(0)

            work = _DATE_CENTURY_RE.sub(_sub_century, work)

            def _sub_before(m: re.Match[str]) -> str:
                y = int(m.group(1))
                extra_clauses.append(
                    and_(CollectionObject.date_start.is_not(None), CollectionObject.date_start <= y)
                )
                chips.append({"label": "Date", "value": f"≤ {y}"})
                return " "

            work = _DATE_BEFORE_RE.sub(_sub_before, work)

            def _sub_after(m: re.Match[str]) -> str:
                y = int(m.group(1))
                extra_clauses.append(
                    or_(
                        CollectionObject.date_end >= y,
                        and_(CollectionObject.date_end.is_(None), CollectionObject.date_start >= y),
                    )
                )
                chips.append({"label": "Date", "value": f"≥ {y}"})
                return " "

            work = _DATE_AFTER_RE.sub(_sub_after, work)

        rebuilt_parts.append(work)

    cleaned = " ".join("".join(rebuilt_parts).split())
    return cleaned, extra_clauses, chips


# ---------------------------------------------------------------------------
# Boolean Tokenizer & Recursive-Descent Parser
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Token:
    kind: str  # "LPAREN", "RPAREN", "AND", "OR", "NOT", "TERM"
    value: str
    field: str | None = None
    quoted: bool = False


_TOKEN_RE = re.compile(
    r"""
    (?P<lparen>\()
    | (?P<rparen>\))
    | (?P<negfield>-(?P<nf_name>[A-Za-z_]+):(?:"(?P<nf_q>[^"]*)"|(?P<nf_u>[^\s()]+)))
    | (?P<field>(?P<f_name>[A-Za-z_]+):(?:"(?P<f_q>[^"]*)"|(?P<f_u>[^\s()]+)))
    | (?P<negquote>-"(?P<nq>[^"]*)")
    | (?P<quote>"(?P<q>[^"]*)")
    | (?P<word>[^\s()]+)
    """,
    re.VERBOSE,
)


def _tokenize_boolean(text: str, *, strip_stopwords: bool = True) -> list[_Token]:
    raw_tokens: list[_Token] = []
    for m in _TOKEN_RE.finditer(text):
        if m.group("lparen"):
            raw_tokens.append(_Token("LPAREN", "("))
        elif m.group("rparen"):
            raw_tokens.append(_Token("RPAREN", ")"))
        elif m.group("negfield"):
            fname = _FIELD_ALIASES.get(m.group("nf_name").lower())
            val = m.group("nf_q") if m.group("nf_q") is not None else (m.group("nf_u") or "")
            raw_tokens.append(_Token("NOT", "NOT"))
            if fname:
                raw_tokens.append(_Token("TERM", val, field=fname, quoted=m.group("nf_q") is not None))
            else:
                raw_tokens.append(_Token("TERM", f"{m.group('nf_name')}:{val}"))
        elif m.group("field"):
            fname = _FIELD_ALIASES.get(m.group("f_name").lower())
            val = m.group("f_q") if m.group("f_q") is not None else (m.group("f_u") or "")
            if fname:
                raw_tokens.append(_Token("TERM", val, field=fname, quoted=m.group("f_q") is not None))
            else:
                raw_tokens.append(_Token("TERM", f"{m.group('f_name')}:{val}"))
        elif m.group("negquote"):
            raw_tokens.append(_Token("NOT", "NOT"))
            raw_tokens.append(_Token("TERM", m.group("nq") or "", quoted=True))
        elif m.group("quote"):
            raw_tokens.append(_Token("TERM", m.group("q") or "", quoted=True))
        elif m.group("word"):
            w = m.group("word")
            upper = w.upper()
            if upper == "AND":
                raw_tokens.append(_Token("AND", "AND"))
            elif upper == "OR":
                raw_tokens.append(_Token("OR", "OR"))
            elif upper == "NOT":
                raw_tokens.append(_Token("NOT", "NOT"))
            elif w.startswith("-") and len(w) > 1:
                raw_tokens.append(_Token("NOT", "NOT"))
                raw_tokens.append(_Token("TERM", w[1:]))
            else:
                raw_tokens.append(_Token("TERM", w))

    # Strip conversational stopwords only if non-stopword terms remain
    if strip_stopwords:
        meaningful = [
            t for t in raw_tokens if t.kind == "TERM" and (t.quoted or t.field or t.value.lower() not in _STOP_WORDS)
        ]
        if meaningful:
            raw_tokens = [
                t
                for t in raw_tokens
                if not (t.kind == "TERM" and not t.quoted and not t.field and t.value.lower() in _STOP_WORDS)
            ]
    return raw_tokens


class _BoolParser:
    def __init__(self, tokens: list[_Token], eval_term: Callable[[_Token], Any | None]) -> None:
        self.tokens = tokens
        self.pos = 0
        self.eval_term = eval_term

    def _peek(self) -> _Token | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _consume(self) -> _Token:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def parse(self) -> Any | None:
        exprs: list[Any] = []
        while self._peek() is not None:
            node = self._parse_or()
            if node is not None:
                exprs.append(node)
            else:
                # Skip stray/unmatched token gracefully
                self._consume()
        if not exprs:
            return None
        return exprs[0] if len(exprs) == 1 else and_(*exprs)

    def _parse_or(self) -> Any | None:
        left = self._parse_and()
        if left is None:
            return None
        parts = [left]
        while self._peek() is not None and self._peek().kind == "OR":  # type: ignore[union-attr]
            self._consume()
            right = self._parse_and()
            if right is not None:
                parts.append(right)
        return parts[0] if len(parts) == 1 else or_(*parts)

    def _parse_and(self) -> Any | None:
        left = self._parse_not()
        if left is None:
            return None
        parts = [left]
        while self._peek() is not None:
            nxt = self._peek()
            assert nxt is not None
            if nxt.kind == "AND":
                self._consume()
                right = self._parse_not()
                if right is not None:
                    parts.append(right)
            elif nxt.kind in ("TERM", "NOT", "LPAREN"):
                # Implicit AND between adjacent terms/groups
                right = self._parse_not()
                if right is not None:
                    parts.append(right)
            else:
                break
        return parts[0] if len(parts) == 1 else and_(*parts)

    def _parse_not(self) -> Any | None:
        tok = self._peek()
        if tok is None:
            return None
        if tok.kind == "NOT":
            self._consume()
            inner = self._parse_not()
            return not_(inner) if inner is not None else None
        return self._parse_primary()

    def _parse_primary(self) -> Any | None:
        tok = self._peek()
        if tok is None:
            return None
        if tok.kind == "LPAREN":
            self._consume()
            inner = self._parse_or()
            if self._peek() is not None and self._peek().kind == "RPAREN":  # type: ignore[union-attr]
                self._consume()
            return inner
        if tok.kind == "TERM":
            self._consume()
            return self.eval_term(tok)
        return None


# ---------------------------------------------------------------------------
# Main Entrypoint Used by object_service.query_objects()
# ---------------------------------------------------------------------------


def _build_date_field_clause(raw_val: str) -> tuple[Any | None, str | None]:
    s = raw_val.strip()
    m_range = re.fullmatch(r"(\d{3,4})\s*(?:\.\.|-|–)\s*(\d{3,4})", s)
    if m_range:
        lo, hi = sorted((int(m_range.group(1)), int(m_range.group(2))))
        return (
            and_(
                CollectionObject.date_start.is_not(None),
                or_(
                    CollectionObject.date_end >= lo,
                    and_(CollectionObject.date_end.is_(None), CollectionObject.date_start >= lo),
                ),
                CollectionObject.date_start <= hi,
            ),
            f"{lo}–{hi}",
        )
    m_dec = re.fullmatch(r"(\d{3}0)s", s, re.IGNORECASE)
    if m_dec:
        lo = int(m_dec.group(1))
        hi = lo + 9
        return (
            and_(
                CollectionObject.date_start.is_not(None),
                or_(
                    CollectionObject.date_end >= lo,
                    and_(CollectionObject.date_end.is_(None), CollectionObject.date_start >= lo),
                ),
                CollectionObject.date_start <= hi,
            ),
            f"{lo}–{hi}",
        )
    m_lt = re.fullmatch(r"<=?\s*(\d{3,4})", s)
    if m_lt:
        y = int(m_lt.group(1))
        return (
            and_(CollectionObject.date_start.is_not(None), CollectionObject.date_start <= y),
            f"≤ {y}",
        )
    m_gt = re.fullmatch(r">=?\s*(\d{3,4})", s)
    if m_gt:
        y = int(m_gt.group(1))
        return (
            or_(
                CollectionObject.date_end >= y,
                and_(CollectionObject.date_end.is_(None), CollectionObject.date_start >= y),
            ),
            f"≥ {y}",
        )
    if s.isdigit() and len(s) in (3, 4):
        y = int(s)
        return (
            or_(
                and_(
                    CollectionObject.date_start.is_not(None),
                    CollectionObject.date_start <= y,
                    or_(
                        CollectionObject.date_end >= y,
                        and_(CollectionObject.date_end.is_(None), CollectionObject.date_start == y),
                    ),
                ),
                func.lower(CollectionObject.date_display).like(f"%{escape_like(s)}%", escape="\\"),
            ),
            s,
        )
    return func.lower(CollectionObject.date_display).like(f"%{escape_like(s.lower())}%", escape="\\"), s


def escape_like(value: str) -> str:
    """Escape SQL LIKE wildcards (\\, %, _) for literal matching with escape='\\\\'."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _like_col(col: Any, pat: str) -> Any:
    """NULL-safe case-insensitive LIKE so `NOT term` never evaluates to SQL NULL."""
    return func.coalesce(func.lower(col), "").like(pat, escape="\\")


def _singular_variant(term: str) -> str | None:
    """Return a simple singular form for common English plurals (e.g. 'quilts' -> 'quilt')."""
    s = (term or "").strip()
    low = s.lower()
    if len(low) <= 3:
        return None
    if low.endswith("ies") and len(low) > 4:
        return s[:-3] + "y"
    if low.endswith(("ches", "shes", "xes", "zes")) and len(low) > 4:
        return s[:-2]
    if low.endswith("s") and not low.endswith(("ss", "us", "is")):
        return s[:-1]
    return None


def _build_all_fields_term_clause_for(
    db: Session,
    term_text: str,
    *,
    add_chip: Callable[[str, str], None],
) -> Any:
    low = term_text.lower()
    pat = f"%{escape_like(low)}%"
    cf_match_ids = select(CustomFieldValue.object_id).where(
        or_(
            _like_col(CustomFieldValue.value_text, pat),
            func.coalesce(cast(CustomFieldValue.value_number, String), "").like(pat, escape="\\"),
            func.coalesce(cast(CustomFieldValue.value_date, String), "").like(pat, escape="\\"),
        )
    )
    client_match_ids = select(Client.id).where(
        or_(
            _like_col(Client.name, pat),
            _like_col(Client.contact_person, pat),
            _like_col(Client.email, pat),
        )
    )
    cond_report_exists = exists(
        select(ConditionReport.id).where(
            ConditionReport.object_id == CollectionObject.id,
            or_(
                _like_col(ConditionReport.report_number, pat),
                _like_col(ConditionReport.title, pat),
                _like_col(ConditionReport.reason, pat),
                _like_col(ConditionReport.summary_notes, pat),
                _like_col(ConditionReport.recommended_actions, pat),
                _like_col(ConditionReport.examiner, pat),
                _like_col(ConditionReport.search_text, pat),
            ),
        )
    )
    custody_receipt_exists = exists(
        select(CustodyReceipt.id).where(
            CustodyReceipt.object_id == CollectionObject.id,
            or_(
                _like_col(CustodyReceipt.receipt_number, pat),
                _like_col(CustodyReceipt.title, pat),
                _like_col(CustodyReceipt.location_text, pat),
                _like_col(CustodyReceipt.accompanying_items, pat),
                _like_col(CustodyReceipt.condition_summary, pat),
                _like_col(CustodyReceipt.exceptions_notes, pat),
                _like_col(CustodyReceipt.search_text, pat),
            ),
        )
    )
    treatment_record_exists = exists(
        select(TreatmentRecord.id).where(
            TreatmentRecord.object_id == CollectionObject.id,
            or_(
                _like_col(TreatmentRecord.record_number, pat),
                _like_col(TreatmentRecord.title, pat),
                _like_col(TreatmentRecord.conservator, pat),
                _like_col(TreatmentRecord.fee_estimate, pat),
                _like_col(TreatmentRecord.approved_by, pat),
                _like_col(TreatmentRecord.summary_text, pat),
                _like_col(TreatmentRecord.search_text, pat),
            ),
        )
    )
    clauses: list[Any] = [
        _like_col(CollectionObject.accession_number, pat),
        func.coalesce(cast(CollectionObject.accession_date, String), "").like(pat, escape="\\"),
        _like_col(CollectionObject.client_reference, pat),
        _like_col(CollectionObject.title, pat),
        _like_col(CollectionObject.object_type, pat),
        _like_col(CollectionObject.description, pat),
        _like_col(CollectionObject.maker, pat),
        _like_col(CollectionObject.date_display, pat),
        _like_col(CollectionObject.medium, pat),
        _like_col(CollectionObject.dimensions, pat),
        _like_col(CollectionObject.condition, pat),
        _like_col(CollectionObject.condition_notes, pat),
        _like_col(CollectionObject.provenance, pat),
        _like_col(CollectionObject.credit_line, pat),
        _like_col(CollectionObject.keywords, pat),
        _like_col(CollectionObject.notes, pat),
        _like_col(CollectionObject.status, pat),
        _like_col(Location.full_path, pat),
        CollectionObject.client_id.in_(client_match_ids),
        CollectionObject.id.in_(cf_match_ids),
        cond_report_exists,
        custody_receipt_exists,
        treatment_record_exists,
    ]
    if "conserv" in low:
        clauses.append(CollectionObject.needs_conservation.is_(True))

    # Controlled Vocabulary expansion (synonyms + parent->child hierarchy + linked custom fields)
    exp = expand_vocabulary_term(db, term_text)
    if exp.canonical_terms:
        if exp.chip_note:
            add_chip("Vocab", exp.chip_note)
        for c_term in exp.canonical_terms:
            c_pat = f"%{escape_like(c_term.lower())}%"
            clauses.extend(
                [
                    _like_col(CollectionObject.object_type, c_pat),
                    _like_col(CollectionObject.medium, c_pat),
                    _like_col(CollectionObject.keywords, c_pat),
                    _like_col(CollectionObject.maker, c_pat),
                    _like_col(CollectionObject.condition, c_pat),
                    _like_col(CollectionObject.credit_line, c_pat),
                ]
            )
        if exp.linked_custom_field_ids:
            cf_exp_clauses = [
                _like_col(CustomFieldValue.value_text, f"%{escape_like(c_term.lower())}%")
                for c_term in exp.canonical_terms
            ]
            clauses.append(
                CollectionObject.id.in_(
                    select(CustomFieldValue.object_id).where(
                        CustomFieldValue.field_id.in_(exp.linked_custom_field_ids),
                        or_(*cf_exp_clauses),
                    )
                )
            )
    return or_(*clauses)


def build_object_search(
    db: Session,
    *,
    q: str,
    scope: str = "all",
) -> ParsedSearch:
    """Compile a user search query into a SQLAlchemy WHERE clause and interpretation chips."""
    q_clean = (q or "").strip()
    if not q_clean:
        return ParsedSearch(clause=None)

    chips: list[dict[str, str]] = []
    natural_clauses: list[Any] = []

    working_q = q_clean
    if scope == "all":
        working_q, natural_clauses, chips = _extract_natural_filters(q_clean)

    # Track chip deduplication
    seen_chips: set[tuple[str, str]] = {(c["label"], c["value"]) for c in chips}

    def _add_chip(label: str, value: str) -> None:
        key = (label, value)
        if key not in seen_chips:
            seen_chips.add(key)
            chips.append({"label": label, "value": value})

    def _build_all_fields_term_clause(term_text: str, *, allow_singular: bool = True) -> Any:
        primary = _build_all_fields_term_clause_for(
            db,
            term_text,
            add_chip=_add_chip,
        )
        if allow_singular and " " not in term_text:
            singular = _singular_variant(term_text)
            if singular:
                return or_(
                    primary,
                    _build_all_fields_term_clause_for(
                        db,
                        singular,
                        add_chip=_add_chip,
                    ),
                )
        return primary

    def _eval_token(tok: _Token) -> Any | None:
        val = (tok.value or "").strip()
        if not val:
            return None
        low = val.lower()
        pat = f"%{escape_like(low)}%"

        # Explicit field prefix (e.g. `type:quilt`, `client:"smith"`, `location:"vault b"`, `date:1850..1900`)
        target_field = tok.field
        if target_field is None and scope != "all":
            target_field = scope

        if target_field == "date":
            clause, display = _build_date_field_clause(val)
            if display:
                _add_chip("Date", display)
            return clause

        if target_field == "status":
            _add_chip("Status", val)
            return _like_col(CollectionObject.status, pat)

        if target_field == "client":
            if tok.field:
                _add_chip("Client", val)
            return or_(
                CollectionObject.client_id.in_(
                    select(Client.id).where(
                        or_(
                            _like_col(Client.name, pat),
                            _like_col(Client.contact_person, pat),
                            _like_col(Client.email, pat),
                        )
                    )
                ),
                _like_col(CollectionObject.client_reference, pat),
            )

        if target_field == "location":
            _add_chip("Location", val)
            return _like_col(Location.full_path, pat)

        if target_field == "description":
            return or_(
                _like_col(CollectionObject.description, pat),
                _like_col(CollectionObject.notes, pat),
                _like_col(CollectionObject.provenance, pat),
            )

        if target_field == "custom":
            return CollectionObject.id.in_(
                select(CustomFieldValue.object_id).where(
                    or_(
                        _like_col(CustomFieldValue.value_text, pat),
                        func.coalesce(cast(CustomFieldValue.value_number, String), "").like(pat, escape="\\"),
                        func.coalesce(cast(CustomFieldValue.value_date, String), "").like(pat, escape="\\"),
                    )
                )
            )

        if target_field in (
            "title",
            "accession_number",
            "client_reference",
            "object_type",
            "maker",
            "medium",
            "keywords",
            "condition",
            "credit_line",
        ):
            if tok.field:
                _add_chip(target_field.replace("_", " ").title(), val)
            col = getattr(CollectionObject, target_field)
            field_clauses: list[Any] = [_like_col(col, pat)]
            if not tok.quoted and " " not in val:
                singular = _singular_variant(val)
                if singular:
                    field_clauses.append(_like_col(col, f"%{escape_like(singular.lower())}%"))
            exp = expand_vocabulary_term(db, val, target_field=target_field)
            if exp.canonical_terms:
                if exp.chip_note:
                    _add_chip("Vocab", exp.chip_note)
                for c_term in exp.canonical_terms:
                    field_clauses.append(_like_col(col, f"%{escape_like(c_term.lower())}%"))
            return field_clauses[0] if len(field_clauses) == 1 else or_(*field_clauses)

        return _build_all_fields_term_clause(val, allow_singular=not tok.quoted)

    tokens = _tokenize_boolean(working_q, strip_stopwords=(scope == "all" and bool(natural_clauses or " " in working_q)))
    bool_clause = _BoolParser(tokens, _eval_token).parse() if tokens else None

    all_parts = [*natural_clauses]
    if bool_clause is not None:
        all_parts.append(bool_clause)

    # Graceful fallback if stopword stripping or malformed syntax yielded nothing
    if not all_parts:
        all_parts.append(_build_all_fields_term_clause(q_clean))

    combined = all_parts[0] if len(all_parts) == 1 else and_(*all_parts)
    return ParsedSearch(
        clause=combined,
        chips=chips,
    )
