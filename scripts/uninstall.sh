#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "请使用 root 权限运行：sudo bash scripts/uninstall.sh" >&2
  exit 1
fi

purge=0
case "${1:-}" in
  "") ;;
  --purge) purge=1 ;;
  *)
    echo "用法：sudo bash scripts/uninstall.sh [--purge]" >&2
    exit 2
    ;;
esac

systemctl disable --now gpuserver-diag.service 2>/dev/null || true

rm -f -- /etc/systemd/system/gpuserver-diag.service
rm -f -- /etc/default/gpuserver-monitor
rm -f -- /etc/logrotate.d/gpuserver-diag
rm -rf -- /opt/gpuserver-monitor
systemctl daemon-reload
systemctl reset-failed gpuserver-diag.service 2>/dev/null || true

if [[ "${purge}" == 1 ]]; then
  rm -rf -- /var/log/gpuserver-diag
  echo "已删除程序、服务、配置和诊断日志。"
else
  echo "已删除程序、服务和配置。诊断日志仍保留在 /var/log/gpuserver-diag。"
fi
