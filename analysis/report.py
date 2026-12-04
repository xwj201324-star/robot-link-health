"""
report.py —— 异常检测 + 指标计算 + 生成单文件 HTML 报告（内联 SVG，零依赖）

方法（与 README 第四节一致）：
  1. EWMA 跟踪慢变基线          baseline_t = α·rtt_t + (1-α)·baseline_{t-1}
  2. 稳健 z 分数                z_t = (rtt_t - baseline_{t-1}) / (1.4826·MAD)
  3. 异常点合并为事件           间隔 < 5s 视为同一事件
  4. 提前量                     lead = 故障时刻 - 异常事件首次出现时刻

用法：
    python analysis/make_demo.py     # 没有真实数据时先跑这个
    python analysis/report.py
输出：
    reports/report.html
"""

import csv
import html
import math
import statistics
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
OUT = ROOT / "reports"
OUT.mkdir(exist_ok=True)

ALPHA = 0.2
Z_DEFAULT = 3.0
MERGE_GAP_MS = 5000          # 异常点合并窗口
FAULT_LOOKBACK_MS = 120000   # 前兆回溯窗口：前兆必须落在故障前 120s 内
GAP_FACTOR = 2.5             # 遥测缺口判定：间隔 > GAP_FACTOR × 标称周期
TL_PERIOD_MS = 200

INK, MUTED, BORDER = "#1f2328", "#6b7280", "#e5e7eb"
BLUE, AMBER, RED, GREEN = "#2563eb", "#d97706", "#dc2626", "#059669"
PANEL = "#f8fafc"


# ============ 数据加载 ============
def load_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def load_all():
    ev = load_csv(DATA / "events.csv")
    tl = load_csv(DATA / "telemetry.csv")
    sp = DATA / "sessions.csv"
    meta = load_csv(sp) if sp.exists() else []
    return ev, tl, meta


def is_fault(row):
    e = row["event"]
    if e == "fault":
        return True
    d = (row.get("detail") or "").lower()
    return e == "ws_close" and ("link_down" in d or "fault" in d)


# ============ 检测核心 ============
def ewma_residuals(series, alpha=None):
    """返回 (baseline_prev, residual) 两条与 series 等长的序列。"""
    alpha = ALPHA if alpha is None else alpha
    base_prev, resid = [], []
    b = series[0][1]
    for _, v in series:
        base_prev.append(b)
        resid.append(v - b)
        b = alpha * v + (1 - alpha) * b
    return base_prev, resid


def robust_sigma(resid):
    med = statistics.median(resid)
    mad = statistics.median([abs(r - med) for r in resid])
    return max(1e-6, 1.4826 * mad)


def episodes_at(series, z, thr):
    """按阈值提取异常事件，返回 [(start_ts, end_ts, peak_z)]。"""
    eps, cur = [], None
    for (ts, _), zi in zip(series, z):
        if zi > thr:
            if cur and ts - cur[1] <= MERGE_GAP_MS:
                cur[1] = ts
                cur[2] = max(cur[2], zi)
            else:
                if cur:
                    eps.append(tuple(cur))
                cur = [ts, ts, zi]
        else:
            if cur and ts - cur[1] > MERGE_GAP_MS:
                eps.append(tuple(cur))
                cur = None
    if cur:
        eps.append(tuple(cur))
    return eps


