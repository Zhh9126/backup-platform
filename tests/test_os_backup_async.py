import re
import os,time
from pathlib import Path
import pytest,config
from core import db,os_backup

@pytest.fixture
def env(tmp_path,monkeypatch):
    monkeypatch.setattr(config,"META_DB_PATH",str(tmp_path/"meta.db"))
    monkeypatch.setattr(config,"BACKUP_ROOT",str(tmp_path/"backups"))
    monkeypatch.setattr(db,"_ACTIVE",{"backend":"sqlite"})
    (tmp_path/"backups").mkdir()
    db.init_schema()
    yield tmp_path
    db.reset_thread_conn()

def _wait(rid,timeout=60):
    deadline=time.time()+timeout
    while time.time()<deadline:
        rec=os_backup.get_record(rid)
        if rec and rec.get("status") in ("success","failed"): return rec
        time.sleep(0.2)
    return os_backup.get_record(rid)

def test_start_backup_runs_in_background_and_reaches_success(env):
    src=env/"src";src.mkdir();(src/"a.conf").write_text("hello-os");(src/"b.bin").write_bytes(b"x"*2048)
    rid=os_backup.start_backup(str(src),"async-test")
    assert isinstance(rid,int) and rid>0
    rec=_wait(rid)
    assert rec["status"]=="success",rec
    assert rec["file_count"]==2 and rec["size_bytes"]>0 and rec["checksum"]
    assert Path(rec["archive_path"]).is_file()
    assert rec["started_at"] and rec["finished_at"]

def test_source_root_is_honored_not_forced_to_root(env):
    src=env/"etc-like";src.mkdir();(src/"hosts").write_text("127.0.0.1 localhost")
    rid=os_backup.start_backup(str(src),"scope-check")
    rec=_wait(rid)
    assert rec["status"]=="success"
    assert rec["source_root"]==str(src.resolve())

def test_platform_backup_root_is_excluded_from_archive(env,monkeypatch):
    """备份源位于平台产物目录之上时，平台自身产物不得进入归档（防自包含）。"""
    src=env/"whole";src.mkdir()
    (src/"keep.txt").write_text("keep")
    plat=src/"backups";(plat/"os_backups").mkdir(parents=True)
    (plat/"os_backups"/"self.tar.gz").write_bytes(b"self")
    monkeypatch.setattr(config,"BACKUP_ROOT",str(plat))
    rid=os_backup.start_backup(str(src),"selfcheck")
    rec=_wait(rid)
    assert rec["status"]=="success",rec
    import tarfile,json
    with tarfile.open(rec["archive_path"],"r:*") as tf:
        names=[m.name for m in tf.getmembers()]
        man=json.loads(tf.extractfile("manifest.json").read().decode())
    assert "files/keep.txt" in names
    assert not any(n.startswith("files/backups/") for n in names),names
    assert not any(f["path"].startswith("backups/") for f in man["files"])

def test_backup_of_platform_own_directory_is_rejected(env):
    own=Path(config.BACKUP_ROOT)
    with pytest.raises(ValueError,match="自包含"):
        os_backup.create_backup(str(own),"bad")

def test_failed_background_backup_records_failure(env,monkeypatch):
    def boom(*a,**k): raise RuntimeError("模拟磁盘故障")
    monkeypatch.setattr(os_backup,"create_backup",boom)
    rid=os_backup.start_backup(str(env),"failcase")
    rec=_wait(rid)
    assert rec["status"]=="failed"
    assert "模拟磁盘故障" in (rec.get("error_detail") or "")

def test_restore_job_runs_in_background_and_verifies_content(env):
    src=env/"src";src.mkdir();(src/"etc.conf").write_text("restore-me");(src/"sub").mkdir();(src/"sub"/"x").write_text("中文内容")
    rid=os_backup.start_backup(str(src),"restore-src")
    rec=_wait(rid)
    assert rec["status"]=="success"
    out=env/"restored"
    jid=os_backup.start_restore(rec["archive_path"],str(out))
    jrec=_wait(jid)
    assert jrec["status"]=="success",jrec
    assert jrec["kind"]=="restore"
    assert (out/"etc.conf").read_text()=="restore-me"
    assert (out/"sub"/"x").read_text()=="中文内容"

