"""Página de anotación manual y preparación del dataset."""

from __future__ import annotations

from base64 import b64encode
from collections import Counter, defaultdict
from datetime import date
from uuid import uuid4

import streamlit as st

from app.dataset import (CLASES, COORDENADAS, MAX_OBJETOS, Fila, contexto, datos_validacion,
                         estado_captura, exportar_zip, identificar_png, original_admitido, retirada,
                         validar_objetos)
from app.repositorio import ErrorWeb, RepositorioRevisor
from app.vistas import (Panel, _confianza, _fecha_texto, _grafico, _pagina, _texto_evento,
                        abrir_revision_evento, especie_texto, fecha_local)


_APTA = "Apta para exportación"
_RESULTADOS = {"confirmacion": "Confirmación", "correccion": "Corrección", "falso_positivo": "Falso positivo"}
_ESTADO = "dataset_borrador"
_PENDIENTE = "dataset_guardado_pendiente"


def _vigentes(versiones: list[Fila]) -> dict[str, Fila]:
    ultimas: dict[str, Fila] = {}
    for fila in versiones:  # El servidor ordena por fecha e identificador descendentes.
        ultimas.setdefault(fila["id_captura"], fila)
    return ultimas


def _registros(panel: Panel, versiones: list[Fila]) -> list[Fila]:
    ultimas = _vigentes(versiones)
    filas = []
    for captura in panel.capturas:
        uid = captura["id_captura"]
        eventos = panel.por_captura.get(uid, [])
        referencias, requeridos = contexto(eventos, panel.por_evento)
        validacion = ultimas.get(uid)
        revisadas = [panel.por_evento[e["id_evento"]][0] for e in eventos if panel.por_evento.get(e["id_evento"])]
        filas.append({"captura": captura, "eventos": eventos, "referencias": referencias, "requeridos": requeridos,
                      "validacion": validacion, "revisadas": revisadas, "historial": [
                          r for e in eventos for r in panel.por_evento.get(e["id_evento"], [])
                      ],
                      "estado": estado_captura(captura, validacion, referencias, requeridos)})
    return filas


def filtrar(
    filas: list[Fila], originales: list[str], corregidas: list[str], resultado: str, estado: str,
    desde: date | None, hasta: date | None,
) -> list[Fila]:
    visibles = []
    for ficha in filas:
        if estado != "Todos" and ficha["estado"] != estado:
            continue
        if originales or corregidas or resultado != "Todos":
            por_evento = {r["id_evento"]: r for r in ficha["revisadas"]}
            coincide = any(
                (not originales or evento["especie_predominante"] in originales)
                and (not corregidas or revision.get("especie_corregida") in corregidas)
                and (resultado == "Todos" or revision.get("resultado_validacion") == resultado)
                for evento in ficha["eventos"] for revision in (por_evento.get(evento["id_evento"], {}),)
            )
            if not coincide:
                continue
        if desde or hasta:
            fecha = fecha_local(ficha["captura"]["fecha_observacion"])
            if fecha is None or (desde and fecha.date() < desde) or (hasta and fecha.date() > hasta):
                continue
        visibles.append(ficha)
    return visibles


def _indicadores(filas: list[Fila]) -> None:
    revisadas = [f for f in filas if f["revisadas"]]
    validadas = [f for f in filas if f["validacion"] and f["validacion"]["estado"] == "validada"]
    firmas = _firmas_aptas(filas)
    aptas = [next(iter(cajas)) for cajas in firmas.values() if len(cajas) == 1]
    pendientes = sum(original_admitido(f["captura"]) and f["estado"] != _APTA for f in revisadas)
    valores = [
        ("Capturas disponibles", len(filas)), ("Imágenes con revisión humana", len(revisadas)),
        ("Imágenes con validación guardada", len(validadas)), ("Pendientes de validación", pendientes),
        ("Aptas para exportación", len(aptas)),
        ("Objetos etiquetados en imágenes aptas", sum(map(len, aptas))),
    ]
    for inicio in (0, 3):
        for col, (nombre, cantidad) in zip(st.columns(3), valores[inicio:inicio + 3]):
            col.metric(nombre, cantidad, border=True)
    st.caption("Una captura puede corresponder a varios eventos y contener varios objetos. "
               "Las validaciones guardadas incluyen las que deben actualizarse tras una nueva revisión. "
               "La exportación comprueba de nuevo que el archivo original coincida con la validación.")


