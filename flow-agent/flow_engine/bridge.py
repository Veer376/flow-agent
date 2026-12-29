"""Flow Engine — ExtensionBridge.

Extension request and response routing on the local API's paired connection.
"""

import time as _time
import contextvars

import asyncio
import json
import logging
import re
import uuid
from typing import Any

target_client_id_var = contextvars.ContextVar("target_client_id", default=None)
# The API binds an approved account for the entire submission. Unlike the
# optional route target, this value survives nested uploads and polling.
submission_client_id = contextvars.ContextVar("submission_client_id", default=None)

from .config import (
    API_BASE, API_REQUEST_TIMEOUT,
    MAX_CONCURRENT_REQUESTS, REQUEST_MIN_INTERVAL,
)

log = logging.getLogger("flow_engine.bridge")


_SIGNED_MEDIA_URL_RE = re.compile(
    r"https://(?:storage\.googleapis\.com/ai-sandbox-videofx|flow-content\.google/(?:image|video))/[^\"'\\\s]+"
)


def _extract_signed_media_url(value, media_id: str | None = None) -> str | None:
    """Find a concrete Flow CDN/GCS media URL inside a TRPC response payload."""
    if isinstance(value, str):
        match = _SIGNED_MEDIA_URL_RE.search(value.replace("\\u0026", "&").replace("\\/", "/"))
        if match and (not media_id or media_id in match.group(0)):
            return match.group(0)
        return None
    if isinstance(value, dict):
        for nested in value.values():
            found = _extract_signed_media_url(nested, media_id)
            if found:
                return found
        return None
    if isinstance(value, (list, tuple)):
        for nested in value:
            found = _extract_signed_media_url(nested, media_id)
            if found:
                return found
    return None


