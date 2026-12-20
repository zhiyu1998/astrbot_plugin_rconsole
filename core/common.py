"""
公共工具：HTTP 请求、文件下载、ffmpeg 处理、消息组装与发送

统一的约定：
* 所有网络请求都走 httpx（AstrBot 自带依赖），失败返回 None，不抛异常给上层
* 所有临时文件都落在 data/astrbot_plugin_rconsole/temp 下，用完即删
* 需要 Referer/UA 才能下载的资源（微博、快手、小黑盒、B站）一律先下载到本地再发送
"""

import asyncio
import base64
import html as html_lib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Sequence, Union

import astrbot.api.message_components as Comp
import httpx
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core import file_token_service

# ---------------------------------------------------------------- 路径

DATA_DIR = os.path.join(os.getcwd(), "data", "astrbot_plugin_rconsole")
DEFAULT_TEMP_DIR = os.path.join(DATA_DIR, "temp")
# 实际使用的暂存目录，可被配置 TEMP_PATH 覆盖（见 set_temp_dir）
TEMP_DIR = DEFAULT_TEMP_DIR


def set_temp_dir(path: str = "") -> str:
    """
    设置视频/图片的暂存目录（对应 R 插件的「视频暂存位置」）。

    留空 → 默认 data/astrbot_plugin_rconsole/temp；
    相对路径基于 AstrBot 的启动目录；绝对路径原样使用。
    """
    global TEMP_DIR
    target = (path or "").strip()
    if not target:
        TEMP_DIR = DEFAULT_TEMP_DIR
    elif os.path.isabs(target):
        TEMP_DIR = os.path.abspath(target)
    else:
        TEMP_DIR = os.path.abspath(os.path.join(os.getcwd(), target))
    ensure_dir(TEMP_DIR)
    logger.info(f"[R插件] 暂存目录：{TEMP_DIR}")
    return TEMP_DIR


def temp_dir() -> str:
    """当前暂存目录"""
    return TEMP_DIR


def cache_dir(name: str) -> str:
    """暂存目录下的子目录（按平台分），不存在会自动创建"""
    return ensure_dir(os.path.join(TEMP_DIR, name))


# ---------------------------------------------------------------- 下载并发

# 任务级并发：同时最多几个下载在跑（相当于 R 插件的 queueConcurrency）
_DOWNLOAD_CONCURRENCY = 2
# 单文件分段数：同一个文件切成几段并发拉（相当于 videoDownloadConcurrency）
_DOWNLOAD_THREADS = 4
# 小于这个大小就不折腾分段了
_DOWNLOAD_SEGMENT_MIN_MB = 5
_download_sem: Optional[asyncio.Semaphore] = None


def set_download_limits(concurrency: int = 2, threads: int = 4) -> None:
    """配置下载并发：concurrency=队列长度（同时几个任务），threads=单文件分段数"""
    global _DOWNLOAD_CONCURRENCY, _DOWNLOAD_THREADS, _download_sem
    _DOWNLOAD_CONCURRENCY = max(1, int(concurrency or 1))
    _DOWNLOAD_THREADS = max(0, int(threads or 0))
    _download_sem = asyncio.Semaphore(_DOWNLOAD_CONCURRENCY)


def _sem() -> asyncio.Semaphore:
    global _download_sem
    if _download_sem is None:
        _download_sem = asyncio.Semaphore(_DOWNLOAD_CONCURRENCY)
    return _download_sem


# ---------------------------------------------------------------- 限制说明文案

DIVIDING_LINE = "\n━━━{}━━━"


def _js_fixed(value: float, digits: int) -> str:
    """模拟 JS 的 Number.toFixed（四舍五入到指定小数位）"""
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "0"


def js_minutes(seconds: float, digits: int = 2) -> str:
    r"""
    把秒换成分钟字符串，等价于 JS：
        (s / 60).toFixed(digits).replace(/\.00$/, '')
    """
    text = _js_fixed((seconds or 0) / 60, digits)
    return text[:-3] if text.endswith(".00") else text


def limit_notice(duration_seconds: float, limit_seconds: float, kind: str = "视频") -> str:
    """
    生成与 Node 版一致的超时长提示。

        ━━━限制说明━━━
        当前视频时长约：16分钟，
        大于管理员设置的最大时长 8 分钟！
    """
    current = js_minutes(duration_seconds, 0)  # 原版 B 站用 toFixed(0)
    limit = js_minutes(limit_seconds, 2)
    return (
        f"{DIVIDING_LINE.replace('{}', '限制说明')}"
        f"\n当前{kind}时长约：{current}分钟，"
        f"\n大于管理员设置的最大时长 {limit} 分钟！"
    )


def limit_notice_precise(duration_seconds: float, limit_seconds: float, kind: str = "视频") -> str:
    """抖音原版用 toFixed(2)+去尾 .00 显示当前时长，这里单独给一个"""
    current = js_minutes(duration_seconds, 2)
    limit = js_minutes(limit_seconds, 2)
    return (
        f"{DIVIDING_LINE.replace('{}', '限制说明')}"
        f"\n当前{kind}时长约：{current} 分钟，"
        f"\n大于管理员设置的最大时长 {limit} 分钟！"
    )


# ---------------------------------------------------------------- 代理

_PROXY_URL = ""
_PROXY_PLATFORMS = ["youtube", "twitter"]

# httpx / yt-dlp 支持的协议
_PROXY_SCHEMES = ("http", "https", "socks5", "socks5h", "socks4")


