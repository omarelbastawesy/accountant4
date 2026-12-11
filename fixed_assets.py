# -*- coding: utf-8 -*-
"""الأصول الثابتة والإهلاك التلقائي — منطق الحساب والترحيل (بدون Flask).

القواعد المعتمدة:
  • الإهلاك شهري، ويبدأ من شهر `dep_start` (افتراضيًا شهر الشراء) بالكامل.
  • القسط الثابت:   (التكلفة − الخردة) × النسبة السنوية ÷ 12
  • القسط المتناقص: (التكلفة − المجمّع) × النسبة السنوية ÷ 12  (لا ينزل عن قيمة الخردة)
  • لا يتجاوز المجمّع أبدًا (التكلفة − الخردة)؛ آخر قسط يُقصّ تلقائيًا.
  • كل شهر ينتج قيدًا واحدًا لكل فرع (منطقة): مدين مصروف الإهلاك / دائن مجمع الإهلاك.
  • `opening_accum` مجمّع إهلاك سابق لأصل مُرحَّل (موجود أصلًا في الرصيد الافتتاحي للحساب)
    فيُحتسب في صافي القيمة ولا يُنشأ له قيد.
"""
import calendar
import re
from datetime import date, datetime

import database as db

PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
MAX_CATCHUP_MONTHS = 120       # حماية: أقصى عدد شهور يتم تشغيله دفعة واحدة
METHODS = {"straight": "قسط ثابت", "declining": "قسط متناقص"}


# ------------------------------------------------------------------
# أدوات التواريخ
# ------------------------------------------------------------------
def period_of(iso_date):
    return str(iso_date)[:7]


def last_day_of(period):
    y, m = int(period[:4]), int(period[5:7])
    return f"{period}-{calendar.monthrange(y, m)[1]:02d}"


def next_period(period):
    y, m = int(period[:4]), int(period[5:7])
    return f"{y + 1}-01" if m == 12 else f"{y}-{m + 1:02d}"


def periods_between(first, last):
    """كل الشهور من first إلى last شاملة الطرفين (YYYY-MM)."""
    out, p = [], first
    while p <= last:
        out.append(p)
        p = next_period(p)
    return out


def valid_date(s):
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return True
    except (TypeError, ValueError):
        return False


# ------------------------------------------------------------------
# حساب القسط
# ------------------------------------------------------------------
def monthly_amount(asset, accum):
    """قسط شهر واحد لأصل مجمّعه الحالي `accum` (يشمل opening_accum)."""
    cost = asset["cost"]
    salvage = asset["salvage_value"] or 0
    remaining = round(cost - salvage - accum, 2)
    if remaining < 0.01:
        return 0.0
    rate = (asset["rate"] or 0) / 100.0
    if asset["method"] == "declining":
        amt = (cost - accum) * rate / 12.0
    else:
        amt = (cost - salvage) * rate / 12.0
    return round(min(max(amt, 0.0), remaining), 2)


def asset_state(conn, asset):
    """يرجع (المجمّع الحالي, آخر شهر مُهلَك أو None)."""
    r = conn.execute(
        "SELECT COALESCE(SUM(amount),0) s, MAX(period) last_p FROM asset_depreciation WHERE asset_id=?",
        (asset["id"],)).fetchone()
    return round((asset["opening_accum"] or 0) + (r["s"] or 0), 2), r["last_p"]


def _first_pending(asset, last_p):
    return next_period(last_p) if last_p else asset["dep_start"]


# ------------------------------------------------------------------
# تخطيط وتشغيل الإهلاك
# ------------------------------------------------------------------
def plan_run(conn, upto, region=None):
    """يحسب (بدون كتابة) كل أقساط الإهلاك المستحقة حتى شهر `upto`.
    يرجع قائمة صفوف مرتبة حسب (الشهر، الفرع، الكود)."""
    q = "SELECT * FROM fixed_assets WHERE status='active'"
    args = []
    if region:
        q += " AND region=?"
        args.append(region)
    rows = []
    for a in conn.execute(q, args).fetchall():
        a = dict(a)
        accum, last_p = asset_state(conn, a)
        start = _first_pending(a, last_p)
        for p in periods_between(start, upto):
            amt = monthly_amount(a, accum)
            if amt <= 0:
                break
            accum = round(accum + amt, 2)
            rows.append({
                "asset_id": a["id"], "code": a["code"], "name": a["name"], "region": a["region"],
                "period": p, "amount": amt, "accum_after": accum,
                "expense_account_id": a["expense_account_id"], "accum_account_id": a["accum_account_id"],
            })
    rows.sort(key=lambda r: (r["period"], r["region"], r["code"]))
    return rows


