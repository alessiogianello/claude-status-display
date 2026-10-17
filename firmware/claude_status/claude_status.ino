// Claude Code status display for the Waveshare ESP32-S3-Touch-LCD-1.28
//
// The macOS daemon (mac/claude_status_daemon.py) sends one JSON line per
// second over serial, plus one immediately on every state change:
//   {"s":"working","clk":"14:05:33"}
//   s:   idle | working | attention | done
//   clk: the Mac's local time (for the clock shown while idle)
//
// What it shows:
//   working   -> spinning orange gear
//   attention -> white exclamation mark on red, pulsing backlight
//   done      -> white check mark on green
//   idle      -> dim clock: no Claude session is working
//   no message for LINK_TIMEOUT_MS -> screen off (Mac asleep, daemon stopped
//   or cable unplugged)
//
// A touch sends "tap" over serial; the daemon brings the session's terminal
// to the front and dismisses the check mark.
//
// IMPORTANT: build with CDCOnBoot=default,USBMode=default, otherwise Serial
// is bound to the native USB peripheral, which is not wired to the USB-C port
// on this board (the port goes through the CH343 USB-UART on UART0).
//
// Display pins: SCLK=10 MOSI=11 CS=9 DC=8 RST=14 BL=2
// CST816S touch pins: SDA=6 SCL=7 RST=4 IRQ=5
//
// Graphics: every shape is a signed distance function (SDF) evaluated per
// pixel, so edges stay anti-aliased even while the gear rotates.

#include <Arduino_GFX_Library.h>
#include <ArduinoJson.h>
#include <CST816S.h>
#include <math.h>

// Types are declared before any function: the Arduino preprocessor inserts
// its auto-generated prototypes right before the first function of the sketch.

// RGB565 buffer placed on screen; shapes are drawn in screen coordinates.
struct Surface {
  uint16_t *px;
  int x0, y0, w, h;
};

enum State : uint8_t { ST_NOLINK, ST_IDLE, ST_WORKING, ST_ATTENTION, ST_DONE, ST_NONE };

#define LCD_SCK  10
#define LCD_MOSI 11
#define LCD_CS   9
#define LCD_DC   8
#define LCD_RST  14
#define LCD_BL   2

#define TOUCH_SDA 6
#define TOUCH_SCL 7
#define TOUCH_RST 4
#define TOUCH_IRQ 5

#define SCREEN 240
#define CX 120.0f
#define CY 120.0f

const uint32_t LINK_TIMEOUT_MS = 8000;
const uint32_t GEAR_FRAME_MS = 33;
const uint32_t GEAR_TOOTH_PERIOD_MS = 450;  // time to advance by one tooth (45 degrees)
const uint32_t TICK_ANIM_MS = 380;
const uint32_t PULSE_PERIOD_MS = 1600;

const uint8_t BL_FULL = 255;
const uint8_t BL_PULSE_MIN = 90;
const uint8_t BL_IDLE = 60;

constexpr uint16_t rgb565(uint8_t r, uint8_t g, uint8_t b) {
  return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3);
}

const uint16_t C_BLACK  = rgb565(0x00, 0x00, 0x00);
const uint16_t C_WHITE  = rgb565(0xFF, 0xFF, 0xFF);
const uint16_t C_ORANGE = rgb565(0xE6, 0x7A, 0x4A);
const uint16_t C_RED    = rgb565(0xE0, 0x30, 0x36);
const uint16_t C_GREEN  = rgb565(0x2B, 0xA8, 0x58);
const uint16_t C_CLOCK  = rgb565(0xF2, 0xEC, 0xE4);
const uint16_t C_TRACK  = rgb565(0x30, 0x2A, 0x26);

Arduino_DataBus *bus = new Arduino_ESP32SPI(LCD_DC, LCD_CS, LCD_SCK, LCD_MOSI, GFX_NOT_DEFINED);
Arduino_GFX *gfx = new Arduino_GC9A01(bus, LCD_RST, 0 /* rotation */, true /* IPS */);
CST816S touch(TOUCH_SDA, TOUCH_SCL, TOUCH_RST, TOUCH_IRQ);

// ─── Drawing surfaces ──────────────────────────────────────────────────────

const int GEAR_BOX = 144;  // the gear is redrawn only inside this box

Surface full = {nullptr, 0, 0, SCREEN, SCREEN};
Surface gearBox = {nullptr, (SCREEN - GEAR_BOX) / 2, (SCREEN - GEAR_BOX) / 2, GEAR_BOX, GEAR_BOX};

