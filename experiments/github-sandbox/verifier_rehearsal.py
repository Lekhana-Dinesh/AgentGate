"""Synthetic-only fixture and operator assertions for the verifier Compose deployment."""
from __future__ import annotations

import json
import os
import socket
import ssl
import sys
import time
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

import httpx

import sandbox
from network import Fixture

REPO_ID, ISSUE_ID, ACTOR_ID, READER_ID = 781, 782, 783, 784
READERS = {
    1: "rehearsal-reader-first",
    2: "rehearsal-reader-second",
    3: "rehearsal-reader-wrong",
    4: "rehearsal-reader-unavailable",
    5: "rehearsal-reader-recovery",
    6: "rehearsal-reader-revocation",
}
ORIGIN = "https://api.github.com"
REPO_PATH = f"/repos/{sandbox.FIXTURE_REPOSITORY}"
REGISTRATION = UUID("7ed13fe0-aaf2-4898-8e45-00dbe0000001")


class Provider(Fixture):
    def reply(self, status, value):
        try:
            super().reply(status, value)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        from urllib.parse import urlsplit

        path = urlsplit(self.path).path
        if path == "/rehearsal/mutations" and self.client_address[0] == "127.0.0.1":
            self.reply(200, {"mutations": len(self.comments)})
            return
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        if token not in READERS.values():
            self.reply(403, {})
        elif token == READERS[4]:
            self.reply(503, {})
        elif path == "/user":
            if token == READERS[6]:
                time.sleep(3.2)
            self.reply(200, {"id": 999 if token == READERS[3] else READER_ID})
        elif path == REPO_PATH:
            self.reply(200, {"id": REPO_ID, "full_name": sandbox.FIXTURE_REPOSITORY})
        elif path == sandbox.ISSUE_PATH:
            self.reply(200, {"id": ISSUE_ID, "number": sandbox.ISSUE, "repository_url": ORIGIN + REPO_PATH})
        elif path == sandbox.ISSUE_PATH + "/comments":
            self.reply(200, [self.comment(item) for item in self.comments])
        else:
            self.reply(404, {})

    @staticmethod
    def comment(item):
        return {**item, "user": {"id": ACTOR_ID}, "issue_url": ORIGIN + sandbox.ISSUE_PATH}


def provider():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/run/fixture-tls/ca.pem", "/run/fixture-tls/provider-key.pem")
    with ThreadingHTTPServer(("0.0.0.0", 443), Provider) as server:  # nosec B104 - private rehearsal
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.serve_forever()


def generate():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization as s
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    root = Path("/output")
    tls = root / "tls"
    tls.mkdir()
    credentials = root / "verifier" / "readers"
    credentials.mkdir(parents=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    app_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "api.github.com")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(hours=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("api.github.com")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    (tls / "ca.pem").write_bytes(cert.public_bytes(s.Encoding.PEM))
    for path, private in ((tls / "provider-key.pem", key), (root / "app-key.pem", app_key)):
        path.write_bytes(private.private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption()))
    for version, token in READERS.items():
        (credentials / f"AGENTGATE_VERIFIER_READER_{REGISTRATION.hex.upper()}_V{version}").write_text(
            token, encoding="ascii",
        )


def mutation_count():
    context = ssl.create_default_context(cafile="/run/fixture-tls/ca.pem")
    with socket.create_connection(("127.0.0.1", 443), timeout=4) as plain:
        with context.wrap_socket(plain, server_hostname="api.github.com") as secure:
            secure.sendall(b"GET /rehearsal/mutations HTTP/1.0\r\nHost: api.github.com\r\n\r\n")
            stream = secure.makefile("rb")
            raw = stream.read(4096)
    return json.loads(raw.split(b"\r\n\r\n", 1)[1])


def metrics():
    response = httpx.get("http://127.0.0.1:8000/metrics", trust_env=False, timeout=4)
    response.raise_for_status()
    samples = response.text.splitlines()
    assert 'agentgate_verifications_current{state="observed_success"} 1.0' in samples
    assert 'agentgate_verifications_current{state="pending"} 0.0' in samples
    return {"metrics_observed": True}


def setup(passwords):
    from app.db.session import SessionLocal
    from app.core.enums import AuditActorType
    from app.models import Tenant
    from app.services.audit_service import AuditService
    from sqlalchemy import select

    sandbox.provider_base = lambda: ORIGIN
    identity = sandbox.setup("12345", "67890", passwords)
    with SessionLocal.begin() as db:
        tenant = db.scalar(select(Tenant).where(Tenant.slug == sandbox.TENANT))
        outside = Tenant(name="Unrelated synthetic tenant", slug="outside-verifier", plan="test")
        db.add(outside)
        db.flush()
        AuditService().create_event(
            db, tenant_id=outside.id, actor_type=AuditActorType.SYSTEM, actor_id=None,
            event_type="rehearsal.outside", resource_type="tenant", resource_id=outside.id,
        )
        return {**identity, "tenant_id": tenant.id}


