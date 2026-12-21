import os, sqlite3, hmac, csv, io, math, datetime, tempfile
from flask import Flask, request, redirect, render_template_string, jsonify, Response, abort
app=Flask(__name__)
DB='/data/tracker.db'; KEY=os.environ['SCAN_KEY']; PASSWORD=os.environ['ADMIN_PASSWORD']
def db():
 c=sqlite3.connect(DB,timeout=15); c.row_factory=sqlite3.Row; return c
with db() as c:
 c.executescript('CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY,tag TEXT UNIQUE,name TEXT,remaining INTEGER,price REAL); CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,product INTEGER,delta INTEGER,time TEXT DEFAULT CURRENT_TIMESTAMP,undone INTEGER DEFAULT 0); CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);')
 c.execute('BEGIN IMMEDIATE')
 for table,col,definition in [('products','archived','INTEGER DEFAULT 0'),('events','kind',"TEXT DEFAULT 'legacy'"),('events','cost','REAL')]:
  if col not in [r['name'] for r in c.execute('PRAGMA table_info('+table+')')]: c.execute(f'ALTER TABLE {table} ADD COLUMN {col} {definition}')
def snapshot(path):
 with db() as src, sqlite3.connect(path) as dest: src.backup(dest)
def daily_backup():
 folder='/data/backups'; os.makedirs(folder,exist_ok=True); day=datetime.date.today().isoformat(); path=f'{folder}/{day}.db'
 if not os.path.exists(path):
  fd,tmp=tempfile.mkstemp(dir=folder); os.close(fd)
  try: snapshot(tmp); os.replace(tmp,path)
  finally:
   if os.path.exists(tmp): os.unlink(tmp)
  for old in sorted(x for x in os.listdir(folder) if x.endswith('.db'))[:-30]: os.unlink(os.path.join(folder,old))
@app.before_request
def auth():
 if request.endpoint=='scan':
  if not hmac.compare_digest(request.headers.get('X-Scan-Key',''),KEY): abort(403)
 else:
  a=request.authorization
  if not a or a.username!='admin' or not hmac.compare_digest(a.password or '',PASSWORD): return Response('Login required',401,{'WWW-Authenticate':'Basic realm="Tracker"'})
  if request.method=='POST' and not hmac.compare_digest(request.form.get('csrf',''),KEY): abort(403)
 try: daily_backup()
 except Exception: app.logger.exception('Backup failed')
