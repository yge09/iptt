#!/usr/bin/env bash
# IPTV-Hub 服务器一键部署与更新脚本 (支持 Docker 模式与 Systemd 原生轻量常驻模式)
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$APP_DIR"

if [ ! -f .env ] && [ -f .env.example ]; then
  cp .env.example .env
fi

# 读取 .env 配置
set -a
[ -f .env ] && . ./.env
set +a

PORT="${IPTV_PORT:-8765}"
MODE="${1:-auto}"

detect_mode() {
  if [ "$MODE" != "auto" ]; then
    echo "$MODE"
    return
  fi
  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    echo "docker"
  else
    echo "systemd"
  fi
}

deploy_docker() {
  echo "[IPTV-Hub] 正在通过 Docker Compose 构建并启动容器..."
  docker compose up -d --build
}

deploy_systemd() {
  echo "[IPTV-Hub] 正在配置 Systemd 原生常驻服务 (零依赖轻量模式)..."
  PY_BIN="$(command -v python3 || true)"
  if [ -z "$PY_BIN" ]; then
    echo "错误: 未检测到 python3，请先安装 Python 3.9+ (如 apt install -y python3 ffmpeg)"
    exit 1
  fi

  SERVICE_FILE="/etc/systemd/system/iptv-hub.service"
  SUDO=""
  [ "$(id -u)" -ne 0 ] && command -v sudo >/dev/null 2>&1 && SUDO="sudo"

  $SUDO tee "$SERVICE_FILE" >/dev/null <<EOF
[Unit]
Description=IPTV-Hub Self-Hosted Aggregator & Migu VIP Bridge
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$APP_DIR
EnvironmentFile=-$APP_DIR/.env
ExecStart=$PY_BIN $APP_DIR/run.py --host 0.0.0.0 --port $PORT
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

  $SUDO systemctl daemon-reload
  $SUDO systemctl enable iptv-hub.service
  $SUDO systemctl restart iptv-hub.service
}

case "$MODE" in
  update)
    echo "[IPTV-Hub] 正在拉取最新 GitHub 代码..."
    git pull --ff-only
    if systemctl is-active --quiet iptv-hub.service 2>/dev/null; then
      sudo systemctl restart iptv-hub.service
      echo "[IPTV-Hub] Systemd 服务已重启完成！"
    elif command -v docker >/dev/null 2>&1; then
      docker compose up -d --build
      echo "[IPTV-Hub] Docker 容器已重建并重启完成！"
    fi
    exit 0
    ;;
  docker)
    deploy_docker
    ;;
  systemd)
    deploy_systemd
    ;;
  auto)
    CHOSEN="$(detect_mode)"
    if [ "$CHOSEN" = "docker" ]; then
      deploy_docker
    else
      deploy_systemd
    fi
    ;;
  *)
    echo "用法: ./deploy.sh [auto|docker|systemd|update]"
    exit 1
    ;;
esac

PUB_IP="$(curl -fsSL --max-time 3 https://api.ipify.org 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}' || echo '你的服务器IP')"
echo "================================================================"
echo " ✅ IPTV-Hub 服务器部署完成！"
echo " 🖥️  Web 管理面板 : http://${PUB_IP}:${PORT}"
echo " 🔗 主力 M3U 订阅 : http://${PUB_IP}:${PORT}/sub/live.m3u"
echo " 📱 TVBox TXT 源 : http://${PUB_IP}:${PORT}/sub/live.txt"
echo " ⚠️  请确保云服务器防火墙 / 安全组已放行 TCP ${PORT} 端口"
echo "================================================================"
