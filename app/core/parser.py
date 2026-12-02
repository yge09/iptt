"""M3U / M3U8 与国内 TXT (#genre#) 双格式直播源解析器及协议/双栈特征识别."""

import hashlib
import ipaddress
import re
from typing import Dict, List
from urllib.parse import urlparse

_ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)\s*=\s*"([^"]*)"')
_SCHEME_RE = re.compile(r"^(https?|rtmp|rtsp|rtp|udp|mms)://", re.IGNORECASE)


def clean_stream_url(raw_url: str) -> str:
    """清理直播源 URL 中常见的尾部注释标签（如 $高清、$IPV6电信）与空白符."""
    u = raw_url.strip()
    if not u:
        return ""
    # 国内 TVBox 源常在 URL 末尾附加 $线路说明
    if "$" in u:
        u = u.split("$", 1)[0].strip()
    return u


def detect_ip_version(url: str) -> str:
    """识别 URL 字面地址类型: ipv6 | ipv4 | domain."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        if not host:
            return "domain"
        ip_obj = ipaddress.ip_address(host)
        return "ipv6" if ip_obj.version == 6 else "ipv4"
    except ValueError:
        low = url.lower()
        if "ipv6" in low or "//v6." in low or ".ipv6." in low:
            return "ipv6"
        return "domain"


def detect_protocol(url: str) -> str:
    low = url.lower()
    if low.startswith(("rtp://", "udp://")) or "/rtp/" in low or "/udp/" in low:
        return "rtp"
    if low.startswith("rtsp://"):
        return "rtsp"
    if low.startswith("rtmp://"):
        return "rtmp"
    path = low.split("?", 1)[0]
    if path.endswith(".m3u8") or ".m3u8" in low:
        return "hls"
    if path.endswith(".flv") or ".flv" in low:
        return "flv"
    if path.endswith(".ts"):
        return "http-ts"
    return "hls"


def make_url_hash(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()


def parse_playlist(text: str) -> List[Dict[str, str]]:
    """自动识别并解析 M3U 或 TXT 直播源文本，返回原始频道流字典列表."""
    if not text:
        return []

    lines = [ln.strip() for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    # 判断是否为 M3U 格式
    is_m3u = any(ln.upper().startswith("#EXTM3U") or ln.upper().startswith("#EXTINF:") for ln in lines[:50])

    results: List[Dict[str, str]] = []
    if is_m3u:
        pending_meta: Dict[str, str] = {}
        for ln in lines:
            if not ln:
                continue
            if ln.upper().startswith("#EXTINF:"):
                attrs = {k.lower(): v.strip() for k, v in _ATTR_RE.findall(ln)}
                # 提取最后一个逗号后的显示名称（避开引号内的逗号）
                quote_stripped = _ATTR_RE.sub("", ln)
                raw_title = quote_stripped.split(",", 1)[1].strip() if "," in quote_stripped else ""
                pending_meta = {
                    "raw_name": raw_title or attrs.get("tvg-name", "未命名频道"),
                    "raw_group": attrs.get("group-title", ""),
                    "tvg_id": attrs.get("tvg-id", ""),
                    "tvg_name": attrs.get("tvg-name", ""),
                    "logo_url": attrs.get("tvg-logo", ""),
                }
            elif ln.startswith("#"):
                continue
            elif _SCHEME_RE.match(ln):
                # 支持单行通过 # 串联多个备选流
                segments = [s for s in ln.split("#") if _SCHEME_RE.match(s.strip())] or [ln]
                for seg in segments:
                    clean_u = clean_stream_url(seg)
                    if not clean_u or not _SCHEME_RE.match(clean_u):
                        continue
                    meta = pending_meta or {
                        "raw_name": "未命名频道",
                        "raw_group": "",
                        "tvg_id": "",
                        "tvg_name": "",
                        "logo_url": "",
                    }
                    results.append(
                        {
                            "raw_name": meta["raw_name"],
                            "raw_group": meta["raw_group"],
                            "tvg_id": meta["tvg_id"],
                            "tvg_name": meta["tvg_name"],
                            "logo_url": meta["logo_url"],
                            "url": clean_u,
                            "url_hash": make_url_hash(clean_u),
                            "ip_version": detect_ip_version(clean_u),
                            "protocol": detect_protocol(clean_u),
                        }
                    )
                pending_meta = {}
        return results

    # 解析 TXT 格式 (支持「分组,#genre#」与「频道名,url1#url2」)
    current_group = ""
    for ln in lines:
        if not ln or ln.startswith("#") or ln.startswith("//"):
            continue
        if ",#genre#" in ln.lower():
            current_group = ln.split(",", 1)[0].strip()
            continue
        if "," in ln:
            name_part, url_part = ln.split(",", 1)
            raw_name = name_part.strip()
            if not raw_name:
                continue
            for seg in url_part.split("#"):
                clean_u = clean_stream_url(seg)
                if not clean_u or not _SCHEME_RE.match(clean_u):
                    continue
                results.append(
                    {
                        "raw_name": raw_name,
                        "raw_group": current_group,
                        "tvg_id": "",
                        "tvg_name": "",
                        "logo_url": "",
                        "url": clean_u,
                        "url_hash": make_url_hash(clean_u),
                        "ip_version": detect_ip_version(clean_u),
                        "protocol": detect_protocol(clean_u),
                    }
                )
    return results
