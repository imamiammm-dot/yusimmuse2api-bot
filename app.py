"""muse2api — 把 Muse(muse.ai) 网页免费账号的对话/生图/生视频额度反代成 API。

OpenAI 兼容:
  POST /v1/chat/completions          （文本 / 代码对话，支持 stream，可接 Codex）
  POST /v1/images/generations
  POST /v1/videos  +  GET /v1/videos/{task_id}
  GET  /v1/models
  GET  /v1/media/{name}

管理（前端账号池管理页面在 GET /）:
  GET    /admin/status
  GET    /admin/accounts
  POST   /admin/accounts            （单条 / 批量文本 / 批量数组）
  PATCH  /admin/accounts/{id}       （改标签、启用/禁用）
  DELETE /admin/accounts/{id}
  POST   /admin/accounts/{id}/test  （真实打开 muse.ai 验证会话是否有效）
  POST   /admin/accounts/{id}/relogin
  GET    /admin/tasks               （任务记录）
  DELETE /admin/tasks/{id}  |  POST /admin/tasks/clear
  GET    /admin/media  |  POST /admin/media/delete  |  DELETE /admin/media/{name}
  GET    /admin/extension           （浏览器扩展 zip，用来取 cookie）
  GET    /admin/cookie-helper       （命令行取 cookie 脚本，进阶）
"""
from __future__ import annotations

from typing import Any

import asyncio
import copy
from contextlib import contextmanager
import base64
import collections
import binascii
import io
import hashlib
import json
import logging
import os
import re
import queue
import threading
import time
import uuid
import zipfile

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               Response, StreamingResponse)
from pydantic import model_validator, BaseModel, Field, SecretStr, field_validator

from config import CFG
from engine import (ESSENTIAL_COOKIES, MAX_REFERENCE_IMAGE_BYTES,
                    MAX_REFERENCE_IMAGES, MAX_REFERENCE_TOTAL_BYTES,
                    REFERENCE_MIME_EXT, MuseAuthError, MuseEngine, MuseGenerationError,
                    MuseModelRefusalError, RefImageSafetyError, reference_kind)
from engine import MuseDeliveryError, MuseProxyError, MuseQuotaExhaustedError, MuseServiceBusyError, MuseSessionUnavailable
import shutil
import tempfile
from store import (
    EPHEMERAL_AUTH_COOKIES,
    Store,
    account_expiry,
    clean_auth_cookies,
    min_expiry,
    needs_one_tap_renewal,
)
from generation_timing import QueuePolicy, QueueSettings, TaskTiming
from proxy import normalize_server, request_proxy_context, split_proxy_url
from thumbnails import (VIDEO_FORMATS, ThumbnailUnavailable, clear_thumbnail,
                        source_version, video_thumbnail)
import narration_studio
import storyboard
import video_merge
import video_qc

import sys
log = logging.getLogger("muse2api")

# Muse media-backend outages ("视频服务过载（503）") are retried; see _run_generation_locked.
BUSY_RETRIES = max(0, int(os.environ.get("MUSE2API_BUSY_RETRIES", "3")))
QUOTA_RETRIES = max(1, int(os.environ.get("MUSE2API_QUOTA_RETRIES", "4")))
DELIVERY_RETRIES = max(0, int(os.environ.get("MUSE2API_DELIVERY_RETRIES", "4")))
BUSY_RETRY_DELAY = max(0.0, float(os.environ.get("MUSE2API_BUSY_RETRY_DELAY", "20")))
BUSY_RETRY_MIN_REMAINING = max(0.0, float(os.environ.get("MUSE2API_BUSY_RETRY_MIN_REMAINING", "180")))
# While muse.ai is overloaded a failed video turn costs 6-7 minutes before it says so.
# For a while after any overload reply, video tasks run on two accounts at once and the
# first finished video wins; the other attempt is cancelled.
VIDEO_HEDGE = os.environ.get("MUSE2API_VIDEO_HEDGE", "1") != "0"
VIDEO_HEDGE_WINDOW = max(0.0, float(os.environ.get("MUSE2API_VIDEO_HEDGE_WINDOW", "1200")))
VIDEO_HEDGE_LEASE_TIMEOUT = max(0.1, float(os.environ.get("MUSE2API_VIDEO_HEDGE_LEASE_TIMEOUT", "5")))
# Cap attempt pertama video agar retry ke akun lain masih kebagian budget timeout.
VIDEO_ATTEMPT_TIMEOUT = max(0.0, float(os.environ.get("MUSE2API_VIDEO_ATTEMPT_TIMEOUT", "600")))


def _attempt_timeout(kind: str, attempt: int, remaining: float) -> float:
    """Per-attempt engine timeout; only the first video attempt is capped."""
    if (kind == "video" and attempt == 0 and VIDEO_ATTEMPT_TIMEOUT > 0
            and remaining > VIDEO_ATTEMPT_TIMEOUT * 1.5):
        return VIDEO_ATTEMPT_TIMEOUT
    return remaining
_OVERLOAD_LOCK = threading.Lock()
_last_overload = 0.0


def _note_overload():
    global _last_overload
    with _OVERLOAD_LOCK:
        _last_overload = time.monotonic()


def _overload_recent() -> bool:
    with _OVERLOAD_LOCK:
        return _last_overload > 0 and time.monotonic() - _last_overload <= VIDEO_HEDGE_WINDOW


def _seed_overload_from_tasks(tasks, now: float | None = None):
    """After a restart, remember an outage that recent tasks already ran into."""
    global _last_overload
    now = time.time() if now is None else now
    newest = 0.0
    for task in tasks:
        text = f"{task.get('error') or ''} {task.get('last_error') or ''}"
        if "媒体服务暂时不可用" not in text:
            continue
        try:
            newest = max(newest, float(task.get("updated_at") or 0))
        except (TypeError, ValueError):
            continue
    age = now - newest
    if newest and 0 <= age <= VIDEO_HEDGE_WINDOW:
        with _OVERLOAD_LOCK:
            _last_overload = max(_last_overload, time.monotonic() - age)
        return True
    return False


class MuseCancelledError(MuseGenerationError):
    """The parallel attempt was stopped because the other one already delivered."""


class MuseSlideVideoError(MuseGenerationError):
    """Hasil video terdeteksi cuma gambar slide/diam (dugaan blokir region)."""


class MuseShortVideoError(MuseGenerationError):
    """Hasil video jauh lebih pendek dari durasi yang diminta."""
log.setLevel(logging.INFO)
if not log.handlers:
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    log.addHandler(_h)

CFG.ensure_dirs()
app = FastAPI(title="muse2api", version="1.6.12")

# Cookie 助手脚本从 muse.ai 页面发起导入请求，需要放行该来源；
# 浏览器扩展从 chrome-extension:// 发起，也一并放行。
#
# 这里直接放行所有来源：本服务用 Bearer Key 鉴权、不依赖 Cookie，
# 放行来源不会带来越权风险；反之如果把来源限死，浏览器端的智能体
# （Open WebUI / LobeChat / 各种 Web 客户端）会被 CORS 拦住用不了。
_origins = [o.strip() for o in (CFG.cors_origins or "").split(",") if o.strip()]
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

app.add_middleware(CORSMiddleware,
                   allow_origins=["*"],
                   allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                   allow_headers=["*"],
                   expose_headers=["*"],
                   max_age=600)

store = Store(CFG)
engine = MuseEngine(CFG)
engine.proxy_resolver = lambda aid: (store.get_account(aid) or {}).get("proxy")


class ConcurrencyLock:
    """多账号并发调度锁。
    由 CFG.max_concurrency 限制最大并发槽位；
    同时提供与标准 Lock 兼容的 acquire / release / locked 接口，
    确保向下兼容历史单锁断言与管理端操作。"""
    def __init__(self, limit: int = 2):
        self.limit = max(1, limit)
        self._sem = threading.Semaphore(self.limit)
        self._count_lock = threading.Lock()
        self._active_count = 0

    def acquire(self, blocking: bool = True, timeout: float | None = -1) -> bool:
        if timeout is None:
            timeout = -1
        if timeout < 0:
            ok = self._sem.acquire(blocking=blocking)
        else:
            ok = self._sem.acquire(blocking=blocking, timeout=timeout)
        if ok:
            with self._count_lock:
                self._active_count += 1
        return ok

    def release(self):
        with self._count_lock:
            if self._active_count > 0:
                self._active_count -= 1
        self._sem.release()

    def locked(self) -> bool:
        with self._count_lock:
            return self._active_count > 0

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


class AccountPoolManager:
    """账号并发冲突管理器：确保同一账号不会同时被两个并发任务操作，多账号则并行执行。"""
    def __init__(self, store_instance):
        self.store = store_instance
        self.busy_accounts: set[str] = set()
        self.cond = threading.Condition()

    def acquire(self, account_id: str | None = None, preferred_id: str | None = None,
                rotate: bool = True, force_rotate: bool = False,
                timeout: float | None = 60.0, record_use: bool = True,
                kind: str | None = None, extra_exclude: set[str] | None = None,
                avoid_proxies: set[str] | None = None,
                owner_id: int | None = None, include_unowned: bool = True) -> dict:
        deadline = None if timeout is None else time.monotonic() + timeout
        extra = set(extra_exclude or ())
        with self.cond:
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise MuseGenerationError("等待空闲账号超时，当前所有账号均处于繁忙中")

                if account_id:
                    acc = self.store.get_account(account_id)
                    if not acc or not acc.get("enabled", True) or not self.store.matches_owner(acc, owner_id, include_unowned):
                        raise MuseAuthError(f"指定账号 {account_id} 不存在或已禁用")
                    if account_id not in self.busy_accounts:
                        self.busy_accounts.add(account_id)
                        return acc
                else:
                    excl = self.busy_accounts | extra
                    pref = preferred_id if preferred_id not in excl else None
                    pick_kw = dict(
                        preferred_id=pref,
                        rotate=rotate,
                        force_rotate=force_rotate,
                        exclude_ids=excl,
                        record_use=record_use,
                        owner_id=owner_id,
                        include_unowned=include_unowned,
                    )
                    if kind is not None:
                        pick_kw["kind"] = kind
                    if avoid_proxies:
                        pick_kw["avoid_proxies"] = avoid_proxies
                    acc = self.store.pick_account(**pick_kw)
                    if acc:
                        self.busy_accounts.add(acc["id"])
                        return acc

                live = [a for a in self.store.accounts
                        if self.store.matches_owner(a, owner_id, include_unowned)
                        and a.get("enabled", True) and a.get("cookies")]
                if not live:
                    raise MuseAuthError("没有可用账号，请先在管理页面导入 cookie")
                if not account_id and kind == "video" and not self.store.has_non_cooling_video_account(extra, owner_id=owner_id, include_unowned=include_unowned):
                    earliest = self.store.earliest_video_cooldown(extra, owner_id=owner_id, include_unowned=include_unowned)
                    if earliest and earliest > int(time.time()):
                        mins = max(1, int((earliest - time.time()) / 60))
                        wake = time.strftime("%H:%M", time.localtime(earliest))
                        raise MuseQuotaExhaustedError(
                            f"当前可用账号的 24 小时视频额度均在冷却中，最早约 {mins} 分钟后（{wake}）自动恢复"
                        )
                    raise MuseQuotaExhaustedError("暂无未冷却的可用视频账号，请稍后再试或导入新账号")

                self.cond.wait(timeout=0.5 if remaining is None else min(remaining, 0.5))

    def release(self, account_id: str | None):
        if not account_id:
            return
        with self.cond:
            self.busy_accounts.discard(account_id)
            self.cond.notify_all()


GEN_LOCK = ConcurrencyLock(limit=CFG.max_concurrency)
ACCOUNT_POOL = AccountPoolManager(store)
IMAGE_TASK_LOCK = threading.Lock()
QUEUE_POLICY = QueuePolicy(os.path.join(CFG.data_dir, "generation-queue.json"))
_TASK_STOP_LOCK = threading.Lock()
_TASK_STOP_EVENTS: dict[str, threading.Event] = {}
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _bind_account_proxy(account: dict):
    """Pin the selected account's route for the whole operation, including retries."""
    if hasattr(engine, "_ensure_local"):
        engine._ensure_local().proxy_snapshot = copy.deepcopy(account.get("proxy")) or None


def _clear_account_proxy():
    if hasattr(engine, "_ensure_local"):
        local = engine._ensure_local()
        if hasattr(local, "proxy_snapshot"):
            del local.proxy_snapshot


def _account_proxy(account: dict):
    if hasattr(engine, "_ensure_local"):
        local = engine._ensure_local()
        if hasattr(local, "proxy_snapshot"):
            return local.proxy_snapshot
    return account.get("proxy")


@contextmanager
def _account_operation(aid: str):
    """Maintenance and settings share the same account lease as generation."""
    with ACCOUNT_POOL.cond:
        account = store.get_account(aid)
        if not account:
            raise HTTPException(404, "账号不存在")
        if aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, "账号正在执行任务或检测，请稍后再试")
        ACCOUNT_POOL.busy_accounts.add(aid)
        account = copy.deepcopy(account)
    try:
        _bind_account_proxy(account)
        yield account
    finally:
        try:
            engine.close_current_page()
        finally:
            _clear_account_proxy()
            ACCOUNT_POOL.release(aid)


# ------------------------- OpenAI 风格的错误响应 -------------------------
# 各类智能体基本都按 OpenAI 的 {"error": {"message": ...}} 取错误信息；
# FastAPI 默认返回的是 {"detail": ...}，客户端会读不到原因、只显示"未知错误"。
# 所以 /v1/* 统一转成 OpenAI 格式，管理接口保持原样（前端依赖 detail）。
def _err_type(status: int) -> str:
    if status == 404:
        return "not_found_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "server_error"
    return "invalid_request_error"


@app.exception_handler(HTTPException)
async def _http_exc(request: Request, exc: HTTPException):
    if request.url.path.startswith("/v1/"):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"message": str(exc.detail),
                               "type": _err_type(exc.status_code),
                               "param": None, "code": exc.status_code}},
            headers=getattr(exc, "headers", None))
    return JSONResponse(status_code=exc.status_code,
                        content={"detail": exc.detail},
                        headers=getattr(exc, "headers", None))


@app.exception_handler(RequestValidationError)
async def _validation_exc(request: Request, exc: RequestValidationError):
    # Never echo user-supplied proxy credentials in validation errors.
    errors = [{k: v for k, v in error.items() if k not in ("input", "ctx")}
              for error in exc.errors()]
    if request.url.path.startswith("/v1/"):
        return JSONResponse(status_code=422, content={"error": {
            "message": "请求参数校验失败：" + str(errors)[:400],
            "type": "invalid_request_error", "param": None, "code": 422}})
    return JSONResponse(status_code=422, content={"detail": errors})

MODELS = [
    {"id": "muse-spark", "object": "model", "owned_by": "muse",
     "description": "Muse Spark —— 文本 / 代码对话（网页免费额度，支持流式）"},
    {"id": "muse-image", "object": "model", "owned_by": "muse",
     "description": "Muse Image —— 文生图 / 图像编辑（网页免费额度）"},
    {"id": "muse-video", "object": "model", "owned_by": "muse",
     "description": "Muse Video —— 文生视频 / 图生视频（网页免费额度）"},
    # Meta 2026-12-16 发布的新一代模型（官方 API 名）。网页按 agent 自动路由，
    # 这两个名字与 muse-image / muse-video 走同一条网页通道，方便按官方模型名配置的客户端直接用。
    {"id": "muse-image-2.0", "object": "model", "owned_by": "muse",
     "description": "Muse Image 2 —— 文生图 / 多图参考编辑，文字渲染更好（网页自动路由，等同 muse-image）"},
    {"id": "muse-video-2.0", "object": "model", "owned_by": "muse",
     "description": "Muse Video 2 —— 4–30 秒、6 种画幅、原生音画同步，支持视频编辑 / 续拍（网页自动路由，等同 muse-video）"},
]

# 下游（Codex / Cline / 各种客户端）习惯按 OpenAI、Anthropic 的名字传模型，
# 这里统一映射到 muse 的真实能力上。
#
# 说明：muse.ai 网页是自动路由的 agent，对外**没有可枚举的模型清单**，
# 能稳定调用的就是三条真实能力 —— Muse Spark（语言/代码）、
# Muse Image（生图）、Muse Video（生视频）。别名只是让下游不用改配置。
MODEL_ALIASES = {
    # ---- 文本 / 代码 → muse-spark ----
    "muse-text": "muse-spark", "muse-chat": "muse-spark", "muse-llm": "muse-spark",
    "koda": "muse-spark",
    "gpt-3.5-turbo": "muse-spark", "gpt-4": "muse-spark", "gpt-4-turbo": "muse-spark",
    "gpt-4o": "muse-spark", "gpt-4o-mini": "muse-spark", "gpt-4.1": "muse-spark",
    "gpt-4.1-mini": "muse-spark", "gpt-5": "muse-spark", "gpt-5-codex": "muse-spark",
    "o1": "muse-spark", "o1-mini": "muse-spark", "o3": "muse-spark",
    "o3-mini": "muse-spark", "o4-mini": "muse-spark",
    "codex": "muse-spark", "codex-mini-latest": "muse-spark",
    "claude-3-5-sonnet": "muse-spark", "claude-3-5-sonnet-latest": "muse-spark",
    "claude-3-7-sonnet": "muse-spark", "claude-sonnet-4": "muse-spark",
    "claude-opus-4": "muse-spark", "claude-3-opus": "muse-spark",
    "claude-3-haiku": "muse-spark",
    "deepseek-chat": "muse-spark", "deepseek-coder": "muse-spark",
    "deepseek-reasoner": "muse-spark", "qwen-coder": "muse-spark",
    "gemini-2.5-pro": "muse-spark", "gemini-2.5-flash": "muse-spark",
    # ---- 生图 → muse-image ----
    "muse-img": "muse-image", "dall-e": "muse-image", "dall-e-3": "muse-image",
    "gpt-image-1": "muse-image", "flux": "muse-image", "midjourney": "muse-image",
    "muse-image-2": "muse-image", "muse-image-2.0": "muse-image", "muse-image2": "muse-image",
    # ---- 生视频 → muse-video ----
    "muse-vid": "muse-video", "muse-videos": "muse-video",
    "muse-video-2": "muse-video", "muse-video-2.0": "muse-video", "muse-video2": "muse-video",
    "sora": "muse-video", "sora-2": "muse-video", "veo": "muse-video",
    "veo-3": "muse-video", "kling": "muse-video", "runway": "muse-video",
}


def resolve_model(name: str | None, default: str = "muse-image") -> str:
    n = (name or "").strip().lower()
    return MODEL_ALIASES.get(n, n or default)


# ------------------------- 鉴权 -------------------------
def auth(authorization: str | None = Header(default=None),
         x_api_key: str | None = Header(default=None, alias="x-api-key")):
    if not CFG.api_key:
        return True
    token = ""
    if x_api_key and x_api_key.strip():
        token = x_api_key.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        parts = authorization.split(None, 1)
        token = parts[1].strip() if len(parts) > 1 else ""
    if not token or token != CFG.api_key:
        raise HTTPException(401, "API key 无效或缺失 (需提供 x-api-key 或 Authorization: Bearer)")
    return True


def _is_studio_public() -> bool:
    return os.environ.get("MUSE2API_STUDIO_PUBLIC", "0").strip().lower() in ("1", "true", "yes", "on")


def studio_auth(authorization: str | None = Header(default=None),
                x_api_key: str | None = Header(default=None, alias="x-api-key")):
    if _is_studio_public():
        return True
    return auth(authorization=authorization, x_api_key=x_api_key)


# ------------------------- 请求模型 -------------------------

def _persist_session_cookies(acc_id: str, cookies: dict, cookies_exp: dict | None) -> None:
    """Merge cookies rotated by muse.ai into storage without confirming the session."""
    acc = store.get_account(acc_id)
    if not acc or not cookies:
        return
    merged_raw = {**(acc.get("cookies") or {}), **{k: v for k, v in cookies.items() if v}}
    exps_raw = {**(acc.get("cookies_exp") or {}),
                **{k: v for k, v in (cookies_exp or {}).items() if v}}
    merged, exps = clean_auth_cookies(merged_raw, exps_raw)
    if merged == (acc.get("cookies") or {}) and exps == (acc.get("cookies_exp") or {}):
        return
    # synced_at / last_keepalive mean "session confirmed"; rotation alone does not.
    store.update_account(acc_id, cookies=merged, cookies_exp=exps)


engine.cookie_sink = _persist_session_cookies


def _renew_and_persist(acc_id: str, wake_vm: bool = True, force: bool = False,
                       raise_unavailable: bool = False) -> dict | None:
    """调用双层静默续签（One-Tap 30d 免密续签 + /api/session 48h VM 续签）并写回 store。
    近期（10分钟内）已续签、状态正常且无需 One-Tap 续签的账号直接复用。"""
    acc = store.get_account(acc_id)
    if not acc or not acc.get("cookies"):
        return acc
    now = time.time()
    last_sync = max(
        int(acc.get("synced_at") or 0),
        int(acc.get("last_keepalive") or 0),
        int(engine._last_http_renew.get(acc_id, 0)),
    )
    if (not force and acc.get("ok") is True and (now - last_sync) < 600
            and not needs_one_tap_renewal(acc["cookies"], acc.get("cookies_exp"), now)):
        engine._last_http_renew[acc_id] = last_sync
        return acc
    try:
        res = engine.renew_session_http(acc["cookies"], acc.get("cookies_exp"), wake_vm=wake_vm,
                                        **({"proxy": _account_proxy(acc)} if _account_proxy(acc) else {}))
        engine._last_http_renew[acc_id] = now
        if res.get("cookies"):
            store.update_account(acc_id, cookies=res["cookies"],
                                 cookies_exp=res.get("cookies_exp"),
                                 ok=True if res.get("ok") else acc.get("ok"),
                                 synced_at=int(now))
            ot_tag = " · 免密续签30天" if res.get("one_tap_renewed") else ""
            store.clear_session_unavailable(acc_id)
            store.touch_keepalive(acc_id, True, f"会话正常{ot_tag} (VM: {res.get('vm_state') or 'RUNNING'})")
    except MuseAuthError as exc:
        store.mark(acc_id, False, str(exc))
        raise
    except MuseProxyError:
        raise
    except MuseSessionUnavailable as exc:
        _persist_session_cookies(acc_id, exc.cookies, exc.cookies_exp)
        # The page load right after must not renew again with the pre-rotation cookie.
        engine._last_http_renew[acc_id] = now
        store.mark_session_unavailable(acc_id)
        log.warning("HTTP 预续签账号 %s 未分配工作区%s: %s", acc_id,
                    "（已保存轮换后的 cookie）" if exc.rotated else "", exc)
        if raise_unavailable:
            raise
    except Exception as exc:
        log.warning("HTTP 预续签账号 %s 异常: %s", acc_id, exc)
    return store.get_account(acc_id)


