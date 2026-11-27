from functools import wraps
import base64
import hashlib
import hmac
import json
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from inventory.models import Category, Product
from inventory.stock import low_stock, qty_fmt, with_stock
from people.models import Contact

from .client import WooClient, WooError
from .models import (
    CLOSED, HOLDING, ProductSyncConflict, ProductSyncJob, SyncRun, SyncState, WebOrder,
    WooLink, WooRequestHour, WooVariableProduct,
)
from .sync import (
    MASS_ZERO_LIMIT, STALE_LOCK, SyncBusy, SyncOff, planned_pushes, reconcile_stock, run_sync,
)
from .products import enqueue_product_job, enqueue_webhook_job, map_products_from_csv
from .stock_sync import dispatch_product_sync, enqueue_stock_sync_for_products


def admin_only(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not request.user.is_admin_role:
            raise PermissionDenied
        return view(request, *args, **kwargs)
    return wrapper


def staff_only(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        return view(request, *args, **kwargs)
    return wrapper


# =====================  Admin: the sync itself  =====================
@admin_only
def home(request):
    state = SyncState.load()
    now = timezone.now()
    latest_run = SyncRun.objects.first()
    last_successful_run = SyncRun.objects.filter(ok=True, finished_at__isnull=False).first()
    last_failed_run = SyncRun.objects.filter(ok=False, finished_at__isnull=False).first()
    running = bool(state.running_since and timezone.now() - state.running_since < STALE_LOCK)
    configured, problem = True, ""
    try:
        WooClient()
    except WooError as exc:
        configured, problem = False, str(exc)

    online = WooLink.objects.filter(sell_online=True)
    product_total = Product.objects.count()
    pending_product_ids = set(WooLink.objects.filter(
        sell_online=True,
        woo_product_id__isnull=False,
        sync_status="pending",
    ).values_list("product_id", flat=True))
    pending_product_ids.update(ProductSyncJob.objects.filter(
        status__in=(ProductSyncJob.Status.PENDING, ProductSyncJob.Status.PROCESSING),
        product_id__isnull=False,
    ).values_list("product_id", flat=True))
    failed_product_ids = set(WooLink.objects.filter(
        sync_status="failed",
        woo_product_id__isnull=False,
    ).values_list("product_id", flat=True))
    failed_product_ids.update(ProductSyncJob.objects.filter(
        status=ProductSyncJob.Status.FAILED,
        product_id__isnull=False,
    ).values_list("product_id", flat=True))
    last_stock_sync = WooLink.objects.filter(
        last_pushed_at__isnull=False
    ).order_by("-last_pushed_at").values_list("last_pushed_at", flat=True).first()
    product_stats = {
        "pos": product_total,
        "website": WooLink.objects.filter(woo_product_id__isnull=False).count(),
        "synced": WooLink.objects.filter(
            woo_product_id__isnull=False, sync_status="synced"
        ).count(),
        "pending": len(pending_product_ids) + ProductSyncJob.objects.filter(
            status__in=(ProductSyncJob.Status.PENDING, ProductSyncJob.Status.PROCESSING),
            product_id__isnull=True,
        ).count(),
        "failed": len(failed_product_ids) + ProductSyncJob.objects.filter(
            status=ProductSyncJob.Status.FAILED, product_id__isnull=True
        ).count(),
        "review": ProductSyncConflict.objects.filter(resolved_at__isnull=True).count()
                  + ProductSyncJob.objects.filter(status=ProductSyncJob.Status.REVIEW).count(),
        "low_stock": low_stock(with_stock(Product.objects.all())).count(),
    }
    return render(request, "woosync/home.html", {
        "state": state, "configured": configured, "problem": problem,
        "running": running, "latest_run": latest_run,
        "last_successful_run": last_successful_run, "last_failed_run": last_failed_run,
        "last_stock_sync": last_stock_sync,
        "website_url": settings.WOOSYNC.get("URL", ""),
        "imported_orders": WebOrder.objects.count(),
        "imported_products": (
            WooLink.objects.filter(woo_product_id__isnull=False).exclude(woo_type="variable").count()
            + WooVariableProduct.objects.count()
        ),
        "imported_customers": Contact.objects.filter(woo_customer_id__isnull=False).count(),
        "imported_categories": Category.objects.filter(woo_id__isnull=False).count(),
        "linked": WooLink.objects.filter(woo_product_id__isnull=False).count(),
        "online": online.count(),
        "online_ready": online.filter(woo_product_id__isnull=False).filter(
            Q(woo_type="simple", woo_variation_id__isnull=True)
            | Q(woo_type="variable", woo_variation_id__isnull=False)
        ).count(),
        "runs": SyncRun.objects.all()[:8],
        "new_orders": WebOrder.objects.filter(handled=False, status__in=HOLDING).count(),
        "unmatched_orders": WebOrder.objects.filter(
            status__in=HOLDING, items__product__isnull=True, items__quantity__gt=0
        ).distinct().count(),
        "product_stats": product_stats,
        "stock_queue_size": ProductSyncJob.objects.filter(
            direction="pos",
            event_type="stock",
            status__in=(ProductSyncJob.Status.PENDING, ProductSyncJob.Status.PROCESSING),
        ).count(),
        "stock_batch_size": state.stock_batch_size,
        "stock_last_success_at": state.stock_last_success_at,
        "stock_last_error": state.stock_last_error,
        "circuit_open": bool(state.circuit_open_until and state.circuit_open_until > now),
        "circuit_open_until": state.circuit_open_until,
        "requests_per_hour": WooRequestHour.objects.filter(
            hour__gte=now - timedelta(hours=1)
        ).aggregate(total=Sum("request_count"))["total"] or 0,
    })


@admin_only
@require_POST
def test_connection(request):
    try:
        client = WooClient()
        products = client.verify_connection()
        _, orders = client.get_page("orders", {"per_page": 1, "_fields": "id"})
    except WooError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            f"Connected. The website has {products.get('X-WP-Total', '?')} products and {orders.get('X-WP-Total', '?')} "
            "orders. Reading works. Writing is checked the first time stock is sent.",
        )
    return redirect("woosync:home")


@admin_only
@require_POST
def toggle(request):
    state = SyncState.load()
    if state.is_enabled:
        state.is_enabled = False
        state.save(update_fields=["is_enabled"])
        messages.success(request, "Website sync is OFF. Nothing is sent or imported until you switch it on.")
        return redirect("woosync:home")

    try:
        WooClient()
    except WooError as exc:
        messages.error(request, str(exc))
        return redirect("woosync:home")

    state.is_enabled = True
    if state.orders_since is None:                          # the first time: only orders from now on are brought in
        state.orders_since = timezone.now()
    state.save(update_fields=["is_enabled", "orders_since"])
    dispatch_product_sync(direction=None)
    messages.success(request, "Website sync is ON.")
    return redirect("woosync:home")


@admin_only
@require_POST
def save_settings(request):
    raw = request.POST.get("holdback", "").strip()
    if raw.isdigit() and int(raw) <= 1000:
        state = SyncState.load()
        state.holdback_units = int(raw)
        state.save(update_fields=["holdback_units"])
        messages.success(request, f"The website will be shown {raw} unit(s) less than the real stock.")
    else:
        messages.error(request, "Enter a whole number from 0 to 1000.")
    return redirect("woosync:home")


@admin_only
@require_POST
def match_view(request):
    messages.info(request, "Upload a WooCommerce product CSV from the Products page. No catalog API request was made.")
    return redirect("woosync:products")


@admin_only
@require_POST
def sync_now(request):
    try:
        run = run_sync("manual", allow_mass_zero=request.POST.get("override") == "1")
    except SyncOff as exc:
        messages.error(request, str(exc))
    except SyncBusy as exc:
        messages.warning(request, str(exc))
    else:
        (messages.success if run.ok else messages.error)(request, run.summary[:400])
    return redirect("woosync:home")

@admin_only
@require_POST
def woo_sync_products(request):
    """Quick product sync from WooCommerce."""
    try:
        run = run_sync("manual", allow_mass_zero=request.POST.get("override") == "1", sync_type="products")
    except SyncOff as exc:
        messages.error(request, str(exc))
    except SyncBusy as exc:
        messages.warning(request, str(exc))
    else:
        (messages.success if run.ok else messages.error)(request, run.summary[:400])
    return redirect("woosync:home")


@admin_only
@require_POST
def toggle_pause(request):
    state = SyncState.load()
    state.is_paused = not state.is_paused
    state.save(update_fields=["is_paused"])
    messages.success(
        request,
        "Website sync paused. POS stock changes will keep queueing."
        if state.is_paused else "Website sync resumed.",
    )
    if not state.is_paused:
        dispatch_product_sync(direction=None)
    return redirect("woosync:home")


@admin_only
@require_POST
def save_controls(request):
    raw_time = request.POST.get("quiet_hours_after", "").strip()
    if raw_time:
        try:
            quiet_hours_after = datetime.strptime(raw_time, "%H:%M").time()
        except ValueError:
            messages.error(request, "Choose a valid quiet-hours release time.")
            return redirect("woosync:home")
    else:
        quiet_hours_after = None
    state = SyncState.load()
    state.quiet_hours_after = quiet_hours_after
    state.dry_run = request.POST.get("dry_run") == "1"
    state.save(update_fields=["quiet_hours_after", "dry_run"])
    messages.success(
        request,
        "Sync controls saved. Dry run logs queued stock without making website calls."
        if state.dry_run else "Sync controls saved.",
    )
    return redirect("woosync:home")


@admin_only
@require_POST
def retry_failed_syncs(request):
    jobs = ProductSyncJob.objects.filter(
        Q(status=ProductSyncJob.Status.FAILED)
        | Q(status=ProductSyncJob.Status.PENDING, last_error__gt="")
    )
    count = jobs.update(
        status=ProductSyncJob.Status.PENDING,
        attempts=0,
        available_at=timezone.now(),
        last_error="",
    )
    WooLink.objects.filter(sync_status="failed").update(sync_status="pending", sync_error="")
    dispatch_product_sync(direction=None)
    messages.success(request, f"Queued {count} failed synchronization job(s) for retry.")
    return redirect("woosync:home")


@admin_only
@require_POST
def sync_component(request, sync_type):
    if sync_type not in {
        SyncRun.SyncType.PRODUCTS,
        SyncRun.SyncType.ORDERS,
        SyncRun.SyncType.CUSTOMERS, SyncRun.SyncType.CATEGORIES,
    }:
        raise Http404
    try:
        run = run_sync("manual", sync_type=sync_type)
    except SyncBusy as exc:
        messages.warning(request, str(exc))
    else:
        (messages.success if run.ok else messages.error)(request, run.summary[:400])
    return redirect("woosync:home")


@admin_only
def products(request):
    state = SyncState.load()

    if request.method == "POST":
        action = request.POST.get("action") or (
            "sync_one" if request.POST.get("single", "").isdigit() else ""
        )
        ids = [int(x) for x in request.POST.getlist("sel") if x.isdigit()]
        if action == "import_csv":
            upload = request.FILES.get("woo_csv")
            if not upload:
                messages.error(request, "Choose a WooCommerce product CSV export.")
            elif upload.size > 10 * 1024 * 1024:
                messages.error(request, "The CSV must be 10 MB or smaller.")
            else:
                try:
                    result = map_products_from_csv(upload)
                except WooError as exc:
                    messages.error(request, str(exc))
                else:
                    messages.success(
                        request,
                        f"CSV mapping complete: {result['matched']} matched, {result['unmatched']} unmatched, "
                        f"{result['ambiguous']} ambiguous, {result['variable']} variable parents, "
                        f"{result['no_sku']} POS products without a SKU.",
                    )
        elif action == "manual_map":
            if len(ids) != 1:
                messages.error(request, "Select exactly one POS product to map.")
            else:
                parent_text = request.POST.get("woo_product_id", "").strip()
                variation_text = request.POST.get("woo_variation_id", "").strip()
                woo_type = request.POST.get("woo_type", "")
                if (
                    not parent_text.isdigit()
                    or int(parent_text) < 1
                    or woo_type not in ("simple", "variable")
                    or (woo_type == "variable" and (not variation_text.isdigit() or int(variation_text) < 1))
                    or (woo_type == "simple" and variation_text)
                ):
                    messages.error(request, "Enter a valid product ID and, for variable products, a variation ID.")
                else:
                    product = get_object_or_404(Product, pk=ids[0])
                    parent_id = int(parent_text)
                    variation_id = int(variation_text) if variation_text else None
                    with transaction.atomic():
                        if variation_id:
                            WooLink.objects.filter(woo_variation_id=variation_id).exclude(
                                product=product
                            ).update(woo_product_id=None, woo_variation_id=None)
                        else:
                            WooLink.objects.filter(
                                woo_product_id=parent_id, woo_variation_id__isnull=True
                            ).exclude(product=product).update(woo_product_id=None)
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
                    messages.success(request, f"Mapped {product.name} to WooCommerce product #{parent_id}.")
        elif action in ("sync", "sync_one") and (ids or request.POST.get("single", "").isdigit()):
            product_ids = (
                [int(request.POST["single"])] if action == "sync_one" else ids
            )
            queued = enqueue_stock_sync_for_products(product_ids, dispatch=False)
            if queued:
                dispatch_product_sync()
                messages.success(request, f"Queued stock sync for {queued} mapped online product(s).")
            else:
                messages.error(request, "No selected product is mapped and enabled for website stock sync.")
        elif action == "retry" and ids:
            ProductSyncJob.objects.filter(product_id__in=ids).filter(
                Q(status=ProductSyncJob.Status.FAILED)
                | Q(status=ProductSyncJob.Status.PENDING, last_error__gt="")
            ).update(
                status=ProductSyncJob.Status.PENDING,
                attempts=0,
                available_at=timezone.now(),
                last_error="",
            )
            WooLink.objects.filter(product_id__in=ids, sync_status="failed").update(
                sync_status="pending", sync_error=""
            )
            dispatch_product_sync(direction=None)
            messages.success(request, "Failed product synchronization jobs were queued for retry.")
        elif action in ("enable", "disable") and ids:
            if action == "enable":
                count = 0
                for p in Product.objects.filter(pk__in=ids):
                    link, _ = WooLink.objects.get_or_create(product=p)
                    if not link.sell_online:
                        link.sell_online = True
                        link.save(update_fields=["sell_online"])
                    count += 1
                queued = enqueue_stock_sync_for_products(ids, dispatch=False)
                if queued:
                    dispatch_product_sync()
                messages.success(request, f"{count} product(s) marked for online stock sync.")
            else:
                WooLink.objects.filter(product_id__in=ids).update(sell_online=False)
                messages.success(request, "Those products are no longer sent to the website. Their website stock stays as it is.")
        else:
            messages.warning(request, "Tick at least one product first.")
        return redirect(request.get_full_path())

    q = request.GET.get("q", "").strip()
    show = request.GET.get("show", "all")
    qs = with_stock(Product.objects.select_related("woo_link"))
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(code__icontains=q))
    if show == "online":
        qs = qs.filter(woo_link__sell_online=True)
    elif show == "unlinked":
        qs = qs.filter(Q(woo_link__isnull=True) | Q(woo_link__woo_product_id__isnull=True))
    elif show == "website":
        qs = qs.filter(woo_link__woo_product_id__isnull=False)
    elif show == "pos-only":
        qs = qs.filter(Q(woo_link__isnull=True) | Q(woo_link__woo_product_id__isnull=True))
    elif show == "synced":
        qs = qs.filter(woo_link__sync_status="synced")
    elif show == "pending":
        qs = qs.filter(woo_link__sync_status="pending")
    elif show == "failed":
        qs = qs.filter(woo_link__sync_status="failed")
    elif show == "review":
        qs = qs.filter(Q(woo_link__needs_review=True) | Q(sync_conflicts__resolved_at__isnull=True)).distinct()
    elif show == "low-stock":
        qs = low_stock(qs)
    else:
        show = "all"

    paginator = Paginator(qs.order_by("name"), 50)
    page = paginator.get_page(request.GET.get("page"))
    plan = {
        link.product_id: target
        for link, _, target in planned_pushes(
            state.holdback_units, product_ids=[product.pk for product in page]
        )
    }

    rows = []
    for p in page:
        link = p.woo_link if hasattr(p, "woo_link") else None
        if link is None or link.woo_product_id is None:
            site = "Not matched"
            mapping_flag = "No SKU" if not p.code else "Unmatched"
        elif link.woo_type == "variable" and link.woo_variation_id:
            site = f"Website #{link.woo_product_id}, variation #{link.woo_variation_id}"
            mapping_flag = "No SKU" if not p.code else "Matched"
        elif link.woo_type != "simple":
            site = f"Website type: {link.woo_type or 'unknown'}"
            mapping_flag = "Variable" if link.woo_type == "variable" else "Not matched"
        else:
            site = f"Website #{link.woo_product_id}"
            mapping_flag = "No SKU" if not p.code else "Matched"
        mapped = bool(
            link
            and link.sell_online
            and link.woo_product_id
            and (
                (link.woo_type == "simple" and link.woo_variation_id is None)
                or (link.woo_type == "variable" and link.woo_variation_id)
            )
        )
        rows.append({
            "p": p, "link": link, "site": site,
            "stock": qty_fmt(p.stock) if p.track_stock else "\u2014",
            "sent": "" if link is None or link.last_pushed_qty is None else link.last_pushed_qty,
            "next": plan.get(p.pk, ""),
            "sync_status": link.sync_status if mapped else "not_connected",
            "sync_error": link.sync_error if link else "",
            "mapping_flag": mapping_flag,
            "mapped": mapped,
        })

    params = request.GET.copy()
    params.pop("page", None)
    review_jobs = ProductSyncJob.objects.filter(
        status=ProductSyncJob.Status.REVIEW
    ).order_by("-created_at")[:100]
    conflicts = ProductSyncConflict.objects.filter(
        resolved_at__isnull=True
    ).select_related("product").order_by("-detected_at")[:100]
    return render(request, "woosync/products.html", {
        "rows": rows, "page": page, "total": paginator.count, "q": q, "show": show,
        "querystring": params.urlencode(), "review_jobs": review_jobs, "conflicts": conflicts,
    })


