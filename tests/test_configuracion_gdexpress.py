"""La AuthKey queda asociada al perfil y la empresa sin salir en el listado."""
import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import Session

from app import configuracion_sii
from app.db import Base
from app.main import (ConfiguracionEmpresaGDExpress, guardar_configuracion_gdexpress,
                      listar_configuracion_gdexpress, revelar_configuracion_gdexpress)
from app.models import Empresa, EmpresaPerfil, EmpresasPerfilEstado


def test_configuracion_por_certificado_y_empresa_sobrevive_al_refresco():
    with TemporaryDirectory() as temporal:
        archivo = Path(temporal) / "sii_certificados.json"
        archivo.write_text(json.dumps({"activo": "perfil-b", "perfiles": {
            "perfil-a": {"nombre": "Prueba A", "rut": "00000000-0", "archivo": "ficticio-a.pfx"},
            "perfil-b": {"nombre": "Prueba B", "rut": "11111111-1", "archivo": "ficticio-b.pfx"},
        }}), encoding="utf-8")
        motor = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(motor)
        with patch.object(configuracion_sii, "ARCHIVO_PERFILES", archivo), patch.object(
            configuracion_sii, "DIRECTORIO_SECRETOS", Path(temporal)
        ), Session(motor) as db:
            db.add(Empresa(rut="22222222-2", nombre="Empresa de prueba"))
            db.add(EmpresaPerfil(perfil_id="perfil-a", empresa_rut="22222222-2"))
            db.add(EmpresasPerfilEstado(perfil_id="perfil-a", consultado_at=datetime.now(timezone.utc)))
            db.commit()

            with pytest.raises(HTTPException) as sin_clave:
                guardar_configuracion_gdexpress(
                    "perfil-a", "22222222-2", ConfiguracionEmpresaGDExpress(usa_gdexpress=True),
                    Response(), db,
                )
            assert sin_clave.value.status_code == 422

            guardado = guardar_configuracion_gdexpress(
                "perfil-a", "22222222-2",
                ConfiguracionEmpresaGDExpress(usa_gdexpress=True, auth_key="CLAVE_FICTICIA",
                                              url="https://gdexpress.example.test/core"),
                Response(), db,
            )
            assert guardado == {"usa_gdexpress": True, "auth_key_configurada": True}
            listado = listar_configuracion_gdexpress("perfil-a", Response(), db)
            assert listado["empresas"][0]["usa_gdexpress"] is True
            assert listado["empresas"][0]["auth_key_configurada"] is True
            assert listado["empresas"][0]["url"] == "https://gdexpress.example.test/core"
            assert "CLAVE_FICTICIA" not in str(listado)
            assert revelar_configuracion_gdexpress("perfil-a", "22222222-2", Response(), db) == {
                "valor": "CLAVE_FICTICIA"
            }
            assert configuracion_sii.estado_gdexpress("perfil-b") == {}

            db.execute(delete(EmpresaPerfil).where(EmpresaPerfil.perfil_id == "perfil-a"))
            db.add(EmpresaPerfil(perfil_id="perfil-a", empresa_rut="22222222-2"))
            db.commit()
            assert listar_configuracion_gdexpress("perfil-a", Response(), db)["empresas"][0]["usa_gdexpress"]

            guardar_configuracion_gdexpress(
                "perfil-a", "22222222-2", ConfiguracionEmpresaGDExpress(usa_gdexpress=False),
                Response(), db,
            )
            assert not listar_configuracion_gdexpress("perfil-a", Response(), db)["empresas"][0]["usa_gdexpress"]
            assert configuracion_sii.revelar_gdexpress("perfil-a", "22222222-2") == "CLAVE_FICTICIA"

            with pytest.raises(HTTPException) as otra_empresa:
                revelar_configuracion_gdexpress("perfil-a", "33333333-3", Response(), db)
            assert otra_empresa.value.status_code == 404

            configuracion_sii.editar("perfil-a", "Prueba A", "33333333-3", None, None, None, None)
            assert configuracion_sii.estado_gdexpress("perfil-a") == {}
