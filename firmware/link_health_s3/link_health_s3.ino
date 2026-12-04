/*
 * link_health_s3.ino  ——  ESP32-S3 链路健康数据采集端
 *
 * 设计要点（三条，都是为"可分析"服务的）：
 *   1. 时钟用 esp_timer 单调时钟（微秒级，无网络校时依赖），单位 ms
 *   2. 事件先进环形缓冲区，连上网再批量补传 —— 断网期间的数据不丢
 *   3. RTT 由本机计算（发送时打戳，收到 ack 相减），而不是服务端猜
 *
 * 依赖库（Arduino 库管理器安装）：
 *   - WebSockets    by Markus Sattler   (Links2004)
 *   - ArduinoJson   by Benoit Blanchon  (v7.x)
 *
 * 接线：电源模块输出经分压（建议 10k/10k）接到 GPIO1，用于读电压。
 *       TB6612 的 PWMA -> GPIO4, PWMB -> GPIO5（按你的实际接线改）。
 */

#include <WiFi.h>
#include <WebSocketsClient.h>
#include <ArduinoJson.h>
#include <Preferences.h>
#include "esp_timer.h"

// ============ 需要你修改的配置 ============
const char*    WIFI_SSID = "YOUR_SSID";
const char*    WIFI_PASS = "YOUR_PASS";
const char*    WS_HOST   = "192.168.1.100";   // 跑 link_server.py 的那台机器
const uint16_t WS_PORT   = 8765;
const char*    WS_PATH   = "/ws";

const int PIN_VBAT = 1;    // 电压采样（分压后）
const int PIN_PWMA = 4;
const int PIN_PWMB = 5;
// =========================================

// 时间常量
static const uint32_t TELE_PERIOD_MS = 200;    // 遥测上报周期，缺口判定以此为标称值
static const uint32_t HB_PERIOD_MS   = 1000;   // 心跳周期，也是 RTT 的采样周期
static const uint32_t HB_MISS_MS     = 3500;   // 连续无 ack 超过此值记一次 hb_miss
static const uint8_t  RING_CAP       = 200;    // 环形缓冲容量（事件条数）
static const uint8_t  BATCH_MAX      = 24;     // 单批最多发送条数

struct Row {
  uint64_t ts;        // 端侧单调时钟 ms
  uint32_t seq;       // 全局递增序号，用于定位丢包
  char     ev[12];    // 事件名，见 README 枚举
  float    val;       // 数值附加量
};

static Row      ring[RING_CAP];
static uint8_t  head  = 0;
static uint8_t  count = 0;
static uint32_t dropped = 0;      // 缓冲溢出丢弃条数（应恒为 0）
static uint32_t seqCounter = 0;

static char sessionId[28] = {0};

WebSocketsClient ws;
Preferences   prefs;

static uint32_t lastTeleMs  = 0;
static uint32_t lastHbMs    = 0;
static uint32_t lastAckMs   = 0;
static bool     missFlagged = false;
static uint32_t hbSeq       = 0;

// ---------- 工具 ----------
static inline uint64_t nowMs() { return (uint64_t)(esp_timer_get_time() / 1000ULL); }

static void pushEvent(const char* ev, float val) {
  if (count == RING_CAP) {           // 缓冲满：丢最旧的一条并计数，绝不静默
    head = (uint8_t)((head + 1) % RING_CAP);
    count--;
    dropped++;
  }
  uint8_t idx = (uint8_t)((head + count) % RING_CAP);
  ring[idx].ts  = nowMs();
  ring[idx].seq = seqCounter++;
  strncpy(ring[idx].ev, ev, sizeof(ring[idx].ev) - 1);
  ring[idx].ev[sizeof(ring[idx].ev) - 1] = '\0';
  ring[idx].val = val;
  count++;
}

static void popFront(uint8_t n) {
  while (n-- && count > 0) { head = (uint8_t)((head + 1) % RING_CAP); count--; }
}

// 批量补传：连上时把缓冲区里的历史事件一次带走
static void flushRing() {
  if (!ws.isConnected() || count == 0) return;

  JsonDocument doc;
  doc["t"] = "b";                     // batch
  doc["s"] = sessionId;
  JsonArray rows = doc["r"].to<JsonArray>();

  uint8_t n = (count < BATCH_MAX) ? count : BATCH_MAX;
  for (uint8_t i = 0; i < n; i++) {
    Row& r = ring[(head + i) % RING_CAP];
    JsonArray a = rows.add<JsonArray>();
    a.add(r.ts);
    a.add(r.seq);
    a.add(r.ev);
    a.add(r.val);
  }

  String out;
  serializeJson(doc, out);
  if (ws.sendTXT(out)) popFront(n);   // 发送成功才出队，失败保留待下次
}

