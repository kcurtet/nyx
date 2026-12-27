"""nyx — dictado push-to-talk que entiende tu jerga técnica.

     \\
     (o>
    //\\

Uso:
  nyx                  arranca (widget + tecla global)
  nyx toggle|start|stop|cancel   controla el dictado de una instancia en marcha (atajos del escritorio)
  nyx say "texto"     lee el texto en voz alta (también por stdin: echo hola | nyx say)
  nyx say --brief …   solo las primeras frases + "el resto lo tienes en el panel"
  nyx read            lee el texto seleccionado (igual que Ctrl+;)
  nyx hush            calla
  nyx transcribe F…  audio/vídeo → .md con marcas de tiempo (--format srt|txt, --out DIR, --stdout)
  nyx record          graba una sesión larga y la va transcribiendo (--system: audio del PC, --both: micro + PC)
  nyx record stop     termina la sesión (y nyx record status)
  nyx look "pregunta" mira la pantalla con un modelo de visión local (--window: ventana activa, --all: todo)
  nyx launch "nombre"  abre una app o juego instalado (--list para ver los nombres)
  nyx vol [up|down|mute|N]  volumen del sistema (±10 %, mute conmuta, N fija el porcentaje)
  nyx remind "texto" en <cuándo>  recordatorio one-shot (20m, 1h, 18:00; --list, --cancel N)
  nyx agent [restart]  arranca la orquestadora (herdr si está; si no, pi en segundo plano)
                     solo en modo ordenes (`nyx mode ordenes`); en dictar responde que las órdenes
                     están desactivadas y no lanza nada
                     ("nyx trinity" sigue valiendo como alias silencioso)
  nyx order "texto"   manda una orden a Nyx por texto; en los dos modos (en dictar, sin supervisor).
                     Responde «ok» al instante: el servicio ejecuta la orden en segundo plano (un fallo
                     queda en su log). Lo que solo va en modo ordenes es decir «Nyx, …» al micrófono
                     (`nyx mode ordenes`)
  nyx doctor          comprueba que todo está listo en este equipo
  nyx doctor --test   lo mismo y una prueba de dictado de 5 s por el servicio (mide si va rápido aquí; no pega nada)
  nyx keys            muestra el nombre de las teclas que pulses (para elegir la tecla)
  nyx config          muestra la ruta del archivo de configuración
  nyx mode [dictar|ordenes]  muestra el modo; con argumento lo cambia. Dictar (por defecto): solo
                     dictado, «Nyx, …» se pega como texto. Ordenes: «Nyx, …» va a la orquestadora.
                     Con el servicio en marcha se aplica al instante; el log deja una línea por cambio
  nyx tray            icono en la bandeja del sistema (lo arranca el servicio; [tray] enabled)
"""
from __future__ import annotations

import json
import signal
import sys
import threading
import time
from pathlib import Path

from . import __version__, config
from .config import (  # el vocabulario del modo vive con el dueño de [orders] enabled
    DICTAR,
    MODOS,
    ORDENES,
    ORDENES_DESACTIVADAS,
    log,
    mode_name,
)


