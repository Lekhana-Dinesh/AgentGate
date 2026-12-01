from __future__ import annotations

import asyncio
import hmac
import json
import ssl
from dataclasses import dataclass
from enum import StrEnum

import httpx

from app.services.verification_binding import VerificationDescriptor, body_digest, evidence_key_id, provider_id
from app.tools.github_adapter import DEFAULT_GITHUB_API_BASE_URL

ATTEMPT_SECONDS = 15
PAGE_SIZE = 100
MAX_PAGES = 5
MAX_RESPONSE_BYTES = 2_000_000
MAX_EVIDENCE_IDS = 8


class Result(StrEnum):
    SUCCESS = "observed_success"
    MISMATCH = "observed_mismatch"
    DUPLICATES = "duplicate_observations"
    INCONCLUSIVE = "inconclusive"


class Reason(StrEnum):
    EXACT = "exact_match"
    DUPLICATES = "multiple_exact_matches"
    CONFLICT = "operation_identity_conflict"
    RESOURCE_IDENTITY = "resource_identity_conflict"
    MISSING = "match_not_visible"
    HIDDEN = "resource_missing_or_hidden"
    PERMISSION = "permission_denied"
    RATE = "rate_limited"
    HTTP = "unexpected_http_status"
    UNAVAILABLE = "provider_unavailable"
    TRANSPORT = "transport_error"
    INVALID = "invalid_provider_payload"
    INCOMPLETE = "incomplete_pagination"
    REPEATED = "repeated_provider_id"
    UNSTABLE = "inconsistent_provider_reads"
    LEASE = "lease_expired"
    CREDENTIAL = "reader_credential_unavailable"
    READER_IDENTITY = "reader_identity_conflict"
    EVIDENCE_KEY = "evidence_key_unavailable"


TRANSIENT = frozenset({
    Reason.MISSING, Reason.HIDDEN, Reason.RATE, Reason.UNAVAILABLE, Reason.TRANSPORT,
    Reason.INCOMPLETE, Reason.REPEATED, Reason.UNSTABLE, Reason.LEASE,
})


@dataclass(frozen=True)
class Observation:
    result: Result
    reason: Reason
    comment_ids: tuple[int, ...] = ()
    retry_after: int = 0


class Unavailable(Exception):
    def __init__(self, reason: Reason, retry_after: int = 0):
        self.reason = reason
        self.retry_after = retry_after


@dataclass(frozen=True)
class Comment:
    id: int
    actor_id: int
    matches_issue: bool
    body_digest: str
    has_marker: bool


