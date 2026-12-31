# -*- coding: utf-8 -*-
"""
DISCOS DE CARPETAS DE VÍDEO (sin proyecto de Avid)
==================================================

Discos de trabajo con MP4, MOV y MXF sueltos en carpetas: material de cámara (Sony, Canon, DJI, Osmo...), piezas
editadas, envíos de agencia y cosas de fuera (capturas, redes, móvil). El programa lo reconoce solo (es_disco_de_videos)
y en vez del análisis de Avid hace este:

1. Lee la cabecera de cada vídeo con ffprobe (nunca la imagen) y le pone una clase:
   - camara:   material propio (metadatos o nombre de fichero de cámara: Sony, Canon, DJI, Osmo, GoPro...).
   - agencia:  envío de agencia. Se queda FUERA de los brutos y sale en el informe con el motivo.
   - editado:  pieza montada (Premiere, Avid, codificador MainConcept...).
   - otros:    capturas, descargas de internet, móvil. Se quedan DENTRO.
   - audio / ilegible: sin vídeo o sin poder leerse; fuera, en el informe.
   Los envíos de agencia renombrados a mano se reconocen porque tienen la misma firma técnica (codificador, códec,
   perfil, resolución, cadencia, barrido y audio) que los que sí llevan el nombre de la agencia en el mismo disco.
2. Reparte en brutos (planificar):
   - Una carpeta cuyo nombre lleva COMPACTAR: un bruto con todo lo de dentro, ordenado por fecha de grabación, con el
     nombre de la carpeta sin "COMPACTAR".
   - Los clips de cámara de una carpeta (tomas sueltas, o una toma que la cámara partió en trozos): un bruto por
     carpeta, en orden de grabación, con el nombre de la carpeta.
   - Lo editado y lo de otros: un MXF por fichero, con su mismo nombre.
   - Los duplicados (mismo tamaño y duración) se exportan una sola vez.
3. Exporta con el mismo motor que los brutos de Avid (exportar_brutos.exportar_proyecto): XDCAM HD422 1080i50; lo que ya
   está en XDCAM HD422 se copia sin recomprimir. La carpeta de brutos repite la estructura de carpetas del disco.

Nada de esto sale del PC salvo texto (informe, CSV y JSON): ni vídeo ni imágenes.
"""

import csv
import datetime as dt
import html
import json
import logging
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path, PureWindowsPath

import exportar_brutos as eb

LOG = logging.getLogger("diagnostico")

VIDEO = {".mov", ".mp4", ".m4v", ".mxf", ".mts", ".m2ts", ".avi", ".mkv", ".mpg", ".mpeg", ".3gp", ".mpeg4"}
FICHERO_PLAN = "carpetas_plan.json"

CLASES = {"camara": "Cámara (propio)", "agencia": "Agencia (fuera)", "editado": "Editado", "otros": "Otros (dentro)",
          "audio": "Solo audio (fuera)", "ilegible": "Ilegible (fuera)"}
DENTRO = ("camara", "editado", "otros")

# Nombres de fichero que ponen las agencias o sus portales: (expresión, agencia)
NOMBRES_AGENCIA = [
    (r"_RTRWNEV_|^\d{4}-\d\d-\d\dT\d{6}Z_\d+_LWD", "Reuters"),
    (r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}-hd-pal$", "portal de agencia (código largo y final -hd-pal)"),
    (r"^\d{6,8}(_[0-9a-f]{16,})?_\d{3,4}[ip]\d{2}ESSENCE$", "AP (nombre numerado ..._ESSENCE)"),
    (r"^\d{4}_\d{8}-compressed-\d+-", "AFP/EBU (nombre ...-compressed-...)"),
    (r"(?<![a-z0-9])ap(?![a-z0-9])", "AP (en el nombre)"),
]
# Metadatos que solo escriben las agencias: (dónde, texto, agencia)
METADATOS_AGENCIA = [("handler", "thomson reuters", "Reuters"), ("handler", "reuters", "Reuters"),
                     ("encoder", "elemental", "Elemental/ETI (codificador de agencia)"),
                     ("handler", "eti iso", "Elemental/ETI (codificador de agencia)")]
# Programas de edición: (texto en el codificador o la compañía, nombre)
EDICION = [("premiere", "Adobe Premiere"), ("adobe", "Adobe"), ("avid", "Avid"), ("final cut", "Final Cut"),
           ("davinci", "DaVinci Resolve"), ("resolve", "DaVinci Resolve"), ("media composer", "Avid"), ("edius", "EDIUS"),
           ("vegas", "Vegas"), ("media encoder", "Adobe Media Encoder")]
# Carpetas que no dicen nada del contenido: el bruto toma el nombre de la de encima
GENERICAS = {"clip", "clips", "video", "videos", "vídeo", "vídeos", "private", "m4root", "xdroot", "bpav", "clpr", "dcim",
             "contents", "sony", "avchd", "bdmv", "stream", "mp_root", "100media", "101media", "dji_001", "100msdcf",
             "material", "brutos", "media", "sub"}
GENERICA_REGEX = r"\d{3}[a-z_]*\d*|dji_\d+|\d{3}gopro|\d{3}canon|clip\d*"
FIRMA_MINIMA = 2  # envíos con nombre de agencia que hacen falta para reconocer los renombrados por su firma


