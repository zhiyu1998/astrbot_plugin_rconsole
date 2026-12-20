"""Twitter / X 推文解析（基于 tweety-ns）

支持：
* x.com / twitter.com / fxtwitter.com / vxtwitter.com / fixupx.com / fixvx.com 状态链接
* 文本、长推文（Note Tweet）、X Article 标题与正文、引用推文（Quote Tweet）
* 多图、GIF、视频（按最高可用码率 MP4 下载并走 common.video_components 跨平台发送）
* 白名单限制：仅对 OneBot（aiocqhttp / NapCat）和 QQ 官方（qq_official / qq_official_webhook）
  做发送者白名单校验，未配置或未命中直接静默跳过；Telegram 及其他平台不限制
* 代理支持：复用全局 PROXY_URL / PROXY_PLATFORMS（未配置或未命中则直连）
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import os
import re
import time
from typing import Any, AsyncGenerator, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from .common import (
    _platform_of,
    build_temp_path,
    download_file,
    effective_video_limit_mb,
    get_message_text,
    image_send_results,
    limit_notice_precise,
    release_file,
    release_video,
    strip_route_links,
    truncate_str,
    video_components,
)

# ---------------------------------------------------------------- 路由与常量

TWITTER_ROUTE_REGEX = (
    r".*(?:https?://)?(?:www\.|mobile\.|m\.)?"
    r"(?:twitter\.com|x\.com|fxtwitter\.com|vxtwitter\.com|fixupx\.com|fixvx\.com)"
    r"/(?:[A-Za-z0-9_]{1,30}|i(?:/web)?)/status/\d+.*"
)

TWITTER_URL_REGEX = re.compile(
    r"(?:https?://)?(?:www\.|mobile\.|m\.)?"
    r"(?:twitter\.com|x\.com|fxtwitter\.com|vxtwitter\.com|fixupx\.com|fixvx\.com)"
    r"/(?P<user>[A-Za-z0-9_]{1,30}|i(?:/web)?)/status/(?P<id>\d+)(?:[^\s\"'<>]*)?",
    re.IGNORECASE,
)

_RESTRICTED_PLATFORMS = frozenset(
    {
        "aiocqhttp",
        "onebot",
        "napcat",
        "qq_official",
        "qq_official_webhook",
        "qqofficial",
    }
)
_QQ_OFFICIAL_PLATFORMS = frozenset({"qq_official", "qq_official_webhook"})

_TCO_URL_RE = re.compile(r"https?://t\.co/[A-Za-z0-9]+", re.IGNORECASE)
_RESOLUTION_RE = re.compile(r"/(\d+)x(\d+)/")
_ON_DEMAND_POINTER_RE = re.compile(r'(\d+)\s*:\s*"ondemand\.s"', re.VERBOSE | re.MULTILINE)
_ON_DEMAND_LEGACY_RE = re.compile(
    r"""['"]ondemand\.s['"]\s*:\s*['"](\w+)['"]""", re.VERBOSE | re.MULTILINE
)

_IN_TWEETY: contextvars.ContextVar[bool] = contextvars.ContextVar("_IN_TWEETY", default=False)
_ON_DEMAND_JS_TEXT: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "_ON_DEMAND_JS_TEXT", default=None
)

_TWEETY_PATCHED = False
_CLIENT_LOCK = asyncio.Lock()
_CACHED_CLIENT: Any = None
_CACHED_KEY: Optional[Tuple[str, str]] = None


# ---------------------------------------------------------------- 链接与权限判断


def extract_twitter_target(text: str) -> Optional[Tuple[str, str]]:
    """从消息文本中提取 (tweet_id, 规范化 x.com 链接)"""
    if not text:
        return None
    cleaned = text.replace("\\", "")
    match = TWITTER_URL_REGEX.search(cleaned)
    if not match:
        return None
    tweet_id = match.group("id")
    user = match.group("user") or "i"
    if user.lower().startswith("i/"):
        user = "i"
    return tweet_id, f"https://x.com/{user}/status/{tweet_id}"


def _normalize_whitelist(whitelist: Optional[Sequence[str] | str]) -> set[str]:
    if not whitelist:
        return set()
    if isinstance(whitelist, str):
        items = re.split(r"[\r\n,;，、]+", whitelist)
    else:
        items = [str(item) for item in whitelist]
    return {item.strip().lower() for item in items if item and item.strip()}