def _mock_remote(monkeypatch,files=("files/etc.conf",),flavor_out="tar (GNU tar) 1.26"):
    """mock 远端能力：flavor 探测走 remote_exec_capture，数据走**流式**通道。

    2026-11-27 起 OS 备份改为流式直采（远端 tar 出 stdout、平台边收边写），
    不再有「远端落 stage + SFTP 续传拉回」，因此这里 patch
    ``core.engines.file._ssh_exec_pipe_to_file``。
    """
    import core.remote_dump as rd
    import core.engines.file as fmod
    import core.stream_pool as sp
    import tarfile,io
    cmds=[]
    def cap(host,cmd,timeout=None,**kw):
        cmds.append(cmd)
        if "tar --version" in cmd:   # flavor 探测
            return {"returncode":0,"stdout":flavor_out+"\n","stderr":""}
        return {"returncode":0,"stdout":"","stderr":""}
    monkeypatch.setattr(rd,"remote_exec_capture",cap)
    monkeypatch.setattr(rd,"_connect",lambda h:object())
    def pipe(client,cmd,out_path,**kw):
        cmds.append(cmd)
        with tarfile.open(out_path,"w") as t:      # 未压缩裸 tar（流式产物）
            for name in files:
                data=b"x";i=tarfile.TarInfo(name);i.size=1;t.addfile(i,io.BytesIO(data))
        return {"rc":0,"written":64,"err":"","sha256":"","cost":0.01}
    monkeypatch.setattr(fmod,"_ssh_exec_pipe_to_file",pipe)
    # 单测环境不配存储池：直采 tee 返回空（纯流式落盘）
    monkeypatch.setattr(sp,"pool_tee_for_task",lambda *a,**k:(None,""))
    return cmds

def test_remote_tar_command_keeps_dot_member_and_hard_dereference(env,monkeypatch):
    """目录模式必须带 "." 成员（否则 tar 报空归档），并解引用硬链接。

    2026-11-26 起按远端 tar 实现（flavor）组装命令：GNU 用 --hard-dereference，
    bsdtar 用 -L；排除规则双形态（X 与 ./X）以覆盖 GNU/bsdtar/BusyBox 匹配差异。
    """
    cmds=_mock_remote(monkeypatch)
    out=os_backup.create_remote_backup({"host_key":"root@test:22","hostname":"test"},"/etc","remote")
    assert out["status"]=="success"
    tar_cmds=[c for c in cmds if "tar " in c and "-cf" in c]
    assert tar_cmds,"未捕获到远端 tar 流式命令：%s"%cmds
    cmd=tar_cmds[0]
    # 流式契约：产物写 stdout（远端零暂存），且必须是**未压缩**裸 tar（可续传）
    assert re.search(r" -cf - ",cmd),cmd
    assert "-czf" not in cmd,cmd
    assert "--hard-dereference" in cmd,cmd   # GNU flavor：链接解引用语义
    import re as _re
    assert _re.search(r" -C \S+ \.(\s|$)",cmd),cmd  # 成员 "." 单独作为一个 tar 参数（否则 tar 报空归档）
    assert "files/" in cmd,cmd
    assert "--exclude=proc" in cmd and "--exclude=./proc" in cmd,cmd  # 排除双形态
    assert out["manifest"]["files"][0]["path"]=="etc.conf"

def test_remote_tar_bsdtar_flavor_uses_L_and_no_gnu_only_flags(env,monkeypatch):
    """bsdtar 无 --hard-dereference/--checkpoint（GNU 独有），改用 -L + --progress。"""
    cmds=_mock_remote(monkeypatch,flavor_out="bsdtar (libarchive) 3.5")
    out=os_backup.create_remote_backup({"host_key":"root@test:22","hostname":"test"},"/etc","remote")
    assert out["status"]=="success"
    cmd=[c for c in cmds if "tar " in c and "-cf" in c][0]
    assert "--hard-dereference" not in cmd,cmd
    assert "--checkpoint" not in cmd,cmd
    assert " -L" in cmd or cmd.endswith("-L"),cmd
    assert "--progress" in cmd,cmd
    assert "--exclude=./proc" in cmd,cmd

def test_remote_background_job_updates_single_record_with_manifest(env,monkeypatch):
    """远程作业不得产生重复记录，且清单必须落到同一记录上。"""
    _mock_remote(monkeypatch)
    before=len(os_backup.list_records(500))
    rid=os_backup.start_backup("/etc","remote-async",host={"host_key":"root@test:22","hostname":"test"})
    rec=_wait(rid)
    assert rec["status"]=="success",rec
    assert len(os_backup.list_records(500))==before+1
    assert rec["manifest_json"]
    import json
    man=json.loads(rec["manifest_json"])
    assert man["files"] and man["files"][0]["path"]=="etc.conf"
    assert man["system_metadata"]

def test_restore_plan_follows_industry_restore_skeleton(env):
    """恢复作业单必须覆盖业界整机恢复骨架的 8 个步骤并给出命令模板。"""
    src=env/"src";src.mkdir();(src/"etc.conf").write_text("x")
    rid=os_backup.start_backup(str(src),"plan-src")
    rec=_wait(rid);assert rec["status"]=="success"
    plan=os_backup.build_restore_plan(rec["archive_path"])
    assert [s["id"] for s in plan["steps"]]==["media","partition","mount","files","fstab","initramfs","grub","verify"]
    script=os_backup.render_restore_script(plan)
    for kw in ("grub2-install","initramfs","fstab"): assert kw in script
    assert plan["platform_scope"] and plan["not_supported"]
    assert plan["metadata"] and plan["metadata"].get("uname")

def test_restore_plan_rejects_unknown_archive(env):
    with pytest.raises(ValueError):
        os_backup.build_restore_plan(str(env/"nope.tar.gz"))
