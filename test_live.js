/* Run with node test_live.js. Uses synthetic timestamps only. */
const assert=require("node:assert/strict");
const {liveValues,countdownParts}=require("./static/live.js");
const day=86400000;
const clock={target_ms:28*day,cycle_start_ms:0,scheduled:true,cycle_use:10,cycle_cost:50,remaining:20,calendar_average:0,calendar_daily_cost:0};
const instant=10.5*day;
const v=liveValues(clock,instant);
assert.equal(v.forecast_days,17.5);
assert.equal(v.average,10/10.5);
assert.equal(v.daily_cost,50/10.5);
assert.equal(v.stock_delivery_ratio,20/17.5);
assert.deepEqual(countdownParts(clock.target_ms,instant),{days:"17",time:"12h 00m 00s"});
assert.deepEqual(countdownParts(clock.target_ms,clock.target_ms-1000),{days:"0",time:"00h 00m 01s"});
assert.deepEqual(countdownParts(clock.target_ms,clock.target_ms+1000),{days:"0",time:"00h 00m 00s"});
assert.equal(liveValues(clock,1000).average,10);
assert.equal(liveValues(clock,clock.target_ms).stock_delivery_ratio,null);
assert.equal(liveValues({...clock,target_ms:null},instant).forecast_days,null);
assert.ok(liveValues(clock,instant+3600000).stock_delivery_ratio>v.stock_delivery_ratio);
console.log("Live clock and fractional forecast tests passed.");

// Exercise the browser refresh controller with a minimal simulated DOM and fetch.
(async()=>{
  const vm=require("node:vm"),fs=require("node:fs");
  const old={...clock,now_ms:instant,rollover_ms:instant+day/2,today:"2030-01-15",revision:"old"};
  const fresh={...old,revision:"new",remaining:19.5,cycle_use:10.5,now_ms:instant+5000};
  const boot={textContent:JSON.stringify(old),dataset:{poll:"yes",statusUrl:"/live-status"}};
  const status={textContent:"",dataset:{}},seconds={textContent:""},
    days={textContent:""},average={textContent:"",dataset:{liveValue:"average"}},
    heroAverage={textContent:"",dataset:{liveValue:"average"}},
    projected={textContent:"",dataset:{liveValue:"projected"}},
    heroProjected={textContent:"",dataset:{liveValue:"projected"}};
  const unsaved={value:"Unsaved value"};
  let replaced=0,ms=0,polls=0,htmlRequests=0;
  const region={id:"live-overview-hero",querySelectorAll:()=>[],replaceWith:()=>{replaced++;}};
  const nextRegion={querySelectorAll:()=>[]};
  const intervals=new Map();
  const document={
    hidden:false,addEventListener:()=>{},
    getElementById:id=>id==="live-clock"?boot:id==="live-status"?status:null,
    querySelectorAll:selector=>({
      "[data-live-days]":[days],"[data-live-time]":[seconds],
      "[data-live-value]":[average,heroAverage,projected,heroProjected],"[data-live-stock]":[],"[data-live-region][id]":[region]
    }[selector]||[])
  };
  const context={document,window:{addEventListener:()=>{}},location:{pathname:"/",search:""},
    performance:{now:()=>ms},setInterval:(fn,delay)=>intervals.set(delay,fn),
    DOMParser:class{parseFromString(){return{getElementById:id=>id==="live-clock"?{textContent:JSON.stringify(fresh)}:nextRegion};}},
    fetch:async url=>{
      if(url==="/live-status"){
        polls++;return{ok:true,json:async()=>polls===1?{now_ms:old.now_ms,today:old.today,revision:old.revision}:{now_ms:fresh.now_ms,today:fresh.today,revision:fresh.revision}};
      }
      htmlRequests++;return{ok:true,text:async()=>"synthetic HTML"};
    }};
  vm.runInNewContext(fs.readFileSync(require("node:path").join(__dirname,"static","live.js"),"utf8"),context);
  await new Promise(setImmediate);
  assert.equal(status.textContent,"Live · updates every 5 seconds");
  const first=seconds.textContent;
  ms+=1000;intervals.get(1000)();
  assert.notEqual(seconds.textContent,first);
  ms+=4000;await intervals.get(5000)();
  assert.equal(htmlRequests,1);
  assert.equal(replaced,1);
  assert.equal(unsaved.value,"Unsaved value");
  assert.equal(average.textContent,"1g");
  assert.equal(heroAverage.textContent,average.textContent);
  assert.equal(projected.textContent,"2g");
  assert.equal(heroProjected.textContent,projected.textContent);
  console.log("Simulated dashboard polling, clock ticks and read-only fragment refresh passed.");
})().catch(e=>{console.error(e);process.exitCode=1;});


// Product index search filters only the jump links, preserving ordinary anchor navigation.
{
  const vm=require("node:vm"),fs=require("node:fs"),path=require("node:path");
  const links=["Apple flower","Legacy flower","Zebra flower"].map(productName=>({dataset:{productName},hidden:false}));
  let filter;
  const input={value:"",addEventListener:(event,fn)=>{if(event==="input")filter=fn;}};
  const empty={hidden:true};
  const document={documentElement:{classList:{add(){}}},querySelectorAll:selector=>selector==="[data-product-name]"?links:[],
    getElementById:id=>id==="product-search"?input:id==="product-search-empty"?empty:null};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,"static","app.js"),"utf8"),{document});
  input.value="  LEGACY ";filter();
  assert.deepEqual(links.map(link=>link.hidden),[true,false,true]);assert.equal(empty.hidden,true);
  input.value="no match";filter();assert.equal(empty.hidden,false);
  input.value="";filter();assert.deepEqual(links.map(link=>link.hidden),[false,false,false]);assert.equal(empty.hidden,true);
  console.log("Product index search and clear tests passed.");
}

