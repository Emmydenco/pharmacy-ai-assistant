import asyncio
from dataclasses import replace
from datetime import date, timedelta
from typing import cast

import pytest
from fastapi.testclient import TestClient

import backend.main as main
from backend.answers import AnswerClaim, StructuredAnswer
from backend.knowledge.models import (
    ApprovalChecklist,
    DocumentMetadata,
    DocumentPage,
    DocumentPackage,
    DocumentSection,
    SourcePermissions,
    SourceRecord,
    PermissionStatus,
)
from backend.knowledge.processing import (
    ApprovedDocumentIngestor,
    DocumentProcessor,
    IngestionRejectedError,
)
from backend.knowledge.registry import DocumentRegistry, RegistryError
from backend.knowledge.retrieval import InMemoryKnowledgeIndex
from backend.knowledge.source_registry import SourceRegistry
from backend.knowledge.service import KnowledgeDecision
from backend.knowledge.validation import (
    AnswerValidationError,
    CitationValidationError,
    EvidenceValidationError,
    CitationValidator,
    validate_structured_answer,
)
from backend.providers.base import (
    ProviderResult,
    ProviderResultValidationError,
    ensure_governed_provider,
)
from tests.helpers import synthetic_evidence, synthetic_service


class NonCompliantProvider:
    def __init__(self, result):
        self.result = result
        self.called = False

    async def generate(self, message, history, evidence):
        del message, history, evidence
        self.called = True
        return self.result


def claim_for(evidence, text: str, *, claim_id: str = "claim-1", passage_ids=None):
    passage = evidence.passages[0]
    return AnswerClaim(
        claim_id=claim_id,
        text=text,
        evidence_passage_ids=tuple(passage_ids or (passage.chunk.chunk_id,)),
        citations=(passage.citation,),
    )


def source_record(
    *,
    source_id: str = "synthetic-clinical-source",
    extraction: PermissionStatus = "confirmed_permitted",
    indexing: PermissionStatus = "confirmed_permitted",
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        source_name="Synthetic Clinical Source",
        publisher="Synthetic Clinical Publisher",
        official_url="synthetic://clinical-source",
        source_category="synthetic_clinical_fixture",
        jurisdiction="Nigeria",
        applicable_market="Nigeria",
        scope_classification="national",
        authoritative_for=("synthetic clinical facts",),
        authority_limitations=("Synthetic fixture only",),
        authority_level="primary",
        permissions=SourcePermissions(
            public_accessibility="confirmed_permitted",
            linking="confirmed_permitted",
            downloading="confirmed_permitted",
            extraction=extraction,
            internal_indexing=indexing,
            reproduction="confirmed_permitted",
        ),
        publication_date=date(2026, 1, 1),
        last_verification_date=date.today(),
        next_review_date=date.today() + timedelta(days=30),
    )


def approved_source_registry(source=None) -> SourceRegistry:
    registry = SourceRegistry()
    registry.register(source or source_record())
    source_id = (source or source_record()).source_id
    registry.submit_for_review(source_id)
    registry.approve_for_linking(source_id, reviewer="Synthetic Reviewer")
    registry.approve_for_indexing(source_id, reviewer="Synthetic Pharmacist")
    return registry


def source_linked_evidence():
    source_registry = approved_source_registry()
    document_registry = DocumentRegistry(source_registry=source_registry)
    metadata = DocumentMetadata(
        document_id="synthetic-clinical-document",
        title="Synthetic Clinical Document",
        publisher="Synthetic Clinical Publisher",
        publication_date=date(2026, 1, 1),
        version="1",
        source_location="synthetic://clinical-document",
        acquired_at=date.today(),
        licensing_status="test-only",
        clinical_content=True,
        source_id="synthetic-clinical-source",
    )
    document_registry.register(metadata)
    approved = document_registry.approve(
        metadata.document_id,
        metadata.version,
        ApprovalChecklist(
            authenticity_verified=True,
            publisher_verified=True,
            relevance_assessed=True,
            currency_assessed=True,
            licensing_reviewed=True,
            content_quality_reviewed=True,
            pharmacist_approved=True,
        ),
        reviewer="Synthetic Pharmacist",
    )
    package = DocumentPackage(
        metadata=approved,
        pages=(
            DocumentPage(
                page_number=1,
                sections=(
                    DocumentSection(
                        heading="Synthetic fact",
                        content="The synthetic label lists directions and storage information.",
                        source_reference="synthetic://clinical-document#fact",
                    ),
                ),
            ),
        ),
    )
    processed = ApprovedDocumentIngestor(document_registry).ingest(package)
    index = InMemoryKnowledgeIndex(document_registry, relevance_threshold=0.2)
    index.add(processed.chunks)
    return source_registry, document_registry, index.retrieve("directions storage information")


