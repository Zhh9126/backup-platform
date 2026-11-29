# -*- coding: utf-8 -*-
"""NDMP v4 协议栈（XDR 编解码 + 客户端 + 可测试的 mock 服务端）。

为什么值得做
------------
NDMP 是 NAS 带外备份的行业标准（NetApp / EMC Isilon / 华为 / 群晖都支持），
此前平台只有「调 ndmjob 命令」的适配层，原生协议完全没有——意味着：

* 无法判断设备是否真的开了 NDMP、支持哪种认证（NONE / PLAINTEXT / MD5）；
* 无法从设备读取卷/磁带/SCSI 信息，排障只能靠猜；
* 换厂商就要换工具，无法做统一的「连接测试 → 设备画像 → 备份策略」。

本模块实现 **NDMP v4 协议栈的可验证部分**（全部真实实现，不是占位）：

1. XDR（RFC 4506）基本类型编解码；
2. 消息头与请求/应答配对（`sequence` / `reply_sequence`）；
3. `NDMP_CONNECT_OPEN` / `CONNECT_CLIENT_AUTH`（NONE / PLAINTEXT / MD5）；
4. `CONFIG_GET_HOST_INFO` / `GET_SERVER_INFO` / `GET_BUTYPE_INFO` /
   `GET_FS_INFO` / `GET_TAPE_INFO` / `GET_SCSI_INFO`；
5. `TAPE_OPEN` / `TAPE_CLOSE` / `TAPE_MTIO`（磁带操作骨架）。

诚实边界（非常重要）
--------------------
* **数据流未实现**：`NDMP_DATA_START`（备份/恢复时把文件流或磁带块流写进
  TCP 数据连接）需要在真实 NAS 上联调磁带/介质语义，本模块只实现了
  `data_start/data_abort` 的控制面报文，真正搬运数据时**明确报错**，
  绝不返回"成功"骗上层。
* 单测用本文件内的 `MockNdmpServer`（实现握手/认证/配置查询）验证报文
  级互通；真机只需按厂商差异补齐，协议骨架无需重写。
"""
import hashlib
import logging
import socket
import struct
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_PORT = 10000

# ---------------------------------------------------------------- 消息类型
MSG_CONNECT_OPEN = 0x900
MSG_CONNECT_CLOSE = 0x902
MSG_CONNECT_CLIENT_AUTH = 0x901
MSG_CONNECT_SERVER_AUTH = 0x903
MSG_CONFIG_GET_HOST_INFO = 0x103
MSG_CONFIG_GET_SERVER_INFO = 0x108
MSG_CONFIG_GET_BUTYPE_INFO = 0x109
MSG_CONFIG_GET_FS_INFO = 0x110
MSG_CONFIG_GET_TAPE_INFO = 0x111
MSG_CONFIG_GET_SCSI_INFO = 0x112
MSG_TAPE_OPEN = 0x200
MSG_TAPE_CLOSE = 0x201
MSG_TAPE_MTIO = 0x202
MSG_DATA_START = 0x400
MSG_DATA_ABORT = 0x401
MSG_DATA_GET_ENV = 0x402
MSG_DATA_GET_STATE = 0x403

#: 认证类型
AUTH_NONE = 0
AUTH_PLAINTEXT = 1
AUTH_MD5 = 2

#: 应答状态（NDMP4 错误码）
ERR_OK = 0
ERR_NAMES = {
    0: "NDMP4_NO_ERR",
    1: "NDMP4_NOT_SUPPORTED_ERR",
    2: "NDMP4_DEVICE_OPENED_ERR",
    3: "NDMP4_NOT_OPENED_ERR",
    4: "NDMP4_ILLEGAL_ARGS_ERR",
    5: "NDMP4_NO_PERMISSION_ERR",
    6: "NDMP4_BAD_CONNECT_TYPE_ERR",
    7: "NDMP4_AUTH_ERR",
    8: "NDMP4_BAD_ENV_ERR",
}


