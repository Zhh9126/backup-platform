# -*- coding: utf-8 -*-
"""PG 系连接串（libpq DSN）构造与解析。

移植自 ZBackup Agent 的 ``internal/pqdsn``（Go：``escape`` / ``Build``）。

为什么需要：PG / openGauss / Kingbase / GaussDB / Vastbase 的客户端工具
（psql、gsql、kysql、pg_dump、gs_dump、pg_basebackup、gs_basebackup）都吃
libpq 的 ``key=value`` DSN。**密码里带空格、单引号、反斜杠**时，直接
`password=P@ss word` 会被拆成两个参数，工具报「多余的连接参数」或
「认证失败」——运维很难联想到是转义问题（Go 版正是为此专门写了一个包）。

规则（与 libpq 官方一致）：
- 值为空或含空格/制表/换行 → 用单引号包裹；
- 值内 ``\\`` → ``\\\\``，``'`` → ``\\'``。
"""
from typing import Optional

_SPACEY = (" ", "\t", "\r", "\n")


def _escape(v) -> str:
    s = "" if v is None else str(v)
    s = s.replace("\\", "\\\\").replace("'", "\\'")
    if s == "" or any(c in s for c in _SPACEY):
        return "'" + s + "'"
    return s


def build(host: str = "", port: int = 0, user: str = "", password: str = "",
          db_name: str = "", sslmode: str = "disable",
          extra: Optional[dict] = None, connect_timeout: int = 0) -> str:
    """构造 libpq DSN。

    ``extra`` 可传其它 libpq 参数（application_name / options / sslrootcert …），
    值同样按规则转义；``sslmode`` 传空串则不下发该键。
    """
    parts = []
    if host:
        # 多 host 用逗号分隔，此时不能整体加引号（libpq 语义）
        if "," in str(host):
            parts.append("host=%s" % str(host))
        else:
            parts.append("host=" + _escape(host))
    if int(port or 0) > 0:
        parts.append("port=%d" % int(port))
    if user:
        parts.append("user=" + _escape(user))
    if password is not None and password != "":
        parts.append("password=" + _escape(password))
    if db_name:
        parts.append("dbname=" + _escape(db_name))
    if sslmode:
        parts.append("sslmode=" + _escape(sslmode))
    if int(connect_timeout or 0) > 0:
        parts.append("connect_timeout=%d" % int(connect_timeout))
    for k, v in (extra or {}).items():
        if v is None or v == "":
            continue
        parts.append("%s=%s" % (k, _escape(v)))
    return " ".join(parts)


def parse(dsn: str) -> dict:
    """解析 libpq DSN（支持单引号包裹与反斜杠转义），返回 key→value。"""
    out, i, n = {}, 0, len(dsn or "")
    s = dsn or ""
    while i < n:
        while i < n and s[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        j = i
        while j < n and s[j] != "=":
            j += 1
        if j >= n:
            break
        key = s[i:j].strip()
        i = j + 1
        if i < n and s[i] == "'":
            i += 1
            buf = []
            while i < n:
                if s[i] == "\\" and i + 1 < n:
                    buf.append(s[i + 1])
                    i += 2
                    continue
                if s[i] == "'":
                    i += 1
                    break
                buf.append(s[i])
                i += 1
            out[key] = "".join(buf)
        else:
            buf = []
            while i < n and s[i] not in " \t\r\n":
                if s[i] == "\\" and i + 1 < n:
                    buf.append(s[i + 1])
                    i += 2
                    continue
                buf.append(s[i])
                i += 1
            out[key] = "".join(buf)
    return out


def uri(host: str = "", port: int = 0, user: str = "", password: str = "",
        db_name: str = "", sslmode: str = "disable") -> str:
    """构造 URI 形式（部分驱动/工具只吃 URI）。会做百分号编码。"""
    from urllib.parse import quote

    auth = ""
    if user:
        auth = quote(str(user), safe="")
        if password:
            auth += ":" + quote(str(password), safe="")
        auth += "@"
    h = host or "127.0.0.1"
    p = (".x" and (":%d" % int(port))) if int(port or 0) > 0 else ""
    q = ("?sslmode=%s" % sslmode) if sslmode else ""
    return "postgresql://%s%s%s/%s%s" % (auth, h, p,
                                         quote(str(db_name or ""), safe=""), q)


def mask(dsn: str) -> str:
    """把 DSN 里的 password 打码，用于日志/报错（避免口令进日志）。"""
    d = parse(dsn)
    if not d.get("password"):
        return dsn
    d["password"] = "***"
    return " ".join("%s=%s" % (k, _escape(v)) for k, v in d.items())
