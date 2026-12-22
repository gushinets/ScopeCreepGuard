"""Strict V2 delegation wire parsing.

Extra, missing, duplicate and mistyped fields are refused, so an unverifiable
answer can never become an owner. Only verified values leave this module.
"""

import json
import re
from datetime import datetime
from uuid import UUID

from scope_guard.domain.auth.portal import VerifiedOwner

TOKEN = re.compile(r"(?=.{43,512}\Z)[A-Za-z0-9._~+/-]+=*")
USER_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
UTC_INSTANT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$")
MAX_POLICY_REVISION = 2**53 - 1

EXCHANGE_FIELDS = frozenset(
    {
        "schema_version",
        "access_token",
        "token_type",
        "consumer_id",
        "consumer_policy_revision",
        "tenant_id",
        "region",
        "user_id",
        "expires_at",
    }
)
INTROSPECTION_FIELDS = frozenset(
    {
        "schema_version",
        "consumer_id",
        "consumer_policy_revision",
        "tenant_id",
        "region",
        "user_id",
        "valid_until",
    }
)


def parse_object(raw: bytes) -> dict:
    """Decode one JSON object without duplicate keys or non-standard constants."""
    value = json.loads(
        raw.decode("utf-8"), object_pairs_hook=_unique_fields, parse_constant=_refuse_constant
    )
    if not isinstance(value, dict):
        raise ValueError("not_an_object")
    return value


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_field")
        result[key] = value
    return result


def _refuse_constant(_value: str):
    raise ValueError("invalid_json_constant")


def _strict_int(value: object) -> int:
    if type(value) is not int:
        raise ValueError("invalid_integer")
    return value


def _utc_instant(value: object) -> datetime:
    if not isinstance(value, str) or not UTC_INSTANT.fullmatch(value):
        raise ValueError("invalid_instant")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _scope(payload: dict, expected: dict[str, str]) -> None:
    for name, value in expected.items():
        if not isinstance(payload[name], str) or payload[name] != value:
            raise ValueError("unexpected_scope")


def _owner(payload: dict, expected: dict[str, str], deadline: str) -> VerifiedOwner:
    """Read the fields shared by both V2 envelopes; callers own the exact field set."""
    if _strict_int(payload["schema_version"]) != 2:
        raise ValueError("unsupported_schema_version")
    _scope(payload, expected)
    if not isinstance(payload["user_id"], str) or not USER_ID.fullmatch(payload["user_id"]):
        raise ValueError("invalid_user_id")
    revision = _strict_int(payload["consumer_policy_revision"])
    if not 1 <= revision <= MAX_POLICY_REVISION:
        raise ValueError("invalid_policy_revision")
    return VerifiedOwner(
        expected["tenant_id"],
        expected["region"],
        UUID(payload["user_id"]),
        revision,
        _utc_instant(payload[deadline]),
    )


def exchange_response(payload: dict, expected: dict[str, str]) -> tuple[str, VerifiedOwner]:
    if set(payload) != EXCHANGE_FIELDS:
        raise ValueError("unexpected_fields")
    owner = _owner(payload, expected, "expires_at")
    token = payload["access_token"]
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ValueError("invalid_access_token")
    if payload["token_type"] != "Bearer":
        raise ValueError("invalid_token_type")
    return token, owner


def introspection_response(payload: dict, expected: dict[str, str]) -> VerifiedOwner:
    if set(payload) != INTROSPECTION_FIELDS:
        raise ValueError("unexpected_fields")
    return _owner(payload, expected, "valid_until")
