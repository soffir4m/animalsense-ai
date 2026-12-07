"""Paneles de consulta y revisión para AnimalSense AI."""

from __future__ import annotations

from base64 import b64encode
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from hashlib import blake2s
from html import escape
from io import BytesIO
from math import ceil
from typing import Any
from uuid import uuid4

import altair as alt
import pandas as pd
import streamlit as st
from PIL import Image

from app.dataset import original_admitido
from app.filtros import (DECISIONES as _DECISIONES, ESPECIES, MODELO as _MODELO, SIN_REVISION,
                         Fila, Filtros, abrir, buscar_eventos, cambiar_pagina, captura_coincide, captura_visible,
                         destino_directo, especie_canonica, especie_texto, fecha_local, paginar, vista_filtros)
from app.repositorio import ErrorWeb, RepositorioRevisor, datos_revision


_VERDES = ["#183B30", "#426556", "#71877A", "#DCE5DF"]
_MOTIVOS = {
    "omitida_por_presencia_humana": "Presencia humana detectada",
    "omitida_por_privacidad_indeterminada": "Privacidad indeterminada",
    "omitida_sin_animales": "Sin animales válidos en el fotograma",
    "almacenamiento_desactivado": "Captura local desactivada",
}
_BANDEJAS_REVISION = ("Pendientes", "Aceptación automática", "Ya revisados")


def _caption_literal(texto: str) -> None:
    """Inserta solo texto en la etiqueta, sin pasar por el parser de Markdown."""
    st.html(f'<p class="as-metadato">{escape(texto)}</p>')


def _tabla_detalles(filas: list[tuple[str, str]]) -> None:
    contenido = "".join(
        f'<tr><th scope="row">{escape(dato)}</th><td>{escape(valor)}</td></tr>' for dato, valor in filas
    )
    st.html('<table class="as-tabla-detalle"><thead><tr><th scope="col">Dato</th><th scope="col">Valor</th>'
            f'</tr></thead><tbody>{contenido}</tbody></table>')


def _fecha_texto(valor: str | None) -> str:
    instante = fecha_local(valor)
    return instante.strftime("%d/%m/%Y · %H:%M:%S") if instante else "Sin fecha"


def _confianza(valor: float | None) -> str:
    return "—" if valor is None else f"{valor:.1%}".replace(".", ",").replace("%", " %")


@dataclass
class Panel:
    """Índices de consulta locales al rerun de una sesión autenticada."""

    eventos: list[Fila]
    capturas: list[Fila]
    revisiones: list[Fila]
    dispositivos: list[Fila]
    por_evento: dict[str, list[Fila]] = field(init=False, default_factory=lambda: defaultdict(list))
    por_captura: dict[str, list[Fila]] = field(init=False, default_factory=lambda: defaultdict(list))
    imagenes: dict[str, Fila] = field(init=False, default_factory=dict)
    nombres: dict[str, str] = field(init=False, default_factory=dict)
    por_id_evento: dict[str, Fila] = field(init=False, default_factory=dict)

    def __post_init__(self) -> None:
        self.imagenes = {f["id_captura"]: f for f in self.capturas}
        self.por_id_evento = {f["id_evento"]: f for f in self.eventos}
        self.nombres = {f["id_dispositivo"]: f["nombre"] for f in self.dispositivos}
        # Una fecha de revisión es obligatoria. El UUID desempata fechas idénticas.
        for fila in sorted(self.revisiones, key=lambda f: (fecha_local(f["fecha_revision"]), f["id_revision"]), reverse=True):
            self.por_evento[fila["id_evento"]].append(fila)
        for fila in self.eventos:
            if fila["id_captura"] is not None:
                self.por_captura[fila["id_captura"]].append(fila)

    def dispositivo(self, fila: Fila) -> str:
        return self.nombres.get(fila["id_dispositivo"], fila["id_dispositivo"])

    def ultima_revision(self, fila: Fila) -> Fila | None:
        historial = self.por_evento.get(fila["id_evento"], [])
        return historial[0] if historial else None

    def revision(self, fila: Fila) -> str:
        revision = self.ultima_revision(fila)
        return _DECISIONES[revision["resultado_validacion"]] if revision else SIN_REVISION

    def especie_revisada(self, fila: Fila) -> str:
        revision = self.ultima_revision(fila)
        if not revision or revision["resultado_validacion"] == "falso_positivo":
            return "—"
        return especie_texto(especie_canonica(revision["especie_corregida"] or fila["especie_predominante"]))

    def con_evidencia(self, fila: Fila) -> bool:
        """Distingue una captura visible de una referencia sin archivo disponible."""
        return captura_visible(self.imagenes.get(fila["id_captura"]))

    def pendiente(self, fila: Fila) -> bool:
        return fila["estado_revision"] == "revision_humana" and self.revision(fila) == SIN_REVISION

    def indicadores(self) -> dict[str, int]:
        con_evidencia = sum(self.con_evidencia(fila) for fila in self.eventos)
        return {
            "Eventos registrados": len(self.eventos), "Capturas": len(self.capturas),
            "Pendientes de revisión": sum(self.pendiente(fila) for fila in self.eventos),
            "Revisiones realizadas": len(self.revisiones), "Eventos con evidencia": con_evidencia,
            "Eventos sin evidencia": len(self.eventos) - con_evidencia,
        }


