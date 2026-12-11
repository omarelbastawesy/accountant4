# -*- coding: utf-8 -*-
"""وحدة العملاء والموردين والمشاريع (سلسلة التوريد: طلب سعر ← عرض سعر ← تنفيذ ← فاتورة ← سداد)

الشركة وسيط بين العميل والمورد: مشروع العميل ممكن يتفرع لمشروع مورد (للأصناف اللي بتتصنّع بره)
من غير ما أي طرف يعرف الطرف التاني — مستندات المورد (طلب السعر/أمر التوريد) ما فيهاش بيانات العميل.
"""
import json
import re
import uuid
from datetime import date, datetime
from functools import wraps
from pathlib import Path

from flask import (Blueprint, abort, g, jsonify, render_template, request,
                   send_file)

import database as db

bp = Blueprint("projects", __name__)

# ------------------------------------------------------------------
# الحالات
# ------------------------------------------------------------------
STATUSES = {
    "client": [
        ("rfq", "طلب سعر"),
        ("quoted", "تم إرسال عرض السعر"),
        ("approved", "تمت الموافقة"),
        ("in_progress", "قيد التنفيذ"),
        ("ready", "جاهز للتسليم"),
        ("delivered", "تم التسليم"),
        ("invoiced", "تم إصدار الفاتورة"),
        ("paid", "مسدد"),
        ("rejected", "مرفوض"),
        ("cancelled", "ملغي"),
    ],
    "supplier": [
        ("rfq", "طلب سعر مُرسل للمورد"),
        ("quoted", "وصل عرض السعر"),
        ("ordered", "تم اعتماد وأمر توريد"),
        ("in_progress", "قيد التصنيع"),
        ("received", "تم الاستلام"),
        ("invoiced", "فاتورة المورد مسجّلة"),
        ("paid", "مسدد للمورد"),
        ("cancelled", "ملغي"),
    ],
}
CLOSED = {"client": {"paid", "rejected", "cancelled"}, "supplier": {"paid", "cancelled"}}
# الحالات اللي بعدها الفاتورة تتصدر منطقيًا
PRE_INVOICE = {"client": {"rfq", "quoted", "approved", "in_progress", "ready", "delivered"},
               "supplier": {"rfq", "quoted", "ordered", "in_progress", "received"}}
PARTY_GROUP_NO = {"client": "1201", "supplier": "2101"}
ALLOWED_EXT = {"pdf", "png", "jpg", "jpeg", "webp", "xlsx", "xls", "docx", "doc", "csv"}
FILE_KINDS = {"pdf": "ملف PDF", "quotation": "عرض سعر", "invoice": "فاتورة", "other": "ملف آخر"}
UPLOAD_DIR = db.INSTANCE_DIR / "uploads" / "projects"


def status_label(kind, key):
    return dict(STATUSES[kind]).get(key, key)


# ------------------------------------------------------------------
# أدوات عامة
# ------------------------------------------------------------------
def err(msg, code=400):
    return jsonify(error=msg), code


def write_required(f):
    @wraps(f)
    def w(*a, **k):
        if g.user["role"] not in ("admin", "accountant"):
            return err("صلاحيتك للمشاهدة فقط", 403)
        return f(*a, **k)
    return w


def admin_required(f):
    @wraps(f)
    def w(*a, **k):
        if g.user["role"] != "admin":
            return err("هذه العملية لمدير النظام فقط", 403)
        return f(*a, **k)
    return w


def _s(v, n=500):
    if not isinstance(v, str):
        return ""
    v = re.sub(r"<script[^>]*>.*?</script>", "", v.strip(), flags=re.I | re.S)
    return v[:n]


def _f(v, default=0.0):
    try:
        if v in (None, ""):
            return default
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        raise ValueError("قيمة رقمية غير صحيحة")


def _date(v):
    v = (v or "").strip()
    if not v:
        return None
    try:
        datetime.strptime(v, "%Y-%m-%d")
    except ValueError:
        raise ValueError("صيغة التاريخ غير صحيحة")
    return v


def _departments():
    try:
        d = json.loads(db.get_setting("departments") or "[]")
        return [x for x in d if isinstance(x, str) and x.strip()]
    except Exception:
        return list(db.DEFAULT_DEPARTMENTS)


def _base_currency():
    return db.get_setting("base_currency", "EGP") or "EGP"


def _acc_by_no(no):
    return db.query_one("SELECT * FROM accounts WHERE acc_no=? AND is_group=0", (no,))


def _log(pid, kind, text):
    db.execute("INSERT INTO project_updates (project_id, kind, text, user) VALUES (?,?,?,?)",
               (pid, kind, text, g.user["full_name"]))
    db.execute("UPDATE projects SET updated_at=datetime('now','localtime') WHERE id=?", (pid,))


def _totals(p, items):
    sub = round(sum((i["qty"] or 0) * (i["unit_price"] or 0) for i in items), 2)
    disc = round(min(p["discount"] or 0, sub), 2)
    net = round(sub - disc, 2)
    tax = round(net * (p["tax_rate"] or 0) / 100, 2)
    return {"subtotal": sub, "discount": disc, "net": net, "tax": tax, "total": round(net + tax, 2)}


def _gen_code(kind):
    prefix = "PRJ" if kind == "client" else "SUP"
    year = date.today().year
    pat = f"{prefix}-{year}-"
    mx = 0
    for r in db.query("SELECT code FROM projects WHERE code LIKE ?", (pat + "%",)):
        try:
            mx = max(mx, int(r["code"][len(pat):]))
        except ValueError:
            pass
    return f"{pat}{mx + 1:04d}"


def _next_doc_no(prefix, column):
    year = date.today().year
    pat = f"{prefix}-{year}-"
    mx = 0
    for r in db.query(f"SELECT {column} c FROM projects WHERE {column} LIKE ?", (pat + "%",)):
        try:
            mx = max(mx, int(r["c"][len(pat):]))
        except ValueError:
            pass
    return f"{pat}{mx + 1:04d}"


# ------------------------------------------------------------------
# بيانات مساعدة للواجهة
# ------------------------------------------------------------------
@bp.route("/api/projects/meta")
def api_meta():
    cash = db.query("SELECT id, acc_no, name FROM accounts WHERE is_group=0 AND type='أصول' "
                    "AND (acc_no LIKE '110%' OR name LIKE '%بنك%' OR name LIKE '%صندوق%' OR name LIKE '%خزين%') "
                    "ORDER BY acc_no")
    return jsonify(
        statuses={k: [{"key": a, "label": b} for a, b in v] for k, v in STATUSES.items()},
        closed={k: sorted(v) for k, v in CLOSED.items()},
        departments=_departments(),
        regions=db.load_regions(),
        base_currency=_base_currency(),
        default_tax_rate=_f(db.get_setting("default_tax_rate", "0")),
        cash_accounts=cash,
        file_kinds=FILE_KINDS,
        doc={k: db.get_setting("doc_" + k) for k in ("company_address", "company_phone", "company_tax_no", "footer")},
    )