def _partes(ruta):
    return [p for p in re.split(r"[\\/]+", str(ruta or "")) if p and p != "."]


def _base(ruta):
    nombre = _partes(ruta)[-1] if _partes(ruta) else ""
    return re.sub(r"\.[A-Za-z0-9]{2,5}$", "", nombre)


def ignorado(nombre):
    """Ficheros que no son material: los "._" y .DS_Store que deja un Mac, Thumbs.db..."""
    n = str(nombre)
    return n.startswith("._") or n.lower() in (".ds_store", "thumbs.db", "desktop.ini")


def es_video(f):
    return f.get("ext") in VIDEO and not ignorado(f.get("nombre"))


def es_disco_de_videos(ficheros, tipo="auto"):
    """¿Es un disco de carpetas de vídeo (sin Avid)? tipo (config_brutos.json → tipo_de_disco): auto | avid | carpetas.
    auto: sí si no hay proyectos ni bins de Avid, hay vídeos y casi todos están fuera de Avid MediaFiles; no si casi todo
    son tarjetas P2 (las sabe juntar el análisis de Avid). Unas pocas tarjetas P2 entre carpetas de vídeo no cambian el
    tipo: el análisis de carpetas junta el sonido de cada toma con su vídeo (unir_p2)."""
    if tipo in ("avid", "carpetas"):
        return tipo == "carpetas"
    if any(f.get("ext") in (".avp", ".avb") for f in ficheros):
        return False
    videos = [f for f in ficheros if es_video(f)]
    if not videos:
        return False
    en_media = sum(1 for f in videos if any(p.lower() in ("avid mediafiles", "omfi mediafiles") for p in _partes(f["ruta"])))
    en_p2 = sum(1 for f in videos if "CONTENTS" in [p.upper() for p in _partes(f["ruta"])[:-1]])
    return en_media * 2 < len(videos) and en_p2 * 2 < len(videos)


# ---------------------------------------------------------------------------
# Lo que dice la cabecera
# ---------------------------------------------------------------------------

def senales(datos):
    """Lo que hace falta de la salida de ffprobe para clasificar y que resumir_mxf no guarda: codificador, compañía,
    handler del vídeo, título, comentario y fecha de creación."""
    fmt = (datos or {}).get("format") or {}
    t = {str(k).lower(): str(v) for k, v in (fmt.get("tags") or {}).items()}
    flujos = (datos or {}).get("streams") or []
    sv = next((s for s in flujos if s.get("codec_type") == "video"), {})
    tv = {str(k).lower(): str(v) for k, v in (sv.get("tags") or {}).items()}
    compania = " ".join(x for x in (t.get("company_name"), t.get("product_name"), t.get("product_version")) if x)
    return {"encoder": (t.get("encoder") or tv.get("encoder") or "").strip(), "compania": compania.strip(),
            "handler": (tv.get("handler_name") or "").strip(), "titulo": (t.get("title") or "")[:200],
            "comentario": (t.get("comment") or "")[:200], "creado": t.get("creation_time") or tv.get("creation_time") or "",
            "formato": fmt.get("format_name") or "", "bitrate": fmt.get("bit_rate")}


def pista_video(f):
    """La pista de vídeo de verdad (no la carátula que llevan algunos MP4 y MP3: una imagen suelta)."""
    return next((p for p in f.get("pistas") or [] if p.get("tipo") == "video" and p.get("codec") not in ("png", "bmp", "gif")
                 and (p.get("codec") != "mjpeg" or float(p.get("duracion") or 0) > 1)), None)


def canales_audio(f):
    """Canales de audio del fichero; en una toma P2, también los de sus ficheros de sonido (unir_p2)."""
    return sum(max(1, int(p.get("canales") or 1)) for p in f.get("pistas") or [] if p.get("tipo") == "audio") + \
        int(f.get("canales_p2") or 0)


def unir_p2(fichas):
    """Tarjetas P2 (Panasonic): el vídeo de cada toma va en CONTENTS/VIDEO/0001AB.MXF y su sonido, un fichero por
    canal, en CONTENTS/AUDIO/0001AB00.MXF, 0001AB01.MXF... Cada vídeo se queda con la lista de su sonido ("audios") y
    cada fichero de sonido con el vídeo al que pertenece ("p2_de"): no es un fichero suelto ni se queda fuera."""
    por_carpeta = defaultdict(list)
    for f in fichas:
        partes = _partes(f["ruta"])
        if len(partes) >= 3 and [p.upper() for p in partes[-3:-1]] == ["CONTENTS", "AUDIO"]:
            por_carpeta[tuple(p.upper() for p in partes[:-2])].append(f)
    for f in fichas:
        partes = _partes(f["ruta"])
        if len(partes) < 3 or [p.upper() for p in partes[-3:-1]] != ["CONTENTS", "VIDEO"]:
            continue
        toma = _base(f["ruta"]).upper()
        audios = sorted((a for a in por_carpeta.get(tuple(p.upper() for p in partes[:-2]), [])
                         if re.fullmatch(re.escape(toma) + r"\d{2}", _base(a["ruta"]).upper())), key=lambda a: a["ruta"].upper())
        if audios:
            f["audios"] = [a["ruta"] for a in audios]
            f["canales_p2"] = sum(canales_audio(a) for a in audios)
            for a in audios:
                a["p2_de"] = f["ruta"]
    return fichas