@admin_only
@require_POST
def resolve_product_conflict(request, pk):
    resolution = request.POST.get("resolution")
    if resolution not in ("pos", "woocommerce"):
        messages.error(request, "Choose POS or WooCommerce as the value to keep.")
        return redirect("woosync:products")
    conflict = get_object_or_404(ProductSyncConflict.objects.select_related("product"), pk=pk, resolved_at__isnull=True)
    with transaction.atomic():
        conflict = ProductSyncConflict.objects.select_for_update().get(pk=conflict.pk)
        if conflict.resolved_at:
            messages.info(request, "That conflict has already been resolved.")
        else:
            conflict.resolution = resolution
            conflict.resolved_at = timezone.now()
            conflict.save(update_fields=["resolution", "resolved_at"])
            link = WooLink.objects.filter(product=conflict.product).first()
            if resolution == "pos":
                enqueue_product_job(
                    conflict.product, "updated", [conflict.field_name], [conflict.field_name],
                    allow_offline=True,
                )
            elif link:
                enqueue_webhook_job(
                    link.woo_product_id, "updated",
                    {"id": link.woo_product_id, "force_fields": [conflict.field_name]},
                    f"resolve:{conflict.pk}",
                )
            messages.success(request, f"Conflict resolved using the {resolution} value.")
    return redirect("woosync:products")