def run():
    from . import dictado  # idem (numpy): se lee por módulo para hablar de ESPERA_S cuando se espera, no por valor
    from . import ui as ui_mod
    from .audio import DICTATION_TEST_S, Recorder  # numpy: solo el servicio lo paga, no el CLI ligero
    from .dictado import (  # idem: el VAD (faster_whisper) se carga en su hilo, nunca aquí
        DictadoEnVivo,
        mensaje_de,
    )
    from .hotkey import ControlServer, PushToTalk, is_running, make_listener
    from .orders import Orchestrator, match_wake
    from .output import Output
    from .postprocess import PostProcessor
    from .stt import Transcriber
    from .tts import CARGANDO, DESACTIVADA, LISTA, NO_PEDIDA, Speaker

    if is_running():
        print("nyx ya está en marcha. Usa `nyx toggle` o ciérralo primero.")
        sys.exit(1)

    config.LOG_ROTATE = True  # este proceso es el que rota nyx.log (spec 031, M4); los demás abren y cierran por línea
    cfg = config.load()
    log(f"nyx {__version__} · config: {config.CONFIG_PATH}", level="debug")
    rec = Recorder(cfg["audio"]["samplerate"], cfg["audio"]["device"])
    stt = Transcriber(cfg["stt"])
    post = PostProcessor(cfg["replacements"], cfg["llm"], cfg["stt"]["vocabulary"], cfg["commands"])
    out = Output(cfg["output"])
    ui = ui_mod.create(cfg["ui"]["backend"])
    speaker = Speaker(cfg["tts"]) if cfg["tts"]["enabled"] else None

    def make_orchestrator():
        """La orquestadora, igual en el arranque que al pasar a órdenes en caliente (M2).
        (say se define luego: closure de ligadura tardía.)"""
        return Orchestrator(cfg["orders"], on_say=lambda text, brief=False: say(text, brief=brief))

    def autostart(o):
        """Con [orders] autostart, el supervisor arranca a Nyx como en el arranque."""
        if o and cfg["orders"].get("autostart", True):
            o.start_supervisor()

    orch = make_orchestrator() if cfg["orders"]["enabled"] else None
    modo = mode_name(cfg["orders"]["enabled"])  # el modo del servicio (R1): cambia en caliente, sin releer el fichero
    switch_lock = threading.Lock()  # un cambio de modo cada vez (CLI y tray): serializa persistir, construir y aplicar
    mode_lock = threading.Lock()  # lecturas coherentes de (modo, orquestadora); solo se toma para el intercambio
    lock = threading.Lock()
    state = {"recording": False, "busy": False, "error": "", "gpu_free": False, "testing": False}
    _link_gpu_free(state, stt)
    dictado_vivo = {"hilo": None}  # el hilo de dictado en vivo del dictado en marcha (spec #41, M2): uno por dictado

    def estado() -> tuple[str, object]:
        """(modo, orquestadora) leídos UNA vez y coherentes, en el modo que sea."""
        with mode_lock:
            return modo, orch

    def modo_actual():
        """(modo, orquestadora) para ENRUTAR. En dictar la orquestadora es None para todo el
        servicio (R4), aunque exista una (la de #17, bajo demanda): ningún dictado se enruta por
        su texto fuera del modo órdenes."""
        m, o = estado()
        return m, o if m == ORDENES else None

    def orquestadora_de_ordenes():
        """La orquestadora para una orden EXPLÍCITA (canal «order»), en el modo que sea (R5, M7):
        en dictar no existe al arrancar; se construye al primer uso —bajo el candado del cambio
        de modo: nunca dos construcciones a la vez— y los siguientes la reutilizan. Con autostart,
        la arranca una vez como el primer ciclo del supervisor, pero SIN supervisor: si se cae, no
        se relanza sola (a lo sumo, el «que esté lista para la próxima» de un envío fallido)."""
        nonlocal orch
        with mode_lock:
            if orch is not None:
                return orch
        with switch_lock:
            with mode_lock:
                o = orch
            if o is None:
                o = make_orchestrator()  # puede tardar (herdr server): fuera de mode_lock
                if cfg["orders"].get("autostart", True):
                    ok, msg = o.launch()  # puede tardar (agente de herdr): también fuera de mode_lock
                    log(f"[orden] {'arrancada' if ok else 'no arrancó'} ({o.kind}): {msg}", level="info" if ok else "warn")
                with mode_lock:
                    orch = o
            return o

    def start():
        if speaker and speaker.speaking:  # si empiezas a hablar, se calla
            speaker.stop()
        if stt.model is None:
            stt.load_async()  # D4: GPU libre → la carga arranca al PULSAR (el self-heal la cubre igual)
        with lock:  # la marca de la prueba se pone bajo este mismo candado: nunca dos streams (spec 031, M8)
            if state.get("testing"):
                ui.call(ui.error, "prueba de dictado en curso")
                return
            if state["recording"]:
                return
            # Dictado en vivo (spec #41, M2): con [dictado] en_vivo, un hilo por dictado recibe los bloques
            # del Recorder (su callback solo encola) y va poniendo el texto de cada frase en la píldora.
            # El VAD se carga en ese hilo: start() sigue siendo inmediato (M14). Sin en_vivo, el de hoy.
            vivo = None
            if cfg["dictado"]["en_vivo"]:
                d = cfg["dictado"]
                vivo = DictadoEnVivo(stt, post.apply_rules, lambda texto: ui.call(ui.live_text, texto),
                                     pausa_ms=d["pausa_ms"], max_frase_s=d["max_frase_s"], umbral=d["umbral_vad"])
            rec.on_block = vivo.push if vivo is not None else None
            try:
                rec.start()
            except Exception as e:  # noqa: BLE001
                rec.on_block = None  # sin micrófono no hay hilo: el sumidero no queda colgando de nada
                ui.call(ui.error, f"micrófono: {e}"[:60])
                return
            if vivo is not None:
                try:
                    vivo.start()  # solo con el micrófono abierto
                except Exception as e:  # noqa: BLE001  (sin raise: esto corre en el hilo de la tecla y el del canal)
                    rec.stop()  # como el fallo del micro: se cierra el stream abierto, se retira el sumidero y se avisa
                    rec.on_block = None
                    ui.call(ui.error, f"dictado en vivo: {e}"[:60])
                    return
            dictado_vivo["hilo"] = vivo
            state["recording"] = True
        ui.call(ui.recording, lambda: rec.level)

    def cancel():
        with lock:
            if not state["recording"]:
                return
            state["recording"] = False
            vivo, dictado_vivo["hilo"] = dictado_vivo["hilo"], None
            try:
                rec.stop()
            finally:  # aunque parar el micro falle, se descarta todo: el hilo para y la píldora se oculta; el error sube
                if vivo is not None:
                    vivo.cancel()  # lo que esté en el modelo acaba y se descarta; nada llega a la píldora tras el hide (M8)
                ui.call(ui.hide)

    def stop():
        with lock:
            if not state["recording"]:
                return
            state["recording"] = False
            dur = time.monotonic() - rec.started_at
            vivo, dictado_vivo["hilo"] = dictado_vivo["hilo"], None  # el hilo ya es de este stop, pare o no el micro
            try:
                audio = rec.stop()  # el stream cerrado: ya no llegan bloques
            except Exception:
                if vivo is not None:
                    vivo.cancel()  # sin el audio no hay nada que transcribir: el hilo no queda colgado en su cola
                raise
        if dur < cfg["hotkey"]["min_seconds"]:
            if vivo is not None:
                vivo.cancel()
            ui.call(ui.hide)
            return
        if vivo is not None:
            vivo.close()  # procesa lo pendiente (la última frase incluida) y termina; no se espera aquí (M2)
        ui.call(ui.busy, "transcribiendo" if stt.ready.is_set() else "cargando modelo…")
        state["busy"] = True
        threading.Thread(target=process, args=(audio, vivo, dur), daemon=True).start()

    def process(audio, vivo, dur):
        try:
            _process(audio, vivo, dur)
        finally:
            state["busy"] = False

    def _texto_en_vivo(vivo) -> str | None:
        """El texto del dictado en vivo, o None para ir por el camino de hoy (ruling del orquestador, #48):
        el hilo no llegó a procesar ningún bloque (recorder sin sumidero, en_vivo off), murió (M10 d) o no
        terminó en el plazo (se le cancela); los dos últimos dejan su línea (M9). Si ninguna frase tuvo
        éxito, relanza el último error —dicho antes—: la píldora lo muestra como hoy (D3 b, M10 b). Solo
        ruido → "" («no se ha oído nada», M11), sin hablar con el modelo."""
        if not vivo.esperar():
            vivo.cancel()
            log(f"[dictado] el hilo de dictado en vivo no terminó en {dictado.ESPERA_S:g} s; transcribo al terminar como siempre", level="warn")
            return None
        if vivo.muerto:
            log(f"[dictado] el hilo de dictado en vivo murió ({mensaje_de(vivo.error, vivo.texto)}); transcribo al terminar como siempre",
                level="error")
            return None
        if vivo.bloques == 0:
            return None
        if vivo.frases == 0 and vivo.error is not None:
            log(f"[dictado] ninguna frase transcrita ({vivo.fallos} intento{'s' if vivo.fallos != 1 else ''})", level="error")
            raise vivo.error
        return vivo.texto

    def _process(audio, vivo, dur):
        # Spec 031, M2: con [log] transcripts = false (el defecto) ninguna línea lleva el texto dictado
        # u ordenado. Las líneas de tiempos y estado se escriben igual, sin el texto; las que solo
        # existían para llevarlo ([fix], 🔊) no se escriben; el texto en alcance se oculta en los errores.
        textos: list[str] = []  # lo dictado u ordenado en alcance, para ocultar en una línea de error
        try:
            # Dictado en vivo (spec #41, M3): las frases ya se transcribieron en el hilo, una por una y con
            # su [stt] (M9); aquí se espera a la cola entera y lo de abajo —órdenes, fix, pegado— va UNA vez
            # sobre el total. El [stt] de abajo es del camino de hoy: ahí sí mide la transcripción del audio entero
            # —solo eso, no la espera al hilo de arriba (#52 A1)—.
            texto_vivo = _texto_en_vivo(vivo) if vivo is not None else None
            camino_de_hoy = texto_vivo is None  # sin texto en vivo (en_vivo off, sin bloques, muerto o vencido): como hoy
            t0 = time.monotonic()
            raw = stt.transcribe(audio) if camino_de_hoy else texto_vivo
            textos.append(raw)
            t1 = time.monotonic()
            if camino_de_hoy:
                log(f"[stt {t1 - t0:.2f}s]" + (f" {raw!r}" if config.LOG_TRANSCRIPTS else ""))
            else:
                log(f"[dictado] {vivo.frases} frase{'s' if vivo.frases != 1 else ''} · {dur:.1f} s · {vivo.t_stt:.2f} s transcribiendo")  # M9
            if (o := modo_actual()[1]) is not None:  # R4: solo en órdenes hay enrutado por palabra de activación
                order = match_wake(post.apply_rules(raw), cfg["orders"]["wake_words"])
                if order is not None:
                    textos.append(order)
                    send_order(order, o)
                    return
            res = post.process(raw)
            if res.action:
                log(f"[orden local] {res.action}" + (f" ← {raw!r}" if config.LOG_TRANSCRIPTS else ""))
                ui.call(ui.hide)
                (read_selection if res.action == "read" else hush)()
                return
            text = res.text
            textos.append(text)
            if config.LOG_TRANSCRIPTS and (text != raw or res.send or res.discard):
                flags = (" [envía]" if res.send else "") + (" [descartado]" if res.discard else "")
                log(f"[fix {time.monotonic() - t1:.2f}s] {text!r}{flags}")
            if res.keys:  # «vim»: ANTES que discard (si no, la rama sería muerta)
                out.press(res.keys)
                ui.call(ui.done, f"⌨ {' '.join(res.keys)}")
                return
            if res.discard:
                ui.call(ui.done, "descartado")
                return
            if not text:
                ui.call(ui.error, "no se ha oído nada")
                return
            out.emit(out.finalize(text, res.send))
            if res.send:
                out.press_enter()
            ui.call(ui.done, text + ("  ⏎" if res.send else ""))
        except Exception as e:  # noqa: BLE001
            # str(e), nunca repr(e): repr escapa `\\` y `'` (un dictado «contrabarra» o con comillas) y
            # ocultar() dejaba de encontrar la frase (ronda de arreglo de #35, I1). Los saltos de línea del
            # mensaje se aplanan: una línea de log es una línea física (el doctor lee la última de [tts])
            mensaje = config.ocultar(str(e), *textos).replace("\n", " ")
            log("[error]", f"{type(e).__name__}: {mensaje}", level="error")
            ui.call(ui.error, mensaje[:60])  # el backend `none` lo deja en el log (⚠)

    def toggle():
        (stop if state["recording"] else start)()

    # ------------------------------------------------------------- órdenes
    def send_order(order: str, o=None):
        """Orden explícita (canal «order», y el enrutado de arriba). `o`: la orquestadora ya leída
        por el llamante; si no, aquí —en cualquier modo, bajo demanda en dictar (M7)."""
        name = cfg["orders"]["agent"]
        order = order.strip()
        if not order:  # antes de resolver la orquestadora: una orden vacía no es un «uso explícito» (M7)
            ui.call(ui.done, f"{name}: ¿sí?")
            say("Dime.")
            return
        if o is None:
            o = orquestadora_de_ordenes()
        if speaker is not None and speaker.state != LISTA:
            speaker.load_async()  # en segundo plano: el envío no espera y la respuesta ya tiene la voz (R7)
        log(f"[orden → {name}] {order!r}" if config.LOG_TRANSCRIPTS else f"[orden → {name}] {len(order)} caracteres")
        ok, msg = o.send(order)
        if ok:
            ui.call(ui.done, f"→ {name}: {order}")
        else:
            ui.call(ui.error, msg)
            say(msg)

    # ------------------------------------------------------------- leer en voz alta
    def say(text: str, brief: bool = False):
        if speaker is None:
            log("[tts] desactivado en la config ([tts] enabled = false)")
            return
        text = (text or "").strip()
        if not text:
            ui.call(ui.error, "nada que leer")
            return
        if speaker.state != LISTA:  # no pedida, fallida o cargándose en segundo plano: esta petición va a esperar
            ui.call(ui.busy, "cargando voz…")
        log(f"[tts] leyendo {len(text)} caracteres")

        from .tts import normalize

        shown = " ".join(normalize(text).split())  # el original, no la versión fonética
        shown = shown if len(shown) <= 60 else shown[:57] + "…"
        ok = speaker.say(
            text,
            brief=brief,
            on_start=lambda _spoken: ui.call(ui.speaking, lambda: speaker.level, shown),
            on_end=lambda: ui.call(ui.hide),
        )
        if not ok:
            ui.call(ui.error, "no se pudo leer (mira el log)")

    def hush():
        if speaker and speaker.speaking:
            speaker.stop()
            ui.call(ui.hide)

    def read_selection():
        if speaker and speaker.speaking:  # segunda pulsación: callar
            hush()
            return
        say(out.selection(cfg["tts"].get("selection", "copy")))

    def load_model():
        try:
            stt.load()
            ui.call(ui.done, "listo para dictar")
        except Exception as e:  # noqa: BLE001
            log("[stt] error cargando modelo:", repr(e), level="error")
            ui.call(ui.error, f"modelo: {e}"[:60])

    def on_ready():
        ui.busy("cargando modelo…")
        threading.Thread(target=load_model, daemon=True).start()
        combos = []
        if speaker:  # la voz NO se carga aquí: bajo demanda, la primera vez que hace falta (spec 010, D4/R7)
            combos.append((cfg["tts"]["key"], read_selection))
        ptt = PushToTalk(cfg["hotkey"]["mode"], start, stop, cancel)
        try:
            make_listener(cfg["hotkey"]["key"], ptt, combos, cfg["hotkey"].get("ctrl_keys")).start()
        except Exception as e:  # noqa: BLE001
            log(f"[hotkey] no disponible ({e}); usa `nyx toggle` desde un atajo del escritorio", level="warn")
        def status(_payload: str = "") -> str:
            import json

            m, o = estado()  # una sola lectura: nunca un status a mitad de cambio (en dictar, la de #17)
            # Estado de la voz (spec 010, criterio 8; contrato para el doctor, #20): tts_state es la
            # verdad — desactivada ([tts] enabled = false) | no_pedida (aún sin cargar: nadie la ha
            # pedido, o «Liberar GPU» la descargó) | cargando | lista | fallida (el último intento
            # falló; la siguiente petición reintenta) —, con los valores de nyx.tts.ESTADOS_VOZ.
            # tts_ready / tts_loading (compatibilidad): lista; y veredicto pendiente (no_pedida o
            # cargando), es decir «sin la voz pero sin fallo» — nunca True en fallida ni en desactivada.
            voz = speaker.state if speaker is not None else DESACTIVADA
            return json.dumps({
                "version": __version__,
                "stt_ready": stt.model is not None,
                "stt_device": stt.device,
                "tts_state": voz,
                "tts_ready": voz == LISTA,
                "tts_loading": voz in (NO_PEDIDA, CARGANDO),
                "recording": state["recording"],
                "busy": state["busy"] or stt.lock.locked(),
                "gpu_free": state["gpu_free"],
                "speaking": bool(speaker and speaker.speaking),
                "dictation_key": cfg["hotkey"]["key"],
                "read_key": cfg["tts"]["key"],
                "mode": m,  # M4: el tray y el doctor no releen el fichero
                "orders": cfg["orders"]["agent"] if o else None,
                "nyx": ({"backend": o.kind, "state": o.status(max_age=5), "reason": o.reason}
                        if o else None),
                "session": ({"path": str(session["s"].path), "elapsed": session["s"].elapsed,
                             "kind": session["s"].kind} if session["s"] else None),
            })

        # ------------------------------------------------- sesiones y notas de voz
        session = {"s": None}
        session_lock = threading.Lock()

        def notify(title: str, body: str = ""):
            import shutil
            import subprocess

            if config.IS_LINUX and shutil.which("notify-send"):
                subprocess.Popen(["notify-send", "-a", "nyx", "-i", "audio-input-microphone", title, body])

        def record_start(payload: str) -> str:
            import json
            from pathlib import Path

            from .session import Session, default_dir

            req = json.loads(payload or "{}")
            with session_lock:
                if session["s"]:
                    return json.dumps({"ok": False, "error": f"ya hay una sesión grabando en {session['s'].path}"})
                with lock:  # la prueba de dictado tiene el micrófono (y ella espera a este candado: nunca dos streams)
                    if state.get("testing"):
                        return json.dumps({"ok": False, "error": BLOQUEO_PRUEBA})
                rc = cfg["record"]
                out = Path(req["out"]).expanduser() if req.get("out") else \
                    default_dir(rc) / time.strftime("sesion-%Y-%m-%d-%H%M.md")
                try:
                    s = Session(stt, post.apply_rules, req.get("mic", True), req.get("system", False), out,
                                labels=tuple(rc["labels"]), mic_device=rc["mic_device"])
                    s.start()
                except Exception as e:  # noqa: BLE001
                    return json.dumps({"ok": False, "error": str(e)})
                session["s"] = s
            notify("Grabando sesión", f"{s.kind} → {out}")
            return json.dumps({"ok": True, "path": str(out), "kind": s.kind})

        def record_stop(_payload: str = "") -> str:
            import json

            with session_lock:
                s, session["s"] = session["s"], None
            if s is None:
                return json.dumps({"ok": False, "error": "no hay ninguna sesión grabando"})
            path = s.stop()
            notify("Sesión guardada", f"{len(s.segments)} fragmentos → {path}")
            return json.dumps({"ok": True, "path": str(path), "segments": len(s.segments), "elapsed": s.elapsed})

        if cfg["notes"]["enabled"]:
            from .session import NotesWatcher, note_preview, notes_dirs
            from .transcribe import transcribe_file

            def note_done(src, md):
                notify(f"Nota de voz: {src.name}", note_preview(md))

            NotesWatcher(notes_dirs(cfg["notes"], cfg["record"]), cfg["notes"]["extensions"],
                         lambda p: transcribe_file(stt, post.apply_rules, p, opts=cfg["transcribe"])[0],
                         notify=note_done).start()

        def transcribe_req(payload: str) -> str:
            import json

            from .transcribe import run_request

            log(f"[transcribe] {payload[:200]}", level="debug")
            res = run_request(stt, post.apply_rules, json.loads(payload))
            for line in res["log"]:
                log(f"[transcribe] {line}", level="error" if line.startswith("✘") else "info")
            return json.dumps(res, ensure_ascii=False)

        if cfg["tray"]["enabled"]:
            start_tray()
        autostart(orch)

        def agent_start(_payload: str = "") -> str:
            o = modo_actual()[1]
            if o is None:  # dictar: ni arranca ni reinicia nada (R6), aunque exista la de #17
                return ORDENES_DESACTIVADAS
            return o.launch()[1]

        def agent_restart(_payload: str = "") -> str:
            o = modo_actual()[1]
            if o is None:
                return ORDENES_DESACTIVADAS
            if o.kind == "pi":
                o.stop()
            elif o.kind == "herdr":
                from .orders import _herdr

                code, data, _ = _herdr("agent", "get", o.agent)
                ws = ((data or {}).get("result", {}).get("agent") or {}).get("workspace_id")
                if ws:
                    _herdr("workspace", "close", ws)
            return o.launch()[1]

        def session_new(_payload: str = "") -> str:
            o = modo_actual()[1]
            if o is None:
                return ORDENES_DESACTIVADAS
            return o.new_session()

        def set_mode(payload: str) -> str:
            """Comando de control "mode" (spec 010, R1/R10; lo mandan el CLI y el tray, #19):
            payload JSON {"mode": "dictar"|"ordenes", "source": "CLI"|"tray"}. Persiste el flag
            (el escritor de #14) y aplica el cambio en caliente. Responde {"ok": true, "mode",
            "changed"} o {"ok": false, "persisted", "error"}: con persisted false no cambia nada
            (ni la config ni el servicio); con persisted true la config ya dice el modo pedido."""
            nonlocal orch, modo
            try:
                req = json.loads(payload or "{}")
            except ValueError:
                req = {}
            target, origen = req.get("mode"), str(req.get("source") or "").strip()
            if target not in MODOS:
                return json.dumps({"ok": False, "persisted": False, "error": f"«{target}» no es un modo ({'|'.join(MODOS)})"})
            if origen not in config.ORIGENES:
                return json.dumps({"ok": False, "persisted": False,
                                   "error": f"«{origen}» no es un origen ({' | '.join(config.ORIGENES)})"})
            with switch_lock:
                try:
                    config.set_orders_enabled(MODOS[target])  # TOML inválido: nada escrito ni cambiado
                except (ValueError, OSError) as e:
                    return json.dumps({"ok": False, "persisted": False, "error": str(e)})
                de = modo
                if target == de:
                    return json.dumps({"ok": True, "mode": de, "changed": False})
                try:
                    with mode_lock:
                        actual = orch  # la de #17 (construida bajo demanda en dictar): se reutiliza, no se duplica
                    nuevo = (actual if actual is not None else make_orchestrator()) if target == ORDENES else None  # M2; puede tardar (herdr)
                except Exception as e:  # noqa: BLE001  (en el arranque abortaría el servicio; aquí se informa)
                    return json.dumps({"ok": False, "persisted": True, "error": str(e)})
                with mode_lock:  # breve: quien dicta o pregunta el status nunca ve el cambio a medias
                    viejo, orch, modo = orch, nuevo, target  # a dictar, el enrutado se apaga ANTES de standby()
                nota = ""
                try:
                    if target == ORDENES:
                        autostart(nuevo)
                    else:  # M1: supervisor parado y residente terminado; el one-shot en vuelo sigue su curso
                        viejo.standby()
                except Exception as e:  # noqa: BLE001
                    nota = f"no se ha podido aplicar del todo ({e})"
                config.log_mode_change(de, target, origen, nota)  # R10: después de aplicar
            return json.dumps({"ok": True, "mode": modo, "changed": True})

        def dictation_test(_payload: str = "") -> str:
            """Comando de control "dictation-test" (`nyx doctor --test`, spec 031 M8): la prueba de
            dictado por el camino real — el micrófono y el modelo residente del servicio — sin pegar
            nada. Responde JSON {"ok": true, record_s, transcribe_s, rtf, text, device} o
            {"ok": false, error}; nunca un traceback por el canal."""
            with session_lock, lock:  # guarda y marca bajo candado (este orden en todas partes): dos pruebas a la vez,
                bloqueo = bloqueo_de_prueba(state, session)  # o una sesión que arranque, no caben sobre el micrófono
                if bloqueo:
                    return json.dumps({"ok": False, "error": bloqueo})
                state["testing"] = state["busy"] = True  # el status la ve ocupada y gpu_toggle no descarga el modelo a mitad
            if speaker and speaker.speaking:  # si ibas hablando, te callas: como start(), y fuera de los candados (un stop()
                speaker.stop()  # es un join de hasta 2 s); nadie arranca un dictado entretanto: start() mira testing bajo candado
            try:
                prueba = Recorder(cfg["audio"]["samplerate"], cfg["audio"]["device"])  # otro Recorder, el mismo micrófono
                res = prueba_de_dictado(prueba, stt, DICTATION_TEST_S, ui)
                return json.dumps({"ok": True, **res})
            except Exception as e:  # noqa: BLE001
                # La línea de error, como en un dictado (_process): el doctor solo ve str(e) por el canal.
                # Ni el Recorder ni el modelo llevan texto dictado en sus excepciones: nada que ocultar.
                log("[test]", f"{type(e).__name__}: {str(e)}".replace("\n", " "), level="error")
                return json.dumps({"ok": False, "error": str(e)})
            finally:
                state["testing"] = state["busy"] = False

        ControlServer({"start": start, "stop": stop, "toggle": toggle, "cancel": cancel,
                       "say": say, "say-brief": lambda t: say(t, brief=True),
                       "read": read_selection, "hush": hush, "order": send_order,
                       "gpu": lambda _p="": gpu_toggle(state, stt, speaker, session,
                                                        lambda m: ui.call(ui.error, m)),
                       "transcribe": transcribe_req, "status": status,
                       "record-start": record_start, "record-stop": record_stop,
                       "agent-start": agent_start, "agent-restart": agent_restart,
                       "session": session_new,
                       "mode": set_mode,
                       "dictation-test": dictation_test,
                       "ping": lambda: None}).start()

    def start_tray():
        import importlib.util
        import subprocess

        from .platform_env import clean_child_env

        # Solo comprobar que existe: importarlo aquí cargaría GTK3 junto al GTK4 del widget.
        if importlib.util.find_spec("pystray") is None:
            log("[tray] sin icono de bandeja: instala pystray", level="warn")
            return
        # Proceso aparte (GTK3 vs GTK4) y sin nuestro LD_PRELOAD; se cierra solo si el servicio cae.
        flags = {"creationflags": 0x08000000} if config.IS_WINDOWS else {}  # CREATE_NO_WINDOW
        subprocess.Popen([sys.executable, "-m", "nyx", "tray"], env=clean_child_env(), **flags)
        log("[tray] icono de bandeja en marcha")

    signal.signal(signal.SIGINT, signal.SIG_DFL)
    ui.run(on_ready)


