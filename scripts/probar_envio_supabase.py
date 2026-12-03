"""Valida informes de integración y envía sus registros a Supabase bajo autorización."""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from scripts.probar_supabase import _guardar_informe, _validar_salida
from src.config import ErrorConfiguracion, cargar_configuracion
from src.supabase_cliente import (
    CapturaPreparada,
    ClienteSupabase,
    ErrorEnvio,
    ErrorSupabase,
    EventoPreparado,
    _objeto,
    _objeto_json,
)


def _leer_registros(ruta: Path) -> tuple[list[Any], list[Any]]:
    try:
        ruta = ruta.resolve(strict=True)
        if ruta.suffix.lower() != ".json" or not ruta.is_file():
            raise ErrorEnvio("informe_invalido", "Se requiere un archivo JSON de integración.")
        informe = _objeto_json(ruta.read_bytes())
    except OSError:
        raise ErrorEnvio("informe_no_legible", "No se pudo leer el informe de integración.") from None
    eventos = _objeto(informe.get("eventos"), "eventos")
    cierre = _objeto(informe.get("cierre"), "cierre")
    if (
        informe.get("metricas_parciales") is not False or informe.get("cierre_forzado") is not False
        or cierre.get("completo") is not True or eventos.get("estado_informe") != "completo"
    ):
        raise ErrorEnvio("informe_parcial", "Solo se admiten informes completos con cierre confirmado.")
    registros = _objeto(eventos.get("registros"), "registros")
    resumen = _objeto(eventos.get("resumen"), "resumen")
    cerrados, capturas = registros.get("cerrados"), registros.get("capturas")
    if not isinstance(cerrados, list) or not isinstance(capturas, list):
        raise ErrorEnvio("informe_invalido", "El informe debe incluir las listas de eventos cerrados y capturas.")
    resumen_capturas = _objeto(resumen.get("capturas"), "resumen de capturas")
    totales = (resumen.get("confirmados"), resumen.get("cerrados"), resumen_capturas.get("guardadas"))
    if any(type(total) is not int for total in totales) or totales != (len(cerrados), len(cerrados), len(capturas)):
        raise ErrorEnvio("informe_incompleto", "Los totales del informe no coinciden con sus registros.")
    return cerrados, capturas


def _error(error: ErrorSupabase, etapa: str, **identidad: Any) -> dict[str, Any]:
    resultado = {
        **identidad, "estado": ClienteSupabase.clasificar_error(error), "etapa": etapa,
        "codigo": error.codigo, "mensaje": str(error),
    }
    if isinstance(error, ErrorEnvio) and error.campos_incompatibles:
        resultado["campos_incompatibles"] = list(error.campos_incompatibles)
    return resultado


def _preparar_lote(
    ruta: Path, directorio: Path, id_dispositivo: str, informe: dict[str, Any],
) -> tuple[list[EventoPreparado], dict[str, CapturaPreparada]]:
    originales, evidencias = _leer_registros(ruta)
    informe["entrada"] = {"eventos": len(originales), "capturas": len(evidencias)}
    errores = informe["resultados"]
    capturas: dict[str, CapturaPreparada] = {}
    for indice, evidencia in enumerate(evidencias, 1):
        try:
            captura = ClienteSupabase.preparar_captura(evidencia, directorio, id_dispositivo)
            uuid = captura.fila["id_captura"]
            if uuid in capturas:
                raise ErrorEnvio("uuid_repetido", "El informe contiene una captura repetida.")
            capturas[uuid] = captura
        except ErrorEnvio as error:
            errores.append(_error(error, "validacion_captura", indice=indice))

    eventos = []
    identificadores: set[str] = set()
    referidas: set[str] = set()
    for indice, original in enumerate(originales, 1):
        try:
            evento = ClienteSupabase.preparar_evento(original, id_dispositivo)
            uuid = evento.fila["id_evento"]
            captura_id = evento.fila["id_captura"]
            if uuid in identificadores:
                raise ErrorEnvio("uuid_repetido", "El informe contiene un evento repetido.")
            identificadores.add(uuid)
            ClienteSupabase.validar_vinculo(evento, capturas.get(captura_id))
            eventos.append(evento)
            if captura_id is not None:
                referidas.add(captura_id)
        except ErrorEnvio as error:
            errores.append(_error(error, "validacion_evento", indice=indice))

    for uuid in capturas.keys() - referidas:
        error = ErrorEnvio("captura_sin_evento", "La captura no está asociada a un evento válido del informe.")
        errores.append(_error(error, "validacion_captura", id_captura=uuid))
    informe["validados"] = {"eventos": len(eventos), "capturas": len(referidas)}
    return eventos, capturas


def _enviar(
    cliente: ClienteSupabase, eventos: list[EventoPreparado], capturas: dict[str, CapturaPreparada],
    autorizar_evidencias: bool, resultados: list[dict[str, Any]],
) -> None:
    fallos_captura: dict[str, ErrorSupabase] = {}
    for uuid, captura in capturas.items():
        try:
            estado = cliente.enviar_captura(captura, autorizar_evidencias=autorizar_evidencias)
            resultados.append({"id_captura": uuid, "etapa": "captura", "estado": "exito", "resultado": estado})
        except ErrorSupabase as error:
            fallos_captura[uuid] = error
            resultados.append(_error(error, "captura", id_captura=uuid))

    for evento in eventos:
        identidad = {"id_evento": evento.fila["id_evento"], "id_captura": evento.fila["id_captura"]}
        uuid_captura = identidad["id_captura"]
        if uuid_captura in fallos_captura:
            error = fallos_captura[uuid_captura]
            resultados.append({
                **identidad, "etapa": "evento", "estado": ClienteSupabase.clasificar_error(error),
                "codigo": "captura_no_confirmada", "mensaje": "El evento conserva una captura pendiente de confirmar.",
            })
            continue
        try:
            estado = cliente.enviar_evento(
                evento, capturas.get(uuid_captura), autorizar_evidencias=autorizar_evidencias,
            )
            resultados.append({**identidad, "etapa": "evento", "estado": "exito", "resultado": estado["evento"]})
        except ErrorSupabase as error:
            resultados.append(_error(error, "evento", **identidad))


