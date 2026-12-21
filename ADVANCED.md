# 进阶配置与参考文档

本文档面向需要自定义部署、多账号调度、排查异常任务或二次开发的维护者。常规上手请先看 [README.md](README.md)。

## 1. CLI 子命令与环境变量

`magpie-videogen-service` 支持三个子命令（不传子命令时默认等价于 `serve`，保持完全向后兼容）：

```bash
magpie-videogen-service serve [--bind-accounts]
magpie-videogen-service doctor
magpie-videogen-service init [--media-dir PATH]
```

旧命令 `magpie-wan-service` 仍作为兼容别名可用。

常用环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `VIDEOGEN_MEDIA_ROOTS` | 无（必填） | 允许服务端读取输入帧的本地目录列表（macOS/Linux 用 `:` 分隔，Windows 用 `;`） |
| `VIDEOGEN_SERVICE_DATA_DIR` | `~/.magpie-modelscope-videogen` | SQLite 数据库、浏览器 Profile、任务快照与缓存输出根目录 |
| `VIDEOGEN_SERVICE_HOST` / `VIDEOGEN_SERVICE_PORT` | `127.0.0.1` / `8765` | 本地服务监听地址（仅允许 loopback）与端口 |
| `VIDEOGEN_SERVICE_TOKEN` | 无 | 本地 HTTP API 的可选 Bearer Token；插件 `token` 选项需与之一致 |
| `VIDEOGEN_MODELSCOPE_ACCOUNTS` | `{}` | 预配置的稳定账号 ID 到浏览器调试地址的 JSON 映射 |
| `VIDEOGEN_MODELSCOPE_CDP_URLS` | 无 | 逗号分隔的浏览器调试地址列表（兼容旧配置） |
| `VIDEOGEN_MAGPIE_CONNECT_ACCOUNT` | 无 | 插件同步已验证账号时读取的账号 ID（兼容旧名 `WAN_MAGPIE_CONNECT_ACCOUNT`） |
| `VIDEOGEN_SERVICE_POLL_SECONDS` | `15` | 后台轮询魔搭任务状态的间隔秒数（最小 2 秒） |
| `VIDEOGEN_SERVICE_IDLE_SECONDS` | `120` | 账号无排队/生成任务后，关闭其浏览器与 Playwright 会话前的空闲秒数 |
| `VIDEOGEN_SERVICE_MAX_BROWSERS` | `2` | 同时运行的托管浏览器上限；满载时会先回收空闲浏览器 |
| `VIDEOGEN_SERVICE_WATCHDOG_SECONDS` | `30` | 浏览器健康检查间隔 |
| `VIDEOGEN_SERVICE_BROWSER_CPU_PERCENT` | `80` | 单个浏览器进程组的高 CPU 阈值（连续采样超限后回收） |
| `VIDEOGEN_SERVICE_BROWSER_CPU_SAMPLES` | `3` | 触发高 CPU 回收所需的连续采样次数 |
| `VIDEOGEN_SERVICE_WORKER_HUNG_SECONDS` | `600` | Worker 心跳超过该秒数未更新时强制回收浏览器与 Playwright 驱动 |
| `VIDEOGEN_SERVICE_ROUTING_REFRESH_SECONDS` | `5` | 均衡路由遇到过期余额时，等待懒启动账号刷新余额的最长秒数 |

迁移说明：`VIDEOGEN_*` 现在是主变量名，上表对应名称的 `WAN_*` 旧变量以及 `magpie-wan-service` 旧命令仍受支持。插件内部 provider ID 固定为 `modelscope-wan`，已有账号、路由开关与钱包历史不会因本次改名丢失。

## 2. 多账号与路由策略

插件支持在 Magpie 中绑定多个 ModelScope 账号，并提供两种路由模式：

* **`balanced`（默认）**：优先选择最近一次刷新成功、状态为 `connected` 且剩余魔粒最多的账号；余额相同时选择当前排队任务最少的账号。
* **`preferred`**：优先使用指定的首选账号（`preferred_account`），未指定时按服务账号顺序选择。
* 显式传入 `account` 参数会覆盖路由策略，直接投递到该账号。

如需把旧数据库队列一次性绑定到当前已登录账号，可运行 `magpie-videogen-service --bind-accounts`。

### 浏览器生命周期与账号停用

服务启动时不会为配置账号或历史 Profile 预先拉起 Chrome。只有提交任务、登录、估价/检索，或恢复存在未完成任务的账号时，才会按需启动浏览器。无任务账号会在 `VIDEOGEN_SERVICE_IDLE_SECONDS` 后关闭 Playwright 会话与整个 Chrome 进程组。

浏览器闲置关闭后，账号快照仍保留最后一次已验证的标签与魔粒余额，并以 `stale=true` 标记缓存年龄，不会因为超过 120 秒就要求重新登录。需要立即校验登录与余额时，调用 `videogen_refresh_account`（或 `POST /v1/accounts/{account}/refresh`）按需拉起该账号的浏览器。

`GET /v1/accounts` 会为每个账号返回 `health`（`ok` / `refreshing` / `expired` / `blocked` / `error` / `disabled` / `unverified`）、`needs_relogin`、`error_code`、中文 `hint`、`unavailable_since` 与 `last_ok_at`，并附带 `summary` 汇总。`expired` 和 `blocked` 会引导客户端为原账号重新登录；`error` 表示浏览器、网络或余额暂不可用，稍后可重试。旧 `status` 字段保持原枚举不变。

