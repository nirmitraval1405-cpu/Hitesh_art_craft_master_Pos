import logging
import math
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from inventory.models import Product, StockMovement
from inventory.stock import with_stock
from people.models import Contact

from .client import WooClient, WooError
from .models import (
    HOLDING, SyncRun, SyncState, WebOrder, WebOrderItem, WooLink,
    WooProductVariation,
)
from .products import import_products, sync_categories, sync_customers

log = logging.getLogger("woosync")

IGNORED = {"checkout-draft", "auto-draft"}
MASS_ZERO_LIMIT = 10                # a scheduled run will not send more than this many "set to zero" updates
STALE_LOCK = timedelta(minutes=10)  # a run that died leaves its lock behind; it is ignored after this long
OVERLAP = timedelta(minutes=5)      # orders are re-read from a little before the bookmark, so none is missed
ORDER_POLL_INTERVAL = timedelta(minutes=10)
ORDER_PAGE_SIZE = 20
ERROR_CAP = 15


class SyncBusy(Exception):
    pass


class SyncOff(Exception):
    pass


class InvalidOrderPayload(Exception):
    pass


# ---------- Small helpers ----------
def _dt(text):
    if not text:
        return None
    try:
        value = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt_timezone.utc)


def _money(value):
    try:
        d = Decimal(str(value or "0"))
    except InvalidOperation:
        return Decimal("0.00")
    if not d.is_finite() or abs(d) >= Decimal("1000000000000"):
        return Decimal("0.00")
    return d.quantize(Decimal("0.01"))


def _qty(value):
    try:
        d = Decimal(str(value or "0"))
    except InvalidOperation:
        return Decimal("0.000")
    if not d.is_finite() or d < 0 or d >= Decimal("1000000000"):
        return Decimal("0.000")
    return d.quantize(Decimal("0.001"))


def _address(a):
    lines = [
        " ".join(x for x in (a.get("first_name"), a.get("last_name")) if x),
        a.get("company"), a.get("address_1"), a.get("address_2"),
        " ".join(x for x in (a.get("city"), a.get("state"), a.get("postcode")) if x),
        a.get("country"),
    ]
    return "\n".join(str(x).strip() for x in lines if x and str(x).strip())[:500]


def _financial_snapshot(payload):
    """Keep the WooCommerce accounting values needed for a later exact sale conversion."""
    snapshot = {
        key: payload.get(key)
        for key in (
            "currency", "prices_include_tax", "discount_total", "discount_tax",
            "shipping_total", "shipping_tax", "cart_tax", "total_tax", "total",
        )
    }
    row_fields = {
        "line_items": (
            "id", "product_id", "variation_id", "name", "sku", "quantity", "price",
            "subtotal", "subtotal_tax", "total", "total_tax", "taxes",
        ),
        "tax_lines": ("id", "rate_code", "rate_id", "label", "compound", "tax_total", "shipping_tax_total"),
        "shipping_lines": ("id", "method_title", "method_id", "instance_id", "total", "total_tax", "taxes"),
        "coupon_lines": ("id", "code", "discount", "discount_tax"),
        "refunds": ("id", "reason", "total", "date_created"),
    }
    for key, fields in row_fields.items():
        rows = payload.get(key) or []
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise InvalidOrderPayload(f"{key} must be a list of objects")
        snapshot[key] = [
            {field: row[field] for field in fields if field in row}
            for row in rows
        ]
    return snapshot


def _match(woo_ids, sku):
    """Finds the POS product for a website product: by its linked website id first, then by SKU = POS code."""
    for wid in woo_ids:
        if wid:
            link = WooLink.objects.select_related("product").filter(woo_variation_id=wid).first()
            if link:
                return link.product
            link = WooLink.objects.select_related("product").filter(
                woo_product_id=wid,
                woo_variation_id__isnull=True,
            ).first()
            if link:
                return link.product
    sku = (sku or "").strip()
    if sku:
        return Product.objects.filter(code__iexact=sku).first()
    return None


# ---------- Orders: website -> POS ----------
def reconcile_stock(order):
    """Makes the stock ledger agree with the order's status and items. Safe to run again and again."""
    holds = order.status in HOLDING
    moves = []
    for item in order.items.select_related("product"):
        if item.product_id is None:
            woo_ids = [item.woo_variation_id] if item.woo_variation_id else [item.woo_product_id]
            product = _match(woo_ids, item.sku)
            if product is not None:
                item.product = product
                item.save(update_fields=["product"])

        want = item.quantity if holds else Decimal("0.000")
        delta = want - item.applied_qty                  # positive: take more out of stock
        if delta == 0 or item.product_id is None:
            continue                                      # an unmatched line stays flagged until its SKU is fixed

        if item.product.track_stock:
            moves.append(StockMovement(
                product_id=item.product_id, quantity=-delta,
                movement_type=StockMovement.Type.WEB_ORDER if delta > 0 else StockMovement.Type.WEB_ORDER_RETURN,
                source=StockMovement.Source.WOOCOMMERCE,
                reference=f"WC-{order.number}"[:50], note=f"Website order #{order.number} ({order.status})"[:255],
            ))
        item.applied_qty = want
        item.save(update_fields=["applied_qty"])

    if moves:
        StockMovement.objects.bulk_create(moves)
    return len(moves)


