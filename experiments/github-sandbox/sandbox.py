from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx

FIXTURE_REPOSITORY = "example-org/agentgate-sandbox"
REPOSITORY = (
    os.environ.get("SANDBOX_REPOSITORY", "")
    if os.environ.get("SANDBOX_MODE") == "live"
    else FIXTURE_REPOSITORY
)
ISSUE = 1
TOOL = "GitHubSandbox"
OPERATION = "comment_on_issue_or_pr"
TENANT = "github-sandbox"
OWNER = "owner@sandbox.example.com"
REVIEWER = "reviewer@sandbox.example.com"
GITHUB_BASE = "https://api.github.com"
FIXTURE_BASE = "http://fixture:8080"
FIXTURE_OBSERVER_TOKEN = "local-fixture-observer"
FIXTURE_BOT = "agentgate-fixture[bot]"
ISSUE_PATH = f"/repos/{REPOSITORY}/issues/{ISSUE}"
MARKER_PATTERN = re.compile(r"agentgate-sandbox-(?:normal|lost)-[a-f0-9]{32}")


class SandboxError(Exception):
    """An operator-facing error with a message constructed by this runner."""


def mode() -> str:
    value = os.environ.get("SANDBOX_MODE", "synthetic")
    if value not in {"synthetic", "live"}:
        raise SandboxError("SANDBOX_MODE must be synthetic or live.")
    if value == "live" and not re.fullmatch(
        r"[a-zA-Z0-9-]+/agentgate-sandbox", REPOSITORY
    ):
        raise SandboxError(
            "Set SANDBOX_REPOSITORY to the live owner's agentgate-sandbox repository."
        )
    return value


def provider_base() -> str:
    return FIXTURE_BASE if mode() == "synthetic" else GITHUB_BASE


def body_for(marker: str) -> str:
    if not MARKER_PATTERN.fullmatch(marker):
        raise SandboxError("Use the full marker returned by propose.")
    return f"AgentGate sandbox verification. Marker: {marker}"


def api(client: httpx.Client, method: str, path: str, **kwargs):
    response = client.request(method, path, **kwargs)
    if not response.is_success:
        raise SandboxError(f"AgentGate returned HTTP {response.status_code}.")
    return response.json()


def setup(app_id: str, installation_id: str, passwords: dict) -> dict:
    if (
        not app_id.isascii()
        or not app_id.isdecimal()
        or not installation_id.isascii()
        or not installation_id.isdecimal()
    ):
        raise SandboxError("Provide numeric GitHub App and installation IDs.")
    if passwords["owner_password"] == passwords["reviewer_password"]:
        raise SandboxError("Use different owner and reviewer passwords.")

    with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False) as client:
        owner = api(
            client,
            "POST",
            "/v1/auth/bootstrap",
            json={
                "tenant_name": "GitHub sandbox",
                "tenant_slug": TENANT,
                "email": OWNER,
                "full_name": "Sandbox owner",
                "password": passwords["owner_password"],
            },
            headers={
                "X-AgentGate-Bootstrap-Token": os.environ["AGENTGATE_BOOTSTRAP_TOKEN"]
            },
        )
        client.headers["Authorization"] = f"Bearer {owner['access_token']}"
        api(
            client,
            "POST",
            "/v1/auth/users",
            json={
                "email": REVIEWER,
                "full_name": "Sandbox reviewer",
                "role": "security_reviewer",
                "password": passwords["reviewer_password"],
            },
        )
        api(
            client,
            "POST",
            "/v1/tools",
            json={
                "name": TOOL,
                "type": "github",
                "base_url": provider_base(),
                "risk_level": "high",
                "config": {
                    "auth_mode": "github_app",
                    "app_id": app_id,
                    "installation_id": installation_id,
                    "private_key_env_var": "AGENTGATE_GITHUB_APP_PRIVATE_KEY",
                    "repository_allowlist": [REPOSITORY],
                    "internal_repositories": [REPOSITORY],
                    "timeout_seconds": 10,
                },
            },
        )
        api(
            client,
            "POST",
            "/v1/policies",
            json={
                "name": "Approve sandbox issue comment",
                "decision": "require_approval",
                "severity": "high",
                "conditions": {
                    "match": "all",
                    "rules": [
                        {"field": "tool_name", "operator": "equals", "value": TOOL},
                        {
                            "field": "action_name",
                            "operator": "equals",
                            "value": OPERATION,
                        },
                        {
                            "field": "environment",
                            "operator": "equals",
                            "value": "staging",
                        },
                    ],
                },
            },
        )
        agent = api(
            client,
            "POST",
            "/v1/agents",
            json={
                "name": "Sandbox issue-comment agent",
                "environment": "staging",
                "allowed_tools": [TOOL],
                "allowed_data_classes": ["customer_visible"],
                "risk_level": "high",
            },
        )
        key = api(
            client,
            "POST",
            f"/v1/agents/{agent['id']}/api-keys",
            json={
                "name": "Sandbox one-day key",
                "expires_in_days": 1,
                "scopes": ["gateway:invoke"],
            },
        )
    # Capture this result in PowerShell and supply it on the agent container's stdin.
    return {"agent_id": agent["id"], "api_key": key["api_key"]}