def is_twitter_allowed(
    event: AstrMessageEvent, whitelist: Optional[Sequence[str] | str]
) -> Tuple[bool, str]:
    """
    校验发送者是否有权触发 Twitter/X 解析。

    * 仅限制 OneBot（aiocqhttp / NapCat）和 QQ 官方（qq_official / qq_official_webhook）
    * Telegram 及其他平台一律放行
    * 受限平台上默认拒绝（白名单为空或未命中即返回 False）
    """
    platform = _platform_of(event)
    is_onebot = getattr(getattr(event, "bot", None), "api", None) is not None
    restricted = platform in _RESTRICTED_PLATFORMS or (not platform and is_onebot)
    if not restricted:
        return True, "unrestricted"

    sender_id = ""
    try:
        sender_id = str(event.get_sender_id() or "").strip()
    except Exception:  # noqa: BLE001
        sender_id = ""

    allowed = _normalize_whitelist(whitelist)
    if not sender_id or sender_id.lower() not in allowed:
        return False, sender_id
    return True, sender_id


# ---------------------------------------------------------------- 格式化与错误诊断


def _fmt_count(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return ""
    if number <= 0:
        return ""
    if number >= 100_000_000:
        return f"{number / 100_000_000:.1f}亿"
    if number >= 10_000:
        return f"{number / 10_000:.1f}万"
    return str(number)


def _fmt_duration(seconds: float) -> str:
    total = int(round(max(0.0, seconds)))
    if total <= 0:
        return ""
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


_BLOCK_SIGNS = (
    "unexpected_eof",
    "eof occurred in violation",
    "connection reset",
    "connection aborted",
    "remote end closed",
    "ssl",
    "timed out",
    "timeout",
    "connecterror",
    "connecttimeout",
    "network is unreachable",
    "name or service not known",
    "nodename nor servname",
)
_PROXY_SIGNS = (
    "unable to connect to proxy",
    "proxyerror",
    "proxy error",
    "tunnel connection failed",
    "connection refused",
    "all connection attempts failed",
)


def diagnose_error(exc: BaseException, proxy: Optional[str]) -> str:
    """将 tweety / 网络异常翻译成可直接定位的中文提示"""
    if isinstance(exc, ImportError):
        return (
            "缺少依赖 tweety-ns，无法解析 Twitter/X。"
            "请在服务器运行 environment 的 uv pip install tweety-ns。"
        )

    raw = str(exc) or type(exc).__name__
    low = raw.lower()

    if any(sign in low for sign in _PROXY_SIGNS):
        if proxy:
            return (
                f"代理连不上（{proxy}）。请检查代理地址/端口是否正确、代理服务是否运行，"
                "或确认 PROXY_PLATFORMS 配置。"
            )
        return "网络连接被拒绝，请检查目标站点连通性或配置 PROXY_URL。"

    if any(sign in low for sign in _BLOCK_SIGNS):
        if not proxy:
            return (
                "服务器连不上 X / Twitter（网络超时或连接重置）。"
                "请在面板「【代理】代理地址」配置可用代理（例如 http://127.0.0.1:7897），"
                "并确认「走代理的平台」包含 twitter。"
            )
        return (
            f"已配置代理（{proxy}），但仍然连不上 X / Twitter："
            "代理可能节点不可用或被限流，请更换节点或稍后再试。"
        )

    if "nsfwloggedout" in low or "flagged as nsfw" in low or "authenticationrequired" in low:
        return "该推文包含受限/敏感内容，需要登录状态才能查看。请在面板配置 TWITTER_COOKIE 后重试。"

    if "protectedtweet" in low or "protected" in low:
        return "该推文来自受保护账号（私密推文），当前无权限查看。"

    if "suspended" in low:
        return "该推文作者账号已被封禁，无法查看。"

    if "rate limit" in low or "429" in low:
        return "X / Twitter 接口触发限流（429），请稍后再试或配置 TWITTER_COOKIE。"

    if "invalidtweetidentifier" in low or "tweetnotfound" in low or "not found" in low:
        return "未找到该推文，可能已被删除、设为仅关注者可见，或需要登录 Cookie 才能查看。"

    if "deniedlogin" in low or "invalidcredentials" in low or "auth token" in low:
        return "配置的 TWITTER_COOKIE 已失效或无效，请重新从浏览器获取 auth_token / Cookie。"

    if "animation key indices" in low or "twitter home page" in low:
        return "获取 X / Twitter 前端校验参数失败，可能是网络波动或前端改版，请稍后重试。"

    return ""


# ---------------------------------------------------------------- tweety 懒加载与兼容补丁


def _find_on_demand_file(html_text: str) -> Optional[str]:
    """兼容 X 新版 webpack chunk 映射（两步指针）与旧版直接映射"""
    if not html_text:
        return None
    pointer_match = _ON_DEMAND_POINTER_RE.search(html_text)
    if pointer_match is not None:
        pointer = pointer_match.group(1)
        file_match = re.search(rf'{re.escape(pointer)}\s*:\s*"(\w+)"', html_text)
        if file_match is not None:
            return file_match.group(1)
    legacy_match = _ON_DEMAND_LEGACY_RE.search(html_text)
    return legacy_match.group(1) if legacy_match is not None else None


@contextlib.contextmanager
def _in_tweety_ctx():
    token = _IN_TWEETY.set(True)
    try:
        yield
    finally:
        _IN_TWEETY.reset(token)


def _ensure_tweety():
    """懒加载 tweety 并打上隔离补丁与 PyPI 2.4.1 兼容性修复"""
    global _TWEETY_PATCHED
    import httpx

    orig_response_json = httpx.Response.json

    from tweety import TwitterAsync  # noqa: PLC0415
    from tweety import auth as tw_auth  # noqa: PLC0415
    from tweety import constants as tw_constants  # noqa: PLC0415
    from tweety import http as tw_http  # noqa: PLC0415
    from tweety import transaction as tw_tx  # noqa: PLC0415
    from tweety.exceptions import DeniedLogin  # noqa: PLC0415
    from tweety.session import MemorySession  # noqa: PLC0415

    if not _TWEETY_PATCHED:
        # 1. 隔离 tweety 对 httpx.Response.json 的全局猴子补丁，避免影响 AstrBot 和其他插件
        tweety_custom_json = getattr(tw_http, "custom_json", None)

        def _scoped_json(self: httpx.Response, **kwargs: Any) -> Any:
            if _IN_TWEETY.get() and callable(tweety_custom_json):
                return tweety_custom_json(self, **kwargs)
            return orig_response_json(self, **kwargs)

        httpx.Response.json = _scoped_json  # type: ignore[method-assign]

        # 2. 兼容新 webpack chunk 映射（PR #288）并暴露 find_on_demand_file
        tw_tx.find_on_demand_file = _find_on_demand_file

        # 3. 补丁 get_home_html：x.com/?mx=2 切新前端后回退 /i/jf/（PR #301）再回退 /home
        orig_get_home_html = tw_http.Request.get_home_html

        async def _patched_get_home_html(self: Any):
            import bs4  # noqa: PLC0415

            home_page = await orig_get_home_html(self)
            if _find_on_demand_file(str(home_page)):
                return home_page

            headers = self._get_request_headers()
            headers.pop("authorization", None)
            for fallback_url in ("https://x.com/i/jf/", "https://x.com/home"):
                try:
                    resp = await self._session.request(
                        method="GET", url=fallback_url, headers=headers
                    )
                    if resp.status_code in range(200, 300):
                        candidate = bs4.BeautifulSoup(resp.content, "lxml")
                        if _find_on_demand_file(str(candidate)):
                            return candidate
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"[R插件][Twitter/X] 回退 {fallback_url} 失败: {exc}")
            return home_page

        tw_http.Request.get_home_html = _patched_get_home_html  # type: ignore[method-assign]

        # 4. 补丁 _init_local_api + TransactionGenerator.get_indices：
        #    原版在 get_indices() 里用同步无代理 httpx.get(...) 拉 ondemand.s.*.js，
        #    在国内代理环境下必挂且阻塞事件循环；改为先用异步带代理 self._session 拉取。
        orig_get_indices = tw_tx.TransactionGenerator.get_indices

        def _patched_get_indices(self: Any, home_page_html: Any = None):
            js_text = _ON_DEMAND_JS_TEXT.get()
            if js_text is not None:
                key_byte_indices = [
                    item.group(2) for item in tw_tx.INDICES_REGEX.finditer(str(js_text))
                ]
                if not key_byte_indices:
                    raise Exception("Couldn't get animation key indices")
                parsed = [int(x) for x in key_byte_indices]
                return parsed[0], parsed[1:]

            response = self.validate_response(home_page_html) or self.home_page_html
            on_demand_file = _find_on_demand_file(str(response))
            if on_demand_file:
                url = (
                    f"https://abs.twimg.com/responsive-web/client-web/"
                    f"ondemand.s.{on_demand_file}a.js"
                )
                proxy = getattr(self, "_rconsole_proxy", None)
                client_kwargs: Dict[str, Any] = {"timeout": 20.0, "follow_redirects": True}
                if proxy:
                    client_kwargs["proxy"] = proxy
                try:
                    resp = httpx.get(url, **client_kwargs)
                except TypeError:
                    if "proxy" in client_kwargs:
                        client_kwargs["proxies"] = client_kwargs.pop("proxy")
                    resp = httpx.get(url, **client_kwargs)
                key_byte_indices = [
                    item.group(2) for item in tw_tx.INDICES_REGEX.finditer(str(resp.text))
                ]
                if not key_byte_indices:
                    raise Exception("Couldn't get animation key indices")
                parsed = [int(x) for x in key_byte_indices]
                return parsed[0], parsed[1:]

            return orig_get_indices(self, home_page_html)

        tw_tx.TransactionGenerator.get_indices = _patched_get_indices  # type: ignore[method-assign]

        async def _patched_init_local_api(self: Any):
            cookies = await self.remove_cookies()
            try:
                if not self._transaction:
                    home_page_html = await self.get_home_html()
                    on_demand_file = _find_on_demand_file(str(home_page_html))
                    js_text: Optional[str] = None
                    if on_demand_file:
                        on_demand_url = (
                            f"https://abs.twimg.com/responsive-web/client-web/"
                            f"ondemand.s.{on_demand_file}a.js"
                        )
                        js_resp = await self._session.request(method="GET", url=on_demand_url)
                        js_text = js_resp.text
                    token = _ON_DEMAND_JS_TEXT.set(js_text)
                    try:
                        self._transaction = tw_tx.TransactionGenerator(home_page_html)
                    finally:
                        _ON_DEMAND_JS_TEXT.reset(token)

                if not self._guest_token:
                    self._guest_token = await self._get_guest_token()
            finally:
                self.cookies = cookies

        tw_http.Request._init_local_api = _patched_init_local_api  # type: ignore[method-assign]

        # 5. 补丁 load_auth_token：加防缓存时间戳绕过 Cloudflare 边缘缓存（PR #300）
        async def _patched_load_auth_token(self: Any, auth_token: str):
            url = "https://business.x.com/en"
            temp_cookie = {"auth_token": auth_token}
            temp_headers = {"authorization": tw_constants.DEFAULT_BEARER_TOKEN}
            res = await self.request.session.get(
                url, params={"_": int(time.time() * 1000)}, cookies=temp_cookie
            )
            ct0 = res.cookies.get("ct0")
            if not ct0:
                res = await self.request.session.get(
                    url,
                    params={"_": int(time.time() * 1000)},
                    cookies=temp_cookie,
                    headers=temp_headers,
                )
                ct0 = res.cookies.get("ct0")
            if not ct0:
                raise DeniedLogin(response=res, message="Auth Token isn't Valid")
            temp_cookie.update(dict(res.cookies))
            return await self.load_cookies(temp_cookie)

        tw_auth.AuthMethods.load_auth_token = _patched_load_auth_token  # type: ignore[method-assign]

        _TWEETY_PATCHED = True

    return TwitterAsync, MemorySession


