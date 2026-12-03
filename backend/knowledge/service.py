"""Application-facing knowledge service with a safe empty default."""

import re
from dataclasses import dataclass

from backend.knowledge.models import EvidenceBundle, SourceCapability
from backend.knowledge.registry import DocumentRegistry
from backend.knowledge.retrieval import InMemoryKnowledgeIndex


@dataclass(frozen=True)
class KnowledgeDecision:
    evidence: EvidenceBundle

    @property
    def can_answer(self) -> bool:
        return self.evidence.is_sufficient

    @property
    def message(self) -> str:
        if self.can_answer:
            return ""
        return (
            "I do not have enough approved, current evidence to answer that safely. "
            "Please consult a licensed pharmacist or another qualified healthcare professional."
        )


class KnowledgeService:
    """Coordinates the registry-backed retrieval boundary without persistence."""

    def __init__(self, index: InMemoryKnowledgeIndex, registry: DocumentRegistry) -> None:
        self.index = index
        self.registry = registry

    @classmethod
    def empty(cls) -> "KnowledgeService":
        registry = DocumentRegistry()
        return cls(index=InMemoryKnowledgeIndex(registry), registry=registry)

    def assess(self, question: str) -> KnowledgeDecision:
        capability = required_capability_for_question(question)
        jurisdiction = required_jurisdiction_for_question(question, capability)
        if capability == "regulatory_product_status" and jurisdiction is None:
            return KnowledgeDecision(
                EvidenceBundle.abstain(
                    question,
                    "required_jurisdiction_not_established",
                    required_capability=capability,
                )
            )
        return KnowledgeDecision(
            self.index.retrieve(
                question,
                required_capability=capability,
                jurisdiction=jurisdiction,
            )
        )


_CAPABILITY_PATTERNS: tuple[tuple[SourceCapability, tuple[str, ...]], ...] = (
    (
        "regulatory_product_status",
        (
            r"\bnafdac\b",
            r"\bregist(?:ration|ered|ry)\b",
            r"\bregister(?:ed|ing)?\b",
            r"\bmarket authori[sz]ation\b",
            r"\bproduct status\b",
            r"\brecall(?:ed)?\b",
            r"\bavailability in nigeria\b",
            r"\bavailable in nigeria\b",
            r"\bapproved in nigeria\b",
        ),
    ),
    (
        "professional_practice_guidance",
        (
            r"\bdispens(?:e|ing) requirement",
            r"\bpharmacy practice\b",
            r"\bpharmacist practice\b",
            r"\bprescription requirement",
            r"\blicen[cs]ing requirement",
        ),
    ),
    (
        "public_health_policy",
        (
            r"\bpublic health policy\b",
            r"\bnational health policy\b",
            r"\bimmuni[sz]ation policy\b",
        ),
    ),
    (
        "terminology_product_identity",
        (
            r"\bidentify (?:the )?(?:medicine|medication|product)\b",
            r"\bproduct identity\b",
            r"\bbrand name\b",
            r"\bgeneric name\b",
            r"\bactive ingredient\b",
            r"\bproduct name\b",
        ),
    ),
)


def required_capability_for_question(question: str) -> SourceCapability:
    """Select the narrow evidence authority required for an ordinary chat query.

    Medication-information questions require clinical evidence by default. More
    narrowly phrased product-status, practice, policy, and identity questions use
    their corresponding capability. This deterministic router is conservative and
    does not itself establish that a source is authoritative for a jurisdiction.
    """

    normalized = " ".join(question.lower().split())
    for capability, patterns in _CAPABILITY_PATTERNS:
        if any(re.search(pattern, normalized) for pattern in patterns):
            return capability
    return "clinical_medication_evidence"


def required_jurisdiction_for_question(
    question: str, capability: SourceCapability
) -> str | None:
    """Establish Nigeria only when a regulatory query explicitly identifies it."""

    if capability != "regulatory_product_status":
        return None
    normalized = " ".join(question.casefold().split())
    nigeria_identified = re.search(r"\b(?:nigeria|nigerian|nafdac)\b", normalized)
    other_jurisdiction_identified = re.search(
        r"\b(?:in|for|within)\s+(?:the\s+)?"
        r"(?:ghana|kenya|south africa|united kingdom|uk|britain|"
        r"united states|usa|canada)\b",
        normalized,
    )
    if nigeria_identified and other_jurisdiction_identified:
        return None
    if nigeria_identified:
        return "Nigeria"
    return None