PAGE='''<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>NFC Inventory</title><style>
:root{color-scheme:dark;--bg:#10141c;--panel:#1b2330;--ink:#e8eef7;--muted:#a7b4c8;--accent:#79e0b5}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px system-ui}main{max-width:1100px;margin:auto;padding:24px}header,nav,.line{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}h1{font-size:30px;margin:0}h2{font-size:19px}small,p{color:var(--muted)}a{color:var(--accent)}nav{justify-content:flex-start;margin:24px 0}section,.tile{background:var(--panel);border:1px solid #344052;border-radius:16px;padding:18px;margin-bottom:14px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px}.metric{font-size:30px;font-weight:700;margin-top:8px}button,input{font:inherit;padding:10px;border-radius:8px;border:1px solid #46556b;margin:3px;max-width:100%}button{background:var(--accent);color:#10251d;font-weight:650;cursor:pointer}input{background:var(--bg);color:var(--ink)}progress{width:100%;accent-color:var(--accent)}form{margin:6px 0}details{margin-top:12px}summary{cursor:pointer;color:var(--accent)}.bar{height:12px;background:var(--accent);border-radius:5px;min-width:0}.chartrow{display:grid;grid-template-columns:95px 1fr 55px;gap:10px;align-items:center;margin:9px 0}.history{border-bottom:1px solid #344052;padding:8px 0}.light{--bg:#edf2f6;--panel:#fff;--ink:#172331;--muted:#4b5c70;--accent:#16835c;color-scheme:light}.light button{color:white} @media(max-width:550px){main{padding:12px}.grid{grid-template-columns:1fr 1fr}.metric{font-size:24px}}
</style></head><body><main><header><div><small>LOCAL INVENTORY / V2</small><h1>NFC Tracker</h1></div><button onclick="document.body.classList.toggle('light');localStorage.setItem('theme',document.body.classList.contains('light')?'light':'dark')">Theme</button></header><script>if(localStorage.getItem('theme')==='light')document.body.classList.add('light')</script><nav><a href="#inventory">Inventory</a><a href="#analytics">Analytics</a><a href="#nfc">NFC setup</a><a href="#history">History</a><a href="/export">CSV</a><a href="/backup">Backup</a></nav><div class="grid"><div class="tile"><small>Stock remaining</small><div class="metric">{{total}} g</div></div><div class="tile"><small>Remaining value</small><div class="metric">£{{'%.2f'|format(value)}}</div></div><div class="tile"><small>Recorded this month</small><div class="metric">{{month}} g</div></div><div class="tile"><small>Estimated stock duration</small><div class="metric">{{days}} </div></div></div><h2 id="inventory">Active containers</h2><div class="grid">{% for p in products if not p.archived %}<section><div class="line"><strong>{{p.name}}</strong><small>{{p.tag}}</small></div><div class="metric">{{p.remaining/2}} g</div><progress value="{{p.remaining}}" max="20"></progress><p>£{{'%.2f'|format(p.price/10)}}/g · £{{'%.2f'|format(p.price*p.remaining/20)}} remaining</p><form method="post" action="/use/{{p.id}}"><input type="hidden" name="csrf" value="{{key}}"><button {% if not p.remaining %}disabled{% endif %}>Record −0.5g</button></form><details><summary>Manage container</summary><form method="post" action="/correct/{{p.id}}"><input type="hidden" name="csrf" value="{{key}}"><input name="grams" type="number" min="0" max="10" step="0.5" required placeholder="Actual grams"><button>Correct stock</button></form><form method="post" action="/edit/{{p.id}}"><input type="hidden" name="csrf" value="{{key}}"><input name="name" value="{{p.name}}" required><input name="price" type="number" min="0" step="0.01" value="{{p.price}}" required><button>Save</button></form><form method="post" action="/archive/{{p.id}}"><input type="hidden" name="csrf" value="{{key}}"><button>Archive & release tag</button></form></details></section>{% endfor %}</div><section><h2>Register container</h2><form method="post" action="/add"><input type="hidden" name="csrf" value="{{key}}"><input name="name" required placeholder="Product"><input name="tag" required placeholder="Tag e.g. jar01"><input name="price" type="number" min="0" step="0.01" placeholder="10g price (£)"><button>Add 10g container</button></form><details><summary>Archived containers</summary>{% for p in products if p.archived %}<p>{{p.name}} · {{p.remaining/2}}g · £{{p.price}}</p>{% endfor %}</details></section><section id="analytics"><h2>Usage analytics</h2><p>Estimated usage from recorded deductions. Historical corrections of −0.5g may be included.</p><nav>{% for n in [7,30,90] %}<a href="/?period={{n}}#analytics">{{n}} days</a>{% endfor %}</nav>{% for label,amount in bars %}<div class="chartrow"><small>{{label}}</small><div class="bar" style="width:{{100*amount/peak}}%"></div><small>{{amount}}g</small></div>{% endfor %}<p>Today: {{today}}g · Last 7 days: {{week}}g · Recorded cost this month: £{{'%.2f'|format(cost)}}</p><form method="post" action="/allowance"><input type="hidden" name="csrf" value="{{key}}"><label>Monthly inventory allowance (g) <input name="allowance" type="number" min="0" step="0.5" value="{{allowance}}"></label><button>Save</button></form>{% if allowance %}<progress value="{{month}}" max="{{allowance}}"></progress><p>{{month}}g recorded against {{allowance}}g allowance. Not a dosing recommendation.</p>{% endif %}</section><section id="nfc"><h2>NFC configuration</h2><p>POST {{url}}scan · JSON body: tag = your container tag (case sensitive). Header: X-Scan-Key, using your existing secret. Speak the message field of the response.</p><p>Archive an old container and register a new one with the same tag to reuse its iPhone automation.</p><p>Local HTTP only. Do not expose this service to the internet. Backups are made on the first authenticated request each day, retaining up to 30 daily copies.</p></section><section id="history"><h2>Recent activity (UTC)</h2>{% for e in events %}<div class="history"><div class="line"><strong>{{e.name}}</strong><span>{{e.delta/2}}g · {{e.kind}}</span></div><small>{{e.time}} {% if e.undone %}· reversed{% endif %}</small>{% if not e.undone and e.delta==-1 and e.kind in ['scan','manual','legacy'] and not e.archived %}<form method="post" action="/undo/{{e.id}}"><input type="hidden" name="csrf" value="{{key}}"><button>Undo</button></form>{% endif %}</div>{% endfor %}</section></main></body></html>'''
@app.get('/')
def home():
 period=request.args.get('period',7,type=int); period=period if period in (7,30,90) else 7
 with db() as c:
  p=c.execute('SELECT * FROM products ORDER BY id DESC').fetchall(); e=c.execute('SELECT events.*,products.name,products.archived FROM events JOIN products ON products.id=events.product ORDER BY events.id DESC LIMIT 50').fetchall()
  rows=c.execute("SELECT date(time) day,COUNT(*)/2.0 grams,SUM(COALESCE(cost,products.price/20)) cost FROM events JOIN products ON products.id=events.product WHERE delta=-1 AND undone=0 AND kind IN ('scan','manual','legacy') GROUP BY date(time)").fetchall(); setting=c.execute("SELECT value FROM settings WHERE key='allowance'").fetchone()
 now=datetime.datetime.now(datetime.timezone.utc).date(); daily={r['day']:r['grams'] for r in rows}; today=daily.get(now.isoformat(),0); week=sum(daily.get((now-datetime.timedelta(days=i)).isoformat(),0) for i in range(7)); month=sum(r['grams'] for r in rows if r['day'].startswith(now.strftime('%Y-%m'))); cost=sum(r['cost'] for r in rows if r['day'].startswith(now.strftime('%Y-%m'))); bars=[((now-datetime.timedelta(days=i)).strftime('%d %b'),daily.get((now-datetime.timedelta(days=i)).isoformat(),0)) for i in reversed(range(period))]; total=sum(x['remaining']/2 for x in p if not x['archived']); value=sum(x['price']*x['remaining']/20 for x in p if not x['archived'])
 return render_template_string(PAGE,products=p,events=e,total=total,value=value,key=KEY,month=month,cost=cost,today=today,week=week,days=f'{total*7/week:.1f} days' if week else '—',bars=bars,peak=max([1]+[x[1] for x in bars]),allowance=float(setting['value']) if setting else 0,url=request.host_url)