@bp.route("/api/projects/settings", methods=["POST"])
@admin_required
def api_settings():
    d = request.json or {}
    deps = [_s(x, 60) for x in (d.get("departments") or []) if _s(x, 60)]
    if not deps:
        return err("لازم يكون فيه قسم واحد على الأقل")
    db.set_setting("departments", json.dumps(list(dict.fromkeys(deps)), ensure_ascii=False))
    cur = _s(d.get("base_currency") or "EGP", 10).upper() or "EGP"
    db.set_setting("base_currency", cur)
    try:
        db.set_setting("default_tax_rate", str(max(0.0, min(100.0, _f(d.get("default_tax_rate"))))))
    except ValueError as e:
        return err(str(e))
    for k in ("company_address", "company_phone", "company_tax_no", "footer"):
        if k in d:
            db.set_setting("doc_" + k, _s(d.get(k), 300))
    db.audit(g.user["full_name"], "تعديل إعدادات المشاريع", "")
    return jsonify(ok=True)


# ------------------------------------------------------------------
# الصفحات
# ------------------------------------------------------------------
@bp.route("/clients")
def clients_page():
    return render_template("projects_board.html", kind="client")


@bp.route("/suppliers")
def suppliers_page():
    return render_template("projects_board.html", kind="supplier")


@bp.route("/projects/<int:pid>")
def project_page(pid):
    p = db.query_one("SELECT id, kind, code FROM projects WHERE id=?", (pid,))
    if not p:
        abort(404)
    return render_template("project_detail.html", pid=pid, kind=p["kind"], code=p["code"])


# ------------------------------------------------------------------
# تجميع المشاريع (مع المجاميع)
# ------------------------------------------------------------------
def _project_rows(where="1=1", args=()):
    rows = db.query(
        f"""SELECT p.*, pa.name AS party_name, fc.name AS for_client_name,
                   sp.code AS source_code, sp.id AS source_id, sc.name AS source_party_name,
                   (SELECT COUNT(*) FROM project_items WHERE project_id=p.id) AS items_count,
                   (SELECT COALESCE(SUM(qty*unit_price),0) FROM project_items WHERE project_id=p.id) AS subtotal,
                   (SELECT COALESCE(SUM(amount),0) FROM project_payments WHERE project_id=p.id) AS paid
            FROM projects p
            JOIN parties pa ON pa.id = p.party_id
            LEFT JOIN parties fc ON fc.id = p.for_client_id
            LEFT JOIN projects sp ON sp.id = p.source_project_id
            LEFT JOIN parties sc ON sc.id = sp.party_id
            WHERE {where}
            ORDER BY p.updated_at DESC, p.id DESC""", args)
    today = date.today().isoformat()
    for r in rows:
        sub = r["subtotal"] or 0
        disc = min(r["discount"] or 0, sub)
        net = sub - disc
        r["total"] = round(net + net * (r["tax_rate"] or 0) / 100, 2)
        r["paid"] = round(r["paid"] or 0, 2)
        r["remaining"] = round(r["total"] - r["paid"], 2)
        r["status_label"] = status_label(r["kind"], r["status"])
        r["is_closed"] = r["status"] in CLOSED[r["kind"]]
        r["overdue"] = bool(r["due_date"] and r["due_date"] < today and not r["is_closed"])
    return rows


@bp.route("/api/projects")
def api_projects():
    a = request.args
    kind = a.get("kind")
    if kind not in STATUSES:
        return err("نوع غير صحيح")
    w, args = ["p.kind=?"], [kind]
    if a.get("status"):
        if a["status"] == "open":
            w.append("p.status NOT IN (%s)" % ",".join("?" * len(CLOSED[kind])))
            args += sorted(CLOSED[kind])
        elif a["status"] == "closed":
            w.append("p.status IN (%s)" % ",".join("?" * len(CLOSED[kind])))
            args += sorted(CLOSED[kind])
        else:
            w.append("p.status=?")
            args.append(a["status"])
    if a.get("region"):
        w.append("p.region=?")
        args.append(a["region"])
    if a.get("party_id", "").isdigit():
        w.append("p.party_id=?")
        args.append(int(a["party_id"]))
    if a.get("department"):
        w.append("EXISTS (SELECT 1 FROM project_items i WHERE i.project_id=p.id AND i.department=?)")
        args.append(a["department"])
    if a.get("q"):
        like = f"%{a['q'].strip()}%"
        w.append("(p.code LIKE ? OR p.title LIKE ? OR pa.name LIKE ? OR p.customer_ref LIKE ? OR fc.name LIKE ?)")
        args += [like] * 5
    rows = _project_rows(" AND ".join(w), args)
    if a.get("overdue") == "1":
        rows = [r for r in rows if r["overdue"]]
    return jsonify(projects=rows)


@bp.route("/api/projects/summary")
def api_summary():
    out = {}
    for kind in ("client", "supplier"):
        rows = _project_rows("p.kind=?", (kind,))
        opn = [r for r in rows if not r["is_closed"]]
        by = {}
        for r in opn:
            by[r["status"]] = by.get(r["status"], 0) + 1
        out[kind] = {
            "open": len(opn),
            "overdue": sum(1 for r in opn if r["overdue"]),
            "open_value": round(sum(r["total"] * (r["exchange_rate"] or 1) for r in opn), 2),
            "outstanding": round(sum(max(0, r["remaining"]) * (r["exchange_rate"] or 1)
                                     for r in rows if r["invoice_no"] and r["status"] not in ("cancelled", "rejected")), 2),
            "by_status": [{"key": k, "label": l, "n": by.get(k, 0)} for k, l in STATUSES[kind] if by.get(k)],
        }
    out["base_currency"] = _base_currency()
    return jsonify(out)


def _full_project(pid):
    rows = _project_rows("p.id=?", (pid,))
    if not rows:
        return None
    p = rows[0]
    items = db.query("SELECT * FROM project_items WHERE project_id=? ORDER BY position, id", (pid,))
    p["totals"] = _totals(p, items)
    children = _project_rows("p.source_project_id=?", (pid,))
    margin = None
    if p["kind"] == "client" and children:
        rev = p["totals"]["net"] * (p["exchange_rate"] or 1)
        cost = sum(_totals(c, db.query("SELECT qty, unit_price FROM project_items WHERE project_id=?", (c["id"],)))["total"]
                   * (c["exchange_rate"] or 1) for c in children if c["status"] != "cancelled")
        margin = {"revenue": round(rev, 2), "supplier_cost": round(cost, 2), "gross": round(rev - cost, 2),
                  "currency": _base_currency()}
    return {
        "project": p,
        "items": items,
        "updates": db.query("SELECT * FROM project_updates WHERE project_id=? ORDER BY id DESC", (pid,)),
        "files": db.query("SELECT * FROM project_files WHERE project_id=? ORDER BY id DESC", (pid,)),
        "payments": db.query(
            "SELECT pp.*, a.name AS account_name FROM project_payments pp "
            "LEFT JOIN accounts a ON a.id=pp.cash_account_id WHERE pp.project_id=? ORDER BY pp.pay_date, pp.id", (pid,)),
        "children": [{k: c[k] for k in ("id", "code", "title", "party_name", "status", "status_label", "total", "currency")}
                     for c in children],
        "margin": margin,
        "status_flow": [{"key": a, "label": b} for a, b in STATUSES[p["kind"]]],
        "closed": sorted(CLOSED[p["kind"]]),
    }


