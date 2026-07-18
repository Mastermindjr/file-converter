"""Pruebas del servicio local (serve.py): funciones puras + servidor real.

Los tests de servidor levantan `create_server` en 127.0.0.1 con puerto 0 (el SO
elige uno libre) y directorios temporales, así que no tocan dist/ ni storage/
reales y no necesitan red externa.

Ejecutar:  python -m pytest test_serve.py -q
"""

import http.client
import json
import os
import sys
import threading
import time

import pytest

from serve import (
    ALL_TARGETS,
    CONVERT_TARGETS,
    create_server,
    guess_mime,
    parse_range,
    resolve_static,
    sanitize_name,
    unique_path,
)


# ---------------------------------------------------------------------------
# sanitize_name (unitario, puro)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("video.mp4", "video.mp4"),
    ("  con espacios .txt", "con espacios .txt"),
    ("../../etc/passwd", "passwd"),
    ("..\\..\\windows\\system32\\cmd.exe", "cmd.exe"),
    ("a/b/c.txt", "c.txt"),
    ('mal<>:"|?*.txt', "mal_______.txt"),
    ("nul.txt", "_nul.txt"),               # reservado en Windows
    ("COM1", "_COM1"),
    ("...", ""),                            # nada utilizable
    ("", ""),
    ("____", ""),
])
def test_sanitize_name(raw, expected):
    assert sanitize_name(raw) == expected


def test_sanitize_name_recorta_longitud():
    assert len(sanitize_name("x" * 500 + ".txt")) == 200


# ---------------------------------------------------------------------------
# unique_path
# ---------------------------------------------------------------------------

def test_unique_path_sin_colision(tmp_path):
    assert unique_path(str(tmp_path), "a.txt") == str(tmp_path / "a.txt")


