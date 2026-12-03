"""Runtime validation for evidence, citations, and future clinical ingestion."""

from dataclasses import dataclass
from datetime import date, timedelta
import re
from typing import Iterable, Literal

from backend.answers import AnswerClaim, StructuredAnswer
from backend.knowledge.models import (
    Citation,
    DocumentMetadata,
    EvidenceBundle,
    EvidencePassage,
)
from backend.knowledge.registry import DocumentRegistry, RegistryError
from backend.knowledge.source_registry import SourceRegistry, SourceRegistryError


class EvidenceValidationError(ValueError):
    """Raised when an evidence bundle cannot support provider inference."""


class AnswerValidationError(ValueError):
    """Raised when generated answer structure or claim support is unsafe."""


class CitationValidationError(AnswerValidationError):
    """Raised when a citation is not present in the retrieved evidence."""


class IngestionPolicyError(ValueError):
    """Raised when a document does not satisfy its declared ingestion mode."""


IngestionMode = Literal["test_synthetic", "clinical"]


@dataclass(frozen=True)
class IngestionPolicy:
    """Explicit boundary between backward-compatible fixtures and future clinical data."""

    mode: IngestionMode = "clinical"

    def validate_document(
        self,
        metadata: DocumentMetadata,
        *,
        source_registry: SourceRegistry | None,
    ) -> None:
        if (self.mode == "clinical" or metadata.clinical_content) and not metadata.source_id:
            raise IngestionPolicyError(
                "Clinical ingestion requires a valid source_id for every document"
            )
        if metadata.source_id is None:
            return
        if source_registry is None:
            raise IngestionPolicyError(
                "Source-linked ingestion requires a configured source registry"
            )
        try:
            source_registry.assert_indexing_allowed(metadata.source_id)
        except SourceRegistryError as exc:
            raise IngestionPolicyError(
                "The document source is not approved for internal indexing"
            ) from exc


class EvidenceValidator:
    """Validate evidence immediately before a provider can use it."""

    def __init__(
        self,
        *,
        registry: DocumentRegistry | None = None,
        max_verification_age_days: int = 365,
        as_of: date | None = None,
        clinical_mode: bool = False,
    ) -> None:
        if max_verification_age_days < 1:
            raise ValueError("max_verification_age_days must be positive")
        self.registry = registry
        self.max_verification_age_days = max_verification_age_days
        self.as_of = as_of or date.today()
        self.clinical_mode = clinical_mode

    def validate(self, evidence: EvidenceBundle) -> EvidenceBundle:
        if not isinstance(evidence, EvidenceBundle):
            raise EvidenceValidationError("A valid EvidenceBundle is required")
        if evidence.status != "sufficient" or not evidence.passages:
            raise EvidenceValidationError("Evidence must be sufficient and non-empty")
        if _has_conflicting_evidence(evidence):
            raise EvidenceValidationError("Evidence contains conflicting passages")
        if (
            evidence.required_capability == "regulatory_product_status"
            and not evidence.required_jurisdiction
        ):
            raise EvidenceValidationError(
                "Regulatory evidence requires an established jurisdiction"
            )
        cutoff = self.as_of - timedelta(days=self.max_verification_age_days)
        for passage in evidence.passages:
            chunk = passage.chunk
            if not chunk.document_id.strip() or not chunk.document_title.strip():
                raise EvidenceValidationError("Evidence is missing document provenance")
            if not chunk.publisher.strip() or not chunk.version.strip():
                raise EvidenceValidationError("Evidence is missing publisher or version provenance")
            if chunk.page_number < 1 or not chunk.section_heading.strip():
                raise EvidenceValidationError("Evidence has invalid page or section provenance")
            if not _valid_location(chunk.source_location):
                raise EvidenceValidationError("Evidence is missing a valid source location")
            if not chunk.content_hash.strip() or not chunk.text.strip():
                raise EvidenceValidationError("Evidence is missing content provenance")
            if chunk.last_verification_date is None:
                raise EvidenceValidationError("Evidence has no verification date")
            if chunk.last_verification_date < cutoff:
                raise EvidenceValidationError("Evidence is stale")
            self._validate_citation_matches_chunk(chunk)
            required_capability = evidence.required_capability
            if required_capability is not None:
                if chunk.source_id is None or chunk.source_capability != required_capability:
                    raise EvidenceValidationError(
                        "Evidence does not declare the required source capability"
                    )
                if self.registry is None or self.registry.source_registry is None:
                    raise EvidenceValidationError(
                        "Capability-scoped evidence requires source governance"
                    )
                try:
                    if not self.registry.source_registry.supports_capability(
                        chunk.source_id,
                        required_capability,
                        as_of=self.as_of,
                        jurisdiction=evidence.required_jurisdiction,
                    ):
                        raise EvidenceValidationError(
                            "Evidence source is not approved for the required capability"
                        )
                except SourceRegistryError as exc:
                    raise EvidenceValidationError(
                        "Evidence capability source is not registered"
                    ) from exc
            if evidence.required_jurisdiction:
                if (
                    chunk.source_id is None
                    or chunk.source_capability is None
                    or self.registry is None
                    or self.registry.source_registry is None
                ):
                    raise EvidenceValidationError(
                        "Jurisdiction-scoped evidence requires source governance"
                    )
                try:
                    if not self.registry.source_registry.supports_capability(
                        chunk.source_id,
                        chunk.source_capability,
                        as_of=self.as_of,
                        jurisdiction=evidence.required_jurisdiction,
                    ):
                        raise EvidenceValidationError(
                            "Evidence source is not authoritative for the required jurisdiction"
                        )
                except SourceRegistryError as exc:
                    raise EvidenceValidationError(
                        "Evidence jurisdiction source is not registered"
                    ) from exc
                if (
                    chunk.release_provenance is not None
                    and chunk.release_provenance.jurisdiction.strip().casefold()
                    != evidence.required_jurisdiction.strip().casefold()
                ):
                    raise EvidenceValidationError(
                        "Release provenance does not match the required jurisdiction"
                    )
            if chunk.source_id is None:
                if self.clinical_mode:
                    raise EvidenceValidationError(
                        "Clinical evidence requires a source_id"
                    )
            else:
                if self.registry is None or self.registry.source_registry is None:
                    raise EvidenceValidationError(
                        "Source-linked evidence requires source governance"
                    )
                try:
                    if not self.registry.source_registry.can_index(chunk.source_id, as_of=self.as_of):
                        raise EvidenceValidationError(
                            "Evidence source is not approved for internal indexing"
                        )
                except SourceRegistryError as exc:
                    raise EvidenceValidationError(
                        "Evidence source governance is not registered"
                    ) from exc
                if chunk.release_provenance is not None:
                    try:
                        metadata = self.registry.get(chunk.document_id, chunk.version)
                    except RegistryError as exc:
                        raise EvidenceValidationError(
                            "Release-scoped evidence document is not registered"
                        ) from exc
                    if (
                        metadata.release_provenance != chunk.release_provenance
                        or metadata.source_capability != chunk.source_capability
                        or metadata.source_id != chunk.source_id
                        or metadata.scope_approval is None
                        or chunk.source_file_id is None
                        or not chunk.source_field_ids
                        or not metadata.scope_approval.allows(
                            file_id=chunk.source_file_id,
                            field_ids=chunk.source_field_ids,
                            capability=chunk.source_capability,
                        )
                    ):
                        raise EvidenceValidationError(
                            "Release-scoped evidence is outside its registered approval"
                        )
        return evidence

    @staticmethod
    def _validate_citation_matches_chunk(chunk) -> None:
        citation = chunk.citation
        if citation.publisher != chunk.publisher or citation.title != chunk.document_title:
            raise EvidenceValidationError("Citation does not match document provenance")
        if citation.version != chunk.version:
            raise EvidenceValidationError("Citation version does not match evidence")
        if citation.page_number != chunk.page_number:
            raise EvidenceValidationError("Citation page does not match evidence")
        if citation.section_heading != chunk.section_heading:
            raise EvidenceValidationError("Citation section does not match evidence")
        expected_location = chunk.source_reference or chunk.source_location
        if citation.source_location != expected_location:
            raise EvidenceValidationError("Citation source location does not match evidence")
        if citation.document_id not in (None, chunk.document_id):
            raise EvidenceValidationError("Citation document ID does not match evidence")
        if citation.source_id != chunk.source_id:
            raise EvidenceValidationError("Citation source ID does not match evidence")
        if citation.source_capability != chunk.source_capability:
            raise EvidenceValidationError("Citation capability does not match evidence")
        if citation.source_file_id != chunk.source_file_id:
            raise EvidenceValidationError("Citation file provenance does not match evidence")
        if citation.source_field_ids != chunk.source_field_ids:
            raise EvidenceValidationError("Citation field provenance does not match evidence")
        if citation.release_provenance != chunk.release_provenance:
            raise EvidenceValidationError("Citation release provenance does not match evidence")


