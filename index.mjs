// magpie-modelscope-videogen —— Magpie 视频生成插件入口。
//
// 为什么需要配套的本地 Python 服务：
//   1. 魔搭 AIGC 视频生成没有开放推理 API，必须通过已登录的浏览器会话提交与轮询；
//   2. 单个视频生成耗时通常在数分钟，远超 Magpie 工具调用 55 秒上限，因此任务队列与
//      状态持久化由本地 Python 服务（magpie-videogen-service）接管，插件只负责提交与取回结果。
//
// 为什么内部 provider ID 保留 "modelscope-wan"：
//   Magpie 按 provider ID 保存已登录账号、路由开关和钱包历史，保留旧 ID 可确保升级不丢账号。

import { readFileSync } from "node:fs"
import { readFile } from "node:fs/promises"
import { fileURLToPath } from "node:url"
import { setTimeout as delay } from "node:timers/promises"

import { request } from "./src/plugin/http.mjs"
import { createTools } from "./src/plugin/tools.mjs"
import { completionWatcher } from "./src/plugin/watcher.mjs"

const { version: PLUGIN_VERSION } = JSON.parse(
  readFileSync(new URL("./package.json", import.meta.url), "utf8"),
)
const PROVIDER = "modelscope-wan"
const CONNECT_ACCOUNT_ENV = "VIDEOGEN_MAGPIE_CONNECT_ACCOUNT"
const LEGACY_CONNECT_ACCOUNT_ENV = "WAN_MAGPIE_CONNECT_ACCOUNT"

export const MagpieVideoGenTools = async (input = {}, options = {}) => {
  const configuredOptions = options
  options = {
    ...configuredOptions,
    get routing() {
      if (input.magpie?.option) return input.magpie.option(PROVIDER, "balance_routing") ? "balanced" : "preferred"
      return configuredOptions.routing || "balanced"
    },
  }
  const watch = completionWatcher(input, options)
  const icon = `data:image/png;base64,${await readFile(fileURLToPath(new URL("./assets/modelscope-icon.png", import.meta.url)), "base64")}`

  const connectAccount = async (account, signal) => {
    if (!/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/.test(account)) {
      return { type: "failed", error: "请填写 VIDEOGEN_MODELSCOPE_ACCOUNTS 中的账号 ID" }
    }
    try {
      const profile = await request(options, `/v1/accounts/${encodeURIComponent(account)}`, { signal })
      if (profile.status !== "connected") {
        return {
          type: "failed",
          error: profile.session_error || "ModelScope 账号暂不可用",
        }
      }
      return { type: "success", key: account, metadata: { email: `${profile.label} · ${account}`, videogen_account: account } }
    } catch (error) {
      return { type: "failed", error: error.message }
    }
  }

  return {
    config: async cfg => {
      cfg.provider ??= {}
      cfg.provider[PROVIDER] ??= { models: {} }
      cfg.provider[PROVIDER].name = "ModelScope VideoGen"
    },
    auth: {
      provider: PROVIDER,
      icon,
      options: [{
        key: "balance_routing",
        label: "VideoGen 均衡负载（剩余魔粒最多优先）",
        default: true,
        placement: "top",
        description: "开启后优先使用最新有效余额最多的账号；余额相同时选队列最短。关闭后使用 视频生成首选账号（未指定时按服务账号顺序）。",
      }],
      methods: [
        {
          type: "oauth",
          label: "登录新账号",
          async authorize(_inputs, { signal } = {}) {
            const childAccount = process.env[CONNECT_ACCOUNT_ENV] || process.env[LEGACY_CONNECT_ACCOUNT_ENV]
            if (childAccount) {
              return {
                url: "", opened: true, method: "auto", instructions: "正在同步已验证账号。",
                callback: (_code, { signal: callbackSignal } = {}) => connectAccount(childAccount, callbackSignal),
              }
            }
            const task = await request(options, "/v1/logins", { method: "POST", body: "{}", signal })
            if (!/^[a-f0-9]{48}$/.test(task?.id || "")) throw new Error("VideoGen 服务没有返回有效的登录任务")
            const cancelTask = () => request(options, `/v1/logins/${task.id}/cancel`, {
              method: "POST", body: "{}", signal: AbortSignal.timeout(5000),
            }).catch(() => {})
            const deadline = AbortSignal.timeout(550_000)
            let result
            return {
              url: "",
              opened: true,
              method: "auto",
              instructions: "请在新打开的 Chrome 窗口完成 ModelScope 短信和拖动验证码。Magpie 会自动等待并保存账号，成功后窗口关闭并转为后台运行。关闭登录窗口可取消，无需复制 Cookie。",
              callback(_code, { signal: callbackSignal } = {}) {
                result ??= (async () => {
                  const abort = AbortSignal.any([callbackSignal, deadline].filter(Boolean))
                  const onAbort = () => { void cancelTask() }
                  abort.addEventListener("abort", onAbort, { once: true })
                  let complete = false
                  try {
                    while (true) {
                      abort.throwIfAborted()
                      const state = await request(options, `/v1/logins/${task.id}`, { signal: abort })
                      if (state.id !== task.id || state.account !== task.account) throw new Error("登录任务与账号不匹配")
                      if (state.state === "completed") {
                        const connected = await connectAccount(state.result_account || state.account, abort)
                        complete = connected.type === "success"
                        return connected
                      }
                      if (["failed", "cancelled", "expired"].includes(state.state)) {
                        return { type: "failed", error: state.error || "登录未完成，请重试。" }
                      }
                      await delay(750, undefined, { signal: abort })
                    }
                  } catch (error) {
                    return { type: "failed", error: abort.aborted ? "登录已取消或超时，请重试。" : error.message }
                  } finally {
                    abort.removeEventListener("abort", onAbort)
                    if (!complete) await cancelTask()
                  }
                })()
                return result
              },
            }
          },
        },
      ],
      async usage(getAuth, _provider, { signal } = {}) {
        const auth = await getAuth()
        const account = String(auth?.key || "").trim()
        if (!account) return { error: "请先连接本机 ModelScope 账号", windows: [] }
        const profile = await request(options, `/v1/accounts/${encodeURIComponent(account)}`, { signal })
        const user = `${profile.label || account} · ${account}`
        if (profile.status !== "connected") {
          return {
            user,
            signIn: profile.session_error && /HTTP 401|rejected/i.test(profile.session_error) ? "expired" : undefined,
            error: profile.session_error || "ModelScope 账号暂不可用",
            windows: [],
          }
        }
        if (typeof profile.balance !== "number" || !Number.isFinite(profile.balance)) {
          return { user, error: profile.balance_error || "魔粒余额暂不可用", windows: [] }
        }
        return {
          user,
          plan: "ModelScope VideoGen",
          windows: [{
            name: "可用魔粒", balance: profile.balance, unit: "魔粒",
            display: `${profile.balance} 魔粒${profile.stale ? "（缓存）" : ""}`,
          }],
        }
      },
    },
    provider: { id: PROVIDER, models: async () => ({}) },
    tool: createTools(options, watch, PLUGIN_VERSION),
  }
}

// Export the same function so Magpie's loader runs it only once.
export default MagpieVideoGenTools