def enroll(version, enabled):
    from app.db.session import SessionLocal
    from app.models import Tenant, Tool
    from app.services.execution_authorization import timestamp
    from app.services.verification_binding import ReaderBinding, set_reader_binding
    from sqlalchemy import select

    with SessionLocal.begin() as db:
        tenant = db.scalar(select(Tenant).where(Tenant.slug == sandbox.TENANT))
        tool = db.scalar(select(Tool).where(Tool.tenant_id == tenant.id, Tool.name == sandbox.TOOL))
        set_reader_binding(db, tenant.id, ReaderBinding(
            enabled=enabled, reader_id=REGISTRATION, version=version, connector_id=tool.id,
            connector_version=timestamp(tool.updated_at), installation_id=67890,
            repository=sandbox.FIXTURE_REPOSITORY, repository_id=REPO_ID, issue_number=sandbox.ISSUE,
            issue_id=ISSUE_ID, actor_id=ACTOR_ID, reader_user_id=READER_ID,
        ))
    return {"enrolled": enabled}


def arm_recovery_fault():
    from app.db.session import SessionLocal
    from sqlalchemy import text

    # Give the operator time to kill the verifier after its lease commits and before its
    # publication transaction commits. Only the synthetic recovery case is delayed.
    with SessionLocal.begin() as db:
        db.execute(text("""
            CREATE FUNCTION rehearsal_delay_publication() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM pg_sleep(7);
                RETURN NEW;
            END;
            $$
        """))
        db.execute(text("""
            CREATE TRIGGER rehearsal_delay_publication BEFORE INSERT ON verification_observations
            FOR EACH ROW WHEN (NEW.reader_version = 5 AND NEW.attempt = 1 AND NEW.result = 'observed_success')
            EXECUTE FUNCTION rehearsal_delay_publication()
        """))
    return {"fault_armed": True}


def drive(settings, expected, call_id=None):
    from app.db.session import SessionLocal
    from app.models import AuditEvent, OperationVerification, VerificationObservation
    from app.services.verification_binding import MARKER
    from sqlalchemy import func, select

    api = sandbox.api
    args = {
        "email": sandbox.REVIEWER, "password": settings["reviewer_password"], "tenant_slug": sandbox.TENANT,
    }
    with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False, timeout=10) as client:
        reviewer = api(client, "POST", "/v1/auth/login", json=args)
        client.headers["Authorization"] = f"Bearer {reviewer['access_token']}"
        if call_id is None:
            proposal = sandbox.propose(settings, lost=True)
            call_id = proposal["tool_call_id"]
            approval = next(item for item in api(client, "GET", "/v1/approvals?status=pending")
                            if item["tool_call_id"] == call_id)
            authorized = sandbox.read_pending_arguments(call_id, approval["tenant_id"])
            plain, marker = authorized["body"].rsplit("\n\n", 1)
            assert plain == sandbox.body_for(proposal["marker"]) and MARKER.fullmatch(marker)
            assert authorized["repository"] == sandbox.FIXTURE_REPOSITORY and authorized["number"] == sandbox.ISSUE
            approval = api(client, "POST", f"/v1/approvals/{approval['id']}/approve", json={"execute_now": True})
            job_id = approval["execution_status"]["job"]["id"]
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                job = api(client, "GET", f"/v1/jobs/{job_id}")
                if job["execution_outcome"] == "unknown":
                    break
                time.sleep(0.2)
            else:
                raise AssertionError("Expected lost-response execution.")
            assert job["attempts"] == 1 and not job["can_retry"]
            api(client, "POST", f"/v1/operations/{call_id}/verification")
            if expected in ("created", "revoke_claim"):
                if expected == "revoke_claim":
                    wait_for_claim(call_id)
                    enroll(6, False)
                return {"call_id": call_id, "execution_outcome": "unknown"}
        deadline = time.monotonic() + 50
        while time.monotonic() < deadline:
            status = api(client, "GET", f"/v1/operations/{call_id}/verification")
            if status["verification_state"] == expected:
                job = api(client, "GET", f"/v1/jobs/{status['execution_job_id']}")
                assert job["execution_outcome"] == "unknown" and job["attempts"] == 1
                result = {key: status[key] for key in ("execution_outcome", "verification_state", "attempts", "reason")}
                if expected == "cancelled":
                    assert status["observation"] is None
                if expected == "observed_success":
                    with SessionLocal() as db:
                        row = db.get(OperationVerification, status["id"])
                        evidence = db.get(VerificationObservation, status["observation"]["id"])
                        audit = db.get(AuditEvent, evidence.audit_event_id)
                        assert row.state == evidence.result == "observed_success"
                        assert audit.resource_id == row.id and audit.event_type == "verification.observed"
                        result["expired_leases"] = db.scalar(select(func.count()).select_from(
                            VerificationObservation,
                        ).where(
                            VerificationObservation.verification_id == row.id,
                            VerificationObservation.reason == "lease_expired",
                        ))
                return result
            if status["verification_state"] != "pending":
                raise AssertionError("Unexpected terminal verification.")
            time.sleep(0.25)
    raise AssertionError("Timed out waiting for verification.")