class CitationValidator:
    """Validate structured citations against the exact retrieved evidence bundle."""

    def validate(
        self,
        citations: Iterable[Citation],
        evidence: EvidenceBundle,
        *,
        evidence_validator: EvidenceValidator | None = None,
        passage_ids: Iterable[str] | None = None,
    ) -> tuple[Citation, ...]:
        (evidence_validator or EvidenceValidator()).validate(evidence)
        validated: list[Citation] = []
        allowed_ids = set(passage_ids) if passage_ids is not None else None
        if allowed_ids is not None and not allowed_ids:
            raise CitationValidationError("Citation references no supporting passages")
        available = tuple(
            passage
            for passage in evidence.passages
            if allowed_ids is None or passage.chunk.chunk_id in allowed_ids
        )
        if allowed_ids is not None and len(available) != len(allowed_ids):
            raise CitationValidationError("Citation references an unknown passage")
        for citation in citations:
            self._validate_shape(citation)
            if not any(self._matches(citation, passage) for passage in available):
                raise CitationValidationError(
                    "Citation does not correspond to retrieved evidence"
                )
            validated.append(citation)
        return tuple(validated)

    @staticmethod
    def _validate_shape(citation: Citation) -> None:
        if not citation.publisher.strip() or not citation.title.strip():
            raise CitationValidationError("Citation is missing publisher or title")
        if citation.version is not None and not citation.version.strip():
            raise CitationValidationError("Citation version cannot be blank")
        if citation.page_number is not None and citation.page_number < 1:
            raise CitationValidationError("Citation page number must be positive")
        if citation.section_heading is not None and not citation.section_heading.strip():
            raise CitationValidationError("Citation section cannot be blank")
        if citation.source_location is not None and not _valid_location(citation.source_location):
            raise CitationValidationError("Citation source location is invalid")
        if citation.document_id is not None and not citation.document_id.strip():
            raise CitationValidationError("Citation document ID cannot be blank")
        if citation.source_id is not None and not citation.source_id.strip():
            raise CitationValidationError("Citation source ID cannot be blank")

    @staticmethod
    def _matches(citation: Citation, passage) -> bool:
        evidence_citation = passage.citation
        return (
            citation.publisher == evidence_citation.publisher
            and citation.title == evidence_citation.title
            and citation.version == evidence_citation.version
            and citation.publication_date == evidence_citation.publication_date
            and citation.page_number == evidence_citation.page_number
            and citation.section_heading == evidence_citation.section_heading
            and citation.source_location == evidence_citation.source_location
            and (citation.document_id is None or citation.document_id == passage.chunk.document_id)
            and (citation.source_id is None or citation.source_id == passage.chunk.source_id)
            and citation.source_capability == passage.chunk.source_capability
            and citation.source_file_id == passage.chunk.source_file_id
            and citation.source_field_ids == passage.chunk.source_field_ids
            and citation.release_provenance == passage.chunk.release_provenance
        )


def validate_evidence_bundle(
    evidence: EvidenceBundle,
    *,
    registry: DocumentRegistry | None = None,
    max_verification_age_days: int = 365,
    as_of: date | None = None,
    clinical_mode: bool = False,
) -> EvidenceBundle:
    """Convenience wrapper used by every provider before inference."""

    return EvidenceValidator(
        registry=registry,
        max_verification_age_days=max_verification_age_days,
        as_of=as_of,
        clinical_mode=clinical_mode,
    ).validate(evidence)


def validate_structured_answer(
    answer: StructuredAnswer,
    evidence: EvidenceBundle,
    *,
    evidence_validator: EvidenceValidator | None = None,
) -> StructuredAnswer:
    """Validate claim relationships without claiming clinical semantic certainty.

    Claim support is intentionally conservative and deterministic: every claim must
    point to known passages, cite those same passages, and have all meaningful claim
    terms present in at least one of its cited passage texts. This is a lexical
    safeguard, not semantic or clinical verification.
    """

    validator = evidence_validator or EvidenceValidator()
    validator.validate(evidence)
    if (
        not isinstance(answer, StructuredAnswer)
        or not isinstance(answer.conversational_text, str)
        or not answer.conversational_text.strip()
    ):
        raise AnswerValidationError("Generated answer text is missing")
    if not isinstance(answer.claims, tuple) or not answer.claims:
        raise AnswerValidationError("Factual output requires explicit supported claims")
    if any(not isinstance(claim, AnswerClaim) for claim in answer.claims):
        raise AnswerValidationError("Generated answer contains a malformed claim")

    passage_by_id = {passage.chunk.chunk_id: passage for passage in evidence.passages}
    seen_claim_ids: set[str] = set()
    for claim in answer.claims:
        if (
            not isinstance(claim.claim_id, str)
            or not isinstance(claim.text, str)
            or not isinstance(claim.evidence_passage_ids, tuple)
            or not isinstance(claim.citations, tuple)
            or any(not isinstance(item, str) for item in claim.evidence_passage_ids)
            or any(not isinstance(item, Citation) for item in claim.citations)
        ):
            raise AnswerValidationError("Generated answer contains a malformed claim")
        if not claim.claim_id.strip() or claim.claim_id in seen_claim_ids:
            raise AnswerValidationError("Generated claims require unique IDs")
        seen_claim_ids.add(claim.claim_id)
        if not claim.text.strip():
            raise AnswerValidationError("Generated claims require text")
        if not claim.evidence_passage_ids:
            raise AnswerValidationError("Every factual claim requires supporting evidence")
        if any(passage_id not in passage_by_id for passage_id in claim.evidence_passage_ids):
            raise AnswerValidationError("A factual claim references unknown evidence")
        if not claim.citations:
            raise CitationValidationError("Every factual claim requires a citation")
        CitationValidator().validate(
            claim.citations,
            evidence,
            evidence_validator=validator,
            passage_ids=claim.evidence_passage_ids,
        )
        claim_terms = _claim_terms(claim.text)
        if not claim_terms:
            raise AnswerValidationError("A factual claim has no meaningful searchable terms")
        supporting_passages = tuple(
            passage_by_id[passage_id] for passage_id in claim.evidence_passage_ids
        )
        if not any(
            claim_terms <= _claim_terms(passage.chunk.text)
            for passage in supporting_passages
        ):
            raise AnswerValidationError(
                "The cited evidence does not conservatively support the factual claim"
            )
        _validate_claim_modifiers(claim.text, supporting_passages)
    canonical_text = " ".join(claim.text.strip() for claim in answer.claims)
    if answer.conversational_text.strip() != canonical_text:
        raise AnswerValidationError(
            "User-facing answer text must exactly match its validated claims"
        )
    return answer


