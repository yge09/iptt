"""异步双栈 (IPv4/IPv6) 真实流深度测速器与综合质量评分引擎."""

import asyncio
import re
import shutil
import socket
import ssl
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from app.core.bitstream import ffprobe_stream, format_resolution_label, inspect_media_bytes

_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE

_STREAM_INF_RES_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)", re.IGNORECASE)
_STREAM_INF_BW_RE = re.compile(r"BANDWIDTH=(\d+)", re.IGNORECASE)
_STREAM_INF_FPS_RE = re.compile(r"FRAME-RATE=([0-9.]+)", re.IGNORECASE)
_STREAM_INF_CODECS_RE = re.compile(r'CODECS="([^"]+)"', re.IGNORECASE)
_EXT_MAP_URI_RE = re.compile(r'URI="([^"]+)"', re.IGNORECASE)
_EXTINF_DUR_RE = re.compile(r"#EXTINF:([0-9.]+)", re.IGNORECASE)


def _select_socket_family(ip_preference: str) -> int:
    if ip_preference == "ipv6_only":
        return socket.AF_INET6
    if ip_preference == "ipv4_only":
        return socket.AF_INET
    return socket.AF_UNSPEC


async def _resolve_preferred_addr(
    host: str, port: int, ip_preference: str
) -> Tuple[int, str, str]:
    """解析目标主机并返回符合双栈偏好的 (family, ip_addr, resolved_ip_version)."""
    loop = asyncio.get_running_loop()
    fam_filter = _select_socket_family(ip_preference)
    infos = await loop.getaddrinfo(host, port, family=fam_filter, type=socket.SOCK_STREAM)
    if not infos:
        raise OSError("DNS 解析无可用地址")

    has_v6 = any(info[0] == socket.AF_INET6 for info in infos)
    has_v4 = any(info[0] == socket.AF_INET for info in infos)

    chosen = infos[0]
    if ip_preference in ("ipv6_first", "ipv6_only") and has_v6:
        chosen = next(i for i in infos if i[0] == socket.AF_INET6)
    elif ip_preference in ("ipv4_first", "ipv4_only") and has_v4:
        chosen = next(i for i in infos if i[0] == socket.AF_INET)

    family = chosen[0]
    ip_addr = chosen[4][0]
    ver = "ipv6" if family == socket.AF_INET6 else "ipv4"
    return family, ip_addr, ver


