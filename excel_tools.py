# -*- coding: utf-8 -*-
"""أدوات الإكسيل: تصدير منسّق + استيراد من القوالب"""
import io
import re
from datetime import datetime, date

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties
from openpyxl.worksheet.page import PageMargins
from openpyxl.worksheet.datavalidation import DataValidation

# ---------- الألوان (رسمي: خط أسود Bold وحدود سوداء — مناسب للطباعة) ----------
INK = "000000"        # كل الخطوط أسود
HDR_GRAY = "D9D9D9"   # رمادي فاتح لرأس الجدول
ALT = "F2F2F2"        # تظليل الصفوف الفردية
TOT_GRAY = "BFBFBF"   # صف الإجمالي

# أسماء قديمة للحفاظ على توافق الكود الداخلي
NAVY = HDR_GRAY
NAVY_DARK = HDR_GRAY
GOLD = TOT_GRAY
BORDER_C = INK

THIN = Side(style="thin", color=BORDER_C)
BORDER_ALL = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)

F_TITLE = Font(name="Arial", size=16, bold=True, color=INK)
F_SUB = Font(name="Arial", size=11, bold=True, color=INK)
F_HEADER = Font(name="Arial", size=11, bold=True, color=INK)
F_DATA = Font(name="Arial", size=11, bold=True, color=INK)
F_TOTAL = Font(name="Arial", size=12, bold=True, color=INK)

FILL_TITLE = PatternFill("solid", fgColor=HDR_GRAY)
FILL_HEADER = PatternFill("solid", fgColor=HDR_GRAY)
FILL_ALT = PatternFill("solid", fgColor=ALT)
FILL_TOTAL = PatternFill("solid", fgColor=TOT_GRAY)

CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
RIGHT = Alignment(horizontal="right", vertical="center")
LEFT_NUM = Alignment(horizontal="center", vertical="center")



def _auto_widths(ws, headers, rows, min_w=10, max_w=44):
    for i in range(len(headers)):
        col = get_column_letter(i + 1)
        longest = len(str(headers[i]))
        for r in rows:
            v = r[i] if i < len(r) else ""
            if isinstance(v, (datetime, date)):
                longest = max(longest, 10)
            else:
                longest = max(longest, len(str(v if v is not None else "")))
        ws.column_dimensions[col].width = min(max(min_w, longest * 1.35 + 4), max_w)


def build_report(sheet_name, title, subtitles, headers, rows,
                 totals=None, num_cols=(), date_cols=(), landscape=True):
    """يبني ورقة تقرير كاملة التنسيق ويرجع (wb, ws, next_row)"""
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.sheet_view.rightToLeft = True
    ncol = len(headers)

    # شريط العنوان
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ncol)
    c = ws.cell(row=1, column=1, value=title)
    c.font = F_TITLE
    c.fill = FILL_TITLE
    c.alignment = CENTER
    ws.row_dimensions[1].height = 32

    # أسطر البيانات الفرعية (الشركة / الفترة / المنطقة ...)
    r = 2
    for sub in subtitles:
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=ncol)
        c = ws.cell(row=r, column=1, value=sub)
        c.font = F_SUB
        c.fill = FILL_TITLE
        c.alignment = CENTER
        ws.row_dimensions[r].height = 18
        r += 1
    r += 1  # صف فاصل

    # رأس الجدول
    hdr_row = r
    for i, h in enumerate(headers, start=1):
        c = ws.cell(row=hdr_row, column=i, value=h)
        c.font = F_HEADER
        c.fill = FILL_HEADER
        c.alignment = CENTER
        c.border = BORDER_ALL
    ws.row_dimensions[hdr_row].height = 26

    # البيانات
    rr = hdr_row + 1
    for idx, row in enumerate(rows):
        for i in range(ncol):
            v = row[i] if i < len(row) else None
            c = ws.cell(row=rr, column=i + 1, value=v)
            c.font = F_DATA
            c.border = BORDER_ALL
            c.alignment = LEFT_NUM if (i in num_cols or i in date_cols) else RIGHT
            if idx % 2 == 1:
                c.fill = FILL_ALT
            if i in num_cols:
                c.number_format = "#,##0.00"
            elif i in date_cols:
                c.number_format = "dd/mm/yyyy"
        rr += 1

    # صف الإجمالي
    if totals is not None and len(rows) > 0:
        for i in range(ncol):
            v = totals[i] if i < len(totals) else None
            c = ws.cell(row=rr, column=i + 1, value=v)
            c.font = F_TOTAL
            c.fill = FILL_TOTAL
            c.border = BORDER_ALL
            c.alignment = LEFT_NUM if i in num_cols else CENTER
            if i in num_cols:
                c.number_format = "#,##0.00"
        ws.row_dimensions[rr].height = 22
        rr += 1

    _auto_widths(ws, headers, rows)

    # تجميد + فلترة + طباعة
    ws.freeze_panes = ws.cell(row=hdr_row + 1, column=1)
    ws.auto_filter.ref = f"A{hdr_row}:{get_column_letter(ncol)}{max(hdr_row, rr - 1)}"
    ws.page_setup.orientation = "landscape" if landscape else "portrait"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.print_options.horizontalCentered = True
    # تنسيقات الطباعة: تكرار رأس الجدول في كل صفحة + هوامش + ترقيم صفحات
    ws.print_title_rows = f"{hdr_row}:{hdr_row}"
    ws.page_margins = PageMargins(left=0.4, right=0.4, top=0.6, bottom=0.6,
                                  header=0.3, footer=0.3)
    ws.oddFooter.center.text = "صفحة &P من &N"
    ws.oddFooter.center.size = 9
    ws.oddFooter.center.font = "Arial"

    return wb, ws, rr


