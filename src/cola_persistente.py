"""Cola local de eventos confirmados y evidencias validadas."""

from __future__ import annotations

import errno
import json
import os
import shutil
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import timezone
from pathlib import Path
from time import time
from typing import Any

from .config import Configuracion
from .eventos import EventoAnimal
from .supabase_cliente import (
    CapturaPreparada, ClienteSupabase, ErrorEnvio, EventoPreparado,
    _CATEGORIAS, _REVISIONES, _entero, _fecha, _numero, _objeto, _texto_patron, _uuid,
)


class ErrorCola(RuntimeError):
    """Error local con un código y mensaje aptos para informes."""

    def __init__(self, codigo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.codigo = codigo


_ESQUEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS recursos (
    tipo TEXT NOT NULL CHECK (tipo IN ('captura', 'evento')),
    uuid TEXT NOT NULL,
    dispositivo TEXT NOT NULL,
    datos TEXT NOT NULL,
    id_captura TEXT CHECK (tipo = 'evento' OR id_captura IS NULL),
    tipo_captura TEXT NOT NULL DEFAULT 'captura' CHECK (tipo_captura = 'captura'),
    estado TEXT NOT NULL DEFAULT 'pendiente' CHECK (
        estado IN ('pendiente', 'en_proceso', 'sincronizado', 'reintento', 'conflicto', 'rechazado')
    ),
    intentos INTEGER NOT NULL DEFAULT 0,
    intentos_ciclo INTEGER NOT NULL DEFAULT 0,
    creado REAL NOT NULL,
    ultimo_intento REAL,
    proximo_intento REAL,
    sincronizado REAL,
    error TEXT,
    PRIMARY KEY (tipo, uuid),
    UNIQUE (tipo, uuid, dispositivo),
    FOREIGN KEY (tipo_captura, id_captura, dispositivo) REFERENCES recursos (tipo, uuid, dispositivo)
);
CREATE INDEX IF NOT EXISTS recursos_listos ON recursos (dispositivo, estado, proximo_intento, tipo, creado);
CREATE INDEX IF NOT EXISTS recursos_dependientes ON recursos (id_captura, dispositivo, estado);
CREATE TABLE IF NOT EXISTS intentos (
    tipo TEXT NOT NULL,
    uuid TEXT NOT NULL,
    numero INTEGER NOT NULL,
    inicio REAL NOT NULL,
    fin REAL,
    estado TEXT NOT NULL,
    error TEXT,
    PRIMARY KEY (tipo, uuid, numero),
    FOREIGN KEY (tipo, uuid) REFERENCES recursos (tipo, uuid)
);
CREATE TABLE IF NOT EXISTS pausas (
    dispositivo TEXT PRIMARY KEY,
    error TEXT NOT NULL,
    desde REAL NOT NULL
);
COMMIT;
"""


def _json(datos: Mapping[str, Any]) -> str:
    return json.dumps(datos, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def _utc(valor: Any, campo: str) -> str | None:
    fecha = _fecha(valor, campo)
    try:
        return fecha.astimezone(timezone.utc).isoformat() if fecha is not None else None
    except OverflowError:
        raise ErrorEnvio("fecha_invalida", "La fecha queda fuera del intervalo representable en UTC.") from None


def _datos_captura(captura: CapturaPreparada) -> dict[str, Any]:
    fila = dict(captura.fila)
    for campo in ("fecha_observacion", "fecha_guardado"):
        fila[campo] = _utc(fila[campo], campo)
    return {
        "fila": fila, "tiempo": captura.tiempo,
        "metadatos": captura.metadatos, "huella_metadatos": captura.huella_metadatos,
        "imagenes": {imagen.relativa: imagen.huella for imagen in captura.imagenes},
    }


def _observacion_segura(observacion: Mapping[str, Any]) -> dict[str, Any]:
    """Conserva solo los campos animales requeridos para comprobar el vínculo."""
    deteccion = _objeto(observacion.get("deteccion"), "detección animal")
    especie = _texto_patron(deteccion.get("especie"), "especie", r"[a-z][a-z0-9_]*")
    caja = deteccion.get("caja_xyxy")
    if (especie in ("person", "persona") or deteccion.get("categoria") not in _CATEGORIAS
            or deteccion.get("estado_revision") not in _REVISIONES
            or not isinstance(caja, (tuple, list)) or len(caja) != 4):
        raise ErrorEnvio("datos_invalidos", "La observación del evento no es una detección animal válida.")
    seguimiento = deteccion.get("id_seguimiento")
    return {
        "tiempo_observacion": _numero(observacion.get("tiempo_observacion"), "tiempo de observación"),
        "fecha_observacion": _utc(observacion.get("fecha_observacion"), "fecha de observación"),
        "deteccion": {
            "especie": especie, "categoria": deteccion["categoria"], "estado_revision": deteccion["estado_revision"],
            "confianza": _numero(deteccion.get("confianza"), "confianza", 1),
            "id_clase": _entero(deteccion.get("id_clase"), "clase", 0),
            "id_seguimiento": _entero(seguimiento, "seguimiento", 0) if seguimiento is not None else None,
            "caja_xyxy": [_numero(coordenada, "coordenada") for coordenada in caja],
        },
    }


def _datos_evento(evento: EventoPreparado) -> dict[str, Any]:
    # Sin evidencia no se necesitan cajas ni estadísticas por observación para sincronizar.
    observaciones = evento.observaciones if evento.fila["id_captura"] is not None else ()
    fila = dict(evento.fila)
    for campo in ("fecha_inicio", "fecha_fin", "fecha_ultimo_bloqueo"):
        fila[campo] = _utc(fila[campo], campo)
    return {
        "fila": fila, "primera": evento.primera, "ultima": evento.ultima,
        "tiempo_bloqueo": evento.tiempo_bloqueo,
        "observaciones": [_observacion_segura(observacion) for observacion in observaciones],
    }


@contextmanager
def _bloqueo_trabajador(ruta: Path) -> Iterator[bool]:
    """Bloqueo exclusivo del sistema, liberado también si muere el proceso."""
    try:
        archivo = ruta.open("a+b")
    except OSError:
        raise ErrorCola("bloqueo_local", "No se pudo abrir el bloqueo de la cola.") from None
    with archivo:
        try:
            if os.name == "nt":
                import msvcrt

                # Windows admite bloquear un byte más allá del final del archivo.
                archivo.seek(0)
                msvcrt.locking(archivo.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(archivo.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise ErrorCola("bloqueo_local", "No se pudo bloquear la cola.") from None
            yield False
        else:
            yield True


@dataclass(frozen=True)
class RecursoReclamado:
    """Instantánea de un intento reservado en una transacción corta."""

    tipo: str
    uuid: str
    intentos: int
    intentos_ciclo: int
    datos: dict[str, Any] = field(repr=False)
    datos_captura: dict[str, Any] | None = field(repr=False)


class ColaPersistente:
    """Usa SQLite local y una raíz fija para localizar evidencias por ruta relativa."""

    def __init__(self, ruta: Path, directorio_capturas: Path, *, reloj: Callable[[], float] = time) -> None:
        self.ruta = Path(ruta).resolve()
        # No resolver enlaces de la raíz de capturas antes de que el cliente los valide.
        self.directorio_capturas = Path(os.path.abspath(directorio_capturas))
        self._reloj = reloj
        try:
            self.ruta.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise ErrorCola("escritura_local", "No se pudo crear el directorio de la cola.") from None
        with self._conexion() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_ESQUEMA)

    @classmethod
    def desde_configuracion(cls, configuracion: Configuracion) -> ColaPersistente:
        """Abre la base en almacenamiento.ruta_pendientes del perfil."""
        secciones = configuracion.secciones
        return cls(Path(secciones["almacenamiento"]["ruta_pendientes"]) / "animalsense.sqlite3",
                   Path(secciones["capturas"]["ruta_local"]))

    @contextmanager
    def _conexion(self, *, escritura: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self.ruta, timeout=5)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA synchronous=FULL")
                if escritura:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        except sqlite3.Error:
            raise ErrorCola("sqlite", "SQLite no pudo completar la operación local.") from None

    def _preparar_captura_guardada(self, datos: Mapping[str, Any]) -> CapturaPreparada:
        fila = datos["fila"]
        rutas = {"metadatos": datos["metadatos"]}
        for variante in ("original", "anotada"):
            if fila[f"ruta_{variante}"] is not None:
                rutas[variante] = f"{fila['id_captura']}/{variante}.png"
        captura = ClienteSupabase.preparar_captura({
            **fila, "tiempo_observacion": datos["tiempo"], "rutas": rutas,
        }, self.directorio_capturas, fila["id_dispositivo"])
        if _datos_captura(captura) != datos:
            raise ErrorEnvio("archivo_modificado", "La evidencia cambió después de entrar en la cola.")
        return captura

    def encolar(
        self, id_dispositivo: str, eventos: Iterable[EventoAnimal | Mapping[str, Any]],
        capturas: Iterable[Mapping[str, Any]] = (),
    ) -> dict[str, int]:
        """Valida e inserta el lote atómicamente. Un conflicto no altera el original."""
        evidencias = {}
        recursos: list[tuple[str, str, dict[str, Any], str | None]] = []
        for original in capturas:
            captura = ClienteSupabase.preparar_captura(original, self.directorio_capturas, id_dispositivo)
            uuid = captura.fila["id_captura"]
            evidencias.setdefault(uuid, captura)
            recursos.append(("captura", uuid, _datos_captura(captura), None))

        for original in eventos:
            evento = ClienteSupabase.preparar_evento(original, id_dispositivo)
            uuid = evento.fila["id_evento"]
            referencia = evento.fila["id_captura"]
            if referencia is not None and referencia not in evidencias:
                with self._conexion() as db:
                    anterior = db.execute(
                        "SELECT datos FROM recursos WHERE tipo='captura' AND uuid=? AND dispositivo=?",
                        (referencia, id_dispositivo),
                    ).fetchone()
                if anterior is not None:
                    evidencias[referencia] = self._preparar_captura_guardada(json.loads(anterior["datos"]))
            ClienteSupabase.validar_vinculo(evento, evidencias.get(referencia))
            recursos.append(("evento", uuid, _datos_evento(evento), referencia))

        nuevos = repetidos = 0
        ahora = self._reloj()
        with self._conexion(escritura=True) as db:
            for tipo, uuid, datos, id_captura in recursos:
                contenido = _json(datos)
                anterior = db.execute("SELECT datos FROM recursos WHERE tipo=? AND uuid=?", (tipo, uuid)).fetchone()
                if anterior is not None:
                    if anterior["datos"] != contenido and json.loads(anterior["datos"]) != datos:
                        raise ErrorCola("conflicto_local", "El UUID ya está en la cola con contenido distinto.")
                    repetidos += 1
                    continue
                db.execute("""
                    INSERT INTO recursos (tipo, uuid, dispositivo, datos, id_captura, creado, proximo_intento)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (tipo, uuid, id_dispositivo, contenido, id_captura, ahora, ahora))
                nuevos += 1
        return {"nuevos": nuevos, "repetidos": repetidos}

    def estadisticas(self) -> dict[str, Any]:
        """Devuelve recuentos y espacio local sin incluir contenido ni rutas."""
        with self._conexion() as db:
            estados = db.execute("SELECT tipo, estado, count(*) AS total FROM recursos GROUP BY tipo, estado").fetchall()
            bloqueados = db.execute("""
                SELECT count(*) FROM recursos e JOIN recursos c ON c.tipo='captura' AND c.uuid=e.id_captura
                WHERE e.estado IN ('pendiente','reintento') AND c.estado <> 'sincronizado'
            """).fetchone()[0]
            entre_ciclos = db.execute("""
                SELECT count(*) FROM recursos WHERE estado='reintento' AND intentos_ciclo=0
            """).fetchone()[0]
            intentos = db.execute("SELECT count(*) FROM intentos").fetchone()[0]
            pausas = db.execute("SELECT count(*) FROM pausas").fetchone()[0]
            errores = db.execute("SELECT error, count(*) FROM recursos WHERE error IS NOT NULL GROUP BY error").fetchall()
        tamano = 0
        for sufijo in ("", "-wal", "-shm", "-journal"):
            try:
                tamano += self.ruta.with_name(self.ruta.name + sufijo).stat().st_size
            except FileNotFoundError:
                pass
        return {"recursos": [dict(fila) for fila in estados], "bloqueados_por_captura": bloqueados,
                "en_espera_proximo_ciclo": entre_ciclos, "intentos": intentos, "dispositivos_en_pausa": pausas,
                "errores": dict(errores), "bytes_sqlite": tamano,
                "bytes_libres_volumen": shutil.disk_usage(self.ruta.parent).free}

    @contextmanager
    def _turno(self) -> Iterator[bool]:
        with _bloqueo_trabajador(self.ruta.with_name(self.ruta.name + ".lock")) as adquirido:
            yield adquirido

    def _recuperar(self, dispositivo: str) -> int:
        ahora = self._reloj()
        with self._conexion(escritura=True) as db:
            db.execute("""
                UPDATE intentos SET fin=?, estado='reintento', error='interrumpido'
                WHERE fin IS NULL AND (tipo, uuid) IN (
                    SELECT tipo, uuid FROM recursos WHERE dispositivo=? AND estado='en_proceso'
                )
            """, (ahora, dispositivo))
            return db.execute("""
                UPDATE recursos SET estado='reintento', error='interrumpido', proximo_intento=?
                WHERE dispositivo=? AND estado='en_proceso'
            """, (ahora, dispositivo)).rowcount

    def _pausa(self, dispositivo: str) -> str | None:
        with self._conexion() as db:
            pausa = db.execute("SELECT error FROM pausas WHERE dispositivo=?", (dispositivo,)).fetchone()
        return pausa["error"] if pausa is not None else None

    def reanudar(self, dispositivo: str) -> int:
        """Levanta la pausa y adelanta el próximo ciclo sin borrar intentos."""
        with self._turno() as adquirido:
            if not adquirido:
                raise ErrorCola("cola_ocupada", "La cola tiene un trabajador activo.")
            with self._conexion(escritura=True) as db:
                db.execute("DELETE FROM pausas WHERE dispositivo=?", (dispositivo,))
                return db.execute("""
                    UPDATE recursos SET proximo_intento=?
                    WHERE dispositivo=? AND estado='reintento' AND intentos_ciclo=0
                """, (self._reloj(), dispositivo)).rowcount

    def _reclamar(
        self, dispositivo: str, incluir_evidencias: bool, capturas_autorizadas: tuple[str, ...] | None = None,
    ) -> RecursoReclamado | None:
        ahora = self._reloj()
        # None conserva el modo de los diagnósticos anteriores. Una lista limita
        # tanto la captura como los eventos que podrían volver a verificarla.
        filtro = ""
        if capturas_autorizadas is not None:
            if capturas_autorizadas:
                marcas = ",".join("?" for _ in capturas_autorizadas)
                filtro = f"""AND (
                    coalesce(r.id_captura, CASE WHEN r.tipo='captura' THEN r.uuid END) IN ({marcas})
                    OR (r.tipo='evento' AND r.id_captura IS NULL)
                )"""
            else:
                filtro = "AND r.tipo='evento' AND r.id_captura IS NULL"
        with self._conexion(escritura=True) as db:
            fila = db.execute(f"""
                SELECT r.*, c.datos AS datos_captura FROM recursos r
                LEFT JOIN recursos c ON c.tipo='captura' AND c.uuid=r.id_captura AND c.dispositivo=r.dispositivo
                WHERE r.dispositivo=? AND r.estado IN ('pendiente','reintento') AND r.proximo_intento <= ?
                  AND (? OR (r.tipo='evento' AND r.id_captura IS NULL))
                  AND (r.id_captura IS NULL OR c.estado='sincronizado')
                  {filtro}
                ORDER BY r.proximo_intento, r.creado, r.tipo, r.uuid LIMIT 1
            """, (dispositivo, ahora, incluir_evidencias, *(capturas_autorizadas or ()))).fetchone()
            if fila is None:
                return None
            tipo, uuid, numero = fila["tipo"], fila["uuid"], fila["intentos"] + 1
            db.execute("""
                UPDATE recursos SET estado='en_proceso', intentos=?, intentos_ciclo=intentos_ciclo+1,
                    ultimo_intento=?, proximo_intento=NULL WHERE tipo=? AND uuid=?
            """, (numero, ahora, tipo, uuid))
            db.execute("INSERT INTO intentos (tipo, uuid, numero, inicio, estado) VALUES (?, ?, ?, ?, 'en_proceso')",
                       (tipo, uuid, numero, ahora))
            return RecursoReclamado(tipo, uuid, numero, fila["intentos_ciclo"] + 1, json.loads(fila["datos"]),
                                    json.loads(fila["datos_captura"]) if fila["datos_captura"] is not None else None)

    def _resolver(
        self, recurso: RecursoReclamado, estado: str, error: str | None = None, *,
        espera: float | None = None, pausar: bool = False, nuevo_ciclo: bool = False,
    ) -> None:
        ahora = self._reloj()
        siguiente = ahora + espera if espera is not None else None
        confirmado = ahora if estado == "sincronizado" else None
        with self._conexion(escritura=True) as db:
            afectados = db.execute("""
                UPDATE recursos SET estado=?, error=?, proximo_intento=?, sincronizado=?, intentos_ciclo=?
                WHERE tipo=? AND uuid=? AND estado='en_proceso' AND intentos=?
            """, (estado, error, siguiente, confirmado, 0 if nuevo_ciclo else recurso.intentos_ciclo,
                  recurso.tipo, recurso.uuid, recurso.intentos)).rowcount
            if afectados != 1:
                raise ErrorCola("intento_invalido", "La reclamación de la operación ya no está vigente.")
            db.execute("UPDATE intentos SET fin=?, estado=?, error=? WHERE tipo=? AND uuid=? AND numero=?",
                       (ahora, estado, error, recurso.tipo, recurso.uuid, recurso.intentos))
            if pausar:
                db.execute("INSERT OR REPLACE INTO pausas (dispositivo, error, desde) VALUES (?, ?, ?)",
                           (recurso.datos["fila"]["id_dispositivo"], error, ahora))
