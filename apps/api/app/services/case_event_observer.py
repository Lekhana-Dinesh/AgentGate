from __future__ import annotations

import asyncio
import json
import re
import ssl
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, ConfigDict

from app.services.upstream_event_service import KEY, NAMESPACE, CaseNoteReady

ORIGIN = "https://case-authority.test"
READ_SECONDS = 8
MAX_BYTES = 32 * 1024
UTC_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", re.ASCII)


@dataclass(frozen=True)
class EventScope:
    tenant_id: UUID
    issuer_id: UUID
    namespace: str
    event_id: UUID


class EventSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    tenant_id: UUID
    issuer_id: UUID
    namespace: str
    reader_id: UUID
    reader_version: int
    nonce: str
    snapshot_at: str
    event: CaseNoteReady


@dataclass(frozen=True)
class EventRead:
    reason: str
    event: CaseNoteReady | None = None
    snapshots: tuple[datetime, ...] = ()


class UnusableSnapshot(Exception):
    pass


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result: dict[str, object] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate response field.")
        result[name] = value
    return result


class CaseEventObserver:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None, *, tls: ssl.SSLContext | None = None):
        self._transport = transport
        self._tls = tls

    async def observe(self, scope: EventScope, *, reader_id: UUID, version: int, key: str) -> EventRead:
        if not NAMESPACE.fullmatch(scope.namespace) or not KEY.fullmatch(key):
            return EventRead("upstream_invalid_binding")
        path = f"/v1/tenants/{scope.tenant_id}/namespaces/{scope.namespace}/events/{scope.event_id}"
        try:
            async with asyncio.timeout(READ_SECONDS):
                async with httpx.AsyncClient(
                    base_url=ORIGIN, transport=self._transport, trust_env=False, follow_redirects=False,
                    verify=self._tls or True, timeout=3.0, headers={
                        "Authorization": f"Bearer agcase1.{reader_id}.{version}.{key}",
                        "Accept": "application/json",
                        "Accept-Encoding": "identity",
                        "Cache-Control": "no-cache, no-store",
                    },
                ) as client:
                    first, first_time = await self._read(client, path, scope, reader_id, version)
                    second, second_time = await self._read(client, path, scope, reader_id, version)
                    if first != second or second_time < first_time:
                        return EventRead("upstream_unstable")
                    return EventRead("upstream_observed", second, (first_time, second_time))
        except UnusableSnapshot as exc:
            return EventRead(str(exc))
        except (httpx.RequestError, TimeoutError):
            return EventRead("upstream_unavailable")
        except (ValueError, TypeError, RecursionError):
            return EventRead("upstream_invalid_payload")

    @staticmethod
    async def _read(
        client: httpx.AsyncClient, path: str, scope: EventScope, reader_id: UUID, version: int,
    ) -> tuple[CaseNoteReady, datetime]:
        nonce = uuid4().hex
        async with client.stream("GET", path, headers={"X-AgentGate-Read-Nonce": nonce}) as response:
            status = response.status_code
            if status in {401, 403}:
                raise UnusableSnapshot("upstream_permission_denied")
            if status in {404, 410}:
                raise UnusableSnapshot("upstream_missing")
            if status == 206 or "link" in response.headers or "content-range" in response.headers:
                raise UnusableSnapshot("upstream_incomplete")
            if status == 429 or status >= 500:
                raise UnusableSnapshot("upstream_unavailable")
            if status != 200:
                raise UnusableSnapshot("upstream_unexpected_status")
            if (
                response.headers.get("content-encoding", "identity").lower() != "identity"
                or response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json"
            ):
                raise UnusableSnapshot("upstream_invalid_payload")
            data = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=8192):
                if len(data) + len(chunk) > MAX_BYTES:
                    raise UnusableSnapshot("upstream_incomplete")
                data.extend(chunk)
        json.loads(data, object_pairs_hook=_unique_fields)
        snapshot = EventSnapshot.model_validate_json(bytes(data))
        if snapshot.nonce != nonce:
            raise UnusableSnapshot("upstream_stale")
        if (
            snapshot.tenant_id != scope.tenant_id or snapshot.namespace != scope.namespace
            or snapshot.issuer_id != scope.issuer_id or snapshot.event.event_id != scope.event_id
            or snapshot.reader_id != reader_id or snapshot.reader_version != version
        ):
            raise UnusableSnapshot("upstream_identity_conflict")
        if not UTC_TIMESTAMP.fullmatch(snapshot.snapshot_at) or not snapshot.event.note.strip():
            raise UnusableSnapshot("upstream_invalid_payload")
        snapshot.event.note.encode("utf-8")
        return snapshot.event, datetime.fromisoformat(snapshot.snapshot_at)
