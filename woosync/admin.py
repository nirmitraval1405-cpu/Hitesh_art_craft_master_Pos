from django.contrib import admin

from .models import (
    ProductSyncAttempt, SyncRun, SyncState, WebOrder, WebOrderItem, WooLink,
    WooProductVariation, WooRequestHour, WooVariableProduct,
)


class ReadOnlyAdmin(admin.ModelAdmin):
    def get_readonly_fields(self, request, obj=None):
        return tuple(field.name for field in self.model._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(SyncState)
class SyncStateAdmin(ReadOnlyAdmin):
    list_display = (
        "is_enabled", "running_since", "last_run_at", "last_ok_at", "orders_since",
        "orders_cursor", "last_ok", "last_message",
    )


@admin.register(SyncRun)
class SyncRunAdmin(ReadOnlyAdmin):
    list_display = (
        "started_at", "sync_type", "trigger", "ok", "records_seen", "records_created",
        "records_updated", "records_failed", "stock_pushed",
    )
    list_filter = ("ok", "sync_type", "trigger")
    search_fields = ("summary",)


@admin.register(ProductSyncAttempt)
class ProductSyncAttemptAdmin(ReadOnlyAdmin):
    list_display = (
        "attempted_at", "succeeded", "job", "attempt_number", "product_name", "sku",
        "woo_product_id", "http_status", "dry_run",
    )
    list_filter = ("succeeded", "dry_run", "http_status")
    search_fields = ("product_name", "sku", "endpoint", "error", "response_body")


class WebOrderItemInline(admin.TabularInline):
    model = WebOrderItem
    extra = 0
    can_delete = False
    readonly_fields = tuple(field.name for field in WebOrderItem._meta.fields)

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(WebOrder)
class WebOrderAdmin(ReadOnlyAdmin):
    list_display = ("number", "woo_id", "status", "woo_created", "customer_name", "handled", "total")
    list_filter = ("status", "handled", "is_paid")
    search_fields = ("number", "woo_id", "customer_name", "phone", "email")
    inlines = (WebOrderItemInline,)


@admin.register(WebOrderItem)
class WebOrderItemAdmin(ReadOnlyAdmin):
    list_display = ("name", "order", "sku", "quantity", "applied_qty", "product")
    search_fields = ("name", "sku", "order__number")


@admin.register(WooLink)
class WooLinkAdmin(ReadOnlyAdmin):
    list_display = (
        "product", "woo_product_id", "woo_variation_id", "woo_type",
        "sell_online", "last_pushed_qty", "last_pushed_at",
    )
    list_filter = ("sell_online", "woo_type")
    search_fields = ("product__name", "product__code", "woo_product_id__exact")


@admin.register(WooVariableProduct)
class WooVariableProductAdmin(ReadOnlyAdmin):
    list_display = ("woo_id", "name", "sku", "status", "last_synced_at")
    search_fields = ("name", "sku", "woo_id")
    list_filter = ("status",)


@admin.register(WooProductVariation)
class WooProductVariationAdmin(ReadOnlyAdmin):
    list_display = ("woo_id", "parent", "sku", "status", "stock_status", "is_active")
    search_fields = ("sku", "woo_id", "parent__name")
    list_filter = ("status", "stock_status", "is_active")


@admin.register(WooRequestHour)
class WooRequestHourAdmin(ReadOnlyAdmin):
    list_display = ("hour", "request_count", "error_count")
