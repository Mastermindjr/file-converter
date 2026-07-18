# Servicio local del conversor de ficheros

Lanza el conversor ("Convert to it!") como **servicio propio en tu red local**,
sin Docker y sin Bun: solo Python (librería estándar) y el `dist/` compilado.

```powershell
python serve.py                # http://localhost:8688  y  http://<tu-IP>:8688
python serve.py --port 9000    # otro puerto
python serve.py --no-browser   # no abrir el navegador al arrancar
```

Al arrancar imprime todas las URL de acceso (localhost + IPs de red), **con el
token de acceso incluido**. Desde el móvil u otro PC basta abrir esa URL una
vez: queda una cookie y ya no vuelve a pedirlo.

## Seguridad (pensado para exponerlo fuera de casa)

El acceso está **protegido por token** por defecto: sin él, TODO responde 401
(la web, la SPA, las descargas y la API). El token se genera la primera vez y
se guarda en `.auth_token` (junto a `serve.py`); también puedes fijarlo con
`--token <valor>` o la variable `FILE_CONVERTER_TOKEN`.

- **Navegador**: entra una vez con `http://<host>:8688/?token=<token>` — el
  servidor deja una cookie `HttpOnly; SameSite=Strict` y redirige quitando el
  token de la URL. La cookie estricta hace además de defensa CSRF/DNS-rebinding:
  ninguna web de otro origen puede usar tu sesión.
- **Scripts/API**: cabecera `Authorization: Bearer <token>` (o `X-Auth-Token`).
- `--no-auth` desactiva todo esto: **solo** para redes 100 % de confianza,
  jamás con el puerto abierto a internet.

