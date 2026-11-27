import logging
import threading
from datetime import timedelta
import uuid

from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone

from inventory.models import Product
from inventory.stock import with_stock

from .models import ProductSyncJob, SyncState, WooLink

log = logging.getLogger("woosync")

_worker_state_lock = threading.Lock()
_worker_running = False
_worker_requested = False
_worker_directions = set()


def enable_mapped_stock_sync(product_id):
    """Enable outbound stock sync on a mapped WooLink when stock is updated in POS."""
    if not product_id:
        return 0
    return WooLink.objects.filter(
        product_id=product_id,
        sell_online=False,
        woo_product_id__isnull=False,
    ).filter(
        Q(woo_type="simple", woo_variation_id__isnull=True)
        | Q(woo_type="variable", woo_variation_id__isnull=False)
    ).update(sell_online=True)


def schedule_stock_sync(product_ids):
    product_ids = {int(product_id) for product_id in product_ids if product_id}
    if not product_ids:
        return
    if enqueue_stock_sync_for_products(product_ids, dispatch=False):
        transaction.on_commit(dispatch_stock_sync, robust=True)


def dispatch_stock_sync_for_products(product_ids):
    product_ids = {int(product_id) for product_id in product_ids if product_id}
    if not product_ids:
        return
    if enqueue_stock_sync_for_products(product_ids, dispatch=False):
        dispatch_product_sync()


def enqueue_stock_sync_for_products(product_ids, dispatch=True):
    product_ids = {int(product_id) for product_id in product_ids if product_id}
    if not product_ids:
        return 0

    queued_count = 0
    with transaction.atomic():
        mapped_links = list(WooLink.objects.filter(
            product_id__in=product_ids,
            sell_online=True,
            woo_product_id__isnull=False,
        ).filter(
            Q(woo_type="simple", woo_variation_id__isnull=True)
            | Q(woo_type="variable", woo_variation_id__isnull=False)
        ).select_related("product"))
        stock_by_product = dict(
            with_stock(Product.objects.filter(pk__in=[link.product_id for link in mapped_links]))
            .values_list("pk", "stock")
        )
        state = SyncState.objects.filter(pk=1).first()
        holdback = state.holdback_units if state else 0
        for link in mapped_links:
            product = link.product
            quantity = None
            if product.track_stock:
                quantity = (
                    0 if not product.is_active
                    else max(0, int(stock_by_product.get(product.pk, 0)) - holdback)
                )
            key = f"pos-stock:{product.pk}"
            job, _ = ProductSyncJob.objects.get_or_create(
                idempotency_key=key,
                defaults={
                    "product_id": product.pk,
                    "woo_product_id": link.woo_product_id,
                    "woo_variation_id": link.woo_variation_id,
                    "stock_quantity": quantity,
                    "direction": "pos",
                    "event_type": "stock",
                    "payload": {"fields": ["stock"], "manage_stock": quantity is not None},
                },
            )
            job = ProductSyncJob.objects.select_for_update().get(pk=job.pk)
            job.product_id = product.pk
            job.woo_product_id = link.woo_product_id
            job.woo_variation_id = link.woo_variation_id
            job.stock_quantity = quantity
            job.direction = "pos"
            job.event_type = "stock"
            job.payload = {"fields": ["stock"], "manage_stock": quantity is not None}
            job.status = ProductSyncJob.Status.PENDING
            job.attempts = 0
            job.available_at = timezone.now()
            job.last_error = ""
            job.save(update_fields=[
                "product", "woo_product_id", "direction", "event_type", "payload",
                "woo_variation_id", "stock_quantity", "status", "attempts",
                "available_at", "last_error", "updated_at",
            ])
            WooLink.objects.filter(product_id=product.pk).update(
                sync_status="pending",
                sync_error="",
            )
            queued_count += 1

        if queued_count and dispatch:
            transaction.on_commit(dispatch_stock_sync, robust=True)
    return queued_count


def dispatch_stock_sync():
    dispatch_product_sync()