def _texto_evento(panel: Panel, fila: Fila) -> str:
    return (f"{especie_texto(fila['especie_predominante'])} · {_fecha_texto(fila['fecha_inicio'])} "
            f"· {panel.dispositivo(fila)} · {fila['id_evento'][:8]}")


def _tabla_eventos(panel: Panel, filas: list[Fila], *, clave: str | None = None) -> Fila | None:
    registros = []
    for fila in filas:
        registro = {
            "Fecha de observación": _fecha_texto(fila["fecha_inicio"]),
            "Especie original": especie_texto(fila["especie_predominante"]),
            "Especie revisada": panel.especie_revisada(fila),
            "Revisión humana": panel.revision(fila),
            "Evidencia": "Disponible" if panel.con_evidencia(fila) else "Sin evidencia",
            "Confianza media": _confianza(fila["confianza_promedio"]),
            "Duración": f"{fila['duracion_observada_segundos']:.2f} s",
            "Dispositivo": panel.dispositivo(fila),
            "Estado del modelo": _MODELO[fila["estado_revision"]],
        }
        registros.append(registro)
    if not registros:
        st.info("No hay eventos para mostrar.")
        return None
    tabla = st.dataframe(
        registros, hide_index=True, width="stretch",
        key=clave, on_select="rerun" if clave else "ignore", selection_mode="single-row",
        column_config={"Fecha de observación": st.column_config.TextColumn("Observación", width=164),
                       "Especie original": st.column_config.TextColumn(width=130),
                       "Especie revisada": st.column_config.TextColumn(width=130),
                       "Revisión humana": st.column_config.TextColumn(width=150),
                       "Evidencia": st.column_config.TextColumn(width=112),
                       "Confianza media": st.column_config.TextColumn(width=122),
                       "Duración": st.column_config.TextColumn(width=85)},
    )
    return filas[tabla.selection.rows[0]] if clave and tabla.selection.rows else None


def _grafico(valores: list[dict[str, Any]], x: str, y: str, *, tipo: str = "barra") -> None:
    if not valores:
        st.info("Sin datos para este gráfico.")
        return
    datos = alt.Chart(pd.DataFrame(valores))
    if tipo == "linea":
        dias = sorted({v[x] for v in valores})
        paso = max(1, ceil(len(dias) / 7))
        marcas = [alt.DateTime(year=int(d[:4]), month=int(d[5:7]), date=int(d[8:]), utc=True) for d in dias[::paso]]
        grafico = datos.mark_line(point=True, color=_VERDES[0]).encode(
            x=alt.X(f"{x}:T", title=x, scale=alt.Scale(type="utc"),
                    axis=alt.Axis(values=marcas, format="%d/%m/%y", labelOverlap="greedy")),
            y=alt.Y(f"{y}:Q", title=y, scale=alt.Scale(zero=True)),
            tooltip=[alt.Tooltip(f"{x}:T", format="%d/%m/%Y"), alt.Tooltip(f"{y}:Q")],
        )
    elif tipo == "hora":
        grafico = datos.mark_bar(color=_VERDES[1], cornerRadiusEnd=4).encode(
            x=alt.X(f"{x}:O", sort="ascending", title=x, axis=alt.Axis(labelAngle=0, labelOverlap=True)),
            y=alt.Y(f"{y}:Q", title=y, scale=alt.Scale(zero=True)),
            tooltip=[alt.Tooltip(f"{x}:O"), alt.Tooltip(f"{y}:Q")],
        )
    else:
        porcentaje = tipo == "porcentaje"
        escala = alt.Scale(domain=[0, 100]) if porcentaje else alt.Scale(zero=True)
        grafico = datos.mark_bar(color=_VERDES[0], cornerRadiusEnd=4).encode(
            x=alt.X(f"{y}:Q", title=y, scale=escala),
            y=alt.Y(f"{x}:N", sort="-x", title=None, axis=alt.Axis(labelLimit=220)),
            tooltip=[alt.Tooltip(f"{x}:N"), alt.Tooltip(f"{y}:Q", format=".1f" if porcentaje else "d")],
        )
    grafico = (grafico.properties(height=224, background="#FFFFFF")
               .configure(font="Poppins")
               .configure_axis(labelFont="Poppins", titleFont="Poppins", labelFontSize=12, titleFontSize=12,
                               titleFontWeight=500, labelColor="#426556", titleColor="#183B30", gridColor="#EAF0EC")
               .configure_title(font="Poppins", fontWeight=600)
               .configure_legend(labelFont="Poppins", titleFont="Poppins")
               .configure_view(stroke=None))
    st.altair_chart(grafico, theme=None, width="stretch")