def run_summary(rows):
    """تجميع المعاينة لكل (شهر، فرع)."""
    groups = {}
    for r in rows:
        g = groups.setdefault((r["period"], r["region"]), {"period": r["period"], "region": r["region"],
                                                           "count": 0, "total": 0.0})
        g["count"] += 1
        g["total"] = round(g["total"] + r["amount"], 2)
    return sorted(groups.values(), key=lambda g: (g["period"], g["region"]))


def execute_run(conn, upto, region, user_id, status="posted"):
    """ينفّذ الإهلاك حتى `upto` داخل معاملة واحدة (كله أو لا شيء). يرجع قائمة القيود المُنشأة."""
    rows = plan_run(conn, upto, region)
    if not rows:
        return []
    months = {r["period"] for r in rows}
    if len(months) > MAX_CATCHUP_MONTHS:
        raise ValueError(f"الإهلاك المتأخر يغطي {len(months)} شهرًا — الحد الأقصى {MAX_CATCHUP_MONTHS} في المرة الواحدة. "
                         "اختر شهرًا أقرب ثم أعد التشغيل")
    created = []
    groups = {}
    for r in rows:
        groups.setdefault((r["period"], r["region"]), []).append(r)
    for (period, reg), items in sorted(groups.items()):
        # تجميع السطور لكل زوج (مصروف، مجمّع) حتى يكون القيد مختصرًا
        pairs = {}
        for it in items:
            k = (it["expense_account_id"], it["accum_account_id"])
            pairs[k] = round(pairs.get(k, 0.0) + it["amount"], 2)
        lines = []
        for (exp_id, acc_id), amt in pairs.items():
            lines.append({"account_id": exp_id, "debit": amt, "credit": 0})
            lines.append({"account_id": acc_id, "debit": 0, "credit": amt})
        total = round(sum(pairs.values()), 2)
        eid, mv = db.insert_entry(
            conn, entry_date=last_day_of(period), region=reg,
            description=f"قيد إهلاك الأصول الثابتة عن شهر {period} — {reg}",
            lines=lines, status=status, entry_type="تسوية", created_by=user_id)
        for it in items:
            conn.execute("INSERT INTO asset_depreciation (asset_id, period, amount, entry_id) VALUES (?,?,?,?)",
                         (it["asset_id"], period, it["amount"], eid))
        created.append({"entry_id": eid, "movement_no": mv, "period": period, "region": reg,
                        "assets": len(items), "total": total})
    return created


def cancel_run(conn, period, region):
    """يلغي إهلاك شهر معيّن لفرع معيّن (يحذف القيد وأقساط الأصول). يرفض لو فيه شهر أحدث لنفس الأصول.
    يرجع (عدد الأصول, رقم الحركة) أو يرفع ValueError."""
    entries = conn.execute(
        """SELECT DISTINCT je.id, je.movement_no, je.status FROM asset_depreciation d
           JOIN journal_entries je ON je.id = d.entry_id
           WHERE d.period=? AND je.region=?""", (period, region)).fetchall()
    if not entries:
        raise ValueError("لا يوجد إهلاك مسجّل لهذا الشهر والفرع")
    ids = [e["id"] for e in entries]
    ph = ",".join("?" * len(ids))
    deps = conn.execute(f"SELECT id, asset_id FROM asset_depreciation WHERE entry_id IN ({ph})", ids).fetchall()
    for d in deps:
        later = conn.execute("SELECT period FROM asset_depreciation WHERE asset_id=? AND period>?",
                             (d["asset_id"], period)).fetchone()
        if later:
            raise ValueError(f"لا يمكن إلغاء {period} لأن هناك إهلاكًا لاحقًا ({later['period']}) — ألغِ الأحدث أولًا")
    disposed = conn.execute(
        f"""SELECT fa.code FROM fixed_assets fa JOIN asset_depreciation d ON d.asset_id=fa.id
            WHERE d.entry_id IN ({ph}) AND fa.status='disposed'""", ids).fetchone()
    if disposed:
        raise ValueError(f"الأصل {disposed['code']} تم التصرف فيه — ألغِ التصرف أولًا")
    conn.execute(f"DELETE FROM asset_depreciation WHERE entry_id IN ({ph})", ids)
    conn.execute(f"DELETE FROM journal_entries WHERE id IN ({ph})", ids)
    return len(deps), ", ".join(e["movement_no"] for e in entries)


