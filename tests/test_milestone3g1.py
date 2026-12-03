"""Synthetic-only regression tests for capability and release governance."""

from dataclasses import replace
from datetime import date, timedelta

import pytest

from backend.knowledge.models import (
    ApprovalChecklist,
    DocumentMetadata,
    DocumentPage,
    DocumentPackage,
    DocumentSection,
    FieldApproval,
    FileApproval,
    ReleaseProvenance,
    ReleaseScopeApproval,
    SourcePermissions,
    SourceStatusSnapshot,
)
from backend.knowledge.processing import DocumentProcessor, IngestionRejectedError
from backend.knowledge.retrieval import InMemoryKnowledgeIndex
from backend.knowledge.service import required_capability_for_question
from backend.knowledge.validation import EvidenceValidationError, EvidenceValidator
from tests.helpers import synthetic_service


def test_question_routes_to_required_authority_capability():
    assert required_capability_for_question("What are the side effects?") == (
        "clinical_medication_evidence"
    )
    assert required_capability_for_question(
        "Is this product registered with NAFDAC in Nigeria?"
    ) == "regulatory_product_status"
    assert required_capability_for_question("What is the product name?") == (
        "terminology_product_identity"
    )


def test_terminology_only_source_cannot_answer_clinical_or_regulatory_questions():
    service = synthetic_service(capability="terminology_product_identity")

    clinical = service.assess("What directions and warnings are listed for the product?")
    regulatory = service.assess(
        "Is this synthetic product name registered with NAFDAC in Nigeria?"
    )

    assert clinical.can_answer is False
    assert clinical.evidence.required_capability == "clinical_medication_evidence"
    assert regulatory.can_answer is False
    assert regulatory.evidence.required_capability == "regulatory_product_status"


def test_evidence_validator_rejects_capability_mismatch_and_source_status_change():
    terminology = synthetic_service(capability="terminology_product_identity")
    evidence = terminology.index.retrieve(
        "What is the product name?",
        required_capability="terminology_product_identity",
    )
    assert evidence.is_sufficient
    tampered = replace(evidence, required_capability="clinical_medication_evidence")
    with pytest.raises(EvidenceValidationError, match="required source capability"):
        EvidenceValidator(registry=terminology.registry).validate(tampered)

    clinical = synthetic_service()
    clinical_evidence = clinical.index.retrieve(
        "What directions and warnings are listed for the product?",
        required_capability="clinical_medication_evidence",
    )
    assert clinical_evidence.is_sufficient
    clinical.registry.source_registry.restrict(
        "synthetic-label-source", note="Synthetic source-status change"
    )
    with pytest.raises(EvidenceValidationError, match="required capability"):
        EvidenceValidator(registry=clinical.registry).validate(clinical_evidence)