def _filtros(filas: list[Fila]) -> list[Fila]:
    with st.container(border=True, key="tarjeta_dataset_filtros"):
        st.subheader("Filtrar capturas")
        a, b, c = st.columns(3)
        originales = sorted({e["especie_predominante"] for f in filas for e in f["eventos"]})
        corregidas = sorted({r["especie_corregida"] for f in filas for r in f["revisadas"] if r["especie_corregida"]})
        original = a.multiselect("Especie original", originales, format_func=especie_texto)
        corregida = b.multiselect("Especie corregida", corregidas, format_func=especie_texto)
        resultado = c.selectbox("Resultado de revisión", ["Todos", *_RESULTADOS], format_func=lambda x: _RESULTADOS.get(x, x))
        a, b, c = st.columns(3)
        estado = a.selectbox("Estado de validación", ["Todos", *sorted({f["estado"] for f in filas})])
        desde = b.date_input("Observación desde", value=None, format="DD/MM/YYYY")
        hasta = c.date_input("Observación hasta", value=None, format="DD/MM/YYYY")
    if desde and hasta and desde > hasta:
        st.warning("La fecha inicial debe ser anterior o igual a la fecha final.")
        return []
    return filtrar(filas, original, corregida, resultado, estado, desde, hasta)


def _nombre(panel: Panel, ficha: Fila) -> str:
    captura = ficha["captura"]
    return f"{_fecha_texto(captura['fecha_observacion'])} · {panel.dispositivo(captura)} · {captura['id_captura'][:8]}"


def _figura(png: bytes, titulo: str, ancho: int, alto: int, objetos: list[Fila], *, rejilla: bool) -> None:
    imagen = b64encode(png).decode("ascii")
    recuadros = []
    for i, caja in enumerate(objetos, 1):
        x1, y1, x2, y2 = (caja[k] for k in COORDENADAS)
        estilo = f"left:{x1 / ancho:.8%};top:{y1 / alto:.8%};width:{(x2 - x1) / ancho:.8%};height:{(y2 - y1) / alto:.8%}"
        recuadros.append(f'<span class="as-dataset-caja" style="{estilo}"><span>{i} · {CLASES[caja["clase"]]}</span></span>')
    clase = "as-dataset-marco as-dataset-rejilla" if rejilla else "as-dataset-marco"
    st.html(f'<figure class="as-evidencia"><div class="{clase}"><img alt="{titulo}" src="data:image/png;base64,{imagen}">'
            f'{"".join(recuadros)}</div><figcaption>{titulo}</figcaption></figure>')


def _historial(panel: Panel, ficha: Fila) -> None:
    if not ficha["eventos"]:
        st.info("No hay eventos asociados a esta captura.")
        return
    vigentes = {r["id_evento"]: r for r in ficha["revisadas"]}
    st.dataframe([
        {"Evento": e["id_evento"][:8], "Predicción original": especie_texto(e["especie_predominante"]),
         "Confianza del modelo": _confianza(e["confianza_promedio"]),
         "Especie corregida": especie_texto(r["especie_corregida"]) if r.get("especie_corregida") else "—",
         "Revisión vigente": _RESULTADOS.get(r.get("resultado_validacion"), "Sin revisión"),
         "Observaciones": r.get("observaciones") or "—"}
        for e in ficha["eventos"] for r in (vigentes.get(e["id_evento"], {}),)
    ], hide_index=True, width="stretch")
    eventos = {e["id_evento"]: e for e in ficha["eventos"]}
    if len(eventos) == 1:
        destino = next(iter(eventos))
    else:
        destino = st.selectbox("Evento para revisar", eventos, index=None,
                               format_func=lambda uid: _texto_evento(panel, eventos[uid]),
                               key=f"dataset_evento_revision_{ficha['captura']['id_captura']}")
    st.button("Revisar evento", disabled=destino is None, on_click=abrir_revision_evento, args=(destino,))
    if ficha["historial"]:
        with st.expander("Historial de revisiones de los eventos"):
            st.dataframe([
                {"Evento": r["id_evento"][:8], "Fecha": _fecha_texto(r["fecha_revision"]),
                 "Decisión": _RESULTADOS[r["resultado_validacion"]],
                 "Especie corregida": especie_texto(r["especie_corregida"]) if r["especie_corregida"] else "—",
                 "Observaciones": r["observaciones"] or "—"}
                for r in ficha["historial"]
            ], hide_index=True, width="stretch")


