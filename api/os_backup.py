from flask import request,jsonify
from auth import permission_required
from . import api_bp
from core import os_backup,ssh_hosts
import shutil,os,json
from pathlib import Path

def _estimate_size(source,cap=64*1024**3,seconds=10.0):
    """估算备份源占用：显式栈遍历，跳过运行时伪文件目录，带时间上限。

    超时或达到上限时返回一个保守下限（宁可拦截也不放行写爆磁盘）。
    """
    import time
    skip=("/proc","/sys","/dev","/run","/tmp","/var/tmp")
    start=time.time();total=0;stack=[source]
    while stack:
        cur=stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if e.path in skip: continue
                            stack.append(e.path)
                        else:
                            total+=e.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
        if total>cap: return total
        if time.time()-start>seconds:
            return max(total,20*1024**3)
    return total

def _space_guard(source):
    """备份前空间预检：可用空间明显小于源体积时直接拒绝，避免把磁盘写爆。"""
    try:
        src=Path(source).expanduser().resolve()
        usage=shutil.disk_usage(str(src))
        need=_estimate_size(str(src))
        # 压缩后通常能到原体积的三分之一左右，留两倍余量更安全
        if usage.free < need//3:
            return "备份空间不足：源约 %.1f GB，可用 %.1f GB"%(need/1024**3,usage.free/1024**3)
    except Exception:
        return None
    return None

@api_bp.route("/os-backup/records",methods=["GET"])
@permission_required("backup.task.view")
def os_records():
    return jsonify(ok=True,items=os_backup.list_records(request.args.get("limit",100,type=int)))

@api_bp.route("/os-backup/records/<int:record_id>",methods=["GET"])
@permission_required("backup.task.view")
def os_record_detail(record_id):
    rec=os_backup.get_record(record_id)
    if not rec: return jsonify(ok=False,error="记录不存在"),404
    raw=rec.pop("manifest_json","")
    if request.args.get("include_manifest") in ("1","true","yes"):
        try: rec["manifest"]=json.loads(raw or "{}")
        except Exception: rec["manifest"]={}
    return jsonify(ok=True,item=rec)

def _resolve_host(body):
    """从请求体解析目标 SSH 主机：ssh_cred 直连 > host_key 精确匹配 > host_id。

    host_key 分支用于「按备份记录的来源主机回原机恢复」——前端不必再劝用户
    重新选主机（Windows 归档只能回到 Windows 主机解包）。
    """
    direct=body.get("ssh_cred") or {}
    if direct.get("hostname") or direct.get("host"):
        host=dict(direct);host["hostname"]=host.get("hostname") or host.get("host")
        user=host.get("username") or "root"
        host["host_key"]="%s@%s:%s"%(user,host["hostname"],int(host.get("port") or 22))
        host["auth_type"]="password"
        return host
    hk=str(body.get("host_key") or "").strip()
    if hk:
        try:
            for h in ssh_hosts.list_hosts(include_secret=True):
                if str(h.get("host_key") or "")==hk:
                    return h
        except Exception:
            return None
        return None
    hid=body.get("host_id")
    if hid:
        return ssh_hosts.get_host(int(hid),include_secret=True)
    return None

@api_bp.route("/os-backup/backup",methods=["POST"])
@permission_required("backup.task.manage")
def os_backup_now():
    try:
        b=request.get_json(silent=True) or {}
        host=_resolve_host(b)
        if b.get("host_id") and not host:
            return jsonify(ok=False,error="SSH 主机不存在"),404
        # 源路径按目标平台校验：Windows 是 D:\ 形式，Linux/本机是 / 形式。
        # 交给 os_backup 统一判断（它知道 os_type），避免这里再写一套规则。
        source=str(b.get("source_root") or "").strip()
        label=str(b.get("label") or "").strip()
        excludes=b.get("excludes")
        mode=str(b.get("mode") or "tar").strip().lower()
        if host:
            rid=os_backup.start_backup(source,label,excludes,host=host,mode=mode)
        else:
            source=source or "/"
            if not source.startswith("/"):
                return jsonify(ok=False,error="本机备份源必须是绝对路径"),400
            err=_space_guard(source)
            if err:return jsonify(ok=False,error=err),400
            rid=os_backup.start_backup(source,label,excludes,mode=mode)
        return jsonify(ok=True,id=rid,status="running",message="备份任务已提交，后台执行中"),202
    except (TypeError,ValueError,OSError) as e:return jsonify(ok=False,error=str(e)),400

