# -*- coding: utf-8 -*-
"""版本模式（社区版 / 专业版）单测。

口径（2026-11-28 用户要求）：
  - 已录入授权码 → 企业永久版，版本开关不生效；
  - 未授权 + professional → 「专业版（未授权体验）」：解除限额，但 is_licensed
    仍为 False（不伪装成已授权）；
  - 未授权 + community → 社区版，受 FREE_MAX_QUOTA 限制。

全部用内存假 system_config，不写真实元数据库。
"""
import pytest

from core import license as lic


@pytest.fixture()
def mem_cfg(monkeypatch):
    store = {}

    def _get(k, d=None):
        return store.get(k, d)

    def _set(k, v):
        store[k] = v

    monkeypatch.setattr(lic.db, "get_system_config", _get)
    monkeypatch.setattr(lic.db, "set_system_config", _set)
    monkeypatch.setattr(lic, "get_primary_mac", lambda: "aa:bb:cc:dd:ee:ff")
    monkeypatch.setattr(lic, "get_local_mac_addresses", lambda: ["aa:bb:cc:dd:ee:ff"])
    monkeypatch.setattr(lic, "_LICENSE_CACHE", None)
    yield store
    lic.invalidate_license_cache()


def test_default_is_community(mem_cfg):
    lic.invalidate_license_cache()
    assert lic.get_edition_mode() == lic.EDITION_COMMUNITY
    info = lic.get_license_info()
    assert info["is_licensed"] is False
    assert info["edition"] == "community_free"
    assert info["quota_limit"] == lic.FREE_MAX_QUOTA
    assert lic.effective_pro() is False


def test_switch_to_professional_unlocks_limits(mem_cfg):
    assert lic.set_edition_mode("professional") == lic.EDITION_PROFESSIONAL
    info = lic.get_license_info()
    assert info["edition"] == "professional_trial"
    assert info["edition_label"] == "专业版（未授权）"
    # 关键：解除限额，但不伪装成已授权
    assert info["is_licensed"] is False
    assert info["quota_limit"] == -1
    assert info["max_servers"] == -1
    assert lic.effective_pro() is True
    # 超限也不应抛（专业版能力面）
    lic.check_quota("database", delta=lic.FREE_MAX_QUOTA * 10)


def test_switch_back_to_community_restores_limit(mem_cfg):
    lic.set_edition_mode("professional")
    assert lic.effective_pro() is True
    lic.set_edition_mode("community")
    info = lic.get_license_info()
    assert info["edition"] == "community_free"
    assert info["quota_limit"] == lic.FREE_MAX_QUOTA
    assert lic.effective_pro() is False
    # 社区版超限必须被拦
    with pytest.raises(lic.QuotaExceededError):
        lic.check_quota("database", delta=lic.FREE_MAX_QUOTA * 10)


def test_invalid_edition_rejected(mem_cfg):
    with pytest.raises(ValueError):
        lic.set_edition_mode("ultimate")


def test_aliases_accepted(mem_cfg):
    assert lic.set_edition_mode("专业版") == lic.EDITION_PROFESSIONAL
    assert lic.set_edition_mode("社区版") == lic.EDITION_COMMUNITY


def test_quota_view_reflects_edition(mem_cfg, monkeypatch):
    monkeypatch.setattr(lic, "get_counts", lambda: {k: 0 for k in lic.CATEGORY_NAMES})
    lic.set_edition_mode("community")
    q = lic.get_quotas()
    assert q["database"]["is_unlimited"] is False
    assert q["database"]["limit"] == lic.FREE_MAX_QUOTA
    lic.set_edition_mode("professional")
    q2 = lic.get_quotas()
    assert q2["database"]["is_unlimited"] is True
    assert q2["database"]["limit"] == -1
