"use strict";
/* ============================================================
   Trip sync — optional account + sync with the backend server
   ============================================================
   The library in localStorage (TripStore) stays the working copy, so
   everything works offline and on plain static hosting, where there is
   no server and the account button never appears. Signed in, each
   linked trip is mirrored to the account:

     links[name] = {id, version, role, dirty, rev}
       id       the trip's server id (chosen here, so a retried create is safe)
       version  the server version this copy is based on; 0 = never uploaded
       dirty    saved here since that version
       rev      counts local saves, to notice one made during a request

   Nothing is overwritten silently: when a trip changed both here and on
   the server, the server's version keeps the name and this browser's
   version becomes a new "(conflict copy)" trip.

   Trips that were in the browser before signing in are not uploaded
   until the user asks for it.
   ============================================================ */
const TripSync=(()=>{
  const KEY='tripviz.sync', API='api/v1/';
  const btn=$('#acctBtn');
  let user=null, status='idle', errors=[];
  let timer=null, running=null, again=false, notes=[];
  let onUpdate=()=>{};
  let shown={name:'',version:null};   // the copy this page has on screen

  /* ---------- link state (shared between tabs, so always read fresh) ---------- */
  function read(){
    let s=null; try{ s=JSON.parse(localStorage.getItem(KEY)); }catch(e){}
    return Object.assign({userId:'',links:{},deleted:[],hidden:[]},s);
  }
  function mutate(fn){ const s=read(); fn(s); localStorage.setItem(KEY,JSON.stringify(s)); }
  const link=name=>read().links[name]||null;
  const localOnly=()=>{ const l=read().links; return TripStore.names().filter(n=>!l[n]); };
  function uuid(){
    if(crypto.randomUUID) return crypto.randomUUID();   // missing on plain-http LAN addresses
    const b=crypto.getRandomValues(new Uint8Array(16)); b[6]=b[6]&15|64; b[8]=b[8]&63|128;
    return [...b].map((x,i)=>([4,6,8,10].includes(i)?'-':'')+x.toString(16).padStart(2,'0')).join('');
  }
  function uniqueName(base){
    let n=base, i=2;
    while(TripStore.get(n)) n=base+' ('+(i++)+')';
    return n;
  }
  /* same trip, ignoring key order, empty fields and defaults the server fills in */
  function sameTrip(a,b){
    const canon=v=>Array.isArray(v)? v.map(canon) : v&&typeof v==='object'?
      Object.fromEntries(Object.keys(v).sort().filter(k=>v[k]!=null&&v[k]!=='').map(k=>[k,canon(v[k])])) : v;
    const full=c=>canon(Object.assign({},c,{
      legs:(c.legs||[]).map(x=>Object.assign({mode:'flight'},x)),
      stays:c.stays||[],
      events:(c.events||[]).map(x=>Object.assign({kind:'activity'},x))}));
    return JSON.stringify(full(a))===JSON.stringify(full(b));
  }

  /* ---------- requests ---------- */
  async function api(method,path,body){
    let r, data=null;
    try{
      r=await fetch(API+path,{method,credentials:'same-origin',cache:'no-store',
        headers:body?{'Content-Type':'application/json'}:{}, body:body?JSON.stringify(body):undefined});
    }catch(e){ throw Object.assign(new Error('Can’t reach the server.'),{offline:true}); }
    try{ data=await r.json(); }catch(e){}
    if(!r.ok || !data) throw Object.assign(new Error(data&&data.message||'The server had a problem ('+r.status+').'),
      {status:r.status, code:data&&data.error});
    return data;
  }
  async function fetchTrip(id){
    const t=(await api('GET','trips/'+id)).trip;
    // a plan with only city stops has no legs yet; the server can draw it as unbooked gaps
    if(!(t.config.legs||[]).some(l=>!l.deleted) && (t.stops||[]).length>1)
      t.config=await api('GET','trips/'+id+'/viewer-config');
    return t;
  }

  /* ---------- one trip ---------- */
  function store(name,t){
    TripStore.put(name,t.config);
    mutate(s=>{ s.links[name]={id:t.id, version:t.version, role:t.role, dirty:false, rev:(s.links[name]||{}).rev||0}; });
  }
  async function pull(name,id){
    const rev=(link(name)||{}).rev;
    const t=await fetchTrip(id);
    if((link(name)||{}).rev!==rev){ again=true; return; }   // saved here meanwhile: compare again next time
    store(name,t);
  }
  async function push(name){
    const l=link(name), cfg=TripStore.get(name);
    if(assignIds(cfg)) TripStore.put(name,cfg);
    const body={config:cfg, title:cfg.title||name};
    if(l.role==='owner') body.name=name;
    let t;
    try{
      t=(await (l.version? api('PUT','trips/'+l.id,Object.assign(body,{base_version:l.version}))
                         : api('POST','trips',Object.assign(body,{id:l.id})))).trip;
    }catch(e){
      if(e.offline || e.status===401 || e.status>=500) throw e;
      if(e.status===409){   // someone else got there first
        if(e.code==='id_taken') mutate(s=>{ if(s.links[name]) s.links[name].id=uuid(); });
        again=true;
      } else errors.push('“'+name+'” was not synced: '+e.message);
      return;
    }
    mutate(s=>{
      const k=s.links[name]; if(!k || k.id!==l.id) return;
      k.version=t.version; k.role=t.role;
      if(k.rev===l.rev) k.dirty=false; else again=true;
    });
    if(shown.name===name && shown.version===l.version) shown.version=t.version;
  }
  async function keepBoth(name,id){
    const rev=link(name).rev, t=await fetchTrip(id), l=link(name);
    if(!l || l.rev!==rev){ again=true; return; }
    const mine=TripStore.get(name);
    if(sameTrip(mine,t.config)){ store(name,t); return; }
    const readOnly=t.role==='viewer';
    const copy=uniqueName(name+(readOnly?' (my copy)':' (conflict copy)'));
    TripStore.put(copy,mine);
    mutate(s=>{ s.links[copy]={id:uuid(), version:0, role:'owner', dirty:true, rev:1}; });
    store(name,t);
    notes.push(readOnly? '“'+name+'” is shared with you as view-only, so your changes were saved as “'+copy+'”.'
                       : '“'+name+'” was also changed somewhere else. Your version was saved as “'+copy+'”.');
    await push(copy);
  }
  async function syncTrip(name,remote){
    const l=link(name); if(!l) return;
    if(!TripStore.get(name)){ mutate(s=>{ delete s.links[name]; }); return; }
    const r=remote.get(l.id);
    remote.delete(l.id);
    if(!r){
      if(l.version && !l.dirty){
        TripStore.drop(name);
        mutate(s=>{ delete s.links[name]; });
        notes.push('“'+name+'” is no longer in your account, so it was removed here too.');
        return;
      }
      // deleted or unshared elsewhere but edited here: keep the edits as a new trip
      if(l.version) mutate(s=>{ Object.assign(s.links[name],{id:uuid(), version:0, role:'owner'}); });
      return push(name);
    }
    if(!l.dirty){ if(r.version!==l.version) await pull(name,r.id); return; }
    if(r.role!=='viewer' && r.version===l.version) return push(name);
    return keepBoth(name,r.id);
  }

  /* ---------- the whole library ---------- */
  async function run(){
    const remote=new Map((await api('GET','trips')).trips.map(t=>[t.id,t]));
    for(const id of read().deleted){
      if(remote.has(id)){
        try{ await api('DELETE','trips/'+id); }
        catch(e){ if(e.status!==404 && e.status!==403) throw e; }
      }
      remote.delete(id);
      mutate(s=>{ s.deleted=s.deleted.filter(x=>x!==id); });
    }
    for(const name of Object.keys(read().links)) await syncTrip(name,remote);
    const {hidden,links,deleted}=read(), known=new Set(Object.values(links).map(l=>l.id).concat(hidden,deleted));
    let added=0;
    for(const t of remote.values()){
      if(known.has(t.id)) continue;
      await pull(uniqueName(t.name||t.title),t.id);
      added++;
    }
    if(added) notes.push(added+' trip'+(added===1?'':'s')+' added from your account.');
  }
  function sync(){
    clearTimeout(timer); timer=null;
    if(!user) return Promise.resolve();
    if(running){ again=true; return running; }
    running=(async()=>{
      errors=[]; setStatus('syncing');
      try{
        // one tab at a time
        await (navigator.locks? navigator.locks.request(KEY,run) : run());
        setStatus(errors.length?'problem':'ok');
      }catch(e){
        if(e.status===401){ user=null; setStatus('idle'); }
        else if(e.offline){ setStatus('offline'); schedule(30000); }
        else { errors.push(e.message); setStatus('problem'); }
      }
      running=null;
      const n=notes; notes=[];
      onUpdate(n);
      if(again){ again=false; schedule(); }
    })();
    return running;
  }
  function schedule(ms){ clearTimeout(timer); timer=setTimeout(sync,ms||700); }

  /* ---------- the page and the library tell us what happens ---------- */
  function opened(name){ const l=link(name); shown={name, version:l?l.version:null}; }
  TripStore.onChange=(type,name,isNew)=>{
    if(type==='remove') mutate(s=>{
      const l=s.links[name]; if(!l) return;
      delete s.links[name];
      (l.role==='owner'? s.deleted : s.hidden).push(l.id);
    });
    else {
      mutate(s=>{
        let l=s.links[name];
        if(!l){
          if(!isNew || !s.userId) return;   // a trip that was only in this browser stays that way
          l=s.links[name]={id:uuid(), version:0, role:'owner', rev:0};
        }
        // the page may have been editing an older copy than the one just replaced
        if(shown.name===name && shown.version!=null) l.version=Math.min(l.version,shown.version);
        l.dirty=true; l.rev=(l.rev||0)+1;
      });
      opened(name);
    }
    if(user) schedule();
  };

  /* ---------- account ---------- */
  function setUser(u){
    user=u;
    if(read().userId!==u.id){ leaveAccount(); mutate(s=>{ s.userId=u.id; }); }
  }
  /* synced trips leave this browser with the account; unsynced work stays, as browser-only trips */
  function leaveAccount(){
    const {links}=read();
    Object.keys(links).forEach(n=>{ if(!links[n].dirty) TripStore.drop(n); });
    localStorage.removeItem(KEY);
    shown={name:'',version:null};
  }
  async function signIn(path,email,password){
    setUser((await api('POST','auth/'+path,{email,password,session:true,device_name:'Web browser'})).user);
    await sync();
  }
  async function signOut(){
    await sync();
    if(user) await api('POST','auth/logout');
    user=null;
    leaveAccount();
    setStatus('idle');
    onUpdate([]);
  }
  function uploadLocal(){
    const names=localOnly();
    mutate(s=>names.forEach(n=>{ s.links[n]={id:uuid(), version:0, role:'owner', dirty:true, rev:1}; }));
    return sync();
  }

  /* ---------- account button + dialog ---------- */
  const LABEL={idle:'Synced', ok:'Synced', syncing:'Syncing…', offline:'Offline', problem:'Sync problem'};
  const DETAIL={idle:'', ok:'All your account’s trips are up to date.', syncing:'Syncing…',
    offline:'Can’t reach the server. Your changes are saved in this browser and will sync later.', problem:''};
  const plural=n=>n+' trip'+(n===1?'':'s');
  let dlg=null, busy=false;

  function setStatus(s){
    status=s;
    const label=user? LABEL[s] : 'Sign in';
    btn.innerHTML='<i class="sync-dot '+(user?s:'out')+'"></i><span class="lbl">'+esc(label)+'</span>';
    btn.title=user? 'Account: '+user.email+' ('+label.toLowerCase()+')' : 'Sign in to use your trips on other devices';
    btn.setAttribute('aria-label',btn.title);
    if(dlg && dlg.open && user) renderDialog();
  }
  function renderDialog(err){
    const msg=err? '<p class="acct-err" role="alert">'+esc(err)+'</p>' : '';
    if(!user){
      dlg.innerHTML='<form><h2 id="acctTitle">Sign in to sync</h2>'+
        '<p>Trips are saved in this browser. With an account they are also stored on the server, so you can open them on your other devices.</p>'+
        '<label>Email<input name="email" type="email" autocomplete="username" required></label>'+
        '<label>Password<input name="password" type="password" autocomplete="current-password" minlength="8" required></label>'+msg+
        '<div class="acct-row"><button type="button" data-act="close">Cancel</button><span></span>'+
        '<button type="submit" value="register">Create account</button><button type="submit" value="login" class="primary">Sign in</button></div></form>';
      return;
    }
    const local=localOnly();
    dlg.innerHTML='<form><h2 id="acctTitle">Your account</h2><p>Signed in as <b>'+esc(user.email)+'</b></p>'+
      '<p class="acct-status"><i class="sync-dot '+status+'"></i>'+esc(errors.join(' ')||DETAIL[status])+'</p>'+
      (local.length? '<div class="acct-local"><p>'+plural(local.length)+' only in this browser: '+esc(local.join(', '))+'</p>'+
        '<button type="button" data-act="upload">Upload to your account</button></div>' : '')+msg+
      '<p class="acct-note">Signing out removes synced trips from this browser. They stay in your account.</p>'+
      '<div class="acct-row"><button type="button" data-act="signout">Sign out</button><span></span>'+
      '<button type="button" data-act="sync">Sync now</button><button type="button" data-act="close" class="primary">Done</button></div></form>';
  }
  async function act(fn){
    if(busy) return;
    busy=true; dlg.classList.add('busy');
    let err='';
    try{ await fn(); }catch(e){ err=e.message; }
    busy=false; dlg.classList.remove('busy');
    if(!err || user) renderDialog(err);
    else {   // keep what was typed
      const f=$('form',dlg), typed=[f.email.value,f.password.value];
      renderDialog(err);
      [$('form',dlg).email.value,$('form',dlg).password.value]=typed;
    }
  }
  function openDialog(){
    if(!dlg){
      document.head.insertAdjacentHTML('beforeend','<style>'+
        '.acct{width:min(400px,calc(100vw - 24px));padding:0;border:1px solid #243050;border-radius:16px;background:#16213a;color:#e8eeff;box-shadow:0 20px 60px rgba(0,0,0,.6)}'+
        '.acct::backdrop{background:rgba(5,8,18,.62)}.acct form{padding:18px 20px;display:grid;gap:11px;font-size:13px}'+
        '.acct h2{margin:0;font-size:17px}.acct p{margin:0;color:#9dabc9;overflow-wrap:anywhere}.acct b{color:#e8eeff}'+
        '.acct label{display:grid;gap:4px;font-size:12px;color:#9dabc9}'+
        '.acct input{font:inherit;font-size:16px;color:#e8eeff;background:#0b1226;border:1px solid #243050;border-radius:9px;padding:8px 10px;width:100%}'+
        '.acct input:focus{outline:none;border-color:#4a5f96}'+
        '.acct button{padding:8px 13px;border-radius:9px;border:1px solid #243050;background:rgba(255,255,255,.05);font-size:13px}'+
        '.acct button:hover{border-color:#4a5f96}.acct button.primary{background:#f7b955;border-color:transparent;color:#1a1206;font-weight:650}'+
        '.acct-row{display:flex;gap:8px;margin-top:4px}.acct-row span{flex:1}.acct.busy button{opacity:.5;pointer-events:none}'+
        '.acct .acct-err{color:#fecdd3}.acct .acct-note{font-size:11.5px;color:#7d8cad}'+
        '.acct-local{display:grid;gap:8px;justify-items:start;padding:10px 12px;border:1px solid #243050;border-radius:10px}'+
        '</style>');
      dlg=document.createElement('dialog');
      dlg.className='acct'; dlg.setAttribute('aria-labelledby','acctTitle');
      document.body.appendChild(dlg);
      dlg.addEventListener('keydown',e=>e.stopPropagation());   // the viewer has page-wide shortcuts
      dlg.addEventListener('submit',e=>{
        e.preventDefault();
        const f=e.target, how=e.submitter? e.submitter.value : 'login';
        if(!user) act(()=>signIn(how,f.email.value.trim(),f.password.value));
      });
      dlg.addEventListener('click',e=>{
        const b=e.target.closest('[data-act]');
        if(e.target===dlg || (b && b.dataset.act==='close')) dlg.close();
        else if(b) act({sync, upload:uploadLocal, signout:signOut}[b.dataset.act]);
      });
    }
    renderDialog();
    dlg.showModal();
  }

  /* update(notes) is called after every sync and whenever another tab changes the library:
     the page should then show the stored copy, unless that would discard unsaved typing */
  async function init(update){
    onUpdate=update;
    addEventListener('storage',e=>{ if(e.key===KEY || e.key===TripStore.KEY) onUpdate([]); });
    await connect();
  }
  async function connect(){
    let session;
    try{ session=await api('GET','auth/session'); if(!('user' in session)) return; }
    catch(e){
      // static hosting answers with an error page: no account features there
      if(e.offline && read().userId) addEventListener('online',connect,{once:true});
      return;
    }
    btn.hidden=false;
    btn.addEventListener('click',openDialog);
    if(session.user) setUser(session.user);
    setStatus('idle');
    addEventListener('online',sync);
    document.addEventListener('visibilitychange',()=>{ if(!document.hidden) sync(); });
    await sync();
  }
  /* 'none': no server (static hosting), 'out': signed out, 'in': signed in */
  const state=()=>btn.hidden? 'none' : user? 'in' : 'out';
  return {init, opened, link, api, state};
})();
