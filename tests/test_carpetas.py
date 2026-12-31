"""Discos de carpetas de vídeo sin Avid (carpetas_video.py): clase de cada fichero, reparto en brutos y, con ffmpeg,
el análisis y la exportación de un disco pequeño de principio a fin."""

import json
import shutil
import zlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import carpetas_video as cv  # noqa: E402
import exportar_brutos as eb  # noqa: E402

CFG = json.loads(json.dumps(eb.CONFIG_DEFECTO))


def ficha(ruta, encoder="", handler="", compania="", codec="h264", perfil="High", ancho=1920, alto=1080, fps="25/1",
          campo=None, audio=(("aac", 2),), dur=60.0, bytes_=None, creado="", marca=None, marca_tipo=None, error=None):
    pistas = [{"tipo": "video", "codec": codec, "perfil": perfil, "ancho": ancho, "alto": alto, "fps": fps, "pix_fmt": "yuv420p",
               "field_order": campo, "duracion": dur}] if codec else []
    pistas += [{"tipo": "audio", "codec": c, "canales": n, "duracion": dur} for c, n in audio]
    return {"ruta": ruta, "nombre": ruta.split("\\")[-1], "bytes": bytes_ or int(dur * 1e6) + zlib.crc32(ruta.encode()) % 99991, "modificado": "2024-01-01 10:00:00",
            "duracion": dur, "pistas": pistas, "marca": marca, "marca_tipo": marca_tipo, "error": error, "timecode": None,
            "senales": {"encoder": encoder, "handler": handler, "compania": compania, "creado": creado}}


def clase(f):
    return cv.clasificar_fichero(f, CFG)[0]


