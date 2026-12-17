"""CPF Audit Assistant — single-file desktop GUI.



Run:
    python CPFAuditAssistant_single_v2.py

Requires config.yaml and gui_settings.yaml in the same directory.
"""
from __future__ import annotations


# =============================================================================
# MODULE: extractor.py
# =============================================================================

"""Certificate PDF extraction for OEKO-TEX STANDARD 100 certificates.

Pulls the fields an auditor keys in manually:
  - license (certificate) number
  - expiration date ("valid until")
  - certifying agent (institute)
  - certified entity (company) name
  - SCOPE text and PRODUCT CLASS
  - brand names mentioned in the scope

Design rule: extraction is evidence-based. Every extracted field carries the
snippet of certificate text it came from, so the auditor can verify at a
glance in the UI.
"""

import re
from dataclasses import dataclass, field, asdict
from typing import Optional

import fitz  # PyMuPDF


@dataclass
class ExtractedField:
    value: Optional[str]
    evidence: Optional[str] = None  # snippet of source text
    confidence: str = "high"        # high | medium | low


@dataclass
class CertificateData:
    license_number: ExtractedField
    expiration_date: ExtractedField      # ISO YYYY-MM-DD
    certifying_agent: ExtractedField
    entity_name: ExtractedField
    product_class: ExtractedField
    scope_text: Optional[str]
    brand_names: list[str] = field(default_factory=list)
    raw_text: str = ""
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("raw_text", None)  # not needed by the UI
        return d


# --------------------------------------------------------------------------
# text extraction
# --------------------------------------------------------------------------

def pdf_to_text(pdf_bytes: bytes) -> str:
    """Extract text from a PDF. Returns '' if the PDF has no text layer."""
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        pages = [page.get_text("text") for page in doc]
    return "\n".join(pages)


def _clean(text: str) -> str:
    # Normalize weird spacing and OCR-ish artifacts, keep line structure.
    text = text.replace("\u00ad", "")           # soft hyphen
    text = text.replace("\ufb01", "fi").replace("\ufb02", "fl")
    text = re.sub(r"[ \t]+", " ", text)
    return text


# --------------------------------------------------------------------------
# field parsers
# --------------------------------------------------------------------------

# e.g. 25.HCN.75532 (Hohenstein), 2076.OT.1234, SH025 158557 (TESTEX)
LICENSE_PATTERNS = [
    # "This certificate 25.HCN.75532 is valid until ..."
    re.compile(r"certificate\s+([0-9A-Z]{1,6}[.\- ][0-9A-Z]{1,6}[.\- ][0-9A-Z]{1,8})\s+is\s+valid", re.I),
    # dotted institute format: 25.HCN.75532
    re.compile(r"\b(\d{2}\.[A-Z]{1,5}\.\d{4,7})\b"),
    # TESTEX style: SH025 158557 / SH025-158557
    re.compile(r"\b([A-Z]{1,3}\d{3}[ \-]\d{5,7})\b"),
]

VALID_UNTIL_PATTERNS = [
    # "is valid until 31.07.2027"
    re.compile(r"valid\s+until\s+(\d{1,2})[./](\d{1,2})[./](\d{4})", re.I),
    # "valid until 2027-07-31"
    re.compile(r"valid\s+until\s+(\d{4})-(\d{2})-(\d{2})", re.I),
    # German "gültig bis 31.07.2027"
    re.compile(r"g[üu]ltig\s+bis\s+(\d{1,2})[./](\d{1,2})[./](\d{4})", re.I),
]


def _snippet(text: str, match: re.Match, radius: int = 60) -> str:
    start = max(0, match.start() - radius)
    end = min(len(text), match.end() + radius)
    return " ".join(text[start:end].split())


def extract_license_number(text: str) -> ExtractedField:
    for i, pat in enumerate(LICENSE_PATTERNS):
        m = pat.search(text)
        if m:
            number = m.group(1).strip()
            conf = "high" if i == 0 else "medium"
            return ExtractedField(number, _snippet(text, m), conf)
    return ExtractedField(None, None, "low")


def extract_expiration(text: str) -> ExtractedField:
    for pat in VALID_UNTIL_PATTERNS:
        m = pat.search(text)
        if m:
            g = m.groups()
            if len(g[0]) == 4:  # ISO order
                iso = f"{g[0]}-{g[1]}-{g[2]}"
            else:               # DD MM YYYY
                iso = f"{g[2]}-{int(g[1]):02d}-{int(g[0]):02d}"
            return ExtractedField(iso, _snippet(text, m), "high")
    return ExtractedField(None, None, "low")


def extract_certifying_agent(text: str, agents: dict[str, list[str]]) -> ExtractedField:
    low = text.lower()
    for canonical, aliases in agents.items():
        for alias in aliases:
            idx = low.find(alias.lower())
            if idx >= 0:
                snippet = " ".join(text[max(0, idx - 40): idx + len(alias) + 40].split())
                return ExtractedField(canonical, snippet, "high")
    return ExtractedField(None, None, "low")


def extract_entity_name(text: str) -> ExtractedField:
    # The certified company appears immediately before
    # "is granted the OEKO-TEX(R) STANDARD 100 certification".
    m = re.search(r"([^\n]+(?:\n[^\n]+)?)\s*\n\s*is granted the OEKO", text, re.I)
    if m:
        name = " ".join(m.group(1).split())
        return ExtractedField(name, _snippet(text, m, 20), "high")
    return ExtractedField(None, None, "low")


def extract_product_class(text: str) -> ExtractedField:
    m = re.search(r"PRODUCT CLASS\s*\n?\s*(I{1,3}V?|IV)\b([^\n]*)", text)
    if m:
        return ExtractedField(m.group(1), _snippet(text, m, 30), "high")
    return ExtractedField(None, None, "low")


def extract_scope(text: str) -> Optional[str]:
    # Scope text sits between the SCOPE heading and PRODUCT CLASS heading.
    m = re.search(r"\bSCOPE\b(.*?)\bPRODUCT CLASS\b", text, re.S | re.I)
    if m:
        return " ".join(m.group(1).split())
    return None


def extract_brand_names(scope: str | None) -> list[str]:
    if not scope:
        return []
    brands = re.findall(r"brand name[s]?\s*:\s*([A-Za-z0-9 &\-']+)", scope, re.I)
    cleaned = []
    for b in brands:
        # strip trademark chars and trailing junk
        b = re.sub(r"[®™Æ©]", "", b).strip().rstrip(",;")
        if b and b.upper() not in {c.upper() for c in cleaned}:
            cleaned.append(b)
    return cleaned


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------

def extract_certificate(pdf_bytes: bytes, agents: dict[str, list[str]]) -> CertificateData:
    raw = pdf_to_text(pdf_bytes)
    text = _clean(raw)
    warnings: list[str] = []

    if len(text.strip()) < 50:
        warnings.append(
            "PDF has no readable text layer (likely a scanned image). "
            "OCR is not enabled - fields must be entered manually."
        )

    scope = extract_scope(text)
    if scope is None:
        warnings.append("Could not locate SCOPE section - PT claim matching will be limited.")

    # SOP fail code CERTIFICATE_TYPE_INCORRECT: certificate conflicts with the
    # case. If this doesn't look like an OEKO-TEX document at all, warn.
    if len(text.strip()) >= 50 and "oeko" not in text.lower():
        other = [name for name, pat in
                 [("GOTS", r"\bGOTS\b|global organic textile"),
                  ("GRS", r"\bGRS\b|global recycled standard"),
                  ("RCS", r"\bRCS\b|recycled claim standard"),
                  ("OCS", r"\bOCS\b|organic content standard")]
                 if re.search(pat, text, re.I)]
        warnings.append(
            "Document does not mention OEKO-TEX"
            + (f" (looks like a {'/'.join(other)} certificate)" if other else "")
            + " - possible CERTIFICATE_TYPE_INCORRECT (certificate conflicts with the case)."
        )

    data = CertificateData(
        license_number=extract_license_number(text),
        expiration_date=extract_expiration(text),
        certifying_agent=extract_certifying_agent(text, agents),
        entity_name=extract_entity_name(text),
        product_class=extract_product_class(text),
        scope_text=scope,
        brand_names=extract_brand_names(scope),
        raw_text=text,
        warnings=warnings,
    )
    return data


# =============================================================================
# MODULE: matcher.py
# =============================================================================

"""PT claim validation against an OEKO-TEX certificate SCOPE.

Implements the SOP's Step 4/5 logic:
  1. Product type must match the certificate scope.
  2. Material composition must match (every claimed material, natural AND
     synthetic, must be covered by the scope).

Verdicts per claim:
  PASS                       - PT and materials both covered
  NO_PT_AND_MATERIAL_MATCH   - neither matches
  NO_PT_MATCH                - only product type mismatch
  NO_MATERIAL_MATCH          - only material mismatch
  SECONDARY_AUDIT            - tool is unsure; route to a human

Guiding principle: the tool only auto-decides when the evidence is clear.
Anything ambiguous (unknown material, unmapped product type, percentages
that don't add up) becomes SECONDARY_AUDIT rather than a guess.
"""

import json
import re
from dataclasses import dataclass, field, asdict
from typing import Optional


# --------------------------------------------------------------------------
# claim parsing
# --------------------------------------------------------------------------

@dataclass
class Material:
    name: str            # canonical name
    raw_name: str        # as written in the claim
    percent: Optional[float]           # exact %, or LOWER bound of a range
    percent_max: Optional[float] = None  # upper bound when a range was given
    certified: bool = False            # True when an RM/cert code is paired with this component


@dataclass
class Claim:
    index: int
    product_type: str
    composition_raw: str
    materials: list[Material] = field(default_factory=list)
    parse_warnings: list[str] = field(default_factory=list)


@dataclass
class ClaimResult:
    index: int
    product_type: str
    composition_raw: str
    verdict: str                 # PASS / NO_PT_MATCH / ... / SECONDARY_AUDIT
    pt_matched: Optional[bool]
    materials_matched: Optional[bool]
    reasons: list[str] = field(default_factory=list)
    evidence: Optional[str] = None   # scope segment that drove the decision

    def to_dict(self) -> dict:
        return asdict(self)


def parse_claims_blob(blob: str) -> list[Claim]:
    """Parse the PT claim JSON blocks as they appear in WorkflowApp.

    Accepts one JSON object, a JSON array, or multiple {...} blocks pasted
    together. Tolerates smart quotes and trailing commas.
    """
    cleaned = (
        blob.replace("\u201c", '"').replace("\u201d", '"')
            .replace("\u2018", "'").replace("\u2019", "'")
    )
    objects: list[dict] = []
    # Try whole-input JSON first (object or array)
    try:
        parsed = json.loads(cleaned)
        objects = parsed if isinstance(parsed, list) else [parsed]
    except (json.JSONDecodeError, ValueError):
        # Fall back to scanning for {...} blocks
        for m in re.finditer(r"\{[^{}]*\}", cleaned, re.S):
            block = re.sub(r",\s*}", "}", m.group(0))  # trailing comma
            try:
                objects.append(json.loads(block))
            except (json.JSONDecodeError, ValueError):
                continue

    claims = []
    for i, obj in enumerate(objects, start=1):
        pt = str(obj.get("product_type", "")).strip().strip('"')
        comp = str(obj.get("product_composition", "")).strip()
        claims.append(Claim(index=i, product_type=pt, composition_raw=comp))
    return claims


COMPONENT_PCT = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*([A-Za-z][A-Za-z \-()\/]*?)(?=,|;|$|\d)")
# "70-100% Organic Cotton", "70 – 80 % recycled polyester", "70 to 80% wool"
RANGE_PCT = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:-|\u2013|~|\bto\b)\s*(\d+(?:\.\d+)?)\s*%\s*"
    r"([A-Za-z][A-Za-z \-()\/]*?)(?=,|;|$|\d)"
)


def _normalize_composition(raw: str) -> str:
    """Normalise a product_composition string before regex parsing.

    Handles workflow-specific formatting quirks:
      • Literal \n / \r mid-string (text-box line breaks in WorkflowApp)
      • Certification reference codes in parens: (RM0267), (CU123456RCS) etc.
      • Bracket sub-type notation: other[paper] → other paper,
        metal[Stainless Steel] → metal Stainless Steel
    """
    t = raw.replace("\n", " ").replace("\r", " ")
    # Strip certification reference codes — patterns like (RM0267), (CU0123RCS)
    t = re.sub(r"\([A-Z]{1,4}\d+[A-Z0-9]*\)", "", t)
    # Flatten bracket sub-type notation: material[subtype] → material subtype
    t = re.sub(r"\[([^\]]*)\]", r" \1", t)
    # Treat + as a component separator (same as comma) —
    # RCS/GRS WorkflowApp claims use "50%ABS + 15%Other + 35%Metal" format
    t = t.replace("+", ",")
    # Collapse resulting multiple spaces
    return re.sub(r" +", " ", t).strip()


def parse_composition(claim: Claim, synonyms: dict[str, list[str]]) -> None:
    """Fill claim.materials from strings like '88% Nylon, 15% Elastane'.

    Range compositions ('70-100% Recycled Polyester') are parsed as
    min/max pairs - SOPs accept ranges only if matchable, so downstream
    logic treats them conservatively (lower bound) or routes to review.

    Composition strings from WorkflowApp may contain literal newlines and
    bracket sub-type notation (e.g. 'other[paper]', 'metal[Stainless Steel]')
    — these are normalised before regex parsing via _normalize_composition().
    """
    alias_to_canonical = {}
    for canonical, aliases in synonyms.items():
        for a in aliases:
            alias_to_canonical[a.lower()] = canonical

    def resolve(raw_name: str) -> str:
        raw = raw_name.strip().rstrip(",;").strip()
        key = re.sub(r"\s+", " ", raw.lower())
        canonical = alias_to_canonical.get(key)
        if canonical is None:
            for token in re.split(r"[ ()/\-]+", key):
                if token in alias_to_canonical:
                    canonical = alias_to_canonical[token]
                    break
        if canonical is None:
            canonical = key  # keep unknown material name as-is; flagged later
            claim.parse_warnings.append(f"Unknown material '{raw}' (no synonym mapping).")
        return canonical

    # Normalise before parsing — handles \n, bracket notation, cert codes
    text = _normalize_composition(claim.composition_raw)

    # Ranges FIRST, then remove them so the single-percent regex can't
    # misread '70-100% cotton' as '100% cotton'.
    for m in RANGE_PCT.finditer(text):
        low, high, raw_name = float(m.group(1)), float(m.group(2)), m.group(3)
        raw = raw_name.strip().rstrip(",;").strip()
        claim.materials.append(Material(resolve(raw), raw,
                                        min(low, high), max(low, high)))
        claim.parse_warnings.append(
            f"Range composition '{m.group(0).strip()}' - "
            "SOP accepts ranges only if matchable."
        )
    text = RANGE_PCT.sub("", text)

    for pct_str, raw_name in COMPONENT_PCT.findall(text):
        raw = raw_name.strip().rstrip(",;").strip()
        claim.materials.append(Material(resolve(raw), raw, float(pct_str)))

    if not claim.materials:
        claim.parse_warnings.append("No 'NN% material' components found in composition.")
        return

    # ── RCS/GRS per-component certification detection ─────────────────────────
    # WorkflowApp RCS/GRS claims attach one RM code per component:
    #   "50%ABS (RM0271) + 15%Other[PCBA] (RM0262) + 35%Metal[Aluminum] (RM0248)"
    # Count RM-style codes vs + separators; if every component has one, all are certified.
    _RM_RE = re.compile(r"\([A-Z]{1,4}\d+[A-Z0-9]*\)")
    rm_count  = len(_RM_RE.findall(claim.composition_raw))
    comp_count = claim.composition_raw.count("+") + 1
    if rm_count >= comp_count and rm_count > 0:
        for mat in claim.materials:
            mat.certified = True
        claim.parse_warnings.append(
            f"RCS/GRS: {rm_count} RM cert code(s) detected across {comp_count} component(s) — "
            "all materials flagged as certified content."
        )


# --------------------------------------------------------------------------
# scope parsing
# --------------------------------------------------------------------------

@dataclass
class ScopeSegment:
    """One product family in the scope, e.g.:

    'sleepwear set, casual pants, ... produced from knitted and woven fabric
     made of 100 % polyester, 100 % polyamide(nylon), 100 % viscose(rayon),
     or their mixtures, with or without elastane(spandex), ...'
    """
    text: str
    materials: set[str] = field(default_factory=set)   # canonical names
    mixtures_allowed: bool = False
    optional_materials: set[str] = field(default_factory=set)  # "with or without X"


def parse_scope(scope_text: str, synonyms: dict[str, list[str]],
                substitutions: Optional[dict[str, list[str]]] = None) -> list[ScopeSegment]:
    """`substitutions` implements OEKO-TEX SOP Appendix C: category words on
    the certificate stand for concrete materials (protein -> wool/silk,
    synthetic -> polyester/polyamide)."""
    alias_to_canonical = {}
    for canonical, aliases in synonyms.items():
        for a in aliases:
            alias_to_canonical[a.lower()] = canonical

    def find_materials(chunk: str) -> set[str]:
        low = chunk.lower()
        hits = set()
        # longest aliases first so 'bamboo viscose' wins over 'viscose'
        for alias in sorted(alias_to_canonical, key=len, reverse=True):
            if re.search(r"\b" + re.escape(alias) + r"\b", low):
                hits.add(alias_to_canonical[alias])
        # SOP Appendix C category words expand to concrete materials
        for category, expands_to in (substitutions or {}).items():
            if re.search(r"\b" + re.escape(category.lower()) + r"\b", low):
                hits.update(expands_to)
        return hits

    segments = []
    for part in re.split(r";", scope_text):
        part = part.strip()
        if not part:
            continue
        seg = ScopeSegment(text=part)
        low = part.lower()

        # "with or without elastane(spandex)" / "or blend with polyamide"
        for m in re.finditer(r"with or without ([a-z()\/ \-]+)", low):
            seg.optional_materials |= find_materials(m.group(1))
        for m in re.finditer(r"or blend(?:ed)? with ([a-z()\/ \-]+)", low):
            seg.optional_materials |= find_materials(m.group(1))

        seg.materials = find_materials(part) | seg.optional_materials
        seg.mixtures_allowed = _allows_mixtures(low, alias_to_canonical)
        if seg.materials:
            segments.append(seg)

    # If splitting produced nothing useful, treat whole scope as one segment.
    if not segments and scope_text.strip():
        seg = ScopeSegment(text=scope_text.strip())
        seg.materials = find_materials(scope_text)
        seg.mixtures_allowed = _allows_mixtures(scope_text.lower(), alias_to_canonical)
        segments.append(seg)
    return segments


def _allows_mixtures(low: str, alias_to_canonical: dict[str, str]) -> bool:
    """Does this scope segment describe blends?

    Certificates phrase it many ways: 'or their mixtures', 'or blend with',
    'partly mixtures with', 'mixed with', or slash notation like
    'polyamide/elastane'. Any of these means multi-material claims are in
    scope (as long as every claimed material is listed)."""
    if re.search(r"mixture|blend|\bmixed\b|\bmix\b", low):
        return True
    # slash-joined materials: "polyamide/elastane", "polyamide / polyester"
    for alias in alias_to_canonical:
        if re.search(r"\b" + re.escape(alias) + r"\s*/\s*[a-z]", low):
            return True
    return False


# --------------------------------------------------------------------------
# matching
# --------------------------------------------------------------------------

def _pt_keywords(product_type: str, pt_map: dict[str, list[str]]) -> Optional[list[str]]:
    key = product_type.upper().strip()
    if key in pt_map:
        return pt_map[key]
    # Graceful fallback for enums not yet in config.yaml. Try, in order:
    #   the enum as words ("TRACK_SUIT" -> "track suit"), its singular form,
    #   and each meaningful component word ("UNDERPANTS" -> "pants",
    #   "SWEAT_SHIRT" -> "sweat", "shirt") so compound names still land.
    guess = key.replace("_", " ").lower()
    if not guess:
        return None
    variants = [guess]
    if guess.endswith("s"):
        variants.append(guess[:-1])
    for token in re.split(r"[ _]", key.lower()):
        if len(token) >= 4 and token not in variants:
            variants.append(token)
            if token.endswith("s"):
                variants.append(token[:-1])
    # compound single words: try known suffixes ("underpants" -> "pants",
    # "raincoats" -> "coat"), checking both plural and singular forms
    singular = guess[:-1] if guess.endswith("s") else guess
    for suffix in ("pants", "shirt", "wear", "suit", "dress", "skirt", "coat",
                   "jacket", "shorts", "socks", "gloves", "scarf", "hat"):
        for form in (guess, singular):
            if form.endswith(suffix) and form != suffix and suffix not in variants:
                variants.append(suffix)
    return variants


def _segment_has_pt(segment: ScopeSegment, keywords: list[str]) -> bool:
    low = segment.text.lower()
    return any(kw.lower() in low for kw in keywords)


def _materials_covered(claim: Claim, segment: ScopeSegment) -> tuple[bool, list[str]]:
    """Every claimed material must be present in the segment's material set."""
    missing = [m.raw_name for m in claim.materials if m.name not in segment.materials]
    if missing:
        return False, missing
    if len(claim.materials) > 1 and not segment.mixtures_allowed:
        return False, ["blend claimed but scope segment does not allow mixtures"]
    return True, []


def evaluate_claim(
    claim: Claim,
    segments: list[ScopeSegment],
    pt_map: dict[str, list[str]],
    sum_tolerance: float = 2.0,
    banned_materials: list[str] | None = None,
) -> ClaimResult:
    result = ClaimResult(
        index=claim.index,
        product_type=claim.product_type,
        composition_raw=claim.composition_raw,
        verdict="SECONDARY_AUDIT",
        pt_matched=None,
        materials_matched=None,
    )

    # -- Banned materials: hard fail before any other check (OEKO-TEX S100 SOP)
    # bamboo and viscose/rayon are never accepted under OEKO-TEX Standard 100.
    # Check both parsed canonical name AND raw composition text for alias coverage.
    if banned_materials:
        _banned_set = {b.lower() for b in banned_materials}
        _hit = [m.raw_name for m in (claim.materials or []) if m.name.lower() in _banned_set]
        if not _hit:
            _raw_low = claim.composition_raw.lower()
            _hit = [b for b in banned_materials
                    if re.search(r"\b" + re.escape(b.lower()) + r"\b", _raw_low)]
        if _hit:
            result.verdict = "NO_MATERIAL_MATCH"
            result.reasons.append(
                f"Banned material detected ({', '.join(_hit)}) — automatic fail. "
                "Bamboo and viscose/rayon are not accepted under OEKO-TEX STANDARD 100 (SOP update)."
            )
            return result

    # -- sanity gates: anything unclear goes to a human -----------------
    if not claim.materials:
        result.reasons.append("Composition could not be parsed.")
        result.reasons.extend(claim.parse_warnings)
        return result

    unknown = [w for w in claim.parse_warnings if w.startswith("Unknown material")]
    if unknown:
        result.reasons.extend(unknown)
        result.reasons.append("Unknown material - routing to secondary audit.")
        return result

    # OEKO-TEX SOP demands an EXACT composition match; ranges are accepted
    # only if matchable against the certificate - a human call.
    if any(m.percent_max is not None for m in claim.materials):
        result.reasons.append(
            "Range composition detected - OEKO-TEX requires exact match "
            "(ranges only if matchable). Verify against the scope manually."
        )
        return result

    total = sum(m.percent for m in claim.materials if m.percent is not None)
    if abs(total - 100.0) > sum_tolerance:
        result.reasons.append(
            f"Composition percentages sum to {total:g}%, not 100% - needs human review."
        )
        return result

    keywords = _pt_keywords(claim.product_type, pt_map)
    if not keywords:
        result.reasons.append(f"No keyword mapping for product type '{claim.product_type}'.")
        return result

    # -- evaluate against every scope segment ---------------------------
    pt_any = False
    best_missing: list[str] | None = None
    for seg in segments:
        pt_ok = _segment_has_pt(seg, keywords)
        mat_ok, missing = _materials_covered(claim, seg)
        if pt_ok:
            pt_any = True
            if mat_ok:
                result.verdict = "PASS"
                result.pt_matched = True
                result.materials_matched = True
                result.evidence = seg.text[:400]
                result.reasons.append(
                    f"Product type '{claim.product_type}' and all materials "
                    f"({', '.join(m.raw_name for m in claim.materials)}) covered by scope."
                )
                return result
            if best_missing is None or len(missing) < len(best_missing):
                best_missing = missing
                result.evidence = seg.text[:400]

    # material match anywhere in scope (for fail-type distinction)
    mat_any = any(_materials_covered(claim, seg)[0] for seg in segments)

    result.pt_matched = pt_any
    result.materials_matched = mat_any
    if not pt_any and not mat_any:
        result.verdict = "NO_PT_AND_MATERIAL_MATCH"
        result.reasons.append("Neither product type nor material composition found in scope.")
    elif not pt_any:
        result.verdict = "NO_PT_MATCH"
        result.reasons.append(f"Product type '{claim.product_type}' not found in scope.")
    else:
        result.verdict = "NO_MATERIAL_MATCH"
        if best_missing:
            result.reasons.append(
                "Materials not covered by the matching scope segment: "
                + ", ".join(best_missing)
            )
        else:
            result.reasons.append("Material composition not covered by scope.")
    return result


def audit_claims(
    claims_blob: str,
    scope_text: Optional[str],
    synonyms: dict[str, list[str]],
    pt_map: dict[str, list[str]],
    sum_tolerance: float = 2.0,
    scope_substitutions: Optional[dict[str, list[str]]] = None,
    banned_materials: list[str] | None = None,
) -> dict:
    claims = parse_claims_blob(claims_blob)
    for c in claims:
        parse_composition(c, synonyms)

    if not scope_text:
        results = [
            ClaimResult(
                index=c.index, product_type=c.product_type,
                composition_raw=c.composition_raw, verdict="SECONDARY_AUDIT",
                pt_matched=None, materials_matched=None,
                reasons=["No scope text available from certificate."],
            )
            for c in claims
        ]
    else:
        segments = parse_scope(scope_text, synonyms, scope_substitutions)
        results = [evaluate_claim(c, segments, pt_map, sum_tolerance, banned_materials) for c in claims]

    any_pass = any(r.verdict == "PASS" for r in results)
    all_decided = all(r.verdict != "SECONDARY_AUDIT" for r in results)
    if any_pass:
        overall = {"audit_result": "PASS", "fail_reason": None}
    elif results and all_decided:
        overall = {"audit_result": "FAIL", "fail_reason": "ALL_ITEMS_REJECTED"}
    else:
        overall = {"audit_result": "NEEDS_REVIEW", "fail_reason": None}

    return {
        "claims": [r.to_dict() for r in results],
        "overall": overall,
        "counts": {
            "total": len(results),
            "pass": sum(1 for r in results if r.verdict == "PASS"),
            "fail": sum(1 for r in results if r.verdict.startswith("NO_")),
            "review": sum(1 for r in results if r.verdict == "SECONDARY_AUDIT"),
        },
    }


# =============================================================================
# MODULE: oekotex_client.py
# =============================================================================

