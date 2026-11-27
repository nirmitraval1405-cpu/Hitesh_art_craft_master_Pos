# Artyflakes POS — Codebase & File Structure

**Artyflakes POS** is a Django-based Point of Sale, inventory, purchasing, expense, GST reporting, backup, and WooCommerce synchronization system backed by PostgreSQL.

- **Framework:** Django `6.1.3` (`config/settings.py`, `config/urls.py`)
- **Database:** PostgreSQL (`psycopg` / `psycopg2-binary`, configured via `.env`)
- **Key Dependencies:** `python-dotenv`, `Pillow`, `python-barcode`, `openpyxl` (`requirements.txt`)
- **Auth Model:** Custom user model `accounts.User` with role-based permissions (`AdminRequiredMixin` / `is_admin_role`)
- **Time Zone:** `Asia/Kolkata` (`USE_TZ = True`)

---

## High-Level Architecture

```mermaid
flowchart TD
    Browser["Browser / POS Terminal UI\n(templates/ + static/css + static/js)"] --> Urls["config/urls.py"]

    Urls --> Accounts["accounts (/accounts/)"]
    Urls --> Dashboard["dashboard (/dashbord/)"]
    Urls --> POS["pos (/)"]
    Urls --> Inventory["inventory (/inventory/)"]
    Urls --> Purchase["purchase (/purchase/)"]
    Urls --> Expenses["expenses (/expenses/)"]
    Urls --> People["people (/people/)"]
    Urls --> Promotions["promotions (/promotions/)"]
    Urls --> Reports["reports (/reports/)"]
    Urls --> StoreConfig["storeconfig (/settings/)"]
    Urls --> WooSync["woosync (/woo/)"]

    POS -->|"StockMovement on sale/return"| Inventory
    Purchase -->|"StockMovement on purchase/cancel"| Inventory
    POS -->|"best_discount / rules_for"| Promotions
    Inventory -->|"signals + enable_mapped_stock_sync"| WooSync
    WooSync <-->|"REST API v3 (/wp-json/wc/v3/)"| Woo["WooCommerce Store"]

    Core["core (TimeStampedModel, AdminRequiredMixin)"] --> Inventory
    Core --> POS
    Core --> Purchase
    Core --> Expenses
    Core --> People
    Core --> Promotions
    Core --> StoreConfig
    Core --> WooSync

    Backups["backups (backup_db, restore_check)"] --> DB[("PostgreSQL")]
    AllApps["All Django Apps"] --> DB
```

---

## Complete Repository Tree

> Excludes generated/runtime folders such as `venv/`, `__pycache__/`, `.git/`, `media/`, and `staticfiles/`.