def to_bytes(wb):
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def fmt_date(d):
    if isinstance(d, (datetime, date)):
        return d.strftime("%d/%m/%Y")
    return str(d or "")


# ======================================================================
# الاستيراد
# ======================================================================

AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def norm_text(v):
    if v is None:
        return ""
    s = str(v).translate(AR_DIGITS)
    return re.sub(r"\s+", " ", s).strip()


def parse_number(v):
    if v is None or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = norm_text(v).replace(",", "").replace("٫", ".").replace("٬", "")
    if s in ("-", ""):
        return 0.0
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    try:
        n = float(s)
        return -n if neg else n
    except ValueError:
        return 0.0


def parse_date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = norm_text(v)
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def find_header(ws, synonyms):
    """يبحث عن صف العناوين ويرجع خريطة: المفتاح -> رقم العمود"""
    best_row, best_map, best_score = None, {}, 0
    max_r = min(ws.max_row, 30)
    max_c = min(ws.max_column, 40)
    for r in range(1, max_r + 1):
        cells = {}
        for c in range(1, max_c + 1):
            t = norm_text(ws.cell(row=r, column=c).value)
            if t:
                cells[c] = t
        if len(cells) < 2:
            continue
        mapping, score = {}, 0
        for key, keys_list in synonyms.items():
            found = None
            for c, t in cells.items():
                tl = t.replace("إ", "ا").replace("أ", "ا").replace("ى", "ي").replace("ة", "ه")
                for k in keys_list:
                    k2 = k.replace("إ", "ا").replace("أ", "ا").replace("ى", "ي").replace("ة", "ه")
                    if t == k2 or tl == k2:
                        found = c
                        break
                if found:
                    break
            if not found:
                for c, t in cells.items():
                    for k in keys_list:
                        if k in t:
                            found = c
                            break
                    if found:
                        break
            if found:
                mapping[key] = found
                score += 1
        if score > best_score:
            best_score, best_row, best_map = score, r, mapping
    return best_row, best_map, best_score


SYN_ACCOUNTS = {
    "name": ["اسم الحساب", "اسم الحساب", "الحساب", "الاسم"],
    "acc_no": ["رقم الحساب", "كود الحساب", "الكود", "رقم"],
    "type": ["النوع", "نوع الحساب"],
    "opening": ["رصيد افتتاحي", "افتتاحي"],
    "parent": ["الحساب الأب", "رقم الحساب الأب", "الحساب الاب", "رقم الحساب الاب", "يتبع"],
    "group": ["طبيعة الحساب", "مجمّع", "مجمع"],
}

SYN_JOURNAL = {
    "movement": ["رقم الحركة", "رقم الحركه", "رقم القيد", "قيد", "الحركة"],
    "date": ["التاريخ", "تاريخ"],
    "debit": ["مدين", "له"],
    "credit": ["دائن", "عليه"],
    "name": ["اسم الحساب", "إسم الحساب", "اسم الحساب", "الحساب", "الاسم"],
    "acc_no": ["رقم الحساب", "كود الحساب", "الكود"],
    "desc": ["البيان", "شرح", "الوصف", "ملاحظات"],
    "region": ["المنطقة", "المنطقه", "منطقة", "الفرع", "فرع"],
}