# ------------------------------------------------------------- modo dictar|ordenes: entrada/salida del CLI (spec 010, R3)
# Los nombres (DICTAR, ORDENES, MODOS) y mode_name() están en config, junto al dueño de la clave.


def active_mode() -> str:
    """El modo activo: el del status si hay servicio en marcha; si no, el de la config.
    (Un servicio anterior a esta versión no publica «mode»: se cae a la config.)"""
    from .hotkey import send_command

    try:
        st = json.loads(send_command("status"))
    except (OSError, ValueError):  # canal cerrado (sin servicio) o status ilegible
        st = {}
    if st.get("mode"):
        return st["mode"]
    return _modo_de_la_config("mode")


def _modo_de_la_config(cmd: str) -> str:
    """El modo que dice la config (D2). Ante una config ilegible, sale con el motivo del parser
    bajo el nombre del subcomando que lo pidió, sin traceback."""
    try:
        return mode_name(config.load()["orders"]["enabled"])
    except (ValueError, OSError) as e:  # TOMLDecodeError (ValueError) o error de I/O: sin traceback
        sys.exit(f"nyx {cmd}: no se ha podido leer la configuración ({e})")


def _persistir(modo: str) -> None:
    """Sin servicio en marcha (o sin respuesta): el CLI cambia la config y deja él mismo la
    línea R10. Idempotente: si el servicio ya persistió, no reescribe ni duplica la línea."""
    try:
        de = mode_name(config.set_orders_enabled(MODOS[modo]))
    except (ValueError, OSError) as e:  # TOMLDecodeError del parser, red de seguridad del escritor, I/O
        sys.exit(f"nyx mode: no se ha cambiado nada ({e})")
    if de != modo:
        config.log_mode_change(de, modo, config.ORIGEN_CLI)


