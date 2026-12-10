"""SEC-044: missing or corrupt keystore custody cannot silently drop protection."""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from ark.cli import main
from ark.doctor import run as doctor_run
from ark.engine import vault_session as vault_session_mod
from ark.engine.vault_session import _MAX_EPOCH, _write_epoch_file, open_or_create_vault
from ark.security.keystore import (
    KeystoreCustodyError,
    _name,
    _service,
    get_epoch,
    get_or_create_pepper,
    keystore_assurance,
    set_epoch,
)
from ark.ui import make_server


def _drop_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "keyring", None)


def _pepper_key() -> tuple[str, str]:
    return _service(), _name("pepper")


def _epoch_key(tag: str) -> tuple[str, str]:
    return _service(), _name(f"epoch:{tag}")


def test_missing_keyring_refuses_pepper_and_epoch(monkeypatch: pytest.MonkeyPatch) -> None:
    _drop_keyring(monkeypatch)
    with pytest.raises(KeystoreCustodyError) as pepper_exc:
        get_or_create_pepper()
    assert pepper_exc.value.assurance.state == "missing"
    with pytest.raises(KeystoreCustodyError) as read_exc:
        get_epoch("vault-a")
    assert read_exc.value.assurance.state == "missing"
    assert read_exc.value.assurance.epoch == "unavailable"
    with pytest.raises(KeystoreCustodyError) as write_exc:
        set_epoch("vault-a", 1)
    assert write_exc.value.assurance.state == "missing"
    assurance = keystore_assurance()
    assert assurance.state == "missing"
    assert assurance.protected is False
    with pytest.raises(KeystoreCustodyError):
        assurance.refuse()


def test_explicit_degradation_is_not_epoch_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    _drop_keyring(monkeypatch)
    assert get_or_create_pepper(allow_degraded=True) is None
    epoch = get_epoch("vault-a", allow_degraded=True)
    assert epoch is None
    assert epoch != 0
    assert set_epoch("vault-a", 4, allow_degraded=True) is False
    with pytest.raises(KeystoreCustodyError):
        keystore_assurance().refuse()


def test_corrupt_pepper_is_not_replaced(memory_keyring) -> None:
    key = _pepper_key()
    memory_keyring.store[key] = "%%%not-a-pepper%%%"
    before = dict(memory_keyring.store)
    with pytest.raises(KeystoreCustodyError) as exc:
        get_or_create_pepper()
    assert exc.value.assurance.state == "corrupt"
    assert exc.value.assurance.pepper == "corrupt"
    with pytest.raises(KeystoreCustodyError):
        get_or_create_pepper(allow_degraded=True)
    assert memory_keyring.store == before
    assurance = keystore_assurance()
    assert assurance.state == "corrupt"
    with pytest.raises(KeystoreCustodyError):
        assurance.refuse()


def test_corrupt_epoch_is_not_zero(memory_keyring) -> None:
    key = _epoch_key("vault-a")
    for raw in ("", "nope", "00", "-1", " 1"):
        memory_keyring.store[key] = raw
        with pytest.raises(KeystoreCustodyError) as exc:
            get_epoch("vault-a")
        assert exc.value.assurance.epoch == "corrupt"
        with pytest.raises(KeystoreCustodyError):
            get_epoch("vault-a", allow_degraded=True)
        with pytest.raises(KeystoreCustodyError):
            set_epoch("vault-a", 0, allow_degraded=True)
        assert memory_keyring.store[key] == raw


def test_confirmed_absence_is_zero_and_epoch_cannot_decrease(memory_keyring) -> None:
    assert get_epoch("vault-a") == 0
    assert set_epoch("vault-a", 0) is True
    assert get_epoch("vault-a") == 0
    assert set_epoch("vault-a", 4) is True
    assert get_epoch("vault-a") == 4
    assert set_epoch("vault-a", 4) is True
    with pytest.raises(KeystoreCustodyError, match="lower"):
        set_epoch("vault-a", 3)
    with pytest.raises(KeystoreCustodyError, match="lower"):
        set_epoch("vault-a", 1, allow_degraded=True)
    assert get_epoch("vault-a") == 4
    assert set_epoch("vault-a", 5) is True
    assert get_epoch("vault-a") == 5
    with pytest.raises(KeystoreCustodyError):
        set_epoch("vault-a", True)  # type: ignore[arg-type]
    assert get_epoch("vault-a") == 5


