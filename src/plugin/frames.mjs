// 输入帧路径校验与本地暂存（staging）。
//
// Python 服务端出于安全考虑只读 VIDEOGEN_MEDIA_ROOTS 内的图片，且绝不开放任意路径复制接口；
// 当帧位于允许目录之外且用户显式传入 copy_to_media_root=true 时，由插件端在本机复制到
// 第一个允许目录的临时子目录，再交由服务端做图片内容与尺寸校验。

import { constants } from "node:fs"
import { chmod, copyFile, mkdtemp, realpath, rm, stat } from "node:fs/promises"
import { basename, isAbsolute, join, relative, sep } from "node:path"

import { request, serviceUrl } from "./http.mjs"

export async function mediaRoots(options, signal) {
  return (await request(options, "/v1/media/roots", { signal })).roots || []
}

function insideRoot(path, roots) {
  return roots.some(root => {
    const rel = relative(root, path)
    return rel === "" || (rel !== ".." && !rel.startsWith(`..${sep}`) && !isAbsolute(rel))
  })
}

async function prepareFrame(path, options, signal, copyToRoot, roots, created) {
  if (!isAbsolute(path)) throw new Error("VideoGen frame paths must be absolute local paths")
  // Resolve symlinks and '..' before checking containment; the service checks again.
  const source = await realpath(path)
  const info = await stat(source)
  if (!info.isFile() || info.size > 30 * 1024 * 1024) throw new Error("video frames must be regular files no larger than 30 MiB")
  const allowed = await Promise.all(roots.map(root => realpath(root)))
  let candidate = source
  if (!insideRoot(source, allowed)) {
    if (!copyToRoot) {
      throw new Error(`Frame is outside VIDEOGEN_MEDIA_ROOTS. Allowed directories: ${roots.join(", ")}. Set copy_to_media_root=true to copy this image into the first allowed directory.`)
    }
    const host = new URL(serviceUrl(options)).hostname
    if (!["127.0.0.1", "localhost", "[::1]"].includes(host)) throw new Error("Automatic frame copying requires a service on this computer")
    if (!allowed.length) throw new Error("video service did not report an input directory")
    const directory = await mkdtemp(join(allowed[0], ".magpie-videogen-"))
    created.push(directory)
    candidate = join(directory, basename(source))
    await copyFile(source, candidate, constants.COPYFILE_EXCL)
    await chmod(candidate, 0o600)
  }
  signal?.throwIfAborted()
  await request(options, "/v1/frames/validate", {
    method: "POST", body: JSON.stringify({ first_frame: candidate }), signal,
  })
  return candidate
}

export async function prepareFrames(args, options, signal) {
  const roots = await mediaRoots(options, signal)
  const created = []
  try {
    const first_frame = await prepareFrame(args.first_frame, options, signal, args.copy_to_media_root === true, roots, created)
    const last_frame = args.last_frame
      ? await prepareFrame(args.last_frame, options, signal, args.copy_to_media_root === true, roots, created) : undefined
    return { first_frame, last_frame, copied_directories: created, allowed_roots: roots }
  } catch (error) {
    await Promise.all(created.map(directory => rm(directory, { recursive: true, force: true })))
    throw error
  }
}