```text
artyflakes-pos/
├── manage.py                          # Django CLI entrypoint
├── requirements.txt                   # Pinned Python dependencies
├── .env                               # Local environment variables (DB, WooCommerce, backups)
├── .gitignore                         # Git ignore rules
├── AI_HANDOFF.md                      # Session handoff notes for POS, checkout & receipt work
├── CODEBASE_STRUCTURE.md              # This codebase & file structure reference
├── woosync.log                        # Local WooCommerce sync log file
├── db.sqlite3                         # Local SQLite file (PostgreSQL is primary in settings.py)
│
├── config/                            # Project-level Django configuration
│   ├── __init__.py
│   ├── asgi.py                        # ASGI entrypoint
│   ├── settings.py                    # Installed apps, PostgreSQL, backups, store & WooCommerce config
│   ├── urls.py                        # Root URL router mounting all app URLconfs
│   └── wsgi.py                        # WSGI entrypoint
│
├── core/                              # Shared base models, permissions & utilities
│   ├── __init__.py
│   ├── admin.py
│   ├── apps.py
│   ├── models.py                      # TimeStampedModel abstract base class
│   ├── permissions.py                 # AdminRequiredMixin for admin-only CBVs
│   ├── tests.py
│   ├── views.py
│   └── migrations/
│       └── __init__.py
│
├── accounts/                          # Custom User model, roles & staff login/logout
│   ├── __init__.py
│   ├── admin.py
│   ├── apps.py
│   ├── models.py                      # User (AbstractUser) with Role choices
│   ├── tests.py
│   ├── urls.py                        # /accounts/login/, /accounts/logout/
│   ├── views.py                       # StaffLoginView, csrf_failure handler
│   └── migrations/
│       ├── __init__.py
│       └── 0001_initial.py
│
├── dashboard/                         # Admin dashboard & sales/purchase analytics
│   ├── __init__.py
│   ├── admin.py
│   ├── apps.py
│   ├── models.py
│   ├── tests.py
│   ├── urls.py                        # /dashbord/ and /dashbord/sales-statistics/
│   ├── views.py                       # Period metrics, sales/purchase charts & KPI helpers
│   └── migrations/
│       └── __init__.py
│
├── pos/                               # Billing screen, checkout, receipts, returns & cash drawer
│   ├── __init__.py
│   ├── admin.py                       # Read-only admin for Sale, SaleReturn, DrawerEvent
│   ├── apps.py
│   ├── gst.py                         # split_tax (CGST/SGST calculation helper)
│   ├── models.py                      # Sale, SaleItem, Payment, CreditPayment, SaleReturn, HeldSale, CashMovement, DrawerEvent, counters
│   ├── services.py                    # Exact-paise billing math (compute_bill, parse_discount, CheckoutError)
│   ├── tests.py
│   ├── urls.py                        # Mounted at / (screen, checkout API, held bills, cash movements, receipts, returns)
│   ├── views.py                       # Billing views, JSON APIs, receipt/invoice context
│   └── migrations/
│       ├── __init__.py
│       └── 0001_initial.py ... 0010_sale_bill_discount_type_sale_bill_discount_value_and_more.py
│
├── inventory/                         # Product catalog, categories, brands, units, barcodes & stock ledger
│   ├── __init__.py
│   ├── admin.py                       # ProductAdmin, StockMovementAdmin
│   ├── apps.py
│   ├── forms.py                       # Product, Category, Brand, Unit & Stock forms (QuickStockEditForm, etc.)
│   ├── models.py                      # Category, Brand, Unit, Product, StockMovement, ProductImage, ProductTag
│   ├── product_import.py              # CSV product/category parsing & import helpers
│   ├── stock.py                       # Stock ledger aggregation (with_stock, current_stock, low_stock, stock_status)
│   ├── tests.py
│   ├── urls.py                        # Mounted at /inventory/
│   ├── views.py                       # Catalog CRUD, CSV import/export, quick stock edit, stock entries, price tags
│   ├── utils/
│   │   ├── __init__.py
│   │   └── barcode_generator.py       # Barcode validation, generation & image rendering
│   └── migrations/
│       ├── __init__.py
│       └── 0001_initial.py ... 0009_alter_category_name_and_more.py
│
├── purchase/                          # Supplier purchases, payments & purchase stock entries
│   ├── __init__.py
│   ├── admin.py                       # PurchaseAdmin with item & payment inlines
│   ├── apps.py
│   ├── forms.py                       # PurchaseHeaderForm, PurchaseItemForm
│   ├── models.py                      # PurchaseCounter, Purchase, PurchaseItem, PurchasePayment
│   ├── services.py                    # Purchase creation, payments, cancellation & deletion logic
│   ├── tests.py
│   ├── urls.py                        # Mounted at /purchase/
│   ├── views.py                       # Purchase list, detail, create, payment, cancel, delete, CSV export
│   └── migrations/
│       ├── __init__.py
│       └── 0001_initial.py ... 0002_purchase_client_token.py
│
├── people/                            # Customers & suppliers directory
│   ├── __init__.py
│   ├── admin.py
│   ├── apps.py
│   ├── forms.py
│   ├── models.py                      # Contact (customers, suppliers, WooCommerce customer link)
│   ├── tests.py
│   ├── urls.py                        # Mounted at /people/ (/people/contacts/...)
│   ├── views.py                       # Contact CRUD & CSV export
│   └── migrations/
│       ├── __init__.py
│       └── 0001_initial.py ... 0003_contact_shipping_address_contact_woo_customer_id_and_more.py
│
├── expenses/                          # Operating expenses & expense categories
│   ├── __init__.py
│   ├── admin.py                       # Read-only admin for expenses & categories
│   ├── apps.py
│   ├── forms.py                       # ExpenseForm, ExpenseCategoryForm, ExpenseVoidForm
│   ├── models.py                      # ExpenseCategory, ExpenseCounter, Expense
│   ├── services.py                    # Expense creation, voiding & category management
│   ├── tests.py
│   ├── urls.py                        # Mounted at /expenses/
│   ├── views.py                       # Expense list/create/detail/void/export & category CRUD
│   └── migrations/
│       ├── __init__.py
│       └── 0001_initial.py
│
├── promotions/                        # Discount rules & promotional pricing engine
│   ├── __init__.py
│   ├── admin.py                       # PromotionAdmin with ItemInline
│   ├── apps.py
│   ├── engine.py                      # best_discount & rules_for evaluation
│   ├── forms.py                       # PromotionForm
│   ├── models.py                      # Promotion, PromotionItem
│   ├── services.py                    # Promotion validation & persistence
│   ├── tests.py
│   ├── urls.py                        # Mounted at /promotions/
│   ├── views.py                       # Promotion CRUD & active toggle
│   └── migrations/
│       ├── __init__.py
│       └── 0001_initial.py ... 0002_promotionitem_brand_promotionitem_category_and_more.py
│
├── reports/                           # Business, stock, financial & GST (GSTR-1 / GSTR-3B) reports
│   ├── __init__.py
│   ├── admin.py
│   ├── apps.py
│   ├── builders_customer.py           # Customer sales, invoices & item reports
│   ├── builders_finance.py            # Transaction history & P&L builders
│   ├── builders_purchase.py           # Supplier, tax rate & purchase report builders
│   ├── builders_sales.py              # Daily sales, product/payment sales, GST & returns builders
│   ├── builders_stock.py              # Product list, low stock, reorder, damage & stock movement builders
│   ├── gstr1.py                       # GSTR-1 section builder & Excel workbook generator
│   ├── gstr3b.py                      # GSTR-3B tax summary & Excel workbook generator
│   ├── helpers.py                     # Report pagination, CSV export & parameter parsing
│   ├── models.py
│   ├── registry.py                    # Report slug registry & section index
│   ├── tests.py
│   ├── tests_gstr1.py
│   ├── tests_gstr3b.py
│   ├── urls.py                        # Mounted at /reports/
│   ├── views.py                       # ReportIndex, ReportView, GSTR-1 & GSTR-3B views/downloads
│   ├── assets/
│   │   └── gstr1_template.xlsx        # Excel template used for GSTR-1 export
│   └── migrations/
│       └── __init__.py
│
├── storeconfig/                       # Store profile & thermal/A4 receipt printing settings
│   ├── __init__.py
│   ├── admin.py                       # StoreSettingsAdmin, PrintSettingsAdmin
│   ├── apps.py
│   ├── context_processors.py          # Injects store/print context globally into templates
│   ├── forms.py                       # StoreSettingsForm
│   ├── models.py                      # StoreSettings, PrintSettings singletons
│   ├── printing.py                    # clean_payload validation for receipt printer settings
│   ├── tests.py
│   ├── tests_printing.py
│   ├── urls.py                        # Mounted at /settings/
│   ├── views.py                       # StoreSettingsView
│   └── migrations/
│       ├── __init__.py
│       └── 0001_initial.py ... 0006_alter_printsettings_font.py
│
├── backups/                           # Automated PostgreSQL backup, retention & restore verification
│   ├── __init__.py
│   ├── apps.py
│   ├── common.py                      # Dump paths, SHA-256 checksums, status JSON & verification
│   ├── pgtools.py                     # Locates pg_dump / pg_restore binaries
│   ├── retention.py                   # Daily / weekly / monthly backup retention policy
│   ├── status.py                      # Backup freshness & warning reader
│   ├── tests.py
│   └── management/
│       ├── __init__.py
│       └── commands/
│           ├── __init__.py
│           ├── backup_db.py           # `manage.py backup_db`
│           └── restore_check.py       # `manage.py restore_check`
│
├── woosync/                           # Two-way WooCommerce REST API v3 sync & web orders
│   ├── __init__.py
│   ├── admin.py                       # Read-only admin for sync state, runs, links & web orders
│   ├── apps.py
│   ├── client.py                      # WooClient HTTP client (auth, rate limiting, circuit breaker, WooError)
│   ├── models.py                      # SyncState, WooLink, ProductSyncJob, ProductSyncAttempt, ProductSyncConflict, WooVariableProduct, WooProductVariation, WebOrder, WebOrderItem, SyncRun, WooRequestHour
│   ├── products.py                    # Category/tag/customer/product catalog import, CSV SKU mapping, conflict detection & batch stock job processor
│   ├── signals.py                     # Hooks Product, StockMovement & Category saves/deletes into sync queue
│   ├── stock_sync.py                  # Stock job coalescing, auto-enabling mapped WooLinks on stock edits, background worker lease & loop
│   ├── sync.py                        # Order import/reconciliation (apply_order, reconcile_stock) & run_sync orchestrator
│   ├── tests.py
│   ├── urls.py                        # Mounted at /woo/
│   ├── views.py                       # Sync dashboard, component sync triggers, product mapping, preview, logs, web orders & webhooks
│   ├── management/
│   │   ├── __init__.py
│   │   └── commands/
│   │       ├── __init__.py
│   │       ├── process_woo_jobs.py    # `manage.py process_woo_jobs` persistent job worker
│   │       └── sync_woo.py            # `manage.py sync_woo` scheduled order/sync runner
│   └── migrations/
│       ├── __init__.py
│       └── 0001_initial.py ... 0009_syncstate_stock_worker_token.py
│
├── templates/                         # Django HTML templates organized by app
│   ├── base.html                      # Master layout, sidebar navigation, topbar & global search
│   ├── accounts/login.html
│   ├── dashboard/ (_panel_empty.html, home.html)
│   ├── expenses/ (categories.html, category_delete.html, category_form.html, detail.html, form.html, list.html)
│   ├── inventory/ (_category_tree.html, _product_field.html, catalog_list.html, confirm_delete.html, form.html, movement_list.html, price_tags.html, product_import.html, product_list.html, stock_list.html)
│   ├── people/list.html
│   ├── pos/ (credit_payments.html, end_of_day.html, invoice.html, receipt.html, return_list.html, sale_detail.html, sale_list.html, sale_return.html, screen.html)
│   ├── promotions/ (form.html, list.html)
│   ├── purchase/ (detail.html, form.html, list.html)
│   ├── reports/ (gstr1.html, gstr3b.html, index.html, report.html)
│   ├── storeconfig/settings.html
│   └── woosync/ (home.html, log.html, order_detail.html, orders.html, preview.html, products.html)
│
├── static/                            # Frontend CSS, JS & Windows task scripts
│   ├── css/                           # app.css, bill.css, dashboard.css, desktop-buttons.css, inventory-responsive.css, inventory.css, mobile-redesign.css, pos.css, products.css, purchase.css, reports.css
│   ├── images/                        # Brand/UI images
│   └── js/                            # app.js, inventory-responsive.js, pos-done.js, pos-extras.js, pos.js, pos_billing.js + PowerShell worker scripts
│
├── scripts/                           # Windows backup automation scripts
│   ├── backup.ps1                     # Runs pg_dump backup command
│   └── register_backup_task.ps1       # Registers scheduled backup task in Windows Task Scheduler
│
└── docs/                              # Technical documentation
    ├── BACKUP_AND_RESTORE.md          # Backup, retention & restore-test guide
    └── WEBSITE_SYNC.md                # WooCommerce sync & worker architecture notes
```

