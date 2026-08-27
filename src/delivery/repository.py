"""Per-session persistence for delivery artifacts and Jira mappings.

Storage is delegated to :class:`~src.sessions.store.SessionStore`, so the
backlog and its Jira mapping follow the session wherever it lives.
"""
from __future__ import annotations

import copy
from typing import Any

from src.delivery.models import validate_package
from src.sessions.store import SessionStore

PACKAGE = "delivery.json"
JIRA_MAPPING = "jira-mapping.json"


class DeliveryNotFound(KeyError):
    """Raised when stories have not been generated for a session."""


class DeliveryRepository:
    def __init__(self, store: SessionStore) -> None:
        self.store = store

    def exists(self, session_id: str) -> bool:
        return self.store.read_session_json(session_id, PACKAGE) is not None

    def load(self, session_id: str) -> dict[str, Any]:
        package = self.store.read_session_json(session_id, PACKAGE)
        if package is None:
            raise DeliveryNotFound(f"no delivery package for session {session_id!r}")
        validate_package(package)
        return package

    def save(self, session_id: str, package: dict[str, Any]) -> dict[str, Any]:
        package = copy.deepcopy(package)
        validate_package(package)
        previous_revision = 0
        stored = self.store.read_session_json(session_id, PACKAGE)
        if isinstance(stored, dict):
            try:
                previous_revision = int(stored.get("revision", 0))
            except (TypeError, ValueError):
                previous_revision = 0
        package["revision"] = previous_revision + 1
        self.store.write_session_json(session_id, PACKAGE, package)
        return package

    def load_jira_mapping(self, session_id: str) -> dict[str, Any]:
        doc = self.store.read_session_json(session_id, JIRA_MAPPING)
        if not isinstance(doc, dict) or not isinstance(doc.get("issues"), dict):
            return {"version": 1, "issues": {}}
        return doc

    def save_jira_mapping(self, session_id: str, mapping: dict[str, Any]) -> None:
        if not isinstance(mapping, dict) or not isinstance(mapping.get("issues"), dict):
            raise ValueError("invalid Jira mapping")
        self.store.write_session_json(session_id, JIRA_MAPPING, mapping)