async def _http_fetch_bytes(
    url: str,
    max_bytes: int,
    timeout: float,
    ip_preference: str = "auto",
    max_redirects: int = 5,
) -> Dict[str, Any]:
    """使用原生 asyncio 套接字发起 HTTP/HTTPS 请求，精确测量首包延迟与分片吞吐速率."""
    current_url = url
    resolved_ver = ""
    first_latency_ms = 0

    for _hop in range(max_redirects + 1):
        parsed = urlparse(current_url)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https"):
            return {"ok": False, "error": f"不支持 HTTP 探测协议: {scheme}"}

        host = parsed.hostname
        if not host:
            return {"ok": False, "error": "URL 缺少有效主机名"}
        port = parsed.port or (443 if scheme == "https" else 80)
        path_q = parsed.path or "/"
        if parsed.query:
            path_q += "?" + parsed.query

        t0 = time.perf_counter()
        writer = None
        try:
            family, ip_addr, ver = await asyncio.wait_for(
                _resolve_preferred_addr(host, port, ip_preference), timeout=timeout
            )
            resolved_ver = ver

            conn_coro = asyncio.open_connection(
                host=ip_addr,
                port=port,
                ssl=_SSL_CTX if scheme == "https" else None,
                server_hostname=host if scheme == "https" else None,
                family=family,
            )
            reader, writer = await asyncio.wait_for(conn_coro, timeout=timeout)

            host_hdr = f"[{host}]" if ":" in host and not host.startswith("[") else host
            if (scheme == "http" and port != 80) or (scheme == "https" and port != 443):
                host_hdr = f"{host_hdr}:{port}"

            req_lines = (
                f"GET {path_q} HTTP/1.1\r\n"
                f"Host: {host_hdr}\r\n"
                f"User-Agent: Lavf/60.16.100 (IPTV-Hub Prober)\r\n"
                f"Accept: */*\r\n"
                f"Connection: close\r\n\r\n"
            )
            writer.write(req_lines.encode("utf-8", errors="ignore"))
            await asyncio.wait_for(writer.drain(), timeout=timeout)

            status_line_raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if not status_line_raw:
                return {"ok": False, "error": "服务器空响应关闭连接", "resolved_ip_version": resolved_ver}

            if first_latency_ms == 0:
                first_latency_ms = max(1, int((time.perf_counter() - t0) * 1000))

            status_line = status_line_raw.decode("iso-8859-1", errors="ignore").strip()
            parts = status_line.split(" ", 2)
            status_code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0

            headers: Dict[str, str] = {}
            while True:
                hline = await asyncio.wait_for(reader.readline(), timeout=timeout)
                if not hline or hline in (b"\r\n", b"\n"):
                    break
                h_str = hline.decode("iso-8859-1", errors="ignore").strip()
                if ":" in h_str:
                    hk, hv = h_str.split(":", 1)
                    headers[hk.strip().lower()] = hv.strip()

            if status_code in (301, 302, 303, 307, 308):
                loc = headers.get("location", "")
                writer.close()
                if not loc:
                    return {"ok": False, "error": f"HTTP {status_code} 缺少重定向目标"}
                current_url = urljoin(current_url, loc)
                continue

            if status_code < 200 or status_code >= 300:
                return {
                    "ok": False,
                    "error": f"HTTP {status_code}",
                    "latency_ms": first_latency_ms,
                    "resolved_ip_version": resolved_ver,
                }

            # 读取响应体（支持 Transfer-Encoding: chunked 与定长/流式读取）
            is_chunked = "chunked" in headers.get("transfer-encoding", "").lower()
            dl_start = time.perf_counter()
            buf = bytearray()
            deadline = dl_start + timeout

            if is_chunked:
                while len(buf) < max_bytes:
                    rem = deadline - time.perf_counter()
                    if rem <= 0:
                        break
                    sz_line = await asyncio.wait_for(reader.readline(), timeout=rem)
                    if not sz_line:
                        break
                    sz_hex = sz_line.decode("ascii", errors="ignore").split(";", 1)[0].strip()
                    if not sz_hex:
                        continue
                    chunk_sz = int(sz_hex, 16)
                    if chunk_sz == 0:
                        break
                    to_read = min(chunk_sz, max_bytes - len(buf))
                    rem = max(0.2, deadline - time.perf_counter())
                    chunk_data = await asyncio.wait_for(reader.readexactly(to_read), timeout=rem)
                    buf.extend(chunk_data)
                    if to_read < chunk_sz:
                        break
                    # 读取 chunk 尾部 CRLF
                    await asyncio.wait_for(reader.readline(), timeout=1.0)
            else:
                while len(buf) < max_bytes:
                    rem = deadline - time.perf_counter()
                    if rem <= 0:
                        break
                    chunk = await asyncio.wait_for(
                        reader.read(min(32768, max_bytes - len(buf))), timeout=rem
                    )
                    if not chunk:
                        break
                    buf.extend(chunk)

            dl_elapsed = max(0.02, time.perf_counter() - dl_start)
            return {
                "ok": True,
                "final_url": current_url,
                "headers": headers,
                "body": bytes(buf),
                "latency_ms": first_latency_ms,
                "dl_elapsed": dl_elapsed,
                "resolved_ip_version": resolved_ver,
            }
        except asyncio.TimeoutError:
            if writer and "buf" in locals() and len(buf) >= 32768:
                dl_elapsed = max(0.05, time.perf_counter() - dl_start)
                return {
                    "ok": True,
                    "final_url": current_url,
                    "headers": headers if "headers" in locals() else {},
                    "body": bytes(buf),
                    "latency_ms": first_latency_ms or int(timeout * 1000),
                    "dl_elapsed": dl_elapsed,
                    "resolved_ip_version": resolved_ver,
                }
            return {
                "ok": False,
                "error": "连接或拉流超时",
                "latency_ms": first_latency_ms,
                "resolved_ip_version": resolved_ver,
            }
        except Exception as exc:
            err_msg = str(exc) or exc.__class__.__name__
            return {
                "ok": False,
                "error": err_msg[:80],
                "latency_ms": first_latency_ms,
                "resolved_ip_version": resolved_ver,
            }
        finally:
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass

    return {"ok": False, "error": "重定向次数过多"}