def build_sessions(ev, tl):
    sess = {}
    for r in ev:
        sid = r["session_id"]
        sess.setdefault(sid, {"events": [], "tele": []})
        sess[sid]["events"].append(r)
    for r in tl:
        sid = r["session_id"]
        sess.setdefault(sid, {"events": [], "tele": []})
        sess[sid]["tele"].append(r)

    out = []
    for sid, d in sess.items():
        d["events"].sort(key=lambda r: int(r["ts_ms"]))
        d["tele"].sort(key=lambda r: int(r["ts_ms"]))
        if not d["events"]:
            continue

        rtt = [(int(r["ts_ms"]), float(r["value"]))
               for r in d["events"] if r["event"] == "rtt" and r["value"]]
        rtt.sort()
        if len(rtt) < 10:
            continue

        base_prev, resid = ewma_residuals(rtt)
        sig = robust_sigma(resid)
        z = [r / sig for r in resid]

        # 遥测缺口
        gaps = []
        tts = [int(r["ts_ms"]) for r in d["tele"]]
        for a, b in zip(tts, tts[1:]):
            if b - a > GAP_FACTOR * TL_PERIOD_MS:
                gaps.append((a, b))

        # 故障真值（去重同一时刻）
        f_ts = sorted({int(r["ts_ms"]) for r in d["events"] if is_fault(r)})
        dedup = []
        for t in f_ts:
            if not dedup or t - dedup[-1] > 1000:
                dedup.append(t)

        out.append({
            "sid": sid,
            "dur": max(int(r["ts_ms"]) for r in d["events"]),
            "rtt": rtt, "base_prev": base_prev, "resid": resid,
            "sigma": sig, "z": z, "gaps": gaps, "faults": dedup,
        })
    out.sort(key=lambda s: min(s["rtt"])[0])
    return out


def evaluate(sess, thr):
    """在给定阈值下计算检出率、误报率、平均提前量。"""
    total_f, hit, leads = 0, 0, []
    total_ep, false_ep = 0, 0

    for s in sess:
        eps = episodes_at(s["rtt"], s["z"], thr)
        total_ep += len(eps)
        for st, en, _ in eps:
            matched = any(en <= f and f - en <= FAULT_LOOKBACK_MS for f in s["faults"])
            if not matched:
                false_ep += 1
        for f in s["faults"]:
            total_f += 1
            cand = [(st, en) for st, en, _ in eps if en <= f and f - en <= FAULT_LOOKBACK_MS]
            if cand:
                hit += 1
                leads.append((f - cand[-1][0]) / 1000.0)

    recall = hit / total_f if total_f else 0.0
    far = false_ep / total_ep if total_ep else 0.0
    return {
        "thr": thr, "recall": recall, "far": far,
        "lead_mean": statistics.mean(leads) if leads else 0.0,
        "lead_min": min(leads) if leads else 0.0,
        "n_fault": total_f, "n_hit": hit,
        "n_ep": total_ep, "n_false": false_ep,
    }


def health_score(sess, m):
    n_fault = sum(len(s["faults"]) for s in sess)
    tot_ms = sum(s["dur"] for s in sess) or 1
    gap_ms = sum(b - a for s in sess for a, b in s["gaps"])
    ep_per_min = m["n_ep"] / (tot_ms / 60000.0) if tot_ms else 0
    p_fault = min(50.0, 25.0 * n_fault)
    p_gap = min(25.0, 300.0 * gap_ms / tot_ms)
    p_ep = min(25.0, 2.0 * ep_per_min)
    return max(0.0, 100.0 - p_fault - p_gap - p_ep), (p_fault, p_gap, p_ep)


# ============ SVG 绘图 ============
def esc(s):
    return html.escape(str(s), quote=True)


def fmt_t(ms):
    s = ms / 1000.0
    if s < 60:
        return f"{s:.0f}s"
    return f"{int(s // 60)}:{s % 60:04.1f}"


def polyline(pts, color, width=1.2, dash=None):
    if len(pts) < 2:
        return ""
    p = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    d = f' stroke-dasharray="{dash}"' if dash else ""
    return (f'<polyline points="{p}" fill="none" stroke="{color}" '
            f'stroke-width="{width}" stroke-linejoin="round"{d}/>')


