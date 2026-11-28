"""Carga y validación centralizada de la configuración de AnimalSense AI."""

import math
import os
from ast import literal_eval
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

import yaml
from dotenv import dotenv_values


RAIZ_PROYECTO = Path(__file__).resolve().parents[1]
_SUPABASE_REQUERIDAS = (
    "SUPABASE_URL",
    "SUPABASE_PUBLISHABLE_KEY",
    "SUPABASE_STORAGE_BUCKET",
    "SUPABASE_DEVICE_EMAIL",
    "SUPABASE_DEVICE_PASSWORD",
)
_VARIABLES_ENTORNO = (*_SUPABASE_REQUERIDAS, "CAMERA_RTSP_URL", "CAMERA_ID", "DEVICE_ID")


class ErrorConfiguracion(ValueError):
    """Indica que falta una configuración o que su valor no es válido."""


@dataclass(frozen=True)
class Configuracion:
    """Expone las secciones validadas y mantiene el entorno fuera de repr()."""

    secciones: Mapping[str, Any] = field(repr=False)
    entorno: Mapping[str, str] = field(repr=False)


def _texto(valor: Any) -> bool:
    return isinstance(valor, str) and bool(valor.strip())


def _numero(valor: Any) -> bool:
    return type(valor) is int or (type(valor) is float and math.isfinite(valor))


def _lista_especies(valor: Any) -> bool:
    return (
        isinstance(valor, list)
        and bool(valor)
        and all(_texto(etiqueta) for etiqueta in valor)
        and len({etiqueta.strip().casefold() for etiqueta in valor}) == len(valor)
    )


def _validar_mapa(
    datos: Any, reglas: Mapping[str, Callable[[Any], bool]], prefijo: str
) -> None:
    """Valida claves y valores sin incluir datos de entrada en los errores."""
    if not isinstance(datos, dict):
        raise ErrorConfiguracion(f"{prefijo} debe ser un mapa YAML.")
    for campo, validar in reglas.items():
        if campo not in datos:
            raise ErrorConfiguracion(f"Falta el parámetro {prefijo}.{campo}.")
        if not validar(datos[campo]):
            raise ErrorConfiguracion(f"Valor inválido para {prefijo}.{campo}.")
    if datos.keys() - reglas.keys():
        raise ErrorConfiguracion(f"{prefijo} contiene claves no admitidas.")


def _validar_yaml(secciones: Any) -> None:
    """Valida la estructura y los tipos de las ocho secciones."""
    # Los YAML anteriores conservan el comportamiento de solo reportar animales.
    if isinstance(secciones, dict) and isinstance(secciones.get("modelo"), dict):
        secciones["modelo"].setdefault("detectar_personas", False)
    booleano = lambda valor: type(valor) is bool
    entero_positivo = lambda valor: type(valor) is int and valor > 0
    entero_no_negativo = lambda valor: type(valor) is int and valor >= 0
    positivo = lambda valor: _numero(valor) and valor > 0
    no_negativo = lambda valor: _numero(valor) and valor >= 0
    confianza = lambda valor: _numero(valor) and 0 <= valor <= 1
    reglas = {
        "proyecto": {"nombre": _texto, "zona_horaria": _texto},
        "modelo": {
            "nombre": _texto,
            "ruta_pesos": _texto,
            "dispositivo": _texto,
            "tamano_inferencia": entero_positivo,
            "confianza_minima": confianza,
            "confianza_aceptacion_automatica": confianza,
            "detectar_personas": booleano,
        },
        "especies": {
            "principales": _lista_especies,
            "registrar_otras_especies_reconocidas": booleano,
            "revisar_baja_confianza": booleano,
        },
        "camara": {
            "tipo_fuente": lambda valor: valor in ("imagen", "video", "webcam", "rtsp"),
            "ruta_local": lambda valor: isinstance(valor, str),
            "indice_webcam": entero_no_negativo,
            "fps_procesamiento": positivo,
            "resolucion": lambda valor: isinstance(valor, dict),
            "espera_reconexion_segundos": positivo,
            "deteccion_movimiento": lambda valor: isinstance(valor, dict),
        },
        "capturas": {
            "ruta_local": _texto,
            "guardar_originales": booleano,
            "guardar_anotadas": booleano,
            "guardar_recortes": booleano,
        },
        "eventos": {
            "seguimiento_temporal": booleano,
            "tolerancia_ausencia_segundos": no_negativo,
            "evitar_registros_repetidos": booleano,
            "admitir_animales_simultaneos": booleano,
        },
        "almacenamiento": {
            "sincronizar_con_supabase": booleano,
            "ruta_pendientes": _texto,
            "reintentos_maximos": entero_no_negativo,
            "intervalo_reintentos_segundos": positivo,
        },
        "logging": {
            "nivel": lambda valor: valor in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
            "registrar_errores": booleano,
            "registrar_eventos_relevantes": booleano,
            "ocultar_credenciales": booleano,
        },
    }
    _validar_mapa(secciones, dict.fromkeys(reglas, lambda valor: isinstance(valor, dict)), "Configuración")
    for nombre, campos in reglas.items():
        _validar_mapa(secciones[nombre], campos, nombre)
    camara = secciones["camara"]
    _validar_mapa(
        camara["resolucion"], {"ancho": entero_positivo, "alto": entero_positivo},
        "camara.resolucion",
    )
    _validar_mapa(
        camara["deteccion_movimiento"], {"habilitada": booleano}, "camara.deteccion_movimiento"
    )
    modelo = secciones["modelo"]
    if modelo["confianza_minima"] > modelo["confianza_aceptacion_automatica"]:
        raise ErrorConfiguracion(
            "modelo.confianza_minima debe ser menor o igual al umbral de aceptación automática."
        )


