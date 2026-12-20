// =====================================================================
//  turing_ota.h  -  Receptor de programas por Bluetooth para TURIN-G (v2)
// ---------------------------------------------------------------------
//  Que cambia frente a la v1:
//   1. El receptor corre en su propia tarea (nucleo 0). Aunque el programa
//      del alumno se trabe (while infinito, delay largo), se puede cargar
//      otro programa.
//   2. Modo rescate: enciende la placa y, en los primeros 2 segundos,
//      presiona BOOT. El LED azul se queda fijo, el programa del alumno
//      no corre y la placa solo espera un programa nuevo.
//      OJO: presionar BOOT *antes* de encender mete al ESP32 a su modo USB
//      de fabrica; por eso es despues de encender.
//   3. Nombre Bluetooth unico: "TURIN-G-XXXX" (ultimos 4 de la serie).
//   4. Comandos reservados con '#': "#VER", "#ID", "#OTA <tamano> <md5>".
//      "#ID" responde el numero de serie: "ID TG-XXXXXXXXXXXX" (direccion
//      Bluetooth de fabrica del ESP32, unica por chip).
//      Todo lo demas (p. ej. '1'..'6' del control) llega al programa del
//      alumno por TuringBT.available() / TuringBT.read().
//
//  Uso en el programa del alumno:
//      #include "turing_ota.h"
//      void setup() { turingBegin("TURIN-G", "D"); ... }
//      void loop()  { if (TuringBT.available()) { char c = TuringBT.read(); ... } }
//  No declarar otro BluetoothSerial: usar TuringBT.
//
//  Placa: ESP32 Dev Module  -  Partition: Minimal SPIFFS (1.9MB APP with OTA)
// =====================================================================
#pragma once
#include <Arduino.h>
#include <BluetoothSerial.h>
#include <Update.h>
#include <esp_mac.h>

#ifndef TG_CHUNK
#define TG_CHUNK 512            // igual que en ota_bt_v2.py
#endif
#define TG_DATA_TIMEOUT_MS 10000
#define TG_LED_PIN   2
#define TG_BOOT_PIN  0
#define TG_RESCUE_WINDOW_MS 2000
#define TG_USER_QUEUE 256

namespace tg {
  BluetoothSerial bt;
  QueueHandle_t   userQ = nullptr;
  const char     *version = "?";
  volatile bool   otaActive = false;
  volatile bool   rescue = false;

  size_t   total = 0, received = 0, bufLen = 0;
  uint32_t lastData = 0;
  uint8_t  buf[TG_CHUNK];

  void reply(const String &s) { bt.print(s); bt.print('\n'); }

  // Numero de serie: direccion Bluetooth de fabrica, p. ej. "TG-20500DD34BBA"
  String serie() {
    uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_BT);
    char txt[16];
    snprintf(txt, sizeof(txt), "TG-%02X%02X%02X%02X%02X%02X",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    return String(txt);
  }

  void abortOta(const char *why) {
    Update.abort();
    otaActive = false;
    bufLen = 0;
    reply(String("ERR ") + why);
  }

  void handleCommand(String cmd) {
    cmd.trim();
    if (cmd == "ID") {
      reply("ID " + serie());
      return;
    }
    if (cmd == "VER") {
      reply(String("VER TURIN-G OTA-BT2 ") + version + (rescue ? " RESCATE" : ""));
      return;
    }
    if (cmd.startsWith("OTA ")) {
      int sp = cmd.indexOf(' ', 4);
      String sizeStr = (sp > 0) ? cmd.substring(4, sp) : cmd.substring(4);
      String md5     = (sp > 0) ? cmd.substring(sp + 1) : "";
      size_t size = (size_t)sizeStr.toInt();
      if (size == 0) { reply("ERR tamano"); return; }
      if (!Update.begin(size, U_FLASH)) { reply(String("ERR begin ") + Update.errorString()); return; }
      if (md5.length() == 32) Update.setMD5(md5.c_str());
      total = size; received = 0; bufLen = 0; lastData = millis();
      otaActive = true;
      reply("OK");
      return;
    }
    reply("ERR comando");
  }

