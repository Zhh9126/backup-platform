"""Agentless operating-system backup and recovery.

The platform performs a portable file-level image of a Linux root or selected
system directories over the existing SSH/local channel. It never installs an
agent and never extracts an archive outside the requested destination.

执行模型（2026-11-21 修正）：备份与恢复都是长任务，统一走
「先落 running 记录 → 后台线程执行 → 持续更新进度与终态」，前端轮询记录表。
此前版本在 HTTP 请求里同步打包整机根文件系统，前端只能干等，
表现为「点立即备份没反应」，且请求断开后任务仍在后台继续跑。
"""
from __future__ import annotations
import hashlib,json,os,re,shutil,tarfile,tempfile,subprocess,threading,time
import shlex
from pathlib import Path
from core import db
import config

_DEFAULT_EXCLUDES=("/proc","/sys","/dev","/run","/tmp","/var/tmp","/mnt","/media",
                   "/lost+found",".cache","__pycache__")
# 强制基线：伪文件系统/设备目录一旦进归档——GNU tar 会把 /proc 伪文件当内容读
# （Permission denied / Cannot allocate memory 刷屏），/proc/self/root 自引用链接
# 与 /run 下 FIFO 更会让 tar 读阻塞直到超时。因此这些目录**永远排除**，
# 用户自定义规则只能追加、不能移除基线。
_FORCED_EXCLUDES=("/proc","/sys","/dev","/run","/tmp","/var/tmp","/lost+found")
_MAX_MEMBERS=500000
_PROGRESS_EVERY=200

def _merged_excludes(user_excludes=None):
    """排除规则=强制基线 ∪ 默认 ∪ 用户自定义（只增不减）。

    此前语义是「传了自定义就整体替换默认」——用户规则一旦不含 /proc 等目录，
    伪文件系统整棵进归档，远程整机备份因此报错或卡死（2026-11-25/26 现场）。
    """
    merged=list(_DEFAULT_EXCLUDES)
    seen={str(x).lstrip("/") for x in merged}
    for item in (user_excludes or []):
        raw=str(item).strip()
        if not raw: continue
        key=raw.lstrip("/")
        if key and key not in seen:
            merged.append(raw);seen.add(key)
    return merged

def _root():
    return Path(getattr(config,"BACKUP_ROOT","backups"))/"os_backups"

def _norm_member(name):
    """归档成员名归一：Windows 的 tar.exe 产出 `./x`（反斜杠也可能出现），
    Linux 走 --transform 产出 `files/x`。先归一再做安全检查/清单记录。"""
    p=str(name or "").replace("\\","/")
    while p.startswith("./"):
        p=p[2:]
    return p

def _safe_rel(name):
    raw=_norm_member(name)
    p=Path(raw)
    if p.is_absolute() or ".." in p.parts or raw.startswith(("./","../")):
        raise ValueError("归档包含不安全路径: "+str(name))
    return raw

def _sha(path):
    h=hashlib.sha256()
    with open(path,"rb") as f:
        for b in iter(lambda:f.read(1024*1024),b""): h.update(b)
    return h.hexdigest()

def init_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS os_backup_records(
      id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT NOT NULL, source_root TEXT NOT NULL,
      archive_path TEXT NOT NULL, status TEXT NOT NULL, size_bytes INTEGER DEFAULT 0,
      file_count INTEGER DEFAULT 0, checksum TEXT DEFAULT '', created_at TEXT NOT NULL,
      finished_at TEXT DEFAULT '', message TEXT DEFAULT '', manifest_json TEXT DEFAULT '')""")
    for col,typ in (("started_at","TEXT DEFAULT ''"),("duration_sec","REAL DEFAULT 0"),
                    ("kind","TEXT DEFAULT 'backup'"),("progress_files","INTEGER DEFAULT 0"),
                    ("progress_bytes","INTEGER DEFAULT 0"),("target_root","TEXT DEFAULT ''"),
                    ("error_detail","TEXT DEFAULT ''"),("host_key","TEXT DEFAULT ''"),
                    ("platform","TEXT DEFAULT ''"),
                    # 2026-12-02：本次操作的操作日志文件 + 心跳（判定僵尸 running）
                    ("log_path","TEXT DEFAULT ''"),("heartbeat_at","INTEGER DEFAULT 0")):
        try: conn.execute("ALTER TABLE os_backup_records ADD COLUMN %s %s"%(col,typ))
        except Exception: pass
    conn.execute("CREATE INDEX IF NOT EXISTS idx_os_backup_time ON os_backup_records(created_at)")


def sweep_stale_running(reason="服务重启，执行线程已不存在"):
    """把僵尸停在 ``running`` 的 OS 备份/恢复记录与块级作业修正为 failed。

    背景（真机）：整机块级备份要跑几十分钟到数小时，用户中途重启服务或进程
    被 OOM/升级杀掉后，记录会永远显示「执行中 · 已处理 0 个文件」，前端每 3 秒
    轮询也等不到终态——看起来就是"卡死没反应"。启动时清一次是唯一可靠的
    判据：本进程刚起来，历史上不可能还有真实在跑的备份。
    """
    out = {"records": 0, "block_jobs": 0}
    try:
        rows = db.query("SELECT id FROM os_backup_records WHERE status='running'") or []
        if rows:
            db.execute("UPDATE os_backup_records SET status='failed',finished_at=?,"
                       "message=?,error_detail=? WHERE status='running'",
                       (db.now_iso(), ("任务被中断：" + reason)[:300], reason))
            out["records"] = len(rows)
    except Exception as exc:                # noqa: BLE001
        db.get_logger("os_backup").warning("[os] 僵尸记录清理失败: %s", exc)
    try:
        from core import block_backup as _bb
        _bb._ensure_table()
        rows = db.query("SELECT id FROM block_jobs WHERE status='running'") or []
        if rows:
            db.execute("UPDATE block_jobs SET status='failed',finished_at=?,"
                       "message=? WHERE status='running'",
                       (db.now_iso(), ("块级作业被中断：" + reason)[:300]))
            out["block_jobs"] = len(rows)
    except Exception as exc:                # noqa: BLE001
        db.get_logger("os_backup").warning("[os] 僵尸块级作业清理失败: %s", exc)
    return out

# ------------------------- 系统 / 引导 / 分区元数据采集 -------------------------
# 依据整机恢复的业界骨架（ReaR / Clonezilla / Veeam BMR 的共同做法），
# 备份除文件外还必须留存：分区表与磁盘布局、引导信息、fstab/initramfs，
# 否则换机或换盘恢复时无法重建分区与引导，只能靠人工回忆。

_METADATA_CMDS=(
    ("uname","uname -a"),
    ("lsblk","lsblk -e7 -J -o NAME,KNAME,TYPE,SIZE,FSTYPE,MOUNTPOINTS,UUID,PARTUUID,MODEL,SERIAL 2>/dev/null || lsblk -o NAME,KNAME,TYPE,SIZE,FSTYPE,UUID,PARTUUID,MODEL,SERIAL 2>/dev/null || lsblk 2>/dev/null"),
    ("blkid","blkid"),
    ("fstab","cat /etc/fstab 2>/dev/null"),
    ("crypttab","cat /etc/crypttab 2>/dev/null"),
    ("boot_mode","if [ -d /sys/firmware/efi ]; then echo UEFI; else echo BIOS; fi"),
    ("root_source","findmnt -no SOURCE / 2>/dev/null"),
    ("mounts","findmnt -rno TARGET,SOURCE,FSTYPE 2>/dev/null | head -40"),
    ("mdstat","cat /proc/mdstat 2>/dev/null"),
    ("lvm","{ pvs --noheadings -o pv_name,vg_name,pv_size 2>/dev/null; vgs --noheadings -o vg_name,vg_size,vg_free 2>/dev/null; lvs --noheadings -o lv_name,vg_name,lv_size 2>/dev/null; } | head -60"),
    ("grub_files","ls -1 /boot/grub2 /boot/grub 2>/dev/null | head -50"),
    ("grub_entries","grep -m8 -E '^(menuentry|linux|initrd)' /boot/grub2/grub.cfg /boot/grub/grub.cfg 2>/dev/null | head -24"),
    ("efi","ls -1 /boot/efi/EFI 2>/dev/null | head -20"),
    ("initramfs","ls -1 /boot/initramfs-*.img /boot/initrd* /boot/vmlinuz-* 2>/dev/null | head -30"),
    ("boot_files","ls -1 /boot 2>/dev/null | head -300"),
    ("bootloader_tools","{ command -v grub2-install; command -v grub-install; command -v dracut; command -v update-initramfs; } 2>/dev/null | head -10"),
    ("bootloader_version","grub2-install --version 2>/dev/null | head -1; grub-install --version 2>/dev/null | head -1"),
)

def _root_disk_of(src,run):
    """由根设备推导根磁盘：dm/raid slaves -> lsblk PKNAME -> 去分区后缀启发式。"""
    base=src.split("/")[-1]
    try:
        real=(run("readlink -f %s 2>/dev/null"%src) or "").strip()
        if real and not real.startswith("unavailable") and "/" in real:
            base=real.split("/")[-1]
    except Exception:
        pass
    try:
        out=(run("ls -1 /sys/class/block/%s/slaves/ 2>/dev/null | head -1"%base) or "").strip()
        if out and not out.startswith("unavailable"):
            slave="/dev/"+out.splitlines()[0].strip()
            try:
                pk=(run("lsblk -no PKNAME %s 2>/dev/null | head -1"%slave) or "").strip()
            except Exception:
                pk=""
            if pk and not pk.startswith("unavailable"): return "/dev/"+pk
            return slave
    except Exception:
        pass
    try:
        pk=(run("lsblk -no PKNAME %s 2>/dev/null | head -1"%src) or "").strip()
        if pk and not pk.startswith("unavailable"): return "/dev/"+pk
    except Exception:
        pass
    m=re.match(r"^(nvme\d+n\d+|mmcblk\d+|sd[a-z]+|vd[a-z]+|xvd[a-z]+|hd[a-z]+)(?:\d+p?\d+)?$",base)
    return "/dev/"+m.group(1) if m else ""

def _collect_metadata(run):
    """统一采集整机恢复所需的元数据；run(cmd,timeout) -> 文本。"""
    meta={}
    for key,cmd in _METADATA_CMDS:
        try: meta[key]=run(cmd)
        except Exception as exc: meta[key]="unavailable: "+str(exc)
    src=(meta.get("root_source") or "").strip()
    src=src.splitlines()[0] if src else ""
    disk=""
    if src and not src.startswith("unavailable"):
        try: disk=_root_disk_of(src,run)
        except Exception: disk=""
    meta["root_disk"]=disk or "unavailable"
    if disk:
        try:
            meta["partition_table"]=run("sgdisk -p %s 2>/dev/null || parted -s %s unit s print 2>/dev/null || fdisk -l %s 2>/dev/null"%(disk,disk,disk))
        except Exception as exc:
            meta["partition_table"]="unavailable: "+str(exc)
    else:
        meta["partition_table"]="unavailable"
    return meta

def _local_run(cmd,timeout=20):
    try:
        return subprocess.run(["/bin/bash", "-c", cmd],shell=False,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=timeout).stdout[-200000:]
    except Exception as exc:
        return "unavailable: "+str(exc)

def _system_metadata():
    return _collect_metadata(_local_run)

def _platform_excludes(source,excludes):
    """本机备份必须排除平台自身的产物与元数据库，避免归档自包含（递归膨胀）。

    只排除位于备份源之下的路径；备份源本身若就是平台目录则直接拒绝。
    """
    excluded={str(Path(x).resolve()) for x in (excludes or [])}
    try: src=Path(source).resolve()
    except OSError: src=Path(source)
    candidates=[]
    for getter in (lambda: getattr(config,"BACKUP_ROOT","backups"),
                   lambda: getattr(config,"META_DB_PATH","instance/meta.db")):
        try:
            val=getter()
            candidates.append(Path(val).resolve().parent if Path(val).name.endswith(".db") else Path(val).resolve())
        except Exception:
            pass
    for p in candidates:
        rp=str(p)
        if rp==str(src):
            raise ValueError("备份源就是平台自身目录（%s），会形成自包含归档，请改选系统目录"%rp)
        if str(src) in Path(rp).parents:
            excluded.add(rp)
    excluded.add(str(_root().resolve()))
    return excluded

def _manifest_files(source,excludes):
    source=source.resolve(); excluded={str(Path(x).resolve()) for x in excludes}
    for base,dirs,files in os.walk(source):
        basep=Path(base)
        keep=[]
        for d in dirs:
            try: rp=str((basep/d).resolve())
            except OSError: continue
            if rp in excluded or d in (".cache","__pycache__"): continue
            keep.append(d)
        dirs[:]=keep
        for name in files:
            p=basep/name
            try:
                if p.is_symlink() or not p.is_file(): continue
                rel=str(p.relative_to(source)).replace(os.sep,"/")
                yield p,rel
            except (OSError,ValueError): continue

class _HashReader:
    """边写归档边算 SHA256，避免为每个文件再读一遍盘（整机备份 IO 减半）。"""
    def __init__(self,fh,hasher): self._fh=fh; self._h=hasher
    def read(self,n=-1):
        b=self._fh.read(n)
        if b: self._h.update(b)
        return b

def create_backup(source_root,label="",excludes=None,progress_cb=None,record_id=None):
    source=Path(source_root).expanduser().resolve()
    if not source.is_dir(): raise ValueError("操作系统备份源目录不存在: "+str(source))
    excludes=_merged_excludes(excludes)
    excluded=_platform_excludes(source,excludes)
    # Excludes are interpreted relative to / for root backups and relative to source otherwise.
    root=_root();root.mkdir(parents=True,exist_ok=True)
    stamp=db.now_iso().replace(":","").replace("+","_")
    started_at=db.now_iso();started_ts=time.time()
    fd,tmp=tempfile.mkstemp(prefix=".os-",suffix=".tar.gz",dir=root);os.close(fd)
    files=[];total=0
    try:
        with tarfile.open(tmp,"w:gz") as tf:
            for path,rel in _manifest_files(source,excluded):
                info=tf.gettarinfo(str(path),arcname="files/"+_safe_rel(rel))
                hasher=hashlib.sha256()
                with open(path,"rb") as f:
                    tf.addfile(info,_HashReader(f,hasher))
                size=info.size;total+=size
                files.append({"path":rel,"size_bytes":size,"sha256":hasher.hexdigest()})
                if len(files)>_MAX_MEMBERS: raise ValueError("文件数量超过安全上限")
                if progress_cb and len(files)%_PROGRESS_EVERY==0:
                    try: progress_cb(len(files),total)
                    except Exception: pass
            manifest={"format":"aidbm-os-v2","scope":"full_system","source_root":str(source),"file_count":len(files),
                      "total_bytes":total,"created_at":db.now_iso(),"files":files,"system_metadata":_system_metadata()}
            raw=json.dumps(manifest,ensure_ascii=False,sort_keys=True).encode()
            info=tarfile.TarInfo("manifest.json");info.size=len(raw);tf.addfile(info,__import__("io").BytesIO(raw))
        checksum=_sha(tmp)
        safe_label=re.sub(r"[^A-Za-z0-9_.-]+","_",label.strip() or "os").strip("._") or "os"
        name=safe_label+"_"+stamp+".tar.gz"
        dest=root/name;os.replace(tmp,dest)
        finished_at=db.now_iso();duration=round(time.time()-started_ts,3)
        payload=(str(dest),dest.stat().st_size,len(files),checksum,manifest["created_at"],started_at,finished_at,duration,
                 "操作系统备份完成",json.dumps(manifest,ensure_ascii=False))
        if record_id:
            db.execute("UPDATE os_backup_records SET status='success',archive_path=?,size_bytes=?,file_count=?,checksum=?,created_at=?,started_at=?,finished_at=?,duration_sec=?,message=?,manifest_json=?,progress_files=?,progress_bytes=?,platform='linux' WHERE id=?",
                       payload+(len(files),total,record_id))
            rid=record_id
        else:
            rid=db.execute("INSERT INTO os_backup_records(label,source_root,archive_path,status,size_bytes,file_count,checksum,created_at,started_at,finished_at,duration_sec,message,manifest_json,kind,progress_files,progress_bytes,platform) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (label.strip() or "os",str(source),str(dest),"success",dest.stat().st_size,len(files),checksum,manifest["created_at"],started_at,finished_at,duration,"操作系统备份完成",json.dumps(manifest,ensure_ascii=False),"backup",len(files),total,"linux"))
        return {"id":rid,"status":"success","archive_path":str(dest),"checksum":checksum,"file_count":len(files),"size_bytes":dest.stat().st_size,"manifest":manifest}
    except Exception as exc:
        try: os.unlink(tmp)
        except OSError: pass
        finished_at=db.now_iso();duration=round(time.time()-started_ts,3)
        if record_id:
            db.execute("UPDATE os_backup_records SET status='failed',finished_at=?,duration_sec=?,message=?,error_detail=? WHERE id=?",
                       (finished_at,duration,"操作系统备份失败",str(exc)[:500],record_id))
        else:
            db.execute("INSERT INTO os_backup_records(label,source_root,archive_path,status,created_at,started_at,finished_at,duration_sec,message,kind) VALUES(?,?,?,?,?,?,?,?,?,?)",
              (label.strip() or "os",str(source),"","failed",finished_at,started_at,finished_at,duration,str(exc)[:500],"backup"))
        raise

def _member_rel(name):
    """归档成员名 → 相对路径。

    兼容三种前缀（2026-12-04 全系统适配）：
    * ``files/x``：GNU tar 通道用 --transform 统一加的前缀；
    * ``./x``：远端 tar / POSIX pax / 系统 tar 的原生形态（无 --transform）；
    * ``x``：本机归档。
    """
    n=_norm_member(name)
    if n.startswith("files/"):
        n=n[6:]
    return n

def _load_archive(path,manifest=None):
    path=Path(path).resolve()
    if not path.is_file(): raise ValueError("操作系统备份归档不存在")
    with tarfile.open(path,"r:*") as tf:
        members=tf.getmembers()
        if len(members)>_MAX_MEMBERS: raise ValueError("归档成员超过安全上限")
        for m in members: _safe_rel(m.name)
        has_manifest=any(m.name=="manifest.json" for m in members)
    if manifest is None:
        if not has_manifest:
            # 远端 tar/pax 通道的归档里没有 manifest.json（平台侧清单存在备份记录里），
            # 按归档路径反查记录，避免"从记录点恢复"时被误判为清单缺失。
            rec=find_by_archive(str(path))
            if rec:
                try: manifest=json.loads(rec.get("manifest_json") or "{}")
                except Exception: manifest=None
            if not manifest:
                raise ValueError("归档缺少 manifest.json，且记录中无可用清单")
        else:
            with tarfile.open(path,"r:*") as tf:
                manifest=json.loads(tf.extractfile("manifest.json").read().decode("utf-8"))
    if manifest.get("format") not in ("aidbm-os-v1","aidbm-os-v2"): raise ValueError("不支持的操作系统备份格式")
    return path,manifest

def _block_job_id(archive_path):
    """``block://job/12`` → 12（块级作业不是单个 tar 文件）。"""
    sp = str(archive_path or "").strip()
    if not sp.startswith("block://job/"):
        return 0
    try:
        return int(sp.rsplit("/", 1)[-1])
    except ValueError:
        return 0


