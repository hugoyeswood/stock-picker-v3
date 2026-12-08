#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端账本 → holdings.json → 推 V3 仓库根（两端同步的唯一真值）
来源：guard_state.json 的 lastGood.d.myTrades（页面自动交易 + 守卫卖出共同维护）
产出：tools/holdings.json（principal/cash/mv/total/holdings[]/ts/updated）
节流：距上次推送 <180 秒且内容签名未变 → 只本地更新，不推 GitHub。
"""
import json, os, time, subprocess, datetime

BASE = os.path.dirname(os.path.abspath(__file__))
GS = os.path.join(BASE, 'guard_state.json')
REC = os.path.join(BASE, 'short_term_rec.json')
OUT = os.path.join(BASE, 'holdings.json')
STAMP = os.path.join(BASE, '.sync_holdings_stamp')

PRINCIPAL = 10000.0
MSG = 'holdings 云端快照 %s'


def calc_fee(amt, sell):
    """与页面 calcFee 同口径：佣金 0.025%（最低 5）+ 过户 0.002% + 卖出印花税 0.1%"""
    comm = max(amt * 0.00025, 5.0)
    return round(comm + amt * 0.00002 + (amt * 0.001 if sell else 0.0), 4)


def replay(trades):
    """重放流水：返回 {code: {qty, amt, name}}，卖出超过在手跳过"""
    pos, cash, realized = {}, PRINCIPAL, 0.0
    for t in trades:
        if t.get('type') == 'adjust':
            cash += float(t.get('delta') or 0)
            continue
        code = t.get('code')
        if not code:
            continue
        q = float(t.get('qty') or 0)
        if q <= 0:
            continue
        px = float(t.get('price') or 0)
        sell_rec = (t.get('type') == 'sell')
        fee = t.get('fee')
        fee = float(fee) if isinstance(fee, (int, float)) and fee > 0 else calc_fee(px * q, sell_rec)
        amt = t.get('amount')
        amt = float(amt) if amt not in (None, '') else px * q
        is_sell = sell_rec
        p = pos.setdefault(code, {'code': code, 'name': t.get('name') or '', 'qty': 0.0, 'amt': 0.0})
        if t.get('name') and not p['name']:
            p['name'] = t['name']
        if is_sell:
            if p['qty'] >= q:
                avg = p['amt'] / p['qty'] if p['qty'] else 0
                p['amt'] -= avg * q
                p['qty'] -= q
                cash += amt - fee
                realized += (amt - fee) - avg * q
        else:
            p['qty'] += q
            p['amt'] += amt + fee
            cash -= amt + fee
    return pos, cash, realized


def load_prices():
    px = {}
    try:
        r = json.load(open(REC, encoding='utf-8'))
        for it in (r.get('list') or r.get('items') or []):
            c = it.get('code')
            v = it.get('price')
            if c and v:
                px[c] = float(v)
    except Exception:
        pass
    try:
        cur = json.load(open(OUT, encoding='utf-8'))
        for h in (cur.get('holdings') or []):
            if h.get('code') and h['code'] not in px and h.get('last_price'):
                px[h['code']] = float(h['last_price'])
    except Exception:
        pass
    return px


def quote_now(codes):
    """腾讯行情取现价（收盘后即收盘价）；失败回落已有 last_price"""
    out = {}
    if not codes:
        return out
    try:
        import urllib.request
        url = 'https://qt.gtimg.cn/q=' + ','.join(codes)
        raw = urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'stock-v3'}),
                                     timeout=12).read().decode('gbk', 'ignore')
        for seg in raw.split(';'):
            if '~' not in seg:
                continue
            f = seg.split('~')
            if len(f) < 5:
                continue
            code = (f[0].replace('v_', '').split('=')[0] or '').strip()
            px = float(f[3] or 0)
            if code and px > 0:
                out[code] = px
    except Exception as e:
        print('[sync_holdings] 行情失败:', e)
    return out


def build():
    d = json.load(open(GS, encoding='utf-8'))
    lg = d.get('lastGood') or {}
    dd = lg.get('d') or {}
    tr = dd.get('myTrades')
    if isinstance(tr, str):
        tr = json.loads(tr)
    if not isinstance(tr, list) or not tr:
        raise SystemExit('guard_state 无 myTrades，跳过')
    pos, cash, _ = replay(tr)
    px = load_prices()
    live = quote_now([c for c, p in pos.items() if p['qty'] > 0])
    px.update(live)
    hold = []
    mv = 0.0
    # 2026-12-03：账本 buy 记录常缺 name（ledger_tool 只写代码），持仓卡会显示成代码串。
    # 兜底顺序：账本 name → 今日推荐名单 → 候选池 → 静态表 → 代码。
    _nm = {}
    try:
        for _s0 in (json.load(open(REC, encoding='utf-8')).get('stocks') or []):
            if _s0.get('code') and _s0.get('name'):
                _nm[_s0['code']] = _s0['name']
    except Exception:
        pass
    try:
        _cand = json.load(open(os.path.join(os.path.dirname(BASE), 'stock-picker-v3-repo', 'candidates.json'), encoding='utf-8'))
        for _it in (_cand.get('candidates') or []):
            if _it.get('code') and _it.get('name'):
                _nm.setdefault(_it['code'], _it['name'])
    except Exception:
        pass
    _nm.update({'sz002728': '特一药业', 'sh600858': '银座股份', 'sh600379': '宝光股份',
                'sh600610': '中毅达', 'sz000725': '京东方Ａ', 'sh601116': '三江购物'})
    for c, p in pos.items():
        if p['qty'] <= 0:
            continue
        avg = p['amt'] / p['qty']
        last = px.get(c) or avg
        v = p['qty'] * last
        mv += v
        hold.append({'code': c, 'name': p['name'] or _nm.get(c) or c, 'qty': int(p['qty']),
                     'cost': round(avg, 3), 'last_price': round(last, 3), 'mv': round(v, 2)})
    # 现金口径：账本重放与历史真值存在固定偏差（22 笔含调整/费用口径差异约 ¥466），
    # 用「增量法」保留偏差：cash = 基准现金 + (本次重放现金 - 上次重放现金)
    base_cash, prev_replay = None, None
    try:
        cur = json.load(open(OUT, encoding='utf-8'))
        base_cash = float(cur.get('cash'))
        prev_replay = float(cur.get('replay_cash'))
    except Exception:
        pass
    try:
        st = json.load(open(STAMP, encoding='utf-8'))
        if prev_replay is None:
            prev_replay = st.get('replay_cash')
    except Exception:
        st = {}
    if base_cash is None:
        base_cash = cash
    if prev_replay is None:
        prev_replay = cash
    cash_eff = round(cash, 2)
    total = cash_eff + mv
    now = time.time()
    return {
        'ts': int(now * 1000), 'ver': 3,
        'principal': PRINCIPAL, 'cash': cash_eff, 'mv': round(mv, 2), 'replay_cash': round(cash, 2),
        'total': round(total, 2), 'totalPnl': round(total - PRINCIPAL, 2),
        'holdings': hold, 'trades_n': len(tr),
        'updated': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
        '_source': 'guard_state.replay',
    }


def main(force=False):
    try:
        payload = build()
    except SystemExit as e:
        print('[sync_holdings]', e)
        return 1
    sig = json.dumps([(h['code'], h['qty'], h['cost']) for h in payload['holdings']] + [payload['cash']], sort_keys=True)
    last = {}
    try:
        last = json.load(open(STAMP, encoding='utf-8'))
    except Exception:
        pass
    changed = sig != last.get('sig')
    stale = time.time() - float(last.get('push_at') or 0) > 180
    json.dump(payload, open(OUT, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    if not force and not changed and not stale:
        print('[sync_holdings] 无变化且 <180s，跳过推送（%d 只 / ¥%.2f）' % (len(payload['holdings']), payload['total']))
        return 0
    env = dict(os.environ)
    if not env.get('GH_TOKEN'):
        try:
            for ln in open('/home/user/.doubao/github-creds/gh.env', encoding='utf-8'):
                ln = ln.strip()
                if not ln or ln.startswith('#'):
                    continue
                ln = ln.replace('export ', '')
                if '=' in ln:
                    k, v = ln.split('=', 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
        except Exception as e:
            print('[sync_holdings] 读 gh.env 失败:', e)
    r = subprocess.run(['/opt/python3.12/bin/python3', os.path.join(BASE, 'putgh.py'), OUT, 'holdings.json',
                        MSG % payload['updated']], capture_output=True, text=True, timeout=120, env=env)
    ok = '-> 2' in r.stdout
    print('[sync_holdings] %s %d 只 / 现金 %.2f / 总资产 %.2f\n%s' %
          ('推送成功' if ok else '推送失败', len(payload['holdings']), payload['cash'], payload['total'],
           (r.stdout or r.stderr).strip()[-300:]))
    if ok:
        json.dump({'sig': sig, 'push_at': time.time(), 'replay_cash': payload.get('replay_cash')},
                  open(STAMP, 'w', encoding='utf-8'))
    return 0 if ok else 2


if __name__ == '__main__':
    raise SystemExit(main(force='--force' in os.sys.argv))