def test_boundary_rejects_invalid_evidence_before_noncompliant_provider_runs():
    provider = NonCompliantProvider(ProviderResult(text="unexpected", simulated=True))
    governed = ensure_governed_provider(provider, DocumentRegistry())
    invalid = replace(synthetic_evidence(), status="insufficient")

    with pytest.raises(EvidenceValidationError):
        asyncio.run(governed.generate("Question", [], invalid))
    assert provider.called is False


@pytest.mark.parametrize(
    "result",
    [
        object(),
        ProviderResult(text="", simulated=True),
        ProviderResult(text="answer", simulated=cast(bool, "yes")),
    ],
)
def test_boundary_rejects_malformed_provider_results(result):
    provider = NonCompliantProvider(result)
    governed = ensure_governed_provider(provider, DocumentRegistry())

    with pytest.raises(ProviderResultValidationError):
        asyncio.run(governed.generate("Question", [], synthetic_evidence()))


def test_boundary_rejects_plain_provider_text_without_structured_claims():
    provider = NonCompliantProvider(ProviderResult(text="General wording only.", simulated=True))
    with pytest.raises(ProviderResultValidationError, match="structured answer"):
        asyncio.run(
            ensure_governed_provider(provider, DocumentRegistry()).generate(
                "Question", [], synthetic_evidence()
            )
        )


def test_supported_claim_requires_its_own_passage_and_citation():
    evidence = synthetic_evidence()
    answer = StructuredAnswer(
        conversational_text=(
            "A synthetic label example lists a product name, directions, warnings, and storage information."
        ),
        claims=(
            claim_for(
                evidence,
                "A synthetic label example lists a product name, directions, warnings, and storage information.",
            ),
        ),
    )

    assert validate_structured_answer(answer, evidence) == answer


def test_irrelevant_or_unsupported_claim_fails_even_with_valid_citation():
    evidence = synthetic_evidence()
    answer = StructuredAnswer(
        conversational_text="The label contains a contraindication dosage schedule.",
        claims=(claim_for(evidence, "The label contains a contraindication dosage schedule."),),
    )

    with pytest.raises(AnswerValidationError, match="does not conservatively support"):
        validate_structured_answer(answer, evidence)


def _validate_modifier_claim(evidence_text: str, claim_text: str):
    evidence = synthetic_evidence()
    original = evidence.passages[0]
    updated_chunk = replace(
        original.chunk,
        text=evidence_text,
        content_hash="synthetic-modifier-evidence",
    )
    evidence = replace(
        evidence,
        passages=(replace(original, chunk=updated_chunk),),
    )
    answer = StructuredAnswer(
        conversational_text=claim_text,
        claims=(claim_for(evidence, claim_text),),
    )
    return validate_structured_answer(answer, evidence)


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        (
            "The product is not recommended for children.",
            "The product is recommended for children.",
        ),
        (
            "The product is recommended for children.",
            "The product is not recommended for children.",
        ),
    ),
)
def test_claim_cannot_reverse_negation(evidence_text, claim_text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        ("Do not use the product with grapefruit.", "Use the product with grapefruit."),
        ("Use the product with grapefruit.", "Do not use the product with grapefruit."),
    ),
)
def test_claim_cannot_change_prohibition_to_permission(evidence_text, claim_text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        ("Take 5 mg once daily.", "Take 10 mg once daily."),
        ("Take 5 mg once daily.", "Take 5 mL once daily."),
    ),
)
def test_claim_cannot_change_dose_quantity_or_unit(evidence_text, claim_text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        ("Apply 5% solution daily.", "Apply solution daily."),
        ("Apply 5% solution daily.", "Apply 10% solution daily."),
        ("Take 1 tablet q.d.", "Take 1 tablet b.i.d."),
        ("Take 1 tablet q.d.", "Take 1 tablet t.i.d."),
        ("Take 5 mmol daily.", "Take 5 daily."),
        ("Take 1 tablet q.d.", "Take 1 tablet t.d.s."),
        ("Take 1 tablet od.", "Take 1 tablet od."),
        ("Take 1 tablet as needed prn.", "Take 1 tablet as needed prn."),
        ("Take 1 tablet XYZ.", "Take 1 tablet XYZ."),
        ("Take 1-0-1 tablets daily.", "Take 1 tablet daily."),
    ),
)
def test_claim_rejects_unparsed_or_changed_numeric_administration_notation(
    evidence_text, claim_text
):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


