"""Field photo check: one multimodal Decision 1.1 call (docs/SPEC.md §2.2 item 5, §2.7 photo_check).

The photo is sent as a base64 ``assets`` entry referenced as ``image:<name>`` in the state, and all
five questions (damage, flooding, downed_line, severity, usable) are answered in that one call.
The result goes to dbo.photo_checks with the request (image redacted), latency, and tokens.
Photos are not stored (blob_name stays NULL): this demo has no Blob Storage.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Final

import pyodbc

from stormdesk.clients.decision import DecisionResult, image_asset
from stormdesk.services.decisions import Decider, Policy

POLICY_NAME: Final = "photo_check"
MAX_PHOTO_BYTES: Final = 4 * 1024 * 1024
_SIGNATURES: Final = {b"\xff\xd8\xff": "jpeg", b"\x89PNG\r\n\x1a\n": "png"}


class PhotoError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class SiteRef:
    site_id: int
    site_code: str
    site_type: str


@dataclass(frozen=True, slots=True)
class PhotoResult:
    site: SiteRef | None
    image_format: str
    damage: float
    flooding: float
    downed_line: float
    severity: float
    severity_level: str
    usable: str
    usable_prob: float
    latency_ms: int
    input_tokens: int | None
    check_id: int | None = None


def detect_format(data: bytes) -> str:
    """Trust the bytes, not the browser's content type."""
    if len(data) > MAX_PHOTO_BYTES:
        raise PhotoError(f"photo is larger than {MAX_PHOTO_BYTES // (1024 * 1024)} MB")
    for signature, fmt in _SIGNATURES.items():
        if data.startswith(signature):
            return fmt
    raise PhotoError("upload a JPEG or PNG photo")


def photo_state(site: SiteRef | None, asset_name: str) -> str:
    if site is None:
        return f"Field crew photo of a Contoso site after severe weather: image:{asset_name}."
    return (
        f"Field crew photo from site {site.site_code} after severe weather: image:{asset_name}. "
        f"Site type: {site.site_type}."
    )


async def check_photo(
    decider: Decider, policy: Policy, data: bytes, site: SiteRef | None
) -> tuple[PhotoResult, DecisionResult]:
    fmt = detect_format(data)
    name = f"site.{'jpg' if fmt == 'jpeg' else 'png'}"
    result = await decider.decide(
        photo_state(site, name), policy.questions, image_asset(name, data, fmt), policy=policy.label
    )
    severity = result.score("severity")
    usable = result.choice("usable")
    return (
        PhotoResult(
            site=site,
            image_format=fmt,
            damage=result.noul("damage").probability,
            flooding=result.noul("flooding").probability,
            downed_line=result.noul("downed_line").probability,
            severity=severity.score,
            severity_level=severity.level,
            usable=usable.choice,
            usable_prob=usable.probability,
            latency_ms=result.latency_ms,
            input_tokens=result.usage.input_tokens,
        ),
        result,
    )


def find_site(conn: pyodbc.Connection, site_code: str) -> SiteRef | None:
    row = (
        conn.cursor()
        .execute(
            "SELECT site_id, site_code, site_type FROM dbo.sites WHERE site_code = ?",
            site_code.strip().upper(),
        )
        .fetchone()
    )
    return None if row is None else SiteRef(int(row.site_id), row.site_code, row.site_type)


_INSERT_SQL: Final = """
INSERT INTO dbo.photo_checks
    (site_id, blob_name, response_json, damage_prob, flooding_prob, downed_line_prob,
     severity_score, latency_ms, usable, input_tokens, request_json)
OUTPUT INSERTED.check_id
VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""


def save_photo_check(conn: pyodbc.Connection, photo: PhotoResult, decision: DecisionResult) -> int:
    row = (
        conn.cursor()
        .execute(
            _INSERT_SQL,
            photo.site.site_id if photo.site else None,
            json.dumps(decision.raw),
            round(photo.damage, 4),
            round(photo.flooding, 4),
            round(photo.downed_line, 4),
            round(photo.severity, 3),
            photo.latency_ms,
            photo.usable,
            photo.input_tokens,
            json.dumps(decision.request),
        )
        .fetchone()
    )
    conn.commit()
    return int(row[0])
