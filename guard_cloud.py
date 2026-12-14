#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
云端止损守卫 (cloud guard)

目的：手机页面关闭时，前端的 autoTick 会完全停摆，止盈止损失效。
本脚本在云主机上按分钟级独立运行，套用与前端 autoTick 完全相同的卖出判定口径，
把卖单直接写进 ntfy 云端账本，手机开不开都不影响止损。

设计约束：
- 只做卖出，不做买入（买入仍由手机端负责，避免重复建仓）
- 卖出判定与前端顺序一致：止盈 → 止损 → 尾盘锁利 → 微利锁 → 尾盘保本 → 周五清仓(2026-11-26 起默认关闭) → 持有满1日
- 需连续 N 轮满足同一条件才执行（等价于前端 confirmSig 的 2 秒确认，防抖动）
- 每轮先 pull 最新云端快照再判定，已卖出的不会重复卖
- 三条尾盘锁利默认关闭，可在 guard_config.json 里打开

用法：
  python3 cloud_guard.py --once      # 跑一轮
  python3 cloud_guard.py --dry       # 只判定不写入
  python3 cloud_guard.py --loop      # 常驻，每 60 秒一轮
"""
import io, json, os, sys, time, datetime, urllib.request, base64

# 2026-12-14 PATCH-36：TZ 强制北京时间。GitHub Actions runner 默认 UTC，
# 会让 guard_decisions.json 的 at 写成 UTC（差 8 小时），心跳判据被误读成"停摆 8 小时"。
os.environ['TZ'] = 'Asia/Shanghai'
try:
    time.tzset()
except Exception:
    pass

# 直连 opener（空 ProxyHandler），见 http_get 注释
_OPENER_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))

TOPIC = os.environ.get('CG_TOPIC', 'https://ntfy.sh/spv3acc2-u81058-x7k2m9q-5c8e1f3a7d9b2e6f')
# 2026-11-19 PATCH-08：默认改为 raw 实时源。原 Pages 静态站有 60~90s 重建延迟，
# 守卫在延迟窗口内读到的还是回滚前的旧账本(37笔)，会判定云端被回滚并反推 37 笔 → 死循环。
LEDGER_URL = os.environ.get('CG_LEDGER', 'https://raw.githubusercontent.com/hugoyeswood/stock-picker-v3/main/ledger.json')
OWNER = 'ds25jve'
# 2026-12-14 PATCH-36：区分心跳来源（云端 runner 与 VM 跑同一份代码，靠这个字段仲裁）
SRC = 'cloudguard-action' if os.environ.get('GITHUB_ACTIONS') == 'true' else 'cloudguard-vm'

BASE = os.path.dirname(os.path.abspath(__file__))
_SYNC_HOLD = {'at': 0}
CFG_PATH = os.path.join(BASE, 'guard_config.json')
PEND_PATH = os.path.join(BASE, 'guard_pending.json')
STATE_PATH = os.path.join(BASE, 'guard_state.json')
LOG_PATH = os.path.join(BASE, 'cloud_guard.log')
DEC_PATH = os.path.join(BASE, 'guard_decisions.json')
DEC_PUSH_PATH = 'guard_decisions.json'   # 推到 V3 仓库根，供页面读取（一套规则）
GH_ENV = '/home/user/.doubao/github-creds/gh.env'
GH_REPO = 'hugoyeswood/stock-picker-v3'
_DRY = {'on': False}
PEAKS_PATH = os.path.join(BASE, 'peaks.json')
PEAKS_URL = 'https://raw.githubusercontent.com/hugoyeswood/stock-picker-v3/main/peaks.json'
_PEAKS = {'at': 0.0, 'items': {}, 'last_push': 0.0}


def load_cloud_peaks():
    """2026-12-08：峰值上云（peaks.json），换设备/清缓存不丢，Actions 兜底同源"""
    if time.time() - _PEAKS['at'] < 120 and _PEAKS['items']:
        return _PEAKS['items']
    items = {}
    try:
        items = json.load(io.open(PEAKS_PATH, encoding='utf-8')).get('items') or {}
    except Exception:
        pass
    try:
        r = http_get(PEAKS_URL + '?nc=%d' % int(time.time()), timeout=10)
        j = json.loads(r) if isinstance(r, (str, bytes)) else {}
        cl = j.get('items') or {}
        for k, v in cl.items():
            if float(v or 0) > float(items.get(k) or 0):
                items[k] = v
    except Exception:
        pass
    _PEAKS['items'] = items
    _PEAKS['at'] = time.time()
    return items


def save_cloud_peaks(peaks):
    try:
        io.open(PEAKS_PATH, 'w', encoding='utf-8').write(json.dumps(
            {'updated': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
             'source': 'cloud_guard', 'items': peaks}, ensure_ascii=False))
    except Exception as e:
        log('peaks 本地写失败：%s' % e)
    try:
        old = _PEAKS['items'] or {}
        changed = any(float(peaks.get(k) or 0) > float(old.get(k) or 0) + 1e-9 for k in peaks)
        if changed and not _DRY['on'] and time.time() - _PEAKS['last_push'] > 120 and _gh_token():
            txt = io.open(PEAKS_PATH, encoding='utf-8').read()
            gh_put_content('peaks.json', txt, 'peaks auto %s' % datetime.datetime.now().strftime('%m-%d %H:%M'))
            _PEAKS['last_push'] = time.time()
            _PEAKS['items'] = dict(peaks)
            _PEAKS['at'] = time.time()
    except Exception as e:
        log('peaks 推送失败：%s' % e)


DEFAULTS = {
    "enable": True,
    "rules": {
        "take_profit": True, "stop_loss": True, "friday_close": False, "hold_one_day": True,
    },
    "confirm_rounds": 2,
    "heartbeat_min": 10,
    "session": {"start_hm": 935, "end_hm": 1450},
}


def log(msg):
    line = '[%s] %s' % (datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), msg)
    print(line)
    try:
        with io.open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def cfg():
    c = json.loads(json.dumps(DEFAULTS))
    try:
        raw = json.load(io.open(CFG_PATH, encoding='utf-8'))
        for k, v in raw.items():
            if isinstance(v, dict) and isinstance(c.get(k), dict):
                c[k].update(v)
            else:
                c[k] = v
    except Exception as e:
        log('config read fail, use defaults: %s' % e)
    return c


def http_get(url, timeout=25, headers=None):
    """2026-11-26 修：本机全局 http(s)_proxy 会把 ntfy.sh / 东财打成 502、Tunnel 断连，
    导致守卫读不到云端账本（看见 33 笔旧账本 → ROLLBACK 拦截 → 守卫空转）。
    改为**先直连**、失败再走代理。"""
    hdr = {'User-Agent': 'cloudguard/1.0'}
    if headers:
        hdr.update(headers)
    req = urllib.request.Request(url, headers=hdr)
    try:
        with _OPENER_DIRECT.open(req, timeout=timeout) as r:
            return r.read()
    except Exception:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()


def _body_n(body):
    try:
        n = len(trades_val(body['d'].get('myTrades')))
        if body['d'].get('tc'):
            n = max(n, int(body['d']['tc']))
        return n
    except Exception:
        return 0


def _ledger_snapshot(now_ms):
    """GitHub ledger.json 兜底：ntfy 消息超 4KB 被静默丢弃时，守卫仍能读到权威账本。
    2026-11-26 修：raw.githubusercontent 走代理常 502，改为 raw -> Pages -> API 三路轮询，
    否则守卫读到的永远是旧账本、随后被 ROLLBACK 闸门拦住（10:08 就发生过一次）。"""
    urls = [LEDGER_URL,
            'https://hugoyeswood.github.io/stock-picker-v3/ledger.json',
            'https://api.github.com/repos/hugoyeswood/stock-picker-v3/contents/ledger.json?ref=main']
    tok = _gh_token()
    cands = []
    for i, u in enumerate(urls):
        # 2026-11-27 修：API 源未带 token 必吃 60/hr 匿名限额的 403（刷屏 WARN），无 token 直接跳过
        if i == 2 and not tok:
            continue
        try:
            hd = {'Authorization': 'Bearer ' + tok} if (i == 2 and tok) else None
            raw = http_get(u + ('&' if '?' in u else '?') + 'nc=' + str(int(time.time() * 1000)), 20, headers=hd)
            b = json.loads(raw) if i < 2 else json.loads(
                base64.b64decode(json.loads(raw).get('content') or '').decode('utf-8'))
            if isinstance(b, dict) and 'd' in b and b.get('at', 0) <= now_ms + 120000 and str(b.get('lock')) != '0':
                cands.append((i, _body_n(b), int(b.get('at') or 0), b))
        except Exception as e:
            log('ledger fallback fail #%d: %s' % (i, e))
    if not cands:
        return None
    # 三源各自可能有 CDN 缓存时差：取交易笔数最多、同笔数取最新时戳的那一份
    best = sorted(cands, key=lambda x: (x[1], x[2]))[-1]
    log('ledger 候选源 %s -> 采用 #%d trades=%d'
        % ([(x[0], x[1]) for x in cands], best[0], best[1]))
    # PATCH-22（2026-12-10 09:40）：GitHub ledger.json 是唯一权威账本，标记 canonical=1，
    # 避免一条更旧的 canonical 快照（ntfy 4KB 溢出后停在卖出前）压过真实流水，
    # 导致已清仓的票被反复判定止损、持仓卡复活幽灵仓。
    try:
        best[3].setdefault('d', {})['canonical'] = 1
    except Exception:
        pass
    return best[3]


def _pick_best(a, b, now_ms):
    if a is None:
        return b
    if b is None:
        return a
    # 2026-11-30 PATCH-18：人工结转的权威账本（d.canonical=1）优先于一切自动快照。
    # 当日事故：守卫反复把 lastGood（含重复买入的 20 笔）回灌 ntfy，压掉 5 笔权威账本，
    # 导致持仓里复活已清仓的贝因美、现金虚高 460 元。
    def _cn(x):
        return 1 if (x.get('d') or {}).get('canonical') else 0
    ca2, cb2 = _cn(a), _cn(b)
    if cb2 and not ca2:
        return b
    if ca2 and not cb2:
        return a
    # 2026-11-19 PATCH-08：结转快照(compact=1)优先。
    # 原规则「笔数最多者胜」在 PATCH-06 账本结转后失效：结转把 37 笔压到 10 笔，
    # 于是 ntfy 上的旧 37 笔快照永远压过新的 10 笔 → 守卫判定"云端被回滚"→ 反复反推 37 笔 → 死循环。
    def _c(x):
        v = x.get('compact')
        return 1 if (v is True or str(v) in ('1', 'true', 'True')) else 0
    ca, cb = _c(a), _c(b)
    # 2026-12-09 PATCH-19：先把「真实笔数」比掉，再让 compact 做同笔数时的格式优先。
    # 事故：10:34 青龙买入后，一条 10:29 的 17 笔 compact 快照（budget 3584.09）
    # 因 compact 标记压过 GitHub 上 18 笔的非 compact 账本，本地被回滚、holdings 少一只。
    def _eff(x):
        d = x.get('d') or {}
        try:
            n = len(trades_val(d.get('myTrades')))
        except Exception:
            n = 0
        try:
            n = max(n, int(parse_val(d.get('tc'), 0) or 0))
        except Exception:
            pass
        return n
    ea, eb = _eff(a), _eff(b)
    if ea != eb:
        return b if eb > ea else a
    if cb and not ca:
        return b
    if ca and not cb:
        return a
    if ca and cb:
        return b if b.get('at', 0) > a.get('at', 0) else a
    na, nb = _body_n(a), _body_n(b)
    if nb > na or (nb == na and b.get('at', 0) > a.get('at', 0)):
        return b
    return a


def pull_snapshot():
    """取云端最新的 master 快照，过滤未来时戳。
    窗口自适应：手机端长时间不通时 1h 窗口会空，逐级放大到 24h；
    ntfy 与 GitHub ledger.json 双源，按交易笔数（并列取最新时戳）择优。"""
    now_ms = time.time() * 1000
    best = None
    for win in ('1h', '6h', '12h', '24h'):
        try:
            raw = http_get(TOPIC + '/json?poll=1&since=' + win, 30).decode('utf-8', 'ignore')
        except Exception as e:
            log('pull fail (%s): %s' % (win, e))
            continue
        best = _pick_best(best, _pick_master(raw, now_ms), now_ms)
    lg = _ledger_snapshot(now_ms)
    if lg:
        log('ledger.json 候选 trades=%d' % _body_n(lg))
    best = _pick_best(best, lg, now_ms)
    if best:
        log('snapshot picked trades=%d budget=%.2f' % (_body_n(best), float(best['d'].get('myBudget') or 0)))
        return best
    return None


def _pick_master(raw, now_ms):
    best = None
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            m = json.loads(line)
        except Exception:
            continue
        if m.get('event') != 'message':
            continue
        try:
            body = json.loads(m.get('message', ''))
        except Exception:
            continue
        if not isinstance(body, dict) or 'd' not in body:
            continue
        at = body.get('at') or 0
        if at > now_ms + 120000:      # 未来时戳一律丢弃
            continue
        if str(body.get('lock')) == '0':   # 页面上报正常不带 lock 字段，仅从属设备显式置 0
            continue
        # 交易笔数优先（账本追加型，条数只会增）：防止「推得更晚但更旧」的设备把权威账本压掉
        try:
            n = len(trades_val(body['d'].get('myTrades')))
            if body['d'].get('tc'):
                n = max(n, int(body['d']['tc']))
        except Exception:
            n = 0
        best_n = 0
        if best is not None:
            try:
                best_n = len(trades_val(best['d'].get('myTrades')))
                if best['d'].get('tc'):
                    best_n = max(best_n, int(best['d']['tc']))
            except Exception:
                best_n = 0
        # 2026-11-19 PATCH-08b：结转快照(compact=1)优先，再比笔数。
        # 原逻辑在这里又按「笔数多」选了一遍（绕过 _pick_best），导致 compact 10 笔
        # 在 ntfy 源内输给旧 37 笔，守卫永远看不到结转结果。
        def _ck(x):
            v = (x or {}).get('compact')
            return 1 if (v is True or str(v) in ('1', 'true', 'True')) else 0
        c_new, c_old = _ck(body), _ck(best)
        # 2026-11-30 PATCH-18b：d.canonical=1 的人工权威账本压倒一切（含笔数多的回灌快照）
        cn_new = 1 if body['d'].get('canonical') else 0
        cn_old = 1 if (best and best.get('d', {}).get('canonical')) else 0
        if cn_new > cn_old:
            body['_n'] = n
            best = body
            continue
        if cn_new < cn_old:
            continue
        if (best is None or c_new > c_old
                or (c_new == c_old and (n > best_n or (n == best_n and at > (best.get('at') or 0))))):
            body['_n'] = n
            best = body
    return best


def calc_fee(amount, kind):
    """与前端 calcFee 完全一致的费率：佣金 max(0.025%,5元) + 过户费 0.002% + 卖出印花税 0.1%"""
    comm = max(amount * 0.00025, 5.0)
    trans = amount * 0.00002
    stamp = amount * 0.001 if kind == 'sell' else 0.0
    return comm + trans + stamp


def calc_cash(d, trades):
    """按成交流水推算可用资金：本金 + 卖出回款 - 买入支出。

    2026-12-07 PATCH-11（资金安全）：改为持仓校验重放——超卖记录一律跳过。
    原实现无条件累加卖出回款，守卫把 13:48:16 的重复卖单（盛达资源 100 股 @25.68，
    与 13:45:20 同名同价同量）当成真成交，可用资金从 8506.30 凭空涨到 11067.99，
    并据错误流水回写账本、推 holdings（普利特已清仓却仍显示持仓 200 股）。
    """
    try:
        from sync_holdings_v3 import replay as _replay
        _pos, _cash, _ = _replay(trades or [])
        p0 = float(parse_val(d.get('myPrincipal'), 10000) or 10000)
        if abs(p0 - 10000) > 0.01:
            _cash = _cash - 10000 + p0
        return round(_cash, 2)
    except Exception as _e:
        log('calc_cash replay fallback: %s' % _e)
    p0 = float(parse_val(d.get('myPrincipal'), 10000) or 10000)
    buy = sell = 0.0
    for t in trades or []:
        # 2026-11-19 PATCH-10：结转记录(adjust)直接把净现金贡献并入起点本金。
        # 缺这一行，守卫会把 compact 后的账本重算成 5370.22（页面 4891.11），
        # 触发 CASH DRIFT 后又把资金按错误流水纠正，两端继续对不上。
        if t.get('type') == 'adjust':
            try:
                p0 += float(t.get('delta') or 0)
            except Exception:
                pass
            continue
        try:
            q = float(t.get('qty') or 0)
            pr = float(t.get('price') or 0)
            amt = float(t.get('amount') or round(q * pr, 2))
        except Exception:
            continue
        # 2026-11-23：账本记录里的真实 fee 优先（券商实收），缺失才用模型估算；
        # 模型在 11-20 两笔卖出上多算 1.80，会让守卫把可用资金判成 9420.80 而非 9422.60
        try:
            _f = t.get('fee')
            _f = float(_f) if _f is not None and str(_f) != '' else None
        except Exception:
            _f = None
        if _f is not None and _f <= 0:
            _f = None
        if t.get('type') == 'sell' or (t.get('type') is None and t.get('reason')):
            sell += amt - (_f if _f is not None else calc_fee(amt, 'sell'))
        else:
            buy += amt + (_f if _f is not None else calc_fee(amt, 'buy'))
    return round(p0 + sell - buy, 2)


def reconcile_cash(d, trades, budget, auto_push=False):
    """闸门 C：可用资金必须等于流水推算值。
    budget 是各客户端独立写入的字段，重复卖出/旧快照回滚都会把它写漂，
    从而让总资产凭空虚增；这里一律以成交流水为准回写。"""
    try:
        cash = calc_cash(d, trades)
    except Exception as e:
        log('cash calc fail: %s' % e)
        return budget
    if abs(cash - float(budget or 0)) <= 1:
        return budget
    log('CASH DRIFT 账本%.2f -> 流水%.2f（差额%+.2f），按流水纠正'
        % (float(budget or 0), cash, cash - float(budget or 0)))
    if auto_push:
        d['myBudget'] = str(cash)
        try:
            push_snapshot(d, time.time() * 1000)
            log('cash corrected snapshot pushed')
        except Exception as e:
            log('cash correct push fail: %s' % e)
    return cash


def _pack_body(d, at_ms):
    return json.dumps({"v": 1, "at": int(at_ms), "src": SRC, "lock": 1, "owner": OWNER, "compact": 1, "d": d},
                      ensure_ascii=False, separators=(',', ':'))


# ntfy 单条消息硬上限 4096B，超了服务端仍回 200 但消息不入库（2026-11-18 已踩坑：
# 18 笔账本 4.5KB 被静默丢弃，导致回滚闸门永远读到旧的 15 笔账本）
MSG_LIMIT = 3900
_TRADE_KEYS = ('type', 'code', 'name', 'price', 'qty', 'amount', 'fee', 'time', 'auto', 'reason')


def norm_trades(trs):
    """账本规范化（2026-11-23 补丁）：type 缺失但 qty>0 且无卖出理由 → 视为 buy；缺 amount 补齐。
    防止历史脏记录（3 笔空 type 买入）导致“卖出透支”误判。"""
    out = []
    for t in (trs or []):
        if not isinstance(t, dict):
            continue
        if not t.get('type'):
            try:
                q = float(t.get('qty') or 0)
            except Exception:
                q = 0
            if q > 0 and not (t.get('reason') or t.get('sellReason')):
                t['type'] = 'buy'
        if t.get('type') in ('buy', 'sell') and t.get('amount') is None:
            try:
                t['amount'] = round(float(t['price']) * int(t['qty']), 2)
            except Exception:
                pass
        out.append(t)
    # 2026-11-30 去重（PATCH-17）：ntfy 与 ledger.json 双源合并、压缩账本重复回写，
    # 会把同一笔买入写成两条 → 持仓翻倍、现金转负（当日实测 725 变 800 股、cash -4479）。
    # 同一 (type, code, qty, price, amount, 时间) 只保留一条；时间按 到分钟 归一。
    import re as _re
    def _tk(x):
        s = str(x.get('time') or x.get('ts') or '')
        n = _re.findall(r'\d+', s)
        if n and len(n[0]) <= 2:
            n = ['2026'] + n
        hm = tuple(int(i) for i in n[:5])
        return (x.get('type') or '', x.get('code') or '', int(float(x.get('qty') or 0)),
                round(float(x.get('price') or 0), 3), round(float(x.get('amount') or 0), 2), hm)
    seen = set(); uniq = []
    for t in out:
        # adjust（无 code，资金结转）不舍并：两条 -462.8 都是真实结转，合并会让现金虚高
        if not t.get('code'):
            # 2026-12-09 加固：同额、同时间（到分钟）的 adjust 重复结转只留一条。
            # 历史事故：2026-11-16 同一笔 -71.60 被记了两次，现金凭空少 71.60。
            # 注意：不同额的真实结转（如 -462.8 与 -1026.94）照常保留。
            try:
                _d = round(float(t.get('delta') or 0), 2)
            except Exception:
                _d = 0.0
            _tm = str(t.get('time') or '')[:14]
            k = ('ADJ', _d, _tm)
            if k in seen:
                continue
            seen.add(k); uniq.append(t)
            continue
        k = _tk(t)
        if k in seen:
            continue
        seen.add(k); uniq.append(t)
    return uniq


def _compact_trade(t, level=1):
    """云端账本单笔瘦身：只保留资金重放必需字段。
    level=1 保留 name/amount；level=2 再丢掉 name 与 amount（金额可用 price*qty 还原，
    名称由前端按代码反查），用于账本接近 4KB 时避免消息被 ntfy 静默丢弃。"""
    tm = str(t.get('time') or '').replace('2026/', '')[:14]
    # PATCH-20261124：adjust 结转记录必须保留 delta。原先被精简成无 delta 的空壳，
    # 页面 replay 会把 11-16 结转(-462.80) 与 11-23 补记(-3.57) 都当 0，可用资金虚高 466.37。
    if t.get('type') == 'adjust':
        return {'type': 'adjust', 'delta': t.get('delta') or 0, 'time': tm}
    out = {'type': t.get('type'), 'code': t.get('code'), 'price': t.get('price'),
           'qty': t.get('qty'), 'fee': t.get('fee'), 'time': tm, 'auto': t.get('auto')}
    if level >= 3:
        # PATCH-22（2026-12-09）：21 笔时二级瘦身仍有 4378 B > ntfy 4KB 上限，
        # 消息被静默丢弃 → 新账本从未到达云端，页面一直回落到 18 笔旧口径。
        if not out.get('auto'):
            out.pop('auto', None)
    if level >= 4:
        out.pop('auto', None)
    # 2026-11-24 修：瘦身时把 reason 丢了 → 页面交易记录里出现「无权据的自动卖出」
    # （14:40:49 依顿 6分清仓那笔即此）。卖出依据是用户「所有买卖靠数据分析」的硬要求，必须保留。
    _r = t.get('reason') or t.get('sellReason')
    if _r:
        out['reason'] = str(_r)[:(8 if level >= 4 else (14 if level >= 3 else 40))]
    if level == 1:
        out['name'] = t.get('name')
        out['amount'] = t.get('amount')
    return out


_DEC_LAST = {'sig': None, 'at': 0}


def _gh_token():
    t = os.environ.get('GH_TOKEN') or ''
    if t:
        return t
    try:
        for ln in io.open(GH_ENV, encoding='utf-8'):
            s2 = ln.strip()
            if s2.startswith('export '):
                s2 = s2[7:]
            if s2.startswith('GH_TOKEN'):
                return s2.split('=', 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ''


def gh_put_content(path, text, msg):
    if _DRY['on']:
        log('gh_put(dry) 跳过 %s' % path)
        return {'dry': True}
    """PUT 一个小文件到 V3（Contents API）。失败只记日志，不影响守卫主流程。"""
    tok = _gh_token()
    if not tok:
        log('gh_put skip %s：无 GH_TOKEN' % path)
        return False
    url = 'https://api.github.com/repos/%s/contents/%s' % (GH_REPO, path)
    hdr = {'Authorization': 'Bearer ' + tok, 'Accept': 'application/vnd.github+json',
           'Content-Type': 'application/json', 'User-Agent': 'cloudguard/1.0'}
    sha = None
    try:
        req = urllib.request.Request(url + '?ref=main', headers=hdr)
        with urllib.request.urlopen(req, timeout=12) as r:
            sha = (json.loads(r.read().decode('utf-8')) or {}).get('sha')
    except Exception:
        pass
    body = {'message': msg, 'content': base64.b64encode(text.encode('utf-8')).decode('ascii')}
    if sha:
        body['sha'] = sha
    try:
        req = urllib.request.Request(url, data=json.dumps(body).encode('utf-8'),
                                     headers=hdr, method='PUT')
        with urllib.request.urlopen(req, timeout=15) as r:
            log('gh_put %s -> %s' % (path, r.status))
            return r.status in (200, 201)
    except Exception as e:
        log('gh_put fail %s: %s' % (path, e))
        return False


def push_decisions(dd):
    """把本轮决策（评分/结论）推 V3，页面据此展示并作为卖出同源依据。
    节流：距上次 <150 秒不推；内容无变化且 <600 秒不推。"""
    now = time.time()
    try:
        sig = json.dumps([(r['code'], r['act'], r['score']) for r in dd.get('hold', [])],
                         ensure_ascii=False, sort_keys=True)
    except Exception:
        sig = None
    if now - float(_DEC_LAST.get('at') or 0) < 150:
        return False
    if sig == _DEC_LAST.get('sig') and now - float(_DEC_LAST.get('at') or 0) < 600:
        return False
    ok = gh_put_content(DEC_PUSH_PATH, json.dumps(dd, ensure_ascii=False, indent=1),
                        'guard decisions %s' % dd.get('at', ''))
    if ok:
        _DEC_LAST['sig'] = sig
        _DEC_LAST['at'] = now
    return ok


def push_snapshot(d, at_ms):
    """写云端账本。ntfy 单条上限约 4KB，超限只做字段瘦身，绝不删交易记录
    （删记录会让前端按流水重算的可用资金/已实现盈亏全部失真）。"""
    body = _pack_body(d, at_ms)
    if len(body.encode('utf-8')) > MSG_LIMIT:
        slim = dict(d)
        logs = parse_val(d.get('myAutoLog'), [])
        if isinstance(logs, list) and len(logs) > 8:
            slim['myAutoLog'] = json.dumps(logs[:8], ensure_ascii=False)
        trs = norm_trades(trades_val(d.get('myTrades')))
        if isinstance(trs, list):
            slim['myTrades'] = json.dumps([_compact_trade(t) for t in trs], ensure_ascii=False)
        body = _pack_body(slim, at_ms)
        d = slim
        log('push 瘦身 -> %d B（交易 %d 笔全保留）'
            % (len(body.encode('utf-8')), len(trs) if isinstance(trs, list) else 0))
        if len(body.encode('utf-8')) > MSG_LIMIT and isinstance(trs, list):
            slim2 = dict(slim)
            slim2['myTrades'] = json.dumps([_compact_trade(t, 2) for t in trs], ensure_ascii=False)
            body = _pack_body(slim2, at_ms); d = slim2
            log('push 二级瘦身 -> %d B（丢 name/amount，名称按代码反查）' % len(body.encode('utf-8')))
        if len(body.encode('utf-8')) > MSG_LIMIT and isinstance(trs, list):
            slim3 = dict(slim2)
            slim3['myTrades'] = json.dumps([_compact_trade(t, 3) for t in trs], ensure_ascii=False)
            body = _pack_body(slim3, at_ms); d = slim3
            log('push 三级瘦身 -> %d B（reason 截 14 字）' % len(body.encode('utf-8')))
        if len(body.encode('utf-8')) > MSG_LIMIT and isinstance(trs, list):
            # PATCH-23（2026-12-10 09:45）：四级瘦身——只留资金重放必需字段（type/code/price/qty/fee/time），
            # 23 笔约 1.6KB，确保不再触发 ntfy 4KB 静默丢弃（此前账本停在卖出前，手机端复活幽灵仓）。
            slim4 = dict(slim3)
            slim4['myTrades'] = json.dumps([_compact_trade(t, 4) for t in trs], ensure_ascii=False)
            slim4['myAutoLog'] = '[]'   # 操作日志是纯展示，云端可丢，下轮守卫会重新生成
            body = _pack_body(slim4, at_ms); d = slim4
            log('push 四级瘦身 -> %d B（仅保留重放必需字段）' % len(body.encode('utf-8')))
        if len(body.encode('utf-8')) > MSG_LIMIT:
            log('WARN 账本仍超 %d B，需人工瘦身（周切换时清理）' % MSG_LIMIT)
    last = None
    for i in range(3):
        try:
            req = urllib.request.Request(TOPIC, data=body.encode('utf-8'),
                                         headers={'Content-Type': 'text/plain; charset=utf-8',
                                                  'User-Agent': 'cloudguard/1.0'},
                                         method='POST')
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status
        except Exception as e:
            last = e
            log('push attempt %d failed: %s' % (i + 1, e))
            time.sleep(2)
    raise last


def parse_val(v, default):
    if v is None:
        return default
    if isinstance(v, (list, dict)):
        return v
    try:
        return json.loads(v)
    except Exception:
        return default


def trades_val(v):
    """PATCH-18（2026-12-09）：myTrades 可能是 JSON 字符串、双重编码字符串，或被 list(str) 打散成
    字符列表（实测 16 笔被写成 2395 个单字符，导致现金/持仓全错）。统一还原为 dict 列表。"""
    x = parse_val(v, [])
    for _ in range(2):
        if isinstance(x, str):
            x = parse_val(x, [])
        else:
            break
    if isinstance(x, list):
        x = [t for t in x if isinstance(t, dict)]
    return x or []

def get_quotes(codes):
    """腾讯行情批量；f[2]=纯代码 f[3]=现价 f[4]=昨收 f[32]=涨跌幅"""
    out = {}
    if not codes:
        return out
    q = ','.join(codes)
    try:
        raw = http_get('https://qt.gtimg.cn/q=' + q, 20).decode('gbk', 'ignore')
    except Exception as e:
        log('quote fail: %s' % e)
        return out
    for seg in raw.strip().split(';'):
        if '=' not in seg:
            continue
        f = seg.split('=')[1].strip('"').split('~')
        if len(f) < 35:
            continue
        try:
            # v_sh603088="1~宁波精达~603088~9.34~..." → f[0]=市场标识 f[1]=名称 f[2]=纯代码
            _o = {'name': f[1], 'now': float(f[3]), 'prev': float(f[4]), 'chg': f[32],
                  'high': float(f[33] or 0), 'low': float(f[34] or 0),
                  'amp': float(f[43] or 0), 'vr': float(f[49] or 0)}
            out[f[2][-6:]] = _o
        except Exception:
            continue
    return out


def build_holdings(trades):
    """与前端 autoHoldings 完全一致：只认 auto 记录，buy 加 qty/cost，sell 减 qty"""
    h = {}
    for t in trades:
        # PATCH-20261119-02 修持仓虚高：原实现 `if not (auto or type=='buy'): continue`
        # 会把「旧格式卖出记录」（type 缺失、仅靠 auto+reason 表示卖出）整条跳过，
        # 于是卖出不生效，历史仓位越滚越多 —— 守卫 09:39 干跑把飞乐/兴业/键邦/华微等
        # 早已清仓的票当成在手持仓并准备卖出（重复卖空风险）。改为完整方向判定。
        _sr = t.get('reason') or t.get('sellReason')
        is_buy0 = (t.get('type') == 'buy') or (t.get('type') is None and bool(t.get('auto')) and not _sr)
        is_sell0 = (t.get('type') == 'sell') or (t.get('type') is None and bool(t.get('auto')) and bool(_sr))
        if not (is_buy0 or is_sell0):
            continue
        code = t.get('code')
        if not code:
            continue
        if code not in h:
            h[code] = {'code': code, 'name': t.get('name', ''), 'qty': 0, 'cost': 0.0,
                       'tp': 0.0, 'sl': 0.0, 'entry': 0.0, 'buyDay': '', 'buyAt': 0}
        q = t.get('qty') or 0
        try:
            q = float(q)
        except Exception:
            q = 0
        # 兼容历史建仓记录：云端账本里自动买入可能只有 auto/day/qty/price，
        # 无 type 字段也无 amount。统一按 buy 处理，成本用 price*qty 兜底。
        is_buy = is_buy0
        if is_buy:
            h[code]['qty'] += q
            amt = float(t.get('amount') or 0)
            if amt <= 0:
                try:
                    amt = float(t.get('price') or 0) * q
                except Exception:
                    amt = 0.0
            try:
                _fee = float(t.get('fee') or 0)
            except Exception:
                _fee = 0.0
            h[code]['cost'] += amt + _fee          # 与前端一致：成本含买入费用
            if t.get('tp'):
                h[code]['tp'] = float(t['tp'])
            if t.get('sl'):
                h[code]['sl'] = float(t['sl'])
            if t.get('entry'):
                h[code]['entry'] = float(t['entry'])
            if t.get('day'):
                h[code]['buyDay'] = str(t['day'])
            if not h[code]['buyDay'] and t.get('time'):
                import re
                m = re.search(r'(\d{4})[\/\-](\d{1,2})[\/\-](\d{1,2})', str(t['time']))
                if m:
                    h[code]['buyDay'] = '%s-%02d-%02d' % (m.group(1), int(m.group(2)), int(m.group(3)))
                else:
                    # 1118：兼容 '11/17 09:35:01' 这类无年份写法（年份按当前日推断）
                    m2 = re.search(r'(\d{1,2})[\/\-](\d{1,2})\D+\d{1,2}:\d{2}', str(t['time']))
                    if m2:
                        mo, dd = int(m2.group(1)), int(m2.group(2))
                        yr = datetime.datetime.now().year
                        if mo > datetime.datetime.now().month + 1:
                            yr -= 1
                        h[code]['buyDay'] = '%04d-%02d-%02d' % (yr, mo, dd)
            # 记录买入时刻（秒），供日内快进快出判断最短持有时间
            try:
                import re as _re
                mm = _re.search(r'(\d{4})[\/\-](\d{1,2})[\/\-](\d{1,2})\D+(\d{1,2}):(\d{2})(?::(\d{2}))?',
                                str(t.get('time') or ''))
                if mm:
                    ts = datetime.datetime(int(mm.group(1)), int(mm.group(2)), int(mm.group(3)),
                                          int(mm.group(4)), int(mm.group(5)),
                                          int(mm.group(6) or 0))
                    h[code]['buyAt'] = ts.timestamp()
                else:
                    m3 = _re.search(r'(\d{1,2})[\/\-](\d{1,2})\D+(\d{1,2}):(\d{2})(?::(\d{2}))?', str(t.get('time') or ''))
                    if m3:
                        mo, dd = int(m3.group(1)), int(m3.group(2))
                        yr = datetime.datetime.now().year
                        if mo > datetime.datetime.now().month + 1:
                            yr -= 1
                        ts = datetime.datetime(yr, mo, dd, int(m3.group(3)), int(m3.group(4)), int(m3.group(5) or 0))
                        h[code]['buyAt'] = ts.timestamp()
            except Exception:
                pass
        else:
            # 部分卖出：按当前均价等比例扣减成本，保证剩余持仓的每股成本不变
            sold = min(q, h[code]['qty'])
            if sold > 0 and h[code]['qty'] > 0:
                h[code]['cost'] -= (h[code]['cost'] / h[code]['qty']) * sold
            h[code]['qty'] -= q
            if h[code]['qty'] <= 0:
                h[code]['cost'] = 0.0
    # PATCH-20261119-13 止损线兜底（2026-11-19 13:20 加）
    # 根因：云端账本的 buy 记录普遍不带 tp/sl（建仓时前端没写进流水），于是
    # build_holdings 得到的 sl=0，止损判定 `h['sl'] > 0` 恒为假 —— 持仓全程裸奔、
    # 永不止损。飞乐音响亏超止损范围的真实原因在此，不是"操作慢"。
    # 兜底顺序：① 今日推荐名单的 stop_loss/take_profit → ② 成本均价×1.02 / ×1.10
    _filled = 0
    try:
        _rec = {}
        try:
            _j = json.load(io.open(os.path.join(BASE, 'short_term_rec.json'), encoding='utf-8'))
            for _s in (_j.get('stocks') or []):
                _c = str(_s.get('code') or '')
                if _c:
                    _rec[_c] = _s
        except Exception:
            pass
        for _c, _v in h.items():
            if _v['qty'] <= 0:
                continue
            _avg = (_v['cost'] / _v['qty']) if _v['qty'] else 0.0
            _r = _rec.get(_c) or {}
            if _v['sl'] <= 0:
                try:
                    _sl = float(_r.get('stop_loss') or 0)
                except Exception:
                    _sl = 0.0
                _v['sl'] = _sl if _sl > 0 else round(_avg * 1.02, 3)
                _filled += 1
            if _v['tp'] <= 0:
                try:
                    _tp = float(_r.get('take_profit') or 0)
                except Exception:
                    _tp = 0.0
                _v['tp'] = _tp if _tp > 0 else round(_avg * 1.10, 3)
            if _v['entry'] <= 0:
                try:
                    _e = float(_r.get('entry') or 0)
                except Exception:
                    _e = 0.0
                _v['entry'] = _e if _e > 0 else _avg
        # PATCH-14 名称兜底（2026-12-03 14:09）：账本 buy 记录普遍缺 name（ledger_tool 只写代码），
        # 导致持仓卡/决策卡出现空名称或代码串（特一 sz002728 即此）。
        # 顺序：账本 name → 今日推荐名单 → candidates.json → holdings.json 旧名 → 代码。
        _nm = {}
        try:
            _c = json.load(io.open(os.path.join(os.path.dirname(BASE), 'stock-picker-v3-repo', 'candidates.json'), encoding='utf-8'))
            for _it in ((_c.get('candidates') if isinstance(_c, dict) else _c) or []):
                if _it.get('code') and _it.get('name'):
                    _nm[_it['code']] = _it['name']
        except Exception:
            pass
        try:
            _h0 = json.load(io.open(os.path.join(BASE, 'holdings.json'), encoding='utf-8'))
            for _p in (_h0.get('holdings') or []):
                if _p.get('code') and _p.get('name') and _p['name'] != _p['code']:
                    _nm.setdefault(_p['code'], _p['name'])
        except Exception:
            pass
        for _s in (_rec or {}).values():
            if _s.get('code') and _s.get('name'):
                _nm[_s['code']] = _s['name']
        try:
            _sc = json.load(io.open(os.path.join(BASE, 'selfcheck.json'), encoding='utf-8'))
            for _k in ('holdings', 'positions'):
                for _p in (_sc.get(_k) or []):
                    if _p.get('code') and _p.get('name'):
                        _nm.setdefault(_p['code'], _p['name'])
        except Exception:
            pass
        # 静态兜底：账本历史 buy 缺名且已不在任何名单里的持仓（如 11-26 建仓的特一）
        _STATIC = {'sz002728': '特一药业', 'sh600858': '银座股份', 'sh600379': '宝光股份',
                   'sh600610': '中毅达', 'sz000725': '京东方Ａ', 'sh601116': '三江购物'}
        for _k, _v2 in _STATIC.items():
            _nm.setdefault(_k, _v2)
        _nf = 0
        for _c, _v in h.items():
            if _v['qty'] > 0 and (not _v.get('name') or _v['name'] == _c):
                _g = _nm.get(_c)
                if _g:
                    _v['name'] = _g
                    _nf += 1
        if _nf:
            log('PATCH-14 名称兜底：%d 只补名' % _nf)
        if _filled:
            log('PATCH-13 止损兜底：%d 只补齐 sl/tp（账本未带，按推荐名单/成本推算）' % _filled)
    except Exception as _e:
        log('PATCH-13 兜底异常：%s' % _e)
    return [v for v in h.values() if v['qty'] > 0]


def load_state():
    try:
        s = json.load(io.open(STATE_PATH, encoding='utf-8'))
        return s if isinstance(s, dict) else {}
    except Exception:
        return {}


def save_state(s):
    try:
        io.open(STATE_PATH, 'w', encoding='utf-8').write(json.dumps(s, ensure_ascii=False))
    except Exception as e:
        log('state write fail: %s' % e)


# ===== 预判下行主动卖出（2026-11-24 用户定稿：预测会跌就卖，不必等到亏损/止损线）=====
_KL_CACHE = {}
KL_PATH = os.path.join(BASE, 'kl_cache.json')


def _ma_from_tencent(code, n=30):
    """腾讯前复权日K兜底（东财 push2his 常被挡）。返回 ma5/ma10/ma20/last，失败给 {}。"""
    try:
        url = ('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,,,%d,qfq'
               % (code, max(n, 25)))
        raw = http_get(url, 15).decode('utf-8', 'ignore')
        d = (json.loads(raw).get('data') or {}).get(code) or {}
        rows = d.get('qfqday') or d.get('day') or []
        cl = [float(r[2]) for r in rows if len(r) >= 6]
        if len(cl) < 10:
            return {}
        return {'ma5': sum(cl[-5:]) / len(cl[-5:]), 'ma10': sum(cl[-10:]) / len(cl[-10:]),
                'ma20': sum(cl[-20:]) / len(cl[-20:]), 'last': cl[-1]}
    except Exception:
        return {}


def get_kl_ma(code, n=21):
    """东财日K取 MA5/MA10/MA20（与选股脚本同源），5分钟文件级缓存，避免每轮重复抓"""
    global _KL_CACHE
    try:
        if not _KL_CACHE:
            _KL_CACHE = json.loads(io.open(KL_PATH, encoding='utf-8').read())
    except Exception:
        _KL_CACHE = {}
    hit = _KL_CACHE.get(code)
    if hit and time.time() - float(hit.get('t') or 0) < 300:
        return hit.get('ma') or {}
    secid = ('1.' if code.startswith('sh') else '0.') + code[-6:]
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=%s"
           "&fields1=f1,f2,f3,f4&fields2=f51,f52,f53&klt=101&fqt=1&lmt=%d&end=20500101") % (secid, n)
    try:
        raw = http_get(url, 15).decode('utf-8', 'ignore')
        kl = json.loads(raw)['data']['klines']
        cl = [float(x.split(',')[2]) for x in kl]
        if not cl:
            return {}
        ma = {'ma5': sum(cl[-5:]) / len(cl[-5:]), 'ma10': sum(cl[-10:]) / len(cl[-10:]),
              'ma20': sum(cl[-20:]) / len(cl[-20:]), 'last': cl[-1]}
    except Exception as e:
        # 2026-11-24 修：东财接口偶断（Remote end closed）时原来直接 return {}，
        # 上层拿不到 MA5/MA10 → 预判下行评分为 0 → 双线已破也不卖（依顿 14:37 即此）。
        # 2026-11-26 补：东财彻底断时改走腾讯 K 线兜底（eastmoney 连续多轮失败会让守卫整体盲判）。
        _t = _ma_from_tencent(code, n)
        if _t:
            log('kline fallback tencent %s: ma5=%.2f ma10=%.2f（东财失败：%s）'
                % (code, _t.get('ma5') or 0, _t.get('ma10') or 0, e))
            _KL_CACHE[code] = {'t': time.time(), 'ma': _t}
            try:
                io.open(KL_PATH, 'w', encoding='utf-8').write(json.dumps(_KL_CACHE, ensure_ascii=False))
            except Exception:
                pass
            return _t
        # 改为回落到最近一次成功的 MA 缓存（3 天内有效，MA 变化慢，足够判定趋势）。
        _old = (hit or {}).get('ma') or {}
        if _old and time.time() - float((hit or {}).get('t') or 0) < 3 * 86400:
            log('kline fail %s: %s（回落缓存MA ma5=%.2f ma10=%.2f，缓存%d分钟前）'
                % (code, e, _old.get('ma5') or 0, _old.get('ma10') or 0,
                   int((time.time() - float(hit.get('t') or 0)) / 60)))
            return _old
        log('kline fail %s: %s（无可用缓存，本轮跳过技术判定）' % (code, e))
        return {}
    _KL_CACHE[code] = {'t': time.time(), 'ma': ma}
    try:
        io.open(KL_PATH, 'w', encoding='utf-8').write(json.dumps(_KL_CACHE, ensure_ascii=False))
    except Exception:
        pass
    return ma



def tp_extend_ok(h, q, c, idx_pct=None):
    """触及止盈后还有没有上涨空间（2026-12-10 用户口径：超止盈不无条件卖，有空间就继续持有）。

    评分 6 项，每项 1 分：
      1 站上 MA5 且 MA5>=MA10（趋势没坏，必要条件）
      2 当日涨幅 <=7 个点（没过热，上方还有段）
      3 距日内高点回落 <=1.5 个点（还在高位，不是冲高回落）
      4 量比 >=1.0（有量推进）
      5 现价 >= MA20（中期结构在上）
      6 跑赢上证 >=1 个点
    判定：第 1 项必须成立且总分 >=min_score（默认 3）→ 继续持有，改用移动止盈
    （峰值回撤 2.5 个点 直接走）。涨停封板（涨幅 >=9.6）直接继续持有，不砸自己的板。
    返回 (bool, det, score)
    """
    price = float(q.get('now') or 0)
    prev = float(q.get('prev') or 0)
    high = float(q.get('high') or 0)
    if price <= 0:
        return False, ['无价'], 0
    chg = (price / prev - 1) * 100 if prev > 0 else 0.0
    if chg >= 9.6:
        return True, ['涨停封板涨幅' + str(round(chg, 1)) + '个点', '板上有溢价不砸板'], 6
    kl = get_kl_ma(h['code'])
    ma5 = kl.get('ma5') or 0
    ma10 = kl.get('ma10') or 0
    ma20 = kl.get('ma20') or 0
    sc = 0
    det = []
    trend = bool(ma5 and ma10 and price >= ma5 and ma5 >= ma10)
    if trend:
        sc += 1
        det.append('站上MA5(' + str(round(ma5, 2)) + ')且MA5>=MA10')
    if chg <= 7.0:
        sc += 1
        det.append('涨幅' + str(round(chg, 1)) + '个点未过热')
    drop = ((high - price) / high * 100) if high > 0 else 0.0
    if high > 0 and drop <= 1.5:
        sc += 1
        det.append('距高点回落' + str(round(drop, 1)) + '个点内')
    vr = float(q.get('vr') or 0)
    if vr >= 1.0:
        sc += 1
        det.append('量比' + str(round(vr, 2)))
    if ma20 and price >= ma20:
        sc += 1
        det.append('站上MA20(' + str(round(ma20, 2)) + ')')
    if idx_pct is not None and (chg - idx_pct) >= 1.0:
        sc += 1
        det.append('跑赢大盘' + str(round(chg - idx_pct, 1)) + '个点')
    min_score = int(((c.get('tp_extend') or {}).get('min_score')) or 3)
    ok = bool(trend and sc >= min_score)
    return ok, det, sc


def predict_down(h, q, pcfg, idx_pct):
    """技术面预判下行评分（2026-11-24 定稿，v2 降误杀版）。
    评分项(各1分)：①跌破MA5 ②跌破MA10 ③日内跌幅<=-1.5% ④距日内高点回落>=3%
    ⑤跑输大盘>=2个百分点 ⑥放量下跌(量比>=1.5)

    降误杀三道闸（用户 11-24「想避免卖飞代价」）：
      闸1 双线确认：必须同时跌破 MA5 与 MA10 才算趋势走坏（单线破不卖）；
      闸2 缩量豁免：量比<1.0 且日内跌幅>-2% 视为缩量回踩（健康回调），不卖；
      闸3 分批减仓：3 分只卖 50%，>=4 分才清仓，卖飞最多飞一半。
    返回 (score, det, ratio)，ratio=0 表示不卖。
    """
    win = pcfg.get('window') or [[945, 1125], [1310, 1445]]
    hm = now_hm()
    ok_win = False
    for w in win:
        try:
            if int(w[0]) <= hm <= int(w[1]):
                ok_win = True
                break
        except Exception:
            continue
    if not ok_win:
        return 0, [], 0.0
    price = float(q.get('now') or 0)
    prev = float(q.get('prev') or 0)
    high = float(q.get('high') or 0)
    if price <= 0 or prev <= 0:
        return 0, [], 0.0
    kl = get_kl_ma(h['code'])
    score = 0
    det = []
    ma5 = kl.get('ma5') or 0
    ma10 = kl.get('ma10') or 0
    below5 = bool(ma5 and price < ma5)
    below10 = bool(ma10 and price < ma10)
    chg = (price / prev - 1) * 100
    vr = float(q.get('vr') or 0)
    # PATCH-15（2026-12-03）口径对齐：用户定义「自高点回落≥2.5% 且跌破MA5 → 清仓」，
    # 优先于双线闸/评分闸；命中即整仓清（不做二次裁决）。为避免盘中改规则造成当日来回，
    # 用 ma5_drop_clear_since 指定生效日（默认次日）。
    try:
        _drop0 = ((high - price) / high * 100) if high > 0 else 0.0
    except Exception:
        _drop0 = 0.0
    _since = str(pcfg.get('ma5_drop_clear_since') or '')
    _today = datetime.datetime.now().strftime('%Y-%m-%d')
    # PATCH-25（2026-12-10 用户确认）：破MA5 需留缓冲，价格 <= MA5×(1-buf) 才算真破位。
    # 起因：大洋电机 6.30 与 MA5 6.30 几乎相等即被判破位清仓，属"贴线误杀"。
    _buf = float(pcfg.get('ma5_break_buf') or 0.0)
    below5_break = bool(ma5 and price <= ma5 * (1 - _buf))
    if (bool(pcfg.get('ma5_drop_clear', False)) and below5_break and _drop0 >= 2.5
            and (not _since or _today >= _since)):
        _d15 = ['距高点-%.1f%%' % _drop0, '跌破MA5%.2f%%(%.2f)' % (_buf*100, ma5), '口径15：回落≥2.5%+破MA5→清仓']
        log('PATCH-15 清仓信号 %s px=%.2f ma5=%.2f high=%.2f 回落%.1f%%'
            % (h['code'], price, ma5, high, _drop0))
        return max(score, 3), _d15, 1.0
    # 闸2：缩量回踩豁免（量没放大、跌得也不狠 → 看作正常回调，别卖飞）
    if bool(pcfg.get('shrink_exempt', True)) and vr > 0 and vr < 1.0 and chg > -2.0:
        return 0, ['缩量回踩豁免(量比%.2f)' % vr], 0.0
    if below5:
        score += 1; det.append('跌破MA5(%.2f)' % ma5)
    if below10:
        score += 1; det.append('跌破MA10(%.2f)' % ma10)
    if chg <= -1.5:
        score += 1; det.append('日内%.1f%%' % chg)
    if high > 0:
        drop = (high - price) / high * 100
        if drop >= 3:
            score += 1; det.append('距高点-%.1f%%' % drop)
    if idx_pct is not None and chg - idx_pct <= -2:
        score += 1; det.append('跑输大盘%.1f个点' % (idx_pct - chg))
    if vr >= 1.5 and chg < 0:
        score += 1; det.append('放量下跌(量比%.2f)' % vr)
    # 闸1：双线确认
    if bool(pcfg.get('need_double_ma', True)) and not (below5 and below10):
        return score, det, 0.0
    # 闸3：分批
    split = pcfg.get('split') or {'3': 0.5, '4': 1.0}
    min_score = int(pcfg.get('min_score', 3))
    if score < min_score:
        return score, det, 0.0
    ratio = float(split.get(str(score)) or split.get(str(min(score, score)) ) or 1.0)
    return score, det, ratio


def _trail_weak(h, price, q, tcfg):
    """PATCH-17c（2026-12-03 用户口径）：盈利回撤锁利必须先「数据判弱」才动手。
    用户原话：如果数据判断有增长空间就不处理；只有数据分析会下跌、且确实盈利后
    掉到指定线，才直接卖出。故本闸返回 (weak, detail)：
      - 站上 MA5 且站上 MA10（上升结构）→ 不弱，继续持有，交给止盈×1.10；
      - 跌破 MA5 或 MA10 → weak；
      - MA 取不到时兜底：自高点回落≥2.5% 或 当日跌幅≤-1.5% 视为弱。
    """
    try:
        kl = get_kl_ma(h['code'])
    except Exception:
        kl = {}
    ma5 = float(kl.get('ma5') or 0)
    ma10 = float(kl.get('ma10') or 0)
    if ma5 > 0 and ma10 > 0:
        if price >= ma5 and price >= ma10:
            return False, '站上MA5/MA10·仍有上行空间'
        if price < ma5 and price < ma10:
            return True, '跌破MA5+MA10'
        return True, ('跌破MA5(%.2f)' % ma5 if price < ma5 else '跌破MA10(%.2f)' % ma10)
    try:
        _hi = float(q.get('high') or 0)
        _drop = ((_hi - price) / _hi * 100) if _hi > 0 else 0.0
        _prev = float(q.get('prev') or 0)
        _chg = ((price / _prev - 1) * 100) if _prev > 0 else 0.0
    except Exception:
        _drop, _chg = 0.0, 0.0
    if _drop >= 2.5:
        return True, '无MA·距高点-%.1f%%' % _drop
    if _chg <= -1.5:
        return True, '无MA·日内%.1f%%' % _chg
    return False, '无MA·无下行证据'


def pick_swap(holds, quotes, state, c, day, bought_today=None):
    """PATCH-18（2026-12-03 用户指令「改 买」）：满仓时不再一律不动。
    若名单里出现「现价进入买区」的票，而持仓中有一只当日走弱（当日 ≤-1%、跌破MA5、评分≥2），
    就卖掉最弱那只腾出仓位，下一轮 auto_watch 自动买入买区票。
    硬约束：每日最多 1 次换股；仅 09:45~14:00；换入票评分≥7 且买入区触达；不追高（当日涨幅≤+2%）。
    返回 (code, why) 或 (None, '')。
    """
    sc = c.get('swap') or {}
    if not sc.get('enable', False):
        return None, ''
    hm = now_hm()
    if not (int(sc.get('start_hm', 945)) <= hm <= int(sc.get('end_hm', 1400))):
        return None, '换股时段外'
    # 2026-12-03 17:05 用户批注：数据有盈利空间可多次换股。改为每日上限 + 间隔闸。
    _done = (state.get('swap_done') or {}).get(day)
    if isinstance(_done, str):
        _done = [{'code': _done, 'at': 0}]
    _done = list(_done or [])
    _max = int(sc.get('max_per_day', 3))
    if len(_done) >= _max:
        return None, '今日已换股 %d 次达上限' % len(_done)
    if _done:
        _gap = (time.time() - float(_done[-1].get('at') or 0)) / 60.0
        if _gap < float(sc.get('min_gap_min', 30)):
            return None, '距上次换股 %.0f 分钟 < %d 分钟' % (_gap, int(sc.get('min_gap_min', 30)))
    _bought_today = set(bought_today or [])
    try:
        _rec = json.load(io.open(os.path.join(BASE, 'short_term_rec.json'), encoding='utf-8'))
    except Exception:
        return None, '无名单'
    held = set(h['code'] for h in holds)
    # 找买区触达的换入标的
    target = None
    for s in (_rec.get('stocks') or []):
        code = str(s.get('code') or '')
        if not code or code in held:
            continue
        q = quotes.get(code[-6:])
        if not q:
            continue
        try:
            px = float(q['now']); entry = float(s.get('entry') or 0); chg = float(q.get('chg') or 0)
        except Exception:
            continue
        if entry <= 0 or not (entry * 0.97 <= px <= entry * 1.005):
            continue
        if chg > float(sc.get('target_max_chg', 2.0)) or chg <= -1.5:
            continue
        if int(s.get('score') or 0) < int(sc.get('min_target_score', 7)):
            continue
        if sc.get('require_ev', True):
            try:
                import importlib.util as _ilu
                _spec = _ilu.spec_from_file_location('_aw', os.path.join(BASE, 'auto_watch.py'))
                if 'aw' not in sys.modules:
                    _m = _ilu.module_from_spec(_spec); sys.modules['aw'] = _m; _spec.loader.exec_module(_m)
                _ok_ev, _ev_why = sys.modules['aw'].ev_gate(code)
                if not _ok_ev:
                    log('PATCH-18 换入票 %s 未过盈利空间闸：%s' % (code, _ev_why)); continue
            except Exception as _e:
                log('PATCH-18 EV 闸读取失败(放行)：%s' % _e)
        target = (code, s.get('name') or q.get('name') or code, px, chg)
        break
    if not target:
        return None, '无买区票'
    # 找最弱的持仓
    worst = None
    for h in holds:
        if h['code'] in _bought_today:
            continue          # 当日买入的票不换出，避免 T+0 来回吃手续费
        q = quotes.get(h['code'][-6:])
        if not q:
            continue
        try:
            px = float(q['now']); chg = float(q.get('chg') or 0)
        except Exception:
            continue
        ca = (h['cost'] / h['qty']) if h['qty'] else 0
        if ca <= 0:
            continue
        if chg > float(sc.get('weak_chg', -1.0)):
            continue
        kl = get_kl_ma(h['code']) or {}
        ma5 = float(kl.get('ma5') or 0)
        if not (ma5 > 0 and px < ma5):
            continue
        score = 2 if px < float(kl.get('ma10') or 0) else 1
        if score < int(sc.get('min_weak_score', 2)):
            continue
        cand = {'code': h['code'], 'score': score, 'chg': chg, 'gain': px / ca - 1}
        if worst is None or (cand['score'], -cand['chg'], -cand['gain']) > (worst['score'], -worst['chg'], -worst['gain']):
            worst = cand
    if not worst:
        return None, '无弱票可换'
    return worst['code'], '换股腾位→%s(%s) 现价%.2f 入买区' % (target[1], target[0], target[2])


def decide(h, price, hm, is_friday, day, rules, intra=None, q=None):
    """返回卖出原因；顺序与前端 autoTick 完全一致（关闭的规则跳过）"""
    cost_avg = (h['cost'] / h['qty']) if h['qty'] > 0 else 0
    # 日内快进快出：按成本价百分比止盈止损，覆盖双边费用后仍有净利才落袋
    intra = intra or {}
    if (rules.get('intraday') or intra.get('enable')) and cost_avg > 0:
        tp_pct = float(intra.get('tp_pct', 2.0)) / 100.0
        sl_pct = float(intra.get('sl_pct', 1.2)) / 100.0
        min_hold = int(intra.get('min_hold_min', 15)) * 60
        held = (time.time() - float(h.get('buyAt') or 0)) if h.get('buyAt') else 0
        if held >= min_hold:
            ret = price / cost_avg - 1
            if ret >= tp_pct:
                return '日内止盈%.2f%%' % (ret * 100)
            if ret <= -sl_pct:
                return '日内止损%.2f%%' % (ret * 100)
    if rules.get('take_profit') and h['tp'] > 0 and price >= h['tp']:
        return '止盈'
    # PATCH-17（2026-12-03 用户指令）："止损-5% 改成 盈利后 下跌到成本*2%"
    # 语义：持仓期内最高价曾达 成本×(1+arm_pct) 视为"盈利确立"，此后价格回落至
    # 成本×(1+floor_pct) 即整仓清仓，锁定利润；未盈利过的仓位仍保留 -5% 硬止损兜底。
    _tr = (rules.get('trail') or {})
    if _tr.get('enable') and cost_avg > 0:
        _since = str(_tr.get('since') or '')
        _day = datetime.datetime.now().strftime('%Y-%m-%d')
        if not _since or _day >= _since:
            _peak = float(h.get('peak') or 0)
            _arm = float(_tr.get('arm_pct', 3.0)) / 100.0
            _floor = float(_tr.get('floor_pct', 2.0)) / 100.0
            _weak, _wdet = _trail_weak(h, price, (q or {}), _tr)
            _pmode = str(_tr.get('peak_mode') or '')
            if _pmode == 'auto':
                # 2026-12-08 用户新口径：盈利后按「后续 3 天还有没有上涨空间」分流
                #   有空间 → 最大盈利点跟踪：SL = max(峰值×(1-peak_drop), 成本×(1+breakeven))
                #   无空间 → 回到成本×1.02 硬线，跌破立即锁 +2%
                _up3_min = float(_tr.get('up3_min_pct', 2.0))
                _tp = float(h.get('tp') or 0) or cost_avg * 1.10
                _space = ((_tp / price - 1) * 100) if price > 0 else 0.0
                _room = (_space >= _up3_min) and (not _weak)
                if _peak >= cost_avg * (1 + _arm):
                    if _room:
                        _drop = float(_tr.get('peak_drop_pct', 3.0)) / 100.0
                        _be = float(_tr.get('breakeven_pct', 2.0)) / 100.0
                        _trail_sl = max(_peak * (1 - _drop), cost_avg * (1 + _be))
                        h['sl'] = round(_trail_sl, 3)          # 展示/落盘与判定同一条线
                        if price <= _trail_sl:
                            return '峰值跟踪止损(峰值%+.1f%%→现%+.1f%%·3日空间%.1f%%·线%.2f)' % (
                                (_peak / cost_avg - 1) * 100, (price / cost_avg - 1) * 100, _space, _trail_sl)
                    elif price <= cost_avg * (1 + _floor):
                        h['sl'] = round(cost_avg * (1 + _floor), 3)
                        return '无3日空间·成本+2%%锁利(峰值%+.1f%%→现%+.1f%%·3日空间%.1f%%)' % (
                            (_peak / cost_avg - 1) * 100, (price / cost_avg - 1) * 100, _space)
            elif not _tr.get('require_weak', True):
                _weak, _wdet = True, '硬止损线·不看均线'
            if _pmode != 'auto' and _peak >= cost_avg * (1 + _arm) and _weak:
                if str(_tr.get('mode') or 'full') == 'half':
                    # 分批版（2026-12-03 16:00 用户同意）：首触 成本+2% 只卖一半，
                    # 剩余半仓止损上移到成本线（保本），继续跑 ×1.10 止盈。
                    if not h.get('trail_half_done') and price <= cost_avg * (1 + _floor):
                        return '盈利回撤锁利-半仓(峰值%+.1f%%→现%+.1f%%·%s)' % (
                            (_peak / cost_avg - 1) * 100, (price / cost_avg - 1) * 100, _wdet)
                    if h.get('trail_half_done') and price <= cost_avg:
                        return '锁利半仓后回落至成本线(保本清余仓)'
                elif price <= cost_avg * (1 + _floor):
                    return '盈利回撤锁利(峰值%+.1f%%→现%+.1f%%·%s)' % (
                        (_peak / cost_avg - 1) * 100, (price / cost_avg - 1) * 100, _wdet)
    if rules.get('stop_loss') and h['sl'] > 0 and price <= h['sl']:
        return '止损'
    # 2026-11-26 用户指令：周五正常买卖，本条默认关闭（rules.friday_close=false）
    if rules.get('friday_close') and is_friday and hm >= 1430:
        return '周五清仓（不过周末）'
    if rules.get('hold_one_day') and h['buyDay'] and h['buyDay'] < day and hm >= 940:
        return '持有满1日'
    return None


def calc_fee_sell(amount):
    """与前端一致的卖出费用：印花税 0.05% + 佣金 0.025%（最低5）+ 过户费 0.001%"""
    stamp = amount * 0.0005
    comm = max(amount * 0.00025, 5.0)
    transfer = amount * 0.00001
    return round(stamp + comm + transfer, 2)


def now_hm():
    n = datetime.datetime.now()
    return n.hour * 100 + n.minute


def in_session(s):
    n = datetime.datetime.now()
    if n.weekday() > 4:
        return False
    hm = now_hm()
    return s['start_hm'] <= hm < s['end_hm']



# ===== 页面停摆告警：交易时段内云端快照长时间不更新 → 手机页面可能已关闭 =====
STALL_MIN = 30


def push_alert(text, title='V3-STALL'):
    """推一条纯文本告警（不带 d 字段，不会被当成账本快照）"""
    try:
        req = urllib.request.Request(TOPIC, data=text.encode('utf-8'),
                                     headers={'Title': title, 'Tags': 'warning',
                                              'User-Agent': 'cloudguard/1.0'},
                                     method='POST')
        with urllib.request.urlopen(req, timeout=12) as r:
            return r.status
    except Exception as e:
        log('alert push failed: %s' % e)
        return None


def load_state():
    try:
        return json.load(open(STATE_PATH, encoding='utf-8'))
    except Exception:
        return {}


def save_state(st):
    try:
        json.dump(st, open(STATE_PATH, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    except Exception:
        pass


def check_stall(snap, dry=False):
    """返回 None=正常 / 'alerted'=已报警 / 'already_alerted'=今天已报过"""
    s = cfg().get('session', {})
    if not in_session(s):
        return None
    at = snap.get('at')
    if not at:
        return None
    gap_min = (time.time() * 1000 - int(at)) / 60000.0
    if gap_min < STALL_MIN:
        return None
    st = load_state()
    today = datetime.datetime.now().strftime('%Y-%m-%d')
    if st.get('stall_alert_date') == today:
        return 'already_alerted'
    msg = ('[%s] V3 页面已 %d 分钟未上报心跳（最后 %s）。自动交易可能已停摆，'
           '请打开手机页面恢复每秒抓价与确认买卖。'
           % (datetime.datetime.now().strftime('%H:%M'), int(gap_min),
              datetime.datetime.fromtimestamp(int(at) / 1000).strftime('%H:%M:%S')))
    if dry:
        log('STALL (dry) ' + msg)
        return 'alerted'
    code = push_alert(msg)
    log('STALL ALERT -> status %s | %s' % (code, msg))
    st['stall_alert_date'] = today
    st['stall_alert_at'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    st['stall_alert_msg'] = msg
    save_state(st)
    return 'alerted'


def run_once(dry=False):
    c = cfg()
    if not c.get('enable', True):
        log('disabled by config')
        return {'skipped': 'disabled'}

    snap = pull_snapshot()
    if not snap:
        log('no cloud snapshot available')
        return {'skipped': 'no_snapshot'}

    d = snap.get('d', {})
    trades = norm_trades(trades_val(d.get('myTrades')))
    # 云端账本超 4KB 会裁掉最旧的卖出，用 tc 记录真实总笔数，避免回滚闸门误判
    total_cnt = int(parse_val(d.get('tc'), len(trades)) or len(trades))
    budget = float(parse_val(d.get('myBudget'), 0) or 0)
    auto_on = str(parse_val(d.get('autoTradeOn'), '1'))
    day = datetime.datetime.now().strftime('%Y-%m-%d')
    hm = now_hm()
    is_friday = datetime.datetime.now().weekday() == 4

    log('snapshot at=%s trades=%d budget=%.2f autoTradeOn=%s'
        % (datetime.datetime.fromtimestamp((snap.get('at') or 0) / 1000).strftime('%H:%M:%S'),
           len(trades), budget, auto_on))

    stall = check_stall(snap, dry)
    if stall:
        log('stall check -> %s' % stall)

    if auto_on == '0':
        log('autoTradeOn=0, skip')
        return {'skipped': 'auto_off'}

    holds = build_holdings(trades)
    if not holds:
        log('no auto holdings')
        return {'skipped': 'no_holdings'}

    # ===== 闸门 A：账本回滚保护 =====
    # 交易记录是追加型的，条数只会增不会减。若本轮读到的条数比本日已见过的少，
    # 说明有旧设备（手机 localStorage 落后）把旧快照推上来覆盖了权威账本。
    # 此时绝不能据其建仓/卖出，否则会把已卖出的仓位重复再卖一遍。
    state = load_state()
    counts = state.get('counts') or {}
    prev_cnt = int(counts.get(day) or 0)
    # 2026-11-19 PATCH-09：结转快照(compact=1)允许笔数变少。
    # PATCH-06 把 37 笔压成 10 笔后，这条防回滚规则会把合法结转当成"旧设备覆盖"拦下，
    # 并反推 37 笔，形成死循环。带 compact 标记才放行，其余场景防护不变。
    _snap_c = 1 if (str((snap or {}).get('compact')) in ('1', 'true', 'True')
                    or (snap or {}).get('compact') is True) else 0
    if total_cnt < prev_cnt and not _snap_c:
        log('LEDGER ROLLBACK 拦截：本轮 trades=%d < 已见 %d，判定旧设备覆盖，本轮零动作'
            % (len(trades), prev_cnt))
        # 自愈：把最近一次权威账本推回云端，压掉旧设备的覆盖
        try:
            good = (state.get('lastGood') or {}).get('d')
            good_tr = trades_val(good.get('myTrades')) if good else []
            if good and len(good_tr) >= prev_cnt:
                code = push_snapshot(good, time.time() * 1000)
                log('ROLLBACK 自愈：已回推权威账本 status=%s trades=%d' % (code, len(good_tr)))
            elif good:
                log('ROLLBACK 自愈跳过：lastGood 仅 %d 笔 < 已见 %d，拒绝用旧账本覆盖'
                    % (len(good_tr), prev_cnt))
        except Exception as e:
            log('ROLLBACK 自愈失败: %s' % e)
        return {'skipped': 'rollback', 'trades': len(trades), 'seen': prev_cnt}
    counts[day] = total_cnt
    state['counts'] = counts
    # PATCH-16（2026-12-03）空窗补算：容器回收会让守卫断档（今日 68 分钟 + 18 分钟两次），
    # 断档期内的止损/止盈触价无人处理，事后必须留痕，避免"亏了不知道为什么"。
    _prev_ts = float(state.get('last_run_ts') or 0)
    _gap_min = ((time.time() - _prev_ts) / 60.0) if _prev_ts > 0 else 0.0
    state['last_run_ts'] = time.time()
    # PATCH-16：lastGood 必须携带 compact/src/lock/owner，否则下一次比对时
    # 该快照会被 GitHub 上的旧非 compact 快照按「笔数优先」压掉（11-20 卖出丢失同源）
    state['lastGood'] = {'at': time.time(), 'd': d, 'compact': 1, 'src': SRC, 'lock': 1, 'owner': OWNER}
    save_state(state)

    # ===== 闸门 B：当日已卖出的代码不再重复卖 =====
    # 闸门 B：按「批次数」限制 —— 当日该票卖出的笔数不得多于买入的笔数。
    # 这样既拦住「同一仓位被重复卖出」（买1笔只能卖1笔），
    # 又允许分批建仓的票逐批了结（买2笔可卖2笔）。
    lots_today = {}
    solds_today = {}
    for t in trades:
        code = t.get('code')
        if not code:
            continue
        is_buy = (t.get('type') == 'buy') or (t.get('type') is None and t.get('auto') and not t.get('reason'))
        d0 = str(t.get('day') or '')
        if not d0 and t.get('time'):
            import re as _r
            m0 = _r.search(r'(\d{4})[\/\-](\d{1,2})[\/\-](\d{1,2})', str(t['time']))
            if m0:
                d0 = '%s-%02d-%02d' % (m0.group(1), int(m0.group(2)), int(m0.group(3)))
        if d0 != day:
            continue
        if is_buy:
            lots_today[code] = lots_today.get(code, 0) + 1
        else:
            solds_today[code] = solds_today.get(code, 0) + 1

    quotes = get_quotes([h['code'] for h in holds])
    if not quotes:
        log('no quotes')
        return {'skipped': 'no_quotes'}
    # PATCH-16 空窗触价核对（只读留痕，不追单）
    if _gap_min >= 5:
        _hits = []
        for _h in holds:
            _q = quotes.get(_h['code'][-6:]) or {}
            _lo = float(_q.get('low') or 0)
            _hi = float(_q.get('high') or 0)
            if _h['sl'] > 0 and _lo and _lo <= _h['sl']:
                _hits.append('%s %s 低点%.2f 曾破止损%.2f' % (_h['code'], _h.get('name') or '', _lo, _h['sl']))
            if _h['tp'] > 0 and _hi and _hi >= _h['tp']:
                _hits.append('%s %s 高点%.2f 曾触止盈%.2f' % (_h['code'], _h.get('name') or '', _hi, _h['tp']))
        log('PATCH-16 空窗%.1f分钟（上次 %s）：%s'
            % (_gap_min, time.strftime('%H:%M:%S', time.localtime(_prev_ts)),
               '；'.join(_hits) if _hits else '区间内未触任何止损/止盈，无漏单'))
    # 大盘涨跌幅（用于「跑输大盘」判定）
    idx_pct = None
    try:
        _iq = get_quotes(['sh000001']).get('000001') or {}
        if _iq.get('chg'):
            idx_pct = float(_iq['chg'])
    except Exception:
        idx_pct = None

    # 读 pending（连续确认）
    try:
        pend = json.load(io.open(PEND_PATH, encoding='utf-8'))
    except Exception:
        pend = {}

    actions = []
    dec_rows = []
    new_pend = {}
    # PATCH-17：持仓期峰值跟踪（每日 high 与实时价取大），供盈利回撤锁利用
    peaks = state.get('peaks') or {}
    try:
        for _k, _v in (load_cloud_peaks() or {}).items():
            if float(_v or 0) > float(peaks.get(_k) or 0):
                peaks[_k] = _v
    except Exception:
        pass
    _codes_now = set(x['code'] for x in holds)
    peaks = {k: v for k, v in peaks.items() if k in _codes_now}
    for h in holds:
        q = quotes.get(h['code'][-6:])
        if not q:
            continue
        # PATCH-31（2026-12-10 14:40）：当日新建仓，峰值只能从"买入之后"算。
        # 事故：14:16:22 买长城电工 @6.06，14:17:20 就被"峰值跟踪止损"卖掉（−11.29）。
        # 峰值用的是当日开盘后的最高 6.25（买之前的价），用户刚买 1 分钟就被当"已盈利+2.9%回撤"清掉。
        _same_day = str(h.get('buyDay') or '') == datetime.datetime.now().strftime('%Y-%m-%d')
        try:
            if _same_day:
                _cost = (h['cost'] / h['qty']) if h.get('qty') else 0
                _hi = max(float(q.get('now') or 0), float(_cost or 0))   # 只看买入之后
            else:
                _hi = max(float(q.get('high') or 0), float(q.get('now') or 0), float(peaks.get(h['code']) or 0))
        except Exception:
            _hi = float(peaks.get(h['code']) or 0)
        peaks[h['code']] = round(_hi, 3)
        h['peak'] = _hi
    state['peaks'] = peaks
    try:
        save_cloud_peaks(peaks)
    except Exception as _e:
        log('peaks 保存异常：%s' % _e)
    # PATCH-19（2026-12-03 17:20 用户定稿）：从未盈利过（峰值<成本×1.03）的仓位，
    # 硬止损由 −5% 收到 −3%，压平均亏损；已盈利过的仓位走 trail 三闸，不受此条影响。
    _hs = c.get('hard_sl') or {}
    if _hs.get('enable') and str(_hs.get('since') or '') <= day:
        # PATCH-19b（2026-12-10 09:26 用户口径）：未盈利（峰值<成本×(1+arm)）仓位止损默认 -1.5%，
        # 触线即快速卖出；若 rebound.json 判定该票「3 日内强力反弹」则放宽到 -5%。
        _rb = {}
        try:
            _rb = (json.load(io.open(os.path.join(BASE, str(_hs.get('rebound_file') or 'rebound.json')), encoding='utf-8')).get('items') or {})
        except Exception as _e:
            log('rebound.json 读取失败，全部按默认 -%s%% 处理：%s' % (_hs.get('pct', 1.5), _e))
        for h in holds:
            if h['qty'] <= 0 or h.get('trail_half_done'):
                continue
            _ca = h['cost'] / h['qty']
            _pk = float(h.get('peak') or 0)
            if _ca > 0 and _pk < _ca * (1 + float(_hs.get('arm_pct', 2.0)) / 100.0):
                _strong = bool((_rb.get(h['code']) or {}).get('strong'))
                _pct = float(_hs.get('rebound_pct', 5.0)) if _strong else float(_hs.get('pct', 1.5))
                _newsl = round(_ca * (1 - _pct / 100.0), 3)
                if abs(float(h.get('sl') or 0) - _newsl) > 1e-9:
                    log('PATCH-19b 未盈利止损 %s %.3f -> %.3f（成本 -%.1f%%，强力反弹=%s）'
                        % (h['code'], float(h.get('sl') or 0), _newsl, _pct, _strong))
                    h['sl'] = _newsl
    # PATCH-17b 半仓锁利后的保本止损：已卖半仓的票，止损上移到成本价
    th = state.get('trail_half') or {}
    th = {k: v for k, v in th.items() if k in _codes_now}
    for h in holds:
        _v = th.get(h['code'])
        if _v:
            _c = float(_v.get('sl') or _v.get('cost') or 0)
            if _c > 0:
                h['trail_half_done'] = True
                if float(h.get('sl') or 0) < _c:
                    h['sl'] = round(_c, 3)
    state['trail_half'] = th

    # PATCH-18 满仓换股：先算是否有买区票 + 弱票可换
    _swap_code, _swap_why = (None, '')
    try:
        if len(holds) >= int((c.get('max_hold') or 3)):
            _swap_code, _swap_why = pick_swap(holds, get_quotes([s['code'] for s in (json.load(io.open(os.path.join(BASE, 'short_term_rec.json'), encoding='utf-8')).get('stocks') or [])] + [h['code'] for h in holds]), state, c, day, bought_today=set(lots_today.keys()))
            if _swap_code:
                log('PATCH-18 换股候选：卖出 %s（%s）' % (_swap_code, _swap_why))
            elif _swap_why:
                log('PATCH-18 换股未触发：%s' % _swap_why)
    except Exception as e:
        log('PATCH-18 换股计算异常：%s' % e)

    # PATCH-28（2026-12-10）：止盈延展状态，一旦判定有空间，后续只走移动止盈
    _tx = {k: v for k, v in (state.get('tp_extend') or {}).items() if k in _codes_now}
    state['tp_extend'] = _tx
    for h in holds:
        q = quotes.get(h['code'][-6:])
        if not q:
            continue
        if _tx.get(h['code']):
            h['tp_extend'] = _tx[h['code']]
        price = q['now']
        cost_avg = (h['cost'] / h['qty']) if h['qty'] > 0 else 0
        _rt = 0.0
        _sc = 0
        _det = []
        reason = decide(h, price, hm, is_friday, day, c.get('rules', {}), c.get('intraday') or {}, q=q)
        # PATCH-28：触及止盈先看空间。有空间转移动止盈继续持有；没空间照常落袋。
        _ptx = c.get('tp_extend') or {}
        if reason == '止盈' and _ptx.get('enable', True):
            if h.get('tp_extend'):
                reason = None
            else:
                try:
                    _ok, _d2, _s2 = tp_extend_ok(h, q, c, idx_pct)
                    if _ok:
                        state.setdefault('tp_extend', {})[h['code']] = {
                            'since': time.strftime(PCT + 'Y-' + PCT + 'm-' + PCT + 'd ' + PCT + 'H:' + PCT + 'M:' + PCT + 'S'),
                            'tp': h['tp'], 'score': _s2}
                        h['tp_extend'] = state['tp_extend'][h['code']]
                        log('  TP-EXTEND ' + h['code'] + ' 触止盈' + str(h['tp']) + ' 判定有空间(评分' + str(_s2) + '：' + '、'.join(_d2[:4]) + ') -> 继续持有，改移动止盈')
                        reason = None
                        _sc, _det = _s2, _d2
                    else:
                        log('  TP-EXTEND ' + h['code'] + ' 触止盈' + str(h['tp']) + ' 无空间(评分' + str(_s2) + '：' + '、'.join(_d2[:4]) + ') -> 照常落袋')
                except Exception as _e:
                    log('  TP-EXTEND 判定异常 ' + h['code'] + '：' + str(_e))
        # PATCH-28b（2026-12-10 用户口径修正）：延展仓位不按"回落多少"离场，
        # 而是每轮重算还有没有空间：还有空间就继续拿，空间消失才卖（卖在当时的价，可能就是止盈价上方）。
        if not reason and h.get('tp_extend') and _ptx.get('enable', True):
            try:
                _ok3, _d3, _s3 = tp_extend_ok(h, q, c, idx_pct)
                if _ok3:
                    _sc, _det = _s3, _d3
                    try:
                        h['tp_extend']['score'] = _s3
                    except Exception:
                        pass
                else:
                    reason = '止盈延展结束·空间消失(评分' + str(_s3) + ')'
                    log('  TP-END ' + h['code'] + ' 空间消失(评分' + str(_s3) + '：' + '、'.join(_d3[:3]) + ') -> 止盈卖出')
            except Exception as _e:
                log('  TP-END 判定异常 ' + h['code'] + '：' + str(_e))
        # 2026-11-24：无硬规则触发时，再跑一次「预判下行」技术卖出（浮亏/浮盈都会卖）
        pcfg = c.get('predict') or {}
        if not reason and pcfg.get('enable'):
            try:
                _sc, _det, _rt = predict_down(h, q, pcfg, idx_pct)
                if _rt > 0:
                    reason = '预判下行(%d分:%s)' % (_sc, '、'.join(_det[:3]))
                    log('  PREDICT %s 评分=%d 减仓比例=%.0f%% %s'
                        % (h['code'], _sc, _rt * 100, '/'.join(_det)))
            except Exception as e:
                log('  predict fail %s: %s' % (h['code'], e))
        if not reason and _swap_code and h['code'] == _swap_code:
            reason = '换股腾位(%s)' % _swap_why
        pct = (price / cost_avg - 1) * 100 if cost_avg else 0
        intra = c.get('intraday') or {}
        note = ''
        if intra.get('enable') and cost_avg > 0:
            tp_p = float(intra.get('tp_pct', 2.0))
            sl_p = float(intra.get('sl_pct', 1.2))
            need = (cost_avg * (1 + tp_p / 100.0) / price - 1) * 100 if price else 0
            note = ' | 日内 止盈差%+.2f%% 止损距%+.2f%%' % (need, (cost_avg * (1 - sl_p / 100.0) / price - 1) * 100)
        log('  %s %s qty=%.0f 成本%.3f 现价%.2f (%+.2f%%) tp=%.2f sl=%.2f -> %s%s'
            % (h['code'], h['name'], h['qty'], cost_avg, price, pct, h['tp'], h['sl'],
               reason or '持有', note))
        dec_rows.append({'code': h['code'], 'name': h['name'], 'px': price,
                         'tp': h['tp'], 'sl': h['sl'],
                         'cost': (round(cost_avg, 3) if cost_avg else 0),
                         'qty': h['qty'], 'score': int(_sc), 'det': list(_det)[:3],
                         'act': 'sell' if reason else 'hold', 'reason': reason or ''})
        if not reason:
            continue
        # PATCH-23（2026-12-09）：买入 3 分钟内不许按软理由卖出。
        # 事故：11:05:36 买入星网锐捷 100 股 @25.26，11:06:34 就以「锁利」理由卖出 @25.25，
        # 58 秒白折腾一趟、倒贴手续费。硬止损/破位/清仓类信号不受此限。
        try:
            _ba = float(h.get('buyAt') or 0)
            # PATCH-31（2026-12-10 14:40）：只有"硬"信号能突破 3 分钟闸。
            # 事故根因：原因文案「峰值跟踪止损(...)」里带"止损"两个字，被当硬止损放行，
            # 买入 58 秒就被清仓。现在按词根精确判定，跟踪/锁利/回撤一律算软理由。
            _hard = (('破位' in reason) or ('清仓' in reason) or ('跌停' in reason)
                     or (('止损' in reason) and ('跟踪' not in reason) and ('锁利' not in reason))
                     or reason.startswith('止盈'))
            if _ba and (time.time() - _ba) < 180 and not _hard:
                log('  SKIP %s：持有不足 3 分钟（%d 秒），软理由不卖，防 T+0 来回吃手续费'
                    % (h['code'], int(time.time() - _ba)))
                continue
        except Exception:
            pass
        if solds_today.get(h['code'], 0) >= max(1, lots_today.get(h['code'], 1)):
            log('  SKIP %s：本日已卖出 %d 笔 >= 买入 %d 笔，防重复卖出'
                % (h['code'], solds_today.get(h['code'], 0), lots_today.get(h['code'], 1)))
            continue
        key = h['code']
        prev = pend.get(key) or {}
        cnt = int(prev.get('cnt') or 0) + 1 if prev.get('reason') == reason else 1
        need = int(c.get('confirm_rounds', 2))
        # PATCH-20261119-01 止损一轮即走：止损/日内止损不等第二轮确认
        # 根因：guard_daemon 08:34 后死亡 + session 935 才开始 + confirm_rounds=2 再等一轮，
        #       三层延迟叠加，飞乐音响 09:31 已跌破 4.6265，人工到 09:31 才卖在 4.63，
        #       若守卫正常应更早离场。止损属风控，宁可早走不可拖。
        if reason and ('止损' in str(reason)):
            need = 1
        if cnt >= need:
            _ratio = 1.0
            if reason.startswith('预判下行('):
                try:
                    _ratio = float(_rt or 1.0)
                except Exception:
                    _ratio = 1.0
            elif reason.startswith('盈利回撤锁利-半仓'):
                _ratio = float((c.get('rules', {}).get('trail') or {}).get('sell_ratio', 0.34))
            _q = float(h['qty'])
            if _ratio < 1.0:
                _q = float(int(_q * _ratio / 100) * 100)   # 整手向下
                if _q <= 0:
                    _q = min(100.0, float(h['qty']))
                # 2026-12-03 17:40：锁利只卖 1/3，剩余必须留足 1 手，否则退化为半仓
                if float(h['qty']) - _q < 100:
                    _q = max(100.0, float(h['qty']) - 100)
            actions.append({'h': h, 'price': price, 'reason': reason, 'qty': _q})
        else:
            new_pend[key] = {'reason': reason, 'cnt': cnt, 'at': time.time()}

    # 未触发的一律清空 pending
    for k in list(pend.keys()):
        if k not in new_pend and k not in [a['h']['code'] for a in actions]:
            pass
    try:
        io.open(PEND_PATH, 'w', encoding='utf-8').write(json.dumps(new_pend, ensure_ascii=False))
    except Exception as e:
        log('pending write fail: %s' % e)

    # 决策快照落盘 + 推 V3（页面同源展示/卖出依据）
    try:
        _dd = {'at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'src': SRC, 'date': day,
               'idx': (round(idx_pct, 2) if isinstance(idx_pct, (int, float)) else None),
               'session': [hm, c.get('session') or {}], 'hold': dec_rows}
        io.open(DEC_PATH, 'w', encoding='utf-8').write(json.dumps(_dd, ensure_ascii=False, indent=1))
        push_decisions(_dd)
    except Exception as e:
        log('decisions fail: %s' % e)

    # n27 持仓快照推 V3：页面以 holdings.json 为两端权威（手机/电脑同一份持仓）
    try:
        if time.time() - _SYNC_HOLD.get('at', 0) > 300:
            _SYNC_HOLD['at'] = time.time()
            _r = __import__('subprocess').run([sys.executable, os.path.join(BASE, 'sync_holdings_v3.py')],
                                              capture_output=True, text=True, timeout=150)
            _line = ((_r.stdout or _r.stderr).strip().splitlines() or [''])[0]
            log('sync_holdings: ' + _line)
    except Exception as e:
        log('sync_holdings fail: %s' % e)

    if not actions:
        log('no action this round')
        # 即使不动作也要对账：账本可用资金漂了就地按流水纠正
        reconcile_cash(d, trades, budget, auto_push=True)
        return {'acted': 0}

    if dry:
        for a in actions:
            log('DRY-RUN would sell %s %s qty=%.0f @%.2f reason=%s'
                % (a['h']['code'], a['h']['name'], a['h']['qty'], a['price'], a['reason']))
        return {'acted': 0, 'dry': len(actions)}

    # 二次校验：push 前重新 pull 一次，避免与手机端同一秒判定造成双卖
    logs_pre = None
    snap2 = pull_snapshot()
    if snap2:
        d2 = snap2.get('d', {})
        tr2 = trades_val(d2.get('myTrades'))
        holds2 = {}
        for h2 in build_holdings(tr2):
            holds2[h2['code']] = h2['qty']
        kept = []
        for a in actions:
            if holds2.get(a['h']['code'], 0) >= a['qty']:
                kept.append(a)
            else:
                log('SKIP %s：持仓已被手机端处理（需 %s -> 实际 %s）'
                    % (a['h']['code'], a['qty'], holds2.get(a['h']['code'])))
        actions = kept
        trades = tr2
        budget = float(parse_val(d2.get('myBudget'), budget) or budget)
        d = d2
        logs0 = parse_val(d.get('myAutoLog'), [])
        if isinstance(logs0, list):
            logs_pre = logs0
        else:
            logs_pre = []

    if not actions:
        log('all actions cancelled after re-check')
        return {'acted': 0, 'recheck_cancel': True}

    # 执行卖出：构造新 trades + budget + 日志
    new_trades = list(trades)
    logs = logs_pre if isinstance(logs_pre, list) else parse_val(d.get('myAutoLog'), [])
    if not isinstance(logs, list):
        logs = []
    ts_txt = datetime.datetime.now().strftime('%Y/%m/%d %H:%M:%S')
    for a in actions:
        h, price, reason = a['h'], a['price'], a['reason']
        qty = float(a.get('qty') or h['qty'])
        amount = round(price * qty, 2)
        fee = calc_fee_sell(amount)
        new_trades.append({'type': 'sell', 'code': h['code'], 'name': h['name'], 'price': price,
                           'qty': qty, 'amount': amount, 'fee': fee, 'time': ts_txt,
                           'auto': True, 'reason': reason, 'src': SRC})
        budget += amount - fee
        pnl = amount - (h['cost'] / h['qty'] * qty if h['qty'] else 0) - fee
        logs.insert(0, '[%s] 🤖 云端卖出 · %s %.0f股 @¥%.2f（%s）回款¥%.2f｜本笔盈亏约%+.0f元'
                    % (datetime.datetime.now().strftime('%H:%M'), h['name'], qty, price, reason,
                       amount - fee, pnl))
        log('SOLD %s %s qty=%.0f @%.2f reason=%s pnl=%+.2f'
            % (h['code'], h['name'], qty, price, reason, pnl))

    d['myTrades'] = json.dumps(new_trades, ensure_ascii=False)
    # 写盘前统一按流水校准可用资金，避免客户端预算漂移被继承下来
    budget = reconcile_cash(d, new_trades, budget)
    d['myBudget'] = str(round(budget, 2))
    d['myAutoLog'] = json.dumps(logs[:30], ensure_ascii=False)

    # 记录本日已卖出代码，防止旧快照回滚后被重复卖出
    try:
        st = load_state()
        _th = st.get('trail_half') or {}
        for a in actions:
            if str(a.get('reason') or '').startswith('盈利回撤锁利-半仓'):
                _h = a['h']
                _ca = (_h['cost'] / _h['qty']) if _h['qty'] else 0
                _px0 = float(a.get('price') or _ca)
                # 保本止损：仍在成本上方→成本线；已跌破成本→给剩余半仓 1% 缓冲，避免下一轮瞬清
                _sl0 = round(_ca, 3) if _px0 >= _ca else round(_px0 * 0.99, 3)
                _th[_h['code']] = {'cost': round(_ca, 3), 'sl': _sl0,
                                   'at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
                                   'qty_sold': a.get('qty')}
                log('PATCH-17b 半仓锁利登记 %s 成本%.3f 剩余仓止损上移至成本线' % (_h['code'], _ca))
        st['trail_half'] = _th
        for a in actions:
            if str(a.get('reason') or '').startswith('换股腾位'):
                sw = st.get('swap_done') or {}
                _lst = sw.get(day)
                if isinstance(_lst, str):
                    _lst = [{'code': _lst, 'at': 0}]
                _lst = list(_lst or [])
                _lst.append({'code': a['h']['code'], 'at': time.time()})
                sw[day] = _lst
                st['swap_done'] = sw
                log('PATCH-18 今日换股第 %d 次：卖出 %s' % (len(_lst), a['h']['code']))
        sold = st.get('sold') or {}
        lst = list(sold.get(day) or [])
        for a in actions:
            if a['h']['code'] not in lst:
                lst.append(a['h']['code'])
        sold[day] = lst
        st['sold'] = sold
        cnts = st.get('counts') or {}
        cnts[day] = max(int(cnts.get(day) or 0), int(parse_val(d.get('tc'), 0) or 0) + len(actions))
        st['counts'] = cnts
        save_state(st)
    except Exception as e:
        log('sold-record fail: %s' % e)
    try:
        code = push_snapshot(d, time.time() * 1000)
        log('pushed status=%s' % code)
        # 卖出成功后必须把「成交后的权威账本」记为 lastGood，
        # 否则下一轮回滚闸门会拿成交前的旧账本把本次卖出覆盖掉（2026-11-18 实盘已踩坑）
        try:
            st2 = load_state()
            st2['lastGood'] = {'at': time.time(), 'd': d, 'compact': 1, 'src': SRC, 'lock': 1, 'owner': OWNER}
            cnts2 = st2.get('counts') or {}
            cnts2[day] = max(int(cnts2.get(day) or 0), len(new_trades))
            st2['counts'] = cnts2
            save_state(st2)
        except Exception as e2:
            log('lastGood update fail: %s' % e2)
    except Exception as e:
        log('push fail: %s' % e)
        # 推送失败：把本轮动作写回 pending，下一轮直接重试卖出，不会因为丢了 push 就漏卖
        try:
            need = int(c.get('confirm_rounds', 2))
            retry_pend = dict(new_pend)
            for a in actions:
                retry_pend[a['h']['code']] = {'reason': a['reason'], 'cnt': need, 'at': time.time()}
            io.open(PEND_PATH, 'w', encoding='utf-8').write(json.dumps(retry_pend, ensure_ascii=False))
            log('pending restored for retry: %s' % list(retry_pend.keys()))
        except Exception as e2:
            log('pending restore fail: %s' % e2)
        return {'acted': 0, 'push_fail': str(e)}
    return {'acted': len(actions)}



REPUB_PATH = os.path.join(BASE, 'guard_republish.json')


def republish(dry=False, min_gap_min=5):
    """把最近一次权威账本按固定周期重推到 ntfy。

    原因：ntfy 免费通道只保留有限时长的消息，而守卫收盘后不再推送；手机端隔夜/周末
    恢复时拉不到权威快照，就会拿本地旧账本顶替（可用 4568.89 这类错误即由此产生）。
    这里不改账本内容，只保证"云端始终有一份可读的权威快照"，且逐轮限频。
    """
    st = load_state()
    last = st.get('lastGood') or {}
    dd = last.get('d')
    if not dd:
        return {'skipped': 'no_lastgood'}
    try:
        rr = json.loads(io.open(REPUB_PATH, encoding='utf-8').read())
    except Exception:
        rr = {}
    gap = (time.time() - float(rr.get('at') or 0)) / 60.0
    trades = len(trades_val(dd.get('myTrades')))
    # PATCH-21（2026-12-09）：republish 原来只认 lastGood，lastGood 被旧快照污染时会
    # 把错误账本（18 笔 / 453.03）反复重推成 canonical，压掉 21 笔权威账本（3539.11）。
    # 规则：重推前先读 GitHub 账本，笔数更多就改推账本，绝不把更旧的口径回灌云端。
    try:
        _lg = _ledger_snapshot(int(time.time() * 1000))
        if _lg and _body_n(_lg) > trades:
            log('PATCH-21 republish 改用账本 %d 笔（lastGood 仅 %d 笔）'
                % (_body_n(_lg), trades))
            dd = _lg.get('d') or dd
            trades = _body_n(_lg)
            last = dict(last, d=dd)
    except Exception as e:
        log('PATCH-21 账本校验失败：%s' % e)
    if gap < min_gap_min:
        return {'skipped': 'fresh', 'gap_min': round(gap, 1), 'trades': trades}
    if dry:
        return {'dry': True, 'trades': trades}
    code = push_snapshot(dd, int(time.time() * 1000))
    io.open(REPUB_PATH, 'w', encoding='utf-8').write(
        json.dumps({'at': int(time.time()), 'code': code, 'trades': trades}, ensure_ascii=False))
    log('REPUBLISH lastGood status=%s trades=%d' % (code, trades))
    return {'republished': code, 'trades': trades}


def main():
    args = sys.argv[1:]
    dry = '--dry' in args
    force = '--force' in args
    _DRY['on'] = dry
    if '--republish' in args:
        try:
            r = republish(dry)
            log('republish result: %s' % json.dumps(r, ensure_ascii=False))
        except Exception as e:
            log('republish fail: %s' % e)
        return
    if '--loop' in args:
        log('loop mode start')
        while True:
            try:
                c = cfg()
                if in_session(c.get('session', {'start_hm': 935, 'end_hm': 1450})):
                    run_once(dry)
                else:
                    log('out of session, idle')
            except Exception as e:
                log('round error: %s' % e)
            time.sleep(60)
    else:
        # --once 也守时段，避免竞价前用昨收价误判；--force 用于人工验证
        c = cfg()
        if not force and not in_session(c.get('session', {'start_hm': 935, 'end_hm': 1450})):
            log('out of session, skip (use --force to override)')
            return
        r = run_once(dry)
        log('result: %s' % json.dumps(r, ensure_ascii=False))


if __name__ == '__main__':
    main()
