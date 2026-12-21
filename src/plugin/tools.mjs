// 暴露给 Magpie / MCP 的 15 个 videogen_* 工具定义。
//
// 只有三个生成工具（t2v / i2v / flf2v）挂了 magpie.route 元数据，避免轮询与下载请求
// 在 Magpie Routing 日志里产生重复的视频生成记录。

import { tool } from "@opencode-ai/plugin"

import { prepareFrames } from "./frames.mjs"
import { PROTOCOL_VERSION, request } from "./http.mjs"
import { downloadResult } from "./preview.mjs"

export function supportsLoraAcceleration(model) {
  return ["minimax-h3", "MINIMAX_H3"].includes(String(model || "").split("/").at(-1))
}

export function assertLoraAccelerationSupported(model, enabled) {
  if (enabled === true && !supportsLoraAcceleration(model)) {
    throw new Error("LoRA acceleration is supported only for minimax-h3, matching the ModelScope video interface.")
  }
}

function summarizeAccounts(accounts) {
  const summary = { total: 0, ok: 0, expired: 0, blocked: 0, error: 0, unverified: 0, disabled: 0 }
  for (const account of accounts) {
    summary.total++
    if (Object.hasOwn(summary, account.health) && account.health !== "total") summary[account.health]++
  }
  return summary
}

function generateArgs(includeLastFrame, defaultModel, textOnly = false) {
  const fields = {
    prompt: tool.schema.string().min(1).describe("Action and visual content for this clip."),
    first_frame: tool.schema.string().min(1).optional().describe("Absolute local first-frame path, required for i2v/flf2v; omit for t2v."),
    seconds: tool.schema.number().int().min(1).max(10).optional().describe("Duration in whole seconds (1–10). Defaults to 5."),
    size: tool.schema.string().optional().describe("Optional output dimensions such as 1280x720; must preserve the frame aspect ratio."),
    model: tool.schema.string().optional().describe(`Model id; defaults to ${defaultModel}. Call videogen_get_models for all models and supported input modes.`),
    accelerate_lora: tool.schema.boolean().optional().describe("LoRA inference acceleration; available only for minimax-h3, defaults on there, and uses 4 sampling steps. Disable for custom steps."),
    num_inference_steps: tool.schema.number().int().min(1).max(50).optional().describe("Sampling steps, 1–50; MiniMax-H3 acceleration must be off for values other than 4."),
    guidance_scale: tool.schema.number().min(1.5).max(20).optional().describe("CFG prompt guidance coefficient."),
    checkpoint_version_id: tool.schema.number().int().positive().optional().describe("Optional compatible custom Checkpoint version from videogen_search_models."),
    vae_version_id: tool.schema.number().int().positive().optional().describe("Optional compatible VAE version."),
    loras: tool.schema.array(tool.schema.object({
      model_version_id: tool.schema.number().int().positive(),
      scale: tool.schema.number().min(-10).max(10).optional(),
      trigger_words: tool.schema.array(tool.schema.string().max(1000)).max(32).optional(),
    })).max(6).optional().describe("Up to 6 compatible LoRAs, version IDs and weights; trigger words are appended to the effective prompt."),
    add_watermark: tool.schema.boolean().optional().describe("Request provider watermark, defaults false."),
    style: tool.schema.string().optional().describe("Optional style text supplied for this request only."),
    negative_prompt: tool.schema.string().optional().describe("Optional negative prompt supplied for this request only."),
    seed: tool.schema.number().int().min(-1).optional().describe("Seed, or -1 for the provider default."),
    project: tool.schema.string().max(160).optional().describe("Optional project or shot group name."),
    shot: tool.schema.string().max(160).optional().describe("Optional shot name within the project."),
    account: tool.schema.string().optional().describe("Optional configured ModelScope account ID, such as account-1."),
    routing: tool.schema.enum(["preferred", "balanced"]).optional().describe("preferred uses the preferred account; balanced picks the highest fresh available magicube balance, then the shortest queue. Explicit account overrides routing."),
    preferred_account: tool.schema.string().optional().describe("Preferred account ID for preferred routing. Defaults to the plugin setting."),
    copy_to_media_root: tool.schema.boolean().optional().describe("Copy frames into the service's allowed input directory when they are outside it."),
    idempotency_key: tool.schema.string().optional().describe("Optional key to return the same job for retries of this exact request."),
  }
  if (includeLastFrame) {
    fields.last_frame = tool.schema.string().min(1).describe("Absolute local path to the last frame image.")
  }
  if (textOnly) delete fields.first_frame
  return fields
}