def apply_order(payload):
    """Copies one website order into the POS and keeps stock in step with its status. Returns "new", "updated" or None."""
    if not isinstance(payload, dict):
        return None
    woo_id = payload.get("id")
    if not isinstance(woo_id, int) or isinstance(woo_id, bool):
        return None
    status = str(payload.get("status") or "")
    if status in IGNORED:
        return None

    line_items = payload.get("line_items") or []
    if not isinstance(line_items, list) or any(not isinstance(line, dict) for line in line_items):
        raise InvalidOrderPayload("line_items must be a list of objects")
    financial_data = _financial_snapshot(payload)
    billing = payload.get("billing") or {}
    shipping = payload.get("shipping") or {}
    if not isinstance(billing, dict) or not isinstance(shipping, dict):
        raise InvalidOrderPayload("billing and shipping must be objects")

    created = _dt(payload.get("date_created_gmt"))
    since = SyncState.load().orders_since

    with transaction.atomic():
        order = WebOrder.objects.select_for_update().filter(woo_id=woo_id).first()
        result = "updated"
        if order is None:
            if since and created and created < since:
                return None                                # placed before the sync was switched on
            order = WebOrder(woo_id=woo_id)
            result = "new"

        name = " ".join(x for x in (billing.get("first_name"), billing.get("last_name")) if x).strip()
        order.number = str(payload.get("number") or woo_id)[:40]
        order.status = status[:30]
        order.woo_created = created
        order.woo_modified = _dt(payload.get("date_modified_gmt"))
        customer_id = payload.get("customer_id")
        order.customer_woo_id = (
            customer_id if isinstance(customer_id, int) and not isinstance(customer_id, bool) and customer_id > 0
            else None
        )
        customer = Contact.objects.filter(woo_customer_id=order.customer_woo_id).first() if order.customer_woo_id else None
        email = str(billing.get("email") or "").strip()
        if customer is None and email:
            customer = Contact.objects.filter(email__iexact=email, is_system=False).first()
        order.customer = customer
        order.customer_name = (name or str(billing.get("company") or ""))[:120]
        order.email = str(billing.get("email") or "")[:254]
        order.phone = str(billing.get("phone") or "")[:30]
        order.billing_address = _address(billing)
        order.shipping_address = _address(shipping)
        order.payment_method = str(payload.get("payment_method_title") or payload.get("payment_method") or "")[:80]
        order.payment_method_code = str(payload.get("payment_method") or "")[:80]
        order.transaction_id = str(payload.get("transaction_id") or "")[:100]
        order.is_paid = bool(payload.get("date_paid_gmt"))
        order.payment_status = (
            "refunded" if status == "refunded" else
            "paid" if order.is_paid or status in ("processing", "completed") else
            "failed" if status in ("failed", "cancelled") else "pending"
        )
        order.subtotal = sum((_money(line.get("subtotal")) for line in line_items), Decimal("0.00"))
        order.discount_total = _money(payload.get("discount_total"))
        order.shipping_total = _money(payload.get("shipping_total"))
        order.tax_total = _money(payload.get("total_tax"))
        order.total = _money(payload.get("total"))
        order.currency = str(payload.get("currency") or "")[:8]
        order.financial_data = financial_data
        order.woo_payload = payload
        order.customer_note = str(payload.get("customer_note") or "")[:500]
        order.save()

        existing = {i.woo_line_id: i for i in order.items.select_for_update()}
        seen = set()
        for line in line_items:
            lid = line.get("id")
            if not isinstance(lid, int) or isinstance(lid, bool):
                continue
            seen.add(lid)
            item = existing.get(lid) or WebOrderItem(order=order, woo_line_id=lid)
            product_id = line.get("product_id")
            variation_id = line.get("variation_id")
            item.woo_product_id = (
                product_id if isinstance(product_id, int) and not isinstance(product_id, bool) and product_id > 0
                else None
            )
            item.woo_variation_id = (
                variation_id if isinstance(variation_id, int) and not isinstance(variation_id, bool) and variation_id > 0
                else None
            )
            item.name = str(line.get("name") or "")[:200]
            item.sku = str(line.get("sku") or "")[:100]
            item.quantity = _qty(line.get("quantity"))
            item.unit_price = _money(
                line.get("price") if line.get("price") is not None
                else (_money(line.get("subtotal")) / item.quantity if item.quantity else 0)
            )
            item.subtotal = _money(line.get("subtotal"))
            item.line_total = _money(line.get("total"))
            item.tax_total = _money(line.get("total_tax"))
            item.woo_payload = line
            item.save()
            existing[lid] = item

        for lid, item in existing.items():                 # a line removed on the website
            if lid not in seen and item.quantity != 0:
                item.quantity = Decimal("0.000")
                item.save(update_fields=["quantity"])

        reconcile_stock(order)
    return result


