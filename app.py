"""Flask POS Application - Point of Sale System."""

import logging
import os
from datetime import date
from functools import wraps
from logging.handlers import RotatingFileHandler
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

from flask import (
    Flask, render_template, request, redirect, url_for,
    flash, jsonify, Response,
)
from flask_login import (
    LoginManager, UserMixin, login_user, logout_user,
    login_required, current_user,
)
from werkzeug.security import generate_password_hash, check_password_hash

import db as excel_db
import tenant
import pdf_export

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", os.urandom(24).hex())

# Configuration
TAX_RATE = float(os.environ.get("TAX_RATE", "0.0"))
LOW_STOCK_THRESHOLD = int(os.environ.get("LOW_STOCK_THRESHOLD", "10"))
EXPIRY_WARNING_DAYS = int(os.environ.get("EXPIRY_WARNING_DAYS", "30"))
BUSINESS_NAME = os.environ.get("BUSINESS_NAME", "My Pharmacy")
BUSINESS_ADDRESS = os.environ.get("BUSINESS_ADDRESS", "123 Main Street")
BUSINESS_PHONE = os.environ.get("BUSINESS_PHONE", "+1 000 000 0000")
CURRENCY = os.environ.get("CURRENCY", "USD")
RECEIPT_FOOTER = os.environ.get("RECEIPT_FOOTER", "")

excel_db.init_workbook()

# ── Error logging ────────────────────────────────────────────────────
# Durable record of every unhandled 500, independent of journald retention --
# a `journalctl -u pos` traceback can scroll out of the journal by the time
# anyone goes looking for it. Must never be able to crash the app: a
# directory-creation permission problem here previously took the whole
# service down at import time (every gunicorn worker failed to boot), so
# this tries a couple of locations and, failing that, just does without --
# it never lets a filesystem/permission issue stop the app from starting.
def _setup_error_log_handler():
    for candidate in (Path(__file__).parent / "logs", Path("/tmp/pos_app_logs")):
        try:
            candidate.mkdir(exist_ok=True, parents=True)
            handler = RotatingFileHandler(
                candidate / "app_errors.log", maxBytes=2_000_000, backupCount=5,
            )
            handler.setLevel(logging.ERROR)
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            return handler
        except OSError:
            continue
    return None


_error_file_handler = _setup_error_log_handler()
if _error_file_handler is not None:
    app.logger.addHandler(_error_file_handler)
else:
    app.logger.warning("Could not set up a writable error log file (tried app dir and /tmp); "
                       "falling back to default logging only.")
app.logger.setLevel(logging.INFO)


@app.errorhandler(500)
def handle_500(e):
    """Log the full traceback with request context, then show a plain, DB-free
    page instead of Flask's bare 'Internal Server Error' -- this must not
    itself touch the database (that may be exactly why we're here) or extend
    base.html (its nav depends on current_user, which can re-trigger the same
    DB failure)."""
    try:
        who = current_user.username if current_user.is_authenticated else "anonymous"
    except Exception:
        who = "unknown"
    app.logger.error(
        "Unhandled exception on %s %s (user=%s)",
        request.method, request.path, who, exc_info=True,
    )
    try:
        return render_template("error_500.html", business_name=BUSINESS_NAME), 500
    except Exception:
        return "Something went wrong on our end. Please try again in a moment.", 500


# ── Auth ──────────────────────────────────────────────────────────────

login_manager = LoginManager(app)
login_manager.login_view = "login"


class User(UserMixin):
    def __init__(self, data):
        self.id = str(data["user_id"])
        self.username = data["username"]
        self.role = data["role"]
        tid = data.get("tenant_id")
        self.tenant_id = int(tid) if tid not in (None, "") else None
        self._is_active = bool(data.get("is_active", True))

    @property
    def is_active(self):
        return self._is_active

    @property
    def is_super_admin(self):
        return self.role == "super_admin"


@login_manager.user_loader
def load_user(user_id):
    u = excel_db.get_user_by_id(int(user_id))
    return User(u) if u else None


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.is_authenticated or current_user.role not in ("admin", "super_admin"):
            flash("Admin access required.", "danger")
            return redirect(url_for("dashboard"))
        return f(*args, **kwargs)
    return decorated


def super_admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_super_admin:
            flash("Platform admin access required.", "danger")
            return redirect(url_for("dashboard"))
        return f(*args, **kwargs)
    return decorated


def _user_in_my_tenant(user_id):
    """True if the target user belongs to the current admin's business."""
    target = excel_db.get_user_by_id(user_id)
    tid = target.get("tenant_id") if target else None
    tid = int(tid) if tid not in (None, "") else None
    return target is not None and tid == current_user.tenant_id


_PUBLIC_ENDPOINTS = {"login", "setup", "static"}
# Endpoints a super-admin (no tenant) is allowed to use.
_SUPERADMIN_ENDPOINTS = {"accounts", "account_create", "account_toggle",
                         "account_add_user", "account_reset_password", "logout"}


@app.before_request
def auth_gate():
    if request.endpoint in _PUBLIC_ENDPOINTS:
        return
    if not excel_db.has_any_super_admin():
        return redirect(url_for("setup"))
    if not current_user.is_authenticated:
        return redirect(url_for("login"))
    # Scope every downstream data call to this user's tenant.
    tenant.set_current_tenant(current_user.tenant_id)
    # Super-admin has no shop data — confine them to platform screens.
    if current_user.is_super_admin:
        if request.endpoint not in _SUPERADMIN_ENDPOINTS:
            return redirect(url_for("accounts"))
    elif current_user.tenant_id is None:
        # A non-super-admin with no tenant is misconfigured; block.
        logout_user()
        flash("Your account is not linked to a business. Contact the administrator.", "danger")
        return redirect(url_for("login"))


