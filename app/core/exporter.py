"""M3U / TXT 播放列表优选聚合与静态/动态订阅导出引擎（支持咪咕 VIP 部分采用与主备角色融合）."""

import os
import socket
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote

from app.config import OUTPUT_DIR
from app.core.migu import MIGU_INTERNAL_PREFIX
from app.core.prober import compute_quality_score
from app.db import _db_lock, get_conn, get_settings


def _detect_default_base_url() -> str:
    port = int(os.environ.get("IPTV_PORT", "16888"))
    lan_ip = "127.0.0.1"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.3)
        s.connect(("223.5.5.5", 80))
        lan_ip = s.getsockname()[0]
        s.close()
    except Exception:
        pass
    return f"http://{lan_ip}:{port}"


def _effective_ip(row: Dict[str, Any]) -> str:
    res_ip = row.get("resolved_ip_version") or ""
    if res_ip in ("ipv4", "ipv6"):
        return res_ip
    lit_ip = row.get("ip_version") or ""
    if lit_ip in ("ipv4", "ipv6"):
        return lit_ip
    return "ipv4"


def _is_migu_stream(row: Dict[str, Any]) -> bool:
    return row.get("protocol") == "migu-vip" or str(row.get("probe_method") or "").startswith("migu")


def expand_export_url(raw_url: str, base_url: str, sub_token: str = "") -> str:
    """将内部 migu://<pID> 虚拟标识动态展开为当前请求主机可访问的实时流地址."""
    if raw_url.startswith(MIGU_INTERNAL_PREFIX):
        pid = raw_url[len(MIGU_INTERNAL_PREFIX) :].strip()
        host_root = (base_url or _detect_default_base_url()).rstrip("/")
        tk = f"?token={quote(sub_token)}" if sub_token else ""
        return f"{host_root}/migu/live/{pid}.m3u8{tk}"
    return raw_url