def _valid_location(value: str | None) -> bool:
    return bool(
        value
        and value.strip()
        and value.startswith(("https://", "http://", "synthetic://"))
    )


def _has_conflicting_evidence(evidence: EvidenceBundle) -> bool:
    grouped: dict[str, set[str]] = {}
    for passage in evidence.passages:
        key = passage.chunk.conflict_group or passage.chunk.claim_key
        if key:
            grouped.setdefault(key, set()).add(passage.chunk.content_hash)
    return any(len(content_hashes) > 1 for content_hashes in grouped.values())


_CLAIM_STOPWORDS = frozenset(
    {
        "about",
        "after",
        "also",
        "and",
        "are",
        "because",
        "before",
        "being",
        "contains",
        "could",
        "does",
        "from",
        "have",
        "into",
        "might",
        "more",
        "that",
        "their",
        "there",
        "these",
        "they",
        "this",
        "those",
        "with",
    }
)


def _claim_terms(value: str) -> set[str]:
    normalized = re.sub(r"\bper\s+cent\b", "percent", value.casefold())
    normalized = normalized.replace("%", " percent ")
    normalized = re.sub(r"\bq(\d+)h\b", r"every \1 hours", normalized)
    for pattern, replacement in (
        (r"(?<!\w)q\.?i\.?d\.?(?!\w)", "four times daily"),
        (r"(?<!\w)t\.?i\.?d\.?(?!\w)", "three times daily"),
        (r"(?<!\w)b\.?i\.?d\.?(?!\w)", "twice daily"),
        (r"(?<!\w)q\.?d\.?(?!\w)", "once daily"),
    ):
        normalized = re.sub(pattern, replacement, normalized)
    return {
        term
        for term in re.findall(r"[a-z0-9]{3,}", normalized)
        if term not in _CLAIM_STOPWORDS
    }