@bp.route("/api/projects/<int:pid>")
def api_project_get(pid):
    d = _full_project(pid)
    if not d:
        return err("المشروع غير موجود", 404)
    return jsonify(d)


# ------------------------------------------------------------------
# إنشاء / تعديل مشروع
# ------------------------------------------------------------------
def _clean_items(raw):
    items = []
    deps = set(_departments())
    for n, it in enumerate(raw or []):
        desc = _s(it.get("description"), 300)
        if not desc:
            continue
        qty = _f(it.get("qty"), 1)
        price = _f(it.get("unit_price"), 0)
        if qty <= 0:
            raise ValueError(f"الكمية في الصنف «{desc}» لازم تكون أكبر من صفر")
        if price < 0:
            raise ValueError(f"السعر في الصنف «{desc}» لا يمكن يكون سالب")
        dep = _s(it.get("department"), 60)
        if dep and dep not in deps:
            raise ValueError(f"القسم «{dep}» غير موجود في قائمة الأقسام")
        items.append({"id": it.get("id"), "position": n, "department": dep, "description": desc,
                      "specs": _s(it.get("specs"), 500), "unit": _s(it.get("unit"), 30), "qty": qty,
                      "unit_price": price, "outsourced": 1 if it.get("outsourced") in (1, True, "1") else 0})
    return items


def _money_fields(d, cur=None):
    base = _base_currency()
    currency = (_s(d.get("currency") or (cur or {}).get("currency") or base, 10) or base).upper()
    rate = _f(d.get("exchange_rate"), (cur or {}).get("exchange_rate", 1) or 1)
    if currency == base:
        rate = 1.0
    elif rate <= 0:
        raise ValueError("سعر الصرف لازم يكون أكبر من صفر")
    discount = _f(d.get("discount"), (cur or {}).get("discount", 0) or 0)
    tax = _f(d.get("tax_rate"), (cur or {}).get("tax_rate", 0) or 0)
    if discount < 0 or not (0 <= tax <= 100):
        raise ValueError("الخصم أو نسبة الضريبة غير صحيحة")
    return currency, rate, discount, tax


def _check_party(pid, kind):
    p = db.query_one("SELECT * FROM parties WHERE id=?", (pid,))
    if not p or p["kind"] != kind:
        raise ValueError("العميل/المورد غير موجود")
    if not p["is_active"]:
        raise ValueError(f"«{p['name']}» موقوف — فعّله أولًا")
    return p


