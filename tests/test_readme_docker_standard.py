# -*- coding: utf-8 -*-
"""README 标准启动命令的防呆校验。

现场已两次踩坑：`docker pull ghcr.io/...:latest` 后按记忆敲 `docker run aidbm:latest`
→ `Unable to find image 'aidbm:latest' locally`（公网再拉一次还卡住）。
根因不是版本号，是**镜像名**：pull 下来的名字是完整仓库名，aidbm:* 只在本地构建
或离线包 load 后存在。

本测试锁定 README 的"统一标准"，避免下次更新又写回短名：
1. 必须存在明确的「标准启动命令」小节（容器名 backup-platform + ghcr 完整镜像名）；
2. 所有 `docker run` 示例的 --name 统一为 backup-platform；
3. 所有 `docker run` 示例的镜像参数必须用 ghcr 完整名，不得用 aidbm:*；
4. 更新日志每个版本都写清本次标准启动命令。
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMG = "ghcr.io/zhh9126/backup-platform"


def _read():
    with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
        return f.read()


def _run_blocks(text):
    """把所有 ```bash 代码块按行拼接，返回 docker run 的完整命令文本列表。"""
    out = []
    for block in re.findall(r"```bash\n(.*?)```", text, re.S):
        cur = ""
        for line in block.splitlines():
            if cur:
                cur += " " + line.strip().rstrip("\\").strip()
                if not line.rstrip().endswith("\\"):
                    out.append(cur.strip())
                    cur = ""
                continue
            if line.strip().startswith("docker run"):
                if line.rstrip().endswith("\\"):
                    cur = line.strip().rstrip("\\").strip()
                else:
                    out.append(line.strip())
    return out


def test_standard_section_exists():
    text = _read()
    assert "标准启动命令" in text
    assert "--name backup-platform" in text
    assert IMG + ":latest" in text


def test_no_aidbm_image_in_docker_run():
    text = _read()
    runs = _run_blocks(text)
    assert runs, "README 里应至少有一条 docker run 示例"
    bad = [r for r in runs if re.search(r"\saidbm:[\w.-]+", r)]
    assert not bad, "docker run 不得用 aidbm:* 镜像名（pull 不会有该名字）：\n" + "\n".join(bad)


def test_container_name_unified():
    text = _read()
    runs = _run_blocks(text)
    bad = [r for r in runs if "--name backup-platform" not in r]
    assert not bad, "docker run 的容器名统一为 backup-platform：\n" + "\n".join(bad)


def test_run_uses_full_registry_name():
    text = _read()
    runs = _run_blocks(text)
    bad = [r for r in runs if IMG not in r]
    assert not bad, "docker run 必须用完整镜像名 %s:*：\n%s" % (IMG, "\n".join(bad))


def test_latest_changelog_has_standard_command():
    """最新版本小节必须写清本次标准启动命令（历史小节不强求）。"""
    text = _read()
    versions = re.findall(r"^### (v\d+\.\d+\.\d+[^\n]*)\n(.*?)(?=^### |\Z)", text, re.S | re.M)
    assert versions, "更新日志里应有版本小节"
    latest_ver, latest_body = versions[0]
    assert "标准启动命令" in latest_body, "最新版本 %s 缺少标准启动命令" % latest_ver
    assert IMG in latest_body, "最新版本 %s 的标准命令应使用完整镜像名" % latest_ver
    assert "--name backup-platform" in latest_body, "最新版本容器名应为 backup-platform"