class Clases(unittest.TestCase):
    def test_agencias_por_nombre_y_metadatos(self):
        self.assertEqual(clase(ficha(r"A\2023-01-01T213049Z_2_LWD1234567890RP1_RTRWNEV_C_1-BRAZIL.MP4")), "agencia")
        self.assertEqual(clase(ficha(r"A\PROMESA.MP4", handler="Thomson Reuters World News Express", marca="Sony", marca_tipo="camara")),
                         "agencia")  # el metadato de agencia manda sobre la cámara con la que grabaron
        self.assertEqual(clase(ficha(r"A\0a1b2c3d-1111-2222-3333-444455556666-hd-pal.mp4")), "agencia")
        self.assertEqual(clase(ficha(r"A\1234567_0123456789abcdef0123456789abcdef_1080i50ESSENCE.mp4")), "agencia")
        self.assertEqual(clase(ficha(r"A\4345668_1080i50ESSENCE.mp4")), "agencia")
        self.assertEqual(clase(ficha(r"A\2019_21051234-compressed-1-Chile_protests.mp4")), "agencia")
        self.assertEqual(clase(ficha(r"A\Ap protestas 2019.mpg", codec="mpeg2video", ancho=720, alto=576)), "agencia")
        self.assertEqual(clase(ficha(r"A\Protesta AFP.mp4")), "agencia")
        self.assertEqual(clase(ficha(r"A\x.mp4", encoder="Elemental H.264", handler="ETI ISO Video Media Handler")), "agencia")

    def test_camara_editado_otros(self):
        self.assertEqual(clase(ficha(r"B\C0001.MP4")), "camara")
        self.assertEqual(clase(ficha(r"B\AA706401.MXF", compania="CANON XF305 1.00", marca="CANON XF305", marca_tipo="camara")), "camara")
        self.assertEqual(clase(ficha(r"B\DJI_20240101.MP4", encoder="DJI OsmoPocket3", marca="DJI", marca_tipo="camara")), "camara")
        self.assertEqual(clase(ficha(r"B\pieza.mxf", compania="Adobe Inc. Premiere Pro 24.5.0")), "editado")
        self.assertEqual(clase(ficha(r"B\pieza2.mxf", compania="AVID TRMG 3.01")), "editado")
        self.assertEqual(clase(ficha(r"B\pieza3.mp4", encoder="AVC Coding", handler="Mainconcept Video Media Handler")), "editado")
        self.assertEqual(clase(ficha(r"B\IMG_1234.mov", marca="Apple iPhone", marca_tipo="movil")), "otros")
        self.assertEqual(clase(ficha(r"B\captura.mp4", encoder="Lavf58.29.100", handler="VideoHandler", fps="60/1")), "otros")
        self.assertEqual(clase(ficha(r"B\musica.mp3", codec=None)), "audio")
        self.assertEqual(clase(ficha(r"B\roto.mp4", error="moov atom not found")), "ilegible")

    def test_renombrados_por_firma(self):
        """Los envíos que alguien renombró a mano se reconocen por la firma de los que conservan el nombre; las piezas de
        Premiere con el mismo codificador no, porque van en perfil High y los envíos en Main."""
        mc = dict(encoder="AVC Coding", handler="Mainconcept Video Media Handler", perfil="Main", audio=(("aac", 2),))
        fs = [ficha(r"A\1234567_0123456789abcdef0123456789abcdef_1080i50ESSENCE.mp4", **mc),
              ficha(r"A\7654321_fedcba9876543210fedcba9876543210_1080i50ESSENCE.mp4", **mc),
              ficha(r"A\PROTESTAS 15-1-22.mp4", **mc),
              ficha(r"B\Calle pieza.mp4", **dict(mc, perfil="High")),
              ficha(r"C\0a1b2c3d-1111-2222-3333-444455556666-hd-pal.mp4", encoder="Lavf58.45.100", handler="VideoHandler"),
              ficha(r"C\0a1b2c3d-1111-2222-3333-444455556667-hd-pal.mp4", encoder="Lavf58.45.100", handler="VideoHandler"),
              ficha(r"C\VON DER LEYEN.mp4", encoder="Lavf58.45.100", handler="VideoHandler"),
              ficha(r"C\captura.mp4", encoder="Lavf58.45.100", handler="VideoHandler", fps="60/1")]
        cv.clasificar_todo(fs, CFG)
        self.assertEqual([f["clase"] for f in fs], ["agencia"] * 3 + ["editado"] + ["agencia"] * 3 + ["otros"])
        self.assertIn("misma firma", fs[2]["motivo"])

    def test_casi_la_misma_firma_queda_dentro_para_revisar(self):
        """Lo que solo cambia en el handler (otro programa que escribe el fichero) no se echa: entra marcado para revisar."""
        afp = dict(encoder="AVC Coding", handler="MP4 Video Media Handler", fps="50/1", campo="progressive",
                   audio=(("aac", 1),) * 4)
        fs = [ficha(r"A\2019_21050855-compressed-1-Protesters.mp4", **afp), ficha(r"A\2019_21051245-compressed-1-Chile.mp4", **afp),
              ficha(r"A\FOSA FRONTERA.mp4", **dict(afp, handler="nablet MP4 Video Media Handler"))]
        cv.clasificar_todo(fs, CFG)
        self.assertEqual(fs[2]["clase"], "otros")
        self.assertIn("envío de agencia", fs[2]["revisar"])
        plan = cv.planificar(fs)
        self.assertEqual([b["nombre"] for b in plan["brutos"]], [r"A\FOSA FRONTERA"])

    def test_firma_con_camara_no_se_propaga(self):
        fs = [ficha(r"A\a Reuters.mp4", encoder="X"), ficha(r"A\b Reuters.mp4", encoder="X"), ficha(r"A\C0001.MP4", encoder="X"),
              ficha(r"A\otro.mp4", encoder="X")]
        cv.clasificar_todo(fs, CFG)
        self.assertEqual([f["clase"] for f in fs], ["agencia", "agencia", "camara", "otros"])


