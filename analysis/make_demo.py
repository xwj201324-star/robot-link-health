"""
make_demo.py —— 生成合成数据，用于在没有硬件时验证分析全流程

刻意构造了四种情形，用来检验检测器的四类行为：
  S1  末端故障（前兆清晰）        -> 应当检出且提前量较大
  S2  中段故障 + 一次孤立抖动      -> 应当检出故障，且孤立抖动判为误报（用来算 FAR）
  S3  全程正常 + 一次短暂断链      -> 不应报故障，断链记 gap

注意：合成数据的指标不代表真实系统能力，只用于验证流程与图表是否正常。
"""

import csv
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)

RNG = random.Random(42)
HB_DT = 1000     # 心跳/RTT 采样周期 ms
TL_DT = 200      # 遥测周期 ms


def build_session(sid, duration_ms, faults, gaps=(), false_spikes=()):
    """
    faults: [(precursor_start_ms, fault_ms)]  前兆起点与故障时刻
    gaps:   [(start_ms, end_ms)]              遥测中断区间
    false_spikes: [(start_ms, count)]         孤立 RTT 抖动（不导致故障）
    """
    events, tele = [], []
    seq = 0

    def ev(ts, name, val=0.0, detail=""):
        nonlocal seq
        events.append([ts, sid, seq, name, round(float(val), 3), detail])
        seq += 1

    ev(0, "boot", 1)
    ev(2200, "wifi_conn", -56)
    ev(2500, "ws_open", 0)

    # ---- 遥测：5Hz ----
    t = 2600
    pwm = 0
    while t < duration_ms:
        in_gap = any(a <= t < b for a, b in gaps)
        if not in_gap:
            # PWM 随机游走，模拟遥控操作
            pwm = max(0, min(255, pwm + RNG.randint(-18, 18)))
            if RNG.random() < 0.02:
                pwm = RNG.choice([0, 255])
            vbat = 4.98 - 0.000008 * t + RNG.gauss(0, 0.004)
            tele.append([
                t, sid, seq,
                round(vbat, 3), pwm, max(0, min(255, pwm + RNG.randint(-6, 6))),
                int(-56 + RNG.gauss(0, 4)),
                int(178000 - 0.02 * t + RNG.gauss(0, 900)),
            ])
        t += TL_DT

    # ---- 心跳 RTT：1Hz ----
    t = 3000
    while t < duration_ms:
        base = 45.0
        sigma = 6.0

        for p_start, f_ms in faults:
            if p_start <= t < f_ms:
                # 前兆：时延均值抬升 + 抖动放大，这是链路故障最典型的表现
                prog = (t - p_start) / max(1.0, (f_ms - p_start))
                base = 45.0 + 175.0 * prog ** 1.5
                sigma = 6.0 + 34.0 * prog

        if any(s <= t < s + 1000 for s, _ in gaps):
            base += 60.0
            sigma += 20.0

        for s_ms, n in false_spikes:
            if s_ms <= t < s_ms + n * HB_DT:
                base = 95.0
                sigma = 9.0

        rtt = max(3.0, RNG.gauss(base, sigma))
        ev(t, "rtt", rtt)
        t += HB_DT

    # ---- 故障事件 ----
    for p_start, f_ms in faults:
        ev(f_ms - 300, "hb_miss", 3400)
        ev(f_ms, "ws_close", 0, "link_down")
        ev(f_ms, "fault", 1, "链路中断")

    for a, b in gaps:
        ev(b, "hb_miss", b - a)
        ev(b, "gap", b - a, "telem_gap")

    ev(duration_ms - 100, "shutdown", 0)
    events.sort(key=lambda r: r[0])
    tele.sort(key=lambda r: r[0])
    return events, tele


def main():
    all_ev, all_tl = [], []

    # S1：末端故障，前兆从 88s 开始，故障在 100.4s
    e, t = build_session("b001-1A2B", 100400, [(88000, 100400)])
    all_ev += e
    all_tl += t

    # S2：中段故障（110s）+ 40s 处一次孤立抖动（应判为误报）
    e, t = build_session("b002-1A2B", 140000, [(96000, 110000)],
                         false_spikes=[(40000, 3)])
    all_ev += e
    all_tl += t

    # S3：全程正常，50s 处 6s 断链（有缺口但无故障）
    e, t = build_session("b003-1A2B", 90000, [], gaps=[(50000, 56000)])
    all_ev += e
    all_tl += t

    with open(DATA / "events.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["ts_ms", "session_id", "seq", "event", "value", "detail"])
        w.writerows(all_ev)

    with open(DATA / "telemetry.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["ts_ms", "session_id", "seq", "vbat_v", "pwm_l", "pwm_r", "rssi", "heap_free"])
        w.writerows(all_tl)

    with open(DATA / "sessions.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        # vbat_source 声明那一列电压是哪来的：none（没装采样）/ divider（真分压）/ synthetic（合成）
        # 本项目机器人 1.0 没装分压 → 真实会话应填 none；本文件是演示数据 → synthetic
        w.writerow(["session_id", "wall_start", "firmware", "ground", "load", "vbat_source", "note"])
        w.writerow(["b001-1A2B", "2026-12-04 10:00", "1.0.0", "瓷砖", 0.0, "synthetic", "演示：末端故障"])
        w.writerow(["b002-1A2B", "2026-12-04 10:05", "1.0.0", "瓷砖", 0.0, "synthetic", "演示：中段故障"])
        w.writerow(["b003-1A2B", "2026-12-04 10:12", "1.0.0", "瓷砖", 0.0, "synthetic", "演示：正常基线"])

    print(f"events    {len(all_ev)} 行")
    print(f"telemetry {len(all_tl)} 行")
    print(f"输出目录   {DATA}")


if __name__ == "__main__":
    main()