> **Root Ad-hoc / Scratch Scripts & Logs (Untracked):**  
> The repository root currently also contains local helper/debug files (`delete_all.py`, `delete_all_products_categories.py`, `delete_categories.py`, `delete_woo_cats.py`, `test_categories.py`, `test_display.py`, `test_import.py`, `verify.py`, `output.txt`–`output5.txt`) and `accounts/.env`. Keep these separate from core application code.

---

## App-by-App Module Reference

### 1. `config/` — Project Configuration
| File | Responsibility |
| --- | --- |
| `config/settings.py` | Loads `.env`, sets `INSTALLED_APPS`, PostgreSQL `DATABASES`, `AUTH_USER_MODEL = "accounts.User"`, `BACKUP_*` settings, `STORE` first-run defaults, and `WOOSYNC` API/webhook configuration. |
| `config/urls.py` | Routes `/admin/`, `/accounts/`, `/dashbord/`, `/` (`pos`), `/inventory/`, `/purchase/`, `/expenses/`, `/reports/`, `/people/`, `/settings/`, `/promotions/`, and `/woo/`. |
| `config/wsgi.py` / `asgi.py` | Standard Django WSGI/ASGI application entrypoints. |

### 2. `core/` — Shared Abstractions & Permissions
| File | Responsibility |
| --- | --- |
| `core/models.py` | Provides `TimeStampedModel` (`created_at`, `updated_at`) inherited across apps. |
| `core/permissions.py` | Provides `AdminRequiredMixin` (`request.user.is_authenticated and request.user.is_admin_role`) for admin-restricted views. |

