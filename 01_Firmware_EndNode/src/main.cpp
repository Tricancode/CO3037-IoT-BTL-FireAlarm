#include "tinyml_fire_model.h"
#include <Adafruit_GFX.h>
#include <Adafruit_ILI9341.h>
#include <Arduino.h>
#include <ArduinoOTA.h>
#include <DHT.h>
#include <ESP32Servo.h>
#include <NimBLEDevice.h>
#include <SPI.h>
#include <WiFi.h>

#define BLE_DEVICE_NAME "YoloUNO_FireNode"
#define SERVICE_UUID "4fafc201-1fb5-459e-8fcc-c5c9c331914b"
#define CHAR_TELEMETRY_UUID "beb5483e-36e1-4688-b7f5-ea07361b26a8"
#define CHAR_COMMAND_UUID "1c95d5e3-d8f7-413a-bf3d-7a2e5d7be87e"

#ifndef FIRMWARE_VERSION
#define FIRMWARE_VERSION "1.0.1"
#endif
#define IS_OTA_BLINK_DEMO (strcmp(FIRMWARE_VERSION, "1.0.2") == 0)

namespace {
// OhStem Yolo UNO ESP32-S3 GPIO mapping (see the wiring table).
constexpr uint8_t TFT_CS = 21;    // D10
constexpr uint8_t TFT_DC = 7;     // D4
constexpr uint8_t TFT_RST = 8;    // D5
constexpr uint8_t TFT_MOSI = 38;  // D11
constexpr uint8_t TFT_SCK = 18;   // D9
constexpr uint8_t LED_PIN = 17;   // D8
constexpr uint8_t BUZZER_PIN = 6; // D3
constexpr uint8_t SERVO_PIN = 5;  // D2
constexpr int SERVO_OPEN_ANGLE = 0;
constexpr int SERVO_CLOSED_ANGLE = 180;
// UI/gateway angles are logical angles on a 0-90 degree door scale. The
// linkage currently moves about half as far as the servo shaft, so double
// manual commands to get the intended physical door travel.
constexpr int SERVO_COMMAND_SCALE = 2;
constexpr uint8_t MQ2_PIN = 1;   // A0
constexpr uint8_t FLAME_PIN = 9; // D6
constexpr uint8_t DHT_PIN = 10;  // D7
constexpr uint8_t DHT_TYPE = DHT11;
// Threshold is based on the ESP32 ADC reading (0-4095); adjust after checking
// Serial.
constexpr int MQ2_ALARM_THRESHOLD = 1800;
constexpr int MQ2_CLEAR_THRESHOLD =
    1650; // Hysteresis prevents rapid state changes.
constexpr float TEMP_ALARM_THRESHOLD_C = 34.0f;
constexpr float TEMP_CLEAR_THRESHOLD_C = 33.0f;
constexpr uint32_t SENSOR_SAMPLE_INTERVAL_MS = 100;
constexpr uint32_t SERIAL_REPORT_INTERVAL_MS = 500;
constexpr uint32_t DHT_SAMPLE_INTERVAL_MS = 2000;

Adafruit_ILI9341 tft(TFT_CS, TFT_DC, TFT_RST);
Servo doorServo;
DHT dht(DHT_PIN, DHT_TYPE);
bool showingSafe = true;
bool mq2AlarmActive = false;
bool temperatureAlarmActive = false;
bool masterAlarmOverride = false;
float temperatureC = NAN;
float humidityPercent = NAN;
uint32_t lastSensorSample = 0;
uint32_t lastSerialReport = 0;
uint32_t lastDhtRead = 0;

bool sensorAlarmActive() {
  return mq2AlarmActive || temperatureAlarmActive ||
         digitalRead(FLAME_PIN) == LOW;
}

void applyActuatorOutputs(bool alarmActive) {
  const bool forceAlarm = alarmActive || masterAlarmOverride;
  if (forceAlarm) {
    digitalWrite(LED_PIN, HIGH);
    tone(BUZZER_PIN, 500);
  } else {
    noTone(BUZZER_PIN);
    if (IS_OTA_BLINK_DEMO) {
      digitalWrite(LED_PIN, (millis() / 500) % 2 ? HIGH : LOW);
    } else {
      digitalWrite(LED_PIN, LOW);
    }
  }
  doorServo.write(forceAlarm ? SERVO_CLOSED_ANGLE : SERVO_OPEN_ANGLE);
}

void drawSensorReading(bool safe, int mq2Value, bool flameDetected,
                       float temperature, float humidity, float aiRisk = 0.0f) {
  const uint16_t background = safe ? ILI9341_DARKGREEN : ILI9341_RED;
  tft.fillRect(0, 140, tft.width(), 100, background);
  tft.setTextColor(ILI9341_WHITE);
  tft.setTextSize(2);
  tft.setCursor(24, 145);
  tft.printf("MQ-2: %d/4095", mq2Value);
  tft.setCursor(24, 168);
  tft.printf("LUA: %s", flameDetected ? "PHAT HIEN" : "KHONG");
  tft.setCursor(24, 191);
  if (isnan(temperature) || isnan(humidity)) {
    tft.print("T:--.-C RH:--%");
  } else {
    tft.printf("T:%.1fC RH:%.0f%%", temperature, humidity);
  }
  tft.setCursor(24, 214);
  tft.printf("AI:%.0f%% | v%s%s", aiRisk * 100.0f, FIRMWARE_VERSION,
             IS_OTA_BLINK_DEMO ? " (OTA)" : "");
}

void showStatus(bool safe, int mq2Value, bool flameDetected, float temperature,
                float humidity, float aiRisk = 0.0f) {
  const bool displaySafe = safe && !masterAlarmOverride;
  const uint16_t background = displaySafe ? ILI9341_DARKGREEN : ILI9341_RED;

  tft.fillScreen(background);
  tft.setTextWrap(false);

  // WiFi status banner at top of LCD
  tft.setTextSize(1);
  tft.setCursor(10, 8);
  if (WiFi.status() == WL_CONNECTED) {
    tft.setTextColor(ILI9341_GREENYELLOW);
    tft.printf("WiFi: %s | IP: %s", WIFI_SSID,
               WiFi.localIP().toString().c_str());
  } else {
    tft.setTextColor(ILI9341_ORANGE);
    tft.printf("WiFi: Connecting to '%s'...", WIFI_SSID);
  }

  tft.setTextColor(ILI9341_WHITE);
  const char *title = displaySafe ? "HE THONG AN TOAN" : "CANH BAO CHAY!";
  tft.setTextSize(displaySafe ? 2 : 3);
  int16_t x1, y1;
  uint16_t textWidth, textHeight;
  tft.getTextBounds(title, 0, 0, &x1, &y1, &textWidth, &textHeight);
  tft.setCursor((tft.width() - textWidth) / 2 - x1, displaySafe ? 55 : 75);
  tft.print(title);

  drawSensorReading(displaySafe, mq2Value, flameDetected, temperature, humidity,
                    aiRisk);
  applyActuatorOutputs(!safe);

  Serial.println(safe ? F("[AN TOAN] Servo mo cua")
                      : F("[CANH BAO CHAY] Servo dong cua"));
}

char cmdBuffer[128];
size_t cmdIndex = 0;
uint32_t manualOverrideUntil = 0;

NimBLEServer *pBleServer = nullptr;
NimBLECharacteristic *pTelemetryCharacteristic = nullptr;
NimBLECharacteristic *pCommandCharacteristic = nullptr;
bool bleClientConnected = false;
bool oldBleClientConnected = false;
uint32_t lastBleReport = 0;
constexpr uint32_t BLE_REPORT_INTERVAL_MS = 250;

void handleCommand(const char *cmd) {
  manualOverrideUntil = millis() + 5000;

  const char *pOverride = strstr(cmd, "alarm_override");
  if (pOverride) {
    const char *colon = strchr(pOverride, ':');
    if (colon) {
      masterAlarmOverride = atoi(colon + 1) == 1 || strstr(colon, "true");
      const int mq2Value = analogRead(MQ2_PIN);
      const bool flameDetected = digitalRead(FLAME_PIN) == LOW;
      showingSafe = !sensorAlarmActive();
      showStatus(showingSafe, mq2Value, flameDetected, temperatureC,
                 humidityPercent);
      Serial.println(masterAlarmOverride
                         ? F("[ACK] Master override ON: all actuators forced")
                         : F("[ACK] Master override OFF: automatic mode"));
    }
  }

  // 1. Servo command (handles {"servo": 90} or {"method": "setServo", "params":
  // 90})
  const char *pServo = strstr(cmd, "servo");
  if (!pServo)
    pServo = strstr(cmd, "Servo");
  if (pServo) {
    const char *colon = strchr(pServo, ':');
    if (colon) {
      const int logicalAngle = atoi(colon + 1);
      if (logicalAngle >= 0 && logicalAngle <= 180) {
        const int physicalAngle =
            min(logicalAngle * SERVO_COMMAND_SCALE, SERVO_CLOSED_ANGLE);
        doorServo.write(physicalAngle);
        Serial.printf("[ACK] Servo requested %d deg; physical target %d deg\n",
                      logicalAngle, physicalAngle);
      }
    }
  }

  // 2. Buzzer command (handles {"buzzer": 1} or {"method": "setBuzzer",
  // "params": 1})
  const char *pBuzzer = strstr(cmd, "buzzer");
  if (!pBuzzer)
    pBuzzer = strstr(cmd, "Buzzer");
  if (pBuzzer) {
    const char *colon = strchr(pBuzzer, ':');
    if (colon) {
      int bVal = atoi(colon + 1);
      if (bVal == 1 || strstr(colon, "true")) {
        tone(BUZZER_PIN, 500);
        Serial.println(F("[ACK] Buzzer ACTIVATED"));
      } else {
        noTone(BUZZER_PIN);
        Serial.println(F("[ACK] Buzzer SILENCED"));
      }
    }
  }

  // 3. LED command (handles {"led": 1} or {"method": "setLed", "params": 1})
  const char *pLed = strstr(cmd, "led");
  if (!pLed)
    pLed = strstr(cmd, "Led");
  if (pLed) {
    const char *colon = strchr(pLed, ':');
    if (colon) {
      int lVal = atoi(colon + 1);
      if (lVal == 1 || strstr(colon, "true")) {
        digitalWrite(LED_PIN, HIGH);
        Serial.println(F("[ACK] LED ACTIVATED"));
      } else {
        digitalWrite(LED_PIN, LOW);
        Serial.println(F("[ACK] LED TURNED OFF"));
      }
    }
  }

  if (masterAlarmOverride) {
    applyActuatorOutputs(true);
  }
}

void processSerialCommands() {
  while (Serial.available() > 0) {
    char c = static_cast<char>(Serial.read());
    if (c == '\n' || c == '\r') {
      if (cmdIndex > 0) {
        cmdBuffer[cmdIndex] = '\0';
        handleCommand(cmdBuffer);
        cmdIndex = 0;
      }
    } else if (cmdIndex < sizeof(cmdBuffer) - 1) {
      cmdBuffer[cmdIndex++] = c;
    }
  }
}

class BleServerCallbacks : public NimBLEServerCallbacks {
  void onConnect(NimBLEServer *pServer, NimBLEConnInfo &connInfo) override {
    bleClientConnected = true;
    Serial.println(F("[BLE] Client connected"));
  }
  void onDisconnect(NimBLEServer *pServer, NimBLEConnInfo &connInfo,
                    int reason) override {
    bleClientConnected = false;
    Serial.println(F("[BLE] Client disconnected. Restarting advertising..."));
    NimBLEDevice::startAdvertising();
  }
};

class BleCommandCallbacks : public NimBLECharacteristicCallbacks {
  void onWrite(NimBLECharacteristic *pCharacteristic,
               NimBLEConnInfo &connInfo) override {
    std::string rxValue = pCharacteristic->getValue();
    if (rxValue.length() > 0) {
      Serial.printf("[BLE RX Command] %s\n", rxValue.c_str());
      handleCommand(rxValue.c_str());
    }
  }
};

void initBle() {
  NimBLEDevice::init(BLE_DEVICE_NAME);
  NimBLEDevice::setMTU(256);
  pBleServer = NimBLEDevice::createServer();
  pBleServer->setCallbacks(new BleServerCallbacks());

  NimBLEService *pService = pBleServer->createService(SERVICE_UUID);

  pTelemetryCharacteristic = pService->createCharacteristic(
      CHAR_TELEMETRY_UUID, NIMBLE_PROPERTY::READ | NIMBLE_PROPERTY::NOTIFY);

  pCommandCharacteristic = pService->createCharacteristic(
      CHAR_COMMAND_UUID, NIMBLE_PROPERTY::WRITE | NIMBLE_PROPERTY::WRITE_NR);
  pCommandCharacteristic->setCallbacks(new BleCommandCallbacks());

  pService->start();

  NimBLEAdvertising *pAdvertising = NimBLEDevice::getAdvertising();
  pAdvertising->addServiceUUID(SERVICE_UUID);
  pAdvertising->start();
  Serial.println(
      F("[BLE] Server initialized and advertising as: YoloUNO_FireNode"));
}

#ifndef WIFI_SSID
#define WIFI_SSID "Pham Trung"
#endif

#ifndef WIFI_PASS
#define WIFI_PASS "14052006"
#endif

bool otaUpdating = false;
bool wifiWasConnected = false;

void initWiFiAndOTA() {
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.printf("[WiFi] Connecting to AP: %s\n", WIFI_SSID);

  ArduinoOTA.setHostname("YoloUNO_FireNode");

  ArduinoOTA.onStart([]() {
    otaUpdating = true;
    String type =
        (ArduinoOTA.getCommand() == U_FLASH) ? "sketch" : "filesystem";
    Serial.printf("[OTA] Starting OTA update: %s\n", type.c_str());

    // Stop BLE advertising to avoid radio/RAM contention
    if (NimBLEDevice::getAdvertising()) {
      NimBLEDevice::getAdvertising()->stop();
      Serial.println(F("[OTA] Stopped BLE advertising for clean flash"));
    }
    if (pBleServer && bleClientConnected) {
      bleClientConnected = false;
      Serial.println(F("[OTA] Disconnected BLE client"));
    }

    tft.fillScreen(ILI9341_NAVY);
    tft.setTextColor(ILI9341_YELLOW);
    tft.setTextSize(2);
    tft.setCursor(20, 100);
    tft.print("UPDATING FIRMWARE...");
  });

  ArduinoOTA.onEnd([]() {
    otaUpdating = false;
    Serial.println(F("\n[OTA] Firmware update SUCCESS. Rebooting..."));
    tft.fillScreen(ILI9341_DARKGREEN);
    tft.setTextColor(ILI9341_WHITE);
    tft.setTextSize(2);
    tft.setCursor(30, 100);
    tft.print("OTA SUCCESS! REBOOT");
  });

  ArduinoOTA.onProgress([](unsigned int progress, unsigned int total) {
    static unsigned int lastPercent = 0;
    unsigned int percent = (total > 0) ? (progress * 100U / total) : 0U;
    if (percent != lastPercent) {
      lastPercent = percent;
      Serial.printf("[OTA] Progress: %u%%\r", percent);
    }
  });

  ArduinoOTA.onError([](ota_error_t error) {
    otaUpdating = false;
    Serial.printf("[OTA] Error[%u]: ", error);
    if (error == OTA_AUTH_ERROR)
      Serial.println(F("Auth Failed"));
    else if (error == OTA_BEGIN_ERROR)
      Serial.println(F("Begin Failed"));
    else if (error == OTA_CONNECT_ERROR)
      Serial.println(F("Connect Failed"));
    else if (error == OTA_RECEIVE_ERROR)
      Serial.println(F("Receive Failed"));
    else if (error == OTA_END_ERROR)
      Serial.println(F("End Failed"));

    if (NimBLEDevice::getAdvertising()) {
      NimBLEDevice::getAdvertising()->start();
      Serial.println(F("[OTA] Resumed BLE advertising after OTA error"));
    }
  });

  ArduinoOTA.begin();
  Serial.println(F("[OTA] ArduinoOTA service initialized"));
}
} // namespace