def import_orders(client, state, stats):
    cursor = state.orders_cursor or state.orders_since
    params = {
        "orderby": "modified", "order": "asc", "per_page": ORDER_PAGE_SIZE,
        "page": state.orders_page, "dates_are_gmt": "true",
    }
    if cursor:
        params["modified_after"] = (cursor - OVERLAP).astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

    newest, failed = None, False
    payloads, _ = client.get_page("orders", params)
    if not isinstance(payloads, list):
        raise WooError("The website answered with unexpected order data.")
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        stats["orders_seen"] += 1
        try:
            result = apply_order(payload)
        except InvalidOrderPayload as exc:
            log.warning("Could not import website order %s: %s", payload.get("id"), exc)
            failed = True
            stats["orders_failed"] += 1
            if len(stats["errors"]) < ERROR_CAP:
                stats["errors"].append(f"Order #{payload.get('number', payload.get('id'))} could not be imported.")
            continue
        except Exception:
            log.exception("Could not import website order %s", payload.get("id"))
            failed = True
            stats["orders_failed"] += 1
            if len(stats["errors"]) < ERROR_CAP:
                stats["errors"].append(f"Order #{payload.get('number', payload.get('id'))} could not be imported.")
            continue
        if result == "new":
            stats["orders_new"] += 1
        elif result == "updated":
            stats["orders_updated"] += 1
        else:
            stats["orders_skipped"] += 1
        modified = _dt(payload.get("date_modified_gmt"))
        if modified and (newest is None or modified > newest):
            newest = modified

    if not failed:
        updates = {
            "orders_page": state.orders_page + 1 if len(payloads) >= ORDER_PAGE_SIZE else 1,
        }
        if len(payloads) < ORDER_PAGE_SIZE and newest:
            updates["orders_cursor"] = newest
        SyncState.objects.filter(pk=1).update(**updates)


def poll_orders_if_due(client, stats=None):
    state = SyncState.load()
    now = timezone.now()
    if (
        not state.is_enabled
        or state.is_paused
        or (state.circuit_open_until and state.circuit_open_until > now)
        or (
            state.orders_last_polled_at
            and now - state.orders_last_polled_at < ORDER_POLL_INTERVAL
        )
    ):
        return stats or {
            "orders_seen": 0, "orders_new": 0, "orders_updated": 0,
            "orders_failed": 0, "orders_skipped": 0, "errors": [],
        }

    SyncState.objects.filter(pk=1).update(orders_last_polled_at=now)
    result = stats or {
        "orders_seen": 0, "orders_new": 0, "orders_updated": 0,
        "orders_failed": 0, "orders_skipped": 0, "errors": [],
    }
    import_orders(client, state, result)
    return result


# ---------- Stock: POS -> website ----------
def planned_pushes(holdback=0, product_ids=None):
    """[(link, product, target)] for every online product whose website stock differs from what we last sent."""
    qs = with_stock(
        Product.objects.select_related("woo_link").filter(
            woo_link__sell_online=True, woo_link__woo_product_id__isnull=False, track_stock=True,
        )
    ).order_by("pk")
    if product_ids is not None:
        qs = qs.filter(pk__in=product_ids)
    plan = []
    for p in qs:
        link = p.woo_link
        if link.woo_type == "simple":
            if link.woo_variation_id is not None:
                continue
        elif link.woo_type == "variable" and link.woo_variation_id is not None:
            pass
        
        else:
            continue
        target = 0 if not p.is_active else max(0, math.floor(p.stock) - holdback)
        if link.last_pushed_qty != target:
            plan.append((link, p, target))
    return plan


# ---------- Matching ----------
def match_products(client):
    raise WooError("Product matching uses the WooCommerce CSV export. No catalog API request was made.")


# ---------- One full sync ----------
def _summary(stats):
    parts = [
        f"{stats['records_seen']} records seen: {stats['records_created']} created, "
        f"{stats['records_updated']} updated, {stats['records_skipped']} skipped, "
        f"{stats['records_failed']} failed."
    ]
    if stats.get("sync_type") == SyncRun.SyncType.ALL:
        parts.append(
            f"{stats['orders_new']} new orders, {stats['orders_updated']} updated."
        )
    if stats["orders_failed"]:
        parts.append(f"{stats['orders_failed']} orders failed to import.")
    if stats.get("products_created") or stats.get("products_updated"):
        parts.append(
            f"{stats['products_created']} products imported, {stats['products_updated']} products updated."
        )
    if stats.get("products_review"):
        parts.append(f"{stats['products_review']} products need review.")
    parts += stats["warnings"]
    parts += stats["errors"][:ERROR_CAP]
    return " ".join(parts)


