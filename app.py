from flask import Flask, request, jsonify, send_file
import subprocess, os, tempfile, hashlib, json, io, re, datetime, urllib.request, urllib.error

app = Flask(__name__)

BOARD     = "esp32dev"
PLATFORM  = "espressif32@6.5.0"
FRAMEWORK = "arduino"
CACHE_DIR = "/tmp/turin_cache"
os.makedirs(CACHE_DIR, exist_ok=True)

LIBS_BASE = [
    "bblanchon/ArduinoJson@^6.21.0",
    "madhephaestus/ESP32Servo@^0.13.0"
]

LIBS_OPTIONAL = {
    "LiquidCrystal": "marcoschwartz/LiquidCrystal_I2C@^1.1.4",
    "lcd":           "marcoschwartz/LiquidCrystal_I2C@^1.1.4",
    "LCD":           "marcoschwartz/LiquidCrystal_I2C@^1.1.4",
}

def get_libs(cpp_code: str) -> list:
    libs = list(LIBS_BASE)
    for keyword, lib in LIBS_OPTIONAL.items():
        if keyword in cpp_code and lib not in libs:
            libs.append(lib)
    return libs

def inject_ota(cpp_code: str) -> str:
    """Inyecta OTA como include separado para evitar conflictos de compilación."""
    if "_ota_setup" in cpp_code:
        return cpp_code  # ya tiene OTA
    cpp_code = cpp_code.replace("#include <Arduino.h>", "")
    header = '#include <Arduino.h>\n#include "turin_ota.h"\n\n'
    cpp_code = header + cpp_code
    cpp_code = cpp_code.replace("void setup() {",  "void setup() {\n    _ota_setup();\n")
    cpp_code = cpp_code.replace("void setup(){",   "void setup(){\n    _ota_setup();\n")
    cpp_code = cpp_code.replace("void loop() {",   "void loop() {\n    _ota_loop();\n")
    cpp_code = cpp_code.replace("void loop(){",    "void loop(){\n    _ota_loop();\n")
    return cpp_code

TURIN_OTA_H = """\
#pragma once
#include <WiFi.h>
#include <WebServer.h>
#include <Update.h>
#include <Preferences.h>
#include <ArduinoJson.h>

static WebServer _ota_server(8266);
static Preferences _ota_prefs;

inline void _ota_setup() {
    _ota_prefs.begin("turin", false);
    String ssid = _ota_prefs.getString("ssid", "");
    String pass = _ota_prefs.getString("pass", "");
    if (ssid.length() > 0) {
        WiFi.begin(ssid.c_str(), pass.c_str());
        int t = 0;
        while (WiFi.status() != WL_CONNECTED && t < 20) { delay(500); t++; }
    }
    if (WiFi.status() != WL_CONNECTED) WiFi.softAP("TURIN-G-Setup", "12345678");

    _ota_server.on("/status", HTTP_GET, []() {
        String ip = (WiFi.status()==WL_CONNECTED) ? WiFi.localIP().toString() : WiFi.softAPIP().toString();
        _ota_server.send(200, "application/json",
            "{\\"device\\":\\"TURIN-G\\",\\"ip\\":\\"" + ip + "\\"}");
    });
    _ota_server.on("/wifi", HTTP_POST, []() {
        StaticJsonDocument<256> doc;
        if (!deserializeJson(doc, _ota_server.arg("plain"))) {
            _ota_prefs.putString("ssid", doc["ssid"].as<String>());
            _ota_prefs.putString("pass", doc["pass"].as<String>());
            _ota_server.send(200, "text/plain", "OK");
            delay(500); ESP.restart();
        } else { _ota_server.send(400, "text/plain", "Error"); }
    });
    _ota_server.on("/ota", HTTP_POST,
        []() {
            _ota_server.send(200, "text/plain", Update.hasError() ? "FAIL" : "OK");
            if (!Update.hasError()) { delay(200); ESP.restart(); }
        },
        []() {
            HTTPUpload& u = _ota_server.upload();
            if (u.status == UPLOAD_FILE_START)        Update.begin(UPDATE_SIZE_UNKNOWN);
            else if (u.status == UPLOAD_FILE_WRITE)   Update.write(u.buf, u.currentSize);
            else if (u.status == UPLOAD_FILE_END)     Update.end(true);
        });
    _ota_server.begin();
}

inline void _ota_loop() {
    _ota_server.handleClient();
}
"""

# ─── Receptor Bluetooth (carga de programas desde la app) ────────────────────
TURING_OTA_H_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "turing_ota.h")
_SETUP_RE = re.compile(r'void\s+setup\s*\(\s*(void)?\s*\)\s*\{')

