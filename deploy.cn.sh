#!/usr/bin/env bash
# =============================================================
# Scribe · 一键部署 (Debian / Ubuntu)
#
#   国内线路：
#   bash <(curl -fsSL https://cnb.cool/yll682/scribe/-/git/raw/master/deploy.cn.sh)
#
#   国际线路：
#   bash <(curl -fsSL https://raw.githubusercontent.com/yll682/scribe/master/deploy.sh)
# =============================================================
set -euo pipefail

REPO_URL="https://cnb.cool/yll682/scribe.git"
REPO_URL_CN="https://github.com/yll682/scribe.git"
APP_DIR="/opt/scribe"
APP_USER="scribeapp"
SERVICE_NAME="scribe"
WORKER_SERVICE="scribe-worker"
WORKER_ENV="/etc/scribe-worker.env"
DEFAULT_PORT="38522"

CYAN='\033[0;36m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; BOLD='\033[1m'; NC='\033[0m'
info()  { echo -e "${CYAN}▸${NC} $*"; }
ok()    { echo -e "${GREEN}✓${NC} $*"; }
warn()  { echo -e "${YELLOW}!${NC} $*"; }
die()   { echo -e "${RED}✗ $*${NC}"; exit 1; }

[[ $EUID -ne 0 ]] && die "请以 root 运行：sudo bash <(curl ...)"

# ─────────────────────────────────────────────────────────────
# 主菜单
# ─────────────────────────────────────────────────────────────
main_menu() {
    echo ""
    echo -e "${BOLD}══════════════════════════════════════${NC}"
    echo -e "${BOLD}      Scribe · 部署管理${NC}"
    echo -e "${BOLD}══════════════════════════════════════${NC}"
    echo ""

    local status_line=""
    if systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
        local port; port=$(grep "^SCRIBE_PORT=" "$APP_DIR/.env" 2>/dev/null | cut -d= -f2 || echo "?")
        status_line="${GREEN}● 运行中${NC}（端口 ${port}）"
    elif systemctl is-enabled --quiet "$SERVICE_NAME" 2>/dev/null; then
        status_line="${YELLOW}● 已安装，未运行${NC}"
    else
        status_line="${CYAN}● 未安装${NC}"
    fi
    echo -e "  网站：$status_line"
    if systemctl is-active --quiet "$WORKER_SERVICE" 2>/dev/null; then
        echo -e "  Worker：${GREEN}● 运行中${NC}"
    elif systemctl is-enabled --quiet "$WORKER_SERVICE" 2>/dev/null; then
        echo -e "  Worker：${YELLOW}● 已安装，未运行${NC}"
    else
        echo -e "  Worker：${CYAN}● 未安装${NC}（可选，需要能访问 Google 的机器）"
    fi
    echo ""
    echo -e "  ${BOLD}1)${NC} 安装 / 更新网站"
    echo -e "  ${BOLD}2)${NC} 重启网站"
    echo -e "  ${BOLD}3)${NC} 安装 / 更新 worker（本机，需能访问 Google）"
    echo -e "  ${BOLD}4)${NC} 卸载"
    echo -e "  ${BOLD}5)${NC} 退出"
    echo ""
    echo -en "${BOLD}请选择 [1-5]：${NC} "
    read -r choice
    echo ""

    case "$choice" in
        1) do_install ;;
        2) do_restart ;;
        3) do_install_worker ;;
        4) do_uninstall ;;
        5) exit 0 ;;
        *) die "无效选项：$choice" ;;
    esac
}

# ─────────────────────────────────────────────────────────────
# 安装 / 更新网站
# ─────────────────────────────────────────────────────────────
do_install() {
    local is_update=false
    [[ -d "$APP_DIR/.git" ]] && is_update=true

    PORT="$DEFAULT_PORT"
    PASSWORD=""

    if [[ "$is_update" == false ]]; then
        echo -en "${BOLD}监听端口 [${DEFAULT_PORT}]：${NC} "
        read -r input_port
        PORT="${input_port:-$DEFAULT_PORT}"
        if ! [[ "$PORT" =~ ^[0-9]+$ ]] || (( PORT < 1024 || PORT > 65535 )); then
            die "无效端口：$PORT（范围 1024-65535）"
        fi

        echo -en "${BOLD}网页访问密码（留空则随机生成）：${NC} "
        read -r PASSWORD
        echo ""
    fi

    install_deps
    create_user
    setup_code
    if [[ "$is_update" == false ]]; then
        setup_env
    fi
    setup_systemd
    restart_worker_if_installed
    print_done
}

