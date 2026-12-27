'use strict';
const $ = id => document.getElementById(id);
const labels = {A:'供电使能诊断', B:'UART 乱码诊断', C:'输出纹波诊断'};
const stages = {A:['分析供电读数','补入 EN 电压'], B:['分析 TX 波形','补入接收配置','验证复测字节'], C:['比较两组波形','补入测量条件']};
let current='B', preview=null, history=[], busy=false, receiver=115200, version=0;
function applyTheme(value) {
  const light = value === 'light';
  document.documentElement.dataset.theme = light ? 'light' : 'dark';
  $('themeToggle').textContent = light ? '深色模式' : '浅色模式';
  draw();
}
try { applyTheme(localStorage.getItem('board-desk-theme')); }
catch { applyTheme('dark'); }
$('themeToggle').onclick = () => {
  const theme = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  applyTheme(theme);
  try { localStorage.setItem('board-desk-theme', theme); } catch { /* Session only. */ }
};
window.addEventListener('storage', e => { if (e.key === 'board-desk-theme') applyTheme(e.newValue); });
function elem(tag, text, cls){
  const n=document.createElement(tag);
  if(text!==undefined)n.textContent=text;
  if(cls)n.className=cls;
  return n;
}
function status(text,error=false){$('status').textContent=text;$('status').classList.toggle('error',error);}
// Keep the first, last and both extremes per pixel, in capture order.
// Preserving edges matters for short pulses and narrow ripple peaks.
function samplePixels(points, x) {
  const samples = [];
  let start = 0;
  while (start < points.length) {
    const column = Math.floor(x(points[start][0]));
    let low = start, high = start, end = start + 1;
    while (end < points.length && Math.floor(x(points[end][0])) === column) {
      if (points[end][1] < points[low][1]) low = end;
      if (points[end][1] > points[high][1]) high = end;
      end++;
    }
    samples.push(points[start]);
    for (const index of [Math.min(low, high), Math.max(low, high)]) {
      if (index > start && index < end - 1) samples.push(points[index]);
    }
    if (end > start + 1) samples.push(points[end - 1]);
    start = end;
  }
  return samples;
}