def read_accounts_template(stream):
    """يقرأ دليل حسابات.xlsx ويرجع (قائمة صفوف, أخطاء)"""
    wb = load_workbook(stream, data_only=True)
    ws = wb.active
    errors, out = [], []
    hdr_row, hmap, score = find_header(ws, SYN_ACCOUNTS)
    if not hdr_row or "acc_no" not in hmap or "name" not in hmap:
        return [], ["لم يتم العثور على عمودي (اسم الحساب / رقم الحساب). تأكد من استخدام القالب الصحيح."]
    for r in range(hdr_row + 1, ws.max_row + 1):
        acc_no = norm_text(ws.cell(row=r, column=hmap["acc_no"]).value)
        name = norm_text(ws.cell(row=r, column=hmap["name"]).value)
        acc_type = norm_text(ws.cell(row=r, column=hmap["type"]).value) if "type" in hmap else ""
        opening = parse_number(ws.cell(row=r, column=hmap["opening"]).value) if "opening" in hmap else 0.0
        if not acc_no and not name:
            continue
        if not acc_no or not name:
            errors.append(f"صف {r}: اسم الحساب ورقم الحساب مطلوبان معًا — تم تخطيه")
            continue
        parent = norm_text(ws.cell(row=r, column=hmap["parent"]).value) if "parent" in hmap else ""
        gval = norm_text(ws.cell(row=r, column=hmap["group"]).value) if "group" in hmap else ""
        gval = gval.replace("ّ", "")
        is_group = bool(gval) and (gval.startswith("مجم") or gval.lower() in ("نعم", "yes", "true", "1", "y", "group"))
        out.append({"acc_no": acc_no, "name": name, "type": acc_type, "opening": opening,
                    "parent": parent, "is_group": is_group})
    return out, errors


def read_journal_template(stream):
    """يقرأ دفتر اليومية.xlsx ويرجع (مجموعات القيود, أخطاء)"""
    wb = load_workbook(stream, data_only=True)
    ws = wb.active
    errors, groups, order = [], {}, []
    hdr_row, hmap, score = find_header(ws, SYN_JOURNAL)
    required = {"movement", "acc_no"}
    if not hdr_row or not required.issubset(hmap.keys()):
        return [], ["لم يتم التعرف على أعمدة القالب. تأكد أن الملف يحتوي: رقم الحركة، التاريخ، مدين، دائن، إسم الحساب، رقم الحساب، البيان."]

    def cellv(r, key):
        if key not in hmap:
            return None
        return ws.cell(row=r, column=hmap[key]).value

    auto_seq = 0
    for r in range(hdr_row + 1, ws.max_row + 1):
        acc_no = norm_text(cellv(r, "acc_no"))
        name = norm_text(cellv(r, "name"))
        debit = parse_number(cellv(r, "debit"))
        credit = parse_number(cellv(r, "credit"))
        if not acc_no and debit == 0 and credit == 0:
            continue
        mv_raw = norm_text(cellv(r, "movement"))
        if not mv_raw:
            auto_seq += 1
            mv_raw = f"#تلقائي-{auto_seq}"
        dt = parse_date(cellv(r, "date"))
        desc = norm_text(cellv(r, "desc"))
        region = norm_text(cellv(r, "region"))
        line = {"row": r, "acc_no": acc_no, "name": name, "debit": debit, "credit": credit}
        if debit != 0 and credit != 0:
            errors.append(f"صف {r}: لا يمكن إدخال مدين ودائن معًا — تم تخطيه")
            continue
        if debit == 0 and credit == 0:
            errors.append(f"صف {r}: قيمة المدين والدائن صفر — تم تخطيه")
            continue
        if mv_raw not in groups:
            groups[mv_raw] = {"movement": mv_raw, "date": dt, "desc": desc,
                              "region": region, "lines": []}
            order.append(mv_raw)
        g = groups[mv_raw]
        g["lines"].append(line)
        if dt and not g["date"]:
            g["date"] = dt
        if desc and not g["desc"]:
            g["desc"] = desc
        if region and not g["region"]:
            g["region"] = region
    return [groups[k] for k in order], errors


# ======================================================================
# تصديرات التقارير
# ======================================================================

def export_accounts(accounts, company):
    headers = ["رقم الحساب", "اسم الحساب", "النوع", "الرصيد الافتتاحي", "الحساب الأب", "طبيعة الحساب"]
    rows = [[a["acc_no"], a["name"], a["type"] or "", a["opening_balance"],
             a.get("parent_no", ""), "مجمّع" if a.get("is_group") else "فرعي"] for a in accounts]
    # الرصيد الافتتاحي في العمود على الجانب الطبيعي للنوع؛ الإجمالي = فرق (مدين − دائن) ويجب أن يساوي صفرًا
    total = round(sum(a.get("opening_signed", a["opening_balance"]) for a in accounts if not a.get("is_group")), 2)
    wb, ws, nr = build_report(
        "دليل حسابات", "دليل الحسابات",
        [company],
        headers, rows,
        totals=["", "فرق الافتتاحي (مدين − دائن)", "", total, "", ""],
        num_cols=(3,), landscape=False,
    )
    return to_bytes(wb)