def _parse_hls_playlist(text: str, base_url: str) -> Dict[str, Any]:
    """解析 HLS Master 或 Media 播放列表，提取声明分辨率、首个分片地址及静态挂机特征."""
    lines = [ln.strip() for ln in text.replace("\r\n", "\n").split("\n") if ln.strip()]
    if not lines or not any(ln.upper().startswith("#EXTM3U") for ln in lines[:5]):
        return {"is_hls": False}

    # 检查是否为 Master Playlist (#EXT-X-STREAM-INF)
    variants: List[Dict[str, Any]] = []
    for idx, ln in enumerate(lines):
        if ln.upper().startswith("#EXT-X-STREAM-INF:"):
            w = h = bw = 0
            fps = 0.0
            codec = ""
            m_res = _STREAM_INF_RES_RE.search(ln)
            if m_res:
                w, h = int(m_res.group(1)), int(m_res.group(2))
            m_bw = _STREAM_INF_BW_RE.search(ln)
            if m_bw:
                bw = int(m_bw.group(1))
            m_fps = _STREAM_INF_FPS_RE.search(ln)
            if m_fps:
                fps = float(m_fps.group(1))
            m_cod = _STREAM_INF_CODECS_RE.search(ln)
            if m_cod:
                c_str = m_cod.group(1).lower()
                if "hvc1" in c_str or "hev1" in c_str:
                    codec = "HEVC"
                elif "avc1" in c_str:
                    codec = "H.264"
            # 寻找下一条非注释 URI
            for nxt in lines[idx + 1 : idx + 5]:
                if not nxt.startswith("#"):
                    variants.append(
                        {
                            "url": urljoin(base_url, nxt),
                            "width": w,
                            "height": h,
                            "bandwidth": bw,
                            "fps": fps,
                            "codec": codec,
                        }
                    )
                    break

    if variants:
        variants.sort(key=lambda v: (v["height"], v["bandwidth"]), reverse=True)
        return {"is_hls": True, "type": "master", "best_variant": variants[0]}

    # Media Playlist: 提取初始化段 (#EXT-X-MAP) 与首个媒体分片
    init_map_url = ""
    segments: List[str] = []
    total_duration = 0.0
    has_endlist = False

    for ln in lines:
        up = ln.upper()
        if up.startswith("#EXT-X-MAP:"):
            m_uri = _EXT_MAP_URI_RE.search(ln)
            if m_uri:
                init_map_url = urljoin(base_url, m_uri.group(1))
        elif up.startswith("#EXTINF:"):
            m_dur = _EXTINF_DUR_RE.match(ln)
            if m_dur:
                try:
                    total_duration += float(m_dur.group(1))
                except ValueError:
                    pass
        elif up.startswith("#EXT-X-ENDLIST"):
            has_endlist = True
        elif not ln.startswith("#"):
            segments.append(urljoin(base_url, ln))

    is_static_loop = has_endlist and (len(segments) <= 6 or (0 < total_duration < 65.0))
    return {
        "is_hls": True,
        "type": "media",
        "init_map_url": init_map_url,
        "segments": segments,
        "is_static_loop": is_static_loop,
    }