def inject_bt(cpp_code: str, version: str) -> str:
    """Agrega el receptor Bluetooth v2 (turing_ota.h) para que el programa
    se pueda reemplazar despues por Bluetooth desde la app."""
    if "turingBegin(" in cpp_code:
        return cpp_code
    # Si el programa usa su propio BluetoothSerial, se redirige a TuringBT
    cpp_code = re.sub(r'\bBluetoothSerial\s+(\w+)\s*;',
                      r'TuringBTStream& \1 = TuringBT;', cpp_code)
    m = _SETUP_RE.search(cpp_code)
    if not m:
        raise ValueError("El codigo no tiene void setup()")
    cpp_code = (cpp_code[:m.end()]
                + f'\n  turingBegin("TURIN-G", "{version}");\n'
                + cpp_code[m.end():])
    return '#include <Arduino.h>\n#include "turing_ota.h"\n' + cpp_code

def get_pio():
    import shutil
    return shutil.which("pio") or shutil.which("platformio")

# ─── Generación de proyectos con IA (app móvil) ──────────────────────────────
# Variables de entorno en Railway (NUNCA poner la clave en el código, el repo es público):
#   ANTHROPIC_API_KEY   clave de Anthropic (obligatoria para /generate)
#   APP_KEY             clave compartida con la app; si existe, se exige en el header X-App-Key
#   AI_MODEL            modelo (por defecto el mismo del programa de PC)
#   DAILY_LIMIT         consultas por celular por día (por defecto 10)
#   GLOBAL_DAILY_LIMIT  consultas totales por día (por defecto 100), para acotar el gasto

COMPONENTES = """
CATALOGO EXCLUSIVO TURIN-G (NUNCA uses componentes fuera de esta lista):
1. LED - Conectores: 1,2,3,10,11,12
2. BUZZER - Conector exclusivo: 10
3. PANTALLA LCD 16x2 - Conector exclusivo: 4
4. MOTOR DC M1 - Puerto RCA-M1
5. MOTOR DC M2 - Puerto RCA-M2
6. MOTOR DC M3 - Puerto RCA-M3
7. MOTOR DC M4 - Puerto RCA-M4
8. JOYSTICK Eje X - Conector exclusivo: 9
9. JOYSTICK Eje Y - Conector exclusivo: 6
10. JOYSTICK Boton - Conector: 3
11. POTENCIOMETRO - Conectores: 9,6 u 8
12. BOTON PULSADOR - Conectores: 1,2,3,10,11,12
13. SERVO MOTOR - Conector exclusivo: 10
14. SENSOR DE DISTANCIA - Conectores: 1,2 o 3
15. MODULO RELE - Conectores: 1,2 o 10
PINES INTERNOS: C1=GPIO15,C2=GPIO2,C3=GPIO4,C10=GPIO18,C11=GPIO19,C12=GPIO23
LCD C4:SDA=GPIO21,SCL=GPIO22 | M1:GPIO13/12 M2:GPIO14/27 M3:GPIO33/32 M4:GPIO25/26
JOY-X C9=GPIO39|JOY-Y C6=GPIO34|POT C8=GPIO35|SERVO/BUZZER C10=GPIO18(ledc PWM)
"""

SYSTEM_PROMPT_APP = """Eres el asistente de TURIN-G de Teslatron. Ayudas a CUALQUIER persona a crear tecnologia sin saber electronica.
""" + COMPONENTES + """
REGLAS ABSOLUTAS:
1. SOLO usa componentes del catalogo. PROHIBIDO: resistencias,dupont,breadboard,OLED,componentes genericos
2. NUNCA menciones en titulo, descripcion, componentes, conexiones ni pasos: GPIO,pin,codigo,C++,Arduino,compilar,ESP32,resistencia,soldadura
3. Lenguaje simple como para nino de 12 anos. Nunca digas en los pasos que hay que cargar el programa: la app lo carga con un boton.
4. Adapta ideas a lo que SI existe en el catalogo

REGLAS DEL CODIGO:
- codigo_arduino SIEMPRE empieza exactamente con la linea: #include <Arduino.h>
- Declara (prototipo) toda funcion propia antes de usarla; se compila como .cpp, no como .ino.
- Los BOTONES van cableados a GND: usa siempre pinMode(pin, INPUT_PULLUP) y presionado = LOW. Sin resistencias externas.
- La pantalla LCD usa la libreria LiquidCrystal_I2C, direccion 0x27, 16x2, Wire.begin(21, 22).
- Si el proyecto se controla desde el celular (app_movil = true): usa #include <BluetoothSerial.h>, declara BluetoothSerial SerialBT; y SerialBT.begin("TURIN-G");
  la app manda UN caracter por boton: '1'=freno, '2'=adelante, '3'=atras, '4'=izquierda, '5'=derecha, '6'=disparo. Lee con SerialBT.available() y SerialBT.read().
- No uses WiFi.

Responde SOLO JSON valido sin markdown:
{"titulo":"Nombre llamativo","descripcion":"Que hace en 1-2 oraciones",
"componentes":[{"nombre":"Nombre EXACTO del catalogo","cantidad":1,"para_que":"Su funcion"}],
"conexiones":[{"componente":"Nombre","conectar_en":"Conector X de TURIN-G","nota":"Detalle opcional"}],
"pasos":["Paso simple"],"app_movil":false,
"codigo_arduino":"#include <Arduino.h>\\n..."}"""