def _resolver_ruta(ruta: str | Path) -> Path:
    """Resuelve una ruta relativa a la raíz del repositorio."""
    return (RAIZ_PROYECTO / ruta).resolve()


def _ruta_validada(valor: str, campo: str, *, entrada: bool) -> Path:
    try:
        ruta = _resolver_ruta(valor)
        valida = ruta.is_file() if entrada else not ruta.exists() or ruta.is_dir()
    except (OSError, ValueError, RuntimeError):
        raise ErrorConfiguracion(f"No se pudo resolver la ruta de {campo}.") from None
    if not valida:
        esperado = "un archivo existente" if entrada else "una carpeta"
        raise ErrorConfiguracion(f"{campo} debe señalar {esperado}.")
    return ruta


def _validar_metadatos_ncnn(ruta: Path, tamano_inferencia: int) -> None:
    """Comprueba el tamaño y la tarea del exportado cuando están declarados."""
    archivo = ruta / "metadata.yaml"
    try:
        with archivo.open(encoding="utf-8") as entrada:
            metadatos = yaml.safe_load(entrada)
    except FileNotFoundError:
        return  # El backend admite modelos sin este archivo auxiliar.
    except (OSError, UnicodeError, yaml.YAMLError):
        raise ErrorConfiguracion("No se pudo leer metadata.yaml del modelo NCNN.") from None
    if metadatos is None:
        return
    if not isinstance(metadatos, dict):
        raise ErrorConfiguracion("metadata.yaml del modelo NCNN debe ser un mapa YAML.")
    if "task" in metadatos and metadatos["task"] != "detect":
        raise ErrorConfiguracion("El modelo NCNN debe haberse exportado para detección (task: detect).")
    if "imgsz" not in metadatos:
        return

    tamano = metadatos["imgsz"]
    if isinstance(tamano, str):
        try:
            tamano = literal_eval(tamano)
        except (ValueError, SyntaxError):
            raise ErrorConfiguracion("imgsz no es válido en metadata.yaml del modelo NCNN.") from None
    if type(tamano) is int:
        tamano = (tamano,)
    if (
        not isinstance(tamano, (tuple, list))
        or len(tamano) not in (1, 2)
        or any(type(dimension) is not int or dimension <= 0 for dimension in tamano)
    ):
        raise ErrorConfiguracion("imgsz del modelo NCNN debe indicar una o dos dimensiones enteras positivas.")
    alto, ancho = tamano[0], tamano[-1]
    if (alto, ancho) != (tamano_inferencia, tamano_inferencia):
        raise ErrorConfiguracion(
            f"modelo.tamano_inferencia ({tamano_inferencia}) no coincide con el tamaño "
            f"exportado en NCNN ({alto} × {ancho}); la configuración admite un tamaño cuadrado."
        )


