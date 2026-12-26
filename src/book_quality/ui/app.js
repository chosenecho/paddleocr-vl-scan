'use strict'
const $=s=>document.querySelector(s)
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
const names={overview:'概览',library:'书库',tasks:'任务中心',review:'质量复核',nodes:'算力机',settings:'设置'}
const stateNames={new:'待扫描',done:'已完成',changed:'原书已变更'}
const ops={precheck:'本地预检'}
const icons={
 overview:'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
 library:'M3 4v16h4V4z M10 4v16h3V4z M16 5l3-1 3 15-3 1z',
 tasks:'M4 6l1 1 3-3 M4 13l1 1 3-3 M4 20l1 1 3-3 M12 6h9 M12 13h9 M12 20h9',
 review:'M15 15l6 6 M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0 M7 10l2 2 4-4',
 nodes:'M3 3h18v7H3z M3 14h18v7H3z M7 6.5h1 M7 17.5h1',
 settings:'M3 7h4m5 0h9M3 17h10m5 0h3 M12 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0 M18 17a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0',
 folder:'M2 5h8l2 2h10v13H2z M2 10h20',
 plus:'M5 12h14M12 5v14',start:'M6 4l13 8-13 8z',
 cost:'M4 3l8 9 8-9 M5 12h14 M5 16h14 M12 12v9',
 file:'M5 2h9l5 5v15H5z M14 2v6h5 M9 12h6 M9 16h5',
 speed:'M3 18a10 10 0 1 1 18 0 M12 14l5-6 M6 18h12'
}
const icon=k=>`<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round"><path d="${icons[k]}"/></svg>`
const art=`<svg class="art" aria-hidden="true" viewBox="0 0 320 218">
<g fill="none" stroke="#b9dfd3"><path d="M5 137L157 63 315 139 163 216Z M5 116L164 194 311 118 M13 157L169 80 300 149"/></g>
<g fill="none" stroke="#166556" stroke-width="2" stroke-linejoin="round"><path d="M42 126L180 70 278 123V142L141 201 42 148Z" fill="#77baaa"/>
<path d="M42 128L141 182 278 123 178 71Z" fill="#dbfff0"/><path d="M141 182V201 M59 147L88 162"/>
<path d="M64 106L183 55 259 96V121L140 173 64 132Z" fill="#f9fffc"/>
<path d="M64 114L140 155 259 104 M64 123L140 164 259 113 M140 146V173"/>
<path d="M64 105L183 54 259 95 140 147Z" fill="white"/>
<path d="M64 82L183 31 259 72 140 124Z" fill="#fff"/>
<path d="M97 83L183 46 M109 89L195 52 M121 95L171 73 M132 101L165 87" stroke="#6ba99c" stroke-width="3"/>
<path d="M178 87L211 73 195 64 162 78Z" fill="#75d5b6"/>
<path d="M42 81V59L78 43 M146 17L182 2 206 14 M284 55V75L258 87" stroke="#338574" stroke-dasharray="5 4"/>
<path d="M101 104L236 45" stroke="#12b387" stroke-width="9" opacity=".28"/><path d="M101 104L236 45" stroke="#099d75" stroke-width="3"/></g></svg>`
let s,view,query='',filter='',checked=new Set(),bookPath=sessionStorage.getItem("book")||'',page=Number(sessionStorage.getItem("page"))||1,serial=0,lastResult=0,timer,inFlight=false
const busy=()=>Boolean(s.busy)
const btn=(id,title,cls='',sym='',val='',dis=false)=>`<button type="button" class="${cls}" data-act="${id}" data-val="${esc(val)}" ${dis?'disabled':''}>${sym?icon(sym):''}${esc(title)}</button>`
const tag=(label,cls='')=>`<span class="tag ${cls}">${esc(label)}</span>`
const badge=k=>tag(stateNames[k]||k,['done','completed','skipped'].includes(k)?'good':['partial','failed','interrupted'].includes(k)?'bad':'')
const empty=t=>`<div class="empty">${esc(t)}</div>`
const cut=t=>`<strong class="cut" title="${esc(t)}">${esc(t)}</strong>`
const opt=(options,selected)=>Object.entries(options).map(([k,v])=>`<option value="${esc(k)}" ${selected===k?'selected':''}>${esc(v)}</option>`).join('')
const issues=b=>b.issues.filter(i=>!b.checked.includes(i.page))
const metric=(name,value,unit,k)=>`<div class="metric"><div class="line">${name}${icon(k)}</div><b>${esc(value)}</b><small>${unit}</small></div>`
const fileName=p=>p.split(/[\\/]/).pop()
const available=()=>s.books.filter(b=>b.output&&b.status==='done')
const start=()=>btn('run',checked.size&&view==='library'?`扫描选中 (${checked.size})`:'新建扫描','primary','plus','',busy())
const folder=()=>btn('folder',s.folder?'切换目录':'导入目录','','folder','',busy())
async function api(op,data={}){
 const r=await fetch('/api',{method:'POST',headers:{'Content-Type':'application/json','X-Scan-Token':$('meta[name=scan-token]').content},body:JSON.stringify({op,...data})})
 const result=await r.json()
 if(!r.ok) throw Error(result.error||'会话过期，请刷新浏览器')
 return result
}
function toast(t){clearTimeout(timer);$('#toast').textContent=t;$('#toast').hidden=false;timer=setTimeout(()=>$('#toast').hidden=true,4200)}
function title(sub,actions=''){
 $('h1').textContent=names[view];$('#caption').textContent=sub;$('#actions').innerHTML=actions
 $('nav').innerHTML=Object.entries(names).map(([k,v])=>`<a href="#${k}" ${view===k?'aria-current="page" class="active"':''}>${icon(k)}${v}</a>`).join('')
}
function bookRow(b,select=false){
 const n=issues(b).length
 return `<div class="row">${select?`<input aria-label="选择 ${esc(b.name)}" type="checkbox" value="${esc(b.path)}" ${checked.has(b.path)?'checked':''}>`:icon('file')}
 <div>${cut(b.name)}<small>${(b.size/1048576).toFixed(2)} MB · ${b.pages||'—'} 页 ${esc(b.verdict)}</small></div>
 ${n?tag(n+' 页待复核','warn'):''}${badge(b.status)}
 ${b.output&&b.status==='done'?btn('review','查看','link','',b.path)+(select?btn('export','成果','link','',b.path,busy()):''):''}</div>`
}
function overview(){
 title('本地 OCR 工作台',folder()+start())

 const all=available(),n=all.reduce((v,b)=>v+issues(b).length,0)
 return `<div class="cards">${metric('书库文档',s.books.length,'本','library')}${metric('已完成',all.length,'本','tasks')}${metric('待复核',n,'页','review')}${metric('整书队列',s.remote?.info.queued??'—','本','tasks')}</div>
 <div class="panel welcome"><div><h2>${s.folder?'准备开始扫描':'从导入书库开始'}</h2><p>选择 PDF，上传原件后由算力机识别。完成后可在任务中心领取和复核。</p></div>${art}</div>
 <div class="split"><div class="panel"><div class="line"><h2>书库文档</h2>${btn('go','全部文档 →','link','','library')}</div>${s.books.slice(0,6).map(b=>bookRow(b)).join('')||empty('导入目录后，PDF 将显示在这里')}</div>
 <div>${device()}</div></div>`
}
function filtered(){
 return s.books.filter(b=>b.name.toLowerCase().includes(query.toLowerCase())&&(!filter||(filter==='issues'?issues(b).length:filter===b.status)))
}
function library(){
 title(s.folder||'选择目录以开始批量扫描',folder()+btn('precheck','本地预检','','review','',!s.folder||busy())+start())
 return `<div class="panel"><div class="line"><div class="actions"><input id="query" type="search" placeholder="搜索文件名" aria-label="搜索文件名" value="${esc(query)}"><select id="filter" aria-label="按状态筛选">${opt({'':'全部状态',new:'待扫描',issues:'问题页待复核',done:'已完成',changed:'原书已变更'},filter)}</select></div><div class="flex">${btn('all','全选当前','link')}${btn('none','清空选择','link')}</div></div><div id="rows">${rows()}</div></div>`
}
function rows(){return filtered().map(b=>bookRow(b,true)).join('')||empty('暂无匹配的 PDF')}
const workerNames={idle:'空闲 · 模型已释放',warm:'模型已就绪',loading:'正在加载模型',running:'识别中',waiting_gpu:'等待 GPU',game:'游戏优先',guard_offline:'等待游戏状态',paused:'已暂停',draining:'保存进度中',connecting:'连接中',disconnected:'连接中断，等待同步',offline:'Worker 无响应',error:'推理进程异常'}
const phases={pending:'待上传',uploading:'上传中',queued:'已提交 · 排队中',running:'识别中',ready:'待领取',downloading:'下载中',ack:'已保存 · 待确认',saved:'已完成',cancelled:'已取消',expired:'已过期',failed:'识别失败',local_error:'本地处理失败',delivered:'已领取'}
function device(){
 if(!s.remote)return empty('请先配置家庭算力机 SSH 和访问凭据，然后重启工作台。')
 const i=s.remote.info
 return `<div class="panel mt"><div class="line"><h2>家庭算力机 · RX 7800 XT</h2>${tag(workerNames[i.worker]||i.worker,i.host?'good':'warn')}</div><p>PaddleOCR-VL-1.8 · ${esc(i.host||i.error||'SSH')} · ${esc(i.version)} · book-v1</p><div class="actions">${btn('whole-options','连接设置')}${btn('whole-test','测试连接')}${i.paused?btn('whole-resume','恢复识别'):btn('whole-pause','暂停识别')}</div></div>`
}
function remoteTasks(){
 if(!s.remote)return empty('请先配置家庭算力机 SSH 和访问凭据，然后重启工作台。')
 return device()+'<div class="panel mt"><h2>整书任务</h2>'+ (s.remote.tasks.map(r=>{
 const saved=r.state==='saved', failed=['local_error','failed'].includes(r.state)
 const b=s.books.find(b=>b.version===r.submission)
 const count=b?issues(b).length:r.reviews
 const label=saved&&count?count+' 页需复核':phases[r.state]
 const latest=s.remote.tasks.find(t=>t.path===r.path&&t.state==='saved')===r
 const action=saved?((latest?btn('whole-review','复核','','',r.submission):'')+btn('whole-open','成果','','',r.submission)):failed?btn('whole-retry','重试','','',r.submission):['queued','running','pending','uploading'].includes(r.state)?btn('whole-cancel','取消','danger','',r.submission):''
 return `<div class="row"><div>${cut(fileName(r.path))}<small>${esc(r.error||(saved?r.dest:r.expires?'保留至 '+new Date(r.expires*1000).toLocaleString():r.path))}</small></div><span>${r.done} / ${r.pages||'—'} 页</span>${tag(label,failed?'bad':saved?'good':'')}${action}</div>`
 }).join('')||empty('尚未提交整书任务'))+'</div>'
}