class Reparto(unittest.TestCase):
    def test_reglas(self):
        fs = [ficha(r"Brasil\Pareja\AA706402.MXF", compania="CANON XF305", marca="CANON", marca_tipo="camara", creado="2023-05-01T10:05:00"),
              ficha(r"Brasil\Pareja\AA706401.MXF", compania="CANON XF305", marca="CANON", marca_tipo="camara", creado="2023-05-01T10:00:00"),
              ficha(r"Brasil\Pareja\pieza final.mp4", compania="Adobe Premiere Pro"),
              ficha(r"Brasil\Calle COMPACTAR\C0001.MP4", creado="2023-05-02T09:00:00"),
              ficha(r"Brasil\Calle COMPACTAR\sub\captura.mp4", encoder="Lavf58.29.100", creado="2023-05-01T08:00:00"),
              ficha(r"Brasil\Calle COMPACTAR\Reuters envio.mp4"),
              ficha(r"Brasil\Dron\DJI_0001\CLIP\DJI_0001.MP4"),
              ficha(r"Brasil\AGRUPA\uno.mp4", encoder="Lavf58.29.100"),
              ficha(r"Brasil\AGRUPA\dos.mp4", encoder="Lavf58.29.100"),
              ficha(r"Copia\uno.mp4", encoder="Lavf58.29.100", bytes_=None),
              ficha(r"Chile\Pareja\C0005.MP4")]
        fs[9]["bytes"] = fs[7]["bytes"]  # el mismo fichero copiado en otra carpeta
        fs[8]["bytes"] = fs[7]["bytes"]  # mismo tamaño y duración pero otro nombre y sin fecha: no es copia
        cv.clasificar_todo(fs, CFG)
        plan = cv.planificar(fs, "DISCO")
        por = {b["nombre"]: b for b in plan["brutos"]}
        self.assertEqual(sorted(por), sorted([r"Brasil\Pareja", r"Brasil\Pareja\pieza final", r"Brasil\Calle", r"Brasil\Dron",
                                              r"Brasil\AGRUPA\uno", r"Brasil\AGRUPA\dos", r"Chile\Pareja"]))
        self.assertEqual(por[r"Brasil\Pareja"]["ficheros"], [r"Brasil\Pareja\AA706401.MXF", r"Brasil\Pareja\AA706402.MXF"])
        self.assertEqual(por[r"Brasil\Pareja"]["tipo"], "carpeta")
        self.assertEqual(por[r"Brasil\Calle"]["ficheros"], [r"Brasil\Calle COMPACTAR\sub\captura.mp4", r"Brasil\Calle COMPACTAR\C0001.MP4"])
        self.assertEqual(por[r"Brasil\Calle"]["tipo"], "compactar")
        self.assertEqual(por[r"Brasil\Dron"]["carpeta_salida"], "Brasil")
        fuera = {f["ruta"]: f["fuera"] for f in plan["fuera"]}
        self.assertIn(r"Brasil\Calle COMPACTAR\Reuters envio.mp4", fuera)
        self.assertTrue(fuera[r"Copia\uno.mp4"].startswith("duplicado de"))
        filas = cv.filas_exportacion(plan)
        self.assertEqual(len({f["base"] for f in filas}), len(filas))  # Brasil\Pareja y Chile\Pareja no chocan
        self.assertEqual(eb.validar_nombres([f["base"] for f in filas]), [])

    def test_nombres_repetidos_en_la_misma_carpeta(self):
        fs = [ficha(r"X\Calle COMPACTAR\a.mp4"), ficha(r"X\Calle\C0001.MP4"), ficha(r"X\Calle.mp4", compania="Adobe Premiere")]
        cv.clasificar_todo(fs, CFG)
        nombres = sorted(b["nombre"] for b in cv.planificar(fs)["brutos"])
        self.assertEqual(nombres, [r"X\Calle", r"X\Calle (2)", r"X\Calle (3)"])