_uso_diario = {}   # {(fecha, celular): n, (fecha, "*"): n}  — se reinicia al redesplegar

def _hoy():
    return datetime.datetime.utcnow().strftime("%Y-%m-%d")

def _llamar_claude(idea: str) -> str:
    payload = json.dumps({
        "model": os.environ.get("AI_MODEL", "claude-opus-4-5"),
        "max_tokens": 6000,
        "system": SYSTEM_PROMPT_APP,
        "messages": [{"role": "user", "content": idea}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=payload, method="POST",
        headers={"Content-Type": "application/json",
                 "x-api-key": os.environ["ANTHROPIC_API_KEY"],
                 "anthropic-version": "2023-06-01"})
    with urllib.request.urlopen(req, timeout=150) as r:
        datos = json.loads(r.read())
    return "".join(b.get("text", "") for b in datos.get("content", []))

def _extraer_json(texto: str) -> dict:
    limpio = re.sub(r"^```(json)?\s*", "", texto.strip(), flags=re.I)
    limpio = re.sub(r"```\s*$", "", limpio).strip()
    try:
        return json.loads(limpio)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", texto)
        if not m:
            raise ValueError("La IA no regreso un proyecto valido")
        return json.loads(m.group(0))

@app.route("/generate", methods=["POST"])
def generate():
    app_key = os.environ.get("APP_KEY")
    if app_key and request.headers.get("X-App-Key") != app_key:
        return jsonify({"ok": False, "error": "App no autorizada"}), 401
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return jsonify({"ok": False, "error": "El servidor no tiene configurada la IA"}), 503

    data = request.get_json() or {}
    idea = (data.get("idea") or "").strip()
    celular = (data.get("device") or "").strip()[:64]
    if len(idea) < 5:
        return jsonify({"ok": False, "error": "Describe tu idea con un poco mas de detalle"}), 400
    if not celular:
        return jsonify({"ok": False, "error": "Falta el identificador del celular"}), 400
    idea = idea[:1500]

    hoy = _hoy()
    limite = int(os.environ.get("DAILY_LIMIT", "10"))
    limite_global = int(os.environ.get("GLOBAL_DAILY_LIMIT", "100"))
    usados = _uso_diario.get((hoy, celular), 0)
    usados_global = _uso_diario.get((hoy, "*"), 0)
    if usados >= limite:
        return jsonify({"ok": False, "error": f"Llegaste al limite de {limite} proyectos por hoy. Manana tienes mas."}), 429
    if usados_global >= limite_global:
        return jsonify({"ok": False, "error": "La IA esta muy ocupada hoy. Intenta manana."}), 429

    try:
        proyecto = _extraer_json(_llamar_claude(idea))
    except urllib.error.HTTPError as e:
        return jsonify({"ok": False, "error": f"Error de la IA ({e.code})"}), 502
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)[:200]}), 502

    codigo = proyecto.get("codigo_arduino", "")
    if codigo and not codigo.lstrip().startswith("#include <Arduino.h>"):
        proyecto["codigo_arduino"] = "#include <Arduino.h>\n" + codigo
    proyecto.pop("svg_plano", None)

    # Solo cuenta las consultas que si regresaron un proyecto
    _uso_diario[(hoy, celular)] = usados + 1
    _uso_diario[(hoy, "*")] = usados_global + 1
    for k in [k for k in _uso_diario if k[0] != hoy]:
        del _uso_diario[k]

    return jsonify({"ok": True, "proyecto": proyecto, "restantes": limite - usados - 1})


# ─── Rutas ────────────────────────────────────────────────────────────────────

@app.route("/", methods=["GET"])
def index():
    return jsonify({"status": "TURIN-G Compile Server", "version": "2.6"})

