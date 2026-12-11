# -*- coding: utf-8 -*-
"""قاعدة البيانات SQLite — نظام الحسابات المتكامل"""
import os
import re
import shutil
import sqlite3
import secrets
import sys
import json
from datetime import date, datetime
from pathlib import Path
from werkzeug.security import generate_password_hash

# في النسخة المجمّعة (EXE) البيانات تُحفظ بجوار الملف التنفيذي وليس داخل مجلد مؤقت
# المتغير SMARTACCT_DB يتيح لسكربت الترقية معالجة قاعدة موجودة في مجلد آخر
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).parent
elif os.environ.get("SMARTACCT_DB"):
    BASE_DIR = Path(os.environ["SMARTACCT_DB"])
else:
    BASE_DIR = Path(__file__).parent
INSTANCE_DIR = BASE_DIR / "instance"
DB_PATH = INSTANCE_DIR / "accounting.db"
SECRET_PATH = INSTANCE_DIR / "secret.key"
BACKUP_DIR = INSTANCE_DIR / "backups"

# المناطق الافتراضية — تُنسخ لقاعدة البيانات أول تشغيل فقط
DEFAULT_REGIONS = [
    "المركز الرئيسي",
    "المنطقة المركزية",
    "المنطقة الشمالية",
    "المنطقة الشرقية",
    "المنطقة الجنوبية",
]

# يُحدّث ديناميكيًا عبر load_regions() بعد تهيئة القاعدة
REGIONS: list[str] = []

# الأنواع الخمسة فقط — كل حساب لازم يتبع واحد منها (لا يوجد نوع «أخرى» ولا حساب بلا نوع)
ACCOUNT_TYPES = ["أصول", "خصوم", "حقوق ملكية", "إيرادات", "مصروفات"]
# طبيعة الرصيد: الأصول والمصروفات مدينة — الخصوم وحقوق الملكية والإيرادات دائنة
DEBIT_TYPES = ("أصول", "مصروفات")
CREDIT_TYPES = ("خصوم", "حقوق ملكية", "إيرادات")
TYPE_BY_FIRST_DIGIT = {"1": "أصول", "2": "خصوم", "3": "حقوق ملكية", "4": "إيرادات", "5": "مصروفات"}

_TYPE_ALIASES = {
    "اصول": "أصول", "أصول": "أصول", "الأصول": "أصول", "الاصول": "أصول", "أصل": "أصول", "اصل": "أصول",
    "خصوم": "خصوم", "الخصوم": "خصوم", "التزامات": "خصوم", "الالتزامات": "خصوم",
    "حقوق ملكية": "حقوق ملكية", "حقوق الملكية": "حقوق ملكية", "حقوق ملكيه": "حقوق ملكية",
    "حقوق الملكيه": "حقوق ملكية",
    "ايرادات": "إيرادات", "إيرادات": "إيرادات", "الايرادات": "إيرادات", "الإيرادات": "إيرادات",
    "ايراد": "إيرادات", "إيراد": "إيرادات",
    "مصروفات": "مصروفات", "المصروفات": "مصروفات", "مصاريف": "مصروفات", "المصاريف": "مصروفات",
    "مصروف": "مصروفات",
}


def normalize_type(value):
    """يحوّل كتابة النوع (حتى لو بدون همزة أو بـ«ال») إلى أحد الأنواع الخمسة، أو '' لو غير معروف."""
    v = re.sub(r"\s+", " ", (value or "").strip())
    return _TYPE_ALIASES.get(v, "")


def infer_type_from_no(acc_no):
    """النوع المتوقع من أول رقم في رقم الحساب (1 أصول ... 5 مصروفات) أو '' لو غير معروف."""
    m = re.match(r"\s*(\d)", acc_no or "")
    return TYPE_BY_FIRST_DIGIT.get(m.group(1), "") if m else ""


def type_sign(acc_type):
    """+1 للحسابات المدينة بطبيعتها (أصول/مصروفات)، −1 للدائنة (خصوم/حقوق ملكية/إيرادات)."""
    return -1 if acc_type in CREDIT_TYPES else 1


def type_nature(acc_type):
    return "دائن" if acc_type in CREDIT_TYPES else "مدين"


def to_signed(acc_type, entered):
    """الرصيد الافتتاحي كما يكتبه المستخدم (موجب = على الجانب الطبيعي للنوع، سالب = عكسه)
    ← القيمة المخزّنة (مدين +، دائن −)."""
    return round(type_sign(acc_type) * (entered or 0), 2) + 0.0


def from_signed(acc_type, signed):
    """القيمة المخزّنة (مدين +، دائن −) ← الرصيد كما يُعرض/يُكتب للمستخدم."""
    return round(type_sign(acc_type) * (signed or 0), 2) + 0.0