Otras defensas incorporadas: comparación de token en tiempo constante,
saneamiento estricto de rutas (`..`, `\`, unidades `C:` y flujos NTFS `::$DATA`
rechazados, verificación con `commonpath`), timeout de conexión (anti-slowloris),
tope de 1 MiB en los cuerpos JSON de la API, las peticiones sin token se
rechazan **sin leer el cuerpo** (nadie puede hacerte tragar gigas), cabecera
`X-Content-Type-Options: nosniff` y limpieza de subidas a medias al arrancar.

**Cómo exponerlo a internet (de mejor a peor):**

1. **VPN tipo Tailscale/WireGuard** (recomendado): el puerto nunca se abre;
   accedes por la IP de la VPN desde tus dispositivos. El token queda como
   segunda capa.
2. **Túnel con HTTPS** (Cloudflare Tunnel, etc.): TLS gratis y sin abrir puertos.
3. **Puerto abierto + TLS propio**: `python serve.py --certfile cert.pem
   --keyfile clave.pem` (la cookie pasa a llevar `Secure`).
4. **Puerto abierto en HTTP a pelo**: NO — el token y tus ficheros viajarían en
   claro; cualquiera en la ruta podría capturarlos.

> **Firewall de Windows**: la primera vez que otro dispositivo intente entrar,
> Windows puede pedir permiso para `python.exe` (o bloquearlo en redes públicas).
> Acepta el aviso, o crea la regla a mano (PowerShell como administrador):
> `New-NetFirewallRule -DisplayName "Conversor ficheros 8688" -Direction Inbound -Protocol TCP -LocalPort 8688 -Action Allow`

## Los dos flujos de conversión

**Flujo 1 — en el navegador (100 % local).** `/convert/`: el navegador descarga los
motores WASM (ffmpeg, ImageMagick…) **solo la primera vez** (el servidor responde
`304` vía ETag en las visitas siguientes) y convierte en el propio dispositivo.
**Ningún fichero se sube a ningún sitio.** Lote: selecciona/arrastra varios
ficheros del mismo tipo y se convierten todos.

El servicio sirve `/convert/` con cabeceras COOP/COEP (aislamiento cross-origin),
lo que activa el **núcleo multihilo** de ffmpeg.wasm (`@ffmpeg/core-mt`,
SharedArrayBuffer): medido ~5,5× más rápido que el monohilo. Aun así el ffmpeg
nativo del flujo 2 seguirá siendo algo más rápido (SIMD/AVX nativo).

**Flujo 2 — en el servidor.** El fichero se **sube por streaming** a `storage/`
(trozos de 1 MiB, sin límite de tamaño) y lo convierte el **ffmpeg nativo** del
servidor leyendo/escribiendo directamente en disco — vale para vídeos enormes.
Lote: marca varios ficheros y opera con la selección — **Convertir** (el
progreso se pinta dentro de la fila de cada fichero, cancelable por fichero o
en bloque), **Descargar**, **Eliminar** o **Descargar y eliminar** (borra cada
fichero del servidor solo cuando su descarga terminó bien). La cola procesa un
ffmpeg a la vez.

Los convertidos van a **`storage/outputs/`** y NO aparecen en el listado
principal: se descargan desde la fila del trabajo o desde el panel **"Importar
del servidor"**, que también permite moverlos al listado principal (p. ej. para
reconvertirlos). El listado ordena por fecha ascendente: lo nuevo entra al final. Destinos: vídeo (mp4, mkv, webm,
avi, mov, gif), audio (mp3, wav, flac, m4a, aac, ogg, opus), imagen (png, jpg,
webp, bmp). Si no hay ffmpeg, el flujo 2 aparece desactivado con instrucciones
(`winget install Gyan.FFmpeg` o `FFMPEG_BINARY`).

| Ruta | Qué es |
|---|---|
| `/` | Página del servicio: los dos flujos + lista de ficheros del servidor |
| `/convert/` | La SPA del conversor (flujo 1) |
| `/files/<n>` | Descarga en streaming con `Range` (reanudable). `?then=delete` borra el fichero SOLO al completarse la descarga entera (lo usa "Descargar y eliminar") |
| `POST /api/upload?name=` | Subida en streaming (cuerpo crudo) |
| `POST /api/convert` | `{"names": [...], "target": "mp3"}` → encola conversiones en el servidor |
| `GET /api/jobs` · `POST /api/jobs/cancel` | Estado (con %) y cancelación de la cola |
| `GET /api/list` · `POST /api/delete` · `GET /api/info` · `GET /api/convert/info` | Gestión y capacidades |

El botón **Web** de cada fichero abre el flujo 1 con ese fichero precargado
(`/convert/?load=<nombre>`); en ese caso el resultado también vuelve al servidor.

API del puente: `POST /api/upload?name=X` (cuerpo crudo), `GET /api/list`,
`GET /files/<nombre>`, `POST /api/delete` (`{"name": ...}`), `GET /api/info`.

## Compilar el conversor (una vez, y tras cada actualización)

```powershell
git submodule update --init --recursive   # ¡imprescindible! sin esto tsc falla
npm install                               # (electron/puppeteer pueden saltarse:
                                          #  $env:PUPPETEER_SKIP_DOWNLOAD=1; $env:ELECTRON_SKIP_BINARY_DOWNLOAD=1)
npm run build                             # genera dist/ (~170 MB con los WASM)
python build_cache.py                     # genera dist/cache.json (ver abajo)
```

### `build_cache.py` — arranque rápido sin Bun

Sin `dist/cache.json`, **cada visitante** paga la construcción de la lista de
formatos al abrir la página (~30-60 s inicializando los motores WASM). El script
oficial (`npm run cache:build`) necesita Bun + Puppeteer; `build_cache.py` hace
lo mismo con Playwright y el Chrome del sistema (las mismas dependencias que ya
usa el downloader). Con la caché, la lista carga en ~1 s.

Hay que regenerarla después de cada `npm run build` (el build vacía `dist/`).

## Arrancar con Windows (opcional)

Programador de tareas → Crear tarea básica → "Al iniciar sesión" → Acción:

```
Programa:   pythonw.exe
Argumentos: serve.py --no-browser
Iniciar en: C:\Users\mcalv\Coding\Miguel\Utils\alexa\file_converter
```

## Tests

```powershell
python -m pytest test_serve.py -q     # 62 tests del servicio (sin red externa)
```

Cubren: saneamiento de nombres (rutas `..`, reservados de Windows), subida en
streaming a disco, colisiones de nombre, descargas con `Range`, fallback SPA,
MIME de `.wasm`, revalidación ETag/304 de los motores, path-traversal en
subida/descarga/borrado, y la conversión en servidor (lote, colisiones con el
original, errores de ffmpeg, destinos inválidos, sin ffmpeg) usando un ffmpeg
de mentira inyectado — no necesitan el ffmpeg real.

Los tests originales del proyecto (`test/*.test.ts`) usan `bun:test` y siguen
requiriendo Bun; no se ejecutan con esta instalación (Node solo).

## Cambios locales sobre el proyecto upstream

- `style.css`, `index.html` y textos de `src/main.ts`: tema oscuro del servicio
  (tokens compartidos con la página de inicio) y traducción al español, con
  enlace "← Inicio del servicio". Al hacer merge de upstream, conservar esto.
- `src/main.ts`: integración con el puente — `?load=<nombre>` precarga el
  fichero desde `/files/`, y tras convertir se sube el resultado con
  `POST /api/upload` (solo cuando el fichero vino del puente).
- `src/main.ts`: listas de formatos agrupadas por tipo (Vídeo, Audio, Imagen…)
  a partir de `format.category` (fallback: tipo MIME), ordenadas alfabéticamente
  y con cabeceras que se ocultan al filtrar. Popup de conversión con barra y
  porcentaje (paso i/N + progreso interno de ffmpeg).
- `src/handlers/FFmpeg.ts`: progreso real de ffmpeg.wasm — el evento "progress"
  del paquete llega corrupto con el demuxer concat, así que se sondea la
  duración con un `-i` previo y se parsea `out_time_ms=` del flag `-progress -`.

## Notas / limitaciones conocidas

- La conversión en `/convert/` (flujo 1) ocurre en el navegador: su límite
  práctico es la RAM del navegador. Para ficheros enormes usa el flujo 2
  (ffmpeg del servidor, directo a disco).
- `serve.py` escucha en `0.0.0.0`, pero desde 2026-07-18 todo exige el token de
  acceso (ver la sección de seguridad). Para exponerlo fuera de casa usa VPN o
  TLS: en HTTP plano el token viaja en claro.
- `storage/`, `dist/` y `cache.json` están en `.gitignore`.