### 3. `accounts/` — Users & Authentication (`/accounts/`)
| File | Responsibility |
| --- | --- |
| `accounts/models.py` | Custom `User(AbstractUser)` with `Role` choices (e.g., admin vs. cashier) and `is_admin_role`. |
| `accounts/views.py` | `StaffLoginView` (with "Keep me signed in" 14-day session handling) and custom `csrf_failure` redirect notice. |
| `accounts/urls.py` | Exposes `accounts:login` and `accounts:logout`. |

### 4. `dashboard/` — Admin Overview (`/dashbord/`)
| File | Responsibility |
| --- | --- |
| `dashboard/views.py` | Computes sales, purchase, profit/period comparisons, and chart series (`sales_statistics`). |
| `dashboard/urls.py` | Exposes `dashboard:home` and `dashboard:sales_statistics`. |

### 5. `pos/` — Point of Sale & Billing (`/`)
| File | Responsibility |
| --- | --- |
| `pos/models.py` | `InvoiceCounter`, `ReturnCounter`, `Sale` (`Status`, `Source`), `SaleItem`, `Payment` (`Method`), `CreditPayment`, `SaleReturn`, `SaleReturnItem`, `HeldSale`, `DrawerEvent`, `CashMovement` (`Direction`). |
| `pos/services.py` | Integer-paise billing calculations (`compute_bill`, `parse_discount`, `to_paise`) and `CheckoutError`. |
| `pos/gst.py` | `split_tax` helper dividing GST into CGST and SGST. |
| `pos/views.py` | POS terminal (`screen`), JSON endpoints for product/customer search, checkout, held bills, cash drawer, cash movements, promotions, print settings, screen lock/unlock, sales list/detail/void/return, credit payment collection, end-of-day summary, and receipt/invoice printing. |
| `pos/admin.py` | Read-only Django admin inspection for `Sale`, `SaleReturn`, and `DrawerEvent`. |

