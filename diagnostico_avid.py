#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DIAGNÓSTICO DE DISCO AVID — Fase 1 (análisis) + Fase 2 (brutos)
=================================================================

Analiza un disco de edición Avid Media Composer completo y genera un informe
que explica qué contiene: proyectos, bins, clips, secuencias, ficheros MXF,
códecs, duraciones, huérfanos y avisos. Opcionalmente exporta un MXF por
proyecto con todos sus clips encadenados (ver exportar_brutos.py).
No escribe nada en el disco de origen.

Salida: una carpeta  Diagnostico_<disco>_<fecha>/  en el destino elegido, con
    informe.html        informe visual (se abre solo al terminar)
    resumen.json        totales y avisos
    proyectos.json      proyectos y sus bins
    bins.json           contenido de cada bin (clips y secuencias)
    mxf.json            metadatos de cada fichero MXF (ffprobe)
    clips.json          clips reconstruidos (MXF agrupados por identificador)
    cruce.json          relación proyecto <-> clips <-> MXF, huérfanos, offline
    inventario.csv      todos los ficheros del disco (ruta, tamaño, fecha)
    miniaturas/         un JPG por clip de vídeo
    diagnostico.log     registro detallado
y un ZIP con todo lo anterior, listo para enviar.

Uso con ventana:      python diagnostico_avid.py
Uso sin ventana:      python diagnostico_avid.py --origen F:\\ --destino D:\\salida --sin-gui
Con brutos (fase 2):  añade  --brutos E:\\BRUTOS   (un MXF por proyecto, ver exportar_brutos.py)

Requisitos: Python 3.9+, pyavb y openpyxl (pip install pyavb openpyxl), ffmpeg y ffprobe
(en la carpeta bin/ junto a este fichero, o en el PATH del sistema).
"""

import argparse
import csv
import datetime as dt
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
import zipfile
from collections import Counter, OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # para encontrar exportar_brutos.py junto al programa
try:
    import exportar_brutos
    EXPORT_OK = True
except Exception:  # pragma: no cover
    exportar_brutos = None
    EXPORT_OK = False

try:
    import actualizar
    ACTUALIZAR_OK = True
except Exception:  # pragma: no cover
    actualizar = None
    ACTUALIZAR_OK = False

if EXPORT_OK:  # el mismo aviso de "Detener" sirve para el análisis y para la exportación
    PARAR, Detenido = exportar_brutos.PARAR, exportar_brutos.Detenido
else:  # pragma: no cover
    PARAR = threading.Event()

    class Detenido(Exception):
        pass


def comprobar_parar():
    if PARAR.is_set():
        raise Detenido()


if EXPORT_OK:
    OrigenPerdido, comprobar_origen, ruta_larga = exportar_brutos.OrigenPerdido, exportar_brutos.comprobar_origen, exportar_brutos.ruta_larga
else:  # pragma: no cover
    class OrigenPerdido(Detenido):
        pass

    def comprobar_origen(origen, analizando=False):
        pass

    def ruta_larga(ruta, siempre=False):
        return str(ruta)

NO_LEGIBLES = []  # [{ruta, fase, error}] de lo que no se ha podido leer en el último análisis (para el informe)


def no_legible(ruta, fase, error):
    """Apunta un fichero o carpeta que no se ha podido leer (sector dañado, permisos, nombre imposible...)."""
    if ruta is None:
        ruta = getattr(error, "filename", None) or "?"
    ruta = str(ruta)
    if ruta.startswith("\\\\?\\"):
        ruta = ruta[4:]
    texto = str(getattr(error, "strerror", None) or error)[:200]
    LOG.warning("No se puede leer (%s) %s: %s", fase, ruta, texto)
    NO_LEGIBLES.append({"ruta": ruta, "fase": fase, "error": texto})


def relativa(carpeta, raiz):
    """Ruta de una carpeta de os.walk respecto a la raíz del recorrido (las dos como texto, con o sin \\\\?\\)."""
    return str(carpeta)[len(str(raiz)):].lstrip("\\/")

try:
    import avb  # pyavb
    PYAVB_OK = True
except Exception:  # pragma: no cover
    avb = None
    PYAVB_OK = False

VERSION = "1.0"
LOG = logging.getLogger("diagnostico")

# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------

EXT_MEDIA = {".mxf", ".omf"}
CARPETAS_MEDIA = {"avid mediafiles", "omfi mediafiles"}
CARPETAS_CACHE = {"searchdata", "statistics", "waveformcache", "creating"}
CARPETAS_SISTEMA = {"$recycle.bin", "system volume information", ".spotlight-v100",
                    ".fseventsd", ".trashes", "found.000"}
NUM_HILOS = 4
MINIATURA_ANCHO = 320


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def ahora_txt():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def gb(n_bytes):
    return round(n_bytes / (1024 ** 3), 2)


def fmt_duracion(segundos):
    if segundos is None:
        return "—"
    segundos = int(round(segundos))
    h, r = divmod(segundos, 3600)
    m, s = divmod(r, 60)
    return "%d:%02d:%02d" % (h, m, s)


def nombre_seguro(texto, maximo=80):
    texto = re.sub(r'[\\/:*?"<>|]+', "_", str(texto)).strip()
    return (texto or "sin_nombre")[:maximo]


def flags_subproceso():
    if os.name == "nt":
        return {"creationflags": 0x08000000}  # CREATE_NO_WINDOW
    return {}


def carpeta_base():
    """Carpeta donde vive el programa (o el ejecutable congelado)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


def importar_disco_prueba():
    """El generador del disco de prueba (tests/crear_disco_prueba.py; en el .exe va dentro)."""
    try:
        import crear_disco_prueba
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "tests"))
        import crear_disco_prueba
    return crear_disco_prueba


def localizar_ffmpeg():
    """Devuelve (ffmpeg, ffprobe) buscando primero en bin/ y luego en el PATH."""
    exe = ".exe" if os.name == "nt" else ""
    base = carpeta_base()
    candidatos = [base / "bin", base]
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidatos.insert(0, Path(sys._MEIPASS) / "bin")
    for c in candidatos:
        ff, fp = c / ("ffmpeg" + exe), c / ("ffprobe" + exe)
        if ff.exists() and fp.exists():
            return str(ff), str(fp)
    ff, fp = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if ff and fp:
        return ff, fp
    return None, None


def leer_build():
    """Identificador de la build (build.txt lo escribe GitHub Actions); "local" si no existe."""
    candidatos = [carpeta_base() / "build.txt"]
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidatos.insert(0, Path(sys._MEIPASS) / "build.txt")
    for c in candidatos:
        try:
            texto = c.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if texto:
            return texto
    return "local"


BUILD = leer_build()


# ---------------------------------------------------------------------------
# Origen del material (según el fichero importado que recuerda el bin)
# ---------------------------------------------------------------------------

PATRONES_ORIGEN_DEFECTO = {
    "_comentario": "Reglas para clasificar el origen de un clip a partir del nombre del fichero importado (según el bin) o del nombre del clip. "
                   "Se aplican en orden; la primera que coincide gana. 'campo': fichero_origen | nombre. 'grupos' nombra los grupos capturados de la expresión regular.",
    "reglas": [
        {"origen": "Agencia Reuters", "campo": "fichero_origen",
         "regex": r"(?P<fecha>\d{4}-\d{2}-\d{2})T(?P<hora>\d{6})Z_\d+_(?P<id>[A-Z0-9]+)_RTR[A-Z0-9]*_[A-Z]_(?P<num>\d+)-(?P<slug>[^/\\]+?)\.(?:MP4|MXF|MOV|M4V)$",
         "grupos": ["id", "slug", "fecha"]},
        {"origen": "Cámara (tarjeta P2)", "campo": "nombre", "regex": r"^\d{4}[A-Z0-9]{2}(\.(new|copy|sub)(\.\d+)?)*(\.\d+)?$", "grupos": []},
        {"origen": "Fichero importado", "campo": "fichero_origen", "regex": r"\.(?:MP4|MOV|MXF|M4V|AVI|MTS|M2T)$", "grupos": []}
    ]
}


# Reglas por defecto de versiones anteriores que se guardaron en config_origen.json: se leen como la de ahora.
REGEX_P2_ANTIGUAS = {r"^\d{4}[A-Z0-9]{2}(\.new)?(\.\d+)?$": r"^\d{4}[A-Z0-9]{2}(\.(new|copy|sub)(\.\d+)?)*(\.\d+)?$"}


def cargar_patrones_origen():
    ruta = carpeta_base() / "config_origen.json"
    try:
        if not ruta.exists():
            with open(ruta, "w", encoding="utf-8") as f:
                json.dump(PATRONES_ORIGEN_DEFECTO, f, ensure_ascii=False, indent=2)
            datos = PATRONES_ORIGEN_DEFECTO
        else:
            with open(ruta, encoding="utf-8") as f:
                datos = json.load(f)
    except Exception as e:
        LOG.error("config_origen.json ilegible (%s); se usan las reglas por defecto", e)
        datos = PATRONES_ORIGEN_DEFECTO
    reglas = []
    for r in datos.get("reglas", []):
        try:
            regex = REGEX_P2_ANTIGUAS.get(r["regex"], r["regex"])  # la de antes, sin .Copy.01: se pone al día
            reglas.append((r["origen"], r.get("campo", "fichero_origen"), re.compile(regex, re.IGNORECASE), r.get("grupos", [])))
        except Exception as e:
            LOG.error("Regla de origen inválida %s: %s", r, e)
    return reglas


def clasificar_origen(reglas, nombre, fichero_origen):
    """Devuelve (origen, detalle). detalle = grupos capturados (id, slug...)."""
    base = (fichero_origen or "").replace("\\", "/").rsplit("/", 1)[-1]
    for origen, campo, rx, grupos in reglas:
        texto = base if campo == "fichero_origen" else (nombre or "")
        if not texto:
            continue
        m = rx.search(texto)
        if m:
            detalle = {g: m.group(g) for g in grupos if g in m.groupdict() and m.group(g)}
            return origen, detalle
    return "Sin determinar", {}


# ---------------------------------------------------------------------------
# Paso 1: inventario del disco
# ---------------------------------------------------------------------------

def inventariar(origen, progreso, absoluta=False):
    """Recorre todo el disco. Devuelve lista de dicts con cada fichero. absoluta: las rutas se guardan completas (las de una
    carpeta de media aparte, en otro disco); si no, relativas al disco de origen. Path(origen) / ruta vale para las dos."""
    raiz_disco = ruta_larga(origen, siempre=True)  # en Windows, \\?\ para poder leer rutas de más de 260 caracteres
    base = Path(os.path.abspath(str(origen))) if absoluta else Path()
    ficheros = []
    n = 0
    for raiz, dirs, nombres in os.walk(raiz_disco, onerror=lambda e: no_legible(None, "carpeta", e)):
        comprobar_parar()
        dirs[:] = [d for d in dirs if d.lower() not in CARPETAS_SISTEMA]
        for nombre in nombres:
            ruta = Path(raiz) / nombre
            rel = base / relativa(raiz, raiz_disco) / nombre
            try:
                st = ruta.stat()
            except OSError as e:
                no_legible(str(rel), "inventario", e)
                continue
            ficheros.append({
                "ruta": str(rel),
                "carpeta": str(rel.parent),
                "nombre": nombre,
                "ext": ruta.suffix.lower(),
                "bytes": st.st_size,
                "modificado": dt.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            })
            n += 1
            if n % 500 == 0:
                progreso("Inventario: %d ficheros..." % n)
    LOG.info("Inventario: %d ficheros, %.2f GB", len(ficheros), gb(sum(f["bytes"] for f in ficheros)))
    return ficheros


