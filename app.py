# -*- coding: utf-8 -*-
"""نظام الحسابات المتكامل"""
from datetime import date, datetime, timedelta
from functools import wraps
import collections
import json
import os
import re
import sys
import time

from flask import (Flask, abort, g, jsonify, redirect, render_template,
                   request, send_file, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

import database as db
import excel_tools as xl
import fixed_assets as fa
import projects as prj

ROLES = {"admin": "مدير النظام", "accountant": "محاسب", "viewer": "مشاهدة فقط"}
ENTRY_TYPES = ["عادي", "تسوية", "افتتاحي", "إقفال"]

# في النسخة المجمّعة (EXE) القوالب والملفات الثابتة تُفك داخل مجلد مؤقت _MEIPASS
if getattr(sys, "frozen", False):
    _RES_DIR = sys._MEIPASS
else:
    _RES_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__,
            template_folder=os.path.join(_RES_DIR, "templates"),
            static_folder=os.path.join(_RES_DIR, "static"))
app.secret_key = db.load_secret()
app.permanent_session_lifetime = timedelta(hours=12)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    MAX_CONTENT_LENGTH=10 * 1024 * 1024,  # 10MB upload limit
)
prj.init_app(app)   # وحدة العملاء والموردين والمشاريع

# ------------------------------------------------------------------
# الحماية والأمان
# ------------------------------------------------------------------

# Rate limiting بسيط
_login_attempts = collections.defaultdict(lambda: collections.deque())
LOGIN_MAX = 5
LOGIN_WINDOW = 300  # 5 دقائق


def _check_rate_limit(ip):
    now = time.time()
    attempts = _login_attempts[ip]
    while attempts and attempts[0] < now - LOGIN_WINDOW:
        attempts.popleft()
    return len(attempts) < LOGIN_MAX


def _record_login_attempt(ip):
    _login_attempts[ip].append(time.time())


@app.after_request
def _security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "font-src 'self'; connect-src 'self'"
    )
    return response


def _sanitize(value):
    """إزالة محتوى ضار من المدخلات النصية"""
    if not isinstance(value, str):
        return value
    value = value.strip()
    value = re.sub(r'<script[^>]*>.*?</script>', '', value, flags=re.IGNORECASE | re.DOTALL)
    value = re.sub(r'on\w+\s*=', '', value, flags=re.IGNORECASE)
    return value


def _sanitize_dict(d):
    if not isinstance(d, dict):
        return d
    return {k: _sanitize(v) if isinstance(v, str) else v for k, v in d.items()}


# ------------------------------------------------------------------
# المصادقة والصلاحيات
# ------------------------------------------------------------------

@app.before_request
def before():
    allowed = {"login", "forgot", "static"}
    if request.endpoint in allowed:
        return None
    uid = session.get("uid")
    g.user = db.query_one("SELECT * FROM users WHERE id=?", (uid,)) if uid else None
    if g.user is None:
        if request.path.startswith("/api/"):
            return jsonify(error="انتهت الجلسة، يرجى تسجيل الدخول"), 401
        return redirect(url_for("login"))
    try:
        db.auto_monthly_backup()
    except Exception:
        pass
    return None


def can_write():
    return g.user["role"] in ("admin", "accountant")