_STATEMENT_SPLIT = re.compile(
    r"(?:[\r\n]+|(?<=[.!?;])\s+|,\s+(?=(?:and|but|however|whereas|while|although)\b)|"
    r"\s+\b(?:but|however|whereas|although)\b\s+|"
    r"\s+\band\s+(?=(?:is|are|was|were|may|might|can|could|must|should|will|"
    r"would|does|do|has|have|causes|cause|indicates|indicate|recommends|recommend)\b)|"
    r"\s+\band\s+(?=(?:un)?suitable\b|(?:un)?likely\b)|"
    r"\s+\band\s+(?=(?:adults?|children)\s+(?:under|over|below|above|aged?|ages?)\s+\d)|"
    r"\s+\band\s+(?=(?:it|they|the product|this product|the medicine|"
    r"this medicine|the medication|this medication)\b))",
    re.IGNORECASE,
)
_NEGATION_MARKERS = re.compile(
    r"\b(?:not|no|never|neither|nor|without|cannot|can't|isn't|aren't|"
    r"wasn't|weren't|doesn't|don't|didn't|won't|wouldn't|shouldn't|mustn't)\b",
    re.IGNORECASE,
)
_ACTION_POLARITY_PATTERNS = {
    "recommendation": (
        re.compile(
            r"\bnot\s+(?:(?:generally|usually|clinically|specifically)\s+)?recommended\b|"
            r"\bnon[- ]recommended\b",
            re.IGNORECASE,
        ),
        re.compile(r"\brecommended\b", re.IGNORECASE),
    ),
    "indication": (
        re.compile(r"\bnot\s+(?:(?:generally|usually|clinically)\s+)?indicated\b", re.IGNORECASE),
        re.compile(r"\bindicated\b", re.IGNORECASE),
    ),
    "suitability": (
        re.compile(r"\bnot\s+(?:(?:generally|usually|clinically)\s+)?suitable\b|\bunsuitable\b", re.IGNORECASE),
        re.compile(r"\bsuitable\b", re.IGNORECASE),
    ),
    "safety": (
        re.compile(r"\bnot\s+(?:(?:generally|usually|clinically)\s+)?safe\b|\bunsafe\b", re.IGNORECASE),
        re.compile(r"\bsafe\b", re.IGNORECASE),
    ),
}
_PROHIBITION_MARKERS = {
    "do_not_use": re.compile(
        r"\b(?:do|does|did|must|should|may|can|will|shall)\s+not\s+"
        r"(?:be\s+)?(?:used?|taken?|administered?|given?)\b",
        re.IGNORECASE,
    ),
    "contraindicated": re.compile(r"\bcontraindicat\w*\b", re.IGNORECASE),
    "avoid": re.compile(r"\bavoid(?:s|ed|ing)?\b", re.IGNORECASE),
    "prohibited": re.compile(r"\b(?:prohibit\w*|forbidden)\b", re.IGNORECASE),
}
_PERMISSION_POSITIVE = re.compile(
    r"\b(?:allowed|permitted|authorized|authorised)\b|"
    r"\b(?:may|can|could|should|must|will)\s+(?:be\s+)?"
    r"(?:used?|taken?|administered?|given?)\b",
    re.IGNORECASE,
)
_PERMISSION_NEGATIVE = re.compile(
    r"\bnot\s+(?:allowed|permitted|authorized|authorised)\b",
    re.IGNORECASE,
)
_AGE_POPULATION_PATTERNS = {
    "child": re.compile(r"\b(?:child(?:ren)?|pediatric|paediatric)\b", re.IGNORECASE),
    "infant": re.compile(r"\b(?:infant|newborn|neonate)\w*\b", re.IGNORECASE),
    "adolescent": re.compile(r"\b(?:adolescent|teenager|teenagers)\b", re.IGNORECASE),
    "adult": re.compile(r"\b(?:adult|adults)\b", re.IGNORECASE),
    "older_adult": re.compile(r"\b(?:elderly|geriatric|older adults?)\b", re.IGNORECASE),
    "pregnancy": re.compile(r"\bpregnan\w*\b", re.IGNORECASE),
    "breastfeeding": re.compile(r"\b(?:breast[- ]?feed\w*|lactat\w*)\b", re.IGNORECASE),
    "renal_condition": re.compile(r"\b(?:renal|kidney)\s+(?:impair\w*|disease|failure)\b", re.IGNORECASE),
    "hepatic_condition": re.compile(r"\b(?:hepatic|liver)\s+(?:impair\w*|disease|failure)\b", re.IGNORECASE),
}
_AGE_LIMIT_PATTERN = re.compile(
    r"\b(?:under|over|below|above|at least|younger than|older than|aged?|ages?)\s+"
    r"\d+(?:\.\d+)?(?:\s*(?:-|–|to)\s*\d+(?:\.\d+)?)?\s*"
    r"(?:years?\s*(?:old|of age)?)?\b|"
    r"\b\d+(?:\.\d+)?\s*(?:years?\s*)?(?:and\s+)?(?:older|younger)\b",
    re.IGNORECASE,
)
_NUMBER_VALUE = r"(?:\d+(?:[.,]\d+)?|(?:1/2|1/4|3/4|1/3|2/3|1/8|3/8|5/8|7/8)|[½¼¾⅓⅔⅛⅜⅝⅞]|zero|one|two|three|four|five|six|seven|eight|nine|ten)"
_SUPPORTED_UNICODE_FRACTIONS = frozenset("½¼¾⅓⅔⅛⅜⅝⅞")
_QUANTITY_PATTERN = re.compile(
    rf"(?<![\w/])(?P<value>{_NUMBER_VALUE}(?:\s*(?:-|–|to)\s*{_NUMBER_VALUE})?)\s*"
    r"(?P<unit>micrograms?|mcg|[µμ]g|milligrams?|mg|millilit(?:er|re)s?|ml|"
    r"lit(?:er|re)s?|l|grams?|g|kilograms?|kg|iu|units?|tablets?|capsules?|"
    r"drops?|puffs?|sprays?|patches?|suppositories?|sachets?|percent|per\s+cent|%)"
    r"(?=\W|$)",
    re.IGNORECASE,
)
_NUMERIC_UNIT_PATTERN = re.compile(
    rf"\b(?P<value>{_NUMBER_VALUE}(?:\s*(?:-|–|to)\s*{_NUMBER_VALUE})?)\s*"
    r"(?P<unit>[a-zA-Zµμ%]+)\b",
    re.IGNORECASE,
)
_NUMERIC_UNIT_ALLOWLIST = frozenset({
    "year", "years", "old", "age", "hour", "hours", "hr", "hrs", "minute", "minutes",
    "day", "days", "week", "weeks", "month", "months", "time", "times",
    "and", "to",
})
_COMPARISON_PATTERN = re.compile(
    r"(?P<operator><=|>=|≤|≥|<|>)\s*(?P<value>\d+(?:[.,]\d+)?)"
)
_UNSUPPORTED_COMPARISON_PATTERN = re.compile(
    r"(?:!=|==|~=|≈|≠|≮|≯)\s*\d+(?:[.,]\d+)?"
)
_COMPARISON_TOKEN_PATTERN = re.compile(r"(?:[\u2264\u2265]|[<>=!~])+")
_SCHEDULE_ABBREVIATION_PATTERN = re.compile(
    r"\b(?:q(?:\.[a-z0-9]+)+\.?|b(?:\.[a-z0-9]+){2,}\.?|"
    r"t(?:\.[a-z0-9]+){2,}\.?|q\d+h|qd|bid|tid|qid)\b",
    re.IGNORECASE,
)
_UNSUPPORTED_ADMIN_ABBREVIATION_PATTERN = re.compile(
    r"\b(?:o\.?d\.?|b\.?d\.?|t\.?d\.?s\.?|q\.?d\.?s\.?|"
    r"p\.?r\.?n\.?|s\.?t\.?a\.?t\.?|q\.?o\.?d\.?|q\.?h\.?s\.?)\b",
    re.IGNORECASE,
)
_ADMIN_INSTRUCTION_PATTERN = re.compile(
    r"\b(?i:take|use|administer|give|apply|dose)\b[^.!?]{0,60}\b([A-Z]{2,5})\b"
)
_ADMINISTRATION_CONTEXT_PATTERN = re.compile(
    r"\b(?:take|use|administer|give|apply|dose)\b[^.!?]*", re.IGNORECASE
)
_ROUTE_PATTERN = re.compile(r"\b(?:po|iv)\b", re.IGNORECASE)
_PRE_DOSE_WORD_PATTERN = re.compile(r"\b[a-z]{2,5}\b", re.IGNORECASE)
_TIMING_PATTERN = re.compile(
    r"\b(?:in the morning|in the afternoon|in the evening|at night|"
    r"before breakfast|after breakfast|before lunch|after lunch|"
    r"before dinner|after dinner|at bedtime|before bed)\b",
    re.IGNORECASE,
)
_TIMING_STOPWORDS = frozenset({
    "take", "use", "give", "dose", "one", "two", "three", "four", "five",
    "six", "seven", "eight", "nine", "ten", "with", "food", "the", "and",
    "for", "by", "as", "needed", "before", "after", "daily", "once", "twice",
    "in", "at", "night", "lunch", "most", "least", "more", "than", "less",
    "over", "under", "up", "max", "min", "greater", "maximum", "minimum",
})
_KNOWN_UPPER_ADMIN_TOKENS = frozenset({
    "MG", "ML", "MCG", "UG", "KG", "IU", "QD", "BID", "TID", "QID", "PO", "IV",
    "HR", "HRS", "DAY", "DAYS", "WEEK", "WEEKS", "MONTH", "MONTHS",
    "DAILY", "WEEKLY", "MONTHLY", "HOURLY", "ONCE", "TWICE", "EVERY",
    "TIMES", "AS", "NEEDED", "WITH", "FOOD", "BEFORE", "AFTER", "FOR", "BY",
})
_UNPARSED_DOSE_SEQUENCE_PATTERN = re.compile(r"\b\d+(?:\s*[-+/]\s*\d+){1,}\b")
_KNOWN_SCHEDULES = {
    "q.d.": "once daily", "qd": "once daily", "q.d": "once daily",
    "b.i.d.": "twice daily", "bid": "twice daily", "b.i.d": "twice daily",
    "t.i.d.": "three times daily", "tid": "three times daily", "t.i.d": "three times daily",
    "q.i.d.": "four times daily", "qid": "four times daily", "q.i.d": "four times daily",
}
_FREQUENCY_PATTERN = re.compile(
    rf"\b(?:every\s+{_NUMBER_VALUE}(?:\s*(?:-|–|to)\s*{_NUMBER_VALUE})?\s+"
    r"(?:hours?|days?|weeks?|months?|minutes?)|"
    rf"(?:once|twice|thrice|{_NUMBER_VALUE})\s+(?:daily|weekly|monthly)|"
    rf"(?:once|twice|thrice|{_NUMBER_VALUE})\s+(?:a|per)\s+"
    r"(?:day|week|month)|"
    rf"{_NUMBER_VALUE}\s+times?\s+(?:daily|a\s+day|per\s+day|"
    r"a\s+week|per\s+week)|"
    r"daily|weekly|monthly|hourly|every\s+day|every\s+week|every\s+month|"
    r"every\s+other\s+day)\b",
    re.IGNORECASE,
)
_FREQUENCY_CUES = re.compile(
    r"\b(?:daily|weekly|monthly|hourly|every|once|twice|thrice|times?\s+"
    r"(?:a|per)\s+(?:day|week|month))\b",
    re.IGNORECASE,
)
_BOUND_PATTERNS = {
    marker: re.compile(pattern, re.IGNORECASE)
    for marker, pattern in (
        ("up_to", r"\bup\s+to\b"),
        ("at_most", r"\bat\s+most\b"),
        ("no_more_than", r"\bno\s+more\s+than\b"),
        ("not_exceed", r"\bnot\s+exceed\w*\b"),
        ("maximum", r"\b(?:maximum|max\.?|not\s+greater\s+than)\b"),
        ("at_least", r"\bat\s+least\b"),
        ("no_less_than", r"\bno\s+less\s+than\b"),
        ("minimum", r"\b(?:minimum|min\.?|not\s+less\s+than)\b"),
        ("less_than", r"\b(?:under|below|less\s+than)\b"),
        ("greater_than", r"\b(?:over|above|greater\s+than)\b"),
        ("between", r"\bbetween\b"),
    )
}
_ELIGIBILITY_MARKERS = {
    marker: re.compile(pattern, re.IGNORECASE)
    for marker, pattern in (
        ("only", r"\bonly\b"),
        ("unless", r"\bunless\b"),
        ("except", r"\bexcept(?:ion)?\b"),
        ("excluding", r"\bexcluding\b"),
        ("provided_that", r"\bprovided\s+that\b"),
    )
}
_MODALITY_MARKERS = {
    marker: re.compile(pattern, re.IGNORECASE)
    for marker, pattern in (
        ("may", r"\bmay\b"),
        ("might", r"\bmight\b"),
        ("can", r"\bcan\b"),
        ("could", r"\bcould\b"),
        ("must", r"\bmust\b"),
        ("should", r"\bshould\b"),
        ("will", r"\bwill\b"),
        ("would", r"\bwould\b"),
        ("likely", r"\blikely\b"),
        ("unlikely", r"\bunlikely\b"),
        ("possibly", r"\b(?:possibly|possible)\b"),
        ("probably", r"\b(?:probably|probable)\b"),
        ("suggests", r"\bsuggest\w*\b"),
        ("associated", r"\bassociated\s+with\b"),
    )
}
_DOSE_QUALIFIERS = {
    marker: re.compile(pattern, re.IGNORECASE)
    for marker, pattern in (
        ("low_dose", r"\blow[- ]dose\b"),
        ("high_dose", r"\bhigh[- ]dose\b"),
        ("single_dose", r"\bsingle[- ]dose\b"),
        ("loading_dose", r"\bloading\s+dose\b"),
        ("maintenance_dose", r"\bmaintenance\s+dose\b"),
    )
}
_NUMBER_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "ten": "10",
}


