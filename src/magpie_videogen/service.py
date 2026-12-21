"""ModelScope VideoGen 核心调度服务（VideoGenService）。

职责边界：
- 本模块只负责多账号任务调度、余额路由、托管浏览器进程编排与 worker 生命周期；
- 参数与帧校验在 validation.py，SQLite 持久化在 store.py，浏览器探测在 browser.py，
  HTTP 路由在 http_api.py，命令行入口（含 doctor/init）在 cli.py。
- 为保持向后兼容，本模块仍导出历史公开符号与 main() 入口。
"""

from __future__ import annotations

import json
import math
import os
import re
import signal
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from . import __version__
from . import provider as ms_provider
from .browser import _browser_executable, _free_cdp_port
from .cli import main
from .http_api import _error_payload, make_handler
from .store import JobStore
from .validation import (
    ACTIVE_STATES,
    DEFAULT_MODEL,
    LEGACY_MODEL_ALIASES,
    MAX_BODY_BYTES,
    MAX_DURATION_SECONDS,
    MAX_FRAME_BYTES,
    MAX_PROJECT_CHARS,
    MAX_PROMPT_CHARS,
    MAX_STYLE_CHARS,
    PROTOCOL_VERSION,
    PUBLIC_STATUS,
    TERMINAL_PROVIDER_STATES,
    ServiceError,
    _fingerprint,
    _infer_dimensions,
    _parse_size,
    _validate_frame,
    bootstrap_model_catalog,
    default_data_dir,
    env_value,
    model_catalog_from_template,
    parse_accounts,
    parse_media_roots,
    safe_provider_failure,
    validate_accounts,
)

REGISTRY_VERSION = 2
_PROCESS_SCAN_POPEN = subprocess.Popen
_ACCOUNT_RELOGIN_CODES = {
    "account_identity_mismatch",
    "account_binding_required",
    "duplicate_account_identity",
}
_ACCOUNT_EXPIRED_PATTERN = re.compile(
    r"(?:HTTP\s*(?:401|403)\b|rejected|session.*(?:expired|invalid|missing|required)|"
    r"no usable.*session|not signed in|login required|会话.*(?:过期|失效))",
    re.I,
)
_ACCOUNT_HEALTH_HINTS = {
    "expired": "会话已过期，请重新登录这个账号",
    "blocked": "浏览器身份与账号绑定不一致，请重新登录原 ModelScope 账号",
    "disabled": "此账号已停用",
    "unverified": "尚未校验登录状态，请立即校验",
    "refreshing": "正在校验登录状态",
    "browser": "浏览器启动失败，稍后会自动重试",
    "balance": "魔粒余额暂不可用，稍后会自动重试",
    "network": "网络连接失败，稍后会自动重试",
    "error": "暂时不可用，稍后会自动重试",
}


def _session_needs_relogin(text):
    return bool(_ACCOUNT_EXPIRED_PATTERN.search(str(text or "")))


def _failure_health(exc):
    code = getattr(exc, "code", None)
    text = str(exc)
    if code in _ACCOUNT_RELOGIN_CODES:
        return "blocked", "identity_mismatch", _ACCOUNT_HEALTH_HINTS["blocked"]
    if (
        _session_needs_relogin(text)
        or (
            isinstance(exc, ms_provider.ModelScopeAPIError)
            and getattr(exc, "status", None) in (401, 403)
        )
    ):
        return "expired", "session_expired", _ACCOUNT_HEALTH_HINTS["expired"]
    if code in ("browser_launch_failed", "browser_not_found", "browser_limit_reached") or re.search(
        r"browser|chromium|playwright", text, re.I,
    ):
        return "error", "browser_launch_failed", _ACCOUNT_HEALTH_HINTS["browser"]
    if re.search(r"network|timed? out|timeout|connection|connect|网络", text, re.I):
        return "error", "network", _ACCOUNT_HEALTH_HINTS["network"]
    if re.search(r"balance|余额", text, re.I):
        return "error", "balance_unavailable", _ACCOUNT_HEALTH_HINTS["balance"]
    return "error", str(code or "account_error"), _ACCOUNT_HEALTH_HINTS["error"]


def _setting(value, name, default, cast, minimum=None):
    if value is None:
        value = env_value(name, default)
    try:
        result = cast(value)
    except (TypeError, ValueError) as exc:
        raise ServiceError(f"{name} must be a valid {cast.__name__}") from exc
    if minimum is not None and result < minimum:
        raise ServiceError(f"{name} must be at least {minimum}")
    return result


