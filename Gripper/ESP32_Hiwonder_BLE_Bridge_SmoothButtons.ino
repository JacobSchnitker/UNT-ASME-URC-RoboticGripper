/*
  ESP32_Hiwonder_BLE_Bridge_Smooth.ino

  Upload procedure:
  1. Disconnect ESP32 TX2/RX2 from the Hiwonder controller
  2. Upload this sketch
  3. Reconnect:
       ESP32 TX2 (GPIO17) -> Hiwonder RX
       ESP32 RX2 (GPIO16) -> Hiwonder TX
       ESP32 GND          -> Hiwonder GND
  4. Power the Hiwonder controller
  5. Press EN on the ESP32

  BLE device name:
    ESP32_Servo_BLE

  Command summary:
    PING
    STATUS
    HOME
    STOP
    SET  <slot> <deg> <ms>
    SET2 <slot1> <deg1> <slot2> <deg2> <ms>
    JOG  <slot> <deg> <ms>                      (silent single jog)
    JOG2 <slot1> <deg1> <slot2> <deg2> <ms>    (silent pair jog)
    SPEED <slot> <ms>
    ID    <slot> <servoId>
    ENABLE <slot> <0|1>
*/

#include <Arduino.h>
#include <BLEDevice.h>
#include <BLEServer.h>
#include <BLEUtils.h>
#include <BLE2902.h>
#include <LobotServoController.h>

// ---------------- BLE UART UUIDs ----------------
#define SERVICE_UUID  "6E400001-B5A3-F393-E0A9-E50E24DCCA9E"
#define RX_CHAR_UUID  "6E400002-B5A3-F393-E0A9-E50E24DCCA9E"
#define TX_CHAR_UUID  "6E400003-B5A3-F393-E0A9-E50E24DCCA9E"

// ---------------- Hiwonder controller UART ----------------
static const int CONTROLLER_RX_PIN = 16;
static const int CONTROLLER_TX_PIN = 17;
static const uint32_t CONTROLLER_BAUD = 9600;

HardwareSerial ControllerSerial(2);
LobotServoController servoController(ControllerSerial);

// ---------------- Motor slots ----------------
struct MotorState {
  uint8_t  slot;
  uint8_t  servoId;
  float    commandedDeg;
  uint16_t commandedPos;
  uint16_t moveMs;
  float    feedbackDeg;
  int      tempC;
  int      voltageMv;
  bool     enabled;
  const char* source;
};

MotorState motors[3] = {
  {1, 1, 120.0f, 500, 300, -1.0f, -1, -1, true, "EST"},
  {2, 2, 120.0f, 500, 300, -1.0f, -1, -1, true, "EST"},
  {3, 3, 120.0f, 500, 300, -1.0f, -1, -1, true, "EST"}
};

// ---------------- BLE state ----------------
BLECharacteristic* txCharacteristic = nullptr;
bool bleClientConnected = false;

// ---------------- input buffers ----------------
String bleRxBuffer;
String usbRxBuffer;

// ---------------- telemetry timing ----------------
unsigned long lastTelemetryMs = 0;
const unsigned long TELEMETRY_INTERVAL_MS = 1000;

// ================================================================
// Helpers
// ================================================================

static uint16_t angleToPos(float deg) {
  if (deg < 0.0f) deg = 0.0f;
  if (deg > 240.0f) deg = 240.0f;
  return (uint16_t)roundf((deg / 240.0f) * 1000.0f);
}

static MotorState* getMotorBySlot(int slot) {
  for (auto& m : motors) {
    if (m.slot == slot) return &m;
  }
  return nullptr;
}

void sendLine(const String& msg) {
  Serial.println(msg);
  if (bleClientConnected && txCharacteristic != nullptr) {
    txCharacteristic->setValue(msg.c_str());
    txCharacteristic->notify();
  }
}

// ================================================================
// Status / help
// ================================================================

