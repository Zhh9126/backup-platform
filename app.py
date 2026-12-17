# -*- coding: utf-8 -*-
"""
Flask 应用主程序。

职责：
- 初始化元数据数据库（SQLite）
- 注册 REST API 蓝图
- 提供页面路由（仪表盘 / 任务 / 记录 / 恢复 / 设置 / 登录）
"""
import os
import hmac
import time
import datetime as _dt

from flask import (Flask, render_template, request, redirect,
                   url_for, session, jsonify, send_file, send_from_directory)

import logging
import config
import core.db as db
from core import error_codes
from auth import login_required
# 注意：api/__init__.py 已注册 api_bp 的全局鉴权/CSRF 钩子（必须在嵌套蓝图注册前声明）
from api import api_bp
from api import contract as api_contract

# ------------------------- 登录安全状态（内存限流） -------------------------
# ip -> [连续失败次数, 首次失败时间戳]
_LOGIN_ATTEMPTS = {}


def _login_locked(ip: str) -> bool:
    rec = _LOGIN_ATTEMPTS.get(ip)
    if not rec:
        return False
    count, first = rec
    if count >= config.LOGIN_MAX_FAILS:
        if time.time() - first < config.LOGIN_LOCK_MINUTES * 60:
            return True
        _LOGIN_ATTEMPTS.pop(ip, None)  # 锁定窗口过期，清零
    return False


def _register_login_fail(ip: str):
    rec = _LOGIN_ATTEMPTS.setdefault(ip, [0, time.time()])
    if time.time() - rec[1] > config.LOGIN_LOCK_MINUTES * 60:
        rec[0] = 0
        rec[1] = time.time()
    rec[0] += 1


