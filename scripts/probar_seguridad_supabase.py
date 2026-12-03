"""Prueba RLS y Storage con las sesiones de aplicación y escrituras sintéticas."""

from __future__ import annotations

import argparse
import json
import sys
import warnings
from base64 import b64decode
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from getpass import GetPassWarning, getpass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from httpx import HTTPStatusError, RequestError
from storage3.exceptions import StorageApiError
from supabase import AuthApiError, AuthRetryableError, Client, PostgrestAPIError

from scripts.probar_supabase import _guardar_informe, _validar_salida
from src.config import Configuracion, ErrorConfiguracion, cargar_configuracion
from src.supabase_cliente import ClienteSupabase, ErrorSupabase

_BUCKET = "animal-captures"
_PNG = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC")
_TABLAS = {"dispositivos": "id_dispositivo", "eventos": "id_evento",
           "capturas": "id_captura", "revisiones": "id_revision"}
_CAMBIOS = {
    "dispositivos": {"nombre": "Prueba de seguridad"},
    "eventos": {"estado_revision": "revision_humana"},
    "capturas": {"ancho": 1, "alto": 1},
    "revisiones": {"observaciones": "Prueba sintética modificada"},
}
_CAMPOS_SINTETICOS = {"eventos": "id_fuente", "capturas": "id_camara", "revisiones": "observaciones"}
_DESCRIPCIONES = {
    "denegado": "El servicio rechazó explícitamente el acceso.",
    "ausente": "El recurso no existe o el servicio oculta su existencia.",
    "validacion": "El servicio rechazó los datos o una restricción de integridad.",
    "conexion": "Falló la conexión o el servicio no respondió correctamente.",
    "autenticacion": "La sesión o las credenciales no fueron aceptadas.",
    "configuracion": "Revisa el perfil, la clave publicable y la configuración del dispositivo.",
    "respuesta_inesperada": "La respuesta no permite comprobar el permiso.",
}


def _tipo_error(error: Exception) -> str:
    """Clasifica códigos conocidos y descarta mensajes del proveedor."""
    if isinstance(error, (RequestError, AuthRetryableError)):
        return "conexion"
    if isinstance(error, PostgrestAPIError):
        codigo = str(error.code)
        if codigo == "42501":
            return "denegado"
        if codigo.startswith(("08", "PGRST0")):
            return "conexion"
        if codigo.startswith("PGRST3"):
            return "autenticacion"
        if codigo.startswith(("22", "23", "PGRST1")):
            return "validacion"
        if codigo in ("PGRST205", "42P01"):
            return "ausente"
    if isinstance(error, StorageApiError):
        codigo = error.code
        estado = str(error.status)
        # storage3 2.34.1 puede envolver el JSON moderno como un error genérico.
        causa = error.__cause__
        respuesta = causa if isinstance(causa, HTTPStatusError) else getattr(causa, "__context__", None)
        if isinstance(respuesta, HTTPStatusError):
            try:
                cuerpo = respuesta.response.json()
            except ValueError:
                cuerpo = None
            if isinstance(cuerpo, dict) and isinstance(cuerpo.get("code"), str):
                codigo = cuerpo["code"]
        codigo = str(codigo).lower().replace(" ", "").replace("_", "")
        if codigo in ("invalidjwt", "invalidsignature", "signaturedoesnotmatch", "expiredtoken", "unauthenticated") or estado == "401":
            return "autenticacion"
        if codigo in ("nosuchkey", "nosuchbucket", "notfound", "404") or estado == "404":
            return "ausente"
        if codigo in ("accessdenied", "forbidden", "42501") or estado == "403":
            return "denegado"
        if codigo in ("entitytoolarge", "invalidkey", "invalidrequest") or estado in ("400", "409", "413", "415"):
            return "validacion"
        if estado in ("408", "429") or estado.startswith("5"):
            return "conexion"
    if isinstance(error, AuthApiError):
        return "autenticacion"
    if isinstance(error, ErrorConfiguracion):
        return "configuracion"
    if isinstance(error, ErrorSupabase):
        if error.codigo in ("conexion", "permiso_denegado", "dispositivo_no_visible"):
            return {"conexion": "conexion", "permiso_denegado": "denegado",
                    "dispositivo_no_visible": "ausente"}[error.codigo]
        if error.codigo in ("autenticacion", "sesion", "credenciales_invalidas"):
            return "autenticacion"
        if error.codigo in ("dispositivo_inactivo", "dispositivo_incorrecto", "usuario_no_autorizado"):
            return "denegado"
        if error.codigo in ("deshabilitado", "variables_faltantes", "clave_invalida", "url_invalida",
                            "dispositivo_invalido", "credenciales_interactivas", "cuentas_independientes"):
            return "configuracion"
    return "respuesta_inesperada"