def _ruta_modelo_validada(valor: str, tamano_inferencia: int) -> Path:
    """Resuelve pesos PyTorch o un directorio NCNN reconocido por Ultralytics."""
    try:
        ruta = _resolver_ruta(valor)
        if not ruta.exists():
            raise ErrorConfiguracion("modelo.ruta_pesos no existe.")
        if ruta.is_file() and ruta.suffix == ".pt":
            return ruta
        if ruta.is_dir() and ruta.name.lower().endswith("_ncnn_model"):
            # El backend abre el primer .param y usa su mismo nombre para el .bin.
            parametros = next(ruta.glob("*.param"), None)
            if parametros is None or not parametros.is_file():
                raise ErrorConfiguracion("Modelo NCNN incompleto: falta el archivo .param.")
            if not parametros.with_suffix(".bin").is_file():
                raise ErrorConfiguracion("Modelo NCNN incompleto: falta el .bin correspondiente al .param.")
        else:
            raise ErrorConfiguracion(
                "Formato no admitido en modelo.ruta_pesos: usa un archivo .pt o un directorio *_ncnn_model."
            )
    except ErrorConfiguracion:
        raise
    except (OSError, ValueError, RuntimeError):
        raise ErrorConfiguracion("No se pudo comprobar la ruta de modelo.ruta_pesos.") from None
    _validar_metadatos_ncnn(ruta, tamano_inferencia)
    return ruta


def _validar_url(entorno: Mapping[str, str], variable: str, esquemas: tuple[str, ...]) -> None:
    try:
        valor = entorno[variable]
        url = urlsplit(valor)
        puerto = url.port
        if (
            url.scheme in esquemas
            and url.hostname
            and puerto != 0
            and not any(caracter.isspace() for caracter in valor)
        ):
            return
    except ValueError:
        pass
    raise ErrorConfiguracion(f"{variable} debe contener una URL válida ({', '.join(esquemas)}).")


def _cargar_entorno(
    ruta_env: str | Path | None, variables_sistema: Mapping[str, str]
) -> dict[str, str]:
    """Combina dotenv y el entorno del proceso sin modificar os.environ."""
    archivo = {}
    if ruta_env is not None:
        try:
            ruta = _resolver_ruta(ruta_env)
            if ruta.exists():
                archivo = dotenv_values(ruta, interpolate=False)
        except (OSError, ValueError, RuntimeError):
            raise ErrorConfiguracion("No se pudo leer el archivo de variables de entorno.") from None
    return {
        nombre: variables_sistema[nombre] if nombre in variables_sistema else archivo.get(nombre) or ""
        for nombre in _VARIABLES_ENTORNO
    }


def cargar_configuracion(
    ruta_yaml: str | Path = "config/config.yaml",
    *,
    ruta_env: str | Path | None = ".env",
    variables_sistema: Mapping[str, str] | None = None,
) -> Configuracion:
    """Carga YAML y entorno bajo demanda. Usa ruta_env=None para omitir dotenv.

    Las variables del proceso tienen prioridad. En pruebas se pueden sustituir
    por un mapa aislado mediante variables_sistema.
    """
    ruta = _ruta_validada(str(ruta_yaml), "archivo YAML de configuración", entrada=True)
    try:
        with ruta.open(encoding="utf-8") as archivo:
            secciones = yaml.safe_load(archivo)
    except (OSError, UnicodeError):
        raise ErrorConfiguracion("No se pudo leer el archivo YAML de configuración.") from None
    except yaml.YAMLError:
        raise ErrorConfiguracion("El archivo de configuración tiene sintaxis YAML inválida.") from None
    _validar_yaml(secciones)

    modelo = secciones["modelo"]
    modelo["ruta_pesos"] = _ruta_modelo_validada(modelo["ruta_pesos"], modelo["tamano_inferencia"])
    camara = secciones["camara"]
    if camara["tipo_fuente"] in ("imagen", "video"):
        camara["ruta_local"] = _ruta_validada(camara["ruta_local"], "camara.ruta_local", entrada=True)
    else:
        camara["ruta_local"] = None
    almacenamiento = secciones["almacenamiento"]
    for seccion, clave in (("capturas", "ruta_local"), ("almacenamiento", "ruta_pendientes")):
        secciones[seccion][clave] = _ruta_validada(
            secciones[seccion][clave], f"{seccion}.{clave}", entrada=False
        )

    entorno = _cargar_entorno(ruta_env, os.environ if variables_sistema is None else variables_sistema)
    requeridas = []
    if almacenamiento["sincronizar_con_supabase"]:
        requeridas.extend(_SUPABASE_REQUERIDAS)
    if camara["tipo_fuente"] == "rtsp":
        requeridas.append("CAMERA_RTSP_URL")
    faltantes = [variable for variable in requeridas if not entorno[variable].strip()]
    if faltantes:
        raise ErrorConfiguracion(f"Faltan variables de entorno requeridas: {', '.join(faltantes)}.")
    if almacenamiento["sincronizar_con_supabase"]:
        _validar_url(entorno, "SUPABASE_URL", ("https",))
    if camara["tipo_fuente"] == "rtsp":
        _validar_url(entorno, "CAMERA_RTSP_URL", ("rtsp", "rtsps"))
    return Configuracion(secciones, entorno)
