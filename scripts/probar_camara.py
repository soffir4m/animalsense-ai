"""Mide la recepción de video sin inicializar YOLO ni guardar fotogramas."""

import argparse
import json
import logging
import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from math import isfinite
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from time import perf_counter

import cv2

from scripts.probar_detector import _Visualizacion
from scripts.probar_eventos import _exportar_json
from src.camara import ErrorCamara, Fotograma, LectorCamara
from src.config import Configuracion, ErrorConfiguracion, _validar_url, cargar_configuracion


_PREFIJO = "METRICAS_CAMARA "
_GRACIA_CIERRE_SEGUNDOS = 0.5


def _duracion_positiva(texto: str) -> float:
    valor = float(texto)
    if not isfinite(valor) or valor <= 0:
        raise argparse.ArgumentTypeError("la duración debe ser finita y mayor que cero")
    return valor


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config/config.yaml"), metavar="YAML",
                        help="Perfil YAML (por defecto: %(default)s).")
    fuentes = parser.add_mutually_exclusive_group()
    fuentes.add_argument("--rtsp", action="store_true", help="Usa CAMERA_RTSP_URL del entorno del proceso.")
    fuentes.add_argument("--webcam", type=int, metavar="INDICE", help="Selecciona una webcam por su índice.")
    fuentes.add_argument("--video", type=Path, metavar="ARCHIVO", help="Selecciona un video local.")
    parser.add_argument("--duracion", type=_duracion_positiva, default=30.0, metavar="SEGUNDOS",
                        help="Plazo máximo de la prueba (por defecto: %(default)s segundos).")
    parser.add_argument("--max-fotogramas", type=int, metavar="N", help="Finaliza tras recibir N fotogramas.")
    parser.add_argument("--mostrar", action="store_true", help="Muestra video en una ventana temporal. Pulsa Q para salir.")
    parser.add_argument("--salida-json", type=Path, metavar="ARCHIVO", help="Escribe las métricas en un JSON nuevo.")
    return parser


def _tipo_solicitado(args: argparse.Namespace) -> str | None:
    if args.rtsp:
        return "rtsp"
    if args.webcam is not None:
        return "webcam"
    return "video" if args.video is not None else None


def _configurar(args: argparse.Namespace) -> Configuracion:
    config = cargar_configuracion(args.config, ruta_env=None)
    opciones = dict(config.secciones["camara"])
    tipo = _tipo_solicitado(args) or opciones["tipo_fuente"]
    if tipo not in ("rtsp", "webcam", "video"):
        raise ErrorConfiguracion("El perfil selecciona una imagen. Usa --video, --webcam o --rtsp.")
    opciones["tipo_fuente"] = tipo
    if tipo == "rtsp":
        if not config.entorno.get("CAMERA_RTSP_URL", "").strip():
            raise ErrorConfiguracion("Falta CAMERA_RTSP_URL en el entorno del proceso.")
        _validar_url(config.entorno, "CAMERA_RTSP_URL", ("rtsp", "rtsps"))
    elif args.webcam is not None:
        opciones["indice_webcam"] = args.webcam
    elif args.video is not None:
        if not args.video.is_file():
            raise ErrorConfiguracion("El video local indicado no existe o no es un archivo.")
        opciones["ruta_local"] = args.video.resolve()
    return Configuracion({**config.secciones, "camara": opciones}, config.entorno)


@dataclass
class _Metricas:
    tipo_fuente: str | None
    estado: str = "en_curso"
    tiempo_apertura_s: float | None = None
    tiempo_primer_fotograma_s: float | None = None
    fotogramas_recibidos: int = 0
    ancho: int | None = None
    alto: int | None = None
    duracion_real_s: float = 0.0
    fps_recepcion: float | None = None
    lectura_promedio_s: float | None = None
    lectura_maxima_s: float | None = None
    fallos_apertura_observados: int = 0
    fallos_lectura_observados: int = 0
    reconexiones_observadas: int = 0
    marcas_temporales_estimadas: int = 0
    cierre_forzado: bool = False
    error: str | None = None

    def registrar(self, fotograma: Fotograma, transcurrido: float, tiempo_lectura: float) -> None:
        if self.tiempo_primer_fotograma_s is None:
            self.tiempo_primer_fotograma_s = transcurrido
        self.fotogramas_recibidos += 1
        self.alto, self.ancho = fotograma.imagen.shape[:2]
        intervalo = transcurrido - self.tiempo_primer_fotograma_s
        if intervalo > 0:
            self.fps_recepcion = (self.fotogramas_recibidos - 1) / intervalo
        promedio = self.lectura_promedio_s or 0.0
        self.lectura_promedio_s = promedio + (tiempo_lectura - promedio) / self.fotogramas_recibidos
        self.lectura_maxima_s = max(self.lectura_maxima_s or 0.0, tiempo_lectura)
        self.marcas_temporales_estimadas += fotograma.tiempo_estimado