def _conteos(valores: Counter[str], campo: str, medida: str = "Eventos") -> list[Fila]:
    return [{campo: nombre, medida: cantidad} for nombre, cantidad in sorted(valores.items())]


def _por_fecha(filas: list[Fila]) -> list[Fila]:
    fechas = Counter(instante.date().isoformat() for f in filas if (instante := fecha_local(f["fecha_inicio"])))
    return _conteos(fechas, "Fecha")


def _cabecera(titulo: str, bajada: str) -> None:
    st.title(titulo)
    st.caption(bajada)


def resumen(panel: Panel, _repo: RepositorioRevisor) -> None:
    _cabecera("Resumen", "Apariciones registradas por el sistema de monitoreo animal.")
    indicadores = list(panel.indicadores().items())
    for inicio in (0, 3):
        for col, (etiqueta, valor) in zip(st.columns(3), indicadores[inicio:inicio + 3]):
            col.metric(etiqueta, valor, border=True)
    izquierda, derecha = st.columns(2)
    with izquierda.container(border=True, key="tarjeta_resumen_especies"):
        st.subheader("Eventos por especie")
        _grafico(_conteos(Counter(especie_texto(f["especie_predominante"]) for f in panel.eventos), "Especie"),
                 "Especie", "Eventos")
    with derecha.container(border=True, key="tarjeta_resumen_fechas"):
        st.subheader("Eventos por fecha")
        _grafico(_por_fecha(panel.eventos), "Fecha", "Eventos", tipo="linea")
    st.caption("La serie usa las fechas de observación disponibles en hora de Costa Rica.")
    izquierda, derecha = st.columns(2)
    with izquierda.container(border=True, key="tarjeta_resumen_estados"):
        st.subheader("Estado asignado por el modelo")
        _grafico(_conteos(Counter(_MODELO[f["estado_revision"]] for f in panel.eventos), "Estado"), "Estado", "Eventos")
    with derecha.container(border=True, key="tarjeta_resumen_evidencias"):
        st.subheader("Disponibilidad de evidencia")
        _grafico(_conteos(Counter("Con evidencia" if panel.con_evidencia(f) else "Sin evidencia"
                                 for f in panel.eventos), "Evidencia"), "Evidencia", "Eventos")
    st.subheader("Eventos recientes")
    _tabla_eventos(panel, panel.eventos[:6])
    st.caption("La aceptación automática es un estado del modelo. La confirmación humana se registra en Revisiones.")


def _elegir_evento(panel: Panel, filas: list[Fila], clave: str, *, etiqueta: str = "Selecciona un evento") -> Fila | None:
    candidatas = {f["id_evento"]: f for f in filas}
    if clave in st.session_state and st.session_state[clave] not in candidatas:
        del st.session_state[clave]
    seleccion = st.selectbox(etiqueta, candidatas, format_func=lambda i: _texto_evento(panel, candidatas[i]),
                             key=clave, index=None, placeholder="Seleccionar evento", filter_mode=None)
    return candidatas.get(seleccion)


def _detalle_evento(panel: Panel, fila: Fila) -> None:
    st.subheader(especie_texto(fila["especie_predominante"]))
    _caption_literal(f"{panel.dispositivo(fila)} · {_MODELO[fila['estado_revision']]} · {panel.revision(fila)}")
    _tabla_detalles([
        ("Inicio de observación", _fecha_texto(fila["fecha_inicio"])),
        ("Fin de observación", _fecha_texto(fila["fecha_fin"])),
        ("Fecha de registro en Supabase", _fecha_texto(fila["fecha_registro"])),
        ("Categoría", "Principal" if fila["categoria"] == "principal" else "Otra especie"),
        ("Especie revisada", panel.especie_revisada(fila)),
        ("Duración / observaciones", f"{fila['duracion_observada_segundos']:.2f} s · {fila['cantidad_observaciones']}"),
        ("Confianza promedio / máxima", f"{_confianza(fila['confianza_promedio'])} · {_confianza(fila['confianza_maxima'])}"),
        ("Fuente / tramo", f"{fila['id_fuente']} · {fila['tramo'] or 'Sin dato'}"),
        ("Último bloqueo de captura", _MOTIVOS.get(fila.get("ultimo_bloqueo_captura"), "Sin bloqueo registrado")),
    ])


