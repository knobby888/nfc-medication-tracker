/* Local, read-only live clock and dashboard refresh. */
(function(){
  "use strict";
  const DAY=86400000;
  function liveValues(clock,instant){
    const days=clock.target_ms===null?null:Math.max(0,(clock.target_ms-instant)/DAY);
    let average=clock.calendar_average, daily_cost=clock.calendar_daily_cost;
    if(clock.scheduled){
      if(clock.cycle_start_ms!==null){
        const elapsed=Math.max(1,(instant-clock.cycle_start_ms)/DAY);
        average=clock.cycle_use/elapsed; daily_cost=clock.cycle_cost/elapsed;
      }else{average=0;daily_cost=0;}
    }
    return {average,daily_cost,forecast_days:days,
      stock_days:average?clock.remaining/average:null,
      projected:days!==null&&average?clock.remaining-average*days:null,
      stock_delivery_ratio:days?clock.remaining/days:null};
  }
  function countdownParts(target,instant){
    let seconds=Math.max(0,Math.ceil((target-instant)/1000));
    const days=Math.floor(seconds/86400);seconds%=86400;
    const hours=Math.floor(seconds/3600);seconds%=3600;
    const minutes=Math.floor(seconds/60);seconds%=60;
    const pad=n=>String(n).padStart(2,"0");
    return {days:String(days),time:pad(hours)+"h "+pad(minutes)+"m "+pad(seconds)+"s"};
  }
  if(typeof module!=="undefined"&&module.exports)module.exports={liveValues,countdownParts};
  if(typeof document==="undefined")return;
  const boot=document.getElementById("live-clock");
  if(!boot)return;
  let clock;
  try{clock=JSON.parse(boot.textContent);}catch(e){return;}
  const poll=boot.dataset.poll==="yes",statusURL=boot.dataset.statusUrl;
  let epoch=clock.now_ms,origin=performance.now(),pending=false,submitting=false,lastPoll=-Infinity;
  const status=document.getElementById("live-status");
  const gbp=new Intl.NumberFormat("en-GB",{style:"currency",currency:"GBP"});
  const grams=new Intl.NumberFormat("en-GB",{maximumFractionDigits:2});
  const daysFmt=new Intl.NumberFormat("en-GB",{minimumFractionDigits:1,maximumFractionDigits:1});
  function displayGram(n){return n===null?"—":grams.format(n)+"g";}
  function setText(el,value){if(el.textContent!==value)el.textContent=value;}
  function setStatus(value,stale){if(status){setText(status,value);status.dataset.stale=stale?"yes":"no";}}
  function instant(){return epoch+(performance.now()-origin);}
  function syncTime(ms){epoch=ms;origin=performance.now();}
  function tick(){
    const t=instant(),v=liveValues(clock,t);
    if(clock.target_ms!==null){
      const parts=countdownParts(clock.target_ms,t);
      document.querySelectorAll("[data-live-days]").forEach(el=>setText(el,parts.days));
      document.querySelectorAll("[data-live-time]").forEach(el=>setText(el,parts.time));
    }
    const vals={
      average:displayGram(v.average),
      daily_cost:gbp.format(v.daily_cost),
      stock_days:v.stock_days===null?"—":daysFmt.format(v.stock_days)+" days",
      projected:displayGram(v.projected===null?null:Math.max(0,v.projected)),
      shortfall:displayGram(v.projected!==null&&v.projected<0?-v.projected:null),
      stock_delivery_ratio:displayGram(v.stock_delivery_ratio)
    };
    document.querySelectorAll("[data-live-value]").forEach(el=>{
      if(Object.hasOwn(vals,el.dataset.liveValue))setText(el,vals[el.dataset.liveValue]);
    });
    document.querySelectorAll("[data-live-stock]").forEach(el=>{
      setText(el,displayGram(v.forecast_days?Number(el.dataset.liveStock)/v.forecast_days:null));
    });
    if(poll&&t>=clock.rollover_ms&&performance.now()-lastPoll>=4000)sync();
  }
  async function sync(){
    if(!poll||pending||submitting||document.hidden)return;
    pending=true;lastPoll=performance.now();
    try{
      const response=await fetch(statusURL,{cache:"no-store",credentials:"same-origin"});
      if(!response.ok)throw Error("Live status unavailable");
      const state=await response.json();
      if(!Number.isFinite(state.now_ms)||typeof state.revision!=="string")throw Error("Invalid status");
      syncTime(state.now_ms);
      if(state.revision!==clock.revision||state.today!==clock.today){
        // Only replace display regions, never an editable form or its input values.
        const page=await fetch(location.pathname+location.search,{cache:"no-store",credentials:"same-origin"});
        if(!page.ok)throw Error("Dashboard unavailable");
        const doc=new DOMParser().parseFromString(await page.text(),"text/html");
        const fresh=doc.getElementById("live-clock");
        if(!fresh)throw Error("Invalid dashboard");
        const nextClock=JSON.parse(fresh.textContent);
        if(!Number.isFinite(nextClock.now_ms))throw Error("Invalid clock");
        if(submitting)return;
        document.querySelectorAll("[data-live-region][id]").forEach(el=>{
          const updated=doc.getElementById(el.id);
          if(!updated)return;
          const opened=Array.from(el.querySelectorAll("details"),x=>x.open);
          el.replaceWith(updated);
          updated.querySelectorAll("details").forEach((x,i)=>{if(opened[i])x.open=true;});
        });
        clock=nextClock;syncTime(clock.now_ms);
      }
      setStatus("Live · updates every 5 seconds",false);
      tick();
    }catch(e){setStatus("Live updates paused · reconnecting",true);}
    finally{pending=false;}
  }
  // Stop fragment replacement while a normal form submission navigates away.
  document.addEventListener("submit",()=>{submitting=true;});
  window.addEventListener("pageshow",()=>{submitting=false;if(!document.hidden)sync();});
  document.addEventListener("visibilitychange",()=>{if(!document.hidden){tick();sync();}});
  tick();setInterval(tick,1000);
  if(poll){sync();setInterval(sync,5000);}
})();