def mode(args: list[str]) -> None:
    """`nyx mode`: imprime el modo activo (dictar | ordenes). `nyx mode dictar|ordenes` persiste
    la config (el escritor de #14) y, con el servicio en marcha, lo aplica en caliente por el
    canal de control (spec 010, R1/R3); sin servicio, aplica en el próximo arranque."""
    if not args:
        print(active_mode())
        return
    if args[0] not in MODOS:
        sys.exit(f"nyx mode: «{args[0]}» no es un modo  (usa: nyx mode [{'|'.join(MODOS)}])")
    target = args[0]
    from .hotkey import send_command

    try:
        reply = send_command("mode", json.dumps({"mode": target, "source": config.ORIGEN_CLI}), timeout=30)
    except TimeoutError:  # el canal aceptó la conexión: nyx vivo pero ocupado — no es «parado» (#5)
        _persistir(target)
        print(f"{target} — guardado en la config, pero nyx no responde (ocupado): no he podido confirmar "
              "el cambio en caliente; compruébalo con `nyx mode` o reinténtalo en un momento")
        return
    except OSError:  # canal cerrado: sin servicio (R3)
        _persistir(target)
        print(f"{target} — se aplicará en el próximo arranque")
        return
    res = config.interpretar_respuesta_mode(reply)  # la misma lectura que hace el tray (#19)
    if res.desconocido:
        # servicio de la versión anterior (0.4.0 sin reiniciar): no conoce «mode» y responde «unknown»;
        # o el servidor contestó «error: …». Como en #15: persistir, dejar la línea R10 y avisar de
        # que aplica al reiniciar (no se pierde el cambio).
        _persistir(target)
        print(f"{target} — se aplicará al reiniciar el servicio — "
              f"nyx no confirma el cambio (respuesta: «{res.error}»)")
        return
    if not res.ok:
        if res.persistido:
            sys.exit(f"nyx mode: guardado en la config, pero no se ha podido aplicar en caliente ({res.error}); "
                    "reinicia el servicio")
        sys.exit(f"nyx mode: no se ha cambiado nada ({res.error})")
    print(f"{target} — ya está en {target}" if not res.cambio else f"{target} — aplicado en caliente")


