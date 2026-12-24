#!/usr/bin/env python3
"""IPTV-Hub 一键启动入口 (零第三方依赖即可在 macOS / Linux / NAS / 软路由常驻运行)."""

import argparse
import os
import sys
from pathlib import Path

# 确保项目根目录在 sys.path
ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.exporter import write_static_outputs
from app.core.scheduler import coordinator
from app.db import _db_lock, get_conn, init_db
from app.server import create_http_server, detect_lan_ips


def _is_streams_empty() -> bool:
    with _db_lock:
        conn = get_conn()
        try:
            cnt = conn.execute("SELECT COUNT(*) AS c FROM streams").fetchone()["c"]
            return int(cnt) == 0
        finally:
            conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="IPTV-Hub 自建直播源聚合测速与可视化管理服务")
    parser.add_argument("--host", default=os.environ.get("IPTV_HOST", "0.0.0.0"), help="监听地址 (默认 0.0.0.0)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("IPTV_PORT", "16888")), help="监听端口 (默认 16888)")
    parser.add_argument("--no-boot-sync", action="store_true", help="首次启动空库时不自动拉取预设源")
    parser.add_argument(
        "--cli-once",
        action="store_true",
        help="单次命令行模式：执行同步源 + 同步 EPG + 标准台深度测速并输出至 output/ 后退出",
    )
    args = parser.parse_args()
    os.environ["IPTV_PORT"] = str(args.port)

    init_db()
    write_static_outputs()

    if args.cli_once:
        print("[IPTV-Hub] 正在以 CLI 单次模式执行全流程构建...")
        res_sync = coordinator.sync_sources_sync()
        print(" ->", res_sync.get("summary") or res_sync.get("error"))
        res_epg = coordinator.sync_epg_sync()
        print(" ->", res_epg.get("summary") or res_epg.get("error"))
        res_probe = coordinator.run_probe_sync(scope="standard")
        print(" ->", res_probe.get("summary") or res_probe.get("error"))
        print(f"[IPTV-Hub] 已输出订阅文件至: {ROOT_DIR / 'output'}")
        return

    # 启动后台定时巡检守护线程
    coordinator.start_auto_scheduler()

    # 若数据库尚无频道流，后台非阻塞自动同步一次预设源
    if not args.no_boot_sync and _is_streams_empty():
        coordinator.launch_in_background(coordinator.sync_sources_sync)

    lan_ip = detect_lan_ips()["lan_ipv4"]
    server = create_http_server(args.host, args.port)

    print("=" * 66)
    print(" 📺 IPTV-Hub 自建直播源聚合测速与分发系统 已启动")
    print("=" * 66)
    print(f" 🖥️  本机管理面板 : http://127.0.0.1:{args.port}")
    print(f" 🌐 局域网控制台 : http://{lan_ip}:{args.port}")
    print("-" * 66)
    print(f" 🔗 主力 M3U 订阅 : http://{lan_ip}:{args.port}/sub/live.m3u")
    print(f" 📱 TVBox TXT 源 : http://{lan_ip}:{args.port}/sub/live.txt")
    print(f" 🚀 纯 IPv6 订阅 : http://{lan_ip}:{args.port}/sub/ipv6.m3u")
    print(f" 📅 EPG 节目单   : http://{lan_ip}:{args.port}/sub/epg.xml")
    print("=" * 66)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[IPTV-Hub] 正在关闭服务...")
        server.server_close()


if __name__ == "__main__":
    main()
