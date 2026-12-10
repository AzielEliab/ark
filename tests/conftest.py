"""Tests use tiny Argon2id and a tmp data dir. Never 256–1024 MiB.

An in-memory keystore stands in for the OS keyring so vault tests keep
pepper custody. A test that needs a missing keystore replaces it.
"""

from __future__ import annotations

import os
import sys
import types

import pytest

os.environ["ARK_TEST_KDF"] = "1"


class MemoryKeyring:
    """Process-local keystore. get/set only; nothing is written to disk."""

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password


@pytest.fixture(autouse=True)
def memory_keyring(monkeypatch: pytest.MonkeyPatch) -> MemoryKeyring:
    ring = MemoryKeyring()
    module = types.ModuleType("keyring")
    module.get_password = ring.get_password
    module.set_password = ring.set_password
    monkeypatch.setitem(sys.modules, "keyring", module)
    return ring
