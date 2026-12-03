import asyncio
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

import backend.main as main
from backend.answers import AnswerClaim, StructuredAnswer
from backend.knowledge.service import required_jurisdiction_for_question
from backend.knowledge.validation import EvidenceValidationError, EvidenceValidator
from backend.providers.base import (
    ProviderResult,
    ProviderResultValidationError,
    ensure_governed_provider,
)
from backend.providers.mock import MockProvider
from tests.helpers import synthetic_service


class FixedProvider:
    def __init__(self, result):
        self.result = result
        self.called = False

    async def generate(self, message, history, evidence):
        del message, history, evidence
        self.called = True
        return self.result


def _answer_from_first_passage(evidence, *, claim_text=None, citation=None):
    passage = evidence.passages[0]
    text = claim_text or passage.chunk.text
    claim = AnswerClaim(
        claim_id="synthetic-claim-1",
        text=text,
        evidence_passage_ids=(passage.chunk.chunk_id,),
        citations=(citation or passage.citation,),
    )
    return StructuredAnswer(conversational_text=text, claims=(claim,))


def test_valid_structured_claim_is_returned_as_the_validated_user_text():
    service = synthetic_service()
    evidence = service.assess("What directions and warnings are listed?").evidence
    answer = _answer_from_first_passage(evidence)
    provider = FixedProvider(
        ProviderResult(text=answer.conversational_text, simulated=True, answer=answer)
    )

    result = asyncio.run(
        ensure_governed_provider(provider, service.registry).generate(
            evidence.query, [], evidence
        )
    )

    assert provider.called
    assert result.text == answer.claims[0].text
    assert result.answer == answer


def test_unsupported_structured_claim_is_rejected():
    service = synthetic_service()
    evidence = service.assess("What directions and warnings are listed?").evidence
    answer = _answer_from_first_passage(
        evidence, claim_text="The product has a dangerous interaction with every medicine."
    )
    provider = FixedProvider(
        ProviderResult(text=answer.conversational_text, simulated=True, answer=answer)
    )

    with pytest.raises(ProviderResultValidationError, match="failed validation"):
        asyncio.run(
            ensure_governed_provider(provider, service.registry).generate(
                evidence.query, [], evidence
            )
        )


def test_empty_claims_with_factual_prose_are_rejected():
    service = synthetic_service()
    evidence = service.assess("What directions and warnings are listed?").evidence
    answer = StructuredAnswer(
        conversational_text="This medicine is safe for everyone.", claims=()
    )
    provider = FixedProvider(
        ProviderResult(text=answer.conversational_text, simulated=True, answer=answer)
    )

    with pytest.raises(ProviderResultValidationError, match="failed validation"):
        asyncio.run(
            ensure_governed_provider(provider, service.registry).generate(
                evidence.query, [], evidence
            )
        )


def test_malformed_structured_response_is_rejected():
    service = synthetic_service()
    evidence = service.assess("What directions and warnings are listed?").evidence
    provider = FixedProvider(
        ProviderResult(
            text="A malformed answer.",
            simulated=True,
            answer=StructuredAnswer("A malformed answer.", claims=(object(),)),
        )
    )

    with pytest.raises(ProviderResultValidationError, match="failed validation"):
        asyncio.run(
            ensure_governed_provider(provider, service.registry).generate(
                evidence.query, [], evidence
            )
        )


def test_provider_citation_not_in_retrieved_evidence_is_rejected():
    service = synthetic_service()
    evidence = service.assess("What directions and warnings are listed?").evidence
    bad_citation = replace(evidence.passages[0].citation, page_number=99)
    answer = _answer_from_first_passage(evidence, citation=bad_citation)
    provider = FixedProvider(
        ProviderResult(text=answer.conversational_text, simulated=True, answer=answer)
    )

    with pytest.raises(ProviderResultValidationError, match="failed validation"):
        asyncio.run(
            ensure_governed_provider(provider, service.registry).generate(
                evidence.query, [], evidence
            )
        )


def test_api_abstains_when_provider_returns_unstructured_medication_prose(monkeypatch):
    service = synthetic_service()
    provider = FixedProvider(
        ProviderResult(
            text="This medicine is safe to use with every other medicine.",
            simulated=True,
        )
    )
    monkeypatch.setattr(main, "knowledge_service", service)
    monkeypatch.setattr(main, "build_provider", lambda settings: provider)

    response = TestClient(main.app).post(
        "/api/chat", json={"message": "What directions and warnings are listed?"}
    )

    assert response.status_code == 200
    assert response.json()["status"] == "blocked"
    assert response.json()["category"] == "knowledge_abstention"
    assert "safe to use" not in response.json()["message"]
    assert "[SIMULATED MOCK RESPONSE]" not in response.json()["message"]
    assert provider.called


