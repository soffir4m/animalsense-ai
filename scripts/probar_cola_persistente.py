"""Diagnostica SQLite y los reintentos con un Supabase simulado en memoria."""

from __future__ import annotations

import argparse
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from typing import Any
from uuid import uuid4

from scripts.probar_envio_supabase import _leer_registros
from scripts.probar_supabase import _guardar_informe, _validar_salida
from src.cola_persistente import ColaPersistente, ErrorCola
from src.config import RAIZ_PROYECTO, ErrorConfiguracion, cargar_configuracion
from src.sincronizacion import ResultadoLote, Sincronizador
from src.supabase_cliente import CapturaPreparada, ClienteSupabase, ErrorEnvio, ErrorSupabase, EventoPreparado


class _InterrupcionSimulada(Exception):
    """Se perdió el trabajador tras registrar un recurso y antes de anotarlo localmente."""


class _ServidorSimulado:
    """Comparte el servidor ficticio entre las sesiones abiertas durante la prueba."""

    def __init__(self, desconectar: bool, interrumpir: bool) -> None:
        self.desconectar = desconectar
        self.interrumpir = interrumpir
        self.registros: dict[tuple[str, str], dict[str, Any]] = {}
        self.reutilizaciones = 0

    def registrar(self, tipo: str, uuid: str, fila: dict[str, Any]) -> bool:
        clave = (tipo, uuid)
        anterior = self.registros.get(clave)
        if anterior is not None:
            if anterior != fila:
                raise ErrorEnvio("registro_incompatible", "El contenido remoto es distinto.", "conflicto")
            self.reutilizaciones += 1
            return False
        self.registros[clave] = fila
        if self.interrumpir:
            self.interrumpir = False
            raise _InterrupcionSimulada
        return True


class _ClienteSimulado:
    """Implementa las operaciones de red del trabajador sin abrir conexiones."""

    def __init__(self, servidor: _ServidorSimulado) -> None:
        self.servidor = servidor

    def iniciar_sesion(self) -> None:
        if self.servidor.desconectar:
            self.servidor.desconectar = False
            raise ErrorSupabase("conexion", "Desconexión simulada.")

    def verificar_sesion(self) -> None:
        pass

    def consultar_dispositivo(self) -> None:
        pass

    def cerrar_sesion(self) -> None:
        pass

    def enviar_captura(self, captura: CapturaPreparada, *, autorizar_evidencias: bool) -> str:
        if not autorizar_evidencias:
            raise ErrorEnvio("evidencias_no_autorizadas", "Falta autorizar la evidencia.")
        nueva = self.servidor.registrar("captura", captura.fila["id_captura"], dict(captura.fila))
        return "registrada" if nueva else "reutilizada"

    def enviar_evento(
        self, evento: EventoPreparado, captura: CapturaPreparada | None, *, autorizar_evidencias: bool,
    ) -> dict[str, str | None]:
        ClienteSupabase.validar_vinculo(evento, captura)
        previa = None
        if captura is not None:
            previa = self.enviar_captura(captura, autorizar_evidencias=autorizar_evidencias)
        nuevo = self.servidor.registrar("evento", evento.fila["id_evento"], dict(evento.fila))
        return {"evento": "registrado" if nuevo else "reutilizado", "captura": previa}


def _evento_sintetico() -> dict[str, Any]:
    return {
        "id_evento": uuid4().hex, "id_fuente": "simulacion", "especie_predominante": "dog", "categoria": "principal",
        "primera_observacion": 0.0, "ultima_observacion": 1.0, "duracion_observada_segundos": 1.0,
        "cantidad_observaciones": 2, "confianza_promedio": 0.7, "confianza_maxima": 0.8,
        "confirmado": True, "estado": "cerrado", "estado_revision": "aceptacion_automatica", "motivo_cierre": "fin_video",
    }


def _resumen_lote(lote: ResultadoLote) -> dict[str, Any]:
    return {"estado": lote.estado, "recuperados": lote.recuperados,
            "resultados": dict(lote.resultados), "errores": dict(lote.errores)}


def _ruta_diagnostico(ruta: Path) -> Path:
    base = RAIZ_PROYECTO / "data" / "pendientes_envio" / "diagnostico"
    destino = (RAIZ_PROYECTO / ruta).resolve()
    if not destino.is_relative_to(base) or destino.suffix.lower() != ".sqlite3":
        raise ErrorCola("ruta_diagnostico", "La cola de pruebas debe ser un .sqlite3 dentro de data/pendientes_envio/diagnostico/.")
    return destino