class GitHubCommentVerifier:
    def __init__(
        self, transport: httpx.AsyncBaseTransport | None = None, *,
        proxy: str | None = None, tls: ssl.SSLContext | None = None,
    ):
        self._transport = transport
        self._proxy = proxy
        self._tls = tls

    async def observe(
        self, descriptor: VerificationDescriptor, receipt_id: int | None, *,
        token: str, key: bytes,
    ) -> Observation:
        if not hmac.compare_digest(descriptor.evidence_key_id, evidence_key_id(key)):
            return Observation(Result.INCONCLUSIVE, Reason.EVIDENCE_KEY)
        try:
            async with asyncio.timeout(ATTEMPT_SECONDS):
                async with httpx.AsyncClient(
                    base_url=DEFAULT_GITHUB_API_BASE_URL, trust_env=False,
                    follow_redirects=False, transport=self._transport, timeout=4.0,
                    proxy=self._proxy, verify=self._tls or True,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                        "Accept-Encoding": "identity",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                ) as client:
                    return await self._observe(client, descriptor, receipt_id, key)
        except Unavailable as exc:
            return Observation(Result.INCONCLUSIVE, exc.reason, retry_after=exc.retry_after)
        except (httpx.RequestError, TimeoutError):
            return Observation(Result.INCONCLUSIVE, Reason.TRANSPORT)
        except (KeyError, ValueError, TypeError, RecursionError):
            return Observation(Result.INCONCLUSIVE, Reason.INVALID)

    async def _get(
        self, client: httpx.AsyncClient, path: str, **params: int,
    ) -> tuple[object, bool]:
        async with client.stream("GET", path, params=params) as response:
            status = response.status_code
            retry_after = response.headers.get("retry-after", "")
            if status == 429 or (status == 403 and (
                retry_after or response.headers.get("x-ratelimit-remaining") == "0"
            )):
                reset = response.headers.get("x-ratelimit-reset", "")
                # HTTP-date Retry-After and rate-limit reset cannot safely fit the short window.
                if reset and response.headers.get("x-ratelimit-remaining") == "0":
                    delay = 120
                elif not retry_after and not reset:
                    delay = 10
                else:
                    delay = min(120, int(retry_after)) if retry_after.isascii() and (
                        retry_after.isdecimal() and len(retry_after) <= 8
                    ) else 120
                raise Unavailable(Reason.RATE, delay)
            if status in {401, 403}:
                raise Unavailable(Reason.PERMISSION)
            if status == 404:
                raise Unavailable(Reason.HIDDEN)
            if status >= 500:
                raise Unavailable(Reason.UNAVAILABLE)
            if status == 206:
                raise Unavailable(Reason.INCOMPLETE)
            if status != 200:
                raise Unavailable(Reason.HTTP)
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise Unavailable(Reason.INVALID)
            # Pagination URLs are hints only. No URL from a response becomes a request target.
            links = response.links
            if "link" in response.headers and not links:
                raise Unavailable(Reason.INCOMPLETE)
            data = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise Unavailable(Reason.INCOMPLETE)
                data.extend(chunk)
            return json.loads(data), "next" in links

    async def _observe(
        self, client: httpx.AsyncClient, descriptor: VerificationDescriptor,
        receipt_id: int | None, key: bytes,
    ) -> Observation:
        reader = descriptor.reader
        repo_path = f"/repos/{reader.repository}"
        issue_path = f"{repo_path}/issues/{reader.issue_number}"
        issue_url = f"{DEFAULT_GITHUB_API_BASE_URL}{issue_path}"
        receipt_path = f"{repo_path}/issues/comments/{receipt_id}"
        reader_user, _ = await self._get(client, "/user")
        if provider_id(reader_user["id"]) != reader.reader_user_id:
            raise Unavailable(Reason.READER_IDENTITY)

        def comment(item: dict) -> Comment:
            identifier = provider_id(item["id"])
            actor_id = provider_id(item["user"]["id"])
            body = item["body"]
            reported_issue = item["issue_url"]
            if not identifier or not actor_id or not isinstance(body, str) or not isinstance(reported_issue, str):
                raise Unavailable(Reason.INVALID)
            return Comment(
                identifier, actor_id, reported_issue.lower() == issue_url,
                body_digest(key, body), descriptor.marker in body,
            )

        async def resource_identity() -> tuple:
            repo, _ = await self._get(client, repo_path)
            issue, _ = await self._get(client, issue_path)
            name, reported_repo = repo["full_name"], issue["repository_url"]
            if (
                not isinstance(name, str) or not isinstance(reported_repo, str)
                or not provider_id(repo["id"]) or not provider_id(issue["id"])
                or not provider_id(issue["number"])
            ):
                raise Unavailable(Reason.INVALID)
            return (
                repo["id"], name.lower(), issue["id"], issue["number"],
                reported_repo.lower(), "pull_request" in issue,
            )

        async def listing() -> dict[int, Comment]:
            seen: dict[int, Comment] = {}
            for page in range(1, MAX_PAGES + 1):
                items, has_next = await self._get(
                    client, f"{issue_path}/comments", per_page=PAGE_SIZE, page=page,
                )
                if not isinstance(items, list) or len(items) > PAGE_SIZE:
                    raise Unavailable(Reason.INVALID)
                for item in items:
                    fields = comment(item)
                    if fields.id in seen:
                        raise Unavailable(Reason.REPEATED)
                    seen[fields.id] = fields
                if not has_next and len(items) < PAGE_SIZE:
                    return seen
            raise Unavailable(Reason.INCOMPLETE)

        expected = (
            reader.repository_id, reader.repository, reader.issue_id, reader.issue_number,
            f"{DEFAULT_GITHUB_API_BASE_URL}{repo_path}", False,
        )
        identity = await resource_identity()
        if identity != expected:
            if await resource_identity() != identity:
                raise Unavailable(Reason.UNSTABLE)
            return Observation(Result.MISMATCH, Reason.RESOURCE_IDENTITY)
        direct = comment((await self._get(client, receipt_path))[0]) if receipt_id is not None else None
        seen = await listing()
        if seen != await listing() or await resource_identity() != identity:
            raise Unavailable(Reason.UNSTABLE)
        if direct is not None:
            if comment((await self._get(client, receipt_path))[0]) != direct:
                raise Unavailable(Reason.UNSTABLE)
            if direct.id != receipt_id:
                return Observation(Result.MISMATCH, Reason.CONFLICT)
            if seen.get(receipt_id) != direct:
                raise Unavailable(Reason.UNSTABLE)
        exact = sorted(item.id for item in seen.values() if (
            item.actor_id == reader.actor_id and item.matches_issue
            and item.body_digest == descriptor.body_digest and item.has_marker
        ))
        if len(exact) > 1:
            return Observation(Result.DUPLICATES, Reason.DUPLICATES, tuple(exact[:MAX_EVIDENCE_IDS]))
        conflicts = sorted(item.id for item in seen.values() if item.has_marker and item.id not in exact)
        if conflicts or (receipt_id is not None and receipt_id not in exact):
            return Observation(Result.MISMATCH, Reason.CONFLICT, tuple(conflicts[:MAX_EVIDENCE_IDS]))
        if exact:
            return Observation(Result.SUCCESS, Reason.EXACT, tuple(exact))
        return Observation(Result.INCONCLUSIVE, Reason.MISSING)
