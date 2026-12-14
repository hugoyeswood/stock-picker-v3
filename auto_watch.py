#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端自主买入（2026-11-26）——手机页面关闭也能建仓

背景：买入逻辑原来只活在前端 index.html 的 autoTick 里，页面不开就彻底停手；
云端守卫（cloud_guard.py）只做卖出 → 于是出现「一整天零自主买卖」。本脚本把买入补到服务端。

两条候选来源：
 ① 今日推荐 5 只：现价回到买区 entry×0.97 ~ entry×1.00 就买（优先级最高）
 ② 特别关注（淘汰股反弹雷达）：趋势确认才买
    站上 MA5 + MA5≥MA10 + 量比≥1.5 + 观察分≥6 + 当日 +0.5%~+8% + 60日位置<0.5
共同纪律：
- 每日 5 只、总持仓≤5、单只≤凯利 2054（推荐票现金按剩余待建只数均分，保底 1 手）
- 同票连续 2 轮确认才下单；写前二次 pull，手机上先买过就放弃（防双买）
- 2026-11-26 起周五正常建仓；上证跌超 0.5% 当日停手、14:40 后不建仓
- 买入即写 entry / tp=×1.10 / sl=×1.02，卖出一侧仍由 cloud_guard 统一执行（跌破双均线/止盈/止损）

用法：python3 auto_watch.py            # 跑一轮
     python3 auto_watch.py --dry      # 只判定不写入