# worker 装了的话跟着一起重启，否则它会一直跑旧代码（新功能不生效）
restart_worker_if_installed() {
    if systemctl is-enabled --quiet "$WORKER_SERVICE" 2>/dev/null; then
        info "重启 worker（跟着更新代码）..."
        systemctl restart "$WORKER_SERVICE"
        sleep 1
        if systemctl is-active --quiet "$WORKER_SERVICE"; then
            ok "worker 已重启"
        else
            warn "worker 重启失败，日志见下"
            journalctl -u "$WORKER_SERVICE" -n 10 --no-pager || true
        fi
    fi
}

# ─────────────────────────────────────────────────────────────
# 重启网站
# ─────────────────────────────────────────────────────────────
do_restart() {
    if ! systemctl is-enabled --quiet "$SERVICE_NAME" 2>/dev/null; then
        die "服务未安装"
    fi

    info "重启服务..."
    systemctl restart "$SERVICE_NAME"
    restart_worker_if_installed
    sleep 2

    if systemctl is-active --quiet "$SERVICE_NAME"; then
        ok "服务已重启"
        local port; port=$(grep "^SCRIBE_PORT=" "$APP_DIR/.env" 2>/dev/null | cut -d= -f2 || echo "?")
        echo ""
        echo -e "  本机地址：${CYAN}http://127.0.0.1:${port}${NC}"
        local ip; ip=$(hostname -I | awk '{print $1}')
        echo -e "  内网地址：${CYAN}http://${ip}:${port}${NC}"
    else
        journalctl -u "$SERVICE_NAME" -n 20 --no-pager
        die "服务重启失败，日志见上"
    fi
}

