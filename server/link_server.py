"""
link_server.py —— WebSocket 接收端：把端侧事件与遥测落成 CSV

职责刻意做得很窄：只负责"收 + 回 ack + 落盘"，不做任何计算。
所有检测逻辑放在 analysis/report.py 里，好处是历史数据可以反复重跑分析，
不需要把服务端跑起来。

启动：
    pip install websockets
    python server/link_server.py

产出：
    data/events.csv     事件表（含 rtt）
    data/telemetry.csv  遥测表
"""

import asyncio
import csv
import json
import os
from datetime import datetime
from pathlib import Path

import websockets

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)

EVENTS_CSV = DATA / "events.csv"
TELE_CSV = DATA / "telemetry.csv"

EVENT_HEADER = ["ts_ms", "session_id", "seq", "event", "value", "detail"]
TELE_HEADER = ["ts_ms", "session_id", "seq", "vbat_v", "pwm_l", "pwm_r", "rssi", "heap_free"]

_clients = set()


def _open_writer(path: Path, header: list):
    """追加模式打开；文件不存在或为空时先写表头。返回 (file, writer)。"""
    new = (not path.exists()) or path.stat().st_size == 0
    f = open(path, "a", newline="", encoding="utf-8")
    w = csv.writer(f)
    if new:
        w.writerow(header)
        f.flush()
    return f, w


_ev_f = _ev_w = None
_tl_f = _tl_w = None


def _ensure_files():
    global _ev_f, _ev_w, _tl_f, _tl_w
    if _ev_w is None:
        _ev_f, _ev_w = _open_writer(EVENTS_CSV, EVENT_HEADER)
    if _tl_w is None:
        _tl_f, _tl_w = _open_writer(TELE_CSV, TELE_HEADER)


def _log(msg: str):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


async def handle(ws):
    _ensure_files()
    peer = ws.remote_address
    _clients.add(ws)
    _log(f"连接建立 {peer}，当前 {len(_clients)} 个客户端")

    try:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                _log("收到非 JSON 帧，已丢弃")
                continue

            t = msg.get("t")

            if t == "hb":
                # 原样回传时间戳，RTT 由端侧计算（避免双端时钟偏移）
                await ws.send(json.dumps({"t": "hb_ack", "ts": msg.get("ts"), "seq": msg.get("seq")}))

            elif t == "b":
                sid = msg.get("s", "")
                rows = msg.get("r", [])
                for r in rows:
                    # r = [ts, seq, ev, val]
                    if len(r) < 4:
                        continue
                    _ev_w.writerow([r[0], sid, r[1], r[2], r[3], ""])
                _ev_f.flush()
                if rows:
                    _log(f"{sid} 事件批次 {len(rows)} 条")

            elif t == "tel":
                _tl_w.writerow([
                    msg.get("ts"), msg.get("s", ""), msg.get("sq"),
                    round(float(msg.get("v", 0.0)), 3),
                    msg.get("pl", 0), msg.get("pr", 0),
                    msg.get("rs", 0), msg.get("hf", 0),
                ])
                _tl_f.flush()

    except websockets.ConnectionClosed:
        pass
    finally:
        _clients.discard(ws)
        _log(f"连接断开 {peer}，当前 {len(_clients)} 个客户端")


async def main():
    host, port = "0.0.0.0", 8765
    _log(f"监听 ws://{host}:{port}/ws ，数据写入 {DATA}")
    async with websockets.serve(handle, host, port, ping_interval=20, ping_timeout=20):
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        _log("已停止")
        for f in (_ev_f, _tl_f):
            if f:
                f.close()
