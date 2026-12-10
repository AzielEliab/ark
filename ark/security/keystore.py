"""OS keystore custody for the device pepper and per-vault epochs.

Protected reads and writes fail closed when the keystore is missing or a
stored value is corrupt. They do not return an empty pepper, an epoch of
zero, or a false success in those cases.

Callers that accept a missing keystore pass allow_degraded=True. That
result is explicit (None or False) and the probe still refuses. A corrupt
stored pepper or epoch is never ignored, replaced, or lowered.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass

from ark.config import APP_NAME
from ark.errors import ArkError

_MAX_EPOCH = 10**18
_MISSING_DETAIL = "Device keystore is unavailable. Pepper and epoch operations refuse."
_PEPPER_CORRUPT = "Stored device pepper is corrupt. It will not be replaced or ignored."
_EPOCH_CORRUPT = "Stored epoch is corrupt. It will not be treated as zero."
_EPOCH_LOWER = "Refusing to lower the stored epoch."
_PEPPER_UNSTORED = "Device keystore did not retain the pepper. Refusing to use an unstored pepper."
_EPOCH_UNSTORED = "Device keystore did not retain the epoch. Refusing to report it as stored."


@dataclass(frozen=True)
class KeystoreAssurance:
    """Explicit custody state. Call refuse() to reject anything except available.

    state:
      available — the keystore can be read. A pepper may still be absent.
      missing — the keystore cannot be used.
      corrupt — a stored pepper or epoch is present and not trustworthy.
      degraded — a caller label for an accepted miss. The probe itself never
      returns this; keystore_assurance() stays missing or corrupt, so refuse()
      still rejects it.
    """

    state: str
    detail: str
    pepper: str
    epoch: str

    @property
    def protected(self) -> bool:
        return self.state == "available"

    def refuse(self) -> None:
        """Refuse degraded, missing, or corrupt custody."""
        if self.state == "available":
            return
        raise KeystoreCustodyError(
            f"Refusing keystore custody ({self.state}). {self.detail}",
            assurance=self,
        )


class KeystoreCustodyError(ArkError):
    """Required pepper or epoch custody is missing, corrupt, or refused."""

    def __init__(self, message: str, *, assurance: KeystoreAssurance) -> None:
        super().__init__(message)
        self.assurance = assurance


def _service() -> str:
    return f"{APP_NAME}_KEYSTORE"


def _name(key: str) -> str:
    return f"{APP_NAME}:{key}"


def _missing_assurance(detail: str = _MISSING_DETAIL) -> KeystoreAssurance:
    return KeystoreAssurance(
        state="missing",
        detail=detail,
        pepper="unavailable",
        epoch="unavailable",
    )


def _corrupt_assurance(detail: str, *, pepper: str, epoch: str) -> KeystoreAssurance:
    return KeystoreAssurance(
        state="corrupt",
        detail=detail,
        pepper=pepper,
        epoch=epoch,
    )


def _load_keyring():
    try:
        import keyring
    except Exception as exc:
        raise KeystoreCustodyError(_MISSING_DETAIL, assurance=_missing_assurance()) from exc
    get_password = getattr(keyring, "get_password", None)
    set_password = getattr(keyring, "set_password", None)
    if not callable(get_password) or not callable(set_password):
        raise KeystoreCustodyError(_MISSING_DETAIL, assurance=_missing_assurance())
    return keyring


def keystore_assurance() -> KeystoreAssurance:
    """Read-only custody probe. Does not create or replace secrets."""
    try:
        keyring = _load_keyring()
    except KeystoreCustodyError as exc:
        return exc.assurance
    try:
        raw = keyring.get_password(_service(), _name("pepper"))
    except Exception:
        return _missing_assurance(
            "Device keystore could not be read. Pepper and epoch operations refuse."
        )
    if raw is None:
        return KeystoreAssurance(
            state="available",
            detail="Device keystore can be read. No device pepper is stored yet.",
            pepper="absent",
            epoch="unverified",
        )
    if _canonical_pepper(raw) is None:
        return _corrupt_assurance(_PEPPER_CORRUPT, pepper="corrupt", epoch="unverified")
    return KeystoreAssurance(
        state="available",
        detail="Device pepper is held in the keystore.",
        pepper="held",
        epoch="unverified",
    )


def _canonical_pepper(raw: object) -> bytes | None:
    if not isinstance(raw, str) or not raw.isascii() or len(raw) != 44:
        return None
    try:
        decoded = base64.b64decode(raw.encode("ascii"))
    except Exception:
        return None
    if len(decoded) != 32:
        return None
    if base64.b64encode(decoded).decode("ascii") != raw:
        return None
    return decoded


def _unavailable(detail: str) -> KeystoreCustodyError:
    return KeystoreCustodyError(detail, assurance=_missing_assurance(detail))


def _corrupt_pepper() -> KeystoreCustodyError:
    return KeystoreCustodyError(
        _PEPPER_CORRUPT,
        assurance=_corrupt_assurance(_PEPPER_CORRUPT, pepper="corrupt", epoch="unverified"),
    )


def _corrupt_epoch() -> KeystoreCustodyError:
    return KeystoreCustodyError(
        _EPOCH_CORRUPT,
        assurance=_corrupt_assurance(_EPOCH_CORRUPT, pepper="unverified", epoch="corrupt"),
    )


def _lower_epoch() -> KeystoreCustodyError:
    return KeystoreCustodyError(
        _EPOCH_LOWER,
        assurance=_corrupt_assurance(_EPOCH_LOWER, pepper="unverified", epoch="corrupt"),
    )


def _bad_epoch_value() -> KeystoreCustodyError:
    detail = "Epoch value was refused because it is not a non-negative integer in range."
    return KeystoreCustodyError(
        detail,
        assurance=_corrupt_assurance(detail, pepper="unverified", epoch="corrupt"),
    )


def _bad_tag() -> KeystoreCustodyError:
    detail = "Vault tag cannot be used for epoch custody."
    return KeystoreCustodyError(
        detail,
        assurance=_corrupt_assurance(detail, pepper="unverified", epoch="corrupt"),
    )


def _require_tag(vault_tag: str) -> str:
    if not isinstance(vault_tag, str) or vault_tag == "" or len(vault_tag) > 256:
        raise _bad_tag()
    if any(ord(ch) < 32 for ch in vault_tag):
        raise _bad_tag()
    return vault_tag


def _parse_stored_epoch(raw: object) -> int:
    if (
        not isinstance(raw, str)
        or not raw.isascii()
        or not raw.isdigit()
        or len(raw) > len(str(_MAX_EPOCH))
        or (len(raw) > 1 and raw.startswith("0"))
    ):
        raise _corrupt_epoch()
    value = int(raw)
    if value > _MAX_EPOCH or str(value) != raw:
        raise _corrupt_epoch()
    return value


def _require_epoch_value(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _bad_epoch_value()
    if value < 0 or value > _MAX_EPOCH:
        raise _bad_epoch_value()
    return value


def get_or_create_pepper(*, allow_degraded: bool = False) -> bytes | None:
    """Return the device pepper, creating it only when the keystore can retain it.

    Missing keystore: raises KeystoreCustodyError unless allow_degraded is True,
    in which case the return is None. None is not an empty pepper to mix in
    unless the caller has already accepted that miss.

    Corrupt stored pepper: always raises. The stored value is not replaced.
    """
    try:
        keyring = _load_keyring()
    except KeystoreCustodyError:
        if allow_degraded:
            return None
        raise
    try:
        raw = keyring.get_password(_service(), _name("pepper"))
    except Exception as exc:
        if allow_degraded:
            return None
        raise _unavailable(
            "Device keystore could not be read. Refusing pepper custody."
        ) from exc
    if raw is not None:
        parsed = _canonical_pepper(raw)
        if parsed is None:
            raise _corrupt_pepper()
        return parsed

    pepper = os.urandom(32)
    encoded = base64.b64encode(pepper).decode("ascii")
    try:
        keyring.set_password(_service(), _name("pepper"), encoded)
        stored = keyring.get_password(_service(), _name("pepper"))
    except Exception as exc:
        if allow_degraded:
            return None
        raise _unavailable(_PEPPER_UNSTORED) from exc
    if stored != encoded:
        if allow_degraded:
            return None
        raise _unavailable(_PEPPER_UNSTORED)
    return pepper


def get_epoch(vault_tag: str, *, allow_degraded: bool = False) -> int | None:
    """Return the stored epoch for a vault.

    A confirmed absence (the keystore answered and the counter is not there)
    is 0. That 0 is not used for a missing keystore or a corrupt record:
    those raise. allow_degraded=True returns None when the keystore cannot
    be read. None is not an epoch of 0.
    """
    _require_tag(vault_tag)
    try:
        keyring = _load_keyring()
    except KeystoreCustodyError:
        if allow_degraded:
            return None
        raise _unavailable("Device keystore is unavailable. Refusing to read the epoch.")
    try:
        raw = keyring.get_password(_service(), _name(f"epoch:{vault_tag}"))
    except Exception as exc:
        if allow_degraded:
            return None
        raise _unavailable(
            "Device keystore could not be read. Refusing to read the epoch."
        ) from exc
    if raw is None:
        return 0
    return _parse_stored_epoch(raw)


def set_epoch(vault_tag: str, value: int, *, allow_degraded: bool = False) -> bool:
    """Store an epoch. True only after the keystore reads the same value back.

    A missing keystore raises unless allow_degraded is True, in which case
    the return is False and nothing is written. False is not success.
    A corrupt stored epoch is not repaired. A value below the stored epoch
    is refused.
    """
    value = _require_epoch_value(value)
    _require_tag(vault_tag)
    try:
        keyring = _load_keyring()
    except KeystoreCustodyError:
        if allow_degraded:
            return False
        raise _unavailable("Device keystore is unavailable. Refusing to write the epoch.")
    key = _name(f"epoch:{vault_tag}")
    try:
        raw = keyring.get_password(_service(), key)
    except Exception as exc:
        if allow_degraded:
            return False
        raise _unavailable(
            "Device keystore could not be read. Refusing to write the epoch."
        ) from exc
    current = 0 if raw is None else _parse_stored_epoch(raw)
    if value < current:
        raise _lower_epoch()
    encoded = str(value)
    try:
        keyring.set_password(_service(), key, encoded)
        stored = keyring.get_password(_service(), key)
    except Exception as exc:
        if allow_degraded:
            return False
        raise _unavailable(_EPOCH_UNSTORED) from exc
    if stored != encoded:
        if allow_degraded:
            return False
        raise _unavailable(_EPOCH_UNSTORED)
    return True