@admin_only
def preview(request):
    state = SyncState.load()
    plan = planned_pushes(state.holdback_units)
    rows = [{
        "name": p.name, "code": p.code or "", "stock": qty_fmt(p.stock),
        "old": link.last_pushed_qty, "new": target,
        "drop": target == 0 and link.last_pushed_qty != 0,
    } for link, p, target in plan]
    drops = sum(1 for r in rows if r["drop"])

    skipped = []
    for link in WooLink.objects.filter(sell_online=True).select_related("product"):
        if link.woo_product_id is None:
            skipped.append((link.product.name, "not matched to a website product yet"))
        elif link.woo_type == "variable" and link.woo_variation_id is None:
            skipped.append((link.product.name, "no WooCommerce variation is mapped"))
        elif link.woo_type not in ("simple", "variable"):
            skipped.append((link.product.name, f"the website product type is '{link.woo_type or 'unknown'}'"))
        elif link.woo_type == "simple" and link.woo_variation_id is not None:
            skipped.append((link.product.name, "a variation ID is set for a simple product"))
        elif not link.product.track_stock:
            skipped.append((link.product.name, "stock is not tracked in the POS"))

    return render(request, "woosync/preview.html", {
        "rows": rows, "skipped": skipped, "drops": drops, "limit": MASS_ZERO_LIMIT,
        "guard": drops > MASS_ZERO_LIMIT, "holdback": state.holdback_units, "state": state,
    })