void printHelp() {
  sendLine("HELP Commands:");
  sendLine("HELP  PING");
  sendLine("HELP  STATUS");
  sendLine("HELP  HOME");
  sendLine("HELP  STOP");
  sendLine("HELP  SET  <slot> <deg> <ms>");
  sendLine("HELP  SET2 <s1> <d1> <s2> <d2> <ms>");
  sendLine("HELP  JOG  <slot> <deg> <ms>");
  sendLine("HELP  JOG2 <s1> <d1> <s2> <d2> <ms>");
  sendLine("HELP  SPEED <slot> <ms>");
  sendLine("HELP  ID    <slot> <servoId>");
  sendLine("HELP  ENABLE <slot> <0|1>");
}

void sendStatusOne(const MotorState& m) {
  char buf[180];
  snprintf(
    buf, sizeof(buf),
    "TEL slot=%u id=%u cmdDeg=%.1f cmdPos=%u moveMs=%u "
    "fbDeg=%.1f tempC=%d voltMv=%d src=%s en=%u",
    m.slot, m.servoId, m.commandedDeg, m.commandedPos, m.moveMs,
    m.feedbackDeg, m.tempC, m.voltageMv, m.source, m.enabled ? 1 : 0
  );
  sendLine(String(buf));
}

void sendAllStatus() {
  for (const auto& m : motors) {
    sendStatusOne(m);
  }
}

// ================================================================
// Motion primitives
// ================================================================

void moveMotor(MotorState& m, float deg, uint16_t ms) {
  if (!m.enabled) {
    sendLine("ERR motor disabled");
    return;
  }

  uint16_t pos = angleToPos(deg);
  servoController.moveServo(m.servoId, pos, ms);

  m.commandedDeg = deg;
  m.commandedPos = pos;
  m.moveMs = ms;
  m.feedbackDeg = deg;
  m.tempC = -1;
  m.voltageMv = -1;
  m.source = "EST";

  char buf[96];
  snprintf(buf, sizeof(buf),
    "ACK moved slot=%u id=%u deg=%.1f ms=%u",
    m.slot, m.servoId, deg, ms);
  sendLine(String(buf));
}

void jogMotor(MotorState& m, float deg, uint16_t ms) {
  if (!m.enabled) return;

  uint16_t pos = angleToPos(deg);
  servoController.moveServo(m.servoId, pos, ms);

  m.commandedDeg = deg;
  m.commandedPos = pos;
  m.moveMs = ms;
  m.feedbackDeg = deg;
  m.tempC = -1;
  m.voltageMv = -1;
  m.source = "EST";

  Serial.printf("JOG slot=%u deg=%.1f ms=%u\n", m.slot, deg, ms);
}

void moveTwoMotors(MotorState& a, float degA,
                   MotorState& b, float degB,
                   uint16_t ms) {
  if (!a.enabled || !b.enabled) {
    sendLine("ERR one or both motors disabled");
    return;
  }

  uint16_t posA = angleToPos(degA);
  uint16_t posB = angleToPos(degB);

  servoController.moveServo(a.servoId, posA, ms);
  servoController.moveServo(b.servoId, posB, ms);

  a.commandedDeg = degA; a.commandedPos = posA;
  a.moveMs = ms;         a.feedbackDeg = degA;
  a.tempC = -1;          a.voltageMv = -1;
  a.source = "EST";

  b.commandedDeg = degB; b.commandedPos = posB;
  b.moveMs = ms;         b.feedbackDeg = degB;
  b.tempC = -1;          b.voltageMv = -1;
  b.source = "EST";

  char buf[140];
  snprintf(buf, sizeof(buf),
    "ACK moved pair slotA=%u degA=%.1f slotB=%u degB=%.1f ms=%u",
    a.slot, degA, b.slot, degB, ms);
  sendLine(String(buf));
}

void jogTwoMotors(MotorState& a, float degA,
                  MotorState& b, float degB,
                  uint16_t ms) {
  if (!a.enabled || !b.enabled) return;

  uint16_t posA = angleToPos(degA);
  uint16_t posB = angleToPos(degB);

  servoController.moveServo(a.servoId, posA, ms);
  servoController.moveServo(b.servoId, posB, ms);

  a.commandedDeg = degA; a.commandedPos = posA;
  a.moveMs = ms;         a.feedbackDeg = degA;
  a.tempC = -1;          a.voltageMv = -1;
  a.source = "EST";

  b.commandedDeg = degB; b.commandedPos = posB;
  b.moveMs = ms;         b.feedbackDeg = degB;
  b.tempC = -1;          b.voltageMv = -1;
  b.source = "EST";

  Serial.printf("JOG2 slotA=%u degA=%.1f slotB=%u degB=%.1f ms=%u\n",
                a.slot, degA, b.slot, degB, ms);
}