void setup() {
  Serial.begin(115200);
  pinMode(LED_PIN, OUTPUT);
  pinMode(BUZZER_PIN, OUTPUT);
  pinMode(MQ2_PIN, INPUT);
  pinMode(FLAME_PIN, INPUT_PULLUP);
  digitalWrite(LED_PIN, LOW);
  digitalWrite(BUZZER_PIN, LOW);
  analogReadResolution(12);
  dht.begin();
  lastDhtRead = millis();
  doorServo.attach(SERVO_PIN, 1000, 2000);
  doorServo.write(0);

  // SPI pins are explicitly routed for Yolo UNO: SCK=GPIO18, MOSI=GPIO38.
  SPI.begin(TFT_SCK, -1, TFT_MOSI, TFT_CS);
  tft.begin();
  tft.setRotation(1); // Landscape, 320x240.

  const int initialMq2Value = analogRead(MQ2_PIN);
  const bool initialFlameDetected = digitalRead(FLAME_PIN) == LOW;
  mq2AlarmActive = initialMq2Value >= MQ2_ALARM_THRESHOLD;
  showingSafe =
      !mq2AlarmActive && !initialFlameDetected && !temperatureAlarmActive;
  showStatus(showingSafe, initialMq2Value, initialFlameDetected, temperatureC,
             humidityPercent);

  initBle();
  initWiFiAndOTA();
}