# ------------------------------------------------------------- modo GPU libre (spec 006)
def gpu_toggle(state: dict, stt, speaker, session: dict, notify) -> str:
    """Comando de control "gpu": entra/sale del modo GPU libre (modelos fuera de memoria,
    servicio y config vivos). Devuelve "" si alternó; con trabajo en curso RECHAZA (spec A5)
    y devuelve el aviso. El gate combina señales (spec D1): la llave del modelo sola no basta
    (la grabación entre keydown y release no la toma; una sesión la suelta entre bloques)."""
    if not state.get("gpu_free"):
        if (state.get("recording") or state.get("busy") or session.get("s")
                or stt.lock.locked() or (speaker is not None and speaker.speaking)):
            msg = "espera a que termine lo que está haciendo nyx"
            notify(msg)
            return msg
        stt.unload()  # bajo llave: si una carga/inferencia llegó antes, espera y luego descarga
        if speaker is not None:
            speaker.unload()
        state["gpu_free"] = True
        return ""
    state["gpu_free"] = False
    stt.load_async()  # salir: recarga en segundo plano (guard: no duplica una carga en marcha)
    return ""


def _link_gpu_free(state: dict, stt) -> None:
    """D4b (spec 006): toda recarga exitosa de WHISPER (dictado, fichero, sesión… desde cualquier
    camino) apaga el modo — el status y el tray nunca mienten. La voz NO: se carga bajo demanda
    también en GPU libre y no toca el modo (spec 010, D8). Asignación de dict: thread-safe."""

    def loaded():
        state["gpu_free"] = False

    stt.on_loaded = loaded


