"""Lectura de la conexión GDExpress de instalaciones anteriores."""
from __future__ import annotations

import json
from pathlib import Path
from app.config import settings
from app.gdexpress import GDExpressError


def obtener_heredada(directorio: Path) -> dict:
    """La configuración global anterior prevalece sobre .env."""
    try:
        datos = json.loads((directorio / "gdexpress_conexion.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {
            "url": settings.gdexpress_base_url or "",
            "permitir_http": settings.gdexpress_permitir_http,
        }
    except (OSError, ValueError) as exc:
        raise GDExpressError("No se pudo leer la conexión GDExpress guardada.") from exc
    if not isinstance(datos, dict) or not isinstance(datos.get("url"), str) or not isinstance(
        datos.get("permitir_http"), bool
    ):
        raise GDExpressError("La conexión GDExpress guardada no es válida.")
    return {"url": datos["url"], "permitir_http": datos["permitir_http"]}
