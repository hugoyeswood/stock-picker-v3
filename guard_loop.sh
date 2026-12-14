#!/bin/bash
# 云端主守卫循环（2026-12-11）—— 由 .github/workflows/guard.yml 调用，也可本地干跑验证
#
# 逻辑：
#   每 45 秒一轮 → 探 VM 心跳（guard_decisions.json.at）
#     VM 新鲜（<4 分钟） → 只旁观，什么都不做（VM 是第一顺位）
#     VM 陈旧/读不到      → 接管：写 guard_lease.json + 推 ntfy 告警（仅首次）+ 跑一轮卖出判定
#   到达 DEADLINE（epoch 秒）或收盘 → 退出
#
# 环境变量：
#   DEADLINE     退出时间（epoch 秒），缺省=现在+10 分钟
#   DRY=1        只判定不写入（传递给 guard_cloud.py --dry）
#   SIM_STALE=1  跳过时钟闸、强制按"VM 陈旧"处理（本地联调用）
#   NO_GIT=1     不提交/推送（本地联调用）
#   CG_TOPIC     ntfy 主题（缺省用内置）
set -u
BASE="$(cd "$(dirname "$0")" && pwd)"
cd "$BASE" || exit 1

DEADLINE="${DEADLINE:-$(( $(date +%s) + 600 ))}"
LEASE_AT=0
ALERTED=0
ITER=0
EXTRA=""
[ "${DRY:-0}" = "1" ] && EXTRA="--dry"

probe() {
  python3 - <<'PY'
import json, urllib.request, datetime, random, os
if os.environ.get('SIM_STALE') == '1':
    print('STALE:sim'); raise SystemExit
now = datetime.datetime.utcnow() + datetime.timedelta(hours=8)
hm = now.hour * 100 + now.minute
if not (915 <= hm <= 1505):
    print('CLOSED'); raise SystemExit
try:
    u = ('https://raw.githubusercontent.com/hugoyeswood/stock-picker-v3/main/'
         'guard_decisions.json?nc=%d' % random.randint(1, 10 ** 9))
    d = json.load(urllib.request.urlopen(u, timeout=12))
    at = datetime.datetime.strptime(str(d.get('at')), '%Y-%m-%d %H:%M:%S')
    gap = (now - at).total_seconds() / 60
    print('FRESH' if gap < 4 else 'STALE:%.0f' % gap)
except Exception:
    print('STALE:na')
PY
}

while [ "$(date +%s)" -lt "$DEADLINE" ]; do
  ITER=$((ITER+1))
  FRESH="$(probe)"
  echo "[$(date -u +%H:%M:%S)] iter=$ITER vm=$FRESH"
  case "$FRESH" in
    CLOSED)
      # 提前启动（cron 前置）或已收盘：9:15 前等到开盘，之后视为收盘退出
      NOWHM=$(TZ=Asia/Shanghai date +%H%M)
      if [ "$NOWHM" -lt 915 ]; then echo "未到 09:15，等待开盘"; sleep 300; continue; fi
      echo "已收盘，退出值守"; break ;;
    FRESH)  sleep 45; continue ;;
  esac

  NOW=$(date +%s)
  if [ $((NOW - LEASE_AT)) -gt 300 ]; then
    python3 - "$FRESH" <<'PY'
import json, sys, datetime
now = datetime.datetime.now()
json.dump({'holder': 'cloud', 'at': now.strftime('%Y-%m-%d %H:%M:%S'),
           'epoch': int(now.timestamp()),
           'reason': sys.argv[1] if len(sys.argv) > 1 else 'vm_stale'},
          open('guard_lease.json', 'w'), ensure_ascii=False, indent=1)
PY
    if [ "${NO_GIT:-0}" != "1" ]; then
      git add guard_lease.json >/dev/null 2>&1 || true
      git -c user.name=guard-bot -c user.email=guard-bot@users.noreply.github.com \
          commit -m "guard lease cloud $(date -u +%FT%TZ)" >/dev/null 2>&1 || true
      git pull --rebase origin main >/dev/null 2>&1 || true
      git push >/dev/null 2>&1 || true
    fi
    LEASE_AT=$NOW
    if [ "$ALERTED" = "0" ]; then
      curl -s -m 10 -H "Title: 云端守卫已接管" -H "Tags: rotating_light" \
        -d "VM 心跳停摆（$FRESH），云端守卫已接管卖出判定 $(date '+%H:%M')" \
        "${CG_TOPIC:-https://ntfy.sh/spv3acc2-u81058-x7k2m9q-5c8e1f3a7d9b2e6f}" >/dev/null || true
      ALERTED=1
    fi
  fi

  # shellcheck disable=SC2086
  timeout 110 python3 guard_cloud.py --once --force $EXTRA || echo "round exit=$?"
  [ "${DRY:-0}" = "1" ] || timeout 60 python3 guard_cloud.py --republish || echo "republish exit=$?"
  sleep 40
done
echo "值守结束，共 $ITER 轮（接管告警 $ALERTED 次）"