### 6. `inventory/` — Catalog & Ledger Stock (`/inventory/`)
| File | Responsibility |
| --- | --- |
| `inventory/models.py` | `Category` (hierarchical `parent`, `woo_id`, `woo_slug`), `Brand`, `Unit`, `Product` (SKU `code`, `barcode`, `hsn_code`, `mrp`, `sale_price`, `cost_price`, `gst_rate`, `track_stock`, `min_stock`, Woo fields), `StockMovement` (append-only stock ledger with `Type` & `Source`, `StockMovementManager.bulk_create` triggering `schedule_stock_sync`), `ProductImage`, `ProductTag`. |
| `inventory/stock.py` | Ledger math (`with_stock`, `current_stock`, `low_stock`, `stock_status`, `qty_fmt`). Stock is always derived from summing `StockMovement` rows. |
| `inventory/product_import.py` | Parses and imports product CSVs and category hierarchies (`import_product_rows`). |
| `inventory/utils/barcode_generator.py` | Validates/generates unique barcodes and barcode images. |
| `inventory/views.py` | Product list/create/update/delete/bulk-delete/bulk-purge, CSV import/export, category/brand/unit CRUD, stock list, `quick_stock_edit` (JSON), `StockEntry` (`add`, `count`, `damage`), stock movement history, and printable price tags. Both `quick_stock_edit` and `StockEntry` call `enable_mapped_stock_sync` so mapped WooCommerce products automatically push stock updates. |

