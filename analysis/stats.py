# -*- coding: utf-8 -*-
"""把会漂移的数字变成生成物：产出 data/stats.json。

为什么要有它（2026-12-04 的教训）：
README 里曾经手写着"102 条候选 / A 1 / B 24 / C 77 / 9105 行日志"。
设备还在跑，文件一直在长，三天后这些数字就全错了——而 README 本身不会自己改。
同一份事实存在两处（README 手抄一遍、脚本产出又一遍），就一定会漂移。

所以：**凡是脚本能算的，就不要手写**。README 只写"当前值见 data/stats.json"，
具体数字交给这个脚本；重跑一次就是最新值。

零依赖。用法：
    python analysis/stats.py                 # 写 data/stats.json 并打印摘要
    python analysis/stats.py --print         # 只打印不写文件
"""

import argparse
import csv
import json
import os
import statistics as st
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
REAL = os.path.join(DATA, "real")
OUT = os.path.join(DATA, "stats.json")


def count_lines(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return sum(1 for _ in f)
    except OSError:
        return None


def read_events_like(path):
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            r = csv.reader(f)
            header = next(r)
            return [dict(zip(header, row)) for row in r if row]
    except (OSError, StopIteration):
        return []


def synthetic():
    """合成数据侧：直接从仓库里的 data/*.csv 数，不跑 report.py（快且稳）。"""
    ev = read_events_like(os.path.join(DATA, "events.csv"))
    tl = read_events_like(os.path.join(DATA, "telemetry.csv"))
    sessions = {r.get("session_id") for r in ev if r.get("session_id")}
    faults = [r for r in ev if (r.get("event") or "").lower() == "fault"
              or (r.get("level") or "").lower() == "error"]
    out = {
        "events_rows": len(ev),
        "telemetry_rows": len(tl),
        "sessions": len(sessions),
    }
    # 故障数按项目自己的判据（event=fault 或 level=error）数出来，写清判据以便复核
    out["faults_by_rule"] = len(faults)
    return out


def real_side():
    """真实数据侧：读 ingest_real.py 的产出 + 原始文件的规模。"""
    resets = read_events_like(os.path.join(REAL, "resets_real.csv"))
    graded = read_events_like(os.path.join(REAL, "candidates_graded.csv"))
    grade_count = {}
    for r in graded:
        g = (r.get("grade") or "?").strip()
        grade_count[g] = grade_count.get(g, 0) + 1
    cmd_counts = []
    for r in resets:
        try:
            cmd_counts.append(int(float(r.get("cmd_count_60s") or 0)))
        except ValueError:
            pass
    return {
        "hard_resets": len(resets),
        "resets": [
            {
                "time": r.get("datetime"),
                "rst": "%s %s" % (r.get("rst_code"), r.get("rst_name")),
                "firmware_reason": r.get("firmware_reason"),
                "uptime_before_ms": r.get("uptime_before_ms"),
                "last_cmd": r.get("last_cmd_action"),
                "last_cmd_dt_s": r.get("last_cmd_dt_s"),
                "cmd_count_60s": r.get("cmd_count_60s"),
                "last_move": "%s/%s" % (r.get("last_move_L"), r.get("last_move_R")),
            }
            for r in resets
        ],
        "candidates_total": len(graded),
        "candidates_grade": grade_count,
        "cmd_count_60s_max": max(cmd_counts) if cmd_counts else None,
        "raw_device_log_lines": count_lines(os.path.join(REAL, "raw_in", "device.log")),
        "raw_brownout_lines": count_lines(os.path.join(REAL, "raw_in", "brownout.jsonl")),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--print", dest="do_print", action="store_true", help="只打印，不写文件")
    args = ap.parse_args()

    if not os.path.isdir(REAL):
        print("提示：%s 不存在，真实数据侧只能给出 0/空值。" % REAL)
        print("      先跑：python analysis/ingest_real.py --raw data/real/raw_in")

    stats = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "note": "本文件由 analysis/stats.py 生成，不要手工改。README 里只引用它，不写硬编码数字。",
        "synthetic": synthetic(),
        "real": real_side(),
    }

    txt = json.dumps(stats, ensure_ascii=False, indent=2)
    if not args.do_print:
        os.makedirs(DATA, exist_ok=True)
        with open(OUT, "w", encoding="utf-8") as f:
            f.write(txt + "\n")
        print("已写 %s" % OUT)

    s, r = stats["synthetic"], stats["real"]
    print("合成：%d 事件 / %d 遥测 / %d 会话 / %d 故障"
          % (s["events_rows"], s["telemetry_rows"], s["sessions"], s["faults_by_rule"]))
    print("真实：%d 条硬复位 / %d 条候选 %s / 日志 %s 行"
          % (r["hard_resets"], r["candidates_total"], r["candidates_grade"], r["raw_device_log_lines"]))
    for x in r["resets"]:
        print("  %s  %s  %s  uptime %sms  最后指令 %s(%ss 前)  60s 内 %s 条"
              % (x["time"], x["rst"], x["firmware_reason"], x["uptime_before_ms"],
                 x["last_cmd"], x["last_cmd_dt_s"], x["cmd_count_60s"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