function submitTool(options, includeLastFrame, defaultModel, watch, textOnly = false) {
  return tool({
    magpie: { route: { provider: "modelscope-wan", modelArg: "model", defaultModel } },
    description: textOnly ? "Submit a text-to-video job without input frames. Returns a durable job id." : includeLastFrame
      ? "Submit a ModelScope first-frame-to-last-frame video job. Returns a durable job id immediately; use videogen_get_video_status to check progress."
      : "Submit a ModelScope first-frame-to-video job. Returns a durable job id immediately; use videogen_get_video_status to check progress.",
    args: generateArgs(includeLastFrame, defaultModel, textOnly),
    async execute(args, ctx = {}) {
      const model = args.model || defaultModel
      const accelerateLora = args.accelerate_lora ?? options.accelerateLora
      assertLoraAccelerationSupported(model, accelerateLora)
      const body = {
        prompt: args.prompt,
        mode: textOnly ? "t2v" : "i2v",
        accelerate_lora: accelerateLora,
        num_inference_steps: args.num_inference_steps,
        guidance_scale: args.guidance_scale,
        checkpoint_version_id: args.checkpoint_version_id,
        vae_version_id: args.vae_version_id,
        loras: args.loras,
        add_watermark: args.add_watermark,
        first_frame: args.first_frame,
        last_frame: includeLastFrame ? args.last_frame : undefined,
        seconds: args.seconds,
        size: args.size,
        model,
        style: args.style,
        negative_prompt: args.negative_prompt,
        seed: args.seed,
        project: args.project,
        shot: args.shot,
        account: args.account,
        routing: args.routing || options?.routing || "balanced",
        preferred_account: args.preferred_account || options?.preferredAccount,
        idempotency_key: args.idempotency_key,
      }
      if (!textOnly && !args.first_frame) throw new Error("first_frame is required for image-to-video")
      const prepared = textOnly
        ? { copied_directories: [] }
        : await prepareFrames({ ...args, last_frame: includeLastFrame ? args.last_frame : undefined }, options, ctx.abort)
      body.first_frame = prepared.first_frame
      body.last_frame = prepared.last_frame
      // The service snapshots these inputs before it acknowledges the job. Keep
      // staging copies on an ambiguous network failure so an idempotent retry works.
      const result = await request(options, "/v1/videos", {
        method: "POST",
        headers: args.idempotency_key ? { "Idempotency-Key": args.idempotency_key } : {},
        body: JSON.stringify(body),
        signal: ctx.abort,
      })
      try { await watch?.(result.id) } catch {
        // Submission has already succeeded: never make a notification failure
        // look like a failed submission that should generate a second video.
        result.notification_warning = "自动完成提醒暂不可用；请用任务 ID 查询状态"
      }
      return { ...result, prepared_frames: prepared }
    },
  })
}