def dispatch_product_sync(direction="pos"):
    if not SyncState.objects.filter(pk=1, is_enabled=True).exists():
        return

    global _worker_running, _worker_requested
    with _worker_state_lock:
        if direction is None:
            _worker_directions.update(("pos", "woocommerce"))
        else:
            _worker_directions.add(direction)
        _worker_requested = True
        if _worker_running:
            return
        _worker_running = True

    worker = threading.Thread(
        target=_run_product_sync_worker,
        name="woosync-product-sync",
        daemon=True,
    )
    try:
        worker.start()
    except Exception:
        with _worker_state_lock:
            _worker_running = False
            _worker_requested = False
        log.exception("Could not start the WooCommerce stock sync worker.")


def _run_product_sync_worker():
    global _worker_running, _worker_requested
    try:
        while True:
            with _worker_state_lock:
                directions = set(_worker_directions)
                _worker_directions.clear()
                _worker_requested = False

            close_old_connections()
            try:
                from .client import WooClient

                client = WooClient()
                run_worker_loop(client, directions or {"pos"})
            except Exception:
                log.exception("Automatic WooCommerce stock synchronization failed.")
            finally:
                close_old_connections()

            with _worker_state_lock:
                if _worker_requested:
                    continue
                _worker_running = False
                return
    except Exception:
        log.exception("The WooCommerce stock sync worker stopped unexpectedly.")
        with _worker_state_lock:
            _worker_running = False


def _acquire_worker_lease():
    state, _ = SyncState.objects.get_or_create(pk=1)
    now = timezone.now()
    token = uuid.uuid4()
    acquired = SyncState.objects.filter(
        pk=state.pk,
        is_enabled=True,
        is_paused=False,
    ).filter(
        Q(circuit_open_until__isnull=True) | Q(circuit_open_until__lte=now),
    ).filter(
        Q(stock_worker_lock_until__isnull=True) | Q(stock_worker_lock_until__lte=now),
    ).update(
        stock_worker_lock_until=now + timedelta(minutes=5),
        stock_worker_token=token,
    )
    return token if acquired else None


def _renew_worker_lease(token):
    return SyncState.objects.filter(pk=1, stock_worker_token=token).update(
        stock_worker_lock_until=timezone.now() + timedelta(minutes=5)
    ) == 1


def _release_worker_lease(token):
    SyncState.objects.filter(pk=1, stock_worker_token=token).update(
        stock_worker_lock_until=None,
        stock_worker_token=None,
    )


def run_worker_loop(client, directions=None, job_ids=None):
    from .products import process_product_jobs, process_stock_jobs
    from .sync import poll_orders_if_due

    directions = set(directions or {"pos", "woocommerce"})
    lease = _acquire_worker_lease()
    if lease is None:
        return {"processed": 0, "failed": 0}
    totals = {"processed": 0, "failed": 0}
    try:
        state = SyncState.objects.filter(pk=1).first()
        should_poll_orders = bool(
            "pos" in directions and job_ids is None and state and not state.dry_run
        )
        orders_checked = not should_poll_orders
        while True:
            processed = 0
            if "pos" in directions:
                counts = process_stock_jobs(client, job_ids=job_ids)
                totals["processed"] += counts["processed"]
                totals["failed"] += counts["failed"]
                processed += counts["processed"]
                if processed:
                    if not _renew_worker_lease(lease):
                        break
                    continue
                if not orders_checked:
                    poll_orders_if_due(client)
                    orders_checked = True
                counts = process_product_jobs(
                    client, limit=1, direction="pos", job_ids=job_ids
                )
                totals["processed"] += counts["processed"]
                totals["failed"] += counts["failed"]
                processed += counts["processed"]
            if "woocommerce" in directions:
                counts = process_product_jobs(
                    client, limit=1, direction="woocommerce", job_ids=job_ids
                )
                totals["processed"] += counts["processed"]
                totals["failed"] += counts["failed"]
                processed += counts["processed"]
            if not processed:
                break
            if not _renew_worker_lease(lease):
                break
    finally:
        _release_worker_lease(lease)
    return totals