class ExtensionBridge:
    """Dispatch requests over the paired connection to the selected profile."""

    STARTUP_COOLDOWN = 10

    def __init__(self):
        self._clients: dict[str, Any] = {}  # client_id -> WebSocket
        self._auth_errors: dict[str, str] = {}
        self._tokens: dict[str, str] = {}         # client_id -> flowKey
        self._states: dict[str, str] = {}         # client_id -> state ('idle' | 'running')
        self._tiers: dict[str, str] = {}          # client_id -> sku ('G1_FREEMIUM' free | 'G1_TIER1' pro)
        self._credits: dict[str, int] = {}        # client_id -> last-known credit balance
        self._pending: dict[str, asyncio.Future] = {}
        self._request_clients: dict[str, str] = {}
        self._loop = None
        self._boot_time = _time.monotonic()  # for startup cooldown

        # Late/orphan-response reconciliation
        self._req_meta: dict[str, dict] = {}
        self._orphan_handler = None
        self._seen_ids: dict[str, bool] = {}
        # Client-specific rate limiting
        self._client_sems: dict[str, asyncio.Semaphore] = {}
        self._client_locks: dict[str, asyncio.Lock] = {}
        self._client_last_request_at: dict[str, float] = {}
        self._auth_recovery_tasks: dict[str, asyncio.Task] = {}

    def connected_client_ids(self):
        return sorted(self._clients)

    def client_has_flow_key(self, client_id):
        return bool(self._tokens.get(client_id))

    def invalidate_flow_key(self, client_id):
        self._tokens.pop(client_id, None)

    def is_extension_connected(self) -> bool:
        return bool(self._clients)

    def has_flow_key(self) -> bool:
        return any(self.client_has_flow_key(cid) for cid in self.connected_client_ids())

    def active_transport(self) -> str:
        return "ws" if self._clients else "none"

    def _get_client_rate_limit(self, client_id):
        """Build or retrieve client-specific concurrency semaphore and spacing lock."""
        if client_id not in self._client_sems:
            self._client_sems[client_id] = asyncio.Semaphore(max(1, MAX_CONCURRENT_REQUESTS))
        if client_id not in self._client_locks:
            self._client_locks[client_id] = asyncio.Lock()
        return self._client_sems[client_id], self._client_locks[client_id]

    def _mark_seen(self, req_id, max_keep=256):
        self._seen_ids[req_id] = True
        while len(self._seen_ids) > max_keep:
            oldest = next(iter(self._seen_ids))
            self._seen_ids.pop(oldest, None)

    def set_orphan_handler(self, handler):
        self._orphan_handler = handler

    def _remember_request(self, req_id, meta, max_keep=64):
        self._req_meta[req_id] = meta
        while len(self._req_meta) > max_keep:
            oldest = next(iter(self._req_meta))
            self._req_meta.pop(oldest, None)
            if oldest not in self._pending:
                self._request_clients.pop(oldest, None)

    def _select_client(self) -> str | None:
        """Never choose between accounts or silently switch an active request."""
        clients = self.connected_client_ids()
        selected = submission_client_id.get()
        if len(clients) != 1 or (selected and selected != clients[0]):
            return None
        return clients[0]

    def _select_client_for_cost(self, cost: int) -> str | None:
        """The video route checks this client's live balance before submission."""
        return self._select_client()

    async def send_message_to(self, client_id, msg):
        """Recheck the account at dispatch, after any waits or uploads."""
        selected = submission_client_id.get()
        if selected and (client_id != selected or self._select_client() != selected):
            return False
        ws = self._clients.get(client_id)
        if not ws:
            log.warning("Client %s not connected", client_id)
            return False
        req_id = msg.get("id")
        if req_id:
            self._request_clients[req_id] = client_id
        try:
            if hasattr(ws, "send_text"):
                await ws.send_text(json.dumps(msg))
            else:
                await ws.send(json.dumps(msg))
            return True
        except Exception as e:
            self._request_clients.pop(req_id, None)
            log.warning("Failed to send message to client %s: %s", client_id, e)
            return False

    async def handle_fastapi_ws(self, ws):
        """Bind a paired connection once. Replies are acknowledged on the same socket."""
        client_id = None
        try:
            hello = await asyncio.wait_for(ws.receive_json(), timeout=5)
            if not isinstance(hello, dict) or hello.get("type") != "extension_ready":
                await ws.close(code=1008)
                return
            name = hello.get("clientId")
            if not isinstance(name, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,96}", name) or name in self._clients:
                await ws.close(code=1008)
                return
            client_id = name
            self._clients[client_id] = ws
            self._states[client_id] = "idle"
            self.invalidate_flow_key(client_id)
            if hello.get("flowKeyPresent") is True:
                self._tokens[client_id] = "ready"
            else:
                asyncio.create_task(self._request_flow_tab_for(client_id))
            while True:
                data = await ws.receive_json()
                if not isinstance(data, dict):
                    break
                if data.get("type") == "session_ready":
                    self._tokens[client_id] = "ready"
                elif data.get("type") == "session_unavailable":
                    self.invalidate_flow_key(client_id)
                elif data.get("type") == "ping":
                    await ws.send_json({"type": "pong"})
                elif isinstance(data.get("id"), str):
                    req_id = data["id"]
                    # Reconnects may redeliver a reply. Only recognized jobs
                    # can update pending or recoverable results.
                    if self._request_clients.get(req_id) == client_id and (
                        req_id in self._pending or req_id in self._req_meta
                    ):
                        self._route_response(req_id, data)
                    await ws.send_json({"type": "ack", "id": req_id})
                else:
                    await ws.close(code=1008)
                    break
        except Exception as error:
            log.info("Extension disconnected (%s)", type(error).__name__)
        finally:
            if client_id is not None and self._clients.get(client_id) is ws:
                self._clients.pop(client_id, None)
                for pool in (self._tokens, self._states, self._tiers, self._credits, self._auth_errors,
                             self._client_sems, self._client_locks, self._client_last_request_at):
                    pool.pop(client_id, None)
                task = self._auth_recovery_tasks.pop(client_id, None)
                if task:
                    task.cancel()

    async def start(self):
        """Attach to FastAPI's loop without opening additional sockets."""
        self._loop = asyncio.get_running_loop()

    async def wait_for_extension(self, timeout=90, max_retries=3, auto_fix=True):
        """Wait until at least one extension connects and captures a token."""
        start_time = self._loop.time()
        while not self.is_extension_connected():
            if self._loop.time() - start_time > timeout:
                log.error("No extensions connected within %ds", timeout)
                return False
            await asyncio.sleep(0.5)

        # Wait briefly for cached token to arrive
        start_time = self._loop.time()
        while not await self.health_check():
            if self._loop.time() - start_time > 2.0:
                break
            await asyncio.sleep(0.2)

        if await self.health_check():
            return True

        if not auto_fix:
            return await self.health_check()

        log.info("Extensions connected but no auth tokens — requesting flow tabs...")
        for cid in self.connected_client_ids():
            if not self.client_has_flow_key(cid):
                await self._request_flow_tab_for(cid)

        # Wait for a token to arrive after requesting flow tabs
        start_time = self._loop.time()
        while not await self.health_check():
            if self._loop.time() - start_time > 20.0:
                break
            await asyncio.sleep(0.5)

        return await self.health_check()

    async def _request_flow_tab_for(self, client_id):
        """Ask specific extension to open or refresh a Flow tab."""
        if client_id not in self.connected_client_ids():
            return
        if self.client_has_flow_key(client_id):
            return
        try:
            await self._force_refresh_client(client_id)
        except Exception as e:
            log.debug("Failed to request flow tab for client %s: %s", client_id, e)

    async def _force_refresh_client(self, client_id):
        task = self._auth_recovery_tasks.get(client_id)
        if task is None:
            task = asyncio.create_task(self._refresh_client_auth(client_id))
            self._auth_recovery_tasks[client_id] = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done() and self._auth_recovery_tasks.get(client_id) is task:
                self._auth_recovery_tasks.pop(client_id, None)

    async def _refresh_client_auth(self, client_id):
        """Wait for the extension's correlated recovery outcome, not token polling."""
        if client_id not in self.connected_client_ids():
            return False
        req_id = str(uuid.uuid4())
        future = self._loop.create_future()
        self._pending[req_id] = future
        self.invalidate_flow_key(client_id)
        try:
            sent = await self.send_message_to(client_id, {
                "id": req_id, "method": "force_refresh", "force": True,
            })
            if not sent:
                self._auth_errors[client_id] = "EXTENSION_DISCONNECTED"
                return False
            # Session fetch (8s) + page fallback (15s) + transport overhead.
            result = await asyncio.wait_for(future, timeout=35)
            if result.get("ok") is True and client_id in self._clients:
                self._tokens[client_id] = "ready"
                self._auth_errors.pop(client_id, None)
                return True
            self._auth_errors[client_id] = str(result.get("error") or "FLOW_AUTH_CAPTURE_FAILED")
            self.invalidate_flow_key(client_id)
            return False
        except asyncio.TimeoutError:
            self._auth_errors[client_id] = "EXTENSION_AUTH_RESPONSE_TIMEOUT"
            return False
        except Exception:
            self._auth_errors[client_id] = "EXTENSION_AUTH_TRANSPORT_FAILED"
            return False
        finally:
            self._finish_waiting(req_id)
            if not future.done():
                future.cancel()

    async def health_check(self):
        """Report only currently connected extension sessions."""
        return self.has_flow_key()

    def _finish_waiting(self, req_id):
        self._pending.pop(req_id, None)
        if req_id not in self._req_meta:
            self._request_clients.pop(req_id, None)

    def _route_response(self, req_id, data):
        """Route an extension response. Fast path resolves the waiting future;
        if the caller already timed out, hand the response to the orphan
        handler so a late-but-successful generation isn't lost. Delivery is
        idempotent: a redelivered id is acknowledged but not acted on twice."""
        if not req_id:
            return
        self._request_clients.pop(req_id, None)
        fut = self._pending.get(req_id)
        if fut is not None and not fut.done():
            self._req_meta.pop(req_id, None)
            self._mark_seen(req_id)
            fut.set_result(data)
            return
        # Duplicate of an already-handled response (extension retried after the
        # ack was lost) — acknowledge silently, don't recover it again.
        if req_id in self._seen_ids:
            return
        # No waiting future: caller already gave up. Try to recover it.
        self._mark_seen(req_id)
        meta = self._req_meta.pop(req_id, None)
        if self._orphan_handler is not None:
            handler = self._orphan_handler
            coro = handler(data, meta or {})
            if self._loop is not None:
                asyncio.ensure_future(coro, loop=self._loop)
        else:
            log.warning("Dropped orphan response for %s (no handler)", req_id)

    async def request_media_url(self, media_id: str, client_id: str | None = None, timeout: float = 30,
                                kind: str | None = None) -> str | None:
        """Ask the extension to resolve Google's short-lived signed media URL.

        kind ("image" or "video") selects the asset: a video's media id also
        has a thumbnail under /image/, which must not be returned for videos.
        """
        client_id = client_id or target_client_id_var.get() or self._select_client()
        if not client_id:
            return None
        req_id = str(uuid.uuid4())
        future = self._loop.create_future()
        self._pending[req_id] = future
        params = {"media_id": media_id}
        if kind:
            params["kind"] = kind
        sent = await self.send_message_to(client_id, {"id": req_id, "method": "get_media_url", "params": params})
        if not sent:
            self._finish_waiting(req_id)
            return None
        try:
            result = await asyncio.wait_for(future, timeout=timeout)
            if isinstance(result, dict):
                data = result.get("result", result)
                url = data.get("url") if isinstance(data, dict) else None
                # Modern Flow may return its authenticated TRPC resolver URL
                # rather than the final signed CDN URL. Resolve that URL from
                # browser context (where Flow cookies/auth exist) and extract
                # the concrete flow-content/GCS URL from the response payload.
                if kind and isinstance(url, str) and f"/{kind}/" not in url:
                    # Older extensions return the first signed URL, which for a
                    # video is its /image/ thumbnail. Never hand that back.
                    log.warning("Media %s resolved to a non-%s URL; ignoring it", media_id, kind)
                    return None
                if isinstance(url, str) and "/fx/api/trpc/" in url:
                    try:
                        resolved = await self.api_request(
                            url,
                            body=None,
                            captcha_action="",
                            method="GET",
                            client_id=client_id,
                        )
                        signed = _extract_signed_media_url(resolved, media_id)
                        if signed:
                            return signed
                    except Exception as exc:
                        log.warning("Could not resolve authenticated media URL for %s: %s", media_id, exc)
                return url
        except asyncio.TimeoutError:
            log.warning("Timed out resolving signed media URL for %s", media_id)
        finally:
            self._finish_waiting(req_id)
        return None

    async def page_upload_video(self, project_id: str, b64: str, mime_type: str,
                                file_name: str, client_id: str | None = None,
                                timeout: float = 600) -> dict:
        """Upload a video through the extension's Flow tab (Scotty resumable
        upload to /upload/v1/flow/upload/video/{project}, cookie session).
        Returns {"status": int, "data": {...}} or {"status": int, "error": str}."""
        client_id = client_id or target_client_id_var.get() or self._select_client()
        if not client_id:
            return {"status": 503, "error": "NO_EXTENSION_CONNECTED"}
        req_id = str(uuid.uuid4())
        future = self._loop.create_future()
        self._pending[req_id] = future
        sent = await self.send_message_to(client_id, {
            "id": req_id,
            "method": "upload_video",
            "params": {"projectId": project_id, "b64": b64,
                       "mimeType": mime_type, "fileName": file_name},
        })
        if not sent:
            self._finish_waiting(req_id)
            return {"status": 503, "error": "EXTENSION_SEND_FAILED"}
        try:
            result = await asyncio.wait_for(future, timeout=timeout)
            if isinstance(result, dict):
                result["_client_id"] = client_id
                return result
            return {"status": 500, "error": f"UNEXPECTED_UPLOAD_RESULT: {result!r}"[:300]}
        except asyncio.TimeoutError:
            return {"status": 504, "error": "TIMEOUT", "_client_id": client_id}
        finally:
            self._finish_waiting(req_id)

    async def flow_rpc(self, rpcid: str, args: list, captcha_action: str | None = None,
                       client_id: str | None = None, timeout: float = 240) -> dict:
        """Run one Flow web RPC (batchexecute) inside the extension's Flow tab.

        When captcha_action is set, the extension replaces every
        RECAPTCHA_PLACEHOLDER string in args with a fresh reCAPTCHA token.
        Returns {"status": int, "data": ...} or {"status": int, "error": str}.
        """
        client_id = client_id or target_client_id_var.get() or self._select_client()
        if not client_id:
            return {"status": 503, "error": "NO_EXTENSION_CONNECTED"}
        req_id = str(uuid.uuid4())
        future = self._loop.create_future()
        self._pending[req_id] = future
        sent = await self.send_message_to(client_id, {
            "id": req_id,
            "method": "flow_rpc",
            "params": {"rpcid": rpcid, "args": args, "captchaAction": captcha_action},
        })
        if not sent:
            self._finish_waiting(req_id)
            return {"status": 503, "error": "EXTENSION_SEND_FAILED"}
        try:
            result = await asyncio.wait_for(future, timeout=timeout)
            if isinstance(result, dict):
                result["_client_id"] = client_id
                return result
            return {"status": 500, "error": f"UNEXPECTED_RPC_RESULT: {result!r}"[:300]}
        except asyncio.TimeoutError:
            return {"status": 504, "error": "TIMEOUT", "_client_id": client_id}
        finally:
            self._finish_waiting(req_id)

    def _get_global_lock(self):
        """Build or retrieve global concurrency lock for IP-wide spacing."""
        if not hasattr(self, "_global_lock"):
            self._global_lock = asyncio.Lock()
            self._last_global_req_at = 0.0
        return self._global_lock

    async def _space_out_global_requests(self):
        """Ensure a minimum gap between requests across the entire client pool (IP level)."""
        import os
        global_interval = float(os.environ.get("GLOBAL_REQUEST_MIN_INTERVAL", "0.0"))
        lock = self._get_global_lock()
        async with lock:
            now = self._loop.time()
            wait = self._last_global_req_at + global_interval - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_global_req_at = self._loop.time()

    def _get_global_sem(self):
        """Global pool capacity across all connected workers (scales dynamically)."""
        if not hasattr(self, "_global_sem"):
            self._global_sem = asyncio.Semaphore(max(100, len(self._clients) * MAX_CONCURRENT_REQUESTS))
        return self._global_sem

    async def _wait_startup_cooldown(self):
        """Block until the startup cooldown has elapsed.
        Prevents burst requests right after server boot when all browsers
        reconnect simultaneously."""
        elapsed = _time.monotonic() - self._boot_time
        remaining = self.STARTUP_COOLDOWN - elapsed
        if remaining > 0:
            log.info("Startup cooldown: waiting %.1fs before first request...", remaining)
            await asyncio.sleep(remaining)

    async def api_request(self, url_path, body, captcha_action="VIDEO_GENERATION", method="POST", timeout=None, meta=None, client_id=None):
        """Send API request through a selected Chrome extension."""
        if not client_id:
            client_id = target_client_id_var.get() or self._select_client()
        if not client_id:
            return {"error": "No extensions connected"}

        result = await self._run_api_request(client_id, url_path, body, captcha_action, method, timeout, meta)
        if self._is_recaptcha_failure(result):
            return {"status": 403, "error": "FLOW_CHALLENGE_REQUIRED"}
        if self._is_unauthenticated(result):
            # Only a read may be retried, always on the same connected account.
            # A generation/upload can already have reached Flow.
            if method.upper() == "GET" and await self._force_refresh_client(client_id):
                result = await self._run_api_request(
                    client_id, url_path, body, captcha_action, method, timeout, meta
                )
                if self._is_recaptcha_failure(result):
                    return {"status": 403, "error": "FLOW_CHALLENGE_REQUIRED"}
            else:
                return {"status": 503, "auth_error": True, "error": "GOOGLE_SIGN_IN_REQUIRED"}
        return result

    @staticmethod
    def _is_unauthenticated(result) -> bool:
        """True if an extension response indicates a 401/expired-token error."""
        if not isinstance(result, dict):
            return False
        if result.get("status") == 401 or result.get("error") == "NO_FLOW_KEY" or result.get("auth_error") is True:
            return True
        data = result.get("data")
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict) and (err.get("code") == 401 or err.get("status") == "UNAUTHENTICATED"):
                return True
        return False

    @staticmethod
    def _is_recaptcha_failure(result) -> bool:
        """True if Google or extension returned a reCAPTCHA / UNUSUAL_ACTIVITY failure."""
        if not isinstance(result, dict):
            return False
        err_msg = str(result.get("error") or "")
        if "CAPTCHA" in err_msg.upper() or "UNUSUAL_ACTIVITY" in err_msg:
            return True
        status = result.get("status")
        if status in (400, 403):
            data = result.get("data")
            text = ""
            if isinstance(data, str):
                text = data
            elif isinstance(data, dict):
                err = data.get("error", {})
                if isinstance(err, dict):
                    text = f"{err.get('message', '')} {err.get('status', '')} {err.get('details', '')}"
                else:
                    text = str(err)
            if "UNUSUAL_ACTIVITY" in text or "recaptcha" in text.lower():
                return True
        return False

    async def _run_api_request(self, client_id, url_path, body, captcha_action, method, timeout, meta):
        """Execute a single request attempt against one client, applying the
        global + per-client rate limiting when a captcha action is involved."""
        if captcha_action:
            # Wait for startup cooldown if server just booted
            await self._wait_startup_cooldown()
            # Space out requests globally to protect against IP rate-limiting
            await self._space_out_global_requests()

            global_sem = self._get_global_sem()
            # Enforce global active slots (e.g. max 5 generation requests in flight)
            async with global_sem:
                sem, lock = self._get_client_rate_limit(client_id)
                async with sem:
                    await self._space_out_client_requests(client_id, lock)
                    return await self._do_api_request(client_id, url_path, body, captcha_action, method, timeout, meta)
        return await self._do_api_request(client_id, url_path, body, captcha_action, method, timeout, meta)

    async def _space_out_client_requests(self, client_id, lock):
        """Enforce a minimum gap between consecutive requests per client."""
        if REQUEST_MIN_INTERVAL <= 0:
            return
        async with lock:
            now = self._loop.time()
            last_req = self._client_last_request_at.get(client_id, 0.0)
            wait = last_req + REQUEST_MIN_INTERVAL - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._client_last_request_at[client_id] = self._loop.time()

    async def _do_api_request(self, client_id, url_path, body, captcha_action, method, timeout, meta):
        req_id = str(uuid.uuid4())
        future = self._loop.create_future()
        self._pending[req_id] = future
        self._remember_request(req_id, {
            "captcha_action": captcha_action,
            "url_path": url_path,
            "client_id": client_id,
            **(meta or {}),
        })

        url = url_path if url_path.startswith("https://") else f"{API_BASE}{url_path}"
        is_flowmusic = url.startswith(("https://www.flowmusic.app/", "https://flowmusic.app/"))
        content_type = "application/json" if is_flowmusic else "text/plain;charset=UTF-8"

        # Ensure userPaygateTier matches the assigned client's account tier (Pro vs Freemium)
        if isinstance(body, dict):
            import copy
            body = copy.deepcopy(body)
            is_free = self._tiers.get(client_id, "") == "G1_FREEMIUM"
            tier_val = "PAYGATE_TIER_NOT_PAID" if is_free else "PAYGATE_TIER_ONE"

            if "clientContext" in body and isinstance(body["clientContext"], dict):
                body["clientContext"]["userPaygateTier"] = tier_val
            if "requests" in body and isinstance(body["requests"], list):
                for r in body["requests"]:
                    if isinstance(r, dict) and "clientContext" in r and isinstance(r["clientContext"], dict):
                        r["clientContext"]["userPaygateTier"] = tier_val

        msg = {
            "id": req_id,
            "method": "api_request",
            "params": {
                "url": url,
                "method": method,
                "headers": {"accept": "*/*", "content-type": content_type},
                "body": body,
                "captchaAction": None if is_flowmusic else captcha_action,
            },
        }

        self._states[client_id] = "running"
        try:
            if not await self.send_message_to(client_id, msg):
                self._req_meta.pop(req_id, None)
                return {"status": 503, "error": "EXTENSION_SEND_FAILED"}
            result = await asyncio.wait_for(future, timeout=timeout or API_REQUEST_TIMEOUT)
            if isinstance(result, dict):
                result["_client_id"] = client_id
                # Remember the tier reported by this specific client.
                rdata = result.get("data")
                if isinstance(rdata, dict) and rdata.get("sku"):
                    self._tiers[client_id] = rdata["sku"]
                if isinstance(rdata, dict) and "credits" in rdata:
                    try:
                        self._credits[client_id] = int(rdata["credits"])
                    except (TypeError, ValueError):
                        pass
            return result
        except asyncio.TimeoutError:
            return {"error": "TIMEOUT", "_client_id": client_id}
        finally:
            self._finish_waiting(req_id)
            if client_id in self._states:
                self._states[client_id] = "idle"

    async def close(self):
        tasks = list(self._auth_recovery_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._auth_recovery_tasks.clear()
        for pending in self._pending.values():
            pending.cancel()
        self._pending.clear()
        self._request_clients.clear()
        self._req_meta.clear()
