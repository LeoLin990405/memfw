"""``memory_get``, ``memory_remember``, ``memory_related`` and ``memory_status``."""

from __future__ import annotations

from typing import Any

from memfw.mcp.base import GatewayBase


class MemoryTools(GatewayBase):
    """Single-memory tools and the vault summary (built by the Runtime)."""

    def get(self, memory_id: str) -> dict[str, Any]:
        vault_yaml = self.runtime.vault_yaml_snapshot()
        repository = self.runtime.open_repository(vault_yaml=vault_yaml)
        document = repository.get(memory_id)
        self.runtime.require_visible(document, vault_yaml=vault_yaml)
        return {
            "id": document.id,
            "title": document.title,
            "body": document.body,
            "layer": document.layer.value,
            "tier": document.tier.value,
            "type": document.type,
            "source": document.source,
            "provenance": document.provenance,
            "tags": list(document.tags),
            # So a caller can see that a causal claim is only a hypothesis.
            "epistemic": document.epistemic,
            "causal": document.causal,
            "causal_record": (
                document.causal_record.model_dump(mode="json")
                if document.causal_record is not None
                else None
            ),
            "limitations": list(document.limitations),
            "experience": (
                document.experience.model_dump(mode="json")
                if document.experience is not None
                else None
            ),
        }

    def remember(
        self,
        content: str,
        title: str = "memory",
        *,
        tags: list[str] | None = None,
        related: list[str] | None = None,
        privacy: str | None = None,
    ) -> dict[str, Any]:
        return self.runtime.remember(content, title, tags=tags, related=related, privacy=privacy)

    def related(self, memory_id: str, limit: int = 10) -> dict[str, Any]:
        return self.runtime.related(self._repo(), memory_id, limit)

    def memory_cited_by(self, kh_ref: str, limit: int = 20) -> dict[str, Any]:
        """Read the exact-note reverse citation lane; never rebuild its projection."""

        from memfw.runtime.graph import memory_cited_by as cited_by

        return cited_by(
            self._repo(),
            kh_ref,
            tenant=self.tenant,
            clearance=self.runtime.clearance,
            allowed_sources=self.allowed_sources,
            limit=limit,
        )

    def card_read(self, card_id: str) -> dict[str, Any]:
        """Read one card through the shared, permission-checking card interface."""

        from memfw.ports.privacy import REMOTE_CLEARANCE
        from memfw.runtime.cards import card_read

        return card_read(
            self._repo(),
            card_id,
            tenant=self.tenant,
            clearance=(
                REMOTE_CLEARANCE if self.runtime.clearance is None else self.runtime.clearance
            ),
            allowed_sources=self.allowed_sources,
        )

    def status(self) -> dict[str, Any]:
        return self.runtime.status(self._repo())