STARTER_ACCOUNTS = [
    ("1101", "الصندوق", "أصول"),
    ("1102", "البنك الأهلي", "أصول"),
    ("1103", "بنك مصر", "أصول"),
    ("1201", "العملاء (المدينون)", "أصول"),
    ("1301", "المخزون", "أصول"),
    ("1401", "الأصول الثابتة", "أصول"),
    ("1402", "مجمع الإهلاك", "أصول"),
    ("2101", "الموردون (الدائنون)", "خصوم"),
    ("2102", "مصروفات مستحقة", "خصوم"),
    ("2201", "قروض طويلة الأجل", "خصوم"),
    ("3101", "رأس المال", "حقوق ملكية"),
    ("3102", "المسحوبات الشخصية", "حقوق ملكية"),
    ("3103", "الأرباح المحتجزة", "حقوق ملكية"),
    ("4101", "إيرادات المبيعات", "إيرادات"),
    ("4102", "إيرادات أخرى", "إيرادات"),
    ("5101", "رواتب وأجور", "مصروفات"),
    ("5102", "إيجارات", "مصروفات"),
    ("5103", "كهرباء ومياه", "مصروفات"),
    ("5104", "هاتف وإنترنت", "مصروفات"),
    ("5105", "صيانة", "مصروفات"),
    ("5106", "وقود ومواصلات", "مصروفات"),
    ("5107", "قرطاسية ومطبوعات", "مصروفات"),
    ("5108", "إعلانات ودعاية", "مصروفات"),
    ("5109", "ضيافة", "مصروفات"),
    ("5110", "مصروفات بنكية", "مصروفات"),
    ("5111", "إهلاك", "مصروفات"),
    ("5112", "ضرائب ورسوم", "مصروفات"),
    ("5113", "مصروفات متنوعة", "مصروفات"),
]


def connect():
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def query(sql, args=()):
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def query_one(sql, args=()):
    rows = query(sql, args)
    return rows[0] if rows else None


def execute(sql, args=()):
    with connect() as conn:
        cur = conn.execute(sql, args)
        conn.commit()
        return cur.lastrowid


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    full_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'accountant',
    security_question TEXT DEFAULT '',
    security_answer_hash TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    acc_no TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    type TEXT DEFAULT '',
    opening_balance REAL NOT NULL DEFAULT 0,
    budget REAL NOT NULL DEFAULT 0,
    parent_id INTEGER DEFAULT NULL,
    is_group INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS journal_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    movement_no TEXT UNIQUE NOT NULL,
    entry_date TEXT NOT NULL,
    description TEXT DEFAULT '',
    region TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','posted')),
    entry_type TEXT DEFAULT 'عادي',
    created_by INTEGER REFERENCES users(id),
    created_at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS journal_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER NOT NULL REFERENCES journal_entries(id) ON DELETE CASCADE,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    debit REAL NOT NULL DEFAULT 0,
    credit REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user TEXT,
    action TEXT,
    details TEXT,
    at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS regions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    is_active INTEGER DEFAULT 1,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS asset_categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    rate REAL NOT NULL DEFAULT 10,            -- نسبة الإهلاك السنوية %
    method TEXT NOT NULL DEFAULT 'straight' CHECK(method IN ('straight','declining')),
    asset_account_id INTEGER REFERENCES accounts(id),
    accum_account_id INTEGER REFERENCES accounts(id),
    expense_account_id INTEGER REFERENCES accounts(id),
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS fixed_assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    category_id INTEGER NOT NULL REFERENCES asset_categories(id),
    region TEXT NOT NULL,
    purchase_date TEXT NOT NULL,
    dep_start TEXT NOT NULL,                  -- أول شهر إهلاك YYYY-MM
    cost REAL NOT NULL,
    salvage_value REAL NOT NULL DEFAULT 0,
    opening_accum REAL NOT NULL DEFAULT 0,    -- مجمع إهلاك سابق (أصول مُرحَّلة من قبل النظام)
    rate REAL NOT NULL,
    method TEXT NOT NULL DEFAULT 'straight' CHECK(method IN ('straight','declining')),
    asset_account_id INTEGER NOT NULL REFERENCES accounts(id),
    accum_account_id INTEGER NOT NULL REFERENCES accounts(id),
    expense_account_id INTEGER NOT NULL REFERENCES accounts(id),
    serial_no TEXT DEFAULT '',
    location TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','disposed')),
    disposal_date TEXT,
    disposal_amount REAL,
    disposal_entry_id INTEGER REFERENCES journal_entries(id) ON DELETE SET NULL,
    purchase_entry_id INTEGER REFERENCES journal_entries(id) ON DELETE SET NULL,
    created_by INTEGER REFERENCES users(id),
    created_at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS asset_depreciation (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_id INTEGER NOT NULL REFERENCES fixed_assets(id) ON DELETE CASCADE,
    period TEXT NOT NULL,                     -- YYYY-MM
    amount REAL NOT NULL,
    entry_id INTEGER REFERENCES journal_entries(id) ON DELETE SET NULL,
    created_at TEXT DEFAULT (datetime('now','localtime')),
    UNIQUE(asset_id, period)
);
CREATE INDEX IF NOT EXISTS idx_assets_region ON fixed_assets(region);
CREATE INDEX IF NOT EXISTS idx_dep_period ON asset_depreciation(period);
CREATE INDEX IF NOT EXISTS idx_dep_entry ON asset_depreciation(entry_id);

-- توزيع الرصيد الافتتاحي للحساب على الفروع (المجموع = accounts.opening_balance، والباقي «غير موزّع»)
CREATE TABLE IF NOT EXISTS account_openings (
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    region TEXT NOT NULL,
    amount REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (account_id, region)
);


