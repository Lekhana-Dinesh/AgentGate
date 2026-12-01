"""Disposable fixtures and assertions for the packaged assurance rehearsal."""
from __future__ import annotations

import json
import os
import socket
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import compare_digest, token_hex
from uuid import UUID, uuid4

import httpx
import jwt

import sandbox
import verifier_rehearsal as verifier
from network import INSTALLATION_PATH

NAMESPACE = "synthetic-cases"
ORIGIN = "https://case-authority.test"
CASES = ("defining", "wrong_identity", "unavailable", "stale", "conflict", "redirect", "revoke", "delete")
api = sandbox.api


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def generate():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    from app.services.execution_authorization import review_receipt_key
    from app.services.upstream_event_service import event_fingerprint_key

    verifier.generate()
    root = Path("/output")
    app_key = serialization.load_pem_private_key((root / "app-key.pem").read_bytes(), password=None)
    (root / "tls" / "app-public.pem").write_bytes(app_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    ))
    authority = root / "case-provider"
    evaluator = root / "evaluator"
    (evaluator / "readers").mkdir(parents=True)
    (root / "issuer").mkdir()
    authority.mkdir()
    identifiers = {"issuer_id": str(uuid4()), "reader_id": str(uuid4())}
    events = {name: {"type": "case.note_ready.v1", "event_id": str(uuid4()),
                    "note": sandbox.body_for(f"agentgate-sandbox-lost-{uuid4().hex}")} for name in CASES}
    reader_key, issuer_key = token_hex(32), token_hex(32)
    (evaluator / "readers" / f"{UUID(identifiers['reader_id']).hex}_v1").write_text(reader_key, encoding="ascii")
    (evaluator / "evidence-key").write_text(os.environ["REHEARSAL_EVIDENCE_KEY"], encoding="ascii")
    (evaluator / "review-key").write_text(review_receipt_key().hex(), encoding="ascii")
    (evaluator / "event-key").write_text(event_fingerprint_key().hex(), encoding="ascii")
    (root / "issuer" / "fixture.json").write_text(json.dumps({
        "issuer_id": identifiers["issuer_id"], "issuer_key": issuer_key, "events": events,
    }), encoding="utf-8")
    (authority / "fixture.json").write_text(json.dumps({**identifiers, "reader_key": reader_key,
                                                      "events": events}), encoding="utf-8")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "case-authority.test")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(hours=2))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("case-authority.test")]), critical=False)
            .sign(key, hashes.SHA256()))
    public_cert = cert.public_bytes(serialization.Encoding.PEM)
    (evaluator / "case-ca.pem").write_bytes(public_cert)
    (authority / "case-cert.pem").write_bytes(public_cert)
    (authority / "case-key.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))


class Authority(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def respond(self, status, value):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        self.respond(405, {})

    def do_GET(self):
        tenant = os.environ["CASE_TENANT_ID"]
        fixture = self.server.fixture
        authorization = f"Bearer agcase1.{fixture['reader_id']}.1.{fixture['reader_key']}"
        if not compare_digest(self.headers.get("Authorization", ""), authorization):
            return self.respond(403, {})
        item = next(((name, row) for name, row in fixture["events"].items()
                     if self.path == f"/v1/tenants/{tenant}/namespaces/{NAMESPACE}/events/{row['event_id']}"), None)
        nonce = self.headers.get("X-AgentGate-Read-Nonce", "")
        if not item or not nonce:
            return self.respond(404, {})
        mode, event = item
        if mode == "unavailable":
            return self.respond(503, {})
        if mode == "redirect":
            self.send_response(302)
            self.send_header("Location", f"{ORIGIN}/other-resource")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if mode in {"revoke", "delete"}:
            time.sleep(2.2)
        if mode == "conflict":
            event = {**event, "note": "Different synthetic historical note"}
        stamp = ("2020-01-01T00:00:00Z" if mode == "stale"
                 else datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
        self.respond(200, {
            "tenant_id": tenant, "namespace": NAMESPACE, "issuer_id": fixture["issuer_id"],
            "reader_id": str(uuid4()) if mode == "wrong_identity" else fixture["reader_id"], "reader_version": 1,
            "nonce": nonce, "snapshot_at": stamp, "event": event,
        })


def provider():
    root = Path("/run/case-provider")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(root / "case-cert.pem", root / "case-key.pem")
    with ThreadingHTTPServer(("0.0.0.0", 443), Authority) as server:  # nosec B104 - private rehearsal network
        server.fixture = load(root / "fixture.json")
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.serve_forever()


class GitHub(verifier.Provider):
    def do_POST(self):
        if self.path == INSTALLATION_PATH:
            try:
                jwt.decode(self.headers.get("Authorization", "").removeprefix("Bearer "), self.server.app_public,
                           algorithms=["RS256"], issuer="12345", options={"require": ["iat", "exp", "iss"]})
            except jwt.InvalidTokenError:
                return self.reply(403, {})
        super().do_POST()


def github_provider():
    root = Path("/run/fixture-tls")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(root / "ca.pem", root / "provider-key.pem")
    with ThreadingHTTPServer(("0.0.0.0", 443), GitHub) as server:  # nosec B104 - private rehearsal network
        server.app_public = (root / "app-public.pem").read_text(encoding="ascii")
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.serve_forever()


def github_boundary():
    result = verifier.probe()
    context = ssl.create_default_context(cafile="/run/fixture-ca.pem")
    with httpx.Client(base_url=verifier.ORIGIN, verify=context, proxy="http://verifier-egress:3128",
                      headers={"Authorization": f"Bearer {verifier.READERS[1]}"},
                      trust_env=False, timeout=4) as client:
        assert client.get("/user").status_code == 200
        assert client.post(INSTALLATION_PATH).status_code == 403
        assert client.post(f"{sandbox.ISSUE_PATH}/comments").status_code == 403
    return {**result, "reader_write_and_token_issue_denied": True}


def deliver(mode, state):
    fixture = load("/run/case-issuer/fixture.json")
    event = fixture["events"][mode]

    def send(_):
        with httpx.Client(base_url="http://api:8000", trust_env=False, timeout=5) as client:
            return api(client, "POST", "/v1/upstream-events", json=event, headers={
                "Authorization": f"Bearer agup1.{fixture['issuer_id']}.1.{fixture['issuer_key']}",
            })

    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = pool.map(send, range(2))
    assert left == right and left["consumed"] == (state == "consumed")
    return left


def login(client, who, settings):
    session = api(client, "POST", "/v1/auth/login", json={
        "email": getattr(sandbox, who.upper()), "password": settings[f"{who}_password"], "tenant_slug": sandbox.TENANT,
    })
    client.headers["Authorization"] = f"Bearer {session['access_token']}"


def setup(settings):
    from sqlalchemy import select

    from app.db.session import SessionLocal
    from app.models import Tenant, Tool
    from app.services.case_assurance_service import set_case_reader
    from app.services.upstream_event_service import register

    first = verifier.setup(settings)
    verifier.enroll(1, True)
    with SessionLocal.begin() as db:
        tenant = first["tenant_id"]
        tool = db.scalar(select(Tool.id).where(Tool.tenant_id == tenant, Tool.name == sandbox.TOOL))
        register(db, issuer_id=settings["issuer_id"], tenant_id=tenant, namespace=NAMESPACE,
                 connector_id=tool, repository=sandbox.FIXTURE_REPOSITORY, issue_number=sandbox.ISSUE,
                 key=settings["issuer_key"])
        # Registration is visible after flush. Provisioning remains in one trusted transaction.
        db.flush()
        set_case_reader(db, tenant_id=tenant, issuer_id=settings["issuer_id"], reader_id=settings["reader_id"],
                        expected_version=0, key=settings["reader_key"])
        outside = db.scalar(select(Tenant.id).where(Tenant.slug == "outside-verifier"))
    with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False, timeout=8) as client:
        login(client, "owner", settings)
        second = api(client, "POST", "/v1/agents", json={
            "name": "Independent case agent", "environment": "staging", "allowed_tools": [sandbox.TOOL],
            "allowed_data_classes": ["customer_visible"], "risk_level": "high",
        })
        key = api(client, "POST", f"/v1/agents/{second['id']}/api-keys", json={
            "name": "Second disposable key", "expires_in_days": 1, "scopes": ["gateway:invoke"],
        })
    return {"tenant_id": tenant, "outside_tenant": outside,
            "agents": [[first["agent_id"], first["api_key"]], [second["id"], key["api_key"]]]}


def propose(settings):
    from app.services.verification_binding import MARKER

    expected = {"repository": sandbox.FIXTURE_REPOSITORY, "number": sandbox.ISSUE, "body": settings["event"]["note"]}

    def send(agent):
        agent_id, key = agent
        with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False, timeout=12) as client:
            return client.post("/v1/gateway/tool-call", headers={"X-API-Key": key}, json={
                "agent_id": agent_id, "tool_name": sandbox.TOOL, "action_name": sandbox.OPERATION,
                "business_operation_id": settings["operation_id"], "original_intent": "Post the case note.",
                "arguments": expected, "data_classifications": ["customer_visible"],
            })

    with ThreadPoolExecutor(max_workers=2) as pool:
        approved_candidate, duplicate = sorted(pool.map(send, settings["agents"]), key=lambda item: item.status_code)
    assert approved_candidate.status_code == 200, approved_candidate.status_code
    assert duplicate.status_code == 409 and "business_operation_already_admitted" in duplicate.text
    decision = approved_candidate.json()
    assert decision["status"] == "pending_approval" and not decision["executed"]
    call_id = decision["tool_call_id"]
    with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False, timeout=8) as client:
        login(client, "reviewer", settings)
        approval = next(item for item in api(client, "GET", "/v1/approvals?status=pending")
                        if item["tool_call_id"] == call_id)
        actual = sandbox.read_pending_arguments(call_id, approval["tenant_id"])
        plain, marker = actual["body"].rsplit("\n\n", 1)
        assert MARKER.fullmatch(marker) and {**actual, "body": plain} == expected
        approved = api(client, "POST", f"/v1/approvals/{approval['id']}/approve", json={"execute_now": True})
        job_id = approved["execution_status"]["job"]["id"]
        poll(lambda: api(client, "GET", f"/v1/jobs/{job_id}"),
             lambda row: row["execution_outcome"] == "unknown" and row["attempts"] == 1 and not row["can_retry"])
        api(client, "POST", f"/v1/operations/{call_id}/verification")
    result = verifier.drive(settings, "observed_success", call_id)
    return {**result, "call_id": call_id, "job_id": job_id}