void pushSurface(const Surface &s) {
  gfx->draw16bitRGBBitmap(s.x0, s.y0, s.px, s.w, s.h);
}

void fillSurface(Surface &s, uint16_t c) {
  for (int i = 0; i < s.w * s.h; i++) s.px[i] = c;
}

// RGB565 alpha blend, alpha 0..255 (quantized to 5 bits).
static inline uint16_t blend565(uint16_t bg, uint16_t fg, uint32_t a8) {
  uint32_t a = (a8 + 4) >> 3;
  uint32_t b = (bg | ((uint32_t)bg << 16)) & 0x07E0F81F;
  uint32_t f = (fg | ((uint32_t)fg << 16)) & 0x07E0F81F;
  uint32_t r = (b + (((f - b) * a) >> 5)) & 0x07E0F81F;
  return (uint16_t)(r | (r >> 16));
}

// Anti-aliased pixel coverage from the signed distance to the edge.
static inline void plotSdf(uint16_t &p, float d, uint16_t color) {
  if (d >= 0.5f) return;
  if (d <= -0.5f) p = color;
  else p = blend565(p, color, (uint32_t)((0.5f - d) * 255.0f));
}

// Evaluates sdf(x, y) at pixel centers inside the bounding box (screen coordinates).
template <typename F>
void drawShape(Surface &s, float bx0, float by0, float bx1, float by1, uint16_t color, F sdf) {
  int x0 = max((int)floorf(bx0) - 1, s.x0);
  int y0 = max((int)floorf(by0) - 1, s.y0);
  int x1 = min((int)ceilf(bx1) + 1, s.x0 + s.w - 1);
  int y1 = min((int)ceilf(by1) + 1, s.y0 + s.h - 1);
  for (int y = y0; y <= y1; y++) {
    uint16_t *row = s.px + (y - s.y0) * s.w - s.x0;
    float py = y + 0.5f;
    for (int x = x0; x <= x1; x++) plotSdf(row[x], sdf(x + 0.5f, py), color);
  }
}

static inline float sdCircle(float px, float py, float cx, float cy, float r) {
  float dx = px - cx, dy = py - cy;
  return sqrtf(dx * dx + dy * dy) - r;
}

// Segment with rounded ends (capsule) of radius r.
static inline float sdCapsule(float px, float py, float ax, float ay, float bx, float by, float r) {
  float pax = px - ax, pay = py - ay, bax = bx - ax, bay = by - ay;
  float len2 = bax * bax + bay * bay;
  float h = len2 > 0.0f ? (pax * bax + pay * bay) / len2 : 0.0f;
  h = h < 0.0f ? 0.0f : (h > 1.0f ? 1.0f : h);
  float dx = pax - bax * h, dy = pay - bay * h;
  return sqrtf(dx * dx + dy * dy) - r;
}

// Isosceles trapezoid along the y axis: half-width r1 at y=-he, r2 at y=+he.
static inline float sdTrapezoid(float px, float py, float r1, float r2, float he) {
  px = fabsf(px);
  float cax = px - fminf(px, py < 0.0f ? r1 : r2);
  float cay = fabsf(py) - he;
  float k2x = r2 - r1, k2y = 2.0f * he;
  float t = ((r2 - px) * k2x + (he - py) * k2y) / (k2x * k2x + k2y * k2y);
  t = t < 0.0f ? 0.0f : (t > 1.0f ? 1.0f : t);
  float cbx = px - r2 + k2x * t;
  float cby = py - he + k2y * t;
  float s = (cbx < 0.0f && cay < 0.0f) ? -1.0f : 1.0f;
  return s * sqrtf(fminf(cax * cax + cay * cay, cbx * cbx + cby * cby));
}

void drawDisc(Surface &s, float cx, float cy, float r, uint16_t color) {
  drawShape(s, cx - r, cy - r, cx + r, cy + r, color,
            [=](float x, float y) { return sdCircle(x, y, cx, cy, r); });
}

void drawCapsule(Surface &s, float ax, float ay, float bx, float by, float r, uint16_t color) {
  drawShape(s, fminf(ax, bx) - r, fminf(ay, by) - r, fmaxf(ax, bx) + r, fmaxf(ay, by) + r, color,
            [=](float x, float y) { return sdCapsule(x, y, ax, ay, bx, by, r); });
}

// ─── Working: gear ─────────────────────────────────────────────────────────