def number(name,maximum):
 try: n=float(request.form.get(name) or 0)
 except ValueError: abort(400)
 if not math.isfinite(n) or not 0<=n<=maximum: abort(400)
 return n
@app.post('/add')
def add():
 name=request.form['name'].strip(); tag=request.form['tag'].strip(); price=number('price',100000)
 if not name or not tag or tag.startswith('archived:'): abort(400)
 try:
  with db() as c: c.execute('INSERT INTO products(tag,name,remaining,price) VALUES(?,?,20,?)',(tag,name,price))
 except sqlite3.IntegrityError: abort(400,'Duplicate tag')
 return redirect('/')
@app.post('/edit/<int:id>')
def edit(id):
 name=request.form['name'].strip(); price=number('price',100000)
 if not name: abort(400)
 with db() as c: c.execute('UPDATE products SET name=?,price=? WHERE id=? AND archived=0',(name,price,id))
 return redirect('/')
@app.post('/archive/<int:id>')
def archive(id):
 with db() as c:
  c.execute('BEGIN IMMEDIATE'); p=c.execute('SELECT * FROM products WHERE id=? AND archived=0',(id,)).fetchone()
  if not p or p['remaining']!=0: abort(409,'Correct stock to zero before archiving an empty container')
  c.execute('UPDATE products SET archived=1,tag=? WHERE id=?',(f"archived:{id}:{p['tag']}",id))
 return redirect('/')