def poll(func, success, seconds=25):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = func()
        if success(value):
            return value
        time.sleep(0.15)
    raise AssertionError("Rehearsal timed out waiting for state.")


def assessment(settings, call_id, expected):
    from sqlalchemy import select

    from app.db.session import SessionLocal
    from app.models import AuditEvent, CaseAssessment, Job, OperationVerification

    with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False, timeout=8) as client:
        login(client, "reviewer", settings)
        outcome = poll(lambda: api(client, "GET", f"/v1/operations/{call_id}/case-assessment"),
                       lambda row: row["current_reason"] == "assessment_expired" if expected == "expired"
                       else row["state"] == expected, seconds=125 if expected == "expired" else 6)
    with SessionLocal() as db:
        row = db.get(CaseAssessment, outcome["id"])
        verification = db.get(OperationVerification, row.verification_id)
        assert db.get(Job, verification.execution_job_id).payload["execution_outcome"] == "unknown"
        events = db.scalars(select(AuditEvent).where(AuditEvent.resource_id == row.id)).all()
        assert any(event.event_type == "case_assurance.assessed" and event.metadata_json["state"] == row.state
                   and event.metadata_json["downstream_observation_id"] == (
                       outcome["downstream_observation"]["id"] if outcome["downstream_observation"] else None
                   ) for event in events)
        if expected in {"observed_consistent", "expired"}:
            assert outcome["upstream_observation"]["result"] == "matched"
            assert len(outcome["upstream_observation"]["snapshot_times"]) == 2
            assert outcome["downstream_observation"]["result"] == "observed_success"
        return {**{key: outcome[key] for key in ("state", "reason", "current_state", "current_reason", "attempts",
                                                "operation_id", "upstream_event_id")},
                "lease_expiry_events": sum(event.event_type == "case_assurance.lease_expired" for event in events)}