def restore_win_to_linux(archive_path,target_root,host=None,opts=None,
                         progress_cb=None):
    """Windows 备份集 → Linux 目标（跨 OS 迁移，信创场景）。

    - 本机目标：直接按 win2linux 规则映射解包；
    - 远端目标（纳管 Linux 主机）：先在本机映射解包到暂存 → 打包推送 →
      目标机解包（避免在目标机还要装 tar/处理编码差异）。
    真实回报：改名的数量、跳过项、路径映射样例。
    """
    from core import win2linux

    target=str(target_root or "").strip()
    if not target:
        raise ValueError("恢复目标目录不能为空")
    if not os.path.isfile(archive_path):
        raise ValueError("归档不存在：%s"%archive_path)
    if not host:
        res=win2linux.extract_cross_os(archive_path,target,opts=opts,
                                       progress=progress_cb)
        if not res.get("ok"):
            raise RuntimeError(res.get("message") or "跨 OS 解包失败")
        return {"status":"success","archive":archive_path,"target_root":target,
                "engine":"win2linux","file_count":int(res["files"]),
                "total_bytes":int(res["bytes"]),"renamed":int(res["renamed"]),
                "skipped":int(res["skipped"]),"platform":"windows→linux",
                "mappings":res.get("mappings") or [],
                "message":res.get("message") or ""}
    # 远端 Linux：本机映射 → tar → 推送 → 解包
    import shutil as _sh
    import tarfile as _tf
    import tempfile as _tfp

    from core import remote_dump
    stage_home=_tfp.mkdtemp(prefix=".win2linux_",dir=os.path.dirname(archive_path) or ".")
    try:
        res=win2linux.extract_cross_os(archive_path,stage_home,opts=opts,
                                       progress=progress_cb)
        if not res.get("ok"):
            raise RuntimeError(res.get("message") or "跨 OS 解包失败")
        pkg=stage_home+".tar.gz"
        with _tf.open(pkg,"w:gz") as tar:
            tar.add(stage_home,arcname=".")
        hi=dict(host or {})
        if not hi.get("host_key"):
            hi["host_key"]="%s@%s:%s"%(hi.get("username") or "root",
                                       hi.get("hostname") or hi.get("host") or "",
                                       int(hi.get("port") or 22))
        client=remote_dump._connect(hi)
        try:
            _up_stage,_up_warn=remote_dump.prepare_stage(
                client,{"id":0}, "win2linux",
                label="跨 OS 迁移上传",
                need_bytes=os.path.getsize(pkg)*3)
            # 上传包与迁移包同大小（GB 级）：不写客户机 /tmp
            up="%s/aidbm_win2linux_%d.tar.gz"%(
                _up_stage.rstrip("/"),int(time.time()))
            remote_dump.sftp_put_resumable(client,pkg,up,label="跨 OS 迁移上传")
            from core.engines.file import _ssh_exec_pipe
            cmd="mkdir -p %s && tar xzf %s -C %s && find %s -type f | wc -l"%(
                shlex.quote(target),shlex.quote(up),shlex.quote(target),
                shlex.quote(target))
            out,err,rc=_ssh_exec_pipe(client,cmd,timeout=7200)
            txt=(out.decode("utf-8","replace") if isinstance(out,bytes) else str(out or ""))
            try:
                _ssh_exec_pipe(client,"rm -f "+shlex.quote(up),timeout=60)
            except Exception:  # noqa: BLE001
                pass
            if rc!=0:
                raise RuntimeError("目标机解包失败(rc=%s)：%s"%(rc,txt[-300:]))
            return {"status":"success","archive":archive_path,
                    "target_root":target,"engine":"win2linux(remote)",
                    "file_count":int(res["files"]),
                    "total_bytes":int(res["bytes"]),
                    "renamed":int(res["renamed"]),
                    "skipped":int(res["skipped"]),
                    "platform":"windows→linux",
                    "mappings":res.get("mappings") or [],
                    "message":("Windows 备份已迁移到 Linux 主机 %s 的 %s：%d 个文件"
                               %(hi.get("host_key"),target,int(res["files"])))}
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
    finally:
        _sh.rmtree(stage_home,ignore_errors=True)
        try:
            os.unlink(stage_home+".tar.gz")
        except OSError:
            pass


def _restore_remote_block_job(job, stream_members, target_root, host, archive_path):
    """远端流式块级作业的恢复：重组 tar → 目标机解包（目标机零安装，用自带 tar）。"""
    from core import block_backup as _bb
    tmpdir = tempfile.mkdtemp(prefix=".block-stream-restore-")
    files = 0
    total = 0
    try:
        for m in stream_members:
            tar_path = os.path.join(tmpdir, "stream.tar")
            _bb.materialize_member(m, tar_path, store_root=job.get("store_root") or "")
            res = restore_to_linux_remote(tar_path, target_root, host)
            files += int(res.get("file_count") or 0)
            total += int(res.get("total_bytes") or 0)
            try:
                os.unlink(tar_path)
            except OSError:
                pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return {"status": "success", "archive": archive_path,
            "target_root": str(target_root), "engine": "cdc-block-stream",
            "file_count": files, "total_bytes": total,
            "checks": [], "message": "块级流式恢复完成：%d 个文件" % files}