def _acciones_evento(panel: Panel, fila: Fila, area: str) -> None:
    captura = panel.imagenes.get(fila["id_captura"])
    a, b = st.columns(2)
    a.button("Ver evidencia", key=f"{area}_ver", on_click=abrir, args=("evidencias", fila["id_captura"]),
             disabled=not captura_visible(captura), width="stretch")
    if area == "eventos":
        b.button("Revisar evento", key=f"{area}_revisar", on_click=abrir, args=("revisiones", fila["id_evento"]),
                 width="stretch")
    else:
        _boton_dataset(b, panel, captura, f"{area}_dataset")


def eventos(panel: Panel, _repo: RepositorioRevisor) -> None:
    _cabecera("Eventos", "Apariciones observadas · Hora de Costa Rica.")
    filtros = vista_filtros("eventos", panel)
    ordenes = {"Fecha de observación": "fecha_inicio", "Confianza promedio": "confianza_promedio",
               "Duración": "duracion_observada_segundos"}
    a, b = st.columns([2, 1])
    orden = a.selectbox("Ordenar por", ordenes, key="eventos_orden", filter_mode=None,
                        on_change=cambiar_pagina, args=("eventos",))
    sentido = b.selectbox("Dirección", ("Descendente", "Ascendente"), key="eventos_sentido", filter_mode=None,
                          on_change=cambiar_pagina, args=("eventos",))
    campo = ordenes[orden]
    filas = buscar_eventos(panel, filtros)
    con_valor = [f for f in filas if f[campo] is not None]
    valor = (lambda f: fecha_local(f[campo])) if campo == "fecha_inicio" else (lambda f: f[campo])
    filas = sorted(con_valor, key=valor, reverse=sentido == "Descendente") + [f for f in filas if f[campo] is None]
    pagina = paginar(filas, "eventos", ("evento encontrado", "eventos encontrados"))
    if not pagina:
        st.info("Ningún evento coincide con estos filtros.")
        return
    st.caption("Selecciona una fila para abrir sus acciones y detalles.")
    claves = "|".join(f["id_evento"] for f in pagina).encode()
    if fila := _tabla_eventos(panel, pagina, clave=f"eventos_tabla_{blake2s(claves, digest_size=8).hexdigest()}"):
        with st.container(border=True, key="tarjeta_detalle"):
            st.caption(f"UUID del evento · {fila['id_evento']}")
            _acciones_evento(panel, fila, "eventos")
            if not panel.con_evidencia(fila):
                st.info("Este evento no tiene evidencia visual disponible.")
            with st.expander("Detalles del evento"):
                _detalle_evento(panel, fila)


def _figura_privada(imagen: bytes, tipo: str, nombre: str, *, miniatura: bool = False) -> None:
    # Los bytes viajan en el delta de esta sesión, sin URL ni caché de medios.
    datos = b64encode(imagen).decode("ascii")
    clase = "as-evidencia as-miniatura" if miniatura else "as-evidencia"
    st.html(f'<figure class="{clase}"><img src="data:image/{tipo};base64,{datos}" '
            f'alt="{nombre}"><figcaption>{nombre}</figcaption></figure>')


def _mostrar_imagenes(repo: RepositorioRevisor, captura: Fila | None, clave: str, *, abierta: bool = False) -> bool:
    if not captura or captura.get("presencia_humana_detectada") is not False:
        st.info("Este evento no tiene evidencia visual disponible para la revisión.")
        return False
    variantes = [nombre for nombre in ("original", "anotada") if captura.get(f"ruta_{nombre}")]
    if not variantes:
        st.info("Esta captura no tiene archivos disponibles.")
        return False
    uid = captura["id_captura"]
    if not st.toggle("Mostrar imágenes privadas", value=abierta, key=f"mostrar_{clave}_{uid}"):
        return False
    nombres = {"original": "Original", "anotada": "Anotada", "comparar": "Comparar"}
    vista = st.radio("Vista de la captura", [*variantes, "comparar"] if len(variantes) == 2 else variantes,
                     format_func=nombres.__getitem__, horizontal=True, key=f"vista_{clave}_{uid}",
                     index=2 if len(variantes) == 2 else 0)
    seleccion = variantes if vista == "comparar" else [vista]
    vistas = st.columns(2) if vista == "comparar" else [st.container()]
    disponible = False
    for zona, variante in zip(vistas, seleccion):
        with zona:
            try:
                with st.spinner(f"Cargando imagen {variante}…"):
                    png = repo.imagen(captura, variante)
            except ErrorWeb as error:
                if error.codigo in ("sesion", "permiso"):
                    raise
                st.warning(str(error))
                continue
            _figura_privada(png, "png", nombres[variante])
            disponible = True
    return disponible