class VideoGenService:
    def __init__(
        self, *, data_dir=None, accounts=None, media_roots=None, poll_seconds=15,
        idle_seconds=None, max_browsers=None, watchdog_seconds=None,
        browser_cpu_percent=None, browser_cpu_samples=None, worker_hung_seconds=None,
        routing_refresh_seconds=None,
    ):
        account_urls = accounts if accounts is not None else parse_accounts()
        configured_accounts = set(account_urls) if isinstance(account_urls, dict) else {
            ms_provider.account_label(index) for index in range(len(account_urls))
        }
        self.account_urls = dict(account_urls) if isinstance(account_urls, dict) else {
            ms_provider.account_label(index): url for index, url in enumerate(account_urls)
        }
        if self.account_urls:
            validate_accounts(self.account_urls)
        configured_roots = (
            tuple(Path(p).expanduser().resolve() for p in media_roots)
            if media_roots is not None else tuple(parse_media_roots())
        )
        if not configured_roots:
            raise ServiceError("VIDEOGEN_MEDIA_ROOTS must contain at least one directory")
        self._configured_accounts = frozenset(configured_accounts)
        self.store = JobStore(data_dir or default_data_dir())
        registry_path = self.store.data_dir / "browser-accounts.json"
        self._enabled_accounts = set(configured_accounts)
        try:
            saved_accounts = json.loads(registry_path.read_text(encoding="utf-8"))
            if not isinstance(saved_accounts, dict):
                raise ServiceError("Saved browser account registry is invalid")
            registry = self._parse_browser_registry(saved_accounts)
            registry_urls = {account: entry["url"] for account, entry in registry.items()}
            if registry_urls:
                validate_accounts(registry_urls)
            configured_ports = {
                urlsplit(url).port for url in self.account_urls.values()
                if urlsplit(url).port is not None
            }
            for account, entry in registry.items():
                url = entry["url"]
                if account in self.account_urls and (self.store.data_dir / "browser-profiles" / account).is_dir():
                    # The registry contains the last dynamically allocated port.
                    # A configured managed account will receive a new port at start.
                    if entry["explicit"]:
                        if entry["enabled"]:
                            self._enabled_accounts.add(account)
                        else:
                            self._enabled_accounts.discard(account)
                    continue
                if account in self.account_urls and self.account_urls[account] != url:
                    raise ServiceError(f"Saved browser account conflicts with configured account {account}")
                # Managed browser ports are ephemeral. If an old registry points
                # at a port now reserved by a manually configured account, assign
                # a fresh local port before validating the merged account map.
                if account not in self.account_urls and urlsplit(url).port in configured_ports:
                    url = f"http://127.0.0.1:{_free_cdp_port(excluded=configured_ports)}"
                self.account_urls.setdefault(account, url)
                if account not in configured_accounts:
                    configured_ports.add(urlsplit(url).port)
                if entry["explicit"]:
                    if entry["enabled"]:
                        self._enabled_accounts.add(account)
                    else:
                        self._enabled_accounts.discard(account)
        except FileNotFoundError:
            pass
        except (json.JSONDecodeError, TypeError) as exc:
            raise ServiceError("Saved browser account registry is invalid") from exc
        if self.account_urls:
            validate_accounts(self.account_urls)
        # A local account profile marks a configured endpoint as service-managed.
        # This lets launchd restart its Chrome and keeps manual CDP endpoints
        # externally managed when no private profile exists.
        managed_accounts = {
            account for account in configured_accounts
            if (self.store.data_dir / "browser-profiles" / account).is_dir()
        }
        self._startup_accounts = configured_accounts - managed_accounts
        self._enabled_accounts &= set(self.account_urls)
        lock_path = self.store.data_dir / ".service.lock"
        self._service_lock = lock_path.open("a+b")
        os.chmod(lock_path, 0o600)
        try:
            if os.name == "nt":
                if lock_path.stat().st_size == 0:
                    self._service_lock.write(b"\0")
                    self._service_lock.flush()
                self._service_lock.seek(0)
                msvcrt.locking(self._service_lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(self._service_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._service_lock.close()
            raise ServiceError("another VideoGen service is already running", 409, "service_already_running") from exc
        self.accounts = list(self.account_urls)
        self.account_labels = {account: account for account in self.accounts}
        self._profile_lock = threading.Lock()
        self._accounts_lock = threading.RLock()
        self._submit_lock = threading.Lock()
        self._browser_lock = threading.RLock()
        self._process_state_lock = threading.RLock()
        self._browser_processes = {}
        self._browser_modes = {}
        self._pending_accounts = set()
        self._account_unavailable_since = {}
        self._account_operations = {account: threading.Lock() for account in self.accounts}
        self._account_stop_events = {account: threading.Event() for account in self.accounts}
        self._account_wakeups = {account: threading.Event() for account in self.accounts}
        self._account_refresh_requests = set()
        self._account_refreshing = set()
        self._worker_threads = {}
        self._worker_heartbeats = {}
        self._last_busy_at = {account: time.monotonic() for account in self.accounts}
        self._slot_condition = threading.Condition(self._accounts_lock)
        self._account_slots = set()
        self._browser_watchdog_state = {}
        self._browser_state_path = self.store.data_dir / "browser-processes.json"
        self._profiles_dir = self.store.data_dir / "browser-profiles"
        self._running = False
        self._supervisor_thread = None
        self._watchdog_thread = None
        self.idle_seconds = _setting(
            idle_seconds, "VIDEOGEN_SERVICE_IDLE_SECONDS", "120", float, 0,
        )
        self.max_browsers = _setting(
            max_browsers, "VIDEOGEN_SERVICE_MAX_BROWSERS", "2", int, 1,
        )
        self.watchdog_seconds = _setting(
            watchdog_seconds, "VIDEOGEN_SERVICE_WATCHDOG_SECONDS", "30", float, 0.01,
        )
        self.browser_cpu_percent = _setting(
            browser_cpu_percent, "VIDEOGEN_SERVICE_BROWSER_CPU_PERCENT", "80", float, 1,
        )
        self.browser_cpu_samples = _setting(
            browser_cpu_samples, "VIDEOGEN_SERVICE_BROWSER_CPU_SAMPLES", "3", int, 1,
        )
        self.worker_hung_seconds = _setting(
            worker_hung_seconds, "VIDEOGEN_SERVICE_WORKER_HUNG_SECONDS", "600", float, 1,
        )
        self.routing_refresh_seconds = _setting(
            routing_refresh_seconds, "VIDEOGEN_SERVICE_ROUTING_REFRESH_SECONDS", "5", float, 0,
        )
        self.account_profiles = {
            account: {
                "id": account, "label": account, "balance": None,
                "status": "connecting" if account in self._enabled_accounts else "disabled",
                "checked_at": None, "enabled": account in self._enabled_accounts,
                "unit": "魔粒", "balance_error": None, "session_error": None,
                "last_ok_at": None, "error_code": None, "session_expires_at": None,
            }
            for account in self.accounts
        }
        self.store.configure_accounts(self.accounts)
        self.media_roots = configured_roots
        self.poll_seconds = max(2, int(poll_seconds))
        # ModelScope video models + their parameters, fetched from defaultTemplateV2 when an
        # account connects (persisted so a restart keeps the last known catalog).
        self.model_catalog = {}
        self.model_catalog_meta = None
        self._load_model_catalog()
        self.stop_event = threading.Event()
        self.workers = []
        from .login import LoginManager
        self.logins = LoginManager(self)
        self.store.recover()
        missing_accounts = self.store.active_accounts() - set(self.accounts)
        if missing_accounts:
            self._service_lock.close()
            labels = ", ".join(sorted(missing_accounts))
            raise ServiceError(
                f"Active jobs require the previously configured ModelScope sessions: {labels}",
                409, "missing_job_account",
            )

    @staticmethod
    def _generation_params(body, model=None):
        result = {}
        for name, default in (("accelerate_lora", model == "minimax-h3"), ("add_watermark", False)):
            value = body.get(name, default)
            if not isinstance(value, bool):
                raise ServiceError(f"{name} must be a boolean")
            result[name] = value
        if result["accelerate_lora"] and model != "minimax-h3":
            raise ServiceError("LoRA acceleration is supported only for minimax-h3")
        if model == "minimax-h3" and not result["accelerate_lora"]:
            # 4-step LoRA acceleration is the cheap mode; a plain H3 run wastes magicubes.
            raise ServiceError("minimax-h3 requires accelerate_lora=true (4-step LoRA acceleration)")
        for name in ("checkpoint_version_id", "vae_version_id", "num_inference_steps"):
            value = body.get(name)
            if value is not None:
                if (
                    not isinstance(value, int) or isinstance(value, bool)
                    or value < 1 or (name == "num_inference_steps" and value > 50)
                ):
                    raise ServiceError(
                        f"{name} must be a positive integer"
                        + (" from 1 to 50" if name == "num_inference_steps" else "")
                    )
                result[name] = value
        value = body.get("guidance_scale")
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 1.5 <= value <= 20:
                raise ServiceError("guidance_scale must be from 1.5 to 20")
            result["guidance_scale"] = value
        if result["accelerate_lora"] and "num_inference_steps" in result and result["num_inference_steps"] != 4:
            raise ServiceError("accelerate_lora uses 4 steps; disable it to set num_inference_steps")
        loras = body.get("loras", [])
        if not isinstance(loras, list) or len(loras) > 6:
            raise ServiceError("loras must be a list of at most 6 entries")
        clean, seen = [], set()
        for entry in loras:
            if not isinstance(entry, dict) or set(entry) - {"model_version_id", "scale", "trigger_words"}:
                raise ServiceError("LoRA entries accept model_version_id, scale and trigger_words")
            version, scale, words = entry.get("model_version_id"), entry.get("scale", 1), entry.get("trigger_words", [])
            if isinstance(version, bool) or not isinstance(version, int) or version < 1 or version in seen:
                raise ServiceError("LoRA model_version_id must be a unique positive integer")
            if isinstance(scale, bool) or not isinstance(scale, (int, float)) or not math.isfinite(scale) or not -10 <= scale <= 10:
                raise ServiceError("LoRA scale must be from -10 to 10")
            if not isinstance(words, list) or len(words) > 32 or any(not isinstance(w, str) or len(w) > 1000 for w in words):
                raise ServiceError("LoRA trigger_words must contain at most 32 strings of at most 1000 characters")
            seen.add(version)
            clean.append({"model_version_id": version, "scale": scale, "trigger_words": words})
        result["loras"] = clean
        return result

    def _normalize_model(self, model):
        if isinstance(model, str) and "/" in model:
            model = model.rsplit("/", 1)[-1]
        catalog = self.active_model_catalog()
        if isinstance(model, str):
            if model in catalog:
                return model
            if model in LEGACY_MODEL_ALIASES:
                model = LEGACY_MODEL_ALIASES[model]
            for alias, spec in catalog.items():
                if spec.get("sub_value") == model:
                    return alias
        choices = ", ".join(catalog)
        raise ServiceError(f"model must be one of: {choices}")

    @staticmethod
    def account_summary(records):
        summary = {
            "total": len(records), "ok": 0, "expired": 0, "blocked": 0,
            "error": 0, "unverified": 0, "disabled": 0,
        }
        for record in records:
            health = record.get("health")
            if health in summary and health != "total":
                summary[health] += 1
        return summary

    def _account_health(self, profile, *, refreshing=False, pending=False):
        status = profile.get("status") or "unavailable"
        internal_code = profile.get("error_code")
        enabled = profile.get("enabled", status != "disabled")
        checked_at = profile.get("checked_at")
        if pending:
            if refreshing:
                return "refreshing", None, _ACCOUNT_HEALTH_HINTS["refreshing"]
            return "unverified", None, _ACCOUNT_HEALTH_HINTS["unverified"]
        if status == "disabled" or not enabled:
            return "disabled", "account_disabled", _ACCOUNT_HEALTH_HINTS["disabled"]
        if refreshing:
            return "refreshing", None, _ACCOUNT_HEALTH_HINTS["refreshing"]
        combined_error = " ".join(
            value for value in (profile.get("session_error"), profile.get("balance_error"))
            if isinstance(value, str) and value
        )
        if (
            status == "blocked"
            or internal_code in _ACCOUNT_RELOGIN_CODES
            or internal_code == "identity_mismatch"
        ):
            return "blocked", "identity_mismatch", _ACCOUNT_HEALTH_HINTS["blocked"]
        if internal_code == "session_expired" or _session_needs_relogin(combined_error):
            return "expired", "session_expired", _ACCOUNT_HEALTH_HINTS["expired"]
        if checked_at is None:
            return "unverified", None, _ACCOUNT_HEALTH_HINTS["unverified"]
        if status == "connected":
            balance_error = profile.get("balance_error")
            if balance_error:
                return "error", "balance_unavailable", _ACCOUNT_HEALTH_HINTS["balance"]
            return "ok", None, None
        if status == "connecting":
            return "unverified", None, _ACCOUNT_HEALTH_HINTS["unverified"]
        failure_code = internal_code or "account_error"
        if failure_code == "browser_launch_failed":
            hint = _ACCOUNT_HEALTH_HINTS["browser"]
        elif failure_code == "network":
            hint = _ACCOUNT_HEALTH_HINTS["network"]
        elif failure_code == "balance_unavailable":
            hint = _ACCOUNT_HEALTH_HINTS["balance"]
        else:
            hint = _ACCOUNT_HEALTH_HINTS["error"]
        return "error", failure_code, hint

    def account_snapshot(self, account=None):
        with self._accounts_lock:
            refreshing = set(self._account_refreshing)
            pending = set(self._pending_accounts)
        with self._profile_lock:
            records = [dict(value) for value in self.account_profiles.values()]
        now = time.time()
        for value in records:
            health, error_code, hint = self._account_health(
                value,
                refreshing=value["id"] in refreshing,
                pending=value["id"] in pending,
            )
            last_ok_at = value.get("last_ok_at")
            if last_ok_at is None and value.get("status") == "connected":
                last_ok_at = value.get("checked_at")
            unavailable_since = self._account_unavailable_since.get(value["id"])
            value.update({
                "stale": value["checked_at"] is None or now - value["checked_at"] > 120,
                "health": health,
                "needs_relogin": health in ("expired", "blocked"),
                "error_code": error_code,
                "hint": hint,
                "unavailable_since": unavailable_since if health in ("expired", "blocked", "error") else None,
                "last_ok_at": last_ok_at,
                "session_expires_at": value.get("session_expires_at"),
            })
            if health == "refreshing":
                value["refresh_pending"] = True
            else:
                value.pop("refresh_pending", None)
            value["balance_cached"] = (
                value["balance"] is not None and (value["stale"] or health != "ok")
            )
        if account is None:
            return records
        result = next((value for value in records if value["id"] == account), None)
        if result is None:
            raise ServiceError("Account not found.", 404, "not_found_error")
        return result

    def account_overview(self):
        accounts = self.account_snapshot()
        return {"accounts": accounts, "summary": self.account_summary(accounts)}

    def refresh_all_accounts(self):
        """Wake every idle enabled account without serializing browser launches."""
        accounts = self.account_snapshot()
        running_states = (
            "uploading", "submitting", "in_progress", "download_pending", "unknown_submission",
        )
        with self.store._connect() as db:
            active = {
                row["account"] for row in db.execute(
                    "SELECT DISTINCT account FROM jobs WHERE status IN (%s)"
                    % ",".join("?" for _ in running_states),
                    running_states,
                ).fetchall()
            }
        with self._accounts_lock:
            holders = set(self._account_slots)
        free_slots = max(0, self.max_browsers - len(holders))
        scheduled, skipped = [], []
        for item in accounts:
            account = item["id"]
            if item["health"] == "disabled" or item.get("enabled") is False:
                skipped.append(account)
            elif item.get("needs_relogin") or item["health"] in ("expired", "blocked"):
                # Re-verifying an expired session can only fail with 401. Waking it would burn
                # a browser slot that a healthy (freshly logged-in) account needs.
                skipped.append(account)
            elif item["health"] == "refreshing":
                skipped.append(account)
            elif account in self._pending_accounts or self.logins.is_active(account):
                skipped.append(account)
            elif account in active:
                skipped.append(account)
            elif account in holders:
                # Its worker already holds a browser slot; only wake it to re-verify.
                scheduled.append(account)
            elif free_slots <= 0:
                skipped.append(account)
            else:
                scheduled.append(account)
                free_slots -= 1
        with self._accounts_lock:
            if not self._running or self.stop_event.is_set():
                scheduled = []
            else:
                for account in scheduled:
                    self._account_refresh_requests.add(account)
                    self._account_refreshing.add(account)
        for account in scheduled:
            self._wake_account(account)
        return {
            **self.account_overview(),
            "scheduled_accounts": scheduled,
            "skipped_accounts": skipped,
        }

    def refresh_account(self, account):
        """Refresh one account on demand while retaining its last-known state."""
        if account not in self.account_urls:
            raise ServiceError("Account not found.", 404, "not_found_error")
        with self._profile_lock:
            profile = dict(self.account_profiles.get(account) or {})
        previous = profile.get("checked_at") or 0
        with self._accounts_lock:
            if not self._running or self.stop_event.is_set():
                return self.account_snapshot(account)
            self._account_refresh_requests.add(account)
            self._account_refreshing.add(account)
        self._wake_account(account)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not self.stop_event.is_set():
            snapshot = self.account_snapshot(account)
            if (snapshot.get("checked_at") or 0) > previous:
                with self._accounts_lock:
                    self._account_refresh_requests.discard(account)
                    self._account_refreshing.discard(account)
                snapshot = self.account_snapshot(account)
                return snapshot
            self.stop_event.wait(0.1)
        snapshot = self.account_snapshot(account)
        snapshot["refresh_pending"] = True
        return snapshot

    def _refresh_account(self, ms, account):
        with self._accounts_lock:
            self._account_refreshing.add(account)
        try:
            return self._refresh_account_verified(ms, account)
        except Exception as exc:
            self._record_account_failure(account, exc)
            raise
        finally:
            with self._accounts_lock:
                self._account_refreshing.discard(account)

    def _refresh_account_verified(self, ms, account):
        # Never publish a name/balance before verifying the bound browser identity.
        self.store.verify_identity(account, ms.identity())
        label = ms.profile()
        balance, balance_error = None, None
        try:
            raw = ms.balance()
            raw = raw.get("available_balance") if isinstance(raw, dict) else raw
            if isinstance(raw, bool) or raw is None:
                raise ValueError("No available balance")
            balance = float(raw)
            if not math.isfinite(balance) or balance < 0:
                raise ValueError("Invalid available balance")
        except Exception as exc:
            balance = None
            balance_error = (
                str(exc) if isinstance(exc, RuntimeError) and "ModelScope" in str(exc)
                else "魔粒余额暂不可用；稍后自动重试"
            )
        self.store.verify_identity(account, ms.identity())
        now = time.time()
        with self._profile_lock:
            if balance_error:
                self._account_unavailable_since.setdefault(account, now)
            else:
                self._account_unavailable_since.pop(account, None)
            previous = self.account_profiles.get(account) or {}
            self.account_profiles[account] = {
                "id": account, "label": label, "balance": balance, "unit": "魔粒",
                "status": "connected", "checked_at": now, "balance_error": balance_error,
                "session_error": None, "enabled": account in self._enabled_accounts,
                "last_ok_at": now, "error_code": None,
                "session_expires_at": previous.get("session_expires_at"),
            }

    def _record_account_failure(self, account, exc):
        health, error_code, _hint = _failure_health(exc)
        with self._accounts_lock:
            self._account_refreshing.discard(account)
        with self._profile_lock:
            profile = self.account_profiles.get(account) or {}
            self._account_unavailable_since.setdefault(account, time.time())
            detail = str(exc) if isinstance(exc, RuntimeError) and "ModelScope" in str(exc) else None
            if isinstance(exc, ServiceError) and exc.code in _ACCOUNT_RELOGIN_CODES:
                detail = f"{account} 的浏览器登录身份与原绑定不一致，请重新登录此账号的原 ModelScope 身份。"
            self.account_profiles[account] = {
                "id": account,
                "label": profile.get("label") or account,
                "balance": None, "unit": "魔粒",
                "status": "blocked" if health == "blocked" else "unavailable",
                "checked_at": time.time(), "balance_error": None,
                "enabled": account in self._enabled_accounts,
                "session_error": detail or "请检查浏览器登录、本机服务和账号绑定",
                "last_ok_at": profile.get("last_ok_at") or (
                    profile.get("checked_at") if profile.get("status") == "connected" else None
                ),
                "error_code": error_code,
                "session_expires_at": profile.get("session_expires_at"),
            }

    def validate_frames(self, body):
        if not body.get("first_frame"):
            raise ServiceError("first_frame is required")
        frames = {}
        for field in ("first_frame", "last_frame"):
            if body.get(field) is not None:
                _, width, height = _validate_frame(body[field], self.media_roots)
                frames[field] = {"width": width, "height": height}
        return {"valid": True, "frames": frames}

    def _schedulable_accounts(self):
        return [
            account for account in self.accounts
            if account in self._enabled_accounts
            and account not in self._pending_accounts
            and not self.logins.is_active(account)
        ]

    def _fresh_available_accounts(self, eligible):
        now = time.time()
        with self._profile_lock:
            profiles = {account: dict(self.account_profiles.get(account) or {}) for account in eligible}
        available = []
        for account in eligible:
            profile = profiles.get(account) or {}
            balance = profile.get("balance")
            if (
                profile.get("status") == "connected"
                and profile.get("checked_at") is not None
                and now - profile["checked_at"] <= 120
                and isinstance(balance, (int, float))
                and not isinstance(balance, bool)
                and math.isfinite(balance)
                and balance > 0
            ):
                available.append(account)
        return available, profiles

    def _known_balances(self, eligible):
        with self._profile_lock:
            return any(
                (self.account_profiles.get(account) or {}).get("balance") is not None
                for account in eligible
            )

    def _refresh_routing_accounts(self, eligible):
        """Wake enabled accounts long enough to refresh stale balances before routing."""
        if not self._running or not eligible or self.routing_refresh_seconds <= 0:
            return False
        for account in eligible:
            self._wake_account(account)
        deadline = time.monotonic() + self.routing_refresh_seconds
        while not self.stop_event.is_set():
            available, _ = self._fresh_available_accounts(eligible)
            if available:
                return True
            if time.monotonic() >= deadline:
                # The refresh was attempted; callers may fall back to the last
                # known positive balance when the lazy browser launch is slow.
                return True
            self.stop_event.wait(min(0.1, self.routing_refresh_seconds))
        return False

    def _account_profile_fresh(self, account):
        with self._profile_lock:
            profile = dict(self.account_profiles.get(account) or {})
        return (
            profile.get("status") == "connected"
            and profile.get("checked_at") is not None
            and time.time() - profile["checked_at"] <= 120
        )

    def _await_account_online(self, account):
        if not self._running or self._account_profile_fresh(account):
            return
        self._wake_account(account)
        deadline = time.monotonic() + max(2.0, self.routing_refresh_seconds)
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            if self._account_profile_fresh(account):
                return
            self.stop_event.wait(0.1)

    def _account_unavailable_error(self, accounts, code, profiles=None):
        if isinstance(profiles, dict) and profiles and all(
            "health" in record for record in profiles.values()
        ):
            by_id = profiles
        elif isinstance(profiles, list) and profiles and all("health" in record for record in profiles):
            by_id = {record["id"]: record for record in profiles}
        else:
            by_id = {record["id"]: record for record in self.account_snapshot()}
        records = [by_id[account] for account in accounts if account in by_id]
        relogin = [record for record in records if record.get("needs_relogin")]
        guidance = "请到 Magpie → Providers → ModelScope VideoGen 点「重新登录此账号」。"
        all_need_relogin = bool(accounts) and len(relogin) == len(accounts)
        if code == "no_available_account" and not all_need_relogin:
            message = "没有余额有效且已登录的账号，请刷新余额或重新登录。"
        elif relogin:
            if len(accounts) == 1:
                message = relogin[0].get("hint") or "此账号需要重新登录"
            elif all_need_relogin and all(
                record.get("health") == "expired" for record in relogin
            ):
                message = f"{len(accounts)} 个账号的 ModelScope 会话均已过期"
            elif all_need_relogin:
                message = f"{len(accounts)} 个账号均需要重新登录 ModelScope"
            else:
                message = relogin[0].get("hint") or "账号需要重新登录"
            message = f"{message}。{guidance}"
        else:
            message = {
                "preferred_account_unavailable": "首选账号当前不可用，请更换首选账号或使用均衡模式。",
                "no_available_account": "没有余额有效且已登录的账号，请刷新余额或重新登录。",
                "account_unavailable": "账号当前不可用，请稍后重试或重新登录。",
            }.get(code, "账号当前不可用，请稍后自动重试或手动刷新。")
        return ServiceError(message, 409, code)

    def _connect_account(self, playwright, account):
        managed = account not in self._startup_accounts
        deadline = time.monotonic() + (15 if managed else 0)
        while True:
            try:
                ms = ms_provider.connect(playwright, self.account_urls[account])
                # ModelScope's defaultTemplateV2 is the source of truth for which video
                # models exist and what defaults/sizes they accept.
                models = getattr(ms, "models", None)
                if isinstance(models, dict):
                    self._learn_model_catalog(account, models)
                return ms
            except Exception:
                if (
                    not managed
                    or self.stop_event.is_set()
                    or time.monotonic() >= deadline
                ):
                    raise
                self.stop_event.wait(0.25)

    def submit(self, body, idempotency_header=None):
        # Selection and durable insertion are one scheduling operation.
        with self._submit_lock:
            return self._submit(body, idempotency_header)

    def _submit(self, body, idempotency_header=None, *, quote_only=False):
        if not isinstance(body, dict):
            raise ServiceError("request body must be a JSON object")
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ServiceError("prompt must be a non-empty string")
        if len(prompt) > MAX_PROMPT_CHARS:
            raise ServiceError(f"prompt must be at most {MAX_PROMPT_CHARS} characters")
        project = body.get("project")
        if project is not None:
            if not isinstance(project, str) or not project.strip() or len(project) > MAX_PROJECT_CHARS:
                raise ServiceError(f"project must be a non-empty string of at most {MAX_PROJECT_CHARS} characters")
            project = project.strip()
        shot = body.get("shot")
        if shot is not None:
            if not isinstance(shot, str) or not shot.strip() or len(shot) > MAX_PROJECT_CHARS:
                raise ServiceError("shot must be a non-empty string of at most 160 characters")
            shot = shot.strip()
        requested_account = body.get("account")
        if requested_account is not None and (not isinstance(requested_account, str) or requested_account not in self.accounts):
            raise ServiceError("account must be one of the configured account IDs")

        routing = body.get("routing")
        if routing not in (None, "preferred", "balanced"):
            raise ServiceError("routing must be preferred or balanced")
        preferred_account = body.get("preferred_account")
        if preferred_account is not None and (not isinstance(preferred_account, str) or preferred_account not in self.accounts):
            raise ServiceError("preferred_account must be one of the configured account IDs")

        model = self._normalize_model(body.get("model", DEFAULT_MODEL))
        model_spec = self.active_model_catalog()[model]
        mode = body.get("mode", "i2v")
        if mode not in ("i2v", "t2v"):
            raise ServiceError("mode must be i2v or t2v")
        if mode == "t2v" and "t2v" not in model_spec["modes"]:
            raise ServiceError("this model does not support text-to-video")
        if mode == "i2v" and not ({"i2v", "flf2v"} & set(model_spec["modes"])):
            raise ServiceError("this model requires text-to-video mode")
        first_value = body.get("first_frame", body.get("image"))
        last_value = body.get("last_frame")
        first_path = last_path = None
        if mode == "t2v":
            if first_value is not None or last_value is not None:
                raise ServiceError("text-to-video does not accept input frames")
            width, height = _parse_size(body.get("size")) or (1280, 720)
        else:
            if first_value is None:
                raise ServiceError("first_frame is required; use an absolute local image path")
            first_path, source_w, source_h = _validate_frame(first_value, self.media_roots)
            if last_value is not None:
                last_path, last_w, last_h = _validate_frame(last_value, self.media_roots)
                if abs(last_w / last_h - source_w / source_h) > 0.015:
                    raise ServiceError("first_frame and last_frame must have matching aspect ratios")
            width, height = _parse_size(body.get("size")) or _infer_dimensions(first_path)
            if abs(width / height - source_w / source_h) > 0.015:
                raise ServiceError("size must preserve the first frame's aspect ratio")

        duration_value = body.get("seconds", body.get("duration", 5))
        if isinstance(duration_value, bool):
            raise ServiceError("seconds must be a whole number from 1 to 10")
        try:
            duration_float = float(duration_value)
        except (TypeError, ValueError) as exc:
            raise ServiceError("seconds must be a whole number from 1 to 10") from exc
        if not duration_float.is_integer() or not 1 <= duration_float <= MAX_DURATION_SECONDS:
            raise ServiceError("seconds must be a whole number from 1 to 10")
        seconds = int(duration_float)
        if last_path is not None and not model_spec.get("last_frame_supported"):
            raise ServiceError("this model does not support last_frame")
        style = body.get("style")
        negative_prompt = body.get("negative_prompt")
        for name, value in (("style", style), ("negative_prompt", negative_prompt)):
            if value is not None and not isinstance(value, str):
                raise ServiceError(f"{name} must be a string when provided")
            if isinstance(value, str) and len(value) > MAX_STYLE_CHARS:
                raise ServiceError(f"{name} must be at most {MAX_STYLE_CHARS} characters")
        seed = body.get("seed", -1)
        if not isinstance(seed, int) or isinstance(seed, bool) or seed < -1 or seed > 2_147_483_647:
            raise ServiceError("seed must be -1 or a non-negative 32-bit integer")
        generation_params = self._generation_params(body, model)
        generation_params["mode"] = mode
        if quote_only:
            return {
                "model": model, "prompt": prompt, "seconds": seconds, "width": width, "height": height,
                "style": style, "negative_prompt": negative_prompt, "seed": seed,
                "generation_params": generation_params, "account": requested_account,
            }
        supplied_metadata = body.get("input_metadata") or {}
        if not isinstance(supplied_metadata, dict):
            raise ServiceError("input_metadata must be an object")
        idempotency_key = idempotency_header or body.get("idempotency_key")
        if idempotency_key is not None:
            if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 200:
                raise ServiceError("idempotency_key must be a non-empty string of at most 200 characters")
            idempotency_key = idempotency_key.strip()

        fingerprint = _fingerprint(
            first_path, last_path, prompt, model, seconds, width, height,
            style, negative_prompt, seed, project, shot, requested_account,
            routing, preferred_account, generation_params,
        )
        previous = self.store.get_by_idempotency(idempotency_key)
        if previous:
            if previous["input_fingerprint"] != fingerprint:
                # A retry of a pre-VideoGen request must still return its old job
                # even though new requests now have explicit generation defaults.
                advanced = {
                    "mode", "accelerate_lora", "num_inference_steps", "guidance_scale",
                    "loras", "checkpoint_version_id", "vae_version_id", "add_watermark",
                }
                legacy = _fingerprint(
                    first_path, last_path, prompt, model, seconds, width, height,
                    style, negative_prompt, seed, project, shot, requested_account,
                    routing, preferred_account,
                )
                if previous.get("generation_params") or advanced.intersection(body) or previous["input_fingerprint"] != legacy:
                    raise ServiceError("idempotency key was already used for different input", 409, "idempotency_conflict")
            self._wake_account(previous["account"])
            return previous, False

        job_id = "videogen_" + uuid.uuid4().hex
        job_dir = self.store.jobs_dir / job_id
        input_dir = job_dir / "inputs"
        job_dir.mkdir(mode=0o700)
        input_dir.mkdir(mode=0o700)
        first_copy = None
        if first_path:
            first_copy = input_dir / ("first" + (first_path.suffix.lower() or ".img"))
            shutil.copyfile(first_path, first_copy)
            first_copy.chmod(0o600)
        last_copy = None
        if last_path is not None:
            last_copy = input_dir / ("last" + (last_path.suffix.lower() or ".img"))
            shutil.copyfile(last_path, last_copy)
            last_copy.chmod(0o600)
        stored_fingerprint = _fingerprint(
            first_copy, last_copy, prompt, model, seconds, width, height,
            style, negative_prompt, seed, project, shot, requested_account,
            routing, preferred_account, generation_params,
        )

        eligible = self._schedulable_accounts()
        if requested_account is not None:
            if requested_account in self._pending_accounts or self.logins.is_active(requested_account):
                shutil.rmtree(job_dir, ignore_errors=True)
                raise ServiceError("账号正在登录，请完成登录后再提交任务。", 409, "account_login_pending")
            requested_profile = self.account_snapshot(requested_account)
            if requested_profile.get("needs_relogin"):
                shutil.rmtree(job_dir, ignore_errors=True)
                raise self._account_unavailable_error(
                    [requested_account], "account_unavailable", [requested_profile],
                )
            routing_accounts = [requested_account]
        else:
            eligible_profiles = {
                record["id"]: record for record in self.account_snapshot()
            }
            known_relogin = [
                account for account in eligible
                if (eligible_profiles.get(account) or {}).get("needs_relogin")
            ]
            eligible = [account for account in eligible if account not in known_relogin]
            if not eligible:
                shutil.rmtree(job_dir, ignore_errors=True)
                if known_relogin:
                    if routing == "preferred" and preferred_account is not None:
                        raise self._account_unavailable_error(
                            [preferred_account], "preferred_account_unavailable",
                        )
                    raise self._account_unavailable_error(
                        known_relogin, "no_available_account",
                    )
                raise ServiceError(
                    "没有启用的账号，请先登录账号或启用已有账号。",
                    409, "no_enabled_account",
                )
            routing_accounts = eligible
        counts = self.store.active_counts(routing_accounts)
        if requested_account:
            account = requested_account
        elif routing is None:
            # Preserve the legacy HTTP API's queue-only scheduling.
            account = min(routing_accounts, key=lambda candidate: counts.get(candidate, 0))
        else:
            available, profiles = self._fresh_available_accounts(routing_accounts)
            refreshed = False
            now = time.time()
            stale_connected = any(
                (profiles.get(account) or {}).get("status") == "connected"
                and (
                    (profiles.get(account) or {}).get("checked_at") is None
                    or now - (profiles.get(account) or {})["checked_at"] > 120
                )
                for account in routing_accounts
            )
            if not available and stale_connected:
                refreshed = self._refresh_routing_accounts(routing_accounts)
                if refreshed:
                    available, profiles = self._fresh_available_accounts(routing_accounts)
            known_balance = self._known_balances(routing_accounts)
            current_profiles = {
                record["id"]: record for record in self.account_snapshot()
            }
            if not available and all(
                (current_profiles.get(account) or {}).get("needs_relogin")
                for account in routing_accounts
            ):
                shutil.rmtree(job_dir, ignore_errors=True)
                if routing == "preferred" and preferred_account is not None:
                    raise self._account_unavailable_error(
                        [preferred_account], "preferred_account_unavailable", current_profiles,
                    )
                raise self._account_unavailable_error(
                    routing_accounts, "no_available_account", current_profiles,
                )
            if available:
                if routing == "preferred":
                    account = preferred_account or available[0]
                    if account not in available:
                        shutil.rmtree(job_dir, ignore_errors=True)
                        raise self._account_unavailable_error(
                            [account], "preferred_account_unavailable", profiles,
                        )
                else:
                    # Equivalent to a max-heap top; do not invent deductions before
                    # ModelScope reports the actual available wallet balance.
                    account = min(available, key=lambda a: (-profiles[a]["balance"], counts[a], a))
            elif not known_balance:
                # A cold registry has no wallet snapshot to compare. Queue on the
                # enabled account with the shortest queue; the worker will refresh
                # the real balance as soon as the lazy browser comes up.
                if routing == "preferred":
                    account = preferred_account or routing_accounts[0]
                    if account not in routing_accounts:
                        shutil.rmtree(job_dir, ignore_errors=True)
                        raise self._account_unavailable_error(
                            [account], "preferred_account_unavailable", profiles,
                        )
                else:
                    account = min(routing_accounts, key=lambda a: (counts.get(a, 0), a))
            elif refreshed:
                # A refresh attempt raced with a slow browser launch. Prefer the
                # last known positive balance over rejecting an otherwise valid job.
                stale_positive = [
                    a for a in routing_accounts
                    if (profiles.get(a) or {}).get("status") == "connected"
                    and isinstance((profiles.get(a) or {}).get("balance"), (int, float))
                    and not isinstance((profiles.get(a) or {}).get("balance"), bool)
                    and math.isfinite((profiles.get(a) or {})["balance"])
                    and (profiles.get(a) or {})["balance"] > 0
                ]
                if stale_positive:
                    if routing == "preferred":
                        account = preferred_account or stale_positive[0]
                        if account not in stale_positive:
                            shutil.rmtree(job_dir, ignore_errors=True)
                            raise self._account_unavailable_error(
                                [account], "preferred_account_unavailable", profiles,
                            )
                    else:
                        account = max(
                            stale_positive,
                            key=lambda a: (profiles[a]["balance"], -counts.get(a, 0)),
                        )
                else:
                    shutil.rmtree(job_dir, ignore_errors=True)
                    raise self._account_unavailable_error(
                        routing_accounts, "no_available_account", profiles,
                    )
            else:
                if routing == "preferred" and preferred_account is not None:
                    shutil.rmtree(job_dir, ignore_errors=True)
                    raise self._account_unavailable_error(
                        [preferred_account], "preferred_account_unavailable", profiles,
                    )
                shutil.rmtree(job_dir, ignore_errors=True)
                raise self._account_unavailable_error(
                    routing_accounts, "no_available_account", profiles,
                )
        input_metadata = {}
        for role, path, w, h in (
            ("first_frame", first_path, source_w if first_path else None, source_h if first_path else None),
            ("last_frame", last_path, last_w if last_path else None, last_h if last_path else None),
        ):
            if path:
                supplied = supplied_metadata.get(role) or {}
                name = supplied.get("name") if isinstance(supplied, dict) else None
                if not isinstance(name, str) or not name.strip() or len(name) > 255 or Path(name).name != name:
                    name = path.name
                input_metadata[role] = {"name": name, "width": w, "height": h}
        now = time.time()
        row = {
            "id": job_id,
            "status": "queued",
            "created_at": now,
            "updated_at": now,
            "prompt": prompt,
            "first_frame": self.store.relative_data_path(first_copy) if first_copy else "",
            "last_frame": self.store.relative_data_path(last_copy) if last_copy else None,
            "model": model,
            "seconds": seconds,
            "width": width,
            "height": height,
            "style": style,
            "negative_prompt": negative_prompt,
            "seed": seed,
            "input_fingerprint": stored_fingerprint,
            "idempotency_key": idempotency_key,
            "account": account,
            "project": project,
            "shot": shot,
            "input_metadata": json.dumps(input_metadata, ensure_ascii=False),
            "generation_params": json.dumps(generation_params, ensure_ascii=False),
        }
        try:
            self.store.insert(row)
        except sqlite3.IntegrityError:
            shutil.rmtree(job_dir, ignore_errors=True)
            previous = self.store.get_by_idempotency(idempotency_key)
            if previous and previous["input_fingerprint"] == stored_fingerprint:
                self._wake_account(previous["account"])
                return previous, False
            raise ServiceError("could not create job because the idempotency key is already in use", 409, "idempotency_conflict")
        self._wake_account(account)
        return self.store.get(job_id), True

    def public_job(self, job, base_path="/v1/videos"):
        internal_status = job["status"]
        status = PUBLIC_STATUS[internal_status]
        # ModelScope's status API does not promise a measured completion percent.
        progress = 100 if internal_status == "completed" else None
        phase = {
            "queued": "Waiting for an account worker",
            "uploading": "Uploading input frames",
            "submitting": "Submitting to ModelScope",
            "in_progress": "Generating on ModelScope",
            "download_pending": "Fetching generated video",
            "unknown_submission": "Submission needs reconciliation",
            "completed": "Video ready",
            "failed": "Generation failed",
            "paused": "Local queue paused",
            "cancelled": "Local waiting task cancelled",
        }[internal_status]
        estimate = json.loads(job["estimate"]) if job.get("estimate") else None
        now = time.time()
        last_poll = job.get("last_polled_at")
        terminal = internal_status in ("completed", "failed", "cancelled")
        elapsed_end = job.get("completed_at") or (job["updated_at"] if terminal else now)
        result = {
            "id": job["id"],
            "object": "video",
            "model": job["model"],
            "status": status,
            "progress": progress,
            "phase": phase,
            "progress_kind": "complete" if internal_status == "completed" else "indeterminate",
            "progress_message": (job.get("error") or phase) + (
                ". ModelScope does not provide a reliable percentage or remaining time."
                if internal_status == "in_progress" else ""
            ),
            "estimated_remaining_seconds": None,
            "elapsed_seconds": max(0, int(elapsed_end - job["created_at"])),
            "last_polled_at": int(last_poll) if last_poll else None,
            "poll_age_seconds": max(0, int(now - last_poll)) if last_poll else None,
            "status_stale": bool(last_poll and not terminal and now - last_poll > max(60, self.poll_seconds * 3)),
            "poll_after_seconds": None if terminal else self.poll_seconds,
            "queue_position": self.store.queue_position(job),
            "created_at": int(job["created_at"]),
            "updated_at": int(job["updated_at"]),
            "seconds": job["seconds"],
            "size": f"{job['width']}x{job['height']}",
            "requested": {
                "seconds": job["seconds"], "size": f"{job['width']}x{job['height']}",
                "width": job["width"], "height": job["height"], "fps": None,
            },
            "project": job.get("project"),
            "shot": job.get("shot"),
            "account": self.account_labels.get(job["account"], "unconfigured-account"),
            "account_id": job["account"],
            "provider_task_id": job.get("provider_task_id"),
            "estimate": estimate,
            "error": job.get("error"),
            "internal_status": internal_status,
            "provider_status": job.get("provider_status"),
            "estimate_unit": "魔粒",
        }
        profile = next((p for p in self.account_snapshot() if p["id"] == job["account"]), None)
        connection = "unconfigured" if profile is None else profile["status"]
        unavailable = profile is None or connection != "connected"
        peers = self.store.account_jobs(job["account"])
        uncertain = next((p for p in peers if p["status"] in ("submitting", "unknown_submission")), None)
        next_job = self.store.next_for_account(job["account"])
        blocker = uncertain or (next_job if next_job and next_job["id"] != job["id"] else None)
        reason = None
        if not terminal:
            if internal_status == "paused":
                reason = "此任务已暂停，恢复后才会提交。"
            elif internal_status == "unknown_submission":
                reason = "提交结果不明，需要核对原账号的服务端任务；不会自动重发。"
            elif unavailable:
                reason = "账号连接不可用或状态过期，等待账号恢复。"
            elif internal_status == "queued" and blocker:
                reason = f"等待同账号任务 {blocker['id']}（{blocker['status']}）。"
            elif result["status_stale"]:
                reason = "任务状态查询已过期，等待下一次成功查询。"
        waiting = [p["id"] for p in peers if p["status"] == "queued" and p["id"] != job["id"]]
        result["connection"] = {
            "status": connection,
            "stale": profile["stale"] if profile else True,
            "health": profile.get("health") if profile else "unverified",
            "error_code": profile.get("error_code") if profile else "account_not_configured",
            "error": (
                profile.get("hint") or profile.get("session_error")
                if profile else "账号未配置"
            ),
            "unavailable_since": (
                profile.get("unavailable_since") if profile
                else self._account_unavailable_since.get(job["account"])
            ),
        }
        holds_queue = not terminal and (
            (next_job and next_job["id"] == job["id"]) or internal_status == "unknown_submission"
        )
        result["blockage"] = {
            "reason": reason,
            "blocked_by_job_id": blocker["id"] if blocker and internal_status == "queued" else None,
            "waiting_job_ids": waiting if holds_queue else [],
        }
        result["last_confirmed_provider_status"] = job.get("provider_status")
        result["execution_phase"] = phase
        if reason:
            result["phase"] = reason
            result["progress_message"] = reason + (
                f" 服务端最后状态：{job['provider_status']}。" if job.get("provider_status") else ""
            )
        queued_end = job.get("started_at") or (elapsed_end if terminal else now)
        submitted = job.get("submitted_at")
        generation_end = job.get("completed_at") or (job["updated_at"] if terminal else now)
        result["timing"] = {
            "queue_seconds": max(0, int(queued_end - job["created_at"])),
            "generation_seconds": max(0, int(generation_end - submitted)) if submitted else None,
            "since_last_successful_poll_seconds": result["poll_age_seconds"],
            "connection_unavailable_seconds": (
                max(0, int(now - result["connection"]["unavailable_since"]))
                if result["connection"]["unavailable_since"] else None
            ),
        }
        result["failure"] = json.loads(job["failure_details"]) if job.get("failure_details") else None
        safe_to_resubmit = internal_status == "failed" and not job.get("provider_task_id")
        if job.get("provider_task_id"):
            remote_task_created = True
        elif internal_status in ("queued", "uploading", "paused", "cancelled"):
            remote_task_created = False
        elif internal_status == "failed" and result["failure"] and result["failure"].get("stage") in (
            "upload", "request", "estimate", "submit",
        ):
            remote_task_created = False
        else:
            remote_task_created = None
        result["recovery"] = {
            "safe_to_resubmit": safe_to_resubmit,
            "remote_task_created": remote_task_created,
            "charge_possible": remote_task_created,
            "retry_guidance": (
                "reconcile_before_retry" if internal_status == "unknown_submission"
                else "inspect_existing_task" if job.get("provider_task_id")
                else "safe_to_resubmit" if safe_to_resubmit else None
            ),
            "action": (
                "reconcile" if internal_status == "unknown_submission"
                else "restore_account" if not terminal and unavailable
                else "resume" if internal_status == "paused"
                else "inspect_provider_task_before_retry" if internal_status == "failed" and job.get("provider_task_id")
                else None
            ),
            "actual_charge": None,
            "charge_verified": False,
        }
        result["quality_acceptance"] = "not_evaluated"
        result["estimate_kind"] = "estimated_cost_not_duration_or_final_charge"
        result["actual"] = None
        result["spec_warnings"] = []
        if job.get("actual_metadata"):
            actual = json.loads(job["actual_metadata"])
            result["actual"] = {key: actual.get(key) for key in ("duration", "width", "height", "fps", "frame_count")}
            if actual.get("duration") and abs(actual["duration"] - job["seconds"]) > 0.1:
                result["spec_warnings"].append(
                    f"Requested {job['seconds']}s; actual {actual['duration']:.3f}s. Adjust timing in the editor."
                )
            if actual.get("width") and actual.get("height") and (actual["width"], actual["height"]) != (job["width"], job["height"]):
                result["spec_warnings"].append(
                    f"Requested {job['width']}x{job['height']}; actual {actual['width']}x{actual['height']}. Review cropping or padding."
                )
        result["prompt"] = job["prompt"]
        result["generation_params"] = json.loads(job.get("generation_params") or "{}")
        result["style"] = job.get("style")
        result["negative_prompt"] = job.get("negative_prompt")
        metadata = json.loads(job.get("input_metadata") or "{}")
        result["input_frames"] = [
            {"role": field, **metadata.get(field, {}), "preview_url": f"{base_path}/{job['id']}/frames/{field}"}
            for field in ("first_frame", "last_frame") if job.get(field)
        ]
        if job.get("result_path"):
            result["output_path"] = job["result_path"]
            result["content_url"] = f"{base_path}/{job['id']}/content"
        return result

    def job_details(self, job):
        """Backfill old completed outputs when explicitly inspected, without regenerating."""
        if job["status"] == "completed" and job.get("result_path") and not job.get("actual_metadata"):
            from .media import InvalidVideoError, validate_video_file
            try:
                actual = validate_video_file(self.store.resolve_data_path(job["result_path"]))
                with self.store._connect() as db:
                    db.execute("UPDATE jobs SET actual_metadata=? WHERE id=?", (json.dumps(actual), job["id"]))
                job = self.store.get(job["id"])
            except (InvalidVideoError, ServiceError):
                pass
        result = self.public_job(job)
        result["events"] = self.store.events(job["id"])
        return result

    def control_job(self, job_id, body):
        action = body.get("action")
        if action not in ("pause", "resume", "cancel", "reassign", "resolve"):
            raise ServiceError("action must be pause, resume, cancel, reassign or resolve")
        with self._submit_lock:
            job = self.store.get(job_id)
            if job is None:
                raise ServiceError("video job not found", 404, "not_found_error")
            operation = self._account_operations[job["account"]]
            if not operation.acquire(blocking=False):
                raise ServiceError("账号正在操作任务，请稍后重试。", 409, "account_busy")
            try:
                job = self.store.get(job_id)
                if action == "resolve":
                    return self.resolve_unknown_submission(job_id, body)
                if job["status"] not in ("queued", "paused") or job.get("provider_task_id"):
                    raise ServiceError("仅尚未提交的 queued/paused 任务可执行此操作。", 409, "invalid_job_state")
                if action == "reassign":
                    target = body.get("account")
                    if not isinstance(target, str) or target not in self.accounts:
                        raise ServiceError("account must be a configured account ID")
                    p = self.account_snapshot(target)
                    if target in self._pending_accounts or self.logins.is_active(target) or p["status"] != "connected":
                        raise self._account_unavailable_error(
                            [target], "account_unavailable", [p],
                        )
                    self.store.update(job_id, account=target, error=None)
                    self._wake_account(target)
                else:
                    self.store.update(
                        job_id,
                        status={"pause": "paused", "resume": "queued", "cancel": "cancelled"}[action],
                        completed_at=time.time() if action == "cancel" else None,
                        error=None,
                    )
                    if action == "resume":
                        self._wake_account(self.store.get(job_id)["account"])
                return self.store.get(job_id)
            finally:
                operation.release()

    def diagnostics(self):
        accounts = self.account_snapshot()
        with self.store._connect() as db:
            rows = db.execute(
                "SELECT id,account,status FROM jobs WHERE status IN "
                "('queued','paused','unknown_submission','in_progress','download_pending','submitting','uploading')"
            ).fetchall()
        unhealthy = {
            account["id"] for account in accounts
            if account.get("health") not in ("ok", "refreshing") or account.get("stale")
        }
        return {
            "service_version": __version__,
            "protocol_version": PROTOCOL_VERSION,
            "workers": [
                {
                    "account": a,
                    "alive": bool(
                        self._worker_threads.get(a) is not None
                        and self._worker_threads[a].is_alive()
                    ),
                }
                for a in self.accounts
            ],
            "browsers": [
                {
                    "account": account,
                    "pid": self._real_pid(getattr(process, "pid", None)),
                    "headless": self._browser_modes.get(account),
                }
                for account, process in self._browser_processes.items()
            ],
            "browser_limits": {
                "max_browsers": self.max_browsers,
                "idle_seconds": self.idle_seconds,
                "watchdog_seconds": self.watchdog_seconds,
                "browser_cpu_percent": self.browser_cpu_percent,
                "browser_cpu_samples": self.browser_cpu_samples,
                "worker_hung_seconds": self.worker_hung_seconds,
            },
            "accounts": accounts,
            "media_roots": [{"path": str(p), "exists": p.is_dir()} for p in self.media_roots],
            "affected_jobs": [dict(r) for r in rows if r["account"] in unhealthy or r["status"] == "unknown_submission"],
        }

    def _catalog_path(self):
        return self.store.data_dir / "model-catalog.json"

    def _load_model_catalog(self):
        try:
            payload = json.loads(self._catalog_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        models = payload.get("models") if isinstance(payload, dict) else None
        if isinstance(models, dict) and models:
            self.model_catalog = models
            self.model_catalog_meta = {"fetched_at": payload.get("fetched_at"), "account": payload.get("account")}

    def active_model_catalog(self):
        """alias -> model spec. The catalog fetched from ModelScope's defaultTemplateV2 wins;
        the static bootstrap table is only used before the first fetch."""
        return self.model_catalog or bootstrap_model_catalog()

    def _learn_model_catalog(self, account, models):
        """Remember the video models the signed-in account's ModelScope template offers."""
        catalog = model_catalog_from_template(models)
        if not catalog or catalog == self.model_catalog:
            return
        self.model_catalog = catalog
        self.model_catalog_meta = {"fetched_at": time.time(), "account": account}
        try:
            self._catalog_path().write_text(json.dumps({
                "fetched_at": self.model_catalog_meta["fetched_at"], "account": account, "models": catalog,
            }, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass

    def _provider_model_id(self, model):
        """The sub_value ModelScope expects for a public model alias (or legacy alias/sub_value)."""
        return self.active_model_catalog()[self._normalize_model(model)]["sub_value"]

    def models(self):
        with self.store._connect() as db:
            rows = db.execute("SELECT model,MAX(completed_at) AS last_success FROM jobs WHERE status='completed' GROUP BY model").fetchall()
        successes = {r["model"]: r["last_success"] for r in rows}
        catalog = self.active_model_catalog()
        source = "modelscope_defaultTemplateV2" if self.model_catalog else "bootstrap"
        return {
            "object": "list",
            "data": [
                {
                    "id": alias, "object": "model", "created": 0, "owned_by": "modelscope", "kind": "video",
                    "name": spec.get("name") or alias, "sub_value": spec.get("sub_value"),
                    "version_id": spec.get("version_id"),
                    "modes": spec.get("modes") or [],
                    "first_frame_required": bool(spec.get("first_frame_required")),
                    "image_to_video_supported": bool(spec.get("image_to_video_supported")),
                    "text_to_video_supported": bool(spec.get("text_to_video_supported")),
                    "last_frame_supported": bool(spec.get("last_frame_supported")),
                    "acceleration_supported": bool(spec.get("acceleration_supported")),
                    "acceleration_default": bool(spec.get("acceleration_default")),
                    "acceleration_steps": spec.get("acceleration_steps"),
                    "generation_parameters": (["accelerate_lora"] if spec.get("acceleration_supported") else []) + [
                        "num_inference_steps", "guidance_scale", "loras",
                        "checkpoint_version_id", "vae_version_id", "add_watermark", "seed", "negative_prompt",
                    ],
                    "defaults": spec.get("defaults") or {},
                    "sizes": spec.get("sizes") or [],
                    "default_negative_prompt": spec.get("default_negative_prompt"),
                    "seconds": {"min": 1, "max": MAX_DURATION_SECONDS},
                    "dimensions": {"min": 256, "max": 1536, "multiple_of": 16, "preserve_aspect_ratio": True},
                    "catalog_source": source,
                    "catalog_fetched_at": (self.model_catalog_meta or {}).get("fetched_at") if self.model_catalog else None,
                    "limits_source": "modelscope_defaultTemplateV2" if self.model_catalog else "adapter_validation_not_live_provider_guarantee",
                    "provider_verified_at": None,
                    "last_local_download_success_at": successes.get(alias),
                    "quality_acceptance": "not_evaluated",
                }
                for alias, spec in catalog.items()
            ],
        }

    def provider_query(self, body, *, catalog=False):
        """Short read/quote operations, serialized with the original account worker."""
        account = body.get("account") or next(
            (
                a for a in self._schedulable_accounts()
                if self.account_snapshot(a)["status"] == "connected"
            ), None
        ) or next(iter(self._schedulable_accounts()), None)
        if account not in self.accounts or self.logins.is_active(account):
            raise ServiceError("No connected ModelScope account is available", 409)
        self._await_account_online(account)
        lock = self._account_operations[account]
        if not lock.acquire(timeout=1):
            raise ServiceError("Account is busy uploading/submitting; retry shortly", 409)
        try:
            with self._playwright_session(account) as playwright:
                ms = self._connect_account(playwright, account)
                self.store.verify_identity(account, ms.identity())
                if catalog:
                    model = self._normalize_model(body.get("model", "minimax-h3"))
                    kind = body.get("model_type", "LoRA")
                    query = body.get("query", "")
                    page, count = body.get("page", 1), body.get("page_size", 16)
                    if kind not in ("Checkpoint", "LoRA", "VAE") or not isinstance(query, str) or len(query) > 200:
                        raise ServiceError("Invalid model_type or query")
                    if any(isinstance(v, bool) or not isinstance(v, int) for v in (page, count)) or not 1 <= page <= 10000 or not 1 <= count <= 50:
                        raise ServiceError("page must be positive; page_size must be from 1 to 50")
                    return ms.catalog(self._provider_model_id(model), kind, query, page, count)
                spec = self._submit(body, quote_only=True)
                request = ms.request(
                    self._provider_model_id(spec["model"]), None, None, spec["prompt"], spec["seconds"],
                    width=spec["width"], height=spec["height"], style=spec["style"],
                    negative_prompt=spec["negative_prompt"], seed=spec["seed"], **spec["generation_params"],
                )
                return {
                    "estimate": ms.estimate(request),
                    "estimate_unit": "魔粒",
                    "account_id": account,
                    "model": spec["model"],
                    "generation_params": spec["generation_params"],
                    "estimate_kind": "estimated_cost_not_duration_or_final_charge",
                    "submitted": False,
                }
        finally:
            lock.release()

    def resolve_unknown_submission(self, job_id, body):
        job = self.store.get(job_id)
        if job is None:
            raise ServiceError("video job not found", 404, "not_found_error")
        if job["status"] != "unknown_submission":
            raise ServiceError("job is not waiting for submission reconciliation", 409, "invalid_job_state")
        provider_task_id = body.get("provider_task_id")
        if provider_task_id is not None and (
            not isinstance(provider_task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", provider_task_id)
        ):
            raise ServiceError("provider_task_id must contain only letters, numbers, underscores or hyphens")
        if bool(provider_task_id) == (body.get("confirm_no_task") is True):
            raise ServiceError("Choose exactly one: provider_task_id or confirm_no_task=true")
        if isinstance(provider_task_id, str) and provider_task_id.strip():
            self.store.update(
                job_id, status="in_progress", provider_task_id=provider_task_id.strip(),
                provider_status=None, provider_url=None, error=None, submitted_at=time.time(), failure_details=None,
            )
        elif body.get("confirm_no_task") is True:
            self.store.update(
                job_id, status="queued", provider_task_id=None, provider_status=None,
                provider_url=None, error=None, failure_details=None, submitted_at=None,
            )
        else:
            raise ServiceError("provide provider_task_id, or set confirm_no_task=true after checking ModelScope")
        self.store.record_event(job_id, "reconciled", resolution="linked_task" if provider_task_id else "confirmed_no_task")
        self._wake_account(self.store.get(job_id)["account"])
        return self.store.get(job_id)

    @staticmethod
    def _parse_browser_registry(payload):
        accounts = payload
        candidate = payload.get("accounts")
        if (
            isinstance(candidate, dict)
            and (
                "version" in payload
                or all(isinstance(value, dict) for value in candidate.values())
            )
        ):
            accounts = candidate
        if not isinstance(accounts, dict):
            raise ServiceError("Saved browser account registry is invalid")
        parsed = {}
        for account, value in accounts.items():
            if not isinstance(account, str):
                raise ServiceError("Saved browser account registry is invalid")
            if isinstance(value, str):
                # Historical flat registries carry no enablement decision. They
                # remain available for active-job recovery and login reuse, but
                # must never be launched just because a profile still exists.
                parsed[account] = {"url": value, "enabled": False, "explicit": False}
                continue
            if not isinstance(value, dict) or not isinstance(value.get("url"), str):
                raise ServiceError("Saved browser account registry is invalid")
            parsed[account] = {
                "url": value["url"],
                "enabled": value.get("enabled") is True,
                "explicit": "enabled" in value,
            }
        return parsed

    def _save_browser_accounts(self):
        registry_path = self.store.data_dir / "browser-accounts.json"
        saved = {
            account: {
                "url": url,
                "enabled": account in self._enabled_accounts,
            }
            for account, url in self.account_urls.items()
            if account not in self._startup_accounts and account not in self._pending_accounts
        }
        payload = {"version": REGISTRY_VERSION, "accounts": saved} if saved else {}
        temp = registry_path.with_suffix(".json.partial")
        temp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.chmod(temp, 0o600)
        temp.replace(registry_path)

    def _read_process_state(self):
        with self._process_state_lock:
            try:
                payload = json.loads(self._browser_state_path.read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError):
                payload = {}
        if not isinstance(payload, dict):
            payload = {}
        browsers = payload.get("browsers")
        drivers = payload.get("drivers")
        return {
            "browsers": browsers if isinstance(browsers, dict) else {},
            "drivers": drivers if isinstance(drivers, dict) else {},
        }

    def _write_process_state(self, state):
        with self._process_state_lock:
            temp = self._browser_state_path.with_suffix(".json.partial")
            temp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
            os.chmod(temp, 0o600)
            temp.replace(self._browser_state_path)

    @staticmethod
    def _real_pid(value):
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None

    def _record_browser_process(self, account, process, profile):
        pid = self._real_pid(getattr(process, "pid", None))
        if pid is None:
            return
        pgid = pid
        if os.name != "nt":
            try:
                pgid = os.getpgid(pid)
            except OSError:
                pass
        with self._process_state_lock:
            state = self._read_process_state()
            state["browsers"][account] = {
                "pid": pid, "pgid": pgid, "profile": str(profile),
                "started_at": time.time(),
            }
            self._write_process_state(state)

    def _clear_browser_process(self, account):
        with self._process_state_lock:
            state = self._read_process_state()
            if account in state["browsers"]:
                state["browsers"].pop(account, None)
                self._write_process_state(state)

    def _has_owned_browser(self, account):
        return (
            account in self._browser_processes
            or account in self._read_process_state()["browsers"]
        )

    def _track_driver_process(self, account, pid):
        pid = self._real_pid(pid)
        if pid is None:
            return
        with self._process_state_lock:
            state = self._read_process_state()
            pids = {
                value for value in state["drivers"].get(account, [])
                if self._real_pid(value)
            }
            pids.add(pid)
            state["drivers"][account] = sorted(pids)
            self._write_process_state(state)

    def _untrack_driver_process(self, account, pid):
        pid = self._real_pid(pid)
        if pid is None:
            return
        with self._process_state_lock:
            state = self._read_process_state()
            pids = {
                value for value in state["drivers"].get(account, [])
                if self._real_pid(value) and value != pid
            }
            if pids:
                state["drivers"][account] = sorted(pids)
            else:
                state["drivers"].pop(account, None)
            self._write_process_state(state)

    def _run_ps(self, arguments):
        process = None
        try:
            process = _PROCESS_SCAN_POPEN(
                arguments, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, text=True,
                env={**os.environ, "LC_ALL": "C"},
            )
            output, _ = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            if process is not None:
                try:
                    process.kill()
                except OSError:
                    pass
            return ""
        except Exception:
            return ""
        return output if process.returncode == 0 else ""

    def _process_command(self, pid):
        if os.name == "nt" or self._real_pid(pid) is None:
            return ""
        return self._run_ps(["ps", "-p", str(pid), "-o", "command="]).strip()

    @staticmethod
    def _group_alive(pgid):
        if os.name == "nt" or pgid is None or pgid == os.getpgrp():
            return False
        try:
            os.killpg(pgid, 0)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False

    def _terminate_process_group(self, pgid, *, grace=5):
        pgid = self._real_pid(pgid)
        if pgid is None or os.name == "nt" or pgid == os.getpgrp():
            return False
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            return False
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline and self._group_alive(pgid):
            time.sleep(0.05)
        if self._group_alive(pgid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and self._group_alive(pgid):
                time.sleep(0.05)
        return True

    @staticmethod
    def _terminate_windows_tree(pid, *, force=True):
        command = ["taskkill", "/PID", str(pid), "/T"]
        if force:
            command.append("/F")
        try:
            subprocess.run(
                command, capture_output=True, timeout=10,
                stdin=subprocess.DEVNULL, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    def _stop_browser(self, account):
        with self._browser_lock:
            process = self._browser_processes.pop(account, None)
            self._browser_modes.pop(account, None)
        self._browser_watchdog_state.pop(account, None)
        recorded = self._read_process_state()["browsers"].get(account) or {}
        pid = self._real_pid(getattr(process, "pid", None)) or self._real_pid(recorded.get("pid"))
        pgid = self._real_pid(recorded.get("pgid")) or pid
        if process is not None and process.poll() is None and pid is None:
            # Lightweight test doubles and wrappers without a real process ID.
            try:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass
        elif pid is not None:
            if os.name == "nt":
                self._terminate_windows_tree(pid)
            else:
                terminated = self._terminate_process_group(pgid)
                if (
                    not terminated
                    and process is not None
                    and process.poll() is None
                ):
                    try:
                        process.terminate()
                    except OSError:
                        pass
            if process is not None:
                try:
                    process.wait(timeout=2)
                except (subprocess.TimeoutExpired, OSError):
                    try:
                        process.kill()
                    except OSError:
                        pass
        self._clear_browser_process(account)

    def _profile_process_groups(self):
        if os.name == "nt":
            return set()
        groups = set()
        marker = f"--user-data-dir={self._profiles_dir}"
        for line in self._run_ps(["ps", "-axo", "pid=,pgid=,command="]).splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) != 3:
                continue
            pgid, command = self._real_pid(int(parts[1]) if parts[1].isdigit() else None), parts[2]
            if pgid is not None and marker in command:
                groups.add(pgid)
        return groups

    def _group_looks_like_plugin_browser(self, pgid, profile=None):
        if os.name == "nt":
            return False
        profile = str(profile or "")
        for line in self._run_ps(["ps", "-axo", "pgid=,command="]).splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or not parts[0].isdigit() or int(parts[0]) != pgid:
                continue
            command = parts[1]
            if (profile and profile in command) or (
                "--user-data-dir=" in command
                and ("chrome" in command.lower() or "chromium" in command.lower())
            ):
                return True
        return False

    def _root_process(self, pid):
        pid = self._real_pid(pid)
        pgid = pid
        if os.name != "nt" and pid is not None:
            try:
                pgid = os.getpgid(pid)
            except OSError:
                pass
        self._terminate_process_group(pgid)
        if pid is not None and os.name != "nt":
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                pass
        elif pid is not None:
            self._terminate_windows_tree(pid)

    def _kill_tracked_drivers(self, account):
        with self._process_state_lock:
            state = self._read_process_state()
            remaining = []
            for pid in state["drivers"].get(account, []):
                pid = self._real_pid(pid)
                if pid is None:
                    continue
                command = self._process_command(pid).lower()
                if os.name == "nt" or (
                    "playwright" in command and ("run-driver" in command or "cli.js" in command)
                ):
                    self._root_process(pid)
                else:
                    remaining.append(pid)
            if remaining:
                state["drivers"][account] = remaining
            else:
                state["drivers"].pop(account, None)
            self._write_process_state(state)

    def _reap_orphan_processes(self):
        """Kill browsers/drivers left behind by a previous crash before launch."""
        state = self._read_process_state()
        groups = set()
        for account, record in list(state["browsers"].items()):
            if not isinstance(record, dict):
                continue
            profile = str(record.get("profile") or "")
            try:
                owned = Path(profile).resolve().parent == self._profiles_dir
            except (OSError, ValueError):
                owned = False
            if not owned:
                continue
            pid = self._real_pid(record.get("pid"))
            pgid = self._real_pid(record.get("pgid")) or pid
            command = self._process_command(pid) if pid else ""
            if os.name == "nt" and pid:
                self._terminate_windows_tree(pid)
            elif command and (profile in command or "--user-data-dir=" in command):
                groups.add(pgid)
            elif pgid and self._group_looks_like_plugin_browser(pgid, profile):
                groups.add(pgid)
        groups.update(self._profile_process_groups())
        for pgid in sorted(group for group in groups if group):
            self._terminate_process_group(pgid)
        for account in list(state["drivers"]):
            self._kill_tracked_drivers(account)
        self._write_process_state({"browsers": {}, "drivers": {}})

    def _start_supervisor(self):
        supervisor = threading.Thread(
            target=self._supervisor_loop, daemon=True, name="videogen-browser-supervisor",
        )
        supervisor.start()
        self._supervisor_thread = supervisor

    def _supervisor_loop(self):
        while not self.stop_event.is_set():
            if self.stop_event.wait(2):
                break
            try:
                self._supervise_accounts()
            except Exception:
                print("VideoGen browser supervisor: transient scheduling failure", flush=True)

    def _supervise_accounts(self):
        if not self._running:
            return
        accounts = self.store.browser_accounts() & set(self.accounts)
        for account in sorted(accounts):
            self._start_account_worker(account)

    def _start_watchdog(self):
        watchdog = threading.Thread(
            target=self._watchdog_loop, daemon=True, name="videogen-browser-watchdog",
        )
        watchdog.start()
        self._watchdog_thread = watchdog

    def _watchdog_loop(self):
        while not self.stop_event.is_set():
            if self.stop_event.wait(self.watchdog_seconds):
                break
            try:
                self._watchdog_once()
            except Exception:
                print("VideoGen browser watchdog: transient check failure", flush=True)

    def _watchdog_once(self):
        now = time.monotonic()
        browser_accounts = list(self._browser_processes)
        watched_accounts = set(browser_accounts) | set(self._worker_threads)
        counts = self.store.browser_counts(list(watched_accounts)) if watched_accounts else {}
        recycle = set()
        for account in browser_accounts:
            process = self._browser_processes.get(account)
            if process is None:
                recycle.add(account)
                continue
            if process.poll() is not None:
                recycle.add(account)
                continue
            pid = self._real_pid(getattr(process, "pid", None))
            cpu = self._process_group_cpu(pid) if pid else None
            sample = self._browser_watchdog_state.setdefault(
                account, {"high_cpu_samples": 0, "last_cpu": None},
            )
            sample["last_cpu"] = cpu
            if cpu is not None and cpu >= self.browser_cpu_percent:
                sample["high_cpu_samples"] += 1
            else:
                sample["high_cpu_samples"] = 0
            if (
                sample["high_cpu_samples"] >= self.browser_cpu_samples
                and not self._has_critical_job(account)
                and not self.logins.is_active(account)
            ):
                print(
                    f"VideoGen browser watchdog: recycling {account} at {cpu:.1f}% CPU",
                    flush=True,
                )
                recycle.add(account)
        workers = dict(self._worker_threads)
        for account, worker in workers.items():
            if not worker.is_alive():
                continue
            if self.logins.is_active(account):
                continue
            heartbeat = self._worker_heartbeats.get(account, now)
            if now - heartbeat > self.worker_hung_seconds:
                print(f"VideoGen browser watchdog: worker {account} is unresponsive", flush=True)
                recycle.add(account)
        for account in recycle:
            self._browser_watchdog_state.pop(account, None)
            self._account_stop_events.get(account, threading.Event()).set()
            self._stop_browser(account)
            self._kill_tracked_drivers(account)
        for account in list(self._browser_processes):
            if account in recycle:
                continue
            worker = self._worker_threads.get(account)
            if (
                not counts.get(account, 0)
                and not self.logins.is_active(account)
                and (worker is None or not worker.is_alive())
            ):
                self._stop_browser(account)

    def _process_group_cpu(self, pgid):
        if os.name == "nt" or self._real_pid(pgid) is None:
            return None
        total = 0.0
        found = False
        for line in self._run_ps(["ps", "-axo", "pgid=,pcpu="]).splitlines():
            parts = line.strip().split()
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            if int(parts[0]) != pgid:
                continue
            try:
                total += float(parts[1])
                found = True
            except ValueError:
                continue
        return total if found else None

    def _has_critical_job(self, account):
        return any(
            job.get("status") in ("uploading", "submitting")
            for job in self.store.account_jobs(account)
        )

    @contextmanager
    def _playwright_session(self, account):
        from playwright.sync_api import sync_playwright

        manager = sync_playwright()
        playwright = manager.start()
        driver_pid = None
        try:
            client = getattr(manager, "_client", None)
            transport = getattr(client, "_transport", None)
            driver_pid = self._real_pid(getattr(getattr(transport, "_proc", None), "pid", None))
            if driver_pid:
                self._track_driver_process(account, driver_pid)
            yield playwright
        finally:
            exited = False
            try:
                manager.__exit__(None, None, None)
                exited = True
            except Exception:
                pass
            if driver_pid and exited:
                self._untrack_driver_process(account, driver_pid)

    def start(self):
        with self._accounts_lock:
            if self._running:
                return
            self.stop_event.clear()
            self._running = True
        self._reap_orphan_processes()
        self._start_supervisor()
        self._start_watchdog()
        self._supervise_accounts()

    def _wake_account(self, account):
        if account not in self.account_urls:
            return
        with self._accounts_lock:
            self._account_wakeups.setdefault(account, threading.Event()).set()
            if not self._running or self.stop_event.is_set():
                return
        self._start_account_worker(account)

    def _start_account_worker(self, account):
        with self._accounts_lock:
            if account not in self.account_urls or self.stop_event.is_set():
                return
            existing = self._worker_threads.get(account)
            if existing is not None and existing.is_alive():
                return
            wakeup = self._account_wakeups.setdefault(account, threading.Event())
            wakeup.set()
            stop_signal = threading.Event()
            self._account_stop_events[account] = stop_signal
            profile = self.account_profiles.get(account)
            if profile is not None and profile.get("status") == "disabled":
                profile["status"] = "connecting"
            worker = threading.Thread(
                target=self._worker, args=(account, stop_signal), daemon=True,
                name=f"videogen-worker-{self.account_labels.get(account, account)}",
            )
            self._worker_threads[account] = worker
            self._worker_heartbeats[account] = time.monotonic()
            self._last_busy_at[account] = time.monotonic()
            self.workers = [item for item in self.workers if item.is_alive()]
            self.workers.append(worker)
            worker.start()

    def _browser_work_count(self, account):
        return self.store.browser_counts([account]).get(account, 0)

    def _should_retire_worker(self, account, last_busy):
        if self.logins.is_active(account) or self._browser_work_count(account):
            return False
        return (
            account not in self._enabled_accounts
            or time.monotonic() - last_busy >= self.idle_seconds
        )

    def _reclaimable_holders(self, holders, counts):
        """Slot holders whose browser may be reclaimed: no active job, not logging in, and not
        healthy. A healthy account's headless browser holds the only copy of the session cookie
        from its login handoff (login.py add_cookies), so it must never be evicted just to give
        its slot to another account — only expired / error / blocked / unverified ones may be."""
        return {
            holder for holder in holders
            if not counts.get(holder, 0) and not self.logins.is_active(holder)
            and self.account_snapshot(holder).get("health") not in ("ok", "refreshing")
        }

    def _acquire_account_slot(self, account, stop_signal):
        while not self.stop_event.is_set() and not stop_signal.is_set():
            self._worker_heartbeats[account] = time.monotonic()
            if self.logins.is_active(account) or self._should_retire_worker(
                account, self._last_busy_at.get(account, time.monotonic()),
            ):
                return False
            with self._slot_condition:
                if account in self._account_slots:
                    return True
                if len(self._account_slots) < self.max_browsers:
                    self._account_slots.add(account)
                    return True
                holders = [name for name in self._account_slots if name != account]
            counts = self.store.browser_counts(holders) if holders else {}
            reclaimable = self._reclaimable_holders(holders, counts)
            idle = next((
                holder for holder in sorted(holders, key=lambda name: self._last_busy_at.get(name, 0))
                if holder in reclaimable
            ), None)
            if idle:
                self._account_stop_events.get(idle, threading.Event()).set()
                self._stop_browser(idle)
                with self._slot_condition:
                    self._slot_condition.notify_all()
                stop_signal.wait(0.1)
                continue
            with self._slot_condition:
                self._slot_condition.wait(0.5)
        return False

    def _release_account_slot(self, account):
        with self._slot_condition:
            self._account_slots.discard(account)
            self._slot_condition.notify_all()

    @staticmethod
    def _clear_stale_chrome_singletons(profile):
        """Chrome leaves SingletonLock/Cookie/Socket behind when it is killed (a crash, a
        recycled browser, a crashed profile). A lock that still names a dead pid makes the
        next launch print "profile is already in use" and exit at once, which surfaces as
        「浏览器启动失败」. Remove those files only when the pid they name is really gone."""
        lock = profile / "SingletonLock"
        try:
            target = os.readlink(lock)
        except OSError:
            return
        pid = None
        head, _, tail = str(target).rpartition("-")
        if head and tail.isdigit():
            pid = int(tail)
        if pid is not None and pid > 1:
            try:
                os.kill(pid, 0)
                return  # the owner is still alive: leave its lock alone
            except ProcessLookupError:
                pass
            except (PermissionError, OSError):
                return
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            try:
                (profile / name).unlink()
            except OSError:
                pass

    def _ensure_managed_browser(self, account, *, headless=True):
        with self._accounts_lock:
            if self.stop_event.is_set():
                raise ServiceError("VideoGen 服务正在停止。", 503)
            process = self._browser_processes.get(account)
            if process is not None and process.poll() is None:
                if self._browser_modes.get(account) == headless:
                    return
                self._stop_browser(account)
            elif process is not None:
                self._stop_browser(account)
            executable = _browser_executable()
            if executable is None:
                raise ServiceError("未找到 Chrome 或 Chromium。请先安装浏览器后重试。", 503, "browser_not_found")
            profile = self._profiles_dir / account
            if not profile.is_dir():
                raise ServiceError("账号的浏览器目录不存在，请恢复原目录。", 409)
            self._clear_stale_chrome_singletons(profile)
            self._ensure_browser_capacity(account)
            # A managed endpoint is local and gets a new free port on each restart.
            excluded_ports = {
                urlsplit(url).port for name, url in self.account_urls.items()
                if name != account and urlsplit(url).port is not None
            }
            port = _free_cdp_port(excluded=excluded_ports)
            command = [
                str(executable),
                *(["--headless=new"] if headless else []),
                "--remote-debugging-address=127.0.0.1",
                f"--remote-debugging-port={port}",
                f"--user-data-dir={profile}",
                "--no-first-run", "--no-default-browser-check", "--window-size=1100,760",
                "https://modelscope.cn",
            ]
            try:
                process = subprocess.Popen(
                    command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=(os.name != "nt"),
                )
                self._browser_processes[account] = process
                self._browser_modes[account] = headless
                self._record_browser_process(account, process, profile)
            except OSError as exc:
                raise ServiceError("无法启动登录浏览器，请重试。", 503, "browser_launch_failed") from exc
            self.account_urls[account] = f"http://127.0.0.1:{port}"
            self._save_browser_accounts()

    def _ensure_browser_capacity(self, account):
        alive = [
            name for name, process in self._browser_processes.items()
            if name != account and process is not None and process.poll() is None
        ]
        if len(alive) < self.max_browsers:
            return
        counts = self.store.browser_counts(alive)
        idle = next((
            name for name in sorted(alive, key=lambda item: self._last_busy_at.get(item, 0))
            if not counts.get(name, 0) and not self.logins.is_active(name)
        ), None)
        if idle is not None:
            self._stop_browser(idle)
            return
        raise ServiceError(
            "并发浏览器数量已达上限，请等待现有视频任务完成。",
            503, "browser_limit_reached",
        )

    def launch_browser_account(self, *, pending=False, headless=True):
        executable = _browser_executable()
        if executable is None:
            raise ServiceError("未找到 Chrome 或 Chromium。请先安装浏览器后重试。", 503, "browser_not_found")
        with self._accounts_lock:
            index = 1
            while (
                f"account-{index}" in self.account_urls
                or (self.store.data_dir / "browser-profiles" / f"account-{index}").exists()
                or self.store.account_known(f"account-{index}")
            ):
                index += 1
            account = f"account-{index}"
            profile_dir = self._profiles_dir / account
            profile_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
            profile_dir.chmod(0o700)
            self._pending_accounts.add(account)
            self.account_urls[account] = "http://127.0.0.1:0"
            self.accounts.append(account)
            self.account_labels[account] = account
            self._account_operations[account] = threading.Lock()
            self._account_stop_events[account] = threading.Event()
            self._account_wakeups[account] = threading.Event()
            self._last_busy_at[account] = time.monotonic()
            self.store.configure_accounts([account])
            with self._profile_lock:
                self.account_profiles[account] = {
                    "id": account, "label": account, "balance": None, "unit": "魔粒",
                    "status": "connecting", "checked_at": None, "balance_error": None,
                    "enabled": False,
                    "session_error": "请在登录页面中完成 ModelScope 登录。",
                    "last_ok_at": None, "error_code": None, "session_expires_at": None,
                }
            try:
                self._ensure_managed_browser(account, headless=headless)
                if not pending:
                    self.activate_browser_account(account)
            except Exception:
                self.discard_pending_account(account)
                raise
        return self.account_snapshot(account)

    def activate_browser_account(self, account):
        with self._accounts_lock:
            self._pending_accounts.discard(account)
            self._enabled_accounts.add(account)
            with self._profile_lock:
                profile = self.account_profiles.get(account)
                if profile is not None:
                    profile["enabled"] = True
                    profile["session_error"] = None
                    profile["error_code"] = None
                self._account_unavailable_since.pop(account, None)
            self._save_browser_accounts()
        self._start_account_worker(account)

    def discard_pending_account(self, account):
        with self._accounts_lock:
            if account not in self._pending_accounts:
                return
            self._stop_browser(account)
            self._pending_accounts.remove(account)
            self._enabled_accounts.discard(account)
            self.accounts.remove(account)
            self.account_urls.pop(account, None)
            self.account_labels.pop(account, None)
            self._account_operations.pop(account, None)
            self._account_stop_events.pop(account, None)
            self._account_wakeups.pop(account, None)
            self._account_refresh_requests.discard(account)
            self._account_refreshing.discard(account)
            self._last_busy_at.pop(account, None)
            with self._profile_lock:
                self.account_profiles.pop(account, None)
            with self.store._connect() as db:
                db.execute("DELETE FROM accounts WHERE id=?", (account,))
            shutil.rmtree(self._profiles_dir / account, ignore_errors=True)
            self._save_browser_accounts()

    def set_account_enabled(self, account, enabled):
        if not isinstance(enabled, bool):
            raise ServiceError("enabled must be a boolean")
        with self._accounts_lock:
            if account not in self.account_urls:
                raise ServiceError("Account not found.", 404, "not_found_error")
            if enabled:
                self._enabled_accounts.add(account)
            else:
                self._enabled_accounts.discard(account)
            with self._profile_lock:
                profile = self.account_profiles.get(account)
                if profile is not None:
                    profile["enabled"] = enabled
                    if enabled and profile.get("status") == "disabled":
                        profile["status"] = "connecting"
                        profile["session_error"] = None
                        profile["error_code"] = None
                    elif not enabled and not self._browser_work_count(account):
                        profile["status"] = "disabled"
                        profile["session_error"] = "此账号已停用，不会因历史 Profile 自动启动。"
            if enabled:
                self._account_unavailable_since.pop(account, None)
            self._save_browser_accounts()
            if not enabled and not self._browser_work_count(account) and not self.logins.is_active(account):
                self._account_stop_events.get(account, threading.Event()).set()
        if not enabled and not self._browser_work_count(account) and not self.logins.is_active(account):
            self._stop_browser(account)
        elif self._running and self._browser_work_count(account):
            self._wake_account(account)
        return self.account_snapshot(account)

    def forget_browser_account(self, account, *, delete_profile=False):
        with self._accounts_lock:
            if account not in self.account_urls:
                raise ServiceError("Account not found.", 404, "not_found_error")
            if account in self._configured_accounts:
                raise ServiceError(
                    "此账号由启动配置提供，请从配置中移除后再淘汰。",
                    409, "configured_account",
                )
            if self.logins.is_active(account):
                raise ServiceError("账号正在登录，暂不能淘汰。", 409, "account_busy")
            if self.store.active_counts([account]).get(account, 0):
                raise ServiceError("账号仍有未完成任务，暂不能淘汰。", 409, "account_busy")
            self._account_stop_events.get(account, threading.Event()).set()
            worker = self._worker_threads.pop(account, None)
            self._stop_browser(account)
            self._release_account_slot(account)
            self._enabled_accounts.discard(account)
            self.accounts = [item for item in self.accounts if item != account]
            self.account_urls.pop(account, None)
            self.account_labels.pop(account, None)
            self._account_operations.pop(account, None)
            self._account_stop_events.pop(account, None)
            self._account_wakeups.pop(account, None)
            self._account_refresh_requests.discard(account)
            self._account_refreshing.discard(account)
            self._last_busy_at.pop(account, None)
            self._worker_heartbeats.pop(account, None)
            with self._profile_lock:
                self.account_profiles.pop(account, None)
            self._save_browser_accounts()
        if worker is not None and worker.is_alive():
            worker.join(timeout=3)
        if delete_profile:
            shutil.rmtree(self._profiles_dir / account, ignore_errors=True)
        return {
            "id": account,
            "removed": True,
            "profile_retained": not delete_profile and (self._profiles_dir / account).is_dir(),
        }

    remove_browser_account = forget_browser_account

    def stop(self):
        with self._accounts_lock:
            self._running = False
        self.stop_event.set()
        with self._accounts_lock:
            for stop_signal in self._account_stop_events.values():
                stop_signal.set()
            self._slot_condition.notify_all()
        self.logins.close()
        for account in list(self._browser_processes):
            self._stop_browser(account)
        deadline = time.monotonic() + 8
        for worker in list(self.workers):
            worker.join(timeout=max(0, deadline - time.monotonic()))
        for thread in (self._supervisor_thread, self._watchdog_thread):
            if thread is not None:
                thread.join(timeout=max(0, deadline - time.monotonic()))
        self._reap_orphan_processes()
        if not self._service_lock.closed:
            self._service_lock.close()

    def _worker(self, account, stop_signal):
        current = threading.current_thread()
        last_busy = time.monotonic()
        self._last_busy_at[account] = last_busy
        try:
            while not self.stop_event.is_set() and not stop_signal.is_set():
                if self.logins.is_active(account):
                    self._worker_heartbeats[account] = time.monotonic()
                    stop_signal.wait(0.5)
                    continue
                if self._should_retire_worker(account, last_busy):
                    break
                if not self._acquire_account_slot(account, stop_signal):
                    break
                try:
                    with self._playwright_session(account) as playwright:
                        if self.stop_event.is_set() or stop_signal.is_set():
                            break
                        if self.logins.is_active(account):
                            stop_signal.wait(0.5)
                            continue
                        if account not in self._startup_accounts:
                            self._ensure_managed_browser(account)
                        with self._account_operations[account]:
                            if self.logins.is_active(account):
                                continue
                            ms = self._connect_account(playwright, account)
                        refreshed_at = 0.0
                        while not self.stop_event.is_set() and not stop_signal.is_set():
                            now = time.monotonic()
                            self._worker_heartbeats[account] = now
                            if self.logins.is_active(account):
                                break
                            job = None
                            with self._account_operations[account]:
                                if self.logins.is_active(account):
                                    break
                                job = self.store.next_for_account(account)
                                with self._accounts_lock:
                                    force_refresh = account in self._account_refresh_requests
                                    if force_refresh:
                                        self._account_refresh_requests.discard(account)
                                if job is not None:
                                    self.store.verify_identity(account, ms.identity())
                                    if force_refresh or now - refreshed_at >= 60:
                                        self._refresh_account(ms, account)
                                        refreshed_at = now
                                    if job["status"] == "queued":
                                        self._submit_job(ms, job)
                                    elif job["status"] == "download_pending" and job.get("provider_url"):
                                        self._download_job(job)
                                    else:
                                        self._poll_job(ms, job)
                                    current_job = self.store.get(job["id"])
                                    if job["status"] == "queued" or current_job["status"] in ("completed", "failed"):
                                        refreshed_at = 0.0
                                    last_busy = time.monotonic()
                                    self._last_busy_at[account] = last_busy
                                elif refreshed_at == 0.0 or force_refresh:
                                    # Refresh once after login/wakeup or on demand,
                                    # then let an idle browser avoid periodic traffic.
                                    self.store.verify_identity(account, ms.identity())
                                    self._refresh_account(ms, account)
                                    refreshed_at = now
                            if job is None:
                                if self._should_retire_worker(account, last_busy):
                                    break
                                wait_for = max(0.1, min(1.0, self.idle_seconds or 0.1))
                            else:
                                wait_for = self.poll_seconds
                            wakeup = self._account_wakeups.setdefault(account, threading.Event())
                            wakeup.wait(wait_for)
                            wakeup.clear()
                finally:
                    if (
                        account not in self._startup_accounts
                        and not self.logins.is_active(account)
                        and self._has_owned_browser(account)
                    ):
                        self._stop_browser(account)
                    self._release_account_slot(account)
                if self._should_retire_worker(account, last_busy):
                    break
        except (Exception, SystemExit) as exc:
            self._record_account_failure(account, exc)
            if isinstance(exc, ServiceError) and exc.code in (
                "account_identity_mismatch", "account_binding_required", "duplicate_account_identity",
            ):
                job = self.store.next_for_account(account)
                if job:
                    self.store.update(job["id"], error=str(exc))
            print(f"VideoGen worker {self.account_labels.get(account, account)}: {type(exc).__name__}", flush=True)
            self.stop_event.wait(min(self.poll_seconds, 15))
        finally:
            if (
                account not in self._startup_accounts
                and not self.logins.is_active(account)
                and self._has_owned_browser(account)
            ):
                self._stop_browser(account)
            self._release_account_slot(account)
            self._worker_heartbeats.pop(account, None)
            with self._accounts_lock:
                if self._worker_threads.get(account) is current:
                    self._worker_threads.pop(account, None)
                self.workers = [worker for worker in self.workers if worker is not current]
            if (
                not self.stop_event.is_set()
                and account in self.account_urls
                and self._browser_work_count(account)
            ):
                self._wake_account(account)

    def bind_accounts(self):
        """Explicit one-time association of pre-fingerprint queues with their logins."""
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            for account in self.accounts:
                ms = ms_provider.connect(playwright, self.account_urls[account])
                self.store.verify_identity(account, ms.identity(), bind_legacy=True)

    def _submit_job(self, ms, job):
        self.store.update(job["id"], status="uploading", started_at=time.time(), error=None)
        stage = "upload"
        try:
            start_frame = self.store.resolve_data_path(job["first_frame"]) if job["first_frame"] else None
            end_frame = self.store.resolve_data_path(job["last_frame"]) if job["last_frame"] else None
            start_url = ms.upload(start_frame, job["width"], job["height"]) if start_frame else None
            end_url = ms.upload(end_frame, job["width"], job["height"]) if end_frame else None
            stage = "request"
            request = ms.request(
                self._provider_model_id(job["model"]), start_url, end_url, job["prompt"], job["seconds"],
                width=job["width"], height=job["height"], style=job["style"],
                negative_prompt=job["negative_prompt"], seed=job["seed"],
                **json.loads(job.get("generation_params") or "{}"),
            )
            stage = "estimate"
            self.store.record_event(job["id"], "estimating")
            estimate = ms.estimate(request)
            self.store.update(job["id"], estimate=json.dumps(estimate, ensure_ascii=False))
        except Exception as exc:
            self.store.update(
                job["id"], status="failed", completed_at=time.time(),
                failure_details=json.dumps(safe_provider_failure(stage, exc)),
                error=f"ModelScope {stage} failed; no generation task was submitted.",
            )
            return

        self.store.update(job["id"], status="submitting", error=None)
        try:
            task_id = ms.submit(request)
        except ms_provider.SubmissionRejected as exc:
            self.store.update(
                job["id"], status="failed", completed_at=time.time(),
                failure_details=json.dumps(safe_provider_failure("submit", exc)),
                error="ModelScope rejected the submission.",
            )
            return
        except Exception as exc:
            self.store.update(
                job["id"], status="unknown_submission",
                failure_details=json.dumps(safe_provider_failure("submit", exc)),
                error="Submission may have reached ModelScope; inspect that account before retrying.",
            )
            return
        self.store.update(
            job["id"], status="in_progress", provider_task_id=str(task_id),
            submitted_at=time.time(), error=None, failure_details=None,
        )

    def _poll_job(self, ms, job):
        try:
            provider_result = ms.status(job["provider_task_id"])
        except Exception as exc:
            failure = safe_provider_failure("poll", exc)
            if not job.get("failure_details"):
                self.store.record_event(job["id"], "poll_failed", stage="poll")
            self.store.update(job["id"], error="Status check failed; will retry.", failure_details=json.dumps(failure))
            raise RuntimeError("status check failed") from exc
        status = str(provider_result.get("status") or "").upper()
        self.store.update(job["id"], last_polled_at=time.time(), failure_details=None)
        if status != job.get("provider_status") or job.get("failure_details"):
            self.store.record_event(job["id"], "provider_status", provider_status=status[:60])
        if status not in TERMINAL_PROVIDER_STATES:
            self.store.update(job["id"], status="in_progress", provider_status=status or None, error=None)
            return
        if status != "SUCCEED":
            self.store.update(
                job["id"], status="failed", provider_status=status,
                completed_at=time.time(),
                failure_details=json.dumps(safe_provider_failure("generation", payload=provider_result)),
                error=f"ModelScope task ended with {status}. " + safe_provider_failure("generation", payload=provider_result)["message"],
            )
            return
        video_url = provider_result.get("url") or ms_provider.find_url(provider_result)
        self.store.update(
            job["id"], status="download_pending", provider_status=status, provider_url=video_url,
            error=None if video_url else "ModelScope succeeded but returned no video URL; status will be checked again.",
        )
        if video_url:
            self._download_job(self.store.get(job["id"]))

    def _download_job(self, job):
        from .media import save_video_bytes

        output = self.store.jobs_dir / job["id"] / "video.mp4"
        try:
            import requests

            response = requests.get(job["provider_url"], timeout=300)
            response.raise_for_status()
            actual = {}
            save_video_bytes(response.content, output, metadata=actual)
        except Exception as exc:
            attempts = job.get("download_attempts", 0) + 1
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            refresh = status_code in (401, 403) or attempts >= 3
            self.store.update(
                job["id"], status="download_pending",
                failure_details=json.dumps(safe_provider_failure("download", exc)),
                provider_url=None if refresh else job["provider_url"],
                download_attempts=0 if refresh else attempts,
                error=(
                    "Video download failed; will refresh the original task URL." if refresh
                    else "Video download or validation failed; will retry without generating again."
                ),
            )
            return
        self.store.update(
            job["id"], status="completed", result_path=self.store.relative_data_path(output),
            actual_metadata=json.dumps(actual, ensure_ascii=False),
            completed_at=time.time(), provider_url=None, download_attempts=0, error=None, failure_details=None,
        )


# Deprecated compatibility alias; use VideoGenService for new code.
WanService = VideoGenService


if __name__ == "__main__":
    main()