def restore_backup(archive_path,target_root,dry_run=True,confirm=False,progress_cb=None,manifest=None,host=None):
    # 块级作业：按清单逐成员恢复，sha256 逐块校验（不是解 tar）
    job_id = _block_job_id(archive_path)
    if job_id:
        from core import block_backup as _bb
        if dry_run:
            job = _bb.get_job(job_id) or {}
            members = job.get("members") or []
            return {"status": "planned", "archive": archive_path,
                    "target_root": str(target_root),
                    "file_count": len(members),
                    "total_bytes": int(job.get("total_bytes") or 0),
                    "engine": "cdc-block",
                    "members": [{"path": m.get("rel"),
                                 "size_bytes": m.get("size"),
                                 "sha256": m.get("sha256")} for m in members]}
        if not confirm:
            raise ValueError("实际恢复必须显式 confirm=true")
        job = _bb.get_job(job_id) or {}
        stream_members = [m for m in (job.get("members") or [])
                          if m.get("mode") == "stream"]
        if stream_members and host:
            # 远端流式块级作业：平台重组 tar → 推到目标机用自带 tar 解包
            return _restore_remote_block_job(job, stream_members, str(target_root),
                                             host, archive_path)
        res = _bb.restore(job_id, target_root=str(target_root), verify=True)
        if not res.get("ok"):
            raise RuntimeError(res.get("message") or "块级恢复失败")
        return {"status": "success", "archive": archive_path,
                "target_root": str(target_root), "engine": "cdc-block",
                "file_count": int(res.get("restored") or 0),
                "total_bytes": sum(int(f.get("bytes") or 0)
                                   for f in (res.get("files") or [])),
                "checks": [{"path": f.get("rel"), "status": "passed",
                            "size_bytes": f.get("bytes")} for f in res.get("files") or []],
                "message": res.get("message")}

    path,manifest=_load_archive(archive_path,manifest)
    target=Path(target_root).expanduser().resolve()
    if not dry_run and not confirm: raise ValueError("实际恢复必须显式 confirm=true")
    checks=[];seen=set()
    with tarfile.open(path,"r:*") as tf:
        by={_member_rel(m.name):m for m in tf.getmembers()}
        for item in manifest.get("files",[]):
            rel=_safe_rel(item["path"])
            m=by.get(rel)
            if not m: checks.append({"path":rel,"status":"failed","detail":"归档成员缺失"});continue
            if m.size!=int(item.get("size_bytes") or 0): checks.append({"path":rel,"status":"failed","detail":"大小不一致"});continue
            checks.append({"path":rel,"status":"passed","size_bytes":int(item.get("size_bytes") or 0)})
            seen.add(rel)
            if progress_cb and len(checks)%_PROGRESS_EVERY==0:
                try: progress_cb(len(checks),sum(int(c.get("size_bytes") or 0) for c in checks))
                except Exception: pass
    if any(c["status"]=="failed" for c in checks): raise ValueError("归档完整性校验失败")
    if dry_run: return {"status":"planned","target_root":str(target),"file_count":len(checks),"checks":checks}
    target.mkdir(parents=True,exist_ok=True)
    stage=Path(tempfile.mkdtemp(prefix=".os-restore-",dir=target.parent))
    try:
        with tarfile.open(path,"r:*") as tf:
            for m in tf.getmembers():
                rel=_member_rel(m.name).strip("/")
                # "." 是 tar 的根目录成员本身（./ 形态），不是可还原文件；
                # 不跳过会让 stage/"." 的 resolve 等于 stage 本身，被越界检查拦下。
                if not rel or rel in (".", "manifest.json"): continue
                rel=_safe_rel(rel);out=(stage/rel).resolve()
                if not str(out).startswith(str(stage)+os.sep): raise ValueError("恢复路径越界")
                out.parent.mkdir(parents=True,exist_ok=True)
                if m.isdir():
                    out.mkdir(parents=True,exist_ok=True)
                    continue
                if not m.isfile():
                    # 符号链接等特殊成员不还原内容（目标常指向 /proc 等伪文件系统，
                    # 重建可能产生越权链接），仅保留路径占位
                    continue
                try:
                    src=tf.extractfile(m)
                except KeyError:
                    # 硬链接成员的目标不在归档内（多见 /proc 伪文件系统），内容由完整成员提供
                    continue
                if src:
                    with open(out,"wb") as f: shutil.copyfileobj(src,f)
                os.chmod(out,m.mode & 0o7777)
        for item in manifest.get("files",[]):
            actual=stage/item["path"]
            if _sha(actual)!=item["sha256"]: raise ValueError("恢复后校验失败: "+item["path"])
        for item in manifest.get("files",[]):
            src=stage/item["path"];dst=target/item["path"];dst.parent.mkdir(parents=True,exist_ok=True);os.replace(src,dst)
        shutil.rmtree(stage,ignore_errors=True)
        return {"status":"success","target_root":str(target),"file_count":len(checks),"checks":checks}
    except Exception:
        shutil.rmtree(stage,ignore_errors=True);raise

OS_RECORD_COLS = ("id,kind,label,source_root,archive_path,status,size_bytes,"
                  "file_count,checksum,created_at,started_at,finished_at,"
                  "duration_sec,message,target_root,error_detail,progress_files,"
                  "progress_bytes,host_key,platform,log_path,heartbeat_at")


def list_records(limit=100):
    return db.query("SELECT %s FROM os_backup_records ORDER BY id DESC LIMIT ?"
                    % OS_RECORD_COLS, (max(1, min(500, int(limit))),))


def get_record(record_id):
    return db.query_one("SELECT %s,manifest_json FROM os_backup_records WHERE id=?"
                        % OS_RECORD_COLS, (int(record_id),))

def delete_record(record_id, purge=False, force=False):
    """删除一条操作系统备份/恢复记录（用户反馈：记录列表没有删除按钮）。

    ``purge=False``（默认）：只删台账记录，**不动归档文件**（审计/取证需要）。
    ``purge=True``：同时删除该记录对应的归档文件或块级作业台账。
    ``force=True``：连 running 记录一起删（进程被杀留下的僵尸行，无法再更新）。
    删除归档前做路径护栏：只允许删 ``BACKUP_ROOT`` 下、平台自己生成的产物，
    绝不因为一条脏记录去删用户磁盘上的任意路径。
    """
    rec = get_record(record_id)
    if not rec:
        raise ValueError("记录不存在: %s" % record_id)
    if str(rec.get("status") or "") == "running" and not force:
        raise ValueError("记录正在执行中，请等结束后再删除；"
                         "如果是进程中断留下的僵尸行，可勾选「强制删除」")
    archive = str(rec.get("archive_path") or "")
    removed = {"record": int(record_id), "archive": "", "block_job": 0}
    if purge:
        job_id = _block_job_id(archive)
        if job_id:
            try:
                from core import block_backup as _bb
                _bb.delete_job(int(job_id), force=True)
                removed["block_job"] = int(job_id)
            except Exception:              # noqa: BLE001
                try:
                    db.execute("DELETE FROM block_jobs WHERE id=?", (int(job_id),))
                    removed["block_job"] = int(job_id)
                except Exception:          # noqa: BLE001
                    pass
        elif archive and os.path.isfile(archive):
            root = os.path.abspath(str(getattr(config, "BACKUP_ROOT", "") or ""))
            target = os.path.abspath(archive)
            name = os.path.basename(target).lower()
            if root and target.startswith(root + os.sep) and \
                    ("aidbm" in name or name.endswith((".tar", ".tar.gz", ".tgz"))):
                os.unlink(target)
                removed["archive"] = target
            else:
                raise ValueError(
                    "拒绝删除归档：%s 不在平台备份目录内或不是平台自动生成的产物"
                    % archive)
    db.execute("DELETE FROM os_backup_records WHERE id=?", (int(record_id),))
    db.add_log("WARNING", "os_backup",
               "删除操作系统备份记录 %s（%s）：%s"
               % (record_id, rec.get("label"),
                  "已同时清理归档/块级作业" if purge else "仅删除台账，归档保留"),
               detail="archive=%s" % archive)
    return removed


_ARCHIVE_SELECT = ("SELECT id,kind,label,source_root,archive_path,status,manifest_json "
                   "FROM os_backup_records ")


def find_by_archive(archive_path):
    """按归档路径反查记录（远程归档不含 manifest.json，清单保存在记录里）。

    2026-12-04：不能只做一次字符串相等——备份根目录常是符号链接或挂载点
    （本机 backups → /opt/backup-platform/backups），`Path.resolve()` 之后的
    路径与入库时的路径不同，会导致"从记录点恢复"被误判成清单缺失。
    这里依次尝试：原样 → resolve 后 → 按文件名（文件名含 uuid，全局唯一）。
    """
    p = str(archive_path or "").strip()
    if not p:
        return None
    for cand in (p, _resolved_str(p)):
        if not cand:
            continue
        rec = db.query_one(_ARCHIVE_SELECT + "WHERE archive_path=? ORDER BY id DESC LIMIT 1",
                           (cand,))
        if rec:
            return rec
    name = os.path.basename(p)
    if not name:
        return None
    return db.query_one(
        _ARCHIVE_SELECT + "WHERE archive_path LIKE ? ORDER BY id DESC LIMIT 1",
        ("%/" + name,))


def _resolved_str(path):
    try:
        return str(Path(path).resolve())
    except Exception:                       # noqa: BLE001
        return ""

def record_manifest(archive_path):
    """取归档对应的清单（优先记录中保存的清单，其次归档内 manifest.json）。"""
    rec=find_by_archive(archive_path)
    if rec and rec.get("manifest_json"):
        try:
            man=json.loads(rec["manifest_json"])
            if isinstance(man,dict) and man.get("files") is not None: return man
        except Exception:
            pass
    return None

def _archive_manifest(path):
    """平台侧扫描归档生成清单（Linux 远端/ Windows 远端共用）。

    Linux 通道的成员是 `files/x`（tar --transform），Windows 的 tar.exe 没有
    等价 transform，成员是 `./x`；统一用 _norm_member 归一后再记 path，
    这样清单与恢复口径一致，不因来源平台不同而不同。
    """
    files=[];total=0
    with tarfile.open(path,"r:*") as tf:
        all_members=[m for m in tf.getmembers() if m.isfile()]
        # 只有平台自带格式（成员带 files/ 前缀）才在根上放 manifest.json；
        # Windows 远端归档没有它，所以不能无条件丢弃同名成员（可能是用户文件）。
        own_format=any(_norm_member(m.name).startswith("files/") for m in all_members)
        members=[]
        for m in all_members:
            rel=_norm_member(m.name)
            if rel.startswith("files/"): rel=rel[len("files/"):]
            if not rel: continue
            if own_format and rel.lower()=="manifest.json": continue
            members.append((m,rel))
        # 同一路径可能出现多次（受归档器递归语义影响，或同名成员覆盖写）：
        # tar 语义是"后者覆盖前者"，清单必须去重，否则恢复阶段会重复 move 同一个
        # 暂存文件而报 FileNotFoundError。
        seen={}
        for m,rel in members:
            seen[rel]=m
        for rel,m in seen.items():
            rel=_safe_rel(rel);src=tf.extractfile(m);h=hashlib.sha256()
            while src:
                block=src.read(1024*1024)
                if not block: break
                h.update(block)
            files.append({"path":rel,"size_bytes":m.size,"sha256":h.hexdigest()});total+=m.size
    return {"format":"aidbm-os-v1","source_root":"","file_count":len(files),
            "total_bytes":total,"created_at":db.now_iso(),"files":files}

def _remote_metadata(host):
    """采集远端主机的系统/引导/磁盘布局元数据（整机保护必需，不装任何 agent）。"""
    from core import remote_dump
    def _run(cmd,timeout=25):
        try:
            r=remote_dump.remote_exec_capture(host,cmd,timeout=timeout)
            return (r.get("stdout") or r.get("stderr") or "").strip()
        except Exception as exc:
            return "unavailable: "+str(exc)
    return _collect_metadata(_run)

# ------------------------- 远端 tar 多实现兼容（2026-11-26 修复） -------------------------
# 现场教训：远端 tar 不全是 GNU tar——bsdtar(libarchive) 的 --exclude 按完整成员名
# 匹配，--exclude=proc 不匹配 ./proc，伪文件系统整棵进归档（报 fstatxattr /
# Permission denied / Cannot allocate memory，甚至读阻塞到 SSH 超时 0 B）；
# 且 --hard-dereference / --checkpoint 是 GNU 独有，bsdtar 直接报 unrecognized
# option。故按实现组装命令、排除规则双形态、选项解析失败自动降级。

_OPT_ERR_MARKERS=("unrecognized","unknown option","invalid option",
                  "illegal option","ambiguous option")

# 平台指纹缓存（同一次进程内不重复探测；host_key 变化即重新探测）
_PLATFORM_CACHE = {}


def _probe_platform(host=None, refresh=False):
    """识别目标系统与可用归档器（一次 SSH 往返，进程内缓存）。

    2026-12-04：此前只探测 `tar --version`，于是 AIX / Solaris / HP-UX 上
    「tar 存在但不认 GNU 选项」被当成可用的 tar，整趟备份在选项报错处失败。
    现在统一交给 core.osplat：family / 发行版 / 归档器 / 元数据能力一起判定。
    """
    key = str((host or {}).get("host_key") or (host or {}).get("hostname")
              or (host or {}).get("host") or "local")
    if not refresh and key in _PLATFORM_CACHE:
        return _PLATFORM_CACHE[key]
    from core import osplat
    if host and _host_is_windows(host):
        fp = {"family": "windows", "family_label": "Windows", "distro": "windows",
              "distro_label": "Windows", "version": "", "kernel": "", "arch": "",
              "archiver": "bsdtar", "archivers_available": ["bsdtar"],
              "archive_format": "tar", "metadata_supported": True,
              "notes": ["Windows 走系统自带 tar.exe（bsdtar）"]}
    else:
        fp = osplat.detect(host)
    fp["host_key"] = key
    _PLATFORM_CACHE[key] = fp
    return fp


def _legacy_tar_flavor(host):
    """兼容兜底：只问一句 `tar --version`（探测脚本无回显时用）。"""
    from core import remote_dump
    try:
        r=remote_dump.remote_exec_capture(host,"tar --version 2>&1 | head -1",timeout=30)
        out=((r.get("stdout") or "")+(r.get("stderr") or "")).strip().lower()
        if "gnu tar" in out: return "gnu"
        if "libarchive" in out or "bsdtar" in out: return "bsdtar"
        if "busybox" in out: return "busybox"
    except Exception:
        pass
    return "unknown"


def _probe_tar_flavor(host):
    """返回打包用的归档器：gnu / bsdtar / busybox / pax / generic / cpio / none。"""
    fp = _probe_platform(host)
    flavor = str(fp.get("archiver") or "")
    if flavor in ("none", "", "unknown") and str(fp.get("family") or "") == "unknown":
        # 系统探测脚本没回显（受限 shell / 极简系统）：退回单条 tar --version，
        # 至少还能区分 GNU / bsdtar / busybox，不至于一律按 unknown 处理。
        legacy = _legacy_tar_flavor(host)
        if legacy != "unknown":
            return legacy
    return "unknown" if flavor in ("none", "") else flavor