def run_sync(trigger="scheduled", client=None, allow_mass_zero=False, sync_type="all"):
    """Run one sync scope. Full sync sends stock only after the explicit sync switch is enabled."""
    valid_types = set(SyncRun.SyncType.values)
    if sync_type not in valid_types:
        raise ValueError("Unknown WooCommerce sync type.")
    now = timezone.now()
    with transaction.atomic():
        state = SyncState.objects.select_for_update().get_or_create(pk=1)[0]
        if sync_type == SyncRun.SyncType.ALL and not state.is_enabled:
            raise SyncOff("Website sync is switched off.")
        if state.running_since and now - state.running_since < STALE_LOCK:
            raise SyncBusy("A sync is already running.")
        state.running_since = now
        state.save(update_fields=["running_since"])

    run = SyncRun.objects.create(trigger=trigger[:10], sync_type=sync_type)
    stats = {
        "orders_seen": 0, "orders_new": 0, "orders_updated": 0, "orders_failed": 0,
        "orders_skipped": 0, "records_seen": 0, "records_created": 0,
        "records_updated": 0, "records_skipped": 0, "records_failed": 0,
        "pushed": 0, "errors": [], "warnings": [], "products_created": 0,
        "products_updated": 0, "products_archived": 0, "products_review": 0,
        "product_jobs_failed": 0, "product_jobs_retrying": 0,
        "product_jobs_terminal": 0, "sync_type": sync_type,
    }
    try:
        client = client or WooClient()
        current_state = SyncState.load()

        def add_records(result):
            stats["records_seen"] += result.get("seen", result.get("orders_seen", 0))
            stats["records_created"] += result.get("created", result.get("orders_new", 0))
            stats["records_updated"] += result.get("updated", result.get("orders_updated", 0))
            stats["records_skipped"] += result.get("skipped", 0)
            stats["records_failed"] += result.get("failed", result.get("orders_failed", 0))

        if sync_type in (SyncRun.SyncType.ALL, SyncRun.SyncType.ORDERS):
            poll_orders_if_due(client, stats)
            add_records({
                "orders_seen": stats["orders_seen"], "orders_new": stats["orders_new"],
                "orders_updated": stats["orders_updated"], "orders_failed": stats["orders_failed"],
                "skipped": stats["orders_skipped"],
            })
        if sync_type == SyncRun.SyncType.CUSTOMERS and not stats["errors"]:
            customer_stats = sync_customers(client, current_state)
            add_records(customer_stats)
            stats["errors"].extend(customer_stats["errors"][:ERROR_CAP])
        if sync_type == SyncRun.SyncType.CATEGORIES and not stats["errors"]:
            category_stats = {"seen": 0, "created": 0, "updated": 0, "skipped": 0, "failed": 0}
            sync_categories(client, category_stats)
            add_records(category_stats)
            if category_stats["failed"]:
                stats["errors"].append(
                    f"{category_stats['failed']} categories could not be imported. Details are in the server log."
                )
        if sync_type == SyncRun.SyncType.PRODUCTS and not stats["errors"]:
            product_stats = import_products(client, current_state)
            add_records(product_stats)
            stats["products_created"] = product_stats["created"]
            stats["products_updated"] = product_stats["updated"]
            stats["products_archived"] = product_stats["archived"]
            stats["products_review"] = product_stats["review"]
            stats["errors"].extend(product_stats["errors"][:ERROR_CAP])
    except WooError as exc:
        stats["errors"].append(str(exc))
    except Exception:
        log.exception("Website sync failed")
        stats["errors"].append("Something unexpected went wrong. The details are in the server log.")

    ok = not stats["errors"]
    summary = _summary(stats)
    finished = timezone.now()

    run.finished_at = finished
    run.ok = ok
    run.orders_seen, run.orders_new = stats["orders_seen"], stats["orders_new"]
    run.orders_failed = stats["orders_failed"]
    run.orders_updated, run.stock_pushed = stats["orders_updated"], stats["pushed"]
    run.records_seen = stats["records_seen"]
    run.records_created = stats["records_created"]
    run.records_updated = stats["records_updated"]
    run.records_skipped = stats["records_skipped"]
    run.records_failed = stats["records_failed"]
    run.summary = summary
    run.save()

    updates = {"running_since": None, "last_run_at": finished, "last_ok": ok, "last_message": summary[:300]}
    if ok:
        updates["last_ok_at"] = finished
    SyncState.objects.filter(pk=1).update(**updates)
    return run