class CasosDeUnDiscoGrande(unittest.TestCase):
    """Lo que sale en un disco de trabajo de varios TB: tarjetas P2 entre carpetas, carpetas de agencias, carpetas por año."""

    def test_tarjeta_p2_junta_el_sonido_con_su_video(self):
        v = ficha(r"SUBMARINO\Recursos\CONTENTS\VIDEO\0001AB.MXF", compania="Panasonic", audio=())
        a0 = ficha(r"SUBMARINO\Recursos\CONTENTS\AUDIO\0001AB00.MXF", codec=None, audio=(("pcm_s24le", 1),))
        a1 = ficha(r"SUBMARINO\Recursos\CONTENTS\AUDIO\0001AB01.MXF", codec=None, audio=(("pcm_s24le", 1),))
        otra = ficha(r"SUBMARINO\Recursos\CONTENTS\AUDIO\0002CD00.MXF", codec=None, audio=(("pcm_s24le", 1),))
        fs = [v, a0, a1, otra]
        cv.clasificar_todo(fs, CFG)
        self.assertEqual(v["audios"], [a0["ruta"], a1["ruta"]])
        self.assertEqual(v["clase"], "camara")
        plan = cv.planificar(fs)
        self.assertEqual([(b["nombre"], b["pistas"], b["ficheros"]) for b in plan["brutos"]], [(r"SUBMARINO\Recursos", 2, [v["ruta"]])])
        self.assertEqual(cv.clip_de(v, plan["brutos"][0])["ficheros"], [v["ruta"], a0["ruta"], a1["ruta"]])
        self.assertEqual(a0["bruto"], r"SUBMARINO\Recursos")
        self.assertEqual([x["ruta"] for x in plan["fuera"]], [otra["ruta"]])  # sonido sin su vídeo: solo audio, fuera
        r = cv.resumen("E:\\", fs, plan, 0)
        self.assertEqual((r["videos"], r["duplicados"]), (2, 0))

    def test_carpetas_de_agencias(self):
        fs = [ficha(r"SUBMARINO\Agencias\pieza.mp4"), ficha(r"EFE\FINALES\final 1.mp4"),
              ficha(r"VUELOS\AGENCIAS\x.mp4", encoder="AVC Coding", handler="Mainconcept Video Media Handler"),
              ficha(r"MALVINAS\ISLAS EFE 9-2026\islas.mp4"), ficha(r"TELAM\AGENCIA TELAM ACAMPE\C0001.MP4"),
              ficha(r"TELAM\AGENCIA TELAM ACAMPE\cierre.mp4"), ficha(r"PAPA\PAPA EN ARGENTINA\misa.mp4"),
              ficha(r"SUBMARINO\Agencias\de youtube.mp4", handler="ISO Media file produced by Google Inc.", marca="YouTube",
                    marca_tipo="internet")]
        cv.clasificar_todo(fs, CFG)
        self.assertEqual([f["clase"] for f in fs], ["agencia"] * 3 + ["otros", "camara", "otros", "otros", "otros"])
        self.assertIn("Agencias", fs[7]["revisar"])  # lo bajado de internet entra aunque esté en "Agencias", para revisar
        self.assertIn("Agencias", fs[0]["motivo"])
        self.assertIn("ISLAS EFE", fs[3]["revisar"])
        self.assertIn("AGENCIA TELAM", fs[5]["revisar"])
        self.assertFalse(fs[4].get("revisar") or fs[6].get("revisar"))

    def test_carpeta_de_un_ano_da_nombre_al_bruto(self):
        fs = [ficha(r"CFK\2022\C0001.MP4"), ficha(r"CFK\2022\C0002.MP4"), ficha(r"CFK\2023\C0001.MP4", dur=61)]
        cv.clasificar_todo(fs, CFG)
        plan = cv.planificar(fs)
        self.assertEqual(sorted(b["nombre"] for b in plan["brutos"]), [r"CFK\2022", r"CFK\2023"])