def detect_host(host=None, refresh=False):
    """对外：识别目标系统（页面「检测目标系统」按钮用）。"""
    fp = dict(_probe_platform(host, refresh=refresh))
    fp["archiver_label"] = {
        "gnu": "GNU tar（支持 --exclude / xattrs / 增量心跳）",
        "bsdtar": "bsdtar / libarchive",
        "busybox": "BusyBox tar（精简实现）",
        "pax": "POSIX pax（AIX / Solaris / HP-UX 通用）",
        "generic": "通用 tar（仅 POSIX 选项，排除由 find/grep 表达）",
        "cpio": "cpio（newc，平台侧无法生成文件清单，仅兜底）",
        "none": "无可用归档器",
    }.get(fp.get("archiver"), str(fp.get("archiver") or ""))
    return fp

def _build_remote_tar_args(remote,source,source_is_file,excludes,flavor,transform=True):
    """构造远端 tar 参数。

    - 选项全部前置（POSIX 语义）：bsdtar/BusyBox 对 -C 之后穿插选项的解析
      与 GNU 不一致，统一前置消除差异；
    - 排除规则双形态：X（GNU 剥 ./ 前缀逐分量匹配）+ ./X（bsdtar/BusyBox
      按完整成员名匹配），两种实现都能排除伪文件系统；
    - 心跳：GNU 用 --checkpoint 定期 echo 到 stderr，bsdtar 用 --progress
      ——stderr 输出刷新 SSH 空闲计时，支持"卡死快速判定"而非干等总超时。
    - 2026-12-04：新增 pax / cpio / generic 三类通道（AIX / Solaris / HP-UX
      以及裁剪系统）。这三类没有 --exclude / --transform，排除规则改由
      `find -xdev -print | grep -Ev` 表达（POSIX 语义），归档仍是 tar 家族
      格式（pax -x ustar / tar -cf），平台侧可正常解析与校验。
    """
    if str(flavor) in ("pax","cpio","generic"):
        import shlex as _sh
        from core import osplat
        plan=osplat.plan_stream_script(str(flavor),source,source_is_file,excludes)
        script=plan["script"]
        if str(remote)!="-":
            script="( "+script+" ) > "+_sh.quote(str(remote))
        return ["sh","-c",script]
    args=["tar"]
    if flavor=="gnu":
        args+=["--numeric-owner","--xattrs","--acls","--hard-dereference",
               "--checkpoint=2000","--checkpoint-action=echo=os-hb"]
    elif flavor=="bsdtar":
        args+=["--numeric-owner","--xattrs","--acls","-L","--progress"]
    else:
        args+=["--numeric-owner"]
    # remote="-" → 输出到 stdout（流式直采）；此时必须是**未压缩**裸 tar，
    # 否则无法从中间 tail 续传（压缩交给去重池按块做）
    args += ["-cf", "-"] if str(remote) == "-" else ["-czf", remote]
    for item in excludes:
        raw=str(item).strip()
        if raw.startswith("/"): raw=raw[1:]
        if not raw: continue
        args.append("--exclude="+raw)
        args.append("--exclude=./"+raw)
    if source_is_file:
        parent,entry=os.path.dirname(source) or "/",os.path.basename(source)
        if transform:
            args+=["--transform=s,^,files/,","-C",parent,entry]
        else:
            args+=["-C",parent,entry]
    else:
        if transform:
            args+=["--transform=s,^\\./,files/,","-C",source,"."]
        else:
            args+=["-C",source,"."]
    return args

def _exec_remote_tar(host,args,timeout):
    """执行远端 tar；仅当「选项解析失败」时降级剥离可选选项重试。

    选项错误是命令秒退（归档未生成），降级重试零数据损失；数据类错误
    （读不了文件等）一律如实返回不重试。返回 (result, notes)。
    """
    import shlex
    from core import remote_dump
    notes=[]
    chain=[args]
    no_hb=[a for a in args if not (a.startswith("--checkpoint") or a=="--progress")]
    if no_hb!=args: chain.append(no_hb)
    no_xa=[a for a in no_hb if a not in ("--xattrs","--acls")]
    if no_xa!=no_hb: chain.append(no_xa)
    result=None
    for i,cand in enumerate(chain):
        command=" ".join(shlex.quote(x) for x in cand)
        # 有心跳（checkpoint/progress）时启用空闲判死：10 分钟无任何输出≈卡死
        # （如读阻塞在网络挂载/FIFO）；无心跳时只靠总超时兜底，避免误杀慢打包。
        idle=600 if (any(a.startswith("--checkpoint") or a=="--progress" for a in cand)) else 0
        result=remote_dump.remote_exec_capture(host,command,timeout=timeout,idle_timeout=idle)
        if result.get("returncode")==0:
            return result,notes
        err=(result.get("stderr") or "")+(result.get("stdout") or "")
        if any(m in err.lower() for m in _OPT_ERR_MARKERS) and i+1<len(chain):
            notes.append("远端 tar 不支持部分选项，已自动降级（第 %d 轮）"%(i+1))
            continue
        break
    return result,notes