# ---------------------------------------------------------------- 客户端管理


async def _close_client(client: Any) -> None:
    if client is None:
        return
    try:
        req = getattr(client, "request", None) or getattr(client, "http", None)
        session = getattr(req, "session", None) or getattr(req, "_session", None)
        if session is not None:
            await session.aclose()
    except Exception:  # noqa: BLE001
        pass


async def shutdown() -> None:
    """插件卸载/重载时关闭缓存的 tweety httpx 客户端"""
    global _CACHED_CLIENT, _CACHED_KEY
    async with _CLIENT_LOCK:
        client = _CACHED_CLIENT
        _CACHED_CLIENT = None
        _CACHED_KEY = None
    await _close_client(client)


async def _invalidate_client(target: Any = None) -> None:
    global _CACHED_CLIENT, _CACHED_KEY
    async with _CLIENT_LOCK:
        if target is not None and _CACHED_CLIENT is not target:
            return
        client = _CACHED_CLIENT
        _CACHED_CLIENT = None
        _CACHED_KEY = None
    await _close_client(client)


async def _authenticate_client(app: Any, cookie: str) -> bool:
    """加载可选 Cookie / auth_token；失败时降级游客模式"""
    raw = (cookie or "").strip()
    if not raw:
        return False

    try:
        if "=" in raw:
            # 完整 Cookie 字符串：如同时含 auth_token 与 ct0 直接 load_cookies；
            # 若仅给了 "auth_token=xxx" 而缺 ct0，提取 auth_token 走防缓存换 ct0
            has_ct0 = re.search(r"(?:^|[;\s])ct0=", raw) is not None
            token_match = re.search(r"(?:^|[;\s])auth_token=([^;\s]+)", raw)
            if token_match and not has_ct0:
                await app.load_auth_token(token_match.group(1).strip())
            else:
                await app.load_cookies(raw)
        else:
            await app.load_auth_token(raw)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[R插件][Twitter/X] Cookie 登录失败，已降级为游客模式：{exc}")
        try:
            app.user = None
            app.logged_in = False
            app.is_user_authorized = False
            app.cookies = None
            req = getattr(app, "request", None)
            if req is not None:
                await req.remove_cookies()
        except Exception:  # noqa: BLE001
            pass
        return False