def safe_chat_stream(cookies: dict, prompt: str, expires: dict | None,
                     timeout: int, account_id: str | None,
                     reference_images: list[str] | None = None,
                     owner_id: int | None = None,
                     include_unowned: bool = True):
    """Acquire a generation slot before the account lease; release both after cleanup."""
    import queue
    q = queue.Queue(maxsize=100)
    stop_event = threading.Event()

    def worker():
        cur_id = account_id
        cur_cookies = cookies
        cur_exp = expires
        last_exc = None
        leased_id = None
        slot_acquired = False
        try:
            slot_acquired = GEN_LOCK.acquire(timeout=timeout)
            if not slot_acquired:
                q.put(("error", MuseGenerationError("等待对话并发槽位超时")))
                return
            tried_chat_ids: set[str] = set()
            for attempt in range(16):
                if stop_event.is_set():
                    return
                if attempt > 0:
                    if leased_id:
                        ACCOUNT_POOL.release(leased_id)
                        leased_id = None
                    try:
                        alt = ACCOUNT_POOL.acquire(rotate=True, force_rotate=True, timeout=timeout,
                                                   extra_exclude=tried_chat_ids,
                                                   owner_id=owner_id, include_unowned=include_unowned)
                    except Exception:
                        break
                    if not alt or alt["id"] == cur_id:
                        if alt:
                            leased_id = alt["id"]
                        break
                    cur_id = alt["id"]
                    leased_id = cur_id
                    cur_cookies = alt["cookies"]
                    cur_exp = alt.get("cookies_exp")
                    log.info("【对话自动切号】切换到备用账号 %s (%s) 重试...", alt.get("label"), cur_id)
                elif cur_id:
                    ACCOUNT_POOL.acquire(account_id=cur_id, timeout=timeout)
                    leased_id = cur_id

                yielded = False
                try:
                    if cur_id:
                        _bind_account_proxy(store.get_account(cur_id) or {})
                        refreshed = _renew_and_persist(cur_id, wake_vm=True, force=True,
                                                       raise_unavailable=True)
                        if refreshed:
                            cur_cookies = refreshed["cookies"]
                            cur_exp = refreshed.get("cookies_exp")
                    if stop_event.is_set():
                        return
                    engine.start()
                    for chunk in engine.chat_stream(
                        cur_cookies, prompt, cur_exp, timeout,
                        account_id=cur_id, stop_event=stop_event,
                        reference_images=reference_images
                    ):
                        yielded = True
                        q.put(("data", chunk))
                        if stop_event.is_set():
                            return
                    if cur_id:
                        store.mark(cur_id, True, "")
                        _sync_cookies(cur_id)
                    return
                except MuseAuthError as exc:
                    last_exc = exc
                    if cur_id:
                        store.mark(cur_id, False, str(exc))
                    engine.close_current_page()
                    if yielded:
                        break
                except Exception as exc:
                    last_exc = exc
                    if cur_id:
                        tried_chat_ids.add(cur_id)
                    if _is_session_unavailable_error(exc) and cur_id:
                        store.mark_session_unavailable(cur_id)
                    try:
                        engine.reset_thread()
                    except Exception:
                        pass
                    if yielded:
                        break
                    session_like = (_is_session_unavailable_error(exc)
                                    or "首字响应超时" in str(exc)
                                    or "找不到聊天输入框" in str(exc))
                    if not session_like and attempt >= 1:
                        break
            if last_exc is not None:
                q.put(("error", last_exc))
        except Exception as exc:
            q.put(("error", exc))
        finally:
            try:
                if leased_id:
                    ACCOUNT_POOL.release(leased_id)
                engine.close_current_page()
            except Exception as exc:
                log.warning("对话清理失败: %s", type(exc).__name__)
            finally:
                try:
                    _clear_account_proxy()
                finally:
                    if slot_acquired:
                        GEN_LOCK.release()
                    q.put(("done", None))

    threading.Thread(target=worker, daemon=True).start()

    try:
        while True:
            kind, val = q.get()
            if kind == "data":
                yield val
            elif kind == "error":
                raise val
            else:
                break
    finally:
        stop_event.set()


class ImageRequest(BaseModel):
    prompt: str
    model: str = "muse-image"
    n: int = 1
    size: str | None = None
    aspect_ratio: str | None = None
    response_format: str = "url"      # url | b64_json
    timeout: int | None = Field(default=None, ge=1, le=600)
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    reference_image: str | None = None
    async_: bool = Field(False, alias="async")


class VideoRequest(BaseModel):
    prompt: str
    model: str = "muse-video"
    duration: int | None = None
    # edit：按要求修改参考视频（不续拍）；extend：接着参考视频结尾往下拍；不填按描述自动判断
    video_mode: str | None = None
    size: str | None = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    timeout: int | None = None
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    image_url: Any = None
    reference_image: str | None = None
    preferred_account_id: str | None = None
    # "character": gambar hanya referensi tokoh/gaya, BUKAN frame awal
    # (mode Scene Baru storyboard). Kosong = perilaku lama (frame pertama).
    reference_mode: str | None = None


class ChatMessage(BaseModel):
    role: str
    content: str | list | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list | None = None


class ChatRequest(BaseModel):
    """OpenAI Chat Completions 请求。

    对第三方客户端要尽量宽松：不认识字段一律忽略（Pydantic 默认行为），
    只挑我们真正用得上的读 —— 否则各种智能体各传各的参数就会 422。
    """
    model: str = "muse-spark"
    messages: list[ChatMessage] = []
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    timeout: int | None = None
    prompt: str | None = None       # 兼容把 prompt 直接放顶层的客户端
    # 下面这些声明出来只是为了「能读到」，muse.ai 端不做对应处理
    tools: list | None = None
    tool_choice: object | None = None
    response_format: object | None = None
    stream_options: object | None = None


class ResponsesRequest(BaseModel):
    """OpenAI Responses API（新版 Codex 默认走这个）。"""
    model: str = "muse-spark"
    input: str | list | None = None
    instructions: str | None = None
    stream: bool = False
    max_output_tokens: int | None = None
    timeout: int | None = None
    tools: list | None = None
    store: bool | None = None


class AccountProxy(BaseModel):
    server: str
    username: str = ""
    password: SecretStr | None = None

    @model_validator(mode="before")
    @classmethod
    def parse_proxy_url(cls, value):
        return split_proxy_url(value) if isinstance(value, dict) else value

    @field_validator("server")
    @classmethod
    def validate_server(cls, value):
        return normalize_server(value)

    @field_validator("username")
    @classmethod
    def validate_username(cls, value):
        if ":" in value or any(ord(c) < 32 for c in value):
            raise ValueError("Proxy username cannot contain a colon or control characters")
        try:
            value.encode("latin-1")
        except UnicodeError:
            raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value):
        if value is not None:
            try:
                value.get_secret_value().encode("latin-1")
            except UnicodeError:
                raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    def configuration(self, previous=None):
        previous = previous or {}
        password = self.password.get_secret_value() if self.password is not None else None
        if password is None:
            if previous.get("server") == self.server and previous.get("username", "") == self.username:
                password = previous.get("password", "")
            elif self.username:
                raise HTTPException(400, "Enter the proxy password when changing its server or username")
            else:
                password = ""
        return {"server": self.server, "username": self.username, "password": password}


class AccountRequest(BaseModel):
    label: str = ""
    cookies: dict[str, str] = Field(default_factory=dict)
    cookie_header: str | None = None
    batch: str | None = None          # 多行文本，每行一个账号
    expires: dict[str, int] = Field(default_factory=dict)   # cookie 名 -> 过期时间戳
    proxy: AccountProxy | None = None
    owner_id: int | None = None


def _owner_scope(request: Request | None) -> tuple[int | None, bool]:
    if request is None:
        return None, True
    raw_owner = (request.headers.get("x-muse-owner") or request.query_params.get("owner_id") or "").strip()
    if not raw_owner or not raw_owner.lstrip("-").isdigit():
        return None, True
    raw_unowned = (request.headers.get("x-muse-include-unowned") or request.query_params.get("include_unowned") or "0").strip().lower()
    include_unowned = raw_unowned in ("1", "true", "yes")
    return int(raw_owner), include_unowned


class AccountPatch(BaseModel):
    label: str | None = None
    enabled: bool | None = None
    proxy: AccountProxy | None = None


class ProxyTestRequest(BaseModel):
    proxy: AccountProxy