@admin_only
def log_page(request):
    paginator = Paginator(SyncRun.objects.all(), 50)
    state = SyncState.load()
    now = timezone.now()
    return render(request, "woosync/log.html", {
        "page": paginator.get_page(request.GET.get("page")),
        "state": state,
        "queue_size": ProductSyncJob.objects.filter(
            direction="pos",
            event_type="stock",
            status__in=(ProductSyncJob.Status.PENDING, ProductSyncJob.Status.PROCESSING),
        ).count(),
        "requests_per_hour": WooRequestHour.objects.filter(
            hour__gte=now - timedelta(hours=1)
        ).aggregate(total=Sum("request_count"))["total"] or 0,
        "circuit_open": bool(state.circuit_open_until and state.circuit_open_until > now),
    })


# =====================  Staff: website orders  =====================
@staff_only
def orders(request):
    q = request.GET.get("q", "").strip()
    show = request.GET.get("show", "new")
    if show not in ("new", "active", "closed", "all"):
        show = "new"

    base = WebOrder.objects.all()
    if q:
        base = base.filter(
            Q(number__icontains=q) | Q(customer_name__icontains=q) | Q(phone__icontains=q) | Q(email__icontains=q)
        )
    tabs = [
        ("new", "To handle", base.filter(status__in=HOLDING, handled=False).count()),
        ("active", "All active", base.filter(status__in=HOLDING).count()),
        ("closed", "Cancelled / refunded", base.filter(status__in=CLOSED).count()),
        ("all", "Everything", base.count()),
    ]
    if show == "new":
        base = base.filter(status__in=HOLDING, handled=False)
    elif show == "active":
        base = base.filter(status__in=HOLDING)
    elif show == "closed":
        base = base.filter(status__in=CLOSED)

    qs = base.annotate(
        unmatched=Count("items", filter=Q(items__product__isnull=True, items__quantity__gt=0), distinct=True),
        n_items=Count("items", filter=Q(items__quantity__gt=0), distinct=True),
    )
    paginator = Paginator(qs.order_by("-woo_created", "-id"), 25)
    page = paginator.get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)
    return render(request, "woosync/orders.html", {
        "page": page, "q": q, "show": show, "tabs": tabs, "querystring": params.urlencode(),
    })