def firma(f):
    """Firma técnica de un fichero: con quién se codificó y cómo. Dos ficheros de la misma agencia la comparten aunque
    alguien les cambie el nombre. El perfil H.264 cuenta: los envíos numerados de AP y las piezas exportadas desde
    Premiere usan el mismo codificador (MainConcept), pero ellos en Main y Premiere en High."""
    s = f.get("senales") or {}
    pv = pista_video(f) or {}
    audio = tuple(sorted((str(p.get("codec")), int(p.get("canales") or 1)) for p in f.get("pistas") or [] if p.get("tipo") == "audio"))
    return (s.get("encoder") or "", s.get("handler") or "", pv.get("codec"), pv.get("perfil"), pv.get("ancho"), pv.get("alto"),
            pv.get("fps"), pv.get("field_order") or "", audio)


def fecha_grabacion(f):
    """Fecha y hora de grabación según la cabecera (creation_time), 'aaaa-mm-dd hh:mm:ss', o None."""
    texto = str((f.get("senales") or {}).get("creado") or "")
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)", texto)
    if not m or m.group(1) < "1990":
        return None
    return "%s-%s-%s %s:%s:%s" % m.groups()


# ---------------------------------------------------------------------------
# Clase de cada fichero
# ---------------------------------------------------------------------------

def agencia_por_nombre(f, cfg):
    base = _base(f.get("ruta") or f.get("nombre"))
    for rx, agencia in NOMBRES_AGENCIA:
        if re.search(rx, base, re.IGNORECASE):
            return agencia
    texto = eb.nombre_de_agencia({"nombre": base}, cfg)
    return "%s (en el nombre)" % texto if texto else None


def _sin_tildes(t):
    return unicodedata.normalize("NFKD", str(t)).encode("ascii", "ignore").decode().lower().strip()


CARPETA_AGENCIAS = r"((material|envios?|videos?|brutos)\s+(de\s+)?)?agencias?"


def carpeta_de_agencia(ruta, cfg):
    """(carpeta, seguro): la carpeta de la ruta que dice que lo de dentro es de agencia. seguro = la carpeta se llama
    solo así ("Agencias", "Material de agencia", "EFE", "Reuters"); no seguro = lo nombra junto a otras palabras
    ("ISLAS EFE 9-2026", "AGENCIA TELAM ACAMPE"), que puede ser material propio sobre esa agencia. (None, False) si no."""
    rx = cfg.get("nombres_agencia_regex") or None
    dudosa = None
    for carpeta in _partes(ruta)[:-1]:
        n = re.sub(r"\s+", " ", _sin_tildes(carpeta).replace("_", " "))
        if re.fullmatch(CARPETA_AGENCIAS, n) or (rx and re.fullmatch(rx, n, re.IGNORECASE)):
            return carpeta, True
        if dudosa is None and (re.search(r"(?<![a-z0-9])agencias?(?![a-z])", n) or (rx and re.search(rx, n, re.IGNORECASE))):
            dudosa = carpeta
    return dudosa, False


def clasificar_fichero(f, cfg):
    """(clase, motivo, agencia, fuerte) de un fichero según su cabecera y su nombre. fuerte: la clase la dice algo
    inequívoco (la usa la propagación por firma: un fichero de clase fuerte no se cambia)."""
    if f.get("p2_de"):
        return "camara", "sonido de la toma P2 %s (va con su vídeo)" % _partes(f["p2_de"])[-1], None, True
    if f.get("error"):
        return "ilegible", "no se puede leer: %s" % str(f["error"])[:120], None, True
    pv = pista_video(f)
    if not pv:
        if canales_audio(f):
            return "audio", "solo tiene audio", None, True
        return "ilegible", "sin pista de vídeo", None, True
    s = f.get("senales") or {}
    nombre_ag = agencia_por_nombre(f, cfg)
    if nombre_ag:
        return "agencia", "nombre de envío de agencia: %s" % nombre_ag, nombre_ag, True
    for donde, texto, agencia in METADATOS_AGENCIA:
        if texto in str(s.get(donde) or "").lower():
            return "agencia", "metadatos de agencia (%s: %s)" % (donde, s.get(donde)), agencia, True
    ruta = f.get("ruta") or ""
    carpeta, seguro = carpeta_de_agencia(ruta, cfg)
    if seguro and f.get("marca_tipo") not in ("internet", "movil"):  # lo bajado de internet o del móvil es de "otros"
        return "agencia", "está en la carpeta «%s»" % carpeta, "carpeta «%s»" % carpeta, True
    if f.get("marca_tipo") == "camara":
        return "camara", "metadatos de cámara: %s" % f.get("marca"), None, True
    if eb.carpeta_tarjeta(ruta) is not None:
        return "camara", "carpeta de tarjeta de cámara", None, True
    if eb.es_fichero_de_camara(ruta, cfg):
        return "camara", "nombre de fichero de cámara", None, True
    programa = (s.get("compania") + " " + s.get("encoder")).lower()
    edicion = next((n for clave, n in EDICION if clave in programa), None)
    if edicion:
        return "editado", "exportado con %s" % edicion, None, True
    if "mainconcept" in str(s.get("handler") or "").lower():
        return "editado", "codificador MainConcept (el de Premiere y Media Encoder)", None, False
    if f.get("marca_tipo") == "movil":
        return "otros", "móvil: %s" % f.get("marca"), None, False
    if f.get("marca_tipo") == "internet":
        return "otros", "descargado de internet: %s" % f.get("marca"), None, False
    if re.match(r"^lavf", str(s.get("encoder") or ""), re.IGNORECASE):
        return "otros", "pasado por ffmpeg (%s): captura, descarga o conversión" % s.get("encoder"), None, False
    return "otros", "sin datos de cámara, de edición ni de agencia", None, False


