from pathlib import Path
from uuid import UUID

import pytest

from app.services.verification_binding import ReaderBinding
from app.verification_health import ready
from app.verification_worker import reader_token, require_proxy, secret, worker_evidence_key


def binding():
    return ReaderBinding(
        enabled=True, reader_id=UUID("7ed13fe0-aaf2-4898-8e45-00dbe0000001"), version=2,
        connector_id=UUID("7ed13fe0-aaf2-4898-8e45-00dbe0000002"), connector_version=1.0,
        installation_id=1, repository="fixture/sandbox", repository_id=2, issue_number=1,
        issue_id=3, actor_id=4, reader_user_id=5,
    )


def test_reader_directory_has_no_environment_fallback(tmp_path, monkeypatch):
    reference = "AGENTGATE_VERIFIER_READER_7ED13FE0AAF248988E4500DBE0000001_V2"
    monkeypatch.setenv(reference, "synthetic_env_reader")
    monkeypatch.setenv("AGENTGATE_VERIFIER_READER_DIR", str(tmp_path))
    assert reader_token(binding()) is None
    (tmp_path / reference).write_text("synthetic_scoped_reader\r\n", encoding="ascii")
    assert reader_token(binding()) == "synthetic_scoped_reader"
    (tmp_path / reference).write_text("x" * 515, encoding="ascii")
    assert reader_token(binding()) is None
    (tmp_path / reference).write_text("invalid header syntax", encoding="ascii")
    assert reader_token(binding()) is None


def test_dedicated_secret_file_rejects_ambiguous_configuration(tmp_path, monkeypatch):
    path = tmp_path / "database-url"
    path.write_text("synthetic-disposable-role-uri", encoding="ascii")
    monkeypatch.setenv("AGENTGATE_DATABASE_URL", "synthetic-main-role-uri")
    monkeypatch.setenv("AGENTGATE_VERIFIER_DATABASE_URL_FILE", str(path))
    assert secret("AGENTGATE_VERIFIER_DATABASE_URL") == "synthetic-disposable-role-uri"
    monkeypatch.setenv("AGENTGATE_VERIFIER_DATABASE_URL", "synthetic-conflicting-source")
    assert secret("AGENTGATE_VERIFIER_DATABASE_URL") == ""


def test_disabled_worker_does_not_load_evidence_key(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTGATE_EXECUTION_VERIFICATION_ENABLED", "false")
    monkeypatch.setenv("AGENTGATE_VERIFICATION_EVIDENCE_KEY", "c" * 64)
    monkeypatch.setenv("AGENTGATE_VERIFICATION_EVIDENCE_KEY_FILE", str(tmp_path / "missing"))
    assert worker_evidence_key() is None


@pytest.mark.parametrize("value", [
    "", "https://proxy:3128", "http://user@proxy:3128", "http://proxy:3128/",
    "http://proxy:3128?unexpected", "http://proxy:70000", "http://proxy",
])
def test_proxy_requires_an_explicit_endpoint_without_credentials(value):
    with pytest.raises(ValueError):
        require_proxy(value)
    assert require_proxy("http://verifier-egress:3128") == "http://verifier-egress:3128"


def test_readiness_requires_recent_successful_poll(tmp_path: Path, monkeypatch):
    marker = tmp_path / "ready"
    monkeypatch.setattr("app.verification_health.READY_FILE", marker)
    monkeypatch.setattr("app.verification_health.time.monotonic", lambda: 100.0)
    assert not ready()
    marker.write_text("90.0", encoding="ascii")
    assert ready()
    for value in ("54.0", "101.0", "nan", "malformed"):
        marker.write_text(value, encoding="ascii")
        assert not ready()