def _descargar(repo: RepositorioRevisor, captura: Fila, variante: str) -> bytes | None:
    try:
        with st.spinner("Cargando evidencia privada…"):
            return repo.imagen(captura, variante)
    except ErrorWeb as error:
        if error.codigo in ("sesion", "permiso"):
            raise
        st.warning(str(error))
        return None


def _confirmar(repo: RepositorioRevisor, uid: str, valores: Fila) -> None:
    intento = st.session_state.get(_PENDIENTE)
    if intento is not None and (intento["captura"] != uid or intento["datos"] != valores):
        raise ErrorWeb("incierto", "Confirma primero la validación pendiente antes de guardar otra.")
    nuevo = intento is None
    intento = intento or {"captura": uid, "id": str(uuid4()), "datos": valores}
    st.session_state[_PENDIENTE] = intento
    try:
        repo.guardar_validacion_dataset(uid, intento["id"], valores)
    except ErrorWeb as error:
        if error.codigo in ("conflicto", "rechazo"):
            st.session_state.pop(_PENDIENTE, None)
        elif nuevo and error.codigo in ("incierto", "red", "datos"):
            st.session_state["dataset_error"] = str(error)
            st.rerun()
        raise
    st.session_state.pop(_PENDIENTE, None)
    st.session_state.pop(_ESTADO, None)
    st.session_state.pop("datos_panel", None)
    st.session_state["dataset_aviso"] = "Validación guardada y verificada en Supabase."
    st.rerun()


def _operacion(accion) -> None:
    try:
        accion()
    except ErrorWeb as error:
        if error.codigo in ("sesion", "permiso"):
            raise
        st.error(str(error))


def _ultima_ficha(repo: RepositorioRevisor, uid: str) -> Fila:
    panel = Panel(**repo.consultar())
    for ficha in _registros(panel, repo.validaciones_dataset()):
        if ficha["captura"]["id_captura"] == uid:
            return ficha
    raise ErrorWeb("anotacion", "La captura ya no está disponible.")


def _guardar(
    repo: RepositorioRevisor, ficha: Fila, png: tuple[int, int, str], objetos: list[Fila],
    negativa: bool, privacidad: bool, cobertura: bool,
) -> None:
    uid = ficha["captura"]["id_captura"]
    nueva = _ultima_ficha(repo, uid)
    if nueva["referencias"] != ficha["referencias"] or nueva["validacion"] != ficha["validacion"]:
        raise ErrorWeb("anotacion", "Cambiaron las revisiones o la anotación de esta captura. Actualiza los datos.")
    original = repo.imagen(nueva["captura"], "original")
    if identificar_png(original, nueva["captura"]) != png:
        raise ErrorWeb("evidencia", "El original cambió. Abre y revisa la imagen actual antes de validar.")
    datos = datos_validacion(objetos, png, negativa, nueva["referencias"], nueva["requeridos"],
                             privacidad=privacidad, cobertura=cobertura)
    _confirmar(repo, uid, datos)


