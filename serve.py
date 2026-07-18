#!/usr/bin/env python3
"""Servicio local del conversor de ficheros ("Convert to it!").

Lanza el conversor como servicio propio, accesible desde este equipo y desde
cualquier dispositivo de la red local:

    python serve.py                 # http://localhost:8688  y  http://<IP>:8688
    python serve.py --port 9000     # otro puerto
    python serve.py --no-browser    # no abrir el navegador al arrancar

Qué sirve:
  /            página de inicio propia (estilo oscuro de las utilidades)
  /convert/    la SPA del conversor (compilada en dist/ con `npm run build`;
               la conversión ocurre 100% EN EL NAVEGADOR, nada se sube)
  /files/...   descarga en streaming de los ficheros del puente (soporta Range)
  /api/...     puente de ficheros grandes: la subida se vuelca a disco en
               trozos de 1 MiB según llega (sin límite de tamaño y sin cargar
               el fichero en memoria), pensado para mover ficheros enormes
               entre dispositivos o acercarlos al conversor.

Sin dependencias: solo librería estándar (mismo patrón que downloader/webui.py).
Separación para tests: `sanitize_name`, `unique_path`, `parse_range`, `guess_mime`
y `resolve_static` son puros; el handler HTTP solo los cablea, y `create_server`
acepta rutas propias (dist/storage/landing) para poder testearlo con tmp dirs.
"""

import argparse
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlencode, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
DIST_DIR = os.path.join(ROOT, "dist")
STORAGE_DIR = os.path.join(ROOT, "storage")
LANDING_FILE = os.path.join(ROOT, "server", "index.html")

DEFAULT_PORT = 8688
CHUNK = 1024 * 1024          # 1 MiB: tamaño de trozo para subir/bajar en streaming
MAX_JSON_BODY = 1024 * 1024  # tope del cuerpo JSON de la API (no aplica a subidas)
AUTH_COOKIE = "fc_auth"      # cookie de sesión (HttpOnly + SameSite=Strict)
TOKEN_FILE = os.path.join(ROOT, ".auth_token")  # token generado (si no se pasa uno)

MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".wasm": "application/wasm",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".sf2": "application/octet-stream",
    ".data": "application/octet-stream",
    ".map": "application/json",
    ".txt": "text/plain; charset=utf-8",
}

# Nombres reservados en Windows (CON, PRN, AUX, NUL, COM1-9, LPT1-9).
_RESERVED_RE = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])($|\.)", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Funciones PURAS (testeables sin servidor)
# ---------------------------------------------------------------------------

def sanitize_name(name):
    """Nombre de fichero seguro: sin rutas, sin caracteres prohibidos, no vacío.

    Conserva la extensión y el texto legible; cualquier separador de ruta o
    carácter inválido en Windows se sustituye por '_'. Devuelve '' si no queda
    nada utilizable (el llamante debe rechazar la petición).
    """
    if not name:
        return ""
    # Solo el último componente de cualquier ruta que venga.
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip().strip(".")
    if not name or set(name) <= {"_", ".", " "}:
        return ""
    if _RESERVED_RE.match(name):
        name = "_" + name
    return name[:200]


def unique_path(directory, name):
    """Ruta libre en `directory` para `name`: si existe, añade ' (1)', ' (2)'..."""
    base, ext = os.path.splitext(name)
    candidate = os.path.join(directory, name)
    n = 1
    while os.path.exists(candidate):
        candidate = os.path.join(directory, f"{base} ({n}){ext}")
        n += 1
    return candidate


