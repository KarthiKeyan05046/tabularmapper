"""
engine.py — Bank Statement -> Standard Tabular Mapper (engine)

Two-stage, auditable pipeline:
  Stage 1  detect_header_row()   deterministic scoring (NO AI)
  Stage 2  map_columns()         exact synonym -> fuzzy -> optional llm/embedding fallback

Design invariants (see BUILD_PROMPT.md):
  * No LLM/embedding model ever sees transaction rows. It only sees header
    strings + <=3 sample cells per column. All row/date/amount work is
    deterministic Python.
  * Header detection is scoring, never a model call.
  * Anything ambiguous is flagged needs_review instead of silently guessed.
  * Every column decision carries a method (exact/fuzzy/llm/cache) + 0-100
    confidence for human audit.
"""


from __future__ import annotations

import base64
import csv
import datetime as _dt
import io
import json
import os
import re
from dataclasses import dataclass, field
from typing import Callable, Literal, Optional, Union

from dateutil import parser as _dateparser
from rapidfuzz import fuzz

# --------------------------------------------------------------------------
# Active configuration (output template + synonyms + critical fields).
# Loaded from schema.py — by default the built-in constants (byte-identical to
# the previous hardcoded values), or from a JSON file / URL / S3 object / dict
# via env TABULARMAPPER_CONFIG or a call to configure().
#
# These module globals are kept for backward compatibility; everything reads
# them, and configure() swaps them atomically.
# --------------------------------------------------------------------------
from .schema import (  # noqa: E402
    Config as _Config, load_config as _load_config,
    DATE_TYPES as _DATE_TYPES, NUMERIC_TYPES as _NUMERIC_TYPES,
    INTEGER_TYPES as _INTEGER_TYPES,
)

def _build_header_vocab(synonyms: dict) -> set:
    """Header-detection vocabulary, derived from the active config's synonyms +
    field names — NOT a hardcoded bank list. Adapts to whatever domain the
    config describes."""
    import re as _re
    vocab: set = set()
    for fld, phrases in synonyms.items():
        for tok in _re.split(r"[^a-z0-9]+", str(fld).lower()):
            if len(tok) >= 2:
                vocab.add(tok)
        for phrase in phrases:
            for tok in _re.split(r"[^a-z0-9]+", str(phrase).lower()):
                if len(tok) >= 2:
                    vocab.add(tok)
    return vocab


_ACTIVE_CONFIG: _Config = _load_config()
_LEARNED_SYNONYMS: dict = {}          # {field: [phrases]} from the learn store

OUTPUT_SCHEMA: list[tuple[str, str]] = _ACTIVE_CONFIG.headers   # [(field, header)]
SYNONYMS: dict[str, list[str]] = {k: list(v) for k, v in _ACTIVE_CONFIG.synonyms.items()}
CRITICAL_FIELDS: set = set(_ACTIVE_CONFIG.critical_fields)
ALLOWED_FIELDS: list[str] = _ACTIVE_CONFIG.allowed_fields
_FIELD_TYPES: dict[str, str] = _ACTIVE_CONFIG.field_types
_HEADER_VOCAB: set = _build_header_vocab(SYNONYMS)


def _apply_synonyms() -> None:
    """Rebuild the effective SYNONYMS + exact lookup + header vocab = config seed
    + learned. Config (seed) phrases are authoritative on conflict; learned
    phrases only *extend* the vocabulary."""
    global SYNONYMS, _EXACT_LOOKUP, _HEADER_VOCAB
    merged = {f: list(v) for f, v in _ACTIVE_CONFIG.synonyms.items()}
    for fld, phrases in _LEARNED_SYNONYMS.items():
        merged.setdefault(fld, [])
        for p in phrases:
            if p not in merged[fld]:
                merged[fld].append(p)
    SYNONYMS = merged
    lut = _build_exact_lookup(_LEARNED_SYNONYMS)      # learned first...
    lut.update(_build_exact_lookup(_ACTIVE_CONFIG.synonyms))  # ...seed overrides
    _EXACT_LOOKUP = lut
    _HEADER_VOCAB = _build_header_vocab(merged)


def configure(source=None, config: "Optional[_Config]" = None) -> None:
    """Swap the active configuration at runtime.

    Accepts either a Config object or a `source` for load_config (path / http(s)
    URL / s3:// / dict), positionally or by keyword — so all of these work:

        configure(bank_preset())               # Config, positional
        configure(config_from_dict({...}))     # Config, positional
        configure("config.json")               # source
        configure(config=my_config)            # explicit

    Rebuilds the derived globals so the new schema takes effect immediately.
    """
    global _ACTIVE_CONFIG, OUTPUT_SCHEMA, CRITICAL_FIELDS
    global ALLOWED_FIELDS, _FIELD_TYPES
    if config is None and isinstance(source, _Config):
        source, config = None, source        # a Config passed positionally
    _ACTIVE_CONFIG = config if config is not None else _load_config(source)
    OUTPUT_SCHEMA = _ACTIVE_CONFIG.headers
    CRITICAL_FIELDS = set(_ACTIVE_CONFIG.critical_fields)
    ALLOWED_FIELDS = _ACTIVE_CONFIG.allowed_fields
    _FIELD_TYPES = _ACTIVE_CONFIG.field_types
    _apply_synonyms()


def apply_learned(store) -> None:
    """Load learned synonyms from a LearnStore and merge them into matching.
    Call once at startup after configure(); process_file(..., learn_store=...)
    keeps it fresh as new phrases are learned."""
    global _LEARNED_SYNONYMS
    _LEARNED_SYNONYMS = store.synonyms() if store is not None else {}
    _apply_synonyms()