def _register_archive(path,label,source_root,manifest=None,record_id=None,host_key="",platform=""):
    started_at=db.now_iso();started_ts=time.time()
    path=Path(path);manifest=manifest or _archive_manifest(path)
    manifest["source_root"]=str(source_root);checksum=_sha(path)
    plat=str(platform or manifest.get("platform") or ("windows" if host_key else "")) or ""
    finished_at=db.now_iso();duration=round(time.time()-started_ts,3)
    if record_id:
        rid=record_id
        db.execute("UPDATE os_backup_records SET archive_path=?,status=?,size_bytes=?,file_count=?,checksum=?,created_at=?,started_at=?,finished_at=?,duration_sec=?,message=?,manifest_json=?,progress_files=?,progress_bytes=?,host_key=?,platform=? WHERE id=?",
          (str(path),"success",path.stat().st_size,manifest["file_count"],checksum,manifest["created_at"],started_at,finished_at,duration,"远程操作系统备份完成",json.dumps(manifest,ensure_ascii=False),manifest["file_count"],manifest["total_bytes"],str(host_key or ""),plat,record_id))
    else:
        rid=db.execute("INSERT INTO os_backup_records(label,source_root,archive_path,status,size_bytes,file_count,checksum,created_at,started_at,finished_at,duration_sec,message,manifest_json,kind,progress_files,progress_bytes,host_key,platform) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (label or "os",str(source_root),str(path),"success",path.stat().st_size,manifest["file_count"],checksum,manifest["created_at"],started_at,finished_at,duration,"远程操作系统备份完成",json.dumps(manifest,ensure_ascii=False),"backup",manifest["file_count"],manifest["total_bytes"],str(host_key or ""),plat))
    return {"id":rid,"status":"success","archive_path":str(path),"checksum":checksum,
            "file_count":manifest["file_count"],"size_bytes":path.stat().st_size,"manifest":manifest}

def create_remote_backup(host,source_root,label="",excludes=None,progress_cb=None,record_id=None):
    """Create a tar on a managed Linux host and pull it with resumable SFTP.
    No package or agent is installed on the target."""
    import shlex,uuid
    from core import remote_dump
    host=dict(host or {});source=str(source_root or "").strip()
    if not source or not source.startswith("/"): raise ValueError("远程源路径必须是绝对路径")
    # 2026-11-27 流式直采：远端 tar 直接出 stdout，平台边收边写（可同时切块入池）。
    # 旧实现先在客户机 /tmp 落完整 tar.gz 再 SFTP 拉回——大目录会把被保护主机
    # 磁盘打满，正是用户反馈的痛点。
    from core.engines.file import _ssh_exec_pipe_to_file
    from core import stream_pool as _sp, stream_resume as _sres
    name="aidbm-os-"+uuid.uuid4().hex+".tar"
    local_root=_root();local_root.mkdir(parents=True,exist_ok=True);local=local_root/name
    probe=remote_dump.remote_exec_capture(host,"test -f "+shlex.quote(source)+" && echo FILE || echo DIR",timeout=30)
    source_is_file=(probe.get("returncode")==0 and probe.get("stdout","").strip()=="FILE")
    # 目录模式：成员 "." 配 transform 把 "./xxx" 改写成 "files/xxx"，与清单口径一致。
    flavor=_probe_tar_flavor(host)
    if flavor=="none":
        raise ValueError(
            "目标机没有可用的归档器（tar / pax / cpio 均不可用），无法做文件级备份；"
            "请安装 tar 或 pax 后重试，或改用块级模式")
    if flavor=="cpio":
        # cpio(newc) 不是 tar 格式，平台侧无法解析成员生成清单/校验，故明确拒绝，
        # 避免产出一个"备份成功但无法校验、恢复方式也不一样"的归档。
        raise ValueError(
            "目标机只有 cpio（没有 tar / pax）：特殊恢复要求归档可被平台侧解析与校验，"
            "cpio 暂不支持；请在目标机安装 pax 或 tar 后重试")
    if flavor=="unknown":
        flavor="gnu"   # 探测失败（无回显）：按 GNU tar 尝试，失败会如实报 rc
    args=_build_remote_tar_args("-",source,source_is_file,_merged_excludes(excludes),flavor)
    cmd=" ".join(shlex.quote(a) for a in args)
    task_stub={"id":record_id or 0,"name":(label or source)[:40],"db_type":"os"}
    fp=_sres.source_fingerprint([host.get("host_key") or "",source,cmd])
    st=_sres.load(task_stub,"full",fp)
    tee,_pname=_sp.pool_tee_for_task(task_stub,{"stream_to_pool":1},local.name)
    offset=0
    if tee is not None and st and tee.snap_id:
        try:
            _live=tee.backend._repo().load_partial(tee.snap_id) or {}
            offset=int(_live.get("total") or st.get("offset") or 0)
        except Exception:
            offset=int(st.get("offset") or 0)
    client=remote_dump._connect(host)
    # 整机备份不该被固定时长砍掉：总时长默认不限（0），靠"数据停滞"判死。
    # 现场（2026-12-03）：写死 7200s → 已收 7.9GB 仍在正常打包却被判超时失败。
    _tmo=int(getattr(config,"OS_BACKUP_TIMEOUT_SEC",0) or 0)
    _idle=int(getattr(config,"OS_BACKUP_IDLE_TIMEOUT_SEC",900) or 0)

    def _report(written,speed,elapsed):
        """把"已收多少/多快"回写记录——大备份过程中页面能看到在动。"""
        if record_id:
            try:
                db.execute(
                    "UPDATE os_backup_records SET progress_bytes=?,heartbeat_at=?,message=? WHERE id=?",
                    (int(written),int(time.time()),
                     "远程归档中：已收 %s（%.1f MB/s，耗时 %.0fs）"%(
                         db.human_size(written),speed,elapsed),
                     record_id))
            except Exception:
                pass
        # 调用方自己的进度回调（如 API 层的任务进度上报）必须继续收到通知
        if callable(progress_cb):
            try:
                progress_cb(written,speed,elapsed)
            except Exception:
                pass

    def _save_resume():
        if tee is None or not tee.snap_id:
            return
        try:
            _p=tee.backend._repo().load_partial(tee.snap_id) or {}
            _off=int(_p.get("total") or 0)
            if _off>0:
                _sres.save(task_stub,"full",snap_id=tee.snap_id,offset=_off,
                           object_key=tee.object_key,fingerprint=fp)
        except Exception:
            pass

    try:
        r=_ssh_exec_pipe_to_file(client,cmd,str(local),timeout=_tmo,resume=False,
                                 tee_writer=tee,idle_timeout=_idle,
                                 append_from=(offset if (st and offset) else None),
                                 label=label or source,progress_cb=_report,
                                 progress_every=20.0)
        rc=int(r.get("rc") or 0)
        err="\n".join(l for l in str(r.get("err") or "").splitlines() if "os-hb" not in l)
        if rc!=0:
            _save_resume()
            if tee is not None:
                try: tee.abort()
                except Exception: pass
            msg="远程 OS 归档失败: "+(err[-800:] or ("tar rc=%s"%rc))
            low=msg.lower()
            if ("超时" in msg) or ("timeout" in low) or ("空闲" in msg):
                msg+=("；命令长时间无输出/超时的常见原因：备份源含阻塞文件（网络挂载、"
                      "FIFO、设备节点）或数据量超出预期，请检查目标机挂载点、"
                      "缩小保护范围后重试（/proc /sys /dev /run 等伪文件系统已强制排除）")
            raise ValueError(msg)
        if int(r.get("written") or 0)<=0: raise ValueError("远程 OS 归档为空")
        if tee is not None:
            snap=tee.finish()
            _sres.clear(task_stub,"full")
            # 续传是"两段流拼一个快照"，必须校验拼接结果与本地产物一致
            if st and local.is_file():
                _tmp=str(local)+".resume-verify"
                try:
                    tee.backend._repo().materialize(snap["id"],_tmp)
                    if db.sha256_file(_tmp)!=db.sha256_file(str(local)):
                        raise ValueError("OS 归档断点续传校验失败，已作废（下次整趟重传）")
                finally:
                    try:
                        if os.path.exists(_tmp): os.unlink(_tmp)
                    except Exception: pass
        if record_id:
            db.execute("UPDATE os_backup_records SET message=?,progress_bytes=? WHERE id=?",
                       ("远程 OS 流式归档完成，正在生成清单",int(local.stat().st_size),record_id))
        manifest=_archive_manifest(local)
        fp=_probe_platform(host)
        manifest["system_metadata"]=_remote_metadata(host)
        manifest["scope"]="full_system" if source=="/" else "directory"
        # 2026-12-04：把「这是哪个系统、用哪个归档器打的」随归档一起留存，
        # 恢复端据此选解包器（cpio/ustar 与 tar 不同），也便于事后核对覆盖矩阵。
        fam=fp.get("family") or "linux"
        manifest["platform"]=fam
        manifest["platform_fingerprint"]={
            k:fp.get(k) for k in ("family","family_label","distro","distro_label",
                                  "version","kernel","arch","archiver",
                                  "archive_format","archivers_available",
                                  "metadata_supported","notes")}
        manifest["archiver"]=fp.get("archiver")
        manifest["archive_format"]=fp.get("archive_format")
        if not fp.get("metadata_supported"):
            manifest["metadata_note"]=(
                "本平台的分区表/引导/LVM 元数据采集尚未适配（当前仅 Linux/Windows 完整），"
                "整机换盘恢复需人工确认引导方式")
        return _register_archive(local,label or source,source,
                                 manifest=manifest,record_id=record_id,platform=fam,
                                 host_key=host.get("host_key") or host.get("hostname") or "")
    except BaseException as exc:
        _save_resume()
        if tee is not None:
            try: tee.abort()
            except Exception: pass
        text=str(exc); low=text.lower()
        if ("超时" in text) or ("timeout" in low) or ("空闲" in text):
            # 超时/停滞要走可执行提示：已收多少、能不能续、下一步查什么
            raise ValueError(text+
                "；本次已收的数据已保存断点，**重试会从断点继续**（源路径与备份命令不变即可）。"
                "如果重试仍长时间无进展，请检查目标机是否有阻塞源（网络挂载/FIFO/设备节点）"
                "或数据量过大：可改用「块级」模式、缩小保护范围"
                "（/proc /sys /dev /run /tmp 等已强制排除）") from exc
        raise
    finally:
        try: client.close()
        except Exception: pass

# ------------------------- 远端整机「块级」备份（SSH / Agent 通道） -------------------------
def create_remote_block_backup(host,source_root,label="",excludes=None,record_id=None,
                               progress_cb=None):
    """在纳管主机上做**块级**整机备份：远端 tar 出 stdout → 平台边收边切块入库。

    与 tar 通道的差别：产物不是一个大归档文件，而是内容寻址的块（同一目录
    第二次备份未变化的字节零新增块）。被保护主机上不落任何临时产物，
    平台也不留整份副本——大目录/整机备份不会把任何一端的磁盘打满。

    通道：SSH 或 Agent（都是 ``remote_dump._connect`` 解析，客户端零安装）。
    """
    import shlex
    from core import remote_dump, block_backup
    from core.engines.file import _ssh_exec_pipe_to_file
    from core.stream_pool import StreamBridge
    host=dict(host or {});source=str(source_root or "").strip()
    if not source.startswith("/"):
        raise ValueError("远程块级备份的源必须是绝对路径（例如 /）")
    probe=remote_dump.remote_exec_capture(
        host,"test -f "+shlex.quote(source)+" && echo FILE || echo DIR",timeout=30)
    source_is_file=(probe.get("returncode")==0 and
                    (probe.get("stdout") or "").strip()=="FILE")
    flavor=_probe_tar_flavor(host)
    if flavor=="none":
        raise ValueError("目标机没有可用的归档器（tar / pax / cpio 均不可用），无法做块级备份")
    if flavor=="cpio":
        raise ValueError("目标机只有 cpio：块级恢复依赖 tar 家族归档，请先安装 tar 或 pax")
    if flavor=="unknown":
        flavor="gnu"
    # 不带 --transform：成员保持 "./xxx"，恢复时直接解包到目标目录即可
    args=_build_remote_tar_args("-",source,source_is_file,
                               _merged_excludes(excludes),flavor,transform=False)
    cmd=" ".join(shlex.quote(a) for a in args)
    hk=str(host.get("host_key") or host.get("hostname") or "")
    member_name=(os.path.basename(source.rstrip("/")) or "rootfs")+".tar"
    bridge=StreamBridge()
    box={}
    def _consume():
        try:
            # 整机/大目录是"一次大流"，用固定块跑得完：纯 Python CDC 约 5MB/s
            # （几十 GB 要十几小时），固定块实测可达百 MB/s。需要极致去重率
            # （内容频繁平移）时设 OS_BLOCK_CHUNK_ALGO=cdc。
            box["res"]=block_backup.run_stream(
                "os",bridge,name=member_name,source=source,host_key=hk,
                chunk_opts={"chunk_algo": getattr(config,"OS_BLOCK_CHUNK_ALGO","fixed")},
                progress_cb=progress_cb)
        except BaseException as exc:       # noqa: BLE001
            box["exc"]=exc
        finally:
            bridge.close()
    th=threading.Thread(target=_consume,daemon=True,name="block-stream-%s"%(record_id or 0))
    th.start()
    client=remote_dump._connect(host)
    _tmo=int(getattr(config,"OS_BACKUP_TIMEOUT_SEC",0) or 0)
    _idle=int(getattr(config,"OS_BACKUP_IDLE_TIMEOUT_SEC",900) or 0)
    try:
        r=_ssh_exec_pipe_to_file(client,cmd,None,timeout=_tmo,resume=False,
                                 tee_writer=bridge,label=label or source,
                                 idle_timeout=_idle)
    except BaseException as exc:
        if hasattr(bridge,"abort"):
            bridge.abort(exc)
        try: th.join(timeout=30)
        except Exception: pass
        text=str(exc); low=text.lower()
        if ("超时" in text) or ("timeout" in low) or ("空闲" in text):
            raise ValueError(text+
                "；块级模式不保留断点（字节流已切块入库），重试需整趟重跑。"
                "若长时间无进展，请检查目标机阻塞源（网络挂载/FIFO/设备节点）"
                "或缩小保护范围（/proc /sys /dev /run /tmp 已强制排除）") from exc
        raise
    finally:
        try: client.close()
        except Exception: pass
    rc=int(r.get("rc") or 0)
    err="\n".join(l for l in str(r.get("err") or "").splitlines() if "os-hb" not in l)
    if rc!=0:
        fail=RuntimeError("远程块级归档失败: "+(err[-800:] or ("tar rc=%s"%rc)))
        if hasattr(bridge,"abort"):
            bridge.abort(fail)
        try: th.join(timeout=30)
        except Exception: pass
        msg=str(fail)
        if ("超时" in msg) or ("timeout" in msg.lower()) or ("空闲" in msg):
            msg+=("；命令长时间无输出/超时的常见原因：备份源含阻塞文件（网络挂载、"
                  "FIFO、设备节点），/proc /sys /dev /run 等伪文件系统已强制排除，"
                  "请检查目标机挂载点或缩小保护范围后重试")
        raise ValueError(msg)
    bridge.close()
    th.join()
    if box.get("exc"):
        raise box["exc"]
    res=box.get("res") or {}
    if int(res.get("total_bytes") or 0)<=0:
        raise ValueError("远程块级归档为空（远端未输出任何数据）")
    return res

# ----------------- 远端 Windows（OpenSSH + 系统自带 tar.exe） -----------------
# 现场形态：Windows 主机纳管成功，但 OS 备份报
#   「远程 OS 归档失败: 'bash' ...」（GBK 乱码）
# 根因不是 SSH 通道不行，而是命令按 Linux 组装：`bash -lc` 在 cmd.exe 上
# 根本不存在。Windows 侧没有 bash/sha256sum/tar --transform，但有系统自带
# 组件：OpenSSH Server + bsdtar（Win10 1803+/Server 2019+ 的
# C:\Windows\System32\tar.exe）。本通道按 cmd 语义组装命令、按 Windows 路径
# 校验源、按 GBK 兜底解码报错——客户端仍然零安装。

# 默认排除：分页/休眠文件、回收站、卷影信息等「必然不值得备份且经常被占用」
# 的对象。bsdtar 的 --exclude 按路径分量匹配，写裸名即可命中任意层级。
_WIN_DEFAULT_EXCLUDES=("System Volume Information","$Recycle.Bin","pagefile.sys",
                       "hiberfil.sys","swapfile.sys","DumpStack.log.tmp",
                       "$WinREAgent","config.msi","swapfile.sys")

_WIN_PATH_RE=re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")

def _host_is_windows(host,source=None):
    """主机是否 Windows。

    判定顺序：显式 os_type → 备份源路径形态（`D:\\` / UNC 只可能是 Windows）
    → ssh_hosts 表里的 os_type。
    第二条很关键：「其他机器」直连模式下用户只填 IP/账号，没有 os_type；
    若按 Linux 处理会立刻报「备份源必须是绝对路径」，等于没修。
    """
    h=host or {}
    ost=str(h.get("os_type") or "").strip().lower()
    if ost=="windows":
        return True
    if ost=="linux":
        return False
    if source and _WIN_PATH_RE.match(str(source).strip()):
        return True
    hk=str(h.get("host_key") or "")
    if not hk:
        return False
    try:
        row=db.query_one("SELECT os_type FROM ssh_hosts WHERE host_key=? LIMIT 1",(hk,))
        return bool(row) and str(row["os_type"] or "").strip().lower()=="windows"
    except Exception:
        return False

def _win_exec(host,cmd,timeout=60):
    """Windows 主机上执行一条 cmd 命令（文本输出，UTF-8 代码页）。"""
    from core import remote_dump
    return remote_dump.remote_exec_capture(host,cmd,timeout=timeout,windows_utf8=True)

def _win_quote(path):
    return '"%s"'%str(path or "").replace('"','')

def _win_source(path):
    """Windows 源路径：允许 D:\\dir、D:/dir、\\\\host\\share；不接受相对路径。"""
    raw=str(path or "").strip()
    if not raw:
        raise ValueError("Windows 备份源不能为空，请填盘符路径，如 C:\\ 或 D:\\data")
    if not _WIN_PATH_RE.match(raw):
        raise ValueError("Windows 备份源必须是盘符绝对路径（如 C:\\ 或 D:\\data）或 UNC 路径，"
                         "当前填写: %s"%raw)
    return raw.replace("/","\\")

def _win_tar_dir(path):
    """给 tar -C 用的目录写法：以反斜杠结尾时补 `.`。

    `-C "C:\\"` 会被 MSVCRT 引号解析当成转义的 `"`（参数变成 `C:"`），
    加 `.` 变成 `C:\\.` 既等价又不以反斜杠结尾。
    """
    p=path.replace("/","\\")
    return p+"." if p.endswith("\\") else p

def _probe_windows_tar(host):
    """探测 Windows 内置 tar.exe：返回 (ok, 版本或失败原因)。"""
    r=_win_exec(host,"tar.exe --version",timeout=40)
    out=((r.get("stdout") or "")+(r.get("stderr") or "")).strip()
    if r.get("returncode")==0 and out:
        return True,out.splitlines()[0][:120]
    if r.get("returncode")==0:
        return False,"远端 tar.exe 无版本输出"
    return False,("Windows 主机未检测到内置 tar.exe（Windows 10 1803+ / Server 2019+ 自带）。"
                  "当前版本系统请升级系统组件，或改用「文件备份」通道。原始输出: %s"
                  %(out[-300:] or "无输出"))

def _windows_metadata(host):
    """采集 Windows 整机恢复需要的元数据（系统版本/卷/磁盘/引导）。"""
    def _run(cmd,timeout=60):
        try:
            r=_win_exec(host,cmd,timeout=timeout)
            return ((r.get("stdout") or "")+(r.get("stderr") or "")).strip()
        except Exception as exc:
            return "unavailable: "+str(exc)
    ps='powershell -NoProfile -Command "'
    meta={
        "os":_run(ps+'Get-CimInstance Win32_OperatingSystem | Select-Object Caption,Version,BuildNumber,OSArchitecture | Format-List | Out-String"'),
        "computer":_run(ps+'Get-CimInstance Win32_ComputerSystem | Select-Object Manufacturer,Model,Domain,TotalPhysicalMemory | Format-List | Out-String"'),
        "volumes":_run(ps+'Get-Volume | Select-Object DriveLetter,FileSystemLabel,FileSystem,DriveType,@{n=\'SizeGB\';e={[math]::Round($_.Size/1GB,1)}},@{n=\'FreeGB\';e={[math]::Round($_.SizeRemaining/1GB,1)}} | Format-Table -AutoSize | Out-String"'),
        "disks":_run(ps+'Get-Disk | Select-Object Number,FriendlyName,PartitionStyle,BusType,@{n=\'SizeGB\';e={[math]::Round($_.Size/1GB,1)}} | Format-Table -AutoSize | Out-String"'),
        "boot":_run("bcdedit /enum {current}"),
        # PowerShell 命令整体包在 cmd 的双引号里：内层只能用单引号，
        # 用双引号会被外层引号吃掉（实测报 "You must provide a value expression"）。
        "services":_run(ps+"(Get-Service | Where-Object {$_.StartType -eq 'Automatic'} | "
                           "Select-Object -ExpandProperty Name) -join ','"),
        "drivers":_run("driverquery /FO CSV"),
        "ipconfig":_run("ipconfig /all"),
        "hotfix":_run(ps+'Get-HotFix | Select-Object HotFixID,InstalledOn | Sort-Object InstalledOn -Descending | Select-Object -First 30 | Format-Table | Out-String'),
    }
    meta["platform"]="windows"
    return meta

def create_windows_backup(host,source_root,label="",excludes=None,progress_cb=None,record_id=None):
    """Windows 主机操作系统级备份（零客户端安装）。

    通道：系统自带 OpenSSH Server 执行系统自带 tar.exe，`-cf -` 直接出
    stdout，平台 `_ssh_exec_pipe_to_file` 边收边落盘（客户机不落临时大文件）。
    """
    import uuid
    from core import remote_dump
    from core.engines.file import _ssh_exec_pipe_to_file
    from core import stream_pool as _sp

    src=_win_source(source_root)
    # 「其他机器」直连模式下 host 没有 os_type；下游 remote_exec_capture 靠它
    # 决定用 cmd 还是 bash -lc，必须在这里补齐，否则又退回 bash 报错。
    host=dict(host or {});host["os_type"]="windows"
    ok,ver=_probe_windows_tar(host)
    if not ok:
        raise ValueError(ver)

    # 源存在性/类型：cmd 的 if exist 对目录用通配 `<p>\*` 判定更可靠
    probe=_win_exec(
        host,'if exist %s\\* (echo DIR) else (if exist %s (echo FILE) else (echo MISS))'
        %(_win_quote(src.rstrip("\\") or src),_win_quote(src)),timeout=40)
    kind=(probe.get("stdout") or "").strip().splitlines()
    kind=kind[0].strip() if kind else ""
    if kind=="MISS":
        raise ValueError("Windows 备份源不存在或当前账号无权访问: %s"%src)

    name="aidbm-os-win-"+uuid.uuid4().hex+".tar"
    local_root=_root();local_root.mkdir(parents=True,exist_ok=True);local=local_root/name

    ex=list(_WIN_DEFAULT_EXCLUDES)
    for item in (excludes or []):
        raw=str(item).strip().replace("/","\\")
        if raw and raw not in ex:
            ex.append(raw)
    if kind=="FILE":
        parent=src.rsplit("\\",1)[0] or src
        if parent.endswith(":"):      # 单文件位于盘根：D:\a.txt → -C D:\
            parent+="\\"
        tar_dir,tar_entry=parent,src.split("\\")[-1]
    else:
        tar_dir,tar_entry=src,"."     # 目录：-C <src> . → 成员 ./x（相对源根）
    args=["tar.exe","-cf","-"]
    for item in ex:
        args+=["--exclude",item]
    args+=["-C",_win_tar_dir(tar_dir),tar_entry]
    cmd=" ".join(_win_quote(a) if (" " in a or "\\" in a) else a for a in args)

    task_stub={"id":record_id or 0,"name":(label or src)[:40],"db_type":"os"}
    tee,_pname=_sp.pool_tee_for_task(task_stub,{"stream_to_pool":1},local.name)
    client=remote_dump._connect(host)
    # Windows 整机同样不能被固定 2 小时砍掉（与 Linux/块级口径保持一致）
    _tmo=int(getattr(config,"OS_BACKUP_TIMEOUT_SEC",0) or 0)
    _idle=int(getattr(config,"OS_BACKUP_IDLE_TIMEOUT_SEC",900) or 0)
    try:
        r=_ssh_exec_pipe_to_file(client,cmd,str(local),timeout=_tmo,resume=False,
                                 idle_timeout=_idle,tee_writer=tee,label=label or src)
        rc=int(r.get("rc") or 0)
        err="\n".join(l for l in str(r.get("err") or "").splitlines() if "os-hb" not in l)
        if rc!=0:
            if tee is not None:
                try: tee.abort()
                except Exception: pass
            raise ValueError("远程 OS 归档失败（Windows tar.exe rc=%s）: %s"%(rc,err[-800:] or "无输出"))
        if int(r.get("written") or 0)<=0:
            raise ValueError("远程 OS 归档为空（Windows tar.exe 未输出任何字节）")
        if tee is not None:
            try: tee.finish()
            except Exception: pass
        if record_id:
            db.execute("UPDATE os_backup_records SET message=?,progress_bytes=? WHERE id=?",
                       ("Windows 归档完成（%s），正在生成清单"%ver,int(local.stat().st_size),record_id))
        manifest=_archive_manifest(local)
        manifest["system_metadata"]=_windows_metadata(host)
        manifest["platform"]="windows"
        manifest["archive_member_prefix"]="./"
        manifest["scope"]="full_system" if re.match(r"^[A-Za-z]:\\\.?$",src) else "directory"
        manifest["tooling"]=ver
        return _register_archive(local,label or src,src,manifest=manifest,
                                 record_id=record_id,platform="windows",
                                 host_key=host.get("host_key") or host.get("hostname") or "")
    except BaseException:
        if tee is not None:
            try: tee.abort()
            except Exception: pass
        raise
    finally:
        try: client.close()
        except Exception: pass

def restore_to_linux_remote(archive_path, target_root, host):
    """把操作系统归档还原到**远端 Linux 主机**的目录（目标机零安装）。

    2026-11-29 170/171 真机暴露的缺陷：此前 `start_restore` 只对 Windows
    目标走远端解包，Linux 目标一律在**平台侧**解包，但记录里仍写着目标
    主机 host_key、状态还报 success —— 用户以为恢复到 171，实际数据落在
    平台本机。这里补齐远端分支，并在返回里如实标注解包位置。
    """
    import uuid
    from core import remote_dump
    from core.engines.file import _ssh_exec_pipe

    path = Path(archive_path)
    if not path.is_file():
        raise ValueError("操作系统备份归档不存在: %s" % archive_path)
    target = str(target_root or "").strip()
    if not target.startswith("/"):
        raise ValueError("Linux 恢复目标必须是绝对路径：%s" % target_root)
    if not host:
        raise ValueError("缺少目标主机")
    with tarfile.open(str(path), "r:*") as tf:
        members = [m for m in tf.getmembers() if m.isfile()]
        if not members:
            raise ValueError("归档内没有任何文件成员")
        for m in members[:2000]:
            rel = _norm_member(m.name)
            if rel.startswith("files/"):
                rel = rel[len("files/"):]
            if rel:
                _safe_rel(rel)
        file_count = len(members)
        total = sum(m.size for m in members)

    cli = remote_dump._connect(host)
    remote_tar = ""
    try:
        stage, _warn = remote_dump.prepare_stage(
            cli, {"ssh_host_key": host.get("host_key") or ""},
            label="Linux 操作系统恢复包",
            need_bytes=int(path.stat().st_size * 1.2))
        remote_tar = "%s/aidbm_os_restore_%s.tar" % (
            stage, uuid.uuid4().hex[:8])
        remote_dump.sftp_put_resumable(cli, str(path), remote_tar,
                                       label="操作系统恢复包推送")
        # 2026-12-04：按归档格式选解包器（pax/ustar 属 tar 家族；cpio newc 必须 cpio）。
        # 旧实现一律 tar xzf/xf，在只有 pax/cpio 的目标机（AIX/Solaris/HP-UX）必失败。
        from core import osplat as _osplat
        fmt = "tar"
        try:
            _man = _archive_manifest(path)
            fmt = str(_man.get("archive_format") or "tar")
        except Exception:                      # noqa: BLE001 - 老归档无 manifest 时按 tar
            fmt = "tar"
        _plan = _osplat.extract_script(fmt, remote_tar, target)
        cmd = (_plan["script"] + " && cd %s && echo FILES=$(find . -type f | wc -l) && "
               "B=$(find . -type f -printf '%%s\\n' 2>/dev/null | "
               "awk '{s+=$1} END{printf \"%%d\", s+0}'); "
               "if [ \"$B\" = \"0\" ]; then "
               "B=$(du -sk . 2>/dev/null | awk '{printf \"%%d\", $1*1024}'); fi; "
               "echo BYTES=$B" % shlex.quote(target))
        out, err, rc = _ssh_exec_pipe(
            cli, remote_dump._wrap_login(cmd), timeout=7200)
        text = (out.decode("utf-8", "replace") if isinstance(out, bytes)
                else str(out or ""))
        if rc != 0:
            raise RuntimeError("目标机解包失败 rc=%s: %s" % (
                rc, (err.decode("utf-8", "replace") if isinstance(err, bytes)
                     else str(err or ""))[:300]))
        got_files = got_bytes = 0
        for line in text.splitlines():
            if line.startswith("FILES="):
                got_files = int(line[6:] or 0)
            elif line.startswith("BYTES="):
                got_bytes = int(line[6:] or 0)
        if got_files != file_count:
            raise RuntimeError(
                "目标机文件数校验不一致：清单 %d / 目标机 %d"
                % (file_count, got_files))
        return {"status": "success", "archive": str(path),
                "target_root": target, "engine": "linux-remote",
                "file_count": got_files, "total_bytes": got_bytes or total,
                "message": "已推送到目标机并由目标机自带 tar 解包（%s）"
                           % (host.get("host_key") or host.get("hostname"))}
    finally:
        try:
            if remote_tar:
                _ssh_exec_pipe(cli, remote_dump._wrap_login(
                    "rm -f " + shlex.quote(remote_tar)), timeout=120)
        except Exception:
            pass
        try:
            cli.close()
        except Exception:
            pass


def restore_to_windows(archive_path,target_root,host,overwrite=True):
    """把 Windows 归档还原到目标机的 Windows 目录（tar.exe -x）。

    平台侧先校验归档结构（tar 可解析、成员名安全），再 SFTP 推到目标机
    临时目录解包——目标机只用到系统自带 tar.exe，不装任何东西。
    """
    import uuid
    from core import remote_dump
    path=Path(archive_path)
    if not path.is_file(): raise ValueError("操作系统备份归档不存在: %s"%archive_path)
    target=_win_source(target_root)
    host=dict(host or {});host["os_type"]="windows"
    ok,ver=_probe_windows_tar(host)
    if not ok:
        raise ValueError(ver)
    with tarfile.open(str(path),"r:*") as tf:
        members=[m for m in tf.getmembers() if m.isfile()]
        if not members: raise ValueError("归档内没有任何文件成员")
        for m in members[:2000]:
            rel=_norm_member(m.name)
            if rel.startswith("files/"): rel=rel[len("files/"):]
            if not rel: continue
            _safe_rel(rel)   # 越界/绝对路径直接拒绝
        file_count=len(members);total=sum(m.size for m in members)

    # 恢复包不再落 C:/Windows/Temp（系统盘 + 系统临时目录）：走 Windows 任务
    # 暂存目录 %ProgramData%\AIDBM\stage（可被 backup_stage_dir 覆盖），并在
    # 上传前按该盘可用空间预检，避免推到一半 ENOSPC。
    _cl=remote_dump._connect(host)
    try:
        _stage,_warn=remote_dump.prepare_stage_win(
            _cl,{"ssh_host_key":host.get("host_key") or host.get("hostname") or ""},
            label="Windows 操作系统恢复包",
            need_bytes=int(path.stat().st_size*1.2))
    finally:
        try: _cl.close()
        except Exception: pass
    remote_tar="%s/aidbm_os_restore_%s.tar"%(_stage,uuid.uuid4().hex[:8])
    rc_win=remote_tar.replace("/","\\")
    remote_dump.sftp_put(host,str(path),remote_tar)
    try:
        cmds=[
            'if not exist %s mkdir %s'%(_win_quote(target),_win_quote(target)),
            # tar.exe 无 overwrite 开关参数：同名文件直接覆盖（overwrite=False 时
            # 由调用方先确认目标为空目录）
            'tar.exe -xf %s -C %s'%(_win_quote(rc_win),_win_quote(_win_tar_dir(target))),
        ]
        for c in cmds:
            r=_win_exec(host,c,timeout=7200)
            if r.get("returncode")!=0:
                out=((r.get("stdout") or "")+(r.get("stderr") or "")).strip()
                raise ValueError("Windows 恢复失败（%s）: %s"
                                 %(c.split(" ")[0],out[-600:] or "无输出"))
    finally:
        try:
            _win_exec(host,'del /f /q %s'%_win_quote(rc_win),timeout=60)
        except Exception:
            pass
    return {"status":"success","target_root":target,"file_count":file_count,
            "total_bytes":total,"platform":"windows","tooling":ver,
            "overwritten":bool(overwrite)}

# ------------------------- 异步作业（长任务不占用 HTTP 请求） -------------------------

def _progress_writer(record_id,message=None):
    def _cb(files,total):
        try:
            if message:
                db.execute("UPDATE os_backup_records SET progress_files=?,progress_bytes=?,message=?,heartbeat_at=? WHERE id=?",
                           (files,total,message,int(time.time()),record_id))
            else:
                db.execute("UPDATE os_backup_records SET progress_files=?,progress_bytes=?,heartbeat_at=? WHERE id=?",
                           (files,total,int(time.time()),record_id))
        except Exception:
            pass
    return _cb


def _start_heartbeat(record_id, stop_evt, interval=30):
    """后台心跳：每 interval 秒刷新 heartbeat_at。

    用途：进程被 OOM/重启杀掉后，running 记录不再有心跳，列表接口据此把它
    修正为 failed 并给出原因——否则用户只能看到「执行中 · 0 个文件」永远转圈。
    """
    def _beat():
        while not stop_evt.wait(interval):
            try:
                db.execute("UPDATE os_backup_records SET heartbeat_at=? WHERE id=? "
                           "AND status='running'",(int(time.time()),int(record_id)))
            except Exception:               # noqa: BLE001
                pass
    th=threading.Thread(target=_beat,daemon=True,name="os-hb-%s"%record_id)
    th.start()
    return th


def reap_stale_running(timeout_sec=300):
    """心跳过期的 running 记录 → failed（带可执行原因）。返回修正条数。"""
    cutoff=int(time.time())-max(60,int(timeout_sec))
    n=0
    try:
        rows=db.query("SELECT id FROM os_backup_records WHERE status='running' "
                      "AND heartbeat_at>0 AND heartbeat_at<?",(cutoff,)) or []
    except Exception:                       # noqa: BLE001
        return 0
    mins=max(1,int(timeout_sec/60))
    for r in rows:
        msg=("任务已中断：超过 %d 分钟没有进度心跳（执行线程被杀/服务重启/OOM）。"
             "可删除该记录后重跑；如需查看当时的执行细节，点该行的「日志」。"%mins)
        try:
            db.execute("UPDATE os_backup_records SET status='failed',finished_at=?,"
                       "message=?,error_detail=? WHERE id=?",
                       (db.now_iso(),msg[:300],msg,int(r["id"])))
            db.add_log("ERROR","os_backup",msg,record_id=int(r["id"]))
            n+=1
        except Exception:                   # noqa: BLE001
            pass
    try:
        from core import block_backup as _bb
        _bb.reap_stale_running(timeout_sec=max(timeout_sec,900))
    except Exception:                       # noqa: BLE001
        pass
    return n

def _slog(level,message,record_id=None,detail="",log_path=""):
    """操作系统备份/恢复的系统日志。

    2026-11-27 现场缺陷：OS 备份失败只写 os_backup_records，system_logs 里
    一条都没有——用户在日志中心完全看不到操作系统/虚拟机备份的失败原因，
    只能回列表页看一行被截断的 500 字。这里统一补 INFO/ERROR 两类事件。
    """
    try:
        db.add_log(level,"os_backup",str(message)[:1000],record_id=record_id,
                   detail=str(detail or "")[:4000],log_path=str(log_path or ""))
    except Exception:
        pass

def start_block_backup(source_root="/", label="", excludes=None, host=None,
                       record_id=None):
    """整机/分区**块级**备份（本机直连，或纳管主机走 SSH/Agent 通道）。

    与 tar 的差别：目录走文件级块化、块设备（/dev/sdX、/dev/loopX）直读字节流，
    增量只写变化块，恢复可按清单精确重建并逐成员校验。

    远端：被保护主机上不落产物（远端 tar 直接输出到平台），平台边收边切块，
    整机几十 GB 也不会把任一端磁盘打满。
    """
    from core import block_plugins as _bp
    src = str(source_root or "/").strip() or "/"
    if not src.startswith("/"):
        raise ValueError("块级整机备份源必须是绝对路径（如 / 或 /dev/sda）")
    if host:
        host = _exec_host(host)           # Agent 在线优先（免 SSH）
    hk = str((host or {}).get("host_key") or (host or {}).get("hostname") or "")
    started_at = db.now_iso()
    rid = record_id or db.execute(
        "INSERT INTO os_backup_records(kind,label,source_root,archive_path,status,"
        "created_at,started_at,message,progress_files,progress_bytes,host_key,platform) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        ("backup", (label or "os-block"), src, "", "running", started_at,
         started_at, ("块级备份已提交，等待执行（%s）" % (hk or "本机")), 0, 0,
         hk, "linux"))
    if record_id:
        db.execute("UPDATE os_backup_records SET status='running',started_at=?,"
                   "message=?,host_key=?,platform='linux' WHERE id=?",
                   (started_at, ("块级备份已提交，等待执行（%s）" % (hk or "本机")), hk, rid))

    def _progress(done, nbytes, rel, total):
        """入库进度写回记录：用户至少能看到"在读第几个文件、已处理多少字节"。"""
        try:
            msg = "块级入库中：%d/%d 个成员 · %s · 当前 %s" % (
                int(done or 0), int(total or 0), db.human_size(int(nbytes or 0)),
                (rel or "-")[:80])
            db.execute("UPDATE os_backup_records SET progress_files=?,"
                       "progress_bytes=?,message=?,heartbeat_at=? WHERE id=?",
                       (int(done or 0), int(nbytes or 0), msg[:300],
                        int(time.time()), rid))
        except Exception:                   # noqa: BLE001
            pass

    def _worker():
        from core import oplog
        t0 = time.time()
        stop_evt = threading.Event()
        _start_heartbeat(rid, stop_evt)
        op = oplog.OperationLog(kind="os_block", task_name=label or src,
                                record_id=rid)
        log_path = str(op.path)
        try:
            db.execute("UPDATE os_backup_records SET log_path=?,heartbeat_at=? "
                       "WHERE id=?", (log_path, int(time.time()), rid))
        except Exception:                   # noqa: BLE001
            pass
        token = oplog.attach(op)
        try:
            op.context({"备份类型": "块级（CDC 分块 + 内容寻址去重）",
                        "保护范围": src,
                        "执行通道": (hk or "平台本机"),
                        "通道类型": _channel_label(host),
                        "排除规则": ", ".join(str(x) for x in (excludes or [])) or "（默认）",
                        "记录号": rid})
            op.info("提交时间 %s；整机盲扫阶段可能数分钟没有输出，属正常",
                    started_at)
            with op.step("块级入库"):
                if host:
                    res = create_remote_block_backup(host, src, label, excludes,
                                                     record_id=rid, progress_cb=_progress)
                else:
                    res = _bp.run_via_plugin(
                        "block_os",
                        {"name": label or "os-block",
                         "db_type": "os",
                         "db_name": src,
                         "extra_options": {"block_sources": [src],
                                           "block_excludes": excludes or []}},
                        "full", progress_cb=_progress)
            art = "block://job/%s" % res.get("job_id")
            try:
                if res.get("job_id"):
                    db.execute("UPDATE block_jobs SET log_path=? WHERE id=?",
                               (log_path, int(res["job_id"])))
            except Exception:               # noqa: BLE001
                pass
            op.info("块级作业 %s：%s 个成员，原始 %s，去重后 %s，新增块 %s / 复用块 %s",
                    res.get("job_id"), res.get("members"),
                    db.human_size(int(res.get("total_bytes") or 0)),
                    db.human_size(int(res.get("comp_bytes") or 0)),
                    res.get("new_blocks"), res.get("reused_blocks"))
            if res.get("errors"):
                op.warning("成员级失败 %d 个：%s", len(res["errors"]),
                           "；".join(str(x) for x in res["errors"][:5]))
            db.execute(
                "UPDATE os_backup_records SET status=?,archive_path=?,size_bytes=?,"
                "file_count=?,checksum=?,finished_at=?,duration_sec=?,message=?,"
                "progress_files=?,progress_bytes=?,error_detail=?,heartbeat_at=? "
                "WHERE id=?",
                ("success" if res.get("ok") else "failed", art,
                 int(res.get("comp_bytes") or 0), int(res.get("members") or 0),
                 str(res.get("sha256") or "")[:64], db.now_iso(),
                 round(time.time() - t0, 2),
                 (res.get("message") or "")[:300], int(res.get("members") or 0),
                 int(res.get("total_bytes") or 0),
                 ("；".join(str(x) for x in (res.get("errors") or [])[:10]))[:500],
                 int(time.time()), rid))
            _slog("INFO", "块级整机备份完成：%s | %s"
                  % (label or src, (res.get("message") or "")[:160]),
                  record_id=rid, log_path=log_path)
            op.close(status="success", message=(res.get("message") or "")[:200])
        except Exception as exc:            # noqa: BLE001
            msg = (str(exc) or type(exc).__name__)[:300]
            try:
                op.fail("块级整机备份失败：" + msg, exc)
            except Exception:               # noqa: BLE001
                pass
            # 失败时把日志挂到最近一条同名块级作业上，块级作业表也能点「日志」
            try:
                row = db.query_one(
                    "SELECT id FROM block_jobs WHERE scope='os' AND name=? "
                    "ORDER BY id DESC LIMIT 1", (label or "os-block",))
                if row:
                    db.execute("UPDATE block_jobs SET log_path=? WHERE id=?",
                               (log_path, int(row["id"])))
            except Exception:               # noqa: BLE001
                pass
            try:
                db.execute("UPDATE os_backup_records SET status='failed',"
                           "finished_at=?,message=?,error_detail=?,heartbeat_at=? "
                           "WHERE id=?",
                           (db.now_iso(), ("块级整机备份失败：" + msg)[:300],
                            msg[:500], int(time.time()), rid))
            except Exception:               # noqa: BLE001
                pass
            _slog("ERROR", "块级整机备份失败：%s | %s" % (msg[:300], src),
                  record_id=rid,
                  detail=("%s\n\n详细日志: %s" % (msg, log_path))[:4000],
                  log_path=log_path)
        finally:
            stop_evt.set()
            try:
                oplog.detach(token)
            except Exception:               # noqa: BLE001
                pass

    threading.Thread(target=_worker, daemon=True,
                     name="os-block-%s" % rid).start()
    return rid


