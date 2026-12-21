import os,sqlite3,hmac,csv,io
from flask import Flask,request,redirect,render_template_string,jsonify,Response,abort
app=Flask(__name__)
DB='/data/tracker.db'; KEY=os.environ['SCAN_KEY']; PASSWORD=os.environ['ADMIN_PASSWORD']
def db():
 c=sqlite3.connect(DB,timeout=15); c.row_factory=sqlite3.Row; return c
with db() as c:
 c.executescript('CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY,tag TEXT UNIQUE,name TEXT,remaining INTEGER,price REAL); CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,product INTEGER,delta INTEGER, time TEXT DEFAULT CURRENT_TIMESTAMP,undone INTEGER DEFAULT 0);')
@app.before_request
def auth():
 if request.endpoint=='scan': return
 a=request.authorization
 if not a or a.username!='admin' or not hmac.compare_digest(a.password or '',PASSWORD): return Response('Login required',401,{'WWW-Authenticate':'Basic realm="Tracker"'})
 if request.method=='POST' and request.form.get('csrf')!=KEY: abort(403)
PAGE='''<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><title>NFC Tracker</title><style>body{font:16px system-ui;background:#101820;color:#eee;max-width:800px;margin:auto;padding:20px}section{background:#20303b;padding:18px;border-radius:14px;margin:15px 0}input,button{font:inherit;padding:10px;margin:4px;border-radius:8px;max-width:90%}button{background:#8de0bd;border:0}a{color:#8de0bd}progress{width:100%}</style><h1>NFC Medication Tracker</h1><h2>{{total/2}}g remaining</h2><a href="/export">Export CSV</a> · <a href="/backup">Backup</a>{% for p in products %}<section><h2>{{p.name}}</h2><p>{{p.remaining/2}}g / 10g · £{{'%.2f'|format(p.price*p.remaining/20)}} remaining</p><progress value="{{p.remaining}}" max="20"></progress><p>Tag: {{p.tag}}</p><form method="post" action="/use/{{p.id}}"><input type="hidden" name="csrf" value="{{key}}"><button>−0.5g</button></form><form method="post" action="/correct/{{p.id}}"><input type="hidden" name="csrf" value="{{key}}"><input name="grams" type="number" min="0" max="10" step="0.5" required placeholder="Actual grams"><button>Correct</button></form></section>{% endfor %}<section><h2>Register container</h2><form method="post" action="/add"><input type="hidden" name="csrf" value="{{key}}"><input name="name" required placeholder="Product"><input name="tag" required placeholder="Unique tag name"><input name="price" type="number" min="0" step="0.01" placeholder="Price (£)"><button>Add 10g container</button></form></section><section><h2>History (UTC)</h2>{% for e in events %}<p>{{e.time}} · {{e.name}} · {{e.delta/2}}g {% if e.undone %}(reversed){% elif e.delta==-1 %}<form method="post" action="/undo/{{e.id}}"><input type="hidden" name="csrf" value="{{key}}"><button>Undo</button></form>{% endif %}</p>{% endfor %}</section>'''
@app.get('/')
def home():
 with db() as c:
  p=c.execute('SELECT * FROM products ORDER BY id DESC').fetchall(); e=c.execute('SELECT events.*,products.name FROM events JOIN products ON products.id=events.product ORDER BY events.id DESC LIMIT 50').fetchall()
 return render_template_string(PAGE,products=p,events=e,total=sum(x['remaining'] for x in p),key=KEY)
@app.post('/add')
def add():
 try:
  name=request.form['name'].strip(); tag=request.form['tag'].strip(); price=float(request.form.get('price') or 0)
  if not name or not tag or not 0<=price<=100000: abort(400)
  with db() as c: c.execute('INSERT INTO products(tag,name,remaining,price) VALUES(?,?,20,?)',(tag,name,price))
 except (ValueError,sqlite3.IntegrityError): abort(400,'Invalid or duplicate tag')
 return redirect('/')
def deduct(field,value):
 with db() as c:
  c.execute('BEGIN IMMEDIATE'); p=c.execute('SELECT * FROM products WHERE '+field+'=?',(value,)).fetchone()
  if not p: return {'message':'Unknown tag'},404
  if p['remaining']<1: return {'message':'Container empty'},409
  if c.execute("SELECT 1 FROM events WHERE product=? AND delta=-1 AND undone=0 AND time>=datetime('now','-5 seconds')",(p['id'],)).fetchone(): return {'message':'Duplicate ignored'},409
  c.execute('UPDATE products SET remaining=remaining-1 WHERE id=?',(p['id'],)); c.execute('INSERT INTO events(product,delta) VALUES(?,-1)',(p['id'],))
  return {'message':f"{p['name']}: 0.5g recorded. {(p['remaining']-1)/2:g}g remaining",'remaining':(p['remaining']-1)/2},200
@app.post('/scan')
def scan():
 if not hmac.compare_digest(request.headers.get('X-Scan-Key',''),KEY): abort(403)
 data=request.get_json()
 if not isinstance(data,dict): abort(400)
 result,status=deduct('tag',str(data.get('tag',''))); return jsonify(result),status
@app.post('/use/<int:id>')
def use(id):
 result,status=deduct('id',id); return redirect('/') if status==200 else (result['message'],status)
@app.post('/correct/<int:id>')
def correct(id):
 try: n=float(request.form['grams'])*2
 except ValueError: abort(400)
 with db() as c:
  c.execute('BEGIN IMMEDIATE'); p=c.execute('SELECT * FROM products WHERE id=?',(id,)).fetchone()
  if not p or not 0<=n<=20 or n!=int(n): abort(400)
  c.execute('UPDATE products SET remaining=? WHERE id=?',(int(n),id)); c.execute('INSERT INTO events(product,delta) VALUES(?,?)',(id,int(n)-p['remaining']))
 return redirect('/')
@app.post('/undo/<int:id>')
def undo(id):
 with db() as c:
  c.execute('BEGIN IMMEDIATE'); e=c.execute('SELECT * FROM events WHERE id=? AND delta=-1 AND undone=0',(id,)).fetchone()
  if not e: abort(409)
  p=c.execute('SELECT * FROM products WHERE id=?',(e['product'],)).fetchone()
  if p['remaining']>=20: abort(409)
  c.execute('UPDATE products SET remaining=remaining+1 WHERE id=?',(p['id'],)); c.execute('UPDATE events SET undone=1 WHERE id=?',(id,)); c.execute('INSERT INTO events(product,delta) VALUES(?,1)',(p['id'],))
 return redirect('/')
@app.get('/export')
def export():
 out=io.StringIO(); w=csv.writer(out); w.writerow(['Product','Tag','Remaining grams','Price GBP'])
 with db() as c:
  for p in c.execute('SELECT * FROM products'):
   safe=lambda s: "'"+s if s.startswith(('=','+','-','@','\t','\r')) else s
   w.writerow([safe(p['name']),safe(p['tag']),p['remaining']/2,p['price']])
 return Response(out.getvalue(),mimetype='text/csv',headers={'Content-Disposition':'attachment; filename=inventory.csv'})
@app.get('/backup')
def backup():
 import tempfile
 with tempfile.TemporaryDirectory() as d:
  path=d+'/backup.db'; src=db(); dest=sqlite3.connect(path); src.backup(dest); dest.close(); src.close(); data=open(path,'rb').read()
 return Response(data,mimetype='application/octet-stream',headers={'Content-Disposition':'attachment; filename=tracker.db'})
