"""The control panel page (shown in a native WebView2 window by panel.py)."""

HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<style>
:root{--ink:#1F2328;--muted:#5B6370;--line:#E3E6EA;--bg:#F5F6F8;--card:#FFFFFF;--accent:#F2C811;--accent-ink:#3D3200;
--ok:#1A7F37;--ok-bg:#E8F5EC;--warn:#9A6700;--warn-bg:#FFF6DB;--fail:#C62828;--fail-bg:#FDECEC;--blue:#0A66C2}
*{box-sizing:border-box}html,body{margin:0;height:100%}
body{font:14px/1.45 "Segoe UI",system-ui,sans-serif;color:var(--ink);background:var(--bg);display:flex;overflow:hidden}
nav{width:212px;flex:none;background:#1E2329;color:#C9D1D9;display:flex;flex-direction:column;padding:18px 12px}
.brand{display:flex;align-items:center;gap:10px;padding:2px 8px 20px;color:#fff;font-weight:600;font-size:15px}
.logo{width:30px;height:30px;border-radius:7px;background:var(--accent);display:grid;place-items:center}
.logo i{display:block;width:4px;background:#1E2329;border-radius:2px;margin:0 1px}
nav button{all:unset;cursor:pointer;display:flex;align-items:center;gap:10px;padding:9px 12px;border-radius:7px;margin:1px 0;color:#C9D1D9}
nav button:hover{background:#2B3138}nav button.on{background:#323A43;color:#fff;box-shadow:inset 3px 0 0 var(--accent)}
nav .ver{margin-top:auto;padding:8px 12px;font-size:12px;color:#8B949E}
main{flex:1;overflow:auto;padding:26px 32px 40px}
h1{font-size:22px;font-weight:600;margin:0 0 4px}.sub{color:var(--muted);margin:0 0 22px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:14px;margin-bottom:22px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 18px}
.stat .k{color:var(--muted);font-size:12.5px;text-transform:uppercase;letter-spacing:.04em}
.stat .v{font-size:24px;font-weight:600;margin:4px 0 2px}.stat .d{color:var(--muted);font-size:13px}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
th{text-align:left;font-weight:600;font-size:12.5px;color:var(--muted);background:#FAFBFC;padding:10px 14px;border-bottom:1px solid var(--line)}
td.nw,th.nw,td:last-child{white-space:nowrap}td .mono{word-break:break-all}table{table-layout:auto;width:100%}td{padding:11px 14px;border-bottom:1px solid var(--line);vertical-align:middle}tr:last-child td{border-bottom:0}
.pill{white-space:nowrap;display:inline-flex;align-items:center;gap:6px;font-size:12.5px;font-weight:600;padding:2px 10px;border-radius:999px}
.pill.ok{color:var(--ok);background:var(--ok-bg)}.pill.warn{color:var(--warn);background:var(--warn-bg)}
.pill.fail{color:var(--fail);background:var(--fail-bg)}.pill.off{color:var(--muted);background:#EEF0F3}
.btn{all:unset;cursor:pointer;display:inline-flex;align-items:center;gap:6px;padding:7px 14px;border-radius:7px;font-weight:600;font-size:13px;
border:1px solid var(--line);background:#fff;color:var(--ink);transition:background .15s,opacity .15s}
.btn:hover{background:#F0F2F5}.btn.primary{background:var(--accent);border-color:#D9B30A;color:var(--accent-ink)}
.btn.primary:hover{background:#E6BD0E}.btn.danger{color:var(--fail)}.btn[disabled]{opacity:.5;pointer-events:none}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.spacer{flex:1}
.muted{color:var(--muted)}.small{font-size:12.5px}.mono{font-family:Consolas,monospace;font-size:12.5px}
.fix{color:var(--muted);font-size:13px;margin-top:3px}
.empty{padding:28px;text-align:center;color:var(--muted)}
select{font:inherit;padding:7px 10px;border:1px solid var(--line);border-radius:7px;background:#fff;min-width:320px}
.spin{width:14px;height:14px;border:2px solid #C9CED6;border-top-color:var(--ink);border-radius:50%;animation:r .8s linear infinite}
@keyframes r{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){.spin{animation-duration:3s}}
#toast{position:fixed;right:20px;bottom:20px;max-width:440px;padding:12px 16px;border-radius:9px;background:#1E2329;color:#fff;
box-shadow:0 8px 24px rgba(0,0,0,.18);opacity:0;transform:translateY(8px);transition:opacity .25s,transform .25s;pointer-events:none}
#toast.show{opacity:1;transform:none}#toast.err{background:var(--fail)}
.modal{position:fixed;inset:0;background:rgba(15,20,25,.38);display:none;place-items:center}
.modal.show{display:grid}.modal .card{width:440px;padding:22px}
h2{font-size:15px;margin:22px 0 10px}
</style></head><body>
<nav>
  <div class="brand"><div class="logo"><div class="row" style="gap:0;align-items:flex-end;height:16px"><i style="height:7px"></i><i style="height:12px"></i><i style="height:16px"></i></div></div>PowerBI-Bridge</div>
  <button data-p="overview" class="on">Overview</button>
  <button data-p="apps">AI apps</button>
  <button data-p="setup">Setup check</button>
  <button data-p="reports">Reports</button>
  <button data-p="backups">Backups</button>
  <div class="ver" id="ver"></div>
</nav>
<main id="main"></main>
<div id="toast"></div>
<div class="modal" id="modal"><div class="card"><div id="mtext" style="margin-bottom:18px"></div>
<div class="row"><span class="spacer"></span><button class="btn" id="mno">Cancel</button><button class="btn primary" id="myes">OK</button></div></div></div>
<script>
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
let api, page = "overview", cache = {};
const PILL = {ok:["ok","OK"], warn:["warn","Check"], fail:["fail","Problem"]};

function toast(msg, err){const t=$("#toast");t.textContent=msg;t.className="show"+(err?" err":"");clearTimeout(t._h);t._h=setTimeout(()=>t.className=err?"err":"",err?7000:3500)}
function confirmBox(html, yes="OK"){return new Promise(res=>{$("#mtext").innerHTML=html;$("#myes").textContent=yes;$("#modal").className="modal show";
  $("#myes").onclick=()=>{$("#modal").className="modal";res(true)};$("#mno").onclick=()=>{$("#modal").className="modal";res(false)}})}
async function call(name, ...args){const r = await api[name](...args); if(!r.ok){toast(r.error, true); throw new Error(r.error)} return r.data}
function busy(btn, on){if(!btn)return; if(on){btn._t=btn.innerHTML;btn.innerHTML='<span class="spin"></span>'+btn._t;btn.disabled=true}else{btn.innerHTML=btn._t;btn.disabled=false}}
const loading = txt => `<div class="card row"><span class="spin"></span><span class="muted">${txt}</span></div>`;

document.querySelectorAll("nav button").forEach(b=>b.onclick=()=>{document.querySelectorAll("nav button").forEach(x=>x.classList.toggle("on",x===b));page=b.dataset.p;render()});

async function render(){
  const m=$("#main");
  if(page==="overview") return overview(m);
  if(page==="apps") return apps(m);
  if(page==="setup") return setup(m);
  if(page==="reports") return reports(m);
  if(page==="backups") return backups(m);
}

async function overview(m){
  m.innerHTML=`<h1>Overview</h1><p class="sub">Connects AI apps (Claude, Codex, Antigravity, Cursor, VS Code, ...) to Power BI Desktop on this PC.</p>
  <div id="inst"></div><div id="upd"></div>
  <div class="grid" id="stats">${loading("Checking this PC...")}</div>
  <div class="row"><button class="btn primary" id="addall">Add to all apps found</button><button class="btn" id="rd">Open the guide</button><button class="btn" id="cu">Check for updates</button></div>
  <div class="card row" style="margin-top:18px"><div><b>Safe mode</b> <span id="smp"></span><div class="muted small">When on, AI apps can look at and check your reports but cannot change, save or refresh them. Works at once, no restart needed.</div></div>
    <span class="spacer"></span><button class="btn" id="sm" disabled>...</button></div>`;
  const sm=on=>{const b=$("#sm");if(!b)return;b.disabled=false;b.textContent=on?"Turn off":"Turn on";$("#smp").innerHTML=on?'<span class="pill ok">On</span>':'<span class="pill off">Off</span>';
    // the same button turns it off again: ignore clicks for a moment, so a double-click cannot undo the first one
    b.onclick=async()=>{b.disabled=true;let now;try{now=await call("set_safe_mode",!on)}catch(e){b.disabled=false;throw e}
      sm(now);b.disabled=true;setTimeout(()=>b.disabled=false,1500);toast(on?"Safe mode is off: AI apps can edit again.":"Safe mode is on: AI apps can only look.")}};
  call("safe_mode").then(sm).catch(()=>{});
  $("#rd").onclick=()=>call("open_readme");
  $("#cu").onclick=async e=>{const b=e.currentTarget;busy(b,1);try{const u=await call("check_update");
    if(u.error){toast(u.error,true);return}
    if(!u.newer){$("#upd").innerHTML="";toast(`You have the latest version (${u.current}).`);return}
    $("#upd").innerHTML=`<div class="card row" style="margin-bottom:18px;border-color:#E9C93A;background:#FFFBEA">
      <div><b>PowerBI-Bridge ${esc(u.latest)} is available.</b><div class="muted small">You have ${esc(u.current)}. Download the zip from the release page and run Install (Claude Desktop: the .mcpb), then restart your AI apps. Your settings, backups and reports are kept.</div></div>
      <span class="spacer"></span><button class="btn primary" id="dl">Open download page</button></div>`;
    $("#dl").onclick=()=>call("open_release",u.url)}finally{busy(b,0)}};
  call("install_state").then(st=>{if(!st.canInstall||st.installed)return;
    $("#inst").innerHTML=`<div class="card row" style="margin-bottom:18px;border-color:#E9C93A;background:#FFFBEA">
      <div><b>PowerBI-Bridge is not installed on this PC yet.</b><div class="muted small">Installs it for your user (no admin rights) and adds it to every AI app found (Claude, Codex, Antigravity, Cursor, VS Code, ...). Adds Start menu and desktop shortcuts and an entry in Settings &gt; Apps.</div></div>
      <span class="spacer"></span><button class="btn primary" id="ins">Install</button></div>`;
    $("#ins").onclick=async e=>{busy(e.currentTarget,1);try{toast(await call("install_self"));$("#inst").innerHTML="";cache.quick=null;overview(m)}finally{busy(e.currentTarget,0)}}}).catch(()=>{});
  $("#addall").onclick=async e=>{const b=e.currentTarget;busy(b,1);try{const list=await call("apps");let n=0;
    for(const a of list.filter(a=>a.found&&!a.added&&a.auto)){await call("add_app",a.key);n++}
    cache.quick=null;toast(n?`Added to ${n} app(s). Restart them to see PowerBI-Bridge.`:"Already added to every app found.");overview(m)}finally{busy(b,0)}};
  const card=(id,k)=>`<div class="card stat" id="${id}"><div class="k">${k}</div><div class="v"><span class="spin"></span></div><div class="d">&nbsp;</div></div>`;
  $("#stats").innerHTML=card("c1","Power BI Desktop")+card("c2","AI apps")+card("c3","Setup")+card("c4","Projects found");
  const fill=(id,v,d)=>{const c=$("#"+id); if(c){c.querySelector(".v").innerHTML=v;c.querySelector(".d").innerHTML=d}};
  call("reports").then(rep=>{cache.projects=rep.projects;
    fill("c1",`${rep.open.length} open`,rep.open.length?rep.open.map(o=>esc(o.report)).join(", "):"No report open");
    fill("c4",rep.projects.length,".pbip files in Documents, Desktop, OneDrive, Downloads")}).catch(()=>fill("c1","?","Could not read"));
  call("apps").then(list=>{const found=list.filter(a=>a.found),added=found.filter(a=>a.added),con=added.filter(a=>a.connected),
      restart=added.filter(a=>a.running&&!a.connected);
    fill("c2",`${con.length} connected`,(added.length?`Added to ${added.map(a=>esc(SHORT(a.label))).join(", ")}.`:"Not added to any app yet.")
      +(restart.length?` <b>Restart ${restart.map(a=>esc(SHORT(a.label))).join(", ")}</b> to connect.`:""))}).catch(()=>fill("c2","?",""));
  (cache.quick?Promise.resolve(cache.quick):call("doctor",true)).then(doc=>{cache.quick=doc;const st=PILL[doc.overall];
    const n=doc.checks.filter(c=>c.status!=="ok").length;
    fill("c3",`<span class="pill ${st[0]}">${st[1]}</span>`,n?`${n} item(s) to look at, see Setup check`:"Everything needed is in place")}).catch(()=>fill("c3","?","Could not run the check"));
}

const SHORT=l=>l.split(" (")[0];
function connPill(a,lv){   // what the user cares about: is the app using PowerBI-Bridge right now?
  const run=lv?lv.running.includes(a.key):a.running, con=lv?lv.connected.includes(a.key):a.connected;
  if(!a.added) return '<span class="pill off">Not added</span>';
  if(con) return '<span class="pill ok">Connected</span>';
  if(run) return `<span class="pill warn">Restart ${esc(SHORT(a.label))}</span>`;
  return `<span class="pill ok">Added</span><div class="small muted">connects when ${esc(SHORT(a.label))} starts</div>`;
}
let livePoll=null;
async function apps(m){
  m.innerHTML=`<h1>AI apps</h1><p class="sub">Add PowerBI-Bridge to an app, then restart that app (apps read their MCP settings only when they start). Every app gets all tools. The status updates by itself.</p><div id="t">${loading("Looking for apps...")}</div>`;
  const list=await call("apps");
  $("#t").innerHTML=`<table><tr><th>App</th><th>On this PC</th><th class="nw">PowerBI-Bridge</th><th>Tools</th><th></th></tr>${list.map(a=>`
   <tr><td><b>${esc(a.label)}</b>${a.config?`<div class="small muted mono">${esc(a.config)}</div>`:""}</td>
   <td>${a.found?'<span class="pill ok">Found</span>':'<span class="pill off">Not found</span>'}</td>
   <td id="st-${a.key}">${connPill(a)}${a.via==="extension"?'<div class="small muted">as a Claude extension</div>':""}</td>
   <td class="small nw">${esc(a.tools)}</td>
   <td style="text-align:right">${a.via==="extension"?'<span class="small muted">Manage it in Claude:<br>Settings &gt; Extensions</span>':
     a.added&&a.oldSettings?`<button class="btn primary" data-add="${a.key}">Update</button><div class="small muted">old settings found</div>`:
     a.added?`<button class="btn danger" data-rm="${a.key}">Remove</button>`:`<button class="btn primary" data-add="${a.key}" ${a.found?"":"disabled"}>Add</button>`}</td></tr>`).join("")}</table>
   <div class="card" style="margin-top:14px"><div class="row"><div><b>Another AI app?</b><div class="small muted">Copy the MCP settings and paste them into that app's MCP configuration.</div></div>
   <span class="spacer"></span><button class="btn" id="cpj">Copy MCP JSON</button></div></div>`;
  $("#cpj").onclick=async e=>{busy(e.currentTarget,1);try{await call("mcp_json");toast("Copied. Paste it into the app's MCP settings, then restart the app.")}finally{busy(e.currentTarget,0)}};
  m.querySelectorAll("[data-add]").forEach(b=>b.onclick=async()=>{busy(b,1);try{await call("add_app",b.dataset.add);toast("Added. Restart the app to see PowerBI-Bridge.");apps(m)}finally{busy(b,0)}});
  m.querySelectorAll("[data-rm]").forEach(b=>b.onclick=async()=>{if(!await confirmBox("Remove PowerBI-Bridge from this app? Its config file is backed up first.","Remove"))return;
    busy(b,1);try{await call("remove_app",b.dataset.rm);toast("Removed.");apps(m)}finally{busy(b,0)}});
  clearInterval(livePoll);
  livePoll=setInterval(async()=>{if(page!=="apps"){clearInterval(livePoll);return}
    try{const lv=await call("live");for(const a of list){const c=$("#st-"+a.key);if(c)c.innerHTML=connPill(a,lv)+(a.via==="extension"?'<div class="small muted">as a Claude extension</div>':"")}}catch(e){}},4000);
}

async function setup(m){
  m.innerHTML=`<div class="row"><div><h1>Setup check</h1><p class="sub">Everything PowerBI-Bridge needs on this PC, and how to fix what is missing.</p></div>
  <span class="spacer"></span><button class="btn primary" id="re">Check again</button></div><div id="t">${loading("Checking this PC (about 5 seconds)...")}</div>`;
  const run=async()=>{$("#t").innerHTML=loading("Checking this PC (about 5 seconds)...");const d=await call("doctor",false);cache.quick=null;
    $("#t").innerHTML=`<table><tr><th style="width:110px">Status</th><th>Check</th><th>Result</th></tr>${d.checks.map(c=>`
     <tr><td><span class="pill ${PILL[c.status][0]}">${PILL[c.status][1]}</span></td><td><b>${esc(c.check)}</b></td>
     <td>${esc(c.detail)}${c.fix?`<div class="fix">Fix: ${esc(c.fix)}</div>`:""}</td></tr>`).join("")}</table>`};
  $("#re").onclick=async e=>{busy(e.currentTarget,1);try{await run()}finally{busy(e.currentTarget,0)}};
  await run();
}

async function reports(m){
  m.innerHTML=`<h1>Reports</h1><p class="sub">Power BI projects (.pbip) on this PC. AI apps work on the report that is open in Power BI Desktop.</p><div id="t">${loading("Finding projects...")}</div>`;
  const r=await call("reports"); cache.projects=r.projects;
  const pbix=(r.pbix||[]).length?`<div class="card" style="margin-bottom:14px;border-left:4px solid #E8A33D"><b>${r.pbix.map(o=>esc(o.report)).join(", ")} is a .pbix file</b>
   <div class="small" style="margin-top:6px">AI apps can change its model (measures, tables, DAX) as it is. To let them build and edit pages and visuals, save it once as a Power BI Project:</div>
   <ol class="small" style="margin:6px 0 0 18px"><li>In Power BI Desktop: File &gt; Options and settings &gt; Options &gt; Preview features: tick <b>Power BI Project (.pbip) save option</b> and <b>Store reports using enhanced metadata format (PBIR)</b> if they are listed.</li>
   <li>File &gt; Save as &gt; Save as type <b>Power BI project files (*.pbip)</b>. Then use the .pbip file.</li></ol></div>`:"";
  $("#t").innerHTML=pbix+(r.projects.length?`<table><tr><th>Project</th><th>Status</th><th></th></tr>${r.projects.map(p=>`
   <tr><td><b>${esc(p.name)}</b><div class="small muted mono">${esc(p.folder)}</div></td>
   <td>${p.open?'<span class="pill ok">Open in Desktop</span>':'<span class="pill off">Closed</span>'}</td>
   <td style="text-align:right" class="row"><span class="spacer"></span><button class="btn" data-f="${esc(p.path)}">Folder</button>
   ${p.open?`<button class="btn" data-c="${esc(p.name)}">Save and close</button>`:`<button class="btn primary" data-o="${esc(p.path)}">Open</button>`}</td></tr>`).join("")}</table>`
   :`<div class="card empty">No .pbip projects found in Documents, Desktop, OneDrive or Downloads.<br>Save a report as a Power BI Project (File > Save as > .pbip).</div>`);
  m.querySelectorAll("[data-f]").forEach(b=>b.onclick=()=>call("open_folder",b.dataset.f));
  m.querySelectorAll("[data-o]").forEach(b=>b.onclick=async()=>{busy(b,1);toast("Opening in Power BI Desktop (up to a minute)...");try{toast(await call("open_report",b.dataset.o));reports(m)}finally{busy(b,0)}});
  m.querySelectorAll("[data-c]").forEach(b=>b.onclick=async()=>{busy(b,1);try{toast(await call("close_report",b.dataset.c));reports(m)}finally{busy(b,0)}});
}

async function backups(m){
  m.innerHTML=`<h1>Backups</h1><p class="sub">A backup of the report pages is made before every edit. Restore one to undo changes (the current state is backed up first).</p>
   <div class="row" style="margin-bottom:14px"><select id="sel"></select></div><div id="t">${loading("Finding projects...")}</div>`;
  const projects = cache.projects || (await call("reports")).projects; cache.projects=projects;
  if(!projects.length){$("#t").innerHTML='<div class="card empty">No .pbip projects found.</div>';return}
  $("#sel").innerHTML=projects.map(p=>`<option value="${esc(p.path)}">${esc(p.name)} - ${esc(p.folder)}</option>`).join("");
  if(cache.sel) $("#sel").value=cache.sel;
  const load=async()=>{cache.sel=$("#sel").value;$("#t").innerHTML=loading("Reading backups...");const list=await call("backups",cache.sel);
    $("#t").innerHTML=list.length?`<table><tr><th>When</th><th>Before</th><th></th></tr>${list.map(b=>`<tr><td>${esc(b.when)}</td><td>${esc(b.what)}</td>
     <td style="text-align:right"><button class="btn" data-r="${esc(b.id)}">Restore</button></td></tr>`).join("")}</table>`
     :'<div class="card empty">No backups yet. They appear after the first report edit.</div>';
    m.querySelectorAll("[data-r]").forEach(b=>b.onclick=async()=>{if(!await confirmBox(`Restore the report pages to the backup from <b>${esc(b.closest("tr").cells[0].textContent)}</b>?<br><span class="muted small">The data model is not changed. The current pages are backed up first, so you can undo this.</span>`,"Restore"))return;
      busy(b,1);try{toast(await call("rollback",cache.sel,b.dataset.r));load()}finally{busy(b,0)}})};
  $("#sel").onchange=load; load();
}

window.addEventListener("pywebviewready", async()=>{api=window.pywebview.api;const i=await call("info");$("#ver").textContent="Version "+i.version;document.querySelector('nav button[data-p="__START__"]').click()});
</script></body></html>
"""