def _exec_host(host):
    """纳管/直连主机 → 实际执行通道：**在线 Agent 优先，其次 SSH**。

    现场 2026-12-02：主机上已装 Agent（不开 SSH），操作系统/块级备份仍按 SSH
    建连直接失败，前端提示"仅支持本机/代理直连"。这里统一解析：Agent 探活
    通过就走 Agent（免 SSH），否则用原 SSH 主机记录。
    """
    if not host:
        return host
    host = dict(host)
    if str(host.get("transport") or "").lower() == "agent":
        return host
    if _host_is_windows(host):
        return host                       # Windows 走 OpenSSH + tar.exe
    ip = host.get("hostname") or host.get("host_key") or ""
    try:
        from core import agent_hosts
        desc = agent_hosts.best_channel(ip)
    except Exception:                     # noqa: BLE001
        desc = {}
    if desc:
        merged = dict(host)
        merged.update(desc)
        merged["os_type"] = host.get("os_type") or "linux"
        return merged
    return host


def _channel_label(host) -> str:
    if not host:
        return "本机直读"
    if str(host.get("transport") or "").lower() == "agent":
        return "Agent 代理（免 SSH）"
    if _host_is_windows(host):
        return "Windows tar.exe（SSH）"
    return "SSH（%s）" % (host.get("host_key") or host.get("hostname") or "-")