@bp.route("/api/projects", methods=["POST"])
@write_required
def api_project_create():
    d = request.json or {}
    kind = d.get("kind")
    if kind not in STATUSES:
        return err("نوع المشروع غير صحيح")
    try:
        party = _check_party(int(d.get("party_id") or 0), kind)
        title = _s(d.get("title"), 200)
        if not title:
            return err("عنوان المشروع مطلوب")
        region = _s(d.get("region"), 120)
        if region not in db.load_regions():
            return err("الفرع غير صحيح")
        currency, rate, discount, tax = _money_fields(d)
        items = _clean_items(d.get("items"))
        for_client = None
        if kind == "supplier" and d.get("for_client_id"):
            for_client = _check_party(int(d["for_client_id"]), "client")["id"]
            why = _supplier_link_reason({}, for_client)
            if why:
                return err(why)
        status = d.get("status") or "rfq"
        if status not in dict(STATUSES[kind]) or status in ("invoiced", "paid"):
            status = "rfq"
        start, due = _date(d.get("start_date")) or date.today().isoformat(), _date(d.get("due_date"))
    except (ValueError, TypeError) as e:
        return err(str(e) if isinstance(e, ValueError) and str(e) else "بيانات غير صحيحة")
    conn = db.connect()
    try:
        with conn:
            code = _gen_code(kind)
            cur = conn.execute(
                """INSERT INTO projects (code, kind, party_id, title, region, status, currency, exchange_rate,
                   discount, tax_rate, start_date, due_date, for_client_id, customer_ref, notes, created_by)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (code, kind, party["id"], title, region, status, currency, rate, discount, tax, start, due,
                 for_client, _s(d.get("customer_ref"), 100), _s(d.get("notes"), 2000), g.user["id"]))
            pid = cur.lastrowid
            for it in items:
                conn.execute(
                    "INSERT INTO project_items (project_id, position, department, description, specs, unit, qty, unit_price, outsourced) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (pid, it["position"], it["department"], it["description"], it["specs"], it["unit"],
                     it["qty"], it["unit_price"], it["outsourced"]))
            conn.execute("INSERT INTO project_updates (project_id, kind, text, user) VALUES (?,?,?,?)",
                         (pid, "status", f"تم إنشاء المشروع بحالة «{status_label(kind, status)}»", g.user["full_name"]))
    finally:
        conn.close()
    db.audit(g.user["full_name"], "إنشاء مشروع", f"{code} - {title} ({party['name']})")
    return jsonify(ok=True, id=pid, code=code)


# ------------------------------------------------------------------
# قواعد الارتباط بين مشروع العميل ومشاريع الموردين التابعة له
# ------------------------------------------------------------------
def _is_closed(kind, status):
    return status in CLOSED[kind]


def _open_supplier_children(client_pid):
    """مشاريع الموردين التابعة لمشروع العميل وما زالت شغالة (غير مغلقة)."""
    return [c for c in db.query("SELECT id, code, status FROM projects WHERE kind='supplier' AND source_project_id=?",
                                (client_pid,)) if not _is_closed("supplier", c["status"])]


def _close_block_reason(p, new_status=None):
    """مشروع العميل لا يُغلق (سداد/مرفوض/ملغي) طالما فيه مشروع مورد تابع له ما زال يعمل."""
    if p["kind"] != "client" or (new_status is not None and not _is_closed("client", new_status)):
        return None
    kids = _open_supplier_children(p["id"])
    if kids:
        return ("لا يمكن إغلاق مشروع العميل — مشاريع الموردين التابعة له ما زالت شغالة: "
                + "، ".join(k["code"] for k in kids[:5]) + ". أغلق/ألغِ مشاريع الموردين أولًا")
    return None


def _client_has_open_project(client_party_id):
    return any(not _is_closed("client", r["status"]) for r in db.query(
        "SELECT status FROM projects WHERE kind='client' AND party_id=?", (client_party_id,)))


def _supplier_link_reason(p, for_client_id=None):
    """مشروع المورد التابع لعميل لا يُفتح ولا يُعاد فتحه إلا لو مشروع العميل نفسه مفتوح (مفتوح فعلًا وغير مغلق)."""
    src = p.get("source_project_id")
    if src:
        sp = db.query_one("SELECT code, status FROM projects WHERE id=?", (src,))
        if sp and _is_closed("client", sp["status"]):
            return f"مشروع العميل {sp['code']} مغلق — أعد فتحه أولًا قبل فتح/إعادة فتح مشروع المورد التابع له"
        return None
    cid = for_client_id if for_client_id is not None else p.get("for_client_id")
    if cid and not _client_has_open_project(cid):
        return "لا يوجد مشروع مفتوح لهذا العميل في العملاء — افتح مشروعًا للعميل أولًا قبل فتح مشروع مورد تابع له"
    return None


def _locked_reason(p):
    if p["invoice_no"]:
        return "الفاتورة صادرة على المشروع — ألغِ الفاتورة أولًا لو محتاج تعدّل"
    return None


@bp.route("/api/projects/<int:pid>", methods=["PUT"])
@write_required
def api_project_update(pid):
    p = db.query_one("SELECT * FROM projects WHERE id=?", (pid,))
    if not p:
        return err("المشروع غير موجود", 404)
    d = request.json or {}
    locked = _locked_reason(p)
    try:
        sets, changes = {}, []
        if "title" in d:
            t = _s(d["title"], 200)
            if not t:
                return err("عنوان المشروع مطلوب")
            sets["title"] = t
        for fld in ("customer_ref", "notes"):
            if fld in d:
                sets[fld] = _s(d[fld], 2000 if fld == "notes" else 100)
        if "start_date" in d:
            sets["start_date"] = _date(d["start_date"])
        if "due_date" in d:
            sets["due_date"] = _date(d["due_date"])
        if p["kind"] == "supplier" and "for_client_id" in d:
            sets["for_client_id"] = _check_party(int(d["for_client_id"]), "client")["id"] if d["for_client_id"] else None
            if sets["for_client_id"] and sets["for_client_id"] != p["for_client_id"] and not _is_closed("supplier", p["status"]):
                why = _supplier_link_reason(dict(p, source_project_id=None), sets["for_client_id"])
                if why:
                    return err(why)
        money_touch = any(k in d for k in ("currency", "exchange_rate", "discount", "tax_rate", "region", "party_id"))
        if money_touch:
            if locked and (p["invoice_entry_id"] or p["invoice_no"]):
                return err(locked)
            if "region" in d:
                if _s(d["region"], 120) not in db.load_regions():
                    return err("الفرع غير صحيح")
                sets["region"] = _s(d["region"], 120)
            if "party_id" in d and int(d["party_id"]) != p["party_id"]:
                sets["party_id"] = _check_party(int(d["party_id"]), p["kind"])["id"]
            if any(k in d for k in ("currency", "exchange_rate", "discount", "tax_rate")):
                c, r, ds, tx = _money_fields(d, p)
                sets.update(currency=c, exchange_rate=r, discount=ds, tax_rate=tx)
    except (ValueError, TypeError) as e:
        return err(str(e) or "بيانات غير صحيحة")
    labels = {"title": "العنوان", "customer_ref": "المرجع", "notes": "الملاحظات", "start_date": "تاريخ البدء",
              "due_date": "تاريخ التسليم", "for_client_id": "العميل المرتبط", "region": "الفرع", "party_id": "الطرف",
              "currency": "العملة", "exchange_rate": "سعر الصرف", "discount": "الخصم", "tax_rate": "نسبة الضريبة"}
    for k, v in sets.items():
        if (p.get(k) or None) != (v or None) and p.get(k) != v:
            changes.append(labels.get(k, k))
    if sets:
        cols = ", ".join(f"{k}=?" for k in sets)
        db.execute(f"UPDATE projects SET {cols}, updated_at=datetime('now','localtime') WHERE id=?",
                   (*sets.values(), pid))
    if changes:
        _log(pid, "edit", "تم تعديل: " + "، ".join(changes))
        db.audit(g.user["full_name"], "تعديل مشروع", f"{p['code']}: " + "، ".join(changes))
    return jsonify(ok=True)


@bp.route("/api/projects/<int:pid>/items", methods=["PUT"])
@write_required
def api_project_items(pid):
    p = db.query_one("SELECT * FROM projects WHERE id=?", (pid,))
    if not p:
        return err("المشروع غير موجود", 404)
    if _locked_reason(p):
        return err(_locked_reason(p))
    try:
        items = _clean_items((request.json or {}).get("items"))
    except ValueError as e:
        return err(str(e))
    existing = {r["id"] for r in db.query("SELECT id FROM project_items WHERE project_id=?", (pid,))}
    keep = set()
    conn = db.connect()
    try:
        with conn:
            for it in items:
                iid = it["id"] if isinstance(it["id"], int) and it["id"] in existing else None
                if iid:
                    keep.add(iid)
                    conn.execute(
                        "UPDATE project_items SET position=?, department=?, description=?, specs=?, unit=?, qty=?, "
                        "unit_price=?, outsourced=? WHERE id=?",
                        (it["position"], it["department"], it["description"], it["specs"], it["unit"], it["qty"],
                         it["unit_price"], it["outsourced"], iid))
                else:
                    conn.execute(
                        "INSERT INTO project_items (project_id, position, department, description, specs, unit, qty, "
                        "unit_price, outsourced) VALUES (?,?,?,?,?,?,?,?,?)",
                        (pid, it["position"], it["department"], it["description"], it["specs"], it["unit"],
                         it["qty"], it["unit_price"], it["outsourced"]))
            for gone in existing - keep:
                conn.execute("DELETE FROM project_items WHERE id=?", (gone,))
    finally:
        conn.close()
    _log(pid, "edit", f"تم تحديث الأصناف ({len(items)} صنف)")
    db.audit(g.user["full_name"], "تعديل أصناف مشروع", p["code"])
    return jsonify(ok=True)


# ------------------------------------------------------------------
# الحالة والتحديثات
# ------------------------------------------------------------------
@bp.route("/api/projects/<int:pid>/status", methods=["POST"])
@write_required
def api_project_status(pid):
    p = db.query_one("SELECT * FROM projects WHERE id=?", (pid,))
    if not p:
        return err("المشروع غير موجود", 404)
    d = request.json or {}
    new = d.get("status")
    if new not in dict(STATUSES[p["kind"]]):
        return err("حالة غير صحيحة")
    if new == p["status"]:
        return err("المشروع بالفعل في هذه الحالة")
    if new == "invoiced" and not p["invoice_no"]:
        return err("استخدم زر «إصدار الفاتورة» — الحالة دي بتتحدد تلقائيًا بعد إصدارها")
    if not _is_closed(p["kind"], p["status"]) and _is_closed(p["kind"], new):
        why = _close_block_reason(p, new)
        if why:
            return err(why)
    if p["kind"] == "supplier" and _is_closed("supplier", p["status"]) and not _is_closed("supplier", new):
        why = _supplier_link_reason(p)
        if why:
            return err(why)
    sets, vals = ["status=?"], [new]
    if new == "quoted" and p["kind"] == "client" and not p["quote_no"]:
        sets += ["quote_no=?", "quote_date=?"]
        vals += [_next_doc_no("QT", "quote_no"), date.today().isoformat()]
    db.execute(f"UPDATE projects SET {', '.join(sets)}, updated_at=datetime('now','localtime') WHERE id=?", (*vals, pid))
    note = _s(d.get("note"), 500)
    txt = f"تغيير الحالة من «{status_label(p['kind'], p['status'])}» إلى «{status_label(p['kind'], new)}»"
    _log(pid, "status", txt + (f" — {note}" if note else ""))
    db.audit(g.user["full_name"], "تغيير حالة مشروع", f"{p['code']}: {p['status']} → {new}")
    return jsonify(ok=True)


@bp.route("/api/projects/<int:pid>/note", methods=["POST"])
@write_required
def api_project_note(pid):
    if not db.query_one("SELECT 1 FROM projects WHERE id=?", (pid,)):
        return err("المشروع غير موجود", 404)
    t = _s((request.json or {}).get("text"), 1000)
    if not t:
        return err("اكتب نص التحديث")
    _log(pid, "note", t)
    return jsonify(ok=True)


# ------------------------------------------------------------------
# الملفات المرفقة
# ------------------------------------------------------------------
@bp.route("/api/projects/<int:pid>/files", methods=["POST"])
@write_required
def api_file_upload(pid):
    p = db.query_one("SELECT * FROM projects WHERE id=?", (pid,))
    if not p:
        return err("المشروع غير موجود", 404)
    f = request.files.get("file")
    if not f or not f.filename:
        return err("اختار ملف")
    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    if ext not in ALLOWED_EXT:
        return err("نوع الملف غير مسموح — المسموح: " + "، ".join(sorted(ALLOWED_EXT)))
    kind = request.form.get("kind", "pdf")
    kind = kind if kind in FILE_KINDS else "other"
    folder = UPLOAD_DIR / str(pid)
    folder.mkdir(parents=True, exist_ok=True)
    stored = f"{uuid.uuid4().hex}.{ext}"
    f.save(folder / stored)
    size = (folder / stored).stat().st_size
    name = re.sub(r"[\\/\r\n]", "_", f.filename)[:150]
    db.execute("INSERT INTO project_files (project_id, kind, filename, stored_name, size, uploaded_by) VALUES (?,?,?,?,?,?)",
               (pid, kind, name, stored, size, g.user["full_name"]))
    _log(pid, "file", f"تم إرفاق «{name}» ({FILE_KINDS[kind]})")
    return jsonify(ok=True)


@bp.route("/projects/files/<int:fid>")
def file_download(fid):
    r = db.query_one("SELECT * FROM project_files WHERE id=?", (fid,))
    if not r:
        abort(404)
    path = UPLOAD_DIR / str(r["project_id"]) / r["stored_name"]
    if not path.exists():
        abort(404)
    return send_file(path, download_name=r["filename"], as_attachment=request.args.get("dl") == "1")


@bp.route("/api/projects/files/<int:fid>", methods=["DELETE"])
@write_required
def api_file_delete(fid):
    r = db.query_one("SELECT * FROM project_files WHERE id=?", (fid,))
    if not r:
        return err("الملف غير موجود", 404)
    try:
        (UPLOAD_DIR / str(r["project_id"]) / r["stored_name"]).unlink(missing_ok=True)
    except OSError:
        pass
    db.execute("DELETE FROM project_files WHERE id=?", (fid,))
    _log(r["project_id"], "file", f"تم حذف الملف «{r['filename']}»")
    return jsonify(ok=True)


# ------------------------------------------------------------------
# إصدار عرض السعر / الفاتورة (مع قيد يومية اختياري)
# ------------------------------------------------------------------
def _party_account_id(party_id):
    r = db.query_one("SELECT account_id FROM parties WHERE id=?", (party_id,))
    return r["account_id"] if r else None


@bp.route("/api/projects/<int:pid>/issue", methods=["POST"])
@write_required
def api_issue(pid):
    p = db.query_one("SELECT * FROM projects WHERE id=?", (pid,))
    if not p:
        return err("المشروع غير موجود", 404)
    d = request.json or {}
    doc = d.get("doc")
    items = db.query("SELECT * FROM project_items WHERE project_id=? ORDER BY position, id", (pid,))
    if not items:
        return err("أضف أصناف للمشروع الأول")

    if doc == "quote":
        if p["kind"] != "client":
            return err("عرض السعر للعملاء فقط")
        if not p["quote_no"]:
            db.execute("UPDATE projects SET quote_no=?, quote_date=? WHERE id=?",
                       (_next_doc_no("QT", "quote_no"), date.today().isoformat(), pid))
        if p["status"] == "rfq":
            db.execute("UPDATE projects SET status='quoted' WHERE id=?", (pid,))
            _log(pid, "status", "إصدار عرض السعر — تم تحويل الحالة إلى «تم إرسال عرض السعر»")
        else:
            _log(pid, "note", "تمت طباعة/إعادة إصدار عرض السعر")
        return jsonify(ok=True)

    if doc != "invoice":
        return err("نوع المستند غير صحيح")
    if p["invoice_no"]:
        return err("الفاتورة صادرة بالفعل على هذا المشروع")
    t = _totals(p, items)
    if t["total"] <= 0:
        return err("إجمالي المشروع صفر — أدخل الأسعار أولًا")
    try:
        inv_date = _date(d.get("date")) or date.today().isoformat()
    except ValueError as e:
        return err(str(e))
    if p["kind"] == "client":
        number = _next_doc_no("INV", "invoice_no")
    else:
        number = _s(d.get("invoice_no"), 60) or _next_doc_no("BILL", "invoice_no")

    entry_id = None
    if d.get("post_entry", True):
        acc = _party_account_id(p["party_id"])
        if not acc:
            return err("الطرف ده ليس له حساب في دليل الحسابات — اختر «بدون قيد» أو أنشئ له حساب")
        rate = p["exchange_rate"] or 1
        net_b, tax_b = round(t["net"] * rate, 2), round(t["tax"] * rate, 2)
        if p["kind"] == "client":
            sales = _acc_by_no("4101")
            if not sales:
                return err("حساب إيرادات المبيعات (4101) غير موجود في دليل الحسابات")
            lines = [{"account_id": acc, "debit": net_b + tax_b, "credit": 0},
                     {"account_id": sales["id"], "debit": 0, "credit": net_b}]
            if tax_b > 0:
                vat = _acc_by_no("2103")
                if not vat:
                    return err("حساب ضريبة القيمة المضافة (2103) غير موجود")
                lines.append({"account_id": vat["id"], "debit": 0, "credit": tax_b})
            desc = f"فاتورة مبيعات {number} — {p['title']} ({p['code']})"
        else:
            cost = _acc_by_no("5114")
            if not cost:
                return err("حساب تكلفة مشتريات المشروعات (5114) غير موجود")
            lines = [{"account_id": cost["id"], "debit": net_b + tax_b, "credit": 0},
                     {"account_id": acc, "debit": 0, "credit": net_b + tax_b}]
            desc = f"فاتورة مورد {number} — {p['title']} ({p['code']})"
        conn = db.connect()
        try:
            with conn:
                entry_id, mv = db.insert_entry(conn, entry_date=inv_date, region=p["region"], description=desc,
                                               lines=lines, status="posted", entry_type="عادي", created_by=g.user["id"])
        finally:
            conn.close()
    new_status = "invoiced" if p["status"] in PRE_INVOICE[p["kind"]] else p["status"]
    db.execute("UPDATE projects SET invoice_no=?, invoice_date=?, invoice_entry_id=?, status=?, "
               "updated_at=datetime('now','localtime') WHERE id=?", (number, inv_date, entry_id, new_status, pid))
    _log(pid, "status", f"تم إصدار الفاتورة {number}" + (" وترحيل قيد اليومية" if entry_id else " (بدون قيد يومية)"))
    db.audit(g.user["full_name"], "إصدار فاتورة مشروع", f"{p['code']} → {number}")
    return jsonify(ok=True, invoice_no=number)


@bp.route("/api/projects/<int:pid>/invoice", methods=["DELETE"])
@write_required
def api_invoice_cancel(pid):
    p = db.query_one("SELECT * FROM projects WHERE id=?", (pid,))
    if not p or not p["invoice_no"]:
        return err("لا توجد فاتورة صادرة")
    if db.query_one("SELECT 1 FROM project_payments WHERE project_id=? LIMIT 1", (pid,)):
        return err("فيه مدفوعات مسجلة على المشروع — احذفها أولًا")
    if p["kind"] == "supplier" and p["status"] == "paid":
        why = _supplier_link_reason(p)
        if why:
            return err(why)
    conn = db.connect()
    try:
        with conn:
            if p["invoice_entry_id"]:
                conn.execute("DELETE FROM journal_entries WHERE id=?", (p["invoice_entry_id"],))
            back = "delivered" if p["kind"] == "client" else "received"
            conn.execute("UPDATE projects SET invoice_no='', invoice_date=NULL, invoice_entry_id=NULL, "
                         "status=CASE WHEN status IN ('invoiced','paid') THEN ? ELSE status END, "
                         "updated_at=datetime('now','localtime') WHERE id=?", (back, pid))
    finally:
        conn.close()
    _log(pid, "status", f"تم إلغاء الفاتورة {p['invoice_no']} وحذف قيدها")
    db.audit(g.user["full_name"], "إلغاء فاتورة مشروع", f"{p['code']} ({p['invoice_no']})")
    return jsonify(ok=True)


# ------------------------------------------------------------------
# المدفوعات
# ------------------------------------------------------------------
@bp.route("/api/projects/<int:pid>/payments", methods=["POST"])
@write_required
def api_payment_add(pid):
    p = db.query_one("SELECT * FROM projects WHERE id=?", (pid,))
    if not p:
        return err("المشروع غير موجود", 404)
    d = request.json or {}
    try:
        amount = round(_f(d.get("amount")), 2)
        pay_date = _date(d.get("pay_date")) or date.today().isoformat()
    except ValueError as e:
        return err(str(e))
    if amount <= 0:
        return err("المبلغ لازم يكون أكبر من صفر")
    entry_id, cash_id = None, None
    if d.get("post_entry", True):
        acc = _party_account_id(p["party_id"])
        cash = db.query_one("SELECT * FROM accounts WHERE id=? AND is_group=0", (d.get("cash_account_id"),))
        if not acc:
            return err("الطرف ده ليس له حساب في دليل الحسابات")
        if not cash:
            return err("اختار حساب الخزينة/البنك")
        cash_id = cash["id"]
        base = round(amount * (p["exchange_rate"] or 1), 2)
        if p["kind"] == "client":
            lines = [{"account_id": cash_id, "debit": base, "credit": 0}, {"account_id": acc, "debit": 0, "credit": base}]
            desc = f"تحصيل من عميل — {p['title']} ({p['code']})"
        else:
            lines = [{"account_id": acc, "debit": base, "credit": 0}, {"account_id": cash_id, "debit": 0, "credit": base}]
            desc = f"سداد لمورد — {p['title']} ({p['code']})"
        conn = db.connect()
        try:
            with conn:
                entry_id, _ = db.insert_entry(conn, entry_date=pay_date, region=p["region"], description=desc,
                                              lines=lines, status="posted", entry_type="عادي", created_by=g.user["id"])
        finally:
            conn.close()
    db.execute("INSERT INTO project_payments (project_id, pay_date, amount, cash_account_id, note, entry_id, created_by) "
               "VALUES (?,?,?,?,?,?,?)", (pid, pay_date, amount, cash_id, _s(d.get("note"), 300), entry_id, g.user["full_name"]))
    _log(pid, "payment", f"تم تسجيل دفعة {amount:,.2f} {p['currency']}" + (" مع قيد يومية" if entry_id else ""))
    _refresh_paid_status(pid)
    return jsonify(ok=True)


def _refresh_paid_status(pid):
    full = _full_project(pid)
    if not full:
        return
    p = full["project"]
    if p["invoice_no"] and p["total"] > 0 and p["paid"] >= p["total"] - 0.005 and p["status"] == "invoiced":
        why = _close_block_reason(p)
        if why:
            _log(pid, "note", "اكتمل السداد لكن الحالة بقيت «تم إصدار الفاتورة» — " + why)
            return
        db.execute("UPDATE projects SET status='paid' WHERE id=?", (pid,))
        _log(pid, "status", "تم سداد كامل المبلغ — الحالة «مسدد»")
    elif p["status"] == "paid" and p["paid"] < p["total"] - 0.005 and p["invoice_no"]:
        db.execute("UPDATE projects SET status='invoiced' WHERE id=?", (pid,))


@bp.route("/api/projects/payments/<int:payid>", methods=["DELETE"])
@write_required
def api_payment_delete(payid):
    r = db.query_one("SELECT * FROM project_payments WHERE id=?", (payid,))
    if not r:
        return err("الدفعة غير موجودة", 404)
    owner = db.query_one("SELECT * FROM projects WHERE id=?", (r["project_id"],))
    if owner and owner["kind"] == "supplier" and owner["status"] == "paid":   # الحذف سيعيد فتح مشروع مسدد
        why = _supplier_link_reason(owner)
        if why:
            return err(why)
    conn = db.connect()
    try:
        with conn:
            if r["entry_id"]:
                conn.execute("DELETE FROM journal_entries WHERE id=?", (r["entry_id"],))
            conn.execute("DELETE FROM project_payments WHERE id=?", (payid,))
    finally:
        conn.close()
    _log(r["project_id"], "payment", f"تم حذف دفعة {r['amount']:,.2f}")
    _refresh_paid_status(r["project_id"])
    return jsonify(ok=True)


# ------------------------------------------------------------------
# تفريع صنف/أصناف من مشروع عميل إلى مشروع مورد (الشركة وسيط)
# ------------------------------------------------------------------
@bp.route("/api/projects/<int:pid>/outsource", methods=["POST"])
@write_required
def api_outsource(pid):
    p = db.query_one("SELECT * FROM projects WHERE id=?", (pid,))
    if not p or p["kind"] != "client":
        return err("التفريع يتم من مشروع عميل فقط")
    if _is_closed("client", p["status"]):
        return err("مشروع العميل مغلق — أعد فتحه أولًا قبل فتح مشروع مورد تابع له")
    d = request.json or {}
    try:
        sup = _check_party(int(d.get("supplier_id") or 0), "supplier")
        due = _date(d.get("due_date"))
    except (ValueError, TypeError) as e:
        return err(str(e) or "بيانات غير صحيحة")
    ids = [int(x) for x in (d.get("item_ids") or []) if str(x).isdigit()]
    if not ids:
        return err("اختار صنف واحد على الأقل")
    items = [i for i in db.query("SELECT * FROM project_items WHERE project_id=? ORDER BY position, id", (pid,)) if i["id"] in ids]
    if not items:
        return err("الأصناف غير موجودة")
    conn = db.connect()
    try:
        with conn:
            code = _gen_code("supplier")
            title = _s(d.get("title"), 200) or f"طلب تصنيع وتوريد — {code}"
            cur = conn.execute(
                """INSERT INTO projects (code, kind, party_id, title, region, status, currency, exchange_rate, discount,
                   tax_rate, start_date, due_date, for_client_id, source_project_id, notes, created_by)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (code, "supplier", sup["id"], title, p["region"], "rfq", p["currency"], p["exchange_rate"], 0, 0,
                 date.today().isoformat(), due or p["due_date"], p["party_id"], pid, _s(d.get("notes"), 2000), g.user["id"]))
            sid = cur.lastrowid
            for n, it in enumerate(items):
                conn.execute(
                    "INSERT INTO project_items (project_id, position, department, description, specs, unit, qty, unit_price, "
                    "outsourced, source_item_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (sid, n, "توريد خارجي" if "توريد خارجي" in _departments() else it["department"], it["description"],
                     it["specs"], it["unit"], it["qty"], 0, 0, it["id"]))
                conn.execute("UPDATE project_items SET outsourced=1 WHERE id=?", (it["id"],))
            conn.execute("INSERT INTO project_updates (project_id, kind, text, user) VALUES (?,?,?,?)",
                         (sid, "status", f"تم إنشاء طلب السعر من مشروع العميل {p['code']} ({len(items)} صنف)", g.user["full_name"]))
            conn.execute("INSERT INTO project_updates (project_id, kind, text, user) VALUES (?,?,?,?)",
                         (pid, "note", f"تم إرسال {len(items)} صنف إلى المورد «{sup['name']}» — مشروع {code}", g.user["full_name"]))
    finally:
        conn.close()
    db.audit(g.user["full_name"], "تفريع مشروع لمورد", f"{p['code']} → {code} ({sup['name']})")
    return jsonify(ok=True, id=sid, code=code)


