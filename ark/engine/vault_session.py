"""Open/create vault sessions.

Every phrase is a login. If no header matches, a new vault is created.
That IS deniability: a wrong phrase silently creates/opens a different empty vault.
"""

from __future__ import annotations

import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple

from ark.config import SECURITY_LEVELS, active_kdf_profiles, params_id_for_level
from ark.crypto.kdf import derive_master_key
from ark.crypto.keys import Subkeys, derive_export_key, derive_subkeys
from ark.security.keystore import (
    KeystoreAssurance,
    KeystoreCustodyError,
    get_epoch,
    get_or_create_pepper,
    keystore_assurance,
    set_epoch,
)
from ark.security.memory import zero_bytearray
from ark.utils import ensure_dir
from ark.vault import header as vault_header
from ark.vault.identity import (
    canonical_phrase,
    compute_verify_tag,
    iter_vault_dirs,
    new_vault_dir,
)

_EPOCH_NAME = "epoch.txt"
_MAX_EPOCH = 10**18


def _profile_for_level(level: str) -> Tuple[int, dict]:
    lv = (level or "normal").lower().strip()
    if lv not in SECURITY_LEVELS:
        lv = "normal"
    params_id = params_id_for_level(lv)
    return params_id, active_kdf_profiles()[params_id]


@dataclass
class ArkVaultSession:
    """Ephemeral session state for an unlocked vault."""

    phrase_bytes: bytearray
    data_dir: str
    vault_dir: str
    params_id: int
    salt: bytes
    k_master: bytearray
    subkeys: Subkeys
    export_key: bytes
    security_level: str
    keystore_state: str = "available"
    pepper_bound: bool = False
    epoch: int | None = None
    _destroyed: bool = False

    @property
    def base_dir(self) -> str:
        # Back-compat alias used by megalith call sites.
        return self.data_dir

    def destroy(self) -> None:
        if self._destroyed:
            return
        zero_bytearray(self.phrase_bytes)
        zero_bytearray(self.k_master)
        self.export_key = b""
        self.subkeys = Subkeys(enc=b"", meta=b"", log=b"")
        self._destroyed = True


def _phrase_material(phrase_buf: bytearray, pepper: bytes | None) -> bytes:
    """Mix a held pepper. None is phrase-only, and only after an explicit miss."""
    material = bytes(phrase_buf)
    if pepper is None:
        return material
    return material + pepper


def _epoch_error(detail: str) -> KeystoreCustodyError:
    probe = keystore_assurance()
    assurance = KeystoreAssurance(
        state="corrupt",
        detail=detail,
        pepper=probe.pepper,
        epoch="corrupt",
    )
    return KeystoreCustodyError(detail, assurance=assurance)


def _vault_tag(vdir: str) -> str:
    tag = os.path.basename(vdir)
    if not tag or tag in {".", ".."} or len(tag) > 256 or any(ord(ch) < 32 for ch in tag):
        raise _epoch_error("Vault tag cannot be used for epoch custody.")
    return tag