# ------------------------------------------------------------------
# التصرف في الأصل (بيع / تخريد)
# ------------------------------------------------------------------
def dispose(conn, asset, disp_date, proceeds, proceeds_account_id, gain_account_id, loss_account_id, user_id):
    """يسجّل بيع/تخريد الأصل: يُقفل المجمّع والتكلفة ويثبّت الربح/الخسارة. يرجع dict بالنتيجة."""
    if asset["status"] == "disposed":
        raise ValueError("الأصل تم التصرف فيه بالفعل")
    if not valid_date(disp_date):
        raise ValueError("تاريخ التصرف غير صحيح")
    if disp_date < asset["purchase_date"]:
        raise ValueError("تاريخ التصرف قبل تاريخ الشراء")
    accum, last_p = asset_state(conn, asset)
    need = period_of(disp_date)
    # لازم الإهلاك يكون مشغّل حتى شهر التصرف (إلا لو الأصل اكتمل إهلاكه أو لم يبدأ بعد)
    pend = _first_pending(asset, last_p)
    if pend <= need and monthly_amount(asset, accum) > 0:
        raise ValueError(f"شغّل الإهلاك حتى شهر {need} أولًا قبل التصرف في الأصل (آخر شهر مُهلَك: {last_p or 'لا يوجد'})")
    if last_p and last_p > need:
        raise ValueError(f"تاريخ التصرف أقدم من آخر شهر إهلاك ({last_p}) — ألغِ الإهلاك اللاحق أو اختر تاريخًا أحدث")
    proceeds = round(proceeds or 0, 2)
    if proceeds < 0:
        raise ValueError("قيمة البيع لا يمكن أن تكون سالبة")
    if proceeds > 0 and not proceeds_account_id:
        raise ValueError("اختر حساب استلام قيمة البيع (صندوق/بنك/عملاء)")
    cost = round(asset["cost"], 2)
    gain = round(proceeds + accum - cost, 2)       # + ربح / − خسارة
    lines = []
    if accum > 0:
        lines.append({"account_id": asset["accum_account_id"], "debit": accum, "credit": 0})
    if proceeds > 0:
        lines.append({"account_id": proceeds_account_id, "debit": proceeds, "credit": 0})
    lines.append({"account_id": asset["asset_account_id"], "debit": 0, "credit": cost})
    if gain > 0.004:
        if not gain_account_id:
            raise ValueError("اختر حساب أرباح بيع الأصول (إيراد)")
        lines.append({"account_id": gain_account_id, "debit": 0, "credit": gain})
    elif gain < -0.004:
        if not loss_account_id:
            raise ValueError("اختر حساب خسائر بيع/تخريد الأصول (مصروف)")
        lines.append({"account_id": loss_account_id, "debit": -gain, "credit": 0})
    kind = "بيع" if proceeds > 0 else "تخريد"
    eid, mv = db.insert_entry(
        conn, entry_date=disp_date, region=asset["region"],
        description=f"{kind} أصل ثابت: {asset['name']} ({asset['code']})",
        lines=lines, status="posted", entry_type="عادي", created_by=user_id)
    conn.execute(
        "UPDATE fixed_assets SET status='disposed', disposal_date=?, disposal_amount=?, disposal_entry_id=? WHERE id=?",
        (disp_date, proceeds, eid, asset["id"]))
    return {"entry_id": eid, "movement_no": mv, "gain": gain, "accum": accum, "kind": kind}


def undo_dispose(conn, asset):
    if asset["status"] != "disposed":
        raise ValueError("الأصل غير متصرَّف فيه")
    if asset["disposal_entry_id"]:
        conn.execute("DELETE FROM journal_entries WHERE id=?", (asset["disposal_entry_id"],))
    conn.execute("UPDATE fixed_assets SET status='active', disposal_date=NULL, disposal_amount=NULL, "
                 "disposal_entry_id=NULL WHERE id=?", (asset["id"],))


