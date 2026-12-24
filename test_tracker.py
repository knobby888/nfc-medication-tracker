"""Run with: python -m unittest -v test_tracker.py (synthetic data only)."""
import csv, importlib.util, io, os, sqlite3, tempfile, unittest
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
        os.environ.pop("ADMIN_PASSWORD",None)
        os.environ.update(TRACKER_DATA=str(self.root),SCAN_KEY="scan-test")
        spec=importlib.util.spec_from_file_location("app",Path(__file__).with_name("app.py"))
        self.module=importlib.util.module_from_spec(spec)
        self.module.__name__="app"
        spec.loader.exec_module(self.module)
        self.client=self.module.app.test_client()
        self.headers={}
        self.scanheaders={"X-Scan-Key":"scan-test"}

    def tearDown(self): self.temp.cleanup()

    def post(self,path,**data):
        return self.client.post(path,data={"csrf":self.module.CSRF,**data},headers=self.headers)
    def scan(self,tag="jar01"):
        return self.client.post("/scan",json={"tag":tag},headers=self.scanheaders)
    def read(self,sql,args=()):
        with self.module.db() as c: return [dict(r) for r in c.execute(sql,args)]

    def test_history_undo_correction_and_redo_preserve_usage_and_totals(self):
        self.assertEqual(self.scan().status_code,200)
        scan=self.read("SELECT id FROM events WHERE kind='scan'")[0]["id"]
        self.assertEqual(self.post("/correct/1",grams="4").status_code,302)
        correction=self.read("SELECT id FROM events WHERE kind='correction'")[0]["id"]
        self.assertEqual(self.post(f"/undo/{scan}").status_code,409)
        page=self.client.get("/?tab=history").text
        self.assertIn(f'action="/undo/{correction}"',page)
        self.assertIn("Undo that correction first",page)
        self.assertEqual(self.post(f"/undo/{correction}").status_code,302)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],18)
        self.assertEqual(self.read("SELECT undone FROM events WHERE id=?",(correction,))[0]["undone"],1)
        reversal=self.read("SELECT id FROM events WHERE reverses=?",(correction,))[0]["id"]
        self.assertIn(">Redo</button>",self.client.get("/?tab=history").text)
        self.assertEqual(self.post(f"/undo/{reversal}").status_code,302)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],8)
        self.assertEqual(self.read("SELECT undone FROM events WHERE id=?",(correction,))[0]["undone"],0)
        self.assertEqual(self.post(f"/undo/{reversal}").status_code,409)
        # Undoing the redo restores the earlier balance, then the original scan can be undone.
        redo=self.read("SELECT id FROM events WHERE reverses=?",(reversal,))[0]["id"]
        self.assertEqual(self.post(f"/undo/{redo}").status_code,302)
        self.assertEqual(self.post(f"/undo/{scan}").status_code,302)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19)
        self.assertEqual(self.read("SELECT undone FROM events WHERE id=?",(scan,))[0]["undone"],1)

    def test_history_undo_linked_restock_and_redo(self):
        self.assertEqual(self.post("/correct/1",grams="0").status_code,302)
        self.assertEqual(self.post("/add",name="Other",tag="jar02",price="60").status_code,302)
        other=self.read("SELECT id FROM products WHERE tag='jar02'")[0]["id"]
        self.assertEqual(self.post(f"/correct/{other}",grams="0").status_code,302)
        before=self.read("SELECT * FROM products ORDER BY id")
        self.assertEqual(self.post("/restock/1",tag="jar02",price="95").status_code,302)
        purchase=self.read("SELECT * FROM products WHERE restocked_from=1")[0]
        event=self.read("SELECT * FROM events WHERE product=? AND kind='registered'",(purchase["id"],))[0]
        related=self.read("SELECT * FROM events WHERE action_id=?",(event["action_id"],))
        self.assertEqual(len(related),3)
        history=self.client.get("/?tab=history").text
        self.assertIn("Reverse all 3 linked transactions",history)
        self.assertEqual(self.post(f"/undo/{event['id']}").status_code,302)
        self.assertEqual(self.read("SELECT * FROM products WHERE cancelled=0 ORDER BY id"),before)
        self.assertEqual(self.read("SELECT cancelled,remaining,tag FROM products WHERE id=?",(purchase["id"],))[0],{"cancelled":1,"remaining":0,"tag":None})
        self.assertEqual(self.post(f"/undo/{related[0]['id']}").status_code,409)
        reverse=self.read("SELECT id FROM events WHERE reverses=? AND product=?",(event["id"],purchase["id"]))[0]["id"]
        self.assertEqual(self.post(f"/undo/{reverse}").status_code,302)
        self.assertEqual(self.read("SELECT * FROM products WHERE id=?",(purchase["id"],))[0],purchase)
        self.assertEqual(self.read("SELECT tag FROM products WHERE id=?",(other,))[0]["tag"],None)

    def test_history_undo_metadata_tag_release_and_cancel_conflicts(self):
        before=self.read("SELECT * FROM products WHERE id=1")[0]
        self.assertEqual(self.post("/edit/1",name="Changed",price="44",notes="Test details",rating="3",purchased=self.module.local_today().isoformat()).status_code,302)
        edit=self.read("SELECT id FROM events WHERE kind='metadata'")[0]["id"]
        self.assertEqual(self.post(f"/undo/{edit}").status_code,302)
        self.assertEqual(self.read("SELECT * FROM products WHERE id=1")[0],before)
        self.assertEqual(self.post("/tags/reset",confirm="yes").status_code,302)
        release=self.read("SELECT id FROM events WHERE kind='tag_released'")[0]["id"]
        self.assertEqual(self.post("/add",name="Test other",tag="jar01",price="50").status_code,302)
        other=self.read("SELECT id FROM products WHERE tag='jar01'")[0]["id"]
        self.assertEqual(self.post(f"/undo/{release}").status_code,409)
        self.assertEqual(self.post(f"/cancel-container/{other}",confirm="yes").status_code,302)
        cancelled=self.read("SELECT id FROM events WHERE product=? AND kind='container_cancelled'",(other,))[0]["id"]
        self.assertEqual(self.post(f"/undo/{release}").status_code,302)
        self.assertEqual(self.read("SELECT * FROM products WHERE id=1")[0],before)
        self.assertEqual(self.post(f"/undo/{cancelled}").status_code,409) # tag now owned by jar 1
        self.assertEqual(self.read("SELECT cancelled FROM products WHERE id=?",(other,))[0]["cancelled"],1)

    def test_older_records_show_safe_undo_or_explicit_reason(self):
        self.assertEqual(self.post("/correct/1",grams="4").status_code,302)
        correction=self.read("SELECT id FROM events WHERE kind='correction'")[0]["id"]
        with self.module.db(True) as c:
            c.execute("UPDATE events SET action_id=NULL WHERE id=?",(correction,))
        self.assertEqual(self.post(f"/undo/{correction}").status_code,302)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19)
        self.assertEqual(self.post("/edit/1",name="Older edit",price="80").status_code,302)
        edit=self.read("SELECT id FROM events WHERE kind='metadata'")[0]["id"]
        with self.module.db(True) as c: c.execute("UPDATE events SET action_id=NULL WHERE id=?",(edit,))
        self.assertEqual(self.post(f"/undo/{edit}").status_code,302)
        self.assertEqual(self.read("SELECT name FROM products WHERE id=1")[0]["name"],"Legacy flower")
        self.assertEqual(self.post("/edit/1",name="Legacy flower",price="80",notes="Older note").status_code,302)
        edit=self.read("SELECT id FROM events WHERE kind='metadata' ORDER BY id DESC")[0]["id"]
        with self.module.db(True) as c: c.execute("UPDATE events SET action_id=NULL WHERE id=?",(edit,))
        self.assertEqual(self.post(f"/undo/{edit}").status_code,409)
        self.assertIn("This older edit did not save its previous details",self.client.get("/?tab=history").text)

    def test_concurrent_history_undo_only_once(self):
        self.assertEqual(self.post("/correct/1",grams="4").status_code,302)
        event=self.read("SELECT id FROM events WHERE kind='correction'")[0]["id"]
        def worker(_):
            with self.module.app.test_client() as client:
                return client.post(f"/undo/{event}",data={"csrf":self.module.CSRF}).status_code
        with ThreadPoolExecutor(max_workers=4) as pool: results=list(pool.map(worker,range(4)))
        self.assertEqual(results.count(302),1)
        self.assertEqual(results.count(409),3)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19)
        self.assertEqual(len(self.read("SELECT id FROM events WHERE reverses=?",(event,))),1)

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

    def test_dashboard_access_without_password_or_authentication(self):
        self.assertNotIn("ADMIN_PASSWORD",os.environ)
        for path in ("/","/?tab=inventory","/?tab=settings","/live-status","/backup","/csv/inventory.csv","/kiosk"):
            response=self.client.get(path)
            self.assertEqual(response.status_code,200,path)
            self.assertNotIn("WWW-Authenticate",response.headers,path)
        # A stale cached Basic login does not prevent access.
        self.assertEqual(self.client.get("/",headers={"Authorization":"Basic Zm9vOmJhcg=="}).status_code,200)
        # Neither an unauthenticated form without its token nor a keyless scan
        # can mutate stock. Legitimate browser form submissions still work.
        self.assertEqual(self.client.post("/use/1").status_code,403)
        self.assertEqual(self.client.post("/use/1",data={"csrf":"scan-test"}).status_code,403)
        self.assertEqual(self.client.post("/scan",json={"tag":"jar01"}).status_code,403)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19)
        self.assertEqual(self.post("/use/1",return_to="overview").status_code,302)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],18)

    def test_currency_half_up_dashboard_receipt_kiosk_and_csv(self):
        from datetime import date
        self.assertEqual(self.module.cash(149.125),"149.13")
        self.assertEqual(self.module.cash(-149.125),"-149.13")
        self.assertEqual(self.module.gbp(149.125),"£149.13")
        self.assertEqual(self.module.money_sum([.1,.2,.025]),.325)
        self.module.save_schedule_start((self.module.local_today()-timedelta(days=1)).isoformat())
        with self.module.db(True) as c:
            c.execute("UPDATE products SET price=142.5 WHERE id=1")
        path=self.client.post("/scan?display=1",json={"tag":"jar01"},headers=self.scanheaders).text
        self.assertEqual(self.client.post(path,data={"decision":"confirm"}).status_code,303)
        self.assertIn("£7.13",self.client.get(path).text)
        self.assertIn("£7.13",self.client.get("/").text)
        self.assertIn("£7.13",self.client.get("/kiosk").text)
        self.assertEqual(self.client.get("/kiosk/status").json["cycle_usage_value"],7.13)
        rows=list(csv.DictReader(io.StringIO(self.client.get("/csv/transactions.csv?kind=scan").data.decode("utf-8-sig"))))
        self.assertEqual(rows[0]["Recorded usage cost GBP (signed)"],"7.13")
        self.assertEqual(self.read("SELECT cost FROM events WHERE kind='scan'")[0]["cost"],7.125)

    def test_backup_calendar_missed_schedule_retention_and_manual(self):
        from datetime import datetime,timezone
        UTC=timezone.utc
        config={**self.module.BACKUP_DEFAULTS,"frequency":"monthly","monthday":31,"at":"09:00"}
        due,next_slot=self.module.backup_slots(config,datetime(2030,2,28,8,0,tzinfo=UTC))
        self.assertEqual(due,datetime(2030,1,31,9,0,tzinfo=UTC))
        self.assertEqual(next_slot,datetime(2030,2,28,9,0,tzinfo=UTC))
        config.update(frequency="weekly",weekday=0,at="09:00")
        due,next_slot=self.module.backup_slots(config,datetime(2030,7,1,8,30,tzinfo=UTC))
        self.assertEqual(due,datetime(2030,7,1,8,0,tzinfo=UTC))
        self.assertEqual(next_slot,datetime(2030,7,8,8,0,tzinfo=UTC))
        instant=[datetime(2030,1,1,12,tzinfo=UTC)]
        self.module.now=lambda:instant[0]
        self.assertEqual(self.post("/backup/settings",frequency="daily",at="07:00",weekday="0",monthday="31",retention="1").status_code,302)
        self.assertEqual(self.post("/backup/settings",frequency="broken",at="07:00",retention="1").status_code,400)
        self.assertEqual(self.post("/backup/now").status_code,302)
        self.assertEqual(len(list((self.root/"backups").glob("manual-*.db"))),1)
        instant[0]=datetime(2030,1,5,12,tzinfo=UTC)
        self.module.maintain()
        self.module.maintain()
        folder=self.root/"backups"
        self.assertEqual(len(list(folder.glob("scheduled-*.db"))),1)
        self.assertTrue((folder/"scheduled-20300105T070000.db").exists())
        instant[0]=datetime(2030,1,6,12,tzinfo=UTC)
        self.module.maintain()
        self.assertFalse((folder/"scheduled-20300105T070000.db").exists())
        self.assertTrue((folder/"scheduled-20300106T070000.db").exists())
        self.assertEqual(len(list(folder.glob("manual-*.db"))),1)
        self.assertIn("Next scheduled backup",self.client.get("/?tab=settings").text)
        self.assertIn("07 Jan 2030 07:00",self.client.get("/?tab=settings").text)

    def test_usb_backups_both_catch_up_and_restore(self):
        from datetime import datetime,timezone
        from contextlib import contextmanager
        from unittest.mock import patch
        import re
        m=self.module
        usb=self.root/"simulated-usb"; usb.mkdir()
        connected=[True]
        @contextmanager
        def opened(ident):
            if ident!="USB-123" or not connected[0]: raise OSError("USB not mounted")
            fd=os.open(usb,os.O_RDONLY|os.O_DIRECTORY)
            try: yield fd,dict(id=ident,mount_id=m.mount_id(fd),device=os.fstat(fd).st_dev,readonly=False)
            finally: os.close(fd)
        instant=[datetime(2030,1,1,12,tzinfo=timezone.utc)]
        m.now=lambda:instant[0]
        with patch.object(m,"open_usb_mount",side_effect=opened), patch.object(m,"usb_mounts",side_effect=lambda:{"USB-123":{}} if connected[0] else {}):
            form=dict(frequency="daily",at="07:00",retention="1",destination="both",usb_drive="USB-123")
            self.assertEqual(self.post("/backup/settings",**form).status_code,302)
            folder=usb/"FlowerLedger"
            self.assertTrue((folder/"scheduled-20300101T070000.db").exists())
            self.assertEqual(self.post("/backup/now").status_code,302)
            manual=next(folder.glob("manual-*.db"))
            local=self.root/"backups"
            self.assertEqual(len(list(local.glob("manual-*.db"))),1)
            page=self.client.get("/?tab=settings").text
            self.assertIn("USB-123",page)
            self.assertIn("Internal storage + USB drive",page)
            self.assertIn("Connected",page)
            self.assertEqual(self.client.get("/backup/file/"+manual.name+"?location=usb:USB-123").data,manual.read_bytes())
            connected[0]=False
            instant[0]=datetime(2030,1,4,12,tzinfo=timezone.utc)
            m.maintain()
            self.assertTrue((local/"scheduled-20300104T070000.db").exists())
            self.assertEqual(m.backup_config()["usb_last_slot"],"20300101T070000")
            self.assertIn("Disconnected",self.client.get("/?tab=settings").text)
            self.assertEqual(self.client.get("/backup/file/"+manual.name+"?location=usb:USB-123").status_code,404)
            self.assertEqual(self.post("/backup/now").status_code,302)
            self.assertEqual(len(list(folder.glob("manual-*.db"))),1)
            # Changing retention while disconnected must not lose the due slot.
            self.assertEqual(self.post("/backup/settings",**form).status_code,302)
            connected[0]=True
            m.maintain(); m.maintain()
            self.assertEqual([p.name for p in folder.glob("scheduled-*.db")],["scheduled-20300104T070000.db"])
            self.assertEqual(m.backup_config()["usb_last_slot"],"20300104T070000")
            self.assertEqual(m.backup_config()["usb_error"],"")
            self.assertEqual(self.post("/correct/1",grams="5").status_code,302)
            preview=self.post("/restore/preview",saved=manual.name,location="usb:USB-123")
            self.assertEqual(preview.status_code,200)
            token=re.search(r'name="token" value="([^"]+)"',preview.text).group(1)
            # The staged snapshot remains valid when the USB is removed.
            connected[0]=False
            self.assertEqual(self.post("/restore/confirm",token=token,confirm="restore").status_code,302)
            self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19)
            self.assertEqual(len(list(local.glob("pre-restore-*.db"))),1)

    def test_usb_only_no_fallback_and_validation(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        m=self.module
        usb=self.root/"unmounted"; usb.mkdir()
        local=m.backup_folder()
        manual_before=list(local.glob("manual-*.db"))
        scheduled_before=list(local.glob("scheduled-*.db"))
        form=dict(frequency="daily",at="12:00",retention="30",destination="usb",usb_drive="USB-123")
        self.assertEqual(self.post("/backup/settings",**form).status_code,400)
        self.assertEqual(self.post("/backup/settings",**{**form,"usb_drive":"../bad"}).status_code,400)
        # Simulate mountinfo discovery followed by an unmount before open.
        fake=dict(path=usb,device=usb.stat().st_dev,mount_id=-1,readonly=False)
        with patch.object(m,"usb_mounts",return_value={"USB-123":fake}):
            self.assertEqual(self.post("/backup/settings",**form).status_code,302)
            self.assertEqual(self.post("/backup/now").status_code,302)
            self.assertEqual(list(usb.iterdir()),[])
            self.assertEqual(list(local.glob("manual-*.db")),manual_before)
            self.assertEqual(list(local.glob("scheduled-*.db")),scheduled_before)
            self.assertIsNone(m.backup_config()["usb_last_slot"])
            self.assertIn("USB backup failed",self.client.get("/?tab=settings").text)
        # Even a mounted volume's symlinked backup directory is refused.
        outside=self.root/"outside"; outside.mkdir()
        (usb/"FlowerLedger").symlink_to(outside,target_is_directory=True)
        @contextmanager
        def opened(ident):
            fd=os.open(usb,os.O_RDONLY|os.O_DIRECTORY)
            try: yield fd,dict(device=os.fstat(fd).st_dev,mount_id=m.mount_id(fd),readonly=False)
            finally: os.close(fd)
        with patch.object(m,"open_usb_mount",side_effect=opened):
            with self.assertRaises(OSError): m.make_usb_backup("USB-123","manual")
        self.assertEqual(list(outside.iterdir()),[])

    def test_usb_only_manual_and_scheduled_writes(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        m=self.module; usb=self.root/"fake-usb"; usb.mkdir()
        @contextmanager
        def opened(ident):
            fd=os.open(usb,os.O_RDONLY|os.O_DIRECTORY)
            try: yield fd,dict(device=os.fstat(fd).st_dev,mount_id=m.mount_id(fd),readonly=False)
            finally: os.close(fd)
        local=m.backup_folder(); before=list(local.glob("*.db"))
        with patch.object(m,"usb_mounts",return_value={"DRIVE":{}}),patch.object(m,"open_usb_mount",side_effect=opened):
            self.assertEqual(self.post("/backup/settings",frequency="daily",at="00:00",destination="usb",usb_drive="DRIVE").status_code,302)
            self.assertEqual(self.post("/backup/now").status_code,302)
            files=list((usb/"FlowerLedger").glob("*.db"))
            self.assertEqual(len(files),2)
            for path in files:
                with sqlite3.connect(path) as c:
                    self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0],"ok")
            self.assertEqual(list(local.glob("*.db")),before)

    def test_database_restore_preview_confirm_safety_and_duplicate(self):
        import re
        # Export a valid snapshot including an outstanding phone confirmation.
        phone=self.client.post("/scan?display=1",json={"tag":"jar01"},headers=self.scanheaders).text
        snapshot=self.client.get("/backup").data
        self.assertEqual(self.client.post(phone,data={"decision":"confirm_1g"}).status_code,303)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],17)
        def preview(content):
            return self.client.post("/restore/preview",data={"csrf":self.module.CSRF,"database":(io.BytesIO(content),"test.db")})
        self.assertEqual(preview(b"not sqlite").status_code,400)
        with sqlite3.connect(self.root/"wrong.db") as c: c.execute("CREATE TABLE unrelated(a)")
        self.assertEqual(preview((self.root/"wrong.db").read_bytes()).status_code,400)
        page=preview(snapshot)
        self.assertEqual(page.status_code,200)
        self.assertIn("9.5g",page.text)
        token=re.search(r'name="token" value="([^"]+)"',page.text).group(1)
        self.assertEqual(self.post("/restore/confirm",token=token).status_code,400)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],17)
        self.assertEqual(self.post("/restore/confirm",token=token,confirm="restore").status_code,302)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19)
        self.assertEqual(self.read("SELECT * FROM pending_scans"),[])
        self.assertEqual(self.post("/restore/confirm",token=token,confirm="restore").status_code,409)
        safety,=list((self.root/"backups").glob("pre-restore-*.db"))
        with sqlite3.connect(safety) as c:
            self.assertEqual(c.execute("SELECT remaining FROM products WHERE id=1").fetchone()[0],17)
            self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0],"ok")
        self.assertEqual(self.client.get("/backup/file/"+safety.name).status_code,200)
        self.assertEqual(self.client.get("/backup/file/unknown.db").status_code,404)
        self.assertIn("9.5g",self.client.get("/").text)
        self.assertEqual(self.client.post(phone,data={"decision":"confirm_1g"}).status_code,404)

    def test_database_restore_rejects_stale_preview_and_failed_safety_copy(self):
        import re
        from unittest.mock import patch
        snapshot=self.client.get("/backup").data
        def preview():
            r=self.client.post("/restore/preview",data={"csrf":self.module.CSRF,"database":(io.BytesIO(snapshot),"test.db")})
            self.assertEqual(r.status_code,200)
            return re.search(r'name="token" value="([^"]+)"',r.text).group(1)
        token=preview()
        self.post("/correct/1",grams="5")
        self.assertEqual(self.post("/restore/confirm",token=token,confirm="restore").status_code,409)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],10)
        token=preview()
        with patch.object(self.module,"make_named_backup",side_effect=sqlite3.OperationalError("disk unavailable")):
            self.assertEqual(self.post("/restore/confirm",token=token,confirm="restore").status_code,400)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],10)

    def test_phone_scan_receipt_uses_committed_snapshot_and_is_read_only(self):
        from urllib.parse import urlsplit
        url="/scan?display=1"
        self.assertEqual(self.client.post(url,json={"tag":"jar01"}).status_code,403)
        self.assertEqual(self.client.get(url).status_code,405)
        response=self.client.post(url,json={"tag":"jar01"},headers=self.scanheaders,base_url="http://192.168.0.98:8088")
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.mimetype,"text/plain")
        link=response.text
        self.assertTrue(link.startswith("http://192.168.0.98:8088/scan/confirmation/"))
        self.assertNotIn("scan-test",link)
        path=urlsplit(link).path
        payload=self.module.scan_receipt_serializer().loads(path.rsplit("/",1)[1])
        self.assertEqual(set(payload),{"result","nonce"})
        self.assertEqual(payload["result"],"pending")
        for _ in range(3):
            preview=self.client.get(path)
            self.assertIn('class="pending"',preview.text)
            self.assertIn("Confirm −0.5g",preview.text)
            self.assertIn("Not yet recorded",preview.text)
            self.assertNotIn(self.module.CSRF,preview.text)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19)
        self.assertEqual(self.read("SELECT * FROM events WHERE kind='scan'"),[])
        self.assertEqual(self.client.post(path,data={"decision":"confirm"}).status_code,303)
        event_id=self.read("SELECT id FROM events WHERE kind='scan'")[0]["id"]
        self.assertEqual(self.client.post(path,data={"decision":"confirm"}).status_code,303)
        # The receipt is based on the exact committed event and does not mutate stock.
        for _ in range(3):
            page=self.client.get(path)
            self.assertEqual(page.status_code,200)
            self.assertIn('class="confirmed"',page.text)
            for value in ("Scan recorded","Legacy flower","−0.5g","9g","£4.00","£72.00","jar01"):
                self.assertIn(value,page.text)
            self.assertIn("no-store",page.headers["Cache-Control"])
            self.assertIn("frame-ancestors 'none'",page.headers["Content-Security-Policy"])
            self.assertNotIn("scan-test",page.text)
            self.assertNotIn(self.module.CSRF,page.text)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],18)
        self.assertEqual(len(self.read("SELECT * FROM events WHERE kind='scan'")),1)
        # Repeated NFC taps must give an amber page, not another green success.
        duplicate=self.client.post(url,json={"tag":"jar01"},headers=self.scanheaders)
        self.assertEqual(duplicate.status_code,200)
        warning=self.client.get(duplicate.text)
        self.assertIn('class="not-recorded"',warning.text)
        self.assertIn("Duplicate ignored",warning.text)
        self.assertIn("No additional stock was deducted.",warning.text)
        self.assertEqual(len(self.read("SELECT * FROM events WHERE kind='scan'")),1)
        # When a later scan succeeds, the earlier receipt still shows its original balance.
        with self.module.db(True) as c:
            c.execute("UPDATE events SET time=datetime('now','-11 seconds') WHERE id=?",(event_id,))
        second=self.client.post(url,json={"tag":"jar01"},headers=self.scanheaders)
        self.assertIn('class="pending"',self.client.get(second.text).text)
        self.assertEqual(self.client.post(second.text,data={"decision":"confirm"}).status_code,303)
        self.assertIn("8.5g",self.client.get(second.text).text)
        self.assertIn("9g",self.client.get(path).text)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],17)
        self.assertEqual(self.post(f"/undo/{event_id}").status_code,302)
        reversed_page=self.client.get(path)
        self.assertIn('class="not-recorded"',reversed_page.text)
        self.assertIn("Scan reversed",reversed_page.text)

    def test_ten_second_nfc_cooldown_is_per_tag(self):
        self.assertEqual(self.post("/add",name="Another flower",tag="jar02",price="70").status_code,302)
        self.assertEqual(self.scan().status_code,200)
        event=self.read("SELECT * FROM events WHERE kind='scan'")[0]
        self.assertEqual(self.scan("jar02").status_code,200)
        # An attempt beyond the old five-second window is still rejected.
        with self.module.db(True) as c:
            c.execute("UPDATE events SET time=datetime('now','-8 seconds') WHERE id=?",(event["id"],))
        self.assertEqual(self.scan().status_code,409)
        response=self.client.post("/scan?display=1",json={"tag":"jar01"},headers=self.scanheaders)
        warning=self.client.get(response.text)
        self.assertIn("Wait at least 10 seconds",warning.text)
        self.assertIn('class="not-recorded"',warning.text)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],18)
        self.assertEqual(len(self.read("SELECT * FROM events WHERE kind='scan'")),2)
        # Expiry is based on the successful scan, not any rejected retry.
        with self.module.db(True) as c:
            c.execute("UPDATE events SET time=datetime('now','-11 seconds') WHERE id=?",(event["id"],))
        self.assertEqual(self.scan().status_code,200)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],17)

    def test_tag_cooldown_survives_undo_and_reassignment(self):
        self.assertEqual(self.scan().status_code,200)
        event=self.read("SELECT * FROM events WHERE kind='scan'")[0]
        self.assertEqual(self.post("/undo/"+str(event["id"])).status_code,302)
        self.assertEqual(self.scan().status_code,409)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19)
        self.assertEqual(self.post("/correct/1",grams="0").status_code,302)
        self.assertEqual(self.post("/restock/1",price="70",tag="jar01").status_code,302)
        self.assertEqual(self.scan().status_code,409)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE restocked_from=1")[0]["remaining"],20)
        with self.module.db(True) as c:
            c.execute("UPDATE events SET time=datetime('now','-11 seconds') WHERE id=?",(event["id"],))
        self.assertEqual(self.scan().status_code,200)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE restocked_from=1")[0]["remaining"],19)

    def test_pending_phone_scan_cancel_reuse_atomic_confirmation_and_expiry(self):
        from urllib.parse import urlsplit
        url="/scan?display=1"
        def pending():
            return urlsplit(self.client.post(url,json={"tag":"jar01"},headers=self.scanheaders).text).path
        first=pending()
        repeated=pending()
        decode=lambda path:self.module.scan_receipt_serializer().loads(path.rsplit("/",1)[1])
        self.assertEqual(decode(first),decode(repeated))
        self.assertEqual(self.client.get(first+"?decision=confirm").status_code,200)
        self.assertEqual(self.client.post(first,data={}).status_code,400)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19)
        self.assertEqual(self.client.post(first,data={"decision":"cancel"}).status_code,303)
        self.assertIn("Scan cancelled",self.client.get(first).text)
        self.assertEqual(self.client.post(first,data={"decision":"confirm"}).status_code,303)
        self.assertEqual(self.read("SELECT * FROM events WHERE kind='scan'"),[])
        second=pending()
        self.assertNotEqual(first,second)
        def worker(_):
            with self.module.app.test_client() as client:
                return client.post(second,data={"decision":"confirm"}).status_code
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(worker,range(4))),[303]*4)
        self.assertEqual(len(self.read("SELECT * FROM events WHERE kind='scan'")),1)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],18)
        event=self.read("SELECT id FROM events WHERE kind='scan'")[0]["id"]
        self.assertEqual(self.post(f"/undo/{event}").status_code,302)
        # Old consumed links cannot deduct again after the cooldown or undo.
        with self.module.db(True) as c:
            c.execute("UPDATE events SET time=datetime('now','-11 seconds') WHERE id=?",(event,))
        self.assertEqual(self.client.post(second,data={"decision":"confirm"}).status_code,303)
        self.assertIn("Scan reversed",self.client.get(second).text)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19)
        third=pending()
        self.assertIn('class="pending"',self.client.get(third).text)
        with self.module.db(True) as c:
            c.execute("UPDATE pending_scans SET created=created-601 WHERE outcome IS NULL")
        self.assertEqual(self.client.get(third).status_code,404)
        self.assertEqual(self.client.post(third,data={"decision":"confirm"}).status_code,404)
        self.assertEqual(self.client.post(third+"bad",data={"decision":"confirm"}).status_code,404)
        self.assertEqual(len(self.read("SELECT * FROM events WHERE kind='scan'")),1)

    def test_one_gram_phone_confirmation_receipt_totals_undo_and_cooldown(self):
        today=self.module.local_today()
        schedule=(today-timedelta(days=1)).isoformat()
        self.module.save_schedule_start(schedule)
        def totals():
            with self.module.db() as c:
                return self.module.summarize(self.module.dataset(c),schedule=schedule)
        before=totals()
        path=self.client.post("/scan?display=1",json={"tag":"jar01"},headers=self.scanheaders).text
        preview=self.client.get(path).text
        self.assertIn("Confirm −0.5g",preview)
        self.assertIn("Confirm −1g",preview)
        self.assertIn("8.5g left · £8.00",preview)
        self.assertNotIn('value="confirm_1g" disabled',preview)
        self.assertEqual(self.client.get(path+"/status").text,"pending")
        self.assertEqual(self.read("SELECT * FROM events WHERE kind='scan'"),[])
        self.assertEqual(self.client.post(path,data={"decision":"confirm_1g"}).status_code,303)
        self.assertEqual(self.client.post(path,data={"decision":"confirm"}).status_code,303)
        event,=self.read("SELECT * FROM events WHERE kind='scan'")
        self.assertEqual((event["delta"],event["before_units"],event["after_units"],event["cost"]),(-2,19,17,8))
        receipt=self.client.get(path).text
        for value in ('class="confirmed"',"Scan recorded","−1g","8.5g","£8.00","£68.00"):
            self.assertIn(value,receipt)
        self.assertEqual(self.client.get(path+"/status").text,"recorded")
        after=totals()
        for field,change in (("remaining",-1),("value",-8),("today_use",1),("all_use",1),("cycle_use",1),("cycle_cost",8),("all_cost",8),("lifetime_usage",1)):
            self.assertAlmostEqual(after[field],before[field]+change,msg=field)
        row,=list(csv.DictReader(io.StringIO(self.client.get("/csv/transactions.csv?kind=scan").data.decode("utf-8-sig"))))
        self.assertEqual((row["Change grams (signed)"],row["Remaining grams"],row["Recorded usage cost GBP (signed)"]),("-1.0","8.5","8.00"))
        with self.module.db(True) as c:
            c.execute("UPDATE events SET time=datetime('now','-8 seconds') WHERE id=?",(event["id"],))
        self.assertEqual(self.scan().status_code,409)
        self.assertEqual(self.post(f'/undo/{event["id"]}').status_code,302)
        self.assertEqual(self.client.get(path+"/status").text,"rejected")
        self.assertEqual(self.scan().status_code,409)
        reversed_totals=totals()
        for field in ("remaining","value","today_use","all_use","cycle_use","cycle_cost","all_cost","lifetime_usage"):
            self.assertEqual(reversed_totals[field],before[field],field)
        undo,=self.read("SELECT * FROM events WHERE kind='undo'")
        self.assertEqual((undo["delta"],undo["cost"]),(2,-8))

    def test_one_gram_phone_confirmation_insufficient_and_exact_stock(self):
        self.post("/correct/1",grams="0.5")
        def begin():
            return self.client.post("/scan?display=1",json={"tag":"jar01"},headers=self.scanheaders).text
        path=begin()
        self.assertIn('value="confirm_1g" disabled',self.client.get(path).text)
        self.assertEqual(self.client.post(path,data={"decision":"confirm_1g"}).status_code,303)
        self.assertIn("Insufficient stock",self.client.get(path).text)
        self.assertEqual(self.client.get(path+"/status").text,"rejected")
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],1)
        self.assertEqual(self.read("SELECT * FROM events WHERE kind='scan'"),[])
        path=begin()
        self.assertEqual(self.client.post(path,data={"decision":"cancel"}).status_code,303)
        self.assertEqual(self.client.get(path+"/status").text,"cancelled")
        self.assertEqual(self.client.post(path,data={"decision":"confirm_1g"}).status_code,303)
        self.assertEqual(self.read("SELECT * FROM events WHERE kind='scan'"),[])
        self.post("/correct/1",grams="1")
        path=begin()
        self.assertNotIn('value="confirm_1g" disabled',self.client.get(path).text)
        self.assertEqual(self.client.post(path,data={"decision":"confirm_1g"}).status_code,303)
        self.assertEqual(self.client.get(path+"/status").text,"recorded")
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],0)

    def test_concurrent_phone_amount_choices_record_only_once(self):
        path=self.client.post("/scan?display=1",json={"tag":"jar01"},headers=self.scanheaders).text
        def worker(decision):
            with self.module.app.test_client() as client:
                return client.post(path,data={"decision":decision}).status_code
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(worker,["confirm","confirm_1g","confirm","confirm_1g"])),[303]*4)
        event,=self.read("SELECT * FROM events WHERE kind='scan'")
        self.assertIn(event["delta"],(-1,-2))
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19+event["delta"])
        self.assertEqual(self.client.get(path+"/status").text,"recorded")

    def test_phone_status_poll_read_only_and_reports_terminal_outcomes(self):
        from urllib.parse import urlsplit
        def begin(tag="jar01"):
            return urlsplit(self.client.post("/scan?display=1",json={"tag":tag},headers=self.scanheaders).text).path
        path=begin()
        for _ in range(5):
            response=self.client.get(path+"/status")
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.mimetype,"text/plain")
            self.assertEqual(response.text,"pending")
            self.assertEqual(response.headers["Cache-Control"],"no-store")
        self.assertIn(self.client.post(path+"/status",data={"decision":"confirm"}).status_code,(403,405))
        self.assertEqual(self.client.post(path+"/status",data={"decision":"confirm","csrf":self.module.CSRF}).status_code,405)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19)
        self.assertEqual(self.read("SELECT * FROM events WHERE kind='scan'"),[])
        self.assertEqual(self.client.post(path,data={"decision":"confirm"}).status_code,303)
        for _ in range(5):
            self.assertEqual(self.client.get(path+"/status").text,"recorded")
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],18)
        self.assertEqual(len(self.read("SELECT * FROM events WHERE kind='scan'")),1)
        self.assertEqual(self.client.get(begin()+"/status").text,"rejected")
        event=self.read("SELECT id FROM events WHERE kind='scan'")[0]["id"]
        self.assertEqual(self.post(f"/undo/{event}").status_code,302)
        self.assertEqual(self.client.get(path+"/status").text,"rejected")
        with self.module.db(True) as c:
            c.execute("UPDATE events SET time=datetime('now','-11 seconds') WHERE id=?",(event,))
        second=begin()
        self.assertEqual(self.client.post(second,data={"decision":"cancel"}).status_code,303)
        self.assertEqual(self.client.get(second+"/status").text,"cancelled")
        self.assertEqual(self.client.get(begin("missing")+"/status").text,"rejected")
        self.assertEqual(self.client.get("/scan/confirmation/tampered-token/status").text,"rejected")
        third=begin()
        with self.module.db(True) as c:
            c.execute("UPDATE pending_scans SET created=created-601 WHERE outcome IS NULL")
        self.assertEqual(self.client.get(third+"/status").text,"rejected")
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19)
        self.assertEqual(len(self.read("SELECT * FROM events WHERE kind='scan'")),1)

    def test_pending_scan_cannot_apply_to_reassigned_tag(self):
        token=self.client.post("/scan?display=1",json={"tag":"jar01"},headers=self.scanheaders).text
        self.assertEqual(self.post("/correct/1",grams="0").status_code,302)
        self.assertEqual(self.post("/restock/1",tag="jar01",price="70").status_code,302)
        self.assertEqual(self.client.post(token,data={"decision":"confirm"}).status_code,303)
        self.assertIn("Tag changed",self.client.get(token).text)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE tag='jar01'")[0]["remaining"],20)
        self.assertEqual(self.read("SELECT * FROM events WHERE kind='scan'"),[])

    def test_phone_receipt_empty_unknown_invalid_and_expiry(self):
        from unittest.mock import patch
        url="/scan?display=1"
        self.post("/correct/1",grams="0")
        for payload,heading in (({"tag":"jar01"},"Container empty"),({"tag":"missing"},"Unknown tag"),({},"Invalid scan")):
            response=self.client.post(url,json=payload,headers=self.scanheaders)
            self.assertEqual(response.status_code,200)
            page=self.client.get(response.text)
            self.assertEqual(page.status_code,200)
            self.assertIn('class="not-recorded"',page.text)
            self.assertIn(heading,page.text)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],0)
        self.assertEqual(self.read("SELECT * FROM events WHERE kind='scan'"),[])
        invalid=self.client.get("/scan/confirmation/not-a-valid-signature")
        self.assertEqual(invalid.status_code,404)
        self.assertIn("Confirmation unavailable",invalid.text)
        with patch("itsdangerous.timed.TimestampSigner.get_timestamp",return_value=1000000):
            old_token=self.module.scan_receipt_serializer().dumps({"result":"unknown"})
        with patch("itsdangerous.timed.TimestampSigner.get_timestamp",return_value=1000601):
            expired=self.client.get("/scan/confirmation/"+old_token)
        self.assertEqual(expired.status_code,404)
        self.assertIn("Check Transactions",expired.text)
        self.assertIn('class="not-recorded"',expired.text)
        settings=self.client.get("/?tab=settings").text
        self.assertIn("/scan?display=1",settings)
        self.assertIn("Open URLs",settings)
        self.assertIn('id="scan-url"',settings)
        with self.client.get("/static/scan_confirmation.css") as css:
            self.assertEqual(css.status_code,200)
            self.assertIn(b"prefers-reduced-motion",css.data)

    def test_api_scan_duplicate_undo(self):
        self.assertEqual(self.client.get("/").status_code,200)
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
        for tab in ("overview","inventory","cycles","finance","history","settings"):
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

    def test_one_gram_manual_deduction_counts_full_weight_and_cost(self):
        from decimal import Decimal
        today=self.module.local_today()
        schedule=(today-timedelta(days=1)).isoformat()
        self.module.save_schedule_start(schedule)
        def totals():
            with self.module.db() as c:
                return self.module.summarize(self.module.dataset(c),schedule=schedule)
        before=totals()
        html=self.client.get("/?tab=overview").text
        self.assertIn('class="stockgrid stock-rows"',html)
        self.assertIn('name="amount" value="0.5"',html)
        self.assertIn('class="deduct-one" type="submit" name="amount" value="1"',html)
        self.assertIn("Record 1g deduction from Legacy flower",html)
        self.assertIn("Record 1g deduction from Legacy flower",self.client.get("/?tab=container&ident=1").text)
        for bad in ("0","2","-1","1.5","", "nan"):
            self.assertEqual(self.post("/use/1",amount=bad).status_code,400,bad)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19)
        response=self.post("/use/1",amount="1",return_to="overview")
        self.assertEqual(response.location,"/?tab=overview#stocked-containers")
        events=self.read("SELECT * FROM events WHERE kind='manual'")
        self.assertEqual(len(events),1)
        event=events[0]
        self.assertEqual((event["delta"],event["before_units"],event["after_units"],event["cost"]),(-2,19,17,8))
        after=totals()
        for field in ("remaining","value","today_use","week","cycle_use","all_use","month_use","year_use","cycle_cost","all_cost"):
            change={"remaining":-1,"value":-8,"cycle_cost":8,"all_cost":8}.get(field,1)
            self.assertAlmostEqual(after[field],before[field]+change,msg=field)
        self.assertEqual(after["lifetime_app_usage"],before["lifetime_app_usage"]+Decimal("1"))
        self.assertEqual(after["lifetime_usage"],before["lifetime_usage"]+Decimal("1"))
        self.assertEqual(after["lifetime_purchase_total"],before["lifetime_purchase_total"])
        self.assertEqual(after["daily"][today.isoformat()][0],before["daily"].get(today.isoformat(),[0,0])[0]+1)
        csvdata=self.client.get("/csv/transactions.csv?kind=manual").data.decode("utf-8-sig")
        row=list(csv.DictReader(io.StringIO(csvdata)))[0]
        self.assertEqual((row["Change grams (signed)"],row["Remaining grams"],row["Recorded usage cost GBP (signed)"]),("-1.0","8.5","8.00"))
        self.assertIn(f'action="/undo/{event["id"]}"',self.client.get("/?tab=history").text)
        # One-gram double-clicks and NFC scans also share the debounce window.
        self.post("/use/1",amount="1")
        self.post("/use/1",amount="0.5")
        self.assertEqual(self.scan().status_code,409)
        self.assertEqual(len(self.read("SELECT * FROM events WHERE kind='manual'")),1)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],17)
        self.assertEqual(self.post(f'/undo/{event["id"]}').status_code,302)
        self.assertEqual(self.post(f'/undo/{event["id"]}').status_code,409)
        undo=self.read("SELECT * FROM events WHERE kind='undo'")[0]
        self.assertEqual((undo["delta"],undo["before_units"],undo["after_units"],undo["cost"]),(2,17,19,-8))
        reversed_totals=totals()
        for field in ("remaining","value","today_use","cycle_use","cycle_cost","all_use","all_cost","lifetime_usage","lifetime_app_usage"):
            self.assertEqual(reversed_totals[field],before[field],field)
        # Even with an extra amount field, the external NFC API remains at 0.5g.
        r=self.client.post("/scan",headers=self.scanheaders,json={"tag":"jar01","amount":"1"})
        self.assertEqual(r.json["remaining"],9)
        self.assertEqual(self.read("SELECT delta FROM events WHERE kind='scan'")[0]["delta"],-1)
        self.assertEqual(self.post("/use/1",amount="1").status_code,302)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],18)

    def test_one_gram_exact_empty_and_insufficient_stock(self):
        self.post("/correct/1",grams="0.5")
        html=self.client.get("/?tab=overview").text
        self.assertIn('value="1" aria-label="Record 1g deduction from Legacy flower" disabled',html)
        self.assertEqual(self.post("/use/1",amount="1",return_to="overview").status_code,302)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],1)
        self.assertEqual(self.read("SELECT * FROM events WHERE kind='manual'"),[])
        self.post("/correct/1",grams="1")
        self.assertEqual(self.post("/use/1",amount="1",return_to="overview").status_code,302)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],0)
        self.assertNotIn('data-stock-id="1"',self.client.get("/?tab=overview").text)
        self.assertIn('id="container-1" data-container-state="empty"',self.client.get("/?tab=inventory").text)
        event=self.read("SELECT * FROM events WHERE kind='manual'")[0]
        self.assertEqual(self.post(f'/undo/{event["id"]}').status_code,302)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],2)
        self.assertIn('data-stock-id="1"',self.client.get("/?tab=overview").text)
        self.assertEqual(self.post("/use/1",amount="1").status_code,302)
        event=self.read("SELECT * FROM events WHERE kind='manual' ORDER BY id DESC")[0]
        self.post("/correct/1",grams="0.5")
        self.assertEqual(self.post(f'/undo/{event["id"]}').status_code,409)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],1)

    def test_concurrent_mixed_manual_deductions_record_once(self):
        def worker(weight):
            with self.module.app.test_client() as client:
                return client.post("/use/1",data={"csrf":self.module.CSRF,"amount":weight,"return_to":"overview"}).status_code
        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(list(pool.map(worker,["1","0.5","1","0.5","1"])),[302]*5)
        events=self.read("SELECT * FROM events WHERE kind='manual'")
        self.assertEqual(len(events),1)
        self.assertIn(events[0]["delta"],(-1,-2))
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19+events[0]["delta"])

    def test_stock_and_restock_views_are_disjoint(self):
        response=self.post("/add",name="Another flower",price="65")
        other=self.read("SELECT id FROM products WHERE name='Another flower'")[0]["id"]
        self.assertEqual(response.location,f"/?tab=overview#container-{other}")
        overview=self.client.get(response.location,headers=self.headers).text
        inventory=self.client.get("/?tab=inventory",headers=self.headers).text
        for ident in (1,other):
            self.assertIn(f'data-stock-id="{ident}"',overview)
            self.assertNotIn(f'id="container-{ident}"',inventory)
        self.assertIn("No empty containers to restock",inventory)
        self.assertIn("Register 10g container",inventory)
        self.assertIn("Import your Excel stock list",inventory)
        self.assertIn("Details / correct weight",overview)
        detail_url="/?tab=container&ident=1"
        self.assertEqual(self.client.get(detail_url).status_code,200)
        detail=self.client.get(detail_url,headers=self.headers)
        self.assertEqual(detail.status_code,200)
        self.assertIn('id="container-1" data-container-state="stocked"',detail.text)
        self.assertNotIn(f'id="container-{other}"',detail.text)
        for action in ("correct","use","edit"):
            self.assertIn(f'action="/{action}/1"',detail.text)
        self.assertIn('name="return_to" value="container"',detail.text)
        self.assertIn("Back to Overview",detail.text)
        self.assertEqual(self.post("/edit/1",name="Renamed flower",price="80",return_to="container").location,detail_url)
        self.assertEqual(self.read("SELECT name FROM products WHERE id=1")[0]["name"],"Renamed flower")
        self.assertEqual(self.post("/correct/1",grams="0.5",return_to="container").location,detail_url)
        empty_url="/?tab=inventory#container-1"
        self.assertEqual(self.post("/use/1",return_to="container").location,empty_url)
        self.assertNotIn('data-stock-id="1"',self.client.get("/?tab=overview",headers=self.headers).text)
        inventory=self.client.get(empty_url,headers=self.headers).text
        self.assertIn('id="container-1" data-container-state="empty"',inventory)
        self.assertIn('id="restock-1"',inventory)
        self.assertNotIn(f'id="container-{other}"',inventory)
        self.assertEqual(self.client.get(detail_url,headers=self.headers).location,empty_url)
        self.assertEqual(self.post("/correct/1",grams="1",return_to="inventory").location,"/?tab=overview#container-1")
        self.assertNotIn('id="container-1"',self.client.get("/?tab=inventory",headers=self.headers).text)
        self.assertIn('data-stock-id="1"',self.client.get("/?tab=overview",headers=self.headers).text)

    def lifetime_stats(self):
        with self.module.db() as c:
            history=self.module.historical_imports(c)
            return self.module.summarize(self.module.dataset(c),history[0] if history else None)

    def preview_token(self,response):
        import re, html
        self.assertEqual(response.status_code,200,response.text)
        return html.unescape(re.search(r'name="token" value="([^"]+)"',response.text).group(1))

    def test_lifetime_workbook_cutover_and_undo(self):
        from openpyxl import Workbook
        from decimal import Decimal
        w=Workbook(); current=w.active; current.title="Data Jan 30"
        current.append(["Total",None,None,23.45])
        current.append(["Feb 29 to date",None,None,123.45000001])
        old=w.create_sheet("year 29-30")
        old.append(["Feb 29 to date",None,None,100])
        stream=io.BytesIO(); w.save(stream); stream.seek(0)
        r=self.post("/historical-usage/preview",workbook=(stream,"synthetic.xlsx"))
        self.assertIn("123.45g",r.text)
        self.assertIn("Data Jan 30!D2",r.text)
        token=self.preview_token(r)
        # A scan between preview and confirmation is part of the existing history.
        self.assertEqual(self.scan().status_code,200)
        previous=self.read("SELECT * FROM events")
        stock=self.read("SELECT remaining FROM products")
        self.assertEqual(self.post("/historical-usage/confirm",token=token,mode="after").status_code,302)
        self.assertEqual(self.read("SELECT * FROM events"),previous)
        self.assertEqual(self.read("SELECT remaining FROM products"),stock)
        s=self.lifetime_stats()
        self.assertEqual(s["lifetime_usage"],Decimal("123.45"))
        self.assertEqual(s["all_use"],1)
        # Undo the pre-cutoff scan: app ledger changes, imported historical total does not.
        prior=self.read("SELECT id FROM events WHERE kind='scan'")[0]["id"]
        self.assertEqual(self.post(f"/undo/{prior}").status_code,302)
        self.assertEqual(self.lifetime_stats()["lifetime_usage"],Decimal("123.45"))
        # A deliberate undo does not permit the same physical tag to bypass the cooldown.
        self.assertEqual(self.scan().status_code,409)
        with self.module.db(True) as c:
            c.execute("UPDATE events SET time=datetime('now','-11 seconds') WHERE id=?",(prior,))
        self.assertEqual(self.scan().status_code,200)
        self.assertEqual(self.lifetime_stats()["lifetime_usage"],Decimal("123.95"))
        # Identical upload and repeated confirmation do not move the cutoff.
        new_token=self.preview_token(self.post("/historical-usage/preview",total="123.45"))
        self.assertEqual(self.post("/historical-usage/confirm",token=new_token,mode="after").status_code,302)
        self.assertEqual(self.post("/historical-usage/confirm",token=token,mode="after").status_code,302)
        self.assertEqual(len(self.read("SELECT * FROM historical_usage_imports")),1)
        self.assertEqual(self.lifetime_stats()["lifetime_usage"],Decimal("123.95"))
        csvdata=self.client.get("/csv/lifetime_usage.csv",headers=self.headers)
        row=next(csv.DictReader(io.StringIO(csvdata.data.decode("utf-8-sig"))))
        self.assertEqual(row["Lifetime usage grams"],"123.95")
        self.assertIn("123.95g",self.client.get("/",headers=self.headers).text)
        self.assertTrue((self.root/"csv"/"lifetime_usage.csv").exists())
        event=self.read("SELECT id FROM events WHERE kind='scan' ORDER BY id DESC")[0]["id"]
        self.assertEqual(self.post(f"/undo/{event}").status_code,302)
        self.assertEqual(self.lifetime_stats()["lifetime_usage"],Decimal("123.45"))
        self.module.migrate()
        self.assertEqual(self.lifetime_stats()["lifetime_usage"],Decimal("123.45"))

    def test_lifetime_replacement_and_validation(self):
        from decimal import Decimal
        self.assertEqual(self.post("/historical-usage/preview",total="-1").status_code,400)
        self.assertEqual(self.post("/historical-usage/preview",total="NaN").status_code,400)
        self.assertEqual(self.post("/historical-usage/confirm",token="forged",mode="after").status_code,400)
        first=self.preview_token(self.post("/historical-usage/preview",total="20.25"))
        stale=self.preview_token(self.post("/historical-usage/preview",total="30.25"))
        self.assertEqual(self.post("/historical-usage/confirm",token=first,mode="all").status_code,302)
        self.assertEqual(self.lifetime_stats()["lifetime_usage"],Decimal("20.75"))
        self.assertEqual(self.post("/historical-usage/confirm",token=stale,mode="after").status_code,409)
        second=self.preview_token(self.post("/historical-usage/preview",total="30.25"))
        self.assertEqual(self.post("/historical-usage/confirm",token=second,mode="after").status_code,302)
        self.assertEqual(self.lifetime_stats()["lifetime_usage"],Decimal("30.25"))
        rows=list(csv.DictReader(io.StringIO(self.client.get("/csv/lifetime_usage.csv",headers=self.headers).data.decode("utf-8-sig"))))
        self.assertEqual([r["Status"] for r in rows],["Active","Superseded"])
        self.assertEqual(rows[1]["Lifetime usage grams"],"")

    def test_automatic_schedule_rollover_and_existing_records(self):
        from datetime import date
        self.module.local_today=lambda:date(2030,1,15)
        self.assertEqual(self.post("/cycle",start="2030-01-05",end="2030-02-01",delivery="2030-01-07",allowance="40").status_code,302)
        self.assertEqual(self.post("/add",name="Dated product",tag="jar02",price="60",purchased="2030-01-10",cycle_id="1").status_code,302)
        with self.module.db(True) as c:
            c.execute("UPDATE events SET time='2030-01-06 12:00:00' WHERE id=1")
        original_cycles=self.read("SELECT * FROM cycles")
        original_stock=self.read("SELECT * FROM products")
        original_events=self.read("SELECT * FROM events")
        self.assertEqual(self.post("/cycle/schedule",start="2030-01-16").status_code,400)
        self.assertEqual(self.post("/cycle/schedule",start="invalid").status_code,400)
        self.assertEqual(self.post("/cycle/schedule",start="2030-01-05").status_code,302)
        self.assertEqual(self.read("SELECT * FROM cycles"),original_cycles)
        self.assertEqual(self.read("SELECT * FROM products"),original_stock)
        self.assertEqual(self.read("SELECT * FROM events"),original_events)
        def summary():
            with self.module.db() as c:
                return self.module.summarize(self.module.dataset(c),schedule=self.module.schedule_start(c))
        s=summary()
        self.assertEqual(s["cycle"]["day"],10)
        self.assertEqual(s["cycle"]["start"],"2030-01-06")
        self.assertEqual(s["cycle"]["prescription"],"2030-01-05")
        self.assertEqual(s["cycle"]["end"],"2030-02-02")
        self.assertEqual(s["next_cycle_start"],"2030-02-03")
        self.assertEqual(s["next_delivery"],"2030-02-03")
        self.assertEqual(s["days_to"],19)
        self.assertEqual(s["cycle_use"],.5)
        self.assertEqual(s["cycle"]["ordered"],10)
        self.assertEqual(s["cycle"]["allowance_units"],80)
        self.assertEqual(s["cycle_reports"][0]["delivery"],"2030-01-07")
        self.assertEqual(len([r for r in s["schedule_reports"] if r["status"]=="Upcoming"]),4)
        r=self.client.get("/?tab=cycles",headers=self.headers)
        self.assertEqual(r.status_code,200,r.text)
        self.assertIn("Day 10",r.text)
        self.assertIn("03 Feb 2030",r.text)
        self.assertEqual(self.client.get("/?tab=overview",headers=self.headers).status_code,200)
        self.assertEqual(self.client.get("/?tab=inventory",headers=self.headers).status_code,200)
        rows=list(csv.DictReader(io.StringIO(self.client.get("/csv/prescription_schedule.csv",headers=self.headers).data.decode("utf-8-sig"))))
        self.assertEqual(rows[0]["Expected delivery"],"2030-01-06")
        self.assertEqual(rows[1]["Expected delivery"],"2030-02-03")
        self.assertEqual(rows[1]["Recorded usage grams"],"")
        self.assertTrue((self.root/"csv"/"prescription_schedule.csv").exists())
        self.module.local_today=lambda:date(2030,2,2)
        self.assertEqual(summary()["cycle"]["day"],28)
        self.assertEqual(summary()["days_to"],1)
        self.module.local_today=lambda:date(2030,2,3)
        self.assertEqual(summary()["cycle"]["day"],1)
        self.assertEqual(summary()["days_to"],0)
        self.assertEqual(summary()["forecast_days"],28)
        self.assertEqual(summary()["cycle_use"],0)
        self.assertIsNone(summary()["cycle"]["allowance_units"])
        self.module.local_today=lambda:date(2030,2,4)
        self.assertEqual(summary()["next_delivery"],"2030-03-03")
        self.assertEqual(summary()["schedule_reports"][0]["status"],"Previous")
        self.assertEqual(summary()["schedule_reports"][0]["used"],.5)
        self.module.migrate()
        self.assertEqual(summary()["schedule_start"],"2030-01-05")

    def test_schedule_calendar_boundary_and_cli_config(self):
        from datetime import date
        self.module.local_today=lambda:date(2032,3,1)
        self.assertEqual(self.module.save_schedule_start("2032-02-02"),"2032-02-02")
        with self.module.db() as c:
            s=self.module.summarize(self.module.dataset(c),schedule=self.module.schedule_start(c))
        self.assertEqual(s["cycle"]["day"],28)
        self.assertEqual(s["next_cycle_start"],"2032-03-02")
        self.assertEqual(s["next_delivery"],"2032-03-02")
        self.module.maintain()
        self.assertTrue((self.root/"csv"/"prescription_schedule.csv").exists())

    def test_delivery_cycle_stats_finance_and_chart_boundary(self):
        from datetime import date
        self.module.local_today=lambda:date(2030,2,3)
        self.module.save_schedule_start("2030-01-05")
        # The day before first delivery is outside the new schedule; the final day
        # before the second delivery is in cycle one, even though the month changed.
        with self.module.db(True) as c:
            c.execute("UPDATE events SET time='2030-01-05 12:00:00' WHERE id=1")
            for when in ("2030-01-06 12:00:00","2030-02-01 12:00:00","2030-02-02 23:59:59","2030-02-03 00:00:00","2030-02-04 12:00:00"):
                c.execute("INSERT INTO events(product,delta,kind,time,cost) VALUES(1,-1,'scan',?,4)",(when,))
        self.assertEqual(self.post("/add",name="First cycle purchase",price="60",purchased="2030-02-02").status_code,302)
        self.assertEqual(self.post("/add",name="New cycle purchase",price="70",purchased="2030-02-03").status_code,302)
        self.assertEqual(self.post("/expense",date="2030-02-02",category="Other",description="Previous expense",amount="5").status_code,302)
        self.assertEqual(self.post("/expense",date="2030-02-03",category="Other",description="Current expense",amount="7").status_code,302)
        with self.module.db() as c:
            s=self.module.summarize(self.module.dataset(c),schedule=self.module.schedule_start(c))
        previous,current=s["schedule_reports"][:2]
        self.assertEqual((previous["start"],previous["end"]),("2030-01-06","2030-02-02"))
        self.assertEqual((previous["used"],previous["usage_cost"],previous["total_spend"]),(1.5,12,65))
        self.assertEqual((current["day"],current["used"],current["usage_cost"],current["total_spend"]),(1,.5,4,77))
        self.assertEqual(s["week"],.5)
        self.assertEqual(s["average"],.5)
        self.assertEqual(s["daily_cost"],4)
        self.assertEqual(s["all_use"],2.5)
        self.assertEqual(s["cycle_average"],60)
        self.assertEqual(s["next_cycle_start"],"2030-03-03")
        overview=self.client.get("/",headers=self.headers)
        self.assertEqual(overview.status_code,200,overview.text)
        self.assertIn("This delivery cycle",overview.text)
        self.assertNotIn("This calendar month",overview.text)
        self.assertIn("Since delivery 03 Feb 2030",overview.text)
        self.assertEqual(overview.text.count('class="chartcol"'),1)
        finance=self.client.get("/?tab=finance",headers=self.headers)
        self.assertEqual(finance.status_code,200,finance.text)
        self.assertIn("28-day delivery cycle reports",finance.text)
        self.assertIn("£70.00",finance.text)
        self.assertNotIn("£77.00",finance.text)
        self.assertEqual([b["amount"] for b in s["finance_bars"]],[60,70])
        self.assertNotIn("This month total spend",finance.text)
        rows=list(csv.DictReader(io.StringIO(self.client.get("/csv/prescription_schedule.csv",headers=self.headers).data.decode("utf-8-sig"))))
        self.assertEqual(rows[0]["Total spend GBP"],"65.00")
        self.assertEqual(rows[1]["Total spend GBP"],"77.00")
        self.assertEqual(rows[1]["Prescription date"],"2030-02-02")
        self.assertEqual(rows[2]["Total spend GBP"],"")
        self.assertEqual(self.client.get("/csv/monthly_reports.csv",headers=self.headers).status_code,200)

    def test_before_first_delivery(self):
        from datetime import date
        self.module.local_today=lambda:date(2030,1,5)
        self.module.save_schedule_start("2030-01-05")
        with self.module.db() as c:
            s=self.module.summarize(self.module.dataset(c),schedule=self.module.schedule_start(c))
        self.assertIsNone(s["cycle"])
        self.assertEqual(s["days_to"],1)
        self.assertEqual(s["next_delivery"],"2030-01-06")
        self.assertEqual(s["average"],0)
        for tab in ("overview","cycles","finance"):
            self.assertEqual(self.client.get("/?tab="+tab,headers=self.headers).status_code,200)

    def test_live_countdown_and_fractional_rates(self):
        from datetime import datetime, timezone
        self.module.now=lambda:datetime(2030,1,15,12,30,tzinfo=timezone.utc)
        self.module.save_schedule_start("2030-01-05")
        with self.module.db(True) as c:
            c.execute("UPDATE events SET time='2030-01-07 12:00:00' WHERE id=1")
        with self.module.db() as c:
            s=self.module.summarize(self.module.dataset(c),schedule=self.module.schedule_start(c))
            clock=self.module.live_clock(s,self.module.live_revision(c))
        self.assertEqual(clock["target_date"],"2030-02-03")
        self.assertEqual(self.module.countdown_string(clock["target_ms"],clock["now_ms"]),"18d 11h 30m 00s")
        values=self.module.live_values(clock,clock["now_ms"])
        self.assertAlmostEqual(values["forecast_days"],18+11.5/24)
        self.assertAlmostEqual(values["average"],.5/(9+12.5/24))
        self.assertAlmostEqual(values["stock_delivery_ratio"],9.5/values["forecast_days"])
        one_hour_later=self.module.live_values(clock,clock["now_ms"]+3600000)
        self.assertAlmostEqual(values["forecast_days"]-one_hour_later["forecast_days"],1/24)
        self.assertGreater(one_hour_later["stock_delivery_ratio"],values["stock_delivery_ratio"])
        self.assertEqual(s["cycle_use"],.5)
        resp=self.client.get("/",headers=self.headers)
        self.assertEqual(resp.status_code,200,resp.text)
        self.assertIn('data-live-days>18</b>',resp.text)
        self.assertIn('data-live-time>11h 30m 00s',resp.text)
        self.assertIn('data-live-value="stock_delivery_ratio"',resp.text)
        hero=resp.text.split('id="live-overview-hero"',1)[1].split('<section class="panel" id="stocked-containers"',1)[0]
        self.assertIn('<span>Daily recorded average</span><strong data-live-value="average">0.05g</strong>',hero)
        self.assertNotIn("Cycle purchases",hero)
        self.assertEqual(resp.text.count('data-live-value="average">0.05g'),2)
        projected=self.module.fmt_g(max(0,values["projected"]))
        self.assertIn(f'<span>Stock at next delivery</span><strong data-live-value="projected">{projected}</strong>',hero)
        self.assertEqual(resp.text.count(f'data-live-value="projected">{projected}'),2)
        # The compact tile follows the existing estimate for shortages and missing observations.
        with self.module.db(True) as c:
            c.execute("UPDATE products SET remaining=1 WHERE id=1")
        self.assertIn('<span>Stock at next delivery</span><strong data-live-value="projected">0g</strong>',self.client.get("/").text)
        self.module.now=lambda:datetime(2030,1,6,13,0,tzinfo=timezone.utc)
        self.assertIn('<span>Stock at next delivery</span><strong data-live-value="projected">—</strong>',self.client.get("/").text)

    def test_live_status_detects_scans_and_midnight_rollover(self):
        from datetime import datetime, timezone
        self.module.now=lambda:datetime(2030,2,2,23,59,59,tzinfo=timezone.utc)
        self.module.save_schedule_start("2030-01-05")
        before=self.client.get("/live-status",headers=self.headers)
        self.assertEqual(before.status_code,200)
        self.assertEqual(before.headers["Cache-Control"],"no-store")
        self.assertEqual(self.client.get("/live-status").status_code,200)
        self.assertEqual(before.json["today"],"2030-02-02")
        self.assertEqual(self.scan().status_code,200)
        after=self.client.get("/live-status",headers=self.headers).json
        self.assertNotEqual(before.json["revision"],after["revision"])
        self.module.now=lambda:datetime(2030,2,3,0,0,0,tzinfo=timezone.utc)
        rollover=self.client.get("/live-status",headers=self.headers).json
        self.assertEqual(rollover["today"],"2030-02-03")
        self.assertEqual(rollover["revision"],after["revision"])
        with self.module.db() as c:
            s=self.module.summarize(self.module.dataset(c),schedule=self.module.schedule_start(c))
            clock=self.module.live_clock(s,self.module.live_revision(c))
        self.assertEqual(s["cycle"]["day"],1)
        self.assertEqual(clock["target_date"],"2030-03-03")
        self.assertEqual(self.module.countdown_string(clock["target_ms"],clock["now_ms"]),"28d 00h 00m 00s")
        self.assertEqual(self.module.live_values(clock,clock["now_ms"])["forecast_days"],28)
        self.assertEqual(self.module.uk_midnight_ms("2030-04-01")-self.module.uk_midnight_ms("2030-03-31"),23*3600000)
        self.assertEqual(self.module.uk_midnight_ms("2030-10-28")-self.module.uk_midnight_ms("2030-10-27"),25*3600000)

    def test_restock_new_price_order_count_and_history(self):
        from decimal import Decimal
        from openpyxl import Workbook
        w=Workbook();sheet=w.active;sheet.title="info"
        sheet.append(["Item","order QTY","Price","QTY","origional cost","Tried","2nd cost","Good"])
        sheet.append(["Legacy flower",10,80,0,80,4,75,"✓"])
        sheet.append(["Empty example",10,60,0,60,2,55,None])
        buf=io.BytesIO();w.save(buf);buf.seek(0)
        r=self.post("/import/workbook",workbook=(buf,"synthetic.xlsx"))
        token=self.preview_token(r)
        self.assertEqual(self.post("/import/confirm",token=token,selected=["0","1"]).status_code,302)
        def get_data():
            with self.module.db() as c: return self.module.dataset(c)
        products=get_data()[0]
        self.assertEqual(next(p for p in products if p["id"]==1)["times_ordered"],4)
        self.assertEqual(self.post("/restock/1",price="95",tag="jar01").status_code,409)
        self.assertEqual(self.post("/correct/1",grams="0").status_code,302)
        self.assertEqual(self.post("/archive/1").status_code,302)
        before=self.read("SELECT * FROM products WHERE id=1")[0]
        self.assertEqual(self.module.save_purchase_baseline(100000,"Synthetic Meds to Date","after"),True)
        html=self.client.get("/?tab=inventory",headers=self.headers).text
        self.assertIn('action="/restock/1"',html)
        self.assertIn("4</b> times ordered",html)
        self.assertEqual(self.post("/restock/1",price="",tag="jar01").status_code,400)
        self.assertEqual(self.post("/restock/1",price="95",tag="jar01",batch="new batch").status_code,302)
        rows=self.read("SELECT * FROM products WHERE restocked_from=1")
        self.assertEqual(len(rows),1);new=rows[0]
        self.assertEqual((new["remaining"],new["price"],new["tag"],new["archived"]),(20,95,"jar01",0))
        self.assertEqual(self.read("SELECT * FROM products WHERE id=1")[0],before)
        self.assertEqual(self.post("/restock/1",price="120",tag="jar01").status_code,302)
        self.assertEqual(len(self.read("SELECT * FROM products WHERE restocked_from=1")),1)
        self.assertEqual(self.scan("jar01").json["remaining"],9.5)
        scan=self.read("SELECT * FROM events WHERE kind='scan'")[0]
        self.assertEqual(scan["cost"],4.75)
        self.assertEqual(scan["price_snapshot"],95)
        with self.module.db() as c:
            data=self.module.dataset(c); history=self.module.historical_purchase_imports(c)
        stats=self.module.summarize(data,purchase_baseline=history[0])
        self.assertEqual(stats["lifetime_purchase_total"],Decimal("1095.00"))
        self.assertEqual(next(p for p in data[0] if p["id"]==new["id"])["times_ordered"],5)
        self.assertEqual(next(p for p in stats["catalog"] if p["name"]=="Legacy flower")["times_ordered"],5)
        html=self.client.get("/",headers=self.headers).text
        self.assertIn("5</b> times ordered",html)
        self.assertIn("£1,095.00",html)
        order_rows=list(csv.DictReader(io.StringIO(self.client.get("/csv/order_counts.csv",headers=self.headers).data.decode("utf-8-sig"))))
        self.assertEqual(next(r for r in order_rows if r["Product"]=="Legacy flower")["Total times ordered"],"5")
        rows=list(csv.DictReader(io.StringIO(self.client.get("/csv/lifetime_purchases.csv",headers=self.headers).data.decode("utf-8-sig"))))
        self.assertEqual(rows[0]["Lifetime medication purchase value GBP"],"1095.00")
        # Existing imported empty catalogue rows can be restocked directly.
        empty=next(p for p in data[0] if p["name"]=="Empty example")
        self.assertEqual(self.post(f"/restock/{empty['id']}",price="50",tag="jar01").status_code,409)
        self.assertEqual(self.post(f"/restock/{empty['id']}",price="50").status_code,302)
        self.assertEqual(self.read("SELECT archived FROM products WHERE id=?",(empty["id"],))[0]["archived"],1)
        self.assertEqual(next(p for p in get_data()[0] if p["restocked_from"]==empty["id"])["times_ordered"],3)
        # Reapplying a baseline must not reset the earlier cutoff.
        self.assertFalse(self.module.save_purchase_baseline(100000,"Synthetic again","after"))
        with self.module.db() as c:
            s=self.module.summarize(self.module.dataset(c),purchase_baseline=self.module.historical_purchase_imports(c)[0])
        self.assertEqual(s["lifetime_purchase_total"],Decimal("1145.00"))

    def test_purchase_baseline_info_label_and_modes(self):
        from openpyxl import Workbook
        from decimal import Decimal
        w=Workbook();info=w.active;info.title="info";info["I12"]="Meds to Date";info["I13"]=1234.56;info["L16"]=5678
        data=w.create_sheet("Data Jan 30");data["A2"]="Jan 30 to date";data["H2"]=99
        buf=io.BytesIO();w.save(buf);buf.seek(0)
        r=self.post("/historical-purchases/preview",workbook=(buf,"synthetic.xlsx"))
        self.assertIn("£1,234.56",r.text)
        self.assertIn("info!I13",r.text)
        token=self.preview_token(r)
        self.assertEqual(self.post("/historical-purchases/confirm",token=token,mode="after").status_code,302)
        self.assertEqual(self.post("/historical-purchases/confirm",token=token,mode="after").status_code,302)
        self.assertEqual(len(self.read("SELECT * FROM historical_purchase_imports")),1)
        def total():
            with self.module.db() as c: return self.module.summarize(self.module.dataset(c),purchase_baseline=self.module.historical_purchase_imports(c)[0])["lifetime_purchase_total"]
        self.assertEqual(total(),Decimal("1234.56"))
        self.assertEqual(self.post("/add",name="New product",price="66.37").status_code,302)
        self.assertEqual(total(),Decimal("1300.93"))
        self.assertEqual(self.post("/historical-purchases/confirm",token=token,mode="after").status_code,302)
        self.assertEqual(total(),Decimal("1300.93"))
        self.assertEqual(self.post("/historical-purchases/preview",total="-1").status_code,400)
        self.assertEqual(self.post("/historical-purchases/confirm",token="bad",mode="all").status_code,400)
        replacement=self.preview_token(self.post("/historical-purchases/preview",total="100"))
        self.assertEqual(self.post("/historical-purchases/confirm",token=replacement,mode="all").status_code,302)
        self.assertEqual(total(),Decimal("246.37"))
        self.assertEqual(len(self.read("SELECT * FROM historical_purchase_imports")),2)

    def test_concurrent_restock_and_tag_conflict(self):
        self.assertEqual(self.post("/correct/1",grams="0").status_code,302)
        self.assertEqual(self.post("/archive/1").status_code,302)
        self.assertEqual(self.post("/add",name="Other strain",tag="jar01",price="60").status_code,302)
        self.assertEqual(self.post("/restock/1",price="65",tag="jar01").status_code,409)
        def worker(_):
            with self.module.app.test_client() as client:
                return client.post("/restock/1",data={"csrf":self.module.CSRF,"price":"65","tag":"jar02"},headers=self.headers).status_code
        with ThreadPoolExecutor(max_workers=4) as pool: results=list(pool.map(worker,range(4)))
        self.assertEqual(results,[302]*4)
        self.assertEqual(len(self.read("SELECT * FROM products WHERE restocked_from=1")),1)
        self.assertEqual(self.read("SELECT COUNT(*) AS n FROM events WHERE kind='registered'")[0]["n"],2)

    def test_empty_container_stays_in_list_and_restock_keeps_tag(self):
        self.assertEqual(self.post("/correct/1",grams="0.5").status_code,302)
        self.assertEqual(self.scan().json["remaining"],0)
        old=self.read("SELECT * FROM products WHERE id=1")[0]
        self.assertEqual((old["remaining"],old["archived"],old["tag"]),(0,0,"jar01"))
        self.assertEqual(self.scan().json["message"],"Container empty")
        overview=self.client.get("/",headers=self.headers).text
        self.assertNotIn('data-stock-id="1"',overview)
        html=self.client.get("/?tab=inventory",headers=self.headers).text
        self.assertIn('id="container-1" data-container-state="empty"',html)
        self.assertIn('id="restock-1"',html)
        self.assertIn('<option value="jar01" selected>',html)
        self.assertNotIn("Archive &amp; release tag",html)
        self.assertNotIn("Archived containers",html)
        self.assertNotIn('action="/archive/',html)
        response=self.post("/restock/1",price="72",tag="jar01")
        self.assertEqual(response.status_code,302)
        new=self.read("SELECT * FROM products WHERE restocked_from=1")[0]
        self.assertEqual(response.location,f'/?tab=overview#container-{new["id"]}')
        self.assertEqual((new["tag"],new["remaining"],new["price"]),("jar01",20,72))
        html=self.client.get("/?tab=inventory",headers=self.headers).text
        self.assertNotIn('id="container-1"',html)
        self.assertNotIn(f'id="container-{new["id"]}"',html)
        overview=self.client.get(response.location,headers=self.headers).text
        self.assertIn(f'data-stock-id="{new["id"]}"',overview)
        self.assertIn('2</b> times ordered',overview)
        self.assertEqual(self.read("SELECT price FROM products WHERE id=1")[0]["price"],80)
        self.assertTrue((self.root/"csv"/"transactions.csv").exists())

    def test_all_previously_archived_empty_visible_and_restock_dropdown(self):
        import re
        self.assertEqual(self.post("/correct/1",grams="0").status_code,302)
        self.assertEqual(self.post("/archive/1").status_code,302)
        self.assertEqual(self.post("/add",name="Legacy flower",tag="jar02",price="70").status_code,302)
        ident=self.read("SELECT id FROM products WHERE tag='jar02'")[0]["id"]
        self.assertEqual(self.post(f"/correct/{ident}",grams="0").status_code,302)
        self.assertEqual(self.post(f"/archive/{ident}").status_code,302)
        self.assertEqual(self.post("/add",name="Unassigned empty",price="60").status_code,302)
        empty=self.read("SELECT id FROM products WHERE name='Unassigned empty'")[0]["id"]
        self.assertEqual(self.post(f"/correct/{empty}",grams="0").status_code,302)
        self.assertEqual(self.post("/add",name="Unassigned stocked",price="65").status_code,302)
        stocked=self.read("SELECT id FROM products WHERE name='Unassigned stocked'")[0]["id"]
        result=self.client.get("/?tab=inventory",headers=self.headers)
        self.assertEqual(result.status_code,200)
        html=result.text
        # Both distinct archived containers are present, despite identical names.
        self.assertIn('id="container-1" data-container-state="empty"',html)
        self.assertIn(f'id="container-{ident}" data-container-state="empty"',html)
        for item in (1,ident,empty):
            form=re.search(r'action="/restock/'+str(item)+r'".*?</form>',html,re.S).group(0)
            self.assertIn('name="tag"',form)
            self.assertIn('<option value="jar01">',form)
            self.assertIn('<option value="jar02">',form)
        self.assertNotIn('action="/assign/',html)
        self.assertNotIn("Assign NFC tags",html)
        settings=self.client.get("/?tab=settings",headers=self.headers).text
        self.assertIn(f'action="/assign/{stocked}"',settings)
        self.assertNotIn("Archived containers",html)
        self.assertNotIn('action="/archive/',html)
        # No migration changes the historical records or their values.
        self.assertEqual(self.read("SELECT COUNT(*) n FROM products")[0]["n"],4)
        # Explicitly assigning a tag restores only the chosen empty container.
        count_before=self.read("SELECT COUNT(*) n FROM products")[0]["n"]
        self.assertEqual(self.post("/assign/1",tag="jar01").status_code,302)
        restored=self.read("SELECT * FROM products WHERE id=1")[0]
        self.assertEqual((restored["archived"],restored["remaining"],restored["tag"],restored["price"]),(0,0,"jar01",80))
        self.assertEqual(self.read("SELECT COUNT(*) n FROM products")[0]["n"],count_before)
        self.assertEqual(self.scan("jar01").json["message"],"Container empty")
        self.assertEqual(self.post(f"/assign/{ident}",tag="jar01").status_code,409)
        self.assertEqual(self.read("SELECT archived FROM products WHERE id=?",(ident,))[0]["archived"],1)
        self.assertEqual(self.post("/restock/1",price="72",tag="jar01").status_code,302)
        self.assertEqual(self.post("/assign/1",tag="jar03").status_code,409)
        html=self.client.get("/?tab=inventory",headers=self.headers).text
        self.assertNotIn('id="container-1"',html)
        self.assertNotIn('action="/assign/1"',html)
        self.assertIn(f'id="container-{ident}" data-container-state="empty"',html)

    def test_cancel_mistaken_container_restores_all_totals_and_csvs(self):
        from decimal import Decimal
        today=self.module.local_today()
        anchor=(today-timedelta(days=1)).isoformat()
        self.module.save_schedule_start(anchor)
        self.module.save_purchase_baseline(100000,"Synthetic baseline","after")
        with self.module.db(True) as c:
            c.execute("INSERT INTO historical_usage_imports(total_grams,source,mode,cutoff_event_id) VALUES('50','Synthetic baseline','after',(SELECT MAX(id) FROM events))")
        def data_stats():
            with self.module.db() as c:
                data=self.module.dataset(c)
                stats=self.module.summarize(data,self.module.historical_imports(c)[0],anchor,self.module.historical_purchase_imports(c)[0])
            return data,stats
        def csvrows(name):
            return list(csv.DictReader(io.StringIO(self.client.get("/csv/"+name,headers=self.headers).data.decode("utf-8-sig"))))
        _,before=data_stats()
        self.assertEqual(self.post("/add",name="Legacy flower",tag="mistaken",price="95").status_code,302)
        ident=self.read("SELECT id FROM products WHERE tag='mistaken'")[0]["id"]
        self.assertIn(f'/cancel-container/{ident}?return_to=overview',self.client.get("/",headers=self.headers).text)
        self.assertEqual(self.scan("mistaken").status_code,200)
        self.assertEqual(self.post(f"/correct/{ident}",grams="0").status_code,302)
        _,wrong=data_stats()
        self.assertEqual(wrong["lifetime_purchase_total"],before["lifetime_purchase_total"]+Decimal("95"))
        self.assertEqual(wrong["lifetime_usage"],before["lifetime_usage"]+Decimal("0.5"))
        self.assertEqual(wrong["reconciliation"],before["reconciliation"]+95)
        self.assertEqual(wrong["total_orders"],before["total_orders"]+1)
        html=self.client.get("/?tab=inventory",headers=self.headers).text
        self.assertIn(f'/cancel-container/{ident}?return_to=inventory',html)
        preview=self.client.get(f"/cancel-container/{ident}?return_to=inventory",headers=self.headers)
        self.assertEqual(preview.status_code,200);self.assertIn("Confirm undo added container",preview.text)
        self.assertEqual(self.read("SELECT cancelled FROM products WHERE id=?",(ident,))[0]["cancelled"],0)
        self.assertEqual(self.post(f"/cancel-container/{ident}").status_code,400)
        self.assertEqual(self.client.post(f"/cancel-container/{ident}",data={"confirm":"yes"},headers=self.headers).status_code,403)
        self.assertEqual(self.post(f"/cancel-container/{ident}",confirm="yes",reason="Added in error").status_code,302)
        data,after=data_stats()
        for field in ("remaining","value","lifetime_purchase_total","new_purchase_total","lifetime_usage","lifetime_app_usage","all_use","all_cost","cycle_use","cycle_cost","daily_cost","average","total_orders","purchase_count","container_count","ledger_value","reconciliation","all_remaining_value","flower","monthly","annual","daily","catalog","schedule_reports","finance_bars"):
            self.assertEqual(after[field],before[field],field)
        self.assertNotIn(ident,[p["id"] for p in data[0]])
        self.assertNotIn(f'id="container-{ident}"',self.client.get("/?tab=inventory",headers=self.headers).text)
        cancelled=self.read("SELECT * FROM products WHERE id=?",(ident,))[0]
        self.assertEqual((cancelled["cancelled"],cancelled["tag"],cancelled["price"],cancelled["remaining"]),(1,None,95,0))
        self.assertEqual(self.scan("mistaken").status_code,404)
        for path in ("correct","assign","restock","edit"):
            self.assertEqual(self.post(f"/{path}/{ident}",name="Changed",grams="10",price="80",tag="newtag").status_code,404,path)
        for name in ("purchases.csv","inventory.csv"):
            self.assertNotIn(str(ident),[r["Container ID"] for r in csvrows(name)])
        audit=[r for r in csvrows("transactions.csv") if r["Container ID"]==str(ident)]
        self.assertTrue(audit)
        self.assertTrue(all(r["Cancelled container"]=="Yes" and float(r["Change grams (signed)"])==0 and float(r["Recorded usage cost GBP (signed)"])==0 for r in audit))
        original=next(r for r in audit if r["Event type"]=="scan")
        self.assertEqual(original["Original usage cost GBP (audit only)"],"4.75")
        self.assertEqual(float(original["Original change grams (audit only)"]),-.5)
        self.assertEqual(len([r for r in audit if r["Event type"]=="container_cancelled"]),1)
        self.assertEqual(self.post(f"/cancel-container/{ident}",confirm="yes").status_code,302)
        self.assertEqual(len(self.read("SELECT id FROM events WHERE product=? AND kind='container_cancelled'",(ident,))),1)
        self.assertEqual(self.post("/add",name="Real new purchase",tag="mistaken",price="60").status_code,302)
        # The tag can be reused, but only once the ten-second scan cooldown expires.
        self.assertEqual(self.scan("mistaken").status_code,409)
        with self.module.db(True) as c:
            c.execute("UPDATE events SET time=datetime('now','-11 seconds') WHERE product=? AND kind='scan'",(ident,))
        self.assertEqual(self.scan("mistaken").status_code,200)

    def test_cancel_stocked_restock_allows_real_restock_and_preserves_source(self):
        self.assertEqual(self.post("/correct/1",grams="0").status_code,302)
        self.assertEqual(self.post("/restock/1",price="95",tag="jar01").status_code,302)
        old=self.read("SELECT * FROM products WHERE id=1")[0]
        ident=self.read("SELECT id FROM products WHERE restocked_from=1")[0]["id"]
        self.assertEqual(self.post("/cancel-container/1",confirm="yes").status_code,409)
        self.assertEqual(self.post(f"/cancel-container/{ident}",confirm="yes",return_to="overview").status_code,302)
        self.assertEqual(self.read("SELECT * FROM products WHERE id=1")[0],old)
        html=self.client.get("/?tab=inventory",headers=self.headers).text
        self.assertIn('id="container-1" data-container-state="empty"',html)
        self.assertIn('action="/restock/1"',html)
        self.assertNotIn(f'id="container-{ident}"',html)
        self.assertEqual(self.post("/restock/1",price="70",tag="jar01").status_code,302)
        self.assertEqual(self.post("/restock/1",price="90",tag="jar01").status_code,302)
        self.module.migrate()
        rows=self.read("SELECT * FROM products WHERE restocked_from=1 ORDER BY id")
        self.assertEqual([(r["price"],r["cancelled"]) for r in rows],[(95,1),(70,0)])
        self.assertEqual(self.scan("jar01").status_code,200)
        with self.module.db() as c:
            data=self.module.dataset(c)
        summary=self.module.summarize(data)
        self.assertEqual(summary["total_orders"],2)
        self.assertEqual(summary["flower"],150)
        self.assertEqual(summary["remaining"],9.5)

    def test_tag_reset_retains_pool_stock_history_and_totals(self):
        self.assertEqual(self.post("/add",name="Empty jar",tag="jar02",price="60").status_code,302)
        empty=self.read("SELECT id FROM products WHERE tag='jar02'")[0]["id"]
        self.assertEqual(self.post(f"/correct/{empty}",grams="0").status_code,302)
        self.assertEqual(self.post("/add",name="Archived jar",tag="jar10",price="70").status_code,302)
        archived=self.read("SELECT id FROM products WHERE tag='jar10'")[0]["id"]
        self.assertEqual(self.post(f"/correct/{archived}",grams="0").status_code,302)
        self.assertEqual(self.post(f"/archive/{archived}").status_code,302)
        with self.module.db() as c:
            before=self.module.summarize(self.module.dataset(c))
            original_scans=[dict(e) for e in c.execute("SELECT * FROM events WHERE delta=-1")]
        settings=self.client.get("/?tab=settings",headers=self.headers).text
        self.assertIn("Clear all NFC assignments",settings)
        self.assertEqual(self.post("/tags/reset").status_code,400)
        self.assertEqual(self.client.post("/tags/reset",data={"confirm":"yes"},headers=self.headers).status_code,403)
        self.assertEqual(self.post("/tags/reset",confirm="yes").status_code,302)
        self.assertFalse(self.read("SELECT id FROM products WHERE archived=0 AND tag IS NOT NULL"))
        self.assertEqual(self.scan("jar01").status_code,404)
        self.assertEqual(self.read("SELECT original_tag FROM products WHERE id=1")[0]["original_tag"],"jar01")
        with self.module.db() as c:
            after=self.module.summarize(self.module.dataset(c))
            pool=self.module.tag_pool(c)
        for key in ("remaining","value","flower","lifetime_purchase_total","lifetime_usage","total_orders","all_use","all_cost","cycle_use","cycle_cost","ledger_value","reconciliation"):
            self.assertEqual(before[key],after[key],key)
        self.assertEqual(original_scans,self.read("SELECT * FROM events WHERE delta=-1"))
        self.assertEqual([t["tag"] for t in pool],["jar01","jar02","jar10"])
        self.assertTrue(all(not t["owner"] for t in pool))
        html=self.client.get("/?tab=inventory",headers=self.headers).text
        self.assertIn('<option value="jar01">',html)
        self.assertIn('<option value="jar02">',html)
        self.assertIn('<option value="jar10">',html)
        self.assertNotIn('<option value="jar02" selected>',html)
        self.assertNotIn("Assign NFC tags",html)
        self.assertEqual(self.post("/tags/reset",confirm="yes").status_code,302)
        self.assertEqual(len(self.read("SELECT * FROM events WHERE kind='tag_released'")),2)
        # Set up a jar still in stock without making a purchase.
        self.assertEqual(self.post("/assign/1",tag="jar01",return_to="settings").status_code,302)
        self.assertEqual(self.read("SELECT remaining FROM products WHERE id=1")[0]["remaining"],19)
        self.assertEqual(self.post(f"/restock/{empty}",price="75",tag="jar01").status_code,409)
        self.assertEqual(self.post(f"/restock/{empty}",price="75",tag="jar10").status_code,302)
        self.assertEqual(self.scan("jar10").json["remaining"],9.5)
        # Restart/migrate must not clear the newly assigned tags.
        self.module.migrate()
        self.assertEqual(self.read("SELECT tag FROM products WHERE id=1")[0]["tag"],"jar01")
        self.assertEqual(self.read("SELECT tag FROM products WHERE restocked_from=?",(empty,))[0]["tag"],"jar10")

    def test_simplified_tag_choices_and_no_net_stock_reduction_in_ui(self):
        import re
        self.post("/correct/1",grams="0")
        self.post("/add",name="Other empty",tag="jar02",price="60")
        other=self.read("SELECT id FROM products WHERE name='Other empty'")[0]["id"]
        self.post(f"/correct/{other}",grams="0")
        self.post("/add",name="Busy tag",tag="jar03",price="60")
        self.post("/add",name="Unassigned stocked",price="80")
        current=self.read("SELECT id FROM products WHERE name='Unassigned stocked'")[0]["id"]
        before=self.read("SELECT * FROM products ORDER BY id")
        for path in ("/?tab=inventory","/?tab=settings"):
            page=self.client.get(path).text
            tag_choices=re.findall(r'<select name="tag".*?</select>',page,re.S)
            self.assertTrue(tag_choices,path)
            for dropdown in tag_choices:
                options=re.findall(r'<option value="([^"]+)"[^>]*>([^<]*)</option>',dropdown)
                self.assertEqual(options,[("jar01","jar01"),("jar02","jar02")],path)
            self.assertNotIn("— reusable (",page)
        for path in ("/?tab=inventory",f"/?tab=container&ident={current}","/?tab=finance"):
            page=self.client.get(path).text.lower()
            self.assertNotIn("net stock reduction",page,path)
            self.assertNotIn("net reduction",page,path)
        csvdata=self.client.get("/csv/inventory.csv").data.decode("utf-8-sig")
        self.assertIn("Net stock reduction grams",csvdata)
        self.assertIn("Net stock reduction value GBP",csvdata)
        self.assertEqual(self.read("SELECT * FROM products ORDER BY id"),before)

    def test_reassign_empty_tag_from_dropdown_without_affecting_purchases(self):
        self.assertEqual(self.post("/correct/1",grams="0").status_code,302)
        self.assertEqual(self.post("/add",name="Another jar",new_tag="jar02",price="60").status_code,302)
        other=self.read("SELECT id FROM products WHERE tag='jar02'")[0]["id"]
        self.assertEqual(self.post(f"/correct/{other}",grams="0").status_code,302)
        self.assertEqual(self.post("/add",name="Stocked jar",tag="jar03",price="70").status_code,302)
        html=self.client.get("/?tab=inventory",headers=self.headers).text
        self.assertIn('<option value="jar01" selected>',html)
        self.assertIn('<option value="jar02">jar02</option>',html)
        self.assertIn('<option value="jar01" selected>jar01</option>',html)
        self.assertNotIn("— reusable (",html)
        self.assertNotIn('<option value="jar03">',html)
        self.assertEqual(self.post("/restock/1",price="75",tag="jar02",new_tag="jar04").status_code,400)
        self.assertEqual(self.post("/restock/1",price="75",tag="jar03").status_code,409)
        self.assertEqual(self.post("/restock/1",price="75",tag="jar02").status_code,302)
        previous=self.read("SELECT * FROM products WHERE id=?",(other,))[0]
        self.assertEqual((previous["remaining"],previous["tag"],previous["original_tag"],previous["price"]),(0,None,"jar02",60))
        self.assertEqual(self.read("SELECT tag FROM products WHERE restocked_from=1")[0]["tag"],"jar02")
        self.assertEqual(self.scan("jar02").json["remaining"],9.5)
        self.assertEqual(self.scan("jar01").status_code,404)
        # The original source tag stays known and is available on the next real purchase.
        self.assertEqual(self.post(f"/restock/{other}",price="65",tag="jar01").status_code,302)
        self.assertEqual(self.scan("jar01").json["remaining"],9.5)
        with self.module.db() as c:
            stats=self.module.summarize(self.module.dataset(c))
        self.assertEqual(stats["total_orders"],5)
        self.assertEqual(stats["flower"],350)
        self.assertEqual(stats["remaining"],29)
        self.assertEqual(self.read("SELECT * FROM events WHERE product=? AND kind='tag_released'",(other,))[0]["tag_snapshot"],"jar02")

    def test_product_index_and_removed_catalogue(self):
        import re
        # Only empty containers appear in the restock index, even for a stocked strain.
        self.assertEqual(self.post("/add",name="legacy flower",price="60").status_code,302)
        ident=self.read("SELECT id FROM products WHERE name='legacy flower'")[0]["id"]
        self.assertEqual(self.post(f"/correct/{ident}",grams="0").status_code,302)
        self.assertEqual(self.post("/add",name="Apple flower",price="65").status_code,302)
        self.assertEqual(self.post("/add",name="Zebra flower",price="66").status_code,302)
        for name in ("Apple flower","Zebra flower"):
            empty=self.read("SELECT id FROM products WHERE name=?",(name,))[0]["id"]
            self.assertEqual(self.post(f"/correct/{empty}",grams="0").status_code,302)
        # Provide a real workbook reference without changing any stock or order logic.
        import json
        with self.module.db(True) as c:
            c.execute("UPDATE products SET workbook_ref=? WHERE id=1",(json.dumps(dict(row=2,tried=7,order_qty=10,current_price=80,raw_remaining=9.5,original_cost=80,repeat_cost=70,good="yes",valuation_basis="Reference")),))
        html=self.client.get("/?tab=inventory",headers=self.headers).text
        self.assertNotIn("Original spreadsheet information",html)
        self.assertNotIn("Product catalogue",html)
        self.assertIn('id="product-search"',html)
        self.assertLess(html.index('id="product-index"'),html.index(f'id="container-{ident}"'))
        self.assertNotIn('id="container-1"',html)
        self.assertLess(html.index('id="new"'),html.index('Import your Excel stock list'))
        index=re.search(r'<div class="product-links".*?</div>',html,re.S).group(0)
        self.assertEqual(re.findall(r'data-product-name="([^"]+)"',index),["Apple flower","legacy flower","Zebra flower"])
        self.assertIn(f'data-product-name="legacy flower" href="#container-{ident}"',index)
        self.assertNotIn('href="#container-1"',index)
        for target in re.findall(r'href="#(container-\d+)"',index):
            self.assertIn(f'id="{target}"',html)
        self.assertIn("8</b> times ordered",html)
        response=self.client.get("/?tab=catalogue",headers=self.headers)
        self.assertEqual(response.status_code,302)
        self.assertTrue(response.location.endswith("tab=inventory"))
        self.assertEqual(self.client.get("/csv/workbook_reference.csv",headers=self.headers).status_code,200)
        self.assertEqual(self.client.get("/csv/order_counts.csv",headers=self.headers).status_code,200)

    def test_cycle_finance_breakdown_and_overview_summary_tiles(self):
        from decimal import Decimal
        today=self.module.local_today()
        delivery=today-timedelta(days=5)
        anchor=(delivery-timedelta(days=1)).isoformat()
        self.module.save_schedule_start(anchor)
        def add(name,price,date):
            self.assertEqual(self.post("/add",name=name,price=price,purchased=date.isoformat()).status_code,302)
            return self.read("SELECT id FROM products WHERE name=?",(name,))[0]["id"]
        first=add("Delivery day flower","65.50",delivery)
        second=add("Today's flower","84.25",today)
        add("Earlier purchase","90",delivery-timedelta(days=1))
        add("Future purchase","100",today+timedelta(days=1))
        opening=add("Imported opening stock","70",delivery)
        mistaken=add("Cancelled entry","88",today)
        with self.module.db(True) as c:
            c.execute("UPDATE products SET import_opening=1,purchased=NULL WHERE id=?",(opening,))
        self.assertEqual(self.post(f"/cancel-container/{mistaken}",confirm="yes").status_code,302)
        # Empty/archived genuine purchases must still count in expenditure.
        self.assertEqual(self.post(f"/correct/{first}",grams="0").status_code,302)
        self.assertEqual(self.post(f"/archive/{first}").status_code,302)
        for day,detail,amount in ((delivery,"Consultation fee","49.99"),(today,"Vaporizer accessory","20.01"),(delivery-timedelta(days=1),"Old expense","33"),(today+timedelta(days=1),"Future expense","55")):
            self.assertEqual(self.post("/expense",date=day.isoformat(),category="Other",description=detail,amount=amount).status_code,302)
        with self.module.db() as c:
            summary=self.module.summarize(self.module.dataset(c),schedule=anchor)
        cycle=summary["cycle"]
        self.assertEqual([p["id"] for p in cycle["purchase_items"]],[first,second])
        self.assertEqual([x["description"] for x in cycle["expense_items"]],["Consultation fee","Vaporizer accessory"])
        self.assertAlmostEqual(cycle["purchase_cost"],149.75)
        self.assertAlmostEqual(cycle["expenses"],70)
        self.assertAlmostEqual(cycle["total_spend"],219.75)
        html=self.client.get("/?tab=finance",headers=self.headers).text
        self.assertIn('href="#cycle-medication-purchases"',html)
        self.assertNotIn("This cycle total spend",html)
        self.assertNotIn('action="/expense"',html)
        import re
        breakdown=re.search(r'id="live-cycle-spending-breakdown".*?</section>',html,re.S).group(0)
        for label in ("Delivery day flower","Today's flower","£149.75"):
            self.assertIn(label.replace("'","&#39;"),breakdown)
        for label in ("Earlier purchase","Future purchase","Imported opening stock","Cancelled entry","Old expense","Future expense","Consultation fee","Vaporizer accessory","£219.75"):
            self.assertNotIn('<td>'+label,breakdown)
        csvdata=self.client.get("/csv/current_cycle_spending.csv",headers=self.headers)
        self.assertEqual(csvdata.status_code,200)
        rows=list(csv.DictReader(io.StringIO(csvdata.data.decode("utf-8-sig"))))
        self.assertEqual(len(rows),4)
        self.assertEqual(sum(Decimal(r["Amount GBP"]) for r in rows),Decimal("219.75"))
        self.assertEqual(sum(Decimal(r["Amount GBP"]) for r in rows if r["Type"]=="Medication purchase"),Decimal("149.75"))
        self.assertTrue((self.root/"csv"/"current_cycle_spending.csv").exists())
        purchases=self.client.get("/csv/current_cycle_purchases.csv",headers=self.headers)
        self.assertEqual(purchases.status_code,200)
        purchase_rows=list(csv.DictReader(io.StringIO(purchases.data.decode("utf-8-sig"))))
        self.assertEqual(len(purchase_rows),2)
        self.assertEqual(sum(Decimal(r["Amount GBP"]) for r in purchase_rows),Decimal("149.75"))
        self.assertEqual(self.read("SELECT COUNT(*) n FROM expenses")[0]["n"],4)
        self.assertIn("Previous expense records",html)
        overview=self.client.get("/",headers=self.headers).text
        hero=overview.split('id="live-overview-hero"',1)[1].split('<section class="panel" id="stocked-containers"',1)[0]
        for label in ("Stock at next delivery","Daily recorded average","Daily recorded cost","Cycle usage value","Recorded today","Used this cycle",'data-live-value="average"','data-live-value="projected"'):
            self.assertIn(label,hero)
        self.assertNotIn("Remaining stock value",hero)
        self.assertIn("Current remaining stock value",html)
        self.assertNotIn("Cycle purchases",hero)
        self.assertNotIn("?tab=finance#cycle-medication-purchases",hero)
        self.assertNotIn("Cycle total spend",hero)
        self.assertNotIn("£219.75",hero)

    def test_kiosk_shows_every_stocked_jar_including_more_than_six(self):
        for i in range(12):
            self.assertEqual(self.post("/add",name=f"Test flower {i:02}",price="60",tag=f"test{i:02}").status_code,302)
        empty=self.read("SELECT id FROM products WHERE name='Test flower 00'")[0]["id"]
        archived=self.read("SELECT id FROM products WHERE name='Test flower 01'")[0]["id"]
        cancelled=self.read("SELECT id FROM products WHERE name='Test flower 02'")[0]["id"]
        self.post(f"/correct/{empty}",grams="0")
        self.post(f"/correct/{archived}",grams="0")
        self.post(f"/archive/{archived}")
        self.post(f"/cancel-container/{cancelled}",confirm="yes")
        low=self.read("SELECT id FROM products WHERE name='Test flower 03'")[0]["id"]
        self.post(f"/correct/{low}",grams="0.5")
        expected={"Legacy flower",*(f"Test flower {i:02}" for i in range(3,12))}
        status=self.client.get("/kiosk/status").json
        self.assertEqual(status["stock_count"],10)
        self.assertEqual(len(status["jars"]),10)
        self.assertEqual({j["name"] for j in status["jars"]},expected)
        self.assertEqual(status["more_jars"],0)
        self.assertEqual(status["jars"][0]["remaining"],0.5)
        self.assertEqual(sum(j["remaining"] for j in status["jars"]),status["remaining"])
        self.assertTrue(all(set(j)=={"name","remaining","capacity"} for j in status["jars"]))
        html=self.client.get("/kiosk").text
        self.assertEqual(html.count('class="jar-row'),10)
        self.assertIn('class="jar-row low"',html)
        self.assertLess(html.index('id="jar-list"'),html.index('id="delivery-days"'))
        self.assertNotIn("additional stocked jars",html)
        for name in expected: self.assertIn(name,html)
        self.assertEqual(self.scan("test03").json["remaining"],0)
        fresh=self.client.get("/kiosk/status").json
        self.assertEqual(fresh["stock_count"],9)
        self.assertNotIn("Test flower 03",{j["name"] for j in fresh["jars"]})
        self.assertEqual(self.post(f"/restock/{low}",price="62",tag="test03").status_code,302)
        self.assertEqual(self.client.get("/kiosk/status").json["stock_count"],10)
        self.assertNotIn("jars",self.client.get("/kiosk/status?summary=1").json)

    def test_kiosk_private_read_only_link_and_summary(self):
        from datetime import timedelta
        self.module.save_schedule_start((self.module.local_today()-timedelta(days=3)).isoformat())
        self.assertEqual(self.client.get('/kiosk').status_code,200)
        self.assertEqual(self.client.get('/kiosk/not-a-valid-key').status_code,404)
        self.assertEqual(self.client.get('/kiosk',headers=self.headers).status_code,200)
        with self.client.get('/static/kiosk.css') as response: self.assertEqual(response.status_code,200)
        with self.client.get('/static/kiosk.js') as response: self.assertEqual(response.status_code,200)
        with self.client.get('/static/app.js') as response: self.assertEqual(response.status_code,200)
        self.assertEqual(self.post('/kiosk/settings',action='enable').status_code,302)
        key=self.read("SELECT value FROM settings WHERE key='kiosk_read_key'")[0]['value']
        self.assertGreaterEqual(len(key),40)
        page=self.client.get('/kiosk/'+key)
        self.assertEqual(page.status_code,200)
        self.assertIn('Legacy flower',page.text)
        self.assertIn('Daily recorded average',page.text)
        self.assertIn('Stock at next delivery',page.text)
        self.assertIn('Cycle usage value',page.text)
        self.assertNotIn('Cycle purchases',page.text)
        self.assertIn('X-Frame-Options',page.headers)
        self.assertIn('no-store',page.headers['Cache-Control'])
        self.assertNotIn(self.module.CSRF,page.text)
        self.assertNotIn('jar01',page.text)
        self.assertNotIn('scan-test',page.text)
        self.assertNotIn('<form',page.text)
        status=self.client.get('/kiosk/'+key+'/status').json
        self.assertEqual((status['remaining'],status['stock_count'],status['cycle_day']),(9.5,1,3))
        self.assertEqual(status['jars'][0]['name'],'Legacy flower')
        self.assertIn('average',status)
        self.assertIn('projected',status)
        self.assertIn('cycle_usage_value',status)
        self.assertGreaterEqual(status['average'],0)
        if status['projected'] is not None:
            self.assertGreaterEqual(status['projected'],0)
        self.assertEqual(self.scan().status_code,200)
        self.assertEqual(self.client.get('/kiosk/'+key+'/status').json['remaining'],9)
        privacy=self.client.get('/kiosk/'+key+'?summary=1')
        self.assertEqual(privacy.status_code,200)
        self.assertNotIn('Legacy flower',privacy.text)
        private_data=self.client.get('/kiosk/'+key+'/status?summary=1').json
        for field in ('jars','daily_cost','stock_value','cycle_purchases','cycle_usage_value'):
            self.assertNotIn(field,private_data)
        self.assertEqual(private_data['remaining'],9)
        # Neither the ordinary dashboard nor its backups need a kiosk key now.
        self.assertEqual(self.client.get('/?key='+key).status_code,200)
        self.assertEqual(self.client.get('/backup?key='+key).status_code,200)
        self.assertEqual(self.client.post('/use/1',data={'key':key}).status_code,403)
        self.assertEqual(self.client.post('/scan',headers={'X-Scan-Key':key},json={'tag':'jar01'}).status_code,403)
        self.assertEqual(self.client.post('/kiosk/settings',data={'action':'disable','key':key}).status_code,403)
        self.assertEqual(self.post('/kiosk/settings',action='rotate').status_code,302)
        newkey=self.read("SELECT value FROM settings WHERE key='kiosk_read_key'")[0]['value']
        self.assertNotEqual(newkey,key)
        self.assertEqual(self.client.get('/kiosk/'+key+'/status').status_code,404)
        self.assertEqual(self.client.get('/kiosk/'+newkey).status_code,200)
        self.assertEqual(self.post('/kiosk/settings',action='disable').status_code,302)
        self.assertEqual(self.client.get('/kiosk/'+newkey).status_code,404)
        self.assertEqual(self.client.get('/kiosk',headers=self.headers).status_code,200)

    def test_dating_imported_container_reports_purchase_without_new_order(self):
        from decimal import Decimal
        from openpyxl import Workbook
        today=self.module.local_today()
        delivery=today-timedelta(days=5)
        anchor=(delivery-timedelta(days=29)).isoformat()
        self.module.save_schedule_start(anchor)
        workbook=Workbook(); sheet=workbook.active; sheet.title="Info"
        sheet.append(["Item","order QTY","Price","QTY","origional cost","Tried","2nd cost","Good"])
        sheet.append(["Imported example",10,72.50,6,72.50,4,70,"yes"])
        sheet.append(["Undated example",10,90,3,90,2,70,"yes"])
        buf=io.BytesIO(); workbook.save(buf); buf.seek(0)
        preview=self.post("/import/workbook",workbook=(buf,"synthetic.xlsx"))
        self.assertEqual(self.post("/import/confirm",token=self.preview_token(preview),selected=["0","1"]).status_code,302)
        ident=self.read("SELECT id FROM products WHERE name='Imported example'")[0]["id"]
        undated=self.read("SELECT id FROM products WHERE name='Undated example'")[0]["id"]
        self.assertEqual(self.post(f"/assign/{ident}",tag="jar02",return_to="settings").status_code,302)
        self.assertEqual(self.module.save_purchase_baseline(100000,"Synthetic opening value","after"),True)
        def summary():
            with self.module.db() as c:
                history=self.module.historical_purchase_imports(c)
                return self.module.summarize(self.module.dataset(c),schedule=anchor,purchase_baseline=history[0])
        def csv_rows(name):
            r=self.client.get("/csv/"+name)
            self.assertEqual(r.status_code,200)
            return list(csv.DictReader(io.StringIO(r.data.decode("utf-8-sig"))))
        before=summary()
        self.assertEqual(before["cycle"]["purchase_cost"],0)
        self.assertEqual(before["lifetime_purchase_total"],Decimal("1000"))
        self.assertEqual(self.read("SELECT import_opening,purchased,remaining FROM products WHERE id=?",(ident,))[0],
                         {"import_opening":1,"purchased":None,"remaining":12})
        # Same request sent by Edit details on a stocked imported container.
        r=self.post(f"/edit/{ident}",name="Imported example",price="72.50",purchased=delivery.isoformat(),return_to="container")
        self.assertEqual(r.status_code,302)
        self.assertEqual(r.location,f"/?tab=container&ident={ident}")
        after=summary()
        self.assertEqual(after["cycle"]["purchase_cost"],72.5)
        self.assertEqual(after["cycle"]["ordered"],10)
        self.assertEqual([p["id"] for p in after["cycle"]["purchase_items"]],[ident])
        self.assertTrue(after["cycle"]["purchase_items"][0]["import_opening"])
        for field in ("remaining","value","lifetime_purchase_total","new_purchase_total","lifetime_usage","cycle_use","cycle_cost","total_orders","purchase_count","flower","ledger_value"):
            self.assertEqual(before[field],after[field],field)
        self.assertEqual(after["monthly"][delivery.strftime("%Y-%m")]["purchase"],72.5)
        self.assertEqual(after["annual"][str(delivery.year)]["purchased_g"],10)
        self.assertEqual(self.client.get("/kiosk/status").json["cycle_purchases"],72.5)
        detail=self.client.get(r.location).text
        self.assertIn("This cycle",detail)
        self.assertIn(delivery.strftime("%d %b %Y"),detail)
        finance=self.client.get("/?tab=finance").text
        self.assertIn(f'data-purchase-id="{ident}"',finance)
        self.assertIn("Dated spreadsheet purchase",finance)
        self.assertNotIn(f'data-purchase-id="{undated}"',finance)
        self.assertIn("£72.50",finance)
        purchase_rows=csv_rows("current_cycle_purchases.csv")
        self.assertEqual(len(purchase_rows),1)
        self.assertEqual((purchase_rows[0]["Purchased grams"],purchase_rows[0]["Amount GBP"],purchase_rows[0]["Purchase source"]),("10.0","72.50","Spreadsheet (dated)"))
        self.assertEqual(next(row["Purchase source"] for row in csv_rows("purchases.csv") if row["Container ID"]==str(ident)),"Spreadsheet (dated)")
        self.assertEqual(csv_rows("current_cycle_spending.csv")[0]["Amount GBP"],"72.50")
        self.assertEqual(self.read("SELECT COUNT(*) AS n FROM events WHERE product=? AND kind='registered'",(ident,))[0]["n"],0)
        self.assertEqual(self.read("SELECT import_opening,tag,remaining FROM products WHERE id=?",(ident,))[0],{"import_opening":1,"tag":"jar02","remaining":12})
        # Changing a date moves the very same purchase between cycles, never creates a duplicate.
        self.assertEqual(self.client.get(f"/purchase-date/{ident}").status_code,200)
        prior=delivery-timedelta(days=1)
        self.assertEqual(self.post(f"/purchase-date/{ident}",purchased=prior.isoformat()).status_code,302)
        moved=summary()
        self.assertEqual(moved["cycle"]["purchase_cost"],0)
        self.assertEqual([cycle["purchase_cost"] for cycle in moved["recorded_cycles"]],[72.5,0])
        self.assertEqual(self.post(f"/purchase-date/{ident}",purchased="").status_code,302)
        self.assertEqual(summary()["cycle"]["purchase_cost"],0)
        self.assertFalse(any(row["Container ID"]==str(ident) for row in csv_rows("purchases.csv")))
        self.assertEqual(self.post(f"/purchase-date/{ident}",purchased=(today+timedelta(days=1)).isoformat()).status_code,400)
        for _ in range(2):
            self.assertEqual(self.post(f"/purchase-date/{ident}",purchased=delivery.isoformat()).status_code,302)
        self.assertEqual(summary()["cycle"]["purchase_cost"],72.5)
        self.assertEqual(len(csv_rows("current_cycle_purchases.csv")),1)
        self.assertEqual(summary()["total_orders"],before["total_orders"])
        # A genuine later restock remains a separate purchase and only then increments lifetime/order count.
        self.post(f"/correct/{ident}",grams="0")
        self.assertEqual(self.post(f"/restock/{ident}",price="80",tag="jar02",purchased=today.isoformat()).status_code,302)
        replenished=summary()
        self.assertEqual(replenished["cycle"]["purchase_cost"],152.5)
        self.assertEqual(replenished["cycle"]["ordered"],20)
        self.assertEqual(replenished["lifetime_purchase_total"],Decimal("1080"))
        self.assertEqual(replenished["total_orders"],before["total_orders"]+1)
        self.assertEqual(len(csv_rows("current_cycle_purchases.csv")),2)

    def test_correct_purchase_date_recalculates_cycle_only(self):
        today=self.module.local_today()
        delivery=today-timedelta(days=4)
        anchor=(delivery-timedelta(days=1)).isoformat()
        self.module.save_schedule_start(anchor)
        self.assertEqual(self.post("/add",name="Older flower",tag="jar02",price="80",purchased=today.isoformat()).status_code,302)
        ident=self.read("SELECT id FROM products WHERE tag='jar02'")[0]["id"]
        self.assertEqual(self.scan("jar02").status_code,200)
        self.assertEqual(self.client.get(f"/purchase-date/{ident}").status_code,200)
        self.assertIn("Correct purchase date",self.client.get(f"/purchase-date/{ident}",headers=self.headers).text)
        def summary():
            with self.module.db() as c: return self.module.summarize(self.module.dataset(c),schedule=anchor)
        before=summary()
        self.assertEqual(before["cycle"]["purchase_cost"],80)
        self.assertEqual(self.post(f"/purchase-date/{ident}",purchased=(today+timedelta(days=1)).isoformat()).status_code,400)
        self.assertEqual(self.post(f"/purchase-date/{ident}",purchased=(delivery-timedelta(days=1)).isoformat()).status_code,302)
        after=summary()
        self.assertEqual(after["cycle"]["purchase_cost"],0)
        for field in ("remaining","value","lifetime_purchase_total","lifetime_usage","cycle_use","cycle_cost","total_orders","flower"):
            self.assertEqual(before[field],after[field],field)
        self.assertEqual(self.post(f"/purchase-date/{ident}",purchased="").status_code,302)
        self.assertIsNone(self.read("SELECT purchased FROM products WHERE id=?",(ident,))[0]["purchased"])
        self.assertEqual(summary()["cycle"]["purchase_cost"],0)
        self.assertEqual(len(self.read("SELECT id FROM events WHERE product=? AND kind='metadata'",(ident,))),2)
        self.assertEqual(self.post(f"/purchase-date/{ident}",purchased=delivery.isoformat()).status_code,302)
        self.assertEqual(summary()["cycle"]["purchase_cost"],80)

if __name__=="__main__": unittest.main()
