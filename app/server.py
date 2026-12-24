"""多线程 HTTP 服务端：承载 REST 管理 API、M3U/TXT/EPG 订阅分发与内置 HLS 跨域试看代理."""

import asyncio
import base64
import gzip
import hmac
import json
import mimetypes
import os
import re
import socket
import ssl
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urljoin, urlparse

from app.config import EPG_CACHE_PATH, OUTPUT_DIR, STATIC_DIR
from app.core.epg import epg_manager
from app.core.exporter import (
    expand_export_url,
    render_m3u,
    render_txt,
    select_preferred_channels,
    write_static_outputs,
)
from app.core.migu import MIGU_INTERNAL_PREFIX, migu_service, parse_userinfo_cookie
from app.core.prober import probe_single_stream
from app.core.scheduler import coordinator
from app.db import (
    _db_lock,
    delete_source,
    get_conn,
    get_settings,
    get_source,
    list_sources,
    list_task_logs,
    save_source,
    update_settings,
)

_PROXY_SSL_CTX = ssl.create_default_context()
_PROXY_SSL_CTX.check_hostname = False
_PROXY_SSL_CTX.verify_mode = ssl.CERT_NONE

_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')


def detect_lan_ips() -> Dict[str, str]:
    """自动探测本机局域网 IPv4 地址，方便用户直接复制订阅链接到电视/手机/Apple TV."""
    lan_v4 = "127.0.0.1"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("223.5.5.5", 80))
        lan_v4 = s.getsockname()[0]
        s.close()
    except Exception:
        try:
            hostname = socket.gethostname()
            for ip in socket.gethostbyname_ex(hostname)[2]:
                if not ip.startswith("127."):
                    lan_v4 = ip
                    break
        except Exception:
            pass
    return {"lan_ipv4": lan_v4}


