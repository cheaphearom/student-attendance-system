/*
 * RFID Student Attendance - ESP32 Dev Module firmware
 * ----------------------------------------------------
 * Reads an RC522 card and POSTs it over Wi-Fi to the server:
 *     POST <SERVER_URL>   form: uid=31C1BA75&device=<DEVICE_NAME>
 *     header X-API-Key: <API_KEY>
 * Reply (plain text): "RESULT|line1|line2\n"
 *
 * Works with both:
 *   - the hosted server on Vercel:   https://your-app.vercel.app/api/scan
 *   - a local server on your LAN:     http://192.168.1.50:5000/api/scan
 *
 * Libraries (Library Manager):
 *   MFRC522            by GithubCommunity
 *   LiquidCrystal I2C  by Frank de Brabander
 *   ESP32Servo         by Kevin Harrington
 * Board: "ESP32 Dev Module" (esp32 by Espressif Systems, core 2.x or 3.x)
 */

#include <WiFi.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>
#include <SPI.h>
#include <Wire.h>
#include <MFRC522.h>
#include <LiquidCrystal_I2C.h>
#include <ESP32Servo.h>

// ===================== YOUR SETTINGS =====================
const char *WIFI_SSID     = "YourWiFi";
const char *WIFI_PASSWORD = "YourPassword";
// Vercel:  "https://your-app.vercel.app/api/scan"
// Local:   "http://192.168.1.50:5000/api/scan"
const char *SERVER_URL    = "https://your-app.vercel.app/api/scan";
const char *API_KEY       = "paste-from-settings"; // dashboard -> Settings -> Device API key
const char *DEVICE_NAME   = "esp32-gate1";       // letters, digits, - and _ only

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

MFRC522 rfid(PIN_RC522_SDA, PIN_RC522_RST);
LiquidCrystal_I2C *lcd;
Servo gate;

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
  lcdShow("Put your card", "Attendance");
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

String uidToHex() {
  String s;
  for (byte i = 0; i < rfid.uid.size; i++) {
    if (rfid.uid.uidByte[i] < 0x10) s += '0';
    s += String(rfid.uid.uidByte[i], HEX);
  }
  s.toUpperCase();
  return s;
}

bool connectWiFi(unsigned long timeoutMs) {
  if (WiFi.status() == WL_CONNECTED) return true;
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < timeoutMs) {
    delay(250);
    Serial.print('.');
  }
  Serial.println();
  return WiFi.status() == WL_CONNECTED;
}

// Sends the UID. Returns the reply line, or "" if there is no valid reply.
String postScan(const String &uid) {
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("Wi-Fi lost, reconnecting...");
    lcdShow("Wi-Fi reconnect", "...");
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

  int code = http.POST("uid=" + uid + "&device=" + DEVICE_NAME);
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

  SPI.begin(PIN_RC522_SCK, PIN_RC522_MISO, PIN_RC522_MOSI, PIN_RC522_SDA);
  rfid.PCD_Init();
  delay(50);
  byte v = rfid.PCD_ReadRegister(MFRC522::VersionReg);
  Serial.printf("RC522 version: 0x%02X\n", v);
  if (v == 0x00 || v == 0xFF) {
    lcdShow("RC522 not found", "Check wiring");
    delay(3000);
  }

  ESP32PWM::allocateTimer(0);
  ESP32PWM::allocateTimer(1);
  gate.setPeriodHertz(50);
  gate.attach(PIN_SERVO, 500, 2400);
  gate.write(GATE_CLOSED_ANGLE);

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

void loop() {
  if (!rfid.PICC_IsNewCardPresent() || !rfid.PICC_ReadCardSerial()) {
    delay(20);
    return;
  }

  String uid = uidToHex();
  rfid.PICC_HaltA();
  rfid.PCD_StopCrypto1();
  Serial.print("Card UID: ");
  Serial.println(uid);
  lcdShow("Card read", uid);

  String reply = postScan(uid);
  if (reply.length() == 0) {
    handleResult("DENY", "Server offline", uid);
    return;
  }

  int p1 = reply.indexOf('|');
  int p2 = reply.indexOf('|', p1 + 1);
  String result = reply.substring(0, p1);
  String l1 = p2 > 0 ? reply.substring(p1 + 1, p2) : reply.substring(p1 + 1);
  String l2 = p2 > 0 ? reply.substring(p2 + 1) : "";
  handleResult(result, l1, l2);
}
