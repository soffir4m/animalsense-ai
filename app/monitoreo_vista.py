"""Vista autenticada de la última inferencia recibida por el túnel SSH."""

from __future__ import annotations

from base64 import b64decode
from http.client import HTTPConnection, HTTPException
import json
from time import monotonic

import streamlit as st

from app.repositorio import ErrorWeb, RepositorioRevisor
from app.vistas import especie_texto, fecha_local
from src.monitoreo import PUERTO_MONITOREO


_MAX_RESPUESTA = 2 * 1024 * 1024
_INTERVALO_AUTORIZACION = 10


def _consultar() -> dict:
    # HTTPConnection usa el loopback directamente y no sigue redirecciones.
    conexion = HTTPConnection("127.0.0.1", PUERTO_MONITOREO, timeout=0.8)
    try:
        conexion.request("GET", "/fotograma")
        respuesta = conexion.getresponse()
        if respuesta.status != 200:
            raise OSError("Monitoreo no disponible.")
        cuerpo = respuesta.read(_MAX_RESPUESTA + 1)
        if len(cuerpo) > _MAX_RESPUESTA:
            raise ValueError("Respuesta demasiado grande.")
        datos = json.loads(cuerpo)
        if not isinstance(datos, dict):
            raise ValueError("Respuesta inválida.")
        return datos
    finally:
        conexion.close()


def _mostrar(datos: dict) -> None:
    estado = datos["estado"]
    fecha = fecha_local(datos.get("procesado_en"))
    if estado == "detenido":
        st.info("Programa detenido en la Raspberry Pi.")
        return
    if estado == "desconectado":
        st.warning("Cámara desconectada. El programa volverá a intentar la conexión.")
        return
    if datos.get("camara_activa"):
        st.caption("Cámara activa")
    if fecha:
        st.caption(f"Último fotograma procesado · {fecha:%d/%m/%Y %H:%M:%S} · hora de Costa Rica")
    if estado == "conectando":
        st.info("Esperando una inferencia actual." if datos.get("camara_activa") else
                "Conectando con la cámara. Todavía no hay fotogramas.")
        return
    if estado == "desactualizado":
        st.warning("Fotograma desactualizado. La vista se restablecerá cuando llegue una inferencia nueva.")
        return
    if estado == "privacidad_bloqueada":
        motivo = ("Se detectó presencia humana." if datos.get("privacidad") == "presencia_detectada"
                  else "La evaluación de presencia humana es indeterminada.")
        st.warning(f"Imagen bloqueada por privacidad. {motivo}")
        return
    if estado != "actualizado" or datos.get("privacidad") != "sin_deteccion_humana":
        st.warning("El fotograma actual no está disponible para visualizar.")
        return

    jpeg = datos["jpeg"]
    imagen = b64decode(jpeg, validate=True)
    if not imagen.startswith(b"\xff\xd8") or not imagen.endswith(b"\xff\xd9"):
        raise ValueError("Imagen inválida.")
    detecciones = datos["detecciones"]
    otras = sorted(especie_texto(especie) for especie in {d["especie"] for d in detecciones} - {"dog", "cat"})
    filas = [{
        "Especie": especie_texto(d["especie"]),
        "Confianza": f"{d['confianza']:.1%}",
    } for d in detecciones]
    fps = ["—" if datos[campo] is None else f"{datos[campo]:.2f}" for campo in ("fps_recepcion", "fps_inferencia")]
    st.caption(f"Fotograma actualizado · n.º {int(datos['fotograma'])}")
    st.html(f'<figure class="as-evidencia"><img src="data:image/jpeg;base64,{jpeg}" '
            'alt="Último fotograma autorizado con las detecciones marcadas"></figure>')
    indicadores = (("Perros visibles", datos["perros"]), ("Gatos visibles", datos["gatos"]),
                   ("FPS de recepción", fps[0]), ("FPS de inferencia", fps[1]))
    for columna, (titulo, valor) in zip(st.columns(4), indicadores):
        columna.metric(titulo, valor)
    st.caption("Otras especies · " + (", ".join(otras) if otras else "Ninguna"))
    if filas:
        st.dataframe(filas, hide_index=True, width="stretch", height="auto")
    else:
        st.info("Sin detecciones en este fotograma.")


def monitoreo_en_vivo(repo: RepositorioRevisor) -> None:
    """Actualiza solo esta sección y comprueba periódicamente la autorización."""
    st.title("Monitoreo en vivo")
    st.caption("Los conteos corresponden al fotograma actual. Los eventos registran apariciones y pueden corresponder al mismo animal.")
    st.caption("La ausencia de detección humana no garantiza la ausencia real de personas.")
    activo = st.toggle("Actualizar imagen en vivo", key="monitoreo_activo",
                       help="Pausar la visualización no detiene el procesamiento en la Raspberry Pi.")
    if not activo:
        if st.session_state.get("monitoreo_iniciado"):
            st.info("Visualización pausada. La Raspberry Pi continúa procesando.")
        else:
            st.info("Monitoreo no iniciado. Activa la actualización cuando el programa y el túnel SSH estén listos.")
        return
    st.session_state["monitoreo_iniciado"] = True
    # El punto de entrada acaba de verificar al revisor en este rerun completo.
    st.session_state["monitoreo_verificar_en"] = monotonic() + _INTERVALO_AUTORIZACION
    st.session_state["monitoreo_permiso"] = True

    @st.fragment(run_every=0.5)
    def actualizar() -> None:
        if monotonic() >= st.session_state["monitoreo_verificar_en"]:
            try:
                repo.verificar()
            except ErrorWeb as error:
                st.session_state["monitoreo_permiso"] = False
                st.session_state["monitoreo_verificar_en"] = monotonic() + 3
                if error.codigo in ("sesion", "permiso"):
                    st.rerun()
            else:
                st.session_state["monitoreo_permiso"] = True
                st.session_state["monitoreo_verificar_en"] = monotonic() + _INTERVALO_AUTORIZACION
        if not st.session_state["monitoreo_permiso"]:
            st.warning("No se pudo verificar la sesión. La vista en vivo se ha ocultado temporalmente.")
            return
        try:
            datos = _consultar()
        except (OSError, HTTPException, ValueError):
            if st.session_state.get("monitoreo_contacto"):
                st.warning("Se perdió el acceso al monitoreo. Comprueba si el programa se detuvo o el túnel SSH se cerró.")
            else:
                st.info("No hay un monitor accesible. Inicia el programa con monitoreo en vivo y comprueba el túnel SSH.")
            return
        st.session_state["monitoreo_contacto"] = True
        try:
            _mostrar(datos)
        except (KeyError, TypeError, ValueError):
            st.warning("No se pudo mostrar el fotograma recibido.")

    actualizar()