@bp.route("/api/projects/<int:pid>", methods=["DELETE"])
@admin_required
def api_project_delete(pid):
    p = db.query_one("SELECT * FROM projects WHERE id=?", (pid,))
    if not p:
        return err("المشروع غير موجود", 404)
    if p["invoice_no"] or db.query_one("SELECT 1 FROM project_payments WHERE project_id=? LIMIT 1", (pid,)):
        return err("عليه فاتورة أو مدفوعات — ألغِها أولًا، أو غيّر الحالة إلى «ملغي»")
    if p["kind"] == "client" and _open_supplier_children(pid):
        return err("لا يمكن حذف مشروع العميل — مشاريع موردين تابعة له ما زالت شغالة. أغلقها أولًا")
    for f in db.query("SELECT * FROM project_files WHERE project_id=?", (pid,)):
        try:
            (UPLOAD_DIR / str(pid) / f["stored_name"]).unlink(missing_ok=True)
        except OSError:
            pass
    db.execute("DELETE FROM projects WHERE id=?", (pid,))
    db.audit(g.user["full_name"], "حذف مشروع", f"{p['code']} - {p['title']}")
    return jsonify(ok=True)


# ------------------------------------------------------------------
# العملاء والموردون (parties) — لكل طرف حساب فرعي تلقائي في دليل الحسابات
# ------------------------------------------------------------------
def _create_party_account(kind, name):
    grp = _acc_by_no_group(PARTY_GROUP_NO[kind])
    if not grp:
        return None
    acc_no = db.next_child_no(grp["id"])
    return db.execute("INSERT INTO accounts (acc_no, name, type, parent_id, is_group) VALUES (?,?,?,?,0)",
                      (acc_no, name, grp["type"], grp["id"]))