def _boton_dataset(zona, panel: Panel, captura: Fila | None, clave: str) -> None:
    uid = captura["id_captura"] if captura else None
    disponible = bool(captura and original_admitido(captura)
                      and any(panel.ultima_revision(f) for f in panel.por_captura.get(uid, ())))
    zona.button("Validar para dataset", key=clave, disabled=not disponible, on_click=abrir, args=("dataset", uid),
                help="La anotación requiere un original permitido y al menos un evento con revisión humana.",
                width="stretch")


def _acciones_captura(panel: Panel, captura: Fila, area: str) -> None:
    uid = captura["id_captura"]
    eventos = panel.por_captura.get(uid, [])
    if not eventos:
        st.caption("Sin eventos asociados.")
    if len(eventos) > 1:
        opciones = {f["id_evento"]: f for f in eventos}
        evento = st.radio("Evento asociado para revisar", opciones, index=None, key=f"{area}_evento_{uid}",
                          format_func=lambda i: f"{especie_texto(opciones[i]['especie_predominante'])} · Evento {i[:8]}")
        fila = opciones.get(evento)
    else:
        fila = eventos[0] if eventos else None
    a, b = st.columns(2)
    a.button("Revisar evento", key=f"{area}_revisar_{uid}", disabled=fila is None, on_click=abrir,
             args=("revisiones", fila["id_evento"] if fila else None), width="stretch")
    _boton_dataset(b, panel, captura, f"{area}_dataset_{uid}")


def _detalle_captura(panel: Panel, captura: Fila, repo: RepositorioRevisor) -> None:
    st.subheader("Detalle de la evidencia")
    st.caption(f"UUID de la captura · {captura['id_captura']}")
    _mostrar_imagenes(repo, captura, "galeria", abierta=True)
    _acciones_captura(panel, captura, "detalle_captura")
    with st.expander("Metadatos de la captura"):
        _tabla_detalles([
            ("Dispositivo", panel.dispositivo(captura)),
            ("Observación", _fecha_texto(captura["fecha_observacion"])),
            ("Guardado", _fecha_texto(captura["fecha_guardado"])),
            ("Cámara", captura["id_camara"] or "Sin dato"),
            ("Fotograma / tramo", f"{captura['numero_fotograma'] or 'Sin dato'} / {captura['tramo'] or 'Sin dato'}"),
            ("Resolución", f"{captura['ancho']} × {captura['alto']} px" if captura["ancho"] else "Sin dato"),
        ])
    st.subheader("Eventos asociados")
    _tabla_eventos(panel, panel.por_captura.get(captura["id_captura"], []))


def _datos_captura(panel: Panel, captura: Fila) -> Fila:
    eventos = panel.por_captura.get(captura["id_captura"], [])

    def resumir(valores) -> str:
        return ", ".join(dict.fromkeys(valor for valor in valores if valor != "—")) or "—"

    return {
        "Captura": captura["id_captura"][:8], "Observación": _fecha_texto(captura["fecha_observacion"]),
        "Especie original": resumir(especie_texto(f["especie_predominante"]) for f in eventos),
        "Especie revisada": resumir(panel.especie_revisada(f) for f in eventos),
        "Confianza media": resumir(_confianza(f["confianza_promedio"]) for f in eventos),
        "Revisión humana": resumir(panel.revision(f) for f in eventos),
        "Dispositivo": panel.dispositivo(captura), "Eventos asociados": len(eventos),
    }


def _miniatura(repo: RepositorioRevisor, captura: Fila) -> None:
    if not captura_visible(captura):
        st.caption("Imagen privada no disponible.")
        return
    variante = "original" if captura.get("ruta_original") else "anotada"
    try:
        png = repo.imagen(captura, variante)
        with Image.open(BytesIO(png), formats=["PNG"]) as imagen:
            if imagen.width * imagen.height > 32_000_000:
                raise ValueError("Resolución excesiva.")
            imagen.thumbnail((480, 270))
            salida = BytesIO()
            imagen.convert("RGB").save(salida, format="JPEG", quality=78)
    except ErrorWeb as error:
        if error.codigo in ("sesion", "permiso"):
            raise
        st.caption("Miniatura no disponible.")
    except (OSError, ValueError, Image.DecompressionBombError):
        st.caption("Miniatura no disponible.")
    else:
        _figura_privada(salida.getvalue(), "jpeg", "Imagen original" if variante == "original" else "Imagen anotada",
                        miniatura=True)


