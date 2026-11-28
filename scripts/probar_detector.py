"""Prueba local de YOLO. Ejecutar con python -m scripts.probar_detector."""

import argparse
import math
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter, sleep

import cv2

from src.config import ErrorConfiguracion, cargar_configuracion
from src.detector import (
    DetectorAnimales,
    ErrorDetector,
    ImagenBGR,
    ResultadoDeteccion,
    anotar_imagen,
    cargar_imagen,
)


_VENTANA = "AnimalSense AI · Detector"


@dataclass
class Estadisticas:
    """Acumula detecciones por fotograma y tiempos de inferencia disponibles."""

    fotogramas: int = 0
    por_clase: Counter[str] = field(default_factory=Counter)
    suma_confianza: Counter[str] = field(default_factory=Counter)
    pendientes: int = 0
    mediciones: int = 0
    suma_ms: float = 0.0

    def registrar(self, resultado: ResultadoDeteccion) -> None:
        """Acumula un resultado y muestra el detalle de sus detecciones."""
        self.fotogramas += 1
        if resultado.tiempo_inferencia_ms is not None:
            self.mediciones += 1
            self.suma_ms += resultado.tiempo_inferencia_ms
        for deteccion in resultado.detecciones:
            especie = deteccion.especie
            self.por_clase[especie] += 1
            self.suma_confianza[especie] += deteccion.confianza
            self.pendientes += deteccion.estado_revision == "revision_humana"
            print(
                f"Fotograma procesado {self.fotogramas} | {especie} "
                f"{deteccion.confianza:.2%} | {deteccion.categoria} | "
                f"{deteccion.estado_revision}"
            )

    def mostrar(self, segundos: float) -> None:
        """Presenta recuentos por fotograma y rendimiento de la prueba."""
        print(f"\nFotogramas procesados: {self.fotogramas}")
        print("Detecciones por clase y confianza promedio:")
        for clase, cantidad in sorted(self.por_clase.items()):
            print(f"  {clase}: {cantidad} ({self.suma_confianza[clase] / cantidad:.2%})")
        if not self.por_clase:
            print("  Sin detecciones")
        print(f"Detecciones pendientes de revisión: {self.pendientes}")
        if self.mediciones:
            print(f"Tiempo promedio de inferencia: {self.suma_ms / self.mediciones:.2f} ms")
        else:
            print("Tiempo promedio de inferencia: sin mediciones")
        fps = self.fotogramas / segundos if segundos > 0 else 0.0
        print(f"FPS reales de procesamiento: {fps:.2f}")
        print("Son detecciones acumuladas por fotograma. Los eventos de aparición y "
              "el conteo de individuos únicos quedan para etapas posteriores.")


def _guardar_anotada(
    ruta: Path, imagen: ImagenBGR, resultado: ResultadoDeteccion, *, permitir_personas: bool = False
) -> None:
    """Exporta la anotación y aplica la restricción de presencia humana."""
    if resultado.presencia_humana_detectada and not permitir_personas:
        print("Salida omitida por privacidad: se detectó presencia humana en la imagen.")
        return
    extension = ruta.suffix.lower()
    if extension not in {".jpg", ".jpeg", ".png"}:
        raise ValueError("La imagen anotada debe tener extensión .jpg, .jpeg o .png.")
    correcto, datos = cv2.imencode(extension, imagen)
    if not correcto:
        raise ValueError("OpenCV no pudo codificar la imagen anotada.")
    with ruta.open("xb") as archivo:
        archivo.write(datos.tobytes())
    print(f"Imagen anotada guardada en {ruta}")


class _Visualizacion:
    """Muestra anotaciones y distingue el inicio de un cierre confirmado."""

    def __init__(self) -> None:
        self._creada = False
        self._visible = False

    def _sigue_abierta(self) -> bool:
        try:
            visible = cv2.getWindowProperty(_VENTANA, cv2.WND_PROP_VISIBLE) >= 1
        except cv2.error:
            visible = False
        if visible:
            self._visible = True
        # Algunos backends aún devuelven 0 cuando se acaba de mostrar la ventana.
        return visible or not self._visible

    def mostrar(self, imagen: ImagenBGR) -> bool:
        """Actualiza la imagen sin volver a crear una ventana ya cerrada."""
        if self._creada:
            if not self._sigue_abierta():
                return False
        else:
            cv2.namedWindow(_VENTANA, cv2.WINDOW_NORMAL | cv2.WINDOW_KEEPRATIO)
            self._creada = True
        cv2.imshow(_VENTANA, imagen)
        return True

    def esperar(self, demora_ms: int) -> bool:
        """Atiende los eventos de la ventana y permite salir con Q."""
        tecla = cv2.waitKey(demora_ms) & 0xFF
        return tecla not in (ord("q"), ord("Q")) and self._sigue_abierta()


