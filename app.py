# RMS Solution - Retail Management System (Flask + SQLite)
# POS + Inventory + Accounts + Owner mobile dashboard + Users/Roles
import io
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import sys

import sqlite3
from datetime import datetime, timedelta
from functools import wraps

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template,
                   request, send_file, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

# frozen exe me templates/static/poora pakka path beta
if getattr(sys, "frozen", False):
    BASE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    DB_BASE = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    # Serverless hosts (Vercel etc.) mount the project read-only; keep demo
    # SQLite in a writable temp dir while templates/static stay in BASE_DIR.
    _rw_test = os.path.join(BASE_DIR, ".kh_rw_probe")
    try:
        with open(_rw_test, "w") as _f:
            _f.write("ok")
        os.remove(_rw_test)
        DB_BASE = BASE_DIR
    except OSError:
        DB_BASE = os.environ.get("KH_DB_BASE") or os.path.join(tempfile.gettempdir(), "kh_demo")

if DB_BASE != BASE_DIR:
    os.makedirs(DB_BASE, exist_ok=True)
    _seed_db = os.path.join(BASE_DIR, "demo.db")
    _live_db = os.path.join(DB_BASE, "demo.db")
    if os.path.isfile(_seed_db) and not os.path.isfile(_live_db):
        import shutil
        shutil.copyfile(_seed_db, _live_db)

DB_FILE = os.path.join(DB_BASE, "rms.db")
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
COMPANY_DIR = os.path.join(DB_BASE, "company")   # restaurant branding (logo)
# uploaded dish pictures hamesha exe ke paas (DB wale folder me) save hoti hain
DISH_DIR = os.path.join(DB_BASE, "static", "dish")

app = Flask(__name__,
            template_folder=os.path.join(BASE_DIR, "templates"),
            static_folder=os.path.join(BASE_DIR, "static"))
app.secret_key = os.environ.get("SECRET_KEY", "nexora-demo-secret-2026")


@app.context_processor
def inject_perms():
    return dict(PERMISSIONS=PERMISSIONS, ACTIONS=ACTIONS,
                pages=user_pages, acts=user_acts)


@app.context_processor
def inject_brand():
    return dict(ui_theme=setting("ui_theme", "navy"),
                company_name=setting("company_name", ""),
                company_address=setting("company_address", ""),
                company_phone=setting("company_phone", ""),
                has_logo=os.path.isfile(os.path.join(COMPANY_DIR, "logo.png")))

# ---------------- roles & rights ----------------
# page-level perms (role defaults) - per-user override possible from the users form
PERMISSIONS = {
    "admin":   ("dashboard", "pos", "inventory", "accounts", "reports", "users",
                "purchases", "customers", "payroll"),
    "manager": ("dashboard", "pos", "inventory", "accounts", "reports",
                "purchases", "customers", "payroll"),
    "cashier": ("pos", "recall"),
}

# button-level action rights - har button ka right (users form me checkbox)
ACTIONS = {
    "hold_kot":       "KOT / Hold",
    "reopen_order":   "Order Edit / Re-open",
    "delete_kot":     "Pending order DELETE",
    "settle_cash":    "Settle CASH",
    "settle_card":    "Settle CARD / ONLINE",
    "settle_foc":     "Settle FOC",
    "discount":       "Discount dena",
    "change_tw":      "Table / Waiter / Customer change",
    "duplicate_bill": "Duplicate bill",
    "refund":         "Order REFUND",
    "del_order":      "Order DELETE (permanent)",
}

# action ke role defaults (perm empty ho to ye)
def _all_act():
    return tuple(ACTIONS.keys())

DEFAULT_ACTS = {
    "admin":   _all_act(),
    "manager": _all_act(),
    "cashier": ("hold_kot", "reopen_order", "settle_cash", "settle_card",
                "settle_foc", "discount", "change_tw", "duplicate_bill"),
}


def _uextras():
    return ("users", "settings") if session.get("role") == "admin" else ()


def user_pages():
    """User page rights: per-user set first, otherwise role default."""
    p = session.get("perms_pages")
    if p:
        return set(json.loads(p))
    return set(PERMISSIONS.get(session.get("role", "cashier"), ())) | set(_uextras())


def user_acts():
    """User button rights: per-user JSON, otherwise role default."""
    p = session.get("perms_acts")
    if p:
        return set(json.loads(p))
    return set(DEFAULT_ACTS.get(session.get("role", "cashier"), ()))


def login_required(perm=None):
    def deco(fn):
        @wraps(fn)
        def wrapped(*a, **kw):
            if "uid" not in session:
                return redirect(url_for("login"))
            if perm and perm not in user_pages():
                flash("You are not allowed to open this page." if perm != "pos"
                      else "", "danger")
                return redirect(url_for("dashboard"))
            return fn(*a, **kw)
        return wrapped
    return deco


@app.route("/dish/<path:filename>")
def dish_img(filename):
    """Dish image: uploaded next to the exe first, then built-in static."""
    bases = (DB_BASE, BASE_DIR) if getattr(sys, "frozen", False) else (BASE_DIR,)
    for b in bases:
        p = os.path.join(b, "static", "dish", filename)
        if os.path.isfile(p):
            return send_file(p)
    abort(404)


# ---------------- database ----------------
DEMO_LIMIT_MIN = 5           # default free demo minutes
FAST_MIN = 1                 # /demo?fast=1 -> owner testing ke liye 1 minute

def demo_db_file():
    return os.path.join(DB_BASE, "demo.db")


def demo_limit_min():
    """Session me save hua demo arsa (minutes)."""
    return int(session.get("demo_min", DEMO_LIMIT_MIN))


def demo_left_sec():
    st = session.get("demo_start")
    if st is None:
        return demo_limit_min() * 60
    return max(0, int(round(demo_limit_min() * 60 - (datetime.now().timestamp() - float(st)))))


def create_demo_db():
    """Fresh demo database - schema + sample menu only (never real rms.db data)."""
    p = demo_db_file()
    if os.path.isfile(p):
        os.remove(p)
    init_db(p)


def ensure_demo_shift():
    d = sqlite3.connect(demo_db_file())
    d.row_factory = sqlite3.Row
    r = d.execute("SELECT id FROM shifts WHERE status='open' LIMIT 1").fetchone()
    if not r:
        d.execute("INSERT INTO shifts(openid,opents,opening_cash,user_id,status) "
                  "VALUES(1,?,0,1,'open')", (now_str(),))
        d.commit()
    d.close()


def db():
    if "db" not in g:
        # in a demo session the real rms.db is NEVER touched - separate demo.db
        g.db = sqlite3.connect(demo_db_file())
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


@app.teardown_appcontext
def close_db(e=None):
    d = g.pop("db", None)
    if d:
        d.close()


# Karachi Haleem complete flyer menu with proper categories (barcode, name, category, unit, buy_price, sell_price)
DEMO_MENU = [
    ('DH020', 'DEAL: Family Deal', 'Deal', 'deal', 0.0, 1200.0),
    ('KH022', 'French / Masala Fries', 'Starters', 'serv', 160.0, 250.0),
    ('KH023', 'Russian Salad', 'Starters', 'serv', 230.0, 350.0),
    ('KH024', 'Chicken Fries', 'Starters', 'serv', 160.0, 250.0),
    ('KH025', 'Crispy Chkn Wings', 'Starters', 'serv', 260.0, 400.0),
    ('KH026', 'Chicken Nuggets', 'Starters', 'serv', 230.0, 350.0),
    ('KH027', 'Peri Peri Bites', 'Starters', 'serv', 260.0, 400.0),
    ('KH028', 'Chicken Cheese Balls', 'Starters', 'serv', 230.0, 350.0),
    ('KH029', 'Fish & Chips', 'Starters', 'serv', 325.0, 500.0),
    ('KH030', 'Chicken Haleem (Single 250gm)', 'Haleem', 'serv', 115.0, 180.0),
    ('KH031', 'Chicken Haleem (Double 500gm)', 'Haleem', 'serv', 235.0, 360.0),
    ('KH032', 'Chicken Haleem (Full 1kg)', 'Haleem', 'serv', 470.0, 720.0),
    ('KH033', 'Chicken Haleem (Family 2.5kg)', 'Haleem', 'serv', 1170.0, 1800.0),
    ('KH034', 'Beef Haleem (Single 250gm)', 'Haleem', 'serv', 115.0, 180.0),
    ('KH035', 'Beef Haleem (Double 500gm)', 'Haleem', 'serv', 235.0, 360.0),
    ('KH036', 'Beef Haleem (Full 1kg)', 'Haleem', 'serv', 470.0, 720.0),
    ('KH037', 'Beef Haleem (Family 2.5kg)', 'Haleem', 'serv', 1170.0, 1800.0),
    ('KH038', 'Chicken Biryani (Single)', 'Rice Items', 'serv', 180.0, 280.0),
    ('KH039', 'Chicken Biryani (Double)', 'Rice Items', 'serv', 310.0, 480.0),
    ('KH040', 'Chicken Biryani (Family 10 Serv)', 'Rice Items', 'serv', 935.0, 1440.0),
    ('KH041', 'Beef Biryani (Single)', 'Rice Items', 'serv', 235.0, 360.0),
    ('KH042', 'Beef Biryani (Double)', 'Rice Items', 'serv', 365.0, 560.0),
    ('KH043', 'Beef Biryani (Family 10 Serv)', 'Rice Items', 'serv', 935.0, 1440.0),
    ('KH044', 'Saadi Biryani (Single)', 'Rice Items', 'serv', 145.0, 220.0),
    ('KH045', 'Chicken Pulao (Single)', 'Rice Items', 'serv', 180.0, 280.0),
    ('KH046', 'Chicken Pulao (Double)', 'Rice Items', 'serv', 310.0, 480.0),
    ('KH047', 'Chicken Pulao (Family)', 'Rice Items', 'serv', 730.0, 1120.0),
    ('KH048', 'Daal Chawal', 'Rice Items', 'serv', 160.0, 250.0),
    ('KH049', 'Plain Rice', 'Rice Items', 'serv', 115.0, 180.0),
    ('KH050', 'Chicken Karahi (Half)', 'Live Karahi', 'serv', 650.0, 1000.0),
    ('KH051', 'Chicken Karahi (Full)', 'Live Karahi', 'serv', 1300.0, 2000.0),
    ('KH052', 'Mutton Karahi (Half)', 'Live Karahi', 'serv', 1105.0, 1700.0),
    ('KH053', 'Mutton Karahi (Full)', 'Live Karahi', 'serv', 2210.0, 3400.0),
    ('KH054', 'Makni Handi (Chkn Half)', 'Live Karahi', 'serv', 780.0, 1200.0),
    ('KH055', 'Makni Handi (Chkn Full)', 'Live Karahi', 'serv', 1560.0, 2400.0),
    ('KH056', 'Makni Handi Red White (Half)', 'Live Karahi', 'serv', 1235.0, 1900.0),
    ('KH057', 'Makni Handi Red White (Full)', 'Live Karahi', 'serv', 2470.0, 3800.0),
    ('KH058', 'Chicken Chargha (Sgl Leg)', 'Chargha', 'serv', 290.0, 450.0),
    ('KH059', 'Chicken Chargha (Sgl Chest)', 'Chargha', 'serv', 360.0, 550.0),
    ('KH060', 'Chicken Chargha (Double)', 'Chargha', 'serv', 650.0, 1000.0),
    ('KH061', 'Chicken Chargha (Full)', 'Chargha', 'serv', 1300.0, 2000.0),
    ('KH062', 'Chargha Rice (Extra)', 'Chargha', 'serv', 130.0, 200.0),
    ('KH063', 'Chargha Chatni (Extra)', 'Chargha', 'serv', 40.0, 60.0),
    ('KH064', 'Beef Nihari (Single)', 'Gravy Items', 'serv', 245.0, 380.0),
    ('KH065', 'Beef Nihari (Double)', 'Gravy Items', 'serv', 495.0, 760.0),
    ('KH066', 'Beef Nihari (Full)', 'Gravy Items', 'serv', 975.0, 1500.0),
    ('KH067', 'Chicken Qorma (Single)', 'Gravy Items', 'serv', 245.0, 380.0),
    ('KH068', 'Chicken Qorma (Double)', 'Gravy Items', 'serv', 495.0, 760.0),
    ('KH069', 'Chicken Qorma (Full)', 'Gravy Items', 'serv', 975.0, 1500.0),
    ('KH070', 'Chicken Karahi Platter (Sgl)', 'Gravy Items', 'serv', 245.0, 380.0),
    ('KH071', 'Chicken Karahi Platter (Dbl)', 'Gravy Items', 'serv', 495.0, 760.0),
    ('KH072', 'Chicken Karahi Platter (Full)', 'Gravy Items', 'serv', 975.0, 1500.0),
    ('KH073', 'Chicken Bonless Handi (Sgl)', 'Gravy Items', 'serv', 375.0, 580.0),
    ('KH074', 'Chicken Bonless Handi (Dbl)', 'Gravy Items', 'serv', 755.0, 1160.0),
    ('KH075', 'Chicken Bonless Handi (Full)', 'Gravy Items', 'serv', 1300.0, 2000.0),
    ('KH076', 'Moong Ki Daal', 'Gravy Items', 'serv', 115.0, 180.0),
    ('KH077', 'Daal Mash', 'Gravy Items', 'serv', 115.0, 180.0),
    ('KH078', 'Fried Chicken (Qtr Leg)', 'Fastfood', 'serv', 290.0, 450.0),
    ('KH079', 'Fried Chicken (Qtr Chest)', 'Fastfood', 'serv', 325.0, 500.0),
    ('KH080', 'Fried Chicken (Half)', 'Fastfood', 'serv', 620.0, 950.0),
    ('KH081', 'Fried Chicken (Full)', 'Fastfood', 'serv', 1235.0, 1900.0),
    ('KH082', 'Chicken Broast (Qtr Leg)', 'Fastfood', 'serv', 290.0, 450.0),
    ('KH083', 'Chicken Broast (Qtr Chest)', 'Fastfood', 'serv', 325.0, 500.0),
    ('KH084', 'Chicken Broast (Half)', 'Fastfood', 'serv', 585.0, 900.0),
    ('KH085', 'Chicken Broast (Full)', 'Fastfood', 'serv', 1170.0, 1800.0),
    ('KH086', 'Chicken Masala Broast (Qtr Leg)', 'Fastfood', 'serv', 290.0, 450.0),
    ('KH087', 'Chicken Masala Broast (Qtr Chest)', 'Fastfood', 'serv', 325.0, 500.0),
    ('KH088', 'Chicken Masala Broast (Half)', 'Fastfood', 'serv', 585.0, 900.0),
    ('KH089', 'Chicken Masala Broast (Full)', 'Fastfood', 'serv', 1170.0, 1800.0),
    ('KH090', 'Chicken Burger', 'Burgers', 'serv', 260.0, 400.0),
    ('KH091', 'Beef Burger', 'Burgers', 'serv', 260.0, 400.0),
    ('KH092', 'Crispy Zinger Burger', 'Burgers', 'serv', 290.0, 450.0),
    ('KH093', 'Chicken Sandwich', 'Sandwiches', 'serv', 245.0, 380.0),
    ('KH094', 'Club Sandwich', 'Sandwiches', 'serv', 310.0, 480.0),
    ('KH095', 'Crispy Chkn Sandwich', 'Sandwiches', 'serv', 290.0, 450.0),
    ('KH096', 'Dinner Roll', 'Extras', 'serv', 40.0, 60.0),
    ('KH097', 'Extra Broast Sauce', 'Extras', 'serv', 40.0, 60.0),
    ('KH098', 'Extra Cheese', 'Extras', 'serv', 40.0, 60.0),
    ('KH099', 'Coleslaw', 'Extras', 'serv', 40.0, 60.0),
    ('KH100', 'Beef Shami Kabab', 'Others', 'serv', 65.0, 100.0),
    ('KH101', 'Raitha', 'Others', 'serv', 60.0, 90.0),
    ('KH102', 'Achar', 'Others', 'serv', 30.0, 50.0),
    ('KH103', 'Salad', 'Others', 'serv', 60.0, 90.0),
    ('KH104', 'Garmaishi Chapati', 'Tandoor', 'serv', 15.0, 25.0),
    ('KH105', 'Naan', 'Tandoor', 'serv', 20.0, 30.0),
    ('KH106', 'Kulcha', 'Tandoor', 'serv', 25.0, 40.0),
    ('KH107', 'Milky Naan', 'Tandoor', 'serv', 25.0, 40.0),
    ('KH108', 'Roghni Kulcha', 'Tandoor', 'serv', 40.0, 60.0),
    ('KH109', 'Garlic Naan', 'Tandoor', 'serv', 40.0, 60.0),
    ('KH110', 'Sheer Maal', 'Tandoor', 'serv', 60.0, 90.0),
    ('KH111', 'Taftan', 'Tandoor', 'serv', 60.0, 90.0),
    ('KH112', 'Kheer', 'Desserts', 'serv', 65.0, 100.0),
    ('KH113', 'Lab-e-Shireen', 'Desserts', 'serv', 155.0, 240.0),
    ('KH114', 'Ice Cream (1 Scoop)', 'Desserts', 'serv', 105.0, 160.0),
    ('KH115', 'Zarda (Single)', 'Desserts', 'serv', 90.0, 140.0),
    ('KH116', 'Zarda (Full)', 'Desserts', 'serv', 365.0, 560.0),
]