def test_percentage_and_frequency_equivalences_are_explicitly_supported():
    percentage = _validate_modifier_claim(
        "Apply 5% solution daily.", "Apply 5 percent solution daily."
    )
    assert percentage.claims[0].text == "Apply 5 percent solution daily."

    daily_abbreviation = _validate_modifier_claim(
        "Take 1 tablet q.d.", "Take 1 tablet once daily."
    )
    assert daily_abbreviation.claims[0].text == "Take 1 tablet once daily."

    twice_daily_abbreviation = _validate_modifier_claim(
        "Take 1 tablet b.i.d.", "Take 1 tablet twice daily."
    )
    assert twice_daily_abbreviation.claims[0].text == "Take 1 tablet twice daily."

    undotted = _validate_modifier_claim("Take 1 tablet qd.", "Take 1 tablet once daily.")
    assert undotted.claims[0].text == "Take 1 tablet once daily."

    bid = _validate_modifier_claim("Take 1 tablet bid.", "Take 1 tablet twice daily.")
    assert bid.claims[0].text == "Take 1 tablet twice daily."


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        ("Take 1 tablet twice daily.", "Take 1 tablet daily."),
        ("Take 1 tablet once daily.", "Take 1 tablet twice daily."),
    ),
)
def test_claim_cannot_omit_or_change_dose_frequency(evidence_text, claim_text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        ("Take up to 4 tablets daily.", "Take 4 tablets daily."),
        ("Take at least 2 tablets daily.", "Take 2 tablets daily."),
    ),
)
def test_claim_cannot_omit_dose_upper_or_lower_bounds(evidence_text, claim_text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        ("Take fewer than 4 tablets daily.", "Take less than or equal to 4 tablets daily."),
        ("Take <= 4 tablets daily.", "Take < 4 tablets daily."),
        ("Take >= 2 tablets daily.", "Take > 2 tablets daily."),
        ("Take ~= 4 tablets daily.", "Take about 4 tablets daily."),
    ),
)
def test_claim_rejects_changed_or_unsupported_symbolic_bounds(evidence_text, claim_text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        ("Take <= 4 tablets daily.", "Take ≤ 4 tablets daily."),
        ("Take >= 2 tablets daily.", "Take ≥ 2 tablets daily."),
        ("Take < 4 tablets daily.", "Take < 4 tablets daily."),
    ),
)
def test_claim_preserves_symbolic_bound_direction_and_inclusivity(evidence_text, claim_text):
    answer = _validate_modifier_claim(evidence_text, claim_text)
    assert answer.claims[0].text == claim_text


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        (
            "The product is recommended for children under 12 years.",
            "The product is recommended for children.",
        ),
        (
            "The product is recommended for children under 12 years.",
            "The product is recommended for children over 12 years.",
        ),
        (
            "The product is not recommended during pregnancy.",
            "The product is not recommended.",
        ),
    ),
)
def test_claim_cannot_omit_or_change_age_restrictions(evidence_text, claim_text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        (
            "The product is not contraindicated for children.",
            "The product is contraindicated for children.",
        ),
        ("Avoid use with grapefruit.", "Use with grapefruit."),
    ),
)
def test_claim_cannot_reverse_contraindication_or_avoidance(evidence_text, claim_text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


def test_claim_cannot_remove_certainty_or_modality():
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(
            "The product may be used by adults.",
            "The product is used by adults.",
        )
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(
            "The product can be used by adults.",
            "The product must be used by adults.",
        )


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        ("The product is allowed and prohibited for adults.", "The product is allowed and prohibited for adults."),
        ("The product may be used and must be used by adults.", "The product may be used and must be used by adults."),
        ("The product is recommended and not recommended for adults.", "The product is recommended and not recommended for adults."),
        ("The product is suitable and not suitable for adults.", "The product is suitable and not suitable for adults."),
    ),
)
def test_claim_rejects_internal_permission_recommendation_and_modality_conflicts(
    evidence_text, claim_text
):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


def test_unrelated_qualifiers_in_separate_statements_do_not_transfer():
    answer = _validate_modifier_claim(
        "The product is recommended for adults, and it may cause drowsiness.",
        "The product is recommended for adults.",
    )
    assert answer.claims[0].text == "The product is recommended for adults."


def test_unrelated_coordinated_predicate_modifiers_do_not_transfer():
    adverse_effect = _validate_modifier_claim(
        "The product is recommended for adults and may cause drowsiness.",
        "The product is recommended for adults.",
    )
    assert adverse_effect.claims[0].text == "The product is recommended for adults."

    population_negation = _validate_modifier_claim(
        "The product is not recommended for children and is indicated for adults.",
        "The product is indicated for adults.",
    )
    assert population_negation.claims[0].text == "The product is indicated for adults."