def _procesar_video(
    origen: str | int,
    detector: DetectorAnimales,
    estadisticas: Estadisticas,
    *,
    fps_limite: float,
    resolucion: tuple[int, int],
    visualizacion: _Visualizacion | None,
) -> None:
    """Muestrea el video y limita la tasa de inferencia en tiempo real."""
    captura = cv2.VideoCapture(origen)
    try:
        if not captura.isOpened():
            raise ValueError("No se pudo abrir la fuente de video. Revisa el formato o la webcam.")
        webcam = isinstance(origen, int)
        salto = 1
        total_video = 0.0
        if webcam:
            captura.set(cv2.CAP_PROP_FRAME_WIDTH, resolucion[0])
            captura.set(cv2.CAP_PROP_FRAME_HEIGHT, resolucion[1])
        else:
            fps_video = captura.get(cv2.CAP_PROP_FPS)
            if not math.isfinite(fps_video) or fps_video <= 0:
                raise ValueError("No se pudo determinar la tasa de fotogramas del video.")
            salto = max(1, math.ceil(fps_video / fps_limite))
            total_video = captura.get(cv2.CAP_PROP_FRAME_COUNT)

        leidos = 0
        siguiente = perf_counter()
        while True:
            correcto, imagen = captura.read()
            if not correcto or imagen is None:
                if webcam or leidos == 0 or leidos < total_video:
                    raise ValueError("No se pudo leer un fotograma de la fuente de video.")
                break
            leidos += 1
            if (leidos - 1) % salto:
                continue
            sleep(max(0.0, siguiente - perf_counter()))
            siguiente = perf_counter() + 1 / fps_limite
            # YOLO preprocesa el fotograma original y devuelve las cajas en sus píxeles.
            resultado = detector.detectar(imagen)
            estadisticas.registrar(resultado)
            if visualizacion is not None:
                if not visualizacion.mostrar(anotar_imagen(imagen, resultado)):
                    break
                if not visualizacion.esperar(1):
                    break
    finally:
        captura.release()


def main() -> int:
    """Ejecuta la prueba local seleccionada y devuelve un código de salida."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", type=Path, default=Path("config/config.yaml"), metavar="YAML",
        help="Perfil YAML absoluto o relativo a la raíz del repositorio (por defecto: %(default)s).",
    )
    fuentes = parser.add_mutually_exclusive_group()
    fuentes.add_argument("--imagen", type=Path, help="Ruta de una fotografía local.")
    fuentes.add_argument("--video", type=Path, help="Ruta de un video local.")
    fuentes.add_argument("--webcam", action="store_true", help="Usa el índice de webcam del YAML.")
    parser.add_argument("--mostrar", action="store_true", help="Abre una ventana temporal. Pulsa Q para salir.")
    parser.add_argument("--guardar-anotada", type=Path, metavar="ARCHIVO",
                        help="Exporta una foto anotada a un JPG o PNG nuevo.")
    parser.add_argument(
        "--permitir-personas-en-prueba", action="store_true",
        help="Permite exportar una fotografía local con personas que autorizaron la prueba.",
    )
    args = parser.parse_args()
    estadisticas = Estadisticas()
    visualizacion = _Visualizacion() if args.mostrar else None
    inicio: float | None = None
    duracion_imagen: float | None = None
    try:
        config = cargar_configuracion(args.config, ruta_env=None)
        camara = config.secciones["camara"]
        if args.imagen is not None:
            modo, fuente = "imagen", args.imagen.resolve()
        elif args.video is not None:
            modo, fuente = "video", args.video.resolve()
        elif args.webcam:
            modo, fuente = "webcam", camara["indice_webcam"]
        else:
            modo = camara["tipo_fuente"]
            fuente = camara["indice_webcam"] if modo == "webcam" else camara["ruta_local"]
        if args.permitir_personas_en_prueba and (modo != "imagen" or args.guardar_anotada is None):
            raise ValueError("--permitir-personas-en-prueba requiere una foto local y --guardar-anotada.")
        if modo == "rtsp":
            raise ValueError("Selecciona una imagen, un video local o la webcam para esta prueba.")
        if args.guardar_anotada is not None and modo != "imagen":
            raise ValueError("--guardar-anotada solo se admite con una imagen.")
        if isinstance(fuente, Path) and not fuente.is_file():
            raise ValueError(f"No existe el archivo de entrada: {fuente}")

        if args.permitir_personas_en_prueba:
            print(
                "Advertencia: la foto exportada puede identificar a personas. "
                "Usa esta opción solo si todas autorizaron la prueba.",
                file=sys.stderr,
            )
        print(
            f"Perfil: {args.config.name} | Modelo: {config.secciones['modelo']['ruta_pesos'].name} "
            f"| FPS objetivo: {camara['fps_procesamiento']}"
        )
        detector = DetectorAnimales(config)
        inicio = perf_counter()
        if modo == "imagen":
            if args.mostrar or args.guardar_anotada is not None:
                imagen = cargar_imagen(fuente)
                resultado = detector.detectar(imagen)
                estadisticas.registrar(resultado)
                anotada = anotar_imagen(imagen, resultado)
                if args.guardar_anotada is not None:
                    _guardar_anotada(
                        args.guardar_anotada, anotada, resultado,
                        permitir_personas=args.permitir_personas_en_prueba,
                    )
                if visualizacion is not None:
                    duracion_imagen = perf_counter() - inicio
                    visualizacion.mostrar(anotada)
                    while visualizacion.esperar(50):
                        pass
            else:
                estadisticas.registrar(detector.detectar_archivo(fuente))
        else:
            resolucion = camara["resolucion"]
            _procesar_video(
                fuente if isinstance(fuente, int) else str(fuente),
                detector,
                estadisticas,
                fps_limite=camara["fps_procesamiento"],
                resolucion=(resolucion["ancho"], resolucion["alto"]),
                visualizacion=visualizacion,
            )
    except KeyboardInterrupt:
        print("\nPrueba detenida por el usuario.")
        return 130
    except (ErrorConfiguracion, ErrorDetector, OSError, ValueError, cv2.error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    finally:
        if inicio is not None:
            duracion = duracion_imagen if duracion_imagen is not None else perf_counter() - inicio
            estadisticas.mostrar(duracion)
        if args.mostrar:
            try:
                cv2.destroyAllWindows()
            except cv2.error:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
