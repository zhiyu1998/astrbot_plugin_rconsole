import asyncio
import os
import platform
import re
import shutil
import struct
import subprocess
from urllib.parse import urlparse, parse_qs

import aiofiles
import astrbot.api.message_components as Comp
import httpx
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from bilibili_api import video, Credential, live, article
from bilibili_api.dynamic import Dynamic
from bilibili_api.opus import Opus
from bilibili_api.video import VideoDownloadURLDataDetecter

from .common import (
    build_temp_path,
    cache_dir,
    clip_merge_video_audio,
    clip_stream_url_to_mp4,
    convert_flv_to_mp4,
    cover_text_result,
    delete_boring_characters,
    delete_file,
    download_stream_segment,
    effective_video_limit_mb,
    fetch_json,
    image_send_results,
    limit_notice,
    local_image,
    release_video,
    remove_files,
    strip_route_links,
    truncate_str,
    video_components,
)
from ..constants.bili23 import *

# B站 CDN 拉流很慢，默认 5 秒的 read timeout 必炸，这里给足时间
BILI_DOWNLOAD_TIMEOUT = httpx.Timeout(connect=20.0, read=600.0, write=600.0, pool=30.0)


async def download_b_file(url, full_file_name, progress_callback=None, retries=3):
    """
        下载视频文件和音频文件（带重试，避免大文件 ReadTimeout 直接失败）

    :param url: 下载地址
    :param full_file_name: 落地文件名
    :param progress_callback: 进度回调，可为空
    :param retries: 重试次数
    :return: 落地文件名
    """
    progress_callback = progress_callback or (lambda _msg: None)
    last_error = None

    for attempt in range(1, retries + 1):
        try:
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"),
                timeout=BILI_DOWNLOAD_TIMEOUT,
            ) as client:
                async with client.stream("GET", url, headers=BILIBILI_HEADER) as resp:
                    if resp.status_code >= 400:
                        raise RuntimeError(f"HTTP {resp.status_code}")
                    total_len = int(resp.headers.get("content-length") or 0)
                    current_len = 0
                    async with aiofiles.open(full_file_name, "wb") as f:
                        async for chunk in resp.aiter_bytes(262144):
                            current_len += len(chunk)
                            await f.write(chunk)
                            if total_len:
                                progress_callback(f"下载进度：{round(current_len / total_len, 3)}")
                    # CDN 偶尔会提前断流，长度对不上就当失败重来
                    if total_len and current_len < total_len:
                        raise RuntimeError(f"下载不完整 {current_len}/{total_len}")
            return full_file_name
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            logger.warning(f"[R插件][B站] 媒体下载失败（第 {attempt}/{retries} 次）: {exc}")
            delete_file(full_file_name)
            if attempt < retries:
                await asyncio.sleep(2 * attempt)

    raise RuntimeError(f"B站媒体下载失败: {last_error}")


async def merge_file_to_mp4(
    v_full_file_name: str, a_full_file_name: str, output_file_name: str, log_output: bool = False
):
    """
    合并视频文件和音频文件
    :param v_full_file_name: 视频文件路径
    :param a_full_file_name: 音频文件路径
    :param output_file_name: 输出文件路径
    :param log_output: 是否显示 ffmpeg 输出日志，默认忽略
    :return:
    """
    logger.info(f"正在合并：{output_file_name}")

    # 构建 ffmpeg 命令
    command = (
        f'ffmpeg -y -i "{v_full_file_name}" -i "{a_full_file_name}" -c copy "{output_file_name}"'
    )
    stdout = None if log_output else subprocess.DEVNULL
    stderr = None if log_output else subprocess.DEVNULL

    if platform.system() == "Windows":
        # Windows 下使用 run_in_executor
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(
            None, lambda: subprocess.call(command, shell=True, stdout=stdout, stderr=stderr)
        )
    else:
        # 其他平台使用 create_subprocess_shell
        process = await asyncio.create_subprocess_shell(
            command, shell=True, stdout=stdout, stderr=stderr
        )
        await process.communicate()


def extra_bili_info(video_info):
    """
    格式化视频信息
    """
    video_state = video_info["stat"]
    video_like, video_coin, video_favorite, video_share, video_view, video_danmaku, video_reply = (
        video_state["like"],
        video_state["coin"],
        video_state["favorite"],
        video_state["share"],
        video_state["view"],
        video_state["danmaku"],
        video_state["reply"],
    )

    video_data_map = {
        "点赞": video_like,
        "硬币": video_coin,
        "收藏": video_favorite,
        "分享": video_share,
        "总播放量": video_view,
        "弹幕数量": video_danmaku,
        "评论": video_reply,
    }

    video_info_result = ""
    for key, value in video_data_map.items():
        if int(value) > 10000:
            formatted_value = f"{value / 10000:.1f}万"
        else:
            formatted_value = value
        video_info_result += f"{key}: {formatted_value} | "

    return video_info_result


def _cleanup_bili_cache(download_path: str, merged: str) -> None:
    """删掉合并产物与空目录，避免 data/bilibili_cache 越攒越大（保留给旧调用方）"""
    release_video(merged)


# ==================== 画质 / 编码 / BBDown ====================

# 画质选项：label 直接存进配置，值是 B 站 qn（None = 不指定，取最高可用）
AUTO_RESOLUTION = "自动（最高可用）"
BILI_RESOLUTION_MAP = {
    "8K 超高清": 127,
    "杜比视界": 126,
    "HDR 真彩": 125,
    "4K 超清": 120,
    "1080P60 高帧率": 116,
    "1080P+ 高码率": 112,
    "1080P 高清": 80,
    "720P60 高帧率": 74,
    "720P 高清": 64,
    "480P 清晰": 32,
    "360P 流畅": 16,
    AUTO_RESOLUTION: None,
}
# 从高到低，BBDown 的 -q 需要「该画质及以下」的优先级列表
BILI_RESOLUTION_ORDER = [
    "8K 超高清",
    "杜比视界",
    "HDR 真彩",
    "4K 超清",
    "1080P60 高帧率",
    "1080P+ 高码率",
    "1080P 高清",
    "720P60 高帧率",
    "720P 高清",
    "480P 清晰",
    "360P 流畅",
]
VIDEO_CODEC_PRIORITY = {
    "auto": "hevc,av1,avc",
    "av1": "av1,hevc,avc",
    "hevc": "hevc,av1,avc",
    "avc": "avc,hevc,av1",
}
CODEC_ID_MAP = {"avc": 7, "hevc": 12, "av1": 13}
BILI_CDN_MAP = {
    "不使用": "",
    "腾讯CDN": "upos-sz-mirrorcos.bilivideo.com",
    "百度CDN": "upos-sz-mirrorbd.bilivideo.com",
    "华为CDN": "upos-sz-mirrorhw.bilivideo.com",
    "阿卡迈（海外）": "upos-sz-mirrorakamai.bilivideo.com",
    "HK-CDN": "upos-sz-mirroraliov.bilivideo.com",
    "08ccdn": "upos-sz-mirror08c.bilivideo.com",
}


