"""Valida las apariciones de animales procesando un video local sin ventana."""

import argparse
import json
import sys
from collections import Counter
from math import isfinite
from pathlib import Path
from time import perf_counter, sleep
from typing import Any

import cv2

from src.capturas import AlmacenCapturas, ErrorCaptura, MetadatosCaptura
from src.config import Configuracion, ErrorConfiguracion, cargar_configuracion
from src.detector import DetectorAnimales, ErrorDetector, ImagenBGR, ResultadoDeteccion
from src.eventos import ActualizacionEventos, EventoAnimal, GestorEventos


_BLOQUEOS_PRIVACIDAD = {
    "omitida_por_presencia_humana",
    "omitida_por_privacidad_indeterminada",
}


def _guardar_si_corresponde(
    almacen: AlmacenCapturas,
    imagen: ImagenBGR,
    resultado: ResultadoDeteccion,
    cambio: ActualizacionEventos,
    tiempo: float,
    referencias: dict[str, str],
    capturas: dict[str, MetadatosCaptura],
    bloqueos: dict[str, dict[str, Any]],
) -> bool:
    """Intenta una captura común y devuelve si se omitió por privacidad."""
    detecciones_actuales = {id(deteccion) for deteccion in resultado.detecciones}
    elegibles = [
        evento.id_evento for evento in cambio.activos
        if evento.confirmado
        and evento.id_evento not in referencias
        and evento.ultima_observacion == tiempo
        and evento.observaciones_recientes
        and evento.observaciones_recientes[-1].tiempo_observacion == tiempo
        and id(evento.observaciones_recientes[-1].deteccion) in detecciones_actuales
    ]
    if not elegibles:
        return False
    captura = almacen.guardar(imagen, resultado)
    estado = captura["estado_almacenamiento"]
    if estado == "guardada":
        identificador = captura["id_captura"]
        capturas[identificador] = captura
        referencias.update(dict.fromkeys(elegibles, identificador))
    else:
        # Conservar solo el último motivo por evento y permitir reintentos.
        bloqueo = {
            "tiempo_observacion": tiempo,
            "estado_almacenamiento": estado,
            "motivo_bloqueo": captura["motivo_bloqueo"],
            "presencia_humana_detectada": captura["presencia_humana_detectada"],
        }
        bloqueos.update(dict.fromkeys(elegibles, bloqueo))
    return estado in _BLOQUEOS_PRIVACIDAD


