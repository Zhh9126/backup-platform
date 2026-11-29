# -*- coding: utf-8 -*-
"""NDMP v4 协议栈回归（报文级，与进程内 mock 服务端真实互通）。

背景：此前 NDMP 只有「调 ndmjob」的适配层，原生协议一句话"未实现（需设备）"。
本模块实现了 XDR + 控制面报文，并用 MockNdmpServer 在回环上真跑一遍握手/
认证/设备画像——这是没有真实 NAS 时唯一能验证协议正确性的方式。

本文件锁住：
1. XDR 编解码（含 4 字节对齐、超长字符串、截断报错）；
2. 消息头打包/解析、序号配对；
3. CONNECT_OPEN + PLAINTEXT/NONE 认证 + GET_HOST_INFO 全流程；
4. 认证失败、端口不通、错误应答时给出可行动原因（不吞错）；
5. 数据面明确拒绝（绝不假装成功）。
"""
import os
import socket
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import pytest  # noqa: E402

from core import ndmp_protocol as P  # noqa: E402


# ------------------------------------------------------------------ XDR
def test_xdr_opaque_alignment():
    assert P.xdr_opaque(b"") == b"\x00\x00\x00\x00"
    assert P.xdr_opaque(b"abc") == b"\x00\x00\x00\x03abc\x00"
    assert P.xdr_string("ab") == b"\x00\x00\x00\x02ab\x00\x00"


def test_xdr_roundtrip_reader():
    payload = (P.xdr_uint(7) + P.xdr_string("订单") + P.xdr_uint(9)
               + P.xdr_opaque(b"xy"))
    r = P.Reader(payload)
    assert r.uint() == 7
    assert r.string() == "订单"
    assert r.uint() == 9
    assert r.opaque() == b"xy"
    assert r.eof()


def test_xdr_reader_truncated_raises():
    with pytest.raises(P.NdmpError) as ei:
        P.Reader(b"\x00\x00").uint()
    assert "截断" in str(ei.value)


def test_header_pack_parse():
    msg = P.build_message(P.MSG_CONNECT_OPEN, b"\x00\x00\x00\x03",
                          sequence=5, reply_sequence=0)
    seq, ts, mtype, rs = P.parse_header(msg)
    assert (seq, mtype, rs) == (5, P.MSG_CONNECT_OPEN, 0)
    with pytest.raises(P.NdmpError):
        P.parse_header(b"\x00\x00")


# ------------------------------------------------------------ mock 互通
def test_connect_auth_and_host_info():
    with P.MockNdmpServer(hostname="nas-171", os_name="ONTAP",
                          os_version="9.12") as srv:
        c = P.NdmpClient("127.0.0.1", srv.port, timeout=5)
        try:
            assert c.connect()["ok"] is True
            assert c.auth_plaintext("root", "ndmp")["auth"] == "plaintext"
            info = c.get_host_info()
            assert info["hostname"] == "nas-171"
            assert info["os"] == "ONTAP"
            assert info["os_version"] == "9.12"
        finally:
            c.close()
    # 服务端确实收到了 CONNECT_OPEN / AUTH / HOST_INFO 三条请求
    assert P.MSG_CONNECT_OPEN in srv.requests
    assert P.MSG_CONNECT_CLIENT_AUTH in srv.requests
    assert P.MSG_CONFIG_GET_HOST_INFO in srv.requests


def test_auth_failure_reports_error():
    with P.MockNdmpServer(accept_user="root", accept_pass="right") as srv:
        c = P.NdmpClient("127.0.0.1", srv.port, timeout=5)
        try:
            c.connect()
            with pytest.raises(P.NdmpError) as ei:
                c.auth_plaintext("root", "wrong")
            assert "认证失败" in str(ei.value)
        finally:
            c.close()


def test_auth_none_when_server_allows():
    with P.MockNdmpServer(require_auth=False) as srv:
        c = P.NdmpClient("127.0.0.1", srv.port, timeout=5)
        try:
            c.connect()
            assert c.auth_none()["ok"] is True
        finally:
            c.close()


def test_config_queries_and_tape_open():
    with P.MockNdmpServer() as srv:
        c = P.NdmpClient("127.0.0.1", srv.port, timeout=5)
        try:
            c.connect()
            c.auth_plaintext("root", "ndmp")
            for fn in (c.get_server_info, c.get_butype_info, c.get_fs_info,
                       c.get_tape_info, c.get_scsi_info):
                assert fn()["ok"] is True
            assert c.tape_open("/dev/nst0", "r")["ok"] is True
            assert c.tape_close()["ok"] is True
        finally:
            c.close()


# ---------------------------------------------------------- 探测与边界
def test_probe_ok_and_reason():
    with P.MockNdmpServer(hostname="mocknas") as srv:
        out = P.probe("127.0.0.1", srv.port, "root", "ndmp", timeout=5)
    assert out["ok"] is True
    assert out["hostname"] == "mocknas"
    assert out["auth"] == "plaintext"


def test_probe_port_closed_gives_actionable_reason():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                       # 立刻关闭 → 端口不可连
    out = P.probe("127.0.0.1", port, timeout=2)
    assert out["ok"] is False
    assert "NDMP" in out["reason"] and "10000" in out["reason"]


def test_data_plane_explicitly_refused():
    c = P.NdmpClient("127.0.0.1", 1, timeout=1)
    with pytest.raises(P.NdmpError) as ei:
        c.data_start_unimplemented()
    assert "数据流" in str(ei.value)


def test_capability_is_honest():
    cap = P.capability()
    assert cap["native_protocol"] is True
    assert any("DATA_START" in x for x in cap["not_implemented"])
    assert "不会假装成功" in cap["note"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
