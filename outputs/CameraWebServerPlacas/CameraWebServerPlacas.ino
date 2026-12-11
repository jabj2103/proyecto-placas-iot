#include <Arduino.h>
#include "esp_camera.h"
#include <WiFi.h>

// ===========================
// Select camera model in board_config.h
// ===========================
#include "board_config.h"

// Copia config_ejemplo.h como config_local.h y completa los datos de tu red.
#if __has_include("config_local.h")
#include "config_local.h"
#else
#include "config_ejemplo.h"
#endif

const char *ssid_primario = PLACAS_WIFI_SSID_PRIMARY;
const char *pass_primario = PLACAS_WIFI_PASSWORD_PRIMARY;
const char *ssid_secundario = PLACAS_WIFI_SSID_SECONDARY;
const char *pass_secundario = PLACAS_WIFI_PASSWORD_SECONDARY;
extern const char API_CAPTURAS[] = PLACAS_API_URL;

void startCameraServer();
void setupLedFlash();

void setup() {
  Serial.begin(115200);
  Serial.setDebugOutput(true);
  Serial.println();

  camera_config_t config = {};
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer = LEDC_TIMER_0;
  config.pin_d0 = Y2_GPIO_NUM;
  config.pin_d1 = Y3_GPIO_NUM;
  config.pin_d2 = Y4_GPIO_NUM;
  config.pin_d3 = Y5_GPIO_NUM;
  config.pin_d4 = Y6_GPIO_NUM;
  config.pin_d5 = Y7_GPIO_NUM;
  config.pin_d6 = Y8_GPIO_NUM;
  config.pin_d7 = Y9_GPIO_NUM;
  config.pin_xclk = XCLK_GPIO_NUM;
  config.pin_pclk = PCLK_GPIO_NUM;
  config.pin_vsync = VSYNC_GPIO_NUM;
  config.pin_href = HREF_GPIO_NUM;
  config.pin_sccb_sda = SIOD_GPIO_NUM;
  config.pin_sccb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn = PWDN_GPIO_NUM;
  config.pin_reset = RESET_GPIO_NUM;
  config.xclk_freq_hz = 20000000;
  config.frame_size = FRAMESIZE_UXGA;
  config.pixel_format = PIXFORMAT_JPEG;  // for streaming
  //config.pixel_format = PIXFORMAT_RGB565; // for face detection/recognition
  config.grab_mode = CAMERA_GRAB_WHEN_EMPTY;
  config.fb_location = CAMERA_FB_IN_PSRAM;
  config.jpeg_quality = 12;
  config.fb_count = 1;

  // if PSRAM IC present, init with UXGA resolution and higher JPEG quality
  //                      for larger pre-allocated frame buffer.
  if (config.pixel_format == PIXFORMAT_JPEG) {
    if (psramFound()) {
      config.jpeg_quality = 10;
      config.fb_count = 2;
      config.grab_mode = CAMERA_GRAB_LATEST;
    } else {
      // Limit the frame size when PSRAM is not available
      config.frame_size = FRAMESIZE_SVGA;
      config.fb_location = CAMERA_FB_IN_DRAM;
    }
  } else {
    // Best option for face detection/recognition
    config.frame_size = FRAMESIZE_240X240;
#if CONFIG_IDF_TARGET_ESP32S3
    config.fb_count = 2;
#endif
  }

#if defined(CAMERA_MODEL_ESP_EYE)
  pinMode(13, INPUT_PULLUP);
  pinMode(14, INPUT_PULLUP);
#endif

  // camera init
  esp_err_t err = esp_camera_init(&config);
  if (err != ESP_OK) {
    Serial.printf("Camera init failed with error 0x%x", err);
    return;
  }

  sensor_t *s = esp_camera_sensor_get();
  // initial sensors are flipped vertically and colors are a bit saturated
  if (s->id.PID == OV3660_PID) {
    s->set_vflip(s, 1);        // flip it back
    s->set_brightness(s, 1);   // up the brightness just a bit
    s->set_saturation(s, -2);  // lower the saturation
  }
  // Persistencia: SVGA 800x600 con quality=40 y exposición automática.
  // Medido 2026-12-10, 10 capturas por configuración (work/barrido_camara_tiempo.py):
  // HD/q50 2749 ms de ciclo, VGA/q40 1523 ms, SVGA/q40 811 ms. En la prueba
  // de estrés tras el flash, SVGA/q40 dio 923 ms de mediana y 8/10 dentro de 2 s.
  // El corpus controlado sigue en 60/60 exactas a SVGA/q40
  // (work/validar_resolucion_ocr.py). VGA/q30 era más rápido pero perdió el
  // caso C051 (1,5 m y 25°), y la exposición fija aec_value=20 dejaba el
  // brillo en 7.9 frente a 70.6 de AEC: se descartan ambas opciones.
  if (config.pixel_format == PIXFORMAT_JPEG) {
    s->set_framesize(s, FRAMESIZE_SVGA);
    s->set_quality(s, 40);
  }

#if defined(CAMERA_MODEL_M5STACK_WIDE) || defined(CAMERA_MODEL_M5STACK_ESP32CAM)
  s->set_vflip(s, 1);
  s->set_hmirror(s, 1);
#endif

#if defined(CAMERA_MODEL_ESP32S3_EYE)
  s->set_vflip(s, 1);
#endif

// Setup LED FLash if LED pin is defined in camera_pins.h
#if defined(LED_GPIO_NUM)
  setupLedFlash();
#endif

  // Intenta conectar a la red primaria (casa) primero, luego secundaria (hotspot)
  bool conectado = false;
  String ip_local;

  // Secundaria: intentar hotspot si falla la primaria
  const char *ssid_list[2] = {ssid_primario, ssid_secundario};
  const char *pass_list[2] = {pass_primario, pass_secundario};

  for (int i = 0; i < 2; i++) {
    WiFi.begin(ssid_list[i], pass_list[i]);
    WiFi.setSleep(false);
    Serial.printf("Conectando a red %d (%s)... ", i+1, ssid_list[i]);
    int attempts = 0;
    while (WiFi.status() != WL_CONNECTED && attempts < 20) {
      delay(500);
      Serial.print(".");
      attempts++;
    }
    if (WiFi.status() == WL_CONNECTED) {
      conectado = true;
      ip_local = WiFi.localIP().toString();
      Serial.println("");
      Serial.print("Conectado! IP: ");
      Serial.println(ip_local);
      break;
    }
    Serial.println("fallo");
  }

  if (!conectado) {
    Serial.println("No se pudo conectar a ninguna red. Reiniciando...");
    ESP.restart();
  }

  startCameraServer();

  Serial.print("Camera Ready! Use 'http://");
  Serial.print(ip_local);
  Serial.println("' to connect");
}

void loop() {
  // Do nothing. Everything is done in another task by the web server
  delay(10000);
}