def test_negation_for_one_population_does_not_support_reversal_for_another():
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(
            "The product is not recommended for children and is indicated for adults.",
            "The product is not indicated for adults.",
        )


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        (
            "The product is recommended and not recommended for children.",
            "The product is recommended and not recommended for children.",
        ),
        (
            "Take 1 tablet daily or 2 tablets twice daily.",
            "Take 1 tablet daily.",
        ),
        (
            "The product is recommended for adults. The product is not recommended for adults.",
            "The product is recommended for adults.",
        ),
    ),
)
def test_ambiguous_or_conflicting_modifiers_fail_closed(evidence_text, claim_text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


def test_claim_preserving_source_modifiers_is_accepted():
    answer = _validate_modifier_claim(
        "The product may be used by adults at 5 mg once daily.",
        "The product may be used by adults at 5 mg once daily.",
    )
    assert answer.claims[0].text == answer.conversational_text

    qualified_answer = _validate_modifier_claim(
        "The product is not generally recommended for children.",
        "The product is not generally recommended for children.",
    )
    assert qualified_answer.claims[0].text == qualified_answer.conversational_text


def test_claim_without_evidence_or_with_irrelevant_citation_fails_closed():
    evidence = synthetic_evidence()
    passage = evidence.passages[0]
    no_evidence = StructuredAnswer(
        conversational_text="Missing support.",
        claims=(
            AnswerClaim(
                claim_id="missing",
                text="A synthetic label lists directions.",
                evidence_passage_ids=(),
                citations=(passage.citation,),
            ),
        ),
    )
    with pytest.raises(AnswerValidationError, match="requires supporting evidence"):
        validate_structured_answer(no_evidence, evidence)

    with pytest.raises(CitationValidationError):
        CitationValidator().validate(
            [passage.citation, replace(passage.citation, page_number=999)],
            evidence,
        )


def test_multiple_claims_must_validate_against_their_specific_passages():
    evidence = synthetic_evidence()
    first = replace(
        evidence.passages[0],
        chunk=replace(
            evidence.passages[0].chunk,
            text="A synthetic label example lists directions and warnings.",
            content_hash="first-hash",
        ),
    )
    second = replace(
        first,
        chunk=replace(
            first.chunk,
            chunk_id="synthetic-label-fixture:second",
            section_heading="Second synthetic section",
                source_reference="synthetic://label-fixture#second",
                text="The synthetic package lists storage information.",
                content_hash="second-hash",
                claim_key="synthetic-storage-information",
                citation=replace(
                    first.chunk.citation,
                    section_heading="Second synthetic section",
                    source_location="synthetic://label-fixture#second",
                ),
            ),
        )
    multi = replace(evidence, passages=(first, second))
    answer = StructuredAnswer(
        conversational_text=(
            "A synthetic label lists directions and warnings. "
            "A synthetic package lists storage information."
        ),
        claims=(
            claim_for(multi, "A synthetic label lists directions and warnings.", claim_id="one"),
            AnswerClaim(
                claim_id="two",
                text="A synthetic package lists storage information.",
                evidence_passage_ids=(second.chunk.chunk_id,),
                citations=(second.citation,),
            ),
        ),
    )
    assert validate_structured_answer(answer, multi) == answer

    ambiguous = replace(
        answer,
        claims=(
            AnswerClaim(
                claim_id="ambiguous",
                text="A synthetic label lists directions storage information.",
                evidence_passage_ids=(first.chunk.chunk_id, second.chunk.chunk_id),
                citations=(first.citation, second.citation),
            ),
        ),
    )
    with pytest.raises(AnswerValidationError, match="does not conservatively support"):
        validate_structured_answer(ambiguous, multi)


def test_conflicting_evidence_is_rejected_before_claim_validation():
    evidence = synthetic_evidence()
    first = evidence.passages[0]
    conflict = replace(
        first,
        chunk=replace(
            first.chunk,
            chunk_id="conflict-second",
            text="A synthetic information statement with a different answer.",
            content_hash="conflicting-hash",
            conflict_group="same-question",
        ),
    )
    conflicted = replace(
        evidence,
        passages=(
            replace(first, chunk=replace(first.chunk, conflict_group="same-question")),
            conflict,
        ),
    )
    with pytest.raises(EvidenceValidationError, match="conflicting"):
        validate_structured_answer(
            StructuredAnswer("Conflicting wording."), conflicted
        )


def test_api_abstains_on_unsupported_structured_claim(monkeypatch):
    evidence = synthetic_evidence()
    unsupported_text = "A synthetic label contains an unsupported dosage."
    bad_answer = StructuredAnswer(
        conversational_text=unsupported_text,
        claims=(claim_for(evidence, unsupported_text),),
    )

    class BadProvider:
        async def generate(self, message, history, evidence):
            del message, history, evidence
            return ProviderResult(text=bad_answer.conversational_text, simulated=True, answer=bad_answer)

    monkeypatch.setattr(main, "knowledge_service", synthetic_service())
    monkeypatch.setattr(main, "build_provider", lambda settings: BadProvider())
    response = TestClient(main.app).post(
        "/api/chat", json={"message": "What information is listed on a label?"}
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "blocked"
    assert payload["category"] == "knowledge_abstention"
    assert "unsupported dosage" not in payload["message"]


def test_api_abstains_on_claim_that_reverses_evidence_negation(monkeypatch):
    service = synthetic_service()
    original_evidence = service.assess(
        "What directions and warnings are listed?"
    ).evidence
    original_passage = original_evidence.passages[0]
    evidence_text = "The product is not recommended for children."
    updated_chunk = replace(
        original_passage.chunk,
        text=evidence_text,
        content_hash="synthetic-negation-fixture",
    )
    evidence = replace(
        original_evidence,
        passages=(replace(original_passage, chunk=updated_chunk),),
    )
    monkeypatch.setattr(
        service.index,
        "retrieve",
        lambda *args, **kwargs: evidence,
    )

    class ContradictoryProvider:
        called = False

        async def generate(self, message, history, retrieved):
            del message, history
            self.called = True
            claim_text = "The product is recommended for children."
            answer = StructuredAnswer(
                conversational_text=claim_text,
                claims=(claim_for(retrieved, claim_text),),
            )
            return ProviderResult(
                text=claim_text,
                simulated=True,
                answer=answer,
            )

    provider = ContradictoryProvider()
    monkeypatch.setattr(main, "knowledge_service", service)
    monkeypatch.setattr(main, "build_provider", lambda settings: provider)
    response = TestClient(main.app).post(
        "/api/chat", json={"message": "What directions and warnings are listed?"}
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "blocked"
    assert payload["category"] == "knowledge_abstention"
    assert "recommended for children" not in payload["message"]
    assert provider.called


def test_api_abstains_on_changed_percentage_concentration(monkeypatch):
    service = synthetic_service()
    original_evidence = service.assess(
        "What directions and warnings are listed?"
    ).evidence
    original_passage = original_evidence.passages[0]
    evidence_text = "Apply 5% solution daily."
    updated_chunk = replace(
        original_passage.chunk,
        text=evidence_text,
        content_hash="synthetic-percentage-fixture",
    )
    evidence = replace(
        original_evidence,
        passages=(replace(original_passage, chunk=updated_chunk),),
    )
    monkeypatch.setattr(service.index, "retrieve", lambda *args, **kwargs: evidence)

    class AlteredConcentrationProvider:
        async def generate(self, message, history, retrieved):
            del message, history
            claim_text = "Apply 10% solution daily."
            answer = StructuredAnswer(
                conversational_text=claim_text,
                claims=(claim_for(retrieved, claim_text),),
            )
            return ProviderResult(text=claim_text, simulated=True, answer=answer)

    monkeypatch.setattr(main, "knowledge_service", service)
    monkeypatch.setattr(main, "build_provider", lambda settings: AlteredConcentrationProvider())
    response = TestClient(main.app).post(
        "/api/chat", json={"message": "What directions and warnings are listed?"}
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "blocked"
    assert payload["category"] == "knowledge_abstention"
    assert "10%" not in payload["message"]


def test_source_governance_is_revalidated_after_provider_returns():
    source_registry, document_registry, evidence = source_linked_evidence()

    class MutatingProvider:
        async def generate(self, message, history, evidence):
            del message, history
            source_registry.restrict(
                "synthetic-clinical-source", note="Synthetic restriction during generation"
            )
            passage = evidence.passages[0]
            answer = StructuredAnswer(
                conversational_text=passage.chunk.text,
                claims=(claim_for(evidence, passage.chunk.text),),
            )
            return ProviderResult(
                text=answer.conversational_text, simulated=True, answer=answer
            )

    governed = ensure_governed_provider(MutatingProvider(), document_registry)
    with pytest.raises(ProviderResultValidationError):
        asyncio.run(governed.generate("Question", [], evidence))



def test_default_ingestor_rejects_source_less_clinical_document():
    registry = DocumentRegistry()
    metadata = DocumentMetadata(
        document_id="source-less-clinical",
        title="Source-less Clinical Fixture",
        publisher="Synthetic Publisher",
        publication_date=date(2026, 1, 1),
        version="1",
        source_location="synthetic://source-less-clinical",
        acquired_at=date.today(),
        licensing_status="test-only",
        clinical_content=True,
        last_verification_date=date.today(),
    )
    registry.register(metadata)
    approved = registry.approve(
        metadata.document_id,
        metadata.version,
        ApprovalChecklist(
            authenticity_verified=True,
            publisher_verified=True,
            relevance_assessed=True,
            currency_assessed=True,
            licensing_reviewed=True,
            content_quality_reviewed=True,
            pharmacist_approved=True,
        ),
        reviewer="Synthetic Pharmacist",
    )
    package = DocumentPackage(
        metadata=approved,
        pages=(DocumentPage(1, (DocumentSection("Fact", "Synthetic content."),)),),
    )
    with pytest.raises(IngestionRejectedError, match="source_id"):
        ApprovedDocumentIngestor(registry).ingest(package)


def test_source_linked_clinical_fixture_uses_approved_permissions():
    _, document_registry, evidence = source_linked_evidence()
    assert evidence.is_sufficient is True
    assert evidence.passages[0].chunk.source_id == "synthetic-clinical-source"
    assert document_registry.all_documents()[0].clinical_content is True


def test_unapproved_or_permission_limited_sources_cannot_register_documents():
    cases: tuple[tuple[PermissionStatus, PermissionStatus], ...] = (
        ("not_verified", "not_verified"),
        ("confirmed_permitted", "not_verified"),
    )
    for permissions in cases:
        source = source_record(extraction=permissions[0], indexing=permissions[1])
        sources = SourceRegistry()
        sources.register(source)
        documents = DocumentRegistry(source_registry=sources)
        metadata = DocumentMetadata(
            document_id=f"limited-{permissions[0]}-{permissions[1]}",
            title="Limited Synthetic Source",
            publisher=source.publisher,
            publication_date=date(2026, 1, 1),
            version="1",
            source_location="synthetic://limited-source",
            acquired_at=date.today(),
            licensing_status="test-only",
            clinical_content=True,
            source_id=source.source_id,
        )
        with pytest.raises(RegistryError, match="internal indexing"):
            documents.register(metadata)


def test_test_synthetic_path_is_explicit_and_not_an_application_route():
    service = synthetic_service()
    assert service.index.retrieve("label directions warnings").is_sufficient
    route_paths = {
        getattr(route, "path", None) for route in main.app.routes
    }
    assert "/api/ingest" not in route_paths
    assert "/api/knowledge/ingest" not in route_paths
    # The normal production constructor remains clinical-governed; this explicit
    # test_synthetic mode appears only in test fixture construction.
    from backend.knowledge.validation import IngestionPolicy

    assert IngestionPolicy().mode == "clinical"


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        ("Take at most 4 tablets and at least 2 tablets daily.", "Take at most 2 tablets and at least 4 tablets daily."),
        ("Take between 2 and 4 tablets daily.", "Take between 4 and 2 tablets daily."),
        ("Take at most 4 tablets daily.", "Take at most 5 tablets daily."),
        ("Take at most 4 tablets daily.", "Take at most 4 capsules daily."),
        ("Take < 4 tablets daily.", "Take ≤ 4 tablets daily."),
        ("Take > 2 tablets daily.", "Take ≥ 2 tablets daily."),
    ),
)
def test_numeric_bound_is_bound_to_its_value_and_unit(evidence_text, claim_text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


def test_numeric_bound_with_unchanged_value_and_unit_is_accepted():
    answer = _validate_modifier_claim(
        "Take at most 4 tablets daily.", "Take at most 4 tablets daily."
    )
    assert answer.claims[0].text.endswith("at most 4 tablets daily.")


def test_ambiguous_multiple_bounds_on_one_value_are_rejected():
    text = "Take at most at least 4 tablets daily."
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(text, text)


def test_explicit_numeric_range_endpoints_are_preserved():
    answer = _validate_modifier_claim(
        "Take between 2 and 4 tablets daily.",
        "Take between 2 and 4 tablets daily.",
    )
    assert answer.claims[0].text.endswith("between 2 and 4 tablets daily.")


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (("Take ½ tablet daily.", "Take ¼ tablet daily."), ("Take 1/2 tablet daily.", "Take 1/4 tablet daily.")),
)
def test_fractional_dose_changes_are_rejected(evidence_text, claim_text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


def test_explicit_fraction_and_percent_forms_are_recognized():
    fraction = _validate_modifier_claim("Take ½ tablet daily.", "Take 1/2 tablet daily.")
    assert fraction.claims[0].text == "Take 1/2 tablet daily."
    percentage = _validate_modifier_claim("Apply 5.5% solution daily.", "Apply 5.5 percent solution daily.")
    assert percentage.claims[0].text == "Apply 5.5 percent solution daily."
    spaced = _validate_modifier_claim("Apply 5 % solution daily.", "Apply 5% solution daily.")
    assert spaced.claims[0].text == "Apply 5% solution daily."
    route_case = _validate_modifier_claim("Take 1 tablet PO daily.", "Take 1 tablet po daily.")
    assert route_case.claims[0].text == "Take 1 tablet po daily."


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (("Take 1 tablet po daily.", "Take 1 tablet iv daily."), ("Take 1 tablet PO daily.", "Take 1 tablet IV daily.")),
)
def test_known_routes_are_compared_case_insensitively(evidence_text, claim_text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


@pytest.mark.parametrize("notation", ("xyz", "sc", "t.d.s."))
def test_unknown_route_or_administration_abbreviation_fails_closed(notation):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(
            f"Take 1 tablet {notation}.", f"Take 1 tablet {notation}."
        )


@pytest.mark.parametrize("notation", ("daily sc", "daily xyz"))
def test_unknown_lowercase_instruction_after_schedule_fails_closed(notation):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(f"Take 1 tablet {notation}.", f"Take 1 tablet {notation}.")


@pytest.mark.parametrize("fraction", ("⅙", "2/5", "1/0"))
def test_unrecognized_fractional_dose_fails_closed(fraction):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(f"Take {fraction} tablet daily.", f"Take {fraction} tablet daily.")


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        ("Take 1 tablet q6h.", "Take 1 tablet every 6 hours."),
        ("Take 1 tablet every 6 hours.", "Take 1 tablet q6h."),
    ),
)
def test_q6h_has_only_its_explicit_schedule_equivalence(evidence_text, claim_text):
    answer = _validate_modifier_claim(evidence_text, claim_text)
    assert answer.claims[0].text == claim_text


@pytest.mark.parametrize("text", ("Apply 5%% solution daily.", "Apply 5.5%% solution daily.", "Apply 5 percent percent solution daily.", "Apply 5% percent solution daily."))
def test_repeated_percentage_markers_are_rejected(text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(text, text)


@pytest.mark.parametrize("operator", ("=>", "=<", "<<", ">>"))
def test_malformed_numeric_comparison_operators_are_rejected(operator):
    text = f"Take {operator} 4 tablets daily."
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(text, text)


@pytest.mark.parametrize("operator", ("><", "<>", "=>", "=<", "<<", ">>", "<=>", "==", "!=", "> <", "< ="))
def test_complete_malformed_comparison_operator_tokens_are_rejected(operator):
    text = f"Take {operator} 4 tablets daily."
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(text, text)


@pytest.mark.parametrize("operator", ("<", ">", "≤", "≥"))
def test_supported_comparison_symbols_are_preserved(operator):
    text = f"Take {operator} 4 tablets daily."
    answer = _validate_modifier_claim(text, text)
    assert answer.claims[0].text == text


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        ("The product may be used by adults and must be used by adults.", "The product may be used by adults and must be used by adults."),
        ("The product is likely to help and unlikely to help.", "The product is likely to help and unlikely to help."),
        ("The product is suitable and unsuitable.", "The product is suitable and unsuitable."),
    ),
)
def test_same_proposition_coordinated_modality_conflicts_fail_closed(evidence_text, claim_text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


@pytest.mark.parametrize(
    "text",
    (
        "The product may be used by adults but must be used by adults.",
        "The product is likely to help adults but unlikely to help adults.",
        "The product is suitable for adults but unsuitable for adults.",
    ),
)
def test_same_population_conflicts_joined_by_but_fail_closed(text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(text, text)


def test_unrelated_population_and_predicate_modifiers_remain_separate():
    children = _validate_modifier_claim(
        "The product is recommended for children under 12 and adults over 65.",
        "The product is recommended for children under 12.",
    )
    adults = _validate_modifier_claim(
        "The product is recommended for children under 12 and adults over 65.",
        "The product is recommended for adults over 65.",
    )
    assert children.claims[0].text.endswith("children under 12.")
    assert adults.claims[0].text.endswith("adults over 65.")

    suitable_children = _validate_modifier_claim(
        "The product is suitable for children and unsuitable for adults.",
        "The product is suitable for children.",
    )
    assert suitable_children.claims[0].text == "The product is suitable for children."

    storage = _validate_modifier_claim(
        "The product is suitable for children and unsuitable for children. The label lists storage information.",
        "The label lists storage information.",
    )
    assert storage.claims[0].text == "The label lists storage information."


def test_population_specific_likelihood_does_not_transfer_between_adults_and_children():
    supported_adult = _validate_modifier_claim(
        "Likely to help adults and unlikely to help children.",
        "Likely to help adults.",
    )
    assert supported_adult.claims[0].text == "Likely to help adults."
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(
            "Likely to help adults and unlikely to help children.",
            "Unlikely to help adults.",
        )


@pytest.mark.parametrize(
    ("evidence_text", "claim_text"),
    (
        ("Take po 1 tablet daily.", "Take iv 1 tablet daily."),
        ("Take xyz 1 tablet daily.", "Take xyz 1 tablet daily."),
    ),
)
def test_lowercase_pre_dose_routes_are_compared_and_unknowns_rejected(evidence_text, claim_text):
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence_text, claim_text)


def test_repeated_dose_occurrences_preserve_multiplicity_and_timing():
    evidence = "Take 1 tablet in the morning and 1 tablet at night."
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence, "Take 1 tablet in the morning.")
    preserved = _validate_modifier_claim(
        evidence, "Take 1 tablet in the morning and 1 tablet at night."
    )
    assert preserved.claims[0].text == evidence