async def _build_client(proxy: Optional[str], cookie: str) -> Any:
    TwitterAsync, MemorySession = _ensure_tweety()
    app = TwitterAsync(MemorySession(), proxy=proxy or None, timeout=30.0)
    with _in_tweety_ctx():
        if cookie.strip():
            await _authenticate_client(app, cookie)
    return app


async def _get_client(proxy: Optional[str], cookie: str) -> Any:
    global _CACHED_CLIENT, _CACHED_KEY
    norm_proxy = (proxy or "").strip()
    norm_cookie = (cookie or "").strip()
    cookie_hash = hashlib.sha256(norm_cookie.encode("utf-8")).hexdigest() if norm_cookie else ""
    key = (norm_proxy, cookie_hash)

    old_client = None
    async with _CLIENT_LOCK:
        if _CACHED_CLIENT is not None and _CACHED_KEY == key:
            return _CACHED_CLIENT
        old_client = _CACHED_CLIENT
        _CACHED_CLIENT = None
        _CACHED_KEY = None

    if old_client is not None:
        await _close_client(old_client)

    client = await _build_client(norm_proxy or None, norm_cookie)
    replaced = False
    async with _CLIENT_LOCK:
        if _CACHED_CLIENT is None:
            _CACHED_CLIENT = client
            _CACHED_KEY = key
            replaced = True
        else:
            existing = _CACHED_CLIENT
    if not replaced:
        await _close_client(client)
        return existing
    return client


