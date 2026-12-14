#!/bin/bash
# 云端主守卫循环 PATCH-37 / 2026-12-14
#
# 背景：旧版（12-11）是"VM 活着就旁观、VM 停摆才接管"。实践发现两个致命缺陷：
#   1) guard_decisions.json 云端自己也写一份（UTC 时间），探针把 UTC 当北京时间，
#      VM 死了也读到"刚更新"的心跳 → 永远不接管。
#   2) 租约走 git commit/push，与 VM 每秒级提交冲突，push 一直失败 → VM 让位逻辑读不到租约。
# 现在改为：云端是唯一写入者（主），VM 只在云端租约过期后接管（备份）。租约走 Contents API。
#
# 环境变量：DEADLINE 退出时刻（epoch 秒）、DRY=1、GH_TOKEN/GITHUB_TOKEN、CG_TOPIC
set -u
BASE="$(cd "$(dirname "$0")" && pwd)"
cd "$BASE" || exit 1

DEADLINE="${DEADLINE:-$(( $(date +%s) + 600 ))}"
ITER=0
ALERTED=0
EXTRA=""
[ "${DRY:-0}" = "1" ] && EXTRA="--dry"
TOKEN="${GH_TOKEN:-${GITHUB_TOKEN:-}}"
export TOKEN

# 读远端租约：新鲜（<180 秒）说明已有云端 job 在值守，本 job 直接退出，避免重复 job 抢账本
lease_probe() {
  python3 - <<'PY'
import json, random, time, urllib.request
u = ('https://raw.githubusercontent.com/hugoyeswood/stock-picker-v3/main/'
     'guard_lease.json?nc=%d' % random.randint(1, 10 ** 9))
try:
    d = json.load(urllib.request.urlopen(u, timeout=10))
    age = time.time() - float(d.get('epoch') or 0)
    print('ACTIVE:%.0f' % age if d.get('holder') == 'cloud' and age < 180 else 'FREE')
except Exception:
    print('FREE')
PY
}

# 推租约（Contents API，不碰 git，避开与 VM 的提交冲突）
push_lease() {
  [ -n "$TOKEN" ] || { echo "lease skip：无 token"; return 0; }
  python3 - "$1" <<'PY'
import base64, json, os, sys, time, urllib.request
tok = os.environ.get('TOKEN') or ''
url = 'https://api.github.com/repos/hugoyeswood/stock-picker-v3/contents/guard_lease.json'
hdr = {'Authorization': 'Bearer ' + tok, 'Accept': 'application/vnd.github+json',
       'Content-Type': 'application/json', 'User-Agent': 'guard-loop/2.0'}
now = time.time()
stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))
txt = json.dumps({'holder': 'cloud', 'at': stamp, 'epoch': int(now),
                  'reason': sys.argv[1] if len(sys.argv) > 1 else 'cloud_primary'},
                 ensure_ascii=False, indent=1)
sha = None
try:
    with urllib.request.urlopen(urllib.request.Request(url + '?ref=main', headers=hdr), timeout=10) as r:
        sha = (json.loads(r.read().decode()) or {}).get('sha')
except Exception:
    pass
body = {'message': 'guard lease ' + stamp,
        'content': base64.b64encode(txt.encode('utf-8')).decode('ascii')}
if sha:
    body['sha'] = sha
try:
    with urllib.request.urlopen(urllib.request.Request(url, data=json.dumps(body).encode('utf-8'),
                                                       headers=hdr, method='PUT'), timeout=15) as r:
        print('lease PUT %s' % r.status)
except Exception as e:
    print('lease PUT fail %s' % e)
PY
}

echo "本轮值守开始，截止 epoch=$DEADLINE"

# 启动抢锁：别的云端 job 正在守，就退出（多个 schedule 同时醒时只留一个）
START_HM=$(TZ=Asia/Shanghai date +%H%M)
if [ "$START_HM" -ge 915 ] && [ "$START_HM" -le 1505 ]; then
  LP="$(lease_probe)"
  echo "启动抢锁 -> $LP"
  case "$LP" in
    ACTIVE:*) echo "已有云端值守在跑（租约 ${LP#ACTIVE:} 秒前），本 job 退出"; exit 0 ;;
  esac
fi

while [ "$(date +%s)" -lt "$DEADLINE" ]; do
  ITER=$((ITER + 1))
  NOWHM=$(TZ=Asia/Shanghai date +%H%M)
  if [ "$NOWHM" -lt 915 ]; then echo "未到 09:15，等待开盘"; sleep 240; continue; fi
  if [ "$NOWHM" -gt 1505 ]; then echo "已收盘，退出值守"; break; fi

  # 云端即主守卫：直接跑一轮卖出判定（脚本自带时段/大盘/闸门）
  push_lease "iter$ITER"
  # shellcheck disable=SC2086
  timeout 110 python3 guard_cloud.py --once --force $EXTRA || echo "round exit=$?"
  if [ $((ITER % 3)) -eq 0 ]; then
    [ "${DRY:-0}" = "1" ] || timeout 60 python3 guard_cloud.py --republish || echo "republish exit=$?"
  fi
  if [ "$ALERTED" = "0" ]; then
    curl -s -m 10 -H "Title: 云端值守已上线" -H "Tags: white_check_mark" \
      -d "云端守卫开始常驻值守 $(TZ=Asia/Shanghai date '+%H:%M')，本机转为备份" \
      "${CG_TOPIC:-https://ntfy.sh/spv3acc2-u81058-x7k2m9q-5c8e1f3a7d9b2e6f}" >/dev/null || true
    ALERTED=1
  fi
  sleep 20
done
echo "值守结束，共 $ITER 轮"