def compute_quality_score(
    status: str,
    resolved_ip: str,
    literal_ip: str,
    width: int,
    height: int,
    speed_kbps: float,
    latency_ms: int,
    source_priority: int = 80,
    ip_preference: str = "ipv6_first",
) -> float:
    """多维度综合评分 (0 ~ 150)，用于自动优选最佳直播源线路."""
    if status != "online":
        return 0.0

    score = 30.0
    eff_ip = resolved_ip or ("ipv6" if literal_ip == "ipv6" else "ipv4")

    if ip_preference == "ipv6_first" and eff_ip == "ipv6":
        score += 25.0
    elif ip_preference == "ipv4_first" and eff_ip == "ipv4":
        score += 25.0
    elif eff_ip == "ipv6":
        score += 8.0

    # 分辨率加分
    if height >= 2160:
        score += 36.0
    elif height >= 1080:
        score += 28.0
    elif height >= 720:
        score += 18.0
    elif height >= 540:
        score += 8.0

    # 下载速率加分 (封顶 28 分)
    score += min(28.0, speed_kbps / 60.0)

    # 低延迟加分 (封顶 20 分)
    if latency_ms > 0:
        score += max(0.0, 20.0 - (latency_ms / 150.0))

    # 订阅源基础权重微调
    score += min(12.0, source_priority / 12.0)
    return round(score, 2)