# ------------------------------------------------------------------
# السجل والجداول
# ------------------------------------------------------------------
def register(conn, region=None, category_id=None, status=None, q=None, asof=None):
    """سجل الأصول مع المجمّع وصافي القيمة. asof (YYYY-MM-DD) يحسب الوضع في تاريخ سابق."""
    where, args = ["1=1"], []
    if region:
        where.append("fa.region=?"); args.append(region)
    if category_id:
        where.append("fa.category_id=?"); args.append(int(category_id))
    if status in ("active", "disposed"):
        where.append("fa.status=?"); args.append(status)
    if q:
        where.append("(fa.name LIKE ? OR fa.code LIKE ? OR fa.serial_no LIKE ?)")
        args += [f"%{q}%"] * 3
    if asof:
        where.append("fa.purchase_date<=?"); args.append(asof)
    dep_cond = "AND d.period<=?" if asof else ""
    dep_args = [period_of(asof)] if asof else []
    rows = conn.execute(
        f"""SELECT fa.*, c.name AS category_name,
                   COALESCE((SELECT SUM(d.amount) FROM asset_depreciation d
                             WHERE d.asset_id=fa.id {dep_cond}),0) AS dep_total,
                   COALESCE((SELECT MAX(d.period) FROM asset_depreciation d WHERE d.asset_id=fa.id),'') AS last_period
            FROM fixed_assets fa JOIN asset_categories c ON c.id=fa.category_id
            WHERE {' AND '.join(where)}
            ORDER BY fa.region, fa.code""", dep_args + args).fetchall()
    out, tot = [], {"cost": 0.0, "accum": 0.0, "nbv": 0.0, "month_dep": 0.0}
    for r in rows:
        a = dict(r)
        disposed_before = bool(asof and a["status"] == "disposed" and a["disposal_date"] and a["disposal_date"] <= asof)
        a["accum"] = round((a["opening_accum"] or 0) + (a["dep_total"] or 0), 2)
        a["nbv"] = round(a["cost"] - a["accum"], 2)
        a["next_month_dep"] = 0.0 if (a["status"] == "disposed" or disposed_before) else monthly_amount(a, a["accum"])
        if disposed_before:
            a["cost"], a["accum"], a["nbv"] = 0.0, 0.0, 0.0
        else:
            tot["cost"] += a["cost"]; tot["accum"] += a["accum"]; tot["nbv"] += a["nbv"]
            tot["month_dep"] += a["next_month_dep"]
        out.append(a)
    return out, {k: round(v, 2) for k, v in tot.items()}


def projected_schedule(conn, asset, limit=600):
    """جدول الإهلاك: الفعلي المسجّل + المتوقع لباقي العمر حتى اكتمال الإهلاك."""
    actual = conn.execute("SELECT period, amount FROM asset_depreciation WHERE asset_id=? ORDER BY period",
                          (asset["id"],)).fetchall()
    accum = round(asset["opening_accum"] or 0, 2)
    rows = []
    for d in actual:
        accum = round(accum + d["amount"], 2)
        rows.append({"period": d["period"], "amount": d["amount"], "accum": accum,
                     "nbv": round(asset["cost"] - accum, 2), "actual": True})
    if asset["status"] == "active":
        p = next_period(actual[-1]["period"]) if actual else asset["dep_start"]
        for _ in range(limit):
            amt = monthly_amount(asset, accum)
            if amt <= 0:
                break
            accum = round(accum + amt, 2)
            rows.append({"period": p, "amount": amt, "accum": accum,
                         "nbv": round(asset["cost"] - accum, 2), "actual": False})
            p = next_period(p)
    return rows


def runs_list(conn, region=None, period_from=None, period_to=None):
    """قيود الإهلاك المنفّذة مجمّعة (شهر، فرع)."""
    where, args = ["1=1"], []
    if region:
        where.append("je.region=?"); args.append(region)
    if period_from:
        where.append("d.period>=?"); args.append(period_from)
    if period_to:
        where.append("d.period<=?"); args.append(period_to)
    rows = conn.execute(
        f"""SELECT d.period, je.region, je.id AS entry_id, je.movement_no, je.status,
                   COUNT(*) AS assets, ROUND(SUM(d.amount),2) AS total
            FROM asset_depreciation d JOIN journal_entries je ON je.id=d.entry_id
            WHERE {' AND '.join(where)}
            GROUP BY d.period, je.region, je.id
            ORDER BY d.period DESC, je.region""", args).fetchall()
    return [dict(r) for r in rows]


def next_code(conn):
    mx = 0
    for r in conn.execute("SELECT code FROM fixed_assets"):
        m = re.search(r"(\d+)$", r["code"] or "")
        if m:
            mx = max(mx, int(m.group(1)))
    return f"FA-{mx + 1:04d}"
