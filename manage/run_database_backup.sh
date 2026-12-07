#!/usr/bin/env bash
set -euo pipefail
umask 077
root_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
mode="$1"
shift
log_dir="${DB_BACKUP_LOG_DIR:-$root_dir/log/database}"
mkdir -p "$log_dir"
log_file="$log_dir/${mode}_$(date +%Y%m%d_%H%M%S)_$$.log"
run_task() {
    if [[ "${1:-}" == --help || "${1:-}" == -h ]]; then
        python3 "$root_dir/manage/database_backup.py" "$mode" --help
        return
    fi
    if (( EUID != 0 )); then echo "请在 Docker 宿主机以 root 运行。"; return 1; fi
    local py="${DB_BACKUP_PYTHON:-python3}"
    if ! "$py" -c 'import obs' >/dev/null 2>&1; then
        local venv_dir="${XDG_CACHE_HOME:-$HOME/.cache}/datainfra-obs-venv"
        if [[ ! -x "$venv_dir/bin/python" ]]; then
            echo "首次运行，创建 OBS SDK 专用 Python 环境。"
            "$py" -m venv "$venv_dir"
        fi
        py="$venv_dir/bin/python"
        if ! "$py" -c 'import obs' >/dev/null 2>&1; then
            "$py" -m pip install --quiet --disable-pip-version-check 'esdk-obs-python==3.26.6'
        fi
    fi
    "$py" -u "$root_dir/manage/database_backup.py" "$mode" "$@"
}
echo "[$(date -Is)] $mode 开始，日志 $log_file" | tee "$log_file"
# Give transient progress frames their own terminal descriptor, outside tee.
unset DATAINFRA_PROGRESS_FD
if [[ -t 1 ]]; then
    exec 3>&1
    export DATAINFRA_PROGRESS_FD=3
fi
# Pipeline in a subshell with errexit keeps installer errors from being masked.
set +e
( set -e; run_task "$@" ) 2>&1 | tee -a "$log_file"
status_codes=("${PIPESTATUS[@]}")
set -e
rc=${status_codes[0]}
if (( rc == 0 )); then rc=${status_codes[1]}; fi
if (( rc == 0 )); then result=成功; else result=失败; fi
echo "[$(date -Is)] $mode $result，退出码 $rc，总耗时 ${SECONDS}s，日志 $log_file" | tee -a "$log_file"
exit "$rc"