# ─────────────────────────────────────────────────────────────
# 安装 / 更新 worker（本机）
# ─────────────────────────────────────────────────────────────
do_install_worker() {
    # 允许在另一台机器上只装 worker：没有代码就先克隆
    if [[ ! -d "$APP_DIR/.git" ]]; then
        info "本机还没有代码，先克隆仓库（只装 worker，不装网站）"
        install_deps
        create_user
        setup_code
    else
        # 已经有代码：也要拉一次最新代码，否则 worker 会一直停在旧版本
        info "检测到已有代码，先更新到最新版本..."
        setup_code
    fi

    local port; port=$(grep "^SCRIBE_PORT=" "$APP_DIR/.env" 2>/dev/null | cut -d= -f2 || echo "$DEFAULT_PORT")
    local server_url="" token="" gemini_key="" proxy=""

    if [[ -f "$WORKER_ENV" ]]; then
        server_url=$(grep "^SCRIBE_SERVER=" "$WORKER_ENV" 2>/dev/null | cut -d= -f2- || true)
        token=$(grep "^SCRIBE_WORKER_TOKEN=" "$WORKER_ENV" 2>/dev/null | cut -d= -f2- || true)
        gemini_key=$(grep "^GEMINI_API_KEY=" "$WORKER_ENV" 2>/dev/null | cut -d= -f2- || true)
        proxy=$(grep "^HTTPS_PROXY=" "$WORKER_ENV" 2>/dev/null | cut -d= -f2- || true)
        info "检测到已有 worker 配置，回车保持原值"
    fi

    echo -e "${CYAN}网站地址填网站所在机器的地址；worker 和网站在同一台机器就填 127.0.0.1${NC}"
    echo -en "${BOLD}网站地址 [http://127.0.0.1:${port}]：${NC} "
    read -r input; server_url="${input:-${server_url:-http://127.0.0.1:${port}}}"
    echo -en "${BOLD}Worker Token（网页「设置 → Worker 接入」里复制）：${NC} "
    read -r input; token="${input:-$token}"
    [[ -z "$token" ]] && die "Worker Token 不能为空"
    echo -en "${BOLD}Gemini API Key（可留空，之后在网页设置里填）：${NC} "
    read -r input; gemini_key="${input:-$gemini_key}"
    echo -en "${BOLD}HTTPS 代理（可留空，例如 http://127.0.0.1:7890）：${NC} "
    read -r input; proxy="${input:-$proxy}"
    echo ""

    info "安装系统依赖（ffmpeg 用于长音频分段）..."
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ffmpeg >/dev/null 2>&1 || warn "ffmpeg 安装失败，长音频将整段上传"

    cat > "$WORKER_ENV" <<EOF
SCRIBE_SERVER=${server_url}
SCRIBE_WORKER_TOKEN=${token}
GEMINI_API_KEY=${gemini_key}
HTTPS_PROXY=${proxy}
EOF
    chmod 600 "$WORKER_ENV"

    local svc_file="/etc/systemd/system/${WORKER_SERVICE}.service"
    cat > "$svc_file" <<EOF
[Unit]
Description=Scribe 转写 worker
After=network.target

[Service]
Type=simple
User=${APP_USER}
WorkingDirectory=${APP_DIR}
EnvironmentFile=${WORKER_ENV}
ExecStart=/usr/bin/python3 ${APP_DIR}/worker.py
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload
    systemctl enable --quiet "$WORKER_SERVICE"
    systemctl restart "$WORKER_SERVICE"
    sleep 2
    if systemctl is-active --quiet "$WORKER_SERVICE"; then
        ok "worker 已启动并设为开机自启"
        echo -e "  查看日志：${YELLOW}journalctl -u ${WORKER_SERVICE} -f${NC}"
    else
        journalctl -u "$WORKER_SERVICE" -n 20 --no-pager
        die "worker 启动失败，日志见上"
    fi
}

# ─────────────────────────────────────────────────────────────
# 卸载
# ─────────────────────────────────────────────────────────────
do_uninstall() {
    if ! systemctl is-enabled --quiet "$SERVICE_NAME" 2>/dev/null \
       && ! systemctl is-enabled --quiet "$WORKER_SERVICE" 2>/dev/null \
       && [[ ! -d "$APP_DIR" ]]; then
        die "未检测到已安装的实例"
    fi

    echo -e "${RED}此操作将删除服务和所有数据（包括任务、文字稿、总结、设置里的 API Key）！${NC}"
    echo -en "${BOLD}确认卸载？输入 yes 继续：${NC} "
    read -r confirm
    [[ "$confirm" != "yes" ]] && { info "已取消"; exit 0; }

    echo ""
    info "停止并删除 systemd 服务..."
    for svc in "$WORKER_SERVICE" "$SERVICE_NAME"; do
        systemctl stop  "$svc" 2>/dev/null || true
        systemctl disable "$svc" 2>/dev/null || true
        rm -f "/etc/systemd/system/${svc}.service"
    done
    systemctl daemon-reload

    info "删除 worker 配置..."
    rm -f "$WORKER_ENV"

    info "删除应用目录 $APP_DIR..."
    rm -rf "$APP_DIR"

    info "删除系统用户 $APP_USER..."
    userdel "$APP_USER" 2>/dev/null || true

    echo ""
    ok "卸载完成"
}

# ─────────────────────────────────────────────────────────────
# 各步骤函数
# ─────────────────────────────────────────────────────────────
install_deps() {
    info "更新软件包列表..."
    apt-get update -qq
    info "安装系统依赖..."
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git python3
    ok "依赖就绪"
}

create_user() {
    if id "$APP_USER" &>/dev/null; then
        info "用户 $APP_USER 已存在"
    else
        useradd --system --no-create-home --shell /usr/sbin/nologin "$APP_USER"
        ok "用户 $APP_USER 创建完成"
    fi
}