function tasks(){title('查看整书上传、识别和领取进度',start());return remoteTasks()}
function review(){
 const books=available()
 title('逐页对照原书与 Markdown')
 if(!books.length)return `<div class="panel">${empty('还没有可复核的扫描成果')}</div>`
 const b=books.find(x=>x.path===bookPath)||books[0]
 if(bookPath!==b.path){bookPath=b.path;page=issues(b)[0]?.page||1}
 page=Math.min(Math.max(1,page),b.pages)
 const item=b.issues.find(i=>i.page===page),done=b.checked.includes(page)

 title(`共 ${b.pages} 页 · ${issues(b).length} 页待复核`,btn('export','打开成果','','',b.path)+btn('check',done?'撤销确认':'确认此页','primary'))
 return `<div class="panel"><div class="line"><select id="book" aria-label="选择书籍">${opt(Object.fromEntries(books.map(b=>[b.path,b.name])),b.path)}</select><div class="actions">${btn('prev','上一页','','','',page<=1)}<input type="number" class="pageNum" min="1" max="${b.pages}" value="${page}" aria-label="页码" id="page">${btn('next','下一页','','','',page>=b.pages)}</div></div>
 <div class="flex"><span>问题页</span>${b.issues.map(i=>btn('jump',i.page+(b.checked.includes(i.page)?' ✓':''),i.page===page?'primary':'','',i.page)).join('')||tag('未标记问题','good')}</div>
 <div class="flex mt">${item?item.issues.map(i=>tag(i,'warn')).join(''):tag('无自动标记')}${done?tag('已确认','good'):''}</div>
 <div class="pair"><article><h3>PDF 原页 · ${page}</h3><img id="pdf" alt="第 ${page} 页原稿" tabindex="0"></article><article><h3>Markdown 原文</h3><pre id="md">正在加载…</pre></article></div></div>`
}
async function loadPage(){
 sessionStorage.setItem("book",bookPath);sessionStorage.setItem("page",page)
 const id=++serial
 try{
  const data=await api('page',{path:bookPath,page})
  if(id!==serial||view!=='review')return
  $('#pdf').src='data:image/jpeg;base64,'+data.image
  $('#md').textContent=data.text||'（此页无文本）'
  for(const note of data.notes||[]){const el=document.createElement('p');el.className='warn';el.textContent=note;$('#md').before(el)}
  for(const src of data.assets||[]){const img=document.createElement('img');img.src='data:image/png;base64,'+src;img.alt='原图或复核区域';$('#md').parentNode.append(img)}
 }catch(e){if(id===serial&&$('#md'))$('#md').textContent=e.message}
}

