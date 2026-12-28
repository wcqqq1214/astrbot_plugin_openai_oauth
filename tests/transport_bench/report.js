"use strict";
const $ = id => document.getElementById(id);
const db = JSON.parse($("data").textContent);
const axes = {
  useful_ms:["首个有效输出","首个非空白正文或工具参数增量。推理摘要、元数据和空白增量不计入。"],
  paid_useful_ms:["含预热的首次输出","将本轮提前握手耗时加回首个有效输出，未预热的轮次保持原值。"],
  first_text_ms:["首个正文","首个非空白正文增量。工具参数不计入。"],
  first_args_ms:["首个工具参数","首个非空白函数参数增量在解码器可用的时刻。"],
  args_done_ms:["参数收齐","当前请求最后一次参数完成事件的时间。"],
  sentence_visible_ms:["首句可见","本地浏览器帧检查到首句标点，仅测带独立正文预览的路径。"],
  paid_sentence_visible_ms:["含预热的首句可见","在浏览器首句可见时间上加回提前握手的墙钟耗时。"],
  card_visible_ms:["首卡可见","浏览器首次检测到可见的卡片容器，包括之后校验失败的卡片。"],
  paid_card_visible_ms:["含预热的首卡可见","在浏览器首卡可见时间上加回提前握手的墙钟耗时。"],
  ink_ms:["主图首笔","首次检测到可见的主图几何图元，文字和框架不计入。"],
  ink_group_ms:["首组图元","首次同屏检测到至少 4 个主图几何图元。"],
  last_mark_ms:["主图最后更新","测量窗口内最后一次可见图形结构变化。"],
  card_complete_ms:["整卡完成","仅纳入通过编译校验、浏览器检测到完成态且页面未隐藏的卡片。"],
  elapsed_ms:["整轮完成","本轮所有 Provider 请求结束，含必要的阶段协调。浏览器收尾单列。"],
  paid_elapsed_ms:["含预热的整轮完成","整轮完成加上提前握手耗时，含并行握手时的实际墙钟时间。"],
  request_useful_ms:["单请求首个有效输出","每次请求独立计时。可按连接复用、缓存或增量上传状态筛选。","request"],
  request_first_text_ms:["单请求首个正文","从该请求开始到解码第一个非空白正文增量。","request"],
  request_first_args_ms:["单请求首个工具参数","从该请求开始到解码第一个非空白工具参数增量。","request"],
  provider_text_ms:["正文首次回调","从请求开始到 Provider 交付首个非空白正文片段。","request"],
  provider_args_ms:["参数首次回调","从请求开始到工具观察器收到首个非空白参数片段。","request"],
  created_ms:["响应创建","收到并解码 response.created 的时间。","request"],
  first_item_ms:["首个输出项","首次解码 output_item.added，可能是推理项或空消息。","request"],
  first_reasoning_item_ms:["首个推理项","上游首次声明推理项，无需出现推理正文。","request"],
  first_reasoning_ms:["首个推理增量","首个非空白推理或摘要增量。","request"],
  first_tool_ms:["首次工具声明","首个函数或自定义工具调用项的起点。","request"],
  first_content_ms:["首个内容信号","包含推理、工具声明、参数、拒绝或正文。正文首次回调另计。","request"],
  dispatch_to_sent_ms:["HTTP 调用到写完","包含取连接、必要的建连与请求写入。","request"],
  sent_to_headers_ms:["写完到响应头","POST 写完至响应头到达，含网络、代理和上游处理。","request"],
  headers_to_text_ms:["响应头到正文","从 POST 响应头到解码首个非空白正文，可能包含推理等待。","request"],
  text_to_provider_ms:["正文到回调","从正文解码到 Provider 首次交付正文。","request"],
  sent_to_created_ms:["写完到响应创建","请求体交给传输层到解码响应创建事件。","request"],
  created_to_item_ms:["创建到首项","响应创建与首个输出项的解码时间差。含上游处理、网络和本地调度。","request"],
  created_to_item_network_ms:["创建到首项的读取间隔","两个事件所对应的用户态解密读取时间差。","request"],
  item_to_provider_ms:["首项到首次回调","首个输出项到 Provider 第一次交付有效正文或参数。","request"],
  provider_to_terminal_ms:["首次回调到终态","第一次交付有效增量到解码终态。","request"],
  terminal_tail_ms:["终态到请求结束","终态解码后完成组装、清理和最终交付的总用时。","request"],
  terminal_network_to_exit_ms:["终态读取到请求结束","终态所在的解密读取至请求结束。同批较早事件的处理也包含在内。","request"],
  terminal_to_drain_ms:["终态到开始读尾","终态解码到 SDK 再次迭代并丢弃剩余 SSE 数据。","request"],
  drain_ms:["HTTP 读尾","实测的读尾区间，包含 SDK 清理。跳过读尾时留空。","request"],
  drain_to_exit_ms:["读尾后收尾","SDK 读尾结束至请求结束。","request"],
  request_elapsed_ms:["单请求完成","单个子请求从开始到结束，包含终态处理和关闭。","request"],
  after_send_ms:["写入后等待有效输出","从请求体写入完成到解码出首个正文或工具参数，含上游处理和往返。","request"],
  tcp_ms:["TCP 连接","事件循环观测的 socket 连接耗时。有代理时只覆盖到代理的一段。","request"],
  connect_ms:["HTTP 建连","httpcore 建立 TCP 连接的耗时，可能包含 DNS 与调度时间。","request"],
  proxy_tls_ms:["代理 TLS","仅计算到 HTTPS 代理的外层握手。","request"],
  proxy_connect_ms:["代理 CONNECT","从 CONNECT 发起到代理返回响应头，包括被拒绝的尝试。","request"],
  tls_duration_ms:["目标 TLS","新版 HTTP 探针只计目标站成功完成的 TLS 握手。WS 取 asyncio 的握手区间。","request"],
  ws_upgrade_ms:["WebSocket 升级","本轮内 TLS 握手结束到 WS 连接可用，不含轮前预热。","request"],
  pool_wait_ms:["HTTP 等待连接","单次请求在 httpcore 等待分配连接的时间。","request"],
  pool_lookup_ms:["WS 查找连接","查找可用空闲连接耗时，繁忙连接不进入候选。","request"],
  headers_ms:["HTTP 响应头","从请求开始到收到 HTTP 响应头。","request"],
  first_frame_ms:["WebSocket 首条消息","首次从 aiohttp 取得完整的应用消息，可能只有元数据。","request"],
  first_event_ms:["首个事件","SDK 或 WS 解码器交付首个事件的时间，可能早于任何有效正文。","request"],
  sent_ms:["请求发送完成","从单次请求开始到请求体交给传输层，含构造、连接和发送。未测服务端确认。","request"],
  send_ms:["请求体写入","请求体写入传输层的时间，不含握手。HTTP 请求压缩在发送前完成。","request"],
  useful_network_ms:["有效数据到达","首个有效输出对应的本地解密读取时刻。包含读取调度，无法分离代理缓冲。","request"],
  network_to_decode_ms:["读取到解码","用户态解密读取到首个有效增量解码完成的间隔，含本机调度和前置事件。","request"],
  decode_to_provider_ms:["解码到回调","最近一次增量解码到首次有效正文或参数回调。","request"],
  provider_to_ui_ms:["回调到 UI 接收","首次有效回调到 Intelligent UI 参数解析入口或正文队列。","request"],
  ui_queue_ms:["正文入队到解析","从首段有效正文入队到编译器开始消费，含有意等待首句的时间。","request"],
  network_to_provider_ms:["读取到首次回调","首个有效增量对应的本地解密读取到 Provider 首次有效回调。","request"],
  text_network_span_ms:["正文读取跨度","首末有效正文增量对应的本地解密读取相隔多久。同一次读取记为零。","request"],
  args_network_span_ms:["参数读取跨度","首个有效参数至参数完成事件对应的本地解密读取跨度。","request"],
  output_gap_p90_ms:["输出事件间隔 P90","每个请求中，连续正文和参数事件的间隔 P90，包含空白增量。","request"],
  event_count:["事件数","每次请求交付的事件数，包含元数据和终态。","request","次"],
  event_gap_p50_ms:["事件间隔 P50","每次请求中，连续解码事件的间隔中位数，包含元数据。","request"],
  event_gap_p90_ms:["事件间隔 P90","每次请求中，连续解码事件的间隔 P90，包含元数据。","request"],
  event_gap_max_ms:["最大事件间隔","连续解码事件的最大间隔。WS 的 Ping 和 Pong 无需交给应用层，不计入解码事件。","request"],
  max_read_gap_ms:["最大读取间隔","从写完请求开始，用户态解密读取之间的最大间隔，包含第一次等待。排除无法归属的 HTTP/2 共享读取。","request"],
  burst_ms:["有效输出跨度","最后一个有效增量与第一个之间的时间差，单增量为 0。","request"],
  effective_silence_ms:["最长有效输出等待","首尾等待与有效正文或参数之间的最大间隔。空白增量不计入，无法判断的记录留空。","request"],
  body_bytes:["请求体字节","构造的应用层请求体大小。写入失败时也可能存在。压缩实验另列编码后的大小。","bytes"],
  encoded_bytes:["编码后上传字节","压缩对照专用。HTTP 取编码后的请求正文，WS 取带掩码的帧，均不含 TLS 开销。","request","bytes"],
  input_tokens:["输入 token","所有请求输入 token 之和，包含缓存。","token"],
  cached_tokens:["缓存 token","上游 usage 报告复用的输入 token，零值不能证明缓存初始状态。","token"],
  output_tokens:["输出 token","全部请求输出之和，含推理 token。","token"],
  reasoning_tokens:["推理 token","上游 usage 报告的推理 token，属于输出的一部分。","token"],
  total_tokens:["总 token","上游报告的输入与输出合计，包含同轮的全部并行与续接请求。","token"],
  cpu_ms:["进程 CPU 时间","测试进程消耗，包含插桩与编译，不含浏览器和代理。"]
};
const kind = {
  chat:"短问",essay:"长文",long:"长时间生成",lookup:"查询",followup:"追问",leg1:"首次调用",leg2:"再次调用",leg3:"结果答复",
  left:"并发左路",right:"并发右路",card_tool:"卡片参数",drawing:"绘图",lead:"首句与标题",detail:"续画",
  first:"首次请求",next:"紧邻请求",idle:"空闲后请求",image:"图文输入",prepare:"预热输入",generate:"生成"
};
const intros = {
  1:"两道新的生活短问。第二轮沿用同一会话标识，是否复用以每条记录的实际连接为准。",
  2:"两道约六百字的长文任务。原 Astra 未完整分组的记录保留在补充样本中，主对照使用完整复测。",
  3:"先查询含 320 条记录的盘点表，再基于同一份真实历史追问。F 组先执行，以便各组共享相同的加密推理和上一条回答。",
  4:"强制调用同一个订单查询工具。只接收参数，测试不会执行真实工具。",
  5:"沿用客流与温度两道题、完整工具定义和参数解析器。首个参数、参数收齐与整卡通过校验是三个独立时刻。",
  6:"连续两次查询后生成答复。工具返回固定的模拟结果，其他组复用 F 组生成的同一段历史。",
  7:"通勤计算与客流交互卡片。首卡可能先显示局部内容，请同时查看整卡完成数。",
  8:"单阶段 Markdown + JSX 绘图。沿用历史版单次生成提示，交给固定版本的 Intelligent UI 编译与渲染。",
  9:"单阶段生成带时间轴的交互动画。主图更新仅统计测量期间可见几何图元的变化。",
  10:"同一会话并发请求首句与绘图。首句完成后开放卡片预览，逐轮详情可查看两条请求的重叠时间。",
  11:"由固定版本的编译器按实际生成的主图前缀决定是否续画。第二阶段输入可能不同，整轮数据只能描述体验。固定前缀另有对照。",
  12:"同一会话同时提交两道独立短问。整轮时间取两路均结束的时刻，用量则累加。",
  13:"真实上游长文。仅这项实验把各条路径的读取上限都设为 240 秒，用于观察较长推理和中间网络的表现。插件默认超时不变。",
  14:"各组收到相同的已画前缀。首卡可能先于新正文出现，首笔也可能含已有图元。请选择首个有效输出比较模型续画的等待。",
  15:"同一 Provider 先发两次相邻请求，再空闲约 6.25 秒。K 只替换连接池配置，L 只读完终态尾部，B 同时启用两项。",
  16:"同一份盘点表。Z 对 HTTP 请求体使用 Zstd，W 尝试协商 WS Deflate。压缩后的实际字节见各轮详情。",
  17:"只使用合成色块图。各组使用相同的图文输入，逐轮记录包含颜色核对结果。",
  18:"N 直接请求生成，P 先提交 generate=false 再带上一条响应 ID 请求生成。整轮计入预热本身的时长和用量。"
};
const specials = {
  all:["主对照总览","A–G 组覆盖相同的主场景。默认使用 HTTP/1.1 SSE。配对分析单独比较首个有效输出与连接复用的收益。"],
  paired:["配对分析","只比较同批次、同题、相同模型和推理等级的匹配请求。数值为右侧组减左侧组，负数表示右侧更快。"],
  validation:["快速解码复测","H 使用 SDK 的 SSE 解码器直接交付 JSON 事件。总览只比较同批同题的 B 和 H。选择具体场景可查看同批其他组，部分对照也出现在主样本中。"],
  supplement:["未成组记录","因批次请求上限或缺少完整分组而留存的观测。它们不进入主对照和配对结论。"],
  replay:["本地事件回放","模拟服务器一次发出 512 个增量，或分四批发出 64 个增量。它只测本地处理路径。"],
  timeouts:["长静默与工具超时","本地 HTTP 和 WebSocket 服务器与 AstrBot 工具执行器分别测试。连接协议、应用层空闲上限和工具期限各自生效。"]
};
const mobile = matchMedia("(max-width:860px)");
const number = (v,d=0) => Number.isFinite(v) ? v.toLocaleString("zh-CN",{minimumFractionDigits:d,maximumFractionDigits:d}) : "—";
const seconds = (ms,d=2) => Number.isFinite(ms) ? number(ms/1000,d)+" s":"—";
const fine = ms => Number.isFinite(ms) ? (ms>=1000 ? seconds(ms,3) : number(ms,3)+" ms"):"—";
const sign = ms => Number.isFinite(ms) ? (ms>0?"+":ms<0?"−":"")+fine(Math.abs(ms)):"—";
const human = value => value === true ? "是" : value === false ? "否" : value ?? "—";
const modelName = m => m.endsWith("astra") ? "Astra":"Sol";
const code = n => String(n).padStart(2,"0");
const q = (vals,p=.5) => {
  const a=vals.filter(Number.isFinite).sort((x,y)=>x-y);
  if(!a.length)return null;
  const i=(a.length-1)*p, left=Math.floor(i);
  return a[left]+(a[Math.ceil(i)]-a[left])*(i-left);
};
function sum(rows,k) {
  return rows.length&&rows.every(r=>Number.isFinite(r[k])) ? rows.reduce((s,r)=>s+r[k],0):null;
}
function turn(t) {
  const rr=t.requests.map(raw=>{
    const r={...raw,request_useful_ms:raw.useful_ms,request_elapsed_ms:raw.elapsed_ms,
      request_first_text_ms:raw.first_text_ms,request_first_args_ms:raw.first_args_ms,
      encoded_bytes:raw.payload_bytes??raw.frame_bytes,tls_duration_ms:raw.tls_handshake_ms??raw.tls_ms};
    if(r.shared_reads)for(const key of Object.keys(r))if(key.includes("network")&&key!=="network_reads")delete r[key];
    if(!r.shared_reads&&Number.isFinite(r.sent_ms)){
      let previous=r.sent_ms;
      for(const [at] of r.network_reads||[]){
        if(at<r.sent_ms)continue;
        r.max_read_gap_ms=Math.max(r.max_read_gap_ms||0,at-previous);
        previous=at;
      }
    }
    for(const [key,end,start] of [
      ["ui_queue_ms","parser_feed_ms","text_ingest_ms"],
      ["text_network_span_ms","last_text_network_ms","first_text_network_ms"],["args_network_span_ms","args_done_network_ms","first_args_network_ms"]]){
      if(Number.isFinite(r[end])&&Number.isFinite(r[start]))r[key]=r[end]-r[start];
    }
    return r;
  });
  const ui=t.ui, v=t.render;
  const shown = v && v.hidden===false && !v.render_error;
  const good = ui && ui.status==="complete"&&!ui.compiler_error;
  const r={...t,requests:rr,ui_complete:good,utc:rr[0].utc,warmup_ms:t.warmup?.elapsed_ms};
  for(const key of ["useful_ms","first_text_ms","first_args_ms","args_done_ms","provider_ms"]){
    const xs=rr.filter(x=>Number.isFinite(x[key])).map(x=>x[key]+x.offset_ms);
    if(xs.length)r[key]=key==="args_done_ms"? Math.max(...xs):Math.min(...xs);
  }
  for(const k of ["body_bytes","input_tokens","cached_tokens","output_tokens","reasoning_tokens","total_tokens"])r[k]=sum(rr,k);
  if(shown){
    Object.assign(r,v);
    if(good)r.card_complete_ms=v.settled_ms;
  }
  for(const k of ["useful_ms","elapsed_ms","sentence_visible_ms","card_visible_ms"])if(Number.isFinite(r[k]))r["paid_"+k]=r[k]+(r.warmup_ms||0);
  return r;
}
const turns=db.turns.map(turn);
const primary=turns.filter(t=>t.sample==="main");
const batch=t=>[t.study,t.model,t.case,t.rep].join("/");
const matchedH=new Set(turns.filter(t=>t.arm==="H"&&t.sample==="validation").map(batch));
const matchedB=new Set(turns.filter(t=>t.arm==="B").map(batch));
const state={key:"all",page:0,selected:[],displayed:[],focus:null,scrollY:0};
const size=12;
const options=(entries)=>entries.map(([k,s])=>`<option value="${k}">${s}</option>`).join("");
function rowsFor(key) {
  if(key==="all")return primary;
  if(key==="validation")return turns.filter(t=>matchedH.has(batch(t)));
  if(key==="supplement")return turns.filter(t=>t.sample==="supplement"&&t.case<=12);
  return (Number(key)>12 ? turns:primary).filter(t=>t.case===Number(key));
}
const labels = key => specials[key]?.[0]||db.cases[key];
function nav() {
  function button(k) {
    const key=String(k);
    if(!(key==="paired"&&db.effects.length)&&!db.local[key]?.length&&!rowsFor(key).length)return "";
    const n=Number(key);
    const tag=Number.isFinite(n)?code(n):({all:"∑",paired:"Δ",validation:"H",supplement:"＋",replay:"R",timeouts:"T"})[key];
    return `<button type="button" data-key="${key}" class="${key==="all"?"overview":""}"><span>${tag}</span>${labels(key)}</button>`;
  }
  $("directory").innerHTML=button("all")+button("paired")+"<h2>主场景</h2>"+Array.from({length:12},(_,i)=>button(i+1)).join("")+
    "<h2>补充实验</h2>"+["validation",13,14,15,16,17,18,"supplement"].map(button).join("")+
    "<h2>本地对照</h2>"+["replay","timeouts"].map(button).join("");
  $("metadata").innerHTML=`原版 ${db.baseline.slice(0,7)}<br>测量起点 ${turns.length?turns[0].utc.slice(0,10):"—"} UTC<br>${number(turns.length)} 轮，共 ${number(turns.flatMap(t=>t.requests).length)} 次请求`;
  for(const button of $("directory").querySelectorAll("button")){
    button.onclick=()=>choose(button.dataset.key,true);
  }
}
function toggleNav(open) {
  $("rail").classList.toggle("open",open);
  $("menu").setAttribute("aria-expanded",String(open));
  $("menu").setAttribute("aria-label",open?"返回当前结果":"打开场景目录");
  if(open){
    state.scrollY=window.scrollY;
    const current=$("directory").querySelector("[aria-current]");
    current?.focus({preventScroll:true});
    current?.scrollIntoView({block:"center"});
  }else{
    window.scrollTo(0,state.scrollY);
    $("menu").focus({preventScroll:true});
  }
}
function choose(key,focus) {
  if(mobile.matches&&$("rail").classList.contains("open"))toggleNav(false);
  state.key=String(key);
  const local=db.local[key],rows=rowsFor(state.key);
  for(const b of $("directory").querySelectorAll("button")){
    if(b.dataset.key===state.key)b.setAttribute("aria-current","page");else b.removeAttribute("aria-current");
  }
  $("heading").textContent=labels(state.key);
  $("context").textContent=specials[key]?.[1]||intros[key];
  $("subcase-control").hidden=key!=="validation";
  $("subcase").innerHTML=options([["","B 与 H 配对"],...[...new Set(rows.map(t=>t.case))].sort((a,b)=>a-b).map(c=>[c,code(c)+" "+db.cases[c]])]);
  $("condition").value="";
  const n=Number(key);
  const group=local?"本地对照":n>12||["validation","supplement"].includes(key)?"补充实验":n?"主场景 "+code(n):"真实上游";
  $("eyebrow").innerHTML=`<span>${group}</span>`+(local?`<span>${local.length} 次测量</span>`:
    `<span>${number(rows.length)} 轮</span><span>${number(rows.flatMap(t=>t.requests).length)} 次请求</span>`);
  $("interactive").hidden=!!local||key==="paired";
  $("local").hidden=!$("interactive").hidden;
  if(key==="paired"){
    $("eyebrow").innerHTML="<span>真实上游</span><span>同题差值</span><span>按场景与模型分组</span>";
    renderPairs();
  }else if(local)renderLocal(local,key);
  else{
    $("arm").value="";
    const parts=[...new Set(rows.flatMap(t=>t.requests.map(r=>r.part)))];
    $("segment").innerHTML=options([["","全部请求"],...parts.map(k=>[k,kind[k]||k])]);
    const available=Object.entries(axes).filter(([k,v])=>rows.some(t=>v[2]==="request"?
      t.requests.some(r=>Number.isFinite(r[k])):Number.isFinite(t[k])));
    $("measure").innerHTML=options(available.map(([k,v])=>[k,v[0]]));
    $("measure").value=({5:"first_args_ms",7:"card_visible_ms",8:"card_visible_ms",9:"ink_ms",10:"sentence_visible_ms",
      11:"ink_ms",12:"elapsed_ms",15:"sent_ms",16:"encoded_bytes",17:"encoded_bytes",18:"elapsed_ms",validation:"network_to_decode_ms"})[key]||"useful_ms";
    if(!$("measure").value)$("measure").selectedIndex=0;
    $("status").value="";
    $("iteration").value="all";
    if(!rows.some(t=>t.model===$("model").value))$("model").value="";
    draw();
  }
  if(focus) {
    window.scrollTo(0,0);
    $("heading").focus({preventScroll:true});
  }
}
function values(t) {
  const field=$("measure").value;
  if(axes[field][2]==="request"){
    return t.requests.filter(r=>r.success&&includeRequest(r)).map(r=>r[field]).filter(Number.isFinite);
  }
  return t.ok&&Number.isFinite(t[field])?[t[field]]:[];
}
function includeRequest(r){
  const condition=$("condition").value, part=$("segment").value;
  return (!part||part===r.part)&&(!condition||({
    new:r.reused===false,reuse:r.reused===true,cached:r.cached_tokens>0,zero:r.cached_tokens===0,inc:r.incremental
  })[condition]);
}
function draw() {
  const key=state.key,metric=$("measure").value,axis=axes[metric];
  const m=$("model").value,it=$("iteration").value;
  const perRequest=axis[2]==="request";
  $("condition-control").hidden=!perRequest;
  if(!perRequest)$("condition").value="";
  $("segment-control").hidden=!perRequest||$("segment").options.length<3;
  if($("segment-control").hidden)$("segment").value="";
  const sub=$("subcase").value;
  const rows=rowsFor(key).filter(t=>{
    if(key==="validation"&&!(sub?t.case===Number(sub):("BH".includes(t.arm)&&matchedB.has(batch(t)))))return false;
    return (!m||t.model===m)&&(it==="all"||(it==="first"?t.rep===t.block:t.rep!==t.block))&&
      (!perRequest||t.requests.some(includeRequest));
  });
  $("eyebrow").children[1].textContent=number(rows.length)+" 轮";
  $("eyebrow").children[2].textContent=number(rows.flatMap(t=>t.requests.filter(includeRequest)).length)+" 次请求";
  const arms=[...new Set(rows.map(t=>t.arm))].sort();
  const selectedArm=$("arm").value;
  $("arm").innerHTML=options([["","所有实验组"],...arms.map(k=>[k,k+" · "+db.arms[k]])]);
  if(arms.includes(selectedArm))$("arm").value=selectedArm;
  state.selected=rows;
  const groups=arms.map(arm=>{
    const samples=rows.filter(t=>t.arm===arm).flatMap(values);
    return {arm,p:q(samples),tail:q(samples,.9),n:samples.length};
  });
  const observed=Math.max(0,...groups.map(g=>g.tail||0));
  const quantity=axis[3]||axis[2],bytes=quantity==="bytes";
  const unit=["token","次"].includes(quantity)?quantity:bytes?observed>1024?"KiB":"B":observed<900?"ms":"s";
  const divisor=unit==="s"?1000:unit==="KiB"?1024:1;
  const digits=["token","次","B"].includes(unit)?1:unit==="ms"&&observed<5?3:2;
  const fmt=v=>Number.isFinite(v)?number(v/divisor,digits):"—";
  const top=observed||1;
  const power=10**Math.floor(Math.log10(top/4/divisor));
  const limit=Math.ceil(top/4/divisor/power)*4*power*divisor;
  const ticks=Array.from({length:5},(_,i)=>number(i*limit/4/divisor,Math.max(0,-Math.round(Math.log10(power))))).map(x=>`<i>${x}</i>`).join("");
  $("chart-name").textContent=axis[0]+" · "+unit;
  let html=`<div class="scale" aria-hidden="true"><span>传输组</span><span>${ticks}</span><span>中位数</span><span>P90</span><span>样本</span></div>`;
  for(const {arm,p,tail,n} of groups){
    const ws="DEFGWNP".includes(arm);
    html+=`<button type="button" class="bar-row ${ws?"ws":""}" data-arm="${arm}" aria-pressed="${$("arm").value===arm}" title="筛选 ${arm} 组逐轮记录" aria-label="${arm} ${db.arms[arm]}，中位数 ${fmt(p)}，P90 ${fmt(tail)}，${n} 个样本。筛选逐轮记录">
      <span class="arm-name"><b>${arm}</b>${db.arms[arm]}</span>
      <span class="bars" style="--p:${100*p/limit}%;--q:${100*tail/limit}%">${n?'<em></em><i></i>':""}</span>
      <strong>${fmt(p)}</strong><span class="p90">${fmt(tail)}</span><small>${n}</small></button>`;
  }
  if(!groups.some(g=>g.n))html='<div class="empty">此条件下没有可用观测。调整模型、轮次或指标可查看其他样本。</div>';
  $("chart").innerHTML=html;
  for(const b of $("chart").querySelectorAll("button")){
    b.onclick=()=>{
      $("arm").value=$("arm").value===b.dataset.arm?"":b.dataset.arm;
      table(0);
      $("samples").scrollIntoView({block:"start"});
      $("arm").focus({preventScroll:true});
    };
  }
  $("caption").textContent=axis[1]+(perRequest?" 按成功请求统计。":" 按上游成功轮次统计。")+
    (groups.some(g=>g.n&&g.n<10)?" 单组不足 10 个样本，P90 仅作描述。":"")+
    " 选择分组可定位逐轮记录。";
  findings(rows);
  table(0);
}
function findings(rows) {
  const panels=[];
  const add=(title,value,note)=>panels.push(`<article><h3>${title}</h3><b>${value}</b><p>${note}</p></article>`);
  const req=rows.flatMap(t=>t.requests.filter(includeRequest));
  if(state.key==="all"||state.key==="validation"){
    const fast=state.key==="validation";
    const paired=[];
    const lookup=new Map();
    for(const t of rows){
      if(!t.ok)continue;
      const key=[t.study,t.case,t.model,t.rep].join("/");
      const group=lookup.get(key)||{};
      group[t.arm]=t;
      lookup.set(key,group);
    }
    const restrict=$("segment").value||$("condition").value;
    for(const group of lookup.values()){
      const a=group.B,b=fast?group.H:group.E;
      if(!a||!b)continue;
      if(restrict){
        for(const request of a.requests.filter(includeRequest)){
          const other=b.requests.find(r=>includeRequest(r)&&r.part===request.part&&r.request_hash===request.request_hash);
          if(other&&request.request_hash&&Number.isFinite(request.useful_ms)&&Number.isFinite(other.useful_ms))paired.push(other.useful_ms-request.useful_ms);
        }
        continue;
      }
      const id=t=>{
        const initial=t.requests.filter(r=>!["detail","followup","leg2","leg3","prepare"].includes(r.part));
        return JSON.stringify((initial.length?initial:t.requests).map(r=>[r.part,r.request_hash]));
      };
      if(id(a)===id(b)&&Number.isFinite(a.useful_ms)&&Number.isFinite(b.useful_ms))paired.push(b.useful_ms-a.useful_ms);
    }
    if(paired.length)add(fast?"首次输出差值 · H 减 B":"首次输出差值 · E 减 B",sign(q(paired)),
      `按${restrict?"筛选后的同题请求":"同题轮次"}配对后取中位数。${paired.length} 对中，${fast?"H":"E"} 有 ${paired.filter(n=>n<0).length} 对更快。`);
    const arm=fast?"H":"B";
    const r=rows.filter(t=>t.arm===arm).flatMap(t=>t.requests.filter(includeRequest)).filter(r=>r.success&&r.reused!==undefined);
    if(r.length)add(`${arm} 组 · 实际复用连接`,`${r.filter(s=>s.reused).length} / ${r.length}`,
      `按筛选后的成功请求统计。${fast?"H 组和 B 组使用相同的连接池。":"原版 A 组实际复用了 "+rows.filter(t=>t.arm==="A").flatMap(t=>t.requests.filter(includeRequest)).filter(r=>r.success&&r.reused).length+" 次。"}`);
  }else if(rows.some(t=>t.ui)){
    const cards=rows.filter(t=>t.ui);
    add("完整卡片通过校验",`${cards.filter(t=>t.ui_complete).length} / ${cards.length}`,`浏览器观测到 ${cards.filter(t=>Number.isFinite(t.card_visible_ms)).length} 张首卡。首卡可见后仍可能遇到编译错误。`);
    const drawing=req.filter(r=>r.part==="drawing"||r.part==="card_tool"||r.part==="detail").filter(r=>Number.isFinite(r.burst_ms));
    if(drawing.length)add("绘图或参数输出跨度",fine(q(drawing.map(r=>r.burst_ms))),`${drawing.length} 次绘图或卡片工具请求中，${drawing.filter(r=>r.burst_ms<1000).length} 次在首个有效增量后 1 秒内收到最后一个有效增量。`);
  }else if(req.length){
    add("请求成功",`${req.filter(r=>r.success).length} / ${req.length}`,`${sum(req,"retries")} 次重试，${sum(req,"fallbacks")} 次回退。`);
    const savings=[];
    for(const t of rows.filter(t=>t.arm==="F")){
      const ref=primary.find(z=>z.arm==="E"&&batch(z)===batch(t));
      for(const r of t.requests.filter(includeRequest)){
        const full=ref?.requests.find(v=>v.part===r.part&&v.request_hash===r.request_hash);
        if(r.incremental&&r.success&&full?.success)savings.push(full.body_bytes-r.body_bytes);
      }
    }
    if(savings.length)add("增量上传减少",number(savings.reduce((a,b)=>a+b,0))+" B",`共 ${savings.length} 次。按 E 和 F 组实际发送的同题 WS 负载计算。`);
    else add("复用已有连接",`${req.filter(r=>r.reused).length} / ${req.length}`,`含预连接。${req.filter(r=>r.cached_tokens>0).length} 次请求报告缓存 token 大于零。`);
  }
  $("findings").innerHTML=panels.join("");
}
function result(t) {
  if(!t.ok)return "上游失败";
  if(t.ui)return t.ui_complete?"整卡完成":t.ui.compiler_error?"编译失败":"卡片未完成";
  return "已完成";
}
function table(page) {
  const arm=$("arm").value,status=$("status").value,sort=$("sort").value;
  for(const b of $("chart").querySelectorAll("[data-arm]"))b.setAttribute("aria-pressed",String(b.dataset.arm===arm));
  const check=t=>["complete","incomplete","upstream"].includes(status)?
    ({complete:t.ui_complete,incomplete:t.ui&&!t.ui_complete,upstream:!t.ok})[status]:
    t.requests.some(exportRequest);
  let r=state.selected.filter(t=>(!arm||t.arm===arm)&&(!status||check(t)));
  if(sort!=="time"){
    const field=({fast:"useful_ms",slow:"useful_ms",end:"elapsed_ms",tokens:"total_tokens"})[sort];
    r=r.sort((a,b)=>!Number.isFinite(a[field])?1:!Number.isFinite(b[field])?-1:(a[field]-b[field])*(sort==="fast"?1:-1));
  }
  state.displayed=r;
  state.page=page;
  const entries=r.slice(page*size,page*size+size);
  $("number").textContent=r.length+" 轮";
  $("csv").disabled=!r.length;
  $("csv").textContent=axes[$("measure").value][2]==="request"?"导出所选请求 CSV ↓":"导出所选轮次 CSV ↓";
  $("lines").innerHTML=entries.map((t,i)=>`<tr data-i="${i}">
    <td>${code(t.case)} ${db.cases[t.case]}<small>第 ${t.rep+1} 轮</small></td>
    <td>${t.arm}</td><td>${modelName(t.model)}</td>
    <td>${seconds(t.useful_ms)}</td><td>${seconds(t.elapsed_ms)}</td>
    <td>${number(t.total_tokens)}</td>
    <td class="${t.ok&&(!t.ui||t.ui_complete)?"ok":"bad"}">${result(t)}</td>
    <td><button type="button" aria-label="查看 ${t.id} 详情">详情 ↗</button></td>
  </tr>`).join("")||'<tr><td colspan="8" class="empty">没有符合这些条件的记录。清除筛选可以查看全部轮次。</td></tr>';
  for(const row of $("lines").querySelectorAll("[data-i]")){
    row.onclick=()=>details(entries[Number(row.dataset.i)],row.querySelector("button"));
  }
  $("pages").innerHTML=r.length>size?`<button class="plain" id="previous" type="button" ${page===0?"disabled":""}>上一页</button>
    <span>${page+1} / ${Math.ceil(r.length/size)}</span>
    <button class="plain" id="next" type="button" ${(page+1)*size>=r.length?"disabled":""}>下一页</button>`:"";
  for(const [key,add] of [["previous",-1],["next",1]]){
    if($(key))$(key).onclick=()=>{
      table(state.page+add);
      $("samples").scrollIntoView({block:"start"});
      ($(key).disabled?$("arm"):$(key)).focus({preventScroll:true});
    };
  }
}
function download(data,name,type) {
  const url=URL.createObjectURL(new Blob([data],{type}));
  const a=document.createElement("a");
  a.download=name;
  a.href=url;
  a.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
}
function exportRequest(r){
  const matches={reuse:r.reused===true,new:r.reused===false,cached:r.cached_tokens>0,zero:r.cached_tokens===0,inc:r.incremental};
  return includeRequest(r)&&matches[$("status").value]!==false;
}
function downloadCSV(){
  const request=axes[$("measure").value][2]==="request";
  const ids=["id","sample","study","case","model","arm","rep","utc"];
  const cols=request?[...ids,"part","protocol","offset_ms","success","reused","incremental","request_hash",
    ...Object.keys(axes).filter(k=>axes[k][2]==="request"),"body_bytes","input_tokens","cached_tokens","output_tokens","reasoning_tokens","total_tokens"]:
    [...ids,"ok","ui_complete","warmup_ms",...Object.keys(axes).filter(k=>axes[k][2]!=="request"),"requests_count","reused_count","incremental_count"];
  const rows=request?state.displayed.flatMap(t=>t.requests.filter(exportRequest).map(r=>({...t,...r}))):
    state.displayed.map(t=>({...t,requests_count:t.requests.length,reused_count:t.requests.filter(r=>r.reused).length,
      incremental_count:t.requests.filter(r=>r.incremental).length}));
  const values=rows.map(t=>cols.map(k=>typeof t[k]==="number"?Math.round(t[k]*1000)/1000:t[k]??"").join(","));
  download("\ufeff"+[cols.join(","),...values].join("\r\n"),"transport-"+state.key+(request?"-requests":"")+".csv","text/csv;charset=utf-8");
}
function modal(title,html,source) {
  state.focus=source||document.activeElement;
  $("sheet-title").textContent=title;
  $("detail").innerHTML=html;
  $("sheet").showModal();
  $("sheet").scrollTop=0;
  $("close").focus({preventScroll:true});
}
const metrics=entries=>`<dl class="metrics">${entries.map(([k,v])=>`<div><dt>${k}</dt><dd>${v}</dd></div>`).join("")}</dl>`;
function timeline(entries){
  const points=entries.filter(([,ms])=>Number.isFinite(ms)).sort((a,b)=>a[1]-b[1]);
  const max=Math.max(1,...points.map(x=>x[1]));
  return `<div class="timeline">${points.map(([k,ms,h])=>`<div>${k}</div><i class="${h?"key":""}" style="--pos:${ms/max*100}%"></i><span>${fine(ms)}</span>`).join("")}</div>`;
}
function density(samples,total,reads) {
  const bins=Array(150).fill(0);
  for(const [time,n] of samples)bins[Math.max(0,Math.min(149,Math.floor(time/total*150)))]+=reads?n:1;
  const max=Math.max(1,...bins);
  const title=reads?"解密读取字节":"正文与参数事件数";
  return `<svg role="img" aria-label="${title}" class="density ${reads?"reads":"deltas"}" viewBox="0 0 600 70" preserveAspectRatio="none">
    ${bins.map((n,i)=>{const h=n?Math.max(1,n/max*65):0;return `<rect x="${4*i}" y="${70-h}" width="3.4" height="${h}" fill="currentColor"><title>${fine(i*total/150)} · ${number(n)}</title></rect>`;}).join("")}
    </svg><div><span>0 s</span><span>${title} · 峰值 ${number(max)} / ${fine(total/150)}</span><span>${seconds(total)}</span></div>`;
}
function details(t,source) {
  const raw=db.turns.find(x=>x.id===t.id);
  let html=`<div class="row-title"><code>${t.id}</code><button type="button" class="plain" id="one">导出此轮 JSON ↓</button></div>
    <p class="note">${t.model} · High · ${t.arm} ${db.arms[t.arm]} · ${result(t)}<br>${t.utc.slice(0,23).replace("T"," ")} UTC</p>`;
  html+=metrics([["首个有效输出",fine(t.useful_ms)],["整轮完成",fine(t.elapsed_ms)],["含握手预热",fine(t.paid_elapsed_ms)],
    ["总 token",number(t.total_tokens)],["输入 / 缓存",`${number(t.input_tokens)} / ${number(t.cached_tokens)}`],
    ["输出 / 推理",`${number(t.output_tokens)} / ${number(t.reasoning_tokens)}`],["进程 CPU",fine(t.cpu_ms)],
    ["结束内存",t.rss_end?number(t.rss_end/1048576,1)+" MiB":"—"],["文件描述符",`${human(t.fds_start)} → ${human(t.fds_end)}`]]);
  if(t.warmup)html+=`<p class="note">提前建立 ${t.warmup.sockets.length} 条连接，共用 ${fine(t.warmup.elapsed_ms)}。本轮起点在预连接之后。</p>`;
  if(t.requests.length>1)html+="<h3>整轮内的请求起止</h3>"+timeline(t.requests.flatMap(r=>[
    [kind[r.part]+"开始",r.offset_ms],[kind[r.part]+"结束",r.offset_ms+r.elapsed_ms,true]
  ]));
  if(t.ui){
    html+="<h3>Intelligent UI</h3>";
    html+=`<p class="note">${t.ui.publications} 次发布。${t.ui_complete?"完整卡片通过校验。":`整卡未通过校验。${t.ui.compiler_error||""}`}
      ${!t.render?"未连接渲染器。":t.render.hidden||t.render.render_error?"页面隐藏或渲染异常，未计入浏览器时刻。":"浏览器从收到本地开始信号计时，独立于 Provider 时钟。"}</p>`;
    html+=timeline([["正文出现",t.text_visible_ms],["首句可见",t.sentence_visible_ms],["首卡可见",t.card_visible_ms,true],
      ["主图首笔",t.ink_ms,true],["首组图元",t.ink_group_ms],["主图最后更新",t.last_mark_ms],
      [t.ui_complete?"整卡完成":"中断态出现",t.settled_ms],["浏览器采样结束",t.end_ms]]);
    html+=metrics([["首次发布",fine(t.ui.card_ready_ms)],["编译结束",fine(t.ui.compiler_end_ms)],["浏览器往返",fine(t.bridge_rtt_ms)]]);
  }
  for(const r of t.requests){
    html+=`<div class="segment-heading"><h3>${kind[r.part]||r.part} · ${r.protocol||"—"}</h3>
      <small>${r.reused?"复用连接":r.reused===false?"新建连接":"连接状态未知"} · ${r.incremental?"增量输入":"完整输入"} · ${r.success?"完成":"失败"}</small></div>`;
    html+=`<p class="note">相对本请求起点。整轮内偏移 ${fine(r.offset_ms)}。${r.error?"错误类别 "+r.error:""}</p>`;
    if(r.http_attempts?.length){
      const phaseNames={connect:"TCP 连接",proxy_tls:"代理 TLS",proxy_connect:"代理 CONNECT",tls:"目标 TLS",send_headers:"POST 请求头写入",send_body:"POST 请求体写入",headers:"POST 响应头读取"};
      const attempts=r.http_attempts.map((a,i)=>{
        const outcome=a.failed_phase?(phaseNames[a.failed_phase]||"未知阶段")+"失败":a.sent_ms!=null?"写入完成":"未观测到写入完成";
        const code=a.proxy_status==null?"":"，代理状态码 "+number(a.proxy_status);
        return "第 "+(i+1)+" 次尝试，"+outcome+code;
      });
      html+="<p class=\"note\">"+attempts.join("。")+"。下方连接和写入时间取最后一次 HTTP 尝试。</p>";
    }
    html+=timeline([["HTTPX 调用",r.http_dispatch_ms],["代理 TLS 完成",r.proxy_tls_end_ms],["代理 CONNECT 开始",r.proxy_connect_start_ms],["目标 TLS 开始",r.tls_start_ms],["目标 TLS 完成",r.tls_end_ms],["WS 握手完成",r.ws_ready_ms],["请求体写完",r.sent_ms],
      ["HTTP 响应头",r.headers_ms],["WS 首帧",r.first_frame_ms],["首个事件",r.first_event_ms],["响应创建",r.created_ms],
      ["首个输出项",r.first_item_ms],["首个推理项",r.first_reasoning_item_ms],["首个推理增量",r.first_reasoning_ms],
      ["首次工具声明",r.first_tool_ms],["首个内容信号",r.first_content_ms],["有效数据到达",r.useful_network_ms,true],
      ["正文解码",r.first_text_ms],["参数解码",r.first_args_ms],["正文首次回调",r.provider_text_ms,true],
      ["参数首次回调",r.provider_args_ms,true],["参数收齐",r.args_done_ms],
      ["最后有效输出",r.last_useful_ms],["终态数据读取",r.terminal_network_ms],["上游终态",r.terminal_ms],
      ["开始读尾",r.drain_start_ms],["HTTP 正常读完",r.http_eof_ms],["读尾结束",r.drain_end_ms],["请求结束",r.elapsed_ms]]);
    html+=metrics([["TCP 连接",fine(r.tcp_ms)],["代理 TLS",fine(r.proxy_tls_ms)],["代理 CONNECT",fine(r.proxy_connect_ms)],["目标 TLS",fine(r.tls_duration_ms)],["WS 升级",fine(r.ws_upgrade_ms)],
      ["HTTP 等待 / WS 查找",fine(r.pool_wait_ms??r.pool_lookup_ms)],["请求体大小",number(r.body_bytes)+" B"],["写入时间",fine(r.send_ms)],
      ["读取到解码",fine(r.network_to_decode_ms)],["解码到回调",fine(r.decode_to_provider_ms)],["回调到 UI",fine(r.provider_to_ui_ms)],
      ["HTTP 调用到写完",fine(r.dispatch_to_sent_ms)],["写完到响应头",fine(r.sent_to_headers_ms)],
      ["响应头到正文",fine(r.headers_to_text_ms)],["正文到回调",fine(r.text_to_provider_ms)],
      ["写完到响应创建",fine(r.sent_to_created_ms)],["创建到首项",fine(r.created_to_item_ms)],["首项到首次回调",fine(r.item_to_provider_ms)],
      ["回调到终态",fine(r.provider_to_terminal_ms)],["终态到结束",fine(r.terminal_tail_ms)],["其中 HTTP 读尾",fine(r.drain_ms)],
      ["事件数",number(r.event_count)],["事件间隔 P50",fine(r.event_gap_p50_ms)],["事件间隔 P90",fine(r.event_gap_p90_ms)],
      ["输出跨度",fine(r.burst_ms)],["最长输出间隔",fine(r.effective_silence_ms)],["上游终态",human(r.terminal)],
      ["输入 / 缓存",number(r.input_tokens)+" / "+number(r.cached_tokens)],["输出 / 推理",number(r.output_tokens)+" / "+number(r.reasoning_tokens)],
      ["重试 / 回退",r.retries+" / "+r.fallbacks]]);
    if(r.payload_bytes||r.frame_bytes)html+=metrics([[r.frame_bytes?"WS 帧含掩码":"HTTP 编码后",number(r.payload_bytes||r.frame_bytes)+" B"],
      ["WS 压缩协商",human(r.ws_deflate)],["压缩含进程启动",fine(r.compress_cli_ms)]]);
    if(r.image_correct!==undefined)html+=`<p class="note">图像顶部颜色判定正确 · ${human(r.image_correct)}</p>`;
    if(r.text_matches_final!==undefined||r.args_match_final!==undefined)
      html+=`<p class="note">增量与最终结果一致　正文 ${human(r.text_matches_final)}　工具参数 ${human(r.args_match_final)}</p>`;
    if(r.shared_reads)html+='<p class="note">HTTP/2 多路复用可能由另一协程读取字节。此处不把解密读取时间归给单条请求。</p>';
    else html+=density(r.network_reads.filter(([ms])=>!Number.isFinite(r.sent_ms)||ms>=r.sent_ms),r.elapsed_ms,true);
    html+=density(r.events.filter(x=>x[1]==="text"||x[1]==="args"),r.elapsed_ms,false);
  }
  html+='<details><summary>逐事件原始 JSON</summary><pre id="raw"></pre></details>';
  modal(code(t.case)+" "+db.cases[t.case]+" · 第 "+(t.rep+1)+" 轮",html,source);
  $("raw").textContent=JSON.stringify(raw,null,2);
  $("one").onclick=()=>download(JSON.stringify(raw,null,2),t.id+".json","application/json");
}
function grid(headers,values){
  return '<div class="scroll-table"><table><thead><tr>'+headers.map(v=>`<th>${v}</th>`).join("")+"</tr></thead><tbody>"+
    values.map(v=>"<tr>"+v.map(x=>`<td>${x}</td>`).join("")+"</tr>").join("")+"</tbody></table></div>";
}
function renderPairs(){
  let html="";
  const ms=x=>Number.isFinite(x)?(x>0?"+":"")+number(x,1):"—";
  const p=x=>Number.isFinite(x)?x<.001?"&lt;0.001":number(x,3):"—";
  function show(title,note,metric,stratum="all",sample="main"){
    const items=db.effects.filter(e=>e.metric===metric&&e.stratum===stratum&&e.sample===sample&&
      (sample!=="validation"||e.comparison.endsWith("H"))).sort((a,b)=>a.comparison.localeCompare(b.comparison));
    if(!items.length)return;
    html+="<h2>"+title+"</h2><p class='note'>"+note+"</p>";
    html+=grid(["配对","右侧更快","差值 P50","差值 P90","分组数","组中位差","组中位数 95% 区间","双侧 p"],items.map(e=>[
      "<strong>"+e.comparison.split("").join(" → ")+"</strong>",e.negative+" / "+e.n,ms(e.p50),ms(e.p90),e.blocks,ms(e.block_median),
      Number.isFinite(e.block_low_95)?ms(e.block_low_95)+" 到 "+ms(e.block_high_95):"—",p(e.block_sign_p)
    ]));
  }
  html+='<p class="note">单位为毫秒。先对每对观测相减，再取中位数和 P90。时延差距大时，可结合逐轮的连接、缓存和输出长度判断。</p>';
  show("首个有效输出","以整轮为单位。分阶段请求只需要初始逻辑输入相同，G 的握手在计时前完成。","useful_ms");
  show("首个有效输出，计入预热","将提前握手的墙钟时间加回实际等待，其他组保持原值。","paid_useful_ms");
  show("整轮完成","只保留所有子请求逻辑输入都匹配的轮次。生成内容长度可能不同。","elapsed_ms");
  show("新建与复用连接的发送完成差值","按单次请求配对，左侧实际新建、右侧实际复用。包括建立连接和提交请求。","sent_ms","new_vs_reused");
  show("双方均复用连接时的首次输出","按单次请求配对。包含连续工具和长上下文的追问。","useful_ms","both_reused");
  show("首卡可见","只比较全序列匹配的轮次，容器可见后仍可能出现编译错误。","card_visible_ms");
  show("计入预热的首卡可见","G 组加回首轮提前握手的实际耗时。","paid_card_visible_ms");
  show("快速解码复测","H 只与同批、同模型、同题的其他组对照。不同配对覆盖的场景可能不同。","useful_ms","all","validation");
  show("快速解码复测的进程 CPU 时间","只比较全序列匹配的轮次。包括测量和编译开销，未固定输出长度。","cpu_ms","all","validation");
  html+='<h2>怎样读分组结果</h2><p>同一批次、场景、模型内的相邻轮次和多步调用先合成一个组中位差。对各组中位差再取中位数，双侧符号检验忽略零差。95% 区间用顺序统计量计算，组数不足 6 时留空。</p><p>区间和检验假设各组独立。共用账号、相邻时段和缓存可能引入相关性。多重对照未经校正，仅供探索。完整分层与每个差值见 contrasts.csv 和 pairs.csv。</p>';
  $("local").innerHTML=html;
}
function renderLocal(rows,key){
  let html="";
  if(key==="replay"){
    const paced=rows.filter(r=>r.paced);
    html+=`<p class="note">分批发送时，有 <strong>${paced.filter(r=>r.before_terminal).length} / ${paced.length}</strong> 次首次回调早于服务器发出终态。</p>`;
    const names={http_sse:"B · SDK 类型化",json_sse:"H · JSON 事件",websocket:"E · WebSocket"};
    for(const traced of [false,true]){
      html+=`<h2>512 个增量 · ${traced?"开启插桩":"关闭插桩"}</h2>`;
      const values=[];
      for(const type of ["text","args"]){
        for(const [mode,label] of Object.entries(names)){
          const a=rows.filter(r=>!r.paced&&r.kind===type&&r.traced===traced&&r.transport===mode);
          if(!a.length)continue;
          const ms=(k,quant=.5)=>number(q(a.map(r=>r[k]),quant),2);
          values.push([label,type==="text"?"正文":"参数",a.length,ms("read_to_callback_ms"),
            ms("callback_span_ms"),ms("callback_span_ms",.9),ms("cpu_ms")]);
        }
      }
      html+=grid(["传输路径","内容","样本","读取到回调","跨度 P50","跨度 P90","CPU P50"],values);
    }
    html+='<p class="note">单位为毫秒。跨度取首次到末次 Provider 回调，包含解析、转发与调度开销。分批实验每批间隔约 100 毫秒。详细数值在原始 JSON 的 local.replay 中。</p>';
  }else{
    const desc={sdk:"B · SDK SSE",json_sse:"H · JSON SSE",socket:"WebSocket",tool:"AstrBot 工具",missing_pong:"WS 不回 Pong"};
    const outcome={completed:"完成",ReadTimeout:"读取超时",StreamInterrupted:"流中断",tool_timeout:"工具到期"};
    html+=grid(["路径","等待 / 秒","超时 / 秒","中途进度","耗时 / 秒","结果"],rows.map(r=>[
      desc[r.path],r.quiet_s,r.limit_s,human(r.tick),number(r.elapsed_s,2),outcome[r.outcome]||r.outcome]));
    html+='<p class="note">在本地把应用层读取上限设为 120 秒，两个协议都可能在完全静默时超时。工具执行另受 AstrBot 限制。缺少 Pong 会更早断开。这些结果无法证明远端存在统一的 120 秒断点。</p>';
  }
  $("local").innerHTML=html;
}
function guide() {
  modal("读数说明",`<article class="prose">
    <h2>从什么时间开始计时</h2>
    <p>整轮从发起 Provider 请求前开始。并发生成取两路中更早的有效输出，整轮结束取所有请求结束。分阶段任务含中间编译等待。提前握手成本单列，也可以切换到含预热指标。</p>
    <p>逐轮记录展示所有符合筛选条件的请求。主图只统计有实测值的成功轮次或成功请求。选择下方的连接与缓存条件时，只要同轮任一请求满足条件就纳入列表。单条详情可核对每个子请求。</p>
    <h2>如何比较</h2>
    <p>条形长度代表中位数，细线末端代表 P90。分位数用相邻顺序统计量线性插值。单场景、单模型和单组通常只有两轮，尾部数字只能描述这两轮。跨场景中位数也会受到场景构成影响。</p>
    <p>总览里的配对差值只比较同批次、同场景、同模型、同轮次和初始请求摘要一致的观测。负数表示后一个组更早。完整阶段对照见 pairs.csv。每组第一轮可能已经预热，第二轮也可能重新握手，真实状态以请求为准。</p>
    <h2>分组</h2>
    <ul>${Object.entries(db.arms).map(([k,v])=>`<li><strong>${k}</strong>　${v}</li>`).join("")}</ul>
    <h2>测量边界</h2>
    <p>所有真实上游请求固定 High，保留原始模型选择。逻辑请求摘要覆盖完整输入和提交选项。连接身份与上传的增量分别校验，统计缓存只采用上游报告值。计费、生成过程及后端内部缓冲不可见。</p>
    <p>本机使用本地代理。HTTP/2 并发复用连接的读取可能跨流，已排除无法单独归属的请求级解密计时。只能看到本地连接、TLS 及用户态解密读取，无法单列远端 DNS 与 TCP。读取到解码含调度等待，分片结束前已经到达的部分字节不能作为完整事件处理。</p>
    <p>卡片由实际 Intelligent UI 编译器及本地视图渲染。浏览器通过动画帧和视口几何判定可见性。该计时不含公网 WebChat 链路，不能代表显示器像素点亮时间。编译失败仍可能有首卡。</p>
    <h2>原始记录</h2>
    <p>右上角导出完整数据，逐轮记录支持另存筛选表和单轮详情。选择单次请求指标时，CSV 按当前选中的请求导出，保留所属整轮的编号。选择整轮指标时，CSV 汇总整轮全部调用。事件三元组依次为相对毫秒、事件类别、读取序号。HTTP 序号是原始响应分块，WS 序号对应完整消息末字节所在的解密读取。时间起点为 UTC，时长默认毫秒，容量为字节。</p>
    <p>不含正文、参数内容、凭证和真实聊天记录。未测指标用空值或缺失字段表示。完整方法与结论见随包研究报告。</p>
  </article>`,$("guide"));
}
$("json").onclick=()=>download($("data").textContent,"report.json","application/json");
$("csv").onclick=downloadCSV;
$("guide").onclick=guide;
$("close").onclick=()=>$("sheet").close();
$("sheet").addEventListener("close",()=>state.focus?.focus({preventScroll:true}));
$("sheet").addEventListener("click",e=>{
  if(e.target===$("sheet")&&e.clientX<$("sheet").getBoundingClientRect().left)$("sheet").close();
});
$("menu").onclick=()=>toggleNav(!$("rail").classList.contains("open"));
mobile.addEventListener("change",()=>{if($("rail").classList.contains("open"))toggleNav(false);});
document.addEventListener("keydown",event=>{
  if(event.key==="Escape"&&$("rail").classList.contains("open")&&!$("sheet").open)toggleNav(false);
});
for(const k of ["measure","model","iteration","segment","condition","subcase"])$(k).onchange=draw;
for(const k of ["arm","sort","status"])$(k).onchange=()=>table(0);
$("reset").onclick=()=>{
  for(const k of ["model","sort","iteration","status","arm","segment"])$(k).selectedIndex=0;
  choose(state.key,false);
};
nav();
choose($("directory").querySelector("button").dataset.key,false);