def test_mock_marker_is_added_after_validation_without_changing_claim_or_citation(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    service = synthetic_service()
    monkeypatch.setattr(main, "knowledge_service", service)

    class CapturingMockProvider:
        result = None

        async def generate(self, message, history, evidence):
            self.result = await MockProvider(service.registry).generate(
                message, history, evidence
            )
            return self.result

    provider = CapturingMockProvider()
    monkeypatch.setattr(main, "build_provider", lambda settings: provider)
    response = TestClient(main.app).post(
        "/api/chat", json={"message": "What directions and warnings are listed?"}
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["simulated"] is True
    assert payload["message"] == f"[SIMULATED MOCK RESPONSE] {provider.result.text}"
    assert provider.result.answer.claims[0].text == provider.result.text
    assert provider.result.answer.claims[0].citations == (
        service.assess("What directions and warnings are listed?").evidence.passages[0].citation,
    )
    assert "[SIMULATED MOCK RESPONSE]" not in provider.result.answer.claims[0].text
    assert "[SIMULATED MOCK RESPONSE]" not in str(
        provider.result.answer.claims[0].citations[0]
    )


def test_hosted_response_does_not_receive_mock_marker(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "cloudflare")
    service = synthetic_service()
    evidence = service.assess("What directions and warnings are listed?").evidence
    answer = _answer_from_first_passage(evidence)
    provider = FixedProvider(
        ProviderResult(text=answer.conversational_text, simulated=False, answer=answer)
    )
    monkeypatch.setattr(main, "knowledge_service", service)
    monkeypatch.setattr(main, "build_provider", lambda settings: provider)

    response = TestClient(main.app).post(
        "/api/chat", json={"message": "What directions and warnings are listed?"}
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["simulated"] is False
    assert payload["message"] == answer.claims[0].text
    assert "[SIMULATED MOCK RESPONSE]" not in payload["message"]


def test_nigerian_regulatory_request_accepts_only_nigerian_authoritative_source():
    query = "Is this synthetic product name registered with NAFDAC in Nigeria?"
    nigerian = synthetic_service(capability="regulatory_product_status")
    assert nigerian.assess(query).can_answer
    assert nigerian.assess(query).evidence.required_jurisdiction == "Nigeria"

    foreign = synthetic_service(
        capability="regulatory_product_status",
        jurisdiction="Ghana",
        applicable_market="Ghana",
    )
    assert foreign.assess(query).can_answer is False


def test_regulatory_capability_without_jurisdiction_authority_is_not_enough():
    service = synthetic_service(
        capability="regulatory_product_status",
        authoritative_for=("synthetic test fixture",),
    )
    decision = service.assess(
        "Is this synthetic product name registered with NAFDAC in Nigeria?"
    )
    assert decision.can_answer is False


def test_jurisdiction_mismatch_and_missing_required_jurisdiction_abstain():
    service = synthetic_service(capability="regulatory_product_status")
    query = "Is this synthetic product name registered with NAFDAC in Nigeria?"
    mismatch = service.index.retrieve(
        query,
        required_capability="regulatory_product_status",
        jurisdiction="Ghana",
    )
    assert mismatch.is_sufficient is False
    assert mismatch.required_jurisdiction == "Ghana"

    missing = service.assess("Is this synthetic product name registered?")
    assert missing.can_answer is False
    assert missing.evidence.abstention_reason == "required_jurisdiction_not_established"
    conflicting = service.assess(
        "Is this product registered by NAFDAC for use in Ghana?"
    )
    assert conflicting.can_answer is False
    assert required_jurisdiction_for_question(
        "Is this synthetic product name registered?", "regulatory_product_status"
    ) is None


def test_evidence_validation_rejects_regulatory_bundle_without_jurisdiction():
    service = synthetic_service(capability="regulatory_product_status")
    evidence = service.assess(
        "Is this synthetic product name registered with NAFDAC in Nigeria?"
    ).evidence
    assert evidence.is_sufficient

    with pytest.raises(EvidenceValidationError, match="requires an established jurisdiction"):
        EvidenceValidator(registry=service.registry).validate(
            replace(evidence, required_jurisdiction=None)
        )


def test_ordinary_clinical_question_is_not_assigned_nigerian_regulatory_scope():
    service = synthetic_service()
    decision = service.assess("What directions and warnings are listed?")
    assert decision.can_answer
    assert decision.evidence.required_capability == "clinical_medication_evidence"
    assert decision.evidence.required_jurisdiction is None

