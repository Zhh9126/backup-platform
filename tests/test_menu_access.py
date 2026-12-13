"""细粒度菜单授权、继承、同功能不同二级菜单与权限收回回归。"""
import pytest
from core import features, menu_access as menus


@pytest.fixture
def mem(monkeypatch):
    store = {}
    monkeypatch.setattr(features.db, "get_system_config", lambda k, default=None: store.get(k, default))
    monkeypatch.setattr(features.db, "set_system_config", lambda k, v: store.__setitem__(k, v))
    return store


def user(role="operator", name="qa"):
    return {"username": name, "role": role}


def test_default_roles_hide_system_settings_from_operator(mem):
    assert menus.can_access(user(), "/migration")
    assert not menus.can_access(user(), "/settings")
    assert not menus.can_access(user("viewer"), "/users")
    assert menus.can_access(user("sec_admin"), "/users")


def test_separate_migration_children_and_api_aliases(mem):
    features.save_config({"menus": {"roles": {"operator": ["file_migrate"]}}})
    assert menus.can_access(user(), "/file-migrate")
    assert menus.can_access(user(), "/api/file-migrate/jobs", "POST")
    assert not menus.can_access(user(), "/migration")
    assert not menus.can_access(user(), "/api/db-migrate", "GET")
    assert not menus.can_access(user(), "/api/v1/db-migrate/123/run", "POST")


def test_parent_expands_and_platform_still_restricts(mem):
    features.save_config({"menus": {
        "roles": {"operator": ["migNavParent"]}, "enabled": {"file_migrate": False}}})
    assert menus.can_access(user(), "/migration")
    assert not menus.can_access(user(), "/file-migrate")
    features.save_config({"enabled": {"migration": False}})
    assert not menus.can_access(user(), "/migration")


def test_user_override_and_empty_list_survive_save(mem):
    features.save_config({"menus": {
        "roles": {"operator": ["migration"]},
        "users": {"qa": ["file_migrate"], "empty": []}}})
    assert menus.can_access(user(), "/file-migrate")
    assert not menus.can_access(user(), "/migration")
    assert menus.can_access(user(name="other"), "/migration")
    assert menus.allowed(user(name="empty")) == {"dashboard"}
    features.save_config({"menus": {"roles": {"operator": ["migration"]}, "users": {}}})
    assert not menus.can_access(user(), "/file-migrate")


def test_explicit_menu_policy_replaces_legacy_role_feature_list(mem):
    features.save_config({"roles": {"operator": ["dashboard"]}})
    assert not menus.can_access(user(), "/migration")
    features.save_config({"menus": {"roles": {"operator": ["migration"]}}})
    assert menus.can_access(user(), "/migration")


def test_restore_query_categories_are_separate(mem):
    features.save_config({"menus": {"roles": {"operator": ["restore_file"]}}})
    assert menus.can_access(user(), "/restore?cat=file")
    assert not menus.can_access(user(), "/restore?cat=vm")
    assert not menus.can_access(user(), "/restore")


def test_admin_always_has_recovery_entrypoints(mem):
    features.save_config({"menus": {
        "roles": {"admin": []}, "enabled": {"settings": False, "users": False}}})
    assert menus.can_access(user("admin"), "/settings")
    assert menus.can_access(user("admin"), "/users")
    assert menus.can_access(user("admin"), "/api/rbac/features", "POST")


@pytest.mark.parametrize("bad", [
    {"roles": {"operator": ["missing"]}},
    {"roles": {"unknown": ["tasks"]}},
    {"enabled": {"tasks": "false"}},
    {"users": {"qa": "tasks"}},
])
def test_invalid_configuration_is_rejected_without_saving(mem, bad):
    with pytest.raises(ValueError):
        features.save_config({"menus": bad})
    assert not mem


def test_api_map_only_contains_registered_menus():
    assert all(mid in menus.LEAVES for ids in menus.API_MENUS.values() for mid in ids)


def test_shared_picker_read_access_does_not_grant_task_write(mem):
    features.save_config({"menus": {"roles": {"operator": ["clone"]}}})
    assert menus.can_access(user(), "/api/tasks", "GET")
    assert not menus.can_access(user(), "/api/tasks", "POST")
    assert not menus.can_access(user(), "/api/records/1", "DELETE")


def test_recovery_api_default_category_is_db(mem):
    features.save_config({"menus": {"roles": {"operator": ["restore_file"]}}})
    assert not menus.can_access(user(), "/api/recovery/catalog", "GET")


def test_role_and_disabled_status_refreshed_from_database(monkeypatch):
    from flask import Flask, session
    from auth import _current_user_dict
    from core import rbac
    app = Flask(__name__)
    app.secret_key = "menu-test-key"
    current = {"id": 13, "username": "qa", "role": "viewer", "enabled": 1}
    monkeypatch.setattr(rbac, "get_by_id", lambda uid: current)
    with app.test_request_context("/"):
        session["user"] = {"id": 13, "username": "qa", "role": "admin"}
        assert _current_user_dict()["role"] == "viewer"
    current["enabled"] = 0
    with app.test_request_context("/"):
        session["user"] = {"id": 13, "username": "qa", "role": "admin"}
        assert not _current_user_dict()
        assert "user" not in session


def test_nonmenu_page_aliases_follow_their_menu(mem):
    features.save_config({"menus": {"roles": {"operator": ["file_migrate"]}}})
    assert not menus.can_access(user(), "/remote-pull")
    assert not menus.can_access(user(), "/sql-export")
