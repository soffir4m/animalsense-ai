"""AnimalSense AI. Consola web para monitoreo y revisión de apariciones."""

from __future__ import annotations

import os
from pathlib import Path

import streamlit as st

from app import vistas
from app.dataset_vista import dataset_entrenamiento
from app.monitoreo_vista import monitoreo_en_vivo
from app.repositorio import Ajustes, ErrorWeb, RepositorioRevisor


_MONITOREO = "Monitoreo en vivo"
_PAGINAS = {
    "Resumen": vistas.resumen,
    "Eventos": vistas.eventos,
    "Evidencias": vistas.evidencias,
    "Revisiones": vistas.revisiones,
    "Estadísticas": vistas.estadisticas,
    "Dataset de entrenamiento": dataset_entrenamiento,
}
_MARCA = ('<div class="as-marca"><span aria-hidden="true" class="as-monograma">AS</span>'
          '<span class="as-nombre">AnimalSense AI</span></div>')


def _iniciar() -> None:
    correo = st.session_state.pop("correo_ingreso", "")
    clave = st.session_state.pop("clave_ingreso", "")
    repo = None
    try:
        ajustes = Ajustes.desde_entorno(os.environ)
        repo = RepositorioRevisor(ajustes)
        repo.iniciar(correo, clave)
    except ErrorWeb as error:
        if repo is not None:
            repo.cerrar()
        st.session_state["error_ingreso"] = str(error)
    else:
        st.session_state["repositorio_revisor"] = repo


def _cerrar(aviso: str = "Sesión cerrada.") -> None:
    repo = st.session_state.get("repositorio_revisor")
    st.session_state.clear()
    if repo is not None:
        repo.cerrar()
    st.session_state["aviso_ingreso"] = aviso


def _ingreso() -> None:
    principal, formulario = st.columns([1.05, 1])
    with principal.container(key="panel_ingreso"):
        st.html(_MARCA + '<h1 class="as-ingreso-titulo">Monitoreo y revisión de fauna</h1>'
                '<p class="as-ingreso-texto">Consulta apariciones, compara evidencias y valida las predicciones del modelo.</p>')
    with formulario.container(border=True, key="tarjeta_ingreso"):
        st.header("Iniciar sesión")
        st.caption("Acceso para cuentas de revisión autorizadas.")
        if aviso := st.session_state.pop("aviso_ingreso", None):
            st.info(aviso)
        if error := st.session_state.pop("error_ingreso", None):
            st.error(error)
        with st.form("ingreso", clear_on_submit=True, border=False):
            st.text_input("Correo electrónico", key="correo_ingreso", autocomplete="username")
            st.text_input("Contraseña", type="password", key="clave_ingreso", autocomplete="off")
            st.form_submit_button("Iniciar sesión", type="primary", width="stretch", on_click=_iniciar)


def _actualizar() -> None:
    st.session_state.pop("datos_panel", None)


def _cambiar_seccion() -> None:
    for area in ("evidencias", "revisiones", "dataset"):
        st.session_state.pop(f"{area}_directo", None)


def _navegacion() -> str:
    with st.sidebar:
        st.html(_MARCA)
        st.caption("Sesión de revisión autorizada")
        st.divider()
        st.session_state.setdefault("navegacion_principal", "Resumen")
        pagina = st.radio("Navegación", [_MONITOREO, *_PAGINAS], index=None, key="navegacion_principal",
                          label_visibility="collapsed", on_change=_cambiar_seccion)
        st.divider()
        st.button("Actualizar datos", on_click=_actualizar, width="stretch")
        st.button("Cerrar sesión", on_click=_cerrar, width="stretch")
    return pagina


def main() -> None:
    st.set_page_config(page_title="AnimalSense AI", layout="wide", initial_sidebar_state="auto")
    st.html(Path(__file__).with_name("estilos.css"))
    repo = st.session_state.get("repositorio_revisor")
    if repo is None:
        _ingreso()
        return
    try:
        repo.verificar()
        pagina = _navegacion()
        if pagina == _MONITOREO:
            monitoreo_en_vivo(repo)
            return
        if "datos_panel" not in st.session_state:
            with st.spinner("Cargando eventos, capturas y revisiones…", show_time=True):
                st.session_state["datos_panel"] = vistas.Panel(**repo.consultar())
        _PAGINAS[pagina](st.session_state["datos_panel"], repo)
    except ErrorWeb as error:
        if error.codigo in ("sesion", "permiso"):
            _cerrar(str(error))
            st.rerun()
        st.error(str(error))
        st.button("Volver a intentar", on_click=_actualizar)
    except (KeyError, TypeError, ValueError):
        st.error("No se pudieron mostrar estos datos. Actualiza la información e inténtalo de nuevo.")
        st.button("Actualizar", on_click=_actualizar)


if __name__ == "__main__":
    main()
