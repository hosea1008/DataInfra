#!/usr/bin/env bash
set -euo pipefail

# OBS 配置读取脚本同目录的 .env，同名环境变量优先。
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec bash "$ROOT/manage/run_database_backup.sh" restore "$@"