// 遥测：只发**真的测得到**的量。
//
// ★ 电压默认不发（2026-12-04 修正）：机器人 1.0 目前**没有电压采样电路** ——
//   分压方案（100k + 68k + 100nF 进 GPIO1）还在采购清单里，没装。
//   之前这里直接 analogRead(PIN_VBAT)，GPIO1 悬空 → 读的是漂移值，
//   拿它当"电量"会把假数字带进全部下游分析。
//   自己装了分压就把它改成 1，并按实际分压比改 VBAT_RATIO。
#define HAS_VBAT_DIVIDER 0
#define VBAT_RATIO 2.4706f   // 100k/68k 分压 → 实际比值，未校准前不要信绝对值

// 左右轮占空比：由**驱动层**写入（0..100），不是读引脚。
// 之前写成 analogRead(PIN_PWMA) 是错的：PWM 输出引脚读回来不是占空比。
static int g_duty_l = 0;
static int g_duty_r = 0;

static void sendTelemetry() {
  if (!ws.isConnected()) return;

  JsonDocument doc;
  doc["t"]  = "tel";
  doc["s"]  = sessionId;
  doc["ts"] = nowMs();
  doc["sq"] = seqCounter++;                       // 遥测也占序号，缺口可精确定位
#if HAS_VBAT_DIVIDER
  {
    int raw = analogRead(PIN_VBAT);               // 12bit, 0..4095
    doc["v"] = raw * 3.3f / 4095.0f * VBAT_RATIO;
  }
#endif
  // 控制量（不是电流、不是功率、不是实际占空比）
  doc["pl"] = g_duty_l;
  doc["pr"] = g_duty_r;
  doc["rs"] = WiFi.RSSI();
  doc["hf"] = ESP.getFreeHeap();

  String out;
  serializeJson(doc, out);
  ws.sendTXT(out);
}

static void onWsEvent(WStype_t type, uint8_t* payload, size_t len) {
  switch (type) {
    case WStype_CONNECTED:
      pushEvent("ws_open", 0);
      lastAckMs = millis();
      break;

    case WStype_DISCONNECTED:
      pushEvent("ws_close", 0);   // 断线也要留痕：缓冲着，重连后补传
      break;

    case WStype_TEXT: {
      JsonDocument doc;
      if (deserializeJson(doc, payload, len)) return;
      const char* t = doc["t"] | "";
      if (strcmp(t, "hb_ack") == 0) {
        uint64_t tsTx = doc["ts"] | (uint64_t)0;
        uint64_t rtt  = nowMs() - tsTx;      // 本机算，绕开双端时钟偏移
        if (rtt < 60000ULL) {                // 过滤明显异常的时钟跳变
          pushEvent("rtt", (float)rtt);
        }
        lastAckMs   = millis();
        missFlagged = false;
      }
      break;
    }
    default: break;
  }
}

void setup() {
  Serial.begin(115200);
  pinMode(PIN_VBAT, INPUT);

  // session id：无 RTC 时无法用真实日期，用 mac 尾号 + 上电次数，保证唯一且可追溯
  prefs.begin("lh", false);
  uint32_t bootN = prefs.getUInt("boot", 0) + 1;
  prefs.putUInt("boot", bootN);
  prefs.end();
  snprintf(sessionId, sizeof(sessionId), "b%03lu-%04X",
           (unsigned long)bootN, (uint16_t)(ESP.getEfuseMac() & 0xFFFF));

  pushEvent("boot", (float)bootN);

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);                 // 关省电，否则心跳抖动会污染 RTT 数据
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < 15000) delay(100);
  if (WiFi.status() == WL_CONNECTED) pushEvent("wifi_conn", (float)WiFi.RSSI());
  else                                pushEvent("wifi_lost", 0);

  ws.begin(WS_HOST, WS_PORT, WS_PATH);
  ws.onEvent(onWsEvent);
  ws.setReconnectInterval(3000);

  lastTeleMs = millis();
  lastHbMs   = millis();
  lastAckMs  = millis();
}

void loop() {
  ws.loop();
  uint32_t now = millis();

  if (now - lastHbMs >= HB_PERIOD_MS) {
    lastHbMs = now;
    if (ws.isConnected()) {
      JsonDocument doc;
      doc["t"]  = "hb";
      doc["s"]  = sessionId;
      doc["ts"] = nowMs();
      doc["seq"] = ++hbSeq;
      String out;
      serializeJson(doc, out);
      ws.sendTXT(out);
    }
    // 心跳丢失判定：只记一次，避免刷屏
    if (!missFlagged && (now - lastAckMs) > HB_MISS_MS) {
      pushEvent("hb_miss", (float)(now - lastAckMs));
      missFlagged = true;
    }
  }

  if (now - lastTeleMs >= TELE_PERIOD_MS) {
    lastTeleMs = now;
    sendTelemetry();
  }

  flushRing();
}