def _editor(ficha: Fila, repo: RepositorioRevisor, png: tuple[int, int, str], objetos: list[Fila]) -> None:
    ancho, alto, _ = png
    captura = ficha["captura"]
    uid = captura["id_captura"]
    st.subheader("Anotar sobre la imagen original")
    st.caption("Clase objetivo: perro o gato. Indica los bordes superior, izquierdo, inferior y derecho en píxeles. "
               "La cuadrícula de la vista previa marca intervalos del 10 %. Añade una caja por objeto.")
    if len(objetos) < MAX_OBJETOS:
        with st.form(f"dataset_caja_{uid}", clear_on_submit=True):
            clase = st.selectbox("Especie del objeto", list(CLASES), format_func=CLASES.__getitem__)
            enlaces = st.multiselect(
                "Eventos revisados que corresponden a este objeto", list(ficha["requeridos"]),
                format_func=lambda e: f"{CLASES[ficha['requeridos'][e]]} · {e[:8]}",
                help="Déjalo vacío si anotaste un objeto adicional sin una revisión de evento asociada.",
            )
            a, b = st.columns(2)
            x1 = a.number_input("Borde izquierdo (x)", 0, ancho, value=None, step=1)
            y1 = a.number_input("Borde superior (y)", 0, alto, value=None, step=1)
            x2 = b.number_input("Borde derecho (x)", 0, ancho, value=None, step=1)
            y2 = b.number_input("Borde inferior (y)", 0, alto, value=None, step=1)
            if st.form_submit_button("Añadir caja"):
                objeto = {"clase": clase, **dict(zip(COORDENADAS, (x1, y1, x2, y2))), "eventos": enlaces}
                def agregar() -> None:
                    prueba = [*objetos, objeto]
                    vinculados = {e: ficha["requeridos"].get(e) for o in prueba for e in o["eventos"]}
                    validar_objetos(prueba, ancho, alto, False, vinculados)
                    objetos.append(objeto)
                    st.rerun()
                _operacion(agregar)
    if objetos:
        st.dataframe([{"Caja": i, "Especie": CLASES[o["clase"]], "Izquierda": o["x_min"], "Superior": o["y_min"],
                       "Derecha": o["x_max"], "Inferior": o["y_max"], "Eventos vinculados": len(o["eventos"])}
                      for i, o in enumerate(objetos, 1)], hide_index=True, width="stretch")
        quitar = st.selectbox("Caja para retirar del borrador", list(range(1, len(objetos) + 1)),
                             key=f"dataset_quitar_{uid}", index=None)
        if st.button("Quitar caja", disabled=quitar is None):
            objetos.pop(quitar - 1)
            st.rerun()
    with st.form(f"dataset_validar_{uid}"):
        negativa = st.checkbox("Verifiqué que esta imagen no contiene perros ni gatos.", disabled=bool(objetos))
        privacidad = st.checkbox("Revisé el original y no aparecen personas.")
        cobertura = st.checkbox("Cada perro o gato visible tiene una caja correcta, o verifiqué que no hay ninguno.")
        if st.form_submit_button("Guardar validación", type="primary"):
            _operacion(lambda: _guardar(repo, ficha, png, objetos, negativa, privacidad, cobertura))


def _ofrecer_retirada(repo: RepositorioRevisor, uid: str, validacion: Fila) -> None:
    with st.expander("Retirar esta validación"):
        st.caption("La captura queda excluida de futuras exportaciones. Se conserva el historial.")
        confirmar = st.checkbox("Confirmo que quiero retirar la validación.", key=f"dataset_retirar_{uid}")
        if st.button("Retirar validación", disabled=not confirmar):
            def retirar() -> None:
                if _ultima_ficha(repo, uid)["validacion"] != validacion:
                    raise ErrorWeb("anotacion", "Hay una nueva versión. Actualiza los datos antes de retirarla.")
                _confirmar(repo, uid, retirada())
            _operacion(retirar)


def _ficha(panel: Panel, ficha: Fila, repo: RepositorioRevisor, habilitada: bool) -> None:
    captura = ficha["captura"]
    uid = captura["id_captura"]
    validacion = ficha["validacion"]
    st.markdown(f"**{ficha['estado']}**")
    if validacion:
        st.caption(f"Última versión guardada · {_fecha_texto(validacion['fecha_validacion'])}")
        if habilitada and validacion["estado"] == "validada":
            _ofrecer_retirada(repo, uid, validacion)
    _historial(panel, ficha)
    if not original_admitido(captura):
        st.info("Se requiere un original privado con evaluación humana explícitamente negativa.")
        return
    original = _descargar(repo, captura, "original")
    if original is None:
        return
    try:
        png = identificar_png(original, captura)
    except ErrorWeb as error:
        st.error(str(error))
        return
    ancho, alto, huella = png
    version = validacion["id_validacion"] if validacion else None
    clave = (uid, version, huella)
    borrador = st.session_state.get(_ESTADO)
    if borrador is None or borrador["clave"] != clave:
        previos = validacion["objetos"] if validacion and validacion["sha256_original"] == huella else []
        borrador = {"clave": clave, "objetos": list(previos)}
        st.session_state[_ESTADO] = borrador
    objetos = borrador["objetos"]
    editar = habilitada and bool(ficha["revisadas"])
    rejilla = st.toggle("Mostrar cuadrícula de referencia", value=editar, key=f"dataset_rejilla_{uid}")
    anotada = st.toggle("Comparar con la imagen anotada por el sistema", key=f"dataset_comparar_{uid}",
                        disabled=not bool(captura.get("ruta_anotada")))
    contenedores = st.columns(2) if anotada else [st.container()]
    with contenedores[0]:
        _figura(original, f"Original · {ancho} × {alto} px", ancho, alto, objetos, rejilla=rejilla)
    if anotada:
        with contenedores[1]:
            referencia = _descargar(repo, captura, "anotada")
            if referencia is not None:
                _figura(referencia, "Anotada por el detector · Solo referencia", ancho, alto, [], rejilla=False)
    if editar:
        _editor(ficha, repo, png, objetos)
    elif not ficha["revisadas"]:
        st.info("Registra primero una revisión humana para algún evento asociado desde la página Revisiones.")