async def _fetch_tweet(tweet_id: str, proxy: Optional[str], cookie: str) -> Any:
    """获取推文详情；若遇 token/会话异常自动重建客户端并重试一次"""
    last_exc: Optional[BaseException] = None
    for attempt in range(2):
        client = await _get_client(proxy, cookie)
        try:
            with _in_tweety_ctx():
                return await client.tweet_detail(str(tweet_id))
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            low = str(exc).lower()
            should_retry = attempt == 0 and any(
                k in low
                for k in (
                    "guest",
                    "token",
                    "authenticate",
                    "32",
                    "239",
                    "transaction",
                    "animation key",
                    "home page",
                )
            )
            if should_retry:
                logger.info(f"[R插件][Twitter/X] 会话/Token 异常，重建客户端重试：{exc}")
                await _invalidate_client(client)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("获取推文失败")


# ---------------------------------------------------------------- 推文内容与媒体解析


def _author_display(tweet: Any) -> str:
    author = getattr(tweet, "author", None)
    if author is None:
        return "未知用户"
    name = str(getattr(author, "name", "") or "").strip()
    username = str(
        getattr(author, "username", "") or getattr(author, "screen_name", "") or ""
    ).strip()
    if name and username:
        return f"{name} (@{username})"
    return name or (f"@{username}" if username else "未知用户")