def _acc_by_no_group(no):
    return db.query_one("SELECT * FROM accounts WHERE acc_no=? AND is_group=1", (no,))


def _party_balances(party):
    """رصيد الطرف الإجمالي وبالفرع. العميل: موجب = مستحق علينا له. المورد: موجب = مستحق للمورد."""
    if not party["account_id"]:
        return {"total": 0, "by_region": {}}
    sign = 1 if party["kind"] == "client" else -1
    acc = db.query_one("SELECT opening_balance FROM accounts WHERE id=?", (party["account_id"],)) or {}
    by = {}
    for r in db.query(
            """SELECT je.region, SUM(jl.debit - jl.credit) m FROM journal_lines jl
               JOIN journal_entries je ON je.id=jl.entry_id
               WHERE jl.account_id=? AND je.status='posted' GROUP BY je.region""", (party["account_id"],)):
        by[r["region"]] = r["m"] or 0
    alloc = db.opening_alloc().get(party["account_id"], {})
    for reg, amt in alloc.items():
        by[reg] = by.get(reg, 0) + amt
    un = (acc.get("opening_balance") or 0) - sum(alloc.values())
    total = sum(by.values()) + un
    out = {k: round(v * sign, 2) for k, v in by.items() if abs(v) > 0.004}
    return {"total": round(total * sign, 2), "by_region": out, "unallocated_opening": round(un * sign, 2)}