def _resolution_priority(label: str) -> str:
    """BBDown -q：从选中画质往下全部列出来，作为优先级"""
    if label in BILI_RESOLUTION_ORDER:
        return ", ".join(BILI_RESOLUTION_ORDER[BILI_RESOLUTION_ORDER.index(label) :])
    return ", ".join(BILI_RESOLUTION_ORDER)


def _pick_stream_dicts(play_data: dict, resolution_label: str, video_codec: str):
    """
    自己从 playurl 的 dash 里挑流，实现画质选择，返回 (video_dict, audio_dict)。

    bilibili_api 的 get_download_url 固定按 qn=127 请求（返回全部分P画质），
    但 VideoDownloadURLDataDetecter.detect_best_streams() 永远选最高，
    所以要按配置的 qn 自己挑：先精确匹配，没有就取不高于目标的最高画质。
    """
    dash = (play_data or {}).get("dash") or {}
    videos = [s for s in (dash.get("video") or []) if s.get("baseUrl") or s.get("base_url")]
    audios = [s for s in (dash.get("audio") or []) if s.get("baseUrl") or s.get("base_url")]
    if not videos:
        return None, None

    target = BILI_RESOLUTION_MAP.get(resolution_label)
    pool = videos
    if target:
        exact = [s for s in videos if s.get("id") == target]
        if exact:
            pool = exact
        else:
            lower = [s for s in videos if isinstance(s.get("id"), int) and s["id"] <= target]
            if lower:
                best_id = max(s["id"] for s in lower)
                pool = [s for s in lower if s["id"] == best_id]

    codec_id = CODEC_ID_MAP.get(video_codec)
    if codec_id:
        same_codec = [s for s in pool if s.get("codecid") == codec_id]
        if same_codec:
            pool = same_codec

    video_stream = max(pool, key=lambda s: s.get("bandwidth") or 0)
    audio_stream = max(audios, key=lambda s: s.get("bandwidth") or 0) if audios else None
    logger.info(
        f"[R插件][B站] 选中画质 qn={video_stream.get('id')} codec={video_stream.get('codecid')} "
        f"带宽={video_stream.get('bandwidth')}（目标={resolution_label}）"
    )
    return video_stream, audio_stream


def _pick_streams(play_data: dict, resolution_label: str, video_codec: str):
    """兼容接口：返回 (video_url, audio_url)"""
    video_stream, audio_stream = _pick_stream_dicts(play_data, resolution_label, video_codec)
    if not video_stream:
        return None, None
    v_url = video_stream.get("baseUrl") or video_stream.get("base_url")
    a_url = (audio_stream.get("baseUrl") or audio_stream.get("base_url")) if audio_stream else None
    return v_url, a_url


# ==================== 超时长前 N 分钟预览（DASH SegmentBase + sidx） ====================


def _stream_candidate_urls(stream: dict) -> list[str]:
    """提取流的主地址与备用 CDN 地址列表（保序去重）"""
    urls = []
    for key in ("baseUrl", "base_url"):
        val = stream.get(key)
        if isinstance(val, str) and val and val not in urls:
            urls.append(val)
    for key in ("backupUrl", "backup_url"):
        items = stream.get(key)
        if isinstance(items, list):
            for val in items:
                if isinstance(val, str) and val and val not in urls:
                    urls.append(val)
    return urls


def _parse_byte_range(text: str) -> tuple[int, int] | None:
    """解析 'start-end' 字节区间"""
    if not text or "-" not in str(text):
        return None
    try:
        a, b = str(text).strip().split("-", 1)
        start, end = int(a), int(b)
        if start < 0 or end < start:
            return None
        return start, end
    except (ValueError, TypeError):
        return None


def _parse_sidx(buf: bytes) -> dict | None:
    """从 fMP4 头部/索引字节中解析 ISO BMFF sidx box"""
    offset = 0
    total = len(buf)
    while offset + 8 <= total:
        size, box_type = struct.unpack(">I4s", buf[offset : offset + 8])
        hdr_len = 8
        if size == 1:
            if offset + 16 > total:
                return None
            size = struct.unpack(">Q", buf[offset + 8 : offset + 16])[0]
            hdr_len = 16
        elif size == 0:
            size = total - offset
        if size < hdr_len or offset + size > total:
            return None
        if box_type == b"sidx":
            pos = offset + hdr_len
            if pos + 12 > offset + size:
                return None
            version = buf[pos]
            pos += 4  # version + flags
            _ref_id, timescale = struct.unpack(">II", buf[pos : pos + 8])
            pos += 8
            if not timescale:
                return None
            if version == 0:
                if pos + 8 > offset + size:
                    return None
                _ept, first_offset = struct.unpack(">II", buf[pos : pos + 8])
                pos += 8
            else:
                if pos + 16 > offset + size:
                    return None
                _ept, first_offset = struct.unpack(">QQ", buf[pos : pos + 16])
                pos += 16
            if pos + 4 > offset + size:
                return None
            _reserved, ref_count = struct.unpack(">HH", buf[pos : pos + 4])
            pos += 4
            if pos + ref_count * 12 > offset + size or ref_count <= 0:
                return None
            entries = []
            for _ in range(ref_count):
                w1, sub_dur, _w3 = struct.unpack(">III", buf[pos : pos + 12])
                pos += 12
                if (w1 >> 31) & 1:
                    # 嵌套 sub-sidx 不支持
                    return None
                ref_size = w1 & 0x7FFFFFFF
                entries.append((ref_size, sub_dur / timescale))
            return {"timescale": timescale, "first_offset": first_offset, "entries": entries}
        offset += size
    return None


