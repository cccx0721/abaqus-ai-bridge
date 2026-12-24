# Abaqus/CAE 本地 AI 桥接插件使用说明（多模型通用交接文档）

> **给 AI 助手的说明**：本机已安装并运行标准 Abaqus/CAE GUI 桥接插件。你可以直接通过下方的 CLI 工具或本地 HTTP REST API 实时读写、建模、网格划分、提交计算并刷新用户当前打开的 Abaqus/CAE 三维视口与模型树（全程非阻塞，不卡界面）。

---

## 1. 环境与关键路径

- **目标软件**：Abaqus/CAE 2024 及以上（Windows，内核内置 Python 3；不支持 Abaqus 2023 及更早的 Python 2.7 版本）
- **插件安装目录**：`%USERPROFILE%\abaqus_plugins\abaqus_ai_bridge\`
  - 启动 Abaqus/CAE 后约 1.5 秒自动启动监听；顶部菜单 `Plug-ins -> AI Bridge` 可手动启停或查看状态。
- **会话发现文件（必读）**：`%USERPROFILE%\.abaqus_ai_bridge\session.json`
  - 包含当前实时 `host`、`port`（默认 `18765`，冲突时自动顺延至 `18765~18775`）与随机鉴权 `token`。
- **零依赖通用客户端（推荐直接使用）**：`%USERPROFILE%\.abaqus_ai_bridge\abaqus_ai_client.py`
  - 仅依赖 Python 3 标准库，自动读取 `session.json` 并附带 `X-Bridge-Token` 请求头。
- **零依赖标准 MCP Server（支持 MCP 的客户端优先使用）**：`%USERPROFILE%\.abaqus_ai_bridge\abaqus_mcp_server.py`
  - 提供 `abaqus_ping`、`abaqus_status`、`abaqus_exec`、`abaqus_checkpoint`、`abaqus_rollback`、`abaqus_screenshot`、`abaqus_job_monitor`、`abaqus_reset` 共 8 个标准工具。
- **运行日志**：`%USERPROFILE%\.abaqus_ai_bridge\plugin.log`（满 1 MB 自动轮转）

---

## 2. 最快上手方式：直接调用 CLI 客户端

### 2.1 检查连通性与当前模型状态（建议每次开始前先执行）
```powershell
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" ping
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" status
```

### 2.2 执行单行代码或表达式
```powershell
# 执行语句（将结构化返回值赋给 _result，print 输出会捕获在 stdout）
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" exec "print(list(mdb.models.keys())); _result = len(mdb.models)"

# 求值单个表达式
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" eval "list(mdb.models['Model-1'].parts.keys())"
```

### 2.3 执行多行建模脚本（强烈推荐）
在 Windows PowerShell 中，多行 Python 脚本建议先写入本地 `.py` 文件，再用 `exec-file` 执行，避免命令行引号转义问题（复杂网格等耗时脚本可加 `--timeout <秒>`）：
```powershell
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" exec-file "path\to\script.py"
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" --timeout 300 exec-file "path\to\heavy_mesh.py"
```

### 2.4 自动存档/一键回滚、视口截图与作业监控
```powershell
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" checkpoint "before_partition"
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" checkpoints
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" rollback
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" --checkpoint exec-file "risky_edit.py"
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" screenshot "viewport.png"
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" jobs Job-1
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" openapi
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" reset
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" stop
```

---

## 3. 标准 HTTP REST API 规范

先读取 `%USERPROFILE%\.abaqus_ai_bridge\session.json` 获取 `url` 与 `token`。除 `/ping` 和 `/openapi.json` 外，所有接口必须在请求头携带：

```http
X-Bridge-Token: <session.json 中的 token>
```

| 方法 | 路径 | 鉴权 | 请求体（JSON） | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| `GET` | `/ping` | 否 | 无 | 健康检查，返回 `gui_pid`、`port`、`running` |
| `GET` | `/openapi.json` | 否 | 无 | 标准 OpenAPI 3.0 规范文档 |
| `GET` | `/status` | 是 | 无 | 读取当前 Abaqus `mdb` 与 `session` 实时状态 |
| `GET` | `/jobs` | 是 | 无 | 快速列出所有 `mdb.jobs` 状态 |
| `GET` | `/checkpoints` | 是 | 无 | 列出所有可回滚的 `.cae` 快照存档 |
| `POST` | `/exec` | 是 | `{"code": "...", "mode": "exec"\|"eval", "timeout": 60, "checkpoint_before": false}` | 在内核主线程执行 Python 代码（`checkpoint_before=true` 可自动先存档） |
| `POST` | `/checkpoint` | 是 | `{"action": "create"\|"list"\|"delete", "label": "...", "max_keep": 5}` | 创建、列出或删除滚动 `.cae` 模型快照 |
| `POST` | `/rollback` | 是 | `{"checkpoint_id": null, "restore_original_path": true}` | 一键回滚到最新（或指定 ID）快照并刷新三维视口 |
| `POST` | `/screenshot` | 是 | `{"viewport": null, "output_path": null, "fit_view": false}` | 截取当前三维视口并返回 PNG（base64 + 可选落盘） |
| `POST` | `/job_status` | 是 | `{"job_name": "Job-1", "tail_lines": 40}` | 查询作业状态及 `.log`/`.sta`/`.msg`/`.dat` 末尾日志和多行报错/警告 |
| `POST` | `/reset` | 是 | `{}` | 重置自定义变量命名空间 |
| `POST` | `/stop` | 是 | `{}` | 停止本地桥接服务 |

### `/exec` 返回格式（JSON）
```json
{
  "ok": true,
  "stdout": "print 捕获的标准输出",
  "stderr": "标准错误输出",
  "result": "mode=eval 的表达式结果，或 mode=exec 中赋给 _result 的值",
  "error": null
}
```

---

## 4. 在 Abaqus 内核中写脚本的约定与最佳实践

1. **执行环境与全局变量**：
   - 每次调用都在 Abaqus 内核（`ABQcaeK`）**主线程**执行，完全线程安全；单次调用结束后 GUI 会立刻刷新三维视口与模型树。
   - 默认已注入：`mdb`、`session`、`abaqus`、`abaqusConstants` 全部常量、`caeModules`，每次调用自动刷新 `mdb` 与 `session`。
2. **返回数据给 AI**：将结构化结果赋给 `_result`。
3. **刷新三维视口**：
   ```python
   vp = session.viewports[session.currentViewportName]
   vp.setValues(displayedObject=p)
   vp.view.setValues(session.views['Iso'])
   vp.view.fitView()
   ```
4. **耗时作业不要阻塞 `/exec`**：调用 `job.submit(consistencyChecking=OFF)` 后立即返回，后续轮询 `str(mdb.jobs['Job-1'].status)`。
5. **单位制一致性**：建模前确认一致单位制（如 `mm / N / MPa / tonne` 或 `m / N / Pa / kg`）。
6. **避免误覆盖**：操作前先运行 `status` 检查已有模型与部件。