def test_pepper_is_stable_and_backend_errors_do_not_invent_one(monkeypatch, memory_keyring) -> None:
    first = get_or_create_pepper()
    assert isinstance(first, bytes) and len(first) == 32
    assert get_or_create_pepper() == first
    assert keystore_assurance().pepper == "held"
    keystore_assurance().refuse()

    writes: list[tuple] = []

    def get_password(*_args, **_kwargs):
        raise RuntimeError("no backend")

    def set_password(*args, **_kwargs):
        writes.append(args)

    module = type(sys)("keyring")
    module.get_password = get_password
    module.set_password = set_password
    monkeypatch.setitem(sys.modules, "keyring", module)
    with pytest.raises(KeystoreCustodyError):
        get_or_create_pepper()
    assert writes == []
    assert get_or_create_pepper(allow_degraded=True) is None
    assert writes == []


def test_unstored_pepper_is_not_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    def get_password(*_args, **_kwargs):
        return None

    def set_password(*_args, **_kwargs):
        return None

    module = type(sys)("keyring")
    module.get_password = get_password
    module.set_password = set_password
    monkeypatch.setitem(sys.modules, "keyring", module)
    with pytest.raises(KeystoreCustodyError, match="did not retain"):
        get_or_create_pepper()
    assert get_or_create_pepper(allow_degraded=True) is None


def test_open_refuses_missing_keystore_without_creating_a_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop_keyring(monkeypatch)
    with pytest.raises(KeystoreCustodyError):
        open_or_create_vault(str(tmp_path), "brand-new", "normal")
    assert not (tmp_path / "vaults").exists()


def test_corrupt_pepper_refuses_open_even_when_degradation_is_requested(
    tmp_path: Path, memory_keyring
) -> None:
    key = _pepper_key()
    memory_keyring.store[key] = "%%%not-a-pepper%%%"
    before = dict(memory_keyring.store)
    with pytest.raises(KeystoreCustodyError):
        open_or_create_vault(
            str(tmp_path / "a"),
            "brand-new",
            "normal",
            allow_degraded_keystore=True,
        )
    assert memory_keyring.store == before
    assert not (tmp_path / "a" / "vaults").exists()


def test_degraded_open_does_not_unlock_a_pepper_bound_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    phrase = "correct horse"
    held = open_or_create_vault(str(tmp_path), phrase, "normal")
    original = held.vault_dir
    assert held.keystore_state == "available"
    held.destroy()
    again = open_or_create_vault(
        str(tmp_path),
        phrase,
        "normal",
        allow_degraded_keystore=True,
    )
    assert again.vault_dir == original
    assert again.keystore_state == "available"
    again.destroy()

    _drop_keyring(monkeypatch)
    with pytest.raises(KeystoreCustodyError):
        open_or_create_vault(str(tmp_path), phrase, "normal")
    vaults = [p for p in (tmp_path / "vaults").iterdir() if p.is_dir()]
    assert [str(p) for p in vaults] == [original]

    degraded = open_or_create_vault(
        str(tmp_path),
        phrase,
        "normal",
        allow_degraded_keystore=True,
    )
    assert degraded.keystore_state == "degraded"
    assert degraded.vault_dir != original
    degraded.destroy()
    with pytest.raises(KeystoreCustodyError):
        keystore_assurance().refuse()