def procesar_video(
    video: Path, configuracion: Configuracion, *, guardar_capturas: bool = False
) -> dict[str, Any]:
    """Devuelve un informe final o parcial si el usuario interrumpe el video."""
    if not video.is_file():
        raise ValueError("El video local no existe o no es un archivo.")
    inicio = perf_counter()
    modelo = configuracion.secciones["modelo"]
    fps_objetivo = configuracion.secciones["camara"]["fps_procesamiento"]
    intervalo = 1 / fps_objetivo
    gestor = GestorEventos(configuracion)
    almacen = AlmacenCapturas(configuracion) if guardar_capturas else None
    fuente = video.name
    detecciones: Counter[str] = Counter()
    finales: dict[str, EventoAnimal] = {}
    referencias: dict[str, str] = {}
    capturas: dict[str, MetadatosCaptura] = {}
    bloqueos: dict[str, dict[str, Any]] = {}
    omitidas = procesados = leidos = tiempos_estimados = mediciones = 0
    suma_inferencia = 0.0
    ultimo_tiempo: float | None = None
    ultimo_procesado: float | None = None
    siguiente_inferencia = 0.0
    estado = "completado"
    inicio_procesamiento: float | None = None
    duracion_nominal: float | None = None

    lector = cv2.VideoCapture(str(video))
    try:
        if not lector.isOpened():
            raise ValueError("OpenCV no pudo abrir el video local.")
        fps_video = lector.get(cv2.CAP_PROP_FPS)
        if not isfinite(fps_video) or fps_video <= 0:
            raise ValueError("El video no proporciona una tasa de fotogramas válida.")
        total_video = lector.get(cv2.CAP_PROP_FRAME_COUNT)
        if isfinite(total_video) and total_video > 0:
            duracion_nominal = total_video / fps_video
        detector = DetectorAnimales(configuracion)
        inicio_procesamiento = perf_counter()
        while True:
            correcto, imagen = lector.read()
            if not correcto or imagen is None:
                if leidos == 0 or (isfinite(total_video) and leidos < total_video):
                    raise ValueError("La lectura del video falló antes del final esperado.")
                break
            tiempo = lector.get(cv2.CAP_PROP_POS_MSEC) / 1000
            if not isfinite(tiempo) or tiempo < 0 or (ultimo_tiempo is not None and tiempo <= ultimo_tiempo):
                tiempo = 0.0 if ultimo_tiempo is None else ultimo_tiempo + 1 / fps_video
                tiempos_estimados += 1
            ultimo_tiempo = tiempo
            leidos += 1
            if ultimo_procesado is not None and tiempo - ultimo_procesado + 1e-9 < intervalo:
                continue

            # El reloj de ejecución solo limita la tasa de inferencia y mide el rendimiento.
            espera = siguiente_inferencia - perf_counter()
            if espera > 0:
                sleep(espera)
            siguiente_inferencia = perf_counter() + intervalo
            resultado = detector.detectar(imagen)
            cambio = gestor.actualizar(fuente, resultado, tiempo)
            ultimo_procesado = tiempo
            procesados += 1
            detecciones.update(d.especie for d in resultado.detecciones)
            if resultado.tiempo_inferencia_ms is not None:
                mediciones += 1
                suma_inferencia += resultado.tiempo_inferencia_ms
            finales.update((e.id_evento, e) for e in cambio.cerrados if e.confirmado)
            if almacen is not None:
                omitidas += _guardar_si_corresponde(
                    almacen, imagen, resultado, cambio, tiempo, referencias, capturas, bloqueos
                )
    except KeyboardInterrupt:
        estado = "interrumpido"
    finally:
        try:
            finales.update((e.id_evento, e) for e in gestor.cerrar() if e.confirmado)
        finally:
            lector.release()

    fin = perf_counter()
    segundos = fin - inicio_procesamiento if inicio_procesamiento is not None else 0.0
    eventos = []
    for evento in sorted(finales.values(), key=lambda e: (e.primera_observacion, e.id_evento)):
        datos = evento.a_dict()
        datos["id_captura"] = referencias.get(evento.id_evento)
        datos["ultimo_bloqueo_captura"] = bloqueos.get(evento.id_evento)
        eventos.append(datos)

    duracion = duracion_nominal
    if estado == "completado" and ultimo_tiempo is not None:
        duracion = ultimo_tiempo + 1 / fps_video
    aceptados = sum(e.estado_revision == "aceptacion_automatica" for e in finales.values())
    return {
        "estado": estado,
        "fuente_video": fuente,
        "configuracion": {
            "modelo": modelo["ruta_pesos"].name,
            "dispositivo": modelo["dispositivo"],
            "tamano_inferencia": modelo["tamano_inferencia"],
            "confianza_minima": modelo["confianza_minima"],
            "confianza_aceptacion_automatica": modelo["confianza_aceptacion_automatica"],
            "fps_objetivo": fps_objetivo,
            "guardar_capturas": guardar_capturas,
            "eventos": dict(configuracion.secciones["eventos"]),
        },
        "metricas": {
            "duracion_estimada_video_segundos": duracion,
            "fotogramas_leidos": leidos,
            "fotogramas_procesados": procesados,
            "fotogramas_con_tiempo_estimado": tiempos_estimados,
            "inferencia_promedio_ms": suma_inferencia / mediciones if mediciones else None,
            "fps_efectivos": procesados / segundos if segundos > 0 else 0.0,
            "tiempo_total_segundos": fin - inicio,
        },
        "detecciones_por_clase": dict(sorted(detecciones.items())),
        "resumen_eventos": {
            "total_confirmados": len(eventos),
            "por_especie_final": dict(sorted(Counter(e.especie_predominante for e in finales.values()).items())),
            "aceptacion_automatica": aceptados,
            "revision_humana": len(eventos) - aceptados,
        },
        "resumen_capturas": {"guardadas": len(capturas), "omitidas_por_privacidad": omitidas},
        "eventos": eventos,
        "capturas": list(capturas.values()),
    }