def escribir_inventario_csv(ficheros, destino):
    with open(destino / "inventario.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["ruta", "carpeta", "nombre", "ext", "bytes", "modificado"], delimiter=";")
        w.writeheader()
        w.writerows(ficheros)


# ---------------------------------------------------------------------------
# Paso 2: proyectos y bins
# ---------------------------------------------------------------------------

def es_ruta_media(partes):
    return any(p.lower() in CARPETAS_MEDIA for p in partes)


def es_proxy(ruta):
    """¿Es una copia de baja calidad que la cámara graba junto al material? P2 (CONTENTS/PROXY), Sony XDCAM y XAVC
    (XDROOT/Sub, M4ROOT/SUB) y las carpetas de proxies de edición (Proxy, Proxies). No son material: si entraran, cada
    toma saldría dos veces en el bruto, la segunda ampliada desde 480x270 (29/10/2026, tarjeta P2 copiada)."""
    carpetas = [p.lower() for p in re.split(r"[\\/]+", str(ruta or ""))[:-1]]
    return any(p in ("proxy", "proxies") or (p == "sub" and i and carpetas[i - 1] in ("xdroot", "m4root"))
               for i, p in enumerate(carpetas))


def listar_proyectos(origen):
    """Lectura rápida para el selector de proyectos: recorre el disco sin entrar en las carpetas de media
    (Avid MediaFiles) y devuelve [{nombre, carpeta, bins, modificado}] con los mismos nombres que usa el análisis
    (detectar_proyectos), más "(bins sin proyecto)" si hay bins sueltos. Segundos, aunque el disco sea grande."""
    raiz_disco = ruta_larga(origen, siempre=True)
    ficheros = []
    for raiz, dirs, nombres in os.walk(raiz_disco, onerror=lambda e: LOG.warning("No se puede leer: %s", e)):
        dirs[:] = [d for d in dirs if d.lower() not in CARPETAS_SISTEMA and d.lower() not in CARPETAS_MEDIA]
        for nombre in nombres:
            ext = Path(nombre).suffix.lower()
            if ext not in (".avp", ".avb"):
                continue
            ruta = Path(raiz) / nombre
            try:
                mtime = ruta.stat().st_mtime
            except OSError:
                continue
            rel = Path(relativa(raiz, raiz_disco), nombre)
            ficheros.append({"ruta": str(rel), "carpeta": str(rel.parent), "nombre": nombre, "ext": ext, "bytes": 0,
                             "modificado": dt.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")})
    salida = []
    proyectos = detectar_proyectos(ficheros)
    for p in proyectos:
        fechas = [b["modificado"] for b in p["bins"]]
        salida.append({"nombre": p["nombre"], "carpeta": p["carpeta"], "bins": p["num_bins"], "modificado": max(fechas) if fechas else ""})
    # Y las carpetas de primer nivel sin nada de Avid: también son proyectos (sus vídeos se ven al analizar)
    con_avid = {primera_carpeta(b["ruta"])[1] for p in proyectos for b in p["bins"]}
    con_avid |= {primera_carpeta(str(Path(p["carpeta"]) / a))[1] for p in proyectos for a in p.get("ficheros_avp") or []}
    nombres = {p["nombre"] for p in salida}
    try:
        dentro = sorted(os.scandir(raiz_disco), key=lambda d: d.name.lower())
    except OSError:
        dentro = []
    for d in dentro:
        try:
            if not d.is_dir() or carpeta_ignorada(d.name) or d.name in con_avid:
                continue
            fecha = dt.datetime.fromtimestamp(d.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        except OSError:
            continue
        salida.append({"nombre": d.name if d.name not in nombres else d.name + " (carpeta)", "carpeta": d.name, "bins": 0,
                       "modificado": fecha, "sin_avid": True})
    return sorted(salida, key=lambda x: x["nombre"].lower())


def primera_carpeta(ruta, raices=()):
    """(raíz, carpeta de primer nivel) de una ruta del inventario: relativa al disco, o absoluta dentro de una de las
    raíces de otros orígenes. (raíz, None) si el fichero está en la raíz; (None, None) si no es de ninguna."""
    r = Path(str(ruta))
    if r.is_absolute():
        for raiz in raices:
            try:
                partes = r.relative_to(Path(raiz)).parts
            except ValueError:
                continue
            return str(raiz), (partes[0] if len(partes) > 1 else None)
        return None, None
    return "", (r.parts[0] if len(r.parts) > 1 else None)


def carpeta_ignorada(nombre):
    """Carpetas de primer nivel que no son proyectos: las del sistema, la media y las de Avid (Avid MediaFiles,
    Avid Attic...), y las ocultas."""
    n = str(nombre).lower()
    return n in CARPETAS_SISTEMA or n in CARPETAS_MEDIA or n.startswith(("avid", ".", "$"))


# Paso 0, qué hay en el disco: tipo de cada fichero por la extensión (sin abrirlo)
TIPO_POR_EXTENSION = {".mov": "MOV", ".mp4": "MP4", ".m4v": "MP4", ".mxf": "MXF", ".mts": "AVCHD", ".m2ts": "AVCHD", ".avi": "AVI",
                      ".mkv": "MKV", ".mpg": "MPEG", ".mpeg": "MPEG", ".3gp": "3GP", ".dv": "DV", ".omf": "OMF",
                      ".wav": "audio", ".mp3": "audio", ".aif": "audio", ".aiff": "audio", ".m4a": "audio",
                      ".jpg": "fotos", ".jpeg": "fotos", ".png": "fotos", ".tif": "fotos", ".tiff": "fotos", ".heic": "fotos"}
TIPOS_VIDEO = ("MOV", "MP4", "MXF", "AVCHD", "AVI", "MKV", "MPEG", "3GP", "DV", "OMF")
NOMBRES_TARJETA = {"CONTENTS": "P2", "XDROOT": "XDCAM", "BPAV": "XDCAM", "M4ROOT": "XAVC", "PRIVATE": "AVCHD", "AVCHD": "AVCHD",
                   "DCIM": "DCIM", "CLIPR": "Canon", "MP_ROOT": "SD"}
FICHEROS_DE_SISTEMA = {".ds_store", "thumbs.db", "desktop.ini"}


def _tamano(n):
    return "%.1f GB" % (n / 1e9) if n >= 1e9 else "%d MB" % round(n / 1e6) if n >= 1e6 else "%d KB" % max(1, round(n / 1e3)) if n else "0"


def _que_es(c):
    """Lo que dice una fila del paso 0 a partir de lo contado en una carpeta: (tipo, texto)."""
    partes, clases = [], []
    if c["avp"] or c["avb"]:
        partes.append("proyecto de Avid (%d bin%s)" % (c["avb"], "" if c["avb"] == 1 else "s") if c["avp"]
                      else "%d bin%s de Avid sin proyecto" % (c["avb"], "" if c["avb"] == 1 else "s"))
        clases.append("Avid")
    if c["media"]:
        partes.append("media de Avid (%d fichero%s, %s)" % (c["media"], "" if c["media"] == 1 else "s", _tamano(c["media_bytes"])))
        clases.append("Avid")
    for t in sorted(c["tarjetas"]):
        partes.append("tarjeta %s (%d vídeo%s)" % (t, c["tarjetas"][t], "" if c["tarjetas"][t] == 1 else "s"))
        clases.append("tarjeta " + t)
    for t in TIPOS_VIDEO:
        if c["tipos"].get(t):
            partes.append("%d %s" % (c["tipos"][t], t))
            clases.append(t)
    for t in ("audio", "fotos"):
        if c["tipos"].get(t):
            partes.append("%d %s" % (c["tipos"][t], "de audio" if t == "audio" else "fotos"))
    if c["otros"]:
        partes.append("%d otros" % c["otros"])
    clases = list(dict.fromkeys(clases))
    if not c["ficheros"]:
        return "vacía", "No hay nada"
    if not clases:
        return "sin vídeo", "Sin vídeo: " + ", ".join(partes)
    if len(clases) > 1:
        return "mezclado", "Mezclado: " + ", ".join(partes)
    return clases[0], partes[0][0].upper() + partes[0][1:] + ("" if len(partes) == 1 else " (y " + ", ".join(partes[1:]) + ")")


def _cuenta_nueva():
    return {"avp": 0, "avb": 0, "media": 0, "media_bytes": 0, "tarjetas": Counter(), "tipos": Counter(), "otros": 0, "ficheros": 0, "bytes": 0}


def _sumar(a, b):
    for k in ("avp", "avb", "media", "media_bytes", "otros", "ficheros", "bytes"):
        a[k] += b[k]
    a["tarjetas"].update(b["tarjetas"])
    a["tipos"].update(b["tipos"])


def que_hay(origenes, progreso=None):
    """Paso 0: qué hay en cada carpeta de primer nivel de los orígenes, y en cada una de sus subcarpetas, sin abrir ningún
    fichero (solo nombres y tamaños): proyecto de Avid, media de Avid, tarjetas de cámara, MOV, MP4..., vacía o mezclado.
    Devuelve [{origen, carpeta, tipo, texto, ficheros, bytes, dentro: [filas de sus subcarpetas]}]; los ficheros sueltos
    de la raíz de un origen salen como "(raíz)", y los de una carpeta fuera de sus subcarpetas, como "(sueltos)". Los
    vídeos dentro de una tarjeta (CONTENTS, XDROOT, DCIM...) cuentan como de la tarjeta, y los de Avid MediaFiles como
    media de Avid."""
    filas = []
    leidos = 0
    for origen in origenes:
        raiz = ruta_larga(origen, siempre=True)
        cuentas = defaultdict(dict)  # carpeta de primer nivel -> {subcarpeta o "(sueltos)": cuenta}
        for dirpath, dirs, nombres in os.walk(raiz, onerror=lambda e: LOG.warning("No se puede leer: %s", e)):
            dirs[:] = [d for d in dirs if d.lower() not in CARPETAS_SISTEMA and d.lower() not in CARPETAS_CACHE and not d.startswith(".")]
            partes = [x for x in Path(relativa(dirpath, raiz)).parts if x not in (".", "")]
            if not partes:
                primera, segunda = "(raíz)", "(sueltos)"
                for d in dirs:  # que salgan también las carpetas vacías
                    cuentas[d]
            else:
                primera, segunda = partes[0], partes[1] if len(partes) > 1 else "(sueltos)"
                if len(partes) == 1:
                    for d in dirs:
                        cuentas[primera].setdefault(d, _cuenta_nueva())
            c = cuentas[primera].setdefault(segunda, _cuenta_nueva())
            en_media = any(x.lower() in CARPETAS_MEDIA for x in partes)
            tarjeta = next((NOMBRES_TARJETA[x.upper()] for x in partes if x.upper() in NOMBRES_TARJETA), None)
            for nombre in nombres:
                if nombre.lower() in FICHEROS_DE_SISTEMA or nombre.startswith("."):  # ocultos (._ de Mac, marcas)
                    continue
                try:
                    tam = os.stat(os.path.join(dirpath, nombre)).st_size
                except OSError:
                    tam = 0
                ext = Path(nombre).suffix.lower()
                c["ficheros"] += 1
                c["bytes"] += tam
                leidos += 1
                if progreso and leidos % 2000 == 0:
                    progreso("Paso 0: %d ficheros vistos..." % leidos)
                if ext == ".avp":
                    c["avp"] += 1
                elif ext == ".avb":
                    c["avb"] += 1
                elif en_media and ext in EXT_MEDIA:
                    c["media"] += 1
                    c["media_bytes"] += tam
                elif tarjeta and TIPO_POR_EXTENSION.get(ext) in TIPOS_VIDEO:
                    c["tarjetas"][tarjeta] += 1
                elif ext in TIPO_POR_EXTENSION:
                    c["tipos"][TIPO_POR_EXTENSION[ext]] += 1
                elif ext in (".avs", ".avc", ".bak", ".pmr", ".mdb", ".xml", ".bim", ".ppn", ".cpi", ".mpl", ".bdm", ".smi", ".lnk"):
                    pass  # ficheros de apoyo de Avid y de las tarjetas: no dicen nada por sí solos
                else:
                    c["otros"] += 1

        def fila(nombre, c, dentro=()):
            tipo, texto = _que_es(c)
            return {"origen": str(origen), "carpeta": nombre, "tipo": tipo, "texto": texto, "ficheros": c["ficheros"], "bytes": c["bytes"],
                    "dentro": list(dentro)}
        for primera in sorted(cuentas, key=lambda k: (k == "(raíz)", k.lower())):
            subs = cuentas[primera]
            total = _cuenta_nueva()
            for c in subs.values():
                _sumar(total, c)
            if primera == "(raíz)":
                if total["ficheros"]:
                    filas.append(fila("(raíz)", total))
                continue
            dentro = [fila(n, subs[n]) for n in sorted(subs, key=lambda k: (k == "(sueltos)", k.lower()))
                      if n != "(sueltos)" or subs[n]["ficheros"]]
            filas.append(fila(primera, total, dentro if len(dentro) > 1 or (dentro and dentro[0]["carpeta"] != "(sueltos)") else ()))
    return filas


def resumen_que_hay(filas):
    """'12 carpetas: 7 de Avid, 2 MOV, 1 mezclada, 2 vacías' para el pie de la ventana del paso 0."""
    if not filas:
        return "No hay carpetas."
    cuenta = Counter(f["tipo"] for f in filas)
    nombres = {"Avid": ("de Avid", "de Avid"), "mezclado": ("mezclada", "mezcladas"), "vacía": ("vacía", "vacías"),
               "sin vídeo": ("sin vídeo", "sin vídeo")}
    partes = []
    for tipo, n in cuenta.most_common():
        uno, varios = nombres.get(tipo, (tipo, tipo))
        partes.append("%d %s" % (n, uno if n == 1 else varios))
    return "%d carpeta%s: %s" % (len(filas), "" if len(filas) == 1 else "s", ", ".join(partes))


def guardar_que_hay(filas, ruta):
    """El paso 0 en CSV (se abre en Excel): una fila por carpeta y otra por cada subcarpeta."""
    with open(ruta, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["Origen", "Carpeta", "Subcarpeta", "Tipo", "Qué hay", "Ficheros", "Bytes"])
        for x in filas:
            w.writerow([x["origen"], x["carpeta"], "", x["tipo"], x["texto"], x["ficheros"], x["bytes"]])
            for d in x["dentro"]:
                w.writerow([x["origen"], x["carpeta"], d["carpeta"], d["tipo"], d["texto"], d["ficheros"], d["bytes"]])


def detectar_proyectos(ficheros, raices=()):
    """Un proyecto es una carpeta que contiene un .avp. Sus bins son los .avb
    de esa carpeta y subcarpetas (los de Trash se marcan como papelera).
    Los bins de una carpeta de primer nivel sin .avp son el proyecto de esa carpeta (28/10/2026: el
    análisis tiene que ver todas las carpetas del disco); los que están en la raíz del disco, "(bins sin proyecto)". raices: las de otros orígenes."""
    carpetas_avp = {}
    for f in ficheros:
        if f["ext"] == ".avp":
            carpetas_avp.setdefault(f["carpeta"], []).append(f["nombre"])

    proyectos = []
    bins_asignados = set()
    for carpeta in sorted(carpetas_avp):
        partes = Path(carpeta).parts
        nombre = partes[-1] if partes and carpeta != "." else "(raíz del disco)"
        bins = []
        for f in ficheros:
            if f["ext"] != ".avb":
                continue
            fc = f["carpeta"]
            dentro = fc == carpeta or (carpeta != "." and fc.startswith(carpeta + os.sep))
            if carpeta == ".":
                dentro = fc == "."
            if not dentro:
                continue
            en_papelera = any(p.lower() == "trash" for p in Path(fc).parts)
            bins.append({"ruta": f["ruta"], "nombre": f["nombre"], "bytes": f["bytes"],
                         "modificado": f["modificado"], "papelera": en_papelera})
            bins_asignados.add(f["ruta"])
        proyectos.append({
            "nombre": nombre,
            "carpeta": carpeta,
            "ficheros_avp": carpetas_avp[carpeta],
            "bins": bins,
            "num_bins": len(bins),
        })

    sueltos = [{"ruta": f["ruta"], "nombre": f["nombre"], "bytes": f["bytes"], "modificado": f["modificado"],
                "papelera": any(p.lower() == "trash" for p in Path(f["carpeta"]).parts)}
               for f in ficheros if f["ext"] == ".avb" and f["ruta"] not in bins_asignados]
    por_carpeta = defaultdict(list)
    for b in sueltos:
        raiz, top = primera_carpeta(b["ruta"], raices)
        por_carpeta[(raiz or "", top if top and not carpeta_ignorada(top) else None)].append(b)
    nombres = {p["nombre"] for p in proyectos}
    for (raiz, top), bs in sorted(por_carpeta.items(), key=lambda kv: (kv[0][1] is None, str(kv[0][1]).lower())):
        if top:  # carpeta con bins y sin .avp: un proyecto con su nombre
            nombre = top if top not in nombres else top + " (bins sueltos)"
            nombres.add(nombre)
            proyectos.append({"nombre": nombre, "carpeta": str(Path(raiz) / top) if raiz else top, "ficheros_avp": [],
                              "bins": bs, "num_bins": len(bs), "sin_avp": True})
        else:
            proyectos.append({"nombre": "(bins sin proyecto)", "carpeta": "", "ficheros_avp": [],
                              "bins": bs, "num_bins": len(bs)})
    LOG.info("Proyectos detectados: %d", len(proyectos))
    return proyectos


VIDEO_SUELTO = {".mov", ".mp4", ".m4v", ".mxf", ".mts", ".m2ts", ".avi", ".mkv", ".mpg", ".mpeg", ".3gp"}


def carpetas_sin_avid(ficheros, proyectos, raices=()):
    """Carpetas de primer nivel del disco (y de los otros orígenes) sin nada de Avid: también son proyectos (28/10/2026:
    si el disco tiene 118 carpetas y 108 con proyecto de Avid, salen las 118). Devuelve (proyectos nuevos,
    {ruta de vídeo: proyecto}) con sus vídeos sueltos (MP4, MOV, MXF...), que se analizan como la media enlazada.
    Una carpeta que contiene un proyecto de Avid (o bins) no cuenta: ya es (o contiene) un proyecto."""
    con_avid = set()
    for p in proyectos:
        for b in p.get("bins") or []:
            con_avid.add(primera_carpeta(b["ruta"], raices))
        for avp in p.get("ficheros_avp") or []:
            con_avid.add(primera_carpeta(str(Path(p["carpeta"]) / avp), raices))
    carpetas, videos = {}, {}
    for f in ficheros:
        clave = primera_carpeta(f["ruta"], raices)
        raiz, top = clave
        if not top or carpeta_ignorada(top) or clave in con_avid or f["ext"] in (".avp", ".avb"):
            continue
        carpetas.setdefault(clave, []).append(f)
    nombres = {p["nombre"] for p in proyectos}
    nuevos = []
    for (raiz, top), fs in sorted(carpetas.items(), key=lambda kv: kv[0][1].lower()):
        nombre = top if top not in nombres else top + " (carpeta)"
        nombres.add(nombre)
        vid = [f for f in fs if f["ext"] in VIDEO_SUELTO and not es_ruta_media(Path(f["ruta"]).parts) and not es_proxy(f["ruta"])]
        nuevos.append({"nombre": nombre, "carpeta": str(Path(raiz) / top) if raiz else top, "ficheros_avp": [], "bins": [],
                       "num_bins": 0, "sin_avid": True, "videos": len(vid)})
        for f in vid:
            videos[f["ruta"]] = nombre
    if nuevos:
        LOG.info("Carpetas sin proyecto de Avid: %d (%d vídeos sueltos)", len(nuevos), len(videos))
    return nuevos, videos


def asignar_sueltos(clips, videos_sueltos, enlaces, origen):
    """Los clips de los vídeos sueltos de una carpeta sin proyecto de Avid son de esa carpeta (proyecto). Su ruta hace de
    "fichero importado" para decidir el origen (carpeta de tarjeta, nombre de cámara...). Un vídeo que un bin enlaza
    es de ese proyecto, no de la carpeta."""
    enlazados = set((enlaces or {}).values())
    for c in clips:
        if any(r in enlazados for r in c["ficheros"]):  # en P2 el bin enlaza el vídeo; el sonido va en otros .MXF del clip
            continue
        ruta = next((r for r in c["ficheros"] if r in videos_sueltos), None)
        if ruta and not c.get("proyectos"):
            c["proyectos"] = [videos_sueltos[ruta]]
            c["fichero_origen"] = str(ruta) if Path(str(ruta)).is_absolute() else str(Path(origen) / ruta)
            c["origen"] = "Fichero importado"
            c["sin_avid"] = True


def mobid_claves(mob_id):
    """Devuelve las representaciones posibles de un MobID de pyavb como UMID
    hexadecimal (32 bytes), para cruzar con ffprobe. Se prueban dos
    codificaciones del UUID porque el orden de bytes puede variar."""
    try:
        raw = bytes(mob_id.bytes_le)
        a = raw.hex().upper()
        u = uuid.UUID(bytes_le=raw[16:])
        b = (raw[:16] + u.bytes).hex().upper()
        return {"le": a, "be": b}
    except Exception:
        return {}


def material(umid_hex):
    """Número de material de un UMID (los 16 últimos bytes). Avid puede
    reescribir la cabecera del UMID al guardar el MXF; el material no cambia."""
    return (umid_hex or "")[-32:]


def texto_bin(texto):
    """pyavb lee los textos de los bins como Mac Roman. Si en realidad son UTF-8 (nombres en chino de un Avid moderno),
    salen "åå¬": se vuelven a los bytes originales y, si son UTF-8 válido, se leen como UTF-8. Un texto Mac Roman de
    verdad con acentos ("ESPAÑA" = 45 53 50 41 84 41) casi nunca es UTF-8 válido, así que se queda como estaba."""
    if not texto or not isinstance(texto, str) or texto.isascii():
        return texto
    try:
        return texto.encode("mac_roman").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return texto


def reparar_ruta(texto):
    """Rutas de Windows guardadas sin UTF-8 (Avid antiguo): pyavb las lee como Mac Roman y salen
    "Mis vÌdeos", "IÒigo". Se recodifican como Windows-1252 ("Mis vídeos", "Iñigo"). Solo rutas de
    Windows ("D:\\..." o "D//..."); las de Mac se dejan como están."""
    if texto_bin(texto) != texto:
        return texto_bin(texto)
    if not texto or not re.match(r"^[A-Za-z](:|//)", str(texto)):
        return texto
    try:
        return str(texto).encode("mac_roman").decode("cp1252")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return texto


def fuentes_de(mob, f, profundidad=4):
    """Sigue las pistas de un master clip hasta sus source mobs (ficheros de
    media, y de ahí al fichero importado o la cinta de origen) y devuelve sus
    identificadores, el volumen donde Avid vio la media por última vez y la
    ruta del fichero original importado, si la hay. Sigue la cadena de
    referencias hasta 'profundidad' niveles."""
    out, vistos = [], set()

    def clips_de(comp):
        """SourceClips contenidos en un componente (directo o dentro de una secuencia)."""
        if comp is None:
            return
        sid = getattr(comp, "mob_id", None)
        if sid is not None:
            yield comp
        for sub in getattr(comp, "components", None) or []:
            yield from clips_de(sub)

    def visitar(m, nivel):
        if m is None or nivel > profundidad:
            return
        try:
            pistas = list(m.tracks)
        except Exception:
            return
        for t in pistas:
            for sc in clips_de(getattr(t, "component", None)):
                sid = sc.mob_id
                try:
                    if int(sid) == 0 or sid in vistos:
                        continue
                except Exception:
                    continue
                vistos.add(sid)
                src = f.content.find_by_mob_id(sid)
                info = {"mob_id": mobid_claves(sid), "pista": str(getattr(sc, "media_kind", "") or ""), "nivel": nivel,
                        "volumen": None, "fichero_origen": None, "descriptor": None}
                desc = getattr(src, "descriptor", None) if src is not None else None
                if desc is not None:
                    info["descriptor"] = type(desc).__name__
                    loc = getattr(desc, "locator", None)
                    for l in (loc if isinstance(loc, list) else [loc]) if loc else []:
                        vol = getattr(l, "last_known_volume_utf8", None) or getattr(l, "last_known_volume", None)
                        ruta = getattr(l, "path_utf8", None) or reparar_ruta(getattr(l, "path", None))
                        if vol:
                            info["volumen"] = str(vol)
                        if ruta:
                            info["fichero_origen"] = str(ruta)
                out.append(info)
                if src is not None:
                    visitar(src, nivel + 1)

    try:
        visitar(mob, 1)
    except Exception as e:
        LOG.debug("fuentes_de %s: %s", getattr(mob, "name", "?"), e)
    return out


def edit_rate_de(mob):
    try:
        for t in mob.tracks:
            comp = getattr(t, "component", None)
            er = getattr(comp, "edit_rate", None)
            if er:
                return float(er)
    except Exception:
        pass
    return None


def tipos_pista(mob):
    tipos = Counter()
    try:
        for t in mob.tracks:
            mk = getattr(t, "media_kind", None)
            tipos[str(mk) if mk else "?"] += 1
    except Exception:
        pass
    return dict(tipos)


def columnas_usuario(mob):
    """Columnas de usuario del bin (las que Avid guarda en _USER: 'Shoot Date', comentarios...)."""
    try:
        u = mob.attributes.get("_USER") if getattr(mob, "attributes", None) is not None else None
        return {texto_bin(str(k)): texto_bin(str(v))[:200] for k, v in (u or {}).items() if str(v).strip()}
    except Exception:
        return {}


# Columnas o comentarios que pueden llevar la fecha y la hora de grabación (cámara). Sin datos reales de Avid
# todavía: el informe dice cuántos clips la tienen y qué columnas hay, para ajustarlo con el próximo disco.
RE_COL_FECHA = re.compile(r"(shoot|record|grab|rodaje|filmac|captur).*(date|fecha|d[ií]a)|(date|fecha).*(shoot|record|grab|rodaje)", re.IGNORECASE)
RE_COL_HORA = re.compile(r"(shoot|record|grab|rodaje|filmac|captur).*(time|hora)|(time|hora).*(shoot|record|grab|rodaje)", re.IGNORECASE)
FORMATOS_FECHA = ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y:%m:%d %H:%M:%S", "%d/%m/%Y %H:%M:%S",
                  "%d/%m/%Y %H:%M", "%m/%d/%Y %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%d.%m.%Y",
                  "%d/%m/%y", "%Y%m%d"]


def leer_fecha(texto):
    """Texto de fecha (y quizá hora) -> (datetime, lleva_hora). Ante 05/09/2021 se entiende día/mes (español)."""
    t = re.sub(r"(\.\d+)?(Z|[+-]\d\d:?\d\d)$", "", str(texto or "").strip().replace("T", " "))
    for fmt in FORMATOS_FECHA:
        try:
            f = dt.datetime.strptime(t, fmt)
        except ValueError:
            continue
        if 1900 <= f.year <= 2100:  # las imposibles (1970, 1/1 de fábrica...) se descartan con aviso en fijar_fechas_grabacion
            return f, "%H" in fmt
    return None, False


def leer_hora(texto):
    """'14:02:10', '14:02' o un timecode '14:02:10:12' -> time."""
    partes = re.split(r"[:;.]", str(texto or "").strip())
    try:
        h, m, s = (int(x) for x in (partes + ["0", "0"])[:3])
        return dt.time(h, m, s)
    except (ValueError, TypeError):
        return None


FUENTE_DV = "cámara (subcódigo DV)"


def buscar_fecha_grabacion(c):
    """Fecha y hora de grabación de un clip: primero la que escribe la cámara DV en cada fotograma (subcódigo, la más
    fiable: no la teclea nadie; 30/10/2026); si no, las columnas del bin o los comentarios del MXF. Solo vale si hay
    fecha Y hora (con solo la fecha el orden dentro del día sería inventado): devuelve (datetime, fuente) o (None, motivo)."""
    inicio = (c.get("dv") or {}).get("inicio") or {}
    if inicio.get("fecha") and inicio.get("hora"):
        try:
            return dt.datetime.strptime("%s %s" % (inicio["fecha"], inicio["hora"]), "%Y-%m-%d %H:%M:%S"), FUENTE_DV
        except ValueError:
            pass
    solo_fecha = None
    for fuente, datos in (("bin", c.get("columnas") or {}), ("MXF", c.get("comentarios") or {})):
        col_f = next((k for k in datos if RE_COL_FECHA.search(k)), None)
        if not col_f:
            continue
        fecha, con_hora = leer_fecha(datos[col_f])
        if not fecha:
            continue
        if con_hora:
            return fecha, "%s: %s" % (fuente, col_f)
        col_h = next((k for k in datos if RE_COL_HORA.search(k)), None)
        hora = leer_hora(datos[col_h]) if col_h else None
        if hora:
            return dt.datetime.combine(fecha.date(), hora), "%s: %s + %s" % (fuente, col_f, col_h)
        solo_fecha = "%s: %s (sin hora)" % (fuente, col_f)
    return None, solo_fecha


def fijar_fechas_grabacion(clips, mxf=()):
    """Pone fecha_grabacion ("AAAA-MM-DD HH:MM:SS") y su fuente en los clips donde se encuentra. Devuelve el resumen.
    Una fecha imposible (antes de 2000, en el futuro, 1/1 de fábrica) no se usa: el clip se ordena por el volcado y lleva
    aviso_fecha. Si la de grabación se aleja más de 12 h del volcado, también se avisa (reloj de la cámara desfasado),
    pero se usa: así se ordenó siempre."""
    mxf_por_ruta = {m["ruta"]: m for m in mxf}
    ahora = dt.datetime.now()
    fuentes, solo_fecha, columnas, imposibles = Counter(), Counter(), Counter(), Counter()
    desfasados = 0
    for c in clips:
        try:
            columnas.update(str(k) for k in (c.get("columnas") or {}))  # cuántos clips tienen cada columna (no lo que pone)
            columnas.update("MXF: %s" % k for k in (c.get("comentarios") or {}))
            f, fuente = buscar_fecha_grabacion(c)
        except Exception as e:  # una columna rara de un clip no para el análisis: ese clip se ordena por el volcado
            LOG.warning("Fecha de grabación de %s: %r", c.get("nombre"), e)
            continue
        if f:
            volcado = exportar_brutos.fecha_media(c, mxf_por_ruta) if exportar_brutos and mxf_por_ruta else None
            # DV existe desde 1995; las demás fuentes, desde 2000 (antes suele ser un reloj sin poner)
            motivo = exportar_brutos.fecha_imposible(f, volcado, ahora, desde=1995 if fuente == FUENTE_DV else 2000) if exportar_brutos else None
            if motivo:
                c["aviso_fecha"] = "fecha de grabación imposible (%s, %s): se ordena por la del volcado" % (f.strftime("%d/%m/%Y %H:%M"), motivo)
                imposibles[motivo] += 1
                continue
            c["fecha_grabacion"], c["fecha_grabacion_fuente"] = f.strftime("%Y-%m-%d %H:%M:%S"), fuente
            fuentes[fuente] += 1
            # una cinta DV se captura cuando sea (años después): que se aleje del volcado es lo normal, no un reloj mal puesto
            if fuente != FUENTE_DV and volcado and abs(f - volcado) > dt.timedelta(hours=exportar_brutos.DESFASE_RELOJ_HORAS):
                c["aviso_fecha"] = "la hora de grabación se aleja %d h del volcado (¿reloj de la cámara desfasado?)" % round(
                    abs((f - volcado).total_seconds()) / 3600)
                desfasados += 1
        elif fuente:
            solo_fecha[fuente] += 1
    res = {"clips": sum(fuentes.values()), "fuentes": dict(fuentes.most_common()), "solo_fecha": dict(solo_fecha.most_common()),
           "columnas_vistas": dict(columnas.most_common(30)), "imposibles": dict(imposibles.most_common()), "desfasados": desfasados}
    LOG.info("Fecha de grabación: %d de %d clips (%s); imposibles %d; a más de 12 h del volcado %d; columnas de usuario vistas: %s",
             res["clips"], len(clips), res["fuentes"] or "ninguna", sum(imposibles.values()), desfasados,
             ", ".join(res["columnas_vistas"]) or "ninguna")
    return res


def origen_segun_bin(item, nombre_bin, cfg):
    """Ajusta el origen de un clip con lo que dice el bin además de config_origen.json: en un bin de agencias
    ('20260916 agencias.avb'), lo que no es de cámara es de agencia; un fichero importado que se llama como los de
    una cámara (DJI_0012.MP4, C0380.MP4) es material propio aunque se copiara a una carpeta del PC antes de importarlo."""
    if not cfg:
        return
    if str(item.get("origen") or "").startswith("Agencia"):  # ya se sabe cuál (Reuters...): se deja
        return
    if exportar_brutos.es_bin_de_agencia(nombre_bin, cfg) and not exportar_brutos.es_de_camara(item, cfg):
        item["origen"] = "Agencia (bin de agencias)"
    elif item.get("origen") in ("Fichero importado", "Sin determinar") and exportar_brutos.es_fichero_de_camara(item.get("fichero_origen"), cfg):
        item["origen"] = "Cámara (fichero importado)"


def leer_bin(ruta_abs, reglas_origen=(), cfg=None):
    """Lee un bin con pyavb. Devuelve dict con clips y secuencias o error. cfg (config_brutos): para origen_segun_bin."""
    res = {"ok": False, "error": None, "clips": [], "secuencias": [], "otros": 0}
    if not PYAVB_OK:
        res["error"] = "pyavb no está instalado"
        return res
    try:
        with avb.open(ruta_larga(ruta_abs)) as f:
            for mob in f.content.mobs:
                try:
                    tipo = mob.mob_type
                    er = edit_rate_de(mob) or 25.0
                    length = int(getattr(mob, "length", 0) or 0)
                    item = {
                        "nombre": texto_bin(mob.name or ""),
                        "tipo": tipo,
                        "uso": getattr(mob, "usage", None),
                        "uso_codigo": getattr(mob, "usage_code", None),
                        "frames": length,
                        "edit_rate": er,
                        "segundos": round(length / er, 2) if er else None,
                        "creado": str(getattr(mob, "creation_time", "") or ""),
                        "modificado": str(getattr(mob, "last_modified", "") or ""),
                        "mob_id": mobid_claves(mob.mob_id),
                        "pistas": tipos_pista(mob),
                    }
                    if tipo == "MasterMob":
                        item["render"] = getattr(mob, "usage", None) == "precompute"  # efectos renderizados, no material
                        item["fuentes"] = fuentes_de(mob, f)
                        item["volumenes"] = sorted({x["volumen"] for x in item["fuentes"] if x["volumen"]})
                        item["fichero_origen"] = next((x["fichero_origen"] for x in item["fuentes"] if x["fichero_origen"]), None)
                        item["origen"], item["origen_detalle"] = clasificar_origen(reglas_origen, item["nombre"], item["fichero_origen"])
                        origen_segun_bin(item, Path(ruta_abs).name, cfg)
                        item["columnas"] = columnas_usuario(mob)
                        res["clips"].append(item)
                    elif tipo == "CompositionMob":
                        res["secuencias"].append(item)
                    else:
                        res["otros"] += 1
                except Exception as e:  # un mob corrupto no debe tumbar el bin
                    LOG.warning("Mob ilegible en %s: %s", ruta_abs, e)
        res["ok"] = True
    except Exception as e:
        res["error"] = "%s: %s" % (type(e).__name__, e)
        LOG.error("Bin ilegible %s: %s", ruta_abs, res["error"])
    return res


def leer_bins(proyectos, origen, progreso):
    bins_out = []
    reglas = cargar_patrones_origen()
    cfg = exportar_brutos.cargar_config(carpeta_base() / "config_brutos.json") if EXPORT_OK else None
    total = sum(p["num_bins"] for p in proyectos)
    i = 0
    for p in proyectos:
        for b in p["bins"]:
            comprobar_parar()
            i += 1
            progreso("Bins: %d/%d  %s" % (i, total, b["nombre"]))
            r = leer_bin(Path(origen) / b["ruta"], reglas, cfg)
            if not r["ok"] and PYAVB_OK:
                no_legible(b["ruta"], "bin", r["error"])
            r.update({"proyecto": p["nombre"], "ruta": b["ruta"], "nombre": b["nombre"], "papelera": b["papelera"]})
            bins_out.append(r)
    LOG.info("Bins leídos: %d (%d con error)", len(bins_out), sum(1 for b in bins_out if not b["ok"]))
    return bins_out


# ---------------------------------------------------------------------------
# Paso 3: ffprobe de cada MXF
# ---------------------------------------------------------------------------

def ffprobe_json(ffprobe, ruta):
    cmd = [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(ruta)]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=120, encoding="utf-8",
                             errors="replace", **flags_subproceso())
        if out.returncode != 0:
            return None, (out.stderr or "ffprobe devolvió error").strip()[:300]
        return json.loads(out.stdout), None
    except subprocess.TimeoutExpired:
        return None, "ffprobe: tiempo agotado"
    except Exception as e:
        return None, "ffprobe: %s" % e


def resumir_mxf(datos):
    fmt = datos.get("format", {})
    tags = fmt.get("tags", {}) or {}
    pistas = []
    for s in datos.get("streams", []):
        st = s.get("tags", {}) or {}
        pistas.append({
            "tipo": s.get("codec_type"),
            "codec": s.get("codec_name"),
            "perfil": s.get("profile"),
            "ancho": s.get("width"),
            "alto": s.get("height"),
            "fps": s.get("r_frame_rate"),
            "pix_fmt": s.get("pix_fmt"),
            "field_order": s.get("field_order"),
            "fps_medio": s.get("avg_frame_rate"),
            "color_primarias": s.get("color_primaries"),
            "color_transfer": s.get("color_transfer"),
            "color_matriz": s.get("color_space"),
            "color_rango": s.get("color_range"),
            "rotacion": next((int(d["rotation"]) for d in s.get("side_data_list") or [] if "rotation" in d), None)
                        or (int(st["rotate"]) if str(st.get("rotate") or "").lstrip("-").isdigit() else None),
            "muestreo": s.get("sample_rate"),
            "canales": s.get("channels"),
            "bits": s.get("bits_per_raw_sample"),
            "duracion": float(s["duration"]) if s.get("duration") else None,
            "file_package_umid": (st.get("file_package_umid") or "").upper().replace("0X", ""),
            "file_package_name": st.get("file_package_name"),
        })
    umid = (tags.get("material_package_umid") or "").upper().replace("0X", "")
    comentarios = {k[len("comment_"):]: v for k, v in tags.items() if k.startswith("comment_")}
    marca, marca_tipo = (exportar_brutos.marca_de_metadatos(tags, [s.get("tags") for s in datos.get("streams", [])])
                         if exportar_brutos else (None, None))
    return {
        "marca": marca,
        "marca_tipo": marca_tipo,
        "duracion": float(fmt["duration"]) if fmt.get("duration") else None,
        "formato": fmt.get("format_long_name"),
        "umid": umid,
        "nombre_clip": tags.get("material_package_name") or "",
        "timecode": tags.get("timecode"),
        "op": tags.get("operational_pattern_ul"),
        "producto": " ".join(x for x in [tags.get("company_name"), tags.get("product_name"), tags.get("product_version")] if x),
        "comentarios": comentarios,
        "pistas": pistas,
    }


# Sube este número si cambia lo que guarda resumir_mxf (o trabajo, en analizar_mxf): así no se usa una caché vieja que
# no tenga los datos nuevos. tests/test_unitarios.py (CacheDelAnalisis) avisa si cambian sus claves y no se ha subido.
VERSION_CACHE = 3  # 3: subcodigo_dv lee bien el último fotograma de los DV de Avid con bytes de más (30/10/2026)


class CacheMXF:
    """Lo ya leído con ffprobe de un disco, para no repetirlo: si el análisis se para (Detener, un fallo, el disco que se
    desconecta) o se repite, los MXF que no han cambiado (misma ruta, tamaño y fecha) no se vuelven a abrir.
    Va en <carpeta del informe>/cache_analisis/<disco>.json (fuera del zip). Solo datos técnicos (duración, formato,
    UMID, metadatos), nunca imágenes. Se guarda cada minuto, al terminar el paso 3 y al detener."""

    def __init__(self, ruta):
        self.ruta, self.datos, self.nuevos, self.ultimo, self.usados = Path(ruta), {}, 0, time.time(), 0
        try:
            d = json.loads(self.ruta.read_text(encoding="utf-8"))
            if d.get("version") == VERSION_CACHE:
                self.datos = dict(d.get("ficheros") or {})
        except (OSError, ValueError, AttributeError, TypeError):
            pass

    @staticmethod
    def clave(f):
        return "%s|%s|%s" % (f["ruta"], f.get("bytes"), f.get("modificado"))

    def leer(self, f):
        r = self.datos.get(self.clave(f))
        if r is not None:
            self.usados += 1
        return r

    def poner(self, f, r):
        if r.get("error"):
            return  # lo que falló se vuelve a intentar la próxima vez
        self.datos[self.clave(f)] = {k: v for k, v in r.items() if k != "enlazado"}
        self.nuevos += 1
        if time.time() - self.ultimo > 60:
            self.guardar()

    def cabecera(self, f):
        """Lo leído de la cabecera de un MXF (mxf_de_proyectos), o None."""
        return self.datos.get("cab|" + self.clave(f))

    def poner_cabecera(self, f, c):
        self.datos["cab|" + self.clave(f)] = c
        self.nuevos += 1
        if time.time() - self.ultimo > 60:
            self.guardar()

    def quedarse(self, ficheros):
        """Olvida lo que ya no está en el disco (o ha cambiado), para que la caché no crezca sin fin."""
        vivas = {self.clave(f) for f in ficheros}
        vivas |= {"cab|" + k for k in vivas}
        antes = len(self.datos)
        self.datos = {k: v for k, v in self.datos.items() if k in vivas}
        self.nuevos += antes - len(self.datos)

    def guardar(self):
        self.ultimo = time.time()
        if not self.nuevos:
            return
        try:
            self.ruta.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.ruta.with_name("%s.%s.tmp" % (self.ruta.name, uuid.uuid4().hex[:8]))
            tmp.write_text(json.dumps({"version": VERSION_CACHE, "ficheros": self.datos}, ensure_ascii=False,
                                      separators=(",", ":")), encoding="utf-8")
            try:
                os.replace(tmp, self.ruta)
            except OSError:  # Windows: un antivirus o el indexador lo tiene abierto; se escribe directamente
                self.ruta.write_text(tmp.read_text(encoding="utf-8"), encoding="utf-8")
                tmp.unlink(missing_ok=True)
            self.nuevos = 0
        except OSError as e:  # sin caché el análisis sigue igual, solo que la próxima vez no se ahorra nada
            LOG.warning("No se ha podido guardar la caché del análisis en %s: %s", self.ruta, e)


def nombre_cache(origen, etiqueta):
    """Nombre del fichero de caché de un disco. Con un disco entero en Windows, su nombre y número de serie de volumen: así
    sirve aunque el disco vuelva con otra letra (las rutas de dentro ya son relativas). Si no, el nombre de la carpeta."""
    try:
        raiz = Path(os.path.abspath(str(origen)))
        if os.name == "nt" and str(raiz) == raiz.anchor:
            import ctypes
            nombre, serie = ctypes.create_unicode_buffer(261), ctypes.c_uint32()
            if ctypes.windll.kernel32.GetVolumeInformationW(ctypes.c_wchar_p(raiz.anchor), nombre, 261, ctypes.byref(serie),
                                                            None, None, None, 0):
                return "%s_%08X" % (nombre_seguro(nombre.value or "disco", 30), serie.value)
    except Exception as e:  # sin el número de serie vale el nombre: como mucho, no se aprovecha la caché
        LOG.info("Nombre del volumen de %s: %s", origen, e)
    return etiqueta


def analizar_mxf(ficheros, origen, ffprobe, progreso, objetivo=None, enlazado=False, cache=None, extra=None, rotulo=None):
    """ffprobe de los MXF del inventario, o de los ficheros de objetivo (la media enlazada: enlazado=True).
    cache (CacheMXF): los que ya se leyeron otra vez y no han cambiado no se vuelven a abrir.
    extra(datos de ffprobe) -> dict: más datos para guardar de cada fichero (carpetas_video.senales).
    rotulo: cómo se llaman en los mensajes de avance (por defecto "MXF" o "Media enlazada")."""
    rotulo = rotulo or ("Media enlazada" if enlazado else "MXF")
    objetivo = [f for f in ficheros if f["ext"] == ".mxf" and not es_proxy(f["ruta"])] if objetivo is None else objetivo
    resultados = []
    if cache is not None:
        pendientes = []
        for f in objetivo:
            r = cache.leer(f)
            if r is None:
                pendientes.append(f)
            else:
                resultados.append(dict(r, enlazado=enlazado))
        if resultados:
            progreso("%s: %d de %d ya leídos en un análisis anterior; faltan %d" % (
                rotulo, len(resultados), len(objetivo), len(pendientes)))
        LOG.info("Cache de analisis (%s): %d de %d ya leidos; se leen %d", cache.ruta.name, len(resultados), len(objetivo), len(pendientes))
        objetivo = pendientes
    total = len(objetivo)
    hechos = 0

    def trabajo(f):
        datos, err = ffprobe_json(ffprobe, ruta_larga(Path(origen) / f["ruta"]))
        if err:
            no_legible(f["ruta"], "MXF", err)
        partes = [p.lower() for p in Path(f["ruta"]).parts]
        base = {"ruta": f["ruta"], "nombre": f["nombre"], "bytes": f["bytes"], "modificado": f["modificado"],
                "en_cuarentena": "quarantined files" in partes, "en_creating": "creating" in partes,
                "en_media": es_ruta_media(partes), "error": err, "enlazado": enlazado}
        if datos:
            try:
                base.update(resumir_mxf(datos))
            except Exception as e:  # un dato inesperado de un fichero no para el análisis: ese MXF sale como ilegible
                LOG.warning("Datos inesperados de ffprobe en %s: %r", f["ruta"], e)
                base["error"] = "datos inesperados de ffprobe: %s" % e
                no_legible(f["ruta"], "MXF", base["error"])
            if extra is not None:
                try:
                    base.update(extra(datos))
                except Exception as e:
                    LOG.warning("Datos de más de %s: %r", f["ruta"], e)
        if not base.get("error") and str(f["ruta"]).lower().endswith(".mxf") and \
                any(p.get("codec") == "dvvideo" for p in base.get("pistas") or ()):
            try:  # fecha, hora y timecode de cinta que la cámara graba en el fotograma (para ver trozos repetidos)
                import mxf_util
                base["dv"] = mxf_util.subcodigo_dv(ruta_larga(Path(origen) / f["ruta"]))
            except Exception as e:
                LOG.debug("Subcódigo DV de %s: %s", f["ruta"], e)
        return base

    try:
        with ThreadPoolExecutor(max_workers=NUM_HILOS) as ex:
            futuros = {ex.submit(trabajo, f): f for f in objetivo}
            for fut in as_completed(futuros):
                if PARAR.is_set():
                    ex.shutdown(wait=False, cancel_futures=True)
                    raise Detenido()
                r = fut.result()
                resultados.append(r)
                if cache is not None:
                    cache.poner(futuros[fut], r)
                hechos += 1
                if hechos % 25 == 0 or hechos == total:
                    progreso("%s: %d/%d analizados" % (rotulo, hechos, total))
    finally:  # también si se detiene o falla: lo leído hasta ahí no se pierde
        if cache is not None:
            cache.guardar()
    resultados.sort(key=lambda r: r["ruta"])
    LOG.info("MXF analizados: %d (%d con error)", len(resultados), sum(1 for r in resultados if r["error"]))
    return resultados


def nombre_normal(t):
    return " ".join(str(t or "").lower().split())


def carpeta_de(ruta):
    return str(ruta).replace("/", "\\").rpartition("\\")[0]


CABECERAS_POR_SEGUNDO = 70  # medido en un disco USB real (133.753 cabeceras de MXF en 31 min), para estimar lo que falta


def mxf_de_proyectos(ficheros, origen, bins, progreso, todo_el_disco=False, cache=None, info=None):
    """Análisis de solo algunos proyectos: los MXF del inventario que pueden ser de sus bins, sin ffprobe. Entran los que
    llevan en la cabecera (mxf_util.paquetes) el UMID de algún clip o fuente de esos bins, los que se llaman como alguno
    (para el cruce aproximado por nombre y duración) y, por si acaso, los que no se pueden leer así.

    No se abre cada MXF del disco (31/10/2026: mirar la cabecera de 133.753 MXF para encontrar los 651 de un proyecto
    tardó 31 minutos). Avid pone en el nombre de cada MXF el principio del número de material de su clip
    (V01.5CB6A863_5CB6A85CB6A861.mxf) o el principio del nombre del clip (Video_1555339722.mp5CB4D632.mxf); en ese disco
    salían así, sin abrir nada, 484 de los 486 MXF que usaba el proyecto. Por eso:
      1. se abren solo los MXF cuyo nombre lleva uno de esos trozos o nombres;
      2. si queda algún clip de los bins sin su MXF, los demás MXF de las carpetas donde ya ha salido alguno (Avid guarda
         la media de una sesión junta); si no ha salido ninguno, todos los del disco (como antes);
      3. si aún falta alguno, los MXF cuya cabecera ya se leyó en otra búsqueda de este disco (está en la caché: no se
         abren);
      4. con todo_el_disco, también todos los demás: para media que Avid guardó con otros nombres y en otras carpetas
         (el botón "Buscar en todo el disco" de la página Disco, cuando el análisis deja clips sin media).
    Lo que sigue sin aparecer suele ser media que no está en el disco (offline). Lo leído de cada cabecera queda en la
    caché del disco (CacheMXF, "cab|..."): después de buscar una vez en todo el disco, los análisis siguientes ya lo
    tienen todo mirado y no vuelven a preguntar.
    info (dict): se rellena con cabeceras leídas, sacadas de la caché, MXF sin mirar, segundos y si se ha mirado todo.
    Devuelve (los que hay que analizar, número de MXF del disco)."""
    import mxf_util
    ids, nombres, por_clip = set(), set(), []
    for b in bins:
        for clip in b["clips"] if b.get("ok") else []:
            suyos = {material(mob[k]).upper() for mob in [clip.get("mob_id") or {}] + [fu.get("mob_id") or {} for fu in clip.get("fuentes", [])]
                     for k in ("le", "be") if mob.get(k)}
            ids |= suyos
            if suyos:
                por_clip.append(suyos)
            if clip.get("nombre"):
                nombres.add(nombre_normal(clip["nombre"]))
    todos = [f for f in ficheros if f["ext"] == ".mxf" and not es_proxy(f["ruta"])]
    trozos = {i[:8] for i in ids if len(i) >= 8}
    prefijos = {n[:12] for n in nombres if len(n) >= 8}  # Avid corta el nombre del clip para el del fichero
    largos = {len(p) for p in prefijos}

    def por_nombre(f):
        nombre = Path(f["ruta"]).name
        n, nn = nombre.upper(), nombre_normal(nombre)
        return any(n[i:i + 8] in trozos for i in range(len(n) - 7)) or any(nn[:k] in prefijos for k in largos)

    def cabecera(f):
        """{"m": materiales, "n": nombres} de la cabecera, {"m": None} si no se puede leer así; None si ha fallado algo
        raro (no se recuerda: se vuelve a intentar)."""
        try:
            p = mxf_util.paquetes(ruta_larga(Path(origen) / f["ruta"]))
        except Exception as e:  # algo raro en un fichero no para el análisis: se analiza entero con ffprobe
            LOG.warning("Cabecera de %s: %s", f["ruta"], e)
            return None
        return {"m": None} if p is None else {"m": sorted({material(u) for u in p["umids"]}), "n": sorted(p["nombres"])}

    def suyo(c):
        if not c or c.get("m") is None:
            return True  # no se sabe: se analiza entero con ffprobe
        return bool(set(c["m"]) & ids) or any(nombre_normal(n) in nombres for n in c.get("n") or ())

    elegidos, vistos, encontrados, cuenta = [], set(), set(), Counter()

    def anotar(f, c):
        vistos.add(f["ruta"])
        if suyo(c):
            elegidos.append(f)
            encontrados.update((c or {}).get("m") or ())

    def mirar(lista, que):
        antes = len(elegidos)
        leer = []
        for f in lista:
            c = cache.cabecera(f) if cache is not None else None
            if c is None:
                leer.append(f)
            else:
                anotar(f, c)
                cuenta["cache"] += 1
        hechos = 0
        with ThreadPoolExecutor(max_workers=NUM_HILOS) as ex:
            futuros = {ex.submit(cabecera, f): f for f in leer}
            for fut in as_completed(futuros):
                if PARAR.is_set():
                    ex.shutdown(wait=False, cancel_futures=True)
                    if cache is not None:
                        cache.guardar()
                    raise Detenido()
                f, c = futuros[fut], fut.result()
                anotar(f, c)
                if c is not None and cache is not None:
                    cache.poner_cabecera(f, c)
                cuenta["leidas"] += 1
                hechos += 1
                if hechos % 200 == 0 or hechos == len(leer):
                    progreso("3/6 MXF %s: %d/%d mirados, %d de estos proyectos" % (que, hechos, len(leer), len(elegidos) - antes))
        LOG.info("Análisis parcial, MXF %s: %d mirados (%d ya en la caché), %d de los proyectos elegidos", que, len(lista),
                 len(lista) - len(leer), len(elegidos) - antes)

    t0 = time.monotonic()
    mirar([f for f in todos if por_nombre(f)], "por el nombre")
    faltan = lambda: sum(1 for s in por_clip if not s & encontrados)
    if faltan():
        carpetas = {carpeta_de(f["ruta"]) for f in elegidos}
        resto = [f for f in todos if f["ruta"] not in vistos and (not carpetas or carpeta_de(f["ruta"]) in carpetas)]
        LOG.info("Análisis parcial: %d clips de los bins sin su MXF por el nombre; se miran %d MXF %s", faltan(), len(resto),
                 "de sus carpetas" if carpetas else "del disco (ninguno por el nombre)")
        mirar(resto, "de sus carpetas" if carpetas else "del disco")
    if faltan() and cache is not None:  # lo mirado en búsquedas anteriores de este disco no cuesta nada: también
        ya = [f for f in todos if f["ruta"] not in vistos and cache.cabecera(f) is not None]
        if ya:
            mirar(ya, "ya mirados en otra búsqueda")
    if todo_el_disco and faltan():
        mirar([f for f in todos if f["ruta"] not in vistos], "del resto del disco")
    if cache is not None:
        cache.guardar()
    elegidos.sort(key=lambda f: f["ruta"])
    segundos = time.monotonic() - t0
    if info is not None:
        info.update({"cabeceras_leidas": cuenta["leidas"], "cabeceras_cache": cuenta["cache"], "mxf_sin_mirar": len(todos) - len(vistos),
                     "segundos": round(segundos, 1), "todo_el_disco": len(vistos) == len(todos),
                     "por_segundo": round(cuenta["leidas"] / segundos, 1) if cuenta["leidas"] >= 200 and segundos >= 2 else None})
    LOG.info("Análisis parcial: %d de %d MXF son de los proyectos elegidos (%d cabeceras: %d leídas, %d de la caché; %.0f s); "
             "%d clips de los bins sin MXF en lo mirado; %d MXF del disco sin mirar", len(elegidos), len(todos), len(vistos),
             cuenta["leidas"], cuenta["cache"], segundos, faltan(), len(todos) - len(vistos))
    return elegidos, len(todos)


def media_que_falta(busqueda, cruce, proyectos):
    """Para la página Disco y el informe: qué clips de los bins de estos proyectos se han quedado sin media y dónde se ha
    buscado. busqueda: lo que rellena mxf_de_proyectos. {"todo_el_disco", "sin_media": {proyecto: n}, "ejemplos":
    {proyecto: [clip, ...]}, "volumenes": [[disco según los bins, n], ...], "mxf_sin_mirar", "minutos" (lo que tardaría
    buscar en el resto del disco)}."""
    sin, ejemplos, vols = {}, {}, Counter()
    for p in cruce.get("por_proyecto") or []:
        if p["proyecto"] not in proyectos:
            continue
        faltan = [o for o in p.get("offline_detalle", []) if not o.get("omf")]  # la media OMF sí está (marcar_offline_en_omf)
        n = (p.get("clips_offline") or 0) - sum(1 for o in p.get("offline_detalle", []) if o.get("omf"))
        if n > 0:
            sin[p["proyecto"]] = n
            ejemplos[p["proyecto"]] = [o["nombre"] for o in faltan[:8]]
            for o in faltan:
                vols.update(o.get("volumenes") or [])
    ritmo = busqueda.get("por_segundo") or CABECERAS_POR_SEGUNDO
    return dict(busqueda, sin_media=sin, ejemplos=ejemplos, volumenes=[list(kv) for kv in vols.most_common(4)],
                minutos=max(1, int(round(busqueda.get("mxf_sin_mirar", 0) / ritmo / 60))) if busqueda.get("mxf_sin_mirar") else 0)


def texto_minutos(n):
    return "un minuto o menos" if n <= 1 else "unos %d minutos" % n


def avisar_media_que_falta(avisos, b):
    """Completa el aviso de clips offline del informe con dónde se ha buscado su media."""
    if not b.get("sin_media"):
        return
    extra = (" Se ha buscado su media en todo el disco." if b.get("todo_el_disco") else
             " Se ha buscado su media por el nombre y en las carpetas de estos proyectos, no en todo el disco: si alguno "
             "estaba en este disco, en el programa, página Disco, \"Buscar en todo el disco\" (%s)." % texto_minutos(b.get("minutos", 0)))
    for a in avisos:
        if "no tienen media en este disco (offline)" in a.get("texto", ""):
            a["texto"] += extra
            return
    avisos.append({"nivel": "aviso", "texto": "%d clips de bin no tienen media en este disco (offline).%s"
                   % (sum(b["sin_media"].values()), extra)})


def fuera_del_analisis(resumen, elegidos):
    """Proyectos elegidos que no están en un análisis hecho solo de algunos ([] si está todo). elegidos None = todos."""
    parcial = (resumen or {}).get("parcial")
    if not parcial:
        return []
    if elegidos is None:
        return ["el resto de proyectos del disco"]
    return [p for p in elegidos if p not in parcial["proyectos"]]


# ---------------------------------------------------------------------------
# Paso 4: agrupar MXF por clip y cruzar con bins
# ---------------------------------------------------------------------------

def resolucion_vista(pv):
    """Resolución tal como se ve. Los móviles guardan el vídeo vertical tumbado (1920x1080) con una marca de giro de 90°:
    se da girada (1080x1920) y se dice que es vertical, para que no parezca que el bruto la ha deformado."""
    if not pv:
        return None
    ancho, alto = pv.get("ancho"), pv.get("alto")
    if pv.get("rotacion") and int(pv["rotacion"]) % 180:
        ancho, alto = alto, ancho
        return "%sx%s (%s)" % (ancho, alto, "vertical" if (alto or 0) > (ancho or 0) else "girado")
    return "%sx%s" % (ancho, alto)


def marcar_duplicados(clips, origen, ffmpeg=None, mxf=(), progreso=None, solo=None):
    """Trozos repetidos (29/10/2026: una entrevista con un trozo de 13 s copiado en otro fichero por Avid, con otra
    identidad, que salía dos veces en el bruto). En DV, los candidatos salen del subcódigo de la cámara
    (exportar_brutos.duplicados_dv) y se confirman con los fotogramas: el primero y el último del trozo tienen que ser
    idénticos, bit a bit, a los del clip largo (si no, son dos cámaras grabando a la vez). En cualquier formato (30/10/2026),
    los candidatos salen del timecode del fichero y se confirman con el sonido (repetidos_por_sonido). Marca el trozo:
    c["contenido_en"] = {clave, nombre, desde, hasta (s dentro del largo), mismo_proyecto}. Devuelve los marcados.
    solo: los proyectos analizados ahora (23/11/2026). Los clips de los proyectos sumados de análisis anteriores ya traen
    lo suyo (contenido_en, mismo_nombre) y no se vuelven a mirar: solo se busca si un clip de estos proyectos es un trozo
    de otro."""
    import lecturas
    nuevo = (lambda c: True) if not solo else (
        lambda c: bool((set(c.get("proyectos") or ()) | set(c.get("proyectos_render") or ())) & solo))
    for c in clips:
        if nuevo(c):
            c.pop("contenido_en", None)
            c.pop("mismo_nombre", None)
    try:
        candidatos, _ = exportar_brutos.duplicados_dv(clips)
        candidatos = [d for d in candidatos if nuevo(d["corto"])]
    except Exception as e:
        LOG.warning("Trozos repetidos: no se pueden buscar (%s)", e)
        return []
    ruta = lambda c: ruta_larga(Path(origen) / c["fichero_video"])
    huella = lambda c, i: lecturas.huella(c["fichero_video"], ruta(c), i)  # lo leído queda en lecturas.json
    # dónde empieza cada trozo en su largo según el subcódigo del largo, leído de verdad: si la cámara paró y volvió a
    # grabar dentro del largo, su timecode salta y la diferencia de timecodes no da la posición
    por_largo = defaultdict(list)
    for d in candidatos:
        t = exportar_brutos.tramo_dv(d["corto"])
        if t and t[2]:
            por_largo[id(d["largo"])].append((d, t[2][0]))
    situado = {}
    for lista in por_largo.values():
        largo = lista[0][0]["largo"]
        try:
            donde = lecturas.situar(largo["fichero_video"], ruta(largo), [o for _, o in lista],
                                    lambda x: exportar_brutos.tc_cinta(x, largo.get("fps")))
        except OSError as e:
            LOG.warning("Trozos repetidos: no se puede leer %s (%s)", largo["nombre"], e)
            continue
        for d, o in lista:
            situado[id(d)] = donde.get(o)
    marcados = []
    for d in candidatos:
        corto, largo = d["corto"], d["largo"]
        if corto.get("contenido_en"):
            continue
        fps = exportar_brutos.fps_num(largo.get("fps")) or 25
        # cuántos fotogramas tiene el trozo: los de su vídeo (la duración del clip puede venir del sonido, algo más largo)
        n = (corto.get("dv") or {}).get("fotogramas") or int(round((corto.get("duracion") or 0) * fps))
        try:
            primero = huella(corto, 0)
            # dónde mirar: con timecode de cinta, ±2 fotogramas; si no (o si el timecode salta dentro del largo), por la
            # hora de grabación, que va en segundos enteros: ±1 s
            radio = int(round(fps)) + 2
            sitios = [situado[id(d)] + k for k in (0, -1, 1)] if situado.get(id(d)) is not None else []
            sitios += [d["desde"] + k for k in (0, -1, 1, -2, 2)] if d.get("por_tc") else []
            sitios += [d["desde_hora"] + k for r in range(radio + 1) for k in ((r,) if r == 0 else (-r, r))]
            sitio = next((x for x in dict.fromkeys(sitios)
                          if x >= 0 and primero and huella(largo, x) == primero), None)
            ultimo, intentos = None, 5
            while sitio is not None and n > 1 and ultimo is None and intentos:  # el último que exista (si n era de la duración)
                ultimo = huella(corto, n - 1)
                n, intentos = n - (ultimo is None), intentos - 1
            if sitio is None or (n > 1 and (not ultimo or huella(largo, sitio + n - 1) != ultimo)):
                LOG.info("Mismo tramo de grabación pero otros fotogramas (¿dos cámaras?): %s y %s", corto["nombre"], largo["nombre"])
                continue
        except OSError as e:
            LOG.warning("Trozos repetidos: no se puede leer %s o %s (%s)", corto["nombre"], largo["nombre"], e)
            continue
        comun = set(corto.get("proyectos") or ()) & set(largo.get("proyectos") or ())
        corto["contenido_en"] = {"clave": largo.get("clave"), "nombre": largo["nombre"], "desde": round(sitio / fps, 1),
                                 "hasta": round((sitio + n) / fps, 1),
                                 "mismo_proyecto": bool(comun) or not (corto.get("proyectos") or largo.get("proyectos"))}
        marcados.append(corto)
        LOG.info("Trozo repetido: %s es %s", corto["nombre"], exportar_brutos.texto_duplicado(corto))
    if ffmpeg:
        marcados += repetidos_por_sonido(clips, origen, ffmpeg, mxf, nuevo)
    marcados += repetidos_por_nombre(clips, origen, nuevo)
    if ffmpeg:
        marcados += repetidos_por_contenido(clips, origen, ffmpeg, mxf, progreso, nuevo)
    return marcados + [c for c in clips if not nuevo(c) and c.get("contenido_en")]  # los de antes, como estaban


def repetidos_por_nombre(clips, origen, nuevo=lambda c: True):
    """Lo que queda: clips de tarjeta P2 con el mismo identificador de cámara (0008AY, 00059S.new.04) en el mismo
    proyecto, uno más largo (30/10/2026: "si hay uno 00059S más largo, que no meta estos"). El corto va a la papelera si
    su primer y su último timecode de cinta están en el largo, a la distancia que toca (mxf_util.situar_tc_dv, que no
    supone el timecode seguido): así no se pierden trozos distintos del mismo clip de cámara cuando el largo no es el
    clip entero. Sin subcódigo DV, con el timecode del fichero dentro del largo; sin ningún timecode, solo por el nombre.
    Si el largo es un master clip de varios tramos (agrupar_clips), se mira en cada tramo."""
    import lecturas
    ruta = lambda c: ruta_larga(Path(origen) / c["fichero_video"])
    tramos = defaultdict(list)
    for c in clips:
        if c.get("tramo_de"):
            tramos[c["tramo_de"]].append(c)

    def dentro(corto, largo):
        """Fotograma del largo donde empieza el corto; False si no está dentro; None si no hay timecode para saberlo."""
        fps = exportar_brutos.fps_num(largo.get("fps")) or 25
        a_f = lambda x: exportar_brutos.tc_cinta(x, largo.get("fps"))
        dv = corto.get("dv") or {}
        ini, fin = (dv.get("inicio") or {}).get("tc"), (dv.get("fin") or {}).get("tc")
        n = dv.get("fotogramas") or int(round((corto.get("duracion") or 0) * fps))
        if ini and fin and (largo.get("dv") or {}).get("inicio", {}).get("tc"):
            sitios = lecturas.situar(largo["fichero_video"], ruta(largo), [a_f(ini), a_f(fin)], a_f)
            a, b = sitios.get(a_f(ini)), sitios.get(a_f(fin))
            return False if a is None or b is None or abs((b - a + 1) - n) > 2 else a
        if corto.get("timecode") and largo.get("timecode"):
            t0, l0 = a_f(corto["timecode"]), a_f(largo["timecode"])
            nl = int(round((largo.get("duracion") or 0) * fps))
            return t0 - l0 if l0 <= t0 and t0 + n <= l0 + nl + 1 else False
        return None

    marcados = []
    for largo, cortos in exportar_brutos.mismo_clip_de_camara(clips):
        base = largo.get("tramo_de") or largo.get("clave")
        candidatos = sorted([c for c in clips if c.get("clave") == base] + tramos.get(base, []), key=lambda c: c.get("tramo") or "") or [largo]
        for corto in cortos:
            if not nuevo(corto):
                continue
            hallado, error = None, None
            for l in candidatos:
                try:
                    desde = dentro(corto, l)
                except (OSError, ValueError) as e:
                    error = e
                    continue
                if desde is not False:
                    hallado = (l, desde)
                    break
            if hallado is None:
                if error is not None:
                    LOG.warning("Trozos repetidos: no se puede comprobar %s en %s (%s)", corto["nombre"], largo["nombre"], error)
                else:
                    LOG.info("Mismo clip de cámara pero su timecode no está dentro (%s en %s): se mira el sonido", corto["nombre"], largo["nombre"])
                corto["mismo_nombre"] = {"clave": largo.get("clave"), "nombre": largo["nombre"]}
                continue
            l, desde = hallado
            fps = exportar_brutos.fps_num(l.get("fps")) or 25
            n = (corto.get("dv") or {}).get("fotogramas") or int(round((corto.get("duracion") or 0) * fps))
            corto["contenido_en"] = {"clave": l.get("clave"), "nombre": l["nombre"] + (" (tramo %s)" % l["tramo"] if l.get("tramo") else ""),
                                     "por": "nombre", "desde": None if desde is None else round(desde / fps, 1),
                                     "hasta": None if desde is None else round((desde + n) / fps, 1), "mismo_proyecto": True}
            marcados.append(corto)
            LOG.info("Trozo repetido (mismo clip de cámara): %s es %s", corto["nombre"], exportar_brutos.texto_duplicado(corto))
    return marcados


VENTANA_SONIDO = 3.0  # segundos del principio y del final del trozo que se comparan
LARGO_MIN = 60.0  # s: el sonido de cada trozo se busca entero dentro de los clips de su proyecto de al menos 1 minuto
SONIDO_LARGOS_MAX = 7200.0  # s de sonido de esos largos por proyecto, como mucho (lo que se lee del disco)


def repetidos_por_contenido(clips, origen, ffmpeg, mxf, progreso=None, nuevo=lambda c: True):
    """Lo que queda, por el contenido y no por los datos (3/11/2026: 00059S.new.07 y .04, de la misma grabación que un
    00059S.new.01 de casi 10 minutos, seguían en el bruto porque su timecode y su hora de grabación decían que eran de
    después de su final; el material sí estaba dentro). El sonido de cada clip (los 3 primeros y los 3 últimos segundos,
    muestra a muestra) se busca en cualquier punto del sonido entero de los clips largos de su proyecto, con el mismo
    origen (material de cámara con material de cámara, etc.). Exigir las mismas muestras, y que el sonido varíe
    (exportar_brutos.sonido_con_forma), evita confundirlo con otra toma o con un silencio. Lo que se encuentra queda en
    lecturas.json ("contenido": solo la posición, nunca el sonido)."""
    import lecturas
    mxf_por_ruta = {m["ruta"]: m for m in mxf}
    por_proyecto = defaultdict(list)
    for c in exportar_brutos.con_video(clips):
        if c.get("render") or not c.get("duracion") or not c.get("num_audio"):
            continue
        for p in c.get("proyectos") or []:
            por_proyecto[p].append(c)
    leido, sin_forma, marcados, pares, t0 = {}, set(), [], 0, time.monotonic()
    aviso = {"t": time.monotonic()}

    def avance(p, i, n):  # cada 20 s, por dónde va: es el paso más largo y antes no decía nada
        if progreso and time.monotonic() - aviso["t"] > 20:
            aviso["t"] = time.monotonic()
            progreso("4/6 Trozos repetidos: proyecto %d de %d (%s), %d comparaciones" % (i, n, p, pares))

    def sonido(c, inicio, dur):
        canales = exportar_brutos.canales_clip(c, mxf_por_ruta)
        if not canales:
            return b""
        return exportar_brutos.muestras_sonido(ffmpeg, ruta_larga(Path(origen) / canales[0]["ruta"]), canales[0], inicio, dur)

    def huella(corto):
        """(principio, final, muestras por segundo) del sonido del corto, o None si no sirve de huella. Se lee una vez."""
        k = corto.get("clave")
        if k not in leido:
            dur = corto["duracion"]
            v = min(VENTANA_SONIDO, dur)
            principio = sonido(corto, 0, v)
            if not exportar_brutos.sonido_con_forma(principio):
                leido[k] = None
            else:
                tasa = round(len(principio) / 2 / v / 100) * 100 or 48000
                leido[k] = (principio, sonido(corto, dur - v, v) if dur > v + 1 else b"", tasa)
        return leido[k]

    def buscar(corto, entero):
        h = huella(corto)
        if h is None:
            return "sin_forma"
        principio, final, tasa = h
        pos = exportar_brutos.buscar_muestras(principio, entero())
        if pos is None:
            return None
        desde = pos / tasa
        if final:  # el final, en su sitio
            v = len(final) / 2 / tasa
            fin = int(round((desde + corto["duracion"] - v) * tasa)) * 2
            ventana = entero()[max(0, fin - int(0.05 * tasa) * 2): fin + len(final) + int(0.05 * tasa) * 2]
            if exportar_brutos.buscar_muestras(final, ventana) is None:
                return None
        return round(desde, 3)

    sonidos = {}

    def todo_de(largo):  # el sonido entero del largo, solo si hace falta (y una vez)
        k = largo.get("clave")
        if k not in sonidos:
            sonidos[k] = sonido(largo, 0, largo["duracion"] + 1)
        return sonidos[k]

    def comparar(corto, largo):
        """Marca el corto si su sonido está en el largo. True si lo está."""
        nonlocal pares
        pares += 1
        try:
            desde = lecturas.ACTIVAS.leer("contenido", [corto.get("clave"), largo.get("clave")],
                                          lambda: buscar(corto, lambda: todo_de(largo)))
        except OSError as e:
            LOG.debug("Trozos repetidos por el contenido: %s en %s (%s)", corto["nombre"], largo["nombre"], e)
            return False
        if desde == "sin_forma":
            sin_forma.add(corto.get("clave"))  # no sirve de huella con ningún largo
        if desde in (None, "sin_forma"):
            return False
        corto["contenido_en"] = {"clave": largo.get("clave"), "nombre": largo["nombre"], "desde": round(desde, 1),
                                 "hasta": round(desde + corto["duracion"], 1), "por": "sonido", "mismo_proyecto": True}
        corto.pop("mismo_nombre", None)
        marcados.append(corto)
        LOG.info("Trozo repetido (su sonido está en el largo): %s es %s", corto["nombre"], exportar_brutos.texto_duplicado(corto))
        return True

    # El nombre es la primera pista (3/11/2026: "el nombre es un indicativo vital"): un clip de cámara con el mismo
    # identificador que otro más largo (repetidos_por_nombre, que no lo encontró por el timecode) se compara siempre con
    # ese largo, dure lo que dure. Si tampoco está por el sonido, se queda con el aviso para revisarlo en el montaje.
    por_clave = {c.get("clave"): c for c in clips}
    for corto in clips:
        largo = por_clave.get((corto.get("mismo_nombre") or {}).get("clave"))
        if largo is None or not nuevo(corto) or corto.get("contenido_en") or corto.get("clave") in sin_forma:
            continue
        if corto.get("num_audio") and largo.get("num_audio") and corto.get("duracion") and largo.get("duracion"):
            comparar(corto, largo)

    por_proyecto = {p: cs for p, cs in por_proyecto.items() if any(nuevo(c) for c in cs)}  # los sumados ya están mirados
    for i, (p, cs) in enumerate(sorted(por_proyecto.items()), 1):
        avance(p, i, len(por_proyecto))
        largos, total = [], 0.0
        for c in sorted((c for c in cs if c["duracion"] >= LARGO_MIN), key=lambda c: -c["duracion"]):
            if total + c["duracion"] > SONIDO_LARGOS_MAX:
                break
            largos.append(c)
            total += c["duracion"]
        for largo in largos:
            if largo.get("contenido_en"):
                continue
            # Los otros tramos del mismo master clip también se comparan, aunque duren lo mismo (3/11/2026: "si son 9:54,
            # a lo mejor conviene analizar la huella por si es el mismo clip"): si su sonido es idéntico, es una copia
            mio = largo.get("tramo_de") or largo.get("clave")
            hermano = lambda c: (c.get("tramo_de") or c.get("clave")) == mio
            cortos = [c for c in cs if c is not largo and not c.get("contenido_en") and nuevo(c)
                      and (c["duracion"] < largo["duracion"] or (hermano(c) and c["duracion"] <= largo["duracion"]))
                      and (c.get("origen") or "") == (largo.get("origen") or "")]
            for corto in cortos:
                if corto.get("contenido_en") or corto.get("clave") in sin_forma:
                    continue
                if (corto.get("mismo_nombre") or {}).get("clave") == largo.get("clave"):
                    continue  # ya comparado arriba
                avance(p, i, len(por_proyecto))
                comparar(corto, largo)
    quedan = [c for c in clips if c.get("mismo_nombre") and not c.get("contenido_en")]
    for c in quedan:
        LOG.info("Mismo clip de cámara que %s, pero no está dentro ni por el timecode ni por el sonido: %s se queda (aviso en el "
                 "montaje para revisarlo)", c["mismo_nombre"]["nombre"], c["nombre"])
    LOG.info("Trozos repetidos por el contenido: %d comparaciones, %d encontrados (%.0f s)", pares, len(marcados), time.monotonic() - t0)
    return marcados



def repetidos_por_sonido(clips, origen, ffmpeg, mxf, nuevo=lambda c: True):
    """Trozos repetidos de cualquier formato. Candidatos: el tramo de timecode del fichero cae dentro del de otro clip
    (exportar_brutos.duplicados_tc). Se confirma con el sonido del primer canal: los 3 primeros y los 3 últimos segundos
    del trozo tienen que estar, muestra a muestra, en el clip largo en ese punto (Avid copia el sonido tal cual al
    consolidar o hacer un subclip). Exigir muestras idénticas, y no un sonido parecido, evita confundir un trozo con otra
    cámara que grababa lo mismo a la vez (con otro micrófono, el volumen difiere unos 6 dB de media). Y el sonido tiene
    que variar (exportar_brutos.sonido_con_forma): un tono de referencia o un silencio son iguales en cualquier sitio."""
    try:
        candidatos = [d for d in exportar_brutos.duplicados_tc(clips) if nuevo(d["corto"])]
    except Exception as e:
        LOG.warning("Trozos repetidos por el sonido: no se pueden buscar (%s)", e)
        return []
    mxf_por_ruta = {m["ruta"]: m for m in mxf}
    leidos, marcados, t0 = OrderedDict(), [], time.monotonic()

    def sonido(c, inicio, dur):
        """Lo leído se recuerda (los últimos 300 tramos, unos 100 MB): con cámaras que empiezan cada clip en 00:00:00:00,
        el principio de un mismo largo se compara con muchos cortos."""
        canales = exportar_brutos.canales_clip(c, mxf_por_ruta)
        if not canales:
            return b""
        clave = (c.get("clave"), round(inicio, 3), round(dur, 3))
        if clave in leidos:
            leidos.move_to_end(clave)
        else:
            leidos[clave] = exportar_brutos.muestras_sonido(ffmpeg, ruta_larga(Path(origen) / canales[0]["ruta"]), canales[0], inicio, dur)
            if len(leidos) > 300:
                leidos.popitem(last=False)
        return leidos[clave]

    def comparar(corto, largo, d):
        """Dónde empieza el trozo en el largo (s), None si su sonido no está en el largo o "sin_forma" si no sirve de
        huella. Lee el disco: queda en lecturas.json (solo el resultado, nunca el sonido)."""
        fps = exportar_brutos.fps_num(largo.get("fps")) or 25
        dur = corto.get("duracion") or 0
        v = min(VENTANA_SONIDO, dur)
        principio = sonido(corto, 0, v)
        if not exportar_brutos.sonido_con_forma(principio):
            return "sin_forma"
        tasa = round(len(principio) / 2 / v / 100) * 100 or 48000  # muestras por segundo (no se remuestrea)
        ini = max(0.0, d["desde"] / fps - 0.3)
        pos = exportar_brutos.buscar_muestras(principio, sonido(largo, ini, v + 0.6))
        if pos is None:
            return None
        desde = ini + pos / tasa
        if dur > v + 1:  # el final, en su sitio
            final = sonido(corto, dur - v, v)
            ini2 = max(0.0, desde + dur - v - 0.3)
            pos2 = exportar_brutos.buscar_muestras(final, sonido(largo, ini2, v + 0.6)) if len(final) >= tasa else None
            if pos2 is None or abs(ini2 + pos2 / tasa - (desde + dur - v)) > 0.05:
                return None
        return desde

    import lecturas
    sin_forma = set()
    for d in candidatos:
        corto, largo = d["corto"], d["largo"]
        if corto.get("contenido_en") or corto.get("clave") in sin_forma:
            continue
        dur = corto.get("duracion") or 0
        try:
            desde = lecturas.ACTIVAS.leer("sonido", [corto.get("clave"), largo.get("clave"), d["desde"]],
                                          lambda: comparar(corto, largo, d))
            if desde == "sin_forma":
                sin_forma.add(corto.get("clave"))  # no sirve de huella con ningún largo
                continue
            if desde is None:
                continue
        except OSError as e:
            LOG.warning("Trozos repetidos: no se puede leer %s o %s (%s)", corto["nombre"], largo["nombre"], e)
            continue
        comun = set(corto.get("proyectos") or ()) & set(largo.get("proyectos") or ())
        corto["contenido_en"] = {"clave": largo.get("clave"), "nombre": largo["nombre"], "desde": round(desde, 1),
                                 "hasta": round(desde + dur, 1), "por": "sonido",
                                 "mismo_proyecto": bool(comun) or not (corto.get("proyectos") or largo.get("proyectos"))}
        marcados.append(corto)
        LOG.info("Trozo repetido (por el sonido): %s es %s", corto["nombre"], exportar_brutos.texto_duplicado(corto))
    LOG.info("Trozos repetidos por el sonido: %d candidatos por timecode, %d confirmados (%.0f s)", len(candidatos), len(marcados),
             time.monotonic() - t0)
    return marcados


RE_PISTA_AVID = re.compile(r"^([A-Za-z]+\d+)\.")  # V01.5CD8B0EA_… / A02.5CD8B0F1_…: la pista del fichero


def quitar_copias(fichs):
    """Dos copias del mismo fichero de Avid (mismo nombre y tamaño, en dos carpetas de media) son uno solo: si no, el
    clip llevaba cada pista de sonido dos veces (3/11/2026). Se queda la de la carpeta donde están más ficheros del
    clip. Devuelve (ficheros, copias quitadas)."""
    carpetas = Counter(carpeta_de(f["ruta"]) for f in fichs)
    por = defaultdict(list)
    for f in fichs:
        por[(f["nombre"].lower(), f.get("bytes"))].append(f)
    quedan, quitadas = [], []
    for grupo in por.values():
        grupo.sort(key=lambda f: (-carpetas[carpeta_de(f["ruta"])], f["ruta"]))
        quedan.append(grupo[0])
        quitadas += [f["ruta"] for f in grupo[1:]]
    return sorted(quedan, key=lambda f: f["ruta"]), quitadas


def tramos_de_clip(fichs):
    """Un master clip de Avid puede estar hecho de varios tramos seguidos, cada uno con su vídeo y sus pistas de sonido
    (3/11/2026: un 00059S.new.01 de 26:40 en tres ficheros de vídeo de 9:54, 9:54 y 6:52, con 12 de sonido; se exportaba
    el primer vídeo con el sonido de los tres encima, y los otros dos tramos no salían). Cada vídeo va con el fichero de
    cada pista (A01, A02…) creado en el mismo orden (el número de su paquete de fichero, que Avid da seguido) y de la
    misma duración.
    Devuelve [[ficheros del tramo]] en el orden de la grabación, o None si no se sabe repartir (se deja como estaba)."""
    es_video = lambda f: any(p["tipo"] == "video" for p in f["pistas"])
    videos = [f for f in fichs if es_video(f)]
    if len(videos) < 2:
        return None
    pista = lambda f: RE_PISTA_AVID.match(f["nombre"])
    if not all(pista(f) for f in fichs):
        return None

    def orden(f):
        """El paquete de fichero de su vídeo o su sonido (material del UMID), en el orden en que Avid los creó."""
        p = next((p for p in f["pistas"] if p["tipo"] in ("video", "audio") and p.get("file_package_umid")), None)
        return (material(p["file_package_umid"]).upper() if p else "", f["nombre"])
    videos.sort(key=orden)
    por_pista = defaultdict(list)
    for f in fichs:
        if not es_video(f):
            por_pista[pista(f).group(1).upper()].append(f)
    tramos = [[v] for v in videos]
    for fs in por_pista.values():
        if len(fs) != len(videos):
            return None
        for k, f in enumerate(sorted(fs, key=orden)):
            if abs((f.get("duracion") or 0) - (videos[k].get("duracion") or 0)) > 0.5:
                return None
            tramos[k].append(f)

    def cuando(t):
        d = (t[0].get("dv") or {}).get("inicio") or {}
        return (str(d.get("fecha") or ""), str(d.get("hora") or ""), str(d.get("tc") or ""))
    if all(cuando(t)[0] for t in tramos):
        tramos.sort(key=cuando)
    return tramos


def agrupar_clips(mxf):
    """Los MXF OP-Atom llevan una pista por fichero; los que comparten UMID
    son el mismo clip. Los que no tienen UMID se agrupan por nombre. Las copias del mismo fichero cuentan una vez
    (quitar_copias) y un master clip de varios tramos da un clip por tramo (tramos_de_clip): "tramo" ("2/3") y
    "tramo_de" (la clave del primero); el primero conserva la clave del master clip."""
    grupos = defaultdict(list)
    for m in mxf:
        if m.get("error"):
            continue
        clave = m.get("umid") or ("ENLACE:" + m["ruta"] if m.get("enlazado") else "NOMBRE:" + (m.get("nombre_clip") or m["nombre"]))
        grupos[clave].append(m)

    def clip_de(clave, fichs):
        video = [f for f in fichs if any(p["tipo"] == "video" for p in f["pistas"])]
        pv = next((p for f in video for p in f["pistas"] if p["tipo"] == "video"), None)
        dur = max((f["duracion"] or 0) for f in fichs) if fichs else None
        return {
            "clave": clave,
            "nombre": next((f["nombre_clip"] for f in fichs if f.get("nombre_clip")), fichs[0]["nombre"]),
            "ficheros": [f["ruta"] for f in fichs],
            "fichero_video": video[0]["ruta"] if video else None,
            "num_video": len(video),
            "num_audio": sum(max(1, int(p.get("canales") or 1)) for f in fichs for p in f["pistas"] if p["tipo"] == "audio"),  # canales
            "duracion": dur,
            "bytes": sum(f["bytes"] for f in fichs),
            "codec_video": pv["codec"] if pv else None,
            "resolucion": resolucion_vista(pv),
            "fps": pv["fps"] if pv else None,
            "timecode": next((f.get("timecode") for f in fichs if f.get("timecode")), None),
            "comentarios": next((f["comentarios"] for f in fichs if f.get("comentarios")), {}),
            "en_cuarentena": any(f["en_cuarentena"] for f in fichs),
            "proyectos": [],
            "render": False,
            "origen": "Sin determinar",
            "origen_detalle": {},
            "marca": next((f["marca"] for f in fichs if f.get("marca")), None),
            "marca_tipo": next((f["marca_tipo"] for f in fichs if f.get("marca")), None),
            "dv": next((f["dv"] for f in video if f.get("dv")), None),
        }

    clips, copias, partidos = [], 0, 0
    for clave, fichs in grupos.items():
        fichs, quitadas = quitar_copias(fichs)
        copias += len(quitadas)
        tramos = tramos_de_clip(fichs)
        if not tramos:
            c = clip_de(clave, fichs)
            if quitadas:
                c["copias"] = quitadas
            clips.append(c)
            continue
        partidos += 1
        fps = None
        inicio = None
        for k, tramo in enumerate(tramos):
            c = clip_de(clave if k == 0 else "%s#%d" % (clave, k + 1), tramo)
            c["tramo"] = "%d/%d" % (k + 1, len(tramos))
            if k:
                c["tramo_de"] = clave
                tc_dv = ((c.get("dv") or {}).get("inicio") or {}).get("tc")
                if tc_dv:  # el timecode del fichero es el del master clip: el del tramo, el que grabó la cámara
                    c["timecode"] = tc_dv
                elif c.get("timecode") and c.get("fps"):
                    try:
                        fps = exportar_brutos.fps_num(c["fps"])
                        inicio = inicio if inicio is not None else exportar_brutos.tc_a_frames(c["timecode"], fps)
                        antes = sum(round((x[0].get("duracion") or 0) * fps) for x in tramos[:k])
                        c["timecode"] = exportar_brutos.fmt_tc(inicio + antes, fps)
                    except (ValueError, ZeroDivisionError):
                        pass
            if quitadas:
                c["copias"] = quitadas
            clips.append(c)
        LOG.info("Clip de varios tramos: %s, %d tramos (%s)", clips[-1]["nombre"], len(tramos),
                 ", ".join("%.1f s" % (t[0].get("duracion") or 0) for t in tramos))
    clips.sort(key=lambda c: (c["nombre"], c.get("tramo") or ""))
    LOG.info("Clips reconstruidos: %d (%d master clips de varios tramos; %d copias repetidas de ficheros, contadas una vez)",
             len(clips), partidos, copias)
    return clips


RE_NOMBRE_RENDER = re.compile(r",[^,]+,\d+(\.\w+\.\d+)*$")


EXT_ENLAZABLE = {".mov", ".mp4", ".m4v", ".mxf", ".mts", ".m2ts", ".avi", ".mkv", ".mpg", ".mpeg", ".mp2", ".wav", ".aif", ".aiff",
                 ".mp3", ".m4a", ".3gp"}


def partes_ruta(texto):
    """Componentes de una ruta de Windows, Mac (/Volumes/..., 'Macintosh HD:...') o Linux."""
    return [x for x in re.split(r"[\\/:]+", str(texto or "")) if x]


def localizar(fichero_origen, indice):
    """El fichero del disco que corresponde a la ruta que guarda el bin (media enlazada): por nombre y, si hay varios
    con ese nombre (C0001.MP4 de dos tarjetas), el que comparte más carpetas por el final. Da igual la letra de unidad,
    que venga de un Mac o que la carpeta se haya movido. None si no está o si no se puede saber cuál es."""
    partes = [x.lower() for x in partes_ruta(fichero_origen)]
    candidatos = indice.get(partes[-1], []) if partes else []
    if len(candidatos) <= 1:
        return candidatos[0] if candidatos else None

    def comun(f):
        q = [x.lower() for x in partes_ruta(f["ruta"])]
        n = 0
        while n < min(len(q), len(partes)) and q[-1 - n] == partes[-1 - n]:
            n += 1
        return n
    puntos = sorted(((comun(f), f["ruta"], f) for f in candidatos), key=lambda t: -t[0])
    return puntos[0][2] if puntos[0][0] > puntos[1][0] else None


def buscar_enlazados(bins, ficheros, mxf):
    """Media enlazada (AMA) o importada cuya media de Avid no está: clips de bin sin MXF de Avid cuyo fichero original
    (la ruta que guarda el bin) sí está en el disco. Devuelve (ficheros del inventario que hay que analizar,
    {ruta del bin: ruta en el disco}, [rutas del bin que no están en el disco])."""
    materiales = set()
    for m in mxf:
        if m.get("umid"):
            materiales.add(material(m["umid"]))
        materiales.update(material(p["file_package_umid"]) for p in m.get("pistas", []) if p.get("file_package_umid"))
    indice = defaultdict(list)
    for f in ficheros:
        if f["ext"] in EXT_ENLAZABLE:
            indice[f["nombre"].lower()].append(f)
    ya = {m["ruta"] for m in mxf}
    analizar, enlaces, faltan = {}, {}, []
    for b in bins:
        for clip in b["clips"] if b.get("ok") else []:
            origen = clip.get("fichero_origen")
            if not origen or clip.get("render") or origen in enlaces:
                continue
            ids = [(clip.get("mob_id") or {}).get(k) for k in ("le", "be")]
            ids += [(fu.get("mob_id") or {}).get(k) for fu in clip.get("fuentes", []) for k in ("le", "be")]
            if any(material(i) in materiales for i in ids if i):
                continue  # tiene su media de Avid
            f = localizar(origen, indice)
            if f:
                enlaces[origen] = f["ruta"]
                if f["ruta"] not in ya:
                    analizar[f["ruta"]] = f
            else:
                faltan.append(origen)
    return list(analizar.values()), enlaces, sorted(set(faltan))


def es_ruta_de_mac(texto):
    t = str(texto or "")
    return t.startswith(("/Volumes/", "/Users/")) or t.startswith("Macintosh HD") or bool(re.match(r"^[^\\/:]+:[^\\]", t) and not re.match(r"^[A-Za-z]:", t))


def cruzar(proyectos, bins, clips, mxf=(), enlaces=None):
    """Relaciona clips de bin (MobID) con clips físicos (UMID de los MXF).

    Vía principal: número de material del master clip == material del
    material_package_umid del MXF (se prueban dos codificaciones del UUID).
    Vía secundaria: los source mobs del clip == file_package_umid de los MXF.
    Los clips 'precompute' (renders de efectos) se marcan y no cuentan como
    material. Un clip físico puede pertenecer a varios proyectos.

    Media enlazada: enlaces ({ruta del bin: ruta en el disco}, de buscar_enlazados) para los que no tienen MXF de Avid.

    Cruce aproximado: solo en un proyecto donde el exacto no ha dado ninguna coincidencia, por nombre
    y duración, y solo si el emparejamiento es único en los dos sentidos (lo demás queda como ambiguo)."""
    enlaces = enlaces or {}
    por_clave = {c["clave"]: c for c in clips}
    por_material = {material(c["clave"]): c for c in clips if c["clave"] and not c["clave"].startswith("NOMBRE:")}
    por_fichero_pkg = {}
    for m in mxf:
        for p in m.get("pistas", []):
            if p.get("file_package_umid"):
                por_fichero_pkg[material(p["file_package_umid"])] = m["ruta"]
    ruta_a_clip = {r: c for c in clips for r in c["ficheros"]}

    coincidencias = Counter()
    nuevo_pr = lambda: {"clips_bin": 0, "online": 0, "offline": 0, "renders": 0, "claves": set(), "exactos": 0, "aproximados": 0,
                        "ambiguos": 0, "offline_items": [], "secuencias": 0, "secuencias_nombres": set(), "volumenes": Counter(),
                        "origenes": Counter()}
    por_proyecto = defaultdict(nuevo_pr)
    for c in clips:  # los de carpetas sin proyecto de Avid ya llegan con su proyecto (asignar_sueltos)
        for p in c.get("proyectos") or []:
            por_proyecto[p]["claves"].add(c["clave"])
            por_proyecto[p]["online"] += 1

    tramos = defaultdict(list)  # los demás tramos de un master clip de varios (agrupar_clips): van con el primero
    for c in clips:
        if c.get("tramo_de"):
            tramos[c["tramo_de"]].append(c)

    def asignar(fisico, clip, proyecto, pr, nbin):
        for t in tramos.get(fisico["clave"], []):
            asignar(t, clip, proyecto, pr, nbin)
        pr["online"] += 1
        if nbin and nbin not in fisico.setdefault("bins", []):  # para el origen: el nombre del bin es una pista
            fisico["bins"].append(nbin)
        if clip.get("nombre") and clip["nombre"] not in fisico.setdefault("nombres_bin", []):  # y el nombre en el bin
            fisico["nombres_bin"].append(clip["nombre"])
        pr["claves"].add(fisico["clave"])
        if clip.get("fichero_origen") and not fisico.get("fichero_origen"):
            fisico["fichero_origen"] = clip["fichero_origen"]
        if clip.get("origen") and (not fisico.get("origen") or fisico["origen"] == "Sin determinar"):
            fisico["origen"], fisico["origen_detalle"] = clip["origen"], clip.get("origen_detalle", {})
        if clip.get("volumenes") and not fisico.get("volumenes"):
            fisico["volumenes"] = clip["volumenes"]
        for k, v in (clip.get("columnas") or {}).items():
            fisico.setdefault("columnas", {}).setdefault(k, v)
        if str(clip.get("creado") or "") >= "1995" and (not fisico.get("en_avid") or clip["creado"] < fisico["en_avid"]):
            fisico["en_avid"] = clip["creado"]  # cuándo entró en Avid (exportar_brutos.reloj_mal_puesto)
        if proyecto not in fisico["proyectos"]:
            fisico["proyectos"].append(proyecto)
    for b in bins:
        if not b["ok"]:
            continue
        pr = por_proyecto[b["proyecto"]]
        pr["secuencias"] += sum(1 for s in b["secuencias"] if not s.get("uso"))
        pr["secuencias_nombres"].update(s["nombre"] for s in b["secuencias"] if not s.get("uso") and s.get("nombre"))
        for clip in b["clips"]:
            ids = clip.get("mob_id") or {}
            fisico, modo = None, None
            for k in ("le", "be"):
                if material(ids.get(k)) in por_material:
                    fisico, modo = por_material[material(ids[k])], k
                    break
            if not fisico:
                for fu in clip.get("fuentes", []):
                    for k in ("le", "be"):
                        ruta = por_fichero_pkg.get(material((fu.get("mob_id") or {}).get(k)))
                        if ruta and ruta in ruta_a_clip:
                            fisico, modo = ruta_a_clip[ruta], "fuente_" + k
                            break
                    if fisico:
                        break
            if not fisico and clip.get("fichero_origen") in enlaces and enlaces[clip["fichero_origen"]] in ruta_a_clip:
                fisico, modo = ruta_a_clip[enlaces[clip["fichero_origen"]]], "enlace"
                if fisico["clave"].startswith("ENLACE:") and clip.get("nombre"):
                    fisico["nombre"] = clip["nombre"]  # el nombre del bin, no el del fichero (C0001.MP4)
            for v in clip.get("volumenes", []):
                pr["volumenes"][v] += 1
            if fisico:
                pr["exactos"] += 1
            if clip.get("render"):
                pr["renders"] += 1
                for f in ([fisico] + tramos.get(fisico["clave"], [])) if fisico else []:
                    f["render"] = True
                    if b["proyecto"] not in f.setdefault("proyectos_render", []):  # van al bruto de piezas del proyecto
                        f["proyectos_render"].append(b["proyecto"])
                    coincidencias[modo] += 1
                continue
            pr["clips_bin"] += 1
            if fisico:
                coincidencias[modo] += 1
                asignar(fisico, clip, b["proyecto"], pr, b["nombre"])
            else:
                pr["offline"] += 1
                pr["offline_items"].append((clip, b["nombre"]))
            pr["origenes"][clip.get("origen") or "Sin determinar"] += 1

    # Cruce aproximado por nombre y duración (ver docstring). Solo con clips físicos que no estén ya en ningún proyecto.
    normal = nombre_normal
    for proyecto, pr in sorted(por_proyecto.items()):
        if pr["exactos"] or not pr["offline_items"] or not clips:
            continue
        libres = [c for c in clips if not c["proyectos"] and not c.get("render") and c.get("duracion") is not None]
        candidatos = {}
        for i, (clip, _) in enumerate(pr["offline_items"]):
            if clip.get("segundos") is None:
                continue
            cs = [c for c in libres if normal(c["nombre"]) == normal(clip["nombre"]) and abs(clip["segundos"] - c["duracion"]) <= 0.5]
            if cs:
                candidatos[i] = cs
        veces = Counter(c["clave"] for cs in candidatos.values() for c in cs)
        emparejados = set()
        for i, cs in candidatos.items():
            if len(cs) == 1 and veces[cs[0]["clave"]] == 1:
                cs[0]["coincidencia"] = "aproximada"
                asignar(cs[0], pr["offline_items"][i][0], proyecto, pr, pr["offline_items"][i][1])
                coincidencias["nombre_duracion"] += 1
                pr["aproximados"] += 1
                emparejados.add(i)
            else:
                pr["ambiguos"] += 1
        pr["offline"] -= len(emparejados)
        pr["offline_items"] = [x for i, x in enumerate(pr["offline_items"]) if i not in emparejados]
        if pr["aproximados"] or pr["ambiguos"]:
            LOG.info("Cruce aproximado en %s: %d emparejados por nombre y duración, %d ambiguos", proyecto, pr["aproximados"], pr["ambiguos"])

    # Renders de efectos que no están en ningún bin: Avid los llama "<clip o secuencia>,<efecto>,<n>"
    # (p. ej. "PIEZA X,Dissolve,3"). En el disco de México lo cumplen 1.100 de los 1.200 renders con bin y
    # ningún clip de material, así que se tratan como renders y no como huérfanos.
    for c in clips:
        if not c["proyectos"] and not c.get("render") and RE_NOMBRE_RENDER.search(c.get("nombre") or ""):
            c["render"] = True
            c["render_por_nombre"] = True
    huerfanos = [c for c in clips if not c["proyectos"] and not c.get("render")]
    renders = [c for c in clips if c.get("render")]
    compartidos = [c for c in clips if len(c["proyectos"]) > 1]
    resumen_proy = []
    for p in proyectos:
        pr = por_proyecto.get(p["nombre"]) or nuevo_pr()
        cs = [por_clave[k] for k in sorted(pr["claves"])]  # en orden: el informe sale igual cada vez
        codecs = Counter((c["codec_video"], c["resolucion"], c["fps"]) for c in cs if c["codec_video"])
        resumen_proy.append({
            "proyecto": p["nombre"],
            "bins": p["num_bins"],
            "bins_ilegibles": sum(1 for b in bins if b["proyecto"] == p["nombre"] and not b["ok"]),
            "clips_en_bin": pr["clips_bin"],
            "renders": pr["renders"],
            "secuencias": pr["secuencias"],
            "clips_online": pr["online"],
            "clips_offline": pr["offline"],
            "clips_aproximados": pr["aproximados"],
            "clips_ambiguos": pr["ambiguos"],
            "clips_fisicos": len(cs),
            "clips_compartidos": sum(1 for c in cs if len(c["proyectos"]) > 1),
            "segundos": round(sum(c["duracion"] or 0 for c in cs), 1),
            "bytes": sum(c["bytes"] for c in cs),
            "formatos": [{"codec": k[0], "resolucion": k[1], "fps": k[2], "clips": v} for k, v in codecs.most_common()],
            "mezcla_formatos": len(codecs) > 1,
            "volumenes": dict(pr["volumenes"].most_common()),
            "origenes": dict(pr["origenes"].most_common()),
            "secuencias_nombres": sorted(pr["secuencias_nombres"]),
            "offline_detalle": [{"nombre": clip["nombre"], "volumenes": clip.get("volumenes", []), "segundos": clip.get("segundos"), "bin": nbin,
                                 "fichero_origen": clip.get("fichero_origen"), "origen": clip.get("origen")}
                                for clip, nbin in pr["offline_items"][:200]],
        })
    LOG.info("Cruce: coincidencias %s; huérfanos %d; renders %d; compartidos %d", dict(coincidencias), len(huerfanos), len(renders), len(compartidos))
    grabacion = fijar_fechas_grabacion(clips, mxf)
    return {
        "fecha_grabacion": grabacion,
        "modo_coincidencia": dict(coincidencias),
        "por_proyecto": resumen_proy,
        "huerfanos": [{"nombre": c["nombre"], "clave": c["clave"], "ficheros": c["ficheros"], "duracion": c["duracion"], "bytes": c["bytes"]}
                      for c in huerfanos],
        "renders": len(renders),
        "compartidos": [{"nombre": c["nombre"], "proyectos": c["proyectos"], "duracion": c["duracion"]} for c in compartidos],
    }


# ---------------------------------------------------------------------------
# Paso 5: miniaturas
# ---------------------------------------------------------------------------

def miniaturas(clips, origen, ffmpeg, destino, progreso, maximo=0):
    carpeta = destino / "miniaturas"
    carpeta.mkdir(exist_ok=True)
    con_video = [c for c in clips if c["fichero_video"]]
    if maximo:
        con_video = con_video[:maximo]
    total, hechos, fallos = len(con_video), 0, 0

    def trabajo(idx, c):
        salida = carpeta / ("%05d_%s.jpg" % (idx, nombre_seguro(c["nombre"], 40)))
        pos = max(0.0, (c["duracion"] or 0) * 0.10)
        cmd = [ffmpeg, "-v", "error", "-y", "-ss", "%.2f" % pos, "-i", ruta_larga(Path(origen) / c["fichero_video"]),
               "-frames:v", "1", "-vf", "scale=%d:-2" % MINIATURA_ANCHO, "-q:v", "4", str(salida)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, **flags_subproceso())
            if r.returncode == 0 and salida.exists():
                return c, "miniaturas/" + salida.name
            # segundo intento desde el principio (clips muy cortos); cmd[5] es la posición de -ss
            cmd[5] = "0"
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, **flags_subproceso())
            if r.returncode == 0 and salida.exists():
                return c, "miniaturas/" + salida.name
            LOG.warning("Sin miniatura %s: %s", c["nombre"], (r.stderr or "").strip()[:200])
        except Exception as e:
            LOG.warning("Sin miniatura %s: %s", c["nombre"], e)
        return c, None

    with ThreadPoolExecutor(max_workers=NUM_HILOS) as ex:
        futuros = [ex.submit(trabajo, i, c) for i, c in enumerate(con_video)]
        for fut in as_completed(futuros):
            if PARAR.is_set():
                ex.shutdown(wait=False, cancel_futures=True)
                raise Detenido()
            c, ruta = fut.result()
            c["miniatura"] = ruta
            hechos += 1
            fallos += 0 if ruta else 1
            if hechos % 25 == 0 or hechos == total:
                progreso("Miniaturas: %d/%d" % (hechos, total))
    LOG.info("Miniaturas: %d generadas, %d fallidas", total - fallos, fallos)


# ---------------------------------------------------------------------------
# Paso 6: resumen y avisos
# ---------------------------------------------------------------------------

def casos_de_video(mxf):
    """Cuántos ficheros de vídeo son verticales o girados, HDR (HLG, PQ), de gama amplia (BT.2020) o de velocidad variable."""
    from collections import Counter
    cuenta = Counter()
    for m in mxf:
        pv = next((p for p in m.get("pistas") or [] if p.get("tipo") == "video"), None)
        if not pv:
            continue
        if pv.get("rotacion") and int(pv["rotacion"]) % 180:
            cuenta["vertical (girado)"] += 1
        color = exportar_brutos.color_de(pv) if EXPORT_OK else None
        if color:
            cuenta["HDR " + color if color != "BT.2020" else "gama amplia BT.2020"] += 1
        a, b = (exportar_brutos.fps_num(pv.get(k)) if pv.get(k) and pv.get(k) != "0/0" else None for k in ("fps", "fps_medio"))
        if a and b and abs(a - b) / a > 0.01:
            cuenta["velocidad variable"] += 1
    return dict(cuenta)


# Avid nombra la media OMF como la MXF: <clip>V01.<id>.omf, <clip>A01.<id>.omf
RE_OMF = re.compile(r"^(.*?)[VA]\d{2}\.[^.]+\.omf$", re.IGNORECASE)


def marcar_offline_en_omf(cruce, ficheros):
    """ffmpeg no lee la media OMF (Avid antiguo): sus clips de bin salen como offline. Marca los que tienen media OMF en
    el disco (por el nombre del fichero, que empieza por el del clip) para que el informe lo diga clip a clip.
    Devuelve cuántos."""
    normal = lambda t: " ".join(str(t or "").lower().split())
    en_omf = {normal(m.group(1)) for f in ficheros if f["ext"] == ".omf" for m in [RE_OMF.match(f["nombre"])] if m}
    n = 0
    for p in cruce.get("por_proyecto", []):
        for o in p.get("offline_detalle", []):
            if normal(o["nombre"]) in en_omf:
                o["omf"] = True
                n += 1
    cruce["offline_en_omf"] = n
    return n


def construir_resumen(origen, ficheros, proyectos, bins, mxf, clips, cruce, ffmpeg_ok):
    bytes_total = sum(f["bytes"] for f in ficheros)
    bytes_media = sum(f["bytes"] for f in ficheros if f["ext"] in EXT_MEDIA)
    exts = Counter(f["ext"] or "(sin ext)" for f in ficheros)
    codecs = Counter((c["codec_video"], c["resolucion"], c["fps"]) for c in clips if c["codec_video"])
    tags_comentario = Counter(k for c in clips for k in c["comentarios"])
    avisos = []

    if not PYAVB_OK:
        avisos.append(("error", "pyavb no está instalado: no se han podido leer los bins."))
    if not ffmpeg_ok:
        avisos.append(("error", "ffmpeg/ffprobe no encontrados: no se han analizado los MXF ni generado miniaturas."))
    ilegibles = [b for b in bins if not b["ok"]]
    if ilegibles:
        avisos.append(("aviso", "%d bins no se han podido leer (ver bins.json). Candidatos a abrirlos en Avid." % len(ilegibles)))
    if NO_LEGIBLES:
        avisos.append(("aviso", "%d ficheros o carpetas no se han podido leer (sectores dañados, permisos, nombres o rutas imposibles): "
                                "lista al final del informe y en no_legibles del resumen. No entran en los brutos." % len(NO_LEGIBLES)))
    errores_mxf = [m for m in mxf if m["error"]]
    if errores_mxf:
        avisos.append(("aviso", "%d ficheros MXF dan error al leerse: posible corrupción o copia incompleta." % len(errores_mxf)))
    cuar = [m for m in mxf if m["en_cuarentena"]]
    if cuar:
        avisos.append(("aviso", "%d MXF en carpetas 'Quarantined Files' (%.2f GB): Avid los apartó al indexar; revisar antes de descartar."
                       % (len(cuar), gb(sum(m["bytes"] for m in cuar)))))
    creating = [m for m in mxf if m["en_creating"]]
    if creating:
        avisos.append(("aviso", "%d MXF en carpetas 'Creating': capturas o importaciones interrumpidas." % len(creating)))
    omf = sum(1 for f in ficheros if f["ext"] == ".omf")
    if omf:
        n = cruce.get("offline_en_omf") or 0
        avisos.append(("aviso", "%d ficheros OMF (media de Avid antigua): ffmpeg no la lee, así que no se pueden exportar con este "
                       "programa%s." % (omf, "; %d clips de bin tienen su media en OMF y salen como offline, marcados \"media en OMF\""
                                        % n if n else "")))
    if cruce["huerfanos"]:
        avisos.append(("aviso", "%d clips físicos no aparecen en ningún bin (huérfanos, %.2f GB). Pueden ser de bins borrados o de otro disco."
                       % (len(cruce["huerfanos"]), gb(sum(h["bytes"] for h in cruce["huerfanos"])))))
    offline = sum(p["clips_offline"] for p in cruce["por_proyecto"])
    if offline:
        vols = Counter()
        for p in cruce["por_proyecto"]:
            for o in p["offline_detalle"]:
                for v in o["volumenes"]:
                    vols[v] += 1
        donde = ("; según los bins estaban en: " + ", ".join("%s (%d)" % kv for kv in vols.most_common(6))) if vols else ""
        avisos.append(("aviso", "%d clips de bin no tienen media en este disco (offline)%s." % (offline, donde)))
    g = cruce.get("fecha_grabacion") or {}
    if g.get("clips"):
        avisos.append(("info", "Hora de grabación encontrada en %d de %d clips (%s); en esos manda para ordenar los brutos, en el resto la del volcado."
                       % (g["clips"], len(clips), ", ".join("%s: %d" % kv for kv in g["fuentes"].items()))))
    else:
        avisos.append(("info", "No se ha encontrado la hora de grabación (cámara) en ningún clip: los brutos se ordenan por la hora del volcado "
                       "(fecha del fichero). Columnas de usuario en los bins: %s." % (", ".join(list(g.get("columnas_vistas") or {})[:12]) or "ninguna")))
    if g.get("imposibles"):
        avisos.append(("aviso", "%d clips tienen una fecha de grabación imposible (%s): se ordenan por la fecha del volcado. "
                       "El shotlist lo dice en \"Aviso fecha\"." % (sum(g["imposibles"].values()), "; ".join("%s (%d)" % kv for kv in g["imposibles"].items()))))
    if g.get("desfasados"):
        avisos.append(("info", "%d clips tienen la hora de grabación a más de 12 h de su volcado: puede que el reloj de la cámara "
                       "estuviera mal puesto (zona horaria, día cambiado). Se ordenan por la de grabación, como el resto." % g["desfasados"]))
    if cruce.get("renders"):
        avisos.append(("info", "%d clips físicos son renders de efectos (títulos, fundidos). Se excluyen de los brutos." % cruce["renders"]))
    if cruce.get("compartidos"):
        avisos.append(("info", "%d clips aparecen en los bins de más de un proyecto. En los brutos cada uno va solo al primero (configurable)." % len(cruce["compartidos"])))
    mezcla = [p["proyecto"] for p in cruce["por_proyecto"] if p["mezcla_formatos"]]
    if mezcla:
        avisos.append(("info", "Proyectos con mezcla de formatos (habrá que convertir al unir el bruto): " + ", ".join(mezcla)))
    enl = cruce.get("enlazados") or {}
    if enl.get("encontrados"):
        avisos.append(("info", "%d clips con media enlazada (AMA) o importada encontrados fuera de Avid MediaFiles: se exportan como los demás."
                       % enl["encontrados"]))
    if enl.get("faltan"):
        if enl.get("de_mac") and enl["de_mac"] >= enl["faltan"] / 2:
            avisos.append(("aviso", "%d clips enlazados a ficheros de un disco de Mac (rutas como %s) que no están aquí. Windows no lee los "
                                    "discos de Mac sin un programa aparte: hay que leerlos en un Mac o copiarlos a un disco de Windows y "
                                    "añadirlos como carpeta de media." % (enl["faltan"], (enl.get("ejemplos_faltan") or ["?"])[0])))
        else:
            avisos.append(("aviso", "%d clips enlazados o importados cuyo fichero original no está en este disco (p. ej. %s). Si están en "
                                    "otro disco, añádelo como carpeta de media y vuelve a analizar." % (enl["faltan"], (enl.get("ejemplos_faltan") or ["?"])[0])))
    especiales = casos_de_video(mxf)
    if especiales:
        avisos.append(("info", "Vídeo que se convierte con cuidado: %s. Sale XDCAM normal (enderezado, en BT.709, con su duración real)."
                       % ", ".join("%s %d" % kv for kv in especiales.items())))
    sin_audio = sum(1 for c in clips if c["num_video"] and not c["num_audio"])
    if sin_audio:
        avisos.append(("info", "%d clips de vídeo sin pista de audio." % sin_audio))
    aprox = [p for p in cruce["por_proyecto"] if p.get("clips_aproximados") or p.get("clips_ambiguos")]
    if aprox:
        avisos.append(("aviso", "Cruce por nombre y duración en %d proyectos (%s): %d clips emparejados así y %d ambiguos que quedan sin emparejar. "
                       "El identificador no ha coincidido en esos proyectos; consultar al responsable de la herramienta."
                       % (len(aprox), ", ".join(p["proyecto"] for p in aprox), sum(p["clips_aproximados"] for p in aprox), sum(p["clips_ambiguos"] for p in aprox))))
    exactos = {k: v for k, v in cruce["modo_coincidencia"].items() if k in ("le", "be") or k.startswith("fuente_")}
    if clips and not exactos and bins and any(b["ok"] and b["clips"] for b in bins):
        avisos.append(("error", "Ningún clip de bin ha coincidido con ningún MXF. El cruce por identificador no funciona con estos ficheros; consultar al responsable de la herramienta."))
    if tags_comentario:
        avisos.append(("info", "Metadatos de usuario encontrados dentro de los MXF: " + ", ".join(sorted(tags_comentario))))
    origenes_tot = sum((Counter(p.get("origenes", {})) for p in cruce["por_proyecto"]), Counter())
    if origenes_tot:
        avisos.append(("info", "Origen del material según los bins: " + ", ".join("%s %d" % (o, n) for o, n in origenes_tot.most_common())
                       + ". Reglas en config_origen.json."))

    return {
        "version": VERSION,
        "build": BUILD,
        "fecha": ahora_txt(),
        "origen": str(origen),
        "ficheros": len(ficheros),
        "bytes_total": bytes_total,
        "gb_total": gb(bytes_total),
        "gb_media": gb(bytes_media),
        "proyectos": len([p for p in proyectos if p["ficheros_avp"]]),
        "bins": len(bins),
        "bins_ilegibles": len(ilegibles),
        "clips_en_bins": sum(1 for b in bins if b["ok"] for c in b["clips"] if not c.get("render")),
        "renders_en_bins": sum(1 for b in bins if b["ok"] for c in b["clips"] if c.get("render")),
        "clips_compartidos": len(cruce.get("compartidos", [])),
        "origenes": dict(sum((Counter(p.get("origenes", {})) for p in cruce["por_proyecto"]), Counter()).most_common()),
        "secuencias_en_bins": sum(1 for b in bins if b["ok"] for s in b["secuencias"] if not s.get("uso")),
        "mxf": len(mxf),
        "mxf_error": len(errores_mxf),
        "clips_fisicos": len(clips),
        "segundos_media": round(sum(c["duracion"] or 0 for c in clips), 1),
        "huerfanos": len(cruce["huerfanos"]),
        "offline": offline,
        "modo_coincidencia": cruce["modo_coincidencia"],
        "extensiones": dict(exts.most_common(30)),
        "formatos": [{"codec": k[0], "resolucion": k[1], "fps": k[2], "clips": v} for k, v in codecs.most_common()],
        "productos": dict(Counter(m.get("producto") for m in mxf if m.get("producto")).most_common(10)),
        "comentarios_mxf": dict(tags_comentario),
        "avisos": [{"nivel": n, "texto": t} for n, t in avisos],
        "no_legibles": list(NO_LEGIBLES),
    }


# ---------------------------------------------------------------------------
# Paso 7: informe HTML
# ---------------------------------------------------------------------------

def esc(t):
    return (str(t) if t is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


CSS = """
:root{--bg:#f5f6f8;--card:#fff;--ink:#1d2330;--muted:#6b7280;--line:#e3e6eb;--ok:#1a7f4b;--warn:#b7791f;--err:#b42318;--acc:#1f4e9c}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 system-ui,Segoe UI,Roboto,sans-serif;color:var(--ink);background:var(--bg)}
header{background:#101828;color:#fff;padding:28px 36px}header h1{margin:0 0 4px;font-size:24px;font-weight:600}header p{margin:0;color:#aab2c0}
main{max-width:1280px;margin:0 auto;padding:24px 36px 60px}h2{font-size:18px;margin:34px 0 12px;border-bottom:1px solid var(--line);padding-bottom:6px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}.kpi{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px 16px}
.kpi b{display:block;font-size:26px;font-weight:600}.kpi span{color:var(--muted);font-size:13px}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:8px;overflow:hidden;font-size:14px}
th,td{padding:8px 10px;text-align:left;border-bottom:1px solid var(--line);vertical-align:top}th{background:#eef1f5;font-weight:600}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.aviso{padding:10px 14px;border-radius:6px;margin:6px 0;border-left:4px solid}.error{background:#fef3f2;border-color:var(--err)}.aviso.aviso{background:#fffaeb;border-color:var(--warn)}.info{background:#eff6ff;border-color:var(--acc)}
.tag{display:inline-block;background:#eef1f5;border-radius:4px;padding:1px 7px;font-size:12px;margin:1px 2px 1px 0}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:10px}.clip{background:var(--card);border:1px solid var(--line);border-radius:6px;overflow:hidden}
.clip img{width:100%;aspect-ratio:16/9;object-fit:cover;display:block;background:#222}.clip .sin{aspect-ratio:16/9;background:#2a2f3a;color:#9aa3b2;display:flex;align-items:center;justify-content:center;font-size:12px}
.clip div.t{padding:6px 8px;font-size:12px}.clip b{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.clip span{color:var(--muted)}
details{margin:8px 0}summary{cursor:pointer;font-weight:600;padding:8px 0}.muted{color:var(--muted)}footer{color:var(--muted);font-size:12px;margin-top:40px}
"""


def tarjeta_clip(c):
    if c.get("miniatura"):
        img = "<img loading='lazy' src='%s' alt=''>" % esc(c["miniatura"])
    elif not c["num_video"]:
        img = "<div class='sin'>solo audio</div>"
    else:
        img = "<div class='sin'>sin miniatura</div>"
    extra = " &middot; <span title='%s'>en %d proyectos</span>" % (esc(", ".join(c["proyectos"])), len(c["proyectos"])) if len(c.get("proyectos", [])) > 1 else ""
    if c.get("coincidencia") == "aproximada":
        extra += " &middot; <span class='tag' style='background:#fffaeb' title='Emparejado con el bin por nombre y duración, no por identificador'>cruce aproximado</span>"
    if c["num_video"] and not c["num_audio"]:
        extra += " &middot; <span class='tag' style='background:#fef3f2' title='El clip no tiene ninguna pista de sonido'>SIN AUDIO</span>"
    return ("<div class='clip'>%s<div class='t'><b title='%s'>%s</b><span>%s &middot; %s &middot; %dV/%dA%s</span></div></div>"
            % (img, esc(c["nombre"]), esc(c["nombre"]), fmt_duracion(c["duracion"]), esc(c["timecode"] or "sin TC"), c["num_video"], c["num_audio"], extra))


def informe_html(resumen, proyectos, bins, clips, cruce, destino):
    r = resumen
    h = []
    h.append("<!doctype html><html lang='es'><head><meta charset='utf-8'><title>Diagnóstico disco Avid</title><style>%s</style></head><body>" % CSS)
    h.append("<header><h1>Diagnóstico del disco de edición Avid</h1><p>%s &middot; analizado el %s &middot; versión %s (%s)</p></header><main>"
             % (esc(r["origen"]), esc(r["fecha"]), VERSION, esc(BUILD)))

    h.append("<div class='kpis'>")
    for v, k in [(r["proyectos"], "proyectos"), (r["clips_fisicos"], "clips con media"), (fmt_duracion(r["segundos_media"]), "duración total"),
                 ("%.1f GB" % r["gb_media"], "de media"), (r["secuencias_en_bins"], "secuencias (piezas)"), (r["mxf"], "ficheros MXF"),
                 (r["huerfanos"], "clips huérfanos"), (r["offline"], "clips offline")]:
        h.append("<div class='kpi'><b>%s</b><span>%s</span></div>" % (esc(v), esc(k)))
    h.append("</div>")
    if r.get("triaje") is not None and EXPORT_OK:
        h.append("<p><a href='proyectos.html'><b>Qué proyectos restaurar</b></a>: %s.</p>"
                 % esc(", ".join("%d %s" % (r["triaje"].get(v, 0), CUENTA_TRIAJE[v]) for v in CUENTA_TRIAJE)))

    h.append("<h2>Avisos</h2>")
    if not r["avisos"]:
        h.append("<div class='aviso info'>Sin incidencias destacables.</div>")
    for a in r["avisos"]:
        h.append("<div class='aviso %s'>%s</div>" % (a["nivel"], esc(a["texto"])))

    no_leidos = r.get("no_legibles") or []
    if no_leidos:
        h.append("<p class='muted'>%d ficheros o carpetas no se han podido leer: ver <a href='#no_legibles'>la lista</a>.</p>" % len(no_leidos))
    h.append("<h2>Proyectos</h2><table><tr><th>Proyecto</th><th class='n'>Bins</th><th class='n'>Clips en bin</th><th class='n'>Con media</th><th class='n'>Offline</th><th class='n'>Compartidos</th><th class='n'>Secuencias</th><th class='n'>Duración</th><th class='n'>GB</th><th>Formatos</th></tr>")
    for p in cruce["por_proyecto"]:
        fm = " ".join("<span class='tag'>%s %s %s (%d)</span>" % (esc(f["codec"]), esc(f["resolucion"]), esc(f["fps"]), f["clips"]) for f in p["formatos"])
        extra = " <span class='tag' style='background:#fef3f2'>%d bins ilegibles</span>" % p["bins_ilegibles"] if p["bins_ilegibles"] else ""
        if p.get("clips_aproximados") or p.get("clips_ambiguos"):
            extra += " <span class='tag' style='background:#fffaeb'>%d por nombre y duración, %d ambiguos</span>" % (p["clips_aproximados"], p["clips_ambiguos"])
        h.append("<tr><td>%s%s</td><td class='n'>%d</td><td class='n'>%d</td><td class='n'>%d</td><td class='n'>%d</td><td class='n'>%d</td><td class='n'>%d</td><td class='n'>%s</td><td class='n'>%.2f</td><td>%s</td></tr>"
                 % (esc(p["proyecto"]), extra, p["bins"], p["clips_en_bin"], p["clips_fisicos"], p["clips_offline"], p["clips_compartidos"], p["secuencias"], fmt_duracion(p["segundos"]), gb(p["bytes"]), fm))
    h.append("</table>")

    h.append("<h2>Formatos de vídeo en el disco</h2><table><tr><th>Códec</th><th>Resolución</th><th>fps</th><th class='n'>Clips</th></tr>")
    for f in r["formatos"]:
        h.append("<tr><td>%s</td><td>%s</td><td>%s</td><td class='n'>%d</td></tr>" % (esc(f["codec"]), esc(f["resolucion"]), esc(f["fps"]), f["clips"]))
    h.append("</table>")
    if r["productos"]:
        h.append("<p class='muted'>Escrito por: %s</p>" % esc("; ".join("%s (%d)" % kv for kv in r["productos"].items())))

    h.append("<h2>Contenido por proyecto</h2>")
    por_proy = defaultdict(list)
    for c in clips:
        for p in c["proyectos"]:
            por_proy[p].append(c)
    for p in cruce["por_proyecto"]:
        cs = sorted((c for c in por_proy.get(p["proyecto"], []) if not c.get("render")), key=lambda c: c["nombre"])
        h.append("<details><summary>%s &middot; %d clips &middot; %s</summary>" % (esc(p["proyecto"]), len(cs), fmt_duracion(p["segundos"])))
        bs = [b for b in bins if b["proyecto"] == p["proyecto"]]
        h.append("<table><tr><th>Bin</th><th class='n'>Clips</th><th class='n'>Renders</th><th class='n'>Secuencias</th><th>Estado</th></tr>")
        for b in bs:
            estado = "OK" if b["ok"] else "ERROR: " + esc(b["error"])
            if b["papelera"]:
                estado += " (papelera)"
            nr = sum(1 for c in b["clips"] if c.get("render"))
            h.append("<tr><td>%s</td><td class='n'>%d</td><td class='n'>%d</td><td class='n'>%d</td><td>%s</td></tr>" % (esc(b["nombre"]), len(b["clips"]) - nr, nr, len(b["secuencias"]), estado))
        h.append("</table>")
        secs = [s for b in bs if b["ok"] for s in b["secuencias"] if not s.get("uso")]  # sin los contenedores de efectos
        if secs:
            h.append("<p><b>Secuencias:</b> " + " ".join("<span class='tag'>%s (%s)</span>" % (esc(s["nombre"]), fmt_duracion(s["segundos"])) for s in secs[:60]) + "</p>")
        if p.get("origenes"):
            h.append("<p class='muted'><b>Origen del material (según los bins):</b> %s</p>"
                     % " ".join("<span class='tag'>%s (%d)</span>" % (esc(o), n) for o, n in p["origenes"].items()))
        if p.get("volumenes"):
            h.append("<p class='muted'><b>Discos donde los bins vieron la media:</b> %s</p>"
                     % " ".join("<span class='tag'>%s (%d clips)</span>" % (esc(v), n) for v, n in p["volumenes"].items()))
        if p["offline_detalle"]:
            od = p["offline_detalle"]
            h.append("<details><summary>Offline: %d clips sin media en este disco</summary><table><tr><th>Clip</th><th>Bin</th><th class='n'>Duración</th><th>Origen</th><th>Último disco conocido</th><th>Fichero importado</th></tr>" % p["clips_offline"])
            for o in od[:200]:
                fo = o.get("fichero_origen") or ""
                h.append("<tr><td>%s</td><td>%s</td><td class='n'>%s</td><td>%s</td><td>%s</td><td title='%s'>%s</td></tr>"
                         % (esc(o["nombre"]) + (" <span class='tag'>media en OMF</span>" if o.get("omf") else ""), esc(o["bin"]), fmt_duracion(o["segundos"]), esc(o.get("origen") or ""), esc(", ".join(o["volumenes"]) or "—"), esc(fo), esc(fo.replace("\\", "/").rsplit("/", 1)[-1])))
            if p["clips_offline"] > len(od):
                h.append("<tr><td colspan='6' class='muted'>… y %d más (ver cruce.json)</td></tr>" % (p["clips_offline"] - len(od)))
            h.append("</table></details>")
        h.append("<div class='grid'>")
        for c in cs:
            if c["num_video"]:  # lo que solo tiene sonido no se enseña (30/10/2026)
                h.append(tarjeta_clip(c))
        h.append("</div></details>")

    if cruce["huerfanos"]:
        hs = [c for c in clips if not c["proyectos"] and c["num_video"]]
        h.append("<details><summary>Clips huérfanos (sin bin) &middot; %d</summary><div class='grid'>" % len(hs))
        for c in sorted(hs, key=lambda c: c["nombre"]):
            h.append(tarjeta_clip(c))
        h.append("</div></details>")

    if resumen.get("brutos") is not None:
        h.append("<h2>Brutos exportados</h2><p class='muted'>Carpeta: %s</p>" % esc(resumen.get("brutos_carpeta")))
        h.append("<table><tr><th>Bruto</th><th>Contenido</th><th>Fichero</th><th class='n'>Clips</th><th class='n'>Incluidos</th><th class='n'>Fallidos</th><th>Modo</th><th class='n'>Audio</th><th class='n'>Duración</th><th class='n'>GB</th><th>Formato</th><th>Estado</th></tr>")
        for b in resumen["brutos"]:
            color = "" if b["estado"].startswith("OK") else " style='background:#fef3f2'"
            h.append("<tr%s><td>%s</td><td>%s</td><td>%s</td><td class='n'>%d</td><td class='n'>%d</td><td class='n'>%d</td><td>%s</td><td class='n'>%d</td><td class='n'>%s</td><td class='n'>%.2f</td><td>%s</td><td>%s</td></tr>"
                     % (color, esc(b["proyecto"]), esc(b.get("contenido") or ""), esc(b["fichero"] or "—"), b["clips"], b["incluidos"], b["fallidos"],
                        esc(b["modo"] + (" (no se pudo copiar)" if b.get("reintento") else "")), b["pistas_audio"],
                        fmt_duracion(b["segundos"]), gb(b["bytes"]),
                        {True: "conforme", False: "<b style='color:#b42318'>NO CONFORME</b>"}.get(b.get("conforme"), "—"),
                        esc(b["estado"] + (" · de una ejecución anterior" if b.get("reanudado") else ""))))
        h.append("</table><p class='muted'>Por defecto, un bruto por proyecto y mes (PROYECTO MES DE AÑO), con los clips en orden cronológico "
                 "(fecha de grabación o, si no consta, del fichero de media) y de hasta 2 horas, o como se dejó en la pantalla de montaje; "
                 "las piezas renderizadas van aparte. Todo sale en XDCAM HD422 50 1080i50 16:9. "
                 "No se incluyen los ficheros importados (agencias, internet, móvil) ni los renders de efectos (fundidos, rótulos, "
                 "picture-in-picture). Junto a cada bruto: shotlist Excel con el timecode de cada clip, hoja de contactos HTML, ficha técnica "
                 "(Formato: comprobado sobre el fichero exportado) y MD5.</p>")

    if no_leidos:
        h.append("<h2 id='no_legibles'>Ficheros que no se han podido leer</h2><p class='muted'>Puede ser un sector dañado del disco, "
                 "un permiso o un nombre o ruta que Windows no admite. Si son muchos y seguidos, el disco puede estar fallando: "
                 "conviene copiarlo cuanto antes.</p><table><tr><th>Fichero o carpeta</th><th>Al</th><th>Error</th></tr>")
        for x in no_leidos[:1000]:
            h.append("<tr><td>%s</td><td>%s</td><td>%s</td></tr>" % (esc(x["ruta"]), esc(x["fase"]), esc(x["error"])))
        h.append("</table>")
        if len(no_leidos) > 1000:
            h.append("<p class='muted'>... y %d más (todos en resumen.json).</p>" % (len(no_leidos) - 1000))
    h.append("<footer>Generado por diagnostico_avid.py v%s, %s. No se ha modificado nada en el disco de origen.</footer></main></body></html>" % (VERSION, esc(BUILD)))
    (destino / "informe.html").write_text("\n".join(h), encoding="utf-8")


OTROS_TRIAJE = {"agencia": ("de agencia", "de agencia"), "importado": ("importado", "importados"), "dudoso": ("dudoso", "dudosos"),
                "sin vídeo": ("sin vídeo", "sin vídeo")}
CUENTA_TRIAJE = {"restaurar": "para restaurar", "poco": "con poco material", "revisar": "para revisar (vídeos sin pistas de cámara)",
                 "sin": "sin material de cámara"}


def escribir_triaje(triaje, resumen, destino, cfg, solo=None):
    """Qué proyectos restaurar (exportar_brutos.triaje_proyectos): proyectos.html con una captura por clip de cámara,
    proyectos.csv para Excel y triaje.json para la ventana (el selector de proyectos). solo: los proyectos que salen en
    proyectos.html y proyectos.csv (los analizados ahora); triaje.json lleva todos, para el selector. Devuelve
    {veredicto: n} de los que salen."""
    otros = lambda t: ", ".join("%d %s" % (n, OTROS_TRIAJE.get(k, (k, k))[n != 1]) for k, n in sorted(t["otros"].items()))
    todos, triaje = triaje, [t for t in triaje if solo is None or t["proyecto"] in solo]
    cuenta = Counter(t["veredicto"] for t in triaje)
    guardar_json(destino, "triaje.json", [{"proyecto": t["proyecto"], "veredicto": t["veredicto"], "clips": len(t["camara"]),
                                           "sin_audio": len(t.get("sin_audio") or []), "dudosos": len(t.get("dudosos") or []),
                                           "segundos": round(t["segundos"], 1), "mas_largo": round(t["mas_largo"], 1),
                                           "otros": dict(t["otros"])} for t in todos])
    with open(destino / "proyectos.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["Proyecto", "Propuesta", "Clips de cámara", "Duración", "El más largo", "Sin audio", "Otros clips"])
        for t in triaje:
            w.writerow([t["proyecto"], exportar_brutos.TRIAJE[t["veredicto"]], len(t["camara"]), fmt_duracion(t["segundos"]),
                        fmt_duracion(t["mas_largo"]) if t["camara"] else "", len(t.get("sin_audio") or []) or "", otros(t)])
    color = {"restaurar": "#e7f6ec", "poco": "#fffaeb", "revisar": "#fdebd3", "sin": "#eef1f5"}
    marca = lambda v: "<span class='tag' style='background:%s'>%s</span>" % (color[v], esc(exportar_brutos.TRIAJE[v]))
    h = ["<!doctype html><html lang='es'><head><meta charset='utf-8'><title>Qué proyectos restaurar</title><style>%s</style></head><body>" % CSS,
         "<header><h1>Qué proyectos restaurar</h1><p>%s &middot; analizado el %s</p></header><main>" % (esc(resumen["origen"]), esc(resumen["fecha"])),
         "<div class='kpis'>"]
    for v in exportar_brutos.TRIAJE:
        h.append("<div class='kpi'><b>%d</b><span>%s</span></div>" % (cuenta.get(v, 0), esc(exportar_brutos.TRIAJE[v])))
    h.append("</div><p class='muted'>Clips de cámara: los de tarjeta P2 y los de otras cámaras que reconoce el programa. No cuentan las "
             "agencias, lo importado de fuera, lo dudoso ni los efectos hechos en Avid. Poco material: hasta %d clips de cámara y menos de "
             "%d min en total (triaje_max_clips y triaje_max_minutos en config_brutos.json). Revisar: hay vídeos (MP4, MOV…) sin nombre "
             "ni datos de cámara que pueden ser el material; si lo son, en Montaje &rarr; Origen del material elige &laquo;Entra&raquo; "
             "y pasan a los brutos. Es una propuesta: decide mirando las "
             "capturas. En el programa, 1 &middot; Disco &rarr; Elegir proyectos deja marcar solo los que se restauran.</p>"
             % (int(cfg.get("triaje_max_clips", 2)), int(cfg.get("triaje_max_minutos", 2))))
    h.append("<table><tr><th>Proyecto</th><th>Propuesta</th><th class='n'>Clips de cámara</th><th class='n'>Duración</th>"
             "<th class='n'>El más largo</th><th class='n'>Sin audio</th><th>Otros clips</th></tr>")
    for i, t in enumerate(triaje):
        sin = len(t.get("sin_audio") or [])
        h.append("<tr><td><a href='#p%d'>%s</a></td><td>%s</td><td class='n'>%d</td><td class='n'>%s</td><td class='n'>%s</td>"
                 "<td class='n'>%s</td><td>%s</td></tr>"
                 % (i, esc(t["proyecto"]), marca(t["veredicto"]), len(t["camara"]), fmt_duracion(t["segundos"]),
                    fmt_duracion(t["mas_largo"]) if t["camara"] else "",
                    "<span class='tag' style='background:#fef3f2'>%d</span>" % sin if sin else "", esc(otros(t))))
    h.append("</table>")
    for i, t in enumerate(triaje):
        h.append("<h2 id='p%d'>%s %s</h2>" % (i, esc(t["proyecto"]), marca(t["veredicto"])))
        if t.get("dudosos"):  # MP4/MOV sin pistas: se enseñan para decidir (Origen del material → Entra)
            seg = sum(c.get("duracion") or 0 for c in t["dudosos"])
            h.append("<details%s><summary>%d vídeo%s sin pistas de cámara &middot; %s &middot; <span class='muted'>si son material: "
                     "Montaje &rarr; Origen del material &rarr; Entra</span></summary><div class='grid'>"
                     % (" open" if t["veredicto"] == "revisar" and len(t["dudosos"]) <= 24 else "", len(t["dudosos"]),
                        "s" if len(t["dudosos"]) != 1 else "", fmt_duracion(seg)))
            h.extend(tarjeta_clip(c) for c in t["dudosos"])
            h.append("</div></details>")
        if not t["camara"]:
            h.append("<p class='muted'>Ningún clip de cámara%s.</p>" % (": " + esc(otros(t)) if t["otros"] else ""))
            continue
        h.append("<details%s><summary>%d clip%s de cámara &middot; %s%s%s</summary><div class='grid'>"
                 % (" open" if len(t["camara"]) <= 24 else "", len(t["camara"]), "s" if len(t["camara"]) != 1 else "", fmt_duracion(t["segundos"]),
                    " &middot; <span style='color:var(--err)'>%d sin audio</span>" % len(t["sin_audio"]) if t.get("sin_audio") else "",
                    " &middot; también " + esc(otros(t)) if t["otros"] else ""))
        h.extend(tarjeta_clip(c) for c in t["camara"])
        h.append("</div></details>")
    h.append("<footer>Generado por diagnostico_avid.py v%s, %s. No se ha modificado nada en el disco de origen.</footer></main></body></html>" % (VERSION, esc(BUILD)))
    (destino / "proyectos.html").write_text("\n".join(h), encoding="utf-8")
    LOG.info("Qué proyectos restaurar: %s", ", ".join("%d %s" % (cuenta.get(v, 0), CUENTA_TRIAJE[v]) for v in CUENTA_TRIAJE))
    return dict(cuenta)


# ---------------------------------------------------------------------------
# Orquestación
# ---------------------------------------------------------------------------

def evitar_suspension(activar):
    """En Windows, impide que el PC se suspenda mientras dura el análisis o la exportación."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if activar else 0))
    except Exception as e:
        LOG.warning("No se ha podido %s la suspensión del PC: %s", "impedir" if activar else "restaurar", e)


def guardar_json(destino, nombre, datos):
    with open(destino / nombre, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=1, default=str)


def ejecutar(origen, destino_base, progreso=print, hacer_miniaturas=True, max_miniaturas=0, abrir=True, brutos=None,
             zip_miniaturas=True, proyectos_brutos=None, carpetas_media=(), solo_proyectos=None, usar_cache=True, capturas_camara=True,
             acumular=True, buscar_en_todo_el_disco=False):
    """proyectos_brutos: nombres de los proyectos de los que hacer brutos (None = todos; "SIN_PROYECTO" = clips sin bin);
    las miniaturas, solo de sus clips.
    solo_proyectos: analizar solo estos proyectos (None = el disco entero): se leen solo sus bins y, de los MXF, solo los
    suyos (se buscan por el nombre y se reconocen por la cabecera, sin ffprobe: mxf_de_proyectos).
    buscar_en_todo_el_disco: con solo_proyectos, si falta media de sus bins, mirar también la cabecera de los MXF de todo el
    disco (lento: para media que Avid guardó con otros nombres y en otras carpetas). Con SIN_PROYECTO, o sin pyavb, se analiza el disco entero: para
    saber qué clips no están en ningún bin hay que mirarlos todos.
    usar_cache: lo ya leído con ffprobe en un análisis anterior del mismo disco no se repite (CacheMXF).
    capturas_camara: sin hacer_miniaturas, una captura de cada clip de cámara para proyectos.html (qué proyectos restaurar).
    acumular: con solo_proyectos, el análisis lleva también los proyectos de análisis anteriores de este disco en
    destino_base que no se vuelven a analizar (sumar_analisis_anteriores)."""
    origen = Path(origen)
    if not origen.exists():
        raise FileNotFoundError("No existe la carpeta de origen: %s" % origen)
    etiqueta = nombre_seguro(origen.name or origen.drive.rstrip(":\\/") or "disco", 30)
    destino = Path(destino_base) / ("Diagnostico_%s_%s" % (etiqueta, dt.datetime.now().strftime("%Y%m%d_%H%M")))
    destino.mkdir(parents=True, exist_ok=True)
    if destino.resolve().is_relative_to(origen.resolve()):
        raise ValueError("El destino no puede estar dentro del disco de origen (este programa no escribe en él).")
    if brutos:
        brutos = Path(brutos)
        if brutos.resolve().is_relative_to(origen.resolve()):
            raise ValueError("La carpeta de brutos no puede estar dentro del disco de origen.")
        if not EXPORT_OK:
            raise RuntimeError("Falta el módulo exportar_brutos.py junto al programa.")

    fh = logging.FileHandler(destino / "diagnostico.log", encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.addHandler(fh)
    LOG.setLevel(logging.INFO)
    evitar_suspension(True)
    fase = ["el inicio"]
    progreso_ventana = progreso

    def progreso(m):  # recuerda en qué paso va (1/6…6/6) para decirlo si algo falla
        if re.match(r"\d/6 ", str(m)):
            fase[0] = str(m).rstrip(".")
        progreso_ventana(m)
    try:
        LOG.info("Diagnóstico v%s (%s). Origen=%s Destino=%s Python=%s pyavb=%s", VERSION, BUILD, origen, destino, sys.version.split()[0], PYAVB_OK)

        ffmpeg, ffprobe = localizar_ffmpeg()
        ffmpeg_ok = bool(ffmpeg)
        LOG.info("ffmpeg=%s ffprobe=%s", ffmpeg, ffprobe)
        progreso("Inicio. Destino: %s" % destino)

        solo = set(solo_proyectos) if solo_proyectos is not None else None
        if solo and "SIN_PROYECTO" in solo:
            progreso("Has elegido SIN_PROYECTO (clips que no están en ningún bin): para encontrarlos se analiza el disco entero.")
            solo = None
        elif solo and not PYAVB_OK:
            progreso("Sin pyavb no se pueden leer los bins: se analiza el disco entero.")
            solo = None

        progreso("1/6 Inventariando el disco...")
        NO_LEGIBLES.clear()
        ficheros = inventariar(origen, progreso)
        comprobar_origen(origen, analizando=True)
        for extra in carpetas_media or ():  # media repartida en otros discos o carpetas (solo lectura)
            if not Path(extra).exists():
                raise FileNotFoundError("No existe la carpeta de media: %s" % extra)
            progreso("1/6 Inventariando la carpeta de media %s..." % extra)
            ficheros += inventariar(extra, progreso, absoluta=True)
        escribir_inventario_csv(ficheros, destino)
        cfg_disco = exportar_brutos.cargar_config(carpeta_base() / "config_brutos.json") if EXPORT_OK else {}
        if EXPORT_OK and ffmpeg_ok and carpetas_video_ok() and \
                carpetas_video.es_disco_de_videos(ficheros, cfg_disco.get("tipo_de_disco", "auto")):
            return analizar_carpetas(origen, destino, destino_base, etiqueta, ficheros, ffmpeg, ffprobe, progreso, solo, brutos,
                                     abrir, usar_cache, cfg_disco)
        cache = CacheMXF(Path(destino_base) / "cache_analisis" / ("%s.json" % nombre_cache(origen, etiqueta))) if usar_cache else None
        if cache is not None:
            cache.quedarse(ficheros)

        progreso("2/6 Detectando proyectos y leyendo bins...")
        raices = [str(Path(x)) for x in carpetas_media or ()]
        proyectos = detectar_proyectos(ficheros, raices)
        carpetas, videos_sueltos = carpetas_sin_avid(ficheros, proyectos, raices)
        if carpetas:
            progreso("2/6 %d carpetas sin proyecto de Avid también son proyectos (%d vídeos sueltos)" % (len(carpetas), len(videos_sueltos)))
        proyectos += carpetas
        if solo:
            del_disco = len(proyectos)
            proyectos = [p for p in proyectos if p["nombre"] in solo]
            videos_sueltos = {r: n for r, n in videos_sueltos.items() if n in solo}
            if not proyectos:
                raise ValueError("No hay en el disco ningún proyecto con esos nombres: %s" % "; ".join(sorted(solo)))
            progreso("2/6 Solo %d de %d proyectos: %s" % (len(proyectos), del_disco, "; ".join(p["nombre"] for p in proyectos)))
        bins = leer_bins(proyectos, origen, progreso)
        comprobar_origen(origen, analizando=True)
        guardar_json(destino, "proyectos.json", proyectos)
        guardar_json(destino, "bins.json", bins)

        progreso("3/6 Analizando ficheros MXF...")
        busqueda = {}
        objetivo, mxf_disco = (mxf_de_proyectos(ficheros, origen, bins, progreso, buscar_en_todo_el_disco, cache, busqueda)
                               if solo and ffmpeg_ok else (None, sum(1 for f in ficheros if f["ext"] == ".mxf")))
        mxf = analizar_mxf(ficheros, origen, ffprobe, progreso, objetivo=objetivo, cache=cache) if ffmpeg_ok else []
        enlazados, enlaces, faltan = buscar_enlazados(bins, ficheros, mxf) if ffmpeg_ok else ([], {}, [])
        # Una carpeta sin proyecto de Avid cuyos vídeos enlazan los bins de otro proyecto (media AMA) es media de ese
        # proyecto, no un proyecto aparte
        de_bins = set(enlaces.values())
        media_de_otros = {n for n in set(videos_sueltos.values())
                          if all(r in de_bins for r, x in videos_sueltos.items() if x == n)}
        if media_de_otros:
            proyectos = [p for p in proyectos if p["nombre"] not in media_de_otros]
            videos_sueltos = {r: n for r, n in videos_sueltos.items() if n not in media_de_otros}
            guardar_json(destino, "proyectos.json", proyectos)
            LOG.info("Carpetas que son media enlazada de otros proyectos (no son proyectos): %s", "; ".join(sorted(media_de_otros)))
        if ffmpeg_ok and videos_sueltos:  # los vídeos de las carpetas sin proyecto de Avid, como la media enlazada
            ya = {m["ruta"] for m in mxf} | {f["ruta"] for f in enlazados}
            enlazados += [f for f in ficheros if f["ruta"] in videos_sueltos and f["ruta"] not in ya]
        if enlazados:
            progreso("3/6 Media enlazada (AMA) o importada sin MXF de Avid: %d ficheros en el disco..." % len(enlazados))
            mxf = sorted(mxf + analizar_mxf(ficheros, origen, ffprobe, progreso, objetivo=enlazados, enlazado=True, cache=cache),
                         key=lambda r: r["ruta"])
        comprobar_origen(origen, analizando=True)  # si no, los MXF sin leer parecerían dañados
        guardar_json(destino, "mxf.json", mxf)

        progreso("4/6 Reconstruyendo clips y cruzando con los bins...")
        clips = agrupar_clips(mxf)
        asignar_sueltos(clips, videos_sueltos, enlaces, origen)
        # Una carpeta que se queda sin clips propios porque todos los enlaza un bin (una tarjeta P2: el bin apunta al .MXF
        # de vídeo y no a los de sonido, así que la comprobación de antes no la ve) también es media de ese proyecto
        con_clips = {p for c in clips if c.get("sin_avid") for p in c.get("proyectos") or ()}
        enlazadas = {videos_sueltos[r] for c in clips if any(x in de_bins for x in c["ficheros"])
                     for r in c["ficheros"] if r in videos_sueltos}
        vacias = enlazadas - con_clips - media_de_otros
        if vacias:
            media_de_otros |= vacias
            proyectos = [p for p in proyectos if p["nombre"] not in vacias]
            guardar_json(destino, "proyectos.json", proyectos)
            LOG.info("Carpetas que son media enlazada de otros proyectos (no son proyectos): %s", "; ".join(sorted(vacias)))
        cruce = cruzar(proyectos, bins, clips, mxf, enlaces)
        cruce["enlazados"] = {"encontrados": len(enlaces), "faltan": len(faltan), "ejemplos_faltan": faltan[:50],
                              "de_mac": sum(1 for x in faltan if es_ruta_de_mac(x)), "carpetas_media": [str(x) for x in carpetas_media or ()]}
        sumados, cambiados = {}, []
        if solo:  # los MXF que entraron solo por el nombre y no son de estos proyectos son de otros: fuera
            clips = [c for c in clips if c["proyectos"] or c.get("proyectos_render")]
            cruce["huerfanos"] = []
            if acumular:  # y los proyectos de análisis anteriores de este disco, para no repetirlos
                sumados, cambiados = sumar_analisis_anteriores(destino_base, origen, destino, ficheros, proyectos, bins, mxf, clips, cruce)
                if sumados:
                    progreso("4/6 Se suman %d proyectos ya analizados antes (no se vuelven a leer): %s"
                             % (len(sumados), "; ".join(sorted(sumados))))
                    guardar_json(destino, "proyectos.json", proyectos)
                    guardar_json(destino, "bins.json", bins)
                    guardar_json(destino, "mxf.json", mxf)
                if cambiados:
                    progreso("4/6 Han cambiado en el disco desde su análisis (hay que volver a analizarlos): %s" % "; ".join(cambiados))

        import lecturas
        # lo leído para los trozos repetidos en análisis anteriores de este disco no se vuelve a leer
        ahora = ({p["nombre"] for p in proyectos} - set(sumados)) if sumados else None  # los sumados ya traen sus repetidos
        previas = lecturas.de_analisis_anteriores(d for d, _ in analisis_del_disco(destino_base, origen) if d != destino) if acumular else {}
        lecturas.empezar(previas)
        if EXPORT_OK and ffmpeg_ok:
            progreso("4/6 Buscando trozos repetidos (mismo material copiado en otro clip)%s..."
                     % (" solo en los %d proyectos de ahora; los %d sumados ya los tienen" % (len(ahora), len(sumados))
                        if ahora else ""))
        # solo los clips de los proyectos de ahora: los sumados ya traen sus trozos repetidos de su análisis
        repetidos = marcar_duplicados(clips, origen, ffmpeg, mxf, progreso, solo=ahora) if EXPORT_OK and ffmpeg_ok else []
        if previas:
            LOG.info("Trozos repetidos: %d lecturas reutilizadas de análisis anteriores, %d nuevas",
                     lecturas.ACTIVAS.reutilizadas, lecturas.ACTIVAS.leidas)
        lecturas.ACTIVAS.guardar(destino)  # para repetir estas decisiones sin el disco (tests/casos_reales.py)
        cfg_origen = exportar_brutos.cargar_config(carpeta_base() / "config_brutos.json") if EXPORT_OK else None
        if hacer_miniaturas and ffmpeg_ok:
            progreso("5/6 Generando miniaturas...")
            elegidos = clips if proyectos_brutos is None or not EXPORT_OK else [c for c in clips if exportar_brutos.de_proyectos(c, proyectos_brutos)]
            miniaturas([c for c in elegidos if not c.get("miniatura")], origen, ffmpeg, destino, progreso, max_miniaturas)
        elif capturas_camara and ffmpeg_ok and EXPORT_OK:  # para decidir qué proyectos restaurar: solo lo de cámara
            de_camara = [c for c in clips if not c.get("render") and not c.get("miniatura")  # las sumadas ya la traen
                         and exportar_brutos.clasificar(c, cfg_origen)[0] in ("propio", "dudoso")]  # lo dudoso, para revisarlo
            progreso("5/6 Una captura de cada clip de cámara o dudoso (%d) para decidir qué proyectos restaurar..." % len(de_camara))
            miniaturas(de_camara, origen, ffmpeg, destino, progreso, max_miniaturas)
        else:
            progreso("5/6 Miniaturas omitidas.")
        guardar_json(destino, "clips.json", clips)
        marcar_offline_en_omf(cruce, ficheros)
        guardar_json(destino, "cruce.json", cruce)

        resultados_brutos = None
        detenido = False
        perdido = None
        if brutos:
            if not ffmpeg_ok:
                progreso("Brutos: omitidos, no hay ffmpeg.")
            else:
                progreso("Brutos: exportando %s en %s" % ("un MXF por proyecto" if proyectos_brutos is None else
                                                          "los %d proyectos elegidos" % len(proyectos_brutos), brutos))
                cfg = exportar_brutos.cargar_config(carpeta_base() / "config_brutos.json")
                try:
                    resultados_brutos = exportar_brutos.exportar_todo(clips, cruce, mxf, origen, brutos, ffmpeg, ffprobe, progreso, cfg,
                                                                      miniaturas_dir=destino / "miniaturas" if hacer_miniaturas else None,
                                                                      proyectos=proyectos_brutos)
                except OrigenPerdido as e:  # el análisis está completo: se escribe el informe y luego se avisa
                    perdido, resultados_brutos = e, []
                detenido = PARAR.is_set() or perdido is not None  # el informe lleva los brutos terminados

        progreso("6/6 Escribiendo resumen e informe...")
        resumen = construir_resumen(origen, ficheros, proyectos, bins, mxf, clips, cruce, ffmpeg_ok)
        # El informe es de los proyectos analizados ahora; los sumados de análisis anteriores siguen en los datos del
        # análisis (Montaje y Exportar los usan) pero no salen en el informe ni en proyectos.html (29/10/2026)
        del_informe, avisos_disco = None, list(resumen["avisos"])
        if solo and sumados:
            del_informe = {p["nombre"] for p in proyectos} - set(sumados)
        if solo:
            resumen["parcial"] = {"proyectos": [p["nombre"] for p in proyectos], "proyectos_disco": del_disco,
                                  "mxf_analizados": len(objetivo or []), "mxf_disco": mxf_disco, "gb_media_disco": resumen["gb_media"],
                                  "de_antes": sumados, "cambiados": cambiados}
            if busqueda:
                resumen["parcial"]["busqueda"] = media_que_falta(busqueda, cruce, del_informe or resumen["parcial"]["proyectos"])
                avisar_media_que_falta(resumen["avisos"], resumen["parcial"]["busqueda"])
            resumen["gb_media"] = gb(sum(c["bytes"] for c in clips))  # la media de estos proyectos, no la del disco
            resumen["avisos"].insert(0, {"nivel": "info", "texto": "Análisis solo de %d de %d proyectos (%s): %d de los %d MXF del disco. "
                                         "Los demás proyectos y los clips que no están en ningún bin no salen en este informe."
                                         % (len(del_informe or proyectos), del_disco,
                                            "; ".join(sorted(del_informe) if del_informe else resumen["parcial"]["proyectos"]),
                                            len(objetivo or []), mxf_disco)})
            if sumados:
                resumen["avisos"].insert(1, {"nivel": "info", "texto": "Este informe es %s (%s). Hay %d más analizado%s antes en este "
                                             "disco, que no salen aquí pero Montaje y Exportar tienen a mano (su media no ha cambiado): %s."
                                             % ("del proyecto analizado ahora" if len(del_informe) == 1 else "de los %d proyectos analizados ahora" % len(del_informe),
                                                "; ".join(sorted(del_informe)), len(sumados), "" if len(sumados) == 1 else "s",
                                                 "; ".join("%s (%s)" % (k, str(v or "")[:10]) for k, v in sorted(sumados.items())))})
            if cambiados:
                resumen["avisos"].insert(0, {"nivel": "aviso", "texto": "Estos proyectos se analizaron antes, pero su media ha cambiado en el "
                                             "disco y no salen aquí: vuelve a analizarlos (elígelos en Elegir proyectos): %s." % "; ".join(cambiados)})
        if resultados_brutos is not None:
            resumen["brutos"] = resultados_brutos
            resumen["brutos_carpeta"] = str(brutos)
            fallos = [b for b in resultados_brutos if not b["estado"].startswith("OK")]
            if fallos:
                resumen["avisos"].append({"nivel": "error", "texto": "%d brutos con problemas: %s" % (len(fallos), ", ".join(b["proyecto"] for b in fallos))})
        if detenido:
            resumen["detenido"] = True
            resumen["avisos"].insert(0, {"nivel": "error", "texto": "%s Para seguir, exportar con las mismas carpetas: los terminados no se repiten."
                                         % (str(perdido) if perdido else "Exportación de brutos DETENIDA a mano: solo están los brutos de la tabla del final.")})
        mostrar = [c for c in repetidos if del_informe is None or set(c.get("proyectos") or ()) & del_informe]
        if mostrar:  # trozos repetidos (29/10/2026)
            fuera = [c for c in mostrar if c["contenido_en"].get("mismo_proyecto")]
            otros = [c for c in mostrar if not c["contenido_en"].get("mismo_proyecto")]
            if fuera:
                resumen["avisos"].append({"nivel": "info", "texto": "%s un trozo repetido de otro del mismo proyecto (misma fecha, hora y "
                                          "timecode de cinta de la cámara y los mismos fotogramas): no entra%s en el bruto y queda%s en la "
                                          "papelera del montaje, por si hay que recuperarlo%s. %s%s"
                                          % ("1 clip es" if len(fuera) == 1 else "%d clips son" % len(fuera), *(("", "", "") if len(fuera) == 1 else ("n", "n", "s")),
                                             "; ".join("%s (%s)" % (c["nombre"], exportar_brutos.texto_duplicado(c)) for c in fuera[:10]),
                                             "…" if len(fuera) > 10 else "")})
            if otros:
                resumen["avisos"].append({"nivel": "aviso", "texto": "%s un trozo repetido de un clip de otro proyecto: entra%s en su "
                                          "bruto (el material puede salir dos veces, en brutos de proyectos distintos). %s"
                                          % ("1 clip es" if len(otros) == 1 else "%d clips son" % len(otros), "" if len(otros) == 1 else "n", "; ".join("%s (%s)" % (c["nombre"], exportar_brutos.texto_duplicado(c)) for c in otros[:10]))})
        resumen["trozos_repetidos"] = len(repetidos)
        if EXPORT_OK:  # qué proyectos restaurar, antes del montaje
            nombres = [p["nombre"] for p in proyectos] + ([] if solo else ["SIN_PROYECTO"] if cruce.get("huerfanos") else [])
            triaje = exportar_brutos.triaje_proyectos(clips, cfg_origen, nombres)
            resumen["triaje"] = escribir_triaje(triaje, resumen, destino, cfg_origen, del_informe)
            sin_audio = sorted({c["nombre"] for t in triaje for c in t["sin_audio"] if del_informe is None or t["proyecto"] in del_informe})
            if sin_audio:  # aviso de clips sin audio (28/10/2026)
                resumen["avisos"].append({"nivel": "aviso", "texto": "%d clips de cámara no tienen audio (ninguna pista de sonido): %s%s. "
                                          "En el bruto irían en silencio: mira si el sonido está en otro fichero o en otro disco."
                                          % (len(sin_audio), ", ".join(sin_audio[:15]), "…" if len(sin_audio) > 15 else "")})
        resumen["carpetas_media_enlazada"] = sorted(media_de_otros)  # el selector de proyectos no las ofrece
        guardar_json(destino, "resumen.json", resumen)
        if del_informe is None:
            informe_html(resumen, proyectos, bins, clips, cruce, destino)
        else:  # solo los proyectos de ahora: las cifras se recalculan con ellos; los avisos y los brutos son los de este análisis
            p_i = [p for p in proyectos if p["nombre"] in del_informe]
            b_i = [b for b in bins if b.get("proyecto") in del_informe]
            c_i = [c for c in clips if set(c.get("proyectos") or ()) & del_informe or set(c.get("proyectos_render") or ()) & del_informe]
            rutas = {r for c in c_i for r in c["ficheros"]}
            cr_i = dict(cruce, por_proyecto=[x for x in cruce["por_proyecto"] if x["proyecto"] in del_informe])
            r_i = construir_resumen(origen, ficheros, p_i, b_i, [m for m in mxf if m["ruta"] in rutas], c_i, cr_i, ffmpeg_ok)
            r_i.update({k: resumen[k] for k in ("parcial", "brutos", "brutos_carpeta", "detenido", "triaje") if k in resumen})
            # los avisos de este análisis (parcial, sin audio, brutos) y los del cruce, pero de estos proyectos
            r_i["avisos"] = [a for a in resumen["avisos"] if not any(a is b for b in avisos_disco)] + r_i["avisos"]
            r_i["gb_media"] = gb(sum(c["bytes"] for c in c_i))
            informe_html(r_i, p_i, b_i, c_i, cr_i, destino)

        zip_path = destino.with_suffix(".zip")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for f in destino.rglob("*"):
                # los fotogramas del visor de montaje nunca salen del PC (norma del proyecto: nada de imágenes del material)
                if f.is_file() and "visor" not in f.relative_to(destino).parts and (zip_miniaturas or f.parent.name != "miniaturas"):
                    z.write(f, f.relative_to(destino.parent))
        LOG.info("ZIP: %s (%.1f MB)", zip_path, zip_path.stat().st_size / 1e6)

        progreso("Terminado. Informe: %s" % (destino / "informe.html"))
        progreso("ZIP para enviar: %s" % zip_path)
        if perdido:  # informe y análisis guardados: la página Exportar puede seguir cuando vuelva el disco
            raise perdido
        if abrir:
            try:
                webbrowser.open((destino / "informe.html").as_uri())
            except Exception:
                pass
        return destino, zip_path, resumen
    except OrigenPerdido as e:
        LOG.error("%s", e)
        raise
    except Detenido:
        LOG.warning("Análisis detenido por el usuario antes de terminar: no hay informe.")
        raise
    except Exception as e:
        LOG.exception("Fallo durante la ejecución (en: %s)", fase[0])
        e.fase, e.log = fase[0], destino / "diagnostico.log"  # para que la ventana diga dónde y qué fichero mandar
        raise
    finally:  # aunque falle: sin esto el log se duplicaría en la siguiente ejecución desde la ventana
        evitar_suspension(False)
        LOG.removeHandler(fh)
        fh.close()


def carpetas_video_ok():
    """¿Está el módulo de los discos de carpetas de vídeo? (se importa aquí: él importa este módulo)."""
    global carpetas_video
    try:
        import carpetas_video
        return True
    except Exception as e:  # pragma: no cover
        LOG.error("No se puede cargar carpetas_video.py: %s", e)
        return False


def analizar_carpetas(origen, destino, destino_base, etiqueta, ficheros, ffmpeg, ffprobe, progreso, solo=None, brutos=None, abrir=True,
                      usar_cache=True, cfg=None):
    """Análisis de un disco de carpetas de vídeo sueltas, sin Avid (carpetas_video.py): cabecera de cada vídeo, clase
    (cámara, agencia, editado, otros...), reparto en brutos e informe. Con brutos, exporta seguido.
    solo: carpetas de primer nivel elegidas en "Elegir proyectos" (None = todo el disco; SIN_PROYECTO = los vídeos de la
    raíz). Guarda resumen.json (modo = carpetas), carpetas_plan.json, carpetas.csv e informe.html; y clips.json, cruce.json
    y mxf.json para que la ventana lo encuentre como el último análisis del disco."""
    cv = carpetas_video
    cfg = cfg or exportar_brutos.cargar_config(carpeta_base() / "config_brutos.json")
    ignorados = sum(1 for f in ficheros if cv.ignorado(f["nombre"]))
    videos = [f for f in ficheros if cv.es_video(f) and not es_proxy(f["ruta"])]
    otros_discos = [f for f in videos if Path(f["ruta"]).is_absolute() or re.match(r"^[A-Za-z]:", f["ruta"])]
    if otros_discos:  # "Otros orígenes": en un disco de carpetas no se juntan con este (se analizan aparte)
        progreso("Aviso: los %d vídeos de \"Otros orígenes\" no entran en el análisis de carpetas; analiza ese disco aparte."
                 % len(otros_discos))
        videos = [f for f in videos if f not in otros_discos]
    parcial = None
    if solo:
        de_disco = {primera_carpeta(f["ruta"])[1] or "SIN_PROYECTO" for f in videos}
        videos = [f for f in videos if (primera_carpeta(f["ruta"])[1] or "SIN_PROYECTO") in solo]
        parcial = {"proyectos": sorted(solo), "proyectos_disco": len(de_disco)}
        if not videos:
            raise ValueError("No hay vídeos en esas carpetas: %s" % "; ".join(sorted(solo)))
    progreso("2/6 Disco de carpetas de vídeo (sin proyectos de Avid): %d vídeos%s. Se lee la cabecera de cada uno."
             % (len(videos), "" if not ignorados else "; %d ficheros de Mac (._, .DS_Store) no se miran" % ignorados))
    LOG.info("Disco de carpetas de vídeo: %d vídeos, %d ficheros de sistema ignorados", len(videos), ignorados)
    cache = CacheMXF(Path(destino_base) / "cache_analisis" / ("%s_videos.json" % nombre_cache(origen, etiqueta))) if usar_cache else None
    if cache is not None:
        cache.quedarse(ficheros)
    progreso("3/6 Leyendo la cabecera de los vídeos...")
    fichas = analizar_mxf(ficheros, origen, ffprobe, progreso, objetivo=videos, cache=cache,
                          extra=lambda datos: {"senales": cv.senales(datos)}, rotulo="Vídeos")
    comprobar_origen(origen, analizando=True)
    progreso("4/6 Separando agencias, cámara, editados y otros, y repartiendo en brutos...")
    cv.clasificar_todo(fichas, cfg)
    plan = cv.planificar(fichas, etiqueta)
    r = cv.resumen(origen, fichas, plan, ignorados, parcial)
    progreso("4/6 %s" % " · ".join("%s %d" % (cv.CLASES[k], n) for k, n in sorted(r["clases"].items(), key=lambda kv: -kv[1])))
    progreso("4/6 Brutos previstos: %d" % len(plan["brutos"]))
    progreso("5/6 Miniaturas omitidas (disco de carpetas de vídeo).")
    guardar_json(destino, cv.FICHERO_PLAN, {"fichas": fichas, "plan": plan})
    cv.escribir_csv(fichas, destino / "carpetas.csv")
    clips = [cv.clip_de(f, b) for b in plan["brutos"] for f in fichas if f.get("bruto") == b["nombre"]]
    guardar_json(destino, "clips.json", clips)
    guardar_json(destino, "cruce.json", {"modo": "carpetas"})
    guardar_json(destino, "mxf.json", fichas)
    resultados = None
    if brutos:
        progreso("Brutos: exportando %d en %s" % (len(plan["brutos"]), brutos))
        resultados = cv.exportar(destino, origen, brutos, ffmpeg, ffprobe, progreso, cfg)
        r["brutos"], r["brutos_carpeta"] = resultados, str(brutos)
        if PARAR.is_set():
            r["detenido"] = True
    progreso("6/6 Escribiendo resumen e informe...")
    guardar_json(destino, "resumen.json", r)
    cv.informe_html(r, fichas, plan, destino)
    zip_path = destino.with_suffix(".zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:  # solo texto: informe, CSV, JSON y log
        for f in destino.rglob("*"):
            if f.is_file():
                z.write(f, f.relative_to(destino.parent))
    progreso("Terminado. Informe: %s" % (destino / "informe.html"))
    progreso("ZIP para enviar: %s" % zip_path)
    if abrir:
        try:
            webbrowser.open((destino / "informe.html").as_uri())
        except Exception:
            pass
    return destino, zip_path, r


def analisis_del_disco(destino_base, origen):
    """Los análisis de ese disco (carpetas Diagnostico_* de destino_base con resumen, clips, cruce y mxf), del más
    reciente al más antiguo: [(carpeta, resumen)]."""
    mismo = lambda a, b: os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))
    candidatas = []
    for d in Path(destino_base).glob("Diagnostico_*"):
        if not d.is_dir() or not all((d / f).exists() for f in ("resumen.json", "clips.json", "cruce.json", "mxf.json")):
            continue
        try:
            r = json.loads((d / "resumen.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        if r.get("origen") and mismo(r["origen"], origen):
            candidatas.append((r.get("fecha", ""), d.stat().st_mtime, d, r))
    return [(d, r) for _, _, d, r in sorted(candidatas, key=lambda x: x[:2], reverse=True)]


def buscar_analisis(destino_base, origen):
    """El análisis más reciente de ese disco (carpeta Diagnostico_* de destino_base con resumen, clips, cruce y mxf)."""
    todos = analisis_del_disco(destino_base, origen)
    return todos[0][0] if todos else None


def sumar_analisis_anteriores(destino_base, origen, destino, ficheros, proyectos, bins, mxf, clips, cruce):
    """Análisis de solo algunos proyectos: se le suman los proyectos de los análisis anteriores de este disco que no se
    han vuelto a analizar (28/10/2026: un análisis guardado no se repite al pasar a otro proyecto). Cada proyecto sale del análisis más reciente que lo tiene, y solo si sus MXF siguen en el disco
    con el mismo tamaño y fecha; si han cambiado, no se suma y hay que volver a analizarlo. Cambia las listas en su sitio
    y copia las miniaturas. Devuelve ({proyecto: fecha del análisis del que sale}, [proyectos que han cambiado])."""
    inventario = {f["ruta"]: f for f in ficheros}
    hechos = {p["nombre"] for p in proyectos}
    por_clave = {c["clave"]: c for c in clips}
    rutas_mxf = {m["ruta"] for m in mxf}
    sumados, cambiados, nuevos = {}, [], set()
    (destino / "miniaturas").mkdir(exist_ok=True)
    for carpeta, r in analisis_del_disco(destino_base, origen):
        if carpeta.resolve() == destino.resolve():
            continue
        try:
            leer = lambda n: json.loads((carpeta / n).read_text(encoding="utf-8"))
            a_proy, a_bins, a_clips, a_cruce, a_mxf = (leer("proyectos.json"), leer("bins.json"), leer("clips.json"),
                                                       leer("cruce.json"), leer("mxf.json"))
        except Exception as e:  # un análisis a medias o de una versión antigua: se salta
            LOG.warning("Análisis anterior %s ilegible (%s): no se suma", carpeta.name, e)
            continue
        a_mxf = {m["ruta"]: m for m in a_mxf}
        for p in a_proy:
            nombre = p["nombre"]
            if nombre in hechos:
                continue
            hechos.add(nombre)  # manda el análisis más reciente que lo tiene, aunque haya cambiado
            cs = [c for c in a_clips if nombre in (c.get("proyectos") or []) or nombre in (c.get("proyectos_render") or [])]
            rutas = {x for c in cs for x in c.get("ficheros") or []}
            if any(x not in inventario or (x in a_mxf and (inventario[x]["bytes"], inventario[x]["modificado"])
                                           != (a_mxf[x].get("bytes"), a_mxf[x].get("modificado"))) for x in rutas):
                cambiados.append(nombre)
                LOG.warning("Proyecto %s (análisis del %s): su media ha cambiado en el disco; no se suma, hay que volver a analizarlo",
                            nombre, r.get("fecha"))
                continue
            proyectos.append(p)
            bins.extend(b for b in a_bins if b.get("proyecto") == nombre)
            for x in sorted(rutas - rutas_mxf):
                if x in a_mxf:
                    mxf.append(a_mxf[x])
                    rutas_mxf.add(x)
            for c in cs:
                actual = por_clave.get(c["clave"])
                if actual is None:
                    actual = dict(c)
                    if actual.get("miniatura"):  # la de aquel análisis, copiada a este
                        orig, dest = carpeta / actual["miniatura"], destino / "miniaturas" / ("ant_" + Path(actual["miniatura"]).name)
                        try:
                            shutil.copy2(orig, dest)
                            actual["miniatura"] = "miniaturas/" + dest.name
                        except OSError:
                            actual["miniatura"] = None
                    clips.append(actual)
                    por_clave[c["clave"]] = actual
                    nuevos.add(c["clave"])
                else:  # un clip que ya estaba (compartido con otro proyecto): suma sus proyectos y bins
                    for k in ("proyectos", "proyectos_render", "bins", "nombres_bin"):
                        for v in c.get(k) or []:
                            if v not in actual.setdefault(k, []):
                                actual[k].append(v)
                    for k in ("fichero_origen", "volumenes", "columnas"):
                        if c.get(k) and not actual.get(k):
                            actual[k] = c[k]
                    if c.get("en_avid") and (not actual.get("en_avid") or c["en_avid"] < actual["en_avid"]):
                        actual["en_avid"] = c["en_avid"]
                    if c.get("origen") and actual.get("origen") in (None, "Sin determinar"):
                        actual["origen"], actual["origen_detalle"] = c["origen"], c.get("origen_detalle", {})
            pp = next((x for x in a_cruce.get("por_proyecto", []) if x.get("proyecto") == nombre), None)
            if pp:
                cruce.setdefault("por_proyecto", []).append(pp)
            sumados[nombre] = r.get("fecha")
    if sumados:
        validos = {p["nombre"] for p in proyectos}
        for c in clips:  # un clip de un análisis anterior no puede apuntar a un proyecto que no está en este
            for k in ("proyectos", "proyectos_render"):
                if c.get(k):
                    c[k] = [x for x in c[k] if x in validos]
        proyectos.sort(key=lambda p: p["nombre"].lower())
        cruce["por_proyecto"].sort(key=lambda x: str(x.get("proyecto", "")).lower())
        clips.sort(key=lambda c: c["nombre"])
        mxf.sort(key=lambda m: m["ruta"])
        LOG.info("Sumados %d proyectos de análisis anteriores: %s", len(sumados), "; ".join("%s (%s)" % kv for kv in sumados.items()))
    return sumados, cambiados


def cargar_analisis(carpeta):
    """(clips, cruce, mxf, resumen) de un análisis ya hecho, para no repetirlo."""
    leer = lambda n: json.loads((Path(carpeta) / n).read_text(encoding="utf-8"))
    return leer("clips.json"), leer("cruce.json"), leer("mxf.json"), leer("resumen.json")


def exportar_desde_analisis(carpeta, brutos, progreso=print, proyectos_brutos=None, cfg=None, solo_brutos=None, evento=None):
    """Paso 3: brutos a partir de un análisis guardado, sin repetirlo, con el montaje de montaje.json si lo hay y las
    opciones del panel (cfg) o, si no se pasan, las de config_brutos.json.
    El log va a exportacion.log en la carpeta de brutos. Devuelve la lista de resultados."""
    carpeta, brutos = Path(carpeta), Path(brutos)
    clips, cruce, mxf, resumen = cargar_analisis(carpeta)
    origen = Path(resumen["origen"])
    if not origen.exists():
        raise FileNotFoundError("No se encuentra el disco del análisis: %s. Conéctalo con la misma letra." % origen)
    if brutos.resolve().is_relative_to(origen.resolve()):
        raise ValueError("La carpeta de brutos no puede estar dentro del disco de origen.")
    if not EXPORT_OK:
        raise RuntimeError("Falta el módulo exportar_brutos.py junto al programa.")
    brutos.mkdir(parents=True, exist_ok=True)
    fh = logging.FileHandler(brutos / "exportacion.log", encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.addHandler(fh)
    LOG.setLevel(logging.INFO)
    evitar_suspension(True)
    try:
        LOG.info("Exportación v%s (%s) desde el análisis %s (%s). Origen=%s Brutos=%s", VERSION, BUILD, carpeta, resumen.get("fecha"), origen, brutos)
        ffmpeg, ffprobe = localizar_ffmpeg()
        if not ffmpeg:
            raise RuntimeError("Para exportar brutos hace falta ffmpeg (carpeta bin o PATH).")
        progreso("Exportando brutos con el análisis del %s (sin repetirlo)%s" % (resumen.get("fecha", "?"), "" if proyectos_brutos is None else
                                                                                 ": %d proyectos elegidos" % len(proyectos_brutos)))
        faltan = fuera_del_analisis(resumen, proyectos_brutos)
        if faltan:
            raise ValueError("El análisis %s es solo de %s; no tiene %s. Analiza el disco con esos proyectos."
                             % (carpeta.name, "; ".join(resumen["parcial"]["proyectos"]), "; ".join(faltan)))
        if cfg is None:
            cfg = exportar_brutos.cargar_config(carpeta_base() / "config_brutos.json")
        LOG.info("Opciones de exportación: %s", json.dumps(exportar_brutos.opciones_bruto(cfg), ensure_ascii=False))
        if resumen.get("modo") == "carpetas" and carpetas_video_ok():
            resultados = carpetas_video.exportar(carpeta, origen, brutos, ffmpeg, ffprobe, progreso, cfg, solo_brutos=solo_brutos, evento=evento)
        else:
            resultados = exportar_brutos.exportar_todo(clips, cruce, mxf, origen, brutos, ffmpeg, ffprobe, progreso, cfg,
                                                       miniaturas_dir=carpeta / "miniaturas" if (carpeta / "miniaturas").exists() else None,
                                                       proyectos=proyectos_brutos, solo_brutos=solo_brutos, evento=evento)
        ok = sum(1 for b in resultados if str(b["estado"]).startswith("OK"))
        progreso("%s: %d brutos, %d OK. Detalle en %s" % ("Detenido" if PARAR.is_set() else "Terminado", len(resultados), ok, brutos / "brutos_resultado.json"))
        return resultados
    except Exception:
        LOG.exception("Fallo en la exportación")
        raise
    finally:
        evitar_suspension(False)
        LOG.removeHandler(fh)
        fh.close()


def es_analisis_de_carpetas(carpeta):
    """¿Es el análisis de un disco de carpetas de vídeo (sin Avid)? Esos no tienen montaje: van directos a Exportar."""
    try:
        return json.loads((Path(carpeta) / "resumen.json").read_text(encoding="utf-8")).get("modo") == "carpetas"
    except (OSError, ValueError, AttributeError):
        return False


def montaje_de(carpeta_analisis, carpeta_brutos):
    """Montaje de un análisis ya hecho (con el montaje.json de la carpeta de brutos si lo hay)."""
    import montaje
    clips, cruce, mxf, resumen = cargar_analisis(carpeta_analisis)
    cfg = exportar_brutos.cargar_config(carpeta_base() / "config_brutos.json")
    # Lo elegido en "Origen del material" para este disco, igual que al exportar (si no, el montaje y los brutos no cuadran)
    cfg = dict(cfg, decisiones_origen=exportar_brutos.leer_decisiones_origen(carpeta_brutos))
    exportar_brutos.anotar_origen(clips, cfg)
    return montaje.Montaje.desde_analisis(clips, cruce, mxf, cfg, carpeta_brutos), clips, cruce, mxf, resumen, cfg


def resumen_exportacion(carpeta_analisis, carpeta_brutos, proyectos_brutos=None):
    """Lo que necesita el panel de opciones: nombres de los brutos que se van a exportar, segundos de material, pistas
    de audio máximas y espacio libre en el destino."""
    import ventana_montaje
    if es_analisis_de_carpetas(carpeta_analisis) and carpetas_video_ok():
        plan = carpetas_video.cargar_plan(carpeta_analisis)["plan"]
        filas = carpetas_video.filas_exportacion(plan)
        cfg = exportar_brutos.cargar_config(carpeta_base() / "config_brutos.json")
        return {"brutos": [f["base"] for f in filas], "segundos": sum(f["segundos"] for f in filas), "filas": filas,
                "pistas_max": max((f["pistas"] for f in filas), default=0), "libre": ventana_montaje.espacio_libre(carpeta_brutos),
                "destino": str(carpeta_brutos)}, cfg
    m, clips, cruce, mxf, resumen, cfg = montaje_de(carpeta_analisis, carpeta_brutos)
    mxf_por_ruta = {x["ruta"]: x for x in mxf}
    grupos = exportar_brutos.grupos_con_montaje(clips, cruce, mxf, mxf_por_ruta, cfg, carpeta_brutos, lambda t: None, m)
    if proyectos_brutos is not None:
        grupos = [g for g in grupos if cfg.get("agrupar", "proyecto_mes") == "dias" or g["proyecto"] in set(proyectos_brutos)]
    seg = lambda cs: sum((c.get("duracion") or 0) for c in cs if c.get("fichero_video"))
    filas = [{"nombre": g["nombre"], "base": g["base"], "tipo": g["tipo"], "proyecto": g["proyecto"], "segundos": seg(g["clips"]),
              "pistas": max((c.get("num_audio") or 0 for c in g["clips"]), default=0), "clips": len(g["clips"])} for g in grupos]
    cs = [c for g in grupos for c in g["clips"]]
    return {"brutos": [g["base"] for g in grupos], "segundos": seg(cs), "filas": filas,
            "pistas_max": max((c.get("num_audio") or 0 for c in cs), default=0), "libre": ventana_montaje.espacio_libre(carpeta_brutos),
            "destino": str(carpeta_brutos)}, cfg


def ruta_aprendizaje(cfg=None):
    """Fichero de lo aprendido sobre el origen (aprendizaje.py): el de config_brutos.json → aprendizaje_origen o, si está
    vacío, config_aprendizaje_origen.json junto al programa (el actualizador conserva los config_*.json)."""
    return Path((cfg or {}).get("aprendizaje_origen") or carpeta_base() / "config_aprendizaje_origen.json")


def recordar_reglas_origen(nuevas):
    """'Recordar para otros discos': añade reglas a config_brutos.json → reglas_origen. Una regla de la misma carpeta
    (o bin) que ya estaba se sustituye; una con clase None la quita."""
    cfg = exportar_brutos.cargar_config(carpeta_base() / "config_brutos.json")
    clave = lambda r: (str(r.get("carpeta") or "").lower(), str(r.get("bin") or "").lower())
    cambiadas = {clave(r) for r in nuevas}
    reglas = [r for r in cfg.get("reglas_origen") or [] if clave(r) not in cambiadas]
    reglas += [r for r in nuevas if r.get("clase")]
    cfg["reglas_origen"] = reglas
    guardar_config_brutos(cfg)
    LOG.info("Reglas de origen recordadas: %s", "; ".join("%s = %s" % (r.get("carpeta") or "bin " + r.get("bin", ""), r.get("clase"))
                                                         for r in nuevas))
    return reglas


def guardar_config_brutos(cfg):
    """Guarda las opciones del panel como predeterminadas en config_brutos.json (con los comentarios de siempre)."""
    base = json.loads(json.dumps(exportar_brutos.CONFIG_DEFECTO))
    base.update(cfg)
    (carpeta_base() / "config_brutos.json").write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
    LOG.info("Opciones de exportación guardadas como predeterminadas en config_brutos.json")


# ---------------------------------------------------------------------------
# Ventana (tkinter)
# ---------------------------------------------------------------------------

def puede_actualizarse():
    """Solo el .exe de Windows se actualiza solo; ejecutado con Python nunca toca su carpeta."""
    return ACTUALIZAR_OK and getattr(sys, "frozen", False) and os.name == "nt"


def brutos_hechos(carpeta):
    """Proyectos con algún bruto terminado (OK o AVISO) en esa carpeta de brutos, según brutos_resultado.json."""
    try:
        res = json.loads((Path(carpeta) / "brutos_resultado.json").read_text(encoding="utf-8"))
        return {r.get("proyecto_avid") for r in res if exportar_brutos.exportado_entero(r)}
    except Exception:
        return set()


FICHERO_HECHOS = "proyectos_hechos.json"


def leer_hechos(carpeta):
    """{proyecto: fecha} de los proyectos marcados a mano como HECHOS, guardados en la carpeta de brutos del disco
    (proyectos_hechos.json). {} si no hay o no se puede leer."""
    try:
        datos = json.loads((Path(carpeta) / FICHERO_HECHOS).read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in (datos.get("hechos") or {}).items()}
    except Exception:
        return {}


def marcar_hechos(carpeta, nombres, hecho=True):
    """Marca (o desmarca) proyectos como HECHOS en la carpeta de brutos. Devuelve los hechos que quedan."""
    hechos = leer_hechos(carpeta)
    for n in nombres:
        if hecho:
            hechos[n] = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        else:
            hechos.pop(n, None)
    Path(carpeta).mkdir(parents=True, exist_ok=True)
    guardar_json(Path(carpeta), FICHERO_HECHOS, {"_comentario": "Proyectos marcados como HECHOS en la ventana (Elegir proyectos). "
                                                  "Salen en verde y sin marcar; se pueden volver a hacer.", "hechos": hechos})
    return hechos


def texto_triaje(t):
    """Lo que dice el selector de proyectos de un proyecto analizado: '· Restaurar: 23 clips de cámara, 1 h 05 min'."""
    if not t or not EXPORT_OK:
        return ""
    if not t.get("clips"):
        return "   · " + (exportar_brutos.TRIAJE["revisar"] + ": %d" % t["dudosos"] if t.get("dudosos") else exportar_brutos.TRIAJE["sin"])
    return "   · %s: %d clip%s de cámara, %s%s" % (exportar_brutos.TRIAJE.get(t.get("veredicto"), "?"), t["clips"], "s" if t["clips"] != 1 else "",
                                             fmt_duracion(t.get("segundos")), ", %d SIN AUDIO" % t["sin_audio"] if t.get("sin_audio") else "")


def dialogo_proyectos(raiz, lista, marcados, hechos=(), triaje=None, analizados=None, terminados=None, al_marcar=None, hoja=None):
    """Ventana con la tabla de proyectos para marcar los que se quieren hacer. Devuelve los nombres elegidos (en el orden
    de la lista) o None si se cancela. marcados: los elegidos antes (None = todos menos los HECHOS). triaje: {proyecto:
    fila de triaje.json} del último análisis (qué proyectos restaurar): sale en la columna Propuesta y da el botón "Solo
    los de material". analizados: {proyecto: fecha} de los que ya están en el análisis guardado ("analizado": no hace
    falta repetirlo). terminados: {proyecto: fecha} de los marcados a mano como HECHOS: en verde y sin marcar (se pueden
    marcar para hacerlos otra vez). al_marcar(nombres, hecho) guarda la marca y devuelve los terminados nuevos (None: sin
    carpeta de brutos, no se puede marcar). hoja: {proyecto: lo decidido en la hoja de inventario}: los descartados salen
    sin marcar, los HECHOS de la hoja en verde y los que merecen la pena con una estrella.
    Tabla con casilla, proyecto, bins, último cambio, propuesta y estado; clic (o Espacio) marca o desmarca; buscador;
    clic en el título de una columna ordena por ella."""
    import tkinter as tk
    from tkinter import ttk
    import tema
    import hoja_inventario
    triaje, analizados, terminados, hoja = triaje or {}, analizados or {}, dict(terminados or {}), hoja or {}
    hecho_hoja = lambda n: (hoja.get(n) or {}).get("estado") == "HECHO"
    fuera = lambda n: n in terminados or hecho_hoja(n) or hoja_inventario.descartado(hoja.get(n))  # no entran solos
    fecha = lambda f: "%s/%s/%s" % (f[8:10], f[5:7], f[:4]) if f and len(f) >= 10 else ""
    filas = [(p["nombre"], {"bins": "carpeta" if p.get("sin_avid") else str(p["bins"]), "cambio": (p.get("modificado") or "")[:10],
                            "propuesta": texto_triaje(triaje.get(p["nombre"])).strip(" ·")}) for p in lista]
    filas.append(("SIN_PROYECTO", {"bins": "—", "cambio": "", "propuesta": texto_triaje(triaje.get("SIN_PROYECTO")).strip(" ·") or
                                   "clips que no están en ningún bin"}))

    def estado(n):
        de_hoja = hoja_inventario.texto_decision(hoja.get(n))
        if n in terminados:
            return "✔ HECHO el %s" % fecha(terminados[n])
        partes = (["analizado el %s" % fecha(str(analizados[n]))] if n in analizados else []) + (["con brutos"] if n in hechos else [])
        return " · ".join(([de_hoja] if de_hoja else []) + partes)

    v = tk.Toplevel(raiz)
    v.title("Elegir proyectos")
    ancho_v = min(1060, raiz.winfo_screenwidth() - 60)
    v.geometry("%dx%d" % (ancho_v, min(640, raiz.winfo_screenheight() - 100)))
    v.configure(bg=tema.FONDO)
    v.transient(raiz)
    cab = ttk.Frame(v, padding=(16, 14, 16, 6))
    cab.pack(fill="x")
    ttk.Label(cab, text="Elegir proyectos", font=(tema.LETRA, 14, "bold")).pack(side="left")
    lbl_cuenta = ttk.Label(cab, text="", style="Suave.TLabel")
    lbl_cuenta.pack(side="left", padx=14)
    busca = tk.StringVar()
    ttk.Entry(cab, textvariable=busca, width=26).pack(side="right")
    ttk.Label(cab, text="Buscar", style="Suave.TLabel").pack(side="right", padx=6)
    ttk.Label(v, text="Se analizan y exportan solo los marcados; los demás se pueden hacer otro día con la misma carpeta de brutos."
                      + (" La propuesta es la del último análisis (Qué proyectos restaurar)." if triaje else "")
                      + (" Los analizados están guardados: no hace falta repetirlos." if analizados else "")
                      + (" Lo de la hoja de inventario (descartados, HECHOS, merece la pena) sale en Estado." if hoja else ""),
              style="Suave.TLabel", wraplength=ancho_v - 40, padding=(16, 0, 16, 8)).pack(anchor="w")

    caja = ttk.Frame(v, padding=(16, 0))
    caja.pack(fill="both", expand=True)
    cols = ("marca", "proyecto", "bins", "cambio", "propuesta", "estado")
    tv = ttk.Treeview(caja, columns=cols, show="headings", selectmode="browse")
    for c, texto, ancho, estira in (("marca", "", 34, False), ("proyecto", "PROYECTO", 260, True), ("bins", "BINS", 70, False),
                                    ("cambio", "ÚLTIMO CAMBIO", 120, False), ("propuesta", "PROPUESTA", 280, True),
                                    ("estado", "ESTADO", 190, False)):
        tv.column(c, width=ancho, minwidth=30, stretch=estira, anchor="center" if c in ("marca", "bins") else "w")
        if c == "marca":
            tv.heading(c, text=texto)
        else:
            tv.heading(c, text=texto, command=lambda c=c: ordenar(c))
    tv.tag_configure("hecho", foreground=tema.BIEN)
    tv.tag_configure("marcado", foreground=tema.TEXTO)
    tv.tag_configure("libre", foreground=tema.SUAVE)
    sb = ttk.Scrollbar(caja, orient="vertical", command=tv.yview)
    tv.configure(yscrollcommand=sb.set)
    tv.pack(side="left", fill="both", expand=True)
    sb.pack(side="right", fill="y")
    elegidos = {n for n, _ in filas if (marcados is None and not fuera(n)) or (marcados is not None and n in marcados)}
    orden = {"col": None, "inverso": False}

    def valores(i):
        n, d = filas[i]
        return ("☑" if n in elegidos else "☐", n, d["bins"], fecha(d["cambio"]), d["propuesta"], estado(n))

    def pintar(i):
        n = filas[i][0]
        tv.item(str(i), values=valores(i), tags=("hecho",) if n in terminados or hecho_hoja(n) else ("marcado",) if n in elegidos else ("libre",))

    def pintar_todo():
        texto = busca.get().strip().lower()
        visibles = [i for i, (n, d) in enumerate(filas) if not texto or texto in (n + " " + d["propuesta"]).lower()]
        if orden["col"]:
            clave = {"proyecto": lambda i: filas[i][0].lower(), "bins": lambda i: int(filas[i][1]["bins"]) if filas[i][1]["bins"].isdigit() else -1,
                     "cambio": lambda i: filas[i][1]["cambio"], "propuesta": lambda i: filas[i][1]["propuesta"],
                     "estado": lambda i: estado(filas[i][0])}[orden["col"]]
            visibles.sort(key=clave, reverse=orden["inverso"])
        for i in range(len(filas)):
            if not tv.exists(str(i)):
                tv.insert("", "end", iid=str(i))
            pintar(i)
            tv.detach(str(i))
        for pos, i in enumerate(visibles):
            tv.reattach(str(i), "", pos)
        lbl_cuenta.configure(text="%d de %d marcados" % (len(elegidos), len(filas)))
        bt_aceptar.configure(text="Aceptar (%d)" % len(elegidos))

    def ordenar(c):
        orden["inverso"] = not orden["inverso"] if orden["col"] == c else c == "cambio"  # la fecha, de la más nueva
        orden["col"] = c
        pintar_todo()

    def cambiar(i):
        n = filas[i][0]
        elegidos.symmetric_difference_update({n})
        pintar(i)
        lbl_cuenta.configure(text="%d de %d marcados" % (len(elegidos), len(filas)))
        bt_aceptar.configure(text="Aceptar (%d)" % len(elegidos))

    def al_pulsar(e):
        fila = tv.identify_row(e.y)
        if fila and tv.identify_region(e.x, e.y) == "cell":
            tv.selection_set(fila)
            cambiar(int(fila))
            return "break"

    def poner(nombres):
        elegidos.clear()
        elegidos.update(nombres)
        pintar_todo()

    def marcar(hecho):
        """Los marcados pasan a HECHOS (en verde y sin marcar) o dejan de serlo."""
        if not elegidos or al_marcar is None:
            return
        cuales = [n for n, _ in filas if n in elegidos]
        terminados.clear()
        terminados.update(al_marcar(cuales, hecho))
        if hecho:
            elegidos.difference_update(cuales)
        pintar_todo()

    resultado = {"elegidos": None}

    def aceptar():
        resultado["elegidos"] = [n for n, _ in filas if n in elegidos]
        v.destroy()
    tv.bind("<Button-1>", al_pulsar)
    tv.bind("<space>", lambda e: tv.focus() and cambiar(int(tv.focus())))
    busca.trace_add("write", lambda *a: pintar_todo())

    pie = ttk.Frame(v, padding=(16, 10, 16, 6))
    pie.pack(fill="x")
    ttk.Button(pie, text="Todos", command=lambda: poner(n for n, _ in filas if not fuera(n))).pack(side="left")  # los HECHOS y descartados no
    ttk.Button(pie, text="Ninguno", command=lambda: poner(())).pack(side="left", padx=6)
    ttk.Button(pie, text="Solo los que faltan", command=lambda: poner(n for n, _ in filas if n not in hechos and not fuera(n))).pack(side="left")
    if any((d or {}).get("decision") == "Merece la pena" for d in hoja.values()):
        ttk.Button(pie, text="★ Los que merecen la pena", command=lambda: poner(
            n for n, _ in filas if (hoja.get(n) or {}).get("decision") == "Merece la pena" and not fuera(n))).pack(side="left", padx=6)
    if triaje:  # qué proyectos restaurar, según el último análisis
        ttk.Button(pie, text="Solo los de material", command=lambda: poner(
            n for n, _ in filas if (triaje.get(n) or {}).get("veredicto") == "restaurar")).pack(side="left", padx=6)
    bt_aceptar = ttk.Button(pie, text="Aceptar", style="Elegido.TButton", command=aceptar)
    bt_aceptar.pack(side="right")
    ttk.Button(pie, text="Cancelar", style="Fantasma.TButton", command=v.destroy).pack(side="right", padx=6)
    pie2 = ttk.Frame(v, padding=(16, 0, 16, 14))
    pie2.pack(fill="x")
    bt_hecho = ttk.Button(pie2, text="✔  Marcar los marcados como HECHOS", style="Hecho.TButton", command=lambda: marcar(True))
    bt_hecho.pack(side="left")
    bt_quitar = ttk.Button(pie2, text="Quitar HECHO", style="Fantasma.TButton", command=lambda: marcar(False))
    bt_quitar.pack(side="left", padx=6)
    if al_marcar is None:
        for b in (bt_hecho, bt_quitar):
            b.state(["disabled"])
    ttk.Label(pie2, text="Para marcar proyectos como HECHOS, elige antes la carpeta de brutos." if al_marcar is None else
              "En verde y sin marcar: no se repiten salvo que los marques.", style="Suave.TLabel",
              wraplength=ancho_v - 420).pack(side="left", padx=12)
    pintar_todo()
    v.tv, v.filas, v.marcar, v.poner, v.elegidos, v.cambiar = tv, filas, marcar, poner, elegidos, cambiar  # para las pruebas
    v.grab_set()
    raiz.wait_window(v)
    return resultado["elegidos"]


def lanzar_gui(sin_actualizar=False):
    """Ventana con las páginas Disco, Montaje y Exportar (interfaz.py). sin_actualizar: se mantiene por compatibilidad;
    la actualización ya solo se busca a mano."""
    import interfaz
    import procesos
    interfaz.lanzar(sys.modules[__name__])
    procesos.salir(0)  # cerrada la ventana, no queda nada: ni procesos hijos ni tareas de fondo


# ---------------------------------------------------------------------------
# Entrada
# ---------------------------------------------------------------------------

def main():
    import procesos
    procesos.contener()  # ffmpeg y compañía, con prioridad baja y cerrados con el programa (procesos.py)
    ap = argparse.ArgumentParser(description="Diagnóstico de disco Avid (solo lectura).")
    ap.add_argument("--origen", help="Disco o carpeta de Avid a analizar")
    ap.add_argument("--destino", help="Carpeta donde dejar el informe")
    ap.add_argument("--sin-gui", action="store_true", help="No abrir ventana; requiere --origen y --destino")
    ap.add_argument("--sin-miniaturas", action="store_true", help="No generar miniaturas")
    ap.add_argument("--sin-capturas", action="store_true", help="Sin miniaturas, tampoco la captura de cada clip de cámara (proyectos.html)")
    ap.add_argument("--max-miniaturas", type=int, default=0, help="Limitar el número de miniaturas (0 = todas)")
    ap.add_argument("--no-abrir", action="store_true", help="No abrir el informe en el navegador al terminar")
    ap.add_argument("--brutos", help="Carpeta donde exportar un MXF por proyecto (fase 2)")
    ap.add_argument("--zip-sin-miniaturas", action="store_true", help="El zip para enviar no lleva las miniaturas (el informe local sí)")
    ap.add_argument("--proyectos", help='Analizar y hacer brutos solo de estos proyectos, separados por ";" (SIN_PROYECTO = clips sin bin; '
                                        'con él se analiza el disco entero). Por defecto, todos')
    ap.add_argument("--media-extra", help='Otras carpetas con media del disco (media repartida en varios discos), separadas por ";". Solo se leen')
    ap.add_argument("--sin-cache", action="store_true", help="Volver a leer todos los MXF aunque ya se leyeran en un análisis anterior")
    ap.add_argument("--buscar-en-todo-el-disco", action="store_true",
                    help="Con --proyectos, si falta media de sus bins, mirar también los MXF de todo el disco (lento)")
    ap.add_argument("--listar-proyectos", action="store_true", help="Lista los proyectos de --origen (lectura rápida) y sale")
    ap.add_argument("--que-hay", action="store_true", help="Informe preliminar: dice qué hay en cada carpeta de --origen (y de --media-extra) y sale")
    ap.add_argument("--disco-prueba", metavar="CARPETA", help="Crea en CARPETA (y CARPETA_media2) un disco de Avid simulado para probar el programa sin un disco real, y sale")
    ap.add_argument("--usar-analisis", metavar="CARPETA", help="Exporta los brutos (--brutos) con un análisis ya hecho (carpeta Diagnostico_...), sin repetirlo")
    ap.add_argument("--sin-actualizar", action="store_true", help="Sin efecto (se mantiene por compatibilidad): ya no se busca versión nueva al abrir")
    ap.add_argument("--actualizar-ahora", action="store_true", help="Solo .exe: buscar e instalar la última versión sin abrir la ventana ni reabrir")
    args = ap.parse_args()

    for flujo in (sys.stdout, sys.stderr):  # la consola de Windows (cp1252) no tiene chino: "?" en vez de un fallo
        if flujo is not None and hasattr(flujo, "reconfigure"):
            flujo.reconfigure(errors="replace")
    if sys.stderr is not None:  # en el .exe sin consola no hay salida estándar
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.actualizar_ahora:
        if not puede_actualizarse():
            print("--actualizar-ahora solo funciona en el .exe de Windows")
            sys.exit(2)
        r = actualizar.actualizar(BUILD, carpeta_base(), progreso=print, relanzar=False)
        print(r)
        sys.exit(0 if r in ("al_dia", "cambio_lanzado") else 1)
    if args.disco_prueba:
        ff, fp = localizar_ffmpeg()
        if not ff:
            ap.error("--disco-prueba necesita ffmpeg y ffprobe (carpeta bin o PATH)")
        importar_disco_prueba().crear(args.disco_prueba, ff, fp)
        return
    if args.que_hay:
        if not args.origen:
            ap.error("--que-hay requiere --origen")
        filas = que_hay([args.origen] + [x.strip() for x in (args.media_extra or "").split(";") if x.strip()])
        for f in filas:
            print("%s\t%s\t%s" % (f["carpeta"], f["tipo"], f["texto"]))
            for x in f["dentro"]:
                print("  %s\t%s\t%s" % (x["carpeta"], x["tipo"], x["texto"]))
        print(resumen_que_hay(filas))
        return
    if args.listar_proyectos:
        if not args.origen:
            ap.error("--listar-proyectos requiere --origen")
        for p in listar_proyectos(args.origen):
            print("%s\t%d bins\t%s" % (p["nombre"], p["bins"], p["modificado"]))
        return
    if args.usar_analisis:
        if not args.brutos:
            ap.error("--usar-analisis requiere --brutos")
        exportar_desde_analisis(args.usar_analisis, args.brutos, progreso=print,
                                proyectos_brutos=[x.strip() for x in args.proyectos.split(";") if x.strip()] if args.proyectos else None)
        return
    if args.sin_gui or (args.origen and args.destino):
        if not (args.origen and args.destino):
            ap.error("--sin-gui requiere --origen y --destino")
        elegidos = [x.strip() for x in args.proyectos.split(";") if x.strip()] if args.proyectos else None
        ejecutar(args.origen, args.destino, hacer_miniaturas=not args.sin_miniaturas,
                 max_miniaturas=args.max_miniaturas, abrir=not args.no_abrir, brutos=args.brutos,
                 zip_miniaturas=not args.zip_sin_miniaturas, proyectos_brutos=elegidos, solo_proyectos=elegidos,
                 usar_cache=not args.sin_cache, capturas_camara=not args.sin_capturas,
                 buscar_en_todo_el_disco=args.buscar_en_todo_el_disco,
                 carpetas_media=[x.strip() for x in args.media_extra.split(";") if x.strip()] if args.media_extra else ())
        return
    try:
        lanzar_gui(sin_actualizar=args.sin_actualizar)
    except ImportError:
        print("No hay tkinter disponible. Usa: --origen RUTA --destino RUTA --sin-gui")
        sys.exit(2)


if __name__ == "__main__":
    main()