-- ===== وحدة العملاء والموردين والمشاريع =====
CREATE TABLE IF NOT EXISTS parties (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('client','supplier')),
    name TEXT NOT NULL,
    contact_person TEXT DEFAULT '',
    phone TEXT DEFAULT '',
    email TEXT DEFAULT '',
    address TEXT DEFAULT '',
    tax_no TEXT DEFAULT '',
    currency TEXT DEFAULT '',
    credit_limit REAL NOT NULL DEFAULT 0,
    notes TEXT DEFAULT '',
    account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('client','supplier')),
    party_id INTEGER NOT NULL REFERENCES parties(id),
    title TEXT NOT NULL,
    region TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'rfq',
    currency TEXT NOT NULL DEFAULT 'EGP',
    exchange_rate REAL NOT NULL DEFAULT 1,
    discount REAL NOT NULL DEFAULT 0,
    tax_rate REAL NOT NULL DEFAULT 0,
    start_date TEXT,
    due_date TEXT,
    for_client_id INTEGER REFERENCES parties(id),          -- مشروع مورد: العميل اللي بيخصه (فاضي = يخص الشركة مباشرة)
    source_project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,  -- مشروع المورد المتفرع من مشروع عميل
    customer_ref TEXT DEFAULT '',                           -- رقم أمر الشراء/المرجع عند الطرف الآخر
    notes TEXT DEFAULT '',
    quote_no TEXT DEFAULT '',
    quote_date TEXT,
    invoice_no TEXT DEFAULT '',
    invoice_date TEXT,
    invoice_entry_id INTEGER REFERENCES journal_entries(id) ON DELETE SET NULL,
    created_by INTEGER REFERENCES users(id),
    created_at TEXT DEFAULT (datetime('now','localtime')),
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS project_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    department TEXT DEFAULT '',
    description TEXT NOT NULL,
    specs TEXT DEFAULT '',
    unit TEXT DEFAULT '',
    qty REAL NOT NULL DEFAULT 1,
    unit_price REAL NOT NULL DEFAULT 0,
    outsourced INTEGER NOT NULL DEFAULT 0,                 -- صنف بيتصنّع عند مورد
    source_item_id INTEGER                                  -- صنف مشروع العميل الأصلي (لمشاريع الموردين المتفرعة)
);

CREATE TABLE IF NOT EXISTS project_updates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'note',
    text TEXT NOT NULL,
    user TEXT DEFAULT '',
    at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS project_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'other',
    filename TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    size INTEGER DEFAULT 0,
    uploaded_by TEXT DEFAULT '',
    at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS project_payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    pay_date TEXT NOT NULL,
    amount REAL NOT NULL,                                   -- بعملة المشروع
    cash_account_id INTEGER REFERENCES accounts(id),
    note TEXT DEFAULT '',
    entry_id INTEGER REFERENCES journal_entries(id) ON DELETE SET NULL,
    created_by TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_projects_party ON projects(party_id);
CREATE INDEX IF NOT EXISTS idx_projects_kind ON projects(kind, status);
CREATE INDEX IF NOT EXISTS idx_pitems_project ON project_items(project_id);
CREATE INDEX IF NOT EXISTS idx_pupdates_project ON project_updates(project_id);