setup_code() {
    git config --global --add safe.directory "$APP_DIR" 2>/dev/null || true
    # 国内网络 HTTP/2 不稳定，强制用 HTTP/1.1
    git config --global http.version HTTP/1.1 2>/dev/null || true

    if [[ -d "$APP_DIR/.git" ]]; then
        info "拉取最新代码..."
        local branch
        branch=$(git -C "$APP_DIR" symbolic-ref --short HEAD 2>/dev/null || true)
        [[ -z "$branch" ]] && branch=master
        if ! git -C "$APP_DIR" fetch origin 2>/dev/null; then
            info "直连失败，尝试国际线路（GitHub）..."
            git -C "$APP_DIR" remote set-url origin "$REPO_URL_CN"
            git -C "$APP_DIR" fetch origin
            git -C "$APP_DIR" remote set-url origin "$REPO_URL"
        fi
        git -C "$APP_DIR" reset --hard "origin/${branch}"
    else
        info "克隆仓库..."
        if ! git clone "$REPO_URL" "$APP_DIR" 2>/dev/null; then
            info "直连失败，尝试国际线路（GitHub）..."
            git clone "$REPO_URL_CN" "$APP_DIR"
        fi
    fi
    ok "代码就绪"
}

setup_env() {
    local env_file="$APP_DIR/.env"
    info "生成 .env..."
    local password="$PASSWORD"
    if [[ -z "$password" ]]; then
        password=$(python3 -c "import secrets; print(secrets.token_urlsafe(12))")
    fi
    cat > "$env_file" <<EOF
SCRIBE_PASSWORD=${password}
SCRIBE_PORT=${PORT}
SCRIBE_HOST=127.0.0.1
SCRIBE_DATA=${APP_DIR}/data
EOF
    chmod 600 "$env_file"
    ok ".env 已生成（访问密码：${password}）"
}

setup_systemd() {
    mkdir -p "$APP_DIR/data"
    chown "$APP_USER:$APP_USER" "$APP_DIR/data"
    chmod 750 "$APP_DIR/data"

    info "配置 systemd 服务..."
    local svc_file="/etc/systemd/system/${SERVICE_NAME}.service"
    cat > "$svc_file" <<EOF
[Unit]
Description=Scribe 音视频转写与总结
After=network.target

[Service]
Type=simple
User=${APP_USER}
WorkingDirectory=${APP_DIR}
EnvironmentFile=${APP_DIR}/.env
ExecStart=/usr/bin/python3 ${APP_DIR}/server.py
Restart=always
RestartSec=3
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
    chown root:root "$APP_DIR"
    chmod 755 "$APP_DIR"
    chown "$APP_USER:$APP_USER" "$APP_DIR/.env"

    systemctl daemon-reload
    systemctl enable --quiet "$SERVICE_NAME"
    systemctl restart "$SERVICE_NAME"
    sleep 2
    if systemctl is-active --quiet "$SERVICE_NAME"; then
        ok "服务已启动并设为开机自启"
    else
        journalctl -u "$SERVICE_NAME" -n 20 --no-pager
        die "服务启动失败，日志见上"
    fi
}

print_done() {
    local port; port=$(grep "^SCRIBE_PORT=" "$APP_DIR/.env" | cut -d= -f2)
    local ip;   ip=$(hostname -I | awk '{print $1}')
    echo ""
    echo -e "${GREEN}══════════════════════════════════════${NC}"
    echo -e "${GREEN}  完成！${NC}"
    echo -e "  本机地址：${CYAN}http://127.0.0.1:${port}${NC}"
    echo -e "  内网地址：${CYAN}http://${ip}:${port}${NC}"
    echo ""
    echo -e "  查看日志：${YELLOW}journalctl -u ${SERVICE_NAME} -f${NC}"
    echo -e "  配置文件：${YELLOW}${APP_DIR}/.env${NC}"
    echo -e "  下一步：打开网页 → 设置里填 Gemini Key 和总结模型 → 再运行本脚本选 3 装 worker"
    echo -e "${GREEN}══════════════════════════════════════${NC}"
    echo ""
}

# ─────────────────────────────────────────────────────────────
main_menu