async def _fetch_range_bytes(client: httpx.AsyncClient, url: str, start: int, end: int) -> bytes:
    """拉取指定 Range 字节；若服务端未返回 206 Partial Content 则立即中止，防止拉下全片"""
    expected = end - start + 1
    headers = {**BILIBILI_HEADER, "Range": f"bytes={start}-{end}"}
    async with client.stream("GET", url, headers=headers) as resp:
        if resp.status_code != 206:
            raise RuntimeError(f"HTTP {resp.status_code}（服务端未响应 Range 分片）")
        chunks = []
        got = 0
        async for chunk in resp.aiter_bytes(65536):
            chunks.append(chunk)
            got += len(chunk)
            if got > expected:
                break
    data = b"".join(chunks)
    if len(data) != expected:
        raise RuntimeError(f"Range 长度异常 {len(data)}/{expected}")
    return data


async def _download_dash_preview_stream(
    stream: dict,
    out_path: str,
    preview_seconds: int,
    retries: int = 2,
) -> str:
    """按 SegmentBase + sidx 仅拉取前 preview_seconds 秒所需的 fMP4 分片"""
    sb = stream.get("SegmentBase") or stream.get("segment_base") or {}
    init_range = _parse_byte_range(sb.get("Initialization") or sb.get("initialization") or "")
    index_range = _parse_byte_range(sb.get("indexRange") or sb.get("index_range") or "")
    if not init_range or not index_range:
        raise RuntimeError("DASH 流缺少 SegmentBase 索引信息")

    urls = _stream_candidate_urls(stream)
    if not urls:
        raise RuntimeError("DASH 流缺少下载地址")

    init_start, init_end = init_range
    index_start, index_end = index_range
    contiguous = init_start == 0 and index_start == init_end + 1
    # 给 1s 余量确保 ffmpeg -t <preview_seconds> 能截足关键帧和完整时长
    target_seconds = max(1.0, float(preview_seconds)) + 1.0
    last_error = None

    async with httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"),
        timeout=BILI_DOWNLOAD_TIMEOUT,
    ) as client:
        for url in urls:
            for attempt in range(1, retries + 1):
                try:
                    if contiguous:
                        header_bytes = await _fetch_range_bytes(client, url, 0, index_end)
                        sidx_source = header_bytes
                    else:
                        init_bytes = await _fetch_range_bytes(client, url, init_start, init_end)
                        index_bytes = await _fetch_range_bytes(client, url, index_start, index_end)
                        header_bytes = init_bytes + index_bytes
                        sidx_source = index_bytes

                    parsed = _parse_sidx(sidx_source)
                    if not parsed:
                        raise RuntimeError("解析 sidx 分片索引失败")

                    cum_dur = 0.0
                    cum_bytes = 0
                    seg_count = 0
                    for seg_size, seg_dur in parsed["entries"]:
                        cum_dur += seg_dur
                        cum_bytes += seg_size
                        seg_count += 1
                        if cum_dur >= target_seconds:
                            break
                    if cum_bytes <= 0:
                        raise RuntimeError("sidx 未包含有效分片")

                    fetch_start = index_end + 1
                    fetch_end = index_end + parsed["first_offset"] + cum_bytes
                    expected_body = fetch_end - fetch_start + 1
                    range_hdr = {**BILIBILI_HEADER, "Range": f"bytes={fetch_start}-{fetch_end}"}

                    async with client.stream("GET", url, headers=range_hdr) as resp:
                        if resp.status_code != 206:
                            raise RuntimeError(f"HTTP {resp.status_code}（分片未返回 206）")
                        received = 0
                        async with aiofiles.open(out_path, "wb") as fp:
                            await fp.write(header_bytes)
                            async for chunk in resp.aiter_bytes(262144):
                                if not chunk:
                                    continue
                                remain = expected_body - received
                                if remain <= 0:
                                    break
                                if len(chunk) > remain:
                                    chunk = chunk[:remain]
                                await fp.write(chunk)
                                received += len(chunk)
                                if received >= expected_body:
                                    break
                    if received < expected_body:
                        raise RuntimeError(f"分片下载不完整 {received}/{expected_body}")

                    logger.debug(
                        f"[R插件][B站预览] sidx 分片 {seg_count}/{len(parsed['entries'])} "
                        f"({cum_dur:.1f}s, {(len(header_bytes) + received) / 1024 / 1024:.2f}MB)"
                    )
                    return out_path
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    delete_file(out_path)
                    logger.warning(
                        f"[R插件][B站预览] 分片拉取失败（第 {attempt}/{retries} 次）: {exc}"
                    )
                    if attempt < retries:
                        await asyncio.sleep(1 * attempt)

    raise RuntimeError(f"B站预览分片拉取失败: {last_error}")


def _resolve_bbdown(configured: str) -> str:
    """找 BBDown 可执行文件，配置项优先，其次 PATH"""
    if configured and os.path.isfile(configured) and os.access(configured, os.X_OK):
        return configured
    found = shutil.which(configured or "BBDown") or shutil.which("BBDown")
    return found or ""


async def run_bbdown(
    bbdown_bin: str,
    url: str,
    page_num: int,
    work_dir: str,
    bvid: str,
    *,
    resolution: str,
    video_codec: str,
    sessdata: str = "",
    cdn: str = "",
    use_aria2: bool = False,
    timeout: float = 900.0,
) -> str:
    """调用 BBDown 下载，返回生成的 mp4 路径"""
    args = [
        bbdown_bin,
        url,
        "-e",
        VIDEO_CODEC_PRIORITY.get(video_codec, "hevc,av1,avc"),
        "-q",
        _resolution_priority(resolution),
        "--work-dir",
        work_dir,
        "-p",
        str(max(1, page_num)),
        "-F",
        bvid,
        "--skip-subtitle",
        "--skip-cover",
    ]
    if sessdata:
        args += ["-c", f"SESSDATA={sessdata}"]
    upos = BILI_CDN_MAP.get(cdn) or ""
    if upos:
        args += ["--upos-host", upos]
    if use_aria2:
        # BBDown 会调用 PATH 里的 aria2c；没装的话它自己会退回内置下载
        args.append("--use-aria2c")

    logger.info("[R插件][BBDown] " + " ".join(args))
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"BBDown 超时（{int(timeout)} 秒）")

    output = (stdout or b"").decode("utf-8", "ignore")
    if proc.returncode != 0:
        tail = output.strip().splitlines()[-6:]
        raise RuntimeError(" / ".join(tail) or f"BBDown 退出码 {proc.returncode}")

    expected = os.path.join(work_dir, f"{bvid}.mp4")
    if os.path.exists(expected):
        return expected

    # BBDown 有时会建子目录，兜底找最新的 mp4
    candidates = []
    for root, _dirs, files in os.walk(work_dir):
        for name in files:
            if name.lower().endswith(".mp4"):
                path = os.path.join(root, name)
                candidates.append((os.path.getmtime(path), path))
    if candidates:
        candidates.sort()
        return candidates[-1][1]
    raise RuntimeError("BBDown 执行完成但没找到 mp4 文件")