const int GEAR_TEETH = 8;
const float GEAR_R_TIP = 70.0f;
const float GEAR_R_BODY = 52.0f;
const float GEAR_R_HOLE = 21.0f;
const float TOOTH_R_BASE = 45.0f;     // the tooth starts inside the body
const float TOOTH_HALF_BASE = 13.5f;  // half-width at the base
const float TOOTH_HALF_TIP = 9.0f;    // half-width at the tip
const float TOOTH_ROUND = 3.0f;

void renderGear(float angle) {
  Surface &s = gearBox;
  float tc[GEAR_TEETH], ts[GEAR_TEETH];
  for (int k = 0; k < GEAR_TEETH; k++) {
    float a = angle + k * (2.0f * PI / GEAR_TEETH);
    tc[k] = cosf(a);
    ts[k] = sinf(a);
  }
  const float he = (GEAR_R_TIP - TOOTH_R_BASE) * 0.5f;
  const float um = (GEAR_R_TIP + TOOTH_R_BASE) * 0.5f;
  const float outer2 = (GEAR_R_TIP + 1.0f) * (GEAR_R_TIP + 1.0f);
  const float holeIn2 = (GEAR_R_HOLE - 1.0f) * (GEAR_R_HOLE - 1.0f);
  const float solidIn2 = (GEAR_R_HOLE + 1.0f) * (GEAR_R_HOLE + 1.0f);
  const float solidOut2 = (GEAR_R_BODY - 1.0f) * (GEAR_R_BODY - 1.0f);

  uint16_t *p = s.px;
  for (int y = 0; y < s.h; y++) {
    float dy = s.y0 + y + 0.5f - CY;
    for (int x = 0; x < s.w; x++, p++) {
      float dx = s.x0 + x + 0.5f - CX;
      float r2 = dx * dx + dy * dy;
      if (r2 >= outer2 || r2 <= holeIn2) { *p = C_BLACK; continue; }
      if (r2 >= solidIn2 && r2 <= solidOut2) { *p = C_ORANGE; continue; }

      float r = sqrtf(r2);
      int best = 0;
      float u = -1e9f;
      for (int k = 0; k < GEAR_TEETH; k++) {
        float uk = dx * tc[k] + dy * ts[k];
        if (uk > u) { u = uk; best = k; }
      }
      float v = -dx * ts[best] + dy * tc[best];
      float dTooth = sdTrapezoid(v, u - um, TOOTH_HALF_BASE - TOOTH_ROUND,
                                 TOOTH_HALF_TIP - TOOTH_ROUND, he - TOOTH_ROUND) - TOOTH_ROUND;
      float d = fminf(r - GEAR_R_BODY, dTooth);
      d = fmaxf(d, GEAR_R_HOLE - r);
      *p = C_BLACK;
      plotSdf(*p, d, C_ORANGE);
    }
  }
}

void gearFrame(uint32_t now) {
  float phase = (float)(now % GEAR_TOOTH_PERIOD_MS) / GEAR_TOOTH_PERIOD_MS;
  renderGear(phase * (2.0f * PI / GEAR_TEETH));
  pushSurface(gearBox);
}

// ─── Attention: exclamation mark ───────────────────────────────────────────

void drawAttention() {
  fillSurface(full, C_RED);
  drawCapsule(full, CX, 62, CX, 132, 14, C_WHITE);
  drawDisc(full, CX, 172, 15, C_WHITE);
  pushSurface(full);
}

// ─── Done: check mark (drawn with an animated stroke) ──────────────────────

const float TICK_AX = 70, TICK_AY = 124;
const float TICK_BX = 104, TICK_BY = 158;
const float TICK_CX = 172, TICK_CY = 90;
const float TICK_R = 13;

void drawDone(float t) {
  fillSurface(full, C_GREEN);
  float l1 = hypotf(TICK_BX - TICK_AX, TICK_BY - TICK_AY);
  float l2 = hypotf(TICK_CX - TICK_BX, TICK_CY - TICK_BY);
  float len = t * (l1 + l2);
  float k1 = fminf(len, l1) / l1;
  float k2 = len > l1 ? fminf((len - l1) / l2, 1.0f) : -1.0f;
  float px = TICK_AX + (TICK_BX - TICK_AX) * k1, py = TICK_AY + (TICK_BY - TICK_AY) * k1;
  float qx = TICK_BX + (TICK_CX - TICK_BX) * k2, qy = TICK_BY + (TICK_CY - TICK_BY) * k2;
  drawShape(full, TICK_AX - TICK_R, TICK_CY - TICK_R, TICK_CX + TICK_R, TICK_BY + TICK_R, C_WHITE,
            [=](float x, float y) {
              float d = sdCapsule(x, y, TICK_AX, TICK_AY, px, py, TICK_R);
              if (k2 >= 0.0f) d = fminf(d, sdCapsule(x, y, TICK_BX, TICK_BY, qx, qy, TICK_R));
              return d;
            });
  pushSurface(full);
}

