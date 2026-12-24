#!/usr/bin/env bash
# IPTV-Hub 阿里云轻量应用服务器 / Linux VPS 一键部署与换端口脚本
# 用法示例:
#   ./deploy.sh                       # 使用默认端口 (16888) 自动部署
#   ./deploy.sh -p 23580              # 更换为指定端口 (如 23580) 并部署
#   ./deploy.sh -p 23580 systemd      # 强制使用 Systemd 原生守护进程部署 (阿里云国内服务器强烈推荐，免拉 Docker 镜像)
#   ./deploy.sh -p 23580 docker       # 使用 Docker Compose 部署
#   ./deploy.sh update                # 拉取 GitHub 最新代码并平滑重启
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$APP_DIR"

if [ ! -f .env ] && [ -f .env.example ]; then
  cp .env.example .env
fi

CUSTOM_PORT=""
MODE="auto"

while [ $# -gt 0 ]; do
  case "$1" in
    -p|--port)
      CUSTOM_PORT="${2:-}"
      shift 2
      ;;
    auto|docker|systemd|update)
      MODE="$1"
      shift
      ;;
    -h|--help)
      echo "用法: ./deploy.sh [-p 新端口号] [auto|systemd|docker|update]"
      exit 0
      ;;
    *)
      echo "未知参数: $1 (用法: ./deploy.sh [-p 端口号] [auto|systemd|docker|update])"
      exit 1
      ;;
  esac
done

# 若传入了 -p 端口参数，写入 .env 持久化保存
if [ -n "$CUSTOM_PORT" ]; then
  if grep -q "^IPTV_PORT=" .env 2>/dev/null; then
    sed -i.bak "s/^IPTV_PORT=.*/IPTV_PORT=${CUSTOM_PORT}/" .env && rm -f .env.bak
  else
    echo "IPTV_PORT=${CUSTOM_PORT}" >> .env
  fi
  echo "[IPTV-Hub] 已将服务端口更新为: ${CUSTOM_PORT}"
fi

set -a
[ -f .env ] && . ./.env
set +a

PORT="${IPTV_PORT:-16888}"
SUDO=""
[ "$(id -u)" -ne 0 ] && command -v sudo >/dev/null 2>&1 && SUDO="sudo"

# 首次公网服务器部署若未设置后台密码，自动生成安全随机密码防公网未授权扫描
if [ -z "${IPTV_ADMIN_PASSWORD:-}" ]; then
  RAND_PASS="$(tr -dc 'A-Za-z0-9' </dev/urandom 2>/dev/null | head -c 12 || date +%s)"
  RAND_TOKEN="$(tr -dc 'A-Za-z0-9' </dev/urandom 2>/dev/null | head -c 10 || echo 'vip888')"
  sed -i.bak "s/^IPTV_ADMIN_PASSWORD=.*/IPTV_ADMIN_PASSWORD=${RAND_PASS}/" .env && rm -f .env.bak
  if [ -z "${IPTV_SUB_TOKEN:-}" ]; then
    sed -i.bak "s/^IPTV_SUB_TOKEN=.*/IPTV_SUB_TOKEN=${RAND_TOKEN}/" .env && rm -f .env.bak
    IPTV_SUB_TOKEN="$RAND_TOKEN"
  fi
  IPTV_ADMIN_PASSWORD="$RAND_PASS"
  echo "[IPTV-Hub] 已自动初始化公网安全后台密码与订阅防盗刷 Token（保存在 .env 中）"
fi

open_os_firewall() {
  if command -v ufw >/dev/null 2>&1 && $SUDO ufw status 2>/dev/null | grep -q "Status: active"; then
    $SUDO ufw allow "${PORT}/tcp" >/dev/null 2>&1 || true
  elif command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld 2>/dev/null; then
    $SUDO firewall-cmd --permanent --add-port="${PORT}/tcp" >/dev/null 2>&1 || true
    $SUDO firewall-cmd --reload >/dev/null 2>&1 || true
  fi
}

detect_mode() {
  if [ "$MODE" != "auto" ]; then
    echo "$MODE"
    return
  fi
  # 在国内云服务器上优先使用零镜像拉取依赖的 systemd 模式；若已装有 docker 且无 systemd 则用 docker
  if command -v systemctl >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1; then
    echo "systemd"
  elif command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    echo "docker"
  else
    echo "systemd"
  fi
}

deploy_docker() {
  echo "[IPTV-Hub] 正在通过 Docker Compose 构建并启动服务 (端口: ${PORT})..."
  docker compose up -d --build
}

deploy_systemd() {
  echo "[IPTV-Hub] 正在配置 Systemd 原生常驻服务 (端口: ${PORT}，极低内存零依赖模式)..."
  PY_BIN="$(command -v python3 || true)"
  if [ -z "$PY_BIN" ]; then
    echo "正在尝试安装 python3..."
    if command -v apt-get >/dev/null 2>&1; then
      $SUDO apt-get update -y && $SUDO apt-get install -y python3 ffmpeg
    elif command -v dnf >/dev/null 2>&1; then
      $SUDO dnf install -y python3
    elif command -v yum >/dev/null 2>&1; then
      $SUDO yum install -y python3
    fi
    PY_BIN="$(command -v python3)"
  fi

  SERVICE_FILE="/etc/systemd/system/iptv-hub.service"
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
    echo "[IPTV-Hub] 正在拉取最新代码..."
    git pull --ff-only
    if systemctl is-active --quiet iptv-hub.service 2>/dev/null; then
      deploy_systemd
    elif command -v docker >/dev/null 2>&1; then
      deploy_docker
    fi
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
esac

open_os_firewall

PUB_IP="$(curl -4 -fsSL --max-time 3 http://ip.3322.net 2>/dev/null || curl -4 -fsSL --max-time 3 https://api.ipify.org 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}' || echo '你的服务器公网IP')"
TK_QUERY=""
[ -n "${IPTV_SUB_TOKEN:-}" ] && TK_QUERY="?token=${IPTV_SUB_TOKEN}"

echo "=================================================================="
echo " ✅ IPTV-Hub 已成功部署并启动！(监听端口: TCP ${PORT})"
echo "------------------------------------------------------------------"
echo " 🖥️  Web 管理面板 : http://${PUB_IP}:${PORT}"
echo " 👤 后台登录账号 : ${IPTV_ADMIN_USER:-admin}"
echo " 🔑 后台登录密码 : ${IPTV_ADMIN_PASSWORD:-未启用密码}"
echo "------------------------------------------------------------------"
echo " 🔗 主力 M3U 订阅 : http://${PUB_IP}:${PORT}/sub/live.m3u${TK_QUERY}"
echo " 📱 TVBox TXT 源 : http://${PUB_IP}:${PORT}/sub/live.txt${TK_QUERY}"
echo " 📅 EPG 节目单   : http://${PUB_IP}:${PORT}/sub/epg.xml${TK_QUERY}"
echo "------------------------------------------------------------------"
echo " ⚠️  阿里云轻量应用服务器必做一步："
echo "    进入「阿里云轻量控制台 -> 服务器详情 -> 防火墙 -> 添加规则」"
echo "    协议: TCP  |  端口范围: ${PORT}  |  来源: 0.0.0.0/0"
echo "=================================================================="