@app.post('/allowance')
def allowance():
 n=number('allowance',100000)
 with db() as c: c.execute("INSERT OR REPLACE INTO settings VALUES('allowance',?)",(str(n),))
 return redirect('/#analytics')
def deduct(field,value,kind):
 with db() as c:
  c.execute('BEGIN IMMEDIATE'); p=c.execute('SELECT * FROM products WHERE archived=0 AND '+field+'=?',(value,)).fetchone()
  if not p: return {'message':'Unknown tag'},404
  if p['remaining']<1: return {'message':'Container empty'},409
  if c.execute("SELECT 1 FROM events WHERE product=? AND delta=-1 AND undone=0 AND kind IN ('scan','manual','legacy') AND time>=datetime('now','-5 seconds')",(p['id'],)).fetchone(): return {'message':'Duplicate ignored'},409
  c.execute('UPDATE products SET remaining=remaining-1 WHERE id=?',(p['id'],)); c.execute('INSERT INTO events(product,delta,kind,cost) VALUES(?,-1,?,?)',(p['id'],kind,p['price']/20))
  return {'message':f"{p['name']}: 0.5g recorded. {(p['remaining']-1)/2:g}g remaining",'remaining':(p['remaining']-1)/2},200
@app.post('/scan')
def scan():
 data=request.get_json()
 if not isinstance(data,dict): abort(400)
 result,status=deduct('tag',str(data.get('tag','')),'scan'); return jsonify(result),status
@app.post('/use/<int:id>')
def use(id):
 result,status=deduct('id',id,'manual'); return redirect('/') if status==200 else (result['message'],status)
@app.post('/correct/<int:id>')
def correct(id):
 n=number('grams',10)*2
 if n!=int(n): abort(400)
 with db() as c:
  c.execute('BEGIN IMMEDIATE'); p=c.execute('SELECT * FROM products WHERE id=? AND archived=0',(id,)).fetchone()
  if not p: abort(400)
  c.execute('UPDATE products SET remaining=? WHERE id=?',(int(n),id)); c.execute("INSERT INTO events(product,delta,kind) VALUES(?,?,'correction')",(id,int(n)-p['remaining']))
 return redirect('/')
@app.post('/undo/<int:id>')
def undo(id):
 with db() as c:
  c.execute('BEGIN IMMEDIATE'); e=c.execute("SELECT * FROM events WHERE id=? AND delta=-1 AND undone=0 AND kind IN ('scan','manual','legacy')",(id,)).fetchone()
  if not e: abort(409)
  p=c.execute('SELECT * FROM products WHERE id=? AND archived=0',(e['product'],)).fetchone()
  if not p or p['remaining']>=20: abort(409)
  c.execute('UPDATE products SET remaining=remaining+1 WHERE id=?',(p['id'],)); c.execute('UPDATE events SET undone=1 WHERE id=?',(id,)); c.execute("INSERT INTO events(product,delta,kind) VALUES(?,1,'undo')",(p['id'],))
 return redirect('/')
@app.get('/export')
def export():
 out=io.StringIO(); w=csv.writer(out); w.writerow(['Product','Tag','Remaining grams','Price GBP','Archived'])
 with db() as c:
  for p in c.execute('SELECT * FROM products'):
   safe=lambda s: "'"+s if s.startswith(('=','+','-','@','\t','\r')) else s
   w.writerow([safe(p['name']),safe(p['tag']),p['remaining']/2,p['price'],p['archived']])
 return Response(out.getvalue(),mimetype='text/csv',headers={'Content-Disposition':'attachment; filename=inventory.csv'})
@app.get('/backup')
def backup():
 with tempfile.TemporaryDirectory() as d:
  path=d+'/backup.db'; snapshot(path)
  with open(path,'rb') as f: data=f.read()
 return Response(data,mimetype='application/octet-stream',headers={'Content-Disposition':'attachment; filename=tracker.db'})