def _firmas_aptas(filas: list[Fila]) -> dict[str, set[tuple]]:
    por_huella: dict[str, set[tuple]] = defaultdict(set)
    for ficha in filas:
        if ficha["estado"] == _APTA:
            v = ficha["validacion"]
            firma = tuple(sorted((o["clase"], *(o[k] for k in COORDENADAS)) for o in v["objetos"]))
            por_huella[v["sha256_original"]].add(firma)
    return por_huella


def _analisis(filas: list[Fila]) -> None:
    distribucion = Counter(f["estado"] for f in filas)
    objetos: Counter[str] = Counter()
    imagenes: dict[str, set[str]] = defaultdict(set)
    comparaciones: Counter = Counter()
    for ficha in filas:
        eventos = {e["id_evento"]: e for e in ficha["eventos"]}
        for r in ficha["revisadas"]:
            if r["especie_corregida"]:
                comparaciones[(especie_texto(eventos[r["id_evento"]]["especie_predominante"]),
                               especie_texto(r["especie_corregida"]))] += 1
    # Para los conteos de entrenamiento, la misma huella representa una imagen.
    por_huella = _firmas_aptas(filas)
    for huella, firmas in por_huella.items():
        if len(firmas) == 1:
            for clase, *_ in next(iter(firmas)):
                objetos[clase] += 1
                imagenes[clase].add(huella)
    a, b = st.columns(2)
    with a.container(border=True, key="tarjeta_dataset_objetos"):
        st.subheader("Objetos etiquetados por especie")
        _grafico([{"Especie": CLASES[k], "Objetos": v} for k, v in objetos.items()], "Especie", "Objetos")
    with b.container(border=True, key="tarjeta_dataset_estados"):
        st.subheader("Capturas por estado")
        _grafico([{"Estado": k, "Capturas": v} for k, v in distribucion.items()], "Estado", "Capturas")
    st.subheader("Imágenes y objetos por clase")
    st.dataframe([{"Especie": nombre, "Imágenes aptas distintas": len(imagenes[clase]), "Objetos": objetos[clase]}
                  for clase, nombre in CLASES.items()], hide_index=True, width="stretch")
    if any(len(firmas) > 1 for firmas in por_huella.values()):
        st.warning("Las imágenes idénticas con etiquetas incompatibles se excluyen de los conteos por clase.")
    st.subheader("Predicciones originales y correcciones")
    if comparaciones:
        st.dataframe([{"Predicción original": p, "Especie corregida": c, "Eventos": n}
                      for (p, c), n in comparaciones.most_common()], hide_index=True, width="stretch")
    else:
        st.info("No hay correcciones de especie para estas capturas.")


def _enlace_zip(datos: bytes) -> None:
    # Solo se inserta Base64 generado internamente. No se incrustan textos de la base de datos.
    base64_zip = b64encode(datos).decode("ascii")
    st.html(f"""<button class="as-dataset-descarga" id="as-dataset-descarga" type="button">Descargar ZIP preparado</button>
<script>
(() => {{
    const boton = document.getElementById("as-dataset-descarga");
    boton.onclick = () => {{
        const bytes = Uint8Array.from(atob("{base64_zip}"), c => c.charCodeAt(0));
        const url = URL.createObjectURL(new Blob([bytes], {{type: "application/zip"}}));
        const enlace = document.createElement("a");
        enlace.href = url;
        enlace.download = "animalsense-anotaciones.zip";
        enlace.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    }};
}})();
</script>""", unsafe_allow_javascript=True)