def export_journal(entries, company, subtitle_extra=""):
    headers = ["رقم الحركة", "التاريخ", "رقم الحساب", "إسم الحساب", "البيان",
               "المنطقة", "نوع القيد", "الحالة", "مدين", "دائن"]
    rows, td, tc = [], 0.0, 0.0
    for e in entries:
        status = "مرحل" if e["status"] == "posted" else "مسودة"
        etype = e.get("entry_type") or "عادي"
        d = datetime.strptime(e["entry_date"], "%Y-%m-%d").date() if isinstance(e["entry_date"], str) else e["entry_date"]
        for ln in e["lines"]:
            rows.append([e["movement_no"], d, ln["acc_no"], ln["name"],
                         e["description"], e["region"], etype, status, ln["debit"], ln["credit"]])
            td += ln["debit"]
            tc += ln["credit"]
    subs = [company]
    if subtitle_extra:
        subs.append(subtitle_extra)
    wb, ws, nr = build_report(
        "دفتر اليومية", "دفتر اليومية", subs, headers, rows,
        totals=["", "", "", "", "", "", "", "الإجمالي", round(td, 2), round(tc, 2)],
        num_cols=(8, 9), date_cols=(1,),
    )
    return to_bytes(wb)


def export_ledger(account, opening, rows, totals, company, subtitle_extra=""):
    headers = ["التاريخ", "رقم الحركة", "البيان", "المنطقة", "مدين", "دائن", "الرصيد"]
    xrows = []
    for rw in rows:
        d = datetime.strptime(rw["date"], "%Y-%m-%d").date() if isinstance(rw["date"], str) else rw["date"]
        xrows.append([d, rw["movement_no"], rw["description"], rw["region"],
                      rw["debit"], rw["credit"], rw["balance"]])
    subs = [company, f"الحساب: {account['acc_no']} - {account['name']}", f"الرصيد الافتتاحي: {opening:,.2f}"]
    if subtitle_extra:
        subs.append(subtitle_extra)
    wb, ws, nr = build_report(
        "الأستاذ العام", "الأستاذ العام", subs, headers, xrows,
        totals=["", "", "الإجمالي", "",
                round(totals["debit"], 2), round(totals["credit"], 2), round(totals["balance"], 2)],
        num_cols=(4, 5, 6), date_cols=(0,),
    )
    return to_bytes(wb)


def export_trial(rows, totals, company, subtitle_extra=""):
    headers = ["رقم الحساب", "اسم الحساب", "افتتاحي مدين", "افتتاحي دائن",
               "حركة مدين", "حركة دائن", "رصيد مدين", "رصيد دائن"]
    subs = [company]
    if subtitle_extra:
        subs.append(subtitle_extra)
    wb, ws, nr = build_report(
        "ميزان المراجعة", "ميزان المراجعة", subs, headers, rows,
        totals=["", "الإجمالي"] + [round(totals[k], 2) for k in
                                   ["o_debit", "o_credit", "p_debit", "p_credit", "f_debit", "f_credit"]],
        num_cols=(2, 3, 4, 5, 6, 7),
    )
    return to_bytes(wb)


def export_budget(entries, summary, company, subtitle_extra=""):
    headers = ["رقم الحساب", "اسم الحساب", "النوع", "الميزانية", "المنفّذ", "الفرق", "النسبة %", "الحالة"]
    rows = []
    for e in entries:
        rows.append([e["acc_no"], e["name"], e["type"], e["budget"],
                      e["actual"], e["variance"], e["pct"], e["status"]])
    subs = [company]
    if subtitle_extra:
        subs.append(subtitle_extra)
    wb, ws, nr = build_report(
        "الموازنة التقديرية", "تقرير الموازنة — Budget vs Actual", subs, headers, rows,
        totals=["", "الإجمالي", "", round(summary["budget"], 2),
                round(summary["actual"], 2), round(summary["variance"], 2),
                round(summary["pct"], 1), ""],
        num_cols=(3, 4, 5, 6),
    )
    for row in range(2, nr + 1):
        status_cell = ws.cell(row=row, column=8)
        val = str(status_cell.value or "")
        if "تجاوز" in val:
            status_cell.font = Font(bold=True, color="FF0000")
        elif "قريب" in val:
            status_cell.font = Font(bold=True, color="FF8C00")
        elif "ضمن" in val:
            status_cell.font = Font(bold=True, color="008000")
        var_cell = ws.cell(row=row, column=6)
        if isinstance(var_cell.value, (int, float)) and var_cell.value < 0:
            var_cell.font = Font(bold=True, color="FF0000")
    return to_bytes(wb)