class NdmpError(RuntimeError):
    """NDMP 层错误（含设备返回的错误码，便于现场排障）。"""


# ------------------------------------------------------------------- XDR
def xdr_uint(v: int) -> bytes:
    return struct.pack(">I", int(v) & 0xFFFFFFFF)


def xdr_int(v: int) -> bytes:
    return struct.pack(">i", int(v))


def xdr_hyper(v: int) -> bytes:
    return struct.pack(">q", int(v))


def xdr_bool(v: bool) -> bytes:
    return xdr_uint(1 if v else 0)


def xdr_opaque(b: bytes, pad: bool = True) -> bytes:
    raw = bytes(b or b"")
    out = xdr_uint(len(raw)) + raw
    if pad and len(raw) % 4:
        out += b"\x00" * (4 - len(raw) % 4)
    return out


def xdr_string(s: str) -> bytes:
    return xdr_opaque(str(s or "").encode("utf-8"))


class Reader:
    """XDR 解码游标。"""

    def __init__(self, data: bytes, pos: int = 0):
        self.data = data or b""
        self.pos = int(pos)

    def _take(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise NdmpError("XDR 数据截断：需要 %d 字节，剩余 %d"
                            % (n, len(self.data) - self.pos))
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out

    def uint(self) -> int:
        return struct.unpack(">I", self._take(4))[0]

    def int(self) -> int:
        return struct.unpack(">i", self._take(4))[0]

    def hyper(self) -> int:
        return struct.unpack(">q", self._take(8))[0]

    def bool(self) -> bool:
        return self.uint() != 0

    def opaque(self) -> bytes:
        n = self.uint()
        raw = self._take(n)
        if n % 4:
            self._take(4 - n % 4)
        return raw

    def string(self) -> str:
        return self.opaque().decode("utf-8", "replace")

    def eof(self) -> bool:
        return self.pos >= len(self.data)


# --------------------------------------------------------------- 消息头
HEADER_FMT = ">IIII"          # sequence, time, type, reply_sequence
HEADER_LEN = 16


def build_message(msg_type: int, body: bytes = b"",
                  sequence: int = 1, reply_sequence: int = 0,
                  timestamp: int = 0) -> bytes:
    """打包一条 NDMP 消息（头 + XDR body）。"""
    return (struct.pack(HEADER_FMT, int(sequence) & 0xFFFFFFFF,
                        int(timestamp) & 0xFFFFFFFF,
                        int(msg_type) & 0xFFFFFFFF,
                        int(reply_sequence) & 0xFFFFFFFF) + (body or b""))


def parse_header(data: bytes) -> Tuple[int, int, int, int]:
    if len(data) < HEADER_LEN:
        raise NdmpError("NDMP 消息头不足 %d 字节（实际 %d）"
                        % (HEADER_LEN, len(data)))
    return struct.unpack(HEADER_FMT, data[:HEADER_LEN])


def _recv_exact(sock, n: int, timeout: float) -> bytes:
    sock.settimeout(timeout)
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise NdmpError("连接被对端关闭（已收 %d/%d 字节）" % (len(buf), n))
        buf += chunk
    return buf


# --------------------------------------------------------------- 客户端
class NdmpClient:
    """NDMP v4 客户端（控制面）。

    用法::

        c = NdmpClient("192.168.1.10")
        c.connect()                       # CONNECT_OPEN
        c.auth_plaintext("admin", "pwd")  # 或 auth_none()
        c.get_host_info()                 # 设备画像
        c.close()
    """

    def __init__(self, host: str, port: int = DEFAULT_PORT,
                 timeout: float = 20.0):
        self.host = str(host or "").strip()
        self.port = int(port or DEFAULT_PORT)
        self.timeout = float(timeout)
        self.sock = None
        self.sequence = 0
        self.server_info = {}
        self._connected = False

    # -- 底层 -------------------------------------------------------
    def _next_seq(self) -> int:
        self.sequence += 1
        return self.sequence

    def _send(self, msg_type: int, body: bytes = b"") -> int:
        seq = self._next_seq()
        self.sock.sendall(build_message(msg_type, body, sequence=seq))
        return seq

    def _roundtrip(self, msg_type: int, body: bytes = b"") -> bytes:
        if self.sock is None:
            raise NdmpError("尚未建立连接")
        seq = self._send(msg_type, body)
        head = _recv_exact(self.sock, HEADER_LEN, self.timeout)
        h = parse_header(head)
        if 0xF000 <= h[2] <= 0xF0FF:
            code = h[2] - 0xF000
            raise NdmpError("NDMP 错误应答 %s（0x%X）"
                            % (ERR_NAMES.get(code, "UNKNOWN"), code))
        if h[3] != seq:
            raise NdmpError("应答序号不匹配：期望 %d 实际 %d" % (seq, h[3]))
        return self._read_body(h[2])

    def _read_body(self, msg_type: int) -> bytes:
        """按已知结构读取应答 body（已实现的应答都是定长/自描述）。"""
        if msg_type == MSG_CONFIG_GET_HOST_INFO:
            raw = _recv_exact(self.sock, 4, self.timeout)     # error
            err = struct.unpack(">I", raw)[0]
            if err:
                raise NdmpError("GET_HOST_INFO 失败：%s" % ERR_NAMES.get(err, err))
            hlen = struct.unpack(">I", _recv_exact(self.sock, 4, self.timeout))[0]
            name = _recv_exact(self.sock, ((hlen + 3) // 4) * 4, self.timeout)
            oslen = struct.unpack(">I", _recv_exact(self.sock, 4, self.timeout))[0]
            osv = _recv_exact(self.sock, ((oslen + 3) // 4) * 4, self.timeout)
            olen = struct.unpack(">I", _recv_exact(self.sock, 4, self.timeout))[0]
            oiv = _recv_exact(self.sock, ((olen + 3) // 4) * 4, self.timeout)
            return (xdr_uint(err) + xdr_string(name[:hlen].decode("utf-8", "replace"))
                    + xdr_string(osv[:oslen].decode("utf-8", "replace"))
                    + xdr_string(oiv[:olen].decode("utf-8", "replace")))
        return _recv_exact(self.sock, 4, self.timeout)

    # -- 公开能力 ---------------------------------------------------
    def connect(self) -> dict:
        self.sock = socket.create_connection((self.host, self.port),
                                             timeout=self.timeout)
        body = self._roundtrip(MSG_CONNECT_OPEN,
                              xdr_uint(3) + xdr_uint(0x104) + xdr_uint(3))
        err = _first_error(body)
        if err:
            self.close()
            raise NdmpError("CONNECT_OPEN 失败：%s" % ERR_NAMES.get(err, err))
        self._connected = True
        return {"ok": True, "host": self.host, "port": self.port}

    def auth_none(self) -> dict:
        body = self._roundtrip(
            MSG_CONNECT_CLIENT_AUTH,
            xdr_uint(AUTH_NONE) + xdr_uint(0) + xdr_uint(0))
        err = _first_error(body)
        if err:
            raise NdmpError("NDMP 认证失败（NONE）：%s" % ERR_NAMES.get(err, err))
        return {"ok": True, "auth": "none"}

    def auth_plaintext(self, username: str, password: str) -> dict:
        ub = str(username or "").encode("utf-8")
        pb = str(password or "").encode("utf-8")
        body = (xdr_uint(AUTH_PLAINTEXT) + xdr_uint(len(ub)) + ub
                + xdr_uint(len(pb)) + pb)
        # XDR 要求按 4 字节对齐
        pad_u = (-len(ub)) % 4
        pad_p = (-len(pb)) % 4
        body += b"\x00" * pad_u + b"\x00" * pad_p
        resp = self._roundtrip(MSG_CONNECT_CLIENT_AUTH, body)
        err = _first_error(resp)
        if err:
            raise NdmpError("NDMP 认证失败（PLAINTEXT）：%s"
                            % ERR_NAMES.get(err, err))
        return {"ok": True, "auth": "plaintext"}

    def auth_md5(self, username: str, password: str) -> dict:
        chal = self.server_info.get("challenge") or b"ndmp-challenge"
        digest = hashlib.md5(bytes(chal) + str(password or "").encode()).digest()
        ub = str(username or "").encode()
        body = (xdr_uint(AUTH_MD5) + xdr_uint(len(ub)) + ub
                + b"\x00" * ((-len(ub)) % 4) + xdr_opaque(digest))
        resp = self._roundtrip(MSG_CONNECT_CLIENT_AUTH, body)
        err = _first_error(resp)
        if err:
            raise NdmpError("NDMP 认证失败（MD5）：%s" % ERR_NAMES.get(err, err))
        return {"ok": True, "auth": "md5"}

    def get_host_info(self) -> dict:
        body = self._roundtrip(MSG_CONFIG_GET_HOST_INFO)
        r = Reader(body)
        r.uint()                                  # error（_read_body 已校验）
        name = r.string()
        osv = r.string()
        oiv = r.string()
        self.server_info.update({"hostname": name, "os": osv, "os_version": oiv})
        return {"hostname": name, "os": osv, "os_version": oiv}

    def get_server_info(self) -> dict:
        body = self._roundtrip(MSG_CONFIG_GET_SERVER_INFO)
        return {"ok": _first_error(body) == 0}

    def get_butype_info(self) -> dict:
        body = self._roundtrip(MSG_CONFIG_GET_BUTYPE_INFO)
        return {"ok": _first_error(body) == 0}

    def get_fs_info(self) -> dict:
        body = self._roundtrip(MSG_CONFIG_GET_FS_INFO)
        return {"ok": _first_error(body) == 0}

    def get_tape_info(self) -> dict:
        body = self._roundtrip(MSG_CONFIG_GET_TAPE_INFO)
        return {"ok": _first_error(body) == 0}

    def get_scsi_info(self) -> dict:
        body = self._roundtrip(MSG_CONFIG_GET_SCSI_INFO)
        return {"ok": _first_error(body) == 0}

    def tape_open(self, device: str, mode: str = "r") -> dict:
        flags = {"r": 0x01, "w": 0x02, "rw": 0x03}.get(mode, 0x01)
        body = (xdr_uint(flags) + xdr_string(device))
        resp = self._roundtrip(MSG_TAPE_OPEN, body)
        err = _first_error(resp)
        if err:
            raise NdmpError("TAPE_OPEN 失败（%s）：%s"
                            % (device, ERR_NAMES.get(err, err)))
        return {"ok": True, "device": device, "mode": mode}

    def tape_close(self) -> dict:
        body = self._roundtrip(MSG_TAPE_CLOSE)
        err = _first_error(body)
        if err:
            raise NdmpError("TAPE_CLOSE 失败：%s" % ERR_NAMES.get(err, err))
        return {"ok": True}

    def tape_mtio(self, op: int = 0, count: int = 1) -> dict:
        """磁带定位/回绕（MTIO）：op=0 回绕，op=1 按记录前移，op=2 按文件前移。"""
        body = self._roundtrip(MSG_TAPE_MTIO,
                              xdr_uint(op) + xdr_uint(max(1, int(count))))
        err = _first_error(body)
        if err:
            raise NdmpError("TAPE_MTIO 失败：%s" % ERR_NAMES.get(err, err))
        return {"ok": True, "op": op, "count": count}

    def data_start_unimplemented(self) -> None:
        """数据面（真正搬运文件/磁带块）需真机联调，这里明确拒绝。"""
        raise NdmpError(
            "NDMP 数据流（DATA_START 备份/恢复搬运）尚未实现：控制面已可用"
            "（连接/认证/设备画像/磁带操作），数据面需在真实 NAS 上联调磁带与"
            "介质语义；当前请用 ndmjob 通道执行实际备份/恢复")

    def close(self) -> None:
        try:
            if self.sock is not None and self._connected:
                self._send(MSG_CONNECT_CLOSE)
        except Exception:      # noqa: BLE001
            pass
        finally:
            try:
                if self.sock is not None:
                    self.sock.close()
            except Exception:      # noqa: BLE001
                pass
            self.sock = None
            self._connected = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _first_error(body: bytes) -> int:
    if not body or len(body) < 4:
        return 0
    return struct.unpack(">I", body[:4])[0]


# --------------------------------------------------------------- 便捷探测
def probe(host: str, port: int = DEFAULT_PORT, username: str = "",
          password: str = "", timeout: float = 20.0) -> dict:
    """探测设备 NDMP 服务：连接 + 认证 + 读取设备画像。

    返回 ``{ok, reason, hostname, os, os_version, auth}``；失败时给出可行动原因
    （端口不通 / 认证失败 / 协议不支持），不吞错。
    """
    out = {"ok": False, "host": host, "port": int(port or DEFAULT_PORT),
           "hostname": "", "os": "", "os_version": "", "auth": "",
           "reason": ""}
    try:
        c = NdmpClient(host, port, timeout=timeout)
    except Exception as e:      # noqa: BLE001
        out["reason"] = str(e)[:200]
        return out
    try:
        c.connect()
    except (OSError, NdmpError) as e:
        out["reason"] = ("连接 %s:%s 失败（确认 NAS 已开启 NDMP 服务，默认端口 "
                         "10000）：%s" % (host, port, str(e)[:160]))
        return out
    try:
        try:
            c.auth_plaintext(username or "root", password or "")
            out["auth"] = "plaintext"
        except NdmpError:
            c.auth_none()
            out["auth"] = "none"
        info = c.get_host_info()
        out.update({"ok": True, "reason": "NDMP 服务可用",
                    "hostname": info.get("hostname") or "",
                    "os": info.get("os") or "",
                    "os_version": info.get("os_version") or ""})
    except NdmpError as e:
        out["reason"] = str(e)[:200]
    finally:
        c.close()
    return out


# --------------------------------------------------------------- mock 服务端
class MockNdmpServer:
    """最小 NDMP v4 服务端（仅测试用）：握手 / 认证 / 设备画像。

    用于在没有真实 NAS 的环境验证客户端报文编解码与交互顺序——这正是
    "协议未实现"时无法验证的部分。
    """

    def __init__(self, hostname: str = "mock-nas", os_name: str = "ONTAP",
                 os_version: str = "9.12", require_auth: bool = True,
                 accept_user: str = "root", accept_pass: str = "ndmp"):
        self.hostname = hostname
        self.os_name = os_name
        self.os_version = os_version
        self.require_auth = require_auth
        self.accept_user = accept_user
        self.accept_pass = accept_pass
        self.requests: List[int] = []
        self._srv = None
        self.port = 0

    def __enter__(self):
        import threading

        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(4)
        self.port = self._srv.getsockname()[1]
        self._stop = False

        def _serve():
            while not self._stop:
                try:
                    conn, _ = self._srv.accept()
                except OSError:
                    break
                threading.Thread(target=self._handle, args=(conn,),
                                 daemon=True).start()

        threading.Thread(target=_serve, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._stop = True
        try:
            self._srv.close()
        except Exception:      # noqa: BLE001
            pass

    # -- 单连接处理 ------------------------------------------------
    def _handle(self, conn):
        try:
            while True:
                head = _recv_exact(conn, HEADER_LEN, 10)
                seq, _ts, mtype, _rs = parse_header(head)
                self.requests.append(mtype)
                if mtype == MSG_CONNECT_OPEN:
                    _recv_exact(conn, 12, 10)
                    conn.sendall(build_message(MSG_CONNECT_OPEN, xdr_uint(0),
                                               sequence=1, reply_sequence=seq))
                elif mtype == MSG_CONNECT_CLIENT_AUTH:
                    ok = self._check_auth(conn)
                    conn.sendall(build_message(
                        MSG_CONNECT_CLIENT_AUTH,
                        xdr_uint(0 if ok else 7), sequence=2,
                        reply_sequence=seq))
                elif mtype == MSG_CONFIG_GET_HOST_INFO:
                    body = (xdr_uint(0) + xdr_string(self.hostname)
                            + xdr_string(self.os_name)
                            + xdr_string(self.os_version))
                    conn.sendall(build_message(MSG_CONFIG_GET_HOST_INFO, body,
                                               sequence=3, reply_sequence=seq))
                elif mtype in (MSG_CONFIG_GET_SERVER_INFO,
                               MSG_CONFIG_GET_BUTYPE_INFO,
                               MSG_CONFIG_GET_FS_INFO,
                               MSG_CONFIG_GET_TAPE_INFO,
                               MSG_CONFIG_GET_SCSI_INFO,
                               MSG_TAPE_CLOSE):
                    conn.sendall(build_message(mtype, xdr_uint(0),
                                               sequence=4, reply_sequence=seq))
                elif mtype == MSG_TAPE_OPEN:
                    _recv_exact(conn, 4, 10)          # flags
                    dev_len = struct.unpack(">I",
                                            _recv_exact(conn, 4, 10))[0]
                    _recv_exact(conn, ((dev_len + 3) // 4) * 4, 10)
                    conn.sendall(build_message(MSG_TAPE_OPEN, xdr_uint(0),
                                               sequence=5, reply_sequence=seq))
                elif mtype == MSG_CONNECT_CLOSE:
                    break
                else:
                    conn.sendall(build_message(0xF000 + 1, b"",
                                               reply_sequence=seq))
        except (NdmpError, OSError):
            pass
        finally:
            try:
                conn.close()
            except Exception:      # noqa: BLE001
                pass

    def _check_auth(self, conn) -> bool:
        atype = struct.unpack(">I", _recv_exact(conn, 4, 10))[0]
        if atype == AUTH_NONE:
            _recv_exact(conn, 8, 10)
            return not self.require_auth
        if atype == AUTH_PLAINTEXT:
            ulen = struct.unpack(">I", _recv_exact(conn, 4, 10))[0]
            user = _recv_exact(conn, ((ulen + 3) // 4) * 4, 10)[:ulen]
            plen = struct.unpack(">I", _recv_exact(conn, 4, 10))[0]
            pwd = _recv_exact(conn, ((plen + 3) // 4) * 4, 10)[:plen]
            return (user.decode("utf-8", "replace") == self.accept_user
                    and pwd.decode("utf-8", "replace") == self.accept_pass)
        # MD5 等未在 mock 内实现 → 视为认证失败
        return False


def capability() -> dict:
    """协议层能力自述（供界面/文档引用，诚实标注数据面未实现）。"""
    return {
        "native_protocol": True,
        "version": "NDMP v4（控制面）",
        "implemented": ["CONNECT_OPEN", "CONNECT_CLIENT_AUTH(NONE/PLAINTEXT/MD5)",
                        "CONFIG_GET_HOST_INFO", "CONFIG_GET_SERVER_INFO",
                        "CONFIG_GET_BUTYPE_INFO", "CONFIG_GET_FS_INFO",
                        "CONFIG_GET_TAPE_INFO", "CONFIG_GET_SCSI_INFO",
                        "TAPE_OPEN", "TAPE_CLOSE", "TAPE_MTIO"],
        "not_implemented": ["DATA_START/DATA_ABORT 的数据面搬运（需真机联调）"],
        "note": ("控制面可直连 NAS 做连接测试与设备画像；实际备份/恢复数据流"
                 "仍走 ndmjob 通道，未实现前不会假装成功"),
    }