# --------------------------------------------------------------------------
# Output format types
# --------------------------------------------------------------------------
OutputFormat = Literal["records", "json", "bytes", "base64", "file"]


# --------------------------------------------------------------------------
# Data classes
# --------------------------------------------------------------------------
@dataclass
class HeaderCandidate:
    index: int
    score: float
    cells: list
    breakdown: dict = field(default_factory=dict)


@dataclass
class ColumnMap:
    col_index: int
    raw_header: str
    field: Optional[str]
    confidence: int
    method: str  # exact | fuzzy | llm | cache | none


@dataclass
class OutputResult:
    """Lazy-evaluated output container supporting multiple serialization formats."""
    records: list[dict]
    format: OutputFormat
    file_path: Optional[str] = None
    _json: Optional[str] = field(default=None, repr=False)
    _bytes: Optional[bytes] = field(default=None, repr=False)
    _base64: Optional[str] = field(default=None, repr=False)

    @property
    def json(self) -> str:
        """Records as JSON string."""
        if self._json is None:
            self._json = json.dumps(self.records, ensure_ascii=False)
        return self._json

    @property
    def bytes(self) -> bytes:
        """Records as .xlsx bytes (lazy, cached)."""
        if self._bytes is None:
            self._bytes = _records_to_xlsx_bytes(self.records)
        return self._bytes

    @property
    def base64(self) -> str:
        """Base64-encoded .xlsx bytes (lazy, cached)."""
        if self._base64 is None:
            self._base64 = base64.b64encode(self.bytes).decode("ascii")
        return self._base64

    def to_response(self) -> Union[list[dict], str, bytes]:
        """Return the native Python object for the requested format."""
        if self.format == "json":
            return self.json
        if self.format == "bytes":
            return self.bytes
        if self.format == "base64":
            return self.base64
        if self.format == "file":
            if self.file_path is None:
                raise ValueError("file_path required for 'file' output format")
            _write_output(self.file_path, self.records)
            return self.file_path
        return self.records

    def __repr__(self) -> str:
        return f"<OutputResult format={self.format} records={len(self.records)}>"


@dataclass
class ProcessResult:
    input_path: str
    output_path: Optional[str]
    header_index: int
    header_score: float
    column_maps: list[ColumnMap]
    records: list[dict]
    needs_review: bool
    review_reasons: list[str]
    header_breakdown: dict = field(default_factory=dict)
    output: Optional[OutputResult] = field(default=None, repr=False)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
_NUM_RE = re.compile(r"^[\s₹$€£rs\.]*[-(]?[\d,]+\.?\d*\)?[\s]*(dr|cr)?$", re.I)


def _norm(s) -> str:
    if s is None:
        return ""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]", " ", str(s).lower())).strip()


def _is_blank(v) -> bool:
    return v is None or (isinstance(v, str) and v.strip() == "")


def _looks_numeric(v) -> bool:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return True
    if isinstance(v, str) and _NUM_RE.match(v.strip()):
        return True
    return False


def _looks_datey(v) -> bool:
    if isinstance(v, (_dt.datetime, _dt.date)):
        return True
    if isinstance(v, str):
        s = v.strip()
        if re.search(r"\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}", s):
            return True
        if re.match(r"\d{1,2}\s*[A-Za-z]{3,9}\s*\d{2,4}", s):
            return True
    return False


def _text_ratio(cells) -> float:
    """Fraction of non-blank cells that are word-like (not numbers/dates)."""
    non_blank = [c for c in cells if not _is_blank(c)]
    if not non_blank:
        return 0.0
    wordy = sum(
        1 for c in non_blank
        if isinstance(c, str) and not _looks_numeric(c) and not _looks_datey(c)
    )
    return wordy / len(non_blank)


# --------------------------------------------------------------------------
# Stage 1 — header detection (deterministic)
# --------------------------------------------------------------------------
def detect_header_row(rows: list[list], scan_limit: int = 25) -> HeaderCandidate:
    """Score the first ~scan_limit rows and return the best header candidate.

    Signals (see BUILD_PROMPT.md §5):
      + density        many non-empty cells
      + text_ratio     headers are words, not numbers/dates
      + short_labels   header cells are short strings
      + vocab_hits     banking-vocabulary matches (strongest)
      + data_below     rows below look like transaction data
      - self_penalty   the row itself is mostly numbers/dates
    """
    n = min(scan_limit, len(rows))
    best: Optional[HeaderCandidate] = None

    for i in range(n):
        cells = rows[i]
        non_blank = [c for c in cells if not _is_blank(c)]
        if not non_blank:
            continue

        density = min(len(non_blank), 8) / 8.0  # cap so wide junk rows don't win
        text_ratio = _text_ratio(cells)

        strs = [c for c in non_blank if isinstance(c, str)]
        short = sum(1 for c in strs if len(c.strip()) <= 25)
        short_labels = short / len(non_blank)

        toks = set()
        for c in strs:
            for t in re.split(r"[^a-z]+", c.lower()):
                if t:
                    toks.add(t)
        vocab_hits = len(toks & _HEADER_VOCAB)

        # data_below: sample up to 5 rows beneath; reward numeric/date content
        below_scores = []
        for j in range(i + 1, min(i + 6, len(rows))):
            b = rows[j]
            bnb = [c for c in b if not _is_blank(c)]
            if not bnb:
                continue
            datalike = sum(1 for c in bnb if _looks_numeric(c) or _looks_datey(c))
            below_scores.append(datalike / len(bnb))
        data_below = (sum(below_scores) / len(below_scores)) if below_scores else 0.0

        self_numeric = sum(1 for c in non_blank if _looks_numeric(c) or _looks_datey(c))
        self_penalty = self_numeric / len(non_blank)

        score = (
            1.5 * density
            + 2.0 * text_ratio
            + 1.0 * short_labels
            + 3.0 * min(vocab_hits, 6)          # dominant signal
            + 2.0 * data_below
            - 3.0 * self_penalty
        )
        breakdown = {
            "density": round(density, 2),
            "text_ratio": round(text_ratio, 2),
            "short_labels": round(short_labels, 2),
            "vocab_hits": vocab_hits,
            "data_below": round(data_below, 2),
            "self_penalty": round(self_penalty, 2),
            "score": round(score, 2),
        }
        if best is None or score > best.score:
            best = HeaderCandidate(index=i, score=round(score, 2), cells=list(cells),
                                   breakdown=breakdown)

    if best is None:
        best = HeaderCandidate(index=0, score=0.0,
                               cells=list(rows[0]) if rows else [], breakdown={})
    return best


