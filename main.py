"""Ejecuta AnimalSense AI con persistencia local y sincronización opcional."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from threading import Lock, Thread
from time import perf_counter, sleep
from typing import Any
from uuid import UUID

from scripts.probar_camara import _duracion_positiva
from scripts.probar_supabase import _guardar_informe, _validar_salida
from src.operacion import PREFIJO


_GRACIA_CIERRE = 12.0
_ESPERA_RECOLECCION = 1.0
_AVISO_SIN_FOTOGRAMAS_S = 12.0


def _uuid_captura(texto: str) -> str:
    try:
        return UUID(texto).hex
    except ValueError:
        raise argparse.ArgumentTypeError("indica el UUID de una captura revisada") from None


def crear_parser() -> argparse.ArgumentParser:
    """Define la misma interfaz para el supervisor y sus procesos internos."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config/config.yaml"), help="Perfil YAML.")
    fuentes = parser.add_mutually_exclusive_group()
    fuentes.add_argument("--video", type=Path, metavar="ARCHIVO", help="Procesa un video local.")
    fuentes.add_argument("--webcam", type=int, metavar="INDICE", help="Selecciona una webcam por su índice.")
    fuentes.add_argument("--rtsp", action="store_true", help="Usa CAMERA_RTSP_URL del entorno del proceso.")
    parser.add_argument("--duracion", type=_duracion_positiva, metavar="SEGUNDOS", help="Límite desde el arranque. Por defecto opera continuamente.")
    parser.add_argument("--max-fotogramas", type=int, metavar="N", help="Finaliza tras N intentos de inferencia.")
    modo = parser.add_mutually_exclusive_group()
    modo.add_argument("--solo-local", action="store_true", help="Opera sin conexión a Supabase (predeterminado).")
    modo.add_argument("--sincronizar", action="store_true", help="Autoriza los envíos de la cola a Supabase.")
    parser.add_argument("--solo-sincronizar", action="store_true", help="Procesa la cola existente sin abrir la cámara ni cargar el modelo.")
    parser.add_argument("--reanudar-sincronizacion", action="store_true",
                        help="Levanta una pausa persistente después de corregir el acceso.")
    parser.add_argument("--guardar-capturas", action="store_true", help="Guarda evidencias permitidas de forma local.")
    parser.add_argument("--monitoreo-en-vivo", action="store_true",
                        help="Publica la vista previa permitida en el puerto 8765 de localhost.")
    parser.add_argument("--autorizar-captura", metavar="UUID", type=_uuid_captura, action="append", default=[],
                        help="Autoriza una captura ya revisada visualmente. Repite la opción para cada UUID.")
    parser.add_argument("--directorio-cola", type=Path, metavar="CARPETA", help="Usa otra carpeta para SQLite.")
    parser.add_argument("--directorio-capturas", type=Path, metavar="CARPETA", help="Usa otra carpeta local de evidencias.")
    parser.add_argument("--salida-json", type=Path, metavar="ARCHIVO", help="Guarda un informe nuevo dentro de runs/.")
    return parser


