/*
 * WOKWI TEST of esp32_attendance.ino - runs the real system code in the simulator.
 * ---------------------------------------------------------------------------------
 * Wokwi has no RC522, so instead of tapping a card you TYPE A CARD UID in the Serial
 * Monitor and press Enter (e.g. 31C1BA75). Everything else is the real firmware:
 * Wi-Fi, HTTPS POST to your server's /api/scan with the device key, the reply on the
 * LCD, LEDs, buzzer, servo gate, and the offline queue.
 *
 * Commands in the Serial Monitor:
 *   31C1BA75        tap that card (any hex UID)
 *   offline         pretend the server is down (scans are saved offline)
 *   online          back to normal; saved scans are sent within 20 s
 *   queue           show how many scans are waiting
 *
 * Set SERVER_URL and API_KEY below (Settings -> Device key on your site).
 * Wokwi's Wi-Fi network is "Wokwi-GUEST" with no password.
 */

#include <WiFi.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>
#include <SPI.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>
#include <ESP32Servo.h>
#include <Preferences.h>
#include <time.h>

// ===================== YOUR SETTINGS =====================
const char *WIFI_SSID     = "Wokwi-GUEST";   // Wokwi's simulated Wi-Fi
const char *WIFI_PASSWORD = "";
// Vercel:  "https://your-app.vercel.app/api/scan"
// Local:   "http://192.168.1.50:5000/api/scan"
const char *SERVER_URL    = "https://student-attendance-system-server.vercel.app/api/scan";
const char *API_KEY       = "paste-from-settings"; // dashboard -> Settings -> Device API key
const char *DEVICE_NAME   = "wokwi-esp32";       // letters, digits, - and _ only
const char *ROOM          = "";      // "" = gate reader. Classroom reader: the room name from the Timetable, e.g. "R201"

// ===================== PIN MAP (change here) =====================
#define PIN_RC522_SDA    5    // SS
#define PIN_RC522_SCK   18
#define PIN_RC522_MOSI  23
#define PIN_RC522_MISO  19
#define PIN_RC522_RST   27
#define PIN_LCD_SDA     21
#define PIN_LCD_SCL     22
#define LCD_ADDR        0x27
#define LCD_ADDR_ALT    0x3F
#define PIN_SERVO       13
#define PIN_LED_GREEN   25
#define PIN_LED_RED     26
#define PIN_BUZZER      14

// ===================== SETTINGS =====================
#define SERIAL_BAUD        115200
#define WIFI_TIMEOUT_MS    15000
// 4 s is plenty on a LAN. Over the internet (Vercel) the first request after
// idle may include a cold start + TLS handshake, so allow a little more.
#define REPLY_TIMEOUT_MS   8000
#define GATE_OPEN_ANGLE    90
#define GATE_CLOSED_ANGLE  0
#define GATE_OPEN_MS       2500
#define MESSAGE_MS         2000
#define OFFLINE_MAX        200      // scans kept while offline
#define SYNC_EVERY_MS      20000    // retry sending saved scans

bool forceOffline = false;   // "offline" command: pretend the server is down
LiquidCrystal_I2C *lcd;
Servo gate;

// ---------------- offline queue (stored in flash with Preferences) ----------------
struct QItem { char uid[21]; uint32_t ts; };   // ts = Unix seconds, 0 = clock unknown
Preferences prefs;
QItem queueItems[OFFLINE_MAX];
uint16_t queueLen = 0;
unsigned long lastSync = 0;

void queueSave() {
  prefs.putBytes("q", queueItems, queueLen * sizeof(QItem));
  prefs.putUShort("n", queueLen);
}

void queueLoad() {
  queueLen = prefs.getUShort("n", 0);
  if (queueLen > OFFLINE_MAX) queueLen = 0;
  if (queueLen) prefs.getBytes("q", queueItems, queueLen * sizeof(QItem));
}

uint32_t nowUnix() {
  time_t t = time(nullptr);
  return t > 1700000000 ? (uint32_t)t : 0;      // 0 until NTP has set the clock
}

void queuePush(const String &uid) {
  if (queueLen == OFFLINE_MAX) {                 // full: drop the oldest
    memmove(queueItems, queueItems + 1, (OFFLINE_MAX - 1) * sizeof(QItem));
    queueLen--;
  }
  QItem &it = queueItems[queueLen++];
  memset(&it, 0, sizeof(it));
  uid.toCharArray(it.uid, sizeof(it.uid));
  it.ts = nowUnix();
  queueSave();
  Serial.printf("Saved offline (%u waiting)\n", queueLen);
}

// ---------------------------------------------------------------
bool i2cPresent(uint8_t addr) {
  Wire.beginTransmission(addr);
  return Wire.endTransmission() == 0;
}