# ------------------------------------------------------------- prueba de dictado (`nyx doctor --test`, spec 031 M8)


BLOQUEO_PRUEBA = "ya hay una prueba de dictado en curso; espera a que acabe"


def bloqueo_de_prueba(state: dict, session: dict) -> str | None:
    """Por qué no puede correr la prueba de dictado, o None si puede. Con un dictado en marcha no
    entra: no caben dos streams sobre el micrófono (y si está transcribiendo, el modelo está ocupado);
    tampoco con otra prueba en curso ni con una sesión de `nyx record` grabando por el micrófono.
    La voz hablando no bloquea; se calla el manejador, como al empezar a dictar."""
    if state.get("testing"):
        return BLOQUEO_PRUEBA
    if state.get("recording") or state.get("busy"):
        return "hay un dictado en marcha; espera a que acabe"
    if session.get("s"):
        return "hay una sesión grabando; párala con `nyx record stop` o espera a que acabe"
    return None


def prueba_de_dictado(rec, stt, duracion: float, ui) -> dict:
    """La prueba de `nyx doctor --test`: graba `duracion` s con `rec` (un Recorder sobre el micrófono
    del servicio), transcribe con el modelo residente `stt` y NO pega nada. `ui` es el widget del
    servicio: la píldora muestra «grabando» durante la siesta, «cargando modelo…» si el modelo está
    descargado (GPU libre) —se recarga como en un dictado, pero ANTES del cronómetro, para que el RTF
    mida solo la transcripción—, «transcribiendo» durante la transcripción, y se oculta al terminar,
    también si el micrófono o la carga fallan (el error sube tal cual: es el mensaje claro del
    Recorder o del modelo). Una línea de log con los tiempos. Devuelve los segundos de grabación y de
    transcripción, el RTF (transcripción / grabación), el texto y el dispositivo del modelo."""
    ui.call(ui.recording, lambda: rec.level)
    try:
        rec.start()
        time.sleep(duracion)
        audio = rec.stop()
        rec_s = time.monotonic() - rec.started_at
        if stt.model is None:
            ui.call(ui.busy, "cargando modelo…")
            stt.load()
            stt.ready.wait()  # load() vuelve en seguida si otra carga iba en marcha: esta espera a la suya
        ui.call(ui.busy, "transcribiendo")
        t0 = time.monotonic()
        text = stt.transcribe(audio)
        t_s = time.monotonic() - t0
    finally:
        ui.call(ui.hide)
    rtf = t_s / rec_s if rec_s > 0 else 0.0  # un reloj grueso (GetTickCount64, Windows < 3.13) puede no avanzar
    # Spec 031, M2: el texto reconocido solo va al log con [log] transcripts = true (leído al escribir)
    log(f"[test] grabación {rec_s:.2f} s · transcripción {t_s:.2f} s · RTF {rtf:.2f}"
        + (f" · {text!r}" if config.LOG_TRANSCRIPTS else ""))
    return {"record_s": rec_s, "transcribe_s": t_s, "rtf": rtf, "text": text, "device": stt.device}


