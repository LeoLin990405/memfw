"""Read-only HTTP search and related perform one configuration read per request."""

import pytest

import scripts.memfw_readonly_service as service
from memfw.core.repository import Repository
from tests.test_readonly_service import build_related, seed_vault


@pytest.mark.parametrize("entry", ["v3-search", "related-edges", "related-search"])
def test_http_reads_share_config_through_evidence(tmp_path, monkeypatch, entry):
    base = seed_vault(tmp_path / "vault")
    repo = Repository(base)
    repo.configure({**repo.read_config(), "legacy_privacy_default": "public"})
    related = build_related(base) if entry == "related-edges" else None
    read = service._library._read_vault_config
    accepted = []

    def rotate(root):
        mapping = read(root)
        accepted.append(mapping)
        repo.config_path.write_bytes(b"\xff")
        return mapping

    def query():
        if entry == "v3-search":
            return service.search_vault_v3(base, "corpus", tenant="tenant-a", clearance="public")
        return service.related_vault(base, "mem-alpha", tenant="tenant-a", clearance="public",
                                     related_db=related, evidence=True)

    expected = query()
    assert expected["results"]
    with monkeypatch.context() as patch:
        patch.setattr(service._library, "_read_vault_config", rotate)
        assert query() == expected
        assert len(accepted) == 1
    with pytest.raises(service.ServiceError, match="config_error"):
        query()