def create_app() -> Flask:
    # 0) 日志基础设施最先初始化：目录可写性兜底 / 轮转 / 崩溃落盘 / 脱敏 / 启动横幅。
    #    这样后续任何初始化失败都能在日志里看到原因（可执行文件与容器场景尤其重要）。
    try:
        from core import logging_setup
        logging_setup.init_logging("AIDBM")
    except Exception as _e:  # 日志不可用也不能阻止服务启动
        print(f"[日志] 初始化失败（降级为控制台输出）: {_e}", flush=True)

    app = Flask(__name__, template_folder="templates",
                static_folder="static")
    app.secret_key = config.SECRET_KEY
    app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024 * 1024  # 20GB（安装包可达 4GB+）
    # 会话安全：HttpOnly + SameSite=Lax 缓解 CSRF；会话超时按配置（默认 8 小时）
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = os.environ.get("COOKIE_SECURE", "false").lower() == "true"
    app.config["PERMANENT_SESSION_LIFETIME"] = _dt.timedelta(seconds=config.SESSION_TIMEOUT)

    # 会话滑动续期：活跃用户不再中途被踢（用户反馈：保存任务报会话过期）。
    # 每个带有效会话的请求把过期时间重新拉满。
    @app.before_request
    def _touch_session():
        try:
            if session.get("uid") or session.get("username"):
                session.permanent = True
        except Exception:
            pass
        from core import menu_access
        from auth import _current_user_dict
        menu_user = _current_user_dict()
        if (menu_user and not request.path.startswith(("/api/", "/static/"))
                and not menu_access.can_access(menu_user, request.full_path)):
            return "403 · 当前账号未获授权访问此菜单", 403
        # 功能项按需启用 / 权限分离：页面级服务端拦截。
        # 前端隐藏菜单只是展示层，不能直接输 URL 绕过。
        try:
            from core import features as _features
            from auth import _current_user_dict
            _p = request.path
            if (not _p.startswith("/static/") and not _p.startswith("/api/")
                    and _p not in ("/login", "/logout", "/health")):
                _user = _current_user_dict()
                # 2026-11-14 巡检暴露：登出后点受管页面返回 403「功能项不可用」，
                # 而正确行为是跳回登录页。原因是登出后 user={} 进 can_access，
                # allowed_features({}) 只放行 _PROTECTED → 其余全 403，
                # 抢在 login_required 之前拦截。这里未登录直接放行，
                # 交给 login_required 统一重定向（API 走 401）。
                if not _user:
                    return None
                _ok, _reason = _features.can_access(_user, _p)
                if not _ok:
                    _tip = ("该功能项已被管理员停用" if _reason == "feature_disabled"
                            else "当前账号未被授予该功能项")
                    return (
                        '<div style="max-width:560px;margin:80px auto;'
                        'font-family:system-ui,sans-serif">'
                        '<h3>403 · 功能项不可用</h3>'
                        '<p>' + _tip + '（' + _p + '）</p>'
                        '<p><a href="/">返回仪表看板</a> · '
                        '<a href="/settings">系统设置</a></p></div>', 403)
        except Exception:
            pass
    db.init_schema()
    from core import ai_protection
    ai_protection.init_schema()
    # 启动自愈：只把「已消亡进程」遗留的 running 记录标记 failed。
    # 多 worker / 多容器共享元数据库时，别的 worker 正在跑的任务必须放过，
    # 否则 B 进程启动会把 A 的在途备份直接判失败（见 core/runtime_registry）。
    try:
        from core import runtime_registry as _rr
        _rr.register()
        _alive_since = _rr.alive_since()

        def _stale_ids(table, ts_col, statuses=("running",)):
            _ph = ",".join("?" * len(statuses))
            try:
                rows = db.query(
                    "SELECT id, %s AS ts FROM %s WHERE status IN (%s)"
                    % (ts_col, table, _ph), tuple(statuses)) or []
            except Exception:  # noqa: BLE001
                return []
            out = []
            for r in rows:
                ts = _rr.parse_started(r.get("ts"))
                # 开始时间晚于"最早存活 worker 的登记时间" → 可能属于它，放过
                if ts and _alive_since and ts >= _alive_since:
                    continue
                try:
                    out.append(int(r["id"]))
                except (KeyError, TypeError, ValueError):
                    continue
            return out

        def _mark_stale(table, ids, set_sql):
            if not ids:
                return 0
            _ph = ",".join("?" * len(ids))
            try:
                db.execute("UPDATE %s SET %s WHERE id IN (%s)"
                           % (table, set_sql, _ph), tuple(ids))
            except Exception:  # noqa: BLE001
                return 0
            return len(ids)

        _n1 = _mark_stale(
            "backup_records", _stale_ids("backup_records", "started_at"),
            "status='failed', message='服务重启，任务中断（启动自愈自动标记）'")
        _n2 = _mark_stale(
            "restore_records", _stale_ids("restore_records", "started_at"),
            "status='failed', message='服务重启，恢复中断（启动自愈自动标记）'")
        # 同步任务同样会因 daemon 线程随进程消亡而永久卡在 running
        _n3 = _mark_stale(
            "sync_tasks", _stale_ids("sync_tasks", "last_run_at"),
            "status='failed', last_status='failed', "
            "message='服务重启，同步中断（启动自愈自动标记）'")
        _n4 = _mark_stale(
            "db_migration_plans",
            _stale_ids("db_migration_plans", "created_at",
                       ("checking", "migrating", "verifying")),
            "status='failed', error_msg='服务重启，迁移中断（启动自愈自动标记）', "
            "finished_at=datetime('now','localtime')")
        if _n1 or _n2 or _n3 or _n4:
            logging.getLogger("aidbm").warning(
                "启动自愈：清理遗留 running 记录 备份=%s 恢复=%s 同步=%s 迁移=%s"
                "（存活 worker=%s）", _n1, _n2, _n3, _n4, len(_rr.alive_workers()))
    except Exception:
        pass
    # RBAC 启动种子：users 表为空时建首个 admin（兼容老部署）
    try:
        from core import rbac as _rbac
        u = _rbac.seed_admin_if_empty()
        if u:
            print(f"[startup] rbac: 已就绪内置管理员 {u.get('username')} (role={u.get('role')})")
        if _rbac.default_admin_password_in_use():
            _warn = ("[安全告警] 内置超管仍在使用出厂口令 admin/admin123："
                     "请在「用户管理」修改，或设置 WEB_PASSWORD 环境变量、"
                     "或为首次部署启用 AIDBM_RANDOM_ADMIN_PASSWORD 环境变量")
            print("[startup] rbac: " + _warn)
            logging.getLogger("aidbm").warning(_warn)
    except Exception as e:
        print(f"[startup] rbac 初始化失败（不影响主流程）: {e}")
    # 本地备份存储位置（L1 落点）：界面配置 > 环境变量/config.json > 默认（程序目录）
    config.load_backup_root_from_db()
    # 可插拔数据库适配器：把 db_adapters 表中所有 enabled=1 的项注入引擎注册表
    try:
        from core import db_adapters
        n = db_adapters.register_all()
        if n:
            print(f"[startup] db_adapters: 已注册 {n} 个自定义适配器")
    except Exception as e:
        print(f"[startup] db_adapters 初始化失败（不影响内置引擎）: {e}")
    # 首屏注入 META：把「数据库类型 / 显示名 / 默认端口」直接渲染进页面。
    # 修复的真实缺陷：META 原先只由 app.js 在 DOMContentLoaded 里 await
    # /api/meta 后填充，比它先执行的页面脚本（static/js/sync.js 用
    # BKP.fillDbTypeSelect）拿到空数组，导致「数据同步」的类型下拉常年为空、
    # 「数据迁移」只能硬编码两个类型。渲染期注入后首屏即可用，且与接口同源
    # （都走 api.system.build_meta，不会两处漂移）。
    def _has_ai_agent():
        """AI 智能助手为可选交付：模块/页面文件任一缺失即视为未交付。"""
        import os as _os
        return (_os.path.exists(_os.path.join(app.root_path, "api", "ai_agent.py"))
                and _os.path.exists(_os.path.join(app.root_path, "templates", "agent.html")))

    @app.context_processor
    def _inject_bkp_meta():
        # 品牌设置（Logo / 名称 / 首页大标题）：注入失败回落到内置默认，
        # 任何情况下页面都能渲染（自定义只影响观感，不该阻断登录/首页）。
        try:
            from core import brand as _brand_mod
            _brand = _brand_mod.get_brand()
        except Exception as e:  # noqa: BLE001
            print(f"[startup] 品牌设置读取失败（回落默认）: {e}")
            _brand = {"name": "AIDBM", "title": "仪表看板",
                      "login_logo": "", "sidebar_logo": "",
                      "has_login_logo": False, "has_sidebar_logo": False,
                      "defaults": {"name": "AIDBM", "title": "仪表看板"},
                      "max_bytes": 2 * 1024 * 1024, "max_text_len": 32}
        try:
            from api.system import build_meta
            from core import license as license_mod
            return {"bkp_meta": build_meta(),
                    "platform_version": config.PLATFORM_VERSION,
                    "has_ai_agent": _has_ai_agent(),
                    "license_info": license_mod.get_license_info(),
                    # 全类型显示名（巡检/报表/记录页共用，避免页面显示 object_storage 这类原始 key）
                    "db_type_names": dict(config.DB_DISPLAY_NAMES),
                    "brand": _brand}
        except Exception as e:  # noqa: BLE001 - 注入失败不能影响页面渲染
            print(f"[startup] bkp_meta 注入失败（前端将回退到 /api/meta）: {e}")
            return {"bkp_meta": {},
                    "platform_version": config.PLATFORM_VERSION,
                    "has_ai_agent": _has_ai_agent(),
                    "license_info": {},
                    "db_type_names": dict(config.DB_DISPLAY_NAMES),
                    "brand": _brand}

    app.config["BACKUP_ROOT"] = str(config.get_backup_root())
    _root_info = config.backup_root_info()
    _store_log = db.get_logger("app")
    _store_log.info("[存储] 本地备份目录: %s（来源：%s）",
                    _root_info["path"], _root_info["source_label"])
    if _root_info["persistence"]["level"] == "warn":
        _store_log.warning("[存储] %s", _root_info["persistence"]["message"])
    # Docker 部署检查：备份目录落在容器可写层（无卷挂载）→ 数据随容器销毁
    try:
        from core import platform_env
        if platform_env.in_docker():
            _mounts = platform_env._parse_mountinfo()
            if not any(
                    _root_info["path"].rstrip("/") == m.rstrip("/")
                    or _root_info["path"].rstrip("/").startswith(m.rstrip("/") + "/")
                    for m, _src in _mounts):
                _store_log.warning(
                    "[存储] 检测到 Docker 容器内运行，但备份目录 %s 未挂载卷——"
                    "容器删除/重建后备份将全部丢失！请 docker run 时加 "
                    "-v <宿主机目录>:/data，或把备份存储位置改到已挂载目录。",
                    _root_info["path"])
    except Exception as _pe:  # noqa: BLE001 - 检查失败不影响启动
        _store_log.info("[存储] Docker 环境检查跳过: %s", _pe)

    # 存储落点安全评估：结论写进系统日志（日志中心可见），并供首页/设置页展示。
    # critical = 容器可写层 + 已有备份产物（容器重建即丢真实数据）。
    try:
        from core import storage_safety as _ss
        _safety = _ss.startup_check()
        if _safety.get("severity") in ("critical", "warning"):
            _store_log.warning("[存储安全] %s", _safety.get("message"))
    except Exception as _se:  # noqa: BLE001
        _store_log.info("[存储] 落点安全评估跳过: %s", _se)

    @app.after_request
    def _security_headers(resp):
        # 安全响应头（CSP 允许同源 + 内联脚本/样式，兼顾现有页面）
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("X-XSS-Protection", "1; mode=block")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'"
            "; style-src 'self' 'unsafe-inline'; img-src 'self' data: "
            "blob:; font-src 'self' data:; connect-src 'self'",
        )
        # HTML 页面禁缓存（2026-11-04 用户反馈：报表中心改完仍显示旧页面）：
        # 模板是动态页面，页面壳被浏览器缓存会导致服务端模板修复
        # （如"进入页面自动加载"）对用户永远不生效。静态资源有独立
        # ?v= 缓存戳，不受影响。
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/html" in ctype and request.method == "GET":
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            resp.headers["Pragma"] = "no-cache"
            resp.headers["Expires"] = "0"

        # ---- 第三方前端库（/static/vendor）预压缩 + 长缓存 ----
        # 走 nginx gzip_static 同类做法：优先返回同名 .gz
        # （Content-Encoding: gzip），并给出 immutable 长缓存。
        # 只作用于 /static/vendor/ —— 其它静态资源仍依赖 ?v= 缓存戳，行为不变。
        try:
            p = request.path or ""
            if (resp.status_code == 200 and request.method == "GET"
                    and p.startswith("/static/vendor/")
                    and p.endswith((".js", ".css"))):
                resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
                resp.headers["Vary"] = "Accept-Encoding"
                if "gzip" in (request.headers.get("Accept-Encoding") or "").lower():
                    gz_rel = p[len("/static/"):] + ".gz"
                    gz_path = os.path.join(app.static_folder, gz_rel)
                    if os.path.isfile(gz_path):
                        with open(gz_path, "rb") as fh:
                            raw = fh.read()
                        resp.direct_passthrough = False
                        resp.set_data(raw)
                        resp.headers["Content-Encoding"] = "gzip"
                        resp.headers["Content-Length"] = str(len(raw))
                        resp.headers.pop("ETag", None)
        except Exception:  # noqa: BLE001
            # 压缩是纯优化：任何异常都不该影响静态资源正常返回
            pass
        return resp

    # API 双前缀注册（差异 G5）：
    #   /api/v1  规范路径（契约冻结，见 docs/api_conventions.md）
    #   /api     兼容路径（响应带 Deprecation/Link 头，行为完全一致）
    # 同一个蓝图注册两次，视图函数只有一份实现，不存在两套逻辑漂移。
    app.register_blueprint(api_bp)
    app.register_blueprint(api_bp, url_prefix=api_contract.V1_PREFIX, name="api_v1")

    # ------------------------- 全局 API 异常处理 -------------------------
    # 统一把未捕获异常转为 JSON（/api 路径），避免裸 HTML 500；
    # 唯一约束冲突 → 409，其余 → 500 + 可读信息（含日志），页面路由不受影响。
    # 响应体统一为三段式（code/message/details，保留历史 error 字段）。
    @app.errorhandler(Exception)
    def _global_error_handler(e):
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            if request.path.startswith("/api/"):
                code = error_codes.code_for_status(e.code or 500)
                return jsonify(error_codes.make_payload(
                    code, e.description or e.name)), e.code
            return e
        try:
            app.logger.exception("未处理异常 [%s %s]: %s",
                                 request.method, request.path, e)
        except Exception:
            pass
        msg = str(e) or e.__class__.__name__
        try:
            # 异常文本可能含连接串/口令，回显客户端前统一脱敏
            from core.logging_setup import mask_secrets
            msg = mask_secrets(msg)
        except Exception:
            pass
        if e.__class__.__name__ == "IntegrityError" or "UNIQUE constraint" in msg \
                or "Duplicate entry" in msg:
            return jsonify(error_codes.make_payload(
                "AIDBM-1006", f"数据冲突（记录已存在或唯一字段重复）：{msg[:200]}")), 409
        return jsonify(error_codes.make_payload(
            "AIDBM-5001", f"服务器内部错误: {msg[:300]}")), 500

    # ------------------------- 鉴权 -------------------------
    @app.route("/login", methods=["GET", "POST"])
    def login_page():
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            u = (request.form.get("username") or data.get("username") or "").strip()
            p = request.form.get("password") or data.get("password") or ""
            ip = request.remote_addr or "unknown"
            is_json = request.headers.get("Content-Type", "").startswith("application/json")
            # 暴力破解防护：连续失败达到上限后锁定该 IP
            if _login_locked(ip):
                remain = config.LOGIN_LOCK_MINUTES
                if is_json:
                    return jsonify({"error": f"登录失败次数过多，IP 已被锁定，请 {remain} 分钟后再试"}), 429
                return render_template("login.html",
                                       error=f"登录失败次数过多，IP 已被锁定，请 {remain} 分钟后再试")
            # RBAC：优先 users 表（PBKDF2），回退 config 内置账号
            user_row = None
            try:
                import core.rbac as rbac
                # 启动种子（首次部署 users 表为空时建超管）
                rbac.seed_admin_if_empty()
                # 三员配套：账号级锁定检查（连续失败达阈值锁 15 分钟）
                locked, remain = rbac.account_locked(u)
                if locked:
                    if is_json:
                        return jsonify({"error":
                            f"账号已被锁定（连续登录失败），请 {max(1, remain // 60) + 1} 分钟后再试"}), 429
                    return render_template("login.html",
                        error=f"账号已被锁定（连续登录失败），请 {max(1, remain // 60) + 1} 分钟后再试")
                user_row = rbac.get_by_username(u, include_disabled=False)
                if user_row:
                    if not rbac.verify_password(p, user_row.get("password_hash") or ""):
                        rbac.record_login_failure(u)
                        user_row = None
            except Exception:
                user_row = None
            # 回退：config 内置账号（仅当 users 表无同名用户）
            if not user_row:
                try:
                    import core.rbac as rbac
                    if rbac.verify_builtin(u, p):
                        user_row = {"id": 0, "username": u,
                                    "display_name": u or "内置管理员",
                                    "role": "admin"}
                except Exception:
                    pass
            if user_row:
                _LOGIN_ATTEMPTS.pop(ip, None)
                # 标准化 session：dict 结构便于权限校验
                session["user"] = {
                    "id": user_row.get("id", 0),
                    "username": user_row.get("username") or u,
                    "display_name": user_row.get("display_name") or u,
                    "role": user_row.get("role") or "admin",
                }
                session.permanent = True
                # 首次登录口令治理：默认关闭，仅显式开启时把账号锁在改密流程。
                must_change = bool(user_row.get("must_change_password"))
                try:
                    from core import rbac as _rbac_policy
                    if must_change and _rbac_policy.force_password_change_enabled():
                        session["pwd_change_required"] = 1
                    else:
                        session.pop("pwd_change_required", None)
                except Exception:
                    pass
                # 记录登录（仅 DB 用户；内置账号无 id）
                try:
                    if user_row.get("id"):
                        import core.rbac as rbac
                        rbac.record_login(user_row["id"], ip)
                        rbac.reset_login_failures(user_row.get("username") or u)
                except Exception:
                    pass
                if is_json:
                    return jsonify({"ok": True, "user": session["user"],
                                    "must_change_password": must_change,
                                    "password_change_required":
                                        bool(session.get("pwd_change_required"))})
                # 登录后进入经典控制台首页（仪表盘）。
                # 若带安全的 next（站内相对路径）则优先回原页。
                _nx = (request.args.get("next") or "").strip()
                if _nx.startswith("/") and not _nx.startswith("//"):
                    return redirect(_nx)
                return redirect(url_for("dashboard_page"))
            _register_login_fail(ip)
            if is_json:
                return jsonify({"error": "用户名或密码错误"}), 401
            return render_template("login.html", error="用户名或密码错误")
        return render_template("login.html")

    @app.route("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login_page"))

    @app.route("/brand/asset/<kind>")
    def brand_asset(kind):
        """品牌 Logo 图片（登录页左侧也要显示，故不要求登录）。

        自定义图存 instance/brand/（持久化目录），不走 static/——冻结包与
        容器镜像里的 static 是只读的。未设置或文件缺失返回 404，模板侧
        回落内置图标（不出现裂图占位）。
        """
        from core import brand as _brand_mod
        path = _brand_mod.asset_file(kind)
        if not path:
            return ("", 404)
        resp = send_file(str(path), mimetype=_brand_mod.asset_mime(kind))
        # URL 已带 ?v=<ts> 版本戳，浏览器可缓存单日内复用
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    # ------------------------- 新版 SPA（/ui）托管 -------------------------
    # 仅读取 static/spa 下已构建产物；不改变任何 /api 端点/逻辑，旧页面路由全部保留。
    _spa_dir = os.path.join(app.static_folder or "static", "spa")
    _spa_index = os.path.join(_spa_dir, "index.html")

    def _spa_index_response():
        if not os.path.isfile(_spa_index):
            return ("AIDBM 前端尚未构建：请在 backup-platform/frontend 执行 pnpm build:spa", 404)
        resp = send_file(_spa_index, mimetype="text/html")
        # HTML 壳不缓存，保证重新构建后立即生效
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp

    @app.route("/ui")
    def ui_entry():
        # vue-router 使用 base=/ui/：统一补尾斜杠，避免前缀剥离失败
        return redirect("/ui/", code=302)

    @app.route("/ui/")
    def ui_index():
        return _spa_index_response()

    @app.route("/ui/<path:asset>")
    def ui_asset(asset):
        # 1) 真实静态资源（jse/、css/、图片、favicon 等）
        safe = os.path.normpath(asset).replace("\\", "/")
        if safe in (".", "..") or safe.startswith("../") or os.path.isabs(safe):
            return ("Not found", 404)
        candidate = os.path.join(_spa_dir, *safe.split("/"))
        if os.path.isfile(candidate):
            return send_from_directory(_spa_dir, safe)
        # 2) 带扩展名的资源缺失直接 404（不能把 JS/CSS 请求回退成 HTML）
        if os.path.splitext(safe)[1]:
            return ("Not found", 404)
        # 3) 其余视为 SPA 前端路由（history 模式）→ 回退 index.html
        return _spa_index_response()

    # ------------------------- 页面 -------------------------
    @app.route("/")
    @login_required
    def dashboard_page():
        return render_template("dashboard.html", page="dashboard")

    @app.route("/tasks")
    @login_required
    def tasks_page():
        # 类型下拉改为按**已注册引擎**渲染：此前是静态写死 13 项，
        # 引擎扩到 49 类后新类型在表单里根本选不到（2026-11-28 发现）。
        from core.engines import engine_meta_map, supported_types
        _groups = [
            ("数据库（含国产/云数据库）", [
                t for t in supported_types()
                if t not in ("file", "synology", "object_storage", "docker",
                             "k8s", "vm", "os", "ndmp")]),
            # NAS：文件级（file/synology）+ NDMP 带外（厂商 NAS 设备）
            ("文件 / NAS", ["file", "synology", "ndmp"]),
            ("对象存储", ["object_storage"]),
            ("容器化负载", ["docker", "k8s"]),
        ]
        _meta = engine_meta_map()
        _opts = []
        for gname, types in _groups:
            items = []
            for t in types:
                m = _meta.get(t) or {}
                label = m.get("display_name") or t
                desc = (m.get("description") or "").strip()
                items.append({"value": t, "label": label,
                              "desc": desc[:80]})
            if items:
                _opts.append({"group": gname, "items": items})
        return render_template("tasks.html", page="tasks", db_type_groups=_opts)

    @app.route("/records")
    @login_required
    def records_page():
        return render_template("records.html", page="records")

    @app.route("/restore")
    @login_required
    def restore_page():
        return render_template("restore.html", page="restore")

    @app.route("/object_storage")
    @login_required
    def object_storage_page():
        """对象存储备份（一级菜单）。

        与「数据库备份 / 文件备份」并列：对象存储此前只有后端引擎与接口，
        备份入口藏在通用任务表单的类型下拉里，用户找不到、也看不到桶级能力
        （桶浏览、预扫描、对象清单）。本页把这条链路单独呈现。
        """
        return render_template("object_storage.html", page="object_storage")

    @app.route("/settings")
    @login_required
    def settings_page():
        return render_template("settings.html", page="settings")

    @app.route("/logs")
    @login_required
    def logs_page():
        return render_template("logs.html", page="logs")

    @app.route("/hosts")
    @login_required
    def hosts_page():
        """主机纳管（独立一级菜单）：SSH 凭据 / 已装 Agent 主机，供各类备份任务复用执行通道。"""
        return render_template("hosts.html", page="hosts")

    @app.route("/file_backup")
    @login_required
    def file_backup_page():
        return render_template("file_backup.html", page="file_backup", test_record_category="storage")

    @app.route("/file-sync")
    @login_required
    def file_sync_page():
        """文件实时同步（原文件备份页内嵌卡片，独立成「实时备份」二级菜单）。"""
        return render_template("file_sync.html", page="file_sync")

    @app.route("/win-protect")
    @login_required
    def win_protect_page():
        """Windows 客户端防护（Defender 受控文件夹访问 / NTFS 拒绝删除）。"""
        return render_template("win_protect.html", page="win_protect")

    @app.route("/volume_cdp")
    @login_required
    def volume_cdp_page():
        """卷级持续保护：周期快照（CDC 差分，RPO=周期）与 IO 级
        （dm-thin 快照 + thin_delta 块差异，RPO 可到 1s）两种模式。"""
        return render_template("volume_cdp.html", page="volume_cdp")

    @app.route("/synology")
    @login_required
    def synology_page():
        """群晖 DSM 全面纳管：设备/探活/共享文件夹资产/一键全量+增量备份任务。"""
        return render_template("synology.html", page="synology")

    @app.route("/remote-pull")
    @login_required
    def remote_pull_page():
        """兼容旧入口：异地容灾拉取已并入「容灾链路」页的标签页。

        后端 API / 表 / 调度完全不变，仅收敛重复菜单与重复页面入口。
        """
        args = request.args.to_dict(flat=True)
        args["tab"] = "remote-pull"
        return redirect(url_for("dr_link_page", **args))

    @app.route("/netdev")
    @login_required
    def netdev_page():
        """网络设备配置备份（交换机 / 路由器 / 防火墙，自定义指令，SSH 探测与远程 FTP 存储）。"""
        return render_template("netdev.html", page="netdev")

    @app.route("/file-migrate")
    @login_required
    def file_migrate_page():
        """文件迁移（「数据迁移」二级菜单）：主机间目录对拷 + 一致性校验。"""
        return render_template("file_migrate.html", page="file_migrate")

    @app.route("/sync")
    @login_required
    def sync_page():
        return render_template("sync.html", page="sync")

    @app.route("/restore_records")
    @login_required
    def restore_records_page():
        return render_template("restore_records.html", page="restore_records")

    @app.route("/deploy")
    @login_required
    def deploy_page():
        # 部署类型下拉按「**真的能部署**的类型」渲染：此前写死 9 项，
        # 而同族库（MariaDB/Percona/瀚高/Vastbase/MogDB…）复用同一套初始化
        # 命令、完全可部署，写死就让用户选不到（2026-11-29）。
        from core.deploy import deployable_types

        _groups = [
            ("MySQL 系", ["mysql", "mariadb", "percona", "tdsql_mysql",
                          "gbase", "polardb_mysql", "hotdb"]),
            ("PostgreSQL 系", ["postgresql", "highgo", "vastbase", "uxdb",
                               "antdb", "fusiondb", "sgrbdpg", "polardb_pg",
                               "tdsql_pg"]),
            ("openGauss 系", ["opengauss", "mogdb"]),
            ("国产/商业库", ["oracle", "kingbase", "dameng"]),
            ("NoSQL", ["redis", "mongodb"]),
        ]
        _ok = set(deployable_types())
        _groups = [(g, [t for t in ts if t in _ok]) for g, ts in _groups]
        _groups = [(g, ts) for g, ts in _groups if ts]
        # 显示名统一取引擎元数据（避免模板里出现未定义变量）
        from core.engines import engine_meta_map
        _meta = engine_meta_map()
        _labels = {t: ((_meta.get(t) or {}).get("display_name") or t)
                   for _g, ts in _groups for t in ts}
        return render_template("deploy.html", page="deploy",
                               deploy_type_groups=_groups,
                               deploy_type_labels=_labels)

    @app.route("/vdb")
    @login_required
    def vdb_page():
        # 2026-11-27 合并到克隆服务页：克隆库（VDB）列表已并入 /clone 下方区块，
        # 旧入口保留 302 兼容书签与外部链接，不再单独占一个菜单。
        return redirect("/clone")

    @app.route("/drills")
    @login_required
    def drills_page():
        return render_template("drills.html", page="drills")

    @app.route("/inspection")
    @login_required
    def inspection_page():
        return render_template("inspection.html", page="inspection")

    @app.route("/monitor")
    @login_required
    def monitor_center_page():
        """备份任务监控中心（作业健康/连续失败/未按计划执行/RPO 逾期，对标 Commvault/Veeam 作业监控）。"""
        return render_template("monitor_center.html", page="monitor")

    @app.route("/screen")
    @login_required
    def screen_page():
        """运维大屏（只读，10 秒自动刷新，适合监控室投屏）。"""
        return render_template("screen.html")

    @app.route("/reports")
    @login_required
    def reports_page():
        return render_template("reports.html", page="reports")

    @app.route("/storage")
    @login_required
    def storage_page():
        return render_template("storage.html", page="storage")

    @app.route("/tape")
    @login_required
    def tape_page():
        return render_template("tape.html", page="tape")

    @app.route("/protection")
    @login_required
    def protection_page():
        return render_template("protection.html", page="protection")

    @app.route("/ransomware")
    @login_required
    def ransomware_page():
        return render_template("ransomware.html", page="ransomware")

    @app.route("/migration")
    @login_required
    def migration_page():
        return render_template("migration.html", page="migration")

    @app.route("/clone")
    @login_required
    def clone_page():
        return render_template("clone.html", page="clone")

    @app.route("/dr-link")
    @login_required
    def dr_link_page():
        return render_template("drlink.html", page="dr-link")

    @app.route("/storage-media")
    @login_required
    def storage_media_page():
        """存储介质统一总览：所有介质 + 状态 + 用量 + 最近备份。"""
        return render_template("storage_media.html", page="storage-media")

    @app.route("/dr")
    @login_required
    def dr_overview_page():
        """容灾总览：链路健康 / RPO / 最近切换 RTO / 演练合规。"""
        return render_template("dr_overview.html", page="dr")

    @app.route("/dr-switch")
    @login_required
    def dr_switch_page():
        """一键切换：预检 → 确认 → 执行 → 步骤实时进度 → RTO 结果。"""
        return render_template("dr_switch.html", page="dr-switch")

    @app.route("/runbook")
    @login_required
    def runbook_page():
        """恢复剧本编排：一键执行 / 审批闸 / RTO 计时。"""
        return render_template("runbook.html", page="runbook")

    @app.route("/dr-inspection")
    @login_required
    def dr_inspection_page():
        """容灾巡检：环境健康/复制状态/DNS 运行，定时巡检与报表导出。"""
        return render_template("dr_inspection.html", page="dr-inspection")

    @app.route("/agent")
    @login_required
    def agent_page():
        import os as _os
        if not _os.path.exists(_os.path.join(app.root_path, "templates", "agent.html")):
            from flask import abort
            abort(404)
        return render_template("agent.html", page="agent")

    @app.route("/agentless")
    @login_required
    def agentless_page():
        """无 Agent 接入面板：任务本次通道/侵入等级 + 目标端免装取证。"""
        return render_template("agentless.html", page="agentless")

    @app.route("/integration")
    @login_required
    def integration_page():
        """接口对接中心：主动拉取 / 主动推送外部接口日志，含测试功能。"""
        return render_template("integration.html", page="integration")

    @app.route("/alert")
    @login_required
    def alert_page():
        return render_template("alert.html", page="alert")

    @app.route("/datamining")
    @login_required
    def datamining_page():
        return render_template("datamining.html", page="datamining")

    @app.route("/ai_backup")
    @login_required
    def ai_backup_page():
        return render_template("ai_backup.html", page="ai_backup")

    @app.route("/rag_backup")
    @login_required
    def rag_backup_page():
        """RAG备份（独立一级菜单）：多向量库快照 + 配置指纹 / 质量基线 / 异机恢复校验。"""
        return render_template("rag_backup.html", page="rag_backup")

    @app.route("/realtime")
    @login_required
    def realtime_page():
        """实时备份（CDC + CDP 合一）：PITR 恢复点时间轴 + 行级变更捕获与回放。"""
        return render_template("realtime.html", page="realtime")

    @app.route("/rt-timeline")
    @login_required
    def rt_timeline_page():
        """兼容旧入口：实时备份已与 CDC 合并到 /realtime（保留 task_id 等深链参数）。"""
        args = request.args.to_dict(flat=True)
        args.setdefault("tab", "rt")
        return redirect(url_for("realtime_page", **args))

    @app.route("/plugins")
    @login_required
    def plugins_page():
        """备份依赖插件管理（一键安装 xtrabackup / percona / mariabackup / pgbackrest 等）。"""
        return render_template("plugins.html", page="plugins")

    @app.route("/os-backup")
    @login_required
    def os_backup_page():
        return render_template("os_backup.html", page="os_backup", test_record_category="system")

    @app.route("/test-records")
    @login_required
    def test_records_page():
        return render_template("test_records.html", page="test_records")

    @app.route("/container")
    @login_required
    def container_page():
        """容器 / K8s 备份：Docker 容器（镜像+运行配置+命名卷）与 K8s 命名空间
        （资源对象+PVC 数据）的任务、恢复点与产物明细。"""
        return render_template("container.html", page="container")

    @app.route("/sql-export")
    @login_required
    def sql_export_page_view():
        """平台侧 SQL 导出：只读取数导出为 CSV/TSV/SQL（服务端游标分批）。"""
        return render_template("sql_export.html", page="sql_export")

    @app.route("/vm")
    @login_required
    def vm_page():
        """虚拟机备份：虚拟化平台纳管 → 保护策略 → 恢复点（PITR）→ 还原 / 克隆 / 恢复验证。"""
        from core.test_records import list_runs
        evidence = list_runs(category="vm", size=1)
        from core import models as vm_models
        return render_template("vm.html", page="vm", test_count=evidence["total"],
                               evidence_default=bool(evidence["total"] and not vm_models.list_vm_hypervisors()))

    @app.route("/db-adapters")
    @login_required
    def db_adapters_page():
        """兼容旧入口：数据库类型已并入「数据库备份」页的「数据库类型」标签页。"""
        args = request.args.to_dict(flat=True)
        args["tab"] = "dbtypes"
        return redirect(url_for("tasks_page", **args))

    @app.route("/users")
    @login_required
    def users_page():
        """用户与角色管理（RBAC）。"""
        return render_template("users.html", page="users")

    @app.route("/operations")
    @login_required
    def operations_page():
        """运维运营分析：超长备份 / 超频备份统计与阈值配置、Excel 导出。"""
        return render_template("operations.html", page="operations")

    @app.route("/restore-verify")
    @login_required
    def restore_verify_page():
        """恢复校验策略与恢复测试报告。"""
        return render_template("restore_verify.html", page="restore-verify")

    @app.route("/scan-fs")
    @login_required
    def scan_fs_page():
        """无备份目录扫描恢复：SSH 只读文件系统扫描 + 清单拉回。"""
        return render_template("scan_fs.html", page="scan-fs")

    @app.route("/cdc")
    @login_required
    def cdc_page():
        """兼容旧入口：CDC 已合并到 /realtime 的「CDC 变更捕获与回放」标签页。"""
        args = request.args.to_dict(flat=True)
        args["tab"] = "cdc"
        return redirect(url_for("realtime_page", **args))

    @app.route("/data-compare")
    @login_required
    def data_compare_page():
        """数据对比：验证恢复后的数据与原生产库的一致性。"""
        return render_template("data_compare.html", page="data-compare")

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host=config.WEB_HOST, port=config.WEB_PORT, debug=False)