"""OEKO-TEX ot-connector API client.

The ot-connector API has TWO auth layers (confirmed against the live API):

1. MUTUAL TLS - every request must present a client SSL certificate, or
   nginx answers "400 No required SSL certificate was sent".
   On Windows the team cert usually lives in the user certificate store
   (issuer "OEKO-TEX Connector CA") with a NON-EXPORTABLE private key, so
   requests/OpenSSL can't use it. We therefore shell out to Windows' native
   curl.exe, which talks to the store directly via Schannel:
       curl --cert "CurrentUser\\MY\\<thumbprint>" ...
   PEM / PFX file credentials are also supported for non-Windows setups.

2. OAuth2 password flow - POST /v1/auth/token with username/password
   (this is the Swagger "Authorize" step in the SOP), then send
   "Authorization: Bearer <token>" on each call.

Endpoints (from /v1/checks/openapi.json):
    GET /v1/checks/ots100/{number}   - STANDARD 100 certificate
    (also /leather, /step, /ecopassport, /mig, /bulk)

Response fields: number, product, status, valid_from, valid_to,
product_class, appendix, detail (= full scope text).

SOP Step 3.3 error handling implemented:
  - 401  -> re-authenticate once, retry
  - 404  -> normalize the license number (strip spaces), retry once
  - still 404 -> EXTERNAL_VERIFICATION_FAILED
"""

import json
import re
import subprocess
import urllib.parse
from dataclasses import dataclass, asdict
from typing import Optional

import requests


@dataclass
class VerificationResult:
    status: str                      # VERIFIED | EXTERNAL_VERIFICATION_FAILED | NOT_CONFIGURED | ERROR
    license_number: str
    valid_to: Optional[str] = None   # ISO date from the API
    valid_from: Optional[str] = None
    cert_status: Optional[str] = None    # API's own status field, e.g. "valid"
    product_class: Optional[str] = None
    scope_text: Optional[str] = None     # API 'detail' = full certificate scope
    company: Optional[str] = None
    detail: Optional[str] = None
    manual_check_url: Optional[str] = None
    raw: Optional[dict] = None

    def to_dict(self) -> dict:
        return asdict(self)


LABEL_CHECK_URL = "https://www.oeko-tex.com/en/label-check"


def normalize_number(number: str) -> str:
    """SOP 404 handling: remove spaces / stray characters."""
    return re.sub(r"\s+", "", number.strip())


def _discover_oekotex_thumbprint() -> str:
    """Find the OEKO-TEX Connector client cert in the Windows user store.

    Returns the thumbprint, or '' when no matching cert is installed
    (the client then falls back to manual mode).
    """
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-ChildItem Cert:\\CurrentUser\\My | "
             "Where-Object { $_.Issuer -like '*OEKO-TEX*' -and $_.HasPrivateKey } | "
             "Select-Object -First 1 -ExpandProperty Thumbprint"],
            capture_output=True, text=True, timeout=20,
        )
        thumb = proc.stdout.strip()
        return thumb if re.fullmatch(r"[0-9A-Fa-f]{40}", thumb) else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


class OekoTexClient:
    def __init__(self, cfg: dict):
        self.base_url = cfg.get("base_url", "https://ot-connector.oeko-tex.com").rstrip("/")
        self.lookup_path = cfg.get("lookup_path", "/v1/checks/ots100/{number}")
        self.token_path = cfg.get("token_path", "/v1/auth/token")
        self.username = cfg.get("username") or ""
        self.password = cfg.get("password") or ""
        self.timeout = cfg.get("timeout_seconds", 20)
        self.bearer_token = ""

        # mTLS credential - exactly one style should be set:
        self.windows_cert_thumbprint = cfg.get("windows_cert_thumbprint") or ""
        if self.windows_cert_thumbprint.strip().lower() == "auto":
            # Per-machine discovery: find the cert issued by the OEKO-TEX
            # Connector CA in the user's Windows certificate store, so the
            # same config.yaml works on every teammate's machine.
            self.windows_cert_thumbprint = _discover_oekotex_thumbprint()
        self.client_cert_pem = cfg.get("client_cert_pem") or ""
        self.client_key_pem = cfg.get("client_key_pem") or ""
        self.client_cert_pfx = cfg.get("client_cert_pfx") or ""
        self.pfx_password = cfg.get("pfx_password") or ""

        self._session: Optional[requests.Session] = None
        if self.client_cert_pem or self.client_cert_pfx:
            self._session = requests.Session()
            if self.client_cert_pem:
                self._session.cert = (
                    (self.client_cert_pem, self.client_key_pem)
                    if self.client_key_pem else self.client_cert_pem
                )
            else:
                from requests_pkcs12 import Pkcs12Adapter  # pip install requests-pkcs12
                self._session.mount(
                    self.base_url,
                    Pkcs12Adapter(
                        pkcs12_filename=self.client_cert_pfx,
                        pkcs12_password=self.pfx_password,
                    ),
                )

    # ------------------------------------------------------------------
    @property
    def has_client_cert(self) -> bool:
        return bool(
            self.windows_cert_thumbprint or self.client_cert_pem or self.client_cert_pfx
        )

    @property
    def configured(self) -> bool:
        return self.has_client_cert and bool(self.username and self.password)

    # -- low-level transport ------------------------------------------------
    def _request(self, method: str, url: str, headers: dict[str, str] | None = None,
                 form_data: dict[str, str] | None = None) -> tuple[int, str]:
        """Return (status_code, body). Uses curl.exe for Windows-store certs
        (non-exportable keys), requests for PEM/PFX file certs."""
        headers = headers or {}
        if self.windows_cert_thumbprint:
            cmd = [
                "curl.exe", "-s", "-w", "\n__HTTP_STATUS__:%{http_code}",
                "--max-time", str(self.timeout),
                "--cert", f"CurrentUser\\MY\\{self.windows_cert_thumbprint}",
                "-X", method.upper(), url,
            ]
            for k, v in headers.items():
                cmd += ["-H", f"{k}: {v}"]
            if form_data is not None:
                cmd += ["-H", "Content-Type: application/x-www-form-urlencoded",
                        "-d", urllib.parse.urlencode(form_data)]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout + 10)
            out = proc.stdout
            m = re.search(r"__HTTP_STATUS__:(\d+)\s*$", out)
            if not m:
                raise ConnectionError(f"curl failed: {proc.stderr.strip() or 'no response'}")
            return int(m.group(1)), out[: m.start()].strip()

        assert self._session is not None
        resp = self._session.request(
            method, url, headers=headers, data=form_data, timeout=self.timeout
        )
        return resp.status_code, resp.text

    # -- auth ------------------------------------------------------------
    def _authenticate(self) -> None:
        """OAuth2 password flow (the SOP's Swagger 'Authorize' step)."""
        status, body = self._request(
            "POST",
            self.base_url + self.token_path,
            form_data={
                "grant_type": "password",
                "username": self.username,
                "password": self.password,
            },
        )
        if status != 200:
            raise PermissionError(f"Token request failed (HTTP {status}): {body[:200]}")
        self.bearer_token = json.loads(body).get("access_token", "")

    def _get(self, number: str) -> tuple[int, str]:
        url = self.base_url + self.lookup_path.format(
            number=urllib.parse.quote(number, safe="")
        )
        headers = {"Accept": "application/json"}
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        return self._request("GET", url, headers=headers)

    # -- discovery ---------------------------------------------------------
    def fetch_openapi(self) -> dict:
        """Fetch the API's OpenAPI spec (needs the client cert configured)."""
        status, body = self._request(
            "GET", self.base_url + "/v1/checks/openapi.json",
            headers={"Accept": "application/json"},
        )
        if status != 200:
            raise ConnectionError(f"openapi.json returned HTTP {status}")
        return json.loads(body)

    # -- main entry point --------------------------------------------------
    def verify(self, license_number: str) -> VerificationResult:
        number = license_number.strip()
        if not self.configured:
            return VerificationResult(
                status="NOT_CONFIGURED",
                license_number=number,
                detail=(
                    "ot-connector credentials incomplete (need client cert "
                    "+ username/password). Verify manually via Label Check."
                ),
                manual_check_url=LABEL_CHECK_URL,
            )

        try:
            if not self.bearer_token:
                self._authenticate()
            status, body = self._get(number)

            # SOP: 401 -> re-authenticate and retry once
            if status == 401:
                self._authenticate()
                status, body = self._get(number)

            # SOP: 404 -> remove spaces / retype, retry once
            if status == 404:
                normalized = normalize_number(number)
                if normalized != number:
                    status, body = self._get(normalized)
                    number = normalized

            if status == 404:
                return VerificationResult(
                    status="EXTERNAL_VERIFICATION_FAILED",
                    license_number=number,
                    detail="Certificate not found in OEKO-TEX database (404 after retry).",
                    manual_check_url=LABEL_CHECK_URL,
                )
            if status != 200:
                return VerificationResult(
                    status="ERROR",
                    license_number=number,
                    detail=f"API returned HTTP {status}: {body[:200]}",
                    manual_check_url=LABEL_CHECK_URL,
                )

            data = json.loads(body)
            return VerificationResult(
                status="VERIFIED",
                license_number=number,
                valid_to=data.get("valid_to"),
                valid_from=data.get("valid_from"),
                cert_status=data.get("status"),
                product_class=data.get("product_class"),
                scope_text=data.get("detail"),
                raw=data,
            )
        except (ConnectionError, PermissionError, subprocess.TimeoutExpired,
                requests.RequestException, json.JSONDecodeError) as exc:
            return VerificationResult(
                status="ERROR",
                license_number=number,
                detail=f"API call failed: {exc}",
                manual_check_url=LABEL_CHECK_URL,
            )


def _normalize_scope(text: str) -> str:
    """Compare scopes ignoring whitespace, case and encoding artifacts."""
    return re.sub(r"[^a-z0-9%]", "", text.lower())


# =============================================================================
# MODULE: te_lookup.py
# =============================================================================

"""Textile Exchange scope certificate database lookup.

Automates SOP step 5.1.2a for GRS / RCS / OCS / RWS / GOTS audits:
  1. Navigates to textileexchange.org/find-certified-company/
  2. Clicks the "SC Number" tab
  3. Fills the TE-ID and triggers the magnifying-glass search
  4. Waits for the green "Success" confirmation
  5. Clicks the yellow "Search" button
  6. Clicks the first result in "Site Listing Results"
  7. Clicks "Get Details"
  8. Extracts: org name, address, facility names, product categories,
     material descriptions, and confirms PR0035 is present in Facility Data
  9. Cross-checks org name against the PDF entity name

Modes:
  GUI  — opens a new visible tab in the existing WorkflowBrowser Chrome context
          (user can watch, avoids bot-detection, uses the authenticated session)
  Web  — spins up a headless Chromium browser via asyncio.to_thread

All selectors follow a multi-strategy pattern:
  role/text based (most resilient) → CSS class heuristics → JS fallback.
  If any step fails gracefully the result is ERROR with a manual_check_url
  so the auditor still gets the TE-ID and a direct link.
"""


import re
from dataclasses import dataclass, field, asdict
from typing import Optional

TE_DATABASE_URL = "https://textileexchange.org/find-certified-company/"
_TE_TIMEOUT     = 30_000   # ms per Playwright wait
_TE_NAV_TIMEOUT = 60_000   # ms for page.goto


@dataclass
class TEVerificationResult:
    status: str              # VERIFIED | NOT_FOUND | PR0035_MISSING | ENTITY_MISMATCH | ERROR
    te_id: str
    org_name: Optional[str]           = None
    address: Optional[str]            = None
    facility_names: list[str]         = field(default_factory=list)
    product_categories: list[str]     = field(default_factory=list)
    materials: list[str]              = field(default_factory=list)
    has_pr0035: bool                  = False
    entity_match: Optional[bool]      = None   # None = not attempted
    detail: str                       = ""
    manual_check_url: str             = TE_DATABASE_URL

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# helpers shared with textiles.py  (already defined in single-file build –
# these are no-ops / overrides that keep the module self-contained)
# ---------------------------------------------------------------------------

_TE_LEGAL_SUFFIXES = {
    "ltd", "limited", "co", "company", "corp", "corporation", "inc",
    "incorporated", "llc", "gmbh", "bv", "b.v", "kg", "srl", "sa", "plc",
    "pvt", "private", "s.a", "s.r.l", "oy", "ab", "as", "aps", "pte",
}


def _te_normalize_entity(name: str) -> set[str]:
    tokens = re.split(r"[^a-z0-9]+", name.lower())
    return {t for t in tokens if t and t not in _TE_LEGAL_SUFFIXES}


def _te_names_match(name1: str, name2: str) -> bool:
    t1 = _te_normalize_entity(name1)
    t2 = _te_normalize_entity(name2)
    if not t1 or not t2:
        return False
    union = t1 | t2
    overlap = len(t1 & t2) / len(union) if union else 0.0
    return bool(t1 <= t2 or t2 <= t1 or overlap >= 0.6)


# ---------------------------------------------------------------------------
# main class
# ---------------------------------------------------------------------------

class TEDatabaseLookup:
    """Lookup a TE-ID on the Textile Exchange certification database.

    Usage – GUI mode (reuse existing Playwright context):
        result = TEDatabaseLookup().verify(te_id, context=browser._context,
                                           entity_name="Acme Textiles Ltd")

    Usage – standalone (headless Chromium, e.g. web app):
        result = TEDatabaseLookup(headless=True).verify(te_id)
    """

    def __init__(self, timeout_ms: int = _TE_TIMEOUT, headless: bool = True):
        self.timeout  = timeout_ms
        self.headless = headless

    # ------------------------------------------------------------------ public
    def verify(
        self,
        te_id: str,
        context=None,                 # existing Playwright BrowserContext
        entity_name: Optional[str] = None,
    ) -> TEVerificationResult:
        if not te_id:
            return TEVerificationResult(
                status="ERROR", te_id="",
                detail="No TE-ID extracted from the certificate.")

        normalized = _normalize_te_id(te_id)

        if context is not None:
            # GUI mode – new tab in existing Chrome
            page = context.new_page()
            result = self._lookup(page, normalized, entity_name)
            # Keep the tab open for AWAITING_MANUAL so the associate can use it
            if result.status != "AWAITING_MANUAL":
                try:
                    page.close()
                except Exception:
                    pass
            return result
        else:
            # Standalone mode – fresh headless browser
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=self.headless)
                try:
                    ctx = browser.new_context(
                        user_agent=(
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/124.0.0.0 Safari/537.36"
                        ),
                        locale="en-US",
                        viewport={"width": 1280, "height": 900},
                    )
                    page = ctx.new_page()
                    return self._lookup(page, normalized, entity_name)
                finally:
                    browser.close()

    # ----------------------------------------------------------------- steps
    def _lookup(self, page, te_id: str, entity_name: Optional[str]) -> TEVerificationResult:
        from playwright.sync_api import TimeoutError as PWTimeout

        # Mask automation fingerprints — textileexchange.org uses Cloudflare bot detection
        try:
            page.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
                Object.defineProperty(navigator, 'plugins',   {get: () => [1, 2, 3]});
            """)
        except Exception:
            pass

        # Semi-manual flow: open the TE tab for the associate; they search and
        # navigate to the detail page, then click "Fetch TE Data" in the tool.
        try:
            page.goto(TE_DATABASE_URL, wait_until="domcontentloaded", timeout=_TE_NAV_TIMEOUT)
            page.bring_to_front()
            # Dismiss cookie consent popup if present
            for _cookie_sel in [
                'button[class*="accept" i]', 'button[id*="accept" i]',
                'button:text-matches("accept all", "i")', 'button:text-matches("accept", "i")',
                '[class*="cookie"] button', '[id*="cookie"] button',
            ]:
                try:
                    btn = page.locator(_cookie_sel).first
                    if btn.is_visible(timeout=1500):
                        btn.click()
                        page.wait_for_timeout(500)
                        break
                except Exception:
                    continue
        except Exception as exc:
            return TEVerificationResult(
                status="ERROR", te_id=te_id,
                detail=f"Could not open Textile Exchange database: {exc}",
                manual_check_url=TE_DATABASE_URL)

        return TEVerificationResult(
            status="AWAITING_MANUAL",
            te_id=te_id,
            detail=(
                f"TE tab is open — click 'Certified Organization TE ID' tab, "
                f"type '{te_id}', press Enter, click the company row, "
                "then 'Get Details'. When the detail panel is visible, click "
                "'Fetch TE Data' in the tool."
            ),
            manual_check_url=TE_DATABASE_URL,
        )

    # ..................... individual step methods ...........................

    def _click_sc_tab(self, page) -> None:
        """Click the 'Certified Organization TE ID' tab (TE-XXXXXXXX lookups).

        The TE database page has five tabs:
          SC Number | Certified Organization TE ID | License Number |
          Certified Organization Name | Facility Name
        We search by the org-level TE-ID (e.g. TE-00354204), so we need
        the second tab, not SC Number.
        """
        from playwright.sync_api import TimeoutError as PWTimeout
        strategies = [
            # Playwright role-based (works when tabs are <button role="tab">)
            lambda: page.get_by_role("tab",
                name=re.compile(r"certified.*te.{0,6}id|te.{0,6}id", re.I)).click(timeout=5000),
            # Text-based — covers <li>, <a>, <div> tab patterns
            lambda: page.get_by_text(
                re.compile(r"certified\s+organization\s+te\s*id", re.I)).first.click(timeout=5000),
            # Partial text match fallback
            lambda: page.get_by_text(
                re.compile(r"organization\s+te\s*id", re.I)).first.click(timeout=5000),
            # Data-attribute patterns used by some React tab libs
            lambda: page.locator(
                '[data-value*="te-id" i], [data-tab*="te-id" i], '                '[id*="te-id"], [href*="te-id"]').first.click(timeout=3000),
        ]
        for fn in strategies:
            try:
                fn()
                import time; time.sleep(0.8)
                return
            except (PWTimeout, Exception):
                continue

    def _fill_te_id(self, page, te_id: str) -> bool:
        """Fill the TE-ID into the search input and trigger the initial search."""
        from playwright.sync_api import TimeoutError as PWTimeout
        selectors = [
            # TE database uses a single generic Search input for all tabs
            r'input[placeholder="Search"]',
            r'input[placeholder*="Search" i]',
            # Legacy / site-redesign fallbacks
            r'input[placeholder*="TE-"]',
            r'input[placeholder*="SC Number"]',
            r'input[placeholder*="scope certificate"]',
            r'input[placeholder*="certificate number" i]',
            r'[class*="sc-number"] input',
            r'[class*="sc_number"] input',
            r'input[name*="sc"]',
            r'input[name*="te_id"]',
            r'input[type="search"]',
        ]
        for sel in selectors:
            try:
                el = page.locator(sel).first
                if el.is_visible(timeout=3000):
                    el.clear()
                    el.fill(te_id)
                    # Magnifying-glass / initial search trigger (any of these)
                    self._trigger_initial_search(page, el)
                    # Wait for green Success confirmation
                    try:
                        page.wait_for_selector(
                            ':text-matches("success", "i"), '
                            '[class*="success"], [class*="valid-input"]',
                            timeout=8000)
                    except PWTimeout:
                        pass
                    return True
            except Exception:
                continue
        # Generic fallback: first visible text/search input on page
        try:
            for el in page.locator(
                    'input[type="text"], input[type="search"], '
                    'input:not([type])').all():
                if el.is_visible():
                    el.clear()
                    el.fill(te_id)
                    self._trigger_initial_search(page, el)
                    return True
        except Exception:
            pass
        return False

    def _trigger_initial_search(self, page, input_el) -> None:
        from playwright.sync_api import TimeoutError as PWTimeout
        # Try clicking an adjacent magnifying-glass / search icon button first
        for sel in [
            'button[aria-label*="search" i]',
            'button[class*="search"]',
            'button[class*="magnif"]',
            '[class*="search-icon"]',
            '[class*="magnify"]',
        ]:
            try:
                btn = page.locator(sel).first
                if btn.is_visible(timeout=1500):
                    btn.click()
                    return
            except (PWTimeout, Exception):
                continue
        # Fall back to Enter key on the input
        try:
            input_el.press("Enter")
        except Exception:
            pass

    def _click_search(self, page) -> None:
        """Click the yellow 'Search' button (distinct from the magnifying-glass)."""
        from playwright.sync_api import TimeoutError as PWTimeout
        strategies = [
            lambda: page.get_by_role(
                "button", name=re.compile(r"^Search$", re.I)).click(timeout=6000),
            lambda: page.locator(
                'button[class*="search-btn"], button[class*="search-button"], '
                'button[class*="btn-search"], input[type="submit"]').first.click(timeout=4000),
            lambda: page.locator(
                'button[class*="yellow"], button[class*="primary"]').first.click(timeout=3000),
        ]
        for fn in strategies:
            try:
                fn()
                return
            except (PWTimeout, Exception):
                continue

    def _page_says_not_found(self, page) -> bool:
        try:
            body = page.inner_text("body").lower()
            return any(p in body for p in (
                "no results", "no records found", "0 result",
                "no companies found", "not found", "no scope certificate",
                "could not be found", "no matching",
            ))
        except Exception:
            return False

    def _click_first_result(self, page) -> None:
        """Click the first row in 'Site Listing Results'."""
        from playwright.sync_api import TimeoutError as PWTimeout
        import time; time.sleep(1.0)
        strategies = [
            # Table-based results
            lambda: page.locator(
                '[class*="site-listing"] tr, [class*="listing-result"] tr, '
                '[class*="result-table"] tbody tr').first.click(timeout=5000),
            # Generic table row (skip header)
            lambda: page.locator('table tbody tr').first.click(timeout=5000),
            # Card / item results
            lambda: page.locator(
                '[class*="result-item"], [class*="listing-item"], '
                '[class*="result-row"]').first.click(timeout=5000),
            # Last resort: JS click on first result near the heading
            lambda: page.evaluate("""() => {
                const headings = [...document.querySelectorAll('*')].filter(
                    el => (el.innerText || '').trim().toLowerCase().includes('site listing'));
                if (!headings.length) return;
                let node = headings[0];
                for (let i = 0; i < 10 && node; i++) {
                    const rows = node.querySelectorAll('tr, [class*="item"], [class*="result"]');
                    if (rows.length) { rows[0].click(); return; }
                    node = node.nextElementSibling || node.parentElement?.nextElementSibling;
                }
            }"""),
        ]
        for fn in strategies:
            try:
                fn()
                import time; time.sleep(0.6)
                return
            except (PWTimeout, Exception):
                continue

    def _click_get_details(self, page) -> None:
        """Click the 'Get Details' button (top-right, enabled after row selection)."""
        from playwright.sync_api import TimeoutError as PWTimeout
        strategies = [
            lambda: page.get_by_role(
                "button", name=re.compile(r"get\s*details?", re.I)).click(timeout=8000),
            lambda: page.get_by_text(
                re.compile(r"get\s*details?", re.I)).first.click(timeout=6000),
            lambda: page.locator(
                'button[class*="detail"], [class*="get-detail"], '
                'button[class*="view-detail"]').first.click(timeout=5000),
        ]
        for fn in strategies:
            try:
                fn()
                import time; time.sleep(1.0)
                return
            except (PWTimeout, Exception):
                continue

    # ..................... extraction .......................................

    def _extract(self, page, te_id: str, entity_name: Optional[str]) -> TEVerificationResult:
        # Grab the details panel text (modal / side panel / inline block)
        details_text = self._get_details_text(page)

        org_name = _find_field(details_text, [
            r"organization\s+name\s*[:\-]\s*([^\n]+)",
            r"org(?:anization)?\s*[:\-]\s*([^\n]+)",
            r"company\s+name\s*[:\-]\s*([^\n]+)",
        ])

        address = _find_field(details_text, [
            r"address\s*[:\-]\s*([^\n]+(?:\n(?!\w[\w ]*\s*[:\-])[^\n]+){0,3})",
        ])

        # Facility Data section: look for PR0035 here first
        fac_m = re.search(
            r"facility\s+(?:data|names?|listing)[^\n]*\n([\s\S]{0,4000}?)"
            r"(?=\n\s*\n|\n\s*[A-Z][A-Za-z ]+\s*[:\-]|\Z)",
            details_text, re.I)
        facility_names: list[str] = []
        has_pr0035 = bool(re.search(r"\bPR0035\b", details_text))
        if fac_m:
            fac_block = fac_m.group(1)
            has_pr0035 = has_pr0035 or bool(re.search(r"\bPR0035\b", fac_block))
            facility_names = [
                ln.strip() for ln in fac_block.splitlines()
                if ln.strip() and len(ln.strip()) > 2
                and not re.match(r"^(PR\d|Standard|Certif|Scope)", ln.strip(), re.I)
            ]

        product_categories = _extract_list(details_text,
            r"product\s+categor(?:y|ies)\s*[:\-]?\s*([^\n]+(?:\n\s{2,}[^\n]+)*)")

        materials = _extract_list(details_text,
            r"material\s+(?:description|composition)\s*[:\-]?\s*([^\n]+(?:\n\s{2,}[^\n]+)*)")

        entity_match: Optional[bool] = None
        if entity_name and org_name:
            entity_match = _te_names_match(entity_name, org_name)

        # --- determine status ---
        if not org_name:
            return TEVerificationResult(
                status="ERROR", te_id=te_id,
                detail="Reached the TE database but could not parse the details panel. "
                       "Check manually.",
                manual_check_url=TE_DATABASE_URL)

        if not has_pr0035:
            status = "PR0035_MISSING"
            detail = (f"PR0035 NOT found in Facility Data for '{org_name}'. "
                      "Certificate is not at brand level — FAIL per SOP 5.1.2 (Brand Level check).")
        elif entity_match is False:
            status = "ENTITY_MISMATCH"
            detail = (f"Organization name '{org_name}' does not match the "
                      f"expected entity '{entity_name}'. "
                      "Audit result → FAIL / NO_SELLER_NAME_MATCH.")
        else:
            status = "VERIFIED"
            detail = (
                f"TE-ID verified. Org: {org_name}. PR0035: present."
                + (f" Entity match: confirmed." if entity_match else "")
            )

        return TEVerificationResult(
            status=status,
            te_id=te_id,
            org_name=org_name,
            address=address,
            facility_names=facility_names,
            product_categories=product_categories,
            materials=materials,
            has_pr0035=has_pr0035,
            entity_match=entity_match,
            detail=detail,
            manual_check_url=TE_DATABASE_URL,
        )

    def _get_details_text(self, page) -> str:
        """Try progressively larger containers until we find a useful block."""
        for sel in [
            '[role="dialog"]',
            '[class*="detail-panel"]',
            '[class*="detail-modal"]',
            '[class*="result-detail"]',
            '[class*="details"]',
            'main',
            '#root',
        ]:
            try:
                el = page.locator(sel).first
                if el.is_visible(timeout=2000):
                    t = el.inner_text()
                    if len(t.strip()) > 120:
                        return t
            except Exception:
                continue
        try:
            return page.inner_text("body")
        except Exception:
            return ""

    def _detect_search_frame(self, page):
        """Return the frame (Page or Frame) that contains the TE certification search form.

        The 'Find a Certified Company' page embeds the search UI inside a Power BI
        iframe.  We iterate all loaded frames and return the one that has a visible
        text/search input; if none is found we return the original page as fallback.
        """
        search_sels = [
            'input[placeholder="Search"]',
            'input[placeholder*="Search" i]',
            'input[type="search"]',
            'input[type="text"]',
        ]
        # Check main frame first
        for sel in search_sels:
            try:
                if page.locator(sel).first.is_visible(timeout=1500):
                    return page
            except Exception:
                continue
        # Check child frames (Power BI iframe and any others)
        for frame in page.frames:
            if frame == page.main_frame:
                continue
            for sel in search_sels:
                try:
                    if frame.locator(sel).first.is_visible(timeout=1500):
                        return frame
                except Exception:
                    continue
        return page  # fallback — main page



# ---------------------------------------------------------------------------
# module-level helpers
# ---------------------------------------------------------------------------

def _normalize_te_id(raw: str) -> str:
    """Ensure the TE-ID is in canonical 'TE-XXXXXXXX' format."""
    digits = re.sub(r"\D", "", raw.strip())
    return f"TE-{digits}" if digits else raw.strip()


def _find_field(text: str, patterns: list[str]) -> Optional[str]:
    for pat in patterns:
        m = re.search(pat, text, re.I)
        if m:
            return " ".join(m.group(1).strip().split())
    return None


def _extract_list(text: str, pattern: str) -> list[str]:
    m = re.search(pattern, text, re.I)
    if not m:
        return []
    return [item.strip() for item in re.split(r"[,;\n]", m.group(1)) if item.strip()]




# ---------------------------------------------------------------------------
# GOTS database lookup  (global-standards.org / global-trace-base.org API)
# ---------------------------------------------------------------------------

GOTS_DATABASE_URL = "https://global-standards.org/suppliers/certified-suppliers"
_GTB_API_BASE     = "https://www.global-trace-base.org/website-api/v2/certified-suppliers"


@dataclass
class GOTSVerificationResult:
    """Result of a GOTS database verification (SOP Step 6.2)."""
    status: str                           # VERIFIED | NOT_FOUND | ENTITY_MISMATCH | ERROR
    gots_license: Optional[str]  = None   # GTB licence number, e.g. GOTS-32644
    cb_license: Optional[str]    = None   # CB's own ref number
    org_name: Optional[str]      = None
    address: Optional[str]       = None
    certification_body: Optional[str] = None
    product_category: Optional[str]   = None
    product_details: Optional[str]    = None
    certificate_valid_until: Optional[str] = None
    entity_match: Optional[bool] = None   # None = not attempted
    detail: str = ""
    manual_check_url: str = GOTS_DATABASE_URL

    def to_dict(self) -> dict:
        return asdict(self)


class GOTSDatabaseLookup:
    """Look up a GOTS certificate via the Global Trace Base REST API.

    SOP Step 6.2:
        Find GOTS License Number -> Search in GOTS Database
        -> Confirm Contact, License & Other Data match.

    The GTB API is publicly accessible (no auth, no browser needed):
        GET {_GTB_API_BASE}?q={license_or_name}&limit=5
        GET {_GTB_API_BASE}/{system_id}

    The `q` parameter matches CB client number, GOTS licence number, and
    company name -- exactly what the GOTS database search box supports.

    No PR0035 check: that flag is TE-specific (GRS/RCS/OCS/RWS only).
    """

    _HEADERS = {
        "User-Agent": "Mozilla/5.0",
        "Accept":     "application/json",
        "Referer":    "https://global-standards.org/",
        "Origin":     "https://global-standards.org",
    }

    def __init__(self, timeout: int = 20):
        self.timeout = timeout

    # ------------------------------------------------------------------ public
    def verify(
        self,
        license_number: str,
        entity_name: Optional[str] = None,
    ) -> "GOTSVerificationResult":
        if not license_number:
            return GOTSVerificationResult(
                status="ERROR",
                detail="No GOTS license number provided -- verify manually.",
            )
        try:
            items = self._search(license_number)
            if not items and entity_name:
                items = self._search(entity_name)
            if not items:
                return GOTSVerificationResult(
                    status="NOT_FOUND",
                    gots_license=license_number,
                    detail=f"\'{license_number}\' not found in the GOTS database.",
                )

            detail_data = self._get_detail(items[0]["system_id"])
            if detail_data is None:
                return GOTSVerificationResult(
                    status="ERROR",
                    gots_license=license_number,
                    detail="Found in database but could not retrieve full record.",
                )

            org_name    = detail_data.get("company_name")
            valid_until = detail_data.get("certificate_valid_until")
            cb_name     = detail_data.get("certification_body")
            prod_cat    = detail_data.get("product_category")
            prod_det    = detail_data.get("product_details")
            addr_parts  = [detail_data.get(k) for k in
                           ("address1", "city", "state", "country") if detail_data.get(k)]
            address     = ", ".join(addr_parts) if addr_parts else None

            entity_match: Optional[bool] = None
            if entity_name and org_name:
                entity_match = _te_names_match(entity_name, org_name)

            if entity_match is False:
                return GOTSVerificationResult(
                    status="ENTITY_MISMATCH",
                    gots_license=detail_data.get("gtb_license_number"),
                    cb_license=detail_data.get("cb_license_number"),
                    org_name=org_name, address=address,
                    certification_body=cb_name,
                    product_category=prod_cat, product_details=prod_det,
                    certificate_valid_until=valid_until,
                    entity_match=entity_match,
                    detail=(
                        f"Organization \'{org_name}\' does not match \'{entity_name}\' "
                        "-- FAIL / NO_SELLER_NAME_MATCH."
                    ),
                )

            return GOTSVerificationResult(
                status="VERIFIED",
                gots_license=detail_data.get("gtb_license_number"),
                cb_license=detail_data.get("cb_license_number"),
                org_name=org_name, address=address,
                certification_body=cb_name,
                product_category=prod_cat, product_details=prod_det,
                certificate_valid_until=valid_until,
                entity_match=entity_match,
                detail=(
                    f"GOTS database verified. Org: {org_name}. "
                    f"GOTS licence: {detail_data.get('gtb_license_number')}. "
                    f"Valid until: {valid_until}."
                    + (" Entity match: confirmed." if entity_match else "")
                ),
            )

        except Exception as exc:
            return GOTSVerificationResult(
                status="ERROR",
                gots_license=license_number,
                detail=f"GOTS database lookup failed: {exc}. Verify manually.",
            )

    # ----------------------------------------------------------------- helpers
    def _search(self, query: str) -> list:
        import urllib.parse as _up
        import requests as _req
        url = f"{_GTB_API_BASE}?q={_up.quote(query)}&limit=5"
        resp = _req.get(url, headers=self._HEADERS, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json().get("items", [])

    def _get_detail(self, system_id: str) -> Optional[dict]:
        import urllib.parse as _up
        import requests as _req
        url = f"{_GTB_API_BASE}/{_up.quote(system_id, safe='')}"
        resp = _req.get(url, headers=self._HEADERS, timeout=self.timeout)
        return resp.json() if resp.status_code == 200 else None


# =============================================================================
# MODULE: textiles.py
# =============================================================================

"""Textiles SOP support: GRS, RCS 100, RCS Blended, OCS, RWS (+ GOTS).