def lifecycle(call_id, action):
    from sqlalchemy import select, text

    from app.db.session import SessionLocal
    from app.models import CaseAssessment, OperationVerification, ToolCall

    if action == "arm":
        with SessionLocal.begin() as db:
            # Pause the first publication after the HTTPS reads. Only the disposable database has this trigger.
            db.execute(text("""
                CREATE FUNCTION rehearse_case_crash() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF OLD.attempts = 1 AND NEW.state = 'observed_consistent' THEN PERFORM pg_sleep(6); END IF;
                    RETURN NEW;
                END $$;
                CREATE TRIGGER zz_rehearse_case_crash BEFORE UPDATE ON case_assessments
                FOR EACH ROW EXECUTE FUNCTION rehearse_case_crash()
            """))
    elif action == "claimed":
        def lease():
            with SessionLocal() as db:
                return db.scalar(select(CaseAssessment.lease_started_at).join(
                    OperationVerification, OperationVerification.id == CaseAssessment.verification_id,
                ).where(OperationVerification.tool_call_id == call_id))
        assert poll(lease, bool, seconds=10)
    elif action == "delete":
        with SessionLocal.begin() as db:
            db.delete(db.get(ToolCall, call_id))
    return {"lifecycle": action}


def boundary(outside, github_ip):
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import DBAPIError

    from app.case_assurance_worker import SECRETS, verify_evaluator_role
    from app.verification_worker import read_secret_file

    tenant = UUID(os.environ["AGENTGATE_CASE_EVALUATOR_TENANT_ID"])
    assert os.getuid() == 65532 and not os.access("/app", os.W_OK)
    assert not set(os.environ) & {"AGENTGATE_SECRET_KEY", "AGENTGATE_DATABASE_URL", "AGENTGATE_GITHUB_APP_PRIVATE_KEY"}
    assert not any(path.exists() for path in map(Path, ("/run/secrets/github-app-key", "/run/verifier-secrets",
                                                       "/run/case-issuer", "/run/case-provider")))
    url = make_url(read_secret_file(SECRETS / "database-url"))
    engine = create_engine(url, hide_parameters=True)
    with engine.begin() as db:
        role = verify_evaluator_role(db, tenant)
        assert db.scalar(text("SELECT case_evaluator_source(:tenant, NULL)"), {"tenant": outside}) is None
        assert db.scalar(text("SELECT count(*) FROM audit_events WHERE tenant_id = :tenant"), {"tenant": outside}) == 0
        assert db.scalar(text("SELECT count(*) FROM case_assessments WHERE tenant_id = :tenant"), {"tenant": outside}) == 0
    for sql in (
        "SELECT request_payload FROM tool_calls", "SELECT payload FROM jobs", "SELECT config FROM tools",
        "SELECT credential_digest FROM upstream_issuers", "SELECT id FROM verification_observations",
        "UPDATE verification_observations SET result = 'inconclusive'",
        "UPDATE business_operations SET admitted_call_id = NULL", "UPDATE case_assessments SET deadline=now()",
        "DELETE FROM case_assessments", "UPDATE audit_events SET event_type='case_assurance.assessed'",
    ):
        try:
            with engine.begin() as db:
                db.execute(text(sql))
            raise AssertionError("Forbidden SQL succeeded.")
        except DBAPIError as error:
            assert error.orig.sqlstate == "42501"
    invalid = create_engine(url.set(password=token_hex(32)), hide_parameters=True)
    try:
        with invalid.connect():
            raise AssertionError("Invalid database password was accepted.")
    except DBAPIError as error:
        assert "password authentication failed" in str(error.orig)
    finally:
        invalid.dispose()
        engine.dispose()
    for destination in ((github_ip, 443), ("api", 8000), ("verifier-egress", 3128), ("192.0.2.53", 443)):
        try:
            with socket.create_connection(destination, timeout=1):
                raise AssertionError("Unexpected evaluator egress.")
        except OSError:
            pass
    context = ssl.create_default_context(cafile=SECRETS / "case-ca.pem")
    with httpx.Client(base_url=ORIGIN, verify=context, trust_env=False, timeout=3) as client:
        assert client.get("/").status_code == 403
        assert client.post("/").status_code == 405
    for tls, name, message in ((ssl.create_default_context(), "case-authority.test", "self-signed"),
                               (context, "unrelated.test", "Hostname mismatch")):
        try:
            with socket.create_connection(("case-authority.test", 443), timeout=3) as raw:
                with tls.wrap_socket(raw, server_hostname=name):
                    raise AssertionError("Invalid TLS peer was accepted.")
        except ssl.SSLCertVerificationError as error:
            assert message in error.verify_message
    return {"database_role": role, "invalid_login_rejected": True, "tls_boundaries": True,
            "restricted_sql": True, "isolated_network": True, "read_only_provider": True}