def normalize_proxy_url(raw: str) -> str:
    """
    把各种写法统一成代理 URL，空串表示直连。

        127.0.0.1:7897        -> http://127.0.0.1:7897
        http://127.0.0.1:7897 -> 原样
        socks5://127.0.0.1:7897 -> 原样
    """
    text = (raw or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    scheme, _, rest = text.partition("://")
    scheme = scheme.strip().lower()
    if scheme not in _PROXY_SCHEMES:
        scheme = "http"
    rest = rest.strip().strip("/")
    return f"{scheme}://{rest}" if rest else ""


def set_proxy(url: str = "", platforms=None) -> str:
    """
    配置代理：url 为空即直连；platforms 为空表示所有平台都走代理。

    面板留空时回退读环境变量（HTTPS_PROXY / ALL_PROXY / HTTP_PROXY），
    方便已经在系统里挂了代理的环境直接复用。
    """
    global _PROXY_URL, _PROXY_PLATFORMS
    _PROXY_URL = normalize_proxy_url(url)
    if not _PROXY_URL:
        for env_key in (
            "HTTPS_PROXY",
            "https_proxy",
            "ALL_PROXY",
            "all_proxy",
            "HTTP_PROXY",
            "http_proxy",
        ):
            env_value = os.environ.get(env_key, "").strip()
            if env_value:
                _PROXY_URL = normalize_proxy_url(env_value)
                if _PROXY_URL:
                    logger.info(f"[R插件] 代理取自环境变量 {env_key}")
                    break
    if platforms is not None:
        _PROXY_PLATFORMS = [str(p).strip().lower() for p in platforms if str(p).strip()]
    return _PROXY_URL


def proxy_for(platform: str) -> Optional[str]:
    """取某个平台要用的代理地址，返回 None 表示直连"""
    if not _PROXY_URL:
        return None
    if _PROXY_PLATFORMS and str(platform or "").lower() not in _PROXY_PLATFORMS:
        return None
    return _PROXY_URL


def _httpx_client(timeout: float, proxy: Optional[str] = None) -> httpx.AsyncClient:
    """按需带代理创建 httpx 客户端（兼容不同 httpx 版本的参数名）"""
    if not proxy:
        return httpx.AsyncClient(follow_redirects=True, timeout=timeout)
    try:
        return httpx.AsyncClient(follow_redirects=True, timeout=timeout, proxy=proxy)
    except TypeError:
        return httpx.AsyncClient(follow_redirects=True, timeout=timeout, proxies=proxy)


# ---------------------------------------------------------------- aria2c

_USE_ARIA2 = False
_ARIA2C_PATH = "aria2c"
_ARIA2_MIN_MB = 5  # 小于这个就不折腾 aria2 了，起进程更慢


def set_aria2(enabled: bool, path: str = "aria2c") -> None:
    """开启内置 aria2c 下载；path 可以是命令名或绝对路径"""
    global _USE_ARIA2, _ARIA2C_PATH
    _USE_ARIA2 = bool(enabled)
    _ARIA2C_PATH = (path or "aria2c").strip()


def _resolve_aria2c() -> str:
    candidate = _ARIA2C_PATH
    if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return shutil.which(candidate or "aria2c") or ""


async def _download_with_aria2(
    url: str,
    path: str,
    headers: Dict[str, str],
    connections: int,
    timeout: float,
) -> bool:
    """调用 aria2c 下载，成功返回 True"""
    binary = _resolve_aria2c()
    if not binary:
        return False

    work_dir = os.path.dirname(path) or TEMP_DIR
    ensure_dir(work_dir)
    conns = str(max(1, min(int(connections or 8), 16)))
    args = [
        binary,
        url,
        "-d",
        work_dir,
        "-o",
        os.path.basename(path),
        "-x",
        conns,
        "-s",
        conns,
        "-k",
        "1M",
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
        "--console-log-level=warn",
        "--summary-interval=0",
        "--max-tries=3",
        "--retry-wait=2",
        "--connect-timeout=20",
        "--timeout=600",
        f"--max-connection-per-server={conns}",
    ]
    for key, value in headers.items():
        args += ["--header", f"{key}: {value}"]

    logger.debug("[R插件][aria2c] " + " ".join(args))
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[R插件] 启动 aria2c 失败: {exc}")
        return False

    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        logger.warning(f"[R插件] aria2c 超时 {url[:80]}")
        return False

    if proc.returncode != 0:
        tail = (stdout or b"").decode("utf-8", "ignore").strip().splitlines()[-3:]
        logger.warning(f"[R插件] aria2c 退出码 {proc.returncode}: {' / '.join(tail)}")
        return False
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        logger.warning("[R插件] aria2c 完成但文件为空")
        return False
    return True


async def _probe_range_size(url: str, headers: Dict[str, str], timeout: float) -> int:
    """探测文件总大小；服务端不支持 Range 时返回 0"""
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            resp = await client.get(url, headers={**headers, "Range": "bytes=0-1"})
        if resp.status_code == 206:
            match = re.search(r"/(\d+)", resp.headers.get("content-range", ""))
            if match:
                return int(match.group(1))
        return 0
    except Exception:  # noqa: BLE001
        return 0


async def _download_segmented(
    url: str,
    path: str,
    total: int,
    headers: Dict[str, str],
    threads: int,
    timeout: float,
) -> bool:
    """Range 分段并发下载，全部成功返回 True"""
    threads = max(2, min(threads, 16))
    seg_size = total // threads
    segments = []
    for index in range(threads):
        start = index * seg_size
        end = total - 1 if index == threads - 1 else (start + seg_size - 1)
        segments.append((start, end))

    with open(path, "wb") as fp:
        fp.truncate(total)

    async def _one(start: int, end: int) -> bool:
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
                async with client.stream(
                    "GET", url, headers={**headers, "Range": f"bytes={start}-{end}"}
                ) as resp:
                    if resp.status_code != 206:
                        return False
                    with open(path, "r+b") as fp:
                        fp.seek(start)
                        written = 0
                        async for chunk in resp.aiter_bytes(65536):
                            fp.write(chunk)
                            written += len(chunk)
                        return written == end - start + 1
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[R插件] 分段下载失败 {start}-{end}: {exc}")
            return False

    results = await asyncio.gather(*[_one(s, e) for s, e in segments])
    return all(results)


# ---------------------------------------------------------------- 基础文本工具


def delete_boring_characters(sentence: str) -> str:
    """去除标题里的特殊字符，用于生成文件名（保留字母数字与中文）"""
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", sentence or "")


_ROUTE_LINK_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def strip_route_links(text: str) -> str:
    """
    清掉回复文案里的链接，防止机器人自己的话再被路由命中（AGENTS 2.5 的互刷）

    失败提示原本习惯带一句「原链接：https://...」，同一个群里只要还有第二个解析
    机器人（或协议端开了 reportSelfMessage），这条提示就会命中它的路由，于是两边
    互相解析、互相回复。卡片里的链接不受影响：那是 Comp 的 url 字段，不进 message_str。
    """
    return _ROUTE_LINK_RE.sub("（链接见原消息）", text or "")


def html_to_text(raw: str) -> str:
    """把微博/小黑盒的 HTML 片段压成纯文本"""
    if not raw:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", raw)
    text = re.sub(r"</(p|h[1-6]|blockquote|div|li)>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html_lib.unescape(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def truncate_str(text: str, limit: int, ellipsis: str = "…") -> str:
    text = "" if text is None else str(text)
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: max(0, limit - len(ellipsis))] + ellipsis


def chunked(items: Sequence[Any], size: int) -> List[List[Any]]:
    if size <= 0:
        return [list(items)]
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


def get_message_text(event: AstrMessageEvent) -> str:
    """
    取消息里的可解析文本。

    优先用 event.message_str；某些适配器把卡片/小程序链接放在 Json 组件里，
    这时退化成把所有 Plain / Json / 其它带 data 的组件拼起来。
    """
    text = (getattr(event, "message_str", "") or "").strip()
    if text:
        return text
    parts: List[str] = []
    message_obj = getattr(event, "message_obj", None)
    for comp in getattr(message_obj, "message", None) or []:
        if isinstance(comp, Comp.Plain):
            parts.append(getattr(comp, "text", "") or "")
            continue
        data = getattr(comp, "data", None)
        if data:
            parts.append(
                json.dumps(data, ensure_ascii=False) if not isinstance(data, str) else data
            )
    return "".join(parts).strip()


def safe_filename(name: str, default: str = "media", max_len: int = 80) -> str:
    name = delete_boring_characters(name or "") or default
    return name[:max_len]


# ---------------------------------------------------------------- 路径工具


def ensure_dir(path: str) -> str:
    try:
        os.makedirs(path, exist_ok=True)
    except Exception as exc:  # noqa: BLE001
        logger.error(f"[R插件] 创建目录失败 {path}: {exc}")
    return path


def build_temp_path(prefix: str = "media", suffix: str = ".mp4") -> str:
    ensure_dir(TEMP_DIR)
    return os.path.join(TEMP_DIR, f"{prefix}_{int(time.time())}_{uuid.uuid4().hex[:8]}{suffix}")


def delete_file(path: Optional[str]) -> None:
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[R插件] 删除临时文件失败 {path}: {exc}")


def remove_files(file_paths: Iterable[str]) -> Dict[str, str]:
    """批量删除，返回每个路径的处理结果"""
    results: Dict[str, str] = {}
    for file_path in file_paths:
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
                results[file_path] = "remove"
            except Exception as exc:  # noqa: BLE001
                results[file_path] = f"error: {exc}"
        else:
            results[file_path] = "don't exist"
    return results


# ---------------------------------------------------------------- HTTP


async def fetch_text(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 15.0,
    encoding: Optional[str] = None,
) -> Optional[str]:
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            resp = await client.get(url, headers=headers or {}, params=params or None)
        if resp.status_code >= 400:
            logger.warning(f"[R插件] GET {url} 状态码 {resp.status_code}")
            return None
        if encoding:
            return resp.content.decode(encoding, errors="ignore")
        return resp.text
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[R插件] GET 失败 {url}: {exc}")
        return None


async def fetch_json(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 15.0,
) -> Optional[Any]:
    text = await fetch_text(url, headers=headers, params=params, timeout=timeout)
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001
        # 有些接口会返回 jsonp 或者前后带杂字符，退化成用 JSONDecoder 抠第一个对象
        try:
            decoder = json.JSONDecoder()
            start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
            if start >= 0:
                obj, _ = decoder.raw_decode(text[start:])
                return obj
        except Exception:  # noqa: BLE001
            pass
        logger.warning(f"[R插件] 解析 JSON 失败 {url}: {text[:120]}")
        return None


async def post_json(
    url: str,
    payload: Any,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 20.0,
) -> Optional[Any]:
    """POST JSON 并解析响应（快手 graphql 之类）"""
    try:
        req_headers = {
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0",
            **(headers or {}),
        }
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            resp = await client.post(url, json=payload, headers=req_headers)
        if resp.status_code >= 400:
            logger.warning(f"[R插件] POST {url} 状态码 {resp.status_code}")
            return None
        return resp.json()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[R插件] POST 失败 {url}: {exc}")
        return None


async def resolve_redirect(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 15.0,
) -> str:
    """跟随短链跳转，返回最终地址；失败时原样返回"""
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            resp = await client.get(url, headers=headers or {})
        return str(resp.url) or url
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[R插件] 短链跳转失败 {url}: {exc}")
        return url


async def probe_media_url(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    referer: Optional[str] = None,
    timeout: float = 15.0,
) -> bool:
    """
    探测直链是否还能下载（第三方接口经常返回过期地址）。

    先 HEAD，服务端不支持 HEAD 时退化成 Range GET。
    """
    if not url:
        return False
    req_headers = {"User-Agent": "Mozilla/5.0", **(headers or {})}
    if referer:
        # headers 里可能带了大小写不同的 referer，先清掉再写，避免同时发出两个 Referer
        for key in [k for k in req_headers if k.lower() == "referer"]:
            req_headers.pop(key, None)
        req_headers["Referer"] = referer
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            resp = await client.head(url, headers=req_headers)
            if resp.status_code in (405, 403, 404, 410) or resp.status_code >= 500:
                resp = await client.get(url, headers={**req_headers, "Range": "bytes=0-1024"})
            if resp.status_code >= 400:
                return False
            length = resp.headers.get("content-length")
            if length is not None:
                try:
                    return int(length) > 0
                except ValueError:
                    return True
            return True
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[R插件] 直链探测失败 {url}: {exc}")
        return False


async def download_file(
    url: str,
    path: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 180.0,
    referer: Optional[str] = None,
    threads: Optional[int] = None,
    proxy: Optional[str] = None,
) -> Optional[str]:
    """
    流式下载到本地，返回路径；失败返回 None。

    * 全局 `_download_sem` 限制同时下载的任务数（相当于队列）
    * 文件够大且服务端支持 Range 时，按 `_DOWNLOAD_THREADS` 分段并发拉（相当于多线程下载）
    """
    if not url:
        return None
    ensure_dir(os.path.dirname(path) or TEMP_DIR)
    req_headers = {"User-Agent": "Mozilla/5.0", **(headers or {})}
    if referer:
        # headers 里可能带了大小写不同的 referer，先清掉再写，避免同时发出两个 Referer
        for key in [k for k in req_headers if k.lower() == "referer"]:
            req_headers.pop(key, None)
        req_headers["Referer"] = referer

    seg_threads = _DOWNLOAD_THREADS if threads is None else max(0, int(threads))

    async with _sem():
        # 只有视频这类调用会带 seg_threads（图片会传 0，避免每次多探一个请求）
        want_aria2 = _USE_ARIA2 and seg_threads > 0
        total = 0
        if want_aria2 or (seg_threads and seg_threads > 1):
            total = await _probe_range_size(url, req_headers, timeout)

        # aria2c 优先（多连接 + 断点重试都由它负责）
        if want_aria2 and (not total or total >= _ARIA2_MIN_MB * 1024 * 1024):
            if await _download_with_aria2(url, path, req_headers, seg_threads * 4, timeout):
                return path
            logger.warning("[R插件] aria2c 下载失败，回退内置下载")
            delete_file(path)
            delete_file(path + ".aria2")

        # 没有 aria2c 就用自己的 Range 分段
        if seg_threads and seg_threads > 1:
            if total and total >= _DOWNLOAD_SEGMENT_MIN_MB * 1024 * 1024:
                logger.info(
                    f"[R插件] 分段下载 {seg_threads} 线程，共 {total / 1024 / 1024:.1f}MB: {url[:80]}"
                )
                if await _download_segmented(url, path, total, req_headers, seg_threads, timeout):
                    return path
                logger.warning("[R插件] 分段下载失败，回退单连接下载")
                delete_file(path)

        try:
            async with _httpx_client(timeout, proxy) as client:
                async with client.stream("GET", url, headers=req_headers) as resp:
                    if resp.status_code >= 400:
                        logger.warning(f"[R插件] 下载失败 {url} 状态码 {resp.status_code}")
                        return None
                    with open(path, "wb") as fp:
                        async for chunk in resp.aiter_bytes(65536):
                            fp.write(chunk)
            if os.path.getsize(path) == 0:
                delete_file(path)
                return None
            return path
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[R插件] 下载异常 {url}: {exc}")
            delete_file(path)
            return None


async def download_stream_segment(
    url: str,
    path: str,
    *,
    seconds: float = 10.0,
    headers: Optional[Dict[str, str]] = None,
    referer: Optional[str] = None,
    proxy: Optional[str] = None,
    min_bytes: int = 64 * 1024,
) -> Optional[str]:
    """
    录一段直播流（对应 R 插件的 sendStreamSegment）。

    直播流是无限长的，所以不按 Content-Length 下，而是「录够 seconds 秒就主动断开」：
    * 到点直接跳出 `async for`，httpx 关闭连接（服务端会当成观众正常离开）
    * 中途超时/断流不算失败，只要已经落盘够 min_bytes 就算成功
    """
    if not url:
        return None
    ensure_dir(os.path.dirname(path) or TEMP_DIR)
    req_headers = {"User-Agent": "Mozilla/5.0", **(headers or {})}
    if referer:
        # headers 里可能带了大小写不同的 referer，先清掉再写，避免同时发出两个 Referer
        for key in [k for k in req_headers if k.lower() == "referer"]:
            req_headers.pop(key, None)
        req_headers["Referer"] = referer

    deadline = time.monotonic() + max(1.0, float(seconds))
    total = 0
    try:
        # 读超时给足：直播流是持续有数据的，卡住才说明链接废了
        async with _httpx_client(max(20.0, seconds + 15), proxy) as client:
            async with client.stream("GET", url, headers=req_headers) as resp:
                if resp.status_code >= 400:
                    logger.warning(f"[R插件] 直播流 {url[:80]} 状态码 {resp.status_code}")
                    return None
                with open(path, "wb") as fp:
                    async for chunk in resp.aiter_bytes(65536):
                        if not chunk:
                            continue
                        fp.write(chunk)
                        total += len(chunk)
                        if time.monotonic() >= deadline:
                            break
    except Exception as exc:  # noqa: BLE001
        # 到点关闭连接、读流被掐断都会走到这里，只要有数据就继续
        logger.debug(f"[R插件] 直播流读取结束（{total} 字节）: {exc}")

    if not os.path.exists(path) or os.path.getsize(path) < min_bytes:
        logger.warning(
            f"[R插件] 直播流太短（{os.path.getsize(path) if os.path.exists(path) else 0} 字节），丢弃"
        )
        delete_file(path)
        return None
    logger.info(f"[R插件] 录到直播流 {total / 1024 / 1024:.1f}MB / {seconds}秒")
    return path


async def download_images(
    urls: Sequence[str],
    *,
    headers: Optional[Dict[str, str]] = None,
    prefix: str = "img",
    referer: Optional[str] = None,
    limit: int = 120,
) -> List[str]:
    """并发下载一组图片，返回成功的本地路径（顺序保持）"""
    targets = [u for u in urls if u][:limit]
    if not targets:
        return []

    async def _one(index: int, url: str) -> Optional[str]:
        path = build_temp_path(f"{prefix}_{index}", ".jpg")
        return await download_file(
            url, path, headers=headers, referer=referer, timeout=60, threads=0
        )

    results = await asyncio.gather(
        *[_one(i, u) for i, u in enumerate(targets)], return_exceptions=True
    )
    return [r for r in results if isinstance(r, str)]


# ---------------------------------------------------------------- ffmpeg


def _run_ffmpeg(args: List[str], timeout: int = 300) -> bool:
    try:
        proc = subprocess.run(
            # -nostdin：不读标准输入。ffmpeg 在 stdin 是终端时会开键盘交互模式，
            # 机器人进程挂在 tty 上跑就会被卡死（直播转封装踩过这个坑）
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        if proc.returncode != 0:
            logger.warning(f"[R插件] ffmpeg 失败: {proc.stderr.decode('utf-8', 'ignore')[:300]}")
            return False
        return True
    except FileNotFoundError:
        logger.error("[R插件] 未找到 ffmpeg，请先在服务器上安装")
        return False
    except Exception as exc:  # noqa: BLE001
        logger.error(f"[R插件] ffmpeg 执行异常: {exc}")
        return False


async def merge_video_audio(video_path: str, audio_path: str, output_path: str) -> Optional[str]:
    """B站/部分平台音视频分离，合并成 mp4"""
    ok = await asyncio.to_thread(
        _run_ffmpeg,
        ["-y", "-i", video_path, "-i", audio_path, "-c", "copy", output_path],
    )
    if ok and os.path.exists(output_path):
        return output_path
    return None


async def clip_merge_video_audio(
    video_path: str,
    audio_path: Optional[str],
    output_path: str,
    duration_seconds: int,
    timeout: int = 120,
) -> Optional[str]:
    """无损截取前 N 秒音视频并封装为 mp4（+faststart）"""
    secs = str(max(1, int(duration_seconds)))
    if audio_path:
        args = [
            "-y",
            "-i",
            video_path,
            "-i",
            audio_path,
            "-t",
            secs,
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            output_path,
        ]
    else:
        args = [
            "-y",
            "-i",
            video_path,
            "-t",
            secs,
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            output_path,
        ]
    ok = await asyncio.to_thread(_run_ffmpeg, args, timeout)
    if ok and os.path.exists(output_path) and os.path.getsize(output_path) > 0:
        return output_path
    return None


async def clip_stream_url_to_mp4(
    url: str,
    output_path: str,
    duration_seconds: int,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 60,
) -> Optional[str]:
    """兜底：直链流用 ffmpeg -t 无损截取前 N 秒为 mp4"""
    secs = str(max(1, int(duration_seconds)))
    args = ["-y"]
    if headers:
        hdr_lines = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if v)
        if hdr_lines:
            args += ["-headers", hdr_lines]
    args += ["-i", url, "-t", secs, "-c", "copy", "-movflags", "+faststart", output_path]
    ok = await asyncio.to_thread(_run_ffmpeg, args, timeout)
    if ok and os.path.exists(output_path) and os.path.getsize(output_path) > 0:
        return output_path
    return None


async def concat_ts(ts_list_file: str, output_path: str) -> Optional[str]:
    """AcFun 之类的 m3u8 分片，按 concat 列表合并"""
    ok = await asyncio.to_thread(
        _run_ffmpeg,
        ["-y", "-f", "concat", "-safe", "0", "-i", ts_list_file, "-c", "copy", output_path],
    )
    if ok and os.path.exists(output_path):
        return output_path
    return None


async def convert_flv_to_mp4(flv_path: str) -> Optional[str]:
    output = flv_path.rsplit(".", 1)[0] + ".mp4"
    ok = await asyncio.to_thread(_run_ffmpeg, ["-y", "-i", flv_path, "-c", "copy", output])
    return output if ok and os.path.exists(output) else None


async def convert_audio_to_mp3(
    src_path: str,
    *,
    bitrate: str = "320k",
    timeout: int = 300,
) -> Optional[str]:
    """
    把音频转成 mp3。

    语音消息（Record）最终会被适配器转成 base64 交给协议端，而 flac/ape 这类容器
    对端不一定认；网易云无损（flac）想发语音就必须先转 mp3。

    转码失败返回 None，由调用方决定改发文件还是放弃。
    """
    if not src_path or not os.path.exists(src_path):
        return None
    if src_path.lower().endswith(".mp3"):
        return src_path

    output = os.path.splitext(src_path)[0] + ".mp3"
    ok = await asyncio.to_thread(
        _run_ffmpeg,
        ["-y", "-i", src_path, "-vn", "-c:a", "libmp3lame", "-b:a", bitrate, output],
        timeout,
    )
    if ok and os.path.exists(output) and os.path.getsize(output) > 0:
        # 转码成功后原文件就没用了，及时删掉，避免 temp 目录堆无损文件
        delete_file(src_path)
        return output
    delete_file(output)
    return None


# ---------------------------------------------------------------- 消息组装


def create_forward_message(
    content_list: List[Union[List[Any], Dict[str, Any]]],
    default_name: Optional[str] = None,
    default_uin: Optional[Union[int, str]] = None,
) -> Comp.Nodes:
    """把多段内容打包成合并转发节点"""
    nodes = Comp.Nodes([])
    for item in content_list:
        if isinstance(item, list):
            nodes.nodes.append(Comp.Node(uin=default_uin, name=default_name, content=item))
        elif isinstance(item, dict) and "content" in item:
            nodes.nodes.append(
                Comp.Node(
                    uin=item.get("uin", default_uin),
                    name=item.get("name", default_name),
                    content=item["content"],
                )
            )
    return nodes


async def send_forward_message(
    event: AstrMessageEvent,
    content_list: List[Union[List[Any], Dict[str, Any]]],
    default_name: Optional[str] = None,
    default_uin: Optional[Union[int, str]] = None,
) -> Any:
    if default_name is None:
        default_name = event.get_sender_name()
    if default_uin is None:
        default_uin = event.get_sender_id()
    nodes = create_forward_message(content_list, default_name, default_uin)
    return event.chain_result([nodes])


def build_image_components(paths: Sequence[str]) -> List[Comp.Image]:
    return [Comp.Image.fromFileSystem(p) for p in paths if p]


# AstrBot 配了 callback_api_base 时，Video.to_dict() 会自动把本地文件注册成 URL，
# 这时候走 file:// 反而最省（流式，不占内存）；没配就只能 base64，否则 NapCat 在容器里
# 看不到宿主机路径，直接 ENOENT。
_USE_FILE_SERVICE = False

# 视频「URL 直发」：给 OneBot 协议端（NapCat / LLOneBot 等）一个它能下载到的 HTTP 地址，
# 让协议端自己去拉流，而不是插件把整个视频读成 base64 塞进 WebSocket。
#   * 完全绕开 base64：不吃内存、不受「文件名太长 / base64 串过长」限制
#   * 走 AstrBot 自带的 /api/file/{token} 文件服务（无需鉴权），由协议端按 URL 下载
#   * 只对配置里列出的平台类型生效，避免把内网地址（如 172.17.0.1）发给 Telegram / QQ 官方
_VIDEO_URL_BASE = ""
_VIDEO_URL_PLATFORMS = ("aiocqhttp", "napcat", "onebot")
# 文件 token 有效期（秒）：NapCat 可能多次 Range 拉取，用 single_use=False + 较长 TTL
_VIDEO_URL_TOKEN_TTL = 900.0

# ---------------------------------------------------------------- QQ 官方机器人限制
# 这些数字来自 AstrBot 的 qqofficial 适配器与平台文档，不是插件自己拍的：
#   * 视频卡片 file_type=2 软限 30MB，超了官方会降级成文件
#   * 文件 file_type=4 硬限 200MB，超了报 850031
#   * 适配器只在 >QQOFFICIAL_CHUNKED_UPLOAD_THRESHOLD(10MB) 才走 upload_id 分片，
#     否则把整个文件 base64 塞进 file_data，而平台 file_data 上限只有 5MB
_QQ_OFFICIAL_PLATFORMS = ("qq_official", "qq_official_webhook")
_QQ_OFFICIAL_VIDEO_CARD_MB = 30
_QQ_OFFICIAL_FILE_HARD_MB = 200
_QQ_OFFICIAL_CHUNK_MIN_MB = 10
_QQ_OFFICIAL_BASE64_MAX_MB = 5


def qq_official_limits():
    """返回 qq_official 的四条界限（MB），供日志/自检使用。"""
    return {
        "video_card": _QQ_OFFICIAL_VIDEO_CARD_MB,
        "file_hard": _QQ_OFFICIAL_FILE_HARD_MB,
        "chunk_min": _QQ_OFFICIAL_CHUNK_MIN_MB,
        "base64_max": _QQ_OFFICIAL_BASE64_MAX_MB,
    }


def effective_video_limit_mb(event: Any, max_mb: int = 0) -> int:
    """
    某个平台本次「真正生效」的体积上限（MB）；返回 0 表示不做体积限制。

    调用方的提示文案如果直接印配置值，在 qq_official 上会和实际判断矛盾
    （配置 0 不限或 9999，但文件硬限 200）。构造文案时用这个函数取数。
    """
    configured = int(max_mb or 0)
    if _platform_of(event) in _QQ_OFFICIAL_PLATFORMS:
        if configured <= 0:
            return _QQ_OFFICIAL_FILE_HARD_MB
        return min(configured, _QQ_OFFICIAL_FILE_HARD_MB)
    return max(0, configured)


def set_file_service(enabled: bool) -> None:
    global _USE_FILE_SERVICE
    _USE_FILE_SERVICE = bool(enabled)


def set_video_url_base(base: str, platforms=None) -> str:
    """配置「URL 直发」的文件服务地址与生效平台类型（AstrBot 平台类型名，如 aiocqhttp）。"""
    global _VIDEO_URL_BASE, _VIDEO_URL_PLATFORMS
    _VIDEO_URL_BASE = (base or "").strip().rstrip("/")
    if platforms is not None:
        cleaned = tuple(str(p).strip().lower() for p in platforms if str(p).strip())
        _VIDEO_URL_PLATFORMS = cleaned or _VIDEO_URL_PLATFORMS
    return _VIDEO_URL_BASE


def _platform_of(event: Any) -> str:
    """取事件所属平台的类型名（aiocqhttp / telegram / qq_official …），失败返回空串。"""
    if event is None:
        return ""
    try:
        return str(event.get_platform_name() or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _url_send_enabled(platform: str) -> bool:
    """该平台类型是否走 URL 直发（前提是已配置 _VIDEO_URL_BASE）。"""
    if not _VIDEO_URL_BASE:
        return False
    plat = (platform or "").lower()
    return any(token in plat for token in _VIDEO_URL_PLATFORMS)


async def register_file_url(
    path: str, *, event: Any = None, ttl: Optional[float] = None
) -> Optional[str]:
    """
    把本地媒体注册到 AstrBot 文件服务，返回给 OneBot 协议端拉取的 HTTP URL。

    复用 _VIDEO_URL_BASE 与 _VIDEO_URL_PLATFORMS：未配置或平台不命中时返回 None，
    由调用方回退到 base64 或组件直发。
    """
    if not path or not os.path.exists(path):
        return None
    if not _url_send_enabled(_platform_of(event)):
        return None
    try:
        token = await file_token_service.register_file(
            path, timeout=ttl or _VIDEO_URL_TOKEN_TTL, single_use=False
        )
        return f"{_VIDEO_URL_BASE}/api/file/{token}"
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[R插件] 注册文件服务 URL 失败：{exc}")
        return None


async def video_components(
    path: str,
    name: str = "",
    max_mb: int = 0,
    *,
    event: Any = None,
    ignore_size_limit: bool = False,
) -> List[Any]:
    """
    本地视频转成发送组件（按平台选择最优发送方式，能不 base64 就不 base64）。

    策略优先级：
    1. qq_official（QQ 官方机器人）：官方适配器不支持 base64://，只能用本地文件路径。
       ≤30MB 发视频卡片（file_type=2）；>30MB 降级成文件卡片（file_type=4，硬限 200MB）；
       实际生效上限 = min(max_mb, 200MB)；5~10MB 是适配器死区（它只在 >10MB 才分片，
       否则整段 base64 超过平台 file_data 上限），直接跳过并记日志说明原因。
    2. OneBot/NapCat（_VIDEO_URL_BASE 已配置且平台命中）：注册到 AstrBot 文件服务，发 URL 直发，
       协议端自己下载，彻底避免 base64。
    3. 配了全局 callback_api_base：用 file:// 交给 AstrBot 文件服务转 URL。
    4. 兜底：base64://（旧行为，仅在上面的直发路径都不可用时使用）。

    超过 max_mb（MB）时返回空列表，由调用方改发文字提示；max_mb <= 0 或 ignore_size_limit=True 时跳过配置体积上限检查（仍保留 qq_official 200MB 硬限）。
    """
    if not path or not os.path.exists(path):
        return []

    size_mb = os.path.getsize(path) / 1024 / 1024
    platform = _platform_of(event)
    is_official = platform in _QQ_OFFICIAL_PLATFORMS

    configured_mb = int(max_mb or 0)
    if ignore_size_limit or configured_mb <= 0:
        # 预览或配置为 0（不限制）：跳过配置上限，仍保留 qq_official 200MB 平台硬限
        if is_official and size_mb > _QQ_OFFICIAL_FILE_HARD_MB:
            if ignore_size_limit:
                logger.warning(
                    f"[R插件][qq_official] 视频 {size_mb:.1f}MB 超过文件卡片硬限 "
                    f"{_QQ_OFFICIAL_FILE_HARD_MB}MB，跳过发送"
                )
            else:
                logger.warning(
                    f"[R插件][qq_official] 视频 {size_mb:.1f}MB 超过文件卡片硬限 "
                    f"{_QQ_OFFICIAL_FILE_HARD_MB}MB（配置为不限制仍无法突破平台限制），跳过发送"
                )
            return []
    else:
        # 配置上限；qq_official 还要受平台文件硬限约束（配置不能突破硬限）
        limit_mb = min(configured_mb, _QQ_OFFICIAL_FILE_HARD_MB) if is_official else configured_mb

        if size_mb > limit_mb:
            if is_official and configured_mb > _QQ_OFFICIAL_FILE_HARD_MB:
                logger.warning(
                    f"[R插件][qq_official] 视频 {size_mb:.1f}MB 超过文件卡片硬限 "
                    f"{_QQ_OFFICIAL_FILE_HARD_MB}MB（配置 {configured_mb}MB 无法突破平台限制），跳过发送"
                )
            else:
                logger.warning(
                    f"[R插件] 视频 {path} 体积 {size_mb:.1f}MB 超过上限 {limit_mb}MB，跳过发送"
                )
            return []

    # 1) QQ 官方机器人：绝不 base64，走本地文件路径交给适配器上传
    if is_official:
        # 适配器只在 >10MB 才分片；≤5MB 直接 base64 也合规。5~10MB 两头都不占，必失败
        if _QQ_OFFICIAL_BASE64_MAX_MB < size_mb <= _QQ_OFFICIAL_CHUNK_MIN_MB:
            reason = (
                f"该视频 {size_mb:.1f}MB 处于官方机器人 "
                f"{_QQ_OFFICIAL_BASE64_MAX_MB}~{_QQ_OFFICIAL_CHUNK_MIN_MB}MB 不可发送区间："
                f"AstrBot 适配器仅在超过 {_QQ_OFFICIAL_CHUNK_MIN_MB}MB 时才分片上传，"
                f"而平台 file_data 上限为 {_QQ_OFFICIAL_BASE64_MAX_MB}MB。已跳过。"
            )
            logger.warning(f"[R插件][qq_official] {reason}")
            # 返回文字组件：调用方没法表达这种「非上限」原因，硬套 "超过 X MB" 会误导
            return [Comp.Plain(reason)]
        # 视频卡片软限 30MB，超了降级成文件卡片（file_type=4），用户可下载观看
        if size_mb > _QQ_OFFICIAL_VIDEO_CARD_MB:
            file_name = (name or os.path.basename(path) or "video.mp4").strip()
            logger.info(
                f"[R插件][qq_official] 视频 {size_mb:.1f}MB 超过视频卡片软限 "
                f"{_QQ_OFFICIAL_VIDEO_CARD_MB}MB，改用文件卡片发送：{file_name}"
            )
            return [Comp.File(name=file_name, file=os.path.abspath(path))]
        return [Comp.Video.fromFileSystem(path)]

    # 2) OneBot/NapCat：URL 直发（需要协议端能访问到 _VIDEO_URL_BASE）
    if _url_send_enabled(platform):
        try:
            token = await file_token_service.register_file(
                path, timeout=_VIDEO_URL_TOKEN_TTL, single_use=False
            )
            url = f"{_VIDEO_URL_BASE}/api/file/{token}"
            logger.info(f"[R插件] 视频直发（文件服务 URL）：{url}")
            return [Comp.Video(url)]
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[R插件] 注册文件服务失败，回退 base64：{exc}")

    # 3) 全局文件服务（callback_api_base）：走 file:// 由 AstrBot 转 URL
    if _USE_FILE_SERVICE:
        return [Comp.Video.fromFileSystem(path)]

    # 4) 兜底：base64
    try:
        with open(path, "rb") as fp:
            payload = base64.b64encode(fp.read()).decode()
        return [Comp.Video(f"base64://{payload}")]
    except Exception as exc:  # noqa: BLE001
        logger.error(f"[R插件] 读取视频失败 {path}: {exc}")
        return []


async def local_image(
    url: str,
    *,
    referer: str = "",
    headers: Optional[Dict[str, str]] = None,
    prefix: str = "img",
    timeout: float = 60.0,
    proxy: Optional[str] = None,
) -> Optional[Any]:
    """
    先把图片下载到本地再发。

    第三方 CDN（抖音 douyinpic / 小黑盒 / 米游社 …）基本都校验 Referer，而
    `Comp.Image.fromURL()` 是让 AstrBot 自己去下（不带 Referer）→ 403；
    更要命的是**一张图失败会把整条消息链丢掉**，后面的正文也跟着发不出去。
    """
    if not url:
        return None
    path = await download_file(
        url,
        build_temp_path(prefix, ".jpg"),
        headers=headers,
        referer=referer,
        timeout=timeout,
        proxy=proxy,
    )
    if not path:
        return None
    release_file(path, 180.0)
    return Comp.Image.fromFileSystem(path)


def image_send_results(
    event: AstrMessageEvent,
    components: Sequence[Any],
    *,
    use_forward: bool = True,
    batch: int = 0,
) -> List[Any]:
    """
    多图统一发送（对应 R 插件的 sendImagesInBatches）。

    * use_forward=True：走合并转发，**一张图一个节点**，和原插件观感一致，也不会刷屏
    * batch>0：每条转发最多装 batch 张，超过就拆成多条转发；0 = 全部塞一条
    * use_forward=False：直接发，batch>0 时同样按批拆成多条消息

    节点里的图片由 AstrBot 的 `Node.to_dict()` 自动转 base64，所以本地文件也能进转发。
    """
    comps = [c for c in components if c is not None]
    if not comps:
        return []

    if not use_forward:
        groups = chunked(comps, batch) if batch and batch > 0 else [comps]
        return [event.chain_result(group) for group in groups]

    name = event.get_sender_name()
    uin = event.get_sender_id()
    nodes = [Comp.Node(uin=uin, name=name, content=[comp]) for comp in comps]
    node_groups = chunked(nodes, batch) if batch and batch > 0 else [nodes]
    return [event.chain_result([Comp.Nodes(list(group))]) for group in node_groups]


def release_file(path: str, delay: float = 180.0) -> None:
    """延后删除：AstrBot 是发送时才读文件（图片会转 base64），删早了会读不到"""
    if not path:
        return
    try:
        asyncio.get_running_loop().call_later(delay, lambda: delete_file(path))
    except RuntimeError:
        delete_file(path)


async def cover_text_result(
    event: AstrMessageEvent,
    cover_url: str,
    text: str,
    *,
    referer: str = "",
    headers: Optional[Dict[str, str]] = None,
    prefix: str = "cover",
) -> Any:
    """
    封面 + 正文的固定组合。

    封面下载失败就只发正文——绝不能让一张封面把整条消息带崩。
    """
    cover = await local_image(cover_url, referer=referer, headers=headers, prefix=prefix)
    if cover is not None:
        return event.chain_result([cover, Comp.Plain("\n" + text)])
    return event.plain_result(text)


def release_video(path: str, delay: float = 300.0) -> None:
    """
    发送完本地视频后清理。

    base64 模式数据已经在内存里了，可以立刻删；
    URL / 文件服务模式下，协议端是在真正发送时才来拉取文件，文件必须还在，
    所以延后删除（URL 直发时按 token 有效期延长），交给事件循环定时器处理。
    """
    if not path:
        return
    effective_delay = delay
    if _VIDEO_URL_BASE:
        effective_delay = max(delay, _VIDEO_URL_TOKEN_TTL)
    if _USE_FILE_SERVICE or _VIDEO_URL_BASE:
        try:
            asyncio.get_running_loop().call_later(effective_delay, lambda: delete_file(path))
            return
        except RuntimeError:
            pass
    delete_file(path)


async def video_result(
    event: AstrMessageEvent, path: str, name: str, max_mb: int, fallback: str
) -> Any:
    """视频统一发送：能发就发，超上限/读不出来就发文字提示

    fallback 文案里别带平台链接：机器人自己的回复会再被路由命中（见 AGENTS 2.5），
    需要脱敏时先过 strip_route_links()。
    """
    components = await video_components(path, name, max_mb, event=event)
    if components:
        return event.chain_result(components)
    return event.plain_result(fallback)


def single_result(event: AstrMessageEvent, *components: Any) -> Any:
    """一组组件拼成一条消息返回"""
    flat: List[Any] = []
    for comp in components:
        if comp is None:
            continue
        if isinstance(comp, (list, tuple)):
            flat.extend([c for c in comp if c is not None])
        else:
            flat.append(comp)
    return event.chain_result(flat)


def text_result(event: AstrMessageEvent, text: str) -> Any:
    return event.plain_result(text)