# ---------------------------------------------------------------- 直播


def _extract_live_room_id(url: str) -> str:
    """从 live.bilibili.com/1708071230 里抠直播间号"""
    path = url.split("?")[0].rstrip("/")
    match = re.search(r"/(\d+)$", path)
    if match:
        return match.group(1)
    # 短号形式 live.bilibili.com/blanc/1708071230 之类
    match = re.search(r"live\.bilibili\.com/([A-Za-z0-9]+)$", path)
    return match.group(1) if match else ""


def _bili_live_headers(cookie: str = "") -> dict:
    headers = dict(BILIBILI_HEADER)
    headers["referer"] = "https://live.bilibili.com/"
    if cookie:
        headers["cookie"] = cookie
    return headers


async def _fetch_bili_live_info(room_id: str, cookie: str = "") -> dict:
    """
    直播间信息（对应 R 插件的 getBiliStreamInfo）。

    先走官方 room/v1/Room/get_info（快、字段全），挂了再退回 bilibili_api。
    """
    data = await fetch_json(
        BILI_LIVE_INFO.format(room_id), headers=_bili_live_headers(cookie), timeout=15
    )
    if isinstance(data, dict) and data.get("code") == 0 and isinstance(data.get("data"), dict):
        return data["data"]
    logger.warning(
        f"[R插件][B站直播] get_info 接口异常（code={data.get('code') if isinstance(data, dict) else '?'}），改用 bilibili_api"
    )
    room = live.LiveRoom(room_display_id=int(room_id))
    payload = await room.get_room_info()
    return payload.get("room_info") or {}


async def _fetch_bili_live_stream(room_id: str, quality: int = 4, cookie: str = "") -> str:
    """
    直播流地址（对应 R 插件的 getBiliStream）。

    quality 4=原画 3=蓝光 2=超清 1=高清 0=流畅；原画没权限（未登录/需要粉丝牌）就逐档降级。
    """
    for qn in (quality, 3, 2, 1, 0):
        data = await fetch_json(
            BILI_LIVE_PLAY_URL.format(room_id, qn), headers=_bili_live_headers(cookie), timeout=15
        )
        if not isinstance(data, dict) or data.get("code") != 0:
            continue
        durl = ((data.get("data") or {}).get("durl")) or []
        if durl and isinstance(durl[0], dict):
            url = durl[0].get("url")
            if isinstance(url, str) and url.startswith("http"):
                logger.info(f"[R插件][B站直播] 使用 quality={qn} 的直播流")
                return url
    return ""


def _bili_live_quality(resolution: str) -> int:
    """
    把 BILI_RESOLUTION 的中文档位名换成直播 playUrl 的 quality 参数。

    直播只有 5 档（4 原画 / 3 蓝光 / 2 超清 / 1 高清 / 0 流畅），
    比视频的 qn 粗得多，所以按档位名归并即可。
    """
    text = str(resolution or "")
    if (
        not text
        or "自动" in text
        or "8K" in text
        or "杜比" in text
        or "HDR" in text
        or "4K" in text
        or "1080" in text
    ):
        return BILI_LIVE_QUALITY_MAX
    if "720" in text:
        return 3
    if "480" in text:
        return 2
    if "360" in text:
        return 1
    return BILI_LIVE_QUALITY_MAX


def _bili_live_text(info: dict, room_id: str, identify_prefix: str) -> str:
    """拼直播间文案（照 R 插件的字段顺序来）"""
    title = truncate_str(str(info.get("title") or "哔哩哔哩直播"), 100)
    lines = [f"{identify_prefix}哔哩哔哩直播，{title}"]

    desc = (
        str(info.get("description") or "")
        .replace("&lt;p&gt;", "")
        .replace("&lt;/p&gt;", "")
        .strip()
    )
    if desc:
        lines.append(f"📝 简述：{truncate_str(desc, 120)}")
    tags = str(info.get("tags") or "").strip()
    if tags:
        lines.append(f"🔖 标签：{truncate_str(tags, 80)}")
    parent_area = str(info.get("parent_area_name") or "").strip()
    area = str(info.get("area_name") or "").strip()
    if parent_area or area:
        lines.append(f"📍 分区：{parent_area}{'-' + area if area and parent_area else area}")
    live_time = str(info.get("live_time") or "").strip()
    if live_time and live_time != "0000-00-00 00:00:00":
        lines.append(f"⏰ 直播时间：{live_time}")
    online = info.get("online")
    if online is not None:
        lines.append(f"🏄‍♂️ 人气：{online}")
    lines.append(
        "📺 独立播放器: "
        f"https://www.bilibili.com/blackboard/live/live-activity-player.html?enterTheRoom=0&cid={room_id}"
    )
    return "\n".join(lines)


