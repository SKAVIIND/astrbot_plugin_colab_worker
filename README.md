# astrbot_plugin_colab_worker

把 Google Colab 运行时当成 AstrBot 的远程通用 Bash / 文件 / 长任务工作节点。

- 不依赖 Selenium / Playwright，不操作 Colab 网页
- 不对生图、TTS、训练写专用接口，全部走普通 Bash
- 默认不暴露公网：优先使用官方 `colab ssh` 的 SSH-over-WebSocket 通道
- 自动创建、初始化、健康检查、保活、空闲回收、最大时长回收、异常重建
- 默认 `confirm` 安全模式：危险命令需要管理员确认
- 插件加载时自动检查 `colab`（`google-colab-cli`），缺失时自动执行 `pip install google-colab-cli`
- 带 AstrBot 插件专用可视化页面

## 依赖

`requirements.txt`：

```text
google-colab-cli>=0.8.1
asyncssh>=2.14
aiohttp>=3.9
```

注意：

- PyPI 包名是 `google-colab-cli`，但安装后的命令名是 **`colab`**
- `google-colab-cli` 当前要求 Python >= 3.12；AstrBot 容器需满足
- 插件装载后会检测 `colab`；找不到且 `auto_install_colab=true` 时自动 `pip install --upgrade google-colab-cli`
- 插件页面也会显示检测/安装状态、命令路径、版本和安装输出，可手动“重新检查/安装”
- `ssh` 模式使用 `asyncssh` + `colab ssh --proxy-mode`，**不需要**在 AstrBot 容器里安装本地 `ssh` / `ssh-keygen`
- tmux 交互式 shell 依赖 Colab 运行时里存在 `tmux`；不存在时后台任务模式仍可正常使用

## 快速开始

### 1. 安装插件

把本目录放到：

```text
data/plugins/astrbot_plugin_colab_worker/
```

在 AstrBot WebUI 重载插件。插件会自动检查 `colab` 并在缺失时安装。

### 2. 配置认证

推荐 `auth_mode=adc` 或 `service_account`：

```bash
# 容器内 ADC 登录（或挂载已登录的 gcloud 凭据目录）
gcloud auth application-default login \
  --scopes=openid,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/colaboratory
```

服务账号方式：

```text
GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json
```

或在插件配置里填 `service_account_key_path`。插件会传给 `colab --auth adc`。
注意：不是所有 service account 都有 Colab 使用资格，配额与资格仍受 Google 账号策略限制。

也支持 `auth_mode=oauth2`，但首次 OAuth2 需要人工交互式粘贴授权码，不适合无人值守。

