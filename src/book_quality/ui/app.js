'use strict'
const $=s=>document.querySelector(s)
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
const names={overview:'概览',library:'书库',tasks:'任务中心',review:'质量复核',nodes:'节点管理',settings:'设置'}
const modes={quality:'质量优先',balanced:'均衡模式',economy:'经济模式'}
const stateNames={new:'未预检',pending:'待扫描',done:'已完成',skipped:'已跳过',running:'运行中',failed:'失败',partial:'部分失败',empty:'空队列',cancelled:'已取消',interrupted:'已中断',completed:'已完成',review_needed:'需复核',changed:'原书已变更',scanning:'扫描中'}
const ops={precheck:'预检',run:'扫描',resume:'恢复任务',retry:'重新识别',status:'检测节点',doctor:'诊断',deploy:'部署',export:'导出'}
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
const busy=()=>s.busy||s.job?.state==='running'
const btn=(id,title,cls='',sym='',val='',dis=false)=>`<button type="button" class="${cls}" data-act="${id}" data-val="${esc(val)}" ${dis?'disabled':''}>${sym?icon(sym):''}${esc(title)}</button>`
const tag=(label,cls='')=>`<span class="tag ${cls}">${esc(label)}</span>`
const badge=k=>tag(stateNames[k]||k,['done','completed','skipped'].includes(k)?'good':['partial','failed','interrupted'].includes(k)?'bad':'')
const empty=t=>`<div class="empty">${esc(t)}</div>`
const cut=t=>`<strong class="cut" title="${esc(t)}">${esc(t)}</strong>`
const opt=(options,selected)=>Object.entries(options).map(([k,v])=>`<option value="${esc(k)}" ${selected===k?'selected':''}>${esc(v)}</option>`).join('')
const sec=n=>n==null?'—':n<60?Math.round(n)+' 秒':Math.floor(n/60)+' 分 '+Math.round(n%60)+' 秒'
const cost=n=>n==null?'—':n>0&&n<.01?'< 0.01':n.toFixed(2)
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
function progress(j){
 const count=j.done+j.skipped+j.failed
 return `<div class="line">${cut(fileName(j.target)||j.target)}${badge(j.state)}</div>
 <progress value="${count}" max="${j.total||1}" aria-label="书籍处理进度"></progress>
 ${j.state==='running'?'<p>已处理 '+j.processedPages+' 页 · '+j.pagesPerMinute+' 页 / 分钟（含缓存）</p>':''}
 <div class="line"><p>${count} / ${j.total} 本 · 成功 ${j.done} · 跳过 ${j.skipped} · 失败 ${j.failed}</p><small>耗时 ${sec(j.elapsedSec)} · 剩余 ${sec(j.etaSec)}</small></div>
 ${Object.entries(j.active).map(([k,v])=>`<div class="row">${cut(fileName(k))}<small>${v.pages||0} / ${v.total||'—'} 页</small></div>`).join('')}`
}
function nodeRows(full){
 return s.nodes.map(n=>`<div class="row">${icon('nodes')}<div>${cut(n.name)}<small class="cut">${esc(n.ssh||n.url)}</small></div>${n.ready==null?tag('未检测'):n.ready?tag('就绪','good'):tag('不可用','bad')}
 ${full?`<div class="actions">${btn('status','检测','','',n.name,busy())}${n.ssh?btn('doctor','诊断','','',n.name,busy())+btn('deploy','部署','','',n.name,busy()):''}${btn('remove','移除','link danger','',n.name,busy())}</div>`:''}</div>`).join('')||empty('尚未登记节点')
}
function bookRow(b,select=false){
 const n=issues(b).length
 return `<div class="row">${select?`<input aria-label="选择 ${esc(b.name)}" type="checkbox" value="${esc(b.path)}" ${checked.has(b.path)?'checked':''}>`:icon('file')}
 <div>${cut(b.name)}<small>${(b.size/1048576).toFixed(2)} MB · ${b.pages||'—'} 页 ${esc(b.verdict)}</small></div>
 ${n?tag(n+' 页待复核','warn'):''}${badge(b.status)}
 ${b.output&&b.status==='done'?btn('review','查看','link','',b.path)+(select?btn('export','导出','link','',b.path,busy()):''):''}</div>`
}
function overview(){
 title('本地 OCR 工作台',folder()+start())
 const j=s.job,all=available(),n=all.reduce((v,b)=>v+issues(b).length,0)
 return `<div class="cards">${metric('书库文档',s.books.length,'本','library')}${metric('已完成',all.length,'本','tasks')}${metric('待复核',n,'页','review')}${s.remote?.enabled?metric('整书队列',s.remote.info.queued??'—','本','tasks'):metric('最近任务费用',cost(j?.estimatedYuan),'元','cost')}</div>
 ${j?`<div class="panel"><div class="line"><h2>最近任务</h2>${btn('go','任务中心 →','link','','tasks')}</div>${progress(j)}</div>`:
 `<div class="panel welcome"><div><h2>${s.folder?'准备开始扫描':'从导入书库开始'}</h2><p>${s.folder?'先在本地预检 PDF，或直接选择识别模式开始扫描。':'本地预检 PDF，再将待识别的页面发送到指定网关。'}</p>${s.folder?btn('go','查看书库','primary','library','library'):btn('folder','选择 PDF 目录','primary','folder')}</div>${art}</div>`}
 <div class="split"><div class="panel"><div class="line"><h2>书库文档</h2>${btn('go','全部文档 →','link','','library')}</div>${s.books.slice(0,6).map(b=>bookRow(b)).join('')||empty('导入目录后，PDF 将显示在这里')}</div>
 <div class="stack">${s.remote?.enabled?device():`<div class="panel"><div class="line"><h2>识别节点</h2>${btn('go','管理 →','link','','nodes')}</div>${nodeRows(false)}${!s.nodes.length?btn('add','添加节点','link','plus'):''}</div>
 <div class="panel"><h2>扫描设置</h2><div class="line mt"><p>默认模式</p>${modes[s.config.mode||'quality']}</div><div class="line mt"><p>合计时价</p>${s.config.hourly_yuan!=null?s.config.hourly_yuan+' 元 / 小时':'未设置'}</div></div>`}</div></div>`
}
function filtered(){
 return s.books.filter(b=>b.name.toLowerCase().includes(query.toLowerCase())&&(!filter||(filter==='issues'?issues(b).length:filter===b.status)))
}
function library(){
 title(s.folder||'选择目录以开始批量扫描',folder()+btn('precheck','本地预检','','review','',!s.folder||busy())+start())
 return `<div class="panel"><div class="line"><div class="actions"><input id="query" type="search" placeholder="搜索文件名" aria-label="搜索文件名" value="${esc(query)}"><select id="filter" aria-label="按状态筛选">${opt({'':'全部状态',new:'未预检',pending:'待扫描',review_needed:'预检需复核',issues:'问题页待复核',done:'已完成',changed:'原书已变更',failed:'失败'},filter)}</select></div><div class="flex">${btn('all','全选当前','link')}${btn('none','清空选择','link')}</div></div><div id="rows">${rows()}</div></div>`
}
function rows(){return filtered().map(b=>bookRow(b,true)).join('')||empty('暂无匹配的 PDF')}
const workerNames={idle:'空闲 · 模型已释放',warm:'模型已就绪',loading:'正在加载模型',running:'识别中',waiting_gpu:'等待 GPU',game:'游戏优先',guard_offline:'等待游戏状态',paused:'已暂停',draining:'保存进度中',connecting:'连接中',disconnected:'连接中断，等待同步',offline:'Worker 无响应',error:'推理进程异常'}
const phases={pending:'待上传',uploading:'上传中',queued:'已提交 · 排队中',running:'识别中',ready:'待领取',downloading:'下载中',ack:'已保存 · 待确认',saved:'已完成',cancelled:'已取消',expired:'已过期',failed:'识别失败',local_error:'本地处理失败',delivered:'已领取'}
function device(){
 if(!s.remote)return ''
 const i=s.remote.info
 return `<div class="panel mt"><div class="line"><h2>家庭算力机 · RX 7800 XT</h2>${tag(workerNames[i.worker]||i.worker,i.host?'good':'warn')}</div><p>PaddleOCR-VL-1.8 · ${esc(i.host||i.error||'SSH')} · ${esc(i.version)} · ${s.remote.enabled?'整书优先':'传统网关优先'}</p><div class="actions">${btn('whole-options','连接设置')}${btn('whole-test','测试连接')}${i.paused?btn('whole-resume','恢复识别'):btn('whole-pause','暂停识别')}</div></div>`
}
function remoteTasks(){
 if(!s.remote)return ''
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
function tasks(){
 const j=s.job
 title('扫描进度与最近 50 次历史记录',j?.state==='running'?btn('cancel','取消扫描','danger','',j.id):(j?btn('resume',j.failed?'重试失败任务':'恢复任务','','','',busy()):'')+start())
 const metrics=j?.metrics
 return remoteTasks()+(s.remote?.enabled&&!j&&!s.history.length?'':`<div class="cards">${metric('已处理',j?j.done+j.skipped+j.failed:0,'本','tasks')}${metric('本次费用',cost(j?.estimatedYuan),'元','cost')}${metric('自动合格页',metrics?.autoEligiblePages??'—','页','file')}${metric('合格吞吐',metrics?Math.round(metrics.autoPagesPerHour||0):'—','页 / 时','speed')}</div>
 <div class="panel">${j?progress(j)+j.books.map(b=>`<div class="row"><div>${cut(b.path)}</div><small>${esc(b.error)}</small>${badge(b.state)}</div>`).join(''):empty('还没有扫描任务')}</div>
 <div class="panel mt"><h2>历史任务</h2>${s.history.map(h=>`<div class="row"><div>${cut(h.target)}<small>${new Date(h.start*1000).toLocaleString()} · ${h.total} 本 · ${sec(h.elapsedSec)}</small></div>${badge(h.state)}</div>`).join('')||empty('暂无历史任务')}</div>`)
}
function review(){
 const books=available()
 title('逐页对照原书与 Markdown，单页重识别保留原成果')
 if(!books.length)return `<div class="panel">${empty('还没有可复核的扫描成果')}</div>`
 const b=books.find(x=>x.path===bookPath)||books[0]
 if(bookPath!==b.path){bookPath=b.path;page=issues(b)[0]?.page||1}
 page=Math.min(Math.max(1,page),b.pages)
 const item=b.issues.find(i=>i.page===page),done=b.checked.includes(page)
 title(`共 ${b.pages} 页 · ${issues(b).length} 页待复核`,(b.remote?'':btn('retry','重新识别此页','','','',busy()))+btn('export',b.remote?'打开成果':'导出成果','','',b.path,busy())+btn('check',done?'撤销确认':'确认此页','primary'))
 return `<div class="panel"><div class="line"><select id="book" aria-label="选择书籍">${opt(Object.fromEntries(books.map(b=>[b.path,b.name])),b.path)}</select><div class="actions">${btn('prev','上一页','','','',page<=1)}<input type="number" class="pageNum" min="1" max="${b.pages}" value="${page}" aria-label="页码" id="page">${btn('next','下一页','','','',page>=b.pages)}</div></div>
 <div class="flex"><span>问题页</span>${b.issues.map(i=>btn('jump',i.page+(b.checked.includes(i.page)?' ✓':''),i.page===page?'primary':'','',i.page)).join('')||tag('未标记问题','good')}</div>
 <div class="flex mt">${item?item.issues.map(i=>tag(i,'warn')).join(''):tag('无自动标记')}${done?tag('已确认','good'):''}</div>
 <div class="pair"><article><h3>PDF 原页 · ${page}</h3><img id="pdf" alt="第 ${page} 页原稿" tabindex="0"></article><article><h3>Markdown 原文</h3><pre id="md">正在加载…</pre><div id="preview" hidden><h3>重新识别预览</h3><pre></pre></div></article></div></div>`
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
  if(data.preview!=null){$('#preview').hidden=false;$('#preview pre').textContent=data.preview||'（此页无文本）'}
 }catch(e){if(id===serial&&$('#md'))$('#md').textContent=e.message}
}
function nodes(){
 title('仅连接已指定的节点。部署需要再次确认。',btn('add','添加节点','primary','plus','',busy()))
 return device()+`<div class="panel mt"><h2>传统网关</h2>${nodeRows(true)}</div><p class="mt">SSH 使用系统别名、密钥及已验证的主机指纹。检测状态为最近一次手动检查结果。</p>`
}
function settings(){
 title('与命令行共享 config.toml，保存后对下一次任务生效')
 const c=s.config
 return `<form id="prefs" class="panel">${s.remote?.enabled?'<h2>整书 OCR 服务</h2><p>家庭算力机自动调度，交付 Markdown、图像、质量报告和 JSONL。连接方式可在节点管理中修改。</p>':''}<section ${s.remote?.enabled?'hidden':''}><h2>识别与调度</h2><div class="fields">
 <label>识别模式<select name="mode">${opt(modes,c.mode||'quality')}</select></label>
 <label>节点总时价（元 / 小时）<input name="hourly_yuan" type="number" min="0" step="any" placeholder="未设置" value="${esc(c.hourly_yuan)}"></label>
 <label>默认节点（多个用英文逗号分隔）<input name="servers" value="${esc(c.servers?.join(','))}" placeholder="留空使用本机 8080"></label>
 <label>导出格式<select name="format">${opt({all:'Markdown + JSONL',markdown:'Markdown',jsonl:'JSONL'},s.format)}</select></label>
 ${Object.entries({book_workers:['并行书籍',1],chunk_workers:['每本并行分块',4],pipeline_pages:['流水线页数',64],inflight_mib:['在途数据上限（MiB）',128]}).map(([k,[t,v]])=>`<label>${t}<input type="number" min="1" name="${k}" value="${c[k]??v}" required></label>`).join('')}
 </div></section><h2>本机路径</h2><div class="stack space">${Object.entries({output:'输出目录',db:'预检数据库',stage_dir:'暂存目录'}).map(([k,t])=>`<label>${t}<input name="${k}" value="${esc(c[k])}" placeholder="${k==='output'?esc(s.defaultOutput):'使用默认位置'}"></label>`).join('')}</div>
 <p>保存将重写配置文件及其中的注释。使用绝对路径可在不同工作目录间共享配置。</p><button class="primary mt" ${busy()?'disabled':''}>保存设置</button></form>`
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
 const changed=s?.folder!==next.folder||s?.busy!==next.busy||s?.job?.state!==next.job?.state||s?.job?.id!==next.job?.id||s?.result?.finished!==next.result?.finished
 if(s?.folder!==next.folder)checked.clear()
 s=next
 const r=s.result
 $('#notice').innerHTML=s.busy?esc(ops[s.busy])+'进行中，离开页面后任务仍会继续。':r?.code?`<details><summary>${esc(ops[r.kind])}${r.code===130?'已取消':'未全部完成'} · 查看详情</summary><pre>${esc(r.detail)}</pre></details>`:''
 if(r&&lastResult&&r.finished!==lastResult&&!r.code)toast(['run','resume'].includes(r.kind)&&s.job?.state==='empty'?'没有可扫描的书籍，请检查预检状态':ops[r.kind]+'完成')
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
 if(['run','resume'].includes(op)){checked.clear();location.hash='tasks'}
 if(['settings','check','add','remove'].includes(op))toast('已保存')
 await refresh()
}
function scanOptions(){
 return `<label>识别节点<select name="server">${opt({'':s.config.servers?.join(', ')||'本机 127.0.0.1:8080',...Object.fromEntries(s.nodes.map(n=>[n.name,n.name]))},'')}</select></label><label>识别模式<select name="mode">${opt(modes,s.config.mode||'quality')}</select></label>`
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
  ask('家庭算力机',`<label>连接<select name="mode">${opt({auto:'自动',lan:'局域网',away:'异地'},s.remote.mode)}</select></label><label>默认扫描方式<select name="backend">${opt({book:'整书 OCR 服务',legacy:'传统网关'},s.remote.enabled?'book':'legacy')}</select></label>`,'保存',d=>send(a,d));break
 case 'whole-test':await send(a,{});toast('已连接整书服务');break
 case 'whole-review':{const item=await api(a,{name:v});await refresh();await act('review',item.path);break}
 case 'whole-cancel':ask('取消整书任务','<p>服务器会清理未领取的成果。</p>','确认取消',()=>send(a,{name:v}));break
 case 'run':{
  if(s.remote?.enabled&&s.folder){
   const selected=view==='library'&&checked.size?[...checked]:s.books.map(b=>b.path)
   if(!selected.length)throw Error('目录中没有 PDF')
   ask('家庭算力机 · 整书扫描',`<strong>提交 ${selected.length} 本 PDF</strong><p>上传完成后可退出客户端。未领取成果保留 7 天。</p><p class="path">${esc(s.config.output||s.defaultOutput)}</p><p>在节点管理中可切换传统网关。</p>`,'提交扫描',async()=>{await send('whole-run',{selected});checked.clear();location.hash='tasks'});break
  }
  if(!s.folder)return act('folder')
  const selected=view==='library'?[...checked]:[]
  const targets=selected.length?s.books.filter(b=>checked.has(b.path)):s.books
  const flagged=targets.filter(b=>b.status==='review_needed').length
  const unchecked=targets.filter(b=>b.status==='new').length
  const warnings=(flagged?'<p class="warn">预检标记 '+flagged+' 本需人工复核，默认跳过。</p>':'')+
   (unchecked&&(s.config.db||targets.some(b=>b.verdict))?'<p>有 '+unchecked+' 本尚未入库。使用预检库时，请先运行本地预检。</p>':'')
  ask('新建扫描',`<p class="path">${esc(s.folder)}</p><strong>${selected.length?'选中 '+selected.length+' 本':'扫描目录中的可处理书籍'}</strong>`+scanOptions()+warnings+`<label class="inline"><input type="checkbox" name="allow">包含预检要求人工复核的书籍</label><p>输出到 ${esc(s.config.output||s.defaultOutput)}。已有书库记录沿用原输出位置。</p>`,'开始扫描',d=>send(a,{...d,selected}));break}
 case 'add':ask('添加识别节点',input('name','节点名称','','gpu1')+`<label>连接方式<select name="type"><option value="url">已有 HTTP(S) 网关</option><option value="ssh">SSH 别名</option></select></label>`+input('address','网关地址或 SSH 别名','','http://127.0.0.1:8080')+`<label>SSH 远端网关端口<input type="number" min="1" max="65535" value="8080" name="port"></label>`,'保存节点',d=>send(a,{name:d.name,[d.type]:d.address,port:d.type==='ssh'?d.port:8080}));break
 case 'deploy':ask('部署 GPU 服务',`<p>将通过 SSH 在 ${esc(v)} 上拉取镜像、下载权重并启动服务，可能产生费用。</p>`+input('confirm','输入节点名确认'),'确认部署',d=>send(a,{...d,name:v}));break
 case 'remove':ask('移除节点',`<p>删除本地登记 ${esc(v)}，远端服务将继续运行。</p>`,'确认移除',()=>send(a,{name:v}));break
 case 'cancel':ask('取消扫描','<p>已提交页面将保留。正在处理的请求可能需要等待。</p>','确认取消',()=>send(a,{id:v}));break
 case 'review':bookPath=v;page=issues(s.books.find(b=>b.path===v))[0]?.page||1;location.hash='review';break
 case 'prev':case 'next':case 'jump':page=a==='jump'?+v:page+(a==='next'?1:-1);render();break
 case 'retry':ask('重新识别第 '+page+' 页',scanOptions()+'<p>新结果写入独立预览目录，原成果不变。</p>','开始识别',d=>send(a,{...d,path:bookPath,page}));break
 case 'check':await send(a,{path:bookPath,page,checked:!s.books.find(b=>b.path===bookPath).checked.includes(page)});break
 case 'export':{
  const b=s.books.find(b=>b.path===v)
  if(b.remote){await send(a,{path:v});toast('Markdown、质量报告及 JSONL 已导出');break}
  ask('离线导出',`<p>${esc(b.name)} · ${s.format==='all'?'Markdown + JSONL':s.format}</p><p class="path">${esc(b.destination)}</p><p>重新生成该目录中的导出文件。</p>`,'确认导出',()=>send(a,{path:v}));break}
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
  else{
   const format=d.format;delete d.format
   for(const k of Object.keys(d)){
    if(!d[k].trim()){delete d[k];continue}
    if(k==='servers')d[k]=d[k].split(',').map(x=>x.trim())
    else if(e.target.elements[k].type==='number')d[k]=+d[k]
   }
   await send('settings',{config:d,format})
  }
 }catch(err){report(err)}finally{inFlight=false}
})
window.addEventListener('hashchange',()=>{if(s)render()})
async function poll(){
 try{if(!document.hidden&&!modal.open&&!inFlight)await refresh(!s)}catch(e){$('#notice').textContent='无法连接本地服务 · '+e.message}
 setTimeout(poll,s&&busy()?1300:5000)
}
poll()
