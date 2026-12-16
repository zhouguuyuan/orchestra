"""Focused cpa_runtime tests use fake vault/GPG only, without real key creation."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import socket
import stat
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

GATEWAY_ROOT = Path(__file__).resolve().parents[1]
SECRET_REFRESH = "RT_UNIQUE_MARKER_7f3a"
SECRET_ROTATED = "RT_ROTATED_MARKER_91c2"
SECRET_CODEX = "ACCESS_UNIQUE_MARKER_b31d"
SECRET_CODEX_ROTATED = "ACCESS_ROTATED_MARKER_c44e"
SECRET_FULL_ACCESS = "FULL_ACCESS_MARKER_71e3"
SECRET_FULL_REFRESH = "FULL_REFRESH_MARKER_52a9"
SECRET_FULL_REFRESH_ROTATED = "FULL_REFRESH_ROTATED_MARKER_0d7c"
EMAIL = "alpha@example.invalid"
ACCOUNT_ID = "acct-handover-1"


def _load_under_test():
    name = "cpa_runtime_under_test"
    loaded = sys.modules.get(name)
    if loaded is not None:
        return loaded
    path = GATEWAY_ROOT / "staging" / "cpa_runtime.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


cpa_runtime = _load_under_test()


@pytest.fixture(autouse=True)
def isolated_adopt_probe(monkeypatch):
    # Synthetic runtime never probes actual local CPA; running negatives inject observations separately.
    monkeypatch.setattr(cpa_runtime, "_runtime_is_listening", lambda _port: False)


class FakeSecretctl:
    """Fake independent secretctl ROOT/VAULT/RECIPIENT interface writes disk only, without GPG."""

    def __init__(self):
        self.ROOT = None
        self.VAULT = None
        self.RECIPIENT = None
        self.encrypt_calls = 0

    def encrypt_roots(self, data):
        assert self.ROOT is not None and self.VAULT is not None
        assert self.RECIPIENT
        self.encrypt_calls += 1
        payload = b"FAKE-GPG-V1\n" + json.dumps(data, ensure_ascii=False).encode()
        self.ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = self.VAULT.with_name(self.VAULT.name + ".tmp")
        temp.write_bytes(payload)
        os.chmod(temp, 0o600)
        os.replace(temp, self.VAULT)

    def decrypt_roots(self):
        raw = self.VAULT.read_bytes()
        assert raw.startswith(b"FAKE-GPG-V1\n")
        return json.loads(raw.split(b"\n", 1)[1])


def make_vault(tmp_path):
    fake = FakeSecretctl()
    key_calls = []
    vault = cpa_runtime.Vault(
        tmp_path / "vault",
        secretctl=fake,
        ensure_key=lambda uid: key_calls.append(uid),
    )
    return vault, fake, key_calls


def write_google_source(path, token=SECRET_REFRESH, email=EMAIL):
    data = {
        "accounts": [{
            "email": email,
            "refreshToken": f"{token}|duet-project|managed-project",
            "enabled": True,
            "allowedModels": ["gemini-3.8-flash-high"],
        }]
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return data


def materialize(vault, tmp_path, name="runtime", now=1000.0, **kwargs):
    kwargs.setdefault("binary_verifier", lambda path: "a" * 64)
    kwargs.setdefault("binary_path", tmp_path / "fake-binary")
    runtime_root = kwargs.pop("runtime_root", tmp_path / name)
    return cpa_runtime.materialize(
        vault=vault,
        runtime_root=runtime_root,
        output=tmp_path / f"{name}-manifest.json",
        now=now,
        **kwargs,
    )


def mode(path):
    return stat.S_IMODE(Path(path).stat().st_mode)


# Official v8 first-start bcrypt shape, synthetic attribution without actual passwords.
BCRYPT_ROTATED = "$2a$10$" + "Q" * 53


def rotate_management_secret(runtime, vault, secret=BCRYPT_ROTATED):
    """Simulate official CPA startup by rewriting only config.yaml secret-key to bcrypt."""
    config_path = Path(runtime) / "config.yaml"
    text = config_path.read_text(encoding="utf-8")
    plain = vault.decrypt()["management_key"]
    assert json.dumps(plain) in text
    config_path.write_text(
        text.replace(json.dumps(plain), json.dumps(secret)), encoding="utf-8",
    )
    os.chmod(config_path, 0o600)
    return config_path


def prepared_runtime(tmp_path, now=2000.0):
    vault, _fake, _ = make_vault(tmp_path)
    source = tmp_path / "accounts.json"
    write_google_source(source)
    cpa_runtime.prepare(vault=vault, google_source=source, now=now)
    materialize(vault, tmp_path, now=now)
    return vault, tmp_path / "runtime", tmp_path / "runtime-manifest.json"


def _load_cpa_ops():
    name = "cpa_ops_under_test"
    loaded = sys.modules.get(name)
    if loaded is not None:
        return loaded
    path = GATEWAY_ROOT / "staging" / "cpa_ops.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _closed_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _full_codex_payload(*, account_id=ACCOUNT_ID,
                        access=SECRET_FULL_ACCESS,
                        refresh=SECRET_FULL_REFRESH,
                        expired=1_003_600.0):
    return {
        "type": "codex",
        "account_id": account_id,
        "access_token": access,
        "refresh_token": refresh,
        "expired": expired,
        "email": EMAIL,
    }


def _write_source(directory, files):
    directory.mkdir(parents=True, exist_ok=True)
    for name, payload in files.items():
        (directory / name).write_text(json.dumps(payload), encoding="utf-8")
    return directory


def _prepare_codex_runtime(tmp_path, now=1_000_000.0):
    """prepare(google+access-only codex) → materialize; return handover test context."""
    vault, _fake, _ = make_vault(tmp_path)
    google_source = tmp_path / "accounts.json"
    write_google_source(google_source)
    access_dir = _write_source(tmp_path / "codex-access", {
        "one.json": {
            "type": "codex", "account_id": ACCOUNT_ID,
            "access_token": SECRET_CODEX, "expired": now + 7200,
        },
    })
    cpa_runtime.prepare(
        vault=vault, google_source=google_source,
        codex_source_dir=access_dir, now=now,
    )
    materialize(vault, tmp_path, now=now)
    runtime = tmp_path / "runtime"
    payload = vault.decrypt()
    codex_name = next(name for name, item in payload["auth_files"].items()
                      if item["type"] == "codex")
    google_name = next(name for name, item in payload["auth_files"].items()
                       if item["type"] == "antigravity")
    return vault, runtime, payload, codex_name, google_name


def _assert_handover_rejected_without_writes(tmp_path, source_files,
                                             *, now=1_000_000.0):
    vault, runtime, payload, codex_name, google_name = _prepare_codex_runtime(
        tmp_path, now=now,
    )
    vault_before = vault.vault_path.read_bytes()
    runtime_before = {
        path.name: path.read_bytes()
        for path in sorted((runtime / "auth").iterdir())
    }
    output = tmp_path / "handover.json"
    source = _write_source(tmp_path / "codex-full", source_files)
    with pytest.raises(cpa_runtime.HandoverError) as excinfo:
        cpa_runtime.handover_codex(
            vault=vault, runtime_root=runtime, source_auth_dir=source,
            source_port=_closed_port(), output=output, now=now + 60,
        )
    assert excinfo.value.category == "handover_failed"
    assert vault.vault_path.read_bytes() == vault_before
    assert {
        path.name: path.read_bytes()
        for path in sorted((runtime / "auth").iterdir())
    } == runtime_before
    assert not output.exists()
    assert vault.decrypt()["codex_mode"] == "access_only"
    return excinfo.value


def test_prepare_encrypts_only_vault_and_preserves_source(tmp_path):
    vault, fake, key_calls = make_vault(tmp_path)
    source = tmp_path / "accounts.json"
    write_google_source(source)
    before = source.read_bytes()

    result = cpa_runtime.prepare(vault=vault, google_source=source)

    assert source.read_bytes() == before
    assert result["google_accounts"] == 1
    assert result["codex_accounts"] == 0
    assert key_calls == [cpa_runtime.GPG_UID]
    assert fake.encrypt_calls == 1
    assert vault.vault_path.is_file()
    assert mode(vault.root) == 0o700
    assert mode(vault.vault_path) == 0o600
    assert {item.name for item in vault.root.iterdir()} == {
        cpa_runtime.VAULT_FILENAME, ".transaction.lock",
    }
    assert mode(vault.root / ".transaction.lock") == 0o600

    payload = vault.decrypt()
    assert payload["schema_version"] == 1
    assert payload["kind"] == "cpa_runtime_vault"
    assert payload["client_key"].startswith("sk-cpa-")
    assert payload["management_key"]
    assert payload["google_group"] == "google"
    assert payload["codex_mode"] == "access_only"
    filename, item = next(iter(payload["auth_files"].items()))
    assert item["type"] == "antigravity"
    assert item["refresh_token"] == SECRET_REFRESH
    assert item["project_id"] == "managed-project"
    assert payload["google_accounts"] == {item["prefix"]: filename}


def test_materialize_private_runtime_and_public_manifest(tmp_path):
    vault, _fake, _ = make_vault(tmp_path)
    source = tmp_path / "accounts.json"
    write_google_source(source)
    cpa_runtime.prepare(vault=vault, google_source=source)

    manifest = materialize(vault, tmp_path)
    runtime = tmp_path / "runtime"
    payload = vault.decrypt()

    assert mode(runtime) == 0o700
    assert mode(runtime / "auth") == 0o700
    for name in ("config.yaml", "management.key", "client.env"):
        assert mode(runtime / name) == 0o600
    for filename, item in payload["auth_files"].items():
        auth_path = runtime / "auth" / filename
        assert mode(auth_path) == 0o600
        assert json.loads(auth_path.read_text(encoding="utf-8")) == item

    config = (runtime / "config.yaml").read_text(encoding="utf-8")
    assert 'host: "127.0.0.1"' in config
    assert "port: 18317" in config
    assert "force-model-prefix: true" in config
    assert 'proxy-url: "http://127.0.0.1:7890"' in config
    assert "\nproxy-url:" not in config
    # Local panel must be available; remote access/automatic updates remain disabled.
    assert "allow-remote: false" in config
    assert "disable-control-panel: false" in config
    assert "disable-auto-update-panel: true" in config
    assert "plugins:\n  enabled: false" in config
    assert "pprof:\n    enable: false" in config
    assert "logging-to-file: false" in config
    assert "request-log: false" in config
    assert str(runtime / "auth") in config
    assert str(runtime / "kv.db") in config
    assert payload["client_key"] in config
    assert payload["management_key"] in config

    assert (runtime / "management.key").read_text().strip() == payload["management_key"]
    assert payload["client_key"] in (runtime / "client.env").read_text()

    output = tmp_path / "runtime-manifest.json"
    assert mode(output) == 0o600
    assert manifest["schema_version"] == 1
    assert manifest["binary_sha256"] == "a" * 64
    assert manifest["runtime_dir"] == str(runtime)
    assert manifest["config_path"] == str(runtime / "config.yaml")
    assert manifest["config_sha256"] == hashlib.sha256(
        config.encode("utf-8")
    ).hexdigest()
    assert manifest["port"] == 18317
    prefix, filename = next(iter(payload["google_accounts"].items()))
    assert manifest["google"] == {
        "group": "google",
        "accounts": payload["google_accounts"],
        "model_exclusions": {
            prefix: payload["auth_files"][filename]["excluded_models"],
        },
    }
    assert manifest["codex_mode"] == "access_only"
    assert len(manifest["auth_identity_sha256"]) == 64

    public_text = output.read_text(encoding="utf-8")
    for secret in (
        SECRET_REFRESH, EMAIL, payload["client_key"], payload["management_key"],
    ):
        assert secret not in public_text


def test_materialize_installs_local_management_panel(tmp_path, monkeypatch):
    """Materialize must install panel assets: tmpfs runtime rebuilds after restart."""
    vault, _fake, _ = make_vault(tmp_path)
    source = tmp_path / "accounts.json"
    write_google_source(source)
    cpa_runtime.prepare(vault=vault, google_source=source)
    panel = tmp_path / "panel-source.html"
    panel.write_bytes(b"<html>official panel</html>")
    monkeypatch.setattr(cpa_runtime, "PANEL_ASSET", panel)

    materialize(vault, tmp_path)

    installed = tmp_path / "runtime" / "static" / "management.html"
    assert installed.read_bytes() == panel.read_bytes()
    assert mode(installed) == 0o600


def test_materialize_tolerates_missing_panel_asset(tmp_path, monkeypatch):
    """Missing panel assets degrade only the panel, never block CPA startup."""
    vault, _fake, _ = make_vault(tmp_path)
    source = tmp_path / "accounts.json"
    write_google_source(source)
    cpa_runtime.prepare(vault=vault, google_source=source)
    monkeypatch.setattr(cpa_runtime, "PANEL_ASSET", tmp_path / "missing.html")

    materialize(vault, tmp_path)

    assert not (tmp_path / "runtime" / "static").exists()


def _prefix_for(email: str) -> str:
    return "g-" + hashlib.sha256(email.casefold().encode("utf-8")).hexdigest()[:16]


def test_materialize_manifest_carries_eligibility_not_disabled_accounts(tmp_path):
    """Disabled accounts stay out of accounts; excluded_models pass through to model_exclusions."""
    vault, _fake, _ = make_vault(tmp_path)
    full_email = "full@example.invalid"
    opus_off_email = "opus-off@example.invalid"
    disabled_email = "disabled@example.invalid"
    source = tmp_path / "accounts.json"
    source.write_text(json.dumps({"accounts": [
        {
            "email": full_email,
            "refreshToken": "RT_FULL|duet|managed",
            "enabled": True,
            "allowedModels": [
                "gemini-3.8-flash-high", "claude-opus-4-6-thinking",
            ],
        },
        {
            "email": opus_off_email,
            "refreshToken": "RT_OPUS_OFF|duet|managed",
            "enabled": True,
            "allowedModels": ["gemini-3.8-flash-high"],
        },
        {
            "email": disabled_email,
            "refreshToken": "RT_DISABLED|duet|managed",
            "enabled": False,
        },
    ]}), encoding="utf-8")
    cpa_runtime.prepare(vault=vault, google_source=source, now=1000.0)

    manifest = materialize(vault, tmp_path, now=2000.0)
    payload = vault.decrypt()

    full = _prefix_for(full_email)
    opus_off = _prefix_for(opus_off_email)
    disabled = _prefix_for(disabled_email)
    # Vault retains every account, including disabled, for checkpoint refresh.
    assert set(payload["google_accounts"]) == {full, opus_off, disabled}
    assert payload["auth_files"][payload["google_accounts"][disabled]]["disabled"] is True

    google = manifest["google"]
    assert google["group"] == "google"
    assert google["accounts"] == {
        full: payload["google_accounts"][full],
        opus_off: payload["google_accounts"][opus_off],
    }
    assert disabled not in google["accounts"]
    assert google["model_exclusions"] == {
        full: [],
        opus_off: ["claude-opus-4-6-thinking"],
    }

    # Disabled auth remains in runtime, without manifest references.
    assert (tmp_path / "runtime" / "auth" / f"{disabled}.json").is_file()

    # Identity digest includes enabled filenames only and is reproducible across materialization.
    expected = hashlib.sha256("\n".join(sorted([
        manifest["google"]["accounts"][full],
        manifest["google"]["accounts"][opus_off],
    ])).encode("utf-8")).hexdigest()
    assert manifest["auth_identity_sha256"] == expected
    again = materialize(vault, tmp_path, name="runtime-again",
                        runtime_root=tmp_path / "runtime", now=3000.0)
    assert again["google"] == google
    assert again["auth_identity_sha256"] == manifest["auth_identity_sha256"]


def test_materialize_rejects_non_bool_disabled_flag(tmp_path):
    """Nonboolean disabled fails explicitly, without truthiness guesses."""
    vault, _fake, _ = make_vault(tmp_path)
    source = tmp_path / "accounts.json"
    write_google_source(source)
    cpa_runtime.prepare(vault=vault, google_source=source)
    payload = vault.decrypt()
    filename = next(iter(payload["auth_files"]))
    payload["auth_files"][filename]["disabled"] = "yes"
    vault.encrypt(payload)

    with pytest.raises(cpa_runtime.MaterializeError):
        materialize(vault, tmp_path)
    assert not (tmp_path / "runtime-manifest.json").exists()


def test_materialize_rejects_protected_ports(tmp_path):
    vault, _fake, _ = make_vault(tmp_path)
    source = tmp_path / "accounts.json"
    write_google_source(source)
    cpa_runtime.prepare(vault=vault, google_source=source)
    for port in (8000, 8080, 8317, 18010):
        with pytest.raises(cpa_runtime.MaterializeError):
            cpa_runtime.materialize(
                vault=vault, runtime_root=tmp_path / "runtime",
                output=tmp_path / "manifest.json", port=port,
                binary_path=tmp_path / "fake-binary",
                binary_verifier=lambda path: "a" * 64,
            )


def test_codex_keeps_only_latest_valid_access_only_snapshot(tmp_path):
    vault, _fake, _ = make_vault(tmp_path)
    codex_dir = tmp_path / "codex"
    codex_dir.mkdir()
    now = 1_000_000.0

    def write(name, payload):
        (codex_dir / name).write_text(json.dumps(payload), encoding="utf-8")

    common = {"type": "codex", "account_id": "acct-1"}
    write("older.json", {
        **common, "access_token": "ACCESS_OLD", "expired": now + 3600,
        "refresh_token": "MUST_NOT_BE_COPIED",
    })
    write("newer.json", {
        **common, "access_token": SECRET_CODEX, "expired": now + 7200,
        "id_token": "ID_TOKEN_VALUE",
    })
    write("expired.json", {
        "type": "codex", "account_id": "acct-2",
        "access_token": "ACCESS_EXPIRED", "expired": now - 1,
    })
    write("ignored.json", {"type": "antigravity", "access_token": "X"})

    result = cpa_runtime.prepare(
        vault=vault, google_source=None, codex_source_dir=codex_dir, now=now,
    )
    assert result["codex_accounts"] == 1
    payload = vault.decrypt()
    filename, item = next(iter(payload["auth_files"].items()))
    assert item["type"] == "codex"
    assert item["access_token"] == SECRET_CODEX
    assert item["expired"] == now + 7200
    assert "refresh_token" not in item
    assert "refreshToken" not in item

    materialize(vault, tmp_path)
    runtime_item = json.loads(
        (tmp_path / "runtime" / "auth" / filename).read_text(encoding="utf-8")
    )
    assert runtime_item == {**item, "prefix": cpa_runtime._codex_prefix_for_filename(filename)}
    assert "refresh_token" not in runtime_item


def test_prepare_codex_without_valid_snapshot_fails_without_vault(tmp_path):
    vault, _fake, _ = make_vault(tmp_path)
    codex_dir = tmp_path / "codex"
    codex_dir.mkdir()
    (codex_dir / "expired.json").write_text(json.dumps({
        "type": "codex", "access_token": "EXPIRED",
        "expired": 1_000,
    }), encoding="utf-8")
    with pytest.raises(cpa_runtime.PrepareError):
        cpa_runtime.prepare(
            vault=vault, google_source=None, codex_source_dir=codex_dir,
            now=10_000.0,
        )
    assert not vault.vault_path.exists()


def test_existing_vault_is_never_overwritten_by_old_google_source(tmp_path):
    vault, _fake, _ = make_vault(tmp_path)
    source = tmp_path / "accounts.json"
    write_google_source(source)
    cpa_runtime.prepare(vault=vault, google_source=source)
    before = vault.vault_path.read_bytes()

    old_source = tmp_path / "old-accounts.json"
    write_google_source(old_source, token="RT_OLD_SOURCE_TOKEN")
    with pytest.raises(cpa_runtime.PrepareError):
        cpa_runtime.prepare(vault=vault, google_source=old_source)

    assert vault.vault_path.read_bytes() == before
    payload = vault.decrypt()
    item = next(iter(payload["auth_files"].values()))
    assert item["refresh_token"] == SECRET_REFRESH


def test_checkpoint_saves_rotated_token_and_bcrypt_hash(tmp_path):
    vault, _fake, _ = make_vault(tmp_path)
    source = tmp_path / "accounts.json"
    write_google_source(source)
    cpa_runtime.prepare(vault=vault, google_source=source)
    materialize(vault, tmp_path)
    runtime = tmp_path / "runtime"
    payload = vault.decrypt()
    filename = next(iter(payload["auth_files"]))

    auth_path = runtime / "auth" / filename
    item = json.loads(auth_path.read_text(encoding="utf-8"))
    item["refresh_token"] = SECRET_ROTATED
    item["access_token"] = "NEW_ACCESS_TOKEN"
    auth_path.write_text(json.dumps(item), encoding="utf-8")
    os.chmod(auth_path, 0o600)

    bcrypt_hash = "$2b$12$CHECKPOINT_HASH_MARKER_ONLY"
    config_path = runtime / "config.yaml"
    config = config_path.read_text(encoding="utf-8")
    assert json.dumps(payload["management_key"]) in config
    config = config.replace(
        json.dumps(payload["management_key"]), json.dumps(bcrypt_hash),
    )
    config_path.write_text(config, encoding="utf-8")
    os.chmod(config_path, 0o600)

    # Corrupt the old source to prove checkpoint never rereads it.
    source.write_text("not-json", encoding="utf-8")

    summary = cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, now=2000.0)
    assert summary["management_hash_saved"] is True
    updated = vault.decrypt()
    assert updated["auth_files"][filename]["refresh_token"] == SECRET_ROTATED
    assert updated["management_secret_hash"] == bcrypt_hash
    assert updated["client_key"] == payload["client_key"]
    assert updated["management_key"] == payload["management_key"]

    materialize(vault, tmp_path, name="runtime-a", runtime_root=runtime,
                now=3000.0)
    config_a = (runtime / "config.yaml").read_bytes()
    materialize(vault, tmp_path, name="runtime-b", runtime_root=runtime,
                now=4000.0)
    # Repeated materialization reuses bcrypt and preserves config bytes.
    assert (runtime / "config.yaml").read_bytes() == config_a
    text = config_a.decode("utf-8")
    assert bcrypt_hash in text
    assert payload["management_key"] not in text
    assert SECRET_ROTATED in auth_path.read_text(encoding="utf-8")


def test_checkpoint_refreshes_codex_access_without_renewal_source(tmp_path):
    vault, _fake, _ = make_vault(tmp_path)
    codex_dir = tmp_path / "codex"
    codex_dir.mkdir()
    now = 1_000_000.0
    (codex_dir / "one.json").write_text(json.dumps({
        "type": "codex", "account_id": "acct-1",
        "access_token": SECRET_CODEX, "expired": now + 7200,
    }), encoding="utf-8")
    cpa_runtime.prepare(
        vault=vault, google_source=None, codex_source_dir=codex_dir, now=now,
    )
    materialize(vault, tmp_path)
    runtime = tmp_path / "runtime"
    filename = next(iter(vault.decrypt()["auth_files"]))
    auth_path = runtime / "auth" / filename
    item = json.loads(auth_path.read_text(encoding="utf-8"))
    item["access_token"] = SECRET_CODEX_ROTATED
    item["expired"] = now + 9999
    item["refresh_token"] = "MUST_BE_DROPPED"
    auth_path.write_text(json.dumps(item), encoding="utf-8")
    os.chmod(auth_path, 0o600)

    cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, now=now + 10)
    updated = vault.decrypt()["auth_files"][filename]
    assert updated["access_token"] == SECRET_CODEX_ROTATED
    assert updated["expired"] == now + 9999
    assert "refresh_token" not in updated


def test_checkpoint_rejects_unknown_auth_file_without_overwriting_vault(tmp_path):
    vault, _fake, _ = make_vault(tmp_path)
    source = tmp_path / "accounts.json"
    write_google_source(source)
    cpa_runtime.prepare(vault=vault, google_source=source)
    materialize(vault, tmp_path)
    before = vault.vault_path.read_bytes()

    foreign = tmp_path / "runtime" / "auth" / "foreign.json"
    foreign.write_text("{}", encoding="utf-8")
    with pytest.raises(cpa_runtime.CheckpointError):
        cpa_runtime.checkpoint(vault=vault, runtime_root=tmp_path / "runtime")
    assert vault.vault_path.read_bytes() == before
    assert foreign.is_file()  # Never recursively delete unknown files.


# ---------------------------------------------------------------------------
# Actual first-start drift: auth/logs/ and bcrypt management.secret-key rewrite.
# ---------------------------------------------------------------------------
def test_auth_logs_directory_and_non_json_entries_are_ignored(tmp_path):
    vault, runtime, _manifest = prepared_runtime(tmp_path)
    auth_dir = runtime / "auth"
    logs = auth_dir / "logs"
    logs.mkdir()
    (logs / "cpa.log").write_text("startup", encoding="utf-8")
    (auth_dir / "session.tmp").write_text("scratch", encoding="utf-8")
    vault_before = vault.vault_path.read_bytes()

    # Checkpoint ignores unknown directories/non-JSON as noncredentials.
    summary = cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, now=2500.0)
    assert summary["management_hash_saved"] is False
    assert summary["config_secret_rotated"] is False
    assert vault.vault_path.read_bytes() != vault_before  # Normal vault writeback.

    # Materialize also ignores and preserves logs/non-JSON.
    manifest = materialize(vault, tmp_path, name="runtime-after",
                           runtime_root=runtime, now=2600.0)
    assert manifest["runtime_dir"] == str(runtime)
    assert logs.is_dir() and (logs / "cpa.log").is_file()
    assert (auth_dir / "session.tmp").is_file()


def test_unknown_auth_json_is_rejected_by_both_paths_without_vault_write(tmp_path):
    vault, runtime, _manifest = prepared_runtime(tmp_path)
    before = vault.vault_path.read_bytes()
    foreign = runtime / "auth" / "foreign.json"
    foreign.write_text("{}", encoding="utf-8")

    with pytest.raises(cpa_runtime.MaterializeError):
        materialize(vault, tmp_path, name="runtime-again", runtime_root=runtime,
                    now=2500.0)
    assert vault.vault_path.read_bytes() == before

    with pytest.raises(cpa_runtime.CheckpointError):
        cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, now=2600.0)
    assert vault.vault_path.read_bytes() == before
    assert foreign.is_file()


def test_checkpoint_refreshes_manifest_only_for_secret_rotation(tmp_path):
    vault, runtime, manifest_path = prepared_runtime(tmp_path)
    before = json.loads(manifest_path.read_text(encoding="utf-8"))
    old_sha = before["config_sha256"]
    config_path = rotate_management_secret(runtime, vault)
    config_sha = hashlib.sha256(config_path.read_bytes()).hexdigest()
    assert config_sha != old_sha

    summary = cpa_runtime.checkpoint(
        vault=vault, runtime_root=runtime, now=3000.0,
        manifest=manifest_path,
    )

    assert summary["management_hash_saved"] is True
    assert summary["config_secret_rotated"] is True
    assert summary["manifest_refreshed"] is True
    assert vault.decrypt()["management_secret_hash"] == BCRYPT_ROTATED

    refreshed = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert refreshed["config_sha256"] == config_sha
    assert refreshed["config_secret_rotated"] is True
    datetime.fromisoformat(refreshed["config_refreshed_at"])
    assert refreshed["config_refreshed_at"].endswith("+00:00")
    for key, value in before.items():
        if key == "config_sha256":
            continue
        assert refreshed[key] == value
    assert mode(manifest_path) == 0o600


def test_checkpoint_refreshes_stale_manifest_hash_without_rotation(tmp_path):
    """Align stale manifest hash even when config already matches the vault.

    Historical 2026-11-09 observation: rewritten config.yaml matched generated vault config,
    `config_secret_rotated=False` while manifest config_sha256 retained its old value.
    Previously only secret rotation refreshed it, leaving cpa_release permanently `config_sha_mismatch`,
    with no legal producer capable of restoring acceptance.
    """
    vault, runtime, manifest_path = prepared_runtime(tmp_path)
    before = json.loads(manifest_path.read_text(encoding="utf-8"))
    actual_sha = hashlib.sha256((runtime / "config.yaml").read_bytes()).hexdigest()
    before["config_sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(before, indent=2), encoding="utf-8")
    assert actual_sha != before["config_sha256"]

    summary = cpa_runtime.checkpoint(
        vault=vault, runtime_root=runtime, now=3000.0, manifest=manifest_path,
    )

    assert summary["config_secret_rotated"] is False
    assert summary["manifest_refreshed"] is True
    refreshed = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert refreshed["config_sha256"] == actual_sha
    assert refreshed.get("config_secret_rotated") is not True
    assert mode(manifest_path) == 0o600


def test_runtime_config_has_no_gemini_payload_override():
    config = cpa_runtime.build_runtime_config(
        port=18317, auth_dir=Path("/tmp/auth"), kv_path=Path("/tmp/kv.db"),
        client_key="sk-test", management_secret="secret",
    )
    parsed = cpa_runtime._parse_yaml_mapping(config, cpa_runtime.CheckpointError)
    assert "payload" not in parsed["requests"]
    assert "gemini-3.8-flash-high" not in config
    assert "systemInstruction.parts.#(text=" not in config


def test_checkpoint_accepts_runtime_without_retired_payload_rule(tmp_path):
    vault, runtime, manifest_path = prepared_runtime(tmp_path)
    config_path = runtime / "config.yaml"
    parsed = cpa_runtime._parse_yaml_mapping(
        config_path.read_text(), cpa_runtime.CheckpointError,
    )
    assert "payload" not in parsed["requests"]
    summary = cpa_runtime.checkpoint(
        vault=vault, runtime_root=runtime, manifest=manifest_path,
    )
    assert summary["config_secret_rotated"] is False


def _retired_gemini_identity_payload():
    # Independently reproduce the exact retired-generator rule, not new-generator self-confirmation.
    identity = "You are a Claude agent, built on Anthropic's Claude Agent SDK."
    return {"override": [{
        "models": [{"name": "gemini-3.8-flash-high", "protocol": "antigravity",
                    "from-protocol": "claude"}],
        "params": {
            f"systemInstruction.parts.#(text=={json.dumps(identity)})#.text":
                "You are an AI agent, built on Anthropic's Claude Agent SDK."
        },
    }]}


def test_checkpoint_accepts_exact_retired_payload_and_saves_refreshed_auth(tmp_path):
    """Generator changes must not stop existing CPA at its next checkpoint."""
    import yaml

    vault, runtime, manifest_path = prepared_runtime(tmp_path)
    config_path = runtime / "config.yaml"
    old = yaml.safe_load(config_path.read_text())
    old["requests"]["payload"] = _retired_gemini_identity_payload()
    config_path.write_text(yaml.safe_dump(old, sort_keys=False))
    config_before = config_path.read_bytes()
    payload_before = vault.decrypt()
    name = next(iter(payload_before["auth_files"]))
    auth_path = runtime / "auth" / name
    auth = json.loads(auth_path.read_text())
    auth["refresh_token"] = SECRET_ROTATED
    auth["access_token"] = "NEW_ACCESS_TOKEN"
    auth_path.write_text(json.dumps(auth))

    summary = cpa_runtime.checkpoint(
        vault=vault, runtime_root=runtime, manifest=manifest_path,
    )

    assert summary["manifest_refreshed"] is True
    assert summary["config_secret_rotated"] is False
    assert config_path.read_bytes() == config_before
    assert vault.decrypt()["auth_files"][name]["refresh_token"] == SECRET_ROTATED
    assert vault.decrypt()["auth_files"][name]["access_token"] == "NEW_ACCESS_TOKEN"
    assert vault.decrypt()["client_key"] == payload_before["client_key"]
    assert json.loads(manifest_path.read_text())["config_sha256"] == hashlib.sha256(config_before).hexdigest()


@pytest.mark.parametrize("mutation", ["extra-rule", "other-model", "other-params", "other-port"])
def test_checkpoint_rejects_changes_beyond_exact_retired_payload(tmp_path, mutation):
    import copy
    import yaml

    vault, runtime, manifest_path = prepared_runtime(tmp_path)
    config_path = runtime / "config.yaml"
    old = yaml.safe_load(config_path.read_text())
    legacy = _retired_gemini_identity_payload()
    if mutation == "extra-rule":
        legacy["override"].append(copy.deepcopy(legacy["override"][0]))
    elif mutation == "other-model":
        legacy["override"][0]["models"][0]["name"] = "some-other-model"
    elif mutation == "other-params":
        legacy["override"][0]["params"]["systemInstruction"] = "arbitrary replacement"
    elif mutation == "other-port":
        old["server"]["port"] = 18318
    old["requests"]["payload"] = legacy
    config_path.write_text(yaml.safe_dump(old, sort_keys=False))
    before = (vault.vault_path.read_bytes(), manifest_path.read_bytes(), config_path.read_bytes())

    with pytest.raises(cpa_runtime.CheckpointError):
        cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, manifest=manifest_path)

    assert (vault.vault_path.read_bytes(), manifest_path.read_bytes(), config_path.read_bytes()) == before


@pytest.mark.parametrize("logs", [(True, False), (False, True), (True, True)])
@pytest.mark.parametrize("bcrypt_saved", [False, True])
def test_checkpoint_accepts_official_log_switches_without_claiming_rotation(
    tmp_path, logs, bcrypt_saved,
):
    vault, runtime, manifest_path = prepared_runtime(tmp_path)
    if bcrypt_saved:
        rotate_management_secret(runtime, vault)
        cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, manifest=manifest_path)
    config_path = runtime / "config.yaml"
    text = config_path.read_text()
    text = text.replace("debug: false", f"debug: {str(logs[0]).lower()}")
    text = text.replace("logging-to-file: false", f"logging-to-file: {str(logs[1]).lower()}")
    config_path.write_text(text)
    config_before = config_path.read_bytes()
    summary = cpa_runtime.checkpoint(
        vault=vault, runtime_root=runtime, manifest=manifest_path,
    )
    assert summary["config_secret_rotated"] is False
    assert summary["manifest_refreshed"] is True
    assert config_path.read_bytes() == config_before
    assert json.loads(manifest_path.read_text())["config_sha256"] == hashlib.sha256(config_before).hexdigest()
    again = cpa_runtime.checkpoint(
        vault=vault, runtime_root=runtime, manifest=manifest_path,
    )
    assert again["config_secret_rotated"] is False
    assert again["manifest_refreshed"] is False


def test_checkpoint_accepts_log_switch_and_first_bcrypt_rotation_together(tmp_path):
    vault, runtime, manifest_path = prepared_runtime(tmp_path)
    config_path = rotate_management_secret(runtime, vault)
    config_path.write_text(config_path.read_text().replace("debug: false", "debug: true"))
    summary = cpa_runtime.checkpoint(
        vault=vault, runtime_root=runtime, manifest=manifest_path,
    )
    assert summary["config_secret_rotated"] is True
    assert summary["manifest_refreshed"] is True
    assert vault.decrypt()["management_secret_hash"] == BCRYPT_ROTATED


def test_checkpoint_accepts_cpa_generated_server_id(tmp_path):
    import yaml

    vault, runtime, manifest_path = prepared_runtime(tmp_path)
    config_path = runtime / "config.yaml"
    config = yaml.safe_load(config_path.read_text())
    config["server"]["server-id"] = "213767a2-4fc8-43c5-8b22-bea457db5b7b"
    config_path.write_text(yaml.safe_dump(config, sort_keys=False))
    actual = config_path.read_bytes()

    summary = cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, manifest=manifest_path)

    assert summary["manifest_refreshed"] is True
    assert summary["config_secret_rotated"] is False
    assert config_path.read_bytes() == actual
    assert json.loads(manifest_path.read_text())["config_sha256"] == hashlib.sha256(actual).hexdigest()


def test_checkpoint_accepts_first_start_rotation_without_manifest(tmp_path):
    """Managed 60-second checkpoint receives runtime/vault only and must still absorb bcrypt."""
    vault, runtime, manifest_path = prepared_runtime(tmp_path)
    manifest_before = manifest_path.read_bytes()
    rotate_management_secret(runtime, vault)

    summary = cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, now=3000.0)

    assert summary["config_secret_rotated"] is True
    assert summary["manifest_refreshed"] is False
    assert manifest_path.read_bytes() == manifest_before
    assert vault.decrypt()["management_secret_hash"] == BCRYPT_ROTATED


@pytest.mark.parametrize("mutate", [
    pytest.param(lambda text, payload: text.replace(
        "server:\n", "server:\n  server-id: invalid\n"), id="invalid-server-id"),
    pytest.param(lambda text, payload: text.replace(
        "server:\n", "server:\n  server-id: 213767a2-4fc8-43c5-8b22-bea457db5b7b\n"
    ).replace("port: 18317", "port: 18318"), id="valid-server-id-with-port-drift"),
    pytest.param(lambda text, payload: text.replace(
        "port: 18317", "port: 18318"), id="port"),
    pytest.param(lambda text, payload: text.replace(
        "disable-control-panel: false", "disable-control-panel: true"),
        id="nested-boolean"),
    pytest.param(lambda text, payload: text.replace(
        "kv.db", "other.db"), id="kv-path"),
    pytest.param(lambda text, payload: text.replace(
        json.dumps(payload["client_key"]), json.dumps("sk-cpa-tampered")),
        id="api-key-list"),
    pytest.param(lambda text, payload: text.replace(
        'host: "127.0.0.1"', 'host: "0.0.0.0"'), id="bind-host"),
    pytest.param(lambda text, payload: text.replace(
        "allow-remote: false", "allow-remote: true"), id="remote-management"),
    pytest.param(lambda text, payload: text.replace(
        "request-log: false", "request-log: true"), id="request-body-logging"),
    pytest.param(lambda text, payload: text.replace(
        "debug: false", 'debug: "true"'), id="invalid-log-switch"),
    pytest.param(lambda text, payload: text.replace(
        "logging-to-file: false", "logging-to-file: 1"), id="numeric-log-switch"),
])
def test_checkpoint_rejects_config_change_outside_secret_key(tmp_path, mutate):
    vault, runtime, manifest_path = prepared_runtime(tmp_path)
    config_path = rotate_management_secret(runtime, vault)
    payload = vault.decrypt()
    tampered = mutate(config_path.read_text(encoding="utf-8"), payload)
    assert tampered != config_path.read_text(encoding="utf-8")
    config_path.write_text(tampered, encoding="utf-8")
    os.chmod(config_path, 0o600)

    manifest_before = manifest_path.read_bytes()
    vault_before = vault.vault_path.read_bytes()
    config_before = config_path.read_bytes()

    with pytest.raises(cpa_runtime.CheckpointError) as excinfo:
        cpa_runtime.checkpoint(
            vault=vault, runtime_root=runtime, now=3000.0,
            manifest=manifest_path,
        )

    assert excinfo.value.category == "checkpoint_failed"
    assert manifest_path.read_bytes() == manifest_before
    assert vault.vault_path.read_bytes() == vault_before
    assert config_path.read_bytes() == config_before


@pytest.mark.parametrize("secret", [
    pytest.param("plain-text-secret", id="plaintext"),
    pytest.param("$2b$1$short-cost", id="cost-not-two-digits"),
    pytest.param("$2z$10$unsupported-variant", id="variant-not-2aby"),
    pytest.param("$2a$10$", id="empty-digest"),
])
def test_checkpoint_rejects_non_bcrypt_rotated_secret(tmp_path, secret):
    vault, runtime, manifest_path = prepared_runtime(tmp_path)
    rotate_management_secret(runtime, vault, secret=secret)
    manifest_before = manifest_path.read_bytes()
    vault_before = vault.vault_path.read_bytes()

    with pytest.raises(cpa_runtime.CheckpointError):
        cpa_runtime.checkpoint(
            vault=vault, runtime_root=runtime, now=3000.0,
            manifest=manifest_path,
        )

    assert manifest_path.read_bytes() == manifest_before
    assert vault.vault_path.read_bytes() == vault_before


def test_second_materialize_is_byte_identical_after_checkpoint_saves_hash(tmp_path):
    vault, runtime, _manifest = prepared_runtime(tmp_path)
    rotate_management_secret(runtime, vault)
    cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, now=3000.0)
    config_before = (runtime / "config.yaml").read_bytes()

    manifest_a = materialize(vault, tmp_path, name="runtime-a",
                             runtime_root=runtime, now=3100.0)
    config_after_a = (runtime / "config.yaml").read_bytes()
    assert config_after_a == config_before
    assert manifest_a["config_sha256"] == hashlib.sha256(config_before).hexdigest()
    assert BCRYPT_ROTATED in config_after_a.decode("utf-8")

    manifest_b = materialize(vault, tmp_path, name="runtime-b",
                             runtime_root=runtime, now=3200.0)
    assert (runtime / "config.yaml").read_bytes() == config_before
    assert manifest_b["config_sha256"] == manifest_a["config_sha256"]
    assert vault.decrypt()["management_secret_hash"] == BCRYPT_ROTATED


def test_cli_stdout_and_errors_are_secret_free(tmp_path, monkeypatch, capsys):
    vault, _fake, _ = make_vault(tmp_path)
    monkeypatch.setattr(cpa_runtime, "_new_vault", lambda root: vault)
    source = tmp_path / "accounts.json"
    write_google_source(source)

    argv = ["prepare", "--vault-root", str(tmp_path / "vault"),
            "--google-source", str(source)]
    assert cpa_runtime.main(argv) == 0
    captured = capsys.readouterr()
    assert f"vault={vault.vault_path}" in captured.out
    assert "google_accounts=1" in captured.out
    assert SECRET_REFRESH not in captured.out
    assert EMAIL not in captured.out

    assert cpa_runtime.main(argv) == 1
    captured = capsys.readouterr()
    assert "Error category: prepare_failed" in captured.err
    assert SECRET_REFRESH not in captured.err
    assert str(source) not in captured.err


# ---------------------------------------------------------------------------
# Materialize summary counts auth document types, never total JSON minus Google.
# ---------------------------------------------------------------------------
def _google_source_entry(email, *, enabled=True):
    entry = {
        "email": email,
        "refreshToken": f"RT_{email.split('@')[0].upper()}|duet|managed",
        "enabled": enabled,
    }
    if enabled:
        entry["allowedModels"] = ["gemini-3.8-flash-high"]
    return entry


def _prepare_mixed_vault(root, *, google_entries, codex_identities,
                         now=1_000_000.0):
    """Prepare Google (optionally disabled) plus access-only Codex vault."""
    root.mkdir(parents=True, exist_ok=True)
    vault, _fake, _ = make_vault(root)
    google_source = root / "accounts.json"
    google_source.write_text(
        json.dumps({"accounts": google_entries}), encoding="utf-8",
    )
    codex_dir = root / "codex-access"
    codex_dir.mkdir(parents=True, exist_ok=True)
    for index, identity in enumerate(codex_identities):
        (codex_dir / f"codex-{index}.json").write_text(json.dumps({
            "type": "codex", "account_id": identity,
            "access_token": f"ACCESS_{identity.upper()}",
            "expired": now + 7200,
        }), encoding="utf-8")
    cpa_runtime.prepare(
        vault=vault, google_source=google_source,
        codex_source_dir=codex_dir, now=now,
    )
    return vault


def _run_materialize_cli(root, vault, monkeypatch, capsys, name="runtime"):
    """Run actual CLI materialize, replacing only vault/binary with synthetic implementations."""
    real_load = cpa_runtime._load_repo_helper

    def fake_load(helper_name):
        if helper_name == "cliproxyapi":
            return SimpleNamespace(
                DEFAULT_BINARY=root / "fake-binary",
                verify_binary=lambda path: "a" * 64,
            )
        return real_load(helper_name)

    monkeypatch.setattr(cpa_runtime, "_load_repo_helper", fake_load)
    monkeypatch.setattr(cpa_runtime, "_new_vault", lambda vault_root: vault)
    rc = cpa_runtime.main([
        "materialize",
        "--vault-root", str(root / "vault"),
        "--runtime-root", str(root / name),
        "--output", str(root / f"{name}-manifest.json"),
    ])
    return rc, capsys.readouterr()


def test_materialize_summary_codex_count_ignores_disabled_google_files(
        tmp_path, monkeypatch, capsys):
    """Disabled Google files must not change summary Codex count."""
    now = 1_000_000.0
    enabled = [
        _google_source_entry("active-a@example.invalid"),
        _google_source_entry("active-b@example.invalid"),
    ]
    disabled = [
        _google_source_entry("disabled-a@example.invalid", enabled=False),
        _google_source_entry("disabled-b@example.invalid", enabled=False),
    ]

    # Case A: two disabled Google files remain among five runtime JSON files.
    root_a = tmp_path / "with-disabled"
    vault_a = _prepare_mixed_vault(
        root_a, google_entries=[*enabled, *disabled],
        codex_identities=["acct-one"], now=now,
    )
    rc_a, out_a = _run_materialize_cli(root_a, vault_a, monkeypatch, capsys)
    assert rc_a == 0, out_a.err
    assert "google_accounts=2" in out_a.out
    assert "codex_accounts=1" in out_a.out
    assert len(list((root_a / "runtime" / "auth").glob("*.json"))) == 5

    # Case B: three JSON files without disabled accounts; Codex count still one.
    root_b = tmp_path / "without-disabled"
    vault_b = _prepare_mixed_vault(
        root_b, google_entries=list(enabled),
        codex_identities=["acct-one"], now=now,
    )
    rc_b, out_b = _run_materialize_cli(root_b, vault_b, monkeypatch, capsys)
    assert rc_b == 0, out_b.err
    assert "google_accounts=2" in out_b.out
    assert "codex_accounts=1" in out_b.out
    assert len(list((root_b / "runtime" / "auth").glob("*.json"))) == 3


def test_materialize_summary_counts_two_codex_files(
        tmp_path, monkeypatch, capsys):
    """Two type=codex files count as two; disabled Google cannot inflate it."""
    now = 1_000_000.0
    root = tmp_path / "two-codex"
    vault = _prepare_mixed_vault(
        root,
        google_entries=[
            _google_source_entry("active@example.invalid"),
            _google_source_entry("disabled@example.invalid", enabled=False),
        ],
        codex_identities=["acct-one", "acct-two"],
        now=now,
    )
    rc, captured = _run_materialize_cli(root, vault, monkeypatch, capsys)
    assert rc == 0, captured.err
    assert "google_accounts=1" in captured.out
    assert "codex_accounts=2" in captured.out
    # Legacy subtraction gave 4 - 1 = 3; document types yield actual two.
    assert len(list((root / "runtime" / "auth").glob("*.json"))) == 4


# ---------------------------------------------------------------------------
# Environment seam: derive client.env variable from cpa_ops.CPA_CLIENT_KEY_ENV.
# ---------------------------------------------------------------------------
def test_client_env_key_name_matches_cpa_ops_constant(tmp_path):
    cpa_ops = _load_cpa_ops()
    vault, _fake, _ = make_vault(tmp_path)
    source = tmp_path / "accounts.json"
    write_google_source(source)
    cpa_runtime.prepare(vault=vault, google_source=source)

    materialize(vault, tmp_path)
    client_env = tmp_path / "runtime" / "client.env"
    lines = [line for line in client_env.read_text(encoding="utf-8").splitlines()
             if line.strip()]
    parsed = dict(line.split("=", 1) for line in lines)

    # Read the cpa_ops constant instead of duplicating a literal.
    assert set(parsed) == {cpa_ops.CPA_CLIENT_KEY_ENV, "CPA_RUNTIME_DIR"}
    assert parsed[cpa_ops.CPA_CLIENT_KEY_ENV] == vault.decrypt()["client_key"]
    # The obsolete environment variable must be absent.
    assert "CPA_CLIENT_KEY" not in parsed


# ---------------------------------------------------------------------------
# handover-codex
# ---------------------------------------------------------------------------
def test_handover_refuses_while_source_port_still_accepts(tmp_path):
    now = 1_000_000.0
    vault, runtime, payload, codex_name, google_name = _prepare_codex_runtime(
        tmp_path, now=now,
    )
    vault_before = vault.vault_path.read_bytes()
    runtime_before = {
        path.name: path.read_bytes()
        for path in sorted((runtime / "auth").iterdir())
    }
    source = _write_source(tmp_path / "codex-full", {
        "full.json": _full_codex_payload(expired=now + 7200),
    })
    output = tmp_path / "handover.json"

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with pytest.raises(cpa_runtime.HandoverError) as excinfo:
            cpa_runtime.handover_codex(
                vault=vault, runtime_root=runtime, source_auth_dir=source,
                source_port=port, output=output, now=now + 60,
            )

    assert excinfo.value.category == "handover_failed"
    assert "Stop the old CPA" in excinfo.value.next_step
    assert vault.vault_path.read_bytes() == vault_before
    assert {
        path.name: path.read_bytes()
        for path in sorted((runtime / "auth").iterdir())
    } == runtime_before
    assert not output.exists()
    assert vault.decrypt()["codex_mode"] == "access_only"


@pytest.mark.parametrize("files", [
    pytest.param({"full.json": {
        "type": "codex", "account_id": ACCOUNT_ID,
        "access_token": SECRET_FULL_ACCESS,
        "expired": 1_003_600.0, "email": EMAIL,
    }}, id="missing-refresh-token"),
    pytest.param({"full.json": _full_codex_payload(expired=999_999.0)},
                 id="expired"),
    pytest.param({"full.json": {
        "type": "codex", "account_id": ACCOUNT_ID,
        "access_token": SECRET_FULL_ACCESS,
        "refresh_token": SECRET_FULL_REFRESH,
        "expired": "not-a-timestamp", "email": EMAIL,
    }}, id="unparseable-expired"),
    pytest.param({"full.json": _full_codex_payload(
        account_id="acct-unrelated")}, id="identity-mismatch"),
])
def test_handover_invalid_source_writes_nothing(tmp_path, files):
    _assert_handover_rejected_without_writes(tmp_path, files)


def test_handover_ambiguous_source_identity_writes_nothing(tmp_path):
    duplicate = _full_codex_payload()
    error = _assert_handover_rejected_without_writes(tmp_path, {
        "one.json": duplicate,
        "two.json": dict(duplicate),
    })
    assert "per Codex identity" in error.next_step


def test_handover_success_replaces_only_codex_and_sets_full(tmp_path):
    now = 1_000_000.0
    vault, runtime, payload, codex_name, google_name = _prepare_codex_runtime(
        tmp_path, now=now,
    )
    google_before = (runtime / "auth" / google_name).read_bytes()
    manifest_path = tmp_path / "runtime-manifest.json"
    manifest_before = manifest_path.read_bytes()
    full = _full_codex_payload(expired=now + 7200)
    source = _write_source(tmp_path / "codex-full", {"full.json": full})
    output = tmp_path / "handover.json"

    summary = cpa_runtime.handover_codex(
        vault=vault, runtime_root=runtime, source_auth_dir=source,
        source_port=_closed_port(), output=output, now=now + 60,
    )

    # Runtime overwrites Codex only, preserving Google/manifest.
    codex_path = runtime / "auth" / codex_name
    assert json.loads(codex_path.read_text(encoding="utf-8")) == full
    assert (runtime / "auth" / google_name).read_bytes() == google_before
    assert manifest_path.read_bytes() == manifest_before
    assert mode(runtime) == 0o700
    assert mode(runtime / "auth") == 0o700
    assert mode(codex_path) == 0o600
    assert mode(vault.vault_path) == 0o600
    assert mode(output) == 0o600

    # Vault contains complete Codex, unchanged Google/client/management keys, mode=full.
    updated = vault.decrypt()
    assert updated["codex_mode"] == "full"
    assert updated["auth_files"][codex_name] == full
    assert updated["auth_files"][google_name] == payload["auth_files"][google_name]
    assert updated["client_key"] == payload["client_key"]
    assert updated["management_key"] == payload["management_key"]

    # Public summary permits selected fields only, with no token/email/client key.
    assert set(summary) == {
        "vault_path", "codex_files", "codex_mode",
        "manifest_regeneration_required", "config_sha256",
    }
    assert summary["vault_path"] == str(vault.vault_path)
    assert summary["codex_files"] == 1
    assert summary["codex_mode"] == "full"
    assert summary["manifest_regeneration_required"] is True
    config_bytes = (runtime / "config.yaml").read_bytes()
    assert summary["config_sha256"] == hashlib.sha256(config_bytes).hexdigest()
    public_text = output.read_text(encoding="utf-8")
    for secret in (SECRET_FULL_ACCESS, SECRET_FULL_REFRESH, EMAIL,
                   payload["client_key"], payload["management_key"]):
        assert secret not in public_text

    # Post-handoff materialization accepts complete auth and preserves refresh_token.
    manifest = materialize(vault, tmp_path, name="runtime-after",
                           runtime_root=runtime, now=now + 120)
    assert manifest["codex_mode"] == "full"
    rewritten = json.loads(codex_path.read_text(encoding="utf-8"))
    assert rewritten["refresh_token"] == SECRET_FULL_REFRESH


def test_checkpoint_full_mode_preserves_rotated_refresh_token(tmp_path):
    now = 1_000_000.0
    vault, runtime, payload, codex_name, google_name = _prepare_codex_runtime(
        tmp_path, now=now,
    )
    google_item = payload["auth_files"][google_name]
    source = _write_source(tmp_path / "codex-full", {
        "full.json": _full_codex_payload(expired=now + 7200),
    })
    cpa_runtime.handover_codex(
        vault=vault, runtime_root=runtime, source_auth_dir=source,
        source_port=_closed_port(), now=now + 60,
    )

    codex_path = runtime / "auth" / codex_name
    item = json.loads(codex_path.read_text(encoding="utf-8"))
    item["access_token"] = SECRET_CODEX_ROTATED
    item["refresh_token"] = SECRET_FULL_REFRESH_ROTATED
    item["expired"] = now + 10_000
    codex_path.write_text(json.dumps(item), encoding="utf-8")
    os.chmod(codex_path, 0o600)

    cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, now=now + 600)

    updated = vault.decrypt()
    assert updated["codex_mode"] == "full"
    assert updated["auth_files"][codex_name]["refresh_token"] == \
        SECRET_FULL_REFRESH_ROTATED
    assert updated["auth_files"][codex_name]["access_token"] == \
        SECRET_CODEX_ROTATED
    assert updated["auth_files"][google_name] == google_item
    assert updated["client_key"] == payload["client_key"]
    assert updated["management_key"] == payload["management_key"]


def _two_codex_handover(tmp_path):
    now = 1_000_000.0
    vault, runtime, payload, _codex_name, _google_name = _prepare_codex_runtime(tmp_path, now)
    second_id = "acct-handover-second"
    second_name = cpa_runtime._codex_filename_for_identity(second_id)
    payload["auth_files"][second_name] = {
        "type": "codex", "account_id": second_id,
        "access_token": "SECOND_ACCESS_SYNTHETIC", "expired": now + 7200,
    }
    vault.encrypt(payload)
    materialize(vault, tmp_path, now=now)
    names = sorted(name for name, item in payload["auth_files"].items() if item["type"] == "codex")
    source = _write_source(tmp_path / "codex-full", {
        "one.json": _full_codex_payload(expired=now + 7200),
        "two.json": _full_codex_payload(account_id=second_id, expired=now + 7200),
    })
    return vault, runtime, names, source, now


@pytest.mark.parametrize("stage", ["runtime", "vault"])
@pytest.mark.parametrize("restore_fails", [False, True])
def test_handover_partial_failure_restores_or_reports_unknown(
        tmp_path, monkeypatch, stage, restore_fails):
    vault, runtime, names, source, now = _two_codex_handover(tmp_path)
    auth_dir = runtime / "auth"
    before = {path.name: path.read_bytes() for path in auth_dir.iterdir()}
    vault_before = vault.vault_path.read_bytes()
    real_write = cpa_runtime._atomic_write
    failed = False
    def write(path, data, mode=0o600):
        nonlocal failed
        path = Path(path)
        if stage == "runtime" and path.name == names[1] and not failed:
            failed = True
            raise OSError("Injected second-file write failure")
        if restore_fails and failed and path.name == names[0] and data == before[names[0]]:
            raise OSError("Injected previous-snapshot restore failure")
        return real_write(path, data, mode)
    def encrypt(_payload):
        nonlocal failed
        failed = True
        raise cpa_runtime.VaultError("Synthetic encryption failure")
    monkeypatch.setattr(cpa_runtime, "_atomic_write", write)
    monkeypatch.setattr(cpa_runtime, "_source_port_accepts_connections", lambda _port: False)
    if stage == "vault":
        monkeypatch.setattr(vault, "encrypt", encrypt)
    with pytest.raises(cpa_runtime.CpaRuntimeError) as error:
        cpa_runtime.handover_codex(
            vault=vault, runtime_root=runtime, source_auth_dir=source, now=now + 60,
        )
    assert vault.vault_path.read_bytes() == vault_before
    after = {path.name: path.read_bytes() for path in auth_dir.iterdir()}
    if restore_fails:
        assert after[names[0]] != before[names[0]]
        assert "restore incomplete" in error.value.next_step
        assert "remain stopped" in error.value.next_step
    else:
        assert after == before
        if stage == "vault":
            assert isinstance(error.value, cpa_runtime.VaultError)
    assert SECRET_FULL_REFRESH not in str(error.value) + error.value.next_step


def test_handover_two_files_success_keeps_full_mode(tmp_path, monkeypatch):
    vault, runtime, names, source, now = _two_codex_handover(tmp_path)
    monkeypatch.setattr(cpa_runtime, "_source_port_accepts_connections", lambda _port: False)
    result = cpa_runtime.handover_codex(
        vault=vault, runtime_root=runtime, source_auth_dir=source, now=now + 60,
    )
    assert result["codex_mode"] == "full"
    assert result["codex_files"] == 2
    saved = vault.decrypt()
    for name in names:
        runtime_auth = json.loads((runtime / "auth" / name).read_text())
        assert runtime_auth == saved["auth_files"][name]
        assert runtime_auth["refresh_token"] == SECRET_FULL_REFRESH


def test_handover_runtime_snapshot_failure_does_not_overwrite_vault(
        tmp_path, monkeypatch):
    now = 1_000_000.0
    vault, runtime, payload, codex_name, _google_name = _prepare_codex_runtime(
        tmp_path, now=now,
    )
    vault_before = vault.vault_path.read_bytes()
    codex_before = (runtime / "auth" / codex_name).read_bytes()
    source = _write_source(tmp_path / "codex-full", {
        "full.json": _full_codex_payload(expired=now + 7200),
    })

    real_atomic_write = cpa_runtime._atomic_write

    def failing_atomic_write(path, data, mode=0o600):
        if Path(path).name == codex_name and Path(path).parent.name == "auth":
            raise OSError("injected runtime snapshot failure")
        return real_atomic_write(path, data, mode)

    monkeypatch.setattr(cpa_runtime, "_atomic_write", failing_atomic_write)
    with pytest.raises(cpa_runtime.HandoverError) as excinfo:
        cpa_runtime.handover_codex(
            vault=vault, runtime_root=runtime, source_auth_dir=source,
            source_port=_closed_port(), now=now + 60,
        )

    assert excinfo.value.category == "handover_failed"
    assert vault.vault_path.read_bytes() == vault_before
    assert (runtime / "auth" / codex_name).read_bytes() == codex_before
    assert vault.decrypt()["codex_mode"] == "access_only"


def test_handover_cli_stdout_is_secret_free(tmp_path, monkeypatch, capsys):
    now = 1_000_000.0
    vault, runtime, payload, _codex_name, _google_name = _prepare_codex_runtime(
        tmp_path, now=now,
    )
    source = _write_source(tmp_path / "codex-full", {
        # CLI injects no now; source must remain valid against actual time.
        "full.json": _full_codex_payload(expired=time.time() + 7200),
    })
    output = tmp_path / "handover-cli.json"
    monkeypatch.setattr(cpa_runtime, "_new_vault", lambda root: vault)

    argv = [
        "handover-codex",
        "--vault-root", str(tmp_path / "vault"),
        "--runtime-root", str(runtime),
        "--source-auth-dir", str(source),
        "--source-port", str(_closed_port()),
        "--output", str(output),
    ]
    assert cpa_runtime.main(argv) == 0
    captured = capsys.readouterr()
    assert f"vault={vault.vault_path}" in captured.out
    assert "codex_files=1" in captured.out
    assert "codex_mode=full" in captured.out
    assert "manifest_regeneration_required=true" in captured.out
    for secret in (SECRET_FULL_ACCESS, SECRET_FULL_REFRESH, EMAIL,
                   payload["client_key"], payload["management_key"]):
        assert secret not in captured.out
        assert secret not in captured.err


# ---------------------------------------------------------------------------
# Adopt provides a legal path for official CPA login credentials into the vault.
# ---------------------------------------------------------------------------
def _adopt_google_file(runtime, prefix="g-newaccount0001", token="RT_ADOPT_MARKER_5d1c"):
    """Simulate official antigravity auth: no prefix, otherwise matching vault shape."""
    payload = {
        "type": "antigravity",
        "refresh_token": token,
        "project_id": "aicode-consumers",
        "proxy_url": "http://127.0.0.1:7890",
        "disabled": False,
    }
    path = runtime / "auth" / f"{prefix}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path, payload


def test_adopt_takes_new_google_auth_into_vault(tmp_path):
    vault, runtime, manifest_path = prepared_runtime(tmp_path)
    before = vault.decrypt()
    path, payload = _adopt_google_file(runtime)

    summary = cpa_runtime.adopt(vault=vault, runtime_root=runtime, now=3000.0)

    assert summary["adopted"] == [path.name]
    assert summary["adopted_google"] == 1
    assert summary["adopted_codex"] == 0
    assert summary["manifest_regeneration_required"] is True

    after = vault.decrypt()
    adopted = after["auth_files"][path.name]
    assert adopted["refresh_token"] == payload["refresh_token"]
    assert adopted["prefix"] == "g-newaccount0001"
    assert after["google_accounts"]["g-newaccount0001"] == path.name
    # Preserve every existing account.
    assert set(before["google_accounts"]) <= set(after["google_accounts"])

    # After adoption, follow serve’s legal sequence: materialize rewrites vault auth
    # into runtime with prefixes, then checkpoint recognizes it.
    regenerated = materialize(vault, tmp_path, name="runtime-after-adopt",
                              runtime_root=runtime, now=3200.0)
    assert regenerated["google"]["accounts"]["g-newaccount0001"] == path.name
    cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, now=3300.0)
    assert json.loads(path.read_text(encoding="utf-8"))["prefix"] == "g-newaccount0001"


def test_adopt_google_keeps_existing_disabled_and_exclusions(tmp_path):
    """Adoption preserves existing disabled/model-exclusion eligibility."""
    vault, runtime, _manifest = prepared_runtime(tmp_path)
    before = vault.decrypt()["auth_files"]
    _adopt_google_file(runtime)
    cpa_runtime.adopt(vault=vault, runtime_root=runtime, now=3000.0)
    after = vault.decrypt()["auth_files"]
    for name, item in before.items():
        assert after[name] == item


def test_adopt_ignores_logs_and_non_json_entries(tmp_path):
    vault, runtime, _manifest = prepared_runtime(tmp_path)
    auth_dir = runtime / "auth"
    (auth_dir / "logs").mkdir()
    (auth_dir / "logs" / "cpa.log").write_text("startup", encoding="utf-8")
    (auth_dir / "session.tmp").write_text("scratch", encoding="utf-8")
    path, _payload = _adopt_google_file(runtime)

    summary = cpa_runtime.adopt(vault=vault, runtime_root=runtime, now=3000.0)

    assert summary["adopted"] == [path.name]
    assert (auth_dir / "session.tmp").is_file()  # Never delete unknown non-JSON entries.


def test_adopt_refuses_when_nothing_new_without_writing_vault(tmp_path):
    vault, runtime, _manifest = prepared_runtime(tmp_path)
    before = vault.vault_path.read_bytes()
    with pytest.raises(cpa_runtime.AdoptError, match="no new runtime auth"):
        cpa_runtime.adopt(vault=vault, runtime_root=runtime, now=3000.0)
    assert vault.vault_path.read_bytes() == before


@pytest.mark.parametrize("name,payload", [
    ("foreign.json", {"type": "unknown-provider", "token": "x"}),
    ("weird.json", {"type": "antigravity", "refresh_token": "RT_X"}),
])
def test_adopt_refuses_unauthored_entries_without_writing_vault(tmp_path, name, payload):
    """Negative: unknown type/unresolvable filename rejects without changing vault bytes."""
    vault, runtime, _manifest = prepared_runtime(tmp_path)
    before = vault.vault_path.read_bytes()
    (runtime / "auth" / name).write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(cpa_runtime.AdoptError):
        cpa_runtime.adopt(vault=vault, runtime_root=runtime, now=3000.0)
    assert vault.vault_path.read_bytes() == before


def test_adopt_refuses_duplicate_google_prefix_without_writing_vault(tmp_path):
    vault, runtime, _manifest = prepared_runtime(tmp_path)
    existing = next(iter(vault.decrypt()["google_accounts"]))
    before = vault.vault_path.read_bytes()
    # Different filename but colliding internal prefix must reject.
    dup = {"type": "antigravity", "prefix": existing,
           "refresh_token": "RT_DUP_MARKER_1a2b", "disabled": False}
    (runtime / "auth" / "g-somethingelse.json").write_text(
        json.dumps(dup), encoding="utf-8")
    with pytest.raises(cpa_runtime.AdoptError, match="already owned"):
        cpa_runtime.adopt(vault=vault, runtime_root=runtime, now=3000.0)
    assert vault.vault_path.read_bytes() == before


def test_adopt_cli_stdout_is_secret_free(tmp_path, monkeypatch, capsys):
    vault, runtime, _manifest = prepared_runtime(tmp_path)
    path, payload = _adopt_google_file(runtime)
    monkeypatch.setattr(cpa_runtime, "_new_vault", lambda root: vault)
    output = tmp_path / "adopt.json"

    argv = [
        "adopt",
        "--vault-root", str(tmp_path / "vault"),
        "--runtime-root", str(runtime),
        "--output", str(output),
    ]
    assert cpa_runtime.main(argv) == 0
    captured = capsys.readouterr()
    assert "adopted=1" in captured.out
    assert "manifest_regeneration_required=true" in captured.out
    assert payload["refresh_token"] not in captured.out
    assert payload["refresh_token"] not in captured.err
    assert "g-newaccount0001" not in captured.out


def _login_ready_runtime(tmp_path):
    vault, runtime, _payload, codex_name, _google = _prepare_codex_runtime(tmp_path)
    source = _write_source(tmp_path / "full-source", {
        "plus.json": _full_codex_payload(),
    })
    cpa_runtime.handover_codex(
        vault=vault, runtime_root=runtime, source_auth_dir=source,
        source_port=_closed_port(), now=1_000_100,
    )
    materialize(vault, tmp_path, runtime_root=runtime)
    # Official CodexTokenStorage fields/names, entirely synthetic without actual accounts.
    new_name = "codex-prolite@example.invalid-prolite.json"
    new_auth = {
        **_full_codex_payload(account_id="acct-prolite-2"),
        "email": "prolite@example.invalid", "id_token": "SYNTHETIC_ID_TOKEN",
        "last_refresh": "2026-11-09T14:00:00Z",
        "expired": "2026-11-09T15:00:00Z", "plan_type": "prolite",
    }
    (runtime / "auth" / new_name).write_text(json.dumps(new_auth))
    return vault, runtime, codex_name, new_name, new_auth


def test_checkpoint_official_codex_login_preserves_rotations_and_restarts(tmp_path):
    vault, runtime, existing, new_name, new_auth = _login_ready_runtime(tmp_path)
    old_path = runtime / "auth" / existing
    rotated = json.loads(old_path.read_text())
    rotated["refresh_token"] = SECRET_FULL_REFRESH_ROTATED
    old_path.write_text(json.dumps(rotated))
    manifest_path = tmp_path / "runtime-manifest.json"
    before = json.loads(manifest_path.read_text())
    summary = cpa_runtime.checkpoint(
        vault=vault, runtime_root=runtime, manifest=manifest_path, adopt_new=True,
    )
    assert summary["adopted_codex"] == 1
    assert summary["adopted"] == [new_name]
    assert vault.decrypt()["auth_files"][existing]["refresh_token"] == SECRET_FULL_REFRESH_ROTATED
    assert vault.decrypt()["auth_files"][new_name] == new_auth
    after = json.loads(manifest_path.read_text())
    assert after["auth_identity_sha256"] != before["auth_identity_sha256"]
    assert after["google"] == before["google"]
    # Simulate fresh tmpfs restart; new/existing accounts must come from vault.
    materialize(vault, tmp_path, name="fresh-runtime")
    fresh = tmp_path / "fresh-runtime" / "auth"
    assert json.loads((fresh / new_name).read_text()) == {
        **new_auth, "prefix": cpa_runtime._codex_prefix_for_filename(new_name),
    }
    assert json.loads((fresh / existing).read_text())["refresh_token"] == SECRET_FULL_REFRESH_ROTATED
    cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, adopt_new=True)


def test_offline_adopt_saves_existing_latest_refresh(tmp_path):
    vault, runtime, existing, _new_name, _new_auth = _login_ready_runtime(tmp_path)
    path = runtime / "auth" / existing
    rotated = json.loads(path.read_text())
    rotated["refresh_token"] = SECRET_FULL_REFRESH_ROTATED
    path.write_text(json.dumps(rotated))
    summary = cpa_runtime.adopt(vault=vault, runtime_root=runtime)
    assert summary["adopted_codex"] == 1
    assert vault.decrypt()["auth_files"][existing]["refresh_token"] == SECRET_FULL_REFRESH_ROTATED


@pytest.mark.parametrize("invalid", ["unknown", "duplicate", "symlink", "directory", "incomplete"])
def test_managed_admission_rejects_invalid_new_auth_atomically(tmp_path, invalid):
    vault, runtime, existing, new_name, new_auth = _login_ready_runtime(tmp_path)
    path = runtime / "auth" / new_name
    if invalid == "unknown":
        new_auth["type"] = "unknown"
    elif invalid == "duplicate":
        new_auth["account_id"] = ACCOUNT_ID
    elif invalid == "incomplete":
        del new_auth["refresh_token"]
    elif invalid in {"symlink", "directory"}:
        path.unlink()
        path.symlink_to(runtime / "auth" / existing) if invalid == "symlink" else path.mkdir()
    if invalid not in {"symlink", "directory"}:
        path.write_text(json.dumps(new_auth))
    before = vault.vault_path.read_bytes()
    with pytest.raises(cpa_runtime.CheckpointError):
        cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, adopt_new=True)
    assert vault.vault_path.read_bytes() == before


def test_managed_admission_rejects_duplicate_new_identities(tmp_path):
    vault, runtime, _existing, _name, auth = _login_ready_runtime(tmp_path)
    (runtime / "auth" / "duplicate.json").write_text(json.dumps(auth))
    before = vault.vault_path.read_bytes()
    with pytest.raises(cpa_runtime.CheckpointError, match="already owned"):
        cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, adopt_new=True)
    assert vault.vault_path.read_bytes() == before


def test_adopt_refuses_live_runtime_lock_without_vault_write(tmp_path):
    vault, runtime, _existing, _new, _auth = _login_ready_runtime(tmp_path)
    before = vault.vault_path.read_bytes()
    with cpa_runtime.runtime_lock(runtime):
        with pytest.raises(cpa_runtime.AdoptError, match="runtime is serving"):
            cpa_runtime.adopt(vault=vault, runtime_root=runtime)
    assert vault.vault_path.read_bytes() == before


def test_adopt_refuses_unmanaged_running_runtime(tmp_path, monkeypatch):
    vault, runtime, _existing, _new, _auth = _login_ready_runtime(tmp_path)
    before = vault.vault_path.read_bytes()
    monkeypatch.setattr(cpa_runtime, "_runtime_is_listening", lambda _port: True)
    with pytest.raises(cpa_runtime.AdoptError, match="runtime port is serving"):
        cpa_runtime.adopt(vault=vault, runtime_root=runtime)
    assert vault.vault_path.read_bytes() == before


@pytest.mark.parametrize("port", [18317, 18319])
def test_adopt_checks_generated_server_port_before_vault_write(tmp_path, monkeypatch, port):
    vault, runtime, _manifest = prepared_runtime(tmp_path)
    materialize(vault, tmp_path, port=port)
    _adopt_google_file(runtime)
    before = vault.vault_path.read_bytes()
    observed = []
    def listening(actual_port):
        observed.append(actual_port)
        return actual_port == port
    monkeypatch.setattr(cpa_runtime, "_runtime_is_listening", listening)
    with pytest.raises(cpa_runtime.AdoptError, match="runtime port is serving"):
        cpa_runtime.adopt(vault=vault, runtime_root=runtime)
    assert observed == [port]
    assert vault.vault_path.read_bytes() == before


@pytest.mark.parametrize("server", [None, {}, {"port": True}, {"port": 0},
                                    {"port": 65536}, {"port": "18319"}])
def test_adopt_unknown_server_port_refuses_without_probe(tmp_path, monkeypatch, server):
    import yaml
    vault, runtime, _manifest = prepared_runtime(tmp_path)
    _adopt_google_file(runtime)
    config_path = runtime / "config.yaml"
    config = yaml.safe_load(config_path.read_text())
    config["server"] = server
    config_path.write_text(yaml.safe_dump(config))
    before = vault.vault_path.read_bytes()
    observed = []
    monkeypatch.setattr(cpa_runtime, "_runtime_is_listening", lambda port: observed.append(port))
    with pytest.raises(cpa_runtime.AdoptError, match="runtime port invalid"):
        cpa_runtime.adopt(vault=vault, runtime_root=runtime)
    assert observed == []
    assert vault.vault_path.read_bytes() == before


@pytest.mark.parametrize("via_cli", [False, True])
def test_adopt_custom_port_consumes_bound_manifest(tmp_path, monkeypatch, capsys, via_cli):
    vault, runtime, manifest_path = prepared_runtime(tmp_path)
    materialize(vault, tmp_path, port=18319)
    path, payload = _adopt_google_file(runtime)
    observed = []
    def not_listening(port):
        observed.append(port)
        return False
    monkeypatch.setattr(cpa_runtime, "_runtime_is_listening", not_listening)
    if via_cli:
        monkeypatch.setattr(cpa_runtime, "_new_vault", lambda root: vault)
        assert cpa_runtime.main([
            "adopt", "--vault-root", str(tmp_path / "vault"),
            "--runtime-root", str(runtime), "--manifest", str(manifest_path),
        ]) == 0
        output = capsys.readouterr()
        assert "manifest_regeneration_required=true" in output.out
        assert payload["refresh_token"] not in output.out + output.err
    else:
        summary = cpa_runtime.adopt(
            vault=vault, runtime_root=runtime, manifest=manifest_path,
        )
        assert summary["manifest_regeneration_required"] is True
    assert observed == [18319]
    assert vault.decrypt()["auth_files"][path.name]["refresh_token"] == payload["refresh_token"]


@pytest.mark.parametrize("field", ["runtime_dir", "config_path", "port"])
def test_adopt_bound_manifest_mismatch_keeps_vault(tmp_path, field):
    vault, runtime, manifest_path = prepared_runtime(tmp_path)
    materialize(vault, tmp_path, port=18319)
    _adopt_google_file(runtime)
    manifest = json.loads(manifest_path.read_text())
    manifest[field] = True if field == "port" else str(tmp_path / "other-runtime")
    manifest_path.write_text(json.dumps(manifest))
    before = vault.vault_path.read_bytes()
    manifest_before = manifest_path.read_bytes()
    with pytest.raises(cpa_runtime.AdoptError, match="manifest"):
        cpa_runtime.adopt(vault=vault, runtime_root=runtime, manifest=manifest_path)
    assert vault.vault_path.read_bytes() == before
    assert manifest_path.read_bytes() == manifest_before


def test_managed_admission_does_not_upgrade_access_only(tmp_path):
    vault, runtime, _payload, _codex_name, _google = _prepare_codex_runtime(tmp_path)
    (runtime / "auth" / "codex-new.json").write_text(json.dumps(_full_codex_payload(account_id="new")))
    before = vault.vault_path.read_bytes()
    with pytest.raises(cpa_runtime.CheckpointError, match="handover"):
        cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, adopt_new=True)
    assert vault.vault_path.read_bytes() == before


def test_managed_login_arriving_after_scan_waits_for_next_checkpoint(tmp_path, monkeypatch):
    vault, runtime, _existing, first_name, _auth = _login_ready_runtime(tmp_path)
    collect = cpa_runtime._collect_new_auth
    second_name = "codex-after-scan.json"
    def scan(*args, **kwargs):
        result = collect(*args, **kwargs)
        (runtime / "auth" / second_name).write_text(json.dumps(
            _full_codex_payload(account_id="acct-after-scan")))
        return result
    monkeypatch.setattr(cpa_runtime, "_collect_new_auth", scan)
    cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, adopt_new=True)
    assert first_name in vault.decrypt()["auth_files"]
    assert second_name not in vault.decrypt()["auth_files"]
    cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, adopt_new=True)
    assert second_name in vault.decrypt()["auth_files"]


def test_vault_cli_failure_has_retryable_exit_75(tmp_path, monkeypatch):
    vault, runtime, _manifest = prepared_runtime(tmp_path)
    def fail():
        raise cpa_runtime.VaultError("synthetic")
    monkeypatch.setattr(vault, "decrypt", fail)
    monkeypatch.setattr(cpa_runtime, "_new_vault", lambda _root: vault)
    assert cpa_runtime.main(["checkpoint", "--vault-root", str(vault.root),
        "--runtime-root", str(runtime)]) == 75


def test_vault_transactions_serialize_before_read_modify_write(tmp_path, monkeypatch):
    vault, runtime, _manifest = prepared_runtime(tmp_path)
    first_entered, release_first, second_started, second_entered = (
        threading.Event() for _ in range(4))
    errors = []
    original = vault.decrypt

    def decrypt():
        if threading.current_thread().name == "first-checkpoint":
            first_entered.set()
            if not release_first.wait(2):
                raise AssertionError("Transaction release timeout")
        else:
            second_entered.set()
        return original()

    monkeypatch.setattr(vault, "decrypt", decrypt)
    def run(second=False):
        try:
            if second:
                second_started.set()
            cpa_runtime.checkpoint(vault=vault, runtime_root=runtime)
        except Exception as exc:
            errors.append(exc)
    first = threading.Thread(target=run, name="first-checkpoint")
    second = threading.Thread(target=lambda: run(True), name="second-checkpoint")
    first.start()
    try:
        assert first_entered.wait(2)
        second.start()
        assert second_started.wait(2)
        assert not second_entered.wait(0.05)
    finally:
        release_first.set()
        first.join(2)
        if second.ident is not None:
            second.join(2)
    assert not first.is_alive() and not second.is_alive()
    assert not errors
    assert second_entered.is_set()


def test_serve_consumes_real_checkpoint_login_and_crash_recovery(tmp_path, monkeypatch):
    """Actual helpers connect to serve; only CPA subprocess/GPG are synthetic."""
    vault, runtime, existing, recovered_name, _auth = _login_ready_runtime(tmp_path)
    ops = _load_cpa_ops()
    binary = tmp_path / "cpa-synthetic-binary"
    binary.write_bytes(b"synthetic")
    binary.chmod(0o700)
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    manifest_path = tmp_path / "runtime-manifest.json"
    actions = []

    def helper(action, _vault_root, _runtime_root, output, *, manifest_path=None):
        actions.append(action)
        if action == "checkpoint":
            return cpa_runtime.checkpoint(vault=vault, runtime_root=runtime,
                output=output, manifest=manifest_path, adopt_new=True)
        return cpa_runtime.materialize(vault=vault, runtime_root=runtime,
            output=output, binary_path=binary, binary_verifier=lambda _path: digest)

    periodic_name = "codex-periodic@example.invalid-plus.json"
    class Child:
        pid = 1_000_000_000  # Synthetic identity; never create/probe actual CPA process groups.
        returncode = None
        def __init__(self):
            self.polls = 6
        def poll(self):
            self.polls -= 1
            if self.polls <= 0:
                self.returncode = 0
            return self.returncode

    def spawn(*_args):
        # Recover prolite from residual runtime before first materialization.
        assert recovered_name in vault.decrypt()["auth_files"]
        (runtime / "auth" / periodic_name).write_text(json.dumps(
            _full_codex_payload(account_id="acct-periodic-3")))
        old_path = runtime / "auth" / existing
        rotated = json.loads(old_path.read_text())
        rotated["refresh_token"] = SECRET_FULL_REFRESH_ROTATED
        old_path.write_text(json.dumps(rotated))
        return Child()

    def group_exists(pid):
        assert pid == Child.pid
        return False

    monkeypatch.setattr(ops, "_run_helper", helper)
    monkeypatch.setattr(ops, "_spawn", spawn)
    monkeypatch.setattr(ops, "_owned_group_exists", group_exists)
    assert ops.serve(manifest_path, vault.root, runtime, checkpoint_interval=0.01) == 0
    assert actions[:2] == ["checkpoint", "materialize"]
    assert actions.count("checkpoint") >= 3  # Recovery, periodic and normal exit.
    saved = vault.decrypt()["auth_files"]
    assert periodic_name in saved and recovered_name in saved
    assert saved[existing]["refresh_token"] == SECRET_FULL_REFRESH_ROTATED
    materialize(vault, tmp_path, name="post-serve-reboot")
    assert (tmp_path / "post-serve-reboot" / "auth" / periodic_name).is_file()


def test_managed_admission_rejects_owned_identity_substitution(tmp_path):
    vault, runtime, existing, new_name, _auth = _login_ready_runtime(tmp_path)
    (runtime / "auth" / new_name).unlink()
    path = runtime / "auth" / existing
    raw = json.loads(path.read_text())
    raw["account_id"] = "substitute"
    path.write_text(json.dumps(raw))
    before = vault.vault_path.read_bytes()
    with pytest.raises(cpa_runtime.CheckpointError, match="identity changed"):
        cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, adopt_new=True)
    assert vault.vault_path.read_bytes() == before
