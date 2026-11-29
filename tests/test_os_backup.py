import json,os
from pathlib import Path
import pytest,config
from core import db,os_backup
@pytest.fixture
def env(tmp_path,monkeypatch):
 monkeypatch.setattr(config,"META_DB_PATH",str(tmp_path/"meta.db"));monkeypatch.setattr(config,"BACKUP_ROOT",str(tmp_path/"backups"));monkeypatch.setattr(db,"_ACTIVE",{"backend":"sqlite"});(tmp_path/"backups").mkdir();db.init_schema();yield tmp_path;db.reset_thread_conn()
def test_backup_manifest_and_restore(env):
 src=env/"src";src.mkdir();(src/"etc.conf").write_text("hello");(src/"secret").write_bytes(b"x"*100)
 r=os_backup.create_backup(str(src),"linux-test",[])
 assert r["status"]=="success" and r["file_count"]==2
 out=env/"restore"
 plan=os_backup.restore_backup(r["archive_path"],str(out),dry_run=True)
 assert plan["status"]=="planned" and plan["file_count"]==2
 done=os_backup.restore_backup(r["archive_path"],str(out),dry_run=False,confirm=True)
 assert done["status"]=="success" and (out/"etc.conf").read_text()=="hello"
def test_restore_requires_confirmation_and_blocks_traversal(env):
 src=env/"src";src.mkdir();(src/"a").write_text("a");r=os_backup.create_backup(str(src),"t",[])
 with pytest.raises(ValueError,match="confirm"):os_backup.restore_backup(r["archive_path"],str(env/"out"),dry_run=False)
 bad=env/"bad.tar.gz"
 import tarfile,io
 with tarfile.open(bad,"w:gz") as t:
  x=b"{}";i=tarfile.TarInfo("../escape");i.size=len(x);t.addfile(i,io.BytesIO(x))
 with pytest.raises(ValueError,match="不安全"):os_backup.restore_backup(str(bad),str(env/"out"),True)

def test_remote_backup_uses_managed_host_and_streaming_pull(env,monkeypatch):
 """远程 OS 备份：流式直采（远端零暂存），不再是「远端落 stage + SFTP 续传」。"""
 import io
 import tarfile
 import core.remote_dump as rd
 import core.engines.file as fmod
 import core.stream_pool as sp
 host={"host_key":"root@test:22","hostname":"test","username":"root"}
 monkeypatch.setattr(rd,"remote_exec_capture",
                     lambda *a,**k:{"returncode":0,"stdout":"","stderr":""})
 monkeypatch.setattr(rd,"_connect",lambda h:object())
 seen=[]
 def pipe(client,cmd,out_path,**kw):
  seen.append(cmd)
  with tarfile.open(out_path,"w") as t:
   data=b"remote";i=tarfile.TarInfo("files/etc.conf");i.size=len(data)
   t.addfile(i,io.BytesIO(data))
  return {"rc":0,"written":len(data),"err":"","sha256":"","cost":0}
 monkeypatch.setattr(fmod,"_ssh_exec_pipe_to_file",pipe)
 monkeypatch.setattr(sp,"pool_tee_for_task",lambda *a,**k:(None,""))
 out=os_backup.create_remote_backup(host,"/etc","remote")
 assert out["status"]=="success"
 assert seen and " -cf - " in seen[0], seen
 assert " -czf " not in seen[0], seen

def test_label_with_slash_is_safe_filename(env):
 src=env/"src";src.mkdir();(src/"x").write_text("x")
 result=os_backup.create_backup(str(src),"本机/etc真实备份验证",[])
 assert "/" not in Path(result["archive_path"]).name
 assert Path(result["archive_path"]).is_file()

def test_system_backup_metadata_contract(env):
 from core.os_backup import _system_metadata
 meta=_system_metadata()
 assert set(("uname","lsblk","blkid","boot_mode","fstab","boot_files")) <= set(meta)