def chart_timeline(sess, thr):
    W, H = 940, 0
    row_h, gap_h = 118, 26
    pad_l, pad_r = 56, 96
    n = len(sess)
    H = 34 + n * (row_h + gap_h) + 26
    ymax = max((max(v for _, v in s["rtt"]) for s in sess), default=100)
    ymax = min(400, math.ceil(ymax / 50.0) * 50)

    svg = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" xmlns="http://www.w3.org/2000/svg">',
           f'<text x="0" y="16" font-size="13" font-weight="500" fill="{INK}">图 1 · 链路时间线：RTT 偏离、数据缺口与故障位置</text>']

    for i, s in enumerate(sess):
        y0 = 34 + i * (row_h + gap_h)
        x0, x1 = pad_l, W - pad_r
        yt, yb = y0 + 26, y0 + row_h
        dur = max(1, s["dur"])

        def sx(t, _x0=x0, _x1=x1, _d=dur):
            return _x0 + (_x1 - _x0) * (t / _d)

        def sy(v, _yt=yt, _yb=yb):
            v = max(0.0, min(ymax, v))
            return _yb - (_yb - _yt) * (v / ymax)

        svg.append(f'<rect x="{x0}" y="{yt}" width="{x1-x0}" height="{yb-yt}" fill="{PANEL}" stroke="{BORDER}" stroke-width="0.6"/>')

        for frac in (0.25, 0.5, 0.75):
            yy = yb - (yb - yt) * frac
            svg.append(f'<line x1="{x0}" y1="{yy:.1f}" x2="{x1}" y2="{yy:.1f}" stroke="{BORDER}" stroke-width="0.5"/>')
            svg.append(f'<text x="{x0-8}" y="{yy+3:.1f}" font-size="10" fill="{MUTED}" text-anchor="end">{ymax*frac:.0f}</text>')

        for a, b in s["gaps"]:
            gx0, gx1 = sx(a), sx(b)
            svg.append(f'<rect x="{gx0:.1f}" y="{yt}" width="{max(2, gx1-gx0):.1f}" height="{yb-yt}" fill="{AMBER}" opacity="0.16"/>')
            svg.append(f'<text x="{(gx0+gx1)/2:.1f}" y="{yt+12}" font-size="9.5" fill="{AMBER}" text-anchor="middle">缺口</text>')

        band_hi = [(sx(ts), sy(max(0.0, b + thr * s["sigma"]))) for (ts, _), b in zip(s["rtt"], s["base_prev"])]
        svg.append(polyline(band_hi, RED, 1.0, "3 3"))
        svg.append(polyline([(sx(ts), sy(b)) for (ts, _), b in zip(s["rtt"], s["base_prev"])], MUTED, 1.2, "5 3"))
        svg.append(polyline([(sx(ts), sy(v)) for ts, v in s["rtt"]], BLUE, 1.2))

        for f in s["faults"]:
            fx = sx(f)
            svg.append(f'<line x1="{fx:.1f}" y1="{yt}" x2="{fx:.1f}" y2="{yb}" stroke="{RED}" stroke-width="1.4"/>')
            svg.append(f'<circle cx="{fx:.1f}" cy="{yt}" r="3" fill="{RED}"/>')

        ep = episodes_at(s["rtt"], s["z"], thr)
        for st, en, _ in ep:
            svg.append(f'<rect x="{sx(st):.1f}" y="{yb-3}" width="{max(2, sx(en)-sx(st)):.1f}" height="3" fill="{GREEN}"/>')

        svg.append(f'<text x="{x0}" y="{yt-8}" font-size="11.5" font-weight="500" fill="{INK}">{esc(s["sid"])}</text>')
        info = f'故障 {len(s["faults"])} 处 · 缺口 {len(s["gaps"])} 处 · 异常事件 {len(ep)} 个'
        svg.append(f'<text x="{x0+86}" y="{yt-8}" font-size="11" fill="{MUTED}">{esc(info)}</text>')
        for f in s["faults"]:
            fx = sx(f)
            near_end = fx > (x1 - 78)
            tx = fx - 5 if near_end else fx + 5
            anc = "end" if near_end else "start"
            svg.append(f'<text x="{tx:.1f}" y="{yt-8}" font-size="10.5" fill="{RED}" text-anchor="{anc}">↓故障 {fmt_t(f)}</text>')

        svg.append(f'<text x="{x0}" y="{yb+15}" font-size="10" fill="{MUTED}">0s</text>')
        svg.append(f'<text x="{x1}" y="{yb+15}" font-size="10" fill="{MUTED}" text-anchor="end">{fmt_t(dur)}</text>')
        svg.append(f'<text x="{(x0+x1)/2}" y="{yb+15}" font-size="10" fill="{MUTED}" text-anchor="middle">会话内时间</text>')

    ly = H - 8
    svg.append(f'<text x="0" y="{ly}" font-size="10.5" fill="{MUTED}">蓝实线 RTT · 灰虚线 EWMA 基线 · 红虚线 阈值（基线+{thr:g}σ） · 琥珀底 遥测缺口 · 绿条 检出异常事件</text>')
    svg.append("</svg>")
    return "\n".join(svg)