def propose(identity: dict, *, lost: bool) -> dict:
    if lost and mode() != "synthetic":
        raise SandboxError(
            "Deliberate lost responses are available only with the local fixture."
        )
    case = "lost" if lost else "normal"
    marker = f"agentgate-sandbox-{case}-{uuid4().hex}"
    with httpx.Client(base_url="http://api:8000", trust_env=False) as client:
        decision = api(
            client,
            "POST",
            "/v1/gateway/tool-call",
            headers={"X-API-Key": identity["api_key"]},
            json={
                "agent_id": identity["agent_id"],
                "tool_name": TOOL,
                "action_name": OPERATION,
                "original_intent": "Post one synthetic verification comment on the sandbox issue.",
                "arguments": {
                    "repository": REPOSITORY,
                    "number": ISSUE,
                    "body": body_for(marker),
                },
                "data_classifications": ["customer_visible"],
                "metadata": {"trace_finalize": True},
            },
        )
    if decision["decision"] != "require_approval" or decision["executed"]:
        raise SandboxError("Expected a proposal awaiting independent approval.")
    return {
        "tool_call_id": decision["tool_call_id"],
        "trace_id": decision["trace_id"],
        "marker": marker,
    }


def review(call_id: str, marker: str, password: str) -> dict:
    expected = {"repository": REPOSITORY, "number": ISSUE, "body": body_for(marker)}
    with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False) as client:
        reviewer = api(
            client,
            "POST",
            "/v1/auth/login",
            json={
                "email": REVIEWER,
                "password": password,
                "tenant_slug": TENANT,
            },
        )
        client.headers["Authorization"] = f"Bearer {reviewer['access_token']}"
        approvals = api(client, "GET", "/v1/approvals?status=pending")
        approval = next(
            (item for item in approvals if item["tool_call_id"] == call_id), None
        )
        if not approval:
            raise SandboxError(
                "No pending approval for this tool call. Check existing job state before taking another action."
            )
        call = approval["tool_call"]
        if (
            call["tool_name"] != TOOL
            or call["action_name"] != OPERATION
            or read_pending_arguments(call_id, approval["tenant_id"]) != expected
        ):
            raise SandboxError(
                "Pending action differs from the exact sandbox repository, issue, or comment."
            )
        approved = api(
            client,
            "POST",
            f"/v1/approvals/{approval['id']}/approve",
            json={
                "execute_now": True,
                "approver_comment": f"Reviewed isolated issue comment {marker}.",
            },
        )
        job_id = approved["execution_status"]["job"]["id"]
        result = {"approval_id": approval["id"], "job_id": job_id, "marker": marker}
        print(f"Approved receipt: job {job_id}, marker {marker}", file=sys.stderr)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            job = api(client, "GET", f"/v1/jobs/{job_id}")
            if job["status"] in {"queued", "running"}:
                time.sleep(0.5)
                continue
            result.update(
                {
                    "job_status": job["status"],
                    "execution_outcome": job["execution_outcome"],
                    "attempts": job["attempts"],
                    "can_retry": job["can_retry"],
                }
            )
            if job["execution_outcome"] == "confirmed_success":
                calls = api(
                    client,
                    "GET",
                    "/v1/gateway/tool-calls",
                    params={"agent_id": call["agent_id"]},
                )
                completed = next(item for item in calls if item["id"] == call_id)
                result["comment_id"] = completed["response_payload"]["tool_output"][
                    "comment_id"
                ]
            return result
    return {
        **result,
        "job_status": "poll_timeout",
        "guidance": "Inspect the existing job and read back. Leave the proposal intact.",
    }