### 3. 配置要点

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `proxy_enabled` | `false` | 开启后对 colab 命令和 pip 安装子进程追加代理环境变量 |
| `proxy_url` | `""` | 代理地址，例如 `http://127.0.0.1:7890` 或 `socks5h://127.0.0.1:1080`；支持带账号密码，schema 中 secret=true |
| `proxy_no_proxy` | `127.0.0.1,localhost,host.docker.internal` | 不走代理的地址列表 |
| `colab_cli_path` | `colab` | 可写命令名或绝对路径 |
| `session_name` | `astrbot-worker` | Colab CLI 本地会话名 |
| `gpu_type` | `""` | `""`/`T4`/`L4`/`G4`/`H100`/`A100` |
| `auto_mount_drive` | `true` | 会话启动/重建后自动尝试挂载 Google Drive |
| `drive_mount_path` | `/content/drive` | Drive 挂载路径 |
| `auth_mode` | `adc` | `adc`/`service_account`/`oauth2` |
| `execution_mode` | `ssh` | `ssh`/`daemon`/`cli` |
| `service_host` | `127.0.0.1` | daemon 地址；Tailscale 时填私网地址 |
| `service_port` | `18765` | daemon 端口 |
| `service_api_key` | `""` | daemon API Key，`daemon` 模式必填 |
| `tunnel_mode` | `none` | `none`/`tailscale`/`cloudflared`，默认关闭 |
| `tailscale_auth_key_env` | `TAILSCALE_AUTH_KEY` | 从环境变量读取 Tailscale Auth Key |
| `init_script_path` | `""` | 留空用自带的 `init_colab_worker.py` |
| `keepalive_interval_seconds` | `90` | 心跳间隔 |
| `idle_timeout_minutes` | `30` | 空闲回收 |
| `max_session_minutes` | `300` | 最大会话时长，超时回收并重建 |
| `startup_timeout_seconds` | `180` | 启动/SSH 等待超时 |
| `command_default_timeout_seconds` | `60` | 前台默认超时 |
| `command_max_timeout_seconds` | `600` | 前台最大超时 |
| `max_output_chars` | `20000` | 输出截断上限 |
| `max_upload_mb` / `max_download_mb` | `100` | 文件传输大小限制 |
| `max_concurrent_commands` | `2` | 并发命令上限 |
| `security_mode` | `confirm` | `safe`/`confirm`/`unsafe` |
| `dangerous_command_patterns` | 内置列表 | 危险命令正则 |
| `allowed_commands` | 常用白名单 | `safe` 模式白名单 |
| `admin_notify_target` | `[]` | AstrBot 原生 UMO 选择器，通知会话 |
| `audit_log_path` | 插件数据目录 | JSONL 审计日志 |
| `log_level` | `INFO` | 日志级别 |
| `auto_install_colab` | `true` | 插件加载时自动检查/安装 Colab CLI |

所有敏感配置不要写进代码或日志；`service_api_key`、`proxy_url` 在 schema 中标记 `secret: true`。

### 代理配置

需要代理才能访问 Google Colab 或 PyPI 时：

```text
proxy_enabled = true
proxy_url = http://127.0.0.1:7890
proxy_no_proxy = 127.0.0.1,localhost,host.docker.internal
```

