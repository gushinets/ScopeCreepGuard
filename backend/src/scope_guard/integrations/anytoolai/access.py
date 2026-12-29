"""Strict Portal V3 snapshot and V1 invalidation wire contracts."""

import json
import re
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from scope_guard.domain.auth.portal import PortalUnavailable, VerifiedOwner, digest
from scope_guard.integrations.anytoolai.settings import METRIC_KEY, PRODUCT_ID, UNIT

MAX_POLICY_REVISION = 2**53 - 1
# PostgreSQL bigint is also the Portal's access revision storage type.
AccessRevision = Annotated[int, Field(ge=0, le=2**63 - 1)]
PolicyRevision = Annotated[int, Field(ge=1, le=MAX_POLICY_REVISION)]
Nonempty = Annotated[str, Field(min_length=1)]
UTC_INSTANT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|\+00:00)"
)


def canonical_uuid(value: object) -> UUID:
    if not isinstance(value, str) or str(parsed := UUID(value)) != value:
        raise ValueError("invalid_uuid")
    return parsed


def utc_instant(value: object) -> datetime:
    if not isinstance(value, str) or not UTC_INSTANT.fullmatch(value):
        raise ValueError("invalid_utc_instant")
    return datetime.fromisoformat(value)


def strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_key")
        result[key] = value
    return result


def strict_json(data: bytes) -> dict:
    value = json.loads(data.decode("utf-8"), object_pairs_hook=strict_object)
    if not isinstance(value, dict) or type(value.get("schema_version")) is not int:
        raise ValueError("invalid_schema_version")
    return value


CanonicalUUID = Annotated[UUID, BeforeValidator(canonical_uuid)]
UTCInstant = Annotated[datetime, BeforeValidator(utc_instant)]


class WireModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class AccessInvalidation(WireModel):
    schema_version: Literal[1]
    tenant_id: Nonempty
    region: Nonempty
    user_id: CanonicalUUID
    access_revision: AccessRevision


class Grant(WireModel):
    product_id: Nonempty
    valid_until: UTCInstant | None


class Allowance(WireModel):
    allowance_id: CanonicalUUID
    product_id: Nonempty
    metric_key: Nonempty
    unit: Nonempty
    quantity: Annotated[int, Field(ge=0, le=MAX_POLICY_REVISION)]


class AccessSnapshot(WireModel):
    schema_version: Literal[3]
    consumer_id: Nonempty
    tenant_id: Nonempty
    region: Nonempty
    user_id: CanonicalUUID
    consumer_policy_revision: PolicyRevision
    access_revision: AccessRevision
    refresh_after: UTCInstant
    expires_at: UTCInstant
    grants: list[Grant]
    allowances: list[Allowance]

    def evidence(self) -> str:
        contents = {
            "grants": [
                grant.model_dump(mode="json")
                for grant in sorted(self.grants, key=lambda grant: grant.product_id)
            ],
            "allowances": [
                allowance.model_dump(mode="json")
                for allowance in sorted(
                    self.allowances, key=lambda allowance: allowance.allowance_id
                )
            ],
        }
        return digest(json.dumps(contents, sort_keys=True, separators=(",", ":")))

    def has_grant(self, now: datetime) -> bool:
        return any(grant.valid_until is None or now < grant.valid_until for grant in self.grants)

    def metered_allowance(self, now: datetime) -> Allowance | None:
        if not self.has_grant(now):
            return None
        matching = [package for package in self.allowances if package.metric_key == METRIC_KEY]
        if len(matching) == 1 and matching[0].unit == UNIT and matching[0].quantity > 0:
            return matching[0]
        return None


def parse_snapshot(
    raw: bytes, consumer: str, owner: VerifiedOwner, now: datetime
) -> AccessSnapshot:
    try:
        snapshot = AccessSnapshot.model_validate(strict_json(raw))
    except (ValueError, RecursionError):
        raise PortalUnavailable() from None
    products = {grant.product_id for grant in snapshot.grants}
    if (
        snapshot.consumer_id != consumer
        or (snapshot.tenant_id, snapshot.region, snapshot.user_id) != owner.identity
        or snapshot.consumer_policy_revision != owner.consumer_policy_revision
        or not now < snapshot.expires_at
        or snapshot.refresh_after > snapshot.expires_at
        or (snapshot.access_revision == 0 and (snapshot.grants or snapshot.allowances))
        or len(products) != len(snapshot.grants)
        or products - {PRODUCT_ID}
        or any(package.product_id not in products for package in snapshot.allowances)
        or len({package.allowance_id for package in snapshot.allowances})
        != len(snapshot.allowances)
    ):
        raise PortalUnavailable()
    return snapshot
