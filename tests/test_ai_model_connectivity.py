# -*- coding: utf-8 -*-
"""AI 模型「不可达」现场问题回归（2026-12-03）。

现象：MoMA 内网端点（http://moma.hq.cmcc/...）在部分机器提示不可达，
而同一份配置在别的机器正常 / 之前也正常。根因是系统代理拦截内网明文端点，
且页面上的"不可达"是**历史结论**长期挂着（改完配置也不刷新）。

本测试锁定三件事：
1. 内网/明文端点默认直连（不走 HTTP(S)_PROXY），外网 https 端点仍走系统代理；
2. bypass_proxy 可显式覆盖 auto 判定；
3. 徽章文案与 stale 清理（前端 baseline 契约）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.ai_alert import AIPredictor

P = AIPredictor()


def _bypass(uri, flag="auto"):
    return P._should_bypass_proxy({"bypass_proxy": flag}, uri)


def test_internal_plain_http_bypasses_proxy():
    assert _bypass("http://moma.hq.cmcc/largemodel/moma/api/v3/chat/completions") is True


def test_internal_suffix_bypasses_proxy():
    assert _bypass("https://moma.hq.cmcc/api/v3/chat/completions") is True
    assert _bypass("http://llm.internal/v1/chat/completions") is True


def test_private_ip_bypasses_proxy():
    assert _bypass("https://192.168.220.129:6333") is True
    assert _bypass("http://10.55.144.233:8080/api") is True


def test_public_https_still_uses_system_proxy():
    assert _bypass("https://api.openai.com/v1/chat/completions") is False
    assert _bypass("https://api.deepseek.com/v1/chat/completions") is False


def test_explicit_flag_overrides_auto():
    assert _bypass("https://api.openai.com/v1/chat/completions", True) is True
    assert _bypass("http://moma.hq.cmcc/llm", False) is False


def test_url_building_keeps_full_completions_path():
    """用户按 MoMA 文档填了完整 /chat/completions 路径，不能再被拼一次。"""
    cfg = {"ai_model": {"endpoint": "http://moma.hq.cmcc/largemodel/moma/api/v3/chat/completions"}}
    uri = P._get_model_uri(cfg)
    assert uri == "http://moma.hq.cmcc/largemodel/moma/api/v3/chat/completions"
    assert uri.count("/chat/completions") == 1

    cfg2 = {"ai_model": {"endpoint": "https://api.x.com/v1"}}
    assert P._get_model_uri(cfg2).endswith("/chat/completions")
    assert P._get_model_uri(cfg2).count("/chat/completions") == 1


def test_frontend_badge_is_honest_about_stale_result():
    """徽章必须说明这是"上次测试结论"并带时间/原因，而不是孤零零的"不可达"。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    js = open(os.path.join(root, "static/js/app.js"), encoding="utf-8").read()
    assert "上次测试失败" in js
    assert "已启用（未验证）" in js
    assert 'badge.textContent = "不可达"' not in js
    # 保存配置后要清掉陈旧结论
    py = open(os.path.join(root, "api/ai_alert.py"), encoding="utf-8").read()
    assert 'set_system_config("ai_model_last_test", "")' in py