CREATE INDEX IF NOT EXISTS idx_accounts_parent ON accounts(parent_id);
CREATE INDEX IF NOT EXISTS idx_lines_entry ON journal_lines(entry_id);
CREATE INDEX IF NOT EXISTS idx_lines_account ON journal_lines(account_id);
CREATE INDEX IF NOT EXISTS idx_entries_date ON journal_entries(entry_date);
CREATE INDEX IF NOT EXISTS idx_entries_status ON journal_entries(status);
"""


def load_secret():
    SECRET_PATH.parent.mkdir(parents=True, exist_ok=True)
    if SECRET_PATH.exists():
        return SECRET_PATH.read_bytes()
    key = secrets.token_hex(32).encode()
    SECRET_PATH.write_bytes(key)
    return key


def migrate():
    """ترقية قاعدة البيانات بأمان: ينشئ أي جداول/حقول جديدة عند كل تشغيل (لا يمس البيانات)."""
    INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
    conn = connect()
    try:
        def add_cols(table, cols):
            found = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for colname, coltype, default in cols:
                if colname not in found:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {colname} {coltype} DEFAULT {default}")
        has_journal = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='journal_entries'").fetchone()[0]
        if has_journal:
            add_cols("journal_entries", [("entry_type", "TEXT", "'عادي'")])
        has_accounts = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='accounts'").fetchone()[0]
        if has_accounts:
            add_cols("accounts", [("budget", "REAL", "0"), ("parent_id", "INTEGER", "NULL"), ("is_group", "INTEGER", "0")])
        has_users = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='users'").fetchone()[0]
        if has_users:
            add_cols("users", [("security_question", "TEXT", "''"), ("security_answer_hash", "TEXT", "''")])
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
    ensure_party_groups()
    ensure_asset_categories()
    ensure_project_accounts()
    ensure_account_types()
    remove_signatures_and_names()


def init_db():
    INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
    # الزراعة تتم مرة واحدة فقط عند إنشاء ملف القاعدة من الصفر.
    brand_new = not DB_PATH.exists()
    migrate()

    # أول تشغيل فقط: زراعة كاملة للافتراضيات (مستخدمين/دليل حسابات/إعدادات/مناطق).
    if brand_new:
        conn = connect()
        # المستخدمون الافتراضيون
        default_users = [
            ("admin", "admin123", "مدير النظام", "admin"),
            ("accountant", "accountant123", "محاسب", "accountant"),
            ("viewer", "viewer123", "مستخدم مشاهدة", "viewer"),
        ]
        for username, pwd, full_name, role in default_users:
            conn.execute(
                "INSERT OR IGNORE INTO users (username, password_hash, full_name, role) VALUES (?,?,?,?)",
                (username, generate_password_hash(pwd), full_name, role),
            )

        # دليل حسابات ابتدائي (رقم، اسم، نوع، ميزانية تقديرية)
        BUDGET_ACCOUNTS = [
            ("5101", "رواتب وأجور", "مصروفات", 480000),
            ("5102", "إيجارات", "مصروفات", 120000),
            ("5103", "كهرباء ومياه", "مصروفات", 36000),
            ("5104", "هاتف وإنترنت", "مصروفات", 18000),
            ("5105", "صيانة", "مصروفات", 24000),
            ("5106", "وقود ومواصلات", "مصروفات", 30000),
            ("5107", "قرطاسية ومطبوعات", "مصروفات", 12000),
            ("5108", "إعلانات ودعاية", "مصروفات", 15000),
            ("5109", "ضيافة", "مصروفات", 10000),
            ("5110", "صيانة سيرفر وشبكات", "مصروفات", 20000),
            ("5201", "تأمينات", "مصروفات", 25000),
            ("5202", "استشارات قانونية", "مصروفات", 8000),
            ("5301", "اشتراكات برامج", "مصروفات", 15000),
            ("5401", "مهمات سفر", "مصروفات", 20000),
        ]
        budget_map = {a[0]: a[3] for a in BUDGET_ACCOUNTS}
        for acc_no, name, acc_type in STARTER_ACCOUNTS:
            budget = budget_map.get(acc_no, 0)
            conn.execute(
                "INSERT OR IGNORE INTO accounts (acc_no, name, type, budget) VALUES (?,?,?,?)",
                (acc_no, name, acc_type, budget),
            )

        # الإعدادات الافتراضية
        year = datetime_now().year
        defaults = {
            "company_name": "نظام محاسبي متكامل",
            "period_from": f"{year}-01-01",
            "period_to": f"{year}-12-31",
        }
        for k, v in defaults.items():
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?,?)", (k, v))

        # المناطق الافتراضية
        for region_name in DEFAULT_REGIONS:
            conn.execute("INSERT OR IGNORE INTO regions (name) VALUES (?)", (region_name,))

        conn.commit()
        conn.close()
        ensure_party_groups()
        ensure_asset_categories()
    load_regions()


def remove_signatures_and_names():
    """تنظيف نهائي: لا توجد توقيعات ولا أسماء أشخاص مكتوبة افتراضيًا (آمن للتكرار)."""
    conn = connect()
    try:
        conn.execute("DELETE FROM settings WHERE key='signatures'")
        conn.execute("UPDATE users SET full_name='محاسب' WHERE full_name LIKE '%أحمد عبدالله%' OR full_name LIKE '%احمد عبدالله%'")
        conn.commit()
    finally:
        conn.close()


def ensure_account_types():
    """يضمن أن كل حساب نوعه أحد الأنواع الخمسة (آمن للتكرار). الحساب ذو النوع الناقص/القديم
    (فاضي أو «أخرى»...) يُصلَح بالترتيب: كتابة مكافئة للنوع ← نوع الحساب المجمّع الأب ← أول رقم في رقم الحساب.
    ما لا يمكن تحديده بيقين يُترك كما هو ويظهر تنبيه في دليل الحسابات ليحدده المستخدم (لا تخمين على الأرصدة)."""
    conn = connect()
    try:
        rows = {r["id"]: dict(r) for r in conn.execute("SELECT id, acc_no, name, type, parent_id FROM accounts")}
        fixed = []

        def resolved_type(r, seen=()):
            t = normalize_type(r["type"])
            if t:
                return t
            par = rows.get(r["parent_id"])
            if par and par["id"] not in seen:
                t = resolved_type(par, seen + (r["id"],))
                if t:
                    return t
            return infer_type_from_no(r["acc_no"])

        for r in rows.values():
            if r["type"] in ACCOUNT_TYPES:
                continue
            t = resolved_type(r)
            if t:
                conn.execute("UPDATE accounts SET type=? WHERE id=?", (t, r["id"]))
                fixed.append(f"{r['acc_no']} → {t}")
        if fixed:
            conn.execute("INSERT INTO audit_log (user, action, details) VALUES (?,?,?)",
                         ("system", "ضبط أنواع الحسابات", " | ".join(fixed)[:1500]))
        conn.commit()
    finally:
        conn.close()


def invalid_type_accounts():
    """الحسابات التي نوعها ليس أحد الأنواع الخمسة (تحتاج تحديد نوع)."""
    ph = ",".join("?" * len(ACCOUNT_TYPES))
    return query(f"SELECT id, acc_no, name, type FROM accounts WHERE type IS NULL OR type NOT IN ({ph}) ORDER BY acc_no",
                 tuple(ACCOUNT_TYPES))


# ------------------------------------------------------------------
# شجرة الحسابات: حسابات مجمّعة (Sub group) وحسابات فرعية تحتها
# ------------------------------------------------------------------
# الحساب المجمّع (is_group=1): لا يُرحَّل عليه ولا يحمل رصيدًا خاصًا،
# ورصيده دائمًا = مجموع الحسابات التي تحته.

PARTY_GROUPS = [
    # (رقم الحساب, كلمة في الاسم للتأكد, اسم الحساب الفرعي لو كان للحساب أرصدة قديمة)
    ("1201", "عملاء", "عميل عام (أرصدة سابقة)"),
    ("2101", "مورد", "مورد عام (أرصدة سابقة)"),
]


def ensure_party_groups():
    """يحوّل حساب العملاء وحساب الموردين إلى حسابات مجمّعة (آمن للتكرار).
    لو كان للحساب رصيد افتتاحي أو حركات، تُنقل لحساب فرعي جديد تحته فلا تضيع أي بيانات."""
    conn = connect()
    try:
        for acc_no, key, child_name in PARTY_GROUPS:
            a = conn.execute("SELECT * FROM accounts WHERE acc_no=?", (acc_no,)).fetchone()
            if not a or a["is_group"] or key not in (a["name"] or ""):
                continue
            has_lines = conn.execute(
                "SELECT 1 FROM journal_lines WHERE account_id=? LIMIT 1", (a["id"],)).fetchone()
            if has_lines or a["opening_balance"] or a["budget"]:
                child_no, n = acc_no + "01", 1
                while conn.execute("SELECT 1 FROM accounts WHERE acc_no=?", (child_no,)).fetchone():
                    n += 1
                    child_no = f"{acc_no}{n:02d}"
                cur = conn.execute(
                    "INSERT INTO accounts (acc_no, name, type, opening_balance, budget, parent_id, is_group) "
                    "VALUES (?,?,?,?,?,?,0)",
                    (child_no, child_name, a["type"], a["opening_balance"], a["budget"], a["id"]))
                conn.execute("UPDATE journal_lines SET account_id=? WHERE account_id=?",
                             (cur.lastrowid, a["id"]))
                conn.execute("UPDATE account_openings SET account_id=? WHERE account_id=?",
                             (cur.lastrowid, a["id"]))
            conn.execute("UPDATE accounts SET is_group=1, opening_balance=0, budget=0 WHERE id=?", (a["id"],))
            conn.execute("INSERT INTO audit_log (user, action, details) VALUES (?,?,?)",
                         ("system", "تحويل لحساب مجمّع", f"{acc_no} - {a['name']}"))
        conn.commit()
    finally:
        conn.close()



# ------------------------------------------------------------------
# وحدة المشاريع: حسابات ملحقة + إعدادات افتراضية
# ------------------------------------------------------------------

DEFAULT_DEPARTMENTS = ["التصميم", "الطباعة", "الإنتاج", "التعبئة والتغليف", "توريد خارجي"]


def ensure_project_accounts():
    """يضيف حسابين لو مش موجودين: ضريبة القيمة المضافة (مخرجات) وتكلفة مشتريات المشروعات،
    ويضبط إعدادات المشاريع الافتراضية. آمن للتكرار ولا يغيّر أي شيء موجود."""
    conn = connect()
    try:
        for acc_no, name, typ in (("2103", "ضريبة القيمة المضافة (مخرجات)", "خصوم"),
                                  ("5114", "تكلفة مشتريات المشروعات (توريد من موردين)", "مصروفات")):
            if not conn.execute("SELECT 1 FROM accounts WHERE acc_no=?", (acc_no,)).fetchone():
                conn.execute("INSERT INTO accounts (acc_no, name, type) VALUES (?,?,?)", (acc_no, name, typ))
        defaults = {
            "departments": json.dumps(DEFAULT_DEPARTMENTS, ensure_ascii=False),
            "base_currency": "EGP",
            "default_tax_rate": "0",
            "doc_company_address": "",
            "doc_company_phone": "",
            "doc_company_tax_no": "",
            "doc_footer": "شكرًا لتعاملكم معنا",
        }
        for k, v in defaults.items():
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?,?)", (k, v))
        conn.commit()
    finally:
        conn.close()


def convert_to_group(acc_id):
    """يحوّل حسابًا فرعيًا لمجمّع. لو عليه رصيد افتتاحي/ميزانية/قيود تُنقل لحساب فرعي جديد تحته
    (حتى لا تتحول الأرصدة لحساب لا يُرحَّل عليه). يرجع رقم الحساب الفرعي الجديد أو None."""
    conn = connect()
    try:
        a = conn.execute("SELECT * FROM accounts WHERE id=?", (acc_id,)).fetchone()
        child_no = None
        has_lines = conn.execute("SELECT 1 FROM journal_lines WHERE account_id=? LIMIT 1", (acc_id,)).fetchone()
        if has_lines or a["opening_balance"] or a["budget"]:
            child_no, n = a["acc_no"] + "01", 1
            while conn.execute("SELECT 1 FROM accounts WHERE acc_no=?", (child_no,)).fetchone():
                n += 1
                child_no = f"{a['acc_no']}{n:02d}"
            cur = conn.execute(
                "INSERT INTO accounts (acc_no, name, type, opening_balance, budget, parent_id, is_group) "
                "VALUES (?,?,?,?,?,?,0)",
                (child_no, f"{a['name']} (رصيد سابق)", a["type"], a["opening_balance"], a["budget"], acc_id))
            conn.execute("UPDATE journal_lines SET account_id=? WHERE account_id=?", (cur.lastrowid, acc_id))
            conn.execute("UPDATE account_openings SET account_id=? WHERE account_id=?", (cur.lastrowid, acc_id))
        conn.execute("UPDATE accounts SET is_group=1, opening_balance=0, budget=0 WHERE id=?", (acc_id,))
        conn.commit()
        return child_no
    finally:
        conn.close()


def _acc_sort_key(no):
    m = re.match(r"\s*[-+]?\d+", no or "")
    return (int(m.group()) if m else 0, no or "")


def account_hierarchy():
    """كل الحسابات بترتيب الشجرة (الأب يليه أبناؤه). يرجع (ordered, by_id) وكل حساب فيه:
    depth, children (ids), desc (كل الأحفاد ids)."""
    rows = query("SELECT * FROM accounts")
    by_id = {r["id"]: r for r in rows}
    roots = []
    for r in rows:
        r["children"], r["depth"] = [], 0
    for r in rows:
        p = r.get("parent_id")
        if p and p in by_id and p != r["id"]:
            by_id[p]["children"].append(r["id"])
        else:
            roots.append(r["id"])
    key = lambda i: _acc_sort_key(by_id[i]["acc_no"])
    ordered, seen = [], set()

    def walk(i, depth):
        if i in seen:
            return
        seen.add(i)
        by_id[i]["depth"] = depth
        ordered.append(by_id[i])
        for c in sorted(by_id[i]["children"], key=key):
            walk(c, depth + 1)

    for i in sorted(roots, key=key):
        walk(i, 0)
    for i in sorted(by_id, key=key):   # حماية من أي حلقة غير متوقعة
        walk(i, 0)
    for r in reversed(ordered):
        r["desc"] = []
        for c in r["children"]:
            r["desc"] += [c] + by_id[c].get("desc", [])
    return ordered, by_id


def rollup(ordered, by_id, own, width):
    """يجمّع قيم كل حساب في الحسابات المجمّعة فوقه. own: id -> قائمة أرقام بطول width."""
    tot = {r["id"]: list(own.get(r["id"], [0.0] * width)) for r in ordered}
    for r in reversed(ordered):
        for c in r["children"]:
            for k in range(width):
                tot[r["id"]][k] += tot[c][k]
    return tot


def next_child_no(parent_id):
    """رقم مقترح لحساب جديد تحت مجمّع: رقم الأب + تسلسل (120101, 120102 ...)."""
    parent = query_one("SELECT acc_no FROM accounts WHERE id=?", (parent_id,))
    if not parent:
        return ""
    base = parent["acc_no"]
    nums, width = [], 2
    for c in query("SELECT acc_no FROM accounts WHERE parent_id=?", (parent_id,)):
        rest = c["acc_no"][len(base):] if c["acc_no"].startswith(base) else ""
        if rest.isdigit():
            nums.append(int(rest))
            width = max(width, len(rest))
    n = (max(nums) if nums else 0) + 1
    while query_one("SELECT 1 FROM accounts WHERE acc_no=?", (f"{base}{n:0{width}d}",)):
        n += 1
    return f"{base}{n:0{width}d}"


# ------------------------------------------------------------------
# الأصول الثابتة: فئات افتراضية + إدراج قيد يومية ذري
# ------------------------------------------------------------------

# (الاسم, نسبة الإهلاك السنوية %, الطريقة) — نسب محاسبية استرشادية قابلة للتعديل من صفحة الأصول
DEFAULT_ASSET_CATEGORIES = [
    ("مباني ومنشآت", 5, "straight"),
    ("آلات ومعدات", 10, "straight"),
    ("سيارات ووسائل نقل", 20, "straight"),
    ("أثاث ومفروشات", 10, "straight"),
    ("أجهزة حاسب آلي وبرامج", 33.33, "straight"),
    ("عدد وأدوات", 20, "straight"),
]


def ensure_asset_categories():
    """يضيف فئات الأصول الافتراضية مرة واحدة فقط (لو الجدول فاضي) ويربط أي فئة بدون حسابات
    بحسابات الدليل الافتراضية (1401/1402/5111) لو موجودة. آمن للتكرار ولا يغيّر ما اختاره المستخدم."""
    conn = connect()
    try:
        if not conn.execute("SELECT COUNT(*) FROM asset_categories").fetchone()[0]:
            for name, rate, method in DEFAULT_ASSET_CATEGORIES:
                conn.execute("INSERT OR IGNORE INTO asset_categories (name, rate, method) VALUES (?,?,?)",
                             (name, rate, method))

        def acc(no):
            r = conn.execute("SELECT id FROM accounts WHERE acc_no=? AND is_group=0", (no,)).fetchone()
            return r["id"] if r else None
        for col, no in (("asset_account_id", "1401"), ("accum_account_id", "1402"), ("expense_account_id", "5111")):
            aid = acc(no)
            if aid:
                conn.execute(f"UPDATE asset_categories SET {col}=? WHERE {col} IS NULL", (aid,))
        conn.commit()
    finally:
        conn.close()


def next_movement_no_conn(conn):
    mx = 0
    for r in conn.execute("SELECT movement_no FROM journal_entries"):
        try:
            mx = max(mx, int(float(str(r[0]).replace(",", ""))))
        except (ValueError, TypeError):
            continue
    return str(mx + 1)


def insert_entry(conn, *, entry_date, region, description, lines, status="posted",
                 entry_type="عادي", created_by=None, movement_no=None):
    """يُدرج قيد يومية كامل (رأس + سطور) داخل اتصال/معاملة موجودة — دون commit (المستدعي يتولاه).
    lines: قائمة {account_id, debit, credit}. يرجع (entry_id, movement_no)."""
    mv = movement_no or next_movement_no_conn(conn)
    cur = conn.execute(
        "INSERT INTO journal_entries (movement_no, entry_date, description, region, status, entry_type, created_by) "
        "VALUES (?,?,?,?,?,?,?)",
        (mv, entry_date, description, region, status, entry_type, created_by))
    eid = cur.lastrowid
    for ln in lines:
        conn.execute("INSERT INTO journal_lines (entry_id, account_id, debit, credit) VALUES (?,?,?,?)",
                     (eid, ln["account_id"], round(ln.get("debit", 0) or 0, 2), round(ln.get("credit", 0) or 0, 2)))
    return eid, mv


# ------------------------------------------------------------------
# الأرصدة الافتتاحية لكل فرع
# ------------------------------------------------------------------

def opening_alloc():
    """{account_id: {region: amount}} للأرصدة الموزعة على الفروع."""
    out = {}
    for r in query("SELECT account_id, region, amount FROM account_openings WHERE amount<>0"):
        out.setdefault(r["account_id"], {})[r["region"]] = r["amount"]
    return out


def opening_map(region=None):
    """{account_id: الرصيد الافتتاحي}. بدون فرع = الإجمالي (accounts.opening_balance).
    مع فرع = ما وُزّع على هذا الفرع فقط (غير الموزّع لا يظهر في أي فرع)."""
    if not region:
        return {r["id"]: r["opening_balance"] or 0 for r in query("SELECT id, opening_balance FROM accounts")}
    return {r["account_id"]: r["amount"] or 0
            for r in query("SELECT account_id, amount FROM account_openings WHERE region=?", (region,))}


def opening_total(ids, region=None):
    m = opening_map(region)
    return sum(m.get(i, 0) for i in ids)


def set_account_openings(acc_id, openings, conn=None):
    """يستبدل توزيع الرصيد الافتتاحي لحساب ({region: amount})؛ dict فارغ/None يمسح التوزيع."""
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("DELETE FROM account_openings WHERE account_id=?", (acc_id,))
        for reg, amt in (openings or {}).items():
            if amt:
                conn.execute("INSERT INTO account_openings (account_id, region, amount) VALUES (?,?,?)",
                             (acc_id, reg, round(amt, 2)))
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def unallocated_summary():
    """الأرصدة الافتتاحية غير الموزعة على فروع: عدد الحسابات وصافي المبلغ."""
    rows = query(
        """SELECT a.id, a.acc_no, a.name, a.opening_balance - COALESCE(
                  (SELECT SUM(amount) FROM account_openings WHERE account_id=a.id),0) AS un
           FROM accounts a WHERE a.is_group=0 AND ABS(a.opening_balance)>0.004""")
    items = [r for r in rows if abs(r["un"]) > 0.004]
    return {"accounts": len(items), "net": round(sum(r["un"] for r in items), 2),
            "gross": round(sum(abs(r["un"]) for r in items), 2)}


def datetime_now():
    from datetime import datetime
    return datetime.now()


def get_setting(key, default=""):
    row = query_one("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else default


def set_setting(key, value):
    execute(
        "INSERT INTO settings (key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


# ------------------------------------------------------------------
# المناطق
# ------------------------------------------------------------------

def load_regions():
    """يحمّل المناطق النشطة من قاعدة البيانات ويحدّث المتغير العام REGIONS"""
    global REGIONS
    try:
        REGIONS = [r["name"] for r in query("SELECT name FROM regions WHERE is_active=1 ORDER BY id")]
    except Exception:
        REGIONS = list(DEFAULT_REGIONS)
    return REGIONS


def get_all_regions():
    """يرجع جميع المناطق مع عدد القيود المرتبطة بها (للإعدادات)"""
    rows = query("""
        SELECT r.id, r.name, r.is_active, r.created_at,
               (SELECT COUNT(*) FROM journal_entries WHERE region=r.name) AS usage_count
        FROM regions r ORDER BY r.id
    """)
    return rows


def add_region(name):
    name = (name or "").strip()
    if not name or len(name) > 120:
        return None, "اسم المنطقة مطلوب (حد أقصى 120 حرف)"
    try:
        rid = execute("INSERT INTO regions (name) VALUES (?)", (name,))
        load_regions()
        return rid, None
    except Exception:
        return None, f"المنطقة «{name}» موجودة بالفعل"


def rename_region(rid, new_name):
    new_name = (new_name or "").strip()
    if not new_name:
        return "اسم المنطقة مطلوب"
    existing = query_one("SELECT name FROM regions WHERE id=?", (rid,))
    if not existing:
        return "المنطقة غير موجودة"
    old_name = existing["name"]
    try:
        execute("UPDATE regions SET name=? WHERE id=?", (new_name, rid))
    except Exception:
        return f"المنطقة «{new_name}» موجودة بالفعل"
    if old_name != new_name:
        execute("UPDATE journal_entries SET region=? WHERE region=?", (new_name, old_name))
        execute("UPDATE fixed_assets SET region=? WHERE region=?", (new_name, old_name))
        execute("UPDATE account_openings SET region=? WHERE region=?", (new_name, old_name))
    load_regions()
    return None


def deactivate_region(rid):
    r = query_one("SELECT name FROM regions WHERE id=?", (rid,))
    if not r:
        return "المنطقة غير موجودة"
    execute("UPDATE regions SET is_active=0 WHERE id=?", (rid,))
    load_regions()
    return None


def activate_region(rid):
    r = query_one("SELECT name FROM regions WHERE id=?", (rid,))
    if not r:
        return "المنطقة غير موجودة"
    execute("UPDATE regions SET is_active=1 WHERE id=?", (rid,))
    load_regions()
    return None


def delete_region(rid):
    """حذف نهائي فقط لو لا قيود مرتبطة"""
    r = query_one(
        "SELECT name FROM regions WHERE id=?", (rid,))
    if not r:
        return "المنطقة غير موجودة"
    cnt = query_one(
        "SELECT COUNT(*) AS c FROM journal_entries WHERE region=?", (r["name"],))["c"]
    if cnt:
        return f"لا يمكن الحذف — في {cnt} قيد مرتبط بهذه المنطقة. عطّلها بدلاً من الحذف"
    if query_one("SELECT 1 x FROM fixed_assets WHERE region=? LIMIT 1", (r["name"],)):
        return "لا يمكن الحذف — هناك أصول ثابتة مسجّلة على هذه المنطقة. عطّلها بدلاً من الحذف"
    if query_one("SELECT 1 x FROM account_openings WHERE region=? AND amount<>0 LIMIT 1", (r["name"],)):
        return "لا يمكن الحذف — هناك أرصدة افتتاحية موزعة على هذه المنطقة. عطّلها بدلاً من الحذف"
    execute("DELETE FROM regions WHERE id=?", (rid,))
    load_regions()
    return None


def audit(user, action, details=""):
    execute("INSERT INTO audit_log (user, action, details) VALUES (?,?,?)", (user, action, details))


# ------------------------------------------------------------------
# النسخ الاحتياطي
# ------------------------------------------------------------------

_last_auto_check = None


def create_backup(prefix="manual"):
    """ينشئ نسخة احتياطية آمنة من قاعدة البيانات ويرجع اسم الملف"""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime_now().strftime("%Y-%m-%d_%H%M%S")
    dest = BACKUP_DIR / f"{prefix}-{ts}.db"
    conn = connect()
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    shutil.copy2(DB_PATH, dest)
    return dest.name


def auto_monthly_backup():
    """نسخة احتياطية أوتوماتيك أول ما يبدأ شهر جديد — تُفحص مرة واحدة يوميًا"""
    global _last_auto_check
    today = date.today()
    if _last_auto_check == today:
        return
    _last_auto_check = today
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    marker = today.strftime("%Y-%m")
    has_this_month = any(p.name.startswith(f"auto-{marker}") for p in BACKUP_DIR.glob("auto-*.db"))
    if not has_this_month:
        create_backup(prefix=f"auto-{today.isoformat()}")
    # الاحتفاظ بأحدث 24 نسخة فقط (حسب وقت الإنشاء وليس ترتيب الأسماء)
    all_backups = sorted(BACKUP_DIR.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in all_backups[24:]:
        try:
            old.unlink()
        except OSError:
            pass


SAFE_BACKUP_NAME = re.compile(r"^(auto|manual)-[A-Za-z0-9_\-.]+\.db$")


def restore_backup(name):
    """يستعيد نسخة احتياطية مقيدة بالاسم الآمن — يسوي نسخة أمان أولاً ثم يحل محل القاعدة"""
    if not SAFE_BACKUP_NAME.match(name):
        raise ValueError("اسم النسخة غير صالح")
    src = BACKUP_DIR / name
    if not src.exists():
        raise FileNotFoundError("النسخة غير موجودة")
    try:
        safe_name = create_backup(prefix="pre-restore")
    except Exception:
        safe_name = None
    conn = connect()
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    shutil.copy2(src, DB_PATH)
    return safe_name


def list_backups():
    if not BACKUP_DIR.exists():
        return []
    out = []
    for p in sorted(BACKUP_DIR.glob("*.db"), reverse=True):
        if SAFE_BACKUP_NAME.match(p.name):
            out.append({
                "name": p.name,
                "size": p.stat().st_size,
                "modified": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
            })
    return out


if __name__ == "__main__":
    init_db()
    print("تم إنشاء قاعدة البيانات بنجاح")