def start_backup(source_root="/",label="",excludes=None,host=None,mode="tar"):
    """落一条 running 记录并后台执行；立即返回记录 id 供前端轮询。

    host 是 Windows（ssh_hosts.os_type=windows）时走 Windows 通道
    （cmd + 系统自带 tar.exe），否则走 Linux/本机通道。
    """
    if str(mode or "").lower() in ("block", "chunk", "cdc-block"):
        # 块级：本机直读，或纳管主机经 SSH/Agent 通道流式喂块（远端零临时产物）
        if host and _host_is_windows(host, source_root):
            raise ValueError("Windows 主机暂不支持块级整机备份（请用标准归档 tar 模式）")
        return start_block_backup(source_root, label, excludes, host=host)
    raw_source=str(source_root or "").strip()
    win=bool(host) and _host_is_windows(host,raw_source)
    if win:
        host=dict(host);host["os_type"]="windows"
    elif host:
        # 在线 Agent 优先（免 SSH）；不可用则保持原 SSH 主机
        host=_exec_host(host)
    default_root="C:\\" if win else "/"
    source=raw_source or default_root
    if win:
        source=_win_source(source)
    else:
        if not source.startswith("/"): raise ValueError("备份源必须是绝对路径")
        if not host:
            p=Path(source).expanduser()
            if not p.is_dir(): raise ValueError("操作系统备份源目录不存在: "+str(p))
    started_at=db.now_iso()
    hk=(host or {}).get("host_key") or (host or {}).get("hostname") or ""
    rid=db.execute("INSERT INTO os_backup_records(kind,label,source_root,archive_path,status,created_at,started_at,message,progress_files,progress_bytes,host_key) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
      ("backup",label.strip() or "os",source,"","running",started_at,started_at,"备份任务已提交，等待执行",0,0,str(hk)))
    def _worker():
        from core import oplog
        stop_evt=threading.Event()
        _start_heartbeat(rid,stop_evt)
        op=oplog.OperationLog(kind="os_backup",task_name=label or source,record_id=rid)
        log_path=str(op.path)
        try:
            db.execute("UPDATE os_backup_records SET log_path=?,heartbeat_at=? WHERE id=?",
                       (log_path,int(time.time()),rid))
        except Exception: pass
        token=oplog.attach(op)
        try:
            op.context({"备份类型":"标准归档（tar）","保护范围":source,
                        "执行通道":(hk or "平台本机"),
                        "通道类型":_channel_label(host),
                        "排除规则":", ".join(str(x) for x in (excludes or [])) or "（默认）",
                        "记录号":rid})
            with op.step("归档打包与拉回"):
                if win:
                    res=create_windows_backup(host,source,label,excludes,record_id=rid)
                elif host:
                    res=create_remote_backup(host,source,label,excludes,record_id=rid)
                else:
                    res=create_backup(source,label,excludes,progress_cb=_progress_writer(rid),record_id=rid)
            _slog("INFO","操作系统备份完成：%s | 源 %s | %d 个文件 %s"
                  %(label or source,source,int((res or {}).get("file_count") or 0),
                    db.human_size(int((res or {}).get("size_bytes") or 0))),
                  record_id=rid,log_path=log_path)
            op.info("归档产物: %s（%s）",(res or {}).get("archive_path") or "-",
                    db.human_size(int((res or {}).get("size_bytes") or 0)))
            op.close(status="success",message="操作系统备份完成")
        except Exception as exc:
            msg=(str(exc) or type(exc).__name__).strip()
            try: op.fail("操作系统备份失败："+msg,exc)
            except Exception: pass
            try:
                db.execute("UPDATE os_backup_records SET status='failed',finished_at=?,message=?,error_detail=?,heartbeat_at=? WHERE id=?",
                           (db.now_iso(),("操作系统备份失败："+msg)[:300],msg[:500],
                            int(time.time()),rid))
            except Exception:
                pass
            _slog("ERROR","操作系统备份失败：%s | 源 %s"%(msg[:400],source),
                  record_id=rid,
                  detail=("%s\n\n详细日志: %s"%(msg,log_path))[:4000],
                  log_path=log_path)
        finally:
            stop_evt.set()
            try: oplog.detach(token)
            except Exception: pass
    threading.Thread(target=_worker,daemon=True,name="os-backup-%s"%rid).start()
    return rid