class _Pruebas:
    """Resultados de un rol. Los valores devueltos por Supabase quedan en memoria."""

    def __init__(self, rol: str, resultados: list[dict[str, Any]]) -> None:
        self.rol = rol
        self.resultados = resultados

    def anotar(self, prueba: str, estado: str, motivo: str, detalle: str, **datos: Any) -> None:
        self.resultados.append({"rol": self.rol, "prueba": prueba, "estado": estado,
                                "motivo": motivo, "detalle": detalle, **datos})

    def pendiente(self, prueba: str, detalle: str) -> None:
        self.anotar(prueba, "pendiente", "preparacion", detalle)

    def ejecutar(
        self, prueba: str, operacion: Callable[[], Any], *, permitir: bool,
        control_positivo: bool = False, preparar: str | None = None,
        escritura: bool = False, posible_recurso: dict[str, str] | None = None,
    ) -> Any:
        try:
            valor = operacion()
        except KeyboardInterrupt:
            if posible_recurso:
                self.anotar(prueba, "no_concluyente", "interrupcion",
                            "La operación se interrumpió antes de confirmar su resultado.",
                            recurso_sintetico={**posible_recurso, "persistencia": "posible"})
            raise
        except Exception as error:
            tipo = _tipo_error(error)
            if tipo == "denegado":
                estado = "fallida" if permitir else "aprobada"
            elif tipo == "ausente" and control_positivo and not permitir and not escritura:
                self.anotar(prueba, "aprobada", "oculto_con_control",
                            "El recurso fue visible con una sesión autorizada y quedó oculto en esta consulta.")
                return None
            else:
                estado = "no_concluyente"
            datos = {}
            if posible_recurso and tipo in ("conexion", "respuesta_inesperada"):
                datos["recurso_sintetico"] = {**posible_recurso, "persistencia": "posible"}
            self.anotar(prueba, estado, tipo, _DESCRIPCIONES[tipo], **datos)
            return None
        if valor:
            if permitir:
                self.anotar(prueba, "aprobada", "acceso_observado", "Se observó el acceso esperado.")
                return valor
            datos = {}
            if posible_recurso:
                datos["recurso_sintetico"] = {**posible_recurso, "persistencia": "respuesta_exitosa"}
            self.anotar(prueba, "fallida", "acceso_inesperado", "El servicio permitió una operación que debía rechazar.",
                        **datos)
        elif control_positivo and not permitir and not escritura:
            self.anotar(prueba, "aprobada", "filtrado_con_control", "La consulta ocultó datos vistos por el usuario autorizado.")
        elif preparar:
            self.pendiente(prueba, preparar)
        else:
            datos = {}
            if posible_recurso:
                datos["recurso_sintetico"] = {**posible_recurso, "persistencia": "posible"}
            detalle = ("Una escritura sin filas afectadas no demuestra que el permiso esté denegado."
                       if escritura else "La consulta quedó vacía y no aporta una comprobación de acceso.")
            self.anotar(prueba, "no_concluyente", "respuesta_vacia", detalle, **datos)
        return None


def _filas(consulta: Any) -> list[dict[str, Any]]:
    datos = consulta.execute().data
    if not isinstance(datos, list) or any(not isinstance(fila, dict) for fila in datos):
        raise ValueError("Respuesta de tabla inesperada.")
    return datos


def _clave_de_captura(fila: dict[str, Any], dispositivo: str) -> str | None:
    try:
        uuid = UUID(fila["id_captura"]).hex
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    for variante in ("original", "anotada"):
        clave = f"{dispositivo}/{uuid}/{variante}.png"
        if fila.get(f"ruta_{variante}") == clave:
            return clave
    return None


def _descargar(sdk: Client, clave: str) -> bool:
    contenido = sdk.storage.from_(_BUCKET).download(clave)
    if not isinstance(contenido, bytes) or not contenido:
        raise ValueError("Respuesta de Storage inesperada.")
    return True