def _register_release_document(registry, release_number: str):
    today = date.today()
    permissions = SourcePermissions(
        public_accessibility="confirmed_permitted",
        linking="confirmed_permitted",
        downloading="confirmed_permitted",
        extraction="confirmed_permitted",
        internal_indexing="confirmed_permitted",
        reproduction="confirmed_permitted",
    )
    snapshot = SourceStatusSnapshot(
        review_status="approved_for_indexing",
        withdrawn=False,
        last_verification_date=today,
        next_review_date=today + timedelta(days=365),
        permissions=permissions,
    )
    file_approvals = (
        FileApproval(
            "products.xml",
            "approved",
            (
                FieldApproval("product_name", "approved"),
                FieldApproval("unresolved_field", "unresolved"),
            ),
        ),
        FileApproval("mapping.xml", "unresolved", ()),
    )
    scope = ReleaseScopeApproval(
        source_id="synthetic-label-source",
        dataset_name="Synthetic product identity dataset",
        trud_item_number=999,
        release_number=release_number,
        release_week=1,
        release_date=today,
        archive_filename=f"synthetic-{release_number}.zip",
        archive_sha256=("a" if release_number == "1" else "b") * 64,
        approved_capabilities=("clinical_medication_evidence",),
        files=file_approvals,
    )
    provenance = ReleaseProvenance(
        publisher="Synthetic Test Publisher",
        dataset_name="Synthetic product identity dataset",
        source_id="synthetic-label-source",
        source_capability="clinical_medication_evidence",
        jurisdiction="Nigeria",
        licence_name="Synthetic Test Licence",
        licence_url="synthetic://licence",
        required_attribution="Synthetic fixture attribution",
        trud_item_number=999,
        release_number=release_number,
        release_week=1,
        release_date=today,
        archive_filename=f"synthetic-{release_number}.zip",
        archive_sha256=("a" if release_number == "1" else "b") * 64,
        acquisition_date=today,
        verification_date=today,
        source_status_snapshot=snapshot,
        manifest_file_ids=("products.xml", "mapping.xml"),
        approved_file_ids=("products.xml",),
        approved_field_ids=("product_name",),
    )
    metadata = DocumentMetadata(
        document_id=f"synthetic-release-{release_number}",
        title=f"Synthetic Release {release_number}",
        publisher="Synthetic Test Publisher",
        publication_date=today,
        version=release_number,
        source_location="synthetic://release-fixture",
        acquired_at=today,
        licensing_status="synthetic-only",
        last_verification_date=today,
        source_id="synthetic-label-source",
        source_capability="clinical_medication_evidence",
        release_provenance=provenance,
        scope_approval=scope,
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
        ),
        reviewer="Synthetic Reviewer",
    )
    package = DocumentPackage(
        metadata=approved,
        pages=(
            DocumentPage(
                1,
                (
                    DocumentSection(
                        "Synthetic product identity",
                        "A synthetic release fixture identifies a product name and ingredient.",
                        source_reference="synthetic://release-fixture#product",
                        source_file_id="products.xml",
                        source_field_ids=("product_name",),
                    ),
                ),
            ),
        ),
    )
    return provenance, package


def test_release_ingestion_rejects_unapproved_fields_and_rollback_is_scoped():
    service = synthetic_service()
    provenance_one, package_one = _register_release_document(
        service.registry, "1"
    )
    provenance_two, package_two = _register_release_document(
        service.registry, "2"
    )
    processor = DocumentProcessor(service.registry)
    processed_one = processor.process(package_one)
    processed_two = processor.process(package_two)
    index = InMemoryKnowledgeIndex(service.registry)
    index.add(processed_one.chunks + processed_two.chunks)

    invalid_page = replace(
        package_one.pages[0],
        sections=(
            replace(
                package_one.pages[0].sections[0],
                source_field_ids=("unresolved_field",),
            ),
        ),
    )
    with pytest.raises(IngestionRejectedError, match="outside the approved"):
        processor.process(replace(package_one, pages=(invalid_page,)))

    assert len(index.release_chunk_ids(provenance_one)) == 1
    assert len(index.release_chunk_ids(provenance_two)) == 1
    assert index.rollback_release(provenance_one) == 1
    assert index.rollback_release(provenance_one) == 0
    assert index.release_chunk_ids(provenance_one) == ()
    assert len(index.release_chunk_ids(provenance_two)) == 1


def test_evidence_validation_rejects_release_provenance_outside_approval():
    service = synthetic_service()
    provenance, package = _register_release_document(service.registry, "1")
    processed = DocumentProcessor(service.registry).process(package)
    index = InMemoryKnowledgeIndex(service.registry)
    index.add(processed.chunks)
    evidence = index.retrieve(
        "synthetic release fixture product name",
        required_capability="clinical_medication_evidence",
    )
    assert evidence.is_sufficient

    chunk = evidence.passages[0].chunk
    citation = replace(chunk.citation, source_field_ids=("unresolved_field",))
    tampered_chunk = replace(
        chunk,
        citation=citation,
        source_field_ids=("unresolved_field",),
    )
    tampered = replace(
        evidence,
        passages=(replace(evidence.passages[0], chunk=tampered_chunk),),
    )
    with pytest.raises(EvidenceValidationError, match="outside its registered approval"):
        EvidenceValidator(registry=service.registry).validate(tampered)

