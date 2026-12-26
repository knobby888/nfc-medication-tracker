"""Local flower inventory. Weights are integer half-gram units; timestamps are UTC."""
import csv, io, os, sqlite3, hmac, hashlib, math, secrets, tempfile, time, fcntl, logging, json, re, zipfile, stat, shutil
from collections import defaultdict
from contextlib import contextmanager, closing
from datetime import date, datetime, timedelta, timezone
from calendar import monthrange
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from zoneinfo import ZoneInfo
from flask import Flask, request, redirect, render_template, jsonify, Response, abort, url_for, flash
from itsdangerous import URLSafeTimedSerializer, BadSignature

app = Flask(__name__)
ROOT = Path(os.environ.get("TRACKER_DATA", "/data"))
ROOT.mkdir(parents=True, exist_ok=True)
DB = ROOT / "tracker.db"
KEY = os.environ["SCAN_KEY"]
# The dashboard is password-free on the trusted LAN. Form/session secrets
# are derived separately from the existing scan key, without exposing it.
CSRF = hmac.new(KEY.encode(), b"tracker-v2-form", hashlib.sha256).hexdigest()
app.secret_key = hmac.new(KEY.encode(), b"tracker-session", hashlib.sha256).digest()
app.config.update(MAX_CONTENT_LENGTH=4*1024*1024, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict")
TZ = ZoneInfo("Europe/London")
log = logging.getLogger(__name__)

def now():
    return datetime.now(timezone.utc)

def local_today():
    return now().astimezone(TZ).date()

def event_day(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).replace(tzinfo=timezone.utc).astimezone(TZ).date()

def product_states(c):
    return {r["id"]:dict(r) for r in c.execute("SELECT * FROM products")}

@contextmanager
def ledger_action(c):
    """Capture reversible atomic changes. No product/history rows are deleted."""
    before=product_states(c)
    flags={r["id"]:r["undone"] for r in c.execute("SELECT id,undone FROM events")}
    last=max(flags,default=0)
    yield
    rows=c.execute("SELECT id,product FROM events WHERE id>? ORDER BY id",(last,)).fetchall()
    if not rows: return
    after=product_states(c)
    ids={r["product"] for r in rows}|{i for i in before.keys()|after.keys() if before.get(i)!=after.get(i)}
    changed_flags={r["id"]:[flags[r["id"]],r["undone"]] for r in c.execute("SELECT id,undone FROM events WHERE id<=?",(last,))
                   if r["id"] in flags and flags[r["id"]]!=r["undone"]}
    action=c.execute("INSERT INTO ledger_actions(before_json,after_json,flags_json) VALUES(?,?,?)",
                     (json.dumps({i:before.get(i) for i in ids}),json.dumps({i:after.get(i) for i in ids}),json.dumps(changed_flags))).lastrowid
    c.execute("UPDATE events SET action_id=? WHERE id>?",(action,last))

@contextmanager
def db(write=False,track=False):
    with database_gate(), closing(sqlite3.connect(DB, timeout=30)) as c:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        with c:
            c.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if write and track:
                with ledger_action(c): yield c
            else: yield c

@contextmanager
def database_gate(exclusive=False):
    # All worker transactions participate; restores also hold the maintenance
    # lock, so no scan, CSV snapshot or backup can race the replacement.
    with open(ROOT / ".database.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield

@contextmanager
def maintenance_lock():
    with open(ROOT / ".maintenance.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield

def atomic_backup(path):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".backup-")
    os.close(fd)
    try:
        with closing(sqlite3.connect(DB, timeout=30)) as source, closing(sqlite3.connect(tmp)) as dest:
            source.backup(dest)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

def migrate():
    # Lock against other Gunicorn workers and the maintenance process.
    with maintenance_lock():
        if DB.exists() and not (ROOT / "pre-analytics.db").exists():
            with closing(sqlite3.connect(DB)) as check:
                existing = {r[1] for r in check.execute("PRAGMA table_info(products)")}
            if existing and "original_tag" not in existing:
                atomic_backup(ROOT / "pre-analytics.db")
        with db(True) as c:
            c.execute("CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY,tag TEXT UNIQUE,name TEXT,remaining INTEGER,price REAL)")
            c.execute("CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,product INTEGER,delta INTEGER,time TEXT DEFAULT CURRENT_TIMESTAMP,undone INTEGER DEFAULT 0)")
            c.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT)")
            additions = {
                "products": {"archived":"INTEGER DEFAULT 0", "original_tag":"TEXT", "manufacturer":"TEXT DEFAULT ''",
                             "thc":"TEXT DEFAULT ''", "cbd":"TEXT DEFAULT ''", "batch":"TEXT DEFAULT ''",
                             "rating":"INTEGER DEFAULT 0", "notes":"TEXT DEFAULT ''", "purchased":"TEXT", "cycle_id":"INTEGER",
                             "start_units":"INTEGER DEFAULT 20", "import_opening":"INTEGER DEFAULT 0", "workbook_ref":"TEXT", "restocked_from":"INTEGER", "cancelled":"INTEGER NOT NULL DEFAULT 0"},
                "events": {"kind":"TEXT DEFAULT 'legacy'", "cost":"REAL", "before_units":"INTEGER", "after_units":"INTEGER",
                           "product_name":"TEXT", "tag_snapshot":"TEXT", "price_snapshot":"REAL", "manufacturer_snapshot":"TEXT",
                           "thc_snapshot":"TEXT", "cbd_snapshot":"TEXT", "batch_snapshot":"TEXT", "reverses":"INTEGER",
                           "start_snapshot":"INTEGER", "cycle_snapshot":"INTEGER", "detail":"TEXT DEFAULT ''", "action_id":"INTEGER"},
            }
            for table, columns in additions.items():
                existing = {row["name"] for row in c.execute(f"PRAGMA table_info({table})")}
                for column, definition in columns.items():
                    if column not in existing:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            c.execute("CREATE TABLE IF NOT EXISTS cycles(id INTEGER PRIMARY KEY,start TEXT NOT NULL,end TEXT NOT NULL,delivery TEXT NOT NULL,allowance_units INTEGER,notes TEXT DEFAULT '')")
            c.execute("CREATE TABLE IF NOT EXISTS expenses(id INTEGER PRIMARY KEY,date TEXT NOT NULL,category TEXT NOT NULL,description TEXT NOT NULL,pence INTEGER NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS ledger_actions(id INTEGER PRIMARY KEY,before_json TEXT NOT NULL,after_json TEXT NOT NULL,flags_json TEXT NOT NULL)")
            c.execute("CREATE INDEX IF NOT EXISTS events_action_id ON events(action_id)")
            c.execute("""CREATE TABLE IF NOT EXISTS pending_scans(
                nonce TEXT PRIMARY KEY, product INTEGER NOT NULL, tag TEXT NOT NULL,
                created INTEGER NOT NULL, outcome TEXT)""")
            c.execute("CREATE INDEX IF NOT EXISTS pending_scan_tag ON pending_scans(tag,created)")
            c.execute("""CREATE TABLE IF NOT EXISTS historical_usage_imports(
                id INTEGER PRIMARY KEY, total_grams TEXT NOT NULL, source TEXT NOT NULL,
                imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, mode TEXT NOT NULL,
                cutoff_event_id INTEGER NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS historical_purchase_imports(
                id INTEGER PRIMARY KEY, total_pence INTEGER NOT NULL, source TEXT NOT NULL,
                imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, mode TEXT NOT NULL,
                cutoff_product_id INTEGER NOT NULL)""")
            # A cancelled replacement must not prevent a later genuine restock.
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS products_live_restock_source ON products(restocked_from) WHERE restocked_from IS NOT NULL AND cancelled=0")
            c.execute("DROP INDEX IF EXISTS products_restock_source")
            c.execute("CREATE INDEX IF NOT EXISTS events_product_time ON events(product,time)")
            for p in c.execute("SELECT id,tag,archived FROM products WHERE original_tag IS NULL AND tag IS NOT NULL").fetchall():
                tag = p["tag"]
                if p["archived"] and tag and tag.startswith(f"archived:{p['id']}:"):
                    tag = tag.split(":",2)[2]
                c.execute("UPDATE products SET original_tag=? WHERE id=?", (tag,p["id"]))
                c.execute("""INSERT INTO events(product,delta,kind,after_units,product_name,tag_snapshot,price_snapshot,
                    manufacturer_snapshot,thc_snapshot,cbd_snapshot,batch_snapshot,start_snapshot,cycle_snapshot,detail)
                    SELECT id,0,'opening',remaining,name,original_tag,price,manufacturer,thc,cbd,batch,start_units,cycle_id,
                    'Balance at upgrade; prior balance not reconstructed' FROM products WHERE id=?""",(p["id"],))
migrate()

def same(a,b):
    return hmac.compare_digest((a or "").encode(), b.encode())

def kiosk_secret(c):
    row=c.execute("SELECT value FROM settings WHERE key='kiosk_read_key'").fetchone()
    return row["value"] if row else None

@app.before_request
def protect_requests():
    if request.endpoint=="restore_preview": request.max_content_length=33*1024*1024
    # Keep previously issued kiosk links revocable even without a dashboard login.
    if request.endpoint in ("kiosk_view","kiosk_data") and request.view_args.get("token") is not None:
        token=request.view_args["token"]
        with db() as c: saved=kiosk_secret(c)
        if not saved or not same(token,saved): abort(404,"Kiosk link unavailable")
        return
    if request.endpoint == "scan":
        if not same(request.headers.get("X-Scan-Key"), KEY): abort(403)
    elif request.endpoint=="scan_confirmation":
        pass  # This endpoint checks its signed, single-use scan capability.
    elif request.method == "POST":
        # The LAN dashboard is open, but cross-site form submissions still
        # require the form token. The scan endpoint keeps its original key.
        if not same(request.form.get("csrf"), CSRF): abort(403)

@app.after_request
def finish(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    if request.method == "POST" and 200 <= response.status_code < 400 and not (request.endpoint=="scan" and request.args.get("display")=="1"):
        try: maintain()
        except Exception: app.logger.exception("CSV refresh failed; maintenance will retry")
    return response

def clean(name, limit=200, required=False):
    value = request.form.get(name, "").strip()
    if len(value)>limit or (required and not value): abort(400, f"Invalid {name}")
    return value

def number(name, maximum, default=None):
    value = request.form.get(name, "")
    if value == "" and default is not None: return default
    try: n = Decimal(value)
    except InvalidOperation: abort(400, f"Invalid {name}")
    if not n.is_finite() or not 0 <= n <= maximum: abort(400, f"Invalid {name}")
    return n

def units(name, maximum=100, default=None):
    n = number(name, maximum, default)
    if n is None or n*2 != int(n*2): abort(400, "Use 0.5g increments")
    return int(n*2)

def money(name):
    n = number(name, 100000, Decimal("0"))
    if n*100 != int(n*100): abort(400, "Use pounds and pence")
    return int(n*100)

def form_date(name, optional=False):
    value = clean(name, 10)
    if optional and not value: return None
    try:
        parsed=date.fromisoformat(value)
        if not 1900<=parsed.year<=2100: raise ValueError
        return parsed.isoformat()
    except ValueError: abort(400, f"Invalid {name}")

def optional_pct(name):
    if not request.form.get(name, "").strip(): return ""
    return str(number(name, 100))

def get_product(c, ident, active=True):
    p = c.execute("SELECT * FROM products WHERE id=? AND cancelled=0" + (" AND archived=0" if active else ""), (ident,)).fetchone()
    if not p: abort(404, "Container not found")
    return dict(p)

def record(c, p, kind, delta, before, after, cost=None, reverses=None, detail=""):
    return c.execute("""INSERT INTO events(product,delta,kind,cost,before_units,after_units,product_name,
        tag_snapshot,price_snapshot,manufacturer_snapshot,thc_snapshot,cbd_snapshot,batch_snapshot,
        reverses,start_snapshot,cycle_snapshot,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (p["id"],delta,kind,cost,before,after,p["name"],(p["original_tag"] if p["archived"] else p["tag"]),p["price"],
         p["manufacturer"],p["thc"],p["cbd"],p["batch"],reverses,p["start_units"],p["cycle_id"],detail)).lastrowid

def product_fields(c):
    cycle = clean("cycle_id", 20)
    if cycle:
        try: cycle = int(cycle)
        except ValueError: abort(400)
        if not c.execute("SELECT 1 FROM cycles WHERE id=?", (cycle,)).fetchone(): abort(400)
    else: cycle = None
    rating = int(number("rating",5,Decimal(0)))
    if request.form.get("rating") and Decimal(request.form["rating"]) != rating: abort(400)
    return dict(name=clean("name",120,True),manufacturer=clean("manufacturer"),thc=optional_pct("thc"),cbd=optional_pct("cbd"),
                batch=clean("batch"),rating=rating,notes=clean("notes",2000),price=money("price")/100,
                purchased=form_date("purchased",True),cycle_id=cycle)

def selected_tag(required=False):
    tag=clean("tag",120)
    new_tag=clean("new_tag",120)
    if tag and new_tag: abort(400,"Choose a saved NFC tag or enter a new one, not both")
    tag=new_tag or tag
    if required and not tag: abort(400,"Choose or enter an NFC tag")
    if tag.startswith("archived:"): abort(400,"Reserved tag prefix")
    return tag or None

def tag_pool(c):
    """Known names survive unassignment, archiving and cancellation via ledger snapshots."""
    names=set()
    for row in c.execute("SELECT tag AS name FROM products UNION SELECT original_tag FROM products UNION SELECT tag_snapshot FROM events"):
        tag=row["name"]
        if tag and not tag.startswith("archived:"): names.add(tag)
    owners={p["tag"]:dict(p) for p in c.execute("SELECT id,name,tag,remaining FROM products WHERE archived=0 AND cancelled=0 AND tag IS NOT NULL")}
    def natural(tag):
        return [int(v) if v.isdecimal() else v.casefold() for v in re.split(r"(\d+)",tag)]
    return [dict(tag=tag,owner=owners.get(tag)) for tag in sorted(names,key=lambda tag:(natural(tag),tag))]

def release_tag(c,p,detail):
    if not p["tag"] or p["archived"]: return
    record(c,p,"tag_released",0,p["remaining"],p["remaining"],detail=detail)
    c.execute("UPDATE products SET original_tag=COALESCE(NULLIF(original_tag,''),tag),tag=NULL WHERE id=?",(p["id"],))

def reuse_empty_tag(c,tag,source_id=None):
    if not tag: return
    row=c.execute("SELECT * FROM products WHERE tag=? AND archived=0 AND cancelled=0",(tag,)).fetchone()
    if not row or row["id"]==source_id: return
    if row["remaining"]!=0: abort(409,"That NFC tag belongs to a container with stock. Choose an available tag.")
    release_tag(c,dict(row),"NFC tag moved from an empty container to a new purchase")

@app.post("/tags/reset")
def reset_tags():
    if request.form.get("confirm")!="yes": abort(400,"Confirm that you want to clear every live NFC assignment")
    with db(True) as c:
        rows=c.execute("SELECT * FROM products WHERE archived=0 AND cancelled=0 AND tag IS NOT NULL").fetchall()
        for row in rows:
            with ledger_action(c):
                release_tag(c,dict(row),"NFC assignments reset; tag name kept for reuse")
    flash(f"Cleared {len(rows)} NFC assignments. Known tags, weights and purchase history are unchanged.")
    return redirect(url_for("home",tab="settings",_anchor="tag-setup"))

@app.post("/add")
def add():
    tag=selected_tag()
    starting=20 # All new containers are 10g, in half-gram units.
    try:
        with db(True,track=True) as c:
            fields=product_fields(c)
            reuse_empty_tag(c,tag)
            fields.update(tag=tag,original_tag=tag,remaining=starting,start_units=starting)
            if not fields["purchased"]: fields["purchased"]=local_today().isoformat()
            ident=c.execute("INSERT INTO products("+",".join(fields)+") VALUES("+",".join("?" for _ in fields)+")",tuple(fields.values())).lastrowid
            p=get_product(c,ident)
            record(c,p,"registered",starting,0,starting,detail="New container")
    except sqlite3.IntegrityError: abort(409,"Tag already assigned. Restock the existing empty container or choose another tag.")
    flash("10g container registered.")
    return redirect(url_for("home",tab="overview",_anchor=f"container-{ident}"))

@app.post("/assign/<int:ident>")
def assign_tag(ident):
    tag=selected_tag(required=True)
    try:
        with db(True,track=True) as c:
            p=get_product(c,ident,False)
            if p["archived"]:
                # Restore an old empty container on explicit assignment only.
                # A previous purchase that has a replacement remains history.
                if p["remaining"]!=0 or c.execute("SELECT 1 FROM products WHERE restocked_from=? AND cancelled=0",(ident,)).fetchone():
                    abort(409,"This purchase is historical; assign the tag to its current container")
            elif p["tag"]:
                abort(409,"This container already has a tag")
            was_archived=p["archived"]
            if request.form.get("return_to")=="settings" and p["remaining"]>0:
                reuse_empty_tag(c,tag,ident)
            c.execute("UPDATE products SET tag=?,original_tag=?,archived=0 WHERE id=?",(tag,tag,ident))
            p=get_product(c,ident)
            record(c,p,"tag_assigned",0,p["remaining"],p["remaining"],detail="Previously archived empty container restored and NFC tag assigned; balance unchanged" if was_archived else "NFC tag assigned; balance unchanged")
    except sqlite3.IntegrityError: abort(409,"Tag already assigned to another container")
    flash(f"Tag {tag} assigned.")
    return redirect(url_for("home",tab="settings",_anchor="tag-setup") if request.form.get("return_to")=="settings" else url_for("home",tab="inventory"))

def import_number(value,field,optional=False):
    if value is None or value=="": 
        if optional: return None
        raise ValueError(f"Missing {field}")
    try: n=Decimal(str(value))
    except InvalidOperation: raise ValueError(f"Invalid {field}")
    if not n.is_finite() or n<0 or n>100000: raise ValueError(f"Invalid {field}")
    return n

def parse_workbook(payload):
    # Bound the compressed and expanded file size before parsing XLSX.
    from openpyxl import load_workbook
    import warnings
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        infos=archive.infolist()
        if len(infos)>1000 or sum(x.file_size for x in infos)>32*1024*1024:
            raise ValueError("Workbook is too large")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore",UserWarning)
        w=load_workbook(io.BytesIO(payload),read_only=True,data_only=True,keep_links=False)
    try:
        sheet=next((w[x] for x in w.sheetnames if x.strip().casefold()=="info"),None)
        if sheet is None: raise ValueError("Workbook must contain an info sheet")
        rows=sheet.iter_rows(min_col=1,max_col=8,max_row=5000,values_only=True)
        headers=[str(x or "").strip().casefold() for x in next(rows)]
        if headers[:4]!=["item","order qty","price","qty"] or headers[4] not in ("origional cost","original cost"):
            raise ValueError("The info sheet does not match the expected Item / order QTY / Price / QTY / original cost layout")
        parsed=[]; excluded=[]; seen=set()
        for line,values in enumerate(rows,2):
            if values[0] is None or not str(values[0]).strip(): continue
            name=str(values[0]).strip()
            if name.casefold() in ("db","delivery","total") or re.search(r"\b(?:battery|oil|vape|cartridge|cart|rosin|[0-9]+\s*ml)\b",name,re.I):
                excluded.append(name); continue
            if len(name)>120 or name.casefold() in seen:
                raise ValueError(f"Duplicate or invalid product name on row {line}")
            seen.add(name.casefold())
            qty=import_number(values[3],f"remaining weight on row {line}")
            if qty>10: raise ValueError(f"Row {line}: more than 10g remaining; split into separate containers first")
            order=import_number(values[1],f"order quantity on row {line}",True)
            current=import_number(values[2],f"price on row {line}",True)
            original=import_number(values[4],f"original cost on row {line}",True)
            tried=import_number(values[5],f"tried count on row {line}",True)
            if tried is not None and tried!=int(tried): raise ValueError(f"Row {line}: Tried must be a whole number of orders")
            repeat=import_number(values[6],f"repeat cost on row {line}",True)
            good=str(values[7] or "").strip()[:30]
            rounded=int((qty*2).quantize(Decimal("1"),rounding=ROUND_HALF_UP))
            # The spreadsheet uses C/B for current valuation. For old zero-stock
            # entries retain original price as reference, not a recorded purchase.
            if rounded and order and current is not None:
                price=(10*current/order).quantize(Decimal(".01"),rounding=ROUND_HALF_UP)
                basis="Current spreadsheet price ÷ order quantity × 10g"
            else:
                price=original if original is not None else (current or Decimal(0))
                price=price.quantize(Decimal(".01"),rounding=ROUND_HALF_UP)
                basis="Historical original cost reference (not a new purchase)"
            if price>100000: raise ValueError(f"Row {line}: valuation too high")
            match=re.search(r"\bT(\d{1,2})(?:\b|$)",name,re.I)
            thc=match.group(1) if match else ""
            ref={"row":line,"order_qty":str(order) if order is not None else "", "current_price":str(current) if current is not None else "",
                 "raw_remaining":str(qty),"original_cost":str(original) if original is not None else "",
                 "tried":str(tried) if tried is not None else "", "repeat_cost":str(repeat) if repeat is not None else "",
                 "good":good,"valuation_basis":basis}
            parsed.append(dict(name=name,remaining=rounded,price=float(price),thc=thc,reference=ref))
        if not parsed: raise ValueError("No flower rows found")
        if len(parsed)>500: raise ValueError("At most 500 rows per workbook")
        return parsed,excluded
    finally: w.close()

def importer():
    return URLSafeTimedSerializer(app.secret_key,salt="local-workbook-import-v1")

@app.post("/import/workbook")
def import_workbook():
    upload=request.files.get("workbook")
    if not upload or not upload.filename.lower().endswith(".xlsx"): abort(400,"Choose an Excel .xlsx workbook")
    try: rows,excluded=parse_workbook(upload.read())
    except (ValueError,zipfile.BadZipFile,KeyError,StopIteration) as e: abort(400,str(e))
    except Exception:
        app.logger.exception("Workbook could not be read")
        abort(400,"Workbook could not be read. Check the info sheet and cached numeric values.")
    with db() as c: existing={r["name"].strip().casefold() for r in c.execute("SELECT name FROM products WHERE cancelled=0")}
    return render_template("import_preview.html",rows=rows,excluded=excluded,csrf=CSRF,
        token=importer().dumps(rows),existing=existing,total=sum(r["remaining"] for r in rows)/2)

@app.post("/import/confirm")
def confirm_import():
    try: rows=importer().loads(request.form.get("token",""),max_age=1800)
    except BadSignature: abort(400,"Import preview expired or invalid; upload the workbook again")
    chosen=set(request.form.getlist("selected"))
    added=attached=skipped=0
    with db(True) as c:
        existing=defaultdict(list)
        for p in c.execute("SELECT * FROM products WHERE cancelled=0 ORDER BY archived,id DESC"):
            existing[p["name"].strip().casefold()].append(dict(p))
        for i,row in enumerate(rows):
            if str(i) not in chosen: continue
            ref=json.dumps(row["reference"],ensure_ascii=False)
            matches=existing.get(row["name"].casefold(),[])
            if matches:
                # Preserve already-registered weights, price, purchase chronology and tags.
                if len(matches)==1 and not matches[0]["workbook_ref"]:
                    p=matches[0]
                    with ledger_action(c):
                        c.execute("UPDATE products SET workbook_ref=?,thc=CASE WHEN COALESCE(thc,'')='' THEN ? ELSE thc END WHERE id=?",
                                  (ref,row["thc"],p["id"]))
                        p=get_product(c,p["id"],False)
                        record(c,p,"metadata",0,p["remaining"],p["remaining"],detail="Workbook reference attached; stock and tag preserved")
                    attached+=1
                else: skipped+=1
                continue
            with ledger_action(c):
                ident=c.execute("""INSERT INTO products(tag,original_tag,name,remaining,price,start_units,thc,import_opening,workbook_ref)
                    VALUES(NULL,NULL,?,?,?,?,?,1,?)""",(row["name"],row["remaining"],row["price"],20,row["thc"],ref)).lastrowid
                p=get_product(c,ident)
                record(c,p,"opening",0,None,p["remaining"],detail="Workbook opening stock (rounded to nearest 0.5g); no purchase or prior usage inferred")
            existing[row["name"].casefold()].append(p)
            added+=1
    flash(f"Imported {added} unassigned containers; attached reference to {attached} existing; skipped {skipped} already listed.")
    return redirect(url_for("home",tab="inventory"))

def historical_imports(c):
    return [dict(r) for r in c.execute("SELECT * FROM historical_usage_imports ORDER BY id DESC")]

def historical_amount(value):
    return str(import_number(value,"lifetime usage").quantize(Decimal(".01"),rounding=ROUND_HALF_UP))

def parse_lifetime_workbook(payload):
    # Read the existing cumulative usage cell, not the sum of cumulative rows.
    from openpyxl import load_workbook
    import warnings
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        infos=archive.infolist()
        if len(infos)>1000 or sum(x.file_size for x in infos)>32*1024*1024:
            raise ValueError("Workbook is too large")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore",UserWarning)
        w=load_workbook(io.BytesIO(payload),read_only=True,data_only=True,keep_links=False)
    try:
        candidates=[]
        for name in w.sheetnames:
            if not re.match(r"^data\s+",name.strip(),re.I): continue
            matches=[]
            for i,row in enumerate(w[name].iter_rows(min_col=1,max_col=4,max_row=5000,values_only=True),1):
                label=" ".join(str(row[0] or "").casefold().split())
                # The running total begins with a month/year, or is labelled lifetime.
                if re.fullmatch(r"(?:[a-z]{3,9}\s+\d{2,4}\s+to\s+date|lifetime(?:\s+(?:usage|total))?)",label) and not label.startswith("year "):
                    matches.append((i,row[3]))
            if matches:
                i,value=matches[-1]
                candidates.append(dict(total=historical_amount(value),source=f"{name}!D{i} (workbook cumulative usage)"))
        if len(candidates)!=1:
            raise ValueError("Could not identify one current Data sheet cumulative usage total. Use the manual lifetime amount instead.")
        return candidates[0]
    finally: w.close()

def lifetime_serializer():
    return URLSafeTimedSerializer(app.secret_key,salt="historical-usage-preview-v1")

@app.post("/historical-usage/preview")
def historical_usage_preview():
    upload=request.files.get("workbook")
    try:
        if upload and upload.filename:
            if not upload.filename.lower().endswith(".xlsx"): raise ValueError("Choose an Excel .xlsx workbook")
            entry=parse_lifetime_workbook(upload.read())
        else:
            entry=dict(total=historical_amount(request.form.get("total")),source="Manually entered spreadsheet cumulative usage")
    except (ValueError,zipfile.BadZipFile,KeyError) as e: abort(400,str(e))
    except Exception:
        app.logger.exception("Lifetime workbook could not be read")
        abort(400,"Could not read the workbook. Save it in Excel first, or enter the lifetime amount manually.")
    with db() as c:
        history=historical_imports(c); stats=summarize(dataset(c),history[0] if history else None)
    entry["previous_id"]=history[0]["id"] if history else None
    return render_template("lifetime_preview.html",entry=entry,stats=stats,csrf=CSRF,
        token=lifetime_serializer().dumps(entry))

@app.post("/historical-usage/confirm")
def historical_usage_confirm():
    try: entry=lifetime_serializer().loads(request.form.get("token",""),max_age=1800)
    except BadSignature: abort(400,"Import preview expired or invalid. Preview again.")
    mode=request.form.get("mode")
    if mode not in ("after","all"): abort(400,"Select how to count existing app usage.")
    with db(True) as c:
        history=historical_imports(c)
        latest=history[0] if history else None
        if latest and latest["total_grams"]==entry["total"] and latest["mode"]==mode:
            # Repeated submission/identical upload must not reset the cutover.
            flash("This historical total is already saved. Its original cutover is unchanged.")
        else:
            if (latest["id"] if latest else None)!=entry["previous_id"]:
                abort(409,"The lifetime baseline changed after this preview. Preview again.")
            cutoff=c.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0] if mode=="after" else 0
            c.execute("INSERT INTO historical_usage_imports(total_grams,source,mode,cutoff_event_id) VALUES(?,?,?,?)",
                      (entry["total"],entry["source"],mode,cutoff))
            flash("Lifetime usage history saved. Current stock and transaction history are unchanged.")
    return redirect(url_for("home",tab="overview")+"#lifetime")

def historical_purchase_imports(c):
    return [dict(r) for r in c.execute("SELECT * FROM historical_purchase_imports ORDER BY id DESC")]

def lifetime_purchase_pence(value):
    try: amount=Decimal(str(value))
    except InvalidOperation: raise ValueError("Enter a valid medication purchase total")
    if not amount.is_finite() or not 0<=amount<=10000000:
        raise ValueError("Enter a valid medication purchase total")
    return int((amount*100).quantize(Decimal("1"),rounding=ROUND_HALF_UP))

def parse_purchase_workbook(payload):
    """Read the explicitly labelled Info / Meds to Date value, not another total."""
    from openpyxl import load_workbook
    import warnings
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        infos=archive.infolist()
        if len(infos)>1000 or sum(x.file_size for x in infos)>32*1024*1024:
            raise ValueError("Workbook is too large")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore",UserWarning)
        w=load_workbook(io.BytesIO(payload),read_only=True,data_only=True,keep_links=False)
    try:
        sheet=next((w[x] for x in w.sheetnames if x.strip().casefold()=="info"),None)
        if sheet is None: raise ValueError("Workbook must contain an Info sheet")
        rows=list(sheet.iter_rows(min_col=9,max_col=9,max_row=5000,values_only=True))
        matches=[i for i,row in enumerate(rows[:-1]) if " ".join(str(row[0] or "").casefold().split())=="meds to date"]
        if len(matches)!=1: raise ValueError("Could not find the Meds to Date total in column I of Info")
        index=matches[0]+1
        pence=lifetime_purchase_pence(rows[index][0])
        return dict(total_pence=pence,source=f"{sheet.title}!I{index+1} (Meds to Date)")
    finally: w.close()

def purchase_serializer():
    return URLSafeTimedSerializer(app.secret_key,salt="historical-purchases-preview-v1")

def save_purchase_baseline(total_pence,source,mode,previous_id=None,check_previous=False):
    if mode not in ("after","all") or not isinstance(total_pence,int) or not 0<=total_pence<=1000000000:
        raise ValueError("Invalid lifetime purchase total or counting policy")
    with db(True) as c:
        rows=historical_purchase_imports(c); latest=rows[0] if rows else None
        if latest and latest["total_pence"]==total_pence and latest["mode"]==mode:
            return False
        if check_previous and (latest["id"] if latest else None)!=previous_id:
            raise RuntimeError("The purchase baseline changed after this preview. Preview again.")
        cutoff=c.execute("SELECT COALESCE(MAX(id),0) FROM products").fetchone()[0] if mode=="after" else 0
        c.execute("INSERT INTO historical_purchase_imports(total_pence,source,mode,cutoff_product_id) VALUES(?,?,?,?)",
                  (total_pence,source,mode,cutoff))
    return True

@app.post("/historical-purchases/preview")
def historical_purchases_preview():
    upload=request.files.get("workbook")
    try:
        if upload and upload.filename:
            if not upload.filename.lower().endswith(".xlsx"): raise ValueError("Choose an Excel .xlsx workbook")
            entry=parse_purchase_workbook(upload.read())
        else:
            entry=dict(total_pence=lifetime_purchase_pence(request.form.get("total")),source="Manually entered Meds to Date purchase total")
    except (ValueError,zipfile.BadZipFile,KeyError) as e: abort(400,str(e))
    except Exception:
        app.logger.exception("Purchase total workbook could not be read")
        abort(400,"Could not read the Info sheet. Enter the Meds to Date amount manually.")
    with db() as c:
        history=historical_purchase_imports(c)
        app_total=sum(r["price"] for r in c.execute("SELECT price FROM products WHERE import_opening=0 AND cancelled=0"))
    entry["previous_id"]=history[0]["id"] if history else None
    return render_template("purchase_preview.html",entry=entry,app_total=app_total,previous=bool(history),csrf=CSRF,
                           token=purchase_serializer().dumps(entry))

@app.post("/historical-purchases/confirm")
def historical_purchases_confirm():
    try: entry=purchase_serializer().loads(request.form.get("token",""),max_age=1800)
    except BadSignature: abort(400,"Import preview expired or invalid. Preview again.")
    try: changed=save_purchase_baseline(entry["total_pence"],entry["source"],request.form.get("mode"),entry["previous_id"],True)
    except ValueError as e: abort(400,str(e))
    except RuntimeError as e: abort(409,str(e))
    flash("Lifetime medication purchase total saved." if changed else "Purchase baseline already saved; original cutoff preserved.")
    return redirect(url_for("home",tab="overview")+"#lifetime")

@app.route("/purchase-date/<int:ident>",methods=["GET","POST"])
def purchase_date(ident):
    with db(request.method=="POST",track=True) as c:
        p=get_product(c,ident,False)
        if request.method=="GET":
            return render_template("purchase_date.html",p=p,today=local_today().isoformat(),csrf=CSRF)
        if "purchased" not in request.form: abort(400,"Supply the purchase date or explicitly leave it blank")
        purchased=form_date("purchased",True)
        if purchased and purchased>local_today().isoformat(): abort(400,"Purchase date cannot be in the future")
        if purchased!=p["purchased"]:
            c.execute("UPDATE products SET purchased=? WHERE id=?",(purchased,ident))
            record(c,p,"metadata",0,p["remaining"],p["remaining"],detail=f"Purchase date corrected: {p['purchased'] or 'unspecified'} to {purchased or 'unspecified'}")
    flash("Purchase date saved. Cycle totals recalculated; stock, usage and lifetime purchase value are unchanged.")
    return redirect(url_for("home",tab="finance",_anchor="cycle-medication-purchases"))

@app.post("/edit/<int:ident>")
def edit(ident):
    with db(True,track=True) as c:
        old=get_product(c,ident,False)
        fields=product_fields(c)
        c.execute("UPDATE products SET "+",".join(k+"=?" for k in fields)+" WHERE id=?",(*fields.values(),ident))
        p=get_product(c,ident,False)
        changed=", ".join(k for k in fields if old[k]!=p[k])
        if changed: record(c,p,"metadata",0,p["remaining"],p["remaining"],detail="Edited: "+changed)
    flash("Container details saved. Dated purchase reports recalculated." if old["purchased"]!=p["purchased"] else "Container details saved.")
    if p["remaining"]>0 and not p["archived"]:
        return redirect(url_for("home",tab="container",ident=ident) if request.form.get("return_to")=="container" else url_for("home",tab="overview",_anchor=f"container-{ident}"))
    return redirect(url_for("home",tab="inventory",_anchor=f"container-{ident}"))

# Manual and explicitly confirmed NFC deductions can be 0.5g or 1g.
# Legacy records stay at 0.5g; corrections and cancellations are not usage.
DEDUCTION_SQL = "(delta=-1 AND kind IN ('scan','manual','legacy') OR delta=-2 AND kind IN ('manual','scan'))"
NFC_SCAN_COOLDOWN_SECONDS = 10

def is_deduction(event):
    return ((event["delta"]==-1 and event["kind"] in ("scan","manual","legacy"))
            or (event["delta"]==-2 and event["kind"] in ("manual","scan")))

def deduct(field, value, kind, amount=1, receipt=False):
    with db(True) as c:
        return deduct_in(c,field,value,kind,amount,receipt)

def deduct_in(c,field,value,kind,amount=1,receipt=False,preview=False):
    assert field in ("id","tag")
    assert amount==1 or (amount==2 and (field,kind) in (("id","manual"),("tag","scan")))
    def reply(message,status,confirmation,remaining=None):
        data={"message":message}
        if remaining is not None: data["remaining"]=remaining
        if receipt: data["_receipt"]=confirmation
        return data,status
    row=c.execute(f"SELECT * FROM products WHERE archived=0 AND cancelled=0 AND {field}=?",(value,)).fetchone()
    if row is None: return reply("Unknown tag",404,{"result":"unknown"})
    p=dict(row)
    if p["remaining"]<=0: return reply("Container empty",409,{"result":"empty","product":p["id"]})
    if p["remaining"]<amount: return reply("Not enough stock for this deduction",409,{"result":"insufficient","product":p["id"]})
    # Checking and recording share one transaction; neither rejected nor
    # pending scans count towards usage or extend the successful-scan cooldown.
    recent_deduction=c.execute(f"""SELECT 1 FROM events WHERE product=? AND {DEDUCTION_SQL} AND undone=0
                     AND time>=datetime('now','-5 seconds')""",(p["id"],)).fetchone()
    recent_tag_scan=kind=="scan" and c.execute("""SELECT 1 FROM events
        WHERE kind='scan' AND delta IN (-1,-2) AND (tag_snapshot=? OR (tag_snapshot IS NULL AND product=?))
        AND time>=datetime('now',?) LIMIT 1""",(value,p["id"],f"-{NFC_SCAN_COOLDOWN_SECONDS} seconds")).fetchone()
    if recent_deduction or recent_tag_scan:
        return reply("Duplicate ignored",409,{"result":"duplicate","product":p["id"]})
    if preview: return reply("Awaiting confirmation",200,{"result":"pending","product":p["id"]})
    remaining=p["remaining"]-amount
    c.execute("UPDATE products SET remaining=? WHERE id=?",(remaining,p["id"]))
    event_id=record(c,p,kind,-amount,p["remaining"],remaining,money_ratio(p["price"],amount,p["start_units"]))
    return reply(f"{p['name']}: {amount/2:g}g recorded. {remaining/2:g}g remaining",200,{"result":"recorded","event":event_id},remaining/2)

SCAN_CONFIRM_TTL=600

def scan_receipt_serializer():
    return URLSafeTimedSerializer(app.secret_key,salt="scan-confirmation-v1")

def scan_receipt_url(payload):
    token=scan_receipt_serializer().dumps(payload)
    return Response(url_for("scan_confirmation",token=token,_external=True),mimetype="text/plain")

def pending_row(c,nonce):
    if not isinstance(nonce,str) or len(nonce)>100: return None
    return c.execute("SELECT * FROM pending_scans WHERE nonce=? AND created>=?",(nonce,int(time.time())-SCAN_CONFIRM_TTL)).fetchone()

def begin_pending_scan(tag):
    with db(True) as c:
        result,status=deduct_in(c,"tag",tag,"scan",receipt=True,preview=True)
        if status!=200: return result["_receipt"]
        ident=result["_receipt"]["product"]
        instant=int(time.time())
        # A rescan while a decision is outstanding returns the same request.
        # Expired capabilities are discarded, not applied.
        c.execute("DELETE FROM pending_scans WHERE created<?",(instant-SCAN_CONFIRM_TTL,))
        existing=c.execute("SELECT nonce FROM pending_scans WHERE product=? AND tag=? AND outcome IS NULL AND created>=? ORDER BY created DESC LIMIT 1",
                           (ident,tag,instant-SCAN_CONFIRM_TTL)).fetchone()
        nonce=existing["nonce"] if existing else secrets.token_urlsafe(24)
        if not existing:
            c.execute("INSERT INTO pending_scans(nonce,product,tag,created) VALUES(?,?,?,?)",(nonce,ident,tag,instant))
        return {"result":"pending","nonce":nonce}

@app.post("/scan")
def scan():
    display=request.args.get("display")=="1"
    data=request.get_json(silent=True)
    if not isinstance(data,dict) or not isinstance(data.get("tag"),str) or not data["tag"].strip():
        return scan_receipt_url({"result":"invalid"}) if display else (jsonify(message="Invalid tag"),400)
    if display: return scan_receipt_url(begin_pending_scan(data["tag"]))
    result,status=deduct("tag",data["tag"],"scan")
    return jsonify(result),status

def commit_pending_scan(payload,decision):
    """Only a signed, explicit confirmation POST can consume a pending scan."""
    with db(True) as c:
        row=pending_row(c,payload.get("nonce"))
        if not row: abort(404,"Confirmation unavailable or expired.")
        if row["outcome"] is not None: return
        if decision=="cancel":
            outcome={"result":"cancelled"}
        else:
            p=c.execute("SELECT id FROM products WHERE id=? AND tag=? AND archived=0 AND cancelled=0",(row["product"],row["tag"])).fetchone()
            if p is None: outcome={"result":"reassigned"}
            else:
                amount=2 if decision=="confirm_1g" else 1
                result,status=deduct_in(c,"tag",row["tag"],"scan",amount=amount,receipt=True)
                outcome=result["_receipt"]
        c.execute("UPDATE pending_scans SET outcome=? WHERE nonce=?",(json.dumps(outcome),row["nonce"]))

@app.get("/scan/confirmation/<token>/status")
def scan_confirmation_status(token):
    # The phone may poll this capability after opening Safari. Read only;
    # no stock deduction, pending decision or cooldown is changed.
    return scan_confirmation(token,status_only=True)

@app.route("/scan/confirmation/<token>",methods=["GET","POST"])
def scan_confirmation(token,status_only=False):
    error_messages={
        "unknown":("Unknown tag","This tag is not assigned to a container."),
        "empty":("Container empty","No stock remains in this container."),
        "insufficient":("Insufficient stock","There is not enough remaining stock."),
        "duplicate":("Duplicate ignored",f"Wait at least {NFC_SCAN_COOLDOWN_SECONDS} seconds between scans of the same tag."),
        "invalid":("Invalid scan","The Shortcut did not send a valid tag name."),
        "reversed":("Scan reversed","This scan was reversed or its container was cancelled."),
        "cancelled":("Scan cancelled","You cancelled this scan."),
        "reassigned":("Tag changed","The tag no longer belongs to the original container. Scan again if needed."),
        "expired":("Confirmation unavailable","This confirmation has expired or is invalid."),
    }
    receipt=None; pending=None; name=None
    try:
        payload=scan_receipt_serializer().loads(token,max_age=SCAN_CONFIRM_TTL)
        result=payload["result"]
    except (BadSignature,KeyError,TypeError,ValueError):
        payload={}; result="expired"
    if request.method=="POST":
        if result!="pending": abort(404,"This is not a pending scan.")
        decision=request.form.get("decision")
        if decision not in ("confirm","confirm_1g","cancel"): abort(400,"Choose Confirm or Cancel.")
        commit_pending_scan(payload,decision)
        # Reloads, browser back and retries cannot cause another deduction.
        return redirect(url_for("scan_confirmation",token=token),code=303)
    if result=="pending":
        with db() as c:
            row=pending_row(c,payload.get("nonce"))
            if row is None: result="expired"
            elif row["outcome"] is not None:
                payload=json.loads(row["outcome"]); result=payload["result"]
            else:
                p=c.execute("SELECT * FROM products WHERE id=? AND tag=? AND archived=0 AND cancelled=0",(row["product"],row["tag"])).fetchone()
                if p is None: result="reassigned"
                elif p["remaining"]<1:
                    payload={"result":"empty","product":p["id"]}; result="empty"
                else:
                    pending=dict(name=p["name"],tag=p["tag"],remaining=p["remaining"]/2,capacity=p["start_units"]/2,
                                 after=(p["remaining"]-1)/2,cost=money_ratio(p["price"],1,p["start_units"]),
                                 can_deduct_one=p["remaining"]>=2,after_one=(p["remaining"]-2)/2,
                                 cost_one=money_ratio(p["price"],2,p["start_units"]))
    try:
        if result=="recorded":
            with db() as c:
                event=c.execute("""SELECT e.*,p.cancelled FROM events e JOIN products p ON p.id=e.product
                    WHERE e.id=? AND e.kind='scan' AND e.delta IN (-1,-2)""",(payload["event"],)).fetchone()
            if event is None: result="expired"
            elif event["undone"] or event["cancelled"]: result="reversed"; name=event["product_name"]
            else:
                stamp=datetime.fromisoformat(event["time"]).replace(tzinfo=timezone.utc).astimezone(TZ)
                receipt=dict(name=event["product_name"],deducted=-event["delta"]/2,
                    remaining=event["after_units"]/2,capacity=event["start_snapshot"]/2,
                    cost=event["cost"],value=money_ratio(event["price_snapshot"],event["after_units"],event["start_snapshot"]),
                    tag=event["tag_snapshot"],time=stamp.strftime("%d %b %Y · %H:%M:%S"))
        elif result in ("empty","insufficient","duplicate"):
            with db() as c:
                product=c.execute("SELECT name FROM products WHERE id=? AND cancelled=0",(payload["product"],)).fetchone()
            if product: name=product["name"]
        elif result!="pending" and result not in error_messages: result="expired"
    except (KeyError,TypeError,ValueError):
        result="expired"
    if status_only:
        state="recorded" if receipt else "pending" if pending else "cancelled" if result=="cancelled" else "rejected"
        return Response(state,mimetype="text/plain")
    heading,description=error_messages.get(result,("Confirm scan","Nothing has been recorded yet.") if pending else ("Scan recorded","Stock deduction saved."))
    response=app.make_response((render_template("scan_confirmation.html",receipt=receipt,pending=pending,name=name,heading=heading,description=description),
        404 if result=="expired" else 200))
    response.headers["Content-Security-Policy"]="default-src 'none'; style-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action "+("'self'" if pending else "'none'")
    return response

@app.post("/use/<int:ident>")
def use(ident):
    # Older saved forms omit amount and continue to deduct half a gram.
    amount={"0.5":1,"1":2}.get(request.form.get("amount","0.5"))
    if amount is None: abort(400,"Choose 0.5g or 1g")
    result,status=deduct("id",ident,"manual",amount)
    flash(result["message"],"ok" if status==200 else "error")
    if request.form.get("return_to") == "overview":
        return redirect(url_for("home",tab="overview",_anchor="stocked-containers"))
    if request.form.get("return_to") == "container":
        if status==200 and result.get("remaining")==0:
            return redirect(url_for("home",tab="inventory",_anchor=f"container-{ident}"))
        return redirect(url_for("home",tab="container",ident=ident))
    return redirect(url_for("home",tab="inventory"))

@app.route("/cancel-container/<int:ident>",methods=["GET","POST"])
def cancel_container(ident):
    return_to="overview" if (request.values.get("return_to")=="overview") else "inventory"
    destination=url_for("home",tab=return_to,_anchor="stocked-containers" if return_to=="overview" else None)
    if request.method=="POST" and request.form.get("confirm")!="yes":
        abort(400,"Confirm cancellation of the mistaken container first")
    with db(request.method=="POST",track=True) as c:
        row=c.execute("SELECT * FROM products WHERE id=?",(ident,)).fetchone()
        if not row: abort(404,"Container not found")
        p=dict(row)
        if p["cancelled"]:
            flash("This container was already cancelled; no totals were changed again.")
            return redirect(destination)
        if c.execute("SELECT 1 FROM products WHERE restocked_from=? AND cancelled=0",(ident,)).fetchone():
            abort(409,"This purchase has a current replacement. Cancel the mistaken replacement first if appropriate.")
        if request.method=="GET":
            return render_template("cancel_container.html",p=p,csrf=CSRF,return_to=return_to,destination=destination)
        reason=clean("reason",250)
        record(c,p,"container_cancelled",-p["remaining"],p["remaining"],0,detail="Mistaken container cancelled; all its app purchase and usage amounts excluded"+("; "+reason if reason else ""))
        # Release the tag, retain original purchase information and snapshots.
        c.execute("UPDATE products SET cancelled=1,archived=1,remaining=0,tag=NULL WHERE id=?",(ident,))
    flash(f"{p['name']} cancelled. Stock, recorded usage, spending and order totals recalculated.")
    return redirect(destination)

@app.post("/correct/<int:ident>")
def correct(ident):
    with db(True,track=True) as c:
        p=get_product(c,ident)
        n=units("grams",Decimal(p["start_units"])/2)
        c.execute("UPDATE products SET remaining=? WHERE id=?",(n,ident))
        record(c,p,"correction",n-p["remaining"],p["remaining"],n,detail=clean("reason",250))
    flash("Measured balance recorded.")
    if n>0:
        return redirect(url_for("home",tab="container",ident=ident) if request.form.get("return_to")=="container" else url_for("home",tab="overview",_anchor=f"container-{ident}"))
    return redirect(url_for("home",tab="inventory",_anchor=f"container-{ident}"))

class UndoUnavailable(ValueError):
    pass

def cancelled_state(p):
    return dict(p,cancelled=1,archived=1,remaining=0,tag=None)

def later_active(c,product,ident,kinds=None):
    sql="SELECT 1 FROM events WHERE product=? AND id>? AND undone=0 AND kind!='undo'"
    args=[product,ident]
    if kinds:
        sql+=" AND kind IN ("+",".join("?" for _ in kinds)+")"
        args.extend(kinds)
    return bool(c.execute(sql+" LIMIT 1",args).fetchone())

def validate_restore(c,targets):
    states=product_states(c)
    states.update(targets)
    tags={}; successors={}
    for p in states.values():
        if p["remaining"]<0 or p["remaining"]>p["start_units"]:
            raise UndoUnavailable("Undo would put stock outside container capacity.")
        if p["tag"] is not None:
            if p["tag"] in tags: raise UndoUnavailable("The NFC tag is now assigned elsewhere. Undo the newer assignment first.")
            tags[p["tag"]]=p["id"]
        if not p["cancelled"] and p["restocked_from"] is not None:
            source=p["restocked_from"]
            if source in successors: raise UndoUnavailable("A newer replacement already exists. Undo that restock first.")
            successors[source]=p["id"]
            if source in states and states[source]["cancelled"]:
                raise UndoUnavailable("A newer replacement depends on this container. Undo that restock first.")

def prepare_undo(c,ident):
    """One validator for the history buttons and POST route. Never guesses missing old state."""
    row=c.execute("SELECT * FROM events WHERE id=?",(ident,)).fetchone()
    if not row: raise UndoUnavailable("Transaction not found.")
    e=dict(row)
    if e["undone"]: raise UndoUnavailable("Already reversed.")
    raw=c.execute("SELECT * FROM products WHERE id=?",(e["product"],)).fetchone()
    if not raw: raise UndoUnavailable("Container no longer exists.")
    p=dict(raw); pid=p["id"]; kind=e["kind"]
    members=[e]; flags={ident:1}
    targets={}; confirm="Reverse this transaction? The original record will be kept."
    label="Undo"

    def active():
        if p["cancelled"]: raise UndoUnavailable("Restore the cancelled container first.")
        if p["archived"]: raise UndoUnavailable("Undo the archive or restock first.")

    def newest(kinds=None):
        if later_active(c,pid,ident,kinds):
            raise UndoUnavailable("Undo newer related transactions first.")

    if is_deduction(e):
        active()
        if later_active(c,pid,ident,("correction",)):
            raise UndoUnavailable("A later measured correction supersedes this deduction. Undo that correction first.")
        targets[pid]=dict(p,remaining=p["remaining"]-e["delta"])
        confirm="Reverse this recorded deduction and restore its weight and cost?"
    elif e["action_id"] is not None:
        action=c.execute("SELECT * FROM ledger_actions WHERE id=?",(e["action_id"],)).fetchone()
        if not action: raise UndoUnavailable("Previous transaction state is unavailable.")
        members=[dict(r) for r in c.execute("SELECT * FROM events WHERE action_id=? ORDER BY id",(e["action_id"],))]
        if not members or any(m["undone"] for m in members):
            raise UndoUnavailable("Already reversed.")
        before={int(i):v for i,v in json.loads(action["before_json"]).items()}
        after={int(i):v for i,v in json.loads(action["after_json"]).items()}
        if before.keys()!=after.keys() or any(v is None for v in after.values()):
            raise UndoUnavailable("Previous transaction state is unavailable.")
        current=product_states(c)
        last=max(m["id"] for m in members)
        for i,expected in after.items():
            if current.get(i)!=expected or later_active(c,i,last):
                raise UndoUnavailable("Undo newer related transactions first.")
            targets[i]=before[i] if before[i] is not None else cancelled_state(expected)
        flags={m["id"]:1 for m in members}
        for i,(old,new) in json.loads(action["flags_json"]).items():
            value=c.execute("SELECT undone FROM events WHERE id=?",(int(i),)).fetchone()
            if not value or value["undone"]!=new:
                raise UndoUnavailable("A linked transaction has changed. Undo newer changes first.")
            flags[int(i)]=old
        if kind=="undo": label="Redo"
        if len(members)>1:
            confirm=f"Reverse all {len(members)} linked transactions from this operation? Stock, tags and costs will be restored together."
        elif kind=="undo":
            confirm="Undo this reversal and reapply the original change?"
            label="Redo"
        elif kind in ("registered","opening"):
            confirm="Undo this container addition? The container, purchase and order totals will be removed, with history retained."
    # The following use only prior values already recorded in older databases.
    elif kind=="correction":
        active()
        newest(("scan","manual","legacy","correction","registered","archive","container_cancelled"))
        if e["before_units"] is None or p["remaining"]!=e["after_units"]:
            raise UndoUnavailable("The previous measured weight is unavailable or has changed.")
        targets[pid]=dict(p,remaining=e["before_units"])
    elif kind=="registered" or (kind=="opening" and p["import_opening"] and (e["detail"] or "").startswith("Workbook opening stock")):
        if p["cancelled"]: raise UndoUnavailable("Container already cancelled.")
        targets[pid]=cancelled_state(p)
        confirm="Cancel this older container and all its recorded usage and purchase totals? Other past tag changes cannot be restored automatically."
    elif kind=="undo":
        active()
        old=c.execute("SELECT * FROM events WHERE id=?",(e["reverses"],)).fetchone()
        if not old or not old["undone"] or old["product"]!=pid or not is_deduction(old) or e["delta"]!=-old["delta"]:
            raise UndoUnavailable("The original reversal state is unavailable.")
        newest(("scan","manual","legacy","correction","archive","container_cancelled"))
        targets[pid]=dict(p,remaining=p["remaining"]-e["delta"])
        flags[old["id"]]=0
        confirm="Reapply the original deduction to stock and recorded costs?"
        label="Redo"
    elif kind in ("tag_assigned","tag_released","archive"):
        if p["cancelled"]: raise UndoUnavailable("Restore the cancelled container first.")
        newest(("tag_assigned","tag_released","archive","registered","container_cancelled"))
        if kind=="tag_released":
            if p["archived"] or p["tag"] is not None or not e["tag_snapshot"]:
                raise UndoUnavailable("The previous tag is unavailable or the assignment has changed.")
            targets[pid]=dict(p,tag=e["tag_snapshot"])
        elif kind=="tag_assigned":
            if p["archived"] or p["tag"]!=e["tag_snapshot"] or not p["tag"]:
                raise UndoUnavailable("The assignment has changed.")
            if (e["detail"] or "").startswith("Previously archived"):
                raise UndoUnavailable("This older assignment did not save the previous archive state.")
            targets[pid]=dict(p,tag=None)
        else:
            if not p["archived"] or p["remaining"]!=0:
                raise UndoUnavailable("The archive state has changed.")
            if c.execute("SELECT 1 FROM products WHERE restocked_from=? AND cancelled=0",(pid,)).fetchone():
                raise UndoUnavailable("Undo the replacement purchase first.")
            targets[pid]=dict(p,archived=0,tag=e["tag_snapshot"] or None)
    elif kind=="container_cancelled":
        if not p["cancelled"]: raise UndoUnavailable("Container is already restored.")
        # Old cancellation rows recorded the prior weight/tag, but not archive
        # state. Only restore where a positive balance proves it was active.
        if e["before_units"] is None or e["before_units"]<=0:
            raise UndoUnavailable("This older cancellation did not save its previous archive state.")
        targets[pid]=dict(p,cancelled=0,archived=0,remaining=e["before_units"],tag=e["tag_snapshot"] or None)
    elif kind=="metadata":
        newest(("metadata",))
        detail=e["detail"] or ""
        match=re.fullmatch(r"Purchase date corrected: (unspecified|\d{4}-\d{2}-\d{2}) to (unspecified|\d{4}-\d{2}-\d{2})",detail)
        if p["cancelled"]: raise UndoUnavailable("Restore the cancelled container first.")
        if match:
            old,new=(None if x=="unspecified" else x for x in match.groups())
            if p["purchased"]!=new: raise UndoUnavailable("The purchase date has changed.")
            targets[pid]=dict(p,purchased=old)
        else:
            # Recover an old edit only if every changed field was recorded in
            # both the immediately preceding and post-edit event snapshots.
            mapping={"name":"product_name","price":"price_snapshot","manufacturer":"manufacturer_snapshot",
                     "thc":"thc_snapshot","cbd":"cbd_snapshot","batch":"batch_snapshot","cycle_id":"cycle_snapshot"}
            changed=detail.removeprefix("Edited: ").split(", ") if detail.startswith("Edited: ") else []
            prior=c.execute("SELECT * FROM events WHERE product=? AND id<? ORDER BY id DESC LIMIT 1",(pid,ident)).fetchone()
            if (not changed or any(k not in mapping for k in changed) or prior is None or
                prior["start_snapshot"] is None or prior["product_name"] is None or
                any(p[k]!=e[mapping[k]] for k in changed) or
                any(prior[mapping[k]] is None and k!="cycle_id" for k in changed)):
                raise UndoUnavailable("This older edit did not save its previous details. Edit the container to correct it.")
            targets[pid]=dict(p,**{k:prior[mapping[k]] for k in changed})
    else:
        raise UndoUnavailable("This historical opening record has no earlier state to restore.")
    validate_restore(c,targets)
    return dict(targets=targets,flags=flags,members=members,confirm=confirm,label=label)

def apply_undo(c,plan,ident):
    targets=plan["targets"]
    current=product_states(c)
    # Free the affected tags and replacement slots as a group. SQLite's
    # uniqueness checks and the enclosing transaction protect other jars.
    for i in targets: c.execute("UPDATE products SET tag=NULL,cancelled=1 WHERE id=?",(i,))
    for i,p in targets.items():
        fields={k:v for k,v in p.items() if k!="id"}
        c.execute("UPDATE products SET "+",".join(k+"=?" for k in fields)+" WHERE id=?",(*fields.values(),i))
    for i,flag in plan["flags"].items(): c.execute("UPDATE events SET undone=? WHERE id=?",(flag,i))
    for i,p in targets.items():
        source=[m for m in plan["members"] if m["product"]==i]
        costs=[m["cost"] for m in source if m["cost"] is not None]
        before=current[i]["remaining"]; after=p["remaining"]
        record(c,p,"undo",after-before,before,after,-sum(costs) if costs else None,
               reverses=source[-1]["id"] if source else ident,
               detail=f"Reversed transaction #{ident}"+(f" and {len(plan['members'])-1} linked records" if len(plan["members"])>1 else ""))

@app.post("/undo/<int:ident>")
def undo(ident):
    try:
        with db(True,track=True) as c:
            plan=prepare_undo(c,ident)
            apply_undo(c,plan,ident)
    except UndoUnavailable as e: abort(409,str(e))
    except sqlite3.IntegrityError: abort(409,"Undo conflicts with a newer tag or restock. No changes were saved.")
    flash("Transaction reversed; stock and totals recalculated. The original and reversal are retained.")
    return redirect(url_for("home",tab="history"))

def archive_empty(c,p):
    if p["remaining"]!=0: abort(409,"Only empty containers can be archived")
    if p["archived"]: return
    record(c,p,"archive",0,0,0,detail="NFC tag released" if p["tag"] else "Unassigned container archived")
    c.execute("UPDATE products SET archived=1,tag=?,original_tag=COALESCE(original_tag,'') WHERE id=?",(f"archived:{p['id']}:{p['tag'] or ''}",p["id"]))

@app.post("/archive/<int:ident>")
def archive(ident):
    with db(True,track=True) as c:
        p=get_product(c,ident)
        archive_empty(c,p)
    flash("Archived. Use Restock when you receive another container.")
    return redirect(url_for("home",tab="inventory"))

@app.post("/restock/<int:ident>")
def restock(ident):
    tag=selected_tag()
    if not clean("price",30): abort(400,"Enter the actual price paid for the new 10g container")
    price=money("price")/100
    purchased=form_date("purchased",True) or local_today().isoformat()
    if purchased>local_today().isoformat(): abort(400,"Restock only when the container has been received")
    try:
        with db(True,track=True) as c:
            old=get_product(c,ident,False)
            successor=c.execute("SELECT id,remaining,archived FROM products WHERE restocked_from=? AND cancelled=0",(ident,)).fetchone()
            if successor:
                new_id=successor["id"]
                if successor["archived"]:
                    destination=url_for("home",tab="inventory")
                else:
                    destination=url_for("home",tab="overview" if successor["remaining"]>0 else "inventory",_anchor=f"container-{new_id}")
                flash("This container was already restocked; no duplicate purchase was made.")
            else:
                if old["remaining"]!=0: abort(409,"Only an empty or archived container can be restocked")
                reuse_empty_tag(c,tag,ident)
                archive_empty(c,old)
                fields={k:old[k] for k in ("name","manufacturer","thc","cbd","rating","notes")}
                fields.update(tag=tag,original_tag=tag,remaining=20,start_units=20,price=price,
                    purchased=purchased,batch=clean("batch",200),restocked_from=ident)
                new_id=c.execute("INSERT INTO products("+",".join(fields)+") VALUES("+",".join("?" for _ in fields)+")",tuple(fields.values())).lastrowid
                p=get_product(c,new_id)
                record(c,p,"registered",20,0,20,detail=f"Restocked from container #{ident}; new purchase price")
                destination=url_for("home",tab="overview",_anchor=f"container-{new_id}")
                flash(f"{p['name']} restocked: 10g added at £{price:.2f}.")
    except sqlite3.IntegrityError: abort(409,"Restock could not be saved; tag or source container already in use")
    return redirect(destination)

def schedule_start(c):
    row=c.execute("SELECT value FROM settings WHERE key='prescription_schedule_start'").fetchone()
    return row["value"] if row else None

def save_schedule_start(value):
    try:
        anchor=date.fromisoformat(value)
        if not 1900<=anchor.year<=2100 or anchor>local_today():
            raise ValueError
    except (ValueError,TypeError):
        raise ValueError("Enter the start date of an already-started prescription cycle.")
    with db(True) as c:
        c.execute("INSERT INTO settings(key,value) VALUES('prescription_schedule_start',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(anchor.isoformat(),))
    return anchor.isoformat()

@app.post("/cycle/schedule")
def set_cycle_schedule():
    try: save_schedule_start(request.form.get("start",""))
    except ValueError as e: abort(400,str(e))
    flash("Automatic 28-day prescription schedule saved.")
    return redirect(url_for("home",tab="cycles"))

def purchase_source(p):
    return "Spreadsheet (dated)" if p["import_opening"] else "Registered purchase"

def report_purchases(products):
    """Registered purchases plus spreadsheet rows explicitly given a purchase date.

    Dating an opening row assigns its cost to a historical period but does not
    create a new purchase/order or increase the independent lifetime baseline.
    """
    return [p for p in products if not p["import_opening"] or p["purchased"]]

def scheduled_cycles(anchor,today,daily,purchases,manual_cycles,expenses=()):
    """Virtual delivery-to-delivery reporting windows, with the prescription day preceding delivery."""
    if not anchor: return []
    start=date.fromisoformat(anchor)+timedelta(days=1)
    current_index=(today-start).days//28
    usage_by_index=defaultdict(lambda:[0,0.0])
    for day,amounts in daily.items():
        d=date.fromisoformat(day)
        if start<=d<=today:
            n=(d-start).days//28
            usage_by_index[n][0]+=amounts[0]
            usage_by_index[n][1]=money_sum((usage_by_index[n][1],amounts[1]))
    purchase_by_index=defaultdict(list)
    for p in purchases:
        if p["purchased"]:
            d=date.fromisoformat(p["purchased"])
            if start<=d<=today:
                n=(d-start).days//28
                purchase_by_index[n].append(dict(id=p["id"],date=p["purchased"],name=p["name"],grams=p["start_units"]/2,price=p["price"],source=purchase_source(p),import_opening=bool(p["import_opening"])))
    expenses_by_index=defaultdict(list)
    for x in expenses:
        d=date.fromisoformat(x["date"])
        if start<=d<=today:
            expenses_by_index[(d-start).days//28].append(dict(id=x["id"],date=x["date"],category=x["category"],description=x["description"],pence=x["pence"]))
    exact_allowances={(c["start"],c["end"]):c["allowance_units"] for c in manual_cycles}
    rows=[]
    for n in range(max(4,current_index+5)):
        first=start+timedelta(days=n*28); last=first+timedelta(days=27)
        status="Previous" if last<today else "Current" if first<=today else "Upcoming"
        start_iso=first.isoformat(); end_iso=last.isoformat()
        used,cost=usage_by_index[n]
        purchase_items=sorted(purchase_by_index[n],key=lambda p:(p["date"],p["id"]))
        expense_items=sorted(expenses_by_index[n],key=lambda x:(x["date"],x["id"]))
        ordered=sum(p["grams"] for p in purchase_items)
        spend=money_sum(p["price"] for p in purchase_items)
        prescription=(first-timedelta(days=1)).isoformat()
        prescription_end=(last-timedelta(days=1)).isoformat()
        other=sum(x["pence"] for x in expense_items)/100
        rows.append(dict(number=n+1,start=start_iso,end=end_iso,delivery=start_iso,prescription=prescription,prescription_end=prescription_end,
            status=status,day=(today-first).days+1 if status=="Current" else None,
            allowance_units=exact_allowances.get((prescription,prescription_end)),
            used=used if status!="Upcoming" else None,usage_cost=cost if status!="Upcoming" else None,
            ordered=ordered if status!="Upcoming" else None,purchase_cost=spend if status!="Upcoming" else None,
            expenses=other if status!="Upcoming" else None,total_spend=spend+other if status!="Upcoming" else None,
            purchase_items=purchase_items,expense_items=expense_items))
    return rows

@app.post("/cycle")
def add_cycle():
    start=form_date("start"); end=form_date("end"); delivery=form_date("delivery")
    if end<start or delivery<start: abort(400,"Dates must be in order")
    allowance=units("allowance",10000) if clean("allowance") else None
    with db(True) as c:
        if c.execute("SELECT 1 FROM cycles WHERE start<=? AND end>=?",(end,start)).fetchone(): abort(409,"Cycle dates overlap an existing cycle")
        c.execute("INSERT INTO cycles(start,end,delivery,allowance_units,notes) VALUES(?,?,?,?,?)",(start,end,delivery,allowance,clean("notes",500)))
    flash("Prescription cycle saved.")
    return redirect(url_for("home",tab="cycles"))

@app.post("/cycle/<int:ident>")
def edit_cycle(ident):
    start=form_date("start"); end=form_date("end"); delivery=form_date("delivery")
    if end<start or delivery<start: abort(400,"Dates must be in order")
    allowance=units("allowance",10000) if clean("allowance") else None
    with db(True) as c:
        if c.execute("SELECT 1 FROM cycles WHERE id<>? AND start<=? AND end>=?",(ident,end,start)).fetchone(): abort(409,"Cycle dates overlap")
        c.execute("UPDATE cycles SET start=?,end=?,delivery=?,allowance_units=?,notes=? WHERE id=?",(start,end,delivery,allowance,clean("notes",500),ident))
    flash("Cycle updated.")
    return redirect(url_for("home",tab="cycles"))

@app.post("/expense")
def add_expense():
    category=clean("category",30,True)
    if category not in ("Vaporizer","Consultation","Other"): abort(400)
    with db(True) as c:
        c.execute("INSERT INTO expenses(date,category,description,pence) VALUES(?,?,?,?)",
                  (form_date("date"),category,clean("description",200,True),money("amount")))
    flash("Expense recorded.")
    return redirect(url_for("home",tab="finance"))

def product_key(name):
    return name.strip().casefold()

def annotate_order_counts(products):
    groups=defaultdict(list)
    for p in products: groups[product_key(p["name"])].append(p)
    children={p["restocked_from"]:p["id"] for p in products if p.get("restocked_from") is not None and not p.get("cancelled",0)}
    used_tags={p["tag"]:p["id"] for p in products if not p["archived"] and not p.get("cancelled",0) and p["tag"]}
    for group in groups.values():
        references=[]
        for p in group:
            try: tried=Decimal(str((p.get("ref") or {}).get("tried","")))
            except InvalidOperation: continue
            if tried.is_finite() and 0<=tried<=100000 and tried==int(tried):
                references.append((p["id"],int(tried)))
        # The original workbook reference covers the matching container itself,
        # including a registered container that predated its workbook attachment.
        cutoff,opening=min(references) if references else (0,0)
        new=sum(not p.get("cancelled",0) and not p["import_opening"] and p["id"]>cutoff for p in group)
        for p in group:
            p.update(times_ordered=opening+new,opening_orders=opening,orders_since_reference=new,
                restocked_to=children.get(p["id"]))
            tag=(p["tag"] if not p["archived"] else "") or ""
            p["restock_tag"]=tag if tag and used_tags.get(tag,p["id"])==p["id"] else ""
    return products

def container_tiles(products):
    """Display every current or reusable empty container; hide replaced purchases."""
    visible=[p for p in products if not p["archived"] or
             (p["remaining"]==0 and not p["restocked_to"])]
    return sorted(visible,key=lambda p:(p["remaining"]<=0,product_key(p["name"]),-p["id"]))


def product_jump_links(tiles):
    """One alphabetical jump link per strain, pointing to its first stocked tile if possible."""
    groups={}
    for p in tiles:
        key=product_key(p["name"])
        link=groups.setdefault(key,dict(id=p["id"],name=p["name"],stocked=bool(p["remaining"]),count=0))
        link["count"]+=1
        if p["remaining"] and not link["stocked"]:
            link.update(id=p["id"],name=p["name"],stocked=True)
    return [groups[k] for k in sorted(groups)]


def dataset(c):
    products=[dict(r) for r in c.execute("SELECT * FROM products ORDER BY id DESC")]
    events=[dict(r) for r in c.execute("SELECT * FROM events ORDER BY id DESC")]
    cycles=[dict(r) for r in c.execute("SELECT * FROM cycles ORDER BY start DESC")]
    expenses=[dict(r) for r in c.execute("SELECT * FROM expenses ORDER BY date DESC,id DESC")]
    by_id={p["id"]:p for p in products}
    for e in events:
        p=by_id.get(e["product"],{})
        e["display_name"]=e["product_name"] or p.get("name","Unknown")
        e["day"]=event_day(e["time"]).isoformat()
        e["cancelled"]=bool(p.get("cancelled",0))
        e["is_usage"]=not e["cancelled"] and not e["undone"] and is_deduction(e)
        e["usage_units"]=-e["delta"] if e["is_usage"] else 0
        e["usage_cost"]=(e["cost"] if e["cost"] is not None else (money_ratio(p.get("price",0),e["usage_units"],p.get("start_units",20)))) if e["is_usage"] else 0
        e["estimated_cost"]=e["is_usage"] and e["cost"] is None
        e["archived"]=p.get("archived",0)
    for p in products:
        p["ref"]=json.loads(p["workbook_ref"]) if p["workbook_ref"] else None
        measured=next((e for e in events if e["product"]==p["id"] and e["kind"]=="correction" and not e["undone"] and e["after_units"] is not None),None)
        last=next((e for e in events if e["product"]==p["id"] and e["kind"] in ("scan","manual","correction","undo","legacy") and (e["delta"]!=0 or e["kind"]=="correction")),None)
        p["measured_units"]=measured["after_units"] if measured else None
        p["measured_time"]=measured["time"] if measured else None
        p["balance_basis"]="Measured" if measured and last and measured["id"]==last["id"] else ("Imported estimate" if p["import_opening"] and not last else "Estimated")
    annotate_order_counts(products)
    return [p for p in products if not p["cancelled"]],events,cycles,expenses

def summarize(data, baseline=None, schedule=None, purchase_baseline=None):
    products,events,cycles,expenses=data
    events=[e for e in events if not e.get("cancelled",False)]
    today=local_today(); iso=today.isoformat()
    active=[p for p in products if not p["archived"]]
    purchases=[p for p in products if not p["import_opening"]]
    dated_report_purchases=report_purchases(products)
    remaining=sum(p["remaining"]/2 for p in active)
    value=money_sum(money_ratio(p["price"],p["remaining"],p["start_units"]) for p in active)
    daily=defaultdict(lambda:[0,0.0])
    monthly=defaultdict(lambda:dict(purchase=0.0,purchased_g=0,usage=0.0,cost=0.0,expenses=0.0))
    catalog={}
    unknown_purchases=0
    for p in products:
        k=product_key(p["name"])
        item=catalog.setdefault(k,dict(name=p["name"],count=0,grams=0,cost=0,remaining=0,rating=0,manufacturer=p["manufacturer"],price_min=None,price_max=None,times_ordered=p["times_ordered"],opening_orders=p["opening_orders"],orders_since_reference=p["orders_since_reference"]))
        if not p["import_opening"]:
            item["count"]+=1; item["grams"]+=p["start_units"]/2; item["cost"]=money_sum((item["cost"],p["price"]))
        item["remaining"]+=p["remaining"]/2 if not p["archived"] else 0
        item["rating"]=max(item["rating"],p["rating"] or 0)
        ppg=money_ratio(p["price"],2,p["start_units"])
        item["price_min"]=ppg if item["price_min"] is None else min(item["price_min"],ppg)
        item["price_max"]=ppg if item["price_max"] is None else max(item["price_max"],ppg)
        # Spreadsheet references are eligible once explicitly dated, through today.
        # Undated references are never inferred to be new purchases.
        if p["import_opening"] and (not p["purchased"] or p["purchased"]>iso): continue
        if p["purchased"]:
            m=monthly[p["purchased"][:7]]; m["purchase"]=money_sum((m["purchase"],p["price"])); m["purchased_g"]+=p["start_units"]/2
        else: unknown_purchases=money_sum((unknown_purchases,p["price"]))
    for e in events:
        if e["is_usage"]:
            amount=e["usage_units"]/2
            d=daily[e["day"]]; d[0]+=amount; d[1]=money_sum((d[1],e["usage_cost"]))
            m=monthly[e["day"][:7]]; m["usage"]+=amount; m["cost"]=money_sum((m["cost"],e["usage_cost"]))
    for x in expenses: monthly[x["date"][:7]]["expenses"]+=x["pence"]/100
    def window(start,end):
        v=[a for d,a in daily.items() if start<=d<=end]; return sum(a[0] for a in v),money_sum(a[1] for a in v)
    first=min([e["day"] for e in events if e["day"]<=iso]+[p["purchased"] for p in products if p["purchased"] and p["purchased"]<=iso]+[iso])
    tracked=max(1,(today-date.fromisoformat(first)).days+1)
    avg_days=min(7,tracked)
    week,week_cost=window((today-timedelta(days=6)).isoformat(),iso)
    average=week/avg_days
    today_use,today_cost=window(iso,iso)
    month_use,month_cost=window(iso[:7]+"-01",iso)
    year_use,year_cost=window(iso[:4]+"-01-01",iso)
    all_use,all_cost=window("0000",iso)
    historical_grams=Decimal(baseline["total_grams"]) if baseline else Decimal(0)
    cutoff=baseline["cutoff_event_id"] if baseline else 0
    lifetime_app_usage=Decimal(sum(e["usage_units"] for e in events if e["day"]<=iso and e["id"]>cutoff))/2
    lifetime_usage=historical_grams+lifetime_app_usage
    cycle=next((x for x in cycles if x["start"]<=iso<=x["end"]),None)
    next_delivery=min([x["delivery"] for x in cycles if x["delivery"]>=iso],default=None)
    days_to=(date.fromisoformat(next_delivery)-today).days if next_delivery else None
    cycle_use,cycle_cost=window(cycle["start"],min(iso,cycle["end"])) if cycle else (0,0)
    cycle_reports=[]
    for x in cycles:
        u,cost=window(x["start"],x["end"])
        attached=[p for p in purchases if p["cycle_id"]==x["id"]]
        cycle_reports.append(dict(**x,used=u,usage_cost=cost,ordered=sum(p["start_units"]/2 for p in attached),purchase_cost=sum(p["price"] for p in attached)))
    schedule_reports=scheduled_cycles(schedule,today,daily,dated_report_purchases,cycles,expenses)
    next_cycle_start=None
    if schedule:
        cycle=next((x for x in schedule_reports if x["status"]=="Current"),None)
        next_delivery=min((x["delivery"] for x in schedule_reports if x["delivery"]>=iso),default=None)
        days_to=(date.fromisoformat(next_delivery)-today).days if next_delivery else None
        next_cycle_start=next((x["start"] for x in schedule_reports if x["status"]=="Upcoming"),None)
        cycle_use,cycle_cost=(cycle["used"],cycle["usage_cost"]) if cycle else (0,0)
        # Statistics and forecasting rates reset on delivery day; use elapsed days, not a calendar month.
        avg_days=cycle["day"] if cycle else 0
        average=cycle_use/avg_days if avg_days else 0
        week,week_cost=window(max(cycle["start"],(today-timedelta(days=6)).isoformat()),iso) if cycle else (0,0)
    daily_cost=(cycle_cost/avg_days if avg_days else 0) if schedule else week_cost/avg_days
    forecast_days=(date.fromisoformat(next_cycle_start)-today).days if schedule and next_cycle_start else days_to
    completed_cycles=[x for x in schedule_reports if x["status"]=="Previous"]
    recorded_cycles=[x for x in schedule_reports if x["status"]!="Upcoming"]
    cycle_average=(sum(x["purchase_cost"] for x in completed_cycles)/len(completed_cycles) if completed_cycles else None)
    flower=money_sum(p["price"] for p in purchases); extra=sum(x["pence"] for x in expenses)/100
    purchase_cutoff=purchase_baseline["cutoff_product_id"] if purchase_baseline else 0
    historical_purchase_total=Decimal(purchase_baseline["total_pence"])/100 if purchase_baseline else Decimal(0)
    new_purchase_total=sum((Decimal(str(p["price"])).quantize(Decimal(".01"),rounding=ROUND_HALF_UP) for p in purchases if p["id"]>purchase_cutoff),Decimal(0))
    lifetime_purchase_total=historical_purchase_total+new_purchase_total
    dates=[p["purchased"] for p in dated_report_purchases if p["purchased"] and p["purchased"]<=iso]
    months_active=None
    if dates:
        oldest=date.fromisoformat(min(dates)); months_active=(today.year-oldest.year)*12+today.month-oldest.month+1
    # End-of-period balances are derived only from dated, recorded event snapshots.
    # Migrated containers have an opening snapshot from the upgrade date, not earlier.
    by_product=defaultdict(list)
    for e in events:
        if e["after_units"] is not None and e["price_snapshot"] is not None and e["start_snapshot"]:
            by_product[e["product"]].append(e)
    def balance_at(end_day):
        known=0; unknown=0; balance=0.; balance_value=0.
        for p in products:
            if p["purchased"] and p["purchased"]>end_day: continue
            matches=[e for e in by_product[p["id"]] if e["day"]<=end_day]
            if not matches: unknown+=1; continue
            e=matches[0]; known+=1
            balance+=e["after_units"]/2; balance_value=money_sum((balance_value,money_ratio(e["price_snapshot"],e["after_units"],e["start_snapshot"])))
        return dict(balance=balance if known else None,balance_value=balance_value if known else None,known=known,unknown=unknown)
    for x in schedule_reports:
        x.update(balance_at(min(iso,x["end"])) if x["status"]!="Upcoming" else dict(balance=None,balance_value=None,known=None,unknown=None))
    # Fill calendar gaps since the first recorded month for continuous reporting.
    if products or events: monthly[iso[:7]]
    if monthly:
        start_month=date.fromisoformat(min(monthly.keys())+"-01")
        stop_month=today.replace(day=1)
        while start_month<=stop_month:
            monthly[start_month.strftime("%Y-%m")]
            start_month=(start_month.replace(day=28)+timedelta(days=4)).replace(day=1)
    annual=defaultdict(lambda:dict(purchase=0.0,purchased_g=0,usage=0.0,cost=0.0,expenses=0.0))
    for k,m in monthly.items():
        end_day=min(today,date.fromisoformat(k+"-01").replace(day=monthrange(int(k[:4]),int(k[5:]))[1])).isoformat()
        m.update(balance_at(end_day))
        a=annual[k[:4]]
        for field in ("purchase","purchased_g","usage","cost","expenses"): a[field]=money_sum((a[field],m[field]))
    finance_bars=[dict(label=date.fromisoformat(x["start"]).strftime("%d %b %y"),amount=x["purchase_cost"]) for x in recorded_cycles[-12:]]
    return dict(finance_bars=finance_bars,finance_peak=max([1]+[b["amount"] for b in finance_bars]),today=iso,remaining=remaining,value=value,active=active,monthly=dict(sorted(monthly.items(),reverse=True)),annual=dict(sorted(annual.items(),reverse=True)),daily=daily,
        catalog=sorted(catalog.values(),key=lambda x:x["name"].casefold()),repeat_count=max(0,len(purchases)-len({p["name"].casefold() for p in purchases})), unknown_purchases=unknown_purchases,undated_count=sum(not p["purchased"] for p in purchases),
        average=average,avg_days=avg_days,daily_cost=daily_cost,stock_days=remaining/average if average else None,
        today_use=today_use,week=week,month_use=month_use,year_use=year_use,all_use=all_use,baseline=baseline,historical_grams=historical_grams,lifetime_app_usage=lifetime_app_usage,lifetime_usage=lifetime_usage,month_cost=month_cost,year_cost=year_cost,all_cost=all_cost,purchase_baseline=purchase_baseline,historical_purchase_total=historical_purchase_total,new_purchase_total=new_purchase_total,lifetime_purchase_total=lifetime_purchase_total,total_orders=sum(x["times_ordered"] for x in catalog.values()),
        active_count=len(active),container_count=len(products),purchase_count=len(purchases),unassigned_count=sum(not p["tag"] for p in active),import_count=sum(p["import_opening"] for p in products),ledger_value=money_sum([p["price"] for p in purchases]+[money_ratio(p["price"],p["remaining"],p["start_units"]) for p in products if p["import_opening"]]),flower=flower,extra=extra,months_active=months_active,
        monthly_average=(sum(x["purchase"] for k,x in monthly.items() if k<=iso[:7])/months_active if months_active else None),
        cycle=cycle,cycle_use=cycle_use,cycle_cost=cycle_cost,next_delivery=next_delivery,days_to=days_to,schedule_start=schedule,schedule_reports=schedule_reports,next_cycle_start=next_cycle_start,completed_cycles=len(completed_cycles),recorded_cycles=recorded_cycles,cycle_average=cycle_average,
        projected=remaining-average*forecast_days if forecast_days is not None and average else None,
        cycle_reports=cycle_reports,stock_delivery_ratio=(remaining/forecast_days if forecast_days else None),forecast_days=forecast_days,
        month_end_days=monthrange(today.year,today.month)[1]-today.day,
        year_purchase=sum(x["purchase"] for k,x in monthly.items() if k.startswith(iso[:4]) and k<=iso[:7]),
        year_expenses=sum(x["expenses"] for k,x in monthly.items() if k.startswith(iso[:4]) and k<=iso[:7]),
        month_purchase=monthly.get(iso[:7],{}).get("purchase",0),month_expenses=monthly.get(iso[:7],{}).get("expenses",0),
        legacy=sum(e["is_usage"] and e["kind"]=="legacy" for e in events),
        reconciliation=money_sum(money_ratio(p["price"],p["start_units"]-p["remaining"],p["start_units"]) for p in purchases),
        all_remaining_value=money_sum(money_ratio(p["price"],p["remaining"],p["start_units"]) for p in products))

def csv_safe(v):
    if v is None: return ""
    if isinstance(v,str) and (v.lstrip().startswith(("=","+","-","@")) or v.startswith(("\t","\r","\n"))): return "'"+v
    return v

def csv_bytes(headers,rows):
    out=io.StringIO(newline="")
    w=csv.writer(out)
    w.writerow(headers)
    w.writerows([csv_safe(v) for v in r] for r in rows)
    return out.getvalue().encode("utf-8-sig")

def grams(v): return None if v is None else v/2
def money_decimal(v): return Decimal(str(v))
def money_sum(values): return float(sum((money_decimal(v) for v in values),Decimal(0)))
@app.template_filter("money_ratio")
def money_ratio(price,units,start): return float(money_decimal(price)*units/start)
def cash(v): return None if v is None else format(money_decimal(v).quantize(Decimal(".01"),rounding=ROUND_HALF_UP),".2f")

def transaction_csv(events):
    return csv_bytes(["Transaction ID","Timestamp UTC","Local date (UK)","Container ID","Product at event","Current product label (reference)",
        "Event type","Original NFC tag at event","Manufacturer at event","THC % at event","CBD % at event","Batch at event",
        "Starting grams at event","Previous grams","Change grams (signed)","Remaining grams","Container price GBP at event",
        "Price per gram GBP at event","Recorded usage cost GBP (signed)","Estimated historical usage cost GBP","Reversed","Reverses transaction ID","Purchase cycle ID at event","Notes","Cancelled container","Original change grams (audit only)","Original usage cost GBP (audit only)"],
        ((e["id"],e["time"],e["day"],e["product"],e["product_name"],e["display_name"],e["kind"],e["tag_snapshot"],e["manufacturer_snapshot"],
          e["thc_snapshot"],e["cbd_snapshot"],e["batch_snapshot"],grams(e["start_snapshot"]),grams(e["before_units"]),0 if e["cancelled"] else grams(e["delta"]),
          grams(e["after_units"]),cash(e["price_snapshot"]),cash(money_ratio(e["price_snapshot"],2,e["start_snapshot"])) if e["price_snapshot"] is not None and e["start_snapshot"] else None,
          cash(0) if e["cancelled"] else cash(e["cost"]),cash(e["usage_cost"]) if e["estimated_cost"] else None,"Yes" if e["undone"] else "No",e["reverses"],e["cycle_snapshot"],e["detail"],"Yes" if e["cancelled"] else "No",grams(e["delta"]),cash(e["cost"])) for e in reversed(events)))

def exports(data, history=(), schedule=None, purchase_history=()):
    products,events,cycles,expenses=data
    s=summarize(data,history[0] if history else None,schedule,purchase_history[0] if purchase_history else None)
    result={"transactions.csv":transaction_csv(events)}
    result["inventory.csv"]=csv_bytes(["Container ID","Product","Original NFC tag","Manufacturer","THC %","CBD %","Batch","Rating 0-5","Purchase date","Purchase cycle ID","Starting grams","Remaining grams","Balance basis","Last measured grams","Last measurement UTC","Net stock reduction grams","Price GBP","Price per gram GBP","Net stock reduction value GBP","Remaining value GBP","Archived","Notes","Times ordered","Restocked from container ID"],
        ((p["id"],p["name"],p["original_tag"],p["manufacturer"],p["thc"],p["cbd"],p["batch"],p["rating"],p["purchased"],p["cycle_id"],
          grams(p["start_units"]),grams(p["remaining"]),p["balance_basis"],grams(p["measured_units"]),p["measured_time"],grams(p["start_units"]-p["remaining"]) if not p["import_opening"] else None,cash(p["price"]),cash(money_ratio(p["price"],2,p["start_units"])),
          cash(money_ratio(p["price"],p["start_units"]-p["remaining"],p["start_units"])) if not p["import_opening"] else None,cash(money_ratio(p["price"],p["remaining"],p["start_units"])),bool(p["archived"]),p["notes"],p["times_ordered"],p["restocked_from"]) for p in products))
    result["purchases.csv"]=csv_bytes(["Container ID","Purchase date","Purchase cycle ID","Product","Manufacturer","Batch","THC %","CBD %","Purchased grams","Purchase cost GBP","Price per gram GBP","Rating","Notes","Restocked from container ID","Purchase source"],
        ((p["id"],p["purchased"],p["cycle_id"],p["name"],p["manufacturer"],p["batch"],p["thc"],p["cbd"],grams(p["start_units"]),cash(p["price"]),cash(money_ratio(p["price"],2,p["start_units"])),p["rating"],p["notes"],p["restocked_from"],purchase_source(p)) for p in report_purchases(products)))
    result["workbook_reference.csv"]=csv_bytes(["Container ID","Product","Source row","Order QTY","Price GBP","Original remaining grams","Original cost GBP","Tried","Second cost GBP","Good","Opening valuation basis"],((p["id"],p["name"],p["ref"]["row"],p["ref"]["order_qty"],p["ref"]["current_price"],p["ref"]["raw_remaining"],p["ref"]["original_cost"],p["ref"]["tried"],p["ref"]["repeat_cost"],p["ref"]["good"],p["ref"]["valuation_basis"]) for p in products if p["ref"]))
    result["prescriptions.csv"]=csv_bytes(["Cycle ID","Start","End (inclusive)","Next delivery","Allowance grams","Container purchases assigned grams","Recorded cycle usage grams","Purchase value GBP","Recorded usage value GBP","Notes"],
        ((x["id"],x["start"],x["end"],x["delivery"],grams(x["allowance_units"]),x["ordered"],x["used"],cash(x["purchase_cost"]),cash(x["usage_cost"]),x["notes"]) for x in s["cycle_reports"]))
    result["prescription_schedule.csv"]=csv_bytes(["Cycle number","Start","End (inclusive)","Expected delivery","Status","Prescribed allowance grams (if recorded for exact dates)","Dated purchases grams","Recorded usage grams","Purchase value GBP","Recorded usage value GBP","Prescription date","Other expenses GBP","Total spend GBP","Known period-end stock grams","Known period-end value GBP","Containers with known balance","Containers without known balance"],
        ((x["number"],x["start"],x["end"],x["delivery"],x["status"],grams(x["allowance_units"]),x["ordered"],x["used"],cash(x["purchase_cost"]),cash(x["usage_cost"]),x["prescription"],cash(x["expenses"]),cash(x["total_spend"]),x["balance"],cash(x["balance_value"]),x["known"],x["unknown"]) for x in s["schedule_reports"]))
    c=s["cycle"] if schedule else None
    current_lines=[]
    if c:
        current_lines += [(c["start"],c["end"],p["date"],"Medication purchase",p["id"],p["name"],"Flower",p["grams"],cash(p["price"])) for p in c["purchase_items"]]
        current_lines += [(c["start"],c["end"],x["date"],"Additional expense",x["id"],x["description"],x["category"],None,cash(x["pence"]/100)) for x in c["expense_items"]]
    result["current_cycle_spending.csv"]=csv_bytes(["Cycle start","Cycle end","Recorded date","Type","Record ID","Product or description","Category","Purchased grams","Amount GBP"],sorted(current_lines,key=lambda row:(row[2],row[3],row[4])))
    result["current_cycle_purchases.csv"]=csv_bytes(["Cycle start","Cycle end","Purchase date","Container ID","Product","Purchased grams","Amount GBP","Purchase source"],
        ((c["start"],c["end"],p["date"],p["id"],p["name"],p["grams"],cash(p["price"]),p["source"]) for p in (c["purchase_items"] if c else [])))
    result["expenses.csv"]=csv_bytes(["Expense ID","Date","Category","Description","Amount GBP"],((x["id"],x["date"],x["category"],x["description"],cash(x["pence"]/100)) for x in expenses))
    result["monthly_reports.csv"]=csv_bytes(["Month","Dated flower purchases grams","Dated flower purchase expenditure GBP","Net recorded usage grams","Recorded usage cost GBP (legacy estimated where unknown)","Other expenses GBP","Total purchase plus expense GBP","Known period-end grams (current month to date)","Known period-end value GBP","Containers with known balance","Containers without known balance"],
        ((k,x["purchased_g"],cash(x["purchase"]),x["usage"],cash(x["cost"]),cash(x["expenses"]),cash(x["purchase"]+x["expenses"]),x["balance"],cash(x["balance_value"]),x["known"],x["unknown"]) for k,x in s["monthly"].items()))
    result["annual_reports.csv"]=csv_bytes(["Year","Dated purchases grams","Flower purchase cost GBP","Recorded usage grams","Recorded usage value GBP","Other expenses GBP","Total spend GBP"],
        ((k,x["purchased_g"],cash(x["purchase"]),x["usage"],cash(x["cost"]),cash(x["expenses"]),cash(x["purchase"]+x["expenses"])) for k,x in s["annual"].items()))
    result["daily_reports.csv"]=csv_bytes(["Local date","Net recorded usage grams","Recorded usage cost GBP (legacy estimated where unknown)"],
        ((d,a[0],cash(a[1])) for d,a in sorted(s["daily"].items())))
    result["lifetime_usage.csv"]=csv_bytes(
        ["Baseline ID","Status","Imported at UTC","Source","Historical grams","Overlap policy","Excluded-through event ID","App usage counted grams","Lifetime usage grams"],
        ((h["id"],"Active" if i==0 else "Superseded",h["imported_at"],h["source"],h["total_grams"],h["mode"],h["cutoff_event_id"],
          str(s["lifetime_app_usage"]) if i==0 else None,str(s["lifetime_usage"]) if i==0 else None) for i,h in enumerate(history))
        if history else [(None,"App only",None,None,"0","all",0,str(s["lifetime_app_usage"]),str(s["lifetime_usage"]))])
    result["lifetime_purchases.csv"]=csv_bytes(
        ["Baseline ID","Status","Imported at UTC","Source","Historical medication purchase value GBP","Overlap policy","Excluded-through container ID","New purchase value GBP","Lifetime medication purchase value GBP"],
        ((h["id"],"Active" if i==0 else "Superseded",h["imported_at"],h["source"],cash(Decimal(h["total_pence"])/100),h["mode"],h["cutoff_product_id"],
          cash(s["new_purchase_total"]) if i==0 else None,cash(s["lifetime_purchase_total"]) if i==0 else None) for i,h in enumerate(purchase_history))
        if purchase_history else [(None,"App only",None,None,"0.00","all",0,cash(s["new_purchase_total"]),cash(s["lifetime_purchase_total"]))])
    result["order_counts.csv"]=csv_bytes(["Product","Opening Tried count","New registered orders","Total times ordered"],
        ((x["name"],x["opening_orders"],x["orders_since_reference"],x["times_ordered"]) for x in s["catalog"]))
    return result

def atomic_write(path,payload):
    if path.exists() and path.read_bytes() == payload: return
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix=".csv-")
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(payload); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

# Backup scheduling is local to this installation, not overwritten by restored
# ledger files. The existing maintenance worker checks every minute.
BACKUP_DEFAULTS=dict(frequency="daily",weekday=0,monthday=1,at="00:00",retention=30,last_slot=None,
                     destination="local",usb_drive="",usb_last_slot=None,usb_error="")
RESTORE_LIMIT=32*1024*1024
RESTORE_TTL=900
BACKUP_NAME=re.compile(r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|(?:scheduled|manual|pre-restore)-[0-9]{8}T[0-9]{6}(?:-[a-f0-9]{8})?)\.db")

def backup_folder():
    folder=ROOT/"backups"; folder.mkdir(exist_ok=True,mode=0o700); return folder

def backup_config():
    path=ROOT/"backup-settings.json"
    if not path.exists(): return dict(BACKUP_DEFAULTS)
    return {**BACKUP_DEFAULTS,**json.loads(path.read_text())}

def save_backup_config(config):
    atomic_write(ROOT/"backup-settings.json",json.dumps(config,sort_keys=True).encode())

def backup_slots(config,instant):
    """Return latest due and next UTC instants, interpreting the clock in UK time."""
    local=instant.astimezone(TZ); today=local.date()
    hour,minute=map(int,config["at"].split(":"))
    def slot(day):
        return datetime(day.year,day.month,day.day,hour,minute,tzinfo=TZ).astimezone(timezone.utc)
    freq=config["frequency"]
    if freq=="daily":
        days=[today+timedelta(days=n) for n in (-1,0,1)]
    elif freq=="weekly":
        day=today-timedelta(days=(today.weekday()-config["weekday"])%7)
        days=[day+timedelta(days=n*7) for n in (-1,0,1)]
    else:
        days=[]
        for offset in (-1,0,1):
            month_index=today.year*12+today.month-1+offset
            year,month=divmod(month_index,12); month+=1
            days.append(date(year,month,min(config["monthday"],monthrange(year,month)[1])))
    slots=[slot(day) for day in days]
    return max(x for x in slots if x<=instant),min(x for x in slots if x>instant)

def slot_key(instant): return instant.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S")

# Only an explicitly mounted USB partition below this dedicated host directory
# is eligible. Never expose the host root or write into an unmounted directory.
USB_ROOT=Path("/usb-backups")
USB_ID=re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")

def mount_unescape(value):
    return re.sub(r"\\([0-7]{3})",lambda m:chr(int(m[1],8)),value)

def usb_mounts():
    drives={}
    try: lines=Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError: return drives
    for line in lines:
        fields=line.split()
        if len(fields)<10 or "-" not in fields: continue
        path=Path(mount_unescape(fields[4]))
        if path.parent!=USB_ROOT or not USB_ID.fullmatch(path.name): continue
        try:
            major,minor=map(int,fields[2].split(":"))
            device=Path("/sys/dev/block")/fields[2]
            # USB devices have a USB bus ancestor in the kernel device tree.
            if not device.exists() or not any(re.fullmatch(r"usb\d+",part) for part in device.resolve().parts): continue
            if os.makedev(major,minor)==ROOT.stat().st_dev: continue
            drives[path.name]=dict(id=path.name,mount_id=int(fields[0]),device=os.makedev(major,minor),path=path,
                readonly="ro" in fields[5].split(","))
        except (OSError,ValueError): continue
    return drives

def mount_id(fd):
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"): return int(line.split()[1])
    raise OSError("Cannot verify USB mount identity")

@contextmanager
def open_usb_mount(ident):
    drive=usb_mounts().get(ident)
    if not drive: raise OSError("USB drive is not mounted")
    fd=os.open(drive["path"],os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        # If unmounted or replaced between discovery and open, don't write.
        if os.fstat(fd).st_dev!=drive["device"] or mount_id(fd)!=drive["mount_id"]:
            raise OSError("USB drive changed or disconnected")
        yield fd,drive
    finally: os.close(fd)

@contextmanager
def usb_folder(ident,create=False):
    with open_usb_mount(ident) as (root_fd,drive):
        if create:
            if drive["readonly"]: raise OSError("USB drive is read-only")
            try: os.mkdir("FlowerLedger",mode=0o700,dir_fd=root_fd)
            except FileExistsError: pass
        fd=os.open("FlowerLedger",os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=root_fd)
        try:
            if os.fstat(fd).st_dev!=drive["device"] or mount_id(fd)!=drive["mount_id"]:
                raise OSError("Backup directory is not on the selected USB drive")
            # A pinned directory descriptor cannot resolve to the SD card even
            # after a lazy unmount. USB writes use descriptor-relative syscalls.
            yield fd
        finally: os.close(fd)

def usb_drives():
    drives=[]
    for ident in sorted(usb_mounts()):
        try:
            with open_usb_mount(ident) as (fd,drive):
                space=os.fstatvfs(fd)
                drives.append(dict(id=ident,free=f"{space.f_bavail*space.f_frsize/1024**3:.2f} GB",
                    readonly=drive["readonly"]))
        except OSError: continue
    return drives

def backup_files(folder=None):
    if folder is None: folder=backup_folder()
    return sorted((p for p in folder.iterdir() if BACKUP_NAME.fullmatch(p.name) and not p.is_symlink() and p.is_file()),
                  key=lambda p:(p.stat().st_mtime,p.name),reverse=True)

def backup_rows(folder,location):
    return [dict(name=p.name,size=p.stat().st_size,location=location,
        timestamp=datetime.fromtimestamp(p.stat().st_mtime,TZ).strftime("%d %b %Y %H:%M"),
        mtime=p.stat().st_mtime) for p in backup_files(folder)]

def backup_info():
    with maintenance_lock():
        config=backup_config(); due,next_slot=backup_slots(config,now())
        files=backup_rows(backup_folder(),"local"); drives=usb_drives()
        for drive in drives:
            try:
                with usb_folder(drive["id"]) as fd:
                    files.extend(backup_rows(Path(f"/proc/self/fd/{fd}"),"usb:"+drive["id"]))
            except OSError: pass
        files.sort(key=lambda f:(f["mtime"],f["name"]),reverse=True)
        selected=next((d for d in drives if d["id"]==config["usb_drive"]),None)
        usb_enabled=config["destination"] in ("usb","both")
        local_enabled=config["destination"] in ("local","both")
        local_due=local_enabled and (config["last_slot"] or "")<slot_key(due)
        usb_due=usb_enabled and (config["usb_last_slot"] or "")<slot_key(due)
        usb_status=("Not selected" if not config["usb_drive"] else "Disconnected / not mounted" if not selected else
                    "Read-only" if selected["readonly"] else "Connected · "+selected["free"]+" free")
        if config["usb_error"] and usb_enabled: usb_status+=" · "+config["usb_error"]
        next_label=next_slot.astimezone(TZ).strftime("%d %b %Y %H:%M")
        if local_due or (usb_due and selected and not selected["readonly"]):
            next_label="Due now (next maintenance check)"
        elif usb_due: next_label+=" · USB catch-up pending"
        return dict(config=config,count=len(files),files=files,drives=drives,usb_status=usb_status,
            last=files[0]["timestamp"] if files else "None yet",next=next_label,
            last_local=next((f["timestamp"] for f in files if f["location"]=="local"),"None yet"),
            last_usb=next((f["timestamp"] for f in files if f["location"]=="usb:"+config["usb_drive"]),"None visible"))

def prune_backups(config,folder=None):
    # Manual and pre-restore safety copies are never silently removed.
    scheduled=[p for p in backup_files(folder) if p.name.startswith("scheduled-") or re.fullmatch(r"\d{4}-\d{2}-\d{2}\.db",p.name)]
    for p in scheduled[config["retention"]:]: p.unlink()

def backup_name(kind,instant):
    suffix="" if kind=="scheduled" else "-"+secrets.token_hex(4)
    return f"{kind}-{slot_key(instant)}{suffix}.db"

def make_named_backup(kind,instant=None):
    path=backup_folder()/backup_name(kind,instant or now())
    if not path.exists(): atomic_backup(path)
    return path

def make_usb_backup(ident,kind,instant=None):
    name=backup_name(kind,instant or now())
    with usb_folder(ident,create=True) as fd:
        try:
            existing=os.stat(name,dir_fd=fd,follow_symlinks=False)
        except FileNotFoundError: existing=None
        if existing is not None:
            if not stat.S_ISREG(existing.st_mode): raise OSError("Invalid existing USB backup")
            # An atomic scheduled copy may already exist after a restart.
            os.fsync(fd)
            return name
        # SQLite can canonicalize paths; make a consistent temporary snapshot
        # locally, then copy to the USB using only pinned directory descriptors.
        with tempfile.TemporaryDirectory() as tmp:
            snapshot=Path(tmp)/"snapshot.db"
            atomic_backup(snapshot)
            temp=".backup-"+secrets.token_hex(16)
            out=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
            try:
                with os.fdopen(out,"wb") as target, snapshot.open("rb") as source:
                    shutil.copyfileobj(source,target); target.flush(); os.fsync(target.fileno())
                os.replace(temp,name,src_dir_fd=fd,dst_dir_fd=fd)
                os.fsync(fd)
            finally:
                try: os.unlink(temp,dir_fd=fd)
                except FileNotFoundError: pass
    return name

def scheduled_backup():
    config=backup_config(); due,_=backup_slots(config,now()); key=slot_key(due)
    if config["destination"] in ("local","both"):
        if (config["last_slot"] or "")<key:
            make_named_backup("scheduled",due)
            config["last_slot"]=key; save_backup_config(config)
        prune_backups(config)
    if config["destination"] in ("usb","both"):
        before=dict(config)
        try:
            if (config["usb_last_slot"] or "")<key:
                make_usb_backup(config["usb_drive"],"scheduled",due)
                config["usb_last_slot"]=key
            with usb_folder(config["usb_drive"]) as fd:
                prune_backups(config,Path(f"/proc/self/fd/{fd}"))
            config["usb_error"]=""
        except (OSError,sqlite3.Error) as e:
            config["usb_error"]="USB backup unavailable; retrying"
            if before["usb_error"]!=config["usb_error"]: log.warning("USB backup unavailable: %s",e)
        if config!=before: save_backup_config(config)

def restore_staging():
    folder=ROOT/".restore-staging"; folder.mkdir(exist_ok=True,mode=0o700); return folder

def clean_restore_staging():
    for path in restore_staging().glob("*.db"):
        if path.stat().st_mtime<time.time()-RESTORE_TTL: path.unlink(missing_ok=True)

def maintain():
    # Serialize refreshes so simultaneous scans cannot publish older snapshots.
    with maintenance_lock():
        scheduled_backup()
        clean_restore_staging()
        folder=ROOT/"csv"; folder.mkdir(exist_ok=True,mode=0o700)
        backups=backup_folder(); day=local_today().isoformat()
        with db() as c: result=exports(dataset(c),historical_imports(c),schedule_start(c),historical_purchase_imports(c))
        daily_folder=backups/day; daily_folder.mkdir(exist_ok=True,mode=0o700)
        for filename,payload in result.items():
            atomic_write(folder/filename,payload)
            atomic_write(daily_folder/filename,payload)
        import shutil
        for path in sorted(p for p in backups.glob("????-??-??") if p.is_dir())[:-30]: shutil.rmtree(path)

@app.post("/backup/settings")
def backup_settings():
    freq=request.form.get("frequency")
    at=request.form.get("at","")
    try:
        weekday=int(request.form.get("weekday","0")); monthday=int(request.form.get("monthday","1")); retention=int(request.form.get("retention","30"))
        if freq not in ("daily","weekly","monthly") or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d",at) or not 0<=weekday<=6 or not 1<=monthday<=31 or not 1<=retention<=365: raise ValueError
    except ValueError: abort(400,"Invalid backup schedule")
    with maintenance_lock():
        old=backup_config()
        destination=request.form.get("destination",old["destination"])
        ident=request.form.get("usb_drive",old["usb_drive"])
        if destination not in ("local","usb","both") or (ident and not USB_ID.fullmatch(ident)):
            abort(400,"Invalid backup destination")
        if destination in ("usb","both") and (not ident or (ident!=old["usb_drive"] and ident not in usb_mounts())):
            abort(400,"Select a mounted USB drive")
        config={**old,"frequency":freq,"at":at,"weekday":weekday,"monthday":monthday,"retention":retention,
                "destination":destination,"usb_drive":ident}
        due=slot_key(backup_slots(config,now())[0])
        if any(config[k]!=old[k] for k in ("frequency","at","weekday","monthday")):
            config["last_slot"]=config["usb_last_slot"]=due
        if ident!=old["usb_drive"] or (destination in ("usb","both") and old["destination"]=="local"):
            config["usb_last_slot"]=None
            config["usb_error"]=""
        if destination in ("local","both") and old["destination"]=="usb": config["last_slot"]=None
        save_backup_config(config)
    flash("Backup schedule and destination saved. Missed backups catch up when the destination is available.")
    return redirect(url_for("home",tab="settings",_anchor="backup-settings"))

@app.post("/backup/now")
def backup_now():
    with maintenance_lock(), database_gate():
        config=backup_config(); messages=[]
        for location in ("local","usb"):
            if config["destination"] not in (location,"both"): continue
            try:
                if location=="local": name=make_named_backup("manual").name
                else: name=make_usb_backup(config["usb_drive"],"manual")
                messages.append(f"Backup saved ({location.upper()}): {name}")
            except (OSError,sqlite3.Error) as e:
                log.warning("Manual %s backup failed: %s",location,e)
                messages.append(f"{location.upper()} backup failed. Check the drive and available space.")
        for message in messages: flash(message)
    return redirect(url_for("home",tab="settings",_anchor="backup-settings"))

def named_backup(name):
    if not BACKUP_NAME.fullmatch(name): abort(404)
    path=backup_folder()/name
    if not path.is_file() or path.is_symlink(): abort(404)
    return path

def read_named_backup(name,location,limit=-1):
    if not BACKUP_NAME.fullmatch(name): abort(404)
    if location=="local":
        with named_backup(name).open("rb") as f: return f.read(limit)
    if not location.startswith("usb:") or not USB_ID.fullmatch(location[4:]): abort(404)
    try:
        with usb_folder(location[4:]) as folder:
            fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=folder)
            with os.fdopen(fd,"rb") as f:
                if not stat.S_ISREG(os.fstat(f.fileno()).st_mode): abort(404)
                return f.read(limit)
    except OSError: abort(404,"USB backup is not available")

@app.get("/backup/file/<name>")
def backup_file(name):
    with maintenance_lock():
        content=read_named_backup(name,request.args.get("location","local"))
        return Response(content,mimetype="application/octet-stream",headers={"Content-Disposition":f'attachment; filename="{name}"'})

def restore_serializer(): return URLSafeTimedSerializer(app.secret_key,salt="database-restore-v1")

def open_restore(path):
    c=sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1",uri=True,timeout=10)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA trusted_schema=OFF")
    c.execute("PRAGMA query_only=ON")
    return c

def schema_columns(c):
    return {r[0]:{col[1]: (col[2].upper(),col[5]) for col in c.execute('PRAGMA table_info("'+r[0].replace('"','""')+'")')}
            for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}

def validate_database_restore(source,live):
    """Validate compatible ledger data; never install uploaded SQL schema."""
    if source.stat().st_size>RESTORE_LIMIT or source.stat().st_size<100: raise ValueError("Invalid database size")
    with source.open("rb") as f:
        if f.read(16)!=b"SQLite format 3\x00": raise ValueError("Not a SQLite database")
    with closing(open_restore(source)) as c:
        if c.execute("PRAGMA integrity_check").fetchall()[0][0]!="ok": raise ValueError("Database integrity check failed")
        if c.execute("SELECT 1 FROM sqlite_master WHERE type IN ('view','trigger') OR (type='table' AND upper(sql) LIKE 'CREATE VIRTUAL TABLE%')").fetchone(): raise ValueError("Unexpected database objects")
        expected=schema_columns(live)
        if schema_columns(c)!=expected: raise ValueError("Backup is not compatible with this Flower Ledger version")
        if c.execute("PRAGMA foreign_key_check").fetchone(): raise ValueError("Invalid foreign keys")
        if c.execute("SELECT 1 FROM products WHERE name IS NULL OR typeof(remaining)!='integer' OR typeof(start_units)!='integer' OR remaining<0 OR start_units<=0 OR remaining>start_units OR price IS NULL OR price<0 OR abs(price)>100000 LIMIT 1").fetchone(): raise ValueError("Invalid stock or price")
        if c.execute("SELECT 1 FROM events e LEFT JOIN products p ON p.id=e.product WHERE p.id IS NULL OR typeof(e.delta)!='integer' LIMIT 1").fetchone(): raise ValueError("Invalid transaction references")
        data=dataset(c); hist=historical_imports(c); purchases=historical_purchase_imports(c); schedule=schedule_start(c)
        summary=summarize(data,hist[0] if hist else None,schedule,purchases[0] if purchases else None)
        exports(data,hist,schedule,purchases)
        return dict(products=len(data[0]),transactions=len(data[1]),remaining=summary["remaining"],cycle_use=summary["cycle_use"],cycle_cost=summary["cycle_cost"])

@app.post("/restore/preview")
def restore_preview():
    with maintenance_lock():
        clean_restore_staging()
        nonce=secrets.token_hex(24); stage=restore_staging()/(nonce+".db")
        try:
            if request.form.get("saved"):
                filename=request.form["saved"]
                content=read_named_backup(filename,request.form.get("location","local"),RESTORE_LIMIT+1)
            else:
                upload=request.files.get("database")
                if not upload or not upload.filename: abort(400,"Select a database backup")
                filename=Path(upload.filename).name[:150]
                content=upload.stream.read(RESTORE_LIMIT+1)
            if len(content)>RESTORE_LIMIT: raise ValueError("Backup exceeds 32 MB")
            atomic_write(stage,content)
            with db() as live:
                preview=validate_database_restore(stage,live)
                revision=live_revision(live)
            token=restore_serializer().dumps(dict(nonce=nonce,digest=hashlib.sha256(content).hexdigest(),revision=revision))
        except (ValueError,sqlite3.Error,KeyError,TypeError,ArithmeticError,OSError) as e:
            stage.unlink(missing_ok=True); abort(400,"Backup validation failed: "+str(e))
    return render_template("restore_preview.html",preview=preview,filename=filename,token=token,csrf=CSRF)

@app.post("/restore/confirm")
def restore_confirm():
    try:
        payload=restore_serializer().loads(request.form.get("token",""),max_age=RESTORE_TTL)
        nonce=payload["nonce"]
        if not re.fullmatch(r"[a-f0-9]{48}",nonce): raise ValueError
    except (BadSignature,KeyError,ValueError,TypeError): abort(400,"Restore preview expired or invalid")
    if request.form.get("confirm")!="restore": abort(400,"Explicit restore confirmation required")
    with maintenance_lock(), database_gate(exclusive=True):
        stage=restore_staging()/(nonce+".db")
        if not stage.is_file() or hashlib.sha256(stage.read_bytes()).hexdigest()!=payload["digest"]: abort(409,"Restore preview is no longer available")
        try:
            with closing(sqlite3.connect(DB,timeout=30)) as live:
                live.row_factory=sqlite3.Row
                if live_revision(live)!=payload["revision"]: abort(409,"The live ledger changed since preview. Preview the restore again.")
                validate_database_restore(stage,live)
                safety=make_named_backup("pre-restore")
                # Copy only compatible table data into the existing trusted schema.
                # Single SQLite transaction: any error leaves the live database intact.
                with closing(open_restore(stage)) as source, live:
                    live.execute("BEGIN IMMEDIATE")
                    tables=schema_columns(live)
                    for table,columns in tables.items():
                        names=",".join('"'+name+'"' for name in columns)
                        live.execute(f'DELETE FROM "{table}"')
                        if table!="pending_scans":
                            live.executemany(f'INSERT INTO "{table}" ({names}) VALUES ({",".join("?" for _ in columns)})',
                                             source.execute(f'SELECT {names} FROM "{table}"'))
                    # Force a live dashboard refresh even if the backup has the same IDs/counts.
                    live.execute("INSERT INTO settings(key,value) VALUES('restore_revision',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(secrets.token_hex(16),))
                    if live.execute("PRAGMA integrity_check").fetchone()[0]!="ok": raise ValueError("Restored database failed integrity check")
        except (ValueError,sqlite3.Error,KeyError,TypeError,ArithmeticError,OSError) as e:
            abort(400,"Restore failed; original ledger retained: "+str(e))
        try: stage.unlink(missing_ok=True)
        except OSError: log.exception("Unable to remove consumed restore staging file")
    flash(f"Database restored. Previous ledger saved as {safety.name}.")
    return redirect(url_for("home",tab="overview"))

def filter_events(events):
    search=request.args.get("q","").strip().casefold(); start=request.args.get("from",""); end=request.args.get("to",""); kind=request.args.get("kind","")
    return [e for e in events if (not search or search in " ".join(str(e.get(k) or "") for k in ("display_name","tag_snapshot","product","batch_snapshot")).casefold())
            and (not start or e["day"]>=start) and (not end or e["day"]<=end) and (not kind or e["kind"]==kind)]

@app.get("/export")
def old_export():
    return redirect(url_for("download",filename="inventory.csv"))

@app.get("/csv/<filename>")
def download(filename):
    with db() as c: data=dataset(c); history=historical_imports(c); schedule=schedule_start(c); purchase_history=historical_purchase_imports(c)
    if filename=="transactions.csv": payload=transaction_csv(filter_events(data[1]))
    else:
        payload=exports(data,history,schedule,purchase_history).get(filename)
        if payload is None: abort(404)
    return Response(payload,mimetype="text/csv",headers={"Content-Disposition":f'attachment; filename="{filename}"'})

@app.get("/backup")
def backup():
    with maintenance_lock(), database_gate(), tempfile.TemporaryDirectory() as d:
        p=Path(d)/"tracker.db"; atomic_backup(p); content=p.read_bytes()
    return Response(content,mimetype="application/octet-stream",headers={"Content-Disposition":"attachment; filename=tracker.db"})

@app.template_filter("gbp")
def gbp(v): return "—" if v is None else "£"+format(money_decimal(v).quantize(Decimal(".01"),rounding=ROUND_HALF_UP),",.2f")
@app.template_filter("g")
def fmt_g(v): return "—" if v is None else f"{v:,.2f}".rstrip("0").rstrip(".")+"g"
@app.template_filter("num")
def fmt_num(v): return "—" if v is None else f"{v:,.1f}"
@app.template_filter("ukdate")
def ukdate(v): return date.fromisoformat(v).strftime("%d %b %Y") if v else "Not recorded"

@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(409)
def user_error(e):
    if request.endpoint=="scan": return jsonify(message=e.description),e.code
    return render_template("error.html",message=e.description),e.code

def uk_midnight_ms(day):
    """A UK calendar date's midnight as an absolute UTC instant, including DST."""
    return int(datetime.combine(date.fromisoformat(day),datetime.min.time(),tzinfo=TZ).timestamp()*1000)

def live_revision(c):
    # Normal writes append immutable ledger records; settings and manual cycles can
    # be edited in place. Compare a compact fingerprint in the same DB snapshot.
    changes=[]
    for table in ("events","expenses","historical_usage_imports","historical_purchase_imports","products"):
        changes.append(tuple(c.execute(f"SELECT COUNT(*),COALESCE(MAX(id),0) FROM {table}").fetchone()))
    changes.extend([tuple(r) for r in c.execute("SELECT * FROM cycles ORDER BY id")])
    changes.extend([tuple(r) for r in c.execute("SELECT key,value FROM settings ORDER BY key")])
    # Detect reconciled historical edits even when counts and maximum IDs match.
    changes.extend(tuple(r) for r in c.execute("SELECT id,remaining,price,tag,archived,cancelled FROM products ORDER BY id"))
    changes.extend(tuple(r) for r in c.execute("SELECT id,delta,cost,undone,time FROM events ORDER BY id"))
    return hashlib.sha256(json.dumps(changes,ensure_ascii=False).encode()).hexdigest()

def live_clock(s,revision):
    # On delivery day the current cycle has already begun at UK midnight;
    # its next delivery target is the following cycle, not zero days away.
    target=s["next_cycle_start"] if s["schedule_start"] else s["next_delivery"]
    cycle_start=s["cycle"]["start"] if s["schedule_start"] and s["cycle"] else None
    return dict(revision=revision,today=s["today"],now_ms=int(now().timestamp()*1000),
        target_date=target,target_ms=uk_midnight_ms(target) if target else None,
        rollover_ms=uk_midnight_ms((date.fromisoformat(s["today"])+timedelta(days=1)).isoformat()),
        cycle_start_ms=uk_midnight_ms(cycle_start) if cycle_start else None,
        scheduled=bool(s["schedule_start"]),remaining=s["remaining"],cycle_use=s["cycle_use"],cycle_cost=s["cycle_cost"],
        calendar_average=s["average"],calendar_daily_cost=s["daily_cost"])

def live_values(clock,instant_ms):
    day_ms=86400000
    days=max(0,(clock["target_ms"]-instant_ms)/day_ms) if clock["target_ms"] is not None else None
    average=clock["calendar_average"]; daily_cost=clock["calendar_daily_cost"]
    if clock["scheduled"]:
        if clock["cycle_start_ms"] is not None:
            # A partial first day is too short to extrapolate a daily rate reliably.
            elapsed=max(1,(instant_ms-clock["cycle_start_ms"])/day_ms)
            average=clock["cycle_use"]/elapsed; daily_cost=clock["cycle_cost"]/elapsed
        else: average=daily_cost=0
    remaining=clock["remaining"]
    return dict(average=average,daily_cost=daily_cost,forecast_days=days,
        stock_days=remaining/average if average else None,
        projected=remaining-average*days if days is not None and average else None,
        stock_delivery_ratio=remaining/days if days else None)

def countdown_string(target_ms,instant_ms):
    if target_ms is None: return "—"
    seconds=max(0,math.ceil((target_ms-instant_ms)/1000))
    days,seconds=divmod(seconds,86400)
    hours,seconds=divmod(seconds,3600)
    minutes,seconds=divmod(seconds,60)
    return f"{days}d {hours:02d}h {minutes:02d}m {seconds:02d}s"

@app.get("/live-status")
def live_status():
    with db() as c: revision=live_revision(c)
    instant=now()
    return jsonify(revision=revision,today=instant.astimezone(TZ).date().isoformat(),now_ms=int(instant.timestamp()*1000))

@app.post("/kiosk/settings")
def kiosk_settings():
    action=request.form.get("action")
    if action not in ("enable","rotate","disable"): abort(400,"Invalid kiosk action")
    with db(True) as c:
        old=kiosk_secret(c)
        if action=="disable":
            c.execute("DELETE FROM settings WHERE key='kiosk_read_key'")
            flash("Read-only kiosk link disabled.")
        elif action=="rotate" or not old:
            c.execute("INSERT INTO settings(key,value) VALUES('kiosk_read_key',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(secrets.token_urlsafe(32),))
            flash("New private read-only kiosk link created. Any previous link is invalid.")
        else: flash("Kiosk link already enabled.")
    return redirect(url_for("home",tab="settings",_anchor="kiosk-setup"))

def kiosk_snapshot(summary_only):
    """Explicit allowlist of wall-display values; never send tags, keys or raw ledger rows."""
    with db() as c:
        data=dataset(c)
        schedule=schedule_start(c)
    s=summarize(data,schedule=schedule)
    clock=live_clock(s,"")
    v=live_values(clock,clock["now_ms"])
    cycle=s["cycle"] if schedule else None
    stocked=sorted((p for p in data[0] if not p["archived"] and p["remaining"]>0),key=lambda p:(p["remaining"],product_key(p["name"]),p["id"]))
    result=dict(now_ms=clock["now_ms"],target_ms=clock["target_ms"],target_date=clock["target_date"],
        reorder_ms=uk_midnight_ms((date.fromisoformat(clock["target_date"])-timedelta(days=10)).isoformat()) if clock["target_date"] else None,
        cycle_day=cycle["day"] if cycle else None,remaining=s["remaining"],stock_count=len(stocked),
        today_use=s["today_use"],cycle_use=s["cycle_use"] if cycle else None,summary_only=summary_only)
    if not summary_only:
        result.update(stock_value=s["value"],daily_cost=v["daily_cost"],cycle_purchases=cycle["purchase_cost"] if cycle else None,
            cycle_usage_value=float(cash(s["cycle_cost"])) if cycle else None,
            average=v["average"],projected=max(0,v["projected"]) if v["projected"] is not None else None,
            jars=[dict(name=p["name"],remaining=p["remaining"]/2,capacity=p["start_units"]/2) for p in stocked],
            more_jars=0)
    return result

@app.get("/kiosk")
@app.get("/kiosk/<token>")
def kiosk_view(token=None):
    summary_only=request.args.get("summary")=="1"
    snapshot=kiosk_snapshot(summary_only)
    response=Response(render_template("kiosk.html",snapshot=snapshot,status_url=url_for("kiosk_data",token=token,summary=1 if summary_only else 0)),mimetype="text/html")
    response.headers["Content-Security-Policy"]="default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
    return response

@app.get("/kiosk/status")
@app.get("/kiosk/<token>/status")
def kiosk_data(token=None):
    return jsonify(kiosk_snapshot(request.args.get("summary")=="1"))

@app.get("/")
def home():
    tab=request.args.get("tab","overview")
    if tab=="catalogue": return redirect(url_for("home",tab="inventory"))
    if tab not in ("overview","inventory","container","cycles","finance","history","settings"): tab="overview"
    with db() as c:
        data=dataset(c)
        history=historical_imports(c)
        purchase_history=historical_purchase_imports(c)
        schedule=schedule_start(c)
        old_allowance=c.execute("SELECT value FROM settings WHERE key='allowance'").fetchone()
        revision=live_revision(c)
        tags=tag_pool(c) if tab in ("inventory","container","settings") else []
        kiosk_key=kiosk_secret(c) if tab=="settings" else None
    products,events,cycles,expenses=data; s=summarize(data,history[0] if history else None,schedule,purchase_history[0] if purchase_history else None)
    clock=live_clock(s,revision)
    s.update(live_values(clock,clock["now_ms"]))
    countdown=countdown_string(clock["target_ms"],clock["now_ms"])
    requested=request.args.get("period","cycle" if schedule else "28")
    period=int(requested) if requested in ("7","28","30","90","365") else "cycle"
    today=date.fromisoformat(s["today"])
    # Default to the exact delivery cycle to date, rather than a rolling 28-day period.
    span=(s["cycle"]["day"] if schedule and s["cycle"] else 0) if period=="cycle" else period
    step=7 if period==365 else 1
    bars=[]
    for offset in range(span-1,-1,-step):
        first=today-timedelta(days=offset); last=min(today,first+timedelta(days=step-1))
        amount=sum(s["daily"].get((first+timedelta(days=i)).isoformat(),[0,0])[0] for i in range((last-first).days+1))
        bars.append(dict(label=first.strftime("%d %b"),amount=amount))
    peak=max([1]+[b["amount"] for b in bars])
    filtered=filter_events(events)
    page=max(1,request.args.get("page",1,type=int)); pages=max(1,math.ceil(len(filtered)/50)); page=min(page,pages)
    # Validate only visible rows, rechecking atomically on submission.
    if tab=="history":
        with db() as c:
            for e in filtered[(page-1)*50:page*50]:
                try:
                    plan=prepare_undo(c,e["id"])
                    e.update(can_undo=True,undo_label=plan["label"],undo_confirm=plan["confirm"])
                except UndoUnavailable as exc:
                    e.update(can_undo=False,undo_reason=str(exc))
    query={k:request.args.get(k,"") for k in ("q","from","to","kind")}
    suggested_start=today.isoformat(); suggested_end=(today+timedelta(days=27)).isoformat(); suggested_delivery=(today+timedelta(days=28)).isoformat()
    template_id=request.args.get("template",type=int)
    source_product=next((p for p in products if p["id"]==template_id),None)
    new_defaults={k:source_product[k] for k in ("name","manufacturer","thc","cbd","batch","rating","price")} if source_product else {}
    if new_defaults: new_defaults.update(batch="",purchased=s["today"],notes="")
    tiles=container_tiles(products)
    empty_tiles=[p for p in tiles if p["remaining"]==0]
    selected_container=None
    if tab=="container":
        ident=request.args.get("ident",type=int)
        selected_container=next((p for p in tiles if p["id"]==ident),None)
        if not selected_container: abort(404,"Current container not found")
        if not selected_container["remaining"]:
            return redirect(url_for("home",tab="inventory",_anchor=f"container-{ident}"))
    return render_template("dashboard.html",tab=tab,s=s,products=products,container_tiles=empty_tiles,selected_container=selected_container,product_links=product_jump_links(empty_tiles),tags=tags,new_defaults=new_defaults,events=filtered[(page-1)*50:page*50],
        cycles=cycles,expenses=expenses,bars=bars,peak=peak,period=period,csrf=CSRF,query=query,page=page,pages=pages,count=len(filtered),
        suggested_start=suggested_start,suggested_end=suggested_end,suggested_delivery=suggested_delivery,kiosk_key=kiosk_key,
        scan_url=request.host_url+"scan",files=["transactions.csv","inventory.csv","purchases.csv","prescriptions.csv","expenses.csv","current_cycle_purchases.csv","current_cycle_spending.csv","monthly_reports.csv","annual_reports.csv","daily_reports.csv","workbook_reference.csv","lifetime_usage.csv","lifetime_purchases.csv","order_counts.csv","prescription_schedule.csv"],backup_ui=backup_info() if tab=="settings" else None,
        legacy_allowance=old_allowance["value"] if old_allowance else None,clock=clock,countdown=countdown)

if __name__=="__main__":
    import sys
    if len(sys.argv)>1 and sys.argv[1]=="set-schedule":
        if len(sys.argv)!=3: sys.exit("Usage: python app.py set-schedule YYYY-MM-DD")
        try: anchor=save_schedule_start(sys.argv[2])
        except ValueError as e: sys.exit(str(e))
        maintain()
        print(f"Prescription schedule saved from {anchor}. Delivery the following day starts the 28-day reporting cycle.")
    elif len(sys.argv)>1 and sys.argv[1]=="set-purchase-baseline":
        if len(sys.argv)!=4: sys.exit("Usage: python app.py set-purchase-baseline AMOUNT after|all")
        try: changed=save_purchase_baseline(lifetime_purchase_pence(sys.argv[2]),"Locally entered Meds to Date total",sys.argv[3])
        except ValueError as e: sys.exit(str(e))
        maintain()
        print("Lifetime medication purchase total saved." if changed else "Purchase baseline already saved; original cutoff preserved.")
    elif len(sys.argv)>1 and sys.argv[1]=="maintenance":
        while True:
            try: maintain()
            except Exception: log.exception("Maintenance failed; retrying shortly")
            time.sleep(60)
    else: app.run(host="127.0.0.1",port=8080)
