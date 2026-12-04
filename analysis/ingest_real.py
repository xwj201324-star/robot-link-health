# -*- coding: utf-8 -*-
"""真实数据入库：把设备日志 / 重启候选 / 导出的遥测，变成能进报告的事件表。

为什么单独一个脚本：
  合成数据（make_demo.py）证明的是「方法跑得通」；
  真实数据证明的是「方法在真实现场也成立」。
  两者必须分开出，否则报告里会把合成指标当成系统能力（见仓库 README「数据与指标」一节）。

零依赖（只用标准库）。用法：
    python analysis/ingest_real.py --raw data/real/raw_in
    python analysis/ingest_real.py --raw "C:\\path\\to\\data_analysis\\raw"   # 直接从设备项目读

产出（都在 data/real/，已被 .gitignore 排除，不含进公开仓库）：
    log_records.csv      设备日志逐行结构化成表（时间、uptime、模块、消息）
    resets_real.csv      硬复位事件（有 ROM 复位行才算 A 级）
    candidates_graded.csv 重启候选（uptime 回退）及其可信度分级 A/B/C
 另外写一份小体积汇总：
    data/real_summary.csv  合成 vs 真实 的并列计数（这个进仓库）
"""

import argparse
import csv
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta

# ---------- 日志解析 ----------

LINE_RE = re.compile(r"^(\d{2}:\d{2}:\d{2})\s+([IWE])\s*\(\s*(\d+)\s*\)\s*([A-Za-z_][A-Za-z0-9_]*):\s?(.*)$")
# ROM 引导行不带 level/uptime/tag，但带时间前缀：`18:29:18 rst:0x8 (TG1WDT_SYS_RST),boot:0x28 ...`
ROM_RE = re.compile(r"^(\d{2}:\d{2}:\d{2})\s+(\S.*)$")
SESSION_RE = re.compile(r"^=+\s*设备日志开始\s*(.+?)\s*=+$")
RESET_RE = re.compile(r"rst:0x([0-9a-fA-F]+)\s*\(([A-Z0-9_]+)\)")
BOOT_REASON_RE = re.compile(r"reset_reason=([A-Za-z0-9_]+)")
CMD_RE = re.compile(r"^cmd=(\w+)\s+speed=(\d+)\s+sec=(-?\d+)$")
MOVE_RE = re.compile(r"移动\s*L=(-?\d+)\s*R=(-?\d+)")


def parse_log(path):
    """返回 (records, sessions)。records 里每行都有真实日期（来自会话头）。"""
    records, sessions = [], []
    cur_date = None
    last_hms = None
    day_roll = 0
    unparsed = 0
    sess_idx = -1
    with open(path, encoding="utf-8", errors="replace") as f:
        for lineno, raw in enumerate(f, 1):
            line = raw.rstrip("\n")
            m = SESSION_RE.match(line.strip())
            if m:
                cur_date = _parse_date(m.group(1))
                sess_idx += 1
                sessions.append({"idx": sess_idx, "lineno": lineno, "start": m.group(1), "date": cur_date})
                last_hms, day_roll = None, 0
                continue
            m = LINE_RE.match(line)
            if m:
                hms, level, uptime_ms, tag, msg = m.groups()
            else:
                m2 = ROM_RE.match(line)
                if not m2 or cur_date is None:
                    if line.strip():
                        unparsed += 1
                    continue
                hms, msg = m2.groups()
                level, tag, uptime_ms = "R", "ROM", 0
            # 跨零点：时分秒突然大幅回退，视为第二天
            if last_hms and _hms_seconds(hms) + 12 * 3600 < _hms_seconds(last_hms):
                day_roll += 1
            last_hms = hms
            date = cur_date + timedelta(days=day_roll)
            records.append({
                "lineno": lineno,
                "date": date,
                "time": hms,
                "datetime": "%s %s" % (date.isoformat(), hms),
                "ts": _hms_seconds(hms),
                "level": level,
                "uptime_ms": int(uptime_ms),
                "tag": tag,
                "msg": msg,
                "session": sess_idx,
            })
    # 会话的真实覆盖区间 = 该会话内第一条与最后一条的时间（不是「整天」）
    for s in sessions:
        mine = [r["ts"] for r in records if r["session"] == s["idx"]]
        s["ts_from"] = min(mine) if mine else None
        s["ts_to"] = max(mine) if mine else None
        s["lines"] = len(mine)
    return records, sessions, unparsed