def chart_precursor(sess, thr):
    leads = []
    curves = []
    for s in sess:
        for f in s["faults"]:
            pts = [(ts, r) for (ts, _), r in zip(s["rtt"], s["resid"])
                   if f - FAULT_LOOKBACK_MS // 2 <= ts <= f]
            if len(pts) >= 5:
                curves.append([((ts - f) / 1000.0, r) for ts, r in pts])
                leads.append((f, s["sigma"]))

    if not curves:
        return f'<p style="color:{MUTED}">数据中未找到故障点，无法绘制前兆对齐图。</p>'

    sig = statistics.mean(s for _, s in leads)
    W, H = 940, 330
    pad_l, pad_b, pad_t = 62, 56, 44
    x0, x1 = pad_l, W - 24
    y0, y1 = pad_t, H - pad_b
    XMIN, XMAX = -60.0, 2.0

    allr = [r for c in curves for _, r in c]
    yr = max(30.0, max(abs(v) for v in allr) * 1.1)

    def sx(x):
        return x0 + (x1 - x0) * ((x - XMIN) / (XMAX - XMIN))

    def sy(v):
        v = max(-yr, min(yr, v))
        return (y0 + y1) / 2 - ((y1 - y0) / 2) * (v / yr)

    svg = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" xmlns="http://www.w3.org/2000/svg">',
           f'<text x="0" y="16" font-size="13" font-weight="500" fill="{INK}">图 2 · 前兆对齐：所有故障在 t=0 对齐后的残差曲线</text>',
           f'<text x="0" y="32" font-size="10.5" fill="{MUTED}">残差 = RTT − EWMA 基线（ms）。若曲线在 t=0 之前系统性抬升，说明故障可被提前预警。</text>']

    svg.append(f'<rect x="{x0}" y="{y0}" width="{x1-x0}" height="{y1-y0}" fill="{PANEL}" stroke="{BORDER}" stroke-width="0.6"/>')
    for k in (-2, -1, 1, 2):
        yy = sy(k * thr * sig)
        svg.append(f'<line x1="{x0}" y1="{yy:.1f}" x2="{x1}" y2="{yy:.1f}" stroke="{BORDER}" stroke-width="0.5"/>')
        svg.append(f'<text x="{x0-8}" y="{yy+3:.1f}" font-size="10" fill="{MUTED}" text-anchor="end">{k*thr*sig:+.0f}</text>')

    svg.append(f'<rect x="{x0}" y="{sy(thr*sig):.1f}" width="{x1-x0}" height="{max(1, sy(-thr*sig)-sy(thr*sig)):.1f}" fill="{RED}" opacity="0.07"/>')
    for k in (thr, -thr):
        svg.append(f'<line x1="{x0}" y1="{sy(k*sig):.1f}" x2="{x1}" y2="{sy(k*sig):.1f}" stroke="{RED}" stroke-width="1" stroke-dasharray="4 3"/>')

    for c in curves:
        svg.append(polyline([(sx(x), sy(r)) for x, r in c], BLUE, 1.3))

    svg.append(f'<line x1="{sx(0):.1f}" y1="{y0}" x2="{sx(0):.1f}" y2="{y1}" stroke="{RED}" stroke-width="1.6"/>')
    svg.append(f'<text x="{sx(0)-6:.1f}" y="{y0-6}" font-size="10.5" fill="{RED}" text-anchor="end">故障 t=0</text>')

    for v in (-60, -45, -30, -15, 0):
        svg.append(f'<text x="{sx(v):.1f}" y="{y1+16}" font-size="10" fill="{MUTED}" text-anchor="middle">{v}s</text>')
    svg.append(f'<text x="{(x0+x1)/2}" y="{H-14}" font-size="10.5" fill="{MUTED}" text-anchor="middle">相对故障时刻的时间（秒）</text>')
    svg.append(f'<text x="0" y="{y0+14}" font-size="10.5" fill="{MUTED}">共 {len(curves)} 条故障轨迹 · σ_robust={sig:.1f}ms</text>')
    svg.append("</svg>")
    return "\n".join(svg)