def _looks_like_header_fragment(cells: list) -> bool:
    """True if `cells` looks like the top half of a split multi-row header:
    several short TEXT labels, spanning ≥2 columns, with no numeric/date cells.
    Excludes single-cell banners/titles (need ≥2 filled columns) and metadata
    rows (which carry numbers). Used to merge a wrapped header into one row."""
    nb = [c for c in cells if not _is_blank(c)]
    if len(nb) < 2:
        return False
    for c in nb:
        if not isinstance(c, str):
            return False
        if _looks_numeric(c) or _looks_datey(c):
            return False
        if len(c.strip()) > 25:            # header labels are short
            return False
    return True


def _merge_split_header(rows: list[list], h: int) -> list:
    """Return the header cells for row `h`, merging in the row directly above it
    when that row is a header fragment (a split two-row header). This recovers
    column meaning that a single-row read would lose — e.g. a top row
    `Withdrawal | Deposit` over a bottom row `Amount | Amount`, which otherwise
    collapses both money columns to one field and corrupts debit/credit.

    Data still starts at row h+1, so no transaction row is consumed."""
    cells = list(rows[h]) if h < len(rows) else []
    if h >= 1 and _looks_like_header_fragment(rows[h - 1]):
        top = rows[h - 1]
        width = max(len(top), len(cells))
        merged = []
        for i in range(width):
            a = top[i] if i < len(top) else None
            b = cells[i] if i < len(cells) else None
            a = "" if _is_blank(a) else str(a).strip()
            b = "" if _is_blank(b) else str(b).strip()
            piece = (a + " " + b).strip()
            merged.append(piece if piece else None)
        return merged
    return cells


# --------------------------------------------------------------------------
# Stage 2 — column mapping (exact -> fuzzy -> fallback)
# --------------------------------------------------------------------------
# Build a flat lookup: phrase -> field, for O(1) exact matching.
def _build_exact_lookup(synonyms: dict) -> dict:
    lut: dict[str, str] = {}
    for _fld, _phrases in synonyms.items():
        for _p in _phrases:
            lut[_norm(_p)] = _fld
    return lut


_EXACT_LOOKUP: dict[str, str] = _build_exact_lookup(SYNONYMS)


def _fuzzy_best(header: str) -> tuple[Optional[str], int]:
    """Best fuzzy field + score across the synonym phrases of fields that are
    actually in the active schema (ALLOWED_FIELDS). Synonyms for fields you
    didn't declare are ignored, so they never sneak into the mapping."""
    allowed = set(ALLOWED_FIELDS)
    best_field, best_score = None, 0
    for fld, phrases in SYNONYMS.items():
        if fld not in allowed:
            continue
        for p in phrases:
            s = fuzz.token_set_ratio(header, p)
            # token_set_ratio can over-reward; blend with a stricter ratio
            s = int(0.5 * s + 0.5 * fuzz.ratio(header, p))
            if s > best_score:
                best_field, best_score = fld, s
    return best_field, best_score


def _cols_mutex_numeric(a: int, b: int, rows: list[list]) -> bool:
    """True if columns a and b are both numeric AND mutually exclusive across the
    sample rows — each carries values, but never both in the same row. That's the
    debit/credit-pair signature: dropping one (as a `dup`) would corrupt amounts."""
    a_fill = b_fill = both = a_num = b_num = 0
    for r in rows:
        va = r[a] if a < len(r) else None
        vb = r[b] if b < len(r) else None
        fa, fb = (not _is_blank(va)), (not _is_blank(vb))
        if fa:
            a_fill += 1
            a_num += 1 if _looks_numeric(va) else 0
        if fb:
            b_fill += 1
            b_num += 1 if _looks_numeric(vb) else 0
        if fa and fb:
            both += 1
    return (a_fill >= 1 and b_fill >= 1 and both == 0
            and a_num == a_fill and b_num == b_fill)


