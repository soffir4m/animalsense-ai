"""Paneles de consulta y revisión para AnimalSense AI."""

from __future__ import annotations

from base64 import b64encode
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from math import ceil
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import streamlit as st

from app.repositorio import ErrorWeb, RepositorioRevisor, datos_revision


_ZONA = ZoneInfo("America/Costa_Rica")
_VERDES = ["#183B30", "#426556", "#71877A", "#DCE5DF"]
_ESPECIES = {
    "dog": "Perro", "cat": "Gato", "bird": "Ave", "horse": "Caballo", "sheep": "Oveja",
    "cow": "Vaca", "elephant": "Elefante", "bear": "Oso", "zebra": "Cebra", "giraffe": "Jirafa",
}
_MODELO = {"aceptacion_automatica": "Aceptación automática", "revision_humana": "Revisión solicitada por el modelo"}
_DECISIONES = {"confirmacion": "Confirmación", "correccion": "Corrección", "falso_positivo": "Falso positivo"}
_MOTIVOS = {
    "omitida_por_presencia_humana": "Presencia humana detectada",
    "omitida_por_privacidad_indeterminada": "Privacidad indeterminada",
    "omitida_sin_animales": "Sin animales válidos en el fotograma",
    "almacenamiento_desactivado": "Captura local desactivada",
}
SIN_REVISION = "Sin revisión humana"
_BANDEJAS_REVISION = ("Pendientes", "Aceptación automática", "Ya revisados")
Fila = dict[str, Any]


def especie_texto(etiqueta: str) -> str:
    return _ESPECIES.get(etiqueta, etiqueta.replace("_", " ").capitalize())


def fecha_local(valor: str | None) -> datetime | None:
    if valor is None:
        return None
    instante = datetime.fromisoformat(valor)
    return instante.astimezone(_ZONA) if instante.tzinfo is not None else None


def _fecha_texto(valor: str | None) -> str:
    instante = fecha_local(valor)
    return instante.strftime("%d/%m/%Y · %H:%M:%S") if instante else "Sin fecha"


def _confianza(valor: float) -> str:
    return f"{valor:.1%}".replace(".", ",").replace("%", " %")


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

    def __post_init__(self) -> None:
        self.imagenes = {f["id_captura"]: f for f in self.capturas}
        self.nombres = {f["id_dispositivo"]: f["nombre"] for f in self.dispositivos}
        # Una fecha de revisión es obligatoria. El UUID desempata fechas idénticas.
        for fila in sorted(self.revisiones, key=lambda f: (fecha_local(f["fecha_revision"]), f["id_revision"]), reverse=True):
            self.por_evento[fila["id_evento"]].append(fila)
        for fila in self.eventos:
            if fila["id_captura"] is not None:
                self.por_captura[fila["id_captura"]].append(fila)

    def dispositivo(self, fila: Fila) -> str:
        return self.nombres.get(fila["id_dispositivo"], fila["id_dispositivo"])

    def revision(self, fila: Fila) -> str:
        historial = self.por_evento.get(fila["id_evento"], [])
        return _DECISIONES[historial[0]["resultado_validacion"]] if historial else SIN_REVISION

    def especie_revisada(self, fila: Fila) -> str:
        historial = self.por_evento.get(fila["id_evento"], [])
        if not historial or historial[0]["resultado_validacion"] == "falso_positivo":
            return "—"
        return especie_texto(historial[0]["especie_corregida"] or fila["especie_predominante"])

    def con_evidencia(self, fila: Fila) -> bool:
        """Distingue una captura visible de una referencia sin archivo disponible."""
        captura = self.imagenes.get(fila["id_captura"])
        return bool(captura and captura.get("presencia_humana_detectada") is False
                    and (captura.get("ruta_original") or captura.get("ruta_anotada")))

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


