// 本地 VideoGen Python 服务的 HTTP 客户端封装。
//
// 为什么显式设置 redirect: "error" 并采用 .partial 原子重命名：
//   1. 本地服务只监听 loopback，拒绝 3xx 跳转可避免将请求头转发到外部地址；
//   2. 流式下载先写 .partial 再 rename，防止中断留下损坏的视频或关键帧文件。

import { createWriteStream } from "node:fs"
import { rename } from "node:fs/promises"
import { Readable } from "node:stream"
import { pipeline } from "node:stream/promises"

export const DEFAULT_SERVER_URL = "http://127.0.0.1:8765"
export const PROTOCOL_VERSION = 3

export function serviceUrl(options) {
  const base = String(options?.serverUrl || DEFAULT_SERVER_URL).replace(/\/+$/, "")
  if (!/^https?:\/\//i.test(base)) throw new Error("video serviceUrl must use http:// or https://")
  return base
}

export function headers(options) {
  const result = { "content-type": "application/json" }
  if (options?.token) result.authorization = `Bearer ${options.token}`
  return result
}

export async function request(options, path, init = {}) {
  const { timeoutMs = 10_000, ...requestInit } = init
  const response = await fetch(`${serviceUrl(options)}${path}`, {
    ...requestInit,
    headers: { ...headers(options), ...(requestInit.headers || {}) },
    redirect: "error",
    signal: AbortSignal.any([requestInit.signal, AbortSignal.timeout(timeoutMs)].filter(Boolean)),
  })
  const payload = await response.json().catch(() => ({}))
  if (!response.ok) {
    const message = payload?.error?.message || `video service returned HTTP ${response.status}`
    throw Object.assign(new Error(message), { status: response.status, code: payload?.error?.code })
  }
  return payload
}

export async function streamFile(options, route, output, signal) {
  const response = await fetch(`${serviceUrl(options)}${route}`, { headers: headers(options), signal, redirect: "error" })
  if (!response.ok || !response.body) {
    await response.body?.cancel()
    throw new Error(`VideoGen content download returned HTTP ${response.status}`)
  }
  await pipeline(Readable.fromWeb(response.body), createWriteStream(`${output}.partial`, { flags: "wx", mode: 0o600 }), { signal })
  signal.throwIfAborted()
  await rename(`${output}.partial`, output)
}