def map_columns(
    header_row: list,
    sample_rows: Optional[list[list]] = None,
    llm_fallback: Optional[Callable[[str, list, list], Optional[str]]] = None,
    threshold: int = 80,
) -> list[ColumnMap]:
    """Map each header cell to an output field.

    1. exact synonym  -> confidence 100, method 'exact'
    2. fuzzy (rapidfuzz) -> confidence = score, method 'fuzzy'
    3. if still < threshold and llm_fallback given -> method 'llm'

    The fallback only ever receives the header string + up to 3 sample cells
    for that column + the allowed field list. Never full rows.
    """
    sample_rows = sample_rows or []
    maps: list[ColumnMap] = []
    assigned: set[str] = set()

    for ci, raw in enumerate(header_row):
        raw_str = "" if raw is None else str(raw).strip()
        key = _norm(raw)

        if key == "":
            maps.append(ColumnMap(ci, raw_str, None, 0, "none"))
            continue

        # 1. exact
        if key in _EXACT_LOOKUP:
            ef = _EXACT_LOOKUP[key]
            if ef in ALLOWED_FIELDS:
                maps.append(ColumnMap(ci, raw_str, ef, 100, "exact"))
            else:
                # recognized, but that field isn't in your output schema -> skip
                maps.append(ColumnMap(ci, raw_str, None, 0, "not_in_schema"))
            continue

        # 2. fuzzy
        fld, score = _fuzzy_best(key)
        if score >= threshold:
            maps.append(ColumnMap(ci, raw_str, fld, int(score), "fuzzy"))
            continue

        # 3. fallback (llm / embedding), header + <=3 samples only
        if llm_fallback is not None:
            samples = []
            for r in sample_rows[:3]:
                if ci < len(r) and not _is_blank(r[ci]):
                    samples.append(str(r[ci])[:40])
            guess = llm_fallback(raw_str, samples, list(ALLOWED_FIELDS))
            if guess in ALLOWED_FIELDS:
                # fallback carries a moderate confidence, clearly below exact
                maps.append(ColumnMap(ci, raw_str, guess, max(int(score), 70), "llm"))
                continue

        # unresolved
        maps.append(ColumnMap(ci, raw_str, None, int(score), "fuzzy"))

    # Resolve duplicates: if two columns claim the same field, keep the higher
    # confidence one; demote the loser to unresolved (needs_review will catch).
    by_field: dict[str, ColumnMap] = {}
    demotions: list[tuple[ColumnMap, int]] = []   # (loser, winner_col_index)
    for m in maps:
        if m.field is None:
            continue
        cur = by_field.get(m.field)
        if cur is None or m.confidence > cur.confidence:
            if cur is not None:
                cur.field = None
                cur.method = "dup"
                demotions.append((cur, m.col_index))
            by_field[m.field] = m
        else:
            winner_ci = cur.col_index
            m.field = None
            m.method = "dup"
            demotions.append((m, winner_ci))

    # Backstop: two mutually-exclusive numeric columns collapsing to the SAME
    # field is the debit/credit-pair signature (e.g. a split header both named
    # "Amount" that the merge couldn't recover). Silently dropping one flips or
    # loses amounts, so mark it `dup_pair` -> needs_review, never drop it quietly.
    for loser, winner_ci in demotions:
        if _cols_mutex_numeric(winner_ci, loser.col_index, sample_rows):
            loser.method = "dup_pair"
    assigned.update(by_field.keys())
    return maps


# --------------------------------------------------------------------------
# Normalizers (deterministic)
# --------------------------------------------------------------------------
_YEAR_FIRST_RE = re.compile(r"^\s*\d{4}[-/.]")


def normalize_date(v, dayfirst: Optional[bool] = None) -> Optional[str]:
    """Return 'YYYY-MM-DD' or None.

    * Excel datetime/date objects pass straight through.
    * Year-first strings (yyyy-mm-dd, yyyy/mm/dd) are parsed with dayfirst=False
      so they are never flipped.
    * Other strings default to dayfirst=True (dd-mm-yyyy is the common non-US
      bank format) unless the caller overrides via `dayfirst`.
    """
    if _is_blank(v):
        return None
    if isinstance(v, _dt.datetime):
        return v.date().isoformat()
    if isinstance(v, _dt.date):
        return v.isoformat()

    s = str(v).strip()
    if not s:
        return None

    if _YEAR_FIRST_RE.match(s):
        df = False
    elif dayfirst is None:
        df = True
    else:
        df = dayfirst

    try:
        dt = _dateparser.parse(s, dayfirst=df, fuzzy=True)
        return dt.date().isoformat()
    except (ValueError, OverflowError, TypeError):
        return None


_AMT_CLEAN_RE = re.compile(r"[^\d.\-()]")

# Default flag vocabularies for direction-column reconcile (normalized). A config
# can override with reconcile.negative_values / positive_values. Single letters
# are intentionally excluded (too ambiguous) — declare them explicitly if a bank
# uses "D"/"C".
_DEFAULT_NEG_FLAGS = ["dr", "debit", "debits", "withdrawal", "withdrawals",
                      "paid out", "payment", "outflow", "out", "-"]
_DEFAULT_POS_FLAGS = ["cr", "credit", "credits", "deposit", "deposits",
                      "paid in", "receipt", "inflow", "in", "+"]


def normalize_amount(v) -> Optional[float]:
    """Return a signed float or None.

    Handles: '1,200.50', '(500)' -> -500, '500 Dr' -> -500, '₹500 Cr' -> 500,
    leading minus, currency symbols, stray spaces. Dr/Cr suffix wins over sign.
    """
    if _is_blank(v):
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)

    s = str(v).strip()
    if not s:
        return None

    low = s.lower()
    is_dr = bool(re.search(r"\bdr\b|dr$", low))
    is_cr = bool(re.search(r"\bcr\b|cr$", low))
    neg_paren = "(" in s and ")" in s
    neg_sign = s.lstrip().startswith("-")

    cleaned = _AMT_CLEAN_RE.sub("", s).replace("(", "").replace(")", "")
    cleaned = cleaned.replace(",", "")
    # collapse accidental multiple dots / trailing minus
    if cleaned.count("-") > 1:
        cleaned = cleaned.replace("-", "")
        neg_sign = True
    if cleaned in ("", "-", "."):
        return None
    try:
        val = float(cleaned)
    except ValueError:
        return None

    val = abs(val)
    if is_dr:
        return -val
    if is_cr:
        return val
    if neg_paren or neg_sign:
        return -val
    return val


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------
def _field_col(col_maps: list[ColumnMap], fld: str) -> Optional[int]:
    for m in col_maps:
        if m.field == fld:
            return m.col_index
    return None