async def _process_bili_live(
    event: AstrMessageEvent,
    url: str,
    *,
    cookie: str = "",
    identify_prefix: str = "识别：",
    display_cover: bool = True,
    stream_duration: int = 10,
    stream_compat: bool = True,
    video_size_limit_mb: int = 0,
    resolution: str = "1080P",
):
    """B 站直播：房间信息 → 封面文案 → 录 N 秒流 → 转 mp4 → 发视频"""
    room_id = _extract_live_room_id(url)
    if not room_id:
        yield event.plain_result("无法识别直播间ID。")
        return

    try:
        info = await _fetch_bili_live_info(room_id, cookie)
    except Exception as exc:  # noqa: BLE001
        yield event.plain_result(f"B站直播间解析失败: {exc}")
        return
    if not info:
        yield event.plain_result("B站直播间解析失败：接口没有返回房间信息")
        return

    text = _bili_live_text(info, room_id, identify_prefix)
    cover = str(info.get("user_cover") or info.get("keyframe") or "")
    yield await cover_text_result(
        event,
        cover if display_cover else "",
        text,
        referer="https://live.bilibili.com/",
        prefix="bili_live_cover",
    )

    try:
        live_status = int(info.get("live_status") or 0)
    except (TypeError, ValueError):
        live_status = 0
    if live_status != BILI_LIVE_STATUS_LIVING:
        tip = "轮播中" if live_status == 2 else "未开播"
        yield event.plain_result(f"该直播间当前{tip}，等主播开播再来试试～")
        return

    quality = _bili_live_quality(resolution)
    stream_url = await _fetch_bili_live_stream(room_id, quality, cookie)
    if not stream_url:
        yield event.plain_result(
            "B站直播没有拿到直播流地址（可能需要登录 Cookie 才能取原画），稍后再试试"
        )
        return

    seconds = max(3, min(int(stream_duration or 10), 120))
    logger.info(f"[R插件][B站直播] 开始录 {seconds} 秒直播流")
    path = await download_stream_segment(
        stream_url,
        build_temp_path("bili_live", ".flv"),
        seconds=seconds,
        headers=BILIBILI_HEADER,
        referer="https://live.bilibili.com/",
    )
    if not path:
        yield event.plain_result("B站直播录制失败，可能是直播流地址过期了，稍后再试试")
        return

    if stream_compat:
        mp4_path = await convert_flv_to_mp4(path)
        if mp4_path:
            delete_file(path)
            path = mp4_path
        else:
            logger.warning("[R插件][B站直播] flv 转 mp4 失败（没装 ffmpeg？），直接发 flv")

    components = await video_components(path, "bili_live.mp4", video_size_limit_mb, event=event)
    if components:
        yield event.chain_result(components)
        release_video(path)
    else:
        delete_file(path)
        limit = effective_video_limit_mb(event, video_size_limit_mb)
        yield event.plain_result(
            f"直播片段已录好但超过 {limit}MB 发送上限，已跳过"
            if limit > 0
            else "直播片段已录好但无法发送（文件读取失败），已跳过"
        )


# ---------------------------------------------------------------- 目标提取

_BILI_SHORT_URL_RE = re.compile(
    r"(?:https?://)?(?:[A-Za-z0-9-]+\.)*(?:b23\.tv|bili2233\.cn)/[A-Za-z0-9._?%&+\-=/@~#]*"
)
_BILI_LONG_URL_RE = re.compile(
    r"(?:https?://)?(?:[A-Za-z0-9-]+\.)*bilibili\.com(?:/[A-Za-z0-9._?%&+\-=/@~#]*)?"
)
_BV_ID_RE = re.compile(r"(?<![0-9A-Za-z])[Bb][Vv]1[0-9A-Za-z]{9}(?![0-9A-Za-z])")


def _pick_bili_target(text: str) -> str:
    """
    从整条消息里抠出真正要解析的目标。

    消息可能长这样：
      * "https://www.bilibili.com/video/BV1GJ411x7h7"           纯链接
      * "https://www.bilibili.com/video/BV1GJ411x7h7 这歌绝了"   链接 + 闲聊
      * "BV1GJ411x7h7"                                          纯 BV 号
      * "[小程序/卡片] 哔哩哔哩 ... 链接: https://b23.tv/xxxx"    卡片注入文本

    优先级：短链 > 完整链接 > BV 号；都抠不到就原样返回（交给后面的老逻辑）。
    """
    text = (text or "").replace("\\/", "/").strip()  # CQ/JSON 里可能是 b23.tv\/xxx
    for pattern in (_BILI_SHORT_URL_RE, _BILI_LONG_URL_RE, _BV_ID_RE):
        match = pattern.search(text)
        if match:
            return match.group(0)
    return text


_BILI_DYN_ID_RE = re.compile(r"(?:t\.bilibili\.com|/opus)/(\d+)")


def _bili_img_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http://"):
        return "https://" + url[len("http://") :]
    return url