def _statements(value: str) -> tuple[str, ...]:
    sentences = re.split(r"(?<=[.!?;])\s+", value.strip())
    if len(sentences) > 1:
        return tuple(statement for sentence in sentences for statement in _statements(sentence))
    population_clause = re.match(
        r"^(?P<prefix>.*?\b(?:recommended|indicated|suitable|approved|contraindicated)\s+for\s+)"
        r"(?P<first>(?:children|adults?|infants?|patients)\s+(?:under|over|below|above|aged?|ages?)\s+\d+(?:\.\d+)?(?:\s+years?(?:\s+old)?)?)"
        r"\s+and\s+(?P<second>(?:children|adults?|infants?|patients)\s+(?:under|over|below|above|aged?|ages?)\s+\d+(?:\.\d+)?(?:\s+years?(?:\s+old)?)?)"
        r"(?P<tail>\s*,?\s+and\s+(?:the label|the product|this product|the package|it)\b.*)?(?P<end>[.!?]?)$",
        value.strip(),
        re.IGNORECASE,
    )
    if population_clause:
        prefix = population_clause.group("prefix")
        end = population_clause.group("end")
        statements = [
            f"{prefix}{population_clause.group('first')}{end}",
            f"{prefix}{population_clause.group('second')}{end}",
        ]
        tail = population_clause.group("tail")
        if tail:
            cleaned_tail = re.sub(r"^\s*,?\s+and\s+", "", tail, flags=re.IGNORECASE)
            statements.extend(_statements(cleaned_tail))
        return tuple(statements)
    parts = [part.strip() for part in _STATEMENT_SPLIT.split(value) if part.strip()]
    if len(parts) < 2:
        return tuple(parts)
    # Coordinated predicates commonly omit a repeated subject. Restore only a
    # recognized explicit subject so modifiers stay with their own predicate.
    subject_match = re.match(
        r"^(the product|this product|the medicine|this medicine|the medication|"
        r"this medication|it|they)\b", parts[0], re.IGNORECASE,
    )
    if subject_match:
        subject = subject_match.group(1)
        for index in range(1, len(parts)):
            if not re.match(r"^(?:the product|this product|the medicine|this medicine|"
                            r"the medication|this medication|it|they)\b", parts[index], re.I):
                parts[index] = f"{subject} {parts[index]}"
    return tuple(parts)


def _number_value(value: str) -> str:
    normalized = value.strip().casefold().replace(",", ".")
    fractions = {"½": "1/2", "¼": "1/4", "¾": "3/4", "⅓": "1/3", "⅔": "2/3", "⅛": "1/8", "⅜": "3/8", "⅝": "5/8", "⅞": "7/8"}
    if normalized in fractions:
        return fractions[normalized]
    if "/" in normalized:
        ascii_fractions = {"1/2", "1/4", "3/4", "1/3", "2/3", "1/8", "3/8", "5/8", "7/8"}
        if normalized not in ascii_fractions:
            raise AnswerValidationError("A fractional administration value cannot be safely parsed")
    if any("\u2150" <= char <= "\u215e" and char not in _SUPPORTED_UNICODE_FRACTIONS for char in normalized):
        raise AnswerValidationError("A fractional administration value cannot be safely parsed")
    return _NUMBER_WORDS.get(normalized, normalized)