These certifications follow the CPF Textiles Audit SOP, which differs from
the OEKO-TEX SOP in every check:

  5.1.2a  TE-ID & certificate validity - find the TE-ID (TE-XXXXXXXX) on the
          scope certificate and verify it on textileexchange.org. There is
          no public API, so the tool extracts the TE-ID and gives the
          auditor a database link (manual step for now).
  5.1.2c  Certification body must match the workflow dropdown
          -> CERTIFYING_AGENT_INVALID
  5.1.2d  Expiration: FAIL if expired OR expiring within 1 month
          -> CERTIFICATE_EXPIRED
  5.1.2e  PT & composition:
          - certified (recycled/organic) content must be > threshold
            (50% for GRS/RCS/OCS/RWS, 70% for GOTS)
            -> INSUFFICIENT_CERTIFIED_CONTENT
          - no composition percentage on the claim = FAIL
          - bamboo = FAIL (always)
          - certificate covers only intermediate goods (fabric/yarn) = FAIL
          - fail codes: NO_CLAIM_MATCH / NO_MATERIAL_MATCH / NO_PT_MATCH /
            PT_DEFINITION_UNCLEAR
"""

import re
from dataclasses import dataclass, field, asdict
from datetime import date, timedelta
from typing import Optional



# ==========================================================================
# extraction (scope certificates issued by Control Union, SCS, Intertek...)
# ==========================================================================

@dataclass
class TextileCertificateData:
    te_id: ExtractedField
    certificate_number: ExtractedField
    standard: ExtractedField          # GRS / RCS / OCS / RWS / GOTS as printed
    certification_body: ExtractedField
    expiration_date: ExtractedField   # ISO YYYY-MM-DD
    entity_name: ExtractedField
    products_text: Optional[str]      # products/annex section used for matching
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


TE_ID_PATTERN = re.compile(r"\b(TE[- ]?\d{6,10})\b", re.I)

CERT_NO_PATTERNS = [
    re.compile(r"(?:scope\s+)?certificate\s+(?:number|no\.?|nr\.?)\s*:?\s*([A-Z0-9][A-Z0-9\-/\.]{4,40})", re.I),
    re.compile(r"\b(CU\d{6,9}[A-Z]{2,4}[-\d]*)\b"),  # Control Union style
]

STANDARD_PATTERNS = [
    (re.compile(r"global recycled standard|(?<![A-Z])GRS(?![A-Z])"), "GRS"),
    (re.compile(r"recycled claim standard|(?<![A-Z])RCS(?![A-Z])"), "RCS"),
    (re.compile(r"organic content standard|(?<![A-Z])OCS(?![A-Z])"), "OCS"),
    (re.compile(r"responsible wool standard|(?<![A-Z])RWS(?![A-Z])"), "RWS"),
    (re.compile(r"global organic textile standard|(?<![A-Z])GOTS(?![A-Z])"), "GOTS"),
]

EXPIRY_PATTERNS = [
    re.compile(r"valid\s+(?:through|until|to)\s*:?\s*(\d{4})-(\d{2})-(\d{2})", re.I),
    re.compile(r"valid\s+(?:through|until|to)\s*:?\s*(\d{1,2})[./-](\d{1,2})[./-](\d{4})", re.I),
    re.compile(r"expiry\s+date\s*:?\s*(\d{4})-(\d{2})-(\d{2})", re.I),
    re.compile(r"expiry\s+date\s*:?\s*(\d{1,2})[./-](\d{1,2})[./-](\d{4})", re.I),
    # "valid until 14 May 2027" style
    re.compile(r"valid\s+(?:through|until|to)\s*:?\s*(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", re.I),
]

MONTHS = {m.lower()[:3]: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"], start=1)}


def _parse_expiry(text: str) -> ExtractedField:
    for pat in EXPIRY_PATTERNS:
        m = pat.search(text)
        if not m:
            continue
        g = m.groups()
        try:
            if g[1].isalpha():                       # "14 May 2027"
                month = MONTHS.get(g[1].lower()[:3])
                if not month:
                    continue
                iso = f"{g[2]}-{month:02d}-{int(g[0]):02d}"
            elif len(g[0]) == 4:                     # ISO order
                iso = f"{g[0]}-{g[1]}-{g[2]}"
            else:                                    # DD MM YYYY
                iso = f"{g[2]}-{int(g[1]):02d}-{int(g[0]):02d}"
        except (ValueError, IndexError):
            continue
        return ExtractedField(iso, _snippet(text, m), "high")
    return ExtractedField(None, None, "low")


def _extract_products_section(text: str) -> Optional[str]:
    """Extract the certified products section from a TE scope certificate.

    Handles multi-page Intertek/Control Union formats where the products table
    spans several pages, each ending with a repeated 'Place and Date of Issue'
    footer that would previously cut off extraction after the first page.
    """
    # Step 1: find the start of the products section
    hdr = re.search(
        r"(?:products?\s*(?:annex|appendix|list)|certified products?|"
        r"following products are covered|"
        r"product\s*categories?)",
        text, re.I,
    )
    if not hdr:
        return None

    body = text[hdr.start():]

    # Step 2: find the end — stop at Site Appendix, brand names section,
    # or authentication footer (all mark the end of the products table)
    end_m = re.search(
        r"(?:site\s*appendix|the following (?:brand|facilit|site)"
        r"|this scope certificate provides no proof"
        r"|to authenticate this certificate)",
        body, re.I,
    )
    section = body[:end_m.start()] if end_m else body[:12000]

    # Step 3: strip repeated page footers
    # Pattern: "Place and Date of Issue ... Page N of M"
    section = re.sub(
        r"Place and Date of Issue.*?Page\s+\d+\s+of\s+\d+",
        " ", section, flags=re.I | re.S,
    )
    # Strip trailing boilerplate lines from each page
    section = re.sub(
        r"(?:Last Updated|Extended Until|Status:\s*Valid|"
        r"This electronically issued|TE-ID:\s*TE-\d+)[^\n]*",
        " ", section, flags=re.I,
    )

    cleaned = " ".join(section.split())
    return cleaned if len(cleaned) > 30 else None


def extract_textile_certificate(pdf_bytes: bytes, bodies: dict[str, list[str]]) -> TextileCertificateData:
    text = _clean(pdf_to_text(pdf_bytes))
    warnings: list[str] = []
    if len(text.strip()) < 50:
        warnings.append(
            "PDF has no readable text layer (likely a scanned image). "
            "Fields must be entered manually."
        )

    # TE-ID (SOP 5.1.2a - this is also the WorkflowApp output value)
    m = TE_ID_PATTERN.search(text)
    te_id = (
        ExtractedField("TE-" + re.sub(r"\D", "", m.group(1)), _snippet(text, m), "high")
        if m else ExtractedField(None, None, "low")
    )

    # certificate number
    cert_no = ExtractedField(None, None, "low")
    for pat in CERT_NO_PATTERNS:
        m = pat.search(text)
        if m:
            cert_no = ExtractedField(m.group(1).strip().rstrip("."), _snippet(text, m), "medium")
            break

    # standard
    standard = ExtractedField(None, None, "low")
    for pat, name in STANDARD_PATTERNS:
        m = pat.search(text)
        if m:
            standard = ExtractedField(name, _snippet(text, m), "high")
            break

    # certification body (SOP 5.1.2c)
    cb = ExtractedField(None, None, "low")
    low = text.lower()
    for canonical, aliases in bodies.items():
        for alias in aliases:
            idx = low.find(alias.lower())
            if idx >= 0:
                cb = ExtractedField(
                    canonical,
                    " ".join(text[max(0, idx - 40): idx + len(alias) + 40].split()),
                    "high",
                )
                break
        if cb.value:
            break

    # entity: line before "has been inspected/assessed/certified"
    m = re.search(r"([^\n]{4,120})\s*\n\s*(?:has been (?:inspected|assessed|certified)|is certified)", text, re.I)
    entity = (
        ExtractedField(" ".join(m.group(1).split()), _snippet(text, m, 20), "medium")
        if m else ExtractedField(None, None, "low")
    )

    products = _extract_products_section(text)
    if products is None:
        warnings.append("Could not locate the certified products section - claim matching will be limited.")

    return TextileCertificateData(
        te_id=te_id,
        certificate_number=cert_no,
        standard=standard,
        certification_body=cb,
        expiration_date=_parse_expiry(text),
        entity_name=entity,
        products_text=products,
        warnings=warnings,
    )


# ==========================================================================
# certificate-level checks
# ==========================================================================

def check_certificate_type(standard_value: Optional[str], expected: list[str]) -> dict:
    """SOP fail code CERTIFICATE_TYPE_INCORRECT: 'Certificate conflict with
    case or out of scope' - e.g. a GOTS certificate uploaded on a GRS case."""
    if not expected:
        return {"status": "OK", "detail": "No expected standards configured."}
    if not standard_value:
        return {"status": "UNKNOWN",
                "detail": "Could not detect the standard on the certificate - check manually."}
    if standard_value.upper() in {e.upper() for e in expected}:
        return {"status": "OK",
                "detail": f"Certificate standard '{standard_value}' matches the case."}
    return {"status": "FAIL", "fail_reason": "CERTIFICATE_TYPE_INCORRECT",
            "detail": (f"Certificate is for '{standard_value}' but the case expects "
                       f"{'/'.join(expected)} - certificate conflicts with the case.")}


def products_are_intermediate_only(products_text: Optional[str],
                                   intermediate_kw: list[str],
                                   end_product_kw: list[str]) -> bool:
    """SOP: certificate not at end-product level (e.g. 'Knitted fabric')
    -> the WHOLE case fails with CERTIFICATE_PT_DEFINITION_UNCLEAR."""
    if not products_text:
        return False
    plow = products_text.lower()
    has_end = any(kw in plow for kw in end_product_kw)
    has_intermediate = any(re.search(r"\b" + re.escape(kw) + r"\b", plow)
                           for kw in intermediate_kw)
    return has_intermediate and not has_end


def check_expiry(expiration_iso: Optional[str], buffer_days: int, today: Optional[date] = None) -> dict:
    """SOP 5.1.2d: FAIL if expired or expiring within `buffer_days`."""
    today = today or date.today()
    if not expiration_iso:
        return {"status": "UNKNOWN", "detail": "No expiration date extracted - check manually."}
    try:
        exp = date.fromisoformat(expiration_iso)
    except ValueError:
        return {"status": "UNKNOWN", "detail": f"Unparseable expiration date '{expiration_iso}'."}
    if exp < today:
        return {"status": "FAIL", "fail_reason": "CERTIFICATE_EXPIRED",
                "detail": f"Certificate expired on {exp.isoformat()}."}
    if exp <= today + timedelta(days=buffer_days):
        return {"status": "FAIL", "fail_reason": "CERTIFICATE_EXPIRED",
                "detail": f"Certificate expires {exp.isoformat()} - within {buffer_days} days."}
    return {"status": "OK", "detail": f"Valid until {exp.isoformat()}."}


def check_certification_body(cb_value: Optional[str], bodies: dict[str, list[str]]) -> dict:
    """SOP 5.1.2c: CB must match the workflow dropdown list."""
    if not cb_value:
        return {"status": "UNKNOWN",
                "detail": "No certification body recognized on the certificate - check manually."}
    if cb_value in bodies:
        return {"status": "OK", "detail": f"Certification body '{cb_value}' is in the accepted list."}
    return {"status": "FAIL", "fail_reason": "CERTIFYING_AGENT_INVALID",
            "detail": f"'{cb_value}' is not in the accepted certification body list."}


# Legal-form noise dropped before comparing entity names.
_LEGAL_SUFFIXES = {
    "ltd", "limited", "co", "company", "corp", "corporation", "inc",
    "incorporated", "llc", "gmbh", "bv", "b.v", "kg", "srl", "sa", "plc",
    "pvt", "private", "s.a", "s.r.l", "oy", "ab", "as", "aps", "pte",
}


def _normalize_entity(name: str) -> set[str]:
    tokens = re.split(r"[^a-z0-9]+", name.lower())
    return {t for t in tokens if t and t not in _LEGAL_SUFFIXES}


def _strip_to_alpha(name: str) -> str:
    """Remove ALL spaces/punctuation and lowercase — concatenated string.

    Handles API names that arrive without spaces, e.g.:
      API:  'yiwushizhongyundianzishangwuyouxiangongsi'
      PDF:  'Yiwu Shi Zhongyun Dianzi Shangwu You Xian Gong Si Co., Ltd.'
    Both strip to the same string after lowercasing + removing non-alphanumeric.
    """
    return re.sub(r"[^a-z0-9]", "", name.lower())


def check_entity_names(provided_names: list[str], cert_entity: Optional[str]) -> dict:
    """SOP 6.3 / 5.1.2b: legal entity / brand names from the task must match
    the certificate holder -> NO_SELLER_NAME_MATCH on mismatch.

    Two-pass matching:
      Pass 1 (token-based): drops legal-form suffixes, compares token sets --
        handles 'Co., Ltd.' vs 'Co Ltd' vs nothing formatting differences.
      Pass 2 (letter-by-letter): strips ALL spaces and punctuation then
        compares the concatenated lowercase string -- handles API names that
        arrive without spaces (e.g. 'yiwushizhongyun...') vs the spaced PDF
        entity name.
    No names provided -> manual check.
    """
    provided = [n.strip() for n in provided_names if n.strip()]
    if not provided:
        return {"status": "UNKNOWN",
                "detail": "No legal entity / brand names provided - check manually."}
    if not cert_entity:
        return {"status": "UNKNOWN",
                "detail": "No entity name extracted from the certificate - check manually."}

    cert_tokens   = _normalize_entity(cert_entity)
    cert_stripped = _strip_to_alpha(cert_entity)

    for name in provided:
        # Pass 1: token-based (formatting-tolerant)
        tokens = _normalize_entity(name)
        if tokens:
            overlap = len(tokens & cert_tokens) / len(tokens | cert_tokens)
            if tokens <= cert_tokens or cert_tokens <= tokens or overlap >= 0.6:
                return {"status": "OK",
                        "detail": f"'{name}' matches certificate holder '{cert_entity}'."}
        # Pass 2: letter-by-letter (space-less API names vs spaced PDF names)
        name_stripped = _strip_to_alpha(name)
        if name_stripped and cert_stripped and name_stripped == cert_stripped:
            return {"status": "OK",
                    "detail": (f"'{name}' matches certificate holder '{cert_entity}' "
                               "(letter-by-letter match).")}
    return {"status": "FAIL", "fail_reason": "NO_SELLER_NAME_MATCH",
            "detail": (f"None of the provided names match the certificate "
                       f"holder '{cert_entity}'. Provided: {', '.join(provided)}")}


# ==========================================================================
# PT claim rules (SOP 5.1.2e)
# ==========================================================================

def _certified_percent(claim: Claim, certified_keywords: list[str],
                       certified_materials: list[str]) -> tuple[float, float]:
    """(min, max) certified-content percentage. min == max unless the claim
    used a range like '70-100% Recycled Polyester'."""
    low_total = high_total = 0.0
    for mat in claim.materials:
        raw_low = mat.raw_name.lower()
        # mat.certified=True when every component in the claim has an RM cert code
        # (RCS/GRS per-component certification, detected in parse_composition)
        certified = (mat.certified
                     or any(kw in raw_low for kw in certified_keywords)
                     or mat.name in certified_materials)   # e.g. RWS: wool itself
        if certified:
            low_total += mat.percent or 0.0
            high_total += (mat.percent_max if mat.percent_max is not None
                           else mat.percent) or 0.0
    return low_total, high_total


def evaluate_textile_claim(
    claim: Claim,
    products_text: Optional[str],
    profile: dict,
    pt_map: dict[str, list[str]],
    intermediate_kw: list[str],
    end_product_kw: list[str],
    banned_aliases: Optional[dict[str, str]] = None,
) -> dict:
    reasons: list[str] = []
    verdict = "SECONDARY_AUDIT"

    def result(v: str) -> dict:
        return {
            "index": claim.index,
            "product_type": claim.product_type,
            "composition_raw": claim.composition_raw,
            "verdict": v,
            "reasons": reasons,
            "evidence": (products_text or "")[:400] if products_text else None,
        }

    # --- Banned materials = FAIL, always (checked first, even without
    # percentages). Per SOP: bamboo, viscose/rayon, bamboo-derived materials.
    # Driven by profile `banned_materials` (canonical names); `banned_aliases`
    # maps every alias -> canonical so "Rayon" is caught as viscose.
    banned_aliases = banned_aliases or {"bamboo": "bamboo"}
    banned_canonicals = set(banned_aliases.values())
    hit = {banned_aliases[m.name] for m in claim.materials if m.name in banned_aliases}
    raw_low = claim.composition_raw.lower()
    hit |= {canon for alias, canon in banned_aliases.items()
            if re.search(r"\b" + re.escape(alias) + r"\b", raw_low)}
    if hit:
        reasons.append(
            f"Banned material ({', '.join(sorted(hit))}) - automatic fail per SOP "
            "(bamboo / viscose / rayon / bamboo-derived)."
        )
        return result("NO_MATERIAL_MATCH")

    # --- Ignored materials (OEKO-TEX SOP: hardware/steel = ignore completely)
    # Strip ignored materials from the claim before further checks
    ignored = {ig.lower() for ig in (profile.get("ignored_materials") or
                                      CONFIG.get("ignored_materials", []))}
    if ignored:
        claim.materials = [m for m in claim.materials
                           if not any(ig in m.name.lower() or ig in m.raw_name.lower()
                                      for ig in ignored)]

    # --- No composition % = FAIL
    if not claim.materials or any(m.percent is None for m in claim.materials):
        reasons.append("No composition percentage on the claim - FAIL per Textiles SOP.")
        return result("NO_CLAIM_MATCH")

    # --- certified content threshold (> 50% or > 70%)
    # Ranges (SOP: "ranges accepted if matchable"): judge by the LOWER bound;
    # if only the upper bound clears the threshold, a human decides.
    certified_keywords = [k.lower() for k in profile.get("certified_keywords", [])]
    certified_materials = profile.get("certified_materials", [])
    threshold = profile.get("min_certified_percent", 50)
    # threshold_inclusive=true means the threshold itself passes (GOTS: ≥70% passes, i.e. <70% fails)
    threshold_inclusive = profile.get("threshold_inclusive", False)
    certified_min, certified_max = _certified_percent(
        claim, certified_keywords, certified_materials)
    _fails = certified_max < threshold if threshold_inclusive else certified_max <= threshold
    if _fails:
        reasons.append(
            f"Certified content is {certified_max:g}% - must be "
            f"{'at least' if threshold_inclusive else 'strictly greater than'} "
            f"{threshold}% ({'/'.join(profile.get('certified_keywords', []) or ['certified'])})."
        )
        return result("INSUFFICIENT_CERTIFIED_CONTENT")
    if certified_min <= threshold < certified_max:
        reasons.append(
            f"Certified content range {certified_min:g}-{certified_max:g}% "
            f"straddles the {threshold}% threshold - needs human review "
            "(range must be matchable against the certificate)."
        )
        return result("SECONDARY_AUDIT")
    if certified_min == certified_max:
        reasons.append(f"Certified content {certified_min:g}% > {threshold}% threshold: OK.")
    else:
        reasons.append(
            f"Certified content {certified_min:g}-{certified_max:g}% - even the "
            f"lower bound clears the {threshold}% threshold: OK."
        )

    # --- product & material check against the certificate's product list
    if not products_text:
        reasons.append("No certified products section available - verify PT manually.")
        return result("SECONDARY_AUDIT")

    plow = products_text.lower()

    # PT keyword check
    key = claim.product_type.upper().strip()
    mapped = key in pt_map
    keywords = pt_map.get(key) or [key.replace("_", " ").lower()]
    pt_ok = any(kw.lower() in plow for kw in keywords)

    # For umbrella-scope certs (GRS/RCS), the scope text is generic ("all
    # recycled-content products") and will never list specific PTs like
    # PERSONAL_COMPUTER.  A PT absent from that text is expected -- not a fail.
    # Route to human review so Nova can assess via the actual cert text.
    if profile.get("umbrella_scope") and not pt_ok:
        reasons.append(
            f"Umbrella cert (RCS/GRS): PT '{claim.product_type}' is not explicitly "
            "listed in the scope text -- expected for this standard (scope covers all "
            "recycled-content products broadly). Route to human review."
        )
        return result("SECONDARY_AUDIT")

    # The PT enum has no keyword mapping and the fallback guess isn't in the
    # product list either - we cannot interpret what this product type means.
    # Route to a human (case-level CERTIFICATE_PT_DEFINITION_UNCLEAR is
    # reserved for certificates that aren't at product level, per SOP).
    if not pt_ok and not mapped:
        reasons.append(
            f"Product type '{claim.product_type}' has no keyword mapping in "
            "config.yaml and was not found in the certified product list - "
            "PT definition unclear, needs human review."
        )
        return result("SECONDARY_AUDIT")

    # material check: every claimed material canonical name in product list
    missing = [m.raw_name for m in claim.materials
               if not re.search(r"\b" + re.escape(m.name) + r"\b", plow)]
    mat_ok = not missing

    if pt_ok and mat_ok:
        reasons.append("Product type and all materials found in the certified product list.")
        return result("PASS")
    if not pt_ok and not mat_ok:
        reasons.append(f"Product type '{claim.product_type}' not found; materials missing: {', '.join(missing)}.")
        return result("NO_CLAIM_MATCH")
    if not pt_ok:
        # hardline goods with a valid cert are accepted per SOP - flag for review
        reasons.append(
            f"Product type '{claim.product_type}' not found in the certified product list. "
            "If this is a hardline good with a valid certificate, SOP accepts it - review."
        )
        return result("SECONDARY_AUDIT")
    reasons.append(f"Materials not found in the certified product list: {', '.join(missing)}.")
    return result("NO_MATERIAL_MATCH")