def parse_range(header, size):
    """'bytes=A-B' -> (inicio, fin_inclusive) dentro de `size`, o None si no aplica.

    Soporta 'bytes=A-', 'bytes=A-B' y 'bytes=-N' (últimos N). Devuelve None para
    cabeceras ausentes/mal formadas o rangos no satisfacibles.
    """
    if not header or size <= 0:
        return None
    m = re.match(r"^bytes=(\d*)-(\d*)$", header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None
    if not m.group(1):                      # bytes=-N  (últimos N bytes)
        length = int(m.group(2))
        if length == 0:
            return None
        start = max(0, size - length)
        return (start, size - 1)
    start = int(m.group(1))
    if start >= size:
        return None
    end = int(m.group(2)) if m.group(2) else size - 1
    return (start, min(end, size - 1))


def guess_mime(path):
    """MIME por extensión (los .wasm con MIME correcto son OBLIGATORIOS para la SPA)."""
    return MIME_TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream")


def resolve_static(dist_dir, url_path):
    """PURO: ruta bajo /convert/ -> fichero real dentro de dist/, o None.

    Reproduce el `try_files $uri $uri/ /convert/index.html` del nginx del docker:
    si la ruta no existe, devuelve index.html (SPA). Nunca escapa de dist/
    (protección contra '..').
    """
    rel = unquote(url_path).replace("\\", "/")
    rel = rel[len("/convert/"):] if rel.startswith("/convert/") else rel.lstrip("/")
    if ":" in rel:
        # Sin dos puntos: ni letras de unidad (C:) ni flujos NTFS (fich::$DATA).
        return None
    base = os.path.normpath(dist_dir)
    candidate = os.path.normpath(os.path.join(base, rel))
    # normpath ya resolvió los '..'; si se salió de dist/, fuera. commonpath (y
    # no startswith) para que un directorio hermano 'distX' no cuele.
    try:
        if os.path.commonpath([base, candidate]) != base:
            return None
    except ValueError:
        return None
    if os.path.isfile(candidate):
        return candidate
    index = os.path.join(dist_dir, "index.html")
    return index if os.path.isfile(index) else None


def local_ips():
    """IPs no-loopback de esta máquina (para anunciar las URL de acceso por red)."""
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))       # no envía nada: solo elige interfaz
            ips.append(s.getsockname()[0])
        finally:
            s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


# ---------------------------------------------------------------------------
# Conversión EN EL SERVIDOR (flujo 2: fichero subido -> ffmpeg nativo -> storage)
# ---------------------------------------------------------------------------
# El flujo 1 (la SPA de /convert/) es 100% en el navegador y no toca esto.
# Aquí el fichero YA está en storage/ (subido por streaming) y lo procesa el
# ffmpeg del sistema leyendo/escribiendo directamente en disco, así que no hay
# límite de tamaño ni consumo de RAM: sirve para vídeos enormes.

CONVERT_TARGETS = {
    "video": ["mp4", "mkv", "webm", "avi", "mov", "gif"],
    "audio": ["mp3", "wav", "flac", "m4a", "aac", "ogg", "opus"],
    "image": ["png", "jpg", "webp", "bmp"],
}
ALL_TARGETS = {t for group in CONVERT_TARGETS.values() for t in group}

# En Windows, sin esto cada ffmpeg abriría una ventana de consola bajo pythonw.
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_OUT_TIME_RE = re.compile(r"^out_time_ms=(\d+)")


def find_ffmpeg():
    """Ruta de ffmpeg ($FFMPEG_BINARY > PATH) o None si no hay."""
    override = os.environ.get("FFMPEG_BINARY")
    if override and os.path.isfile(override):
        return override
    return shutil.which("ffmpeg")


def find_ffprobe():
    override = os.environ.get("FFPROBE_BINARY")
    if override and os.path.isfile(override):
        return override
    return shutil.which("ffprobe")


