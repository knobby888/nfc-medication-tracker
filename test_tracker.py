"""Run with: python -m unittest -v test_tracker.py (synthetic data only)."""
import base64, csv, importlib.util, io, os, sqlite3, tempfile, unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import timedelta

class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        # Seed original v1 schema plus a populated container and legacy scan.
        with sqlite3.connect(self.root/"tracker.db") as c:
            c.executescript("""CREATE TABLE products(id INTEGER PRIMARY KEY,tag TEXT UNIQUE,name TEXT,remaining INTEGER,price REAL);
            CREATE TABLE events(id INTEGER PRIMARY KEY,product INTEGER,delta INTEGER,time TEXT DEFAULT CURRENT_TIMESTAMP,undone INTEGER DEFAULT 0);
            INSERT INTO products VALUES(1,'jar01','Legacy flower',19,80);
            INSERT INTO events(product,delta,time) VALUES(1,-1,datetime('now','-2 days'));""")
        os.environ.update(TRACKER_DATA=str(self.root),SCAN_KEY="scan-test",ADMIN_PASSWORD="admin-test")
        spec=importlib.util.spec_from_file_location("app",Path(__file__).with_name("app.py"))
        self.module=importlib.util.module_from_spec(spec)
        self.module.__name__="app"
        spec.loader.exec_module(self.module)
        self.client=self.module.app.test_client()
        self.headers={"Authorization":"Basic "+base64.b64encode(b"admin:admin-test").decode()}
        self.scanheaders={"X-Scan-Key":"scan-test"}

    def tearDown(self): self.temp.cleanup()

    def post(self,path,**data):
        return self.client.post(path,data={"csrf":self.module.CSRF,**data},headers=self.headers)
    def scan(self,tag="jar01"):
        return self.client.post("/scan",json={"tag":tag},headers=self.scanheaders)
    def read(self,sql,args=()):
        with self.module.db() as c: return [dict(r) for r in c.execute(sql,args)]

    def test_migration_and_legacy(self):
        self.assertTrue((self.root/"pre-analytics.db").exists())
        with sqlite3.connect(self.root/"pre-analytics.db") as c:
            self.assertEqual(c.execute("SELECT remaining FROM products").fetchone()[0],19)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM events").fetchone()[0],1)
        self.assertEqual(self.read("SELECT * FROM products")[0]["remaining"],19)
        self.assertEqual(self.read("SELECT * FROM events WHERE id=1")[0]["kind"],"legacy")
        self.assertEqual(self.read("SELECT * FROM events WHERE kind='opening'")[0]["after_units"],19)
        self.module.migrate()
        self.assertEqual(len(self.read("SELECT * FROM events WHERE kind='opening'")),1)

    def test_api_scan_duplicate_undo(self):
        self.assertEqual(self.client.get("/").status_code,401)
        self.assertEqual(self.client.post("/scan",json={"tag":"jar01"}).status_code,403)
        self.assertEqual(self.client.post("/scan",json=[],headers=self.scanheaders).status_code,400)
        r=self.scan(); self.assertEqual(r.status_code,200); self.assertEqual(r.json,{"message":"Legacy flower: 0.5g recorded. 9g remaining","remaining":9})
        self.assertEqual(self.scan().status_code,409)
        self.assertEqual(self.scan("missing").status_code,404)
        event=self.read("SELECT * FROM events WHERE kind='scan'")[0]
        self.assertEqual((event["before_units"],event["after_units"],event["cost"]),(19,18,4))
        self.assertEqual(self.post("/undo/"+str(event["id"])).status_code,302)
        self.assertEqual(self.post("/undo/"+str(event["id"])).status_code,409)
        self.assertEqual(self.read("SELECT remaining FROM products")[0]["remaining"],19)
        self.assertEqual(self.read("SELECT * FROM events WHERE kind='undo'")[0]["reverses"],event["id"])
        self.assertTrue((self.root/"csv"/"transactions.csv").exists())

    def test_tag_reuse_and_correction(self):
        self.assertEqual(self.post("/correct/1",grams="1.1").status_code,400)
        self.assertEqual(self.post("/archive/1").status_code,409)
        self.assertEqual(self.post("/correct/1",grams="0",reason="Measured empty").status_code,302)
        self.assertEqual(self.scan().status_code,409)
        self.assertEqual(self.post("/archive/1").status_code,302)
        self.assertEqual(self.post("/add",name="New flower",tag="jar01",price="90",manufacturer="Test",thc="29",rating="5").status_code,302)
        self.assertEqual(self.scan().json["remaining"],9.5)
        self.assertEqual(len(self.read("SELECT * FROM products WHERE original_tag='jar01'")),2)
        self.assertEqual(self.read("SELECT * FROM events WHERE kind='scan'")[0]["cost"],4.5)
        self.assertEqual(self.post("/add",name="Duplicate",tag="jar01",price="1").status_code,409)
        self.assertEqual(self.read("SELECT * FROM events WHERE kind='correction'")[0]["delta"],-19)

    def test_all_views_exports_and_cycles(self):
        today=self.module.local_today()
        self.assertEqual(self.post("/cycle",start=today.isoformat(),end=(today+timedelta(days=27)).isoformat(),delivery=(today+timedelta(days=28)).isoformat(),allowance="40").status_code,302)
        self.assertEqual(self.post("/add",name="=formula",tag="jar02",price="60",purchased=today.isoformat(),cycle_id="1").status_code,302)
        self.assertEqual(self.scan("jar02").status_code,200)
        self.assertEqual(self.post("/expense",date=today.isoformat(),category="Consultation",description="Consultation",amount="49.99").status_code,302)
        for tab in ("overview","inventory","cycles","finance","catalogue","history","settings"):
            self.assertEqual(self.client.get("/?tab="+tab,headers=self.headers).status_code,200,tab)
        with self.module.db() as c: data=self.module.dataset(c)
        s=self.module.summarize(data)
        self.assertEqual(s["remaining"],19)
        self.assertEqual(s["flower"],140)
        self.assertEqual(s["extra"],49.99)
        self.assertEqual(s["cycle_use"],.5)
        self.assertEqual(s["month_purchase"],60)
        for filename in self.module.exports(data):
            r=self.client.get("/csv/"+filename,headers=self.headers); self.assertEqual(r.status_code,200,filename)
            self.assertTrue(r.data.startswith(b"\xef\xbb\xbf"))
            self.assertTrue((self.root/"csv"/filename).exists())
        r=self.client.get("/csv/transactions.csv?q=formula&kind=scan",headers=self.headers)
        rows=list(csv.DictReader(io.StringIO(r.data.decode("utf-8-sig"))))
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["Product at event"],"'=formula")
        self.assertEqual(rows[0]["Remaining grams"],"9.5")
        self.assertEqual(self.client.get("/backup",headers=self.headers).status_code,200)

    def test_concurrent_scans(self):
        def worker(_):
            with self.module.app.test_client() as client:
                return client.post("/scan",json={"tag":"jar01"},headers=self.scanheaders).status_code
        with ThreadPoolExecutor(max_workers=5) as pool: statuses=list(pool.map(worker,range(5)))
        self.assertEqual(statuses.count(200),1)
        self.assertEqual(statuses.count(409),4)
        self.assertEqual(self.read("SELECT remaining FROM products")[0]["remaining"],18)

    def test_v2_existing_schema(self):
        # Simulate fields present in the existing earlier V2 app.
        with tempfile.TemporaryDirectory() as d:
            db=Path(d)/"tracker.db"
            with sqlite3.connect(db) as c:
                c.executescript("""CREATE TABLE products(id INTEGER PRIMARY KEY,tag TEXT UNIQUE,name TEXT,remaining INTEGER,price REAL,archived INTEGER DEFAULT 0);
                CREATE TABLE events(id INTEGER PRIMARY KEY,product INTEGER,delta INTEGER,time TEXT DEFAULT CURRENT_TIMESTAMP,undone INTEGER DEFAULT 0,kind TEXT DEFAULT 'legacy',cost REAL);
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                INSERT INTO products VALUES(1,'archived:1:jar01','Old',0,80,1);
                INSERT INTO products VALUES(2,'jar01','New',19,90,0);
                INSERT INTO events(product,delta,kind,cost,time) VALUES(2,-1,'scan',4.5,datetime('now','-1 day'));
                INSERT INTO settings VALUES('allowance','40');""")
            prior_root,prior_db=self.module.ROOT,self.module.DB
            try:
                self.module.ROOT=Path(d);self.module.DB=db;self.module.migrate()
                rows=self.read("SELECT * FROM products ORDER BY id")
                self.assertEqual([r["original_tag"] for r in rows],["jar01","jar01"])
                self.assertEqual(self.read("SELECT cost FROM events WHERE id=1")[0]["cost"],4.5)
                self.assertEqual(self.read("SELECT value FROM settings")[0]["value"],"40")
                self.assertEqual(self.scan().json["remaining"],9)
            finally: self.module.ROOT=prior_root;self.module.DB=prior_db


    def test_workbook_import_and_assign(self):
        from openpyxl import Workbook
        import re
        workbook=Workbook()
        sheet=workbook.active
        sheet.title="info"
        sheet.append(["Item ","order QTY","Price ","QTY","origional cost","Tried","2nd cost","Good"])
        sheet.append(["Example flower T28",10,75,6.25,75,2,65,"✓"])
        sheet.append(["Old flower",10,80,0,80,3,140,"x"])
        sheet.append(["Legacy flower",10,100,2,100,1,None,None])
        sheet.append(["Example Oil 10ml",1,30,1,30,1,None,None])
        buf=io.BytesIO();workbook.save(buf);payload=buf.getvalue()
        parsed,excluded=self.module.parse_workbook(payload)
        self.assertEqual(len(parsed),3)
        self.assertEqual(parsed[0]["remaining"],13)
        self.assertEqual(parsed[0]["thc"],"28")
        self.assertEqual(excluded,["Example Oil 10ml"])
        result=self.client.post("/import/workbook",data={"csrf":self.module.CSRF,"workbook":(io.BytesIO(payload),"test.xlsx")},headers=self.headers)
        self.assertEqual(result.status_code,200)
        token=re.search(r'name="token" value="([^"]+)"',result.text).group(1)
        result=self.client.post("/import/confirm",data={"csrf":self.module.CSRF,"token":token,"selected":["0","1","2"]},headers=self.headers)
        self.assertEqual(result.status_code,302)
        products=self.read("SELECT * FROM products ORDER BY id")
        self.assertEqual(len(products),3)
        self.assertEqual(products[0]["remaining"],19)
        self.assertEqual(products[0]["tag"],"jar01")
        self.assertEqual(products[0]["price"],80)
        self.assertEqual(products[1]["remaining"],13)
        self.assertIsNone(products[1]["tag"])
        self.assertEqual(products[2]["remaining"],0)
        self.assertEqual(self.post("/assign/"+str(products[1]["id"]),tag="jar01").status_code,409)
        self.assertEqual(self.post("/assign/"+str(products[1]["id"]),tag="jar02").status_code,302)
        self.assertEqual(self.scan("jar02").json["remaining"],6)
        self.assertEqual(self.post("/assign/"+str(products[1]["id"]),tag="jar03").status_code,409)
        self.client.post("/import/confirm",data={"csrf":self.module.CSRF,"token":token,"selected":["0","1","2"]},headers=self.headers)
        self.assertEqual(len(self.read("SELECT * FROM products")),3)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE tag='jar02'")[0]["remaining"],12)
        with self.module.db() as c: data=self.module.dataset(c)
        summary=self.module.summarize(data)
        self.assertEqual(summary["flower"],80)
        self.assertEqual(summary["purchase_count"],1)
        self.assertEqual(summary["remaining"],15.5)
        self.assertTrue((self.root/"csv"/"workbook_reference.csv").exists())
        self.assertEqual(self.client.get("/?tab=inventory",headers=self.headers).status_code,200)
        self.module.migrate()
        self.assertEqual(len(self.read("SELECT * FROM events WHERE kind='opening'")),3)

    def test_optional_tag_registration(self):
        self.assertEqual(self.post("/add",name="Untaged A",price="80").status_code,302)
        self.assertEqual(self.post("/add",name="Untaged B",price="80").status_code,302)
        self.assertEqual(len(self.read("SELECT * FROM products WHERE tag IS NULL")),2)
        self.module.migrate()
        self.assertEqual(len(self.read("SELECT * FROM events WHERE kind='opening'")),1)


    def test_overview_only_shows_stocked_containers(self):
        self.assertEqual(self.post("/add",name="Unassigned stocked",price="50").status_code,302)
        self.assertEqual(self.post("/add",name="Empty flower",tag="jar02",price="60").status_code,302)
        self.assertEqual(self.post("/add",name="Archived flower",tag="jar03",price="70").status_code,302)
        empty_id=self.read("SELECT id FROM products WHERE name='Empty flower'")[0]["id"]
        archived_id=self.read("SELECT id FROM products WHERE name='Archived flower'")[0]["id"]
        self.assertEqual(self.post(f"/correct/{empty_id}",grams="0").status_code,302)
        self.assertEqual(self.post(f"/correct/{archived_id}",grams="0").status_code,302)
        self.assertEqual(self.post(f"/archive/{archived_id}").status_code,302)
        self.assertEqual(self.post("/correct/1",grams="0.5").status_code,302)
        r=self.client.get("/?tab=overview",headers=self.headers)
        self.assertEqual(r.status_code,200)
        html=r.text
        self.assertIn("2 containers with stock",html)
        self.assertIn("Unassigned stocked",html)
        self.assertIn("Awaiting NFC tag",html)
        self.assertIn('data-stock-id="1"',html)
        self.assertNotIn(f'data-stock-id="{empty_id}"',html)
        self.assertNotIn(f'data-stock-id="{archived_id}"',html)
        self.assertNotIn("Empty flower",html)
        self.assertNotIn("Archived flower",html)
        self.assertEqual(self.scan().json["remaining"],0)
        html=self.client.get("/?tab=overview",headers=self.headers).text
        self.assertNotIn('data-stock-id="1"',html)
        self.assertIn("1 container with stock",html)


    def test_overview_manual_deduction(self):
        self.assertEqual(self.post("/correct/1",grams="0.5").status_code,302)
        html=self.client.get("/?tab=overview",headers=self.headers).text
        self.assertIn('name="return_to" value="overview"',html)
        self.assertIn('Record 0.5g deduction from Legacy flower',html)
        r=self.post("/use/1",return_to="overview")
        self.assertEqual(r.status_code,302)
        self.assertEqual(r.location,"/?tab=overview#stocked-containers")
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],0)
        self.assertEqual(self.read("SELECT kind FROM events WHERE delta=-1 ORDER BY id DESC LIMIT 1")[0]["kind"],"manual")
        self.assertNotIn('data-stock-id="1"',self.client.get(r.location,headers=self.headers).text)
        self.assertEqual(self.post("/use/1",return_to="overview").location,"/?tab=overview#stocked-containers")
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],0)
        self.assertEqual(self.post("/use/1",return_to="https://example.com").location,"/?tab=inventory")

if __name__=="__main__": unittest.main()