void loop() {
  ArduinoOTA.handle();

  if (otaUpdating) {
    return;
  }

  if (WiFi.status() == WL_CONNECTED && !wifiWasConnected) {
    wifiWasConnected = true;
    Serial.printf("[WiFi] Connected! IP Address: %s\n",
                  WiFi.localIP().toString().c_str());
    tft.fillRect(0, 0, tft.width(), 20,
                 (showingSafe && !masterAlarmOverride) ? ILI9341_DARKGREEN
                                                       : ILI9341_RED);
    tft.setTextSize(1);
    tft.setTextColor(ILI9341_GREENYELLOW);
    tft.setCursor(10, 8);
    tft.printf("WiFi: %s | IP: %s", WIFI_SSID,
               WiFi.localIP().toString().c_str());
  } else if (WiFi.status() != WL_CONNECTED && wifiWasConnected) {
    wifiWasConnected = false;
    Serial.println(F("[WiFi] Disconnected from AP"));
    tft.fillRect(0, 0, tft.width(), 20,
                 (showingSafe && !masterAlarmOverride) ? ILI9341_DARKGREEN
                                                       : ILI9341_RED);
    tft.setTextSize(1);
    tft.setTextColor(ILI9341_ORANGE);
    tft.setCursor(10, 8);
    tft.printf("WiFi: Connecting to '%s'...", WIFI_SSID);
  }

  processSerialCommands();

  // In v1.0.2 OTA demo build: periodically blink LED in safe state to show
  // visual difference
  if (IS_OTA_BLINK_DEMO && showingSafe && !masterAlarmOverride) {
    digitalWrite(LED_PIN, (millis() / 500) % 2 ? HIGH : LOW);
  }

  // Dual-safety advertising restart on disconnect
  if (!bleClientConnected && oldBleClientConnected) {
    delay(200);
    NimBLEDevice::startAdvertising();
    Serial.println(F("[BLE] Advertising restarted"));
    oldBleClientConnected = bleClientConnected;
  }
  if (bleClientConnected && !oldBleClientConnected) {
    oldBleClientConnected = bleClientConnected;
  }

  const uint32_t now = millis();
  if (static_cast<uint32_t>(now - lastDhtRead) >= DHT_SAMPLE_INTERVAL_MS) {
    lastDhtRead = now;
    temperatureC = dht.readTemperature();
    humidityPercent = dht.readHumidity();
    if (isnan(temperatureC) || isnan(humidityPercent)) {
      Serial.println(F("DHT11 read failed; check wiring on GPIO10 (D7)."));
    } else if (!temperatureAlarmActive &&
               temperatureC >= TEMP_ALARM_THRESHOLD_C) {
      temperatureAlarmActive = true;
    } else if (temperatureAlarmActive &&
               temperatureC <= TEMP_CLEAR_THRESHOLD_C) {
      temperatureAlarmActive = false;
    }
  }

  if (static_cast<uint32_t>(now - lastSensorSample) >=
      SENSOR_SAMPLE_INTERVAL_MS) {
    lastSensorSample = now;
    const int mq2Value = analogRead(MQ2_PIN);
    const bool flameDetected = digitalRead(FLAME_PIN) == LOW;
    if (!mq2AlarmActive && mq2Value >= MQ2_ALARM_THRESHOLD) {
      mq2AlarmActive = true;
    } else if (mq2AlarmActive && mq2Value <= MQ2_CLEAR_THRESHOLD) {
      mq2AlarmActive = false;
    }
    const bool nextSafe =
        !mq2AlarmActive && !flameDetected && !temperatureAlarmActive;

    const float curTemp = isnan(temperatureC) ? 28.0f : temperatureC;
    const float curHum = isnan(humidityPercent) ? 65.0f : humidityPercent;
    const float aiRisk =
        tinyml_predict_fire_risk(static_cast<float>(mq2Value), curTemp,
                                 flameDetected ? 1.0f : 0.0f, curHum);

    if (nextSafe != showingSafe) {
      if (!nextSafe) {
        manualOverrideUntil =
            0; // Real danger overrides any manual remote state
      }
      if (!nextSafe || now >= manualOverrideUntil) {
        showingSafe = nextSafe;
        showStatus(showingSafe, mq2Value, flameDetected, temperatureC,
                   humidityPercent, aiRisk);
      }
    } else if (static_cast<uint32_t>(now - lastSerialReport) >=
               SERIAL_REPORT_INTERVAL_MS) {
      drawSensorReading(showingSafe, mq2Value, flameDetected, temperatureC,
                        humidityPercent, aiRisk);
    }

    if (static_cast<uint32_t>(now - lastSerialReport) >=
        SERIAL_REPORT_INTERVAL_MS) {
      lastSerialReport = now;
      Serial.printf("MQ-2 ADC: %d | Lua: %s | Nhiet do: %.1f C | Do am: %.0f%% "
                    "| AI Risk: %.1f%% | Trang thai: %s | FW: v%s%s\n",
                    mq2Value, flameDetected ? "PHAT HIEN" : "KHONG",
                    temperatureC, humidityPercent, aiRisk * 100.0f,
                    showingSafe ? "AN TOAN" : "CANH BAO", FIRMWARE_VERSION,
                    IS_OTA_BLINK_DEMO ? " (OTA_BLINK)" : "");
    }

    if (bleClientConnected && pTelemetryCharacteristic &&
        static_cast<uint32_t>(now - lastBleReport) >= BLE_REPORT_INTERVAL_MS) {
      lastBleReport = now;
      char bleJson[220];
      snprintf(bleJson, sizeof(bleJson),
               "{\"smoke\":%d,\"flame\":%d,\"temp\":%.1f,\"humi\":%.0f,"
               "\"tinyml_risk\":%.1f,\"status\":\"%s\",\"fw_version\":\"%s\","
               "\"ip\":\"%s\"}",
               mq2Value, flameDetected ? 1 : 0, curTemp, curHum,
               aiRisk * 100.0f, showingSafe ? "SAFE" : "FIRE", FIRMWARE_VERSION,
               WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString().c_str()
                                             : "none");
      pTelemetryCharacteristic->setValue(bleJson);
      pTelemetryCharacteristic->notify();
    }
  }
}