def extract_records(rows: list[list], header_idx: int,
                    col_maps: list[ColumnMap]) -> list[dict]:
    """Turn data rows into standardized dicts.

    Reconciles the two money layouts:
      * separate debit + credit columns -> used as-is (positive floats)
      * single signed `amount` column   -> negative to debit, positive to credit
    Skips non-transaction rows (no date AND no money). Merges multi-line
    descriptions that spill into blank cells below a transaction.
    """
    cfg = _ACTIVE_CONFIG
    fields = cfg.fields                       # ordered output field keys
    types = _FIELD_TYPES                       # field -> "date"|"money"/"number"|"text"
    col_of = {f: _field_col(col_maps, f) for f in fields}

    # Optional reconciliation, declared in config (not hardcoded). Two modes:
    #   sign:      {"signed": <amt>, "negative": <fld>, "positive": <fld>}
    #   direction: same + {"direction": <flag>, "negative_values":[...], "positive_values":[...]}
    #              -> route an UNSIGNED amount by a separate flag/type column.
    rec_cfg = cfg.reconcile or {}
    neg_f, pos_f, sig_f = rec_cfg.get("negative"), rec_cfg.get("positive"), rec_cfg.get("signed")
    dir_f = rec_cfg.get("direction")
    ci_neg = _field_col(col_maps, neg_f) if neg_f else None
    ci_pos = _field_col(col_maps, pos_f) if pos_f else None
    ci_sig = _field_col(col_maps, sig_f) if sig_f else None
    ci_dir = _field_col(col_maps, dir_f) if dir_f else None
    neg_flags = {_norm(x) for x in (rec_cfg.get("negative_values") or _DEFAULT_NEG_FLAGS)}
    pos_flags = {_norm(x) for x in (rec_cfg.get("positive_values") or _DEFAULT_POS_FLAGS)}

    # row_keep_if_any: explicit override; otherwise the config's critical_fields
    # + require_any groups are used as the row-keep gate (see below).
    keep_fields = cfg.row_keep_if_any or fields
    cont_field = cfg.continuation_field

    def cell(r, ci):
        return r[ci] if (ci is not None and ci < len(r)) else None

    def _present(v):
        return v is not None and v != ""

    records: list[dict] = []
    for r in rows[header_idx + 1:]:
        if all(_is_blank(c) for c in r):
            continue

        # --- reconcile the directional pair, if declared ---
        neg_val = pos_val = None
        if rec_cfg:
            if ci_dir is not None and ci_sig is not None:
                # direction-column mode: UNSIGNED amount routed by a flag column.
                amt = normalize_amount(cell(r, ci_sig))
                flag = _norm(cell(r, ci_dir))
                if amt is not None:
                    a = abs(amt)
                    if flag in neg_flags:
                        neg_val = a
                    elif flag in pos_flags:
                        pos_val = a
                    # unknown flag -> leave both None (never guess direction on money)
            elif ci_sig is not None and ci_neg is None and ci_pos is None:
                amt = normalize_amount(cell(r, ci_sig))    # one signed column -> split
                if amt is not None:
                    if amt < 0:
                        neg_val = abs(amt)
                    elif amt > 0:
                        pos_val = amt
                    else:
                        neg_val = 0.0
            else:
                d = normalize_amount(cell(r, ci_neg)) if ci_neg is not None else None
                c = normalize_amount(cell(r, ci_pos)) if ci_pos is not None else None
                neg_val = abs(d) if d is not None else None
                pos_val = abs(c) if c is not None else None
                # Both sides non-null in a split-column layout means a totals row.
                if ci_neg is not None and ci_pos is not None and neg_val is not None and pos_val is not None:
                    continue

        # --- build the record, one value per schema field, by type ---
        rec: dict = {}
        for f in fields:
            if rec_cfg and f == neg_f:
                rec[f] = neg_val
            elif rec_cfg and f == pos_f:
                rec[f] = pos_val
            else:
                t = types.get(f, "text")
                v = cell(r, col_of.get(f))
                if t in _DATE_TYPES:
                    rec[f] = normalize_date(v)
                elif t in _NUMERIC_TYPES:
                    val = normalize_amount(v)             # signed float
                    if val is not None and t in _INTEGER_TYPES and float(val).is_integer():
                        val = int(val)                    # integer type -> int
                    rec[f] = val
                else:
                    rec[f] = str(v).strip() if not _is_blank(v) else ""

        if cfg.row_keep_if_any:
            kept = any(_present(rec.get(f)) for f in keep_fields)
        else:
            # Row must satisfy the declared schema constraints: every critical
            # field present AND at least one from each require_any group.
            kept = (
                all(_present(rec.get(f)) for f in cfg.critical_fields)
                and all(
                    any(_present(rec.get(f)) for f in grp)
                    for grp in (cfg.require_any or [])
                )
            )

        # continuation: a row with only the continuation field (and nothing that
        # would keep it) folds into the record above it.
        if not kept and cont_field and _present(rec.get(cont_field)) and records:
            records[-1][cont_field] = (
                str(records[-1].get(cont_field, "")) + " " + str(rec[cont_field])).strip()
            continue

        if not kept:
            continue

        records.append(rec)
    return records