// Earlier inventory bookmarks for stocked jars now lead to the individual details.
{
  const vm=require("node:vm"),fs=require("node:fs"),path=require("node:path");
  const source=fs.readFileSync(path.join(__dirname,"static","app.js"),"utf8");
  function destination(hash,emptyPage,hasTile){
    let result=null;
    const document={documentElement:{classList:{add(){}}},querySelectorAll:()=>[],
      getElementById:id=>id==="empty-container-list"&&emptyPage||id==="container-12"&&hasTile?{}:null};
    vm.runInNewContext(source,{document,location:{hash,replace:url=>{result=url;}}});
    return result;
  }
  assert.equal(destination("#container-12",true,false),"/?tab=container&ident=12");
  assert.equal(destination("#container-12",true,true),null);
  assert.equal(destination("#container-12",false,false),null);
  assert.equal(destination("#new",true,false),null);
  console.log("Legacy container bookmark and normal inventory anchor tests passed.");
}

// Read-only kiosk refresh, UK delivery countdown and link revocation.
(async()=>{
  const {countdown}=require("./static/kiosk.js");
  const target=Date.parse("2027-01-09T00:00:00Z");
  assert.equal(countdown(target,target-86400000-3661000).days,"1d");
  assert.equal(countdown(target,target-86400000-3661000).time,"01h 01m 01s");
  assert.equal(countdown(null,0).time,"No schedule");
  const vm=require("node:vm"),fs=require("node:fs"),path=require("node:path");
  let ms=0,calls=0;const intervals=new Map();
  const initial={now_ms:target-86400000,target_ms:target,remaining:9.5, stock_count:1, cycle_day:28,today_use:.5,cycle_use:10,summary_only:true};
  const node=()=>({textContent:"",dataset:{},hidden:false});
  const nodes=Object.fromEntries(["remaining","stock-count","today-use","cycle-use","cycle-day","cycle-progress","local-time","local-date","delivery-days","delivery-time","delivery-date","connection-status","status-dot"].map(id=>[id,node()]));
  nodes["kiosk-boot"]={textContent:JSON.stringify(initial),dataset:{statusUrl:"/kiosk/synthetic/status?summary=1"}};
  const sections=[node(),node()];
  const document={hidden:false,getElementById:id=>nodes[id]||null,querySelectorAll:()=>sections,addEventListener:()=>{}};
  const context={document,performance:{now:()=>ms},setInterval:(fn,delay)=>intervals.set(delay,fn),fetch:async()=>{
    calls++;return calls===1?{ok:true,json:async()=>({...initial,remaining:9})}:{ok:false,status:404};
  }};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,"static","kiosk.js"),"utf8"),context);
  await new Promise(setImmediate);
  assert.equal(nodes.remaining.textContent,"9g");
  assert.equal(nodes["delivery-days"].textContent,"1d");
  assert.equal(nodes["status-dot"].dataset.stale,"false");
  ms=1000;intervals.get(1000)();assert.equal(nodes["delivery-time"].textContent,"23h 59m 59s");
  await intervals.get(5000)();
  assert.equal(sections.every(n=>n.hidden),true);
  assert.equal(nodes["status-dot"].dataset.stale,"true");
  console.log("Kiosk live refresh, countdown and revoked-link tests passed.");
})().catch(e=>{console.error(e);process.exitCode=1;});

// Full kiosk must render every stocked jar, and update the grid after a scan.
(async()=>{
  const vm=require("node:vm"),fs=require("node:fs"),path=require("node:path");
  const jars=Array.from({length:15},(_,i)=>({name:"Synthetic flower "+i,remaining:i===0?.5:10,capacity:10}));
  const initial={now_ms:Date.parse("2026-12-22T12:00:00Z"),target_ms:null,remaining:140.5,stock_count:15,cycle_day:null,today_use:0,cycle_use:null,jars,summary_only:false};
  const node=()=>({textContent:"",dataset:{},children:[],append(...children){this.children.push(...children)},setAttribute(){},replaceChildren(...children){this.children=children}});
  const nodes=Object.fromEntries(["jar-list","stock-count","remaining","local-time","local-date","connection-status","status-dot"].map(id=>[id,node()]));
  nodes["kiosk-boot"]={textContent:JSON.stringify(initial),dataset:{statusUrl:"/kiosk/status"}};
  const intervals=new Map();let calls=0;
  const document={hidden:false,getElementById:id=>nodes[id]||null,querySelectorAll:()=>[],addEventListener(){},createElement:()=>node()};
  const ctx={document,performance:{now:()=>0},setInterval:(fn,delay)=>intervals.set(delay,fn),fetch:async()=>({ok:true,json:async()=>++calls===1?initial:{...initial,jars:jars.slice(1),stock_count:14,remaining:140}})};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,"static","kiosk.js"),"utf8"),ctx);
  await new Promise(setImmediate);
  assert.equal(nodes["jar-list"].children.length,15);
  assert.equal(nodes["jar-list"].children[0].className,"jar-row low");
  assert.equal(nodes["jar-list"].children[14].children[0].textContent,"Synthetic flower 14");
  await intervals.get(5000)();
  assert.equal(nodes["jar-list"].children.length,14);
  assert.equal(nodes["stock-count"].textContent,"14 stocked containers");
  assert.equal(nodes["remaining"].textContent,"140g");
  console.log("Complete kiosk jar grid and live deletion tests passed.");
})().catch(e=>{console.error(e);process.exitCode=1;});