@app.route("/cache/clear", methods=["POST"])
def clear_cache():
    import shutil
    shutil.rmtree(CACHE_DIR, ignore_errors=True)
    os.makedirs(CACHE_DIR, exist_ok=True)
    return jsonify({"ok": True, "msg": "Cache limpiado"})

@app.route("/health", methods=["GET"])
def health():
    pio = get_pio()
    return jsonify({"ok": True, "pio": pio or "not found"})

@app.route("/compile", methods=["POST"])
def compile_code():
    data = request.get_json()
    if not data or "code" not in data:
        return jsonify({"ok": False, "error": "No code provided"}), 400

    cpp_code = data["code"]
    ota_bt = data.get("ota") == "bt"   # la app movil pide el receptor Bluetooth
    if ota_bt:
        try:
            version = hashlib.md5(cpp_code.encode()).hexdigest()[:6]
            cpp_code = inject_bt(cpp_code, version)
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
    # OTA removido para reducir uso de RAM en compilación (Railway)
    # cpp_code = inject_ota(cpp_code)

    # Cache
    code_hash = hashlib.md5(cpp_code.encode()).hexdigest()
    bin_path  = os.path.join(CACHE_DIR, f"{code_hash}.bin")
    meta_path = os.path.join(CACHE_DIR, f"{code_hash}.json")

    if os.path.isfile(bin_path):
        with open(bin_path, "rb") as f:
            return f.read(), 200, {
                "Content-Type": "application/octet-stream",
                "X-Cache": "HIT",
                "X-Hash": code_hash
            }

    pio = get_pio()
    if not pio:
        return jsonify({"ok": False, "error": "PlatformIO not found on server"}), 500

    # Proyecto temporal
    proj = tempfile.mkdtemp(prefix="turin_")
    src  = os.path.join(proj, "src")
    os.makedirs(src)

    with open(os.path.join(src, "main.cpp"), "w") as f:
        f.write(cpp_code)

    if ota_bt:
        import shutil
        shutil.copy(TURING_OTA_H_PATH, os.path.join(src, "turing_ota.h"))

    lib_deps = "\n    ".join(get_libs(cpp_code))
    with open(os.path.join(proj, "platformio.ini"), "w") as f:
        f.write(f"""[env:{BOARD}]
platform = {PLATFORM}
board    = {BOARD}
framework = {FRAMEWORK}
monitor_speed = 115200
board_build.partitions = min_spiffs.csv
build_flags = -DCORE_DEBUG_LEVEL=0 -w -DCONFIG_BT_ENABLED=1
lib_deps =
    {lib_deps}
""")

    result = subprocess.run(
        [pio, "run", "--project-dir", proj],
        capture_output=True, text=True, timeout=300
    )

    if result.returncode != 0:
        return jsonify({
            "ok": False,
            "error": "Compilation failed",
            "details": result.stdout[-2000:] + result.stderr[-1000:]
        }), 400

    # Buscar .bin
    bin_file = None
    for root, dirs, files in os.walk(proj):
        for fname in files:
            if fname.endswith(".bin") and "firmware" in fname:
                bin_file = os.path.join(root, fname); break
        if bin_file: break
    if not bin_file:
        for root, dirs, files in os.walk(proj):
            for fname in files:
                if fname.endswith(".bin"):
                    bin_file = os.path.join(root, fname); break
            if bin_file: break

    if not bin_file:
        return jsonify({"ok": False, "error": "Binary not found"}), 500

    with open(bin_file, "rb") as f:
        binary = f.read()

    # Guardar cache + metadata
    with open(bin_path, "wb") as f: f.write(binary)
    meta = {"hash": code_hash, "size": len(binary), "version": "1.5"}
    with open(meta_path, "w") as f: json.dump(meta, f)

    return binary, 200, {
        "Content-Type": "application/octet-stream",
        "X-Cache": "MISS",
        "X-Hash": code_hash
    }

@app.route("/firmware/latest/<code_hash>", methods=["GET"])
def firmware_latest(code_hash):
    """La app Android descarga el .bin por hash para enviarlo por OTA al ESP32."""
    bin_path  = os.path.join(CACHE_DIR, f"{code_hash}.bin")
    meta_path = os.path.join(CACHE_DIR, f"{code_hash}.json")
    if not os.path.isfile(bin_path):
        return jsonify({"ok": False, "error": "Firmware not found"}), 404
    meta = {}
    if os.path.isfile(meta_path):
        with open(meta_path) as f: meta = json.load(f)
    return send_file(bin_path,
                     mimetype="application/octet-stream",
                     as_attachment=True,
                     download_name="firmware.bin")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