### 7. `purchase/` — Supplier Purchases (`/purchase/`)
| File | Responsibility |
| --- | --- |
| `purchase/models.py` | `PurchaseCounter`, `Purchase` (`Status`), `PurchaseItem`, `PurchasePayment` (`Method`), and stock entry creation on purchase. |
| `purchase/services.py` | Transactional purchase creation, payment recording, cancellation, and deletion. |
| `purchase/views.py` | Purchase list, detail, create, payment, cancel, delete, and export. |

### 8. `people/` — Customers & Suppliers (`/people/`)
| File | Responsibility |
| --- | --- |
| `people/models.py` | `Contact` model storing customers/suppliers, addresses, and `woo_customer_id` / `woo_data` for WooCommerce customer sync. |
| `people/views.py` | Contact list, create, update, delete, and CSV export (`people:contact_*`). |

### 9. `expenses/` — Store Expenses (`/expenses/`)
| File | Responsibility |
| --- | --- |
| `expenses/models.py` | `ExpenseCategory`, `ExpenseCounter`, `Expense` (`PaymentMethod`, `Status`). |
| `expenses/services.py` | Expense creation, voiding, and category management. |
| `expenses/views.py` | Expense list, create, detail, void, export, and category CRUD. |

### 10. `promotions/` — Discounts & Offers (`/promotions/`)
| File | Responsibility |
| --- | --- |
| `promotions/models.py` | `Promotion` and `PromotionItem` (`Kind` targeting products, categories, brands, etc.). |
| `promotions/engine.py` | Evaluates active promotions (`best_discount`, `rules_for`) used by both POS backend and POS JS client. |
| `promotions/services.py` | Parses and saves promotion item rules. |

### 11. `reports/` — Business & GST Reports (`/reports/`)
| File | Responsibility |
| --- | --- |
| `reports/registry.py` & `helpers.py` | Slug-based report registry, shared parameter parsing, pagination, and CSV streaming. |
| `reports/builders_*.py` | Modular query builders split by domain: `builders_sales.py`, `builders_stock.py`, `builders_purchase.py`, `builders_customer.py`, `builders_finance.py`. |
| `reports/gstr1.py` & `gstr3b.py` | Monthly GST filing summaries and Excel workbook exports (using `reports/assets/gstr1_template.xlsx`). |

### 12. `storeconfig/` — Store & Printer Settings (`/settings/`)
| File | Responsibility |
| --- | --- |
| `storeconfig/models.py` | Singleton `StoreSettings` (store name, GSTIN, address, cashier discount limit) and `PrintSettings` (paper width, receipt font, size, darkness). |
| `storeconfig/printing.py` | Validates and sanitizes receipt print settings updates. |
| `storeconfig/context_processors.py` | Exposes `store_name` and store/print config to every Django template. |

