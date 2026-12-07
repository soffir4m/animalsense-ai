"""Filtros sobre metadatos autorizados y controles compartidos de navegación."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
from math import ceil
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import streamlit as st

if TYPE_CHECKING:
    from app.vistas import Panel


ESPECIES = {
    "dog": "Perro", "cat": "Gato", "bird": "Ave", "horse": "Caballo", "sheep": "Oveja",
    "cow": "Vaca", "elephant": "Elefante", "bear": "Oso", "zebra": "Cebra", "giraffe": "Jirafa",
}
MODELO = {"aceptacion_automatica": "Aceptación automática", "revision_humana": "Revisión solicitada"}
DECISIONES = {"confirmacion": "Confirmación", "correccion": "Corrección", "falso_positivo": "Falso positivo"}
SIN_REVISION = "Sin revisión humana"
PAGINAS = {"eventos": "Eventos", "evidencias": "Evidencias", "revisiones": "Revisiones",
           "dataset": "Dataset de entrenamiento"}
_ZONA = ZoneInfo("America/Costa_Rica")
Fila = dict[str, Any]


def especie_texto(etiqueta: str) -> str:
    return ESPECIES.get(etiqueta, etiqueta.replace("_", " ").capitalize())


def especie_canonica(etiqueta: str) -> str:
    limpia = etiqueta.strip()
    for codigo, texto in ESPECIES.items():
        if limpia.casefold() in (codigo, texto.casefold()):
            return codigo
    return limpia


def fecha_local(valor: str | None) -> datetime | None:
    if valor is None:
        return None
    instante = datetime.fromisoformat(valor)
    return instante.astimezone(_ZONA) if instante.tzinfo is not None else None


def _uuid(texto: str) -> str:
    return texto.strip().casefold().replace("-", "")


def captura_visible(captura: Fila | None) -> bool:
    return bool(captura and captura.get("presencia_humana_detectada") is False
                and (captura.get("ruta_original") or captura.get("ruta_anotada")))


@dataclass
class Filtros:
    evento: str = ""
    captura: str = ""
    original: tuple[str, ...] = ()
    corregida: tuple[str, ...] = ()
    desde: date | None = None
    hasta: date | None = None
    horas: tuple[int, int] = (0, 23)
    dispositivo: str = ""
    confianza: tuple[int, int] = (0, 100)
    modelo: str = ""
    revision: str = ""
    evidencia: str = ""
    validacion: str = ""

    def fecha_coincide(self, valor: str | None) -> bool:
        if self.desde is None and self.hasta is None and self.horas == (0, 23):
            return True
        local = fecha_local(valor)
        return (local is not None and (self.desde is None or self.desde <= local.date())
                and (self.hasta is None or local.date() <= self.hasta) and self.horas[0] <= local.hour <= self.horas[1])

    def evidencia_coincide(self, visible: bool) -> bool:
        return not self.evidencia or visible == (self.evidencia == "con")

    def evento_coincide(self, fila: Fila, ultima: Fila | None) -> bool:
        revision = ultima or {}
        confianza = fila.get("confianza_promedio")
        corregida = revision.get("especie_corregida") if revision.get("resultado_validacion") == "correccion" else None
        return (
            _uuid(self.evento) in _uuid(fila["id_evento"])
            and (not self.original or fila["especie_predominante"] in self.original)
            and (not self.corregida or corregida is not None and especie_canonica(corregida) in self.corregida)
            and (not self.modelo or fila["estado_revision"] == self.modelo)
            and (not self.revision or revision.get("resultado_validacion", "sin_revision") == self.revision)
            and (self.confianza == (0, 100) or confianza is not None
                 and self.confianza[0] / 100 <= confianza <= self.confianza[1] / 100)
        )

    def requiere_evento(self) -> bool:
        return bool(_uuid(self.evento) or self.original or self.corregida or self.modelo or self.revision
                    or self.confianza != (0, 100))


def buscar_eventos(panel: Panel, filtros: Filtros) -> list[Fila]:
    return [
        f for f in panel.eventos
        if _uuid(filtros.captura) in _uuid(f.get("id_captura") or "")
        and (not filtros.dispositivo or filtros.dispositivo == f["id_dispositivo"])
        and filtros.fecha_coincide(f.get("fecha_inicio"))
        and filtros.evidencia_coincide(panel.con_evidencia(f))
        and filtros.evento_coincide(f, panel.ultima_revision(f))
    ]


def captura_coincide(panel: Panel, fila: Fila, filtros: Filtros, *, estado: str = "") -> bool:
    """Los criterios de evento deben coincidir todos en el mismo evento vinculado."""
    return (
        _uuid(filtros.captura) in _uuid(fila["id_captura"])
        and (not filtros.dispositivo or filtros.dispositivo == fila["id_dispositivo"])
        and filtros.fecha_coincide(fila.get("fecha_observacion"))
        and filtros.evidencia_coincide(captura_visible(fila))
        and (not filtros.validacion or filtros.validacion == estado)
        and (not filtros.requiere_evento() or any(
            filtros.evento_coincide(e, panel.ultima_revision(e)) for e in panel.por_captura.get(fila["id_captura"], ())
        ))
    )


def vista_filtros(area: str, panel: Panel, *, estados: list[str] | None = None) -> Filtros:
    clave = f"{area}_filtros"
    valores = st.session_state.setdefault(clave, asdict(Filtros()))

    def preparar(campo: str, opciones=None, *, restaurar: bool = True) -> dict:
        widget = f"_{area}_{campo}"
        if restaurar and widget not in st.session_state:
            valor = valores[campo]
            if opciones is not None:
                valor = [x for x in valor if x in opciones] if isinstance(valor, (tuple, list)) else (
                    valor if valor in opciones else ""
                )
            st.session_state[widget] = valor
        return {"key": widget, "on_change": cambiar, "args": (campo, widget)}

    def cambiar(campo: str, widget: str) -> None:
        valor = st.session_state[widget]
        st.session_state[clave][campo] = tuple(valor) if isinstance(valor, list) else valor
        st.session_state[f"{area}_pagina"] = 1
        if area == "revisiones":
            st.session_state["revisiones_cambiar_bandeja"] = True
            st.session_state.pop("revisiones_ultima_guardada", None)

    def limpiar() -> None:
        for campo in valores:
            st.session_state.pop(f"_{area}_{campo}", None)
        st.session_state.pop(clave, None)
        st.session_state[f"{area}_pagina"] = 1

    def seleccionar(zona, campo: str, etiqueta: str, opciones: dict) -> None:
        opciones = {"": "Todos", **opciones}
        zona.selectbox(etiqueta, opciones, format_func=opciones.__getitem__, filter_mode=None, **preparar(campo, opciones))

    originales = sorted({f["especie_predominante"] for f in panel.eventos} | set(valores["original"]), key=especie_texto)
    correcciones = sorted({especie_canonica(r["especie_corregida"]) for r in panel.revisiones
                           if r.get("especie_corregida")} | set(valores["corregida"]), key=especie_texto)
    dispositivos = {uid: panel.nombres.get(uid, uid) for uid in sorted(
        {f["id_dispositivo"] for f in (*panel.eventos, *panel.capturas)}
    )}
    with st.container(border=True, key=f"tarjeta_filtros_{area}"):
        a, b = st.columns(2)
        a.text_input("Buscar por UUID del evento", placeholder="UUID completo o parcial", **preparar("evento"))
        b.text_input("Buscar por UUID de la captura", placeholder="UUID completo o parcial", **preparar("captura"))
        a, b, c = st.columns([1.3, 1, 1])
        a.multiselect("Especie original", originales, format_func=especie_texto,
                      placeholder="Todas las especies" if originales else "Sin especies disponibles",
                      filter_mode=None, select_all=False, disabled=not originales, **preparar("original", originales))
        seleccionar(b, "evidencia", "Evidencia", {"con": "Con evidencia", "sin": "Sin evidencia"})
        if estados is None:
            seleccionar(c, "dispositivo", "Dispositivo", dispositivos)
        else:
            opciones = {estado: estado for estado in estados}
            if valores["validacion"]:
                opciones.setdefault(valores["validacion"], valores["validacion"])
            seleccionar(c, "validacion", "Estado de validación", opciones)
        with st.expander("Filtros avanzados"):
            a, b, c = st.columns(3)
            a.date_input("Observación desde", value=None, format="DD/MM/YYYY", **preparar("desde"))
            b.date_input("Observación hasta", value=None, format="DD/MM/YYYY", **preparar("hasta"))
            c.slider("Horas de observación", 0, 23, valores["horas"], format="%02d:00",
                     help="Incluye toda la hora final. Hora de Costa Rica.", **preparar("horas", restaurar=False))
            a, b, c = st.columns(3)
            a.multiselect("Especie corregida", correcciones, format_func=especie_texto,
                          placeholder="Todas las correcciones" if correcciones else "Sin correcciones registradas",
                          filter_mode=None, select_all=False, disabled=not correcciones,
                          **preparar("corregida", correcciones))
            seleccionar(b, "modelo", "Estado del modelo", MODELO)
            seleccionar(c, "revision", "Revisión humana", {"sin_revision": SIN_REVISION, **DECISIONES})
            a, b = st.columns(2)
            a.slider("Confianza promedio del modelo", 0, 100, valores["confianza"], format="%d %%",
                     **preparar("confianza", restaurar=False))
            if estados is not None:
                seleccionar(b, "dispositivo", "Dispositivo", dispositivos)
        st.button("Limpiar filtros", key=f"{area}_limpiar", on_click=limpiar)
    filtros = Filtros(**valores)
    if filtros.desde and filtros.hasta and filtros.desde > filtros.hasta:
        st.warning("La fecha inicial debe ser anterior o igual a la fecha final.")
    return filtros


def cambiar_pagina(area: str, pagina: int = 1) -> None:
    st.session_state[f"{area}_pagina"] = pagina


def paginar(filas: list[Fila], area: str, unidades: tuple[str, str],
            *, tamanos: tuple[int, ...] = (12, 6, 24)) -> list[Fila]:
    unidad = unidades[0 if len(filas) == 1 else 1]
    if not filas:
        st.caption(f"0 {unidad}")
        return []
    clave_tamano = f"{area}_tamano"
    anterior, indicador, siguiente, tamano = st.columns([1, 2, 1, 1.6], vertical_alignment="center")
    cantidad = tamano.selectbox("Resultados por página", sorted(tamanos), index=sorted(tamanos).index(tamanos[0]),
                                key=clave_tamano, on_change=cambiar_pagina, args=(area,), filter_mode=None)
    total = ceil(len(filas) / cantidad)
    clave = f"{area}_pagina"
    pagina = min(max(st.session_state.get(clave, 1), 1), total)
    st.session_state[clave] = pagina
    anterior.button("Anterior", key=f"{area}_anterior", disabled=pagina <= 1, on_click=cambiar_pagina,
                    args=(area, pagina - 1), width="stretch")
    siguiente.button("Siguiente", key=f"{area}_siguiente", disabled=pagina >= total, on_click=cambiar_pagina,
                     args=(area, pagina + 1), width="stretch")
    indicador.caption(f"{len(filas)} {unidad} · Página {pagina} de {total}")
    return filas[(pagina - 1) * cantidad:pagina * cantidad]


def abrir(area: str, identificador: str | None) -> None:
    if identificador is not None:
        st.session_state[f"{area}_directo"] = identificador
        st.session_state["navegacion_principal"] = PAGINAS[area]


def destino_directo(area: str, filas: dict[str, Fila], recurso: str) -> Fila | None:
    clave = f"{area}_directo"
    identificador = st.session_state.get(clave)
    if identificador is None:
        return None
    fila = filas.get(identificador)
    if fila is None:
        st.warning(f"{recurso} ya no está disponible.")
        st.session_state.pop(clave, None)
        return None
    st.button("Volver a resultados", key=f"{area}_volver", on_click=st.session_state.pop, args=(clave, None))
    return fila