def audit_textile_claims(
    claims_blob: str,
    products_text: Optional[str],
    profile: dict,
    synonyms: dict[str, list[str]],
    pt_map: dict[str, list[str]],
    intermediate_kw: list[str],
    end_product_kw: list[str],
    cert_level_fail: Optional[str] = None,
) -> dict:
    claims = parse_claims_blob(claims_blob)
    for c in claims:
        parse_composition(c, synonyms)

    # Expand the profile's banned canonical names to every alias
    banned_aliases: dict[str, str] = {}
    for canonical in profile.get("banned_materials", ["bamboo"]):
        banned_aliases[canonical.lower()] = canonical
        for alias in synonyms.get(canonical, []):
            banned_aliases[alias.lower()] = canonical

    # ── Umbrella scope fast-path ──────────────────────────────────────────────
    # For GRS/RCS/OCS/RWS umbrella certs the scope text is generic ("all
    # recycled-content products").  Code-based PT/material keyword matching is
    # meaningless here.  BUT SOP rules are still code-enforced:
    #   1. Banned materials (bamboo/viscose) → hard NO_MATERIAL_MATCH
    #   2. No % in claim              → hard NO_CLAIM_MATCH
    #   3. Certified % < threshold    → hard INSUFFICIENT_CERTIFIED_CONTENT
    # Only after all SOP checks pass does a claim route to Nova (SECONDARY_AUDIT)
    # for cert-appendix / PT matching — which Nova decides from the actual text.
    if profile.get("umbrella_scope"):
        certified_keywords = [k.lower() for k in profile.get("certified_keywords", [])]
        certified_materials = profile.get("certified_materials", [])
        threshold = profile.get("min_certified_percent", 50)
        threshold_inclusive = profile.get("threshold_inclusive", False)
        results = []
        for c in claims:
            raw_low = c.composition_raw.lower()

            # 1. Banned materials — SOP hard fail
            hit = {banned_aliases[m.name] for m in c.materials if m.name in banned_aliases}
            hit |= {canon for alias, canon in banned_aliases.items()
                    if re.search(r"\b" + re.escape(alias) + r"\b", raw_low)}
            if hit:
                results.append({
                    "index": c.index, "product_type": c.product_type,
                    "composition_raw": c.composition_raw,
                    "verdict": "NO_MATERIAL_MATCH",
                    "reasons": [f"Banned material ({', '.join(sorted(hit))}) — automatic fail per SOP."],
                    "evidence": None,
                })
                continue

            # 2. Missing % — SOP hard fail
            if not c.materials or any(m.percent is None for m in c.materials):
                results.append({
                    "index": c.index, "product_type": c.product_type,
                    "composition_raw": c.composition_raw,
                    "verdict": "NO_CLAIM_MATCH",
                    "reasons": ["No composition percentage on the claim — FAIL per Textiles SOP."],
                    "evidence": None,
                })
                continue

            # 3. Certified % threshold — SOP hard fail (code math, not Nova)
            certified_min, certified_max = _certified_percent(
                c, certified_keywords, certified_materials)
            _pct_fails = (certified_max < threshold if threshold_inclusive
                          else certified_max <= threshold)
            if _pct_fails:
                results.append({
                    "index": c.index, "product_type": c.product_type,
                    "composition_raw": c.composition_raw,
                    "verdict": "INSUFFICIENT_CERTIFIED_CONTENT",
                    "reasons": [
                        f"Certified content is {certified_max:g}% — must be "
                        f"{'at least' if threshold_inclusive else 'strictly greater than'} "
                        f"{threshold}% ({'/'.join(profile.get('certified_keywords', []) or ['certified'])})."
                    ],
                    "evidence": None,
                })
                continue
            if certified_min <= threshold < certified_max:
                # Range straddles threshold — needs human confirmation
                results.append({
                    "index": c.index, "product_type": c.product_type,
                    "composition_raw": c.composition_raw,
                    "verdict": "SECONDARY_AUDIT",
                    "reasons": [
                        f"Certified content range {certified_min:g}–{certified_max:g}% straddles "
                        f"the {threshold}% threshold — manual review required."
                    ],
                    "evidence": None,
                })
                continue

            # 4. All SOP rules pass → route to Nova for cert-appendix comparison
            results.append({
                "index": c.index, "product_type": c.product_type,
                "composition_raw": c.composition_raw,
                "verdict": "SECONDARY_AUDIT",
                "reasons": [
                    f"Certified content {certified_min:g}% clears {threshold}% threshold. "
                    "Umbrella cert — Nova will compare against the cert Products Appendix."
                ],
                "evidence": (products_text or "")[:400] if products_text else None,
            })

        n_fail = sum(1 for r in results if r["verdict"] not in ("PASS", "SECONDARY_AUDIT"))
        return {
            "claims": results,
            "overall": {"audit_result": "NEEDS_REVIEW", "fail_reason": None},
            "counts": {
                "total": len(results),
                "pass": 0,
                "fail": n_fail,
                "review": len(results) - n_fail,
            },
        }
    # ─────────────────────────────────────────────────────────────────────────

    results = [
        evaluate_textile_claim(c, products_text, profile, pt_map,
                               intermediate_kw, end_product_kw, banned_aliases)
        for c in claims
    ]

    any_pass = any(r["verdict"] == "PASS" for r in results)
    all_decided = all(r["verdict"] != "SECONDARY_AUDIT" for r in results)

    # SOP: certificate not at end-product level (e.g. only "Knitted fabric")
    # fails the WHOLE case with CERTIFICATE_PT_DEFINITION_UNCLEAR.
    if not cert_level_fail and products_are_intermediate_only(
            products_text, intermediate_kw, end_product_kw):
        cert_level_fail = "CERTIFICATE_PT_DEFINITION_UNCLEAR"

    if cert_level_fail:
        # An expired certificate / invalid CB / non-product-level certificate
        # fails the whole case regardless of individual claims.
        overall = {"audit_result": "FAIL", "fail_reason": cert_level_fail}
    elif any_pass:
        overall = {"audit_result": "PASS", "fail_reason": None}
    elif results and all_decided:
        overall = {"audit_result": "FAIL", "fail_reason": "ALL_ITEMS_REJECTED"}
    else:
        overall = {"audit_result": "NEEDS_REVIEW", "fail_reason": None}

    return {
        "claims": results,
        "overall": overall,
        "counts": {
            "total": len(results),
            "pass": sum(1 for r in results if r["verdict"] == "PASS"),
            "fail": sum(1 for r in results if r["verdict"] not in ("PASS", "SECONDARY_AUDIT")),
            "review": sum(1 for r in results if r["verdict"] == "SECONDARY_AUDIT"),
        },
    }


def check_tier1(provided_names: list[str], tier1_brands: dict[str, str]) -> dict:
    """SOP White Glove check: if the brand is Tier 1, complete the audit but
    raise a SIM to the SME and submit only after confirmation."""
    provided = [n.strip().lower() for n in provided_names if n.strip()]
    if not provided:
        return {"is_tier1": False, "matched": [],
                "detail": "No brand/entity names provided - check Tier 1 list manually."}
    matched = []
    for brand, code in tier1_brands.items():
        primary = brand.split("(")[0].strip().lower()
        for name in provided:
            if (primary and (primary in name or (len(name) > 3 and name in primary))) \
                    or name == str(code).lower():
                matched.append(brand)
                break
    return {
        "is_tier1": bool(matched),
        "matched": matched,
        "detail": ("TIER 1 BRAND - complete the audit, raise a SIM to the SME, "
                   "and submit only after confirmation." if matched
                   else "Brand not on the Tier 1 list."),
    }


# MODULE: workflow_browser.py
# =============================================================================

"""Playwright controller for WorkflowApp, driven from the desktop GUI.

Design rules (agreed architecture):
  - Drives a VISIBLE, locally installed Chrome (channel="chrome") - not an
    embedded WebView, so enterprise certs / WebAuthn security keys / SSO
    components behave exactly like the associate's normal browser.
  - Uses a DEDICATED persistent profile directory, so SSO cookies and
    session state survive app restarts, and the associate's everyday Chrome
    profile is never touched.
  - NEVER automates SSO credentials, OTP or security-key approval. The
    app only detects whether the session is authenticated and waits for the
    human to complete the flow.
  - Reads case fields from the DOM with label-based heuristics; every
    selector/keyword is in gui_settings.yaml so the team can recalibrate
    without touching code.
  - Captures any PDF downloaded in the automation browser (e.g. from the
    Seller Documents tab) and hands it to the audit engine.

All methods must be called from ONE thread (Playwright sync API rule);
the GUI runs this class inside a dedicated worker thread.
"""

import json
import os
import shutil
import time
from pathlib import Path
from typing import Callable, Optional

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout


# JS run inside the workflow page: harvest every labeled form field.
# Label resolution: aria-label / placeholder, else the nearest short text
# element walking up previous siblings - resilient to workflow DOM changes.
HARVEST_FIELDS_JS = r"""
() => {
  const out = [];
  const els = [...document.querySelectorAll('input, textarea, select')];
  for (const el of els) {
    let label = el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
    if (!label && el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l) label = (l.innerText || '').trim();
    }
    if (!label) {
      let node = el;
      outer: for (let depth = 0; depth < 5 && node; depth++) {
        let sib = node.previousElementSibling;
        while (sib) {
          const t = (sib.innerText || '').trim().split('\n')[0];
          if (t && t.length > 1 && t.length < 60) { label = t; break outer; }
          sib = sib.previousElementSibling;
        }
        node = node.parentElement;
      }
    }
    let value = '';
    if (el.tagName === 'SELECT') {
      value = el.selectedOptions.length ? el.selectedOptions[0].text : '';
    } else {
      value = el.value || '';
    }
    out.push({ label: label, value: value, tag: el.tagName.toLowerCase() });
  }
  return out;
}
"""

DOM_DIAGNOSTIC_JS = r"""
() => {
  // Anchor to #formundefined — WorkflowApp's case form root
  const form = document.querySelector('#formundefined') || document.body;

  const results = [];
  let idx = 0;

  // Walk every element in the form
  const all = [...form.querySelectorAll('*')];
  for (const el of all) {
    const tag  = el.tagName.toLowerCase();
    const role = el.getAttribute('role') || '';
    const aria = el.getAttribute('aria-label') || '';
    const ph   = el.getAttribute('placeholder') || '';
    const ce   = el.getAttribute('contenteditable') || '';
    const cls  = (el.className || '').toString().slice(0, 100);
    const txt  = (el.innerText || '').trim().slice(0, 80);
    const val  = el.value || '';
    const disabled = el.disabled || el.getAttribute('aria-disabled') === 'true';
    const sel  = el.getAttribute('aria-selected') || '';
    const exp  = el.getAttribute('aria-expanded') || '';

    // Only include elements that look interactive or labelling
    const isInteractive = (
      ['input','textarea','select','button'].includes(tag) ||
      ['combobox','textbox','listbox','option','radio','checkbox','switch','spinbutton'].includes(role) ||
      ce === 'true' || ce === 'plaintext-only'
    );
    const isLabel = (
      tag === 'label' ||
      tag === 'span' && txt.length > 2 && txt.length < 80 && !txt.includes('\n')
    );

    if (!isInteractive && !isLabel) continue;

    // Compute a simple positional CSS path (for filling reference)
    function getPath(node) {
      const parts = [];
      while (node && node !== form) {
        let seg = node.tagName.toLowerCase();
        const p = node.parentElement;
        if (p) {
          const siblings = [...p.children].filter(c => c.tagName === node.tagName);
          if (siblings.length > 1) seg += ':nth-child(' + ([...p.children].indexOf(node)+1) + ')';
        }
        parts.unshift(seg);
        node = node.parentElement;
      }
      return '#formundefined > ' + parts.join(' > ');
    }

    results.push({
      i: ++idx,
      tag, role, aria, ph, ce,
      text: txt,
      value: val,
      disabled,
      aria_selected: sel,
      aria_expanded: exp,
      cls: cls.split(' ').filter(Boolean).slice(0,5).join(' '),
      path: getPath(el),
    });
  }
  return results;
}
"""



class WorkflowBrowser:
    def __init__(self, settings: dict, on_log: Callable[[str], None],
                 on_download: Callable[[str], None]):
        self.task_url: str = settings.get(
            "task_url", _os.environ.get("WORKFLOW_APP_URL", "https://your-workflow-app.example.com/task#"))
        self._intercepted_case: dict | None = None  # last API response captured from WorkflowApp network
        self.program_name: str = settings.get(
            "program_name", "CPF_PROOF_OF_CERTIFICATION_DOCUMENT_AUDIT")
        self.profile_dir = Path(settings.get(
            "profile_dir", Path.home() / ".cpf-audit-assistant" / "chrome-profile"))
        self.download_dir = Path(settings.get(
            "download_dir", Path.home() / ".cpf-audit-assistant" / "downloads"))
        self.field_labels: dict = settings.get("field_labels", {})
        self._log = on_log
        self._on_download = on_download

        self._pw = None
        self._context = None
        self._page = None
        self.last_download: Optional[Path] = None

    # ------------------------------------------------------------------ lifecycle
    @property
    def started(self) -> bool:
        return self._context is not None

    def _force_pdf_download_pref(self) -> None:
        """Patch the Chrome profile Preferences file before launch:
        - Force PDFs to download (not open inline)
        - Clear saved window placement so --start-maximized always wins"""
        prefs_path = self.profile_dir / "Default" / "Preferences"
        try:
            prefs = json.loads(prefs_path.read_text(encoding="utf-8")) if prefs_path.exists() else {}
        except (OSError, json.JSONDecodeError):
            prefs = {}
        prefs.setdefault("plugins", {})["always_open_pdf_externally"] = True
        # Remove saved window bounds so --start-maximized is not overridden
        prefs.pop("browser", {})  # clears window_placement, last_known_google_url etc.
        prefs_path.parent.mkdir(parents=True, exist_ok=True)
        prefs_path.write_text(json.dumps(prefs), encoding="utf-8")

    def start(self) -> None:
        if self.started:
            return
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self._force_pdf_download_pref()
        self._pw = sync_playwright().start()
        self._log("Launching Chrome (dedicated automation profile)...")
        self._context = self._pw.chromium.launch_persistent_context(
            user_data_dir=str(self.profile_dir),
            channel="chrome",          # the installed Chrome, not bundled Chromium
            headless=False,
            accept_downloads=True,
            viewport=None,             # let the window size itself normally
            args=[
                "--start-maximized",
                "--window-position=0,0",
            ],
            ignore_default_args=["--no-sandbox"],  # Playwright injects this; causes banner
        )
        # capture every download made anywhere in the automation browser
        self._context.on("page", self._wire_page)
        for p in self._context.pages:
            self._wire_page(p)
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        self._log("Chrome ready.")

    def _wire_page(self, page) -> None:
        page.on("download", self._handle_download)
        page.on("response", self._handle_response)

    def _handle_response(self, response) -> None:
        """Intercept workflow API responses to extract case/claim data directly
        from the JSON payload - more reliable than DOM scraping."""
        try:
            url = response.url
            # Only capture JSON from the WorkflowApp backend (skip CDN/assets/fonts)
            if not any(h in url for h in _workflow_hosts):
                return
            ct = response.headers.get("content-type", "")
            if "json" not in ct:
                return
            import json as _j
            body = response.body()
            data = _j.loads(body)
            # Look for responses that look like a case/work-item record
            if isinstance(data, dict):
                has_claims = (
                    "claims" in data or "ptClaims" in data or
                    "certificationName" in data or "certification_name" in data or
                    "items_per_brand" in data or "itemsPerBrand" in data
                )
                if has_claims:
                    self._intercepted_case = data
                    self._log(f"[API] Captured case data from {url.split('?')[0]} "
                              f"(keys: {list(data.keys())[:8]})")
        except Exception:
            pass

    def _handle_download(self, download) -> None:
        try:
            name = download.suggested_filename or "document.pdf"
            target = self.download_dir / f"{int(time.time())}_{name}"
            download.save_as(str(target))
            self.last_download = target
            self._log(f"Captured download: {target.name}")
            self._on_download(str(target))
        except Exception as exc:  # noqa: BLE001 - report, don't crash the worker
            self._log(f"Download capture failed: {exc}")

    def stop(self) -> None:
        for obj in (self._context, self._pw):
            try:
                if obj is self._context and self._context:
                    self._context.close()
                elif obj is self._pw and self._pw:
                    self._pw.stop()
            except Exception:
                pass
        self._context = self._page = self._pw = None

    # ------------------------------------------------------------------ pages
    def _alive_page(self, prefer: Optional[str] = "workflow"):
        """Return a LIVE page, preferring one whose URL contains `prefer`.

        WorkflowApp actions (Seller Documents etc.) open new tabs and the
        associate may close old ones - never trust a stored page handle."""
        pages = [p for p in self._context.pages if not p.is_closed()]
        if not pages:
            page = self._context.new_page()
            self._wire_page(page)
            self._page = page
            return page
        if prefer:
            for p in reversed(pages):
                try:
                    if prefer in (p.url or ""):
                        self._page = p
                        return p
                except Exception:  # noqa: BLE001 - page mid-navigation
                    continue
        self._page = pages[-1]
        return self._page

    # ------------------------------------------------------------------ auth
    def current_url(self) -> str:
        try:
            return self._page.url if self._page else ""
        except Exception:
            return ""

    def is_on_sso(self) -> bool:
        return "sso" in self.current_url().lower() or "login" in self.current_url().lower()

    def open_task_list(self) -> None:
        # The associate may have closed the Chrome window since last time -
        # detect a dead browser/page and relaunch instead of failing.
        try:
            if not self._context.pages:
                self._page = self._context.new_page()
                self._wire_page(self._page)
            self._page = self._context.pages[0]
            self._page.bring_to_front()
        except Exception:
            self._log("Chrome window was closed - relaunching...")
            self.stop()
            self.start()
        self._log(f"Opening {self.task_url}")
        try:
            self._page.goto(self.task_url, wait_until="domcontentloaded", timeout=15000)
        except Exception:
            pass  # redirect to SSO or slow load - auth poll handles the rest
        # Maximize via CDP - the only reliable method in Playwright persistent contexts
        try:
            cdp = self._context.new_cdp_session(self._page)
            info = cdp.send("Browser.getWindowForTarget")
            cdp.send("Browser.setWindowBounds", {
                "windowId": info["windowId"],
                "bounds": {"windowState": "maximized"},
            })
            cdp.detach()
        except Exception:
            pass

    def wait_for_authentication(self, timeout_s: int = 180) -> bool:
        """Poll until any open tab is on the workflow app (SSO login completed by the
        human). Scans all tabs - works whether SSO opened in the same tab
        or a new one. Never touches the SSO form itself."""
        # WorkflowApp can live on several domains depending on region/env:
        #   your-workflow-app.example.com
        #   audit.<region>.your-workflow-deployment.example.com
        # Update WORKFLOW_APP_HOSTS env var to match your deployment
        _workflow_hosts_env = _os.environ.get("WORKFLOW_APP_HOSTS", "workflow-app,workflow-enrollment,audit.")
        _workflow_hosts = tuple(h.strip() for h in _workflow_hosts_env.split(","))
        deadline = time.time() + timeout_s
        prompted = False
        last_logged_url = None
        while time.time() < deadline:
            # Scan ALL open tabs - resilient to new-tab SSO redirects
            try:
                pages = [p for p in self._context.pages if not p.is_closed()]
            except Exception:
                pages = []
            urls = []
            for p in pages:
                try:
                    urls.append(p.url.lower())
                except Exception:
                    pass
            # Log URL changes so the user can see what's being detected
            current = urls[0] if urls else ""
            if current != last_logged_url:
                self._log(f"[auth] URL: {current or '(empty)' }")
                last_logged_url = current
            on_sso  = any("login" in u or "sso" in u for u in urls)
            on_workflow = any(
                any(h in u for h in _workflow_hosts) and "login" not in u
                for u in urls
            )
            if on_sso and not prompted:
                self._log("SSO authentication required - complete it in the "
                          "Chrome window (security key / OTP). Waiting...")
                prompted = True
            if on_workflow:
                # Give the SPA a moment to settle after landing back on the workflow app
                time.sleep(1.5)
                self._log("Authenticated - workflow session active.")
                return True
            time.sleep(1.5)
        self._log("Timed out waiting for authentication.")
        return False

    # ------------------------------------------------------------------ scraping
    def harvest_fields(self) -> list[dict]:
        """Raw label/value dump of the current page (also used for calibration)."""
        return self._alive_page("workflow").evaluate(HARVEST_FIELDS_JS)

    def read_case(self) -> dict:
        """Interpret the currently open case page.
        Prefers intercepted API JSON (captured from network responses) over
        DOM scraping - faster and more reliable."""
        api = self._intercepted_case

        # Stale-intercept guard: if the user navigated to a different case
        # without clicking 'Open Next Case', _intercepted_case still holds the
        # old case's data.  Cross-check the case_id embedded in the current
        # page URL against the intercepted case_id.  If they don't agree,
        # discard the stale intercept and fall through to DOM scraping.
        if api:
            try:
                _cur_url = self._alive_page("workflow").url or ""
                _api_cid = str(api.get("caseId") or api.get("case_id") or
                               api.get("workItemId") or api.get("id") or "").strip()
                # WorkflowApp case IDs are embedded in the URL as a fragment segment.
                # The first segment (e.g. "E3K7GQH7W7") is the unique work-item key.
                _api_key = _api_cid.split("#")[0].strip() if _api_cid else ""
                if _api_key and _api_key not in _cur_url:
                    self._log(
                        f"[API] Intercepted case '{_api_key}' does not match current URL — "
                        "discarding stale intercept, falling back to DOM scrape."
                    )
                    api = None
                    self._intercepted_case = None
            except Exception:
                pass  # if URL check fails, let normal logic proceed

        # --- try API-first path ---
        if api:
            def _api_str(*keys):
                for k in keys:
                    v = api.get(k)
                    if v:
                        return str(v)
                return ""

            cert_name     = _api_str("certificationName", "certification_name", "standardName")
            case_id       = _api_str("caseId", "case_id", "workItemId", "id")
            items_per_brand = _api_str("itemsPerBrand", "items_per_brand", "brandItems")

            # PT claims can be a list or nested under various keys
            raw_claims = (api.get("claims") or api.get("ptClaims") or
                          api.get("productTypeClaims") or [])
            if isinstance(raw_claims, list):
                claims = [str(c) for c in raw_claims if c]
            else:
                claims = []

            if cert_name or claims:
                self._log(f"Read case (API): cert='{cert_name}', {len(claims)} PT claims.")
                case = {
                    "certification_name": cert_name,
                    "case_id": case_id,
                    "items_per_brand": items_per_brand,
                    "claims": claims,
                    "field_count": 0,
                    "_source": "api",
                }
                # Seller Data & Legal Entity Names: manual check
                # Opening browser tabs is slow; associates check these manually.
                case["brand_names"]        = []
                case["legal_entity_names"] = []
                case["all_entity_names"]   = []
                self._log("Seller Data & Legal Entity Names — check manually in Chrome.")
                return case
            else:
                self._log("[API] Intercepted response had no cert/claims — falling back to DOM scrape.")

        # --- DOM scrape fallback ---
        # NOTE: do NOT reload the page — WorkflowApp is a SPA and a reload destroys
        # the case view, sending the user back to the empty task list.
        self._log("[DOM] API intercept had no data — reading case from DOM. "
                  "Make sure the case is open in the automation Chrome window.")
        try:
            _p = self._alive_page("workflow")
            # Scroll to bottom so the SPA renders lazy/virtualized claim rows
            _p.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(1.5)
            _p.evaluate("window.scrollTo(0, 0)")
            time.sleep(0.5)
        except Exception:
            pass
        fields = self.harvest_fields()
        labels = {k.lower(): [s.lower() for s in v]
                  for k, v in self.field_labels.items()}

        def find(key: str) -> str:
            for f in fields:
                lab = (f["label"] or "").lower()
                if any(alias in lab for alias in labels.get(key, [key])):
                    if f["value"]:
                        return f["value"]
            return ""

        claims = [f["value"] for f in fields
                  if f["tag"] == "textarea" and "product_type" in (f["value"] or "")]

        case = {
            "certification_name": find("certification name"),
            "case_id": find("case id"),
            "items_per_brand": find("items per brand"),
            "claims": claims,
            "field_count": len(fields),
            "_source": "dom",
        }
        self._log(f"Read case (DOM): cert='{case['certification_name']}', "
                  f"{len(claims)} PT claims, {len(fields)} fields on page.")

        # Seller Data & Legal Entity Names: manual check
        # Opening browser tabs is slow; associates check these manually.
        case["brand_names"]        = []
        case["legal_entity_names"] = []
        case["all_entity_names"]   = []
        self._log("Seller Data & Legal Entity Names — check manually in Chrome.")
        return case

    # -------------------------------------------------- Seller Data / Legal Entity / Documents
    _LINK_SEARCH_JS = r"""
    (text) => {
      const want = text.toLowerCase();
      const els = [...document.querySelectorAll('a[href], button')];
      for (const el of els) {
        const t = (el.innerText || el.textContent || '').trim().toLowerCase();
        if (t.includes(want)) {
          return el.tagName === 'A' ? el.href : null;
        }
      }
      return null;
    }
    """

    def _href_for_link(self, link_text: str) -> "str | None":
        """Return the href of the first <a> whose visible text contains link_text."""
        page = self._alive_page("workflow")
        try:
            href = page.evaluate(self._LINK_SEARCH_JS, link_text)
            return href or None
        except Exception:
            return None

    def _fetch_href_as_json(self, link_text: str) -> "dict | list | None":
        """Fetch link_text URL as JSON by opening a real browser tab.

        Background context.request.get() returns 401 on workflow-enrollment endpoints
        because they require a full browser SSO session. Opening an actual tab
        carries the session cookies correctly.

        The tab opens visibly, loads, the JSON body is extracted, then the tab
        is closed automatically.
        """
        import json as _j
        href = self._href_for_link(link_text)
        if not href:
            self._log(f"[{link_text}] no href found on page — link may not be rendered yet.")
            return None
        domain = href.split("/")[2] if "/" in href else href
        self._log(f"[{link_text}] opening tab: {domain}...")

        tab = self._context.new_page()
        try:
            tab.goto(href, wait_until="domcontentloaded", timeout=15000)
            # Raw JSON endpoints render as plain text in the browser body
            text = tab.evaluate("() => document.body.innerText || document.body.textContent || ''")
            data = _j.loads(text.strip())
            self._log(f"[{link_text}] OK.")
            return data
        except _j.JSONDecodeError:
            # Try extracting from <pre> tag (some JSON viewers wrap it)
            try:
                text = tab.evaluate("() => document.querySelector('pre') ? document.querySelector('pre').innerText : ''")
                data = _j.loads(text.strip())
                self._log(f"[{link_text}] OK (extracted from <pre>).")
                return data
            except Exception:
                self._log(f"[{link_text}] page loaded but body is not JSON — skipping.")
                return None
        except Exception as exc:
            self._log(f"[{link_text}] failed: {exc}")
            return None
        finally:
            try:
                tab.close()
            except Exception:
                pass

    def click_seller_documents(self) -> None:
        """Navigate to the Seller Documents URL (extracted from the <a> href)
        in a new tab and bring it to front so the PDF download can proceed."""
        href = self._href_for_link("Seller Documents")
        if not href:
            # fall back to clicking if href extraction fails
            page = self._alive_page("workflow")
            page.bring_to_front()
            try:
                page.get_by_text("Seller Documents", exact=False).first.click(timeout=10000)
            except Exception as exc:
                raise RuntimeError(f"Seller Documents link not found: {exc}") from exc
            self._log("Opened Seller Documents (click fallback)...")
            return
        self._log(f"Opening Seller Documents: {href[:80]}...")
        new_page = self._context.new_page()
        self._wire_page(new_page)
        # Seller Documents href may trigger a PDF download directly.
        # Playwright raises 'Download is starting' in that case — that's fine;
        # the download event fires and _handle_download saves the file.
        try:
            new_page.goto(href, wait_until="commit", timeout=20000)
        except Exception as _exc:
            if "download" in str(_exc).lower():
                self._log("Seller Documents: PDF download started — check Chrome Downloads.")
                return
            self._log(f"Seller Documents navigation error: {_exc}")
        try:
            new_page.bring_to_front()
        except Exception:
            pass
        self._log("Seller Documents tab open.")

    def fetch_seller_data(self) -> dict:
        """Fetch Seller Data JSON -> return brand_names + legal_entity_names.

        Seller Data API returns:
          {"brandNames": ["mwellewm", ...],
           "requestorEntityType": "SELLER_PARTNER_ACCOUNT",
           "legalEntityNames": ["<uuid>", ..., "yiwushizhongyun...", "<uuid>"]}
        UUIDs in legalEntityNames are internal IDs — filtered out before use.
        """
        import json as _j, re as _re
        _UUID = _re.compile(
            r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', _re.I)

        def _is_uuid(s): return bool(_UUID.match(s.strip()))

        raw = self._fetch_href_as_json("Seller Data")
        if raw is None:
            self._log("[Seller Data] no usable data returned.")
            return {}
        preview = _j.dumps(raw)[:400] if not isinstance(raw, str) else raw[:400]
        self._log(f"[Seller Data] raw: {preview}")
        # Guard: auth error response
        if isinstance(raw, dict) and raw.get("message") in ("Unauthorized", "Forbidden", "Access Denied"):
            self._log(f"[Seller Data] auth error: {raw.get('message')} — no data available.")
            return {}
        if not isinstance(raw, dict):
            self._log("[Seller Data] response is not a dict — check preview above.")
            return {}

        def _to_str_list(lst):
            out = []
            for item in (lst or []):
                if isinstance(item, str) and item.strip():
                    out.append(item.strip())
                elif isinstance(item, dict):
                    v = item.get("name") or item.get("value") or item.get("legalEntityName")
                    if v:
                        out.append(str(v).strip())
            return out

        brands   = _to_str_list(raw.get("brandNames") or raw.get("brand_names") or
                                 raw.get("brands") or raw.get("brandList") or [])
        entities_raw = _to_str_list(
                    raw.get("legalEntityNames") or raw.get("legal_entity_names") or
                    raw.get("legalEntities") or raw.get("entities") or
                    raw.get("legalEntityName") or [])
        # Strip UUIDs — they are internal IDs, not matchable names
        entities = [n for n in entities_raw if not _is_uuid(n)]
        uuid_count = len(entities_raw) - len(entities)
        self._log(f"[Seller Data] {len(brands)} brand(s): {brands}")
        self._log(f"[Seller Data] {len(entities)} entity name(s) ({uuid_count} UUID(s) filtered): {entities}")
        return {"brand_names": brands, "legal_entity_names": entities}

    def fetch_legal_entity_names(self) -> list:
        """Fetch Legal Entity Names (workflow-backend) JSON -> return flat list of human-readable names.

        Paris API returns a flat array mixing UUIDs and real names:
          ["64a76957-...", "ac99d1d3-...", "yiwushizhongyun...", "9c48dda7-..."]
        UUIDs are filtered — only human-readable strings are returned.
        """
        import json as _j, re as _re
        _UUID = _re.compile(
            r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', _re.I)

        raw = self._fetch_href_as_json("Legal Entity Names")
        if raw is None:
            return []
        preview = _j.dumps(raw)[:400] if not isinstance(raw, str) else raw[:400]
        self._log(f"[Legal Entity Names] raw: {preview}")
        # Guard: {"message": "Unauthorized"} or similar auth-error responses
        if isinstance(raw, dict) and raw.get("message") in ("Unauthorized", "Forbidden", "Access Denied"):
            self._log(f"[Legal Entity Names] auth error: {raw.get('message')} — no names available.")
            return []
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict):
            items = (raw.get("items") or raw.get("names") or
                     raw.get("legalEntityNames") or raw.get("legalEntities") or
                     raw.get("entities") or raw.get("legalEntityName") or
                     list(raw.values()))
        else:
            return []
        all_names = []
        for x in items:
            if isinstance(x, str) and x.strip():
                all_names.append(x.strip())
            elif isinstance(x, dict):
                v = x.get("name") or x.get("value") or x.get("legalEntityName")
                if v:
                    all_names.append(str(v).strip())
        result = [n for n in all_names if not _UUID.match(n)]
        uuid_count = len(all_names) - len(result)
        self._log(f"[Legal Entity Names] {len(result)} name(s) ({uuid_count} UUID(s) filtered): {result}")
        return result

    # ------------------------------------------------------------------ case nav
    OPEN_CASE_JS = r"""
    () => {
      // Work-item links look like "2N3E4ZZ4H1#94f048e4-aea3-..." - long IDs
      // containing '#'. Click the first one on the task list / sidebar.
      const els = [...document.querySelectorAll('a, [role="link"], [role="button"]')];
      const cand = els.filter(el => {
        const t = (el.innerText || '').trim();
        return /[A-Za-z0-9]{6,}#[0-9a-fA-F-]{8}/.test(t) || (t.length > 30 && t.includes('#'));
      });
      if (!cand.length) return { ok: false };
      const t = (cand[0].innerText || '').trim().slice(0, 60);
      cand[0].click();
      return { ok: true, text: t };
    }
    """

    def open_first_case(self) -> dict:
        """Click the first assigned work item on the task page so Read Case
        has a case open. Falls back to a manual hint if none is found.

        WorkflowApp opens cases in a NEW tab (target=_blank). After the JS click
        we wait for that new tab to appear, wire it for network intercept /
        download capture, then bring it to front.
        """
        self._intercepted_case = None   # clear stale data from previous case
        page = self._alive_page("workflow")
        page.bring_to_front()

        # Snapshot open pages BEFORE clicking so we can detect the new tab
        before = {id(p) for p in self._context.pages if not p.is_closed()}

        res = page.evaluate(self.OPEN_CASE_JS)
        if res.get("ok"):
            self._log(f"Opened case: {res.get('text', '')}...")

            # Wait up to 3 s for a new tab to appear
            new_page = None
            for _ in range(30):
                time.sleep(0.1)
                candidates = [p for p in self._context.pages
                              if not p.is_closed() and id(p) not in before]
                if candidates:
                    new_page = candidates[-1]
                    break

            if new_page:
                # New tab opened — wait for it to load and bring it to front
                try:
                    new_page.wait_for_load_state("domcontentloaded", timeout=15000)
                except PWTimeout:
                    pass
                new_page.bring_to_front()
                self._log("Case tab open and active.")
            else:
                # Same-tab navigation (some workflow env configs)
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=15000)
                except PWTimeout:
                    pass
                page.bring_to_front()

            time.sleep(2.5)  # let the case form + API responses settle
        else:
            self._log("No work-item link found on this page — open a case "
                      "manually in the Chrome window, then click Read Case.")
        return res

    # ------------------------------------------------------------------ pdf fetch
    CLICK_PDF_LINK_JS = r"""
    () => {
      const all = [...document.querySelectorAll('a[href], button, [role="button"], [role="link"]')];
      // Log every candidate for diagnosis
      const allTexts = all.slice(0, 20).map(el =>
        (el.innerText || '').trim().slice(0,60) + ' | ' + (el.href || ''));
      const els = all
        .map(el => ({ el, t: ((el.innerText || '') + ' ' + (el.href || '')).toLowerCase() }))
        .filter(x => x.t.includes('.pdf') || x.t.includes('download')
                  || x.t.includes('attachment') || x.t.includes('scope')
                  || x.t.includes('certificate') || x.t.includes('document')
                  || x.t.includes('view') || x.t.includes('open'));
      if (!els.length) return { ok: false, allTexts: allTexts };
      const label = (els[0].el.innerText || els[0].el.href || 'element').slice(0, 80);
      els[0].el.click();
      return { ok: true, text: label, href: els[0].el.href || '' };
    }
    """

    def _watched_download_dirs(self) -> list[Path]:
        """Folders where the certificate PDF may land: the work folder,
        plus the user's Downloads folder(s) - live testing showed the
        documents site saves there, outside Playwright's capture."""
        dirs = [self.download_dir]
        candidates = [Path.home() / "Downloads"]
        onedrive = os.environ.get("OneDrive")
        if onedrive:
            candidates.append(Path(onedrive) / "Downloads")
        for c in candidates:
            if c.exists() and c not in dirs:
                dirs.append(c)
        return dirs

    def _scan_new_pdf(self, baseline: dict, started_at: float) -> "Optional[Path]":
        """Find a NEW, fully-written PDF in the watched folders.

        Matches both *.pdf files and extensionless UUID-named files (the
        WorkflowApp seller-documents endpoint downloads without an extension).
        Files found outside the work folder are copied into it.
        """
        import uuid as _uuid

        def _is_pdf_bytes(path: Path) -> bool:
            """Check %PDF magic header — confirms extensionless file is a PDF."""
            try:
                with open(path, "rb") as fh:
                    return fh.read(4) == b"%PDF"
            except OSError:
                return False

        def _is_uuid_name(name: str) -> bool:
            try:
                _uuid.UUID(name)
                return True
            except ValueError:
                return False

        def _candidates(d: Path):
            """Yield all *.pdf files PLUS extensionless UUID-named files."""
            yield from d.glob("*.pdf")
            for f in d.iterdir():
                if f.suffix == "" and _is_uuid_name(f.stem):
                    yield f

        for d in self._watched_download_dirs():
            if not d.exists():
                continue
            for f in _candidates(d):
                if f.name in baseline.get(d, set()):
                    continue
                try:
                    if f.stat().st_mtime < started_at - 3:
                        continue
                    # still being written?
                    if f.with_name(f.name + ".crdownload").exists():
                        continue
                    size1 = f.stat().st_size
                    time.sleep(0.7)
                    if f.stat().st_size != size1 or size1 == 0:
                        continue
                except OSError:
                    continue
                # For extensionless files verify PDF header before accepting
                if f.suffix == "" and not _is_pdf_bytes(f):
                    continue
                # Normalise: give extensionless files a .pdf name in work folder
                if f.suffix == "":
                    dest_name = f"{int(time.time())}_{f.stem}.pdf"
                    target = self.download_dir / dest_name
                    shutil.copy2(f, target)
                    self._log(f"Picked up UUID-named file '{f.name}' — saved as '{dest_name}'.")
                elif d != self.download_dir:
                    target = self.download_dir / f"{int(time.time())}_{f.name}"
                    shutil.copy2(f, target)
                    self._log(f"Picked up '{f.name}' from {d.name} — copied to work folder.")
                else:
                    target = f
                self.last_download = target
                self._on_download(str(target))
                return target
        return None

    def _click_pdf_link_in_documents_tab(self) -> None:
        """Try the seller-documents tab first, then any newest tab."""
        pages = [p for p in self._context.pages if not p.is_closed()]
        ordered = ([p for p in reversed(pages) if "seller-documents" in (p.url or "")]
                   + [p for p in reversed(pages)])
        for page in ordered:
            try:
                self._log(f"[PDF] Scanning tab: {page.url[:80]}")
                res = page.evaluate(self.CLICK_PDF_LINK_JS)
                if res.get("ok"):
                    self._log(f"[PDF] Clicked: {res.get('text','')} | {res.get('href','')[:80]}")
                    return
                else:
                    all_texts = res.get("allTexts", [])
                    self._log(f"[PDF] No matching links. Page links: {all_texts}")
            except Exception as exc:  # noqa: BLE001 - tab may be mid-navigation
                self._log(f"[PDF] Tab error: {exc}")
                continue

    def fetch_certificate_pdf(self, timeout_s: int = 60) -> dict:
        """Open Seller Documents tab for the associate to download manually.

        No auto-click is attempted — the page can be slow to authenticate.
        Associate clicks the certificate PDF themselves in Chrome; this method
        watches for the download via Playwright event OR filesystem scan.
        """
        before     = self.last_download
        started_at = time.time()
        # Baseline: capture existing *.pdf AND extensionless UUID files
        import uuid as _uuid_b
        def _base_files(d):
            names = {f.name for f in d.glob("*.pdf")}
            for f in d.iterdir():
                if f.suffix == "":
                    try: _uuid_b.UUID(f.stem); names.add(f.name)
                    except ValueError: pass
            return names
        baseline   = {d: _base_files(d)
                      for d in self._watched_download_dirs() if d.exists()}

        try:
            self.click_seller_documents()
            self._log("[PDF] Seller Documents tab open — click the certificate PDF in Chrome.")
        except Exception as exc:
            self._log(f"[PDF] Could not open Seller Documents: {exc} — download PDF manually.")

        while time.time() - started_at < timeout_s:
            if self.last_download != before:
                return {"ok": True, "path": str(self.last_download)}
            found = self._scan_new_pdf(baseline, started_at)
            if found:
                return {"ok": True, "path": str(found)}
            time.sleep(1.0)

        self._log("[PDF] No download detected. Use 'Browse PDF...' to load it manually.")
        return {"ok": False}

