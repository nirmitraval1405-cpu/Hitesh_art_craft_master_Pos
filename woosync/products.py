import csv
import hashlib
import io
import json
import logging
import math
import re
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from inventory.models import Category, Product, ProductTag
from inventory.stock import current_stock, with_stock
from people.models import Contact

from .client import WooError
from .models import (
    ProductSyncAttempt, ProductSyncConflict, ProductSyncJob, SyncState, WooLink,
    WooProductVariation, WooVariableProduct,
)

log = logging.getLogger("woosync")
PRODUCT_FIELDS = (
    "name", "sku", "regular_price", "sale_price", "description", "short_description",
    "status", "tax_class", "weight", "dimensions", "attributes", "categories", "tags", "images",
)


def _date(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt_timezone.utc)


def _decimal(value, label):
    try:
        result = Decimal(str(value or "0"))
    except (InvalidOperation, TypeError, ValueError):
        raise WooError(f"WooCommerce returned an invalid {label}.") from None
    if not result.is_finite() or result < 0:
        raise WooError(f"WooCommerce returned an invalid {label}.")
    return result.quantize(Decimal("0.01"))


def _optional_decimal(value, label):
    if value in (None, ""):
        return None
    return _decimal(value, label)


def _stock_quantity(value):
    if value in (None, ""):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise WooError("WooCommerce returned an invalid stock quantity.") from None
    if not result.is_finite() or abs(result) >= Decimal("1000000000"):
        raise WooError("WooCommerce returned an invalid stock quantity.")
    return result.quantize(Decimal("0.001"))


def _tags_payload(product):
    return [
        {"id": item["id"]} if item.get("id") else {"name": item["name"]}
        for item in product.woo_tags
        if isinstance(item, dict) and item.get("id", item.get("name"))
    ] if isinstance(product.woo_tags, list) else []


def _snapshot(product):
    return {
        "name": product.name,
        "sku": product.code or "",
        "regular_price": str(product.mrp or product.sale_price),
        "sale_price": str(product.sale_price) if product.sale_price < product.mrp else "",
        "description": product.description,
        "short_description": product.short_description,
        "tax_class": product.woo_tax_class,
        "weight": product.weight,
        "dimensions": product.dimensions if isinstance(product.dimensions, dict) else {},
        "attributes": product.attributes if isinstance(product.attributes, list) else [],
        "status": "publish" if product.is_active else (
            product.woo_status if product.woo_status in ("draft", "private", "pending") else "draft"
        ),
        "category_id": product.category_id,
        "tags": product.woo_tags if isinstance(product.woo_tags, list) else [],
    }


def _job_key(prefix, *parts):
    body = "|".join(str(part) for part in parts)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:32]
    return f"{prefix}:{digest}"


def enqueue_product_job(
    product, event_type="updated", fields=None, force_fields=None, allow_offline=False
):
    payload = {"fields": list(fields or PRODUCT_FIELDS)}
    if force_fields:
        payload["force_fields"] = list(force_fields)
    if allow_offline:
        payload["allow_offline"] = True
    key = _job_key(
        "pos",
        product.pk,
        event_type,
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str),
    )
    return ProductSyncJob.objects.get_or_create(
        product=product,
        direction="pos",
        event_type=event_type,
        idempotency_key=key,
        defaults={"payload": payload},
    )


def enqueue_webhook_job(woo_id, event_type, payload, delivery_id):
    if delivery_id:
        key = f"webhook:{delivery_id}"
    else:
        key = _job_key(
            "webhook",
            woo_id,
            event_type,
            json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str),
        )
    return ProductSyncJob.objects.get_or_create(
        idempotency_key=key,
        defaults={
            "woo_product_id": woo_id,
            "direction": "woocommerce",
            "event_type": event_type,
            "payload": payload,
        },
    )


def _category_rows(client):
    return client.get_all("products/categories", {"hide_empty": "false", "per_page": 100})