def clasificar_todo(fichas, cfg):
    """Pone clase, motivo, agencia y fuerte en cada ficha y luego reconoce los envíos renombrados: si una firma técnica
    la tienen al menos FIRMA_MINIMA ficheros con nombre o metadatos de agencia y ninguno de cámara o editado seguro, los
    demás de esa firma (de clase otros o editado dudoso) también son de agencia."""
    unir_p2(fichas)
    for f in fichas:
        f["clase"], f["motivo"], f["agencia"], f["fuerte"] = clasificar_fichero(f, cfg)
    # Solo sirven de muestra de una firma los envíos reconocidos por su nombre o sus metadatos: una carpeta "Agencias"
    # no dice nada de cómo se codificó lo que hay dentro.
    muestra = lambda f: f["clase"] == "agencia" and not str(f.get("agencia") or "").startswith("carpeta «")
    por_firma = defaultdict(list)
    for f in fichas:
        if f["clase"] in ("agencia",) + DENTRO and not f.get("p2_de"):
            por_firma[firma(f)].append(f)
    for f in fichas:
        if f.get("p2_de"):
            continue
        carpeta, seguro = carpeta_de_agencia(f["ruta"], cfg)
        if carpeta and f["clase"] in ("editado", "otros"):
            f["revisar"] = "está en la carpeta «%s», que nombra una agencia: ¿envío de agencia?" % carpeta
    for fs in por_firma.values():
        ag = [f for f in fs if muestra(f)]
        contra = [f for f in fs if f["clase"] in ("camara", "editado") and f["fuerte"]]
        if len(ag) < FIRMA_MINIMA or contra:
            continue
        agencia = Counter(f["agencia"] for f in ag).most_common(1)[0][0]
        for f in fs:
            if f["clase"] != "agencia":
                f["clase"], f["agencia"], f["fuerte"] = "agencia", agencia, False
                f["motivo"] = "nombre cambiado, pero la misma firma técnica que %d envíos de %s (p. ej. %s)" % (
                    len(ag), agencia, _partes(ag[0]["ruta"])[-1])
    # Casi la misma firma (todo menos el handler, que cambia con el programa que escribe el fichero): puede ser un envío
    # pasado por otro programa o una pieza propia exportada igual. Se queda dentro, marcado para revisar en el informe.
    sin_handler = lambda f: firma(f)[:1] + firma(f)[2:]
    envios = defaultdict(list)
    for f in fichas:
        if muestra(f) and f["fuerte"]:
            envios[sin_handler(f)].append(f)
    for f in fichas:
        ag = envios.get(sin_handler(f)) if f["clase"] in DENTRO and not f["fuerte"] else None
        if ag and len(ag) >= FIRMA_MINIMA and not f.get("revisar"):
            f["revisar"] = "técnicamente casi igual que %d envíos de %s (p. ej. %s): ¿envío de agencia?" % (
                len(ag), ag[0]["agencia"], _partes(ag[0]["ruta"])[-1])
    return fichas


# ---------------------------------------------------------------------------
# Reparto en brutos
# ---------------------------------------------------------------------------

def carpeta_compactar(ruta):
    """Índice de la carpeta más alta con COMPACTAR en el nombre dentro de la ruta (de las carpetas), o None."""
    carpetas = _partes(ruta)[:-1]
    return next((i for i, p in enumerate(carpetas) if "compactar" in p.lower()), None)


def nombre_sin_compactar(nombre):
    t = re.sub(r"compactar", " ", nombre, flags=re.IGNORECASE)
    t = re.sub(r"\s+", " ", t).strip(" -_.")
    return t


def carpeta_con_nombre(carpetas):
    """De la carpeta de un fichero hacia arriba, la primera que dice algo (no CLIP, VIDEO, DCIM...): (índice, nombre)."""
    for i in range(len(carpetas) - 1, -1, -1):
        n = carpetas[i].lower()
        if re.fullmatch(r"(19|20)\d\d", n) or (n not in GENERICAS and not re.fullmatch(GENERICA_REGEX, n)):
            return i, carpetas[i]
    return None, None


def _orden(f):
    return (fecha_grabacion(f) or f.get("modificado") or "9999", str(f.get("timecode") or ""), _base(f["ruta"]).lower())


def _juntar(*partes):
    return "\\".join(p for p in partes if p)


