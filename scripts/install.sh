#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "请使用 root 权限运行：sudo bash scripts/install.sh" >&2
  exit 1
fi

command -v uv >/dev/null 2>&1 || {
  echo "未找到 uv，请先安装 uv。" >&2
  exit 1
}

project_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
target=/opt/gpuserver-monitor
config_target=/etc/default/gpuserver-monitor
service_target=/etc/systemd/system/gpuserver-diag.service
logrotate_target=/etc/logrotate.d/gpuserver-diag
stamp=$(date +%Y%m%d-%H%M%S)
candidate="${target}.new-${stamp}"
previous="${target}.previous-${stamp}"

cleanup_candidate() {
  if [[ -d "${candidate}" ]]; then
    rm -rf -- "${candidate}"
  fi
}
trap cleanup_candidate EXIT

install -d -m 0755 "${candidate}/static"
install -m 0755 "${project_root}/gpuserver_monitor.py" "${candidate}/gpuserver_monitor.py"
install -m 0644 "${project_root}/pyproject.toml" "${candidate}/pyproject.toml"
install -m 0644 "${project_root}/uv.lock" "${candidate}/uv.lock"
install -m 0644 "${project_root}/static/index.html" "${candidate}/static/index.html"

install -d -m 0755 /var/cache/uv
(
  cd "${candidate}"
  UV_CACHE_DIR=/var/cache/uv uv sync --frozen --no-dev
  .venv/bin/python -m compileall -q gpuserver_monitor.py
)

install -d -m 0750 /var/log/gpuserver-diag
if [[ ! -f "${config_target}" ]]; then
  install -m 0644 "${project_root}/config/gpuserver-monitor.env.example" "${config_target}"
  echo "已创建配置：${config_target}"
else
  echo "保留现有配置：${config_target}"
fi
install -m 0644 "${project_root}/packaging/systemd/gpuserver-diag.service" "${service_target}"
install -m 0644 "${project_root}/packaging/logrotate/gpuserver-diag" "${logrotate_target}"

if [[ -d "${target}" ]]; then
  mv "${target}" "${previous}"
fi
mv "${candidate}" "${target}"
trap - EXIT

rollback() {
  systemctl stop gpuserver-diag.service || true
  if [[ -d "${target}" ]]; then
    mv "${target}" "${target}.failed-${stamp}"
  fi
  if [[ -d "${previous}" ]]; then
    mv "${previous}" "${target}"
  fi
  systemctl daemon-reload
  systemctl restart gpuserver-diag.service || true
}
trap rollback ERR

systemctl daemon-reload
systemctl enable gpuserver-diag.service
systemctl restart gpuserver-diag.service

port=$(sed -n 's/^GPUSERVER_PORT=//p' "${config_target}" | tail -n 1)
port=${port:-8787}
healthy=0
for _ in {1..20}; do
  if curl -fsS --max-time 2 "http://127.0.0.1:${port}/healthz" >/tmp/gpuserver-monitor-health.json; then
    healthy=1
    break
  fi
  sleep 1
done
[[ "${healthy}" == 1 ]]
systemctl is-active --quiet gpuserver-diag.service

trap - ERR
echo "GPU Server Monitor 已安装。"
echo "程序目录：${target}"
echo "配置文件：${config_target}"
cat /tmp/gpuserver-monitor-health.json