def select_preferred_channels(
    ip_preference: Optional[str] = None,
    groups_filter: Optional[List[str]] = None,
    min_height: Optional[int] = None,
    max_lines: Optional[int] = None,
    migu_role_override: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """根据当前系统策略、双栈偏好与咪咕融合角色，筛选并排序每个标准频道的最佳多条线路."""
    settings = get_settings()
    ip_pref = ip_preference or settings.get("ip_preference", "ipv6_first")
    req_height = min_height if min_height is not None else int(settings.get("min_height") or 0)
    max_lat = int(settings.get("max_latency_ms") or 5000)
    min_spd = float(settings.get("min_speed_kbps") or 0)
    limit_per_ch = max_lines if max_lines is not None else int(settings.get("max_lines_per_channel") or 4)
    strict_tested = settings.get("strict_tested_only", "false").lower() == "true"
    std_only = settings.get("standard_channels_only", "false").lower() == "true"
    migu_enabled = settings.get("migu_enabled", "false").lower() == "true"
    migu_role = migu_role_override or settings.get("migu_role", "vip_primary")

    group_order_list = [
        g.strip() for g in settings.get("group_order", "").split(",") if g.strip()
    ]
    group_rank_map = {g: idx for idx, g in enumerate(group_order_list)}

    with _db_lock:
        conn = get_conn()
        try:
            rows = conn.execute(
                """
                SELECT st.*, s.priority AS source_priority, s.name AS source_name
                FROM streams st
                JOIN sources s ON st.source_id = s.id
                WHERE s.enabled = 1 AND st.disabled = 0
                """
            ).fetchall()
        finally:
            conn.close()

    grouped: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        d = dict(r)
        is_migu = _is_migu_stream(d)
        if is_migu and not migu_enabled:
            continue

        status = d["status"]
        pinned = int(d.get("pinned") or 0)

        if not pinned and not is_migu:
            if status in ("offline", "loop"):
                continue
            if strict_tested and status != "online":
                continue
            if std_only and int(d.get("sort_order") or 9999) >= 9000:
                continue
            if status == "online":
                if max_lat > 0 and d["latency_ms"] > max_lat:
                    continue
                if min_spd > 0 and d["speed_kbps"] > 0 and d["speed_kbps"] < min_spd:
                    continue
                if req_height > 0 and d["height"] > 0 and d["height"] < req_height:
                    continue

        eff_ip = _effective_ip(d)
        if ip_pref == "ipv6_only":
            if is_migu or (eff_ip != "ipv6" and d.get("ip_version") != "ipv6"):
                continue
        elif ip_pref == "ipv4_only":
            if eff_ip == "ipv6" or d.get("ip_version") == "ipv6":
                continue

        cat = d["category"]
        if groups_filter and cat not in groups_filter:
            continue

        dyn_score = (
            compute_quality_score(
                status=status,
                resolved_ip=d.get("resolved_ip_version", ""),
                literal_ip=d.get("ip_version", ""),
                width=int(d.get("width") or 0),
                height=int(d.get("height") or 0),
                speed_kbps=float(d.get("speed_kbps") or 0.0),
                latency_ms=int(d.get("latency_ms") or 0),
                source_priority=int(d.get("source_priority") or 80),
                ip_preference=ip_pref,
            )
            if status == "online"
            else float(d.get("source_priority") or 50) * 0.15
        )
        d["_dyn_score"] = dyn_score
        d["_eff_ip"] = eff_ip
        d["_is_migu"] = is_migu

        ch_key = d["std_name"]
        if ch_key not in grouped:
            grouped[ch_key] = {
                "std_name": d["std_name"],
                "category": cat,
                "tvg_name": d["tvg_name"] or d["std_name"],
                "logo_url": d["logo_url"],
                "sort_order": int(d.get("sort_order") or 9999),
                "candidates": [],
            }
        else:
            if int(d.get("sort_order") or 9999) < grouped[ch_key]["sort_order"]:
                grouped[ch_key]["sort_order"] = int(d["sort_order"])
            if not grouped[ch_key]["logo_url"] and d["logo_url"]:
                grouped[ch_key]["logo_url"] = d["logo_url"]
        grouped[ch_key]["candidates"].append(d)

    channel_list: List[Dict[str, Any]] = []
    for ch in grouped.values():
        cands = ch["candidates"]

        def _line_sort_key(item: Dict[str, Any]) -> Tuple:
            is_online = 1 if item.get("status") == "online" else 0
            ip_bonus = 0
            if ip_pref == "ipv6_first" and item["_eff_ip"] == "ipv6":
                ip_bonus = 1
            elif ip_pref == "ipv4_first" and item["_eff_ip"] == "ipv4":
                ip_bonus = 1
            return (
                is_online,
                ip_bonus,
                item["_dyn_score"],
                int(item.get("height") or 0),
                float(item.get("speed_kbps") or 0.0),
                -int(item.get("latency_ms") or 9999),
            )

        # 去重并拆分为: 手动置顶 / 咪咕VIP / 公开候选
        seen_hashes: Set[str] = set()
        pinned_list: List[Dict[str, Any]] = []
        migu_list: List[Dict[str, Any]] = []
        pub_list: List[Dict[str, Any]] = []

        for c in sorted(cands, key=_line_sort_key, reverse=True):
            uh = c["url_hash"]
            if uh in seen_hashes:
                continue
            seen_hashes.add(uh)
            if c.get("pinned"):
                pinned_list.append(c)
            elif c.get("_is_migu"):
                migu_list.append(c)
            else:
                pub_list.append(c)

        pub_online = [p for p in pub_list if p.get("status") == "online"]
        pub_untested = [p for p in pub_list if p.get("status") != "online"]

        if migu_role == "fill_missing":
            # 仅当该频道没有任何公开测速在线源时，才注入咪咕 VIP 补盲
            if pub_online:
                merged = pinned_list + pub_online + pub_untested
            else:
                merged = pinned_list + migu_list + pub_untested
        elif migu_role == "vip_backup":
            # 公开在线最佳源排第 1（日常零账号消耗），咪咕 VIP 排第 2 作黄金兜底
            if pub_online:
                merged = pinned_list + pub_online[:1] + migu_list + pub_online[1:] + pub_untested
            else:
                merged = pinned_list + migu_list + pub_untested
        else:
            # vip_primary: 选中的频道由咪咕 VIP 排第 1 主力顺位，公开源作容灾备选
            merged = pinned_list + migu_list + pub_online + pub_untested

        if limit_per_ch > 0:
            merged = merged[:limit_per_ch]

        if merged:
            ch["lines"] = merged
            del ch["candidates"]
            channel_list.append(ch)

    channel_list.sort(
        key=lambda c: (
            group_rank_map.get(c["category"], 999),
            c["sort_order"],
            c["std_name"],
        )
    )
    return channel_list


def render_m3u(
    channels: List[Dict[str, Any]],
    epg_url: str = "",
    base_url: str = "",
    sub_token: str = "",
) -> str:
    header = f'#EXTM3U x-tvg-url="{epg_url}"' if epg_url else "#EXTM3U"
    out_lines = [header]
    for ch in channels:
        tvg_name = (ch.get("tvg_name") or ch["std_name"]).replace('"', "")
        logo = (ch.get("logo_url") or "").replace('"', "")
        group = (ch.get("category") or "其他频道").replace('"', "")
        display = ch["std_name"]
        for ln in ch["lines"]:
            out_lines.append(
                f'#EXTINF:-1 tvg-id="{tvg_name}" tvg-name="{tvg_name}" tvg-logo="{logo}" group-title="{group}",{display}'
            )
            out_lines.append(expand_export_url(ln["url"], base_url, sub_token))
    return "\n".join(out_lines) + "\n"


def render_txt(
    channels: List[Dict[str, Any]],
    base_url: str = "",
    sub_token: str = "",
) -> str:
    out_lines: List[str] = []
    current_cat = None
    for ch in channels:
        cat = ch.get("category") or "其他频道"
        if cat != current_cat:
            if current_cat is not None:
                out_lines.append("")
            out_lines.append(f"{cat},#genre#")
            current_cat = cat
        for ln in ch["lines"]:
            out_lines.append(f"{ch['std_name']},{expand_export_url(ln['url'], base_url, sub_token)}")
    return "\n".join(out_lines) + "\n"


def write_static_outputs(base_url: str = "") -> Dict[str, int]:
    """重新生成 output/ 目录下的全套静态订阅文件."""
    settings = get_settings()
    eff_base = (base_url or _detect_default_base_url()).rstrip("/")
    sub_token = (settings.get("sub_token") or "").strip()
    tk_suffix = f"?token={quote(sub_token)}" if sub_token else ""
    epg_header_url = f"{eff_base}/sub/epg.xml{tk_suffix}"

    default_channels = select_preferred_channels()
    ipv6_channels = select_preferred_channels(ip_preference="ipv6_only")
    ipv4_channels = select_preferred_channels(ip_preference="ipv4_only")

    (OUTPUT_DIR / "live.m3u").write_text(
        render_m3u(default_channels, epg_header_url, eff_base, sub_token), encoding="utf-8"
    )
    (OUTPUT_DIR / "live.txt").write_text(
        render_txt(default_channels, eff_base, sub_token), encoding="utf-8"
    )
    (OUTPUT_DIR / "ipv6.m3u").write_text(
        render_m3u(ipv6_channels, epg_header_url, eff_base, sub_token), encoding="utf-8"
    )
    (OUTPUT_DIR / "ipv4.m3u").write_text(
        render_m3u(ipv4_channels, epg_header_url, eff_base, sub_token), encoding="utf-8"
    )

    return {
        "total_channels": len(default_channels),
        "ipv6_channels": len(ipv6_channels),
        "ipv4_channels": len(ipv4_channels),
    }