export function createTools(options, watch, pluginVersion) {
  const PLUGIN_VERSION = pluginVersion
  return {
    videogen_get_models: tool({
      description: "List all ModelScope video adapter models (MiniMax-H3, LTX 2.3, WAN 2.2/2.1), first/last-frame support and validated input limits. Local download success is separate from visual quality acceptance.",
      args: {},
      execute: (_args, ctx = {}) => request(options, "/v1/models", { signal: ctx.abort }),
    }),
    videogen_diagnose: tool({
      description: "Check plugin/service protocol compatibility, live workers, account sessions, input roots and affected jobs after installation or upgrade.",
      args: {},
      async execute(_args, ctx = {}) {
        const health = await request(options, "/health", { signal: ctx.abort })
        if (health.protocol_version !== PROTOCOL_VERSION || health.service_version !== PLUGIN_VERSION) {
          return {
            plugin_version: PLUGIN_VERSION, ...health, compatible: false,
            action: "Update/restart the video service and reload the Magpie plugin.",
          }
        }
        return { plugin_version: PLUGIN_VERSION, ...await request(options, "/v1/diagnostics", { signal: ctx.abort }), compatible: true }
      },
    }),
    videogen_control_job: tool({
      description: "Pause/resume/cancel local unsubmitted queued jobs, or explicitly reassign them to a connected account. Cancel does not cancel a provider generation or just stop watching. Submitted/ambiguous jobs are rejected.",
      args: { job_id: tool.schema.string().min(1), action: tool.schema.enum(["pause", "resume", "cancel", "reassign"]), account: tool.schema.string().optional() },
      execute: ({ job_id, ...body }, ctx = {}) => request(options, `/v1/videos/${encodeURIComponent(job_id)}/control`, {
        method: "POST", body: JSON.stringify(body), signal: ctx.abort,
      }),
    }),
    videogen_reconcile_job: tool({
      description: "Resolve unknown_submission only after checking the original ModelScope account: link its existing provider task ID, OR explicitly confirm no task was created before requeuing. Never guess or automatically retry ambiguous submissions.",
      args: { job_id: tool.schema.string().min(1), provider_task_id: tool.schema.string().min(1).optional(), confirm_no_task: tool.schema.boolean().optional() },
      execute: ({ job_id, ...body }, ctx = {}) => request(options, `/v1/videos/${encodeURIComponent(job_id)}/resolve`, {
        method: "POST", body: JSON.stringify(body), signal: ctx.abort,
      }),
    }),
    videogen_search_models: tool({
      description: "Search official AIGC Checkpoint, LoRA and VAE versions matching a video base model. Returns version IDs, trigger words and pagination.",
      args: {
        model: tool.schema.string(),
        model_type: tool.schema.enum(["Checkpoint", "LoRA", "VAE"]).optional(),
        query: tool.schema.string().max(200).optional(),
        page: tool.schema.number().int().min(1).optional(),
        page_size: tool.schema.number().int().min(1).max(50).optional(),
        account: tool.schema.string().optional(),
      },
      execute: (args, ctx = {}) => request(options, "/v1/models/search", { method: "POST", body: JSON.stringify(args), signal: ctx.abort }),
    }),
    videogen_estimate: tool({
      description: "Get an official magicube quote without uploading frames or submitting a task. Same parameters as generation; choose mode i2v or t2v.",
      args: { ...generateArgs(false, "minimax-h3"), mode: tool.schema.enum(["i2v", "t2v"]).optional(), last_frame: tool.schema.string().optional() },
      execute: (args, ctx = {}) => {
        const model = args.model || "minimax-h3"
        assertLoraAccelerationSupported(model, args.accelerate_lora)
        return request(options, "/v1/videos/estimate", {
          method: "POST",
          body: JSON.stringify({ ...args, model, mode: args.mode || (args.first_frame ? "i2v" : "t2v") }),
          signal: ctx.abort,
        })
      },
    }),
    videogen_generate_t2v: submitTool(options, false, "minimax-h3", watch, true),
    videogen_generate_flf2v: submitTool(options, true, "wan2.1-flf2v-14b", watch),
    videogen_generate_i2v: submitTool(options, false, "wan2.2-i2v-a14b", watch),
    videogen_get_video_status: tool({
      description: "Check a video job without waiting for generation. Includes phase, progress, requested and actual video specifications when available.",
      args: { job_id: tool.schema.string().min(1).describe("Job id returned by a video submit tool.") },
      execute: ({ job_id }, ctx = {}) => request(options, `/v1/videos/${encodeURIComponent(job_id)}`, { signal: ctx.abort }),
    }),
    videogen_get_video_result: tool({
      description: "Download the completed video, frame previews, manifest and HTML preview. Returns requested/actual specs and prompt; unfinished jobs return status.",
      args: { job_id: tool.schema.string().min(1) },
      execute: ({ job_id }, ctx = {}) => downloadResult(options, job_id, ctx.abort),
    }),
    videogen_list_video_jobs: tool({
      description: "List video jobs with prompts, input frames and specifications; filter by project and paginate with next_offset.",
      args: {
        project: tool.schema.string().optional(),
        limit: tool.schema.number().int().min(1).max(200).optional(),
        offset: tool.schema.number().int().min(0).optional(),
      },
      execute: (args, ctx = {}) => {
        const query = new URLSearchParams(Object.entries(args).filter(([, value]) => value !== undefined))
        return request(options, `/v1/videos?${query}`, { signal: ctx.abort })
      },
    }),
    videogen_get_config: tool({
      description: "Show allowed input directories, an account health summary, and each local ModelScope account's state and magicube balance. Stale accounts are preflighted together.",
      args: {},
      async execute(_args, ctx = {}) {
        const [media, accountPayload] = await Promise.all([
          request(options, "/v1/media/roots", { signal: ctx.abort }),
          request(options, "/v1/accounts", { signal: ctx.abort }),
        ])
        let accountsState = accountPayload
        const accounts = Array.isArray(accountPayload.accounts) ? accountPayload.accounts : []
        if (accounts.some(account =>
          account.stale && account.enabled !== false && account.health !== "refreshing")) {
          try {
            const refreshed = await request(options, "/v1/accounts/refresh-all", {
              method: "POST", body: "{}", signal: ctx.abort, timeoutMs: 15_000,
            })
            if (Array.isArray(refreshed.accounts)) accountsState = { ...accountPayload, ...refreshed }
          } catch (error) {
            if (ctx.abort?.aborted) throw error
            // Keep the snapshot when talking to an older service without bulk refresh.
          }
        }
        const finalAccounts = Array.isArray(accountsState.accounts) ? accountsState.accounts : []
        return {
          ...media,
          ...accountsState,
          summary: summarizeAccounts(finalAccounts),
          usage_unit: "魔粒",
          routing: options.routing || "balanced", preferred_account: options.preferredAccount,
          generation_defaults: {
            accelerate_lora: { "minimax-h3": true, other_models: false },
            acceleration_supported_models: ["minimax-h3"],
            accelerated_steps: 4,
            add_watermark: false,
          },
          routing_modes: { preferred: "首选账号", balanced: "VideoGen 均衡负载：剩余魔粒最多优先，余额相同选队列最短" },
        }
      },
    }),
    videogen_refresh_account: tool({
      description: "Refresh one saved ModelScope account's login and magicube balance on demand. This briefly launches that account's browser and returns cached state with stale=true if it is still starting.",
      args: { account: tool.schema.string().min(1).describe("Configured ModelScope account ID, such as account-1.") },
      execute: ({ account }, ctx = {}) => request(options, `/v1/accounts/${encodeURIComponent(account)}/refresh`, {
        method: "POST", body: "{}", signal: ctx.abort, timeoutMs: 30_000,
      }),
    }),
    videogen_prepare_frames: tool({
      description: "Validate frame paths before submitting; explicitly enable copying images outside allowed directories.",
      args: { first_frame: tool.schema.string().min(1), last_frame: tool.schema.string().optional(), copy_to_media_root: tool.schema.boolean().optional() },
      execute: (args, ctx = {}) => prepareFrames(args, options, ctx.abort),
    }),
  }
}
