# -*- coding: utf-8 -*-
"""功能项覆盖率门禁：新增页面 / API 必须登记到功能项（或显式豁免）。

为什么需要：功能项（feature_access）是「按需启用 + 权限分离」的开关。
新增页面或接口若没登记，停用对应功能后**前端菜单藏了、后端还开着**，
等于开关失效。此前一次性扫出 16 个页面、34 个 API 段漏登记。
"""
import glob
import os
import re

import core.features as F

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 无需业务授权的公开页面（登录/登出/健康检查）
PUBLIC_PAGES = {"/login", "/logout", "/health", "/favicon.ico"}


def _scan_routes():
    """app.py 里的 @app.route 是页面；api/*.py 里的蓝图路由是 API（前缀 /api）。"""
    pages, apis = set(), set()
    with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
        src = f.read()
    for route in re.findall(r'@app\.route\("(/[^"]*)"', src):
        if route.startswith("/api/"):
            seg = route[len("/api/"):].split("/")[0]
            if seg and seg != "v1":
                apis.add(seg)
        else:
            pages.add(route)
    for path in glob.glob(os.path.join(ROOT, "api", "*.py")):
        with open(path, encoding="utf-8") as f:
            s = f.read()
        for seg in re.findall(r'@\w+_bp\.route\("/([a-zA-Z0-9_\-]+)', s):
            apis.add(seg)
    return pages, apis


def test_every_page_is_governed_by_a_feature():
    pages, _ = _scan_routes()
    missing = []
    for p in sorted(pages):
        if p in F.EXEMPT_PAGE_PATHS or p in PUBLIC_PAGES:
            continue
        if "<" in p:                       # 带参数页面走前缀匹配
            prefix = p.split("<")[0].rstrip("/")
            if not F.feature_for_path(prefix):
                missing.append(p)
            continue
        if not F.feature_for_path(p):
            missing.append(p)
    assert not missing, f"这些页面没有登记到功能项（停用功能后仍可访问）：{missing}"


def test_every_api_segment_is_governed_or_exempt():
    _, apis = _scan_routes()
    exempt = {x.replace("/api/", "") for x in F.EXEMPT_API_PREFIXES
              if x.startswith("/api/")}
    missing = sorted(a for a in apis if a not in F._API_MAP and a not in exempt)
    assert not missing, f"这些 API 一级段没有归属功能项：{missing}"


def test_protected_features_stay_enabled():
    """仪表盘 / 系统设置是防自锁项，任何配置都不能把它们关掉。"""
    cfg = F.get_config()
    for fid in ("dashboard", "system"):
        assert fid in F._PROTECTED
        assert cfg["enabled"].get(fid, True) is True


def test_prefix_match_covers_param_routes():
    """/brand/asset/<kind> 这类路径必须能匹配到功能项。"""
    f = F.feature_for_path("/brand/asset")
    assert f and f["id"] == "system"
