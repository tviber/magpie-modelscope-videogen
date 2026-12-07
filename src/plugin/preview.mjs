// 已完成视频的本地下载、素材清单（manifest.json）与离线 HTML 预览页生成。
//
// 所有下载路由均由插件按 jobId 自行拼接，绝不信任或转发响应里附带的外部 URL，
// 防止服务端令牌或签名链接被写入本地预览文件。

import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises"
import { homedir } from "node:os"
import { isAbsolute, join } from "node:path"
import { pathToFileURL } from "node:url"

import { request, streamFile } from "./http.mjs"

const escapeHtml = value => String(value ?? "").replace(/[&<>"']/g, char => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[char]))

export function resultRoot(options) {
  const root = options?.outputDir || join(homedir(), ".magpie-modelscope-videogen", "results")
  if (!isAbsolute(root)) throw new Error("video outputDir must be an absolute local directory")
  return root
}

function renderPreviewHtml(result, frames) {
  const actual = result.actual
  const measured = actual
    ? `${actual.duration ?? "?"} 秒 · ${actual.width ?? "?"} × ${actual.height ?? "?"} · ${actual.fps ?? "?"} fps`
    : "实测规格暂不可用"
  const requested = result.requested
  return `<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; media-src 'self' file:; img-src 'self' file:; style-src 'unsafe-inline'"><title>ModelScope · ${escapeHtml(result.shot || result.id)}</title>
<style>body{margin:32px auto;padding:0 24px;max-width:1000px;background:#141b20;color:#eff0e8;font:16px/1.6 Georgia,serif}h1{font-size:32px;margin-bottom:8px}video{display:block;width:100%;max-height:65vh;background:#000;border-radius:8px}p{white-space:pre-wrap;overflow-wrap:anywhere}.frames{display:flex;gap:16px;flex-wrap:wrap}.frames img{max-width:100%;max-height:180px}figure{margin:0;max-width:45%}small{color:#b7c9ca}a{color:#91d5c4}.warning{color:#f2cf8d}</style>
<small>ModelScope / ${escapeHtml(result.project || "未分组")} / ${escapeHtml(result.id)}</small><h1>${escapeHtml(result.shot || "视频已完成")}</h1><video controls preload="metadata" src="video.mp4"></video>
<p>请求：${escapeHtml(requested ? `${requested.seconds} 秒 · ${requested.size} · 帧率由模型决定` : "未知")}<br>实际：${escapeHtml(measured)}</p><p class="warning">${escapeHtml((result.spec_warnings || []).join("\n"))}</p>
<h2>提示词</h2><p>${escapeHtml(result.prompt)}</p><div class="frames">${frames.map(frame => `<figure><img src="${frame.role}.png" alt="${escapeHtml(frame.role)}"><figcaption>${escapeHtml(frame.name || frame.role)}</figcaption></figure>`).join("")}</div>
<p><a href="video.mp4">打开视频</a> · <a href="manifest.json">任务与素材清单</a></p></html>`
}

export async function downloadResult(options, jobId, abort) {
  const signal = AbortSignal.any([abort, AbortSignal.timeout(50_000)].filter(Boolean))
  const route = `/v1/videos/${encodeURIComponent(jobId)}`
  const result = await request(options, route, { signal })
  if (result.status !== "completed") return result
  const root = resultRoot(options)
  await mkdir(root, { recursive: true, mode: 0o700 })
  const directory = await mkdtemp(join(root, "videogen-"))
  const output = join(directory, "video.mp4")
  try {
    // Never forward authentication to URLs supplied in a response.
    await streamFile(options, `${route}/content`, output, signal)
    const frames = []
    for (const frame of result.input_frames || []) {
      if (!["first_frame", "last_frame"].includes(frame.role)) continue
      const local = join(directory, `${frame.role}.png`)
      await streamFile(options, `${route}/frames/${frame.role}`, local, signal)
      frames.push({
        role: frame.role, name: frame.name, width: frame.width, height: frame.height,
        output_path: local, file_url: pathToFileURL(local).href,
      })
    }
    const manifest = {
      id: result.id, status: result.status, project: result.project, shot: result.shot,
      account_id: result.account_id, model: result.model, prompt: result.prompt,
      style: result.style, negative_prompt: result.negative_prompt, generation_params: result.generation_params,
      input_frames: frames, requested: result.requested, actual: result.actual,
      spec_warnings: result.spec_warnings, estimate: result.estimate, estimate_unit: result.estimate_unit,
      estimate_kind: result.estimate_kind, output_path: output, file_url: pathToFileURL(output).href,
      manifest_path: join(directory, "manifest.json"), preview_path: join(directory, "preview.html"),
      preview_url: pathToFileURL(join(directory, "preview.html")).href,
    }
    await writeFile(manifest.manifest_path, JSON.stringify(manifest, null, 2), { mode: 0o600 })
    await writeFile(manifest.preview_path, renderPreviewHtml(result, frames), { mode: 0o600 })
    return manifest
  } catch (error) {
    await rm(directory, { recursive: true, force: true })
    throw error
  }
}