def test_cli_refuses_then_accepts_explicit_degradation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "cli-secret-phrase"
    monkeypatch.setenv("ARK_PHRASE", secret)
    data = str(tmp_path / "data")
    _drop_keyring(monkeypatch)
    assert main(["unlock", "--data", data]) == 1
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err
    assert "--allow-degraded-keystore" in captured.err
    assert "without an epoch check" not in captured.err
    assert not list(Path(data).rglob("header.bin")) if Path(data).exists() else True

    assert main(["unlock", "--data", data, "--allow-degraded-keystore", "--json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["keystore"]["degraded"] is True
    assert payload["keystore"]["state"] == "degraded"
    assert secret not in captured.out
    assert secret not in captured.err


def test_cli_held_keystore_is_not_degraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ARK_PHRASE", "held-phrase")
    data = str(tmp_path / "data")
    assert main(["unlock", "--data", data, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["keystore"]["degraded"] is False
    assert payload["keystore"]["state"] == "available"


def test_doctor_reports_keystore_and_refuses_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    ready = doctor_run()
    assert ready["keystore"]["state"] == "available"
    assert ready["ok"] is True
    _drop_keyring(monkeypatch)
    missing = doctor_run()
    assert missing["ok"] is False
    assert missing["keystore"]["state"] == "missing"
    row = next(item for item in missing["checks"] if item["id"] == "keystore")
    assert row["ok"] is False
    assert "refuse" in row["detail"].lower()
    with pytest.raises(KeystoreCustodyError):
        keystore_assurance().refuse()


def test_http_refuses_missing_keystore_unless_explicitly_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop_keyring(monkeypatch)
    httpd = make_server("127.0.0.1", 0, data_dir=str(tmp_path))
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
            html = resp.read().decode("utf-8")
        assert 'id="allow-degraded-keystore"' in html
        assert "checked" not in html.split('id="allow-degraded-keystore"')[0][-40:]
        js = (Path(__file__).resolve().parents[1] / "ark" / "web" / "app.js").read_text(
            encoding="utf-8"
        )
        assert "allow_degraded_keystore" in js
        assert "payload.refused" in js

        def post(body: dict) -> tuple[int, dict]:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/unlock",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        status, payload = post({"phrase": "ui-phrase", "level": "normal"})
        assert status == 403
        assert payload["refused"] is True
        assert payload["keystore"]["state"] == "missing"
        assert "ui-phrase" not in json.dumps(payload)
        assert not any(tmp_path.rglob("header.bin"))

        for ambiguous in ("true", "yes", 1, "on"):
            status, payload = post(
                {"phrase": "ui-phrase", "level": "normal", "allow_degraded_keystore": ambiguous}
            )
            assert status == 403
            assert payload["refused"] is True
        assert not any(tmp_path.rglob("header.bin"))

        status, payload = post(
            {"phrase": "ui-phrase", "level": "normal", "allow_degraded_keystore": True}
        )
        assert status == 200
        assert payload["ok"] is True
        assert payload["keystore"]["degraded"] is True
        assert payload["keystore"]["state"] == "degraded"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_epoch_symlink_and_directory_refuse(tmp_path: Path, memory_keyring) -> None:
    phrase = "epoch-shape"
    session = open_or_create_vault(str(tmp_path), phrase, "normal")
    vdir = Path(session.vault_dir)
    tag = vdir.name
    session.destroy()
    epoch = vdir / "epoch.txt"
    key = _epoch_key(tag)

    epoch.unlink()
    epoch.symlink_to("missing-epoch-target")
    del memory_keyring.store[key]
    with pytest.raises(KeystoreCustodyError, match="corrupt"):
        open_or_create_vault(str(tmp_path), phrase, "normal")
    assert get_epoch(tag) == 0
    assert key not in memory_keyring.store
    assert epoch.is_symlink()
    assert not epoch.exists()
    assert list(tmp_path.rglob("header.bin")) == [vdir / "header.bin"]

    epoch.unlink()
    epoch.mkdir()
    with pytest.raises(KeystoreCustodyError, match="corrupt"):
        open_or_create_vault(str(tmp_path), phrase, "normal")
    assert get_epoch(tag) == 0
    assert key not in memory_keyring.store
    assert epoch.is_dir()
    assert list(tmp_path.rglob("header.bin")) == [vdir / "header.bin"]

    epoch.rmdir()
    target = vdir / "epoch-target.txt"
    target.write_text("1", encoding="ascii")
    epoch.symlink_to(target.name)
    memory_keyring.store[key] = "1"
    with pytest.raises(KeystoreCustodyError, match="corrupt"):
        open_or_create_vault(str(tmp_path), phrase, "normal")
    assert epoch.is_symlink()
    assert target.read_text(encoding="ascii") == "1"
    assert memory_keyring.store[key] == "1"
    assert list(tmp_path.rglob("header.bin")) == [vdir / "header.bin"]


def test_cli_epoch_refusal_omits_degraded_hint(
    tmp_path: Path, memory_keyring, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ARK_PHRASE", "epoch-cli-phrase")
    data = str(tmp_path / "data")
    assert main(["unlock", "--data", data]) == 0
    capsys.readouterr()
    epoch_files = list(Path(data).rglob("epoch.txt"))
    assert len(epoch_files) == 1
    epoch_files[0].write_text("2", encoding="ascii")
    assert main(["unlock", "--data", data]) == 1
    captured = capsys.readouterr()
    assert "--allow-degraded-keystore" not in captured.out
    assert "--allow-degraded-keystore" not in captured.err
    assert "without an epoch check" not in captured.err
    assert "does not match" in captured.err
    assert "epoch-cli-phrase" not in captured.out
    assert "epoch-cli-phrase" not in captured.err
    assert len(list(Path(data).rglob("header.bin"))) == 1


def test_epoch_zero_over_max_oversize_and_fifo_refuse(
    tmp_path: Path, memory_keyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    phrase = "epoch-bounds"
    session = open_or_create_vault(str(tmp_path), phrase, "normal")
    vdir = Path(session.vault_dir)
    tag = vdir.name
    session.destroy()
    epoch = vdir / "epoch.txt"
    key = _epoch_key(tag)

    def assert_refused(raw: str, *, stored: str) -> None:
        epoch.write_text(raw, encoding="ascii")
        memory_keyring.store[key] = stored
        with pytest.raises(KeystoreCustodyError, match="corrupt|does not match"):
            open_or_create_vault(str(tmp_path), phrase, "normal")
        assert memory_keyring.store[key] == stored
        assert epoch.read_text(encoding="ascii") == raw
        assert list(tmp_path.rglob("header.bin")) == [vdir / "header.bin"]

    # "0" matches a zero keystore counter if value < 1 is dropped.
    assert_refused("0", stored="0")
    # A valid max epoch plus one extra byte matches the keystore if the size check is dropped.
    capped = str(_MAX_EPOCH)
    assert_refused(capped + "9", stored=capped)

    epoch.unlink()
    os.mkfifo(epoch)
    memory_keyring.store[key] = "1"
    outcome: list[BaseException] = []

    def _open_fifo() -> None:
        try:
            open_or_create_vault(str(tmp_path), phrase, "normal")
            outcome.append(AssertionError("fifo epoch opened"))
        except BaseException as exc:  # noqa: BLE001 - timeout must observe any result
            outcome.append(exc)

    worker = threading.Thread(target=_open_fifo, daemon=True)
    worker.start()
    worker.join(2)
    assert not worker.is_alive()
    assert len(outcome) == 1
    assert isinstance(outcome[0], KeystoreCustodyError)
    assert epoch.is_fifo()
    assert memory_keyring.store[key] == "1"
    assert list(tmp_path.rglob("header.bin")) == [vdir / "header.bin"]

    # 19 digits above the max matches that counter if value > max is dropped.
    # The keystore parser rejects this text, so the read is stubbed to the same integer.
    huge = _MAX_EPOCH + 1
    assert len(str(huge)) == len(str(_MAX_EPOCH))
    epoch.unlink()
    epoch.write_text(str(huge), encoding="ascii")
    monkeypatch.setattr("ark.engine.vault_session.get_epoch", lambda *_args, **_kwargs: huge)
    with pytest.raises(KeystoreCustodyError, match="corrupt"):
        open_or_create_vault(str(tmp_path), phrase, "normal")
    assert epoch.read_text(encoding="ascii") == str(huge)
    assert list(tmp_path.rglob("header.bin")) == [vdir / "header.bin"]


@pytest.mark.parametrize("raw", ["01", "+1", "1\n", " 1", "-1", "１"])
def test_corrupt_epoch_text_refuses(tmp_path: Path, memory_keyring, raw: str) -> None:
    phrase = "epoch-text"
    session = open_or_create_vault(str(tmp_path), phrase, "normal")
    vdir = Path(session.vault_dir)
    tag = vdir.name
    session.destroy()
    (vdir / "epoch.txt").write_text(raw, encoding="utf-8")
    before = memory_keyring.store[_epoch_key(tag)]
    with pytest.raises(KeystoreCustodyError, match="corrupt"):
        open_or_create_vault(str(tmp_path), phrase, "normal")
    assert memory_keyring.store[_epoch_key(tag)] == before
    assert (vdir / "epoch.txt").read_text(encoding="utf-8") == raw
    assert list(tmp_path.rglob("header.bin")) == [vdir / "header.bin"]


def _restore_keyring(monkeypatch: pytest.MonkeyPatch, memory_keyring) -> None:
    import types

    module = types.ModuleType("keyring")
    module.get_password = memory_keyring.get_password
    module.set_password = memory_keyring.set_password
    monkeypatch.setitem(sys.modules, "keyring", module)


def test_open_stores_epoch_and_refuses_a_mismatch(tmp_path: Path, memory_keyring) -> None:
    phrase = "epoch-phrase"
    first = open_or_create_vault(str(tmp_path), phrase, "normal")
    vdir = Path(first.vault_dir)
    tag = vdir.name
    assert first.pepper_bound is True
    assert first.epoch == 1
    assert get_epoch(tag) == 1
    assert (vdir / "epoch.txt").read_text(encoding="ascii") == "1"
    first.destroy()

    again = open_or_create_vault(str(tmp_path), phrase, "normal")
    assert again.vault_dir == str(vdir)
    assert again.epoch == 1
    again.destroy()

    (vdir / "epoch.txt").write_text("2", encoding="ascii")
    with pytest.raises(KeystoreCustodyError, match="does not match"):
        open_or_create_vault(str(tmp_path), phrase, "normal")
    assert get_epoch(tag) == 1
    headers = list(tmp_path.rglob("header.bin"))
    assert headers == [vdir / "header.bin"]

    (vdir / "epoch.txt").write_text("1", encoding="ascii")
    memory_keyring.store[_epoch_key(tag)] = "nope"
    with pytest.raises(KeystoreCustodyError):
        open_or_create_vault(str(tmp_path), phrase, "normal")
    assert list(tmp_path.rglob("header.bin")) == [vdir / "header.bin"]


def test_degraded_vault_reopens_when_keystore_returns(
    tmp_path: Path, memory_keyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    phrase = "degraded-then-held"
    _drop_keyring(monkeypatch)
    first = open_or_create_vault(
        str(tmp_path),
        phrase,
        "normal",
        allow_degraded_keystore=True,
    )
    vdir = first.vault_dir
    assert first.keystore_state == "degraded"
    assert first.pepper_bound is False
    assert first.epoch is None
    assert not (Path(vdir) / "epoch.txt").exists()
    src = tmp_path / "note.txt"
    src.write_text("kept")
    from ark.engine.ops import get_file, list_entries, put_file

    fid = put_file(first, str(src))
    first.destroy()

    _restore_keyring(monkeypatch, memory_keyring)
    second = open_or_create_vault(str(tmp_path), phrase, "normal")
    assert second.vault_dir == vdir
    assert second.pepper_bound is False
    assert second.keystore_state == "available"
    assert second.epoch == 1
    assert get_epoch(Path(vdir).name) == 1
    assert (Path(vdir) / "epoch.txt").read_text(encoding="ascii") == "1"
    rows = list_entries(second)
    assert len(rows) == 1 and rows[0]["id"] == fid
    out = tmp_path / "out.txt"
    get_file(second, fid, str(out))
    assert out.read_text() == "kept"
    second.destroy()

    third = open_or_create_vault(str(tmp_path), phrase, "normal")
    assert third.vault_dir == vdir
    assert third.epoch == 1
    third.destroy()

    _drop_keyring(monkeypatch)
    with pytest.raises(KeystoreCustodyError, match="cannot be read"):
        open_or_create_vault(
            str(tmp_path),
            phrase,
            "normal",
            allow_degraded_keystore=True,
        )
    assert list(tmp_path.rglob("header.bin")) == [Path(vdir) / "header.bin"]


def test_http_corrupt_pepper_still_refuses(tmp_path: Path, memory_keyring) -> None:
    memory_keyring.store[_pepper_key()] = "%%%not-a-pepper%%%"
    httpd = make_server("127.0.0.1", 0, data_dir=str(tmp_path))
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/unlock",
            data=json.dumps(
                {
                    "phrase": "ui-phrase",
                    "level": "normal",
                    "allow_degraded_keystore": True,
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=30)
        assert exc.value.code == 403
        payload = json.loads(exc.value.read().decode("utf-8"))
        assert payload["refused"] is True
        assert payload["keystore"]["state"] == "corrupt"
        assert memory_keyring.store[_pepper_key()] == "%%%not-a-pepper%%%"
        assert not any(tmp_path.rglob("header.bin"))
    finally:
        httpd.shutdown()
        httpd.server_close()


def _epoch_temps(directory: Path) -> list[Path]:
    return [path for path in directory.iterdir() if path.name.startswith(".epoch-")]


def test_epoch_write_does_not_follow_old_temp_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "secret-target"
    target.write_text("leave-me", encoding="ascii")
    planted = tmp_path / "epoch.txt.tmp"
    planted.symlink_to(target.name)
    epoch = tmp_path / "epoch.txt"
    epoch.write_text("1", encoding="ascii")
    calls: list[int] = []
    real_fsync = os.fsync

    def spy(fd: int) -> None:
        calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr("ark.engine.vault_session.os.fsync", spy)
    _write_epoch_file(str(tmp_path), 2)
    assert target.read_text(encoding="ascii") == "leave-me"
    assert planted.is_symlink()
    assert os.readlink(planted) == target.name
    assert epoch.read_text(encoding="ascii") == "2"
    assert stat.S_IMODE(epoch.stat().st_mode) == 0o600
    assert len(calls) >= 2
    assert _epoch_temps(tmp_path) == []


def test_epoch_write_does_not_collide_with_existing_temp(tmp_path: Path) -> None:
    planted = tmp_path / "epoch.txt.tmp"
    planted.write_text("preexisting", encoding="ascii")
    epoch = tmp_path / "epoch.txt"
    epoch.write_text("1", encoding="ascii")
    _write_epoch_file(str(tmp_path), 3)
    assert planted.read_text(encoding="ascii") == "preexisting"
    assert epoch.read_text(encoding="ascii") == "3"
    assert _epoch_temps(tmp_path) == []


def test_failed_epoch_write_keeps_old_file_and_no_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epoch = tmp_path / "epoch.txt"
    epoch.write_text("4", encoding="ascii")

    def fail_replace(src: str, dst: str) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr("ark.engine.vault_session.os.replace", fail_replace)
    with pytest.raises(KeystoreCustodyError):
        _write_epoch_file(str(tmp_path), 9)
    assert epoch.read_text(encoding="ascii") == "4"
    assert _epoch_temps(tmp_path) == []
    assert not (tmp_path / "epoch.txt.tmp").exists()


def test_dir_fsync_error_still_keeps_the_new_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epoch = tmp_path / "epoch.txt"
    epoch.write_text("1", encoding="ascii")
    real_fsync = os.fsync

    def fail_dir(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("directory sync failed")
        real_fsync(fd)

    monkeypatch.setattr("ark.engine.vault_session.os.fsync", fail_dir)
    _write_epoch_file(str(tmp_path), 6)
    assert epoch.read_text(encoding="ascii") == "6"
    assert _epoch_temps(tmp_path) == []
    assert vault_session_mod._dir_sync_note == "directory sync skipped"


def test_directory_open_failure_still_creates_one_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open = os.open

    def refuse_directories(path, flags, *args, **kwargs):
        try:
            info = os.lstat(path)
        except OSError:
            info = None
        if info is not None and stat.S_ISDIR(info.st_mode):
            raise OSError("directories cannot be opened")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr("ark.engine.vault_session.os.open", refuse_directories)
    session = open_or_create_vault(str(tmp_path), "one-vault", "normal")
    vaults = [path for path in (tmp_path / "vaults").iterdir() if path.is_dir()]
    assert vaults == [Path(session.vault_dir)]
    assert (vaults[0] / "header.bin").is_file()
    assert (vaults[0] / "epoch.txt").read_text(encoding="ascii") == "1"
    assert _epoch_temps(vaults[0]) == []
    assert session.epoch == 1
    assert vault_session_mod.epoch_dir_sync_note() == "directory sync skipped"
    report = doctor_run()
    assert report["epoch_dir_sync"] == "directory sync skipped"
    from ark.doctor import format_report

    text = format_report(report)
    assert "info  epoch directory sync  directory sync skipped" in text
    assert "pass  epoch directory sync" not in text
    session.destroy()


def test_epoch_temps_are_unique_and_ignore_leftovers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    leftover = tmp_path / ".epoch-x"
    leftover.write_text("keep", encoding="ascii")
    target = tmp_path / "link-target"
    target.write_text("untouched", encoding="ascii")
    link = tmp_path / ".epoch-link"
    link.symlink_to(target.name)
    names: list[str] = []
    real_mkstemp = tempfile.mkstemp

    def spy_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        names.append(name)
        assert Path(name).resolve().parent == tmp_path.resolve()
        return fd, name

    monkeypatch.setattr("ark.engine.vault_session.tempfile.mkstemp", spy_mkstemp)
    _write_epoch_file(str(tmp_path), 1)
    _write_epoch_file(str(tmp_path), 2)
    assert len(names) == 2
    assert names[0] != names[1]
    assert Path(names[0]).name != ".epoch-x"
    assert leftover.read_text(encoding="ascii") == "keep"
    assert link.is_symlink()
    assert target.read_text(encoding="ascii") == "untouched"
    assert (tmp_path / "epoch.txt").read_text(encoding="ascii") == "2"
    assert {path.name for path in _epoch_temps(tmp_path)} == {".epoch-x", ".epoch-link"}
    assert all(not Path(name).exists() for name in names)


def test_epoch_bytes_are_flushed_before_fsync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_fsync = os.fsync
    sizes: list[int] = []

    def spy(fd: int) -> None:
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode):
            sizes.append(info.st_size)
        real_fsync(fd)

    monkeypatch.setattr("ark.engine.vault_session.os.fsync", spy)
    _write_epoch_file(str(tmp_path), 8)
    assert sizes == [1]


def test_directory_sync_happens_after_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def spy_fsync(fd: int) -> None:
        kind = "dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        order.append(kind)
        real_fsync(fd)

    def spy_replace(src, dst) -> None:
        order.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr("ark.engine.vault_session.os.fsync", spy_fsync)
    monkeypatch.setattr("ark.engine.vault_session.os.replace", spy_replace)
    _write_epoch_file(str(tmp_path), 1)
    assert order == ["file", "replace", "dir"]


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc/self/fd")
def test_epoch_write_closes_directory_fd(tmp_path: Path) -> None:
    def open_fds() -> set[str]:
        return set(os.listdir("/proc/self/fd"))

    before = open_fds()
    _write_epoch_file(str(tmp_path), 1)
    assert open_fds() == before


def test_non_oserror_during_epoch_write_is_cleaned_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epoch = tmp_path / "epoch.txt"
    epoch.write_text("4", encoding="ascii")

    def boom(_fd: int) -> None:
        raise RuntimeError("not an OSError")

    monkeypatch.setattr("ark.engine.vault_session.os.fsync", boom)
    with pytest.raises(KeystoreCustodyError):
        _write_epoch_file(str(tmp_path), 9)
    assert epoch.read_text(encoding="ascii") == "4"
    assert _epoch_temps(tmp_path) == []


def test_fresh_doctor_epoch_dir_sync_is_unknown() -> None:
    root = Path(__file__).resolve().parents[1]
    unknown = "unknown (no epoch write in this process)"
    proc = subprocess.run(
        [sys.executable, "-m", "ark", "doctor", "--json"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    payload = json.loads(proc.stdout)
    assert payload["epoch_dir_sync"] == unknown
    row = next(item for item in payload["checks"] if item["id"] == "epoch_dir_sync")
    assert row["status"] == "info"
    assert row["ok"] is None
    assert row["detail"] == unknown
    human = subprocess.run(
        [sys.executable, "-m", "ark", "doctor"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert f"info  epoch directory sync  {unknown}" in human.stdout
    assert "pass  epoch directory sync" not in human.stdout


def test_file_fsync_eio_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    epoch = tmp_path / "epoch.txt"
    epoch.write_text("4", encoding="ascii")
    vault_session_mod._dir_sync_note = "directory sync skipped"
    real_fsync = os.fsync

    def fail_file(fd: int) -> None:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "file sync failed")
        real_fsync(fd)

    monkeypatch.setattr("ark.engine.vault_session.os.fsync", fail_file)
    with pytest.raises(KeystoreCustodyError):
        _write_epoch_file(str(tmp_path), 9)
    assert epoch.read_text(encoding="ascii") == "4"
    assert _epoch_temps(tmp_path) == []
    assert vault_session_mod.epoch_dir_sync_note() == vault_session_mod.EPOCH_DIR_SYNC_UNKNOWN


def test_dir_sync_errors_stay_best_effort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    epoch = tmp_path / "epoch.txt"
    epoch.write_text("1", encoding="ascii")
    real_fsync = os.fsync
    real_close = os.close

    def fail_dir_fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise RuntimeError("directory sync")
        real_fsync(fd)

    monkeypatch.setattr("ark.engine.vault_session.os.fsync", fail_dir_fsync)
    _write_epoch_file(str(tmp_path), 2)
    assert epoch.read_text(encoding="ascii") == "2"
    assert vault_session_mod.epoch_dir_sync_note() == "directory sync skipped"

    def fail_dir_close(fd: int) -> None:
        is_dir = False
        try:
            is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
        except OSError:
            is_dir = False
        real_close(fd)
        if is_dir:
            raise OSError("directory close failed")

    monkeypatch.setattr("ark.engine.vault_session.os.fsync", real_fsync)
    monkeypatch.setattr("ark.engine.vault_session.os.close", fail_dir_close)
    _write_epoch_file(str(tmp_path), 3)
    assert epoch.read_text(encoding="ascii") == "3"
    assert vault_session_mod.epoch_dir_sync_note() == "directory sync skipped"
    assert _epoch_temps(tmp_path) == []


def test_dir_sync_does_not_swallow_base_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epoch = tmp_path / "epoch.txt"
    epoch.write_text("1", encoding="ascii")
    real_fsync = os.fsync

    def interrupt_dir(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise KeyboardInterrupt()
        real_fsync(fd)

    monkeypatch.setattr("ark.engine.vault_session.os.fsync", interrupt_dir)
    with pytest.raises(KeyboardInterrupt):
        _write_epoch_file(str(tmp_path), 2)
    assert epoch.read_text(encoding="ascii") == "2"


def test_epoch_write_refuses_to_replace_a_symlink(tmp_path: Path) -> None:
    target = tmp_path / "epoch-real"
    target.write_text("target-bytes", encoding="ascii")
    link = tmp_path / "epoch.txt"
    link.symlink_to(target.name)
    with pytest.raises(KeystoreCustodyError, match="corrupt"):
        _write_epoch_file(str(tmp_path), 7)
    assert link.is_symlink()
    assert os.readlink(link) == target.name
    assert target.read_text(encoding="ascii") == "target-bytes"
    assert _epoch_temps(tmp_path) == []
