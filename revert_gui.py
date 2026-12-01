#!/usr/bin/env python3
"""Web GUI for revert_aps.py.  Run: ./revert_gui.py  then open http://127.0.0.1:8809

Localhost only. Credentials live in memory for the running job, never on disk.
"""
import shutil, json
import os
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import revert_aps as ra

NETOPS_DIR = os.path.expanduser(os.environ.get("NETOPS_DIR", "~/netops-mcp"))

# Runs inside the netops-mcp image; prints a JSON list of APs from Central.
FETCH = r"""
import json, sys
from netops_mcp import central
out, errs = [], []
def get(a, p, **q):
    try:
        r = central.request(a, "GET", p, params=q or None)
        if isinstance(r, dict) and "error" in r:
            errs.append(a + ": " + str(r["error"])[:100]); return {}
        return r
    except BaseException as e:
        errs.append(a + ": " + str(e)[:100]); return {}
cfg = json.load(open("/config/accounts.json"))["central"]
for name, a in sorted(cfg.items(), key=lambda kv: kv[1].get("type") != "new"):
    if a.get("type") == "new":
        nxt = None
        for _ in range(50):
            r = get(name, "network-monitoring/v1alpha1/devices", **({"limit": 100, "next": nxt} if nxt else {"limit": 100}))
            for d in r.get("items", []):
                if str(d.get("deviceType", "")).upper() in ("ACCESS_POINT", "AP"):
                    out.append(dict(name=d.get("deviceName") or d.get("serialNumber", ""), ip=d.get("ipv4") or "",
                        status=d.get("status", ""), model=d.get("model", ""), site=d.get("siteName") or "", source=name))
            nxt = r.get("next")
            if not nxt: break
    else:
        off = 0
        while True:
            r = get(name, "/monitoring/v2/aps", limit=100, offset=off)
            items = r.get("aps", [])
            for d in items:
                out.append(dict(name=d.get("name", ""), ip=d.get("ip_address") or "", status=str(d.get("status", "")).upper(),
                    model=d.get("model", ""), site=d.get("site") or d.get("group_name") or "", source=name))
            if len(items) < 100: break
            off += 100
sys.stdout.write("@@" + json.dumps({"aps": out, "errors": errs}))
"""


EXTRA = {}  # tenants added from the UI; kept in memory only


def all_accounts():
    src = os.path.join(NETOPS_DIR, "accounts.json")
    if not os.path.exists(src):
        raise RuntimeError(f"{src} not found; set NETOPS_DIR to your netops-mcp folder")
    cfg = json.load(open(src)).get("central", {})
    cfg.update(EXTRA)
    for v in cfg.values():
        v.pop("glp", None)
    return cfg