# ---------------------------------------------------------------------------
# CloudScape (AWSUI) Select dropdown helper
# ---------------------------------------------------------------------------

_SELECT_OPEN_JS = r"""
(label_text) => {
  /* Find the CloudScape Select trigger button nearest to a visible label
     whose text matches label_text, then click it to open the dropdown.
     Works regardless of CSS class hash changes. */
  const want = label_text.toLowerCase().trim();
  // Search all label/span elements for exact text match
  const candidates = [...document.querySelectorAll('label, label span, label div')];
  for (const el of candidates) {
    const t = (el.innerText || el.textContent || '').trim().toLowerCase();
    if (t !== want) continue;
    // Walk up the DOM to find the form-row container, then find trigger button
    let node = el;
    for (let d = 0; d < 10 && node; d++) {
      const btn = node.querySelector('button[class*="button-trigger"]');
      if (btn && !btn.disabled) {
        btn.scrollIntoView({ block: 'nearest' });
        btn.click();
        return { ok: true };
      }
      node = node.parentElement;
    }
  }
  return { ok: false, error: 'trigger not found for: ' + label_text };
}
"""


def _click_awsui_select(page, label: str, value: str, log) -> dict:
    """Fill a CloudScape Select dropdown by label text and option value.

    1. Opens the dropdown (JS click on the trigger button near the label)
    2. Waits for the option list to render
    3. Clicks the first option whose visible text matches *value*

    If the option text in WorkflowApp differs from the internal code, the
    _VERDICT_MAP / _FAIL_REASON_MAP in the callers should translate first.
    """
    import time as _time

    open_res = page.evaluate(_SELECT_OPEN_JS, label)
    if not open_res.get("ok"):
        log(f"COULD NOT open dropdown '{label}': {open_res.get('error', '?')}")
        return {"ok": False}

    _time.sleep(0.35)  # wait for CloudScape animation

    try:
        # CloudScape renders options as elements with role="option"
        loc = page.locator(f'[role="option"]').filter(has_text=value).first
        loc.click(timeout=4000)
        log(f"Filled dropdown '{label}' → {value}")
        return {"ok": True}
    except Exception as exc:
        # close the open dropdown so the form stays usable
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        log(f"COULD NOT select '{value}' in '{label}': {exc}")
        return {"ok": False}


FILL_TEXT_JS = r"""
(args) => {
  /* Dynamically locate an editable input/textarea by its visible label text,
     then set the value via React's native setter so state updates fire.
     Works regardless of form IDs, placeholder text or CSS class changes. */
  const { label, value } = args;
  const want = label.toLowerCase();

  function labelOf(el) {
    let l = el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
    if (!l && el.id) {
      const lab = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lab) l = (lab.innerText || '').trim();
    }
    if (!l) {
      let node = el;
      outer: for (let d = 0; d < 6 && node; d++) {
        let sib = node.previousElementSibling;
        while (sib) {
          const t = (sib.innerText || '').trim().split('\n')[0];
          if (t && t.length > 1 && t.length < 80) { l = t; break outer; }
          sib = sib.previousElementSibling;
        }
        node = node.parentElement;
      }
    }
    return (l || '').toLowerCase();
  }

  const candidates = [...document.querySelectorAll(
    'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]),textarea'
  )].filter(el => {
    if (el.disabled || el.readOnly) return false;
    if ((el.className || '').toLowerCase().includes('readonly')) return false;
    return true;
  });

  const matches = candidates.filter(el => labelOf(el).includes(want));
  if (!matches.length) return { ok: false, error: `no editable field labeled like '${label}'` };
  const el = matches[0];

  const proto = el.tagName === 'TEXTAREA'
    ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, String(value));
  el.dispatchEvent(new Event('input',  { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  el.dispatchEvent(new Event('blur',   { bubbles: true }));
  return { ok: true };
}
"""

# Stable selector map for the three editable text controls
# Labels that map to plain text/date inputs (not CloudScape Select dropdowns).
# Values not needed — FILL_TEXT_JS locates the field dynamically by label proximity.
_WORKFLOW_TEXT_SELS: set[str] = {
    "license number",
    "expiration date",
    "auditor notes",
}

class WorkflowFiller:
    """Write-back mixin behavior for WorkflowBrowser (kept separate for
    clarity). The tool NEVER clicks Submit - the Associate reviews the
    filled form and submits manually."""


def _fill_field(self, label: str, value) -> dict:
    """Fill a labeled workflow form field.
    Text controls (License number, Expiration date, Auditor notes) use the
    React native-value setter.  All other fields are CloudScape Select
    dropdowns handled via Playwright click interaction.
    """
    page = self._alive_page("workflow")
    label_lower = label.lower().strip()
    if label_lower in _WORKFLOW_TEXT_SELS:
        res = page.evaluate(FILL_TEXT_JS, {"label": label_lower, "value": str(value)})
        if res.get("ok"):
            self._log(f"Filled '{label}' → {str(value)[:80]}")
        else:
            self._log(f"COULD NOT fill '{label}': {res.get('error', '?')}")
        return res
    # workflow DOM labels capitalize only the first word (e.g. "Certifying agent");
    # callers pass lowercase — normalize before exact-match lookup.
    label_dom = label[0].upper() + label[1:] if label else label
    return _click_awsui_select(page, label_dom, str(value), self._log)


def _fill_claim_result(self, index: int, verdict: str) -> dict:
    """Fill the Nth PT Claim Result CloudScape Select dropdown."""
    # Internal codes that have no direct WorkflowApp equivalent
    _VERDICT_MAP = {
        "NO_CLAIM_MATCH": "NO_PT_AND_MATERIAL_MATCH",  # PT+material both absent from cert scope
    }
    verdict = _VERDICT_MAP.get(verdict, verdict)
    page  = self._alive_page("workflow")
    label = f"PT Claim Result {index}"
    return _click_awsui_select(page, label, verdict, self._log)



def _build_auditor_notes(overall: dict, checks: dict,
                         verification: dict, nova: dict) -> str:
    """Auto-generate auditor notes (max 200 chars) from audit outcome.

    Includes: overall verdict, key fail reason, Nova AI summary,
    and verification status.  Truncates at 197 chars + "...".
    """
    parts_list = []
    ar = overall.get("audit_result", "")
    fr = overall.get("fail_reason", "")
    if ar == "PASS":
        parts_list.append("PASS")
    elif ar == "FAIL" and fr:
        parts_list.append(f"FAIL: {fr}")
    elif ar:
        parts_list.append(ar)
    # Verification status
    ve_status = verification.get("status", "")
    if ve_status and ve_status != "MANUAL":
        parts_list.append(f"Verif={ve_status}")
    # Entity / CB check results
    ec = (checks.get("entity_check") or {}).get("status", "")
    if ec and ec != "OK":
        parts_list.append(f"Entity={ec}")
    cb = (checks.get("certification_body") or {}).get("status", "")
    if cb and cb != "OK":
        parts_list.append(f"CB={cb}")
    # Nova reasoning (most informative part)
    nova_r = (nova.get("reasoning") or "").strip()
    nova_cv = nova.get("cert_verdict", "")
    if nova_r:
        parts_list.append(f"AI:{nova_cv}/{nova.get('entity_match','?')} {nova_r}")
    note = " | ".join(p for p in parts_list if p)
    if len(note) > 200:
        note = note[:197] + "..."
    return note

def fill_audit_results(self, result: dict) -> dict:
    """Fill the workflow case form from an audit result dict.

    Fills: License number, Expiration date, Audit result, Fail reason,
    and each PT Claim Result dropdown. Never touches Submit.
    """
    self._alive_page("workflow").bring_to_front()
    summary = {"filled": 0, "failed": 0}

    def track(res):
        summary["filled" if res.get("ok") else "failed"] += 1

    cert = result.get("certificate", {})
    verification = result.get("verification") or {}
    pipeline = result.get("pipeline", "oekotex")
    is_gots = pipeline == "textiles" and (cert.get("standard") or {}).get("value", "").upper() == "GOTS"
    is_te   = pipeline == "textiles" and not is_gots

    # --- License number ---
    # GOTS: prefer DB-confirmed licence; TE: use TE-ID; OEKO-TEX: license_number field
    if is_gots:
        license_no = (verification.get("gots_license")
                      or (cert.get("certificate_number") or {}).get("value"))
    elif is_te:
        license_no = ((cert.get("te_id") or {}).get("value")
                      or verification.get("te_id"))
    else:  # OEKO-TEX
        license_no = (cert.get("license_number") or {}).get("value")
    if license_no:
        track(self._fill_field("license number", license_no))

    # --- Expiration date (DB/API confirmed preferred; PDF extraction as fallback) ---
    if is_gots:
        expiry = (verification.get("certificate_valid_until")
                  or (cert.get("expiration_date") or {}).get("value"))
    elif is_te:
        expiry = (cert.get("expiration_date") or {}).get("value")
    else:  # OEKO-TEX: valid_to from API is authoritative
        expiry = (verification.get("valid_to")
                  or (cert.get("expiration_date") or {}).get("value"))
    if expiry:
        track(self._fill_field("expiration date", expiry[:10]))

    # --- Certifying agent / Certification body ---
    # GOTS: prefer DB org; TE/OEKO-TEX: from PDF extraction
    if is_gots:
        agent = (verification.get("certification_body")
                 or (cert.get("certification_body") or {}).get("value"))
    elif is_te:
        agent = (cert.get("certification_body") or {}).get("value")
    else:  # OEKO-TEX
        agent = ((cert.get("certifying_agent") or {}).get("value")
                 or (cert.get("certification_body") or {}).get("value"))
    if agent:
        track(self._fill_field("certifying agent", agent))

    claim_audit = result.get("claim_audit") or {}
    overall = claim_audit.get("overall") or {}
    if overall.get("audit_result") in ("PASS", "FAIL"):
        track(self._fill_field("audit result", overall["audit_result"]))
    # Fail reason: internal codes match workflow dropdown values exactly — pass through
    if overall.get("fail_reason"):
        track(self._fill_field("fail reason", overall["fail_reason"]))

    for claim in claim_audit.get("claims", []):
        track(self._fill_claim_result(claim["index"], claim["verdict"]))

    # --- Auditor notes (max 200 chars) ---
    nova = result.get("nova_cert_review") or {}
    notes = _build_auditor_notes(overall, result.get("checks", {}),
                                  result.get("verification", {}), nova)
    if notes:
        track(self._fill_field("auditor notes", notes))

    self._log(f"Fill complete: {summary['filled']} fields set, "
              f"{summary['failed']} need manual entry. REVIEW before submitting.")
    return summary


# attach write-back methods to WorkflowBrowser
WorkflowBrowser._fill_field = _fill_field
WorkflowBrowser._fill_claim_result = _fill_claim_result
WorkflowBrowser.fill_audit_results = fill_audit_results

def lookup_te_id(self, te_id: str, entity_name=None) -> dict:
    """SOP 5.1.2a: open a new visible tab in the existing Chrome context and
    run the Textile Exchange database lookup."""
    self._log(f"Looking up TE-ID '{te_id}' on Textile Exchange database ...")
    result = TEDatabaseLookup(headless=False).verify(
        te_id, context=self._context, entity_name=entity_name)
    icon = "✓" if result.status == "VERIFIED" else "✗"
    self._log(f"TE lookup {icon}: {result.status} — {result.detail}")
    return result.to_dict()


WorkflowBrowser.lookup_te_id = lookup_te_id


def fetch_te_page(self, te_id: str, entity_name: str | None = None) -> dict:
    """Extract TE cert data from the currently visible TE details page.

    Call this AFTER the associate has navigated to the company detail page on
    textileexchange.org in the open Chrome tab.  The method finds the TE tab,
    runs the same extraction logic used in automated mode, and returns a dict
    compatible with TEVerificationResult.to_dict().
    """
    # Find the open TE tab in the shared browser context
    te_page = next(
        (p for p in self._context.pages
         if TE_DATABASE_URL.rstrip("/") in (p.url or "")),
        None,
    )
    if te_page is None:
        self._log("TE tab not found — navigate to textileexchange.org first.")
        return {
            "status": "ERROR", "te_id": te_id,
            "detail": "TE tab not open. Run Audit first to open the TE database tab.",
            "manual_check_url": TE_DATABASE_URL,
        }
    self._log(f"Reading TE details page for '{te_id}' ...")
    lookup = TEDatabaseLookup()
    result = lookup._extract(te_page, _normalize_te_id(te_id), entity_name)
    icon = "✓" if result.status == "VERIFIED" else "✗"
    self._log(f"TE fetch {icon}: {result.status} — {result.detail}")
    return result.to_dict()


WorkflowBrowser.fetch_te_page = fetch_te_page


# =============================================================================
# MODULE: gui_app.py
# =============================================================================

"""CPF Audit Assistant — desktop GUI.

Workflow:
  1. Connect & Login  -> dedicated Chrome opens on the workflow task list;
                         complete SSO manually when prompted.
  2. Open Case        -> clicks the first assigned work item automatically;
                         resets all state from the previous case.
  3. Read Case        -> reads cert name + PT claims (API intercept preferred,
                         DOM scrape fallback). Fetches Seller Data + Legal
                         Entity Names silently in the background.
  4. Run Audit        -> browse or auto-capture the cert PDF, then runs
                         extraction + DB verification + PT claim verdicts.
  5. Fill WorkflowApp     -> writes license number, expiry, audit result and
                         every PT Claim Result into the workflow page.
                         NEVER clicks Submit — associate reviews and submits.

Architecture: PySide6 UI on the main thread; one BrowserWorker QThread owns
all Playwright objects (sync API rule) and processes commands from a queue.
"""

import json
import queue
import re
import sys
import traceback
from pathlib import Path

import yaml
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QGridLayout, QGroupBox, QHBoxLayout,
    QLabel, QMainWindow, QPlainTextEdit, QPushButton, QTableWidget,
    QLineEdit, QTableWidgetItem, QVBoxLayout, QWidget, QHeaderView,
)