def _clean_tweet_text(tweet: Any, has_media: bool) -> str:
    """提取推文正文（Article / Note Tweet / 普通文本）并清理冗余 t.co 短链与防互刷链接"""
    article = getattr(tweet, "article", None)
    if article is not None:
        title = str(getattr(article, "title", "") or "").strip()
        body = str(
            getattr(article, "text", "") or getattr(article, "preview_text", "") or ""
        ).strip()
        parts = [f"📰 {title}"] if title else []
        if body:
            parts.append(body)
        raw_text = "\n".join(parts)
    else:
        raw_text = str(getattr(tweet, "text", "") or "").strip()

    if not raw_text:
        return ""

    # 展开文本里的外链 t.co（如果有），并去掉纯媒体附带的尾部 t.co
    urls = getattr(tweet, "urls", None) or []
    for item in urls:
        short_url = str(
            item.get("url", "") if isinstance(item, dict) else getattr(item, "url", "") or ""
        )
        expanded = str(
            item.get("expanded_url", "")
            if isinstance(item, dict)
            else getattr(item, "expanded_url", "") or ""
        )
        if short_url and expanded:
            raw_text = raw_text.replace(short_url, expanded)

    if has_media or getattr(tweet, "is_quoted", False):
        # X 会在正文末尾自动附带一条指向自身媒体或引用推文的 t.co 短链
        raw_text = re.sub(r"(?:\s*https?://t\.co/[A-Za-z0-9]+)+\s*$", "", raw_text).strip()

    # 剩余任何未展开的 t.co 也按路由防互刷清理，防止自己回复自己/多机器人互刷
    raw_text = _TCO_URL_RE.sub("", raw_text)
    raw_text = strip_route_links(raw_text)
    raw_text = re.sub(r"\n{3,}", "\n\n", raw_text).strip()
    return raw_text


def _stats_line(tweet: Any) -> str:
    items: List[str] = []
    views = _fmt_count(getattr(tweet, "views", None))
    likes = _fmt_count(getattr(tweet, "likes", None))
    retweets = _fmt_count(getattr(tweet, "retweet_counts", None))
    replies = _fmt_count(getattr(tweet, "reply_counts", None))
    bookmarks = _fmt_count(getattr(tweet, "bookmark_count", None))
    if views:
        items.append(f"👁️ {views}")
    if likes:
        items.append(f"❤️ {likes}")
    if retweets:
        items.append(f"🔁 {retweets}")
    if replies:
        items.append(f"💬 {replies}")
    if bookmarks:
        items.append(f"🔖 {bookmarks}")
    return " | ".join(items)


def _media_kind(media: Any) -> str:
    kind = str(getattr(media, "type", "") or "").lower()
    if kind in ("photo", "image"):
        return "photo"
    if kind in ("video", "animated_gif", "gif"):
        return "video"
    cls_name = type(media).__name__.lower()
    if "image" in cls_name or "photo" in cls_name:
        return "photo"
    if "video" in cls_name or "gif" in cls_name:
        return "video"
    return ""


def _photo_url(media: Any) -> str:
    url = str(
        getattr(media, "media_url_https", "")
        or getattr(media, "direct_url", "")
        or getattr(media, "url", "")
        or ""
    ).strip()
    if not url:
        raw = getattr(media, "_raw", None)
        if isinstance(raw, dict):
            url = str(raw.get("media_url_https") or "").strip()
    return url


