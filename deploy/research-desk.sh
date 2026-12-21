#!/bin/bash
# Supervised by cron. Set priority before Python or numeric libraries start.
set -eu
export CTBOT_MODE=paper LIVE_TRADING_ENABLED=false
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
exec nice -n 19 .venv/bin/ctbot-desk parallel