def test_unique_path_renombra_colisiones(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    (tmp_path / "a (1).txt").write_text("x")
    assert unique_path(str(tmp_path), "a.txt") == str(tmp_path / "a (2).txt")


# ---------------------------------------------------------------------------
# parse_range
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("header,size,expected", [
    ("bytes=0-99", 1000, (0, 99)),
    ("bytes=500-", 1000, (500, 999)),
    ("bytes=-100", 1000, (900, 999)),
    ("bytes=0-5000", 1000, (0, 999)),      # fin más allá del fichero -> se recorta
    ("bytes=1000-", 1000, None),            # inicio fuera -> no satisfacible
    ("bytes=-0", 1000, None),
    ("bytes=a-b", 1000, None),
    ("", 1000, None),
    (None, 1000, None),
    ("bytes=0-10", 0, None),                # fichero vacío
])
def test_parse_range(header, size, expected):
    assert parse_range(header, size) == expected


# ---------------------------------------------------------------------------
# guess_mime / resolve_static
# ---------------------------------------------------------------------------

def test_mime_wasm_y_js():
    # El MIME de .wasm es obligatorio para que el navegador compile en streaming.
    assert guess_mime("x/ffmpeg-core.wasm") == "application/wasm"
    assert guess_mime("a.mjs").startswith("text/javascript")
    assert guess_mime("desconocido.zzz") == "application/octet-stream"


def test_resolve_static_spa_fallback(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>", encoding="utf-8")
    (dist / "app.js").write_text("//", encoding="utf-8")
    assert resolve_static(str(dist), "/convert/app.js") == str(dist / "app.js")
    # Ruta inexistente -> index.html (SPA), como el try_files de nginx.
    assert resolve_static(str(dist), "/convert/lo-que-sea") == str(dist / "index.html")


def test_resolve_static_no_escapa_de_dist(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>", encoding="utf-8")
    (tmp_path / "secreto.txt").write_text("no", encoding="utf-8")
    resolved = resolve_static(str(dist), "/convert/../secreto.txt")
    assert resolved != str(tmp_path / "secreto.txt")


def test_resolve_static_sin_build(tmp_path):
    assert resolve_static(str(tmp_path / "no-dist"), "/convert/") is None


# ---------------------------------------------------------------------------
# Servidor real (integración, en 127.0.0.1 con puerto efímero)
# ---------------------------------------------------------------------------

@pytest.fixture()
def servidor(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
    (dist / "app.wasm").write_bytes(b"\x00asm")
    landing = tmp_path / "landing.html"
    landing.write_text("<html>LANDING</html>", encoding="utf-8")
    storage = tmp_path / "storage"

    server = create_server(host="127.0.0.1", port=0, dist_dir=str(dist),
                           storage_dir=str(storage), landing_file=str(landing))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, str(storage)
    server.shutdown()
    server.server_close()


def _request(server, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp, data


def test_landing_y_spa(servidor):
    server, _ = servidor
    resp, data = _request(server, "GET", "/")
    assert resp.status == 200 and b"LANDING" in data
    resp, data = _request(server, "GET", "/convert/")
    assert resp.status == 200 and b"SPA" in data
    # Fallback SPA para rutas internas.
    resp, data = _request(server, "GET", "/convert/ruta/interna")
    assert resp.status == 200 and b"SPA" in data
    # /convert sin barra redirige.
    resp, _ = _request(server, "GET", "/convert")
    assert resp.status == 302 and resp.getheader("Location") == "/convert/"
    # Con query string (?load=<fichero del puente>) también sirve la SPA.
    resp, data = _request(server, "GET", "/convert/?load=video.mp4")
    assert resp.status == 200 and b"SPA" in data


def test_mime_wasm_servido(servidor):
    server, _ = servidor
    resp, _ = _request(server, "GET", "/convert/app.wasm")
    assert resp.status == 200
    assert resp.getheader("Content-Type") == "application/wasm"


def test_subida_streaming_y_descarga(servidor):
    server, storage = servidor
    payload = os.urandom(3 * 1024 * 1024 + 123)     # 3 MiB no alineados
    resp, data = _request(server, "POST", "/api/upload?name=grande.bin",
                          body=payload,
                          headers={"Content-Length": str(len(payload))})
    out = json.loads(data)
    assert resp.status == 200 and out["ok"] and out["size"] == len(payload)
    # En disco, intacto.
    with open(os.path.join(storage, "grande.bin"), "rb") as f:
        assert f.read() == payload
    # Descarga completa en streaming.
    resp, data = _request(server, "GET", "/files/grande.bin")
    assert resp.status == 200 and data == payload
    assert resp.getheader("Accept-Ranges") == "bytes"
    # No quedan temporales de subida.
    assert not [n for n in os.listdir(storage) if n.endswith(".tmp")]


def test_descarga_con_range(servidor):
    server, storage = servidor
    os.makedirs(storage, exist_ok=True)
    with open(os.path.join(storage, "r.bin"), "wb") as f:
        f.write(bytes(range(256)))
    resp, data = _request(server, "GET", "/files/r.bin",
                          headers={"Range": "bytes=10-19"})
    assert resp.status == 206
    assert data == bytes(range(10, 20))
    assert resp.getheader("Content-Range") == "bytes 10-19/256"


def test_subida_nombre_conflictivo_no_pisa(servidor):
    server, storage = servidor
    for _ in range(2):
        _request(server, "POST", "/api/upload?name=dup.txt", body=b"hola",
                 headers={"Content-Length": "4"})
    names = sorted(os.listdir(storage))
    assert names == ["dup (1).txt", "dup.txt"]


def test_subida_nombre_invalido(servidor):
    server, _ = servidor
    resp, _ = _request(server, "POST", "/api/upload?name=...", body=b"x",
                       headers={"Content-Length": "1"})
    assert resp.status == 400


def test_subida_traversal_queda_en_storage(servidor):
    server, storage = servidor
    resp, data = _request(server, "POST",
                          "/api/upload?name=..%2F..%2Fmalo.txt", body=b"x",
                          headers={"Content-Length": "1"})
    assert resp.status == 200
    assert json.loads(data)["name"] == "malo.txt"
    assert os.listdir(storage) == ["malo.txt"]


def test_descarga_traversal_denegada(servidor):
    server, _ = servidor
    resp, _ = _request(server, "GET", "/files/..%2Flanding.html")
    assert resp.status == 404


def test_listado_y_borrado(servidor):
    server, storage = servidor
    _request(server, "POST", "/api/upload?name=uno.txt", body=b"abc",
             headers={"Content-Length": "3"})
    resp, data = _request(server, "GET", "/api/list")
    files = json.loads(data)["files"]
    assert [f["name"] for f in files] == ["uno.txt"]
    assert files[0]["size"] == 3

    body = json.dumps({"name": "uno.txt"}).encode()
    resp, data = _request(server, "POST", "/api/delete", body=body,
                          headers={"Content-Length": str(len(body)),
                                   "Content-Type": "application/json"})
    assert json.loads(data)["ok"]
    assert os.listdir(storage) == []


def test_delete_traversal_denegado(servidor, tmp_path):
    server, _ = servidor
    body = json.dumps({"name": "../landing.html"}).encode()
    resp, _ = _request(server, "POST", "/api/delete", body=body,
                       headers={"Content-Length": str(len(body))})
    assert resp.status == 404
    assert (tmp_path / "landing.html").exists()


def test_info(servidor):
    server, _ = servidor
    resp, data = _request(server, "GET", "/api/info")
    info = json.loads(data)
    assert resp.status == 200 and info["converter_built"] is True


def test_descargar_y_eliminar(servidor):
    """?then=delete borra el fichero SOLO tras una descarga completa con éxito."""
    server, storage = servidor
    os.makedirs(storage, exist_ok=True)
    with open(os.path.join(storage, "d.bin"), "wb") as f:
        f.write(b"datos")
    # HEAD no borra.
    resp, _ = _request(server, "HEAD", "/files/d.bin?then=delete")
    assert resp.status == 200
    assert os.path.isfile(os.path.join(storage, "d.bin"))
    # Range (parcial) no borra.
    resp, _ = _request(server, "GET", "/files/d.bin?then=delete",
                       headers={"Range": "bytes=0-1"})
    assert resp.status == 206
    assert os.path.isfile(os.path.join(storage, "d.bin"))
    # Descarga completa: entrega el contenido y luego borra. (El borrado ocurre
    # en el hilo del servidor justo tras enviar el cuerpo: esperar un poco.)
    resp, data = _request(server, "GET", "/files/d.bin?then=delete")
    assert resp.status == 200 and data == b"datos"
    for _ in range(100):
        if not os.path.isfile(os.path.join(storage, "d.bin")):
            break
        time.sleep(0.05)
    assert not os.path.isfile(os.path.join(storage, "d.bin"))
    # Sin ?then=delete la descarga no borra nada (comportamiento de siempre).
    with open(os.path.join(storage, "e.bin"), "wb") as f:
        f.write(b"x")
    _request(server, "GET", "/files/e.bin")
    assert os.path.isfile(os.path.join(storage, "e.bin"))


# ---------------------------------------------------------------------------
# Caché de los motores (flujo 1: descargar solo la primera vez)
# ---------------------------------------------------------------------------

def test_etag_304_en_wasm(servidor):
    """Segunda visita: el navegador revalida con If-None-Match y recibe 304
    sin cuerpo, así los motores WASM solo se descargan la primera vez."""
    server, _ = servidor
    resp, data = _request(server, "GET", "/convert/app.wasm")
    etag = resp.getheader("ETag")
    assert resp.status == 200 and etag
    resp2, data2 = _request(server, "GET", "/convert/app.wasm",
                            headers={"If-None-Match": etag})
    assert resp2.status == 304
    assert data2 == b""
    # ETag distinto (fichero cambiado) -> contenido completo otra vez.
    resp3, data3 = _request(server, "GET", "/convert/app.wasm",
                            headers={"If-None-Match": '"otro"'})
    assert resp3.status == 200 and data3 == data


# ---------------------------------------------------------------------------
# Conversión EN EL SERVIDOR (flujo 2), con un ffmpeg de mentira inyectado
# ---------------------------------------------------------------------------

FAKE_FFMPEG = """\
import shutil, sys, time
args = sys.argv[1:]
src = args[args.index("-i") + 1]
out = args[-1]
if "falla" in src:
    sys.stderr.write("boom: formato roto")
    sys.exit(1)
print("out_time_ms=500000")
shutil.copyfile(src, out)
"""


@pytest.fixture()
def servidor_convert(tmp_path):
    """Servidor con conversión: 'ffmpeg' es un script Python que copia el fichero."""
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
    landing = tmp_path / "landing.html"
    landing.write_text("<html>LANDING</html>", encoding="utf-8")
    storage = tmp_path / "storage"
    storage.mkdir()
    stub = tmp_path / "fake_ffmpeg.py"
    stub.write_text(FAKE_FFMPEG, encoding="utf-8")

    server = create_server(host="127.0.0.1", port=0, dist_dir=str(dist),
                           storage_dir=str(storage), landing_file=str(landing),
                           ffmpeg_cmd=[sys.executable, str(stub)],
                           ffprobe_cmd=[])       # sin ffprobe: sin % de progreso
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server, str(storage)
    server.shutdown()
    server.server_close()


def _wait_jobs_done(server, timeout=15):
    """Espera a que no queden trabajos en cola/ejecución y devuelve la lista."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        _, data = _request(server, "GET", "/api/jobs")
        jobs = json.loads(data)["jobs"]
        if jobs and all(j["state"] not in ("queued", "running") for j in jobs):
            return jobs
        time.sleep(0.1)
    raise AssertionError("los trabajos no terminaron a tiempo")


def test_convert_info(servidor_convert):
    server, _ = servidor_convert
    resp, data = _request(server, "GET", "/api/convert/info")
    info = json.loads(data)
    assert resp.status == 200 and info["available"] is True
    assert info["targets"] == CONVERT_TARGETS
    assert "mp4" in ALL_TARGETS and "mp3" in ALL_TARGETS


def test_convert_en_lote_va_a_outputs(servidor_convert):
    """Varios ficheros a la vez: un trabajo por fichero, resultados en outputs/
    (fuera del listado principal) y descargables por /files/outputs/."""
    server, storage = servidor_convert
    for name in ("a.avi", "b.avi"):
        with open(os.path.join(storage, name), "wb") as f:
            f.write(b"video-falso")
    body = json.dumps({"names": ["a.avi", "b.avi"], "target": "mp4"}).encode()
    resp, data = _request(server, "POST", "/api/convert", body=body,
                          headers={"Content-Length": str(len(body))})
    out = json.loads(data)
    assert resp.status == 200 and len(out["jobs"]) == 2 and out["errors"] == []

    jobs = _wait_jobs_done(server)
    assert [j["state"] for j in jobs] == ["done", "done"]
    assert sorted(j["output"] for j in jobs) == ["outputs/a.mp4", "outputs/b.mp4"]
    assert os.path.isfile(os.path.join(storage, "outputs", "a.mp4"))
    # El listado principal NO incluye los convertidos.
    _, data = _request(server, "GET", "/api/list")
    assert [f["name"] for f in json.loads(data)["files"]] == ["a.avi", "b.avi"]
    # Pero /api/list-outputs sí, y se pueden descargar.
    _, data = _request(server, "GET", "/api/list-outputs")
    assert sorted(f["name"] for f in json.loads(data)["files"]) == ["a.mp4", "b.mp4"]
    resp, data = _request(server, "GET", "/files/outputs/a.mp4")
    assert resp.status == 200 and data == b"video-falso"


def test_convert_mismo_formato_no_pisa_el_original(servidor_convert):
    server, storage = servidor_convert
    with open(os.path.join(storage, "x.mp4"), "wb") as f:
        f.write(b"v")
    body = json.dumps({"names": ["x.mp4"], "target": "mp4"}).encode()
    _request(server, "POST", "/api/convert", body=body,
             headers={"Content-Length": str(len(body))})
    jobs = _wait_jobs_done(server)
    assert jobs[0]["output"] == "outputs/x.mp4"
    assert os.path.isfile(os.path.join(storage, "x.mp4"))     # original intacto


def test_import_desde_outputs(servidor_convert):
    """POST /api/import mueve un convertido de outputs/ al listado principal."""
    server, storage = servidor_convert
    outputs = os.path.join(storage, "outputs")
    os.makedirs(outputs, exist_ok=True)
    with open(os.path.join(outputs, "c.mp3"), "wb") as f:
        f.write(b"audio")
    with open(os.path.join(storage, "c.mp3"), "wb") as f:
        f.write(b"ya-existia")
    body = json.dumps({"names": ["c.mp3", "no-existe.mp3"]}).encode()
    resp, data = _request(server, "POST", "/api/import", body=body,
                          headers={"Content-Length": str(len(body))})
    out = json.loads(data)
    # Colisión -> renombrado; el inexistente da error sin romper el resto.
    assert out["imported"] == ["c (1).mp3"]
    assert len(out["errors"]) == 1
    assert not os.path.isfile(os.path.join(outputs, "c.mp3"))
    with open(os.path.join(storage, "c (1).mp3"), "rb") as f:
        assert f.read() == b"audio"


def test_borrar_en_outputs_y_traversal(servidor_convert):
    server, storage = servidor_convert
    outputs = os.path.join(storage, "outputs")
    os.makedirs(outputs, exist_ok=True)
    with open(os.path.join(outputs, "z.gif"), "wb") as f:
        f.write(b"g")
    body = json.dumps({"name": "outputs/z.gif"}).encode()
    resp, data = _request(server, "POST", "/api/delete", body=body,
                          headers={"Content-Length": str(len(body))})
    assert json.loads(data)["ok"] and not os.path.isfile(os.path.join(outputs, "z.gif"))
    # outputs/../<x> no puede escapar de storage.
    resp, _ = _request(server, "GET", "/files/outputs/..%2Flanding.html")
    assert resp.status == 404


def test_listado_orden_estable_por_fecha(servidor):
    """Los ficheros nuevos aparecen AL FINAL (orden por fecha ascendente)."""
    server, storage = servidor
    os.makedirs(storage, exist_ok=True)
    for i, name in enumerate(["primero.txt", "segundo.txt", "tercero.txt"]):
        p = os.path.join(storage, name)
        with open(p, "wb") as f:
            f.write(b"x")
        os.utime(p, (1000 + i, 1000 + i))
    _, data = _request(server, "GET", "/api/list")
    assert [f["name"] for f in json.loads(data)["files"]] == [
        "primero.txt", "segundo.txt", "tercero.txt"]


def test_cabeceras_aislamiento_en_convert(servidor):
    """/convert/ lleva COOP/COEP (habilita el ffmpeg multihilo del navegador)."""
    server, _ = servidor
    resp, _ = _request(server, "GET", "/convert/")
    assert resp.getheader("Cross-Origin-Opener-Policy") == "same-origin"
    assert resp.getheader("Cross-Origin-Embedder-Policy") == "require-corp"
    # La página del servicio no las necesita.
    resp, _ = _request(server, "GET", "/")
    assert resp.getheader("Cross-Origin-Embedder-Policy") is None


def test_convert_errores(servidor_convert):
    server, storage = servidor_convert
    with open(os.path.join(storage, "falla.avi"), "wb") as f:
        f.write(b"v")
    # Destino no soportado + fichero inexistente -> errores sin trabajos.
    body = json.dumps({"names": ["falla.avi"], "target": "exe"}).encode()
    resp, data = _request(server, "POST", "/api/convert", body=body,
                          headers={"Content-Length": str(len(body))})
    assert resp.status == 400 and "no soportado" in json.loads(data)["errors"][0]

    body = json.dumps({"names": ["no-existe.avi"], "target": "mp4"}).encode()
    resp, data = _request(server, "POST", "/api/convert", body=body,
                          headers={"Content-Length": str(len(body))})
    assert resp.status == 400 and "No existe" in json.loads(data)["errors"][0]

    # ffmpeg falla -> el trabajo termina en error con el stderr, sin residuos.
    body = json.dumps({"names": ["falla.avi"], "target": "mp4"}).encode()
    _request(server, "POST", "/api/convert", body=body,
             headers={"Content-Length": str(len(body))})
    jobs = _wait_jobs_done(server)
    assert jobs[-1]["state"] == "error" and "boom" in jobs[-1]["error"]
    assert not os.path.isfile(os.path.join(storage, "falla.mp4"))


def test_convert_sin_ffmpeg(tmp_path):
    """Sin ffmpeg el endpoint responde con un error claro, no revienta."""
    dist = tmp_path / "dist"; dist.mkdir()
    (dist / "index.html").write_text("x", encoding="utf-8")
    landing = tmp_path / "l.html"; landing.write_text("x", encoding="utf-8")
    storage = tmp_path / "storage"
    import serve as serve_mod
    old = serve_mod.find_ffmpeg
    serve_mod.find_ffmpeg = lambda: None
    try:
        server = create_server(host="127.0.0.1", port=0, dist_dir=str(dist),
                               storage_dir=str(storage), landing_file=str(landing))
    finally:
        serve_mod.find_ffmpeg = old
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        body = json.dumps({"names": ["a.avi"], "target": "mp4"}).encode()
        resp, data = _request(server, "POST", "/api/convert", body=body,
                              headers={"Content-Length": str(len(body))})
        assert resp.status == 400
        assert "ffmpeg" in json.loads(data)["errors"][0]
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# Seguridad: autenticación por token (exposición a internet)
# ---------------------------------------------------------------------------

TOKEN = "token-de-prueba-123"


@pytest.fixture()
def servidor_auth(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
    landing = tmp_path / "landing.html"
    landing.write_text("<html>LANDING</html>", encoding="utf-8")
    storage = tmp_path / "storage"
    server = create_server(host="127.0.0.1", port=0, dist_dir=str(dist),
                           storage_dir=str(storage), landing_file=str(landing),
                           token=TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server, str(storage)
    server.shutdown()
    server.server_close()


def test_auth_sin_token_todo_denegado(servidor_auth):
    server, storage = servidor_auth
    os.makedirs(storage, exist_ok=True)
    with open(os.path.join(storage, "privado.txt"), "wb") as f:
        f.write(b"secreto")
    # Navegación: 401 con formulario de acceso (no la landing).
    resp, data = _request(server, "GET", "/")
    assert resp.status == 401 and b"LANDING" not in data
    # SPA y ficheros: denegados.
    resp, data = _request(server, "GET", "/convert/")
    assert resp.status == 401 and b"SPA" not in data
    resp, data = _request(server, "GET", "/files/privado.txt")
    assert resp.status == 401 and b"secreto" not in data
    # API de lectura y de escritura: denegadas.
    assert _request(server, "GET", "/api/list")[0].status == 401
    body = json.dumps({"name": "privado.txt"}).encode()
    resp, _ = _request(server, "POST", "/api/delete", body=body,
                       headers={"Content-Length": str(len(body))})
    assert resp.status == 401
    assert os.path.isfile(os.path.join(storage, "privado.txt"))
    # then=delete tampoco borra nada sin token (defensa CSRF vía <img src=...>).
    resp, _ = _request(server, "GET", "/files/privado.txt?then=delete")
    assert resp.status == 401
    assert os.path.isfile(os.path.join(storage, "privado.txt"))


def test_auth_token_erroneo_denegado(servidor_auth):
    server, _ = servidor_auth
    for headers in [{"Authorization": "Bearer incorrecto"},
                    {"X-Auth-Token": "incorrecto"},
                    {"Cookie": "fc_auth=incorrecto"}]:
        resp, _ = _request(server, "GET", "/api/list", headers=headers)
        assert resp.status == 401
    resp, _ = _request(server, "GET", "/?token=incorrecto")
    assert resp.status == 401


def test_auth_login_con_query_pone_cookie_y_redirige(servidor_auth):
    server, _ = servidor_auth
    resp, _ = _request(server, "GET", f"/?token={TOKEN}")
    assert resp.status == 303
    assert resp.getheader("Location") == "/"          # el token no queda en la URL
    cookie = resp.getheader("Set-Cookie")
    assert f"fc_auth={TOKEN}" in cookie
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    # La cookie recibida da acceso completo.
    resp, data = _request(server, "GET", "/", headers={"Cookie": f"fc_auth={TOKEN}"})
    assert resp.status == 200 and b"LANDING" in data


def test_auth_bearer_y_cookie_dan_acceso(servidor_auth):
    server, _ = servidor_auth
    for headers in [{"Authorization": f"Bearer {TOKEN}"},
                    {"X-Auth-Token": TOKEN},
                    {"Cookie": f"fc_auth={TOKEN}"}]:
        resp, data = _request(server, "GET", "/api/list", headers=headers)
        assert resp.status == 200 and "files" in json.loads(data)


def test_auth_subida_denegada_sin_leer_cuerpo(servidor_auth):
    server, storage = servidor_auth
    resp, _ = _request(server, "POST", "/api/upload?name=x.bin", body=b"A" * 1024,
                       headers={"Content-Length": "1024"})
    assert resp.status == 401
    assert resp.getheader("Connection") == "close"    # no traga el cuerpo
    assert not os.path.isdir(storage) or not [
        n for n in os.listdir(storage) if not n.startswith(".")]
    # Con token la misma subida funciona.
    resp, data = _request(server, "POST", "/api/upload?name=x.bin", body=b"hola",
                          headers={"Content-Length": "4",
                                   "Authorization": f"Bearer {TOKEN}"})
    assert resp.status == 200 and json.loads(data)["ok"]


def test_auth_redireccion_conserva_query(servidor_auth):
    server, _ = servidor_auth
    resp, _ = _request(server, "GET", f"/convert/?load=v.mp4&token={TOKEN}")
    assert resp.status == 303
    assert resp.getheader("Location") == "/convert/?load=v.mp4"


def test_resolve_token_persiste_y_prioriza(tmp_path, monkeypatch):
    from serve import resolve_token
    tf = str(tmp_path / ".auth_token")
    monkeypatch.delenv("FILE_CONVERTER_TOKEN", raising=False)
    t1 = resolve_token(token_file=tf)
    t2 = resolve_token(token_file=tf)
    assert t1 and t1 == t2                      # generado y persistente
    assert resolve_token(cli_token="cli", token_file=tf) == "cli"
    monkeypatch.setenv("FILE_CONVERTER_TOKEN", "env")
    assert resolve_token(token_file=tf) == "env"
    assert resolve_token(no_auth=True, token_file=tf) is None


def test_resolve_static_rechaza_backslash_y_ads(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>", encoding="utf-8")
    (tmp_path / "secreto.txt").write_text("no", encoding="utf-8")
    # Traversal con backslash codificado y hermano dist2 (prefijo 'dist').
    dist2 = tmp_path / "dist2"
    dist2.mkdir()
    (dist2 / "fuera.txt").write_text("no", encoding="utf-8")
    for ruta in ["/convert/..%5Csecreto.txt", "/convert/..\\secreto.txt",
                 "/convert/../dist2/fuera.txt", "/convert/index.html::$DATA",
                 "/convert/C:/Windows/win.ini"]:
        resolved = resolve_static(str(dist), ruta)
        assert resolved in (None, str(dist / "index.html")), ruta


def test_storage_no_sirve_hermanos_con_prefijo(servidor):
    """El check de traversal usa commonpath: 'storageX' hermano no cuela."""
    server, storage = servidor
    hermano = storage + "X"
    os.makedirs(hermano, exist_ok=True)
    with open(os.path.join(hermano, "fuera.txt"), "wb") as f:
        f.write(b"no")
    resp, _ = _request(server, "GET", "/files/..%2FstorageX%2Ffuera.txt")
    assert resp.status == 404


def test_json_body_gigante_rechazado(servidor):
    server, _ = servidor
    body = b"{" + b" " * (2 * 1024 * 1024)     # 2 MiB > tope de 1 MiB
    resp, _ = _request(server, "POST", "/api/delete", body=body,
                       headers={"Content-Length": str(len(body))})
    assert resp.status in (400, 404)            # tratado como {} sin leerlo


def test_nosniff_en_respuestas(servidor):
    server, _ = servidor
    resp, _ = _request(server, "GET", "/api/list")
    assert resp.getheader("X-Content-Type-Options") == "nosniff"
    resp, _ = _request(server, "GET", "/convert/")
    assert resp.getheader("X-Content-Type-Options") == "nosniff"


def test_limpieza_de_temporales_al_arrancar(tmp_path):
    dist = tmp_path / "dist"; dist.mkdir()
    (dist / "index.html").write_text("x", encoding="utf-8")
    landing = tmp_path / "l.html"; landing.write_text("x", encoding="utf-8")
    storage = tmp_path / "storage"; storage.mkdir()
    (storage / ".subiendo-abc.tmp").write_bytes(b"basura")
    (storage / "real.txt").write_bytes(b"ok")
    server = create_server(host="127.0.0.1", port=0, dist_dir=str(dist),
                           storage_dir=str(storage), landing_file=str(landing))
    server.server_close()
    assert not (storage / ".subiendo-abc.tmp").exists()
    assert (storage / "real.txt").exists()