def _publicar(metricas: _Metricas, inicio: float) -> None:
    metricas.duracion_real_s = perf_counter() - inicio
    print(_PREFIJO + json.dumps(asdict(metricas), ensure_ascii=True, allow_nan=False), flush=True)


class _AvisosCamara(logging.Handler):
    """Cuenta los fallos que el lector comunica, sin reenviar mensajes nativos."""

    def __init__(self, metricas: _Metricas, inicio: float) -> None:
        super().__init__(logging.WARNING)
        self.metricas = metricas
        self.inicio = inicio
        self.recuperacion_pendiente = False

    def emit(self, record: logging.LogRecord) -> None:
        if record.msg == "No se pudo abrir la fuente %s. Se reintentará.":
            self.metricas.fallos_apertura_observados += 1
        elif record.msg == "Se perdió la lectura de la fuente %s. Se reintentará.":
            self.metricas.fallos_lectura_observados += 1
            self.recuperacion_pendiente = True
        else:
            return
        _publicar(self.metricas, self.inicio)


def _ejecutar_hijo() -> None:
    """Posee el lector y publica únicamente métricas para el supervisor."""
    args = _parser().parse_args()
    inicio = perf_counter()
    metricas = _Metricas(_tipo_solicitado(args))
    detener = Event()

    def vigilar_salida() -> None:
        sys.stdin.read(1)
        detener.set()

    Thread(target=vigilar_salida, daemon=True).start()
    avisos = _AvisosCamara(metricas, inicio)
    logger = logging.getLogger("src.camara")
    logger.addHandler(avisos)
    logger.propagate = False
    visualizacion = _Visualizacion() if args.mostrar else None
    fase = "configuración"
    try:
        config = _configurar(args)
        metricas.tipo_fuente = config.secciones["camara"]["tipo_fuente"]
        _publicar(metricas, inicio)
        fase = "apertura"
        with LectorCamara(config) as lector:
            apertura = perf_counter()
            try:
                lector.abrir()
            except ErrorCamara:
                metricas.fallos_apertura_observados += 1
                if metricas.tipo_fuente == "video":
                    raise
                _publicar(metricas, inicio)
            else:
                metricas.tiempo_apertura_s = perf_counter() - apertura
                _publicar(metricas, inicio)
            fase = "lectura"
            while not detener.is_set():
                comienzo = perf_counter()
                fotograma = lector.leer()
                recibido = perf_counter()
                if fotograma is None:
                    metricas.estado = "fin_video"
                    break
                if detener.is_set():
                    break
                metricas.registrar(fotograma, recibido - inicio, recibido - comienzo)
                if avisos.recuperacion_pendiente:
                    metricas.reconexiones_observadas += 1
                    avisos.recuperacion_pendiente = False
                _publicar(metricas, inicio)
                if args.max_fotogramas == metricas.fotogramas_recibidos:
                    metricas.estado = "limite_fotogramas"
                    break
                if visualizacion is not None:
                    fase = "visualización"
                    if not visualizacion.mostrar(fotograma.imagen) or not visualizacion.esperar(1):
                        metricas.estado = "ventana_cerrada"
                        break
                    fase = "lectura"
    except KeyboardInterrupt:
        metricas.estado = "interrumpida"
    except ErrorConfiguracion as error:
        metricas.estado = "error"
        metricas.error = str(error)
    except ErrorCamara:
        if fase == "lectura":
            metricas.fallos_lectura_observados += 1
        metricas.estado = "error"
        metricas.error = f"Falló la {fase} de la fuente de video."
    except (OSError, ValueError, cv2.error):
        metricas.estado = "error"
        metricas.error = f"Falló la {fase} de la prueba de cámara."
    finally:
        logger.removeHandler(avisos)
        if visualizacion is not None:
            try:
                cv2.destroyAllWindows()
            except cv2.error:
                pass
        if metricas.estado == "en_curso":
            metricas.estado = "detenida"
        _publicar(metricas, inicio)


