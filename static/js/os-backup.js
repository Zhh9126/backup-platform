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
    if(s==="running")return '<span class="badge bg-info text-dark">'+T("执行中")+"</span>";
    if(s==="success")return '<span class="badge bg-success">'+T("成功")+"</span>";
    if(s==="failed")return '<span class="badge bg-danger">'+T("失败")+"</span>";
    return '<span class="badge bg-secondary">'+esc(s||"-")+"</span>";
  }
  async function loadHosts(){
    try{
      const r=await fetch("/api/hosts",{credentials:"same-origin"});
      const d=await r.json();
      const items=Array.isArray(d)?d:(d.items||d.data||[]);
      $("osHost").innerHTML='<option value="">'+T("本机")+'</option><option value="direct">'+T("其他机器")+"</option>"+
        items.map(x=>'<option value="'+x.id+'">'+T("已纳管：")+esc(x.name||x.host_key)+"</option>").join("");
    }catch(e){}
  }
  function render(){
    if(!rows.length){$("osRows").innerHTML="<tr><td colspan=\"13\">"+T("暂无操作系统备份记录")+"</td></tr>";return;}
    $("osRows").innerHTML=rows.map(function(x,i){
      const running=x.status==="running";
      const prog=running?'<div class="small text-muted">'+T("已处理")+" "+(x.progress_files||0)+" "+T("个文件")+" · "+size(x.progress_bytes||0)+"</div>":"";
      const err=x.error_detail?'<div class="small text-danger">'+esc(x.error_detail)+"</div>":"";
      const plat=x.platform?'<span class="badge bg-light text-dark border ms-1">'+esc(String(x.platform).toUpperCase())+"</span>":"";
      const kind=(x.kind==="restore"?'<span class="badge bg-light text-dark border">'+T("恢复")+"</span>":'<span class="badge bg-light text-dark border">'+T("备份")+"</span>")+plat;
      const act=(x.status==="success"&&x.archive_path)?'<button class="btn btn-sm btn-outline-primary" data-os="'+i+'">'+T("恢复")+"</button>":'<span class="text-muted small">-</span>';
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
      if(engEl&&engEl.value==="block"&&!$("osHost").value){
        // 块级仅本机/直连：远程主机在服务端也会被拒，这里提前提示
        if(!confirm(T("块级备份当前仅支持本机；继续将按本机整机块级执行，确认？")))return;
      }
      if(direct)body.ssh_cred={hostname:$("osRemoteHost").value,port:Number($("osRemotePort").value)||22,username:$("osRemoteUser").value,password:$("osRemotePassword").value};
      else body.host_id=$("osHost").value||null;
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
      const lvl=x.level==="incremental"?'<span class="badge bg-info">增量</span>'
        :'<span class="badge bg-secondary">全量</span>';
      const st=x.status==="success"?'<span class="badge bg-success">成功</span>'
        :'<span class="badge bg-danger">'+esc(x.status||"")+'</span>';
      return "<tr><td>"+x.id+"</td><td>"+lvl+"</td><td>"+esc(x.name||"-")+"</td><td>"+(x.member_count||0)
        +"</td><td>"+fmtSize(x.total_bytes)+"</td><td>"+fmtSize(x.comp_bytes)+"</td><td>"+(x.new_blocks||0)
        +"</td><td>"+(x.reused_blocks||0)+"</td><td>"+st+"</td><td>"+esc(String(x.created_at||"").slice(5,19))
        +'</td><td><button class="btn btn-sm btn-outline-primary" data-block="'+x.id+'">'+T("恢复")+"</button></td></tr>";
    }).join("");
  }
  async function loadBlock(){
    try{
      const d=await api("/api/block/jobs?scope=os&limit=30");
      blockRows=d.items||[];
      renderBlock();
    }catch(e){}
  }
  if($("osBlockRefresh"))$("osBlockRefresh").onclick=loadBlock;
  if($("osBlockRows"))$("osBlockRows").onclick=async function(e){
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
  $("osRows").onclick=function(e){
    const b=e.target.closest("[data-os]");if(!b)return;
    curRecord=rows[+b.dataset.os]||null;
    $("osArchive").value=(curRecord||{}).archive_path||"";
    $("osPlan").textContent="";
    // Windows 归档必须回到 Windows 主机解包（tar.exe），目标填 Windows 目录
    const isWin=String((curRecord||{}).platform||"").toLowerCase()==="windows";
    $("osTarget").value=isWin?"C:\\aidbm-restore":"/tmp/aidbm-os-restore";
    try{bootstrap.Modal.getOrCreateInstance($("osRestoreModal")).show();}catch(err){}
  };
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
          (s.manual?' <span class="badge bg-warning text-dark">'+T("需人工")+"</span>":"")+
          '<div class="small text-muted">'+esc(s.detail||"")+"</div></td>"+
          '<td><code class="small">'+esc(s.command||T("在救援介质中按说明执行"))+"</code></td></tr>";
      }).join("");
      $("osJobScript").textContent=d.script||"";
      try{bootstrap.Modal.getOrCreateInstance($("osJobModal")).show();}catch(e){}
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
  loadHosts();load();loadBlock();
})();