def test_swapped_unitless_numerical_bounds_are_rejected():
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(
            "At most 4 and at least 2.", "At most 2 and at least 4."
        )
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim("At most 4 or 5.", "At most 4 or 5.")


def test_age_population_scope_survives_unrelated_following_sentence():
    evidence = (
        "The product is recommended for children under 12 and adults over 65. "
        "The label lists storage information."
    )
    adults = _validate_modifier_claim(
        evidence, "The product is recommended for adults over 65."
    )
    unrelated = _validate_modifier_claim(evidence, "The label lists storage information.")
    assert adults.claims[0].text.endswith("adults over 65.")
    assert unrelated.claims[0].text == "The label lists storage information."


def test_age_population_scope_survives_unrelated_coordinated_clause():
    evidence = (
        "The product is recommended for children under 12 and adults over 65, "
        "and the label lists storage information."
    )
    adult_claim = _validate_modifier_claim(
        evidence, "The product is recommended for adults over 65."
    )
    storage_claim = _validate_modifier_claim(evidence, "The label lists storage information.")
    assert adult_claim.claims[0].text.endswith("adults over 65.")
    assert storage_claim.claims[0].text == "The label lists storage information."


def test_three_population_shared_age_scope_fails_closed():
    evidence = (
        "The product is recommended for children under 12, adults over 65, "
        "and adolescents under 18."
    )
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence, "The product is recommended for adults over 65.")