def _fin_style(ws, data_start, nrows, ncol):
    """تظليل صفوف العناوين والإجماليات داخل التقارير المالية"""
    for i in range(nrows):
        rr = data_start + i
        label = ws.cell(row=rr, column=2).value or ""
        label = str(label)
        is_sec = label.startswith(("أولاً", "ثانياً", "ثالثاً"))
        is_tot = ("إجمالي" in label) or label.startswith("صافي") or label.startswith("الرصيد الافتتاحي")
        if is_sec or is_tot:
            for c in range(1, ncol + 1):
                cell = ws.cell(row=rr, column=c)
                cell.font = Font(name="Arial", size=12, bold=True, color=INK)
                cell.fill = PatternFill("solid", fgColor="BFBFBF" if is_tot else "F2F2F2")


def export_income(data, company, subtitle_extra=""):
    """قائمة الدخل — إيرادات ومصروفات وصافي الدخل للفترة"""
    headers = ["رقم الحساب", "البيان", "المبلغ"]
    rows = [["", "أولاً: الإيرادات", ""]]
    for r in data["revenues"]:
        rows.append([r["acc_no"], r["name"], r["amount"]])
    rows.append(["", "إجمالي الإيرادات", data["revenues_total"]])
    rows.append(["", "ثانياً: المصروفات", ""])
    for r in data["expenses"]:
        rows.append([r["acc_no"], r["name"], round(r["amount"], 2)])
    rows.append(["", "إجمالي المصروفات", data["expenses_total"]])
    rows.append(["", "صافي الدخل / (الخسارة)", data["net"]])
    subs = [company]
    if subtitle_extra:
        subs.append(subtitle_extra)
    ncol = len(headers)
    wb, ws, nr = build_report("قائمة الدخل", "قائمة الدخل", subs, headers, rows,
                              num_cols=(2,), landscape=False)
    _fin_style(ws, len(subs) + 3, len(rows), ncol)
    for i in range(len(rows)):
        rr = len(subs) + 3 + i
        label = ws.cell(row=rr, column=2).value or ""
        if str(label).startswith("صافي"):
            val = ws.cell(row=rr, column=3).value
            if isinstance(val, (int, float)) and val < 0:
                ws.cell(row=rr, column=3).font = Font(bold=True, color="FF0000")
    return to_bytes(wb)


def export_balance(data, company, subtitle_extra=""):
    """المركز المالي — الموجودات مقابل الالتزامات وحقوق الملكية"""
    headers = ["رقم الحساب", "البيان", "المبلغ"]
    rows = [["", "أولاً: الموجودات (الأصول)", ""]]
    for r in data["assets"]:
        rows.append([r["acc_no"], r["name"], r["amount"]])
    rows.append(["", "إجمالي الموجودات", data["assets_total"]])
    rows.append(["", "ثانياً: الالتزامات وحقوق الملكية", ""])
    for r in data["liabilities_equity"]:
        rows.append([r["acc_no"], r["name"], r["amount"]])
    rows.append(["", "إجمالي الالتزامات وحقوق الملكية (بدون الأرباح)", data["liab_equity_total"]])
    rows.append(["", "الأرباح / (الخسائر) المتراكمة", data["net_cumulative"]])
    rows.append(["", "إجمالي الالتزامات وحقوق الملكية (بعد الأرباح المتراكمة)",
                 round(data["liab_equity_total"] + data["net_cumulative"], 2)])
    if not data.get("balanced"):
        diff_row = ["", "فرق الميزان", data.get("difference", 0)]
        rows.append(diff_row)
    subs = [company]
    if subtitle_extra:
        subs.append(subtitle_extra)
    ncol = len(headers)
    wb, ws, nr = build_report("المركز المالي", "المركز المالي", subs, headers, rows,
                              num_cols=(2,), landscape=False)
    _fin_style(ws, len(subs) + 3, len(rows), ncol)
    return to_bytes(wb)


def export_cashflow(data, company, subtitle_extra=""):
    """التدفقات النقدية (مبسّط) — حركة حسابات الصندوق والبنوك"""
    headers = ["رقم الحساب", "الحساب", "رصيد افتتاحي", "تدفقات داخلة",
               "تدفقات خارجة", "رصيد نهائي"]
    rows = [[r["acc_no"], r["name"], r["opening"], r["inflow"], r["outflow"], r["closing"]]
            for r in data["rows"]]
    t = data["totals"]
    subs = [company]
    if subtitle_extra:
        subs.append(subtitle_extra)
    ncol = len(headers)
    wb, ws, nr = build_report("التدفقات النقدية", "التدفقات النقدية (مبسّط)", subs, headers, rows,
                              totals=["", "الإجمالي"] + [round(t[k], 2) for k in
                                                          ["opening", "inflow", "outflow", "closing"]],
                              num_cols=(2, 3, 4, 5), landscape=False)
    return to_bytes(wb)


# ======================================================================
# قوالب فارغة للتحميل
# ======================================================================