  void otaStep() {
    size_t expected = min((size_t)TG_CHUNK, total - received);
    while (bt.available() && bufLen < expected) {
      buf[bufLen++] = (uint8_t)bt.read();
      lastData = millis();
    }
    if (bufLen == expected) {
      if (Update.write(buf, bufLen) != bufLen) { abortOta("escritura"); return; }
      received += bufLen;
      bufLen = 0;
      if (received >= total) {
        if (Update.end(true)) {
          reply("DONE");
          vTaskDelay(pdMS_TO_TICKS(800));
          ESP.restart();
        } else {
          otaActive = false;
          reply(String("ERR end ") + Update.errorString());
        }
      } else {
        reply("A");
      }
    }
    if (otaActive && millis() - lastData > TG_DATA_TIMEOUT_MS) abortOta("timeout");
  }

  void task(void *) {
    String line;
    bool inCmd = false;
    for (;;) {
      if (otaActive) {
        otaStep();
        if (!bt.available()) vTaskDelay(1);
        continue;
      }
      while (bt.available()) {
        int c = bt.read();
        if (c < 0) break;
        if (inCmd) {
          if (c == '\n') { handleCommand(line); line = ""; inCmd = false; }
          else if (c != '\r' && line.length() < 120) line += (char)c;
          if (otaActive) break;              // lo que sigue ya es binario
        } else if (c == '#') {
          inCmd = true; line = "";
        } else {
          uint8_t b = (uint8_t)c;
          xQueueSend(userQ, &b, 0);          // si el alumno no lee, se descarta
        }
      }
      vTaskDelay(pdMS_TO_TICKS(5));
    }
  }
}

// Bluetooth para el programa del alumno (solo ve lo que no es comando '#')
class TuringBTStream : public Stream {
 public:
  int available() override { return tg::userQ ? (int)uxQueueMessagesWaiting(tg::userQ) : 0; }
  int read() override {
    uint8_t c;
    return (tg::userQ && xQueueReceive(tg::userQ, &c, 0) == pdTRUE) ? c : -1;
  }
  int peek() override {
    uint8_t c;
    return (tg::userQ && xQueuePeek(tg::userQ, &c, 0) == pdTRUE) ? c : -1;
  }
  size_t write(uint8_t c) override { return tg::otaActive ? 1 : tg::bt.write(c); }
  size_t write(const uint8_t *b, size_t n) override { return tg::otaActive ? n : tg::bt.write(b, n); }
  void flush() {}
  // Compatibilidad con programas escritos para BluetoothSerial:
  // el servidor cambia "BluetoothSerial SerialBT;" por una referencia a TuringBT,
  // asi que SerialBT.begin("...") ya no hace nada (el Bluetooth lo abre turingBegin).
  template <typename... T> bool begin(T...) { return true; }
  void end() {}
  bool hasClient() { return tg::bt.hasClient(); }
  bool connected() { return tg::bt.hasClient(); }
  bool updating()  { return tg::otaActive; }
  String serie()   { return tg::serie(); }
};
TuringBTStream TuringBT;

// Llamar al inicio de setup(). Si se entra a modo rescate, no regresa.
void turingBegin(const char *btName, const char *version) {
  tg::version = version;
  Serial.begin(115200);
  Serial.println("TURIN-G numero de serie: " + tg::serie());
  tg::userQ = xQueueCreate(TG_USER_QUEUE, 1);
  // Nombre Bluetooth unico: "TURIN-G" + ultimos 4 de la serie, p. ej. "TURIN-G-660E"
  String nombre = String(btName);
  if (nombre == "TURIN-G") nombre += "-" + tg::serie().substring(11);
  tg::bt.begin(nombre);
  xTaskCreatePinnedToCore(tg::task, "turing_ota", 8192, nullptr, 2, nullptr, 0);

  // Ventana de rescate (2 s despues de encender): si presionan BOOT, rescate.
  // No se toca el GPIO 2 durante la ventana: es el conector C2 de TURIN-G y
  // podria tener un rele o LED del alumno.
  pinMode(TG_BOOT_PIN, INPUT_PULLUP);
  uint32_t t0 = millis();
  while (millis() - t0 < TG_RESCUE_WINDOW_MS) {
    if (digitalRead(TG_BOOT_PIN) == LOW) { tg::rescue = true; break; }
    delay(10);
  }

  if (tg::rescue) {
    // Modo rescate: el programa del alumno no corre; LED azul fijo y solo
    // espera un programa nuevo.
    pinMode(TG_LED_PIN, OUTPUT);
    digitalWrite(TG_LED_PIN, HIGH);
    for (;;) delay(1000);
  }
}