void lcdShow(const String &l1, const String &l2) {
  lcd->clear();
  lcd->setCursor(0, 0);
  lcd->print(l1.substring(0, 16));
  lcd->setCursor(0, 1);
  lcd->print(l2.substring(0, 16));
}

void showIdle() {
  digitalWrite(PIN_LED_GREEN, LOW);
  digitalWrite(PIN_LED_RED, LOW);
  if (queueLen) lcdShow("Put your card", "Unsent: " + String(queueLen));
  else lcdShow("Put your card", "Attendance");
}

void beep(unsigned int freq, unsigned long ms) {
  tone(PIN_BUZZER, freq, ms);
  delay(ms);
  noTone(PIN_BUZZER);
}

void openGate() {
  gate.write(GATE_OPEN_ANGLE);
  delay(GATE_OPEN_MS);
  gate.write(GATE_CLOSED_ANGLE);
  delay(300);
}


bool connectWiFi(unsigned long timeoutMs) {
  if (WiFi.status() == WL_CONNECTED) return true;
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD, 6);   // Wokwi-GUEST is on channel 6 (faster connect)
  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < timeoutMs) {
    delay(250);
    Serial.print('.');
  }
  Serial.println();
  return WiFi.status() == WL_CONNECTED;
}

// Sends one scan. ts = 0 means "now"; otherwise the real time of an offline tap.
// Returns the reply line, or "" if the server could not be reached.
String postScan(const String &uid, uint32_t ts, bool quiet) {
  if (forceOffline) { Serial.println("(offline test: not sending)"); return ""; }
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("Wi-Fi lost, reconnecting...");
    if (!quiet) lcdShow("Wi-Fi reconnect", "...");
    WiFi.disconnect();
    if (!connectWiFi(5000)) return "";
  }

  WiFiClient plain;
  WiFiClientSecure secure;
  HTTPClient http;
  bool https = strncmp(SERVER_URL, "https", 5) == 0;
  if (https) {
    // Encrypts traffic but skips certificate validation. For stricter security,
    // use secure.setCACert(rootCA) with your host's root certificate instead.
    secure.setInsecure();
    if (!http.begin(secure, SERVER_URL)) return "";
  } else {
    if (!http.begin(plain, SERVER_URL)) return "";
  }
  http.setConnectTimeout(REPLY_TIMEOUT_MS);
  http.setTimeout(REPLY_TIMEOUT_MS);
  http.addHeader("Content-Type", "application/x-www-form-urlencoded");
  http.addHeader("X-API-Key", API_KEY);

  String form = "uid=" + uid + "&device=" + DEVICE_NAME;
  if (ROOM[0]) form += String("&room=") + ROOM;
  if (ts) form += "&ts=" + String(ts);
  int code = http.POST(form);
  String body = code > 0 ? http.getString() : "";
  http.end();
  Serial.printf("HTTP %d: %s\n", code, body.c_str());

  body.trim();
  int nl = body.indexOf('\n');
  if (nl >= 0) body = body.substring(0, nl);
  if (body.startsWith("IN|") || body.startsWith("OUT|") ||
      body.startsWith("INFO|") || body.startsWith("DENY|")) return body;
  return "";
}

void handleResult(const String &result, const String &l1, const String &l2) {
  lcdShow(l1, l2);
  if (result == "IN" || result == "OUT") {
    digitalWrite(PIN_LED_GREEN, HIGH);
    beep(2500, 100); delay(80); beep(2500, 100);
    openGate();
  } else if (result == "INFO") {
    digitalWrite(PIN_LED_GREEN, HIGH);
    beep(2000, 150);
    delay(MESSAGE_MS);
  } else {
    digitalWrite(PIN_LED_RED, HIGH);
    beep(400, 800);
    delay(MESSAGE_MS);
  }
  showIdle();
}

// Send saved scans, oldest first. Stops at the first failure. Returns true when empty.
bool flushQueue(bool quiet) {
  while (queueLen) {
    String reply = postScan(String(queueItems[0].uid), queueItems[0].ts, quiet);
    if (reply.length() == 0) return false;             // still offline
    Serial.printf("Synced %s -> %s\n", queueItems[0].uid, reply.c_str());
    memmove(queueItems, queueItems + 1, (queueLen - 1) * sizeof(QItem));
    queueLen--;
    queueSave();
  }
  return true;
}