def read_pending_arguments(call_id: str, tenant_id: str) -> dict:
    # The normal review API redacts comment bodies. This Docker operator helper
    # compares the protected payload in-process and never returns it to the console.
    from sqlalchemy import select

    from app.db.session import SessionLocal
    from app.models import ToolCall
    from app.services.payload_service import PayloadService

    with SessionLocal() as db:
        call = db.scalar(
            select(ToolCall).where(
                ToolCall.id == call_id, ToolCall.tenant_id == tenant_id
            )
        )
        if call is None:
            raise SandboxError("Pending action is missing from the sandbox tenant.")
        return PayloadService().decrypt_payload_for_execution(
            call.request_payload.get("execution_arguments")
        )


def observe(
    marker: str, comment_id: int | None, expected_author: str | None, credentials: dict
) -> dict:
    expected_body = body_for(marker)
    if mode() == "synthetic":
        token, author = FIXTURE_OBSERVER_TOKEN, FIXTURE_BOT
    else:
        token, author = credentials.get("token"), expected_author
        if not token or not author:
            raise SandboxError(
                "Live read-back requires the independent read-only credential and expected GitHub App bot login."
            )
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(
        base_url=provider_base(), headers=headers, follow_redirects=False, timeout=15
    ) as client:
        return observe_comments(client, marker, expected_body, comment_id, author)


class ObservationUnavailable(Exception):
    def __init__(self, reason: str, *, permission_error: bool = False) -> None:
        self.reason = reason
        self.permission_error = permission_error


def read_observation(response: httpx.Response):
    status = response.status_code
    if status == 429 or (
        status == 403
        and (
            response.headers.get("x-ratelimit-remaining") == "0"
            or "retry-after" in response.headers
        )
    ):
        raise ObservationUnavailable("rate_limited")
    if status in {401, 403}:
        raise ObservationUnavailable("permission_denied", permission_error=True)
    if status == 404:
        raise ObservationUnavailable("resource_missing_or_hidden")
    if status != 200:
        raise ObservationUnavailable("unexpected_http_status")
    return response.json()


def comment_fields(item: dict) -> tuple[int, str, str, str]:
    identifier, body, login, issue_url = (
        item["id"],
        item["body"],
        item["user"]["login"],
        item["issue_url"],
    )
    if (
        type(identifier) is not int
        or identifier <= 0
        or not all(isinstance(value, str) for value in (body, login, issue_url))
    ):
        raise ObservationUnavailable("invalid_provider_payload")
    return identifier, body, login.casefold(), issue_url.casefold()


def scan_issue_comments(client: httpx.Client) -> dict[int, tuple[str, str, str]]:
    seen = {}
    for page in range(1, 11):
        response = client.get(
            f"{ISSUE_PATH}/comments",
            params={"per_page": 100, "page": page},
            follow_redirects=False,
        )
        comments = read_observation(response)
        if not isinstance(comments, list) or len(comments) > 100:
            raise ObservationUnavailable("invalid_provider_payload")
        for item in comments:
            identifier, body, login, issue_url = comment_fields(item)
            if identifier in seen:
                raise ObservationUnavailable("repeated_comment_id")
            seen[identifier] = (body, login, issue_url)
        # A Link header is only a continuation hint. Requests always use the fixed path.
        if not response.links.get("next") and len(comments) < 100:
            return seen
    raise ObservationUnavailable("page_limit_reached")