# --------------------------------------------------------------------------
# needs_review gate
# --------------------------------------------------------------------------
def evaluate_review(col_maps: list[ColumnMap], records: list[dict],
                    threshold: int = 80) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    mapped_fields = {m.field for m in col_maps if m.field}

    # critical: each configured critical field must be mapped
    for cf in CRITICAL_FIELDS:
        if cf not in mapped_fields:
            reasons.append(f"missing critical field: {cf}")

    # require_any: each configured group needs at least one mapped field
    for group in (_ACTIVE_CONFIG.require_any or []):
        if not (set(group) & mapped_fields):
            reasons.append(f"none of {group} was mapped")

    # low-confidence mapped columns
    for m in col_maps:
        if m.field and m.confidence < threshold and m.method != "exact":
            reasons.append(
                f"low-confidence column '{m.raw_header}' -> {m.field} "
                f"({m.confidence}, {m.method})"
            )

    # any fallback-resolved column is worth a human glance
    for m in col_maps:
        if m.field and m.method == "llm":
            reasons.append(f"fallback-resolved column '{m.raw_header}' -> {m.field}")

    # two mutually-exclusive numeric columns collapsed into one field — a likely
    # debit/credit pair a single-row header hid. Never let this pass silently.
    for m in col_maps:
        if m.method == "dup_pair":
            reasons.append(
                f"two numeric columns collapsed to one field near "
                f"'{m.raw_header}' — likely a debit/credit pair; review")

    # direction-column reconcile declared, amount mapped, but the flag column was
    # NOT found. That's fine if the amount carried a sign (records come out mixed);
    # it's dangerous only if everything landed on ONE side (an unsigned amount that
    # nothing disambiguated) — flag that instead of shipping an all-one-way result.
    _rec = _ACTIVE_CONFIG.reconcile or {}
    if _rec.get("direction") and _rec.get("signed"):
        if _rec["signed"] in mapped_fields and _rec["direction"] not in mapped_fields:
            nf, pf = _rec.get("negative"), _rec.get("positive")
            has_neg = any(r.get(nf) not in (None, "") for r in records)
            has_pos = any(r.get(pf) not in (None, "") for r in records)
            if not (has_neg and has_pos):
                reasons.append(
                    f"amount mapped but the direction column ('{_rec['direction']}') "
                    f"was not found and every row resolved to one side — cannot "
                    f"confirm debit/credit; review")

    if not records:
        reasons.append("no transaction rows extracted")

    return (len(reasons) > 0), reasons


# --------------------------------------------------------------------------
# Output serializers
# --------------------------------------------------------------------------
def _records_to_xlsx_bytes(records: list[dict]) -> bytes:
    """Serialize records to .xlsx bytes in-memory (no temp file)."""
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Standardized"
    headers = [disp for _, disp in OUTPUT_SCHEMA]
    ws.append(headers)
    for rec in records:
        ws.append([rec.get(fld) for fld, _ in OUTPUT_SCHEMA])
    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


def records_to_csv_bytes(records: list[dict], encoding: str = "utf-8") -> bytes:
    """Serialize records to CSV bytes."""
    bio = io.BytesIO()
    text = io.TextIOWrapper(bio, encoding=encoding, newline="")
    headers = [disp for _, disp in OUTPUT_SCHEMA]
    writer = csv.DictWriter(text, fieldnames=[f for f, _ in OUTPUT_SCHEMA])
    writer.writeheader()
    for rec in records:
        writer.writerow(rec)
    text.flush()
    return bio.getvalue()


def _write_output(path: str, records: list[dict]) -> None:
    """Write records to an .xlsx file on disk."""
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Standardized"
    headers = [disp for _, disp in OUTPUT_SCHEMA]
    ws.append(headers)
    for rec in records:
        ws.append([rec.get(fld) for fld, _ in OUTPUT_SCHEMA])
    wb.save(path)


# --------------------------------------------------------------------------
# AI integration
# --------------------------------------------------------------------------
AI_CONFIDENCE = 85  # below exact(100), at/above the fuzzy gate so it stands on its own


def _has_critical_gap(col_maps: list[ColumnMap]) -> bool:
    """True if the deterministic pass is missing a critical field — i.e. this
    looks like a new/unknown layout worth asking the AI about."""
    fields = {m.field for m in col_maps if m.field}
    if not CRITICAL_FIELDS.issubset(fields):
        return True
    for group in (_ACTIVE_CONFIG.require_any or []):
        if not (set(group) & fields):
            return True
    return False


def _should_ask_ai(col_maps: list[ColumnMap]) -> bool:
    """Whether to consult the AI matcher, per TABULARMAPPER_AI_FILL:
      - "all" (default): fire if ANY column is unmapped, so the AI fills
        non-critical leftovers (reference, secondary columns) too — not just
        critical gaps. A genuinely not-in-schema column just comes back null.
      - "critical": fire only when a critical field is missing (cheapest).
    """
    mode = os.getenv("TABULARMAPPER_AI_FILL", "all").strip().lower()
    if mode == "critical":
        return _has_critical_gap(col_maps)
    return any(m.field is None for m in col_maps)   # "all" (default)


def merge_ai_mapping(col_maps: list[ColumnMap], ai: dict) -> list[ColumnMap]:
    """Overlay an AI {col_index: field} mapping onto deterministic col_maps.

    Exact (100) matches are ground truth and are kept. The AI fills columns the
    deterministic pass could not place, without stealing a field an exact column
    already owns. Single-slot fields are de-duplicated with exact > ai priority.
    """
    exact_fields = {m.field for m in col_maps if m.method == "exact" and m.field}
    by_index = {m.col_index: m for m in col_maps}
    for ci, field in ai.items():
        m = by_index.get(ci)
        if m is None or field not in ALLOWED_FIELDS:
            continue
        if m.method == "exact":
            continue                      # never override ground truth
        if field in exact_fields:
            continue                      # an exact column already owns this field
        m.field = field
        m.method = "ai"
        m.confidence = AI_CONFIDENCE

    # de-dup single-slot fields: keep highest confidence, prefer exact then ai
    prio = {"exact": 3, "ai": 2, "cache": 2, "fuzzy": 1}
    best: dict[str, ColumnMap] = {}
    for m in col_maps:
        if not m.field:
            continue
        cur = best.get(m.field)
        if cur is None or (prio.get(m.method, 0), m.confidence) > \
                          (prio.get(cur.method, 0), cur.confidence):
            if cur is not None:
                cur.field, cur.method = None, "dup"
            best[m.field] = m
        else:
            m.field, m.method = None, "dup"
    return col_maps


