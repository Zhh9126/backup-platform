(function(){
  const $=id=>document.getElementById(id);
  const T=s=>(window.T?window.T(s):s);
  const esc=v=>String(v==null?"":v).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const toast=(m,t)=>{try{if(window.BKP&&BKP.toast)BKP.toast(m,t||"info");}catch(e){}};
  const size=n=>{try{return BKP.humanSize?BKP.humanSize(n||0):((n||0)+" B");}catch(e){return (n||0)+" B";}};
  const tm=iso=>{try{return BKP.fmtTime?BKP.fmtTime(iso):(iso||"-");}catch(e){return iso||"-";}};
  const dur=s=>{try{return BKP.fmtDuration?BKP.fmtDuration(s):(s||"-");}catch(e){return s||"-";}};
  let rows=[],timer=null,curRecord=null;

  async function api(path,opt){
    const r=await fetch(path,Object.assign({credentials:"same-origin",headers:{"Content-Type":"application/json"}},opt||{}));
    let d={};try{d=await r.json();}catch(e){}
    if(!r.ok||d.ok===false)throw Error(d.error||T("请求失败（HTTP "+r.status+"）"));
    return d;
  }
  function badge(s){
    if(s==="running")return '<span class="stx-badge stx-badge--outline">'+T("执行中")+"</span>";
    if(s==="success")return '<span class="stx-badge stx-badge--success-outline">'+T("成功")+"</span>";
    if(s==="failed")return '<span class="stx-badge stx-badge--outline">'+T("失败")+"</span>";
    return '<span class="stx-badge stx-badge--outline">'+esc(s||"-")+"</span>";
  }
  async function loadHosts(){
    try{
      const r=await fetch("/api/hosts",{credentials:"same-origin"});
      const d=await r.json();
      const items=Array.isArray(d)?d:(d.items||d.data||[]);
      // 已装 Agent 的主机（未开 SSH 也能整机备份）：value 前缀 agent: 区分通道
      let agents=[];
      try{
        const ar=await fetch("/api/agents",{credentials:"same-origin"});
        const ad=await ar.json();
        agents=Array.isArray(ad)?ad:(ad.items||ad.data||[]);
      }catch(e){ agents=[]; }
      const aopts=agents.filter(x=>x.hostname).map(x=>
        '<option value="agent:'+esc(x.hostname)+'">'+T("Agent：")+esc(x.name||x.hostname)
        +" ("+esc(x.hostname)+")</option>").join("");
      $("osHost").innerHTML='<option value="">'+T("本机")+'</option><option value="direct">'+T("其他机器")+"</option>"+
        items.map(x=>'<option value="'+x.id+'">'+T("已纳管：")+esc(x.name||x.host_key)+"</option>").join("")+
        aopts;
    }catch(e){}
  }
  function render(){
    // 记录表已统一到「备份记录」页（2026-12-04 用户要求），本页不再渲染记录表；
    // 数据仍要加载，因为整机恢复弹窗靠它按 id 定位归档路径（深链 /os-backup?record=N）。
    const tb=$("osRows");
    if(!tb)return;
    if(!rows.length){tb.innerHTML="<tr><td colspan=\"13\">"+T("暂无操作系统备份记录")+"</td></tr>";return;}
    tb.innerHTML=rows.map(function(x,i){
      const running=x.status==="running";
      const prog=running?'<div class="small text-muted">'+T("已处理")+" "+(x.progress_files||0)+" "+T("个文件")+" · "+size(x.progress_bytes||0)+"</div>":"";
      const err=x.error_detail?'<div class="small text-danger">'+esc(x.error_detail)+"</div>":"";
      const plat=x.platform?'<span class="stx-badge stx-badge--outline ms-1">'+esc(String(x.platform).toUpperCase())+"</span>":"";
      const kind=(x.kind==="restore"?'<span class="stx-badge stx-badge--outline">'+T("恢复")+"</span>":'<span class="stx-badge stx-badge--outline">'+T("备份")+"</span>")+plat;
      const act='<div class="btn-row">'+((x.status==="success"&&x.archive_path)?'<button class="stx-btn stx-btn--sm stx-btn--outline" data-os="'+i+'">'+T("恢复")+"</button>":"")+
        '<button class="stx-btn stx-btn--sm stx-btn--outline" data-oslog="'+i+'" title="'+esc(T("查看执行日志（失败原因/进度）"))+'"><i class="bi bi-file-text"></i></button>'+
        '<button class="stx-btn stx-btn--sm stx-btn--danger-outline" data-osdel="'+i+'" data-running="'+(running?1:0)+'" title="'+esc(T("删除记录"))+'"><i class="bi bi-trash"></i></button></div>';
      const ck=x.checksum?'<code class="small">'+esc(String(x.checksum).slice(0,12))+"</code>":'<span class="text-muted small">-</span>';
      const host=x.host_key?esc(x.host_key):T("本机");
      return "<tr>"+
        "<td>"+(i+1)+"</td>"+
        "<td>"+kind+"</td>"+
        "<td>"+esc(x.label)+"</td>"+
        '<td class="small">'+host+"</td>"+
        '<td class="small"><code class="small d-inline-block text-truncate" style="max-width:170px" title="'+esc(x.source_root||"-")+'">'+esc(x.source_root||"-")+"</code></td>"+
        "<td>"+badge(x.status)+prog+err+"</td>"+
        '<td class="small">'+esc(tm(x.started_at||x.created_at))+"</td>"+
        '<td class="small">'+esc(x.finished_at?tm(x.finished_at):"-")+"</td>"+
        '<td class="small">'+esc(x.duration_sec?dur(x.duration_sec):"-")+"</td>"+
        "<td>"+(x.file_count||0)+"</td>"+
        '<td class="small">'+esc(size(x.size_bytes||0))+"</td>"+
        '<td title="'+esc(x.checksum||"")+'">'+ck+"</td>"+
        "<td>"+act+"</td></tr>";
    }).join("");
  }
  function schedulePoll(){
    if(timer){clearTimeout(timer);timer=null;}
    if(rows.some(x=>x.status==="running"))timer=setTimeout(load,3000);
  }
  async function load(){
    try{
      const d=await api("/api/os-backup/records");
      rows=d.items||[];
      render();schedulePoll();
      // 深链：/os-backup?record=<id> —— 从「备份记录」统一目录点「恢复」跳来时，
      // 自动选中该记录并打开整机恢复弹窗（用户不必在几百条记录里再找一遍）。
      const want=Number(new URLSearchParams(location.search).get("record")||0);
      if(want&&!window._osDeepRecordDone){
        window._osDeepRecordDone=true;
        const idx=rows.findIndex(function(x){return Number(x.id)===want;});
        if(idx>=0&&rows[idx].status==="success"&&rows[idx].archive_path){
          openRestoreFor(idx);
        }else if(idx<0){
          toast(T("该记录不在最近 100 条内或已删除，请到「备份记录」页查找"),"warning");
        }else{
          toast(T("该记录没有可用的归档产物，无法恢复"),"warning");
        }
      }
    }catch(e){}
  }
  $("osRefresh").onclick=function(){ load(); loadBlock(); };
  $("osHost").onchange=function(){ $("osRemoteFields").classList.toggle("d-none",$("osHost").value!=="direct"); };
  $("osBackup").onclick=async function(){
    const btn=this;const old=btn.textContent;
    btn.disabled=true;btn.textContent=T("提交中…");
    try{
      const direct=$("osHost").value==="direct";
      const body={source_root:($("osSource").value||"/").trim(),label:$("osLabel").value};
      // 备份引擎：tar（标准归档）/ block（块级 CDC 分块 + 去重 + 增量）
      const engEl=$("osEngine"); if(engEl&&engEl.value) body.mode=engEl.value;
      if(engEl&&engEl.value==="block"){
        // 块级整机要读整盘/整目录后逐块去重入库，几十 GB 会跑很久（真机：30GB≈2h）。
        // 远端已支持（SSH/Agent 流式，被保护主机不落临时产物），只需提前告知耗时。
        if(!confirm(T("块级备份按内容分块入库，整机数据量大时会持续较长时间（期间记录会显示已处理成员数与字节数）。确认开始？")))return;
      }
      const hv=$("osHost").value||"";
      if(direct)body.ssh_cred={hostname:$("osRemoteHost").value,port:Number($("osRemotePort").value)||22,username:$("osRemoteUser").value,password:$("osRemotePassword").value};
      else if(hv.indexOf("agent:")===0)body.agent_hostname=hv.slice(6);   // 纯 Agent 主机（免 SSH）
      else body.host_id=hv||null;
      const d=await api("/api/os-backup/backup",{method:"POST",body:JSON.stringify(body)});
      toast(d.message||T("备份任务已提交"),"success");
      await load();
    }catch(e){ toast(e.message,"danger"); }
    finally{ btn.disabled=false;btn.textContent=old; }
  };
  // ---------------- 块级作业（/api/block/jobs?scope=os） ----------------
  let blockRows=[];
  function fmtSize(n){
    n=Number(n)||0;
    if(n>=1024*1024*1024)return (n/1024**3).toFixed(2)+" GB";
    if(n>=1024*1024)return (n/1024**2).toFixed(1)+" MB";
    if(n>=1024)return (n/1024).toFixed(1)+" KB";
    return n+" B";
  }
  function renderBlock(){
    const tb=$("osBlockRows"); if(!tb)return;
    if(!blockRows.length){ tb.innerHTML='<tr><td colspan="11" class="text-muted small">'
      +T("还没有块级作业：把上面的「备份引擎」选为块级后执行一次备份")+'</td></tr>'; return; }
    tb.innerHTML=blockRows.map(function(x){
      const lvl=x.level==="incremental"?'<span class="stx-badge stx-badge--outline">增量</span>'
        :'<span class="stx-badge stx-badge--outline">全量</span>';
      const running=x.status==="running";
      const done=Number(x.progress_members||0), total=Number(x.member_count||0);
      let st;
      if(running){
        /* 整机几十 GB 会跑很久：必须显示"动起来了"，否则用户以为卡死（现场反馈） */
        st='<span class="stx-badge stx-badge--outline"><span class="spinner-border spinner-border-sm me-1"></span>'
          +T("执行中")+'</span>'
          +'<div class="small text-muted">'+done+'/'+(total||"?")+' '+T("个成员")+' · '+fmtSize(x.progress_bytes)+'</div>'
          +(x.current_member?'<div class="small text-muted text-truncate" style="max-width:220px" title="'
              +esc(x.current_member)+'">'+esc(x.current_member)+'</div>':'');
      }else if(x.status==="success"){
        st='<span class="stx-badge stx-badge--success-outline">'+T("成功")+'</span>';
      }else{
        st='<span class="stx-badge stx-badge--outline">'+T("失败")+'</span>'
          +(x.error_detail||x.message?'<div class="small text-danger text-truncate" style="max-width:240px" title="'
              +esc(x.error_detail||x.message)+'">'+esc(x.error_detail||x.message)+'</div>':'');
      }
      const act='<div class="btn-row">'
        +(x.status==="success"?'<button class="stx-btn stx-btn--sm stx-btn--outline" data-block="'+x.id+'">'+T("恢复")+'</button>':'')
        +'<button class="stx-btn stx-btn--sm stx-btn--outline" data-blocklog="'+x.id+'" title="'+esc(T("查看作业日志"))+'"><i class="bi bi-file-text"></i></button>'
        +'<button class="stx-btn stx-btn--sm stx-btn--danger-outline" data-blockdel="'+x.id+'" data-running="'+(running?1:0)+'" title="'+esc(T("删除作业记录"))+'"><i class="bi bi-trash"></i></button>'
        +'</div>';
      return "<tr><td>"+x.id+"</td><td>"+lvl+"</td><td>"+esc(x.name||"-")+"</td><td>"
        +(total?(done||total)+" / "+total:(x.member_count||0))
        +"</td><td>"+fmtSize(x.total_bytes)+"</td><td>"+fmtSize(x.comp_bytes)+"</td><td>"+(x.new_blocks||0)
        +"</td><td>"+(x.reused_blocks||0)+"</td><td>"+st+"</td><td>"+esc(String(x.created_at||"").slice(5,19))
        +"</td><td>"+act+"</td></tr>";
    }).join("");
  }
  let blockTimer=null;
  async function loadBlock(){
    try{
      const d=await api("/api/block/jobs?scope=os&limit=30");
      blockRows=d.items||[];
      renderBlock();
      if(blockTimer){clearTimeout(blockTimer);blockTimer=null;}
      if(blockRows.some(x=>x.status==="running"))blockTimer=setTimeout(loadBlock,3000);
    }catch(e){}
  }

  /* 通用「查看日志」弹窗：块级作业 / 操作系统备份记录共用（详情 + 全文） */
  function showLogModal(title, meta, text){
    let el=document.getElementById("osLogModal");
    if(!el){
      el=document.createElement("dialog");
      el.className = "stx-modal stx-modal--lg"; el.id="osLogModal";
      el.innerHTML='<div class="stx-modal-head"><h3 class="stx-modal-title"></h3>'
        +'<button type="button" class="stx-modal-x" data-close aria-label="'+T("关闭")+'"><i class="bi bi-x-lg"></i></button></div>'
        +'<div class="stx-modal-body"><div class="small text-muted mb-2" data-meta></div>'
        +'<pre class="small bg-body-tertiary border rounded p-2" data-text '
        +'style="max-height:60vh;overflow:auto;white-space:pre-wrap"></pre></div>'
        +'<footer class="stx-modal-foot"><button type="button" class="stx-btn stx-btn--outline" data-close>'
        +T("关闭")+'</button></footer>';
      document.body.appendChild(el);
    }
    const tEl=el.querySelector(".stx-modal-title");
    if(tEl)tEl.textContent=title||T("详细日志");
    el.querySelector("[data-meta]").textContent=meta||"";
    el.querySelector("[data-text]").textContent=text||T("暂无日志");
    try{STX.modal(el).show();}catch(e){}
  }
  if($("osBlockRefresh"))$("osBlockRefresh").onclick=loadBlock;
  if($("osBlockRows"))$("osBlockRows").onclick=async function(e){
    const lg=e.target.closest("[data-blocklog]");
    if(lg){
      const id=Number(lg.dataset.blocklog);
      lg.disabled=true;
      try{
        const d=await api("/api/block/jobs/"+id+"/log");
        showLogModal(T("块级作业日志")+"："+T("作业")+" "+id,
          (d.log_path?T("日志文件")+"："+d.log_path+" · ":"")
          +T("状态")+"："+(d.status||"-")
          +(d.member_count?(" · "+T("成员")+" "+(d.progress_members||0)+"/"+d.member_count):""),
          d.text||"");
      }catch(err){ toast(err.message,"danger"); }
      finally{ lg.disabled=false; }
      return;
    }
    const dl=e.target.closest("[data-blockdel]");
    if(dl){
      const id=Number(dl.dataset.blockdel);
      const running=dl.dataset.running==="1";
      if(!confirm(T("删除块级作业记录 #")+id+"？\n"
        +T("只删除作业台账，已入库的块由内容寻址库共享（删除记录不影响其它作业恢复）。")
        +(running?"\n"+T("该作业仍在执行：强制删除会中断记录跟踪。"):"")))return;
      dl.disabled=true;
      try{
        const d=await api("/api/block/jobs/"+id+(running?"?force=1":""),{method:"DELETE"});
        toast(d.message||T("作业记录已删除"),"success");
        await loadBlock();
      }catch(err){ toast(err.message,"danger"); dl.disabled=false; }
      return;
    }
    const b=e.target.closest("[data-block]"); if(!b)return;
    const id=Number(b.dataset.block);
    const target=prompt(T("恢复到目标目录（留空则恢复到默认恢复目录）"),"/tmp/aidbm-block-restore");
    if(target===null)return;
    b.disabled=true;
    try{
      const d=await api("/api/block/restore",{method:"POST",
        body:JSON.stringify({job_id:id,target_root:target})});
      const r=d.result||{};
      toast(T("块级恢复完成：")+(r.restored||0)+T(" 个成员"),"success");
    }catch(err){ toast(err.message,"danger"); }
    finally{ b.disabled=false; }
  };
  // 记录表已移除（统一到「备份记录」页），仅在元素存在时绑定行内操作
  const _osRowsEl=$("osRows");
  if(_osRowsEl) _osRowsEl.onclick=async function(e){
    const lg=e.target.closest("[data-oslog]");
    if(lg){
      const rec=rows[+lg.dataset.oslog]||{};
      lg.disabled=true;
      try{
        const d=await api("/api/os-backup/records/"+rec.id+"/log");
        showLogModal(T("操作系统备份日志")+"："+T("记录")+" "+rec.id,
          (d.log_path?T("日志文件")+"："+d.log_path+" · ":"")
          +T("状态")+"："+(d.status||"-")
          +" · "+T("已处理")+" "+(d.progress_files||0)+" "+T("个文件")+" / "+size(d.progress_bytes||0),
          d.text||"");
      }catch(err){ toast(err.message,"danger"); }
      finally{ lg.disabled=false; }
      return;
    }
    const del=e.target.closest("[data-osdel]");
    if(del){
      const rec=rows[+del.dataset.osdel]||{};
      const running=String(rec.status)==="running";
      if(running&&!confirm(T("该记录仍在「执行中」。如果是进程中断留下的僵尸行，可强制删除；"
        +"如果任务真的在跑，强制删除只会丢掉记录跟踪。\n继续强制删除？")))return;
      if(!confirm(T("删除该记录？（默认只删记录，归档文件保留在磁盘上）")))return;
      const purge=confirm(T("是否同时删除归档产物/块级作业台账？该操作不可恢复。\n点「取消」= 只删记录"));
      del.disabled=true;
      try{
        const qs=[purge?"purge=1":"",running?"force=1":""].filter(Boolean).join("&");
        const d=await api("/api/os-backup/records/"+rec.id+(qs?"?"+qs:""),{method:"DELETE"});
        toast(d.message||T("记录已删除"),"success");
        await load();loadBlock();
      }catch(err){ toast(err.message,"danger"); del.disabled=false; }
      return;
    }
    const b=e.target.closest("[data-os]");if(!b)return;
    openRestoreFor(+b.dataset.os);
  };
  // 打开整机恢复弹窗（记录表已移除，供深链 /os-backup?record=N 直接调用）
  function openRestoreFor(i){
    curRecord=rows[i]||null;
    $("osArchive").value=(curRecord||{}).archive_path||"";
    $("osPlan").textContent="";
    // Windows 归档必须回到 Windows 主机解包（tar.exe），目标填 Windows 目录
    const isWin=String((curRecord||{}).platform||"").toLowerCase()==="windows";
    $("osTarget").value=isWin?"C:\\aidbm-restore":"/tmp/aidbm-os-restore";
    try{STX.modal($("osRestoreModal")).show();}catch(err){}
  }
  $("osPlanBtn").onclick=async function(){
    const btn=this;const old=btn.textContent;btn.disabled=true;
    try{
      const d=await api("/api/os-backup/restore",{method:"POST",body:JSON.stringify({archive_path:$("osArchive").value,target_root:$("osTarget").value,dry_run:true,host_key:(curRecord||{}).host_key||""})});
      const r=d.result||{};
      $("osPlan").textContent=T("校验通过：共 "+(r.file_count||0)+" 个文件，目标目录 "+(r.target_root||"-"));
      toast(T("校验通过"),"success");
    }catch(e){ $("osPlan").textContent=e.message; toast(e.message,"danger"); }
    finally{ btn.disabled=false;btn.textContent=old; }
  };
  $("osRestoreBtn").onclick=async function(){
    if(!confirm(T("确认恢复到指定目标目录？")))return;
    const btn=this;const old=btn.textContent;btn.disabled=true;
    try{
      const d=await api("/api/os-backup/restore",{method:"POST",body:JSON.stringify({archive_path:$("osArchive").value,target_root:$("osTarget").value,dry_run:false,confirm:true,host_key:(curRecord||{}).host_key||""})});
      toast(d.message||T("恢复任务已提交"),"success");
      $("osPlan").textContent=T("恢复任务已提交（记录 "+(d.id||"-")+"），完成后可在下方记录列表查看结果。");
      await load();
    }catch(e){ $("osPlan").textContent=e.message; toast(e.message,"danger"); }
    finally{ btn.disabled=false;btn.textContent=old; }
  };
  $("osJobBtn").onclick=async function(){
    const btn=this;btn.disabled=true;
    try{
      const d=await api("/api/os-backup/restore-plan?archive_path="+encodeURIComponent($("osArchive").value));
      const plan=d.plan||{};
      const ok=(plan.platform_scope||[]).map(x=>"&#10003; "+esc(x)).join("<br>");
      const no=(plan.not_supported||[]).map(x=>"&#10007; "+esc(x)).join("<br>");
      $("osJobScope").innerHTML="<div class='mb-1'><strong>"+T("平台自动完成")+"</strong></div>"+ok+
        "<hr class='my-2'><div class='mb-1'><strong>"+T("平台不提供")+"</strong></div>"+no;
      $("osJobSteps").innerHTML=(plan.steps||[]).map(function(s,i){
        return "<tr><td>"+(i+1)+"</td><td><strong>"+esc(s.title)+"</strong>"+
          (s.manual?' <span class="stx-badge stx-badge--outline">'+T("需人工")+"</span>":"")+
          '<div class="small text-muted">'+esc(s.detail||"")+"</div></td>"+
          '<td><code class="small">'+esc(s.command||T("在救援介质中按说明执行"))+"</code></td></tr>";
      }).join("");
      $("osJobScript").textContent=d.script||"";
      try{STX.modal($("osJobModal")).show();}catch(e){}
    }catch(e){ toast(e.message,"danger"); }
    finally{ btn.disabled=false; }
  };
  $("osJobCopy").onclick=function(){
    const txt=$("osJobScript").textContent||"";
    if(window.copyText){try{window.copyText(txt);}catch(e){}}
    else if(navigator.clipboard){try{navigator.clipboard.writeText(txt);}catch(e){}}
    else{const ta=document.createElement("textarea");ta.value=txt;document.body.appendChild(ta);ta.select();
         try{document.execCommand("copy");}catch(e){} document.body.removeChild(ta);}
    toast(T("恢复脚本已复制"),"success");
  };
  /* 支持的操作系统矩阵 + 目标系统检测（2026-12-04）
     目的：把"到底支持哪些系统、这次会用哪个归档器"显式展示出来，
     而不是让用户备份失败后才发现 AIX 的 tar 不认 GNU 选项。 */
  async function loadMatrix(){
    const tb=$("osPlatMatrix"); if(!tb)return;
    try{
      const d=await api("/api/os-backup/support-matrix");
      const items=d.items||[];
      tb.innerHTML=items.map(x=>"<tr><td class=\"small\">"+esc(T(x.group||"-"))+"</td>"+
        "<td class=\"small\">"+esc(x.items||"-")+"</td>"+
        "<td class=\"small\">"+esc(T(x.archiver||"-"))+"</td>"+
        "<td class=\"small\">"+esc(T(x.verified||"-"))+"</td></tr>").join("");
    }catch(e){
      tb.innerHTML='<tr><td colspan="4" class="text-danger small">'+esc(String(e.message||e))+"</td></tr>";
    }
  }
  async function detectPlat(){
    const box=$("osPlatResult"); if(!box)return;
    const btn=$("osDetect"); const old=btn?btn.innerHTML:"";
    if(btn){btn.disabled=true;btn.innerHTML=T("探测中…");}
    box.innerHTML='<span class="text-muted">'+T("正在探测目标系统（SSH 只读，零安装）…")+"</span>";
    try{
      const direct=$("osHost").value==="direct"; const hv=$("osHost").value||"";
      const body={};
      if(direct)body.ssh_cred={hostname:$("osRemoteHost").value,port:Number($("osRemotePort").value)||22,
                                username:$("osRemoteUser").value,password:$("osRemotePassword").value};
      else if(hv.indexOf("agent:")===0)body.agent_hostname=hv.slice(6);
      else if(hv)body.host_id=hv;
      const d=await api("/api/os-backup/detect",{method:"POST",body:JSON.stringify(body)});
      const p=d.platform||{};
      const notes=(p.notes||[]).map(n=>'<div class="text-warning small mt-1">'+esc(T(n))+"</div>").join("");
      box.innerHTML='<div><b>'+esc(p.family_label||p.family||"-")+"</b>"+
        (p.distro_label?" · "+esc(p.distro_label):"")+
        (p.version?" "+esc(p.version):"")+
        (p.kernel?" · "+T("内核")+" "+esc(p.kernel):"")+
        (p.arch?" · "+esc(p.arch):"")+"</div>"+
        '<div class="mt-1">'+T("归档器")+'：<code>'+esc(p.archiver||"-")+"</code> · "+esc(T(p.archiver_label||""))+"</div>"+
        '<div class="mt-1">'+T("整机元数据（分区 / 引导 / LVM）")+"："+
        (p.metadata_supported?'<span class="text-success">'+T("支持")+"</span>":
          '<span class="text-warning">'+T("仅部分采集，换盘恢复需人工确认引导")+"</span>")+"</div>"+notes;
    }catch(e){
      box.innerHTML='<span class="text-danger">'+esc(String(e.message||e))+"</span>";
    }finally{
      if(btn){btn.disabled=false;btn.innerHTML=old;}
    }
  }
  if($("osDetect"))$("osDetect").onclick=detectPlat;
  loadMatrix();
  loadHosts();load();loadBlock();
})();
