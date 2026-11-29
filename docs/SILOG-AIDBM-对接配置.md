# SILOG ⇄ AIDBM 日志对接配置（可复用）

> 场景：**SILOG（日志分析系统）通过 HTTP 拉取 AIDBM 平台日志**，做检索/统计/告警。
> 本文所有地址、账号、字段均可照着在新环境复现；现场参考值见「附录 A」。

---

## 1. 拓扑与端口

| 组件 | 默认端口 | 说明 |
|---|---|---|
| SILOG（日志分析系统） | **9993** | FastAPI 服务，代码在 `/log/ailog`，用项目自带 `.venv` 启动 |
| AIDBM 平台 | **8080** | 提供 `GET /api/v1/logs` 供 SILOG 拉取 |
| Elasticsearch（可选） | 9200 | SILOG 的存储底座；AIDBM 也可选地反向外送兜底 |

```
SILOG(133:9993) --HTTP GET /api/v1/logs (Bearer 令牌)--> AIDBM(140:8080)
        │
        └── 入库/分析（可选写入同机 ES 9200）
```

**职责边界**：正常链路是 SILOG 主动来拉；AIDBM 的「外送存储」只是兜底通道，**留空也能正常工作**。

---

## 2. AIDBM 侧配置（要被拉取的一端）

### 2.1 生成接入令牌

页面路径：**接口对接中心 → 采集日志 →（右上）新建对接任务**，或直接建令牌：

```bash
# 平台本机执行（admin 会话）——生成后明文只显示一次
curl -s -XPOST http://127.0.0.1:8080/api/tokens \
     -H 'Content-Type: application/json' \
     -d '{"name":"silog-133"}'
```

或用页面：**系统设置 → API 令牌**，名字建议 `silog-<对端IP>`，便于审计区分。

### 2.2 给 SILOG 的接口地址（**必须带 `format=lines`**）

```
http://<AIDBM_IP>:8080/api/v1/logs?limit=500&format=lines
```

| 参数 | 必填 | 说明 |
|---|---|---|
| `format=lines` | **是** | 每条日志压成一行文本。不加则返回结构化 JSON 数组，SILOG 的 jsonpath 需改成 `data.logs[*]` 且元素会变成 JSON 字符串（可读性差） |
| `limit` | 否 | 单次条数，默认 500，上限 2000 |
| `since` | 否 | 显式起点（日志 id 或时间戳）。**留空 = 按令牌水位自动续传**（推荐） |
| `level` / `q` | 否 | 级别 / 关键字过滤 |

请求头：

```
Authorization: Bearer bk_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

响应示例（`format=lines`）：

```json
{
  "data": {
    "count": 2,
    "format": "lines",
    "limit": 500,
    "logs": [
      "2026-11-29T22:02:23+08:00 | WARNING | rt.monitor:670 | [实时保护] 任务670 RPO 超出目标：当前 647s > 目标 30s",
      "2026-11-29T22:00:22+08:00 | WARNING | rt.monitor:1280 | [实时保护] 任务1280 RPO 超出目标"
    ],
    "next_since": "68884",
    "next_ts": "2026-11-29T22:02:23+08:00"
  }
}
```

> 行格式固定为 `时间 | 级别 | 来源 | 内容`，便于对端按 `|` 切分做级别/来源统计。

### 2.3 水位续传（重要）

- AIDBM 为**每个令牌**维护 `last_since`；**零参数调用成功后自动推进**。
- 因此 SILOG 侧只需固定 URL，不要自己拼 `since`（拼了就以你传的为准，需自行管理）。
- 拉取失败**不会推进**水位 → 不丢数据；重复拉取用 `_id=aidbm:<日志id>` 幂等。

### 2.4 AIDBM 页面里怎么填

**接口对接中心 → 采集日志 → SILOG 日志分析对接**：

| 字段 | 填法 |
|---|---|
| SILOG 地址 | `http://<SILOG_IP>:9993` ← **是 SILOG 本体，不是 ES 的 9200** |
| 外送存储（可选） | 留空；需要反向兜底时才填 `http://<SILOG_IP>:9200` |
| 索引前缀 / 间隔 / 批次 | 外送时才用（默认 `aidbm-logs` / 5 分钟 / 2000） |

