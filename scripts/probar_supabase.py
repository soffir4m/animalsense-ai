"""Comprueba Auth y las consultas de solo lectura del dispositivo en Supabase."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from src.config import RAIZ_PROYECTO, ErrorConfiguracion, cargar_configuracion
from src.supabase_cliente import ClienteSupabase, ErrorSupabase

_COMPROBACIONES = (
    ("configuracion", "Configuración requerida"),
    ("inicializacion", "Inicialización del cliente"),
    ("autenticacion", "Autenticación del dispositivo"),
    ("sesion", "Sesión verificada por Auth"),
    ("dispositivo", "Dispositivo visible, activo y asociado a la sesión"),
    ("eventos", "Lectura de eventos"),
    ("capturas", "Lectura de metadatos de capturas"),
    ("revisiones", "Comprobación de lectura de revisiones"),
    ("cierre", "Cierre de la sesión de diagnóstico"),
)
_NOTA_REVISIONES = "Una consulta de revisiones con cero filas no demuestra que la inserción esté prohibida."


def _diagnosticar(ruta_config: Path) -> dict[str, Any]:
    comprobaciones: dict[str, dict[str, Any]] = {
        clave: {"estado": "pendiente"} for clave, _ in _COMPROBACIONES
    }
    informe: dict[str, Any] = {
        "estado": "correcto", "comprobaciones": comprobaciones, "nota_revisiones": _NOTA_REVISIONES,
    }
    cliente: ClienteSupabase | None = None
    paso = "configuracion"
    try:
        configuracion = cargar_configuracion(ruta_config, ruta_env=".env")
        ClienteSupabase.validar_configuracion(configuracion, diagnostico=True)
        comprobaciones[paso] = {"estado": "correcto"}

        paso = "inicializacion"
        cliente = ClienteSupabase(configuracion, diagnostico=True)
        comprobaciones[paso] = {"estado": "correcto"}

        paso = "autenticacion"
        cliente.iniciar_sesion()
        comprobaciones[paso] = {"estado": "correcto"}

        paso = "sesion"
        cliente.verificar_sesion()
        comprobaciones[paso] = {"estado": "correcto"}

        paso = "dispositivo"
        cliente.consultar_dispositivo()
        comprobaciones[paso] = {"estado": "correcto", "activo": True, "usuario_asociado": True}

        paso = "eventos"
        comprobaciones[paso] = {"estado": "correcto", "filas_muestra": len(cliente.consultar_eventos())}

        paso = "capturas"
        comprobaciones[paso] = {"estado": "correcto", "filas_muestra": len(cliente.consultar_capturas())}

        paso = "revisiones"
        comprobaciones[paso] = {"estado": "correcto", "resultado": cliente.comprobar_revisiones()}
    except ErrorConfiguracion:
        comprobaciones[paso] = {
            "estado": "error", "codigo": "perfil_invalido",
            "mensaje": "No se pudo cargar el perfil. Revisa el YAML, sus rutas locales y las variables requeridas.",
        }
        informe["estado"] = "error"
    except ErrorSupabase as error:
        comprobaciones[paso] = {"estado": "error", "codigo": error.codigo, "mensaje": str(error)}
        informe["estado"] = "error"
    except KeyboardInterrupt:
        comprobaciones[paso] = {"estado": "interrumpido"}
        informe["estado"] = "interrumpido"
    finally:
        if cliente is not None:
            try:
                cliente.cerrar_sesion()
                comprobaciones["cierre"] = {"estado": "correcto"}
            except ErrorSupabase as error:
                comprobaciones["cierre"] = {"estado": "error", "codigo": error.codigo, "mensaje": str(error)}
                if informe["estado"] == "correcto":
                    informe["estado"] = "error"
            except KeyboardInterrupt:
                comprobaciones["cierre"] = {"estado": "interrumpido"}
                informe["estado"] = "interrumpido"
    return informe


def _validar_salida(ruta: Path) -> Path:
    destino = (RAIZ_PROYECTO / ruta).resolve()
    if not destino.is_relative_to(RAIZ_PROYECTO / "runs") or destino.suffix.lower() != ".json":
        raise ValueError("--salida-json requiere una ruta .json dentro de runs/.")
    if destino.exists():
        raise ValueError("El informe JSON de salida ya existe.")
    return destino


def _guardar_informe(destino: Path, informe: dict[str, Any]) -> None:
    contenido = json.dumps(informe, ensure_ascii=False, indent=2, allow_nan=False)
    destino.parent.mkdir(parents=True, exist_ok=True)
    creado = False
    try:
        with destino.open("x", encoding="utf-8") as archivo:
            creado = True
            archivo.write(contenido + "\n")
    except (OSError, KeyboardInterrupt):
        if creado:
            destino.unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    """Ejecuta el diagnóstico explícito y devuelve un código de proceso."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config/config.yaml"), metavar="YAML",
                        help="Perfil YAML (por defecto: %(default)s).")
    parser.add_argument("--diagnostico", action="store_true", required=True,
                        help="Autoriza la prueba de conexión y la lectura de .env durante esta ejecución.")
    parser.add_argument("--salida-json", type=Path, metavar="ARCHIVO",
                        help="Guarda un informe sanitizado en un archivo nuevo dentro de runs/.")
    args = parser.parse_args(argv)
    try:
        destino = _validar_salida(args.salida_json) if args.salida_json is not None else None
    except ValueError as error:
        parser.error(str(error))
    except (OSError, RuntimeError):
        parser.error("No se pudo validar la ruta de salida en runs/.")

    try:
        informe = _diagnosticar(args.config)
        print(f"Diagnóstico de Supabase: {informe['estado']}")
        for clave, nombre in _COMPROBACIONES:
            detalle = informe["comprobaciones"][clave]
            estado = detalle["estado"]
            if "filas_muestra" in detalle:
                estado += f" ({detalle['filas_muestra']} filas en la muestra)"
            elif "resultado" in detalle:
                estado += " (sin filas visibles)" if detalle["resultado"] == "sin_filas" else " (permiso denegado)"
            print(f"  {nombre}: {estado}")
            if "mensaje" in detalle:
                print(f"  {detalle['mensaje']}")
        print(_NOTA_REVISIONES)
        if destino is not None:
            _guardar_informe(destino, informe)
            print("Informe JSON guardado en runs/.")
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("El diagnóstico no pudo terminar o guardar el informe JSON.", file=sys.stderr)
        return 1

    if informe["estado"] == "interrumpido":
        return 130
    return 0 if informe["estado"] == "correcto" else 1


if __name__ == "__main__":
    raise SystemExit(main())