def _numeric_occurrences(text: str, matches: list[re.Match]) -> tuple[str, ...]:
    """Retain each explicit operator, value and unit as one occurrence."""
    occurrences: list[tuple[int, str]] = []
    previous_end = 0
    for match in matches:
        prefix = text[previous_end:match.start()]
        bound_candidates: set[str] = set()
        symbol = re.search(r"(<=|>=|≤|≥|<|>)\s*$", prefix)
        if symbol:
            bound_candidates.add({"<": "lt", "<=": "lte", "≤": "lte", ">": "gt", ">=": "gte", "≥": "gte"}[symbol.group(1)])
        for marker, pattern in _BOUND_PATTERNS.items():
            found = list(pattern.finditer(prefix))
            if found and len(prefix) - found[-1].end() <= 24:
                bound_candidates.add(marker)
        if len(bound_candidates) > 1:
            raise AnswerValidationError("A numeric bound cannot be safely associated with one value")
        bound = next(iter(bound_candidates), "none")
        unit = match.group("unit").casefold().replace("µ", "u").replace("μ", "u")
        aliases = {"%": "percent", "per cent": "percent", "percent": "percent", "tablet": "tablets", "milligram": "mg", "milligrams": "mg", "milliliter": "ml", "milliliters": "ml", "micrograms": "ug", "mcg": "ug", "gram": "g", "grams": "g"}
        unit = aliases.get(unit, unit)
        value = " ".join(match.group("value").split())
        next_match = next((item for item in matches if item.start() > match.start()), None)
        timing_end = next_match.start() if next_match else len(text)
        timing_match = _TIMING_PATTERN.search(text[match.end():timing_end])
        if timing_match is None:
            timing_match = _TIMING_PATTERN.search(text[previous_end:match.start()])
        timing = " ".join(timing_match.group(0).casefold().split()) if timing_match else "none"
        occurrences.append((match.start(), f"{bound}|{_number_value(value)}|{unit}|{timing}"))
        previous_end = match.end()

    # Unitless bound values still need an explicit operator/value association.
    labels = "|".join(
        f"(?:{pattern.pattern})"
        for name, pattern in sorted(_BOUND_PATTERNS.items(), key=lambda item: len(item[0]), reverse=True)
        if name != "between"
    )
    unitless_bound = re.compile(
        rf"(?P<bound>\b(?:{labels})\b)\s+(?P<value>\d+(?:[.,]\d+)?)\b",
        re.IGNORECASE,
    )
    for match in unitless_bound.finditer(text):
        value_start = match.start("value")
        if any(item.start() <= value_start < item.end() for item in matches):
            continue
        bound_name = next(
            (name for name, pattern in _BOUND_PATTERNS.items()
             if pattern.fullmatch(match.group("bound"))),
            None,
        )
        if bound_name is None:
            raise AnswerValidationError("A numeric bound cannot be safely associated with one value")
        occurrences.append((value_start, f"{bound_name}|{_number_value(match.group('value'))}|none|none"))
    for match in _COMPARISON_PATTERN.finditer(text):
        value_start = match.start("value")
        if any(item.start() <= value_start < item.end() for item in matches):
            continue
        operator = match.group("operator")
        normalized = {"<": "lt", "<=": "lte", "â‰¤": "lte", ">": "gt", ">=": "gte", "â‰¥": "gte"}[operator]
        occurrences.append((value_start, f"symbol:{normalized}|{_number_value(match.group('value'))}|none|none"))
    if re.search(
        rf"(?:{labels})\s+\d+(?:[.,]\d+)?\s+(?:and|or|to)\s+"
        rf"(?!(?:{labels}))\d+(?:[.,]\d+)?\b",
        text,
        re.IGNORECASE,
    ):
        raise AnswerValidationError("A numeric bound cannot be safely associated with one value")
    for range_match in re.finditer(
        rf"\bbetween\s+(?P<low>{_NUMBER_VALUE})\s+and\s+(?P<high>{_NUMBER_VALUE})\b",
        text,
    ):
        high_quantity = next(
            (
                match for match in matches
                if _number_value(match.group("value")) == _number_value(range_match.group("high"))
                and range_match.start() <= match.start() <= range_match.end()
            ),
            None,
        )
        if high_quantity is None or _number_value(high_quantity.group("value")) != _number_value(range_match.group("high")):
            raise AnswerValidationError("A numeric range cannot be safely parsed")
        unit = high_quantity.group("unit").casefold().replace("µ", "u").replace("μ", "u")
        occurrences.append((range_match.start(), f"between|{_number_value(range_match.group('low'))}|{_number_value(range_match.group('high'))}|{unit}|none"))
    return tuple(item for _, item in sorted(occurrences, key=lambda entry: entry[0]))