def load_from_central(selected=None):
    cfg = all_accounts()
    if selected is not None:
        cfg = {k: v for k, v in cfg.items() if k in selected}
    if not cfg:
        raise RuntimeError("no Central accounts selected")
    if not shutil.which("docker"):
        raise RuntimeError("Docker not found. Install/start Docker Desktop, or paste/upload name,ip lines instead")
    fd, tmp = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"central": cfg}, f)
        r = subprocess.run(
            ["docker", "run", "--rm", "-i", "-v", f"{tmp}:/config/accounts.json:ro", "-v", "netops-data:/data",
             "--user", "root", "-e", "PYTHONPATH=/app", "--entrypoint", "python", "netops-mcp", "-"],
            input=FETCH, capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Docker timed out; is Docker Desktop running?")
    finally:
        os.unlink(tmp)
    if "@@" not in r.stdout:
        raise RuntimeError((r.stderr or r.stdout).strip()[-300:] or "no output from docker")
    return json.loads(r.stdout.split("@@", 1)[1])


STATE = {"running": False, "results": {}, "log": []}
LOCK = threading.Lock()


def glog(msg):
    from datetime import datetime
    with LOCK:
        STATE["log"].append(f"{datetime.now():%H:%M:%S} {msg}")


ra.log = glog


def job(d):
    aps = d["aps"]  # [{name, ip, controller}]
    with LOCK:
        STATE.update(running=True, log=[], results={a["ip"]: ["queued", ""] for a in aps})

    def one(a):
        with LOCK:
            STATE["results"][a["ip"]] = ["running", ""]
        args = SimpleNamespace(controller=a["controller"], apply=bool(d["apply"]),
                               port=int(d.get("port", 22)))
        ip, status, note = ra.convert((a["ip"], d["user"], d["password"]), args)
        with LOCK:
            STATE["results"][ip] = [status, note]
        glog(f'{a["name"]} ({ip}) -> {a["controller"]}: {status} {note}')

    try:
        with ThreadPoolExecutor(max_workers=int(d.get("workers", 10))) as ex:
            list(ex.map(one, aps))
    finally:
        with LOCK:
            STATE["running"] = False
        glog("Done")


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/":
            return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
        if self.path == "/api/accounts":
            try:
                return self._send(200, {"accounts": [{"name": k, "type": v.get("type", "classic"), "added": k in EXTRA}
                                                     for k, v in all_accounts().items()]})
            except Exception as e:
                return self._send(500, {"error": str(e)})
        if self.path == "/api/state":
            with LOCK:
                return self._send(200, dict(STATE))
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.headers.get("Host", "") not in ("127.0.0.1:8809", "localhost:8809"):
            return self._send(403, {"error": "forbidden"})
        d = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path == "/api/account":
            name = str(d.get("name", "")).strip()
            typ = d.get("type")
            need = ["base_url", "client_id", "client_secret"] + (["access_token", "refresh_token"] if typ == "classic" else [])
            if not name or typ not in ("classic", "new") or any(not d.get(k) for k in need):
                return self._send(400, {"error": "name, type and " + ", ".join(need) + " are required"})
            EXTRA[name] = {k: d[k] for k in ["type"] + need}
            return self._send(200, {"ok": True})
        if self.path == "/api/central":
            try:
                return self._send(200, load_from_central(d.get("accounts")))
            except Exception as e:
                return self._send(500, {"error": str(e)})
        if self.path == "/api/start":
            if STATE["running"]:
                return self._send(409, {"error": "a job is already running"})
            bad = [a["name"] for a in d.get("aps", []) if not a.get("controller")]
            if not d.get("aps") or bad or not d.get("user") or not d.get("password"):
                return self._send(400, {"error": "need APs, username/password, and a controller for every AP"
                                        + (f" (missing: {', '.join(bad)})" if bad else "")})
            threading.Thread(target=job, args=(d,), daemon=True).start()
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})