function draw(){
  if(!preview)return;
  const canvas=$('chart'), w=canvas.clientWidth,h=canvas.clientHeight,dpr=window.devicePixelRatio||1;
  canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);
  const ctx=canvas.getContext('2d');ctx.scale(dpr,dpr);
  const style = getComputedStyle(canvas);
  const axis = style.getPropertyValue('--muted').trim();
  const series = preview.series;
  let minx = Infinity, maxx = -Infinity, miny = Infinity, maxy = -Infinity;
  for (const channel of series) {
    for (const [t, v] of channel.points) {
      minx = Math.min(minx, t);
      maxx = Math.max(maxx, t);
      miny = Math.min(miny, v);
      maxy = Math.max(maxy, v);
    }
  }
  if (!Number.isFinite(minx)) return;
  if (miny === maxy) { miny -= .5; maxy += .5; }
  const x=t=>58+(t-minx)/(maxx-minx||1)*(w-78);
  const y=v=>h-32-(v-miny)/(maxy-miny||1)*(h-56);
  const topY=14, botY=h-26, leftX=54, rightX=w-14;
  ctx.font='11.5px "Cascadia Mono", Consolas, monospace';ctx.lineWidth=1;
  for(let i=0;i<=8;i++){
    const t=minx+(maxx-minx)*i/8, px=Math.round(x(t))+0.5;
    ctx.save();
    ctx.strokeStyle=i===4?'rgba(95,142,175,0.34)':'rgba(64,102,130,0.22)';
    ctx.setLineDash(i===4?[]:[2,5]);
    ctx.beginPath();ctx.moveTo(px,topY);ctx.lineTo(px,botY);ctx.stroke();
    ctx.restore();
    if(i%2===0){ctx.fillStyle=axis;ctx.textAlign='center';ctx.fillText(Number(t.toFixed(2)),px,h-8);}
  }
  for(let i=0;i<=4;i++){
    const v=miny+(maxy-miny)*i/4, py=Math.round(y(v))+0.5;
    ctx.save();
    ctx.strokeStyle=i===2?'rgba(95,142,175,0.34)':'rgba(64,102,130,0.22)';
    ctx.setLineDash(i===2?[]:[2,5]);
    ctx.beginPath();ctx.moveTo(leftX,py);ctx.lineTo(rightX,py);ctx.stroke();
    ctx.restore();
    if(i===0||i===2||i===4){ctx.fillStyle=axis;ctx.textAlign='right';ctx.fillText(Number(v.toFixed(2)),leftX-8,py+4);}
  }
  const palette=['--mint','--amber'].map(name => style.getPropertyValue(name).trim());
  const glowColors=['rgba(84,229,195,0.45)','rgba(255,197,113,0.42)'];
  const fillTops=['rgba(84,229,195,0.14)','rgba(255,197,113,0.11)'];
  series.forEach((s,i)=>{
    const color=palette[i%2];
    const samples = samplePixels(s.points, x);
    if(!samples.length) return;
    if(s.unit!=='logic'){
      ctx.save();
      ctx.beginPath();
      samples.forEach(([t,v],j)=>{if(!j)ctx.moveTo(x(t),y(v));else ctx.lineTo(x(t),y(v));});
      ctx.lineTo(x(samples.at(-1)[0]),botY);
      ctx.lineTo(x(samples[0][0]),botY);
      ctx.closePath();
      const grad=ctx.createLinearGradient(0,topY,0,botY);
      grad.addColorStop(0,fillTops[i%2]);
      grad.addColorStop(1,'rgba(6,16,24,0)');
      ctx.fillStyle=grad;
      ctx.fill();
      ctx.restore();
    }
    ctx.save();
    ctx.beginPath();ctx.strokeStyle=color;ctx.lineWidth=2.1;
    ctx.shadowColor=glowColors[i%2];ctx.shadowBlur=document.documentElement.dataset.theme === 'light' ? 0 : 3;
    samples.forEach(([t,v],j)=>{if(!j){ctx.moveTo(x(t),y(v));return;}
      if(s.unit==='logic')ctx.lineTo(x(t),y(samples[j-1][1]));ctx.lineTo(x(t),y(v));});
    ctx.stroke();
    ctx.restore();
  });
}
function field(title,id,value,type='text'){
  const l=elem('label',title),input=elem('input');
  input.id=id;input.value=value;input.type=type;
  if(type==='number'){input.min=1;input.max=4000000;input.step=1;input.required=true;}
  l.append(input);$('inputs').append(l);
}
function showControls(){
  const list=stages[current],stage=Math.min(history.length,list.length-1);
  const last=history.at(-1), retry=current==='B' && history.length===3 && last.next.id!=='complete';
  const finished=history.length===list.length && !retry;
  $('steps').replaceChildren();
  list.forEach((s,i)=>{const n=elem('div',undefined,'step '+(i===stage&&!finished?'current':i<history.length?'done':''));
    n.append(elem('b',String(i+1).padStart(2,'0')),elem('span',s));$('steps').append(n);});
  $('inputs').replaceChildren();
  if(!finished && current==='B' && stage===1)field('电脑端接收波特率（baud）','receiver',receiver,'number');
  if(!finished && current==='B' && stage===2){
    $('inputs').append(elem('p','固定 8N1，仅改变接收端配置。'));
    field('复测波特率（baud）','retest_rate',9600,'number');field('收到的十六进制字节','rx','55 55 55 55');
  }
  // If the initial setting already matches TX, this demo has no mismatch to correct.
  const matched=current==='B'&&stage===2&&history[1]?.next.id==='check_bytes';
  if(matched)$('inputs').replaceChildren(elem('p','接收速率与波形相符。可重新开始，用其他接收设置作对照。'));
  $('run').textContent=finished?'本轮演示结束':matched?'配置已匹配':retry?'重新运行复测':['运行初诊','提交补测并分析','提交复测并验收'][stage];
  $('run').disabled=busy||!preview||finished||matched;
  $('reset').disabled=busy;document.querySelectorAll('nav button').forEach(b=>b.disabled=busy);
}
function showReports(){
  const box=$('results');box.replaceChildren();
  if(!history.length){$('engine').textContent='';box.append(elem('p','运行初诊后，可在这里查看证据与下一项检查。','empty'));return;}
  $('engine').textContent=history.at(-1).engine;
  history.forEach((r,i)=>{
    const d=elem('details',undefined,'entry');d.open=i===history.length-1;
    d.append(elem('summary',['初诊结果','补测结果','复测结果'][i]));
    const ul=elem('ul');
    for(const f of r.findings)ul.append(elem('li',f.text+' 〔'+f.evidence.join('、')+'〕'));
    for(const m of r.issues)ul.append(elem('li',m));
    if(!ul.childNodes.length)ul.append(elem('li','当前证据不足，等待补测。'));
    d.append(ul,elem('p',r.next.instruction,'advice'),elem('p',r.reason));
    const link=elem('button','保存本轮报告','quiet');link.onclick=()=>{
      const url=URL.createObjectURL(new Blob([r.markdown],{type:'text/markdown;charset=utf-8'}));
      const a=elem('a');a.href=url;a.download=current+'-'+['初诊','补测','复测'][i]+'.md';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);};
    d.append(link);box.prepend(d);
  });
}
async function choose(id){
  const ticket=++version;current=id;history=[];preview=null;receiver=115200;
  $('title').textContent=labels[id];$('symptom').textContent='';$('file').textContent='';$('samples').textContent='';$('legend').textContent='';
  const canvas=$('chart');canvas.getContext('2d').clearRect(0,0,canvas.width,canvas.height);
  document.querySelectorAll('nav button').forEach(b=>b.setAttribute('aria-current',String(b.dataset.case===id)));
  status('正在读取案例…');showReports();showControls();
  try{const res=await fetch('/api/case/'+id);if(!res.ok)throw Error('案例读取失败');
    const p=await res.json();if(ticket!==version)return;preview=p;
    $('symptom').textContent=p.symptom;
    $('legend').replaceChildren(...p.series.map(s=>elem('span',s.label+' / '+s.unit)));
    $('file').textContent=[...new Set(p.series.map(s=>s.file))].join(' · ');
    $('samples').textContent=p.series[0].points.length+' 样本/通道 · '+p.series[0].time_unit;
    draw();status('就绪 · 模拟输入');showControls();
  }catch(e){if(ticket===version)status(e.message,true);}
}
async function run(){
  if(busy)return;
  const stage=Math.min(history.length,stages[current].length-1),data={case:current,stage,mode:$('offline').checked?'offline':'auto'};
  if(current==='B'&&stage>=1){
    if(stage===1){if(!$('receiver').reportValidity())return;receiver=Number($('receiver').value);}
    data.receiver=receiver;
    if(stage===2){if(!$('retest_rate').reportValidity())return;data.retest_rate=Number($('retest_rate').value);data.rx=$('rx').value.trim();}
  }
  const controls = document.querySelectorAll('input,nav button,#run,#reset');
  busy = true;
  controls.forEach(control => control.disabled = true);
  let completed = false;
  status(stage===2?'正在核对复测记录…':($('offline').checked?'正在读取工程并运行确定性分析…':'正在读取工程、计算特征并调用模型…'));
  try{
    const res=await fetch('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    const r=await res.json();if(!res.ok)throw Error(r.error||'诊断失败');
    history[stage]=r;showReports();status(r.next.id==='complete'?'模拟复测通过':'本轮运行完成');
    completed = true;
  } catch (e) {
    status(e.message, true);
  } finally {
    busy = false;
    controls.forEach(control => control.disabled = false);
    // Rebuild only on success so an unsuccessful request keeps the edited values.
    if (completed) showControls();
  }
}
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>choose(b.dataset.case));
$('reset').onclick=()=>choose(current);$('run').onclick=run;
new ResizeObserver(draw).observe($('chart'));choose(current);