def _modifier_signature(value: str) -> dict[str, frozenset[str] | tuple[str, ...]]:
    """Extract explicit wording markers; this is not a semantic interpretation."""

    text = " ".join(value.casefold().replace("–", "-").split())
    text = re.sub(r"\bq(\d+)h\b", r"every \1 hours", text)
    if re.search(r"\d+(?:[.,]\d+)?\s*(?:%|percent|per\s+cent)\s*(?:%|percent|per\s+cent)", text):
        raise AnswerValidationError("A percentage concentration cannot be safely parsed")
    if any("\u2150" <= char <= "\u215e" and char not in _SUPPORTED_UNICODE_FRACTIONS for char in text):
        raise AnswerValidationError("A fractional administration value cannot be safely parsed")
    valid_comparison_tokens = {"<", ">", "<=", ">=", "\u2264", "\u2265"}
    operator_tokens = list(_COMPARISON_TOKEN_PATTERN.finditer(text))
    if any(token.group(0) not in valid_comparison_tokens for token in operator_tokens):
        raise AnswerValidationError("A numeric comparison cannot be safely parsed")
    if any(not text[left.end():right.start()].strip() for left, right in zip(operator_tokens, operator_tokens[1:])):
        raise AnswerValidationError("A numeric comparison cannot be safely parsed")
    if _UNSUPPORTED_COMPARISON_PATTERN.search(text):
        raise AnswerValidationError("A numeric comparison cannot be safely parsed")
    if _UNSUPPORTED_ADMIN_ABBREVIATION_PATTERN.search(text):
        raise AnswerValidationError("An administration abbreviation cannot be safely parsed")
    if any(
        match.group(1) not in _KNOWN_UPPER_ADMIN_TOKENS
        for match in _ADMIN_INSTRUCTION_PATTERN.finditer(value)
    ):
        raise AnswerValidationError("An administration abbreviation cannot be safely parsed")
    routes: set[str] = set()
    for context in _ADMINISTRATION_CONTEXT_PATTERN.finditer(value):
        instruction = context.group(0)
        route_matches = _ROUTE_PATTERN.findall(instruction)
        routes.update(route.casefold() for route in route_matches)
        dose_match = re.search(
            rf"(?<![\w/])(?:\d+(?:[.,]\d+)?|{'|'.join(_NUMBER_WORDS)})\s*"
            r"(?:micrograms?|mcg|ug|milligrams?|mg|millilit(?:er|re)s?|ml|"
            r"grams?|g|kilograms?|kg|iu|units?|tablets?|capsules?)\b",
            instruction,
            re.IGNORECASE,
        )
        if dose_match:
            for token_match in _PRE_DOSE_WORD_PATTERN.finditer(instruction[:dose_match.start()]):
                token = token_match.group(0).casefold()
                if token in {"po", "iv"} or token in _TIMING_STOPWORDS or token in _NUMBER_WORDS:
                    continue
                raise AnswerValidationError("An administration abbreviation cannot be safely parsed")
    for dose in re.finditer(
        r"\b\d+(?:[.,]\d+)?\s*(?:mg|ml|mcg|ug|g|kg|iu|units?|tablets?|capsules?)\b(?P<tail>[^.!?]{0,40})",
        text,
        re.IGNORECASE,
    ):
        allowed = {"po", "iv", "qd", "bid", "tid", "qid", "daily", "weekly", "monthly", "once", "twice", "thrice", "with", "food", "as", "needed", "for", "by", "every", "in", "at", "on", "per", "day", "week", "month", "hour", "hours", "before", "after", "meal", "meals", "water", "the", "and", "night", "lunch"}
        for token_match in re.finditer(r"\b[a-z]{2,5}\b", dose.group("tail"), re.IGNORECASE):
            token = token_match.group(0).casefold()
            if token not in allowed and not re.fullmatch(r"q\d+h", token):
                raise AnswerValidationError("An administration abbreviation cannot be safely parsed")
            if token in {"po", "iv"}:
                routes.add(token)
    parsed_abbreviations: set[str] = set()
    for match in _SCHEDULE_ABBREVIATION_PATTERN.finditer(text):
        abbreviation = match.group(0).casefold()
        normalized = _KNOWN_SCHEDULES.get(abbreviation)
        if normalized is None:
            # q6h has a deterministic interval; unfamiliar q./b./t. forms do not.
            interval = re.fullmatch(r"q(\d+)h", abbreviation)
            if interval:
                normalized = f"every {interval.group(1)} hours"
            else:
                raise AnswerValidationError("A schedule abbreviation cannot be safely parsed")
        parsed_abbreviations.add(normalized)
    quantities: list[str] = []
    parsed_quantity_spans: list[tuple[int, int]] = []
    quantity_matches = list(_QUANTITY_PATTERN.finditer(text))
    for match in quantity_matches:
        parsed_quantity_spans.append(match.span())
        unit = match.group("unit").casefold().replace("µ", "u").replace("μ", "u")
        unit_aliases = {
            "%": "percent", "percent": "percent", "per cent": "percent",
            "microgram": "ug", "micrograms": "ug", "mcg": "ug", "ug": "ug",
            "milligram": "mg", "milligrams": "mg", "milliliter": "ml",
            "milliliters": "ml", "millilitre": "ml", "millilitres": "ml",
            "liter": "l", "liters": "l", "litre": "l", "litres": "l",
            "gram": "g", "grams": "g", "kilogram": "kg", "kilograms": "kg",
            "tablet": "tablets", "capsule": "capsules", "drop": "drops",
            "puff": "puffs", "spray": "sprays", "patch": "patches",
            "suppository": "suppositories", "sachet": "sachets", "unit": "units",
        }
        unit = unit_aliases.get(unit, unit)
        value_part = " ".join(match.group("value").split())
        next_match = next((item for item in quantity_matches if item.start() > match.start()), None)
        timing_end = next_match.start() if next_match else len(text)
        timing_match = _TIMING_PATTERN.search(text[match.end():timing_end])
        if timing_match is None:
            previous = max((item.end() for item in quantity_matches if item.end() <= match.start()), default=0)
            timing_match = _TIMING_PATTERN.search(text[previous:match.start()])
        timing = " ".join(timing_match.group(0).casefold().split()) if timing_match else "none"
        quantities.append(f"{_number_value(value_part)}|{unit}|{timing}")

    for match in _UNPARSED_DOSE_SEQUENCE_PATTERN.finditer(text):
        if not any(start <= match.start() and match.end() <= end for start, end in parsed_quantity_spans):
            raise AnswerValidationError("A numeric administration sequence cannot be safely parsed")

    # A number followed by an unrecognized unit can otherwise disappear from
    # both the lexical and modifier checks (for example, 5 mmol versus 5).
    for match in _NUMERIC_UNIT_PATTERN.finditer(text):
        if any(start <= match.start() and match.end() <= end for start, end in parsed_quantity_spans):
            continue
        if match.group("unit").casefold() not in _NUMERIC_UNIT_ALLOWLIST:
            raise AnswerValidationError("A numeric administration unit cannot be safely parsed")

    numeric_values = {
        _number_value(match.group(0))
        for match in re.finditer(
            r"(?<![\w/])(?:\d+(?:[.,]\d+)?/\d+(?:[.,]\d+)?|[½¼¾⅓⅔⅛⅜⅝⅞]|\d+(?:[.,]\d+)?)(?![\w/])",
            text,
        )
    }
    frequencies = {" ".join(match.group(0).split()) for match in _FREQUENCY_PATTERN.finditer(text)}
    frequencies.update(parsed_abbreviations)
    frequency_cues = {match.group(0) for match in _FREQUENCY_CUES.finditer(text)}
    unparsed_frequency = frequency_cues if not frequencies else set()

    ages = {
        marker
        for marker, pattern in _AGE_POPULATION_PATTERNS.items()
        if pattern.search(text)
    }
    ages.update("limit:" + " ".join(match.group(0).split()) for match in _AGE_LIMIT_PATTERN.finditer(text))

    actions: set[str] = set()
    for action, (negative, positive) in _ACTION_POLARITY_PATTERNS.items():
        if negative.search(text):
            actions.add(f"{action}:negative")
        if positive.search(negative.sub(" ", text)):
            actions.add(f"{action}:positive")

    prohibitions = {
        marker for marker, pattern in _PROHIBITION_MARKERS.items() if pattern.search(text)
    }
    modality = {
        marker for marker, pattern in _MODALITY_MARKERS.items() if pattern.search(text)
    }
    bounds = {marker for marker, pattern in _BOUND_PATTERNS.items() if pattern.search(text)}
    for match in _COMPARISON_PATTERN.finditer(text):
        operator = match.group("operator")
        normalized_operator = {"<": "lt", "≤": "lte", ">": "gt", "≥": "gte", "<=": "lte", ">=": "gte"}[operator]
        bounds.add(f"symbol:{normalized_operator}:{_number_value(match.group('value'))}")
    eligibility = {
        marker for marker, pattern in _ELIGIBILITY_MARKERS.items() if pattern.search(text)
    }
    dose_qualifiers = {
        marker for marker, pattern in _DOSE_QUALIFIERS.items() if pattern.search(text)
    }
    permission = set()
    if _PERMISSION_POSITIVE.search(_PERMISSION_NEGATIVE.sub(" ", text)):
        permission.add("positive")
    if _PERMISSION_NEGATIVE.search(text):
        permission.add("negative")
    return {
        "negation": frozenset(match.group(0).casefold() for match in _NEGATION_MARKERS.finditer(text)),
        "actions": frozenset(actions),
        "permission": frozenset(permission),
        "prohibitions": frozenset(prohibitions),
        "quantities": tuple(quantities),
        "numeric_occurrences": _numeric_occurrences(text, quantity_matches),
        "routes": frozenset(routes),
        "numbers": frozenset(numeric_values),
        "frequency": frozenset(frequencies | unparsed_frequency),
        "age": frozenset(ages),
        "bounds": frozenset(bounds),
        "eligibility": frozenset(eligibility),
        "modality": frozenset(modality),
        "dose_qualifiers": frozenset(dose_qualifiers),
    }


def _has_conflicting_actions(signature: dict[str, frozenset[str]]) -> bool:
    actions = signature["actions"]
    if "positive" in signature["permission"] and "negative" in signature["permission"]:
        return True
    if "positive" in signature["permission"] and signature["prohibitions"]:
        return True
    if "recommendation:positive" in actions and "recommendation:negative" in actions:
        return True
    if "suitability:positive" in actions and "suitability:negative" in actions:
        return True
    if {"likely", "unlikely"}.issubset(signature["modality"]):
        return True
    if {"possible", "possibly"}.issubset(signature["modality"]):
        return True
    return any(
        {f"{action}:positive", f"{action}:negative"}.issubset(actions)
        for action in ("recommendation", "indication", "suitability", "safety")
    )


def _has_same_action_modal_conflict(value: str) -> bool:
    pattern = re.compile(
        r"\b(?P<first>may|might|can|could|must|will)\s+(?:be\s+)?"
        r"(?P<verb>used|taken|administered|given)"
        r"(?:\s+by\s+(?P<first_pop>adults?|children|infants?|patients))?"
        r"\s+(?:and|but)\s+"
        r"(?P<second>may|might|can|could|must|will)\s+(?:be\s+)?(?P=verb)"
        r"(?:\s+by\s+(?P<second_pop>adults?|children|infants?|patients))?\b",
        re.IGNORECASE,
    )
    permissive = {"may", "might", "can", "could"}
    obligatory = {"must", "will"}
    for found in pattern.finditer(value):
        first = found.group("first").casefold()
        second = found.group("second").casefold()
        if not ((first in permissive and second in obligatory) or (first in obligatory and second in permissive)):
            continue
        first_population = found.group("first_pop")
        second_population = found.group("second_pop")
        if first_population and second_population and first_population.casefold() != second_population.casefold():
            continue
        return True
    return False