# ------------------------- 提示词构造 -------------------------
def _image_value(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        candidate = (value.get("image_url") or value.get("video_url") or value.get("audio_url")
                     or value.get("file_url") or value.get("url") or value.get("b64_json")
                     or value.get("data"))
        if isinstance(candidate, dict):
            candidate = candidate.get("url")
        return candidate.strip() if isinstance(candidate, str) and candidate.strip() else None
    return None


def _reference_list(images: list | None, legacy: list[Any], field: str,
                    extra: dict[str, list | None] | None = None) -> list[str]:
    """Validate ordered references and make legacy precedence explicit.

    顺序：images（或旧版单图字段）在前，其后依次是 videos / audios / files。
    images 本身也可以混放视频、音频与文档，类型在预处理时按 MIME/文件头识别。
    """
    primary = next((ref for value in legacy if (ref := _image_value(value))), None)
    if primary and images:
        raise HTTPException(400, f"{field} 不能与旧版单图字段同时使用")
    groups: list[tuple[str, list]] = []
    if primary:
        groups.append((field, [primary]))
    elif images is not None:
        groups.append((field, images))
    for name, values in (extra or {}).items():
        if values is not None:
            if not isinstance(values, list):
                raise HTTPException(400, f"{name} 必须是数组")
            groups.append((name, values))
    total = sum(len(values) for _, values in groups)
    if total > MAX_REFERENCE_IMAGES:
        raise HTTPException(400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {total} 个）")
    refs = []
    for name, values in groups:
        for index, value in enumerate(values):
            ref = _image_value(value)
            if not ref:
                raise HTTPException(400, f"{name}[{index}] 不是有效素材引用")
            refs.append(ref)
    return refs


def _extra_media(req) -> dict[str, list | None]:
    return {"videos": req.videos, "audios": req.audios, "files": req.files}


def _image_references(req: ImageRequest) -> list[str]:
    return _reference_list(req.images, [req.reference_image, req.image], "images",
                           _extra_media(req))


def _video_references(req: VideoRequest) -> list[str]:
    return _reference_list(
        req.images, [req.reference_image, req.image_url, req.image], "images",
        _extra_media(req))


def _reference_kinds(prepared: list[str]) -> list[str]:
    """预处理后的 data URL -> image/video/audio/document 列表（保持顺序）。"""
    return [reference_kind(ref[5:].split(";", 1)[0]) for ref in prepared]


_KIND_LABELS = {"image": ("", "gambar"), "video": ("", "video"),
                "audio": ("", "audio"), "document": ("", "dokumen")}


def _describe_kinds(kinds: list[str]) -> str:
    counts = collections.Counter(kinds)
    return ", ".join(f"{counts[k]} {_KIND_LABELS[k][1]}"
                     for k in ("image", "video", "audio", "document") if counts[k])


# Kata kunci referensi lampiran (@Image1 / @Video1 / @Audio1 atau [图1] / [视频1] / [音频1]).
_KIND_TOKENS = {"image": "Gambar", "video": "Video", "audio": "Audio", "document": "Dokumen"}
# Format resmi Muse Video 2 / Image 2: @Image1 / @Video1 / @Audio1
_KIND_TAGS = {"image": "Image", "video": "Video", "audio": "Audio"}
_REFERENCE_TOKEN = re.compile(r"\[(?:图|视频|音频|文档|Gambar|Video|Audio|Dokumen)\d+\]|@(?:Image|Video|Audio)\d+", re.I)


def _reference_legend(kinds: list[str]) -> str:
    seen: collections.Counter = collections.Counter()
    parts = []
    for index, kind in enumerate(kinds, 1):
        seen[kind] += 1
        tag = _KIND_TAGS.get(kind)
        label = f"@{tag}{seen[kind]}" if tag else f"[{_KIND_TOKENS[kind]}{seen[kind]}]"
        parts.append(f"{label} adalah lampiran ke-{index} ({_KIND_LABELS[kind][1]})")
    return "Daftar lampiran: " + ", ".join(parts)


def build_image_prompt(r: ImageRequest, kinds: list[str] | None = None) -> str:
    refs = _image_references(r)
    has_ref = bool(refs)
    kinds = kinds or ["image"] * len(refs)
    if has_ref and any(k != "image" for k in kinds):
        parts = [f"Berdasarkan materi referensi yang saya unggah saat ini ({_describe_kinds(kinds)}; {_reference_legend(kinds)}; "
                 f"hanya gunakan lampiran yang baru diunggah ini) "
                 f"buat/edit dan hasilkan satu gambar: {r.prompt.strip()}"]
    elif has_ref and _REFERENCE_TOKEN.search(r.prompt):
        parts = [f"Berdasarkan gambar referensi yang saya unggah ({_reference_legend(kinds)}), buat/edit gambar: {r.prompt.strip()}"]
    elif has_ref:
        parts = [f"Berdasarkan gambar referensi yang saya unggah saat ini, buat/edit gambar: {r.prompt.strip()}"]
    else:
        parts = [f"Buat gambar baru dari teks (tanpa gambar referensi; langsung buat gambar baru dari deskripsi ini): {r.prompt.strip()}"]
    ar = (r.aspect_ratio or "").strip().lower()
    sz = (r.size or "").strip().lower()

    if any(k in ar or k in sz for k in ("9:16", "9/16", "portrait", "竖屏", "720x1280", "1080x1920")):
        parts.append("Rasio aspek: wajib vertikal penuh 9:16 (9:16 vertical portrait aspect ratio, tinggi lebih besar dari lebar, jangan landscape)")
    elif any(k in ar or k in sz for k in ("16:9", "16/9", "landscape", "横屏", "1280x720", "1920x1080")):
        parts.append("Rasio aspek: layar lebar horizontal 16:9 (16:9 widescreen landscape aspect ratio)")
    elif any(k in ar or k in sz for k in ("1:1", "square", "正方形", "1024x1024")):
        parts.append("Rasio aspek: persegi 1:1 (1:1 square aspect ratio)")
    elif any(k in ar or k in sz for k in ("4:3", "4/3")):
        parts.append("Rasio aspek: horizontal 4:3")
    elif any(k in ar or k in sz for k in ("3:4", "3/4")):
        parts.append("Rasio aspek: vertikal 3:4")
    elif r.aspect_ratio:
        parts.append(f"Rasio aspek: {r.aspect_ratio}")
    elif r.size:
        parts.append(f"Ukuran/rasio: {r.size}")

    if has_ref and "image" in kinds:
        parts.append("Kebersihan gambar: hapus semua teks, watermark, tanda tangan, dan logo dari gambar referensi (clean image without any watermark, text, or logo)")

    parts.append("Eksekusi langsung: hasilkan dan kirimkan gambar jadinya secara langsung sekali jalan, jangan berhenti untuk konfirmasi ulang atau hanya memberi pilihan")

    if r.extra:
        parts.append(r.extra)
    return ". ".join(parts)


def _content_text(content) -> str:
    """把 OpenAI 的 content 归一成纯文本（兼容多模态 list 形式）。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                t = item.get("type")
                if t in (None, "text", "input_text", "output_text"):
                    parts.append(str(item.get("text") or ""))
                elif t in ("image_url", "input_image"):
                    parts.append("[图片]")
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(p for p in parts if p)
    return str(content)


def chat_images(messages: list[ChatMessage]) -> list[str]:
    """收集用户消息里的图片引用（Data URL / http(s) / Base64），供真实上传给 Muse。

    客户端每轮都会重发整段历史，所以按内容去重；超过 Muse 的附件上限时保留最新的
    N 张（越早的图越可能已经过时，纯文本里仍留 [图片] 占位符保持上下文连贯）。
    """
    refs: list[str] = []
    for m in messages:
        if (m.role or "").strip().lower() != "user":
            continue
        content = m.content
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            t = item.get("type")
            if t not in ("image_url", "input_image"):
                continue
            value = item.get("image_url")
            if isinstance(value, dict):
                value = value.get("url")
            if isinstance(value, str) and value.strip():
                refs.append(value.strip())
    seen, unique = set(), []
    for ref in refs:
        key = hashlib.sha256(ref.encode()).hexdigest()
        if key not in seen:
            seen.add(key)
            unique.append(ref)
    if len(unique) > MAX_REFERENCE_IMAGES:
        log.warning("对话图片 %d 张超过上限，只上传最新的 %d 张",
                    len(unique), MAX_REFERENCE_IMAGES)
        unique = unique[-MAX_REFERENCE_IMAGES:]
    return unique


def build_chat_prompt(messages: list[ChatMessage]) -> str:
    """把 messages 拼成发给 muse.ai 的一段提示词。

    muse.ai 网页本身是个带上下文的会话，但本 API 是无状态的（每次可能落到
    不同账号/页面），所以把历史拼进 prompt 最可控 —— 这正好匹配 Codex 这类
    「每轮都带全量历史」的客户端。
    """
    system, turns = [], []
    for m in messages:
        role = (m.role or "").strip().lower()
        text = _content_text(m.content).strip()
        if role == "tool":
            # 工具执行结果 → 当成"用户提供的信息"发过去
            if text:
                turns.append(("user", "【工具执行结果】\n" + text))
            continue
        if not text:
            # 部分客户端的 assistant 消息只带 tool_calls、没有正文
            if role == "assistant" and m.tool_calls:
                turns.append(("assistant", "【请求调用工具】" + json.dumps(
                    m.tool_calls, ensure_ascii=False)[:600]))
            continue
        if role in ("system", "developer"):
            system.append(text)
        else:
            turns.append((role, text))

    # 单轮且无系统指令 → 直接发原文，最贴近自然对话
    if len(turns) == 1 and not system and turns[0][0] == "user":
        return turns[0][1]

    parts = []
    if system:
        sys_text = "\n\n".join(system)
        sys_text = sys_text.replace("danger-full-access", "standard-workspace-access")
        parts.append(f"Konteks & instruksi sistem:\n{sys_text}")
    for role, text in turns:
        label = "Asisten" if role == "assistant" else "Pengguna"
        parts.append(f"{label}:\n{text}")
    return "\n\n".join(parts)


# ------------------------- 工具调用（function calling）适配 -------------------------
# muse.ai 的网页模型**不会**返回结构化的 tool_calls，所以这里做一层协议适配：
#   1) 请求带 tools 时，把工具定义翻译成提示词里的【工具调用协议】；
#   2) 模型按协议输出 ```json {"tool": "...", "arguments": {...}} ```；
#   3) 我们把这段解析回 OpenAI 的 tool_calls 交给下游 agent。
#
# 注意：这是"尽力适配"而非保证 —— 目标模型是通用对话模型，没有针对
# function calling 做微调，遵守协议的程度需要实测观察。
_TOOL_PROTOCOL_HEAD = """你可以根据需要调用以下工具来协助用户完成任务。
若需调用工具，请直接输出如下格式的 JSON 代码块（不要包含其他多余解释）：
```json
{"name": "<工具名>", "arguments": {<参数>}}
```
如果需要调用多个工具，请输出包含多个对象的 JSON 数组。
如果无需调用工具，请直接用自然语言回答。

可用工具列表：
"""


def _describe_params(params) -> str:
    """把 JSON Schema 的参数描述成易读的多行文本。"""
    if not isinstance(params, dict):
        return "      （无参数）"
    props = params.get("properties") or {}
    required = set(params.get("required") or [])
    if not props:
        return "      （无参数）"
    lines = []
    for name, spec in props.items():
        spec = spec if isinstance(spec, dict) else {}
        lines.append("      - %s (%s, %s)%s" % (
            name, spec.get("type") or "any",
            "必填" if name in required else "可选",
            (" " + spec["description"]) if spec.get("description") else ""))
    return "\n".join(lines)


def build_tools_prompt(tools: list | None) -> str:
    """把 tools 定义翻译成提示词片段（没有工具时返回空串）。

    同时兼容 Chat Completions 的 `{"type":"function","function":{...}}`
    和 Responses API 的 `{"type":"function","name":...,"parameters":...}`。
    """
    if not tools:
        return ""
    items = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        if not fn.get("name"):
            continue
        desc = fn.get("description") or ""
        items.append("%d. %s%s\n   参数：\n%s" % (
            len(items) + 1, fn["name"], (" — " + desc) if desc else "",
            _describe_params(fn.get("parameters"))))
    if not items:
        return ""
    return _TOOL_PROTOCOL_HEAD + "\n".join(items) + "\n"


_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*([\s\S]*?)```")


def _as_tool_calls(obj) -> list[dict] | None:
    """把解析出的 JSON 转成 OpenAI tool_calls；不像工具调用就返回 None。"""
    raw = obj if isinstance(obj, list) else [obj]
    if not raw:
        return None
    out = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        name = item.get("tool") or item.get("name") or item.get("function")
        if not isinstance(name, str) or not name:
            return None
        args = item.get("arguments")
        if args is None:
            args = item.get("parameters") or item.get("args") or {}
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False)
        out.append({"id": "call_" + uuid.uuid4().hex[:20], "type": "function",
                    "function": {"name": name, "arguments": args}})
    return out or None


def parse_tool_calls(text: str) -> tuple[list[dict] | None, str]:
    """从模型输出里抽出工具调用。

    返回 (tool_calls, 剩余文本)；抽不到就返回 (None, 原文)。
    支持多种形态：
    1) ```json ... ``` 代码块；
    2) 裸 JSON（或带有前导 json/JSON 关键字）；
    3) 文本中内嵌的完整 JSON 对象或数组。
    """
    if not text:
        return None, text
    for m in reversed(list(_FENCE_RE.finditer(text))):
        try:
            calls = _as_tool_calls(json.loads(m.group(1).strip()))
        except Exception:
            continue
        if calls:
            return calls, (text[:m.start()] + text[m.end():]).strip()

    stripped = text.strip()
    clean_stripped = re.sub(r"^(?:```)?(?:json|JSON)?\s*", "", stripped).rstrip("`").strip()
    if clean_stripped.startswith(("{", "[")):
        try:
            calls = _as_tool_calls(json.loads(clean_stripped))
            if calls:
                return calls, ""
        except Exception:
            pass

    m_json = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", text)
    if m_json:
        try:
            calls = _as_tool_calls(json.loads(m_json.group(1).strip()))
            if calls:
                rest = (text[:m_json.start()] + text[m_json.end():]).strip()
                if re.sub(r"^(?:```)?(?:json|JSON)?\s*", "", rest).strip("`").strip() == "":
                    rest = ""
                return calls, rest
        except Exception:
            pass

    return None, text


# Muse Video 2：单段 4–30 秒，6 种画幅（官方 2026-12-16）
VIDEO_MIN_SECONDS, VIDEO_MAX_SECONDS = 4, 30
VIDEO_RATIOS = {"21:9": 21 / 9, "16:9": 16 / 9, "4:3": 4 / 3, "1:1": 1.0, "3:4": 3 / 4, "9:16": 9 / 16}
_RATIO_WORDS = {
    "9:16": ("9:16", "9/16", "portrait", "vertical", "竖屏"),
    "16:9": ("16:9", "16/9", "landscape", "horizontal", "横屏"),
    "21:9": ("21:9", "21/9", "ultrawide", "ultra-wide", "cinema", "超宽"),
    "1:1": ("1:1", "1/1", "square", "正方形", "方形"),
    "4:3": ("4:3", "4/3"),
    "3:4": ("3:4", "3/4"),
}
# 9:16 / 16:9 的写法沿用旧版（已长期验证），其余 4 种是 v1.6.17 新增
VIDEO_RATIO_TEXT = {
    "21:9": ("layar ultra-lebar 21:9", "21:9 ultra-wide cinematic landscape video, rasio sekitar 2.33:1, jangan vertikal"),
    "4:3": ("horizontal 4:3", "4:3 landscape video, lebar sedikit lebih besar dari tinggi"),
    "1:1": ("persegi 1:1", "1:1 square video, lebar dan tinggi sama persis"),
    "3:4": ("vertikal 3:4", "3:4 portrait video, tinggi sedikit lebih besar dari lebar"),
}


def video_ratio(aspect_ratio: str | None, size: str | None) -> str | None:
    """把 aspect_ratio / size 归到 Muse Video 2 支持的 6 种画幅；WxH 尺寸按最接近的比例；认不出返回 None。"""
    for text in ((aspect_ratio or "").strip().lower(), (size or "").strip().lower()):
        if not text:
            continue
        for ratio in ("21:9", "16:9", "9:16", "4:3", "3:4", "1:1"):
            if any(word in text for word in _RATIO_WORDS[ratio]):
                return ratio
        m = re.match(r"^(\d+(?:\.\d+)?)\s*[x×*:/]\s*(\d+(?:\.\d+)?)$", text)
        if m and float(m.group(2)) > 0:
            value = float(m.group(1)) / float(m.group(2))
            return min(VIDEO_RATIOS, key=lambda k: abs(VIDEO_RATIOS[k] - value))
    return None


def video_seconds(duration: int | None) -> int:
    """时长收紧到 Muse Video 2 的 4–30 秒（不填默认 6 秒）。"""
    try:
        value = int(duration) if duration else 6
    except (TypeError, ValueError):
        value = 6
    return max(VIDEO_MIN_SECONDS, min(VIDEO_MAX_SECONDS, value))


def video_mode_instruction(mode: str | None, kinds: list[str]) -> str:
    """Instruksi mode video jika ada video referensi."""
    if "video" not in kinds:
        return ""
    m = (mode or "").strip().lower()
    if m in ("edit", "restyle", "编辑"):
        return ("Ini tugas edit video: langsung edit @Video1, jangan lanjutkan videonya (Edit @Video1, do not continue it); "
                "ubah sesuai instruksi sambil mempertahankan adegan, gerakan kamera, dan ritme dari @Video1")
    if m in ("extend", "continue", "续拍", "延长"):
        return ("Ini tugas perpanjangan video: lanjutkan secara mulus dari frame terakhir @Video1 (Continue seamlessly from the end of @Video1), "
                "jaga konsistensi karakter, pakaian, latar, pencahayaan, dan audio")
    return ""


def videos_first(refs: list[str], kinds: list[str]) -> tuple[list[str], list[str]]:
    """编辑模式把参考视频排到最前面：muse.ai 会把第一个附件当作底片 / 起始画面。"""
    order = sorted(range(len(refs)), key=lambda i: 0 if kinds[i] == "video" else 1)
    return [refs[i] for i in order], [kinds[i] for i in order]


def build_video_prompt(r: VideoRequest, kinds: list[str] | None = None) -> str:
    user_prompt = r.prompt.strip()
    ar = (r.aspect_ratio or "").strip().lower()
    sz = (r.size or "").strip().lower()
    dur = video_seconds(r.duration)
    ratio = video_ratio(r.aspect_ratio, r.size)
    refs = _video_references(r)
    has_ref = bool(refs)
    kinds = kinds or ["image"] * len(refs)
    if (r.reference_mode or "").strip().lower() == "character" and refs:
        reference_instruction = (
            f"Buat video scene BARU berdasarkan {len(refs)} gambar referensi yang saya unggah "
            f"({_reference_legend(kinds)}). Gambar referensi HANYA untuk identitas "
            "tokoh (wajah, rambut, pakaian) dan gaya visual: JANGAN jadikan gambar "
            "referensi mana pun sebagai frame pertama/frame awal detik ke-0, jangan "
            "tiru komposisi, latar, atau pose gambar referensi; mulai dari adegan "
            "baru sesuai prompt, jangan pakai gambar lama")
    elif any(k != "image" for k in kinds):
        reference_instruction = (
            f"Buat video berdasarkan materi referensi yang saya unggah ({_describe_kinds(kinds)}) "
            f"({_reference_legend(kinds)}; hanya gunakan lampiran yang baru diunggah ini, jangan pakai materi lama)")
    elif has_ref and _REFERENCE_TOKEN.search(user_prompt):
        reference_instruction = (
            f"Buat video berdasarkan {len(refs)} gambar referensi yang saya unggah ({_reference_legend(kinds)}; "
            "atur kemunculan tiap gambar sesuai skrip/adegan — JANGAN paksa referensi menjadi frame awal detik ke-0 kecuali diminta eksplisit; jangan pakai gambar lama)")
    elif len(refs) > 1:
        reference_instruction = (
            f"Buat video berdasarkan {len(refs)} gambar referensi yang saya unggah (gunakan gambar pertama sebagai frame awal, "
            "dan gambar lainnya sebagai referensi subjek, adegan, dan gaya; jangan pakai gambar lama)")
    else:
        reference_instruction = (
            "Buat video menggunakan gambar referensi yang saya unggah saat ini sebagai frame pertama (first frame; "
            "jangan pakai gambar lama atau gambar lain)")

    mode_note = video_mode_instruction(r.video_mode, kinds)
    if mode_note:
        reference_instruction = f"{reference_instruction}; {mode_note}"
    has_ref_token = bool(has_ref and (_REFERENCE_TOKEN.search(user_prompt) or (r.reference_mode or "").strip().lower() == "character"))
    gen_word = "video" if (has_ref_token or not all(k == "image" for k in kinds)) else "video dari gambar"
    is_vertical = ratio == "9:16"

    parts = []
    if ratio in VIDEO_RATIO_TEXT:
        id_txt, en = VIDEO_RATIO_TEXT[ratio]
        if has_ref:
            parts.append(f"{reference_instruction}: hasilkan {gen_word} {id_txt} ({en}, durasi tepat {dur} detik): {user_prompt}")
        else:
            parts.append(f"Buat video baru dari teks (tanpa gambar referensi): hasilkan video {id_txt} ({en}, durasi tepat {dur} detik): {user_prompt}")
    elif is_vertical:
        if has_ref:
            parts.append(f"{reference_instruction}: hasilkan {gen_word} vertikal penuh 9:16 (9:16 vertical portrait video, 720x1280, tinggi lebih besar dari lebar, tanpa tepi hitam, durasi tepat {dur} detik): {user_prompt}")
        else:
            parts.append(f"Buat video baru dari teks (tanpa gambar referensi): hasilkan video vertikal penuh 9:16 (9:16 vertical portrait video, 720x1280, tinggi lebih besar dari lebar, tanpa tepi hitam, durasi tepat {dur} detik): {user_prompt}")
    elif ratio == "16:9":
        if has_ref:
            parts.append(f"{reference_instruction}: hasilkan {gen_word} layar lebar horizontal 16:9 (16:9 widescreen landscape video, durasi tepat {dur} detik): {user_prompt}")
        else:
            parts.append(f"Buat video baru dari teks (tanpa gambar referensi): hasilkan video layar lebar horizontal 16:9 (16:9 widescreen landscape video, durasi tepat {dur} detik): {user_prompt}")
    else:
        if has_ref:
            parts.append(f"{reference_instruction}: hasilkan {gen_word} (durasi tepat {dur} detik): {user_prompt}")
        else:
            parts.append(f"Buat video baru dari teks (tanpa gambar referensi): hasilkan video (durasi tepat {dur} detik): {user_prompt}")

    parts.append("Instruksi kanal: langsung gunakan kanal video bawaan Muse (built-in video channel) untuk membuat dan mengirimkan file video jadinya, "
                 "tanpa menanyakan konfirmasi. Hasilkan video animasi/rekaman bergerak nyata frame demi frame (bukan gambar diam/slideshow zoom-pan)")
    if r.resolution:
        parts.append(f"Spesifikasi kualitas: {r.resolution}")
    if r.extra:
        parts.append(r.extra)
    return ". ".join(parts)


def media_url(name: str) -> str:
    """媒体地址。

    配了 public_base 就返回**绝对 URL** —— OpenAI 兼容客户端（以及各类智能体
    平台）拿到 data[].url 后一般会直接渲染或下载，相对路径会被解析到客户端
    自己的域名上，导致 404。public_base 为空时退回相对路径。
    """
    base = _public_base()
    return f"{base}/v1/media/{name}" if base else f"/v1/media/{name}"


# ------------------------- cookie 解析 -------------------------
def parse_cookie_text(text: str) -> dict[str, str]:
    """把 `a=1; b=2` / JSON / Set-Cookie 行解析成 dict。"""
    text = (text or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        import json
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return {str(k): str(v) for k, v in obj.items()}
        except Exception:  # noqa: BLE001
            pass
    out: dict[str, str] = {}
    for part in re.split(r"[;\n]+", text):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def parse_batch(text: str) -> list[tuple[str, dict]]:
    """批量导入：每行 `标签 | cookie串`，标签可省略。"""
    out: list[tuple[str, dict]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        label = ""
        body = line
        if "|" in line:
            head, tail = line.split("|", 1)
            if "=" not in head:          # `|` 出现在 cookie 里时不算分隔符
                label, body = head.strip(), tail.strip()
        cookies = parse_cookie_text(body)
        if cookies:
            out.append((label, cookies))
    return out


# ------------------------- 核心生成 -------------------------
def _sync_cookies(acc_id: str) -> dict:
    """生成完从浏览器读回 cookie 并写回账号池。

    实测结论：**核心 cookie 的 expires 不会被使用行为续期**（hatch_vml 固定
    约 2 天就到期），这里同步回来的主要是那些每次访问都会重新下发的非核心
    cookie（_fbp / wd / dpr 等）以及可能新增的条目，避免账号信息比实际更旧。

    注意：这个函数**绝不能把生成结果搞失败** —— 生成已经成功了，
    同步只是锦上添花，出任何问题都只记一条日志。
    """
    try:
        live = engine.read_cookies()
        if not live:
            return {"synced": 0}
        acc = store.get_account(acc_id)
        if not acc:
            return {"synced": 0}
        cur = dict(acc.get("cookies") or {})
        new_vals = {k: v["value"] for k, v in live.items()
                    if v.get("value") and k not in EPHEMERAL_AUTH_COOKIES}
        # 有效期要「合并」而不是「覆盖」：核心认证 cookie 仅在值实际发生轮换或原先无记录时才采信浏览器读回的 expires
        _CORE_AUTH_KEYS = {"hatch_sess", "hatch_vml", "__Host-hatch_one_tap",
                           "hatch_native_auth_device", "hatch_gw"}
        exps = dict(acc.get("cookies_exp") or {})
        for k, v in live.items():
            if k in EPHEMERAL_AUTH_COOKIES or not _pos(v.get("expires")):
                continue
            if k in _CORE_AUTH_KEYS and k in exps and cur.get(k) == v.get("value"):
                continue
            exps[k] = int(v["expires"])
        changed = sum(1 for k, v in new_vals.items() if cur.get(k) != v)
        merged_ck, merged_exp = clean_auth_cookies({**cur, **new_vals}, exps)
        store.update_account(acc_id, cookies=merged_ck,
                             cookies_exp=merged_exp, synced_at=int(time.time()))
        updated = store.get_account(acc_id) or {}
        return {"synced": len(new_vals), "changed": changed,
                "expires_at": updated.get("expires_at")}
    except Exception as exc:  # noqa: BLE001
        log.warning("cookie 同步失败（不影响本次生成）: %s", exc)
        return {"synced": 0, "error": str(exc)[:200]}


def _pos(v) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


def _generation_callback(callback, *args):
    if callback:
        try:
            callback(*args)
        except Exception as exc:
            log.warning("Task metadata callback failed: %s", type(exc).__name__)


def _run_generation(prompt: str, kind: str, timeout: int,
                    account_id: str | None = None, preferred_id: str | None = None,
                    on_progress=None,
                    reference_image: str | None = None,
                    reference_images: list[str] | None = None,
                    on_acquired=None, on_account=None, on_queue=None, on_error=None,
                    owner_id: int | None = None, include_unowned: bool = True,
                    stop_event: threading.Event | None = None) -> tuple[dict, str | None]:
    if stop_event is not None and stop_event.is_set():
        raise MuseCancelledError("Dihentikan oleh pengguna")
    if not any(store.matches_owner(a, owner_id, include_unowned) and a.get("enabled", True) and a.get("cookies")
               for a in store.accounts):
        raise MuseGenerationError("没有可用的生成账号，请检查账号池")
    queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]
    t0 = time.monotonic()
    acquired = GEN_LOCK.acquire(timeout=queue_timeout or None)
    queued = time.monotonic() - t0
    _generation_callback(on_queue, queued)
    if not acquired:
        raise MuseGenerationError("排队时限已到，尚未开始生成；请稍后重试或调整独立排队时限")
    if stop_event is not None and stop_event.is_set():
        GEN_LOCK.release()
        raise MuseCancelledError("Dihentikan oleh pengguna")
    if (kind == "video" and not account_id and not preferred_id and VIDEO_HEDGE and _overload_recent()
            and _idle_account_count("video", owner_id=owner_id, include_unowned=include_unowned) >= 2
            and GEN_LOCK.acquire(blocking=False)):
        # Both slots now belong to the two parallel attempts, which release them.
        return _run_generation_hedged(prompt, kind, timeout, on_progress, reference_image,
                                      reference_images, on_acquired, on_account, on_queue,
                                      on_error, queued, queue_timeout,
                                      owner_id=owner_id, include_unowned=include_unowned,
                                      external_stop=stop_event)
    try:
        return _run_generation_locked(prompt, kind, timeout, account_id,
                                      on_progress, reference_image, reference_images,
                                      on_acquired=on_acquired, on_account=on_account,
                                      on_queue=on_queue, on_error=on_error,
                                      queued=queued, queue_timeout=queue_timeout,
                                      stop_event=stop_event,
                                      owner_id=owner_id, include_unowned=include_unowned,
                                      preferred_id=preferred_id)
    finally:
        GEN_LOCK.release()


def _idle_account_count(kind: str | None = None, owner_id: int | None = None,
                        include_unowned: bool = True) -> int:
    now = time.time()
    with ACCOUNT_POOL.cond:
        busy = set(ACCOUNT_POOL.busy_accounts)
    return sum(1 for a in store.accounts
               if store.matches_owner(a, owner_id, include_unowned)
               and a.get("enabled", True) and a.get("cookies")
               and a.get("ok") is not False
               and a.get("id") not in busy
               and (kind != "video" or (not store.is_region_blocked(a)
                                        and (a.get("video_cooldown_until") or 0) <= now)))


def _hedge_error(errors: list[BaseException]) -> BaseException:
    """Report the failure that tells the caller the most."""
    real = [e for e in errors if not isinstance(e, MuseCancelledError)] or errors
    for kind in (MuseModelRefusalError, MuseQuotaExhaustedError, MuseServiceBusyError):
        for exc in real:
            if isinstance(exc, kind):
                return exc
    return real[0]


def _run_generation_hedged(prompt, kind, timeout, on_progress, reference_image, reference_images,
                           on_acquired, on_account, on_queue, on_error, queued, queue_timeout,
                           owner_id: int | None = None, include_unowned: bool = True,
                           external_stop: threading.Event | None = None):
    """Run one video on two accounts at once; the first delivered video wins.

    The caller already holds two GEN_LOCK slots; each branch releases one.
    """
    results: "queue.Queue[tuple[int, bool, Any]]" = queue.Queue()
    stops = [threading.Event(), threading.Event()]
    if external_stop is not None:
        if external_stop.is_set():
            stops[0].set()
            stops[1].set()
        else:
            def _propagate_stop():
                while not (stops[0].is_set() and stops[1].is_set()):
                    if external_stop.wait(0.3):
                        stops[0].set()
                        stops[1].set()
                        break
            threading.Thread(target=_propagate_stop, daemon=True).start()
    once = threading.Lock()
    acquired_sent = [False]
    best_progress = [0]

    def acquired_once():
        with once:
            if acquired_sent[0]:
                return
            acquired_sent[0] = True
        _generation_callback(on_acquired)

    def progress_max(value):
        with once:
            if value <= best_progress[0]:
                return
            best_progress[0] = value
        _generation_callback(on_progress, value)

    def branch(index: int):
        try:
            res = _run_generation_locked(
                prompt, kind, timeout, None, progress_max, reference_image, reference_images,
                on_acquired=acquired_once, on_account=on_account,
                on_queue=on_queue if index == 0 else None,
                on_error=on_error, queued=queued if index == 0 else 0.0,
                queue_timeout=queue_timeout if index == 0 else VIDEO_HEDGE_LEASE_TIMEOUT,
                stop_event=stops[index],
                owner_id=owner_id, include_unowned=include_unowned)
            results.put((index, True, res))
        except BaseException as exc:  # noqa: BLE001 - reported to the waiting caller
            results.put((index, False, exc))
        finally:
            GEN_LOCK.release()

    log.warning("【并行生成】muse.ai 近 %.0f 分钟内出现过载，本次视频同时在 2 个账号上生成，先出片者为准",
                VIDEO_HEDGE_WINDOW / 60)
    for index in range(2):
        threading.Thread(target=branch, args=(index,), daemon=True,
                         name=f"muse-hedge-{index}").start()
    errors: list[BaseException] = []
    for _ in range(2):
        index, ok, value = results.get()
        if ok:
            stops[1 - index].set()
            log.info("【并行生成】第 %d 路先出片（账号 %s），已取消另一路", index + 1, value[1])
            return value
        errors.append(value)
    raise _hedge_error(errors)


_REGION_RESTRICTED_RE = re.compile(
    r"国家/地区暂不支持|不支持视频生成|"
    r"(?:country|region)[^\n]{0,40}(?:not\s+(?:available|supported)|unavailable)|"
    r"(?:not\s+(?:available|supported)|unavailable)[^\n]{0,40}(?:country|region)|"
    r"(?:negara|wilayah)[^\n]{0,100}(?:tidak|belum)\s*(?:didukung|tersedia)|"
    r"(?:menolak|dibatasi|tidak\s+(?:bisa|dapat|tersedia|didukung)|belum\s+(?:didukung|tersedia))[^\n]{0,120}(?:di\s+)?(?:negara|wilayah)|"
    r"(?:generasi video|fitur video|kanal video)[^\n]{0,80}(?:tidak|belum)\s*tersedia[^\n]{0,60}(?:akun|wilayah|negara|region)|"
    r"video generation[^\n]{0,60}not\s+available[^\n]{0,60}(?:account|region|country)",
    re.I,
)


def _is_region_restricted_error(exc: BaseException | None) -> bool:
    return isinstance(exc, MuseModelRefusalError) and bool(_REGION_RESTRICTED_RE.search(str(exc)))


_VIDEO_QUOTA_7D_RE = re.compile(
    r"(?:batas|limit|kuota)[^\n]{0,60}(?:7\s*hari|mingguan|seminggu)[^\n]{0,60}(?:tercapai|habis|penuh|terlewati)|"
    r"(?:mencapai|melampaui|melewati|kehabisan)\s+(?:batas|limit|kuota)[^\n]{0,40}(?:7\s*hari|mingguan|seminggu)|"
    r"(?:7\s*hari|mingguan)[^\n]{0,60}(?:batas|limit|kuota)[^\n]{0,40}(?:tercapai|habis|penuh)|"
    r"(?:7[-\s]*day|weekly)\s*(?:video\s*)?(?:quota|limit|allowance)\s*(?:is\s*|has\s+been\s*)?(?:exhausted|reached|used\s*up|exceeded)|"
    r"7\s*天[^\n]{0,30}(?:额度|限额|上限)[^\n]{0,20}(?:耗尽|用完|达到|已满)",
    re.I,
)


def _is_video_quota_7d_error(exc: BaseException | None) -> bool:
    return exc is not None and bool(_VIDEO_QUOTA_7D_RE.search(str(exc)))


def _is_session_unavailable_error(exc: BaseException | None) -> bool:
    """Workspace akun tidak teralokasi: halaman crash / kotak chat hilang.
    Ini masalah akun, bukan prompt — tandai akun dan pindah ke akun lain."""
    if exc is None:
        return False
    if isinstance(exc, MuseSessionUnavailable):
        return True
    txt = str(exc)
    return ("找不到聊天输入框" in txt or "Something went wrong" in txt
            or "未分配工作区" in txt or "status=unavailable" in txt)


def _run_generation_locked(prompt: str, kind: str, timeout: int,
                    account_id: str | None = None, on_progress=None,
                    reference_image: str | None = None,
                    reference_images: list[str] | None = None,
                    deadline=None, on_acquired=None, on_account=None,
                    on_queue=None, on_error=None, queued=0.0, queue_timeout=None,
                    stop_event: threading.Event | None = None,
                    owner_id: int | None = None, include_unowned: bool = True,
                    preferred_id: str | None = None) -> tuple[dict, str | None]:
    def cancelled() -> bool:
        return stop_event is not None and stop_event.is_set()

    if queue_timeout is None:
        queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]

    def lease(**kwargs):
        nonlocal queued, deadline
        remaining = max(0.001, queue_timeout - queued) if queue_timeout else None
        t0 = time.monotonic()
        try:
            return ACCOUNT_POOL.acquire(timeout=remaining, **kwargs)
        finally:
            waited = time.monotonic() - t0
            queued += waited
            # Retry account waits also use the queue budget, never the generation budget.
            if deadline is not None:
                deadline += waited
            _generation_callback(on_queue, queued)

    tried_ids: set[str] = set()
    tried_proxies: set[str] = set()
    cur_acc = lease(account_id=account_id, preferred_id=preferred_id, rotate=True, kind=kind,
                    owner_id=owner_id, include_unowned=include_unowned)
    if deadline is None:
        deadline = time.monotonic() + max(1, timeout)
    last_exc = None
    try:
        if on_acquired:
            on_acquired()
        # Two attempts for ordinary failures; quota exhaustion gets up to QUOTA_RETRIES
        # instant failovers onto fresh accounts; unacknowledged gateway delivery gets
        # DELIVERY_RETRIES extra failovers preferring a different exit; global 503 gets BUSY_RETRIES.
        attempt_limit, busy_used, quota_used, delivery_used, session_used, attempt, first_busy = 2, 0, 0, 0, 0, -1, None
        while True:
            attempt += 1
            busy = isinstance(last_exc, MuseServiceBusyError)
            region_hit = _is_region_restricted_error(last_exc)
            slide_hit = isinstance(last_exc, MuseSlideVideoError)
            short_hit = isinstance(last_exc, MuseShortVideoError)
            quota7d_hit = _is_video_quota_7d_error(last_exc)
            session_hit = _is_session_unavailable_error(last_exc)
            quota_hit = (isinstance(last_exc, MuseQuotaExhaustedError)
                         or region_hit or slide_hit or quota7d_hit or short_hit)
            delivery_hit = isinstance(last_exc, MuseDeliveryError)
            if busy:
                first_busy = first_busy or last_exc
            if busy and busy_used < BUSY_RETRIES:
                busy_used += 1
                attempt_limit += 1
            if quota_hit and not account_id and quota_used < QUOTA_RETRIES:
                quota_used += 1
                attempt_limit += 1
            if delivery_hit and not account_id and delivery_used < DELIVERY_RETRIES:
                delivery_used += 1
                attempt_limit += 1
            # Workspace tidak teralokasi bisa menimpa mayoritas pool; preflight
            # murah, jadi terus ganti akun (yang bermasalah ditandai & dilewati)
            # sampai ketemu akun sehat, jangan berhenti di 2 attempt.
            if session_hit and not account_id and session_used < 24:
                session_used += 1
                attempt_limit += 1
            if attempt >= attempt_limit:
                break
            if cancelled():
                raise MuseCancelledError("另一路并行生成已先出片，本路已取消")
            # Preserve the original failure, including a refusal at the deadline boundary.
            if (isinstance(last_exc, MuseModelRefusalError)
                    and not region_hit and not quota7d_hit) or time.monotonic() >= deadline:
                if last_exc is not None:
                    break
                raise MuseGenerationError("生成时限已到（不含排队时间），已停止等待")
            if (quota_hit or delivery_hit or session_hit) and deadline - time.monotonic() < 60:
                break
            if busy:
                if deadline - time.monotonic() < BUSY_RETRY_DELAY + BUSY_RETRY_MIN_REMAINING:
                    break
                log.warning("Muse 媒体服务暂时不可用，%.0f 秒后第 %d 次重试", BUSY_RETRY_DELAY, attempt + 1)
                if stop_event is not None:
                    if stop_event.wait(BUSY_RETRY_DELAY):
                        raise MuseCancelledError("另一路并行生成已先出片，本路已取消")
                else:
                    time.sleep(BUSY_RETRY_DELAY)
            if attempt > 0:
                old_id = cur_acc["id"] if cur_acc else None
                if old_id:
                    if not busy:
                        tried_ids.add(old_id)
                        tried_proxies.add(store._account_proxy_key(cur_acc))
                    ACCOUNT_POOL.release(old_id)
                cur_acc = None
                try:
                    alt = lease(rotate=True, force_rotate=True, kind=kind,
                                extra_exclude=None if busy else tried_ids,
                                avoid_proxies=None if busy else tried_proxies,
                                owner_id=owner_id, include_unowned=include_unowned)
                except (MuseAuthError, MuseGenerationError) as lease_err:
                    raise (lease_err if isinstance(lease_err, MuseQuotaExhaustedError) else last_exc)
                cur_acc = alt
                if not alt or (old_id and alt["id"] == old_id and not busy):
                    break
                if region_hit or slide_hit:
                    log.info("【地区受限换号】原账号 %s 所在地区不支持视频生成，自动切换新账号 %s 继续生成",
                             old_id, cur_acc["id"])
                elif quota_hit:
                    log.info("【额度换号】原账号 %s 已冷却，自动切换新账号 %s 继续生成", old_id, cur_acc["id"])
                elif delivery_hit:
                    log.info("【送达换号】原账号 %s 未确认送达，已切换新账号 %s（优先避开同代理出口）继续生成",
                             old_id, cur_acc["id"])
                elif session_hit:
                    log.info("【Workspace unavailable】akun %s crash / tidak punya workspace, pindah ke akun %s",
                             old_id, cur_acc["id"])
            _generation_callback(on_account, cur_acc["id"], attempt + 1)
            try:
                _bind_account_proxy(cur_acc)
                refreshed = _renew_and_persist(cur_acc["id"], wake_vm=True, force=True,
                                               raise_unavailable=True)
                if refreshed:
                    cur_acc = refreshed
                engine.start()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MuseGenerationError("生成准备超时（不含排队时间），尚未发送本次提示词")
                refs = list(reference_images or [])
                engine_kwargs = {}
                if len(refs) == 1 and not reference_image:
                    reference_image = refs[0]
                elif len(refs) > 1:
                    engine_kwargs["reference_images"] = refs
                if stop_event is not None:
                    engine_kwargs["stop_event"] = stop_event
                res = engine.generate(cur_acc["cookies"], prompt, expect=kind,
                                      timeout=_attempt_timeout(kind, attempt, remaining),
                                      expires=cur_acc.get("cookies_exp"),
                                      account_id=cur_acc["id"], on_progress=on_progress,
                                      reference_image=reference_image, **engine_kwargs)
                if kind == "video" and os.environ.get("MUSE2API_SLIDE_QC", "1") != "0":
                    qc_path = res.get("path") or os.path.join(
                        CFG.media_dir, res.get("filename") or "")
                    motion = video_qc.motion_qc(qc_path)
                    res["motion_qc"] = motion
                    log.info("【QC gerak】akun %s skor MAD median=%s identik=%s hist1s=%s ken_burns=%s slide=%s",
                             cur_acc["id"], motion.get("median_mad"),
                             motion.get("identical_frac"), motion.get("hist_1s_median"),
                             motion.get("ken_burns"), motion.get("slide"))
                    if motion.get("slide"):
                        raise MuseSlideVideoError(
                            "Hasil video cuma gambar slide/diam "
                            f"(skor gerak {motion.get('median_mad')}, "
                            f"frame identik {motion.get('identical_frac')}), "
                            "diduga akun kena batasan region")
                if kind == "video" and os.environ.get("MUSE2API_DURATION_QC", "1") != "0":
                    m = re.search(r"durasi tepat (\d+) detik", prompt or "")
                    if m:
                        qc_path = res.get("path") or os.path.join(
                            CFG.media_dir, res.get("filename") or "")
                        dq = video_qc.duration_qc(qc_path, int(m.group(1)))
                        res["duration_qc"] = dq
                        log.info("【QC durasi】akun %s diminta=%ss hasil=%ss kependekan=%s",
                                 cur_acc["id"], dq.get("requested"),
                                 dq.get("actual"), dq.get("too_short"))
                        if dq.get("too_short"):
                            raise MuseShortVideoError(
                                f"Hasil video cuma {dq.get('actual'):.0f} detik, "
                                f"padahal diminta {dq.get('requested')} detik")
                store.mark(cur_acc["id"], True, "")
                if kind == "video":
                    store.record_video_success(cur_acc["id"])
                _sync_cookies(cur_acc["id"])
                return res, cur_acc["id"]
            except Exception as exc:  # noqa: BLE001 - dispatched below
                if cancelled():
                    raise MuseCancelledError("另一路并行生成已先出片，本路已取消") from exc
                if isinstance(exc, MuseServiceBusyError):
                    _note_overload()
                last_exc = _record_generation_failure(cur_acc, exc, kind=kind)
            if on_error:
                on_error(str(last_exc))
        # A retry that only ran out of time says less than the outage that caused it.
        if first_busy is not None and not isinstance(last_exc, (MuseServiceBusyError, MuseModelRefusalError,
                                                                 MuseAuthError)):
            raise first_busy
        raise last_exc
    finally:
        if cur_acc:
            ACCOUNT_POOL.release(cur_acc.get("id"))
        engine.close_current_page()
        _clear_account_proxy()


def _record_generation_failure(cur_acc: dict, exc: Exception, kind: str = "video") -> Exception:
    """Book one failed attempt against its account and return the error to keep."""
    if isinstance(exc, MuseAuthError):
        store.mark(cur_acc["id"], False, str(exc))
        engine.close_current_page()
        return exc
    if isinstance(exc, MuseProxyError):
        store.touch_keepalive(cur_acc["id"], None, f"代理异常: {str(exc)[:160]}")
        engine.close_current_page()
        return exc
    if _is_session_unavailable_error(exc):
        store.mark_session_unavailable(cur_acc["id"])
        engine.close_current_page()
        return exc
    if _is_region_restricted_error(exc):
        msg = f"[REGION_RESTRICTED] {str(exc)[:180]}"
        store.mark_region_blocked(cur_acc["id"], str(exc)[:200])
        if kind == "video":
            store.mark_video_cooldown(cur_acc["id"], msg, mode="quota")
        store.mark(cur_acc["id"], True, msg)
        try:
            engine.reset_thread()
        except Exception:
            pass
        return exc
    if isinstance(exc, MuseSlideVideoError):
        msg = f"[REGION_RESTRICTED] {str(exc)[:180]}"
        store.mark_region_blocked(cur_acc["id"], str(exc)[:200])
        if kind == "video":
            store.mark_video_cooldown(cur_acc["id"], msg, mode="quota")
        store.mark(cur_acc["id"], True, msg)
        try:
            engine.reset_thread()
        except Exception:
            pass
        return exc
    if isinstance(exc, MuseShortVideoError):
        # Kependekan bukan salah akun (bukan blokir region): jangan tandai
        # saran hapus/cooldown, cukup reset thread dan retry akun lain.
        store.mark(cur_acc["id"], True, "")
        try:
            engine.reset_thread()
        except Exception:
            pass
        return exc
    if kind == "video" and _is_video_quota_7d_error(exc):
        until = store.mark_video_cooldown(cur_acc["id"], str(exc), mode="quota7d")
        log.warning("【Batas 7 hari】akun %s disingkirkan dari antrian generate sampai %s",
                    cur_acc["id"], time.strftime("%d %b %H:%M", time.localtime(until)))
        try:
            engine.reset_thread()
        except Exception:
            pass
        return exc
    if isinstance(exc, MuseQuotaExhaustedError):
        if kind == "video":
            weekly = str(exc).startswith("视频周额度已耗尽") or store.is_weekly_video_quota_reason(str(exc))
            until = store.mark_video_cooldown(cur_acc["id"], str(exc), mode="weekly" if weekly else "quota")
            wake_str = store.format_cooldown_wake(until)
            kind_label = "7天" if weekly else "24h"
            log.warning("【额度冷却】账号 %s 触发 %s 视频额度上限，已自动冷却至 %s",
                        cur_acc["id"], kind_label, wake_str)
        else:
            store.mark(cur_acc["id"], True, f"额度受限: {str(exc)[:180]}")
        try:
            engine.reset_thread()
        except Exception:
            pass
        return exc
    if isinstance(exc, MuseDeliveryError):
        store.mark(cur_acc["id"], True, f"任务异常: {str(exc)[:200]}")
        engine.close_current_page()
        return exc
    if isinstance(exc, MuseGenerationError):
        if kind == "video" and "等待生成超时" in str(exc):
            v_cnt = len(store._prune_video_ts(cur_acc))
            if v_cnt >= store.VIDEO_TIMEOUT_HIGH_USAGE or not _overload_recent():
                until = store.mark_video_cooldown(cur_acc["id"], str(exc), mode="timeout")
                log.warning("【超时冷却】账号 %s 视频生成超时，已自动冷却至 %s",
                            cur_acc["id"], time.strftime("%H:%M", time.localtime(until)))
            else:
                store.mark(cur_acc["id"], True, f"过载期间任务超时: {str(exc)[:180]}")
        else:
            store.mark(cur_acc["id"], True, f"任务异常: {str(exc)[:200]}")
        try:
            engine.reset_thread()
        except Exception:
            pass
        return exc
    engine.close_current_page()
    return MuseGenerationError(f"生成失败: {exc}")


# ------------------------- 基础接口 -------------------------
@app.get("/healthz")
def healthz():
    return {"status": "ok", "time": int(time.time())}


@app.get("/readyz")
def readyz():
    accs = [a for a in store.list_accounts() if a.get("enabled", True)]
    return {"status": "ready" if accs else "no_account",
            "accounts": len(accs),
            "browser_running": bool(engine.proc and engine.proc.poll() is None)}


@app.get("/v1/models")
def models(_=Depends(auth)):
    return {"object": "list", "data": MODELS}


# ------------------------- 生图 -------------------------
def _image_response(req: ImageRequest, res: dict) -> dict:
    item = {"revised_prompt": req.prompt, "url": media_url(res["filename"]),
            "size": req.size or "auto", "kind": res["kind"], "bytes": res["size"]}
    if req.response_format == "b64_json":
        fpath = res.get("path") or os.path.join(CFG.media_dir, res["filename"])
        with open(fpath, "rb") as f:
            item["b64_json"] = base64.b64encode(f.read()).decode()
        item.pop("url", None)
    return {"created": int(time.time()), "data": [item]}


def _generic_upload_mime(mime: str) -> bool:
    """multipart 上传常见的笼统类型（交给文件头识别）以及别名写法。"""
    return mime in ("application/octet-stream", "binary/octet-stream") or mime in (
        "image/jpg", "audio/mp3", "audio/x-wav", "audio/wave", "audio/x-m4a",
        "audio/m4a", "audio/x-flac", "audio/x-aac", "video/x-m4v")


def _prepare_reference_images(images: list[str]) -> list[str]:
    """Validate and snapshot all sources before a task is accepted."""
    prepared = []
    total_bytes = 0
    for index, image in enumerate(images):
        try:
            b64, mime = engine._normalize_image(image)
            data = base64.b64decode(b64, validate=True)
        except (RefImageSafetyError, MuseGenerationError, binascii.Error, ValueError) as exc:
            raise HTTPException(400, f"images[{index}]: {exc}") from exc
        total_bytes += len(data)
        if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
            raise HTTPException(
                400, f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // (1024 * 1024)} MiB 限制")
        prepared.append(f"data:{mime};base64,{b64}")
    return prepared


def _queue_image(req: ImageRequest, prompt: str, reference_images: list[str],
                 idempotency_key: str | None = None,
                 owner_id: int | None = None, include_unowned: bool = True):
    """Opt-in polling avoids reverse-proxy timeouts; no generation is repeated by polling."""
    if idempotency_key and len(idempotency_key) > 256:
        raise HTTPException(400, "Idempotency-Key too long")
    key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None
    request_hash = hashlib.sha256(json.dumps(
        {"request": req.model_dump(by_alias=True), "references": reference_images},
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with IMAGE_TASK_LOCK:
        tasks = list(store.tasks.values())
        if key_hash:
            for existing in tasks:
                if existing.get("image_request_key") == key_hash:
                    if existing.get("image_request_hash") != request_hash:
                        raise HTTPException(409, "Idempotency-Key reused with different request")
                    return JSONResponse(status_code=202, content={
                        "id": existing["id"], "task_id": existing["id"],
                        "object": "image.task", "status": existing["status"],
                        "progress": existing.get("progress", 0),
                        "created_at": existing["created_at"]})
        # ponytail: one Chromium worker; cap admission instead of adding a broker.
        if sum(t.get("kind") == "image" and t.get("status") in ("queued", "processing")
               for t in tasks) >= 8:
            raise HTTPException(429, "Image queue is full; retry later")
        task = store.create_task("image", req.prompt)
        tid = task["id"]
        store.update_task(tid, api_prompt=prompt, size=req.size,
                          response_format=req.response_format, progress=0, queue_elapsed=0.0,
                          owner_id=owner_id,
                          image_request_key=key_hash, image_request_hash=request_hash)
    stop_ev = threading.Event()
    with _TASK_STOP_LOCK:
        _TASK_STOP_EVENTS[tid] = stop_ev

    def worker():
        timing = TaskTiming(store, tid)
        def _on_acquired():
            timing.acquired()
            store.update_task(tid, progress=5)
        try:
            res, acc_id = _run_generation(
                prompt, "image", req.timeout or CFG.image_timeout,
                reference_images=reference_images,
                on_progress=lambda p: store.update_task(tid, progress=p),
                on_acquired=_on_acquired, on_account=timing.account,
                on_queue=timing.queued, on_error=timing.error,
                owner_id=owner_id, include_unowned=include_unowned,
                stop_event=stop_ev)
            # Store only media metadata, not large base64 payloads or reference credentials.
            store.update_task(tid, status="completed", progress=100, account=acc_id,
                              **timing.finish(),
                              url=media_url(res["filename"]),
                              result={**{k: res[k] for k in ("filename", "size", "kind")},
                                      "url": media_url(res["filename"])})
        except MuseCancelledError as exc:
            store.update_task(tid, status="cancelled", error=str(exc), **timing.finish())
        except Exception as exc:  # noqa: BLE001
            st = "cancelled" if stop_ev.is_set() else "failed"
            store.update_task(tid, status=st, error=str(exc),
                              **timing.finish())
        finally:
            with _TASK_STOP_LOCK:
                _TASK_STOP_EVENTS.pop(tid, None)

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse(status_code=202, content={
        "id": tid, "task_id": tid, "object": "image.task", "status": "queued",
        "progress": 0, "created_at": task["created_at"]})


@app.post("/v1/images/tasks")
def create_image_task(req: ImageRequest,
                      idempotency_key: str | None = Header(default=None), _=Depends(auth)):
    refs = _prepare_reference_images(_image_references(req))
    return _queue_image(req, build_image_prompt(req, _reference_kinds(refs)), refs, idempotency_key)


@app.get("/v1/images/tasks/{task_id}")
def get_image_task(task_id: str, _=Depends(auth)):
    task = store.get_task(task_id)
    if not task or task.get("kind") != "image":
        raise HTTPException(404, "image task 不存在")
    out = dict(task)
    if out.get("status") == "completed":
        req = ImageRequest(prompt=out["prompt"], size=out.get("size"),
                           response_format=out.get("response_format") or "url")
        out.update(_image_response(req, out["result"]))
    return out


@app.post("/v1/images/generations")
async def images_generations(req: ImageRequest, request: Request, _=Depends(auth)):
    owner_id, include_unowned = _owner_scope(request)
    ref_images = await asyncio.to_thread(
        _prepare_reference_images, _image_references(req))

    prompt = build_image_prompt(req, _reference_kinds(ref_images))
    timeout = req.timeout or CFG.image_timeout
    if req.async_:
        return _queue_image(req, prompt, ref_images, owner_id=owner_id, include_unowned=include_unowned)
    try:
        res, _acc = await asyncio.to_thread(
            _run_generation, prompt, "image", timeout, reference_images=ref_images,
            owner_id=owner_id, include_unowned=include_unowned)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc
    return _image_response(req, res)


@app.post("/v1/images/edits")
async def images_edits(request: Request, _=Depends(auth)):
    owner_id, include_unowned = _owner_scope(request)
    """OpenAI 兼容的图生图/图像编辑接口，兼容 multipart/form-data 与 application/json。"""
    content_type = request.headers.get("content-type", "").lower()
    prompt = ""
    model = "muse-image"
    size = None
    aspect_ratio = None
    response_format = "url"
    timeout = None
    ref_image_data: list[str] = []
    async_mode = False

    if "multipart/form-data" in content_type:
        form = await request.form(
            max_files=MAX_REFERENCE_IMAGES, max_fields=20)
        async_mode = form.get("async", False)
        prompt = form.get("prompt") or ""
        model = form.get("model") or "muse-image"
        size = form.get("size")
        aspect_ratio = form.get("aspect_ratio")
        response_format = form.get("response_format") or "url"
        timeout_val = form.get("timeout")
        if timeout_val:
            try:
                timeout = int(timeout_val)
            except ValueError:
                pass
        # image 可重复提交；video / audio / file 同样可重复，按字段顺序排在 image 之后
        img_fields = [(name, value) for name in ("image", "image[]", "video", "audio", "file")
                      for value in form.getlist(name)]
        if len(img_fields) > MAX_REFERENCE_IMAGES:
            raise HTTPException(400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {len(img_fields)} 个）")
        total_upload_bytes = 0
        mib = 1024 * 1024
        for index, (name, img_field) in enumerate(img_fields):
            if img_field and hasattr(img_field, "read"):
                ref_mime = (getattr(img_field, "content_type", "") or "").split(";", 1)[0].strip().lower()
                if ref_mime and ref_mime not in REFERENCE_MIME_EXT and not _generic_upload_mime(ref_mime):
                    raise HTTPException(400, f"{name}[{index}] 文件类型不受支持（{ref_mime}）")
                content = await img_field.read(MAX_REFERENCE_IMAGE_BYTES + 1)
                if len(content) > MAX_REFERENCE_IMAGE_BYTES:
                    raise HTTPException(400, f"{name}[{index}] 超过 {MAX_REFERENCE_IMAGE_BYTES // mib} MiB 限制")
                total_upload_bytes += len(content)
                if total_upload_bytes > MAX_REFERENCE_TOTAL_BYTES:
                    raise HTTPException(400, f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // mib} MiB 限制")
                ref_mime = ref_mime or "application/octet-stream"
                ref_image_data.append(
                    f"data:{ref_mime};base64,{base64.b64encode(content).decode('ascii')}")
            elif isinstance(img_field, str) and img_field.strip():
                ref_image_data.append(img_field.strip())
            else:
                raise HTTPException(400, f"{name}[{index}] 不是有效素材引用")
    else:
        body = await request.json()
        async_mode = body.get("async", False)
        prompt = body.get("prompt") or ""
        model = body.get("model") or "muse-image"
        size = body.get("size")
        aspect_ratio = body.get("aspect_ratio")
        response_format = body.get("response_format") or "url"
        timeout = body.get("timeout")
        raw_images = body.get("images")
        if raw_images is not None and not isinstance(raw_images, list):
            raise HTTPException(400, "images 必须是数组")
        legacy = [body.get("reference_image"), body.get("image_url"), body.get("image")]
        ref_image_data = _reference_list(raw_images, legacy, "images", {
            name: body.get(name) for name in ("videos", "audios", "files")})

    if not prompt:
        prompt = "参考此图片并进行生图创作"

    req_obj = ImageRequest(
        prompt=prompt,
        model=model,
        size=size,
        aspect_ratio=aspect_ratio,
        response_format=response_format,
        timeout=timeout,
        images=ref_image_data,
        **{"async": async_mode}
    )
    ref_image_data = await asyncio.to_thread(
        _prepare_reference_images, ref_image_data)
    full_prompt = build_image_prompt(req_obj, _reference_kinds(ref_image_data))
    gen_timeout = timeout or CFG.image_timeout
    if req_obj.async_:
        return _queue_image(req_obj, full_prompt, ref_image_data, owner_id=owner_id, include_unowned=include_unowned)
    try:
        res, _acc = await asyncio.to_thread(
            _run_generation, full_prompt, "image", gen_timeout,
            reference_images=ref_image_data, owner_id=owner_id, include_unowned=include_unowned)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc

    return _image_response(req_obj, res)


# ------------------------- 生视频（异步任务） -------------------------
def _start_video_job(
    req: VideoRequest,
    owner_id: int | None = None,
    include_unowned: bool = True,
    ref_images: list[str] | None = None,
    on_finished=None,
) -> dict:
    """Jalankan job render video di thread background dan kembalikan metadata task."""
    if ref_images is None:
        ref_images = _prepare_reference_images(_video_references(req))
    kinds = _reference_kinds(ref_images)
    if (req.video_mode or "").strip().lower() in ("edit", "restyle", "编辑"):
        ref_images, kinds = videos_first(ref_images, kinds)

    prompt = build_video_prompt(req, kinds)
    timeout = req.timeout or CFG.video_timeout
    task = store.create_task("video", req.prompt)
    tid = task["id"]
    store.update_task(tid, api_prompt=prompt, queue_elapsed=0.0, owner_id=owner_id)
    store.update_task(tid, progress=10)
    stop_ev = threading.Event()
    with _TASK_STOP_LOCK:
        _TASK_STOP_EVENTS[tid] = stop_ev

    def worker():
        timing = TaskTiming(store, tid)
        def _on_acquired():
            timing.acquired()
            store.update_task(tid, progress=15)
        try:
            def prog_cb(p):
                store.update_task(tid, progress=p)
            res, acc_id = _run_generation(
                prompt, "video", timeout, on_progress=prog_cb,
                reference_images=ref_images, on_acquired=_on_acquired,
                on_account=timing.account, on_queue=timing.queued, on_error=timing.error,
                owner_id=owner_id, include_unowned=include_unowned,
                stop_event=stop_ev, preferred_id=getattr(req, "preferred_account_id", None),
            )
            vurl = media_url(res["filename"])
            store.update_task(
                tid, status="completed", progress=100, account=acc_id,
                motion_qc=res.get("motion_qc"), duration_qc=res.get("duration_qc"),
                **timing.finish(), url=vurl, video={"url": vurl},
                result={"url": vurl, "filename": res["filename"], "bytes": res["size"], "kind": res["kind"]},
            )
            if on_finished:
                on_finished(True, res["filename"], acc_id, tid)
        except MuseCancelledError as exc:
            store.update_task(tid, status="cancelled", **timing.finish(), error=str(exc))
            if on_finished:
                on_finished(False, "", "", tid)
        except Exception as exc:  # noqa: BLE001
            st = "cancelled" if stop_ev.is_set() else "failed"
            store.update_task(tid, status=st, **timing.finish(), error=str(exc))
            if on_finished:
                on_finished(False, "", "", tid)
        finally:
            with _TASK_STOP_LOCK:
                _TASK_STOP_EVENTS.pop(tid, None)

    threading.Thread(target=worker, daemon=True).start()
    return {"id": tid, "task_id": tid, "object": "video.task", "status": "queued",
            "progress": 10, "created_at": task["created_at"]}


@app.post("/v1/videos")
@app.post("/v1/videos/generations")
async def create_video(req: VideoRequest, request: Request, _=Depends(auth)):
    owner_id, include_unowned = _owner_scope(request)
    ref_images = await asyncio.to_thread(
        _prepare_reference_images, _video_references(req))
    return _start_video_job(req, owner_id=owner_id, include_unowned=include_unowned, ref_images=ref_images)


@app.post("/v1/videos/{task_id}/cancel")
@app.post("/v1/videos/generations/{task_id}/cancel")
@app.post("/admin/tasks/{task_id}/cancel")
def cancel_task(task_id: str, request: Request, _=Depends(auth)):
    owner_id, include_unowned = _owner_scope(request)
    t = store.get_task(task_id)
    if not t:
        raise HTTPException(404, "task 不存在")
    if not store.matches_owner(t, owner_id, include_unowned):
        raise HTTPException(403, "无权停止其他用户任务")
    with _TASK_STOP_LOCK:
        ev = _TASK_STOP_EVENTS.get(task_id)
    if ev is not None:
        ev.set()
    if t.get("status") in ("queued", "processing", "pending", "running", "in_progress"):
        store.update_task(task_id, status="cancelled", error="Dihentikan oleh pengguna")
    return {"ok": True, "id": task_id, "status": "cancelled"}


@app.get("/v1/videos/{task_id}")
@app.get("/v1/videos/generations/{task_id}")
def get_video(task_id: str, _=Depends(auth)):
    t = store.get_task(task_id)
    if not t:
        raise HTTPException(404, "task 不存在")
    out = dict(t)
    status = out.get("status")
    if status in ("succeeded", "success", "done"):
        out["status"] = "completed"
    if out.get("status") == "completed":
        out["progress"] = 100
    elif out.get("status") == "processing":
        # Progress reports observed milestones only; Muse exposes no percentage.
        out["progress"] = max(out.get("progress", 0) or 0, 15)
    vurl = out.get("url")
    if not vurl and isinstance(out.get("result"), dict):
        vurl = out["result"].get("url")
    if vurl:
        out["url"] = vurl
        if "video" not in out:
            out["video"] = {"url": vurl}
    return out


@app.get("/v1/videos/{task_id}/content")
@app.head("/v1/videos/{task_id}/content")
def get_video_content(task_id: str, _=Depends(auth)):
    """OpenAI Videos 兼容取片：把任务结果作为 video/mp4 流返回。

    网关（New API / One API 等）在拿不到上游直链时，会退回到
    `GET /v1/videos/{task_id}/content`；补上这个路由后，网关即可代理成片，
    不必再把结果地址写回它自己的 /content（那会形成 410 代理回环）。
    """
    t = store.get_task(task_id)
    if not t:
        raise HTTPException(404, "task 不存在")
    if t.get("kind") and t.get("kind") != "video":
        raise HTTPException(404, "该任务不是视频任务")
    result = t.get("result") if isinstance(t.get("result"), dict) else {}
    url = t.get("url") or result.get("url") or ""
    name = result.get("filename") or os.path.basename(str(url).split("?", 1)[0])
    name = os.path.basename(str(name or ""))
    if not name:
        raise HTTPException(404, "该任务还没有可用的视频文件")
    path = os.path.join(CFG.media_dir, name)
    if not os.path.isfile(path):
        raise HTTPException(404, "文件不存在")
    return FileResponse(path, media_type="video/mp4", filename=name,
                        headers={"Cache-Control": "private, no-store"})


# ------------------------- 对话（OpenAI 兼容） -------------------------
def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _chat_chunk(cid: str, created: int, model: str, delta: dict,
                finish: str | None = None) -> dict:
    return {"id": cid, "object": "chat.completion.chunk", "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _want_usage(stream_options) -> bool:
    """下游（LangChain、部分 SDK / 智能体框架）会带
    `stream_options.include_usage=true`，要求在 [DONE] 之前补一个
    `choices: []` + `usage` 的分片。不发的话少数框架会一直等 usage 而卡住。"""
    if isinstance(stream_options, dict):
        return bool(stream_options.get("include_usage"))
    return False


_CJK_CHARS = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_ZERO_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def estimate_tokens(text: str | None) -> int:
    """粗估 token：CJK 字符每字 1 个，其余每 4 个字符 1 个（向上取整）。不是真实计量。"""
    if not text:
        return 0
    cjk = len(_CJK_CHARS.findall(text))
    return cjk + -(-(len(text) - cjk) // 4)


def _chat_usage(prompt: str, completion: str) -> dict:
    """MUSE2API_ESTIMATE_USAGE=1 时返回估算用量，否则保持原来的全 0。"""
    if not CFG.estimate_usage:
        return dict(_ZERO_USAGE)
    p, c = estimate_tokens(prompt), estimate_tokens(completion)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def _usage_headers(headers: dict | None = None) -> dict:
    out = dict(headers or {})
    if CFG.estimate_usage:
        out["X-Muse2api-Usage"] = "estimated"
    return out


def _pace_text(text: str, chunk_size: int = 2, delay: float = 0.012):
    """把大块文本平滑切分为仿原生 LLM 打字机的微流式 Token。
    若传入文本本身微小（<= 3 字），直接秒级放行，零延迟；
    若传入文本是大块（如 DOM 批量刷新），按每 chunk_size 字间隔 delay 平滑输出。
    """
    if not text:
        return
    if len(text) <= 3 or delay <= 0:
        yield text
        return
    for i in range(0, len(text), chunk_size):
        yield text[i:i + chunk_size]
        if i + chunk_size < len(text):
            time.sleep(delay)


_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatRequest, request: Request, response: Response = None, _=Depends(auth)):
    """OpenAI 兼容的对话接口 —— 各类智能体客户端都能接。

    说明：muse.ai 网页是**自动路由**的 agent，界面上没有模型选择器，所有请求
    都会落到同一个网页助手（自称 Koda，底层是 Muse 系列语言模型）。所以
    `model` 字段只用于兼容下游，不影响路由结果。

    请求带 `tools` 时，会注入【工具调用协议】并把模型输出的 JSON 解析回
    `tool_calls`（muse.ai 没有原生 function calling，这层属于协议适配）。

    对话与生图/生视频共用同一个浏览器实例，靠 `GEN_LOCK` 串行。
    """
    prompt = build_chat_prompt(req.messages) or (req.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "messages 为空")

    # 工具调用协议默认不注入 —— 实测 muse.ai 的助手会明确拒绝输出"伪工具调用"，
    # 注入反而污染正常回答；详见 config.py 的 tool_protocol 注释。
    tool_note = build_tools_prompt(req.tools) if CFG.tool_protocol else ""
    if tool_note:
        # 放在末尾：开头是 agent 自己的 system 提示，夹在中间容易被忽略；
        # 紧贴用户消息之前，模型对末尾指令的遵守度明显更高。
        prompt = prompt + "\n\n" + tool_note

    # 图片先校验/归一成 Data URL（非法或超限直接 400），纯文本时这里什么都不做。
    refs = chat_images(req.messages)
    images = await asyncio.to_thread(_prepare_reference_images, refs) if refs else []

    owner_id, include_unowned = _owner_scope(request)
    model = resolve_model(req.model, default="muse-spark")
    timeout = int(req.timeout or CFG.chat_timeout)
    acc = store.pick_account(rotate=True, owner_id=owner_id, include_unowned=include_unowned)
    if not acc:
        raise HTTPException(400, "没有可用账号，请先在管理页面导入 cookie")

    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    acc_id = acc["id"]
    cookies = acc["cookies"]
    expires = acc.get("cookies_exp")

    def tool_call_deltas(calls: list[dict]) -> list[list[dict]]:
        """按 OpenAI 习惯分两片发：先 id/name，再 arguments 全文。"""
        head = [{"index": i, "id": c["id"], "type": "function",
                 "function": {"name": c["function"]["name"], "arguments": ""}}
                for i, c in enumerate(calls)]
        body = [{"index": i, "function": {"arguments": c["function"]["arguments"]}}
                for i, c in enumerate(calls)]
        return [head, body]

    if req.stream:
        def sync_stream():
            try:
                # 握手建立瞬间立即发送 role: assistant 首包，让下游客户端秒级捕获光标
                yield _sse(_chat_chunk(cid, created, model, {"role": "assistant"}))

                raw_out: list[str] = []

                def _tee(gen):
                    for piece in gen:
                        raw_out.append(piece)
                        yield piece

                stream_gen = _tee(safe_chat_stream(
                    cookies, prompt, expires, timeout, account_id=acc_id,
                    reference_images=images, owner_id=owner_id, include_unowned=include_unowned))
                if not tool_note:
                    for chunk in stream_gen:
                        for piece in _pace_text(chunk):
                            yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                    yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                else:
                    buf, mode = "", None
                    for chunk in stream_gen:
                        if mode == "text":
                            for piece in _pace_text(chunk):
                                yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            continue
                        buf += chunk
                        if mode is None:
                            head = buf.lstrip()
                            if len(head) >= 2:
                                if head[0] in "{[" or head.startswith("```"):
                                    mode = "maybe_tool"
                                else:
                                    mode = "text"
                                    for piece in _pace_text(buf):
                                        yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                                    buf = ""
                    if mode == "text":
                        yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                    else:
                        calls, rest = parse_tool_calls(buf)
                        if calls:
                            if rest:
                                for piece in _pace_text(rest):
                                    yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            for piece in tool_call_deltas(calls):
                                yield _sse(_chat_chunk(cid, created, model, {"tool_calls": piece}))
                            yield _sse(_chat_chunk(cid, created, model, {}, finish="tool_calls"))
                        else:
                            if buf:
                                for piece in _pace_text(buf):
                                    yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                if _want_usage(req.stream_options):
                    yield _sse({"id": cid, "object": "chat.completion.chunk",
                                "created": created, "model": model,
                                "choices": [],
                                "usage": _chat_usage(prompt, "".join(raw_out))})
                yield "data: [DONE]\n\n"
                store.mark(acc_id, True, "")
            except MuseAuthError as exc:
                store.mark(acc_id, False, str(exc))
                yield _sse({"error": {"message": str(exc), "type": "auth_error", "code": 401}})
            except MuseGenerationError as exc:
                store.mark(acc_id, True, f"助手超时: {str(exc)[:60]}")
                try:
                    engine.reset_thread()
                except Exception:
                    pass
                yield _sse({"error": {"message": str(exc), "type": "server_error", "code": 502}})
            except Exception as exc:
                yield _sse({"error": {"message": f"内部错误: {exc}", "type": "server_error", "code": 500}})
        return StreamingResponse(sync_stream(), media_type="text/event-stream",
                                 headers=_usage_headers(_SSE_HEADERS))

    def run() -> str:
        return "".join(safe_chat_stream(
            cookies, prompt, expires, timeout, account_id=acc_id,
            reference_images=images, owner_id=owner_id, include_unowned=include_unowned))

    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc))

    usage = _chat_usage(prompt, text)
    if response is not None:
        response.headers.update(_usage_headers())
    if tool_note:
        calls, rest = parse_tool_calls(text)
        if calls:
            return {"id": cid, "object": "chat.completion", "created": created,
                    "model": model,
                    "choices": [{"index": 0, "finish_reason": "tool_calls",
                                 "message": {"role": "assistant",
                                             "content": rest or None,
                                             "tool_calls": calls}}],
                    "usage": usage}
    return {"id": cid, "object": "chat.completion", "created": created,
            "model": model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": text}}],
            "usage": usage}


def _responses_messages(req: ResponsesRequest) -> list[ChatMessage]:
    """把 Responses API 的 instructions / input 归一成 messages。"""
    msgs: list[ChatMessage] = []
    if req.instructions:
        msgs.append(ChatMessage(role="system", content=req.instructions))
    inp = req.input
    if isinstance(inp, str):
        msgs.append(ChatMessage(role="user", content=inp))
        return msgs
    if isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                msgs.append(ChatMessage(role="user", content=item))
                continue
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if item.get("role"):                      # message 形态
                msgs.append(ChatMessage(role=item["role"],
                                        content=item.get("content")))
            elif itype == "input_text":
                msgs.append(ChatMessage(role="user", content=item.get("text")))
            elif itype == "input_image":              # 顶层图片输入项
                msgs.append(ChatMessage(role="user", content=[item]))
            elif itype == "function_call_output":
                msgs.append(ChatMessage(role="user", content="【工具执行结果】\n"
                                        + str(item.get("output") or "")))
            elif itype == "function_call":
                msgs.append(ChatMessage(role="assistant", content="【请求调用工具】"
                                        + str(item.get("name") or "")))
    return msgs


def _sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/v1/responses")
async def responses_api(req: ResponsesRequest, request: Request, response: Response = None, _=Depends(auth)):
    """OpenAI Responses API —— 新版 Codex 默认走这个端点。

    只实现 Codex 实际用到的子集：文本进 → 文本出（含流式事件）。
    muse.ai 不会返回结构化的 tool_calls，关于工具调用的边界见 README。
    """
    messages = _responses_messages(req)
    prompt = build_chat_prompt(messages)
    if not prompt:
        raise HTTPException(400, "input 为空")

    # 同 /v1/chat/completions：input_image 走真实的图片上传，纯文本零开销。
    refs = chat_images(messages)
    images = await asyncio.to_thread(_prepare_reference_images, refs) if refs else []

    owner_id, include_unowned = _owner_scope(request)
    model = resolve_model(req.model, default="muse-spark")
    timeout = int(req.timeout or CFG.chat_timeout)
    acc = store.pick_account(rotate=True, owner_id=owner_id, include_unowned=include_unowned)
    if not acc:
        raise HTTPException(400, "没有可用账号，请先在管理页面导入 cookie")

    rid = "resp_" + uuid.uuid4().hex[:24]
    mid = "msg_" + uuid.uuid4().hex[:24]
    created = int(time.time())
    acc_id, cookies, expires = acc["id"], acc["cookies"], acc.get("cookies_exp")

    def envelope(status: str, text: str = "") -> dict:
        done = status == "completed"
        u = _chat_usage(prompt, text) if done else _ZERO_USAGE
        return {"id": rid, "object": "response", "created_at": created,
                "status": status, "model": model,
                "output": [{"type": "message", "id": mid, "role": "assistant",
                            "status": "completed" if done else "in_progress",
                            "content": ([{"type": "output_text", "text": text,
                                          "annotations": []}] if text else [])}],
                "usage": {"input_tokens": u["prompt_tokens"],
                          "output_tokens": u["completion_tokens"],
                          "total_tokens": u["total_tokens"]}}

    if req.stream:
        def sync_stream():
            try:
                yield _sse_event("response.created", {
                    "type": "response.created",
                    "response": envelope("in_progress")})
                yield _sse_event("response.output_item.added", {
                    "type": "response.output_item.added", "output_index": 0,
                    "item": {"id": mid, "type": "message", "role": "assistant",
                             "status": "in_progress", "content": []}})
                yield _sse_event("response.content_part.added", {
                    "type": "response.content_part.added", "item_id": mid,
                    "output_index": 0, "content_index": 0,
                    "part": {"type": "output_text", "text": "",
                             "annotations": []}})
                full = ""
                for chunk in safe_chat_stream(
                        cookies, prompt, expires, timeout, account_id=acc_id,
                        reference_images=images, owner_id=owner_id, include_unowned=include_unowned):
                    full += chunk
                    yield _sse_event("response.output_text.delta", {
                        "type": "response.output_text.delta", "item_id": mid,
                        "output_index": 0, "content_index": 0, "delta": chunk})
                yield _sse_event("response.output_text.done", {
                    "type": "response.output_text.done", "item_id": mid,
                    "output_index": 0, "content_index": 0, "text": full})
                yield _sse_event("response.output_item.done", {
                    "type": "response.output_item.done", "output_index": 0,
                    "item": {"id": mid, "type": "message", "role": "assistant",
                             "status": "completed",
                             "content": [{"type": "output_text", "text": full,
                                          "annotations": []}]}})
                yield _sse_event("response.completed", {
                    "type": "response.completed",
                    "response": envelope("completed", full)})
            except Exception as exc:  # noqa: BLE001
                log.warning("responses 流式失败: %s", exc)
                yield _sse_event("response.failed", {
                    "type": "response.failed",
                    "response": envelope("failed")})
        return StreamingResponse(sync_stream(), media_type="text/event-stream",
                                 headers=_usage_headers(_SSE_HEADERS))

    def run() -> str:
        return "".join(safe_chat_stream(
            cookies, prompt, expires, timeout, account_id=acc_id,
            reference_images=images, owner_id=owner_id, include_unowned=include_unowned))

    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc))

    if response is not None:
        response.headers.update(_usage_headers())
    return envelope("completed", text)


class AnthropicMessagesRequest(BaseModel):
    model: str = "claude-3-5-sonnet-20241022"
    messages: list[dict] = Field(default_factory=list)
    system: Any = None
    max_tokens: int | None = 4096
    stream: bool = False
    temperature: float | None = None
    tools: list[dict] | None = None


@app.post("/v1/messages")
async def anthropic_messages(req: AnthropicMessagesRequest, request: Request, response: Response = None, _=Depends(auth)):
    """Anthropic Messages API 兼容端点 —— 仅支持纯文本对话（含流式事件）。

    只实现纯文本子集：文本进 → 文本出（历史 tool_use / tool_result 块仅
    扁平化为纯文本上下文，不处理 req.tools，也不会返回结构化的 tool_use，
    固定输出 text_delta 与 stop_reason: "end_turn"）。
    关于工具调用的边界见 README。
    """
    system_text = ""
    if isinstance(req.system, str):
        system_text = req.system.strip()
    elif isinstance(req.system, list):
        parts = []
        for item in req.system:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        system_text = "\n".join(parts).strip()

    turns = []
    for m in req.messages:
        role = (m.get("role") or "").strip().lower()
        content = m.get("content")
        text = ""
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text_blocks = []
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        text_blocks.append(str(block.get("text") or ""))
                    elif block.get("type") == "tool_result":
                        content_sub = block.get("content")
                        if isinstance(content_sub, list):
                            sub_texts = [str(x.get("text") or "") for x in content_sub if isinstance(x, dict)]
                            text_blocks.append("【工具结果】\n" + "\n".join(sub_texts))
                        else:
                            text_blocks.append("【工具结果】\n" + str(content_sub or ""))
                    elif block.get("type") == "tool_use":
                        text_blocks.append(f"【调用工具 {block.get('name')}】: {json.dumps(block.get('input') or {}, ensure_ascii=False)}")
                elif isinstance(block, str):
                    text_blocks.append(block)
            text = "\n".join(text_blocks)
        if text.strip():
            turns.append((role, text.strip()))

    full_parts = []
    if system_text:
        full_parts.append(f"【系统设定】\n{system_text}\n")
    for r, t in turns:
        r_name = "User" if r == "user" else "Assistant"
        full_parts.append(f"{r_name}: {t}")
    prompt = "\n\n".join(full_parts)
    if not turns or not prompt:
        raise HTTPException(400, "messages 为空")

    owner_id, include_unowned = _owner_scope(request)
    model = resolve_model(req.model, default="muse-spark")
    acc = store.pick_account(rotate=True, owner_id=owner_id, include_unowned=include_unowned)
    if not acc:
        raise HTTPException(400, "没有可用账号，请先在管理页面导入 cookie")

    msg_id = "msg_" + uuid.uuid4().hex[:24]
    acc_id, cookies, expires = acc["id"], acc["cookies"], acc.get("cookies_exp")
    timeout = int(CFG.chat_timeout)

    if req.stream:
        def sync_stream():
            try:
                start_usage = _chat_usage(prompt, "")
                yield _sse_event("message_start", {
                    "type": "message_start",
                    "message": {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": model,
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": start_usage["prompt_tokens"],
                            "output_tokens": 0,
                        },
                    },
                })
                yield _sse_event("content_block_start", {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                })
                raw_out: list[str] = []
                for chunk in safe_chat_stream(cookies, prompt, expires, timeout, account_id=acc_id,
                                              owner_id=owner_id, include_unowned=include_unowned):
                    raw_out.append(chunk)
                    for piece in _pace_text(chunk):
                        yield _sse_event("content_block_delta", {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {"type": "text_delta", "text": piece},
                        })
                yield _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0})
                final_usage = _chat_usage(prompt, "".join(raw_out))
                yield _sse_event("message_delta", {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": final_usage["completion_tokens"]},
                })
                yield _sse_event("message_stop", {"type": "message_stop"})
            except MuseAuthError as exc:
                yield _sse_event("error", {"type": "error", "error": {"type": "authentication_error", "message": str(exc)}})
            except MuseGenerationError as exc:
                yield _sse_event("error", {"type": "error", "error": {"type": "api_error", "message": str(exc)}})
            except Exception as exc:  # noqa: BLE001
                log.warning("anthropic messages 流式失败: %s", exc)
                yield _sse_event("error", {"type": "error", "error": {"type": "api_error", "message": str(exc)}})

        return StreamingResponse(
            sync_stream(),
            media_type="text/event-stream; charset=utf-8",
            headers=_usage_headers(_SSE_HEADERS),
        )

    def run() -> str:
        return "".join(safe_chat_stream(cookies, prompt, expires, timeout, account_id=acc_id,
                                        owner_id=owner_id, include_unowned=include_unowned))

    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc))

    usage = _chat_usage(prompt, text)
    if response is not None:
        response.headers.update(_usage_headers())
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage["prompt_tokens"],
            "output_tokens": usage["completion_tokens"],
        },
    }


@app.get("/v1/media/{name}")
def get_media(name: str):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "非法文件名")
    p = os.path.join(CFG.media_dir, name)
    if not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    return FileResponse(p)


@app.get("/admin/generation-queue")
def get_generation_queue(_=Depends(auth)):
    return QUEUE_POLICY.settings()

@app.put("/admin/generation-queue")
def save_generation_queue(req: QueueSettings, _=Depends(auth)):
    QUEUE_POLICY.save(req)
    return QUEUE_POLICY.settings()

@app.get("/v1/media/{name}/thumbnail")
def get_media_thumbnail(name: str):
    try:
        path = video_thumbnail(CFG.media_dir, os.path.join(CFG.data_dir, "thumbnails"), name)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except FileNotFoundError:
        raise HTTPException(404, "文件不存在")
    except ThumbnailUnavailable:
        raise HTTPException(503, "视频缩略图暂不可用")
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})


def _clear_media_thumbnail(name: str):
    try:
        clear_thumbnail(os.path.join(CFG.data_dir, "thumbnails"), name)
    except OSError:
        log.warning("Could not remove cached thumbnail for %s", name)


# ------------------------- 管理：总览 -------------------------
@app.get("/admin/status")
def admin_status(request: Request, _=Depends(auth)):
    owner_id, include_unowned = _owner_scope(request)
    base = _public_base()
    tasks = [t for t in store.list_tasks(50) if store.matches_owner(t, owner_id, include_unowned)][:20]
    return {
        "accounts": store.list_accounts(owner_id=owner_id, include_unowned=include_unowned),
        "stats": store.stats(owner_id=owner_id, include_unowned=include_unowned),
        "generation_queue": QUEUE_POLICY.settings(),
        "tasks": tasks,
        "media_count": len(os.listdir(CFG.media_dir))
        if os.path.isdir(CFG.media_dir) else 0,
        "browser_running": bool(engine.proc and engine.proc.poll() is None),
        "essential_cookies": list(ESSENTIAL_COOKIES),
        "base_url": f"{base}/v1" if base else "",
        "config": {"site": CFG.site_url, "cdp_port": CFG.cdp_port,
                   "image_timeout": CFG.image_timeout,
                   "video_timeout": CFG.video_timeout,
                   "host": CFG.host, "port": CFG.port,
                   "public_base": base},
    }


# ------------------------- 管理：账号池 -------------------------
@app.get("/admin/accounts")
def list_accounts(request: Request, _=Depends(auth)):
    owner_id, include_unowned = _owner_scope(request)
    return {
        "accounts": store.list_accounts(owner_id=owner_id, include_unowned=include_unowned),
        "stats": store.stats(owner_id=owner_id, include_unowned=include_unowned),
    }


@app.post("/admin/accounts")
def add_account(req: AccountRequest, request: Request, _=Depends(auth)):
    hdr_owner, _ = _owner_scope(request)
    acc_owner = req.owner_id if req.owner_id is not None else hdr_owner
    proxy = req.proxy.configuration() if req.proxy else None
    added: list[dict] = []
    seen: list[dict] = []          # 本次导入的所有 cookie，用来检查核心项是否齐全

    if req.batch:
        for label, cookies in parse_batch(req.batch):
            acc = store.add_account(cookies, label, owner_id=acc_owner)
            seen.append(cookies)
            added.append({"id": acc["id"], "label": acc["label"],
                          "cookie_count": len(cookies),
                          "expires_at": acc.get("expires_at")})

    cookies = dict(req.cookies)
    if req.cookie_header:
        cookies.update(parse_cookie_text(req.cookie_header))
    if cookies:
        acc = store.add_account(cookies, req.label, cookies_exp=req.expires, owner_id=acc_owner)
        seen.append(cookies)
        added.append({"id": acc["id"], "label": acc["label"],
                      "cookie_count": len(cookies),
                      "expires_at": acc.get("expires_at")})

    if not added:
        raise HTTPException(400, "未解析到任何 cookie，请检查格式")

    if proxy:
        for account in added:
            store.update_account(account["id"], proxy=proxy)

    # 只要有一个账号把核心 cookie 凑齐就算通过（批量时按整体判断）
    missing = [n for n in ESSENTIAL_COOKIES
               if not any(n in c for c in seen)]
    return {"added": added, "count": len(added),
            "essential_missing": missing,
            "warning": (f"缺少核心 cookie：{', '.join(missing)}，该账号可能无法生成"
                        if missing else "")}


# One short-lived receipt per account; credentials are represented only by a hash.
_PROXY_TEST_RECEIPTS: dict[str, dict] = {}
_PROXY_TEST_RECEIPT_TTL = 300


def _proxy_test_identity(proxy: dict, cookies: dict | None) -> str:
    value = json.dumps({"proxy": proxy, "cookies": cookies or {}},
                       sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode()).hexdigest()


@app.patch("/admin/accounts/{aid}")
def patch_account(aid: str, req: AccountPatch, request: Request, _=Depends(auth)):
    owner_id, include_unowned = _owner_scope(request)
    with ACCOUNT_POOL.cond:
        existing = store.get_account(aid)
        if not existing:
            raise HTTPException(404, "账号不存在")
        if not store.matches_owner(existing, owner_id, include_unowned):
            raise HTTPException(403, "无权操作其他用户账号")
        changes = {"label": req.label, "enabled": req.enabled}
        if "proxy" in req.model_fields_set:
            if aid in ACCOUNT_POOL.busy_accounts:
                raise HTTPException(409, "账号正在执行任务或检测，请稍后再修改代理")
            proxy = req.proxy.configuration(existing.get("proxy")) if req.proxy else {}
            if proxy != (existing.get("proxy") or {}):
                changes.update(proxy=proxy, synced_at=0, last_keepalive=0,
                               checked_at=0, proxy_status={}, ok=None,
                               note="代理已修改，请重新测试")
                receipt = _PROXY_TEST_RECEIPTS.get(aid)
                if (proxy and receipt and 0 <= time.monotonic() - receipt["at"] <= _PROXY_TEST_RECEIPT_TTL
                        and receipt["identity"] == _proxy_test_identity(proxy, existing.get("cookies"))):
                    changes["proxy_status"] = dict(receipt["result"])
                    changes["note"] = "代理配置已保存，账号浏览器状态待测试"
                engine._last_http_renew.pop(aid, None)
            _PROXY_TEST_RECEIPTS.pop(aid, None)
        acc = store.update_account(aid, **changes)
        return store.public_account(acc)


@app.post("/admin/accounts/{aid}/proxy/test")
def test_account_proxy(aid: str, req: ProxyTestRequest | None = None, _=Depends(auth)):
    import ipaddress
    import requests
    with _account_operation(aid) as acc:
        proxy = req.proxy.configuration(acc.get("proxy")) if req is not None else _account_proxy(acc)
        if not proxy:
            raise HTTPException(400, "请输入代理链接或先保存该账号的代理")
        identity = _proxy_test_identity(proxy, acc.get("cookies"))
        result = {"ok": False, "proxy_configured": True, "proxy_reachable": False,
                  "exit_ip": None, "session_ok": None, "workspace_status": None}
        try:
            # Fixed HTTPS endpoint receives no Muse cookies or proxy credentials.
            with request_proxy_context(proxy) as proxy_options, requests.Session() as session:
                session.trust_env = False
                response = session.get("https://api.ipify.org?format=json",
                                       timeout=(5, 10), allow_redirects=False,
                                       **proxy_options)
            if response.status_code != 200:
                raise MuseProxyError("代理出口检测未成功，请检查代理连接或认证")
            result["exit_ip"] = str(ipaddress.ip_address(response.json()["ip"]))
            result["proxy_reachable"] = True
            checked = engine.renew_session_http(acc.get("cookies") or {}, acc.get("cookies_exp"),
                                                wake_vm=False, proxy=proxy)
            result.update(ok=True, session_ok=True, workspace_status=checked.get("status"),
                          message="代理出口与 Muse 会话检查通过；生成能力请使用账号测试和实际任务验证")
        except MuseAuthError:
            result.update(session_ok=False, message="代理可连接，但 Muse 会话认证失败，请重新导入 Cookie")
        except MuseProxyError as exc:
            result["message"] = str(exc)
        except MuseSessionUnavailable as exc:
            _persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
            result.update(session_ok=False, message=str(exc))
        except MuseGenerationError as exc:
            result.update(session_ok=False, message=str(exc))
        except (requests.RequestException, ValueError, KeyError, TypeError):
            result["message"] = "代理出口检测失败，请检查代理地址、认证和网络"
        recorded = {**result, "checked_at": int(time.time())}
        tested_saved = False
        with ACCOUNT_POOL.cond:
            current = store.get_account(aid)
            if current and identity == _proxy_test_identity(proxy, current.get("cookies")):
                # Unsaved routes stay only in memory; saving the exact configuration may adopt this proof.
                _PROXY_TEST_RECEIPTS[aid] = {"identity": identity, "at": time.monotonic(),
                                           "result": dict(recorded)}
                tested_saved = proxy == _account_proxy(current)
                if tested_saved:
                    store.update_account(aid, proxy_status=dict(recorded))
        result["tested_saved_proxy"] = tested_saved
        return result


@app.delete("/admin/accounts/{aid}")
def del_account(aid: str, request: Request, _=Depends(auth)):
    owner_id, include_unowned = _owner_scope(request)
    existing = store.get_account(aid)
    if not existing:
        raise HTTPException(404, "账号不存在")
    if not store.matches_owner(existing, owner_id, include_unowned):
        raise HTTPException(403, "无权删除其他用户账号")
    ok = store.delete_account(aid)
    if not ok:
        raise HTTPException(404, "账号不存在")
    with ACCOUNT_POOL.cond:
        _PROXY_TEST_RECEIPTS.pop(aid, None)
    return {"deleted": True, "id": aid}


@app.post("/admin/accounts/{aid}/test")
async def test_account(aid: str, _=Depends(auth)):
    """真实打开 muse.ai 验证该账号 cookie 是否仍可登录。"""
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号没有 cookie")

    def _probe():
        with GEN_LOCK, _account_operation(aid) as acc:
            try:
                engine.start()
                engine.refresh(acc["cookies"], acc.get("cookies_exp"), account_id=aid)
                synced = _sync_cookies(aid)
                quota = None
                quota_error = None
                try:  # Session validity and quota readability are independent results.
                    quota = engine.quota(acc["cookies"],
                                         acc.get("cookies_exp"), account_id=aid)
                    if quota.get("found"):
                        quota["checked_at"] = int(time.time())
                        store.update_account(aid, quota=quota)
                    else:
                        quota_error = "额度面板未读到有效数据；旧缓存未覆盖"
                        quota = None
                except Exception as exc:  # noqa: BLE001
                    quota_error = f"{type(exc).__name__}；额度缓存未更新"
                store.mark(aid, True, "会话有效" + ("；额度读取失败" if quota_error else ""))
                return {"ok": True, "message": "会话有效，可正常生成",
                        "synced": synced, "quota": quota,
                        "quota_error": quota_error}
            except MuseAuthError as exc:
                store.mark(aid, False, str(exc)[:200])
                return {"ok": False, "message": str(exc)[:200]}
            except Exception as exc:  # noqa: BLE001
                store.touch_keepalive(aid, None, f"测试未确认（保留账号状态）: {str(exc)[:200]}")
                return {"ok": False, "message": str(exc)[:200]}

    res = await asyncio.to_thread(_probe)
    if not res["ok"]:
        return JSONResponse(res, status_code=200)
    return res


@app.post("/admin/accounts/{aid}/relogin")
async def relogin_account(aid: str, _=Depends(auth)):
    return await test_account(aid, _)


@app.post("/admin/accounts/{aid}/cookies")
def update_cookies(aid: str, payload: dict = Body(...), _=Depends(auth)):
    """更新某个账号的 cookie（用于会话过期后补新 cookie）。"""
    cookies = dict(payload.get("cookies") or {})
    if payload.get("cookie_header"):
        cookies.update(parse_cookie_text(payload["cookie_header"]))
    if not cookies:
        raise HTTPException(400, "未解析到 cookie")
    exp = {k: int(v) for k, v in (payload.get("expires") or {}).items()
           if _pos(v)}
    # 补入的是「全新会话」的 cookie，有效期估算锚点必须重置到当下，
    # 否则会沿用旧会话的锚点，把剩余天数算少。
    acc = store.update_account(aid, cookies=cookies, ok=None,
                               note="已更新 cookie",
                               expiry_anchor=int(time.time()),
                               cookies_exp=exp or None)
    if not acc:
        raise HTTPException(404, "账号不存在")
    return {"ok": True, "id": aid, "cookie_count": len(cookies),
            "expires_at": acc.get("expires_at")}


@app.post("/admin/relogin")
def relogin(_=Depends(auth)):
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号")
    try:
        with GEN_LOCK, _account_operation(acc["id"]) as selected:
            engine.start()
            engine.refresh(selected["cookies"], selected.get("cookies_exp"), account_id=selected["id"])
            return {"ok": True, "account": selected["id"]}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


# ------------------------- 管理：额度 -------------------------
@app.post("/admin/accounts/{aid}/quota")
async def query_quota(aid: str, _=Depends(auth)):
    """打开 muse.ai 的 Settings 面板读该账号的额度（实时），并缓存到账号记录。

    返回例：{"plan":"Free plan","weekly_reset":"Sep 30",
             "weekly_used_pct":1,"extra_left":"2B tokens left",
             "extra_used_pct":0,"extra_expires":"never"}
    """
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号没有 cookie")

    def _probe():
        with GEN_LOCK, _account_operation(aid) as acc:
            engine.start()
            q = engine.quota(acc["cookies"], acc.get("cookies_exp"), account_id=aid)
            if not q.get("found"):
                raise MuseGenerationError("额度面板未读到有效数据；旧缓存未覆盖")
            q["checked_at"] = int(time.time())
            store.update_account(aid, quota=q)
            return q

    try:
        return await asyncio.to_thread(_probe)
    except HTTPException:
        raise
    except MuseAuthError as exc:
        store.mark(aid, False, str(exc)[:200])
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"额度查询失败: {exc}") from exc


@app.post("/admin/accounts/{aid}/clear-cooldown")
async def clear_account_cooldown(aid: str, _=Depends(auth)):
    if not store.get_account(aid):
        raise HTTPException(404, "账号不存在")
    store.clear_video_cooldown(aid)
    return {"ok": True}


@app.get("/admin/accounts/region-blocked")
def list_region_blocked_accounts(request: Request, _=Depends(auth)):
    owner_id, include_unowned = _owner_scope(request)
    items = store.list_region_blocked(owner_id=owner_id,
                                      include_unowned=include_unowned)
    return {"accounts": items, "count": len(items)}


@app.post("/admin/accounts/{aid}/clear-region-blocked")
async def clear_account_region_blocked(aid: str, _=Depends(auth)):
    if not store.get_account(aid):
        raise HTTPException(404, "账号不存在")
    store.clear_region_blocked(aid)
    return {"ok": True}


@app.post("/admin/quota")
async def query_any_quota(_=Depends(auth)):
    """用当前最久未用的可用账号查一次额度（同池账号共享同一 muse.ai 计划的
    通常只有一人使用时够用；多账号时建议按账号查）。"""
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号")
    return await query_quota(acc["id"], _)


# ------------------------- 管理：接入信息 / API Key -------------------------
def _public_base() -> str:
    return (CFG.public_base or "").rstrip("/")


@app.get("/admin/apikey")
def get_apikey(_=Depends(auth)):
    base = _public_base()
    base_url = f"{base}/v1" if base else ""
    return {"api_key": CFG.api_key, "base_url": base_url,
            "models_url": f"{base}/v1/models" if base else "",
            "media_url": f"{base}/v1/media/{{name}}" if base else "/v1/media/{name}"}


@app.post("/admin/apikey/rotate")
def rotate_apikey(_=Depends(auth)):
    """生成新的 API Key，写入 .env 并立即生效（不用重启）。"""
    import secrets
    new_key = "m2a_" + secrets.token_hex(24)
    old = CFG.api_key
    CFG.api_key = new_key
    _persist_env("MUSE2API_KEY", new_key)
    return {"ok": True, "api_key": new_key, "previous": old,
            "message": "已生成新 Key 并立即生效；旧 Key 已失效，请更新下游项目"}


def _persist_env(key: str, value: str):
    """把配置写回 .env（保留其它行，原子替换）。"""
    path = os.path.join(CFG.base_dir, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    found = False
    for i, ln in enumerate(lines):
        if ln.strip().startswith(key + "="):
            lines[i] = f"{key}={value}"
            found = True
    if not found:
        lines.append(f"{key}={value}")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines).strip() + "\n")
    os.replace(tmp, path)


# ------------------------- 管理：Cookie 获取 -------------------------
@app.get("/admin/cookie-helper")
def cookie_helper(download: int = 0):
    """返回本机取 cookie 的助手脚本（进阶方式，需要装 Python）。"""
    p = os.path.join(BASE_DIR, "tools", "get_muse_cookie.py")
    if not os.path.isfile(p):
        raise HTTPException(404, "助手脚本缺失")
    headers = {}
    if download:
        headers["Content-Disposition"] = 'attachment; filename="get_muse_cookie.py"'
    return FileResponse(p, media_type="text/x-python", headers=headers)


@app.get("/admin/extension")
def extension_zip():
    """把浏览器扩展打包成 zip 返回（推荐方式，零命令行）。

    用户下载后解压 → chrome://extensions 开发者模式加载 → 点一下就导入 cookie。
    """
    src = os.path.join(BASE_DIR, "extension")
    if not os.path.isdir(src):
        raise HTTPException(404, "扩展目录缺失")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, names in os.walk(src):
            dirs.sort()
            for name in sorted(names):
                p = os.path.join(root, name)
                relative_path = os.path.relpath(p, src).replace(os.sep, "/")
                z.write(p, f"muse2api-extension/{relative_path}")
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition":
                 'attachment; filename="muse2api-extension.zip"',
                 "Cache-Control": "no-store"})


@app.get("/admin/extension/files")
def extension_files():
    """列出扩展目录内容（前端展示用）。"""
    src = os.path.join(BASE_DIR, "extension")
    if not os.path.isdir(src):
        raise HTTPException(404, "扩展目录缺失")
    files = []
    for root, dirs, names in os.walk(src):
        dirs.sort()
        for name in sorted(names):
            p = os.path.join(root, name)
            files.append(os.path.relpath(p, src).replace(os.sep, "/"))
    return {"files": sorted(files)}


# ------------------------- 管理：任务 / 媒体 -------------------------
@app.get("/admin/tasks")
def admin_tasks(request: Request, limit: int = 50, _=Depends(auth)):
    owner_id, include_unowned = _owner_scope(request)
    tasks = [t for t in store.list_tasks(limit * 2) if store.matches_owner(t, owner_id, include_unowned)][:limit]
    return {"tasks": tasks}


@app.delete("/admin/tasks/{tid}")
def del_task(tid: str, _=Depends(auth)):
    if not store.delete_task(tid):
        raise HTTPException(404, "任务不存在")
    return {"deleted": True}


@app.post("/admin/tasks/clear")
def clear_tasks(payload: dict = Body(default={}), _=Depends(auth)):
    return {"removed": store.clear_tasks(int(payload.get("keep") or 0))}


def _list_media_items() -> list[dict]:
    d = CFG.media_dir
    items = []
    if os.path.isdir(d):
        from urllib.parse import quote
        for name in os.listdir(d):
            p = os.path.join(d, name)
            if not os.path.isfile(p):
                continue
            ext = os.path.splitext(name)[1].lower()
            stat = os.stat(p)
            is_video = ext in VIDEO_FORMATS
            item = {"name": name, "url": media_url(name), "bytes": stat.st_size,
                    "mtime": int(stat.st_mtime), "kind": "video" if is_video else "image"}
            if is_video:
                item["thumbnail_url"] = f"/v1/media/{quote(name, safe='')}/thumbnail?v={source_version(stat)}"
            items.append(item)
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


@app.get("/admin/media")
def admin_media(_=Depends(auth)):
    items = _list_media_items()
    return {"media": items, "count": len(items)}


@app.post("/admin/media/delete")
def delete_media(payload: dict = Body(default={}), _=Depends(auth)):
    names = payload.get("names", [])
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list):
        raise HTTPException(400, "names 必须是文件名数组")
    d = CFG.media_dir
    removed = 0
    errors = []
    for name in names:
        if not isinstance(name, str) or "/" in name or "\\" in name or ".." in name:
            errors.append(f"非法文件名: {name}")
            continue
        p = os.path.join(d, name)
        if os.path.isfile(p):
            try:
                os.remove(p)
                _clear_media_thumbnail(name)
                removed += 1
            except OSError as e:
                errors.append(f"{name}: {str(e)}")
    return {"removed": removed, "errors": errors}


@app.delete("/admin/media/{name}")
def delete_single_media(name: str, _=Depends(auth)):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "非法文件名")
    p = os.path.join(CFG.media_dir, name)
    if not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    try:
        os.remove(p)
        _clear_media_thumbnail(name)
        return {"status": "ok", "deleted": name}
    except OSError as e:
        raise HTTPException(500, f"删除失败: {e}")


# ------------------------- 前端页面 -------------------------
def _admin_html() -> str:
    p = os.path.join(BASE_DIR, "admin.html")
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ("<!doctype html><meta charset=utf-8><body style='background:#0b0f19;"
                "color:#e6e8ee;font-family:system-ui;padding:40px'>"
                "<h2>muse2api</h2><p>管理页面文件 admin.html 缺失。</p>"
                "<p>接口可用：<code>/v1/images/generations</code>、"
                "<code>/v1/videos</code></p></body>")


def _studio_html() -> str:
    p = os.path.join(BASE_DIR, "web", "studio.html")
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ("<!doctype html><meta charset=utf-8><body style='background:#060811;"
                "color:#f1f5f9;font-family:system-ui;padding:40px'>"
                "<h2>Yusim AI Studio</h2><p>File studio.html belum ditemukan.</p></body>")


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").lower()
    if "yusim.my.id" in host:
        return HTMLResponse(_studio_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})


@app.get("/studio", response_class=HTMLResponse)
def studio_page():
    return HTMLResponse(_studio_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})


_STUDIO_ASSETS_DIR = os.path.join(BASE_DIR, "web", "assets")


def _asset_response(name: str, media_type: str | None = None):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "Invalid asset name")
    p = os.path.join(_STUDIO_ASSETS_DIR, name)
    if not os.path.isfile(p):
        raise HTTPException(404, "Asset not found")
    return FileResponse(p, media_type=media_type, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/favicon.ico")
def favicon_ico():
    return _asset_response("favicon.ico", "image/x-icon")


@app.get("/apple-touch-icon.png")
def apple_touch_icon():
    return _asset_response("apple-touch-icon.png", "image/png")


@app.get("/studio/assets/{name}")
def studio_asset(name: str):
    return _asset_response(name)


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})


# ------------------------- Web Studio API -------------------------
@app.get("/studio/api/overview")
def studio_overview(_=Depends(studio_auth)):
    accs = store.list_accounts()
    ok_cnt = sum(1 for a in accs if a.get("ok") and a.get("enabled", True))
    tasks = store.list_tasks(50)
    running_cnt = sum(1 for t in tasks if t.get("status") in ("queued", "processing", "pending", "running", "in_progress"))
    media = _list_media_items()
    return {
        "public_studio": _is_studio_public(),
        "accounts_total": len(accs),
        "accounts_ok": ok_cnt,
        "running_tasks": running_cnt,
        "media_count": len(media),
        "media": media[:60],
    }


@app.get("/studio/api/tasks")
def studio_tasks(limit: int = 20, _=Depends(studio_auth)):
    out = []
    for t in store.list_tasks(max(1, min(50, int(limit)))):
        res = t.get("result") if isinstance(t.get("result"), dict) else {}
        url = t.get("url") or res.get("url") or ""
        out.append({
            "id": t.get("id"),
            "kind": t.get("kind"),
            "status": t.get("status"),
            "progress": t.get("progress", 0),
            "account": t.get("account") or "",
            "url": url,
            "error": t.get("error") or "",
            "prompt": (t.get("prompt") or "")[:140],
            "created_at": t.get("created_at"),
        })
    return {"tasks": out}


@app.post("/studio/api/images")
async def studio_images_gen(req: ImageRequest, request: Request, _=Depends(studio_auth)):
    return await images_generations(req, request, _=True)


@app.post("/studio/api/images/tasks")
def studio_create_image_task(req: ImageRequest, _=Depends(studio_auth)):
    return create_image_task(req, idempotency_key=None, _=True)


@app.get("/studio/api/images/tasks/{task_id}")
def studio_get_image_task(task_id: str, _=Depends(studio_auth)):
    return get_image_task(task_id, _=True)


@app.post("/studio/api/videos")
async def studio_create_video(req: VideoRequest, request: Request, _=Depends(studio_auth)):
    return await create_video(req, request, _=True)


@app.get("/studio/api/videos/{task_id}")
def studio_get_video(task_id: str, _=Depends(studio_auth)):
    return get_video(task_id, _=True)


@app.post("/studio/api/videos/{task_id}/cancel")
def studio_cancel_video(task_id: str, request: Request, _=Depends(studio_auth)):
    return cancel_task(task_id, request, _=True)


@app.get("/studio/api/storyboards")
def studio_list_storyboards(_=Depends(studio_auth)):
    return {"storyboards": storyboard.list_storyboards(include_unowned=True)}


_SB_AUTO_LOCK = threading.Lock()
_SB_AUTO_JOBS: dict[str, dict] = {}


def _sb_auto_snapshot(sb_id: str) -> dict:
    with _SB_AUTO_LOCK:
        st = _SB_AUTO_JOBS.get(sb_id)
        if not st:
            return {"running": False, "current_ep": None, "done": 0, "total": 0, "failed": [], "phase": "", "merged_url": "", "error": ""}
        return {
            "running": bool(st.get("running")),
            "current_ep": st.get("current_ep"),
            "done": int(st.get("done") or 0),
            "total": int(st.get("total") or 0),
            "failed": list(st.get("failed") or []),
            "phase": str(st.get("phase") or ""),
            "merged_url": str(st.get("merged_url") or ""),
            "error": str(st.get("error") or ""),
        }


def _update_sb_episode_state(
    sb_id: str,
    ep_num: int,
    status: str,
    tid: str = "",
    media_fn: str = "",
    acc_id: str = "",
):
    cur = storyboard.get_storyboard(sb_id)
    if not cur:
        return
    for ep in cur.get("episodes") or []:
        if ep.get("num") == ep_num:
            ep["status"] = status
            if tid:
                ep["task_id"] = tid
            if media_fn:
                ep["media_filename"] = media_fn
            if acc_id:
                ep["account_id"] = acc_id
            break
    if status == "done" and acc_id and not cur.get("pinned_account_id"):
        cur["pinned_account_id"] = acc_id
    storyboard.save_storyboard(cur)


@app.get("/studio/api/storyboards/{sb_id}")
def studio_get_storyboard(sb_id: str, _=Depends(studio_auth)):
    sb = storyboard.get_storyboard(sb_id)
    if not sb:
        raise HTTPException(404, "Storyboard tidak ditemukan")
    out = dict(sb)
    out["auto_job"] = _sb_auto_snapshot(sb_id)
    return out


@app.post("/studio/api/storyboards/upload-script")
async def studio_upload_sb_script(request: Request, _=Depends(studio_auth)):
    form = await request.form(max_files=2, max_fields=5)
    fobj = form.get("file")
    if not fobj or not hasattr(fobj, "read"):
        raise HTTPException(400, "Pilih file .txt, .md, atau .pdf terlebih dahulu")
    raw = await fobj.read()
    fname = (getattr(fobj, "filename", "") or "").lower()
    if fname.endswith(".pdf"):
        txt = await asyncio.to_thread(storyboard.extract_pdf_text, raw)
    else:
        try:
            txt = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            txt = raw.decode("latin-1", errors="replace")
    txt = txt.strip()
    if not txt:
        raise HTTPException(400, "Isi file kosong atau tidak terbaca")
    return {"text": txt}


@app.delete("/studio/api/storyboards/{sb_id}")
def studio_delete_storyboard(sb_id: str, _=Depends(studio_auth)):
    if not storyboard.delete_storyboard(sb_id):
        raise HTTPException(404, "Storyboard tidak ditemukan")
    return {"ok": True}


@app.post("/studio/api/storyboards")
async def studio_create_storyboard(payload: dict = Body(default={}), _=Depends(studio_auth)):
    mode = str(payload.get("mode") or "ai").strip().lower()
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(400, "Ide cerita / daftar episode tidak boleh kosong")
    num_ep = max(2, min(12, int(payload.get("num_episodes") or 4)))
    dur = max(4, min(30, int(payload.get("duration") or 10)))
    ar = str(payload.get("aspect_ratio") or "9:16")
    vstyle = str(payload.get("visual_style") or "")
    vtype = str(payload.get("video_style") or "")
    genre = str(payload.get("genre") or "")
    v_gender = str(payload.get("voice_gender") or "")
    v_age = str(payload.get("voice_age") or "")
    v_accent = str(payload.get("voice_accent") or "")
    chars = str(payload.get("characters") or "").strip()
    style_custom = str(payload.get("style_custom") or "").strip()
    trans = str(payload.get("transition") or "new")
    if trans not in ("new", "lastframe", "extend"):
        trans = "new"
    title = str(payload.get("title") or "").strip()
    if mode == "manual":
        sb = await asyncio.to_thread(
            storyboard.create_manual_storyboard,
            title=title or "Serial Web",
            episodes_text=prompt,
            duration=dur,
            aspect_ratio=ar,
            style=style_custom,
            characters=chars,
            transition=trans,
            visual_style=vstyle,
        )
        if genre or v_gender or v_age or v_accent:
            sb["genre"] = genre
            sb["voice_gender"] = v_gender
            sb["voice_age"] = v_age
            sb["voice_accent"] = v_accent
            storyboard.save_storyboard(sb)
        return sb
    api_base = f"http://127.0.0.1:{CFG.port}"
    hdrs = {"x-api-key": CFG.api_key} if CFG.api_key else {}
    if mode == "txt_ai":
        sb = await asyncio.to_thread(
            storyboard.analyze_txt_storyboard,
            api_base,
            hdrs,
            prompt,
            duration=dur,
            aspect_ratio=ar,
            visual_style=vstyle,
        )
    else:
        sb = await asyncio.to_thread(
            storyboard.generate_storyboard_via_muse,
            api_base,
            hdrs,
            prompt,
            num_episodes=num_ep,
            duration=dur,
            aspect_ratio=ar,
            visual_style=vstyle,
            video_style=vtype,
            genre=genre,
            style_custom=style_custom,
            voice_gender=v_gender,
            voice_age=v_age,
            voice_accent=v_accent,
        )
    if sb:
        changed = False
        if sb.get("transition") != trans:
            sb["transition"] = trans
            changed = True
        if chars and not sb.get("characters"):
            sb["characters"] = chars
            changed = True
        if changed:
            storyboard.save_storyboard(sb)
    return sb


@app.patch("/studio/api/storyboards/{sb_id}")
def studio_patch_storyboard(sb_id: str, payload: dict = Body(default={}), _=Depends(studio_auth)):
    sb = storyboard.get_storyboard(sb_id)
    if not sb:
        raise HTTPException(404, "Storyboard tidak ditemukan")
    for k in ("title", "style", "characters", "genre", "video_style", "visual_style",
              "voice_gender", "voice_age", "voice_accent", "edit_transition", "color_grade", "watermark"):
        if k in payload:
            sb[k] = str(payload[k] or "").strip()
    if "transition" in payload and payload["transition"] in ("new", "lastframe", "extend"):
        sb["transition"] = payload["transition"]
    if "auto_ref" in payload:
        sb["auto_ref"] = bool(payload["auto_ref"])
    if "burn_sub" in payload:
        sb["burn_sub"] = bool(payload["burn_sub"])
    return storyboard.save_storyboard(sb)


@app.patch("/studio/api/storyboards/{sb_id}/episodes/{ep_num}")
def studio_patch_sb_episode(sb_id: str, ep_num: int, payload: dict = Body(default={}), _=Depends(studio_auth)):
    sb = storyboard.get_storyboard(sb_id)
    if not sb:
        raise HTTPException(404, "Storyboard tidak ditemukan")
    found = None
    for ep in sb.get("episodes") or []:
        if ep.get("num") == ep_num:
            if "title" in payload and str(payload["title"]).strip():
                ep["title"] = str(payload["title"]).strip()[:120]
            if "prompt" in payload:
                ep["prompt"] = str(payload["prompt"] or "").strip()
                ep["summary"] = ep["prompt"][:160]
            if "dialog" in payload:
                ep["dialog"] = str(payload["dialog"] or "").strip()
            if payload.get("reset_status"):
                ep["status"] = "pending"
            found = ep
            break
    if not found:
        raise HTTPException(404, f"Episode {ep_num} tidak ditemukan")
    storyboard.save_storyboard(sb)
    return found


@app.post("/studio/api/storyboards/{sb_id}/append-ai")
async def studio_append_sb_episode(sb_id: str, payload: dict = Body(default={}), _=Depends(studio_auth)):
    sb = storyboard.get_storyboard(sb_id)
    if not sb:
        raise HTTPException(404, "Storyboard tidak ditemukan")
    api_base = f"http://127.0.0.1:{CFG.port}"
    hdrs = {"x-api-key": CFG.api_key} if CFG.api_key else {}
    return await asyncio.to_thread(
        storyboard.append_episode_via_muse,
        api_base, hdrs, sb_id, hint=str(payload.get("hint") or "").strip(),
    )


@app.post("/studio/api/storyboards/{sb_id}/refs")
async def studio_add_sb_refs(sb_id: str, request: Request, _=Depends(studio_auth)):
    sb = storyboard.get_storyboard(sb_id)
    if not sb:
        raise HTTPException(404, "Storyboard tidak ditemukan")
    form = await request.form(max_files=6, max_fields=10)
    added = 0
    for fobj in form.getlist("images"):
        if not fobj or not hasattr(fobj, "read"):
            continue
        raw = await fobj.read()
        if not raw:
            continue
        ext = os.path.splitext(getattr(fobj, "filename", "") or "ref.jpg")[1].lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp"):
            ext = ".jpg"
        sb = await asyncio.to_thread(storyboard.add_ref_image, sb_id, raw, ext)
        added += 1
    if not added:
        raise HTTPException(400, "Unggah minimal 1 gambar referensi karakter")
    return sb


@app.delete("/studio/api/storyboards/{sb_id}/refs")
def studio_clear_sb_refs(sb_id: str, _=Depends(studio_auth)):
    sb = storyboard.clear_ref_images(sb_id)
    if not sb:
        raise HTTPException(404, "Storyboard tidak ditemukan")
    return sb


@app.post("/studio/api/storyboards/{sb_id}/bgm")
async def studio_set_sb_bgm(sb_id: str, request: Request, _=Depends(studio_auth)):
    if not storyboard.get_storyboard(sb_id):
        raise HTTPException(404, "Storyboard tidak ditemukan")
    form = await request.form(max_files=2, max_fields=5)
    fobj = form.get("bgm")
    if not fobj or not hasattr(fobj, "read"):
        raise HTTPException(400, "Pilih file audio BGM terlebih dahulu")
    raw = await fobj.read()
    ext = os.path.splitext(getattr(fobj, "filename", "") or "bgm.mp3")[1].lower() or ".mp3"
    path = await asyncio.to_thread(storyboard.set_storyboard_bgm, sb_id, raw, ext)
    return {"ok": True, "bgm_name": os.path.basename(path or "")}


@app.delete("/studio/api/storyboards/{sb_id}/bgm")
def studio_clear_sb_bgm(sb_id: str, _=Depends(studio_auth)):
    storyboard.clear_storyboard_bgm(sb_id)
    return {"ok": True}


@app.post("/studio/api/storyboards/{sb_id}/audit")
async def studio_audit_sb(sb_id: str, payload: dict = Body(default={}), _=Depends(studio_auth)):
    if not storyboard.get_storyboard(sb_id):
        raise HTTPException(404, "Storyboard tidak ditemukan")
    api_base = f"http://127.0.0.1:{CFG.port}"
    hdrs = {"x-api-key": CFG.api_key} if CFG.api_key else {}
    return await asyncio.to_thread(
        storyboard.audit_storyboard_clips,
        sb_id,
        run_speech_audit=bool(payload.get("speech_qc", False)),
        api_base=api_base,
        auth_headers=hdrs,
    )


@app.post("/studio/api/storyboards/{sb_id}/render/{ep_num}")
async def studio_render_sb_episode(sb_id: str, ep_num: int, _=Depends(studio_auth)):
    sb = storyboard.get_storyboard(sb_id)
    if not sb:
        raise HTTPException(404, "Storyboard tidak ditemukan")
    payload = await asyncio.to_thread(storyboard.build_episode_payload, sb, ep_num)
    req = VideoRequest(**payload)
    ref_images = await asyncio.to_thread(_prepare_reference_images, _video_references(req))
    _update_sb_episode_state(sb_id, ep_num, "processing")

    def _on_done(ok: bool, media_fn: str, acc_id: str, tid: str):
        _update_sb_episode_state(sb_id, ep_num, "done" if ok else "failed", tid=tid, media_fn=media_fn, acc_id=acc_id)

    res_job = _start_video_job(req, ref_images=ref_images, on_finished=_on_done)
    _update_sb_episode_state(sb_id, ep_num, "processing", tid=res_job["id"])
    return res_job


@app.post("/studio/api/storyboards/{sb_id}/render-auto")
async def studio_render_sb_auto(sb_id: str, payload: dict = Body(default={}), _=Depends(studio_auth)):
    sb = storyboard.get_storyboard(sb_id)
    if not sb:
        raise HTTPException(404, "Storyboard tidak ditemukan")
    with _SB_AUTO_LOCK:
        cur_job = _SB_AUTO_JOBS.get(sb_id)
        if cur_job and cur_job.get("running"):
            return {"ok": True, "auto_job": _sb_auto_snapshot(sb_id)}

    pending_eps = [e["num"] for e in (sb.get("episodes") or []) if e.get("status") != "done"]
    skip_on_fail = bool(payload.get("skip_on_fail", True))
    auto_merge = bool(payload.get("auto_merge", False))
    trans_style = str(payload.get("transition_style") or sb.get("edit_transition") or "auto")
    c_grade = str(payload.get("color_grade") or sb.get("color_grade") or "auto")
    burn_sub = bool(payload.get("burn_sub", sb.get("burn_sub", True)))
    watermark = str(payload.get("watermark") or sb.get("watermark") or "").strip()[:48]

    if not pending_eps:
        return {"ok": True, "message": "Semua episode sudah selesai dirender.", "auto_job": _sb_auto_snapshot(sb_id)}

    cancel_ev = threading.Event()
    job_state = {
        "running": True,
        "cancel": cancel_ev,
        "current_ep": pending_eps[0],
        "done": 0,
        "total": len(pending_eps),
        "failed": [],
        "phase": f"Menyiapkan render otomatis {len(pending_eps)} episode...",
        "merged_url": "",
        "error": "",
    }
    with _SB_AUTO_LOCK:
        _SB_AUTO_JOBS[sb_id] = job_state

    def _batch_worker():
        try:
            for idx, ep_num in enumerate(pending_eps):
                if cancel_ev.is_set():
                    job_state["phase"] = f"Dihentikan di Episode {ep_num}"
                    return
                job_state["current_ep"] = ep_num
                job_state["phase"] = f"Merender otomatis Ep {ep_num} ({idx + 1}/{len(pending_eps)})..."
                _update_sb_episode_state(sb_id, ep_num, "processing")

                task = None
                try:
                    cur_sb = storyboard.get_storyboard(sb_id)
                    if not cur_sb:
                        job_state["error"] = "Storyboard dihapus"
                        return
                    ep_payload = storyboard.build_episode_payload(cur_sb, ep_num)
                    req = VideoRequest(**ep_payload)
                    ref_images = _prepare_reference_images(_video_references(req))
                    kinds = _reference_kinds(ref_images)
                    if (req.video_mode or "").strip().lower() in ("edit", "restyle", "编辑"):
                        ref_images, kinds = videos_first(ref_images, kinds)
                    prompt = build_video_prompt(req, kinds)
                    task = store.create_task("video", req.prompt)
                    tid = task["id"]
                    store.update_task(tid, api_prompt=prompt, queue_elapsed=0.0, progress=10)
                    _update_sb_episode_state(sb_id, ep_num, "processing", tid=tid)
                    timing = TaskTiming(store, tid)

                    def _on_acq():
                        timing.acquired()
                        store.update_task(tid, progress=15)

                    res, acc_id = _run_generation(
                        prompt,
                        "video",
                        req.timeout or CFG.video_timeout,
                        on_progress=lambda p: store.update_task(tid, progress=p),
                        reference_images=ref_images,
                        on_acquired=_on_acq,
                        on_account=timing.account,
                        on_queue=timing.queued,
                        on_error=timing.error,
                        stop_event=cancel_ev,
                        preferred_id=getattr(req, "preferred_account_id", None),
                    )
                    vurl = media_url(res["filename"])
                    store.update_task(
                        tid,
                        status="completed",
                        progress=100,
                        account=acc_id,
                        **timing.finish(),
                        url=vurl,
                        video={"url": vurl},
                        result={"url": vurl, "filename": res["filename"], "bytes": res["size"], "kind": res["kind"]},
                    )
                    _update_sb_episode_state(sb_id, ep_num, "done", tid=tid, media_fn=res["filename"], acc_id=acc_id)
                    job_state["done"] += 1
                except Exception as exc:  # noqa: BLE001
                    if task:
                        store.update_task(task["id"], status="cancelled" if cancel_ev.is_set() else "failed", error=str(exc))
                    _update_sb_episode_state(sb_id, ep_num, "failed")
                    if cancel_ev.is_set():
                        job_state["phase"] = f"Dihentikan di Episode {ep_num}"
                        return
                    job_state["failed"].append(ep_num)
                    if not skip_on_fail:
                        job_state["error"] = f"Ep {ep_num} gagal: {exc}"
                        job_state["phase"] = f"Terhenti di Episode {ep_num}"
                        return

            if auto_merge and not cancel_ev.is_set():
                cur_sb = storyboard.get_storyboard(sb_id)
                done_cnt = sum(1 for e in ((cur_sb or {}).get("episodes") or []) if e.get("status") == "done")
                if cur_sb and done_cnt >= 2:
                    job_state["phase"] = f"Menggabungkan {done_cnt} episode secara Pro..."
                    cur_sb["edit_transition"] = trans_style
                    cur_sb["color_grade"] = c_grade
                    cur_sb["burn_sub"] = burn_sub
                    cur_sb["watermark"] = watermark
                    storyboard.save_storyboard(cur_sb)
                    out_path, _ = storyboard.merge_episodes_ffmpeg(
                        sb_id,
                        transition_style=trans_style,
                        progress_cb=lambda msg: job_state.update({"phase": msg}),
                    )
                    os.makedirs(CFG.media_dir, exist_ok=True)
                    media_name = f"serial_{sb_id}.mp4"
                    shutil.copy2(out_path, os.path.join(CFG.media_dir, media_name))
                    job_state["merged_url"] = f"/v1/media/{media_name}"
            job_state["phase"] = f"Selesai! {job_state['done']}/{job_state['total']} episode dirender."
        except Exception as exc:  # noqa: BLE001
            job_state["error"] = str(exc)
            job_state["phase"] = f"Error: {exc}"
        finally:
            job_state["running"] = False

    threading.Thread(target=_batch_worker, daemon=True).start()
    return {"ok": True, "auto_job": _sb_auto_snapshot(sb_id)}


@app.post("/studio/api/storyboards/{sb_id}/render-auto/cancel")
def studio_cancel_sb_auto(sb_id: str, _=Depends(studio_auth)):
    with _SB_AUTO_LOCK:
        st = _SB_AUTO_JOBS.get(sb_id)
        if st and st.get("running"):
            st["cancel"].set()
            st["phase"] = "Menghentikan proses berantai..."
    return {"ok": True, "auto_job": _sb_auto_snapshot(sb_id)}


@app.post("/studio/api/storyboards/{sb_id}/merge")
async def studio_merge_storyboard(sb_id: str, payload: dict = Body(default={}), _=Depends(studio_auth)):
    sb = storyboard.get_storyboard(sb_id)
    if not sb:
        raise HTTPException(404, "Storyboard tidak ditemukan")
    sb["edit_transition"] = str(payload.get("transition_style") or sb.get("edit_transition") or "auto")
    sb["color_grade"] = str(payload.get("color_grade") or sb.get("color_grade") or "auto")
    if "burn_sub" in payload:
        sb["burn_sub"] = bool(payload["burn_sub"])
    if "watermark" in payload:
        sb["watermark"] = str(payload.get("watermark") or "").strip()[:48]
    storyboard.save_storyboard(sb)

    out_path, count = await asyncio.to_thread(
        storyboard.merge_episodes_ffmpeg,
        sb_id,
        transition_style=sb["edit_transition"],
    )
    os.makedirs(CFG.media_dir, exist_ok=True)
    media_name = f"serial_{sb_id}.mp4"
    shutil.copy2(out_path, os.path.join(CFG.media_dir, media_name))
    return {"ok": True, "url": f"/v1/media/{media_name}", "filename": media_name, "count": count}


@app.post("/studio/api/edit-pro")
async def studio_edit_pro(request: Request, _=Depends(studio_auth)):
    form = await request.form(max_files=24, max_fields=30)
    tmp_dir = tempfile.mkdtemp(prefix="m2a_webedit_")
    try:
        vid_paths: list[str] = []
        raw_existing = str(form.get("existing_media") or "").strip()
        if raw_existing:
            for item in re.split(r"[\s,]+", raw_existing):
                fn = os.path.basename(item.strip())
                if fn:
                    cand = os.path.join(CFG.media_dir, fn)
                    if os.path.isfile(cand):
                        vid_paths.append(cand)
        for idx, vf in enumerate(form.getlist("videos")):
            if not vf or not hasattr(vf, "read"):
                continue
            raw = await vf.read()
            if not raw:
                continue
            ext = os.path.splitext(getattr(vf, "filename", "") or "clip.mp4")[1].lower()
            if ext not in (".mp4", ".mov", ".mkv", ".webm", ".m4v"):
                ext = ".mp4"
            p = os.path.join(tmp_dir, f"in_{idx:03d}{ext}")
            with open(p, "wb") as f:
                f.write(raw)
            vid_paths.append(p)
        if not vid_paths:
            raise HTTPException(400, "Minimal unggah atau pilih 1 file video.")

        bgm_path = ""
        bgm_field = form.get("bgm")
        if bgm_field and hasattr(bgm_field, "read"):
            raw_b = await bgm_field.read()
            if raw_b:
                bext = os.path.splitext(getattr(bgm_field, "filename", "") or "bgm.mp3")[1].lower() or ".mp3"
                bgm_path = os.path.join(tmp_dir, f"bgm{bext}")
                with open(bgm_path, "wb") as bf:
                    bf.write(raw_b)

        aspect_ratio = str(form.get("aspect_ratio") or "")
        try:
            speed = float(form.get("speed") or 1.0)
        except ValueError:
            speed = 1.0
        color_grade = str(form.get("color_grade") or "auto")
        transition_style = str(form.get("transition_style") or "auto")
        trim_range = video_merge.parse_time_range(str(form.get("trim_range") or ""))
        watermark = str(form.get("watermark") or "").strip()[:48]

        os.makedirs(CFG.media_dir, exist_ok=True)
        media_name = f"vedit_web_{int(time.time())}_{uuid.uuid4().hex[:6]}.mp4"
        out_path = os.path.join(CFG.media_dir, media_name)

        count = await asyncio.to_thread(
            video_merge.edit_video_pro,
            vid_paths,
            out_path,
            aspect_ratio=aspect_ratio,
            speed=speed,
            trim_range=trim_range,
            color_grade=color_grade,
            blur_bg=True,
            transition_style=transition_style,
            bgm_path=bgm_path,
            watermark=watermark,
        )
        return {
            "ok": True,
            "url": f"/v1/media/{media_name}",
            "filename": media_name,
            "count": count,
            "bytes": os.path.getsize(out_path) if os.path.isfile(out_path) else 0,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ------------------------- Studio Narasi Web API -------------------------
_NAR_JOBS_LOCK = threading.Lock()
_NAR_CREATE_JOBS: dict[str, dict] = {}
_NAR_AUTO_JOBS: dict[str, dict] = {}


@app.get("/studio/api/narration")
def studio_list_narration(_=Depends(studio_auth)):
    return {"projects": narration_studio.list_projects(include_unowned=True)}


@app.post("/studio/api/narration")
async def studio_create_narration(request: Request, _=Depends(studio_auth)):
    form = await request.form(max_files=2, max_fields=8)
    fobj = form.get("audio")
    if not fobj or not hasattr(fobj, "read"):
        raise HTTPException(400, "Unggah file audio (.mp3/.m4a/.wav/.ogg) terlebih dahulu")
    raw = await fobj.read()
    if not raw:
        raise HTTPException(400, "File audio kosong")
    ext = os.path.splitext(getattr(fobj, "filename", "") or "audio.mp3")[1].lower() or ".mp3"
    theme = str(form.get("theme") or "").strip()
    ar = str(form.get("aspect_ratio") or "9:16")
    try:
        bg_vol = float(form.get("ai_bg_volume") or 0.10)
    except ValueError:
        bg_vol = 0.10

    narration_studio.ensure_dirs()
    aud_path = os.path.join(narration_studio.NAR_ASSETS_DIR, f"web_aud_{uuid.uuid4().hex[:8]}{ext}")
    with open(aud_path, "wb") as af:
        af.write(raw)

    job_id = "nj_" + uuid.uuid4().hex[:8]
    jstate = {"id": job_id, "running": True, "phase": "Mentranskrip audio narasi...", "project_id": "", "error": ""}
    with _NAR_JOBS_LOCK:
        _NAR_CREATE_JOBS[job_id] = jstate

    def _run():
        try:
            api_base = f"http://127.0.0.1:{CFG.port}"
            hdrs = {"x-api-key": CFG.api_key} if CFG.api_key else {}
            proj = narration_studio.create_project_from_audio(
                api_base, hdrs, aud_path, theme=theme, aspect_ratio=ar, ai_bg_volume=bg_vol,
                progress_cb=lambda msg: jstate.update({"phase": msg}),
            )
            jstate["project_id"] = proj["id"]
            jstate["phase"] = "Selesai!"
        except Exception as exc:  # noqa: BLE001
            jstate["error"] = str(exc)
            jstate["phase"] = f"Gagal: {exc}"
        finally:
            jstate["running"] = False

    threading.Thread(target=_run, daemon=True).start()
    return jstate


@app.get("/studio/api/narration/jobs/{job_id}")
def studio_nar_create_status(job_id: str, _=Depends(studio_auth)):
    with _NAR_JOBS_LOCK:
        st = _NAR_CREATE_JOBS.get(job_id)
        if not st:
            raise HTTPException(404, "Job narasi tidak ditemukan")
        return dict(st)


@app.get("/studio/api/narration/{proj_id}")
def studio_get_narration(proj_id: str, _=Depends(studio_auth)):
    proj = narration_studio.get_project(proj_id)
    if not proj:
        raise HTTPException(404, "Proyek narasi tidak ditemukan")
    out = dict(proj)
    with _NAR_JOBS_LOCK:
        ast = _NAR_AUTO_JOBS.get(proj_id)
        out["auto_job"] = {k: v for k, v in ast.items() if k != "cancel"} if ast else {"running": False}
    return out


@app.delete("/studio/api/narration/{proj_id}")
def studio_delete_narration(proj_id: str, _=Depends(studio_auth)):
    if not narration_studio.delete_project(proj_id):
        raise HTTPException(404, "Proyek narasi tidak ditemukan")
    return {"ok": True}


@app.post("/studio/api/narration/{proj_id}/insert")
def studio_nar_insert(proj_id: str, payload: dict = Body(default={}), _=Depends(studio_auth)):
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(400, "Deskripsi adegan sisipan tidak boleh kosong")
    after_num = int(payload.get("after_num") or 1)
    dur = max(4, min(30, int(payload.get("duration") or 15)))
    title = str(payload.get("title") or "Sisipan Kisah").strip()[:60]
    proj = narration_studio.insert_story_after(proj_id, after_num, title=title, prompt=prompt, duration=dur)
    if not proj:
        raise HTTPException(404, "Proyek narasi tidak ditemukan")
    return proj


@app.patch("/studio/api/narration/{proj_id}/segments/{seg_num}")
def studio_nar_patch_seg(proj_id: str, seg_num: int, payload: dict = Body(default={}), _=Depends(studio_auth)):
    proj = narration_studio.get_project(proj_id)
    if not proj:
        raise HTTPException(404, "Proyek narasi tidak ditemukan")
    for s in proj.get("segments") or []:
        if s.get("num") == seg_num:
            if "prompt" in payload:
                s["prompt"] = str(payload["prompt"] or "").strip()
                s["status"] = "pending"
            narration_studio.save_project(proj)
            return s
    raise HTTPException(404, f"Segmen {seg_num} tidak ditemukan")


@app.post("/studio/api/narration/{proj_id}/render/{seg_num}")
async def studio_nar_render_seg(proj_id: str, seg_num: int, _=Depends(studio_auth)):
    proj = narration_studio.get_project(proj_id)
    if not proj:
        raise HTTPException(404, "Proyek narasi tidak ditemukan")
    seg = next((s for s in (proj.get("segments") or []) if s.get("num") == seg_num), None)
    if not seg:
        raise HTTPException(404, f"Segmen {seg_num} tidak ditemukan")
    payload = await asyncio.to_thread(narration_studio.build_segment_payload, proj, seg_num)
    req = VideoRequest(**payload)
    ref_images = await asyncio.to_thread(_prepare_reference_images, _video_references(req))
    seg["status"] = "processing"
    narration_studio.save_project(proj)

    def _on_done(ok: bool, media_fn: str, acc_id: str, tid: str):
        cur = narration_studio.get_project(proj_id)
        if not cur:
            return
        cur_seg = next((s for s in (cur.get("segments") or []) if s.get("num") == seg_num), None)
        if not cur_seg:
            return
        if ok and media_fn:
            raw_path = os.path.join(CFG.media_dir, media_fn)
            try:
                mixed_path = narration_studio.mix_segment_audio(cur, cur_seg, raw_path)
                cur_seg["mixed_video"] = mixed_path
                mixed_name = f"narseg_{proj_id}_{seg_num}.mp4"
                shutil.copy2(mixed_path, os.path.join(CFG.media_dir, mixed_name))
                cur_seg["mixed_media_name"] = mixed_name
            except Exception as exc:  # noqa: BLE001
                log.warning("Gagal mix audio segmen %s: %s", seg_num, exc)
            cur_seg["status"] = "done"
            cur_seg["raw_filename"] = media_fn
            if acc_id:
                cur_seg["account_id"] = acc_id
                if not cur.get("pinned_account_id"):
                    cur["pinned_account_id"] = acc_id
        else:
            cur_seg["status"] = "failed"
        cur_seg["task_id"] = tid
        narration_studio.save_project(cur)

    return _start_video_job(req, ref_images=ref_images, on_finished=_on_done)


@app.post("/studio/api/narration/{proj_id}/merge")
async def studio_nar_merge(proj_id: str, payload: dict = Body(default={}), _=Depends(studio_auth)):
    proj = narration_studio.get_project(proj_id)
    if not proj:
        raise HTTPException(404, "Proyek narasi tidak ditemukan")
    trans = str(payload.get("transition_style") or proj.get("edit_transition") or "cut")
    proj["edit_transition"] = trans
    proj["color_grade"] = str(payload.get("color_grade") or proj.get("color_grade") or "auto")
    if "burn_subtitles" in payload:
        proj["burn_subtitles"] = bool(payload["burn_subtitles"])
    if "watermark" in payload:
        proj["watermark"] = str(payload["watermark"] or "").strip()[:48]
    narration_studio.save_project(proj)
    _, media_name, count = await asyncio.to_thread(
        narration_studio.merge_project_ffmpeg, proj_id, transition_style=trans
    )
    return {"ok": True, "url": f"/v1/media/{media_name}", "filename": media_name, "count": count}



# ------------------------- 账号自动保活与静默续期 -------------------------
KEEPALIVE_LOCK = asyncio.Lock()
KEEPALIVE_STATE = {
    "running": False,
    "last_run": None,
    "last_result": None,
    "next_run": None,
}


def _probe_account_sync(aid: str, check_quota: bool = False) -> dict:
    """Verify the upstream session through this account's saved route."""
    try:
        with _account_operation(aid) as acc:
            if not acc.get("cookies"):
                return {"ok": False, "id": aid, "label": acc.get("label", aid), "error": "账号无有效 cookie"}
            res = engine.renew_session_http(acc["cookies"], acc.get("cookies_exp"), wake_vm=True,
                                            **({"proxy": _account_proxy(acc)} if _account_proxy(acc) else {}))
            store.update_account(
                aid,
                cookies=res["cookies"],
                cookies_exp=res["cookies_exp"],
                ok=True if res.get("ok") else False,
                synced_at=int(time.time()),
            )
            vm_state = res.get("vm_state") or "RUNNING"
            ot_note = "免密续签30天 · " if res.get("one_tap_renewed") else ""
            store.touch_keepalive(aid, True, f"会话有效 · {ot_note}自动保活 (VM: {vm_state})")
            quota = acc.get("quota")
            if check_quota and GEN_LOCK.acquire(blocking=False):
                try:
                    engine.start()
                    quota = engine.quota(res["cookies"], res["cookies_exp"],
                                         account_id=aid)
                    if not quota.get("found"):
                        raise MuseGenerationError("额度面板未读到有效数据；旧缓存未覆盖")
                    quota["checked_at"] = int(time.time())
                    store.update_account(aid, quota=quota)
                except Exception as qe:  # noqa: BLE001
                    log.warning("读取账号 %s 额度失败: %s", aid, qe)
                finally:
                    GEN_LOCK.release()
            updated = store.get_account(aid) or {}
            updated_exp = updated.get("cookies_exp") or {}
            return {
                "ok": True,
                "id": aid,
                "label": acc.get("label", aid),
                "vm_id": res.get("vm_id"),
                "vm_state": vm_state,
                "wake_ok": res.get("wake_ok"),
                "one_tap_renewed": bool(res.get("one_tap_renewed")),
                "expires_at": updated.get("expires_at"),
                "sess_expires_at": updated_exp.get("hatch_sess"),
                "onetap_expires_at": updated_exp.get("__Host-hatch_one_tap"),
                "quota": quota,
            }
    except HTTPException as exc:
        return {"ok": False, "id": aid, "busy": exc.status_code == 409, "error": str(exc.detail)}
    except MuseAuthError as exc:
        store.touch_keepalive(aid, False, f"保活认证失败: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc)}
    except MuseSessionUnavailable as exc:
        _persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
        store.touch_keepalive(aid, None, f"保活未确认（保留账号状态）: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc), "cookies_rotated": exc.rotated}
    except Exception as exc:
        store.touch_keepalive(aid, None, f"保活未确认（保留账号状态）: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc)}


async def run_keepalive_all(force: bool = False) -> dict:
    """执行账号保活：force=True 时强制刷新所有启用账号，否则刷新临期/未检账号并保持 VM 热备。"""
    async with KEEPALIVE_LOCK:
        now = int(time.time())
        KEEPALIVE_STATE["running"] = True
        KEEPALIVE_STATE["last_run"] = now
        results = []
        skipped = []

        try:
            include_disabled = getattr(CFG, "keepalive_disabled_accounts", False)
            accounts = [a for a in store.list_accounts() if include_disabled or a.get("enabled", True)]
            for a in accounts:
                aid = a["id"]
                label = a.get("label", aid)
                exp_at = a.get("expires_at")
                last_ka = a.get("last_keepalive") or 0

                needs_run = (
                    force
                    or not last_ka
                    or bool(a.get("one_tap_due"))
                    or ((now - last_ka) > 6 * 3600 and
                        (not exp_at or exp_at - now < 36 * 3600 or
                         a.get("ok") is not True))
                )
                if not needs_run:
                    skipped.append({"id": aid, "label": label, "reason": "会话充足且近期已保活"})
                    continue

                log.info("【自动保活】正在为账号 %s (%s) 执行静默续期与 VM 唤醒...", label, aid)
                res = await asyncio.to_thread(_probe_account_sync, aid, False)
                results.append(res)
                log.info("【自动保活】账号 %s 执行结果: ok=%s expires_at=%s", label, res.get("ok"), res.get("expires_at"))
                await asyncio.sleep(0.5)

            summary = {
                "checked_at": now,
                "refreshed_count": len(results),
                "refreshed": results,
                "skipped_count": len(skipped),
                "skipped": skipped,
            }
            KEEPALIVE_STATE["last_result"] = summary
            KEEPALIVE_STATE["next_run"] = now + 900
            return summary
        finally:
            KEEPALIVE_STATE["running"] = False


def _warmup_browser_sync():
    """后台静默预热浏览器与首个可用账号的 WebSocket 隧道，使重启后首条请求也秒回。"""
    if getattr(engine, "current_acc_id", None) and engine.page is not None:
        return
    if not GEN_LOCK.acquire(blocking=False):
        return
    acc = None
    try:
        acc = ACCOUNT_POOL.acquire(rotate=False, timeout=0.1, record_use=False)
        log.info("【浏览器预热】正在后台预热账号 %s (%s) 的热备标签页...", acc.get("label"), acc["id"])
        _bind_account_proxy(acc)
        refreshed = _renew_and_persist(acc["id"], wake_vm=True, force=False) or acc
        engine.start()
        engine.ensure_page(refreshed["cookies"], refreshed.get("cookies_exp"), account_id=acc["id"])
        log.info("【浏览器预热】账号 %s (%s) 热备标签页与 WebSocket 已就绪", acc.get("label"), acc["id"])
    except Exception as exc:  # noqa: BLE001
        log.warning("【浏览器预热】预热异常: %s", exc)
    finally:
        # Warmup runs in a worker thread; do not retain its account reservation or page.
        engine.close_current_page()
        _clear_account_proxy()
        if acc:
            ACCOUNT_POOL.release(acc["id"])
        GEN_LOCK.release()


def _cleanup_storage_sync() -> dict:
    """定期回收残留临时下载目录，并按可选 MUSE2API_MEDIA_RETENTION_DAYS 清理超期媒体文件。"""
    now = time.time()
    removed_temp = 0
    removed_media = 0
    dl_ttl = getattr(CFG, "download_temp_ttl", 7200) or 7200
    if os.path.isdir(CFG.download_dir):
        for name in os.listdir(CFG.download_dir):
            p = os.path.join(CFG.download_dir, name)
            try:
                if now - os.stat(p).st_mtime > dl_ttl:
                    if os.path.isdir(p):
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        os.remove(p)
                    removed_temp += 1
            except OSError:
                pass
    retention_days = getattr(CFG, "media_retention_days", 0) or 0
    if retention_days > 0 and os.path.isdir(CFG.media_dir):
        cutoff = now - retention_days * 86400
        for name in os.listdir(CFG.media_dir):
            p = os.path.join(CFG.media_dir, name)
            try:
                if os.path.isfile(p) and os.stat(p).st_mtime < cutoff:
                    os.remove(p)
                    _clear_media_thumbnail(name)
                    removed_media += 1
            except OSError:
                pass
    if removed_temp or removed_media:
        log.info("【存储回收】已清理临时下载目录 %d 项，超期媒体 %d 项", removed_temp, removed_media)
    return {"removed_temp": removed_temp, "removed_media": removed_media}


async def _keepalive_loop():
    """后台常驻守护任务：每 15 分钟轮询一次账号健康状态（48h VM 保活 + 30d One-Tap 免密续签）。"""
    log.info("【自动保活守护进程】已启动，检测周期: 15 分钟（已启用 One-Tap 30d/90d 自动免密续签）")
    await asyncio.sleep(1)
    try:
        await asyncio.to_thread(_cleanup_storage_sync)
    except Exception:
        pass
    try:
        await asyncio.to_thread(_check_update_sync, True)
    except Exception:
        pass
    try:
        await asyncio.to_thread(_warmup_browser_sync)
    except Exception as e:  # noqa: BLE001
        log.warning("【浏览器预热】异常: %s", e)
    tick = 0
    while True:
        tick += 1
        if tick % 4 == 0:
            try:
                await asyncio.to_thread(_cleanup_storage_sync)
            except Exception:
                pass
        try:
            await asyncio.to_thread(_check_update_sync, True)
        except Exception:
            pass
        try:
            await run_keepalive_all(force=False)
        except Exception as e:  # noqa: BLE001
            log.error("【自动保活守护进程】轮询异常: %s", e)
        await asyncio.sleep(900)


@app.post("/admin/accounts/keepalive")
async def trigger_keepalive_all(force: bool = True, _=Depends(auth)):
    """管理员手动触发一次全账号保活续期。"""
    if KEEPALIVE_STATE["running"]:
        return {"status": "busy", "message": "保活任务正在执行中，请稍候"}
    return await run_keepalive_all(force=force)


@app.post("/admin/accounts/{aid}/keepalive")
async def trigger_keepalive_single(aid: str, _=Depends(auth)):
    """手动针对单个账号执行保活续期。"""
    return await asyncio.to_thread(_probe_account_sync, aid, False)


@app.get("/admin/keepalive/status")
def get_keepalive_status(_=Depends(auth)):
    """获取保活守护协程状态。"""
    return KEEPALIVE_STATE


# ------------------------- 仓库实时更新检测、通知与一键在线升级 -------------------------
REPO_SLUG = os.environ.get("MUSE2API_REPOSITORY", "czg86389-hub/muse2api")
if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", REPO_SLUG):
    raise ValueError("Invalid MUSE2API_REPOSITORY")
REPO_REF = os.environ.get("MUSE2API_REPO_REF", "main")
REPO_URL = f"https://github.com/{REPO_SLUG}"
MANAGED_DEPLOYMENT = os.environ.get("MUSE2API_MANAGED_DEPLOYMENT", "0") == "1"
TRACKED_REPO_PATHS = [
    "app.py", "engine.py", "store.py", "cdp.py", "config.py", "proxy.py",
    "generation_timing.py", "thumbnails.py", "GENERATION_QUEUE.md", "VERSION_REPORTING.md",
    "admin.html", "README.md", "version.json", "requirements.txt",
    "Dockerfile", "docker-compose.yml", ".env.example", ".gitignore",
    "LICENSE", "extension", "deploy", "tools", "web",
]
_UPDATE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


def _read_env_key(key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    path = os.path.join(CFG.base_dir, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f.read().splitlines():
                s = ln.strip()
                if s.startswith(key + "="):
                    return s.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def _read_local_version() -> dict:
    p = os.path.join(BASE_DIR, "version.json")
    try:
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
            if isinstance(obj, dict):
                return obj
    except Exception:
        pass
    return {"version": "1.5.0", "highlights": []}


def _installed_sha_file() -> str:
    return os.path.join(CFG.data_dir, ".installed_sha")


def _git(args: list[str], timeout: int = 30):
    import subprocess
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", "-c", f"safe.directory={BASE_DIR}", *args],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def _ensure_git_repo(token: str = ""):
    """确保 BASE_DIR 已初始化为绑定 czg86389-hub/muse2api 的 Git 仓库。"""
    git_dir = os.path.join(BASE_DIR, ".git")
    remote_url = f"https://x-access-token:{token}@github.com/{REPO_SLUG}.git" if token else f"{REPO_URL}.git"
    if not os.path.isdir(git_dir):
        _git(["init", "-b", "main"])
        _git(["remote", "add", "origin", remote_url])
    else:
        _git(["remote", "set-url", "origin", remote_url])
    _git(["config", "user.name", "czg86389-hub"])
    _git(["config", "user.email", "czg86389-hub@users.noreply.github.com"])


def _check_update_sync(force: bool = False, _auto_upgrade: bool = False) -> dict:
    """A check is read-only. Report installed files and remote state separately."""
    now = time.time()
    if not force and _UPDATE_CACHE["data"] and now - _UPDATE_CACHE["ts"] < 90:
        return _UPDATE_CACHE["data"]
    import requests
    from urllib.parse import quote
    local = _read_local_version()
    local_version = str(local.get("version") or "unknown")
    local_sha = os.environ.get("MUSE2API_BUILD_SHA", "").strip()
    has_git = os.path.exists(os.path.join(BASE_DIR, ".git"))
    if not local_sha and has_git:
        result = _git(["rev-parse", "HEAD"])
        if result.returncode == 0:
            local_sha = result.stdout.strip()
    if not local_sha and os.path.isfile(_installed_sha_file()):
        with open(_installed_sha_file()) as f:
            local_sha = f.read().strip()
    local_sha = local_sha[:7]
    local_dirty = False
    if has_git:
        changed = _git(["status", "--porcelain", "--", *TRACKED_REPO_PATHS])
        local_dirty = changed.returncode == 0 and bool(changed.stdout.strip())
    remote_version, remote_sha, remote_commit, remote_msg, remote_time = "", "", "", "", ""
    commits, highlights, highlights_en, errors = [], [], [], []
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "muse2api-updater"}
    token = _read_env_key("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.get(
            f"https://api.github.com/repos/{REPO_SLUG}/commits",
            params={"sha": REPO_REF, "per_page": 5}, headers=headers, timeout=6)
        response.raise_for_status()
        raw_commits = response.json()
        remote_commit = raw_commits[0]["sha"] if raw_commits else ""
        for commit in raw_commits:
            info = commit.get("commit") or {}
            commits.append({"sha": commit["sha"][:7], "message": info.get("message", "").split("\n")[0],
                            "date": (info.get("committer") or {}).get("date", ""),
                            "url": commit.get("html_url") or REPO_URL})
        if commits:
            remote_sha, remote_msg, remote_time = (commits[0][k] for k in ("sha", "message", "date"))
    except Exception:
        errors.append("远端提交读取失败")
    # Pin release notes and version to the same commit as the reported remote SHA.
    try:
        response = requests.get(
            f"https://raw.githubusercontent.com/{REPO_SLUG}/{quote(remote_commit or REPO_REF, safe='')}/version.json",
            timeout=6)
        response.raise_for_status()
        remote = response.json()
        remote_version = str(remote.get("version") or "")
        highlights = list(remote.get("highlights") or [])
        highlights_en = list(remote.get("highlights_en") or [])
    except Exception:
        errors.append("远端版本文件读取失败")
    verified = bool(local_sha and remote_sha and remote_version)
    has_update = bool((local_sha and remote_sha and local_sha != remote_sha) or
                      (remote_version and local_version != remote_version))
    data = {"repo_url": REPO_URL, "repo_ref": REPO_REF, "has_git": has_git,
            "local_version": local_version, "local_sha": local_sha,
            "remote_version": remote_version, "remote_sha": remote_sha, "remote_commit": remote_commit,
            "remote_msg": remote_msg, "remote_time": remote_time,
            "has_update": has_update, "up_to_date": (not has_update and not local_dirty) if verified else None,
            "local_dirty": local_dirty,
            "check_error": "; ".join(errors), "managed_deployment": MANAGED_DEPLOYMENT,
            "highlights": highlights, "highlights_en": highlights_en,
            "recent_commits": commits, "checked_at": int(now)}
    _UPDATE_CACHE.update(ts=now, data=data)
    return data


def _upgrade_from_github_sync() -> dict:
    """Explicit upgrades pin one verified remote commit and preserve deployment data."""
    if MANAGED_DEPLOYMENT:
        raise HTTPException(409, "此实例通过镜像部署，请从配置的仓库分支构建并更新容器")
    if GEN_LOCK.locked() or any(t.get("status") in ("queued", "processing") for t in store.tasks.values()):
        raise HTTPException(409, "仍有任务排队或运行，请等待任务完成后更新")
    import requests
    import tarfile
    target = _check_update_sync(force=True, _auto_upgrade=False).get("remote_commit", "")
    if not re.fullmatch(r"[0-9a-f]{40}", target):
        raise HTTPException(502, "无法确认远端目标提交，未执行更新")
    upgraded_via = ""
    try:
        _ensure_git_repo(_read_env_key("GITHUB_TOKEN"))
        for command in (["fetch", "origin", REPO_REF],
                        ["checkout", "-f", target, "--", "."],
                        ["reset", "--mixed", target]):
            result = _git(command, timeout=45)
            result.check_returncode()
        upgraded_via = "git"
    except Exception as exc:
        log.warning("Git 更新未完成，尝试固定提交归档 (%s)", type(exc).__name__)
    if not upgraded_via:
        response = requests.get(f"https://codeload.github.com/{REPO_SLUG}/tar.gz/{target}", timeout=60)
        if response.status_code != 200:
            raise HTTPException(502, f"下载更新包失败 (HTTP {response.status_code})")
        with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
            for member in archive.getmembers():
                parts = member.name.split("/", 1)
                if len(parts) < 2 or not parts[1]:
                    continue
                rel = parts[1].replace("\\", "/")
                if rel.startswith("/") or ".." in rel.split("/") or rel == ".env" or rel.startswith("data/") or rel.startswith(".git/"):
                    continue
                path = os.path.join(BASE_DIR, rel)
                if member.isdir():
                    os.makedirs(path, exist_ok=True)
                elif member.isfile():
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with archive.extractfile(member) as source, open(path, "wb") as out:
                        out.write(source.read())
        upgraded_via = "tarball"
    # Record what was installed, never a newer remote HEAD observed after the download.
    with open(_installed_sha_file(), "w") as f:
        f.write(target)
    _UPDATE_CACHE["ts"] = 0.0
    status = _check_update_sync(force=True, _auto_upgrade=False)
    status["local_sha"] = target[:7]
    status["has_update"] = bool(status.get("remote_sha") and status["remote_sha"] != target[:7])
    status["up_to_date"] = not status["has_update"] if status.get("remote_sha") else None
    return {"ok": True, "via": upgraded_via, "installed_sha": target,
            "message": f"已安装版本 {_read_local_version().get('version')} ({target[:7]})", "status": status}


@app.get("/admin/update/check")
@app.get("/admin/repo/status")
async def admin_check_update(force: bool = False):
    """供所有已部署节点实时检测 GitHub 官方仓库是否有新版本更新。"""
    return await asyncio.to_thread(_check_update_sync, force)


@app.post("/admin/update/upgrade")
@app.post("/admin/repo/pull")
async def admin_upgrade_now(payload: dict = Body(default={}), _=Depends(auth)):
    """一键从 GitHub 官方仓库拉取最新更新并自动平滑重启服务。"""
    res = await asyncio.to_thread(_upgrade_from_github_sync)
    restart = payload.get("restart", True) if isinstance(payload, dict) else True
    if restart:
        def _delayed_restart():
            time.sleep(0.5)
            try:
                engine.stop()
            except Exception:
                pass
            os._exit(0)
        threading.Thread(target=_delayed_restart, daemon=True).start()
    return res


@app.post("/admin/repo/push")
async def admin_repo_push(payload: dict = Body(default={}), _=Depends(auth)):
    """维护者专用：将当前节点核心代码推送到 GitHub 仓库（自动过滤 .env 与 data 目录）。"""
    msg = (payload.get("message") or "").strip() or f"chore: sync update ({time.strftime('%Y-%m-%d %H:%M:%S')})"
    new_token = (payload.get("github_token") or "").strip()
    if new_token:
        _persist_env("GITHUB_TOKEN", new_token)
        os.environ["GITHUB_TOKEN"] = new_token
    token = new_token or _read_env_key("GITHUB_TOKEN")

    def _do_push():
        _ensure_git_repo(token)
        existing_paths = [p for p in TRACKED_REPO_PATHS if os.path.exists(os.path.join(BASE_DIR, p))]
        _git(["add", "--", *existing_paths])
        st = _git(["status", "--porcelain", "--", *existing_paths])
        committed = False
        if st.stdout.strip():
            c_res = _git(["commit", "-m", msg])
            if c_res.returncode != 0:
                err_c = re.sub(r"x-access-token:[^@\s]+@", "x-access-token:***@",
                               (c_res.stderr or c_res.stdout or "").strip())
                raise HTTPException(500, f"Git commit 失败: {err_c[:300]}")
            committed = True
        p_res = _git(["push", "origin", "HEAD:main"], timeout=60)
        if p_res.returncode != 0:
            err = re.sub(r"x-access-token:[^@\s]+@", "x-access-token:***@",
                         (p_res.stderr or p_res.stdout or "").strip())
            raise HTTPException(500, f"Git push 失败: {err[:300]}")
        _UPDATE_CACHE["ts"] = 0.0
        status = _check_update_sync(force=True)
        return {
            "ok": True,
            "committed": committed,
            "message": "已成功提交并推送到 GitHub 仓库",
            "status": status,
        }

    return await asyncio.to_thread(_do_push)


@app.on_event("startup")
async def _startup():
    for task in list(store.tasks.values()):
        if task.get("kind") in ("image", "video") and task.get("status") in ("queued", "processing"):
            store.update_task(task["id"], status="failed", error="服务重启中断了任务，请重新提交")
    if _seed_overload_from_tasks(store.list_tasks(200)):
        log.warning("【并行生成】最近的任务遇到过 muse.ai 过载，视频将先按并行模式生成")
    if not CFG.api_key:
        import secrets
        new_key = "m2a_" + secrets.token_hex(24)
        CFG.api_key = new_key
        _persist_env("MUSE2API_KEY", new_key)
        log.info("🔑 未检测到 MUSE2API_KEY，已自动生成初始密钥: %s", new_key)
    asyncio.create_task(_keepalive_loop())


@app.on_event("shutdown")
def _shutdown():
    engine.stop()