页面「连通自检」会显示：SILOG 里已配几个采集任务、累计入库多少行、是否正在拉取。

---

## 3. SILOG 侧配置（要拉取的一端）

### 3.1 启动服务（首次/重装）

```bash
cd /log/ailog
# 1) 必须监听 0.0.0.0（原代码写死 127.0.0.1，外部连不上）
sed -i 's/host="127.0.0.1", port=port/host="0.0.0.0", port=port/' start.py

# 2) systemd 托管（用项目自带 .venv，系统 python 版本不够）
cat > /etc/systemd/system/silog.service <<'EOF'
[Unit]
Description=SILOG log analytics (port 9993)
After=network.target

[Service]
Type=simple
WorkingDirectory=/log/ailog
ExecStart=/log/ailog/.venv/bin/python /log/ailog/start.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload && systemctl enable --now silog
systemctl is-active silog && ss -lnt | grep 9993
```

账号在 `/log/ailog/config/application.yml`：`auth.admin.account/password`（现场默认 `admin` / `111111`）。

### 3.2 登录拿 JWT

```bash
TOKEN=$(curl -s -XPOST http://127.0.0.1:9993/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"111111"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
```

### 3.3 建采集任务（HTTP 拉 AIDBM）

```bash
curl -s -XPOST http://127.0.0.1:9993/api/collect/task/create \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{
    "task_name": "AIDBM 平台日志（HTTP 拉取）",
    "host_id": 2,
    "source_type": "http",
    "http_url": "http://<AIDBM_IP>:8080/api/v1/logs?limit=500&format=lines",
    "http_method": "GET",
    "http_headers": {"Authorization": "Bearer bk_你的AIDBM令牌"},
    "http_auth_type": "none",
    "http_parse_type": "json",
    "http_json_path": "data.logs[*]",
    "cron_expr": "*/1 * * * *",
    "enable": true,
    "include_keywords": [], "exclude_keywords": [], "alert_keywords": []
  }'
```

**字段必须这样填**（踩坑记录）：

| 字段 | 值 | 为什么 |
|---|---|---|
| `source_type` | `http` | 文件/SSH 类型不适用 |
| `http_url` | 必带 `format=lines` | 否则每条日志是 JSON 对象，可读性差 |
| `http_headers` | `{"Authorization":"Bearer <令牌>"}` | `http_auth_type` 用 `bearer` 也可，但用头更通用 |
| `http_auth_type` | `none` | 令牌已放头里，避免重复 |
| `http_parse_type` | `json` | — |
| `http_json_path` | **`data.logs[*]`** | 写 `data.logs` 只会匹配到数组本身 → 整批压成 1 行 |
| `cron_expr` | `*/1 * * * *` | 每分钟拉一次，水位自动续传 |

更新已有任务用 `PUT /api/collect/task/update`（body 同上 + `task_id`）。

### 3.4 SILOG 侧代码必须打的补丁（否则入库垃圾行）

位置：`/log/ailog/server/service/http_pull_scheduler.py`（约 44–70 行解析段）。原实现：

```python
matches = expr.find(json_data)
if matches:
    logs = [str(match.value) for match in matches]
else:
    logs = [json.dumps(json_data, ensure_ascii=False)]   # ← 把整个响应体当 1 条日志
```

后果：当 AIDBM 本轮**没有新日志**（`{"data":{"logs":[]}}`）时，jsonpath 匹配为空，整包 JSON 会被当成一条日志入库（级别 `UNKNOWN`、来源 `-`）。实测 1054 条里有 174 条是这种垃圾行。

正确实现：

```python
expr = jsonpath_ng.parse(task.http_json_path)
matches = expr.find(json_data)
logs = []
for match in matches:
    value = match.value
    if isinstance(value, (list, tuple)):          # 匹配到数组 → 逐条展开
        for item in value:
            logs.append(item if isinstance(item, str)
                        else json.dumps(item, ensure_ascii=False))
    elif isinstance(value, str):
        logs.append(value)
    else:
        logs.append(json.dumps(value, ensure_ascii=False))
if not logs:
    # 匹配为空 = 本轮没有新数据，绝不能把响应体当日志
    logger.debug("task %s: jsonpath %s 无匹配，本轮跳过", task.id, task.http_json_path)
```