def _valid_woo_id(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _category_name(row):
    name = str(row.get("name") or "").strip()
    return (name or f"Woo category {row['id']}")[:100]


def _category_slug(row):
    return str(row.get("slug") or "").strip()[:100]


def _parent_spec(row):
    """Return how a Woo category row identifies its parent.

    ``keep`` means the payload has no parent field, so an existing POS parent
    must not be cleared. ``root`` is an explicit top-level category (parent=0 or
    missing). ``parent`` means a valid parent ID is provided.

    Returns (state, parent_id) where state is one of "root", "parent", "invalid",
    and parent_id is the resolved parent category pk or None.
    """
    if row.get("_use_existing_parent"):
        return "keep", None
    if "parent" not in row or row.get("parent") in (None, "", 0, "0"):
        return "root", None
    parent = row.get("parent")
    if isinstance(parent, str) and parent.isdigit():
        parent = int(parent)
    if isinstance(parent, bool) or not isinstance(parent, int) or parent <= 0:
        return "invalid", None
    return "parent", parent


def _fetch_category_row(client, woo_id):
    getter = getattr(client, "get_page", None)
    if getter is None:
        return None
    try:
        payload = getter(f"products/categories/{woo_id}")
    except WooError:
        log.exception("Could not fetch WooCommerce category %s.", woo_id)
        return None
    except Exception:
        log.exception("Could not fetch WooCommerce category %s.", woo_id)
        return None
    row = payload[0] if isinstance(payload, tuple) else payload
    if not isinstance(row, dict) or not _valid_woo_id(row.get("id")):
        log.error("WooCommerce category %s returned data that cannot be imported.", woo_id)
        return None
    return row


def _category_would_cycle(category, parent):
    """Check if setting category's parent would create a circular reference."""
    if parent is None:
        return False
    if category.pk and parent.pk == category.pk:
        return True
    seen = {category.pk} if category.pk else set()
    ancestor = parent
    while ancestor is not None:
        if ancestor.pk in seen:
            return True
        seen.add(ancestor.pk)
        ancestor = ancestor.parent
    return False


def _category_depth(category):
    """Return the depth of a category in the hierarchy (0 = root)."""
    seen = set()
    depth = 0
    node = category
    while node is not None and node.pk not in seen:
        seen.add(node.pk)
        depth += 1
        node = node.parent
    return depth


def _deepest_category(categories):
    """Return the category with the greatest depth from a list."""
    chosen = categories[0]
    chosen_depth = _category_depth(chosen)
    tied = [chosen]
    for category in categories[1:]:
        depth = _category_depth(category)
        if depth > chosen_depth:
            chosen, chosen_depth, tied = category, depth, [category]
        elif depth == chosen_depth:
            chosen = category
            tied.append(category)
    if len(tied) > 1:
        log.info(
            "Several WooCommerce categories share the lowest level; using %s (%s).",
            chosen.name,
            chosen.woo_id,
        )
    return chosen



def _upsert_category(row, parent=None):
    woo_id = row["id"]
    name = _category_name(row)
    slug = _category_slug(row)
    keep_parent = bool(row.get("_use_existing_parent"))
    has_description = "description" in row and not keep_parent
    description = str(row.get("description") or "")[:5000] if has_description else None

    for attempt in (1, 2):
        item = Category.objects.select_for_update().filter(woo_id=woo_id).first()
        matched_by = "woo_id" if item else None
        if item is None and slug:
            item = (
                Category.objects.select_for_update()
                .filter(woo_slug=slug)
                .filter(Q(woo_id__isnull=True) | Q(woo_id=woo_id))
                .order_by("pk")
                .first()
            )
            if item is not None:
                matched_by = "slug"
        parent_for_match = item.parent if keep_parent and item is not None else parent
        parent_id = parent_for_match.pk if parent_for_match is not None else None
        if item is None and not keep_parent:
            item = (
                Category.objects.select_for_update()
                .filter(name__iexact=name, parent_id=parent_id)
                .filter(Q(woo_id__isnull=True) | Q(woo_id=woo_id))
                .order_by("pk")
                .first()
            )
            if item is not None:
                matched_by = "name_parent"
        if item is None and keep_parent:
            log.error(
                "WooCommerce category %s (%s) has no parent in the payload and does not exist in POS.",
                name, woo_id,
            )
            return None, False, False
        if item is not None and not slug and (keep_parent or "slug" not in row):
            slug = item.woo_slug
        created = item is None
        if created:
            item = Category(name=name, woo_id=woo_id, parent=parent_for_match)
        if item.pk and parent_for_match is not None and _category_would_cycle(item, parent_for_match):
            log.error(
                "Skipped parent update for WooCommerce category %s (%s); the new parent would create a circle.",
                name, woo_id,
            )
            parent_for_match = item.parent
            parent_id = item.parent_id
        next_description = item.description if description is None else description
        changed = created or any((
            item.name != name,
            item.description != next_description,
            item.woo_id != woo_id,
            item.woo_slug != slug,
            item.parent_id != parent_id,
        ))
        if changed:
            item.name = name
            item.description = next_description
            item.woo_id = woo_id
            item.woo_slug = slug
            item.parent = parent_for_match
            item._sync_origin = "woocommerce"
            try:
                with transaction.atomic():
                    item.save()
            except IntegrityError:
                log.warning(
                    "WooCommerce category %s (%s) collided with an existing category on attempt %s.",
                    name, woo_id, attempt, exc_info=True,
                )
                if attempt == 2:
                    log.error("Could not save WooCommerce category %s (%s).", name, woo_id)
                    return None, False, False
                continue
        action = "created" if created else "updated" if changed else "reused"
        log.info(
            "WooCommerce category %s (%s) %s under %s by %s.",
            name,
            woo_id,
            action,
            parent_for_match.name if parent_for_match is not None else "no parent",
            matched_by or "new",
        )
        return item, created, changed
    return None, False, False


def import_category_rows(rows, client=None):
    """Create or reuse a WooCommerce category tree.

    Matching order is WooCommerce id, then slug, then name within the same
    parent. A name is never enough on its own. Categories that are absent from
    ``rows`` are left untouched.
    """
    stats = {"seen": 0, "created": 0, "updated": 0, "skipped": 0, "failed": 0}
    rows_by_id = {}
    for row in rows:
        if isinstance(row, dict) and _valid_woo_id(row.get("id")):
            rows_by_id[row["id"]] = row
    resolved = {}
    visiting = set()

    def ensure(woo_id):
        if woo_id in resolved:
            return resolved[woo_id]
        if woo_id in visiting:
            log.error("Circular WooCommerce category parent chain at category %s.", woo_id)
            resolved[woo_id] = None
            return None
        row = rows_by_id.get(woo_id)
        if row is None and client is not None:
            row = _fetch_category_row(client, woo_id)
            if row is not None:
                rows_by_id[woo_id] = row
        if row is None:
            existing = Category.objects.filter(woo_id=woo_id).first()
            if existing is not None:
                log.info("Reused stored WooCommerce category %s (%s).", existing.name, woo_id)
                resolved[woo_id] = existing
                return existing
            log.error("WooCommerce category %s could not be loaded.", woo_id)
            resolved[woo_id] = None
            return None

        visiting.add(woo_id)
        parent_state, parent_id = _parent_spec(row)
        parent = None
        if parent_state == "invalid":
            log.error("WooCommerce category %s has an invalid parent reference.", woo_id)
            visiting.discard(woo_id)
            stats["seen"] += 1
            stats["failed"] += 1
            resolved[woo_id] = None
            return None
        if parent_state == "parent":
            parent = ensure(parent_id)
            if parent is None:
                log.error(
                    "WooCommerce category %s was not imported because parent %s could not be resolved.",
                    woo_id, parent_id,
                )
                visiting.discard(woo_id)
                stats["seen"] += 1
                stats["failed"] += 1
                resolved[woo_id] = None
                return None
        item, created, changed = _upsert_category(row, parent)
        visiting.discard(woo_id)
        stats["seen"] += 1
        if item is None:
            stats["failed"] += 1
            resolved[woo_id] = None
            return None
        stats["created" if created else "updated" if changed else "skipped"] += 1
        resolved[woo_id] = item
        return item

    with transaction.atomic():
        list(Category.objects.select_for_update().order_by("pk").values_list("pk", flat=True))
        existing_woo_ids = set(
            Category.objects.filter(woo_id__in=rows_by_id).values_list("woo_id", flat=True)
        )
        ordered_ids = [wid for wid in rows_by_id if wid in existing_woo_ids] + [
            wid for wid in rows_by_id if wid not in existing_woo_ids
        ]
        for woo_id in ordered_ids:
            ensure(woo_id)
    return resolved, stats


def sync_categories(client, counts=None):
    rows = [
        row for row in _category_rows(client)
        if isinstance(row, dict) and _valid_woo_id(row.get("id"))
    ]
    resolved, stats = import_category_rows(rows, client=client)
    if counts is not None:
        for key, value in stats.items():
            counts[key] = counts.get(key, 0) + value
    categories = {}
    for row in rows:
        item = resolved.get(row["id"])
        if item is not None:
            categories[row["id"]] = (item, row.get("parent") or None)
    return categories


def _cached_category(categories, woo_id):
    if not categories or woo_id not in categories:
        return None
    value = categories[woo_id]
    item = value[0] if isinstance(value, tuple) else value
    return item if isinstance(item, Category) else None


def _assign_woo_categories(data, client=None, categories=None, use_cached_categories=False):
    entries = []
    seen_ids = set()
    for entry in data.get("categories") or []:
        if not isinstance(entry, dict) or not _valid_woo_id(entry.get("id")) or entry["id"] in seen_ids:
            continue
        seen_ids.add(entry["id"])
        entries.append(entry)
    if not entries:
        return [], None

    if use_cached_categories and categories is not None:
        cached_items = [_cached_category(categories, entry["id"]) for entry in entries]
        if all(item is not None for item in cached_items):
            chosen = _deepest_category(cached_items)
            log.info(
                "Assigned WooCommerce product %s to category %s (%s).",
                data.get("id"), chosen.name, chosen.woo_id,
            )
            return [entry["id"] for entry in entries], chosen

    rows = []
    for entry in entries:
        fetched = _fetch_category_row(client, entry["id"]) if client is not None else None
        if fetched is not None:
            rows.append(fetched)
            continue
        if "parent" in entry:
            rows.append({
                "id": entry["id"],
                "name": entry.get("name") or "",
                "slug": entry.get("slug") or "",
                "description": entry.get("description") or "",
                "parent": entry.get("parent") or 0,
            })
            continue
        cached = _cached_category(categories, entry["id"])
        rows.append({
            "id": entry["id"],
            "name": entry.get("name") or getattr(cached, "name", "") or "",
            "slug": entry.get("slug") or getattr(cached, "woo_slug", "") or "",
            "_use_existing_parent": True,
        })

    resolved, _stats = import_category_rows(rows, client=client)
    missing = [entry["id"] for entry in entries if resolved.get(entry["id"]) is None]
    if missing:
        log.error(
            "WooCommerce product %s was not assigned because categories %s could not be imported.",
            data.get("id"), ", ".join(str(woo_id) for woo_id in missing),
        )
        raise WooError("A WooCommerce category could not be imported, so the product was not assigned.")
    chosen = _deepest_category([resolved[entry["id"]] for entry in entries])
    log.info(
        "Assigned WooCommerce product %s to category %s (%s).",
        data.get("id"), chosen.name, chosen.woo_id,
    )
    return [entry["id"] for entry in entries], chosen


def _customer_address(address):
    if not isinstance(address, dict):
        return ""
    lines = [
        " ".join(x for x in (address.get("first_name"), address.get("last_name")) if x),
        address.get("company"), address.get("address_1"), address.get("address_2"),
        " ".join(x for x in (address.get("city"), address.get("state"), address.get("postcode")) if x),
        address.get("country"),
    ]
    return "\n".join(str(value).strip() for value in lines if value and str(value).strip())[:1000]


def sync_customers(client, state=None):
    params = {"per_page": 100, "orderby": "id", "order": "asc"}
    rows = client.get_all("customers", params)
    stats = {"seen": 0, "created": 0, "updated": 0, "skipped": 0, "failed": 0, "errors": []}
    for data in rows:
        if not isinstance(data, dict):
            stats["skipped"] += 1
            continue
        woo_id = data.get("id")
        if not isinstance(woo_id, int) or isinstance(woo_id, bool) or woo_id <= 0:
            stats["skipped"] += 1
            continue
        stats["seen"] += 1
        try:
            with transaction.atomic():
                contact = Contact.objects.select_for_update().filter(woo_customer_id=woo_id).first()
                email = str(data.get("email") or "").strip()[:254]
                if contact is None and email:
                    contact = Contact.objects.select_for_update().filter(
                        email__iexact=email, is_system=False, woo_customer_id__isnull=True
                    ).first()
                if contact is None and email and Contact.objects.filter(
                    email__iexact=email, is_system=False
                ).exists():
                    stats["skipped"] += 1
                    continue
                created = contact is None
                contact = contact or Contact(woo_customer_id=woo_id)
                billing = data.get("billing") if isinstance(data.get("billing"), dict) else {}
                shipping = data.get("shipping") if isinstance(data.get("shipping"), dict) else {}
                name = " ".join(
                    str(value).strip() for value in (data.get("first_name"), data.get("last_name"))
                    if str(value or "").strip()
                )
                contact.name = (name or str(billing.get("company") or data.get("username") or email or f"Website customer {woo_id}"))[:200]
                contact.email = email
                contact.phone = str(data.get("phone") or billing.get("phone") or "")[:15]
                contact.address = _customer_address(billing)
                contact.shipping_address = _customer_address(shipping)
                contact.city = str(billing.get("city") or "")[:100]
                contact.country = str(billing.get("country") or "India")[:60]
                contact.is_customer = True
                contact.is_active = True
                contact.woo_customer_id = woo_id
                contact.woo_data = data
                contact.save()
                stats["created" if created else "updated"] += 1
        except Exception:
            stats["failed"] += 1
            log.exception("Could not import WooCommerce customer %s", woo_id)
            stats["errors"].append(f"Customer #{woo_id} could not be imported.")
    return stats


def sync_tags(client):
    tags = client.get_all("products/tags", {"hide_empty": "false", "per_page": 100})
    by_id, by_name = {}, {}
    for row in tags:
        if not isinstance(row, dict) or not _valid_woo_id(row.get("id")):
            continue
        name = (str(row.get("name") or "").strip() or f"Woo tag {row['id']}")[:100]
        tag = ProductTag.objects.filter(woo_id=row["id"]).first()
        if tag is None:
            tag = ProductTag.objects.filter(name__iexact=name).first()
        if tag is None:
            tag = ProductTag(name=name, woo_id=row["id"])
        else:
            tag.name = name
            tag.woo_id = row["id"]
        tag.description = str(row.get("description") or "")[:5000]
        try:
            with transaction.atomic():
                tag.save()
        except IntegrityError:
            log.warning("Could not save WooCommerce tag %s (%s).", name, row["id"], exc_info=True)
            continue
        by_id[row["id"]] = tag
        by_name[name.casefold()] = tag
    return by_id, by_name


def _remote_snapshot(data):
    return {
        "name": str(data.get("name") or ""),
        "sku": str(data.get("sku") or ""),
        "regular_price": str(data.get("regular_price") or ""),
        "sale_price": str(data.get("sale_price") or ""),
        "description": str(data.get("description") or ""),
        "short_description": str(data.get("short_description") or ""),
        "status": str(data.get("status") or "draft"),
        "tax_class": str(data.get("tax_class") or ""),
        "weight": str(data.get("weight") or ""),
        "dimensions": data.get("dimensions") or {},
        "attributes": data.get("attributes") or [],
        "categories": [c.get("id") for c in data.get("categories", []) if isinstance(c, dict)],
        "tags": [
            {"id": t.get("id"), "name": str(t.get("name") or "")}
            for t in data.get("tags", []) if isinstance(t, dict)
        ],
        "images": [
            {"id": i.get("id"), "src": str(i.get("src") or ""), "alt": str(i.get("alt") or "")}
            for i in data.get("images", []) if isinstance(i, dict)
        ],
    }


def _equal(field, left, right):
    if field in ("regular_price", "sale_price"):
        try:
            return Decimal(str(left or "0")) == Decimal(str(right or "0"))
        except InvalidOperation:
            return left == right
    return left == right


def _detect_conflicts(product, link, data):
    if not product or not link or not link.last_synced_data:
        return []
    baseline = link.last_synced_data
    remote = _remote_snapshot(data)
    local = _snapshot(product)
    conflicts = []
    for field in (
        "name", "sku", "regular_price", "sale_price", "description", "short_description",
        "status", "tax_class", "weight", "dimensions", "attributes",
    ):
        if field not in baseline:
            continue
        if (
            not _equal(field, local[field], baseline[field])
            and not _equal(field, remote[field], baseline[field])
            and not _equal(field, local[field], remote[field])
        ):
            conflicts.append(field)
            _save_conflict(product, field, local[field], remote[field])
            data[field] = local[field]
    return conflicts


def _save_conflict(product, field, pos_value, woo_value):
    ProductSyncConflict.objects.get_or_create(
        product=product,
        field_name=field,
        resolved_at__isnull=True,
        defaults={"pos_value": pos_value, "woo_value": woo_value},
    )


def _queue_review(woo_id, reason, payload):
    key = f"review:{woo_id}:{hashlib.sha256(reason.encode()).hexdigest()[:16]}"
    ProductSyncJob.objects.get_or_create(
        idempotency_key=key,
        defaults={
            "woo_product_id": woo_id,
            "direction": "woocommerce",
            "event_type": "review",
            "payload": {"reason": reason, "product": payload},
            "status": ProductSyncJob.Status.REVIEW,
            "last_error": reason,
        },
    )


def _sync_variable_product(data, client, categories=None, use_cached_categories=False):
    woo_id = data["id"]
    variations = client.get_all(f"products/{woo_id}/variations", {"per_page": 100})
    if not isinstance(variations, list):
        raise WooError("WooCommerce returned invalid product variations.")
    category_ids = [
        row["id"] for row in data.get("categories", [])
        if isinstance(row, dict) and isinstance(row.get("id"), int)
    ]
    images = [row for row in data.get("images", []) if isinstance(row, dict)]
    modified = _date(data.get("date_modified_gmt"))
    with transaction.atomic():
        _assign_woo_categories(data, client, categories, use_cached_categories=use_cached_categories)
        parent, created = WooVariableProduct.objects.select_for_update().get_or_create(woo_id=woo_id)
        parent.name = str(data.get("name") or "")[:200]
        parent.sku = str(data.get("sku") or "")[:100]
        parent.status = str(data.get("status") or "")[:20]
        parent.regular_price = _optional_decimal(data.get("regular_price"), "regular price")
        parent.sale_price = _optional_decimal(data.get("sale_price"), "sale price")
        parent.current_price = _optional_decimal(data.get("price"), "current price")
        parent.stock_quantity = _stock_quantity(data.get("stock_quantity"))
        parent.stock_status = str(data.get("stock_status") or "")[:20]
        parent.description = str(data.get("description") or "")[:20000]
        parent.short_description = str(data.get("short_description") or "")[:5000]
        parent.category_ids = category_ids
        parent.images = images
        parent.attributes = data.get("attributes") if isinstance(data.get("attributes"), list) else []
        parent.weight = str(data.get("weight") or "")[:30]
        dimensions = data.get("dimensions")
        parent.dimensions = dimensions if isinstance(dimensions, dict) else {}
        parent.date_modified = modified
        parent.raw_data = data
        parent.last_synced_at = timezone.now()
        parent.save()

        seen_ids = set()
        for row in variations:
            if not isinstance(row, dict) or not isinstance(row.get("id"), int) or isinstance(row.get("id"), bool):
                continue
            variation_id = row["id"]
            seen_ids.add(variation_id)
            variation, _ = WooProductVariation.objects.select_for_update().get_or_create(
                woo_id=variation_id, defaults={"parent": parent}
            )
            variation.parent = parent
            variation.sku = str(row.get("sku") or "")[:100]
            variation.status = str(row.get("status") or "")[:20]
            variation.regular_price = _optional_decimal(row.get("regular_price"), "variation regular price")
            variation.sale_price = _optional_decimal(row.get("sale_price"), "variation sale price")
            variation.current_price = _optional_decimal(row.get("price"), "variation current price")
            variation.stock_quantity = _stock_quantity(row.get("stock_quantity"))
            variation.stock_status = str(row.get("stock_status") or "")[:20]
            variation.description = str(row.get("description") or "")[:20000]
            image = row.get("image")
            variation.image = image if isinstance(image, dict) else {}
            attributes = row.get("attributes")
            variation.attributes = attributes if isinstance(attributes, list) else []
            variation.weight = str(row.get("weight") or "")[:30]
            dimensions = row.get("dimensions")
            variation.dimensions = dimensions if isinstance(dimensions, dict) else {}
            variation.date_modified = _date(row.get("date_modified_gmt"))
            variation.raw_data = row
            variation.is_active = str(row.get("status") or "publish") == "publish"
            variation.last_synced_at = timezone.now()
            variation.save()
        parent.variations.exclude(woo_id__in=seen_ids).update(is_active=False)
    return "created" if created else "updated"


def sync_product_from_woo(data, categories=None, tags=None, client=None, use_cached_categories=False):
    if not isinstance(data, dict) or not isinstance(data.get("id"), int) or isinstance(data.get("id"), bool):
        raise WooError("WooCommerce returned an invalid product.")
    data = dict(data)
    woo_id = data["id"]
    status = str(data.get("status") or "draft")
    product_type = str(data.get("type") or "simple")
    if product_type == "variable":
        if status == "trash":
            parent = WooVariableProduct.objects.filter(woo_id=woo_id).first()
            if parent:
                parent.status = "trash"
                parent.save(update_fields=["status"])
                parent.variations.update(is_active=False)
            return "archived"
        if client is None:
            _queue_review(woo_id, "Variable products require a variation catalog refresh.", data)
            return "review"
        return _sync_variable_product(data, client, categories, use_cached_categories=use_cached_categories)
    if product_type != "simple":
        _queue_review(woo_id, f"Unsupported WooCommerce product type: {product_type}", data)
        return "review"
    return _sync_simple_product_from_woo(
        data, categories, tags, client, use_cached_categories=use_cached_categories
    )


@transaction.atomic
def _sync_simple_product_from_woo(
    data, categories=None, tags=None, client=None, use_cached_categories=False
):
    original_remote_snapshot = _remote_snapshot(data)
    woo_id = data["id"]
    status = str(data.get("status") or "draft")
    if status == "trash":
        link = WooLink.objects.filter(
            woo_product_id=woo_id,
            woo_variation_id__isnull=True,
        ).select_related("product").first()
        if link:
            link.product.is_active = False
            link.product.woo_status = "trash"
            link.product._sync_origin = "woocommerce"
            link.product.save(update_fields=["is_active", "woo_status", "updated_at"])
            link.sync_status = "synced"
            link.last_synced_at = timezone.now()
            link.save(update_fields=["sync_status", "last_synced_at"])
        return "archived"
    if status not in {"publish", "draft", "private", "pending"}:
        status = "draft"

    sku = str(data.get("sku") or "").strip()
    link = WooLink.objects.filter(
        woo_product_id=woo_id,
        woo_variation_id__isnull=True,
    ).select_related("product").first()
    product = link.product if link else None
    modified = _date(data.get("date_modified_gmt"))
    if link and link.woo_modified and modified and modified < link.woo_modified:
        return "updated"
    if product is None and sku:
        product = Product.objects.filter(code__iexact=sku).first()
    if product:
        other = WooLink.objects.filter(
            product=product, woo_product_id__isnull=False
        ).exclude(woo_product_id=woo_id).first()
        if other:
            _queue_review(woo_id, f"SKU {sku!r} is already mapped to WooCommerce product #{other.woo_product_id}.", data)
            return "review"
    if len(sku) > 30:
        _queue_review(woo_id, "WooCommerce SKU is longer than the POS SKU field allows.", data)
        return "review"
    if sku and Product.objects.filter(code__iexact=sku).exclude(pk=getattr(product, "pk", None)).exists():
        _queue_review(woo_id, f"SKU {sku!r} is already assigned to another POS product.", data)
        return "review"
    conflict_fields = []
    if product:
        remote_values = _remote_snapshot(data)
        for conflict in ProductSyncConflict.objects.filter(product=product, resolved_at__isnull=True):
            field = conflict.field_name
            if field in remote_values and _equal(field, remote_values[field], conflict.pos_value):
                conflict.resolved_at = timezone.now()
                conflict.resolution = "matched"
                conflict.save(update_fields=["resolved_at", "resolution"])
            elif field in remote_values:
                data[field] = conflict.pos_value
                conflict_fields.append(field)
        conflict_fields.extend(_detect_conflicts(product, link, data))
        conflict_fields = list(dict.fromkeys(conflict_fields))

    tags = tags or {}
    category_ids, category = _assign_woo_categories(
        data, client, categories, use_cached_categories=use_cached_categories
    )
    regular = _decimal(data.get("regular_price") or data.get("price"), "regular price")
    sale = _decimal(data.get("sale_price") or regular, "sale price")
    if sale > regular:
        _queue_review(woo_id, "WooCommerce sale price exceeds the regular price.", data)
        return "review"

    created = product is None
    product = product or Product(name=str(data.get("name") or f"Woo product {woo_id}")[:200])
    product.name = str(data.get("name") or product.name)[:200]
    product.code = sku or product.code
    product.mrp = regular
    product.sale_price = sale
    product.description = str(data.get("description") or "")[:20000]
    product.short_description = str(data.get("short_description") or "")[:5000]
    product.weight = str(data.get("weight") or "")[:30]
    product.dimensions = {
        key: str((data.get("dimensions") or {}).get(key) or "")
        for key in ("length", "width", "height")
    }
    product.attributes = data.get("attributes") or []
    product.woo_tax_class = str(data.get("tax_class") or "")[:100]
    product.woo_status = status[:20]
    product.is_active = status == "publish"
    product.category = category
    product.woo_tags = [
        {"id": row.get("id"), "name": str(row.get("name") or "")}
        for row in data.get("tags", []) if isinstance(row, dict)
    ]
    product.woo_images = [
        {"id": row.get("id"), "src": str(row.get("src") or ""), "alt": str(row.get("alt") or "")}
        for row in data.get("images", []) if isinstance(row, dict)
    ]
    product._sync_origin = "woocommerce"
    product.save()

    if link is None:
        link = WooLink.objects.filter(product=product, woo_product_id__isnull=True).first()
        if link is None:
            link = WooLink(product=product)
        link.woo_product_id = woo_id
    link.woo_type = "simple"
    link.woo_category_ids = category_ids
    link.woo_image_ids = [r.get("id") for r in data.get("images", []) if isinstance(r, dict) and r.get("id")]
    link.woo_modified = _date(data.get("date_modified_gmt"))
    link.last_synced_at = timezone.now()
    link.last_synced_data = original_remote_snapshot
    link.woo_stock_quantity = (
        _stock_quantity(data.get("stock_quantity"))
        if data.get("manage_stock") and data.get("stock_quantity") is not None else None
    )
    link.woo_stock_status = str(data.get("stock_status") or "")[:20]
    link.woo_current_price = _optional_decimal(
        data.get("price") or data.get("sale_price") or data.get("regular_price"), "current price"
    )
    link.stock_sync_origin = "woocommerce"
    link.stock_sync_at = timezone.now()
    link.sync_status = "review" if conflict_fields else "synced"
    link.sync_error = ""
    link.needs_review = bool(conflict_fields)
    link.save()

    product.tags.set([
        tags[tag["id"]]
        for tag in product.woo_tags
        if tag.get("id") in tags
    ])
    return "created" if created else "updated"


def _ensure_category(client, category, ancestors=None):
    if category is None:
        return None
    if category.woo_id:
        return category.woo_id
    ancestors = set() if ancestors is None else ancestors
    if category.pk in ancestors:
        raise WooError("A product category has a circular parent relationship.")
    ancestors.add(category.pk)
    parent_id = _ensure_category(client, category.parent, ancestors) if category.parent_id else None
    payload = {"name": category.name, "description": category.description}
    if parent_id:
        payload["parent"] = parent_id
    response = client.post("products/categories", payload)
    category.woo_id = response["id"]
    slug = str(response.get("slug") or "").strip()[:100]
    update_fields = ["woo_id", "updated_at"]
    if slug and category.woo_slug != slug:
        category.woo_slug = slug
        update_fields.append("woo_slug")
    category._sync_origin = "woocommerce"
    category.save(update_fields=update_fields)
    return category.woo_id


def _ensure_tags(client, product):
    tags = []
    for item in product.woo_tags if isinstance(product.woo_tags, list) else []:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        tag = ProductTag.objects.filter(woo_id=item.get("id")).first() if item.get("id") else None
        tag = tag or ProductTag.objects.filter(name__iexact=item["name"]).first()
        if tag is None or tag.woo_id is None:
            created = client.post("products/tags", {"name": item["name"]})
            tag = tag or ProductTag(name=item["name"])
            tag.woo_id = created["id"]
            tag.name = created.get("name") or item["name"]
            tag.save()
        tags.append({"id": tag.woo_id})
    return tags


def _image_payload(client, product, link):
    images = []
    files = []
    if product.image:
        files.append((product.image, product.image.name))
    for gallery in product.images.all():
        files.append((gallery.image, gallery.image.name))

    hashes = []
    old_hashes = link.last_synced_data.get("image_hashes", [])
    media_ids = list(link.woo_image_ids or [])[:len(files)]
    if not files and old_hashes:
        link.woo_image_ids = []
        link.last_synced_data["image_hashes"] = []
        link.save(update_fields=["woo_image_ids", "last_synced_data"])
        return []
    for index, (image, _) in enumerate(files):
        try:
            with image.open("rb") as stream:
                digest = hashlib.sha256(stream.read()).hexdigest()
        except (OSError, ValueError):
            raise WooError("A local product image could not be read.") from None
        hashes.append(digest)
        if index < len(media_ids) and index < len(old_hashes) and old_hashes[index] == digest:
            media_id = media_ids[index]
        else:
            raise WooError(
                "Local image uploads are disabled; website sync uses only the WooCommerce REST API."
            )
        images.append({"id": media_id})
    link.woo_image_ids = media_ids
    link.last_synced_data["image_hashes"] = hashes
    if not images:
        images = [{"id": media_id} for media_id in media_ids]
    return images


def _pos_stock_target(product, holdback=0):
    if not product.track_stock:
        return None
    if not product.is_active:
        return 0
    return max(0, math.floor(current_stock(product)) - holdback)


def _pos_payload(client, product, link, fields=None, holdback=0):
    fields = set(fields or PRODUCT_FIELDS)
    category_id = _ensure_category(client, product.category) if "categories" in fields else None
    payload = {}
    values = {
        "name": product.name,
        "sku": product.code or "",
        "regular_price": str(product.mrp or product.sale_price),
        "sale_price": str(product.sale_price) if product.sale_price < product.mrp else "",
        "description": product.description,
        "short_description": product.short_description,
        "status": "publish" if product.is_active else (
            product.woo_status if product.woo_status in ("draft", "private", "pending") else "draft"
        ),
        "tax_class": product.woo_tax_class,
        "weight": product.weight,
        "dimensions": product.dimensions or {},
        "attributes": product.attributes or [],
    }
    payload.update({key: value for key, value in values.items() if key in fields})
    if "categories" in fields:
        payload["categories"] = [{"id": category_id}] if category_id else []
    if "tags" in fields:
        payload["tags"] = _ensure_tags(client, product)
    if "images" in fields:
        payload["images"] = _image_payload(client, product, link)
    if "stock" in fields:
        payload["manage_stock"] = product.track_stock
        if product.track_stock:
            payload["stock_quantity"] = _pos_stock_target(product, holdback)
    return payload


def _mapped_variation(client, link):
    if not link.woo_variation_id:
        raise WooError("This WooCommerce variable product has no mapped variation ID.")

    variation = WooProductVariation.objects.select_related("parent").filter(
        woo_id=link.woo_variation_id
    ).first()
    if variation:
        if variation.parent.woo_id != link.woo_product_id:
            raise WooError("The mapped WooCommerce variation belongs to a different product.")
        return variation

    rows = client.get_all(f"products/{link.woo_product_id}/variations", {"per_page": 100})
    row = next((
        item for item in rows
        if isinstance(item, dict)
        and item.get("id") == link.woo_variation_id
    ), None)
    if row is None:
        raise WooError("The mapped WooCommerce variation could not be found.")
    parent, _ = WooVariableProduct.objects.get_or_create(woo_id=link.woo_product_id)
    variation, _ = WooProductVariation.objects.get_or_create(
        woo_id=link.woo_variation_id,
        defaults={"parent": parent},
    )
    variation.parent = parent
    variation.sku = str(row.get("sku") or "")[:100]
    variation.status = str(row.get("status") or "")[:20]
    variation.is_active = variation.status == "publish"
    variation.raw_data = row
    variation.save(update_fields=["parent", "sku", "status", "is_active", "raw_data"])
    return variation


def _record_stock_push(link, product, payload, response, pushed_at):
    link.last_pushed_qty = payload.get("stock_quantity") if product.track_stock else None
    link.last_pushed_at = pushed_at
    link.woo_stock_quantity = (
        Decimal(payload["stock_quantity"]) if product.track_stock and "stock_quantity" in payload else None
    )
    link.woo_stock_status = str(
        response.get("stock_status")
        or (
            ("instock" if link.woo_stock_quantity and link.woo_stock_quantity > 0 else "outofstock")
            if product.track_stock else link.woo_stock_status
        )
    )[:20]
    link.stock_sync_origin = "pos"
    link.stock_sync_at = pushed_at


def _stock_request_payload(payload):
    return {
        key: payload[key]
        for key in ("manage_stock", "stock_quantity")
        if key in payload
    }


def _put_with_context(client, endpoint, payload):
    path = endpoint.lstrip("/")
    endpoint = f"PUT /{path}"
    request_payload = _stock_request_payload(payload)
    try:
        response = client.put(path, payload)
    except WooError as exc:
        exc.add_request_context(endpoint, payload)
        client.last_request = {
            "endpoint": endpoint,
            "http_status": exc.status_code,
            "request_payload": request_payload,
            "response_body": exc.response_body[:2000],
        }
        raise
    response_fields = ("id", "manage_stock", "stock_quantity", "stock_status")
    response_summary = (
        {key: response[key] for key in response_fields if key in response}
        if isinstance(response, dict) else response
    )
    client.last_request = {
        "endpoint": endpoint,
        "http_status": getattr(client, "last_http_status", None) or 200,
        "request_payload": request_payload,
        "response_body": json.dumps(response_summary, sort_keys=True, default=str)[:2000],
    }
    return response


def _post_with_context(client, endpoint, payload):
    endpoint = endpoint.lstrip("/")
    try:
        response = client.post(endpoint, payload)
    except WooError as exc:
        exc.add_request_context(f"POST /{endpoint}", payload)
        client.last_request = {
            "endpoint": f"POST /{endpoint}",
            "http_status": exc.status_code,
            "request_payload": _stock_request_body(payload),
            "response_body": exc.response_body[:2000],
        }
        raise
    response_fields = ("id", "manage_stock", "stock_quantity", "stock_status", "error")
    response_summary = {}
    if isinstance(response, dict):
        response_summary = {key: response[key] for key in response_fields if key in response}
        if isinstance(response.get("update"), list):
            response_summary["update"] = [
                {key: row[key] for key in response_fields if key in row}
                for row in response["update"] if isinstance(row, dict)
            ]
    else:
        response_summary = response
    client.last_request = {
        "endpoint": f"POST /{endpoint}",
        "http_status": getattr(client, "last_http_status", None) or 200,
        "request_payload": _stock_request_body(payload),
        "response_body": json.dumps(response_summary, sort_keys=True, default=str)[:2000],
    }
    return response


def _verify_stock_response(client, response, expected_id, payload):
    attempt = getattr(client, "last_request", None) or {}
    endpoint = attempt.get("endpoint", "")
    status_code = attempt.get("http_status")
    response_body = attempt.get("response_body", "")
    if not isinstance(response, dict) or response.get("id") != expected_id:
        raise WooError(
            "WooCommerce returned an invalid product update.",
            endpoint=endpoint,
            status_code=status_code,
            response_body=response_body,
            request_payload=_stock_request_payload(payload),
        )
    if response.get("manage_stock") is not payload["manage_stock"]:
        raise WooError(
            "WooCommerce did not apply the requested stock-management setting.",
            endpoint=endpoint,
            status_code=status_code,
            response_body=response_body,
            request_payload=_stock_request_payload(payload),
        )
    if "stock_quantity" in payload:
        try:
            actual_quantity = Decimal(str(response.get("stock_quantity")))
        except (InvalidOperation, TypeError, ValueError):
            actual_quantity = None
        if actual_quantity is None or not actual_quantity.is_finite() or actual_quantity != Decimal(
            str(payload["stock_quantity"])
        ):
            raise WooError(
                "WooCommerce did not return the requested stock quantity.",
                endpoint=endpoint,
                status_code=status_code,
                response_body=response_body,
                request_payload=_stock_request_payload(payload),
            )


def _push_variable_stock(client, product, link, holdback):
    variation = _mapped_variation(client, link)
    payload = {"manage_stock": product.track_stock}
    if product.track_stock:
        payload["stock_quantity"] = _pos_stock_target(product, holdback)
    target = payload.get("stock_quantity")
    already_sent_disabled_stock = (
        not product.track_stock
        and link.stock_sync_origin == "pos"
        and link.last_pushed_at is not None
        and link.woo_stock_quantity is None
    )
    if (product.track_stock and link.last_pushed_qty == target) or already_sent_disabled_stock:
        link.sync_status = "synced"
        link.sync_error = ""
        link.save(update_fields=["sync_status", "sync_error"])
        return

    endpoint = f"products/{link.woo_product_id}/variations/{link.woo_variation_id}"
    response = _put_with_context(client, endpoint, payload)
    _verify_stock_response(client, response, link.woo_variation_id, payload)

    pushed_at = timezone.now()
    variation.stock_quantity = Decimal(target) if product.track_stock else None
    variation.stock_status = str(
        response.get("stock_status")
        or (
            ("instock" if target else "outofstock")
            if product.track_stock else variation.stock_status
        )
    )[:20]
    variation.last_synced_at = pushed_at
    variation.raw_data = dict(variation.raw_data)
    variation.raw_data["manage_stock"] = product.track_stock
    if product.track_stock:
        variation.raw_data["stock_quantity"] = target
    else:
        variation.raw_data.pop("stock_quantity", None)
    variation.raw_data["stock_status"] = variation.stock_status
    variation.save(update_fields=[
        "stock_quantity", "stock_status", "last_synced_at", "raw_data",
    ])
    stock_payload = {"manage_stock": product.track_stock}
    if product.track_stock:
        stock_payload["stock_quantity"] = target
    _record_stock_push(link, product, stock_payload, response, pushed_at)
    link.last_synced_at = pushed_at
    link.woo_modified = _date(response.get("date_modified_gmt"))
    link.sync_status = "synced"
    link.sync_error = ""
    link.save(update_fields=[
        "last_pushed_qty", "last_pushed_at", "last_synced_at", "woo_modified",
        "woo_stock_quantity", "woo_stock_status", "stock_sync_origin",
        "stock_sync_at", "sync_status", "sync_error",
    ])


def _run_pos_job(client, job):
    if job.event_type == "deleted":
        if job.woo_product_id:
            client.put(f"products/{job.woo_product_id}", {"status": "draft"})
        return
    if job.product_id is None:
        if job.event_type == "stock":
            raise WooError("The stock sync job has no POS product.")
        return
    product = Product.objects.select_related("category", "category__parent").get(pk=job.product_id)
    link = WooLink.objects.select_for_update().filter(product=product).first()
    if not job.payload.get("allow_offline") and (link is None or not link.sell_online):
        if job.event_type == "stock":
            raise WooError("The product is not enabled for online synchronization.")
        return
    if job.event_type == "stock" and (link is None or link.woo_product_id is None):
        raise WooError("The product has no WooCommerce mapping for stock synchronization.")
    if link is None:
        link = WooLink.objects.create(product=product, sync_status="pending")
    if link.woo_product_id is None and job.event_type == "stock":
        raise WooError("The product has no WooCommerce mapping for stock synchronization.")
    fields = job.payload.get("fields") or PRODUCT_FIELDS
    state = SyncState.objects.filter(pk=1).first()
    holdback = state.holdback_units if state else 0
    if fields == ["stock"] and link.woo_type == "simple":
        target = _pos_stock_target(product, holdback) if product.track_stock else None
        already_sent_disabled_stock = (
            not product.track_stock
            and link.stock_sync_origin == "pos"
            and link.last_pushed_at is not None
            and link.woo_stock_quantity is None
        )
        if (product.track_stock and link.last_pushed_qty == target) or already_sent_disabled_stock:
            link.sync_status = "synced"
            link.sync_error = ""
            link.save(update_fields=["sync_status", "sync_error"])
            return
    if link.woo_type == "variable" and "stock" in fields:
        _push_variable_stock(client, product, link, holdback)
        fields = [field for field in fields if field != "stock"]
    if link.woo_type == "variable":
        if fields:
            link.needs_review = True
            link.sync_status = "review"
            link.sync_error = "Only stock fields are synchronized for mapped WooCommerce variations."
            link.save(update_fields=["needs_review", "sync_status", "sync_error"])
        return
    has_conflicts = False
    if link.woo_product_id and link.last_synced_data and any(field != "stock" for field in fields):
        remote, _ = client.get_page(f"products/{link.woo_product_id}")
        remote_snapshot = _remote_snapshot(remote)
        local_snapshot = _snapshot(product)
        baseline = link.last_synced_data
        force_fields = set(job.payload.get("force_fields") or [])
        outgoing = {
            "sku": "sku", "name": "name", "regular_price": "regular_price",
            "sale_price": "sale_price", "description": "description",
            "short_description": "short_description", "status": "status",
            "tax_class": "tax_class", "weight": "weight", "dimensions": "dimensions",
            "attributes": "attributes",
        }
        allowed = []
        for field in fields:
            if field not in outgoing:
                allowed.append(field)
                continue
            remote_field = outgoing[field]
            if remote_field in baseline and (
                remote_field not in force_fields
                and
                not _equal(remote_field, local_snapshot[remote_field], baseline[remote_field])
                and not _equal(remote_field, remote_snapshot[remote_field], baseline[remote_field])
                and not _equal(remote_field, local_snapshot[remote_field], remote_snapshot[remote_field])
            ):
                _save_conflict(
                    product, remote_field, local_snapshot[remote_field], remote_snapshot[remote_field]
                )
                has_conflicts = True
            else:
                allowed.append(field)
        fields = allowed
    if not fields:
        link.needs_review = has_conflicts
        link.sync_status = "review" if has_conflicts else "synced"
        link.sync_error = ""
        link.save(update_fields=["needs_review", "sync_status", "sync_error"])
        return
    payload = _pos_payload(
        client,
        product,
        link,
        fields,
        holdback,
    )
    if link.woo_product_id is None:
        existing = client.get_all("products", {"sku": product.code or "", "per_page": 100}) if product.code else []
        matching = [row for row in existing if isinstance(row, dict) and row.get("sku") == product.code]
        if len(matching) > 1 or (matching and str(matching[0].get("name") or "").casefold() != product.name.casefold()):
            raise WooError("A WooCommerce product with this SKU exists but does not match; review the mapping.")
        if matching:
            response = matching[0]
            if response.get("type") == "variable":
                raise WooError(
                    "This SKU belongs to a variable product; use Match products to map its specific variation."
                )
            link.woo_product_id = response["id"]
            link.woo_type = response.get("type", "simple")
            endpoint = f"products/{link.woo_product_id}"
            response = _put_with_context(
                client,
                endpoint,
                _pos_payload(client, product, link, [*PRODUCT_FIELDS, "stock"]),
            )
        else:
            response = _post_with_context(
                client,
                "products",
                _pos_payload(client, product, link, [*PRODUCT_FIELDS, "stock"]),
            )
            link.woo_product_id = response["id"]
            link.woo_type = response.get("type", "simple")
    else:
        response = _put_with_context(client, f"products/{link.woo_product_id}", payload)
    if "stock" in fields and link.woo_type != "variable":
        _verify_stock_response(client, response, link.woo_product_id, payload)
    image_hashes = link.last_synced_data.get("image_hashes", [])
    link.woo_modified = _date(response.get("date_modified_gmt"))
    link.last_synced_at = timezone.now()
    link.last_synced_data = _remote_snapshot(response)
    if image_hashes:
        link.last_synced_data["image_hashes"] = image_hashes
    link.sync_status = "review" if has_conflicts else "synced"
    link.sync_error = ""
    link.needs_review = has_conflicts
    if "stock" in fields:
        _record_stock_push(link, product, payload, response, timezone.now())
    link.save()


def _run_woo_job(client, job):
    if job.event_type == "deleted":
        link = WooLink.objects.filter(
            woo_product_id=job.woo_product_id,
            woo_variation_id__isnull=True,
        ).select_related("product").first()
        if link:
            product = link.product
            product.is_active = False
            product.woo_status = "trash"
            product._sync_origin = "woocommerce"
            product.save(update_fields=["is_active", "woo_status", "updated_at"])
            link.sync_status = "synced"
            link.needs_review = False
            link.last_synced_at = timezone.now()
            link.save(update_fields=["sync_status", "needs_review", "last_synced_at"])
        return
    data, _ = client.get_page(f"products/{job.woo_product_id}")
    link = WooLink.objects.filter(
        woo_product_id=job.woo_product_id,
        woo_variation_id__isnull=True,
    ).select_related("product").first()
    force_fields = set(job.payload.get("force_fields") or [])
    if link and force_fields:
        baseline = dict(link.last_synced_data)
        local = _snapshot(link.product)
        for field in force_fields:
            if field in local:
                baseline[field] = local[field]
        link.last_synced_data = baseline
        link.save(update_fields=["last_synced_data"])
    categories = {
        c.woo_id: (c, c.parent_id) for c in Category.objects.exclude(woo_id__isnull=True)
    }
    tags = {t.woo_id: t for t in ProductTag.objects.exclude(woo_id__isnull=True)}
    sync_product_from_woo(data, categories, tags, client=client)


def _save_sync_attempt(job, client, succeeded, exc=None, attempted_at=None):
    request_data = getattr(client, "last_request", None) or {}
    product = Product.objects.filter(pk=job.product_id).first() if job.product_id else None
    link = WooLink.objects.filter(product_id=job.product_id).first() if job.product_id else None
    request_payload = (
        getattr(exc, "request_payload", None)
        or request_data.get("request_payload")
        or {}
    )
    response_body = (
        getattr(exc, "response_body", "")
        or request_data.get("response_body", "")
    )
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = request_data.get("http_status")
    ProductSyncAttempt.objects.create(
        job=job,
        attempt_number=job.attempts,
        attempted_at=attempted_at or timezone.now(),
        succeeded=succeeded,
        product_name=product.name if product else "",
        sku=product.code if product else "",
        woo_product_id=link.woo_product_id if link else job.woo_product_id,
        woo_variation_id=link.woo_variation_id if link else None,
        endpoint=getattr(exc, "endpoint", "") or request_data.get("endpoint", ""),
        http_status=status_code,
        requested_stock_quantity=request_payload.get("stock_quantity"),
        response_body=response_body[:2000],
        error=str(exc)[:2000] if exc else "",
    )


def process_product_jobs(client, limit=100, direction=None, event_type=None, job_ids=None):
    counts = {"processed": 0, "failed": 0, "retrying": 0, "terminal": 0}
    if event_type == "stock":
        return counts
    state = SyncState.objects.filter(pk=1).first()
    if (
        state is None
        or not state.is_enabled
        or state.dry_run
        or state.is_paused
        or (state.circuit_open_until and state.circuit_open_until > timezone.now())
    ):
        return counts
    stale_jobs = ProductSyncJob.objects.filter(
        status=ProductSyncJob.Status.PROCESSING,
        updated_at__lt=timezone.now() - timedelta(minutes=10),
    )
    pending_jobs = ProductSyncJob.objects.filter(
        status=ProductSyncJob.Status.PENDING,
        available_at__lte=timezone.now(),
    )
    if direction:
        stale_jobs = stale_jobs.filter(direction=direction)
        pending_jobs = pending_jobs.filter(direction=direction)
    if event_type:
        stale_jobs = stale_jobs.filter(event_type=event_type)
        pending_jobs = pending_jobs.filter(event_type=event_type)
    else:
        stale_jobs = stale_jobs.exclude(event_type="stock")
        pending_jobs = pending_jobs.exclude(event_type="stock")
    if job_ids is not None:
        stale_jobs = stale_jobs.filter(pk__in=job_ids)
        pending_jobs = pending_jobs.filter(pk__in=job_ids)
    stale_jobs.update(status=ProductSyncJob.Status.PENDING, available_at=timezone.now())
    for job_id in pending_jobs.order_by("created_at", "id").values_list("pk", flat=True)[:limit]:
        with transaction.atomic():
            job = ProductSyncJob.objects.select_for_update().filter(
                pk=job_id, status=ProductSyncJob.Status.PENDING
            ).first()
            if job is None:
                continue
            job.status = ProductSyncJob.Status.PROCESSING
            job.attempts += 1
            job.save(update_fields=["status", "attempts", "updated_at"])
        if hasattr(client, "last_request"):
            client.last_request = None
        try:
            with transaction.atomic():
                locked = ProductSyncJob.objects.select_for_update().get(pk=job_id)
                if locked.direction == "pos":
                    _run_pos_job(client, locked)
                else:
                    _run_woo_job(client, locked)
                _save_sync_attempt(locked, client, succeeded=True)
                locked.status = ProductSyncJob.Status.DONE
                locked.last_error = ""
                locked.save(update_fields=["status", "last_error", "updated_at"])
        except Exception as exc:
            delay = min(3600, 30 * (2 ** min(job.attempts - 1, 7)))
            failed_at = timezone.now()
            retryable = getattr(exc, "retryable", not isinstance(exc, WooError))
            will_retry = retryable and job.attempts < 10
            error_text = str(exc)[:2000]
            ProductSyncJob.objects.filter(pk=job_id).update(
                status=ProductSyncJob.Status.PENDING if will_retry else ProductSyncJob.Status.FAILED,
                available_at=timezone.now() + timedelta(seconds=delay),
                last_error=error_text,
                updated_at=failed_at,
            )
            if job.product_id:
                WooLink.objects.filter(product_id=job.product_id).update(
                    sync_status="failed", sync_error=error_text
                )
            _save_sync_attempt(job, client, succeeded=False, exc=exc, attempted_at=failed_at)
            log.exception("Product sync job %s failed", job_id)
            counts["failed"] += 1
            counts["retrying" if will_retry else "terminal"] += 1
        counts["processed"] += 1
    return counts


def _stock_backoff(attempts):
    return (5, 15, 60)[min(max(attempts - 1, 0), 2)]


def _stock_job_payload(job):
    payload = {"id": job.woo_variation_id or job.woo_product_id, "manage_stock": job.stock_quantity is not None}
    if job.stock_quantity is not None:
        payload["stock_quantity"] = int(job.stock_quantity)
    return payload


def _stock_request_body(payload):
    if isinstance(payload, dict) and isinstance(payload.get("update"), list):
        return {
            "update": [
                {
                    key: row[key]
                    for key in ("id", "manage_stock", "stock_quantity")
                    if key in row
                }
                for row in payload["update"]
                if isinstance(row, dict)
            ]
        }
    return _stock_request_payload(payload)


def _stock_result_error(job, response):
    if not isinstance(response, dict) or response.get("id") != (
        job.woo_variation_id or job.woo_product_id
    ):
        return "WooCommerce did not confirm the requested product ID."
    if "error" in response:
        detail = response.get("error")
        return str(detail.get("message") if isinstance(detail, dict) else detail)
    if "manage_stock" in response and response["manage_stock"] is not (job.stock_quantity is not None):
        return "WooCommerce did not apply the requested stock-management setting."
    if job.stock_quantity is not None:
        try:
            actual = Decimal(str(response.get("stock_quantity")))
        except (InvalidOperation, TypeError, ValueError):
            return "WooCommerce did not confirm the requested stock quantity."
        if actual != job.stock_quantity:
            return "WooCommerce returned a different stock quantity."
    return None


def _adapt_stock_batch(error=False, duration=0):
    with transaction.atomic():
        state = SyncState.objects.select_for_update().get_or_create(pk=1)[0]
        size = min(10, max(1, state.stock_batch_size or 10))
        clean = state.clean_stock_requests
        if error or duration > 8:
            state.stock_batch_size = max(1, size // 2)
            state.clean_stock_requests = 0
        else:
            clean += 1
            if clean >= 10:
                state.stock_batch_size = min(10, size + 1)
                clean = 0
            state.clean_stock_requests = clean
        state.save(update_fields=["stock_batch_size", "clean_stock_requests"])


def _finish_stock_job(job, response, client):
    now = timezone.now()
    request_data = getattr(client, "last_request", None) or {}
    link = WooLink.objects.select_for_update().filter(product_id=job.product_id).first()
    if link is None:
        raise WooError("The product has no WooCommerce mapping for stock synchronization.")
    quantity = job.stock_quantity
    link.last_pushed_qty = int(quantity) if quantity is not None else None
    link.last_pushed_at = now
    link.woo_stock_quantity = quantity
    link.woo_stock_status = str(
        response.get("stock_status")
        or (("instock" if quantity and quantity > 0 else "outofstock") if quantity is not None else "")
    )[:20]
    link.stock_sync_origin = "pos"
    link.stock_sync_at = now
    link.sync_status = "synced"
    link.sync_error = ""
    link.save(update_fields=[
        "last_pushed_qty", "last_pushed_at", "woo_stock_quantity", "woo_stock_status",
        "stock_sync_origin", "stock_sync_at", "sync_status", "sync_error",
    ])
    job.status = ProductSyncJob.Status.DONE
    job.last_error = ""
    job.save(update_fields=["status", "last_error", "updated_at"])
    ProductSyncAttempt.objects.create(
        job=job,
        attempt_number=job.attempts,
        attempted_at=now,
        succeeded=True,
        product_name=job.product.name if job.product_id else "",
        sku=job.product.code if job.product_id else "",
        woo_product_id=job.woo_product_id,
        woo_variation_id=job.woo_variation_id,
        endpoint=request_data.get("endpoint", ""),
        http_status=request_data.get("http_status") or (
            getattr(client, "last_http_status", None) if client else None
        ),
        requested_stock_quantity=quantity,
        response_body=request_data.get("response_body", ""),
    )
    SyncState.objects.filter(pk=1).update(stock_last_success_at=now)


def _fail_stock_job(job, error_text, retryable=True, client=None):
    now = timezone.now()
    request_data = (getattr(client, "last_request", None) or {}) if client else {}
    will_retry = retryable and job.attempts < 10
    delay = _stock_backoff(job.attempts)
    job.status = ProductSyncJob.Status.PENDING if will_retry else ProductSyncJob.Status.FAILED
    job.available_at = now + timedelta(seconds=delay)
    job.last_error = error_text[:2000]
    job.save(update_fields=["status", "available_at", "last_error", "updated_at"])
    if job.product_id:
        WooLink.objects.filter(product_id=job.product_id).update(
            sync_status="failed", sync_error=job.last_error
        )
    ProductSyncAttempt.objects.create(
        job=job,
        attempt_number=job.attempts,
        attempted_at=now,
        succeeded=False,
        product_name=job.product.name if job.product_id else "",
        sku=job.product.code if job.product_id else "",
        woo_product_id=job.woo_product_id,
        woo_variation_id=job.woo_variation_id,
        endpoint=request_data.get("endpoint", ""),
        http_status=request_data.get("http_status") or (
            getattr(client, "last_http_status", None) if client else None
        ),
        requested_stock_quantity=job.stock_quantity,
        response_body=request_data.get("response_body", ""),
        error=job.last_error,
    )
    SyncState.objects.filter(pk=1).update(stock_last_error=job.last_error)


def _record_stock_job_result(job, response, client, error_text=None):
    with transaction.atomic():
        current = ProductSyncJob.objects.select_for_update().filter(pk=job.pk).first()
        if current is None:
            return False

        same_target = (
            current.stock_quantity == job.stock_quantity
            and current.woo_product_id == job.woo_product_id
            and current.woo_variation_id == job.woo_variation_id
        )
        if not same_target:
            if current.status == ProductSyncJob.Status.PROCESSING:
                current.status = ProductSyncJob.Status.PENDING
                current.available_at = timezone.now()
                current.save(update_fields=["status", "available_at", "updated_at"])
            return False
        if current.status not in (
            ProductSyncJob.Status.PROCESSING, ProductSyncJob.Status.PENDING
        ):
            return False

        link = WooLink.objects.select_for_update().filter(product_id=current.product_id).first()
        if link is None or (
            link.woo_product_id != current.woo_product_id
            or link.woo_variation_id != current.woo_variation_id
        ):
            current.status = ProductSyncJob.Status.REVIEW
            current.last_error = "The WooCommerce mapping changed while this stock update was in flight."
            current.save(update_fields=["status", "last_error", "updated_at"])
            if link:
                link.sync_status = "review"
                link.sync_error = current.last_error
                link.save(update_fields=["sync_status", "sync_error"])
            return False

        if error_text:
            current.attempts = max(current.attempts, job.attempts)
            _fail_stock_job(current, error_text, retryable=True, client=client)
            return False
        _finish_stock_job(current, response, client)
        return True


def _send_stock_group(client, job_ids, batch_size):
    with transaction.atomic():
        jobs = list(
            ProductSyncJob.objects.select_for_update()
            .filter(
                pk__in=job_ids,
                direction="pos",
                event_type="stock",
                status=ProductSyncJob.Status.PENDING,
                available_at__lte=timezone.now(),
            )
            .order_by("created_at", "id")
        )
        if not jobs:
            return {"processed": 0, "failed": 0}
        send_jobs = []
        for job in jobs:
            link = WooLink.objects.select_for_update().filter(product_id=job.product_id).first()
            if (
                link is None
                or not link.sell_online
                or link.woo_product_id != job.woo_product_id
                or link.woo_variation_id != job.woo_variation_id
            ):
                job.status = ProductSyncJob.Status.REVIEW
                job.last_error = "The WooCommerce mapping changed or is not enabled; review this queued stock job."
                job.save(update_fields=["status", "last_error", "updated_at"])
                if link:
                    link.sync_status = "review"
                    link.sync_error = job.last_error
                    link.save(update_fields=["sync_status", "sync_error"])
                continue
            unchanged = bool(
                link
                and (
                    (
                        job.stock_quantity is not None
                        and link.last_pushed_qty == int(job.stock_quantity)
                    )
                    or (
                        job.stock_quantity is None
                        and link.stock_sync_origin == "pos"
                        and link.last_pushed_at is not None
                        and link.woo_stock_quantity is None
                    )
                )
            )
            if unchanged:
                job.status = ProductSyncJob.Status.DONE
                job.last_error = ""
                job.save(update_fields=["status", "last_error", "updated_at"])
                link.sync_status = "synced"
                link.sync_error = ""
                link.save(update_fields=["sync_status", "sync_error"])
                continue
            job.status = ProductSyncJob.Status.PROCESSING
            job.attempts += 1
            job.save(update_fields=["status", "attempts", "updated_at"])
            send_jobs.append(job)

        if not send_jobs:
            return {"processed": len(jobs), "failed": 0}

        jobs = send_jobs
    payloads = [_stock_job_payload(job) for job in jobs]
    request_error = None
    variable = bool(jobs[0].woo_variation_id)
    endpoint = (
        f"products/{jobs[0].woo_product_id}/variations"
        if variable else "products"
    )
    if batch_size == 1:
        job, item = jobs[0], payloads[0]
        path = (
            f"products/{job.woo_product_id}/variations/{job.woo_variation_id}"
            if job.woo_variation_id else f"products/{job.woo_product_id}"
        )
        try:
            response = _put_with_context(
                client,
                path,
                {key: value for key, value in item.items() if key != "id"},
            )
            results = [response] if isinstance(response, dict) else []
            duration = getattr(client, "last_duration", 0)
            response_error = not results or _stock_result_error(job, results[0]) is not None
        except WooError as exc:
            results, duration, request_error = [], getattr(client, "last_duration", 0), exc
            response_error = True
    else:
        try:
            response = _post_with_context(client, f"{endpoint}/batch", {"update": payloads})
            results = response.get("update") if isinstance(response, dict) else None
            results = results if isinstance(results, list) else []
            duration = getattr(client, "last_duration", 0)
            response_error = False
            by_id = {
                row.get("id"): row for row in results
                if isinstance(row, dict) and isinstance(row.get("id"), int)
            }
            response_error = any(
                _stock_result_error(job, by_id.get(item["id"])) is not None
                for job, item in zip(jobs, payloads)
            )
        except WooError as exc:
            results, duration, request_error = [], getattr(client, "last_duration", 0), exc
            response_error = True

    _adapt_stock_batch(error=response_error, duration=duration)
    by_id = {
        row.get("id"): row for row in results
        if isinstance(row, dict) and isinstance(row.get("id"), int)
    }
    failed = 0
    for job, item in zip(jobs, payloads):
        result = by_id.get(item["id"])
        message = str(request_error) if request_error is not None else _stock_result_error(job, result)
        if message:
            failed += 1
        _record_stock_job_result(job, result, client, error_text=message)

    if not failed and not ProductSyncJob.objects.filter(
        direction="pos",
        event_type="stock",
        status__in=(ProductSyncJob.Status.PENDING, ProductSyncJob.Status.FAILED),
        last_error__gt="",
    ).exists():
        SyncState.objects.filter(pk=1).update(stock_last_error="")
    return {"processed": len(jobs), "failed": failed}


def process_stock_jobs(client, limit=None, job_ids=None):
    stale = ProductSyncJob.objects.filter(
        direction="pos",
        event_type="stock",
        status=ProductSyncJob.Status.PROCESSING,
        updated_at__lt=timezone.now() - timedelta(minutes=10),
    )
    if job_ids is not None:
        stale = stale.filter(pk__in=job_ids)
    stale.update(status=ProductSyncJob.Status.PENDING, available_at=timezone.now())

    state = SyncState.objects.filter(pk=1).first()
    if (
        state is None
        or not state.is_enabled
        or state.is_paused
        or (state.circuit_open_until and state.circuit_open_until > timezone.now())
    ):
        return {"processed": 0, "failed": 0}

    pending = ProductSyncJob.objects.filter(
        direction="pos",
        event_type="stock",
        status=ProductSyncJob.Status.PENDING,
        available_at__lte=timezone.now(),
    )
    if job_ids is not None:
        pending = pending.filter(pk__in=job_ids)
    pending = pending.select_related("product").order_by("created_at", "id")
    queue_size = pending.count()
    if not queue_size:
        return {"processed": 0, "failed": 0}

    if state.dry_run:
        for job in pending:
            previous = ProductSyncAttempt.objects.filter(
                job=job, dry_run=True, requested_stock_quantity=job.stock_quantity
            ).exists()
            if previous:
                continue
            endpoint = (
                f"POST /products/{job.woo_product_id}/variations/batch"
                if job.woo_variation_id else "POST /products/batch"
            )
            ProductSyncAttempt.objects.create(
                job=job,
                attempt_number=job.attempts,
                succeeded=False,
                dry_run=True,
                product_name=job.product.name if job.product_id else "",
                sku=job.product.code if job.product_id else "",
                woo_product_id=job.woo_product_id,
                woo_variation_id=job.woo_variation_id,
                endpoint=endpoint,
                requested_stock_quantity=job.stock_quantity,
                error="Dry run: no website request was made.",
            )
            log.info(
                "WooCommerce dry run: POS item %s -> product %s variation %s quantity %s",
                job.product_id, job.woo_product_id, job.woo_variation_id,
                job.stock_quantity if job.stock_quantity is not None else "stock management disabled",
            )
        return {"processed": 0, "failed": 0}

    if queue_size > 100 and state.quiet_hours_after:
        now = timezone.localtime()
        if now.time() < state.quiet_hours_after:
            return {"processed": 0, "failed": 0}

    batch_size = min(10, max(1, state.stock_batch_size or 10))
    job_batch = list(pending.values_list("pk", "woo_product_id", "woo_variation_id")[:batch_size])
    groups = {}
    for job_id, woo_product_id, woo_variation_id in job_batch:
        key = ("variation", woo_product_id) if woo_variation_id else ("simple", None)
        groups.setdefault(key, []).append(job_id)

    totals = {"processed": 0, "failed": 0}
    for job_ids_in_group in groups.values():
        result = _send_stock_group(client, job_ids_in_group, batch_size)
        totals["processed"] += result["processed"]
        totals["failed"] += result["failed"]
    return totals


def _csv_value(row, *names):
    normalized = {
        re.sub(r"[^a-z0-9]+", "_", str(key or "").strip().casefold()).strip("_"): value
        for key, value in row.items()
    }
    for name in names:
        key = re.sub(r"[^a-z0-9]+", "_", name.casefold()).strip("_")
        if normalized.get(key) not in (None, ""):
            return str(normalized[key]).strip()
    return ""


def _csv_id(value):
    if value.isdigit():
        return int(value)
    match = re.search(r"(?:#|\()\s*(\d+)\s*\)?$", value)
    return int(match.group(1)) if match else None


def map_products_from_csv(upload):
    """Map POS SKUs from a WooCommerce CSV export without making API calls."""
    try:
        text = upload.read().decode("utf-8-sig")
    except (AttributeError, UnicodeDecodeError):
        raise WooError("The WooCommerce CSV must be a UTF-8 encoded file.") from None
    reader = csv.DictReader(io.StringIO(text))
    headers = {
        re.sub(r"[^a-z0-9]+", "_", name.strip().casefold()).strip("_")
        for name in (reader.fieldnames or []) if name
    }
    if not {"id", "sku", "type"}.issubset(headers):
        raise WooError("The CSV must include ID, SKU, and Type columns.")

    rows = []
    for row in reader:
        woo_id = _csv_id(_csv_value(row, "id", "product id"))
        if woo_id is None:
            continue
        rows.append({
            "id": woo_id,
            "sku": _csv_value(row, "sku").casefold(),
            "type": _csv_value(row, "type").casefold(),
            "parent": _csv_value(row, "parent", "parent id", "parent sku"),
        })

    by_id = {row["id"]: row for row in rows}
    by_sku = {}
    for row in rows:
        if row["sku"]:
            by_sku.setdefault(row["sku"], []).append(row)
    local_by_sku = {}
    for product in Product.objects.exclude(code__isnull=True).exclude(code=""):
        local_by_sku.setdefault(product.code.casefold(), []).append(product)

    result = {"matched": 0, "no_sku": 0, "unmatched": 0, "ambiguous": 0, "variable": 0}
    for sku, products in local_by_sku.items():
        if len(products) != 1:
            result["ambiguous"] += len(products)
            continue
        candidates = by_sku.get(sku, [])
        if len(candidates) != 1:
            result["unmatched"] += 1
            continue
        row = candidates[0]
        if row["type"] == "simple":
            parent_id, variation_id, woo_type = row["id"], None, "simple"
        elif row["type"] == "variation":
            parent_id = _csv_id(row["parent"])
            if parent_id is None and row["parent"]:
                parents = by_sku.get(row["parent"].casefold(), [])
                if len(parents) == 1:
                    parent_id = parents[0]["id"]
            if parent_id is None or by_id.get(parent_id, {}).get("type") != "variable":
                result["unmatched"] += 1
                continue
            variation_id, woo_type = row["id"], "variable"
        elif row["type"] == "variable":
            result["variable"] += 1
            continue
        else:
            result["unmatched"] += 1
            continue

        product = products[0]
        with transaction.atomic():
            if variation_id:
                WooLink.objects.filter(woo_variation_id=variation_id).exclude(product=product).update(
                    woo_product_id=None, woo_variation_id=None, last_pushed_qty=None, last_pushed_at=None
                )
            else:
                WooLink.objects.filter(
                    woo_product_id=parent_id, woo_variation_id__isnull=True
                ).exclude(product=product).update(
                    woo_product_id=None, last_pushed_qty=None, last_pushed_at=None
                )
            link, _ = WooLink.objects.get_or_create(product=product)
            if (link.woo_product_id, link.woo_variation_id) != (parent_id, variation_id):
                link.last_pushed_qty = None
                link.last_pushed_at = None
            link.woo_product_id = parent_id
            link.woo_variation_id = variation_id
            link.woo_type = woo_type
            link.needs_review = False
            link.sync_status = "pending"
            link.sync_error = ""
            link.save()
        result["matched"] += 1

    result["no_sku"] = Product.objects.filter(code__isnull=True).count() + Product.objects.filter(code="").count()
    return result


def import_products(client, state=None, *, incremental=False):
    """Download WooCommerce categories, tags, and products into the POS catalog."""
    categories = sync_categories(client)
    tags_by_id, _ = sync_tags(client)
    params = {"per_page": 100, "status": "any", "orderby": "id", "order": "asc"}
    if incremental and state and state.products_cursor:
        params["orderby"] = "modified"
        params["modified_after"] = (state.products_cursor - timedelta(minutes=5)).astimezone(
            dt_timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%S")
    products = client.get_all("products", params)
    newest = state.products_cursor if state else None
    counts = {
        "seen": 0, "created": 0, "updated": 0, "skipped": 0,
        "archived": 0, "review": 0, "failed": 0, "errors": [],
    }
    for row in products:
        if not isinstance(row, dict) or not _valid_woo_id(row.get("id")):
            counts["skipped"] += 1
            continue
        counts["seen"] += 1
        woo_id = row["id"]
        try:
            result = sync_product_from_woo(
                row, categories, tags_by_id, client=client, use_cached_categories=True
            )
        except Exception as exc:
            counts["failed"] += 1
            log.exception("Could not import WooCommerce product %s", woo_id)
            counts["errors"].append(f"Product #{woo_id} could not be imported: {exc}")
            continue
        modified = _date(row.get("date_modified_gmt"))
        if modified and (newest is None or modified > newest):
            newest = modified
        if result in ("created", "updated"):
            counts[result] += 1
        elif result in ("archived", "review"):
            counts[result] += 1
            counts["skipped"] += 1
        else:
            counts["skipped"] += 1
    if state and newest and not counts["failed"]:
        SyncState.objects.filter(pk=state.pk).update(products_cursor=newest)
        state.products_cursor = newest
    return counts


def sync_product_catalog(client, state=None):
    return import_products(client, state)