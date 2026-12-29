"use strict";

/* This viewer is a consumer of local captures. It cannot mutate reports or mark a retest as passed. */
const waveCompare = (() => {
  const letters = ["A","B"], dialog = () => el("compareDialog");
  const fields = {input_V:"输入电压 (V)",load_mA:"负载 (mA)",probe:"探头",coupling:"耦合",
    bandwidth_MHz:"带宽 (MHz)",sample_rate_Hz:"标称采样率 (Hz)"};
  const roles = {neutral:["采集 A","采集 B"],repair:["返修前","返修后"],boards:["良板","故障板"]};
  const role = i => roles[el("comparePurpose").value][i];
  const path = "/api/field/wave";
  const fmt = (n,d=5) => Number.isFinite(n) ? String(+n.toPrecision(d)) : "—";
  const timeScale = span => span >= 1 ? [1,"s"] : span >= .001 ? [1e3,"ms"] : span >= 1e-6 ? [1e6,"µs"] : [1e9,"ns"];
  const seconds = t => { const [k,u]=timeScale(Math.abs(t)); return fmt(t*k)+" "+u; };
  const I = (idx, key) => el("cmp" + letters[idx] + key);
  const nameOf = w => [w.name, w.origin.board && w.origin.board + " · 变更 " + w.origin.epoch,
    w.origin.round && "第 " + w.origin.round + " 轮 " + w.origin.evidence_id].filter(Boolean).join(" · ");
  const tag = w => ({synthetic:"模拟", measured:"实测", draft:"未提交"})[w.origin.source] || "来源未标";
  const keyOf = item => [item.session_id,item.round,item.eid,item.sha256].join("/");
  const chosen = i => records[i].find(r => keyOf(r) === I(i,"File").value);
  const selected = i => packets[i].tracks[Number(I(i,"Track").value) || 0];
  let records, packets, sources, cache, controller, generation = 0, loads, loading;
  let mode, full, view, offsets, cursors, axes, messages, stats, compatible, allowDelta;
  let active = 0, diff = {zones:[]};
  function message(text, failed = false) {
    el("compareMessage").textContent = text;
    el("compareMessage").classList.toggle("error",failed);
  }
  function pendingText() {
    el("compareResults").hidden = true;
    el("savePlot").disabled = el("saveComparison").disabled = true;
    message("正在读取本机采集记录…");
  }
  function title(session) {
    const text = session.title || session.sample_name || session.initial_title || session.summary || "未命名诊断";
    return (session.source === "synthetic" ? "模拟 · " : "") + text.slice(0,48) + " · " + session.id.slice(4,15);
  }
  function sourceCard(i) {
    const card = node("div",undefined,"waveSource");
    const row = node("div",undefined,"cmpTools");
    const link = button("查看证据", () => jump(i), "cmpJump");
    link.id = "cmp" + letters[i] + "Link";
    link.hidden = true;
    const name = node("strong",role(i));
    name.id = "cmp" + letters[i] + "Title";
    row.append(name,link);
    card.append(row);
    for (const [key,label] of [["Session","诊断会话"],["File","采集文件与轮次"],["Track","信号通道"]]) {
      const input = node("select");
      input.id = "cmp" + letters[i] + key;
      input.setAttribute("aria-label", letters[i] + " · " + label);
      if (key === "Session") {
        input.append(...sources.map(s => new Option(s.label,s.id)));
        input.onchange = () => changeSession(i);
      } else if (key === "File") input.onchange = () => read(i);
      else input.onchange = () => refresh(true);
      card.append(input);
    }
    const note = node("small");
    note.id = "cmp" + letters[i] + "Note";
    card.append(note);
    return card;
  }
  async function list(id) {
    if (!id) return [];
    if (id === "pending") return [...files.entries()].filter(([name,e]) => /\.csv$/i.test(name) && e.file && !sent.has(e.sha))
      .map(([name,e]) => ({name, sha256:e.sha, file:e.file, session_id:id, spec:csvSpecs[e.sha] || csvSpecs[name] || {}}));
    if (cache.has(id)) return cache.get(id);
    const localCache = cache;
    const state = await getJson("/api/session/" + encodeURIComponent(id));
    const rows = [];
    for (const round of [...state.rounds].reverse()) {
      if (!round.report) continue;
      for (const e of round.evidence || []) {
        if (e.kind !== "csv" || !e.sha256 || round.memory_only_shas?.includes(e.sha256)) continue;
        rows.push({session_id:id, round:round.round, eid:e.id, sha256:e.sha256, name:e.name});
      }
    }
    if (dialog().open && localCache === cache) cache.set(id,rows);
    return rows;
  }
  function setOptions(i,rows,wanted) {
    records[i] = rows;
    const f = I(i,"File");
    f.replaceChildren(...rows.map(r => new Option((r.round ? "第 " + r.round + " 轮 · " + r.eid + " · " : r.session_id === "temporary" ? r.sha256.slice(0,6)+" · " : "") + r.name,keyOf(r))));
    if (wanted) f.value = keyOf(wanted);
    if (!rows.length) f.add(new Option("此会话没有留存的波形",""));
    f.disabled = !rows.length;
  }
  async function changeSession(i) {
    const ticket = ++loads[i], token = generation;
    pendingText();
    loading[i] = true;
    I(i,"Link").hidden = true;
    I(i,"File").disabled = true;
    I(i,"Track").disabled = true;
    packets[i] = null;
    try {
      const rows = await list(I(i,"Session").value);
      if (token !== generation || ticket !== loads[i]) return;
      setOptions(i,rows,rows.find(r => r.sha256 !== chosen(1-i)?.sha256));
      await read(i);
    } catch (err) {
      if (token === generation && ticket === loads[i]) { loading[i]=false; message(err.message,true); }
    }
  }
  async function read(i, track = "") {
    const ticket = ++loads[i], token = generation;
    pendingText();
    const item = chosen(i);
    loading[i] = true;
    packets[i] = null;
    I(i,"Track").replaceChildren();
    I(i,"Track").disabled = true;
    I(i,"Link").hidden = true;
    I(i,"Note").textContent = "读取中…";
    try {
      if (!item) { I(i,"Note").textContent = "请换一份诊断或在对话中添加 CSV。"; return; }
      const {signal} = controller;
      const payload = item.file ? {file:{name:item.name,data:await dataOf(item.file,signal)},spec:item.spec} :
        {session_id:item.session_id,round:item.round,sha256:item.sha256};
      const w = await post(path,payload,signal);
      if (token !== generation || ticket !== loads[i]) return;
      if (w.sha256 !== item.sha256) throw Error("文件内容与所选记录不一致。");
      packets[i] = w;
      I(i,"Track").replaceChildren(...w.tracks.map((t,j) => new Option(t.name + " · " + t.raw_unit,j)));
      I(i,"Track").disabled = w.tracks.length < 2;
      if (track && w.tracks[track]) I(i,"Track").value = track;
      else if (w.task === "i2c") {
        const channel = w.tracks.findIndex(t => /sda/i.test(t.name));
        if (channel >= 0) I(i,"Track").selectedIndex = channel;
      }
      I(i,"Link").hidden = !w.origin.session_id;
      I(i,"Note").textContent = [tag(w),w.origin.board,w.task.toUpperCase(),w.point,w.samples + " 点",seconds(w.last-w.first)].filter(Boolean).join(" · ");
    } catch(err) {
      if (token === generation && ticket === loads[i]) I(i,"Note").textContent = err.message;
    } finally {
      if (token === generation && ticket === loads[i]) {
        loading[i] = false;
        if (!loading.some(Boolean)) refresh(true);
      }
    }
  }
  async function importPair(input) {
    const files = [...input.files];
    input.value = "";
    if (!files.length) return;
    if (files.length !== 2 || files.some(f=>!f.size || f.size>48*1024*1024 || !/\.csv$/i.test(f.name)))
      return message("请选择两份非空 CSV，每份不超过 48 MiB。",true);
    const token = ++generation;
    controller?.abort();
    controller = new AbortController();
    pendingText();
    el("swapWaves").disabled=true;
    loading = [true,true]; loads=[0,0];
    try {
      const local=[];
      for(const file of files) {
        const hash=await crypto.subtle.digest("SHA-256",await file.arrayBuffer());
        const sha256=Array.from(new Uint8Array(hash),b=>b.toString(16).padStart(2,"0")).join("");
        local.push({file,name:file.name,session_id:"temporary",sha256,spec:{}});
      }
      if(token!==generation) return;
      cache.set("temporary",local);
      packets=[null,null];
      sources=[{id:"temporary",label:"临时文件 · 关闭后清除"},...(sources||[]).filter(s=>s.id!=="temporary")];
      el("waveSources").replaceChildren(sourceCard(0),sourceCard(1));
      el("cmpAlign").value="start";
      el("cmpOffset").value=0;
      mode="overlay";
      for(let i=0;i<2;i++) setOptions(i,local,local[i]);
      await Promise.all([read(0),read(1)]);
    } catch (error) {
      if (token===generation) {loading=[false,false];message("读取文件失败 · "+error.message,true);}
    }
  }
  async function open(round, eid) {
    if (busy || dialog().open) return;
    const token = ++generation;
    cache = new Map();
    sources=[];
    mode = "overlay";
    records = [[],[]]; packets = [null,null]; loads = [0,0]; loading = [true,true];
    controller = new AbortController();
    el("waveSources").replaceChildren();
    el("swapWaves").disabled = true;
    el("comparePurpose").value = "neutral";
    el("cmpAlign").value = "start";
    el("cmpOffset").value = "0";
    el("cmpConditions").open = false;
    dialog().showModal();
    dialog().scrollTop = 0;
    pendingText();
    try {
      const workspace = await getJson("/api/workspace");
      if (token !== generation) return;
      const draft = await list("pending");
      if (token !== generation) return;
      sources = workspace.sessions.map(s => ({id:s.id,label:title(s)}));
      if (draft.length) sources.unshift({id:"pending",label:"当前对话 · 未提交的 CSV"});
      if (!sources.length) {
        message("点击「打开两份 CSV」开始临时比较，关闭后清除。请提供带单位的时间和信号列。也可在对话附件中指定单位与通道。");
        return;
      }
      const id = (!round && draft.length ? "pending" : sessionId) || sources[0].id;
      const rows = await list(id);
      if (token !== generation) return;
      el("waveSources").append(sourceCard(0),sourceCard(1));
      const wanted = rows.find(r => r.round === round && r.eid === eid);
      const other = rows.find(r => r.sha256 !== (wanted || rows[0])?.sha256);
      const pair = wanted ? [other || wanted,wanted] : [rows[0],other || rows[0]];
      if ((pair[0]?.round || 0) > (pair[1]?.round || 0)) pair.reverse();
      for (let i=0;i<2;i++) {
        I(i,"Session").value = id;
        setOptions(i,rows,pair[i]);
      }
      await Promise.all([read(0),read(1)]);
    } catch(err) {
      if (token === generation) message(err.message,true);
    }
  }
  async function jump(i) {
    const origin = packets[i]?.origin;
    if (!origin?.session_id || busy) return;
    const other = origin.session_id !== sessionId;
    if (other && !studio.allowSwitch()) return;
    dialog().close();
    if (other) await restoreSession(origin.session_id,true);
    if (origin.session_id !== sessionId) return;
    studio.panel(false);
    const article = document.querySelector('.round[data-round="'+origin.round+'"]');
    if (!article) return;
    article.open = true;
    const section = article.querySelector(".index");
    if (!section) return;
    section.open = true;
    const e = [...section.querySelectorAll("li")].find(item => item.querySelector("code")?.textContent === origin.evidence_id);
    if (e) { e.focus(); e.scrollIntoView({block:"center"}); }
  }
  function swap() {
    if (loading.some(Boolean) || !packets.every(Boolean)) return;
    const sides = letters.map((_,i) => [I(i,"Session").value,records[i],chosen(i),I(i,"Track").value]);
    for(let i=0;i<2;i++) {
      const [id,rows,item] = sides[1-i];
      I(i,"Session").value = id;
      setOptions(i,rows,item);
    }
    el("cmpOffset").value = -Number(el("cmpOffset").value);
    Promise.all([read(0,sides[1][3]),read(1,sides[0][3])]);
  }
  function samePoint(a,b) {
    const name = i => {
      const t = selected(i), w=packets[i];
      const channel = t.name.replace(/[_\s([](?:[muµμ]?v|logic)[)\]]?$/i,"").trim();
      return ((t === w.tracks[0] && w.point) || channel).toUpperCase();
    };
    const pins = a.probe && b.probe && selected(0) === a.tracks[0] && selected(1) === b.tracks[0];
    if (pins && JSON.stringify(a.probe) !== JSON.stringify(b.probe)) return false;
    return name(0) === name(1) || !!pins;
  }
  function conditions() {
    const [a,b] = packets;
    messages=[];
    compatible=true;
    allowDelta=true;
    function block(text) { messages.push(text); compatible=false; allowDelta=false; }
    function caution(text) { messages.push(text); allowDelta=false; }
    if (selected(0).unit !== selected(1).unit) block("逻辑电平与模拟电压量纲不同，仅并排显示。");
    if (a.origin.source !== b.origin.source) block("来源不同，不能将模拟或未提交数据与实测混为复测依据。");
    if (!samePoint(a,b)) block("测点或探针不一致，仅并排显示。");
    if (a.task !== b.task) caution("分析类型不同，指标不直接相减。");
    if (a.sha256 === b.sha256) caution("两侧是同一份原始采集，不能视为两次独立测量。");
    const diff=[],missing=[];
    for (const [key,label] of Object.entries(fields)) {
      if (a.setup[key] == null || b.setup[key] == null) missing.push(label);
      else if (a.setup[key] !== b.setup[key]) diff.push(label);
    }
    if (diff.length) caution("仪器条件有差异 · " + diff.join("、") + "。");
    if (missing.length && packets.some(w => ["dc","ripple"].includes(w.task)))
      caution("仪器条件未补齐，暂不计算幅值差。展开下方条件查看缺项。");
    if (Math.max(a.step,b.step) / Math.min(a.step,b.step) > 2)
      caution("采样间隔相差超过两倍，仅作形态对照。");
    if (packets.some(w => w.task === "reset" && w.max_gap > .01)) caution("复位采样存在较大间隙，不能据此确认短脉冲消失。");
    for(const [i,w] of packets.entries()) for (const text of w.warnings) messages.push(letters[i]+" · "+text);
    if (!messages.length) messages.push("量纲与测点一致。请核对两次采集的工况及时间基准。");
    if (!compatible) mode = "split";
    el("cmpOverlay").disabled = !compatible;
    el("cmpOverlay").setAttribute("aria-pressed",String(mode === "overlay"));
    el("cmpSplit").setAttribute("aria-pressed",String(mode === "split"));
  }
  function firstEdge(track, up) {
    if (track.max === track.min) return null;
    const mid = (track.max + track.min) / 2;
    const idx = track.points.findIndex((p,j,arr) => j &&
      (up ? p[1] >= mid && arr[j-1][1] < mid : p[1] <= mid && arr[j-1][1] > mid));
    return idx < 0 ? null : track.points[idx][0];
  }
  function align() {
    let anchor = packets.map(w => w.first);
    const alignment = el("cmpAlign").value;
    if (alignment === "time") anchor=[0,0];
    if (alignment === "edge" || alignment === "event") {
      let match;
      if (alignment === "event") match = packets.map(w => w.events[0]?.start);
      else {
        for (const up of [true,false]) {
          match = packets.map((w,i) => selected(i).points.length === w.samples ? firstEdge(selected(i),up) : null);
          if (match.every(Number.isFinite)) break;
        }
      }
      if (!match.every(Number.isFinite)) {
        el("cmpAlign").value = "start";
        messages.push("缺少可匹配的完整边沿或事件，已使用选窗起点。");
      } else anchor=match;
    }
    let delta=Number(el("cmpOffset").value) * 1e-6;
    if (!Number.isFinite(delta) || Math.abs(delta)>1e6) {
      delta=0; el("cmpOffset").value="0"; messages.push("偏移超出显示范围，已复位。");
    }
    offsets=[-anchor[0],-anchor[1]+delta];
    full = [Math.min(...packets.map((w,i) => w.first+offsets[i])), Math.max(...packets.map((w,i) => w.last+offsets[i]))];
    if (Math.min(...packets.map((w,i)=>w.last+offsets[i])) <= Math.max(...packets.map((w,i)=>w.first+offsets[i])))
      messages.push("两个窗口没有时间交集，请修改时间基准或偏移。");
  }
  // Compare actual, time-matched samples only. No interpolation or inference from reduced envelopes.
  function differences() {
    if (!compatible || !allowDelta) return {zones:[]};
    const [a,b] = [selected(0).points,selected(1).points];
    if (a.length !== packets[0].samples || b.length !== packets[1].samples)
      return {zones:[], note:"当前绘图为分段极值，未按缩减后的点做时域差值。"};
    const step = Math.min(...packets.map(w=>w.step));
    const tolerance = step * .001;
    let i=0,j=0,peak=0;
    const pairs=[];
    while(i<a.length && j<b.length) {
      const left=a[i][0]+offsets[0],right=b[j][0]+offsets[1];
      if (left<right-tolerance) { i++;continue; }
      if (right<left-tolerance) { j++;continue; }
      const signed=b[j][1]-a[i][1];
      if (!Number.isFinite(signed)) return {zones:[], note:"幅值差超出有效范围。"};
      pairs.push({t:left,d:signed});
      peak=Math.max(peak,Math.abs(signed));
      i++;j++;
    }
    if (pairs.length<3) return {zones:[],note:"对齐后同一时刻的样点不足 3 对，不做区间差值。"};
    const logical=selected(0).unit==="logic";
    const units=logical ? "逻辑值" : "mV";
    const format=v=>fmt(v*(logical?1:1000),5)+" "+units;
    const info=pairs.length + " 对样点 · 同时刻最大绝对差 " + format(peak);
    if (!peak) return {zones:[], note:info};
    const groups=[];
    let group;
    for (const {t,d} of pairs) {
      if (Math.abs(d) < peak*.8) { group=null; continue; }
      if (!group || t-group.end>step*1.51 || Math.sign(group.d)!==Math.sign(d)) {
        group={start:t,end:t,at:t,d};
        groups.push(group);
      }
      group.end=t;
      if (Math.abs(d)>Math.abs(group.d)) { group.at=t; group.d=d; }
    }
    const zones=groups.sort((l,r)=>Math.abs(r.d)-Math.abs(l.d) || l.start-r.start).slice(0,3);
    for(const g of zones) g.label="B−A "+(g.d>0?"+":"")+format(g.d)+" · "+seconds(g.at);
    return {zones,note:info+"。标出绝对差达到本次峰值 80% 的前 "+zones.length+" 段，仅作对比。"};
  }
  function renderDifference() {
    const row=el("cmpDifference");
    row.replaceChildren();
    if(!diff.note) return;
    row.append(node("small",diff.note));
    row.title="图上时间经过对齐，仅匹配时差不超过较小采样间隔 0.1% 的样点。未作插值。";
    for(const g of diff.zones){
      const jump=button(g.label,()=>{
        const pad=Math.max((full[1]-full[0])*.045,Math.min(...packets.map(w=>w.step))*4);
        view=[Math.max(full[0],g.start-pad),Math.min(full[1],g.end+pad)];
        cursors=[g.at];active=1;draw();
        el("waveCanvas").scrollIntoView({block:"nearest"});
      },"deltaZone");
      jump.title="转到差异区间 · "+seconds(g.start)+" 至 "+seconds(g.end);
      row.append(jump);
    }
  }
  function metricRows() {
    const tracks=letters.map((_,i) => selected(i));
    const values=tracks.map(t => {
      const fields=[];
      if (t.unit==="V") fields.push(["峰峰值",t.pp*1000,"mV"],["最低",t.min,"V"],["最高",t.max,"V"],["均值",t.mean,"V"]);
      return fields;
    });
    const rows = new Map();
    for(let i=0;i<2;i++){
      const w=packets[i];
      const channelValues = values[i].map(([k,v,u]) => [k + (w.tracks.length > 1 ? " · 所选通道" : ""),v,u]);
      const data = [...channelValues,...w.readings.map(r => [r.label,r.value,r.unit]),
        ["原始采样点",w.samples,"点"],["最大采样间隔",w.max_gap*1000,"ms"],["选窗时长",(w.last-w.first)*1000,"ms"]];
      for (const [key,value,unit] of data) {
        const k=key+" "+unit;
        const row=rows.get(k) || {key,unit,items:[null,null]};
        if(row.items[i] == null) row.items[i]=value;
        rows.set(k,row);
      }
    }
    return [...rows.values()].map(({key,unit,items}) => {
      const text = items.map(v => v == null ? "—" : (typeof v==="number" ? fmt(v,6) : v) + (unit ? " "+unit : ""));
      let delta="—";
      if (allowDelta && unit && items.every(v => v!==null && Number.isFinite(Number(v))) && !["事务","复位脉冲"].includes(key)) {
        const diff=Number(items[1])-Number(items[0]);
        delta=(diff>0?"+":"")+fmt(diff)+" "+unit;
      }
      return [key,...text,delta];
    });
  }
  function table(head,rows) {
    const grid=node("table");
    const first=grid.createTHead().insertRow();
    for(const v of head) first.append(node("th",v));
    const body=grid.createTBody();
    for(const info of rows) {
      const tr=body.insertRow();
      info.forEach((v,i) => tr.append(node(i===0?"th":"td",v)));
    }
    return grid;
  }
  function metaRows() {
    const both=(label,fn)=>[label,...packets.map(fn)];
    return [both("位置",nameOf),both("来源",w => tag(w)+" · "+(w.origin.session_id || "临时读取")),
      both("原始选窗",w => w.window.join(" ‒ ")+" "+w.time_unit),both("测点 / 探针",w=>[w.point,w.probe?.join(".")].filter(Boolean).join(" · ")||"未指定"),
      ...Object.entries(fields).map(([k,name]) => both(name,w => w.setup[k] ?? "未记录")),
      both("绘图点数",(w,i) => selected(i).points.length + " / " + w.samples),
      both("SHA-256",w=>w.sha256)];
  }
  function renderInfo() {
    stats=metricRows();
    diff=differences();
    renderDifference();
    const titles=letters.map((_,i)=>role(i));
    el("waveMetrics").replaceChildren(table(["原选窗指标",...titles,"B − A"],stats));
    el("cmpMetadata").replaceChildren(table(["采集信息",...titles],metaRows()));
    const status = el("compareStatus");
    status.classList.toggle("limited",!allowDelta);
    status.replaceChildren(...messages.map(s=>node("span",s)));
    const events=el("waveEvents");
    events.replaceChildren();
    for(const [i,w] of packets.entries()){
      I(i,"Title").textContent = role(i);
      const row=node("div",undefined,"waveEventRow");
      row.append(node("strong",letters[i]));
      if (!w.events.length) row.append(node("small","此窗口无可定位的事件"));
      for(const e of w.events){
        const jump=button(e.label+" · "+seconds(e.start-w.first),() => {
          const lo=e.start+offsets[i],hi=e.end+offsets[i];
          const pad=Math.max((w.last-w.first)*.045,(hi-lo)*.15,w.step*3);
          view=[Math.max(full[0],lo-pad),Math.min(full[1],hi+pad)];
          cursors=[lo,...(hi>lo?[hi]:[])];
          active=0;
          draw();
        }, e.warn?"eventAlert":"eventNormal");
        jump.title=e.detail+" · 时间相对于本次选窗起点";
        row.append(jump);
      }
      events.append(row);
    }
  }
  function refresh(reset) {
    if (loading.some(Boolean)) return;
    if (!packets.every(Boolean)) {
      message("请在两侧分别选择可读取的 CSV。可选另一份诊断或当前未提交的附件。");
      return;
    }
    message("");
    conditions();
    align();
    if (reset) { view=[...full]; cursors=[]; active=0; }
    el("compareResults").hidden=false;
    el("swapWaves").disabled = false;
    el("savePlot").disabled=el("saveComparison").disabled=false;
    renderInfo();
    draw();
  }
  function svg(tag,attrs={},value) {
    const s = document.createElementNS("http://www.w3.org/2000/svg",tag);
    for (const [key,val] of Object.entries(attrs)) s.setAttribute(key,val);
    if (value!==undefined) s.textContent=value;
    return s;
  }
  function nearest(i,relative) {
    const t=relative-offsets[i], p=selected(i).points;
    if (t<p[0][0] || t>p.at(-1)[0]) return null;
    let lo=0,hi=p.length-1;
    while (lo<hi) {
      const mid=(lo+hi)>>1;
      if (p[mid][0]<t) lo=mid+1; else hi=mid;
    }
    return lo && Math.abs(p[lo-1][0]-t)<=Math.abs(p[lo][0]-t)?p[lo-1]:p[lo];
  }
  function readout() {
    const texts=cursors.map((t,j) => {
      const values=packets.map((w,i) => {
        const near=nearest(i,t);
        return letters[i]+" "+(near ? fmt(near[1],6)+" "+selected(i).unit : "—");
      });
      return (j+1)+" · "+seconds(t)+"  "+values.join("  ");
    });
    if (cursors.length===2) {
      const delta=Math.abs(cursors[1]-cursors[0]);
      texts.push("Δt "+seconds(delta)+(delta>0 ? " · 1/Δt "+fmt(1/delta)+" Hz":""));
    }
    return texts;
  }
  function draw() {
    const area=el("waveCanvas");
    const width=Math.max(320,Math.floor(area.clientWidth));
    const split=mode==="split", stack=split && width<675;
    const h=stack?240:width<600?255:300;
    const height=stack?2*h:h;
    const root=svg("svg",{width,height,viewBox:"0 0 "+width+" "+height,role:"img","aria-label":"对比波形，横轴为对齐时间",
      "font-family":"Segoe UI, Microsoft YaHei, sans-serif","font-size":"12"});
    const style=getComputedStyle(dialog());
    const ink=k=>style.getPropertyValue("--"+k).trim();
    const palette=[ink("mint"),ink("blue")];
    root.append(svg("rect",{width,height,fill:ink("control"),rx:10}));
    const span=view[1]-view[0];
    if (!(span>0) || !Number.isFinite(span)) return message("显示窗口过窄，请恢复全览或调整偏移。",true);
    const [factor,unit]=timeScale(span);
    axes=[];
    const panels=split?[[0],[1]]:[[0,1]];
    for(const [n,indices] of panels.entries()) {
      const boxW=split&&!stack?width/2:width, start=stack?0:boxW*n, top=stack?n*h:0;
      const left=start+(boxW<450?56:69), right=start+boxW-17, bottom=top+h-36, high=top+49;
      const axis={left,right,top,bottom}; axes.push(axis);
      const tracks=indices.map(i=>selected(i));
      const digital=tracks.every(t=>t.unit==="logic");
      const min=digital?0:Math.min(...tracks.map(t=>t.min)), max=digital?1:Math.max(...tracks.map(t=>t.max));
      const margin=(max-min)*.1 || Math.max(.003,Math.abs(max)*.06);
      const x=t=>left+(t-view[0])/span*(right-left);
      const y=v=>bottom-(v-min+margin)/(max-min+2*margin)*(bottom-high);
      const label=(px,py,text,attrs={})=>root.append(svg("text",{x:px,y:py,fill:ink("muted"),...attrs},text));
      for(const [j,i] of indices.entries()){
        const track=selected(i);
        const room=boxW/indices.length;
        const legend=letters[i]+"   "+track.name+"  ·  "+packets[i].name;
        const len=Math.max(9,Math.floor((room-42)/7.8));
        const xp=start+j*room+14;
        root.append(svg("circle",{cx:xp+4,cy:top+20,r:4,fill:palette[i]}));
        label(xp+16,top+24,legend.length>len?legend.slice(0,len-1)+"…":legend,{fill:palette[i],"font-weight":"600"});
      }
      const ticks=boxW<500?3:boxW<760?5:8;
      for(let i=0;i<=ticks;i++){
        const t=view[0]+span*i/ticks, xx=x(t);
        root.append(svg("line",{x1:xx,y1:high,x2:xx,y2:bottom,stroke:ink("line")}));
        label(xx,bottom+20,fmt(t*factor,5)+(i===ticks?" "+unit:""),{"text-anchor":i===ticks?"end":i===0?"start":"middle"});
      }
      for(let j=0;j<=(digital?1:4);j++){
        const v=min+(max-min)*j/(digital?1:4);
        if(max===min && j) break;
        const yy=y(v);
        root.append(svg("line",{x1:left,x2:right,y1:yy,y2:yy,stroke:ink("stroke"),"stroke-dasharray":"3 4"}));
        label(left-8,yy+4,fmt(v,4),{"text-anchor":"end"});
      }
      label(left-8,high-4,digital?"逻辑":"V",{"text-anchor":"end",fill:ink("faint")});
      const clipId="traceClip"+n;
      const clip=svg("clipPath",{id:clipId});
      clip.append(svg("rect",{x:left,y:high,width:right-left,height:bottom-high}));
      const group=svg("g",{"clip-path":"url(#"+clipId+")"});
      root.append(clip,group);
      for(const g of diff.zones) {
        const band=x(g.start),end=x(g.end);
        if(end<left || band>right) continue;
        group.append(svg("rect",{x:band-2,y:high,width:Math.max(4,end-band+2),height:bottom-high,
          fill:ink("lilac"),opacity:.12}));
        group.append(svg("rect",{x:band-2,y:high,width:Math.max(4,end-band+2),height:3,fill:ink("lilac")}));
      }
      for(const i of indices){
        const w=packets[i],t=selected(i);
        const inX=time=>x(time+offsets[i]);
        for(const evt of w.events) {
          const x1=inX(evt.start),x2=inX(evt.end);
          if(x2<left || x1>right) continue;
          const color=evt.warn?ink("amber"):palette[i];
          const shade=svg("rect",{x:x1-1,y:high,width:Math.max(3,x2-x1),height:bottom-high,fill:color,opacity:evt.warn ? .115 : .05});
          shade.append(svg("title",{},letters[i]+" · "+evt.label));
          group.append(shade);
          group.append(svg("line",{x1,x2:x1,y1:high,y2:bottom,stroke:color,opacity:.44,"stroke-dasharray":"4 4"}));
        }
        const points=t.points;
        const ops=[];
        let priorX=null;
        for(let j=0;j<points.length;j++){
          const [tm,v]=points[j];
          const xx=inX(tm),yy=y(v);
          if(xx<left && j+1<points.length && inX(points[j+1][0])<left) continue;
          if(priorX!==null && priorX>right) break;
          const px=xx.toFixed(2),py=yy.toFixed(2);
          if (priorX===null) ops.push("M"+px+" "+py);
          else if(digital) ops.push("H"+px+"V"+py);
          else ops.push("L"+px+" "+py);
          priorX=xx;
        }
        const curve=svg("path",{d:ops.join(""),stroke:palette[i],fill:"none","stroke-width":1.8,
          "stroke-linejoin":"round","stroke-dasharray":!split&&i?"6 3":"none"});
        group.append(curve);
      }
      for(const [j,cursor] of cursors.entries()) {
        const cx=x(cursor);
        if(cx<left-1 || cx>right+1) continue;
        root.append(svg("line",{x1:cx,y1:high-5,x2:cx,y2:bottom,stroke:ink("ink"),"stroke-width":1,"stroke-dasharray":"5 3"}));
        label(cx,high-10,String(j+1),{"text-anchor":"middle",fill:ink("ink"),"font-weight":"bold"});
        for(const i of indices) {
          const sample=nearest(i,cursor);
          if (sample) group.append(svg("circle",{cx:x(sample[0]+offsets[i]),cy:y(sample[1]),r:3.8,fill:palette[i],stroke:ink("control")}));
        }
      }
    }
    area.replaceChildren(root);
    const detail=readout(), reduced=packets.some((p,i)=>p.samples>selected(i).points.length);
    el("cursorReadout").replaceChildren(...detail.map(t=>node("span",t)),
      node("small",(reduced?"已保留分段极值，游标读取最近绘图点。":"游标取最近采样点。")+
        (detail.length?"":"单击放置游标 1、2，拖动框选放大。")));
  }
  function gestures() {
    const area=el("waveCanvas");
    area.tabIndex=0;
    area.setAttribute("aria-label","单击放置游标，左右键移动游标，回车切换，Home 恢复全览");
    let drag;
    function px(e) { return e.clientX - area.getBoundingClientRect().left; }
    function position(x,axis) { return view[0]+Math.min(1,Math.max(0,(x-axis.left)/(axis.right-axis.left)))*(view[1]-view[0]); }
    area.onpointerdown=e=>{
      if(!e.isPrimary || e.button!==0) return;
      const x=px(e),y=e.clientY-area.getBoundingClientRect().top;
      const axis=axes.find(a=>x>=a.left && x<=a.right && y>=a.top && y<=a.bottom);
      if(!axis) return;
      area.setPointerCapture(e.pointerId);
      const rect=svg("rect",{x,y:axis.top+40,width:0,height:axis.bottom-axis.top-40,fill:"#64cdb2",opacity:.22});
      area.firstElementChild.append(rect);
      drag={axis,x,rect};
    };
    area.onpointermove=e=>{
      if(!drag || !e.isPrimary) return;
      const x=Math.max(drag.axis.left,Math.min(drag.axis.right,px(e)));
      drag.rect.setAttribute("x",Math.min(drag.x,x));
      drag.rect.setAttribute("width",Math.abs(x-drag.x));
    };
    area.onpointerup=e=>{
      if (!drag || !e.isPrimary) return;
      const {axis,x}=drag;
      drag=null;
      const a=position(x,axis), b=position(px(e),axis);
      if(Math.abs(px(e)-x)>6 && Math.abs(a-b)>(full[1]-full[0])*1e-8) view=[Math.min(a,b),Math.max(a,b)];
      else { cursors[active]=a; active=1-active; }
      draw();
    };
    area.onpointercancel=()=>{drag=null;draw();};
    area.onkeydown=e=>{
      if(!["ArrowRight","ArrowLeft","Home","Enter"].includes(e.key)) return;
      e.preventDefault();
      if(e.key==="Home") view=[...full];
      else if(e.key==="Enter") {
        if(cursors[active]===undefined) cursors[active]=(view[0]+view[1])/2;
        active=1-active;
      } else {
        const delta=(view[1]-view[0])*(e.key==="ArrowRight"?1:-1)/(e.shiftKey?20:200);
        cursors[active]=Math.max(view[0],Math.min(view[1],(cursors[active]??(view[0]+view[1])/2)+delta));
      }
      draw();
    };
  }
  function exportReport() {
    const safe=v=>String(v).replace(/[\\\x60_*<>\[\]#|]/g,"\\$&").replace(/[\r\n]/g," ");
    const rows=["# 波形对比记录","","用途按用户选择填写。仅用于观察与复核，不改变诊断结论。","",
      "时间基准 · "+el("cmpAlign").selectedOptions[0].text+" · B 偏移 "+el("cmpOffset").value+" µs",
      "当前视图 · "+view.map(seconds).join(" 至 "),"",...messages.map(s=>"- "+safe(s)),""];
    if(diff.note) rows.push("## 对齐后的采样差异","",safe(diff.note),
      "仅匹配时差不超过较小采样间隔 0.1% 的样点，未作插值。","",
      ...diff.zones.map(g=>"- "+safe(g.label)+" · "+seconds(g.start)+" 至 "+seconds(g.end)), "");
    for(const i of [0,1]){
      const w=packets[i];
      rows.push("## "+letters[i]+" · "+role(i)+" · "+safe(nameOf(w)),"","- 选中通道 · "+safe(selected(i).name)+
        " · "+selected(i).raw_unit+" · "+w.task.toUpperCase());
      for(const row of metaRows()) rows.push("- "+row[0]+" · "+safe(row[i+1]));
      rows.push("","事件时间相对于各自选窗起点。","");
      for(const e of w.events) rows.push("- "+safe(e.label)+" · "+seconds(e.start-w.first)+
        (e.end>e.start?" 至 "+seconds(e.end-w.first):"")+" · "+safe(e.detail));
      rows.push("");
    }
    rows.push("## 原选窗指标","","| 指标 | A | B | B − A |","| --- | --- | --- | --- |");
    for(const row of stats) rows.push("| "+row.map(safe).join(" | ")+" |");
    if(cursors.length) rows.push("","## 游标 · 最近绘图点","",...readout().map(s=>"- "+safe(s)));
    rows.push("","图形视窗仅改变显示范围。差值缺失表示不可直接比较，或该项没有可用数字。");
    download("Board-Agent-波形对比.md",rows.join("\n"),"text/markdown;charset=utf-8");
  }
  function start() {
    el("openComparison").onclick=()=>open();
    el("swapWaves").onclick=swap;
    el("cmpImport").onclick=()=>el("cmpPair").click();
    el("cmpPair").onchange=e=>importPair(e.target);
    el("comparePurpose").onchange=()=>{
      if (packets?.length === 2 && packets.every(Boolean)) renderInfo();
      for(let i=0;i<2;i++) if(I(i,"Title")) I(i,"Title").textContent=role(i);
    };
    for(const [key,value] of [["cmpOverlay","overlay"],["cmpSplit","split"]])
      el(key).onclick=()=>{mode=value;refresh(false);};
    el("cmpAlign").onchange=el("cmpOffset").onchange=()=>refresh(true);
    el("cmpClear").onclick=()=>{cursors=[];active=0;draw();};
    el("cmpReset").onclick=()=>{view=[...full];draw();};
    el("savePlot").onclick=()=>{
      const graph=el("waveCanvas").firstElementChild.cloneNode(true);
      graph.prepend(svg("title",{},packets.map(nameOf).join(" / ")),
        svg("desc",{},messages.concat(readout()).join(" ")));
      download("Board-Agent-波形对比.svg",new XMLSerializer().serializeToString(graph),"image/svg+xml;charset=utf-8");
    };
    el("saveComparison").onclick=exportReport;
    gestures();
    new ResizeObserver(()=>{
      if (dialog().open && !el("compareResults").hidden && axes && packets.every(Boolean)) draw();
    }).observe(el("waveCanvas"));
    dialog().addEventListener("close",()=>{
      ++generation;
      controller?.abort();
      cache?.clear();
      axes=null; records=packets=[];
      el("compareResults").hidden=true;
      for (const key of ["waveSources","waveCanvas","waveEvents","cmpDifference","waveMetrics","cmpMetadata","compareStatus","cursorReadout"])
        el(key).replaceChildren();
    });
  }
  return {start,open};
})();
