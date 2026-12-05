"""Publica en loopback una sola vista previa de la operación de visión."""

from __future__ import annotations

from base64 import b64encode
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from socket import SHUT_RDWR
from threading import Lock, Thread
from time import perf_counter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from scripts.probar_integracion import _Inferencia, _Sesion
    from src.detector import ResultadoDeteccion


PUERTO_MONITOREO = 8765
_VIGENCIA_S = 5.0
_MAX_JPEG = 1024 * 1024
_MAX_CLIENTES = 2
_PLAZO_SOLICITUD_S = 2.0


class _Servidor(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 4

    def __init__(self, monitoreo: MonitoreoEnVivo, puerto: int) -> None:
        self.monitoreo = monitoreo
        self._clientes = {}
        self._lock = Lock()
        super().__init__(("127.0.0.1", puerto), _Solicitud)

    def process_request(self, request, client_address) -> None:
        with self._lock:
            if len(self._clientes) >= _MAX_CLIENTES:
                self.shutdown_request(request)
                return
            request.settimeout(1.0)
            self._clientes[request] = perf_counter() + _PLAZO_SOLICITUD_S
        try:
            super().process_request(request, client_address)
        except BaseException:
            with self._lock:
                self._clientes.pop(request, None)
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._lock:
                self._clientes.pop(request, None)

    def service_actions(self) -> None:
        self.interrumpir_clientes(vencidos=True)

    def interrumpir_clientes(self, *, vencidos: bool = False) -> None:
        ahora = perf_counter()
        with self._lock:
            for cliente, plazo in self._clientes.items():
                if not vencidos or plazo <= ahora:
                    try:
                        cliente.shutdown(SHUT_RDWR)
                    except OSError:
                        pass

    def handle_error(self, request, client_address) -> None:
        # Las desconexiones del túnel no generan trazas ni registros de clientes.
        pass


class _Solicitud(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        puerto = self.server.server_port
        if self.path != "/fotograma" or self.headers.get_all("Host") not in (
            [f"127.0.0.1:{puerto}"], [f"localhost:{puerto}"],
        ):
            self.send_error(404)
            return
        cuerpo = json.dumps(self.server.monitoreo.instantanea(), allow_nan=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(cuerpo)

    def log_message(self, format: str, *args) -> None:
        pass


class MonitoreoEnVivo:
    """Vista y metadatos atómicos, protegidos por la condición del receptor."""

    def __init__(self, sesion: _Sesion, puerto: int = PUERTO_MONITOREO) -> None:
        self._sesion = sesion
        self._vista: dict | None = None
        self._vence = 0.0
        self._detenido = False
        self._servidor = _Servidor(self, puerto)
        self._hilo = Thread(target=self._servidor.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        try:
            self._hilo.start()
        except BaseException:
            self._servidor.server_close()
            raise

    def invalidar(self) -> None:
        """Retira la vista al observar una pérdida de lectura."""
        with self._sesion.condicion:
            self._vista = None

    def _tramo_vigente(self, tramo: int) -> bool:
        sesion = self._sesion
        return sesion.estado == "en_curso" and not self._detenido and (
            tramo == sesion.tramo and not sesion.recuperacion_pendiente
        )

    def publicar(self, seleccion: _Inferencia, resultado: ResultadoDeteccion) -> None:
        import cv2
        from src.detector import anotar_imagen

        sesion = self._sesion
        fotograma = seleccion.fotograma
        procesado_en = datetime.now(timezone.utc).isoformat()
        ahora = perf_counter()
        with sesion.condicion:
            if not self._tramo_vigente(seleccion.tramo):
                return
            segundos = ahora - sesion.inicio_operacion if sesion.inicio_operacion is not None else 0
            vista = {
                "estado": "actualizado",
                "fotograma": fotograma.numero, "procesado_en": procesado_en,
                "fps_recepcion": sesion.recibidos / segundos if segundos > 0 else None,
                "fps_inferencia": sesion.exitosas / segundos if segundos > 0 else None,
            }
            presencia = resultado.presencia_humana_detectada
            if any(d.especie == "person" or d.categoria == "presencia_humana" for d in resultado.detecciones):
                presencia = True
            if presencia is not False:
                vista.update(estado="privacidad_bloqueada",
                             privacidad="presencia_detectada" if presencia is True else "indeterminada")
                self._vista = vista
                self._vence = ahora + _VIGENCIA_S
                return

        vista["privacidad"] = "sin_deteccion_humana"
        try:
            anotada = anotar_imagen(fotograma.imagen, resultado)
            correcto, jpg = cv2.imencode(".jpg", anotada, [cv2.IMWRITE_JPEG_QUALITY, 80])
            if not correcto or jpg.nbytes > _MAX_JPEG:
                raise ValueError("Vista previa no disponible.")
            vista.update(
                jpeg=b64encode(jpg).decode("ascii"),
                perros=sum(d.especie == "dog" for d in resultado.detecciones),
                gatos=sum(d.especie == "cat" for d in resultado.detecciones),
                detecciones=[
                    {"especie": d.especie, "confianza": d.confianza, "caja_xyxy": d.caja_xyxy}
                    for d in resultado.detecciones
                ],
            )
        except (ValueError, cv2.error):
            vista["estado"] = "imagen_no_disponible"
        with sesion.condicion:
            if self._tramo_vigente(seleccion.tramo):
                self._vista = vista
                self._vence = ahora + _VIGENCIA_S

    def instantanea(self) -> dict:
        """Cada respuesta toma una única versión inmutable de los datos publicados."""
        sesion = self._sesion
        with sesion.condicion:
            if self._detenido or sesion.estado != "en_curso":
                self._vista = None
                return {"estado": "detenido"}
            if sesion.recuperacion_pendiente or (not sesion.recibidos and sesion.fallos_apertura):
                self._vista = None
                return {"estado": "desconectado"}
            if self._vista is None:
                return {"estado": "conectando", "camara_activa": bool(sesion.recibidos)}
            if perf_counter() > self._vence:
                # Conserva el estado y la fecha de la vista vencida sin conservar píxeles.
                self._vista = {"estado": "desactualizado", "procesado_en": self._vista["procesado_en"]}
            return {**self._vista, "camara_activa": True}

    def cerrar(self) -> None:
        with self._sesion.condicion:
            self._detenido = True
            self._vista = None
        self._servidor.shutdown()
        self._servidor.interrumpir_clientes()
        self._servidor.server_close()
        self._hilo.join()
