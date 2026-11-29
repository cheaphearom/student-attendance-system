/*
 * RFID Student Attendance - Arduino UNO firmware
 * ------------------------------------------------
 * Reads an RC522 card, sends "UID:31C1BA75\n" over USB serial (9600 baud),
 * waits up to 4 s for the reply "RESULT|line1|line2\n" and shows it on the
 * 16x2 I2C LCD with LED / buzzer / servo-gate feedback.
 *
 * The other end of the USB cable is either:
 *   - server/app.py running locally with SERIAL_PORT set, or
 *   - server/bridge.py forwarding to the hosted (Vercel) server.
 *
 * NOTE: Do not open the Arduino Serial Monitor while the server/bridge is
 * running - only one program can use the COM port at a time.
 *
 * Libraries (Library Manager):
 *   MFRC522            by GithubCommunity
 *   LiquidCrystal I2C  by Frank de Brabander
 *   Servo              (built in)
 */

#include <SPI.h>
#include <Wire.h>
#include <MFRC522.h>
#include <LiquidCrystal_I2C.h>
#include <Servo.h>

// ===================== PIN MAP (change here) =====================
// RC522 (powered from 3.3V!)
#define PIN_RC522_SDA   10   // SS / SDA
#define PIN_RC522_RST    9
#define PIN_RC522_SCK   13   // hardware SPI - fixed on UNO, listed for reference
#define PIN_RC522_MOSI  11   // hardware SPI - fixed on UNO
#define PIN_RC522_MISO  12   // hardware SPI - fixed on UNO
// LCD I2C
#define PIN_LCD_SDA     A4   // hardware I2C - fixed on UNO, listed for reference
#define PIN_LCD_SCL     A5   // hardware I2C - fixed on UNO
#define LCD_ADDR        0x27
#define LCD_ADDR_ALT    0x3F
// Outputs
#define PIN_SERVO        3
#define PIN_LED_GREEN    4
#define PIN_LED_RED      5
#define PIN_BUZZER       7

// ===================== SETTINGS =====================
#define SERIAL_BAUD        9600
#define REPLY_TIMEOUT_MS   4000
#define GATE_OPEN_ANGLE    90
#define GATE_CLOSED_ANGLE  0
#define GATE_OPEN_MS       2500
#define MESSAGE_MS         2000   // how long INFO/DENY stays on the LCD

MFRC522 rfid(PIN_RC522_SDA, PIN_RC522_RST);
LiquidCrystal_I2C *lcd;
Servo gate;

char rxBuf[64];

// ---------------------------------------------------------------
bool i2cPresent(uint8_t addr) {
  Wire.beginTransmission(addr);
  return Wire.endTransmission() == 0;
}

void lcdShow(const char *l1, const char *l2) {
  lcd->clear();
  lcd->setCursor(0, 0);
  for (uint8_t i = 0; i < 16 && l1[i]; i++) lcd->print(l1[i]);
  lcd->setCursor(0, 1);
  for (uint8_t i = 0; i < 16 && l2[i]; i++) lcd->print(l2[i]);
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

// Read the UID as uppercase hex without spaces, e.g. "31C1BA75"
void uidToHex(char *out) {
  const char hex[] = "0123456789ABCDEF";
  uint8_t n = 0;
  for (byte i = 0; i < rfid.uid.size && i < 10; i++) {
    out[n++] = hex[rfid.uid.uidByte[i] >> 4];
    out[n++] = hex[rfid.uid.uidByte[i] & 0x0F];
  }
  out[n] = '\0';
}

bool isReply(const char *s) {
  return !strncmp(s, "IN|", 3) || !strncmp(s, "OUT|", 4) ||
         !strncmp(s, "INFO|", 5) || !strncmp(s, "DENY|", 5);
}

// Wait for one valid reply line. Returns false on timeout.
bool readReply(unsigned long timeoutMs) {
  uint8_t n = 0;
  unsigned long start = millis();
  while (millis() - start < timeoutMs) {
    while (Serial.available()) {
      char c = Serial.read();
      if (c == '\r') continue;
      if (c == '\n') {
        rxBuf[n] = '\0';
        if (isReply(rxBuf)) return true;
        n = 0;                       // ignore any other line
      } else if (n < sizeof(rxBuf) - 1) {
        rxBuf[n++] = c;
      }
    }
  }
  return false;
}

// Split "RESULT|line1|line2" in place
void splitReply(char *&result, char *&l1, char *&l2) {
  result = rxBuf;
  l1 = (char *)"";
  l2 = (char *)"";
  char *p = strchr(rxBuf, '|');
  if (!p) return;
  *p = '\0';
  l1 = p + 1;
  p = strchr(l1, '|');
  if (!p) return;
  *p = '\0';
  l2 = p + 1;
}

void handleResult(const char *result, const char *l1, const char *l2) {
  lcdShow(l1, l2);
  if (!strcmp(result, "IN") || !strcmp(result, "OUT")) {
    digitalWrite(PIN_LED_GREEN, HIGH);
    beep(2500, 100); delay(80); beep(2500, 100);
    openGate();
  } else if (!strcmp(result, "INFO")) {
    digitalWrite(PIN_LED_GREEN, HIGH);
    beep(2000, 150);
    delay(MESSAGE_MS);
  } else {  // DENY or anything unexpected
    digitalWrite(PIN_LED_RED, HIGH);
    beep(400, 800);
    delay(MESSAGE_MS);
  }
  showIdle();
}

// ---------------------------------------------------------------
void setup() {
  Serial.begin(SERIAL_BAUD);

  pinMode(PIN_LED_GREEN, OUTPUT);
  pinMode(PIN_LED_RED, OUTPUT);
  pinMode(PIN_BUZZER, OUTPUT);

  Wire.begin();
  uint8_t addr = i2cPresent(LCD_ADDR) ? LCD_ADDR : (i2cPresent(LCD_ADDR_ALT) ? LCD_ADDR_ALT : LCD_ADDR);
  lcd = new LiquidCrystal_I2C(addr, 16, 2);
  lcd->init();
  lcd->backlight();
  lcdShow("Attendance", "Starting...");

  SPI.begin();
  rfid.PCD_Init();
  delay(50);

  gate.attach(PIN_SERVO);
  gate.write(GATE_CLOSED_ANGLE);

  // quick self-test
  digitalWrite(PIN_LED_GREEN, HIGH); digitalWrite(PIN_LED_RED, HIGH);
  beep(2000, 80);
  delay(400);

  byte v = rfid.PCD_ReadRegister(MFRC522::VersionReg);
  if (v == 0x00 || v == 0xFF) {
    lcdShow("RC522 not found", "Check wiring");
    digitalWrite(PIN_LED_GREEN, LOW);
    beep(400, 800);
    delay(3000);
  }
  showIdle();
}

void loop() {
  if (!rfid.PICC_IsNewCardPresent() || !rfid.PICC_ReadCardSerial()) return;

  char uid[21];
  uidToHex(uid);
  rfid.PICC_HaltA();
  rfid.PCD_StopCrypto1();

  lcdShow("Card read", uid);

  // drop anything left over in the receive buffer, then send
  while (Serial.available()) Serial.read();
  Serial.print("UID:");
  Serial.print(uid);
  Serial.print('\n');

  if (readReply(REPLY_TIMEOUT_MS)) {
    char *result, *l1, *l2;
    splitReply(result, l1, l2);
    handleResult(result, l1, l2);
  } else {
    handleResult("DENY", "Server offline", uid);
  }
}