void showSavedOffline() {
  lcdShow("Saved offline", "Will sync later");
  for (int i = 0; i < 2; i++) {                        // amber-ish: both LEDs blink
    digitalWrite(PIN_LED_GREEN, HIGH); digitalWrite(PIN_LED_RED, HIGH);
    beep(900, 120);
    digitalWrite(PIN_LED_GREEN, LOW); digitalWrite(PIN_LED_RED, LOW);
    delay(120);
  }
  delay(MESSAGE_MS);                                   // gate stays closed: card not verified
  showIdle();
}

// ---------------------------------------------------------------
void setup() {
  Serial.begin(SERIAL_BAUD);
  delay(200);
  Serial.println("\nRFID Attendance (ESP32)");

  pinMode(PIN_LED_GREEN, OUTPUT);
  pinMode(PIN_LED_RED, OUTPUT);
  pinMode(PIN_BUZZER, OUTPUT);

  Wire.begin(PIN_LCD_SDA, PIN_LCD_SCL);
  uint8_t addr = i2cPresent(LCD_ADDR) ? LCD_ADDR : (i2cPresent(LCD_ADDR_ALT) ? LCD_ADDR_ALT : LCD_ADDR);
  Serial.printf("LCD at 0x%02X\n", addr);
  lcd = new LiquidCrystal_I2C(addr, 16, 2);
  lcd->init();
  lcd->backlight();
  lcdShow("Attendance", "Starting...");

  Serial.println("Wokwi test: type a card UID (e.g. 31C1BA75) and press Enter");

  ESP32PWM::allocateTimer(0);
  ESP32PWM::allocateTimer(1);
  gate.setPeriodHertz(50);
  gate.attach(PIN_SERVO, 500, 2400);
  gate.write(GATE_CLOSED_ANGLE);

  prefs.begin("attendance", false);
  queueLoad();
  Serial.printf("Offline queue: %u saved scans\n", queueLen);
  configTime(0, 0, "pool.ntp.org", "time.google.com");  // UTC; the server converts to local time

  lcdShow("Connecting WiFi", WIFI_SSID);
  Serial.printf("Connecting to %s", WIFI_SSID);
  if (connectWiFi(WIFI_TIMEOUT_MS)) {
    Serial.print("Wi-Fi OK, IP: ");
    Serial.println(WiFi.localIP());
    lcdShow("WiFi connected", WiFi.localIP().toString());
    beep(2000, 80);
  } else {
    Serial.println("Wi-Fi FAILED (will retry on each scan)");
    lcdShow("WiFi failed", "Retry on scan");
    digitalWrite(PIN_LED_RED, HIGH);
    beep(400, 500);
  }
  delay(2000);
  showIdle();
}

// Wokwi: a "tap" is a UID typed in the Serial Monitor
String readTypedUid() {
  if (!Serial.available()) return "";
  String line = Serial.readStringUntil('\n');
  line.trim();
  String low = line; low.toLowerCase();
  if (low == "offline") { forceOffline = true;  Serial.println("Server now OFFLINE (simulated)"); return ""; }
  if (low == "online")  { forceOffline = false; Serial.println("Server back ONLINE - saved scans will be sent"); lastSync = 0; return ""; }
  if (low == "queue")   { Serial.printf("%u scans waiting\n", queueLen); return ""; }
  String uid;
  for (unsigned i = 0; i < line.length(); i++) if (isxdigit(line[i])) uid += (char)toupper(line[i]);
  if (uid.length() < 4) { if (line.length()) Serial.println("Type a card UID like 31C1BA75"); return ""; }
  return uid;
}

void loop() {
  String uid = readTypedUid();
  if (uid.length() == 0) {
    // background: send saved scans when the server is reachable again
    if (queueLen && millis() - lastSync > SYNC_EVERY_MS) {
      lastSync = millis();
      if (WiFi.status() == WL_CONNECTED || connectWiFi(3000)) {
        uint16_t before = queueLen;
        flushQueue(true);
        if (queueLen != before) showIdle();            // update "Unsent: n"
      }
    }
    delay(20);
    return;
  }

  Serial.print("Card UID: ");
  Serial.println(uid);
  lcdShow("Card read", uid);

  // Older saved scans go first so the server sees them in the right order.
  if (queueLen && !flushQueue(false)) {
    queuePush(uid);
    showSavedOffline();
    return;
  }
  String reply = postScan(uid, 0, false);
  if (reply.length() == 0) {
    queuePush(uid);
    showSavedOffline();
    return;
  }

  int p1 = reply.indexOf('|');
  int p2 = reply.indexOf('|', p1 + 1);
  String result = reply.substring(0, p1);
  String l1 = p2 > 0 ? reply.substring(p1 + 1, p2) : reply.substring(p1 + 1);
  String l2 = p2 > 0 ? reply.substring(p2 + 1) : "";
  handleResult(result, l1, l2);
}