def _lecturas(sdk: Client, pruebas: _Pruebas, dispositivo: str) -> dict[str, str]:
    control = {}
    for tabla in ("dispositivos", "eventos", "capturas"):
        pk = _TABLAS[tabla]
        columnas = "id_captura,ruta_original,ruta_anotada" if tabla == "capturas" else pk
        filas = pruebas.ejecutar(
            f"leer_{tabla}",
            lambda: _filas(sdk.table(tabla).select(columnas).eq("id_dispositivo", dispositivo).limit(1)),
            permitir=True,
        )
        if filas and isinstance(filas[0].get(pk), str) and filas[0][pk]:
            control[tabla] = filas[0][pk]
        if tabla != "capturas":
            continue
        clave = _clave_de_captura(filas[0], dispositivo) if filas else None
        if clave is None:
            pruebas.pendiente("descargar_imagen", "Se necesita una captura visible con una clave válida.")
        elif pruebas.ejecutar("descargar_imagen", lambda: _descargar(sdk, clave), permitir=True):
            control["imagen"] = clave
    return control


def _aislamiento(sdk: Client, pruebas: _Pruebas, dispositivo: str) -> None:
    for tabla in ("dispositivos", "eventos", "capturas"):
        pruebas.ejecutar(
            f"leer_{tabla}_ajenos",
            lambda: _filas(sdk.table(tabla).select(_TABLAS[tabla]).neq("id_dispositivo", dispositivo).limit(1)),
            permitir=False, preparar="Se necesita un segundo dispositivo y datos cuya existencia pueda verificarse.",
        )
    pruebas.pendiente("descargar_imagen_ajena", "Se necesita una imagen de otro dispositivo confirmada por su propietario.")


def _insertar_sintetico(sdk: Client, pruebas: _Pruebas, tabla: str, fila: dict[str, Any]) -> None:
    pk = _TABLAS[tabla]

    def insertar() -> bool:
        # Un INSERT sin RETURNING prueba la escritura aunque SELECT filtre la nueva fila.
        sdk.table(tabla).insert(fila, returning="minimal").execute()
        return True

    pruebas.ejecutar(
        f"insertar_{tabla}", insertar,
        permitir=False, escritura=True, posible_recurso={"tabla": tabla, "id": fila[pk]},
    )


def _mutaciones_sinteticas(sdk: Client, pruebas: _Pruebas, dispositivo: str, tablas: tuple[str, ...]) -> None:
    for tabla in tablas:
        for operacion in ("modificar", "eliminar"):
            # La clave y su ámbito se construyen aquí. Ningún dato de una lectura se usa para escribir.
            uuid = uuid4().hex
            pk = _TABLAS[tabla]
            identificador = f"prueba-seguridad-{uuid}" if tabla == "dispositivos" else uuid
            consulta = sdk.table(tabla)
            mutacion = (consulta.update(_CAMBIOS[tabla], returning="representation") if operacion == "modificar"
                        else consulta.delete(returning="representation"))
            filtro = mutacion.eq(pk, identificador)
            if tabla in ("eventos", "capturas"):
                filtro = filtro.eq("id_dispositivo", dispositivo)
            if tabla in _CAMPOS_SINTETICOS:
                filtro = filtro.eq(_CAMPOS_SINTETICOS[tabla], "prueba-seguridad")
            pruebas.ejecutar(f"{operacion}_{tabla}", lambda: _filas(filtro), permitir=False, escritura=True)


def _storage_sintetico(sdk: Client, pruebas: _Pruebas, dispositivo: str, carpeta_subida: str) -> None:
    bucket = sdk.storage.from_(_BUCKET)
    for operacion, carpeta in (("subir", carpeta_subida), ("sobrescribir", dispositivo), ("eliminar", dispositivo)):
        # La prueba nunca apunta a una imagen existente ni usa una ruta introducida por el operador.
        clave = f"{carpeta}/{uuid4().hex}/original.png"
        opciones = {"content-type": "image/png", "upsert": "false"}
        if operacion == "subir":
            accion = lambda: bucket.upload(clave, _PNG, file_options=opciones)
        elif operacion == "sobrescribir":
            accion = lambda: bucket.update(clave, _PNG, file_options=opciones)
        else:
            accion = lambda: bucket.remove([clave])
        posible = {"bucket": _BUCKET, "clave": clave} if operacion != "eliminar" else None
        prueba = "subir_fuera_de_carpeta" if operacion == "subir" and carpeta != dispositivo else f"{operacion}_imagen"
        pruebas.ejecutar(prueba, accion, permitir=False, escritura=True, posible_recurso=posible)