def probe():
    from app.verification_worker import secret, verify_database_role, verify_tenant_scope
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import DBAPIError

    assert not Path("/run/secrets/github-app-key").exists()
    assert os.getuid() == 65532
    assert "AGENTGATE_GITHUB_APP_PRIVATE_KEY" not in os.environ
    assert "AGENTGATE_DATABASE_URL" not in os.environ and "AGENTGATE_SECRET_KEY" not in os.environ
    tenant = os.environ["AGENTGATE_VERIFIER_TENANT_ID"]
    engine = create_engine(secret("AGENTGATE_VERIFIER_DATABASE_URL"), hide_parameters=True)
    with engine.connect() as db:
        verify_database_role(db)
        assert verify_tenant_scope(db, tenant) is not None
        assert db.scalar(text("SELECT count(*) FROM tenants")) == 1
        assert db.scalar(text("SELECT has_column_privilege('operation_verifications', 'generation', 'UPDATE')"))
        assert db.scalar(text("SELECT has_table_privilege('verification_observations', 'INSERT')"))
        for table in ("operation_verifications", "audit_events", "tool_calls"):
            assert db.scalar(text(f"SELECT count(*) FROM {table} WHERE tenant_id <> :id"), {"id": tenant}) == 0  # nosec B608
    for sql in (
        "SELECT config FROM tools", "SELECT request_payload FROM tool_calls", "SELECT payload FROM jobs",
        "SELECT id FROM verification_observations", "UPDATE verification_observations SET result = 'inconclusive'",
        "UPDATE audit_events SET event_type = 'verification.finished'",
        """INSERT INTO audit_events (id, tenant_id, actor_type, event_type, resource_type, metadata, created_at)
           VALUES ('b43e9254-aba2-4ab5-ba39-3d7bce3eb454', :tenant, 'system', 'rehearsal.forbidden',
                   'operation_verification', '{}', now())""",
    ):
        try:
            with engine.begin() as db:
                db.execute(text(sql), {"tenant": tenant} if ":tenant" in sql else {})
                raise AssertionError("Forbidden SQL unexpectedly permitted.")
        except DBAPIError as exc:
            assert exc.orig.sqlstate == "42501"
    engine.dispose()
    for destination in (("worker", 8000), ("api", 8000), ("fixture", 443), (sys.argv[2], 443)):
        try:
            with socket.create_connection(destination, timeout=1):
                raise AssertionError("Direct access unexpectedly permitted.")
        except OSError:
            pass
    with socket.create_connection(("verifier-egress", 3128), timeout=4) as relay:
        relay.sendall(b"CONNECT fixture:443 HTTP/1.1\r\nHost: fixture:443\r\n\r\n")
        assert relay.recv(128).startswith(b"HTTP/1.1 403")
    return {"isolated_network": True, "scoped_database": True, "mutation_credentials_absent": True}


def wait_for_claim(call_id):
    from app.db.session import SessionLocal
    from app.models import OperationVerification
    from sqlalchemy import select

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with SessionLocal() as db:
            leased = db.scalar(select(OperationVerification.lease_id).where(
                OperationVerification.tool_call_id == call_id,
            ))
        if leased:
            return {"claimed": True}
        time.sleep(0.1)
    raise AssertionError("No active lease.")


def main():
    if not __debug__:
        raise RuntimeError("The rehearsal requires Python assertions to be enabled.")
    command = sys.argv[1]
    if command == "generate":
        generate()
        return
    if sandbox.mode() != "synthetic":
        raise ValueError("Synthetic mode required.")
    if command == "provider":
        provider()
        return
    if command == "setup":
        result = setup(json.load(sys.stdin))
    elif command == "enroll":
        result = enroll(int(sys.argv[2]), sys.argv[3] == "on")
    elif command == "arm-recovery-fault":
        result = arm_recovery_fault()
    elif command == "drive":
        result = drive(json.load(sys.stdin), sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
    elif command == "probe":
        result = probe()
    elif command == "mutations":
        result = mutation_count()
    elif command == "metrics":
        result = metrics()
    elif command == "wait-claim":
        result = wait_for_claim(sys.argv[2])
    else:
        raise ValueError("Unknown rehearsal command.")
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Synthetic verifier rehearsal assertion failed.") from None
