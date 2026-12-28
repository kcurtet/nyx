# nyx

     \\
     (o>
    //\\

[![CI](https://github.com/kcurtet/nyx/actions/workflows/ci.yml/badge.svg)](https://github.com/kcurtet/nyx/actions/workflows/ci.yml) [![Instalación](https://github.com/kcurtet/nyx/actions/workflows/install.yml/badge.svg)](https://github.com/kcurtet/nyx/actions/workflows/install.yml)

**Dictado que entiende tu jerga técnica.** Habla en español, di `git push`, `docker compose` o `pull request`, y aparece bien escrito donde tengas el cursor.

Mantén **Ctrl derecho** → habla → suelta. Todo en local, con Whisper en tu GPU (o CPU).

```
 ● ▁▃▅▇▅▃▁▂▄  0:03        mientras hablas
 ● ∿∿∿∿∿∿∿∿  transcribiendo
 ● haz un git push a main y levanta el docker compose
```

## Por qué

Los dictados normales destrozan el español técnico: *"haz un guit pus"*, *"levanta el dóquer con pose"*. nyx lo ataca en capas:

1. **Whisper large-v3-turbo** con tu **vocabulario técnico en el prompt** → la mayor mejora.
2. **Reemplazos** deterministas para los errores que se repitan (`"dóquer" = "Docker"`).
3. **LLM local opcional** (Ollama) que corrige solo términos técnicos.

## Instalación

### Linux (Arch, Debian/Ubuntu, Fedora, openSUSE y derivadas)

```sh
curl -fsSL https://raw.githubusercontent.com/kcurtet/nyx/main/install.sh | bash
```

Instala dependencias del sistema (pide `sudo`), crea un entorno en `~/.local/share/nyx`, el comando `nyx` en `~/.local/bin`, y un servicio de systemd para que arranque con tu sesión. Si detecta GPU NVIDIA instala CUDA.

> **Grupo `input`:** para una tecla global en Wayland nyx lee el teclado directamente (`/dev/input`), y pulsa Shift+Insert con un teclado virtual (`/dev/uinput`). El instalador te añade al grupo `input` y crea una regla udev. Ten en cuenta que ese grupo permite leer cualquier teclado. **Cierra sesión y vuelve a entrar** tras instalar.
>
> Si no quieres eso: `./install.sh --no-system` y lanza `nyx toggle` desde un atajo de teclado de tu escritorio.

Opciones: `--cpu` (sin CUDA), `--no-service`, `--no-system`, `--uninstall`.

### Windows 10/11 (experimental)

En PowerShell:

```powershell
irm https://raw.githubusercontent.com/kcurtet/nyx/main/install.ps1 | iex
```

Usa [uv](https://docs.astral.sh/uv/) para instalar Python y nyx, y lo añade al inicio de Windows. Opciones: `-Cpu`, `-NoStartup`, `-Uninstall`.

### Comprobar

```sh
nyx doctor
```

Revisa GPU, micrófono, tecla global, portapapeles y widget, y dice cómo arreglar lo que falte. La voz figura como **carga bajo demanda** hasta que la pides: no es un fallo (se cargará al pedirla). Muestra el modo activo (`dictar` o `ordenes`: el del servicio en marcha; si está parado, el de la config): en `dictar` no comprueba nada de órdenes (pi, herdr, agente); en `ordenes` añade su sección.

```sh
nyx doctor --test
```

Lo mismo y, al final, una **prueba de dictado de 5 s por el camino real**: avisa «habla ahora, 5 s», graba con el micrófono y transcribe con el modelo residente **del servicio en marcha** (no pega nada; si el modelo está descargado —GPU libre—, lo carga como haría un dictado, pero antes del cronómetro: el **RTF** mide solo la transcripción, no la carga). Es la forma de saber si el dictado es rápido en este equipo tras instalar, cambiar de modelo o alternar la GPU libre. Imprime los segundos de grabación y de transcripción, el texto y un consejo según el **RTF** (transcripción / grabación): por encima de 1 es más lento que el tiempo real → si va en CPU, probar `[stt] model = "small"`; si hay una NVIDIA sin usar, instalar el extra `[cuda]`; si no, «bien». Con silencio dice «no he oído nada»; sin servicio, cómo arrancarlo. El texto de la prueba no va al log salvo `[log] transcripts = true` (los tiempos y el RTF sí). La prueba no muestra texto en vivo: no es un dictado en vivo (su grabación se transcribe entera al acabar, como en el camino de antes).

## Uso

| | |
|---|---|
| Mantener **Ctrl derecho** | grabar; al soltar, transcribe y pega |
| Ctrl derecho + otra tecla | cancela (era un atajo, no dictado) |
| **Ctrl+0** o «léeme esto» | lee el texto seleccionado (otra vez, o «calla»: se calla) |
| `nyx toggle` / `start` / `stop` / `cancel` | control del dictado desde atajos o scripts |
| `nyx say "…"` / `nyx hush` | leer texto en voz alta / callar |
| `nyx launch "steam"` | abre una app o juego instalado (`--list` para ver los nombres) |
| `nyx vol [30]` | volumen del sistema: `up`, `down`, `mute` o porcentaje |
| `nyx remind "apagar el fuego" en 20m` | recordatorio one-shot con aviso y voz (`18:00` también; `--list`, `--cancel N`) |
| `nyx keys` | muestra el nombre de las teclas que pulses (para cambiar la tecla) |
| `nyx config` | ruta del archivo de configuración |
| `nyx mode` / `nyx mode dictar\|ordenes` | muestra el modo y lo cambia: `dictar` (por defecto: solo dictado) o `ordenes` («Nyx, …» va a la orquestadora) |

La primera vez descarga el modelo (~1.6 GB).

### Dictado en vivo

Por defecto, mientras mantienes la tecla, **la píldora va enseñando el texto de cada frase**: un detector de voz (el VAD de faster-whisper, el mismo paquete que el modelo) vigila el micrófono desde el propio servicio y, en cada pausa de `pausa_ms` (300 ms por defecto), transcribe lo que llevas dicho y lo añade a la píldora. Al soltar, la píldora dice «transcribiendo» mientras acaba la última frase —o «cargando modelo…» si el modelo estaba descargado (GPU libre)— y **el texto solo se pega al terminar**: lo que ves crecer es un avance, no un pegado por frase. Las órdenes de voz se deciden igual que siempre, una sola vez sobre el texto entero: «… envía» al final pega y pulsa Enter, «Nyx, …» va a la orquestadora en modo `ordenes` y «borra eso» descarta todo.

Si una frase no se puede transcribir (el modelo falla en ella), **no tira el dictado**: nyx deja un aviso en el log (`[dictado] frase no transcrita: …`) y sigue con las demás; al final se pega lo que hubo. Si ninguna pasa, la píldora muestra el error, como siempre.

Y si el hilo en vivo se atasca en el modelo (una alucinación en bucle, una frase larguísima), al soltar no te deja esperando: **a los 60 s nyx lo da por colgado**, avisa en el log (`[dictado] el hilo de dictado en vivo no terminó en 60 s; …`) y transcribe el audio entero, como siempre —el texto se pega una sola vez: nada se pega dos veces—.

`pausa_ms` es **aproximado** (±32 ms: el audio llega en ventanas de 32 ms y la pausa se cuenta en ventanas). Si corta las últimas palabras de las frases, súbela; si tarda en mostrar lo que dices, bájala (de 150 a 1000; fuera de rango rige 300, con un aviso en el log). Se cambia en `~/.config/nyx/config.toml`:

```toml
[dictado]
en_vivo = true      # el dictado en vivo, encendido (false: el camino de antes)
pausa_ms = 300       # pausa que cierra cada frase (ms), aproximada
max_frase_s = 25     # tope de cada frase (s)
umbral_vad = 0.5     # probabilidad de voz a partir de la que el audio cuenta como voz (0.1–0.9)
```

**Para apagarlo**: `[dictado] en_vivo = false` en `~/.config/nyx/config.toml` (`nyx config` te da la ruta) y reinicia el servicio (`systemctl --user restart nyx`): vuelve el camino de antes, con cronómetro y una sola transcripción al soltar.

## Leer en voz alta

Selecciona texto en cualquier sitio y pulsa **Ctrl+0** (o di «léeme esto»). Otra vez, se calla; si empiezas a dictar, también.

```sh
nyx say "El pipeline del CI/CD ya pasa"   # o: echo "…" | nyx say
nyx hush                                  # callar
```

Voz local con [phonon](https://huggingface.co/gradium/phonon-40m-es) (40M parámetros, CPU, empieza a hablar en ~0,4 s). **La voz se carga bajo demanda**: nyx no la carga al arrancar, sino la primera vez que hace falta (leer la selección, `nyx say`, la respuesta a una orden…); esa primera petición muestra «cargando voz…» unos segundos (si pasan 30 s sin terminar, esa petición renuncia —también la primera— y lo deja en el log: la siguiente reintenta) y las siguientes hablan al instante. Antes de leer:

- **Normaliza texto técnico:** no lee bloques de código ("Bloque de código en python"), quita Markdown y emojis, resume URLs ("un enlace a github.com") y rutas (`/etc/x/y.conf` → "y.conf").
- **Lexicón de pronunciación** afinado a oído: `kubectl` → *kiub ci ti el*, `el CI/CD` → *la integración continua*, `pipeline` → *paip-láin*… Amplíalo en `[tts.lexicon]`.

Si tienes Ctrl y Bloq Mayús intercambiados (`ctrl:swapcaps`, `ctrl:nocaps`…), nyx lo detecta en KDE, GNOME y wlroots: tu "Ctrl" funciona en los atajos. Si no, indícalo en `[hotkey] ctrl_keys`.

`nyx say` sirve para que otros programas hablen; por ejemplo, un agente que lea sus respuestas.

## Transcribir audio y vídeo

```sh
nyx transcribe reunion.mp4                 # → reunion.md con marcas de tiempo
nyx transcribe nota.ogg --format srt       # o txt; --out DIR; --stdout
```

Cualquier formato que lea ffmpeg (mp3, ogg/opus de WhatsApp, m4a, mp4, mkv…), con tu vocabulario técnico y tus reemplazos. Los ficheros de más de 10 min se procesan en bloques de ~5 min cortados en silencios (con el final del bloque anterior como contexto): el `.md` va apareciendo por partes, Whisper no entra en bucle y **tu dictado pasa delante** en cuanto termina el segmento que está decodificando (`[transcribe]` long_after_s / block_s). Usa el Whisper que ya tiene cargado el servicio: 34 s de audio en ~0,7 s en GPU. También desde el icono de la bandeja → *Transcribir fichero…* **Tope: 512 MiB de audio decodificado** (≈ 4,66 h a 16 kHz mono): nyx decodifica el fichero entero en memoria y en una máquina de 16 GB compartidos con el agente y el navegador no cabe más. Si un fichero lo pasa, `nyx transcribe` lo dice y te propone partirlo con `ffmpeg -ss INICIO -i FICHERO -t DURACIÓN -c copy PARTE.mkv`; le pasas las partes de una vez (`nyx transcribe parte1.mkv parte2.mkv`) y cada una sale con su propio `.md`.

### Sesiones largas en vivo

```sh
nyx record              # micrófono
nyx record --system     # lo que suena en el PC (una llamada, un vídeo, un curso)
nyx record --both       # los dos: sale etiquetado «Yo:» / «Ellos:»
nyx record stop         # termina y te dice dónde está el .md
```

Trocea en silencios (~25 s), transcribe con el Whisper del servicio y reescribe el `.md` tras cada trozo: puedes abrirlo mientras graba. Por defecto en `~/Documentos/nyx/`. Con `--both` usa auriculares (si no, el micro también recoge lo que suena). Ignora el silencio para que Whisper no se invente frases.

### Notas de voz

Deja una nota de voz (`.ogg`, `.opus`, `.m4a`) en **`~/Documentos/nyx/notas`** y se transcribe sola: el `.md` queda al lado y te llega una notificación con el principio del texto. Solo esa carpeta (no Descargas: ahí cae de todo); puedes añadir otras en `[notes] dirs`.

## Icono en la bandeja

El servicio pone un micrófono en la bandeja del sistema que cambia de color: **gris** listo · **rojo** grabando · **azul** trabajando · **morado** leyendo · **ámbar** GPU libre · **naranja** sin servicio. Menú: dictar, leer selección/callar, transcribir fichero, **Órdenes por voz** (marcada = modo órdenes; al pulsarla cambias de modo al instante, igual que `nyx mode`; con el servicio parado aparece deshabilitada), configuración, log y reiniciar; el menú **Nyx** (estado del agente, reiniciar, sesión nueva) solo aparece en modo órdenes. Desactívalo con `[tray] enabled = false`.

**Liberar GPU** descarga Whisper (y la voz) de la memoria de la gráfica sin cerrar nyx: útil al jugar. El primer uso posterior —dictar, transcribir, sesión, leer— recarga lo que haga falta solo (al pulsar la tecla de dictado la carga ya arranca; si tarda, verás «cargando modelo…», o «cargando voz…» al leer con la voz sin cargar). **Usar GPU** recarga solo Whisper: la voz también se carga bajo demanda (al pedirla) y cargarla no apaga el modo GPU libre. No persiste: al reiniciar el servicio, Whisper carga como siempre.

## Nyx: órdenes por voz (opcional)

**Apagadas por defecto en una instalación nueva.** nyx es solo dictado: lo que empiece por «Nyx, …» se pega como texto, como cualquier otro dictado. Si ya usabas nyx, al actualizar sigues como estabas (no pierdes las órdenes que tenías) y `nyx mode` te dice dónde estás. Si quieres darle órdenes por voz, actívalas desde el icono de bandeja (entrada **Órdenes por voz** del menú) o con `nyx mode` — con el servicio en marcha se aplica al instante, sin reiniciar — y cada cambio queda en el log con su sentido y su origen (tray o CLI):

```sh
nyx mode ordenes                      # también: enabled = true en [orders] de la config (a mano: reinicia)
nyx mode                              # te dice en qué modo estás; `nyx mode dictar` las apaga
```

En modo órdenes, empieza el dictado con **"Nyx, …"** y no se pega: va a una orquestadora (pi en una pestaña de [herdr](https://herdr.dev)) que maneja tus repos, terminales y agentes de pi o Claude. Lo que va solo en modo órdenes es eso y `nyx agent` (en dictar responde que están desactivadas, sin lanzar nada). `nyx order` funciona en los dos modos: en dictar, nyx levanta la orquestadora al primer uso y no la supervisa (si se cae, no se relanza sola). El CLI devuelve `ok` al instante y el servicio ejecuta la orden en segundo plano; si algo falla, queda en su log.

```sh
nyx agent                          # arrancarla (una vez; solo en modo órdenes)
# Ctrl derecho: «Nyx, ve al repo nyx y cambia la imagen del README por la que tengo en descargas»
nyx order "¿qué hace el agente de screeps?"   # una orden por texto, en los dos modos
```

- Pregunta si algo es ambiguo y **pide confirmación antes de cambiar nada**; tú contestas igual: «Nyx, sí».
- Responde **en voz alta** (1-2 frases; el detalle queda en su panel) y avisa si el modelo falla.
- **Ve tu pantalla** con un modelo de visión local: `nyx look "¿qué error sale?"` (lfm3-omni vía Ollama).

Dónde vive (`[orders] backend`): **herdr** (su propio workspace, la ves trabajar) · **pi** (en segundo plano dentro del servicio) · **efimero** (nada encendido: cada orden arranca pi, responde en voz alta y muere; la memoria vive en el fichero de sesión — **sesión nueva cada día** y a mano con «Sesión nueva» en el menú Nyx del icono de bandeja) · **auto** (por defecto: herdr si puede, si no pi).

Configuración en `[orders]` (palabra de activación, modelo de pi) y `[vision]`.

## Comandos de voz

Palabras que no se escriben, sino que hacen algo. Se ignoran tildes y mayúsculas, y se pueden encadenar (*"…interrogante envía"*).

| Dices | Resultado |
|---|---|
| *"has hecho el push **interrogante**"* | ¿Has hecho el push? |
| *"ya pasa el build **exclamación**"* | ¡Ya pasa el build! |
| *"revisa los logs **envía**"* | pega y pulsa **Enter** (ideal para chats y agentes) |
| *"… **borra eso**"* | no pega nada |
| *"**código** git status"* | `` `git status` `` |
| *"**ruta** tilde barra dev barra nyx punto md"* | `~/dev/nyx.md` (paths: símbolos hablados pegados; «espacio» = espacio real) |
| *"**modo vim** borrar línea"* | pulsa `Esc d d` en la ventana con foco (nvim: borra la línea) |
| *"**modo vim** guardar"* | pulsa `Esc :w Enter` (~20 frases: deshacer, buscar, salir…) |
| *"**modo programar** const a es igual a entre comillas hello world cierra comillas punto y coma"* | pega `const a = "hello world";` |
| *"hola mundo **entre comillas**"* | "hola mundo" |
| *"pon commit **KX minúsculas**"* | pon commit kx (minusculiza la palabra anterior) |
| *"… **nueva línea** …"* / *"… **punto y aparte** …"* | salto de línea |

Los comandos de final de frase solo actúan **al final**: *"borra eso del config"* se escribe normal. Cambia o desactiva las palabras en `[commands]`.

**vim** envía pulsaciones de teclas a la ventana con foco (no detecta si es nvim; el `Esc`
inicial de cada secuencia lo salva desde cualquier modo). Las teclas son FÍSICAS, pre-layout:
configura `vim_layout = "us" | "es"` en `[commands]` según tu teclado — si al dictar
«modo vim buscar» sale otro símbolo (p. ej. `-`), es que el layout no coincide. Amplía o
redefine las frases en `vim_map` (se merge con las de serie); un token ilegal se ignora con
log y la frase se escribe tal cual. Solo letras, dígitos, `enter`, `esc`… y los lógicos
`slash`/`colon`; `ctrl+r`, `shift+g` para combos.

**programar** pega código de una línea: símbolos con su espaciado (`es igual a` → ` = `,
`punto y coma` → `;`), números en dígitos (`tres` → `3`) y comillas a toggle explícito:
«entre comillas» abre, «cierra comillas» cierra — si no dictas el cierre, queda abierta.
El orden de prefijos: interrogante/envía → código → ruta → vim → programar (gana el
primero). Ojo: «entre comillas» al FINAL de todo el dictado es el comando de sufijo y
gana (envuelve la frase en comillas); dentro de programar, cierra con «cierra comillas».

Si personalizas `stt.vocabulary` en tu config, **reemplaza** la lista de serie: copia las
palabras de «ruta»/«vim»/«programar» que uses (están en `config.example.toml`).

## Configuración

`~/.config/nyx/config.toml` (Windows: `%APPDATA%\nyx\config.toml`). Reinicia tras editar (`systemctl --user restart nyx`).

- **`stt.vocabulary`** — términos que Whisper debe esperar, escritos como quieres verlos. *La palanca más efectiva: añade tus herramientas, proyectos y comandos.*
- **`[replacements]`** — correcciones exactas para errores recurrentes. Para encontrarlos, activa `[log] transcripts = true` (así el log guarda lo que dictas) y míralo.
- **`[llm]`** — segunda pasada con Ollama. Desactivada por defecto: rápida (~0.15 s con `qwen2.5:3b`) pero a veces inventa.
- **`hotkey.key`** / **`hotkey.mode`** — tecla y modo `hold` (mantener) o `toggle`.
- **`output.paste_keys`** — `shift+insert` (Linux) / `ctrl+v` (Windows). Cambia a `ctrl+shift+v` si tu terminal no pega.
- **`stt.model`** — sin GPU, si va lento, prueba `"small"` o `"medium"`.
- **`[orders] enabled`** — órdenes por voz, apagadas por defecto en una instalación nueva (al actualizar conservas las que tenías; `nyx mode` te dice dónde estás). Cámbialo con `nyx mode dictar|ordenes`: en caliente, sin reiniciar (a mano en el fichero: reinicia).
- **`[dictado]`** — el dictado en vivo (arriba, «Dictado en vivo»): `en_vivo` (defecto `true`; `false` deja el camino de antes), `pausa_ms` (300, aproximado: ±32 ms), `max_frase_s` (25) y `umbral_vad` (0.5).
- **`[log] level`** — cuánto detalle escribe el log: `info` (por defecto: estado y tiempos — cargas del modelo y de la voz, cambios de modo, `[stt N s]` y, en el dictado en vivo, `[stt X.XXs]` por frase y `[dictado] N frases · X s · Y s transcribiendo` al terminar; `[dictado] frase no transcrita: …` es un aviso, sale con `warn`; con `[log] transcripts = true`, también `[fix]`), `debug` (todo, incluido el detalle de arranque, configuración y por segmento), `warn` (solo los fallos de los que nyx se recupera sola, y los errores) o `error` (solo los fallos sin recuperación). Si el dictado en vivo falla, el log lo dice: `[dictado] ninguna frase transcrita (N intentos)` (error: el modelo falló en todas y la píldora muestra el error, sin transcribir de nuevo) y, si el hilo se cae a mitad (`[dictado] el hilo de dictado en vivo murió (…)`, error) o no termina en 60 s (`[dictado] el hilo de dictado en vivo no terminó en 60 s; …`, aviso), al soltar se transcribe el audio entero como siempre. Filtra igual el fichero y la salida del servicio.
- **`[log] transcripts`** — si el log guarda lo que dictas y lo que nyx dice o responde (dictado crudo y corregido, orden reconocida, texto leído en voz alta, respuesta del agente). Por defecto **no** (`false`): solo tiempos y estado (`[stt N s]` sin el texto; en las líneas de error, lo dictado aparece como `«…»`). Las líneas `[dictado]` del dictado en vivo siguen la misma regla: ninguna lleva texto, ni el aviso de frase no transcrita. Actívalo para minar `[replacements]`. Si ya usabas nyx, al actualizar lo recibes a `true` una sola vez: sigues como estabas; ponlo a `false` para no guardar el texto.

Log: `journalctl --user -u nyx -f` o `~/.local/state/nyx/nyx.log` (Windows: `%LOCALAPPDATA%\nyx\nyx.log`). Cada línea es `AAAA-MM-DD HH:MM:SS NIVEL mensaje`; la salida del servicio al journal lleva el mismo formato y pasa el mismo filtro que el fichero. El fichero no crece sin tope: cuando el servicio ve que ha pasado de **1 MiB**, lo convierte en `nyx.log.1` (reemplazando al `.1` anterior) y sigue en un `nyx.log` nuevo. Solo rota el servicio: los demás procesos de nyx (un comando, el icono de bandeja) abren el fichero solo el tiempo de escribir cada línea, así que nunca escriben en el viejo ni impiden la rotación. Si aun así el reemplazo falla (en Windows, otro ny con el fichero abierto justo en ese instante), esa rotación se salta y se reintenta con la línea siguiente.

**Privacidad:** por defecto el log **no guarda nada de lo que dictas ni de lo que nyx dice o responde** —solo tiempos y estado—, así que cualquier proceso tuyo o agente que lo lea para depurar no encuentra tu texto. Con `[log] transcripts = true` se guarda todo el texto (quien ya usaba nyx lo recibe a `true` al actualizar: sigue como estaba). `nyx doctor` dice, en su línea del log, si guarda transcripciones.

## Compatibilidad

| | Tecla global | Pegar | Widget |
|---|---|---|---|
| KDE Plasma (Wayland) | evdev | uinput + wl-clipboard | GTK4 layer-shell ✅ probado |
| Sway, Hyprland, wlroots | evdev | uinput + wl-clipboard | GTK4 layer-shell |
| GNOME (Wayland) | evdev | uinput + wl-clipboard | Tk vía XWayland |
| X11 (cualquier escritorio) | evdev | uinput + xclip | Tk |
| Windows 10/11 | pynput | Ctrl+V | Tk |

El instalador de Linux está probado en Arch/CachyOS, Debian 13, Ubuntu 24.04, Fedora 43 y openSUSE Tumbleweed.

## Desarrollo

```sh
git clone https://github.com/kcurtet/nyx && cd nyx
./install.sh --local      # instala desde el directorio actual
```

Estructura: `nyx/stt.py` (Whisper), `postprocess.py` (reemplazos + LLM), `output.py` (portapapeles + teclas por plataforma), `hotkey.py` (tecla global + control), `ui/` (widgets), `doctor.py`.
