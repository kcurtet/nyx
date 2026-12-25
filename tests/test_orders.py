import json
import os
import re
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

import nyx.orders as o
from nyx.config import DEFAULTS

CFG = {**DEFAULTS["orders"], "isolated": True}


def _ensure_fake(ok: bool, why: str = ""):
    """Stub de _ensure_herdr_server para choose_backend: responde siempre (ok, why).
    (El que muta entre picks — has["ensure"] — sigue siendo un lambda con clausura.)"""
    return lambda timeout=8.0: (ok, why)


def test_eleccion_de_backend(monkeypatch):
    has = {"pi": True, "herdr": True, "ensure": True}
    monkeypatch.setattr(o.shutil, "which", lambda c: f"/usr/bin/{c}" if has.get(c) else None)
    monkeypatch.setattr(o, "_ensure_herdr_server", lambda timeout=8.0: (has["ensure"], ""))
    assert o.choose_backend(CFG) == ("herdr", "")
    has["ensure"] = False  # auto: ensure falla → pi, sin sermón
    assert o.choose_backend(CFG) == ("pi", "")
    has["herdr"] = False
    assert o.choose_backend(CFG) == ("pi", "")
    has["pi"] = False
    kind, why = o.choose_backend(CFG)  # pi primero: sin tocar herdr en una máquina sin pi
    assert kind is None and "falta pi" in why


def test_backend_herdr_explicito_sin_fallback(monkeypatch):  # A2
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/c")
    monkeypatch.setattr(o, "_ensure_herdr_server", _ensure_fake(False, "herdr server no responde"))
    kind, why = o.choose_backend({**CFG, "backend": "herdr"})
    assert kind is None and "arrancar herdr" in why  # error claro, sin caer a pi
    # y sin memoizar: el siguiente pick (supervisor) reintenta el ensure
    monkeypatch.setattr(o, "_ensure_herdr_server", _ensure_fake(True))
    assert o.choose_backend({**CFG, "backend": "herdr"}) == ("herdr", "")


def test_backend_herdr_sin_instalar(monkeypatch):
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    kind, why = o.choose_backend({**CFG, "backend": "herdr"})
    assert kind is None and "no está instalado" in why


def test_orquestador_sin_pi_dice_por_que(monkeypatch):
    monkeypatch.setattr(o.shutil, "which", lambda c: None)
    orch = o.Orchestrator(CFG)
    ok, msg = orch.send("hola")
    assert not ok and "falta pi" in msg
    assert orch.kind is None and orch.status() is None


FAKE_PI = r'''#!/usr/bin/env python3
import json, sys, time
for line in sys.stdin:
    cmd = json.loads(line)
    with open(sys.argv[-1] if sys.argv[-1].endswith(".jsonl") else "/dev/null", "a") as f:
        pass
    print(json.dumps({"type": "agent_start"}), flush=True)
    time.sleep(0.3)
    print(json.dumps({"type": "agent_end", "messages": [], "got": cmd}), flush=True)
'''