def _read_epoch_file(vdir: str) -> int | None:
    """Return the vault epoch, or None when epoch.txt is absent.

    A symlink, including a dangling one, or any non-regular file is corrupt.
    That refusal happens before any keystore write.
    """
    path = Path(vdir) / _EPOCH_NAME
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _epoch_error("Vault epoch file is corrupt. Open refused.") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise _epoch_error("Vault epoch file is corrupt. Open refused.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise _epoch_error("Vault epoch file is corrupt. Open refused.") from exc
    cap = len(str(_MAX_EPOCH))
    try:
        blob = os.read(fd, cap)
        extra = os.read(fd, 1)
    except OSError as exc:
        raise _epoch_error("Vault epoch file is corrupt. Open refused.") from exc
    finally:
        os.close(fd)
    if extra:
        raise _epoch_error("Vault epoch file is corrupt. Open refused.")
    try:
        raw = blob.decode("ascii")
    except UnicodeDecodeError as exc:
        raise _epoch_error("Vault epoch file is corrupt. Open refused.") from exc
    if not raw.isascii() or not raw.isdigit():
        raise _epoch_error("Vault epoch file is corrupt. Open refused.")
    try:
        value = int(raw)
    except ValueError as exc:
        raise _epoch_error("Vault epoch file is corrupt. Open refused.") from exc
    if value < 1 or value > _MAX_EPOCH or str(value) != raw:
        raise _epoch_error("Vault epoch file is corrupt. Open refused.")
    return value


def _discard_temp(fd: int | None, name: str | None) -> None:
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
    if name is not None:
        try:
            os.unlink(name)
        except OSError:
            pass


# Three values. Unknown until this process finishes an epoch write.
EPOCH_DIR_SYNC_UNKNOWN = "unknown (no epoch write in this process)"
EPOCH_DIR_SYNC_SYNCED = "synced"
EPOCH_DIR_SYNC_SKIPPED = "directory sync skipped"
_dir_sync_note: str = EPOCH_DIR_SYNC_UNKNOWN


def epoch_dir_sync_note() -> str:
    """Directory sync result for epoch writes in this process.

    unknown: no epoch write has finished here.
    synced: the last write synced the directory.
    directory sync skipped: the last write left epoch.txt in place and skipped that sync.
    """
    return _dir_sync_note


def _fsync_dir(vdir: str) -> None:
    """Best-effort directory sync after epoch.txt is already in place.

    Opening a directory fails on some platforms. A skip, a failed directory
    fsync, or an error while closing that descriptor does not undo the replace
    and is not a corrupt epoch.
    """
    global _dir_sync_note
    flags = os.O_RDONLY
    directory_flag = getattr(os, "O_DIRECTORY", 0)
    if directory_flag:
        flags |= directory_flag
    dir_fd = None
    skipped = False
    try:
        dir_fd = os.open(vdir, flags)
        os.fsync(dir_fd)
    except Exception:
        skipped = True
    finally:
        if dir_fd is not None:
            try:
                os.close(dir_fd)
            except OSError:
                skipped = True
    _dir_sync_note = EPOCH_DIR_SYNC_SKIPPED if skipped else EPOCH_DIR_SYNC_SYNCED


def _write_epoch_file(vdir: str, value: int) -> None:
    """Replace epoch.txt from a new file in the same directory.

    The temporary name comes from mkstemp (exclusive create, mode 0600), so a
    planted epoch.txt.tmp symlink is never opened. The file is flushed and
    fsynced before replace. A directory sync is attempted afterward and is
    best effort: if the directory cannot be opened or synced, the replaced
    epoch.txt still stands. An error before replace removes the temporary
    file and leaves an existing epoch.txt in place.
    """
    global _dir_sync_note
    _dir_sync_note = EPOCH_DIR_SYNC_UNKNOWN
    path = Path(vdir) / _EPOCH_NAME
    try:
        info = path.lstat()
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise _epoch_error("Vault epoch file is corrupt. Open refused.") from exc
    if info is not None and (stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)):
        raise _epoch_error("Vault epoch file is corrupt. Open refused.")

    fd: int | None = None
    tmp_name: str | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".epoch-", dir=vdir)
        handle = os.fdopen(fd, "w", encoding="ascii")
        fd = None
        with handle:
            handle.write(str(value))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        tmp_name = None
    except Exception as exc:
        _discard_temp(fd, tmp_name)
        if isinstance(exc, KeystoreCustodyError):
            raise
        raise _epoch_error("Vault epoch file is corrupt. Open refused.") from exc
    _fsync_dir(vdir)


def _bind_epoch(vdir: str) -> int:
    """Record epoch 1 in the keystore and in the vault. Used only when both are absent."""
    file_epoch = _read_epoch_file(vdir)
    tag = _vault_tag(vdir)
    stored = get_epoch(tag)
    if stored != 0 or file_epoch is not None:
        raise _epoch_error("Vault epoch does not match the keystore. Open refused.")
    if not set_epoch(tag, 1):
        raise _epoch_error("Device keystore did not retain the vault epoch. Open refused.")
    _write_epoch_file(vdir, 1)
    if get_epoch(tag) != 1 or _read_epoch_file(vdir) != 1:
        raise _epoch_error("Device keystore did not retain the vault epoch. Open refused.")
    return 1


def _require_epoch(vdir: str, *, allow_degraded: bool) -> int | None:
    """Return the epoch that both the vault file and the keystore hold.

    None only for an explicit degraded open of a vault that has no epoch file.
    A recorded epoch is never skipped, and a file value is never copied into
    an empty keystore.
    """
    file_epoch = _read_epoch_file(vdir)
    tag = _vault_tag(vdir)
    if allow_degraded:
        stored = get_epoch(tag, allow_degraded=True)
        if stored is None:
            if file_epoch is not None:
                raise _epoch_error(
                    "Vault epoch is recorded and the keystore cannot be read. Open refused."
                )
            return None
    else:
        stored = get_epoch(tag)
    if file_epoch is None and stored == 0:
        return _bind_epoch(vdir)
    if file_epoch is None or stored != file_epoch:
        raise _epoch_error("Vault epoch does not match the keystore. Open refused.")
    return stored


