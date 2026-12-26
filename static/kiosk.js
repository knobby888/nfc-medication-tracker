/* Live, read-only wall display; no admin credentials, browser storage or external requests. */
(function(){
  "use strict";
  const formatG=new Intl.NumberFormat("en-GB",{maximumFractionDigits:2});
  const formatGBP=new Intl.NumberFormat("en-GB",{style:"currency",currency:"GBP"});
  const clockFmt=new Intl.DateTimeFormat("en-GB",{timeZone:"Europe/London",hour:"2-digit",minute:"2-digit",hourCycle:"h23"});
  const dateFmt=new Intl.DateTimeFormat("en-GB",{timeZone:"Europe/London",weekday:"long",day:"numeric",month:"long",year:"numeric"});
  const targetFmt=new Intl.DateTimeFormat("en-GB",{timeZone:"Europe/London",weekday:"short",day:"numeric",month:"short"});
  const gram=n=>n==null?"—":formatG.format(n)+"g";
  const money=n=>n==null?"—":formatGBP.format(n);
  function countdown(target,time){
    if(target==null)return {days:"—",time:"No schedule",date:"Set delivery schedule"};
    const sec=Math.max(0,Math.ceil((target-time)/1000));
    const pad=n=>String(n).padStart(2,"0");
    return {days:Math.floor(sec/86400)+"d",time:pad(Math.floor(sec%86400/3600))+"h "+pad(Math.floor(sec%3600/60))+"m "+pad(sec%60)+"s",date:targetFmt.format(new Date(target))};
  }
  function reorder(target,time){
    if(target==null)return {label:"No schedule",date:"—",ready:false};
    const c=countdown(target,time);
    return {label:time>=target?"Ready to reorder":c.days+" "+c.time,date:c.date,ready:time>=target};
  }
  if(typeof module!=="undefined"&&module.exports)module.exports={countdown,reorder};
  if(typeof document==="undefined")return;
  const boot=document.getElementById("kiosk-boot");
  if(!boot)return;
  let data=JSON.parse(boot.textContent),epoch=data.now_ms,origin=performance.now(),pending=false,lastGood=performance.now();
  const el=id=>document.getElementById(id);
  function text(id,value){const node=el(id);if(node&&node.textContent!==String(value))node.textContent=String(value);}
  function time(){return epoch+(performance.now()-origin);}
  function tick(){
    const t=time(),d=new Date(t),c=countdown(data.target_ms,t);
    text("local-time",clockFmt.format(d));text("local-date",dateFmt.format(d));text("delivery-days",c.days);text("delivery-time",c.time);text("delivery-date",c.date);
    const r=reorder(data.reorder_ms,t);text("reorder-count",r.label);text("reorder-date",r.date);const reminder=el("reorder-count");if(reminder)reminder.dataset.ready=String(r.ready);
    if(performance.now()-lastGood>20000)status("Offline · last known values",true);
  }
  function status(message,stale){text("connection-status",message);const dot=el("status-dot");if(dot)dot.dataset.stale=String(stale);}
  function render(){
    text("remaining",gram(data.remaining));text("stock-count",data.stock_count+" stocked container"+(data.stock_count===1?"":"s"));
    text("stock-value",money(data.stock_value)+" remaining value");text("today-use",gram(data.today_use));text("cycle-use",gram(data.cycle_use));text("daily-cost",money(data.daily_cost));text("daily-average",gram(data.average));text("stock-projected",gram(data.projected));text("cycle-usage-value",money(data.cycle_usage_value));
    text("cycle-day",data.cycle_day==null?"No cycle":"Day "+data.cycle_day+" of 28");
    const progress=el("cycle-progress");if(progress)progress.value=data.cycle_day||0;
    const list=el("jar-list");if(list&&Array.isArray(data.jars)){
      // The names are text nodes, not interpolated HTML.
      const nodes=data.jars.map(jar=>{
        const row=document.createElement("div");row.className="jar-row"+(jar.remaining<=2?" low":"");
        const name=document.createElement("div");name.className="jar-name";name.textContent=jar.name;name.title=jar.name;
        const bar=document.createElement("progress");bar.max=jar.capacity;bar.value=jar.remaining;bar.setAttribute("aria-label",jar.name+" remaining stock");
        const weight=document.createElement("strong");weight.className="jar-weight";weight.textContent=gram(jar.remaining);
        row.append(name,weight,bar);return row;
      });
      if(!nodes.length){const p=document.createElement("p");p.className="no-jars";p.textContent="No stocked containers";nodes.push(p);}
      list.replaceChildren(...nodes);
    }
    tick();
  }
  async function refresh(){
    if(pending||document.hidden)return;
    pending=true;
    try{
      const response=await fetch(boot.dataset.statusUrl,{cache:"no-store",credentials:"same-origin",referrerPolicy:"no-referrer"});
      if(!response.ok){
        if(response.status===404||response.status===401||response.status===403){
          status("Kiosk link unavailable · contact administrator",true);
          // A revoked link must not leave private figures displayed indefinitely.
          document.querySelectorAll(".hero-grid,.quick-metrics,.jar-section").forEach(n=>n.hidden=true);
          return;
        }
        throw Error("disconnected");
      }
      const fresh=await response.json();if(!Number.isFinite(fresh.now_ms)||!Number.isFinite(fresh.remaining))throw Error("invalid display data");
      data=fresh;epoch=data.now_ms;origin=performance.now();lastGood=origin;
      document.querySelectorAll(".hero-grid,.quick-metrics,.jar-section").forEach(n=>n.hidden=false);
      render();status("Live · updates every 5 seconds",false);
    }catch(e){status("Disconnected · reconnecting",true);}
    finally{pending=false;}
  }
  render();setInterval(tick,1000);status("Connecting…",false);refresh();setInterval(refresh,5000);
  document.addEventListener("visibilitychange",()=>{if(!document.hidden){tick();refresh();}});
})();