def _ejecutar(args: argparse.Namespace) -> dict[str, Any]:
    informe: dict[str, Any] = {
        "modo": "envio" if args.enviar else "simulacion",
        "estado": "correcto", "resultados": [],
    }
    resultados = informe["resultados"]
    cliente: ClienteSupabase | None = None
    etapa = "configuracion"
    try:
        configuracion = cargar_configuracion(args.config, ruta_env=".env" if args.enviar else None)
        id_dispositivo = configuracion.entorno.get("DEVICE_ID", "")
        if not id_dispositivo:
            raise ErrorEnvio("dispositivo_faltante", "Define DEVICE_ID en el entorno del proceso para la simulación o el envío.")
        etapa = "validacion"
        directorio = args.directorio_capturas or configuracion.secciones["capturas"]["ruta_local"]
        eventos, capturas = _preparar_lote(args.informe_eventos, directorio, id_dispositivo, informe)
        if resultados:
            informe["estado"] = "error"
        else:
            informe["previstos"] = {"eventos": len(eventos), "capturas": len(capturas)}
            if args.enviar and eventos:
                if capturas and not args.incluir_evidencias:
                    raise ErrorEnvio("evidencias_no_autorizadas", "El lote tiene evidencias. Revisa las imágenes antes de autorizar --incluir-evidencias.")
                etapa = "conexion"
                cliente = ClienteSupabase(configuracion, diagnostico=True)
                cliente.iniciar_sesion()
                cliente.verificar_sesion()
                cliente.consultar_dispositivo()
                etapa = "envio"
                _enviar(cliente, eventos, capturas, args.incluir_evidencias, resultados)
                if any(registro["estado"] != "exito" for registro in resultados):
                    informe["estado"] = "error"
    except ErrorConfiguracion:
        informe["estado"] = "error"
        error = ErrorEnvio("perfil_invalido", "Revisa el perfil, sus rutas y las variables de configuración.")
        resultados.append(_error(error, etapa))
    except ErrorSupabase as error:
        informe["estado"] = "error"
        resultados.append(_error(error, etapa))
    except KeyboardInterrupt:
        informe["estado"] = "interrumpido"
    except Exception:
        informe["estado"] = "error"
        error = ErrorEnvio("operacion_no_confirmada", "Ocurrió un error inesperado en el envío.", "fallo_recuperable")
        resultados.append(_error(error, etapa))
    finally:
        if cliente is not None:
            try:
                cliente.cerrar_sesion()
            except ErrorSupabase as error:
                resultados.append(_error(error, "cierre"))
                if informe["estado"] == "correcto":
                    informe["estado"] = "error"
            except KeyboardInterrupt:
                informe["estado"] = "interrumpido"
    informe["totales_resultados"] = dict(Counter(registro["estado"] for registro in resultados))
    return informe


def main(argv: list[str] | None = None) -> int:
    """Ejecuta la simulación o el envío explícito y presenta resultados sanitizados."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config/config.yaml"), metavar="YAML")
    parser.add_argument("--informe-eventos", type=Path, required=True, metavar="JSON")
    parser.add_argument("--directorio-capturas", type=Path, metavar="CARPETA",
                        help="Raíz de las capturas exportadas. Por defecto se usa la del perfil.")
    modos = parser.add_mutually_exclusive_group(required=True)
    modos.add_argument("--simular", action="store_true", help="Valida localmente usando DEVICE_ID del entorno.")
    modos.add_argument("--enviar", action="store_true", help="Autoriza el envío y la lectura de .env en esta ejecución.")
    parser.add_argument("--incluir-evidencias", action="store_true",
                        help="Autoriza el envío visual de las capturas ya revisadas.")
    parser.add_argument("--salida-json", type=Path, metavar="JSON", help="Guarda un informe nuevo dentro de runs/.")
    args = parser.parse_args(argv)
    if args.incluir_evidencias and not args.enviar:
        parser.error("--incluir-evidencias requiere --enviar.")
    try:
        destino = _validar_salida(args.salida_json) if args.salida_json is not None else None
    except ValueError as error:
        parser.error(str(error))
    except (OSError, RuntimeError):
        parser.error("No se pudo validar la salida en runs/.")

    try:
        informe = _ejecutar(args)
        print(f"Resultado de {informe['modo']}: {informe['estado']}")
        if "previstos" in informe:
            previstos = informe["previstos"]
            print(f"Lote validado: {previstos['eventos']} eventos y {previstos['capturas']} capturas.")
        for registro in informe["resultados"]:
            if registro["estado"] != "exito":
                print(f"  {registro['etapa']} ({registro['codigo']}): {registro['mensaje']}")
        if informe["totales_resultados"]:
            print(f"Resultados por estado: {informe['totales_resultados']}")
        if destino is not None:
            _guardar_informe(destino, informe)
            print("Informe JSON guardado en runs/.")
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError):
        print("No se pudo guardar el informe de resultados.", file=sys.stderr)
        return 1
    if informe["estado"] == "interrumpido":
        return 130
    return 0 if informe["estado"] == "correcto" else 1


if __name__ == "__main__":
    raise SystemExit(main())