function nodes(){title('家庭整书服务');return device()}
function settings(){
 title('整书成果保存位置')
 return `<form class="panel"><label>输出目录<input name="output" value="${esc(s.config.output)}" placeholder="留空使用默认目录"></label><p>默认目录 ${esc(s.defaultOutput)}</p><button class="primary" type="submit">保存设置</button></form>`
}
function render(){
 view=Object.hasOwn(names,location.hash.slice(1))?location.hash.slice(1):'overview'
 $('#view').innerHTML=({overview,library,tasks,review,nodes,settings})[view]()
 if(view==='review'&&$('#pdf'))loadPage()
}
async function refresh(force=true){
 const id=++refresh.id
 const next=await api('state')
 if(id!==refresh.id)return
 const changed=s?.folder!==next.folder||s?.busy!==next.busy
 if(s?.folder!==next.folder)checked.clear()
 s=next
 const r=s.result
 $('#notice').innerHTML=s.busy?esc(ops[s.busy])+'进行中，离开页面后任务仍会继续。':r?.code?`<details><summary>${esc(ops[r.kind])}${r.code===130?'已取消':'未全部完成'} · 查看详情</summary><pre>${esc(r.detail)}</pre></details>`:''
 if(r&&lastResult&&r.finished!==lastResult&&!r.code)toast('预检完成')
 lastResult=r?.finished||-1
 if(force||changed||(s.remote&&['nodes','tasks','overview'].includes(view))||(['tasks','overview'].includes(view)&&busy()))render()
}
refresh.id=0
const modal=$('dialog'),form=$('#form')
let submit
function ask(name,body,confirm,fn){
 $('#form h2').textContent=name;$('#form section').innerHTML=body
 $('#form .error').textContent='';$('#form .primary').textContent=confirm;submit=fn;modal.showModal()
}
const input=(name,label,value='',ph='')=>`<label>${label}<input name="${name}" value="${esc(value)}" placeholder="${esc(ph)}" required></label>`
async function browse(path){
 const d=await api('browse',{path})
 form.elements.path.value=d.folder
 $('.folders').innerHTML=btn('browse','上一级','','folder',d.parent)+d.dirs.map(f=>btn('browse',fileName(f),'','folder',f)).join('')
}
async function send(op,data){
 await api(op,data)
 if(op==='folder'){checked.clear();query='';filter='';location.hash='library'}
 if(['settings','check'].includes(op))toast('已保存')
 await refresh()
}
async function act(a,v){
 switch(a){
 case 'go':location.hash=v;break
 case 'close':modal.close();break
 case 'folder':
  ask('导入 PDF 目录',input('path','本机目录',s.folder,'输入绝对路径')+btn('open','浏览目录')+'<div class="folders"></div><p>显示目录当前层的 PDF，原文件保持只读。</p>','导入',data=>send(a,data));break
 case 'open':await browse(form.elements.path.value);break
 case 'browse':await browse(v);break
 case 'all':filtered().forEach(b=>checked.add(b.path));render();break
 case 'none':checked.clear();render();break
 case 'whole-options':
  ask('家庭算力机',`<label>连接<select name="mode">${opt({auto:'自动',lan:'局域网',away:'异地'},s.remote.mode)}</select></label>`,'保存',d=>send(a,d));break
 case 'whole-test':await send(a,{});toast('已连接整书服务');break
 case 'whole-review':{const item=await api(a,{name:v});await refresh();await act('review',item.path);break}
 case 'whole-cancel':ask('取消整书任务','<p>服务器会清理未领取的成果。</p>','确认取消',()=>send(a,{name:v}));break
 case 'run':{
  if(!s.remote)throw Error('请先配置家庭算力机凭据')
  if(!s.folder)return act('folder')
   const selected=view==='library'&&checked.size?[...checked]:s.books.map(b=>b.path)
   if(!selected.length)throw Error('目录中没有 PDF')
   ask('家庭算力机 · 整书扫描',`<strong>提交 ${selected.length} 本 PDF</strong><p>上传完成后可退出客户端。未领取成果保留 7 天。</p><p class="path">${esc(s.config.output||s.defaultOutput)}</p>`,'提交扫描',async()=>{await send('whole-run',{selected});checked.clear();location.hash='tasks'});break
  }
 case 'review':bookPath=v;page=issues(s.books.find(b=>b.path===v))[0]?.page||1;location.hash='review';break
 case 'prev':case 'next':case 'jump':page=a==='jump'?+v:page+(a==='next'?1:-1);render();break
 case 'check':await send(a,{path:bookPath,page,checked:!s.books.find(b=>b.path===bookPath).checked.includes(page)});break
 case 'export':{const item=await api(a,{path:v});toast(item.directory);break}
 default:await send(a,{name:v})
 }
}
function report(e){if(modal.open)$('#form .error').textContent=e.message;else toast(e.message)}
document.addEventListener('click',e=>{
 if(e.target.id==='pdf')e.target.classList.toggle('zoom')
 const b=e.target.closest('[data-act]')
 if(b)act(b.dataset.act,b.dataset.val).catch(report)
})
document.addEventListener('input',e=>{
 if(e.target.id==='query'){query=e.target.value;$('#rows').innerHTML=rows()}
})
document.addEventListener('change',e=>{
 const t=e.target
 if(t.id==='filter'){filter=t.value;$('#rows').innerHTML=rows()}
 if(t.closest('#rows')){t.checked?checked.add(t.value):checked.delete(t.value);$('#actions').innerHTML=folder()+btn('precheck','本地预检','','review','',!s.folder||busy())+start()}
 if(t.id==='page'){page=+t.value||1;render()}
 if(t.id==='book'){bookPath=t.value;page=issues(s.books.find(b=>b.path===bookPath))[0]?.page||1;render()}
})
document.addEventListener('submit',async e=>{
 e.preventDefault()
 if(inFlight)return
 inFlight=true
 const d=Object.fromEntries(new FormData(e.target))
 try{
  if(e.target===form){await submit(d);modal.close()}
  else await send('settings',{output:d.output})
 }catch(err){report(err)}finally{inFlight=false}
})
window.addEventListener('hashchange',()=>{if(s)render()})
async function poll(){
 try{if(!document.hidden&&!modal.open&&!inFlight)await refresh(!s)}catch(e){$('#notice').textContent='无法连接本地服务 · '+e.message}
 setTimeout(poll,s&&busy()?1300:5000)
}
poll()