def quitar_duplicados(fichas):
    """El mismo fichero copiado dos veces se exporta una sola vez: mismo tamaño, misma duración y, además, el mismo
    nombre o la misma fecha de grabación y timecode (el XDCAM es de bitrate fijo: dos tomas distintas de la misma
    duración pueden pesar lo mismo). Se queda el de una carpeta COMPACTAR si lo hay; si no, el primero por ruta. Los
    demás se marcan duplicado_de. Devuelve cuántos."""
    grupos = defaultdict(list)
    for f in fichas:
        if f["clase"] in DENTRO and f.get("bytes") and not f.get("p2_de"):
            grupos[(f["bytes"], round(float(f.get("duracion") or 0), 1))].append(f)
    mismo = lambda a, b: (_partes(a["ruta"])[-1].lower() == _partes(b["ruta"])[-1].lower()
                          or bool(fecha_grabacion(a)) and (fecha_grabacion(a), a.get("timecode")) == (fecha_grabacion(b), b.get("timecode")))
    n = 0
    for fs in grupos.values():
        fs.sort(key=lambda f: (carpeta_compactar(f["ruta"]) is None, f["ruta"].lower()))
        for i, f in enumerate(fs):
            original = next((g for g in fs[:i] if not g.get("duplicado_de") and mismo(g, f)), None)
            if original:
                f["duplicado_de"] = original["ruta"]
                n += 1
    return n


def planificar(fichas, etiqueta="DISCO"):
    """Brutos a exportar y lo que se queda fuera. Devuelve {"brutos": [...], "fuera": [...]}; cada bruto:
    {"nombre" (único: carpeta de salida y nombre), "base" (nombre del fichero), "carpeta_salida", "tipo" (compactar |
    carpeta | suelto), "proyecto" (carpeta de primer nivel), "ficheros" (rutas en orden), "segundos", "clases"}.
    Cada ficha queda con "bruto" (su nombre) o "fuera" (por qué no entra)."""
    quitar_duplicados(fichas)
    grupos = {}  # clave -> {"tipo", "carpeta_salida", "base", "ficheros"}
    for f in sorted(fichas, key=lambda f: f["ruta"].lower()):
        if f.get("p2_de"):
            continue
        if f["clase"] not in DENTRO:
            f["fuera"] = CLASES[f["clase"]]
            continue
        if f.get("duplicado_de"):
            f["fuera"] = "duplicado de %s" % f["duplicado_de"]
            continue
        partes = _partes(f["ruta"])
        carpetas = partes[:-1]
        i = carpeta_compactar(f["ruta"])
        if i is not None:
            clave = ("compactar", tuple(carpetas[:i + 1]))
            g = grupos.setdefault(clave, {"tipo": "compactar", "carpeta_salida": _juntar(*carpetas[:i]),
                                          "base": nombre_sin_compactar(carpetas[i]) or (carpetas[i - 1] if i else etiqueta)})
        elif f["clase"] == "camara":
            j, nombre = carpeta_con_nombre(carpetas)
            clave = ("carpeta", tuple(carpetas))
            g = grupos.setdefault(clave, {"tipo": "carpeta", "carpeta_salida": _juntar(*carpetas[:j]) if j is not None else "",
                                          "base": nombre or etiqueta})
        else:
            clave = ("suelto", f["ruta"])
            g = grupos.setdefault(clave, {"tipo": "suelto", "carpeta_salida": _juntar(*carpetas), "base": _base(f["ruta"])})
        g.setdefault("ficheros", []).append(f)
    brutos, usados = [], set()
    for clave in sorted(grupos, key=lambda k: (grupos[k]["carpeta_salida"].lower(), grupos[k]["base"].lower())):
        g = grupos[clave]
        fs = sorted(g["ficheros"], key=_orden)
        base = eb.nombre_seguro(g["base"], 80)
        nombre, k = _juntar(g["carpeta_salida"], base), 2
        while nombre.lower() in usados:
            base = eb.nombre_seguro("%s (%d)" % (g["base"], k), 80)
            nombre, k = _juntar(g["carpeta_salida"], base), k + 1
        usados.add(nombre.lower())
        partes = _partes(g["carpeta_salida"])
        b = {"nombre": nombre, "base": base, "carpeta_salida": g["carpeta_salida"], "tipo": g["tipo"],
             "proyecto": partes[0] if partes else (_partes(fs[0]["ruta"])[0] if len(_partes(fs[0]["ruta"])) > 1 else "SIN_PROYECTO"),
             "ficheros": [f["ruta"] for f in fs], "segundos": round(sum(float(f.get("duracion") or 0) for f in fs), 2),
             "clases": dict(Counter(f["clase"] for f in fs)), "pistas": max((canales_audio(f) for f in fs), default=0),
             "copia": all(es_xdcam(f) for f in fs)}
        brutos.append(b)
        for f in fs:
            f["bruto"] = nombre
    por_ruta = {f["ruta"]: f for f in fichas}
    for f in fichas:
        video = por_ruta.get(f.get("p2_de"))
        if video is not None:
            f["bruto"], f["fuera"] = video.get("bruto"), video.get("fuera")
    fuera = [{"ruta": f["ruta"], "clase": f["clase"], "motivo": f.get("motivo"), "agencia": f.get("agencia"), "fuera": f["fuera"]}
             for f in fichas if f.get("fuera") and not f.get("p2_de")]
    return {"brutos": brutos, "fuera": fuera}