"""
import io
import json
import os
import sys
import time
import datetime
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import cloud_guard as cg  # 复用同一套账本读写/行情/资金校准

WATCH_PATH = os.path.join(BASE, 'watch.json')
REC_PATH = os.path.join(BASE, 'short_term_rec.json')
HALT_PATH = os.path.join(BASE, 'halt.json')      # risk_guard 熔断标记：存在即禁止开新仓
RISK_CFG_PATH = os.path.join(BASE, 'guard_config.json')
STATE_PATH = os.path.join(BASE, 'auto_watch_state.json')
LOG_PATH = os.path.join(BASE, 'auto_watch.log')

MAX_HOLD = 3
KELLY = 3300
MIN_AMOUNT = 1000          # 特别关注单笔低于 1000 元费率不划算
CONFIRM_ROUNDS = 2          # 特别关注：2 轮确认
REC_CONFIRM = 1             # 推荐票：买区是持续条件，1 轮即执行（2026-11-26 用户“今天有机会就买”，避免等确认时价格跑出买区）
MAX_PER_DAY = 2            # 特别关注每日最多建仓 2 只
BUY_WINDOWS = ((935, 1130), (1300, 1440))
# PATCH-38b（2026-12-14 12:45）：特别关注反弹买入 / 候选池补位一律先关掉。
# 理由：12-14 上午这两条通道买了海通、中农，当天双双止损（-80.70 / -49.29）；
# 这两条通道本质是"抓正在涨的票"，与「不许买在冲高处」冲突，历史胜率也最差。
# 现在只保留最硬的一条：名单票回踩到买区（entry×0.97~×1.00）且过实时闸才买。
# 要恢复把 SPECIAL_BUY 设成 True（或环境变量 SPECIAL_BUY=1），不必改代码。
SPECIAL_BUY = (os.environ.get('SPECIAL_BUY', '0') == '1')


def log(msg):
    line = '[%s] %s' % (datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), msg)
    print(line)
    try:
        with io.open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def load_json(path, default=None):
    try:
        return json.load(io.open(path, encoding='utf-8'))
    except Exception:
        return {} if default is None else default


def load_state():
    return load_json(STATE_PATH, {})


def save_state(st):
    try:
        io.open(STATE_PATH, 'w', encoding='utf-8').write(json.dumps(st, ensure_ascii=False, indent=1))
    except Exception as e:
        log('state save fail: %s' % e)


def now_hm():
    n = datetime.datetime.now()
    return n.hour * 100 + n.minute


def in_buy_window(hm):
    for a, b in BUY_WINDOWS:
        if a <= hm < b:
            return True
    return False


def qualify(item):
    """特别关注趋势确认闸（PATCH-38 说明：这里只做「结构资格」粗筛，用的是池子快照；
    最终能不能下单还必须过 rt_gate 的实时闸，绝不允许快照价放行、实时价追高）"""
    try:
        px = float(item.get('price') or 0)
        ma5 = float(item.get('ma5') or 0)
        ma10 = float(item.get('ma10') or 0)
        chg = float(item.get('chg') or 0)
        lb = float(item.get('lb') or 0)
        pos60 = float(item.get('pos60') or 1)
        score = int(item.get('score') or 0)
    except Exception:
        return False, '字段异常'
    if not (0.5 <= px <= 30):
        return False, '价格不在 0.5~30'
    if not (0.5 <= chg <= 8.0):
        return False, '当日 %.2f%% 不在 +0.5~+8%%' % chg
    if not (ma5 > 0 and ma10 > 0):
        return False, '均线缺失'
    if px < ma5:
        return False, '未站上 MA5(%.2f)' % ma5
    if ma5 < ma10:
        return False, 'MA5(%.2f) < MA10(%.2f)' % (ma5, ma10)
    # PATCH-30：午后（13:00 后）量比门槛 1.5 → 1.2。依据：A 股午后普遍缩量，
    # 13:00 后量比 1.1~1.4 是常态，用上午的 1.5 尺子量，等于下午全池作废（今日 8/8 全被卡）。
    _h = int(time.strftime('%H'))
    _lb_min = 1.2 if _h >= 13 else 1.5
    if lb < _lb_min:
        return False, '量比 %.2f < %.1f（%s）' % (lb, _lb_min, '午后档' if _h >= 13 else '盘中档')
    if score < 6:
        return False, '观察分 %d < 6' % score
    if pos60 >= 0.5:
        return False, '60日位置 %.0f%% 偏高' % (pos60 * 100)
    if 'ST' in str(item.get('name') or '').upper():
        return False, 'ST 不碰'
    return True, '站上MA5 %.2f / MA5≥MA10 / 量比 %.2f / 分 %d' % (ma5, lb, score)


# ---------- PATCH-38（2026-12-14 12:45）实时买点闸 ----------
# 事故：12-14 上午三笔建仓全部买在「当日最高价下方 0.4%~0.9%」的冲高位置——
#   好想你 10.07（当日高 10.11）、海通发展 10.86（高 10.96）、中农联合 12.30（高 12.37），
#   随后一起回落，海通、中农当天破 −1.5% 止损卖出（−80.70 / −49.29）。
# 病根两条：①qualify 判的是关注池快照字段（旧价、旧涨幅），下单却用实时价，判定与执行脱节；
#          ②完全没有「离当日高点多远」这道闸，等于专挑冲高那一下接刀。
# 本闸一律用实时行情，两条买入通道下单前都必须过。
RTC_MAX_CHG = 3.5        # 实时涨幅上限（ALERT 口径，右侧追高不买）
RTC_HOT_CHG = 1.5        # 涨幅超过这条线就算「已经在涨」，要求离高点更远
RTC_MIN_GAP_HOT = 1.2    # 已涨 >1.5% 时，现价距当日最高至少回落 1.2%
RTC_MIN_GAP_COLD = 0.3   # 涨幅 ≤1.5% 的低位票也不许贴最高点买，至少回落 0.3%


def minute_prices(code):
    """当日分时价序列 [(HHMM, price), ...]；取不到返回 None（不误杀）"""
    t = str(code)
    tx = t if t[:2] in ('sh', 'sz', 'bj') else (('sh' if t[0] == '6' else 'sz') + t)
    try:
        req = urllib.request.Request(
            'https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=' + tx,
            headers={'User-Agent': 'Mozilla/5.0'})
        j = json.loads(urllib.request.urlopen(req, timeout=10).read().decode('utf-8', 'ignore'))
        arr = j['data'][tx]['data']['data']
        out = []
        for ln in arr:
            p = str(ln).split()
            if len(p) >= 2:
                try:
                    out.append((p[0], float(p[1])))
                except Exception:
                    continue
        return out or None
    except Exception:
        return None


def rt_gate(code, q, kind='watch'):
    """实时买点闸：返回 (ok, why)。kind 只用于日志语气，闸门一视同仁。"""
    now = float(q.get('now') or 0)
    prev = float(q.get('prev') or 0)
    high = float(q.get('high') or 0)
    op = float(q.get('open') or 0)
    vwap = float(q.get('vwap') or 0)
    if not (now > 0 and prev > 0):
        return True, '行情不全放行'
    chg = (now - prev) / prev * 100.0
    if chg > RTC_MAX_CHG:
        return False, '实时涨幅 %+.2f%% > +%.1f%%（追高区）' % (chg, RTC_MAX_CHG)
    gap = (high - now) / high * 100.0 if high > 0 else 0.0
    need = RTC_MIN_GAP_HOT if chg > RTC_HOT_CHG else RTC_MIN_GAP_COLD
    if gap < need:
        return False, '现价距当日最高只有 %.2f%%（要求 ≥%.1f%%，贴在冲高处不接）' % (gap, need)
    if vwap > 0 and now < vwap:
        return False, '现价 %.2f 已跌破分时均价 %.2f（日内走弱）' % (now, vwap)
    if op > 0 and now < op:
        return False, '现价 %.2f 低于今开 %.2f（日内走弱）' % (now, op)
    ms = minute_prices(code)
    if ms and len(ms) >= 6:
        tail = [p for _, p in ms[-6:]]
        if tail[-1] < tail[0] and tail[-1] <= min(tail[:-1]):
            return False, '最近 5 分钟连续下拐（%.2f → %.2f），下跌中不接' % (tail[0], tail[-1])
    return True, '实时 %+.2f%% / 距高 %.2f%% / 站均价 %.2f' % (chg, gap, vwap)


_EV_CACHE = {}


def ev_gate(code, amp_min=4.0, ptp_min=12.0):
    """2026-11-30 数据闸门：近 20 日日均振幅 ≥4% 且 5 日内先到 +10% 的历史概率 ≥12%。
    否则这只票根本够不到止盈（贝因美类：振幅 2.99%、TP 概率 4.1%、5日EV -0.55%），
    买进去只会占仓位交手续费。取数失败时不误杀（放行）。"""
    if code in _EV_CACHE:
        return _EV_CACHE[code]
    tx = code if str(code)[:2] in ('sh', 'sz', 'bj') else (
        'sh' if str(code)[0] == '6' else 'sz') + str(code)
    try:
        arr = None
        for u in ('https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param=%s,day,,,260,qfq' % tx,
                  'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,,,260,qfq' % tx):
            try:
                req = urllib.request.Request(u, headers={'User-Agent': 'Mozilla/5.0'})
                j = json.loads(urllib.request.urlopen(req, timeout=15).read().decode('utf-8', 'ignore'))
                arr = j['data'][tx].get('qfqday') or j['data'][tx].get('day')
                if arr and len(arr) >= 60:
                    break
            except Exception:
                arr = None
        if not arr:
            raise RuntimeError('kline unavailable')
        cl = [float(r[2]) for r in arr]; hi = [float(r[3]) for r in arr]; lo = [float(r[4]) for r in arr]
        n = len(cl)
        amp = sum((hi[i] - lo[i]) / cl[i] * 100 for i in range(n - 20, n)) / 20.0
        a = b = 0
        for i in range(n - 6):
            base = cl[i]
            for k in range(1, 6):
                if lo[i + k] / base <= 0.95:
                    b += 1; break
                if hi[i + k] / base >= 1.10:
                    a += 1; break
        ptp = a / (a + b) * 100 if (a + b) else 0.0
        ok = (amp >= amp_min and ptp >= ptp_min)
        res = (ok, '振幅%.1f%%/5日触及+10%%概率%.1f%%' % (amp, ptp))
    except Exception as e:
        res = (True, '闸门取数失败放行(%s)' % e)
    _EV_CACHE[code] = res
    return res


def build_cands(rec, items, quotes, holds, bought_today, budget, slots, sold_today=None):
    sold_today = sold_today or set()  # 2026-12-07：当日已卖出（含止损）不再回补，防同日打脸
    # 2026-12-07 修复重复建仓：holds 是 dict 列表，原来 `code in holds` 永远 False；
    # 且账本流水只有 time（12/07 10:09）没有 day 字段，today 过滤同样失效 → 同一票连买两次。
    # 统一按 6 位代码归一，彻底堵住重复买入。
    _h6 = set(str((h or {}).get('code') or '')[-6:] for h in (holds or []) if isinstance(h, dict))
    _b6 = set(str(x)[-6:] for x in (bought_today or set()) if x)
    _s6 = set(str(x)[-6:] for x in (sold_today or set()) if x)
    STOCK_CAP = 3300.0
    cands = []
    # ① 推荐 5 只：现价回到买区就买（优先级 1）
    # PATCH-20b 容错：若整份名单一只都没带 gate_ok 字段，判为上游漏写，放行并告警（fail-open），
    # 避免"字段缺失 → 全站永不建仓"这种静默瘫痪。
    _has_gate = any(('gate_ok' in (x or {})) for x in (rec.get('stocks') or []))
    if not _has_gate and (rec.get('stocks') or []):
        log('  WARN 名单缺 gate_ok 字段（上游漏写），本轮放行不拦截')
    for s in (rec.get('stocks') or []):
        code = s.get('code')
        if not code:
            continue
        _c6 = str(code)[-6:]
        if _c6 in _h6 or _c6 in _b6:
            continue
        if _c6 in _s6:
            log('  SKIP %s：当日已卖出（止损/换股离场），不回补' % code)
            continue
        q = quotes.get(str(code)[-6:])
        if not q:
            continue
        px = float(q['now'])
        entry = float(s.get('entry') or 0)
        chg = float(q.get('chg') or 0)
        if not (entry > 0 and entry * 0.97 <= px <= entry * 1.0):  # PATCH-38：买区上沿收到推荐价，不再允许 ×1.005 买在上方
            continue
        if chg <= -1.5:   # 买区不是接飞刀：当日已跌超 1.5% 说明买区是被砸下来的，不买
            log('  SKIP %s：当日 %.2f%% ≤ -1.5%%，弱势不接' % (code, chg))
            continue
        # PATCH-20（2026-12-03 18:30）：买前闸门从"前端红标"升级为后端硬闸。
        # 依据：48 样本回放，gate_ok=1 组期望 -0.56%/胜率40%，未过/无标记组 -1.96%/胜率18%。
        _g = s.get('gate_ok')
        # PATCH-30（2026-12-10 14:20）：gate_ok=None 不是"未过"，而是上游算的时候 K 线取数抖动没算出来。
        # 事故：13:46 长城电工（本站在买区的推荐票）因 gate_ok=None 被拦，整下午一张单都没下。
        # 处理：None 时本地重算 2 次；重算 PASS 放行（WARN 记录），仍失败才拦。显式 0 维持硬拦。
        if _has_gate and _g in (None, ''):
            _ok = None
            for _try in range(2):
                try:
                    import gate_recs as _G
                    _ok = _G.check(code)
                    if _ok:
                        break
                except Exception as _e:
                    log('  WARN gate 重算失败 %s 第%d次：%s' % (code, _try + 1, _e))
                    _ok = None
                time.sleep(1)
            if _ok and _ok.get('verdict') == 'PASS':
                log('  WARN %s %s gate_ok 上游缺失，本地重算 PASS(pos=%.2f)，本轮放行'
                    % (code, s.get('name'), float(_ok.get('pos') or 0)))
                _g = 1
            else:
                log('  SKIP %s %s：gate_ok 缺失且本地重算未过，不建仓' % (code, s.get('name')))
                continue
        if _has_gate and _g in (0, '0', False):
            log('  SKIP %s %s：买前闸门未过(gate_ok=%s)，不建仓' % (code, s.get('name'), _g))
            continue
        # 2026-11-30 数据闸门：5 日内够不到 +10% 的低波动票不买（贝因美类 5日EV -0.55%）
        ok_ev, ev_why = ev_gate(code)
        if not ok_ev:
            log('  SKIP %s %s：%s' % (code, s.get('name'), ev_why))
            continue
        # PATCH-38 实时买点闸（推荐票同样不许贴当日最高/跌破均价买）
        ok_rt, rt_why = rt_gate(code, q, kind='rec')
        if not ok_rt:
            log('  SKIP %s %s：%s' % (code, s.get('name'), rt_why))
            continue
        slot_cash = min(KELLY, budget / max(1, slots))
        qty = int(slot_cash / px / 100) * 100 if px > 0 else 0
        if px * qty > STOCK_CAP:   # 单票金额硬顶 3300（防 slot 计算跑偏）
            qty = int(STOCK_CAP / px / 100) * 100
        if qty < 100 and budget >= px * 100 * 1.002:
            qty = 100
        if qty < 100 or px * qty > budget:
            continue
        cands.append({
            'prio': 1, 'code': code, 'name': s.get('name') or q.get('name') or code,
            'px': px, 'qty': qty, 'entry': entry, 'score': 10,
            'tp': float(s.get('take_profit') or round(entry * 1.10, 2)),
            'sl': float(s.get('stop_loss') or round(entry * 0.985, 2)),  # PATCH-35 兜底改 -1.5%，×1.02 是盈利后锁利线，不能当初始止损
            'why': '现价%.2f 回到买区 %.2f~%.2f' % (px, entry * 0.97, entry * 1.0),
            'key': 'rec:%s:%.2f' % (code, entry),
            'tag': '推荐名单买区买入',
        })
    # ② 特别关注：趋势确认才买（优先级 2）
    if not SPECIAL_BUY:
        log('  SKIP 特别关注通道：PATCH-38b 已暂停（只买名单票买区），支持 SPECIAL_BUY=1 恢复')
        items = []
    for it in items:
        code = it.get('code')
        q = quotes.get(str(code)[-6:])
        if not code or not q:
            continue
        ok, why = qualify(it)
        if not ok:
            log('  SKIP %s %s：%s' % (code, it.get('name'), why))
            continue
        if str(code)[-6:] in _h6:
            log('  SKIP %s：已持仓' % code)
            continue
        if str(code)[-6:] in _b6:
            log('  SKIP %s：今日已买过' % code)
            continue
        # PATCH-29c（2026-12-10）：当日已卖出（含止盈/止损）的票禁止当日回补，
        # 否则会出现「10:53 止盈卖出、10:55 又追回来」这种来回打脸、白交手续费。
        if str(code)[-6:] in _s6:
            log('  SKIP %s：当日已卖出，不回补' % code)
            continue
        score = int(it.get('score') or 0)
        px = float(q['now'])
        cap = KELLY if score >= 7 else 1500
        qty = int(min(cap, budget, STOCK_CAP) / px / 100) * 100 if px > 0 else 0
        if qty < 100:
            log('  SKIP %s：额度不足 1 手' % code)
            continue
        amt = px * qty
        if amt < MIN_AMOUNT or amt > budget:
            log('  SKIP %s：金额 %.0f 不合规' % (code, amt))
            continue
        # PATCH-38 实时买点闸（12-14 海通/中农买在贴高处后当天止损，就是缺这道）
        ok_rt, rt_why = rt_gate(code, q, kind='watch')
        if not ok_rt:
            log('  SKIP %s %s：%s' % (code, it.get('name'), rt_why))
            continue
        log('  RT-OK %s %s：%s' % (code, it.get('name'), rt_why))
        cands.append({
            'prio': 2, 'code': code, 'name': it.get('name') or q.get('name') or code,
            'px': px, 'qty': qty, 'entry': px, 'score': score,
            'tp': round(px * 1.10, 2), 'sl': round(px * 0.985, 2),  # PATCH-35 初始止损 -1.5%（原 ×1.02 会让止损线高于买入价，一建仓就必卖）
            'why': why, 'key': 'watch:%s:%d' % (code, score),
            'tag': '特别关注反弹买入(%d分)' % score,
        })
    # PATCH-29（2026-12-10 用户要求「不要有空仓期」）：名单和关注池都没有票可买时，
    # 从今日候选池（candidates.json 全市场筛选前 15 + data.json）直接补位，空仓立刻重新上仓。
    # 条件：0.5~30 元、当日 0~+6 个点（不追高、不接飞刀）、站上 MA5、MA5>=MA10、
    #      60 日区间位置 <0.5、非 ST、观察分 >=6、未持仓、今日未买过、当日未卖出过。
    if slots > 0 and not cands and SPECIAL_BUY:
        try:
            pool = []
            for pth in (os.path.join(BASE, 'candidates.json'),
                        os.path.join(os.path.dirname(BASE), 'stock-picker-v3-repo', 'candidates.json'),
                        os.path.join(BASE, 'data.json'),
                        os.path.join(os.path.dirname(BASE), 'stock-picker-v3-repo', 'data.json')):
                dd = load_json(pth, {}) or {}
                arr = dd.get('candidates') or dd.get('items') or []
                for x in arr:
                    if isinstance(x, dict):
                        pool.append(x)
            seen = set()
            uniq = []
            for it in pool:
                c6 = str(it.get('code') or '')[-6:]
                if not c6 or c6 in seen:
                    continue
                seen.add(c6)
                uniq.append(it)
            take = min(slots, 3)
            codes = []
            for it in uniq:
                c6 = str(it.get('code') or '')[-6:]
                if c6 in _h6 or c6 in _b6 or c6 in _s6:
                    continue
                codes.append(str(it.get('code')))
            qs = cg.get_quotes(codes) if codes else {}
            try:
                rb = (load_json(os.path.join(BASE, 'rebound.json'), {}) or {}).get('items') or {}
            except Exception:
                rb = {}
            picks = []
            for it in uniq:
                code = str(it.get('code') or '')
                c6 = code[-6:]
                if not c6 or c6 in _h6 or c6 in _b6 or c6 in _s6:
                    continue
                q = qs.get(c6) or {}
                px = float(q.get('now') or it.get('price') or 0)
                if not (0.5 <= px <= 30):
                    continue
                chg = q.get('chg')
                chg = float(chg if chg is not None else (it.get('chg') or 0))
                if not (0.0 <= chg <= 6.0):
                    continue
                if 'ST' in str(it.get('name') or '').upper():
                    continue
                sc = int(it.get('score') or 0)
                if sc < 6:
                    continue
                kl = it.get('kline') or []
                try:
                    cl = [float(r[2]) for r in kl if len(r) >= 3]
                except Exception:
                    cl = []
                if len(cl) < 10:
                    continue
                ma5 = sum(cl[-5:]) / 5.0
                ma10 = sum(cl[-10:]) / 10.0
                if not (px >= ma5 and ma5 >= ma10):
                    continue
                win = cl[-60:] if len(cl) >= 60 else cl
                lo, hi = min(win), max(win)
                pos60 = (px - lo) / (hi - lo) if hi > lo else 1.0
                if pos60 >= 0.5:
                    continue
                slot_cash = min(KELLY, budget / max(1, take))
                qty = int(slot_cash / px / 100) * 100
                if px * qty > STOCK_CAP:
                    qty = int(STOCK_CAP / px / 100) * 100
                if qty < 100 or px * qty > budget:
                    continue
                strong = bool((rb.get(code) or {}).get('strong'))
                sl = round(px * (0.95 if strong else 0.985), 3)
                picks.append({
                    'prio': 1, 'code': code, 'name': it.get('name') or q.get('name') or code,
                    'px': px, 'qty': qty, 'entry': px, 'score': sc,
                    'tp': round(px * 1.10, 2), 'sl': sl,
                    'why': '空仓补位：当日' + str(round(chg, 1)) + '个点 / 站上MA5 ' + str(round(ma5, 2))
                           + ' / 60日位置' + str(round(pos60 * 100)) + '分位 / 观察分' + str(sc),
                    'key': 'flat:' + c6 + ':' + str(round(px, 2)),
                    'tag': '空仓补位买入',
                })
            picks.sort(key=lambda x: -int(x.get('score') or 0))
            cands.extend(picks[:take])
            if picks:
                log('  PATCH-29 空仓补位候选 %d 只：%s'
                    % (len(picks[:take]), '、'.join(x['name'] + '(' + x['code'] + ')' for x in picks[:take])))
            else:
                log('  PATCH-29 空仓补位：候选池 %d 只无一过闸（涨幅/均线/位置/评分）' % len(uniq))
        except Exception as e:
            log('  PATCH-29 空仓补位异常：' + str(e))

    return cands


def main(dry=False, force=False):
    # 2026-11-26 用户指令：以后周五正常买卖，原来的『周五不建仓』已取消
    if not (force and dry) and not in_buy_window(now_hm()):
        log('不在建仓时段（09:35-11:30 / 13:00-14:40），跳过')
        return {'skipped': 'window'}

    watch = load_json(WATCH_PATH)
    items = watch.get('items') or []
    rec = load_json(REC_PATH)
    if not items and not (rec.get('stocks') or []):
        log('无候选来源（watch.json 与 short_term_rec.json 都空）')
        return {'skipped': 'no_source'}

    # 熔断闸门（2026-11-30 修复）：rec.halt 或 tools/halt.json 任一为真即禁止「新开仓」
    # 此前 auto_watch 不读 halt，导致 09:35 熔断状态下仍用现金买入贝因美 400 股
    # 熔断期只保留「同额换股」通道：当日卖出回款 - 当日已买入金额 = 可换股额度
    hit_halt, halt_why = False, ''
    if rec.get('halt'):
        hit_halt, halt_why = True, rec.get('halt_reason') or 'rec.halt=true'
    else:
        _h = load_json(HALT_PATH, {})
        if isinstance(_h, dict) and _h.get('halt'):
            hit_halt, halt_why = True, _h.get('reason') or 'halt.json 存在'

    snap = cg.pull_snapshot()
    if not snap:
        log('云端账本不可用，跳过（不伪造写入）')
        return {'skipped': 'no_snapshot'}
    d = snap.get('d', {}) or {}
    trades = cg.norm_trades(cg.parse_val(d.get('myTrades'), []))
    budget = float(cg.parse_val(d.get('myBudget'), 0) or 0)
    if str(cg.parse_val(d.get('autoTradeOn'), '1')) == '0':
        log('自动交易已关闭（autoTradeOn=0），跳过')
        return {'skipped': 'auto_off'}

    # PATCH-20（2026-12-09）：快照滞后于账本时禁止凭旧账下单，这是当日「青龙重复建仓」的根因。
    # 10:34:40 青龙已买入并写入账本，但 ntfy 快照仍是 17 笔 / 现金 3584.09，
    # 10:37:35 本脚本按旧快照又买 300 股 → 账本 19 笔、可用资金 -2663.04。
    try:
        _lg = cg._ledger_snapshot(int(datetime.datetime.now().timestamp() * 1000))
        if _lg and cg._body_n(_lg) > len(trades):
            log('PATCH-20 账本 %d 笔 > 快照 %d 笔，改用账本口径（防重复建仓）'
                % (cg._body_n(_lg), len(trades)))
            d = _lg.get('d', {}) or {}
            trades = cg.norm_trades(cg.parse_val(d.get('myTrades'), []))
            budget = float(cg.parse_val(d.get('myBudget'), budget) or budget)
    except Exception as e:
        log('PATCH-20 账本校验失败：%s' % e)

    holds = cg.build_holdings(trades)
    day = datetime.datetime.now().strftime('%Y-%m-%d')
    st = load_state()
    pend = st.get('pend') or {}
    today_watch = (st.get('buy') or {}).get(day) or []

    bought_today = set()
    sold_today = set()
    _mmdd = datetime.datetime.now().strftime('%m/%d')
    for t in trades:
        _d = str(t.get('day') or '')
        _tm = str(t.get('time') or '')
        if _d != day and not (_tm.startswith(_mmdd) or _tm.startswith(day)):
            continue
        if t.get('type') == 'sell':
            sold_today.add(t.get('code'))
        if t.get('type') == 'buy' or (t.get('type') is None and t.get('auto') and not t.get('reason')):
            bought_today.add(t.get('code'))

    slots = MAX_HOLD - len(holds)
    if slots <= 0:
        log('持仓已满 %d 只，不再新建' % len(holds))
        return {'skipped': 'full'}

    # 熔断期额度闸门：只许「同额换股」
    if hit_halt:
        md = datetime.datetime.now().strftime('%m/%d')
        def _today(t):
            d0 = str(t.get('day') or '')
            if d0:
                return d0 == day
            tm = str(t.get('time') or '')
            return tm.startswith(md) or tm.startswith(day)
        sold = sum(float(t.get('amount') or 0) for t in trades if t.get('type') == 'sell' and _today(t))
        bought = sum(float(t.get('amount') or 0) for t in trades if t.get('type') == 'buy' and _today(t))
        swap_cap = round(sold - bought, 2)
        if swap_cap < 500:
            log('资金熔断中，禁止开新仓：%s（当日卖出回款 %.2f - 已买 %.2f = 换股额度 %.2f，不足）'
                % (halt_why, sold, bought, swap_cap))
            return {'skipped': 'halt', 'halt_reason': halt_why, 'swap_cap': swap_cap}
        budget = min(budget, swap_cap)
        log('资金熔断中·同额换股模式：卖出回款 %.2f，已买 %.2f，本轮可用 %.2f' % (sold, bought, budget))

    # 大盘风控：上证跌超 0.5% 当日不建仓（与页面 buy_gate G1 同源）
    idx_chg = None
    try:
        iq = cg.get_quotes(['sh000001']).get('000001') or {}
        idx_chg = float(iq.get('chg') or 0)
    except Exception:
        idx_chg = None
    if idx_chg is not None and idx_chg <= -0.5:
        log('上证 %.2f%% ≤ -0.5%%，风控停手' % idx_chg)
        return {'skipped': 'index_weak'}

    all_codes = [i.get('code') for i in items if i.get('code')]
    all_codes += [s.get('code') for s in (rec.get('stocks') or []) if s.get('code')]
    quotes = cg.get_quotes(sorted(set(all_codes)))

    cands = build_cands(rec, items, quotes, holds, bought_today, budget, slots, sold_today)
    # 2026-12-07：当日已卖出（止损/换股）的票，无论走推荐通道还是特别关注通道，一律不回补
    _sold6 = set(str(x)[-6:] for x in sold_today)
    # 2026-12-07：账本结转会把已平仓票压缩成 adjust，卖出记录消失 → 用落地文件兜住当日黑名单
    try:
        _sd = json.load(open(os.path.join(BASE, 'sold_today.json'), encoding='utf-8'))
        if str(_sd.get('date')) == datetime.datetime.now().strftime('%Y-%m-%d'):
            _sold6 |= set(str(x)[-6:] for x in (_sd.get('codes') or []))
    except Exception:
        pass
    _drop = [c for c in cands if str(c.get('code'))[-6:] in _sold6]
    if _drop:
        for c in _drop:
            log('  SKIP %s：当日已卖出（止损/换股离场），不回补' % c.get('code'))
        cands = [c for c in cands if str(c.get('code'))[-6:] not in _sold6]

    # 连续确认计数（按 code+why，理由变了重新计数）
    all_pend = {}
    for c in cands:
        prev = pend.get(c['code']) or {}
        cnt = int(prev.get('cnt') or 0) + 1 if prev.get('key') == c['key'] else 1
        all_pend[c['code']] = {'key': c['key'], 'why': c['why'], 'cnt': cnt, 'at': time.time()}
    st['pend'] = all_pend
    save_state(st)

    if not cands:
        log('本轮无候选：推荐票都不在买区、特别关注也无趋势确认（宁可不买，不凑数）')
        return {'acted': 0, 'qualified': 0}

    ready = [c for c in cands if all_pend[c['code']]['cnt'] >= (REC_CONFIRM if c['prio'] == 1 else CONFIRM_ROUNDS)]
    if not ready:
        log('有 %d 只候选，未达确认轮数：%s' % (
            len(cands),
            ','.join('%s(%d轮)' % (c['code'], all_pend[c['code']]['cnt']) for c in cands)))
        return {'acted': 0, 'waiting': len(cands)}

    # 推荐票优先，其次特别关注里评分高的
    ready.sort(key=lambda x: (x['prio'], -x['score']))
    c = ready[0]
    # PATCH-29b（2026-12-10 用户要求「不要有空仓期」）：完全空仓时不看特别关注的日上限，
    # 有票就先把仓位建起来；有持仓时仍守原来的每日 2 只上限。
    if c['prio'] == 2 and len(today_watch) >= MAX_PER_DAY and len(holds) > 0:
        log('今日特别关注建仓已达 %d 只上限' % MAX_PER_DAY)
        return {'acted': 0, 'daily_cap': 1}

    px, qty = c['px'], c['qty']
    amount = round(px * qty, 2)
    fee = cg.calc_fee(amount, 'buy')
    reason = '%s(%s)' % (c['tag'], c['why'])

    # PATCH-20：双保险 —— 已在持仓的代码不再买入；现金不足不下单
    _held = set()
    try:
        for _k, _h in (holds or {}).items():
            if float(cg.parse_val(_h.get('qty'), 0) or 0) > 0:
                _held.add(str(_k)[-6:])
    except Exception:
        pass
    if str(c['code'])[-6:] in _held:
        log('PATCH-20 SKIP %s：已在持仓中，禁止重复建仓' % c['name'])
        return {'skipped': 'dup_hold', 'code': c['code']}
    if amount + fee > budget + 0.01:
        log('PATCH-20 SKIP %s：现金不足（需 %.2f 含费，可用 %.2f）'
            % (c['name'], amount + fee, budget))
        return {'skipped': 'no_cash', 'code': c['code']}

    if dry:
        log('DRY-RUN would BUY %s %s %d股 @%.2f 金额%.2f（%s）' % (c['code'], c['name'], qty, px, amount, reason))
        return {'acted': 0, 'dry': 1, 'code': c['code']}

    # 二次校验：写前重拉，手机端同一秒已买过就放弃
    snap2 = cg.pull_snapshot()
    if snap2:
        d = snap2.get('d', {}) or d
        tr2 = cg.norm_trades(cg.trades_val(d.get('myTrades')))
        for t in tr2:
            if str(t.get('day') or '') == day and t.get('code') == c['code'] and \
                    (t.get('type') == 'buy' or (t.get('type') is None and t.get('auto') and not t.get('reason'))):
                log('SKIP %s：手机端已先买入，放弃本次' % c['code'])
                return {'acted': 0, 'race': 1}
        trades = tr2
        budget = float(cg.parse_val(d.get('myBudget'), budget) or budget)

    ts_txt = datetime.datetime.now().strftime('%Y/%m/%d %H:%M:%S')
    new_trades = list(trades)
    new_trades.append({
        'type': 'buy', 'code': c['code'], 'name': c['name'], 'price': round(px, 2), 'qty': qty,
        'amount': amount, 'fee': fee, 'time': ts_txt, 'day': day, 'auto': True,
        'entry': round(c.get('entry') or px, 2), 'tp': round(c['tp'], 2), 'sl': round(c['sl'], 2),
        'reason': reason, 'src': cg.SRC,
    })
    budget += -(amount + fee)
    d['myTrades'] = json.dumps(new_trades, ensure_ascii=False)
    budget = cg.reconcile_cash(d, new_trades, budget)
    d['myBudget'] = str(round(budget, 2))
    logs = cg.parse_val(d.get('myAutoLog'), [])
    if not isinstance(logs, list):
        logs = []
    logs.insert(0, '[%s] 🤖 云端自主买入 · %s %d股 @¥%.2f（%s）｜止盈¥%.2f 止损¥%.2f'
                % (datetime.datetime.now().strftime('%H:%M'), c['name'], qty, px, reason,
                   float(c['tp']), float(c['sl'])))
    d['myAutoLog'] = json.dumps(logs[:30], ensure_ascii=False)

    try:
        status = cg.push_snapshot(d, time.time() * 1000)
        log('BUY %s %s %d股 @%.2f 金额%.2f fee%.2f push=%s'
            % (c['code'], c['name'], qty, px, amount, fee, status))
    except Exception as e:
        log('push fail: %s' % e)
        return {'acted': 0, 'push_fail': str(e)}

    # 2026-11-26 修：ntfy 单条 >4KB 会被静默丢弃，买入只推 ntfy 等于没落账
    # （13:43 那笔就是这样被下一轮守卫用旧快照覆盖掉的）。这里同步写 repo ledger.json。
    try:
        import subprocess
        gs_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'guard_state.json')
        gs = json.load(io.open(gs_path, encoding='utf-8'))
        gs['counts'] = gs.get('counts') or {}
        gs['counts'][day] = max(int(gs['counts'].get(day) or 0), len(new_trades))
        gs['lastGood'] = {'at': time.time(),
                          'd': {'myTrades': d.get('myTrades'), 'myBudget': d.get('myBudget'), 'tc': len(new_trades)},
                          'compact': 1, 'src': cg.SRC, 'lock': 1, 'owner': cg.OWNER}
        json.dump(gs, io.open(gs_path, 'w', encoding='utf-8'), ensure_ascii=False)
        r = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'push_ledger.py')],
                           capture_output=True, text=True, timeout=60)
        log('durable ledger -> %s' % (r.stdout.strip() or r.stderr.strip()))
    except Exception as e:
        log('durable fail: %s' % e)

    st = load_state()
    st['lastGood'] = {'at': time.time(), 'd': d, 'compact': 1, 'src': cg.SRC, 'lock': 1, 'owner': cg.OWNER}
    cnts = st.get('counts') or {}
    cnts[day] = max(int(cnts.get(day) or 0), len(new_trades))
    st['counts'] = cnts
    if c['prio'] == 2:
        buy = st.get('buy') or {}
        buy[day] = list(today_watch) + [c['code']]
        st['buy'] = buy
    st['pend'] = {}
    save_state(st)
    return {'acted': 1, 'code': c['code'], 'name': c['name'], 'qty': qty, 'price': px,
            'amount': amount, 'tag': c['tag']}


if __name__ == '__main__':
    dry = '--dry' in sys.argv[1:]
    force = '--force' in sys.argv[1:]
    r = main(dry, force)
    print(json.dumps(r, ensure_ascii=False))