def evidencias(panel: Panel, repo: RepositorioRevisor) -> None:
    _cabecera("Evidencias", "Capturas privadas y apariciones asociadas.")
    if captura := destino_directo("evidencias", panel.imagenes, "La captura"):
        _detalle_captura(panel, captura, repo)
        return
    filtros = vista_filtros("evidencias", panel)
    filas = [c for c in panel.capturas if captura_coincide(panel, c, filtros)]
    vista = st.radio("Vista de resultados", ("Galería", "Tabla"), horizontal=True, key="evidencias_vista")
    pagina = paginar(filas, "evidencias", ("captura encontrada", "capturas encontradas"), tamanos=(6, 12))
    if not pagina:
        st.info("Ninguna captura coincide con estos filtros.")
        return
    if vista == "Tabla":
        st.dataframe([_datos_captura(panel, c) for c in pagina], hide_index=True, width="stretch",
                     column_config={"Observación": st.column_config.TextColumn(width=164),
                                    "Revisión humana": st.column_config.TextColumn(width=152)})
        opciones = {c["id_captura"]: _datos_captura(panel, c) for c in pagina}
        uid = st.selectbox("Captura para abrir", opciones, index=None, placeholder="Seleccionar captura",
                           filter_mode=None, format_func=lambda i: f"{opciones[i]['Captura']} · "
                           f"{opciones[i]['Especie original']} · {opciones[i]['Observación']}")
        st.button("Ver evidencia", disabled=uid is None, on_click=abrir, args=("evidencias", uid))
        if uid is not None:
            _acciones_captura(panel, panel.imagenes[uid], "tabla_capturas")
        return
    miniaturas = st.toggle("Mostrar miniaturas privadas", key="evidencias_miniaturas")
    columnas = st.columns(2)
    for indice, captura in enumerate(pagina):
        uid = captura["id_captura"]
        datos = _datos_captura(panel, captura)
        with columnas[indice % 2].container(border=True, key=f"tarjeta_galeria_{uid}"):
            st.markdown(f"**{datos['Especie original']}** · Captura {datos['Captura']}")
            _caption_literal(f"{datos['Observación']} · {datos['Dispositivo']}")
            if miniaturas:
                with st.spinner("Cargando miniatura…"):
                    _miniatura(repo, captura)
            _caption_literal(f"Especie revisada · {datos['Especie revisada']}")
            st.caption(f"{datos['Revisión humana']} · Confianza media {datos['Confianza media']}")
            st.button("Ver evidencia", key=f"evidencia_abrir_{uid}", on_click=abrir, args=("evidencias", uid),
                      width="stretch")
            _acciones_captura(panel, captura, "galeria")


def _historial(panel: Panel, fila: Fila) -> None:
    lista = panel.por_evento.get(fila["id_evento"], [])
    if not lista:
        st.info("Todavía no hay revisiones humanas para este evento.")
        return
    st.caption("El resultado efectivo es la última revisión registrada. Las decisiones anteriores siguen en el historial.")
    st.dataframe([
        {"Fecha de revisión": _fecha_texto(r["fecha_revision"]), "Decisión": _DECISIONES[r["resultado_validacion"]],
         "Especie corregida": especie_texto(r["especie_corregida"]) if r["especie_corregida"] else "—",
         "Observaciones": r["observaciones"] or "—"}
        for r in lista
    ], hide_index=True, width="stretch")


def _enviar_borrador(repo: RepositorioRevisor, borrador: Fila, *, desde_formulario: bool = False) -> None:
    try:
        with st.spinner("Guardando y verificando la revisión…"):
            repo.guardar_revision(borrador["evento"], borrador["uuid"], borrador["datos"])
    except ErrorWeb as error:
        if error.codigo in ("sesion", "permiso"):
            raise
        if error.codigo in ("rechazo", "conflicto"):
            st.session_state.pop("borrador_revision", None)
            st.session_state.pop("datos_panel", None)
            st.session_state["error_revision"] = str(error)
            st.rerun()
        if desde_formulario:
            st.session_state["error_revision"] = str(error)
            st.rerun()
        st.error(str(error))
        return
    st.session_state.pop("borrador_revision", None)
    st.session_state.pop("datos_panel", None)
    st.session_state["aviso_revision"] = "Revisión guardada y verificada en Supabase."
    st.session_state["revisiones_ultima_guardada"] = borrador["evento"]
    st.rerun()


def abrir_revision_evento(identificador: str | None) -> None:
    """Solicita abrir una aparición concreta desde otra página autenticada."""
    abrir("revisiones", identificador)


def _bandeja_revision(panel: Panel, fila: Fila) -> str:
    if panel.revision(fila) != SIN_REVISION:
        return "Ya revisados"
    return "Pendientes" if panel.pendiente(fila) else "Aceptación automática"


