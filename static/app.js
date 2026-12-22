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
const tagFilter=document.getElementById('tag-filter');
if(tagFilter)tagFilter.addEventListener('input',()=>{
  const q=tagFilter.value.trim().toLocaleLowerCase();
  document.querySelectorAll('[data-tag-row]').forEach(row=>{row.hidden=!row.dataset.tagRow.toLocaleLowerCase().includes(q);});
});
// Restock links beside NFC assignment open the matching empty container form.
document.addEventListener('click',event=>{
  const link=event.target.closest('[data-restock-link]');
  if(!link)return;
  const target=document.getElementById(link.hash.slice(1));
  if(target&&target.tagName==='DETAILS')target.open=true;
});