def keys():
    if config.IS_WINDOWS:
        from pynput import keyboard

        print("Pulsa teclas (Ctrl+C para salir)…")
        with keyboard.Listener(on_press=lambda k: print(k)) as lst:
            lst.join()
        return
    import selectors

    import evdev
    from evdev import ecodes

    from .output import teclado_simulado

    sel = selectors.DefaultSelector()
    for p in evdev.list_devices():
        try:
            d = evdev.InputDevice(p)
        except OSError:
            continue
        if ecodes.EV_KEY in d.capabilities() and not teclado_simulado(d.name):
            sel.register(d, selectors.EVENT_READ)
    if not sel.get_map():
        sys.exit("No puedo leer ningún teclado: añade tu usuario al grupo `input` y vuelve a iniciar sesión.")
    print("Pulsa teclas (Ctrl+C para salir)…")
    while True:
        for k, _ in sel.select():
            for ev in k.fileobj.read():
                if ev.type == ecodes.EV_KEY and ev.value == 1:
                    name = ecodes.KEY.get(ev.code, ev.code)
                    print(name[0] if isinstance(name, list) else name)


def _utf8_console() -> None:
    """La consola de Windows usa cp1252 por defecto: sin esto, ✔/✘/· rompen `nyx doctor`."""
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if stream is not None and enc != "utf8" and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def main():
    _utf8_console()
    args = sys.argv[1:]
    cmd = args[0] if args else "run"
    if cmd in ("-h", "--help", "help"):
        print(__doc__)
        return
    if cmd in ("-V", "--version", "version"):
        print(__version__)
        return
    from . import migrate

    for msg in migrate.run():  # rutas viejas de jerga → nyx, antes de tocar la config
        log("[migración]", msg)
    if cmd == "look":
        from .vision import main as look_main

        sys.exit(look_main(args[1:], config.load()["vision"]))
    if cmd == "launch":  # ANTES de prepare(): resolver y lanzar sin el LD de CUDA de nyx
        from .launch import main as launch_main

        sys.exit(launch_main(args[1:]))
    if cmd == "vol":  # ANTES de prepare(): pactl no necesita el LD de CUDA de nyx
        from .vol import main as vol_main

        sys.exit(vol_main(args[1:]))
    if cmd == "remind":  # ANTES de prepare(): systemd-run no necesita el LD de CUDA de nyx
        from .remind import main as remind_main

        sys.exit(remind_main(args[1:]))
    if cmd in ("agent", "trinity"):  # "trinity": alias silencioso una versión (spec 003, D4)
        from .hotkey import is_running, send_command

        sub = "agent-restart" if args[1:2] == ["restart"] else "agent-start"
        if is_running():  # el servicio la gestiona (también sin herdr, en segundo plano)
            print(send_command(sub, timeout=120))
            return
        if _modo_de_la_config("agent") == DICTAR:  # D6/R6: antes de tocar backend (la elección puede arrancar un herdr server)
            sys.exit(ORDENES_DESACTIVADAS)
        from .orders import launch

        sys.exit(launch(config.load()["orders"]))
    if cmd == "record":
        import json

        from .hotkey import send_command

        sub = args[1] if len(args) > 1 else ""
        try:
            if sub == "stop":
                res = json.loads(send_command("record-stop", timeout=None))
            elif sub == "status":
                st = json.loads(send_command("status")).get("session")
                print(f"grabando ({st['kind']}) desde hace {int(st['elapsed'])} s → {st['path']}" if st else "no hay sesión grabando")
                return
            else:
                flags = set(args[1:])
                req = {"mic": "--system" not in flags or "--both" in flags,
                       "system": "--system" in flags or "--both" in flags}
                if "--out" in args:
                    req["out"] = str(Path(args[args.index("--out") + 1]).expanduser().resolve())
                res = json.loads(send_command("record-start", json.dumps(req), timeout=30))
        except OSError:
            sys.exit("nyx no está en marcha")
        if not res.get("ok"):
            sys.exit(f"nyx record: {res.get('error')}")
        print(res["path"])
        return
    if cmd in ("start", "stop", "toggle", "cancel", "read", "hush", "say", "order"):
        from .hotkey import send_command

        payload = ""
        if cmd in ("say", "order"):
            rest = args[1:]
            if cmd == "say" and rest[:1] == ["--brief"]:  # resumen hablado: corta por frases
                cmd, rest = "say-brief", rest[1:]
            payload = " ".join(rest) if rest else ("" if sys.stdin.isatty() else sys.stdin.read())
            if not payload.strip():
                sys.exit(f'uso: nyx {cmd} "texto"   o   echo "texto" | nyx {cmd}')
        try:
            print(send_command(cmd, payload))
        except OSError:
            sys.exit("nyx no está en marcha")
        return
    if cmd == "config":
        print(config.ensure_config())
        return
    if cmd == "mode":  # ANTES de prepare(): solo lee la config y el canal de control
        mode(args[1:])
        return
    if cmd == "keys":
        keys()
        return
    if cmd == "tray":  # ANTES de prepare(): sin LD_PRELOAD de GTK4 (AppIndicator usa GTK3)
        from .tray import main as tray_main

        sys.exit(tray_main())

    from .platform_env import prepare

    prepare()  # puede re-ejecutar el proceso con el entorno CUDA/GTK correcto
    if cmd == "transcribe":
        from .transcribe import main as transcribe_main

        sys.exit(transcribe_main(args[1:], config.load()))
    if cmd == "doctor":
        from .doctor import _doctor_prueba, doctor

        con_test = "--test" in args[1:]  # nyx doctor --test (spec 031, M8); otros argumentos, ignorados
        sys.exit(doctor(prueba=_doctor_prueba if con_test else None))
    if cmd == "run":
        run()
        return
    sys.exit(f"comando desconocido: {cmd}\n{__doc__}")
