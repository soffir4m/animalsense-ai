"""Acceso a Supabase desde una sesión individual de revisión."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, TypeVar
from urllib.parse import urlsplit
from uuid import UUID

from httpx import Client, RequestError
from storage3.exceptions import StorageApiError
from supabase import AuthApiError, AuthRetryableError, ClientOptions, PostgrestAPIError, create_client
from supabase_auth.errors import AuthError, AuthSessionMissingError


_T = TypeVar("_T")
_BUCKET = "animal-captures"
_PAGINA = 100
_PNG = b"\x89PNG\r\n\x1a\n"
_EVENTOS = (
    "id_evento,id_dispositivo,id_fuente,tramo,especie_predominante,categoria,fecha_inicio,fecha_fin,"
    "fecha_registro,duracion_observada_segundos,cantidad_observaciones,confianza_promedio,"
    "confianza_maxima,estado_revision,motivo_cierre,coincidencia_presencia_humana,"
    "ultimo_bloqueo_captura,fecha_ultimo_bloqueo,id_captura"
)
_CAPTURAS = (
    "id_captura,id_dispositivo,fecha_observacion,fecha_guardado,numero_fotograma,tramo,id_camara,"
    "ancho,alto,ruta_original,ruta_anotada,presencia_humana_detectada"
)
_REVISIONES = "id_revision,id_evento,resultado_validacion,especie_corregida,observaciones,fecha_revision"
_VALIDACIONES_DATASET = (
    "id_validacion,id_captura,fecha_validacion,estado,ancho,alto,sha256_original,negativa,"
    "objetos,contexto_revisiones,privacidad_revisada,cobertura_completa"
)
_RESULTADOS = {"confirmacion", "correccion", "falso_positivo"}


class ErrorWeb(RuntimeError):
    """Mensaje apto para la interfaz y código para controlar la navegación."""

    def __init__(self, codigo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.codigo = codigo


def _operar(accion: Callable[[], _T], *, inicio: bool = False) -> _T:
    try:
        return accion()
    except (RequestError, AuthRetryableError):
        error = ErrorWeb("red", "Supabase no está disponible. Vuelve a intentarlo en unos instantes.")
    except AuthSessionMissingError:
        error = ErrorWeb("sesion", "Tu sesión expiró. Inicia sesión de nuevo.")
    except AuthApiError as original:
        if original.status == 429 or original.status >= 500:
            error = ErrorWeb("red", "La autenticación no está disponible. Inténtalo en unos instantes.")
        else:
            error = (ErrorWeb("credenciales", "El correo o la contraseña no son válidos.") if inicio
                     else ErrorWeb("sesion", "No se pudo verificar tu sesión. Inicia sesión de nuevo."))
    except AuthError:
        error = ErrorWeb("red", "No se pudo comprobar la sesión con Supabase. Vuelve a intentarlo.")
    except PostgrestAPIError as original:
        codigo = str(original.code)
        if codigo == "42501":
            error = ErrorWeb("permiso", "Tu cuenta no tiene permiso para esta operación.")
        elif codigo.startswith("PGRST30"):
            error = ErrorWeb("sesion", "Tu sesión expiró. Inicia sesión de nuevo.")
        elif codigo.startswith(("08", "PGRST0")):
            error = ErrorWeb("red", "Supabase no está disponible. Vuelve a intentarlo en unos instantes.")
        elif codigo in ("PGRST205", "42P01"):
            error = ErrorWeb("esquema", "La tabla solicitada todavía no está disponible en Supabase.")
        else:
            error = ErrorWeb("datos", "Supabase no pudo completar la operación. Actualiza los datos e inténtalo de nuevo.")
    except StorageApiError as original:
        error = (ErrorWeb("sesion", "Tu sesión expiró. Inicia sesión de nuevo.") if str(original.status) == "401"
                 else ErrorWeb("evidencia", "No se pudo obtener la imagen privada. Puede faltar el archivo o el permiso."))
    except (ValueError, TypeError):
        error = ErrorWeb("datos", "El servidor devolvió una respuesta inesperada.")
    raise error from None


@dataclass(frozen=True)
class Ajustes:
    url: str = field(repr=False)
    clave_publicable: str = field(repr=False)

    @classmethod
    def desde_entorno(cls, entorno: Mapping[str, str]) -> Ajustes:
        """Valida únicamente la URL y la clave pública. Las credenciales llegan del formulario."""
        url = entorno.get("SUPABASE_URL", "").strip()
        clave = entorno.get("SUPABASE_PUBLISHABLE_KEY", "").strip()
        try:
            partes = urlsplit(url)
            valida = (partes.scheme == "https" and partes.hostname and partes.port != 0
                      and partes.username is None and partes.password is None and not partes.query
                      and not partes.fragment and partes.path in ("", "/") and not any(c.isspace() for c in url))
        except ValueError:
            valida = False
        if not valida or not re.fullmatch(r"sb_publishable_[A-Za-z0-9_-]+", clave):
            raise ErrorWeb("config", "Configura SUPABASE_URL y SUPABASE_PUBLISHABLE_KEY en el entorno del proceso.")
        return cls(url, clave)


def _uuid(valor: Any) -> str:
    try:
        return str(UUID(str(valor)))
    except (ValueError, TypeError):
        raise ErrorWeb("datos", "El recurso tiene un identificador inválido.") from None


def _filas(consulta: Any) -> list[dict[str, Any]]:
    datos = _operar(lambda: consulta.execute().data)
    if not isinstance(datos, list) or not all(isinstance(fila, dict) for fila in datos):
        raise ErrorWeb("datos", "El servidor devolvió datos con un formato inesperado.")
    return datos


def _paginar(consulta: Callable[[], Any]) -> list[dict[str, Any]]:
    """Obtiene todas las filas visibles con peticiones acotadas y orden estable."""
    filas: list[dict[str, Any]] = []
    while True:
        lote = _filas(consulta().range(len(filas), len(filas) + _PAGINA - 1))
        filas.extend(lote)
        if len(lote) < _PAGINA:
            return filas


def datos_revision(resultado: str, especie: str, observaciones: str) -> dict[str, str | None]:
    """Valida las decisiones humanas antes de preparar una inserción."""
    if resultado not in _RESULTADOS:
        raise ErrorWeb("validacion", "Selecciona una decisión.")
    especie, observaciones = especie.strip(), observaciones.strip()
    if resultado == "correccion":
        if not especie or len(especie) > 80 or not any(c.isalpha() for c in especie):
            raise ErrorWeb("validacion", "Indica la especie correcta con un nombre de hasta 80 caracteres.")
        if especie.casefold() in ("person", "persona", "human", "humano", "humana", "homo sapiens"):
            raise ErrorWeb("validacion", "Si el evento se debe a una persona, regístralo como falso positivo.")
    if len(observaciones) > 500:
        raise ErrorWeb("validacion", "Las observaciones admiten hasta 500 caracteres.")
    return {"resultado_validacion": resultado, "especie_corregida": especie if resultado == "correccion" else None,
            "observaciones": observaciones or None}


class RepositorioRevisor:
    """Cliente en memoria de una sesión de Streamlit, con permisos RLS."""

    def __init__(self, ajustes: Ajustes, *, transporte: Client | None = None) -> None:
        self._http = transporte if transporte is not None else Client(timeout=10, follow_redirects=False)
        try:
            self._sdk = create_client(ajustes.url, ajustes.clave_publicable, ClientOptions(
                persist_session=False, auto_refresh_token=False, httpx_client=self._http,
            ))
        except Exception:
            self._http.close()
            raise ErrorWeb("config", "No se pudo iniciar la conexión configurada.") from None
        self._id: str | None = None
        self._autorizado = False

    def iniciar(self, correo: str, clave: str) -> None:
        if not correo.strip() or not clave:
            raise ErrorWeb("credenciales", "Completa tu correo y contraseña.")
        _operar(lambda: self._sdk.auth.sign_in_with_password({"email": correo.strip(), "password": clave}), inicio=True)
        self.verificar()

    def verificar(self) -> None:
        """Comprueba Auth y una prueba de visibilidad exclusiva del revisor."""
        self._autorizado = False
        sesion = _operar(self._sdk.auth.get_session)
        if sesion is None:
            raise ErrorWeb("sesion", "Tu sesión expiró. Inicia sesión de nuevo.")
        respuesta = _operar(lambda: self._sdk.auth.get_user(sesion.access_token))
        usuario = respuesta.user if respuesta else None
        if usuario is None or usuario.is_anonymous:
            raise ErrorWeb("sesion", "Inicia sesión con tu cuenta de revisión.")
        identificador = _uuid(usuario.id)
        if self._id is not None and self._id != identificador:
            raise ErrorWeb("sesion", "Cambió la identidad de tu sesión. Inicia sesión de nuevo.")

        # Una cuenta de dispositivo solo ve filas asociadas a su propio UUID.
        # El registro privado de revisores no está expuesto en la Data API.
        ajenos = _filas(self._sdk.table("dispositivos").select("id_dispositivo")
                       .or_(f"usuario_autorizado.is.null,usuario_autorizado.neq.{identificador}").limit(1))
        if not ajenos and not _filas(self._sdk.table("revisiones").select("id_revision").limit(1)):
            raise ErrorWeb("permiso", "No se pudo comprobar una autorización de revisor para esta cuenta.")
        self._id, self._autorizado = identificador, True

    def _exigir_revision(self) -> str:
        if self._id is None or not self._autorizado:
            raise ErrorWeb("permiso", "Inicia sesión con una cuenta de revisión autorizada.")
        return self._id

    def cerrar(self) -> None:
        self._id, self._autorizado = None, False
        try:
            _operar(lambda: self._sdk.auth.sign_out({"scope": "local"}))
        except ErrorWeb:
            pass
        finally:
            self._http.close()

    def consultar(self) -> dict[str, list[dict[str, Any]]]:
        """Devuelve metadatos visibles. Las imágenes se solicitan por separado."""
        self._exigir_revision()
        return {
            "dispositivos": _paginar(lambda: self._sdk.table("dispositivos").select("id_dispositivo,nombre").order("id_dispositivo")),
            "eventos": _paginar(lambda: self._sdk.table("eventos").select(_EVENTOS).order("fecha_inicio", desc=True, nullsfirst=False)
                               .order("fecha_registro", desc=True).order("id_evento")),
            "capturas": _paginar(lambda: self._sdk.table("capturas").select(_CAPTURAS).order("fecha_guardado", desc=True).order("id_captura")),
            "revisiones": _paginar(lambda: self._sdk.table("revisiones").select(_REVISIONES).order("fecha_revision", desc=True)
                                  .order("id_revision", desc=True)),
        }

    def imagen(self, captura: Mapping[str, Any], variante: str) -> bytes:
        """Descarga solo la ruta PNG prevista para esa captura con el token de sesión."""
        self._exigir_revision()
        if variante not in ("original", "anotada") or captura.get("presencia_humana_detectada") is not False:
            raise ErrorWeb("evidencia", "Esta evidencia no está disponible para visualización.")
        dispositivo = captura.get("id_dispositivo")
        if not isinstance(dispositivo, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", dispositivo):
            raise ErrorWeb("evidencia", "La evidencia no está asociada a un dispositivo válido.")
        ruta = f"{dispositivo}/{UUID(_uuid(captura.get('id_captura'))).hex}/{variante}.png"
        if captura.get(f"ruta_{variante}") != ruta:
            raise ErrorWeb("evidencia", "La captura no tiene una imagen válida para esta vista.")
        contenido = _operar(lambda: self._sdk.storage.from_(_BUCKET).download(ruta))
        if not isinstance(contenido, bytes) or len(contenido) > 5_000_000 or not contenido.startswith(_PNG):
            raise ErrorWeb("evidencia", "El archivo recibido no es una evidencia PNG válida.")
        return contenido

    def validaciones_dataset(self) -> list[dict[str, Any]]:
        """Lee versiones de anotaciones usando únicamente la sesión revisora."""
        self._exigir_revision()
        return _paginar(lambda: self._sdk.table("validaciones_dataset").select(_VALIDACIONES_DATASET)
                        .order("fecha_validacion", desc=True).order("id_validacion", desc=True))

    def guardar_validacion_dataset(self, captura: str, identificador: str, datos: Mapping[str, Any]) -> None:
        """Inserta una versión de la captura y confirma el UUID antes de devolver éxito."""
        usuario = self._exigir_revision()
        campos = ("estado", "ancho", "alto", "sha256_original", "negativa", "objetos", "contexto_revisiones",
                  "privacidad_revisada", "cobertura_completa")
        fila = {"id_validacion": _uuid(identificador), "id_captura": _uuid(captura), "usuario_validador": usuario,
                **{campo: datos[campo] for campo in campos}}
        tabla = "validaciones_dataset"

        def confirmar() -> bool:
            registros = _filas(self._sdk.table(tabla).select(",".join(fila)).eq("id_validacion", fila["id_validacion"]).limit(1))
            if registros and any(registros[0].get(c) != v for c, v in fila.items()):
                raise ErrorWeb("conflicto", "El identificador de la validación ya corresponde a otros datos.")
            return bool(registros)

        if confirmar():
            return
        try:
            self._sdk.table(tabla).insert(fila, returning="minimal").execute()
        except (PostgrestAPIError, RequestError) as original:
            codigo = str(original.code) if isinstance(original, PostgrestAPIError) else ""
            if codigo.startswith("PGRST30"):
                raise ErrorWeb("sesion", "Tu sesión expiró. Inicia sesión de nuevo.") from None
            if codigo == "42501":
                raise ErrorWeb("rechazo", "Supabase rechazó la validación. Actualiza la ficha y comprueba el acceso y las revisiones vigentes.") from None
            if codigo in ("23502", "23503", "23514"):
                raise ErrorWeb("rechazo", "Los datos de la validación ya no coinciden con la captura. Actualiza la ficha.") from None
            if confirmar():
                return
            raise ErrorWeb("incierto", "No se pudo confirmar la validación. Reintenta para conservar su identificador.") from None
        if not confirmar():
            raise ErrorWeb("incierto", "No se pudo confirmar la validación. Reintenta para conservar su identificador.")

    def guardar_revision(self, evento: str, identificador: str, datos: Mapping[str, str | None]) -> None:
        """Reutiliza el UUID del borrador y confirma la fila mediante una lectura."""
        usuario = self._exigir_revision()
        valores = datos_revision(datos.get("resultado_validacion") or "", datos.get("especie_corregida") or "",
                                  datos.get("observaciones") or "")
        fila = {"id_revision": _uuid(identificador), "id_evento": _uuid(evento), "usuario_revisor": usuario, **valores}
        columnas = ",".join(fila)

        def confirmar() -> bool:
            r = _filas(self._sdk.table("revisiones").select(columnas).eq("id_revision", fila["id_revision"]).limit(1))
            if r and any(r[0].get(campo) != valor for campo, valor in fila.items()):
                raise ErrorWeb("conflicto", "El identificador de revisión ya tiene otros datos. Consulta el historial.")
            return bool(r)

        if confirmar():
            return
        try:
            self._sdk.table("revisiones").insert(fila, returning="minimal").execute()
        except (PostgrestAPIError, RequestError) as original:
            codigo = str(original.code) if isinstance(original, PostgrestAPIError) else ""
            if codigo == "42501":
                raise ErrorWeb("permiso", "Tu cuenta no puede registrar esta revisión.") from None
            if codigo.startswith("PGRST30"):
                raise ErrorWeb("sesion", "Tu sesión expiró. Inicia sesión de nuevo.") from None
            if codigo.startswith("22") or codigo in ("23502", "23503", "23514"):
                raise ErrorWeb("rechazo", "Supabase rechazó la revisión. Actualiza los datos antes de volver a intentarlo.") from None
            if confirmar():
                return
            raise ErrorWeb("incierto", "No se confirmó la revisión. Reintenta con la misma decisión.") from None
        if not confirmar():
            raise ErrorWeb("incierto", "No se confirmó la revisión. Reintenta con la misma decisión.")