def _tabla_eventos(panel: Panel, filas: list[Fila], *, compacta: bool = False) -> None:
    registros = []
    for fila in filas:
        registro = {
            "Fecha de observación": _fecha_texto(fila["fecha_inicio"]),
            "Especie detectada": especie_texto(fila["especie_predominante"]),
            "Dispositivo": panel.dispositivo(fila),
            "Estado del modelo": _MODELO[fila["estado_revision"]],
            "Evidencia": "Disponible" if panel.con_evidencia(fila) else "Sin evidencia",
            "Revisión humana": panel.revision(fila),
        }
        if not compacta:
            registro.update({
                "Categoría": "Principal" if fila["categoria"] == "principal" else "Otra especie",
                "Duración": f"{fila['duracion_observada_segundos']:.2f} s",
                "Observaciones": fila["cantidad_observaciones"],
                "Confianza promedio": _confianza(fila["confianza_promedio"]),
                "Confianza máxima": _confianza(fila["confianza_maxima"]),
                "Especie revisada": panel.especie_revisada(fila),
            })
        registros.append(registro)
    if registros:
        st.dataframe(registros, hide_index=True, width="stretch")
    else:
        st.info("No hay eventos para mostrar.")


def _grafico(valores: list[dict[str, Any]], x: str, y: str, *, tipo: str = "barra") -> None:
    if not valores:
        st.info("Sin datos para este gráfico.")
        return
    datos = alt.Chart(pd.DataFrame(valores))
    if tipo == "linea":
        grafico = datos.mark_line(point=True, color=_VERDES[0]).encode(
            x=alt.X(f"{x}:T", title=x, scale=alt.Scale(type="utc"), axis=alt.Axis(format="%d/%m")),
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
        st.subheader("Eventos por fecha de observación")
        _grafico(_por_fecha(panel.eventos), "Fecha", "Eventos", tipo="linea")
        st.caption("Los eventos sin fecha de observación quedan fuera de la serie.")
    izquierda, derecha = st.columns(2)
    with izquierda.container(border=True, key="tarjeta_resumen_estados"):
        st.subheader("Estado asignado por el modelo")
        _grafico(_conteos(Counter(_MODELO[f["estado_revision"]] for f in panel.eventos), "Estado"), "Estado", "Eventos")
    with derecha.container(border=True, key="tarjeta_resumen_evidencias"):
        st.subheader("Disponibilidad de evidencia")
        _grafico(_conteos(Counter("Con evidencia" if panel.con_evidencia(f) else "Sin evidencia"
                                 for f in panel.eventos), "Evidencia"), "Evidencia", "Eventos")
    st.subheader("Eventos recientes")
    _tabla_eventos(panel, panel.eventos[:6], compacta=True)
    st.caption("La aceptación automática es un estado del modelo. La confirmación humana se registra en Revisiones.")


def filtrar_eventos(
    panel: Panel, especies: list[str], dispositivos: list[str], estado: str, evidencia: str,
    desde: date | None = None, hasta: date | None = None,
) -> list[Fila]:
    if desde and hasta and desde > hasta:
        return []
    filas = []
    for f in panel.eventos:
        if especies and f["especie_predominante"] not in especies:
            continue
        if dispositivos and f["id_dispositivo"] not in dispositivos:
            continue
        if estado == "Pendientes de revisión" and not panel.pendiente(f):
            continue
        if estado == "Aceptación automática" and f["estado_revision"] != "aceptacion_automatica":
            continue
        if estado == "Revisados por una persona" and panel.revision(f) == SIN_REVISION:
            continue
        if evidencia != "Todas" and panel.con_evidencia(f) != (evidencia == "Con evidencia"):
            continue
        if desde or hasta:
            fecha = fecha_local(f["fecha_inicio"])
            if fecha is None or (desde and fecha.date() < desde) or (hasta and fecha.date() > hasta):
                continue
        filas.append(f)
    return filas


def _pagina(filas: list[Fila], clave: str, *, tamano: int = 12) -> list[Fila]:
    total = ceil(len(filas) / tamano)
    if total == 0:
        return filas
    if total == 1:
        st.caption("Página 1 de 1")
        return filas
    if not 1 <= (st.session_state.get(clave) or 0) <= total:
        st.session_state[clave] = 1
    pagina = st.number_input("Página", min_value=1, max_value=total, value=None, step=1,
                             key=clave, label_visibility="collapsed") or 1
    st.caption(f"Página {pagina} de {total}")
    return filas[(pagina - 1) * tamano:pagina * tamano]


def _elegir_evento(panel: Panel, filas: list[Fila], clave: str, *, etiqueta: str = "Selecciona un evento") -> Fila | None:
    candidatas = {f["id_evento"]: f for f in filas}
    if clave in st.session_state and st.session_state[clave] not in candidatas:
        del st.session_state[clave]
    seleccion = st.selectbox(etiqueta, candidatas, format_func=lambda i: _texto_evento(panel, candidatas[i]),
                             key=clave, index=None, placeholder="Seleccionar evento")
    return candidatas.get(seleccion)


def _detalle_evento(panel: Panel, fila: Fila) -> None:
    st.subheader(especie_texto(fila["especie_predominante"]))
    st.caption(f"{panel.dispositivo(fila)} · {_MODELO[fila['estado_revision']]} · {panel.revision(fila)}")
    st.table([
        {"Dato": "Inicio de observación", "Valor": _fecha_texto(fila["fecha_inicio"])},
        {"Dato": "Fin de observación", "Valor": _fecha_texto(fila["fecha_fin"])},
        {"Dato": "Fecha de registro en Supabase", "Valor": _fecha_texto(fila["fecha_registro"])},
        {"Dato": "Especie revisada", "Valor": panel.especie_revisada(fila)},
        {"Dato": "Duración / observaciones", "Valor": f"{fila['duracion_observada_segundos']:.2f} s · {fila['cantidad_observaciones']}"},
        {"Dato": "Confianza promedio / máxima", "Valor": f"{_confianza(fila['confianza_promedio'])} · {_confianza(fila['confianza_maxima'])}"},
        {"Dato": "Fuente / tramo", "Valor": f"{fila['id_fuente']} · {fila['tramo'] or 'Sin dato'}"},
        {"Dato": "Último bloqueo de captura", "Valor": _MOTIVOS.get(fila.get("ultimo_bloqueo_captura"), "Sin bloqueo registrado")},
    ], border="horizontal")


def eventos(panel: Panel, _repo: RepositorioRevisor) -> None:
    _cabecera("Eventos", "Filtra y consulta las apariciones. Zona horaria de Costa Rica.")
    with st.container(border=True, key="tarjeta_filtros"):
        c1, c2, c3 = st.columns(3)
        especies = c1.multiselect("Especie detectada", sorted({f["especie_predominante"] for f in panel.eventos}),
                                   format_func=especie_texto)
        dispositivos = c2.multiselect("Dispositivo", sorted({f["id_dispositivo"] for f in panel.eventos}),
                                       format_func=lambda d: panel.nombres.get(d, d))
        estado = c3.selectbox("Estado", ("Todos", "Pendientes de revisión", "Aceptación automática", "Revisados por una persona"))
        c1, c2, c3 = st.columns(3)
        desde = c1.date_input("Observación desde", value=None, format="DD/MM/YYYY")
        hasta = c2.date_input("Observación hasta", value=None, format="DD/MM/YYYY")
        evidencia = c3.selectbox("Evidencia", ("Todas", "Con evidencia", "Sin evidencia"))
    if desde and hasta and desde > hasta:
        st.warning("La fecha inicial debe ser anterior o igual a la fecha final.")
    filas = filtrar_eventos(panel, especies, dispositivos, estado, evidencia, desde, hasta)
    st.caption(f"{len(filas)} eventos. Las fechas nulas se mantienen como «Sin fecha».")
    pagina = _pagina(filas, "pagina_eventos")
    _tabla_eventos(panel, pagina)
    if pagina and (fila := _elegir_evento(panel, pagina, "detalle_eventos")):
        with st.container(border=True, key="tarjeta_detalle"):
            _detalle_evento(panel, fila)


def _mostrar_imagenes(repo: RepositorioRevisor, captura: Fila | None, clave: str) -> bool:
    if not captura or captura.get("presencia_humana_detectada") is not False:
        st.info("Este evento no tiene evidencia visual disponible para la revisión.")
        return False
    variantes = [nombre for nombre in ("original", "anotada") if captura.get(f"ruta_{nombre}")]
    if not variantes:
        st.info("Esta captura no tiene archivos disponibles.")
        return False
    if not st.toggle("Mostrar imágenes privadas", key=f"mostrar_{clave}_{captura['id_captura']}"):
        return False
    nombres = {"original": "Original", "anotada": "Anotada", "comparar": "Comparar"}
    vista = st.radio("Vista de la captura", [*variantes, "comparar"] if len(variantes) == 2 else variantes,
                     format_func=nombres.__getitem__, horizontal=True, key=f"vista_{clave}")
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
            # El contenido viaja dentro del delta de esta sesión, sin enlaces
            # de Storage ni archivos en el MediaFileManager de Streamlit.
            datos = b64encode(png).decode("ascii")
            st.html(f'<figure class="as-evidencia"><img src="data:image/png;base64,{datos}" '
                    f'alt="Captura {variante} del evento"><figcaption>{nombres[variante]}</figcaption></figure>')
            disponible = True
    return disponible


def evidencias(panel: Panel, repo: RepositorioRevisor) -> None:
    _cabecera("Evidencias", "Consulta una captura privada y los eventos asociados.")
    if not panel.capturas:
        st.info("Todavía no hay capturas disponibles.")
        return
    pagina = _pagina(panel.capturas, "pagina_capturas")
    captura = st.selectbox("Captura", pagina,
                           format_func=lambda f: f"{_fecha_texto(f['fecha_observacion'])} · {panel.dispositivo(f)} · {f['id_captura'][:8]}",
                           index=None, placeholder="Seleccionar captura")
    if captura is None:
        return
    _mostrar_imagenes(repo, captura, "galeria")
    with st.expander("Metadatos de la captura"):
        st.table([
            {"Dato": "Dispositivo", "Valor": panel.dispositivo(captura)},
            {"Dato": "Observación", "Valor": _fecha_texto(captura["fecha_observacion"])},
            {"Dato": "Guardado", "Valor": _fecha_texto(captura["fecha_guardado"])},
            {"Dato": "Cámara", "Valor": captura["id_camara"] or "Sin dato"},
            {"Dato": "Fotograma / tramo", "Valor": f"{captura['numero_fotograma'] or 'Sin dato'} / {captura['tramo'] or 'Sin dato'}"},
            {"Dato": "Resolución", "Valor": f"{captura['ancho']} × {captura['alto']} px" if captura["ancho"] else "Sin dato"},
        ], border="horizontal")
    st.subheader("Eventos asociados")
    _tabla_eventos(panel, panel.por_captura.get(captura["id_captura"], []), compacta=True)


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
    st.rerun()


def abrir_revision_evento(identificador: str | None) -> None:
    """Solicita abrir una aparición concreta desde otra página autenticada."""
    if identificador is not None:
        st.session_state["revision_evento_directo"] = identificador
        st.session_state["navegacion_principal"] = "Revisiones"


def _bandeja_revision(panel: Panel, fila: Fila) -> str:
    if panel.revision(fila) != SIN_REVISION:
        return "Ya revisados"
    return "Pendientes" if panel.pendiente(fila) else "Aceptación automática"


def _reiniciar_pagina_revision() -> None:
    st.session_state["pagina_revisiones"] = 1
    st.session_state.pop("revisar_evento", None)


def _cambiar_filtros_revision() -> None:
    _reiniciar_pagina_revision()
    st.session_state["revision_buscar_bandeja"] = True


def _limpiar_filtros_revision() -> None:
    for clave in ("revision_uuid", "revision_especies", "revision_evidencia", "revision_desde", "revision_hasta",
                  "revision_buscar_bandeja"):
        st.session_state.pop(clave, None)
    _reiniciar_pagina_revision()


def _uuid_busqueda(texto: str) -> str:
    return texto.strip().casefold().replace("-", "")


def _seleccion_revision(panel: Panel) -> Fila | None:
    directo = st.session_state.pop("revision_evento_directo", None)
    if directo is not None:
        fila = next((f for f in panel.eventos if f["id_evento"] == directo), None)
        if fila is None:
            st.warning("El evento solicitado ya no está disponible.")
        else:
            _limpiar_filtros_revision()
            st.session_state["revision_uuid"] = directo
            st.session_state["revision_bandeja"] = _bandeja_revision(panel, fila)
            st.session_state["revisar_evento"] = directo

    with st.container(border=True, key="tarjeta_revision_filtros"):
        busqueda = st.text_input("Buscar por UUID del evento", value=None, key="revision_uuid",
                                  on_change=_cambiar_filtros_revision, placeholder="UUID completo o parcial",
                                  help="Busca en las tres bandejas.") or ""
        a, b = st.columns(2)
        especies = a.multiselect("Especie original", sorted({f["especie_predominante"] for f in panel.eventos}),
                                 format_func=especie_texto, key="revision_especies", on_change=_cambiar_filtros_revision)
        evidencia = b.selectbox("Evidencia", ("Todos", "Con evidencia", "Sin evidencia"),
                                key="revision_evidencia", on_change=_cambiar_filtros_revision)
        a, b = st.columns(2)
        desde = a.date_input("Observación desde", value=None, format="DD/MM/YYYY",
                             key="revision_desde", on_change=_cambiar_filtros_revision)
        hasta = b.date_input("Observación hasta", value=None, format="DD/MM/YYYY",
                             key="revision_hasta", on_change=_cambiar_filtros_revision)
        st.button("Limpiar filtros", on_click=_limpiar_filtros_revision)

    if desde and hasta and desde > hasta:
        st.warning("La fecha inicial debe ser anterior o igual a la fecha final.")
    coincidencias = filtrar_eventos(panel, especies, [], "Todos", "Todas" if evidencia == "Todos" else evidencia, desde, hasta)
    termino = _uuid_busqueda(busqueda)
    bandejas = {nombre: [] for nombre in _BANDEJAS_REVISION}
    for fila in coincidencias:
        if not termino or termino in _uuid_busqueda(fila["id_evento"]):
            bandejas[_bandeja_revision(panel, fila)].append(fila)

    seleccionada = st.session_state.get("revision_bandeja")
    if seleccionada not in bandejas:
        seleccionada = st.session_state["revision_bandeja"] = "Pendientes"
    if st.session_state.pop("revision_buscar_bandeja", False) and termino and not bandejas[seleccionada]:
        destino = next((nombre for nombre, filas in bandejas.items() if filas), None)
        if destino is not None:
            st.session_state["revision_bandeja"] = destino
    bandeja = st.segmented_control("Bandeja de revisión", _BANDEJAS_REVISION, selection_mode="single", key="revision_bandeja",
                                   on_change=_reiniciar_pagina_revision) or "Pendientes"
    filas = bandejas[bandeja]
    cantidad = len(filas)
    st.caption(f"{cantidad} {'resultado' if cantidad == 1 else 'resultados'} en esta bandeja.")
    if termino:
        total = sum(map(len, bandejas.values()))
        recuentos = " · ".join(f"{nombre} {len(grupo)}" for nombre, grupo in bandejas.items())
        st.caption(f"{total} en las tres bandejas · {recuentos}")
    if not filas:
        st.info("No hay eventos que coincidan con la búsqueda y los filtros en esta bandeja.")
        return None
    if termino and cantidad == 1 and not st.session_state.get("revisar_evento"):
        st.session_state["revisar_evento"] = filas[0]["id_evento"]
    return _elegir_evento(panel, _pagina(filas, "pagina_revisiones"), "revisar_evento")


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
    fila = _seleccion_revision(panel)
    if fila is None:
        return
    evento = fila["id_evento"]
    datos, evidencia = st.columns(2)
    with datos.container(border=True, key="tarjeta_revision_detalle"):
        st.caption(f"UUID del evento · {evento}")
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
        with st.form(f"revision_{evento}_{accion}"):
            especie = st.text_input("Especie corregida", max_chars=80, placeholder="Ejemplo · Gato") if accion == "correccion" else ""
            observaciones = st.text_area("Observaciones" if verificada else "Justificación de la decisión", max_chars=500)
            aceptar = st.checkbox("Confirmo que la información respalda esta decisión.")
            if st.form_submit_button("Guardar revisión", type="primary"):
                try:
                    if not aceptar:
                        raise ErrorWeb("validacion", "Confirma la decisión antes de guardarla.")
                    if not verificada and not observaciones.strip():
                        raise ErrorWeb("validacion", "Escribe una justificación antes de decidir sin evidencia visual.")
                    valores = datos_revision(accion or "", especie, observaciones)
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
    _tabla_eventos(panel, _pagina(rechazadas, "pagina_falsos"), compacta=True)