PAGE = r"""<!doctype html><meta charset=utf-8><title>AOS 10 → AOS 8 AP converter</title>
<style>
body{font:14px -apple-system,Segoe UI,sans-serif;margin:0;background:#f4f6f8;color:#1b2733}
header{background:#01a982;color:#fff;padding:14px 24px;font-size:18px;font-weight:600}
main{padding:16px 24px;display:grid;gap:16px}
.card{background:#fff;border-radius:8px;padding:16px;box-shadow:0 1px 3px #0002}
.row{display:flex;gap:12px;flex-wrap:wrap;align-items:end}
label{display:block;font-size:12px;color:#556;margin-bottom:2px}
input[type=text],input[type=password],input[type=number],textarea{padding:6px 8px;border:1px solid #bcc;border-radius:4px;box-sizing:border-box}
button{padding:8px 14px;border:0;border-radius:4px;background:#01a982;color:#fff;font-weight:600;cursor:pointer}
button.sec{background:#5b6b7b}button.danger{background:#c0392b}button:disabled{opacity:.5}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:4px 8px;border-bottom:1px solid #e5e9ed}
.pill{padding:2px 8px;border-radius:10px;font-size:12px;background:#e5e9ed}
.sent,.sent-disconnected,.dry-run-ok{background:#d4f4e6}.running{background:#fff1c2}
.login-failed,.command-failed,.error{background:#fbd5d0}
pre{background:#10181f;color:#cfe;padding:10px;border-radius:6px;height:200px;overflow:auto;margin:0;font-size:12px}
.warn{background:#fff1c2;padding:8px;border-radius:4px;font-size:12px}
</style>
<header>AOS 10 → AOS 8 AP converter</header>
<main>
<div class=card><b>1. Load APs from Central</b>
 <div class=row style="margin:8px 0"><button id=load>Load APs from Central</button><span id=loadmsg></span></div>
 <div id=accts style="margin:4px 0"></div>
 <details style="margin:4px 0"><summary>Add another Central tenant (this session only)</summary>
  <div class=row style="gap:6px;flex-wrap:wrap">
   <input id=an placeholder="name"><select id=at><option>new</option><option>classic</option></select>
   <input id=ab placeholder="base URL" style="width:260px"><input id=ai placeholder="client_id"><input id=as type=password placeholder="client_secret">
   <input id=aa type=password placeholder="access_token (classic)"><input id=ar type=password placeholder="refresh_token (classic)">
   <button id=aadd>Add tenant</button></div></details>
 <div class=warn style="margin:8px 0">Pulls APs from every Central account in your netops-mcp <code>accounts.json</code> (needs Docker). You can also paste <code>name,ip</code> lines or upload a CSV.</div>
 <textarea id=paste rows=4 style="width:100%"></textarea>
 <div class=row style="margin-top:8px"><button id=add>Add to list</button><input type=file id=file accept=".csv,.txt"></div>
</div>
<div class=card><b>2. Select APs</b>
 <div class=row style="margin:8px 0">
  <div><label>Filter by name</label><input type=text id=filter placeholder="e.g. West"></div>
  <button id=clear class=danger>Remove selected</button>
 </div>
 <div style="max-height:320px;overflow:auto"><table id=tbl></table></div>
 <span id=cnt></span>
</div>
<div class=card><b>3. SSH credentials and run</b>
 <div class=row>
  <div><label>AOS 8 controller IP / FQDN (for all selected APs)</label><input type=text id=ctl placeholder="10.1.1.1"></div>
  <div><label>AP username</label><input type=text id=user></div>
  <div><label>AP password</label><input type=password id=pw></div>
  <div><label>SSH port</label><input type=number id=port value=22 style="width:70px"></div>
  <div><label>Parallel</label><input type=number id=workers value=10 style="width:70px"></div>
  <label style="margin:0 0 8px"><input type=checkbox id=apply> Apply (unchecked = dry run, login only)</label>
  <button id=start>Run on selected APs</button>
 </div>
 <div class=warn style="margin-top:8px">Runs <code>convert-aos-ap cap &lt;controller&gt;</code> on each selected AP. Test with one AP first.</div>
</div>
<div class=card><b>Log</b><pre id=log></pre></div>
</main>
<script>
const $=id=>document.getElementById(id);let aps=[];const esc=s=>s.replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function addText(t){t.split('\n').map(l=>l.trim()).filter(l=>l&&!l.startsWith('#')).forEach(l=>{const f=l.split(',').map(x=>x.trim());
 const ip=f.length>1?f[1]:f[0],name=f.length>1?f[0]:f[0];if(!aps.find(a=>a.ip===ip))aps.push({name,ip,controller:f[2]||'',sel:false})});render()}
$('add').onclick=()=>{addText($('paste').value);$('paste').value=''};
$('file').onchange=async e=>{addText(await e.target.files[0].text())};
$('filter').oninput=render;
async function accts(){try{const j=await (await fetch('/api/accounts')).json();if(j.error)throw new Error(j.error);
 $('accts').innerHTML='Tenants: '+j.accounts.map(a=>`<label style="margin-right:12px"><input type=checkbox class=ac value="${esc(a.name)}" checked> ${esc(a.name)} (${a.type})</label>`).join('')}
 catch(e){$('accts').textContent='Accounts: '+e.message}}
accts();
$('aadd').onclick=async()=>{const b={name:$('an').value,type:$('at').value,base_url:$('ab').value,client_id:$('ai').value,client_secret:$('as').value,access_token:$('aa').value,refresh_token:$('ar').value};
 const r=await fetch('/api/account',{method:'POST',body:JSON.stringify(b)});const j=await r.json();
 if(!r.ok){$('loadmsg').textContent=j.error;return}['an','ab','ai','as','aa','ar'].forEach(i=>$(i).value='');accts()};
$('load').onclick=async()=>{$('load').disabled=true;$('loadmsg').textContent='Loading...';
 try{const sel=[...document.querySelectorAll('.ac:checked')].map(x=>x.value);
  const r=await fetch('/api/central',{method:'POST',body:JSON.stringify({accounts:sel})});const j=await r.json();if(!r.ok)throw new Error(j.error);
  j.aps.forEach(a=>{if(a.ip&&!aps.find(x=>x.ip===a.ip&&x.central===a.source))aps.push({name:a.name,ip:a.ip,controller:'',sel:false,central:a.source,model:a.model,site:a.site,status:a.status})});
  const noip=j.aps.filter(a=>!a.ip).length;
  $('loadmsg').textContent=j.aps.length+' APs loaded'+(noip?', '+noip+' skipped (no IP)':'')+(j.errors.length?'. Errors: '+j.errors.join('; '):'');render()}
 catch(e){$('loadmsg').textContent='Failed: '+e.message}$('load').disabled=false};
function render(){const q=$('filter').value.toLowerCase();
 let h='<tr><th><input type=checkbox id=all><th>Name<th>IP<th>Central<th>Model<th>Site<th>Status</tr>';
 aps.forEach((a,i)=>{if(q&&!a.name.toLowerCase().includes(q))return;
  h+=`<tr><td><input type=checkbox data-i=${i} class=sel ${a.sel?'checked':''}><td>${esc(a.name)}<td>${esc(a.ip)}<td>${esc(a.central||'')}<td>${esc(a.model||'')}<td>${esc(a.site||'')}<td><span class=pill id="st-${i}">-</span>`});
 $('tbl').innerHTML=h;$('cnt').textContent=aps.length+' APs, '+aps.filter(a=>a.sel).length+' selected';
 document.querySelectorAll('.sel').forEach(c=>c.onchange=e=>{aps[e.target.dataset.i].sel=e.target.checked;$('cnt').textContent=aps.length+' APs, '+aps.filter(a=>a.sel).length+' selected'});
 $('all').onclick=e=>{document.querySelectorAll('.sel').forEach(c=>{c.checked=e.target.checked;aps[c.dataset.i].sel=e.target.checked});render()}}
$('clear').onclick=()=>{aps=aps.filter(a=>!a.sel);render()};
$('start').onclick=async()=>{const sel=aps.filter(a=>a.sel);if(!sel.length)return alert('Select at least one AP');
 const ctl=$('ctl').value.trim();if(!ctl)return alert('Enter the controller IP');sel.forEach(a=>a.controller=ctl);
 const apply=$('apply').checked;if(apply&&!confirm('Convert '+sel.length+' AP(s) to controller '+ctl+' now?'))return;
 const r=await fetch('/api/start',{method:'POST',body:JSON.stringify({aps:sel,user:$('user').value,password:$('pw').value,port:$('port').value,workers:$('workers').value,apply})});
 if(!r.ok)alert((await r.json()).error)};
async function poll(){const s=await (await fetch('/api/state')).json();$('start').disabled=s.running;
 aps.forEach((a,i)=>{const r=s.results[a.ip];const e=document.getElementById('st-'+i);if(r&&e){e.textContent=r[0];e.className='pill '+r[0];e.title=r[1]}});
 const l=$('log'),end=l.scrollTop+l.clientHeight>=l.scrollHeight-20;l.textContent=s.log.join('\n');if(end)l.scrollTop=l.scrollHeight}
setInterval(poll,2000);render();
</script>"""

if __name__ == "__main__":
    print("Open http://127.0.0.1:8809")
    ThreadingHTTPServer(("127.0.0.1", 8809), H).serve_forever()