def fence():
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import DBAPIError

    from app.case_assurance_worker import SECRETS
    from app.verification_worker import read_secret_file

    engine = create_engine(read_secret_file(SECRETS / "database-url"), hide_parameters=True)
    try:
        with engine.begin() as db:
            row = db.execute(text("""
                SELECT id, clock_timestamp() >= lease_started_at + interval '15 seconds'
                FROM case_assessments WHERE state = 'pending'
            """)).one()
            assert row[1]
            db.execute(text("""
                UPDATE case_assessments SET state = 'observed_consistent', reason = 'case_note_effect_matched',
                    lease_id = NULL, lease_started_at = NULL, downstream_attempt = 1,
                    recorded_at = clock_timestamp(), fresh_until = clock_timestamp() + interval '30 seconds',
                    upstream_evidence = '{"result":"matched"}' WHERE id = :id
            """), {"id": row[0]})
            raise AssertionError("The expired lease was accepted by PostgreSQL.")
    except DBAPIError as error:
        assert error.orig.sqlstate == "23514" and "assessment has no current claim" in str(error.orig)
        return {"stale_publication_rejected": True}
    finally:
        engine.dispose()


def main():
    action, *args = sys.argv[1:]
    if action in {"generate", "provider", "github-provider"}:
        {"generate": generate, "provider": provider, "github-provider": github_provider}[action]()
        return
    if action == "setup":
        result = setup(json.load(sys.stdin))
    elif action == "propose":
        result = propose(json.load(sys.stdin))
    elif action == "assessment":
        result = assessment(json.load(sys.stdin), *args)
    elif action == "github-boundary":
        result = github_boundary()
    else:
        result = {"deliver": deliver, "lifecycle": lifecycle, "boundary": boundary, "fence": fence}[action](*args)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