class _Proceso:
    """Mantiene solo la última instantánea recibida de un proceso de operación."""

    def __init__(self, modo: str, argumentos: list[str]) -> None:
        comando = [sys.executable, "-B", "-c",
                   "import sys; from src.operacion import ejecutar_hijo; ejecutar_hijo(sys.argv[1], sys.argv[2:])",
                   modo, *argumentos]
        self.proceso = subprocess.Popen(
            comando, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="replace", start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        self._lock = Lock()
        self._informe: dict[str, Any] | None = None
        self.forzado = False
        self._lector = Thread(target=self._leer, daemon=True)
        self._lector.start()

    def _leer(self) -> None:
        salida = self.proceso.stdout
        assert salida is not None
        with salida:
            for linea in salida:
                if linea.startswith(PREFIJO):
                    try:
                        informe = json.loads(linea[len(PREFIJO):])
                    except ValueError:
                        continue
                    if isinstance(informe, dict):
                        with self._lock:
                            self._informe = informe

    def informe(self) -> dict[str, Any] | None:
        with self._lock:
            return self._informe

    def solicitar_parada(self, motivo: str) -> None:
        entrada = self.proceso.stdin
        assert entrada is not None
        try:
            with entrada:
                if self.proceso.poll() is None:
                    entrada.write(f"{motivo}\n")
        except OSError:
            pass

    def forzar_si_activo(self) -> None:
        if self.proceso.poll() is None:
            try:
                self.proceso.kill()
                self.forzado = True
            except ProcessLookupError:
                pass

    def cerrar(self, plazo: float) -> None:
        try:
            self.proceso.wait(timeout=max(0.0, plazo - perf_counter()))
        except subprocess.TimeoutExpired:
            return
        self._lector.join(timeout=max(0.0, plazo - perf_counter()))

    def estado_cierre(self) -> dict[str, Any]:
        informe = self.informe()
        codigo = self.proceso.poll()
        return {"completo": codigo == 0 and informe is not None and informe.get("final") is True and not self.forzado,
                "forzado": self.forzado, "codigo_salida": codigo}


def _mostrar(vision: dict[str, Any] | None, sync: dict[str, Any] | None, *, detalle: bool = False) -> None:
    if vision and vision.get("recepcion"):
        recepcion, inferencia = vision["recepcion"], vision["inferencia"]
        recibidos, procesados = recepcion["fotogramas_recibidos"], inferencia["exitosas"]
        eventos = (vision["eventos"] or {}).get("resumen") or {}
        persistidos = eventos.get("persistencia", {})
        print(f"Fotogramas recibidos {recibidos}, procesados {procesados}, eventos en SQLite "
              f"{persistidos.get('eventos_confirmados_en_sqlite', 0)}.", flush=True)
        if detalle:
            print(f"FPS de recepción {round(recepcion['fps'], 2) if recepcion['fps'] is not None else 'sin muestra'}. "
                  f"FPS de inferencia {round(inferencia['fps'], 2) if inferencia['fps'] is not None else 'sin muestra'}.")
            print(f"Detecciones por especie {vision['detecciones']['por_clase']}.")
            if eventos:
                print(f"Eventos confirmados {eventos['confirmados']}, cerrados {eventos['cerrados']}, "
                      f"aceptación automática {eventos['aceptacion_automatica']}, revisión humana {eventos['revision_humana']}.")
                capturas = eventos["capturas"]
                print(f"Capturas guardadas {capturas['guardadas']}, bloqueos por privacidad {capturas['bloqueos_privacidad']}.")
            print(f"Conectividad de cámara {vision['conectividad']}.")
    if sync:
        print(f"Sincronización {sync['estado']}. Resultados {sync.get('resultados', {})}.", flush=True)
        if sync.get("errores"):
            print(f"Incidencias de sincronización {sync['errores']}.", flush=True)


def _supervisar(args: argparse.Namespace, argumentos: list[str]) -> dict[str, Any]:
    inicio = perf_counter()
    vision = sincronizacion = None
    motivo = "detenida"
    motivo_externo = None
    sync_fallo_arranque = False
    sync_salida_notificada = False
    vision_fallo_arranque = False
    ultimos_recibidos = None
    ultima_actividad = inicio
    aviso_adquisicion = False
    anterior = signal.getsignal(signal.SIGTERM)

    def terminar(_numero: int, _marco: Any) -> None:
        nonlocal motivo_externo
        motivo_externo = "detenida"

    signal.signal(signal.SIGTERM, terminar)
    try:
        try:
            if args.solo_sincronizar:
                sincronizacion = _Proceso("sincronizacion", argumentos)
            else:
                vision = _Proceso("vision", argumentos)
            proximo_informe = inicio + 30
            while True:
                if motivo_externo:
                    motivo = motivo_externo
                    break
                if args.duracion is not None and perf_counter() - inicio >= args.duracion:
                    motivo = "limite_duracion"
                    break
                principal = vision if vision is not None else sincronizacion
                assert principal is not None
                if principal.proceso.poll() is not None:
                    break
                mediciones = vision.informe() if vision is not None else None
                if mediciones and mediciones.get("listo"):
                    recibidos = mediciones["recepcion"]["fotogramas_recibidos"]
                    if recibidos != ultimos_recibidos:
                        ultimos_recibidos, ultima_actividad = recibidos, perf_counter()
                        aviso_adquisicion = False
                    elif not aviso_adquisicion and perf_counter() - ultima_actividad >= _AVISO_SIN_FOTOGRAMAS_S:
                        print("Advertencia: no se han reportado fotogramas nuevos en 12 s. Comprueba la fuente de video.",
                              file=sys.stderr, flush=True)
                        aviso_adquisicion = True
                if args.sincronizar and vision is not None and sincronizacion is None and not sync_fallo_arranque:
                    if mediciones and mediciones.get("listo") and not mediciones.get("final"):
                        try:
                            sincronizacion = _Proceso("sincronizacion", argumentos)
                        except OSError:
                            sync_fallo_arranque = True
                            print("No se pudo iniciar el trabajador. La adquisición local continúa.", file=sys.stderr, flush=True)
                if vision is not None and sincronizacion is not None and not sync_salida_notificada:
                    ultimo_sync = sincronizacion.informe()
                    if sincronizacion.proceso.poll() is not None or (ultimo_sync and ultimo_sync.get("final")):
                        sync_salida_notificada = True
                        print("El trabajador de sincronización se detuvo. La adquisición local continúa.", file=sys.stderr, flush=True)
                        _mostrar(None, ultimo_sync)
                if perf_counter() >= proximo_informe:
                    _mostrar(mediciones, sincronizacion.informe() if sincronizacion is not None else None)
                    proximo_informe = perf_counter() + 30
                sleep(0.05)
        except KeyboardInterrupt:
            motivo = "interrumpida"
        except OSError:
            if args.solo_sincronizar:
                sync_fallo_arranque = True
            else:
                vision_fallo_arranque = True
        finally:
            procesos = tuple(p for p in (vision, sincronizacion) if p is not None)
            plazo = perf_counter() + _GRACIA_CIERRE
            try:
                for proceso in procesos:
                    proceso.solicitar_parada(motivo)
                for proceso in procesos:
                    proceso.cerrar(plazo)
            except KeyboardInterrupt:
                motivo = "interrumpida"
            finally:
                for proceso in procesos:
                    proceso.forzar_si_activo()
                plazo = perf_counter() + _ESPERA_RECOLECCION
                for proceso in procesos:
                    proceso.cerrar(plazo)
    finally:
        signal.signal(signal.SIGTERM, anterior)

    datos_v = vision.informe() if vision else None
    datos_s = sincronizacion.informe() if sincronizacion else None
    cierre_v = vision.estado_cierre() if vision else None
    cierre_s = sincronizacion.estado_cierre() if sincronizacion else None
    cierres = [cierre for cierre in (cierre_v, cierre_s) if cierre is not None]
    completo = bool(cierres) and all(cierre["completo"] for cierre in cierres)
    error_vision = vision_fallo_arranque or bool(
        vision and (not datos_v or datos_v.get("error") or datos_v.get("estado") == "error")
    )
    fallo_sync = sync_fallo_arranque or bool(
        sincronizacion and (not datos_s or datos_s["estado"] in ("error", "pausada"))
    )
    if motivo == "detenida":
        motivo = (datos_v or datos_s or {}).get("estado", "detenida")
    estado = "interrumpida" if motivo == "interrumpida" else "correcto"
    adquiridos = (datos_v or {}).get("recepcion", {}).get("fotogramas_recibidos", 0)
    sin_fotogramas = vision is not None and not adquiridos
    if estado != "interrumpida" and (error_vision or sin_fotogramas or not completo):
        estado = "error"
    elif estado == "correcto" and fallo_sync:
        estado = "sincronizacion_degradada"
    muestras = [datos for datos in (datos_v, datos_s) if datos and datos.get("cola") is not None]
    cola = max(muestras, key=lambda datos: datos["muestra_en"])["cola"] if muestras else None
    return {"estado": estado, "motivo_fin": motivo, "duracion_real_s": perf_counter() - inicio,
            "adquisicion": None if vision is None else "sin_fotogramas" if sin_fotogramas else "con_fotogramas",
            "vision": datos_v, "sincronizacion": datos_s, "cola": cola,
            "sincronizacion_habilitada": args.sincronizar, "capturas_locales_habilitadas": args.guardar_capturas,
            "sincronizacion_iniciada": sincronizacion is not None,
            "cantidad_capturas_autorizadas": len(set(args.autorizar_captura)),
            "fallo_arranque_sincronizacion": sync_fallo_arranque,
            "cierre": {"completo": completo, "vision": cierre_v, "sincronizacion": cierre_s},
            "metricas_parciales": not completo}


def main(argv: list[str] | None = None) -> int:
    """Valida los modos y ejecuta la operación explícitamente solicitada."""
    argumentos = sys.argv[1:] if argv is None else argv
    parser = crear_parser()
    args = parser.parse_args(argumentos)
    if args.webcam is not None and args.webcam < 0:
        parser.error("--webcam requiere un índice no negativo.")
    if args.max_fotogramas is not None and args.max_fotogramas <= 0:
        parser.error("--max-fotogramas requiere un entero positivo.")
    if (args.solo_sincronizar or args.autorizar_captura or args.reanudar_sincronizacion) and not args.sincronizar:
        parser.error("Las opciones de cola remota requieren --sincronizar.")
    if args.solo_sincronizar and (args.rtsp or args.video or args.webcam is not None
                                   or args.guardar_capturas or args.monitoreo_en_vivo or args.max_fotogramas is not None):
        parser.error("--solo-sincronizar no utiliza una fuente de video, capturas ni monitoreo en vivo.")
    try:
        destino = _validar_salida(args.salida_json) if args.salida_json else None
    except (OSError, RuntimeError, ValueError):
        parser.error("Selecciona una ruta JSON nueva dentro de runs/.")
    try:
        informe = _supervisar(args, argumentos)
        _mostrar(informe["vision"], informe["sincronizacion"], detalle=True)
        print(f"Estado {informe['estado']}. Fin por {informe['motivo_fin']}. Tiempo total {informe['duracion_real_s']:.2f} s.")
        if informe["cola"]:
            print(f"SQLite {json.dumps(informe['cola'], ensure_ascii=False)}")
        if informe["vision"] and informe["vision"].get("error"):
            print(informe["vision"]["error"], file=sys.stderr)
        if not informe["cierre"]["completo"]:
            print("Cierre incompleto. SQLite conserva las escrituras ya confirmadas.", file=sys.stderr)
        if informe["adquisicion"] == "sin_fotogramas":
            print("Advertencia: la adquisición terminó sin recibir fotogramas.", file=sys.stderr)
            if informe["cierre"]["completo"]:
                print("El programa cerró de forma ordenada.", file=sys.stderr)
        if args.guardar_capturas or args.monitoreo_en_vivo:
            print("La ausencia de detección humana no garantiza la ausencia real de personas.")
        if informe["vision"] and informe["vision"].get("eventos"):
            print("Los eventos son apariciones observadas. Las detecciones se acumulan por fotograma.")
        if destino is not None:
            _guardar_informe(destino, informe)
    except KeyboardInterrupt:
        return 130
    except OSError:
        print("No se pudo iniciar la operación o escribir el informe JSON.", file=sys.stderr)
        return 1
    return {"correcto": 0, "error": 1, "sincronizacion_degradada": 3, "interrumpida": 130}[informe["estado"]]


if __name__ == "__main__":
    raise SystemExit(main())