void homeAll() {
  for (auto& m : motors) {
    moveMotor(m, 120.0f, m.moveMs);
    delay(10);
  }
  sendLine("ACK homed all");
}

void stopAll() {
  servoController.setServoUnload(
    3,
    (uint16_t)motors[0].servoId,
    (uint16_t)motors[1].servoId,
    (uint16_t)motors[2].servoId
  );
  sendLine("ACK stop/unload sent");
}

// ================================================================
// Command parser
// ================================================================

void handleCommand(const String& rawCmd) {
  String cmd = rawCmd;
  cmd.trim();
  if (cmd.length() == 0) return;

  if (cmd.equalsIgnoreCase("PING"))   { sendLine("PONG"); return; }
  if (cmd.equalsIgnoreCase("HELP"))   { printHelp(); return; }
  if (cmd.equalsIgnoreCase("STATUS")) { sendAllStatus(); return; }
  if (cmd.equalsIgnoreCase("HOME"))   { homeAll(); return; }
  if (cmd.equalsIgnoreCase("STOP"))   { stopAll(); return; }

  int slot, slotA, slotB, moveMs2, valueA;
  float deg, degA, degB;

  // ---- JOG2 <slot1> <deg1> <slot2> <deg2> <ms> ----
  if (sscanf(cmd.c_str(), "JOG2 %d %f %d %f %d",
             &slotA, &degA, &slotB, &degB, &moveMs2) == 5) {
    MotorState* mA = getMotorBySlot(slotA);
    MotorState* mB = getMotorBySlot(slotB);
    if (!mA || !mB) return;
    if (slotA == slotB) return;
    if (moveMs2 <= 0) moveMs2 = 100;
    jogTwoMotors(*mA, degA, *mB, degB, (uint16_t)moveMs2);
    return;
  }

  // ---- JOG <slot> <deg> <ms> ----
  if (sscanf(cmd.c_str(), "JOG %d %f %d", &slot, &deg, &moveMs2) == 3) {
    MotorState* m = getMotorBySlot(slot);
    if (!m) return;
    if (moveMs2 <= 0) moveMs2 = 100;
    jogMotor(*m, deg, (uint16_t)moveMs2);
    return;
  }

  // ---- SET2 <slot1> <deg1> <slot2> <deg2> <ms> ----
  if (sscanf(cmd.c_str(), "SET2 %d %f %d %f %d",
             &slotA, &degA, &slotB, &degB, &moveMs2) == 5) {
    MotorState* mA = getMotorBySlot(slotA);
    MotorState* mB = getMotorBySlot(slotB);
    if (!mA || !mB)     { sendLine("ERR invalid slot in SET2"); return; }
    if (slotA == slotB) { sendLine("ERR SET2 requires two different slots"); return; }
    if (moveMs2 <= 0)   { sendLine("ERR move ms must be > 0"); return; }
    moveTwoMotors(*mA, degA, *mB, degB, (uint16_t)moveMs2);
    return;
  }

  // ---- SET <slot> <deg> <ms> ----
  if (sscanf(cmd.c_str(), "SET %d %f %d", &slot, &deg, &moveMs2) == 3) {
    MotorState* m = getMotorBySlot(slot);
    if (!m)           { sendLine("ERR invalid slot"); return; }
    if (moveMs2 <= 0) { sendLine("ERR move ms must be > 0"); return; }
    moveMotor(*m, deg, (uint16_t)moveMs2);
    return;
  }

  // ---- SPEED <slot> <ms> ----
  if (sscanf(cmd.c_str(), "SPEED %d %d", &slot, &valueA) == 2) {
    MotorState* m = getMotorBySlot(slot);
    if (!m)          { sendLine("ERR invalid slot"); return; }
    if (valueA <= 0) { sendLine("ERR speed ms must be > 0"); return; }
    m->moveMs = (uint16_t)valueA;
    sendLine("ACK speed updated");
    return;
  }

  // ---- ID <slot> <servoId> ----
  if (sscanf(cmd.c_str(), "ID %d %d", &slot, &valueA) == 2) {
    MotorState* m = getMotorBySlot(slot);
    if (!m)                      { sendLine("ERR invalid slot"); return; }
    if (valueA < 0 || valueA > 31) { sendLine("ERR servo ID must be 0..31"); return; }
    m->servoId = (uint8_t)valueA;
    sendLine("ACK servo ID updated");
    return;
  }

  // ---- ENABLE <slot> <0|1> ----
  if (sscanf(cmd.c_str(), "ENABLE %d %d", &slot, &valueA) == 2) {
    MotorState* m = getMotorBySlot(slot);
    if (!m) { sendLine("ERR invalid slot"); return; }
    m->enabled = (valueA != 0);
    sendLine("ACK enabled updated");
    return;
  }

  sendLine("ERR unknown command");
}

