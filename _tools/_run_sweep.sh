#!/bin/bash
# 变体扫描：一次进程只跑一个变体，避免内存碎片叠加（本机 4GB）
cd /d/ChanQuant-Dev || exit 1
PY=C:/ProgramData/anaconda3/python.exe
LOG=_tools/_hlpoint_sweep.log
: > "$LOG"
printf '%-22s%9s%6s%8s%7s%7s%9s%7s%6s%7s\n' \
  "变体" "总收益" "期数" "期均" "t值" "胜率" "IC" "IC_t" "截面" "耗时" >> "$LOG"
for i in 0 1 2 3 4 5; do
  HP_VARIANT=$i "$PY" -u _tools/hlpoint_sweep.py >> "$LOG" 2>&1
  echo "  variant $i exit=$?" >> "$LOG"
done
echo DONE >> "$LOG"
