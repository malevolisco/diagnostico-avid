# -*- coding: utf-8 -*-
"""
VENTANA DEL PROGRAMA: TRES PÁGINAS AL ESTILO DE DAVINCI RESOLVE
===============================================================

Una sola ventana oscura con una barra de páginas abajo: 1 · Disco (carpetas, proyectos y
análisis), 2 · Montaje (ventana_montaje.PantallaMontaje) y 3 · Exportar (ajustes, cola de
brutos con su avance, espacio y tiempo). Diseño en docs/diseno_interfaz.md.

Todo lo que no es ventana (análisis, montaje, exportación) está en diagnostico_avid.py,
montaje.py y exportar_brutos.py. A lanzar() se le pasa el módulo diagnostico_avid ya
cargado (da) para no importarlo dos veces cuando se ejecuta como programa principal.

Hilos: el análisis y la exportación van en un hilo aparte; sus mensajes y su avance pasan
por una cola que lee la ventana cada 200 ms. Nada toca tkinter fuera del hilo principal.
"""

import contextlib
import json
import os
import queue
import threading
import time
import traceback
import webbrowser
from pathlib import Path

import hoja_inventario as hi
import tema
import ventana_montaje as vm
import ventana_origen as vo

PAGINAS = [("disco", "1 · Disco", "disco"), ("montaje", "2 · Montaje", "montaje"), ("exportar", "3 · Exportar", "exportar")]
ESTADOS = {"empezando": "Empezando", "uniendo": "Uniendo los clips", "comprobando": "Comprobando (ficha y MD5)"}