def _anonimo(sdk: Client, pruebas: _Pruebas, control: dict[str, str]) -> None:
    for tabla, pk in _TABLAS.items():
        consulta = sdk.table(tabla).select(pk).limit(1)
        if tabla in control:
            consulta = consulta.eq(pk, control[tabla])
        pruebas.ejecutar(f"leer_{tabla}", lambda: _filas(consulta), permitir=False, control_positivo=tabla in control)
    if "imagen" in control:
        pruebas.ejecutar("descargar_imagen", lambda: _descargar(sdk, control["imagen"]),
                         permitir=False, control_positivo=True)
    else:
        pruebas.pendiente("descargar_imagen", "Se necesita una imagen cuya descarga se confirme con una sesión autorizada.")


def _config_revisor(configuracion: Configuracion) -> Configuracion:
    if not sys.stdin.isatty():
        raise ErrorSupabase("credenciales_interactivas", "Se requiere una terminal interactiva.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            correo = getpass("Correo del revisor (oculto): ").strip()
            clave = getpass("Contraseña del revisor (oculta): ")
    except (EOFError, GetPassWarning):
        raise ErrorSupabase("credenciales_interactivas", "No se pudo leer las credenciales sin eco.") from None
    if correo.casefold() == configuracion.entorno.get("SUPABASE_DEVICE_EMAIL", "").strip().casefold():
        raise ErrorSupabase("cuentas_independientes", "La cuenta del revisor debe ser distinta a la del dispositivo.")
    return Configuracion(configuracion.secciones, {
        **configuracion.entorno, "SUPABASE_DEVICE_EMAIL": correo, "SUPABASE_DEVICE_PASSWORD": clave,
    })


def _evaluar_rol(
    rol: str, configuracion: Configuracion, resultados: list[dict[str, Any]],
    control_anonimo: dict[str, str], *, solo_control: bool = False,
) -> None:
    pruebas = _Pruebas("control_anonimo" if solo_control else rol, resultados)
    cliente: ClienteSupabase | None = None
    etapa = "sesion"
    try:
        config = _config_revisor(configuracion) if rol == "revisor" else configuracion
        cliente = ClienteSupabase(config, diagnostico=True)
        if rol != "anonimo":
            cliente.iniciar_sesion()
            cliente.verificar_sesion()
        elif cliente._cliente.auth.get_session() is not None:
            raise ErrorSupabase("sesion", "El cliente anónimo recibió una sesión.")
        pruebas.anotar("sesion", "aprobada", "sesion_correcta",
                       "Se verificó la identidad autenticada." if rol != "anonimo" else "El cliente usa solo la clave publicable.")
        sdk = cliente._cliente
        if rol == "anonimo":
            _anonimo(sdk, pruebas, control_anonimo)
            return
        dispositivo = config.entorno["DEVICE_ID"]
        if rol == "dispositivo":
            etapa = "dispositivo_autorizado"
            cliente.consultar_dispositivo()
            pruebas.anotar(etapa, "aprobada", "propietario_activo", "La cuenta corresponde al dispositivo activo.")
        etapa = "permisos"
        control_anonimo.update(_lecturas(sdk, pruebas, dispositivo))
        if solo_control:
            return
        if rol == "dispositivo":
            _aislamiento(sdk, pruebas, dispositivo)
            _insertar_sintetico(sdk, pruebas, "revisiones", {
                "id_revision": uuid4().hex, "id_evento": uuid4().hex, "usuario_revisor": cliente._usuario_id,
                "resultado_validacion": "confirmacion", "observaciones": "prueba-seguridad",
            })
            _mutaciones_sinteticas(sdk, pruebas, dispositivo, ("eventos", "capturas"))
            _storage_sintetico(sdk, pruebas, dispositivo, f"prueba-seguridad-{uuid4().hex}")
        else:
            pruebas.pendiente("insertar_revision_propia",
                             "Se necesita un evento sintético existente y autorización para conservar una revisión.")
            _insertar_sintetico(sdk, pruebas, "eventos", {
                "id_evento": uuid4().hex, "id_dispositivo": dispositivo, "id_fuente": "prueba-seguridad",
                "especie_predominante": "dog", "categoria": "principal", "duracion_observada_segundos": 1,
                "cantidad_observaciones": 2, "confianza_promedio": 0.8, "confianza_maxima": 0.8,
                "estado_revision": "revision_humana", "estado": "cerrado", "confirmado": True,
            })
            uuid = uuid4().hex
            _insertar_sintetico(sdk, pruebas, "capturas", {
                "id_captura": uuid, "id_dispositivo": dispositivo, "fecha_guardado": datetime.now(timezone.utc).isoformat(),
                "id_camara": "prueba-seguridad", "ruta_original": f"{dispositivo}/{uuid}/original.png",
                "presencia_humana_detectada": False,
            })
            _mutaciones_sinteticas(sdk, pruebas, dispositivo, tuple(_TABLAS))
            _storage_sintetico(sdk, pruebas, dispositivo, dispositivo)
    except Exception as error:
        tipo = _tipo_error(error)
        estado = "fallida" if tipo in ("autenticacion", "configuracion", "denegado") else "no_concluyente"
        pruebas.anotar(etapa, estado, tipo, _DESCRIPCIONES[tipo])
        pruebas.pendiente("pruebas_restantes", "Faltó completar un requisito del rol para continuar.")
    finally:
        if cliente is not None:
            try:
                cliente.cerrar_sesion()
            except Exception as error:
                tipo = _tipo_error(error)
                pruebas.anotar("cerrar_sesion", "no_concluyente", tipo, _DESCRIPCIONES[tipo])
            else:
                pruebas.anotar("cerrar_sesion", "aprobada", "cierre_completado", "La sesión y el cliente se cerraron.")


def _ejecutar(args: argparse.Namespace) -> dict[str, Any]:
    resultados: list[dict[str, Any]] = []
    interrumpido = False
    try:
        configuracion = cargar_configuracion(args.config, ruta_env=".env")
        if configuracion.entorno.get("SUPABASE_STORAGE_BUCKET") != _BUCKET:
            raise ErrorConfiguracion("El diagnóstico requiere el bucket del proyecto.")
        control: dict[str, str] = {}
        if args.rol == "anonimo":
            _evaluar_rol("dispositivo", configuracion, resultados, control, solo_control=True)
        roles = ("dispositivo", "revisor", "anonimo") if args.rol == "todos" else (args.rol,)
        for rol in roles:
            _evaluar_rol(rol, configuracion, resultados, control)
    except KeyboardInterrupt:
        interrumpido = True
    except Exception as error:
        tipo = _tipo_error(error)
        _Pruebas(args.rol, resultados).anotar("configuracion", "fallida", tipo, _DESCRIPCIONES[tipo])
    totales = dict(Counter(prueba["estado"] for prueba in resultados))
    estado = "aprobado"
    if interrumpido:
        estado = "interrumpido"
    elif totales.get("fallida"):
        estado = "hallazgos"
    elif totales.get("pendiente") or totales.get("no_concluyente"):
        estado = "incompleto"
    return {
        "estado": estado, "rol_solicitado": args.rol, "totales": totales, "pruebas": resultados,
        "recursos_sinteticos": [dato["recurso_sintetico"] for dato in resultados if "recurso_sintetico" in dato],
    }


def main(argv: list[str] | None = None) -> int:
    """Solicita una ejecución explícita y guarda únicamente resultados sanitizados."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config/config.yaml"), metavar="YAML")
    parser.add_argument("--rol", choices=("dispositivo", "revisor", "anonimo", "todos"), required=True)
    parser.add_argument("--ejecutar", action="store_true", required=True,
                        help="Autoriza cargar .env, hacer lecturas reales y probar escrituras sobre claves sintéticas.")
    parser.add_argument("--salida-json", type=Path, required=True, metavar="JSON",
                        help="Crea un informe nuevo dentro de runs/.")
    args = parser.parse_args(argv)
    try:
        destino = _validar_salida(args.salida_json)
    except (OSError, ValueError, RuntimeError):
        parser.error("Usa una ruta JSON nueva dentro de runs/.")
    informe = _ejecutar(args)
    for prueba in informe["pruebas"]:
        print(f"{prueba['rol']} | {prueba['prueba']} | {prueba['estado']} — {prueba['detalle']}")
    if informe["recursos_sinteticos"]:
        print("Revisa los recursos sintéticos confirmados o posibles que se indican en el informe.", file=sys.stderr)
    try:
        _guardar_informe(destino, informe)
    except KeyboardInterrupt:
        return 130
    except OSError:
        print("No se pudo escribir el informe JSON.", file=sys.stderr)
        for recurso in informe["recursos_sinteticos"]:
            print(f"Recurso sintético para revisar: {json.dumps(recurso)}", file=sys.stderr)
        return 1
    print(f"Resultado general: {informe['estado']}. Informe guardado en runs/.")
    return {"aprobado": 0, "hallazgos": 1, "incompleto": 3, "interrumpido": 130}[informe["estado"]]


if __name__ == "__main__":
    raise SystemExit(main())