def init_db(path=None):
    c = sqlite3.connect(path or DB_FILE)
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password TEXT NOT NULL,
        name TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'cashier',
        active INTEGER DEFAULT 1,
        pin TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS products(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        barcode TEXT UNIQUE,
        name TEXT NOT NULL,
        category TEXT DEFAULT '',
        unit TEXT DEFAULT 'pcs',
        buy_price REAL DEFAULT 0,
        sell_price REAL DEFAULT 0,
        stock REAL DEFAULT 0,
        low_stock REAL DEFAULT 5,
        active INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS sales(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        user_id INTEGER,
        total REAL DEFAULT 0,
        discount REAL DEFAULT 0,
        paid REAL DEFAULT 0,
        profit REAL DEFAULT 0,
        method TEXT DEFAULT 'cash',
        refunded INTEGER DEFAULT 0,
        order_type TEXT DEFAULT 'takeaway',
        table_no INTEGER,
        waiter TEXT,
        customer TEXT);
    CREATE TABLE IF NOT EXISTS rest_tables(
        tno INTEGER PRIMARY KEY, zone TEXT DEFAULT 'Front', occupied INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS waiters(
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, active INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS pending_orders(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL, user_id INTEGER,
        order_type TEXT DEFAULT 'dinein',
        table_no INTEGER, waiter TEXT, customer TEXT,
        items TEXT, status TEXT DEFAULT 'kot', sale_id INTEGER);    CREATE TABLE IF NOT EXISTS deals(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL, price REAL DEFAULT 0, pid INTEGER);
    CREATE TABLE IF NOT EXISTS suppliers(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL, phone TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS purchases(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL, supplier_id INTEGER,
        product_id INTEGER, qty REAL DEFAULT 0, unit_cost REAL DEFAULT 0,
        amount REAL DEFAULT 0, user_id INTEGER, note TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS customers(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL, phone TEXT DEFAULT '',
        address TEXT DEFAULT '', note TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS movements(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT, product_id INTEGER, delta REAL,
        reason TEXT DEFAULT '', user_id INTEGER);
    CREATE TABLE IF NOT EXISTS sale_items(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sale_id INTEGER REFERENCES sales(id),
        product_id INTEGER,
        name TEXT,
        qty REAL,
        price REAL,
        buy_price REAL);
    CREATE TABLE IF NOT EXISTS expenses(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT,
        title TEXT,
        amount REAL,
        user_id INTEGER,
        cat TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS shifts(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER, openid INTEGER, closeid INTEGER,
        opents TEXT, clts TEXT, opening_cash REAL DEFAULT 0, closing_cash REAL,
        status TEXT DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS settings(
        key TEXT PRIMARY KEY, val TEXT);
    CREATE TABLE IF NOT EXISTS disc_rules(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL, kind TEXT DEFAULT 'bank',
        pct REAL DEFAULT 0, target TEXT DEFAULT '',
        active INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS riders(
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, active INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS deleted_log(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT, kind TEXT DEFAULT '', ref_id INTEGER,
        detail TEXT DEFAULT '', user_id INTEGER);
    CREATE TABLE IF NOT EXISTS inv_branch(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL, note TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS inv_dept(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, branch_id INTEGER, note TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS inv_cat(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL);
    CREATE TABLE IF NOT EXISTS inv_subcat(id INTEGER PRIMARY KEY AUTOINCREMENT, cat_id INTEGER, name TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS inv_items(id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT DEFAULT '', name TEXT NOT NULL, cat_id INTEGER DEFAULT 0, subcat_id INTEGER DEFAULT 0, branch_id INTEGER DEFAULT 0, dept_id INTEGER DEFAULT 0, pu TEXT DEFAULT 'kg', pf REAL DEFAULT 1, iu TEXT DEFAULT 'kg', ifac REAL DEFAULT 1, ru TEXT DEFAULT 'kg', rfac REAL DEFAULT 1, opqty REAL DEFAULT 0, opcost REAL DEFAULT 0, minqty REAL DEFAULT 0, active INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS inv_trx(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT NOT NULL, ref TEXT DEFAULT '', item_id INTEGER NOT NULL, inqty REAL DEFAULT 0, inval REAL DEFAULT 0, outqty REAL DEFAULT 0, outval REAL DEFAULT 0, branch_id INTEGER DEFAULT 0, dept_id INTEGER DEFAULT 0, note TEXT DEFAULT '', user_id INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS inv_grn(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, grn TEXT, supplier_id INTEGER, inv_no TEXT DEFAULT '', branch_id INTEGER DEFAULT 0, dept_id INTEGER DEFAULT 0, total REAL DEFAULT 0, note TEXT DEFAULT '', user_id INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS inv_grn_ln(id INTEGER PRIMARY KEY AUTOINCREMENT, grn_id INTEGER, item_id INTEGER, pqty REAL DEFAULT 0, pu TEXT DEFAULT '', pf REAL DEFAULT 1, bqty REAL DEFAULT 0, cost REAL DEFAULT 0, amount REAL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS inv_issue(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, ref TEXT, dept_id INTEGER DEFAULT 0, towho TEXT DEFAULT '', note TEXT DEFAULT '', total REAL DEFAULT 0, user_id INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS inv_issue_ln(id INTEGER PRIMARY KEY AUTOINCREMENT, iss_id INTEGER, item_id INTEGER, iqty REAL DEFAULT 0, iu TEXT DEFAULT '', bqty REAL DEFAULT 0, avg REAL DEFAULT 0, val REAL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS inv_adjust(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, ref TEXT, note TEXT DEFAULT '', total REAL DEFAULT 0, user_id INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS inv_adjust_ln(id INTEGER PRIMARY KEY AUTOINCREMENT, adj_id INTEGER, item_id INTEGER, sysq REAL DEFAULT 0, physq REAL DEFAULT 0, delta REAL DEFAULT 0, avg REAL DEFAULT 0, val REAL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS inv_wastage(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, ref TEXT, rtype TEXT DEFAULT 'damage', note TEXT DEFAULT '', total REAL DEFAULT 0, user_id INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS inv_wastage_ln(id INTEGER PRIMARY KEY AUTOINCREMENT, was_id INTEGER, item_id INTEGER, wqty REAL DEFAULT 0, wu TEXT DEFAULT '', bqty REAL DEFAULT 0, avg REAL DEFAULT 0, val REAL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS inv_recipe(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, product_id INTEGER DEFAULT 0, outq REAL DEFAULT 1, ou TEXT DEFAULT 'portion', price REAL DEFAULT 0, active INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS inv_recipe_ln(id INTEGER PRIMARY KEY AUTOINCREMENT, rec_id INTEGER, item_id INTEGER, rqty REAL DEFAULT 0, ru TEXT DEFAULT '', bqty REAL DEFAULT 0, avg REAL DEFAULT 0, val REAL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS khata_trx(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        customer_id INTEGER NOT NULL,
        kind TEXT NOT NULL DEFAULT 'debit',
        amount REAL DEFAULT 0,
        note TEXT DEFAULT '',
        sale_id INTEGER,
        user_id INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS loyalty_trx(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        customer_id INTEGER NOT NULL,
        points REAL DEFAULT 0,
        reason TEXT DEFAULT '',
        sale_id INTEGER,
        user_id INTEGER DEFAULT 0);
    """)
    # ---- ERP batch: feedback / sms / audit / sync ----
    c.execute("""CREATE TABLE IF NOT EXISTS feedback(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT, name TEXT DEFAULT '', phone TEXT DEFAULT '',
        rating INTEGER DEFAULT 5, note TEXT DEFAULT '')""")
    c.execute("""CREATE TABLE IF NOT EXISTS sms_log(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT, title TEXT DEFAULT '', body TEXT DEFAULT '',
        audience TEXT DEFAULT 'all', n_numbers INTEGER DEFAULT 0,
        user_id INTEGER DEFAULT 0)""")
    c.execute("""CREATE TABLE IF NOT EXISTS audit_log(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT, uname TEXT DEFAULT '', action TEXT DEFAULT '',
        detail TEXT DEFAULT '')""")
    c.execute("""CREATE TABLE IF NOT EXISTS sync_map(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tbl TEXT, orig_id INTEGER, branch TEXT DEFAULT '',
        new_id INTEGER, ts TEXT,
        UNIQUE(tbl, orig_id, branch))""")
    for _t, _col, _typ in (("expenses", "cat", "TEXT DEFAULT ''"),
                           ("pay_employee", "eobi", "REAL DEFAULT 0"),
                           ("pay_employee", "tax", "REAL DEFAULT 0"),
                           ("pay_run", "eobi", "REAL DEFAULT 0"),
                           ("pay_run", "tax", "REAL DEFAULT 0"),
                           ("pending_orders", "kds_done", "TEXT DEFAULT ''")):
        _cols = [r[1] for r in c.execute("PRAGMA table_info(%s)" % _t)]
        if _cols and _col not in _cols:
            c.execute("ALTER TABLE %s ADD COLUMN %s %s" % (_t, _col, _typ))
    # pin column also in the older db
    ucols = {r[1] for r in c.execute("PRAGMA table_info(users)")}
    if "pin" not in ucols:
        try:
            c.execute("ALTER TABLE users ADD COLUMN pin TEXT DEFAULT ''")
        except Exception:
            pass
    if "perms_pages" not in ucols:
        try:
            c.execute("ALTER TABLE users ADD COLUMN perms_pages TEXT DEFAULT ''")
        except Exception:
            pass
    if "perms_acts" not in ucols:
        try:
            c.execute("ALTER TABLE users ADD COLUMN perms_acts TEXT DEFAULT ''")
        except Exception:
            pass
    scols = {r[1] for r in c.execute("PRAGMA table_info(sales)")}
    for col, typ in (("refunded", "INTEGER DEFAULT 0"), ("shift_id", "INTEGER"),
                     ("order_type", "TEXT DEFAULT 'takeaway'"), ("table_no", "INTEGER"),
                     ("waiter", "TEXT"), ("customer", "TEXT"), ("cust_phone", "TEXT"),
                     ("channel", "TEXT DEFAULT ''"), ("rider", "TEXT"),
                     ("disc_pct", "REAL DEFAULT 0")):
        if col not in scols:
            c.execute("ALTER TABLE sales ADD COLUMN %s %s" % (col, typ))
    pcols = {r[1] for r in c.execute("PRAGMA table_info(pending_orders)")}
    for col, typ in (("channel", "TEXT DEFAULT ''"), ("rider", "TEXT")):
        if col not in pcols:
            c.execute("ALTER TABLE pending_orders ADD COLUMN %s %s" % (col, typ))
    # POS counters (har bandha apna counter start karta hai)
    c.execute("""CREATE TABLE IF NOT EXISTS pos_counters(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        active INTEGER DEFAULT 1)""")
    if not c.execute("SELECT 1 FROM pos_counters LIMIT 1").fetchone():
        for cn in ("Counter 1", "Counter 2", "Counter 3"):
            c.execute("INSERT INTO pos_counters(name) VALUES(?)", (cn,))
    scols = {r[1] for r in c.execute("PRAGMA table_info(sales)")}
    if "counter_id" not in scols:
        c.execute("ALTER TABLE sales ADD COLUMN counter_id INTEGER")
    shcols = {r[1] for r in c.execute("PRAGMA table_info(shifts)")}
    if "counter_id" not in shcols:
        c.execute("ALTER TABLE shifts ADD COLUMN counter_id INTEGER")
    # split bill payments (ek bill ke hisse - cash/card/online detail)
    c.execute("""CREATE TABLE IF NOT EXISTS sale_payments(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sale_id INTEGER NOT NULL,
        method TEXT NOT NULL,
        amount REAL NOT NULL DEFAULT 0,
        ts TEXT)
""")
    # thermal printers + category->department mapping (KOT routing)
    c.execute("""CREATE TABLE IF NOT EXISTS pos_printers(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT DEFAULT '',
        ip TEXT DEFAULT '',
        port INTEGER DEFAULT 9100,
        dept_id INTEGER DEFAULT 0,
        is_default INTEGER DEFAULT 0,
        active INTEGER DEFAULT 1)
""")
    c.execute("""CREATE TABLE IF NOT EXISTS cat_dept(
        cat TEXT PRIMARY KEY,
        dept_id INTEGER DEFAULT 0)
""")
    # ---- payroll module ----
    c.execute("""CREATE TABLE IF NOT EXISTS pay_employee(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        designation TEXT DEFAULT '',
        phone TEXT DEFAULT '',
        join_date TEXT DEFAULT '',
        salary_type TEXT DEFAULT 'monthly',
        basic REAL DEFAULT 0,
        allowances REAL DEFAULT 0,
        eobi REAL DEFAULT 0,
        tax REAL DEFAULT 0,
        active INTEGER DEFAULT 1)
""")
    c.execute("""CREATE TABLE IF NOT EXISTS pay_attendance(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        emp_id INTEGER NOT NULL,
        day TEXT NOT NULL,
        status TEXT DEFAULT 'P',
        UNIQUE(emp_id, day))
""")
    c.execute("""CREATE TABLE IF NOT EXISTS pay_advance(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        emp_id INTEGER NOT NULL,
        ts TEXT,
        amount REAL DEFAULT 0,
        note TEXT DEFAULT '')
""")
    c.execute("""CREATE TABLE IF NOT EXISTS pay_run(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        month TEXT NOT NULL,
        emp_id INTEGER NOT NULL,
        present INTEGER DEFAULT 0,
        absent INTEGER DEFAULT 0,
        basic_paid REAL DEFAULT 0,
        allow_paid REAL DEFAULT 0,
        advance_cut REAL DEFAULT 0,
        eobi REAL DEFAULT 0,
        tax REAL DEFAULT 0,
        net REAL DEFAULT 0,
        paid_flag INTEGER DEFAULT 0,
        ts TEXT,
        UNIQUE(month, emp_id))
""")
    if not c.execute("SELECT 1 FROM inv_branch LIMIT 1").fetchone():
        c.execute("INSERT INTO inv_branch(name) VALUES('Main Branch')")
        c.execute("INSERT INTO inv_branch(name) VALUES('Branch 2')")
    if not c.execute("SELECT 1 FROM inv_dept LIMIT 1").fetchone():
        for dn in ("Kitchen", "Main Kitchen", "Store", "Dining", "Wash & Cleaning"):
            c.execute("INSERT INTO inv_dept(name,branch_id) VALUES(?,1)", (dn,))
    if not c.execute("SELECT 1 FROM inv_cat LIMIT 1").fetchone():
        for cn in ("Gosht", "Dal & Grains", "Oil & Ghee", "Masala & Spice",
                   "Fresh Veg & Dairy", "Packaging & Disposables", "Other"):
            c.execute("INSERT INTO inv_cat(name) VALUES(?)", (cn,))
    if not c.execute("SELECT 1 FROM rest_tables LIMIT 1").fetchone():
        zones = ["Front"]*16 + ["Roof Top"]*12 + ["Deep Sea"]*10
        c.executemany("INSERT INTO rest_tables(tno,zone) VALUES(?,?)",
                      [(i, zones[i-1]) for i in range(1, 39)])
    # tax defaults (cash 15% / card 8%) - changeable in owner settings
    for k, v in (("tax_cash", "15"), ("tax_card", "8")):
        c.execute("INSERT INTO settings(key,val) SELECT ?,? WHERE NOT EXISTS"
                  "(SELECT 1 FROM settings WHERE key=?)", (k, v, k))
    # seed admin + sample data (first run only)
    if not c.execute("SELECT 1 FROM users LIMIT 1").fetchone():
        c.execute("INSERT INTO users(username,password,name,role,pin) VALUES(?,?,?,?,?)",
                  ("admin", generate_password_hash("admin123"), "Owner", "admin", "1234"))
        c.execute("INSERT INTO users(username,password,name,role,pin) VALUES(?,?,?,?,?)",
                  ("cashier", generate_password_hash("cash123"), "Cashier", "cashier", "1111"))
        c.execute("INSERT INTO settings(key,val) VALUES('shop_name','Karachi Haleem')")
        # Karachi Haleem ka complete categorized flyer menu (sirf demo products, koi real data nahi)
        for bc, name, cat, unit, buy, sell in DEMO_MENU:
            c.execute("INSERT INTO products(barcode,name,category,unit,buy_price,sell_price,stock,low_stock) "
                      "VALUES(?,?,?,?,?,?,?,?)",
                      (bc, name, cat, unit, buy, sell, 999, 10))
    c.commit()
    c.close()


def setting(key, default=""):
    r = db().execute("SELECT val FROM settings WHERE key=?", (key,)).fetchone()
    return r["val"] if r else default


def now_str():
    return datetime.now().isoformat(" ", "seconds")[:16]  # minutes


def _setf(key, default):
    """Numeric setting with safe fallback (loyalty etc.)."""
    try:
        return float(setting(key, str(default)) or default)
    except (TypeError, ValueError):
        return float(default)


def loyalty_points(d, cust_id):
    """Customer's current points balance from the loyalty ledger."""
    r = d.execute("SELECT IFNULL(SUM(points),0) p FROM loyalty_trx WHERE customer_id=?",
                  (cust_id,)).fetchone()
    return r["p"] or 0.0


def open_shift():
    r = db().execute("SELECT * FROM shifts WHERE status='open' ORDER BY id DESC").fetchone()
    return dict(r) if r else None


@app.before_request
def require_open_shift():
    """Nothing runs without an open SHIFT - after login it goes straight to the Shift screen.
    Demo session ho to 10 minutes arsa bhi yahin controll hota hai."""
    ep = request.endpoint or ""
    if ep in ("demo", "packages", "static", "demo_start", "demo_status", "reset_demo"):
        return None
    # CLOUD DEMO ONLY: original POS login/page is unreachable here
    if not session.get("demo"):
        return redirect(url_for("demo"))
    # demo time limit - when over, send the guest straight to the packages page
    if session.get("demo"):
        left = demo_left_sec()
        if left <= 0:
            session.clear()
            if request.path.startswith("/api/"):
                return jsonify(ok=0, err="Demo time is over. Buy a package to continue.")
            flash("Demo has ended - choose a package to continue.", "warning")
            return redirect(url_for("packages"))
    if "uid" not in session:
        return None
    ep = request.endpoint or ""
    if ep in ("login", "logout", "shift", "static"):
        return None
    if not open_shift():
        if request.path.startswith("/api/"):
            return jsonify(ok=0, err="Shift is not OPEN - open the shift at Shift / Counter."), 403
        flash("Open the SHIFT first - software will not run without an open shift.", "warning")
        return redirect(url_for("shift"))
    return None


@app.context_processor
def demo_ctx():
    if session.get("demo"):
        left = demo_left_sec()
        return dict(demo_on=True, demo_left=left,
                    demo_end=datetime.now().timestamp() + left)
    return dict(demo_on=False, demo_left=0, demo_end=0)


def today_start():
    return datetime.now().strftime("%Y-%m-%d")


# ---------------- auth routes ----------------
def today_start():
    return datetime.now().strftime("%Y-%m-%d")


# ---------------- auth routes ----------------
@app.route("/login", methods=["GET", "POST"])
def login():
    err = ""
    if request.method == "POST":
        c = db()
        type_ = request.form.get("type", "pass")
        if type_ == "pin":
            # punch screen: 4 digit PIN se seedha entry (POS machine style)
            u = c.execute("SELECT * FROM users WHERE pin=? AND active=1",
                          (request.form.get("pin", "").strip(),)).fetchone()
            if u:
                px = u["perms_pages"] or ""
                ax = u["perms_acts"] or ""
                session.update(uid=u["id"], uname=u["name"], role=u["role"],
                               perms_pages=px, perms_acts=ax)
                _audit("login", u["name"])
                return redirect(url_for("dashboard"))
            err = "Wrong PIN - try again."
        else:
            u = c.execute(
                "SELECT * FROM users WHERE username=? AND active=1",
                (request.form["username"].strip(),)).fetchone()
            if u and check_password_hash(u["password"], request.form["password"]):
                px = u["perms_pages"] or ""
                ax = u["perms_acts"] or ""
                session.update(uid=u["id"], uname=u["name"], role=u["role"],
                               perms_pages=px, perms_acts=ax)
                _audit("login", u["name"])
                return redirect(url_for("dashboard"))
            err = "Wrong username or password."
    users = db().execute("SELECT name, username, role FROM users WHERE active=1").fetchall()
    return render_template("login.html", err=err, users=[dict(x) for x in users])


@app.route("/logout")
def logout():
    # Demo session me logout sirf user se karta hai — timer chalta rehta hai, wapas login screen
    if session.get("demo"):
        for k in ("uid", "uname", "role", "perms_pages", "perms_acts", "cid"):
            session.pop(k, None)
        if demo_left_sec() <= 0:
            session.clear()
            return redirect(url_for("packages"))
        return redirect(url_for("login"))
    session.clear()
    return redirect(url_for("demo"))


# ---------------- demo (10-minute free trial SHARE LINK) ----------------
@app.route("/demo", methods=["GET"])
def demo():
    """Share this link - the guest can try the full software for 10 minutes,
    then the paid packages form appears on their screen automatically."""
    if session.get("demo"):
        left = demo_left_sec()
        if left > 0:
            return render_template("demo.html", started=True, left=left,
                                   logged_in="uid" in session)
        session.clear()
    return render_template("demo.html", started=False)


@app.route("/demo/start", methods=["GET", "POST"])
def demo_start():
    """Start Demo button -> fresh clean demo.db (categorized menu), open shift,
    phir LOGIN screen par bhejein. Software khud-ba-khud start NAHI hota."""
    mins = DEMO_LIMIT_MIN
    if request.args.get("fast") == "1":          # owner testing: 1 minute
        mins = FAST_MIN
    elif request.args.get("min", "").isdigit():  # owner testing: custom minutes
        mins = max(1, min(600, int(request.args.get("min"))))
    create_demo_db()
    ensure_demo_shift()
    session.clear()
    session.update(demo=True, demo_min=mins, demo_start=datetime.now().timestamp())
    return redirect(url_for("login"))


@app.route("/demo_status")
def demo_status():
    return jsonify(left=demo_left_sec(), demo=bool(session.get("demo")))


@app.route("/reset_demo", methods=["POST"])
def reset_demo():
    """Owner: demo data saaf karke naya trial dena (visitors ke baad)."""
    if not session.get("demo"):
        create_demo_db()
    flash("Demo data reset - next visit starts a new trial.", "success")
    return redirect(url_for("demo"))


# ---------------- paid packages (visitor ke screen par demo ke baad) ----------------
@app.route("/packages")
def packages():
    from_pos = session.get("demo") is not None
    return render_template("packages.html", started=from_pos)


# ---------------- pages ----------------
@app.route("/")
@login_required()
def dashboard():
    c = db()
    td = today_start()
    s1 = c.execute(
        """SELECT IFNULL(SUM(total),0) sales, IFNULL(SUM(profit),0) profit,
                  COUNT(*) bills FROM sales WHERE ts LIKE ?""", (td + "%",)).fetchone()
    s7 = [dict(r) for r in c.execute(
        """SELECT substr(ts,1,10) day, SUM(total) t, SUM(profit) p
            FROM sales WHERE ts >= ? GROUP BY substr(ts,1,10)""",
        ((datetime.now() - timedelta(days=6)).strftime("%Y-%m-%d"),)).fetchall()]
    top = c.execute(
        """SELECT name, SUM(qty) q, SUM(qty*price) amt FROM sale_items
           WHERE sale_id IN (SELECT id FROM sales WHERE ts LIKE ?)
           GROUP BY product_id ORDER BY amt DESC LIMIT 5""", (td + "%",)).fetchall()
    low = c.execute(
        """SELECT name, stock, low_stock, unit FROM products
           WHERE stock <= low_stock AND active=1 ORDER BY stock""").fetchall()
    exp = c.execute("SELECT IFNULL(SUM(amount),0) amt FROM expenses WHERE ts LIKE ?",
                    (td + "%",)).fetchone()
    cash = c.execute("""SELECT IFNULL(SUM(paid),0) + (SELECT IFNULL(SUM(sp.amount),0)
                        FROM sale_payments sp JOIN sales s2 ON s2.id=sp.sale_id
                        WHERE sp.method='cash' AND s2.ts LIKE ? AND s2.refunded=0) amt
                        FROM sales WHERE ts LIKE ? AND method='cash'""",
                     (td + "%", td + "%")).fetchone()
    # product-wise sales (last 30 days) + top customers
    prod30 = c.execute(
        """SELECT name, SUM(qty) q, SUM(qty*price) amt,
                  SUM((qty*price)-(qty*buy_price)) pr
           FROM sale_items WHERE sale_id IN
             (SELECT id FROM sales WHERE ts >= ?)
           GROUP BY name ORDER BY amt DESC LIMIT 12""",
        ((datetime.now() - timedelta(days=29)).strftime("%Y-%m-%d"),)).fetchall()
    cust = c.execute(
        """SELECT IFNULL(customer,'Walk-in') who, COUNT(*) n, SUM(total) amt
           FROM sales GROUP BY 1 ORDER BY amt DESC LIMIT 6""").fetchall()
    oty = c.execute(
        """SELECT order_type ot, COUNT(*) n, SUM(total) amt FROM sales
           WHERE ts LIKE ? GROUP BY order_type""", (td + "%",)).fetchall()
    try:
        inv_st, inv_val = _inv_stats(c)
        fc = _inv_food_cost(c)
    except Exception:
        inv_st, inv_val, fc = [], 0, {}
    # ---- POS dashboard: full summary KPIs + chart data ----
    yd = c.execute("SELECT IFNULL(SUM(total),0) amt, COUNT(*) n FROM sales WHERE ts LIKE ?",
                   ((datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"),)).fetchone()
    kb = c.execute("""SELECT COUNT(*) orders, IFNULL(SUM(total),0) net,
                             IFNULL(SUM(discount),0) disc FROM sales
                      WHERE ts LIKE ? AND refunded=0""", (td + "%",)).fetchone()
    kfoc = c.execute("SELECT IFNULL(SUM(total),0) amt FROM sales WHERE ts LIKE ? "
                     "AND method='foc' AND refunded=0", (td + "%",)).fetchone()
    kret = c.execute("SELECT COUNT(*) n, IFNULL(SUM(total),0) amt FROM sales "
                     "WHERE ts LIKE ? AND refunded=1", (td + "%",)).fetchone()
    kdel = c.execute("SELECT COUNT(*) n FROM sales WHERE ts LIKE ? "
                     "AND order_type='delivery' AND refunded=0", (td + "%",)).fetchone()
    kchan = [dict(r) for r in c.execute("""SELECT IFNULL(NULLIF(channel,''),'Walk-in') ch, COUNT(*) n,
                                IFNULL(SUM(total),0) amt
                         FROM sales WHERE ts LIKE ? AND refunded=0
                         GROUP BY 1 ORDER BY amt DESC""", (td + "%",)).fetchall()]
    kty = [dict(r) for r in c.execute("""SELECT order_type ot, COUNT(*) n, IFNULL(SUM(total),0) amt
                       FROM sales WHERE ts LIKE ? AND refunded=0
                       GROUP BY 1 ORDER BY amt DESC""", (td + "%",)).fetchall()]
    khour = [dict(r) for r in c.execute("""SELECT SUBSTR(ts,12,2) h, COUNT(*) n, IFNULL(SUM(total),0) amt
                         FROM sales WHERE ts LIKE ? AND refunded=0
                         GROUP BY 1 ORDER BY 1""", (td + "%",)).fetchall()]
    kpay = [dict(r) for r in c.execute("""SELECT method, COUNT(*) n, IFNULL(SUM(total),0) amt
                        FROM sales WHERE ts LIKE ? AND refunded=0
                        GROUP BY 1 ORDER BY amt DESC""", (td + "%",)).fetchall()]
    kctr = [dict(r) for r in c.execute("""SELECT IFNULL(pc.name,'No counter') cname, COUNT(*) n,
                               IFNULL(SUM(s.total),0) amt
                        FROM sales s LEFT JOIN pos_counters pc ON pc.id=s.counter_id
                        WHERE s.ts LIKE ? AND s.refunded=0
                        GROUP BY s.counter_id ORDER BY amt DESC""", (td + "%",)).fetchall()]
    # tax estimate (per-bill tax not stored): method-wise rate -> tax = total*r/(100+r)
    trates = {"cash": float(setting("tax_cash", "15") or 0),
              "card": float(setting("tax_card", "8") or 0),
              "online": float(setting("tax_card", "8") or 0)}
    tax_est = sum(r["amt"] * trates.get(r["method"], 0) / (100 + trates.get(r["method"], 0) or 1)
                  for r in kpay)
    gross = kb["net"] + kb["disc"]
    aov = kb["net"] / (kb["orders"] or 1)

    def _pct(a, b):
        return round((a - b) / b * 100, 1) if b else (100.0 if a else 0.0)
    o_pct = _pct(kb["orders"], yd["n"])
    s_pct = _pct(gross, yd["amt"])
    n_pct = _pct(kb["net"], yd["amt"])

    try:
        K = set(json.loads(setting("dash_kpis", "") or "[]") or [])
    except Exception:
        K = set()
    if not K:
        K = {"k1", "k2", "k3", "k4", "k5", "k6", "k7", "k8"}
    return render_template(
        "dashboard.html", K=K, s1=s1, s7=s7, top=top, low=low, exp=exp["amt"],
        cash=cash["amt"], prod30=prod30, cust=cust, oty=oty,
        inv_val=inv_val, fc=fc, low_inv=[r for r in inv_st
            if r["minqty"] and r["bal"] <= r["minqty"]][:8],
        kb=kb, gross=gross, tax_est=tax_est, kfoc=kfoc, kret=kret, kdel=kdel,
        kchan=kchan, kty=kty, khour=khour, kpay=kpay, kctr=kctr,
        aov=aov, o_pct=o_pct, s_pct=s_pct, n_pct=n_pct,
        shop=setting("shop_name", "Karachi Haleem"),
        uname=session["uname"], active="dashboard")


@app.route("/pos", methods=["GET"])
@login_required("pos")
def pos():
    prods = db().execute(
        "SELECT id,barcode,name,category,sell_price,stock,unit FROM products WHERE active=1 ORDER BY name").fetchall()
    cats = db().execute(
        """SELECT category FROM products WHERE active=1 GROUP BY category
           ORDER BY MIN(CASE WHEN category='Deal' THEN 0 ELSE 1 END), MIN(id)""").fetchall()
    drules = [dict(r) for r in db().execute(
        "SELECT * FROM disc_rules WHERE active=1 ORDER BY id").fetchall()]
    riders = [r["name"] for r in db().execute("SELECT name FROM riders WHERE active=1 ORDER BY name").fetchall()]
    edit_order = None
    edit_pid = request.args.get("edit", type=int)
    if edit_pid:
        o = db().execute("SELECT * FROM pending_orders WHERE id=? AND status='kot'",
                         (edit_pid,)).fetchone()
        if o:
            edit_order = dict(o)
            edit_order["its"] = json.loads(o["items"] or "[]")
    kot_n = db().execute("SELECT COUNT(*) n FROM pending_orders WHERE status='kot'").fetchone()["n"]
    sh = open_shift()
    quick = [dict(r) for r in db().execute(
        """SELECT id, name, sell_price, category FROM products WHERE active=1
           AND id IN (SELECT product_id FROM sale_items GROUP BY product_id
                      ORDER BY SUM(qty) DESC LIMIT 6)""").fetchall()]
    counters = [dict(r) for r in db().execute(
        "SELECT * FROM pos_counters WHERE active=1 ORDER BY id").fetchall()]
    ask_counter = bool(counters) and not session.get("cid")
    return render_template("pos.html", prods=prods, cats=[r["category"] for r in cats],
                           counters=counters, ask_counter=ask_counter,
                           uname=session["uname"],
                           active="pos", shop=setting("shop_name", "Karachi Haleem"),
                           disc_default=setting("disc_default", "0"),
                           disc_open_type=setting("disc_open_type", "amount"),
                           disc_open_cap=setting("disc_open_cap", "0"),
                           drules=drules, riders=riders, edit_order=edit_order,
                           kot_n=kot_n, sh=sh, quick=quick,
                           tax_cash=setting("tax_cash", "15"),
                           tax_card=setting("tax_card", "8"),
                           loyalty_value=setting("loyalty_value", "1"),
                           loyalty_redeem_cap=setting("loyalty_redeem_cap", "50"))


@app.route("/inventory/products")
@login_required("inventory")
def inv_products_old():
    c = db()
    q = request.args.get("q", "").strip()
    if q:
        prods = [dict(r) for r in c.execute(
            "SELECT * FROM products WHERE (name LIKE ? OR barcode LIKE ?) AND active=1 ORDER BY name",
            ("%"+q+"%", "%"+q+"%")).fetchall()]
    else:
        prods = [dict(r) for r in c.execute(
            "SELECT * FROM products WHERE active=1 ORDER BY name").fetchall()]
    return render_template("inv_products.html", prods=prods, q=q,
                           uname=session["uname"], active="inventory",
                           shop=setting("shop_name", "RMS Solution"))


@app.route("/accounts")
@login_required("accounts")
def accounts():
    c = db()
    day = c.execute(
        """SELECT substr(ts,1,10) d, SUM(total) s, SUM(profit) p, COUNT(*) n
           FROM sales GROUP BY substr(ts,1,10) ORDER BY d DESC LIMIT 30""").fetchall()
    exps = c.execute("SELECT e.*, u.name by FROM expenses e LEFT JOIN users u ON u.id=e.user_id ORDER BY e.ts DESC LIMIT 40").fetchall()
    return render_template("accounts.html", day=day, exps=exps,
                           uname=session["uname"], active="accounts",
                           shop=setting("shop_name", "RMS Solution"))


@app.route("/users")
@login_required("users")
def users():
    rows = []
    for r in db().execute("SELECT * FROM users ORDER BY id").fetchall():
        u = dict(r)
        u["npages"] = len(json.loads(u["perms_pages"])) if u["perms_pages"] else 0
        u["nacts"] = len(json.loads(u["perms_acts"])) if u["perms_acts"] else 0
        rows.append(u)
    return render_template("users.html", users=rows,
                           page_set=list(PERMISSIONS["admin"]),
                           acts=ACTIONS, defaults_act=DEFAULT_ACTS,
                           def_pages={k: list(v) for k, v in PERMISSIONS.items()},
                           uname=session["uname"], active="users",
                           shop=setting("shop_name", "RMS Solution"))


# ---------------- POS APIs (cart save) ----------------
# method ke hisaab se tax: cash -> tax_cash set, card/online -> tax_card, FOC -> 0
TAX_KEYS = {"cash": "tax_cash", "card": "tax_card",
            "online": "tax_card", "split": "tax_cash", "foc": None}


def tax_rate(method):
    k = TAX_KEYS.get(method)
    if not k:
        return 0.0
    try:
        return float(setting(k, "15" if k == "tax_cash" else "8") or 0)
    except ValueError:
        return 0.0


def method_label(method):
    """Bill print par bada lebel: CASH/CARD/ONLINE/FOC/CREDIT."""
    if method == "credit":
        return "CREDIT (KHATA)"
    return (method or "cash").upper()


def create_sale(j, uid):
    """Sale logic in one place - used by both checkout and recall settle."""
    items = j.get("items", [])
    method = j.get("method", "cash")
    order_type = j.get("order_type", "takeaway")
    table_no = j.get("table_no") or None
    waiter = j.get("waiter") or None
    customer = j.get("customer") or None
    phone = (j.get("phone") or "").strip() or None
    channel = (j.get("channel") or "").strip() or None
    rider = (j.get("rider") or "").strip() or None
    # Discount: percent ya amount (open) - cap lagta hai
    dkind = (j.get("disc_kind") or "amount").strip()
    total = sum(it["qty"] * it["price"] for it in items)
    if dkind == "percent":
        pct = float(j.get("discount", 0) or 0)
        cap = float(setting("disc_open_cap", "0") or 0)
        if cap and pct > cap:
            pct = cap
        discount = round(total * pct / 100.0, 2)
    else:
        pct = 0.0
        discount = float(j.get("discount", 0) or 0)
        cap = float(setting("disc_open_cap", "0") or 0)
        if cap:
            dmax = round(total * cap / 100.0, 2)
            if discount > dmax:
                discount = dmax
    # CRM: customer + mobile auto save/update in customers (khata/loyalty ka base)
    cust_id = None
    if phone:
        d0 = db()
        ex = d0.execute("SELECT id FROM customers WHERE phone=?", (phone,)).fetchone()
        if ex and customer:
            d0.execute("UPDATE customers SET name=? WHERE id=?", (customer, ex["id"]))
            cust_id = ex["id"]
        elif customer:
            d0.execute("INSERT INTO customers(name,phone) VALUES(?,?)", (customer, phone))
            cust_id = d0.execute("SELECT last_insert_rowid() id").fetchone()["id"]
        else:
            cust_id = ex["id"] if ex else None
    # khata (credit) sale: customer + mobile zaroori warna udhaar kis ka likhein
    if method == "credit" and not cust_id:
        return dict(err="Khata (credit) sale needs a customer name + mobile.")
    # loyalty redeem: customer ke points se bill par utarna (cap % of bill)
    sub = max(total - discount, 0)
    redeemed_rs = 0.0
    redeemed_pts = 0.0
    want_pts = float(j.get("redeem_points") or 0)
    if want_pts > 0 and cust_id and method not in ("credit", "foc"):
        rate_v = _setf("loyalty_value", 1.0)
        cap = _setf("loyalty_redeem_cap", 50.0)
        have = loyalty_points(d0, cust_id)
        pts = min(want_pts, max(have, 0))
        if pts > 0 and rate_v > 0:
            redeemed_rs = min(pts * rate_v, round(sub * cap / 100.0, 2))
            redeemed_pts = round(redeemed_rs / rate_v, 2)
            discount += redeemed_rs
            sub = max(total - discount, 0)
    rate = tax_rate(method)
    tax = round(sub * rate / 100, 2)
    grand = round(sub + tax, 2)
    profit = -discount
    d = db()
    d.execute("""INSERT INTO sales(ts,user_id,total,discount,paid,profit,method,
                 order_type,table_no,waiter,customer,cust_phone,channel,rider,disc_pct,counter_id)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (now_str(), uid, grand, discount, 0 if method == "credit" else grand, profit, method,
               order_type, table_no, waiter, customer, phone, channel, rider, pct,
               session.get("cid")))
    sid = d.execute("SELECT last_insert_rowid() id").fetchone()["id"]
    for it in items:
        buy = float(it.get("buy") or 0)
        if it.get("pid"):                      # asli buy price DB se (cashier hid)
            r = d.execute("SELECT buy_price FROM products WHERE id=?", (it["pid"],)).fetchone()
            if r and r["buy_price"]:
                buy = r["buy_price"]
        profit += (it["price"] - buy) * it["qty"]
        d.execute("INSERT INTO sale_items(sale_id,product_id,name,qty,price,buy_price) VALUES(?,?,?,?,?,?)",
                  (sid, it.get("pid"), it["name"], it["qty"], it["price"], buy))
        if it.get("pid"):
            d.execute("UPDATE products SET stock=stock-? WHERE id=?", (it["qty"], it["pid"]))
    d.execute("UPDATE sales SET profit=? WHERE id=?", (round(profit, 2), sid))
    # split bill: bill ke hisse (cash/card/online) - detail sale_payments me
    parts_out = []
    if method == "split":
        clean = []
        for p in (j.get("parts") or []):
            try:
                pm = str(p.get("method", "")).strip().lower()
                pa = round(float(p.get("amount", 0) or 0), 2)
            except Exception:
                pm, pa = "", 0.0
            if pm in ("cash", "card", "online") and pa > 0:
                clean.append((pm, pa))
        for pm, pa in clean:
            d.execute("INSERT INTO sale_payments(sale_id,method,amount,ts) VALUES(?,?,?,?)",
                      (sid, pm, pa, now_str()))
        parts_out = [{"method": pm, "amount": pa} for pm, pa in clean]
    # khata (credit): udhaar ledger me debit likho
    if method == "credit" and cust_id:
        d.execute("INSERT INTO khata_trx(ts,customer_id,kind,amount,note,sale_id,user_id) VALUES(?,?,?,?,?,?,?)",
                  (now_str(), cust_id, "debit", grand, "Sale #%d" % sid, sid, uid))
    # loyalty: redeem katne ke baad paid sale par points do (credit sale par settle pe nahi)
    if cust_id:
        if redeemed_pts > 0:
            d.execute("INSERT INTO loyalty_trx(ts,customer_id,points,reason,sale_id,user_id) VALUES(?,?,?,?,?,?)",
                      (now_str(), cust_id, -redeemed_pts, "redeem", sid, uid))
        earn = 0.0
        if method not in ("credit", "foc"):
            earn_rate = _setf("loyalty_rate", 2.0)
            earn = round(grand / 100.0 * earn_rate, 2)
            if earn > 0:
                d.execute("INSERT INTO loyalty_trx(ts,customer_id,points,reason,sale_id,user_id) VALUES(?,?,?,?,?,?)",
                          (now_str(), cust_id, earn, "sale", sid, uid))
        earned_out = earn if method not in ("credit", "foc") and cust_id else 0.0
    else:
        earned_out = 0.0
    d.commit()
    _audit("sale", "Bill #%d - Rs %s (%s)" % (sid, grand, method))
    return dict(sale=sid, sub=round(sub, 2), discount=discount, tax=tax,
                rate=rate, total=grand, profit=round(profit, 2),
                label=method_label(method), parts=parts_out,
                redeemed_rs=redeemed_rs, redeemed_pts=redeemed_pts,
                earned=earned_out)


@app.route("/api/checkout", methods=["POST"])
@login_required("pos")
def api_checkout():
    j = request.get_json()
    res = create_sale(j, session["uid"])
    if res.get("err"):
        return jsonify(res), 400
    # edit/re-open flow: POS se hi sale settle ho to wali pending band kar do
    if j.get("close_pid") and res.get("sale"):
        d = db()
        d.execute("UPDATE pending_orders SET status='settled', sale_id=? WHERE id=? AND status='kot'",
                  (res["sale"], int(j["close_pid"])))
        d.commit()
    return jsonify(res)


@app.route("/api/product_search")
@login_required("pos")
def api_search():
    q = request.args.get("q", "").strip()
    rows = db().execute(
        "SELECT * FROM products WHERE active=1 AND (barcode=? OR name LIKE ?) LIMIT 12",
        (q, "%"+q+"%")).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/tables")
@login_required("pos")
def api_tables():
    """Table grid: 3 ghante ke andar dine-in hui table 'busy' dikhti hai."""
    rows = db().execute(
        """SELECT t.tno, t.zone,
                  EXISTS(SELECT 1 FROM sales s WHERE s.table_no=t.tno
                         AND s.ts >= datetime('now','localtime','-3 hours')) busy
           FROM rest_tables t ORDER BY t.tno""").fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/waiters")
@login_required("pos")
def api_waiters():
    rows = db().execute("SELECT name FROM waiters WHERE active=1 ORDER BY name").fetchall()
    return jsonify([r["name"] for r in rows])


@app.route("/api/riders")
@login_required("pos")
def api_riders():
    rows = db().execute("SELECT name FROM riders WHERE active=1 ORDER BY name").fetchall()
    return jsonify([r["name"] for r in rows])


# ---------------- Recall / KOT (hold -> settle) ----------------
@app.route("/recall")
@login_required("pos")
def recall_page():
    d = db()
    rows = d.execute("SELECT * FROM pending_orders WHERE status='kot' ORDER BY id").fetchall()
    pend = []
    for r in rows:
        o = dict(r)
        o["its"] = json.loads(o["items"] or "[]")
        o["total"] = sum(i["qty"] * i["price"] for i in o["its"])
        o["who"] = (d.execute("SELECT name FROM users WHERE id=?", (o["user_id"],)).fetchone()
                    or {"name": "?"})["name"]
        o["due_hrs"] = 0
        o["due_hrs"] = 0
        for fmt, frag in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16)):
            try:
                o["due_hrs"] = (datetime.now() -
                                datetime.strptime((o["ts"] or "")[:frag], fmt)).total_seconds() / 3600
                break
            except Exception:
                pass
        pend.append(o)
    return render_template("recall.html", pend=pend,
                           tables=[dict(t) for t in d.execute("SELECT * FROM rest_tables ORDER BY tno").fetchall()],
                           waiters=[w["name"] for w in d.execute("SELECT name FROM waiters WHERE active=1 ORDER BY name").fetchall()],
                           uname=session["uname"], active="recall",
                           shop=setting("shop_name", "Karachi Haleem"))


@app.route("/api/hold_order", methods=["POST"])
@login_required("pos")
def api_hold_order():
    """Hold the POS cart as pending (KOT = kitchen order token).
    edit_pid diya ho to usi order number par update hota hai (re-open flow)."""
    j = request.get_json()
    d = db()
    items_json = json.dumps(j.get("items", []))
    vals = (now_str(), session["uid"], j.get("order_type", "dinein"),
            j.get("table_no") or None, j.get("waiter") or None, j.get("customer") or None,
            j.get("channel") or "", (j.get("rider") or "").strip() or None, items_json)
    if j.get("edit_pid"):
        d.execute("""UPDATE pending_orders SET ts=?,user_id=?,order_type=?,table_no=?,
                     waiter=?,customer=?,channel=?,rider=?,items=? WHERE id=?""",
                  (*vals, int(j["edit_pid"])))
        pid = int(j["edit_pid"])
    else:
        d.execute("""INSERT INTO pending_orders(ts,user_id,order_type,table_no,
                     waiter,customer,channel,rider,items) VALUES(?,?,?,?,?,?,?,?,?)""", vals)
        pid = d.execute("SELECT last_insert_rowid() id").fetchone()["id"]
    d.commit()
    # print sirf button dabane par - khud nahi chhapta
    return jsonify(ok=1, kot=pid)


@app.route("/api/pending/<int:pid>", methods=["POST"])
@login_required("pos")
def api_pending_change(pid):
    """Waiter / table change + customer fix (while held)."""
    j = request.get_json()
    f = {}
    for k in ("order_type", "waiter", "customer"):
        if k in j:
            f[k] = j[k]
    if "table_no" in j:
        f["table_no"] = j["table_no"] or None
    if f:
        d = db()
        d.execute("UPDATE pending_orders SET %s WHERE id=?" %
                  ", ".join("%s=?" % k for k in f), (*f.values(), pid))
        d.commit()
    return jsonify(ok=1)


@app.route("/api/pending/<int:pid>/delete", methods=["POST"])
@login_required("pos")
def api_pending_delete(pid):
    if session["role"] != "admin" and "delete_kot" not in user_acts():
        return jsonify(ok=0, err="Order delete is not allowed for your role.")
    d = db()
    o = d.execute("SELECT * FROM pending_orders WHERE id=?", (pid,)).fetchone()
    if o:
        d.execute("INSERT INTO deleted_log(ts,kind,ref_id,detail,user_id) VALUES(?,?,?,?,?)",
                  (now_str(), "kot_delete", pid,
                   "KOT #%d - %s - items: %s" % (pid, o["order_type"] or "?",
                                                  (o["items"] or "")[:400]),
                   session["uid"]))
        d.execute("DELETE FROM pending_orders WHERE id=?", (pid,))
        d.commit()
    return jsonify(ok=1)


@app.route("/api/pending/<int:pid>/reopen", methods=["POST"])
@login_required("pos")
def api_pending_reopen(pid):
    """Recall reopens the order in POS - same table/waiter/order number."""
    d = db()
    o = d.execute("SELECT * FROM pending_orders WHERE id=? AND status='kot'", (pid,)).fetchone()
    if not o:
        return jsonify(ok=0, err="Order not found or already settled."), 404
    return jsonify(ok=1, edit=pid)


@app.route("/api/pending/<int:pid>/settle", methods=["POST"])
@login_required("pos")
def api_pending_settle(pid):
    """Settle the held order as CASH / CARD / ONLINE / FOC -> it becomes a real sale."""
    j = request.get_json()
    method = j.get("method", "cash")
    discount = float(j.get("discount", 0) or 0)
    d = db()
    o = d.execute("SELECT * FROM pending_orders WHERE id=? AND status='kot'", (pid,)).fetchone()
    if not o:
        return jsonify(ok=0, err="Order is already settled/deleted."), 404
    res = create_sale({"items": json.loads(o["items"] or "[]"),
                       "discount": discount, "method": method, "order_type": o["order_type"],
                       "table_no": o["table_no"], "waiter": o["waiter"], "customer": o["customer"],
                       "channel": o["channel"], "rider": o["rider"],
                       "disc_kind": j.get("disc_kind", "amount")},
                      o["user_id"] or session["uid"])
    d.execute("UPDATE pending_orders SET status='settled', sale_id=? WHERE id=?",
              (res["sale"], pid))
    d.commit()
    res["kot"] = pid
    return jsonify(res)


# ---------------- inventory actions ----------------
@app.route("/product_save", methods=["POST"])
@login_required("inventory")
def product_save():
    f = request.form
    pid = f.get("id") or ""
    vals = (f.get("barcode", "").strip(), f.get("name", "").strip(),
            f.get("category", "").strip(), f.get("unit", "pcs"),
            float(f.get("buy_price", 0) or 0), float(f.get("sell_price", 0) or 0),
            float(f.get("stock", 0) or 0), float(f.get("low_stock", 5) or 5))
    d = db()
    if pid:
        d.execute("""UPDATE products SET barcode=?,name=?,category=?,unit=?,
                     buy_price=?,sell_price=?,stock=?,low_stock=? WHERE id=?""",
                  (*vals, pid))
    else:
        d.execute("INSERT INTO products(barcode,name,category,unit,buy_price,sell_price,stock,low_stock) VALUES(?,?,?,?,?,?,?,?)", vals)
    d.commit()
    return redirect(url_for("inv_products_old"))


@app.route("/product_del/<int:pid>")
@login_required("inventory")
def product_del(pid):
    d = db()
    d.execute("UPDATE products SET active=0 WHERE id=?", (pid,))
    d.commit()
    return redirect(url_for("inv_products_old"))


# ---------------- accounts actions ----------------
@app.route("/expense_add", methods=["POST"])
@login_required("accounts")
def expense_add():
    f = request.form
    d = db()
    d.execute("INSERT INTO expenses(ts,title,amount,user_id) VALUES(?,?,?,?)",
              (now_str(), f.get("title", "").strip(), float(f.get("amount", 0) or 0),
               session["uid"]))
    d.commit()
    _audit("expense", "%s - Rs %s" % (f.get("title", ""), f.get("amount", 0)))
    return redirect(url_for("accounts"))


# ---------------- users actions (admin) ----------------
@app.route("/user_save", methods=["POST"])
@login_required("users")
def user_save():
    f = request.form
    uid = f.get("id")
    d = db()
    # rights: page + action checkboxes -> JSON save
    pages = f.getlist("ppage")
    raw_acts = f.getlist("pact")
    acts = []
    for a in raw_acts:
        acts.extend([x.strip() for x in a.split(",") if x.strip() in ACTIONS])
    acts = [a for a in acts if a in ACTIONS]
    pages = [p for p in pages if p in PERMISSIONS["admin"]]
    perms_pages = json.dumps(pages) if pages else ""
    perms_acts = json.dumps(acts) if acts else ""
    if uid:  # edit
        d.execute("""UPDATE users SET name=?,username=?,role=?,active=?,
                     perms_pages=?,perms_acts=? WHERE id=?""",
                  (f.get("name", "").strip(), f.get("username", "").strip(),
                   f.get("role", "cashier"), 1 if f.get("active") else 0,
                   perms_pages, perms_acts, uid))
        if f.get("password", "").strip():
            d.execute("UPDATE users SET password=? WHERE id=?",
                      (generate_password_hash(f["password"].strip()), uid))
        if f.get("pin", "").strip():
            d.execute("UPDATE users SET pin=? WHERE id=?",
                      (f["pin"].strip(), uid))
    else:
        d.execute("""INSERT INTO users(username,password,name,role,perms_pages,perms_acts,pin)
                     VALUES(?,?,?,?,?,?,?)""",
                  (f.get("username", "").strip(),
                   generate_password_hash(f.get("password", "123") or "123"),
                   f.get("name", "").strip(), f.get("role", "cashier"),
                   perms_pages, perms_acts, f.get("pin", "").strip()))
    d.commit()
    return redirect(url_for("users"))


@app.route("/user_del/<int:uid>")
@login_required("users")
def user_del(uid):
    if uid != session["uid"]:
        d = db()
        d.execute("UPDATE users SET active=0 WHERE id=?", (uid,))
        d.commit()
    return redirect(url_for("users"))


# ---------------- owner mobile dashboard ----------------
@app.route("/sales")
@login_required("dashboard")
def sales():
    """Orders/sales list - refund (admin) aur delete (admin)."""
    rows = db().execute(
        """SELECT s.*, u.name who, IFNULL(ref,'') rt FROM sales s
           LEFT JOIN users u ON u.id=s.user_id
           LEFT JOIN (SELECT sale_id, GROUP_CONCAT(name) ref FROM sale_items GROUP BY sale_id) si
             ON si.sale_id=s.id
           ORDER BY s.id DESC LIMIT 60""").fetchall() if False else \
        db().execute(
        """SELECT s.*, u.name who FROM sales s LEFT JOIN users u ON u.id=s.user_id
           ORDER BY s.id DESC LIMIT 60""").fetchall()
    return render_template("sales.html", sales=[dict(r) for r in rows],
                           uname=session["uname"], active="sales",
                           shop=setting("shop_name", "Karachi Haleem"))


@app.route("/sale_items/<int:sid>")
@login_required("dashboard")
def sale_items(sid):
    rows = db().execute("SELECT name, qty, price, qty*price amt FROM sale_items WHERE sale_id=?", (sid,)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/sale_refund/<int:sid>")
@login_required("dashboard")
def sale_refund(sid):
    if session["role"] != "admin" and "refund" not in user_acts():
        flash("Refund is not allowed for your role.", "danger")
        return redirect(url_for("sales"))
    d = db()
    r = d.execute("SELECT * FROM sales WHERE id=?", (sid,)).fetchone()
    if not r:
        return redirect(url_for("sales"))
    if not r["refunded"]:
        d.execute("UPDATE sales SET refunded=1 WHERE id=?", (sid,))
        for x in d.execute("SELECT product_id, qty FROM sale_items WHERE sale_id=?", (sid,)).fetchall():
            if x["product_id"]:
                d.execute("UPDATE products SET stock=stock+? WHERE id=?", (x["qty"], x["product_id"]))
        d.execute("INSERT INTO deleted_log(ts,kind,ref_id,detail,user_id) VALUES(?,?,?,?,?)",
                  (now_str(), "refund", sid,
                   "Sale #%d - Rs %s - %s" % (sid, r["total"], r["order_type"] or "?"), session["uid"]))
    d.commit()
    return redirect(url_for("sales"))


@app.route("/sale_del/<int:sid>")
@login_required("dashboard")
def sale_del(sid):
    if session["role"] != "admin" and "del_order" not in user_acts():
        flash("Order delete is not allowed for your role.", "danger")
        return redirect(url_for("sales"))
    d = db()
    r = d.execute("SELECT * FROM sales WHERE id=?", (sid,)).fetchone()
    if r:
        d.execute("INSERT INTO deleted_log(ts,kind,ref_id,detail,user_id) VALUES(?,?,?,?,?)",
                  (now_str(), "sale_delete", sid,
                   "Sale #%d - Rs %s - %s" % (sid, r["total"], r["order_type"] or "?"), session["uid"]))
        # credit sale delete: udhaar ledger reverse + points undo
        if r["method"] == "credit" and r["cust_phone"]:
            c = d.execute("SELECT id FROM customers WHERE phone=?", (r["cust_phone"],)).fetchone()
            if c:
                d.execute("""INSERT INTO khata_trx(ts,customer_id,kind,amount,note,user_id)
                             VALUES(?,?,?,?,?,?)""",
                          (now_str(), c["id"], "credit", r["total"],
                           "Sale #%d deleted - udhaar reverse" % sid, session["uid"]))
    d.execute("DELETE FROM loyalty_trx WHERE sale_id=?", (sid,))
    d.execute("DELETE FROM sale_items WHERE sale_id=?", (sid,))
    d.execute("DELETE FROM sales WHERE id=?", (sid,))
    d.commit()
    return redirect(url_for("sales"))


# ---------------- reports (X / Z summary) ----------------
REPORTS_DIR = os.path.join(DB_BASE, "Reports")
os.makedirs(REPORTS_DIR, exist_ok=True)


def find_edge():
    """PDF via Microsoft Edge (built into Windows)."""
    cands = [
        shutil.which("msedge"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
    ]
    for p in cands:
        if p and os.path.exists(p):
            return p
    return None


def clean_name(s):
    return re.sub(r"[^\w \-]", "", (s or "Report")).strip().replace(" ", "_")[:40] or "Report"


@app.route("/report_pdf", methods=["POST"])
@login_required()
def report_pdf():
    """Report section ka HTML -> clean print page -> Edge headless -> PDF file.
    File Reports folder me save hoti hai aur download bhi hoti hai."""
    j = request.get_json()
    html = j.get("html") or ""
    title = j.get("title") or "Report"
    edge = find_edge()
    if not edge:
        return jsonify(ok=0, err="Edge (msedge.exe) not found - use the Excel download.")
    # embed the logo from a server-local file (/static will not load in file:// context)
    for name in ("logo.png", "logo_small.png"):
        f = os.path.join(BASE_DIR, "static", name).replace("\\", "/")
        if os.path.exists(f):
            html = html.replace("/static/" + name, "file:///" + f)
    doc = f"""<!doctype html><html><head><meta charset="utf-8"><title>{title}</title>
<style>
body{{font-family:'Segoe UI',sans-serif;color:#1d2b3a;font-size:12px;margin:0}}
.card{{border:1px solid #dfe6f0;border-radius:12px;padding:14px;margin:auto}}
h6{{font-weight:800;color:#0d2244;border-bottom:2px solid #eee;padding-bottom:6px;margin:0 0 10px}}
table{{width:100%;border-collapse:collapse}}
th{{text-align:left;font-size:.75rem;text-transform:uppercase;letter-spacing:.5px;color:#555;
  border-bottom:2px solid #dfe6f0;padding:6px 8px}}
td{{padding:6px 8px;border-bottom:1px solid #f0f3f7}}
.brandline{{text-align:center;margin-bottom:10px;font-weight:800}}
.brandline img{{height:56px;border-radius:8px}}
.range{{text-align:center;font-size:11px;color:#555;margin-bottom:8px}}
.pagenote{{text-align:center;font-size:9px;color:#999;margin-top:8px}}
</style></head><body>
<div class="card">{html}</div>
<div class="pagenote">{setting('shop_name', 'RMS Solution')} &mdash; Powered by <b>NEXORA TECHNOLOGIES</b> &mdash; Software Sale &amp; License: 0311-1242123 &mdash; {now_str()}</div>
</body></html>"""
    fd, tmp = tempfile.mkstemp(suffix=".html")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(doc)
    out = os.path.join(REPORTS_DIR, "%s_%s.pdf" % (clean_name(title), datetime.now().strftime("%Y%m%d_%H%M")))
    try:
        subprocess.run([edge, "--headless", "--disable-gpu", "--no-first-run",
                        "--print-to-pdf=%s" % out, "--no-pdf-header-footer",
                        "file:///" + tmp.replace("\\", "/")],
                       capture_output=True, timeout=90, creationflags=CREATE_NO_WINDOW)
    finally:
        try:
            os.remove(tmp)
        except Exception:
            pass
    if not os.path.exists(out) or os.path.getsize(out) < 500:
        return jsonify(ok=0, err="PDF could not be created - try again or use Excel.")
    return send_file(out, as_attachment=True, download_name=os.path.basename(out))


@app.route("/reports")
@login_required("reports")
def reports_page():
    d = db()
    frm = request.args.get("frm", datetime.now().strftime("%Y-%m-%d"))
    to = request.args.get("to", frm)
    p1, p2 = frm + "%", to + "%"
    tot = d.execute("""SELECT IFNULL(SUM(total),0) amt, IFNULL(SUM(profit),0) profit,
                              COUNT(*) bills, IFNULL(SUM(discount),0) disc
                       FROM sales WHERE ts LIKE ? AND refunded=0""", (p1,)).fetchone()
    refd = d.execute("SELECT IFNULL(SUM(total),0) amt, COUNT(*) n FROM sales WHERE ts LIKE ? AND refunded=1",
                     (p1,)).fetchone()
    bym = d.execute("""SELECT method, COUNT(*) n, SUM(total) amt FROM sales
                       WHERE ts LIKE ? GROUP BY method ORDER BY amt DESC""", (p1,)).fetchall()
    byw = d.execute("""SELECT IFNULL(waiter,'-') w, COUNT(*) n, SUM(total) amt
                       FROM sales WHERE ts LIKE ? AND refunded=0
                       GROUP BY waiter ORDER BY amt DESC LIMIT 15""", (p1,)).fetchall()
        # by hours (today's rush)
    byh = d.execute("""SELECT SUBSTR(ts,12,2) h, COUNT(*) n, SUM(total) amt FROM sales
                       WHERE ts LIKE ? GROUP BY h ORDER BY h""", (p1,)).fetchall()
    day = d.execute("""SELECT SUBSTR(ts,1,10) dt, SUM(total) amt, SUM(profit) pr, COUNT(*) n
                       FROM sales WHERE ts >= ? AND ts <= ? AND refunded=0
                       GROUP BY 1 ORDER BY 1 DESC LIMIT 31""", (p1, p2)).fetchall()
    bycat = d.execute("""SELECT p.category ct, SUM(si.qty) q, SUM(si.qty*si.price) amt
                         FROM sale_items si JOIN sales s ON s.id=si.sale_id
                         LEFT JOIN products p ON p.id=si.product_id
                         WHERE s.ts LIKE ? AND s.refunded=0
                         GROUP BY ct ORDER BY amt DESC""", (p1,)).fetchall()
    exp = d.execute("SELECT IFNULL(SUM(amount),0) a FROM expenses WHERE ts LIKE ?", (p1,)).fetchone()
    pur = d.execute("SELECT IFNULL(SUM(amount),0) a FROM purchases WHERE ts LIKE ?", (p1,)).fetchone()
    cash = d.execute("""SELECT IFNULL(SUM(paid),0) + (SELECT IFNULL(SUM(sp.amount),0)
                        FROM sale_payments sp JOIN sales s2 ON s2.id=sp.sale_id
                        WHERE sp.method='cash' AND s2.ts LIKE ? AND s2.refunded=0) a
                        FROM sales WHERE ts LIKE ? AND method='cash' AND refunded=0""",
                     (p1, p1)).fetchone()
    hmax = max([r["amt"] for r in byh] or [1]) or 1

    # ------------- extra report data -------------
    # channel breakdown (delivery: restaurant / foodpanda / online)
    bych = d.execute("""SELECT IFNULL(channel,'-') ch, COUNT(*) n, SUM(total) amt
                        FROM sales WHERE ts LIKE ? AND refunded=0
                        GROUP BY channel ORDER BY amt DESC""", (p1,)).fetchall()
    # rider report
    byr = d.execute("""SELECT IFNULL(rider,'-') r, COUNT(*) n, SUM(total) amt
                       FROM sales WHERE ts LIKE ? AND refunded=0 AND order_type='delivery'
                       GROUP BY rider ORDER BY amt DESC LIMIT 20""", (p1,)).fetchall()
    # item sale summary
    items = d.execute("""SELECT si.name nm, SUM(si.qty) q, SUM(si.qty*si.price) amt,
                                SUM(si.qty*si.buy_price) cost
                         FROM sale_items si JOIN sales s ON s.id=si.sale_id
                         WHERE s.ts LIKE ? AND s.refunded=0
                         GROUP BY si.name ORDER BY amt DESC LIMIT 60""", (p1,)).fetchall()
    # FOC
    foc = d.execute("""SELECT COUNT(*) n, IFNULL(SUM(total),0) amt FROM sales
                       WHERE ts LIKE ? AND method='foc' AND refunded=0""", (p1,)).fetchone()
    focitems = d.execute("""SELECT si.name nm, SUM(si.qty) q, SUM(si.qty*si.price) amt
                            FROM sale_items si JOIN sales s ON s.id=si.sale_id
                            WHERE s.ts LIKE ? AND s.method='foc' AND s.refunded=0
                            GROUP BY si.name ORDER BY amt DESC LIMIT 30""", (p1,)).fetchall()
    # discount detail + summary
    dd = d.execute("""SELECT id, ts, order_type, IFNULL(waiter,'-') w, discount,
                             disc_pct, total FROM sales
                      WHERE ts LIKE ? AND discount>0 AND refunded=0
                      ORDER BY id DESC LIMIT 50""", (p1,)).fetchall()
    dsum = d.execute("""SELECT COUNT(*) n, IFNULL(SUM(discount),0) amt
                        FROM sales WHERE ts LIKE ? AND discount>0 AND refunded=0""", (p1,)).fetchone()
    # split payment detail (ek bill ke hisse)
    splits = [dict(r) for r in d.execute(
        """SELECT sp.sale_id sid, s.ts, sp.method, sp.amount
           FROM sale_payments sp JOIN sales s ON s.id=sp.sale_id
           WHERE s.ts LIKE ? AND s.refunded=0 ORDER BY sp.sale_id, sp.id""", (p1,)).fetchall()]
    # petty cash detail
    exps = d.execute("""SELECT e.*, IFNULL(u.name,'-') who FROM expenses e
                        LEFT JOIN users u ON u.id=e.user_id WHERE e.ts LIKE ?
                        ORDER BY e.ts DESC LIMIT 40""", (p1,)).fetchall()
    # counter-wise sales report
    byctr = d.execute(
        """SELECT IFNULL(pc.name,'No counter') cname, COUNT(*) n,
                  IFNULL(SUM(s.total),0) amt, IFNULL(SUM(s.profit),0) profit,
                  IFNULL(SUM(CASE WHEN s.method='cash' THEN s.paid END),0)
                  + (SELECT IFNULL(SUM(sp.amount),0) FROM sale_payments sp
                     WHERE sp.sale_id=s.id AND sp.method='cash') cash,
                  IFNULL(SUM(CASE WHEN s.method='card' THEN s.paid END),0) card,
                  IFNULL(SUM(CASE WHEN s.method NOT IN ('cash','card') THEN s.paid END),0) other
           FROM sales s LEFT JOIN pos_counters pc ON pc.id=s.counter_id
           WHERE s.ts LIKE ? AND s.refunded=0
           GROUP BY s.counter_id ORDER BY amt DESC""", (p1,)).fetchall()
    # pending orders summary (live KOT)
    pend = d.execute("SELECT COUNT(*) n FROM pending_orders WHERE status='kot'").fetchone()
    pqty = 0.0
    pyt = 0.0
    try:
        for r in d.execute("""SELECT qty, price, name FROM pending_orders po,
                              json_each(po.items) WHERE po.status='kot'""").fetchall():
            pqty += r["qty"]
            pyt += r["qty"] * r["price"]
    except Exception:
        pass
    # deleted orders etc.
    dels = d.execute("""SELECT dl.*, IFNULL(u.name,'-') who FROM deleted_log dl
                        LEFT JOIN users u ON u.id=dl.user_id WHERE dl.ts LIKE ?
                        ORDER BY dl.id DESC LIMIT 50""", (p1,)).fetchall()
    # item comparison: is range vs pichla barabar range
    try:
        fmt = "%Y-%m-%d"
        d0 = datetime.strptime(frm, fmt)
        d1 = datetime.strptime(to, fmt)
        plen = (d1 - d0).days + 1
        pstart = (d0 - timedelta(days=plen)).strftime("%Y-%m-%d")
        pend2 = (d0 - timedelta(days=1)).strftime("%Y-%m-%d")
        cur_map = {}
        for r in d.execute("""SELECT si.name nm, SUM(si.qty) q, SUM(si.qty*si.price) amt
                              FROM sale_items si JOIN sales s ON s.id=si.sale_id
                              WHERE s.ts>=? AND s.ts<=? AND s.refunded=0
                              GROUP BY si.name""", (p1, p2 + " 23:59")).fetchall():
            cur_map[r["nm"]] = (r["q"], r["amt"])
        prev_map = {}
        for r in d.execute("""SELECT si.name nm, SUM(si.qty) q, SUM(si.qty*si.price) amt
                              FROM sale_items si JOIN sales s ON s.id=si.sale_id
                              WHERE s.ts>=? AND s.ts<? AND s.refunded=0
                              GROUP BY si.name""", (pstart + "%", pend2 + " 23:59")).fetchall():
            prev_map[r["nm"]] = (r["q"], r["amt"])
        comp = [{"nm": k, "q": cur_map.get(k, (0, 0))[0], "a": cur_map.get(k, (0, 0))[1],
                 "pq": prev_map.get(k, (0, 0))[0], "pa": prev_map.get(k, (0, 0))[1]}
                for k in sorted(set(cur_map) | set(prev_map))]
        comp.sort(key=lambda x: x["a"] or x["pa"], reverse=True)
        comp = comp[:40]
    except Exception:
        comp = []
    # food cost + P&L
    fc = d.execute("""SELECT IFNULL(SUM(si.qty*si.buy_price),0) c, IFNULL(SUM(si.qty*si.price),0) s
                      FROM sale_items si JOIN sales s ON s.id=si.sale_id
                      WHERE s.ts LIKE ? AND s.refunded=0""", (p1,)).fetchone()
    return render_template("reports.html", tot=tot, refd=refd, bym=bym, byw=byw,
                           byh=byh, hmax=hmax, day=day, bycat=bycat, exp=exp["a"], pur=pur["a"],
                           cash=cash["a"], bych=bych, byr=byr, items=items, foc=foc,
                           focitems=focitems, dd=dd, dsum=dsum, splits=splits,
                           exps=exps, pend=pend["n"],
                           pqty=pqty, pyt=pyt, dels=dels, comp=comp, fc=fc, byctr=byctr,
                           frm=frm, to=to,
                           uname=session["uname"], active="reports",
                           shop=setting("shop_name", "Karachi Haleem"))


# ---------------- purchases / suppliers / stock adjust ----------------
# ---------------- thermal printing (ESC/POS raw) ----------------
def _win_printers():
    """Windows me installed printer drivers ke naam."""
    try:
        import win32print
        flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
        return [p[2] for p in win32print.EnumPrinters(flags, None, 1)]
    except Exception:
        return []


def _send_text_printer(name, ip, port, text):
    """Raw ESC/POS text: IP:port par socket, warna Windows driver name par RAW print."""
    data = text.encode("cp437", "replace")
    if ip:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(6)
            s.connect((ip, int(port or 9100)))
            s.sendall(data)
            s.close()
            return True, "printed to %s:%s" % (ip, port)
        except Exception as e:
            return False, "IP %s:%s - %s" % (ip, port, e)
    if name:
        try:
            import win32print
            h = win32print.OpenPrinter(name)
            try:
                win32print.StartDocPrinter(h, 1, ("RMS Print", None, "RAW"))
                win32print.StartPagePrinter(h)
                win32print.WritePrinter(h, data)
                win32print.EndPagePrinter(h)
                win32print.EndDocPrinter(h)
            finally:
                win32print.ClosePrinter(h)
            return True, "printed to %s" % name
        except Exception as e:
            return False, "driver %s - %s" % (name, e)
    return False, "no printer configured"


def _audit(action, detail=""):
    """Kis ne kya kiya - audit trail (fail ho to sale pe asar na ho)."""
    try:
        d = db()
        d.execute("INSERT INTO audit_log(ts,uname,action,detail) VALUES(?,?,?,?)",
                  (now_str(), session.get("uname", "-"), action, str(detail)[:400]))
        d.commit()
    except Exception:
        pass


def _backup_now(tag="manual"):
    """Safe sqlite backup (online backup API - kharab copy nahi banti)."""
    try:
        base = DB_BASE if getattr(sys, "frozen", False) else BASE_DIR
        bdir = os.path.join(base, "backups")
        os.makedirs(bdir, exist_ok=True)
        dst = os.path.join(bdir, "rms_%s_%s.db" % (tag, datetime.now().strftime("%Y%m%d_%H%M")))
        src = sqlite3.connect(DB_FILE)
        dstc = sqlite3.connect(dst)
        with dstc:
            src.backup(dstc)
        dstc.close()
        src.close()
        return dst
    except Exception:
        return None


def _default_printer():
    """Default thermal printer: pos_printers default -> pehla active ->
    Windows ka default driver (jab koi setting hi na ho)."""
    d = db()
    p = d.execute("SELECT * FROM pos_printers WHERE active=1 AND is_default=1 LIMIT 1").fetchone()
    if not p:
        p = d.execute("SELECT * FROM pos_printers WHERE active=1 LIMIT 1").fetchone()
    if p:
        return dict(p)
    try:
        import win32print
        return {"name": win32print.GetDefaultPrinter(), "ip": "", "port": 9100, "dept_id": 0}
    except Exception:
        return None


def _w32(s):
    """32-column thermal line width."""
    return str(s)[:32].ljust(32)


def _kot_text(kot_no, order, items):
    d = db()
    head = "TABLE %s - %s" % (order.get("table_no") or "-", (order.get("waiter") or "-")) \
        if order.get("order_type") == "dinein" else \
        ("%s%s" % ((order.get("order_type") or "").upper(),
                   (" - " + order["customer"]) if order.get("customer") else ""))
    lines = [setting("shop_name", "KARACHI HALEEM").upper(),
             "KITCHEN ORDER TOKEN",
             "KOT #%s   %s" % (kot_no, now_str()),
             _w32(head), "-" * 32]
    n = 0
    for it in items:
        q = it.get("qty", 1)
        n += q
        lines.append("%-4g %-26s" % (q, (it.get("name") or "?")[:26]))
    lines.append("-" * 32)
    lines.append("TOTAL ITEMS: %g" % n)
    return "\n".join(lines) + "\n"


def _bill_text(sale, items):
    shop = setting("shop_name", "KARACHI HALEEM").upper()
    lines = [shop,
             "CUSTOMER BILL",
             "Bill #%s   %s" % (sale["id"], sale["ts"]),
             "Cashier: %s   Type: %s" % (session.get("uname", "-"),
                                         (sale["order_type"] or "").upper()),
             "-" * 32]
    sub = 0.0
    for it in items:
        amt = (it["price"] or 0) * (it["qty"] or 0)
        sub += amt
        lines.append("%-22s" % (it["name"] or "?")[:22])
        lines.append("  %gx %8.0f" % (it["qty"], amt))
    lines.append("-" * 32)
    lines.append("%-22s %8.0f" % ("SUBTOTAL", sub))
    if sale["discount"]:
        lines.append("%-22s %8.0f" % ("DISCOUNT", -sale["discount"]))
    if sale["method"] == "split":
        for sp in db().execute("SELECT method, amount FROM sale_payments WHERE sale_id=?",
                               (sale["id"],)).fetchall():
            lines.append("%-22s %8.0f" % ("PAID " + sp["method"].upper(), sp["amount"]))
    lines.append("%-22s %8.0f" % ("TOTAL", sale["total"]))
    if sale["method"] == "credit":
        lines.append("%-22s %8.0f" % ("KHATA DUE (UDHAAR)", sale["total"]))
    lines.append("=" * 32)
    lines.append(_w32("Thank you! Please visit again"))
    lines.append(_w32("Software by NEXORA TECHNOLOGIES"))
    lines.append(_w32("Sale/License: 0311-1242123"))
    return "\n".join(lines) + "\n"


def _print_kot_by_dept(kot_no, order, items):
    """Category -> department -> department printer routing. Returns result list."""
    d = db()
    catmap = {r["cat"]: r["dept_id"] for r in d.execute(
        "SELECT cat, dept_id FROM cat_dept WHERE dept_id>0").fetchall()}
    prmap = {r["dept_id"]: dict(r) for r in d.execute(
        "SELECT * FROM pos_printers WHERE active=1 AND dept_id>0").fetchall()}
    default = _default_printer()
    groups = {}
    for it in items:
        cat = ""
        if it.get("pid"):
            r = d.execute("SELECT category FROM products WHERE id=?", (it["pid"],)).fetchone()
            cat = r["category"] if r else ""
        groups.setdefault(catmap.get(cat, 0), []).append(it)
    dmap = {r["id"]: r["name"] for r in d.execute("SELECT id, name FROM inv_dept").fetchall()}
    out = []
    for did, its in groups.items():
        p = prmap.get(did) or default
        dn = dmap.get(did, "Unmapped")
        if not p:
            out.append({"dept": dn, "printer": "-", "ok": False,
                        "err": "no printer set", "items": len(its)})
            continue
        ok, msg = _send_text_printer(p["name"], p["ip"], p["port"],
                                     _kot_text(kot_no, order, its))
        out.append({"dept": dn, "printer": p["name"] or (p["ip"] or "-"),
                    "ok": ok, "err": msg, "items": len(its)})
    return out


def _print_bill_to_default(sid):
    d = db()
    sale = d.execute("SELECT * FROM sales WHERE id=?", (sid,)).fetchone()
    if not sale:
        return {"ok": False, "err": "sale not found"}
    items = [dict(x) for x in d.execute(
        "SELECT name, qty, price FROM sale_items WHERE sale_id=?", (sid,)).fetchall()]
    p = _default_printer()
    if not p:
        return {"ok": False, "err": "no printer found (Settings > Printing ya Windows default)"}
    ok, msg = _send_text_printer(p["name"], p["ip"], p["port"],
                                 _bill_text(dict(sale), items))
    return {"ok": ok, "err": msg, "printer": p["name"] or p["ip"]}


def _stock_move(d, pid, delta, reason):
    if pid and delta:
        d.execute("UPDATE products SET stock=stock+? WHERE id=?", (delta, pid))
        d.execute("INSERT INTO movements(ts,product_id,delta,reason,user_id) VALUES(?,?,?,?,?)",
                  (now_str(), pid, delta, reason, session.get("uid")))


@app.route("/purchases")
@login_required("purchases")
def purchases_page():
    d = db()
    rows = d.execute("""SELECT pu.*, sp.name sup, p.name item
                        FROM purchases pu
                        LEFT JOIN suppliers sp ON sp.id=pu.supplier_id
                        LEFT JOIN products p ON p.id=pu.product_id
                        ORDER BY pu.id DESC LIMIT 50""").fetchall()
    sups = [dict(s) for s in d.execute("SELECT * FROM suppliers ORDER BY name").fetchall()]
    prods = [dict(x) for x in d.execute(
        "SELECT id,name,stock FROM products WHERE active=1 ORDER BY name").fetchall()]
    mv = d.execute("""SELECT m.*, p.name FROM movements m LEFT JOIN products p ON p.id=m.product_id
                      ORDER BY m.id DESC LIMIT 30""").fetchall()
    tot = d.execute("SELECT IFNULL(SUM(amount),0) a FROM purchases WHERE ts LIKE ?",
                    (today_start() + "%",)).fetchone()["a"]
    return render_template("purchases.html", rows=[dict(r) for r in rows], sups=sups,
                           prods=prods, mv=[dict(m) for m in mv], tot=tot,
                           uname=session["uname"], active="purchases",
                           shop=setting("shop_name", "Karachi Haleem"))


@app.route("/purchase_add", methods=["POST"])
@login_required("purchases")
def purchase_add():
    f = request.form
    d = db()
    d.execute("""INSERT INTO purchases(ts,supplier_id,product_id,qty,unit_cost,amount,user_id,note)
                 VALUES(?,?,?,?,?,?,?,?)""",
              (now_str(), int(f.get("supplier") or 0) or None,
               int(f.get("product") or 0) or None,
               float(f.get("qty", 0) or 0), float(f.get("unit_cost", 0) or 0),
               float(f.get("amount", 0) or 0) or (float(f.get("qty", 0) or 0) * float(f.get("unit_cost", 0) or 0)),
               session["uid"], f.get("note", "").strip()))
    _stock_move(d, int(f.get("product") or 0) or None, float(f.get("qty", 0) or 0), "Purchase stock-in")
    d.commit()
    flash("Purchase added and stock updated.", "success")
    return redirect(url_for("purchases_page"))


@app.route("/supplier_add", methods=["POST"])
@login_required("purchases")
def supplier_add():
    name = request.form.get("name", "").strip()
    if name:
        d = db()
        d.execute("INSERT INTO suppliers(name,phone) VALUES(?,?)",
                  (name, request.form.get("phone", "").strip()))
        d.commit()
    return redirect(url_for("purchases_page"))


@app.route("/stock_adjust", methods=["POST"])
@login_required("inventory")
def stock_adjust():
    f = request.form
    pid = int(f.get("product") or 0)
    mode = f.get("mode", "set")
    val = float(f.get("val", 0) or 0)
    d = db()
    r = d.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()
    cur = r["stock"] if r else 0
    delta = (val - cur) if mode == "set" else val
    _stock_move(d, pid, delta, f.get("reason", "").strip() or "Adjustment")
    d.commit()
    flash("Stock adjusted (%+g)." % delta, "success")
    return redirect(url_for("purchases_page"))


@app.route("/wastage_add", methods=["POST"])
@login_required("inventory")
def wastage_add():
    f = request.form
    d = db()
    _stock_move(d, int(f.get("product") or 0) or None, -abs(float(f.get("qty", 0) or 0)),
                "Wastage: " + f.get("reason", "").strip())
    d.commit()
    flash("Wastage recorded.", "success")
    return redirect(url_for("purchases_page"))


# ==================== INVENTORY MODULE (NEXORA TECHNOLOGIES) ====================
from openpyxl import Workbook as _xlsxWB
from openpyxl.styles import Font as XFont, PatternFill, Alignment as XAlign, Border as XBorder, Side as XSide

INV_UNITS = ("kg", "g", "ltr", "ml", "pcs", "pack", "box", "bag", "doz", "dabba", "tnk")
INV_KINDS = {"opening": "Opening Stock", "grn": "Purchases (GRN)", "issue": "Department Issue",
             "adjust": "Stock Adjustment", "wastage": "Wastage / Discard", "prod_out": "Recipe Production"}


def inv_ctx(active):
    """har inventory page ka common template context"""
    return dict(uname=session["uname"], active="inventory",
                shop=setting("shop_name", "Karachi Haleem"))


def _fnum(v):
    try:
        return round(float(v), 3)
    except Exception:
        return 0.0


def _inv_stats(d, only_active=True):
    """har item ka in/out/balance/avg/amount/percent - poora module isi par khara hai"""
    q = """SELECT i.*, IFNULL(t.qin,0) qin, IFNULL(t.vin,0) vin,
                  IFNULL(t.qout,0) qout, IFNULL(t.vout,0) vout
           FROM inv_items i
           LEFT JOIN (SELECT item_id, SUM(inqty) qin, SUM(inval) vin,
                             SUM(outqty) qout, SUM(outval) vout
                      FROM inv_trx GROUP BY item_id) t ON t.item_id=i.id"""
    if only_active:
        q += " WHERE i.active=1"
    q += " ORDER BY i.name"
    rows = [dict(r) for r in d.execute(q).fetchall()]
    for r in rows:
        r["bal"] = r["qin"] - r["qout"]
        r["avg"] = (r["vin"] / r["qin"]) if r["qin"] else 0
        r["amt"] = r["bal"] * r["avg"]
    tot = sum(r["amt"] for r in rows)
    for r in rows:
        r["pct"] = (r["amt"] / tot * 100) if tot else 0
    return rows, tot


def _inv_trx(d, kind, item_id, qin, vin, qout, vout, ref="", branch_id=0, dept_id=0, note=""):
    d.execute("""INSERT INTO inv_trx(ts,kind,ref,item_id,inqty,inval,outqty,outval,
                 branch_id,dept_id,note,user_id)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
              (now_str(), kind, ref, item_id, _fnum(qin), _fnum(vin),
               _fnum(qout), _fnum(vout), int(branch_id or 0), int(dept_id or 0),
               (note or "")[:120], session.get("uid", 0)))


def _inv_map(d):
    """active raw-material items ki map - id -> row dict"""
    return {r["id"]: dict(r) for r in
            d.execute("SELECT * FROM inv_items WHERE active=1 ORDER BY name").fetchall()}


def _inv_opts(d):
    return dict(
        branches=[dict(r) for r in d.execute("SELECT * FROM inv_branch ORDER BY name").fetchall()],
        depts=[dict(r) for r in d.execute("SELECT * FROM inv_dept ORDER BY name").fetchall()],
        cats=[dict(r) for r in d.execute("SELECT * FROM inv_cat ORDER BY name").fetchall()],
        subcats=[dict(r) for r in d.execute("SELECT * FROM inv_subcat ORDER BY name").fetchall()],
        items=[dict(r) for r in d.execute("SELECT * FROM inv_items WHERE active=1 ORDER BY name").fetchall()])


def _item_avg(d, iid):
    r = d.execute("SELECT SUM(inqty) q, SUM(inval) v FROM inv_trx WHERE item_id=?",
                  (iid,)).fetchone()
    if r and r["q"]:
        return r["v"] / r["q"]
    return 0.0


def _inv_food_cost(d, days=30):
    """recipe-linked dishes ka material cost vs revenue"""
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    sold = d.execute("""SELECT si.product_id, SUM(si.qty) q, SUM(si.qty*si.price) rev
                        FROM sale_items si JOIN sales s ON s.id=si.sale_id
                        WHERE s.ts>=? AND s.refunded=0 GROUP BY si.product_id""",
                     (since,)).fetchall()
    recmap = {}
    for r in d.execute("""SELECT r.product_id, IFNULL(r.outq,1) oq, SUM(IFNULL(ln.val,0)) c,
                          r.price, r.name, r.id
                          FROM inv_recipe r JOIN inv_recipe_ln ln ON ln.rec_id=r.id
                          WHERE r.active=1 AND r.product_id>0 GROUP BY r.id""").fetchall():
        recmap[r["product_id"]] = r
    rev = mat = 0
    for r in sold:
        rev += r["rev"] or 0
        if r["product_id"] in recmap:
            rr = recmap[r["product_id"]]
            mat += (rr["c"] / rr["oq"]) * (r["q"] or 0)
    mw = d.execute("SELECT IFNULL(SUM(outval),0) a FROM inv_trx WHERE kind='wastage' "
                   "AND substr(ts,1,7)=?", (datetime.now().strftime("%Y-%m"),)).fetchone()["a"]
    mg = d.execute("SELECT IFNULL(SUM(inval),0) a FROM inv_trx WHERE kind='grn' "
                   "AND substr(ts,1,7)=?", (datetime.now().strftime("%Y-%m"),)).fetchone()["a"]
    return dict(days=days, revenue=rev, material=mat,
                pct=(mat / rev * 100 if rev else 0),
                wastage=mw, wastage_pct=(mw / rev * 100 if rev else 0), purchases=mg)


def _u():
    return session.get("uid", 0)


# ---------------- inventory dashboard ----------------
@app.route("/inventory")
@login_required("inventory")
def inventory():
    d = db()
    st, val = _inv_stats(d)
    posted = setting("inv_opening_posted", "")
    month = today_start()[:7]
    tin = d.execute("SELECT IFNULL(SUM(inval),0) a FROM inv_trx WHERE kind='grn' AND substr(ts,1,7)=?",
                    (month,)).fetchone()["a"]
    tout = d.execute("SELECT IFNULL(SUM(outval),0) a FROM inv_trx WHERE kind IN ('issue','wastage','prod_out') AND substr(ts,1,7)=?",
                     (month,)).fetchone()["a"]
    wast_m = d.execute("SELECT IFNULL(SUM(outval),0) a FROM inv_trx WHERE kind='wastage' AND substr(ts,1,7)=?",
                       (month,)).fetchone()["a"]
    low = [r for r in st if r["minqty"] and r["bal"] <= r["minqty"]]
    recs = d.execute("SELECT COUNT(*) n FROM inv_recipe WHERE active=1").fetchone()["n"]
    # last 6 grn + last 6 issue quick view
    grn = [dict(r) for r in d.execute(
        """SELECT g.*, IFNULL(SUM(gl.amount),0) tot, COUNT(gl.id) nln
           FROM inv_grn g LEFT JOIN inv_grn_ln gl ON gl.grn_id=g.id
           GROUP BY g.id ORDER BY g.id DESC LIMIT 6""").fetchall()]
    iss = [dict(r) for r in d.execute(
        """SELECT s.*, IFNULL(SUM(sl.val),0) tot
           FROM inv_issue s LEFT JOIN inv_issue_ln sl ON sl.iss_id=s.id
           GROUP BY s.id ORDER BY s.id DESC LIMIT 6""").fetchall()]
    fc = _inv_food_cost(d)
    return render_template("inv_dash.html", st=st, val=val, posted=posted, tin=tin,
                           tout=tout, wast_m=wast_m, low=low, recs=recs,
                           grn=grn, iss=iss, fc=fc,
                           **inv_ctx("inventory"))


# ---------------- settings: branch / department / category / subcategory ----------------
@app.route("/inv/settings", methods=["GET"])
@login_required("inventory")
def inv_settings():
    d = db()
    return render_template("inv_settings.html", opts=_inv_opts(d), **inv_ctx("inv_settings"))


@app.route("/inv/settings/add", methods=["POST"])
@login_required("inventory")
def inv_settings_add():
    f, d = request.form, db()
    kind, name = f.get("kind", ""), f.get("name", "").strip()
    if name and kind in ("branch", "dept", "cat", "subcat"):
        if kind == "branch":
            d.execute("INSERT OR IGNORE INTO inv_branch(name) VALUES(?)", (name,))
        elif kind == "dept":
            d.execute("INSERT INTO inv_dept(name,branch_id) VALUES(?,?)",
                      (name, int(f.get("branch_id") or 0) or None))
        elif kind == "cat":
            d.execute("INSERT OR IGNORE INTO inv_cat(name) VALUES(?)", (name,))
        else:
            d.execute("INSERT INTO inv_subcat(cat_id,name) VALUES(?,?)",
                      (int(f.get("cat_id") or 0) or None, name))
        d.commit()
        flash("New entry added: %s" % name, "success")
    return redirect(url_for("inv_settings"))


@app.route("/inv/settings/del/<kind>/<int:iid>")
@login_required("inventory")
def inv_settings_del(kind, iid):
    d = db()
    tab = {"branch": "inv_branch", "dept": "inv_dept",
           "cat": "inv_cat", "subcat": "inv_subcat"}.get(kind)
    if tab:
        d.execute("DELETE FROM %s WHERE id=?" % tab, (iid,))
        d.commit()
        flash("Entry deleted.", "success")
    return redirect(url_for("inv_settings"))


# ---------------- raw material master ----------------
@app.route("/inv/items", methods=["GET", "POST"])
@login_required("inventory")
def inv_items():
    d = db()
    if request.method == "POST":
        f = request.form
        iid = int(f.get("id") or 0)
        name = f.get("name", "").strip()
        if name:
            vals = (f.get("code", "").strip(), name,
                    int(f.get("cat_id") or 0) or None,
                    int(f.get("subcat_id") or 0) or None,
                    int(f.get("branch_id") or 0) or None,
                    int(f.get("dept_id") or 0) or None,
                    f.get("pu") or "kg", _fnum(f.get("pf", 1)) or 1,
                    f.get("iu") or "kg", _fnum(f.get("ifac", 1)) or 1,
                    f.get("ru") or "kg", _fnum(f.get("rfac", 1)) or 1,
                    _fnum(f.get("minqty", 0)), iid)
            if iid:
                d.execute("""UPDATE inv_items SET code=?,name=?,cat_id=?,subcat_id=?,
                             branch_id=?,dept_id=?,pu=?,pf=?,iu=?,ifac=?,ru=?,rfac=?,
                             minqty=? WHERE id=?""", vals)
                flash("Item updated.", "success")
            else:
                d.execute("""INSERT INTO inv_items(code,name,cat_id,subcat_id,branch_id,
                             dept_id,pu,pf,iu,ifac,ru,rfac,minqty)
                             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""", vals[:-1])
                flash("New raw material added.", "success")
            d.commit()
        return redirect(url_for("inv_items"))
    q = request.args.get("q", "").strip()
    st, val = _inv_stats(d)
    rows = [dict(r) for r in st]
    if q:
        rows = [r for r in rows if q.lower() in (r["name"] or "").lower()
                or q.lower() in (r["code"] or "").lower()]
    opts = _inv_opts(d)
    cmap = {c["id"]: c["name"] for c in opts["cats"]}
    scmap = {c["id"]: c["name"] for c in opts["subcats"]}
    for r in rows:
        r["cat"] = cmap.get(r["cat_id"], "")
        r["subcat"] = scmap.get(r["subcat_id"], "")
    return render_template("inv_items.html", rows=rows, q=q, opts=opts,
                           units=INV_UNITS, **inv_ctx("inv_items"))


@app.route("/inv/items/del/<int:iid>")
@login_required("inventory")
def inv_items_del(iid):
    d = db()
    d.execute("UPDATE inv_items SET active=0 WHERE id=?", (iid,))
    d.commit()
    flash("Item deactivated.", "success")
    return redirect(url_for("inv_items"))


# ---------------- one-time opening data (save draft -> post + lock) ----------------
@app.route("/inv/opening", methods=["GET", "POST"])
@login_required("inventory")
def inv_opening():
    d = db()
    posted = setting("inv_opening_posted", "")
    st, val = _inv_stats(d)
    if request.method == "POST" and not posted:
        act = request.form.get("action", "save")
        for key, v in request.form.items():
            if key.startswith("oq_"):
                iid = int(key[3:])
                oq = _fnum(v)
                oc = _fnum(request.form.get("oc_%d" % iid, 0))
                d.execute("UPDATE inv_items SET opqty=?,opcost=? WHERE id=?",
                          (oq, oc, iid))
        d.commit()
        if act == "post":
            for key, v in request.form.items():
                if not key.startswith("oq_"):
                    continue
                iid = int(key[3:])
                row = d.execute("SELECT opqty,opcost FROM inv_items WHERE id=?",
                                (iid,)).fetchone()
                d.execute("DELETE FROM inv_trx WHERE item_id=? AND kind='opening'", (iid,))
                if row and row["opqty"]:
                    _inv_trx(d, "opening", iid, row["opqty"],
                             row["opqty"] * row["opcost"], 0, 0, ref="OPENING",
                             note="Opening data (one-time)")
            d.commit()
            d.execute("INSERT OR REPLACE INTO settings(key,val) VALUES('inv_opening_posted',?)",
                      (now_str(),))
            d.commit()
            flash("Opening data posted - it is now locked.", "success")
            return redirect(url_for("inv_opening"))
        flash("Opening data saved (draft).", "success")
        return redirect(url_for("inv_opening"))
    st, val = _inv_stats(d)
    return render_template("inv_opening.html", rows=st, posted=posted, val=val,
                           **inv_ctx("inv_opening"))


# ---------------- purchasing: GRN ----------------
@app.route("/inv/grn")
@login_required("inventory")
def inv_grn():
    d = db()
    rows = [dict(r) for r in d.execute(
        """SELECT g.*, sp.name sname FROM inv_grn g
           LEFT JOIN suppliers sp ON sp.id=g.supplier_id
           ORDER BY g.id DESC LIMIT 100""").fetchall()]
    for r in rows:
        r["tot"] = d.execute("SELECT IFNULL(SUM(amount),0) a FROM inv_grn_ln WHERE grn_id=?",
                             (r["id"],)).fetchone()["a"]
        r["nln"] = d.execute("SELECT COUNT(*) n FROM inv_grn_ln WHERE grn_id=?",
                             (r["id"],)).fetchone()["n"]
    opts = _inv_opts(d)
    if not d.execute("SELECT 1 FROM suppliers LIMIT 1").fetchone():
        pass
    sups = [dict(s) for s in d.execute("SELECT * FROM suppliers ORDER BY name").fetchall()]
    return render_template("inv_grn.html", rows=rows, opts=opts, sups=sups,
                           **inv_ctx("inv_grn"))


@app.route("/inv/grn/create", methods=["POST"])
@login_required("inventory")
def inv_grn_create():
    d = db()
    f = request.form
    im = _inv_map(d)
    total = 0.0
    lines = []
    for key, v in f.items():
        if key.startswith("gq_"):
            iid = int(key[3:])
            pqty = _fnum(v)
            if not pqty or iid not in im:
                continue
            it = im[iid]
            cost = _fnum(f.get("gc_%d" % iid, 0))
            bqty = pqty * (it["pf"] or 1)
            amt = pqty * cost
            total += amt
            lines.append((iid, pqty, it["pu"], it["pf"], bqty, cost, amt))
    if lines:
        gno = "GRN-" + datetime.now().strftime("%y%m%d%H%M")
        cur = d.execute("""INSERT INTO inv_grn(ts,grn,supplier_id,inv_no,branch_id,dept_id,
                           total,note,user_id) VALUES(?,?,?,?,?,?,?,?,?)""",
                        (now_str(), gno, int(f.get("supplier") or 0) or None,
                         f.get("invno", "").strip(),
                         int(f.get("branch_id") or 0) or None,
                         int(f.get("dept_id") or 0) or None,
                         total, f.get("note", "").strip(), _u()))
        gid = cur.lastrowid
        for line in lines:
            d.execute("""INSERT INTO inv_grn_ln(grn_id,item_id,pqty,pu,pf,bqty,cost,amount)
                         VALUES(?,?,?,?,?,?,?,?)""", (gid,) + line)
            _inv_trx(d, "grn", line[0], line[4], line[6], 0, 0,
                     ref=gno, branch_id=int(f.get("branch_id") or 0),
                     dept_id=int(f.get("dept_id") or 0),
                     note="GRN in: %s x %g %s" % (line[1], line[4], line[2]))
        d.commit()
        flash("GRN %s posted - stock increased." % gno, "success")
    else:
        flash("No item lines found.", "warning")
    return redirect(url_for("inv_grn"))


@app.route("/inv/grn/del/<int:gid>")
@login_required("inventory")
def inv_grn_del(gid):
    d = db()
    g = d.execute("SELECT grn FROM inv_grn WHERE id=?", (gid,)).fetchone()
    if g:
        d.execute("DELETE FROM inv_trx WHERE kind='grn' AND ref=?", (g["grn"],))
        d.execute("DELETE FROM inv_grn_ln WHERE grn_id=?", (gid,))
        d.execute("DELETE FROM inv_grn WHERE id=?", (gid,))
        d.commit()
        flash("GRN deleted (its stock entries were removed too).", "success")
    return redirect(url_for("inv_grn"))


@app.route("/inv/grn/edit/<int:gid>", methods=["POST"])
@login_required("inventory")
def inv_grn_edit(gid):
    d = db()
    if d.execute("SELECT id FROM inv_grn WHERE id=?", (gid,)).fetchone():
        f = request.form
        d.execute("""UPDATE inv_grn SET supplier_id=?, inv_no=?, branch_id=?, dept_id=?, note=?
                     WHERE id=?""",
                  (int(f.get("supplier") or 0) or None, f.get("invno", "").strip(),
                   int(f.get("branch_id") or 0) or None, int(f.get("dept_id") or 0) or None,
                   f.get("note", "").strip(), gid))
        d.commit()
        flash("GRN header updated.", "success")
    return redirect(url_for("inv_grn"))


@app.route("/inv/issue/edit/<int:iid>", methods=["POST"])
@login_required("inventory")
def inv_issue_edit(iid):
    d = db()
    if d.execute("SELECT id FROM inv_issue WHERE id=?", (iid,)).fetchone():
        f = request.form
        d.execute("UPDATE inv_issue SET dept_id=?, towho=?, note=? WHERE id=?",
                  (int(f.get("dept_id") or 0) or None, f.get("towho", "").strip(),
                   f.get("note", "").strip(), iid))
        d.commit()
        flash("Issue header updated.", "success")
    return redirect(url_for("inv_issue"))


@app.route("/inv/issue/del/<int:iid>")
@login_required("inventory")
def inv_issue_del(iid):
    d = db()
    s = d.execute("SELECT ref FROM inv_issue WHERE id=?", (iid,)).fetchone()
    if s:
        d.execute("DELETE FROM inv_trx WHERE kind='issue' AND ref=?", (s["ref"],))
        d.execute("DELETE FROM inv_issue_ln WHERE iss_id=?", (iid,))
        d.execute("DELETE FROM inv_issue WHERE id=?", (iid,))
        d.commit()
        flash("Issue deleted (its stock entries were removed too).", "success")
    return redirect(url_for("inv_issue"))


@app.route("/inv/adjust/edit/<int:aid>", methods=["POST"])
@login_required("inventory")
def inv_adjust_edit(aid):
    d = db()
    if d.execute("SELECT id FROM inv_adjust WHERE id=?", (aid,)).fetchone():
        d.execute("UPDATE inv_adjust SET note=? WHERE id=?",
                  (request.form.get("note", "").strip(), aid))
        d.commit()
        flash("Adjustment note updated.", "success")
    return redirect(url_for("inv_adjust"))


@app.route("/inv/adjust/del/<int:aid>")
@login_required("inventory")
def inv_adjust_del(aid):
    d = db()
    a = d.execute("SELECT ref FROM inv_adjust WHERE id=?", (aid,)).fetchone()
    if a:
        d.execute("DELETE FROM inv_trx WHERE kind='adjust' AND ref=?", (a["ref"],))
        d.execute("DELETE FROM inv_adjust_ln WHERE adj_id=?", (aid,))
        d.execute("DELETE FROM inv_adjust WHERE id=?", (aid,))
        d.commit()
        flash("Adjustment deleted (its stock entries were removed too).", "success")
    return redirect(url_for("inv_adjust"))


@app.route("/inv/wastage/edit/<int:wid>", methods=["POST"])
@login_required("inventory")
def inv_wastage_edit(wid):
    d = db()
    if d.execute("SELECT id FROM inv_wastage WHERE id=?", (wid,)).fetchone():
        f = request.form
        d.execute("UPDATE inv_wastage SET rtype=?, note=? WHERE id=?",
                  (f.get("rtype", "damage").strip(), f.get("note", "").strip(), wid))
        d.commit()
        flash("Wastage entry updated.", "success")
    return redirect(url_for("inv_wastage"))


@app.route("/inv/wastage/del/<int:wid>")
@login_required("inventory")
def inv_wastage_del(wid):
    d = db()
    w = d.execute("SELECT ref FROM inv_wastage WHERE id=?", (wid,)).fetchone()
    if w:
        d.execute("DELETE FROM inv_trx WHERE kind='wastage' AND ref=?", (w["ref"],))
        d.execute("DELETE FROM inv_wastage_ln WHERE was_id=?", (wid,))
        d.execute("DELETE FROM inv_wastage WHERE id=?", (wid,))
        d.commit()
        flash("Wastage deleted (its stock entries were restored).", "success")
    return redirect(url_for("inv_wastage"))


# ---------------- stock issue to department ----------------
@app.route("/inv/issue", methods=["GET", "POST"])
@login_required("inventory")
def inv_issue():
    d = db()
    if request.method == "POST":
        f = request.form
        im = _inv_map(d)
        lines = []
        total = 0.0
        for key, v in f.items():
            if key.startswith("iq_"):
                iid = int(key[3:])
                iq = _fnum(v)
                if not iq or iid not in im:
                    continue
                it = im[iid]
                bqty = iq * (it["ifac"] or 1)
                avg = _item_avg(d, iid)
                val = bqty * avg
                total += val
                lines.append((iid, iq, it["iu"], bqty, avg, val))
        if lines:
            ref = "ISS-" + datetime.now().strftime("%y%m%d%H%M")
            cur = d.execute("""INSERT INTO inv_issue(ts,ref,dept_id,towho,note,total,user_id)
                               VALUES(?,?,?,?,?,?,?)""",
                            (now_str(), ref, int(f.get("dept_id") or 0) or None,
                             f.get("towho", "").strip(), f.get("note", "").strip(),
                             total, _u()))
            iss_id = cur.lastrowid
            for line in lines:
                d.execute("""INSERT INTO inv_issue_ln(iss_id,item_id,iqty,iu,bqty,avg,val)
                             VALUES(?,?,?,?,?,?,?)""", (iss_id,) + line)
                _inv_trx(d, "issue", line[0], 0, 0, line[3], line[5],
                         ref=ref, dept_id=int(f.get("dept_id") or 0),
                         note="Issue: %g %s" % (line[1], line[2]))
            d.commit()
            flash("Stock issue posted.", "success")
        else:
            flash("No issue lines found.", "warning")
        return redirect(url_for("inv_issue"))
    rows = [dict(r) for r in d.execute(
        """SELECT s.*, dp.name dname FROM inv_issue s
           LEFT JOIN inv_dept dp ON dp.id=s.dept_id
           ORDER BY s.id DESC LIMIT 80""").fetchall()]
    for r in rows:
        r["tot"] = d.execute("SELECT IFNULL(SUM(val),0) a FROM inv_issue_ln WHERE iss_id=?",
                             (r["id"],)).fetchone()["a"]
    opts = _inv_opts(d)
    st, _ = _inv_stats(d)
    return render_template("inv_issue.html", rows=rows, opts=opts, st=st,
                           **inv_ctx("inv_issue"))


# ---------------- stock adjustment (physical count) ----------------
@app.route("/inv/adjust", methods=["GET", "POST"])
@login_required("inventory")
def inv_adjust():
    d = db()
    if request.method == "POST":
        f = request.form
        im = _inv_map(d)
        stats, _tmp = _inv_stats(d)
        sysmap = {r["id"]: (r["bal"], r["amt"]) for r in stats}
        lines = []
        total = 0.0
        for key, v in f.items():
            if key.startswith("pq_"):
                iid = int(key[3:])
                phys = _fnum(v)
                if not phys or iid not in im:
                    continue
                it = im[iid]
                sysq = sysmap.get(iid, (0.0, 0.0))[0]
                delta = phys - sysq
                if not delta:
                    continue
                avg = _item_avg(d, iid)
                val = abs(delta) * avg
                total += val
                lines.append((iid, sysq, phys, delta, avg, val))
        if lines:
            ref = "ADJ-" + datetime.now().strftime("%y%m%d%H%M")
            cur = d.execute("""INSERT INTO inv_adjust(ts,ref,note,total,user_id)
                               VALUES(?,?,?,?,?)""",
                            (now_str(), ref, f.get("note", "").strip(), total, _u()))
            adj_id = cur.lastrowid
            for line in lines:
                d.execute("""INSERT INTO inv_adjust_ln(adj_id,item_id,sysq,physq,delta,avg,val)
                             VALUES(?,?,?,?,?,?,?)""", (adj_id,) + line)
                if line[3] > 0:
                    _inv_trx(d, "adjust", line[0], abs(line[3]), line[5], 0, 0,
                             ref=ref, note="Adjust +")
                else:
                    _inv_trx(d, "adjust", line[0], 0, 0, abs(line[3]), line[5],
                             ref=ref, note="Adjust -")
            d.commit()
            flash("Stock adjustment posted.", "success")
        else:
            flash("No adjustment lines found (all zero?).", "warning")
        return redirect(url_for("inv_adjust"))
    rows = [dict(r) for r in d.execute(
        "SELECT a.*, IFNULL((SELECT SUM(val) FROM inv_adjust_ln WHERE adj_id=a.id),0) tot "
        "FROM inv_adjust a ORDER BY a.id DESC LIMIT 60").fetchall()]
    st, _ = _inv_stats(d)
    return render_template("inv_adjust.html", rows=rows, st=st, opts=_inv_opts(d),
                           **inv_ctx("inv_adjust"))


# ---------------- wastage / discard ----------------
@app.route("/inv/wastage", methods=["GET", "POST"])
@login_required("inventory")
def inv_wastage():
    d = db()
    if request.method == "POST":
        f = request.form
        im = _inv_map(d)
        lines = []
        total = 0.0
        for key, v in f.items():
            if key.startswith("wq_"):
                iid = int(key[3:])
                wq = _fnum(v)
                if not wq or iid not in im:
                    continue
                it = im[iid]
                bqty = wq * (it["ifac"] or 1)
                avg = _item_avg(d, iid)
                val = bqty * avg
                total += val
                lines.append((iid, wq, it["iu"], bqty, avg, val))
        if lines:
            ref = "WAS-" + datetime.now().strftime("%y%m%d%H%M")
            rtype = f.get("rtype", "damage")
            cur = d.execute("""INSERT INTO inv_wastage(ts,ref,rtype,note,total,user_id)
                               VALUES(?,?,?,?,?,?)""",
                            (now_str(), ref, rtype, f.get("note", "").strip(),
                             total, _u()))
            wid = cur.lastrowid
            for line in lines:
                d.execute("""INSERT INTO inv_wastage_ln(was_id,item_id,wqty,wu,bqty,avg,val)
                             VALUES(?,?,?,?,?,?,?)""", (wid,) + line)
                _inv_trx(d, "wastage", line[0], 0, 0, line[3], line[5],
                         ref=ref, note="Wastage/%s: %g %s" % (rtype, line[1], line[2]))
            d.commit()
            flash("Wastage posted - deducted from stock.", "success")
        else:
            flash("No wastage lines found.", "warning")
        return redirect(url_for("inv_wastage"))
    rows = [dict(r) for r in d.execute(
        """SELECT w.*, IFNULL(SUM(wl.val),0) tot FROM inv_wastage w
           LEFT JOIN inv_wastage_ln wl ON wl.was_id=w.id
           GROUP BY w.id ORDER BY w.id DESC LIMIT 80""").fetchall()]
    st, _ = _inv_stats(d)
    opts = _inv_opts(d)
    return render_template("inv_wastage.html", rows=rows, st=st, opts=opts,
                           **inv_ctx("inv_wastage"))


# ---------------- recipe management ----------------
@app.route("/inv/recipes", methods=["GET", "POST"])
@login_required("inventory")
def inv_recipes():
    d = db()
    if request.method == "POST":
        f = request.form
        name = f.get("name", "").strip()
        if not name:
            flash("Recipe name is required.", "warning")
            return redirect(url_for("inv_recipes"))
        im = _inv_map(d)
        cur = d.execute("""INSERT INTO inv_recipe(name,product_id,outq,ou,price,active)
                           VALUES(?,?,?,?,?,1)""",
                        (name, int(f.get("product_id") or 0) or None,
                         _fnum(f.get("outq", 1) or 1) or 1, f.get("ou") or "portion",
                         _fnum(f.get("price", 0))))
        rid = cur.lastrowid
        for key, v in f.items():
            if key.startswith("rq_"):
                iid = int(key[3:])
                rq = _fnum(v)
                if not rq or iid not in im:
                    continue
                it = im[iid]
                bqty = rq * (it["rfac"] or 1)
                avg = _item_avg(d, iid)
                d.execute("""INSERT INTO inv_recipe_ln(rec_id,item_id,rqty,ru,bqty,avg,val)
                             VALUES(?,?,?,?,?,?,?)""",
                          (rid, iid, rq, it["ru"], bqty, avg, bqty * avg))
        d.commit()
        flash("Recipe saved.", "success")
        return redirect(url_for("inv_recipes"))
    rows = [dict(r) for r in d.execute(
        """SELECT r.*, p.name pname FROM inv_recipe r
           LEFT JOIN products p ON p.id=r.product_id
           WHERE r.active=1 ORDER BY r.name""").fetchall()]
    for r in rows:
        r["cost"] = d.execute("SELECT IFNULL(SUM(val),0) a FROM inv_recipe_ln WHERE rec_id=?",
                              (r["id"],)).fetchone()["a"]
        r["cpp"] = r["cost"] / (r["outq"] or 1)
        r["gp"] = ((r["price"] - r["cpp"]) / r["price"] * 100) if r["price"] else 0
        r["nln"] = d.execute("SELECT COUNT(*) n FROM inv_recipe_ln WHERE rec_id=?",
                             (r["id"],)).fetchone()["n"]
    prods = [dict(x) for x in d.execute(
        "SELECT id,name,sell_price FROM products WHERE active=1 ORDER BY name").fetchall()]
    opts = _inv_opts(d)
    st, _ = _inv_stats(d)
    return render_template("inv_recipes.html", rows=rows, opts=opts, st=st, prods=prods,
                           **inv_ctx("inv_recipes"))


@app.route("/inv/recipes/del/<int:rid>")
@login_required("inventory")
def inv_recipes_del(rid):
    d = db()
    d.execute("UPDATE inv_recipe SET active=0 WHERE id=?", (rid,))
    d.commit()
    flash("Recipe deleted.", "success")
    return redirect(url_for("inv_recipes"))


@app.route("/inv/recipes/view/<int:rid>")
@login_required("inventory")
def inv_recipes_view(rid):
    d = db()
    r = d.execute("""SELECT r.*, p.name pname FROM inv_recipe r
                     LEFT JOIN products p ON p.id=r.product_id WHERE r.id=?""", (rid,)).fetchone()
    if not r:
        return redirect(url_for("inv_recipes"))
    lines = [dict(l) for l in d.execute(
        """SELECT l.*, i.name iname, i.ru iru FROM inv_recipe_ln l
           JOIN inv_items i ON i.id=l.item_id WHERE l.rec_id=?""", (rid,)).fetchall()]
    im = inv_ctx("inv_recipes")
    return render_template("inv_recipe_view.html", r=dict(r), lines=lines,
                           opts=_inv_opts(d), **im)


# ---------------- production cycle (recipe -> material issue + product in) ----------------
@app.route("/inv/production", methods=["GET", "POST"])
@login_required("inventory")
def inv_production():
    d = db()
    if request.method == "POST":
        f = request.form
        rid = int(f.get("recipe_id") or 0)
        serve = _fnum(f.get("serve", 0))
        rec = d.execute("SELECT * FROM inv_recipe WHERE id=?", (rid,)).fetchone()
        if rec and serve:
            outq = rec["outq"] or 1
            lines = [dict(x) for x in d.execute(
                """SELECT l.*, i.name iname, i.pu, i.pf FROM inv_recipe_ln l
                   JOIN inv_items i ON i.id=l.item_id WHERE l.rec_id=?""", (rid,)).fetchall()]
            total = 0.0
            for ln in lines:
                use = ln["bqty"] * serve / outq      # base units consume
                avg = _item_avg(d, ln["item_id"])
                val = use * avg
                total += val
                _inv_trx(d, "prod_out", ln["item_id"], 0, 0, use, val,
                         ref="PROD-%s" % rec["name"][:18],
                         note="Recipe production: %g servings" % serve)
            # finished product me stock in (POS products)
            if rec["product_id"]:
                _stock_move(d, rec["product_id"], serve, "Recipe production in: %s" % rec["name"])
            d.commit()
            flash("Production posted - raw material reduced, product stock increased.", "success")
        else:
            flash("Recipe and servings are both required.", "warning")
        return redirect(url_for("inv_production"))
    recs = [dict(r) for r in d.execute(
        """SELECT r.*, p.name pname FROM inv_recipe r
           LEFT JOIN products p ON p.id=r.product_id
           WHERE r.active=1 ORDER BY r.name""").fetchall()]
    for r in recs:
        r["cost"] = d.execute("SELECT IFNULL(SUM(val),0) a FROM inv_recipe_ln WHERE rec_id=?",
                              (r["id"],)).fetchone()["a"]
        lines = d.execute("SELECT * FROM inv_recipe_ln WHERE rec_id=?", (r["id"],)).fetchall()
        r["nln"] = len(lines)
        lines2 = d.execute("""SELECT l.bqty, (IFNULL(t.qin,0) - IFNULL(t.qout,0)) bal
                               FROM inv_recipe_ln l JOIN inv_items i ON i.id=l.item_id
                               LEFT JOIN (SELECT item_id, SUM(inqty) qin, SUM(outqty) qout
                                          FROM inv_trx GROUP BY item_id) t
                                        ON t.item_id=i.id
                               WHERE l.rec_id=?""", (r["id"],)).fetchall()
        cans = None
        for ln in lines2:
            if ln["bqty"]:
                c = (ln["bal"] or 0) / ln["bqty"]
                cans = c if cans is None else min(cans, c)
        r["cans"] = int(cans) if cans is not None else None
    hist = [dict(x) for x in d.execute(
        """SELECT ts, ref, note, SUM(outval) tot FROM inv_trx WHERE kind='prod_out'
           GROUP BY ts, ref, note ORDER BY id DESC LIMIT 25""").fetchall()]
    opts = _inv_opts(d)
    return render_template("inv_production.html", recs=recs, hist=hist, opts=opts,
                           **inv_ctx("inv_production"))


@app.route("/inv/prod/del")
@login_required("inventory")
def inv_prod_del():
    """Ek production run delete: uske material trx hatate hain, product stock reverse hota hai."""
    d = db()
    ts = request.args.get("ts", "")
    ref = request.args.get("ref", "")
    note = request.args.get("note", "")
    if ts and ref:
        rows = d.execute("SELECT id FROM inv_trx WHERE kind='prod_out' AND ts=? AND ref=? AND note=?",
                         (ts, ref, note)).fetchall()
        if rows:
            m = re.search(r":\s*([0-9.]+)\s*servings", note or "")
            serve = float(m.group(1)) if m else 0.0
            rec = d.execute("SELECT product_id FROM inv_recipe WHERE substr(name,1,18)=?",
                            (ref.replace("PROD-", ""),)).fetchone()
            if rec and rec["product_id"] and serve:
                _stock_move(d, rec["product_id"], -serve, "Production delete reversal: %s" % ref)
            d.execute("DELETE FROM inv_trx WHERE kind='prod_out' AND ts=? AND ref=? AND note=?",
                      (ts, ref, note))
            d.commit()
            flash("Production entry deleted (stock entries were reversed).", "success")
        else:
            flash("Production entry not found.", "warning")
    return redirect(url_for("inv_production"))


# ---------------- all-in-one ledger ----------------
@app.route("/inv/ledger")
@login_required("inventory")
def inv_ledger():
    d = db()
    q = request.args.get("q", "").strip()
    cat = int(request.args.get("cat", 0) or 0)
    dept = int(request.args.get("dept", 0) or 0)
    rows, tot = _inv_stats(d)
    opts = _inv_opts(d)
    cmap = {c["id"]: c["name"] for c in opts["cats"]}
    dmap = {c["id"]: c["name"] for c in opts["depts"]}
    slist = []
    for r in rows:
        r["cat"] = cmap.get(r["cat_id"], "")
        r["dept"] = dmap.get(r["dept_id"], "")
        if q and q.lower() not in (r["name"] or "").lower() and q.lower() not in (r["code"] or "").lower():
            continue
        if cat and r["cat_id"] != cat:
            continue
        if dept and r["dept_id"] != dept:
            continue
        slist.append(r)
    tot = sum(r["amt"] for r in slist) or 1
    for r in slist:
        r["pct"] = r["amt"] / tot * 100
    tin = sum(r["vin"] for r in slist)
    tout = sum(r["vout"] for r in slist)
    qin = sum(r["qin"] for r in slist)
    qout = sum(r["qout"] for r in slist)
    return render_template("inv_ledger.html", rows=slist, tot=tot, tin=tin, tout=tout,
                           qin=qin, qout=qout, q=q, cat=cat, dept=dept, opts=opts,
                           **inv_ctx("inv_ledger"))


# ---------------- reports + export (Excel me openpyxl, PDF me Edge) ----------------
def _inv_report_data(d, kind, f, t, item_id, cat_id, dept_id):
    """(title, headers, rows) - har report kind ka data filter ke sath"""
    if t < f:
        f, t = t, f
    w = " substr(ts,1,10) BETWEEN ? AND ? "
    args = [f, t]
    im = {r["id"]: r["name"] for r in d.execute("SELECT id,name FROM inv_items").fetchall()}
    dmap = {r["id"]: r["name"] for r in d.execute("SELECT id,name FROM inv_dept").fetchall()}
    if kind == "stock":
        rows, tot = _inv_stats(d)
        out = []
        for r in rows:
            if item_id and r["id"] != item_id:
                continue
            if cat_id and r["cat_id"] != cat_id:
                continue
            out.append([r["code"], r["name"], r["pu"], r["qin"], r["vin"], r["qout"],
                        r["vout"], r["bal"], round(r["avg"], 2), r["amt"], round(r["pct"], 1)])
        return "Stock Summary (Balance/Amount/Percent)", \
            ["Code", "Item", "Unit", "In Qty", "In Value", "Out Qty", "Out Value",
             "Balance", "Avg Cost", "Amount", "Percent %"], out
    if kind == "wast_cat":
        rows2 = [dict(r) for r in d.execute(
            """SELECT IFNULL(ic.name,'-') cat, SUM(l.bqty) q, SUM(l.val) v
               FROM inv_wastage_ln l JOIN inv_wastage g ON g.id=l.was_id
               JOIN inv_items i ON i.id=l.item_id
               LEFT JOIN inv_cat ic ON ic.id=i.cat_id
               WHERE""" + w + " GROUP BY i.cat_id ORDER BY v DESC", args).fetchall()]
        out = [[r["cat"], round(r["q"] or 0, 2), round(r["v"] or 0, 2)] for r in rows2]
        return "Wastage by Category (kitna zaya, kis category me)", \
            ["Category", "Wasted Qty", "Value Rs"], out
    if kind == "trx":
        args2 = list(args)
        sql = "SELECT * FROM inv_trx WHERE " + w
        if item_id:
            sql += " AND item_id=? "
            args2.append(item_id)
        sql += " ORDER BY id DESC LIMIT 4000"
        rows = [dict(r) for r in d.execute(sql, args2).fetchall()]
        out = []
        for r in rows:
            out.append([r["ts"], INV_KINDS.get(r["kind"], r["kind"]), r["ref"],
                        im.get(r["item_id"], "-"),
                        r["inqty"] or "", r["inval"] or "", r["outqty"] or "",
                        r["outval"] or "", r["note"]])
        return "All Transactions", ["Time", "Kind", "Ref", "Item", "In Qty", "In Value",
                                    "Out Qty", "Out Value", "Note"], out
    if kind == "grn":
        rows2 = [dict(r) for r in d.execute(
            """SELECT gl.*, g.grn, g.ts gts FROM inv_grn_ln gl
               JOIN inv_grn g ON g.id=gl.grn_id WHERE""" + w + " ORDER BY gl.id",
            args).fetchall()]
        out = []
        for r in rows2:
            nm = d.execute("SELECT name FROM inv_items WHERE id=?", (r["item_id"],)).fetchone()
            out.append([r["gts"], r["grn"], nm["name"] if nm else "-", r["pqty"],
                        r["pu"], r["bqty"], r["cost"], r["amount"]])
        return "Purchase GRN Lines", ["Time", "GRN", "Item", "Purchase Qty", "PU",
                                      "Base Qty", "Unit Cost", "Amount"], out
    if kind in ("issue", "wastage"):
        if kind == "issue":
            rows2 = [dict(r) for r in d.execute(
                """SELECT l.*, g.ts gts, g.ref, g.dept_id AS dp, '' AS rt
                   FROM inv_issue_ln l JOIN inv_issue g ON g.id=l.iss_id
                   WHERE""" + w + " ORDER BY l.id", args).fetchall()]
        else:
            rows2 = [dict(r) for r in d.execute(
                """SELECT l.*, g.ts gts, g.ref, 0 AS dp, g.rtype AS rt
                   FROM inv_wastage_ln l JOIN inv_wastage g ON g.id=l.was_id
                   WHERE""" + w + " ORDER BY l.id", args).fetchall()]
        out = []
        for r in rows2:
            nm = d.execute("SELECT name FROM inv_items WHERE id=?", (r["item_id"],)).fetchone()
            qv = r["iqty"] if "iqty" in r else r["wqty"]
            uv = r["iu"] if "iu" in r else r["wu"]
            out.append([r["gts"], r["ref"], nm["name"] if nm else "-",
                        qv, uv, r["bqty"], round(r["avg"], 2), r["val"],
                        dmap.get(r["dp"], "") or (r.get("rt") or "")])
        title = {"issue": "Stock Issue Lines", "wastage": "Wastage / Discard Lines"}[kind]
        hdr = ["Time", "Ref", "Item", "Qty", "Unit", "Base Qty", "Avg", "Value", "Dept/Type"]
        return title, hdr, out
    if kind == "adjust":
        rows2 = [dict(r) for r in d.execute(
            """SELECT l.*, g.ts gts, g.ref FROM inv_adjust_ln l
               JOIN inv_adjust g ON g.id=l.adj_id WHERE""" + w + " ORDER BY l.id",
            args).fetchall()]
        out = []
        for r in rows2:
            nm = d.execute("SELECT name FROM inv_items WHERE id=?", (r["item_id"],)).fetchone()
            out.append([r["gts"], r["ref"], nm["name"] if nm else "-", r["sysq"],
                        r["physq"], r["delta"], round(r["avg"], 2), r["val"]])
        return "Stock Adjustment Lines", ["Time", "Ref", "Item", "Sys Qty", "Physical",
                                          "Delta", "Avg", "Value"], out
    if kind == "recipes":
        rows2 = [dict(r) for r in d.execute(
            """SELECT r.*, IFNULL((SELECT SUM(val) FROM inv_recipe_ln WHERE rec_id=r.id),0) c
               FROM inv_recipe r WHERE r.active=1 ORDER BY r.name""").fetchall()]
        out = []
        for r in rows2:
            cpp = r["c"] / (r["outq"] or 1)
            gp = ((r["price"] - cpp) / r["price"] * 100) if r["price"] else 0
            out.append([r["name"], r["outq"], r["ou"], round(r["c"], 2),
                        round(cpp, 2), r["price"], round(gp, 1)])
        return "Recipe Cost & GP", ["Recipe", "Out Qty", "Unit", "Total Cost",
                                    "Cost/Portion", "Sell Price", "GP %"], out
    if kind == "foodcost":
        fc = _inv_food_cost(d, days=30)
        rows2 = [
            ["Revenue (last 30 days)", round(fc["revenue"], 2)],
            ["Material used (recipes)", round(fc["material"], 2)],
            ["Food Cost %", round(fc["pct"], 1)],
            ["Wastage (this month)", round(fc["wastage"], 2)],
            ["Wastage % of revenue", round(fc["wastage_pct"], 1)],
            ["Purchases this month", round(fc["purchases"], 2)],
        ]
        return "Profit & Loss Food Cost", ["Metric", "Value"], rows2
    if kind == "low":
        rows, tot = _inv_stats(d)
        out = []
        for r in rows:
            if r["minqty"] and r["bal"] <= r["minqty"]:
                out.append([r["code"], r["name"], r["pu"], r["bal"], r["minqty"],
                            round(r["avg"], 2), round(r["amt"], 2)])
        return "Low Stock Alert", ["Code", "Item", "Unit", "Balance", "Min Qty",
                                   "Avg Cost", "Amount"], out
    return "Report", ["Data"], []


@app.route("/inv/reports", methods=["GET"])
@login_required("inventory")
def inv_reports():
    d = db()
    f = request.args.get("f", (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d"))
    t = request.args.get("t", datetime.now().strftime("%Y-%m-%d"))
    kind = request.args.get("kind", "stock")
    item_id = int(request.args.get("item", 0) or 0)
    cat_id = int(request.args.get("cat", 0) or 0)
    title, hdr, rows = _inv_report_data(d, kind, f, t, item_id, cat_id, 0)
    opts = _inv_opts(d)
    return render_template("inv_reports.html", title=title, hdr=hdr, rows=rows,
                           kinds=sorted({"stock", "trx", "grn", "issue", "adjust",
                                         "wastage", "wast_cat", "recipes", "foodcost",
                                         "low"}),
                           kind=kind, f=f, t=t, item=item_id, cat=cat_id,
                           opts=opts, **inv_ctx("inv_reports"))


@app.route("/inv/reports/export", methods=["GET"])
@login_required("inventory")
def inv_reports_export():
    d = db()
    f = request.args.get("f", (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d"))
    t = request.args.get("t", datetime.now().strftime("%Y-%m-%d"))
    kind = request.args.get("kind", "stock")
    item_id = int(request.args.get("item", 0) or 0)
    cat_id = int(request.args.get("cat", 0) or 0)
    fmt = request.args.get("fmt", "xls")
    title, hdr, rows = _inv_report_data(d, kind, f, t, item_id, cat_id, 0)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    if fmt == "xls":
        wb = _xlsxWB()
        ws = wb.active
        ws.title = (title[:28] or "Report").replace("/", "-").replace("[", "")
        hfill = PatternFill("solid", fgColor="1F4E78")
        trow = ["Karachi Haleem", title]
        hfont = XFont(color="FFFFFF", bold=True)
        ws.append(["Report: " + title, "", "", "Period: %s to %s" % (f, t),
                   "Printed: " + now_str()])
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max(len(hdr), 5))
        ws["A1"].font = XFont(bold=True, size=13)
        ws.append([])
        ws.append(hdr)
        for c in range(1, len(hdr) + 1):
            ws.cell(row=3, column=c).font = hfont
            ws.cell(row=3, column=c).fill = hfill
            ws.cell(row=3, column=c).alignment = XAlign(horizontal="center")
        for r in rows:
            ws.append([x if x != "" else None for x in r])
        body = XFont(size=10)
        for row in ws.iter_rows(min_row=4, max_row=ws.max_row):
            for cell in row:
                cell.font = body
                cell.border = XBorder(bottom=XSide(style="thin", color="DDE3EA"))
        widths = {}
        for row in ws.iter_rows(min_row=3):
            for cell in row:
                widths[cell.column_letter] = max(widths.get(cell.column_letter, 10),
                                                 min(len(str(cell.value or "")) + 3, 34))
        for col, wd in widths.items():
            ws.column_dimensions[col].width = wd
        ws.freeze_panes = "A4"
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(buf, as_attachment=True, download_name="%s_%s_%s.xlsx" % (kind, f, stamp),
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    # PDF: html -> Edge headless print (offline)
    edge = find_edge()
    if not edge:
        return jsonify(ok=0, err="Edge (msedge.exe) not found - use the Excel download.")
    html = '<h6 style="font-weight:800;color:#0d2244">%s &mdash; %s se %s</h6>' % (title, f, t)
    html += '<table><thead><tr>' + ''.join("<th>%s</th>" % h for h in hdr) + '</tr></thead><tbody>'
    for r in rows:
        html += '<tr>' + ''.join("<td>%s</td>" % ("" if x is None else x) for x in r) + '</tr>'
    html += '</tbody></table>'
    doc = """<!doctype html><html><head><meta charset="utf-8"><title>%s</title>
<style>body{font-family:'Segoe UI',sans-serif;color:#1d2b3a;font-size:11px;margin:0}
table{width:100%%;border-collapse:collapse}
th{text-align:left;font-size:.7rem;text-transform:uppercase;letter-spacing:.5px;color:#555;
border-bottom:2px solid #dfe6f0;padding:5px 7px}
td{padding:5px 7px;border-bottom:1px solid #f0f3f7}
.brandline{text-align:center;margin-bottom:8px;font-weight:800}
.pagenote{text-align:center;font-size:9px;color:#999;margin-top:8px}
</style></head><body>
<div class="brandline">%s &mdash; Inventory Report</div>%s
<div class="pagenote">%s &mdash; Powered by <b>NEXORA TECHNOLOGIES</b> &mdash; Software Sale &amp; License: 0311-1242123 &mdash; %s</div>
</body></html>""" % (title, setting("shop_name", "Karachi Haleem"), html,
                     setting("shop_name", "Karachi Haleem"), now_str())
    fd, tmp = tempfile.mkstemp(suffix=".html")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(doc)
    out = os.path.join(REPORTS_DIR, "INV_%s_%s.pdf" % (kind, stamp))
    try:
        subprocess.run([edge, "--headless", "--disable-gpu", "--no-first-run",
                        "--print-to-pdf=%s" % out, "--no-pdf-header-footer",
                        "file:///" + tmp.replace("\\", "/")],
                       capture_output=True, timeout=90, creationflags=CREATE_NO_WINDOW)
    finally:
        try:
            os.remove(tmp)
        except Exception:
            pass
    if not os.path.exists(out) or os.path.getsize(out) < 500:
        return jsonify(ok=0, err="PDF could not be created - use the Excel download.")
    return send_file(out, as_attachment=True, download_name=os.path.basename(out))

# ---------------- customers CRM ----------------
@app.route("/customers")
@login_required("customers")
def customers_page():
    d = db()
    q = request.args.get("q", "").strip()
    sql = """SELECT c.*, COUNT(s.id) orders, IFNULL(SUM(s.total),0) spent,
             (SELECT IFNULL(SUM(points),0) FROM loyalty_trx t WHERE t.customer_id=c.id) pts,
             (SELECT IFNULL(SUM(CASE WHEN kind='debit' THEN amount ELSE -amount END),0)
                FROM khata_trx k WHERE k.customer_id=c.id) due
             FROM customers c LEFT JOIN sales s ON s.cust_phone=c.phone
             WHERE 1=1"""
    args = []
    if q:
        sql += " AND (c.name LIKE ? OR c.phone LIKE ?)"
        args = ["%"+q+"%", "%"+q+"%"]
    sql += " GROUP BY c.id ORDER BY spent DESC"
    rows = [dict(r) for r in d.execute(sql, args).fetchall()]
    fb = [dict(r) for r in d.execute(
        "SELECT * FROM feedback ORDER BY id DESC LIMIT 10").fetchall()]
    return render_template("customers.html", rows=rows, fb=fb, q=q,
                           uname=session["uname"], active="customers",
                           shop=setting("shop_name", "Karachi Haleem"))


@app.route("/customer_save", methods=["POST"])
@login_required("customers")
def customer_save():
    f = request.form
    d = db()
    cid = f.get("id")
    if cid:
        d.execute("UPDATE customers SET name=?,phone=?,address=?,note=? WHERE id=?",
                  (f.get("name", "").strip(), f.get("phone", "").strip(),
                   f.get("address", "").strip(), f.get("note", "").strip(), cid))
    else:
        d.execute("INSERT INTO customers(name,phone,address,note) VALUES(?,?,?,?)",
                  (f.get("name", "").strip(), f.get("phone", "").strip(),
                   f.get("address", "").strip(), f.get("note", "").strip()))
    d.commit()
    return redirect(url_for("customers_page"))


@app.route("/customer_del/<int:cid>")
@login_required("customers")
def customer_del(cid):
    d = db()
    d.execute("DELETE FROM customers WHERE id=?", (cid,))
    d.commit()
    return redirect(url_for("customers_page"))


# ---------------- khata (udhaar ledger) + loyalty ----------------
@app.route("/khata")
@login_required("customers")
def khata_page():
    d = db()
    q = request.args.get("q", "").strip().lower()
    rows = []
    for r in d.execute("SELECT * FROM customers ORDER BY name").fetchall():
        c = dict(r)
        c["due"] = d.execute("""SELECT IFNULL(SUM(CASE WHEN kind='debit' THEN amount ELSE -amount END),0) s
                                FROM khata_trx WHERE customer_id=?""", (c["id"],)).fetchone()["s"]
        c["pts"] = loyalty_points(d, c["id"])
        if round(c["due"], 2) > 0:
            rows.append(c)
    if q:
        rows = [c for c in rows if q in (c["name"] or "").lower() or q in (c["phone"] or "")]
    rows.sort(key=lambda c: -c["due"])
    total_due = sum(c["due"] for c in rows)
    col_today = d.execute("""SELECT IFNULL(SUM(amount),0) s FROM khata_trx
                             WHERE kind='credit' AND ts LIKE ?""",
                          (now_str()[:10] + "%",)).fetchone()["s"]
    return render_template("khata.html", rows=rows, q=q, total_due=total_due,
                           col_today=col_today, uname=session["uname"], active="khata",
                           shop=setting("shop_name", "Karachi Haleem"))


@app.route("/khata/<int:cid>")
@login_required("customers")
def khata_cust(cid):
    d = db()
    c = d.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
    if not c:
        flash("Customer not found.", "warning")
        return redirect(url_for("khata_page"))
    kx = [dict(r) for r in d.execute(
        "SELECT * FROM khata_trx WHERE customer_id=? ORDER BY id DESC LIMIT 200",
        (cid,)).fetchall()]
    due = 0.0
    for t in kx:
        due += t["amount"] if t["kind"] == "debit" else -t["amount"]
    lx = [dict(r) for r in d.execute(
        "SELECT * FROM loyalty_trx WHERE customer_id=? ORDER BY id DESC LIMIT 100",
        (cid,)).fetchall()]
    return render_template("khata_cust.html", c=dict(c), kx=kx, due=round(due, 2),
                           pts=round(loyalty_points(d, cid), 2), lx=lx,
                           uname=session["uname"], active="khata",
                           shop=setting("shop_name", "Karachi Haleem"))


def _khata_trx(kind):
    f = request.form
    cid = int(f.get("customer_id", 0) or 0)
    try:
        amt = round(float(f.get("amount", 0) or 0), 2)
    except ValueError:
        amt = 0.0
    if cid and amt > 0:
        d = db()
        d.execute("""INSERT INTO khata_trx(ts,customer_id,kind,amount,note,user_id)
                     VALUES(?,?,?,?,?,?)""",
                  (now_str(), cid, kind, amt,
                   (f.get("note") or "").strip() or ("Cash received" if kind == "credit" else "Udhaar"),
                   session["uid"]))
        d.commit()
        flash(("Rs %s received" if kind == "credit" else "Rs %s udhaar added") % amt, "success")
    else:
        flash("Enter a valid amount.", "warning")
    return redirect(f.get("back") or url_for("khata_page"))


@app.route("/khata/pay", methods=["POST"])
@login_required("customers")
def khata_pay():
    return _khata_trx("credit")


@app.route("/khata/debt", methods=["POST"])
@login_required("customers")
def khata_debt():
    return _khata_trx("debit")


@app.route("/khata/points", methods=["POST"])
@login_required("customers")
def khata_points():
    f = request.form
    cid = int(f.get("customer_id", 0) or 0)
    try:
        pts = round(float(f.get("points", 0) or 0), 2)
    except ValueError:
        pts = 0.0
    if cid and pts != 0:
        d = db()
        new_bal = loyalty_points(d, cid) + pts
        if new_bal < 0:
            flash("Points cannot go below zero.", "warning")
        else:
            d.execute("""INSERT INTO loyalty_trx(ts,customer_id,points,reason,user_id)
                         VALUES(?,?,?,?,?)""",
                      (now_str(), cid, pts,
                       (f.get("note") or "").strip() or "manual adjust", session["uid"]))
            d.commit()
            flash("Points updated: %s" % pts, "success")
    else:
        flash("Enter a non-zero points value.", "warning")
    return redirect(f.get("back") or url_for("khata_page"))


@app.route("/api/customer_lookup")
@login_required("pos")
def api_customer_lookup():
    """POS: mobile par customer ka khata + points live dikhana."""
    phone = request.args.get("phone", "").strip()
    if not phone:
        return jsonify(ok=0)
    d = db()
    c = d.execute("SELECT id,name FROM customers WHERE phone=?", (phone,)).fetchone()
    if not c:
        return jsonify(ok=0)
    due = d.execute("""SELECT IFNULL(SUM(CASE WHEN kind='debit' THEN amount ELSE -amount END),0) s
                       FROM khata_trx WHERE customer_id=?""", (c["id"],)).fetchone()["s"]
    return jsonify(ok=1, name=c["name"], points=round(loyalty_points(d, c["id"]), 2),
                   due=round(due, 2))


# ---------------- POS counters (counter-wise sale) ----------------
@app.route("/counter/start", methods=["POST"])
@login_required()
def counter_start():
    cid = int(request.form.get("counter_id", 0) or 0)
    d = db()
    r = d.execute("SELECT * FROM pos_counters WHERE id=? AND active=1", (cid,)).fetchone()
    if not r:
        flash("Select a valid counter.", "warning")
        return redirect(request.form.get("next") or url_for("dashboard"))
    session["cid"] = cid
    session["cname"] = r["name"]
    flash("Counter started: %s" % r["name"], "success")
    return redirect(request.form.get("next") or url_for("pos"))


@app.route("/counter/stop", methods=["POST"])
@login_required()
def counter_stop():
    session.pop("cid", None)
    session.pop("cname", None)
    flash("Counter stopped.", "success")
    return redirect(url_for("shift"))


@app.route("/counter_add", methods=["POST"])
@login_required("users")
def counter_add():
    name = request.form.get("name", "").strip()
    if name:
        db().execute("INSERT INTO pos_counters(name) VALUES(?)", (name,))
        db().commit()
    return redirect(url_for("settings_page") + "#tbrand")


@app.route("/counter_edit/<int:cid>", methods=["POST"])
@login_required("users")
def counter_edit(cid):
    name = request.form.get("name", "").strip()
    if name:
        db().execute("UPDATE pos_counters SET name=? WHERE id=?", (name, cid))
        db().commit()
    return redirect(url_for("settings_page") + "#tbrand")


@app.route("/counter_del/<int:cid>")
@login_required("users")
def counter_del(cid):
    db().execute("UPDATE pos_counters SET active=0 WHERE id=?", (cid,))
    db().commit()
    return redirect(url_for("settings_page") + "#tbrand")


@app.route("/settings_branch", methods=["POST"])
@login_required("users")
def settings_branch():
    d = db()
    bid = request.form.get("bid", "").strip()
    name = request.form.get("name", "").strip()
    if name and bid:
        d.execute("UPDATE inv_branch SET name=? WHERE id=?", (name, int(bid)))
    elif name:
        d.execute("INSERT INTO inv_branch(name) VALUES(?)", (name,))
    d.commit()
    return redirect(url_for("settings_page") + "#tbrand")


@app.route("/company_logo", methods=["GET", "POST"])
def company_logo_file():
    if request.method == "POST":
        if "uid" not in session or session.get("role") != "admin":
            return jsonify(ok=0, err="Admin only."), 403
        if request.form.get("act") == "remove":
            try:
                os.remove(os.path.join(COMPANY_DIR, "logo.png"))
            except Exception:
                pass
            db().execute("INSERT INTO settings(key,val) VALUES('company_logo','') "
                         "ON CONFLICT(key) DO UPDATE SET val=''")
            db().commit()
            return redirect(url_for("settings_page") + "#tbrand")
        pic = request.files.get("logo")
        if pic and pic.filename:
            os.makedirs(COMPANY_DIR, exist_ok=True)
            p = os.path.join(COMPANY_DIR, "logo.png")
            ext = os.path.splitext(pic.filename)[1].lower() or ".png"
            tmp = os.path.join(COMPANY_DIR, "logo_up" + ext)
            pic.save(tmp)
            if ext != ".png":
                try:
                    from PIL import Image
                    Image.open(tmp).convert("RGBA").save(p)
                    os.remove(tmp)
                except Exception:
                    os.replace(tmp, p)
            else:
                os.replace(tmp, p)
            db().execute("INSERT INTO settings(key,val) VALUES('company_logo','1') "
                         "ON CONFLICT(key) DO UPDATE SET val='1'")
            db().commit()
        return redirect(url_for("settings_page") + "#tbrand")
    p = os.path.join(COMPANY_DIR, "logo.png")
    if os.path.isfile(p):
        from flask import send_file
        return send_file(p, mimetype="image/png")
    from flask import abort
    abort(404)


# ---------------- thermal print APIs + print center ----------------
@app.route("/api/winprinters")
@login_required()
def api_winprinters():
    return jsonify(_win_printers())


@app.route("/api/print/bill/<int:sid>", methods=["POST"])
@login_required()
def api_print_bill(sid):
    r = _print_bill_to_default(sid)
    return jsonify(r)


@app.route("/api/print/kot/<int:pid>", methods=["POST"])
@login_required()
def api_print_kot(pid):
    d = db()
    po = d.execute("SELECT * FROM pending_orders WHERE id=?", (pid,)).fetchone()
    if not po:
        return jsonify(ok=0, err="KOT not found")
    items = json.loads(po["items"] or "[]")
    r = _print_kot_by_dept(pid, dict(po), items)
    return jsonify(ok=1, prints=r)


@app.route("/api/preview/bill/<int:sid>")
@login_required()
def api_preview_bill(sid):
    """Bill ka data preview modal ke liye."""
    d = db()
    s = d.execute("SELECT * FROM sales WHERE id=?", (sid,)).fetchone()
    if not s:
        return jsonify(ok=0, err="bill not found")
    its = [dict(x) for x in d.execute(
        "SELECT name, qty, price FROM sale_items WHERE sale_id=?", (sid,)).fetchall()]
    pays = [dict(x) for x in d.execute(
        "SELECT method, amount FROM sale_payments WHERE sale_id=?", (sid,)).fetchall()]
    return jsonify(ok=1, sale=dict(s), items=its, pays=pays)


@app.route("/api/preview/kot/<int:pid>")
@login_required()
def api_preview_kot(pid):
    """KOT ka data preview modal ke liye."""
    d = db()
    po = d.execute("SELECT * FROM pending_orders WHERE id=?", (pid,)).fetchone()
    if not po:
        return jsonify(ok=0, err="KOT not found")
    try:
        its = json.loads(po["items"] or "[]")
    except Exception:
        its = []
    o = dict(po)
    o.pop("items", None)
    return jsonify(ok=1, order=o, items=its)


@app.route("/prints")
@login_required()
def prints_page():
    """Print Center: saare KOT / bills aik bari screen me, reprint buttons."""
    d = db()
    kots = [dict(r) for r in d.execute(
        """SELECT p.*, IFNULL(u.name,'-') who FROM pending_orders p
           LEFT JOIN users u ON u.id=p.user_id
           WHERE p.status='kot' ORDER BY p.id DESC LIMIT 40""").fetchall()]
    bills = [dict(r) for r in d.execute(
        """SELECT s.*, IFNULL(u.name,'-') who FROM sales s
           LEFT JOIN users u ON u.id=s.user_id
           WHERE s.refunded=0 ORDER BY s.id DESC LIMIT 40""").fetchall()]
    for b in bills:
        b["nlines"] = d.execute("SELECT COUNT(*) n FROM sale_items WHERE sale_id=?",
                                (b["id"],)).fetchone()["n"]
    for k in kots:
        try:
            k["its"] = json.loads(k["items"] or "[]")
        except Exception:
            k["its"] = []
    return render_template("prints.html", kots=kots, bills=bills,
                           uname=session["uname"], active="prints",
                           shop=setting("shop_name", "Karachi Haleem"))


# ---------------- payroll (HR) module ----------------
def _pay_month_days(month):
    """'2026-11' -> ['2026-11-01', ...]"""
    y, m = int(month[:4]), int(month[5:7])
    if m == 12:
        nxt = (y + 1, 1)
    else:
        nxt = (y, m + 1)
    d0 = datetime(y, m, 1)
    d1 = datetime(nxt[0], nxt[1], 1)
    out = []
    while d0 < d1:
        out.append(d0.strftime("%Y-%m-%d"))
        d0 += timedelta(days=1)
    return out


def _pay_ok():
    """Payroll access: role default ya admin hamesha."""
    return "payroll" in user_pages() or session.get("role") == "admin"


@app.route("/payroll", methods=["GET", "POST"])
@login_required()
def payroll_page():
    if not _pay_ok():
        flash("You are not allowed to open this page.", "danger")
        return redirect(url_for("dashboard"))
    d = db()
    month = request.values.get("month", datetime.now().strftime("%Y-%m"))
    if request.method == "POST":
        act = request.form.get("act")
        if act == "emp_add":
            d.execute("""INSERT INTO pay_employee(name,designation,phone,join_date,
                         salary_type,basic,allowances,eobi,tax) VALUES(?,?,?,?,?,?,?,?,?)""",
                      (request.form.get("name", "").strip(),
                       request.form.get("designation", "").strip(),
                       request.form.get("phone", "").strip(),
                       request.form.get("join_date", "").strip(),
                       request.form.get("salary_type", "monthly"),
                       float(request.form.get("basic", 0) or 0),
                       float(request.form.get("allowances", 0) or 0),
                       float(request.form.get("eobi", 0) or 0),
                       float(request.form.get("tax", 0) or 0)))
            d.commit()
            flash("Employee added.", "success")
        elif act == "emp_edit":
            d.execute("""UPDATE pay_employee SET name=?,designation=?,phone=?,join_date=?,
                         salary_type=?,basic=?,allowances=?,eobi=?,tax=?,active=? WHERE id=?""",
                      (request.form.get("name", "").strip(),
                       request.form.get("designation", "").strip(),
                       request.form.get("phone", "").strip(),
                       request.form.get("join_date", "").strip(),
                       request.form.get("salary_type", "monthly"),
                       float(request.form.get("basic", 0) or 0),
                       float(request.form.get("allowances", 0) or 0),
                       float(request.form.get("eobi", 0) or 0),
                       float(request.form.get("tax", 0) or 0),
                       1 if request.form.get("active") == "1" else 0,
                       int(request.form.get("emp_id", 0) or 0)))
            d.commit()
            flash("Employee updated.", "success")
        elif act == "emp_del":
            d.execute("DELETE FROM pay_attendance WHERE emp_id=?", (int(request.form.get("emp_id", 0) or 0),))
            d.execute("DELETE FROM pay_advance WHERE emp_id=?", (int(request.form.get("emp_id", 0) or 0),))
            d.execute("DELETE FROM pay_run WHERE emp_id=?", (int(request.form.get("emp_id", 0) or 0),))
            d.execute("DELETE FROM pay_employee WHERE id=?", (int(request.form.get("emp_id", 0) or 0),))
            d.commit()
            flash("Employee deleted with records.", "success")
        elif act == "att":
            eid = int(request.form.get("emp_id", 0) or 0)
            day = request.form.get("day", "")
            st = request.form.get("status", "P")
            if eid and day:
                if st in ("X", ""):
                    d.execute("DELETE FROM pay_attendance WHERE emp_id=? AND day=?", (eid, day))
                else:
                    d.execute("INSERT INTO pay_attendance(emp_id,day,status) VALUES(?,?,?) "
                              "ON CONFLICT(emp_id,day) DO UPDATE SET status=?", (eid, day, st, st))
                d.commit()
            return jsonify(ok=1)
        elif act == "advance_add":
            d.execute("INSERT INTO pay_advance(emp_id,ts,amount,note) VALUES(?,?,?,?)",
                      (int(request.form.get("emp_id", 0) or 0), now_str(),
                       float(request.form.get("amount", 0) or 0),
                       request.form.get("note", "").strip()))
            d.commit()
            flash("Advance recorded.", "success")
        elif act == "advance_del":
            d.execute("DELETE FROM pay_advance WHERE id=?", (int(request.form.get("aid", 0) or 0),))
            d.commit()
            flash("Advance removed.", "success")
        elif act == "run":
            # salary run: month ki attendance + advances se net nikal kar save
            days = _pay_month_days(month)
            mstart, mend = days[0], days[-1]
            advs = {r["emp_id"]: r["amt"] for r in d.execute(
                """SELECT emp_id, SUM(amount) amt FROM pay_advance
                   WHERE ts LIKE ? GROUP BY emp_id""", (month + "%",)).fetchall()}
            for emp in d.execute("SELECT * FROM pay_employee WHERE active=1").fetchall():
                att = {r["day"]: r["status"] for r in d.execute(
                    "SELECT day, status FROM pay_attendance WHERE emp_id=? AND day>=? AND day<=?",
                    (emp["id"], mstart, mend)).fetchall()}
                present = sum(1 for v in att.values() if v == "P")
                half = sum(1 for v in att.values() if v == "H")
                absent = sum(1 for v in att.values() if v == "A")
                marked = len(att)
                if emp["salary_type"] == "monthly":
                    per_day = (emp["basic"] or 0) / 26.0
                    basic_paid = round(max((emp["basic"] or 0) - absent * per_day - half * per_day / 2, 0), 0)
                    allow_paid = emp["allowances"] or 0
                else:
                    basic_paid = round(present * (emp["basic"] or 0), 0)
                    allow_paid = 0.0
                cut = round(advs.get(emp["id"], 0), 0)
                eobi = round((emp["eobi"] or 0) if emp["salary_type"] == "monthly" else 0, 0)
                tax = round(emp["tax"] or 0, 0)
                net = round(basic_paid + allow_paid - cut - eobi - tax, 0)
                d.execute("""INSERT INTO pay_run(month,emp_id,present,absent,basic_paid,
                             allow_paid,advance_cut,eobi,tax,net,ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                             ON CONFLICT(month,emp_id) DO UPDATE SET present=?,absent=?,
                             basic_paid=?,allow_paid=?,advance_cut=?,eobi=?,tax=?,net=?,ts=?""",
                          (month, emp["id"], present, absent, basic_paid, allow_paid,
                           cut, eobi, tax, net, now_str(),
                           present, absent, basic_paid, allow_paid, cut, eobi, tax, net, now_str()))
            d.commit()
            _audit("payroll_run", month)
            flash("Salary run saved for %s." % month, "success")
        elif act == "run_paid":
            rid = int(request.form.get("run_id", 0) or 0)
            d.execute("UPDATE pay_run SET paid_flag=1-paid_flag WHERE id=?", (rid,))
            d.commit()
        elif act == "run_del":
            d.execute("DELETE FROM pay_run WHERE month=? AND paid_flag=0", (month,))
            d.commit()
            flash("Unpaid runs cleared for %s." % month, "success")
        return redirect(url_for("payroll_page", month=month))
    emps = [dict(r) for r in d.execute(
        "SELECT * FROM pay_employee ORDER BY active DESC, name").fetchall()]
    days = _pay_month_days(month)
    att = {}
    for r in d.execute("SELECT emp_id, day, status FROM pay_attendance WHERE day>=? AND day<=?",
                       (days[0], days[-1])).fetchall():
        att["%d|%s" % (r["emp_id"], r["day"])] = r["status"]
    advs = [dict(r) for r in d.execute(
        """SELECT a.*, e.name ename FROM pay_advance a
           LEFT JOIN pay_employee e ON e.id=a.emp_id
           WHERE a.ts LIKE ? ORDER BY a.id DESC LIMIT 50""", (month + "%",)).fetchall()]
    runs = [dict(r) for r in d.execute(
        """SELECT r.*, e.name ename, e.designation FROM pay_run r
           LEFT JOIN pay_employee e ON e.id=r.emp_id
           WHERE r.month=? ORDER BY e.name""", (month,)).fetchall()]
    tot_net = sum(r["net"] for r in runs)
    return render_template("payroll.html", emps=emps, days=days, att=att,
                           advs=advs, runs=runs, month=month, tot_net=tot_net,
                           uname=session["uname"], active="payroll",
                           shop=setting("shop_name", "Karachi Haleem"))


@app.route("/payroll/payslip/<month>/<int:eid>")
@login_required()
def payslip_page(month, eid):
    if not _pay_ok():
        flash("You are not allowed to open this page.", "danger")
        return redirect(url_for("dashboard"))
    d = db()
    emp = d.execute("SELECT * FROM pay_employee WHERE id=?", (eid,)).fetchone()
    run = d.execute("SELECT * FROM pay_run WHERE month=? AND emp_id=?", (month, eid)).fetchone()
    if not emp or not run:
        flash("No salary run found for this employee/month.", "warning")
        return redirect(url_for("payroll_page", month=month))
    return render_template("payslip.html", emp=dict(emp), run=dict(run), month=month,
                           uname=session["uname"], shop=setting("shop_name", "Karachi Haleem"))


# ---------------- settings: printing setup (extra routes) ----------------
@app.route("/settings/printer_add", methods=["POST"])
@login_required("users")
def printer_add():
    f = request.form
    if f.get("make_default"):
        db().execute("UPDATE pos_printers SET is_default=0")
    db().execute("""INSERT INTO pos_printers(name,ip,port,dept_id,is_default)
                 VALUES(?,?,?,?,?)""",
                 (f.get("name", "").strip(), f.get("ip", "").strip(),
                  int(f.get("port", 9100) or 9100), int(f.get("dept_id", 0) or 0),
                  1 if f.get("make_default") else 0))
    db().commit()
    flash("Printer added.", "success")
    return redirect(url_for("settings_page") + "#tprint")


@app.route("/settings/printer_del/<int:prid>")
@login_required("users")
def printer_del(prid):
    db().execute("DELETE FROM pos_printers WHERE id=?", (prid,))
    db().commit()
    flash("Printer removed.", "success")
    return redirect(url_for("settings_page") + "#tprint")


@app.route("/settings/printer_test/<int:prid>")
@login_required("users")
def printer_test(prid):
    p = db().execute("SELECT * FROM pos_printers WHERE id=?", (prid,)).fetchone()
    if p:
        ok, msg = _send_text_printer(p["name"], p["ip"], p["port"],
                                     setting("shop_name", "KARACHI HALEEM").upper() +
                                     "\nTEST PRINT\n" + now_str() + "\n\n\n")
        flash(("Test OK - " if ok else "Test FAILED - ") + msg,
              "success" if ok else "danger")
    return redirect(url_for("settings_page") + "#tprint")


@app.route("/settings/catmap", methods=["POST"])
@login_required("users")
def catmap_save():
    d = db()
    for k, v in request.form.items():
        if k.startswith("cd_"):
            cat = k[3:]
            d.execute("INSERT INTO cat_dept(cat,dept_id) VALUES(?,?) "
                      "ON CONFLICT(cat) DO UPDATE SET dept_id=?",
                      (cat, int(v or 0) or 0, int(v or 0) or 0))
    d.commit()
    flash("Category-department mapping saved.", "success")
    return redirect(url_for("settings_page") + "#tprint")


# ---------------- P&L (profit & loss) ----------------
@app.route("/pnl")
@login_required("reports")
def pnl_page():
    month = request.args.get("month", datetime.now().strftime("%Y-%m"))
    d = db()
    like = month + "%"
    rev = d.execute("""SELECT IFNULL(SUM(total),0) a, IFNULL(SUM(discount),0) dsc,
                        COUNT(*) n FROM sales WHERE ts LIKE ? AND refunded=0""",
                    (like,)).fetchone()
    cogs = d.execute("""SELECT IFNULL(SUM(si.qty*si.buy_price),0) a FROM sale_items si
                         JOIN sales s ON s.id=si.sale_id
                         WHERE s.ts LIKE ? AND s.refunded=0""",
                     (like,)).fetchone()["a"]
    exp = d.execute("SELECT IFNULL(SUM(amount),0) a FROM expenses WHERE ts LIKE ?",
                    (like,)).fetchone()["a"]
    pay = d.execute("SELECT IFNULL(SUM(net),0) a FROM pay_run WHERE month=? AND paid_flag=1",
                    (month,)).fetchone()["a"]
    gross = round(rev["a"] - cogs, 2)
    net = round(gross - exp - pay, 2)
    top_e = [dict(r) for r in d.execute(
        """SELECT title, SUM(amount) amt FROM expenses WHERE ts LIKE ?
           GROUP BY title ORDER BY amt DESC LIMIT 12""", (like,)).fetchall()]
    return render_template("pnl.html", month=month, rev=rev["a"], dsc=rev["dsc"],
                           nbills=rev["n"], cogs=cogs, exp=exp, pay=pay,
                           gross=gross, net=net, top_e=top_e,
                           uname=session["uname"], active="pnl",
                           shop=setting("shop_name", "Karachi Haleem"))


# ---------------- multi-branch sync ----------------
@app.route("/sync")
@login_required("users")
def sync_page():
    d = db()
    mapped = d.execute("SELECT COUNT(*) n FROM sync_map").fetchone()["n"]
    return render_template("sync.html", mapped=mapped,
                           uname=session["uname"], active="sync",
                           shop=setting("shop_name", "Karachi Haleem"))


@app.route("/sync/export")
@login_required("users")
def sync_export():
    """Branch ka data JSON bundle - doosri branch import karegi."""
    d = db()
    frm = request.args.get("from", (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d"))
    like = frm + "%"
    data = {"branch": setting("shop_name", "Branch"), "from": frm,
            "generated": now_str(), "app": "RMS Solution"}
    data["products"] = [dict(r) for r in d.execute(
        "SELECT * FROM products WHERE active=1").fetchall()]
    data["customers"] = [dict(r) for r in d.execute("SELECT * FROM customers").fetchall()]
    data["sales"] = [dict(r) for r in d.execute(
        "SELECT * FROM sales WHERE ts LIKE ?", (like,)).fetchall()]
    data["sale_items"] = [dict(r) for r in d.execute(
        """SELECT si.* FROM sale_items si JOIN sales s ON s.id=si.sale_id
           WHERE s.ts LIKE ?""", (like,)).fetchall()]
    data["sale_payments"] = [dict(r) for r in d.execute(
        """SELECT sp.* FROM sale_payments sp JOIN sales s ON s.id=sp.sale_id
           WHERE s.ts LIKE ?""", (like,)).fetchall()]
    data["expenses"] = [dict(r) for r in d.execute(
        "SELECT * FROM expenses WHERE ts LIKE ?", (like,)).fetchall()]
    blob = json.dumps(data, ensure_ascii=False, default=str)
    fname = "sync_%s_%s.json" % (re.sub(r"\W+", "_", data["branch"])[:20], frm)
    _audit("sync_export", "%s (%d sales)" % (fname, len(data["sales"])))
    return send_file(io.BytesIO(blob.encode("utf-8")), as_attachment=True,
                     download_name=fname, mimetype="application/json")


@app.route("/sync/import", methods=["POST"])
@login_required("users")
def sync_import():
    f = request.files.get("file")
    if not f:
        flash("JSON file choose karo.", "warning")
        return redirect(url_for("sync_page"))
    try:
        data = json.loads(f.read().decode("utf-8"))
    except Exception as e:
        flash("File read failed: %s" % e, "danger")
        return redirect(url_for("sync_page"))
    branch = str(data.get("branch") or "?")
    d = db()
    stats = {"products": 0, "customers": 0, "sales": 0, "expenses": 0, "skip": 0}
    for p in data.get("products", []):
        bc = p.get("barcode")
        if not bc:
            continue
        ex = d.execute("SELECT id FROM products WHERE barcode=?", (bc,)).fetchone()
        if ex:
            d.execute("UPDATE products SET name=?,category=?,sell_price=? WHERE id=?",
                      (p.get("name"), p.get("category"), p.get("sell_price"), ex["id"]))
        else:
            d.execute("""INSERT INTO products(barcode,name,category,unit,sell_price,
                         buy_price,stock,active) VALUES(?,?,?,?,?,?,0,1)""",
                      (bc, p.get("name"), p.get("category"), p.get("unit"),
                       p.get("sell_price"), p.get("buy_price")))
        stats["products"] += 1
    for c in data.get("customers", []):
        ph = c.get("phone")
        if not ph:
            continue
        ex = d.execute("SELECT id FROM customers WHERE phone=?", (ph,)).fetchone()
        if ex:
            d.execute("UPDATE customers SET name=?,address=? WHERE id=?",
                      (c.get("name"), c.get("address"), ex["id"]))
        else:
            d.execute("INSERT INTO customers(name,phone,address) VALUES(?,?,?)",
                      (c.get("name"), ph, c.get("address")))
        stats["customers"] += 1
    smap = {}
    for s in data.get("sales", []):
        oid = s.get("id")
        if d.execute("SELECT 1 FROM sync_map WHERE tbl='sales' AND orig_id=? AND branch=?",
                     (oid, branch)).fetchone():
            stats["skip"] += 1
            continue
        d.execute("""INSERT INTO sales(ts,user_id,total,discount,paid,profit,method,
                     order_type,table_no,waiter,customer,cust_phone,channel,rider)
                     VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (s.get("ts"), None, s.get("total"), s.get("discount"), s.get("paid"),
                   s.get("profit"), s.get("method"), s.get("order_type"),
                   s.get("table_no"), s.get("waiter"), s.get("customer"),
                   s.get("cust_phone"), s.get("channel"), s.get("rider")))
        nid = d.execute("SELECT last_insert_rowid() id").fetchone()["id"]
        d.execute("INSERT INTO sync_map(tbl,orig_id,branch,new_id,ts) VALUES('sales',?,?,?,?,?)",
                  (oid, branch, nid, now_str()))
        smap[oid] = nid
        stats["sales"] += 1
    for si in data.get("sale_items", []):
        nid = smap.get(si.get("sale_id"))
        if nid:
            d.execute("""INSERT INTO sale_items(sale_id,product_id,name,qty,price,buy_price)
                         VALUES(?,?,?,?,?,?)""",
                      (nid, si.get("product_id"), si.get("name"), si.get("qty"),
                       si.get("price"), si.get("buy_price")))
    for sp in data.get("sale_payments", []):
        nid = smap.get(sp.get("sale_id"))
        if nid:
            d.execute("INSERT INTO sale_payments(sale_id,method,amount,ts) VALUES(?,?,?,?)",
                      (nid, sp.get("method"), sp.get("amount"), sp.get("ts")))
    for e in data.get("expenses", []):
        if not d.execute("SELECT 1 FROM expenses WHERE ts=? AND title=? AND amount=?",
                         (e.get("ts"), e.get("title"), e.get("amount"))).fetchone():
            d.execute("INSERT INTO expenses(ts,title,amount,user_id) VALUES(?,?,?,0)",
                      (e.get("ts"), e.get("title"), e.get("amount")))
            stats["expenses"] += 1
    d.commit()
    _audit("sync_import", "branch=%s %s" % (branch, stats))
    flash("Import done: %s (skipped %d already merged)" % (stats, stats["skip"]), "success")
    return redirect(url_for("sync_page"))


# ---------------- SMS marketing + feedback ----------------
def _sms_numbers(d, aud):
    if aud == "khata":
        rows = d.execute(
            """SELECT DISTINCT c.phone FROM customers c
               WHERE (SELECT IFNULL(SUM(CASE WHEN k.kind='debit' THEN k.amount
                              ELSE -k.amount END),0) FROM khata_trx k
                      WHERE k.customer_id=c.id) > 0
               AND c.phone != ''""").fetchall()
    elif aud == "points":
        rows = d.execute(
            """SELECT DISTINCT phone FROM customers
               WHERE (SELECT IFNULL(SUM(points),0) FROM loyalty_trx t
                      WHERE t.customer_id=customers.id) > 0 AND phone != ''""").fetchall()
    else:
        rows = d.execute("SELECT phone FROM customers WHERE phone != ''").fetchall()
    return sorted({r["phone"].strip() for r in rows if r["phone"] and r["phone"].strip()})


@app.route("/sms", methods=["GET", "POST"])
@login_required("users")
def sms_page():
    d = db()
    if request.method == "POST":
        aud = request.form.get("audience", "all")
        body = request.form.get("body", "").strip()
        title = request.form.get("title", "").strip()
        nums = _sms_numbers(d, aud)
        d.execute("""INSERT INTO sms_log(ts,title,body,audience,n_numbers,user_id)
                     VALUES(?,?,?,?,?,?)""",
                  (now_str(), title, body, aud, len(nums), session["uid"]))
        d.commit()
        _audit("sms", "%s -> %d numbers" % (title, len(nums)))
        resp = urllib_num_csv(nums)
        return send_file(io.BytesIO(resp), as_attachment=True,
                         download_name="sms_numbers_%s.csv" % aud, mimetype="text/csv")
    aud = request.args.get("aud", "all")
    nums = _sms_numbers(d, aud)
    log = [dict(r) for r in d.execute(
        """SELECT l.*, u.name uname FROM sms_log l
           LEFT JOIN users u ON u.id=l.user_id ORDER BY l.id DESC LIMIT 30""").fetchall()]
    stats = {"all": len(_sms_numbers(d, "all")), "khata": len(_sms_numbers(d, "khata")),
             "points": len(_sms_numbers(d, "points"))}
    return render_template("sms.html", nums=nums, log=log, stats=stats, aud=aud,
                           uname=session["uname"], active="sms",
                           shop=setting("shop_name", "Karachi Haleem"))


def urllib_num_csv(nums):
    return ("\n".join(nums)).encode("utf-8")


@app.route("/feedback_add", methods=["POST"])
@login_required()
def feedback_add():
    d = db()
    d.execute("INSERT INTO feedback(ts,name,phone,rating,note) VALUES(?,?,?,?,?)",
              (now_str(), request.form.get("name", "").strip(),
               request.form.get("phone", "").strip(),
               int(request.form.get("rating", 5) or 5),
               request.form.get("note", "").strip()))
    d.commit()
    _audit("feedback", request.form.get("name", ""))
    flash("Feedback saved.", "success")
    return redirect(url_for("customers_page"))


# ---------------- audit log ----------------
@app.route("/audit")
@login_required("users")
def audit_page():
    d = db()
    q = request.args.get("q", "").strip()
    if q:
        rows = [dict(r) for r in d.execute(
            """SELECT * FROM audit_log WHERE uname LIKE ? OR action LIKE ? OR detail LIKE ?
               ORDER BY id DESC LIMIT 300""", ("%s" % q, "%s" % q, "%s" % q)).fetchall()]
    else:
        rows = [dict(r) for r in d.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT 300").fetchall()]
    return render_template("audit.html", rows=rows, q=q,
                           uname=session["uname"], active="audit",
                           shop=setting("shop_name", "Karachi Haleem"))


# ---------------- manual backup ----------------
@app.route("/settings/backup", methods=["POST"])
@login_required("users")
def settings_backup():
    dst = _backup_now("manual")
    _audit("backup", os.path.basename(dst) if dst else "FAILED")
    if dst:
        flash("Backup saved: %s" % os.path.basename(dst), "success")
    else:
        flash("Backup failed - check folder rights.", "danger")
    return redirect(url_for("settings_page") + "#tgeneral")


# ---------------- shift (counter open/close) ----------------
@app.route("/shift", methods=["GET", "POST"])
@login_required()
def shift():
    d = db()
    cur = open_shift()
    if request.method == "POST":
        act = request.form.get("act")
        if act == "open" and not cur:
            d.execute("INSERT INTO shifts(openid,opents,opening_cash,user_id,counter_id) VALUES(?,?,?,?,?)",
                      (session["uid"], now_str(), float(request.form.get("cash", 0) or 0),
                       session["uid"], int(request.form.get("counter_id", 0) or 0) or None))
            d.commit()
        elif act == "close" and cur:
            cash = d.execute("""SELECT IFNULL(SUM(paid),0) + (SELECT IFNULL(SUM(sp.amount),0)
                        FROM sale_payments sp JOIN sales s2 ON s2.id=sp.sale_id
                        WHERE sp.method='cash' AND s2.ts>=? AND s2.refunded=0) c
                        FROM sales WHERE method='cash' AND ts>=?""",
                             (cur["opents"], cur["opents"])).fetchone()["c"]
            d.execute("UPDATE shifts SET status='closed', closeid=?, clts=?, closing_cash=? WHERE id=?",
                      (session["uid"], now_str(), cash, cur["id"]))
            d.execute("UPDATE sales SET shift_id=? WHERE shift_id IS NULL AND ts>=?", (cur["id"], cur["opents"]))
            d.commit()
        return redirect(url_for("shift"))
    day_cash = d.execute("""SELECT IFNULL(SUM(paid),0) + (SELECT IFNULL(SUM(sp.amount),0)
                        FROM sale_payments sp JOIN sales s2 ON s2.id=sp.sale_id
                        WHERE sp.method='cash' AND s2.ts LIKE ? AND s2.refunded=0) c
                        FROM sales WHERE method='cash' AND ts LIKE ?""",
                         (today_start() + "%", today_start() + "%")).fetchone()["c"]
    counters = [dict(r) for r in d.execute(
        "SELECT * FROM pos_counters WHERE active=1 ORDER BY id").fetchall()]
    ctr_today = [dict(r) for r in d.execute(
        """SELECT IFNULL(pc.name,'-') cname, COUNT(*) n,
                       IFNULL(SUM(s.total),0) amt, IFNULL(SUM(s.profit),0) profit
                FROM sales s LEFT JOIN pos_counters pc ON pc.id=s.counter_id
                WHERE s.ts LIKE ? AND s.refunded=0
                GROUP BY s.counter_id ORDER BY amt DESC""",
        (today_start() + "%",)).fetchall()]
    return render_template("shift.html", cur=cur, day_cash=day_cash,
                           counters=counters, ctr_today=ctr_today,
                           uname=session["uname"], active="shift",
                           shop=setting("shop_name", "Karachi Haleem"))


# ---------------- settings (admin only) ----------------
def printer_list():
    import subprocess
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "(Get-Printer).Name"],
            capture_output=True, text=True, timeout=15,
            creationflags=CREATE_NO_WINDOW).stdout
        return [l.strip() for l in out.splitlines() if l.strip()]
    except Exception:
        return []


@app.route("/settings", methods=["GET", "POST"])
@login_required("users")
def settings_page():
    d = db()
    if request.method == "POST":
        for k in ("shop_name", "printer", "receipt_copy", "company_name",
                  "company_address", "company_phone", "ui_theme",
                  "loyalty_rate", "loyalty_value", "loyalty_redeem_cap"):
            if k in request.form:
                v = request.form[k].strip()
                d.execute("INSERT INTO settings(key,val) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET val=?",
                          (k, v, v))
        if "dashk" in request.form:
            v = json.dumps(request.form.getlist("dashk"))
            d.execute("INSERT INTO settings(key,val) VALUES('dash_kpis',?) "
                      "ON CONFLICT(key) DO UPDATE SET val=?", (v, v))
        d.commit()
        _audit("settings", "saved")
        flash("Settings saved.", "success")
        return redirect(url_for("settings_page") + "#general")
    pr = {r["key"]: r["val"] for r in d.execute("SELECT key,val FROM settings").fetchall()}
    menu = [dict(r) for r in d.execute(
        "SELECT * FROM products WHERE active=1 ORDER BY id DESC").fetchall()]
    deals = [dict(r) for r in d.execute("SELECT * FROM deals ORDER BY id DESC").fetchall()]
    tables = [dict(r) for r in d.execute("SELECT * FROM rest_tables ORDER BY tno").fetchall()]
    waiters = [dict(r) for r in d.execute("SELECT * FROM waiters ORDER BY name").fetchall()]
    drules = [dict(r) for r in d.execute("SELECT * FROM disc_rules ORDER BY id").fetchall()]
    riders = [dict(r) for r in d.execute("SELECT * FROM riders ORDER BY name").fetchall()]
    counters = [dict(r) for r in d.execute(
        "SELECT * FROM pos_counters WHERE active=1 ORDER BY id").fetchall()]
    branches = [dict(r) for r in d.execute("SELECT * FROM inv_branch ORDER BY id").fetchall()]
    prodcats = [r["category"] for r in d.execute(
        "SELECT DISTINCT category FROM products WHERE active=1 AND category!='Deal' ORDER BY category").fetchall()]
    tprinters = [dict(r) for r in d.execute(
        "SELECT * FROM pos_printers ORDER BY is_default DESC, id").fetchall()]
    pdepts = [dict(r) for r in d.execute("SELECT * FROM inv_dept ORDER BY name").fetchall()]
    catmap = {r["cat"]: r["dept_id"] for r in d.execute("SELECT cat, dept_id FROM cat_dept").fetchall()}
    try:
        kpis = set(json.loads(pr.get("dash_kpis", "") or "[]") or [])
    except Exception:
        kpis = set()
    return render_template("settings.html", pr=pr, printers=printer_list(),
                           kpis=kpis,
                           menu=menu, deals=deals, tables=tables, waiters=waiters,
                           drules=drules, riders=riders, prodcats=prodcats,
                           counters=counters, branches=branches,
                           tprinters=tprinters, pdepts=pdepts, catmap=catmap,
                           winprinters=_win_printers(),
                           uname=session["uname"], active="settings",
                           shop=setting("shop_name", "Karachi Haleem"))


# ---------------- settings: menu add (picture ke sath) ----------------
def _next_barcode(prefix="KH"):
    d = db()
    n = d.execute("SELECT COUNT(*) n FROM products").fetchone()["n"]
    while True:
        n += 1
        bc = "%s%03d" % (prefix, n)
        if not d.execute("SELECT 1 FROM products WHERE barcode=?", (bc,)).fetchone():
            return bc


@app.route("/menu_add", methods=["POST"])
@login_required("users")
def menu_add():
    f = request.form
    name = f.get("name", "").strip()
    if not name:
        flash("Item name is required.", "danger")
        return redirect(url_for("settings_page") + "#menu")
    bc = f.get("barcode", "").strip() or _next_barcode()
    d = db()
    d.execute("""INSERT INTO products(barcode,name,category,unit,buy_price,sell_price,stock,low_stock)
                 VALUES(?,?,?,?,?,?,?,?)""",
              (bc, name, f.get("category", "").strip() or "Menu", f.get("unit", "pack") or "pcs",
               float(f.get("buy_price", 0) or 0), float(f.get("sell_price", 0) or 0),
               float(f.get("stock", 999) or 0), float(f.get("low_stock", 10) or 5)))
    # picture upload -> dish_dir (exe ke paas mehfooz)
    pic = request.files.get("picture")
    os.makedirs(DISH_DIR, exist_ok=True)
    if pic and pic.filename:
        ext = os.path.splitext(pic.filename)[1].lower() or ".png"
        if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
            ext = ".png"
        pic.save(os.path.join(DISH_DIR, bc + ext))
        # only the same-name image shows in the POS grid (.png expected)
        if ext != ".png":
            try:
                from PIL import Image  # Pillow mojood ho to convert
                Image.open(os.path.join(DISH_DIR, bc + ext)).convert("RGB").save(
                    os.path.join(DISH_DIR, bc + ".png"))
                os.remove(os.path.join(DISH_DIR, bc + ext))
            except Exception:
                flash("Image could not be converted to PNG - JPG will work fine.", "warning")
    d.commit()
    flash("Item '%s' added (with picture)." % name, "success")
    return redirect(url_for("settings_page") + "#menu")


@app.route("/menu_edit/<int:pid>", methods=["POST"])
@login_required("users")
def menu_edit(pid):
    f = request.form
    d = db()
    d.execute("""UPDATE products SET name=?, sell_price=?, stock=?, low_stock=? WHERE id=?""",
              (f.get("name", "").strip(), float(f.get("sell_price", 0) or 0),
               float(f.get("stock", 0) or 0), float(f.get("low_stock", 5) or 5), pid))
    pic = request.files.get("picture")
    if pic and pic.filename:
        bc = d.execute("SELECT barcode FROM products WHERE id=?", (pid,)).fetchone()["barcode"]
        os.makedirs(DISH_DIR, exist_ok=True)
        pic.save(os.path.join(DISH_DIR, bc + ".png"))
    d.commit()
    return redirect(url_for("settings_page") + "#menu")


@app.route("/menu_del/<int:pid>")
@login_required("users")
def menu_del(pid):
    d = db()
    d.execute("UPDATE products SET active=0 WHERE id=?", (pid,))
    d.commit()
    return redirect(url_for("settings_page") + "#menu")


# ---------------- settings: tax & discount ----------------
@app.route("/tax_save", methods=["POST"])
@login_required("users")
def tax_save():
    f = request.form
    d = db()
    for k in ("tax_cash", "tax_card", "disc_default", "disc_open_type", "disc_open_cap",
              "loyalty_rate", "loyalty_value", "loyalty_redeem_cap"):
        if k in f:
            v = f[k].strip()
            d.execute("INSERT INTO settings(key,val) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET val=?",
                      (k, v, v))
    d.commit()
    flash("Tax / Discount saved.", "success")
    return redirect(url_for("settings_page") + "#tax")


@app.route("/drule_add", methods=["POST"])
@login_required("users")
def drule_add():
    f = request.form
    name = f.get("name", "").strip()
    pct = float(f.get("pct", 0) or 0)
    if name and pct > 0:
        d = db()
        d.execute("INSERT INTO disc_rules(name,kind,pct,target) VALUES(?,?,?,?)",
                  (name, f.get("kind", "bank"), pct, f.get("target", "").strip()))
        d.commit()
        flash("Discount rule added: %s %g%%" % (name, pct), "success")
    return redirect(url_for("settings_page") + "#tax")


@app.route("/drule_del/<int:did>")
@login_required("users")
def drule_del(did):
    db().execute("DELETE FROM disc_rules WHERE id=?", (did,))
    db().commit()
    return redirect(url_for("settings_page") + "#tax")


# ---------------- settings: riders (delivery) ----------------
@app.route("/rider_add", methods=["POST"])
@login_required("users")
def rider_add():
    name = request.form.get("name", "").strip()
    if name:
        d = db()
        d.execute("INSERT INTO riders(name) VALUES(?)", (name,))
        d.commit()
        flash("Rider '%s' added." % name, "success")
    return redirect(url_for("settings_page") + "#waiters")


@app.route("/rider_del/<int:rid>")
@login_required("users")
def rider_del(rid):
    d = db()
    d.execute("DELETE FROM riders WHERE id=?", (rid,))
    d.commit()
    return redirect(url_for("settings_page") + "#waiters")


# ---------------- settings: deals (combo) ----------------
@app.route("/deal_add", methods=["POST"])
@login_required("users")
def deal_add():
    f = request.form
    name = f.get("name", "").strip()
    price = float(f.get("price", 0) or 0)
    if not name or price <= 0:
        flash("Deal name and price are both required.", "danger")
        return redirect(url_for("settings_page") + "#deals")
    d = db()
    bc = _next_barcode("DH")
    d.execute("""INSERT INTO products(barcode,name,category,unit,buy_price,sell_price,stock,low_stock)
                 VALUES(?,?,?,?,?,?,?,?)""",
              (bc, "DEAL: " + name, "Deal", "deal", 0, price, 999, 5))
    pid = d.execute("SELECT last_insert_rowid() id").fetchone()["id"]
    d.execute("INSERT INTO deals(name,price,pid) VALUES(?,?,?)",
              (name, price, pid))
    d.commit()
    flash("Deal '%s' (Rs %s) added to POS." % (name, price), "success")
    return redirect(url_for("settings_page") + "#deals")


@app.route("/deal_del/<int:did>")
@login_required("users")
def deal_del(did):
    d = db()
    r = d.execute("SELECT pid FROM deals WHERE id=?", (did,)).fetchone()
    if r and r["pid"]:
        d.execute("UPDATE products SET active=0 WHERE id=?", (r["pid"],))
    d.execute("DELETE FROM deals WHERE id=?", (did,))
    d.commit()
    return redirect(url_for("settings_page") + "#deals")


# ---------------- settings: tables ----------------
@app.route("/table_add", methods=["POST"])
@login_required("users")
def table_add():
    f = request.form
    zone = f.get("zone", "").strip() or "Front"
    qty = max(1, min(50, int(float(f.get("qty", 1) or 1))))
    d = db()
    nxt = d.execute("SELECT IFNULL(MAX(tno),0)+1 n FROM rest_tables").fetchone()["n"]
    for i in range(qty):
        d.execute("INSERT INTO rest_tables(tno,zone) VALUES(?,?)", (nxt + i, zone))
    d.commit()
    flash("%d table(s) added to zone '%s'." % (qty, zone), "success")
    return redirect(url_for("settings_page") + "#tables")


@app.route("/table_del/<int:tno>")
@login_required("users")
def table_del(tno):
    d = db()
    d.execute("DELETE FROM rest_tables WHERE tno=?", (tno,))
    d.commit()
    return redirect(url_for("settings_page") + "#tables")


# ---------------- settings: waiters ----------------
@app.route("/waiter_add", methods=["POST"])
@login_required("users")
def waiter_add():
    name = request.form.get("name", "").strip()
    if name:
        d = db()
        d.execute("INSERT INTO waiters(name) VALUES(?)", (name,))
        d.commit()
        flash("Waiter '%s' added." % name, "success")
    return redirect(url_for("settings_page") + "#waiters")


@app.route("/waiter_save/<int:wid>", methods=["POST"])
@login_required("users")
def waiter_save(wid):
    f = request.form
    d = db()
    d.execute("UPDATE waiters SET name=?, active=? WHERE id=?",
              (f.get("name", "").strip(), 1 if f.get("active") else 0, wid))
    d.commit()
    return redirect(url_for("settings_page") + "#waiters")


@app.route("/waiter_del/<int:wid>")
@login_required("users")
def waiter_del(wid):
    d = db()
    d.execute("DELETE FROM waiters WHERE id=?", (wid,))
    d.commit()
    return redirect(url_for("settings_page") + "#waiters")


@app.route("/print_test", methods=["POST"])
@login_required("users")
def print_test():
    import subprocess
    pname = request.form.get("name", "")
    txt = "\n".join(["=" * 28, "  KARACHI HALEEM", "=" * 28, "TEST PRINT", datetime.now().strftime("%d-%m-%Y %H:%M"), "=" * 28]) + "\n"
    try:
        pf = os.path.join(tempfile.gettempdir(), "rms_test.txt")
        open(pf, "w", encoding="cp437", errors="replace").write(txt)
        subprocess.run(["cmd", "/c", "print", "/d:" + (pname or "%browser%"), pf],
                       capture_output=True, timeout=20, creationflags=CREATE_NO_WINDOW)
        flash("Test print sent: %s" % (pname or "default"), "success")
    except Exception as e:
        flash("Printer error: %s" % e, "danger")
    return redirect(url_for("settings_page"))



@app.route("/owner")
@login_required()
def owner():
    c = db()
    td = today_start()
    s1 = c.execute("SELECT IFNULL(SUM(total),0) a, IFNULL(SUM(profit),0) p, COUNT(*) n FROM sales WHERE ts LIKE ?",
                   (td + "%",)).fetchone()
    low = c.execute("SELECT name, stock FROM products WHERE stock<=low_stock AND active=1").fetchall()
    week = c.execute("SELECT substr(ts,1,10) d, SUM(total) t FROM sales WHERE ts>=? GROUP BY d",
                     ((datetime.now()-timedelta(days=6)).strftime("%Y-%m-%d"),)).fetchall()
    return render_template("owner.html", s1=s1, low=low, week=week,
                           now=datetime.now().strftime("%d %b %I:%M %p"),
                           shop=setting("shop_name", "RMS Solution"))




# ---------------- mobile app (PWA: phone par /m kholo) ----------------
@app.route("/m")
@login_required()
def mobile_page():
    return render_template("mobile.html",
                           shop=setting("shop_name", "Karachi Haleem"),
                           uname=session["uname"], role=session["role"])


def _m_report(d, kind, month=None):
    """(title, subtitle, headers, rows) - mobile report / PDF data."""
    if kind == "pnl":
        month = month or datetime.now().strftime("%Y-%m")
        like = month + "%"
        rev = d.execute("SELECT IFNULL(SUM(total),0) a, IFNULL(SUM(discount),0) dsc,"
                        " COUNT(*) n FROM sales WHERE ts LIKE ? AND refunded=0",
                        (like,)).fetchone()
        cogs = d.execute("SELECT IFNULL(SUM(si.qty*si.buy_price),0) FROM sale_items si"
                         " JOIN sales s ON s.id=si.sale_id"
                         " WHERE s.ts LIKE ? AND s.refunded=0", (like,)).fetchone()[0]
        exp = d.execute("SELECT IFNULL(SUM(amount),0) FROM expenses WHERE ts LIKE ?",
                        (like,)).fetchone()[0]
        pay = d.execute("SELECT IFNULL(SUM(net),0) FROM pay_run"
                        " WHERE month=? AND paid_flag=1", (month,)).fetchone()[0]
        gross = round(rev["a"] - cogs, 2)
        net = round(gross - exp - pay, 2)
        rows = [["Gross Revenue (%d bills)" % rev["n"], rev["a"]],
                ["Discounts given", rev["dsc"]],
                ["Cost of Goods Sold", cogs],
                ["Gross Profit", gross],
                ["Expenses", exp],
                ["Salaries paid", pay],
                ["NET PROFIT", net]]
        return "P & L Report", month, ["Item", "Rs"], rows
    if kind == "top30":
        frm = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
        rows = [list(r) for r in d.execute(
            """SELECT si.name, SUM(si.qty), SUM(si.qty*si.price)
               FROM sale_items si JOIN sales s ON s.id=si.sale_id
               WHERE s.ts>=? GROUP BY si.name ORDER BY 3 DESC LIMIT 50""",
            (frm,)).fetchall()]
        return "Top Products (30 days)", frm, ["Product", "Qty", "Sales Rs"], rows
    if kind == "sales7":
        frm = (datetime.now() - timedelta(days=6)).strftime("%Y-%m-%d")
        rows = [list(r) for r in d.execute(
            "SELECT substr(ts,1,10), SUM(total), SUM(profit), COUNT(*)"
            " FROM sales WHERE ts>=? GROUP BY substr(ts,1,10) ORDER BY 1 DESC",
            (frm,)).fetchall()]
        return "Sales - Last 7 Days", frm, ["Date", "Sales Rs", "Profit Rs", "Bills"], rows
    if kind == "exp30":
        frm = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
        rows = [list(r) for r in d.execute(
            "SELECT title, SUM(amount), COUNT(*) FROM expenses WHERE ts>=?"
            " GROUP BY title ORDER BY 2 DESC LIMIT 50", (frm,)).fetchall()]
        tot = sum(r[1] for r in rows)
        rows.append(["TOTAL", tot, ""])
        return "Expenses (30 days)", frm, ["Title", "Amount Rs", "Entries"], rows
    if kind == "wast30":
        frm = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
        rows = [list(r) for r in d.execute(
            """SELECT IFNULL(ic.name,'-'), SUM(l.bqty), SUM(l.val)
               FROM inv_wastage_ln l JOIN inv_wastage g ON g.id=l.was_id
               JOIN inv_items i ON i.id=l.item_id
               LEFT JOIN inv_cat ic ON ic.id=i.cat_id
               WHERE substr(g.ts,1,10)>=? GROUP BY i.cat_id ORDER BY 3 DESC""",
            (frm,)).fetchall()]
        return "Wastage by Category (30 days)", frm, ["Category", "Qty", "Value Rs"], rows
    if kind == "stock":
        rows = [list(r) for r in d.execute(
            "SELECT name, IFNULL(stock,0), unit, sell_price FROM products"
            " WHERE active=1 ORDER BY name").fetchall()]
        return "Stock - Finished Products", datetime.now().strftime("%Y-%m-%d"),             ["Product", "Stock", "Unit", "Price Rs"], rows
    if kind == "lowstock":
        rows = [list(r) for r in d.execute(
            "SELECT name, IFNULL(stock,0), unit, low_stock FROM products"
            " WHERE stock<=low_stock AND active=1 ORDER BY stock").fetchall()]
        return "Low Stock Items", datetime.now().strftime("%Y-%m-%d"),             ["Product", "Stock", "Unit", "Min"], rows
    return "Report", "", [], []


@app.route("/m/api/reports/<kind>")
@login_required()
def m_report_api(kind):
    d = db()
    month = request.args.get("month") or None
    title, sub, headers, rows = _m_report(d, kind, month)
    return jsonify(title=title, sub=sub, headers=headers, rows=rows)


@app.route("/m/pdf/<kind>")
@login_required()
def m_pdf(kind):
    d = db()
    month = request.args.get("month") or None
    title, sub, headers, rows = _m_report(d, kind, month)
    shop = setting("shop_name", "Karachi Haleem")
    return render_template("mobile_pdf.html", title=title, sub=sub,
                           headers=headers, rows=rows, kind=kind,
                           shop=shop, uname=session["uname"])


@app.route("/m/api/data")
@login_required()
def m_data():
    c = db()
    td = today_start()
    s1 = c.execute("SELECT IFNULL(SUM(total),0) a, IFNULL(SUM(profit),0) p,"
                   " COUNT(*) n FROM sales WHERE ts LIKE ?", (td + "%",)).fetchone()
    exp = c.execute("SELECT IFNULL(SUM(amount),0) FROM expenses WHERE ts LIKE ?",
                    (td + "%",)).fetchone()[0]
    month = datetime.now().strftime("%Y-%m")
    mrev = c.execute("SELECT IFNULL(SUM(total),0) a, COUNT(*) n FROM sales"
                     " WHERE ts LIKE ? AND refunded=0", (month + "%",)).fetchone()
    mcogs = c.execute("SELECT IFNULL(SUM(si.qty*si.buy_price),0) FROM sale_items si"
                      " JOIN sales s ON s.id=si.sale_id"
                      " WHERE s.ts LIKE ? AND s.refunded=0", (month + "%",)).fetchone()[0]
    mexp = c.execute("SELECT IFNULL(SUM(amount),0) FROM expenses WHERE ts LIKE ?",
                     (month + "%",)).fetchone()[0]
    mpay = c.execute("SELECT IFNULL(SUM(net),0) FROM pay_run"
                     " WHERE month=? AND paid_flag=1", (month,)).fetchone()[0]
    d7 = [dict(r) for r in c.execute(
        "SELECT substr(ts,1,10) d, SUM(total) t, SUM(profit) p FROM sales"
        " WHERE ts>=? GROUP BY d ORDER BY d",
        ((datetime.now() - timedelta(days=6)).strftime("%Y-%m-%d"),)).fetchall()]
    top = [dict(r) for r in c.execute(
        """SELECT si.name n, SUM(si.qty) q, SUM(si.qty*si.price) a
           FROM sale_items si JOIN sales s ON s.id=si.sale_id
           WHERE s.ts>=? GROUP BY si.name ORDER BY a DESC LIMIT 5""",
        ((datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d"),)).fetchall()]
    low = [dict(r) for r in c.execute(
        "SELECT name, stock, unit FROM products WHERE stock<=low_stock AND active=1"
        " ORDER BY stock LIMIT 10").fetchall()]
    kpay = [dict(r) for r in c.execute(
        "SELECT method, SUM(paid) amt, COUNT(*) n FROM sales WHERE ts LIKE ?"
        " GROUP BY method", (td + "%",)).fetchall()]
    due = c.execute("SELECT IFNULL(SUM(CASE WHEN kind='debit' THEN amount"
                    " ELSE -amount END),0) FROM khata_trx").fetchone()[0]
    npro = c.execute("SELECT COUNT(*) FROM products WHERE active=1").fetchone()[0]
    cust = c.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
    mnet = round(mrev["a"] - mcogs - mexp - mpay, 2)
    return jsonify(
        today=dict(sales=s1["a"], profit=s1["p"], bills=s1["n"], exp=exp),
        month=dict(sales=mrev["a"], bills=mrev["n"], net=mnet),
        d7=d7, top=top, low=low, kpay=kpay, khata_due=due,
        counts=dict(products=npro, customers=cust))


@app.route("/m/api/menu")
@login_required()
def m_menu():
    rows = [dict(r) for r in db().execute(
        "SELECT id, name, sell_price, category, stock, barcode FROM products"
        " WHERE active=1 ORDER BY name").fetchall()]
    return jsonify(rows=rows)


@app.route("/m/api/stock")
@login_required()
def m_stock():
    c = db()
    prods = [dict(r) for r in c.execute(
        "SELECT name, stock, unit, sell_price FROM products"
        " WHERE active=1 ORDER BY name").fetchall()]
    raw = [dict(r) for r in c.execute(
        """SELECT i.name, i.pu, (IFNULL(t.qin,0)-IFNULL(t.qout,0)) bal
           FROM inv_items i
           LEFT JOIN (SELECT item_id, SUM(inqty) qin, SUM(outqty) qout
                      FROM inv_trx GROUP BY item_id) t ON t.item_id=i.id
           ORDER BY i.name""").fetchall()]
    recs = []
    for r in c.execute("SELECT r.id, r.name, r.product_id FROM inv_recipe r WHERE active=1").fetchall():
        ln = c.execute("""SELECT l.bqty, (IFNULL(t.qin,0)-IFNULL(t.qout,0)) bal
                          FROM inv_recipe_ln l JOIN inv_items i ON i.id=l.item_id
                          LEFT JOIN (SELECT item_id, SUM(inqty) qin, SUM(outqty) qout
                                     FROM inv_trx GROUP BY item_id) t ON t.item_id=i.id
                          WHERE l.rec_id=?""", (r["id"],)).fetchall()
        cans = None
        for x in ln:
            if x["bqty"]:
                v = (x["bal"] or 0) / x["bqty"]
                cans = v if cans is None else min(cans, v)
        pname = c.execute("SELECT name FROM products WHERE id=?",
                          (r["product_id"],)).fetchone()
        recs.append(dict(name=r["name"], product=(pname["name"] if pname else "-"),
                         cans=int(cans) if cans is not None else None))
    return jsonify(products=prods, raw=raw, recipes=recs)




# ---------------- KDS (Kitchen Display) + CDS (Customer Display) ----------------
def _kds_rows(d):
    rows = [dict(r) for r in d.execute(
        """SELECT * FROM pending_orders WHERE status='kot'
           AND IFNULL(kds_done,'')='' ORDER BY id""").fetchall()]
    done = [dict(r) for r in d.execute(
        """SELECT * FROM pending_orders WHERE status='kot'
           AND IFNULL(kds_done,'')!='' ORDER BY id DESC LIMIT 24""").fetchall()]
    for r in rows + done:
        try:
            r["items"] = json.loads(r["items"] or "[]")
        except Exception:
            r["items"] = []
    return rows, done


@app.route("/kds")
@login_required()
def kds_page():
    d = db()
    rows, done = _kds_rows(d)
    return render_template("kds.html", rows=rows, done=done,
                           shop=setting("shop_name", "Karachi Haleem"))


@app.route("/api/kds/list")
@login_required()
def kds_list():
    d = db()
    rows, done = _kds_rows(d)
    for r in rows:
        r["items"] = r["items"][:40]
    for r in done:
        r["items"] = r["items"][:40]
    return jsonify(rows=rows, done=done, now=now_str())


@app.route("/api/kds/done", methods=["POST"])
@login_required()
def kds_done():
    j = request.get_json()
    pid = int(j.get("pid", 0) or 0)
    flag = bool(j.get("done", True))
    d = db()
    d.execute("UPDATE pending_orders SET kds_done=? WHERE id=? AND status='kot'",
              (now_str() if flag else "", pid))
    d.commit()
    _audit("kds", ("done " if flag else "undo ") + str(pid))
    return jsonify(ok=1)


@app.route("/cds")
@login_required()
def cds_page():
    return render_template("cds.html",
                           shop=setting("shop_name", "Karachi Haleem"))


@app.route("/api/cds/push", methods=["POST"])
@login_required()
def cds_push():
    j = request.get_json()
    items = [{"name": str(x.get("name", ""))[:40], "qty": x.get("qty", 0),
              "price": x.get("price", 0)} for x in (j.get("items") or [])[:30]]
    v = json.dumps({"items": items, "total": round(j.get("total", 0) or 0, 2),
                    "ts": now_str()})
    d = db()
    d.execute("INSERT INTO settings(key,val) VALUES('cds_state',?) "
              "ON CONFLICT(key) DO UPDATE SET val=?", (v, v))
    d.commit()
    return jsonify(ok=1)


@app.route("/api/cds/get")
@login_required()
def cds_get():
    row = db().execute("SELECT val FROM settings WHERE key='cds_state'").fetchone()
    try:
        st = json.loads(row["val"]) if row else {}
    except Exception:
        st = {}
    return jsonify(st=st)


def kill_stale_8765():


    """Old servers sitting on port 8765 (dev python or an old exe)
    close them yourself - otherwise two servers will conflict ORR
    settle/checkout requests would hit old code and fail."""
    if sys.platform != "win32":
        return
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-NetTCPConnection -LocalPort 8765 -State Listen "
         "| Select-Object -ExpandProperty OwningProcess -Unique"],
        capture_output=True, creationflags=CREATE_NO_WINDOW)
    me = os.getpid()
    for tok in (out.stdout or b"").decode(errors="ignore").split():
        try:
            pid = int(tok)
        except ValueError:
            continue
        if pid in (me, 0):
            continue
        subprocess.run(["taskkill", "/F", "/PID", str(pid), "/T"],
                       capture_output=True, creationflags=CREATE_NO_WINDOW)
        print("old server PID %d stopped (port 8765)" % pid)


if __name__ == "__main__":
    if not os.path.isfile(demo_db_file()):
        create_demo_db()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8765)), debug=False)
