"""A clearly labelled, no-network provider for interface testing."""

from backend.knowledge.models import EvidenceBundle
from backend.knowledge.registry import DocumentRegistry
from backend.knowledge.validation import validate_evidence_bundle
from backend.answers import AnswerClaim, StructuredAnswer
from backend.providers.base import ProviderResult
from backend.schemas import HistoryMessage


class MockProvider:
    """Return a simulated response grounded in the approved evidence bundle."""

    def __init__(self, registry: DocumentRegistry | None = None) -> None:
        self.registry = registry

    async def generate(
        self,
        message: str,
        history: list[HistoryMessage],
        evidence: EvidenceBundle,
    ) -> ProviderResult:
        del history
        validate_evidence_bundle(evidence, registry=self.registry)
        del message
        passage = evidence.passages[0]
        text = passage.chunk.text.strip()
        answer = StructuredAnswer(
            conversational_text=text,
            claims=(
                AnswerClaim(
                    claim_id="mock-evidence-1",
                    text=text,
                    evidence_passage_ids=(passage.chunk.chunk_id,),
                    citations=(passage.citation,),
                ),
            ),
        )
        return ProviderResult(text=text, simulated=True, answer=answer)