def _simular(args: argparse.Namespace, base: Path) -> dict[str, Any]:
    if args.estado:
        if not base.is_file():
            raise ErrorCola("cola_ausente", "La cola de diagnóstico aún no existe.")
        return {"modo": "estado", "cola": ColaPersistente(base, base.parent).estadisticas()}

    perfil = (RAIZ_PROYECTO / args.config).resolve()
    if perfil.suffix.lower() not in (".yaml", ".yml"):
        raise ErrorConfiguracion("Se requiere un archivo YAML de configuración.")
    config = cargar_configuracion(perfil, ruta_env=None, variables_sistema={"DEVICE_ID": args.dispositivo})
    directorio = args.directorio_capturas or config.secciones["capturas"]["ruta_local"]

    eventos, capturas = _leer_registros(args.informe_eventos) if args.informe_eventos else ([_evento_sintetico()], [])
    if capturas and not args.incluir_evidencias:
        raise ErrorEnvio("evidencias_no_autorizadas", "Autoriza la validación local con --incluir-evidencias.")
    ahora = time()

    def reloj() -> float:
        return ahora

    def abrir() -> ColaPersistente:
        return ColaPersistente(base, directorio, reloj=reloj)

    servidor = _ServidorSimulado(args.simular_desconexion, args.simular_interrupcion)
    cola = abrir()
    importacion = cola.encolar(args.dispositivo, eventos, capturas)
    cola = abrir()
    repeticion = cola.encolar(args.dispositivo, eventos, capturas)
    lotes = []
    interrupciones = 0
    # Un lote acotado por llamada. El reloj adelantado evita esperas reales de red.
    for _ in range(len(eventos) + len(capturas) + 3):
        trabajador = Sincronizador(cola, config, autorizar_evidencias=args.incluir_evidencias,
                                    crear_cliente=lambda: _ClienteSimulado(servidor))
        try:
            lote = trabajador.ejecutar_lote()
        except _InterrupcionSimulada:
            interrupciones += 1
            cola = abrir()
            continue
        lotes.append(_resumen_lote(lote))
        if not lote.resultados:
            break
        ahora += 300
    estado = cola.estadisticas()
    pendientes = sum(fila["total"] for fila in estado["recursos"] if fila["estado"] != "sincronizado")
    return {"modo": "simulacion", "importacion": importacion, "reinsercion": repeticion, "lotes": lotes,
            "interrupciones_simuladas": interrupciones, "registros_remotos_simulados": len(servidor.registros),
            "reutilizaciones_remotas": servidor.reutilizaciones, "cola": estado,
            "completo": pendientes == 0 and repeticion["nuevos"] == 0}


def main(argv: list[str] | None = None) -> int:
    """Ejecuta el diagnóstico local y devuelve un código de proceso."""
    parser = argparse.ArgumentParser(description=__doc__)
    modos = parser.add_mutually_exclusive_group(required=True)
    modos.add_argument("--simular", action="store_true", help="Importa registros y ejecuta envíos simulados.")
    modos.add_argument("--estado", action="store_true", help="Consulta una cola de diagnóstico existente.")
    parser.add_argument("--config", type=Path, default=Path("config/config.yaml"), help="Perfil YAML (por defecto: %(default)s).")
    parser.add_argument("--dispositivo", default="raspberry-01", help="Identificador para la validación local.")
    parser.add_argument("--cola", type=Path, help="Conserva el diagnóstico en data/pendientes_envio/diagnostico/.")
    parser.add_argument("--informe-eventos", type=Path, help="Importa un JSON completo de probar_integracion.")
    parser.add_argument("--directorio-capturas", type=Path, help="Raíz local de las capturas; por defecto se usa el perfil.")
    parser.add_argument("--incluir-evidencias", action="store_true", help="Autoriza leer y validar los PNG para simular el envío.")
    parser.add_argument("--simular-desconexion", action="store_true", help="Genera un fallo transitorio de conexión.")
    parser.add_argument("--simular-interrupcion", action="store_true", help="Interrumpe un envío antes de confirmar el estado local.")
    parser.add_argument("--salida-json", type=Path, help="Guarda un informe nuevo dentro de runs/.")
    args = parser.parse_args(argv)
    if args.estado and (not args.cola or any((args.informe_eventos, args.incluir_evidencias,
                                            args.simular_desconexion, args.simular_interrupcion))):
        parser.error("--estado requiere --cola y se usa sin opciones de simulación.")
    try:
        destino = _validar_salida(args.salida_json) if args.salida_json else None
    except (ValueError, OSError, RuntimeError):
        parser.error("La salida debe ser un JSON nuevo dentro de runs/.")
    try:
        if args.cola:
            informe = _simular(args, _ruta_diagnostico(args.cola))
        else:
            with TemporaryDirectory(prefix="animalsense-cola-") as temporal:
                informe = _simular(args, Path(temporal) / "diagnostico.sqlite3")
    except ErrorCola as error:
        informe = {"completo": False, "error": error.codigo}
    except ErrorSupabase as error:
        # En este punto solo llegan los códigos de validación del informe o del cliente local.
        informe = {"completo": False, "error": error.codigo}
    except ErrorConfiguracion:
        informe = {"completo": False, "error": "perfil_invalido"}
    except (ValueError, OSError):
        informe = {"completo": False, "error": "operacion_local"}
    except KeyboardInterrupt:
        return 130
    try:
        if destino is not None:
            _guardar_informe(destino, informe)
    except OSError:
        print("No se pudo guardar el informe JSON.", file=sys.stderr)
        return 1
    if "error" in informe:
        print(f"Diagnóstico incompleto ({informe['error']}).", file=sys.stderr)
    else:
        print(f"Modo: {informe['modo']}. Estado de la cola: {informe['cola']['recursos']}")
        if args.simular:
            print(f"Reinserciones sin cambio: {informe['reinsercion']['repetidos']}.")
            print(f"Reutilizaciones remotas simuladas: {informe['reutilizaciones_remotas']}.")
    return 0 if informe.get("completo", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