def _match_vault(vdir: str, phrase_buf: bytearray, pepper: bytes | None, profiles: dict):
    hpath = Path(vdir) / "header.bin"
    if not hpath.is_file():
        return None
    try:
        pid, salt, verify_tag = vault_header.unpack(hpath.read_bytes())
    except Exception:
        return None
    prof0 = profiles.get(pid)
    if not prof0:
        return None
    passphrase = _phrase_material(phrase_buf, pepper)
    k_master = derive_master_key(
        passphrase,
        salt,
        time_cost=prof0["time_cost"],
        memory_cost_kib=prof0["memory_cost_kib"],
        parallelism=prof0.get("parallelism", 1),
    )
    subs = derive_subkeys(k_master)
    if compute_verify_tag(subs.meta) != verify_tag:
        return None
    return pid, salt, k_master, subs, prof0


def _session_from_match(
    phrase_buf: bytearray,
    data_dir: str,
    vdir: str,
    matched,
    *,
    pepper_bound: bool,
    keystore_state: str,
    epoch: int | None,
) -> ArkVaultSession:
    pid, salt, k_master, subs, prof0 = matched
    export_key = derive_export_key(k_master)
    return ArkVaultSession(
        phrase_bytes=phrase_buf,
        data_dir=data_dir,
        vault_dir=vdir,
        params_id=pid,
        salt=salt,
        k_master=bytearray(k_master),
        subkeys=subs,
        export_key=export_key,
        security_level=prof0["name"],
        keystore_state=keystore_state,
        pepper_bound=pepper_bound,
        epoch=epoch,
    )


def open_or_create_vault(
    data_dir: str,
    phrase: str,
    security_level: str,
    *,
    allow_degraded_keystore: bool = False,
) -> ArkVaultSession:
    """Open the vault for phrase. If none exists, create a new one.

    Scans existing vault headers for a matching verification tag.
    A wrong phrase does not fail: it creates/opens a different empty vault.

    The device pepper is mixed in when the keystore holds it. A missing
    keystore raises KeystoreCustodyError unless allow_degraded_keystore
    is True. A corrupt pepper is never ignored and never replaced.

    When the keystore is available, the vault epoch in the keystore must
    match epoch.txt. A vault created without the keystore stays phrase-only
    and can be opened again after the keystore returns.
    """
    params_id, prof = _profile_for_level(security_level)
    phrase_b = canonical_phrase(phrase)
    phrase_buf = bytearray(phrase_b)
    profiles = active_kdf_profiles()

    try:
        pepper = get_or_create_pepper(allow_degraded=allow_degraded_keystore)
        if pepper is None and not allow_degraded_keystore:
            raise KeystoreCustodyError(
                "Device keystore is unavailable. Refusing to open without pepper custody.",
                assurance=keystore_assurance(),
            )
        keystore_state = "degraded" if pepper is None else "available"
        dirs = list(iter_vault_dirs(data_dir))

        if pepper is not None:
            for vdir in dirs:
                matched = _match_vault(vdir, phrase_buf, pepper, profiles)
                if matched is None:
                    continue
                epoch = _require_epoch(vdir, allow_degraded=False)
                return _session_from_match(
                    phrase_buf,
                    data_dir,
                    vdir,
                    matched,
                    pepper_bound=True,
                    keystore_state=keystore_state,
                    epoch=epoch,
                )

        for vdir in dirs:
            matched = _match_vault(vdir, phrase_buf, None, profiles)
            if matched is None:
                continue
            epoch = _require_epoch(vdir, allow_degraded=pepper is None)
            return _session_from_match(
                phrase_buf,
                data_dir,
                vdir,
                matched,
                pepper_bound=False,
                keystore_state=keystore_state,
                epoch=epoch,
            )

        vdir = new_vault_dir(data_dir)
        ensure_dir(vdir)
        ensure_dir(str(Path(vdir) / "blocks"))
        for i in range(256):
            ensure_dir(str(Path(vdir) / "blocks" / f"{i:02x}"))
        epoch = _bind_epoch(vdir) if pepper is not None else None

        salt = os.urandom(16)
        passphrase = _phrase_material(phrase_buf, pepper)
        k_master = derive_master_key(
            passphrase,
            salt,
            time_cost=prof["time_cost"],
            memory_cost_kib=prof["memory_cost_kib"],
            parallelism=prof.get("parallelism", 1),
        )
        subs = derive_subkeys(k_master)
        verify_tag = compute_verify_tag(subs.meta)
        Path(vdir, "header.bin").write_bytes(vault_header.pack(params_id, salt, verify_tag))
        export_key = derive_export_key(k_master)
        return ArkVaultSession(
            phrase_bytes=phrase_buf,
            data_dir=data_dir,
            vault_dir=vdir,
            params_id=params_id,
            salt=salt,
            k_master=bytearray(k_master),
            subkeys=subs,
            export_key=export_key,
            security_level=prof["name"],
            keystore_state=keystore_state,
            pepper_bound=pepper is not None,
            epoch=epoch,
        )
    except Exception:
        zero_bytearray(phrase_buf)
        raise