def _schema_signature() -> str:
    """Short hash of the active schema (output fields + types, allowed fields,
    reconcile, and the config synonyms). The mapping cache is scoped by this, so
    changing the config — e.g. adding a field — invalidates stale entries for the
    same header instead of replaying an old mapping. Learned synonyms are NOT
    included, so learning doesn't churn the cache."""
    import hashlib
    payload = json.dumps({
        "fields": [[f, t] for f, t in _FIELD_TYPES.items()],
        "allowed": sorted(ALLOWED_FIELDS),
        "reconcile": _ACTIVE_CONFIG.reconcile,
        "synonyms": {k: sorted(v) for k, v in _ACTIVE_CONFIG.synonyms.items()},
    }, sort_keys=True, default=str)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


# --------------------------------------------------------------------------
# Core runner
# --------------------------------------------------------------------------
def _run(rows: list[list], source_label: str, out_path, llm_fallback,
         table_matcher, scan_limit, threshold, cache,
         output_format: OutputFormat, learn_store=None) -> ProcessResult:
    """Shared core: detect header -> map -> (AI) -> extract -> review -> output.
    Works on already-read `rows` so it is source-agnostic (path or stream)."""
    if not rows:
        return ProcessResult(source_label, None, 0, 0.0, [], [], True,
                             ["empty sheet"], {})

    hc = detect_header_row(rows, scan_limit=scan_limit)
    # Merge a wrapped header (a header-fragment row directly above the detected
    # one) so a split two-row header doesn't collapse two money columns into one.
    header = _merge_split_header(rows, hc.index)
    sample_rows = rows[hc.index + 1: hc.index + 6]

    from_cache = False
    col_maps = None
    # Scope the cache to the active schema AND the fuzzy gate: a different
    # threshold can change which columns map, so it must not reuse a mapping
    # computed at another threshold.
    schema_sig = f"{_schema_signature()}:t{threshold}"
    if cache is not None:
        cached = cache.get(header, namespace=schema_sig)
        if cached is not None:
            col_maps = cached
            from_cache = True

    if col_maps is None:
        col_maps = map_columns(header, sample_rows, llm_fallback=llm_fallback,
                               threshold=threshold)
        # Ask the AI to map the whole table (structure only) when the rules left
        # something unresolved. Trigger depends on TABULARMAPPER_AI_FILL:
        #   "all" (default) -> fire if ANY column is unmapped (fills reference,
        #                      secondary columns, etc. — not just critical gaps)
        #   "critical"      -> fire only when a critical field is missing
        if table_matcher is not None and _should_ask_ai(col_maps):
            ai = table_matcher(header, rows[hc.index + 1: hc.index + 46],
                               list(ALLOWED_FIELDS))
            if ai:
                col_maps = merge_ai_mapping(col_maps, ai)

    records = extract_records(rows, hc.index, col_maps)
    needs_review, reasons = evaluate_review(col_maps, records, threshold=threshold)

    # Only cache a freshly-computed mapping if it's trustworthy. Never persist an
    # unconfirmed fallback/low-confidence guess — that would let it be replayed
    # as if approved. (A human-approved mapping can be cached explicitly.)
    if cache is not None and not from_cache and not needs_review:
        cache.put(header, col_maps, namespace=schema_sig)

    result = ProcessResult(
        input_path=source_label, output_path=out_path, header_index=hc.index,
        header_score=hc.score, column_maps=col_maps, records=records,
        needs_review=needs_review, review_reasons=reasons,
        header_breakdown=hc.breakdown,
        output=OutputResult(records=records, format=output_format,
                            file_path=out_path),
    )

    # Learn AI-resolved headers into the vocabulary, then refresh matching so the
    # new phrases take effect immediately (next statement is an exact match).
    # Gated fields (debit/credit) go to the learn store's pending queue.
    if learn_store is not None and not from_cache:
        from .learn import learn_from_result
        learn_from_result(result, learn_store)
        apply_learned(learn_store)

    # For backward compat: still write file if out_path given and format is "file"
    if out_path and output_format == "file":
        _write_output(out_path, records)

    return result


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------
def process_file(
    path: str,
    out_path: Optional[str] = None,
    output_format: OutputFormat = "file",
    llm_fallback: Optional[Callable] = None,
    table_matcher: Optional[Callable] = None,
    scan_limit: int = 25,
    threshold: int = 80,
    cache: Optional["MappingCache"] = None,
    learn_store=None,
) -> ProcessResult:
    """Read an .xlsx from a filesystem `path` and map it.

    `output_format` controls the serialization of `result.output`:
      - "file"    : writes to `out_path` on disk, returns path string
      - "records" : raw Python list[dict] (default for streams)
      - "json"    : JSON string
      - "bytes"   : in-memory .xlsx bytes
      - "base64"  : base64-encoded .xlsx bytes

    `table_matcher(header_row, data_rows, allowed_fields) -> {col_index: field}`
    is the LLM path (see ai_matcher.OpenAICompatibleMatcher). It fires only when
    the deterministic pass leaves a critical gap AND the header isn't cached.
    """
    rows = _read_sheet(path)
    return _run(rows, path, out_path, llm_fallback, table_matcher,
                scan_limit, threshold, cache, output_format, learn_store)