def _exportar_json(ruta: Path, informe: dict[str, Any]) -> None:
    """Escribe un archivo nuevo y retira la salida parcial ante un error."""
    contenido = json.dumps(informe, ensure_ascii=False, indent=2, allow_nan=False)
    creado = False
    try:
        with ruta.open("x", encoding="utf-8") as archivo:
            creado = True
            archivo.write(contenido + "\n")
    except (OSError, KeyboardInterrupt):
        if creado:
            ruta.unlink(missing_ok=True)
        raise


def _mostrar_resumen(informe: dict[str, Any]) -> None:
    metricas = informe["metricas"]
    eventos = informe["resumen_eventos"]
    capturas = informe["resumen_capturas"]
    duracion = metricas["duracion_estimada_video_segundos"]
    inferencia = metricas["inferencia_promedio_ms"]
    print(f"Estado: {informe['estado']}")
    print("Duración estimada del video:", f"{duracion:.2f} s" if duracion is not None else "indisponible")
    print(f"Fotogramas procesados: {metricas['fotogramas_procesados']}")
    print(f"Detecciones acumuladas por fotograma: {informe['detecciones_por_clase']}")
    print(f"Eventos confirmados: {eventos['total_confirmados']} | Por especie final: {eventos['por_especie_final']}")
    print(f"Aceptación automática: {eventos['aceptacion_automatica']} | Revisión humana: {eventos['revision_humana']}")
    print(f"Capturas guardadas: {capturas['guardadas']}")
    if informe["configuracion"]["guardar_capturas"]:
        print(f"Intentos omitidos por privacidad: {capturas['omitidas_por_privacidad']}")
    print("Inferencia promedio:", f"{inferencia:.2f} ms" if inferencia is not None else "sin mediciones")
    print(f"FPS efectivos: {metricas['fps_efectivos']:.2f} | Tiempo total: {metricas['tiempo_total_segundos']:.2f} s")
    print("Los eventos estiman apariciones en una fuente de video.")


def main() -> int:
    """Ejecuta la prueba local y devuelve un código de salida."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config/config.yaml"), metavar="YAML",
                        help="Perfil de configuración (por defecto: %(default)s).")
    parser.add_argument("--video", type=Path, required=True, help="Ruta del video local.")
    parser.add_argument("--guardar-capturas", action="store_true", help="Habilita evidencias para eventos confirmados.")
    parser.add_argument("--salida-json", type=Path, metavar="ARCHIVO", help="Guarda el informe en un JSON nuevo.")
    args = parser.parse_args()
    try:
        if args.salida_json is not None and args.salida_json.exists():
            raise FileExistsError("El archivo de salida JSON ya existe.")
        config = cargar_configuracion(args.config, ruta_env=None)
        modelo = config.secciones["modelo"]["ruta_pesos"].name
        fps = config.secciones["camara"]["fps_procesamiento"]
        print(f"Perfil: {args.config.name} | Modelo: {modelo} | FPS objetivo: {fps}")
        informe = procesar_video(args.video, config, guardar_capturas=args.guardar_capturas)
        informe["configuracion"]["perfil"] = args.config.name
        _mostrar_resumen(informe)
        if args.salida_json is not None:
            _exportar_json(args.salida_json, informe)
            print(f"Informe JSON guardado: {args.salida_json.name}")
    except KeyboardInterrupt:
        print("Prueba interrumpida.", file=sys.stderr)
        return 130
    except (ErrorConfiguracion, ErrorDetector, ErrorCaptura, OSError, TypeError, ValueError, cv2.error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 130 if informe["estado"] == "interrumpido" else 0


if __name__ == "__main__":
    raise SystemExit(main())