class ConversionManager:
    """Cola de conversiones en el servidor (un ffmpeg a la vez, en orden).

    `ffmpeg_cmd`/`ffprobe_cmd` son listas-prefijo de comando inyectables (los
    tests pasan un stub en Python); por defecto se resuelven del sistema.
    """

    def __init__(self, storage_dir, ffmpeg_cmd=None, ffprobe_cmd=None):
        self.storage_dir = storage_dir
        # Los convertidos van a storage/outputs/: NO aparecen en el listado
        # principal (solo como descarga del trabajo o vía "Importar del servidor").
        self.outputs_dir = os.path.join(storage_dir, "outputs")
        ffmpeg = find_ffmpeg()
        ffprobe = find_ffprobe()
        self.ffmpeg = ffmpeg_cmd if ffmpeg_cmd is not None else ([ffmpeg] if ffmpeg else None)
        self.ffprobe = ffprobe_cmd if ffprobe_cmd is not None else ([ffprobe] if ffprobe else None)
        self.jobs = {}                # id -> dict (estado visible por la API)
        self.order = []               # ids en orden de creación
        self._queue = queue.Queue()
        self._lock = threading.Lock()
        self._proc = None             # ffmpeg en marcha (para cancelar)
        self._worker_started = False

    @property
    def available(self):
        return self.ffmpeg is not None

    def _ensure_worker(self):
        with self._lock:
            if not self._worker_started:
                threading.Thread(target=self._worker, daemon=True).start()
                self._worker_started = True

    def enqueue(self, name, target):
        """Valida y encola una conversión. Devuelve (job|None, error|None)."""
        if not self.available:
            return None, "No hay ffmpeg en el servidor (instálalo o define FFMPEG_BINARY)."
        target = str(target).lower().lstrip(".")
        if target not in ALL_TARGETS:
            return None, f"Formato de destino no soportado: {target}"
        raw = str(name).replace("\\", "/")
        subdir = "outputs/" if raw.startswith("outputs/") else ""
        clean = sanitize_name(raw)
        src = (os.path.join(self.storage_dir, subdir, clean) if clean else None)
        if not clean or not os.path.isfile(src):
            return None, f"No existe en el servidor: {name}"
        base = os.path.splitext(clean)[0]
        job = {
            "id": uuid.uuid4().hex[:12],
            "name": clean,
            "target": target,
            "state": "queued",        # queued | running | done | error | cancelled
            "percent": None,
            "output": None,
            "error": None,
        }
        with self._lock:
            self.jobs[job["id"]] = job
            self.order.append(job["id"])
        self._queue.put((job, src, base))
        self._ensure_worker()
        return job, None

    def cancel(self, job_id):
        with self._lock:
            job = self.jobs.get(job_id)
            if job is None:
                return False
            if job["state"] == "queued":
                job["state"] = "cancelled"
                return True
            if job["state"] == "running" and self._proc is not None:
                job["state"] = "cancelled"
                try:
                    self._proc.terminate()
                except OSError:
                    pass
                return True
        return False

    def snapshot(self):
        with self._lock:
            return [dict(self.jobs[i]) for i in self.order[-50:]]

    # -- worker (hilo único: las conversiones van en orden) -----------------
    def _worker(self):
        while True:
            job, src, base = self._queue.get()
            if job["state"] == "cancelled":
                continue
            job["state"] = "running"
            try:
                self._run_job(job, src, base)
            except Exception as e:  # noqa: BLE001 - queda en el job
                if job["state"] != "cancelled":
                    job["state"] = "error"
                    job["error"] = str(e)

    def _duration_of(self, src):
        """Duración en segundos vía ffprobe, o None (para el % de progreso)."""
        if not self.ffprobe:
            return None
        try:
            out = subprocess.run(
                self.ffprobe + ["-v", "error", "-show_entries", "format=duration",
                                "-of", "default=nw=1:nk=1", src],
                capture_output=True, text=True, timeout=30, creationflags=_NO_WINDOW)
            return float(out.stdout.strip())
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None

    def _run_job(self, job, src, base):
        os.makedirs(self.outputs_dir, exist_ok=True)
        out_path = unique_path(self.outputs_dir, f"{base}.{job['target']}")
        duration = self._duration_of(src)
        command = self.ffmpeg + ["-y", "-i", src, "-progress", "pipe:1",
                                 "-nostats", "-loglevel", "error", out_path]
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace",
                                creationflags=_NO_WINDOW)
        with self._lock:
            self._proc = proc
        try:
            for line in proc.stdout:           # líneas clave=valor de -progress
                m = _OUT_TIME_RE.match(line.strip())
                if m and duration:
                    done_s = int(m.group(1)) / 1_000_000   # out_time_ms va en µs
                    job["percent"] = max(0.0, min(100.0, done_s / duration * 100))
            stderr = proc.stderr.read()
            retcode = proc.wait()
        finally:
            with self._lock:
                self._proc = None
        if job["state"] == "cancelled" or retcode != 0:
            try:
                os.remove(out_path)
            except OSError:
                pass
            if job["state"] != "cancelled":
                job["state"] = "error"
                job["error"] = (stderr or f"ffmpeg terminó con código {retcode}").strip()[:500]
            return
        job["percent"] = 100.0
        job["output"] = "outputs/" + os.path.basename(out_path)
        job["state"] = "done"