def chart_tradeoff(results):
    W, H = 460, 300
    x0, x1 = 62, W - 24
    y0, y1 = 40, H - 56
    fmax = max(r["far"] for r in results) or 0.1

    def sx(v):
        return x0 + (x1 - x0) * (v / fmax)

    def sy(v):
        return y1 - (y1 - y0) * v

    svg = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" xmlns="http://www.w3.org/2000/svg">',
           f'<text x="0" y="16" font-size="13" font-weight="500" fill="{INK}">图 3 · 阈值权衡曲线</text>',
           f'<text x="0" y="32" font-size="10.5" fill="{MUTED}">左上角更优：高检出、低误报</text>',
           f'<rect x="{x0}" y="{y0}" width="{x1-x0}" height="{y1-y0}" fill="{PANEL}" stroke="{BORDER}" stroke-width="0.6"/>']
    for v in (0, 0.5, 1.0):
        yy = sy(v)
        svg.append(f'<line x1="{x0}" y1="{yy:.1f}" x2="{x1}" y2="{yy:.1f}" stroke="{BORDER}" stroke-width="0.5"/>')
        svg.append(f'<text x="{x0-8}" y="{yy+3:.1f}" font-size="10" fill="{MUTED}" text-anchor="end">{v*100:.0f}%</text>')
    for v in (0, fmax / 2, fmax):
        xx = sx(v)
        svg.append(f'<text x="{xx:.1f}" y="{y1+16}" font-size="10" fill="{MUTED}" text-anchor="middle">{v*100:.0f}%</text>')

    pts = [(sx(r["far"]), sy(r["recall"])) for r in results]
    svg.append(polyline(pts, BLUE, 1.6))
    for r, (px, py) in zip(results, pts):
        is_def = abs(r["thr"] - Z_DEFAULT) < 1e-6
        col = RED if is_def else BLUE
        svg.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="{4.5 if is_def else 3}" fill="{col}"/>')
        svg.append(f'<text x="{px:.1f}" y="{py-9:.1f}" font-size="9.5" fill="{col}" text-anchor="middle">z={r["thr"]:g}</text>')

    svg.append(f'<text x="{(x0+x1)/2}" y="{H-16}" font-size="10.5" fill="{MUTED}" text-anchor="middle">误报率 FAR</text>')
    svg.append(f'<text x="0" y="{H-16}" font-size="10.5" fill="{MUTED}">检出率</text>')
    svg.append("</svg>")
    return "\n".join(svg)


# ============ HTML ============
# ============ 真实数据对照（可选，由 analysis/ingest_real.py 产出） ============
def load_real_summary():
    p = DATA / "real_summary.csv"
    return load_csv(p) if p.exists() else []


def load_real_resets():
    """真实硬复位明细只在本地（data/real/ 已 gitignore），公开仓库里不会有。"""
    p = DATA / "real" / "resets_real.csv"
    return load_csv(p) if p.exists() else []


def real_blocks(summary, resets):
    """真实侧只报原始计数与单个事件。

    关键口径：真实复位目前没有同步遥测，所以「8 秒前兆」在真实数据上算不出来。
    报告里必须自己先说出这件事，不能让读者以为并排表格意味着"真实也检出了"。
    """
    if not summary:
        return ("<div class='note'>未接入真实数据。把设备日志放进 <code>data/real/raw_in/</code> 后运行 "
                "<code>python analysis/ingest_real.py</code>，本节会自动出现。</div>", "")
    rows = "".join(
        f"<tr><td>{esc(r.get('item', ''))}</td><td>{esc(r.get('synthetic', ''))}</td>"
        f"<td><b>{esc(r.get('real', ''))}</b></td></tr>" for r in summary)
    table = (f"<table><thead><tr><th>项</th><th>合成</th><th>真实</th></tr></thead>"
             f"<tbody>{rows}</tbody></table>")
    if not resets:
        return table, ""
    er = "".join(
        f"<tr><td>{esc(r.get('datetime', ''))}</td>"
        f"<td>{esc(r.get('rst_code', ''))} {esc(r.get('rst_name', ''))}</td>"
        f"<td>{esc(r.get('firmware_reason', ''))}</td>"
        f"<td>{esc(r.get('last_cmd_action', ''))}@{esc(r.get('last_cmd_speed', ''))}</td>"
        f"<td>{esc(r.get('cmd_count_60s', ''))}</td>"
        f"<td>{esc(r.get('last_move_L', ''))}/{esc(r.get('last_move_R', ''))}</td>"
        f"<td>{'满速反向' if r.get('opposite_full_speed') == '1' else '—'}</td></tr>" for r in resets)
    evt = (f"<table><thead><tr><th>时刻</th><th>复位码</th><th>固件判定</th><th>最后指令</th>"
           f"<th>前 60s 指令数</th><th>L/R</th><th>负载特征</th></tr></thead><tbody>{er}</tbody></table>")
    return table, evt


