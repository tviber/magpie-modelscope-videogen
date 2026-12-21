"""模型常量、输入参数与帧文件校验、请求指纹计算及错误脱敏。

将纯校验与数据结构逻辑从调度主循环剥离，便于单独阅读与测试。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from PIL import Image

from . import provider as ms_provider

DEFAULT_MODEL = "wan2.1-flf2v-14b"

# BOOTSTRAP ONLY. The authoritative list of available ModelScope video models and their
# parameters comes from the signed-in account's `defaultTemplateV2` response (see
# model_catalog_from_template). These tables are used solely before any account has
# connected (and by old unit tests), so the service still has something to validate against.
MODEL_IDS = {
    "wan2.1-flf2v-14b": "WAN_VIDEO_2_1_FLF2V_14_B",
    "wan2.2-i2v-a14b": "WAN_VIDEO_2_2_I2V_A_14_B",
    "wan2.2-ti2v-5b": "WAN_VIDEO_2_2_TI2V_5_B",
    "minimax-h3": "MINIMAX_H3",
    "ltx-2.3": "LTX_VIDEO_2_3",
    "wan2.2-t2v-a14b": "WAN_VIDEO_2_2_T2V_A_14_B",
    "wan2.1-t2v-1.3b": "WAN_VIDEO_2_1_T2V_1_3_B",
    "wan2.1-t2v-14b": "WAN_VIDEO_2_1_T2V_14_B",
    "wan2.1-i2v-14b": "WAN_VIDEO_2_1_I2V_14_B",
}
LAST_FRAME_MODELS = {DEFAULT_MODEL, "minimax-h3", "ltx-2.3"}
TEXT_MODELS = {
    "minimax-h3", "ltx-2.3", "wan2.2-ti2v-5b", "wan2.2-t2v-a14b",
    "wan2.1-t2v-1.3b", "wan2.1-t2v-14b",
}
IMAGE_MODELS = set(MODEL_IDS) - {"wan2.2-t2v-a14b", "wan2.1-t2v-1.3b", "wan2.1-t2v-14b"}
MODEL_ALIASES = {**MODEL_IDS, **{value: value for value in MODEL_IDS.values()}}

# Old public ids whose spelling differs from the sub_label-derived alias (kept so existing
# callers/records still resolve; they map to the server's sub_value).
LEGACY_MODEL_ALIASES = {
    "wan2.1-flf2v-14b": "WAN_VIDEO_2_1_FLF2V_14_B",
    "wan2.1-i2v-14b": "WAN_VIDEO_2_1_I2V_14_B",
    "ltx-2.3": "LTX_VIDEO_2_3",
}
PREDICT_TYPE_MODES = {"TXT_2_VIDEO": "t2v", "IMG_2_VIDEO": "i2v", "FLF_2_VIDEO": "flf2v"}
# MiniMax-H3's 4-step LoRA acceleration is a ModelScope web-UI feature flag, not part of the
# template payload; it is the only model where `videoInferenceArgs.accelerateLora` applies.
LORA_ACCELERATION_MODELS = {"minimax-h3"}


def _model_alias(name):
    return re.sub(r"[\s_]+", "-", name.lower()).strip("-")


def model_spec_from_template(entry):
    """Turn one `defaultTemplateV2` supportSDVersionList entry into the public model spec:
    id (alias), sub_value, supported modes, server defaults, preset sizes."""
    sub_value = str(entry.get("sub_value") or "").strip()
    name = str(entry.get("sub_label") or entry.get("label") or sub_value).strip()
    alias = _model_alias(name) or _model_alias(sub_value)
    modes = [PREDICT_TYPE_MODES[t] for t in entry.get("supportType") or [] if t in PREDICT_TYPE_MODES]
    params = (entry.get("defaultParams") or {}).get("basicDiffusionArgs") or {}
    defaults = {}
    for source, target in (("width", "width"), ("height", "height"), ("totalSeconds", "seconds"),
                           ("numInferenceSteps", "num_inference_steps"), ("guidanceScale", "guidance_scale")):
        value = params.get(source)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            defaults[target] = value
    sizes = []
    for item in (entry.get("videoSizeSlider") or {}).get("large") or []:
        if isinstance(item, dict) and item.get("width") and item.get("height"):
            sizes.append({"width": int(item["width"]), "height": int(item["height"]),
                          "label": str(item.get("label") or "")})
    accelerated = alias in LORA_ACCELERATION_MODELS
    return {
        "id": alias, "sub_value": sub_value, "name": name, "label": str(entry.get("label") or ""),
        "version_id": entry.get("versionId"),
        "modes": modes,
        "first_frame_required": "t2v" not in modes,
        "image_to_video_supported": "i2v" in modes,
        "text_to_video_supported": "t2v" in modes,
        "last_frame_supported": "flf2v" in modes,
        "acceleration_supported": accelerated, "acceleration_default": accelerated,
        "acceleration_steps": 4 if accelerated else None,
        "defaults": defaults, "sizes": sizes,
        "default_negative_prompt": entry.get("negativePrompt") or None,
    }


def model_catalog_from_template(models):
    """alias -> spec for every video model the signed-in ModelScope account can use
    (`MS.models`, the `supportSDVersionList` keyed by sub_value)."""
    catalog = {}
    for sub_value, entry in (models or {}).items():
        if not isinstance(entry, dict):
            continue
        if not entry.get("sub_value"):
            entry = {**entry, "sub_value": sub_value}
        spec = model_spec_from_template(entry)
        if spec["sub_value"] and spec["modes"]:
            catalog[spec["id"]] = spec
    return catalog


def bootstrap_model_catalog():
    """Fallback alias -> spec built from the static tables; only used until the first
    ModelScope template arrives (then the fetched catalog replaces it)."""
    catalog = {}
    for alias, sub_value in MODEL_IDS.items():
        modes = []
        if alias in TEXT_MODELS:
            modes.append("t2v")
        if alias in IMAGE_MODELS:
            modes.append("i2v")
        if alias in LAST_FRAME_MODELS:
            modes.append("flf2v")
        accelerated = alias in LORA_ACCELERATION_MODELS
        catalog[alias] = {
            "id": alias, "sub_value": sub_value, "name": alias, "label": alias, "version_id": None,
            "modes": modes,
            "first_frame_required": "t2v" not in modes,
            "image_to_video_supported": "i2v" in modes,
            "text_to_video_supported": "t2v" in modes,
            "last_frame_supported": "flf2v" in modes,
            "acceleration_supported": accelerated, "acceleration_default": accelerated,
            "acceleration_steps": 4 if accelerated else None,
            "defaults": {}, "sizes": [], "default_negative_prompt": None,
        }
    return catalog

MAX_BODY_BYTES = 64 * 1024
MAX_FRAME_BYTES = 30 * 1024 * 1024
MAX_PROMPT_CHARS = 20_000
MAX_STYLE_CHARS = 4_000
MAX_DURATION_SECONDS = 10
MAX_PROJECT_CHARS = 160
TERMINAL_PROVIDER_STATES = {"SUCCEED", "FAILED", "CANCELED"}
ACTIVE_STATES = (
    "queued", "uploading", "submitting", "in_progress",
    "download_pending", "unknown_submission", "paused",
)
PROTOCOL_VERSION = 3
PUBLIC_STATUS = {
    "queued": "queued",
    "uploading": "in_progress",
    "submitting": "in_progress",
    "in_progress": "in_progress",
    "download_pending": "in_progress",
    "unknown_submission": "in_progress",
    "completed": "completed",
    "failed": "failed",
    "paused": "paused",
    "cancelled": "cancelled",
}


class ServiceError(ValueError):
    def __init__(self, message, status=400, code="invalid_request_error", details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details


def env_value(name, default=None):
    """Read a VIDEOGEN_* setting with a fallback to its legacy WAN_* name."""
    if name in os.environ:
        return os.environ[name]
    if name.startswith("VIDEOGEN_"):
        legacy = "WAN_" + name[len("VIDEOGEN_"):]
        if legacy in os.environ:
            return os.environ[legacy]
    return default


def safe_provider_failure(stage, exc=None, payload=None):
    """Keep only documented error fields, never entire responses or exception text."""
    payload = payload if isinstance(payload, dict) else {}
    reason = next(
        (payload[k] for k in ("errorMessage", "failReason", "failureReason", "message")
         if isinstance(payload.get(k), str) and payload[k].strip()),
        None,
    )
    if isinstance(exc, ms_provider.SubmissionRejected):
        reason = str(exc)
    if reason:
        reason = re.sub(r"https?://[^\s]+", "[URL removed]", reason)
        reason = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]+", "[email removed]", reason)
        reason = re.sub(r"(?:[A-Za-z]:\\|/(?:Users|home|tmp|private)/)[^\s,;]+", "[path removed]", reason)
        reason = re.sub(
            r"(?i)\b(token|cookie|authorization|password|secret|session)\b\s*[:=]\s*[^\s,;]+",
            r"\1=[redacted]", reason,
        )
        reason = re.sub(r"\b(?:Bearer\s+)?[A-Za-z0-9_+=/-]{32,}\b", "[redacted]", reason)
        reason = reason[:400]
    code = payload.get("errorCode") or payload.get("code") or getattr(exc, "code", None)
    code = str(code) if isinstance(code, (str, int)) and re.fullmatch(r"[\w.-]{1,64}", str(code)) else None
    constraint = None
    if reason:
        size_error = re.search(r"(width|height|dimension|resolution|size|pixel|edge|side|尺寸|分辨率|宽|高|边长)", reason, re.I)
        maximum_error = re.search(r"(max(?:imum)?|greater than|exceed(?:s|ed)?|too large|超过|最大|上限)", reason, re.I)
        if size_error and maximum_error:
            constraint = {"type": "max_dimension"}
            limit = re.search(
                r"(?:max(?:imum)?|limit|not exceed|exceed(?:s|ed)?|up to|上限|最大值|不超过|至多)"
                r"[^\d]{0,40}(\d{3,5})\s*(?:px|pixels?|像素)?",
                reason, re.I,
            )
            if limit:
                constraint["maximum"] = int(limit.group(1))
                constraint["source"] = "provider_error_message"
    return {
        "stage": stage,
        "provider_code": code,
        "provider_reason": reason,
        "reason_available": bool(reason),
        "message": reason or "服务端未提供原因。",
        "constraint": constraint,
        "http_status": getattr(exc, "status", None) if isinstance(exc, ms_provider.ModelScopeAPIError) else None,
        "exception_type": type(exc).__name__ if exc else None,
    }


def default_data_dir():
    data_dir = env_value("VIDEOGEN_SERVICE_DATA_DIR")
    if data_dir:
        return Path(data_dir).expanduser()
    return Path.home() / ".magpie-modelscope-videogen"


def parse_accounts(raw=None):
    named = env_value("VIDEOGEN_MODELSCOPE_ACCOUNTS") if raw is None else None
    if named:
        try:
            accounts = json.loads(named)
        except json.JSONDecodeError as exc:
            raise ServiceError("VIDEOGEN_MODELSCOPE_ACCOUNTS must be a JSON object of stable IDs to CDP URLs") from exc
        return {} if accounts == {} else validate_accounts(accounts)
    cdp_urls = env_value("VIDEOGEN_MODELSCOPE_CDP_URLS")
    if raw is None and cdp_urls is None:
        return {}
    raw = raw if raw is not None else cdp_urls
    urls = [item.strip() for item in raw.split(",") if item.strip()]
    if not urls:
        raise ServiceError("VIDEOGEN_MODELSCOPE_CDP_URLS must contain at least one CDP URL")
    if len(set(urls)) != len(urls):
        raise ServiceError("VIDEOGEN_MODELSCOPE_CDP_URLS contains duplicate URLs")
    return urls


def validate_accounts(accounts):
    if not isinstance(accounts, dict) or not accounts:
        raise ServiceError("Configure at least one stable account ID and CDP URL")
    for account, url in accounts.items():
        if not isinstance(account, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", account):
            raise ServiceError("Account IDs must contain only letters, numbers, underscores and hyphens")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ServiceError("Account CDP URLs must use HTTP or HTTPS")
    if len(set(accounts.values())) != len(accounts):
        raise ServiceError("Account CDP URLs must be unique")
    return accounts


def parse_media_roots(raw=None):
    raw = raw if raw is not None else env_value("VIDEOGEN_MEDIA_ROOTS")
    if not raw:
        raise ServiceError("Set VIDEOGEN_MEDIA_ROOTS to one or more directories containing input frames")
    roots = [Path(part.strip()).expanduser().resolve() for part in raw.split(os.pathsep) if part.strip()]
    if not roots or any(not path.is_dir() for path in roots):
        raise ServiceError("VIDEOGEN_MEDIA_ROOTS must contain existing directories")
    return roots


def _parse_size(value):
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ServiceError("size must be a string such as '1280x720'")
    match = re.fullmatch(r"\s*(\d{2,4})\s*[xX]\s*(\d{2,4})\s*", value)
    if not match:
        raise ServiceError("size must be written as WIDTHxHEIGHT, such as '1280x720'")
    width, height = map(int, match.groups())
    if not (256 <= width <= 1536 and 256 <= height <= 1536):
        raise ServiceError("width and height must each be between 256 and 1536")
    if width % 16 or height % 16:
        raise ServiceError("width and height must be multiples of 16")
    return width, height


def _infer_dimensions(image_path):
    with Image.open(image_path) as image:
        source_w, source_h = image.size
    source_long = max(source_w, source_h)
    max_source_edge = min(source_long, 1280)
    pairs = [
        (width, height)
        for width in range(256, 1281, 16)
        for height in range(256, 1281, 16)
        if abs((width / height) / (source_w / source_h) - 1) <= 0.015
    ]
    if not pairs:
        raise ServiceError("frame aspect ratio cannot be represented by supported dimensions")
    at_or_below_source = [
        (width, height) for width, height in pairs if max(width, height) <= max_source_edge
    ]
    if at_or_below_source:
        return max(
            at_or_below_source,
            key=lambda pair: (max(pair), -abs((pair[0] / pair[1]) / (source_w / source_h) - 1)),
        )
    above_source = [(width, height) for width, height in pairs if max(width, height) > max_source_edge]
    return min(
        above_source or pairs,
        key=lambda pair: (max(pair), abs((pair[0] / pair[1]) / (source_w / source_h) - 1)),
    )


def _validate_frame(value, roots):
    if not isinstance(value, str) or not value:
        raise ServiceError("frame inputs must be absolute local file paths")
    source = Path(value).expanduser()
    if not source.is_absolute():
        raise ServiceError("frame inputs must be absolute local file paths")
    try:
        resolved = source.resolve(strict=True)
    except OSError as exc:
        raise ServiceError("frame file is unavailable") from exc
    if not resolved.is_file():
        raise ServiceError("frame input is not a file")
    if not any(resolved == root or root in resolved.parents for root in roots):
        allowed = [str(root) for root in roots]
        raise ServiceError(
            f"frame file is outside VIDEOGEN_MEDIA_ROOTS. Allowed directories: {', '.join(allowed)}. "
            "Move the image there, or use copy_to_media_root=true in the Magpie submit tool.",
            code="frame_outside_media_roots",
            details={"allowed_roots": allowed},
        )
    if resolved.stat().st_size > MAX_FRAME_BYTES:
        raise ServiceError("frame file is larger than 30 MiB")
    try:
        with Image.open(resolved) as image:
            width, height = image.size
            image.verify()
    except Exception as exc:
        raise ServiceError("frame file is not a readable image") from exc
    if width < 16 or height < 16 or width > 16384 or height > 16384:
        raise ServiceError("frame image dimensions must be between 16 and 16384 pixels")
    return resolved, width, height


def _fingerprint(
    first_frame, last_frame, prompt, model, seconds, width, height, style,
    negative_prompt, seed, project=None, shot=None, account=None, routing=None,
    preferred_account=None, generation_params=None,
):
    digest = hashlib.sha256()
    for image_path in (first_frame, last_frame):
        content = b"" if image_path is None else Path(image_path).read_bytes()
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    fields = {
        "prompt": prompt,
        "model": model,
        "seconds": seconds,
        "width": width,
        "height": height,
        "style": style,
        "negative_prompt": negative_prompt,
        "seed": seed,
    }
    # Keep legacy hashes unchanged for requests without grouping or account selection.
    for key, value in (
        ("project", project), ("shot", shot), ("account", account),
        ("routing", routing), ("preferred_account", preferred_account),
    ):
        if value is not None:
            fields[key] = value
    if generation_params:
        fields["generation_params"] = generation_params
    digest.update(json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())
    return "sha256:" + digest.hexdigest()