def require_write(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not can_write():
            return jsonify(error="صلاحيتك للمشاهدة فقط"), 403
        return f(*args, **kwargs)
    return wrapper


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if g.user["role"] != "admin":
            return jsonify(error="هذه الصفحة لمدير النظام فقط"), 403
        return f(*args, **kwargs)
    return wrapper


# ------------------------------------------------------------------
# سياق عام للقوالب
# ------------------------------------------------------------------

@app.context_processor
def inject_globals():
    user = getattr(g, "user", None)
    return {
        "REGIONS": db.load_regions(),
        "user": user,
        "role_name": ROLES.get(user["role"], "") if user else "",
        "company_name": db.get_setting("company_name"),
        "period_from": db.get_setting("period_from"),
        "period_to": db.get_setting("period_to"),
        "today": date.today().isoformat(),
    }


# ------------------------------------------------------------------
# تسجيل الدخول
# ------------------------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    ip = request.remote_addr or "0.0.0.0"
    if request.method == "POST":
        if not _check_rate_limit(ip):
            error = "تم حظر تسجيل الدخول مؤقتًا — كثرة المحاولات الخاطئة. حاول بعد 5 دقائق"
            return render_template("login.html", error=error)
        username = _sanitize(request.form.get("username", ""))
        password = request.form.get("password", "")
        user = db.query_one("SELECT * FROM users WHERE username=?", (username,))
        if user and check_password_hash(user["password_hash"], password):
            session.permanent = True
            session["uid"] = user["id"]
            _login_attempts[ip].clear()
            db.audit(user["full_name"], "تسجيل دخول")
            return redirect(url_for("dashboard"))
        _record_login_attempt(ip)
        error = "اسم المستخدم أو كلمة المرور غير صحيحة"
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    if getattr(g, "user", None):
        db.audit(g.user["full_name"], "تسجيل خروج")
    session.clear()
    return redirect(url_for("login"))


@app.route("/forgot", methods=["GET", "POST"])
def forgot():
    """استعادة كلمة المرور عبر سؤال الأمان (يُعرض سؤال المستخدم فقط بعد كتابة اسمه)."""
    error = None
    ok = None
    step = "ask"  # ask → answer → done
    question = ""
    username_in = request.form.get("username", "")
    if request.method == "POST":
        ip = request.remote_addr or "0.0.0.0"
        if not _check_rate_limit(ip):
            error = "محاولات كثيرة، يرجى الانتظار 5 دقائق"
        else:
            username = _sanitize(request.form.get("username", "")).strip()
            user = db.query_one("SELECT * FROM users WHERE username=?", (username,)) if username else None
            if not user:
                _record_login_attempt(ip)
                error = "لا يوجد مستخدم بهذا الاسم"
            elif request.form.get("act") == "setup":
                new_pass = request.form.get("new_password", "")
                if len(new_pass) < 8:
                    error = "كلمة المرور الجديدة 8 أحرف على الأقل"
                elif not re.search(r'[A-Za-z]', new_pass) or not re.search(r'\d', new_pass):
                    error = "كلمة المرور يجب أن تحتوي على حروف وأرقام"
                elif not user["security_question"]:
                    error = "هذا الحساب لا يوجد له سؤال أمان — تواصل مع مدير النظام"
                else:
                    answer = request.form.get("answer", "").strip()
                    if user["security_answer_hash"] and check_password_hash(user["security_answer_hash"], answer):
                        db.execute("UPDATE users SET password_hash=? WHERE id=?",
                                   (generate_password_hash(new_pass), user["id"]))
                        db.audit(user["full_name"], "استعادة كلمة مرور",
                                 "تم تغيير كلمة المرور عبر سؤال الأمان")
                        ok = "تم تغيير كلمة المرور بنجاح — يمكنك الآن تسجيل الدخول"
                        step = "done"
                    else:
                        _record_login_attempt(ip)
                        error = "إجابة سؤال الأمان غير صحيحة"
                        if user["security_question"]:
                            question = user["security_question"]
                            step = "answer"
            else:
                if user["security_question"]:
                    question = user["security_question"]
                    step = "answer"
                else:
                    _record_login_attempt(ip)
                    error = "هذا الحساب لا يوجد له سؤال أمان — تواصل مع مدير النظام"
    return render_template("forgot.html", error=error, ok=ok, step=step,
                           question=question, username=username_in)


# ------------------------------------------------------------------
# الصفحات
# ------------------------------------------------------------------

@app.route("/")
def dashboard():
    return render_template("dashboard.html")


@app.route("/accounts")
def accounts_page():
    return render_template("accounts.html")


@app.route("/accounts/tree")
def accounts_tree_page():
    return render_template("accounts_tree.html")


@app.route("/journal")
def journal_page():
    return render_template("journal.html")


@app.route("/ledger")
def ledger_page():
    return render_template("ledger.html")


@app.route("/trial-balance")
def trial_balance_page():
    return render_template("trial_balance.html")


@app.route("/budget")
def budget_page():
    return render_template("budget.html")


@app.route("/users")
@admin_required
def users_page():
    users = db.query("SELECT id, username, full_name, role, security_question, created_at FROM users ORDER BY id")
    return render_template("users.html", users=users)


@app.route("/settings")
def settings_page():
    return render_template("settings.html")


@app.route("/audit")
@admin_required
def audit_page():
    logs = db.query(
        "SELECT user, action, details, at FROM audit_log ORDER BY id DESC LIMIT 300"
    )
    return render_template("audit.html", logs=logs)


@app.route("/help")
def help_page():
    return render_template("help.html")


# ------------------------------------------------------------------
# APIs — دليل الحسابات
# ------------------------------------------------------------------

def _movements_map():
    """صافي الحركة المرحّلة لكل حساب (مدين +/ دائن −)"""
    return {r["account_id"]: r["m"] or 0 for r in db.query(
        """SELECT jl.account_id, SUM(jl.debit - jl.credit) m
           FROM journal_lines jl JOIN journal_entries je ON je.id = jl.entry_id
           WHERE je.status='posted' GROUP BY jl.account_id""")}


def _account_totals(ordered, by_id):
    """لكل حساب: [افتتاحي, رصيد حالي] — والمجمّع = مجموع كل ما تحته"""
    mv = _movements_map()
    own = {a["id"]: [a["opening_balance"] or 0, (a["opening_balance"] or 0) + mv.get(a["id"], 0)]
           for a in ordered}
    return db.rollup(ordered, by_id, own, 2)


@app.route("/api/accounts")
def api_accounts():
    q = request.args.get("q", "").strip().lower()
    postable = request.args.get("postable") == "1"   # الحسابات القابلة للترحيل فقط (بدون المجمّعة)
    ordered, by_id = db.account_hierarchy()
    tot = _account_totals(ordered, by_id)
    alloc = db.opening_alloc()
    out = []
    for a in ordered:
        if postable and a["is_group"]:
            continue
        if q and q not in a["acc_no"].lower() and q not in a["name"].lower():
            continue
        row = {k: a[k] for k in ("id", "acc_no", "name", "type", "budget", "parent_id", "is_group",
                                 "created_at", "depth")}
        row["opening_balance"] = round(tot[a["id"]][0], 2)
        row["balance"] = round(tot[a["id"]][1], 2)
        row["children_count"] = len(a["children"])
        row["openings"] = alloc.get(a["id"], {})
        row["unallocated"] = 0 if a["is_group"] else round(
            (a["opening_balance"] or 0) - sum(row["openings"].values()), 2)
        # نفس الأرصدة معبّرًا عنها على الجانب الطبيعي لنوع الحساب (موجب = جانبه الطبيعي، سالب = عكسه)
        row["nature"] = db.type_nature(a["type"])
        row["opening_natural"] = db.from_signed(a["type"], row["opening_balance"])
        row["openings_natural"] = {k: db.from_signed(a["type"], v) for k, v in row["openings"].items()}
        out.append(row)
    return jsonify(accounts=out, unallocated=db.unallocated_summary(),
                   invalid_types=db.invalid_type_accounts())


@app.route("/api/accounts/next-no")
def api_accounts_next_no():
    try:
        pid = int(request.args.get("parent_id") or 0)
    except ValueError:
        pid = 0
    return jsonify(acc_no=db.next_child_no(pid) if pid else "")


def _would_cycle(parent_id, acc_id):
    """هل نقل acc_id تحت parent_id يعمل حلقة؟ (الأب هو الحساب نفسه أو أحد أحفاده)"""
    cur, seen = parent_id, set()
    while cur and cur not in seen:
        if cur == acc_id:
            return True
        seen.add(cur)
        row = db.query_one("SELECT parent_id FROM accounts WHERE id=?", (cur,))
        cur = row["parent_id"] if row else None
    return False


def _group_conversion_error(acc):
    if (db.query_one("SELECT 1 x FROM journal_lines WHERE account_id=? LIMIT 1", (acc["id"],))
            or acc["opening_balance"] or acc["budget"]):
        return "الحساب عليه رصيد أو حركات — انقلها لحساب فرعي تحته أولًا ثم حوّله لمجمّع"
    return None


def _account_payload(d, acc_id=None):
    """يتحقق من بيانات الحساب (عادي أو مجمّع) ويرجع (dict, error)"""
    acc_no = (d.get("acc_no") or "").strip()
    name = (d.get("name") or "").strip()
    is_group = 1 if d.get("is_group") in (True, 1, "1", "true", "True") else 0
    acc_type = (d.get("type") or "").strip()
    try:
        opening = float(d.get("opening_balance") or 0)
        budget = float(d.get("budget") or 0)
        pid_raw = d.get("parent_id")
        parent_id = int(pid_raw) if pid_raw not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        return None, "قيم غير صحيحة في بيانات الحساب"
    parent = None
    if parent_id:
        parent = db.query_one("SELECT * FROM accounts WHERE id=?", (parent_id,))
        if not parent:
            return None, "الحساب الأب غير موجود"
        if not parent["is_group"]:
            return None, f"الحساب الأب ({parent['acc_no']}) لازم يكون حساب مجمّع (Sub group)"
        if acc_id and _would_cycle(parent_id, acc_id):
            return None, "لا يمكن نقل الحساب تحت نفسه أو تحت أحد الحسابات التابعة له"
        if parent["type"] in db.ACCOUNT_TYPES:
            if acc_type and db.normalize_type(acc_type) != parent["type"]:
                return None, f"نوع الحساب لازم يطابق نوع المجمّع «{parent['type']}»"
            acc_type = parent["type"]
    if not acc_no and parent and not acc_id:
        acc_no = db.next_child_no(parent_id)
    if not acc_no or not name:
        return None, "رقم الحساب واسم الحساب مطلوبان"
    acc_type = db.normalize_type(acc_type)
    if acc_type not in db.ACCOUNT_TYPES:
        return None, "نوع الحساب مطلوب — اختر واحدًا من: " + "، ".join(db.ACCOUNT_TYPES)
    openings = None   # None = لم يُرسل توزيع (يبقى كما هو)
    if "openings" in d:
        openings = {}
        regions_ok = db.load_regions()
        for reg, v in (d.get("openings") or {}).items():
            try:
                v = round(float(v or 0), 2)
            except (TypeError, ValueError):
                return None, "قيم غير صحيحة في توزيع الرصيد الافتتاحي"
            if not v:
                continue
            if reg not in regions_ok:
                return None, f"الفرع «{reg}» غير موجود"
            openings[reg] = v
        # القيم المكتوبة على الجانب الطبيعي للنوع (موجب)؛ السالب يعكس الجانب. نخزّنها مدين + / دائن −
        openings = {reg: db.to_signed(acc_type, v) for reg, v in openings.items()}
        if openings:
            if is_group:
                return None, "الحساب المجمّع لا يحمل رصيدًا افتتاحيًا"
            opening = round(sum(openings.values()), 2)   # الإجمالي (مخزّن) = مجموع التوزيع
        else:
            opening = db.to_signed(acc_type, opening)
    else:
        opening = db.to_signed(acc_type, opening)
    if is_group and (opening or budget):
        return None, "الحساب المجمّع لا يحمل رصيدًا افتتاحيًا ولا ميزانية — رصيده مجموع الحسابات التي تحته"
    if acc_id:
        cur = db.query_one("SELECT * FROM accounts WHERE id=?", (acc_id,))
        if not cur:
            return None, "الحساب غير موجود"
        if is_group and not cur["is_group"]:
            err = _group_conversion_error(cur)
            if err:
                return None, err
        if not is_group and cur["is_group"] and db.query_one(
                "SELECT 1 x FROM accounts WHERE parent_id=? LIMIT 1", (acc_id,)):
            return None, "لا يمكن تحويل مجمّع له حسابات تحته إلى حساب عادي — انقل الحسابات أولًا"
    return {"acc_no": acc_no, "name": name, "type": acc_type, "opening": opening, "openings": openings,
            "budget": budget, "is_group": is_group, "parent_id": parent_id}, None


@app.route("/api/accounts", methods=["POST"])
@require_write
def api_accounts_create():
    c, err = _account_payload(request.json or {})
    if err:
        return jsonify(error=err), 400
    if db.query_one("SELECT id FROM accounts WHERE acc_no=?", (c["acc_no"],)):
        return jsonify(error=f"رقم الحساب {c['acc_no']} موجود بالفعل"), 400
    acc_id = db.execute(
        "INSERT INTO accounts (acc_no, name, type, opening_balance, budget, parent_id, is_group) VALUES (?,?,?,?,?,?,?)",
        (c["acc_no"], c["name"], c["type"], c["opening"], c["budget"], c["parent_id"], c["is_group"]),
    )
    if c["openings"]:
        db.set_account_openings(acc_id, c["openings"])
    db.audit(g.user["full_name"], "إضافة حساب مجمّع" if c["is_group"] else "إضافة حساب",
             f"{c['acc_no']} - {c['name']}")
    return jsonify(ok=True, id=acc_id, acc_no=c["acc_no"])


@app.route("/api/accounts/<int:acc_id>", methods=["PUT"])
@require_write
def api_accounts_update(acc_id):
    c, err = _account_payload(request.json or {}, acc_id)
    if err:
        return jsonify(error=err), 400
    dup = db.query_one("SELECT id FROM accounts WHERE acc_no=? AND id<>?", (c["acc_no"], acc_id))
    if dup:
        return jsonify(error=f"رقم الحساب {c['acc_no']} مستخدم بالفعل في حساب آخر"), 400
    prev = db.query_one("SELECT opening_balance FROM accounts WHERE id=?", (acc_id,))
    db.execute(
        "UPDATE accounts SET acc_no=?, name=?, type=?, opening_balance=?, budget=?, parent_id=?, is_group=? WHERE id=?",
        (c["acc_no"], c["name"], c["type"], c["opening"], c["budget"], c["parent_id"], c["is_group"], acc_id),
    )
    if c["openings"] is not None:
        db.set_account_openings(acc_id, c["openings"])
    elif c["is_group"] or abs((prev["opening_balance"] or 0) - c["opening"]) > 0.004:
        db.set_account_openings(acc_id, None)   # الإجمالي تغيّر بدون توزيع — يرجع «غير موزّع»
    if c["is_group"]:   # نوع المجمّع ينتقل لكل ما تحته حتى يبقى التجميع سليمًا
        _, by_id = db.account_hierarchy()
        for did in by_id[acc_id]["desc"]:
            db.execute("UPDATE accounts SET type=? WHERE id=?", (c["type"], did))
    db.audit(g.user["full_name"], "تعديل حساب", f"{c['acc_no']} - {c['name']}")
    return jsonify(ok=True)


@app.route("/api/accounts/<int:acc_id>/convert", methods=["POST"])
@require_write
def api_accounts_convert(acc_id):
    """تحويل حساب فرعي ⇄ مجمّع. أول طلب يرجع 409 برسالة تأكيد لو التحويل هينقل بيانات."""
    d = request.json or {}
    to_group = d.get("to") == "group"
    confirm = bool(d.get("confirm"))
    acc = db.query_one("SELECT * FROM accounts WHERE id=?", (acc_id,))
    if not acc:
        return jsonify(error="الحساب غير موجود"), 404
    label = f"{acc['acc_no']} - {acc['name']}"
    if to_group:
        if acc["is_group"]:
            return jsonify(error="الحساب مجمّع بالفعل"), 400
        has_data = (db.query_one("SELECT 1 x FROM journal_lines WHERE account_id=? LIMIT 1", (acc_id,))
                    or acc["opening_balance"] or acc["budget"])
        if has_data and not confirm:
            return jsonify(needs_confirm=True,
                           message="هذا الحساب عليه رصيد أو قيود. عند تحويله لمجمّع سيتم نقل رصيده الافتتاحي "
                                   "وقيوده إلى حساب فرعي جديد تحته (رصيد سابق) ولن يضيع أي شيء. متابعة؟"), 409
        child_no = db.convert_to_group(acc_id)
        db.audit(g.user["full_name"], "تحويل لحساب مجمّع", label + (f" | نُقلت الأرصدة إلى {child_no}" if child_no else ""))
        return jsonify(ok=True, moved_to=child_no)
    if not acc["is_group"]:
        return jsonify(error="الحساب عادي بالفعل"), 400
    kids = db.query_one("SELECT COUNT(*) c FROM accounts WHERE parent_id=?", (acc_id,))["c"]
    if kids and not confirm:
        return jsonify(needs_confirm=True,
                       message=f"تحت هذا المجمّع {kids} حساب. عند تحويله لحساب عادي ستنتقل هذه الحسابات "
                               "لمستوى المجمّع الأعلى منه (أو تصبح رئيسية) وتبقى أرصدتها كما هي. متابعة؟"), 409
    db.execute("UPDATE accounts SET parent_id=? WHERE parent_id=?", (acc["parent_id"], acc_id))
    db.execute("UPDATE accounts SET is_group=0 WHERE id=?", (acc_id,))
    db.audit(g.user["full_name"], "تحويل لحساب عادي", label)
    return jsonify(ok=True)


@app.route("/api/accounts/<int:acc_id>", methods=["DELETE"])
@require_write
def api_accounts_delete(acc_id):
    acc = db.query_one("SELECT * FROM accounts WHERE id=?", (acc_id,))
    if not acc:
        return jsonify(error="الحساب غير موجود"), 404
    if db.query_one("SELECT 1 x FROM accounts WHERE parent_id=? LIMIT 1", (acc_id,)):
        return jsonify(error="لا يمكن حذف مجمّع تحته حسابات — احذفها أو انقلها أولًا"), 400
    used = db.query_one("SELECT id FROM journal_lines WHERE account_id=? LIMIT 1", (acc_id,))
    if used:
        return jsonify(error="لا يمكن حذف الحساب لوجود حركات عليه في دفتر اليومية"), 400
    db.execute("DELETE FROM accounts WHERE id=?", (acc_id,))
    db.audit(g.user["full_name"], "حذف حساب", f"{acc['acc_no']} - {acc['name']}")
    return jsonify(ok=True)


@app.route("/api/accounts/wipe", methods=["POST"])
@admin_required
def api_accounts_wipe():
    """مسح الشجرة بالكامل: كل الحسابات وكل القيود نهائيًا (الإدارة فقط)."""
    n_acc = db.query_one("SELECT COUNT(*) AS c FROM accounts")["c"]
    n_ent = db.query_one("SELECT COUNT(*) AS c FROM journal_entries")["c"]
    if not n_acc:
        return jsonify(error="لا توجد حسابات لمسحها"), 400
    db.execute("DELETE FROM journal_entries")
    db.execute("DELETE FROM accounts")
    db.audit(g.user["full_name"], "مسح الشجرة",
             f"حذف نهائي: {n_acc} حساب و{n_ent} قيد")
    return jsonify(ok=True, deleted_accounts=n_acc, deleted_entries=n_ent)


@app.route("/api/accounts/openings/assign", methods=["POST"])
@admin_required
def api_accounts_openings_assign():
    """ينسب كل الأرصدة الافتتاحية غير الموزّعة لفرع واحد (خطوة الترحيل المعتادة: كله على المركز الرئيسي)."""
    region = ((request.json or {}).get("region") or "").strip()
    if region not in db.load_regions():
        return jsonify(error="اختر فرعًا صحيحًا"), 400
    conn = db.connect()
    n = 0
    try:
        with conn:
            for a in conn.execute("SELECT id, opening_balance FROM accounts WHERE is_group=0").fetchall():
                alloc = conn.execute("SELECT COALESCE(SUM(amount),0) s FROM account_openings WHERE account_id=?",
                                     (a["id"],)).fetchone()["s"]
                un = round((a["opening_balance"] or 0) - alloc, 2)
                if abs(un) > 0.004:
                    cur = conn.execute("SELECT amount FROM account_openings WHERE account_id=? AND region=?",
                                       (a["id"], region)).fetchone()
                    if cur:
                        conn.execute("UPDATE account_openings SET amount=? WHERE account_id=? AND region=?",
                                     (round(cur["amount"] + un, 2), a["id"], region))
                    else:
                        conn.execute("INSERT INTO account_openings (account_id, region, amount) VALUES (?,?,?)",
                                     (a["id"], region, un))
                    n += 1
    finally:
        conn.close()
    db.audit(g.user["full_name"], "توزيع الأرصدة الافتتاحية غير الموزعة", f"{n} حساب → {region}")
    return jsonify(ok=True, accounts=n)


@app.route("/api/accounts/budget", methods=["POST"])
@require_write
def api_accounts_bulk_budget():
    d = request.json or {}
    items = d.get("items") or []
    if not items:
        return jsonify(error="لا توجد بيانات للتحديث"), 400
    updated = 0
    for item in items:
        acc_id = item.get("id")
        budget = float(item.get("budget") or 0)
        if acc_id:
            db.execute("UPDATE accounts SET budget=? WHERE id=?", (budget, acc_id))
            updated += 1
    db.audit(g.user["full_name"], "تحديث ميزانيات", f"{updated} حساب")
    return jsonify(ok=True, updated=updated)


@app.route("/api/accounts/import", methods=["POST"])
@require_write
def api_accounts_import():
    f = request.files.get("file")
    if not f or not f.filename.lower().endswith(".xlsx"):
        return jsonify(error="اختر ملف إكسيل بصيغة .xlsx"), 400
    rows, errors = xl.read_accounts_template(f.stream)
    added, updated = 0, 0
    file_type = {}      # رقم الحساب -> نوعه المقروء (لاستنتاج نوع الابن من الأب)
    for r in rows:
        file_type[r["acc_no"]] = db.normalize_type(r["type"])

    def resolve_type(r, existing):
        raw = (r["type"] or "").strip()
        if raw:
            t = db.normalize_type(raw)
            return t, (None if t else f"نوع الحساب «{raw}» غير معروف — الأنواع المسموحة: " + "، ".join(db.ACCOUNT_TYPES))
        if existing and existing["type"] in db.ACCOUNT_TYPES:
            return existing["type"], None
        par = r.get("parent")
        if par:
            t = file_type.get(par) or (db.query_one("SELECT type FROM accounts WHERE acc_no=?", (par,)) or {}).get("type")
            if t in db.ACCOUNT_TYPES:
                return t, None
        t = db.infer_type_from_no(r["acc_no"])
        return t, (None if t else "نوع الحساب مطلوب (أصول/خصوم/حقوق ملكية/إيرادات/مصروفات)")

    skipped = set()
    for r in rows:
        want_group = 1 if r.get("is_group") else 0
        existing = db.query_one("SELECT * FROM accounts WHERE acc_no=?", (r["acc_no"],))
        acc_type, terr = resolve_type(r, existing)
        if terr:
            errors.append(f"{r['acc_no']}: {terr} — تم تخطيه")
            skipped.add(r["acc_no"])
            continue
        file_type[r["acc_no"]] = acc_type
        if existing:
            is_group = existing["is_group"]
            if want_group and not is_group:
                err = _group_conversion_error(existing)
                if err:
                    errors.append(f"{r['acc_no']}: {err} — تم تحديث الاسم فقط")
                else:
                    is_group = 1
            # الرصيد في الملف على الجانب الطبيعي لنوع الحساب (السالب يعكسه)
            opening = 0 if is_group else db.to_signed(acc_type, r["opening"])
            if is_group or abs((existing["opening_balance"] or 0) - opening) > 0.004:
                db.set_account_openings(existing["id"], None)
            db.execute(
                "UPDATE accounts SET name=?, type=?, opening_balance=?, is_group=? WHERE id=?",
                (r["name"], acc_type, opening, is_group, existing["id"]),
            )
            updated += 1
        else:
            db.execute(
                "INSERT INTO accounts (acc_no, name, type, opening_balance, is_group) VALUES (?,?,?,?,?)",
                (r["acc_no"], r["name"], acc_type, 0 if want_group else db.to_signed(acc_type, r["opening"]), want_group),
            )
            added += 1
    # ربط الحسابات بالمجمّعات (بعد إنشاء الجميع حتى لا يهم ترتيب الصفوف)
    for r in rows:
        if not r.get("parent") or r["acc_no"] in skipped:
            continue
        child = db.query_one("SELECT * FROM accounts WHERE acc_no=?", (r["acc_no"],))
        parent = db.query_one("SELECT * FROM accounts WHERE acc_no=?", (r["parent"],))
        if not parent:
            errors.append(f"{r['acc_no']}: الحساب الأب {r['parent']} غير موجود")
        elif not parent["is_group"]:
            errors.append(f"{r['acc_no']}: الحساب الأب {r['parent']} ليس مجمّعًا")
        elif _would_cycle(parent["id"], child["id"]):
            errors.append(f"{r['acc_no']}: لا يمكن ربطه تحت {r['parent']} (حلقة)")
        elif parent["type"] in db.ACCOUNT_TYPES and child["type"] != parent["type"]:
            errors.append(f"{r['acc_no']}: نوعه يخالف نوع المجمّع {r['parent']}")
        else:
            db.execute("UPDATE accounts SET parent_id=? WHERE id=?", (parent["id"], child["id"]))
    db.audit(g.user["full_name"], "استيراد دليل حسابات",
             f"جديد: {added} | محدّث: {updated}")
    return jsonify(ok=True, added=added, updated=updated, errors=errors[:10])


# ------------------------------------------------------------------
# APIs — دفتر اليومية
# ------------------------------------------------------------------

def next_movement_no():
    rows = db.query("SELECT movement_no FROM journal_entries")
    mx = 0
    for r in rows:
        try:
            mx = max(mx, int(float(str(r["movement_no"]).replace(",", ""))))
        except (ValueError, TypeError):
            continue
    return str(mx + 1)


@app.route("/api/next-movement-no")
@require_write
def api_next_movement():
    return jsonify(no=next_movement_no())


def _validate_entry_payload(d):
    entry_date = (d.get("entry_date") or "").strip()
    region = (d.get("region") or "").strip()
    movement = (d.get("movement_no") or "").strip()
    lines = d.get("lines") or []
    if not entry_date:
        return None, "التاريخ مطلوب"
    try:
        datetime.strptime(entry_date, "%Y-%m-%d")
    except ValueError:
        return None, "صيغة التاريخ غير صحيحة"
    if region not in db.load_regions():
        return None, "اختر المنطقة الصحيحة"
    if not movement:
        return None, "رقم الحركة مطلوب"
    entry_type = (d.get("entry_type") or "عادي").strip()
    if entry_type not in ENTRY_TYPES:
        return None, "نوع القيد غير صحيح"
    clean = []
    for ln in lines:
        try:
            acc_id = int(ln.get("account_id") or 0)
            debit = round(float(ln.get("debit") or 0), 2)
            credit = round(float(ln.get("credit") or 0), 2)
        except (TypeError, ValueError):
            return None, "قيم المدين والدائن غير صحيحة"
        if debit < 0 or credit < 0:
            return None, "لا يُسمح بقيم سالبة"
        if debit > 0 and credit > 0:
            return None, "لا يمكن أن يكون السطر مدينًا ودائنًا معًا"
        if debit == 0 and credit == 0:
            continue
        acc_row = db.query_one("SELECT id, acc_no, is_group, type FROM accounts WHERE id=?", (acc_id,))
        if not acc_row:
            return None, "أحد السطور بدون حساب صحيح"
        if acc_row["type"] not in db.ACCOUNT_TYPES:
            return None, f"الحساب {acc_row['acc_no']} بلا نوع صحيح — حدّد نوعه (أصول/خصوم/حقوق ملكية/إيرادات/مصروفات) من دليل الحسابات أولًا"
        if acc_row["is_group"]:
            return None, f"الحساب {acc_row['acc_no']} مجمّع ولا يمكن الترحيل عليه — اختر حسابًا فرعيًا تحته"
        clean.append({"account_id": acc_id, "debit": debit, "credit": credit})
    if len(clean) < 2:
        return None, "القيد يحتاج سطرين على الأقل (مدين ودائن)"
    td = sum(l["debit"] for l in clean)
    tc = sum(l["credit"] for l in clean)
    if abs(td - tc) > 0.004:
        return None, f"القيد غير متوازن: مدين {td:,.2f} ≠ دائن {tc:,.2f}"
    if td <= 0:
        return None, "إجمالي القيد يجب أن يكون أكبر من صفر"
    return {
        "movement_no": movement,
        "entry_date": entry_date,
        "region": region,
        "description": (d.get("description") or "").strip(),
        "status": "posted" if d.get("status") == "posted" else "draft",
        "entry_type": entry_type,
        "lines": clean,
    }, None


def _entry_full(entry_id):
    e = db.query_one("SELECT * FROM journal_entries WHERE id=?", (entry_id,))
    if not e:
        return None
    e["lines"] = db.query(
        """SELECT jl.id, jl.account_id, a.acc_no, a.name, jl.debit, jl.credit
           FROM journal_lines jl JOIN accounts a ON a.id = jl.account_id
           WHERE jl.entry_id=? ORDER BY jl.id""",
        (entry_id,),
    )
    e["total_debit"] = round(sum(l["debit"] for l in e["lines"]), 2)
    e["total_credit"] = round(sum(l["credit"] for l in e["lines"]), 2)
    return e


def journal_filters(args):
    where, args_ = [], []
    f, t = (args.get("from") or "").strip(), (args.get("to") or "").strip()
    if f:
        where.append("je.entry_date >= ?")
        args_.append(f)
    if t:
        where.append("je.entry_date <= ?")
        args_.append(t)
    if args.get("region"):
        where.append("je.region = ?")
        args_.append(args["region"])
    if args.get("status") in ("draft", "posted"):
        where.append("je.status = ?")
        args_.append(args["status"])
    if args.get("type") in ENTRY_TYPES:
        where.append("je.entry_type = ?")
        args_.append(args["type"])
    if args.get("acc_no"):
        where.append("""EXISTS (SELECT 1 FROM journal_lines jl
                       JOIN accounts a ON a.id=jl.account_id
                       WHERE jl.entry_id=je.id AND a.acc_no LIKE ?)""")
        args_.append(f"%{args['acc_no']}%")
    q = (args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        where.append("(je.movement_no LIKE ? OR je.description LIKE ?)")
        args_.extend([like, like])
    return ("WHERE " + " AND ".join(where)) if where else "", args_


@app.route("/api/journal")
def api_journal_list():
    where, args_ = journal_filters(request.args)
    limit = min(int(request.args.get("limit", 500)), 2000)
    ids = db.query(
        f"""SELECT je.id FROM journal_entries je {where}
            ORDER BY je.entry_date DESC, CAST(je.movement_no AS INTEGER) DESC
            LIMIT {limit}""",
        args_,
    )
    entries = [_entry_full(r["id"]) for r in ids]
    return jsonify(entries=[e for e in entries if e], truncated=len(ids) >= limit)


@app.route("/api/journal", methods=["POST"])
@require_write
def api_journal_create():
    data, err = _validate_entry_payload(request.json or {})
    if err:
        return jsonify(error=err), 400
    if db.query_one("SELECT id FROM journal_entries WHERE movement_no=?", (data["movement_no"],)):
        return jsonify(error=f"رقم الحركة {data['movement_no']} مستخدم بالفعل"), 400
    # إدراج القيد وسطوره في معاملة واحدة: إما يُحفظ كامل أو لا يُحفظ شيء
    conn = db.connect()
    try:
        with conn:
            eid, _ = db.insert_entry(
                conn, entry_date=data["entry_date"], region=data["region"], description=data["description"],
                lines=data["lines"], status=data["status"], entry_type=data["entry_type"],
                created_by=g.user["id"], movement_no=data["movement_no"])
    finally:
        conn.close()
    db.audit(g.user["full_name"],
             "إنشاء قيد " + ("ومرحلته" if data["status"] == "posted" else "(مسودة)"),
             f"رقم الحركة {data['movement_no']}")
    return jsonify(ok=True, id=eid)


@app.route("/api/journal/<int:eid>", methods=["PUT"])
@require_write
def api_journal_update(eid):
    e = db.query_one("SELECT * FROM journal_entries WHERE id=?", (eid,))
    if not e:
        return jsonify(error="القيد غير موجود"), 404
    if e["status"] == "posted":
        return jsonify(error="لا يمكن تعديل قيد مرحل — قم بإلغاء الترحيل أولًا"), 400
    data, err = _validate_entry_payload(request.json or {})
    if err:
        return jsonify(error=err), 400
    dup = db.query_one(
        "SELECT id FROM journal_entries WHERE movement_no=? AND id<>?",
        (data["movement_no"], eid),
    )
    if dup:
        return jsonify(error=f"رقم الحركة {data['movement_no']} مستخدم بالفعل"), 400
    conn = db.connect()
    with conn:
        conn.execute(
            """UPDATE journal_entries SET movement_no=?, entry_date=?, description=?, region=?, status=?, entry_type=?
               WHERE id=?""",
            (data["movement_no"], data["entry_date"], data["description"],
             data["region"], data["status"], data["entry_type"], eid),
        )
        conn.execute("DELETE FROM journal_lines WHERE entry_id=?", (eid,))
        for ln in data["lines"]:
            conn.execute(
                "INSERT INTO journal_lines (entry_id, account_id, debit, credit) VALUES (?,?,?,?)",
                (eid, ln["account_id"], ln["debit"], ln["credit"]),
            )
    finally_close(conn)
    db.audit(g.user["full_name"], "تعديل قيد", f"رقم الحركة {data['movement_no']}")
    return jsonify(ok=True)


def finally_close(conn):
    try:
        conn.close()
    except Exception:
        pass


@app.route("/api/journal/<int:eid>", methods=["DELETE"])
@require_write
def api_journal_delete(eid):
    e = db.query_one("SELECT * FROM journal_entries WHERE id=?", (eid,))
    if not e:
        return jsonify(error="القيد غير موجود"), 404
    if e["status"] == "posted" and g.user["role"] != "admin":
        return jsonify(error="حذف القيود المرحلة لمدير النظام فقط — قم بإلغاء الترحيل أولًا"), 403
    db.execute("DELETE FROM journal_entries WHERE id=?", (eid,))
    db.audit(g.user["full_name"], "حذف قيد", f"رقم الحركة {e['movement_no']}")
    return jsonify(ok=True)


@app.route("/api/journal/bulk-delete", methods=["POST"])
@admin_required
def api_journal_bulk_delete():
    d = request.get_json(silent=True) or {}
    scope = (d.get("scope") or "").strip()
    if scope == "month":
        month = (d.get("month") or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}", month):
            return jsonify(error="اختر الشهر بشكل صحيح (YYYY-MM)"), 400
        where, args, label = "strftime('%Y-%m', entry_date)=?", (month,), f"شهر {month}"
    elif scope == "all":
        where, args, label = "1=1", (), "جميع القيود"
    else:
        return jsonify(error="نطاق غير صحيح"), 400
    n = db.query_one(f"SELECT COUNT(*) AS c FROM journal_entries WHERE {where}", args)["c"]
    if not n:
        return jsonify(error=f"لا توجد قيود في {label}"), 400
    db.execute(f"DELETE FROM journal_entries WHERE {where}", args)
    db.audit(g.user["full_name"], "مسح قيود", f"حذف {n} قيد ({label})")
    return jsonify(ok=True, deleted=n)


@app.route("/api/journal/<int:eid>/post", methods=["POST"])
@require_write
def api_journal_post(eid):
    e = db.query_one("SELECT * FROM journal_entries WHERE id=?", (eid,))
    if not e:
        return jsonify(error="القيد غير موجود"), 404
    if e["status"] == "posted":
        return jsonify(error="القيد مرحل بالفعل"), 400
    lines = db.query(
        "SELECT debit, credit FROM journal_lines WHERE entry_id=?", (eid,)
    )
    td = round(sum(l["debit"] for l in lines), 2)
    tc = round(sum(l["credit"] for l in lines), 2)
    if abs(td - tc) > 0.004:
        return jsonify(error="لا يمكن ترحيل قيد غير متوازن"), 400
    db.execute("UPDATE journal_entries SET status='posted' WHERE id=?", (eid,))
    db.audit(g.user["full_name"], "ترحيل قيد", f"رقم الحركة {e['movement_no']}")
    return jsonify(ok=True)


@app.route("/api/journal/<int:eid>/unpost", methods=["POST"])
@require_write
def api_journal_unpost(eid):
    e = db.query_one("SELECT * FROM journal_entries WHERE id=?", (eid,))
    if not e:
        return jsonify(error="القيد غير موجود"), 404
    if e["status"] != "posted":
        return jsonify(error="القيد غير مرحل أصلًا"), 400
    db.execute("UPDATE journal_entries SET status='draft' WHERE id=?", (eid,))
    db.audit(g.user["full_name"], "إلغاء ترحيل قيد", f"رقم الحركة {e['movement_no']}")
    return jsonify(ok=True)


@app.route("/api/journal/import", methods=["POST"])
@require_write
def api_journal_import():
    f = request.files.get("file")
    if not f or not f.filename.lower().endswith(".xlsx"):
        return jsonify(error="اختر ملف إكسيل بصيغة .xlsx"), 400
    region = request.form.get("region", "")
    post_flag = request.form.get("post") == "1"
    if region not in db.load_regions():
        region = db.load_regions()[0]
    groups, errors = xl.read_journal_template(f.stream)
    if not groups:
        errors.insert(0, "لم يتم العثور على أي بيانات في الملف")
        return jsonify(ok=False, added=0, drafts=0, new_accounts=0, skipped=0, errors=errors[:10])
    added, drafts_count, new_accounts, skipped = 0, 0, 0, len(errors)
    for g_ in groups:
        lines = []
        bad = next((ln["acc_no"] for ln in g_["lines"] if (db.query_one(
            "SELECT is_group FROM accounts WHERE acc_no=?", (ln["acc_no"],)) or {}).get("is_group")), None)
        if bad:
            errors.append(f"رقم الحركة {g_['movement']}: الحساب {bad} مجمّع ولا يمكن الترحيل عليه — تم تخطي القيد")
            skipped += 1
            continue
        bad_type = None
        for ln in g_["lines"]:
            acc = db.query_one("SELECT id, type FROM accounts WHERE acc_no=?", (ln["acc_no"],))
            if acc and acc["type"] not in db.ACCOUNT_TYPES:
                bad_type = f"الحساب {ln['acc_no']} بلا نوع صحيح"
            elif not acc and not db.infer_type_from_no(ln["acc_no"]):
                bad_type = f"الحساب {ln['acc_no']} غير موجود ولا يمكن تحديد نوعه من رقمه"
        if bad_type:
            errors.append(f"رقم الحركة {g_['movement']}: {bad_type} — تم تخطي القيد")
            skipped += 1
            continue
        for ln in g_["lines"]:
            acc = db.query_one("SELECT id FROM accounts WHERE acc_no=?", (ln["acc_no"],))
            if not acc:
                name = ln["name"] or f"حساب مستورد {ln['acc_no']}"
                acc_id = db.execute(
                    "INSERT INTO accounts (acc_no, name, type) VALUES (?,?,?)",
                    (ln["acc_no"], name, db.infer_type_from_no(ln["acc_no"])),
                )
                new_accounts += 1
            else:
                acc_id = acc["id"]
            lines.append({"account_id": acc_id, "debit": ln["debit"], "credit": ln["credit"]})
        td = round(sum(l["debit"] for l in lines), 2)
        tc = round(sum(l["credit"] for l in lines), 2)
        balanced = abs(td - tc) <= 0.004
        status = "posted" if (balanced and post_flag) else "draft"
        if not balanced:
            drafts_count += 1
            if g_["movement"].startswith("#تلقائي"):
                errors.append(f"قيد بتاريخ {g_['date']} غير متوازن (مدين {td:,.2f} / دائن {tc:,.2f}) وأُضيف كمسودة")
            else:
                errors.append(f"رقم الحركة {g_['movement']} غير متوازن (مدين {td:,.2f} / دائن {tc:,.2f}) وأُضيف كمسودة")
        # ضمان عدم تكرار رقم الحركة
        mv = g_["movement"]
        seq = 2
        while db.query_one("SELECT id FROM journal_entries WHERE movement_no=?", (mv,)):
            mv = f"{g_['movement']}-{seq}"
            seq += 1
        entry_region = (g_.get("region") or "").strip()
        if entry_region and entry_region not in db.load_regions():
            errors.append(f"رقم الحركة {mv}: منطقة «{entry_region}» غير معروفة — استُخدمت {region}")
            entry_region = ""
        if not entry_region:
            entry_region = region
        dt = g_["date"] or date.today()
        eid = db.execute(
            """INSERT INTO journal_entries (movement_no, entry_date, description, region, status, entry_type, created_by)
               VALUES (?,?,?,?,?,?,?)""",
            (mv, dt.isoformat(), g_["desc"], entry_region, status, "عادي", g.user["id"]),
        )
        for ln in lines:
            db.execute(
                "INSERT INTO journal_lines (entry_id, account_id, debit, credit) VALUES (?,?,?,?)",
                (eid, ln["account_id"], ln["debit"], ln["credit"]),
            )
        added += 1
    db.audit(g.user["full_name"], "استيراد دفتر يومية",
             f"قيود: {added} | حسابات جديدة: {new_accounts}")
    return jsonify(ok=True, added=added, drafts=drafts_count, new_accounts=new_accounts,
                   skipped=skipped, errors=errors[:10])


# ------------------------------------------------------------------
# APIs — الأستاذ العام
# ------------------------------------------------------------------

def ledger_query(acc_no, f, t, region):
    acc = db.query_one("SELECT * FROM accounts WHERE acc_no=?", (acc_no,))
    if not acc:
        return None, "رقم الحساب غير موجود"
    if acc["is_group"]:   # المجمّع: أستاذ مجمّع لكل الحسابات التي تحته
        _, by_id = db.account_hierarchy()
        ids = [i for i in by_id[acc["id"]]["desc"] if not by_id[i]["is_group"]] or [-1]
    else:
        ids = [acc["id"]]
    ph = ",".join("?" * len(ids))
    opening_net = db.opening_total(ids, region)
    sql_open = f"""SELECT COALESCE(SUM(jl.debit - jl.credit),0) s
                  FROM journal_lines jl JOIN journal_entries je ON je.id=jl.entry_id
                  WHERE jl.account_id IN ({ph}) AND je.status='posted'"""
    args_o = list(ids)
    if region:
        sql_open += " AND je.region=?"
        args_o.append(region)
    if f:   # حركات ما قبل الفترة فقط — بدون تاريخ "من" لا يوجد "ما قبل"
        sql_open += " AND je.entry_date < ?"
        args_o.append(f)
        opening_net += (db.query_one(sql_open, args_o)["s"] or 0)

    where_p = [f"jl.account_id IN ({ph})", "je.status = 'posted'"]
    args_p = list(ids)
    if region:
        where_p.append("je.region = ?")
        args_p.append(region)
    if f:
        where_p.append("je.entry_date >= ?")
        args_p.append(f)
    if t:
        where_p.append("je.entry_date <= ?")
        args_p.append(t)
    rows = db.query(
        f"""SELECT je.entry_date AS date, je.movement_no, je.description, je.region,
                   jl.debit, jl.credit, a.acc_no AS sub_no, a.name AS sub_name
            FROM journal_lines jl JOIN journal_entries je ON je.id = jl.entry_id
                 JOIN accounts a ON a.id = jl.account_id
            WHERE {' AND '.join(where_p)}
            ORDER BY je.entry_date, je.id, jl.id""",
        args_p,
    )
    balance = round(opening_net, 2)
    td = tc = 0.0
    out = []
    for rw in rows:
        rw["debit"] = round(rw["debit"], 2)
        rw["credit"] = round(rw["credit"], 2)
        if acc["is_group"]:
            rw["description"] = f"[{rw['sub_no']} {rw['sub_name']}] {rw['description'] or ''}".strip()
        td += rw["debit"]
        tc += rw["credit"]
        balance = round(balance + rw["debit"] - rw["credit"], 2)
        rw["balance"] = balance
        out.append(rw)
    totals = {"debit": round(td, 2), "credit": round(tc, 2), "balance": round(balance, 2)}
    return {"account": acc, "opening": round(opening_net, 2), "rows": out, "totals": totals}, None


@app.route("/api/ledger")
def api_ledger():
    acc_no = (request.args.get("acc_no") or "").strip()
    f = (request.args.get("from") or "").strip()
    t = (request.args.get("to") or "").strip()
    region = (request.args.get("region") or "").strip()
    if not acc_no:
        return jsonify(error="اختر رقم الحساب"), 400
    result, err = ledger_query(acc_no, f, t, region)
    if err:
        return jsonify(error=err), 404
    return jsonify(result)


# ------------------------------------------------------------------
# APIs — ميزان المراجعة
# ------------------------------------------------------------------

def trial_query(f, t, region):
    region_sql = "AND je.region=?" if region else ""
    base_args = [region] if region else []

    if f:
        openings = db.query(
            f"""SELECT a.id, a.acc_no, a.name, a.opening_balance ob,
                       COALESCE(SUM(CASE WHEN je.id IS NOT NULL THEN jl.debit - jl.credit ELSE 0 END),0) pre
                FROM accounts a
                LEFT JOIN journal_lines jl ON jl.account_id=a.id
                LEFT JOIN journal_entries je ON je.id=jl.entry_id
                     AND je.status='posted' {('AND je.region=?' if region else '')}
                     AND je.entry_date<?
                GROUP BY a.id""",
            base_args + [f],
        )
    else:
        openings = db.query(
            """SELECT a.id, a.acc_no, a.name, a.opening_balance ob,
                      0 pre
               FROM accounts a""",
            [],
        )

    period = {
        r["account_id"]: r
        for r in db.query(
            f"""SELECT jl.account_id, SUM(jl.debit) d, SUM(jl.credit) c
                FROM journal_lines jl JOIN journal_entries je ON je.id=jl.entry_id
                WHERE je.status='posted'
                  {('AND je.entry_date>=?' if f else '')}
                  {('AND je.entry_date<=?' if t else '')}
                  {region_sql}
                GROUP BY jl.account_id""",
            ([f] if f else []) + ([t] if t else []) + base_args,
        )
    }

    ordered, by_id = db.account_hierarchy()
    ob_map = db.opening_map(region)
    own = {}
    for o in openings:
        p_ = period.get(o["id"], {})
        own[o["id"]] = [ob_map.get(o["id"], 0) + (o["pre"] or 0), p_.get("d") or 0, p_.get("c") or 0]
    agg = db.rollup(ordered, by_id, own, 3)   # المجمّع = مجموع ما تحته

    rows, tot = [], {"o_debit": 0.0, "o_credit": 0.0, "p_debit": 0.0,
                     "p_credit": 0.0, "f_debit": 0.0, "f_credit": 0.0}
    for a in ordered:
        n_open, pd, pc = agg[a["id"]]
        pd, pc = round(pd, 2), round(pc, 2)
        net_open = round(n_open, 2)
        od = net_open if net_open > 0 else 0.0
        oc = -net_open if net_open < 0 else 0.0
        net_final = round(net_open + pd - pc, 2)
        fd = net_final if net_final > 0 else 0.0
        fc = -net_final if net_final < 0 else 0.0
        if od == 0 and oc == 0 and pd == 0 and pc == 0:
            continue
        # الأعمدة 9-10: هل هو مجمّع + عمق الشجرة (للعرض فقط)
        rows.append([a["acc_no"], a["name"], od, oc, pd, pc, fd, fc, int(a["is_group"]), a["depth"]])
        if a["is_group"]:      # المجمّعات لا تدخل الإجمالي حتى لا تتكرر الأرصدة
            continue
        tot["o_debit"] += od
        tot["o_credit"] += oc
        tot["p_debit"] += pd
        tot["p_credit"] += pc
        tot["f_debit"] += fd
        tot["f_credit"] += fc

    for k in tot:
        tot[k] = round(tot[k], 2)
    # ثلاثة فحوص منفصلة: الافتتاحي، حركة الفترة، والرصيد الختامي
    checks = {
        "opening": abs(tot["o_debit"] - tot["o_credit"]) <= 0.01,
        "period": abs(tot["p_debit"] - tot["p_credit"]) <= 0.01,
        "final": abs(tot["f_debit"] - tot["f_credit"]) <= 0.01,
    }
    return {"rows": rows, "totals": tot, "balanced": all(checks.values()), "checks": checks,
            "diffs": {"opening": round(tot["o_debit"] - tot["o_credit"], 2),
                      "period": round(tot["p_debit"] - tot["p_credit"], 2),
                      "final": round(tot["f_debit"] - tot["f_credit"], 2)}}


@app.route("/api/trial-balance")
def api_trial():
    f = (request.args.get("from") or "").strip()
    t = (request.args.get("to") or "").strip()
    region = (request.args.get("region") or "").strip()
    res = trial_query(f, t, region)
    if region:
        res["unallocated"] = db.unallocated_summary()
    return jsonify(res)


# ------------------------------------------------------------------
# الموازنة التقديرية
# ------------------------------------------------------------------

@app.route("/api/budget")
def api_budget():
    f = (request.args.get("from") or "").strip()
    t = (request.args.get("to") or "").strip()
    region = (request.args.get("region") or "").strip()
    acc_type = (request.args.get("type") or "").strip()

    accounts = db.query(
        "SELECT id, acc_no, name, type, budget FROM accounts WHERE is_group=0 ORDER BY CAST(acc_no AS INTEGER), acc_no"
    )

    where_parts = ["je.status='posted'"]
    params: list = []
    if f:
        where_parts.append("je.entry_date >= ?")
        params.append(f)
    if t:
        where_parts.append("je.entry_date <= ?")
        params.append(t)
    if region:
        where_parts.append("je.region = ?")
        params.append(region)

    where = " AND ".join(where_parts)

    actuals = {}
    if accounts:
        placeholders = ",".join("?" * len(accounts))
        rows = db.query(
            f"""SELECT a.id,
                       COALESCE(SUM(CASE WHEN je.id IS NOT NULL AND jl.debit > 0 THEN jl.debit ELSE 0 END), 0) actual_debit,
                       COALESCE(SUM(CASE WHEN je.id IS NOT NULL AND jl.credit > 0 THEN jl.credit ELSE 0 END), 0) actual_credit
                FROM accounts a
                LEFT JOIN journal_lines jl ON jl.account_id = a.id
                LEFT JOIN journal_entries je ON je.id = jl.entry_id AND {where}
                WHERE a.id IN ({placeholders})
                GROUP BY a.id""",
            params + [a["id"] for a in accounts],
        )
        actuals = {r["id"]: {"debit": round(r["actual_debit"], 2), "credit": round(r["actual_credit"], 2)} for r in rows}

    results = []
    total_budget = 0
    total_actual = 0
    for a in accounts:
        if acc_type and a["type"] != acc_type:
            continue
        budget = a["budget"]
        act = actuals.get(a["id"], {"debit": 0, "credit": 0})
        if a["type"] in ("مصروفات",):
            actual = act["debit"]
        elif a["type"] in ("إيرادات",):
            actual = act["credit"]
        else:
            actual = act["debit"] - act["credit"]
        actual = round(actual, 2)
        variance = round(budget - actual, 2)
        pct = round((actual / budget * 100) if budget else 0, 1)
        if budget == 0:
            status = "بدون ميزانية"
        elif pct <= 70:
            status = "أقل من المتوقع"
        elif pct <= 90:
            status = "ضمن الخطة"
        elif pct <= 100:
            status = "قريب من الحد"
        elif pct <= 110:
            status = "يزيد قليلاً"
        else:
            status = "تجاوز الحد"
        total_budget += budget
        total_actual += actual
        results.append({
            "id": a["id"], "acc_no": a["acc_no"], "name": a["name"],
            "type": a["type"], "budget": budget, "actual": actual,
            "variance": variance, "pct": pct, "status": status,
        })

    total_var = round(total_budget - total_actual, 2)
    total_pct = round((total_actual / total_budget * 100) if total_budget else 0, 1)
    return jsonify(
        entries=results,
        summary={"budget": total_budget, "actual": total_actual,
                 "variance": total_var, "pct": total_pct},
    )


# ------------------------------------------------------------------
# التقارير المالية: قائمة الدخل / المركز المالي / التدفقات النقدية
# ------------------------------------------------------------------

def _posted_filter_parts(f, t, region):
    parts = ["je.status='posted'"]
    params: list = []
    if region:
        parts.append("je.region=?")
        params.append(region)
    if f:
        parts.append("je.entry_date>=?")
        params.append(f)
    if t:
        parts.append("je.entry_date<=?")
        params.append(t)
    return parts, params


def _rollup_to_parent(rows, keys):
    """الحسابات الفرعية تظهر في القوائم المالية كسطر واحد باسم المجمّع الذي تتبعه"""
    gmap = {g_["id"]: g_ for g_ in db.query("SELECT id, acc_no, name FROM accounts WHERE is_group=1")}
    merged = {}
    for r in rows:
        grp = gmap.get(r.get("parent_id"))
        k = ("g", grp["id"]) if grp else ("a", r["id"])
        m = merged.get(k)
        if m is None:
            src = grp or r
            m = {"id": src["id"], "acc_no": src["acc_no"], "name": src["name"], "type": r["type"]}
            m.update({x: 0.0 for x in keys})
            merged[k] = m
        for x in keys:
            m[x] += r[x] or 0
    return list(merged.values())


def income_query(f, t, region):
    where, params = _posted_filter_parts(f, t, region)
    rows = db.query(
        f"""SELECT a.id, a.acc_no, a.name, a.type, a.parent_id,
                   COALESCE(SUM(CASE WHEN je.id IS NOT NULL THEN jl.debit ELSE 0 END), 0) d,
                   COALESCE(SUM(CASE WHEN je.id IS NOT NULL THEN jl.credit ELSE 0 END), 0) c
            FROM accounts a
            LEFT JOIN journal_lines jl ON jl.account_id = a.id
            LEFT JOIN journal_entries je ON je.id = jl.entry_id AND {' AND '.join(where)}
            WHERE a.type IN ('إيرادات', 'مصروفات') AND a.is_group=0
            GROUP BY a.id
            ORDER BY CAST(a.acc_no AS INTEGER), a.acc_no""",
        params,
    )
    rows = _rollup_to_parent(rows, ("d", "c"))
    revenues, expenses = [], []
    tot_r = tot_e = 0.0
    for r in rows:
        if r["type"] == "إيرادات":
            amt = round(r["c"] - r["d"], 2)
            revenues.append({"acc_no": r["acc_no"], "name": r["name"], "amount": amt})
            tot_r += amt
        else:
            amt = round(r["d"] - r["c"], 2)
            expenses.append({"acc_no": r["acc_no"], "name": r["name"], "amount": amt})
            tot_e += amt
    tot_r, tot_e = round(tot_r, 2), round(tot_e, 2)
    return {"revenues": revenues, "revenues_total": tot_r,
            "expenses": expenses, "expenses_total": tot_e,
            "net": round(tot_r - tot_e, 2)}


def _balances_asof(t, region):
    """الرصيد النهائي لكل الحسابات حتى تاريخ t (+ المنطقة)"""
    where, params = [], []
    if region:
        where.append("je.region=?")
        params.append(region)
    if t:
        where.append("je.entry_date<=?")
        params.append(t)
    cond = (" AND " + " AND ".join(where)) if where else ""
    rows = db.query(
        f"""SELECT a.id, a.acc_no, a.name, a.type, a.parent_id, a.opening_balance ob,
                   COALESCE(SUM(CASE WHEN je.id IS NOT NULL THEN jl.debit - jl.credit ELSE 0 END), 0) mv
            FROM accounts a
            LEFT JOIN journal_lines jl ON jl.account_id = a.id
            LEFT JOIN journal_entries je ON je.id = jl.entry_id
                 AND je.status='posted'{cond}
            WHERE a.is_group=0
            GROUP BY a.id
            ORDER BY CAST(a.acc_no AS INTEGER), a.acc_no""",
        params,
    )
    ob_map = db.opening_map(region)
    for r in rows:
        r["amt"] = ob_map.get(r["id"], 0) + (r["mv"] or 0)
    rows = _rollup_to_parent(rows, ("amt",))
    return {r["acc_no"]: {"id": r["id"], "acc_no": r["acc_no"], "name": r["name"],
                          "type": r["type"], "amount": round(r["amt"], 2)}
            for r in rows}


def balance_query(f, t, region):
    bal = _balances_asof(t, region)
    assets, liab_eq = [], []
    tot_a = tot_l = 0.0
    for a in bal.values():
        if a["type"] == "أصول":
            assets.append(a)
            tot_a += a["amount"]
        elif a["type"] in ("خصوم", "حقوق ملكية"):
            # الرصيد محسوب بالموقّع: مدين (+) / دائن (−).
            # الطبيعي للخصوم/حقوق الملكية أن يكون دائنًا (سالبًا عندنا)،
            # فيُعكس للأع الموجب. الحسابات العكسية (مثل المسحوبات الشخصية)
            # رصيدها مدين (موجب) فيبقى خصمًا بمعكوس إشارته — وهذا محاسبيًا صحيح.
            row = dict(a, amount=round(-a["amount"], 2))
            liab_eq.append(row)
            tot_l += row["amount"]
    net_cum = 0.0
    for a in bal.values():
        if a["type"] == "إيرادات":
            net_cum += -a["amount"]   # الرصيد الدائن لإيراد = قيمة موجبة
        elif a["type"] == "مصروفات":
            net_cum -= a["amount"]    # الرصيد المدين لمصروف
    net_cum = round(net_cum, 2)
    net_period = income_query(f, t, region)["net"]
    total_with_income = round(tot_l + net_cum, 2)
    diff = round(tot_a - total_with_income, 2)
    return {"assets": assets, "assets_total": round(tot_a, 2),
            "liabilities_equity": liab_eq, "liab_equity_total": round(tot_l, 2),
            "net_cumulative": net_cum, "net_period": net_period,
            "total_with_income": total_with_income, "difference": diff,
            "balanced": abs(diff) <= 0.02}


def cashflow_query(f, t, region):
    cash = db.query(
        """SELECT id, acc_no, name FROM accounts
           WHERE type='أصول' AND is_group=0
             AND (name LIKE '%صندوق%' OR name LIKE '%بنك%' OR name LIKE '%نقد%')
           ORDER BY CAST(acc_no AS INTEGER), acc_no"""
    )
    rows, tot = [], {"opening": 0.0, "inflow": 0.0, "outflow": 0.0, "closing": 0.0}
    cf_ob = db.opening_map(region)
    for a in cash:
        opening = cf_ob.get(a["id"], 0)
        if region or f:
            cond, params = ["jl.account_id=?", "je.status='posted'"], [a["id"]]
            if f:
                cond.append("je.entry_date<?")
                params.append(f)
            if region:
                cond.append("je.region=?")
                params.append(region)
            opening += (db.query_one(
                f"SELECT COALESCE(SUM(jl.debit - jl.credit), 0) s FROM journal_lines jl "
                f"JOIN journal_entries je ON je.id = jl.entry_id WHERE {' AND '.join(cond)}",
                params)["s"] or 0)
        inflow = outflow = 0.0
        cond, params = ["jl.account_id=?", "je.status='posted'"], [a["id"]]
        if f:
            cond.append("je.entry_date>=?")
            params.append(f)
        if t:
            cond.append("je.entry_date<=?")
            params.append(t)
        if region:
            cond.append("je.region=?")
            params.append(region)
        s = db.query_one(
            f"""SELECT COALESCE(SUM(CASE WHEN jl.debit > 0 THEN jl.debit ELSE 0 END), 0) i,
                       COALESCE(SUM(CASE WHEN jl.credit > 0 THEN jl.credit ELSE 0 END), 0) o
                FROM journal_lines jl JOIN journal_entries je ON je.id = jl.entry_id
                WHERE {' AND '.join(cond)}""",
            params,
        )
        inflow, outflow = round(s["i"], 2), round(s["o"], 2)
        opening = round(opening, 2)
        closing = round(opening + inflow - outflow, 2)
        rows.append({"acc_no": a["acc_no"], "name": a["name"], "opening": opening,
                     "inflow": inflow, "outflow": outflow, "closing": closing})
        tot["opening"] += opening
        tot["inflow"] += inflow
        tot["outflow"] += outflow
        tot["closing"] += closing
    for k in tot:
        tot[k] = round(tot[k], 2)
    return {"rows": rows, "totals": tot, "net_flow": round(tot["inflow"] - tot["outflow"], 2)}


@app.route("/income-statement")
def income_statement_page():
    return render_template("income_statement.html")


@app.route("/balance-sheet")
def balance_sheet_page():
    return render_template("balance_sheet.html")


@app.route("/cash-flow")
def cash_flow_page():
    return render_template("cash_flow.html")


@app.route("/api/income-statement")
def api_income():
    f = (request.args.get("from") or "").strip()
    t = (request.args.get("to") or "").strip()
    region = (request.args.get("region") or "").strip()
    return jsonify(income_query(f, t, region))


@app.route("/api/balance-sheet")
def api_balance():
    f = (request.args.get("from") or "").strip()
    t = (request.args.get("to") or "").strip()
    region = (request.args.get("region") or "").strip()
    res = balance_query(f, t, region)
    if region:
        res["unallocated"] = db.unallocated_summary()
    return jsonify(res)


@app.route("/api/cash-flow")
def api_cashflow():
    f = (request.args.get("from") or "").strip()
    t = (request.args.get("to") or "").strip()
    region = (request.args.get("region") or "").strip()
    res = cashflow_query(f, t, region)
    if region:
        res["unallocated"] = db.unallocated_summary()
    return jsonify(res)


@app.route("/income-statement/export.xlsx")
def export_income_xlsx():
    f = (request.args.get("from") or "").strip()
    t = (request.args.get("to") or "").strip()
    region = (request.args.get("region") or "").strip()
    data = income_query(f, t, region)
    extra = f"المنطقة: {region}" if region else ""
    buf = xl.export_income(data, db.get_setting("company_name"), extra)
    return send_file(buf, as_attachment=True,
                     download_name="قائمة الدخل.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/balance-sheet/export.xlsx")
def export_balance_xlsx():
    f = (request.args.get("from") or "").strip()
    t = (request.args.get("to") or "").strip()
    region = (request.args.get("region") or "").strip()
    data = balance_query(f, t, region)
    extra = f"المنطقة: {region}" if region else ""
    buf = xl.export_balance(data, db.get_setting("company_name"), extra)
    return send_file(buf, as_attachment=True,
                     download_name="المركز المالي.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/cash-flow/export.xlsx")
def export_cashflow_xlsx():
    f = (request.args.get("from") or "").strip()
    t = (request.args.get("to") or "").strip()
    region = (request.args.get("region") or "").strip()
    data = cashflow_query(f, t, region)
    extra = f"المنطقة: {region}" if region else ""
    buf = xl.export_cashflow(data, db.get_setting("company_name"), extra)
    return send_file(buf, as_attachment=True,
                     download_name="التدفقات النقدية.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ------------------------------------------------------------------
# شجرة الحسابات
# ------------------------------------------------------------------

TYPE_LABELS = ["أصول", "خصوم", "حقوق ملكية", "إيرادات", "مصروفات"]

SUB_GROUP_LABELS = {
    "أصول": {"11": "أصول متداولة", "12": "حسابات مدينة", "13": "مخزون",
              "14": "أصول ثابتة", "15": "أخرى"},
    "خصوم": {"21": "خصوم متداولة", "22": "خصوم طويلة الأجل", "25": "أخرى"},
    "حقوق ملكية": {"31": "رأس المال والأرباح", "39": "أخرى"},
    "إيرادات": {"41": "إيرادات التشغيل", "42": "إيرادات أخرى", "49": "أخرى"},
    "مصروفات": {"51": "رواتب وأجور", "52": "خدمات", "53": "مصاريف إدارية",
                 "54": "سفر ومهمات", "55": "صرفيات أخرى", "59": "أخرى"},
}


@app.route("/api/accounts/tree")
def api_accounts_tree():
    ordered, by_id = db.account_hierarchy()
    tot = _account_totals(ordered, by_id)
    pos = {a["id"]: i for i, a in enumerate(ordered)}

    def node(a):
        return {"id": a["id"], "acc_no": a["acc_no"], "name": a["name"], "type": a["type"],
                "budget": a["budget"], "is_group": bool(a["is_group"]), "virtual": False,
                "balance": round(tot[a["id"]][1], 2),
                "children": [node(by_id[c]) for c in sorted(a["children"], key=pos.get)]}

    tree = []
    for t in TYPE_LABELS:
        roots = [a for a in ordered if a["depth"] == 0 and a["type"] == t]
        if not roots:
            continue
        nodes, virtual = [], {}
        for a in roots:
            if a["is_group"]:     # مجمّع حقيقي (مثل العملاء / الموردين)
                n = node(a)
                n["code"] = str(a["acc_no"])[:2]
                nodes.append(n)
            else:                 # حسابات بلا مجمّع: تُجمَّع للعرض حسب أول رقمين
                code = str(a["acc_no"])[:2]
                label = SUB_GROUP_LABELS.get(t, {}).get(code, "حسابات عامة")
                virtual.setdefault((code, label), []).append(node(a))
        for (code, label), items in virtual.items():
            nodes.append({"code": code, "label": label, "is_group": True, "virtual": True,
                          "balance": round(sum(i["balance"] for i in items), 2), "children": items})
        nodes.sort(key=lambda n: (n["code"], n.get("acc_no", "")))
        tree.append({"type": t, "is_type": True,
                     "balance": round(sum(n["balance"] for n in nodes), 2), "children": nodes})
    return jsonify(tree=tree)


# ------------------------------------------------------------------
# لوحة التحكم
# ------------------------------------------------------------------

@app.route("/api/dashboard")
def api_dashboard():
    stats = {
        "accounts": db.query_one("SELECT COUNT(*) c FROM accounts")["c"],
        "entries": db.query_one("SELECT COUNT(*) c FROM journal_entries")["c"],
        "drafts": db.query_one("SELECT COUNT(*) c FROM journal_entries WHERE status='draft'")["c"],
    }
    sums = db.query_one(
        """SELECT COALESCE(SUM(jl.debit),0) d, COALESCE(SUM(jl.credit),0) c
           FROM journal_lines jl JOIN journal_entries je ON je.id=jl.entry_id
           WHERE je.status='posted'"""
    )
    stats["total_debit"] = round(sums["d"], 2)
    stats["total_credit"] = round(sums["c"], 2)
    recent_ids = db.query(
        "SELECT id FROM journal_entries ORDER BY id DESC LIMIT 8"
    )
    recent = [_entry_full(r["id"]) for r in recent_ids]
    return jsonify(stats=stats, recent=[e for e in recent if e])


# ------------------------------------------------------------------
# المستخدمون والإعدادات
# ------------------------------------------------------------------

@app.route("/api/users", methods=["POST"])
@admin_required
def api_users_create():
    d = request.json or {}
    username = _sanitize((d.get("username") or "").strip().lower())
    full_name = _sanitize((d.get("full_name") or "").strip())
    role = d.get("role") if d.get("role") in ROLES else "accountant"
    password = d.get("password") or ""
    if not username or not full_name or len(password) < 8:
        return jsonify(error="بيانات غير مكتملة (كلمة المرور 8 أحرف على الأقل)"), 400
    if not re.search(r'[A-Za-z]', password) or not re.search(r'\d', password):
        return jsonify(error="كلمة المرور يجب أن تحتوي على حروف وأرقام"), 400
    if db.query_one("SELECT id FROM users WHERE username=?", (username,)):
        return jsonify(error="اسم المستخدم موجود بالفعل"), 400
    security_question = _sanitize((d.get("security_question") or "").strip())
    security_answer_hash = ""
    answer = d.get("security_answer") or ""
    if security_question:
        if not answer.strip():
            return jsonify(error="اكتب إجابة سؤال الأمان"), 400
        security_answer_hash = generate_password_hash(answer.strip())
    db.execute(
        "INSERT INTO users (username, password_hash, full_name, role, security_question, security_answer_hash) VALUES (?,?,?,?,?,?)",
        (username, generate_password_hash(password), full_name, role,
         security_question, security_answer_hash),
    )
    db.audit(g.user["full_name"], "إضافة مستخدم", f"{username} ({ROLES[role]})")
    return jsonify(ok=True)


@app.route("/api/users/<int:uid>/security", methods=["POST"])
@admin_required
def api_users_security(uid):
    """تحديث سؤال الأمان وإجابته لمستخدم (يستخدمه المدير من صفحة المستخدمين)."""
    d = request.json or {}
    u = db.query_one("SELECT * FROM users WHERE id=?", (uid,))
    if not u:
        return jsonify(error="المستخدم غير موجود"), 404
    security_question = _sanitize((d.get("security_question") or "").strip())
    if not security_question:
        return jsonify(error="اكتب سؤال الأمان"), 400
    answer = (d.get("security_answer") or "").strip()
    if not answer:
        return jsonify(error="اكتب إجابة سؤال الأمان"), 400
    db.execute(
        "UPDATE users SET security_question=?, security_answer_hash=? WHERE id=?",
        (security_question, generate_password_hash(answer), uid),
    )
    db.audit(g.user["full_name"], "تحديث سؤال أمان", u["username"])
    return jsonify(ok=True)


@app.route("/api/users/<int:uid>/password", methods=["POST"])
@admin_required
def api_users_password(uid):
    d = request.json or {}
    password = d.get("password") or ""
    if len(password) < 8:
        return jsonify(error="كلمة المرور 8 أحرف على الأقل"), 400
    if not re.search(r'[A-Za-z]', password) or not re.search(r'\d', password):
        return jsonify(error="كلمة المرور يجب أن تحتوي على حروف وأرقام"), 400
    u = db.query_one("SELECT * FROM users WHERE id=?", (uid,))
    if not u:
        return jsonify(error="المستخدم غير موجود"), 404
    db.execute("UPDATE users SET password_hash=? WHERE id=?",
               (generate_password_hash(password), uid))
    db.audit(g.user["full_name"], "تغيير كلمة مرور", u["username"])
    return jsonify(ok=True)


@app.route("/api/users/<int:uid>", methods=["DELETE"])
@admin_required
def api_users_delete(uid):
    if uid == g.user["id"]:
        return jsonify(error="لا يمكنك حذف نفسك"), 400
    admins = db.query("SELECT id FROM users WHERE role='admin'")
    u = db.query_one("SELECT * FROM users WHERE id=?", (uid,))
    if not u:
        return jsonify(error="المستخدم غير موجود"), 404
    if u["role"] == "admin" and len(admins) <= 1:
        return jsonify(error="لا يمكن حذف آخر مدير نظام"), 400
    db.execute("DELETE FROM users WHERE id=?", (uid,))
    db.audit(g.user["full_name"], "حذف مستخدم", u["username"])
    return jsonify(ok=True)


@app.route("/api/me/password", methods=["POST"])
def api_me_password():
    d = request.json or {}
    old = d.get("old") or ""
    new = d.get("new") or ""
    if not check_password_hash(g.user["password_hash"], old):
        return jsonify(error="كلمة المرور الحالية غير صحيحة"), 400
    if len(new) < 8:
        return jsonify(error="كلمة المرور الجديدة 8 أحرف على الأقل"), 400
    if new == old:
        return jsonify(error="كلمة المرور الجديدة مختلفة عن الحالية"), 400
    if not re.search(r'[A-Za-z]', new) or not re.search(r'\d', new):
        return jsonify(error="كلمة المرور يجب أن تحتوي على حروف وأرقام"), 400
    db.execute("UPDATE users SET password_hash=? WHERE id=?",
               (generate_password_hash(new), g.user["id"]))
    db.audit(g.user["full_name"], "تغيير كلمة مروره الشخصية")
    return jsonify(ok=True)


# ------------------------------------------------------------------
# APIs — إدارة المناطق
# ------------------------------------------------------------------

@app.route("/api/regions", methods=["GET"])
@admin_required
def api_regions_list():
    return jsonify(regions=db.get_all_regions())


@app.route("/api/regions", methods=["POST"])
@admin_required
def api_regions_add():
    d = request.json or {}
    rid, err = db.add_region(d.get("name", ""))
    if err:
        return jsonify(error=err), 400
    db.audit(g.user["full_name"], "إضافة منطقة", d.get("name", "").strip())
    return jsonify(ok=True, id=rid)


@app.route("/api/regions/<int:rid>", methods=["PUT"])
@admin_required
def api_regions_rename(rid):
    d = request.json or {}
    err = db.rename_region(rid, d.get("name", ""))
    if err:
        return jsonify(error=err), 400
    db.audit(g.user["full_name"], "تعديل منطقة", d.get("name", "").strip())
    return jsonify(ok=True)


@app.route("/api/regions/<int:rid>/deactivate", methods=["POST"])
@admin_required
def api_regions_deactivate(rid):
    err = db.deactivate_region(rid)
    if err:
        return jsonify(error=err), 400
    db.audit(g.user["full_name"], "تعطيل منطقة", str(rid))
    return jsonify(ok=True)


@app.route("/api/regions/<int:rid>/activate", methods=["POST"])
@admin_required
def api_regions_activate(rid):
    err = db.activate_region(rid)
    if err:
        return jsonify(error=err), 400
    db.audit(g.user["full_name"], "تفعيل منطقة", str(rid))
    return jsonify(ok=True)


@app.route("/api/regions/<int:rid>", methods=["DELETE"])
@admin_required
def api_regions_delete(rid):
    err = db.delete_region(rid)
    if err:
        return jsonify(error=err), 400
    db.audit(g.user["full_name"], "حذف منطقة", str(rid))
    return jsonify(ok=True)


@app.route("/api/settings", methods=["POST"])
@admin_required
def api_settings():
    d = request.json or {}
    company = (d.get("company_name") or "").strip() or "اسم الشركة"
    pf = (d.get("period_from") or "").strip()
    pt = (d.get("period_to") or "").strip()
    for v in (pf, pt):
        if v:
            try:
                datetime.strptime(v, "%Y-%m-%d")
            except ValueError:
                return jsonify(error="صيغة تاريخ الفترة غير صحيحة"), 400
    db.set_setting("company_name", company)
    if pf:
        db.set_setting("period_from", pf)
    if pt:
        db.set_setting("period_to", pt)
    db.audit(g.user["full_name"], "تعديل الإعدادات", company)
    return jsonify(ok=True)


# ------------------------------------------------------------------
# النسخ الاحتياطي
# ------------------------------------------------------------------

@app.route("/api/backup", methods=["POST"])
@admin_required
def api_backup_create():
    try:
        name = db.create_backup(prefix="manual")
    except Exception as e:
        return jsonify(error=f"فشل إنشاء النسخة: {e}"), 500
    db.audit(g.user["full_name"], "نسخة احتياطية يدوية", name)
    return jsonify(ok=True, name=name)


@app.route("/api/backups")
@admin_required
def api_backups_list():
    return jsonify(backups=db.list_backups())


@app.route("/api/backups/<name>")
@admin_required
def api_backup_download(name):
    import re as _re
    if not db.SAFE_BACKUP_NAME.match(name):
        abort(400)
    path = db.BACKUP_DIR / name
    if not path.exists():
        abort(404)
    return send_file(path, as_attachment=True, download_name=name)


@app.route("/api/restore/<name>", methods=["POST"])
@admin_required
def api_backup_restore(name):
    try:
        db.restore_backup(name)
    except (ValueError, FileNotFoundError) as e:
        return jsonify(error=f"فشل الاستعادة: {e}"), 400
    except Exception as e:
        return jsonify(error=f"فشل الاستعادة: {e}"), 500
    db.audit(g.user["full_name"], "استعادة نسخة احتياطية", name)
    return jsonify(ok=True, message="تمت الاستعادة بنجاح — أعد تسجيل الدخول")


@app.route("/api/restore-file", methods=["POST"])
@admin_required
def api_backup_restore_file():
    """استعادة من ملف .db يختاره المستخدم من جهازه (يُحفظ كنسخة ثم يُستعاد)."""
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="اختر ملف النسخة الاحتياطية أولًا"), 400
    data = f.read()
    if len(data) < 20 or data[:16] != b"SQLite format 3\x00":
        return jsonify(error="الملف غير صالح — ليس ملف قاعدة بيانات SQLite"), 400
    db.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = db.datetime_now().strftime("%Y-%m-%d_%H%M%S")
    dest = db.BACKUP_DIR / f"manual-upload-{ts}.db"
    dest.write_bytes(data)
    try:
        pre = db.restore_backup(dest.name)
    except Exception as e:
        try:
            dest.unlink()
        except OSError:
            pass
        return jsonify(error=f"فشل الاستعادة من الملف: {e}"), 500
    db.audit(g.user["full_name"], "استعادة نسخة من ملف مرفوع", dest.name)
    msg = "تمت الاستعادة من الملف بنجاح — أعد تسجيل الدخول"
    if pre:
        msg += f" (حُفظت نسخة أمان قبل الاستعادة: {pre})"
    return jsonify(ok=True, message=msg)


# ------------------------------------------------------------------
# التصدير والقوالب
# ------------------------------------------------------------------

def _subtitle(extra_parts):
    pf, pt = db.get_setting("period_from"), db.get_setting("period_to")
    parts = [db.get_setting("company_name")]
    if pf or pt:
        parts.append(f"الفترة من {xl.fmt_date(pf)} إلى {xl.fmt_date(pt)}")
    for p in extra_parts:
        if p:
            parts.append(p)
    return parts


@app.route("/journal/export.xlsx")
def export_journal_xlsx():
    where, args_ = journal_filters(request.args)
    ids = db.query(
        f"""SELECT je.id FROM journal_entries je {where}
            ORDER BY je.entry_date, CAST(je.movement_no AS INTEGER)""",
        args_,
    )
    entries = [e for e in (_entry_full(r["id"]) for r in ids) if e]
    region = request.args.get("region", "")
    buf = xl.export_journal(entries, db.get_setting("company_name"),
                            f"المنطقة: {region}" if region else "")
    return send_file(buf, as_attachment=True,
                     download_name="دفتر اليومية.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/ledger/export.xlsx")
def export_ledger_xlsx():
    acc_no = (request.args.get("acc_no") or "").strip()
    f = (request.args.get("from") or "").strip()
    t = (request.args.get("to") or "").strip()
    region = (request.args.get("region") or "").strip()
    result, err = ledger_query(acc_no, f, t, region)
    if err:
        abort(404)
    extra = f"المنطقة: {region}" if region else ""
    buf = xl.export_ledger(result["account"], result["opening"], result["rows"],
                           result["totals"], db.get_setting("company_name"), extra)
    return send_file(buf, as_attachment=True,
                     download_name=f"الأستاذ العام - {result['account']['name']}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/trial-balance/export.xlsx")
def export_trial_xlsx():
    f = (request.args.get("from") or "").strip()
    t = (request.args.get("to") or "").strip()
    region = (request.args.get("region") or "").strip()
    data = trial_query(f, t, region)
    extra = f"المنطقة: {region}" if region else ""
    xrows = [[r[0], "— " * r[9] + r[1] + (" (مجمّع)" if r[8] else "")] + r[2:8] for r in data["rows"]]
    buf = xl.export_trial(xrows, data["totals"],
                          db.get_setting("company_name"), extra)
    return send_file(buf, as_attachment=True,
                     download_name="ميزان المراجعة.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/budget/export.xlsx")
def export_budget_xlsx():
    f = (request.args.get("from") or "").strip()
    t = (request.args.get("to") or "").strip()
    region = (request.args.get("region") or "").strip()
    acc_type = (request.args.get("type") or "").strip()

    accounts = db.query(
        "SELECT id, acc_no, name, type, budget FROM accounts WHERE is_group=0 ORDER BY CAST(acc_no AS INTEGER), acc_no"
    )
    where_parts = ["je.status='posted'"]
    params: list = []
    if f:
        where_parts.append("je.entry_date >= ?")
        params.append(f)
    if t:
        where_parts.append("je.entry_date <= ?")
        params.append(t)
    if region:
        where_parts.append("je.region = ?")
        params.append(region)
    where = " AND ".join(where_parts)

    actuals = {}
    if accounts:
        placeholders = ",".join("?" * len(accounts))
        rows = db.query(
            f"""SELECT a.id,
                       COALESCE(SUM(CASE WHEN je.id IS NOT NULL AND jl.debit > 0 THEN jl.debit ELSE 0 END), 0) actual_debit,
                       COALESCE(SUM(CASE WHEN je.id IS NOT NULL AND jl.credit > 0 THEN jl.credit ELSE 0 END), 0) actual_credit
                FROM accounts a
                LEFT JOIN journal_lines jl ON jl.account_id = a.id
                LEFT JOIN journal_entries je ON je.id = jl.entry_id AND {where}
                WHERE a.id IN ({placeholders})
                GROUP BY a.id""",
            params + [a["id"] for a in accounts],
        )
        actuals = {r["id"]: {"debit": round(r["actual_debit"], 2), "credit": round(r["actual_credit"], 2)} for r in rows}

    entries = []
    total_budget = 0
    total_actual = 0
    for a in accounts:
        if acc_type and a["type"] != acc_type:
            continue
        budget = a["budget"]
        act = actuals.get(a["id"], {"debit": 0, "credit": 0})
        if a["type"] in ("مصروفات",):
            actual = act["debit"]
        elif a["type"] in ("إيرادات",):
            actual = act["credit"]
        else:
            actual = act["debit"] - act["credit"]
        actual = round(actual, 2)
        variance = round(budget - actual, 2)
        pct = round((actual / budget * 100) if budget else 0, 1)
        if budget == 0:
            status = "بدون ميزانية"
        elif pct <= 70:
            status = "أقل من المتوقع"
        elif pct <= 90:
            status = "ضمن الخطة"
        elif pct <= 100:
            status = "قريب من الحد"
        elif pct <= 110:
            status = "يزيد قليلاً"
        else:
            status = "تجاوز الحد"
        total_budget += budget
        total_actual += actual
        entries.append({"acc_no": a["acc_no"], "name": a["name"], "type": a["type"],
                         "budget": budget, "actual": actual, "variance": variance,
                         "pct": pct, "status": status})

    total_var = round(total_budget - total_actual, 2)
    total_pct = round((total_actual / total_budget * 100) if total_budget else 0, 1)
    summary = {"budget": total_budget, "actual": total_actual, "variance": total_var, "pct": total_pct}
    extra = f"المنطقة: {region}" if region else ""
    buf = xl.export_budget(entries, summary, db.get_setting("company_name"), extra)
    return send_file(buf, as_attachment=True,
                     download_name="الموازنة التقديرية.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/accounts/export.xlsx")
def export_accounts_xlsx():
    ordered, by_id = db.account_hierarchy()
    accounts = [dict(a, parent_no=by_id[a["parent_id"]]["acc_no"] if a["parent_id"] in by_id else "",
                     opening_signed=a["opening_balance"] or 0,
                     opening_balance=db.from_signed(a["type"], a["opening_balance"]))
                for a in ordered]
    buf = xl.export_accounts(accounts, db.get_setting("company_name"))
    return send_file(buf, as_attachment=True,
                     download_name="دليل حسابات.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/templates/accounts.xlsx")
def template_accounts():
    return send_file(xl.blank_template_accounts(), as_attachment=True,
                     download_name="دليل حسابات.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/templates/journal.xlsx")
def template_journal():
    return send_file(xl.blank_template_journal(), as_attachment=True,
                     download_name="دفتر اليومية.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ------------------------------------------------------------------
# الأصول الثابتة والإهلاك التلقائي
# ------------------------------------------------------------------

def _acc_row(acc_id):
    try:
        return db.query_one("SELECT id, acc_no, name, type, is_group FROM accounts WHERE id=?", (int(acc_id or 0),))
    except (TypeError, ValueError):
        return None


def _check_asset_accounts(asset_id_, accum_id, expense_id):
    """يتأكد أن الحسابات الثلاثة موجودة وفرعية (غير مجمّعة) وبأنواع منطقية. يرجع رسالة خطأ أو None."""
    for label, aid, types in (("حساب الأصل", asset_id_, ("أصول",)),
                              ("حساب مجمع الإهلاك", accum_id, ("أصول",)),
                              ("حساب مصروف الإهلاك", expense_id, ("مصروفات",))):
        a = _acc_row(aid)
        if not a:
            return f"{label} غير محدد أو غير موجود"
        if a["is_group"]:
            return f"{label} ({a['acc_no']}) مجمّع ولا يمكن الترحيل عليه — اختر حسابًا فرعيًا"
        if a["type"] not in types:
            return f"{label} ({a['acc_no']}) نوعه «{a['type'] or 'بدون'}» والمطلوب «{types[0]}»"
    return None


def _num(d, key, default=0.0):
    v = d.get(key)
    if v in (None, ""):
        return default
    return float(v)


# ---- فئات الأصول ----

def _category_payload(d):
    name = (d.get("name") or "").strip()
    if not name:
        return None, "اسم الفئة مطلوب"
    try:
        rate = _num(d, "rate", 10)
    except (TypeError, ValueError):
        return None, "نسبة الإهلاك غير صحيحة"
    if not (0 < rate <= 100):
        return None, "نسبة الإهلاك السنوية يجب أن تكون بين 0 و100"
    method = d.get("method") or "straight"
    if method not in fa.METHODS:
        return None, "طريقة الإهلاك غير صحيحة"
    ids = [d.get("asset_account_id"), d.get("accum_account_id"), d.get("expense_account_id")]
    err = _check_asset_accounts(*ids)
    if err:
        return None, err
    return {"name": name, "rate": rate, "method": method,
            "a": int(ids[0]), "c": int(ids[1]), "e": int(ids[2])}, None


@app.route("/assets")
def assets_page():
    return render_template("assets.html")


@app.route("/api/asset-categories")
def api_asset_categories():
    rows = db.query(
        """SELECT c.*, (SELECT COUNT(*) FROM fixed_assets WHERE category_id=c.id) AS assets_count,
                  a.acc_no AS asset_no, a.name AS asset_name, ac.acc_no AS accum_no, ac.name AS accum_name,
                  e.acc_no AS expense_no, e.name AS expense_name
           FROM asset_categories c
           LEFT JOIN accounts a ON a.id=c.asset_account_id
           LEFT JOIN accounts ac ON ac.id=c.accum_account_id
           LEFT JOIN accounts e ON e.id=c.expense_account_id
           ORDER BY c.id""")
    return jsonify(categories=rows, methods=fa.METHODS)


@app.route("/api/asset-categories", methods=["POST"])
@require_write
def api_asset_categories_create():
    c, err = _category_payload(request.json or {})
    if err:
        return jsonify(error=err), 400
    if db.query_one("SELECT id FROM asset_categories WHERE name=?", (c["name"],)):
        return jsonify(error="اسم الفئة موجود بالفعل"), 400
    cid = db.execute(
        "INSERT INTO asset_categories (name, rate, method, asset_account_id, accum_account_id, expense_account_id) "
        "VALUES (?,?,?,?,?,?)", (c["name"], c["rate"], c["method"], c["a"], c["c"], c["e"]))
    db.audit(g.user["full_name"], "إضافة فئة أصول", c["name"])
    return jsonify(ok=True, id=cid)


@app.route("/api/asset-categories/<int:cid>", methods=["PUT"])
@require_write
def api_asset_categories_update(cid):
    if not db.query_one("SELECT id FROM asset_categories WHERE id=?", (cid,)):
        return jsonify(error="الفئة غير موجودة"), 404
    c, err = _category_payload(request.json or {})
    if err:
        return jsonify(error=err), 400
    if db.query_one("SELECT id FROM asset_categories WHERE name=? AND id<>?", (c["name"], cid)):
        return jsonify(error="اسم الفئة مستخدم في فئة أخرى"), 400
    db.execute(
        "UPDATE asset_categories SET name=?, rate=?, method=?, asset_account_id=?, accum_account_id=?, "
        "expense_account_id=? WHERE id=?", (c["name"], c["rate"], c["method"], c["a"], c["c"], c["e"], cid))
    db.audit(g.user["full_name"], "تعديل فئة أصول", f"{c['name']} (التعديل يسري على الأصول الجديدة فقط)")
    return jsonify(ok=True)


@app.route("/api/asset-categories/<int:cid>", methods=["DELETE"])
@require_write
def api_asset_categories_delete(cid):
    cat = db.query_one("SELECT name FROM asset_categories WHERE id=?", (cid,))
    if not cat:
        return jsonify(error="الفئة غير موجودة"), 404
    if db.query_one("SELECT 1 x FROM fixed_assets WHERE category_id=? LIMIT 1", (cid,)):
        return jsonify(error="لا يمكن حذف فئة عليها أصول"), 400
    db.execute("DELETE FROM asset_categories WHERE id=?", (cid,))
    db.audit(g.user["full_name"], "حذف فئة أصول", cat["name"])
    return jsonify(ok=True)


# ---- الأصول ----

def _gl_reconciliation():
    """مقارنة سجل الأصول بأرصدة الأستاذ لحسابات الأصل/المجمّع المستخدمة (كل الفروع، أرصدة مرحّلة)."""
    mv = _movements_map()
    ob = {r["id"]: r["opening_balance"] or 0 for r in db.query("SELECT id, opening_balance FROM accounts")}

    def bal(ids):
        return round(sum(ob.get(i, 0) + mv.get(i, 0) for i in ids), 2)
    a_ids = {r["asset_account_id"] for r in db.query("SELECT DISTINCT asset_account_id FROM fixed_assets")}
    c_ids = {r["accum_account_id"] for r in db.query("SELECT DISTINCT accum_account_id FROM fixed_assets")}
    if not a_ids:
        return None
    reg = db.query_one(
        """SELECT COALESCE(SUM(fa.cost),0) cost,
                  COALESCE(SUM(fa.opening_accum),0) + COALESCE((SELECT SUM(d.amount) FROM asset_depreciation d
                      JOIN fixed_assets f2 ON f2.id=d.asset_id WHERE f2.status='active'),0) accum
           FROM fixed_assets fa WHERE fa.status='active'""")
    gl_cost, gl_accum = bal(a_ids), -bal(c_ids)
    return {"gl_cost": gl_cost, "gl_accum": gl_accum,
            "reg_cost": round(reg["cost"], 2), "reg_accum": round(reg["accum"], 2),
            "cost_diff": round(gl_cost - reg["cost"], 2), "accum_diff": round(gl_accum - reg["accum"], 2)}


@app.route("/api/assets")
def api_assets():
    conn = db.connect()
    try:
        rows, tot = fa.register(
            conn, region=request.args.get("region") or None,
            category_id=request.args.get("category_id") or None,
            status=request.args.get("status") or None,
            q=(request.args.get("q") or "").strip() or None,
            asof=request.args.get("asof") or None)
    finally:
        conn.close()
    out = {"assets": rows, "totals": tot, "methods": fa.METHODS}
    if not request.args.get("region") and not request.args.get("asof"):
        out["gl"] = _gl_reconciliation()
    return jsonify(out)


@app.route("/api/assets/next-code")
def api_assets_next_code():
    conn = db.connect()
    try:
        return jsonify(code=fa.next_code(conn))
    finally:
        conn.close()


def _asset_payload(d, existing=None):
    name = (d.get("name") or "").strip()
    if not name:
        return None, "اسم الأصل مطلوب"
    region = (d.get("region") or "").strip()
    if region not in db.load_regions():
        return None, "اختر الفرع/المنطقة الصحيحة"
    cat = db.query_one("SELECT * FROM asset_categories WHERE id=?", (d.get("category_id") or 0,))
    if not cat:
        return None, "اختر فئة الأصل"
    pdate = (d.get("purchase_date") or "").strip()
    if not fa.valid_date(pdate):
        return None, "تاريخ الشراء غير صحيح"
    try:
        cost = round(_num(d, "cost"), 2)
        salvage = round(_num(d, "salvage_value"), 2)
        opening = round(_num(d, "opening_accum"), 2)
        rate = _num(d, "rate", cat["rate"])
    except (TypeError, ValueError):
        return None, "قيم رقمية غير صحيحة"
    if cost <= 0:
        return None, "تكلفة الأصل يجب أن تكون أكبر من صفر"
    if salvage < 0 or salvage >= cost:
        return None, "القيمة التخريدية يجب أن تكون أقل من التكلفة"
    if opening < 0 or opening > cost - salvage + 0.004:
        return None, "مجمع الإهلاك السابق لا يمكن أن يتجاوز (التكلفة − الخردة)"
    if not (0 < rate <= 100):
        return None, "نسبة الإهلاك السنوية يجب أن تكون بين 0 و100"
    method = d.get("method") or cat["method"]
    if method not in fa.METHODS:
        return None, "طريقة الإهلاك غير صحيحة"
    dep_start = (d.get("dep_start") or "").strip() or pdate[:7]
    if not fa.PERIOD_RE.match(dep_start):
        return None, "شهر بداية الإهلاك غير صحيح (YYYY-MM)"
    if dep_start < pdate[:7]:
        return None, "بداية الإهلاك لا يمكن أن تسبق شهر الشراء"
    ids = [d.get("asset_account_id") or cat["asset_account_id"],
           d.get("accum_account_id") or cat["accum_account_id"],
           d.get("expense_account_id") or cat["expense_account_id"]]
    err = _check_asset_accounts(*ids)
    if err:
        return None, err + " — حدّد حسابات الفئة أولًا من تبويب «الفئات»"
    return {"name": name, "region": region, "category_id": cat["id"], "purchase_date": pdate,
            "dep_start": dep_start, "cost": cost, "salvage": salvage, "opening": opening,
            "rate": rate, "method": method, "a": int(ids[0]), "c": int(ids[1]), "e": int(ids[2]),
            "serial_no": (d.get("serial_no") or "").strip(), "location": (d.get("location") or "").strip(),
            "notes": (d.get("notes") or "").strip()}, None


@app.route("/api/assets", methods=["POST"])
@require_write
def api_assets_create():
    d = request.json or {}
    p, err = _asset_payload(d)
    if err:
        return jsonify(error=err), 400
    pay_id = None
    if d.get("create_entry"):
        pay = _acc_row(d.get("pay_account_id"))
        if not pay or pay["is_group"]:
            return jsonify(error="اختر حساب السداد (صندوق/بنك/مورد) لقيد الشراء — يجب أن يكون حسابًا فرعيًا"), 400
        if pay["id"] == p["a"]:
            return jsonify(error="حساب السداد لا يمكن أن يكون نفس حساب الأصل"), 400
        pay_id = pay["id"]
    conn = db.connect()
    try:
        with conn:
            code = (d.get("code") or "").strip() or fa.next_code(conn)
            if conn.execute("SELECT 1 FROM fixed_assets WHERE code=?", (code,)).fetchone():
                return jsonify(error=f"كود الأصل {code} مستخدم بالفعل"), 400
            eid = None
            if pay_id:
                eid, _ = db.insert_entry(
                    conn, entry_date=p["purchase_date"], region=p["region"],
                    description=f"شراء أصل ثابت: {p['name']} ({code})",
                    lines=[{"account_id": p["a"], "debit": p["cost"], "credit": 0},
                           {"account_id": pay_id, "debit": 0, "credit": p["cost"]}],
                    status="posted", entry_type="عادي", created_by=g.user["id"])
            cur = conn.execute(
                """INSERT INTO fixed_assets (code, name, category_id, region, purchase_date, dep_start, cost,
                       salvage_value, opening_accum, rate, method, asset_account_id, accum_account_id,
                       expense_account_id, serial_no, location, notes, purchase_entry_id, created_by)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (code, p["name"], p["category_id"], p["region"], p["purchase_date"], p["dep_start"], p["cost"],
                 p["salvage"], p["opening"], p["rate"], p["method"], p["a"], p["c"], p["e"],
                 p["serial_no"], p["location"], p["notes"], eid, g.user["id"]))
            aid = cur.lastrowid
    finally:
        conn.close()
    db.audit(g.user["full_name"], "إضافة أصل ثابت",
             f"{code} - {p['name']} | {p['region']} | تكلفة {p['cost']:,.2f}" + (" | مع قيد الشراء" if pay_id else ""))
    return jsonify(ok=True, id=aid, code=code, purchase_entry=bool(pay_id))


@app.route("/api/assets/<int:aid>", methods=["PUT"])
@require_write
def api_assets_update(aid):
    cur = db.query_one("SELECT * FROM fixed_assets WHERE id=?", (aid,))
    if not cur:
        return jsonify(error="الأصل غير موجود"), 404
    d = request.json or {}
    p, err = _asset_payload(d)
    if err:
        return jsonify(error=err), 400
    has_dep = db.query_one("SELECT 1 x FROM asset_depreciation WHERE asset_id=? LIMIT 1", (aid,))
    if has_dep or cur["status"] == "disposed":
        locked = [("category_id", "الفئة"), ("purchase_date", "تاريخ الشراء"), ("dep_start", "بداية الإهلاك"),
                  ("cost", "التكلفة"), ("rate", "النسبة"), ("method", "الطريقة"),
                  ("a", "حساب الأصل"), ("c", "حساب المجمّع"), ("e", "حساب المصروف")]
        keymap = {"a": "asset_account_id", "c": "accum_account_id", "e": "expense_account_id"}
        for k, label in locked:
            old = cur[keymap.get(k, k)]
            if str(old) != str(p[k]) and not (isinstance(old, float) and abs(old - p[k]) < 0.005):
                return jsonify(error=f"لا يمكن تغيير {label} بعد بدء الإهلاك أو التصرف — ألغِ الإهلاك أولًا. "
                                     "المسموح: الاسم والفرع والرقم التسلسلي والموقع والملاحظات"), 400
        if abs(cur["salvage_value"] - p["salvage"]) > 0.004 or abs(cur["opening_accum"] - p["opening"]) > 0.004:
            return jsonify(error="لا يمكن تغيير القيمة التخريدية أو مجمع الإهلاك السابق بعد بدء الإهلاك"), 400
    code = (d.get("code") or "").strip() or cur["code"]
    if db.query_one("SELECT id FROM fixed_assets WHERE code=? AND id<>?", (code, aid)):
        return jsonify(error=f"كود الأصل {code} مستخدم بالفعل"), 400
    db.execute(
        """UPDATE fixed_assets SET code=?, name=?, category_id=?, region=?, purchase_date=?, dep_start=?, cost=?,
               salvage_value=?, opening_accum=?, rate=?, method=?, asset_account_id=?, accum_account_id=?,
               expense_account_id=?, serial_no=?, location=?, notes=? WHERE id=?""",
        (code, p["name"], p["category_id"], p["region"], p["purchase_date"], p["dep_start"], p["cost"],
         p["salvage"], p["opening"], p["rate"], p["method"], p["a"], p["c"], p["e"],
         p["serial_no"], p["location"], p["notes"], aid))
    note = ""
    if cur["region"] != p["region"]:
        note = f" | نُقل من {cur['region']} إلى {p['region']} (الإهلاك القادم على الفرع الجديد)"
    db.audit(g.user["full_name"], "تعديل أصل ثابت", f"{code} - {p['name']}{note}")
    return jsonify(ok=True)


@app.route("/api/assets/<int:aid>", methods=["DELETE"])
@require_write
def api_assets_delete(aid):
    a = db.query_one("SELECT * FROM fixed_assets WHERE id=?", (aid,))
    if not a:
        return jsonify(error="الأصل غير موجود"), 404
    if a["status"] == "disposed":
        return jsonify(error="الأصل متصرَّف فيه — ألغِ التصرف أولًا"), 400
    if db.query_one("SELECT 1 x FROM asset_depreciation WHERE asset_id=? LIMIT 1", (aid,)):
        return jsonify(error="عليه أقساط إهلاك مسجّلة — ألغِ الإهلاك أولًا من تبويب «الإهلاك»"), 400
    db.execute("DELETE FROM fixed_assets WHERE id=?", (aid,))
    db.audit(g.user["full_name"], "حذف أصل ثابت",
             f"{a['code']} - {a['name']}" + (" (قيد الشراء لم يُحذف — راجعه في دفتر اليومية)" if a["purchase_entry_id"] else ""))
    return jsonify(ok=True, purchase_entry_kept=bool(a["purchase_entry_id"]))


@app.route("/api/assets/<int:aid>/schedule")
def api_assets_schedule(aid):
    conn = db.connect()
    try:
        a = conn.execute("SELECT * FROM fixed_assets WHERE id=?", (aid,)).fetchone()
        if not a:
            return jsonify(error="الأصل غير موجود"), 404
        a = dict(a)
        return jsonify(asset=a, rows=fa.projected_schedule(conn, a))
    finally:
        conn.close()


@app.route("/api/assets/<int:aid>/dispose", methods=["POST"])
@require_write
def api_assets_dispose(aid):
    d = request.json or {}
    try:
        proceeds = round(_num(d, "proceeds"), 2)
    except (TypeError, ValueError):
        return jsonify(error="قيمة البيع غير صحيحة"), 400
    ids = {}
    for key in ("proceeds_account_id", "gain_account_id", "loss_account_id"):
        if d.get(key):
            acc = _acc_row(d.get(key))
            if not acc or acc["is_group"]:
                return jsonify(error="أحد الحسابات المختارة غير صالح أو مجمّع"), 400
            ids[key] = acc["id"]
    conn = db.connect()
    try:
        with conn:
            a = conn.execute("SELECT * FROM fixed_assets WHERE id=?", (aid,)).fetchone()
            if not a:
                return jsonify(error="الأصل غير موجود"), 404
            res = fa.dispose(conn, dict(a), (d.get("date") or "").strip(), proceeds,
                             ids.get("proceeds_account_id"), ids.get("gain_account_id"),
                             ids.get("loss_account_id"), g.user["id"])
            code, name = a["code"], a["name"]
    except ValueError as e:
        return jsonify(error=str(e)), 400
    finally:
        conn.close()
    db.audit(g.user["full_name"], f"{res['kind']} أصل ثابت",
             f"{code} - {name} | قيد {res['movement_no']} | " + ("ربح" if res["gain"] >= 0 else "خسارة") +
             f" {abs(res['gain']):,.2f}")
    return jsonify(ok=True, **res)


@app.route("/api/assets/<int:aid>/undo-dispose", methods=["POST"])
@admin_required
def api_assets_undo_dispose(aid):
    conn = db.connect()
    try:
        with conn:
            a = conn.execute("SELECT * FROM fixed_assets WHERE id=?", (aid,)).fetchone()
            if not a:
                return jsonify(error="الأصل غير موجود"), 404
            fa.undo_dispose(conn, dict(a))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    finally:
        conn.close()
    db.audit(g.user["full_name"], "إلغاء التصرف في أصل", f"{a['code']} - {a['name']}")
    return jsonify(ok=True)


# ---- الإهلاك التلقائي ----

def _upto_arg(src):
    upto = (src.get("upto") or "").strip()
    if not fa.PERIOD_RE.match(upto):
        return None
    return upto


@app.route("/api/depreciation/preview")
def api_dep_preview():
    upto = _upto_arg(request.args)
    if not upto:
        return jsonify(error="اختر شهر الإهلاك (YYYY-MM)"), 400
    conn = db.connect()
    try:
        rows = fa.plan_run(conn, upto, (request.args.get("region") or "").strip() or None)
    finally:
        conn.close()
    return jsonify(groups=fa.run_summary(rows), rows=rows,
                   total=round(sum(r["amount"] for r in rows), 2),
                   months=len({r["period"] for r in rows}))


@app.route("/api/depreciation/run", methods=["POST"])
@require_write
def api_dep_run():
    d = request.json or {}
    upto = _upto_arg(d)
    if not upto:
        return jsonify(error="اختر شهر الإهلاك (YYYY-MM)"), 400
    region = (d.get("region") or "").strip() or None
    if region and region not in db.load_regions():
        return jsonify(error="الفرع غير صحيح"), 400
    status = "draft" if d.get("as_draft") else "posted"
    conn = db.connect()
    try:
        with conn:
            created = fa.execute_run(conn, upto, region, g.user["id"], status)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    finally:
        conn.close()
    if not created:
        return jsonify(ok=True, created=[], message="لا يوجد إهلاك مستحق حتى هذا الشهر")
    total = round(sum(c["total"] for c in created), 2)
    db.audit(g.user["full_name"], "تشغيل الإهلاك",
             f"حتى {upto}" + (f" | {region}" if region else " | كل الفروع") +
             f" | {len(created)} قيد | إجمالي {total:,.2f} | " + ("مسودة" if status == "draft" else "مُرحَّل"))
    return jsonify(ok=True, created=created, total=total)


@app.route("/api/depreciation/runs")
def api_dep_runs():
    conn = db.connect()
    try:
        runs = fa.runs_list(conn, (request.args.get("region") or "").strip() or None,
                            (request.args.get("from") or "").strip() or None,
                            (request.args.get("to") or "").strip() or None)
    finally:
        conn.close()
    return jsonify(runs=runs)


@app.route("/api/depreciation/cancel", methods=["POST"])
@require_write
def api_dep_cancel():
    d = request.json or {}
    period = (d.get("period") or "").strip()
    region = (d.get("region") or "").strip()
    if not fa.PERIOD_RE.match(period) or not region:
        return jsonify(error="حدد الشهر والفرع"), 400
    conn = db.connect()
    try:
        with conn:
            posted = conn.execute(
                """SELECT 1 FROM asset_depreciation d JOIN journal_entries je ON je.id=d.entry_id
                   WHERE d.period=? AND je.region=? AND je.status='posted' LIMIT 1""", (period, region)).fetchone()
            if posted and g.user["role"] != "admin":
                return jsonify(error="إلغاء إهلاك مرحَّل لمدير النظام فقط"), 403
            n, mvs = fa.cancel_run(conn, period, region)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    finally:
        conn.close()
    db.audit(g.user["full_name"], "إلغاء إهلاك شهر", f"{period} | {region} | {n} أصل | قيد {mvs}")
    return jsonify(ok=True, assets=n)


# ---- استيراد الأصول من Excel ----

def _norm_ar(s):
    s = (s or "").strip().lower()
    for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ى", "ي"), ("ة", "ه")):
        s = s.replace(a, b)
    return " ".join(s.split())


@app.route("/templates/assets.xlsx")
def template_assets():
    cats = [c["name"] for c in db.query("SELECT name FROM asset_categories WHERE is_active=1 ORDER BY id")]
    buf = xl.blank_template_assets(cats, db.load_regions())
    return send_file(buf, as_attachment=True, download_name="استيراد الأصول الثابتة.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/api/assets/import", methods=["POST"])
@require_write
def api_assets_import():
    f = request.files.get("file")
    if not f or not f.filename.lower().endswith(".xlsx"):
        return jsonify(error="اختر ملف إكسيل بصيغة .xlsx"), 400
    dry = request.form.get("dry", "1") == "1"
    legacy = (request.form.get("legacy_start") or "").strip()
    if legacy and not fa.PERIOD_RE.match(legacy):
        return jsonify(error="شهر بداية الإهلاك للأصول القديمة غير صحيح (YYYY-MM)"), 400
    try:
        rows, errors = xl.read_assets_template(f.stream)
    except Exception:
        return jsonify(error="تعذّرت قراءة الملف — تأكد أنه ملف Excel سليم"), 400
    if not rows:
        return jsonify(error=(errors[0] if errors else "لا توجد صفوف أصول في الملف")), 400

    cats = {_norm_ar(c["name"]): c for c in db.query("SELECT * FROM asset_categories WHERE is_active=1")}
    regions = db.load_regions()
    reg_map = {_norm_ar(r): r for r in regions}
    conn = db.connect()
    existing_codes = {r["code"] for r in conn.execute("SELECT code FROM fixed_assets")}
    existing_sig = {(_norm_ar(r["name"]), r["purchase_date"], round(r["cost"], 2))
                    for r in conn.execute("SELECT name, purchase_date, cost FROM fixed_assets")}
    this_month = datetime.now().strftime("%Y-%m")
    valid, skipped, warnings = [], 0, []
    seen_codes = set()

    for r in rows:
        tag = f"صف {r['row']}"
        if not r["name"]:
            errors.append(f"{tag}: اسم الأصل مطلوب — تم تخطيه"); skipped += 1; continue
        cat = cats.get(_norm_ar(r["category"]))
        if not cat:
            errors.append(f"{tag} ({r['name']}): الفئة «{r['category'] or 'فاضية'}» غير موجودة — الفئات المتاحة: "
                          + "، ".join(c["name"] for c in cats.values())); skipped += 1; continue
        region = reg_map.get(_norm_ar(r["region"]))
        if not region and not r["region"] and len(regions) == 1:
            region = regions[0]
        if not region:
            errors.append(f"{tag} ({r['name']}): الفرع «{r['region'] or 'فاضي'}» غير موجود — المتاح: " + "، ".join(regions))
            skipped += 1; continue
        if not r["purchase_date"]:
            errors.append(f"{tag} ({r['name']}): تاريخ الشراء غير مقروء" +
                          (f" («{r['purchase_date_raw']}»)" if r["purchase_date_raw"] else "")); skipped += 1; continue
        dep_start = r["dep_start"]
        if dep_start.startswith("?"):
            errors.append(f"{tag} ({r['name']}): بداية الإهلاك «{dep_start[1:]}» غير مفهومة (اكتب 2026-01)"); skipped += 1; continue
        if not dep_start and r["accum"] > 0:
            if not legacy:
                errors.append(f"{tag} ({r['name']}): عليه مجمع إهلاك سابق — حدد «بداية الإهلاك» في الصف أو اختر الشهر في نافذة الاستيراد")
                skipped += 1; continue
            dep_start = max(legacy, r["purchase_date"][:7])
        m = (r["method"] or "").replace(" ", "")
        method = "declining" if ("متناقص" in m or m.lower() == "declining") else \
                 "straight" if ("ثابت" in m or m.lower() == "straight") else ""
        if r["method"] and not method:
            errors.append(f"{tag} ({r['name']}): طريقة الإهلاك «{r['method']}» غير مفهومة (قسط ثابت / قسط متناقص)")
            skipped += 1; continue
        d = {"category_id": cat["id"], "name": r["name"], "region": region, "purchase_date": r["purchase_date"],
             "cost": r["cost"], "salvage_value": r["salvage"], "opening_accum": r["accum"],
             "rate": r["rate"], "method": method, "dep_start": dep_start,
             "serial_no": r["serial"], "location": r["location"], "notes": r["notes"]}
        p, err = _asset_payload(d)
        if err:
            errors.append(f"{tag} ({r['name']}): {err}"); skipped += 1; continue
        code = r["code"]
        if code and (code in existing_codes or code in seen_codes):
            errors.append(f"{tag} ({r['name']}): الكود {code} مستخدم بالفعل — تم تخطيه"); skipped += 1; continue
        if not code and (_norm_ar(r["name"]), p["purchase_date"], p["cost"]) in existing_sig:
            errors.append(f"{tag} ({r['name']}): أصل بنفس الاسم والتاريخ والتكلفة موجود بالفعل — تم تخطيه (مكرر)")
            skipped += 1; continue
        if code:
            seen_codes.add(code)
        if p["opening"] == 0 and not r["dep_start"] and p["dep_start"] < this_month:
            n_m = len(fa.periods_between(p["dep_start"], this_month))
            if n_m > 12:
                warnings.append(f"{tag} ({r['name']}): سيُحسب إهلاك {n_m} شهر متأخر من شهر الشراء عند تشغيل الإهلاك — "
                                "لو إهلاكه السابق مسجّل في الدفاتر حدد «مجمع الإهلاك السابق» و«بداية الإهلاك»")
        valid.append({"row": r["row"], "code": code, "p": p, "category": cat["name"]})
    conn.close()

    preview = [{"row": v["row"], "code": v["code"] or "تلقائي", "name": v["p"]["name"], "category": v["category"],
                "region": v["p"]["region"], "purchase_date": v["p"]["purchase_date"], "cost": v["p"]["cost"],
                "rate": v["p"]["rate"], "method": fa.METHODS[v["p"]["method"]], "accum": v["p"]["opening"],
                "dep_start": v["p"]["dep_start"]} for v in valid]
    out = {"ok": True, "dry": dry, "valid": len(valid), "skipped": skipped, "errors": errors[:60],
           "more_errors": max(0, len(errors) - 60), "warnings": warnings[:20], "preview": preview[:300],
           "total_cost": round(sum(v["p"]["cost"] for v in valid), 2)}
    if dry or not valid:
        return jsonify(out)

    conn = db.connect()
    try:
        with conn:
            for v in valid:
                p = v["p"]
                code = v["code"] or fa.next_code(conn)
                conn.execute(
                    """INSERT INTO fixed_assets (code, name, category_id, region, purchase_date, dep_start, cost,
                           salvage_value, opening_accum, rate, method, asset_account_id, accum_account_id,
                           expense_account_id, serial_no, location, notes, created_by)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (code, p["name"], p["category_id"], p["region"], p["purchase_date"], p["dep_start"], p["cost"],
                     p["salvage"], p["opening"], p["rate"], p["method"], p["a"], p["c"], p["e"],
                     p["serial_no"], p["location"], p["notes"], g.user["id"]))
    except Exception as e:
        return jsonify(error=f"فشل الحفظ ولم يُحفظ شيء: {e}"), 500
    finally:
        conn.close()
    db.audit(g.user["full_name"], "استيراد أصول ثابتة",
             f"{len(valid)} أصل بتكلفة {out['total_cost']:,.2f} | تخطي {skipped}")
    out["added"] = len(valid)
    return jsonify(out)


# ---- تصدير ----

@app.route("/assets/export.xlsx")
def export_assets_xlsx():
    conn = db.connect()
    try:
        rows, tot = fa.register(conn, region=request.args.get("region") or None,
                                category_id=request.args.get("category_id") or None,
                                status=request.args.get("status") or None,
                                asof=request.args.get("asof") or None)
    finally:
        conn.close()
    region = request.args.get("region", "")
    extra = [f"الفرع: {region}" if region else "كل الفروع"]
    if request.args.get("asof"):
        extra.append(f"في تاريخ {xl.fmt_date(request.args['asof'])}")
    buf = xl.export_assets(rows, tot, db.get_setting("company_name"), " — ".join(extra),
                           methods=fa.METHODS)
    return send_file(buf, as_attachment=True, download_name="سجل الأصول الثابتة.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/assets/<int:aid>/schedule.xlsx")
def export_asset_schedule_xlsx(aid):
    conn = db.connect()
    try:
        a = conn.execute("SELECT * FROM fixed_assets WHERE id=?", (aid,)).fetchone()
        if not a:
            abort(404)
        a = dict(a)
        rows = fa.projected_schedule(conn, a)
    finally:
        conn.close()
    buf = xl.export_asset_schedule(a, rows, db.get_setting("company_name"))
    return send_file(buf, as_attachment=True, download_name=f"جدول إهلاك {a['code']}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ------------------------------------------------------------------
if __name__ == "__main__":
    import logging
    # وضع الترقية: شغّل  "نظام المحاسبة المتكامل.exe --upgrade"  أو  python app.py --upgrade
    if "--upgrade" in sys.argv:
        msg = []
        try:
            db.create_backup(prefix="pre-upgrade")
            msg.append("[1/2] تم حفظ نسخة أمان قبل الترقية.")
        except Exception as exc:
            msg.append(f"[1/2] تعذّر حفظ نسخة الأمان: {exc}")
        try:
            db.init_db()
            db.set_setting("db_version", "2.0")
            msg.append("[2/2] تمت ترقية قاعدة البيانات بنجاح.")
        except Exception as exc:
            msg.append(f"[2/2] فشلت ترقية القاعدة: {exc}")
        txt = "\n".join(msg)
        try:
            INSTANCE_DIR = db.INSTANCE_DIR
            INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
            with open(INSTANCE_DIR / "upgrade_result.txt", "w", encoding="utf-8") as _f:
                _f.write(txt + "\n")
        except Exception:
            pass
        print(txt)
        sys.exit(0)

    db.init_db()
    db.auto_monthly_backup()

    # تسجيل الأحداث في ملف بدل الشاشة (للتشغيل بدون نافذة CMD)
    from logging.handlers import RotatingFileHandler
    INSTANCE_DIR = db.INSTANCE_DIR
    _handler = RotatingFileHandler(
        INSTANCE_DIR / "server.log", maxBytes=1_000_000,
        backupCount=2, encoding="utf-8",
    )
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger("werkzeug").addHandler(_handler)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)

    import socket
    try:
        ip = socket.gethostbyname(socket.gethostname())
    except OSError:
        ip = "127.0.0.1"

    import os as _os
    PORT = int(_os.environ.get("PORT", "5000"))

    # في النسخة المجمّعة (EXE) نفتح المتصفح تلقائيًا بعد إقلاع السيرفر
    if getattr(sys, "frozen", False):
        import threading
        import webbrowser
        threading.Timer(2.0, lambda: webbrowser.open(f"http://localhost:{PORT}")).start()

    app.run(host="0.0.0.0", port=PORT, debug=False, threaded=True)