def _exportacion(panel: Panel, fichas: list[Fila], repo: RepositorioRevisor) -> None:
    st.subheader("Exportar anotaciones")
    st.caption("El esquema actual no identifica sesiones independientes. El ZIP prepara imágenes y etiquetas sin asignar entrenamiento y validación.")
    aptas = {f["captura"]["id_captura"]: f for f in fichas if f["estado"] == _APTA}
    if not aptas:
        st.info("Todavía no hay imágenes aptas para descargar.")
        return
    ids = st.multiselect("Capturas para el ZIP", aptas, format_func=lambda uid: _nombre(panel, aptas[uid]))
    autorizada = st.checkbox("La descarga local de estas evidencias privadas está autorizada.")
    if st.button("Generar ZIP", type="primary", disabled=not ids or not autorizada):
        def generar() -> None:
            actual = Panel(**repo.consultar())
            datos = {f["captura"]["id_captura"]: f for f in _registros(actual, repo.validaciones_dataset())}
            if any(uid not in datos for uid in ids):
                raise ErrorWeb("evidencia", "Una captura seleccionada ya no está disponible.")
            entradas = [(f["captura"], f["validacion"], f["referencias"], f["requeridos"])
                        for uid in ids if (f := datos[uid])]
            zip_bytes, cantidad = exportar_zip(entradas, repo.imagen)
            unidad = "imagen original" if cantidad == 1 else "imágenes originales distintas"
            st.success(f"ZIP preparado con {cantidad} {unidad}.")
            _enlace_zip(zip_bytes)
        with st.spinner("Comprobando los originales y preparando el ZIP…"):
            _operacion(generar)


def dataset_entrenamiento(panel: Panel, repo: RepositorioRevisor) -> None:
    st.title("Dataset de entrenamiento")
    st.caption("Prepara imágenes originales y anotaciones para detección supervisada de perros y gatos.")
    if aviso := st.session_state.pop("dataset_aviso", None):
        st.success(aviso)
    if error := st.session_state.pop("dataset_error", None):
        st.error(error)
    try:
        with st.spinner("Consultando validaciones…"):
            versiones = repo.validaciones_dataset()
        habilitada = True
    except ErrorWeb as error:
        if error.codigo != "esquema":
            raise
        versiones = []
        habilitada = False
        st.warning("Falta aplicar la migración validaciones_dataset.sql. Puedes consultar evidencias y revisiones. "
                   "El guardado y la exportación estarán disponibles después de aplicarla.")
    filas = _registros(panel, versiones)
    _indicadores(filas)
    if intento := st.session_state.get(_PENDIENTE):
        st.warning("Hay una validación pendiente de confirmar. Un reintento conserva su UUID.")
        if st.button("Reintentar validación"):
            _operacion(lambda: _confirmar(repo, intento["captura"], intento["datos"]))
        return
    if filas:
        vistas = _filtros(filas)
        seleccion, analisis, exportacion = st.tabs(["Anotación", "Análisis", "Exportación"])
        with seleccion:
            if not vistas:
                st.info("Ninguna captura coincide con estos filtros.")
            else:
                candidatas = {f["captura"]["id_captura"]: f for f in _pagina(vistas, "dataset_pagina")}
                uid = st.selectbox("Selecciona una captura", candidatas, index=None, format_func=lambda u: _nombre(panel, candidatas[u]))
                if uid:
                    _ficha(panel, candidatas[uid], repo, habilitada)
        with analisis:
            _analisis(vistas)
        with exportacion:
            _exportacion(panel, vistas, repo)
    else:
        st.info("Todavía no hay capturas disponibles.")
    with st.expander("Del monitoreo al futuro reentrenamiento"):
        st.markdown("Detección → revisión humana → validación de anotaciones → exportación del dataset → "
                    "futuro fine-tuning → evaluación → despliegue.")
        st.caption("Exportar el dataset conserva los pesos actuales de YOLO. El reentrenamiento está pendiente.")