改完：`/log/ailog/.venv/bin/python -m py_compile <文件>` → `systemctl restart silog`。

### 3.5 清理历史垃圾行（升级后做一次）

```bash
systemctl stop silog
cd /log/ailog && .venv/bin/python - <<'PY'
import sqlite3
c = sqlite3.connect("silog.db")
cur = c.execute("delete from log_raw_data where task_id=<任务ID> "
                "and (substr(content,1,1)<>'2' or level='UNKNOWN')")
print("deleted", cur.rowcount)
c.commit()
PY
systemctl start silog
```

> 正常行都以年份 `2` 开头（`2026-...`），所以用「首字符不是 2」即可精准识别历史垃圾行。

---

## 4. 验证清单（两端各一条命令）

```bash
# ① AIDBM 令牌可用（应看到 count>0 与 next_since）
curl -s -H "Authorization: Bearer <令牌>" \
  "http://<AIDBM_IP>:8080/api/v1/logs?limit=3&format=lines" | head -c 400

# ② SILOG 是否在拉、拉了多少
TOKEN=$(curl -s -XPOST http://<SILOG_IP>:9993/api/auth/login \
  -H 'Content-Type: application/json' -d '{"username":"admin","password":"111111"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -s -H "Authorization: Bearer $TOKEN" \
  "http://<SILOG_IP>:9993/api/collect/task/list" \
  | python3 -c 'import sys,json;d=json.load(sys.stdin);\
it=d.get("data") or d; it=it if isinstance(it,list) else it.get("list") or [];\
[print(t["id"],t["task_name"],t.get("total_collect_lines"),t.get("http_url")) for t in it if t.get("source_type")=="http"]'

# ③ AIDBM 侧审计：谁在拉（客户端 UA 应含 httpx）
curl -s -b cookie.txt http://<AIDBM_IP>:8080/api/silog/pull-audit?limit=5
```

预期：② 的 `total_collect_lines` 每分钟增长；③ 出现 `python-httpx/...` 记录。

---

## 5. 排错表

| 现象 | 原因 | 处理 |
|---|---|---|
| SILOG 9993 连不上 | `start.py` 写死 `127.0.0.1`；或端口被残留进程占用 | 改 `0.0.0.0`；`ss -lntp \| grep 9993` 清残留后 `systemctl restart silog` |
| SILOG 启动即退出 | 用系统 python（3.6）跑 3.11 项目 | 必须 `.venv/bin/python start.py` |
| 采集任务 `HTTP拉取失败：All connection attempts failed` | URL 指向了不通的地址（如 `127.0.0.1:8081`） | 改成 AIDBM 实际 IP:8080 |
| 入库条数一直是 1 | `http_json_path` 写成了 `data.logs` | 改为 `data.logs[*]` |
| 入库大量 `UNKNOWN` / 来源 `-` | SILOG 解析补丁没打（空匹配把响应体当日志） | 见 §3.4 |
| 重复入库 | 端上自己拼了 `since` | 去掉，交给令牌水位 |
| AIDBM 页面自检连的是 ES | SILOG 地址填成了 9200 | 填 9993（ES 只在「外送存储」填） |

---

## 附录 A：现场参考值（192.168.220.x）

| 项 | 值 |
|---|---|
| SILOG | `http://192.168.220.133:9993`，账号 `admin` / `111111`，代码 `/log/ailog`，systemd 服务 `silog` |
| AIDBM | `http://192.168.220.140:8080` |
| AIDBM 拉取接口 | `/api/v1/logs?limit=500&format=lines`，令牌名 `silog-133` |
| SILOG 采集任务 | `id=4`，`AIDBM 平台日志（HTTP 拉取）`，`*/1 * * * *`，`data.logs[*]` |
| ES（可选） | `http://192.168.220.133:9200`（集群 `aidbm-test`，7.5.0） |

> 新环境只需替换 IP：AIDBM 侧把「SILOG 地址」改成新 SILOG 的 `:9993`；SILOG 侧把采集任务的 `http_url` 与 `Authorization` 换成新 AIDBM 的地址与令牌。