def _style_template_rows(ws, ncol, nrows, num_cols=(), date_cols=()):
    """حدود سوداء وتنسيقات جاهزة على صفوف البيانات الفارغة عشان الملء يبقى مرتب"""
    for r in range(2, 2 + nrows):
        for c in range(1, ncol + 1):
            ws.cell(row=r, column=c).border = BORDER_ALL
        for c in num_cols:
            ws.cell(row=r, column=c).number_format = "#,##0.00"
        for c in date_cols:
            ws.cell(row=r, column=c).number_format = "dd/mm/yyyy"


def blank_template_accounts():
    """قالب دليل الحسابات — مطابق تمامًا لملف المستخدم الأصلي + حدود جاهزة للملء"""
    wb = Workbook()
    ws = wb.active
    ws.title = "دليل حسابات"
    ws.sheet_view.rightToLeft = True
    headers = ["اسم الحساب", "رقم الحساب", "النوع", "رصيد افتتاحي", "الحساب الأب", "طبيعة الحساب"]
    widths = [36, 16, 16, 16, 16, 16]
    for i, h in enumerate(headers, 1):
        c = ws.cell(row=1, column=i, value=h)
        c.font = F_HEADER
        c.fill = FILL_HEADER
        c.alignment = CENTER
        c.border = BORDER_ALL
        ws.column_dimensions[get_column_letter(i)].width = widths[i - 1]
    ws.row_dimensions[1].height = 24
    _style_template_rows(ws, len(headers), nrows=200)
    ws.freeze_panes = "A2"
    return to_bytes(wb)


def blank_template_journal():
    """قالب دفتر اليومية — مطابق تمامًا لملف المستخدم الأصلي + حدود جاهزة للملء"""
    wb = Workbook()
    ws = wb.active
    ws.title = "دفتر اليومية"
    ws.sheet_view.rightToLeft = True
    headers = ["رقم الحركة", "التاريخ", "مدين", "دائن", "إسم الحساب", "رقم الحساب", "البيان", "المنطقة"]
    widths = [13, 13, 14, 14, 32, 14, 42, 20]
    for i, h in enumerate(headers, 1):
        c = ws.cell(row=1, column=i, value=h)
        c.font = F_HEADER
        c.fill = FILL_HEADER
        c.alignment = CENTER
        c.border = BORDER_ALL
        ws.column_dimensions[get_column_letter(i)].width = widths[i - 1]
    ws.row_dimensions[1].height = 24
    # مدين=عمود3 ، دائن=عمود4 بأرقام ، التاريخ=عمود2 بتاريخ
    _style_template_rows(ws, len(headers), nrows=400, num_cols=(3, 4), date_cols=(2,))
    ws.freeze_panes = "A2"
    return to_bytes(wb)

# ======================================================================
# الأصول الثابتة
def export_assets(rows, totals, company, subtitle_extra="", methods=None):
    methods = methods or {}
    headers = ["الكود", "اسم الأصل", "الفئة", "الفرع", "تاريخ الشراء", "التكلفة", "الخردة", "النسبة %",
               "الطريقة", "مجمع الإهلاك", "صافي القيمة", "الحالة"]
    out = []
    for a in rows:
        status = "متصرَّف فيه" if a["status"] == "disposed" else "نشط"
        out.append([a["code"], a["name"], a["category_name"], a["region"], fmt_date(a["purchase_date"]),
                    a["cost"], a["salvage_value"], a["rate"], methods.get(a["method"], a["method"]),
                    a["accum"], a["nbv"], status])
    subs = [company]
    if subtitle_extra:
        subs.append(subtitle_extra)
    wb, ws, nr = build_report(
        "سجل الأصول", "سجل الأصول الثابتة", subs, headers, out,
        totals=["", "الإجمالي", "", "", "", round(totals["cost"], 2), "", "", "",
                round(totals["accum"], 2), round(totals["nbv"], 2), ""],
        num_cols=(5, 6, 7, 9, 10))
    return to_bytes(wb)


def export_asset_schedule(asset, rows, company):
    headers = ["الشهر", "قسط الإهلاك", "مجمع الإهلاك", "صافي القيمة", "النوع"]
    out = [[r["period"], r["amount"], r["accum"], r["nbv"], "فعلي" if r["actual"] else "متوقع"] for r in rows]
    subs = [company, f"{asset['code']} — {asset['name']} | الفرع: {asset['region']} | التكلفة: {asset['cost']:,.2f}"]
    wb, ws, nr = build_report(
        "جدول الإهلاك", "جدول إهلاك أصل ثابت", subs, headers, out,
        totals=["الإجمالي", round(sum(r["amount"] for r in rows), 2), "", "", ""],
        num_cols=(1, 2, 3), landscape=False)
    return to_bytes(wb)