def _has_coordinated_conflict(value: str) -> bool:
    """Find a small set of explicit same-predicate contradictions across coordination."""
    conjunction = r"\s+(?:and|but)\s+"
    population = r"(?P<population>adults?|children|infants?|patients)"
    if _has_same_action_modal_conflict(value):
        return True

    likelihood_pairs = (
        rf"\b(?P<first>likely|unlikely)\s+to\s+(?P<action>[a-z]+)\s+{population}{conjunction}(?P<second>likely|unlikely)\s+to\s+(?P=action)\s+(?P=population)\b",
        rf"\b(?P<first>likely|unlikely)\s+to\s+(?P<action>[a-z]+){conjunction}(?P<second>likely|unlikely)\s+to\s+(?P=action)\b(?!\s+(?:adults?|children|infants?|patients))",
    )
    for pattern in likelihood_pairs:
        found = re.search(pattern, value, re.IGNORECASE)
        if found and {found.group("first").casefold(), found.group("second").casefold()} == {"likely", "unlikely"}:
            return True

    suitability_pairs = (
        rf"\b(?P<first>un)?suitable\s+for\s+{population}{conjunction}(?P<second>un)?suitable\s+for\s+(?P=population)\b",
        rf"\b(?P<first>un)?suitable{conjunction}(?P<second>un)?suitable\b",
    )
    for pattern in suitability_pairs:
        found = re.search(pattern, value, re.IGNORECASE)
        if found and bool(found.group("first")) != bool(found.group("second")):
            return True
    return False


def _coordinated_conflict_applies(evidence_text: str, claim_text: str) -> bool:
    """Scope passage-level conflicts to the predicate and population in a claim."""
    claim = claim_text.casefold()
    use_conflict = re.search(
        r"\b(?:may|can|could)\s+(?:be\s+)?(?P<verb>used|taken|administered|given)\s+by\s+(?P<pop>adults?|children|infants?|patients)\s+(?:and|but)\s+(?:must|will)\s+(?:be\s+)?(?P=verb)\s+by\s+(?P=pop)\b",
        evidence_text, re.IGNORECASE,
    )
    if use_conflict and use_conflict.group("verb").casefold() in claim and use_conflict.group("pop").casefold() in claim:
        return True
    suitability_conflict = re.search(
        r"\b(?:suitable|unsuitable)\s+for\s+(?P<pop>adults?|children|patients)\s+(?:and|but)\s+(?:suitable|unsuitable)\s+for\s+(?P=pop)\b",
        evidence_text,
        re.IGNORECASE,
    )
    if suitability_conflict and re.search(r"\b(?:un)?suitable\b", claim) and suitability_conflict.group("pop").casefold() in claim:
        return True
    help_conflict = re.search(
        r"\b(?:likely|unlikely)\s+to\s+(?P<action>[a-z]+)\s+(?P<pop>adults?|children|infants?|patients)\s+(?:and|but)\s+(?:likely|unlikely)\s+to\s+(?P=action)\s+(?P=pop)\b",
        evidence_text,
        re.IGNORECASE,
    )
    if help_conflict and help_conflict.group("action").casefold() in claim and help_conflict.group("pop").casefold() in claim:
        return True
    unscoped_help_conflict = re.search(
        r"\b(?:likely|unlikely)\s+to\s+(?P<action>[a-z]+)\s+(?:and|but)\s+(?:likely|unlikely)\s+to\s+(?P=action)\b(?!\s+(?:adults?|children|infants?|patients))",
        evidence_text, re.IGNORECASE,
    )
    return bool(unscoped_help_conflict and unscoped_help_conflict.group("action").casefold() in claim)


def _validate_claim_modifiers(
    claim_text: str,
    supporting_passages: tuple[EvidencePassage, ...],
) -> None:
    """Reject claims that omit or change explicit modifiers in matched statements.

    Statements are matched using the existing lexical terms, then only modifiers in
    those matching statements are compared. This intentionally favors abstention and
    does not establish semantic entailment or clinical accuracy.
    """

    if _has_incompatible_modality(claim_text):
        raise AnswerValidationError("A claim contains incompatible modality markers")
    if _has_coordinated_conflict(claim_text):
        raise AnswerValidationError("A claim contains conflicting coordinated modifiers")
    for claim_statement in _statements(claim_text):
        claim_terms = _claim_terms(claim_statement)
        if not claim_terms:
            raise AnswerValidationError("A claim statement has no meaningful searchable terms")
        if re.search(r"\b(?:children|adults?|infants?|patients|adolescents?)\b", claim_statement, re.IGNORECASE) and any(
            _has_ambiguous_population_scope(passage.chunk.text)
            for passage in supporting_passages
        ):
            raise AnswerValidationError("A population-to-age association cannot be safely parsed")
        if any(
            _coordinated_conflict_applies(passage.chunk.text, claim_statement)
            for passage in supporting_passages
        ):
            raise AnswerValidationError("Evidence contains conflicting coordinated modifiers")
        matches = [
            statement
            for passage in supporting_passages
            for statement in _statements(passage.chunk.text)
            if claim_terms <= _claim_terms(statement)
        ]
        if not matches:
            raise AnswerValidationError(
                "A claim statement cannot be safely matched to one evidence statement"
            )
        claim_signature = _modifier_signature(claim_statement)
        if _has_incompatible_modality(claim_statement):
            raise AnswerValidationError("A claim contains incompatible modality markers")
        if _has_conflicting_actions(claim_signature):
            raise AnswerValidationError("A claim contains conflicting meaning modifiers")
        for statement in matches:
            evidence_signature = _modifier_signature(statement)
            if _has_coordinated_conflict(statement):
                raise AnswerValidationError("Evidence contains conflicting coordinated modifiers")
            if _has_incompatible_modality(statement):
                raise AnswerValidationError("Evidence contains incompatible modality markers")
            if _has_conflicting_actions(evidence_signature):
                raise AnswerValidationError("Evidence contains conflicting meaning modifiers")
            if evidence_signature != claim_signature:
                raise AnswerValidationError(
                    "Claim modifiers are ambiguous or do not match the supporting evidence"
                )


def _has_incompatible_modality(value: str) -> bool:
    """Detect explicit paired modal verbs attached to the same coordinated action."""
    return _has_same_action_modal_conflict(value)


def _has_ambiguous_population_scope(value: str) -> bool:
    """Reject population structures outside the explicitly supported pair form."""
    population = re.compile(r"\b(?:children|adults?|infants?|patients|adolescents?)\b", re.IGNORECASE)
    qualified_population = re.compile(
        r"\b(?:children|adults?|infants?|patients|adolescents?)\s+"
        r"(?:under|over|below|above|aged?|ages?)\s+\d+(?:\.\d+)?\b",
        re.IGNORECASE,
    )
    for sentence in re.split(r"(?<=[.!?;])\s+", value):
        clauses = re.split(
            r"\s+(?:and|but)\s+(?=(?:(?:the product|this product|the medicine|this medicine|it)\s+)?"
            r"(?:(?:is|are|was|were)\s+)?(?:not\s+)?(?:un)?"
            r"(?:recommended|indicated|suitable|approved|contraindicated)\b)",
            sentence,
            flags=re.IGNORECASE,
        )
        for clause in clauses:
            if not re.search(r"\b(?:recommended|indicated|suitable|approved|contraindicated)\s+for\b", clause, re.IGNORECASE):
                continue
            population_count = len(population.findall(clause))
            qualified_count = len(qualified_population.findall(clause))
            if population_count > 2 or (population_count > 1 and qualified_count != population_count):
                return True
    return False