def es_xdcam(f):
    """¿Ya está en XDCAM HD422 1080i50 (se copia sin recomprimir)?"""
    pv = pista_video(f) or {}
    x = eb.XDCAM_HD50
    return (pv.get("codec"), pv.get("ancho"), pv.get("alto"), pv.get("fps"), pv.get("pix_fmt")) == \
        (x["codec"], x["ancho"], x["alto"], x["fps"], x["pix_fmt"])


# ---------------------------------------------------------------------------
# Del plan al motor de exportación
# ---------------------------------------------------------------------------

def clip_de(f, bruto):
    """El clip que espera exportar_brutos.exportar_proyecto, de un fichero suelto."""
    pv = pista_video(f) or {}
    return {"nombre": _base(f["ruta"]), "ficheros": [f["ruta"]] + list(f.get("audios") or []), "fichero_video": f["ruta"], "duracion": f.get("duracion"),
            "num_audio": canales_audio(f), "clave": f["ruta"], "bytes": f.get("bytes") or 0, "codec_video": pv.get("codec"),
            "resolucion": "%sx%s" % (pv.get("ancho"), pv.get("alto")) if pv.get("ancho") else None, "timecode": f.get("timecode"),
            "fecha_grabacion": fecha_grabacion(f), "proyectos": [bruto["proyecto"]], "fichero_origen": f["ruta"],
            "origen_clase": f.get("clase"), "origen_motivo": f.get("motivo"), "origen_texto": CLASES.get(f.get("clase"), "")}


def cargar_plan(carpeta_analisis):
    return json.loads((Path(carpeta_analisis) / FICHERO_PLAN).read_text(encoding="utf-8"))


def filas_exportacion(plan):
    """Las filas de la cola de la página Exportar (como diagnostico_avid.resumen_exportacion). En "base" va la ruta de
    salida en una línea (carpeta - subcarpeta - nombre): la ventana comprueba que no se repita, y dos carpetas distintas
    pueden tener un bruto con el mismo nombre."""
    plano = lambda n: " - ".join(p.strip(" .") for p in _partes(n))
    return [{"nombre": b["nombre"], "base": plano(b["nombre"]), "tipo": b["tipo"], "proyecto": b["proyecto"], "segundos": b["segundos"],
             "pistas": b["pistas"], "clips": len(b["ficheros"])} for b in plan["brutos"]]


def ya_hecho(previo, destino, firma_):
    """Un bruto de una exportación anterior se salta si terminó entero, su MXF sigue ahí con el mismo tamaño y tiene los
    mismos clips y opciones (la firma)."""
    if not eb.exportado_entero(previo) or not previo.get("fichero") or previo.get("firma") != firma_:
        return False
    mxf = Path(destino) / previo["fichero"]
    return mxf.exists() and mxf.stat().st_size == previo.get("bytes")


def carpeta_destino(brutos, carpeta_salida, base):
    """Dónde va un bruto: la carpeta de brutos más las carpetas del disco (sin letras de unidad ni "..", para no salir
    nunca de la carpeta de brutos). Si la ruta quedara demasiado larga para Windows (260 caracteres, contando los
    ficheros temporales), las carpetas van en una sola, con los nombres unidos por " - " y recortada."""
    brutos = Path(brutos)
    partes = [p.strip(" .") for p in _partes(carpeta_salida) if p != ".." and not re.fullmatch(r"[A-Za-z]:|\?", p)]
    partes = [eb.nombre_seguro(p, 120) for p in partes if p]
    destino = brutos.joinpath(*partes) if partes else brutos
    if partes and len(str(destino)) + len(base) + 50 > 240:
        largo = max(20, 190 - len(str(brutos)) - len(base))
        plano = " - ".join(partes)
        if len(plano) > largo:  # se queda el final (lo más concreto), desde el principio de una carpeta si se puede
            plano = plano[-largo:]
            plano = plano.split(" - ", 1)[1] if " - " in plano[:-10] else plano
        destino = brutos / eb.nombre_seguro(plano.strip(" -"), largo)
        LOG.warning("Ruta demasiado larga para %s: va en %s", base, destino)
    return destino