def _pick_video_stream(media: Any) -> Tuple[str, float]:
    """
    安全选出最高可用的 MP4 流，返回 (url, duration_seconds)。

    刻意不调用 tweety 的 media.best_stream()：原实现使用 eval(stream.res) 且
    在分辨率列表为空时会抛 ValueError: max() arg is an empty sequence。
    """
    candidates: List[Tuple[int, int, str, float]] = []

    for stream in getattr(media, "streams", None) or []:
        ctype = str(getattr(stream, "content_type", "") or "").lower()
        url = str(getattr(stream, "url", "") or getattr(stream, "direct_url", "") or "").strip()
        if not url or "mpegurl" in ctype or ".m3u8" in url.lower():
            continue
        length_ms = float(getattr(stream, "length", 0) or 0)
        bitrate = int(getattr(stream, "bitrate", 0) or 0)
        area = 0
        m = _RESOLUTION_RE.search(url)
        if m:
            area = int(m.group(1)) * int(m.group(2))
        candidates.append((area, bitrate, url, length_ms / 1000.0))

    if not candidates:
        raw = getattr(media, "_raw", None)
        video_info = raw.get("video_info", {}) if isinstance(raw, dict) else {}
        duration_sec = float(video_info.get("duration_millis") or 0) / 1000.0
        for var in video_info.get("variants") or []:
            if not isinstance(var, dict):
                continue
            ctype = str(var.get("content_type") or "").lower()
            url = str(var.get("url") or "").strip()
            if not url or "mpegurl" in ctype or ".m3u8" in url.lower():
                continue
            bitrate = int(var.get("bitrate") or 0)
            area = 0
            m = _RESOLUTION_RE.search(url)
            if m:
                area = int(m.group(1)) * int(m.group(2))
            candidates.append((area, bitrate, url, duration_sec))

    if not candidates:
        return "", 0.0
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _, _, best_url, duration_sec = candidates[0]
    return best_url, duration_sec


def _collect_media(tweet: Any) -> Tuple[List[str], List[Tuple[str, float]]]:
    """收集推文图片与视频流（主推文无媒体时补取引用推文媒体）"""
    items = list(getattr(tweet, "media", None) or [])
    if not items and getattr(tweet, "is_quoted", False) and getattr(tweet, "quoted_tweet", None):
        items = list(getattr(tweet.quoted_tweet, "media", None) or [])

    photos: List[str] = []
    videos: List[Tuple[str, float]] = []
    for media in items:
        if media is None:
            continue
        kind = _media_kind(media)
        if kind == "photo":
            url = _photo_url(media)
            if url:
                photos.append(url)
        elif kind == "video":
            url, duration = _pick_video_stream(media)
            if url:
                videos.append((url, duration))
    return photos, videos


def _guess_image_ext(url: str) -> str:
    path = urlparse(url).path.lower()
    for ext in (".png", ".webp", ".jpeg", ".jpg"):
        if path.endswith(ext):
            return ext
    return ".jpg"


def _build_header(
    tweet: Any,
    *,
    identify_prefix: str,
    display_info: bool,
    desc_len_limit: int,
    has_media: bool,
) -> str:
    prefix = identify_prefix or ""
    author = _author_display(tweet)
    lines = [f"{prefix}Twitter/X，{author}"]

    body = _clean_tweet_text(tweet, has_media=has_media)
    if body:
        if desc_len_limit and desc_len_limit > 0:
            body = truncate_str(body, desc_len_limit)
        lines.append(body)

    quoted = getattr(tweet, "quoted_tweet", None) if getattr(tweet, "is_quoted", False) else None
    if quoted is not None:
        q_author = _author_display(quoted)
        q_has_media = bool(getattr(quoted, "media", None))
        q_body = _clean_tweet_text(quoted, has_media=q_has_media)
        q_limit = desc_len_limit if (desc_len_limit and desc_len_limit > 0) else 240
        if q_body:
            q_body = truncate_str(q_body, q_limit)
            lines.append(f"📌 引用 {q_author}：\n{q_body}")
        else:
            lines.append(f"📌 引用 {q_author}")

    if display_info:
        stats = _stats_line(tweet)
        if stats:
            lines.append(stats)

    return "\n".join(lines)


# ---------------------------------------------------------------- 主编排入口


