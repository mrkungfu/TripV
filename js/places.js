"use strict";
/* ============================================================
   Lookups for the "add" form: flights, airports, cities, hotels
   and sights, and matching what they return to the trip's places.
   ============================================================
   Signed in, the answers come from the backend (flight providers,
   the OurAirports catalog, Google Maps). Signed out only the airport
   catalog is open; on static hosting the built-in AIRPORTS and CITIES
   tables in trip-core.js are all there is.

   A "place" here has the config's own shape {n, r, cc, lat, lon, off}.
   `guess` marks a UTC offset that was estimated, so the form can ask.
   ============================================================ */
const Places=(()=>{
  /* the short country names the built-in tables and the demo trip use */
  const SHORT={US:'USA', GB:'UK', AE:'UAE', HK:'Hong Kong', MO:'Macao'};
  let names=null; try{ names=new Intl.DisplayNames(['en'],{type:'region'}); }catch(e){}
  const norm=s=>String(s==null?'':s).normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase().replace(/[^\p{L}\p{N}]+/gu,'');
  const isServer=()=>TripSync.state()!=='none', signedIn=()=>TripSync.state()==='in';
  const enc=encodeURIComponent;

  /* a country is written the way the trip already writes it, so counts and domestic/international checks hold */
  function country(code,trip){
    let full=code; try{ full=names&&code? names.of(code) : code; }catch(e){}
    const short=SHORT[code]||full, all=[code,full,short].map(norm);
    const used=Object.values(trip).find(P=>P.cc && all.includes(norm(P.cc)));
    return used? used.cc : short;
  }
  function builtInCity(name){
    const n=norm(name);
    const k=Object.keys(CITIES).find(c=>[c].concat(CITIES[c].aka||[]).some(a=>norm(a)===n));
    return k? Object.assign({n:k},CITIES[k]) : null;
  }
  const estimate=lon=>Math.round(lon/15)*60;
  function toPlace(c,trip){
    const cc=c.cc||country(c.country_code||'',trip), known=builtInCity(c.name);
    const p={n:c.name, r:c.region && norm(c.region)!==norm(c.name)? c.region+', '+cc : cc, cc, lat:+(+c.lat).toFixed(5), lon:+(+c.lon).toFixed(5)};
    if(c.utc_offset!=null) p.off=c.utc_offset;
    else { p.off=known && haversine(known,p)<150? known.off : estimate(p.lon); p.guess=true; }
    return p;
  }

  /* the trip place that p belongs to: the same name nearby, else the closest one within km of any of the points */
  function match(trip,p,km,also){
    const pts=[p].concat(also||[]), keys=Object.keys(trip);
    const d=k=>Math.min(...pts.map(q=>haversine(trip[k],q)));
    const same=keys.find(k=>norm(trip[k].n)===norm(p.n) && d(k)<300);
    if(same) return same;
    const near=keys.filter(k=>d(k)<=km).sort((a,b)=>d(a)-d(b));
    return near[0]||null;
  }
  function newKey(trip,name){
    const base=norm(name).replace(/[^a-z0-9]/g,'').slice(0,12)||'place';
    let k=base, i=2;
    while(trip[k]) k=base+(i++);
    return k;
  }

  /* "DL 1070" → {number}, "SEA NRT" / "SEA → NRT" / "sea-nrt" → {codes}, anything else → null */
  function parseFlight(s){
    const t=String(s||'').trim().toUpperCase();
    let m=t.match(/^([A-Z]{3})(?:\s*(?:→|->|–|—|-|\/)\s*|\s+TO\s+|\s+)([A-Z]{3})$/);
    if(m) return {codes:[m[1],m[2]]};
    m=t.match(/^([A-Z]{3}|[A-Z][A-Z0-9]|[0-9][A-Z])[\s-]*(\d{1,4})$/);
    return m? {number:m[1]+m[2]} : null;
  }

  /* ---------- requests ---------- */
  const signInHint=what=>isServer()? 'Sign in to '+what+'.' : 'This page isn’t running on the trip server, so it can’t '+what+'.';
  function fromAirport(a,trip){
    return {code:a.code, name:a.name, lat:a.lat, lon:a.lon, off:a.utc_offset, place:toPlace(a.city,trip)};
  }
  async function flight(number,date,trip){
    if(!signedIn()) throw new Error(signInHint('look up flight numbers')+' You can enter the airports instead, e.g. SEA NRT.');
    let it;
    try{ it=(await TripSync.api('GET','flights/'+enc(number)+'?itinerary=1&date='+enc(date))).itinerary; }
    catch(e){
      throw new Error(e.status===503? 'The server has no flight data provider set up yet, so flight numbers can’t be looked up. Enter the airports instead, e.g. SEA NRT.' :
        e.status===404? 'No flight '+number+' found on '+date+'. Check the number and the departure date, or enter the airports, e.g. SEA NRT.' :
        e.status===429? 'The flight lookup limit has been reached. Enter the airports instead, e.g. SEA NRT.' :
        e.offline? e.message : 'The flight lookup failed. Try again, or enter the airports, e.g. SEA NRT.');
    }
    if(!it.origin || !it.destination) throw new Error('Found '+it.number+', but not where it flies. Enter the airports instead, e.g. SEA NRT.');
    return Object.assign({},it,{origin:fromAirport(it.origin,trip), destination:fromAirport(it.destination,trip)});
  }
  async function airport(code,at,trip){
    code=code.toUpperCase();
    const missing=()=>new Error('No airport with the code '+code+'.');
    if(isServer()){
      try{
        if(signedIn()) return fromAirport((await TripSync.api('GET','geo/airport/'+enc(code)+'?at='+enc(at||''))).airport,trip);
        const a=(await TripSync.api('GET','airports/'+enc(code))).airport;
        const city={name:a.city, country_code:a.iso_country, lat:a.latitude_deg, lon:a.longitude_deg};
        return {code, name:a.name, lat:city.lat, lon:city.lon, off:null, place:toPlace(city,trip)};
      }catch(e){ if(e.status===404) throw missing(); if(!AIRPORTS[code]) throw e; }
    }
    const b=AIRPORTS[code];
    if(!b) throw missing();
    return {code, name:b.n+' airport', lat:b.lat, lon:b.lon, off:null, place:{n:b.n, r:b.cc, cc:b.cc, lat:b.lat, lon:b.lon, off:b.off, guess:true}};
  }
  /* cities and airports matching q: {list:[{n, sub, place}|{n, sub, code}], note} */
  async function search(q,at,trip){
    const list=[], n=norm(q);
    let note='';
    const [cities,airports]=await Promise.all([
      signedIn()? TripSync.api('GET','geo/cities?q='+enc(q)+'&at='+enc(at||'')).then(r=>r.cities).catch(()=>{ note='City search isn’t available right now.'; return null; }) : null,
      isServer()? TripSync.api('GET','airports?scheduled=1&limit=5&q='+enc(q)).then(r=>r.airports).catch(()=>[]) :
        Object.keys(AIRPORTS).filter(c=>norm(c)===n || norm(AIRPORTS[c].n).includes(n)).slice(0,5)
          .map(c=>({iata_code:c, name:AIRPORTS[c].n+' airport', city:AIRPORTS[c].n, iso_country:AIRPORTS[c].cc}))
    ]);
    if(cities) cities.forEach(c=>{ const p=toPlace(c,trip); list.push({n:p.n, sub:p.r, place:p}); });
    else {
      Object.keys(CITIES).filter(c=>[c].concat(CITIES[c].aka||[]).some(a=>norm(a).startsWith(n))).slice(0,5).forEach(c=>{
        const b=CITIES[c];
        list.push({n:c, sub:b.cc, place:{n:c, r:b.cc, cc:b.cc, lat:b.lat, lon:b.lon, off:b.off, guess:true}});
      });
      if(!note) note=isServer()? 'Sign in to search every city, not just the ones with an airport.' : '';
    }
    airports.forEach(a=>list.push({n:a.iata_code+' · '+a.name, sub:'Airport for '+a.city, code:a.iata_code}));
    return {list, note};
  }
  /* hotels, restaurants and sights near a place */
  async function find(q,near){
    if(!signedIn()) throw new Error(signInHint('search Google Maps'));
    try{ return (await TripSync.api('GET','geo/places?q='+enc(q)+(near?'&lat='+near.lat+'&lon='+near.lon:''))).places.filter(p=>p.lat!=null); }
    catch(e){ throw new Error(e.offline? e.message : 'The map search isn’t available right now.'); }
  }
  /* the city a found hotel or sight is in, when the trip doesn't have it yet */
  async function cityOf(poi,at,trip){
    const c={name:poi.city||poi.name, country_code:poi.country_code, lat:poi.lat, lon:poi.lon};
    try{
      const hits=(await TripSync.api('GET','geo/cities?q='+enc(c.name+', '+c.country_code)+'&at='+enc(at||''))).cities;
      const hit=hits.find(h=>haversine(h,poi)<120);
      if(hit) return toPlace(hit,trip);
    }catch(e){}
    return toPlace(c,trip);
  }
  return {match, newKey, parseFlight, flight, airport, search, find, cityOf, norm};
})();