def exportar(carpeta_analisis, origen, brutos, ffmpeg, ffprobe, progreso, cfg, solo_brutos=None, evento=None):
    """Exporta los brutos del plan de un análisis de carpetas. brutos_resultado.json (en la carpeta de brutos) se
    reescribe tras cada bruto y al relanzar se saltan los ya hechos. solo_brutos: nombres marcados en la cola (None =
    todos). Devuelve la lista de resultados; si se pulsa Detener, los terminados hasta ahí."""
    datos = cargar_plan(carpeta_analisis)
    fichas = {f["ruta"]: f for f in datos["fichas"]}
    plan = datos["plan"]
    brutos = Path(brutos)
    brutos.mkdir(parents=True, exist_ok=True)
    ruta_json = brutos / "brutos_resultado.json"
    previos = {}
    if ruta_json.exists():
        try:
            previos = {r["proyecto"]: r for r in json.loads(ruta_json.read_text(encoding="utf-8"))}
        except Exception as e:
            LOG.warning("brutos_resultado.json anterior ilegible (%s); se exporta todo", e)
    lista = [b for b in plan["brutos"] if solo_brutos is None or b["nombre"] in set(solo_brutos)]
    cfg = dict(cfg)
    mxf_por_ruta = fichas
    resultados = []
    LOG.info("Carpetas de vídeo: %d brutos previstos", len(lista))

    def guardar():  # los de exportaciones anteriores que no se han rehecho esta vez se conservan
        hechos = {r["proyecto"] for r in resultados}
        otros = [r for p, r in previos.items() if p not in hechos]
        ruta_json.write_text(json.dumps(otros + resultados, ensure_ascii=False, indent=1), encoding="utf-8")

    for n, b in enumerate(lista, 1):
        etiqueta = "%d/%d" % (n, len(lista))
        destino = carpeta_destino(brutos, b["carpeta_salida"], b["base"])
        cs = [clip_de(fichas[r], b) for r in b["ficheros"] if r in fichas]
        try:
            if eb.PARAR.is_set():
                raise eb.Detenido()
            eb.comprobar_origen(origen)
            destino.mkdir(parents=True, exist_ok=True)
            if ya_hecho(previos.get(b["nombre"]), destino, eb.firma_bruto(cs, cfg)):
                res = dict(previos[b["nombre"]], reanudado=True)
                progreso("Bruto %s: %s ya estaba exportado, se salta" % (etiqueta, b["nombre"]))
                if evento:
                    evento({"bruto": b["nombre"], "estado": "reanudado", "resultado": res})
            else:
                res = eb.exportar_proyecto(b["nombre"], cs, mxf_por_ruta, origen, destino, ffmpeg, ffprobe, progreso, cfg,
                                           etiqueta=etiqueta, base_fichero=b["base"], ordenado=True, evento=evento,
                                           documentos=b["tipo"] != "suelto")
                res["reanudado"] = False
            res.update({"proyecto_avid": b["proyecto"], "tipo": b["tipo"], "carpeta_salida": b["carpeta_salida"],
                        "contenido": "%d ficheros" % len(cs)})
        except eb.Detenido as e:
            progreso("%s Terminados: %d de %d brutos. Al relanzar con las mismas carpetas sigue por %s."
                     % (e if isinstance(e, eb.OrigenPerdido) else "Exportación detenida.", len(resultados), len(lista), b["nombre"]))
            guardar()
            if isinstance(e, eb.OrigenPerdido):
                raise
            return resultados
        resultados.append(res)
        guardar()
    return resultados


# ---------------------------------------------------------------------------
# Informe (solo texto)
# ---------------------------------------------------------------------------

