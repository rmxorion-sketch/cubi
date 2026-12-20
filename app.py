from flask import Flask, request, jsonify, send_file
import subprocess, os, tempfile, hashlib, json, io, re, datetime, urllib.request, urllib.error, sqlite3, html, unicodedata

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

# ─── Kits y créditos (base de datos SQLite) ─────────────────────────────────
# En Railway: crear un Volume montado en /data para que la base no se borre.
#   DB_PATH          ruta de la base (por defecto /data/turin.db, o ./turin.db si no hay /data)
#   ADMIN_PASSWORD   contraseña de la página /admin (usuario: cualquiera)
DB_PATH = os.environ.get("DB_PATH") or ("/data/turin.db" if os.path.isdir("/data") else "turin.db")

def _db():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    return con

def _init_db():
    with _db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS kits (
            serie TEXT PRIMARY KEY, creditos INTEGER NOT NULL DEFAULT 0,
            nota TEXT DEFAULT '', creado TEXT)""")
        con.execute("""CREATE TABLE IF NOT EXISTS movimientos (
            id INTEGER PRIMARY KEY AUTOINCREMENT, serie TEXT, cambio INTEGER,
            motivo TEXT, fecha TEXT)""")
        # Proyectos guardados por kit y sus versiones (cada mejora = nueva version)
        con.execute("""CREATE TABLE IF NOT EXISTS proyectos (
            id INTEGER PRIMARY KEY AUTOINCREMENT, serie TEXT, titulo TEXT,
            mejoras_gratis INTEGER NOT NULL DEFAULT 1, creado TEXT, actualizado TEXT)""")
        con.execute("""CREATE TABLE IF NOT EXISTS componentes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, nombre TEXT UNIQUE, puertos TEXT,
            activo INTEGER NOT NULL DEFAULT 1)""")
        con.execute("""CREATE TABLE IF NOT EXISTS ajustes (clave TEXT PRIMARY KEY, valor TEXT)""")
        con.execute("""CREATE TABLE IF NOT EXISTS galeria (
            id INTEGER PRIMARY KEY AUTOINCREMENT, titulo TEXT, datos TEXT,
            activo INTEGER NOT NULL DEFAULT 1, creado TEXT)""")
        con.execute("""CREATE TABLE IF NOT EXISTS sugerencias (
            id INTEGER PRIMARY KEY AUTOINCREMENT, serie TEXT, texto TEXT, fecha TEXT)""")
        con.execute("""CREATE TABLE IF NOT EXISTS records (
            serie TEXT, juego TEXT, puntos INTEGER, fecha TEXT,
            PRIMARY KEY (serie, juego))""")
        con.execute("""CREATE TABLE IF NOT EXISTS versiones (
            id INTEGER PRIMARY KEY AUTOINCREMENT, proyecto_id INTEGER, numero INTEGER,
            pedido TEXT, datos TEXT, voto INTEGER, fecha TEXT)""")
_init_db()

def _ahora():
    return datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

def normalizar_serie(txt: str):
    """Acepta 'TG-20500DD34BBA', '20:50:0D:D3:4B:BA', '20500dd34bba'... -> 'TG-20500DD34BBA'"""
    t = re.sub(r"[^0-9A-Fa-f]", "", (txt or "").upper().replace("TG", "", 1))
    return "TG-" + t if len(t) == 12 else None

def _kit(serie):
    with _db() as con:
        return con.execute("SELECT * FROM kits WHERE serie=?", (serie,)).fetchone()

def _mover_creditos(serie, cambio, motivo):
    with _db() as con:
        con.execute("UPDATE kits SET creditos = creditos + ? WHERE serie=?", (cambio, serie))
        con.execute("INSERT INTO movimientos (serie, cambio, motivo, fecha) VALUES (?,?,?,?)",
                    (serie, cambio, motivo, _ahora()))

def _app_autorizada():
    k = os.environ.get("APP_KEY")
    return (not k) or request.headers.get("X-App-Key") == k

@app.route("/kit/<serie>", methods=["GET"])
def kit_info(serie):
    if not _app_autorizada():
        return jsonify({"ok": False, "error": "App no autorizada"}), 401
    s = normalizar_serie(serie)
    if not s:
        return jsonify({"ok": False, "error": "Numero de serie invalido"}), 400
    k = _kit(s)
    return jsonify({"ok": True, "serie": s, "registrado": k is not None,
                    "creditos": k["creditos"] if k else 0})

# ─── Generación de proyectos con IA (app móvil) ──────────────────────────────
# Variables de entorno en Railway (NUNCA poner la clave en el código, el repo es público):
#   ANTHROPIC_API_KEY   clave de Anthropic (obligatoria para /generate)
#   APP_KEY             clave compartida con la app; si existe, se exige en el header X-App-Key
#   AI_MODEL            modelo (por defecto el mismo del programa de PC)
#   DAILY_LIMIT         consultas por kit por día, protección extra (por defecto 30)
#   GLOBAL_DAILY_LIMIT  consultas totales por día (por defecto 100), para acotar el gasto

# Catálogo inicial (se copia a la base de datos la primera vez; después se edita en /admin)
_CATALOGO_INICIAL = [
    ("LED", "Conectores: 1,2,3,10,11,12"),
    ("BUZZER", "Conector exclusivo: 10"),
    ("PANTALLA LCD 16x2", "Conector exclusivo: 4"),
    ("MOTOR DC M1", "Puerto RCA-M1"),
    ("MOTOR DC M2", "Puerto RCA-M2"),
    ("MOTOR DC M3", "Puerto RCA-M3"),
    ("MOTOR DC M4", "Puerto RCA-M4"),
    ("JOYSTICK Eje X", "Conector exclusivo: 9"),
    ("JOYSTICK Eje Y", "Conector exclusivo: 6"),
    ("JOYSTICK Boton", "Conector: 3"),
    ("POTENCIOMETRO", "Conectores: 9,6 u 8"),
    ("BOTON PULSADOR", "Conectores: 1,2,3,10,11,12"),
    ("SERVO MOTOR", "Conector exclusivo: 10"),
    ("SENSOR DE DISTANCIA", "Conectores: 1,2 o 3"),
    ("MODULO RELE", "Conectores: 1,2 o 10"),
]
_PINES_INICIAL = """PINES INTERNOS: C1=GPIO15,C2=GPIO2,C3=GPIO4,C10=GPIO18,C11=GPIO19,C12=GPIO23
LCD C4:SDA=GPIO21,SCL=GPIO22 | M1:GPIO13/12 M2:GPIO14/27 M3:GPIO33/32 M4:GPIO25/26
JOY-X C9=GPIO39|JOY-Y C6=GPIO34|POT C8=GPIO35|SERVO/BUZZER C10=GPIO18(ledc PWM)"""

def _sembrar_catalogo():
    with _db() as con:
        if con.execute("SELECT COUNT(*) FROM componentes").fetchone()[0] == 0:
            con.executemany("INSERT INTO componentes (nombre, puertos) VALUES (?,?)", _CATALOGO_INICIAL)
        con.execute("INSERT OR IGNORE INTO ajustes (clave, valor) VALUES ('pines', ?)", (_PINES_INICIAL,))
_sembrar_catalogo()

def _catalogo():
    with _db() as con:
        return con.execute("SELECT * FROM componentes WHERE activo=1 ORDER BY id").fetchall()

def _ajuste(clave, defecto=""):
    with _db() as con:
        f = con.execute("SELECT valor FROM ajustes WHERE clave=?", (clave,)).fetchone()
    return f["valor"] if f else defecto

def _sin_acentos(t):
    t = unicodedata.normalize("NFD", str(t or "").upper())
    return "".join(c for c in t if unicodedata.category(c) != "Mn").strip()

_REGLAS_APP = """
REGLAS ABSOLUTAS:
1. SOLO usa componentes del catalogo, con su nombre EXACTO. PROHIBIDO: resistencias,dupont,breadboard,OLED,componentes genericos o cualquier pieza que no este en la lista.
2. NUNCA menciones en titulo, descripcion, componentes, conexiones ni pasos: GPIO,pin,codigo,C++,Arduino,compilar,ESP32,resistencia,soldadura
3. Lenguaje simple como para nino de 12 anos. Nunca digas en los pasos que hay que cargar el programa: la app lo carga con un boton.
4. Adapta ideas a lo que SI existe en el catalogo.
5. TURIN-G es una plataforma educativa y muchos usuarios son ninos. Si la idea busca lastimar, asustar o espiar a personas o animales, imitar armas para hacer dano, hacer trampa o es inapropiada para ninos, NO la hagas: responde el JSON con "rechazado": true, "titulo": "Busquemos otra idea", en "descripcion" explica con amabilidad por que no y propone una alternativa positiva y divertida, con listas vacias y "codigo_arduino": "".