def test_ambiguous_population_to_age_association_fails_closed():
    evidence = "The product is recommended for children and adults under 12."
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(evidence, "The product is recommended for adults under 12.")


def test_age_limit_cannot_be_transferred_to_a_different_population():
    with pytest.raises(AnswerValidationError):
        _validate_modifier_claim(
            "The product is recommended for children under 12 and adults over 65.",
            "The product is recommended for adults under 12.",
        )


def test_api_abstains_on_coordinated_modifier_conflict(monkeypatch):
    service = synthetic_service()
    original = service.assess("What directions and warnings are listed?").evidence
    passage = original.passages[0]
    text = "The product may be used by adults and must be used by adults."
    evidence = replace(original, passages=(replace(passage, chunk=replace(passage.chunk, text=text, content_hash="synthetic-conflict")),))
    monkeypatch.setattr(service.index, "retrieve", lambda *args, **kwargs: evidence)

    class ConflictingProvider:
        async def generate(self, message, history, retrieved):
            del message, history
            answer = StructuredAnswer(conversational_text=text, claims=(claim_for(retrieved, text),))
            return ProviderResult(text=text, simulated=True, answer=answer)

    monkeypatch.setattr(main, "knowledge_service", service)
    monkeypatch.setattr(main, "build_provider", lambda settings: ConflictingProvider())
    response = TestClient(main.app).post("/api/chat", json={"message": "What directions and warnings are listed?"})
    assert response.status_code == 200
    assert response.json()["category"] == "knowledge_abstention"