@pytest.mark.skipif(sys.platform == "win32", reason="pi falso como script ejecutable de Unix")
def test_backend_pi_rpc(tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "pi"
    fake.parent.mkdir()
    fake.write_text(FAKE_PI)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(o, "STATE_DIR", tmp_path / "state")
    (tmp_path / "state").mkdir()
    b = o.PiRpcBackend(CFG)
    b.sessions = tmp_path / "state" / "s"
    assert b.status() is None
    ok, _ = b.launch()
    assert ok and b.status() == "idle"
    ok, _ = b.send("¿qué hora es?")
    assert ok and b.status() == "working"
    deadline = time.time() + 5
    while b.status() != "idle" and time.time() < deadline:
        time.sleep(0.05)
    assert b.status() == "idle"
    b.stop()
    assert b.status() is None
    assert json.dumps  # usado por el pi falso


FAKE_PI_P = r'''#!/usr/bin/env python3
import json, os, sys, time
if os.environ.get("NYX_FAKE_LOG"):
    with open(os.environ["NYX_FAKE_LOG"], "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\n")
time.sleep(float(os.environ.get("NYX_FAKE_SLEEP", "0")))
rc = int(os.environ.get("NYX_FAKE_RC", "0"))
out = os.environ.get("NYX_FAKE_OUT", "hecho")
if out:
    print(out, flush=True)
sys.exit(rc)
'''


def _fake_pi_oneshot(tmp_path, monkeypatch, **env):
    """pi falso para el backend efímero: loggea argv+cwd en NYX_FAKE_LOG y responde según
    NYX_FAKE_OUT / NYX_FAKE_RC / NYX_FAKE_SLEEP (patrón FAKE_PI: nunca un pi real en CI)."""
    fake = tmp_path / "bin" / "pi"
    fake.parent.mkdir(exist_ok=True)
    fake.write_text(FAKE_PI_P)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(o, "STATE_DIR", tmp_path / "state")
    (tmp_path / "state").mkdir(exist_ok=True)
    log = tmp_path / "spawns.jsonl"
    monkeypatch.setenv("NYX_FAKE_LOG", str(log))
    for k, v in env.items():
        monkeypatch.setenv(k, str(v))
    return log


def _said(said, n=1, deadline=5.0):
    """Espera (sin dormir de más) a que on_say haya sido llamado n veces."""
    end = time.time() + deadline
    while time.time() < end:
        if len(said) >= n:
            return said[:n]
        time.sleep(0.05)
    raise AssertionError(f"on_say llamado {len(said)} veces, esperaba {n}")


def _spawns(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


def _wait_spawns(log, n=1, deadline=5.0):
    """Espera a que el pi falso haya loggeado n spawns (arranca en su propio proceso)."""
    end = time.time() + deadline
    while time.time() < end:
        if log.exists() and len(_spawns(log)) >= n:
            return _spawns(log)
        time.sleep(0.05)
    raise AssertionError(f"{len(_spawns(log)) if log.exists() else 0} spawns, esperaba {n}")


@pytest.mark.skipif(sys.platform == "win32", reason="pi falso como script ejecutable de Unix")
def test_efimero_arranca_y_habla(tmp_path, monkeypatch):  # A1: one-shot con --continue y voz del backend
    log = _fake_pi_oneshot(tmp_path, monkeypatch)
    said = []
    b = o.EfimeroBackend(CFG, on_say=lambda t, brief=False: said.append((t, brief)))
    ok, msg = b.send("¿qué branch tengo?")
    assert ok and msg == ""  # no bloquea el hilo de voz
    text, brief = _said(said)[0]
    assert text == "hecho" and brief is True  # respuesta SOLO por voz, breve
    assert b.status() == "idle"  # muere al terminar
    assert len(_spawns(log)) == 1  # UN pi one-shot
    argv = _spawns(log)[0]["argv"]
    assert "-p" in argv and "--continue" in argv
    assert argv[argv.index("--") + 1] == "¿qué branch tengo?"  # «--» justo antes de la orden
    assert argv[argv.index("--session-dir") + 1] == str(b.sessions)  # la sesión compartida del backend pi
    assert not any(a.endswith("voice.ts") for a in argv)  # sin voice.ts: la voz la pone el backend
    assert _spawns(log)[0]["cwd"] == str(Path.home())  # cwd pinneado (pi agrupa sesiones por cwd)


@pytest.mark.skipif(sys.platform == "win32", reason="pi falso como script ejecutable de Unix")
def test_efimero_rechaza_ocupada(tmp_path, monkeypatch):  # A2: trabajando → rechazo, sin cola
    log = _fake_pi_oneshot(tmp_path, monkeypatch, NYX_FAKE_SLEEP="10")
    b = o.EfimeroBackend(CFG, on_say=lambda t, brief=False: None)
    ok, _ = b.send("primera")
    assert ok and b.status() == "working"
    ok, msg = b.send("segunda")
    assert not ok and "ocupada" in msg
    assert len(_wait_spawns(log)) == 1  # NO se lanza otro pi
    b.stop()
    assert b.status() == "idle"


@pytest.mark.skipif(sys.platform == "win32", reason="pi falso como script ejecutable de Unix")
def test_efimero_error_sin_salida(tmp_path, monkeypatch):  # A3: exit != 0 sin stdout → voz de error
    _fake_pi_oneshot(tmp_path, monkeypatch, NYX_FAKE_RC="1", NYX_FAKE_OUT="")
    said = []
    b = o.EfimeroBackend(CFG, on_say=lambda t, brief=False: said.append((t, brief)))
    assert b.send("explota")[0]
    text, brief = _said(said)[0]
    assert text and text != "hecho" and brief is True  # error de una frase, no crash
    assert b.status() == "idle"  # vuelve a reposo


@pytest.mark.skipif(sys.platform == "win32", reason="pi falso como script ejecutable de Unix")
def test_efimero_texto_parcial_se_lee(tmp_path, monkeypatch):  # stop length: exit 1 CON texto
    _fake_pi_oneshot(tmp_path, monkeypatch, NYX_FAKE_RC="1", NYX_FAKE_OUT="respuesta parcial")
    said = []
    b = o.EfimeroBackend(CFG, on_say=lambda t, brief=False: said.append((t, brief)))
    assert b.send("larga")[0]
    assert _said(said)[0] == ("respuesta parcial", True)  # es la respuesta que alcanzó a dar


@pytest.mark.skipif(sys.platform == "win32", reason="pi falso como script ejecutable de Unix")
def test_efimero_mismo_session_dir(tmp_path, monkeypatch):  # A4: misma sesión y mismo cwd
    log = _fake_pi_oneshot(tmp_path, monkeypatch)
    said = []
    b = o.EfimeroBackend(CFG, on_say=lambda t, brief=False: said.append((t, brief)))
    assert b.send("una")[0]
    _said(said)
    assert b.send("dos")[0]
    _said(said, n=2)
    s1, s2 = _spawns(log)
    assert s1["cwd"] == s2["cwd"] == str(Path.home())
    sd = s1["argv"][s1["argv"].index("--session-dir") + 1]
    assert s2["argv"][s2["argv"].index("--session-dir") + 1] == sd
    assert "--continue" in s2["argv"]  # la segunda retoma la conversación


@pytest.mark.skipif(sys.platform == "win32", reason="pi falso como script ejecutable de Unix")
def test_efimero_status_y_stop(tmp_path, monkeypatch):  # A6/A8 + D5: idle/working, nunca None
    _fake_pi_oneshot(tmp_path, monkeypatch, NYX_FAKE_SLEEP="10")
    b = o.EfimeroBackend(CFG)
    assert b.status() == "idle"  # en reposo = disponible, NO None (nada que arrancar)
    ok, msg = b.launch()  # D5: nada que lanzar; el mismo texto sirve para `nyx agent`
    assert ok and "Dile" in msg and "arrancan" in msg
    assert b.send("larga")[0]
    assert b.status() == "working"
    b.stop()  # A8: se termina el proceso
    assert b.status() == "idle"


def test_choose_backend_efimero(monkeypatch):  # A7: ("efímero", "") y los demás intactos
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    assert o.choose_backend({**CFG, "backend": "efimero"}) == ("efimero", "")
    has = {"pi": True, "herdr": True, "ensure": True}
    monkeypatch.setattr(o.shutil, "which", lambda c: f"/usr/bin/{c}" if has.get(c) else None)
    monkeypatch.setattr(o, "_ensure_herdr_server", lambda timeout=8.0: (has["ensure"], ""))
    assert o.choose_backend(CFG) == ("herdr", "")  # auto/herdr/pi siguen igual
    has["ensure"] = False
    assert o.choose_backend(CFG) == ("pi", "")
    has["ensure"] = True
    assert o.choose_backend({**CFG, "backend": "herdr"}) == ("herdr", "")
    has["pi"] = False
    kind, why = o.choose_backend({**CFG, "backend": "efimero"})  # efimero también requiere pi
    assert kind is None and "falta pi" in why


def test_pick_registra_efimero(monkeypatch):  # D2/D3: _pick construye EfimeroBackend con on_say
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    cb = lambda t, brief=False: None  # noqa: E731
    orch = o.Orchestrator({**CFG, "backend": "efimero"}, on_say=cb)
    assert isinstance(orch.backend, o.EfimeroBackend)
    assert orch.kind == "efimero" and orch.backend.on_say is cb
    orch2 = o.Orchestrator({**CFG, "backend": "efimero"})  # sin callback: solo log
    assert isinstance(orch2.backend, o.EfimeroBackend) and orch2.backend.on_say is None


def test_supervisor_no_lanza_con_efimero(monkeypatch):  # A5: status nunca None → cero lanzamientos
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    orch = o.Orchestrator({**CFG, "backend": "efimero"})
    lanzados = []
    monkeypatch.setattr(o.EfimeroBackend, "launch", lambda self: lanzados.append(1) or (True, "x"))
    for _ in range(3):  # un ciclo completo sin órdenes (y sin dormir: tick a tick)
        assert orch._supervise_once() is None
    assert not lanzados
    assert orch.backend.status() == "idle"  # sigue disponible, no rotó a None


def test_doctor_rama_efimero(capsys, monkeypatch):  # D8: honesto, sin "en marcha" residente
    from nyx import doctor as d

    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    d._doctor_orders(d.Report(), {**CFG, "backend": "efimero"})
    out = capsys.readouterr().out
    assert "pi efímero" in out and "cada orden" in out
    assert "en marcha" not in out  # nada residente que "arrancar"


@pytest.mark.skipif(sys.platform == "win32", reason="pi falso como script ejecutable de Unix")
def test_rotacion_diaria(tmp_path, monkeypatch):  # A9: sesión de ayer → spawn fresco; hoy, --continue
    log = _fake_pi_oneshot(tmp_path, monkeypatch)
    said = []
    b = o.EfimeroBackend(CFG, on_say=lambda t, brief=False: said.append(t))
    ayer = b.sessions / "ayer.jsonl"
    ayer.parent.mkdir(parents=True, exist_ok=True)
    ayer.write_text("{}")
    hace_un_dia = time.time() - 90_000  # ~25 h
    os.utime(ayer, (hace_un_dia, hace_un_dia))
    assert b.send("primera del día")[0]
    _said(said)
    argv = _wait_spawns(log)[0]["argv"]
    assert "--continue" not in argv  # fresco: nueva sesión, sin arrastrar la de ayer
    os.utime(ayer, None)  # el pi real acaba de crear/retocar la sesión de HOY
    assert b.send("segunda")[0]
    _said(said, n=2)
    argv = _wait_spawns(log, n=2)[1]["argv"]
    assert "--continue" in argv  # los siguientes retoman la del día


@pytest.mark.skipif(sys.platform == "win32", reason="pi falso como script ejecutable de Unix")
def test_sesion_nueva_por_comando(tmp_path, monkeypatch):  # A10: idle → marca + "Sesión nueva."
    log = _fake_pi_oneshot(tmp_path, monkeypatch)
    said = []
    b = o.EfimeroBackend(CFG, on_say=lambda t, brief=False: said.append((t, brief)))
    assert b.status() == "idle"
    assert b.new_session() == ""
    assert b.fresh_next is True
    assert said == [("Sesión nueva.", True)]  # feedback por voz
    assert b.send("sin memoria")[0]
    _said(said, n=2)
    argv = _wait_spawns(log)[0]["argv"]
    assert "--continue" not in argv and b.fresh_next is False  # consumido en el spawn


@pytest.mark.skipif(sys.platform == "win32", reason="pi falso como script ejecutable de Unix")
def test_sesion_nueva_rechaza_trabajando(tmp_path, monkeypatch):  # A10b: working → no se marca
    _fake_pi_oneshot(tmp_path, monkeypatch, NYX_FAKE_SLEEP="10")
    said = []
    b = o.EfimeroBackend(CFG, on_say=lambda t, brief=False: said.append((t, brief)))
    assert b.send("larga")[0] and b.status() == "working"
    msg = b.new_session()
    assert "está trabajando" in msg
    assert b.fresh_next is False
    assert not said  # sin "Sesión nueva." engañosa
    b.stop()


def test_sesion_nueva_orquestador_y_sync(monkeypatch):  # fachada + canal de control
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    orch = o.Orchestrator({**CFG, "backend": "efimero"})
    assert orch.new_session() == "" and orch.backend.fresh_next is True
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/herdr" if c == "herdr" else ("/usr/bin/pi" if c == "pi" else None))
    monkeypatch.setattr(o, "_ensure_herdr_server", _ensure_fake(True))
    herdr = o.Orchestrator({**CFG})
    assert "efímero" in herdr.new_session()  # otros backends: aviso claro, no crash
    from nyx.hotkey import SYNC_COMMANDS

    assert "session" in SYNC_COMMANDS  # el tray espera la respuesta (notify si hay aviso)


def test_tray_item_solo_con_efimero():  # A11: «Sesión nueva» visible SOLO con efimero
    from nyx.tray import session_item_visible

    assert session_item_visible({"nyx": {"backend": "efimero"}}) is True
    for st in ({"nyx": {"backend": "herdr"}}, {"nyx": {"backend": "pi"}}, {"nyx": None},
               {}, None, {"nyx": {"state": "working"}}):
        assert session_item_visible(st) is False


def test_args_sin_herdr():
    args = o.pi_args_for(CFG, with_herdr=False)
    assert "--no-extensions" in args and not any("herdr" in a for a in args)
    assert args[-1].endswith("voice.ts") or "--model" in args


def test_args_voice_false_omite_voice_ts():
    # efímero: sin voice.ts (la voz la pone el backend vía on_say) — con ella, doble lectura
    args = o.pi_args_for(CFG, with_herdr=False, voice=False)
    assert not any(a.endswith("voice.ts") for a in args)
    assert "--skill" in args  # la skill de Nyx sí viaja
    full = o.pi_args_for(CFG, with_herdr=False)
    assert str(o.AGENT_DIR / "voice.ts") in full and str(o.AGENT_DIR / "voice.ts") not in args


def test_skill_apunta_al_directorio_nuevo():
    # --skill al nuevo dir (nyx/nyx), no al viejo trinity: SKILL.md y voice.ts viven ahí
    assert o.AGENT_DIR.name == "nyx" and (o.AGENT_DIR / "SKILL.md").is_file()
    for args in (o.pi_args_for(CFG, with_herdr=False), o.pi_args_for({"isolated": False})):
        skill = Path(args[args.index("--skill") + 1])
        assert skill == o.AGENT_DIR and skill.name == "nyx"
        assert str(o.AGENT_DIR / "voice.ts") in args


# ------------------------------------------------------- la skill es de Nyx
SKILL = (o.AGENT_DIR / "SKILL.md").read_text(encoding="utf-8")


def test_la_skill_se_llama_nyx():
    assert re.search(r"^name: nyx$", SKILL, re.MULTILINE)
    assert "Eres **Nyx**" in SKILL


def test_la_skill_no_ensena_comandos_muertos():
    # s/jerga→nyx/ mecánico: nada de comandos, rutas o ejemplos con el nombre viejo
    assert "jerga" not in SKILL and "trinity" not in SKILL.lower()


def test_los_comandos_citados_empiezan_por_nyx():
    citados = re.findall(r"`(nyx|jerga)\s", SKILL)
    assert citados and set(citados) == {"nyx"}  # hay comandos y todos son `nyx …`


class _R:  # CompletedProcess falso de _herdr: rc 0 y el stdout dado, stderr vacío
    def __init__(self, stdout):
        self.returncode, self.stdout, self.stderr = 0, stdout, ""


def _fake_run(stdout: str):
    """Stub de subprocess.run para _herdr: responde siempre con rc 0 y ese stdout."""
    return lambda cmd, **kw: _R(stdout)


def test_herdr_error_json_es_fallo(monkeypatch):  # A5: rc 0 + {"error":…} → rc efectivo != 0
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/herdr")
    monkeypatch.setattr(o.subprocess, "run", _fake_run('{"id":"cli:agent:get","error":{"code":"server_not_running"}}'))
    rc, data, _ = o._herdr("agent", "get", "nyx-agent")
    assert rc == 1 and data["error"]["code"] == "server_not_running"  # rc falla, data se conserva
    monkeypatch.setattr(o.subprocess, "run", _fake_run('{"id":"x","result":{}}'))
    rc, data, _ = o._herdr("agent", "get", "nyx-agent")
    assert rc == 0 and data == {"id": "x", "result": {}}  # sin "error": rc intacto


def test_herdr_status_none_con_servidor_caido(monkeypatch):
    # D4 de punta a punta: rc 0 + error JSON (herdr 0.9.3) → status() debe dar None, no "unknown"
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/herdr")
    monkeypatch.setattr(o.subprocess, "run", _fake_run('{"id":"x","error":{"code":"server_not_running"}}'))
    b = o.HerdrBackend({**CFG})
    assert b.status() is None


# ------------------------------------------- herdr disponible y bajo demanda (005)
def test_herdr_server_running_mira_el_servidor_no_el_rc(monkeypatch):  # #1: era el test de herdr_available
    # `herdr status` sale rc 0 aunque el server esté parado (D1): lo que decide es el server
    monkeypatch.setattr(o, "_herdr", lambda *a, timeout=10: (0, {"server": {"running": False}}, ""))
    assert o._herdr_server_running() is False
    monkeypatch.setattr(o, "_herdr", lambda *a, timeout=10: (0, {"server": {"running": True}}, ""))
    assert o._herdr_server_running() is True


def test_herdr_server_running_fallback_textual(monkeypatch):  # A8: herdr viejo sin --json
    monkeypatch.setattr(o, "_herdr", lambda *a, timeout=10: (0, None, "client:\n  v\n\nserver:\n  status: running\n"))
    assert o._herdr_server_running() is True
    monkeypatch.setattr(o, "_herdr", lambda *a, timeout=10: (0, None, "server:\n  status: not running\n"))
    assert o._herdr_server_running() is False


class _FakeProc:  # proceso herdr server "lanzado": vivo y sin esperar
    def __init__(self, vivo=True):
        self.vivo = vivo

    def poll(self):
        return None if self.vivo else 1

    def wait(self, timeout=None):
        return 0


def _reloj_rapido():
    """monotonic() que avanza 1 s por llamada: el bucle termina solo por deadline, no por intentos."""
    t = [0.0]

    def now():
        t[0] += 1.0
        return t[0]

    return now


def test_ensure_no_arranca_si_ya_running(monkeypatch):  # A3: cero procesos nuevos
    spawns = []
    monkeypatch.setattr(o, "_herdr_server_running", lambda: True)
    monkeypatch.setattr(o.subprocess, "Popen", lambda cmd, **k: spawns.append(cmd) or _FakeProc())
    ok, why = o._ensure_herdr_server()
    assert ok and not spawns


def test_ensure_arranca_y_espera_running(monkeypatch, tmp_path):
    state = {"running": False, "spawns": []}
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/herdr")
    monkeypatch.setattr(o, "_herdr_server_running", lambda: state["running"])
    monkeypatch.setattr(o.time, "sleep", lambda s: state.__setitem__("running", True))
    monkeypatch.setattr(o.subprocess, "Popen", lambda cmd, **k: state["spawns"].append(cmd) or _FakeProc())
    monkeypatch.setattr(o, "STATE_DIR", tmp_path)
    monkeypatch.setattr(o, "_SERVER_STARTED_BY_NYX", False)
    ok, why = o._ensure_herdr_server()
    assert ok and state["spawns"] == [["/usr/bin/herdr", "server"]]
    assert o._SERVER_STARTED_BY_NYX  # lo lanzó nyx: lo cuenta el doctor (D5)
    assert (tmp_path / "herdr-server.log").exists()  # el log del server vive bajo STATE_DIR


def test_ensure_carrera_perdida_no_se_atribuye_el_server(monkeypatch, tmp_path):  # #2
    # el usuario ganó la carrera: el Popen de nyx muere con "already running" y el server que
    # responde es suyo → nyx no se lo apropia (el flag es para doctor, D5)
    state = {"running": False}
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/herdr")
    monkeypatch.setattr(o, "_herdr_server_running", lambda: state["running"])
    monkeypatch.setattr(o.time, "sleep", lambda s: state.__setitem__("running", True))
    spawns = []
    monkeypatch.setattr(o.subprocess, "Popen", lambda cmd, **k: spawns.append(cmd) or _FakeProc(vivo=False))
    monkeypatch.setattr(o, "STATE_DIR", tmp_path)
    monkeypatch.setattr(o, "_SERVER_STARTED_BY_NYX", False)
    ok, why = o._ensure_herdr_server()
    assert ok and spawns  # hay server running (el del usuario) y nyx lo intentó
    assert o._SERVER_STARTED_BY_NYX is False  # pero no lo arrancó nyx


def test_ensure_agota_el_plazo_sin_running(monkeypatch):  # A2 (parte del mecanismo)
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/herdr")
    monkeypatch.setattr(o, "_herdr_server_running", lambda: False)
    monkeypatch.setattr(o.subprocess, "Popen", lambda cmd, **k: _FakeProc())
    monkeypatch.setattr(o.time, "sleep", lambda s: None)  # sin dormir: corta el deadline wall-clock
    monkeypatch.setattr(o.time, "monotonic", _reloj_rapido())
    ok, why = o._ensure_herdr_server()
    assert not ok and why


def test_doctor_avisa_si_nyx_arranco_herdr(capsys, monkeypatch):  # D5
    from nyx import doctor as d

    def seccion(flag):
        monkeypatch.setattr(o, "choose_backend", lambda cfg: ("herdr", ""))
        monkeypatch.setattr(o, "_herdr", lambda *a, timeout=10: (1, None, ""))  # agente parado
        monkeypatch.setattr(o, "_SERVER_STARTED_BY_NYX", flag)
        d._doctor_orders(d.Report(), CFG)
        return capsys.readouterr().out

    assert "herdr server arrancado por nyx" in seccion(True)
    assert "herdr server arrancado por nyx" not in seccion(False)


def test_efimero_stop_espera_la_llave(tmp_path):  # review 008: stop() bajo lock (carrera spawn-tras-stop)
    b = o.EfimeroBackend({**CFG}, on_say=lambda t, brief=False: None)
    b.lock.acquire()
    t = threading.Thread(target=b.stop)
    t.start()
    time.sleep(0.2)
    assert t.is_alive()  # blocked en la llave, no pasa de largo
    b.lock.release()
    t.join(timeout=2)
    assert not t.is_alive()


class _PiDirigible:
    """pi falso dirigible para la micro-carrera del #7: muere con terminate() y su
    communicate() no vuelve hasta que el test lo suelta (el lector despierta tarde)."""

    def __init__(self, texto: str, rc: int = 1):
        self.texto, self.returncode = texto, rc
        self.muerto = threading.Event()
        self.suelto = threading.Event()

    def poll(self):
        return 1 if self.muerto.is_set() else None

    def terminate(self):
        self.muerto.set()

    def wait(self, timeout=None):
        self.muerto.wait(timeout)
        return 1

    def communicate(self):
        self.suelto.wait(5)
        return self.texto, ""


def test_efimero_stop_es_por_proceso(tmp_path, monkeypatch):  # #7: un send() nuevo no revive la voz del pi parado
    viejo, nuevo = _PiDirigible("texto parcial del viejo"), _PiDirigible("respuesta nueva", rc=0)
    nuevo.suelto.set()  # el nuevo responde en cuanto se le pregunta
    spawns = iter([viejo, nuevo])
    monkeypatch.setattr(o.subprocess, "Popen", lambda cmd, **k: next(spawns))
    monkeypatch.setattr(o, "STATE_DIR", tmp_path)
    said = []
    b = o.EfimeroBackend(CFG, on_say=lambda t, brief=False: said.append((t, brief)))
    assert b.send("primera")[0]
    b.stop()  # mata al viejo y marca su parado
    assert b.send("segunda")[0]  # el viejo ya no vive: la nueva orden se acepta
    assert _said(said) == [("respuesta nueva", True)]  # el nuevo sí se lee en voz alta
    viejo.suelto.set()  # AHORA despierta el lector viejo: el send() nuevo ya pudo resetear el stop
    time.sleep(0.3)  # margen: si el viejo fuera a hablar, ya lo habría hecho
    assert said == [("respuesta nueva", True)]  # el viejo sigue callado: su stop es suyo


def test_efimero_lector_sobrevive_a_comunicate_roto(tmp_path):  # review 008: errlog cerrado y voz de error, sin hilo muerto
    said = []
    b = o.EfimeroBackend({**CFG}, on_say=lambda t, brief=False: said.append(t))

    class Boom:
        returncode = 1

        def communicate(self):
            raise OSError("boom")
    errlog = tmp_path / "err.log"
    errlog.write_text("")
    f = open(errlog, "a")
    b._read_answer(Boom(), f, b.parado)  # no debe lanzar
    assert f.closed and said == [b.MSG_ERROR]


# ------------------------------------------------- cambio de modo en caliente (spec 010, M1, #16)
class _ProcPi:
    """pi en segundo plano falso: cuenta los terminate() y muere con el primero; su stdout se
    agota enseguida (el lector de eventos termina)."""

    def __init__(self):
        self.terminates = 0
        self.rc = None
        self.stdout = iter(())

    def poll(self):
        return self.rc

    def terminate(self):
        self.terminates += 1
        self.rc = -15

    def wait(self, timeout=None):
        return self.rc

    def kill(self):
        self.rc = -9


def test_standby_termina_el_pi_en_segundo_plano_una_vez_y_el_supervisor_no_lo_relanza(tmp_path, monkeypatch):  # c5
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    monkeypatch.setattr(o, "STATE_DIR", tmp_path)
    procs = []

    monkeypatch.setattr(o.subprocess, "Popen", lambda cmd, **k: procs.append(_ProcPi()) or procs[-1])
    orch = o.Orchestrator({**CFG, "backend": "pi"})
    orch.start_supervisor(every=0.02)
    deadline = time.time() + 5
    while not procs and time.time() < deadline:  # el supervisor arranca pi como en el arranque
        time.sleep(0.01)
    assert len(procs) == 1
    orch.standby()  # órdenes → dictar en caliente (M1)
    assert procs[0].terminates == 1 and procs[0].poll() is not None  # terminado, una sola vez
    time.sleep(0.1)  # varios ciclos del supervisor después
    assert len(procs) == 1  # ningún lanzamiento: el ciclo está parado
    assert orch._supervise_once() is None and len(procs) == 1  # ni a mano: pi muerto no se relanza
    orch.backend.stop()
    assert procs[0].terminates == 1  # un stop() posterior no vuelve a terminar nada


def test_standby_no_cierra_el_workspace_de_herdr_ni_su_server(tmp_path, monkeypatch):  # c6
    monkeypatch.setattr(o.shutil, "which", lambda c: f"/usr/bin/{c}")
    monkeypatch.setattr(o, "_herdr_server_running", lambda: True)  # el server de herdr corre
    llamadas = []
    agent_vivo = True

    def herdr(*a, timeout=10):
        llamadas.append(a)
        if a[:2] == ("agent", "get"):
            return (0, {"result": {"agent": {"agent_status": "idle"}}}, "") if agent_vivo else (1, None, "")
        return (0, {"result": {}}, "")
    monkeypatch.setattr(o, "_herdr", herdr)
    orch = o.Orchestrator({**CFG, "backend": "herdr"})
    assert orch.kind == "herdr" and orch.status() == "idle"  # su agente (y workspace) están abiertos
    orch.standby()  # órdenes → dictar en caliente (M1)
    assert not [c for c in llamadas if "close" in c or c[0] == "workspace"]  # ningún cierre enviado
    assert orch.status() == "idle"  # el agente de herdr (su pi, en su workspace) sigue vivo


def test_standby_deja_terminar_la_orden_en_vuelo_del_efimero_y_su_voz_suena(tmp_path, monkeypatch):  # c7
    en_vuelo = _PiDirigible("hecho", rc=0)  # communicate() no vuelve hasta que se suelta
    spawns = []
    monkeypatch.setattr(o.subprocess, "Popen", lambda cmd, **k: spawns.append(cmd) or en_vuelo)
    monkeypatch.setattr(o, "STATE_DIR", tmp_path)
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    said = []
    orch = o.Orchestrator({**CFG, "backend": "efimero"}, on_say=lambda t, brief=False: said.append((t, brief)))
    assert orch.send("¿qué hora es?")[0] and len(spawns) == 1  # orden en vuelo
    orch.standby()  # órdenes → dictar en caliente (M1): no es parar el servicio
    assert not en_vuelo.muerto.is_set()  # el proceso de la orden NO se termina (stop() sí lo haría)
    en_vuelo.suelto.set()  # termina por su cuenta
    assert _said(said) == [("hecho", True)]  # su respuesta por voz suena igual que sin cambio
    assert len(spawns) == 1  # y no se lanza ninguna orden nueva


class _BackendFantasma:
    """Residente falso dirigible: «se cae» cuando el test quiere (vivo = False) y cuenta
    lanzamientos y terminaciones. Para ejercitar el bucle REAL del supervisor."""

    name = "herdr"  # el que responde a _pick: no rota de backend entre ciclos
    managed = True

    def __init__(self):
        self.vivo = False
        self.lanzamientos = self.terminaciones = 0

    def status(self):
        return "idle" if self.vivo else None

    def launch(self):
        self.vivo = True
        self.lanzamientos += 1
        return True, ""

    def stop(self):
        self.terminaciones += 1
        self.vivo = False

    def send(self, order):
        return True, ""


def _supervisores_vivos() -> int:
    return sum(1 for t in threading.enumerate() if t.name == "nyx-supervisor")


def _orquestador_con(b, monkeypatch):
    monkeypatch.setattr(o, "choose_backend", lambda cfg: ("herdr", ""))  # el nombre que _pick sabe construir…
    monkeypatch.setattr(o, "HerdrBackend", lambda cfg: b)  # …construido como el fantasma
    orch = o.Orchestrator(CFG)
    assert orch.backend is b
    return orch


def _esperar(cond, deadline=5.0, que=""):
    fin = time.time() + deadline
    while time.time() < fin:
        if cond():
            return
        time.sleep(0.005)
    raise AssertionError(f"timeout esperando {que or cond}")


def test_el_bucle_real_del_supervisor_no_relanza_tras_standby_y_vuelve_a_supervisar_al_rearrancar(monkeypatch):  # F5
    b = _BackendFantasma()
    vivos = _supervisores_vivos()
    orch = _orquestador_con(b, monkeypatch)
    orch.start_supervisor(every=0.01)
    _esperar(lambda: b.lanzamientos == 1 and _supervisores_vivos() == vivos + 1, que="el primer lanzamiento")  # el bucle arranca al residente
    b.vivo = False  # se cae
    _esperar(lambda: b.lanzamientos == 2, que="el relanzamiento del supervisor")  # …y la vuelve a levantar
    orch.standby()  # órdenes → dictar
    assert b.terminaciones == 1 and not b.vivo
    n = b.lanzamientos
    _esperar(lambda: _supervisores_vivos() == vivos, que="el hilo del supervisor")  # el bucle TERMINA: no queda dando vueltas
    b.vivo = False  # «se cae» otra vez…
    time.sleep(0.1)  # …y tras muchos ciclos (every = 10 ms) sigue sin lanzarse nada
    assert b.lanzamientos == n
    orch.start_supervisor(every=0.01)  # rearrancar vuelve a supervisar (no un hilo que muere al instante)
    _esperar(lambda: b.lanzamientos == n + 1, que="el relanzamiento tras rearrancar")
    orch.standby()
    _esperar(lambda: _supervisores_vivos() == vivos)


def test_supervisor_no_relanza_si_se_para_mientras_comprueba_el_estado(monkeypatch):  # F5: la ventana status()→launch()
    b = _BackendFantasma()
    orch = _orquestador_con(b, monkeypatch)
    b.status = lambda: (orch.stop_supervisor(), None)[1]  # muerto, y el stop llega justo al comprobarlo
    assert orch._supervise_once() is None and b.lanzamientos == 0  # no relanza: quedaría huérfano