# ---------------------------------------------------------------------------
# Servidor
# ---------------------------------------------------------------------------

def create_server(host="0.0.0.0", port=DEFAULT_PORT, dist_dir=DIST_DIR,
                  storage_dir=STORAGE_DIR, landing_file=LANDING_FILE,
                  ffmpeg_cmd=None, ffprobe_cmd=None, cross_origin_isolation=True,
                  token=None, secure_cookie=False):
    """Construye el ThreadingHTTPServer con las rutas dadas (inyectables en tests).

    `token`: si no es None, TODAS las peticiones exigen autenticación (cookie
    HttpOnly+SameSite=Strict, `Authorization: Bearer` o `X-Auth-Token`); la
    cookie se obtiene visitando cualquier URL con `?token=<token>`. SameSite
    Strict hace además de defensa CSRF/DNS-rebinding: una página de otro
    origen no puede adjuntar la cookie. `secure_cookie` añade `Secure` (TLS).
    """
    os.makedirs(storage_dir, exist_ok=True)
    # Temporales de subidas que quedaron a medias en un arranque anterior.
    try:
        for fn in os.listdir(storage_dir):
            if fn.startswith(".subiendo-") and fn.endswith(".tmp"):
                try:
                    os.remove(os.path.join(storage_dir, fn))
                except OSError:
                    pass
    except OSError:
        pass
    converter = ConversionManager(storage_dir, ffmpeg_cmd=ffmpeg_cmd,
                                  ffprobe_cmd=ffprobe_cmd)

    def _scan_files(directory):
        """Ficheros de `directory` ordenados por fecha ASCENDENTE (los nuevos al
        final, para que el listado mantenga un orden estable al añadir)."""
        files = []
        try:
            with os.scandir(directory) as it:
                for e in it:
                    if e.is_file() and not e.name.startswith("."):
                        st = e.stat()
                        files.append({"name": e.name, "size": st.st_size,
                                      "mtime": int(st.st_mtime)})
        except OSError:
            pass
        files.sort(key=lambda x: (x["mtime"], x["name"]))
        return files

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 120                 # corta conexiones colgadas (slowloris)

        def log_message(self, *args):
            pass

        # -- helpers --------------------------------------------------------
        def _json(self, payload, status=200):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        # -- autenticación ---------------------------------------------------
        def _supplied_token(self):
            """Token que trae la petición (Bearer, X-Auth-Token o cookie), o None."""
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                return auth[len("Bearer "):].strip()
            header = self.headers.get("X-Auth-Token")
            if header:
                return header.strip()
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == AUTH_COOKIE and v:
                    return v
            return None

        def _authorized(self):
            if token is None:
                return True
            supplied = self._supplied_token()
            return supplied is not None and hmac.compare_digest(supplied, token)

        def _auth_cookie_header(self):
            flags = "; Secure" if secure_cookie else ""
            return (f"{AUTH_COOKIE}={token}; Path=/; HttpOnly; "
                    f"SameSite=Strict; Max-Age=31536000{flags}")

        def _try_token_login(self, url, query):
            """Si viene `?token=` válido: cookie + redirección sin el token en la
            URL (para que no se quede en marcadores/historial compartido).
            Devuelve True si respondió (login o token erróneo)."""
            qtok = (query.get("token") or [None])[0]
            if token is None or qtok is None:
                return False
            if not hmac.compare_digest(qtok, token):
                self._deny()
                return True
            rest = urlencode([(k, v) for k, vs in query.items()
                              if k != "token" for v in vs])
            self.send_response(303)
            self.send_header("Location", url.path + (f"?{rest}" if rest else ""))
            self.send_header("Set-Cookie", self._auth_cookie_header())
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True

        def _deny(self):
            """401. JSON para la API; formulario de acceso para el navegador.
            Cierra la conexión: así nunca se lee el cuerpo de peticiones no
            autenticadas (nadie puede hacernos tragar gigas sin token)."""
            self.close_connection = True
            if self.path.startswith("/api/") or self.command != "GET":
                self._json({"error": "No autorizado: falta el token de acceso "
                                     "(cabecera 'Authorization: Bearer <token>' "
                                     "o visita la web con ?token=<token>)"}, 401)
                return
            body = ("<!doctype html><html lang='es'><meta charset='utf-8'>"
                    "<meta name='viewport' content='width=device-width, initial-scale=1'>"
                    "<title>Acceso — conversor de ficheros</title>"
                    "<body style=\"font-family:system-ui,sans-serif;background:#0a0c11;"
                    "color:#dfe6f3;display:flex;min-height:100vh;align-items:center;"
                    "justify-content:center;margin:0\">"
                    "<form method='get' action='/' style=\"background:#101014;"
                    "border:1px solid rgb(255 255 255 / 0.1);border-radius:16px;"
                    "padding:2rem;display:flex;flex-direction:column;gap:1rem;"
                    "max-width:22rem\">"
                    "<h1 style='font-size:1.1rem;margin:0'>Conversor de ficheros</h1>"
                    "<p style='font-size:0.85rem;color:#8fa3c8;margin:0'>Este servicio "
                    "es privado. Introduce el token de acceso (se muestra al arrancar "
                    "el servidor).</p>"
                    "<input name='token' autofocus autocomplete='off' "
                    "style=\"background:#0e1118;border:1px solid #1c2234;color:#dfe6f3;"
                    "border-radius:8px;padding:0.55rem 0.8rem;font:inherit\">"
                    "<button style=\"background:#6366f1;color:#fff;border:0;"
                    "border-radius:10px;padding:0.55rem;font:inherit;font-weight:600;"
                    "cursor:pointer\">Entrar</button></form>").encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_file(self, path, download_name=None, cacheable=False,
                       isolate=False):
            """Sirve `path` en streaming, con soporte de Range (descargas grandes).

            Devuelve True SOLO si se envió el fichero completo (GET 200 con todo
            el cuerpo escrito): es lo que necesita "descargar y eliminar" para
            no borrar nada tras un HEAD, un 304, un Range o un corte de conexión.
            """
            try:
                st = os.stat(path)
                size = st.st_size
                f = open(path, "rb")
            except OSError:
                self._json({"error": "No encontrado"}, 404)
                return False
            # ETag por tamaño+fecha: los motores WASM (que no llevan hash en el
            # nombre) solo se descargan la PRIMERA vez; después el navegador
            # revalida y recibe un 304 sin cuerpo.
            etag = f'"{size:x}-{int(st.st_mtime):x}"'
            if self.headers.get("If-None-Match") == etag:
                f.close()
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False
            with f:
                rng = parse_range(self.headers.get("Range"), size)
                if rng:
                    start, end = rng
                    length = end - start + 1
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    f.seek(start)
                else:
                    start, length = 0, size
                    self.send_response(200)
                self.send_header("Content-Type", guess_mime(path))
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", etag)
                self.send_header("X-Content-Type-Options", "nosniff")
                if isolate:
                    # Aislamiento cross-origin (SharedArrayBuffer): habilita el
                    # núcleo MULTIHILO de ffmpeg.wasm en /convert/.
                    self.send_header("Cross-Origin-Opener-Policy", "same-origin")
                    self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
                if download_name:
                    self.send_header("Content-Disposition",
                                     f'attachment; filename="{download_name}"')
                if cacheable and re.search(r"-[\w]{8,}\.\w+$", os.path.basename(path)):
                    # Solo los assets con hash en el nombre son inmutables.
                    self.send_header("Cache-Control", "public, max-age=31536000, immutable")
                else:
                    self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                if self.command == "HEAD":
                    return False
                remaining = length
                try:
                    while remaining > 0:
                        chunk = f.read(min(CHUNK, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                except OSError:      # el cliente cortó la descarga
                    return False
                return rng is None and remaining == 0

        def _read_body_json(self):
            """Cuerpo JSON de la petición, o {} si falta, es enorme o está mal formado."""
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                if length > MAX_JSON_BODY:
                    self.close_connection = True   # no tragarse un cuerpo gigante
                    return {}
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return {}

        def _storage_path(self, raw_name):
            """Nombre pedido -> ruta real dentro de storage/, o None si es inválido.

            Admite el prefijo "outputs/" (la subcarpeta de convertidos); el resto
            del nombre se sanea igual que siempre (sin rutas ni traversal).
            """
            raw = unquote(raw_name).replace("\\", "/")
            base = storage_dir
            if raw.startswith("outputs/"):
                base = os.path.join(storage_dir, "outputs")
                raw = raw[len("outputs/"):]
            name = sanitize_name(raw)
            if not name:
                return None
            root = os.path.normpath(storage_dir)
            path = os.path.normpath(os.path.join(base, name))
            # commonpath y no startswith: un hermano 'storageX' no debe colar.
            try:
                if os.path.commonpath([root, path]) != root:
                    return None
            except ValueError:
                return None
            return path

        # -- GET / HEAD -----------------------------------------------------
        def do_GET(self):
            url = urlparse(self.path)
            query = parse_qs(url.query)
            route = url.path

            if self._try_token_login(url, query):
                return
            if not self._authorized():
                self._deny()
                return

            if route == "/" or route == "/index.html":
                self._send_file(landing_file)
            elif route == "/convert" :
                self.send_response(302)
                self.send_header("Location", "/convert/")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif route.startswith("/convert/"):
                path = resolve_static(dist_dir, route)
                if path is None:
                    self._json({"error": "El conversor no está compilado. "
                                         "Ejecuta: npm install && npm run build"}, 503)
                else:
                    self._send_file(path, cacheable=True,
                                    isolate=cross_origin_isolation)
            elif route.startswith("/files/"):
                path = self._storage_path(route[len("/files/"):])
                if path is None or not os.path.isfile(path):
                    self._json({"error": "No encontrado"}, 404)
                else:
                    # ?then=delete ("descargar y eliminar"): el fichero se borra
                    # SOLO cuando la descarga completa terminó bien.
                    sent = self._send_file(path, download_name=os.path.basename(path))
                    if sent and query.get("then", [""])[0] == "delete":
                        try:
                            os.remove(path)
                        except OSError:
                            pass
            elif route == "/api/list":
                self._json({"files": _scan_files(storage_dir)})
            elif route == "/api/list-outputs":
                self._json({"files": _scan_files(converter.outputs_dir)})
            elif route == "/api/info":
                self._json({
                    "converter_built": os.path.isfile(os.path.join(dist_dir, "index.html")),
                    "storage_dir": storage_dir,
                    "port": port,
                    "ips": local_ips(),
                    "server_convert": converter.available,
                    # Solo llega a clientes YA autenticados; la página lo usa
                    # para enseñar la URL de acceso para otros dispositivos.
                    "auth": token is not None,
                    "token": token,
                })
            elif route == "/api/convert/info":
                self._json({"available": converter.available,
                            "targets": CONVERT_TARGETS})
            elif route == "/api/jobs":
                self._json({"jobs": converter.snapshot()})
            elif route == "/favicon.ico":
                fav = os.path.join(ROOT, "favicon.ico")
                if os.path.isfile(fav):
                    self._send_file(fav)
                else:
                    self._json({"error": "No encontrado"}, 404)
            else:
                self._json({"error": "No encontrado"}, 404)

        do_HEAD = do_GET

        # -- POST -----------------------------------------------------------
        def do_POST(self):
            url = urlparse(self.path)
            route = url.path

            if not self._authorized():
                self._deny()      # cierra la conexión: el cuerpo NO se lee
                return

            if route == "/api/upload":
                self._handle_upload(parse_qs(url.query))
            elif route == "/api/convert":
                data = self._read_body_json()
                names = data.get("names") or []
                target = data.get("target") or ""
                if not isinstance(names, list) or not names:
                    self._json({"error": "Indica al menos un fichero"}, 400)
                    return
                jobs, errors = [], []
                for name in names:
                    job, error = converter.enqueue(str(name), target)
                    if job:
                        jobs.append(job)
                    else:
                        errors.append(error)
                status = 200 if jobs else 400
                self._json({"jobs": jobs, "errors": errors}, status)
            elif route == "/api/jobs/cancel":
                data = self._read_body_json()
                ok = converter.cancel(str(data.get("id", "")))
                self._json({"ok": ok}, 200 if ok else 404)
            elif route == "/api/import":
                # Mueve convertidos de storage/outputs/ al listado principal.
                data = self._read_body_json()
                names = data.get("names") or []
                imported, errors = [], []
                for raw in names if isinstance(names, list) else []:
                    name = sanitize_name(str(raw))
                    src = os.path.join(converter.outputs_dir, name) if name else None
                    if not name or not os.path.isfile(src):
                        errors.append(f"No existe en outputs: {raw}")
                        continue
                    dest = unique_path(storage_dir, name)
                    try:
                        os.replace(src, dest)
                        imported.append(os.path.basename(dest))
                    except OSError as e:
                        errors.append(f"No se pudo importar {name}: {e}")
                status = 200 if imported or not errors else 400
                self._json({"imported": imported, "errors": errors}, status)
            elif route == "/api/delete":
                data = self._read_body_json()
                path = self._storage_path(str(data.get("name", "")))
                if path is None or not os.path.isfile(path):
                    self._json({"error": "No encontrado"}, 404)
                    return
                try:
                    os.remove(path)
                    self._json({"ok": True})
                except OSError as e:
                    self._json({"error": f"No se pudo borrar: {e}"}, 500)
            else:
                self._json({"error": "No encontrado"}, 404)

        def _handle_upload(self, query):
            """Vuelca el cuerpo a disco en trozos según llega (SIN límite de tamaño).

            El navegador envía el fichero como cuerpo crudo (fetch/XHR con un File
            lo lee del disco en streaming, no lo carga entero en memoria), y aquí
            se escribe a un temporal que se renombra al final: nunca hay más de
            1 MiB del fichero en memoria en el servidor.
            """
            raw_name = (query.get("name") or [""])[0]
            name = sanitize_name(unquote(raw_name))
            if not name:
                self._json({"error": "Nombre de fichero inválido"}, 400)
                return
            length_header = self.headers.get("Content-Length")
            if length_header is None:
                # http.server no descodifica 'Transfer-Encoding: chunked'; los
                # navegadores siempre mandan Content-Length con un File/Blob.
                self._json({"error": "Falta Content-Length"}, 411)
                return
            try:
                remaining = int(length_header)
            except ValueError:
                self._json({"error": "Content-Length inválido"}, 400)
                return

            tmp_path = os.path.join(storage_dir, f".subiendo-{uuid.uuid4().hex}.tmp")
            received = 0
            try:
                with open(tmp_path, "wb") as out:
                    while remaining > 0:
                        chunk = self.rfile.read(min(CHUNK, remaining))
                        if not chunk:
                            raise ConnectionError("Conexión cortada durante la subida")
                        out.write(chunk)
                        received += len(chunk)
                        remaining -= len(chunk)
                final_path = unique_path(storage_dir, name)
                os.replace(tmp_path, final_path)
            except (OSError, ConnectionError) as e:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
                self._json({"error": f"Subida fallida: {e}"}, 500)
                return
            self._json({"ok": True, "name": os.path.basename(final_path),
                        "size": received})

    server = ThreadingHTTPServer((host, port), Handler)
    return server


def resolve_token(cli_token=None, no_auth=False, token_file=TOKEN_FILE):
    """Token efectivo: --token > $FILE_CONVERTER_TOKEN > fichero persistente
    (que se genera la primera vez). None solo con --no-auth explícito."""
    if no_auth:
        return None
    tok = cli_token or os.environ.get("FILE_CONVERTER_TOKEN")
    if tok:
        return tok.strip()
    try:
        with open(token_file, "r", encoding="utf-8") as f:
            tok = f.read().strip()
        if tok:
            return tok
    except OSError:
        pass
    tok = secrets.token_urlsafe(24)
    with open(token_file, "w", encoding="utf-8") as f:
        f.write(tok + "\n")
    return tok


def main(argv=None):
    parser = argparse.ArgumentParser(description="Servicio local del conversor de ficheros")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--host", default="0.0.0.0",
                        help="interfaz de escucha (0.0.0.0 = localhost + red local)")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--token", default=None,
                        help="token de acceso (por defecto: $FILE_CONVERTER_TOKEN "
                             "o uno generado y guardado en .auth_token)")
    parser.add_argument("--no-auth", action="store_true",
                        help="SIN autenticación: solo para redes 100%% de confianza; "
                             "jamás con el puerto expuesto a internet")
    parser.add_argument("--certfile", default=None,
                        help="certificado TLS (PEM): sirve por https:// en vez de http://")
    parser.add_argument("--keyfile", default=None,
                        help="clave privada del certificado TLS (PEM)")
    args = parser.parse_args(argv)

    token = resolve_token(args.token, args.no_auth)
    use_tls = bool(args.certfile)
    try:
        server = create_server(host=args.host, port=args.port, token=token,
                               secure_cookie=use_tls)
        if use_tls:
            import ssl
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(args.certfile, args.keyfile)
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
    except OSError as e:
        print(f"[error] No se pudo abrir {args.host}:{args.port}: {e}")
        print(f"        Prueba con otro puerto: python serve.py --port {args.port + 1}")
        return 1

    scheme = "https" if use_tls else "http"
    suffix = f"/?token={token}" if token else "/"
    built = os.path.isfile(os.path.join(DIST_DIR, "index.html"))
    print("Servicio de conversión de ficheros")
    print(f"  Local:   {scheme}://localhost:{args.port}{suffix}")
    for ip in local_ips():
        print(f"  Red:     {scheme}://{ip}:{args.port}{suffix}")
    if token:
        print(f"  Acceso protegido por token (guardado en {TOKEN_FILE})")
        print("  Cada dispositivo debe entrar una vez con ?token=… (queda una cookie)")
    else:
        print("  [AVISO] Autenticación DESACTIVADA (--no-auth): cualquiera con "
              "acceso de red puede subir, borrar y convertir ficheros.")
    if not use_tls and args.host == "0.0.0.0":
        print("  [nota] Sin TLS: para acceso desde fuera de casa usa una VPN "
              "(Tailscale/WireGuard) o un túnel con HTTPS; no abras el puerto tal cual.")
    if not built:
        print("  [aviso] El conversor no está compilado (falta dist/).")
        print("          Ejecuta: npm install && npm run build")
    ffmpeg = find_ffmpeg()
    if ffmpeg:
        print(f"  Conversión en servidor: ffmpeg disponible ({ffmpeg})")
    else:
        print("  [aviso] Sin ffmpeg en el servidor: la conversión remota queda "
              "desactivada (la conversión en el navegador funciona igual).")
    print("  Ctrl+C para salir")
    if not args.no_browser:
        threading.Timer(0.4, webbrowser.open,
                        args=(f"{scheme}://localhost:{args.port}{suffix}",)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nCerrando…")
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