@app.route("/setup", methods=["GET", "POST"])
def setup():
    """First-run: create the platform super-admin (who then provisions accounts)."""
    if excel_db.has_any_super_admin():
        return redirect(url_for("login"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")
        if not username or not password:
            flash("Username and password are required.", "danger")
            return render_template("setup.html")
        if password != confirm:
            flash("Passwords do not match.", "danger")
            return render_template("setup.html")
        if len(password) < 6:
            flash("Password must be at least 6 characters.", "danger")
            return render_template("setup.html")
        uid = excel_db.add_user(username, generate_password_hash(password),
                                role="super_admin", tenant_id=None)
        u = excel_db.get_user_by_id(uid)
        login_user(User(u))
        flash(f"Welcome, {username}! You are the platform admin. Create a business to begin.",
              "success")
        return redirect(url_for("accounts"))
    return render_template("setup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        u = excel_db.get_user_by_username(username)
        if u and u.get("is_active") and check_password_hash(u["password_hash"], password):
            user = User(u)
            login_user(user)
            if user.is_super_admin:
                return redirect(url_for("accounts"))
            return redirect(request.args.get("next") or url_for("dashboard"))
        flash("Invalid username or password.", "danger")
    return render_template("login.html")


@app.route("/logout")
def logout():
    logout_user()
    return redirect(url_for("login"))


# ── Platform: business accounts (super-admin only) ───────────────────

@app.route("/accounts")
@login_required
@super_admin_required
def accounts():
    tenants = excel_db.get_all_tenants()
    for t in tenants:
        t["users"] = excel_db.get_all_users(tenant_id=t["tenant_id"])
    return render_template("accounts.html", tenants=tenants)


@app.route("/accounts/create", methods=["POST"])
@login_required
@super_admin_required
def account_create():
    name = request.form.get("name", "").strip()
    admin_user = request.form.get("admin_username", "").strip()
    admin_pass = request.form.get("admin_password", "")
    if not name or not admin_user or not admin_pass:
        flash("Business name, admin username and password are all required.", "danger")
        return redirect(url_for("accounts"))
    if len(admin_pass) < 6:
        flash("Admin password must be at least 6 characters.", "danger")
        return redirect(url_for("accounts"))
    if excel_db.get_user_by_username(admin_user):
        flash("That admin username is already taken.", "danger")
        return redirect(url_for("accounts"))

    tid = excel_db.create_tenant(name)
    # Initialise the new business's data store and seed its own chart of accounts.
    tenant.set_current_tenant(tid)
    try:
        excel_db.init_workbook()
        excel_db.seed_chart_of_accounts()
    finally:
        tenant.set_current_tenant(current_user.tenant_id)
    excel_db.add_user(admin_user, generate_password_hash(admin_pass),
                      role="admin", tenant_id=tid)
    flash(f"Business '{name}' created with admin login '{admin_user}'.", "success")
    return redirect(url_for("accounts"))


@app.route("/accounts/<int:tenant_id>/toggle", methods=["POST"])
@login_required
@super_admin_required
def account_toggle(tenant_id):
    t = excel_db.get_tenant(tenant_id)
    if t:
        excel_db.set_tenant_active(tenant_id, not t["is_active"])
        flash(f"Business '{t['name']}' {'disabled' if t['is_active'] else 'enabled'}.", "success")
    return redirect(url_for("accounts"))


@app.route("/accounts/<int:tenant_id>/add-user", methods=["POST"])
@login_required
@super_admin_required
def account_add_user(tenant_id):
    t = excel_db.get_tenant(tenant_id)
    if not t:
        flash("Business not found.", "danger")
        return redirect(url_for("accounts"))
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    role = request.form.get("role", "admin")
    role = role if role in ("admin", "staff") else "admin"
    if not username or len(password) < 6:
        flash("Username and a password of at least 6 characters are required.", "danger")
        return redirect(url_for("accounts"))
    if excel_db.get_user_by_username(username):
        flash("That username is already taken.", "danger")
        return redirect(url_for("accounts"))
    excel_db.add_user(username, generate_password_hash(password), role=role, tenant_id=tenant_id)
    flash(f"Login '{username}' added to {t['name']}.", "success")
    return redirect(url_for("accounts"))


@app.route("/accounts/users/<int:user_id>/reset-password", methods=["POST"])
@login_required
@super_admin_required
def account_reset_password(user_id):
    target = excel_db.get_user_by_id(user_id)
    if not target or target.get("role") == "super_admin":
        flash("User not found.", "danger")
        return redirect(url_for("accounts"))
    password = request.form.get("password", "")
    if len(password) < 6:
        flash("Password must be at least 6 characters.", "danger")
        return redirect(url_for("accounts"))
    excel_db.update_user_password(user_id, generate_password_hash(password))
    flash(f"Password reset for '{target['username']}'.", "success")
    return redirect(url_for("accounts"))


@app.route("/users")
@login_required
@admin_required
def users_list():
    users = excel_db.get_all_users(tenant_id=current_user.tenant_id)
    return render_template("users.html", users=users)


@app.route("/users/add", methods=["POST"])
@login_required
@admin_required
def user_add():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    role = request.form.get("role", "staff")
    if not username or not password:
        flash("Username and password are required.", "danger")
        return redirect(url_for("users_list"))
    if len(password) < 6:
        flash("Password must be at least 6 characters.", "danger")
        return redirect(url_for("users_list"))
    if excel_db.get_user_by_username(username):
        flash("Username already exists.", "danger")
        return redirect(url_for("users_list"))
    role = role if role in ("admin", "staff") else "staff"
    excel_db.add_user(username, generate_password_hash(password), role=role,
                      tenant_id=current_user.tenant_id)
    flash(f"User '{username}' added.", "success")
    return redirect(url_for("users_list"))


@app.route("/users/<int:user_id>/password", methods=["POST"])
@login_required
@admin_required
def user_change_password(user_id):
    if not _user_in_my_tenant(user_id):
        flash("User not found.", "danger")
        return redirect(url_for("users_list"))
    password = request.form.get("password", "")
    if len(password) < 6:
        flash("Password must be at least 6 characters.", "danger")
        return redirect(url_for("users_list"))
    excel_db.update_user_password(user_id, generate_password_hash(password))
    flash("Password updated.", "success")
    return redirect(url_for("users_list"))


@app.route("/users/<int:user_id>/role", methods=["POST"])
@login_required
@admin_required
def user_change_role(user_id):
    if not _user_in_my_tenant(user_id):
        flash("User not found.", "danger")
        return redirect(url_for("users_list"))
    if str(user_id) == current_user.id:
        flash("Cannot change your own role.", "danger")
        return redirect(url_for("users_list"))
    role = request.form.get("role", "staff")
    role = role if role in ("admin", "staff") else "staff"
    excel_db.set_user_role(user_id, role)
    flash("Role updated.", "success")
    return redirect(url_for("users_list"))


@app.route("/users/<int:user_id>/toggle", methods=["POST"])
@login_required
@admin_required
def user_toggle(user_id):
    if not _user_in_my_tenant(user_id):
        flash("User not found.", "danger")
        return redirect(url_for("users_list"))
    if str(user_id) == current_user.id:
        flash("Cannot deactivate your own account.", "danger")
        return redirect(url_for("users_list"))
    excel_db.toggle_user_active(user_id)
    return redirect(url_for("users_list"))


@app.route("/users/<int:user_id>/delete", methods=["POST"])
@login_required
@admin_required
def user_delete(user_id):
    if not _user_in_my_tenant(user_id):
        flash("User not found.", "danger")
        return redirect(url_for("users_list"))
    if str(user_id) == current_user.id:
        flash("Cannot delete your own account.", "danger")
        return redirect(url_for("users_list"))
    excel_db.delete_user(user_id)
    flash("User deleted.", "success")
    return redirect(url_for("users_list"))


# ── Globals ───────────────────────────────────────────────────────────

@app.context_processor
def inject_globals():
    return {
        "business_name": BUSINESS_NAME,
        "currency": CURRENCY,
        "today": date.today(),
    }


# ── Dashboard ────────────────────────────────────────────────────────

@app.route("/")
@login_required
def dashboard():
    products = excel_db.get_all_products()
    low_stock = excel_db.get_low_stock_products(LOW_STOCK_THRESHOLD)
    expiring = excel_db.get_expiry_products(EXPIRY_WARNING_DAYS)
    sales_count, sales_total = excel_db.get_today_sales()
    balances = excel_db.get_all_credit_balances()
    credit_outstanding = round(sum(b["balance"] for b in balances if b["balance"] > 0), 2)
    credit_customers = sum(1 for b in balances if b["balance"] > 0)
    return render_template("dashboard.html",
                           total_products=len(products),
                           low_stock_count=len(low_stock),
                           expiring_count=len(expiring),
                           sales_count=sales_count,
                           sales_total=sales_total,
                           credit_outstanding=credit_outstanding,
                           credit_customers=credit_customers)


# ── Products ─────────────────────────────────────────────────────────

@app.route("/products")
@login_required
def products():
    all_products = excel_db.get_all_products()
    return render_template("products.html",
                           products=all_products,
                           threshold=LOW_STOCK_THRESHOLD)


@app.route("/products/add", methods=["GET", "POST"])
@login_required
def product_add():
    if request.method == "POST":
        data = {
            "name": request.form["name"],
            "purchase_price": request.form["purchase_price"],
            "counter_price": request.form["counter_price"],
            "retail_price": request.form.get("retail_price", "0"),
            "quantity": request.form["quantity"],
            "barcode": request.form.get("barcode", ""),
            "expiry_date": request.form.get("expiry_date", ""),
            "category": request.form.get("category", ""),
        }
        excel_db.add_product(data)
        flash("Product added successfully!", "success")
        return redirect(url_for("products"))
    categories = sorted(set(
        p["category"] for p in excel_db.get_all_products()
        if p.get("category")
    ))
    return render_template("product_form.html",
                           product=None, categories=categories)


@app.route("/products/<int:product_id>/edit", methods=["GET", "POST"])
@login_required
def product_edit(product_id):
    product = excel_db.get_product(product_id)
    if not product:
        flash("Product not found.", "danger")
        return redirect(url_for("products"))
    if request.method == "POST":
        data = {
            "name": request.form["name"],
            "purchase_price": request.form["purchase_price"],
            "counter_price": request.form["counter_price"],
            "retail_price": request.form.get("retail_price", "0"),
            "quantity": request.form["quantity"],
            "barcode": request.form.get("barcode", ""),
            "expiry_date": request.form.get("expiry_date", ""),
            "category": request.form.get("category", ""),
        }
        excel_db.update_product(product_id, data)
        flash("Product updated successfully!", "success")
        return redirect(url_for("products"))
    categories = sorted(set(
        p["category"] for p in excel_db.get_all_products()
        if p.get("category")
    ))
    has_batches = bool(excel_db.get_product_batches(product_id=product_id))
    return render_template("product_form.html",
                           product=product, categories=categories, has_batches=has_batches)


@app.route("/products/<int:product_id>/delete", methods=["POST"])
@login_required
def product_delete(product_id):
    excel_db.delete_product(product_id)
    flash("Product deleted.", "success")
    return redirect(url_for("products"))


@app.route("/products/<int:product_id>")
@login_required
def product_detail(product_id):
    product = excel_db.get_product(product_id)
    if not product:
        flash("Product not found.", "danger")
        return redirect(url_for("products"))
    smap = excel_db.supplier_lookup()
    batches = excel_db.get_product_batches(product_id)
    for b in batches:
        supplier = smap.get(int(b["supplier_id"])) if b.get("supplier_id") else None
        b["supplier_name"] = supplier["name"] if supplier else None
    batches.sort(key=lambda b: b["received_at"].isoformat() if b.get("received_at") else "", reverse=True)
    adjustments = excel_db.get_stock_adjustments(product_id)
    return render_template("product_detail.html", product=product, batches=batches,
                           adjustments=adjustments,
                           adjust_reasons=excel_db.STOCK_ADJUST_REASONS,
                           add_reasons=excel_db.STOCK_ADD_REASONS)


@app.route("/products/<int:product_id>/stock/add", methods=["POST"])
@login_required
@admin_required
def stock_add(product_id):
    """Add stock that didn't come through a purchase. Admin only; logged with the username."""
    if not excel_db.get_product(product_id):
        flash("Product not found.", "danger")
        return redirect(url_for("products"))
    try:
        res = excel_db.add_batch_stock(
            product_id, request.form.get("qty", ""), request.form.get("unit_cost", ""),
            request.form.get("reason", ""), note=request.form.get("note", ""),
            expiry_date=request.form.get("expiry_date", ""), added_by=current_user.username)
    except ValueError as e:
        flash(str(e), "danger")
        return redirect(url_for("product_detail", product_id=product_id))
    app.logger.info("stock add: user=%s product=%s qty=%s cost=%s reason=%s",
                    current_user.username, product_id, request.form.get("qty"),
                    request.form.get("unit_cost"), request.form.get("reason"))
    msg = "Stock added in a new batch."
    if res["journal_entry_id"]:
        msg += f" {res['total_value']:,.2f} added to Inventory in the books."
    else:
        msg += " Cost was 0, so nothing was booked."
    flash(msg, "success")
    return redirect(url_for("product_detail", product_id=product_id))


@app.route("/products/<int:product_id>/batches/<int:batch_id>/adjust", methods=["POST"])
@login_required
def batch_adjust(product_id, batch_id):
    """Remove stock from a batch. Every removal is logged with the username."""
    product = excel_db.get_product(product_id)
    batch = next((b for b in excel_db.get_product_batches(product_id)
                  if int(b["batch_id"]) == batch_id), None)
    if not product or not batch:
        flash("Batch not found.", "danger")
        return redirect(url_for("product_detail", product_id=product_id))
    if request.form.get("remove_all") == "1":
        qty = int(batch.get("qty_remaining") or 0)
    else:
        qty = request.form.get("qty", "")
    try:
        res = excel_db.adjust_batch_stock(
            batch_id, qty, request.form.get("reason", ""),
            note=request.form.get("note", ""), adjusted_by=current_user.username)
    except ValueError as e:
        flash(str(e), "danger")
        return redirect(url_for("product_detail", product_id=product_id))
    app.logger.info("stock adjust: user=%s product=%s batch=%s qty=%s reason=%s",
                    current_user.username, product_id, batch_id, qty, request.form.get("reason"))
    msg = f"Removed stock from batch {batch.get('batch_number') or batch_id}."
    if res["batch_deleted"]:
        msg += " The empty batch was deleted."
    if res["journal_entry_id"]:
        msg += f" Written off {res['total_value']:,.2f} in the books."
    flash(msg, "success")
    return redirect(url_for("product_detail", product_id=product_id))


# ── Reports ──────────────────────────────────────────────────────────

@app.route("/stock-report")
@login_required
def stock_report():
    products = excel_db.get_all_products()
    products.sort(key=lambda p: int(p["quantity"]))
    return render_template("stock_report.html",
                           products=products,
                           threshold=LOW_STOCK_THRESHOLD)


@app.route("/expiry-report")
@login_required
def expiry_report():
    products = excel_db.get_expiry_products(EXPIRY_WARNING_DAYS)
    return render_template("expiry_report.html", products=products)


@app.route("/batches")
@login_required
def batches_report():
    pmap = {p["product_id"]: p for p in excel_db.get_all_products()}
    smap = excel_db.supplier_lookup()
    all_batches = excel_db.get_product_batches()
    for b in all_batches:
        product = pmap.get(b.get("product_id"))
        b["product_name"] = product["name"] if product else f"#{b.get('product_id')}"
        supplier = smap.get(int(b["supplier_id"])) if b.get("supplier_id") else None
        b["supplier_name"] = supplier["name"] if supplier else None
    all_batches.sort(key=lambda b: (b["product_name"] or "", str(b["received_at"] or "")))
    active_count = sum(1 for b in all_batches if float(b.get("qty_remaining") or 0) > 0)
    return render_template("batches_report.html", batches=all_batches, active_count=active_count)


# ── Invoices ─────────────────────────────────────────────────────────

def _attach_customer(invoice, cmap):
    cid = excel_db.normalize_customer_id(invoice.get("customer_id"))
    invoice["customer"] = cmap.get(cid) if cid is not None else None


def _compute_invoice_payment_status(ledger_entries):
    """FIFO-allocate a customer's credit-ledger payments against their credit-sale
    debts (oldest debt first -- standard accounts-receivable practice) to work out,
    for display only, how much of each specific invoice has actually been paid off.
    Ledger payments are recorded against the customer's running balance, not any
    one invoice (add_ledger_payment always writes invoice_id=None) -- this doesn't
    change that; it's a read-time allocation so the UI can show real status instead
    of the invoice's original (and permanently frozen) payment_method.
    Returns {invoice_id: {"status": "paid"|"partial"|"unpaid", "paid": float, "owed": float}}."""
    by_customer = {}
    for e in ledger_entries:
        cid = excel_db.normalize_customer_id(e.get("customer_id"))
        if cid is None:
            continue
        by_customer.setdefault(cid, []).append(e)

    result = {}
    for cid, entries in by_customer.items():
        debts = sorted(
            (e for e in entries if e.get("type") == "debit" and e.get("invoice_id") is not None),
            key=lambda x: x["entry_id"],
        )
        pool = sum(float(e["amount"] or 0) for e in entries if e.get("type") == "credit")
        for d in debts:
            iid = int(d["invoice_id"])
            owed = float(d["amount"] or 0)
            paid = max(0.0, min(pool, owed))
            pool -= paid
            if paid <= 0.004:
                status = "unpaid"
            elif paid >= owed - 0.005:
                status = "paid"
            else:
                status = "partial"
            result[iid] = {"status": status, "paid": round(paid, 2), "owed": round(owed, 2)}
    return result


def _pdf_response(pdf_bytes, filename):
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/invoices")
@login_required
def invoices():
    today = date.today()
    start_str = request.args.get("start", today.replace(day=1).isoformat())
    end_str = request.args.get("end", today.isoformat())
    try:
        start_date = date.fromisoformat(start_str)
        end_date = date.fromisoformat(end_str)
    except ValueError:
        start_date = today.replace(day=1)
        end_date = today
    cmap = excel_db.customer_lookup()
    payment_status = _compute_invoice_payment_status(excel_db.get_credit_ledger())
    all_invoices = []
    for inv in excel_db.get_all_invoices(start_date=start_date, end_date=end_date):
        inv = dict(inv)
        _attach_customer(inv, cmap)
        if inv.get("payment_method") == "Credit":
            inv["credit_status"] = payment_status.get(
                int(inv["invoice_id"]),
                {"status": "unpaid", "paid": 0.0, "owed": float(inv["total"] or 0)},
            )
        all_invoices.append(inv)
    return render_template("invoices.html", invoices=all_invoices,
                           start_date=start_date, end_date=end_date)


@app.route("/invoices/product-search")
@login_required
def invoice_product_search():
    today = date.today()
    start_str = request.args.get("start", today.replace(day=1).isoformat())
    end_str = request.args.get("end", today.isoformat())
    product_query = request.args.get("product", "").strip()
    try:
        start_date = date.fromisoformat(start_str)
        end_date = date.fromisoformat(end_str)
    except ValueError:
        start_date = today.replace(day=1)
        end_date = today
    rows = []
    totals = {"qty": 0, "revenue": 0.0, "invoice_ids": set()}
    if product_query:
        rows = excel_db.search_product_sales(product_query, start_date, end_date)
        for r in rows:
            totals["qty"] += int(r.get("quantity") or 0)
            totals["revenue"] += float(r.get("line_total") or 0)
            totals["invoice_ids"].add(r["invoice_id"])
    totals["revenue"] = round(totals["revenue"], 2)
    totals["invoice_count"] = len(totals["invoice_ids"])
    products = excel_db.get_all_products()
    return render_template("invoice_product_search.html",
                           rows=rows, totals=totals,
                           start_date=start_date, end_date=end_date,
                           product_query=product_query, products=products)


@app.route("/invoices/create", methods=["GET", "POST"])
@login_required
def invoice_create():
    if request.method == "POST":
        data = request.get_json()
        items = data.get("items", [])
        payment_method = data.get("payment_method", "Cash")
        if not items:
            return jsonify({"error": "No items in invoice"}), 400
        try:
            invoice_id = excel_db.create_invoice(
                items, TAX_RATE, payment_method,
                customer_id=data.get("customer_id"),
                delivery_charges=float(data.get("delivery_charges") or 0),
            )
            quotation_id = data.get("quotation_id")
            if quotation_id:
                try:
                    excel_db.mark_quotation_converted(quotation_id, invoice_id)
                except Exception:
                    pass  # sale already went through; the link-back is best-effort
            return jsonify({"invoice_id": invoice_id})
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

    products = excel_db.get_all_products()
    products = [p for p in products if int(p["quantity"]) > 0]

    prefill_cart = None
    prefill_warnings = []
    prefill_customer = None
    prefill_quotation_id = None
    from_quotation_id = request.args.get("from_quotation")
    if from_quotation_id:
        quotation = excel_db.get_quotation(from_quotation_id)
        if not quotation:
            flash("Quotation not found.", "danger")
        elif quotation.get("status") == "converted":
            flash("This quotation was already converted to a sale.", "warning")
        else:
            cart = []
            for it in excel_db.get_quotation_items(from_quotation_id):
                if it.get("manual"):
                    prefill_warnings.append(
                        f"\"{it['product_name']}\" was a custom item on the quotation and "
                        "can't be sold directly — add it to the cart manually if still needed.")
                    continue
                pid = it.get("product_id")
                product = excel_db.get_product(pid) if pid else None
                if not product:
                    prefill_warnings.append(f"\"{it['product_name']}\" no longer exists in the catalog and was left out.")
                    continue
                current_stock = int(product["quantity"] or 0)
                if current_stock <= 0:
                    prefill_warnings.append(f"\"{product['name']}\" is out of stock and was left out.")
                    continue

                qty = int(it["quantity"])
                if qty > current_stock:
                    prefill_warnings.append(
                        f"\"{product['name']}\": quoted qty {qty} reduced to {current_stock} (available stock).")
                    qty = current_stock

                batch_id = it.get("batch_id")
                batch_label = None
                if batch_id:
                    batches = excel_db.get_product_batches(product_id=pid, active_only=True)
                    match = next((b for b in batches
                                  if int(b["batch_id"]) == int(batch_id) and int(b["qty_remaining"] or 0) >= qty), None)
                    if match:
                        exp = f", exp {match['expiry_date']}" if match.get("expiry_date") else ""
                        batch_label = f"{match.get('batch_number') or ('#' + str(match['batch_id']))} — qty {match['qty_remaining']}{exp}"
                    else:
                        batch_id = None
                        prefill_warnings.append(
                            f"\"{product['name']}\": original batch no longer available — will auto-pick a batch at sale time.")

                unit_price = float(it["unit_price"])
                discount_total_item = float(it.get("discount_amount") or 0)
                discount_per_unit = round(discount_total_item / qty, 2) if qty else 0
                purchase_price = float(product["purchase_price"] or 0)
                if unit_price - discount_per_unit < purchase_price:
                    prefill_warnings.append(
                        f"\"{product['name']}\": quoted price is now below cost — adjust it before completing the sale.")

                cart.append({
                    "product_id": pid,
                    "product_name": product["name"],
                    "list_counter": float(product["counter_price"] or 0),
                    "unit_price": unit_price,
                    "purchase_price": purchase_price,
                    "mrp": float(product.get("retail_price") or 0),
                    "quantity": qty,
                    "discount_per_unit": discount_per_unit,
                    "discount_total": round(discount_per_unit * qty, 2),
                    "line_total": round((unit_price - discount_per_unit) * qty, 2),
                    "max_stock": current_stock,
                    "batch_id": batch_id,
                    "batch_label": batch_label,
                })
            if cart:
                prefill_cart = cart
                prefill_quotation_id = int(from_quotation_id)
                cid = excel_db.normalize_customer_id(quotation.get("customer_id"))
                if cid is not None:
                    c = excel_db.customer_lookup().get(cid)
                    if c:
                        prefill_customer = {
                            "customer_id": c["customer_id"],
                            "name": c["name"],
                            "phone": c.get("phone") or "",
                            "email": c.get("email") or "",
                        }

    import json as _json
    return render_template("invoice_create.html",
                           products=products, tax_rate=TAX_RATE,
                           prefill_cart_json=_json.dumps(prefill_cart) if prefill_cart else None,
                           prefill_warnings=prefill_warnings,
                           prefill_customer_json=_json.dumps(prefill_customer) if prefill_customer else None,
                           prefill_quotation_id=prefill_quotation_id)


@app.route("/invoices/<int:invoice_id>")
@login_required
def invoice_detail(invoice_id):
    invoice = excel_db.get_invoice(invoice_id)
    if not invoice:
        flash("Invoice not found.", "danger")
        return redirect(url_for("invoices"))
    invoice = dict(invoice)
    cmap = excel_db.customer_lookup()
    _attach_customer(invoice, cmap)
    if invoice.get("payment_method") == "Credit":
        cid = excel_db.normalize_customer_id(invoice.get("customer_id"))
        ledger_entries = excel_db.get_credit_ledger(customer_id=cid) if cid is not None else []
        payment_status = _compute_invoice_payment_status(ledger_entries)
        invoice["credit_status"] = payment_status.get(
            int(invoice["invoice_id"]),
            {"status": "unpaid", "paid": 0.0, "owed": float(invoice["total"] or 0)},
        )
    items = excel_db.get_invoice_items(invoice_id)
    batch_labels = {b["batch_id"]: b["batch_number"] for b in excel_db.get_product_batches()}
    for it in items:
        it["batch_number"] = batch_labels.get(it.get("batch_id"))
    return render_template("invoice_detail.html",
                           invoice=invoice, items=items)


@app.route("/invoices/<int:invoice_id>/delete", methods=["POST"])
@login_required
def invoice_delete(invoice_id):
    password = request.form.get("password", "").strip()
    reason = request.form.get("reason", "").strip()
    u = excel_db.get_user_by_username(current_user.username)
    if not u or not check_password_hash(u["password_hash"], password):
        flash("Incorrect password. Receipt not deleted.", "danger")
        return redirect(url_for("invoice_detail", invoice_id=invoice_id))
    try:
        excel_db.delete_invoice(invoice_id, current_user.username, reason)
        flash(f"Receipt #{invoice_id} deleted and stock reversed.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(url_for("invoices"))


@app.route("/invoices/deleted")
@login_required
def deleted_invoices():
    invoices = excel_db.get_deleted_invoices()
    cmap = excel_db.customer_lookup()
    for inv in invoices:
        _attach_customer(inv, cmap)
    return render_template("deleted_invoices.html", invoices=invoices)


@app.route("/quotation/preview", methods=["POST"])
@login_required
def quotation_preview():
    import json
    raw = request.form.get("data") or ""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return "Invalid quotation data.", 400

    cart_items = data.get("items", [])
    if not cart_items:
        return "No items in quotation.", 400

    customer = None
    cid = excel_db.normalize_customer_id(data.get("customer_id"))
    if cid is not None:
        cmap = excel_db.customer_lookup()
        customer = cmap.get(cid)

    line_items = []
    subtotal = 0.0
    discount_total = 0.0

    for item in cart_items:
        qty = int(item["quantity"])
        discount_per_unit = float(item.get("discount_amount", 0))
        manual = bool(item.get("manual"))
        pid = None
        batch_id = None
        if manual:
            name = (item.get("product_name") or "").strip()
            if not name:
                return "Custom item needs a description.", 400
            unit_price = float(item.get("unit_price") or 0)
        else:
            pid = int(item["product_id"])
            product = excel_db.get_product(pid)
            if not product:
                return f"Product {pid} not found.", 400
            name = product["name"]
            unit_price = float(item.get("unit_price") or product["counter_price"])
            batch_id = item.get("batch_id")
        if qty <= 0:
            return "Invalid quantity.", 400
        if unit_price < 0:
            return "Invalid price.", 400
        line_discount = discount_per_unit * qty
        line_total = (unit_price - discount_per_unit) * qty
        line_items.append({
            "product_id": pid,
            "product_name": name,
            "manual": manual,
            "batch_id": batch_id,
            "quantity": qty,
            "counter_price": unit_price,
            "discount_amount": line_discount,
            "line_total": round(line_total, 2),
        })
        subtotal += unit_price * qty
        discount_total += line_discount

    delivery_charges = float(data.get("delivery_charges") or 0)
    net = subtotal - discount_total
    tax_amount = round(net * TAX_RATE, 2)
    total = round(net + tax_amount + delivery_charges, 2)

    quotation_id = excel_db.save_quotation(
        items=[{**li, "unit_price": li["counter_price"]} for li in line_items],
        subtotal=subtotal,
        discount_total=discount_total,
        tax_rate=TAX_RATE,
        tax_amount=tax_amount,
        delivery_charges=delivery_charges,
        total=total,
        customer_id=cid,
        created_by=current_user.username,
    )

    from datetime import datetime as _dt
    return render_template(
        "quotation_receipt.html",
        items=line_items,
        quotation_id=quotation_id,
        subtotal=round(subtotal, 2),
        delivery_charges=round(delivery_charges, 2),
        discount_total=round(discount_total, 2),
        tax_rate=TAX_RATE,
        tax_amount=tax_amount,
        total=total,
        customer=customer,
        generated_at=_dt.now(),
        business_name=BUSINESS_NAME,
        business_address=BUSINESS_ADDRESS,
        business_phone=BUSINESS_PHONE,
        receipt_footer=RECEIPT_FOOTER,
    )


@app.route("/quotations")
@login_required
def quotations():
    start_str = request.args.get("start", "").strip()
    end_str = request.args.get("end", "").strip()
    start_date = end_date = None
    try:
        if start_str:
            start_date = date.fromisoformat(start_str)
        if end_str:
            end_date = date.fromisoformat(end_str)
    except ValueError:
        start_date = end_date = None
    rows = excel_db.get_all_quotations(start_date=start_date, end_date=end_date)
    cmap = excel_db.customer_lookup()
    for q in rows:
        cid = excel_db.normalize_customer_id(q.get("customer_id"))
        q["customer"] = cmap.get(cid) if cid is not None else None
    return render_template("quotations.html", quotations=rows,
                           start_date=start_date, end_date=end_date)


def _quotation_view_data(quotation_id):
    quotation = excel_db.get_quotation(quotation_id)
    if not quotation:
        return None, None, None
    items = excel_db.get_quotation_items(quotation_id)
    line_items = [{
        "product_id": it.get("product_id"),
        "product_name": it["product_name"],
        "manual": bool(it.get("manual")),
        "batch_id": it.get("batch_id"),
        "quantity": int(it["quantity"]),
        "counter_price": float(it["unit_price"]),
        "discount_amount": float(it["discount_amount"] or 0),
        "line_total": float(it["line_total"]),
    } for it in items]
    customer = None
    cid = excel_db.normalize_customer_id(quotation.get("customer_id"))
    if cid is not None:
        cmap = excel_db.customer_lookup()
        customer = cmap.get(cid)
    return quotation, line_items, customer


@app.route("/quotations/<int:quotation_id>")
@login_required
def quotation_view(quotation_id):
    quotation, line_items, customer = _quotation_view_data(quotation_id)
    if quotation is None:
        flash("Quotation not found.", "danger")
        return redirect(url_for("quotations"))
    return render_template(
        "quotation_receipt.html",
        items=line_items,
        quotation_id=quotation["quotation_id"],
        subtotal=float(quotation["subtotal"]),
        delivery_charges=float(quotation.get("delivery_charges") or 0),
        discount_total=float(quotation["discount_total"]),
        tax_rate=float(quotation["tax_rate"] or 0),
        tax_amount=float(quotation["tax_amount"]),
        total=float(quotation["total"]),
        customer=customer,
        generated_at=quotation["created_at"],
        business_name=BUSINESS_NAME,
        business_address=BUSINESS_ADDRESS,
        business_phone=BUSINESS_PHONE,
        receipt_footer=RECEIPT_FOOTER,
    )


@app.route("/quotations/<int:quotation_id>/pdf")
@login_required
def quotation_pdf(quotation_id):
    quotation, line_items, customer = _quotation_view_data(quotation_id)
    if quotation is None:
        flash("Quotation not found.", "danger")
        return redirect(url_for("quotations"))
    pdf_bytes = pdf_export.build_quotation_pdf(
        quotation["quotation_id"], line_items,
        float(quotation["subtotal"]), float(quotation["discount_total"]),
        float(quotation["tax_rate"] or 0), float(quotation["tax_amount"]),
        float(quotation.get("delivery_charges") or 0), float(quotation["total"]),
        customer, quotation["created_at"],
        CURRENCY, BUSINESS_NAME, BUSINESS_ADDRESS, BUSINESS_PHONE, RECEIPT_FOOTER,
    )
    return _pdf_response(pdf_bytes, f"quotation-Q-{quotation_id:04d}.pdf")


@app.route("/quotations/<int:quotation_id>/delete", methods=["POST"])
@login_required
def quotation_delete(quotation_id):
    try:
        excel_db.delete_quotation(quotation_id)
        flash("Quotation deleted.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(url_for("quotations"))


@app.route("/quotations/<int:quotation_id>/convert")
@login_required
def quotation_convert(quotation_id):
    quotation = excel_db.get_quotation(quotation_id)
    if not quotation:
        flash("Quotation not found.", "danger")
        return redirect(url_for("quotations"))
    if quotation.get("status") == "converted":
        flash("This quotation was already converted to a sale.", "warning")
        if quotation.get("converted_invoice_id"):
            return redirect(url_for("invoice_detail", invoice_id=quotation["converted_invoice_id"]))
        return redirect(url_for("quotations"))
    return redirect(url_for("invoice_create", from_quotation=quotation_id))


@app.route("/invoices/<int:invoice_id>/edit", methods=["GET", "POST"])
@login_required
def invoice_edit(invoice_id):
    invoice = excel_db.get_invoice(invoice_id)
    if not invoice:
        flash("Invoice not found.", "danger")
        return redirect(url_for("invoices"))
    if request.method == "POST":
        data = request.get_json()
        items = data.get("items", [])
        if not items:
            return jsonify({"error": "No items in invoice"}), 400
        try:
            excel_db.update_invoice(
                invoice_id, items, TAX_RATE,
                payment_method=data.get("payment_method"),
                customer_id=data.get("customer_id"),
            )
            return jsonify({"invoice_id": invoice_id})
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
    invoice = dict(invoice)
    cmap = excel_db.customer_lookup()
    _attach_customer(invoice, cmap)
    old_items = excel_db.get_invoice_items(invoice_id)
    stock_adj = {}
    for item in old_items:
        pid = int(item["product_id"])
        stock_adj[pid] = stock_adj.get(pid, 0) + int(item["quantity"])
    products = excel_db.get_all_products()
    for p in products:
        adj = stock_adj.get(int(p["product_id"]), 0)
        p["quantity"] = int(p["quantity"]) + adj
    products = [p for p in products if int(p["quantity"]) > 0]
    return render_template("invoice_edit.html",
                           invoice=invoice,
                           old_items=old_items,
                           products=products,
                           tax_rate=TAX_RATE)


def _invoice_receipt_data(invoice_id):
    invoice = excel_db.get_invoice(invoice_id)
    if not invoice:
        return None, None
    invoice = dict(invoice)
    cmap = excel_db.customer_lookup()
    _attach_customer(invoice, cmap)
    items = excel_db.get_invoice_items(invoice_id)
    return invoice, items


@app.route("/invoices/<int:invoice_id>/receipt")
@login_required
def invoice_receipt(invoice_id):
    invoice, items = _invoice_receipt_data(invoice_id)
    if invoice is None:
        flash("Invoice not found.", "danger")
        return redirect(url_for("invoices"))
    return render_template("receipt.html",
                           invoice=invoice, items=items,
                           business_name=BUSINESS_NAME,
                           business_address=BUSINESS_ADDRESS,
                           business_phone=BUSINESS_PHONE,
                           receipt_footer=RECEIPT_FOOTER)


@app.route("/invoices/<int:invoice_id>/receipt/pdf")
@login_required
def invoice_receipt_pdf(invoice_id):
    invoice, items = _invoice_receipt_data(invoice_id)
    if invoice is None:
        flash("Invoice not found.", "danger")
        return redirect(url_for("invoices"))
    pdf_bytes = pdf_export.build_receipt_pdf(
        invoice, items, CURRENCY, BUSINESS_NAME, BUSINESS_ADDRESS,
        BUSINESS_PHONE, RECEIPT_FOOTER,
    )
    return _pdf_response(pdf_bytes, f"receipt-INV-{invoice_id:04d}.pdf")


# ── Customers ────────────────────────────────────────────────────────

@app.route("/customers")
@login_required
def customers_list():
    customers = excel_db.get_all_customers()
    cmap = excel_db.customer_lookup()
    inv_counts = {cid: 0 for cid in cmap}
    for inv in excel_db.get_all_invoices():
        cid = excel_db.normalize_customer_id(inv.get("customer_id"))
        if cid is not None and cid in inv_counts:
            inv_counts[cid] += 1
    return render_template("customers.html",
                           customers=customers, inv_counts=inv_counts)


@app.route("/customers/add", methods=["GET", "POST"])
@login_required
def customer_add():
    if request.method == "POST":
        data = {
            "name": request.form.get("name", ""),
            "phone": request.form.get("phone", ""),
            "email": request.form.get("email", ""),
            "address": request.form.get("address", ""),
            "tax_id": request.form.get("tax_id", ""),
            "notes": request.form.get("notes", ""),
        }
        if not (data["name"] or "").strip():
            flash("Name is required.", "danger")
            return render_template("customer_form.html", customer=None, data=data)
        excel_db.add_customer(data)
        flash("Customer added.", "success")
        return redirect(url_for("customers_list"))
    return render_template("customer_form.html", customer=None, data=None)


@app.route("/customers/<int:customer_id>/edit", methods=["GET", "POST"])
@login_required
def customer_edit(customer_id):
    customer = excel_db.get_customer(customer_id)
    if not customer:
        flash("Customer not found.", "danger")
        return redirect(url_for("customers_list"))
    if request.method == "POST":
        data = {
            "name": request.form.get("name", ""),
            "phone": request.form.get("phone", ""),
            "email": request.form.get("email", ""),
            "address": request.form.get("address", ""),
            "tax_id": request.form.get("tax_id", ""),
            "notes": request.form.get("notes", ""),
        }
        if not (data["name"] or "").strip():
            flash("Name is required.", "danger")
            return render_template("customer_form.html", customer=customer, data=data)
        excel_db.update_customer(customer_id, data)
        flash("Customer updated.", "success")
        return redirect(url_for("customers_list"))
    return render_template("customer_form.html", customer=customer, data=None)


@app.route("/customers/<int:customer_id>/delete", methods=["POST"])
@login_required
def customer_delete(customer_id):
    try:
        excel_db.delete_customer(customer_id)
        flash("Customer deleted.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(url_for("customers_list"))


@app.route("/customers/<int:customer_id>")
@login_required
def customer_detail(customer_id):
    customer = excel_db.get_customer(customer_id)
    if not customer:
        flash("Customer not found.", "danger")
        return redirect(url_for("customers_list"))
    invoices = excel_db.get_invoices_for_customer(customer_id)
    aggregates = excel_db.get_customer_product_aggregates(customer_id)
    # Cross-reference for the search box: product -> invoices, invoice -> products.
    items_by_invoice = {}
    invoices_by_product = {}
    for line in excel_db.get_customer_invoice_items(customer_id):
        iid, pid = int(line["invoice_id"]), int(line["product_id"])
        items_by_invoice.setdefault(iid, []).append(line)
        invoices_by_product.setdefault(pid, []).append(line)
    total_qty = sum(a["total_qty"] for a in aggregates)
    total_lines_amount = sum(a["total_amount"] for a in aggregates)
    revenue = sum(float(i["total"] or 0) for i in invoices)
    credit_debt, credit_paid, credit_balance = excel_db.get_customer_balance(customer_id)
    ledger_entries = excel_db.get_credit_ledger(customer_id=customer_id)
    payment_status = _compute_invoice_payment_status(ledger_entries)
    for inv in invoices:
        if inv.get("payment_method") == "Credit":
            inv["credit_status"] = payment_status.get(
                int(inv["invoice_id"]),
                {"status": "unpaid", "paid": 0.0, "owed": float(inv["total"] or 0)},
            )
    return render_template(
        "customer_detail.html",
        customer=customer,
        invoices=invoices,
        aggregates=aggregates,
        items_by_invoice=items_by_invoice,
        invoices_by_product=invoices_by_product,
        total_qty=total_qty,
        total_lines_amount=round(total_lines_amount, 2),
        revenue=round(revenue, 2),
        credit_debt=credit_debt,
        credit_paid=credit_paid,
        credit_balance=credit_balance,
        ledger_entries=ledger_entries,
    )


@app.route("/customers/sales-summary")
@login_required
def customers_sales_summary():
    start_str = request.args.get("start", "").strip()
    end_str = request.args.get("end", "").strip()
    start_date = end_date = None
    try:
        if start_str:
            start_date = date.fromisoformat(start_str)
        if end_str:
            end_date = date.fromisoformat(end_str)
    except ValueError:
        start_date = end_date = None
    rows, walk_in = excel_db.get_sales_summary_by_customer(start_date=start_date, end_date=end_date)
    return render_template("customers_sales_summary.html",
                           rows=rows, walk_in=walk_in,
                           start_date=start_date, end_date=end_date)


# ── API ───────────────────────────────────────────────────────────────

@app.route("/api/products/search")
@login_required
def api_product_search():
    q = request.args.get("q", "")
    if len(q) < 1:
        return jsonify([])
    results = excel_db.search_products(q)
    if results:
        batches_by_pid = {}
        for b in excel_db.get_product_batches(active_only=True):
            batches_by_pid.setdefault(b["product_id"], []).append(b)
        for r in results:
            if r.get("expiry_date"):
                r["expiry_date"] = str(r["expiry_date"])
            if r.get("created_at"):
                r["created_at"] = str(r["created_at"])
            blist = batches_by_pid.get(r["product_id"], [])
            r["batches"] = [{
                "batch_id": b["batch_id"],
                "batch_number": b["batch_number"],
                "unit_cost": float(b["unit_cost"] or 0),
                "qty_remaining": int(b["qty_remaining"] or 0),
                "expiry_date": str(b["expiry_date"]) if b.get("expiry_date") else None,
            } for b in blist]
    return jsonify(results)


def _customer_to_json(c):
    if not c:
        return None
    out = dict(c)
    ca = out.get("created_at")
    if hasattr(ca, "isoformat"):
        out["created_at"] = ca.isoformat()
    return out


@app.route("/api/customers/search")
@login_required
def api_customers_search():
    q = request.args.get("q", "")
    if len(q) < 1:
        return jsonify([])
    results = excel_db.search_customers(q)
    return jsonify([_customer_to_json(c) for c in results])


@app.route("/api/customers", methods=["POST"])
@login_required
def api_customers_create():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Name is required"}), 400
    cid = excel_db.add_customer({
        "name": name,
        "phone": data.get("phone", ""),
        "email": data.get("email", ""),
        "address": data.get("address", ""),
        "tax_id": data.get("tax_id", ""),
        "notes": data.get("notes", ""),
    })
    c = excel_db.get_customer(cid)
    return jsonify({"customer": _customer_to_json(c)})


@app.route("/api/suppliers", methods=["POST"])
@login_required
def api_suppliers_create():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Name is required"}), 400
    sid = excel_db.add_supplier({
        "name": name,
        "phone": data.get("phone", ""),
        "email": data.get("email", ""),
        "address": data.get("address", ""),
        "notes": data.get("notes", ""),
    })
    s = excel_db.get_supplier(sid)
    return jsonify({"supplier": {"supplier_id": s["supplier_id"], "name": s["name"]}})


@app.route("/api/products", methods=["POST"])
@login_required
def api_products_create():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Name is required"}), 400
    pid = excel_db.add_product({
        "name": name,
        "purchase_price": data.get("purchase_price", 0),
        "counter_price": data.get("counter_price", 0),
        "retail_price": data.get("retail_price", 0),
        "quantity": data.get("quantity", 0),
        "barcode": data.get("barcode", ""),
        "category": data.get("category", ""),
        "expiry_date": data.get("expiry_date") or None,
    })
    p = excel_db.get_product(pid)
    return jsonify({"product": {
        "product_id": p["product_id"], "name": p["name"],
        "purchase_price": float(p.get("purchase_price") or 0),
        "counter_price": float(p.get("counter_price") or 0),
        "retail_price": float(p.get("retail_price") or 0),
    }})


# ── Credit Ledger ─────────────────────────────────────────────────────

@app.route("/credit-ledger")
@login_required
def credit_ledger():
    balances = excel_db.get_all_credit_balances()
    total_outstanding = round(sum(b["balance"] for b in balances if b["balance"] > 0), 2)
    return render_template("credit_ledger.html",
                           balances=balances,
                           total_outstanding=total_outstanding)


@app.route("/credit-ledger/<int:customer_id>/pay", methods=["POST"])
@login_required
def record_credit_payment(customer_id):
    amount_str = request.form.get("amount", "").strip()
    note = request.form.get("note", "").strip()
    payment_method = request.form.get("payment_method", "cash").strip().lower()
    try:
        amount = float(amount_str)
    except (ValueError, TypeError):
        flash("Invalid amount.", "danger")
        return redirect(url_for("credit_ledger"))
    try:
        excel_db.add_ledger_payment(customer_id, amount, note, payment_method)
        flash(f"Payment of {CURRENCY} {amount:.2f} recorded.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(request.referrer or url_for("credit_ledger"))


@app.route("/customers/<int:customer_id>/ledger/<int:entry_id>/edit", methods=["POST"])
@login_required
def customer_ledger_entry_edit(customer_id, entry_id):
    amount_str = request.form.get("amount", "").strip()
    note = request.form.get("note", "").strip()
    payment_method = request.form.get("payment_method", "cash").strip().lower()
    try:
        amount = float(amount_str)
    except (ValueError, TypeError):
        flash("Invalid amount.", "danger")
        return redirect(url_for("customer_detail", customer_id=customer_id))
    try:
        excel_db.update_ledger_payment(entry_id, amount, note, payment_method)
        flash("Payment entry updated.", "success")
    except Exception as e:
        flash(f"Could not update: {e}", "danger")
    return redirect(url_for("customer_detail", customer_id=customer_id))


@app.route("/customers/<int:customer_id>/ledger/<int:entry_id>/delete", methods=["POST"])
@login_required
def customer_ledger_entry_delete(customer_id, entry_id):
    try:
        excel_db.delete_ledger_payment(entry_id)
        flash("Payment entry deleted.", "success")
    except Exception as e:
        flash(f"Could not delete: {e}", "danger")
    return redirect(url_for("customer_detail", customer_id=customer_id))


@app.route("/credit-ledger/<int:customer_id>/charge", methods=["POST"])
@login_required
def record_credit_charge(customer_id):
    amount_str = request.form.get("amount", "").strip()
    note = request.form.get("note", "").strip()
    try:
        amount = float(amount_str)
    except (ValueError, TypeError):
        flash("Invalid amount.", "danger")
        return redirect(url_for("credit_ledger"))
    try:
        excel_db.add_ledger_debit(customer_id, amount, note)
        flash(f"Charge of {CURRENCY} {amount:.2f} added to outstanding balance.", "warning")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(request.referrer or url_for("credit_ledger"))


# ── Product Import ────────────────────────────────────────────────────

@app.route("/products/import", methods=["GET", "POST"])
@login_required
def product_import():
    if request.method == "POST":
        if "file" not in request.files:
            flash("No file selected.", "danger")
            return redirect(url_for("product_import"))
        f = request.files["file"]
        if f.filename == "":
            flash("No file selected.", "danger")
            return redirect(url_for("product_import"))
        if not f.filename.endswith((".xlsx", ".xls")):
            flash("Please upload an Excel file (.xlsx).", "danger")
            return redirect(url_for("product_import"))
        import tempfile, os as _os
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx")
        f.save(tmp.name)
        tmp.close()
        try:
            imported, skipped, errors = excel_db.import_from_excel(tmp.name)
            flash(f"Imported {imported} products, skipped {skipped}.", "success")
            if errors:
                flash(f"Errors: {'; '.join(errors[:5])}", "warning")
        except Exception as e:
            flash(f"Import failed: {e}", "danger")
        finally:
            _os.unlink(tmp.name)
        return redirect(url_for("products"))
    return render_template("product_import.html")


# ── Suppliers ────────────────────────────────────────────────────────

@app.route("/suppliers")
@login_required
def suppliers_list():
    all_suppliers = excel_db.get_all_suppliers()
    balance_map = {b["supplier_id"]: b for b in excel_db.get_all_supplier_balances()}
    balances = []
    for s in all_suppliers:
        sid = s["supplier_id"]
        b = balance_map.get(sid, {"total_debt": 0.0, "total_paid": 0.0, "balance": 0.0})
        balances.append({
            "supplier_id": sid,
            "supplier": s,
            "total_debt": b["total_debt"],
            "total_paid": b["total_paid"],
            "balance": b["balance"],
        })
    balances.sort(key=lambda x: x["balance"], reverse=True)
    total_owed = round(sum(b["balance"] for b in balances if b["balance"] > 0), 2)
    return render_template("suppliers.html", balances=balances, total_owed=total_owed)


@app.route("/suppliers/add", methods=["GET", "POST"])
@login_required
def supplier_add():
    if request.method == "POST":
        data = {k: request.form.get(k, "") for k in ("name", "phone", "email", "address", "notes")}
        if not data["name"].strip():
            flash("Name is required.", "danger")
            return render_template("supplier_form.html", supplier=None, data=data)
        excel_db.add_supplier(data)
        flash("Supplier added.", "success")
        return redirect(url_for("suppliers_list"))
    return render_template("supplier_form.html", supplier=None, data=None)


@app.route("/suppliers/<int:supplier_id>/edit", methods=["GET", "POST"])
@login_required
def supplier_edit(supplier_id):
    supplier = excel_db.get_supplier(supplier_id)
    if not supplier:
        flash("Supplier not found.", "danger")
        return redirect(url_for("suppliers_list"))
    if request.method == "POST":
        data = {k: request.form.get(k, "") for k in ("name", "phone", "email", "address", "notes")}
        if not data["name"].strip():
            flash("Name is required.", "danger")
            return render_template("supplier_form.html", supplier=supplier, data=data)
        excel_db.update_supplier(supplier_id, data)
        flash("Supplier updated.", "success")
        return redirect(url_for("supplier_detail", supplier_id=supplier_id))
    return render_template("supplier_form.html", supplier=supplier, data=None)


@app.route("/suppliers/<int:supplier_id>/delete", methods=["POST"])
@login_required
@admin_required
def supplier_delete(supplier_id):
    try:
        excel_db.delete_supplier(supplier_id)
        flash("Supplier deleted.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(url_for("suppliers_list"))


@app.route("/suppliers/<int:supplier_id>")
@login_required
def supplier_detail(supplier_id):
    supplier = excel_db.get_supplier(supplier_id)
    if not supplier:
        flash("Supplier not found.", "danger")
        return redirect(url_for("suppliers_list"))
    entries = excel_db.get_supplier_ledger_entries(supplier_id)
    total_debt, total_paid, balance = excel_db.get_supplier_balance(supplier_id)
    # Running balance per entry
    running = 0.0
    for e in entries:
        amt = float(e["amount"] or 0)
        if e["type"] == "debit":
            running += amt
        else:
            running -= amt
        e["running_balance"] = round(running, 2)
    return render_template("supplier_detail.html",
                           supplier=supplier,
                           entries=entries,
                           total_debt=total_debt,
                           total_paid=total_paid,
                           balance=balance)


@app.route("/suppliers/<int:supplier_id>/pay", methods=["POST"])
@login_required
def supplier_pay(supplier_id):
    amount_str = request.form.get("amount", "").strip()
    note = request.form.get("note", "").strip()
    payment_method = request.form.get("payment_method", "cash").strip().lower()
    try:
        amount = float(amount_str)
    except (ValueError, TypeError):
        flash("Invalid amount.", "danger")
        return redirect(url_for("supplier_detail", supplier_id=supplier_id))
    try:
        excel_db.add_supplier_payment(supplier_id, amount, note, payment_method)
        flash(f"Payment of {CURRENCY} {amount:.2f} recorded.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(url_for("supplier_detail", supplier_id=supplier_id))


# ── Purchase Invoices ─────────────────────────────────────────────────

def _month_key(dt):
    """'YYYY-MM' for a date/datetime/ISO string, or None."""
    if dt is None or dt == "":
        return None
    if isinstance(dt, str):
        return dt[:7]
    return dt.strftime("%Y-%m")


def _supplier_monthly_summary(supplier_id=None):
    """Per month: bought (purchase invoices) and paid (money given to the
    supplier(s)), plus the running amount still owed at month end. Built from
    the supplier ledger, so payments made at purchase time and later payments
    are both counted and the closing balance matches the supplier balance.
    Returns rows newest month first."""
    by_month = {}
    for e in excel_db.get_supplier_ledger_entries(supplier_id):
        key = _month_key(e.get("created_at"))
        if not key:
            continue
        m = by_month.setdefault(key, {"month": key, "bought": 0.0, "paid": 0.0})
        amount = float(e.get("amount") or 0)
        if e.get("type") == "debit":
            m["bought"] += amount
        elif e.get("type") == "credit":
            m["paid"] += amount
    rows, owed = [], 0.0
    for key in sorted(by_month):
        m = by_month[key]
        m["bought"], m["paid"] = round(m["bought"], 2), round(m["paid"], 2)
        m["change"] = round(m["bought"] - m["paid"], 2)
        owed = round(owed + m["change"], 2)
        m["owed"] = owed
        m["label"] = date(int(key[:4]), int(key[5:7]), 1).strftime("%B %Y")
        rows.append(m)
    rows.reverse()
    return rows


@app.route("/purchases")
@login_required
def purchases_list():
    supplier_id = request.args.get("supplier_id", "").strip()
    month = request.args.get("month", "").strip()  # 'YYYY-MM'
    sid = int(supplier_id) if supplier_id.isdigit() else None
    if sid is None:
        supplier_id = ""
    purchases = excel_db.get_all_purchase_invoices()
    if sid is not None:
        purchases = [p for p in purchases if p.get("supplier_id") not in (None, "") and int(p["supplier_id"]) == sid]
    if month:
        purchases = [p for p in purchases if _month_key(p.get("created_at")) == month]
    smap = excel_db.supplier_lookup()
    for p in purchases:
        p["supplier"] = smap.get(int(p["supplier_id"])) if p.get("supplier_id") else None
    monthly = _supplier_monthly_summary(sid)
    monthly_totals = {
        "bought": round(sum(m["bought"] for m in monthly), 2),
        "paid": round(sum(m["paid"] for m in monthly), 2),
    }
    monthly_totals["owed"] = round(monthly_totals["bought"] - monthly_totals["paid"], 2)
    return render_template("purchases.html", purchases=purchases,
                           suppliers=excel_db.get_all_suppliers(),
                           supplier_id=supplier_id, month=month,
                           monthly=monthly, monthly_totals=monthly_totals,
                           selected_supplier=smap.get(sid) if sid is not None else None)


@app.route("/purchases/product-search")
@login_required
def purchase_product_search():
    today = date.today()
    start_str = request.args.get("start", today.replace(day=1).isoformat())
    end_str = request.args.get("end", today.isoformat())
    product_query = request.args.get("product", "").strip()
    try:
        start_date = date.fromisoformat(start_str)
        end_date = date.fromisoformat(end_str)
    except ValueError:
        start_date = today.replace(day=1)
        end_date = today
    rows = []
    totals = {"qty": 0, "cost": 0.0, "purchase_ids": set(), "supplier_ids": set()}
    if product_query:
        rows = excel_db.search_product_purchases(product_query, start_date, end_date)
        for r in rows:
            totals["qty"] += int(r.get("quantity") or 0)
            totals["cost"] += float(r.get("line_total") or 0)
            totals["purchase_ids"].add(r["purchase_id"])
            if r.get("supplier_id"):
                totals["supplier_ids"].add(r["supplier_id"])
    totals["cost"] = round(totals["cost"], 2)
    totals["purchase_count"] = len(totals["purchase_ids"])
    totals["supplier_count"] = len(totals["supplier_ids"])
    products = excel_db.get_all_products()
    return render_template("purchase_product_search.html",
                           rows=rows, totals=totals,
                           start_date=start_date, end_date=end_date,
                           product_query=product_query, products=products)


@app.route("/purchases/create", methods=["GET", "POST"])
@login_required
def purchase_create():
    if request.method == "POST":
        data = request.get_json()
        supplier_id = data.get("supplier_id")
        items = data.get("items", [])
        notes = data.get("notes", "")
        payment_method = data.get("payment_method", "credit")
        purchase_date = data.get("purchase_date") or None
        direct_amount = data.get("direct_amount") or None
        if not supplier_id:
            return jsonify({"error": "Supplier is required"}), 400
        if not items and not direct_amount:
            return jsonify({"error": "Add items, or enter a direct amount"}), 400
        try:
            purchase_id = excel_db.create_purchase_invoice(
                supplier_id, items, notes, payment_method=payment_method,
                purchase_date=purchase_date, direct_amount=direct_amount)
            return jsonify({"purchase_id": purchase_id})
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
    suppliers = excel_db.get_all_suppliers()
    products = excel_db.get_all_products()
    return render_template("purchase_create.html", suppliers=suppliers, products=products,
                           today_iso=date.today().isoformat())


@app.route("/purchases/<int:purchase_id>")
@login_required
def purchase_detail(purchase_id):
    purchase = excel_db.get_purchase_invoice(purchase_id)
    if not purchase:
        flash("Purchase invoice not found.", "danger")
        return redirect(url_for("purchases_list"))
    supplier = excel_db.get_supplier(int(purchase["supplier_id"])) if purchase.get("supplier_id") else None
    items = excel_db.get_purchase_invoice_items(purchase_id)
    batch_labels = {b["batch_id"]: b["batch_number"] for b in excel_db.get_product_batches()}
    for it in items:
        it["batch_number"] = batch_labels.get(it.get("batch_id"))
    return render_template("purchase_detail.html", purchase=purchase, supplier=supplier, items=items)


@app.route("/purchases/<int:purchase_id>/delete", methods=["POST"])
@login_required
def purchase_delete(purchase_id):
    try:
        excel_db.delete_purchase_invoice(purchase_id)
        flash("Purchase invoice deleted and stock reversed.", "success")
    except Exception as e:
        flash(f"Could not delete: {e}", "danger")
    return redirect(url_for("purchases_list"))


@app.route("/suppliers/<int:supplier_id>/ledger/<int:entry_id>/delete", methods=["POST"])
@login_required
def supplier_ledger_entry_delete(supplier_id, entry_id):
    try:
        excel_db.delete_supplier_payment(entry_id)
        flash("Payment entry deleted.", "success")
    except Exception as e:
        flash(f"Could not delete: {e}", "danger")
    return redirect(url_for("supplier_detail", supplier_id=supplier_id))


@app.route("/suppliers/<int:supplier_id>/ledger/<int:entry_id>/edit", methods=["POST"])
@login_required
def supplier_ledger_entry_edit(supplier_id, entry_id):
    amount_str = request.form.get("amount", "").strip()
    note = request.form.get("note", "").strip()
    payment_method = request.form.get("payment_method", "cash").strip().lower()
    try:
        amount = float(amount_str)
    except (ValueError, TypeError):
        flash("Invalid amount.", "danger")
        return redirect(url_for("supplier_detail", supplier_id=supplier_id))
    try:
        excel_db.update_supplier_payment(entry_id, amount, note, payment_method)
        flash("Payment entry updated.", "success")
    except Exception as e:
        flash(f"Could not update: {e}", "danger")
    return redirect(url_for("supplier_detail", supplier_id=supplier_id))


# ── P&L Report ────────────────────────────────────────────────────────

def _expense_summary(start_date, end_date):
    """Operating expenses in the period from the ledger, grouped by category.
    Returns (rows sorted largest first as [(name, amount)], total)."""
    by_cat = {}
    for e in excel_db.get_expense_entries(start_date, end_date):
        name = e["category"]["name"] if e["category"] else "Uncategorised"
        by_cat[name] = round(by_cat.get(name, 0.0) + e["amount"], 2)
    rows = sorted(by_cat.items(), key=lambda x: x[1], reverse=True)
    return rows, round(sum(by_cat.values()), 2)


@app.route("/pl-report")
@login_required
def pl_report():
    from datetime import datetime as _dt
    today = date.today()
    start_str = request.args.get("start", today.replace(day=1).isoformat())
    end_str = request.args.get("end", today.isoformat())
    supplier_id = request.args.get("supplier_id", "")
    try:
        start_date = date.fromisoformat(start_str)
        end_date = date.fromisoformat(end_str)
    except ValueError:
        start_date = today.replace(day=1)
        end_date = today

    suppliers = excel_db.get_all_suppliers()

    credit_outstanding = 0.0
    expense_rows, total_expenses, net_profit, cash_net_profit = [], 0.0, None, None
    if supplier_id:
        supplier = excel_db.get_supplier(int(supplier_id))
        rows, totals = excel_db.get_supplier_sales_pl(int(supplier_id), start_date, end_date)
        report_type = "supplier"
    else:
        supplier = None
        rows, totals = excel_db.get_sales_pl_report(start_date, end_date)
        report_type = "overall"
        balances = excel_db.get_all_credit_balances()
        credit_outstanding = round(sum(b["balance"] for b in balances if b["balance"] > 0), 2)
        # Expenses belong to the whole business, not a supplier, so net profit
        # is only shown on the overall report.
        expense_rows, total_expenses = _expense_summary(start_date, end_date)
        net_profit = round(totals["profit"] - total_expenses, 2)
        paid_profit = (totals.get("paid") or {}).get("profit", 0.0)
        cash_net_profit = round(paid_profit - total_expenses, 2)

    return render_template("pl_report.html",
                           rows=rows,
                           totals=totals,
                           suppliers=suppliers,
                           supplier=supplier,
                           supplier_id=supplier_id,
                           start_date=start_date,
                           end_date=end_date,
                           report_type=report_type,
                           credit_outstanding=credit_outstanding,
                           expense_rows=expense_rows,
                           total_expenses=total_expenses,
                           net_profit=net_profit,
                           cash_net_profit=cash_net_profit)


# ── Accounting: Expenses ─────────────────────────────────────────────

@app.route("/accounting/expenses", methods=["GET", "POST"])
@login_required
def expenses():
    # Categories = expense accounts, excluding auto-posted COGS (5000)
    expense_accounts = [a for a in excel_db.get_accounts_by_type("expense")
                        if str(a["code"]) != "5000"]
    # Paid-from = Cash / Bank
    pay_accounts = [a for a in excel_db.get_accounts_by_type("asset")
                    if str(a["code"]) in ("1000", "1010")]

    if request.method == "POST":
        try:
            excel_db.record_expense(
                int(request.form["expense_account_id"]),
                request.form.get("amount", ""),
                int(request.form["paid_from_account_id"]),
                request.form.get("description", ""),
                created_by=current_user.username,
            )
            flash("Expense recorded.", "success")
        except (ValueError, KeyError) as e:
            flash(str(e) or "Invalid expense.", "danger")
        return redirect(url_for("expenses"))

    today = date.today()
    start_str = request.args.get("start", today.replace(day=1).isoformat())
    end_str = request.args.get("end", today.isoformat())
    try:
        start_date = date.fromisoformat(start_str)
        end_date = date.fromisoformat(end_str)
    except ValueError:
        start_date = today.replace(day=1)
        end_date = today

    items = excel_db.get_expense_entries(start_date, end_date)
    total = round(sum(e["amount"] for e in items), 2)
    return render_template("expenses.html",
                           expense_accounts=expense_accounts,
                           pay_accounts=pay_accounts,
                           items=items, total=total,
                           start_date=start_date, end_date=end_date)


@app.route("/accounting/expenses/<int:entry_id>/delete", methods=["POST"])
@login_required
def expense_delete(entry_id):
    try:
        excel_db.delete_expense(entry_id)
        flash("Expense deleted and balance restored.", "success")
    except Exception as e:
        flash(f"Could not delete: {e}", "danger")
    return redirect(url_for("expenses"))


@app.route("/accounting/add-funds", methods=["GET", "POST"])
@login_required
def add_funds():
    # Destination = Cash / Bank
    pay_accounts = [a for a in excel_db.get_accounts_by_type("asset")
                    if str(a["code"]) in ("1000", "1010")]

    if request.method == "POST":
        try:
            excel_db.record_capital_injection(
                int(request.form["account_id"]),
                request.form.get("amount", ""),
                request.form.get("description", ""),
                created_by=current_user.username,
            )
            flash("Funds added.", "success")
        except (ValueError, KeyError) as e:
            flash(str(e) or "Invalid amount.", "danger")
        return redirect(url_for("add_funds"))

    today = date.today()
    start_str = request.args.get("start", today.replace(day=1).isoformat())
    end_str = request.args.get("end", today.isoformat())
    try:
        start_date = date.fromisoformat(start_str)
        end_date = date.fromisoformat(end_str)
    except ValueError:
        start_date = today.replace(day=1)
        end_date = today

    items = excel_db.get_capital_movements(start_date, end_date)
    total = round(sum(e["amount"] if e["kind"] == "add" else -e["amount"] for e in items), 2)
    return render_template("add_funds.html",
                           pay_accounts=pay_accounts,
                           items=items, total=total,
                           start_date=start_date, end_date=end_date)


@app.route("/accounting/add-funds/<int:entry_id>/delete", methods=["POST"])
@login_required
def add_funds_delete(entry_id):
    try:
        excel_db.delete_capital_injection(entry_id)
        flash("Entry deleted and balance restored.", "success")
    except Exception as e:
        flash(f"Could not delete: {e}", "danger")
    return redirect(url_for("add_funds"))


@app.route("/accounting/remove-funds", methods=["POST"])
@login_required
def remove_funds():
    try:
        excel_db.record_capital_withdrawal(
            int(request.form["account_id"]),
            request.form.get("amount", ""),
            request.form.get("description", ""),
            created_by=current_user.username,
        )
        flash("Funds removed.", "success")
    except (ValueError, KeyError) as e:
        flash(str(e) or "Invalid amount.", "danger")
    return redirect(url_for("add_funds"))


@app.route("/accounting/remove-funds/<int:entry_id>/delete", methods=["POST"])
@login_required
def remove_funds_delete(entry_id):
    try:
        excel_db.delete_capital_withdrawal(entry_id)
        flash("Entry deleted and balance restored.", "success")
    except Exception as e:
        flash(f"Could not delete: {e}", "danger")
    return redirect(url_for("add_funds"))


def _as_date(val):
    """Coerce a stored created_at (datetime/date/str) to a date, or None."""
    from datetime import datetime as _dt
    if val is None or val == "":
        return None
    if isinstance(val, _dt):
        return val.date()
    if isinstance(val, date):
        return val
    try:
        return _dt.fromisoformat(str(val)[:19]).date()
    except ValueError:
        return None


@app.route("/accounting/cash-flow")
@login_required
def cash_flow():
    today = date.today()
    start_str = request.args.get("start", today.replace(day=1).isoformat())
    end_str = request.args.get("end", today.isoformat())
    try:
        start_date = date.fromisoformat(start_str)
        end_date = date.fromisoformat(end_str)
    except ValueError:
        start_date = today.replace(day=1)
        end_date = today

    def in_range(d):
        return d is not None and start_date <= d <= end_date

    # Cash in — sales paid at point of sale (non-credit), excludes deleted
    sales_cash = 0.0
    for inv in excel_db.get_all_invoices():
        if str(inv.get("payment_method") or "").strip().lower() == "credit":
            continue
        if in_range(_as_date(inv.get("created_at"))):
            sales_cash += float(inv.get("total") or 0)
    sales_cash = round(sales_cash, 2)

    # Cash in — customer credit repayments
    customer_payments = 0.0
    for e in excel_db.get_credit_ledger():
        if e.get("type") == "credit" and in_range(_as_date(e.get("created_at"))):
            customer_payments += float(e.get("amount") or 0)
    customer_payments = round(customer_payments, 2)

    # Cash out — payments to suppliers
    supplier_payments = 0.0
    for e in excel_db.get_supplier_ledger_entries():
        if e.get("type") == "credit" and in_range(_as_date(e.get("created_at"))):
            supplier_payments += float(e.get("amount") or 0)
    supplier_payments = round(supplier_payments, 2)

    # Cash out — operating expenses
    expenses_total = round(sum(e["amount"] for e in
                              excel_db.get_expense_entries(start_date, end_date)), 2)

    cash_in = round(sales_cash + customer_payments, 2)
    cash_out = round(supplier_payments + expenses_total, 2)
    net = round(cash_in - cash_out, 2)

    return render_template("cash_flow.html",
                           start_date=start_date, end_date=end_date,
                           sales_cash=sales_cash, customer_payments=customer_payments,
                           supplier_payments=supplier_payments, expenses_total=expenses_total,
                           cash_in=cash_in, cash_out=cash_out, net=net)


@app.route("/inventory/valuation")
@login_required
def inventory_valuation():
    products = excel_db.get_all_products()
    rows = []
    total_value = 0.0
    total_units = 0
    for p in products:
        qty = int(p.get("quantity") or 0)
        cost = float(p.get("purchase_price") or 0)
        value = round(qty * cost, 2)
        if qty == 0 and value == 0:
            continue
        rows.append({"name": p.get("name"), "quantity": qty,
                     "cost": cost, "value": value,
                     "zero_cost": cost == 0 and qty > 0})
        total_value += value
        total_units += qty
    rows.sort(key=lambda r: r["value"], reverse=True)
    zero_cost_count = sum(1 for r in rows if r["zero_cost"])
    return render_template("inventory_valuation.html", rows=rows,
                           total_value=round(total_value, 2),
                           total_units=total_units,
                           zero_cost_count=zero_cost_count)


@app.route("/accounting/partners")
@login_required
def partners():
    excel_db.sync_journal_from_operations()
    rows, totals = excel_db.get_partner_equity()
    bs = excel_db.get_balance_sheet()
    unallocated = round(bs["total_equity"] - totals["equity"], 2)
    return render_template("partners.html", rows=rows, totals=totals,
                           unallocated=unallocated, bs_equity=bs["total_equity"],
                           today_iso=date.today().isoformat())


@app.route("/accounting/partners/add", methods=["POST"])
@login_required
def partner_add():
    try:
        excel_db.add_partner(request.form.get("name", ""),
                             request.form.get("share_pct", 0))
        flash("Partner added.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(url_for("partners"))


@app.route("/accounting/partners/<int:partner_id>/edit", methods=["POST"])
@login_required
def partner_edit(partner_id):
    try:
        excel_db.update_partner(partner_id, request.form.get("name", ""),
                                request.form.get("share_pct", 0),
                                is_active=bool(request.form.get("is_active")))
        flash("Partner updated.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(url_for("partners"))


@app.route("/accounting/partners/<int:partner_id>/txn", methods=["POST"])
@login_required
def partner_txn(partner_id):
    txn_type = request.form.get("type", "")
    try:
        excel_db.add_partner_transaction(
            partner_id, txn_type, request.form.get("amount", 0),
            note=request.form.get("note", ""),
            txn_date=request.form.get("date") or None,
            created_by=current_user.username)
        flash(f"{'Capital' if txn_type == 'capital' else 'Drawing'} recorded.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(url_for("partners"))


@app.route("/accounting/opening-balances", methods=["GET", "POST"])
@login_required
def opening_balances():
    if request.method == "POST":
        start = request.form.get("start_date", "").strip()
        try:
            start_date = date.fromisoformat(start)
        except ValueError:
            flash("Enter a valid start date.", "danger")
            return redirect(url_for("opening_balances"))

        def amt(field):
            try:
                return float(request.form.get(field, "") or 0)
            except ValueError:
                return 0.0

        balances = {
            "1000": amt("cash"),
            "1010": amt("bank"),
            "1200": amt("inventory"),
            "1100": amt("receivable"),
            "2000": amt("payable"),
        }

        confirmed = request.form.get("confirm") == "1"
        if not confirmed:
            dropped = excel_db.count_operational_before(start_date)
            if dropped > 0:
                return render_template(
                    "opening_balances.html",
                    existing=excel_db.get_opening_balances(),
                    books_start=excel_db.get_books_start(),
                    warn={"count": dropped, "start_date": start_date, "balances": balances})

        try:
            excel_db.set_opening_balances(start_date, balances,
                                          created_by=current_user.username)
            flash("Opening balances saved. The Balance Sheet now starts from "
                  f"{start_date.isoformat()}.", "success")
        except ValueError as e:
            flash(str(e), "danger")
        return redirect(url_for("balance_sheet"))

    existing = excel_db.get_opening_balances()
    books_start = excel_db.get_books_start()
    return render_template("opening_balances.html",
                           existing=existing, books_start=books_start)


@app.route("/accounting/opening-balances/clear", methods=["POST"])
@login_required
def opening_balances_clear():
    excel_db.clear_opening_balances()
    flash("Opening balances cleared.", "success")
    return redirect(url_for("opening_balances"))


@app.route("/accounting/balance-sheet")
@login_required
def balance_sheet():
    # Bring the ledger up to date with any new sales/purchases/payments
    try:
        excel_db.sync_journal_from_operations()
    except Exception as e:
        app.logger.warning("journal sync failed: %s", e)
    bs = excel_db.get_balance_sheet()
    books_start = excel_db.get_books_start()
    return render_template("balance_sheet.html", bs=bs, books_start=books_start,
                           as_of=date.today())


@app.route("/accounting/ledger/<int:account_id>")
@login_required
def account_ledger(account_id):
    try:
        excel_db.sync_journal_from_operations()
    except Exception as e:
        app.logger.warning("journal sync failed: %s", e)
    start_str = request.args.get("start")
    end_str = request.args.get("end")
    try:
        start_date = date.fromisoformat(start_str) if start_str else None
    except ValueError:
        start_date = None
    try:
        end_date = date.fromisoformat(end_str) if end_str else None
    except ValueError:
        end_date = None
    try:
        ledger = excel_db.get_account_ledger(account_id, start_date, end_date)
    except ValueError as e:
        flash(str(e), "danger")
        return redirect(url_for("balance_sheet"))
    return render_template("account_ledger.html", ledger=ledger,
                           start_date=start_date, end_date=end_date)


@app.route("/accounting/categories/add", methods=["POST"])
@login_required
def category_add():
    name = request.form.get("name", "").strip()
    if not name:
        flash("Category name is required.", "danger")
        return redirect(url_for("expenses"))
    try:
        excel_db.add_account(excel_db.next_expense_code(), name, "expense", is_system=False)
        flash(f"Category '{name}' added.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(url_for("expenses"))


@app.route("/accounting/categories/<int:account_id>/rename", methods=["POST"])
@login_required
def category_rename(account_id):
    name = request.form.get("name", "").strip()
    try:
        excel_db.update_account_name(account_id, name)
        flash("Category renamed.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(url_for("expenses"))


@app.route("/accounting/income-statement")
@login_required
def income_statement():
    today = date.today()
    start_str = request.args.get("start", today.replace(day=1).isoformat())
    end_str = request.args.get("end", today.isoformat())
    try:
        start_date = date.fromisoformat(start_str)
        end_date = date.fromisoformat(end_str)
    except ValueError:
        start_date = today.replace(day=1)
        end_date = today

    # Trading (sales) section from invoices
    _, sales_totals = excel_db.get_sales_pl_report(start_date, end_date)
    revenue = sales_totals["revenue"]
    cogs = sales_totals["cogs"]
    gross_profit = sales_totals["profit"]

    # Paid vs credit split (already computed by _split_pl_totals)
    paid = sales_totals.get("paid", {"revenue": 0, "cogs": 0, "profit": 0})
    credit = sales_totals.get("credit", {"revenue": 0, "cogs": 0, "profit": 0})

    # Operating expenses from the ledger, grouped by category
    expense_rows, total_expenses = _expense_summary(start_date, end_date)

    net_profit = round(gross_profit - total_expenses, 2)

    # Actual cash profit: only paid invoices, minus all expenses
    cash_gross_profit = paid["profit"]
    cash_net_profit = round(cash_gross_profit - total_expenses, 2)

    return render_template("income_statement.html",
                           start_date=start_date, end_date=end_date,
                           revenue=revenue, cogs=cogs, gross_profit=gross_profit,
                           paid=paid, credit=credit,
                           expense_rows=expense_rows, total_expenses=total_expenses,
                           net_profit=net_profit,
                           cash_gross_profit=cash_gross_profit,
                           cash_net_profit=cash_net_profit)


if __name__ == "__main__":
    app.run(debug=True, port=5000)