### 13. `backups/` — Database Backups & Verification
| File | Responsibility |
| --- | --- |
| `backups/pgtools.py` & `common.py` | Discovers PostgreSQL CLI tools (`pg_dump`/`pg_restore`), builds backup paths, verifies dumps, and writes status/SHA-256 metadata. |
| `backups/retention.py` & `status.py` | Enforces daily/weekly/monthly retention and surfaces stale-backup warnings. |
| `backups/management/commands/` | `backup_db.py` (creates & verifies backups) and `restore_check.py` (verifies backup restorability). |

### 14. `woosync/` — WooCommerce Integration (`/woo/`)
| File | Responsibility |
| --- | --- |
| `woosync/client.py` | `WooClient` wrapper around WooCommerce REST API v3 (`/wp-json/wc/v3/`) with Basic/Query auth, 1.5s request pacing, credential redaction, `WooRequestHour` tracking, and a 30-minute circuit breaker on `429`/`503`/timeouts. |
| `woosync/models.py` | `SyncState` (singleton settings, cursors, pause/dry-run, worker lease), `WooLink` (POS `Product` ↔ WooCommerce product/variation mapping), `ProductSyncJob`, `ProductSyncAttempt`, `ProductSyncConflict`, `WooVariableProduct`, `WooProductVariation`, `WebOrder`, `WebOrderItem`, `SyncRun`. |
| `woosync/products.py` | `sync_categories`, `sync_tags`, `sync_customers`, `import_products` / `sync_product_catalog`, `sync_product_from_woo`, `map_products_from_csv`, `process_product_jobs`, and `process_stock_jobs` (adaptive batching via `POST /products/batch` or `PUT`). |
| `woosync/sync.py` | `apply_order`, `reconcile_stock` (adjusts POS stock with `Source.WOOCOMMERCE` so web orders aren't echoed back), and `run_sync` orchestrator for `all`, `orders`, `customers`, `categories`, and `products`. |
| `woosync/stock_sync.py` | `enable_mapped_stock_sync`, `enqueue_stock_sync_for_products` (coalesced `pos-stock:<id>` jobs), `dispatch_product_sync`, and `run_worker_loop` (lease-protected serialized worker). |
| `woosync/signals.py` | Django signals on `Product`, `StockMovement`, and `Category` that enqueue post-commit sync jobs (skipping `_sync_origin == "woocommerce"` and `Source.WOOCOMMERCE`). |
| `woosync/views.py` & `urls.py` | Website Sync dashboard (`home`), component sync triggers (`sync_component` for `products`, `categories`, `customers`, `orders`), `products` mapping/review/conflict resolution UI, `preview`, `log`, `orders`/`order_detail`/`order_recheck`, and signed `product_webhook`. |
| `woosync/management/commands/` | `process_woo_jobs.py` (continuous/one-shot worker) and `sync_woo.py` (scheduled order sync). |

---

## Key Frontend & Automation Files

- **Master Layout:** `templates/base.html` + `static/css/app.css` + `static/js/app.js`
- **POS Screen:** `templates/pos/screen.html` + `static/js/pos.js`, `static/js/pos_billing.js`, `static/js/pos-extras.js`, `static/js/pos-done.js` + `static/css/pos.css`
- **Receipts & Invoices:** `templates/pos/receipt.html`, `templates/pos/invoice.html` + `static/css/bill.css`
- **Inventory & Quick Stock Edit:** `templates/inventory/stock_list.html`, `templates/inventory/product_list.html` + `static/css/inventory.css`, `static/css/inventory-responsive.css`, `static/css/products.css` + `static/js/inventory-responsive.js`
- **Windows Task Scheduler Scripts:**
  - `scripts/backup.ps1`, `scripts/register_backup_task.ps1`
  - `static/js/run_woo_worker.ps1`, `static/js/register_woo_worker.ps1`, `static/js/sync_woo.ps1`, `static/js/register_sync_task.ps1`