@bp.route("/api/parties")
def api_parties():
    kind = request.args.get("kind")
    if kind not in STATUSES:
        return err("نوع غير صحيح")
    parties = db.query("SELECT * FROM parties WHERE kind=? ORDER BY is_active DESC, name", (kind,))
    projects = _project_rows("p.kind=?", (kind,))
    for pt in parties:
        mine = [r for r in projects if r["party_id"] == pt["id"]]
        opn = [r for r in mine if not r["is_closed"]]
        pt["projects_total"] = len(mine)
        pt["projects_open"] = len(opn)
        pt["open_value"] = round(sum(r["total"] * (r["exchange_rate"] or 1) for r in opn), 2)
        pt["balance"] = _party_balances(pt)["total"]
        pt["account_no"] = (db.query_one("SELECT acc_no FROM accounts WHERE id=?", (pt["account_id"],)) or {}).get("acc_no", "")
    return jsonify(parties=parties, base_currency=_base_currency())


@bp.route("/api/parties/<int:pid>/balances")
def api_party_balances(pid):
    pt = db.query_one("SELECT * FROM parties WHERE id=?", (pid,))
    if not pt:
        return err("غير موجود", 404)
    return jsonify(name=pt["name"], kind=pt["kind"], currency=_base_currency(), **_party_balances(pt))