开启后插件会对这些本地子进程注入 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`（及小写形式）和 `NO_PROXY`：

- `colab new/status/stop/upload/download/exec/ssh --proxy-mode`
- `colab ssh --proxy-mode` 的 asyncssh `proxy_command`（用 `env` 包装）
- 插件自动执行 `pip install google-colab-cli` 的安装子进程

代理 URL 不会写入审计或页面配置摘要（只显示开/关和是否已配置）。

### 4. 使用

先对 Bot 说：

```text
先在 Colab 里跑一下 nvidia-smi
```

Bot 会按需调用：

```text
colab_status -> colab_start -> colab_exec -> ...
```

也可以使用命令：

```text
/colab status
/colab health
/colab start [T4]
/colab stop [force]
/colab restart [force]
/colab tasks
/colab logs <task_id> [tail]
/colab kill <task_id> [signal]      # 管理员
/colab approve <approval_id>        # 管理员
/colab deny <approval_id>           # 管理员
/colab install                      # 管理员
/colab audit [tail]                 # 管理员
```

## LLM 工具

- `colab_status`：状态、会话名、连接方式、工作目录、最近活动、空闲剩余、后台任务数量、CLI 安装状态
- `colab_start(gpu_type?, force?)`
- `colab_stop(force?)`：存在后台任务时必须 `force=true`
- `colab_exec(command, cwd?, timeout_seconds?, env?, background?, shell?, max_output_chars?)`
  - 返回 `exit_code`、`stdout`、`stderr`、`duration_ms`、`truncated`、`background_task_id`、`error`
- `colab_shell_start/send/capture/kill`：基于 tmux 的持久 shell（tmux 不可用时返回 `SHELL_UNAVAILABLE`）
- `colab_list_tasks`
- `colab_task_logs(task_id, tail?)`
- `colab_kill_task(task_id, signal?)`
- `colab_upload(local_path, remote_path)`：本地目录白名单 + 大小限制
- `colab_download(remote_path, local_name?)`：保存到插件 downloads 目录，敏感路径/符号链接/超限拒绝
- `colab_health`
- `colab_restart(force?)`

> AstrBot 默认 `tool_call_timeout` 是 120 秒。前台命令超时不要超过这个值；长任务请用 `background=true` 或 shell。

## 插件页面

插件目录提供 `views/colab/index.html`，在 AstrBot WebUI 插件详情页打开“Colab 工作节点”。

页面支持：

- 查看状态机、连接方式、空闲剩余、后台任务数、最近错误
- 启动 / 停止 / 重启 / 健康检查
- 查看并手动检查/安装 `google-colab-cli`
- **Google Colab 登录授权**：点击按钮生成 OAuth2 授权链接、复制链接、粘贴授权码完成登录、清除 OAuth 凭据
- 查看任务列表、日志、终止任务
- 审批/拒绝危险命令
- 查看最近审计
- 配置摘要（不显示密钥明文）

### Google Drive 挂载

页面新增“Google Drive 挂载”卡片：

- 显示当前是否已挂载、挂载路径、流程状态、最近错误
- 点击“挂载 Google Drive”执行官方 `colab drivemount` 流程
- 需要 Drive 授权时页面显示授权链接、复制链接按钮
- 浏览器完成授权后点击“已完成授权，继续挂载”，插件向 CLI 发送回车继续，完成后显示挂载结果
- 可取消当前挂载流程
- 配置 `auto_mount_drive=true` 时，Colab 启动/重建成功后会在后台自动尝试重新挂载；若需要授权，会保留授权链接并通知管理员
- 默认挂载路径 `/content/drive`，可通过 `drive_mount_path` 修改
- 注意：Colab 运行时回收后挂载会消失，插件会在新会话启动时尝试自动重新挂载；Google 授权本身保存在 OAuth 凭据中

### Google Colab 登录授权

页面“Google Colab 登录授权”卡片支持：

1. 点击“跳转 Google 授权登录”，插件调用与 `google-colab-cli` 相同的 OAuth2 远程授权流程生成 `accounts.google.com` 授权链接。
2. 如果浏览器/AstrBot 页面沙箱拦截新标签页，页面会显示授权链接和“复制授权链接”按钮，可粘贴到浏览器打开。
3. 在 Google 页面完成授权后，复制页面显示的授权码，粘贴回插件页面并点击“提交授权码完成登录”。
4. 凭据保存在 `data/plugin_data/astrbot_plugin_colab_worker/home/` 下（权限 0600/0700，不写日志），不提交到仓库。
5. 登录成功后如果当前 `auth_mode` 不是 `oauth2`，需要把 `auth_mode` 改为 `oauth2` 并保存/重载，插件才会用网页 OAuth 登录执行 Colab 命令。
6. `requirements.txt` 包含 `keyrings.alt`，插件在 `auth_mode=oauth2` 时为 `colab` 子进程设置插件私有 `HOME` 和文件式 keyring 后端，避免无桌面 keyring 环境下 OAuth token 丢失。

> AstrBot 插件视图 iframe 的 sandbox 当前只有 `allow-scripts allow-forms allow-downloads`，没有 `allow-popups`，因此页面尝试 `window.open` 新标签页可能被浏览器/AstrBot 拦截；页面同时提供授权链接文本和复制按钮作为兜底。

页面通过 AstrBot 原生 `window.AstrBotPluginView` bridge 调用后端 API，所有接口注册在：

```text
/astrbot_plugin_colab_worker/...
```

## 执行通道

### `ssh`（推荐）

使用 Google 官方 `colab ssh` 的 SSH-over-WebSocket 通道：

```text
asyncssh.connect(
  "colab-runtime",
  proxy_command=[colab, "--config", <private sessions.json>, "ssh", "--proxy-mode",
                 "-s", <session>, "--identity", <plugin key>],
)
```

- 不需要 Tailscale
- 不需要在 Colab 里启动 sshd
- 不需要容器安装 OpenSSH 客户端
- 插件自动生成 ed25519 密钥到 `data/plugin_data/astrbot_plugin_colab_worker/keys/`
- 会话控制仍通过 `colab new/status/stop/upload/download`
- 命令执行通过远程 `remote_runner.py`：任意 Bash、cwd、env、超时、退出码、stdout/stderr
- 后台任务由 `remote_runner.py` 用独立进程组启动，日志落盘，可轮询/终止

### `cli`

只依赖 `google-colab-cli`：

- 生命周期：`colab new/status/stop/upload/download`
- Bash：`colab exec` 执行 Python 包装器，调用远程 `remote_runner.py` 启动 `/bin/bash`
- 后台任务与日志同样由 `remote_runner.py` 管理
- 适合 SSH endpoint 不可用时的兼容/降级

### `daemon`

可选方案：

- 通过 `colab exec` 上传并启动 `remote_daemon.py`
- 插件通过 HTTP JSON RPC 访问 daemon，`X-API-Key` 鉴权
- 支持 `/health`、`/v1/exec`、后台任务、日志、终止、resolve/size、上传下载
- 默认只监听 `127.0.0.1`；如需跨机访问配置 Tailscale 私网
- `tunnel_mode=cloudflared` 属于公网隧道，默认关闭，必须自行配置 API Key 和访问控制
- 需要 `service_api_key`，且初始化脚本会上传 chmod 600 的临时配置
- Tailscale 需要 Colab 运行时已有 `tailscale` 二进制；初始化脚本会检测并 `tailscale up --authkey`，不存在时在初始化结果中标注 warn，不会伪造成功

## 生命周期

```text
STOPPED -> STARTING -> READY -> BUSY -> STOPPING -> ERROR
```

- 按需启动：`colab_exec` 等调用发现未启动时自动启动；启动期间其他调用等待同一个 `ready_event`
- `asyncio.Lock` + `asyncio.Semaphore`：并发请求不会重复创建多个会话，命令并发受 `max_concurrent_commands` 限制
- 心跳：默认 90 秒；连续失败达到 `heartbeat_retries` 进入 ERROR 并重建
- 有后台任务时心跳失败不会打断任务，只通知管理员并继续重试
- 空闲回收：命令执行、文件传输、日志轮询、shell 操作都算活动；默认有后台任务不回收
- 强制回收：`force_reclaim_with_tasks=true` 会先通知管理员并保存日志
- 最大时长：达到 `max_session_minutes` 前通知；超时后保存任务日志、通知管理员、回收并重建

## 安全模型

### `safe`

只允许 `allowed_commands` 白名单命令，并拒绝命中危险规则或工作目录越界的命令。

### `confirm`（默认）

- 普通命令直接执行
- 命中 `dangerous_command_patterns` 的命令返回 `pending_approval` 和 `approval_id`
- 通知管理员会话，管理员 `/colab approve <id>` 或 `/colab deny <id>`（也可以在插件页审批）
- 审批通过后异步执行，结果写入审计并通知
- 审批默认 300 秒过期
- 默认管理员自己发起危险命令也需要审批；可配置 `allow_admin_self_confirm=true`

### `unsafe`

显式开启后允许任意命令，但每次危险命令写 warning 日志并审计；README 建议只在隔离/可接受风险的环境使用。

### 文件安全

- 上传只允许 `upload_allowed_dirs`（默认仅插件数据目录 `uploads/`）
- 下载只保存到插件 `downloads/`
- 远程允许根目录默认 `/content`
- 禁止 `/proc`、`/sys`、`/etc/passwd`、`/etc/shadow`、`.ssh`、`.env`、credentials、service account、id_rsa/id_ed25519 等
- 下载前远程 `realpath` 校验，拒绝符号链接逃逸和敏感路径
- 上传/下载均有大小限制
- 可通过 `allowed_upload_extensions` / `allowed_download_extensions` 配置扩展名白名单（默认空列表=不限制）
- daemon 默认每分钟请求限流 120 次（可在 daemon config 中调整 `rate_limit_per_minute`）

### 审计与脱敏

- 审计日志默认：`data/plugin_data/astrbot_plugin_colab_worker/audit.jsonl`，权限 0600
- 记录谁在何时执行/尝试了什么命令、退出码、耗时、是否被拒绝、审批人
- 自动脱敏 `token`、`api_key`、`password`、`secret`、`Authorization: Bearer`、URL query token、环境变量值、Tailscale key、service_api_key
- 不记录完整环境变量值，只记录 key 名

## 测试

离线测试不需要真实 Colab 和密钥：

```bash
cd data/plugins/astrbot_plugin_colab_worker
python -m pytest -q
```

覆盖：

- 状态机合法/非法转换
- 并发启动只创建一个会话
- 前台命令、退出码、stdout/stderr、超时、输出截断
- 后台任务、日志、终止
- stop 时运行任务保护与 force
- confirm 审批/拒绝/过期、safe 拒绝、unsafe 审计告警
- 空闲回收、最大时长回收并重建、心跳失败重建、有后台任务不打断
- 上传下载路径/敏感路径/大小限制
- 审计脱敏
- 外部执行器 mock（`MockExecutor`）
- `subprocess_utils` 输出截断
- CLI 检测/版本解析

## 真实 Colab 手动验收

准备：容器内 `colab` 可用，ADC 或 service account 有 Colab 资格。

1. 在插件页面确认 Colab CLI 安装状态为“可用”，或执行 `/colab install`
2. `/colab health` 确认未启动状态；`/colab status` 查看配置
3. `/colab start T4`，或直接让 Bot 调 `colab_exec(command="nvidia-smi")` 触发按需启动
4. 执行：
   ```json
   colab_exec({"command": "nvidia-smi"})
   ```
5. `pip install`：
   ```json
   colab_exec({"command": "pip install -q numpy", "background": true})
   ```
   用 `colab_list_tasks` / `colab_task_logs` 轮询
6. 后台 Python 长任务：
   ```json
   colab_exec({
     "command": "python3 -u -c 'import time; [print(i) or time.sleep(1) for i in range(30)]'",
     "background": true
   })
   ```
7. 查看日志：
   ```json
   colab_task_logs({"task_id": "...", "tail": 50})
   ```
8. 终止：
   ```json
   colab_kill_task({"task_id": "..."})
   ```
9. 上传/下载：
   ```json
   colab_upload({"local_path": "/AstrBot/data/plugin_data/astrbot_plugin_colab_worker/uploads/a.txt", "remote_path": "/content/a.txt"})
   colab_download({"remote_path": "/content/a.txt"})
   ```
10. 危险命令：`colab_exec({"command": "rm -rf /"})` 应返回 `pending_approval`，管理员 `/colab approve <id>` 或拒绝
11. 等待空闲回收或把 `max_session_minutes` 调小观察回收/重建与管理员通知
12. 检查 `data/plugin_data/astrbot_plugin_colab_worker/audit.jsonl` 无密钥泄漏
13. `/colab stop force` 释放资源

## 已知限制与风险

- `google-colab-cli` 需要 Python >= 3.12；CLI 版本升级可能改变命令参数，升级后需重新验收
- Google Colab 的配额、GPU 资格、service account 支持受账号策略限制
- Colab 有自身硬超时/回收策略，插件保活只能减轻空闲回收，不能绕过平台限制
- 后台进程不保证在 Colab kernel 重启后继续存在
- `colab ssh` 并发会话数有限；`cli` 模式每次执行需要启动/连接 kernel，延迟更高
- AstrBot 默认工具超时 120 秒，长命令必须后台执行
- `daemon` 模式的 Tailscale/cloudflared 私网/公网隧道依赖 Colab 运行时网络与二进制安装；默认关闭，未在真实 Colab 环境中自动验证
- tmux 在 Colab 基础镜像中不保证存在；插件不自动 apt 安装
- 生成的 `sessions.json` 包含 runtime proxy token，已放在插件数据目录并尽量 chmod 600，禁止提交或泄露
- `unsafe` 模式允许任意 Bash，风险由使用者承担
