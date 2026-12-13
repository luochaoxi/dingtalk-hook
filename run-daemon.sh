#!/usr/bin/env bash
# Start (or revive) the DingTalk daemon under its keepalive supervisor.
# Safe to call repeatedly: supervise is single-instance (flock).
set -euo pipefail
cd "$(dirname "$0")"
if [ -f supervisor.pid ] && kill -0 "$(cat supervisor.pid)" 2>/dev/null; then
  exit 0
fi
set -a; [ -f .env ] && . ./.env; set +a
export PYTHONPATH=src
setsid nohup .venv/bin/python -m dingtalk_hook.cli supervise >>daemon.log 2>&1 < /dev/null &