REGLAS DEL CODIGO:
- codigo_arduino SIEMPRE empieza exactamente con la linea: #include <Arduino.h>
- Declara (prototipo) toda funcion propia antes de usarla; se compila como .cpp, no como .ino.
- Los BOTONES van cableados a GND: usa siempre pinMode(pin, INPUT_PULLUP) y presionado = LOW. Sin resistencias externas (TURIN-G usa la resistencia interna).
- La pantalla LCD usa la libreria LiquidCrystal_I2C, direccion 0x27, 16x2, Wire.begin(21, 22).
- Si el proyecto se controla desde el celular (app_movil = true): usa #include <BluetoothSerial.h>, declara BluetoothSerial SerialBT; y SerialBT.begin("TURIN-G");
  la app manda UN caracter por boton: '1'=freno, '2'=adelante, '3'=atras, '4'=izquierda, '5'=derecha, '6'=disparo. Lee con SerialBT.available() y SerialBT.read().
- No uses WiFi.

Responde SOLO JSON valido sin markdown:
{"titulo":"Nombre llamativo","descripcion":"Que hace en 1-2 oraciones",
"componentes":[{"nombre":"Nombre EXACTO del catalogo","cantidad":1,"para_que":"Su funcion"}],
"conexiones":[{"componente":"Nombre","conectar_en":"Conector X de TURIN-G","nota":"Detalle opcional"}],
"pasos":["Paso simple"],"app_movil":false,"rechazado":false,
"codigo_arduino":"#include <Arduino.h>\\n..."}"""

def _system_prompt():
    lineas = [f"{i}. {c['nombre']} - {c['puertos']}" for i, c in enumerate(_catalogo(), 1)]
    return ("Eres el asistente de TURIN-G de Teslatron. Ayudas a CUALQUIER persona a crear tecnologia sin saber electronica.\n\n"
            "CATALOGO EXCLUSIVO TURIN-G (NUNCA uses componentes fuera de esta lista):\n"
            + "\n".join(lineas) + "\n" + _ajuste("pines", _PINES_INICIAL) + "\n" + _REGLAS_APP)

def _componentes_invalidos(proyecto):
    """Nombres de componentes que no están en el catálogo activo."""
    validos = [_sin_acentos(c["nombre"]) for c in _catalogo()]
    malos = []
    for c in proyecto.get("componentes") or []:
        n = _sin_acentos(c.get("nombre") if isinstance(c, dict) else c)
        pn = set(re.findall(r"[A-Z0-9]+", n))
        # válido si todas las palabras del catálogo están en el nombre ("LED ROJO" ~ "LED")
        # o todas las del nombre están en el catálogo ("MOTOR DC" ~ "MOTOR DC M1")
        if n and not any(pn and (set(re.findall(r"[A-Z0-9]+", v)) <= pn or pn <= set(re.findall(r"[A-Z0-9]+", v)))
                         for v in validos):
            malos.append(str(c.get("nombre") if isinstance(c, dict) else c))
    return malos

_uso_diario = {}   # {(fecha, kit): n, (fecha, "*"): n}  — protección extra, se reinicia al redesplegar

def _hoy():
    return datetime.datetime.utcnow().strftime("%Y-%m-%d")

def _llamar_claude(mensajes) -> str:
    """mensajes: texto (una sola pregunta) o lista de mensajes de conversación."""
    if isinstance(mensajes, str):
        mensajes = [{"role": "user", "content": mensajes}]
    payload = json.dumps({
        "model": os.environ.get("AI_MODEL", "claude-opus-4-5"),
        "max_tokens": 6000,
        "system": _system_prompt(),
        "messages": mensajes,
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

def _limpiar_proyecto(proyecto: dict) -> dict:
    codigo = proyecto.get("codigo_arduino", "")
    if codigo and not codigo.lstrip().startswith("#include <Arduino.h>"):
        proyecto["codigo_arduino"] = "#include <Arduino.h>\n" + codigo
    proyecto.pop("svg_plano", None)
    return proyecto

def _revisar_permiso(serie, gratis=False):
    """Revisa registro, créditos y límites. Regresa (None) si puede, o (respuesta, codigo)."""
    if not _app_autorizada():
        return jsonify({"ok": False, "error": "App no autorizada"}), 401
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return jsonify({"ok": False, "error": "El servidor no tiene configurada la IA"}), 503
    if not serie:
        return jsonify({"ok": False, "error": "Conecta tu TURIN-G para crear proyectos"}), 400
    kit = _kit(serie)
    if kit is None:
        return jsonify({"ok": False, "error": "Este TURIN-G no esta registrado. Solo los TURIN-G originales pueden usar la IA."}), 403
    if not gratis and kit["creditos"] <= 0:
        return jsonify({"ok": False, "error": "Tu TURIN-G ya no tiene creditos. Pide una recarga.", "creditos": 0}), 402
    hoy = _hoy()
    limite = int(os.environ.get("DAILY_LIMIT", "30"))
    limite_global = int(os.environ.get("GLOBAL_DAILY_LIMIT", "100"))
    if _uso_diario.get((hoy, serie), 0) >= limite:
        return jsonify({"ok": False, "error": f"Este TURIN-G llego al limite de {limite} proyectos por hoy. Manana puedes seguir."}), 429
    if _uso_diario.get((hoy, "*"), 0) >= limite_global:
        return jsonify({"ok": False, "error": "La IA esta muy ocupada hoy. Intenta manana."}), 429
    return None

def _contar_uso(serie):
    hoy = _hoy()
    _uso_diario[(hoy, serie)] = _uso_diario.get((hoy, serie), 0) + 1
    _uso_diario[(hoy, "*")] = _uso_diario.get((hoy, "*"), 0) + 1
    for k in [k for k in _uso_diario if k[0] != hoy]:
        del _uso_diario[k]

def _consultar_ia(mensajes):
    """Llama a la IA y regresa (proyecto, None) o (None, (respuesta, codigo)).
    Revisa que solo use componentes del catálogo (un reintento) y respeta el rechazo ético."""
    if isinstance(mensajes, str):
        mensajes = [{"role": "user", "content": mensajes}]
    try:
        for intento in range(2):
            texto = _llamar_claude(mensajes)
            proyecto = _limpiar_proyecto(_extraer_json(texto))
            if proyecto.get("rechazado"):
                return None, (jsonify({"ok": False, "rechazado": True,
                                       "error": str(proyecto.get("descripcion") or
                                                    "Esa idea no se puede hacer con TURIN-G. Intenta con otra.")}), 422)
            malos = _componentes_invalidos(proyecto)
            if not malos:
                return proyecto, None
            mensajes = mensajes + [
                {"role": "assistant", "content": texto},
                {"role": "user", "content": "Usaste piezas que NO existen en TURIN-G: " + ", ".join(malos) +
                 ". Rehaz el proyecto usando SOLO componentes del catalogo, con su nombre exacto. Responde solo el JSON."}]
        return None, (jsonify({"ok": False, "error": "La IA propuso piezas que TURIN-G todavia no tiene (" +
                               ", ".join(malos) + "). Intenta describir tu idea de otra forma."}), 422)
    except urllib.error.HTTPError as e:
        return None, (jsonify({"ok": False, "error": f"Error de la IA ({e.code})"}), 502)
    except Exception as e:
        return None, (jsonify({"ok": False, "error": str(e)[:200]}), 502)

def _guardar_version(proyecto_id, pedido, proyecto):
    with _db() as con:
        n = con.execute("SELECT COALESCE(MAX(numero),0)+1 FROM versiones WHERE proyecto_id=?",
                        (proyecto_id,)).fetchone()[0]
        con.execute("INSERT INTO versiones (proyecto_id, numero, pedido, datos, fecha) VALUES (?,?,?,?,?)",
                    (proyecto_id, n, pedido, json.dumps(proyecto, ensure_ascii=False), _ahora()))
        con.execute("UPDATE proyectos SET titulo=?, actualizado=? WHERE id=?",
                    (str(proyecto.get("titulo", ""))[:120], _ahora(), proyecto_id))
    return n

def _proyecto_del_kit(proyecto_id, serie):
    with _db() as con:
        return con.execute("SELECT * FROM proyectos WHERE id=? AND serie=?",
                           (proyecto_id, serie)).fetchone()

def _respuesta_proyecto(proyecto_id, numero, proyecto, serie):
    p = _proyecto_del_kit(proyecto_id, serie)
    return jsonify({"ok": True, "proyecto": proyecto, "proyecto_id": proyecto_id,
                    "version": numero, "mejora_gratis": bool(p and p["mejoras_gratis"] > 0),
                    "creditos": _kit(serie)["creditos"]})

@app.route("/generate", methods=["POST"])
def generate():
    data = request.get_json() or {}
    idea = (data.get("idea") or "").strip()[:1500]
    serie = normalizar_serie(data.get("serie", ""))
    if len(idea) < 5:
        return jsonify({"ok": False, "error": "Describe tu idea con un poco mas de detalle"}), 400
    error = _revisar_permiso(serie)
    if error:
        return error

    proyecto, error = _consultar_ia(idea)
    if error:
        return error

    # Solo cobra las consultas que si regresaron un proyecto
    _mover_creditos(serie, -1, "proyecto: " + str(proyecto.get("titulo", ""))[:80])
    _contar_uso(serie)
    with _db() as con:
        cur = con.execute("INSERT INTO proyectos (serie, titulo, creado, actualizado) VALUES (?,?,?,?)",
                          (serie, str(proyecto.get("titulo", ""))[:120], _ahora(), _ahora()))
        proyecto_id = cur.lastrowid
    numero = _guardar_version(proyecto_id, idea, proyecto)
    return _respuesta_proyecto(proyecto_id, numero, proyecto, serie)

@app.route("/improve", methods=["POST"])
def improve():
    """Mejora un proyecto guardado: la IA recibe la idea, el historial y el cambio pedido."""
    data = request.get_json() or {}
    serie = normalizar_serie(data.get("serie", ""))
    cambio = (data.get("cambio") or "").strip()[:1000]
    try:
        proyecto_id = int(data.get("proyecto_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Proyecto invalido"}), 400
    if len(cambio) < 3:
        return jsonify({"ok": False, "error": "Cuentanos que fallo o que quieres cambiar"}), 400
    p = _proyecto_del_kit(proyecto_id, serie) if serie else None
    if p is None:
        return jsonify({"ok": False, "error": "No se encontro ese proyecto en este TURIN-G"}), 404
    gratis = p["mejoras_gratis"] > 0
    error = _revisar_permiso(serie, gratis=gratis)
    if error:
        return error

    # Conversación: idea original -> versiones anteriores (últimas 3) -> cambio pedido
    with _db() as con:
        vers = con.execute("SELECT * FROM versiones WHERE proyecto_id=? ORDER BY numero",
                           (proyecto_id,)).fetchall()
    base = int(data.get("version") or vers[-1]["numero"])
    vers = [v for v in vers if v["numero"] <= base] or vers
    mensajes = []
    for v in vers[-3:]:
        mensajes.append({"role": "user", "content": v["pedido"] if not mensajes else
                         "El usuario cargo el proyecto y pidio este cambio: " + v["pedido"]})
        mensajes.append({"role": "assistant", "content": v["datos"]})
    if mensajes and mensajes[0]["role"] == "user" and vers[-3:][0]["numero"] > 1:
        mensajes[0]["content"] = "Idea original: " + vers[0]["pedido"] + "\nCambio pedido: " + vers[-3:][0]["pedido"]
    mensajes.append({"role": "user", "content":
        "El usuario cargo el proyecto en su TURIN-G y dice: \"" + cambio + "\".\n"
        "Corrige o mejora el proyecto segun eso. Conserva lo que ya funcionaba. "
        "Responde SOLO con el JSON completo del proyecto (mismo formato)."})

    proyecto, error = _consultar_ia(mensajes)
    if error:
        return error

    if gratis:
        with _db() as con:
            con.execute("UPDATE proyectos SET mejoras_gratis = mejoras_gratis - 1 WHERE id=?", (proyecto_id,))
        _mover_creditos(serie, 0, "mejora gratis: " + str(proyecto.get("titulo", ""))[:70])
    else:
        _mover_creditos(serie, -1, "mejora: " + str(proyecto.get("titulo", ""))[:80])
    _contar_uso(serie)
    numero = _guardar_version(proyecto_id, cambio, proyecto)
    return _respuesta_proyecto(proyecto_id, numero, proyecto, serie)

@app.route("/proyectos/<serie>", methods=["GET"])
def proyectos_kit(serie):
    """Lista de proyectos guardados de un TURIN-G (más recientes primero)."""
    if not _app_autorizada():
        return jsonify({"ok": False, "error": "App no autorizada"}), 401
    s = normalizar_serie(serie)
    if not s:
        return jsonify({"ok": False, "error": "Numero de serie invalido"}), 400
    with _db() as con:
        filas = con.execute("""SELECT p.id, p.titulo, p.actualizado, p.mejoras_gratis,
                   (SELECT COUNT(*) FROM versiones v WHERE v.proyecto_id=p.id) AS versiones,
                   (SELECT voto FROM versiones v WHERE v.proyecto_id=p.id ORDER BY numero DESC LIMIT 1) AS voto
                   FROM proyectos p WHERE p.serie=? ORDER BY p.actualizado DESC LIMIT 100""", (s,)).fetchall()
    return jsonify({"ok": True, "proyectos": [dict(f) for f in filas]})

@app.route("/proyecto/<int:proyecto_id>", methods=["GET"])
def proyecto_detalle(proyecto_id):
    """Todas las versiones de un proyecto (para verlas o volver a una anterior)."""
    if not _app_autorizada():
        return jsonify({"ok": False, "error": "App no autorizada"}), 401
    serie = normalizar_serie(request.args.get("serie", ""))
    p = _proyecto_del_kit(proyecto_id, serie) if serie else None
    if p is None:
        return jsonify({"ok": False, "error": "No se encontro ese proyecto en este TURIN-G"}), 404
    with _db() as con:
        vers = con.execute("SELECT * FROM versiones WHERE proyecto_id=? ORDER BY numero",
                           (proyecto_id,)).fetchall()
    return jsonify({"ok": True, "proyecto_id": proyecto_id, "titulo": p["titulo"],
                    "mejora_gratis": p["mejoras_gratis"] > 0,
                    "versiones": [{"numero": v["numero"], "pedido": v["pedido"], "fecha": v["fecha"],
                                   "voto": v["voto"], "proyecto": json.loads(v["datos"])} for v in vers]})

@app.route("/voto", methods=["POST"])
def voto():
    """¿Funcionó? 1 = sí, -1 = no. Sirve para elegir proyectos para la galería."""
    if not _app_autorizada():
        return jsonify({"ok": False, "error": "App no autorizada"}), 401
    data = request.get_json() or {}
    serie = normalizar_serie(data.get("serie", ""))
    try:
        proyecto_id, numero, v = int(data.get("proyecto_id")), int(data.get("version")), int(data.get("voto"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Datos invalidos"}), 400
    if v not in (1, -1) or not serie or _proyecto_del_kit(proyecto_id, serie) is None:
        return jsonify({"ok": False, "error": "Datos invalidos"}), 400
    with _db() as con:
        con.execute("UPDATE versiones SET voto=? WHERE proyecto_id=? AND numero=?", (v, proyecto_id, numero))
    return jsonify({"ok": True})


# ─── Récords de los juegos de espera ────────────────────────────────────────
_JUEGOS = {"flappy", "corredor", "bits"}

def _nombre_kit(serie):
    return "TURIN-G-" + serie[-4:]

@app.route("/records/<juego>", methods=["GET"])
def records(juego):
    """Top 5 del juego entre todos los TURIN-G y el récord del kit que pregunta."""
    if not _app_autorizada():
        return jsonify({"ok": False, "error": "App no autorizada"}), 401
    if juego not in _JUEGOS:
        return jsonify({"ok": False, "error": "Juego desconocido"}), 400
    serie = normalizar_serie(request.args.get("serie", ""))
    with _db() as con:
        top = con.execute("SELECT serie, puntos FROM records WHERE juego=? ORDER BY puntos DESC, fecha LIMIT 5",
                          (juego,)).fetchall()
        mio = con.execute("SELECT puntos FROM records WHERE juego=? AND serie=?",
                          (juego, serie)).fetchone() if serie else None
    return jsonify({"ok": True, "mio": mio["puntos"] if mio else 0,
                    "top": [{"nombre": _nombre_kit(t["serie"]), "puntos": t["puntos"],
                             "soy_yo": t["serie"] == serie} for t in top]})

@app.route("/record", methods=["POST"])
def guardar_record():
    """Guarda el récord de un kit si supera el anterior."""
    if not _app_autorizada():
        return jsonify({"ok": False, "error": "App no autorizada"}), 401
    data = request.get_json() or {}
    serie = normalizar_serie(data.get("serie", ""))
    juego = data.get("juego")
    try:
        puntos = int(data.get("puntos"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Datos invalidos"}), 400
    if not serie or juego not in _JUEGOS or not (0 < puntos <= 5000) or _kit(serie) is None:
        return jsonify({"ok": False, "error": "Datos invalidos"}), 400
    with _db() as con:
        actual = con.execute("SELECT puntos FROM records WHERE serie=? AND juego=?", (serie, juego)).fetchone()
        if actual is None:
            con.execute("INSERT INTO records (serie, juego, puntos, fecha) VALUES (?,?,?,?)",
                        (serie, juego, puntos, _ahora()))
        elif puntos > actual["puntos"]:
            con.execute("UPDATE records SET puntos=?, fecha=? WHERE serie=? AND juego=?",
                        (puntos, _ahora(), serie, juego))
    return jsonify({"ok": True})


# ─── Galería de proyectos probados y sugerencias ───────────────────────────
@app.route("/galeria", methods=["GET"])
def galeria():
    """Proyectos probados listos para cargar (no gastan consultas)."""
    if not _app_autorizada():
        return jsonify({"ok": False, "error": "App no autorizada"}), 401
    with _db() as con:
        filas = con.execute("SELECT * FROM galeria WHERE activo=1 ORDER BY id").fetchall()
    return jsonify({"ok": True, "proyectos": [{"id": f["id"], "proyecto": json.loads(f["datos"])} for f in filas]})

@app.route("/sugerencia", methods=["POST"])
def sugerencia():
    """'¿Qué componente te gustaría que llegara?'"""
    if not _app_autorizada():
        return jsonify({"ok": False, "error": "App no autorizada"}), 401
    data = request.get_json() or {}
    serie = normalizar_serie(data.get("serie", ""))
    texto = (data.get("texto") or "").strip()[:300]
    if not serie or _kit(serie) is None:
        return jsonify({"ok": False, "error": "Conecta tu TURIN-G para mandar sugerencias"}), 403
    if len(texto) < 2:
        return jsonify({"ok": False, "error": "Escribe tu sugerencia"}), 400
    with _db() as con:
        hoy = con.execute("SELECT COUNT(*) FROM sugerencias WHERE serie=? AND fecha>=?",
                          (serie, _hoy())).fetchone()[0]
        if hoy >= 10:
            return jsonify({"ok": False, "error": "Ya mandaste muchas sugerencias hoy. ¡Gracias!"}), 429
        con.execute("INSERT INTO sugerencias (serie, texto, fecha) VALUES (?,?,?)", (serie, texto, _ahora()))
    return jsonify({"ok": True})


# ─── Página de administración ───────────────────────────────────────────────
_ADMIN_CSS = """<style>body{font-family:system-ui,sans-serif;background:#0d0221;color:#eee;max-width:980px;margin:auto;padding:16px}
h1,h2{color:#00e5ff}h2{margin-top:28px}input,button,textarea{font-size:15px;padding:7px;margin:3px 0;border-radius:6px;border:1px solid #00e5ff;background:#1a0b33;color:#eee}
button{cursor:pointer;color:#00e5ff}table{width:100%;border-collapse:collapse;margin-top:8px}td,th{border-bottom:1px solid #333;padding:6px;text-align:left;vertical-align:top}
.ok{color:#00e5ff}.err{color:#ff5252}form.caja{background:#1a0b33;padding:12px;border-radius:10px;margin:10px 0}
form.linea{display:inline;margin:0}small{color:#999}nav a{color:#d500f9;margin-right:14px}.barra{background:#00e5ff;height:10px;border-radius:5px}</style>"""

def _admin_ok():
    pw = os.environ.get("ADMIN_PASSWORD")
    a = request.authorization
    return bool(pw) and a is not None and a.password == pw

def _boton(accion, texto, **campos):
    ocultos = "".join(f'<input type="hidden" name="{k}" value="{html.escape(str(v))}">' for k, v in campos.items())
    return f'<form class="linea" method="post"><input type="hidden" name="accion" value="{accion}">{ocultos}<button>{texto}</button></form>'

def _admin_post():
    """Procesa los formularios de /admin. Regresa (mensaje, clase)."""
    f = request.form
    accion = f.get("accion", "kit")
    if accion == "kit":
        serie = normalizar_serie(f.get("serie", ""))
        try:
            cred = int(f.get("creditos", "0"))
        except ValueError:
            cred = None
        nota = (f.get("nota") or "").strip()[:200]
        if not serie or cred is None:
            return "Número de serie o créditos inválidos", "err"
        if _kit(serie) is None:
            with _db() as con:
                con.execute("INSERT INTO kits (serie, creditos, nota, creado) VALUES (?,?,?,?)",
                            (serie, 0, nota, _ahora()))
            _mover_creditos(serie, cred, "alta del kit" + (f" ({nota})" if nota else ""))
            return f"Kit {serie} registrado con {cred} créditos", "ok"
        if nota:
            with _db() as con:
                con.execute("UPDATE kits SET nota=? WHERE serie=?", (nota, serie))
        _mover_creditos(serie, cred, "recarga" + (f" ({nota})" if nota else ""))
        return f"Kit {serie}: {cred:+d} créditos (ahora {_kit(serie)['creditos']})", "ok"
    if accion == "componente":
        nombre = (f.get("nombre") or "").strip()[:60]
        puertos = (f.get("puertos") or "").strip()[:120]
        if not nombre or not puertos:
            return "Escribe el nombre y los conectores del componente", "err"
        with _db() as con:
            con.execute("""INSERT INTO componentes (nombre, puertos, activo) VALUES (?,?,1)
                           ON CONFLICT(nombre) DO UPDATE SET puertos=excluded.puertos, activo=1""", (nombre, puertos))
        return f"Componente {nombre} guardado. La IA ya lo puede usar.", "ok"
    if accion in ("comp_on", "comp_off"):
        with _db() as con:
            con.execute("UPDATE componentes SET activo=? WHERE id=?", (1 if accion == "comp_on" else 0, f.get("id")))
        return "Catálogo actualizado", "ok"
    if accion == "pines":
        with _db() as con:
            con.execute("INSERT OR REPLACE INTO ajustes (clave, valor) VALUES ('pines', ?)", ((f.get("pines") or "")[:3000],))
        return "Notas técnicas guardadas", "ok"
    if accion == "galeria_agregar":
        with _db() as con:
            v = con.execute("SELECT datos FROM versiones WHERE id=?", (f.get("version_id"),)).fetchone()
            if v is None:
                return "No se encontró esa versión", "err"
            d = json.loads(v["datos"])
            con.execute("INSERT INTO galeria (titulo, datos, creado) VALUES (?,?,?)",
                        (str(d.get("titulo", ""))[:120], v["datos"], _ahora()))
        return f"«{d.get('titulo', '')}» agregado a la galería", "ok"
    if accion == "galeria_quitar":
        with _db() as con:
            con.execute("UPDATE galeria SET activo=0 WHERE id=?", (f.get("id"),))
        return "Quitado de la galería", "ok"
    return "Acción desconocida", "err"

@app.route("/admin", methods=["GET", "POST"])
def admin():
    if not os.environ.get("ADMIN_PASSWORD"):
        return "Falta configurar ADMIN_PASSWORD en Railway", 503
    if not _admin_ok():
        return ("Contraseña requerida", 401, {"WWW-Authenticate": 'Basic realm="TURIN-G admin"'})
    msg, cls = _admin_post() if request.method == "POST" else ("", "ok")
    e = html.escape
    with _db() as con:
        kits = con.execute("SELECT * FROM kits ORDER BY creado DESC").fetchall()
        movs = con.execute("SELECT * FROM movimientos ORDER BY id DESC LIMIT 30").fetchall()
        comps = con.execute("SELECT * FROM componentes ORDER BY activo DESC, id").fetchall()
        gal = con.execute("SELECT * FROM galeria WHERE activo=1 ORDER BY id").fetchall()
        sugs = con.execute("SELECT * FROM sugerencias ORDER BY id DESC LIMIT 50").fetchall()
        n_proy = con.execute("SELECT COUNT(*) FROM proyectos").fetchone()[0]
        n_ver = con.execute("SELECT COUNT(*) FROM versiones").fetchone()[0]
        votos = con.execute("SELECT SUM(voto=1), SUM(voto=-1) FROM versiones").fetchone()
        ultimas = con.execute("""SELECT v.datos FROM versiones v JOIN
                   (SELECT proyecto_id, MAX(numero) m FROM versiones GROUP BY proyecto_id) u
                   ON v.proyecto_id=u.proyecto_id AND v.numero=u.m""").fetchall()
        buenos = con.execute("""SELECT v.id, v.numero, v.fecha, v.datos, p.serie, p.id AS pid FROM versiones v
                   JOIN proyectos p ON p.id=v.proyecto_id WHERE v.voto=1 ORDER BY v.id DESC LIMIT 50""").fetchall()

    # Componentes más usados (última versión de cada proyecto)
    uso = {}
    for u in ultimas:
        try:
            for c in json.loads(u["datos"]).get("componentes") or []:
                n = str(c.get("nombre") if isinstance(c, dict) else c).strip().upper()
                if n:
                    uso[n] = uso.get(n, 0) + 1
        except Exception:
            pass
    tope = max(uso.values()) if uso else 1
    filas_uso = "".join(
        f'<tr><td>{e(n)}</td><td style="width:50%"><div class="barra" style="width:{100 * c // tope}%"></div></td><td>{c}</td></tr>'
        for n, c in sorted(uso.items(), key=lambda x: -x[1])[:20]) or "<tr><td>Aún no hay proyectos</td></tr>"

    filas_kits = "".join(f"<tr><td>{e(k['serie'])}</td><td>{k['creditos']}</td><td>{e(k['nota'] or '')}</td><td>{e(k['creado'] or '')}</td></tr>" for k in kits)
    filas_movs = "".join(f"<tr><td>{e(m['fecha'])}</td><td>{e(m['serie'])}</td><td>{m['cambio']:+d}</td><td>{e(m['motivo'] or '')}</td></tr>" for m in movs)
    filas_comp = "".join(
        f"<tr><td>{'✅' if c['activo'] else '⛔'} {e(c['nombre'])}</td><td>{e(c['puertos'])}</td><td>"
        + (_boton("comp_off", "Desactivar", id=c["id"]) if c["activo"] else _boton("comp_on", "Activar", id=c["id"]))
        + "</td></tr>" for c in comps)
    en_galeria = {g["titulo"] for g in gal}
    filas_buenos = "".join(
        f"<tr><td>{e(json.loads(b['datos']).get('titulo', ''))} <small>v{b['numero']}</small></td><td>{e(_nombre_kit(b['serie']))}</td>"
        f"<td>{e(b['fecha'])}</td><td>"
        + ("<small>ya está</small>" if json.loads(b["datos"]).get("titulo") in en_galeria
           else _boton("galeria_agregar", "Agregar a galería", version_id=b["id"]))
        + "</td></tr>" for b in buenos) or "<tr><td>Todavía no hay proyectos con 👍</td></tr>"
    filas_gal = "".join(f"<tr><td>{e(g['titulo'])}</td><td>{_boton('galeria_quitar', 'Quitar', id=g['id'])}</td></tr>" for g in gal) \
        or "<tr><td>La galería está vacía</td></tr>"
    filas_sug = "".join(f"<tr><td>{e(sg['fecha'])}</td><td>{e(_nombre_kit(sg['serie']))}</td><td>{e(sg['texto'])}</td></tr>" for sg in sugs) \
        or "<tr><td>Sin sugerencias todavía</td></tr>"

    return f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>TURIN-G admin</title>{_ADMIN_CSS}</head><body>
<h1>TURIN-G · Administración</h1>
<nav><a href="#kits">Kits</a><a href="#estadisticas">Estadísticas</a><a href="#buenos">Proyectos 👍</a><a href="#galeria">Galería</a><a href="#catalogo">Catálogo</a><a href="#sugerencias">Sugerencias</a></nav>
<p class="{cls}">{e(msg)}</p>

<h2 id="kits">Kits y créditos ({len(kits)})</h2>
<form class="caja" method="post"><input type="hidden" name="accion" value="kit">
<input name="serie" placeholder="Número de serie (TG-...)" required style="width:240px">
<input name="creditos" type="number" placeholder="Créditos (+ o -)" required style="width:150px">
<input name="nota" placeholder="Nota (cliente, escuela...)" style="width:240px">
<button>Guardar</button><br><small>Si el kit no existe, se registra con esos créditos. Si existe, se suman (negativo para restar).</small></form>
<table><tr><th>Serie</th><th>Créditos</th><th>Nota</th><th>Registrado</th></tr>{filas_kits}</table>

<h2 id="estadisticas">Estadísticas</h2>
<p>Proyectos: <b>{n_proy}</b> · Versiones (con mejoras): <b>{n_ver}</b> · Funcionó 👍 <b>{votos[0] or 0}</b> · No funcionó 👎 <b>{votos[1] or 0}</b></p>
<h3>Componentes más usados</h3><table>{filas_uso}</table>

<h2 id="buenos">Proyectos que funcionaron 👍</h2>
<small>Pruébalos en tu TURIN-G y agrega los mejores a la galería (se cargan sin gastar consultas).</small>
<table><tr><th>Proyecto</th><th>Kit</th><th>Fecha</th><th></th></tr>{filas_buenos}</table>

<h2 id="galeria">Galería ({len(gal)})</h2><table>{filas_gal}</table>

<h2 id="catalogo">Catálogo de componentes</h2>
<small>La IA solo usa los componentes activos (✅). Para uno nuevo, escribe su nombre y sus conectores; para cambiar los conectores de uno existente, escribe el mismo nombre.</small>
<form class="caja" method="post"><input type="hidden" name="accion" value="componente">
<input name="nombre" placeholder="Nombre (ej. SERVO MOTOR)" required style="width:240px">
<input name="puertos" placeholder="Conectores (ej. Conector exclusivo: 10)" required style="width:380px">
<button>Guardar componente</button></form>
<table><tr><th>Componente</th><th>Conectores</th><th></th></tr>{filas_comp}</table>
<form class="caja" method="post"><input type="hidden" name="accion" value="pines">
<b>Notas técnicas para la IA (pines internos)</b><br>
<textarea name="pines" rows="5" style="width:100%">{e(_ajuste('pines', _PINES_INICIAL))}</textarea><br><button>Guardar notas</button></form>

<h2 id="sugerencias">¿Qué componentes quieren? ({len(sugs)})</h2>
<table><tr><th>Fecha (UTC)</th><th>Kit</th><th>Sugerencia</th></tr>{filas_sug}</table>

<h2>Últimos movimientos de créditos</h2>
<table><tr><th>Fecha (UTC)</th><th>Serie</th><th>Cambio</th><th>Motivo</th></tr>{filas_movs}</table>
</body></html>"""

# ─── Rutas ────────────────────────────────────────────────────────────────────

@app.route("/", methods=["GET"])
def index():
    return jsonify({"status": "TURIN-G Compile Server", "version": "3.0"})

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