# ======================================================================
# استيراد / قالب الأصول الثابتة
SYN_ASSETS = {
    "name": ["اسم الأصل", "اسم الاصل", "الأصل", "الاصل", "وصف الأصل", "البيان", "الاسم"],
    "code": ["كود الأصل", "كود الاصل", "رقم الأصل", "الكود"],
    "category": ["الفئة", "الفئه", "فئة الأصل", "فئة الاصل", "نوع الأصل", "نوع الاصل", "المجموعة"],
    "region": ["الفرع", "فرع", "المنطقة", "المنطقه", "منطقة"],
    "date": ["تاريخ الشراء", "تاريخ الاقتناء", "تاريخ الشراء/الاقتناء", "تاريخ"],
    "cost": ["التكلفة", "التكلفه", "تكلفة الأصل", "تكلفة الاصل", "تكلفة الشراء", "القيمة الأصلية", "قيمة الشراء"],
    "salvage": ["القيمة التخريدية", "القيمه التخريديه", "قيمة الخردة", "الخردة", "الخرده", "قيمة التخريد"],
    "rate": ["نسبة الإهلاك", "نسبة الاهلاك", "نسبه الاهلاك", "معدل الإهلاك", "معدل الاهلاك", "النسبة", "نسبة"],
    "method": ["طريقة الإهلاك", "طريقة الاهلاك", "طريقه الاهلاك", "الطريقة", "الطريقه"],
    "accum": ["مجمع الإهلاك السابق", "مجمع الاهلاك السابق", "مجمع الإهلاك", "مجمع الاهلاك", "مجمع اهلاك", "المجمع"],
    "dep_start": ["بداية الإهلاك", "بداية الاهلاك", "بدء الإهلاك", "بدء الاهلاك", "شهر بداية الإهلاك", "شهر بداية الاهلاك"],
    "serial": ["الرقم التسلسلي", "رقم تسلسلي", "سيريال", "الرقم المسلسل", "Serial"],
    "location": ["الموقع", "مكان الأصل", "مكان الاصل", "المكان"],
    "notes": ["ملاحظات", "ملاحظه", "ملاحظة"],
}

ASSET_TEMPLATE_HEADERS = [
    ("اسم الأصل", "name", 30), ("الكود", "code", 12), ("الفئة", "category", 22), ("الفرع", "region", 18),
    ("تاريخ الشراء", "date", 15), ("التكلفة", "cost", 15), ("القيمة التخريدية", "salvage", 15),
    ("نسبة الإهلاك %", "rate", 14), ("طريقة الإهلاك", "method", 16), ("مجمع الإهلاك السابق", "accum", 18),
    ("بداية الإهلاك", "dep_start", 15), ("الرقم التسلسلي", "serial", 18), ("الموقع", "location", 18),
    ("ملاحظات", "notes", 24),
]


def _month_text(v):
    """يحوّل خلية «بداية الإهلاك» إلى YYYY-MM أو "" — يقبل تاريخ كامل أو 2026-01 أو 01/2026."""
    if v is None or v == "":
        return ""
    d = parse_date(v)
    if d:
        return f"{d.year:04d}-{d.month:02d}"
    t = norm_text(v)
    m = re.match(r"^(\d{4})[-/](\d{1,2})$", t)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}"
    m = re.match(r"^(\d{1,2})[-/](\d{4})$", t)
    if m:
        return f"{int(m.group(2)):04d}-{int(m.group(1)):02d}"
    return "?" + t   # علامة خطأ يلتقطها المستورد


def read_assets_template(stream):
    """يقرأ شيت الأصول ويرجع (صفوف خام بأرقام الصفوف, أخطاء قراءة). التحقق من الفئة/الفرع يتم في الخادم."""
    wb = load_workbook(stream, data_only=True)
    ws = wb.worksheets[0]
    hdr_row, hmap, _ = find_header(ws, SYN_ASSETS)
    need = ("name", "cost", "date")
    if not hdr_row or any(k not in hmap for k in need):
        missing = [lbl for lbl, k, _ in ASSET_TEMPLATE_HEADERS if k in need and (not hdr_row or k not in hmap)]
        return [], ["لم يتم العثور على الأعمدة الأساسية (" + "، ".join(missing) + "). استخدم القالب من زر «القالب»."]
    rows, errors = [], []

    def cell(r, key):
        return ws.cell(row=r, column=hmap[key]) if key in hmap else None

    for r in range(hdr_row + 1, ws.max_row + 1):
        name = norm_text(cell(r, "name").value)
        cost_cell = cell(r, "cost")
        if not name and (cost_cell is None or cost_cell.value in (None, "")):
            continue
        rate = None
        rc = cell(r, "rate")
        if rc is not None and rc.value not in (None, ""):
            if isinstance(rc.value, (int, float)):
                rate = float(rc.value) * (100 if "%" in (rc.number_format or "") else 1)
            else:
                t = norm_text(rc.value)
                pct = t.endswith("%")
                rate = parse_number(t.rstrip("%").strip()) * (1 if pct else 1)
        g = lambda k: (norm_text(cell(r, k).value) if cell(r, k) is not None else "")
        pdate = parse_date(cell(r, "date").value) if cell(r, "date") is not None else None
        rows.append({
            "row": r, "name": name, "code": g("code"), "category": g("category"), "region": g("region"),
            "purchase_date": pdate.isoformat() if pdate else "",
            "purchase_date_raw": g("date") if not pdate else "",
            "cost": parse_number(cost_cell.value), "salvage": parse_number(cell(r, "salvage").value) if "salvage" in hmap else 0.0,
            "rate": rate, "method": g("method"),
            "accum": parse_number(cell(r, "accum").value) if "accum" in hmap else 0.0,
            "dep_start": _month_text(cell(r, "dep_start").value) if "dep_start" in hmap else "",
            "serial": g("serial"), "location": g("location"), "notes": g("notes"),
        })
    return rows, errors