def _parse_date(s):
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            continue
    raise ValueError("无法解析日期: %r" % s)


def _hms_seconds(hms):
    h, mi, s = (int(x) for x in hms.split(":"))
    return h * 3600 + mi * 60 + s


# ---------- 复位事件 ----------

def find_resets(records):
    """ROM 打印的 rst:0xN (NAME) 是硬证据；固件自己的 reset_reason 作旁证。"""
    by_lineno = {r["lineno"]: r for r in records}
    resets = []
    for r in records:
        m = RESET_RE.search(r["msg"])
        if not m:
            continue
        code = int(m.group(1), 16)
        ev = {
            "date": r["date"],
            "time": r["time"],
            "datetime": r["datetime"],
            "rst_code": "0x%x" % code,
            "rst_name": m.group(2),
            "firmware_reason": "",
            "ts": r["ts"],
            "lineno": r["lineno"],
        }
        # 复位后同一秒内固件会打印自己的判定
        for j in range(r["lineno"], min(r["lineno"] + 80, max(by_lineno) + 1)):
            nxt = by_lineno.get(j)
            if nxt is None:
                continue
            mb = BOOT_REASON_RE.search(nxt["msg"])
            if mb:
                ev["firmware_reason"] = mb.group(1)
                break
        resets.append(ev)
    return resets


def attach_context(resets, records, window_s=120):
    """给每个复位事件挂上「复位前发生了什么」——这是能进报告的先兆字段。"""
    for ev in resets:
        pre = [r for r in records
               if r["date"] == ev["date"] and ev["ts"] - window_s <= r["ts"] <= ev["ts"] and r["lineno"] < ev["lineno"]]
        cmds = [r for r in pre if r["tag"] == "SerialBridge" and CMD_RE.match(r["msg"])]
        moves = [r for r in pre if r["tag"] == "RobotMotor" and MOVE_RE.search(r["msg"])]
        ev["cmd_count_120s"] = len(cmds)
        ev["cmd_count_60s"] = sum(1 for r in cmds if ev["ts"] - r["ts"] <= 60)
        if cmds:
            c = CMD_RE.match(cmds[-1]["msg"])
            ev["last_cmd_action"] = c.group(1)
            ev["last_cmd_speed"] = int(c.group(2))
            ev["last_cmd_sec"] = int(c.group(3))
            ev["last_cmd_dt_s"] = ev["ts"] - cmds[-1]["ts"]
        else:
            ev["last_cmd_action"] = ""
            ev["last_cmd_speed"] = ""
            ev["last_cmd_sec"] = ""
            ev["last_cmd_dt_s"] = ""
        if moves:
            mm = MOVE_RE.search(moves[-1]["msg"])
            ev["last_move_L"] = int(mm.group(1))
            ev["last_move_R"] = int(mm.group(2))
            ev["last_move_dt_s"] = ev["ts"] - moves[-1]["ts"]
        else:
            ev["last_move_L"] = ev["last_move_R"] = ""
            ev["last_move_dt_s"] = ""
        ev["uptime_before_ms"] = next((r["uptime_ms"] for r in reversed(pre) if r["uptime_ms"] > 0), "")
        # 复位前是否有「左右反向、都是满速」这类最耗电的指令
        ev["opposite_full_speed"] = int(
            (ev.get("last_move_L") == 100 and ev.get("last_move_R") == -100)
            or (ev.get("last_move_L") == -100 and ev.get("last_move_R") == 100))
    return resets


# ---------- 重启候选（uptime 回退）----------

