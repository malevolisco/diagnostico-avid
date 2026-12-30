#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Prueba de la ventana con un disco de carpetas de vídeo (sin Avid), como la usaría una persona:

  python tests/probar_interfaz_carpetas.py CARPETA_DE_TRABAJO

Crea en CARPETA_DE_TRABAJO un disco pequeño (cámara, COMPACTAR, una pieza suelta y un envío de agencia), lo analiza
desde 1 · Disco, comprueba que la tarjeta "Último análisis" lo dice, que 2 · Montaje avisa de que no hace falta, y
exporta los brutos desde 3 · Exportar. Deja capturas de cada página en CARPETA_DE_TRABAJO/capturas.
En Linux necesita una pantalla (xvfb). Sale con 1 si algo no cuadra.
"""

import json
import os
import shutil
import subprocess
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tkinter import messagebox  # noqa: E402

import diagnostico_avid as d  # noqa: E402
import interfaz  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
BASE = Path(sys.argv[1])
DISCO, INFORMES, BRUTOS, CAPTURAS = BASE / "disco", BASE / "informes", BASE / "brutos", BASE / "capturas"
for p in (DISCO, INFORMES, BRUTOS):
    shutil.rmtree(p, ignore_errors=True)
for p in (DISCO, INFORMES, BRUTOS, CAPTURAS):
    p.mkdir(parents=True, exist_ok=True)
r = {"fallos": [], "dialogos_error": []}
messagebox.askyesno = lambda *a, **k: True
messagebox.askyesnocancel = lambda *a, **k: True
messagebox.showinfo = lambda *a, **k: None
messagebox.showwarning = lambda *a, **k: r.setdefault("avisos", []).append(a[:2])
messagebox.showerror = lambda *a, **k: r["dialogos_error"].append(a[:2])
d.webbrowser.open = lambda *a, **k: None


def video(rel, creado=None, fps=25, seg=1):
    ruta = DISCO / Path(*rel.split("/"))
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ff = d.localizar_ffmpeg()[0]
    cmd = [ff, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=%d:duration=%s" % (fps, seg), "-f", "lavfi",
           "-i", "sine=frequency=440:duration=%s" % seg, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest"]
    subprocess.run(cmd + (["-metadata", "creation_time=" + creado] if creado else []) + [str(ruta)], check=True)


video("Viaje/Entrevista/C0002.MP4", "2024-03-01T10:05:00")
video("Viaje/Entrevista/C0001.MP4", "2024-03-01T10:00:00")
video("Viaje/Calle COMPACTAR/a.mp4", fps=30)
video("Viaje/Calle COMPACTAR/sub/C0009.MP4")
video("Viaje/pieza.mp4", fps=30, seg=2)
video("Viaje/Agencias/0a1b2c3d-1111-2222-3333-444455556666-hd-pal.mp4")


def comprobar(cond, texto):
    if not cond:
        r["fallos"].append(texto)


def captura(nombre):
    try:
        from PIL import ImageGrab
        w = app.raiz
        w.update()
        x, y = w.winfo_rootx(), w.winfo_rooty()
        img = ImageGrab.grab(bbox=(x, y, x + w.winfo_width(), y + w.winfo_height()),
                             **({"xdisplay": os.environ.get("DISPLAY")} if os.name != "nt" else {"all_screens": True}))
        img.save(CAPTURAS / nombre)
    except Exception as e:
        r.setdefault("errores", []).append("captura %s: %s" % (nombre, e))


def todos(w):
    yield w
    for h in w.winfo_children():
        yield from todos(h)


def seguro(f):
    def g(*a):
        try:
            return f(*a)
        except Exception:
            r["fallos"].append(traceback.format_exc())
            app.raiz.destroy()
    g.__name__ = f.__name__
    return g


def esperar(cond, luego, limite=600, n=[0]):
    if cond():
        return luego()
    n[0] += 1
    if n[0] * 0.3 > limite:
        r["fallos"].append("Tiempo agotado antes de: %s" % luego.__name__)
        return app.raiz.destroy()
    app.raiz.after(300, lambda: esperar(cond, luego, limite))


@seguro
def empezar():
    app.origen.set(str(DISCO))
    app.destino.set(str(INFORMES))
    app.brutos.set(str(BRUTOS))
    app.raiz.update()
    app.bt_analizar.invoke()
    esperar(lambda: app.estado["ocupado"] is None, analizado)


@seguro
def analizado():
    texto = app.lbl_ultimo.cget("text")
    comprobar("carpetas de vídeo" in texto and "agencia 1" in texto, "la tarjeta Último análisis debe decir que es de carpetas: %r" % texto)
    captura("1_disco.png")
    app.ir("montaje")
    app.raiz.update()
    textos = [w.cget("text") for w in todos(app.paginas["montaje"]) if w.winfo_class() == "TLabel"]
    comprobar("Disco de carpetas de vídeo" in textos, "Montaje debe avisar de que no hace falta: %s" % textos[:3])
    captura("2_montaje.png")
    app.ir("exportar")
    app.raiz.update()
    filas = [app.tv.item(n, "values") for n in app.tv.get_children()]
    r["cola"] = filas
    comprobar(len(filas) == 3, "la cola debe tener 3 brutos: %s" % filas)
    comprobar("disabled" not in app.bt_exportar.state(), "Exportar debe estar activo: %s" % app.lbl_motivo.cget("text"))
    captura("3_exportar.png")
    app.exportar(preguntar=False)
    esperar(lambda: app.estado["ocupado"] is None, exportado)


@seguro
def exportado():
    captura("4_exportado.png")
    res = json.loads((BRUTOS / "brutos_resultado.json").read_text(encoding="utf-8"))
    r["resultado"] = [(x["proyecto"], x["estado"]) for x in res]
    comprobar(len(res) == 3 and all(str(x["estado"]).startswith(("OK", "AVISO")) for x in res), "brutos: %s" % r["resultado"])
    comprobar((BRUTOS / "Viaje" / "Entrevista.mxf").exists() and (BRUTOS / "Viaje" / "Calle.mxf").exists()
              and (BRUTOS / "Viaje" / "pieza.mxf").exists(), "faltan MXF en %s" % sorted(str(p) for p in BRUTOS.rglob("*.mxf")))
    app.al_cerrar()


app = interfaz.App(d)
app.raiz.after(500, empezar)
app.raiz.mainloop()
comprobar(not r["dialogos_error"], "ventanas de error: %s" % r["dialogos_error"])
print(json.dumps(r, ensure_ascii=False, indent=1, default=str))
if r["fallos"]:
    print("FALLO interfaz carpetas:\n  " + "\n  ".join(r["fallos"]))
    sys.exit(1)
print("Interfaz carpetas OK")