def query_dashboard_stats(port: int) -> Dict[str, Any]:
    settings = get_settings()
    with _db_lock:
        conn = get_conn()
        try:
            src_row = conn.execute(
                "SELECT COUNT(*) AS total, SUM(CASE WHEN enabled=1 THEN 1 ELSE 0 END) AS enabled FROM sources"
            ).fetchone()
            st_rows = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_streams,
                    COUNT(DISTINCT std_name) AS total_channels,
                    COUNT(DISTINCT CASE WHEN sort_order < 9000 THEN std_name END) AS std_channels,
                    SUM(CASE WHEN status='online' THEN 1 ELSE 0 END) AS online_streams,
                    SUM(CASE WHEN status='offline' THEN 1 ELSE 0 END) AS offline_streams,
                    SUM(CASE WHEN status='loop' THEN 1 ELSE 0 END) AS loop_streams,
                    SUM(CASE WHEN status='untested' THEN 1 ELSE 0 END) AS untested_streams,
                    SUM(CASE WHEN protocol='migu-vip' OR probe_method LIKE 'migu%' THEN 1 ELSE 0 END) AS migu_streams,
                    SUM(CASE WHEN (resolved_ip_version='ipv6' OR (resolved_ip_version='' AND ip_version='ipv6')) THEN 1 ELSE 0 END) AS ipv6_total,
                    SUM(CASE WHEN status='online' AND (resolved_ip_version='ipv6' OR (resolved_ip_version='' AND ip_version='ipv6')) THEN 1 ELSE 0 END) AS ipv6_online,
                    SUM(CASE WHEN status='online' AND (resolved_ip_version='ipv4' OR (resolved_ip_version='' AND ip_version!='ipv6')) THEN 1 ELSE 0 END) AS ipv4_online,
                    SUM(CASE WHEN status='online' AND height >= 2160 THEN 1 ELSE 0 END) AS res_4k,
                    SUM(CASE WHEN status='online' AND height >= 1080 AND height < 2160 THEN 1 ELSE 0 END) AS res_1080p,
                    SUM(CASE WHEN status='online' AND height >= 720 AND height < 1080 THEN 1 ELSE 0 END) AS res_720p,
                    SUM(CASE WHEN status='online' AND height > 0 AND height < 720 THEN 1 ELSE 0 END) AS res_sd
                FROM streams st
                JOIN sources s ON st.source_id = s.id
                WHERE s.enabled = 1
                """
            ).fetchone()

            cat_rows = conn.execute(
                """
                SELECT st.category,
                       COUNT(DISTINCT st.std_name) AS channel_count,
                       SUM(CASE WHEN st.status='online' THEN 1 ELSE 0 END) AS online_count,
                       COUNT(*) AS stream_count
                FROM streams st
                JOIN sources s ON st.source_id = s.id
                WHERE s.enabled = 1
                GROUP BY st.category
                """
            ).fetchall()
        finally:
            conn.close()

    exported = select_preferred_channels()
    net = detect_lan_ips()
    return {
        "sources": {
            "total": int(src_row["total"] or 0),
            "enabled": int(src_row["enabled"] or 0),
        },
        "streams": {
            "total": int(st_rows["total_streams"] or 0),
            "total_channels": int(st_rows["total_channels"] or 0),
            "std_channels": int(st_rows["std_channels"] or 0),
            "exported_channels": len(exported),
            "online": int(st_rows["online_streams"] or 0),
            "offline": int(st_rows["offline_streams"] or 0),
            "loop": int(st_rows["loop_streams"] or 0),
            "untested": int(st_rows["untested_streams"] or 0),
            "ipv6_total": int(st_rows["ipv6_total"] or 0),
            "ipv6_online": int(st_rows["ipv6_online"] or 0),
            "ipv4_online": int(st_rows["ipv4_online"] or 0),
            "res_4k": int(st_rows["res_4k"] or 0),
            "res_1080p": int(st_rows["res_1080p"] or 0),
            "res_720p": int(st_rows["res_720p"] or 0),
            "res_sd": int(st_rows["res_sd"] or 0),
        },
        "categories": [dict(r) for r in cat_rows],
        "epg": {
            "last_updated_at": epg_manager.last_updated_at,
            "channels": epg_manager.channel_count,
            "programmes": epg_manager.programme_count,
        },
        "migu": {
            "enabled": settings.get("migu_enabled", "false").lower() == "true",
            "has_vip": bool(settings.get("migu_user_id", "").strip() and settings.get("migu_user_token", "").strip()),
            "role": settings.get("migu_role", "vip_primary"),
            "rate_type": settings.get("migu_rate_type", "7"),
            "adopted_count": int(st_rows["migu_streams"] or 0),
        },
        "network": {
            "lan_ipv4": net["lan_ipv4"],
            "port": port,
        },
        "task": coordinator.get_status(),
        "logs": list_task_logs(12),
    }


def query_channels_workbench(params: Dict[str, str]) -> Dict[str, Any]:
    """查询聚合后的频道工作台数据（含各频道候选流指标、双栈标签与实时 EPG 节目）."""
    category = params.get("category", "").strip()
    q = params.get("q", "").strip().lower()
    status_filter = params.get("status", "all").strip()
    ip_filter = params.get("ip", "all").strip()
    res_filter = params.get("res", "all").strip()
    std_only = params.get("std_only", "false").lower() == "true"
    page = max(1, int(params.get("page") or 1))
    page_size = max(10, min(100, int(params.get("page_size") or 30)))

    settings = get_settings()
    group_order = [g.strip() for g in settings.get("group_order", "").split(",") if g.strip()]
    group_rank = {g: idx for idx, g in enumerate(group_order)}

    sql = """
        SELECT st.*, s.name AS source_name, s.priority AS source_priority
        FROM streams st
        JOIN sources s ON st.source_id = s.id
        WHERE s.enabled = 1
    """
    sql_params: List[Any] = []
    if category and category != "all":
        sql += " AND st.category = ?"
        sql_params.append(category)
    if std_only:
        sql += " AND st.sort_order < 9000"

    with _db_lock:
        conn = get_conn()
        try:
            rows = conn.execute(sql, sql_params).fetchall()
        finally:
            conn.close()

    channels_map: Dict[str, Dict[str, Any]] = {}
    base_url = (
        params.get("_base_url")
        or f"http://{detect_lan_ips()['lan_ipv4']}:{int(params.get('_port') or 16888)}"
    )
    sub_token = (settings.get("sub_token") or os.environ.get("IPTV_SUB_TOKEN") or "").strip()

    for r in rows:
        d = dict(r)
        is_migu = d.get("protocol") == "migu-vip" or str(d.get("probe_method") or "").startswith("migu")
        d["is_migu"] = is_migu
        d["display_url"] = expand_export_url(d["url"], base_url, sub_token)
        if d["url"].startswith(MIGU_INTERNAL_PREFIX):
            pid = d["url"][len(MIGU_INTERNAL_PREFIX) :].strip()
            tk_part = f"&token={quote(sub_token)}" if sub_token else ""
            d["play_url"] = f"/migu/live/{pid}.m3u8?proxy=1{tk_part}"
        else:
            d["play_url"] = d["url"]

        eff_ip = d["resolved_ip_version"] or ("ipv6" if d["ip_version"] == "ipv6" else "ipv4")
        d["effective_ip"] = eff_ip

        if status_filter == "online" and d["status"] != "online":
            continue
        if status_filter == "offline" and d["status"] not in ("offline", "loop"):
            continue
        if status_filter == "untested" and d["status"] != "untested":
            continue
        if ip_filter == "migu" and not is_migu:
            continue
        if ip_filter == "ipv6" and eff_ip != "ipv6":
            continue
        if ip_filter == "ipv4" and eff_ip != "ipv4":
            continue
        if res_filter == "4k" and int(d["height"] or 0) < 2160:
            continue
        if res_filter == "1080p" and not (1080 <= int(d["height"] or 0) < 2160):
            continue
        if res_filter == "720p" and not (720 <= int(d["height"] or 0) < 1080):
            continue

        if q:
            hay = f"{d['std_name']} {d['raw_name']} {d['url']} {d['source_name']}".lower()
            if q not in hay:
                continue

        cname = d["std_name"]
        if cname not in channels_map:
            channels_map[cname] = {
                "std_name": cname,
                "category": d["category"],
                "tvg_name": d["tvg_name"] or cname,
                "logo_url": d["logo_url"],
                "sort_order": int(d["sort_order"] or 9999),
                "streams": [],
            }
        else:
            if int(d["sort_order"] or 9999) < channels_map[cname]["sort_order"]:
                channels_map[cname]["sort_order"] = int(d["sort_order"])
            if not channels_map[cname]["logo_url"] and d["logo_url"]:
                channels_map[cname]["logo_url"] = d["logo_url"]
        channels_map[cname]["streams"].append(d)

    all_channels: List[Dict[str, Any]] = []
    for ch in channels_map.values():
        sts = ch["streams"]
        sts.sort(
            key=lambda x: (
                1 if x["pinned"] else 0,
                0 if x["disabled"] else 1,
                1 if x["status"] == "online" else (0 if x["status"] == "untested" else -1),
                float(x["quality_score"] or 0.0),
                int(x["height"] or 0),
                float(x["speed_kbps"] or 0.0),
            ),
            reverse=True,
        )
        online_sts = [s for s in sts if s["status"] == "online" and not s["disabled"]]
        ch["total_count"] = len(sts)
        ch["online_count"] = len(online_sts)
        ch["has_migu"] = any(s.get("is_migu") for s in sts if not s["disabled"])
        ch["has_ipv6"] = any(s["effective_ip"] == "ipv6" for s in sts if not s["disabled"])
        ch["has_ipv4"] = any(s["effective_ip"] == "ipv4" for s in sts if not s["disabled"])
        best = online_sts[0] if online_sts else sts[0]
        ch["best_resolution"] = best.get("resolution") or ""
        ch["best_height"] = int(best.get("height") or 0)
        ch["best_speed"] = float(best.get("speed_kbps") or 0.0)
        ch["best_latency"] = int(best.get("latency_ms") or 0)
        ch["best_url"] = best.get("play_url") or best.get("url") or ""
        all_channels.append(ch)

    all_channels.sort(
        key=lambda c: (
            group_rank.get(c["category"], 999),
            c["sort_order"],
            c["std_name"],
        )
    )

    total_items = len(all_channels)
    start_idx = (page - 1) * page_size
    page_items = all_channels[start_idx : start_idx + page_size]

    for ch in page_items:
        ch["epg"] = epg_manager.get_now_next(ch["tvg_name"], ch["std_name"])

    return {
        "total": total_items,
        "page": page,
        "page_size": page_size,
        "items": page_items,
    }


def _rewrite_m3u8_for_proxy(m3u8_text: str, base_url: str) -> str:
    """重写 M3U8 内部子播放列表、分片与密钥地址，使其通过内置代理跨域加载."""
    out = []
    for raw_line in m3u8_text.splitlines():
        line = raw_line.strip()
        if not line:
            out.append("")
            continue
        if line.startswith("#"):
            # 重写 URI="..." 属性 (如 #EXT-X-MAP / #EXT-X-KEY / #EXT-X-MEDIA)
            def _repl_uri(m: re.Match) -> str:
                abs_u = urljoin(base_url, m.group(1))
                return f'URI="/api/proxy/stream?url={quote(abs_u, safe="")}"'

            out.append(_URI_ATTR_RE.sub(_repl_uri, line))
        else:
            abs_u = urljoin(base_url, line)
            out.append(f"/api/proxy/stream?url={quote(abs_u, safe='')}")
    return "\n".join(out) + "\n"


class IPTVRequestHandler(BaseHTTPRequestHandler):
    server_version = "IPTVHub/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        # 精简高频轮询与视频分片日志噪声
        if self.path.startswith(("/api/task/status", "/api/proxy/stream")):
            return
        super().log_message(fmt, *args)

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(raw)

    def _send_text(self, text: str, content_type: str = "text/plain; charset=utf-8", status: int = 200) -> None:
        raw = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        body = self.rfile.read(length)
        return json.loads(body.decode("utf-8", errors="ignore"))

    def _base_url(self) -> str:
        proto = (self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip()
        host = (
            self.headers.get("X-Forwarded-Host")
            or self.headers.get("Host")
            or f"127.0.0.1:{self.server.server_port}"
        ).split(",")[0].strip()
        return f"{proto}://{host}"

    def _check_sub_token(self, qs: Dict[str, List[str]]) -> bool:
        settings = get_settings()
        expected = (settings.get("sub_token") or os.environ.get("IPTV_SUB_TOKEN") or "").strip()
        if not expected:
            return True
        provided = (qs.get("token", [""])[0] or "").strip()
        return hmac.compare_digest(provided, expected)

    def _require_admin_auth(self) -> bool:
        """云服务器安全防护：若设置了 IPTV_ADMIN_PASSWORD 或 admin_password，强制要求 HTTP Basic 认证."""
        settings = get_settings()
        expected_pass = (os.environ.get("IPTV_ADMIN_PASSWORD") or settings.get("admin_password") or "").strip()
        if not expected_pass:
            return True
        expected_user = (os.environ.get("IPTV_ADMIN_USER") or "admin").strip()
        auth_hdr = self.headers.get("Authorization") or ""
        if auth_hdr.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8", errors="ignore")
                if ":" in decoded:
                    u, p = decoded.split(":", 1)
                    if hmac.compare_digest(u, expected_user) and hmac.compare_digest(p, expected_pass):
                        return True
            except Exception:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="IPTV-Hub Admin Console", charset="UTF-8"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write("401 Unauthorized: Admin login required".encode("utf-8"))
        return False

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        flat_qs = {k: v[0] for k, v in qs.items() if v}

        # 2. 播放器订阅接口 (/sub/*) 与咪咕实时流 (/migu/live/*) 仅校验订阅 Token，免除后台 Basic Auth
        if path.startswith("/sub/"):
            if not self._check_sub_token(qs):
                self._send_text("Forbidden: Invalid subscription token", status=403)
                return
            self._handle_subscription(path, flat_qs)
            return

        m_migu_live = re.match(r"^/migu/live/([a-zA-Z0-9_-]+)(?:\.m3u8)?$", path)
        if m_migu_live:
            if not self._check_sub_token(qs):
                self._send_text("Forbidden: Invalid subscription token", status=403)
                return
            self._handle_migu_live(m_migu_live.group(1), flat_qs)
            return

        # 管理控制台与 /api/* 接口执行管理员认证检查
        if not self._require_admin_auth():
            return

        # 1. 静态前端控制台
        if path in ("/", "/index.html"):
            idx_file = STATIC_DIR / "index.html"
            raw = idx_file.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(raw)
            return

        if path.startswith("/static/"):
            rel = path[len("/static/") :]
            target = (STATIC_DIR / rel).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
                self._send_text("Not Found", status=404)
                return
            mime, _ = mimetypes.guess_type(str(target))
            raw = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(raw)
            return

        # 3. 跨域 HLS / 媒体流网页试看代理
        if path == "/api/proxy/stream":
            target_url = flat_qs.get("url", "")
            self._handle_stream_proxy(target_url)
            return

        # 4. REST 查询接口
        if path == "/api/dashboard":
            self._send_json(query_dashboard_stats(self.server.server_port))
            return

        if path == "/api/task/status":
            self._send_json(coordinator.get_status())
            return

        if path == "/api/sources":
            self._send_json({"items": list_sources()})
            return

        if path == "/api/channels":
            flat_qs["_port"] = str(self.server.server_port)
            flat_qs["_base_url"] = self._base_url()
            self._send_json(query_channels_workbench(flat_qs))
            return

        if path == "/api/channels/epg":
            tvg = flat_qs.get("tvg_name", "")
            std = flat_qs.get("std_name", "")
            self._send_json({"schedule": epg_manager.get_schedule(tvg, std)})
            return

        if path == "/api/settings":
            self._send_json(get_settings())
            return

        self._send_json({"error": "Not Found"}, status=404)

    def do_POST(self) -> None:
        if not self._require_admin_auth():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        body = self._read_json_body()

        if path == "/api/task/sync":
            sid = body.get("source_id")
            if coordinator.get_status()["running"]:
                self._send_json({"ok": False, "error": "已有后台任务正在执行，请稍候或先停止当前任务"}, status=409)
                return
            coordinator.launch_in_background(coordinator.sync_sources_sync, int(sid) if sid else None)
            self._send_json({"ok": True, "message": "已启动直播源同步任务"})
            return

        if path == "/api/task/probe":
            if coordinator.get_status()["running"]:
                self._send_json({"ok": False, "error": "已有后台任务正在执行，请稍候或先停止当前任务"}, status=409)
                return
            coordinator.launch_in_background(
                coordinator.run_probe_sync,
                body.get("scope", "all"),
                body.get("category", ""),
                body.get("std_name", ""),
                body.get("stream_ids"),
                int(body.get("limit") or 0),
            )
            self._send_json({"ok": True, "message": "已启动并发真实流深度测速"})
            return

        if path == "/api/task/epg":
            if coordinator.get_status()["running"]:
                self._send_json({"ok": False, "error": "已有后台任务正在执行"}, status=409)
                return
            coordinator.launch_in_background(coordinator.sync_epg_sync)
            self._send_json({"ok": True, "message": "已启动 EPG 节目单同步"})
            return

        if path == "/api/task/pipeline":
            ok = coordinator.run_full_pipeline_async(probe_scope=body.get("scope", "standard"))
            if not ok:
                self._send_json({"ok": False, "error": "当前已有后台任务正在运行"}, status=409)
                return
            self._send_json({"ok": True, "message": "已启动全流程更新流水线"})
            return

        if path == "/api/task/stop":
            stopped = coordinator.request_stop()
            self._send_json({"ok": stopped})
            return

        if path == "/api/migu/parse-cookie":
            uid, utk = parse_userinfo_cookie(body.get("raw", ""))
            if not uid or not utk:
                self._send_json({"ok": False, "error": "未识别到有效的 userId|userToken 格式，请确认复制了 UserInfo 字段"}, status=400)
                return
            self._send_json({"ok": True, "user_id": uid, "user_token": utk})
            return

        if path == "/api/migu/verify":
            settings = get_settings()
            uid = (body.get("migu_user_id") or settings.get("migu_user_id") or "").strip()
            utk = (body.get("migu_user_token") or settings.get("migu_user_token") or "").strip()
            rate = str(body.get("migu_rate_type") or settings.get("migu_rate_type") or "7")
            res = migu_service.verify_vip_credentials(uid, utk, rate)
            self._send_json(res, status=200 if res.get("ok") else 400)
            return

        if path == "/api/migu/save-sync":
            update_settings(body)
            res = coordinator.sync_migu_vip_sync(standalone=False)
            self._send_json(res)
            return

        if path == "/api/sources":
            new_id = save_source(body)
            if body.get("auto_sync", True):
                if not coordinator.get_status()["running"]:
                    coordinator.launch_in_background(coordinator.sync_sources_sync, new_id)
            self._send_json({"ok": True, "id": new_id})
            return

        m_toggle = re.match(r"^/api/streams/(\d+)/toggle$", path)
        if m_toggle:
            st_id = int(m_toggle.group(1))
            field = body.get("field")
            if field not in ("pinned", "disabled"):
                self._send_json({"ok": False, "error": "非法字段"}, status=400)
                return
            with _db_lock:
                conn = get_conn()
                try:
                    row = conn.execute(f"SELECT {field} FROM streams WHERE id=?", (st_id,)).fetchone()
                    if not row:
                        self._send_json({"ok": False, "error": "未找到该直播流"}, status=404)
                        return
                    new_val = 0 if row[field] else 1
                    conn.execute(
                        f"UPDATE streams SET {field}=?, updated_at=? WHERE id=?",
                        (new_val, int(time.time()), st_id),
                    )
                    conn.commit()
                finally:
                    conn.close()
            write_static_outputs()
            self._send_json({"ok": True, "field": field, "value": new_val})
            return

        m_probe_one = re.match(r"^/api/streams/(\d+)/probe$", path)
        if m_probe_one:
            st_id = int(m_probe_one.group(1))
            self._handle_single_stream_probe(st_id)
            return

        if path == "/api/streams/cleanup":
            mode = body.get("mode", "offline")
            with _db_lock:
                conn = get_conn()
                try:
                    if mode == "streak":
                        cur = conn.execute(
                            "DELETE FROM streams WHERE pinned=0 AND fail_streak >= 2"
                        )
                    else:
                        cur = conn.execute(
                            "DELETE FROM streams WHERE pinned=0 AND status IN ('offline', 'loop')"
                        )
                    deleted = cur.rowcount
                    conn.commit()
                finally:
                    conn.close()
            write_static_outputs()
            self._send_json({"ok": True, "deleted": deleted})
            return

        self._send_json({"error": "Not Found"}, status=404)

    def do_PUT(self) -> None:
        if not self._require_admin_auth():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        body = self._read_json_body()

        m_src = re.match(r"^/api/sources/(\d+)$", path)
        if m_src:
            sid = int(m_src.group(1))
            existing = get_source(sid)
            if not existing:
                self._send_json({"ok": False, "error": "源不存在"}, status=404)
                return
            merged = {**existing, **body}
            save_source(merged, source_id=sid)
            if body.get("resync") and not coordinator.get_status()["running"]:
                coordinator.launch_in_background(coordinator.sync_sources_sync, sid)
            else:
                write_static_outputs()
            self._send_json({"ok": True, "id": sid})
            return

        if path == "/api/settings":
            prev = get_settings()
            updated = update_settings(body)
            need_migu = any(k.startswith("migu_") and prev.get(k) != updated.get(k) for k in updated)
            need_renorm = any(
                prev.get(k) != updated.get(k)
                for k in ("logo_template", "custom_aliases", "blacklist_keywords")
            )
            if need_migu:
                coordinator.sync_migu_vip_sync(standalone=False)
            if need_renorm:
                coordinator.reapply_normalization()
            elif not need_migu:
                write_static_outputs()
            self._send_json({"ok": True, "settings": updated})
            return

        self._send_json({"error": "Not Found"}, status=404)

    def do_DELETE(self) -> None:
        if not self._require_admin_auth():
            return
        m_src = re.match(r"^/api/sources/(\d+)$", urlparse(self.path).path)
        if m_src:
            sid = int(m_src.group(1))
            delete_source(sid)
            write_static_outputs()
            self._send_json({"ok": True})
            return
        self._send_json({"error": "Not Found"}, status=404)

    def _handle_single_stream_probe(self, stream_id: int) -> None:
        settings = get_settings()
        with _db_lock:
            conn = get_conn()
            try:
                row = conn.execute(
                    """
                    SELECT st.*, s.priority AS source_priority
                    FROM streams st
                    JOIN sources s ON st.source_id = s.id
                    WHERE st.id = ?
                    """,
                    (stream_id,),
                ).fetchone()
            finally:
                conn.close()
        if not row:
            self._send_json({"ok": False, "error": "流不存在"}, status=404)
            return

        target_probe_url = row["url"]
        if target_probe_url.startswith(MIGU_INTERNAL_PREFIX):
            pid = target_probe_url[len(MIGU_INTERNAL_PREFIX) :].strip()
            m_res = migu_service.resolve_play_url(
                pid=pid,
                user_id=settings.get("migu_user_id", ""),
                user_token=settings.get("migu_user_token", ""),
                preferred_rate=settings.get("migu_rate_type", "7"),
                bypass_cache=True,
            )
            if not m_res.get("ok"):
                self._send_json({"ok": True, "result": {"status": "offline", "fail_reason": m_res.get("error", "咪咕取流失败")}})
                return
            target_probe_url = m_res["url"]

        res = asyncio.run(
            probe_single_stream(
                url=target_probe_url,
                timeout=float(settings.get("probe_timeout_sec") or 6.5),
                sample_bytes=int(settings.get("sample_bytes") or 327680),
                ip_preference=settings.get("ip_preference", "ipv6_first"),
                reject_static_loops=settings.get("reject_static_loops", "true").lower() == "true",
                source_priority=int(row["source_priority"] or 80),
                literal_ip_version=row["ip_version"],
            )
        )
        now_ts = int(time.time())
        streak = 0 if res["status"] == "online" else int(row["fail_streak"] or 0) + 1
        with _db_lock:
            conn = get_conn()
            try:
                conn.execute(
                    """
                    UPDATE streams
                    SET status=?, latency_ms=?, speed_kbps=?, width=?, height=?,
                        resolution=?, codec=?, fps=?, resolved_ip_version=?,
                        probe_method=?, fail_reason=?, fail_streak=?,
                        quality_score=?, last_checked_at=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        res["status"],
                        res["latency_ms"],
                        res["speed_kbps"],
                        res["width"],
                        res["height"],
                        res["resolution"],
                        res["codec"],
                        res["fps"],
                        res["resolved_ip_version"],
                        res["probe_method"],
                        res["fail_reason"],
                        streak,
                        res["quality_score"],
                        now_ts,
                        now_ts,
                        stream_id,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        write_static_outputs()
        self._send_json({"ok": True, "result": res})

    def _handle_subscription(self, path: str, qs: Dict[str, str]) -> None:
        settings = get_settings()
        token_q = f"?token={quote(settings['sub_token'])}" if settings.get("sub_token") else ""
        epg_url = f"{self._base_url()}/sub/epg.xml{token_q}"

        if path in ("/sub/epg.xml", "/sub/epg.xml.gz"):
            if EPG_CACHE_PATH.exists():
                raw = EPG_CACHE_PATH.read_bytes()
                if path.endswith(".gz"):
                    gz_path = OUTPUT_DIR / "epg.xml.gz"
                    payload = gz_path.read_bytes() if gz_path.exists() else gzip.compress(raw)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/gzip")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/xml; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                return
            # 若尚未同步本地 EPG 缓存，302 跳转上游首个 EPG 地址确保播放器可用
            first_epg = (settings.get("epg_urls") or "").split(",")[0].strip()
            if first_epg:
                self.send_response(302)
                self.send_header("Location", first_epg)
                self.end_headers()
                return
            self._send_text('<?xml version="1.0" encoding="UTF-8"?><tv></tv>', "application/xml; charset=utf-8")
            return

        ip_mode = qs.get("ip")
        if path.startswith("/sub/ipv6."):
            ip_mode = "ipv6_only"
        elif path.startswith("/sub/ipv4."):
            ip_mode = "ipv4_only"

        groups = [g.strip() for g in qs["group"].split(",") if g.strip()] if qs.get("group") else None
        min_h = int(qs["min_height"]) if qs.get("min_height", "").isdigit() else None
        limit = int(qs["limit"]) if qs.get("limit", "").isdigit() else None

        channels = select_preferred_channels(
            ip_preference=ip_mode,
            groups_filter=groups,
            min_height=min_h,
            max_lines=limit,
        )

        base_u = self._base_url()
        sub_tk = (settings.get("sub_token") or "").strip()
        if path.endswith(".txt"):
            self._send_text(render_txt(channels, base_url=base_u, sub_token=sub_tk), "text/plain; charset=utf-8")
        else:
            self._send_text(
                render_m3u(channels, epg_url=epg_url, base_url=base_u, sub_token=sub_tk),
                "audio/x-mpegurl; charset=utf-8",
            )

    def _handle_migu_live(self, pid: str, qs: Dict[str, str]) -> None:
        settings = get_settings()
        res = migu_service.resolve_play_url(
            pid=pid,
            user_id=settings.get("migu_user_id", ""),
            user_token=settings.get("migu_user_token", ""),
            preferred_rate=qs.get("rate") or settings.get("migu_rate_type", "7"),
        )
        if not res.get("ok") or not res.get("url"):
            self._send_text(f"Migu stream unavailable: {res.get('error', 'unknown')}", status=502)
            return

        real_url = res["url"]
        if qs.get("proxy") == "1" or settings.get("migu_stream_mode") == "proxy":
            self._handle_stream_proxy(real_url, referer="https://www.miguvideo.com/")
            return

        self.send_response(302)
        self.send_header("Location", real_url)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

    def _handle_stream_proxy(self, target_url: str, referer: str = "") -> None:
        if not target_url or not target_url.startswith(("http://", "https://")):
            self._send_text("Invalid target stream URL", status=400)
            return
        try:
            hdrs = {
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
                "Accept": "*/*",
            }
            if referer or any(d in target_url for d in ("miguvideo.com", "cmvideo.cn")):
                hdrs["Referer"] = referer or "https://www.miguvideo.com/"
                hdrs["Origin"] = "https://www.miguvideo.com"
            req = urllib.request.Request(target_url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=10.0, context=_PROXY_SSL_CTX) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                final_u = resp.geturl() or target_url
                first_chunk = resp.read(8192)
                is_m3u8 = (
                    "mpegurl" in ctype
                    or final_u.split("?", 1)[0].lower().endswith(".m3u8")
                    or first_chunk.lstrip().upper().startswith(b"#EXTM3U")
                )
                if is_m3u8:
                    rest = resp.read(524288)
                    full_text = (first_chunk + rest).decode("utf-8", errors="ignore")
                    rewritten = _rewrite_m3u8_for_proxy(full_text, final_u)
                    self._send_text(rewritten, "application/vnd.apple.mpegurl; charset=utf-8")
                    return

                self.send_response(200)
                self.send_header("Content-Type", ctype or "video/mp2t")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if first_chunk:
                    self.wfile.write(first_chunk)
                while True:
                    buf = resp.read(32768)
                    if not buf:
                        break
                    self.wfile.write(buf)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self._send_text(f"Stream proxy error: {exc}", status=502)


def create_http_server(host: str = "0.0.0.0", port: int = 16888) -> ThreadingHTTPServer:
    ThreadingHTTPServer.allow_reuse_address = True
    return ThreadingHTTPServer((host, port), IPTVRequestHandler)
