# -*- coding: utf-8 -*-
"""真实留证的前兆分析：把控制台切出的「复位前 12 秒」遥测，变成可比较的特征行。

数据从哪来：主项目 `app.py` 的 dump_crash_slice() 会在设备复位时切一份
`crash_YYYYMMDD_HHMMSS.csv|json`（列名同 export.csv）。本脚本只读这些文件。

只做三件事：
  1) 校验：表头必须是留证格式、行数必须等于 meta.rows —— 不通过就标 suspect 并跳过
     （2026-12-04 教训：测试造的假留证曾经混进列表，被当成真实故障）
  2. 提特征：复位前窗口里的链路/负载特征（只报原始计数与分位数，不报百分比）
  3. 出表：data/real/precursor.csv + 终端一张表

零依赖（标准库）。用法：
    python analysis/precursor_real.py --crash-dir data/real/raw_in/crash
    python analysis/precursor_real.py --crash-dir "C:/Users/Ayan/Desktop/大肥鱼/data_analysis/raw/crash"
"""

import argparse
import csv
import json
import os
import statistics as st
import sys

HEADER_OK = "time_iso,"
# 只认「故障类」复位做前兆分析；人为复位没有前兆可言，标出来但不算进来
FAULT_REASONS = {"BROWNOUT", "TASK_WDT", "INT_WDT", "PANIC", "WDT"}


def load_slice(csv_path, meta_path):
    """返回 (rows, err)。err 非空表示这条留证不可信。"""
    try:
        with open(meta_path, encoding="utf-8-sig") as f:
            meta = json.load(f)
    except (OSError, ValueError) as e:
        return [], "meta 读不出来：%s" % e
    try:
        with open(csv_path, encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            header_row = next(reader)
            # 坑：不能 f.readline() 之后再 csv.DictReader(f) —— DictReader 会拿"第一行数据"当表头，
            # 结果少一行、键名全是值（2026-12-04 踩到，表现为"行数 22 ≠ meta.rows 23"的假告警）
            rows = [dict(zip(header_row, r)) for r in reader if r]
    except OSError as e:
        return [], "csv 读不出来：%s" % e
    header = ",".join(header_row)
    if not header.startswith(HEADER_OK):
        return rows, "表头不是留证格式（%s…）" % header[:24]
    if meta.get("rows") is not None and int(meta["rows"]) != len(rows):
        return rows, "行数 %d ≠ meta.rows %s" % (len(rows), meta["rows"])
    return rows, ""


def num(rows, key):
    out = []
    for r in rows:
        v = r.get(key)
        if v in (None, "", "None"):
            continue
        try:
            out.append(float(v))
        except ValueError:
            continue
    return out


def pct(vals, p):
    if not vals:
        return ""
    s = sorted(vals)
    k = max(0, min(len(s) - 1, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[k], 2)


def features(rows):
    rssi = num(rows, "wifi_rssi_dbm")
    lat = num(rows, "latency_ms")
    pl = num(rows, "pwm_left")
    pr = num(rows, "pwm_right")
    up = num(rows, "uptime_s")
    moves = sum(1 for a, b in zip(pl, pr) if abs(a) > 0 or abs(b) > 0)
    opposite = sum(1 for a, b in zip(pl, pr) if (a > 0 > b) or (b > 0 > a))
    return {
        "frames": len(rows),
        "span_s": round(up[-1] - up[0], 1) if len(up) >= 2 else "",
        "rssi_min": min(rssi) if rssi else "",
        "rssi_mean": round(st.fmean(rssi), 1) if rssi else "",
        "latency_p95": pct(lat, 95),
        "latency_max": max(lat) if lat else "",
        "pwm_max": max(max(pl or [0]), max(pr or [0])) if (pl or pr) else "",
        "moving_frames": moves,
        "opposite_pairs": opposite,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--crash-dir", default=os.path.join("data", "real", "raw_in", "crash"))
    ap.add_argument("--out", default=os.path.join("data", "real", "precursor.csv"))
    args = ap.parse_args()

    d = args.crash_dir
    if not os.path.isdir(d):
        sys.exit("找不到留证目录：%s（把主项目 data_analysis/raw/crash 整个拷过来，或用 --crash-dir 指过去）" % d)

    metas = sorted(n for n in os.listdir(d) if n.endswith(".json"))
    if not metas:
        sys.exit("%s 里没有 .json 留证元数据" % d)

    out_rows, skipped = [], []
    for name in metas:
        meta_path = os.path.join(d, name)
        csv_path = meta_path[:-5] + ".csv"
        with open(meta_path, encoding="utf-8-sig") as f:
            meta = json.load(f)
        rows, err = load_slice(csv_path, meta_path)
        reason = str(meta.get("reason") or "UNKNOWN").upper()
        row = {
            "time": meta.get("time", ""),
            "reason": reason,
            "is_fault": int(reason in FAULT_REASONS),
            "prev_uptime": meta.get("prev_uptime", ""),
            "new_uptime": meta.get("new_uptime", ""),
        }
        if err:
            row["status"] = "suspect"
            row["note"] = err
            skipped.append(row)
            continue
        row["status"] = "ok"
        row["note"] = "" if row["is_fault"] else "人为复位，无前兆可言"
        row.update(features(rows))
        out_rows.append(row)

    fields = ["time", "reason", "is_fault", "status", "prev_uptime", "new_uptime",
              "frames", "span_s", "rssi_min", "rssi_mean", "latency_p95", "latency_max",
              "pwm_max", "moving_frames", "opposite_pairs", "note"]
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in out_rows + skipped:
            w.writerow(r)

    ok = [r for r in out_rows if r["is_fault"]]
    print("留证总数 %d：正常 %d、可疑 %d；其中【故障类】%d、人为复位 %d"
          % (len(out_rows) + len(skipped), len(out_rows), len(skipped),
             len(ok), len(out_rows) - len(ok)))
    if out_rows:
        print("\n%-20s %-11s %-6s %6s %8s %9s %8s %9s %7s"
              % ("时间", "原因", "类型", "帧数", "rssi_min", "lat_p95", "lat_max", "pwm_max", "反向对"))
        for r in out_rows:
            print("%-20s %-11s %-6s %6s %8s %9s %8s %9s %7s"
                  % (r["time"], r["reason"], "故障" if r["is_fault"] else "人为",
                     r.get("frames", ""), r.get("rssi_min", ""), r.get("latency_p95", ""),
                     r.get("latency_max", ""), r.get("pwm_max", ""), r.get("opposite_pairs", "")))
    for r in skipped:
        print("  [跳过] %s %s — %s" % (r["time"], r["reason"], r["note"]))
    print("\n写出：%s" % args.out)
    if not ok:
        print("提示：目前没有一条【故障类】留证 → 真实前兆分析还没有输入。")
        print("      判据见 README「数据与指标」：真实故障要落在有遥测的窗口里才算证据。")


if __name__ == "__main__":
    main()