async def probe_single_stream(
    url: str,
    timeout: float = 6.5,
    sample_bytes: int = 327680,
    ip_preference: str = "ipv6_first",
    reject_static_loops: bool = True,
    source_priority: int = 80,
    literal_ip_version: str = "domain",
) -> Dict[str, Any]:
    """对单条直播源执行深度连通性、真实分片下载速率、防假源及分辨率探测."""
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()

    # 若是 rtsp/rtmp/rtp 协议且系统装有 ffprobe，使用线程池调用 ffprobe 检测
    if scheme in ("rtsp", "rtmp", "rtp", "udp"):
        if shutil.which("ffprobe"):
            t0 = time.perf_counter()
            loop = asyncio.get_running_loop()
            ff_info = await loop.run_in_executor(None, ffprobe_stream, url, timeout)
            lat = int((time.perf_counter() - t0) * 1000)
            if ff_info and ff_info.get("height", 0) > 0:
                w, h = int(ff_info["width"]), int(ff_info["height"])
                return {
                    "status": "online",
                    "latency_ms": lat,
                    "speed_kbps": 500.0,
                    "width": w,
                    "height": h,
                    "resolution": format_resolution_label(w, h),
                    "codec": str(ff_info.get("codec", "")),
                    "fps": float(ff_info.get("fps", 0.0)),
                    "resolved_ip_version": literal_ip_version if literal_ip_version in ("ipv4", "ipv6") else "ipv4",
                    "probe_method": "ffprobe",
                    "fail_reason": "",
                    "quality_score": compute_quality_score(
                        "online", "", literal_ip_version, w, h, 500.0, lat, source_priority, ip_preference
                    ),
                }
        return {
            "status": "offline",
            "latency_ms": 0,
            "speed_kbps": 0.0,
            "width": 0,
            "height": 0,
            "resolution": "",
            "codec": "",
            "fps": 0.0,
            "resolved_ip_version": "",
            "probe_method": "skip",
            "fail_reason": f"{scheme.upper()} 协议需内网代理或安装 FFprobe",
            "quality_score": 0.0,
        }

    # 第一步：请求入口 URL (若为 HLS 则读取播放列表，若为直连 TS/FLV 则直接采样)
    initial = await _http_fetch_bytes(
        url=url,
        max_bytes=min(sample_bytes, 196608),
        timeout=timeout,
        ip_preference=ip_preference,
    )
    if not initial.get("ok"):
        return {
            "status": "offline",
            "latency_ms": int(initial.get("latency_ms") or 0),
            "speed_kbps": 0.0,
            "width": 0,
            "height": 0,
            "resolution": "",
            "codec": "",
            "fps": 0.0,
            "resolved_ip_version": initial.get("resolved_ip_version", ""),
            "probe_method": "http",
            "fail_reason": str(initial.get("error") or "连接失败"),
            "quality_score": 0.0,
        }

    body: bytes = initial["body"]
    latency_ms: int = initial["latency_ms"]
    resolved_ver: str = initial.get("resolved_ip_version", "")
    final_url: str = initial["final_url"]
    ctype = initial.get("headers", {}).get("content-type", "").lower()

    # 判断返回体是否为 M3U8 文本
    head_text = body[:4096].decode("utf-8", errors="ignore").lstrip()
    looks_like_m3u8 = (
        head_text.upper().startswith("#EXTM3U")
        or "mpegurl" in ctype
        or final_url.split("?", 1)[0].lower().endswith(".m3u8")
    )

    decl_w = decl_h = 0
    decl_codec = ""
    decl_fps = 0.0

    if looks_like_m3u8 and head_text.upper().startswith("#EXTM3U"):
        full_text = body.decode("utf-8", errors="ignore")
        hls_info = _parse_hls_playlist(full_text, final_url)

        if hls_info.get("type") == "master":
            best = hls_info["best_variant"]
            decl_w = int(best.get("width") or 0)
            decl_h = int(best.get("height") or 0)
            decl_codec = str(best.get("codec") or "")
            decl_fps = float(best.get("fps") or 0.0)

            sub_resp = await _http_fetch_bytes(
                url=best["url"],
                max_bytes=131072,
                timeout=timeout,
                ip_preference=ip_preference,
            )
            if not sub_resp.get("ok"):
                return {
                    "status": "offline",
                    "latency_ms": latency_ms,
                    "speed_kbps": 0.0,
                    "width": 0,
                    "height": 0,
                    "resolution": "",
                    "codec": "",
                    "fps": 0.0,
                    "resolved_ip_version": resolved_ver,
                    "probe_method": "hls-master",
                    "fail_reason": f"子播放列表失败: {sub_resp.get('error')}",
                    "quality_score": 0.0,
                }
            hls_info = _parse_hls_playlist(
                sub_resp["body"].decode("utf-8", errors="ignore"), sub_resp["final_url"]
            )

        if hls_info.get("type") == "media":
            if reject_static_loops and hls_info.get("is_static_loop"):
                return {
                    "status": "loop",
                    "latency_ms": latency_ms,
                    "speed_kbps": 0.0,
                    "width": decl_w,
                    "height": decl_h,
                    "resolution": format_resolution_label(decl_w, decl_h),
                    "codec": decl_codec,
                    "fps": decl_fps,
                    "resolved_ip_version": resolved_ver,
                    "probe_method": "hls-anti-loop",
                    "fail_reason": "疑似静态挂机/版权提示循环片",
                    "quality_score": 0.0,
                }

            segments = hls_info.get("segments") or []
            if not segments:
                return {
                    "status": "offline",
                    "latency_ms": latency_ms,
                    "speed_kbps": 0.0,
                    "width": 0,
                    "height": 0,
                    "resolution": "",
                    "codec": "",
                    "fps": 0.0,
                    "resolved_ip_version": resolved_ver,
                    "probe_method": "hls-empty",
                    "fail_reason": "M3U8 列表无可用分片",
                    "quality_score": 0.0,
                }

            # 若为 fMP4 流且未声明分辨率，先拉取小体积 init_map 提取 SPS
            init_bytes = b""
            init_map_url = hls_info.get("init_map_url") or ""
            if init_map_url and decl_h == 0:
                init_resp = await _http_fetch_bytes(
                    url=init_map_url, max_bytes=16384, timeout=min(3.0, timeout), ip_preference=ip_preference
                )
                if init_resp.get("ok"):
                    init_bytes = init_resp["body"]

            # 下载真实媒体分片测速并检验视频帧数据
            seg_resp = await _http_fetch_bytes(
                url=segments[0],
                max_bytes=sample_bytes,
                timeout=timeout,
                ip_preference=ip_preference,
            )
            if not seg_resp.get("ok"):
                return {
                    "status": "offline",
                    "latency_ms": latency_ms,
                    "speed_kbps": 0.0,
                    "width": 0,
                    "height": 0,
                    "resolution": "",
                    "codec": "",
                    "fps": 0.0,
                    "resolved_ip_version": resolved_ver,
                    "probe_method": "hls-segment",
                    "fail_reason": f"媒体分片拉取失败: {seg_resp.get('error')}",
                    "quality_score": 0.0,
                }

            seg_body: bytes = seg_resp["body"]
            speed_kbps = round((len(seg_body) / 1024.0) / max(0.02, seg_resp["dl_elapsed"]), 1)
            inspect_res = inspect_media_bytes(init_bytes + seg_body if init_bytes else seg_body)
            if not inspect_res.get("valid_media"):
                return {
                    "status": "offline",
                    "latency_ms": latency_ms,
                    "speed_kbps": 0.0,
                    "width": 0,
                    "height": 0,
                    "resolution": "",
                    "codec": "",
                    "fps": 0.0,
                    "resolved_ip_version": resolved_ver,
                    "probe_method": "hls-verify",
                    "fail_reason": str(inspect_res.get("reason") or "无效媒体分片"),
                    "quality_score": 0.0,
                }

            w = int(inspect_res.get("width") or decl_w or 0)
            h = int(inspect_res.get("height") or decl_h or 0)
            codec = str(inspect_res.get("codec") or decl_codec or "")
            score = compute_quality_score(
                "online",
                resolved_ver,
                literal_ip_version,
                w,
                h,
                speed_kbps,
                latency_ms,
                source_priority,
                ip_preference,
            )
            return {
                "status": "online",
                "latency_ms": latency_ms,
                "speed_kbps": speed_kbps,
                "width": w,
                "height": h,
                "resolution": format_resolution_label(w, h),
                "codec": codec,
                "fps": decl_fps,
                "resolved_ip_version": resolved_ver,
                "probe_method": "bitstream" if inspect_res.get("height") else "hls-manifest",
                "fail_reason": "",
                "quality_score": score,
            }

    # 非 M3U8 直连流 (HTTP-TS / HTTP-FLV 等): 直接校验并解析采样字节
    inspect_res = inspect_media_bytes(body)
    if not inspect_res.get("valid_media"):
        return {
            "status": "offline",
            "latency_ms": latency_ms,
            "speed_kbps": 0.0,
            "width": 0,
            "height": 0,
            "resolution": "",
            "codec": "",
            "fps": 0.0,
            "resolved_ip_version": resolved_ver,
            "probe_method": "direct-verify",
            "fail_reason": str(inspect_res.get("reason") or "非有效视频数据"),
            "quality_score": 0.0,
        }

    speed_kbps = round((len(body) / 1024.0) / max(0.02, initial["dl_elapsed"]), 1)
    w = int(inspect_res.get("width") or 0)
    h = int(inspect_res.get("height") or 0)
    codec = str(inspect_res.get("codec") or "")
    score = compute_quality_score(
        "online",
        resolved_ver,
        literal_ip_version,
        w,
        h,
        speed_kbps,
        latency_ms,
        source_priority,
        ip_preference,
    )
    return {
        "status": "online",
        "latency_ms": latency_ms,
        "speed_kbps": speed_kbps,
        "width": w,
        "height": h,
        "resolution": format_resolution_label(w, h),
        "codec": codec,
        "fps": 0.0,
        "resolved_ip_version": resolved_ver,
        "probe_method": "direct-bitstream",
        "fail_reason": "",
        "quality_score": score,
    }