// ─── Idle: rounded 7-segment clock + seconds dot ───────────────────────────

const float DIGIT_W = 30, DIGIT_H = 58, SEG_R = 4, SEG_GAP = SEG_R + 3.5f;
const float DIGIT_X[4] = {34, 76, 134, 176};
const float DIGIT_Y = CY - DIGIT_H / 2;
const float SEC_RING_R = 106;

// bit0=a (top) b c d e f g (middle), clockwise starting from the top
const uint8_t DIGIT_SEGS[10] = {
  0b0111111, 0b0000110, 0b1011011, 0b1001111, 0b1100110,
  0b1101101, 0b1111101, 0b0000111, 0b1111111, 0b1101111,
};

void drawDigit(float ox, float oy, int digit) {
  const float w = DIGIT_W, h = DIGIT_H, m = DIGIT_H / 2, g = SEG_GAP;
  const float seg[7][4] = {
    {g, 0, w - g, 0},          // a
    {w, g, w, m - g},          // b
    {w, m + g, w, h - g},      // c
    {g, h, w - g, h},          // d
    {0, m + g, 0, h - g},      // e
    {0, g, 0, m - g},          // f
    {g, m, w - g, m},          // g
  };
  for (int i = 0; i < 7; i++) {
    if (DIGIT_SEGS[digit] & (1 << i)) {
      drawCapsule(full, ox + seg[i][0], oy + seg[i][1], ox + seg[i][2], oy + seg[i][3], SEG_R, C_CLOCK);
    }
  }
}

void drawClock(int secOfDay) {
  fillSurface(full, C_BLACK);
  if (secOfDay >= 0) {
    int hh = secOfDay / 3600, mm = (secOfDay / 60) % 60, ss = secOfDay % 60;
    int digits[4] = {hh / 10, hh % 10, mm / 10, mm % 10};
    for (int i = 0; i < 4; i++) drawDigit(DIGIT_X[i], DIGIT_Y, digits[i]);
    drawDisc(full, CX, CY - 12, SEG_R, C_CLOCK);
    drawDisc(full, CX, CY + 12, SEG_R, C_CLOCK);

    const float ringIn2 = (SEC_RING_R - 2) * (SEC_RING_R - 2);
    const float ringOut2 = (SEC_RING_R + 2) * (SEC_RING_R + 2);
    drawShape(full, CX - SEC_RING_R, CY - SEC_RING_R, CX + SEC_RING_R, CY + SEC_RING_R, C_TRACK,
              [=](float x, float y) {
                float dx = x - CX, dy = y - CY, r2 = dx * dx + dy * dy;
                if (r2 < ringIn2 || r2 > ringOut2) return 1.0f;
                return fabsf(sqrtf(r2) - SEC_RING_R) - 0.75f;
              });
    float a = ss * (2.0f * PI / 60.0f) - PI / 2;
    drawDisc(full, CX + SEC_RING_R * cosf(a), CY + SEC_RING_R * sinf(a), 4.5f, C_ORANGE);
  }
  pushSurface(full);
}

// ─── State and backlight ───────────────────────────────────────────────────

State target = ST_IDLE;   // last state received from the daemon
State shown = ST_NONE;    // state currently on screen
bool linked = false;
uint32_t lastMsgMs = 0;
uint32_t stateSinceMs = 0;
uint32_t lastGearFrameMs = 0;
bool tickAnimating = false;
int lastClockSec = -2;

int32_t clockBaseSec = -1;
uint32_t clockBaseMs = 0;

uint8_t currentBl = 0;

void setBacklight(uint8_t v) {
  if (v == currentBl) return;
  currentBl = v;
  ledcWrite(LCD_BL, v);
}

int clockSeconds(uint32_t now) {
  if (clockBaseSec < 0) return -1;
  return (clockBaseSec + (now - clockBaseMs) / 1000) % 86400;
}

void enterState(State st, uint32_t now) {
  stateSinceMs = now;
  tickAnimating = false;
  switch (st) {
    case ST_NOLINK:
      setBacklight(0);
      gfx->fillScreen(C_BLACK);
      break;
    case ST_IDLE:
      lastClockSec = clockSeconds(now);
      drawClock(lastClockSec);
      setBacklight(BL_IDLE);
      break;
    case ST_WORKING:
      gfx->fillScreen(C_BLACK);
      gearFrame(now);
      lastGearFrameMs = now;
      setBacklight(BL_FULL);
      break;
    case ST_ATTENTION:
      drawAttention();
      setBacklight(BL_FULL);
      break;
    case ST_DONE:
      drawDone(0.0f);
      tickAnimating = true;
      setBacklight(BL_FULL);
      break;
    default:
      break;
  }
}