def observe_comments(
    client: httpx.Client,
    marker: str,
    expected_body: str,
    comment_id: int | None,
    author: str,
) -> dict:
    result = {
        "marker": marker,
        "matching_comment_ids": [],
        "observation": "unresolved",
        "receipt_id_matches": None,
    }
    expected = (
        expected_body,
        author.casefold(),
        f"{provider_base()}{ISSUE_PATH}".casefold(),
    )
    try:
        receipt_fields = None
        if comment_id is not None:
            receipt = read_observation(
                client.get(
                    f"/repos/{REPOSITORY}/issues/comments/{comment_id}",
                    follow_redirects=False,
                )
            )
            identifier, *fields = comment_fields(receipt)
            if identifier != comment_id:
                return {
                    **result,
                    "observation": "mismatch",
                    "reason": "receipt_identity_mismatch",
                    "receipt_id_matches": False,
                }
            receipt_fields = tuple(fields)

        seen = scan_issue_comments(client)
        if seen != scan_issue_comments(client):
            raise ObservationUnavailable("issue_listing_changed")
        if comment_id is not None:
            if comment_id not in seen:
                raise ObservationUnavailable("receipt_missing_from_issue_listing")
            if seen[comment_id] != receipt_fields:
                raise ObservationUnavailable("receipt_differs_from_issue_listing")
            if receipt_fields != expected:
                return {
                    **result,
                    "observation": "mismatch",
                    "reason": "receipt_identity_mismatch",
                    "receipt_id_matches": False,
                }
    except ObservationUnavailable as exc:
        return {
            **result,
            "observation": "permission_error"
            if exc.permission_error
            else "inconclusive",
            "reason": exc.reason,
        }
    except httpx.RequestError:
        return {**result, "observation": "inconclusive", "reason": "transport_error"}
    except (ValueError, TypeError, KeyError):
        return {
            **result,
            "observation": "inconclusive",
            "reason": "invalid_provider_payload",
        }

    matches = sorted(
        identifier for identifier, fields in seen.items() if fields == expected
    )
    mismatched = sorted(
        identifier
        for identifier, fields in seen.items()
        if marker in fields[0] and fields != expected
    )
    result["matching_comment_ids"] = matches
    if comment_id is not None:
        result["receipt_id_matches"] = comment_id in matches
    if len(matches) > 1:
        result["observation"] = "duplicate_matches"
    elif mismatched:
        result.update(
            observation="mismatch",
            reason="marker_identity_mismatch",
            mismatched_comment_ids=mismatched,
        )
    elif matches:
        result["observation"] = "one_match"
    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run one governed AgentGate sandbox issue comment."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("setup")
    init.add_argument("app_id")
    init.add_argument("installation_id")
    commands.add_parser("worker")
    propose_cmd = commands.add_parser("propose")
    propose_cmd.add_argument("--lost-response", action="store_true")
    review_cmd = commands.add_parser("review")
    review_cmd.add_argument("tool_call_id")
    review_cmd.add_argument("marker")
    observe_cmd = commands.add_parser("observe")
    observe_cmd.add_argument("marker")
    observe_cmd.add_argument("--comment-id", type=int)
    observe_cmd.add_argument("--expected-author")
    args = parser.parse_args()
    try:
        if args.command == "worker":
            mode()
            key = Path("/run/secrets/github-app-key").read_text(encoding="ascii")
            os.environ["AGENTGATE_GITHUB_APP_PRIVATE_KEY"] = key
            os.execv(sys.executable, [sys.executable, "-m", "app.worker"])
        credentials = (
            {}
            if args.command == "observe" and mode() == "synthetic"
            else json.load(sys.stdin)
        )
        if args.command == "setup":
            result = setup(args.app_id, args.installation_id, credentials)
        elif args.command == "propose":
            result = propose(credentials, lost=args.lost_response)
        elif args.command == "review":
            result = review(args.tool_call_id, args.marker, credentials["password"])
        else:
            result = observe(
                args.marker, args.comment_id, args.expected_author, credentials
            )
        print(json.dumps(result))
    except SandboxError as exc:
        sys.exit(str(exc))
    except Exception:
        # Unexpected errors can contain upstream bodies, headers or stdin. Never render them.
        sys.exit("Sandbox command failed before producing a result.")


if __name__ == "__main__":
    main()
