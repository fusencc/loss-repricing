#!/usr/bin/env bash
# 低干扰快速测试入口：降低 CPU/磁盘优先级，限制并发核数，减少 WSL 对 Windows 宿主机其他软件的卡顿。
# 用法：
#   bash scripts/test-fast.sh            # 增量后端测试（--testmon）+ 限并发前端测试
#   bash scripts/test-fast.sh full       # 全量并行后端测试（-n 4）+ 限并发前端测试
#   bash scripts/test-fast.sh backend    # 仅增量后端测试
#   bash scripts/test-fast.sh frontend   # 仅前端测试（限制 2 并发）
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

MODE="${1:-incremental}"
WORKERS="${LR_TEST_WORKERS:-4}"
FRONTEND_CONCURRENCY="${LR_FRONTEND_TEST_CONCURRENCY:-2}"

run_low_prio() {
  nice -n 15 ionice -c 3 "$@"
}

run_backend_incremental() {
  echo "[backend] running incremental tests (pytest --testmon)..."
  run_low_prio .venv/bin/pytest --testmon
}

run_backend_full() {
  echo "[backend] running parallel tests (pytest -n ${WORKERS})..."
  run_low_prio .venv/bin/pytest -n "${WORKERS}" --dist loadscope
}

run_frontend() {
  echo "[frontend] running node --test (concurrency=${FRONTEND_CONCURRENCY})..."
  (cd frontend && run_low_prio node --test --test-concurrency="${FRONTEND_CONCURRENCY}" tests/*.test.mjs)
}

case "$MODE" in
  incremental)
    run_backend_incremental
    run_frontend
    ;;
  full)
    run_backend_full
    run_frontend
    ;;
  backend)
    run_backend_incremental
    ;;
  frontend)
    run_frontend
    ;;
  *)
    echo "Unknown mode: $MODE (use: incremental | full | backend | frontend)" >&2
    exit 2
    ;;
esac