class CarpetaDeSalida(unittest.TestCase):
    def test_nunca_sale_de_la_carpeta_de_brutos(self):
        b = Path(tempfile.gettempdir()) / "brutos"
        for salida in (r"E:\X\..\Y", r"..\..\Windows", r"\\?\C:\Z"):
            d = cv.carpeta_destino(b, salida, "n")
            self.assertTrue(str(d).startswith(str(b)) and ".." not in d.parts and not any(":" in p for p in d.parts[1:]), d)

    def test_ruta_larga_en_una_carpeta(self):
        b = Path(tempfile.gettempdir()) / "brutos"
        d = cv.carpeta_destino(b, "\\".join("Carpeta con un nombre largo %d" % i for i in range(12)), "nombre")
        self.assertEqual(d.parent, b)
        self.assertLess(len(str(d / "nombre.mxf")) + 40, 260)
        self.assertTrue(d.name.startswith("Carpeta") and d.name.endswith("11"))


class TipoDeDisco(unittest.TestCase):
    def f(self, ruta):
        return {"ruta": ruta, "nombre": ruta.split("\\")[-1], "ext": "." + ruta.rsplit(".", 1)[-1].lower()}

    def test_detecta(self):
        sueltos = [self.f(r"A\C0001.MP4"), self.f(r"A\._C0001.MP4"), self.f(r"B\x.mov")]
        self.assertTrue(cv.es_disco_de_videos(sueltos))
        self.assertFalse(cv.es_disco_de_videos(sueltos + [self.f(r"P\P.avp")]))
        self.assertFalse(cv.es_disco_de_videos([self.f(r"Avid MediaFiles\MXF\1\a.mxf"), self.f(r"x.mp4")]))
        self.assertFalse(cv.es_disco_de_videos([self.f(r"T\CONTENTS\VIDEO\0001AB.MXF"), self.f(r"T\CONTENTS\AUDIO\0001AB00.MXF")]))
        # unas pocas tarjetas P2 entre muchas carpetas de vídeo no lo convierten en disco de Avid
        self.assertTrue(cv.es_disco_de_videos(sueltos * 3 + [self.f(r"T\CONTENTS\VIDEO\0001AB.MXF"), self.f(r"T\CONTENTS\AUDIO\0001AB00.MXF")]))
        self.assertFalse(cv.es_disco_de_videos([self.f(r"a.txt")]))
        self.assertTrue(cv.es_disco_de_videos(sueltos + [self.f(r"P\P.avp")], "carpetas"))
        self.assertFalse(cv.es_disco_de_videos(sueltos, "avid"))


FFMPEG = shutil.which("ffmpeg")


