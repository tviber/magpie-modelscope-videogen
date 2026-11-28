# 进阶配置与参考文档

本文档面向需要自定义部署、多账号调度、排查异常任务或二次开发的维护者。常规上手请先看 [README.md](README.md)。

## 1. CLI 子命令与环境变量

`magpie-wan-service` 支持三个子命令（不传子命令时默认等价于 `serve`，保持完全向后兼容）：

```bash
magpie-wan-service serve [--bind-accounts]
magpie-wan-service doctor
magpie-wan-service init [--media-dir PATH]
```

常用环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `WAN_MEDIA_ROOTS` | 无（必填） | 允许服务端读取输入帧的本地目录列表（macOS/Linux 用 `:` 分隔，Windows 用 `;`） |
| `WAN_SERVICE_DATA_DIR` | `~/.magpie-modelscope-videogen` | SQLite 数据库、浏览器 Profile、任务快照与缓存输出根目录 |
| `WAN_SERVICE_HOST` / `WAN_SERVICE_PORT` | `127.0.0.1` / `8765` | 本地服务监听地址（仅允许 loopback）与端口 |
| `WAN_MODELSCOPE_ACCOUNTS` | `{}` | 预配置的稳定账号 ID 到浏览器调试地址的 JSON 映射 |
| `WAN_MODELSCOPE_CDP_URLS` | 无 | 逗号分隔的浏览器调试地址列表（兼容旧配置） |
| `WAN_SERVICE_POLL_SECONDS` | `15` | 后台轮询魔搭任务状态的间隔秒数（最小 2 秒） |

## 2. 多账号与路由策略

插件支持在 Magpie 中绑定多个 ModelScope 账号，并提供两种路由模式：

* **`balanced`（默认）**：优先选择最近一次刷新成功、状态为 `connected` 且剩余魔粒最多的账号；余额相同时选择当前排队任务最少的账号。
* **`preferred`**：优先使用指定的首选账号（`preferred_account`），未指定时按服务账号顺序选择。
* 显式传入 `account` 参数会覆盖路由策略，直接投递到该账号。

如需把旧数据库队列一次性绑定到当前已登录账号，可运行 `magpie-wan-service --bind-accounts`。

## 3. 14 个 `videogen_*` 工具速查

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
| `videogen_get_config` | 查看允许输入目录、账号连接状态、魔粒余额与默认生成参数 |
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
* `src/plugin/tools.mjs`：14 个 `videogen_*` 工具定义

Python 端（`src/magpie_wan/`）：

* `validation.py`：配置解析、错误模型与输入帧/尺寸校验
* `store.py`：SQLite 任务与账号状态持久化（`JobStore`）
* `browser.py`：本机 Chrome 探测与空闲 CDP 端口分配
* `http_api.py`：本地 HTTP 路由与鉴权处理
* `cli.py`：`serve` / `doctor` / `init` 命令行入口
* `service.py`：核心调度引擎 `WanService`（同时保留对旧导入路径的向后兼容导出）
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