def process_stream(
    data,
    out_path: Optional[str] = None,
    output_format: OutputFormat = "records",
    llm_fallback: Optional[Callable] = None,
    table_matcher: Optional[Callable] = None,
    scan_limit: int = 25,
    threshold: int = 80,
    cache: Optional["MappingCache"] = None,
    source_label: str = "<stream>",
    learn_store=None,
) -> ProcessResult:
    """Map an .xlsx received as raw bytes or a binary file-like object — no temp
    file, nothing written to disk. Ideal for a FastAPI UploadFile: pass
    `await file.read()` (bytes) or `file.file` (a stream) straight in.

    For bank data this is the preferred entry point: the statement is parsed
    entirely in memory and never lands on the filesystem.

    Default `output_format` is "records" since streams are typically consumed
    by an API that serializes its own response.
    """
    import io
    if isinstance(data, (bytes, bytearray)):
        fileobj = io.BytesIO(data)
    else:
        fileobj = data  # already a binary file-like object
    rows = _read_sheet(fileobj)
    return _run(rows, source_label, out_path, llm_fallback, table_matcher,
                scan_limit, threshold, cache, output_format, learn_store)


def decode_base64(data) -> bytes:
    """Decode a base64 string (or base64 bytes) of a spreadsheet into raw bytes,
    ready to hand to `process_stream` — a base64 input path without a second
    process wrapper: `process_stream(decode_base64(payload))`.

    Whitespace and newlines are tolerated, and a `data:...;base64,` URL prefix is
    stripped if present. `.xls` vs `.xlsx` is still detected downstream from the
    decoded magic bytes, so no filename is needed. Raises `ValueError` if the
    input isn't valid base64 or decodes to nothing.
    """
    import base64 as _b64
    import binascii
    if isinstance(data, str):
        s = data.strip()
        if s[:5].lower() == "data:":            # data URL -> keep the payload only
            s = s.split(",", 1)[-1]
        s = "".join(s.split())                  # drop embedded whitespace/newlines
        src = s.encode("ascii", "ignore")
    elif isinstance(data, (bytes, bytearray)):
        src = bytes(data)
    else:
        raise TypeError("decode_base64 expects a base64 str or bytes")
    try:
        decoded: bytes = _b64.b64decode(src, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("decode_base64: input is not valid base64") from exc
    if not decoded:
        raise ValueError("decode_base64: input decoded to empty bytes")
    return decoded


# --------------------------------------------------------------------------
# Internal sheet reader
# --------------------------------------------------------------------------
_OLE2_MAGIC = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"   # legacy .xls (compound file)


def _is_xls(src) -> bool:
    """True if `src` is a legacy binary .xls (not the OOXML .xlsx). Detects by
    extension for a path, or by the OLE2 magic bytes for a stream/bytes."""
    if isinstance(src, str):
        return src.lower().endswith(".xls")
    try:
        if hasattr(src, "read"):
            pos = src.tell(); head = src.read(8); src.seek(pos)
        else:
            head = bytes(src[:8])
        return head[:8] == _OLE2_MAGIC
    except Exception:
        return False


def _read_xls_tsv(src) -> list[list]:
    """Read a tab-delimited text file masquerading as .xls (common bank export).
    Cells that are whitespace-only are normalised to None."""
    import io
    if isinstance(src, str):
        with open(src, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    elif hasattr(src, "read"):
        raw = src.read()
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
    else:
        text = bytes(src).decode("utf-8", errors="replace")
    rows = []
    for line in text.splitlines():
        cells = line.split("\t")
        rows.append([c if c.strip() else None for c in cells])
    return rows


def _read_xls(src) -> list[list]:
    """Read a legacy .xls via xlrd (optional dep) into the same rows shape openpyxl
    produces — dates become datetime, blanks None.
    Falls back to TSV parsing when the file has an .xls extension but is actually
    a tab-delimited text export (common with SBI and other bank portals)."""
    try:
        import xlrd
    except ImportError as e:
        raise ImportError(
            "Reading legacy .xls files needs the 'xlrd' package. "
            "Install it with:  pip install 'xlrd>=2.0'"
        ) from e
    try:
        if isinstance(src, str):
            book = xlrd.open_workbook(src)
        else:
            data = src.read() if hasattr(src, "read") else bytes(src)
            book = xlrd.open_workbook(file_contents=data)
    except xlrd.XLRDError:
        # File has .xls extension but is actually plain text (e.g. SBI tab-delimited export).
        if not isinstance(src, str) and hasattr(src, "seek"):
            src.seek(0)
        return _read_xls_tsv(src)
    sheet = book.sheet_by_index(0)          # .xls has no reliable "active" flag -> first sheet
    rows: list[list] = []
    for r in range(sheet.nrows):
        row = []
        for c in range(sheet.ncols):
            cell = sheet.cell(r, c)
            v = cell.value
            if cell.ctype == xlrd.XL_CELL_DATE:
                try:
                    v = xlrd.xldate_as_datetime(v, book.datemode)
                except Exception:
                    v = None
            elif cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
                v = None
            row.append(v)
        rows.append(row)
    return rows


def _read_sheet(src) -> list[list]:
    # `src` may be a filesystem path OR a binary file-like object (BytesIO).
    # openpyxl handles .xlsx/.xlsm (both); .xls is a different binary format and
    # is routed to xlrd (optional [xls] extra).
    if _is_xls(src):
        return _read_xls(src)
    import openpyxl
    try:
        wb = openpyxl.load_workbook(src, read_only=True, data_only=True)
    except Exception:
        # Stream is not a ZIP/xlsx — could be a tab-delimited text file passed
        # as bytes (e.g. SBI .xls export decoded from base64).
        if hasattr(src, "seek"):
            src.seek(0)
        return _read_xls_tsv(src)
    ws = wb.active
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    wb.close()
    return rows