def _party_payload(d):
    name = _s(d.get("name"), 150)
    if not name:
        raise ValueError("الاسم مطلوب")
    return {"name": name, "contact_person": _s(d.get("contact_person"), 100), "phone": _s(d.get("phone"), 40),
            "email": _s(d.get("email"), 100), "address": _s(d.get("address"), 250), "tax_no": _s(d.get("tax_no"), 40),
            "currency": _s(d.get("currency"), 10).upper(), "credit_limit": max(0.0, _f(d.get("credit_limit"))),
            "notes": _s(d.get("notes"), 1000)}


@bp.route("/api/parties", methods=["POST"])
@write_required
def api_party_create():
    d = request.json or {}
    kind = d.get("kind")
    if kind not in STATUSES:
        return err("نوع غير صحيح")
    try:
        c = _party_payload(d)
    except ValueError as e:
        return err(str(e))
    if db.query_one("SELECT 1 FROM parties WHERE kind=? AND name=?", (kind, c["name"])):
        return err("الاسم موجود بالفعل")
    acc = _create_party_account(kind, c["name"])
    pid = db.execute(
        "INSERT INTO parties (kind, name, contact_person, phone, email, address, tax_no, currency, credit_limit, notes, account_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (kind, c["name"], c["contact_person"], c["phone"], c["email"], c["address"], c["tax_no"], c["currency"],
         c["credit_limit"], c["notes"], acc))
    db.audit(g.user["full_name"], "إضافة عميل" if kind == "client" else "إضافة مورد", c["name"])
    return jsonify(ok=True, id=pid, has_account=bool(acc))


@bp.route("/api/parties/<int:pid>", methods=["PUT"])
@write_required
def api_party_update(pid):
    pt = db.query_one("SELECT * FROM parties WHERE id=?", (pid,))
    if not pt:
        return err("غير موجود", 404)
    d = request.json or {}
    try:
        c = _party_payload(d)
    except ValueError as e:
        return err(str(e))
    if db.query_one("SELECT 1 FROM parties WHERE kind=? AND name=? AND id<>?", (pt["kind"], c["name"], pid)):
        return err("الاسم مستخدم بالفعل")
    active = 1 if d.get("is_active", True) in (True, 1, "1") else 0
    db.execute("UPDATE parties SET name=?, contact_person=?, phone=?, email=?, address=?, tax_no=?, currency=?, "
               "credit_limit=?, notes=?, is_active=? WHERE id=?",
               (c["name"], c["contact_person"], c["phone"], c["email"], c["address"], c["tax_no"], c["currency"],
                c["credit_limit"], c["notes"], active, pid))
    if pt["account_id"] and c["name"] != pt["name"]:
        db.execute("UPDATE accounts SET name=? WHERE id=?", (c["name"], pt["account_id"]))
    if not pt["account_id"]:
        acc = _create_party_account(pt["kind"], c["name"])
        if acc:
            db.execute("UPDATE parties SET account_id=? WHERE id=?", (acc, pid))
    db.audit(g.user["full_name"], "تعديل عميل/مورد", c["name"])
    return jsonify(ok=True)


@bp.route("/api/parties/<int:pid>", methods=["DELETE"])
@admin_required
def api_party_delete(pid):
    pt = db.query_one("SELECT * FROM parties WHERE id=?", (pid,))
    if not pt:
        return err("غير موجود", 404)
    if db.query_one("SELECT 1 FROM projects WHERE party_id=? OR for_client_id=? LIMIT 1", (pid, pid)):
        return err("له مشاريع — لا يمكن حذفه. استخدم «إيقاف» بدل الحذف")
    if pt["account_id"] and db.query_one("SELECT 1 FROM journal_lines WHERE account_id=? LIMIT 1", (pt["account_id"],)):
        return err("حسابه عليه حركات في دفتر اليومية — استخدم «إيقاف» بدل الحذف")
    db.execute("DELETE FROM parties WHERE id=?", (pid,))
    if pt["account_id"]:
        db.execute("DELETE FROM account_openings WHERE account_id=?", (pt["account_id"],))
        db.execute("DELETE FROM accounts WHERE id=?", (pt["account_id"],))
    db.audit(g.user["full_name"], "حذف عميل/مورد", pt["name"])
    return jsonify(ok=True)


# ------------------------------------------------------------------
# طباعة المستندات (HTML جاهز للطباعة / حفظ PDF من المتصفح)
# ------------------------------------------------------------------
DOCS = {
    "quote":   {"title": "عرض سعر", "kind": "client", "prices": True},
    "invoice": {"title": "فاتورة", "kind": "client", "prices": True},
    "rfq":     {"title": "طلب عرض سعر", "kind": "supplier", "prices": False},
    "po":      {"title": "أمر توريد", "kind": "supplier", "prices": True},
}


@bp.route("/projects/<int:pid>/print/<doc>")
def project_print(pid, doc):
    spec = DOCS.get(doc)
    full = _full_project(pid)
    if not spec or not full or full["project"]["kind"] != spec["kind"]:
        abort(404)
    p = full["project"]
    number = {"quote": p["quote_no"], "invoice": p["invoice_no"]}.get(doc) or p["code"]
    date_ = {"quote": p["quote_date"], "invoice": p["invoice_date"]}.get(doc) or p["start_date"] or date.today().isoformat()
    party = db.query_one("SELECT * FROM parties WHERE id=?", (p["party_id"],))
    return render_template(
        "print_doc.html", doc=doc, spec=spec, p=p, items=full["items"], t=p["totals"], party=party, number=number,
        doc_date=date_, draft=(doc in ("quote", "invoice") and number == p["code"]),
        co={k: db.get_setting("doc_" + k) for k in ("company_address", "company_phone", "company_tax_no", "footer")},
        has_dept=any(i["department"] for i in full["items"]), payments_total=p["paid"])


def init_app(app):
    app.register_blueprint(bp)