def load_candidates(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def grade_candidates(cands, sessions, resets, tol_s=90):
    """A=日志里有硬复位行；B=该时刻落在日志真实覆盖区间内但没有复位行（假阳性候选）；C=无日志覆盖。

    注意 B 的判据必须用「会话实际覆盖的时分秒区间」，不能用「这一天有日志」——
    否则凌晨没在采日志的时段也会被算成 B，把假阳性数量夸大。
    """
    windows = {}
    for s in sessions:
        if s.get("ts_from") is None:
            continue
        windows.setdefault(s["date"], []).append((s["ts_from"], s["ts_to"]))
    graded = []
    for c in cands:
        dt = c.get("time", "")
        try:
            day = datetime.strptime(dt, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            day = datetime.strptime(dt, "%Y-%m-%d %H:%M:%S.%f")
        day0 = day.date()
        sec = day.hour * 3600 + day.minute * 60 + day.second
        hit = None
        for ev in resets:
            if ev["date"] == day0 and abs(ev["ts"] - sec) <= tol_s:
                hit = ev
                break
        covered = any(lo <= sec <= hi for lo, hi in windows.get(day0, []))
        if hit:
            grade = "A"
        elif covered:
            grade = "B"
        else:
            grade = "C"
        graded.append({
            "time": dt,
            "mode": c.get("mode", ""),
            "prev_uptime": c.get("prev_uptime", ""),
            "new_uptime": c.get("new_uptime", ""),
            "rssi": c.get("rssi", ""),
            "drive": c.get("drive", ""),
            "last_cmd_action": (c.get("last_cmd") or {}).get("action", ""),
            "grade": grade,
            "matched_reset": hit["datetime"] if hit else "",
        })
    return graded


# ---------- 遥测覆盖 ----------

def telemetry_coverage(raw_dir, resets):
    """真实复位那一刻，有没有同步遥测？没有就老实写「不可算」。"""
    ranges = []
    for fn in sorted(os.listdir(raw_dir)):
        if not fn.endswith(".csv"):
            continue
        path = os.path.join(raw_dir, fn)
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            r = csv.DictReader(f)
            times = []
            for row in r:
                t = row.get("time_iso") or ""
                if t:
                    times.append(t)
        if times:
            ranges.append((fn, min(times), max(times), len(times)))
    out = []
    for ev in resets:
        cover = ""
        for fn, lo, hi, n in ranges:
            if lo[:19] <= ev["datetime"] <= hi[:19]:
                cover = fn
                break
        out.append({
            "datetime": ev["datetime"],
            "telemetry_file": cover,
            "telemetry_ok": int(bool(cover)),
        })
    return ranges, out


def _write_csv(path, rows, fields=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not rows:
        return
    fields = fields or list(rows[0].keys())
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", default=os.path.join("data", "real", "raw_in"),
                    help="含 device.log / brownout.jsonl / dfy_telemetry_*.csv 的目录")
    ap.add_argument("--out", default=os.path.join("data", "real"))
    args = ap.parse_args()

    raw = args.raw
    log_path = os.path.join(raw, "device.log")
    cand_path = os.path.join(raw, "brownout.jsonl")
    if not os.path.isfile(log_path):
        sys.exit("找不到 %s（把设备日志放进来，或用 --raw 指向 data_analysis/raw）" % log_path)

    print("== 读日志: %s" % log_path)
    records, sessions, unparsed = parse_log(log_path)
    print("   可解析行 %d，会话 %d 个，覆盖 %d 天，无法解析的非空行 %d" % (
        len(records), len(sessions), len({s["date"] for s in sessions}), unparsed))

    resets = attach_context(find_resets(records), records)
    print("   硬复位（有 rst:0xN 行）: %d 个" % len(resets))

    ranges, cover = telemetry_coverage(raw, resets)
    print("   随目录可用的遥测导出: %d 个文件，共 %d 行" % (len(ranges), sum(r[3] for r in ranges)))

    cands = load_candidates(cand_path) if os.path.isfile(cand_path) else []
    graded = grade_candidates(cands, sessions, resets)
    gc = Counter(g["grade"] for g in graded)

    _write_csv(os.path.join(args.out, "log_records.csv"), records)
    _write_csv(os.path.join(args.out, "resets_real.csv"), resets)
    _write_csv(os.path.join(args.out, "candidates_graded.csv"), graded)
    _write_csv(os.path.join(args.out, "telemetry_cover.csv"), cover)

    # ---------- 打印：能直接抄进报告的结论 ----------
    print("\n== 真实硬复位事件")
    if resets:
        hdr = ("时间", "rst", "固件判定", "崩溃前运行", "最后指令", "Δt(s)", "前 60s 指令数", "L/R", "有同步遥测")
        print("   " + " | ".join(hdr))
        for ev, cv in zip(resets, cover):
            print("   %s | %s %s | %s | %.1f min | %s@%s | %s | %s | %s/%s | %s" % (
                ev["datetime"], ev["rst_code"], ev["rst_name"], ev["firmware_reason"],
                (ev["uptime_before_ms"] or 0) / 60000.0,
                ev["last_cmd_action"], ev["last_cmd_speed"], ev["last_cmd_dt_s"],
                ev["cmd_count_60s"], ev["last_move_L"], ev["last_move_R"],
                "有" if cv["telemetry_ok"] else "无"))
    else:
        print("   没有")

    print("\n== 重启候选（uptime 回退）分级")
    print("   A 有硬复位行 = %d" % gc.get("A", 0))
    print("   B 日志覆盖内但无复位行（怀疑假阳性）= %d" % gc.get("B", 0))
    print("   C 无日志覆盖（无法核实）= %d" % gc.get("C", 0))
    by_mode = Counter((g["mode"], g["grade"]) for g in graded)
    for (mode, grade), n in sorted(by_mode.items()):
        print("     mode=%-6s grade=%s  %d" % (mode, grade, n))

    print("\n== 诚实的限制（写进报告「局限」章）")
    real_with_tel = sum(1 for c in cover if c["telemetry_ok"])
    print("   1) 有同步遥测的真实复位: %d / %d 个 → 能算 8 秒窗口特征的真实事件 = %d 个"
          % (real_with_tel, len(resets), real_with_tel))
    print("   2) 设备日志里 rssi 出现次数 = 0（日志只有指令与状态，链路质量只在遥测 CSV 里）")
    print("   3) 因此真实数据目前只能支撑「事件级」结论，不能复现合成的「8 秒前兆」指标")

    print("\n== 与合成数据对照（原始计数，不报百分比）")
    syn_tel, syn_ev = _count_csv(os.path.join("data", "telemetry.csv")), _count_csv(os.path.join("data", "events.csv"))
    print("   %-28s %10s %10s" % ("项", "合成", "真实"))
    print("   %-28s %10d %10d" % ("遥测行数", syn_tel, sum(r[3] for r in ranges)))
    print("   %-28s %10d %10d" % ("事件数", syn_ev, len(resets)))
    print("   %-28s %10d %10d" % ("有同步遥测的事件", syn_ev, real_with_tel))
    print("   %-28s %10d %10d" % ("可用于 8s 前兆分析的事件", syn_ev, real_with_tel))
    print("   %-28s %10s %10d" % ("日志会话数", "-", len(sessions)))

    _write_csv(os.path.join("data", "real_summary.csv"), [
        {"item": "遥测行数", "synthetic": syn_tel, "real": sum(r[3] for r in ranges)},
        {"item": "事件数", "synthetic": syn_ev, "real": len(resets)},
        {"item": "有同步遥测的事件", "synthetic": syn_ev, "real": real_with_tel},
        {"item": "可用于 8s 前兆分析的事件", "synthetic": syn_ev, "real": real_with_tel},
        {"item": "日志会话数", "synthetic": "", "real": len(sessions)},
        {"item": "重启候选 A/B/C", "synthetic": "", "real": "%d/%d/%d" % (
            gc.get("A", 0), gc.get("B", 0), gc.get("C", 0))},
    ])
    print("\n写出: %s/*.csv + data/real_summary.csv" % args.out)


def _count_csv(path):
    if not os.path.isfile(path):
        return 0
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        return max(0, sum(1 for _ in f) - 1)


if __name__ == "__main__":
    main()