def _seleccion_revision(panel: Panel) -> Fila | None:
    filtros = vista_filtros("revisiones", panel)
    coincidencias = buscar_eventos(panel, filtros)
    bandejas = {nombre: [] for nombre in _BANDEJAS_REVISION}
    for fila in coincidencias:
        bandejas[_bandeja_revision(panel, fila)].append(fila)
    seleccionada = st.session_state.setdefault("revision_bandeja", "Pendientes")
    if (st.session_state.pop("revisiones_cambiar_bandeja", False)
            and (filtros.evento.strip() or filtros.captura.strip()) and not bandejas[seleccionada]):
        destino = next((nombre for nombre, filas in bandejas.items() if filas), None)
        if destino is not None:
            st.session_state["revision_bandeja"] = destino
    bandeja = st.segmented_control("Bandeja de revisión", _BANDEJAS_REVISION, selection_mode="single", key="revision_bandeja",
                                   required=True, on_change=cambiar_pagina, args=("revisiones",)) or "Pendientes"
    filas = bandejas[bandeja]
    recuentos = " · ".join(f"{nombre} {len(grupo)}" for nombre, grupo in bandejas.items())
    etiqueta = "evento encontrado" if len(coincidencias) == 1 else "eventos encontrados"
    st.caption(f"{len(coincidencias)} {etiqueta} · {recuentos}")
    if not filas:
        st.info("No hay eventos que coincidan con la búsqueda y los filtros en esta bandeja.")
        return None
    pagina = paginar(filas, "revisiones", ("evento en esta bandeja", "eventos en esta bandeja"))
    if len(filas) == 1:
        return filas[0]
    return _elegir_evento(panel, pagina, "revisar_evento")


def _siguiente_pendiente(panel: Panel, identificador: str) -> None:
    filtros = Filtros(**st.session_state.get("revisiones_filtros", {}))
    pendientes = {f["id_evento"] for f in buscar_eventos(panel, filtros)
                  if panel.pendiente(f) and f["id_evento"] != identificador}
    orden = list(panel.por_id_evento)
    posicion = orden.index(identificador) + 1 if identificador in panel.por_id_evento else 0
    siguiente = next((e for e in orden[posicion:] + orden[:posicion] if e in pendientes), None)
    st.button("Siguiente evento pendiente", disabled=siguiente is None, on_click=abrir, args=("revisiones", siguiente),
              help="Avanza por la bandeja Pendientes con los filtros actuales.")


def revisiones(panel: Panel, repo: RepositorioRevisor) -> None:
    _cabecera("Revisiones", "Valida una aparición y conserva la decisión en el historial.")
    if aviso := st.session_state.pop("aviso_revision", None):
        st.success(aviso)
    if error := st.session_state.pop("error_revision", None):
        st.error(error)
    if borrador := st.session_state.get("borrador_revision"):
        st.warning("Hay una revisión pendiente de confirmar. Al reintentar se conserva su identificador.")
        if st.button("Reintentar revisión", type="primary"):
            _enviar_borrador(repo, borrador)
        return
    fila = destino_directo("revisiones", panel.por_id_evento, "El evento") or _seleccion_revision(panel)
    ultimo = st.session_state.get("revisiones_ultima_guardada")
    if fila or ultimo:
        _siguiente_pendiente(panel, fila["id_evento"] if fila else ultimo)
    if ultimo and (not fila or fila["id_evento"] != ultimo) and (guardada := panel.por_id_evento.get(ultimo)):
        with st.container(border=True, key="tarjeta_revision_guardada"):
            _caption_literal(f"Última revisión guardada · {_texto_evento(panel, guardada)}")
            _acciones_evento(panel, guardada, "revision_guardada")
    if fila is None:
        return
    evento = fila["id_evento"]
    datos, evidencia = st.columns(2)
    with datos.container(border=True, key="tarjeta_revision_detalle"):
        st.caption(f"UUID del evento · {evento}")
        st.subheader(especie_texto(fila["especie_predominante"]))
        _caption_literal(f"{_fecha_texto(fila['fecha_inicio'])} · {panel.dispositivo(fila)} · {_confianza(fila['confianza_promedio'])}")
        st.caption(f"Revisión humana · {panel.revision(fila)}")
        _acciones_evento(panel, fila, "revisiones")
        with st.expander("Detalles del evento"):
            _detalle_evento(panel, fila)
    with evidencia.container(border=True, key="tarjeta_revision_evidencia"):
        st.subheader("Evidencia visual")
        verificada = _mostrar_imagenes(repo, panel.imagenes.get(fila["id_captura"]), "revision")
    with st.expander("Historial de revisiones", expanded=True):
        _historial(panel, fila)
    with st.container(border=True, key="tarjeta_decision"):
        st.subheader("Registrar decisión")
        opciones = {"confirmacion": "Confirmar", "correccion": "Corregir", "falso_positivo": "Rechazar · falso positivo"}
        accion = st.radio("Decisión", opciones, format_func=opciones.__getitem__, index=None,
                          horizontal=True, key=f"accion_{evento}")
        if not verificada:
            st.warning("Si decides sin una imagen revisada en esta pantalla, documenta la fuente que sustenta tu decisión.")
        corregida = None
        if accion == "correccion":
            corregida = st.selectbox("Especie corregida", [*sorted(ESPECIES, key=especie_texto), "otra"],
                                     format_func=lambda e: "Otra especie…" if e == "otra" else especie_texto(e),
                                     index=None, placeholder="Seleccionar especie", filter_mode=None,
                                     key=f"especie_corregida_{evento}")
        with st.form(f"revision_{evento}_{accion}"):
            especie = (st.text_input("Nombre de la especie", max_chars=80, placeholder="Escribe el nombre común")
                       if corregida == "otra" else corregida or "")
            observaciones = st.text_area("Observaciones" if verificada else "Justificación de la decisión", max_chars=500)
            aceptar = st.checkbox("Confirmo que la información respalda esta decisión.")
            if st.form_submit_button("Guardar revisión", type="primary"):
                try:
                    if not aceptar:
                        raise ErrorWeb("validacion", "Confirma la decisión antes de guardarla.")
                    if not verificada and not observaciones.strip():
                        raise ErrorWeb("validacion", "Escribe una justificación antes de decidir sin evidencia visual.")
                    valores = datos_revision(accion or "", especie_canonica(especie), observaciones)
                except ErrorWeb as error:
                    st.error(str(error))
                    return
                borrador = {"evento": evento, "uuid": uuid4().hex, "datos": valores}
                st.session_state["borrador_revision"] = borrador
                _enviar_borrador(repo, borrador, desde_formulario=True)