插件只提供一个 **登录 / 重新登录账号** 入口。完成 ModelScope 身份验证后，服务按身份绑定自动判断：未绑定身份创建新账号；已有身份刷新原账号并保留其任务，不会把同一身份重复保存为第二个账号。

`POST /v1/accounts/refresh-all` 会并发唤醒所有空闲且启用的账号逐行回填状态，正在上传、提交、生成、下载或等待核对的账号会被跳过。Magpie 插件在账号页轮询未校验账号，以及调用 `videogen_get_config` 时，会自动触发这项批量预检。

`browser-accounts.json` 使用带 `enabled` 字段的 v2 注册表格式；旧版扁平映射仍可读取，其中不在当前启动配置里的历史条目视为未启用，历史 Profile 不再参与自动启动。显式的 `enabled: false` 会覆盖启动配置默认值并在重启后保留。启动配置中的账号需先从环境配置移除，才能淘汰注册表条目。原生客户端可管理账号生命周期：

```http
POST /v1/accounts/{account}/refresh
POST /v1/accounts/refresh-all
PATCH /v1/accounts/{account}       {"enabled": false}
DELETE /v1/accounts/{account}      # 淘汰注册表条目，默认保留 Profile
DELETE /v1/accounts/{account}?delete_profile=1
```

停服、重启与崩溃恢复都会按进程组清理带插件 `--user-data-dir` 的 Chrome，并清理记录的 Playwright 驱动进程，避免孤儿 renderer 持续占用 CPU 与 Swap。

## 3. 15 个 `videogen_*` 工具速查

| 工具名 | 用途 |
| --- | --- |
| `videogen_generate_t2v` | 提交文生视频任务（默认 `minimax-h3`），立即返回 `job_id` |
| `videogen_generate_i2v` | 提交图生视频任务（默认 `wan2.2-i2v-a14b`），需要 `first_frame` |
| `videogen_generate_flf2v` | 提交首尾帧视频任务（默认 `wan2.1-flf2v-14b`），需要 `first_frame` + `last_frame` |
| `videogen_estimate` | 官方魔粒估价，不上传图片也不提交任务 |
| `videogen_get_video_status` | 查询任务阶段、进度、请求规格与实际成片规格 |
| `videogen_get_video_result` | 下载已完成任务的视频、关键帧预览、manifest 与 HTML 预览页 |
| `videogen_list_video_jobs` | 按项目筛选与分页列出历史任务 |
| `videogen_control_job` | 对尚未提交至魔搭的本地排队任务执行 `pause` / `resume` / `cancel` / `reassign` |
| `videogen_reconcile_job` | 处理 `unknown_submission` 异常任务（关联已有远端任务 ID，或确认无远端任务后重排） |
| `videogen_get_models` | 列出全部支持模型、输入模式与校验边界 |
| `videogen_search_models` | 检索适配某基础模型的官方 Checkpoint / LoRA / VAE 版本与触发词 |
| `videogen_get_config` | 查看允许输入目录、账号健康汇总、魔粒余额与默认生成参数，并预检过期账号 |
| `videogen_refresh_account` | 按需刷新单个账号的登录与魔粒余额；浏览器只在这次刷新时短暂启动 |
| `videogen_prepare_frames` | 预先校验输入帧路径，并在显式允许时暂存到允许目录 |
| `videogen_diagnose` | 检查插件/服务协议兼容性、后台 Worker、账号会话与受影响任务 |

## 4. `unknown_submission` 对账机制

当本地服务向魔搭提交任务的瞬间发生网络中断或超时，服务端无法确定远端是否已经扣费并建单。为了杜绝重复扣魔粒，任务会进入 `unknown_submission` 状态并停止自动重试。

处理步骤：

1. 登录原账号对应的魔搭 AIGC 网页，查看“我的作品/任务列表”是否已生成对应任务；
2. 若已生成：调用 `videogen_reconcile_job(job_id=..., provider_task_id=...)` 关联远端任务 ID，继续等待出片；
3. 若确认未生成：调用 `videogen_reconcile_job(job_id=..., confirm_no_task=true)` 重新入队。

## 5. 架构与模块划分

Node 端（Magpie 插件）：

* `index.mjs`：薄入口，负责读取 `package.json` 版本号、组装 `auth`/`provider` 与挂载工具
* `src/plugin/http.mjs`：本地服务 HTTP 客户端与流式下载
* `src/plugin/frames.mjs`：输入帧路径校验与受控暂存
* `src/plugin/preview.mjs`：成品下载与本地 HTML 预览页生成
* `src/plugin/watcher.mjs`：任务完成后台轮询与通知去重
* `src/plugin/tools.mjs`：15 个 `videogen_*` 工具定义

Python 端（`src/magpie_videogen/`）：

* `validation.py`：配置解析、错误模型与输入帧/尺寸校验
* `store.py`：SQLite 任务与账号状态持久化（`JobStore`）
* `browser.py`：本机 Chrome 探测与空闲 CDP 端口分配
* `http_api.py`：本地 HTTP 路由与鉴权处理
* `cli.py`：`serve` / `doctor` / `init` 命令行入口
* `service.py`：核心调度引擎 `VideoGenService`（保留 `WanService` 兼容别名）
* `provider.py` / `login.py` / `media.py`：魔搭 AIGC 交互、登录流程与媒体元数据解析

## 6. 离线测试与打包验证

```bash
# Node 插件测试
npm test

# Python 服务端与 CLI 离线测试
pytest -q

# 检查 npm 打包内容
npm pack --dry-run
```
