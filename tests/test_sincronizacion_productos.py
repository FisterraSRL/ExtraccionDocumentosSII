"""El catálogo admite los formatos de distintas bases de Finnegans."""
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db import Base
from app.models import ProductoFinnegans, SincronizacionProductos
from app.productos import ErrorProductos, sincronizar


def test_sincroniza_campos_en_mayusculas_y_minusculas():
    motor = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(motor)
    filas = [
        {"Codigo": "A", "Nombre": "Artículo A", "UnidadIDCompra": 1, "Activo": True},
        {"codigo": "B", "nombre": "Artículo B", "descripcion": "Descripción B", "activo": False},
    ]
    with Session(motor) as db, patch("app.productos.obtener_productos", return_value=filas):
        resultado = sincronizar(db, "perfil-prueba", "id-prueba", "secreto-prueba")

        assert resultado["cantidad"] == 2
        assert db.get(ProductoFinnegans, ("perfil-prueba", "A")).unidad_id_compra == 1
        assert db.get(ProductoFinnegans, ("perfil-prueba", "B")).nombre == "Artículo B"
        assert db.get(ProductoFinnegans, ("perfil-prueba", "B")).activo is False


def test_no_marca_sincronizado_un_catalogo_sin_codigos():
    motor = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(motor)
    with Session(motor) as db, patch(
        "app.productos.obtener_productos", return_value=[{"nombre": "Sin código"}]
    ):
        with pytest.raises(ErrorProductos, match="sin códigos reconocibles"):
            sincronizar(db, "perfil-prueba", "id-prueba", "secreto-prueba")

        assert db.get(SincronizacionProductos, "perfil-prueba") is None