// ================================================================
// BLE callbacks
// ================================================================

class ServerCallbacks : public BLEServerCallbacks {
  void onConnect(BLEServer* pServer) override {
    bleClientConnected = true;
    Serial.println("BLE client connected");
  }

  void onDisconnect(BLEServer* pServer) override {
    bleClientConnected = false;
    Serial.println("BLE client disconnected");
    BLEDevice::startAdvertising();
  }
};

class RxCallbacks : public BLECharacteristicCallbacks {
  void onWrite(BLECharacteristic* pCharacteristic) override {
    String incoming = pCharacteristic->getValue().c_str();

    for (size_t i = 0; i < incoming.length(); ++i) {
      char c = incoming[i];
      if (c == '\n' || c == '\r') {
        if (bleRxBuffer.length() > 0) {
          handleCommand(bleRxBuffer);
          bleRxBuffer = "";
        }
      } else {
        bleRxBuffer += c;
      }
    }

    if (incoming.indexOf('\n') == -1 &&
        incoming.indexOf('\r') == -1 &&
        bleRxBuffer.length() > 0) {
      handleCommand(bleRxBuffer);
      bleRxBuffer = "";
    }
  }
};

// ================================================================
// setup / loop
// ================================================================

void setup() {
  Serial.begin(115200);
  delay(600);

  ControllerSerial.begin(CONTROLLER_BAUD, SERIAL_8N1,
                         CONTROLLER_RX_PIN, CONTROLLER_TX_PIN);
  delay(200);

  BLEDevice::init("ESP32_Servo_BLE");
  BLEServer* server = BLEDevice::createServer();
  server->setCallbacks(new ServerCallbacks());

  BLEService* service = server->createService(SERVICE_UUID);

  txCharacteristic = service->createCharacteristic(
    TX_CHAR_UUID, BLECharacteristic::PROPERTY_NOTIFY);
  txCharacteristic->addDescriptor(new BLE2902());

  BLECharacteristic* rxCharacteristic = service->createCharacteristic(
    RX_CHAR_UUID,
    BLECharacteristic::PROPERTY_WRITE | BLECharacteristic::PROPERTY_WRITE_NR);
  rxCharacteristic->setCallbacks(new RxCallbacks());

  service->start();

  BLEAdvertising* advertising = BLEDevice::getAdvertising();
  advertising->addServiceUUID(SERVICE_UUID);
  advertising->start();

  sendLine("READY ESP32_Servo_BLE");
  printHelp();
  sendAllStatus();
}

void loop() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n' || c == '\r') {
      if (usbRxBuffer.length() > 0) {
        handleCommand(usbRxBuffer);
        usbRxBuffer = "";
      }
    } else {
      usbRxBuffer += c;
    }
  }

  unsigned long now = millis();
  if (now - lastTelemetryMs >= TELEMETRY_INTERVAL_MS) {
    lastTelemetryMs = now;
    sendAllStatus();
  }

  delay(10);
}