def _dedupe_bili_imgs(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in urls:
        u = _bili_img_url(raw)
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _collect_opus_words(obj) -> str:
    parts: list[str] = []

    def _walk(node) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return
        word = node.get("word")
        if isinstance(word, dict) and isinstance(word.get("words"), str):
            parts.append(word["words"])
            return
        rich = node.get("rich")
        if isinstance(rich, dict) and isinstance(rich.get("text"), str):
            parts.append(rich["text"])
            return
        for val in node.values():
            _walk(val)

    _walk(obj)
    return "".join(parts)


def _parse_opus_info(info: dict) -> dict:
    item = (info or {}).get("item") or {}
    modules = item.get("modules")
    if not isinstance(modules, list):
        return {"author": "", "title": "", "text": "", "pics": []}

    author = ""
    title = ""
    paragraphs: list[str] = []
    pics: list[str] = []

    for mod in modules:
        if not isinstance(mod, dict):
            continue
        mod_author = mod.get("module_author") or {}
        if isinstance(mod_author, dict) and mod_author.get("name"):
            author = str(mod_author["name"])
        mod_title = mod.get("module_title") or {}
        if isinstance(mod_title, dict) and mod_title.get("text"):
            title = str(mod_title["text"])
        mod_top = mod.get("module_top") or {}
        album = (
            ((mod_top.get("display") or {}).get("album") or {}) if isinstance(mod_top, dict) else {}
        )
        for pic in album.get("pics") or []:
            if isinstance(pic, dict) and pic.get("url"):
                pics.append(str(pic["url"]))
        mod_content = mod.get("module_content") or {}
        if not isinstance(mod_content, dict):
            continue
        for para in mod_content.get("paragraphs") or []:
            if not isinstance(para, dict):
                continue
            pic_pics = (para.get("pic") or {}).get("pics")
            if isinstance(pic_pics, list):
                for pic in pic_pics:
                    if isinstance(pic, dict) and pic.get("url"):
                        pics.append(str(pic["url"]))
                continue
            code_content = (para.get("code") or {}).get("content")
            if isinstance(code_content, str):
                if code_content.strip():
                    paragraphs.append(code_content.strip())
                continue
            para_text = _collect_opus_words(para).strip()
            if para_text:
                paragraphs.append(para_text)

    return {
        "author": author,
        "title": title,
        "text": "\n".join(paragraphs),
        "pics": _dedupe_bili_imgs(pics),
    }


def _parse_dynamic_info(info: dict) -> dict:
    item = (info or {}).get("item") or {}
    modules = item.get("modules")
    if not isinstance(modules, dict):
        return {"author": "", "title": "", "text": "", "pics": []}

    mod_author = modules.get("module_author") or {}
    author = str(mod_author.get("name") or "") if isinstance(mod_author, dict) else ""

    dyn = modules.get("module_dynamic") or {}
    if not isinstance(dyn, dict):
        dyn = {}
    major = dyn.get("major") or {}
    if not isinstance(major, dict):
        major = {}
    opus = major.get("opus") or {}
    draw = major.get("draw") or {}
    archive = major.get("archive") or {}
    article_mod = major.get("article") or {}

    desc_text = ((dyn.get("desc") or {}).get("text")) or ""
    opus_text = ((opus.get("summary") or {}).get("text")) if isinstance(opus, dict) else ""
    text = str(desc_text or opus_text or "").strip()

    title = ""
    for src in (opus, archive, article_mod):
        if isinstance(src, dict) and src.get("title"):
            title = str(src["title"]).strip()
            break

    pics: list[str] = []
    if isinstance(opus, dict):
        for pic in opus.get("pics") or []:
            if isinstance(pic, dict) and pic.get("url"):
                pics.append(str(pic["url"]))
    if isinstance(draw, dict):
        for pic in draw.get("items") or []:
            if isinstance(pic, dict) and pic.get("src"):
                pics.append(str(pic["src"]))

    if item.get("type") == "DYNAMIC_TYPE_FORWARD" and isinstance(item.get("orig"), dict):
        orig = _parse_dynamic_info({"item": item["orig"]})
        orig_head = f"// 转发自 @{orig['author'] or '未知UP主'}"
        if orig["title"]:
            orig_head += f"：{orig['title']}"
        orig_parts = [orig_head]
        if orig["text"]:
            orig_parts.append(orig["text"])
        orig_block = "\n".join(orig_parts)
        text = f"{text}\n\n{orig_block}".strip() if text else orig_block
        pics.extend(orig["pics"])

    return {
        "author": author,
        "title": title,
        "text": text,
        "pics": _dedupe_bili_imgs(pics),
    }


async def process_bilibili_url(
    event: AstrMessageEvent,
    credential: Credential,
    video_duration_maximum: int,
    video_size_limit_mb: int = 0,
    display_cover: bool = True,
    display_info: bool = True,
    display_intro: bool = True,
    display_online: bool = True,
    intro_len_limit: int = 50,
    resolution: str = AUTO_RESOLUTION,
    video_codec: str = "auto",
    use_bbdown: bool = False,
    bbdown_path: str = "BBDown",
    cdn: str = "不使用",
    bbdown_aria2c: bool = False,
    identify_prefix: str = "识别：",
    live_duration: int = 10,
    live_compat: bool = True,
    preview_minutes: int = 1,
):
    """
    核心代码：处理B站链接
    """
    # 1. URL 预处理
    # 当前收到的消息（可能是「链接 + 闲聊」或「[小程序/卡片] ... 链接: xxx」），
    # 先抠出真正的目标，别把整段话当 URL 用
    url: str = _pick_bili_target(event.message_str)
    url_reg = r"(http:|https:)\/\/(space|www|live|t).bilibili.com\/[A-Za-z\d._?%&+\-=\/#]*"
    b_short_rex = r"(https?://(?:b23\.tv|bili2233\.cn)/[A-Za-z\d._?%&+\-=\/#]+)"
    # BV处理
    if _BV_ID_RE.fullmatch(url):
        # 前缀统一成大写：BVID 主体区分大小写，不能整体 upper()
        url = "https://www.bilibili.com/video/BV" + url[2:]
    # 短链没带协议头时补一个，否则 httpx 直接抛 UnsupportedProtocol
    if ("b23.tv" in url or "bili2233.cn" in url) and not url.lower().startswith(
        ("http://", "https://")
    ):
        url = "https://" + url.lstrip("/")
    # 处理短号、小程序问题
    if "b23.tv" in url or "bili2233.cn" in url:
        try:
            b_short_match = re.search(b_short_rex, url.replace("\\", ""))
            if not b_short_match:
                yield event.plain_result("错误：B站短链接解析失败。")
                return
            b_short_url = b_short_match.group(0)
            async with httpx.AsyncClient(headers=BILIBILI_HEADER, follow_redirects=True) as client:
                resp = await client.get(b_short_url)
                url: str = str(resp.url)
        except (TypeError, httpx.RequestError):
            yield event.plain_result("错误：B站短链接解析失败。")
            return
    # 2. 根据 URL 类型分流处理
    # ================== 动态解析 ==================
    if ("t.bilibili.com" in url or "/opus/" in url) and credential:
        try:
            dyn_match = _BILI_DYN_ID_RE.search(url)
            if not dyn_match:
                yield event.plain_result("无法识别动态ID。")
                return
            dynamic_id = int(dyn_match.group(1))
            parsed = None
            try:
                parsed = _parse_opus_info(await Opus(dynamic_id, credential).get_info())
            except Exception as e:
                logger.info(f"[R插件] B站动态 opus 接口失败，改走 dynamic 接口: {e}")

            if parsed is None or (
                not parsed["text"] and not parsed["title"] and not parsed["pics"]
            ):
                parsed = _parse_dynamic_info(await Dynamic(dynamic_id, credential).get_info())

            if (
                not parsed["author"]
                and not parsed["text"]
                and not parsed["title"]
                and not parsed["pics"]
            ):
                yield event.plain_result("B站动态解析失败：接口未返回内容")
                return

            lines = [f"{identify_prefix}哔哩哔哩动态 - {parsed['author'] or '未知UP主'}"]
            if parsed["title"]:
                lines.append(parsed["title"])
            if parsed["text"]:
                lines.append(truncate_str(parsed["text"], 1000))
            msg = strip_route_links("\n".join(lines))

            raw_pics = parsed["pics"][:9]
            comps = []
            if raw_pics:
                results = await asyncio.gather(
                    *(
                        local_image(u, referer="https://www.bilibili.com/", prefix="bili_dyn")
                        for u in raw_pics
                    )
                )
                comps = [c for c in results if c is not None]
                failed = len(raw_pics) - len(comps)
                if failed:
                    logger.warning(f"[R插件] B站动态有 {failed}/{len(raw_pics)} 张图片下载失败")

            if len(comps) <= 1:
                plain_text = f"{msg}\n" if comps else msg
                yield event.chain_result([Comp.Plain(plain_text), *comps])
            else:
                yield event.plain_result(msg)
                for r in image_send_results(event, comps):
                    yield r
            return
        except Exception as e:
            yield event.plain_result(strip_route_links(f"B站动态解析失败: {e}"))
            return
    # ================== 直播间解析 ==================
    if "live.bilibili.com" in url:
        sessdata = getattr(credential, "sessdata", "") or ""
        async for result in _process_bili_live(
            event,
            url,
            cookie=f"SESSDATA={sessdata}" if sessdata else "",
            identify_prefix=identify_prefix,
            display_cover=display_cover,
            stream_duration=live_duration,
            stream_compat=live_compat,
            video_size_limit_mb=video_size_limit_mb,
            resolution=resolution,
        ):
            yield result
        return

    # ================== 专栏解析 ==================
    if "/read/cv" in url:
        try:
            cv_match = re.search(r"cv(\d+)", url)
            if not cv_match:
                yield event.plain_result("无法识别专栏ID。")
                return
            read_id = cv_match.group(1)
            ar = article.Article(int(read_id), credential=credential)
            # article.get_content() might not be available, using get_info() instead
            content = await ar.get_info()
            title = content.get("title", "未知标题")

            yield event.plain_result(f"识别：哔哩哔哩专栏《{title}》")
            return
        except Exception as e:
            yield event.plain_result(f"B站专栏解析失败: {e}")
            return

    # ================== 收藏夹解析 (需要SESSDATA) ==================
    if "favlist" in url and credential:
        try:
            fid_match = re.search(r"fid=(\d+)", url)
            if not fid_match:
                yield event.plain_result("无法识别收藏夹ID。")
                return
            fav_id = fid_match.group(1)

            yield event.plain_result(
                f"识别到B站收藏夹ID: {fav_id}，但需要实现获取收藏夹内容的功能。"
            )
            return
        except Exception as e:
            yield event.plain_result(f"B站收藏夹解析失败: {e} (可能需要登录凭据)")
            return

    # ================== 视频解析 ==================
    # 确保URL是有效的视频链接
    if "video/av" not in url and "video/BV" not in url:
        # 如果前面的逻辑都没匹配上，并且不是视频链接，则放弃
        search_res = re.search(url_reg, url)
        if search_res:
            yield event.plain_result(f"已识别链接，但暂不支持解析此类型：{search_res.group(0)}")
        return
    # 获取视频信息
    video_id_match = re.search(r"video\/([^\?\/ ]+)", url)
    if not video_id_match:
        yield event.plain_result("无法从链接中提取有效的视频ID。")
        return
    video_id = video_id_match.group(1)

    v = video.Video(video_id, credential=credential)
    try:
        video_info = await v.get_info()
    except Exception as exc:  # noqa: BLE001
        # 路由误命中（伪 BV 号）时接口会直接抛，别让异常冒到消息管线
        logger.warning(f"[R插件][B站] 获取视频信息失败: {exc}")
        yield event.plain_result("未识别到有效的 B 站视频（链接可能失效或不是视频）")
        return

    if video_info is None:
        yield event.plain_result("识别：B站，出错，无法获取数据！")
        return

    try:
        video_title, video_cover, video_desc, video_duration = (
            video_info["title"],
            video_info["pic"],
            video_info["desc"],
            video_info["duration"],
        )
    except (KeyError, TypeError):
        yield event.plain_result("未识别到有效的 B 站视频（链接可能失效或不是视频）")
        return
    # 校准 分p 的情况
    page_num = 0
    if "pages" in video_info:
        # 解析URL
        parsed_url = urlparse(url)
        # 检查是否有查询字符串
        if parsed_url.query:
            # 解析查询字符串中的参数
            query_params = parse_qs(parsed_url.query)
            # 获取指定参数的值，如果参数不存在，则返回None
            page_num = int(query_params.get("p", [1])[0]) - 1
        else:
            page_num = 0
        if "duration" in video_info["pages"][page_num]:
            video_duration = video_info["pages"][page_num].get(
                "duration", video_info.get("duration")
            )
        else:
            # 如果索引超出范围，使用 video_info['duration'] 或者其他默认值
            video_duration = video_info.get("duration", 0)
    # 删除特殊字符
    video_title = delete_boring_characters(video_title)
    # 按开关拼装信息：封面 / 统计 / 简介 / 在线人数
    info_lines = [f"识别：B站，{video_title}"]
    if display_info:
        stats_line = extra_bili_info(video_info)
        if stats_line:
            info_lines.append(stats_line.rstrip(" |"))
    if display_intro and video_desc:
        intro = video_desc
        if intro_len_limit and intro_len_limit > 0 and len(intro) > intro_len_limit:
            intro = intro[:intro_len_limit] + "…"
        info_lines.append(f"📝 简介：{intro}")
    if display_online:
        try:
            online = await v.get_online()
            info_lines.append(
                f"🏄‍♂️ 总共 {online['total']} 人在观看，{online['count']} 人在网页端观看"
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[R插件][B站] 在线人数获取失败: {exc}")

    # 封面先下到本地：hdslb 有时也挑 Referer，而且一张图挂掉会把整条消息链丢掉（正文也没了）
    prefix_comps = []
    if display_cover:
        cover_comp = await local_image(
            video_cover, referer="https://www.bilibili.com/", prefix="bili_cover"
        )
        if cover_comp is not None:
            prefix_comps.append(cover_comp)

    info_text = "\n".join(info_lines)
    is_preview = False
    preview_seconds = 0
    if video_duration <= video_duration_maximum:
        yield event.chain_result(prefix_comps + [Comp.Plain(info_text)])
    else:
        notice = limit_notice(video_duration, video_duration_maximum)
        if preview_minutes and preview_minutes > 0:
            is_preview = True
            preview_seconds = int(preview_minutes) * 60
            if video_duration:
                preview_seconds = min(preview_seconds, int(video_duration))
            yield event.chain_result(
                prefix_comps
                + [Comp.Plain(f"{info_text}{notice}\n已为您截取前 {preview_minutes} 分钟作为预览：")]
            )
        else:
            yield event.chain_result(prefix_comps + [Comp.Plain(f"{info_text}{notice}")])
            # 超时长不下载：省带宽，也避免把大文件塞进消息通道
            return

    # ==================== 下载：预览截取 / BBDown / 原生 ====================
    download_root = cache_dir("bilibili_cache")
    os.makedirs(download_root, exist_ok=True)
    merged = (
        os.path.join(download_root, f"{video_id}_p{page_num}_preview_{preview_minutes}m.mp4")
        if is_preview
        else os.path.join(download_root, f"{video_id}.mp4")
    )
    sessdata = getattr(credential, "sessdata", "") or ""
    source = ""

    if is_preview:
        tmp_video = os.path.join(download_root, f"{video_id}_p{page_num}_preview-video.m4s")
        tmp_audio = os.path.join(download_root, f"{video_id}_p{page_num}_preview-audio.m4s")
        try:
            download_url_data = await v.get_download_url(page_index=page_num)
            v_stream, a_stream = _pick_stream_dicts(download_url_data, resolution, video_codec)
            if v_stream:
                if a_stream:
                    await asyncio.gather(
                        _download_dash_preview_stream(v_stream, tmp_video, preview_seconds),
                        _download_dash_preview_stream(a_stream, tmp_audio, preview_seconds),
                    )
                else:
                    await _download_dash_preview_stream(v_stream, tmp_video, preview_seconds)
                muxed = await clip_merge_video_audio(
                    tmp_video,
                    tmp_audio if a_stream else None,
                    merged,
                    preview_seconds,
                )
                if not muxed:
                    raise RuntimeError("ffmpeg 合并预览片段失败")
                source = f"预览截取({preview_minutes}分钟)"
            else:
                streams = VideoDownloadURLDataDetecter(download_url_data).detect_best_streams()
                fallback_url = streams[0].url if streams else ""
                if not fallback_url:
                    raise RuntimeError("未找到可用的视频流")
                muxed = await clip_stream_url_to_mp4(
                    fallback_url,
                    merged,
                    preview_seconds,
                    headers=BILIBILI_HEADER,
                )
                if not muxed:
                    raise RuntimeError("直链视频不支持分段预览截取")
                source = f"预览截取-直链({preview_minutes}分钟)"
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[R插件][B站] 预览截取失败: {exc}")
            delete_file(merged)
            yield event.plain_result(strip_route_links(f"B站预览视频截取失败：{exc}"))
            return
        finally:
            remove_files([tmp_video, tmp_audio])
    else:
        if use_bbdown:
            bbdown_bin = _resolve_bbdown(bbdown_path)
            if not bbdown_bin:
                yield event.plain_result(
                    "开启 BBDown 但没找到可执行文件，已回退默认下载方式（可在配置 BBDOWN_PATH 里指定绝对路径）"
                )
            else:
                try:
                    merged = await run_bbdown(
                        bbdown_bin,
                        f"https://www.bilibili.com/video/{video_id}",
                        page_num + 1,
                        download_root,
                        video_id,
                        resolution=resolution,
                        video_codec=video_codec,
                        sessdata=sessdata,
                        cdn=cdn,
                        use_aria2=bbdown_aria2c,
                    )
                    source = "BBDown"
                except Exception as exc:  # noqa: BLE001
                    logger.error(f"[R插件][B站] BBDown 下载失败: {exc}")
                    yield event.plain_result(f"BBDown 下载失败，回退默认下载方式：{exc}")

        if not source:
            try:
                download_url_data = await v.get_download_url(page_index=page_num)
                video_url, audio_url = _pick_streams(download_url_data, resolution, video_codec)
                if not video_url:
                    streams = VideoDownloadURLDataDetecter(download_url_data).detect_best_streams()
                    video_url = streams[0].url
                    audio_url = streams[1].url if len(streams) > 1 else None
            except Exception as exc:  # noqa: BLE001
                yield event.plain_result(f"B站获取下载地址失败：{exc}")
                return

            tmp_video = os.path.join(download_root, f"{video_id}-video.m4s")
            tmp_audio = os.path.join(download_root, f"{video_id}-audio.m4s")
            try:
                if audio_url:
                    await asyncio.gather(
                        download_b_file(video_url, tmp_video, logger.debug),
                        download_b_file(audio_url, tmp_audio, logger.debug),
                    )
                    await merge_file_to_mp4(tmp_video, tmp_audio, merged)
                else:
                    await download_b_file(video_url, merged, logger.debug)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[R插件][B站] 下载或合并失败: {exc}")
                yield event.plain_result(strip_route_links(f"B站视频下载失败：{exc}"))
                return
            finally:
                remove_files([tmp_video, tmp_audio])
            source = "原生"

    # 发送：NapCat 在容器里看不到宿主机路径，file:// 会 ENOENT，这里转 base64
    logger.info(f"[R插件][B站] 下载方式：{source}，文件：{merged}")
    send_name = f"{video_id}_preview.mp4" if is_preview else f"{video_id}.mp4"
    components = await video_components(
        merged,
        send_name,
        video_size_limit_mb,
        event=event,
        ignore_size_limit=is_preview,
    )
    if components:
        yield event.chain_result(components)
    else:
        if is_preview:
            yield event.plain_result("预览视频已截取但无法发送：可能超过平台硬限或读取失败。")
        else:
            limit = effective_video_limit_mb(event, video_size_limit_mb)
            yield event.plain_result(
                f"视频已下载但无法发送：可能超过大小上限 {limit}MB，或读取失败。"
                if limit > 0
                else "视频已下载但无法发送：文件读取失败。"
            )
    release_video(merged)

    # AI 总结
    if credential:
        try:
            cid = video_info["pages"][page_num]["cid"]
            ai_conclusion = await v.get_ai_conclusion(cid=cid)
            if ai_conclusion and ai_conclusion.get("summary"):
                summary_text = f"【Bilibili AI 总结】\n{ai_conclusion['summary']}"
                yield event.plain_result(summary_text)
        except Exception as e:
            # 获取AI总结失败，静默处理
            pass