def render(ev, tl, meta, sess, results, best, health, pens):
    m = best
    ts_now = datetime.now().strftime("%Y-%m-%d %H:%M")
    real_sum = load_real_summary()
    real_res = load_real_resets()
    real_tbl, real_evt = real_blocks(real_sum, real_res)

    rows = []
    for s in sess:
        for f in s["faults"]:
            cand = [e for e in episodes_at(s["rtt"], s["z"], m["thr"])
                    if e[1] <= f and f - e[1] <= FAULT_LOOKBACK_MS]
            lead = f"{(f - cand[-1][0]) / 1000.0:.0f}s" if cand else "未检出"
            peak = f"{cand[-1][2]:.1f}" if cand else "—"
            rows.append(
                f"<tr><td>{esc(s['sid'])}</td><td>{fmt_t(f)}</td>"
                f"<td class='{'ok' if cand else 'bad'}'>{lead}</td><td>{peak}</td>"
                f"<td>{'RTT 前兆抬升 → 链路中断' if cand else '无前兆，突发中断'}</td></tr>")

    prow = "".join(
        f"<tr{' class=cur' if abs(r['thr']-Z_DEFAULT)<1e-6 else ''}>"
        f"<td>z = {r['thr']:g}</td><td>{r['recall']*100:.0f}%</td>"
        f"<td>{r['far']*100:.0f}%</td><td>{r['lead_mean']:.0f}s</td>"
        f"<td>{r['n_ep']}</td><td>{r['n_false']}</td></tr>" for r in results)

    # 会话元数据表：把 vbat_source 显式摆出来 —— 让读者一眼看到"这列电压是哪来的"
    # none=本项目没装电压采样 / divider=真分压 / synthetic=合成数据
    meta_rows = "".join(
        f"<tr><td>{esc(r['session_id'])}</td><td>{esc(r.get('firmware',''))}</td>"
        f"<td>{esc(r.get('ground',''))}</td><td>{esc(r.get('load',''))}</td>"
        f"<td>{esc(r.get('vbat_source','') or '未声明')}</td>"
        f"<td>{esc(r.get('note',''))}</td></tr>" for r in meta)

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>机器人链路健康巡检报告</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;padding:40px 32px 64px;font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
background:#fff;color:{INK};font-size:14px;line-height:1.7;-webkit-font-smoothing:antialiased}}
.wrap{{max-width:980px;margin:0 auto}}
h1{{font-size:22px;font-weight:500;margin:0 0 6px}}
.sub{{color:{MUTED};font-size:12.5px;margin-bottom:28px}}
h2{{font-size:15px;font-weight:500;margin:38px 0 12px;padding-bottom:8px;border-bottom:1px solid {BORDER}}}
.kpi{{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:20px 0 8px}}
.card{{border:1px solid {BORDER};border-radius:10px;padding:14px 16px;background:#fff}}
.card .k{{font-size:11.5px;color:{MUTED};margin-bottom:4px}}
.card .v{{font-size:24px;font-weight:500;letter-spacing:-0.5px}}
.card .n{{font-size:11px;color:{MUTED};margin-top:2px}}
svg{{display:block;max-width:100%;height:auto}}
table{{width:100%;border-collapse:collapse;font-size:12.5px;margin-top:8px}}
th{{text-align:left;font-weight:500;color:{MUTED};font-size:11.5px;padding:8px 10px;border-bottom:1px solid {BORDER}}}
td{{padding:7px 10px;border-bottom:1px solid #f1f3f5}}
tr.cur td{{background:#fef2f2;font-weight:500}}
.ok{{color:{GREEN}}}.bad{{color:{RED}}}
.note{{background:{PANEL};border-left:3px solid {AMBER};padding:12px 16px;border-radius:0 8px 8px 0;
font-size:12.5px;color:{MUTED};margin:14px 0}}
.foot{{margin-top:44px;padding-top:14px;border-top:1px solid {BORDER};color:{MUTED};font-size:11.5px}}
</style></head><body><div class="wrap">

<h1>机器人 1.0 · 链路健康巡检报告</h1>
<div class="sub">生成时间 {ts_now} · 数据源 data/events.csv、data/telemetry.csv
· 会话 {len(sess)} 个 · 事件 {len(ev)} 条 · 遥测 {len(tl)} 条 · 真实硬复位 {len(real_res)} 条</div>

<div class="kpi">
<div class="card"><div class="k">健康度</div><div class="v">{health:.0f}<span style="font-size:13px;color:{MUTED}"> / 100</span></div>
<div class="n">故障扣 {pens[0]:.0f} · 缺口扣 {pens[1]:.0f} · 异常扣 {pens[2]:.0f}</div></div>
<div class="card"><div class="k">检出率</div><div class="v">{m['recall']*100:.0f}%</div>
<div class="n">{m['n_hit']} / {m['n_fault']} 个故障有前兆</div></div>
<div class="card"><div class="k">误报率 FAR</div><div class="v">{m['far']*100:.0f}%</div>
<div class="n">{m['n_false']} / {m['n_ep']} 个异常事件无后续故障</div></div>
<div class="card"><div class="k">前兆提前量</div><div class="v">{m['lead_mean']:.0f}<span style="font-size:13px;color:{MUTED}"> 秒</span></div>
<div class="n">最短 {m['lead_min']:.0f}s · 阈值 z={m['thr']:g}</div></div>
<div class="card"><div class="k">数据缺口</div><div class="v">{len([g for s in sess for g in s['gaps']])}</div>
<div class="n">合计 {sum(b-a for s in sess for a,b in s['gaps'])/1000:.1f} 秒</div></div>
<div class="card"><div class="k">检测阈值</div><div class="v">z={m['thr']:g}</div>
<div class="n">EWMA α={ALPHA} · 稳健 σ（MAD）</div></div>
</div>

<div class="note"><b>方法要点</b>　异常 = 观测值 − 预期值。预期由 EWMA 跟踪，离散度用 MAD 估计而非标准差，
因为标准差会被异常点本身拉大，导致阈值自我掩蔽。所有指标口径见 README 第五节。
<br><b>口径警告</b>　第 1–5 节的百分比全部基于<b>合成数据</b>（故障样本 2 个），只证明流程能跑，
<b>不得作为系统能力对外陈述</b>。</div>

<h2>1. 链路时间线</h2>
{chart_timeline(sess, m['thr'])}

<h2>2. 前兆对齐分析</h2>
{chart_precursor(sess, m['thr'])}
<div class="note">读图方式：曲线若在 t=0 之前持续上行并越过红色虚线，即该故障在发生前已被预警。
曲线的起点到首次越过阈值的水平距离，就是<b>提前量</b>。</div>

<h2>3. 故障归因</h2>
<table><thead><tr><th>会话</th><th>故障时刻</th><th>提前量</th><th>峰值 z</th><th>归因</th></tr></thead>
<tbody>{''.join(rows) or '<tr><td colspan=5 style="color:#6b7280">无故障记录</td></tr>'}</tbody></table>

<h2>4. 阈值权衡</h2>
<div style="display:grid;grid-template-columns:1fr 1fr;gap:24px;align-items:start">
<div>{chart_tradeoff(results)}</div>
<div>
<table><thead><tr><th>阈值</th><th>检出率</th><th>误报率</th><th>平均提前量</th><th>事件数</th><th>误报数</th></tr></thead>
<tbody>{prow}</tbody></table>
<div class="note" style="margin-top:10px">红色为当前选用阈值。放宽阈值可提高检出率与提前量，
但误报率同步上升 —— 这个取舍必须显式记录，而不是隐含在某个数字里。</div>
<div class="note" style="margin-top:10px"><b>实验发现</b>　把平滑系数 α 从 0.03 扫到 0.20，检出率与提前量几乎不变（均为 8s）。
原因是 z 分数用 σ 归一化，平滑强度改变时分子与分母同步缩放，尺度被约掉。
提前量实际由<b>阈值倍数</b>与<b>采样频率</b>决定；当前心跳 1Hz，量化粒度即 1 秒。
要提高提前量，应把心跳频率提到 4Hz，而不是继续调平滑系数。</div>
</div></div>

<h2>5. 会话元数据</h2>
<table><thead><tr><th>会话</th><th>固件</th><th>地面</th><th>负载 kg</th><th>电压来源</th><th>备注</th></tr></thead>
<tbody>{meta_rows or '<tr><td colspan=6 style="color:#6b7280">未提供 sessions.csv</td></tr>'}</tbody></table>

<h2>6. 真实数据对照</h2>
<div class="note"><b>口径先说清楚</b>　左边历史指标来自<b>合成数据</b>（2 个故障样本），只证明流程能跑；
右边是<b>真实设备记录</b>。真实侧目前只有 1 条硬证据复位，且那一刻<b>没有同步遥测</b>——
所以真实数据能支撑的是<b>事件归因</b>，不是检出率。</div>
{real_tbl}
{real_evt}
<div class="note">「8 秒」在本项目里的定义是<b>前兆预警窗口</b>，不是"预测"。
它买到的是 8 秒处置时间（缓冲落盘、切通道、留故障前快照），<b>不是"早知道要坏"</b>。
这条口径在任何对外场合都应保持一致。</div>

<h2>7. 已知限制</h2>
<div class="note">
1. 本方法仅对<b>链路类故障</b>成立。电机堵转、电池衰减需电流与温度采样，当前硬件（TB6612 无电流反馈、无 INA219）无法观测。<br>
2. <code>pwm_l/pwm_r</code> 是控制量，不能解释为电机输出功率或电流；转向时两轮实际方向相反，而上报同号同值。<br>
3. <code>vbat_v</code> 在本项目里是无效列：<b>没装分压采样电路</b>，该值是 PowerModel 按功耗推算的输出，不是测量值。<br>
4. 合成数据上的检出率 / 误报率仅用于验证流程，<b>不代表真实系统能力</b>；真实硬证据样本 n=1，不报百分比。<br>
5. 真实数据覆盖不重叠：唯一真实复位（2026-12-02 18:29:18）没有同步遥测，设备日志里 <code>rssi</code> / <code>voltage</code> 出现 0 次 → 真实侧无法复现 8 秒前兆。<br>
6. 后端原先按 <code>uptime</code> 回退判定重启，实测 102 条候选里 24 条落在日志采集时段却无复位行 → 判据应改为认 ROM 的 <code>rst:0xN</code> 行或固件 <code>reset_reason=</code>。
</div>

<div class="foot">由 analysis/report.py 生成 · 纯标准库实现 · 历史数据可随时重跑，指标随数据积累自动更新</div>
</div></body></html>"""


def main():
    ev, tl, meta = load_all()
    sess = build_sessions(ev, tl)
    if not sess:
        print("没有可用数据，请先运行 analysis/make_demo.py")
        return

    results = [evaluate(sess, z) for z in (2.0, 2.5, 3.0, 3.5, 4.0, 5.0)]
    best = next((r for r in results if abs(r["thr"] - Z_DEFAULT) < 1e-6), results[-1])
    health, pens = health_score(sess, best)

    OUT.mkdir(exist_ok=True)
    path = OUT / "report.html"
    path.write_text(render(ev, tl, meta, sess, results, best, health, pens), encoding="utf-8")

    print(f"会话数 {len(sess)} · 事件 {len(ev)} · 遥测 {len(tl)}")
    print(f"健康度 {health:.0f}/100")
    print(f"{'阈值':>6} {'检出率':>8} {'误报率':>8} {'平均提前量':>10}")
    for r in results:
        print(f"{r['thr']:>6.1f} {r['recall']*100:>7.0f}% {r['far']*100:>7.0f}% {r['lead_mean']:>9.0f}s")
    print(f"\n报告已生成：{path}")


if __name__ == "__main__":
    main()