async def process_twitter_url(
    event: AstrMessageEvent,
    *,
    whitelist: Optional[Sequence[str] | str] = None,
    cookie: str = "",
    proxy: Optional[str] = None,
    identify_prefix: str = "识别：",
    video_duration_maximum: int = 480,
    video_size_limit_mb: int = 30,
    image_batch_threshold: int = 0,
    image_use_forward: bool = True,
    display_info: bool = True,
    desc_len_limit: int = 0,
) -> AsyncGenerator[Any, None]:
    allowed, sender_id = is_twitter_allowed(event, whitelist)
    if not allowed:
        logger.info(
            f"[R插件][Twitter/X] 跳过未授权用户（平台={_platform_of(event) or 'unknown'}，sender_id={sender_id or '<empty>'}）"
        )
        return

    text = get_message_text(event)
    target = extract_twitter_target(text)
    if not target:
        return
    tweet_id, canonical_url = target

    logger.info(
        f"[R插件][Twitter/X] 解析 {canonical_url} 代理={proxy or '直连'} Cookie={'有' if (cookie or '').strip() else '无(游客)'}"
    )

    try:
        tweet = await _fetch_tweet(tweet_id, proxy=proxy, cookie=cookie)
    except Exception as exc:  # noqa: BLE001
        logger.error(f"[R插件][Twitter/X] 解析失败 {tweet_id}: {exc}")
        advice = diagnose_error(exc, proxy)
        detail = str(exc).splitlines()[0][:180] if str(exc) else type(exc).__name__
        msg = advice or f"Twitter/X 解析失败：{detail}"
        yield event.plain_result(strip_route_links(msg))
        return

    photos, videos = _collect_media(tweet)
    header = _build_header(
        tweet,
        identify_prefix=identify_prefix,
        display_info=display_info,
        desc_len_limit=desc_len_limit,
        has_media=bool(photos or videos),
    )

    # 1. 下载图片
    photo_paths: List[str] = []
    if photos:
        tasks = [
            asyncio.create_task(
                download_file(
                    url,
                    build_temp_path(f"tw_{tweet_id}_{idx}", _guess_image_ext(url)),
                    referer="https://x.com/",
                    proxy=proxy,
                    threads=0,
                )
            )
            for idx, url in enumerate(photos)
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for item in results:
            if isinstance(item, str) and item and os.path.exists(item):
                photo_paths.append(item)

    # 单图且无视频时尽量合并发送（Telegram 会由 tgfix 文字先行并单图容错）
    if len(photo_paths) == 1 and not videos:
        img_path = photo_paths[0]
        release_file(img_path, 180.0)
        yield event.chain_result([Comp.Plain(header), Comp.Image.fromFileSystem(img_path)])
        return

    # 2. 先发文字
    yield event.plain_result(header)

    # 3. 发送多图（按平台分流：仅 OneBot 支持合并转发；qq_official 每链只发一张；Telegram 直出列表）
    if photo_paths:
        img_comps = [Comp.Image.fromFileSystem(p) for p in photo_paths]
        platform = _platform_of(event)
        is_onebot = getattr(getattr(event, "bot", None), "api", None) is not None
        if is_onebot:
            for res in image_send_results(
                event,
                img_comps,
                use_forward=image_use_forward,
                batch=image_batch_threshold,
            ):
                yield res
        elif platform in _QQ_OFFICIAL_PLATFORMS:
            # QQ 官方适配器单条消息链仅取第一张图片，拆分成单图逐条发送
            for res in image_send_results(event, img_comps, use_forward=False, batch=1):
                yield res
        else:
            for res in image_send_results(
                event, img_comps, use_forward=False, batch=image_batch_threshold
            ):
                yield res

        for img_path in photo_paths:
            release_file(img_path, 180.0)

    # 4. 下载并发送视频 / GIF
    if not videos:
        return

    max_duration = int(video_duration_maximum or 0)
    for idx, (video_url, duration_sec) in enumerate(videos):
        if max_duration > 0 and duration_sec > max_duration:
            yield event.plain_result(limit_notice_precise(duration_sec, max_duration))
            continue

        video_path = await download_file(
            video_url,
            build_temp_path(f"tw_{tweet_id}_v{idx}", ".mp4"),
            referer="https://x.com/",
            proxy=proxy,
        )
        if not video_path or not os.path.exists(video_path):
            yield event.plain_result(
                "Twitter/X 视频下载失败" + ("（请检查代理或网络）" if not proxy else "。")
            )
            continue

        components = await video_components(
            video_path, f"x_{tweet_id}_v{idx}.mp4", video_size_limit_mb, event=event
        )
        if components:
            yield event.chain_result(components)
        else:
            limit = effective_video_limit_mb(event, video_size_limit_mb)
            yield event.plain_result(
                f"视频超过 {limit}MB 发送上限，已跳过发送"
                if limit > 0
                else "视频无法发送（文件读取失败），已跳过发送"
            )
        release_video(video_path)
