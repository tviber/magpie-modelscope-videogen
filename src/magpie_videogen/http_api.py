"""本地回环 HTTP API 路由层。

只处理鉴权、请求体大小/格式校验与响应序列化，所有业务状态流转委托给 VideoGenService。
"""

from __future__ import annotations

import hmac
import io
import json
import re
import shutil
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, unquote, urlsplit

from PIL import Image

from . import __version__
from .validation import MAX_BODY_BYTES, PROTOCOL_VERSION, ServiceError


def _error_payload(message, code="invalid_request_error", param=None):
    error = {"message": str(message), "type": code, "param": param, "code": code}
    if getattr(message, "details", None):
        error.update(message.details)
    return {"error": error}


def make_handler(service, token=None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "magpie-videogen/1.0"

        def log_message(self, fmt, *args):
            # Keep request logs free of headers, query strings and request bodies.
            print(f"VideoGen HTTP {self.address_string()} {self.command}", flush=True)

        def _authorized(self):
            if token is None:
                return True
            provided = self.headers.get("Authorization", "")
            expected = f"Bearer {token}"
            return hmac.compare_digest(provided, expected)

        def _json(self, status, body):
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(encoded)

        def _check_auth(self):
            if not self._authorized():
                self._json(401, _error_payload("A valid Bearer token is required.", "authentication_error"))
                return False
            return True

        def do_GET(self):
            try:
                self._get()
            except ServiceError as exc:
                self._json(exc.status, _error_payload(exc, exc.code))

        def _get(self):
            path = urlsplit(self.path).path
            if path == "/health":
                return self._json(200, {
                    "status": "ok",
                    "workers": sum(1 for worker in service.workers if worker.is_alive()),
                    "service_version": __version__,
                    "protocol_version": PROTOCOL_VERSION,
                })
            if not self._check_auth():
                return
            if path.startswith("/v1/logins/"):
                return self._json(200, service.logins.get(path.rsplit("/", 1)[-1]).snapshot())
            if path == "/v1/models":
                return self._json(200, service.models())
            if path == "/v1/diagnostics":
                return self._json(200, service.diagnostics())
            if path == "/v1/media/roots":
                return self._json(200, {"roots": [str(root) for root in service.media_roots]})
            if path == "/v1/accounts":
                return self._json(200, service.account_overview())
            parts = [unquote(part) for part in path.strip("/").split("/")]
            if len(parts) == 3 and parts[:2] == ["v1", "accounts"]:
                return self._json(200, service.account_snapshot(parts[2]))
            if parts == ["v1", "videos"]:
                query = parse_qs(urlsplit(self.path).query)
                project = (query.get("project") or [None])[0]
                try:
                    limit = max(1, min(200, int((query.get("limit") or [100])[0])))
                    offset = max(0, int((query.get("offset") or [0])[0]))
                except ValueError:
                    raise ServiceError("limit and offset must be whole numbers")
                jobs = service.store.list_jobs(project=project, limit=limit + 1, offset=offset)
                return self._json(200, {
                    "object": "list",
                    "data": [service.public_job(job) for job in jobs[:limit]],
                    "next_offset": offset + limit if len(jobs) > limit else None,
                })
            if len(parts) == 5 and parts[:2] == ["v1", "videos"] and parts[3] == "frames":
                job = service.store.get(parts[2])
                role = parts[4]
                if not job or role not in ("first_frame", "last_frame") or not job.get(role):
                    raise ServiceError("Input frame not found.", 404, "not_found_error")
                frame = service.store.resolve_data_path(job[role])
                if not frame.is_file():
                    raise ServiceError("Input frame is unavailable.", 404, "not_found_error")
                # Re-encode as PNG: never serve source SVG/HTML or embedded active content.
                with Image.open(frame) as image:
                    buffer = io.BytesIO()
                    image.convert("RGB").save(buffer, format="PNG")
                content = buffer.getvalue()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)
                return
            if len(parts) == 3 and parts[:2] == ["v1", "videos"]:
                job = service.store.get(parts[2])
                if job is None:
                    return self._json(404, _error_payload("Video job not found.", "not_found_error"))
                return self._json(200, service.job_details(job))
            if len(parts) == 4 and parts[:2] == ["v1", "videos"] and parts[3] == "content":
                job = service.store.get(parts[2])
                if job is None:
                    return self._json(404, _error_payload("Video job not found.", "not_found_error"))
                if job["status"] != "completed" or not job.get("result_path"):
                    return self._json(409, _error_payload("Video is not ready yet.", "video_not_ready"))
                result_path = service.store.resolve_data_path(job["result_path"])
                if service.store.jobs_dir not in result_path.parents or not result_path.is_file():
                    return self._json(404, _error_payload("Video content is unavailable.", "not_found_error"))
                size = result_path.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition", f'inline; filename="{parts[2]}.mp4"')
                self.end_headers()
                with result_path.open("rb") as video:
                    shutil.copyfileobj(video, self.wfile)
                return
            self._json(404, _error_payload("Route not found.", "not_found_error"))

        @staticmethod
        def _account_path(path):
            parts = [unquote(part) for part in path.strip("/").split("/")]
            if len(parts) == 3 and parts[:2] == ["v1", "accounts"]:
                return parts[2]
            return None

        def do_PATCH(self):
            path = urlsplit(self.path).path
            account = self._account_path(path)
            if account is None:
                return self._json(404, _error_payload("Route not found.", "not_found_error"))
            if not self._check_auth():
                return
            if self.headers.get("Origin"):
                return self._json(403, _error_payload("Use the Magpie account action."))
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096:
                    raise ValueError("Invalid account request")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict) or set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
                    raise ValueError("Invalid account request")
                return self._json(200, service.set_account_enabled(account, body["enabled"]))
            except ServiceError as exc:
                return self._json(exc.status, _error_payload(exc, exc.code))
            except (ValueError, json.JSONDecodeError):
                return self._json(400, _error_payload("Invalid account request"))
            except Exception:
                return self._json(500, _error_payload("Could not update account policy.", "server_error"))

        def do_DELETE(self):
            path = urlsplit(self.path).path
            account = self._account_path(path)
            if account is None:
                return self._json(404, _error_payload("Route not found.", "not_found_error"))
            if not self._check_auth():
                return
            if self.headers.get("Origin"):
                return self._json(403, _error_payload("Use the Magpie account action."))
            query = parse_qs(urlsplit(self.path).query)
            delete_profile = (query.get("delete_profile") or ["0"])[0].lower() in ("1", "true", "yes")
            try:
                return self._json(200, service.forget_browser_account(
                    account, delete_profile=delete_profile,
                ))
            except ServiceError as exc:
                return self._json(exc.status, _error_payload(exc, exc.code))
            except Exception:
                return self._json(500, _error_payload("Could not remove account.", "server_error"))

        def do_POST(self):
            path = urlsplit(self.path).path
            parts = [unquote(part) for part in path.strip("/").split("/")]
            if path == "/v1/logins" or (len(parts) == 4 and parts[:2] == ["v1", "logins"] and parts[3] == "cancel"):
                if not self._check_auth():
                    return
                # Native clients omit Origin; browser requests must not create login sessions.
                if self.headers.get("Origin"):
                    return self._json(403, _error_payload("Use the Magpie login action."))
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 4096:
                        raise ValueError("Invalid login request")
                    body = json.loads(self.rfile.read(length))
                    if not isinstance(body, dict):
                        raise ValueError("Invalid login request")
                    if path == "/v1/logins":
                        account = body.get("account")
                        if account is not None and (
                            not isinstance(account, str)
                            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", account)
                        ):
                            raise ValueError("Invalid account")
                        return self._json(201, service.logins.create(account))
                    task = service.logins.get(parts[2])
                    task.end("cancelled", "已取消登录。")
                    return self._json(200, task.snapshot())
                except ServiceError as exc:
                    return self._json(exc.status, _error_payload(exc, exc.code))
                except ValueError:
                    return self._json(400, _error_payload("Invalid login request"))
            if path == "/v1/accounts/refresh-all":
                if not self._check_auth():
                    return
                if self.headers.get("Origin"):
                    return self._json(403, _error_payload("Use the Magpie account action."))
                try:
                    return self._json(200, service.refresh_all_accounts())
                except ServiceError as exc:
                    return self._json(exc.status, _error_payload(exc, exc.code))
                except Exception:
                    return self._json(500, _error_payload("Could not refresh accounts.", "server_error"))
            if len(parts) == 4 and parts[:2] == ["v1", "accounts"] and parts[3] == "refresh":
                if not self._check_auth():
                    return
                if self.headers.get("Origin"):
                    return self._json(403, _error_payload("Use the Magpie account action."))
                try:
                    return self._json(200, service.refresh_account(parts[2]))
                except ServiceError as exc:
                    return self._json(exc.status, _error_payload(exc, exc.code))
                except Exception:
                    return self._json(500, _error_payload("Could not refresh account.", "server_error"))
            if path == "/v1/accounts/new":
                return self._json(410, _error_payload("Use /v1/logins to verify login before saving an account."))
            is_submit = path == "/v1/videos"
            is_quote = path == "/v1/videos/estimate"
            is_catalog = path == "/v1/models/search"
            is_validate = path == "/v1/frames/validate"
            is_resolve = len(parts) == 4 and parts[:2] == ["v1", "videos"] and parts[3] == "resolve"
            is_control = len(parts) == 4 and parts[:2] == ["v1", "videos"] and parts[3] == "control"
            if not is_submit and not is_resolve and not is_validate and not is_control and not is_quote and not is_catalog:
                return self._json(404, _error_payload("Route not found.", "not_found_error"))
            if not self._check_auth():
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > MAX_BODY_BYTES:
                    raise ServiceError(f"request body must be between 1 and {MAX_BODY_BYTES} bytes")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ServiceError("request body must be a JSON object")
                if is_quote or is_catalog:
                    return self._json(200, service.provider_query(body, catalog=is_catalog))
                if is_submit:
                    job, created = service.submit(body, self.headers.get("Idempotency-Key"))
                    result = service.public_job(job)
                    self._json(202 if created else 200, result)
                elif is_validate:
                    self._json(200, service.validate_frames(body))
                else:
                    job = service.control_job(parts[2], {**body, "action": "resolve"} if is_resolve else body)
                    self._json(200, service.job_details(job))
            except json.JSONDecodeError:
                self._json(400, _error_payload("request body must be valid JSON"))
            except ServiceError as exc:
                self._json(exc.status, _error_payload(exc, exc.code))
            except Exception:
                self._json(500, _error_payload("Could not queue video job. Check the local service logs.", "server_error"))

    return Handler
