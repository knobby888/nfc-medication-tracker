(function(){
  const root=document.documentElement;
  try{if(localStorage.getItem('flower-theme')==='light')root.classList.add('light');}catch(e){}
  document.querySelectorAll('.theme-button').forEach(theme=>theme.addEventListener('click',()=>{root.classList.toggle('light');try{localStorage.setItem('flower-theme',root.classList.contains('light')?'light':'dark');}catch(e){}}));
  document.querySelectorAll('[data-confirm]').forEach(btn=>btn.addEventListener('click',e=>{if(!confirm(btn.dataset.confirm))e.preventDefault();}));
  document.querySelectorAll('[data-copy]').forEach(btn=>btn.addEventListener('click',async()=>{
    const text=document.getElementById(btn.dataset.copy).textContent;
    try{await navigator.clipboard.writeText(text);btn.textContent='Copied';}
    catch(e){const range=document.createRange();range.selectNodeContents(document.getElementById(btn.dataset.copy));const selection=window.getSelection();selection.removeAllRanges();selection.addRange(range);btn.textContent='Select & copy';}
  }));
})();

// Search the compact alphabetical index; links still work without JavaScript.
const productSearch=document.getElementById('product-search');
if(productSearch){
  const links=[...document.querySelectorAll('[data-product-name]')];
  const empty=document.getElementById('product-search-empty');
  productSearch.addEventListener('input',()=>{
    const q=productSearch.value.trim().toLocaleLowerCase();
    let found=0;
    links.forEach(link=>{
      link.hidden=!link.dataset.productName.toLocaleLowerCase().includes(q);
      if(!link.hidden)found++;
    });
    if(empty)empty.hidden=found>0;
  });
}

// Keep older bookmarked container anchors useful after separating empty and stocked jars.
if(document.getElementById("empty-container-list")&&typeof location!=="undefined"){
  const match=location.hash.match(/^#container-(\d+)$/);
  if(match&&!document.getElementById("container-"+match[1])) location.replace("/?tab=container&ident="+match[1]);
}
