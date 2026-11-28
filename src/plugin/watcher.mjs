// 后台任务完成监听器：每 15 秒轮询已提交任务，完成后自动下载预览包并通过 Magpie toast 提醒。
// 监听列表按服务地址哈希持久化在 outputDir 下，宿主重启后可自动续接未完成任务。

import { createHash } from "node:crypto"
import { mkdir, readFile, rename, writeFile } from "node:fs/promises"
import { join } from "node:path"

import { request, serviceUrl } from "./http.mjs"
import { downloadResult, resultRoot } from "./preview.mjs"

const hash = value => createHash("sha256").update(value).digest("hex").slice(0, 24)

export function completionWatcher(input, options) {
  if (!input?.client?.tui?.showToast || options.watchJobs === false) return undefined
  const stateFile = join(resultRoot(options), `watch-${hash(serviceUrl(options))}.json`)
  let pending = new Set(), timer, busy = false
  let writes = Promise.resolve()

  const persist = () => {
    const body = JSON.stringify([...pending])
    writes = writes.catch(() => {}).then(async () => {
      await mkdir(resultRoot(options), { recursive: true, mode: 0o700 })
      await writeFile(`${stateFile}.partial`, body, { mode: 0o600 })
      await rename(`${stateFile}.partial`, stateFile)
    })
    return writes
  }

  const schedule = () => {
    if (timer || !pending.size) return
    timer = setTimeout(tick, 15_000)
    timer.unref?.()
  }

  const ready = readFile(stateFile, "utf8").then(text => {
    const ids = JSON.parse(text)
    if (Array.isArray(ids)) pending = new Set(ids.filter(id => typeof id === "string"))
    schedule()
  }).catch(() => {})

  async function tick() {
    timer = undefined
    if (busy) return
    busy = true
    try {
      for (const id of [...pending]) {
        try {
          const job = await request(options, `/v1/videos/${encodeURIComponent(id)}`)
          if (job.status === "cancelled") { pending.delete(id); await persist(); continue }
          if (!["completed", "failed"].includes(job.status)) continue
          let result = job
          if (job.status === "completed") result = await downloadResult(options, id)
          const actual = result.actual
          const message = job.status === "completed"
            ? `${result.project || "ModelScope"} / ${result.shot || id}\n${actual?.duration ?? "?"} 秒 · ${actual?.width ?? "?"}×${actual?.height ?? "?"} · ${actual?.fps ?? "?"} fps\n${result.prompt || ""}\n输入：${(result.input_frames || []).map(frame => frame.name || frame.role).join(", ")}\n预览：${result.preview_url}`
            : `${id}: ${job.error || "生成失败"}`
          await input.client.tui.showToast({
            body: {
              title: job.status === "completed" ? "ModelScope 视频已完成" : "ModelScope 视频失败",
              message,
              variant: job.status === "completed" ? "success" : "error",
            },
          })
          pending.delete(id)
          await persist()
        } catch (error) {
          if (error.status === 404) { pending.delete(id); await persist() }
          // A transient service/download error leaves the ID queued for the next pass.
        }
      }
    } finally { busy = false; schedule() }
  }

  return async id => {
    await ready
    if (typeof id !== "string" || !id) return
    pending.add(id)
    await persist()
    schedule()
  }
}
