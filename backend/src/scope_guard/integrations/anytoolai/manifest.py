import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from scope_guard.integrations.anytoolai.settings import METRIC_KEY, PRODUCT_ID, UNIT

Nonempty = Annotated[str, Field(min_length=1)]


class Product(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    product_id: Nonempty
    enabled: bool


class UsageMetric(Product):
    metric_key: Nonempty
    unit: Nonempty


def manifest_version(payload: dict) -> str:
    products = [Product.model_validate(product) for product in payload["products"]]
    metrics = [UsageMetric.model_validate(metric) for metric in payload["usage_metrics"]]
    ids = {product.product_id for product in products}
    if len(ids) != len(products) or len({metric.metric_key for metric in metrics}) != len(metrics):
        raise ValueError("duplicate_manifest_entry")
    if any(metric.product_id not in ids for metric in metrics):
        raise ValueError("unknown_manifest_product")
    document = {
        "schema_version": payload["schema_version"],
        "tenant_id": payload["tenant_id"],
        "region": payload["region"],
        "products": [
            item.model_dump() for item in sorted(products, key=lambda item: item.product_id)
        ],
        "usage_metrics": [
            item.model_dump() for item in sorted(metrics, key=lambda item: item.metric_key)
        ],
    }
    data = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return "sha256:" + hashlib.sha256(data).hexdigest()


def build_manifest(
    tenant_id: str,
    region: str,
    now: datetime,
    *,
    products: list[dict] | None = None,
    usage_metrics: list[dict] | None = None,
) -> dict:
    if now.utcoffset() is None:
        raise ValueError("manifest_requires_aware_clock")
    payload = {
        "schema_version": 1,
        "tenant_id": tenant_id,
        "region": region,
        "generated_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "products": [{"product_id": PRODUCT_ID, "enabled": True}] if products is None else products,
        "usage_metrics": [
            {"metric_key": METRIC_KEY, "product_id": PRODUCT_ID, "unit": UNIT, "enabled": True},
        ]
        if usage_metrics is None
        else usage_metrics,
    }
    return payload | {"manifest_version": manifest_version(payload)}