# ---------------------------------------------------------------------------
# Dark theme — applied globally to the QApplication
# ---------------------------------------------------------------------------
DARK_QSS = """
QWidget {
    background-color: #1e1e1e;
    color: #d4d4d4;
    font-family: "Segoe UI", Arial, sans-serif;
    font-size: 12px;
}
QMainWindow, QDialog {
    background-color: #1e1e1e;
}
QPushButton {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border: 1px solid #444;
    border-radius: 4px;
    padding: 4px 10px;
    min-height: 22px;
}
QPushButton:hover  { background-color: #3a3a3a; border-color: #0078d4; }
QPushButton:pressed { background-color: #0078d4; color: #fff; }
QPushButton:disabled { background-color: #252525; color: #555; border-color: #333; }
QComboBox {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border: 1px solid #444;
    border-radius: 4px;
    padding: 3px 8px;
    min-height: 22px;
}
QComboBox::drop-down { border: none; width: 20px; }
QComboBox::down-arrow { width: 10px; height: 10px; }
QComboBox QAbstractItemView {
    background-color: #2d2d2d;
    color: #d4d4d4;
    selection-background-color: #0078d4;
    border: 1px solid #444;
}
QGroupBox {
    border: 1px solid #3a3a3a;
    border-radius: 5px;
    margin-top: 8px;
    padding-top: 6px;
    font-weight: bold;
    color: #9cdcfe;
}
QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    padding: 0 4px;
    left: 10px;
}
QTableWidget {
    background-color: #252526;
    alternate-background-color: #2a2a2b;
    color: #d4d4d4;
    gridline-color: #3a3a3a;
    border: 1px solid #3a3a3a;
}
QTableWidget::item:selected {
    background-color: #094771;
    color: #fff;
}
QHeaderView::section {
    background-color: #2d2d2d;
    color: #9cdcfe;
    border: none;
    border-right: 1px solid #3a3a3a;
    border-bottom: 1px solid #3a3a3a;
    padding: 4px 6px;
    font-weight: bold;
}
QPlainTextEdit, QTextEdit {
    background-color: #141414;
    color: #9cdcfe;
    border: 1px solid #3a3a3a;
    border-radius: 3px;
    font-family: "Cascadia Code", "Consolas", monospace;
    font-size: 11px;
}
QCheckBox { color: #d4d4d4; spacing: 6px; }
QCheckBox::indicator {
    width: 14px; height: 14px;
    border: 1px solid #555;
    border-radius: 3px;
    background-color: #2d2d2d;
}
QCheckBox::indicator:checked {
    background-color: #0078d4;
    border-color: #0078d4;
}
QScrollBar:vertical {
    background-color: #1e1e1e;
    width: 10px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background-color: #424242;
    border-radius: 5px;
    min-height: 20px;
}
QScrollBar::handle:vertical:hover { background-color: #555; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal {
    background-color: #1e1e1e;
    height: 10px;
}
QScrollBar::handle:horizontal {
    background-color: #424242;
    border-radius: 5px;
    min-width: 20px;
}
QScrollBar::handle:horizontal:hover { background-color: #555; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QToolTip {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border: 1px solid #555;
    padding: 4px;
}
"""



def _resource_dir() -> Path:
    """Read-only bundled assets (default configs) - PyInstaller unpacks
    them to a temp dir (sys._MEIPASS) in a frozen exe."""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    return Path(__file__).parent