def texto_estado(ev):
    """Lo que dice la columna Estado de la cola para un evento de avance de la exportación."""
    if ev["estado"] == "convirtiendo":
        total = ev.get("total") or 1
        return "Convirtiendo · clip %d de %d (%d %%)" % (ev.get("clip", 0), total, 100 * ev.get("clip", 0) // total)
    if ev["estado"] in ("terminado", "reanudado"):
        res = ev.get("resultado") or {}
        estado = str(res.get("estado", ""))
        if ev["estado"] == "reanudado":
            return "Ya exportado (se salta)"
        return "Terminado" if estado.startswith("OK") else estado[:60] or "Terminado"
    return ESTADOS.get(ev["estado"], ev["estado"])


def gb(n_bytes):
    return "%.1f GB" % (n_bytes / 1e9) if n_bytes < 10e9 else "%.0f GB" % (n_bytes / 1e9)


def texto_calidad(res):
    """Columna Comprobación: "Conforme · MD5", "NO CONFORME" o "—"."""
    if not res:
        return "—"
    if str(res.get("estado", "")).startswith("INCOMPLETO"):
        return "INCOMPLETO"
    if res.get("conforme") is False:
        return "NO CONFORME"
    partes = (["Conforme"] if res.get("conforme") else []) + (["MD5"] if res.get("md5") else [])
    return " · ".join(partes) or ("Hecho" if str(res.get("estado", "")).startswith("OK") else "—")


def resumen_disco(lista):
    """'7 proyectos · 2 carpetas sin Avid · 11 bins · último cambio 15/09/2021' a partir de listar_proyectos. La fecha
    es la del último bin (la de una carpeta cambia con cualquier copia)."""
    if not lista:
        return "No hay proyectos de Avid ni carpetas en esta carpeta."
    carpetas = [p for p in lista if p.get("sin_avid")]
    proyectos = [p for p in lista if p["nombre"] != "(bins sin proyecto)" and not p.get("sin_avid")]
    sueltos = sum(p["bins"] for p in lista if p["nombre"] == "(bins sin proyecto)")
    bins = sum(p["bins"] for p in proyectos)
    partes = ["%d proyecto%s" % (len(proyectos), "" if len(proyectos) == 1 else "s")]
    if carpetas:
        partes.append("%d carpeta%s sin Avid" % (len(carpetas), "" if len(carpetas) == 1 else "s"))
    partes.append("%d bin%s" % (bins, "" if bins == 1 else "s"))
    if sueltos:
        partes.append("%d bin%s sin proyecto" % (sueltos, "" if sueltos == 1 else "s"))
    fechas = sorted(p["modificado"] for p in lista if p.get("modificado") and not p.get("sin_avid"))
    if fechas:
        partes.append("último cambio %s/%s/%s" % (fechas[-1][8:10], fechas[-1][5:7], fechas[-1][:4]))
    return " · ".join(partes)


class App:
    def __init__(self, da):
        import tkinter as tk
        from tkinter import ttk
        self.da, self.tk, self.ttk = da, tk, ttk
        raiz = self.raiz = tk.Tk()
        raiz.title("DiagnosticoAvid — v%s (%s)" % (da.VERSION, da.BUILD))
        # La ventana se abre maximizada, en cualquier pantalla (31/10/2026; antes, 1280x800 salvo en pantallas pequeñas, y
        # en un 1080p el montaje no cabía de ancho). Pensada para un 1080p; al cambiar su tamaño, las páginas se recolocan
        # (al_redimensionar). En un portátil con Windows ampliando al 125-150 % (≈1100x600 útiles), además, modo compacto.
        self.compacto = tema.pantalla_pequena(raiz)
        an, al = raiz.winfo_screenwidth(), raiz.winfo_screenheight()
        raiz.geometry("%dx%d+0+0" % (an - 16, al - 90))
        raiz.minsize(min(900, an - 16), min(520, al - 90))
        try:
            raiz.state("zoomed")  # Windows
        except tk.TclError:
            try:
                raiz.attributes("-zoomed", True)  # Linux
            except tk.TclError:
                pass
        self.tamano_visto, self.disco_estrecha = None, False
        raiz.bind("<Configure>", self.al_redimensionar, add="+")
        self.letras = tema.aplicar(raiz)

        # Las carpetas de la última vez (config_ventana.json): así se encuentran los análisis guardados sin elegirlas otra vez
        guardadas = self.carpetas_guardadas()
        self.origen = tk.StringVar(value=guardadas.get("origen") if existe(guardadas.get("origen") or "\0") else "")
        self.destino = tk.StringVar(value=carpeta_usable(guardadas.get("destino")) or str(Path.home() / "Desktop"))
        self.brutos = tk.StringVar(value=carpeta_usable(guardadas.get("brutos")) or "")
        self.minis = tk.BooleanVar(value=True)
        self.zip_minis = tk.BooleanVar(value=True)
        self.capturas = tk.BooleanVar(value=True)
        self.seguido = tk.BooleanVar(value=False)
        self.cola = queue.Queue()
        self.estado = {"ocupado": None, "cerrar": False, "proyectos": None,
                       "media_extra": [x for x in guardadas.get("otros_origenes") or [] if existe(x)]}  # ocupado: None | "analisis" | "exportacion" | "actualizacion"
        self.pagina = None
        self.montaje = None  # PantallaMontaje
        self.pantalla_origen = None  # PantallaOrigen (pestaña "Origen del material" del montaje)
        self.pestana_montaje = "brutos"
        self.clave_montaje = None
        self.exp = None  # datos de la página Exportar: clave, resumen, cfg, marcados, estados, resultados
        # Proyectos del disco elegido, leídos solos al elegirlo (listar_proyectos): el botón "Elegir proyectos" los reutiliza
        self.vista_disco = {"origen": None, "lista": None, "turno": 0, "leyendo": False}
        # Hoja de inventario (hoja_inventario.py): la dirección del buzón, el gran proyecto de cada disco y lo decidido en ella
        self.hoja = {"cfg": hi.leer_config(self.da.carpeta_base()), "decisiones": {}}
        self.abrir_selector = False  # "Elegir proyectos" pulsado mientras se leían: la lista se abre sola al terminar
        self.espera_disco = None
        self.v_que_hay = None  # ventana del informe preliminar (qué hay en el disco)
        self.cronometro = None

        self.cabecera()
        self.cuerpo = ttk.Frame(raiz, style="Fondo.TFrame")
        self.cuerpo.pack(fill="both", expand=True)
        # Cada página va en un Desplazable: si no cabe en la pantalla, se desplaza en vez de quedar cortada
        self.contenedores = {c: tema.Desplazable(self.cuerpo) for c, _, _ in PAGINAS}
        self.paginas = {c: d.interior for c, d in self.contenedores.items()}
        tema.rueda_para_paginas(raiz, lambda: self.contenedores.get(self.pagina))
        self.pagina_disco()
        self.pagina_exportar()
        self.origen.trace_add("write", lambda *a: self.cambio_carpetas(proyectos=True))
        self.destino.trace_add("write", lambda *a: self.cambio_carpetas())
        self.brutos.trace_add("write", lambda *a: self.cambio_carpetas())
        raiz.protocol("WM_DELETE_WINDOW", self.al_cerrar)
        # El programa en la nube (hoja de inventario): qué hace este PC, cada minuto, y las órdenes que se le mandan
        self.orden_actual, self.ultima_linea, self.ultimo_aviso, self.nube_en_vuelo = None, "", "", False
        raiz.after(5000, self.ciclo_nube)
        # Ajuste de desarrollo, sin botón: crear el disco de prueba (para probar el programa sin un disco real)
        raiz.bind_all("<Control-Shift-KeyPress-D>", self.disco_de_prueba)
        raiz.bind_all("<Control-Shift-KeyPress-d>", self.disco_de_prueba)
        self.escribe("Programa de diagnóstico de discos Avid (solo lectura). pyavb: %s. ffmpeg: %s."
                     % ("OK" if da.PYAVB_OK else "NO INSTALADO", "OK" if da.localizar_ffmpeg()[0] else "no encontrado"))
        self.ir("disco")
        raiz.after(200, self.vaciar_cola)

    # --- estructura ------------------------------------------------------------------------------------------------

    def cabecera(self):
        ttk, da = self.ttk, self.da
        cab = ttk.Frame(self.raiz, style="Cabecera.TFrame", padding=(16, 0))
        cab.pack(side="top", fill="x")
        ttk.Label(cab, text="DiagnosticoAvid", style="Tarjeta.Grande.TLabel").pack(side="left", pady=8)
        # Las páginas, arriba y siempre a la vista (antes, abajo: en un portátil se salían de la pantalla)
        self.barra_paginas = tema.BarraPaginas(cab, PAGINAS, self.ir)
        self.barra_paginas.pack(side="left", padx=(18, 0), fill="y")
        if not self.compacto:
            ttk.Label(cab, text="%s · solo lectura del disco de origen" % da.BUILD, style="Tarjeta.Suave.TLabel").pack(side="left", padx=14)
        # Sin actualización automática al abrir (para la revisión de Ingeniería, oct. 2026): solo se
        # busca una versión nueva si alguien pulsa este botón (aparece solo en el .exe de Windows).
        self.bt_act = ttk.Button(cab, text="Buscar actualización", style="Fantasma.TButton", command=self.buscar_actualizacion)
        if da.puede_actualizarse():
            self.bt_act.pack(side="right")
        self.lbl_trabajo = ttk.Label(cab, text="", style="Tarjeta.Acento.TLabel")
        self.lbl_trabajo.pack(side="right", padx=14)
        self.tk.Frame(self.raiz, bg=tema.BORDE, height=1).pack(side="top", fill="x")

    def ir(self, clave):
        """Cambia de página. Si se sale del montaje con cambios sin guardar, pregunta."""
        from tkinter import messagebox
        if clave == self.pagina:
            return
        if self.pagina == "montaje" and self.pantalla_origen and self.pantalla_origen.cambios:
            r = messagebox.askyesnocancel("Origen sin guardar", "Hay cambios en el origen del material sin guardar. ¿Guardarlos?\n\n"
                                          "Sí: se guardan. No: se descartan. Cancelar: sigues en el montaje.", parent=self.raiz)
            if r is None:
                return
            if r:
                self.pantalla_origen.guardar()  # el montaje se rehace en cuanto pueda (origen_guardado)
            else:
                self.cerrar_montaje()
        if self.pagina == "montaje" and self.montaje and self.montaje.cambios:
            r = messagebox.askyesnocancel("Montaje sin guardar", "Hay cambios en el montaje sin guardar. ¿Guardarlos?\n\n"
                                          "Sí: se guardan. No: se descartan. Cancelar: sigues en el montaje.", parent=self.raiz)
            if r is None:
                return
            if r:
                self.montaje.guardar()
            else:
                self.cerrar_montaje()
        if self.pagina:
            self.contenedores[self.pagina].pack_forget()
        self.pagina = clave
        self.contenedores[clave].pack(fill="both", expand=True)
        self.barra_paginas.marcar(clave)
        if clave == "montaje":
            self.preparar_montaje()
        elif clave == "exportar":
            self.preparar_exportar()
        elif clave == "disco":
            self.pintar_ultimo()

    def ocupar(self, que):
        """que: None (libre), "analisis", "exportacion" o "actualizacion"."""
        self.estado["ocupado"] = que
        textos = {"analisis": "Trabajando… analizando el disco", "exportacion": "Trabajando… exportando brutos",
                  "actualizacion": "Buscando actualización…", "prueba": "Trabajando… creando el disco de prueba"}
        self.lbl_trabajo.configure(text=textos.get(que, ""))
        libre = ["!disabled"] if que is None else ["disabled"]
        for b in (self.bt_analizar, self.bt_proy, self.bt_act, self.bt_que_hay):
            b.state(libre)
        self.bt_parar.state(["!disabled"] if que == "analisis" else ["disabled"])
        self.bt_parar_exp.state(["!disabled"] if que == "exportacion" else ["disabled"])
        if que in ("analisis", "exportacion", "prueba"):
            self.barra.start(12)
        else:
            self.barra.stop()
        if self.montaje:
            self.montaje.bloquear(que is not None)
        if self.pantalla_origen:
            self.pantalla_origen.bloquear(que is not None)
        self.revisar_exportar()

    def escribe(self, txt):
        self.ultima_linea = str(txt).strip().splitlines()[-1][:200] if str(txt).strip() else self.ultima_linea
        self.registro.configure(state="normal")
        self.registro.insert("end", txt + "\n")
        self.registro.see("end")
        self.registro.configure(state="disabled")

    def elegir_carpeta(self, var, titulo):
        from tkinter import filedialog
        if self.estado["ocupado"]:
            return
        var.set(filedialog.askdirectory(title=titulo, parent=self.raiz) or var.get())

    def carpetas_guardadas(self):
        try:
            datos = json.loads((self.da.carpeta_base() / "config_ventana.json").read_text(encoding="utf-8"))
            return datos if isinstance(datos, dict) else {}
        except (OSError, ValueError):
            return {}

    def guardar_carpetas(self):
        """Recuerda las tres carpetas para la próxima vez (config_ventana.json junto al programa; el actualizador lo conserva)."""
        try:
            (self.da.carpeta_base() / "config_ventana.json").write_text(json.dumps(
                {"origen": self.origen.get(), "destino": self.destino.get(), "brutos": self.brutos.get(),
                 "otros_origenes": list(self.estado["media_extra"])},
                ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as e:  # una carpeta sin permiso de escritura: no pasa nada, se eligen otra vez
            self.da.LOG.warning("No se han podido recordar las carpetas: %s", e)

    def cambio_carpetas(self, proyectos=False):
        self.guardar_carpetas()
        self.pintar_hoja()  # el gran proyecto es de cada disco
        if proyectos:
            self.estado["proyectos"] = None
            self.estado["auto"] = False
            self.pintar_proyectos()
            self.programar_vista_disco()
        if self.pagina == "disco":
            self.pintar_ultimo()

    # --- página 1 · Disco ------------------------------------------------------------------------------------------

    def pagina_disco(self):
        ttk = self.ttk
        p = self.paginas["disco"]
        der = self.disco_der = ttk.Frame(p, style="Panel.TFrame", padding=(12, 12) if self.compacto else (18, 18))
        der.pack(side="right", fill="y")
        izq = self.disco_izq = ttk.Frame(p, style="Fondo.TFrame", padding=(14, 10) if self.compacto else (22, 18))
        izq.pack(side="left", fill="both", expand=True)

        t = tema.Tarjeta(izq)
        t.pack(fill="x")
        ttk.Label(t, text="CARPETAS", style="Tarjeta.Seccion.TLabel").grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 6))
        for fila, (texto, var, titulo, ayuda) in enumerate((
                ("Disco de Avid", self.origen, "Disco de Avid", "solo se lee, no se modifica"),
                ("Informe", self.destino, "Carpeta de salida", "otro disco o el escritorio"),
                ("Carpeta de brutos", self.brutos, "Carpeta para los brutos", "un disco con espacio"))):
            ttk.Label(t, text=texto, style="Tarjeta.TLabel", width=16 if self.compacto else 18).grid(row=fila + 1, column=0, sticky="w", pady=4)
            ttk.Entry(t, textvariable=var, width=12 if self.compacto else 20).grid(row=fila + 1, column=1, sticky="ew", pady=4)
            ttk.Button(t, text="Elegir…", command=lambda v=var, tt=titulo: self.elegir_carpeta(v, tt)).grid(row=fila + 1, column=2, padx=(8, 0))
            if not self.compacto:  # en una pantalla pequeña no caben; lo mismo lo dice el título del diálogo
                ttk.Label(t, text=ayuda, style="Tarjeta.Suave.TLabel").grid(row=fila + 1, column=3, sticky="w", padx=(10, 0))
        fila_extra = len(("Disco de Avid", "Informe", "Carpeta de brutos")) + 1
        ttk.Label(t, text="Otros orígenes", style="Tarjeta.TLabel", width=16 if self.compacto else 18).grid(row=fila_extra, column=0, sticky="w", pady=4)
        self.lbl_extra = ttk.Label(t, text="", style="Tarjeta.Suave.TLabel")
        self.lbl_extra.grid(row=fila_extra, column=1, sticky="w", pady=4)
        caja = ttk.Frame(t, style="Cabecera.TFrame")  # mismo fondo que la tarjeta, sin borde
        caja.grid(row=fila_extra, column=2, columnspan=2, sticky="w", padx=(8, 0))
        ttk.Button(caja, text="＋ Añadir origen", command=self.anadir_media).pack(side="left")
        self.bt_quitar_extra = ttk.Button(caja, text="Quitar", style="Fantasma.TButton", command=self.quitar_media)
        self.bt_quitar_extra.pack(side="left", padx=(6, 0))
        self.pintar_media_extra()
        ttk.Label(t, text="Hoja de inventario", style="Tarjeta.TLabel", width=16 if self.compacto else 18).grid(row=fila_extra + 1, column=0, sticky="w", pady=4)
        self.lbl_hoja = ttk.Label(t, text="", style="Tarjeta.Suave.TLabel")
        self.lbl_hoja.grid(row=fila_extra + 1, column=1, sticky="w", pady=4)
        ttk.Button(t, text="Conectar…", command=self.conectar_hoja).grid(row=fila_extra + 1, column=2, sticky="w", padx=(8, 0))
        self.pintar_hoja()
        t.columnconfigure(1, weight=1)

        # Lo que hay en el disco, y al lado el informe preliminar (qué hay en cada carpeta), antes de elegir y analizar
        fila = ttk.Frame(izq, style="Fondo.TFrame")
        fila.pack(fill="x", pady=(12, 0))
        self.lbl_disco = ttk.Label(fila, text="", style="TLabel")
        self.lbl_disco.pack(side="left")
        self.bt_que_hay = ttk.Button(fila, text="⌕  Informe preliminar", style="Preliminar.TButton", command=self.ver_que_hay)
        self.bt_que_hay.pack(side="right")

        fila = ttk.Frame(izq, style="Fondo.TFrame")
        fila.pack(fill="x", pady=(10, 0))
        self.bt_proy = ttk.Button(fila, text="☰  Elegir proyectos: todos", style="Proyectos.TButton", command=self.elegir_proyectos)
        self.bt_proy.pack(side="left")
        self.lbl_proy = ttk.Label(fila, text="", style="Suave.TLabel")
        self.lbl_proy.pack(side="left", padx=12)

        fila = ttk.Frame(izq, style="Fondo.TFrame")
        fila.pack(fill="x", pady=(16, 0))
        self.bt_analizar = ttk.Button(fila, text="Analizar disco", style="Principal.TButton", command=self.iniciar)
        self.bt_analizar.pack(side="left")
        self.bt_parar = ttk.Button(fila, text="■  Detener", style="Detener.TButton", command=self.detener)
        self.bt_parar.pack(side="left", padx=10)
        self.bt_parar.state(["disabled"])  # solo con algo en marcha
        self.bt_avanzadas = ttk.Button(fila, text="Opciones avanzadas ▸", style="Fantasma.TButton", command=self.plegar)
        self.bt_avanzadas.pack(side="right")
        self.avanzadas = ttk.Frame(izq, style="Panel.TFrame", padding=(14, 10))
        for texto, var in (("Miniaturas de cada clip para el informe (más lento; el visor del montaje no las necesita)", self.minis),
                           ("Sin miniaturas, al menos una captura de cada clip de cámara para decidir qué proyectos restaurar", self.capturas),
                           ("Incluir las miniaturas en el zip para enviar (desmarcado: el zip solo lleva texto)", self.zip_minis),
                           ("Analizar y exportar seguido: exporta los brutos sin pasar por Montaje ni Exportar", self.seguido)):
            ttk.Checkbutton(self.avanzadas, text=texto, variable=var, style="Panel.TCheckbutton").pack(anchor="w", pady=1)

        self.barra = ttk.Progressbar(izq, mode="indeterminate")
        self.barra.pack(fill="x", pady=(16, 0))
        self.registro = tema.texto(izq, height=5 if self.compacto else 12, state="disabled")
        self.registro.pack(fill="both", expand=True, pady=(8, 0))

        ancho = 210 if self.compacto else 300  # columna de la derecha, más estrecha en una pantalla pequeña
        t = tema.Tarjeta(der, "Último análisis" if self.compacto else "Último análisis de este disco", width=ancho + 30)
        t.pack(fill="x")
        self.lbl_ultimo = ttk.Label(t, text="", style="Tarjeta.TLabel", wraplength=ancho, justify="left")
        self.lbl_ultimo.pack(anchor="w")
        # media de los bins que no ha salido (análisis de proyectos: se busca por el nombre y en sus carpetas)
        self.lbl_falta = ttk.Label(t, text="", style="Tarjeta.Aviso.TLabel", wraplength=ancho, justify="left")
        self.bt_buscar_todo = ttk.Button(t, text="Buscar en todo el disco…", command=self.buscar_en_todo_el_disco)
        self.falta = None
        self.bt_informe = ttk.Button(t, text="Abrir el informe", command=self.abrir_informe)
        self.bt_informe.pack(anchor="w", pady=(10, 0))
        self.bt_triaje = ttk.Button(t, text="Qué proyectos restaurar", command=self.abrir_triaje)
        self.bt_triaje.pack(anchor="w", pady=(6, 0))
        t = tema.Tarjeta(der, "Siguiente paso")
        t.pack(fill="x", pady=(14, 0))
        self.lbl_siguiente = ttk.Label(t, text="", style="Tarjeta.TLabel", wraplength=ancho, justify="left")
        self.lbl_siguiente.pack(anchor="w")
        self.bt_siguiente = ttk.Button(t, text="Ir a Montaje →", style="Elegido.TButton", command=lambda: self.ir("montaje"))
        self.bt_siguiente.pack(anchor="w", pady=(10, 0))
        self.pintar_proyectos()

    def pintar_media_extra(self):
        extra = self.estado["media_extra"]
        self.lbl_extra.configure(text="; ".join(extra) if extra else "opcional" if self.compacto else "opcional: otro disco o carpeta de Avid")
        self.bt_quitar_extra.state(["!disabled"] if extra else ["disabled"])

    def anadir_media(self):
        from tkinter import filedialog
        if self.estado["ocupado"]:
            return
        carpeta = filedialog.askdirectory(title="Otro disco o carpeta de Avid: sus proyectos y su media (solo se lee)", parent=self.raiz)
        if carpeta and carpeta not in self.estado["media_extra"] and carpeta != self.origen.get():
            self.estado["media_extra"].append(carpeta)
            self.pintar_media_extra()
            self.cambio_carpetas(proyectos=True)  # sus proyectos salen en la lista

    def quitar_media(self):
        if not self.estado["ocupado"] and self.estado["media_extra"]:
            self.estado["media_extra"].pop()
            self.pintar_media_extra()
            self.cambio_carpetas(proyectos=True)

    def plegar(self):
        if self.avanzadas.winfo_ismapped():
            self.avanzadas.pack_forget()
            self.bt_avanzadas.configure(text="Opciones avanzadas ▸")
        else:
            self.avanzadas.pack(fill="x", pady=(12, 0), before=self.barra)
            self.bt_avanzadas.configure(text="Opciones avanzadas ▾")

    # --- tamaño de la ventana ----------------------------------------------------------------------------------------

    def al_redimensionar(self, e):
        """Al cambiar el tamaño de la ventana (o al abrirla), las páginas se recolocan, un momento después de que pare."""
        if e.widget is not self.raiz:
            return
        if getattr(self, "espera_tamano", None):
            self.raiz.after_cancel(self.espera_tamano)
        self.espera_tamano = self.raiz.after(250, self.recolocar)

    def recolocar(self):
        """Disco: el panel de la derecha (último análisis, siguiente paso) pasa abajo si la ventana es estrecha. Montaje: el
        visor y la ficha del clip, al tamaño que quepa (PantallaMontaje.adaptar)."""
        self.espera_tamano = None
        an, al = self.raiz.winfo_width(), self.raiz.winfo_height()
        if an <= 1 or (an, al) == self.tamano_visto:
            return
        self.tamano_visto = (an, al)
        estrecha = an < 1150
        if hasattr(self, "disco_der") and estrecha != getattr(self, "disco_estrecha", False):
            self.disco_estrecha = estrecha
            self.disco_der.pack_forget()
            self.disco_izq.pack_forget()
            if estrecha:
                self.disco_izq.pack(side="top", fill="both", expand=True)
                self.disco_der.pack(side="top", fill="x")
            else:
                self.disco_der.pack(side="right", fill="y")
                self.disco_izq.pack(side="left", fill="both", expand=True)
        if self.montaje:
            self.montaje.adaptar(an, al)

    # --- disco de prueba -------------------------------------------------------------------------------------------

    def carpetas_de_prueba(self):
        """(disco, otro origen, informes, brutos) del disco de prueba, junto al programa."""
        base = self.da.carpeta_base()
        disco = base / "Disco de prueba"
        return disco, Path(str(disco) + "_media2"), base / "Disco de prueba - informes", base / "Disco de prueba - brutos"

    def disco_de_prueba(self, _=None):
        """Ajuste de desarrollo, sin botón (Ctrl+Mayús+D): crea junto al programa un disco de Avid simulado (el de las pruebas automáticas: proyectos, bins, tarjetas, NTSC,
        agencias, efectos, trozos repetidos en DV y en HD, material de dos épocas, rutas con chino...) y deja elegidas sus
        carpetas, para probar Disco, Montaje y Exportar sin un disco real. Nada de él sale del PC."""
        from tkinter import messagebox
        if self.estado["ocupado"]:
            return
        ffmpeg, ffprobe = self.da.localizar_ffmpeg()
        if not ffmpeg:
            return messagebox.showwarning("Falta ffmpeg", "Para crear el disco de prueba hace falta ffmpeg (carpeta bin).", parent=self.raiz)
        disco, media2, informes, brutos = self.carpetas_de_prueba()
        if not messagebox.askyesno(
                "Disco de prueba",
                "Se crea un disco de Avid simulado para probar el programa sin un disco real, en:\n%s\n\n"
                "Lleva varios proyectos con casos difíciles: clips repetidos (en DV y en HD), material de dos épocas, "
                "tarjetas, agencias, efectos de Avid, NTSC y nombres en chino. La imagen es una carta de ajuste y el "
                "sonido, tonos.\n\nOcupa unos 800 MB y tarda unos minutos. Las carpetas de disco, informe y brutos "
                "pasan a ser las de prueba; para volver a un disco real, elígelas otra vez.\n\n¿Crearlo?" % disco,
                parent=self.raiz):
            return
        self.ocupar("prueba")
        da = self.da

        def crear():
            try:
                cdp = da.importar_disco_prueba()
                cdp.crear(disco, ffmpeg, ffprobe, progreso=lambda m: self.cola.put(("log", m)))
                # Los clips capturados sin pista de cámara son dudosos y no entran: en estos dos proyectos, como si se
                # hubiera elegido "Entra" en Origen del material, para ver los trozos repetidos en el montaje
                da.exportar_brutos.guardar_decisiones_origen(brutos, [
                    {"carpeta": "", "bin": "DUPLICADO Bin.avb", "clase": "propio"},
                    {"carpeta": "", "bin": "15 SEPT CENTROAMERICA Bin.avb", "clase": "propio"}])
                informes.mkdir(parents=True, exist_ok=True)
                self.cola.put(("disco_prueba", None))
            except Exception as e:
                da.LOG.exception("No se ha podido crear el disco de prueba")
                self.cola.put(("disco_prueba", str(e)))
        threading.Thread(target=crear, daemon=True).start()

    def al_crear_prueba(self, error):
        from tkinter import messagebox
        self.ocupar(None)
        if error:
            return messagebox.showerror("Disco de prueba", "No se ha podido crear el disco de prueba:\n%s" % error, parent=self.raiz)
        disco, media2, informes, brutos = self.carpetas_de_prueba()
        self.origen.set(str(disco))
        self.destino.set(str(informes))
        self.brutos.set(str(brutos))
        self.estado["media_extra"] = [str(media2)]
        self.pintar_media_extra()
        self.cambio_carpetas(proyectos=True)
        self.escribe("Disco de prueba listo. Pulsa \"Analizar todo el disco\"; luego Montaje y Exportar.")
        messagebox.showinfo("Disco de prueba", "Disco de prueba listo y elegido.\n\nPulsa \"Analizar todo el disco\"; después "
                            "puedes probar Montaje (DUPLICADO tiene trozos repetidos en la papelera) y Exportar.", parent=self.raiz)

    # --- informe preliminar: qué hay en el disco --------------------------------------------------------------------

    def ver_que_hay(self):
        """Informe preliminar: recorre las carpetas del disco y de los otros orígenes y dice qué hay en cada una (proyecto de Avid,
        MOV, MP4, tarjetas, vacía, mezclado), sin abrir ningún fichero. Se lee por detrás; la ventana se rellena al acabar."""
        from tkinter import messagebox
        if not self.origen.get() or not existe(self.origen.get(), carpeta=True):
            return messagebox.showwarning("Falta el disco", "Elige primero el disco o la carpeta de Avid.", parent=self.raiz)
        if self.v_que_hay is not None and self.v_que_hay.winfo_exists():
            self.v_que_hay.destroy()
        origenes = [self.origen.get()] + [x for x in self.estado["media_extra"] if existe(x, carpeta=True)]
        self.v_que_hay = self.ventana_que_hay(origenes)
        da = self.da

        def leer():
            try:
                self.cola.put(("que_hay", (da.que_hay(origenes, progreso=lambda m: self.cola.put(("que_hay_avance", m))), None)))
            except Exception as e:
                self.cola.put(("que_hay", (None, str(e))))
        threading.Thread(target=leer, daemon=True).start()

    def ventana_que_hay(self, origenes):
        tk, ttk = self.tk, self.ttk
        v = tk.Toplevel(self.raiz)
        v.title("Informe preliminar del disco")
        ancho, alto = min(1100, self.raiz.winfo_screenwidth() - 60), min(620, self.raiz.winfo_screenheight() - 100)
        v.geometry("%dx%d" % (ancho, alto))
        v.configure(bg=tema.FONDO)
        v.transient(self.raiz)
        ttk.Label(v, text="Qué hay en cada carpeta de %s (solo se miran nombres y tamaños; no se abre nada). Las carpetas mezcladas "
                         "se abren para ver qué hay dentro." % "; ".join(origenes), style="TLabel", wraplength=ancho - 40,
                  padding=(14, 12, 14, 6)).pack(anchor="w")
        caja = ttk.Frame(v, style="Fondo.TFrame", padding=(14, 0))
        caja.pack(fill="both", expand=True)
        cols = ("que", "ficheros", "tam")
        tv = ttk.Treeview(caja, columns=cols, show="tree headings", selectmode="browse")
        tv.heading("#0", text="CARPETA")
        tv.column("#0", width=int(ancho * 0.3), stretch=True)
        for c, t, w in zip(cols, ("QUÉ HAY", "FICHEROS", "TAMAÑO"), (int(ancho * 0.5), 80, 90)):
            tv.heading(c, text=t)
            tv.column(c, width=w, anchor="w" if c == "que" else "e", stretch=c == "que")
        tv.tag_configure("vacía", foreground=tema.SUAVE)
        tv.tag_configure("sin vídeo", foreground=tema.SUAVE)
        tv.tag_configure("mezclado", foreground=tema.ACENTO)
        tv.tag_configure("Avid", foreground=tema.BIEN)
        sb = ttk.Scrollbar(caja, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=sb.set)
        tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        pie = ttk.Frame(v, style="Fondo.TFrame", padding=14)
        pie.pack(fill="x")
        v.lbl = ttk.Label(pie, text="Leyendo el disco…", style="Suave.TLabel")
        v.lbl.pack(side="left")
        ttk.Button(pie, text="Cerrar", style="Fantasma.TButton", command=v.destroy).pack(side="right")
        v.bt_csv = ttk.Button(pie, text="Guardar como CSV…", command=self.guardar_que_hay)
        v.bt_csv.pack(side="right", padx=6)
        v.bt_csv.state(["disabled"])
        v.tv, v.filas = tv, []
        return v

    def pintar_que_hay(self, filas, error):
        v = self.v_que_hay
        if v is None or not v.winfo_exists():
            return
        if error is not None:
            v.lbl.configure(text="No se ha podido leer el disco: %s" % error, style="Aviso.TLabel")
            return
        v.filas = filas
        varios = len({f["origen"] for f in filas}) > 1
        for f in filas:
            nombre = f["carpeta"] + ("   (%s)" % f["origen"] if varios else "")
            padre = v.tv.insert("", "end", text=nombre, values=(f["texto"], f["ficheros"], self.da._tamano(f["bytes"])), tags=(f["tipo"],),
                                open=f["tipo"] == "mezclado")
            for d in f["dentro"]:
                v.tv.insert(padre, "end", text=d["carpeta"], values=(d["texto"], d["ficheros"], self.da._tamano(d["bytes"])), tags=(d["tipo"],))
        v.lbl.configure(text=self.da.resumen_que_hay(filas), style="TLabel")
        v.bt_csv.state(["!disabled"])

    def guardar_que_hay(self):
        from tkinter import filedialog
        v = self.v_que_hay
        if v is None or not v.winfo_exists() or not v.filas:
            return
        ruta = filedialog.asksaveasfilename(title="Guardar qué hay en el disco", defaultextension=".csv", parent=v,
                                            initialfile="que_hay_en_el_disco.csv", filetypes=[("CSV", "*.csv")])
        if ruta:
            self.da.guardar_que_hay(v.filas, ruta)
            v.lbl.configure(text="Guardado en %s" % ruta, style="Suave.TLabel")

    def programar_vista_disco(self):
        """Medio segundo después de cambiar la carpeta del disco (para no leer a cada letra si se escribe a mano). La
        lista de antes ya no vale (otro disco u otros orígenes): "Elegir proyectos" espera a la nueva."""
        if self.espera_disco:
            self.raiz.after_cancel(self.espera_disco)
        self.vista_disco.update(origen=None, lista=None, leyendo=True)
        self.espera_disco = self.raiz.after(500, self.leer_vista_disco)

    def leer_vista_disco(self):
        """Lee los proyectos del disco por detrás (solo nombres de .avp y .avb: segundos) y los resume en la página Disco."""
        self.espera_disco = None
        origen = self.origen.get()
        if self.espera_disco:
            self.raiz.after_cancel(self.espera_disco)
            self.espera_disco = None
        self.vista_disco.update(origen=None, lista=None, turno=self.vista_disco["turno"] + 1, leyendo=True)
        if not origen or not existe(origen, carpeta=True):
            self.vista_disco["leyendo"] = False
            self.esperar_selector(False)
            self.lbl_disco.configure(text="" if not origen else "Esa carpeta no existe o no se puede abrir.",
                                     style="TLabel" if not origen else "Aviso.TLabel")
            return
        self.lbl_disco.configure(text="Leyendo los proyectos del disco…" + (" La lista se abre sola al terminar." if self.abrir_selector else ""),
                                 style="Suave.TLabel")
        turno, da = self.vista_disco["turno"], self.da

        extras = list(self.estado["media_extra"])

        url, gran = self.hoja["cfg"].get("url"), self.gran_actual()
        self.hoja["decisiones"] = {}

        def leer():
            try:
                self.cola.put(("vista_disco", (turno, origen, listar_todos(da, origen, extras), None)))
            except Exception as e:
                self.cola.put(("vista_disco", (turno, origen, None, str(e))))
            if url and gran:  # lo decidido en la hoja (descartados, HECHOS, merece la pena), si hay conexión
                try:
                    self.cola.put(("hoja_leida", (turno, hi.leer(url, gran), None)))
                except Exception as e:
                    self.cola.put(("hoja_leida", (turno, None, str(e))))
        threading.Thread(target=leer, daemon=True).start()

    def al_leer_disco(self, turno, origen, lista, error):
        if turno != self.vista_disco["turno"]:  # se cambió de disco mientras se leía: vale la lectura nueva
            return
        self.vista_disco["leyendo"] = False
        if error is not None:
            self.esperar_selector(False)
            self.lbl_disco.configure(text="No se han podido leer los proyectos: %s" % error, style="Aviso.TLabel")
            return
        self.vista_disco.update(origen=origen, lista=lista)
        self.lbl_disco.configure(text=resumen_disco(lista), style="TLabel" if lista else "Aviso.TLabel")
        self.seleccion_automatica()
        if self.abrir_selector:
            self.esperar_selector(False)
            self.elegir_proyectos()

    def fuera_de_entrada(self):
        """Proyectos que no entran salvo que se elijan a mano: los HECHOS (del programa o de la hoja) y los descartados en la hoja."""
        fuera = set(self.da.leer_hechos(self.brutos.get()) if self.brutos.get() else {})
        for n, d in self.hoja["decisiones"].items():
            if d.get("estado") == "HECHO" or hi.descartado(d):
                fuera.add(n)
        return fuera

    def seleccion_automatica(self):
        """Sin haber elegido aún a mano: todos los proyectos del disco menos los HECHOS y los descartados."""
        lista = self.vista_disco["lista"] if self.vista_disco["origen"] == self.origen.get() else None
        if not lista or not (self.estado["proyectos"] is None or self.estado.get("auto")):
            return
        fuera = self.fuera_de_entrada()
        if not fuera and self.estado["proyectos"] is None:
            return
        todos = [p["nombre"] for p in lista] + ["SIN_PROYECTO"]
        self.estado["total_proyectos"] = len(todos)
        self.estado["proyectos"] = [n for n in todos if n not in fuera]
        self.estado["auto"] = True
        self.pintar_proyectos()

    def al_leer_hoja(self, turno, decisiones, error):
        if turno != self.vista_disco["turno"]:
            return
        if error is not None:
            self.escribe("Hoja de inventario: no se ha podido leer (%s). Se sigue sin ella." % error)
            return
        self.hoja["decisiones"] = decisiones
        n_fuera = sum(1 for d in decisiones.values() if hi.descartado(d))
        self.escribe("Hoja de inventario (%s): %d proyectos%s." % (self.gran_actual(), len(decisiones),
                                                                   ", %d descartados (no se proponen)" % n_fuera if n_fuera else ""))
        self.seleccion_automatica()

    # --- hoja de inventario ----------------------------------------------------------------------------------------

    def disco_id(self):
        o = self.origen.get()
        return self.da.nombre_cache(o, Path(o).name or o) if o else ""

    def gran_actual(self):
        cfg = self.hoja["cfg"]
        return hi.gran_proyecto(cfg, self.disco_id()) if cfg.get("url") and self.origen.get() else ""

    def pintar_hoja(self):
        if not hasattr(self, "lbl_hoja"):
            return
        if not self.hoja["cfg"].get("url"):
            texto = "sin conectar" if self.compacto else "sin conectar (opcional: lleva el inventario en una hoja de Google)"
        elif not self.origen.get():
            texto = "conectada"
        else:
            gran = self.gran_actual()
            texto = ("pestaña %s" % gran) if gran else "conectada: falta elegir el gran proyecto (Conectar…)"
            if gran and self.hoja["cfg"].get("acepta_ordenes"):
                texto += " · acepta órdenes"
        self.lbl_hoja.configure(text=texto)

    def conectar_hoja(self):
        """La dirección del buzón de la hoja y el gran proyecto (pestaña) de este disco."""
        import tkinter as tk
        from tkinter import messagebox
        ttk = self.ttk
        cfg = self.hoja["cfg"]
        v = tk.Toplevel(self.raiz)
        v.title("Hoja de inventario")
        v.configure(bg=tema.FONDO)
        v.transient(self.raiz)
        caja = ttk.Frame(v, padding=18)
        caja.pack(fill="both", expand=True)
        ttk.Label(caja, text="Hoja de inventario", font=(tema.LETRA, 14, "bold")).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(caja, text="El programa apunta en la hoja lo que analiza y exporta (solo texto: nombres, cifras y estados; nunca "
                             "imágenes ni vídeo) y lee lo que decidís en ella: los descartados no se proponen y los HECHOS salen en "
                             "verde. Cómo preparar la hoja: INSTRUCCIONES.txt, \"Hoja de inventario\".", style="Suave.TLabel",
                  wraplength=560, justify="left").grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 12))
        url = tk.StringVar(value=cfg.get("url", ""))
        gran = tk.StringVar(value=self.gran_actual() or cfg.get("ultimo", ""))
        ttk.Label(caja, text="Dirección del buzón").grid(row=2, column=0, sticky="w", pady=4, padx=(0, 12))
        ttk.Entry(caja, textvariable=url, width=60).grid(row=2, column=1, sticky="ew", pady=4)
        ttk.Label(caja, text="Gran proyecto de este disco").grid(row=3, column=0, sticky="w", pady=4, padx=(0, 12))
        combo = ttk.Combobox(caja, textvariable=gran, width=30, values=[g for g in (cfg.get("pestanas") or [])])
        combo.grid(row=3, column=1, sticky="w", pady=4)
        ttk.Label(caja, text="la pestaña: México, China… (una nueva se crea sola)" if self.origen.get() else
                  "elige antes el disco en 1 · Disco", style="Suave.TLabel").grid(row=4, column=1, sticky="w")
        acepta = tk.BooleanVar(value=bool(cfg.get("acepta_ordenes")))
        ttk.Checkbutton(caja, text="Aceptar órdenes desde la hoja en este PC (pestaña Órdenes: analizar, exportar, detener…)",
                        variable=acepta).grid(row=5, column=0, columnspan=3, sticky="w", pady=(10, 0))
        lbl = ttk.Label(caja, text="", style="Suave.TLabel", wraplength=560, justify="left")
        lbl.grid(row=6, column=0, columnspan=3, sticky="w", pady=(10, 0))

        def probar():
            lbl.configure(text="Probando la conexión…", style="Suave.TLabel")
            v.configure(cursor="watch")
            v.update()
            try:
                pestanas = hi.probar(url.get())
                combo.configure(values=pestanas)
                cfg["pestanas"] = pestanas
                lbl.configure(text="Conectada. Pestañas: %s." % (", ".join(pestanas) or "ninguna aún"), style="Bien.TLabel")
                return True
            except hi.ErrorHoja as e:
                lbl.configure(text=str(e), style="Aviso.TLabel")
                return False
            finally:
                v.configure(cursor="")

        def guardar():
            nuevo = dict(cfg, url=url.get().strip(), acepta_ordenes=acepta.get())
            if nuevo["url"]:
                try:
                    hi.comprobar_url(nuevo["url"])
                except hi.ErrorHoja as e:
                    return lbl.configure(text=str(e), style="Aviso.TLabel")
            g = gran.get().strip()
            if g and self.origen.get():
                if g.lower() == "resumen":
                    return lbl.configure(text="«Resumen» es la pestaña del resumen: el gran proyecto necesita otro nombre.", style="Aviso.TLabel")
                nuevo = hi.poner_gran_proyecto(nuevo, self.disco_id(), g)
            try:
                hi.guardar_config(self.da.carpeta_base(), nuevo)
            except OSError as e:
                return messagebox.showerror("Hoja de inventario", "No se ha podido guardar: %s" % e, parent=v)
            self.hoja["cfg"] = nuevo
            v.destroy()
            self.pintar_hoja()
            if nuevo.get("url") and self.gran_actual():
                self.programar_vista_disco()  # se lee lo decidido en la hoja
                self.sincronizar_hoja()  # y se apunta lo que ya hay

        def desconectar():
            nuevo = {k: x for k, x in cfg.items() if k != "url"}
            hi.guardar_config(self.da.carpeta_base(), nuevo)
            self.hoja.update(cfg=nuevo, decisiones={})
            v.destroy()
            self.pintar_hoja()
        pie = ttk.Frame(caja)
        pie.grid(row=7, column=0, columnspan=3, sticky="ew", pady=(16, 0))
        ttk.Button(pie, text="Probar la conexión", command=probar).pack(side="left")
        if cfg.get("url"):
            ttk.Button(pie, text="Desconectar", style="Fantasma.TButton", command=desconectar).pack(side="left", padx=6)
        ttk.Button(pie, text="Guardar", style="Elegido.TButton", command=guardar).pack(side="right")
        ttk.Button(pie, text="Cancelar", style="Fantasma.TButton", command=v.destroy).pack(side="right", padx=6)
        caja.columnconfigure(1, weight=1)
        v.probar, v.guardar, v.url, v.gran, v.acepta = probar, guardar, url, gran, acepta  # para las pruebas
        v.grab_set()
        return v

    def sincronizar_hoja(self, quitados_hecho=(), datos=False, carpeta_datos=None, solo_datos_brutos=False):
        """Apunta en la hoja el estado de los proyectos del disco (por detrás; un fallo no para nada: se manda la próxima vez)."""
        url, gran, origen = self.hoja["cfg"].get("url"), self.gran_actual(), self.origen.get()
        if not url or not gran or not origen:
            return
        da = self.da
        lista = self.vista_disco["lista"] if self.vista_disco["origen"] == origen else None
        extras = list(self.estado["media_extra"])
        carpeta = self.analisis_actual()
        triaje = list(self.triaje_actual(carpeta).values())
        carpeta_zip = carpeta_datos or carpeta  # un análisis que ha fallado: su carpeta, con el log del fallo
        brutos = self.brutos.get()
        resultados, hechos = None, {}
        if brutos and existe(brutos, carpeta=True):
            try:
                resultados = json.loads((Path(brutos) / "brutos_resultado.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                resultados = []
            hechos = da.leer_hechos(brutos)
        base = da.carpeta_base()
        disco = self.disco_id()

        def hilo():
            if datos:  # el zip SOLO DE TEXTO del análisis y de los brutos, para revisarlo desde la nube
                try:
                    partes = [("brutos", brutos)] if solo_datos_brutos else [("analisis", carpeta_zip), ("brutos", brutos)]
                    contenido, nombres = hi.zip_texto(partes)
                    if nombres:
                        nombre = ((Path(carpeta_zip).name if carpeta_zip else "brutos") + ("_FALLO" if carpeta_datos else "")
                                  + ("_exportando" if solo_datos_brutos else "") + ".zip")
                        hi.subir_o_guardar(url, base, gran, disco, nombre, contenido)
                        self.cola.put(("log", "Hoja de inventario: datos del análisis subidos (%d ficheros de texto, sin imágenes)." % len(nombres)))
                except Exception as e:
                    da.LOG.warning("Hoja de inventario, datos: %s", e)
                    self.cola.put(("log", "Hoja de inventario: no se han podido subir los datos (%s)." % e))
            if solo_datos_brutos:
                return
            try:
                todos = lista if lista is not None else listar_todos(da, origen, extras)
                filas = hi.filas_inventario(todos, [origen] + extras, triaje, resultados, hechos, quitados_hecho)
                r = hi.actualizar(url, base, gran, filas)
                self.cola.put(("log", "Hoja de inventario: %d proyectos al día en la pestaña %s%s."
                               % (len(filas), gran, " (%d nuevos)" % r["nuevas"] if r.get("nuevas") else "")))
            except Exception as e:
                da.LOG.warning("Hoja de inventario: %s", e)
                self.cola.put(("log", "Hoja de inventario: no se ha podido actualizar (%s). Se manda la próxima vez." % e))
        threading.Thread(target=hilo, daemon=True).start()

    # --- el programa en la nube: estado de este PC y órdenes desde la hoja ---------------------------------------------

    def estado_nube(self):
        """Lo que se apunta en la pestaña Programa: qué hace este PC ahora."""
        actividad = {None: "libre", "analisis": "analizando", "exportacion": "exportando", "actualizacion": "actualizándose",
                     "prueba": "creando el disco de prueba"}.get(self.estado["ocupado"], str(self.estado["ocupado"]))
        if self.estado["ocupado"] and self.ultima_linea:
            actividad += ": " + self.ultima_linea
        progreso = ""
        c = self.cronometro
        if c and c.get("segundos_total"):
            progreso = "%d %%" % min(100, 100 * c["segundos_hechos"] / c["segundos_total"])
        if self.orden_actual:
            progreso = ("orden %s · " % self.orden_actual) + progreso
        cfg = self.hoja["cfg"]
        return {"pc": hi.nombre_pc(), "disco": self.origen.get() and "%s (%s)" % (Path(self.origen.get()).name or self.origen.get(), self.origen.get()),
                "gran_proyecto": self.gran_actual(), "acepta": bool(cfg.get("acepta_ordenes")), "actividad": actividad[:300],
                "progreso": progreso, "aviso": self.ultimo_aviso[:300], "version": getattr(self.da, "BUILD", "")}

    def ciclo_nube(self):
        """Cada minuto, con la hoja conectada: el latido de este PC y las órdenes pendientes (por detrás)."""
        self.raiz.after(60000, self.ciclo_nube)
        url = self.hoja["cfg"].get("url")
        if not url or self.nube_en_vuelo:
            return
        self.nube_en_vuelo = True
        estado = self.estado_nube()
        base = self.da.carpeta_base()

        def hilo():
            try:
                ordenes = hi.latido(url, estado)
                if ordenes and estado["acepta"]:
                    self.cola.put(("hoja_ordenes", ordenes))
                subidos = hi.subir_pendientes(url, base)  # lo que no se pudo subir sin red
                if subidos:
                    self.cola.put(("log", "Hoja de inventario: subidos %d datos que estaban pendientes." % subidos))
            except Exception as e:
                self.da.LOG.info("Hoja de inventario, latido: %s", e)
                if "desconocida" in str(e) and not getattr(self, "aviso_buzon", False):
                    self.aviso_buzon = True
                    self.cola.put(("log", "Hoja de inventario: el buzón de la hoja es de una versión anterior. Para el estado y las "
                                          "órdenes, pega en la hoja el hoja_inventario.gs nuevo (INSTRUCCIONES.txt)."))
            finally:
                self.nube_en_vuelo = False
        threading.Thread(target=hilo, daemon=True).start()

    def nube_orden(self, n, estado, detalle="", desde=None, luego=None):
        """Cambia el estado de una orden en la hoja (por detrás). luego: mensaje para la cola si se ha podido."""
        url = self.hoja["cfg"].get("url")
        if not url:
            return
        pc = hi.nombre_pc()

        def hilo():
            try:
                hi.marcar_orden(url, n, estado, detalle, pc, desde)
                if luego:
                    self.cola.put(luego)
            except Exception as e:
                self.cola.put(("log", "Orden %s de la hoja: %s" % (n, e)))
        threading.Thread(target=hilo, daemon=True).start()

    def plan_de_orden(self, o):
        """Qué haría este PC con la orden o: (plan, None) si la puede hacer, (None, motivo) si no y es para él, o (None, None)
        si no es para él (otro PC con otro disco la cogerá)."""
        mia = bool(o.get("pc")) and o["pc"].strip().lower() == hi.nombre_pc().lower()
        if o.get("pc") and not mia:
            return None, None
        orden = o.get("orden")
        if orden not in hi.ORDENES:
            return None, "orden desconocida: %s" % orden
        if orden == "Detener":
            if self.estado["ocupado"] in ("analisis", "exportacion"):
                return {"orden": orden}, None
            return (None, "no estaba trabajando") if mia else (None, None)
        if self.estado["ocupado"]:
            return None, None  # se coge al terminar lo de ahora
        if orden == "Sincronizar":
            return {"orden": orden}, None
        lista = self.vista_disco["lista"] if self.vista_disco["origen"] == self.origen.get() else None
        if not lista:
            return (None, "no hay disco elegido en este PC") if mia else (None, None)
        pedidos = hi.proyectos_de_orden(o.get("proyectos"))
        todo = orden == "Analizar" and (not pedidos or [p.lower() for p in pedidos] == ["todo"])
        if not pedidos and not todo:
            return None, "faltan los proyectos"
        nombres, faltan = ([], []) if todo else hi.casar_proyectos(pedidos, [p["nombre"] for p in lista] + ["SIN_PROYECTO"])
        if faltan:
            return None, "no están en el disco de este PC: %s" % "; ".join(faltan)
        if orden in ("Exportar", "Marcar HECHO") and not self.brutos.get():
            return None, "falta la carpeta de brutos en este PC"
        if orden == "Analizar" and not escribible(self.destino.get()):
            return None, "no se puede escribir en la carpeta del informe de este PC: %s" % (self.destino.get() or "sin elegir")
        if orden == "Exportar" and not escribible(self.brutos.get()):
            return None, "no se puede escribir en la carpeta de brutos de este PC: %s" % self.brutos.get()
        if orden in ("Analizar", "Exportar") and not self.da.localizar_ffmpeg()[0]:
            return None, "falta ffmpeg en este PC"
        if orden == "Exportar":
            carpeta = self.analisis_actual()
            if not carpeta:
                return None, "este disco no está analizado: manda antes Analizar"
            antes = self.estado["proyectos"]
            self.estado["proyectos"] = nombres
            falta = self.faltan_en_analisis(carpeta)
            self.estado["proyectos"] = antes
            if falta:
                return None, falta
        return {"orden": orden, "proyectos": None if todo else nombres}, None

    def al_recibir_ordenes(self, ordenes):
        """La primera orden que este PC puede hacer se coge (pasa a "En marcha" si nadie la ha cogido antes) y se hace."""
        if not self.hoja["cfg"].get("acepta_ordenes"):
            return
        for o in ordenes:
            plan, motivo = self.plan_de_orden(o)
            if motivo:
                self.escribe("Orden %s de la hoja (%s): no se hace, %s." % (o.get("n"), o.get("orden"), motivo))
                self.nube_orden(o["n"], "Rechazada", motivo, desde="Pendiente")
                continue
            if plan:
                plan["n"] = o["n"]
                self.nube_orden(o["n"], "En marcha", "", desde="Pendiente", luego=("hoja_ejecutar", plan))
                return

    def ejecutar_orden(self, plan):
        """Hace una orden de la hoja, sin ventanas (nadie delante para contestarlas). El resultado va a la orden."""
        n, orden = plan["n"], plan["orden"]
        self.escribe("— Orden %s desde la hoja: %s%s" % (n, orden, " · " + "; ".join(plan["proyectos"]) if plan.get("proyectos") else ""))
        if orden == "Detener":
            if self.estado["ocupado"]:
                self.da.PARAR.set()
                self.escribe("Deteniendo... (unos segundos)")
            return self.nube_orden(n, "Hecha", "detenido" if self.estado["ocupado"] else "no estaba trabajando")
        if self.estado["ocupado"]:  # se ha puesto a trabajar mientras se cogía la orden
            return self.nube_orden(n, "Pendiente", "este PC estaba ocupado; se reintenta")
        if orden == "Sincronizar":
            self.sincronizar_hoja(datos=True)
            return self.nube_orden(n, "Hecha", "inventario y datos enviados")
        if orden == "Marcar HECHO":
            self.da.marcar_hechos(self.brutos.get(), plan["proyectos"], True)
            self.sincronizar_hoja()
            return self.nube_orden(n, "Hecha", "%d marcados como HECHOS" % len(plan["proyectos"]))
        self.estado.update(proyectos=plan["proyectos"], auto=False)
        if plan["proyectos"]:
            self.estado["total_proyectos"] = max(self.estado.get("total_proyectos") or 0, len(plan["proyectos"]))
        self.pintar_proyectos()
        self.orden_actual = n
        try:
            with sin_ventanas():
                if orden == "Analizar":
                    self.lanzar_analisis(plan["proyectos"])
                else:
                    self.preparar_exportar()
                    if self.exp:  # los descartados de la hoja no salen; lo pedido sí
                        self.exp["marcados"] = {f["nombre"] for f in self.exp["resumen"]["filas"]
                                                if f["proyecto"] in set(plan["proyectos"]) and (f["tipo"] != "piezas" or
                                                                                                self.exp["cfg"].get("exportar_piezas"))}
                    self.revisar_exportar()
                    if not self.exp or "disabled" in self.bt_exportar.state():
                        motivo = self.lbl_motivo.cget("text") or "no se ha podido preparar la cola"
                        self.orden_actual = None
                        return self.nube_orden(n, "Error", motivo.replace("\n", " · "))
                    self.exportar(preguntar=False)
            if not self.estado["ocupado"]:
                self.orden_actual = None
                self.nube_orden(n, "Error", "no ha arrancado: %s" % (self.ultima_linea or "motivo desconocido"))
        except Exception as e:
            self.orden_actual = None
            self.da.LOG.error("Orden %s: %s\n%s", n, e, traceback.format_exc())
            self.nube_orden(n, "Error", str(e))

    def cerrar_orden(self, n, tipo, msg):
        """El final de una orden de la hoja (análisis o exportación terminados, detenidos o con error)."""
        if tipo == "fin":
            estado, detalle = "Hecha", "análisis terminado: %s" % Path(str(msg[0])).parent.name if isinstance(msg, tuple) else "análisis terminado"
        elif tipo == "exportado":
            total, ok, parado, _ = msg
            estado = "Hecha" if not parado and ok == total else "Error" if not parado else "Hecha"
            detalle = "%s: %d brutos, %d OK" % ("detenida" if parado else "exportación terminada", total, ok)
        elif tipo in ("detenido", "detenido_brutos"):
            estado, detalle = "Hecha", "detenido antes de terminar"
        else:
            estado, detalle = "Error", str(msg).strip().splitlines()[0][:300] if str(msg).strip() else "error"
            self.ultimo_aviso = detalle
        self.escribe("Orden %s de la hoja: %s (%s)." % (n, estado.lower(), detalle))
        self.nube_orden(n, estado, detalle)

    def esperar_selector(self, si):
        """Mientras se leen los proyectos del disco, "Elegir proyectos" no bloquea la ventana: espera a que acabe."""
        self.abrir_selector = si
        self.raiz.configure(cursor="watch" if si else "")

    def pintar_proyectos(self):
        p = self.estado["proyectos"]
        if p is None:  # el análisis inicial al recibir un disco: todo, sin elegir aún ningún proyecto
            self.bt_proy.configure(text="☰  Elegir proyectos: todos")
            self.lbl_proy.configure(text="Análisis inicial: todo el disco, sin elegir aún.")
            self.bt_analizar.configure(text="Analizar todo el disco")
        else:
            self.bt_proy.configure(text="☰  Elegir proyectos: %d de %d" % (len(p), self.estado.get("total_proyectos", len(p))))
            fuera = len([n for n in self.fuera_de_entrada() if n not in p])
            texto = ("%d HECHOS o descartados, fuera. " % fuera if fuera > 1 else "1 HECHO o descartado, fuera. " if fuera else "") + "Solo " + ", ".join(p)
            self.lbl_proy.configure(text=texto[:90] + ("…" if len(texto) > 90 else ""))
            self.bt_analizar.configure(text="Analizar %d proyecto%s" % (len(p), "" if len(p) == 1 else "s"))

    def analisis_actual(self):
        """Carpeta del último análisis del disco elegido en la carpeta del informe, o None."""
        o, d = self.origen.get(), self.destino.get()
        if not o or not d or not existe(d):
            return None
        try:
            return self.da.buscar_analisis(d, o)
        except OSError:
            return None

    def pintar_ultimo(self):
        carpeta = self.analisis_actual()
        self.ultimo = carpeta
        if not carpeta:
            self.lbl_ultimo.configure(text="Todavía no hay análisis de este disco en la carpeta del informe."
                                      if self.origen.get() else "Elige el disco de Avid.")
            self.pintar_falta({})
            self.bt_informe.state(["disabled"])
            self.bt_triaje.state(["disabled"])
            self.lbl_siguiente.configure(text="Pulsa \"Analizar disco\". Tarda de minutos a horas según el disco; se puede detener.")
            self.bt_siguiente.state(["disabled"])
            return
        try:
            r = json.loads((carpeta / "resumen.json").read_text(encoding="utf-8"))
        except Exception:
            r = {}
        horas = vm.fmt_h(r.get("segundos_media") or 0)
        parcial = r.get("parcial")
        if r.get("modo") == "carpetas":  # disco de carpetas de vídeo, sin Avid
            cl = r.get("clases") or {}
            self.lbl_ultimo.configure(text="%s\n\nDisco de carpetas de vídeo (sin Avid)%s\n%d vídeos: cámara %d · editados %d · otros %d · "
                                      "agencia %d (fuera)\n%d brutos previstos · %s de material\nCarpeta: %s"
                                      % (r.get("fecha", "?"), (" · solo " + ", ".join(parcial["proyectos"])[:150]) if parcial else "",
                                         r.get("videos", 0), cl.get("camara", 0), cl.get("editado", 0), cl.get("otros", 0),
                                         cl.get("agencia", 0), r.get("brutos_previstos", 0), horas, carpeta.name))
            self.pintar_falta({})
            self.bt_informe.state(["!disabled"])
            self.bt_triaje.state(["disabled"])
            self.lbl_siguiente.configure(text="Mira el informe (qué se queda fuera y por qué) y exporta en 3 · Exportar."
                                         if self.brutos.get() else "Elige la carpeta de brutos para seguir con Exportar.")
            self.bt_siguiente.configure(text="Ir a Exportar →", command=lambda: self.ir("exportar"))
            self.bt_siguiente.state(["!disabled"] if self.brutos.get() else ["disabled"])
            return
        self.bt_siguiente.configure(text="Ir a Montaje →", command=lambda: self.ir("montaje"))
        solo = ("Solo %d de %d proyectos: %s\n" % (len(parcial["proyectos"]), parcial["proyectos_disco"], ", ".join(parcial["proyectos"]))
                if parcial else "")
        tri = r.get("triaje")
        tri = ("\nPara restaurar %d · poco material %d · revisar %d · sin cámara %d"
               % (tri.get("restaurar", 0), tri.get("poco", 0), tri.get("revisar", 0), tri.get("sin", 0))
               if tri is not None else "")
        self.lbl_ultimo.configure(text="%s\n\n%s%s proyectos · %s clips · %s de material\n%s GB de media · %s bins (%s ilegibles)%s\nCarpeta: %s"
                                  % (r.get("fecha", "?"), solo[:200], r.get("proyectos", "?"), r.get("clips_fisicos", "?"), horas,
                                     r.get("gb_media", "?"), r.get("bins", "?"), r.get("bins_ilegibles", 0), tri, carpeta.name))
        self.pintar_falta((parcial or {}).get("busqueda") or {})
        self.bt_informe.state(["!disabled"])
        self.bt_triaje.state(["!disabled"] if existe(carpeta / "proyectos.html") else ["disabled"])
        if self.brutos.get():
            self.lbl_siguiente.configure(text=("Todo el disco está analizado y enlazado: en Montaje eliges cada proyecto, sin volver a "
                                               "analizar. " if not parcial else "")
                                         + ("Mira \"Qué proyectos restaurar\" y marca en \"Elegir proyectos\" los que sí. Luego, "
                                            "revisa los brutos en Montaje (opcional) y expórtalos en Exportar."
                                            if existe(carpeta / "proyectos.html") else
                                            "Revisa los brutos en Montaje (opcional) y expórtalos en Exportar."))
            self.bt_siguiente.state(["!disabled"])
        else:
            self.lbl_siguiente.configure(text="Elige la carpeta de brutos para seguir con Montaje y Exportar.")
            self.bt_siguiente.state(["disabled"])

    def pintar_falta(self, b):
        """Aviso de media que falta y, si no se ha buscado en todo el disco, el botón para hacerlo."""
        self.falta = b if b.get("sin_media") and not b.get("todo_el_disco") and b.get("mxf_sin_mirar") else None
        if b.get("sin_media"):
            self.lbl_falta.configure(text=self.texto_falta(b))
            self.lbl_falta.pack(anchor="w", pady=(10, 0), before=self.bt_informe)
        else:
            self.lbl_falta.pack_forget()
        if self.falta:
            self.bt_buscar_todo.pack(anchor="w", pady=(6, 0), before=self.bt_informe)
        else:
            self.bt_buscar_todo.pack_forget()

    def abrir_informe(self):
        if self.ultimo and existe(self.ultimo / "informe.html"):
            webbrowser.open((self.ultimo / "informe.html").resolve().as_uri())

    def abrir_triaje(self):
        if self.ultimo and existe(self.ultimo / "proyectos.html"):
            webbrowser.open((self.ultimo / "proyectos.html").resolve().as_uri())

    def triaje_actual(self, carpeta=None):
        """{proyecto: fila de triaje.json} del último análisis de este disco (qué proyectos restaurar), o {}."""
        carpeta = carpeta or self.analisis_actual()
        try:
            return {t["proyecto"]: t for t in json.loads((carpeta / "triaje.json").read_text(encoding="utf-8"))} if carpeta else {}
        except (OSError, ValueError, KeyError, TypeError):
            return {}

    def analizados(self, todos, carpeta=None):
        """Proyectos que ya están en el último análisis de este disco (con los sumados de análisis anteriores): {nombre: fecha}."""
        carpeta = carpeta or self.analisis_actual()
        try:
            r = json.loads((carpeta / "resumen.json").read_text(encoding="utf-8")) if carpeta else None
        except (OSError, ValueError):
            r = None
        if not r:
            return {}
        parcial = r.get("parcial")
        if not parcial:
            return {p: r.get("fecha") for p in todos}
        de_antes = parcial.get("de_antes") or {}
        return {p: de_antes.get(p) or r.get("fecha") for p in parcial.get("proyectos") or []}

    def elegir_proyectos(self):
        from tkinter import messagebox
        da = self.da
        if self.estado["ocupado"]:
            return
        if not self.origen.get() or not existe(self.origen.get()):
            return messagebox.showwarning("Falta el disco", "Elige primero el disco o la carpeta de Avid.", parent=self.raiz)
        lista = self.vista_disco["lista"] if self.vista_disco["origen"] == self.origen.get() else None
        if lista is None:  # aún no se ha leído (o se está leyendo): se lee por detrás y la lista se abre sola al terminar
            self.esperar_selector(True)
            if not self.vista_disco["leyendo"] or self.espera_disco:
                self.leer_vista_disco()
            else:
                self.lbl_disco.configure(text="Leyendo los proyectos del disco… La lista se abre sola al terminar.", style="Suave.TLabel")
            return
        carpeta = self.analisis_actual()  # una sola vez: con muchos análisis guardados, buscarlo cuesta
        try:  # las carpetas que el análisis ha visto que son media enlazada de otros proyectos no se ofrecen
            media = set(json.loads((carpeta / "resumen.json").read_text(encoding="utf-8")).get("carpetas_media_enlazada") or []) if carpeta else set()
        except (OSError, ValueError):
            media = set()
        lista = [p for p in lista if p["nombre"] not in media]
        hechos = da.brutos_hechos(self.brutos.get()) if self.brutos.get() else set()
        carpeta_brutos = self.brutos.get()
        terminados = da.leer_hechos(carpeta_brutos) if carpeta_brutos else {}  # marcados a mano como HECHOS
        cambiados = {"hechos": set(), "quitados": set()}

        def al_marcar(nombres, hecho):
            cambiados["hechos" if hecho else "quitados"].update(nombres)
            cambiados["quitados" if hecho else "hechos"].difference_update(nombres)
            return da.marcar_hechos(carpeta_brutos, nombres, hecho)
        marcados = self.estado["proyectos"] if not self.estado.get("auto") else None
        elegidos = da.dialogo_proyectos(self.raiz, lista, marcados, hechos, self.triaje_actual(carpeta),
                                        self.analizados([p["nombre"] for p in lista] + ["SIN_PROYECTO"], carpeta), terminados,
                                        al_marcar if carpeta_brutos else None, self.hoja["decisiones"])
        if cambiados["hechos"] or cambiados["quitados"]:  # HECHO marcado o quitado: a la hoja también
            self.sincronizar_hoja(sorted(cambiados["quitados"]))
        if elegidos is None:
            return
        self.estado["auto"] = False
        todos = [p["nombre"] for p in lista] + ["SIN_PROYECTO"]
        self.estado["total_proyectos"] = len(todos)
        self.estado["proyectos"] = None if set(elegidos) >= set(todos) else elegidos
        self.pintar_proyectos()
        self.escribe("Proyectos para brutos: %s" % ("todos" if self.estado["proyectos"] is None else "; ".join(self.estado["proyectos"])))

    def iniciar(self):
        from tkinter import messagebox
        da = self.da
        if self.estado["ocupado"]:
            return
        if not self.origen.get() or not existe(self.origen.get()):
            return messagebox.showwarning("Falta el disco", "Elige el disco o la carpeta de Avid que quieres analizar.", parent=self.raiz)
        if not self.destino.get():
            return messagebox.showwarning("Falta el informe", "Elige dónde guardar el informe.", parent=self.raiz)
        if not escribible(self.destino.get()):
            return messagebox.showwarning("Carpeta del informe", "No se puede escribir en la carpeta del informe:\n%s\n\nNo hay permiso o "
                                          "no está (por ejemplo, la carpeta de otro usuario o de otro PC). Elige otra con \"Elegir…\" "
                                          "junto a Informe, por ejemplo tu Escritorio." % self.destino.get(), parent=self.raiz)
        seguido = self.seguido.get()
        if seguido and self.brutos.get() and not escribible(self.brutos.get()):
            return messagebox.showwarning("Carpeta de brutos", "No se puede escribir en la carpeta de brutos:\n%s\n\nElige otra con "
                                          "\"Elegir…\" junto a Carpeta de brutos." % self.brutos.get(), parent=self.raiz)
        if self.estado["proyectos"] == []:
            return messagebox.showwarning("Ningún proyecto", "No has elegido ningún proyecto. Pulsa \"Elegir proyectos\" y marca al menos uno.",
                                          parent=self.raiz)
        if seguido and not self.brutos.get():
            return messagebox.showwarning("Falta la carpeta de brutos", "Has marcado \"Analizar y exportar seguido\": elige la carpeta de brutos.",
                                          parent=self.raiz)
        ff, _ = da.localizar_ffmpeg()
        if seguido and not ff:
            return messagebox.showerror("Sin ffmpeg", "Para exportar brutos hace falta ffmpeg (carpeta bin o PATH).", parent=self.raiz)
        if not ff and not messagebox.askyesno("Sin ffmpeg", "No se encuentra ffmpeg/ffprobe (carpeta bin o PATH).\nSe analizarán los bins pero "
                                              "no los ficheros de vídeo.\n¿Continuar igualmente?", parent=self.raiz):
            return
        if self.estado["proyectos"] and not seguido and self.analisis_actual():
            ya = self.analizados(self.estado["proyectos"])
            if all(p in ya for p in self.estado["proyectos"]):
                r = messagebox.askyesnocancel("Ya están analizados", "%s ya %s en el análisis guardado de este disco (%s).\n\n"
                                              "Sí: analizarlos otra vez (si el disco ha cambiado).\nNo: usar lo guardado e ir a Montaje."
                                              % (", ".join(self.estado["proyectos"]), "está" if len(self.estado["proyectos"]) == 1 else "están",
                                                 ", ".join(sorted({str(f or "")[:10] for f in ya.values()}))), parent=self.raiz)
                if r is None:
                    return
                if not r:
                    return self.ir("montaje")
        self.lanzar_analisis(self.estado["proyectos"], seguido)

    def lanzar_analisis(self, proyectos, seguido=False, todo_el_disco=False):
        da = self.da
        da.PARAR.clear()
        self.ocupar("analisis")
        self.escribe("— %s —" % da.ahora_txt())
        if todo_el_disco:
            self.escribe("Buscando en todo el disco la media que falta de: %s" % "; ".join(proyectos))
        # las variables de tkinter se leen aquí: el hilo no puede tocarlas
        datos = dict(origen=self.origen.get(), destino_base=self.destino.get(), hacer_miniaturas=self.minis.get(), capturas_camara=self.capturas.get(),
                     brutos=self.brutos.get() if seguido else None, zip_miniaturas=self.zip_minis.get(),
                     proyectos_brutos=proyectos if seguido else None, carpetas_media=list(self.estado["media_extra"]),
                     solo_proyectos=proyectos, buscar_en_todo_el_disco=todo_el_disco)
        threading.Thread(target=self.hilo_analisis, args=(datos,), daemon=True).start()

    def texto_falta(self, b):
        """Aviso de la tarjeta "Último análisis" con los clips de los bins que se han quedado sin media."""
        sin = b.get("sin_media") or {}
        n = sum(sin.values())
        por = ", ".join("%s: %d" % kv for kv in sorted(sin.items())[:3]) + (" …" if len(sin) > 3 else "")
        donde = ("Se ha buscado en todo el disco: no están (offline)." if b.get("todo_el_disco") else
                 "Se ha buscado por el nombre y en las carpetas del proyecto, no en todo el disco.")
        vols = b.get("volumenes") or []
        antes = ("\nSegún los bins estaban en: %s." % ", ".join("%s (%d)" % (v, k) for v, k in vols[:3])) if vols else ""
        return "⚠ %d clip%s de los bins sin media (%s).\n%s%s" % (n, "" if n == 1 else "s", por, donde, antes)

    def buscar_en_todo_el_disco(self, preguntar=True):
        """La media que falta de los proyectos del último análisis, en el resto del disco (lo ya mirado no se repite)."""
        from tkinter import messagebox
        if self.estado["ocupado"] or not self.falta:
            return
        b = self.falta
        if not self.origen.get() or not existe(self.origen.get()):
            return messagebox.showwarning("Falta el disco", "Conecta el disco del análisis para buscar en él.", parent=self.raiz)
        ejemplos = "; ".join("%s: %s" % (p, ", ".join(e[:4]) + (" …" if len(e) > 4 else "")) for p, e in sorted((b.get("ejemplos") or {}).items())[:3])
        vols = b.get("volumenes") or []
        if preguntar and not messagebox.askyesno(
                "Buscar en todo el disco",
                "%d clips de los bins no tienen media en lo que se ha mirado: %s.\n\n"
                "Se ha buscado por el nombre de los ficheros y en las carpetas del proyecto. Puede que estén en otro sitio de "
                "este disco, o que no estén en él (offline)%s.\n\n"
                "Buscar en todo el disco mira los %d ficheros de media que faltan por mirar: %s. Lo ya leído no se repite "
                "y se puede detener.\n\n¿Buscar ahora?"
                % (sum(b["sin_media"].values()), ejemplos,
                   (": según los bins estaban en %s" % ", ".join(v for v, _ in vols[:3])) if vols else "",
                   b.get("mxf_sin_mirar", 0), self.da.texto_minutos(b.get("minutos", 0))), parent=self.raiz):
            return
        self.lanzar_analisis(sorted(b["sin_media"]), todo_el_disco=True)

    def hilo_analisis(self, datos):
        da = self.da
        try:
            d, z, resumen = da.ejecutar(progreso=lambda m: self.cola.put(("log", m)), **datos)
            self.cola.put(("detenido_brutos" if resumen.get("detenido") else "fin", (str(d / "informe.html"), str(z))))
        except da.OrigenPerdido as e:  # antes que Detenido, que es su clase madre
            self.cola.put(("error", str(e)))
        except da.Detenido:
            self.cola.put(("detenido", None))
        except Exception as e:
            da.LOG.error("Fallo: %s\n%s", e, traceback.format_exc())
            log = getattr(e, "log", None)
            self.carpeta_fallo = Path(log).parent if log else None  # su diagnostico.log también va a los datos de la nube
            self.cola.put(("error", "El análisis se ha parado en: %s.\n\nError: %s\n\nNo se ha tocado nada del disco. Para arreglarlo "
                                    "hace falta este fichero (solo texto, sin vídeo):\n%s"
                                    % (getattr(e, "fase", "el inicio"), e, log if log else "diagnostico.log, en la carpeta del informe")))

    def detener(self):
        from tkinter import messagebox
        if not self.estado["ocupado"] or self.da.PARAR.is_set():
            return
        if messagebox.askyesno("Detener", "¿Detener ahora?\n\n"
                               "· Si está exportando brutos: los terminados se conservan y el que está a medias se descarta. "
                               "Al volver a exportar con las mismas carpetas, sigue por donde se quedó.\n\n"
                               "· Si aún está analizando: no habrá informe y al relanzar empezará de cero.", parent=self.raiz):
            self.da.PARAR.set()
            self.bt_parar.state(["disabled"])
            self.bt_parar_exp.state(["disabled"])
            self.escribe("Deteniendo... (unos segundos)")
            self.lbl_trabajo.configure(text="Deteniendo…")

    # --- página 2 · Montaje ----------------------------------------------------------------------------------------

    def aviso_en(self, pagina, titulo, texto, boton=None):
        """Sustituye el contenido de una página por un aviso centrado (sin análisis, sin carpeta…)."""
        ttk = self.ttk
        caja = ttk.Frame(self.paginas[pagina], style="Fondo.TFrame")
        caja.place(relx=0.5, rely=0.4, anchor="center")
        ttk.Label(caja, text=titulo, style="Titulo.TLabel").pack()
        ttk.Label(caja, text=texto, style="Suave.TLabel", wraplength=560, justify="center").pack(pady=(10, 16))
        if boton:
            ttk.Button(caja, text=boton[0], style="Elegido.TButton", command=boton[1]).pack()
        return caja

    def cerrar_montaje(self):
        if self.montaje:
            self.montaje.cerrar()
        if self.pantalla_origen:
            self.pantalla_origen.cerrar()
        self.montaje, self.pantalla_origen, self.clave_montaje = None, None, None

    def faltan_en_analisis(self, carpeta):
        """Texto del aviso si el último análisis es solo de algunos proyectos y no tiene alguno de los elegidos, o None."""
        try:
            r = json.loads((Path(carpeta) / "resumen.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        faltan = self.da.fuera_del_analisis(r, self.estado["proyectos"])
        if not faltan:
            return None
        return ("El último análisis de este disco es solo de %s. Para %s, ve a 1 · Disco y pulsa \"Analizar disco\" "
                "(o elige en \"Elegir proyectos\" los que ya están analizados)." % (", ".join(r["parcial"]["proyectos"]), ", ".join(faltan)))

    def preparar_montaje(self):
        from tkinter import messagebox
        da = self.da
        p = self.paginas["montaje"]
        carpeta = self.analisis_actual()
        clave = (str(carpeta), self.brutos.get(), tuple(self.estado["proyectos"] or ()))
        if self.montaje and clave == self.clave_montaje:
            return
        self.cerrar_montaje()
        for w in p.winfo_children():
            w.destroy()
        if not carpeta:
            self.aviso_en("montaje", "Primero analiza el disco", "Para revisar los brutos hace falta el análisis del disco elegido. "
                          "Ve a 1 · Disco, elige las carpetas y pulsa \"Analizar disco\".", ("← Ir a 1 · Disco", lambda: self.ir("disco")))
            return
        if not self.brutos.get():
            self.aviso_en("montaje", "Falta la carpeta de brutos", "El montaje se guarda en la carpeta de brutos (montaje.json). "
                          "Elígela en 1 · Disco.", ("← Ir a 1 · Disco", lambda: self.ir("disco")))
            return
        if self.faltan_en_analisis(carpeta):
            self.aviso_en("montaje", "El análisis no tiene esos proyectos", self.faltan_en_analisis(carpeta),
                          ("← Ir a 1 · Disco", lambda: self.ir("disco")))
            return
        if da.es_analisis_de_carpetas(carpeta):
            self.aviso_en("montaje", "Disco de carpetas de vídeo", "Este disco no tiene proyectos de Avid: son carpetas con vídeos "
                          "sueltos. No hace falta montaje: el programa ya ha separado las agencias (se quedan fuera) y ha "
                          "repartido el resto en brutos (lo dice el informe). Míralos y expórtalos en 3 · Exportar.",
                          ("Ir a 3 · Exportar →", lambda: self.ir("exportar")))
            return
        if da.exportar_brutos.cargar_config(da.carpeta_base() / "config_brutos.json").get("agrupar", "proyecto_mes") != "proyecto_mes":
            self.aviso_en("montaje", "Montaje no disponible", "El montaje solo se aplica con agrupar = proyecto_mes (config_brutos.json).")
            return
        self.raiz.configure(cursor="watch")
        self.raiz.update()
        try:
            m, clips, _, _, resumen, cfg = da.montaje_de(carpeta, self.brutos.get())
        except Exception as e:
            da.LOG.error("Montaje: %s\n%s", e, traceback.format_exc())
            self.raiz.configure(cursor="")
            messagebox.showerror("Montaje", "No se ha podido cargar el montaje: %s" % e, parent=self.raiz)
            return
        self.raiz.configure(cursor="")
        if not m.proyectos():
            self.aviso_en("montaje", "No hay brutos", "En este análisis no hay clips de cámara que exportar.")
            return
        # Dos pestañas, a la izquierda de la cabecera de cada pantalla (sin fila de más: la lista de clips no encoge):
        # los brutos (montaje) y el origen del material (qué entra y qué no, por procedencia)
        dudosos = sum(1 for c in clips if c.get("origen_clase") == "dudoso")
        self.var_pestana = self.tk.StringVar(value=self.pestana_montaje)
        self.sel_pestanas = []

        def pestanas(cabecera):
            sel = tema.Seleccion(cabecera, [("brutos", "Brutos"),
                                            ("origen", ("Origen" if self.compacto else "Origen del material")
                                             + (" · %d para revisar" % dudosos if dudosos else ""))],
                                 self.var_pestana, al_cambiar=self.ver_pestana_montaje, estilo="Cabecera")
            sel.pack(side="left", padx=(0, 16))
            self.sel_pestanas.append(sel)

        self.cajas_montaje = {k: self.ttk.Frame(p, style="Fondo.TFrame") for k in ("brutos", "origen")}
        self.montaje = vm.PantallaMontaje(self.cajas_montaje["brutos"], m, resumen["origen"], Path(carpeta) / "visor", self.brutos.get(),
                                          da.localizar_ffmpeg()[0], da.exportar_brutos.clips_a_la_vez(cfg), self.estado["proyectos"],
                                          al_cambiar=self.montaje_cambiado, pestanas=pestanas, compacto=self.compacto)
        self.montaje.adaptar(self.raiz.winfo_width(), self.raiz.winfo_height())
        self.pantalla_origen = vo.PantallaOrigen(self.cajas_montaje["origen"], clips, cfg, self.brutos.get(), al_guardar=self.origen_guardado,
                                                 recordar=da.recordar_reglas_origen, pestanas=pestanas, aprendizaje=da.ruta_aprendizaje(cfg),
                                                 compacto=self.compacto)
        self.ver_pestana_montaje()
        self.clave_montaje = clave
        self.montaje.bloquear(self.estado["ocupado"] is not None)
        self.pantalla_origen.bloquear(self.estado["ocupado"] is not None)
        self.escribe("Montaje con el análisis %s" % carpeta.name)

    def ver_pestana_montaje(self):
        self.pestana_montaje = self.var_pestana.get()
        for sel in self.sel_pestanas:
            sel.pintar()
        for k, caja in self.cajas_montaje.items():
            if k == self.pestana_montaje:
                caja.pack(fill="both", expand=True)
            else:
                caja.pack_forget()

    def origen_guardado(self):
        """Se guardó origen.json: los brutos cambian (entran o salen clips), así que se rehace el montaje."""
        from tkinter import messagebox
        if self.montaje and self.montaje.cambios and messagebox.askyesno(
                "Montaje sin guardar", "Hay cambios en los brutos sin guardar. ¿Guardarlos antes de rehacer los brutos con el origen "
                "elegido?", parent=self.raiz):
            self.montaje.guardar()
        self.pestana_montaje = "origen"
        self.clave_montaje = None
        if self.exp:
            self.exp["clave"] = None  # la cola de exportación se rehace
        self.escribe("Origen del material guardado (origen.json): se rehacen los brutos")
        self.raiz.after_idle(self.preparar_montaje)

    def montaje_cambiado(self):
        if self.montaje and not self.montaje.cambios and self.exp:  # recién guardado: la cola se rehace con el montaje nuevo
            self.exp["clave"] = None

    # --- página 3 · Exportar ---------------------------------------------------------------------------------------

    def pagina_exportar(self):
        tk, ttk = self.tk, self.ttk
        p = self.paginas["exportar"]
        izq = ttk.Frame(p, style="Panel.TFrame", padding=(12, 10) if self.compacto else (18, 16))
        izq.pack(side="left", fill="y")
        self.aj = {}
        g = 5 if self.compacto else 12  # separación entre bloques (menos en una pantalla pequeña)
        ttk.Label(izq, text="AJUSTES DE EXPORTACIÓN", style="Panel.Seccion.TLabel").pack(anchor="w", pady=(0, g))
        ttk.Label(izq, text="Formato", style="Panel.TLabel", font=self.letras["negrita"]).pack(anchor="w")
        self.aj["formato"] = ttk.Combobox(izq, state="readonly", width=32 if self.compacto else 40, values=["XDCAM HD422 50 Mb/s · 1080i50 · 16:9 (recomendado)",
                                                                                 "Formato mayoritario de cada bruto (avanzado)"])
        self.aj["formato"].pack(anchor="w", pady=(4, g))
        ttk.Label(izq, text="TC de inicio", style="Panel.TLabel", font=self.letras["negrita"]).pack(anchor="w")
        self.aj["tc"] = tk.StringVar()
        ttk.Entry(izq, textvariable=self.aj["tc"], width=14, font=(tema.MONO, 10 if self.compacto else 12)).pack(anchor="w", pady=(4, g))
        ttk.Label(izq, text="Audio", style="Panel.TLabel", font=self.letras["negrita"]).pack(anchor="w")
        self.aj["pistas"] = tk.IntVar(value=4)
        self.sel_pistas = tema.Seleccion(izq, [(4, "4 pistas"), (8, "8 pistas")], self.aj["pistas"], al_cambiar=self.pistas_elegidas)
        self.sel_pistas.pack(anchor="w", pady=(4, 2))
        self.lbl_pistas = ttk.Label(izq, text="", style="Panel.Suave.TLabel", wraplength=330)
        self.lbl_pistas.pack(anchor="w", pady=(0, 2 if self.compacto else 6))
        self.aj["niveles"] = tk.StringVar()
        for valor, texto in (("sin_tocar", "Sin tocar (recomendado)"),
                             ("ganancia", "Ganancia fija (Opciones avanzadas)" if self.compacto else "Ganancia fija por pista (en Opciones avanzadas)"),
                             ("r128", "Normalizar a −23 LUFS (altera el original)")):
            ttk.Radiobutton(izq, text=texto, value=valor, variable=self.aj["niveles"], style="Panel.TRadiobutton").pack(anchor="w")
        ttk.Label(izq, text="Comprobaciones", style="Panel.TLabel", font=self.letras["negrita"]).pack(anchor="w", pady=(g, 2))
        for clave, texto in (("ficha_tecnica", "Ficha técnica (conforme / no conforme)"), ("md5", "MD5 de cada bruto"),
                             ("medidor_audio", "Medidor de audio (avisa, no toca)")):
            self.aj[clave] = tk.BooleanVar()
            ttk.Checkbutton(izq, text=texto, variable=self.aj[clave], style="Panel.TCheckbutton").pack(anchor="w")
        self.bt_opciones = ttk.Button(izq, text="Opciones avanzadas…", style="Fantasma.TButton", command=self.opciones_avanzadas)
        self.bt_opciones.pack(anchor="w", pady=(8 if self.compacto else 16, 0))
        for clave in ("tc", "niveles", "ficha_tecnica", "md5", "medidor_audio"):
            self.aj[clave].trace_add("write", lambda *a: self.leer_ajustes())
        self.aj["formato"].bind("<<ComboboxSelected>>", lambda e: self.leer_ajustes())

        centro = ttk.Frame(p, style="Fondo.TFrame", padding=(12, 10) if self.compacto else (20, 16))
        centro.pack(side="left", fill="both", expand=True)
        fila = ttk.Frame(centro, style="Fondo.TFrame")
        fila.pack(fill="x")
        ttk.Label(fila, text="Cola de exportación", style="Grande.TLabel" if self.compacto else "Titulo.TLabel").pack(side="left")
        self.lbl_cola = ttk.Label(fila, text="", style="Suave.TLabel")
        self.lbl_cola.pack(side="left", padx=14)
        fantasma = "Fantasma.Compacta.TButton" if self.compacto else "Fantasma.TButton"
        ttk.Button(fila, text="Ninguno", style=fantasma, command=lambda: self.marcar_todos(False)).pack(side="right")
        ttk.Button(fila, text="Todos", style=fantasma, command=lambda: self.marcar_todos(True)).pack(side="right", padx=6)
        caja = ttk.Frame(centro, style="Fondo.TFrame")
        caja.pack(fill="both", expand=True, pady=(12, 0))
        cols = ("si", "bruto", "dur", "estado", "calidad")
        self.tv = ttk.Treeview(caja, columns=cols, show="headings", selectmode="browse", height=5 if self.compacto else 10)
        anchos = (34, 220, 80, 170, 110) if self.compacto else (40, 300, 90, 240, 130)
        for c, t, w, st in zip(cols, ("", "BRUTO", "DURACIÓN", "ESTADO", "COMPROBACIÓN"), anchos, (False, True, False, True, False)):
            self.tv.heading(c, text=t)
            self.tv.column(c, width=w, anchor="center" if c == "si" else "w", stretch=st)
        self.tv.tag_configure("fuera", foreground=tema.SUAVE)
        self.tv.tag_configure("mal", foreground=tema.AVISO)
        self.tv.tag_configure("bien", foreground=tema.BIEN)
        self.tv.tag_configure("activo", foreground=tema.ACENTO)
        sb = ttk.Scrollbar(caja, orient="vertical", command=self.tv.yview)
        self.tv.configure(yscrollcommand=sb.set)
        self.tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tv.bind("<Button-1>", self.pulsar_cola)
        self.tv.bind("<space>", lambda e: self.cambiar_marca(self.tv.focus()))
        ttk.Label(centro, text="Clic en la casilla para incluir o quitar un bruto. Los de piezas vienen sin marcar.",
                  style="Suave.TLabel").pack(anchor="w", pady=(4, 0))

        tarjetas = ttk.Frame(centro, style="Fondo.TFrame")
        tarjetas.pack(fill="x", pady=(14, 0))
        t = tema.Tarjeta(tarjetas, "Espacio")
        t.pack(side="left", fill="both", expand=True)
        self.titulo_espacio = t.winfo_children()[0]
        self.barra_espacio = ttk.Progressbar(t, mode="determinate", maximum=100)
        self.barra_espacio.pack(fill="x")
        self.lbl_espacio = ttk.Label(t, text="", style="Tarjeta.TLabel")
        self.lbl_espacio.pack(anchor="w", pady=(6, 0))
        t = tema.Tarjeta(tarjetas, "Tiempo")
        t.pack(side="left", fill="both", expand=True, padx=(14, 0))
        self.lbl_tiempo = ttk.Label(t, text="", style="Tarjeta.TLabel", wraplength=260 if self.compacto else 380, justify="left")
        self.lbl_tiempo.pack(anchor="w")

        pie = ttk.Frame(centro, style="Fondo.TFrame")
        pie.pack(fill="x", pady=(14, 0))
        self.bt_exportar = ttk.Button(pie, text="Exportar", style="Principal.TButton", command=self.exportar)
        self.bt_exportar.pack(side="right")
        self.bt_parar_exp = ttk.Button(pie, text="■  Detener", style="Detener.TButton", command=self.detener)
        self.bt_parar_exp.pack(side="right", padx=10)
        self.bt_parar_exp.state(["disabled"])  # solo con algo en marcha
        self.lbl_motivo = ttk.Label(pie, text="", style="Aviso.TLabel", wraplength=280 if self.compacto else 560, justify="right")
        self.lbl_motivo.pack(side="right", padx=10)
        if not self.compacto:
            ttk.Label(pie, text="Se puede detener y seguir otro día.", style="Suave.TLabel").pack(side="left")
        self.contenido_exportar = [izq, centro]

    def preparar_exportar(self):
        """Carga la cola (brutos del análisis con el montaje guardado) al entrar en la página, si cambió algo."""
        from tkinter import messagebox
        da = self.da
        if getattr(self, "aviso_exportar", None):
            self.aviso_exportar.destroy()
            self.aviso_exportar = None
        carpeta = self.analisis_actual()
        falta = None
        if not carpeta:
            falta = ("Primero analiza el disco", "Para exportar hace falta el análisis del disco elegido. Ve a 1 · Disco y pulsa \"Analizar disco\".")
        elif not self.brutos.get():
            falta = ("Falta la carpeta de brutos", "Elige en 1 · Disco dónde guardar los brutos (un disco con espacio).")
        elif self.estado["proyectos"] == []:
            falta = ("Ningún proyecto elegido", "En 1 · Disco, pulsa \"Elegir proyectos\" y marca al menos uno.")
        elif self.faltan_en_analisis(carpeta):
            falta = ("El análisis no tiene esos proyectos", self.faltan_en_analisis(carpeta))
        if falta:
            for w in self.contenido_exportar:
                w.pack_forget()
            self.aviso_exportar = self.aviso_en("exportar", falta[0], falta[1], ("← Ir a 1 · Disco", lambda: self.ir("disco")))
            return
        if not self.contenido_exportar[0].winfo_manager():
            self.contenido_exportar[0].pack(side="left", fill="y")
            self.contenido_exportar[1].pack(side="left", fill="both", expand=True)
        clave = (str(carpeta), self.brutos.get(), tuple(self.estado["proyectos"] or ()))
        if self.exp and self.exp["clave"] == clave:
            self.pintar_cola()
            return
        if self.estado["ocupado"] == "exportacion":  # no se rehace la cola mientras exporta
            return
        self.raiz.configure(cursor="watch")
        self.raiz.update()
        try:
            resumen, cfg = da.resumen_exportacion(carpeta, self.brutos.get(), self.estado["proyectos"])
        except Exception as e:
            da.LOG.error("Cola de exportación: %s\n%s", e, traceback.format_exc())
            messagebox.showerror("Exportar", "No se ha podido preparar la cola: %s" % e, parent=self.raiz)
            return
        finally:
            self.raiz.configure(cursor="")
        anterior = self.exp or {}
        piezas = bool(cfg.get("exportar_piezas", False))
        decisiones = self.hoja["decisiones"]  # los descartados en la hoja salen sin marcar
        marcados = {f["nombre"] for f in resumen["filas"] if (piezas or f["tipo"] != "piezas") and not hi.descartado(decisiones.get(f["proyecto"]))}
        if anterior.get("carpeta") == str(carpeta):  # mismo análisis: se respetan las casillas tocadas a mano
            marcados = {n for n in marcados if n not in anterior["desmarcados"]} | (anterior["marcados"] & {f["nombre"] for f in resumen["filas"]})
        self.exp = {"clave": clave, "carpeta": str(carpeta), "resumen": resumen, "cfg": anterior.get("cfg") or cfg, "marcados": marcados,
                    "desmarcados": anterior.get("desmarcados", set()) if anterior.get("carpeta") == str(carpeta) else set(),
                    "estados": {}, "resultados": self.resultados_previos(), "pistas_a_mano": anterior.get("pistas_a_mano", False)}
        self.poner_ajustes(self.exp["cfg"])
        self.pintar_cola()

    def resultados_previos(self):
        """Brutos ya exportados en esa carpeta (brutos_resultado.json): se ven como hechos en la cola."""
        try:
            res = json.loads((Path(self.brutos.get()) / "brutos_resultado.json").read_text(encoding="utf-8"))
            return {r["proyecto"]: r for r in res if self.da.exportar_brutos.exportado_entero(r)}
        except Exception:
            return {}

    def poner_ajustes(self, cfg):
        self.poniendo = True
        self.aj["formato"].current(0 if cfg.get("formato_salida", "xdcam_hd50") == "xdcam_hd50" else 1)
        self.aj["tc"].set(cfg.get("timecode_inicio", "00:00:00:00"))
        self.aj["niveles"].set(cfg.get("niveles_audio", "sin_tocar"))
        for clave in ("ficha_tecnica", "md5", "medidor_audio"):
            self.aj[clave].set(bool(cfg.get(clave)))
        self.poniendo = False
        self.pintar_pistas()

    def leer_ajustes(self):
        if getattr(self, "poniendo", False) or not self.exp:
            return
        cfg = self.exp["cfg"] = dict(self.exp["cfg"])
        cfg["formato_salida"] = "xdcam_hd50" if self.aj["formato"].current() == 0 else "auto"
        cfg["timecode_inicio"] = self.aj["tc"].get().strip()
        cfg["niveles_audio"] = self.aj["niveles"].get()
        for clave in ("ficha_tecnica", "md5", "medidor_audio"):
            cfg[clave] = self.aj[clave].get()
        self.pintar_pistas()
        self.revisar_exportar()

    def pistas_max(self):
        filas = [f for f in self.exp["resumen"]["filas"] if f["nombre"] in self.exp["marcados"]] or self.exp["resumen"]["filas"]
        return max((f["pistas"] for f in filas), default=0)

    def pintar_pistas(self):
        """4 | 8 pistas: marcado lo que sale del material, salvo que se haya elegido a mano."""
        cfg, maximo = self.exp["cfg"], self.pistas_max()
        auto = self.da.exportar_brutos.pistas_salida(maximo, dict(cfg, pistas_audio="max", formato_salida="xdcam_hd50"))
        if cfg.get("pistas_audio", "max") in (4, 8):
            self.aj["pistas"].set(cfg["pistas_audio"])
            nota = "Elegido a mano. El material trae como mucho %d pistas por clip." % maximo
        else:
            self.aj["pistas"].set(auto)
            nota = "Elegido según el material: como mucho %d pistas por clip." % maximo
        if cfg.get("formato_salida") == "auto":
            nota += " En formato mayoritario se exportan las del material."
        self.sel_pistas.pintar()
        self.lbl_pistas.configure(text=nota)

    def pistas_elegidas(self):
        if self.exp:
            self.exp["cfg"] = dict(self.exp["cfg"], pistas_audio=int(self.aj["pistas"].get()))
            self.pintar_pistas()
            self.revisar_exportar()

    def opciones_avanzadas(self):
        if not self.exp or self.estado["ocupado"]:
            return
        resumen = dict(self.exp["resumen"])
        filas = [f for f in resumen["filas"] if f["nombre"] in self.exp["marcados"]]
        resumen.update(brutos=[f["base"] for f in filas], segundos=sum(f["segundos"] for f in filas),
                       pistas_max=max((f["pistas"] for f in filas), default=0))
        cfg = vm.dialogo_opciones(self.raiz, self.exp["cfg"], resumen, self.da.guardar_config_brutos)
        if cfg is not None:
            self.exp["cfg"] = cfg
            self.poner_ajustes(cfg)
            self.pintar_cola()

    def pulsar_cola(self, e):
        fila = self.tv.identify_row(e.y)
        if fila and self.tv.identify_column(e.x) == "#1":
            self.cambiar_marca(fila)
            return "break"

    def cambiar_marca(self, nombre):
        if not nombre or not self.exp or self.estado["ocupado"] == "exportacion":
            return
        if nombre in self.exp["marcados"]:
            self.exp["marcados"].discard(nombre)
            self.exp["desmarcados"].add(nombre)
        else:
            self.exp["marcados"].add(nombre)
            self.exp["desmarcados"].discard(nombre)
        self.pintar_cola()

    def marcar_todos(self, si):
        if not self.exp or self.estado["ocupado"] == "exportacion":
            return
        nombres = {f["nombre"] for f in self.exp["resumen"]["filas"]}
        self.exp["marcados"] = set(nombres) if si else set()
        self.exp["desmarcados"] = set() if si else set(nombres)
        self.pintar_cola()

    def pintar_cola(self):
        e = self.exp
        if not e:
            return
        foco = self.tv.focus()
        self.tv.delete(*self.tv.get_children())
        for f in e["resumen"]["filas"]:
            n = f["nombre"]
            res = e["resultados"].get(n)
            estado = e["estados"].get(n) or ("Exportado antes" if res else "En espera" if n in e["marcados"] else "No se exporta")
            calidad = texto_calidad(res)
            tag = ("mal",) if calidad == "NO CONFORME" or estado.startswith(("ERROR", "SIN ESPACIO", "AVISO", "INCOMPLETO")) else \
                ("activo",) if n in e["estados"] and not res else ("bien",) if res else () if n in e["marcados"] else ("fuera",)
            nombre = n + ("   · piezas" if f["tipo"] == "piezas" else "")
            self.tv.insert("", "end", iid=n, tags=tag, values=("☑" if n in e["marcados"] else "☐", nombre, vm.fmt_h(f["segundos"]), estado, calidad))
        if foco and self.tv.exists(foco):
            self.tv.focus(foco)
        filas = [f for f in e["resumen"]["filas"] if f["nombre"] in e["marcados"]]
        self.lbl_cola.configure(text="%d de %d brutos · %s de material" % (len(filas), len(e["resumen"]["filas"]), vm.fmt_h(sum(f["segundos"] for f in filas))))
        self.pintar_pistas()
        self.revisar_exportar()

    def revisar_exportar(self):
        """Espacio, tiempo y si se puede exportar (si no, el motivo junto al botón)."""
        if not getattr(self, "bt_exportar", None):
            return
        e, da = self.exp, self.da
        if not e:
            self.bt_exportar.state(["disabled"])
            return
        cfg = e["cfg"]
        filas = [f for f in e["resumen"]["filas"] if f["nombre"] in e["marcados"]]
        pendientes = [f for f in filas if f["nombre"] not in e["resultados"]]
        pistas = int(self.aj["pistas"].get()) if cfg.get("formato_salida", "xdcam_hd50") == "xdcam_hd50" else self.pistas_max()
        necesario = sum(vm.espacio_necesario(f["segundos"], pistas) for f in pendientes)
        libre = vm.espacio_libre(self.brutos.get()) if self.brutos.get() else None
        unidad = Path(self.brutos.get()).anchor or self.brutos.get()
        self.titulo_espacio.configure(text=("Espacio en %s" % unidad).upper())
        if libre is None:
            self.barra_espacio.configure(value=0)
            self.lbl_espacio.configure(text="Hacen falta unos %s · no se puede leer el espacio libre" % gb(necesario), style="Tarjeta.TLabel")
        else:
            self.barra_espacio.configure(value=min(100, 100 * necesario / max(libre, 1)))
            self.lbl_espacio.configure(text="Hacen falta unos %s · libres %s%s" % (gb(necesario), gb(libre), "  ·  NO CABE" if necesario > libre else ""),
                                       style="Tarjeta.Aviso.TLabel" if necesario > libre else "Tarjeta.TLabel")
        self.pintar_tiempo(pendientes)
        nombres = [cfg.get("prefijo_fichero", "") + f["base"] for f in filas]
        errores = da.exportar_brutos.validar_opciones(cfg) + da.exportar_brutos.validar_nombres(nombres)
        if not filas:
            errores.append("Marca al menos un bruto en la cola.")
        if libre is not None and necesario > libre:
            errores.append("No cabe en la carpeta de brutos: libera espacio o elige otro disco.")
        if not da.localizar_ffmpeg()[0]:
            errores.append("Falta ffmpeg (carpeta bin o PATH).")
        if self.estado["ocupado"]:
            errores = ["Trabajando…"]
        self.bt_exportar.configure(text="Exportar %d bruto%s" % (len(filas), "" if len(filas) == 1 else "s"))
        self.bt_exportar.state(["disabled"] if errores else ["!disabled"])
        self.lbl_motivo.configure(text="\n".join(errores[:4]) if errores != ["Trabajando…"] else "")
        self.bt_opciones.state(["disabled"] if self.estado["ocupado"] else ["!disabled"])

    def pintar_tiempo(self, pendientes):
        c = self.cronometro
        if c and c.get("segundos_hechos"):
            ritmo = c["tardado"] / c["segundos_hechos"]
            queda = ritmo * max(0.0, c["segundos_total"] - c["segundos_hechos"])
            self.lbl_tiempo.configure(text="Queda aproximadamente %s (calculado con los brutos ya terminados)" % vm.fmt_h(queda))
        elif self.estado["ocupado"] == "exportacion":
            self.lbl_tiempo.configure(text="Se calcula al terminar el primer bruto.")
        elif not pendientes:
            self.lbl_tiempo.configure(text="Nada pendiente: los brutos marcados ya están exportados.")
        else:
            material = sum(f["segundos"] for f in pendientes)
            self.lbl_tiempo.configure(text="%s de material por exportar. El tiempo se calcula al terminar el primer bruto "
                                      "(depende del ordenador y del disco)." % vm.fmt_h(material))

    def exportar(self, preguntar=True):
        from tkinter import messagebox
        da = self.da
        if self.estado["ocupado"] or not self.exp:
            return
        self.revisar_exportar()
        if "disabled" in self.bt_exportar.state():
            return
        if not escribible(self.brutos.get()):
            self.escribe("No se puede escribir en la carpeta de brutos: %s" % self.brutos.get())
            return messagebox.showwarning("Carpeta de brutos", "No se puede escribir en la carpeta de brutos:\n%s\n\nNo hay permiso o no "
                                          "está (por ejemplo, la carpeta de otro usuario o de otro PC, o un disco desconectado). Elige "
                                          "otra en 1 · Disco con \"Elegir…\" junto a Carpeta de brutos." % self.brutos.get(), parent=self.raiz)
        e = self.exp
        filas = [f for f in e["resumen"]["filas"] if f["nombre"] in e["marcados"]]
        if preguntar and not messagebox.askyesno("Exportar brutos", "Se exportan %d brutos con el análisis %s (no se repite) y el montaje guardado.\n\n"
                                   "Puede tardar muchas horas; se puede parar con Detener y seguir otro día.\n\n¿Empezar?"
                                   % (len(filas), Path(e["carpeta"]).name), parent=self.raiz):
            return
        da.PARAR.clear()
        e["estados"] = {}
        self.cronometro = {"inicio": time.time(), "segundos_total": sum(f["segundos"] for f in filas if f["nombre"] not in e["resultados"]),
                           "segundos_hechos": 0.0, "tardado": 0.0, "desde": time.time()}
        self.ocupar("exportacion")
        self.escribe("— %s — Exportación de brutos" % da.ahora_txt())
        threading.Thread(target=self.hilo_exportar, args=(e["carpeta"], self.brutos.get(), self.estado["proyectos"], dict(e["cfg"]),
                                                          [f["nombre"] for f in filas]), daemon=True).start()

    def hilo_exportar(self, carpeta, brutos, proyectos, cfg, solo):
        da = self.da
        try:
            res = da.exportar_desde_analisis(carpeta, brutos, progreso=lambda m: self.cola.put(("log", m)), proyectos_brutos=proyectos, cfg=cfg,
                                             solo_brutos=solo, evento=lambda ev: self.cola.put(("evento", ev)))
            ok = sum(1 for b in res if str(b["estado"]).startswith("OK"))
            self.cola.put(("exportado", (len(res), ok, da.PARAR.is_set(), brutos)))
        except da.OrigenPerdido as e:
            self.cola.put(("error", str(e)))
        except da.Detenido:
            self.cola.put(("exportado", (0, 0, True, brutos)))
        except Exception as e:
            da.LOG.error("Fallo: %s\n%s", e, traceback.format_exc())
            self.cola.put(("error", "%s\n\nDetalle en exportacion.log, en la carpeta de brutos." % e))

    def al_evento(self, ev):
        e = self.exp
        if not e:
            return
        n = ev.get("bruto")
        e["estados"][n] = texto_estado(ev)
        if ev["estado"] in ("terminado", "reanudado"):
            res = ev.get("resultado") or {}
            e["resultados"][n] = res
            # exportaciones largas: lo hecho va a la nube cada 15 min (el PC se apaga al acabar la jornada)
            if ev["estado"] == "terminado" and time.monotonic() - getattr(self, "subida_parcial", -1e9) > 900:
                self.subida_parcial = time.monotonic()
                self.sincronizar_hoja(datos=True, solo_datos_brutos=True)
            e["estados"][n] = texto_estado(ev)
            c = self.cronometro
            if c is not None:
                seg = next((f["segundos"] for f in e["resumen"]["filas"] if f["nombre"] == n), 0)
                if ev["estado"] == "reanudado":  # ya estaba fuera de la cuenta (brutos_resultado.json)
                    pass
                elif str(res.get("estado", "")).startswith(("OK", "AVISO")):
                    c["segundos_hechos"] += seg
                    c["tardado"] += time.time() - c["desde"]
                else:  # fallido: no cuenta para el ritmo
                    c["segundos_total"] = max(0.0, c["segundos_total"] - seg)
                c["desde"] = time.time()
        if self.tv.exists(n):
            self.pintar_cola()
            self.tv.see(n)

    # --- cola de mensajes, cierre y actualización -------------------------------------------------------------------

    def vaciar_cola(self):
        from tkinter import messagebox
        try:
            while True:
                tipo, msg = self.cola.get_nowait()
                if tipo == "log":
                    self.escribe(msg)
                    continue
                if tipo == "evento":
                    self.al_evento(msg)
                    continue
                if tipo == "vista_disco":
                    self.al_leer_disco(*msg)
                    continue
                if tipo == "hoja_leida":
                    self.al_leer_hoja(*msg)
                    continue
                if tipo == "hoja_ordenes":
                    self.al_recibir_ordenes(msg)
                    continue
                if tipo == "hoja_ejecutar":
                    self.ejecutar_orden(msg)
                    continue
                if tipo == "que_hay":
                    self.pintar_que_hay(*msg)
                    continue
                if tipo == "disco_prueba":
                    self.al_crear_prueba(msg)
                    continue
                if tipo == "que_hay_avance":
                    if self.v_que_hay is not None and self.v_que_hay.winfo_exists():
                        self.v_que_hay.lbl.configure(text=msg)
                    continue
                if tipo == "actualizacion":
                    if msg == "cambio_lanzado":  # el .bat espera a que se cierre para cambiar de versión y reabrir
                        self.raiz.destroy()
                        return
                    self.ocupar(None)
                    self.escribe("Versión al día (%s)." % self.da.BUILD if msg == "al_dia" else
                                 "No se ha podido buscar o instalar una versión nueva; se sigue con esta (%s)." % self.da.BUILD)
                    continue
                self.ocupar(None)
                self.cronometro = None
                if self.estado["cerrar"]:  # se pidió cerrar la ventana mientras trabajaba
                    self.raiz.destroy()
                    return
                if tipo in ("fin", "detenido_brutos", "exportado"):
                    self.sincronizar_hoja(datos=True)  # lo analizado y exportado, a la hoja de inventario
                elif tipo == "error":  # el fallo también: sus logs son lo que más sirve para arreglarlo
                    fallo, self.carpeta_fallo = getattr(self, "carpeta_fallo", None), None
                    self.sincronizar_hoja(datos=True, carpeta_datos=fallo if fallo and existe(fallo, carpeta=True) else None)
                # Lo mandado desde la hoja: el resultado se apunta en la orden y no se abre ninguna ventana (nadie la cerraría)
                remota = self.orden_actual if tipo in ("fin", "detenido_brutos", "detenido", "exportado", "error") else None
                if remota is not None:
                    self.orden_actual = None
                    self.cerrar_orden(remota, tipo, msg)
                with (sin_ventanas() if remota is not None else contextlib.nullcontext()):
                    self.final_de_trabajo(tipo, msg)
        except queue.Empty:
            pass
        self.raiz.after(200, self.vaciar_cola)

    def final_de_trabajo(self, tipo, msg):
        """Lo que se enseña al terminar un análisis o una exportación."""
        from tkinter import messagebox
        if tipo in ("fin", "detenido_brutos"):
            self.pintar_ultimo()
            if self.exp:
                self.exp["clave"] = None  # análisis nuevo: la cola se rehace al entrar (se conservan ajustes y casillas)
        if tipo == "fin" and self.falta:  # quedan clips sin media y no se ha mirado todo el disco: se pregunta ya
            b = self.falta
            if messagebox.askyesno("Terminado", "Diagnóstico terminado.\n\nInforme: %s\n\nZIP para enviar: %s\n\n"
                                   "⚠ %d clips de los bins no tienen media en lo que se ha mirado (por el nombre y en las "
                                   "carpetas del proyecto).\n\n¿Buscarlos ahora en todo el disco? Tarda %s; se puede "
                                   "detener. Si no, puedes hacerlo luego con \"Buscar en todo el disco…\" en \"Último análisis\"."
                                   % (msg + (sum(b["sin_media"].values()), self.da.texto_minutos(b.get("minutos", 0)))),
                                   parent=self.raiz):
                self.buscar_en_todo_el_disco(preguntar=False)
        elif tipo == "fin":
            messagebox.showinfo("Terminado", "Diagnóstico terminado.\n\nInforme: %s\n\nZIP para enviar: %s\n\n"
                                "Siguiente paso: 2 · Montaje (opcional) y 3 · Exportar." % msg, parent=self.raiz)
        elif tipo == "detenido_brutos":
            messagebox.showwarning("Detenido", "Exportación detenida. Los brutos terminados se conservan y el informe recoge lo hecho.\n\n"
                                   "Para seguir, exporta otra vez con las mismas carpetas: sigue por el bruto que faltaba.\n\n"
                                   "Informe: %s\n\nZIP para enviar: %s" % msg, parent=self.raiz)
        elif tipo == "detenido":
            messagebox.showwarning("Detenido", "Análisis detenido antes de terminar: no se ha generado informe.\n\n"
                                   "Al volver a lanzarlo empezará desde el principio.", parent=self.raiz)
        elif tipo == "exportado":
            total, ok, parado, carpeta_b = msg
            self.pintar_cola()
            (messagebox.showwarning if parado or ok < total else messagebox.showinfo)(
                "Brutos", "%s\n\n%d brutos, %d OK.\n\nCarpeta: %s\n(detalle en brutos_resultado.json y exportacion.log)"
                % ("Exportación detenida. Al volver a pulsar Exportar sigue por donde se quedó." if parado else "Exportación terminada.",
                   total, ok, carpeta_b), parent=self.raiz)
        elif tipo == "error":
            self.ultimo_aviso = str(msg).strip().splitlines()[0][:300] if str(msg).strip() else "error"
            messagebox.showerror("Error", msg, parent=self.raiz)


    def al_cerrar(self):
        from tkinter import messagebox
        if not self.estado["ocupado"]:
            if self.pantalla_origen and self.pantalla_origen.cambios:
                r = messagebox.askyesnocancel("Origen sin guardar", "Hay cambios en el origen del material sin guardar. ¿Guardarlos antes "
                                              "de cerrar?", parent=self.raiz)
                if r is None:
                    return
                if r:
                    self.pantalla_origen.al_guardar = None  # se cierra: no hace falta rehacer el montaje
                    self.pantalla_origen.guardar()
            if self.montaje and self.montaje.cambios:
                r = messagebox.askyesnocancel("Montaje sin guardar", "Hay cambios en el montaje sin guardar. ¿Guardarlos antes de cerrar?",
                                              parent=self.raiz)
                if r is None:
                    return
                if r:
                    self.montaje.guardar()
            self.cerrar_montaje()
            self.raiz.destroy()
            return
        if self.estado["ocupado"] == "actualizacion":
            return messagebox.showinfo("Actualizando", "Espera a que termine la actualización.", parent=self.raiz)
        if messagebox.askyesno("Está trabajando", "El programa está trabajando. ¿Detenerlo y cerrar la ventana?\n\n"
                               "Los brutos ya terminados se conservan.", parent=self.raiz):
            self.estado["cerrar"] = True
            self.da.PARAR.set()
            self.escribe("Deteniendo para cerrar... (unos segundos)")

    def buscar_actualizacion(self):
        from tkinter import messagebox
        da = self.da
        if self.estado["ocupado"]:
            return
        if not messagebox.askyesno("Buscar actualización", "Se consulta en GitHub si hay una versión más nueva que la %s y, si la hay, "
                                   "se descarga, se comprueba e instala, y el programa se vuelve a abrir.\n\n"
                                   "Se conserva la configuración (config_*.json). ¿Seguir?" % da.BUILD, parent=self.raiz):
            return
        self.ocupar("actualizacion")  # nunca se actualiza a mitad de un análisis o una exportación
        self.escribe("Buscando versión nueva en GitHub...")
        threading.Thread(target=lambda: self.cola.put(("actualizacion", da.actualizar.actualizar(
            da.BUILD, da.carpeta_base(), progreso=lambda m: self.cola.put(("log", m))))), daemon=True).start()


@contextlib.contextmanager
def sin_ventanas():
    """Mientras se hace una orden de la hoja no se abre ninguna ventana de aviso o pregunta: nadie las contestaría.
    Las preguntas se contestan "no" (o cancelar); lo que dirían va al registro del programa."""
    from tkinter import messagebox as mb
    nombres = ("showinfo", "showwarning", "showerror", "askyesno", "askokcancel", "askyesnocancel")
    viejas = {k: getattr(mb, k) for k in nombres}
    mb.showinfo = mb.showwarning = mb.showerror = lambda *a, **k: None
    mb.askyesno = mb.askokcancel = lambda *a, **k: False
    mb.askyesnocancel = lambda *a, **k: None
    try:
        yield
    finally:
        for k, f in viejas.items():
            setattr(mb, k, f)


def existe(ruta, carpeta=False):
    """¿Existe esa ruta (y es una carpeta, si se pide)? Una ruta sin permiso (la carpeta de otro usuario de Windows,
    recordada de otro PC en config_ventana.json), un disco que ya no está o un nombre imposible cuentan como que no:
    nunca un fallo al abrir el programa."""
    try:
        r = Path(ruta)
        return r.is_dir() if carpeta else r.exists()
    except (OSError, ValueError):
        return False


def escribible(carpeta):
    """¿Se puede escribir en esa carpeta (la del informe o la de brutos)? La crea si hace falta y prueba con un fichero vacío
    que se borra al momento. Nunca se usa con el disco de origen, que solo se lee."""
    if not carpeta:
        return False
    try:
        p = Path(carpeta)
        p.mkdir(parents=True, exist_ok=True)
        prueba = p / (".escribible_%d.tmp" % os.getpid())
        prueba.write_bytes(b"")
        prueba.unlink()
        return True
    except (OSError, ValueError):
        return False


def carpeta_usable(carpeta):
    """La carpeta recordada, si se puede usar; "" si es de otro usuario o de otro PC (sin permiso para mirarla o escribir en
    ella: C:\\Users\\admin\\Desktop copiado en config_ventana.json). Un disco que ahora no está conectado se recuerda igual."""
    if not carpeta:
        return ""
    try:
        if not Path(carpeta).exists():
            return carpeta  # quizá un disco externo sin conectar: se recuerda
    except (OSError, ValueError):
        return ""  # sin permiso para mirarla
    return carpeta if escribible(carpeta) else ""


def listar_todos(da, origen, extras=()):
    """Proyectos del disco y de los otros orígenes (los que se añaden con "＋ Añadir origen"), sin repetir nombres."""
    lista = list(da.listar_proyectos(origen))
    for extra in extras:
        if existe(extra, carpeta=True):
            vistos = {p["nombre"] for p in lista}
            lista += [p for p in da.listar_proyectos(extra) if p["nombre"] not in vistos]
    return sorted(lista, key=lambda x: x["nombre"].lower())


def lanzar(da):
    """Abre la ventana. da: el módulo diagnostico_avid."""
    app = App(da)
    app.raiz.mainloop()
    return app