def estadisticas(panel: Panel, _repo: RepositorioRevisor) -> None:
    _cabecera("Estadísticas", "Predicciones originales y resultados de la revisión humana en vistas separadas.")
    st.header("Predicciones originales")
    filas = panel.eventos
    if not filas:
        st.info("Todavía no hay eventos para analizar.")
    else:
        a, b = st.columns(2)
        with a.container(border=True, key="tarjeta_estadisticas_especies"):
            st.subheader("Eventos por especie")
            _grafico(_conteos(Counter(especie_texto(f["especie_predominante"]) for f in filas), "Especie"), "Especie", "Eventos")
        with b.container(border=True, key="tarjeta_estadisticas_fechas"):
            st.subheader("Eventos por fecha")
            _grafico(_por_fecha(filas), "Fecha", "Eventos", tipo="linea")
        a, b = st.columns(2)
        with a.container(border=True, key="tarjeta_estadisticas_horas"):
            st.subheader("Distribución por hora local")
            horas = Counter(f"{fecha.hour:02d}:00" for f in filas if (fecha := fecha_local(f["fecha_inicio"])))
            _grafico(_conteos(horas, "Hora"), "Hora", "Eventos", tipo="hora")
        with b.container(border=True, key="tarjeta_estadisticas_dispositivos"):
            st.subheader("Eventos por dispositivo")
            _grafico(_conteos(Counter(f"{panel.dispositivo(f)} ({f['id_dispositivo']})" for f in filas), "Dispositivo"),
                     "Dispositivo", "Eventos")
        with st.container(border=True, key="tarjeta_estadisticas_confianza"):
            st.subheader("Confianza promedio por especie")
            agrupados: dict[str, list[float]] = defaultdict(list)
            for f in filas:
                agrupados[especie_texto(f["especie_predominante"])].append(f["confianza_promedio"])
            _grafico([{"Especie": e, "Confianza media (%)": sum(v) / len(v) * 100} for e, v in agrupados.items()],
                     "Especie", "Confianza media (%)", tipo="porcentaje")
            st.caption("Promedio de la confianza de los eventos. Las series temporales omiten observaciones sin fecha.")
    st.header("Revisión humana")
    if not panel.revisiones:
        st.info("Todavía no hay revisiones humanas para analizar.")
        return
    a, b = st.columns(2)
    with a.container(border=True, key="tarjeta_estadisticas_decisiones"):
        st.subheader("Decisiones registradas")
        _grafico(_conteos(Counter(_DECISIONES[r["resultado_validacion"]] for r in panel.revisiones), "Decisión", "Revisiones"),
                 "Decisión", "Revisiones")
    with b.container(border=True, key="tarjeta_estadisticas_correcciones"):
        st.subheader("Especies corregidas")
        efectivas = [lista[0] for lista in panel.por_evento.values()]
        _grafico(_conteos(Counter(especie_texto(r["especie_corregida"]) for r in efectivas
                                 if r["resultado_validacion"] == "correccion"), "Especie corregida"),
                 "Especie corregida", "Eventos")
    st.subheader("Falsos positivos registrados")
    rechazadas = [f for f in filas if panel.revision(f) == _DECISIONES["falso_positivo"]]
    st.caption("La tabla usa la última decisión por evento. El conteo describe la muestra revisada.")
    _tabla_eventos(panel, paginar(rechazadas, "falsos", ("evento rechazado", "eventos rechazados")))