def _app_dir() -> Path:
    """External, user-editable location (configs + logs live here)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).parent


BASE_DIR = _resource_dir()
APP_DIR = _app_dir()


def load_yaml(path: Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


# Bootstrap: first run of the exe drops editable configs next to it.
import shutil  # noqa: E402
for _cfg in ("config.yaml", "gui_settings.yaml"):
    if not (APP_DIR / _cfg).exists():
        shutil.copyfile(BASE_DIR / _cfg, APP_DIR / _cfg)

CONFIG = load_yaml(APP_DIR / "config.yaml")
SETTINGS = load_yaml(APP_DIR / "gui_settings.yaml")

# ── Overlay credentials.yaml (sits next to EXE/script — never committed) ────
# Associates paste their own keys here; keeps real creds out of config.yaml.
_creds_path = APP_DIR / "credentials.yaml"
if not _creds_path.exists():
    _creds_path = BASE_DIR / "credentials.yaml"   # dev: same folder as script
if _creds_path.exists():
    try:
        _creds = load_yaml(_creds_path) or {}
        for _section in ("nova_api", "oekotex_api"):
            if _section in _creds and isinstance(_creds[_section], dict):
                CONFIG.setdefault(_section, {}).update(
                    {k: v for k, v in _creds[_section].items() if v not in (None, "")}
                )
    except Exception as _ce:
        print(f"[config] credentials.yaml load error: {_ce}")

# ── Auto-enrich product_type_keywords from te_product_categories ────────────
# When config.yaml gains a new TE code row (e.g. PC0029), all its 'includes'
# and the code itself are injected into product_type_keywords automatically.
# No Python change needed — just edit config.yaml.
def _enrich_pt_keywords(cfg: dict) -> None:
    """Merge te_product_categories entries into product_type_keywords."""
    te_cats = cfg.get("te_product_categories") or {}
    pt_kw   = cfg.setdefault("product_type_keywords", {})
    for code, entry in te_cats.items():
        pt_enum = (entry or {}).get("pt")
        if not pt_enum:
            continue
        kw_list = pt_kw.setdefault(pt_enum, [])
        # Add the TE code itself (e.g. "pc0022") as a keyword
        code_lower = code.lower()
        if code_lower not in kw_list:
            kw_list.append(code_lower)
        # Add all 'includes' entries
        for inc in ((entry or {}).get("includes") or []):
            inc_lower = inc.lower()
            if inc_lower not in kw_list:
                kw_list.append(inc_lower)

_enrich_pt_keywords(CONFIG)

# Build human-readable TE category summary for Nova prompts
def _build_te_category_table(cfg: dict) -> str:
    """Return a compact one-liner per TE code for injection into Nova prompts."""
    te_cats = cfg.get("te_product_categories") or {}
    lines = []
    for code, entry in te_cats.items():
        entry = entry or {}
        pt    = entry.get("pt") or "?"
        label = entry.get("label") or ""
        incs  = entry.get("includes") or []
        inc_str = ", ".join(incs[:5]) + ("..." if len(incs) > 5 else "")
        lines.append(f"  {code}={label} → {pt} (e.g. {inc_str})")
    return "\n".join(lines)

_TE_CATEGORY_TABLE = _build_te_category_table(CONFIG)
for key in ("profile_dir", "download_dir"):
    SETTINGS[key] = str(Path(SETTINGS[key]).expanduser())

# The associate can pick a work folder (where certificate PDFs are saved);
# the choice persists in a small file next to the app, keeping the yaml's
# comments intact.
WORK_FOLDER_FILE = APP_DIR / "work_folder.txt"
if WORK_FOLDER_FILE.exists():
    _saved = WORK_FOLDER_FILE.read_text(encoding="utf-8").strip()
    if _saved:
        SETTINGS["download_dir"] = _saved

# Persistent session logs (shared later for co-build): one file per day.
LOG_DIR = APP_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)


def write_log_file(text: str) -> None:
    from datetime import datetime
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    path = LOG_DIR / f"gui-{datetime.now():%Y-%m-%d}.log"
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"[{stamp}] {text}\n")



# =============================================================================
# ---------------------------------------------------------------------------
# AI API configuration — set via environment variables or credentials.yaml
# ---------------------------------------------------------------------------
import os as _os
_AI_API_URL   = _os.environ.get("AI_API_URL",   "https://your-ai-api.example.com/v1/chat/completions")
_AI_MODEL     = _os.environ.get("AI_MODEL",     "your-model-name")
# (These are also overridable via nova_api section in credentials.yaml)

# Nova AI reasoning client
# =============================================================================
class NovaClient:
    """Amazon Nova API — advisory second-pass for SECONDARY_AUDIT claims."""

    _SYSTEM = (
        "You are a CPF certificate audit specialist. "
        "Determine whether a PT claim falls within a product scope certificate. "
        "Reply ONLY with valid JSON — no markdown, no extra text."
    )

    def __init__(self, cfg: dict):
        self._api_key  = cfg.get("api_key", "")
        self._model    = cfg.get("model", "your-model-name")
        self._base_url = cfg.get("base_url", "https://your-ai-api.example.com/v1")
        self._enabled  = bool(cfg.get("enabled", False)) and bool(self._api_key)
        self._client   = None
        self._rpm_limit: int  = int(cfg.get("rpm_limit", 18))   # 20 RPM; 18 = safety buffer
        self._call_log: list  = []                                # timestamps of recent calls

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _check_rate(self, on_log=None) -> bool:
        """True if a call is allowed under the RPM cap; records the call."""
        import time
        now = time.time()
        self._call_log = [t for t in self._call_log if now - t < 60.0]
        if len(self._call_log) >= self._rpm_limit:
            if on_log:
                on_log(f"[Nova] Rate limit ({self._rpm_limit} RPM) reached — skipping call.")
            return False
        self._call_log.append(now)
        return True

    def _get_client(self):
        if self._client is None:
            from openai import OpenAI
            self._client = OpenAI(api_key=self._api_key, base_url=self._base_url)
        return self._client

    def review_claim(self, scope_text: str, claim: dict) -> dict:
        if not self._enabled:
            return {}
        prompt = (
            f"CERTIFICATE SCOPE:\n{scope_text or '(not available)'}\n\n"
            f"PT CLAIM:\n"
            f"  Product type: {claim.get('product_type', '(unknown)')}\n"
            f"  Material:     {claim.get('composition_raw', '(unknown)')}\n\n"
            "Does this PT claim fall within the certified scope? "
            "Note: if the scope uses umbrella/product-appendix language, "
            "lean toward SECONDARY_AUDIT rather than FAIL — a human should verify.\n"
            'Reply ONLY with JSON: {"verdict":"PASS"|"SECONDARY_AUDIT"|"FAIL","reasoning":"one sentence"}\n'
            "PASS=clearly covered; FAIL=clearly excluded (wrong material, banned, wrong cert type); "
            "SECONDARY_AUDIT=umbrella scope, product appendix reference, or ambiguous. Be conservative."
        )
        try:
            resp = self._get_client().chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": self._SYSTEM},
                    {"role": "user",   "content": prompt},
                ],
                stream=False,
            )
            raw = resp.choices[0].message.content.strip()
            if raw.startswith("```"):
                raw = raw.split("```")[1]
                if raw.startswith("json"):
                    raw = raw[4:]
                raw = raw.strip()
            data    = json.loads(raw)
            verdict = data.get("verdict", "SECONDARY_AUDIT")
            if verdict not in ("PASS", "SECONDARY_AUDIT", "FAIL"):
                verdict = "SECONDARY_AUDIT"
            return {
                "verdict":   verdict,
                "reasoning": data.get("reasoning", ""),
                "tokens":    resp.usage.total_tokens if resp.usage else 0,
            }
        except Exception as exc:
            return {"verdict": "SECONDARY_AUDIT", "reasoning": f"Nova error: {exc}"}

    def review_cert(self, cert_data: dict, checks: dict, provided_names: list,
                    on_log=None) -> dict:
        """One call: entity re-assessment + overall cert validity.

        cert_data keys: standard, expiry, cert_body, entity
        checks keys:    certificate_type, expiry, certification_body, entity_check
        """
        if not self._enabled:
            return {}
        if not self._check_rate(on_log):
            return {"cert_verdict": "REVIEW", "entity_match": "REVIEW",
                    "reasoning": "Rate limit — verify manually."}
        ec = checks.get("entity_check", {})
        prompt = (
            "CERTIFICATE DATA:\n"
            f"  Standard:  {cert_data.get('standard','?')}\n"
            f"  Expiry:    {cert_data.get('expiry','?')}\n"
            f"  Cert body: {cert_data.get('cert_body','?')}\n"
            f"  Entity on cert: {cert_data.get('entity','(not extracted)')}\n"
            f"  Provided seller names: {', '.join(provided_names) if provided_names else '(none)'}\n\n"
            "STRUCTURAL CHECK RESULTS:\n"
            f"  Cert type: {checks.get('certificate_type',{}).get('status','?')}\n"
            f"  Expiry:    {checks.get('expiry',{}).get('status','?')}\n"
            f"  CB:        {checks.get('certification_body',{}).get('status','?')}\n"
            f"  Entity:    {ec.get('status','?')} \u2014 {ec.get('detail','')}\n\n"
            "Task: (1) Re-assess entity match \u2014 consider aliases, abbreviations, "
            "different legal forms (Ltd/Co/Inc/GmbH), subsidiary names, and the "
            "fact that entity names on certs can differ from trade names. "
            "(2) Give overall cert validity verdict.\n"
            'Reply ONLY with JSON (no markdown): '
            '{"entity_match":"PASS"|"FAIL"|"REVIEW",'
            '"cert_verdict":"VALID"|"INVALID"|"REVIEW",'
            '"reasoning":"one sentence"}'
        )
        try:
            resp = self._get_client().chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": self._SYSTEM},
                    {"role": "user",   "content": prompt},
                ],
                stream=False,
            )
            raw = resp.choices[0].message.content.strip()
            if raw.startswith("```"):
                raw = raw.split("```")[1]
                if raw.startswith("json"):
                    raw = raw[4:]
                raw = raw.strip()
            data = json.loads(raw)
            for k in ("entity_match", "cert_verdict"):
                if data.get(k) not in ("PASS", "FAIL", "REVIEW", "VALID", "INVALID"):
                    data[k] = "REVIEW"
            if on_log:
                on_log(f"[Nova] Cert: {data.get('cert_verdict','?')} | "
                       f"entity={data.get('entity_match','?')} — {data.get('reasoning','')}")
            return data
        except Exception as exc:
            if on_log:
                on_log(f"[Nova] Cert review error: {exc}")
            return {"cert_verdict": "REVIEW", "entity_match": "REVIEW",
                    "reasoning": f"Nova error: {exc}"}

    def review_all(self, claim_audit, scope_text, on_log=None,
                   cert_fail=None) -> None:
        """Batch-review uncertain claims — ONE API call for all claims.

        When cert_fail is None (cert structurally OK, scope matching failed),
        also includes NO_PT_MATCH / NO_MATERIAL_MATCH claims — umbrella scope
        cases Nova can reason about.
        When cert_fail is set, only SECONDARY_AUDIT claims are reviewed.
        Falls back to per-claim calls if batch JSON parse fails.
        """
        if not self._enabled or not claim_audit:
            return
        if cert_fail is None:
            _scope_fails = {"NO_PT_MATCH", "NO_MATERIAL_MATCH",
                            "NO_PT_AND_MATERIAL_MATCH"}
            secondary = [c for c in claim_audit.get("claims", [])
                         if c.get("verdict") in _scope_fails
                         or c.get("verdict") == "SECONDARY_AUDIT"]
        else:
            secondary = [c for c in claim_audit.get("claims", [])
                         if c.get("verdict") == "SECONDARY_AUDIT"]
        if not secondary:
            return
        if not self._check_rate(on_log):
            return
        mode = "scope-match+ambiguous" if cert_fail is None else "ambiguous only"
        if on_log:
            on_log(f"[Nova] Reviewing {len(secondary)} claim(s) as batch ({mode}) ...")
        claims_text = "\n".join(
            f"[{c.get('index','?')}] product_type={c.get('product_type','?')!r} "
            f"material={c.get('composition_raw','?')!r}"
            for c in secondary
        )
        prompt = (
            f"CERTIFICATE SCOPE:\n{scope_text or '(not available)'}\n\n"
            f"PT CLAIMS TO REVIEW:\n{claims_text}\n\n"
            "For each claim, determine if it falls within the certified scope. "
            "If the scope uses umbrella/product-appendix language, lean toward SECONDARY_AUDIT.\n"
            "PASS=clearly covered. FAIL=clearly excluded (wrong material or cert type). "
            "SECONDARY_AUDIT=ambiguous, umbrella language, or product appendix reference.\n"
            'Reply ONLY with a JSON array (no markdown): '
            '[{"index":N,"verdict":"PASS"|"SECONDARY_AUDIT"|"FAIL","reasoning":"one sentence"},...]'
        )
        try:
            resp = self._get_client().chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": self._SYSTEM},
                    {"role": "user",   "content": prompt},
                ],
                stream=False,
            )
            raw = resp.choices[0].message.content.strip()
            if raw.startswith("```"):
                raw = raw.split("```")[1]
                if raw.startswith("json"):
                    raw = raw[4:]
                raw = raw.strip()
            items = json.loads(raw)
            if not isinstance(items, list):
                raise ValueError(f"Expected JSON array, got {type(items).__name__}")
            # Map results back by index
            idx_map = {str(c.get("index", "?")): c for c in secondary}
            total_toks = resp.usage.total_tokens if resp.usage else 0
            for item in items:
                key = str(item.get("index", "?"))
                if key not in idx_map:
                    continue
                v = item.get("verdict", "SECONDARY_AUDIT")
                if v not in ("PASS", "SECONDARY_AUDIT", "FAIL"):
                    v = "SECONDARY_AUDIT"
                idx_map[key]["nova_review"] = {
                    "verdict":   v,
                    "reasoning": item.get("reasoning", ""),
                    "tokens":    total_toks,
                }
                if on_log:
                    on_log(f"[Nova] Claim #{key}: {v} — {item.get('reasoning','')}")
        except Exception as exc:
            if on_log:
                on_log(f"[Nova] Batch error ({exc}) — falling back to per-claim calls ...")
            for c in secondary:
                if not self._check_rate(on_log):
                    break
                try:
                    result = self.review_claim(scope_text or "", c)
                    c["nova_review"] = result
                    if on_log and result.get("reasoning"):
                        on_log(f"[Nova] Claim #{c.get('index','?')}: "
                               f"{result.get('verdict','?')} — {result['reasoning']}")
                except Exception as exc2:
                    if on_log:
                        on_log(f"[Nova] Claim #{c.get('index','?')} error: {exc2}")


    def review_audit(self, cert_data: dict, checks: dict, provided_names: list,
                     claim_audit, scope_text: str, cert_fail,
                     on_log=None) -> dict:
        """ONE Nova call: cert validity + entity match + all uncertain claims.

        Replaces review_cert + review_all.
        Mutates claim dicts in-place (nova_review key).
        Returns cert-level dict: {cert_verdict, entity_match, reasoning}.
        """
        if not self._enabled:
            return {}
        if not self._check_rate(on_log):
            return {"cert_verdict": "REVIEW", "entity_match": "REVIEW",
                    "reasoning": "Rate limit — verify manually."}
        ec = checks.get("entity_check", {})
        _std = str(cert_data.get("standard", "?")).upper()
        cert_str = (
            "CERTIFICATE DATA:\n"
            + "  Standard:  " + _std + "\n"
            + "  Expiry:    " + str(cert_data.get("expiry", "?")) + "\n"
            + "  Cert body: " + str(cert_data.get("cert_body", "?")) + "\n"
            + "  Entity on cert: " + (str(cert_data.get("entity")) if cert_data.get("entity") else "[NOT FOUND in PDF — entity field could not be extracted]") + "\n"
            + "  Provided seller names: "
            + (", ".join(provided_names) if provided_names else "(none)") + "\n\n"
            + "STRUCTURAL CHECKS:\n"
            + "  Cert type: " + str(checks.get("certificate_type", {}).get("status", "?")) + "\n"
            + "  Expiry:    " + str(checks.get("expiry", {}).get("status", "?")) + "\n"
            + "  CB:        " + str(checks.get("certification_body", {}).get("status", "?")) + "\n"
            + "  Entity:    " + str(ec.get("status", "?"))
            + " — " + str(ec.get("detail", "")) + "\n\n"
        )
        # Build standard-specific guidance for Nova
        _std_rules = ""
        if any(s in _std for s in ("GRS", "RCS", "OCS", "RWS")):
            _std_rules = (
                "TEXTILE EXCHANGE RULES (apply to all claims below):\n"
                "- Cert scope certifies the supply chain handles recycled/organic content — it does NOT need "
                "to list specific product types or exact material names.\n"
                "- RM cert codes (e.g. RM0271) paired per component = that component IS certified. "
                "All RM-coded components count toward certified %. \n"
                "- Hardline goods (electronics, metal, plastic, glass products) are fully valid RCS/GRS items.\n"
                "- TE PRODUCT CATEGORY CODES (match cert scope codes to WorkflowApp PT):\n"
                + _TE_CATEGORY_TABLE + "\n"
                + "  PD0100=Other (catch-all detail) — inherits parent category coverage.\n"
                + "  If the scope shows a TE code, match it to the corresponding WorkflowApp PT.\n"
                "- 'GRS' scope passes any product with >50% recycled content; "
                "'RCS 100' requires ≥95%; 'RCS Blended' 50–94%.\n"
                "- If scope says 'all products', 'recycled content products', or is broadly worded — "
                "lean SECONDARY_AUDIT (not FAIL) unless claim clearly violates it.\n"
                "- ONLY fail a claim for PT/material if the scope EXPLICITLY excludes that category.\n\n"
            )
        elif "GOTS" in _std:
            _std_rules = (
                "GOTS RULES:\n"
                "- ≥70% organic content required. Bamboo/bamboo-derived = hard FAIL.\n"
                "- Organic content must be explicitly stated in the claim composition.\n\n"
            )
        elif "OEKO" in _std or "S100" in _std or "STANDARD 100" in _std:
            _std_rules = (
                "OEKO-TEX S100 RULES:\n"
                "- No % threshold check needed — only verify base material/fiber type is in scope.\n"
                "- Hardware, steel, metal hardware → IGNORE completely in material matching.\n"
                "- Polymer → OK if not present on cert (ignore).\n"
                "- PP/Polypropylene MUST be present exactly — no synonyms.\n"
                "- Chenille MUST be present exactly — no synonyms.\n"
                "- Microfiber = Polyester. Sherpa = Polyester. Faux Fur = Polyester.\n"
                "- TPR = TPE = Rubber. PU = PUR (but TPU ≠ PU — secondary audit if only PU present).\n"
                "- API result takes precedence over scope cert if they conflict.\n"
                "- Umbrella scope terms: 'all products', 'home textiles', 'all types of home textiles' "
                "→ lean SECONDARY_AUDIT, not hard fail.\n\n"
            )
        _scope_fails = {"NO_PT_MATCH", "NO_MATERIAL_MATCH", "NO_PT_AND_MATERIAL_MATCH",
                        "NO_CLAIM_MATCH", "SECONDARY_AUDIT",
                        "INSUFFICIENT_CERTIFIED_CONTENT"}
        if cert_fail is None:
            to_review = [c for c in (claim_audit or {}).get("claims", [])
                         if c.get("verdict") in _scope_fails]
        else:
            to_review = [c for c in (claim_audit or {}).get("claims", [])
                         if c.get("verdict") == "SECONDARY_AUDIT"]
        claims_str = ""
        if to_review:
            item_lines = [
                "[" + str(c.get("index", "?")) + "] "
                + "product_type=" + repr(c.get("product_type", "?")) + " "
                + "material=" + repr(c.get("composition_raw", "?")) + " "
                + "verdict=" + str(c.get("verdict", "?")) + " "
                + "reason=" + repr("; ".join(c.get("reasons", [])))
                for c in to_review
            ]
            claims_str = (
                "SCOPE TEXT:\n" + (scope_text or "(not available)") + "\n\n"
                + "PT CLAIMS (" + str(len(to_review)) + "):\n"
                + "\n".join(item_lines) + "\n\n"
            )
        prompt = (
            cert_str + _std_rules + claims_str
            + "TASKS:\n"
            + "1. Cert validity: VALID=all checks OK; INVALID=hard fail; REVIEW=uncertain.\n"
            + "2. Entity match — YOU are the authoritative decision-maker (the code pre-check above is "
            "reference only). Compare every provided seller name against the certificate entity name. "
            + ("Entity NOT found in PDF — use TE-ID, cert body, and standard as circumstantial evidence. "
               "Return REVIEW unless names are clearly incompatible. "
               if not (cert_data.get("entity") or None) else "")
            + ("Rules: ignore legal-form suffixes (Co., Ltd., LLC, Inc.); accept aliases, "
               "abbreviations, CJK/pinyin transliteration variants, and parent/subsidiary "
               "relationships as PASS. Return PASS if any name matches; FAIL if clearly "
               "different entities; REVIEW if uncertain.\n")
        )
        _is_umbrella = any(s in _std for s in ("GRS", "RCS", "OCS", "RWS"))
        if to_review:
            if _is_umbrella:
                prompt += (
                    "3. UMBRELLA CERT EVALUATION — code pre-check was intentionally skipped.\n"
                    "   YOU must determine PASS or FAIL by reading the cert appendix directly:\n"
                    "   a. Use general product knowledge to match the claim's product_type to the\n"
                    "      cert's listed products (e.g. PERSONAL_COMPUTER matches Mini PC, Desktop,\n"
                    "      Laptop, Workstation, NAS, Docking Station; CELL_PHONE matches Smartphone, etc.)\n"
                    "   b. Compare the claim's material composition + percentages against the cert\n"
                    "      Products Appendix line by line. RM-coded components = certified.\n"
                    "   c. PASS if the product is covered AND materials/percentages are consistent\n"
                    "      with the cert appendix (exact match or reasonable variation).\n"
                    "   d. FAIL only if the cert EXPLICITLY excludes the product OR a banned material\n"
                    "      (bamboo/viscose/rayon) appears in the composition.\n"
                    "   e. SECONDARY_AUDIT only if genuinely ambiguous after reading the appendix.\n"
                    "   Aim for a definitive PASS or FAIL — SECONDARY_AUDIT is the last resort.\n"
                )
            else:
                prompt += (
                    "3. Each PT claim: apply the standard-specific rules above, then assess "
                    "whether the claim falls within the cert scope. "
                    "Umbrella/broadly-worded scope → lean SECONDARY_AUDIT, not FAIL. "
                    "NO_CLAIM_MATCH (missing %) is still FAIL unless scope clearly covers the product.\n"
                )
        prompt += (
            '{"cert_verdict":"VALID"|"INVALID"|"REVIEW",'
            '"entity_match":"PASS"|"FAIL"|"REVIEW",'
            '"reasoning":"one sentence"'
        )
        if to_review:
            prompt += (
                ',"claims":[{"index":N,"verdict":"PASS"|"SECONDARY_AUDIT"|"FAIL",'
                '"reasoning":"one sentence"},...]}'
            )
        else:
            prompt += "}"
        try:
            resp = self._get_client().chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": self._SYSTEM},
                    {"role": "user",   "content": prompt},
                ],
                stream=False,
            )
            raw = resp.choices[0].message.content.strip()
            if raw.startswith("```"):
                raw = raw.split("```")[1]
                if raw.startswith("json"):
                    raw = raw[4:]
                raw = raw.strip()
            data = json.loads(raw)
            for k, valid in (("cert_verdict", ("VALID", "INVALID", "REVIEW")),
                             ("entity_match",  ("PASS", "FAIL", "REVIEW"))):
                if data.get(k) not in valid:
                    data[k] = "REVIEW"
            if to_review and isinstance(data.get("claims"), list):
                idx_map = {str(c.get("index", "?")): c for c in to_review}
                for item in data["claims"]:
                    key = str(item.get("index", "?"))
                    if key not in idx_map:
                        continue
                    v = item.get("verdict", "SECONDARY_AUDIT")
                    if v not in ("PASS", "SECONDARY_AUDIT", "FAIL"):
                        v = "SECONDARY_AUDIT"
                    idx_map[key]["nova_review"] = {
                        "verdict":   v,
                        "reasoning": item.get("reasoning", ""),
                        "tokens":    resp.usage.total_tokens if resp.usage else 0,
                    }
            tok = resp.usage.total_tokens if resp.usage else "?"
            if on_log:
                on_log(
                    "[Nova] Cert: " + str(data.get("cert_verdict", "?"))
                    + " | entity=" + str(data.get("entity_match", "?"))
                    + " | " + str(len(to_review)) + " claim(s) reviewed"
                    + " | " + str(tok) + " tokens"
                    + " | " + str(data.get("reasoning", ""))
                )
            return {k: v for k, v in data.items() if k != "claims"}
        except Exception as exc:
            if on_log:
                on_log("[Nova] review_audit error: " + str(exc))
            return {"cert_verdict": "REVIEW", "entity_match": "REVIEW",
                    "reasoning": "Nova error: " + str(exc)}


# ============================================================== worker thread
class BrowserWorker(QThread):
    """Owns the Playwright browser AND runs audits, keeping the UI responsive."""
    log = Signal(str)
    auth_state = Signal(bool)
    case_read = Signal(dict)
    download_captured = Signal(str)
    audit_done = Signal(dict)
    fill_done = Signal(dict)
    dom_diag = Signal(str)
    te_lookup_done = Signal(dict)
    te_fetched = Signal(dict)
    failed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._commands: queue.Queue = queue.Queue()
        self._browser: WorkflowBrowser | None = None
        self._oekotex = OekoTexClient(CONFIG.get("oekotex_api", {}))
        self._nova    = NovaClient(CONFIG.get("nova_api", {}))

    def submit(self, command: str, payload: dict | None = None) -> None:
        self._commands.put((command, payload or {}))

    def run(self) -> None:  # worker thread main loop
        while True:
            command, payload = self._commands.get()
            if command == "quit":
                if self._browser:
                    self._browser.stop()
                return
            try:
                self._dispatch(command, payload)
            except Exception:
                self.failed.emit(traceback.format_exc(limit=3))

    # ---------------------------------------------------------- commands
    def _dispatch(self, command: str, payload: dict) -> None:
        if command == "connect":
            if self._browser is None:
                self._browser = WorkflowBrowser(
                    SETTINGS,
                    on_log=self.log.emit,
                    on_download=self.download_captured.emit,
                )
                self._browser.start()
            self._browser.open_task_list()
            ok = self._browser.wait_for_authentication(
                SETTINGS.get("auth_timeout_seconds", 180))
            self.auth_state.emit(ok)
        elif command == "open_case":
            self._require_browser().open_first_case()
        elif command == "read_case":
            self.case_read.emit(self._require_browser().read_case())
        elif command == "read_all":
            # Combined: read case fields + all 3 data tabs + PDF in one shot
            self.case_read.emit(self._require_browser().read_case())
            self._require_browser().fetch_certificate_pdf()

        elif command == "read_pdf":
            self._require_browser().fetch_certificate_pdf()
        elif command == "set_folder":
            if self._browser:
                self._browser.download_dir = Path(payload["folder"])
                self._browser.download_dir.mkdir(parents=True, exist_ok=True)
            self.log.emit(f"Work folder set: {payload['folder']}")
        elif command == "seller_documents":
            self._require_browser().click_seller_documents()
        elif command == "audit":
            self.audit_done.emit(self._run_audit(payload))
        elif command == "fill":
            self.fill_done.emit(
                self._require_browser().fill_audit_results(payload["result"]))
        elif command == "diagnose_dom":
            import json as _jd, pathlib as _pl
            _elements = self._require_browser()._alive_page("workflow").evaluate(DOM_DIAGNOSTIC_JS)
            _out = _pl.Path(SETTINGS.get("download_dir",
                _pl.Path.home() / ".cpf-audit-assistant" / "downloads")) / "dom_diagnostic.json"
            _out.parent.mkdir(parents=True, exist_ok=True)
            _out.write_text(_jd.dumps(_elements, indent=2, ensure_ascii=False), encoding="utf-8")
            self.log.emit(f"DOM diagnostic: {len(_elements)} elements — saved to {_out}")
            # Emit top labels so the log panel shows them
            _labels = " | ".join(
                str(e.get("aria") or e.get("text") or e.get("tag","?"))
                for e in _elements[:40] if e.get("aria") or e.get("text")
            )
            self.log.emit(f"Labels: {_labels[:500]}")
            self.dom_diag.emit(str(_out))
        elif command == "te_lookup":
            te_id = payload.get("te_id", "")
            entity_name = payload.get("entity_name")
            self.te_lookup_done.emit(
                self._require_browser().lookup_te_id(te_id, entity_name))
        elif command == "fetch_te":
            te_id       = payload.get("te_id", "")
            entity_name = payload.get("entity_name")
            self.te_fetched.emit(
                self._require_browser().fetch_te_page(te_id, entity_name))

    def _require_browser(self) -> WorkflowBrowser:
        if not (self._browser and self._browser.started):
            raise RuntimeError("Browser not connected - click 'Connect & Login' first.")
        return self._browser

    # ---------------------------------------------------------- audit engine
    @staticmethod
    def _parse_entity_names(raw: str) -> list:
        """Parse entity_names_raw which may be:
          - plain comma-separated text ("ACME Corp, ACME Ltd")
          - a JSON array  (["ACME Corp", "ACME Ltd"])
          - a raw Seller Data JSON dict  ({"legalEntityNames": [...], ...})
          - a tab-separated DOM-scraped blob pasted from WorkflowApp/Chrome
            (lines like '0\t"MICRO COMPUTER Co., Ltd."', 'requestorEntityType\t"SELLER_PARTNER_ACCOUNT"')
        UUIDs are always filtered out.
        """
        import json as _j, re as _re
        _UUID = _re.compile(
            r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', _re.I)
        raw = (raw or "").strip()
        if not raw:
            return []
        names: list = []

        # -- Path 1: tab-separated DOM format (detect by presence of \t) ----------
        # Lines: '0\t"MICRO COMPUTER Co., Ltd."'  or  '"BRAND NAME"\t1'
        # Only pull values whose paired key is a plain numeric index (array slot).
        # Skip metadata lines like 'requestorEntityType\t"SELLER_PARTNER_ACCOUNT"'.
        if "\t" in raw:
            _tab_names = []
            for line in raw.splitlines():
                line = line.strip()
                if "\t" not in line:
                    continue
                parts = line.split("\t", 1)
                k = parts[0].strip().strip('"').strip("'")
                v = parts[1].strip().strip('"').strip("'") if len(parts) > 1 else ""
                if k.isdigit() and v and len(v) > 2 and not _UUID.match(v):
                    _tab_names.append(v)          # key=index, value=name
                elif v.isdigit() and k and len(k) > 2 and not _UUID.match(k):
                    _tab_names.append(k)          # reversed: key=name, value=index
            if _tab_names:
                # Deduplicate case-insensitively, preserve order
                seen: set = set()
                result = []
                for n in _tab_names:
                    if n.lower() not in seen:
                        seen.add(n.lower())
                        result.append(n)
                return result
            # fallthrough: tabs present but no indexed pairs found — try JSON path

        # -- Path 2: JSON (array or dict) -----------------------------------------
        names = []
        try:
            data = _j.loads(raw)
            if isinstance(data, list):
                names = [str(x).strip() for x in data if x]
            elif isinstance(data, dict):
                for key in ("legalEntityNames", "legal_entity_names",
                            "entities", "brandNames", "brand_names"):
                    val = data.get(key, [])
                    if isinstance(val, list):
                        names.extend(str(x).strip() for x in val if x)
        except (_j.JSONDecodeError, ValueError):
            # -- Path 3: plain text / comma-separated (no tabs, not JSON) ----------
            # Split on newline first, then comma — but preserve company names that
            # contain commas by NOT splitting unless the fragment looks like a
            # continuation ("Ltd.", "Inc.", "Co." alone).
            names = [n.strip() for chunk in raw.splitlines()
                     for n in chunk.split(",") if n.strip()]

        # Strip stray JSON punctuation from each token
        cleaned = []
        for n in names:
            n = n.strip().strip('"').strip("'").strip("[]{}").strip()
            if n and not _UUID.match(n):
                cleaned.append(n)
        return cleaned

    def _run_audit(self, payload: dict) -> dict:
        pdf_path, claims_blob = payload["pdf_path"], payload["claims"]
        certification = payload["certification"]
        entity_names_raw = payload.get("entity_names", "")
        provided_names = self._parse_entity_names(entity_names_raw)
        pdf_bytes = Path(pdf_path).read_bytes()
        profile = CONFIG["certifications"][certification]

        if profile["pipeline"] == "textiles":
            cert = extract_textile_certificate(
                pdf_bytes, CONFIG["textile_certification_bodies"])
            # ── Diagnostic: log what was extracted from the PDF ──────────────
            self.log.emit(f"[PDF] Standard:     {cert.standard.value or '(not found)'}")
            self.log.emit(f"[PDF] Cert number:  {cert.certificate_number.value or '(not found)'}")
            self.log.emit(f"[PDF] TE-ID:        {cert.te_id.value or '(not found)'}")
            self.log.emit(f"[PDF] Expiry:       {cert.expiration_date.value or '(not found)'}")
            self.log.emit(f"[PDF] Cert body:    {cert.certification_body.value or '(not found)'}")
            self.log.emit(f"[PDF] Entity:       {cert.entity_name.value or '(not found)'}")
            if cert.products_text:
                self.log.emit(f"[PDF] Scope text:   {cert.products_text[:120].replace(chr(10),' ')}...")
            else:
                self.log.emit("[PDF] Scope text:   NOT FOUND — all PT claims will go to SECONDARY_AUDIT. "
                              "Check that the PDF is the scope certificate, not a transaction certificate.")
            if cert.warnings:
                for w in cert.warnings:
                    self.log.emit(f"[PDF] Warning: {w}")
            # ────────────────────────────────────────────────────────────────
            cert_type = check_certificate_type(
                cert.standard.value, profile.get("expected_standards", []))
            expiry = check_expiry(cert.expiration_date.value,
                                  profile.get("expiry_buffer_days", 30))
            cb = check_certification_body(
                cert.certification_body.value, CONFIG["textile_certification_bodies"])
            entity_check = check_entity_names(provided_names, cert.entity_name.value)
            ec_icon = "✓" if entity_check["status"] == "OK" else ("✗" if entity_check["status"] == "FAIL" else "?")
            _nova_handles_entity = self._nova.enabled
            self.log.emit(
                f"[Entity] {ec_icon} {entity_check['status']} — {entity_check.get('detail', '')}"
                + (" (→ Nova will decide)" if _nova_handles_entity else "")
            )
            # Structural cert_fail: cert type / expiry / CB only.
            # Entity match is delegated to Nova (code result is context only).
            # Fall back to code-based entity check only when Nova is disabled.
            cert_fail = next(
                (c["fail_reason"] for c in (cert_type, cb, expiry)
                 if c.get("status") == "FAIL"), None)
            if not _nova_handles_entity and entity_check.get("status") == "FAIL":
                cert_fail = cert_fail or entity_check.get("fail_reason")
            # ── Cert validity summary (shown BEFORE claim audit) ─────────────
            self.log.emit("─── Certificate Validity ───────────────────────────────────")
            self.log.emit(f"  Cert type : {cert_type.get('status','?')} | "
                          f"Expiry: {expiry.get('status','?')} | "
                          f"CB: {cb.get('status','?')} | "
                          f"Entity: {entity_check.get('status','?')}")
            if cert_fail:
                self.log.emit(f"  ✗ CERT FAIL → {cert_fail}  (claim audit skipped)")
            else:
                self.log.emit("  ✓ Cert passes all structural checks — proceeding to claim audit.")
            self.log.emit("────────────────────────────────────────────────────────────")
            # Tier 1 check against fetched brand names
            tier1 = check_tier1(provided_names, CONFIG.get("tier1_brands", {}))
            if tier1["is_tier1"]:
                self.log.emit(f"*** TIER 1 BRAND ({', '.join(tier1['matched'])}) - "
                              "complete audit, raise SIM, submit ONLY after confirmation. ***")
            # When cert structurally fails, skip claim evaluation — result is FAIL already.
            # Build a synthetic claim_audit so fill_audit_results can write FAIL+reason.
            if cert_fail:
                claim_audit = {
                    "claims": [],
                    "overall": {"audit_result": "FAIL", "fail_reason": cert_fail},
                    "counts": {"total": 0, "pass": 0, "fail": 0, "review": 0},
                }
            else:
                claim_audit = audit_textile_claims(
                    claims_blob, cert.products_text, profile,
                    CONFIG["material_synonyms"], CONFIG["product_type_keywords"],
                    CONFIG.get("intermediate_product_keywords", []),
                    CONFIG.get("end_product_keywords", []),
                    cert_level_fail=None) if claims_blob.strip() else None
            # ONE Nova call: cert validity + entity match + all uncertain claims
            nova_cert_review = self._nova.review_audit(
                cert_data={
                    "standard":  cert.standard.value,
                    "expiry":    cert.expiration_date.value,
                    "cert_body": cert.certification_body.value,
                    "entity":    cert.entity_name.value,
                },
                checks={"certificate_type": cert_type, "expiry": expiry,
                        "certification_body": cb, "entity_check": entity_check},
                provided_names=provided_names,
                claim_audit=claim_audit,
                scope_text=cert.products_text,
                cert_fail=cert_fail,
                on_log=self.log.emit,
            ) if self._nova.enabled else {}

            # Apply Nova's entity_match as the authoritative verdict
            _nova_entity = (nova_cert_review.get("entity_match") or "").upper()
            if _nova_entity == "FAIL":
                # Nova confirmed entity mismatch — mark overall FAIL if not already
                _ca_ov = (claim_audit or {}).get("overall") or {}
                if _ca_ov.get("audit_result") != "FAIL":
                    if claim_audit:
                        claim_audit["overall"]["audit_result"] = "FAIL"
                        claim_audit["overall"].setdefault("fail_reason", "NO_SELLER_NAME_MATCH")
                    else:
                        claim_audit = {
                            "claims": [],
                            "overall": {"audit_result": "FAIL",
                                        "fail_reason": "NO_SELLER_NAME_MATCH"},
                            "counts": {"total": 0, "pass": 0, "fail": 0, "review": 0},
                        }
                self.log.emit("[Entity] ✗ FAIL — Nova confirmed entity mismatch "
                              "(NO_SELLER_NAME_MATCH).")
            elif _nova_entity == "PASS":
                self.log.emit("[Entity] ✓ PASS — Nova confirmed entity match.")
            elif _nova_entity == "REVIEW":
                self.log.emit("[Entity] ? REVIEW — Nova could not confirm entity match; "
                              "manual verification required.")

            # SOP Step 6.2 (GOTS) / Step 5.1.2a (TE) — database lookup
            entity_for_check = cert.entity_name.value or None
            is_gots = (cert.standard.value or "").upper() == "GOTS"

            if is_gots:
                # GOTS: direct REST API — no browser, no PR0035 check
                gots_result = None
                lookup_id = cert.certificate_number.value or cert.te_id.value
                if lookup_id:
                    self.log.emit(f"Looking up GOTS licence '{lookup_id}' on Global Standards ...")
                    try:
                        gots_result = GOTSDatabaseLookup().verify(lookup_id, entity_for_check)
                        icon = "✓" if gots_result.status == "VERIFIED" else "✗"
                        self.log.emit(f"GOTS {icon}: {gots_result.status} — {gots_result.detail}")
                    except Exception as exc:
                        self.log.emit(f"GOTS lookup error: {exc}")
                        gots_result = GOTSVerificationResult(
                            status="ERROR", gots_license=lookup_id, detail=str(exc))
                if gots_result and gots_result.status in ("NOT_FOUND", "ENTITY_MISMATCH"):
                    _gots_fail_map = {
                        "NOT_FOUND":       "EXTERNAL_VERIFICATION_FAILED",
                        "ENTITY_MISMATCH": "NO_SELLER_NAME_MATCH",
                    }
                    cert_fail = cert_fail or _gots_fail_map.get(gots_result.status)
                verification = gots_result.to_dict() if gots_result else {
                    "status": "MANUAL",
                    "detail": "No GOTS licence number extracted — verify manually.",
                    "manual_check_url": GOTS_DATABASE_URL}

            else:
                # TE pipeline: GRS / RCS / OCS / RWS — manual check only
                # No browser redirect; associate navigates to TE manually.
                te_url = profile.get("database_url") or TE_DATABASE_URL
                if cert.te_id.value:
                    self.log.emit(
                        f"[TE] Navigate to {te_url} and search for "
                        f"TE-ID '{cert.te_id.value}' manually.")
                else:
                    self.log.emit("[TE] No TE-ID extracted from PDF — check TE database manually.")
                verification = {
                    "status": "MANUAL",
                    "te_id": cert.te_id.value or "",
                    "detail": "TE verification is manual — navigate to the TE database and verify.",
                    "manual_check_url": te_url,
                }

            return {"pipeline": "textiles", "certificate": cert.to_dict(),
                    "checks": {"certificate_type": cert_type, "expiry": expiry,
                               "certification_body": cb, "entity_check": entity_check},
                    "verification": verification, "claim_audit": claim_audit,
                    "nova_cert_review": nova_cert_review}

        cert = extract_certificate(pdf_bytes, CONFIG["certifying_agents"])
        # Log any extraction warnings (e.g. wrong cert type) — OEKO-TEX path was
        # missing this; textiles path already does it at line ~4503.
        for w in cert.warnings:
            self.log.emit(f"[PDF] Warning: {w}")
        # If the cert doesn't look like OEKO-TEX at all, hard-fail immediately
        # rather than silently returning empty results.
        _ot_type_fail = next(
            (w for w in cert.warnings if "CERTIFICATE_TYPE_INCORRECT" in w), None)
        if _ot_type_fail:
            self.log.emit("  ✗ CERT FAIL → CERTIFICATE_TYPE_INCORRECT (wrong standard)")
            _bad_type_audit = {
                "claims": [],
                "overall": {"audit_result": "FAIL",
                             "fail_reason": "CERTIFICATE_TYPE_INCORRECT"},
                "counts": {"total": 0, "pass": 0, "fail": 0, "review": 0},
            }
            return {"pipeline": "oekotex", "certificate": cert.to_dict(),
                    "verification": None, "cross_check": None,
                    "scope_mismatch": None, "claim_audit": _bad_type_audit}
        verification = None
        if cert.license_number.value:
            self.log.emit(f"Verifying {cert.license_number.value} via OEKO-TEX API...")
            verification = self._oekotex.verify(cert.license_number.value).to_dict()
        # Cross-check: API valid_to vs PDF expiry date (flags tampered/stale cert)
        cross_check = None
        if verification and verification.get("valid_to") and cert.expiration_date.value:
            api_date = verification["valid_to"][:10]
            pdf_date = cert.expiration_date.value
            cross_check = {
                "match": api_date == pdf_date,
                "api_valid_to": api_date,
                "pdf_expiration": pdf_date,
            }

        api_scope = verification.get("scope_text") if verification else None

        # Flag when the PDF's scope differs from the database scope — stale upload
        scope_mismatch = None
        if api_scope and cert.scope_text:
            scope_mismatch = _normalize_scope(api_scope) != _normalize_scope(cert.scope_text)

        _ot_banned = CONFIG["certifications"].get(
            "oekotex_standard_100", {}).get("banned_materials", ["bamboo", "viscose", "rayon"])
        claim_audit = audit_claims(
            claims_blob, api_scope, CONFIG["material_synonyms"],
            CONFIG["product_type_keywords"], CONFIG.get("sum_tolerance", 2.0),
            CONFIG.get("scope_material_substitutions", {}),
            banned_materials=_ot_banned,
        ) if claims_blob.strip() else None
        # ONE Nova call for OEKO-TEX (no cert-level checks to report, just claims)
        _ot_nova = self._nova.review_audit(
            cert_data={},
            checks={},
            provided_names=provided_names,
            claim_audit=claim_audit,
            scope_text=api_scope,
            cert_fail=None,
            on_log=self.log.emit,
        ) if self._nova.enabled else {}
        if claim_audit and not api_scope:
            for c in claim_audit["claims"]:
                c["reasons"] = ["No API scope available - verify manually."]
        return {"pipeline": "oekotex", "certificate": cert.to_dict(),
                "verification": verification, "cross_check": cross_check,
                "scope_mismatch": scope_mismatch, "claim_audit": claim_audit}


# ==================================================================== window
class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("CPF Audit Assistant - WorkflowApp companion")
        self.resize(1150, 780)
        self.pdf_path: str | None = None
        self.claims_blob: str = ""
        self.last_result: dict | None = None
        self.entity_names: list = []
        self._pending_te_id: str = ""
        self._pending_te_entity: str = ""
        self._validity_combo: "QComboBox | None" = None
        # Session-level result cache: {full_case_id_key: result_dict}
        # Allows restoring previously audited parts within the same session.
        self._session_cache: dict[str, dict] = {}

        self.worker = BrowserWorker()
        self.worker.log.connect(self.append_log)
        self.worker.auth_state.connect(self.on_auth)
        self.worker.case_read.connect(self.on_case)
        self.worker.download_captured.connect(self.on_download)
        self.worker.audit_done.connect(self.on_audit)
        self.worker.fill_done.connect(self.on_fill_done)
        self.worker.dom_diag.connect(self.on_dom_diag)
        self.worker.te_lookup_done.connect(self.on_te_lookup)
        self.worker.te_fetched.connect(self.on_te_fetched)
        self.worker.failed.connect(lambda tb: self.append_log("ERROR:\n" + tb))
        self.worker.start()

        self._build_ui()
        self.toggle_on_top(True)   # apply the default "Keep on top" state

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        root = QWidget(); self.setCentralWidget(root)
        layout = QVBoxLayout(root)

        # -- workflow row
        row = QHBoxLayout()
        self.btn_connect = QPushButton("1. Connect && Login")
        self.btn_connect.clicked.connect(lambda: self._cmd("connect"))
        self.lbl_status = QLabel("Not connected"); self.lbl_status.setStyleSheet("color:#f47f7f")
        self.btn_read = QPushButton("2. Read Case"); self.btn_read.setEnabled(False)
        self.btn_read.setToolTip("Reads cert name + PT claims from the WorkflowApp case you have open in Chrome.")
        self.btn_read.clicked.connect(lambda: self._cmd("read_all"))
        self.btn_audit = QPushButton("3. Run Audit"); self.btn_audit.setEnabled(False)
        self.btn_audit.clicked.connect(self.run_audit)
        self.btn_fill = QPushButton("4. Fill WorkflowApp"); self.btn_fill.setEnabled(False)
        self.btn_fill.setToolTip("Writes the audit results into the workflow page. "
                                 "Never clicks Submit - review, then submit yourself.")
        self.btn_fill.clicked.connect(self.fill_workflow)
        for w in (self.btn_connect, self.lbl_status, self.btn_read, self.btn_audit, self.btn_fill):
            row.addWidget(w)
        row.addStretch()
        layout.addLayout(row)

        # -- utility row
        row2 = QHBoxLayout()

        # "Open Next Case" — optional helper; associate decides when to use it
        self.btn_open_case = QPushButton("Open Next Case")
        self.btn_open_case.setToolTip(
            "Optional: clicks the first assigned work item on the workflow task list.\n"
            "You can also open cases yourself by clicking in the Chrome window.")
        self.btn_open_case.setEnabled(False)
        self.btn_open_case.clicked.connect(self._open_next_case)

        self.btn_browse_pdf = QPushButton("📄 Browse PDF...")
        self.btn_browse_pdf.setToolTip(
            "Select the certificate PDF you downloaded from WorkflowApp.\n"
            "Download it manually from the Seller Documents link, then import here.")
        self.btn_browse_pdf.clicked.connect(self.browse_pdf)

        self.lbl_pdf_short = QLabel("no PDF loaded")
        self.lbl_pdf_short.setStyleSheet("color:#6a9fb5")

        self.chk_ontop = QCheckBox("Keep on top")
        self.chk_ontop.setToolTip("Pin this panel over the Chrome window "
                                  "for a single-workspace overlay.")
        self.chk_ontop.setChecked(True)   # on by default so tool stays visible over Chrome
        self.chk_ontop.toggled.connect(self.toggle_on_top)
        self.btn_diag = QPushButton("🔍 Diagnose DOM")
        self.btn_diag.setToolTip(
            "Dump all interactive elements from the workflow page to a log file.\n"
            "Use this to map field labels before Fill WorkflowApp will work.")
        self.btn_diag.setEnabled(False)
        self.btn_diag.clicked.connect(self.diagnose_dom)

        self.btn_restore = QPushButton("♻ Restore Cache")
        self.btn_restore.setToolTip(
            "Restore the last audit result from the session cache.\n"
            "Useful when re-opening the same case or navigating multi-part cases.\n"
            "The cached result from the most recent audit of this base case is loaded.")
        self.btn_restore.setEnabled(False)
        self.btn_restore.clicked.connect(self.restore_from_cache)

        self.btn_fetch_te = QPushButton("🔍 Fetch TE Data")
        self.btn_fetch_te.setToolTip(
            "Semi-manual TE verification.\n"
            "After Run Audit opens the TE tab: navigate to the company, click 'Get Details',\n"
            "then click this button. The tool reads the detail panel and stores the result.")
        self.btn_fetch_te.setEnabled(False)
        self.btn_fetch_te.clicked.connect(self.fetch_te_data)

        for w in (self.btn_open_case, self.btn_browse_pdf, self.lbl_pdf_short,
                  self.chk_ontop, self.btn_diag, self.btn_restore, self.btn_fetch_te):
            row2.addWidget(w)
        row2.addStretch()
        layout.addLayout(row2)

        # -- case panel
        case_box = QGroupBox("Case")
        grid = QGridLayout(case_box)
        self.lbl_cert_name = QLabel("-")
        self.combo_cert = QComboBox()
        for cid, prof in CONFIG["certifications"].items():
            self.combo_cert.addItem(prof.get("label", cid), cid)
        self.lbl_claims  = QLabel("0 PT claims")
        self.lbl_case_id = QLabel("-")
        self.lbl_pdf     = QLabel("no PDF captured yet")
        grid.addWidget(QLabel("Certification (WorkflowApp):"), 0, 0); grid.addWidget(self.lbl_cert_name, 0, 1)
        grid.addWidget(QLabel("Audit profile:"),           0, 2); grid.addWidget(self.combo_cert, 0, 3)
        grid.addWidget(QLabel("Case ID:"),                 1, 0); grid.addWidget(self.lbl_case_id, 1, 1)
        grid.addWidget(QLabel("PT claims:"),               1, 2); grid.addWidget(self.lbl_claims, 1, 3)
        grid.addWidget(QLabel("Certificate PDF:"),         2, 0); grid.addWidget(self.lbl_pdf, 2, 1, 1, 3)
        # Brand names (from Seller Data API — brandNames field)
        self.brand_input = QLineEdit()
        self.brand_input.setPlaceholderText(
            "Brand names — auto-filled from Seller Data; paste manually if empty (comma-separated)")
        self.brand_input.setToolTip(
            "From Seller Data API: brandNames field (e.g. mwellewm, Am Walayim).\n"
            "Used in entity name check + Tier 1 brand check.\n"
            "If auto-fetch failed: open the Seller Data link in WorkflowApp and paste brandNames here.")
        grid.addWidget(QLabel("Brand names:"),                  3, 0); grid.addWidget(self.brand_input, 3, 1, 1, 3)
        # Legal entity names (from Seller Data legalEntityNames + workflow-backend API, UUIDs filtered)
        self.entity_input = QLineEdit()
        self.entity_input.setPlaceholderText(
            "Legal entity names — auto-filled (UUIDs removed); paste manually if empty (comma-separated)")
        self.entity_input.setToolTip(
            "From Seller Data legalEntityNames + Legal Entity Names (workflow-backend) API.\n"
            "UUIDs are filtered automatically — only human-readable names are kept.\n"
            "If auto-fetch failed: open both links in WorkflowApp, copy the non-UUID names, paste here.")
        grid.addWidget(QLabel("Entity names:"),                 4, 0); grid.addWidget(self.entity_input, 4, 1, 1, 3)
        layout.addWidget(case_box)

        # -- extracted fields with copy buttons
        self.fields_box = QGroupBox("Certificate fields (copy into WorkflowApp)")
        self.fields_grid = QGridLayout(self.fields_box)
        layout.addWidget(self.fields_box)

        # -- results table
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["#", "Product type", "Verdict", "Why", "AI Review"])
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        layout.addWidget(self.table, stretch=2)

        # -- log
        self.log = QPlainTextEdit(); self.log.setReadOnly(True)
        self.log.setFont(QFont("Cascadia Code", 9))
        self.log.setMaximumHeight(160)
        layout.addWidget(self.log)

        self.append_log(
            "Ready. Click 'Connect & Login' - a dedicated Chrome opens on the "
            f"workflow task list (filter: Program name = {SETTINGS['program_name']}). "
            "Complete SSO manually if prompted.")

    # ------------------------------------------------------------- helpers
    def _open_next_case(self) -> None:
        """Reset all per-case state then open the next work item."""
        self._reset_case_state()
        self._cmd("open_case")

    def _reset_case_state(self) -> None:
        """Clear every per-case field so a new case starts completely fresh."""
        # ---- data ----
        self.pdf_path = None
        self.claims_blob = ""
        self.last_result = None
        self.entity_names = []
        self.brand_input.clear()
        self.entity_input.clear()
        # ---- labels ----
        self.lbl_cert_name.setText("-")
        self.lbl_case_id.setText("-")
        self.lbl_claims.setText("0 PT claims")
        self.lbl_pdf.setText("no PDF captured yet")
        # ---- buttons ----
        self.btn_audit.setEnabled(False)
        self.btn_fill.setEnabled(False)
        # ---- certificate fields widget ----
        while self.fields_grid.count():
            item = self.fields_grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        # ---- results table ----
        self.table.setRowCount(0)
        self.append_log("─" * 60)
        self.append_log("New case — state cleared.")

    def _cmd(self, command: str) -> None:
        if command == "read_case":
            # Clear stale data immediately so fields don't show values from a previous run
            self.brand_input.clear()
            self.entity_input.clear()
        self.worker.submit(command)

    def append_log(self, text: str) -> None:
        self.log.appendPlainText(text)
        write_log_file(text)

    # ------------------------------------------------------------- slots
    def on_auth(self, ok: bool) -> None:
        self.lbl_status.setText("Authenticated" if ok else "Not authenticated")
        self.lbl_status.setStyleSheet("color:#4ec994" if ok else "color:#f47f7f")
        for b in (self.btn_open_case, self.btn_read, self.btn_diag):
            b.setEnabled(ok)   # btn_open_case = optional helper; btn_read = step 2
        if not ok:
            self.append_log(
                f"SSO not completed within {SETTINGS.get('auth_timeout_seconds', 180)}s - "
                "finish it in the Chrome window, then click 'Connect & Login' again "
                "(the session is picked up instantly once you're logged in).")

    def on_case(self, case: dict) -> None:
        self.lbl_cert_name.setText(case.get("certification_name") or "(not found)")
        self.lbl_case_id.setText(case.get("case_id") or "-")
        claims = case.get("claims", [])
        self.claims_blob = "\n".join(claims)
        src = case.get("_source", "dom").upper()
        self.lbl_claims.setText(f"{len(claims)} PT claims ({src})")
        # Tier 1 / White Glove check against the brand in "Items per brand"
        # (value looks like: "LILLUSORY": 2206)
        brand_blob = case.get("items_per_brand") or ""
        names = [m.group(1) or m.group(2)
                 for m in re.finditer(r'"([^"]+)"|([A-Za-z][A-Za-z &\'-]{2,})', brand_blob)]
        tier1 = check_tier1(names, CONFIG.get("tier1_brands", {}))
        if tier1["is_tier1"]:
            self.append_log(f"*** TIER 1 BRAND ({', '.join(tier1['matched'])}) - "
                            "complete the audit, raise a SIM to the SME, and "
                            "submit ONLY after confirmation. ***")
        # auto-select the audit profile from the WorkflowApp certification name
        cert_name = (case.get("certification_name") or "").upper().replace("_", " ")
        for key, profile_id in SETTINGS.get("certification_mapping", {}).items():
            if key.upper() in cert_name:
                idx = self.combo_cert.findData(profile_id)
                if idx >= 0:
                    self.combo_cert.setCurrentIndex(idx)
                break
        # Populate brand_input + entity_input separately from fetched data
        brand_names  = case.get("brand_names", [])
        all_entity   = case.get("all_entity_names", [])
        entity_names = [n for n in all_entity if n not in brand_names]
        self.entity_names = all_entity  # keep for compat
        if brand_names:
            self.brand_input.setText(", ".join(brand_names))
            self.append_log(f"Brand names: {brand_names}")
        else:
            self.brand_input.clear()
            self.append_log("Brand names: none fetched — paste from Seller Data brandNames if needed.")
        if entity_names:
            self.entity_input.setText(", ".join(entity_names))
            self.append_log(f"Entity names: {entity_names[:4]}")
        else:
            self.entity_input.clear()
            self.append_log("Entity names: none fetched — paste from legalEntityNames / workflow-backend link if needed.")
        self._maybe_enable_audit()

        # ── Session cache check ──────────────────────────────────────────────
        _cid  = (case.get("case_id") or "").strip()
        _base = _cid.split("#")[0].strip() if _cid else ""
        if _cid and _cid in self._session_cache:
            # Same part seen before — auto-restore so Fill WorkflowApp works immediately
            self.last_result = self._session_cache[_cid]
            self.btn_fill.setEnabled(True)
            self.btn_restore.setEnabled(True)
            _ov   = (self.last_result.get("claim_audit") or {}).get("overall") or {}
            _part = next((s for s in _cid.split("#") if s.startswith("part")), _cid[:20])
            self.append_log(
                f"[Cache ♻] Restored audit result for {_part} "
                f"(verdict: {_ov.get('audit_result', '?')}) — "
                "click 'Fill WorkflowApp' to use it, or 'Run Audit' to re-process.")
        elif _base:
            # Different part but same base case — log awareness, enable Restore button
            _prior = [k for k in self._session_cache if k.split("#")[0].strip() == _base]
            if _prior:
                _info = []
                for _pk in _prior[-4:]:
                    _segs = _pk.split("#")
                    _pt   = next((s for s in _segs if s.startswith("part")), "?")
                    _ov2  = (self._session_cache[_pk].get("claim_audit") or {}).get("overall") or {}
                    _info.append(f"{_pt}={_ov2.get('audit_result', '?')}")
                self.append_log(
                    f"[Cache ♻] Case '{_base}' audited this session: "
                    f"{', '.join(_info)}. "
                    "Run Audit to process this part (same cert will be re-used).")
                self.btn_restore.setEnabled(True)

    def on_download(self, path: str) -> None:
        # Validate the file is an actual PDF before accepting it
        try:
            with open(path, "rb") as _f:
                _hdr = _f.read(5)
            if not _hdr.startswith(b"%PDF"):
                self.append_log(
                    f"WARNING: '{Path(path).name}' is not a valid PDF "
                    f"(header: {_hdr!r}). "
                    "Download the certificate manually from the Seller Documents "
                    "link in WorkflowApp, then use 'Browse PDF...' to import it.")
                return
        except OSError as _e:
            self.append_log(f"WARNING: could not read downloaded file: {_e}")
            return
        self.pdf_path = path
        self.lbl_pdf.setText(Path(path).name)
        if hasattr(self, "lbl_pdf_short"):
            self.lbl_pdf_short.setText(Path(path).name)
        self._maybe_enable_audit()

    def browse_pdf(self) -> None:
        """Manual fallback: pick a certificate PDF from disk. It's copied
        into the work folder so the case artifacts stay together."""
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose the certificate PDF",
            SETTINGS["download_dir"], "PDF files (*.pdf);;All files (*.*)")
        if not path:
            return
        src = Path(path)
        work = Path(SETTINGS["download_dir"])
        if src.parent != work:
            work.mkdir(parents=True, exist_ok=True)
            import shutil as _sh
            import time as _t
            target = work / f"{int(_t.time())}_{src.name}"
            _sh.copy2(src, target)
            src = target
            self.append_log(f"Copied into the work folder: {src.name}")
        self.on_download(str(src))

    def _maybe_enable_audit(self) -> None:
        self.btn_audit.setEnabled(bool(self.pdf_path))

    def run_audit(self) -> None:
        if not self.pdf_path:
            self.append_log("No certificate PDF captured yet.")
            return
        # Read from both fields — combine brand names + entity names for the entity check
        def _parse_field(text):
            parts = []
            for chunk in text.strip().splitlines():
                parts.extend(chunk.split(","))
            return [n.strip() for n in parts if n.strip()]
        brand_names  = _parse_field(self.brand_input.text())
        # entity_input may contain raw JSON blob pasted from WorkflowApp — use the robust parser
        _entity_raw  = self.entity_input.text().strip()
        entity_names = BrowserWorker._parse_entity_names(_entity_raw)
        # Update UI to show clean names if user pasted raw JSON
        if _entity_raw and entity_names:
            _clean_display = ", ".join(entity_names)
            if _clean_display != _entity_raw:
                self.entity_input.setText(_clean_display)
        all_names = list(dict.fromkeys(brand_names + entity_names))  # dedup, preserve order
        if not all_names:
            self.append_log(
                "WARNING: Brand names and Entity names are both empty. "
                "Entity check will be skipped — fill in at least one field before running.")
        else:
            self.append_log(f"Entity check pool: {all_names[:6]}{chr(32)+chr(46)*3 if len(all_names)>6 else chr(32)}")
        n = len([c for c in self.claims_blob.splitlines() if c.strip()])
        self.append_log(f"Running audit — {n} PT claims, {len(all_names)} name(s) for entity check...")
        self.worker.submit("audit", {
            "pdf_path": self.pdf_path,
            "claims": self.claims_blob,
            "certification": self.combo_cert.currentData(),
            "entity_names": chr(10).join(all_names),
        })

    def fill_workflow(self) -> None:
        if not self.last_result:
            self.append_log("Run an audit first.")
            return
        self.btn_fill.setEnabled(False)
        self.append_log("Filling the workflow form (Submit is left to you)...")
        self.worker.submit("fill", {"result": self.last_result})

    def fetch_te_data(self) -> None:
        """Semi-manual TE fetch: read the currently displayed TE detail page."""
        if not self._pending_te_id:
            self.append_log("[TE] No pending TE-ID — run audit on a TE certificate case first.")
            return
        self.btn_fetch_te.setEnabled(False)
        self.append_log(f"[TE] Reading detail page for '{self._pending_te_id}' ...")
        self.worker.submit("fetch_te", {
            "te_id":       self._pending_te_id,
            "entity_name": self._pending_te_entity,
        })

    def on_te_fetched(self, result: dict) -> None:
        """Handle TE data fetched from the open browser tab."""
        status = result.get("status", "UNKNOWN")
        detail = result.get("detail", "")
        icon   = "✓" if status == "VERIFIED" else ("⚠" if status in ("PR0035_MISSING", "ENTITY_MISMATCH") else "✗")
        self.append_log(f"[TE] {icon} {status} — {detail}")

        # Merge TE verification into the current audit result
        if self.last_result is not None:
            self.last_result["verification"] = result
            # Cache updated result
            _key = (self.lbl_case_id.text() or "").strip()
            if _key and _key != "-":
                self._session_cache[_key] = self.last_result

        if status == "ERROR":
            # Let associate retry fetch after fixing the page state
            self.btn_fetch_te.setEnabled(True)
            self.append_log("[TE] Fetch failed — make sure the detail panel is open, then retry.")
            return

        # Warn if TE reveals a cert-level issue
        if status == "PR0035_MISSING":
            self.append_log(
                "[TE] ⚠ PR0035 not found in Facility Data — cert not at brand level. "
                "Set Audit Result → FAIL / Fail Reason → CERTIFICATE_TYPE_INCORRECT manually.")
        elif status == "ENTITY_MISMATCH":
            self.append_log(
                f"[TE] ⚠ Entity mismatch: cert org '{result.get('org_name','')}' "
                "vs expected names. Set Audit Result → FAIL / Fail Reason → NO_SELLER_NAME_MATCH manually.")
        elif status == "NOT_FOUND":
            self.append_log(
                "[TE] ⚠ TE-ID not found — cert cannot be verified. "
                "Set Audit Result → FAIL / Fail Reason → EXTERNAL_VERIFICATION_FAILED manually.")
        else:
            self.append_log("[TE] Verification complete — click 'Fill WorkflowApp' to proceed.")

        self.btn_fill.setEnabled(True)
        self._pending_te_id = ""

    def diagnose_dom(self) -> None:
        """Dump all interactive elements from the workflow page to a log file.
        Share the output so fill JS selectors can be calibrated."""
        import json as _j
        self.append_log("Running DOM diagnostic — dumping all interactive elements...")
        self.worker.submit("diagnose_dom")

    def restore_from_cache(self) -> None:
        """Load the most recently cached audit result for the current base case.

        For multi-part cases (Part1/Part2/Part3) with the same base case ID,
        this picks the most recently audited part so the associate can use
        Fill WorkflowApp without re-running the audit.
        """
        _cid  = (self.lbl_case_id.text() or "").strip()
        _base = _cid.split("#")[0].strip() if _cid else ""

        # Priority: exact part match → latest prior part of same base case
        if _cid in self._session_cache:
            result = self._session_cache[_cid]
            label  = _cid.split("#")[2] if _cid.count("#") >= 2 else _cid[:30]
        elif _base:
            _prior = [k for k in self._session_cache if k.split("#")[0].strip() == _base]
            if not _prior:
                self.append_log("[Cache] Nothing cached for this case yet.")
                return
            _pk    = _prior[-1]   # most recently cached part
            result = self._session_cache[_pk]
            label  = _pk.split("#")[2] if _pk.count("#") >= 2 else _pk[:30]
        else:
            self.append_log("[Cache] No case loaded — read a case first.")
            return

        self.last_result = result
        self.btn_fill.setEnabled(True)
        _ov   = (result.get("claim_audit") or {}).get("overall") or {}
        _verd = _ov.get("audit_result", "?")
        _nc   = len((result.get("claim_audit") or {}).get("claims", []))
        self.append_log(
            f"[Cache ♻] Restored: {label} — "
            f"verdict {_verd}, {_nc} claim(s). "
            "Click 'Fill WorkflowApp' to fill the form.")

    def on_dom_diag(self, path: str) -> None:
        self.append_log(f"DOM diagnostic saved: {path}")
        self.append_log("Share dom_diagnostic.json so fill selectors can be calibrated.")


    def on_te_lookup(self, result: dict) -> None:
        status = result.get("status", "UNKNOWN")
        detail = result.get("detail", "")
        icon   = "✓" if status == "VERIFIED" else "✗"
        self.append_log(f"TE lookup {icon}: {status} — {detail}")
        if self.last_result:
            self.last_result.setdefault("verification", {}).update(result)

    def on_fill_done(self, summary: dict) -> None:
        self.btn_fill.setEnabled(True)
        self.append_log(
            f"Fill done: {summary.get('filled', 0)} fields set, "
            f"{summary.get('failed', 0)} need manual entry. "
            "Review the page, then click Submit in WorkflowApp.")

    def _on_validity_override(self, value: str) -> None:
        """Store the manual validity override in last_result for fill + display."""
        if self.last_result is not None:
            self.last_result["validity_override"] = value
            if value != "Auto-detect":
                self.append_log(f"[Override] Cert validity manually set to: {value}")

    def toggle_on_top(self, checked: bool) -> None:
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, checked)
        self.show()

    def on_audit(self, result: dict) -> None:
        self.last_result = result
        # Cache by the current full compound case ID so we can restore later
        _key = (self.lbl_case_id.text() or "").strip()
        if _key and _key != "-":
            self._session_cache[_key] = result
            self.btn_restore.setEnabled(True)
        # TE is manual — always enable Fill; show URL in log if present
        _verif = result.get("verification") or {}
        _te_manual_url = _verif.get("manual_check_url", "")
        if _verif.get("status") == "MANUAL" and _te_manual_url:
            self.append_log(f"[TE] Manual check — navigate to: {_te_manual_url}")
        self.btn_fetch_te.setEnabled(False)
        self.btn_fill.setEnabled(True)
        # certificate fields with copy buttons
        while self.fields_grid.count():
            item = self.fields_grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        cert = result.get("certificate", {})
        row = 0
        for name, key in [("License number", "license_number"),
                          ("TE-ID", "te_id"),
                          ("Expiration date", "expiration_date"),
                          ("Certifying agent", "certifying_agent"),
                          ("Certification body", "certification_body"),
                          ("Entity name", "entity_name")]:
            field = cert.get(key)
            if not field:
                continue
            value = field.get("value") if isinstance(field, dict) else None
            self.fields_grid.addWidget(QLabel(name + ":"), row, 0)
            self.fields_grid.addWidget(QLabel(value or "(not found)"), row, 1)
            if value:
                btn = QPushButton("copy")
                btn.setFixedWidth(60)
                btn.clicked.connect(lambda _=False, v=value: QApplication.clipboard().setText(v))
                self.fields_grid.addWidget(btn, row, 2)
            row += 1
        verification = result.get("verification") or {}
        if verification.get("valid_to"):
            self.fields_grid.addWidget(QLabel("valid_to (API):"), row, 0)
            self.fields_grid.addWidget(QLabel(verification["valid_to"]), row, 1)
            btn = QPushButton("copy"); btn.setFixedWidth(60)
            btn.clicked.connect(lambda _=False, v=verification["valid_to"]:
                                QApplication.clipboard().setText(v))
            self.fields_grid.addWidget(btn, row, 2)
            row += 1
            self.append_log(f"OEKO-TEX API: status={verification.get('cert_status')} "
                            f"valid_to={verification.get('valid_to')}")

        # Cross-check: date match between API and PDF
        cross_check = result.get("cross_check")
        if cross_check:
            if not cross_check["match"]:
                warn = QLabel(
                    f"⚠ Date mismatch: API={cross_check['api_valid_to']} "
                    f"PDF={cross_check['pdf_expiration']}"
                )
                warn.setStyleSheet("color:#f47f7f; font-weight:bold")
                warn.setWordWrap(True)
                self.fields_grid.addWidget(warn, row, 0, 1, 3); row += 1
                self.append_log(f"[WARN] API/PDF date mismatch: {cross_check}")
            else:
                ok = QLabel(f"✓ API/PDF dates match ({cross_check['api_valid_to']})")
                ok.setStyleSheet("color:#4ec994")
                self.fields_grid.addWidget(ok, row, 0, 1, 3); row += 1

        # Scope mismatch: PDF scope differs from API scope (stale certificate)
        scope_mismatch = result.get("scope_mismatch")
        if scope_mismatch is True:
            warn2 = QLabel("⚠ Scope mismatch: PDF scope ≠ API scope (seller may have uploaded an outdated certificate)")
            warn2.setStyleSheet("color:#f47f7f; font-weight:bold")
            warn2.setWordWrap(True)
            self.fields_grid.addWidget(warn2, row, 0, 1, 3); row += 1
            self.append_log("[WARN] OEKO-TEX PDF scope differs from API database scope.")

        # TE verification result (textiles pipeline)
        if result.get("pipeline") == "textiles" and (result.get("verification") or {}).get("te_id"):
            te_ver    = result.get("verification") or {}
            te_status = te_ver.get("status", "")
            te_color  = ("#4ec994" if te_status == "VERIFIED"
                         else "#f47f7f" if te_status in ("NOT_FOUND", "PR0035_MISSING", "ENTITY_MISMATCH")
                         else "#e5c07b")
            te_id_val = te_ver.get("te_id", "")
            self.fields_grid.addWidget(QLabel("TE-ID:"), row, 0)
            self.fields_grid.addWidget(QLabel(te_id_val or "(not extracted)"), row, 1)
            if te_id_val:
                btn = QPushButton("copy"); btn.setFixedWidth(60)
                btn.clicked.connect(lambda _=False, v=te_id_val: QApplication.clipboard().setText(v))
                self.fields_grid.addWidget(btn, row, 2)
            row += 1
            lbl_s = QLabel(f"TE status: {te_status}")
            lbl_s.setStyleSheet(f"color:{te_color}; font-weight:bold")
            self.fields_grid.addWidget(lbl_s, row, 0, 1, 3); row += 1
            if te_ver.get("org_name"):
                self.fields_grid.addWidget(QLabel("TE org:"), row, 0)
                self.fields_grid.addWidget(QLabel(te_ver["org_name"]), row, 1); row += 1
            pr_ok = te_ver.get("has_pr0035", False)
            pr_lbl = QLabel("PR0035: " + ("✓ present" if pr_ok else "✗ MISSING"))
            pr_lbl.setStyleSheet("color:#037f0c" if pr_ok else "color:#f47f7f; font-weight:bold")
            self.fields_grid.addWidget(pr_lbl, row, 0, 1, 3); row += 1
            detail = te_ver.get("detail", "")
            if detail:
                d_lbl = QLabel(detail[:220]); d_lbl.setWordWrap(True)
                self.fields_grid.addWidget(d_lbl, row, 0, 1, 3); row += 1
            self.append_log(f"TE verification: {te_status} — {detail}")

        # GOTS verification result (textiles pipeline, GOTS standard)
        if (result.get("pipeline") == "textiles" and
                (cert.get("standard") or {}).get("value", "").upper() == "GOTS"):
            gots_ver    = result.get("verification") or {}
            gots_status = gots_ver.get("status", "MANUAL")
            gots_color  = ("#4ec994" if gots_status == "VERIFIED"
                           else "#f47f7f" if gots_status in ("NOT_FOUND", "ENTITY_MISMATCH")
                           else "#e5c07b")
            lic_val = gots_ver.get("gots_license", "")
            self.fields_grid.addWidget(QLabel("GOTS Licence:"), row, 0)
            self.fields_grid.addWidget(QLabel(lic_val or "(not extracted)"), row, 1)
            if lic_val:
                btn = QPushButton("copy"); btn.setFixedWidth(60)
                btn.clicked.connect(lambda _=False, v=lic_val: QApplication.clipboard().setText(v))
                self.fields_grid.addWidget(btn, row, 2)
            row += 1
            lbl_s = QLabel(f"GOTS status: {gots_status}")
            lbl_s.setStyleSheet(f"color:{gots_color}; font-weight:bold")
            self.fields_grid.addWidget(lbl_s, row, 0, 1, 3); row += 1
            if gots_ver.get("org_name"):
                self.fields_grid.addWidget(QLabel("GOTS org:"), row, 0)
                self.fields_grid.addWidget(QLabel(gots_ver["org_name"]), row, 1); row += 1
            if gots_ver.get("certificate_valid_until"):
                self.fields_grid.addWidget(QLabel("Valid until (DB):"), row, 0)
                self.fields_grid.addWidget(QLabel(gots_ver["certificate_valid_until"]), row, 1); row += 1
            if gots_ver.get("certification_body"):
                self.fields_grid.addWidget(QLabel("GOTS CB (DB):"), row, 0)
                self.fields_grid.addWidget(QLabel(gots_ver["certification_body"]), row, 1); row += 1
            gots_detail = gots_ver.get("detail", "")
            if gots_detail:
                d_lbl = QLabel(gots_detail[:220]); d_lbl.setWordWrap(True)
                self.fields_grid.addWidget(d_lbl, row, 0, 1, 3); row += 1
            self.append_log(f"GOTS verification: {gots_status} — {gots_detail}")

        # Nova cert-level AI review (textiles pipeline only)
        nova_cert = result.get("nova_cert_review") or {}
        if nova_cert and result.get("pipeline") == "textiles":
            sep_lbl = QLabel("── Nova AI cert review ──")
            sep_lbl.setStyleSheet("color:#666; font-size:10px")
            self.fields_grid.addWidget(sep_lbl, row, 0, 1, 3); row += 1
            nv  = nova_cert.get("cert_verdict", "REVIEW")
            ne  = nova_cert.get("entity_match",  "REVIEW")
            nc  = ("#4ec994" if nv == "VALID"   else "#f47f7f" if nv == "INVALID"   else "#e5c07b")
            nec = ("#4ec994" if ne == "PASS"     else "#f47f7f" if ne == "FAIL"      else "#e5c07b")
            nv_lbl = QLabel(f"Cert: {nv}")
            nv_lbl.setStyleSheet(f"color:{nc}; font-weight:bold")
            ne_lbl = QLabel(f"Entity: {ne}")
            ne_lbl.setStyleSheet(f"color:{nec}; font-weight:bold")
            self.fields_grid.addWidget(nv_lbl, row, 0)
            self.fields_grid.addWidget(ne_lbl, row, 1); row += 1
            if nova_cert.get("reasoning"):
                r_lbl = QLabel(nova_cert["reasoning"][:260])
                r_lbl.setWordWrap(True)
                r_lbl.setStyleSheet("color:#aaa; font-size:10px")
                self.fields_grid.addWidget(r_lbl, row, 0, 1, 3); row += 1

        # Validity override — manual confirmation after TE/GOTS check
        # (textiles only; for OEKO-TEX the API already gives a hard verdict)
        if result.get("pipeline") == "textiles":
            sep2 = QLabel("── Validity override ──")
            sep2.setStyleSheet("color:#666; font-size:10px")
            self.fields_grid.addWidget(sep2, row, 0, 1, 3); row += 1
            self._validity_combo = QComboBox()
            self._validity_combo.addItems(
                ["Auto-detect", "✓ Override: VALID", "✗ Override: INVALID"])
            self._validity_combo.setToolTip(
                "Set after confirming TE / GOTS verification manually. "
                "'Auto-detect' uses the structural check result.")
            # Restore from last_result if already set
            _cur_override = (self.last_result or {}).get("validity_override", "Auto-detect")
            idx = self._validity_combo.findText(_cur_override)
            if idx >= 0:
                self._validity_combo.setCurrentIndex(idx)
            self._validity_combo.currentTextChanged.connect(self._on_validity_override)
            self.fields_grid.addWidget(QLabel("Manual override:"), row, 0)
            self.fields_grid.addWidget(self._validity_combo, row, 1, 1, 2); row += 1

        # claims table
        claim_audit = result.get("claim_audit") or {}
        claims = claim_audit.get("claims", [])
        self.table.setRowCount(len(claims))
        for i, c in enumerate(claims):
            verdict = c["verdict"]
            self.table.setItem(i, 0, QTableWidgetItem(str(c["index"])))
            self.table.setItem(i, 1, QTableWidgetItem(c["product_type"]))
            v_item = QTableWidgetItem(verdict)
            color = ("#4ec994" if verdict == "PASS"
                     else "#e5c07b" if verdict == "SECONDARY_AUDIT" else "#f47f7f")
            v_item.setForeground(QColor(color))
            self.table.setItem(i, 2, v_item)
            self.table.setItem(i, 3, QTableWidgetItem("; ".join(c.get("reasons", []))))
            nr = c.get("nova_review") or {}
            if nr:
                nv = nr.get("verdict", "")
                nr_text = f"{nv}: {nr.get('reasoning', '')}".strip(": ")
                nr_item = QTableWidgetItem(nr_text)
                nr_color = ("#4ec994" if nv == "PASS"
                            else "#e5c07b" if nv == "SECONDARY_AUDIT"
                            else "#f47f7f")
                nr_item.setForeground(QColor(nr_color))
                self.table.setItem(i, 4, nr_item)
            else:
                self.table.setItem(i, 4, QTableWidgetItem(""))
        overall = claim_audit.get("overall", {})
        if overall:
            self.append_log(f"AUDIT RESULT: {overall.get('audit_result')}"
                            + (f" ({overall['fail_reason']})" if overall.get("fail_reason") else ""))
        self.append_log(json.dumps(claim_audit.get("counts", {})))

    # ------------------------------------------------------------- shutdown
    def closeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self.worker.submit("quit")
        self.worker.wait(5000)
        event.accept()


def selftest() -> int:
    """Headless verification used to validate the frozen exe:
    GUI construction offscreen + Playwright driver present + config loaded."""
    import os
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication(sys.argv)
    win = MainWindow()
    assert win.combo_cert.count() >= 3, "certification profiles missing"
    win.worker.submit("quit")
    win.worker.wait(5000)
    print("GUI construction: OK")

    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    pw.stop()
    print("Playwright driver: OK")
    print("SELFTEST PASSED")
    return 0


def main() -> None:
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    app = QApplication(sys.argv)
    app.setStyleSheet(DARK_QSS)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