def blank_template_assets(categories, regions):
    """قالب استيراد الأصول: صف عناوين + قوائم منسدلة للفئة والفرع والطريقة + ورقة تعليمات."""
    wb = Workbook()
    ws = wb.active
    ws.title = "الأصول"
    ws.sheet_view.rightToLeft = True
    for i, (h, _k, w) in enumerate(ASSET_TEMPLATE_HEADERS, 1):
        c = ws.cell(row=1, column=i, value=h)
        c.font, c.fill, c.alignment, c.border = F_HEADER, FILL_HEADER, CENTER, BORDER_ALL
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[1].height = 26
    nrows = 300
    _style_template_rows(ws, len(ASSET_TEMPLATE_HEADERS), nrows, num_cols=(6, 7, 10), date_cols=(5,))
    for r in range(2, 2 + nrows):
        ws.cell(row=r, column=11).number_format = "yyyy-mm"
    ws.freeze_panes = "A2"

    lists = wb.create_sheet("القوائم")
    lists.sheet_view.rightToLeft = True
    for col, (title, vals) in enumerate((("الفئات", categories), ("الفروع", regions),
                                         ("طرق الإهلاك", ["قسط ثابت", "قسط متناقص"])), 1):
        lists.cell(row=1, column=col, value=title).font = F_HEADER
        for i, v in enumerate(vals, 2):
            lists.cell(row=i, column=col, value=v)
        lists.column_dimensions[get_column_letter(col)].width = 26
    for col_idx, vals, letter in ((3, categories, "A"), (4, regions, "B"), (9, ["قسط ثابت", "قسط متناقص"], "C")):
        if vals:
            dv = DataValidation(type="list", formula1=f"=القوائم!${letter}$2:${letter}${len(vals) + 1}",
                                allow_blank=True, showErrorMessage=False)
            ws.add_data_validation(dv)
            dv.add(f"{get_column_letter(col_idx)}2:{get_column_letter(col_idx)}{1 + nrows}")

    info = wb.create_sheet("تعليمات")
    info.sheet_view.rightToLeft = True
    info.column_dimensions["A"].width = 110
    lines = [
        "تعليمات استيراد الأصول الثابتة",
        "الأعمدة المطلوبة: اسم الأصل، الفئة، الفرع، تاريخ الشراء، التكلفة. الباقي اختياري.",
        "الفئة والفرع لازم يطابقوا الموجود في النظام (القوائم المنسدلة جاهزة). فئة غير موجودة = الصف يتخطى مع رسالة.",
        "نسبة الإهلاك وطريقته: لو تركتهم فاضيين تؤخذ من الفئة. اكتب النسبة كرقم (10 = 10%) أو بتنسيق نسبة مئوية.",
        "الكود: لو فاضي يُولَّد تلقائيًا (FA-0001...). الكود المكرر يتخطى.",
        "الأصول القديمة: لو الأصل عليه مجمع إهلاك سابق (موجود أصلًا في الرصيد الافتتاحي) اكتبه في «مجمع الإهلاك السابق»،",
        "   وحدد «بداية الإهلاك» (شهر) أو اختر الشهر وقت الاستيراد، حتى لا يُعاد إهلاك الشهور القديمة.",
        "الاستيراد لا ينشئ قيود شراء — يفترض أن الأصل مسجل في الدفاتر. التطابق مع الأستاذ يظهر في صفحة الأصول.",
    ]
    for i, t in enumerate(lines, 1):
        c = info.cell(row=i, column=1, value=t)
        c.font = F_HEADER if i == 1 else Font(name="Arial", size=11)
        c.alignment = Alignment(horizontal="right", wrap_text=True)
    return to_bytes(wb)