def _supervisar(args: argparse.Namespace, argumentos: list[str]) -> dict:
    """Limita incluso las lecturas en vivo que estén reintentando indefinidamente."""
    inicio = perf_counter()
    estado_parada = None
    informe = asdict(_Metricas(_tipo_solicitado(args)))
    mensajes: Queue[dict | None] = Queue()
    comando = [
        sys.executable, "-B", "-c", "from scripts.probar_camara import _ejecutar_hijo; _ejecutar_hijo()",
        *argumentos,
    ]
    # Los mensajes nativos no se reenvían. Solo se admiten snapshots del protocolo.
    with subprocess.Popen(
        comando, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        encoding="utf-8", errors="replace", start_new_session=os.name != "nt",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    ) as proceso:
        assert proceso.stdout is not None and proceso.stdin is not None

        def recibir() -> None:
            try:
                for linea in proceso.stdout:
                    if linea.startswith(_PREFIJO):
                        try:
                            mensaje = json.loads(linea[len(_PREFIJO):])
                        except ValueError:
                            continue
                        if isinstance(mensaje, dict) and mensaje.keys() == informe.keys():
                            mensajes.put(mensaje)
            finally:
                mensajes.put(None)

        receptor = Thread(target=recibir, daemon=True)
        receptor.start()
        try:
            while True:
                restante = args.duracion - (perf_counter() - inicio)
                if restante <= 0:
                    estado_parada = "limite_duracion"
                    break
                try:
                    mensaje = mensajes.get(timeout=min(restante, 0.2))
                except Empty:
                    continue
                if mensaje is None:
                    informe.update(estado="error", error="El proceso de cámara terminó sin un informe final.")
                    break
                informe.update(mensaje)
                if informe["estado"] != "en_curso":
                    break
        except KeyboardInterrupt:
            estado_parada = "interrumpida"
        finally:
            proceso.stdin.close()
            try:
                proceso.wait(timeout=_GRACIA_CIERRE_SEGUNDOS)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                proceso.kill()
                proceso.wait()
                informe["cierre_forzado"] = True
            receptor.join(timeout=_GRACIA_CIERRE_SEGUNDOS)
            if estado_parada is not None:
                forzado = informe["cierre_forzado"]
                while not mensajes.empty():
                    mensaje = mensajes.get_nowait()
                    if mensaje is not None:
                        informe.update(mensaje)
                informe.update(estado=estado_parada, cierre_forzado=forzado, error=None)
    informe["duracion_real_s"] = perf_counter() - inicio
    return informe


def _mostrar(informe: dict) -> None:
    ancho, alto = informe["ancho"], informe["alto"]
    resolucion = f"{ancho} × {alto}" if ancho is not None else "Sin fotogramas"
    print(f"Fuente: {informe['tipo_fuente'] or 'indeterminada'} | Estado: {informe['estado']}")
    print(f"Fotogramas recibidos: {informe['fotogramas_recibidos']} | Resolución: {resolucion}")
    campos = {
        "duracion_real_s": "Duración real (s)",
        "tiempo_apertura_s": "Apertura inicial (s)",
        "tiempo_primer_fotograma_s": "Hasta el primer fotograma (s)",
        "fps_recepcion": "FPS efectivos de recepción",
        "lectura_promedio_s": "Lectura promedio (s)",
        "lectura_maxima_s": "Lectura máxima (s)",
    }
    for campo, titulo in campos.items():
        valor = informe[campo]
        print(f"{titulo}: {f'{valor:.3f}' if valor is not None else 'No disponible'}")
    print(f"Fallos observados de apertura: {informe['fallos_apertura_observados']}")
    print(f"Fallos observados de lectura: {informe['fallos_lectura_observados']}")
    print(f"Reconexiones observadas: {informe['reconexiones_observadas']}")
    print(f"Marcas temporales estimadas: {informe['marcas_temporales_estimadas']}")
    if informe["cierre_forzado"]:
        print("Se terminó el proceso de cámara porque la operación seguía bloqueada.")
    if informe["error"]:
        print(f"Error: {informe['error']}", file=sys.stderr)


def main() -> int:
    argumentos = sys.argv[1:]
    parser = _parser()
    args = parser.parse_args(argumentos)
    if args.webcam is not None and args.webcam < 0:
        parser.error("--webcam requiere un índice no negativo.")
    if args.max_fotogramas is not None and args.max_fotogramas <= 0:
        parser.error("--max-fotogramas debe ser mayor que cero.")
    if args.salida_json is not None and args.salida_json.exists():
        parser.error("El archivo de salida JSON ya existe.")
    try:
        informe = _supervisar(args, argumentos)
        _mostrar(informe)
        if args.salida_json is not None:
            _exportar_json(args.salida_json, informe)
            print("Métricas JSON guardadas.")
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError):
        print("No se pudo iniciar la prueba o escribir el informe JSON.", file=sys.stderr)
        return 1
    if informe["estado"] == "error":
        return 1
    return 130 if informe["estado"] == "interrumpida" else 0


if __name__ == "__main__":
    raise SystemExit(main())