@unittest.skipUnless(FFMPEG and shutil.which("ffprobe"), "hace falta ffmpeg")
class DeVerdad(unittest.TestCase):
    """Un disco pequeño de carpetas: análisis (sin Avid) y exportación con el motor de los brutos."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.disco = self.tmp / "disco"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def video(self, rel, creado=None, fps=25, seg=1, extra=()):
        ruta = self.disco / Path(*rel.split("/"))
        ruta.parent.mkdir(parents=True, exist_ok=True)
        cmd = [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=%d:duration=%s" % (fps, seg),
               "-f", "lavfi", "-i", "sine=frequency=440:duration=%s" % seg, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
               "-shortest"]
        if creado:
            cmd += ["-metadata", "creation_time=%s" % creado]
        subprocess.run(cmd + list(extra) + [str(ruta)], check=True)

    def tarjeta_p2(self, carpeta, toma, seg=1):
        """Una toma de tarjeta P2: el vídeo en CONTENTS/VIDEO (sin sonido) y un fichero mono por canal en CONTENTS/AUDIO."""
        base = self.disco / Path(*carpeta.split("/")) / "CONTENTS"
        (base / "VIDEO").mkdir(parents=True, exist_ok=True)
        (base / "AUDIO").mkdir(parents=True, exist_ok=True)
        subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=25", "-t", str(seg),
                        "-c:v", "dnxhd", "-b:v", "120M", "-pix_fmt", "yuv422p", "-f", "mxf_opatom",
                        str(base / "VIDEO" / (toma + ".MXF"))], check=True)
        for canal in range(2):  # P2 es OP-Atom, como la media de Avid: un fichero por pista
            subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=%d:sample_rate=48000" % (440 + 220 * canal),
                            "-t", str(seg), "-c:a", "pcm_s16le", "-f", "mxf_opatom",
                            str(base / "AUDIO" / ("%s%02d.MXF" % (toma, canal)))], check=True)

    def test_analizar_y_exportar(self):
        import diagnostico_avid as da
        self.video("Viaje/Entrevista/C0002.MP4", "2024-03-01T10:05:00")
        self.video("Viaje/Entrevista/C0001.MP4", "2024-03-01T10:00:00")
        self.video("Viaje/Calle COMPACTAR/a.mp4", fps=30)
        self.video("Viaje/Calle COMPACTAR/sub/C0009.MP4")
        self.video("Viaje/pieza.mp4", fps=30, seg=2)
        self.video("Viaje/Agencias/0a1b2c3d-1111-2222-3333-444455556666-hd-pal.mp4")
        self.video("Viaje/Agencias/pieza de agencia.mp4")
        self.tarjeta_p2("Viaje/Tarjeta", "0001AB")
        (self.disco / "Viaje" / "Entrevista" / "._C0001.MP4").write_bytes(b"\0" * 4096)
        informes, brutos = self.tmp / "informes", self.tmp / "brutos"
        informes.mkdir()
        d, z, r = da.ejecutar(self.disco, informes, progreso=lambda m: None, hacer_miniaturas=False, capturas_camara=False, abrir=False,
                              brutos=brutos)
        self.assertEqual(r["modo"], "carpetas")
        self.assertEqual(r["clases"].get("agencia"), 2)
        self.assertEqual(r["ignorados"], 1)
        self.assertTrue((d / "informe.html").exists() and (d / "carpetas.csv").exists())
        hechos = {b["proyecto"]: b for b in r["brutos"]}
        self.assertEqual(sorted(hechos), sorted([r"Viaje\Entrevista", r"Viaje\Calle", r"Viaje\pieza", r"Viaje\Tarjeta"]))
        for b in hechos.values():
            self.assertTrue(b["estado"].startswith(("OK", "AVISO")), b)
        self.assertTrue((brutos / "Viaje" / "Entrevista.mxf").exists())
        self.assertTrue((brutos / "Viaje" / "Entrevista_shotlist.xlsx").exists() or (brutos / "Viaje" / "Entrevista_shotlist.csv").exists())
        self.assertTrue((brutos / "Viaje" / "pieza.mxf").exists())
        # la toma P2 lleva el sonido de sus dos ficheros de AUDIO
        sonido = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                                 "-of", "csv=p=0", str(brutos / "Viaje" / "Tarjeta.mxf")], capture_output=True, text=True).stdout.split()
        self.assertGreaterEqual(len(sonido), 2)
        plan = cv.cargar_plan(d)["plan"]
        self.assertEqual(next(b for b in plan["brutos"] if b["nombre"] == r"Viaje\Tarjeta")["pistas"], 2)
        self.assertFalse([x for x in plan["fuera"] if "AUDIO" in x["ruta"]])
        self.assertFalse(list((brutos / "Viaje").glob("pieza_shotlist*")))  # un fichero suelto no lleva shotlist
        self.assertAlmostEqual(hechos[r"Viaje\Entrevista"]["segundos"], 2.0, delta=0.2)
        # la ventana lo encuentra como el último análisis del disco y la cola de Exportar sale del plan
        self.assertEqual(da.buscar_analisis(informes, self.disco), d)
        self.assertTrue(da.es_analisis_de_carpetas(d))
        cola, _ = da.resumen_exportacion(d, brutos)
        self.assertEqual(len(cola["filas"]), 4)
        # relanzar desde el análisis: lo hecho se salta
        res = da.exportar_desde_analisis(d, brutos, progreso=lambda m: None)
        self.assertTrue(all(x.get("reanudado") for x in res))


if __name__ == "__main__":
    unittest.main()