def start_restore(archive_path,target_root,manifest=None,host=None):
    """恢复同样走后台线程，避免大归档校验/解包把 HTTP 请求挂死。

    host 是 Windows 时把归档 SFTP 推到目标机用 tar.exe 解包；否则在本机
    平台侧解包并逐文件校验 SHA256。
    """
    if not archive_path: raise ValueError("缺少归档路径")
    if not target_root: raise ValueError("缺少恢复目标目录")
    job_id = _block_job_id(archive_path)
    if host:
        host=_exec_host(host)             # 恢复也走 Agent（免 SSH）
    win=bool(host) and _host_is_windows(host)
    started_at=db.now_iso()
    hk=(host or {}).get("host_key") or (host or {}).get("hostname") or ""
    rid=db.execute("INSERT INTO os_backup_records(kind,label,source_root,archive_path,status,created_at,started_at,message,target_root,progress_files,progress_bytes,host_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
      ("restore",Path(archive_path).name,str(archive_path),"","running",started_at,started_at,"恢复任务已提交，等待执行",str(target_root),0,0,str(hk or "")))
    def _worker():
        from core import oplog
        stop_evt=threading.Event()
        _start_heartbeat(rid,stop_evt)
        op=oplog.OperationLog(kind="os_restore",task_name=Path(archive_path).name,
                              record_id=rid)
        log_path=str(op.path)
        try:
            db.execute("UPDATE os_backup_records SET log_path=?,heartbeat_at=? WHERE id=?",
                       (log_path,int(time.time()),rid))
        except Exception: pass
        token=oplog.attach(op)
        try:
            op.context({"操作":"操作系统恢复","归档":archive_path,
                        "目标目录":target_root,"目标主机":(hk or "平台本机"),
                        "类型":("块级作业恢复" if job_id else "tar 归档解包"),
                        "记录号":rid})
            with op.step("恢复执行"):
                _restore_body()
            op.close(status="success",message="操作系统恢复完成")
            return
        except Exception as exc:
            msg=(str(exc) or type(exc).__name__).strip()
            try: op.fail("操作系统恢复失败："+msg,exc)
            except Exception: pass
            try:
                db.execute("UPDATE os_backup_records SET status='failed',finished_at=?,message=?,error_detail=?,heartbeat_at=? WHERE id=?",
                           (db.now_iso(),("恢复失败："+msg)[:300],msg[:500],
                            int(time.time()),rid))
            except Exception:
                pass
            _slog("ERROR","操作系统恢复失败：%s → %s | %s"
                  %(Path(archive_path).name,target_root,msg[:400]),record_id=rid,
                  detail=("%s\n\n详细日志: %s"%(msg,log_path))[:4000],log_path=log_path)
        finally:
            stop_evt.set()
            try: oplog.detach(token)
            except Exception: pass

    def _restore_body():
        try:
            if job_id:
                res = restore_backup(archive_path, target_root, dry_run=False,
                                     confirm=True, progress_cb=None, host=host)
                db.execute(
                    "UPDATE os_backup_records SET status=?,size_bytes=?,file_count=?,"
                    "finished_at=?,message=?,progress_files=?,heartbeat_at=? "
                    "WHERE id=?",
                    ("success", int(res.get("total_bytes") or 0),
                     int(res.get("file_count") or 0), db.now_iso(),
                     (res.get("message") or "块级恢复完成")[:300],
                     int(res.get("file_count") or 0), int(time.time()), rid))
                return
            if win:
                res=restore_to_windows(archive_path,target_root,host)
            elif host:
                # 远端 Linux 目标：推到目标机、目标机自带 tar 解包并核对文件数
                res=restore_to_linux_remote(archive_path,target_root,host)
            else:
                res=restore_backup(archive_path,target_root,dry_run=False,confirm=True,
                                   progress_cb=_progress_writer(rid,"正在恢复并校验文件"),
                                   manifest=manifest)
            db.execute("UPDATE os_backup_records SET status='success',finished_at=?,duration_sec=?,message=?,error_detail=?,file_count=?,size_bytes=?,progress_files=?,progress_bytes=?,heartbeat_at=? WHERE id=?",
                       (db.now_iso(),0,"恢复完成", "", int(res.get("file_count") or 0),
                        int(res.get("total_bytes") or 0),
                        int(res.get("file_count") or 0), int(res.get("total_bytes") or 0),
                        int(time.time()), rid))
            _slog("INFO","操作系统恢复完成：%s → %s | %d 个文件"
                  %(Path(archive_path).name,target_root,int(res.get("file_count") or 0)),
                  record_id=rid)
        except Exception as exc:
            # 交给外层 _worker 统一落库 + 写操作日志 + op.fail（此处只补系统日志）
            msg=(str(exc) or type(exc).__name__).strip()
            _slog("ERROR","操作系统恢复失败：%s → %s | %s"
                  %(Path(archive_path).name,target_root,msg[:400]),record_id=rid,detail=msg)
            raise
    threading.Thread(target=_worker,daemon=True,name="os-restore-%s"%rid).start()
    return rid

# ------------------------- 恢复作业单（整机恢复的落地方法） -------------------------
# 调研结论：ReaR / Clonezilla / Veeam BMR 的整机恢复骨架高度一致——
#   引导介质 → 重建分区与文件系统 → 挂载目标根 → 还原文件 → 修 fstab(UUID)
#   → 重建 initramfs(适配新硬件驱动) → 安装 GRUB → 校验切换。
# 平台不做裸机引导介质（离线交付、无 PXE 基础设施），但必须把上述每一步的
# 真实参数（分区表、磁盘布局、引导模式、fstab、initramfs）随备份一起留存，
# 并产出可执行的恢复作业单，避免恢复时靠人工回忆。

def build_restore_plan(archive_path):
    """生成整机恢复作业单：步骤 + 命令模板 + 平台能力边界。"""
    rec=find_by_archive(archive_path)
    if not rec: raise ValueError("找不到该归档对应的备份记录")
    man=record_manifest(archive_path)
    if not man: raise ValueError("该备份没有可用清单，无法生成恢复作业单")
    meta=man.get("system_metadata") or {}
    root_disk=meta.get("root_disk") or "unavailable"
    pt=str(meta.get("partition_table") or "")
    has_pt=bool(pt.strip()) and not pt.startswith("unavailable")
    boot_mode=(meta.get("boot_mode") or "").strip()
    steps=[
      {"id":"media","title":"准备恢复介质并引导目标机","manual":True,
       "detail":"使用 Clonezilla Live / ReaR ISO / 自制救援 U 盘 引导目标机；平台负责数据与作业单，不提供裸机引导介质。",
       "command":None},
      {"id":"partition","title":"重建分区与文件系统","manual":not has_pt,
       "detail":("按备份中记录的分区表重建目标盘分区并格式化（源系统盘 %s）"%root_disk) if has_pt
                else "备份中未取到分区表，需按备份记录的磁盘布局手工创建分区",
       "command":("sgdisk --zap-all /dev/<target-disk> && sgdisk --replay=<gpt-backup.bin> /dev/<target-disk>") if has_pt
                else "parted /dev/<target-disk> mklabel gpt # 按备份布局手工建分区"},
      {"id":"mount","title":"挂载目标根分区与 /boot","manual":True,
       "detail":"按 fstab 布局挂载 / 与 /boot；LVM/RAID 主机需先激活卷组与阵列。",
       "command":"mount /dev/<target-root-part> /mnt/target && mount /dev/<target-boot-part> /mnt/target/boot"},
      {"id":"files","title":"还原系统文件","manual":False,
       "detail":"平台已在「异机目录还原」中实现同等的文件级还原（含逐文件 SHA256 校验）；此步等价于直接对目标根分区解包。",
       "command":"tar -xzf <archive> -C /mnt/target"},
      {"id":"fstab","title":"修复 fstab（UUID 映射）","manual":True,
       "detail":"源机与目标机的分区 UUID 不同，必须按新盘 blkid 结果替换 fstab 中的旧 UUID，否则启动后挂载错盘。",
       "command":"blkid && sed -i 's/<old-uuid>=<new-uuid>/g' /mnt/target/etc/fstab"},
      {"id":"initramfs","title":"重建 initramfs（适配新硬件驱动）","manual":True,
       "detail":"跨硬件恢复必须重建，否则新磁盘/网卡驱动缺失，开机即停在 dracut。",
       "command":"chroot /mnt/target dracut --force --no-hostonly /boot/initramfs-<ver>.img <ver>"},
      {"id":"grub","title":"安装引导加载程序（GRUB）","manual":True,
       "detail":("目标机为 %s 模式；UEFI 机型还需处理 ESP 分区并使用 --target=x86_64-efi。"%boot_mode) if boot_mode
                else "目标机引导模式未知，需按 BIOS/UEFI 分别安装 GRUB。",
       "command":"chroot /mnt/target grub2-install /dev/<target-disk> && chroot /mnt/target grub2-mkconfig -o /boot/grub2/grub.cfg"},
      {"id":"verify","title":"校验与业务切换","manual":True,
       "detail":"确认可引导、fstab 挂载正常、关键服务与网络配置正确后，再把业务流量切到恢复后的主机。",
       "command":"chroot /mnt/target systemctl --no-pager status <关键服务>"},
    ]
    return {"archive_path":str(archive_path),"source_root":man.get("source_root"),
            "boot_mode":boot_mode,"root_disk":root_disk,"has_partition_table":has_pt,
            "file_count":man.get("file_count"),"total_bytes":man.get("total_bytes"),
            "created_at":man.get("created_at"),"steps":steps,"metadata":meta,
            "platform_scope":["文件级异机还原（平台自动执行，逐文件 SHA256 校验）",
                             "恢复作业单生成（分区/引导/initramfs 的真实参数与命令模板）",
                             "恢复前后清单一致性与来源系统元数据留存"],
            "not_supported":["裸机引导介质制作与 PXE/网络引导（离线交付环境不具备基础设施）",
                             "卷级/块级一致性快照：当前为文件级镜像，运行中系统可能存在跨文件不一致",
                             "自动改写目标机 fstab UUID 与安装 GRUB：提供命令模板，需在救援环境人工确认执行"]}

def render_restore_script(plan):
    """把恢复作业单渲染成可直接复制到救援环境执行的脚本骨架。"""
    lines=["#!/bin/bash",
           "# 由 AIDBM 操作系统备份的恢复作业单生成",
           "# 场景：在救援介质/救援 U 盘中，把整机备份还原到目标机并重建引导",
           "# 说明：<> 尖括号内容为占位符，执行前必须按目标机实际磁盘与分区替换",
           "set -e",""]
    for st in plan.get("steps") or []:
        lines.append("# [%s] %s%s"%(st.get("id"),st.get("title"),"（需人工确认）" if st.get("manual") else ""))
        if st.get("detail"): lines.append("#   %s"%st["detail"])
        if st.get("command"): lines.append(st["command"])
        lines.append("")
    return "\n".join(lines)