def _hms(s):
    s = int(round(float(s or 0)))
    return "%d:%02d:%02d" % (s // 3600, s // 60 % 60, s % 60)


COLUMNAS_CSV = ["ruta", "clase", "motivo", "agencia", "bruto", "fuera", "revisar", "duracion", "bytes", "codec", "perfil", "resolucion", "fps",
                "barrido", "audio", "timecode", "fecha_grabacion", "encoder", "compania", "handler"]


def fila_csv(f):
    pv = pista_video(f) or {}
    s = f.get("senales") or {}
    return {"ruta": f["ruta"], "clase": CLASES.get(f.get("clase"), f.get("clase")), "motivo": f.get("motivo"), "agencia": f.get("agencia"),
            "bruto": f.get("bruto"), "fuera": f.get("fuera"), "revisar": f.get("revisar"), "duracion": _hms(f.get("duracion")), "bytes": f.get("bytes"),
            "codec": pv.get("codec"), "perfil": pv.get("perfil"), "resolucion": "%sx%s" % (pv.get("ancho"), pv.get("alto")) if pv else "",
            "fps": pv.get("fps"), "barrido": pv.get("field_order"), "audio": canales_audio(f), "timecode": f.get("timecode"),
            "fecha_grabacion": fecha_grabacion(f), "encoder": s.get("encoder"), "compania": s.get("compania"), "handler": s.get("handler")}


def escribir_csv(fichas, ruta):
    with open(ruta, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNAS_CSV, delimiter=";")
        w.writeheader()
        w.writerows(fila_csv(f) for f in fichas)


def resumen(origen, fichas, plan, ignorados, parcial=None):
    """resumen.json de un análisis de carpetas (con modo = carpetas para que la ventana lo distinga)."""
    import diagnostico_avid as da
    todas, fichas = fichas, [f for f in fichas if not f.get("p2_de")]  # el sonido de una toma P2 no cuenta como otro clip
    clases = Counter(f["clase"] for f in fichas)
    seg = Counter()
    for f in fichas:
        seg[f["clase"]] += float(f.get("duracion") or 0)
    dentro = [f for f in fichas if f.get("bruto")]
    r = {"modo": "carpetas", "origen": str(origen), "fecha": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "version": da.VERSION,
         "build": da.BUILD, "videos": len(fichas), "ignorados": ignorados, "clases": dict(clases),
         "segundos_por_clase": {k: round(v, 1) for k, v in seg.items()}, "brutos_previstos": len(plan["brutos"]),
         "duplicados": sum(1 for f in fichas if f.get("duplicado_de")),
         "proyectos": len({b["proyecto"] for b in plan["brutos"]}), "clips_fisicos": len(fichas),
         "segundos_media": round(sum(float(f.get("duracion") or 0) for f in dentro), 1),
         "gb_media": round(sum(f.get("bytes") or 0 for f in todas) / 1e9, 2), "bins": 0, "avisos": []}
    if parcial:
        r["parcial"] = parcial
    if clases.get("agencia"):
        r["avisos"].append({"nivel": "info", "texto": "%d envíos de agencia se quedan fuera de los brutos (lista en el informe)."
                            % clases["agencia"]})
    dudas = sum(1 for f in fichas if f.get("revisar") and f.get("bruto"))
    if dudas:
        r["avisos"].append({"nivel": "aviso", "texto": "%d ficheros entran en los brutos pero se parecen a los envíos de agencia: "
                            "míralos en el informe (Para revisar)." % dudas})
    if clases.get("ilegible"):
        r["avisos"].append({"nivel": "aviso", "texto": "%d ficheros no se pueden leer." % clases["ilegible"]})
    return r


def informe_html(r, fichas, plan, destino):
    e = lambda t: html.escape(str(t if t is not None else ""))
    h = ["<!doctype html><html lang='es'><head><meta charset='utf-8'><title>Carpetas de vídeo · %s</title><style>" % e(r["origen"]),
         "body{font:14px system-ui,sans-serif;margin:24px;color:#1d2330}h1{font-size:22px}h2{font-size:17px;margin-top:28px}"
         "table{border-collapse:collapse;width:100%;font-size:13px}td,th{border-bottom:1px solid #e3e6eb;padding:4px 8px;text-align:left;"
         "vertical-align:top}th{background:#f3f5f8}.n{text-align:right}.s{color:#6b7280}.ag{color:#9b1c1c}</style></head><body>",
         "<h1>Disco de carpetas de vídeo</h1><p class='s'>%s · %s · DiagnosticoAvid %s</p>" % (e(r["origen"]), e(r["fecha"]), e(r["version"]))]
    for a in r.get("avisos") or []:
        h.append("<p>%s</p>" % e(a["texto"]))
    h.append("<h2>Qué hay</h2><table><tr><th>Clase</th><th class='n'>Ficheros</th><th class='n'>Duración</th><th>Qué se hace</th></tr>")
    que = {"camara": "dentro: un bruto por carpeta (o por carpeta COMPACTAR)", "editado": "dentro: un MXF por fichero",
           "otros": "dentro: un MXF por fichero", "agencia": "FUERA", "audio": "fuera", "ilegible": "fuera"}
    for k in CLASES:
        if r["clases"].get(k):
            h.append("<tr><td>%s</td><td class='n'>%d</td><td class='n'>%s</td><td>%s</td></tr>"
                     % (e(CLASES[k]), r["clases"][k], _hms(r["segundos_por_clase"].get(k)), e(que[k])))
    h.append("</table><p class='s'>%d duplicados (mismo tamaño y duración) se exportan una sola vez. %d ficheros de sistema (._, "
             ".DS_Store) no se miran.</p>" % (r["duplicados"], r["ignorados"]))
    h.append("<h2>Brutos previstos (%d)</h2><table><tr><th>Bruto</th><th>Tipo</th><th class='n'>Ficheros</th><th class='n'>Duración</th>"
             "<th>Formato</th></tr>" % len(plan["brutos"]))
    tipos = {"compactar": "carpeta COMPACTAR", "carpeta": "clips de cámara de la carpeta", "suelto": "fichero suelto"}
    for b in plan["brutos"]:
        h.append("<tr><td>%s.mxf</td><td>%s</td><td class='n'>%d</td><td class='n'>%s</td><td>%s</td></tr>"
                 % (e(b["nombre"]), e(tipos[b["tipo"]]), len(b["ficheros"]), _hms(b["segundos"]),
                    "ya es XDCAM HD422: se copia" if b.get("copia") else "se convierte a XDCAM HD422"))
    h.append("</table>")
    dudas = [f for f in fichas if f.get("revisar") and f.get("bruto")]
    if dudas:
        h.append("<h2>Para revisar (%d)</h2><p class='s'>Entran en los brutos, pero se parecen a los envíos de agencia de este "
                 "disco. Si son de agencia, desmárcalos en la cola de Exportar.</p><table><tr><th>Fichero</th><th>Bruto</th>"
                 "<th>Por qué</th></tr>" % len(dudas))
        for f in sorted(dudas, key=lambda f: f["ruta"].lower()):
            h.append("<tr><td>%s</td><td>%s</td><td class='s'>%s</td></tr>" % (e(f["ruta"]), e(f["bruto"]), e(f["revisar"])))
        h.append("</table>")
    fuera = [f for f in fichas if f.get("fuera")]
    if fuera:
        h.append("<h2>Fuera de los brutos (%d)</h2><table><tr><th>Fichero</th><th>Por qué</th><th>Motivo</th></tr>" % len(fuera))
        for f in sorted(fuera, key=lambda f: (f["clase"] != "agencia", f["ruta"].lower())):
            h.append("<tr><td>%s</td><td class='%s'>%s</td><td class='s'>%s</td></tr>"
                     % (e(f["ruta"]), "ag" if f["clase"] == "agencia" else "", e(f["fuera"]), e(f.get("motivo"))))
        h.append("</table>")
    h.append("<h2>Todos los ficheros</h2><p class='s'>En carpetas.csv (se abre con Excel): clase, motivo y bruto de cada fichero.</p>")
    h.append("</body></html>")
    (Path(destino) / "informe.html").write_text("\n".join(h), encoding="utf-8")