@staff_only
def order_detail(request, pk):
    order = get_object_or_404(WebOrder, pk=pk)
    items = list(order.items.select_related("product"))
    return render(request, "woosync/order_detail.html", {
        "order": order, "items": items,
        "unmatched": any(i.product_id is None and i.quantity > 0 for i in items),
    })


@staff_only
@require_POST
def order_handled(request, pk):
    order = get_object_or_404(WebOrder, pk=pk)
    order.handled = not order.handled
    order.handled_by = request.user if order.handled else None
    order.handled_at = timezone.now() if order.handled else None
    order.save(update_fields=["handled", "handled_by", "handled_at", "updated_at"])
    messages.success(request, f"Order #{order.number} marked as {'handled' if order.handled else 'not handled'}.")
    return redirect("woosync:order_detail", pk=pk)


@admin_only
@require_POST
def order_recheck(request, pk):
    with transaction.atomic():
        order = get_object_or_404(WebOrder.objects.select_for_update(), pk=pk)
        moved = reconcile_stock(order)
    messages.success(request, f"Stock re-checked. {moved} stock change(s) made.")
    return redirect("woosync:order_detail", pk=pk)


@csrf_exempt
@require_POST
def product_webhook(request):
    secret = (settings.WOOSYNC.get("WEBHOOK_SECRET") or "").encode("utf-8")
    if not secret:
        return JsonResponse({"error": "WooCommerce product webhook is not configured."}, status=503)
    supplied = request.headers.get("X-WC-Webhook-Signature", "")
    expected = base64.b64encode(hmac.new(secret, request.body, hashlib.sha256).digest()).decode("ascii")
    if not hmac.compare_digest(supplied, expected):
        return JsonResponse({"error": "Invalid webhook signature."}, status=401)
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return JsonResponse({"error": "Invalid webhook JSON."}, status=400)
    if not isinstance(payload, dict) or not isinstance(payload.get("id"), int):
        return JsonResponse({"error": "Webhook payload must contain a product ID."}, status=400)
    topic = request.headers.get("X-WC-Webhook-Topic", "")
    if topic not in ("product.created", "product.updated", "product.deleted"):
        return JsonResponse({"error": "Unsupported WooCommerce webhook topic."}, status=400)
    job, created = enqueue_webhook_job(
        payload["id"], topic.split(".", 1)[1], payload,
        request.headers.get("X-WC-Webhook-Delivery-ID", ""),
    )
    return JsonResponse(
        {"accepted": True, "duplicate": not created},
        status=202,
    )