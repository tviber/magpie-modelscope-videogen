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
const ACCOUNT_ID_PATTERN = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/

function formatAccountTime(epochSeconds) {
  if (!Number.isFinite(epochSeconds) || epochSeconds <= 0) return ""
  const value = new Date(epochSeconds * 1000)
  if (Number.isNaN(value.getTime())) return ""
  const pad = number => String(number).padStart(2, "0")
  return `${pad(value.getMonth() + 1)}-${pad(value.getDate())} ${pad(value.getHours())}:${pad(value.getMinutes())}`
}

function legacySessionExpired(profile) {
  return /HTTP 401|rejected|session.*(?:expired|invalid)|会话.*(?:过期|失效)/i.test(
    String(profile.session_error || ""),
  )
}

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
    if (!ACCOUNT_ID_PATTERN.test(account)) {
      return { type: "failed", error: "请填写 VIDEOGEN_MODELSCOPE_ACCOUNTS 中的账号 ID" }
    }
    try {
      const profile = await request(options, `/v1/accounts/${encodeURIComponent(account)}`, { signal })
      if (profile.status !== "connected" || profile.needs_relogin) {
        return {
          type: "failed",
          error: profile.hint || profile.session_error || "ModelScope 账号暂不可用",
        }
      }
      return { type: "success", key: account, metadata: { email: `${profile.label} · ${account}`, videogen_account: account } }
    } catch (error) {
      return { type: "failed", error: error.message }
    }
  }

  const authorize = async (inputs = {}, { signal } = {}) => {
    const childAccount = process.env[CONNECT_ACCOUNT_ENV] || process.env[LEGACY_CONNECT_ACCOUNT_ENV]
    if (childAccount) {
      return {
        url: "", opened: true, method: "auto", instructions: "正在同步已验证账号。",
        callback: (_code, { signal: callbackSignal } = {}) => connectAccount(childAccount, callbackSignal),
      }
    }
    const requestedAccount = typeof inputs?.account === "string" ? inputs.account.trim() : ""
    if (requestedAccount && !ACCOUNT_ID_PATTERN.test(requestedAccount)) {
      throw new Error("请填写要重新登录的 ModelScope 账号 ID")
    }
    const task = await request(options, "/v1/logins", {
      method: "POST",
      body: JSON.stringify(requestedAccount ? { account: requestedAccount } : {}),
      signal,
    })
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
      instructions: requestedAccount
        ? `请在 Chrome 窗口中重新登录 ${requestedAccount} 绑定的原 ModelScope 账号。完成后窗口会自动关闭并刷新该账号状态。`
        : "请在新打开的 Chrome 窗口完成 ModelScope 短信和拖动验证码。Magpie 会自动等待并保存账号，成功后窗口关闭并转为后台运行。关闭登录窗口可取消，无需复制 Cookie。",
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
      methods: ["登录新账号", "重新登录已有账号"].map((label, index) => ({
        type: "oauth",
        label,
        async authorize(inputs = {}, optionsForFlow = {}) {
          const childAccount = process.env[CONNECT_ACCOUNT_ENV] || process.env[LEGACY_CONNECT_ACCOUNT_ENV]
          if (index === 1 && !childAccount && !inputs?.account) {
            throw new Error("请从需要重新登录的账号行点击「重新登录此账号」")
          }
          return authorize(inputs, optionsForFlow)
        },
      })),
      async usage(getAuth, _provider, { signal } = {}) {
        const auth = await getAuth()
        const account = String(auth?.key || "").trim()
        if (!account) return { error: "请先连接本机 ModelScope 账号", windows: [] }
        let profile = await request(options, `/v1/accounts/${encodeURIComponent(account)}`, { signal })
        if (
          profile.stale
          && profile.enabled !== false
          && profile.health
          && profile.health !== "refreshing"
        ) {
          try {
            await request(options, "/v1/accounts/refresh-all", {
              method: "POST", body: "{}", signal, timeoutMs: 15_000,
            })
            profile = await request(options, `/v1/accounts/${encodeURIComponent(account)}`, { signal })
          } catch (error) {
            if (signal?.aborted) throw error
            // Older services may not expose refresh-all; keep the original snapshot.
          }
        }
        const user = `${profile.label || account} · ${account}`
        const needsRelogin = profile.needs_relogin ?? legacySessionExpired(profile)
        const connected = profile.status === "connected" && !needsRelogin
        const health = profile.health || (connected ? "ok" : needsRelogin ? "expired" : "error")
        if (!connected || health !== "ok") {
          const actions = needsRelogin
            ? [{ label: "重新登录此账号", kind: "authorize", account }]
            : health === "disabled"
              ? [{ label: "启用", kind: "enable", account }]
              : health === "refreshing" || health === "unverified"
                ? [{ label: "立即校验", kind: "refresh", account }]
                : [{ label: "重试", kind: "refresh", account }]
          return {
            user,
            health,
            needs_relogin: needsRelogin,
            error_code: profile.error_code,
            hint: profile.hint,
            unavailable_since: profile.unavailable_since,
            last_ok_at: profile.last_ok_at,
            signIn: needsRelogin ? "expired" : undefined,
            error: profile.hint || profile.session_error || "ModelScope 账号暂不可用",
            windows: [],
            actions,
          }
        }
        if (typeof profile.balance !== "number" || !Number.isFinite(profile.balance)) {
          return {
            user,
            health: "error",
            needs_relogin: false,
            error_code: profile.error_code || "balance_unavailable",
            hint: profile.hint || "魔粒余额暂不可用，稍后会自动重试",
            error: profile.hint || profile.balance_error || "魔粒余额暂不可用",
            windows: [],
            actions: [{ label: "重试", kind: "refresh", account }],
          }
        }
        const cachedAt = formatAccountTime(profile.checked_at)
        const cacheLabel = profile.stale ? `（缓存${cachedAt ? ` · ${cachedAt}` : ""}）` : ""
        return {
          user,
          plan: "ModelScope VideoGen",
          windows: [{
            name: "可用魔粒", balance: profile.balance, unit: "魔粒",
            display: `${profile.balance} 魔粒${cacheLabel}`,
            stale: Boolean(profile.stale),
            checked_at: profile.checked_at,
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