// ─── Serial and touch ──────────────────────────────────────────────────────

char lineBuf[256];
size_t lineLen = 0;

void handleLine(const char *line) {
  JsonDocument doc;
  if (deserializeJson(doc, line)) return;  // stray lines (e.g. bootloader output)

  const char *s = doc["s"] | "";
  State st;
  if (!strcmp(s, "idle")) st = ST_IDLE;
  else if (!strcmp(s, "working")) st = ST_WORKING;
  else if (!strcmp(s, "attention")) st = ST_ATTENTION;
  else if (!strcmp(s, "done")) st = ST_DONE;
  else return;

  target = st;
  linked = true;
  lastMsgMs = millis();

  int hh, mm, ss;
  const char *clk = doc["clk"] | "";
  if (sscanf(clk, "%d:%d:%d", &hh, &mm, &ss) == 3) {
    clockBaseSec = hh * 3600 + mm * 60 + ss;
    clockBaseMs = lastMsgMs;
  }
}

void pollSerial() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n') {
      lineBuf[lineLen] = '\0';
      handleLine(lineBuf);
      lineLen = 0;
    } else if (c != '\r' && lineLen < sizeof(lineBuf) - 1) {
      lineBuf[lineLen++] = c;
    }
  }
}

// One "tap" per burst of touch events (a burst ends after 300 ms without
// events): the CST816S event types depend on its mode, so they are ignored.
bool touchActive = false;
uint32_t lastTouchEvtMs = 0;

void pollTouch(uint32_t now) {
  if (touch.available()) {
    if (!touchActive) Serial.println("tap");
    touchActive = true;
    lastTouchEvtMs = now;
  } else if (touchActive && now - lastTouchEvtMs > 300) {
    touchActive = false;
  }
}

// ─── Setup / loop ──────────────────────────────────────────────────────────

void setup() {
  Serial.begin(115200);

  ledcAttach(LCD_BL, 5000, 8);
  ledcWrite(LCD_BL, 0);

  gfx->begin();
  gfx->fillScreen(C_BLACK);
  touch.begin();

  full.px = (uint16_t *)malloc(SCREEN * SCREEN * sizeof(uint16_t));
  gearBox.px = (uint16_t *)malloc(GEAR_BOX * GEAR_BOX * sizeof(uint16_t));
  if (!full.px || !gearBox.px) {
    gfx->setTextColor(C_WHITE);
    gfx->setTextSize(2);
    gfx->setCursor(50, 110);
    gfx->print("no memory");
    ledcWrite(LCD_BL, BL_FULL);
    while (true) delay(1000);
  }

  Serial.println("claude-status ready");
}

void loop() {
  pollSerial();
  // Read after pollSerial: lastMsgMs/clockBaseMs (set there) must not be in
  // the future, otherwise now - lastMsgMs underflows and the screen blanks for
  // a frame, as if the link had been lost.
  uint32_t now = millis();
  pollTouch(now);

  State want = (!linked || now - lastMsgMs > LINK_TIMEOUT_MS) ? ST_NOLINK : target;
  if (want != shown) {
    shown = want;
    enterState(want, now);
    return;
  }

  switch (shown) {
    case ST_WORKING:
      if (now - lastGearFrameMs >= GEAR_FRAME_MS) {
        lastGearFrameMs = now;
        gearFrame(now);
      }
      break;
    case ST_ATTENTION: {
      float ph = (float)(now % PULSE_PERIOD_MS) / PULSE_PERIOD_MS;
      float k = 0.5f + 0.5f * cosf(ph * 2.0f * PI);
      setBacklight(BL_PULSE_MIN + (uint8_t)((BL_FULL - BL_PULSE_MIN) * k));
      break;
    }
    case ST_DONE:
      if (tickAnimating) {
        float t = (float)(now - stateSinceMs) / TICK_ANIM_MS;
        if (t >= 1.0f) {
          t = 1.0f;
          tickAnimating = false;
        }
        drawDone(1.0f - (1.0f - t) * (1.0f - t));  // ease-out
      }
      break;
    case ST_IDLE: {
      int sec = clockSeconds(now);
      if (sec != lastClockSec) {
        lastClockSec = sec;
        drawClock(sec);
      }
      break;
    }
    default:
      break;
  }
}
