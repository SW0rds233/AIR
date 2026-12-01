import pytest

from src.publication.references import citation_eligible, format_reference
from src.research.evidence import classify_source


def official(kind="policy"):
    return {"title": "关于渔业发展的指导意见", "authors": "农业农村部", "year": "2026",
            "publisher": "农业农村部", "publication_type": kind, "publication_status": "published",
            "publication_verified_by": "official-document", "accessed_date": "2026-12-01",
            "publication_source_url": "https://www.moa.gov.cn/document/123.html",
            "url": "https://www.moa.gov.cn/document/123.html", "venue": "农业农村部"}


@pytest.mark.parametrize("kind,source_kind,code", [
    ("policy", "report", "EB/OL"), ("statistical-release", "dataset", "R/OL"),
    ("dataset", "dataset", "DS/OL"), ("standard", "standard", "S/OL"),
])
def test_verified_primary_documents_are_citable_without_fabricated_peer_review(kind, source_kind, code):
    row = official(kind)
    assert citation_eligible(row)
    assert f"[{code}]" in format_reference(row)
    classified = classify_source(row)
    assert classified.source_kind.value == source_kind
    assert not classified.peer_reviewed
    assert classified.support.value == "insufficient"
    assert citation_eligible(classified.model_dump(mode="json"))


@pytest.mark.parametrize("changes", [
    {"publication_verified_by": ""}, {"publication_status": "unknown"},
    {"publication_source_url": "https://moa.gov.cn.example.com/document"},
    {"publication_source_url": "https://moa.gov.cn@evil.example/document"},
    {"publication_source_url": ""}, {"accessed_date": ""}, {"publisher": ""},
])
def test_official_identity_does_not_bypass_metadata_verification(changes):
    assert not citation_eligible({**official(), **changes})


def test_venue_and_doi_alone_do_not_assert_journal_or_peer_review():
    item = classify_source({"title": "Information bulletin", "venue": "Some organization", "doi": "10.1234/example"})
    assert item.source_kind.value == "other" and not item.peer_reviewed