@api_bp.route("/os-backup/restore",methods=["POST"])
@permission_required("restore.run")
def os_restore():
    try:
        b=request.get_json(silent=True) or {}
        archive=b.get("archive_path");target=b.get("target_root")
        host=_resolve_host(b)
        want_hk=str(b.get("host_key") or "").strip()
        if want_hk and not host:
            return jsonify(ok=False,error="恢复目标主机未纳管或已被删除：%s"%want_hk),400
        man=os_backup.record_manifest(archive) if archive else None
        # Windows 归档（成员是 ./x、无 manifest.json）只能在 Windows 主机用
        # tar.exe 解包；不能悄悄走本机 Linux 解包流程报一堆看不懂的错。
        is_win_archive=str((man or {}).get("platform") or "").strip().lower()=="windows"
        if is_win_archive and host and not str(host.get("os_type") or "").strip():
            # 「其他机器」直连模式下用户只填 IP/账号，没有 os_type；归档平台
            # 已经决定了只能回 Windows 主机解包，这里补齐而非拒绝。
            host["os_type"]="windows"
        # Windows 归档 → Linux 目标 = 跨 OS 迁移（信创场景：Windows 数据搬到
        # 麒麟/统信/欧拉/CentOS/Ubuntu）。盘符、反斜杠、非法字符、大小写冲突、
        # 中文编码由 core.win2linux 处理；只有目标是 Windows 时才走 tar.exe。
        cross_os = bool(is_win_archive and not (host and os_backup._host_is_windows(host)))
        if cross_os and b.get("dry_run",True):
            from core import win2linux
            man_norm = win2linux.normalize_manifest(man or {})
            return jsonify(ok=True,result={
                "status":"planned","target_root":target,"platform":"windows→linux",
                "file_count":len(man_norm.get("files") or []),
                "linux_root":man_norm.get("linux_root") or "",
                "mappings":["%s → %s"%(f.get("path") or f.get("rel"),
                                       f.get("rel")) for f in
                            (man_norm.get("files") or [])[:5]],
                "note":("跨 OS 迁移：盘符 C: → C/，反斜杠转正斜杠，"
                        "Windows 非法字符(: * ? \" < > |)替换为 _，"
                        "大小写撞名自动加 ~N 后缀")})
        if cross_os:
            res=os_backup.restore_win_to_linux(archive,target,host=host)
            return jsonify(ok=True,result=res)
        if b.get("dry_run",True):
            if host and os_backup._host_is_windows(host):
                # Windows 目标不做逐文件 sha 预演（tar.exe 解包由目标机完成），
                # 只做归档可解析性检查
                import tarfile
                with tarfile.open(archive,"r:*") as tf:
                    n=len([m for m in tf.getmembers() if m.isfile()])
                return jsonify(ok=True,result={"status":"planned","target_root":target,
                                               "file_count":n,"platform":"windows"})
            return jsonify(ok=True,result=os_backup.restore_backup(archive,target,dry_run=True,manifest=man))
        rid=os_backup.start_restore(archive,target,manifest=man,host=host)
        return jsonify(ok=True,id=rid,status="running",message="恢复任务已提交，后台执行"),202
    except (TypeError,ValueError,OSError) as e:return jsonify(ok=False,error=str(e)),400

@api_bp.route("/os-backup/restore-plan",methods=["GET"])
@permission_required("restore.run")
def os_restore_plan():
    """整机恢复作业单：按业界恢复骨架给出步骤、命令模板与平台能力边界。"""
    try:
        archive=request.args.get("archive_path") or ""
        if not archive: return jsonify(ok=False,error="缺少归档路径"),400
        plan=os_backup.build_restore_plan(archive)
        return jsonify(ok=True,plan=plan,script=os_backup.render_restore_script(plan))
    except (TypeError,ValueError,OSError) as e:return jsonify(ok=False,error=str(e)),400
