"""La base alternativa de una empresa SII no comparte credenciales ni permisos."""
from unittest.mock import patch
from datetime import date

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import configuracion_sii, usuarios
from app.contexto_usuario import Principal
from app.db import Base
from app.models import (Documento, Empresa, EmpresaPerfil,
                        EquivalenciaProducto, ProductoFinnegans, Usuario)
from app.routers.documents import _cliente_finnegans
from app.routers.productos import asegurar_productos_empresa
from app.routers import equivalencias as router_equivalencias
from app import equivalencias as maestro_equivalencias


def _perfiles():
    return {"activo": "certificado-prueba", "perfiles": {
        "certificado-prueba": {
            "client_id": "id-principal", "client_secret": "secreto-principal",
            "finnegans_workflow_codigo": "PRINCIPAL",
            "finnegans_subtipo_codigo": "FC",
            "finnegans_empresas": {
                "11111111-1": {
                    "usa_otra_base": True, "client_id": "id-alterno",
                    "client_secret": "secreto-alterno",
                    "workflow_codigo": "ALTERNATIVO", "subtipo_codigo": "FCALT",
                },
            },
        },
    }}


def test_credenciales_y_parametros_se_resuelven_por_empresa_sii():
    with patch.object(configuracion_sii, "_leer_perfiles", side_effect=_perfiles):
        alterno = _cliente_finnegans("certificado-prueba", "11111111-1")
        principal = _cliente_finnegans("certificado-prueba", "22222222-2")
        assert alterno.perfil_id != principal.perfil_id
        assert alterno._client_id == "id-alterno"
        assert alterno._client_secret == "secreto-alterno"
        assert principal._client_id == "id-principal"
        assert configuracion_sii.parametros_finnegans_para_empresa(
            "certificado-prueba", "11111111-1"
        ) == {"workflow_codigo": "ALTERNATIVO", "subtipo_codigo": "FCALT",
              "condicion_pago_codigo": configuracion_sii.settings.finnegans_condicion_pago}
        estado = configuracion_sii.estado_finnegans_empresas("certificado-prueba")
        assert "secreto-alterno" not in str(estado)


def test_condicion_pago_solo_se_sobrescribe_con_base_alternativa_activa():
    perfiles = _perfiles()
    perfil = "certificado-prueba"
    empresa = "11111111-1"
    perfiles["perfiles"][perfil]["finnegans_condicion_pago_codigo"] = "30D"
    with patch.object(configuracion_sii, "_leer_perfiles", return_value=perfiles), \
         patch.object(configuracion_sii, "_escribir_perfiles"):
        guardada = configuracion_sii.guardar_finnegans_empresa(
            perfil, empresa, True, condicion_pago_codigo=" CONTADO ",
        )
        assert guardada["condicion_pago_codigo"] == "CONTADO"
        assert configuracion_sii.parametros_finnegans_para_empresa(
            perfil, empresa
        )["condicion_pago_codigo"] == "CONTADO"
        assert configuracion_sii.parametros_finnegans_para_empresa(
            perfil, "22222222-2"
        )["condicion_pago_codigo"] == "30D"

        desactivada = configuracion_sii.guardar_finnegans_empresa(
            perfil, empresa, False, condicion_pago_codigo="IGNORAR",
        )
        assert desactivada["condicion_pago_codigo"] == "CONTADO"
        assert configuracion_sii.parametros_finnegans_para_empresa(
            perfil, empresa
        )["condicion_pago_codigo"] == "30D"

        configuracion_sii.guardar_finnegans_empresa(perfil, empresa, True, condicion_pago_codigo="")
        assert configuracion_sii.parametros_finnegans_para_empresa(
            perfil, empresa
        )["condicion_pago_codigo"] == "30D"


def test_destinos_alternos_exigen_asignacion_independiente():
    motor = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(motor)
    try:
        with Session(motor) as db, patch.object(configuracion_sii, "_leer_perfiles", side_effect=_perfiles), \
                patch.object(configuracion_sii, "estado", return_value={
                    "activo": "certificado-prueba", "perfiles": [{"id": "certificado-prueba"}],
                }), patch.object(usuarios, "empresas_finnegans", return_value=[
                    {"codigo": "DESTINO", "nombre": "Destino de prueba"},
                ]):
            db.add_all([
                Empresa(rut="11111111-1"), Empresa(rut="22222222-2"),
                EmpresaPerfil(perfil_id="certificado-prueba", empresa_rut="11111111-1"),
                EmpresaPerfil(perfil_id="certificado-prueba", empresa_rut="22222222-2"),
            ])
            usuario = Usuario(email="test@example.invalid", password_hash="prueba", rol="usuario")
            db.add(usuario)
            db.flush()
            usuarios._guardar_permisos(db, usuario, [usuarios.PermisoCertificado(
                perfil_id="certificado-prueba", empresas=["DESTINO"],
                empresas_sii=["11111111-1", "22222222-2"],
            )])
            db.commit()
            identidad = Principal(usuario.id, usuario.email, "usuario", "certificado-prueba")
            assert usuarios.exigir_empresa(identidad, db, "certificado-prueba", "DESTINO", "22222222-2")
            with pytest.raises(HTTPException) as error:
                usuarios.exigir_empresa(identidad, db, "certificado-prueba", "DESTINO", "11111111-1")
            assert error.value.status_code == 403

            usuarios._guardar_permisos(db, usuario, [usuarios.PermisoCertificado(
                perfil_id="certificado-prueba", empresas=["DESTINO"],
                empresas_sii=["11111111-1", "22222222-2"],
                empresas_por_empresa_sii={"11111111-1": ["DESTINO"]},
            )])
            db.commit()
            assert usuarios.exigir_empresa(identidad, db, "certificado-prueba", "DESTINO", "11111111-1")
    finally:
        motor.dispose()


def test_catalogo_alterno_muestra_razon_social_y_resuelve_rut_con_codigo_mayusculo(monkeypatch):
    def pedir(cliente, metodo, ruta, timeout=90):
        assert metodo == "GET"
        if ruta == "empresaSucursal/list":
            return ([{"Codigo": "ALT", "Empresa": "Sucursal alternativa"}]
                    if cliente._client_id == "id-alterno" else
                    [{"codigo": "BASE", "nombre": "Sucursal del certificado", "activo": True}])
        assert cliente._client_id == "id-alterno"
        assert ruta == "empresaSucursal/ALT"
        return {"Activo": True, "CUIT": "11.111.111-1"}

    monkeypatch.setattr(configuracion_sii, "_leer_perfiles", _perfiles)
    monkeypatch.setattr(usuarios, "_cache_empresas", {})
    monkeypatch.setattr(usuarios.FinnegansClient, "_pedir", pedir)
    monkeypatch.setattr(usuarios.FinnegansClient, "_autenticar", lambda _: "token-de-prueba")
    perfil = "certificado-prueba"
    assert usuarios.empresas_finnegans(perfil, "22222222-2") == [
        {"codigo": "BASE", "nombre": "Sucursal del certificado"},
    ]
    assert usuarios.empresas_finnegans(perfil, "11111111-1") == [
        {"codigo": "ALT", "nombre": "Sucursal alternativa"},
    ]
    assert usuarios.FinnegansClient(
        *configuracion_sii.credenciales_finnegans_para_empresa(perfil, "11111111-1")
    ).empresa_para_rut("11111111-1") == "ALT"


def test_equivalencias_se_guardan_en_la_base_de_la_empresa_seleccionada():
    motor = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(motor)
    try:
        with Session(motor) as db, patch.object(configuracion_sii, "_leer_perfiles", side_effect=_perfiles):
            db.add_all([
                Empresa(rut="11111111-1"), Empresa(rut="22222222-2"),
                EmpresaPerfil(perfil_id="certificado-prueba", empresa_rut="11111111-1"),
                EmpresaPerfil(perfil_id="certificado-prueba", empresa_rut="22222222-2"),
                Documento(empresa_rut="11111111-1", tipo="33", folio=1,
                          proveedor_rut="33333333-3", proveedor_nombre="Proveedor ficticio",
                          fecha=date(2026, 10, 1), total=100, items=[{"desc": "Artículo común"}]),
                Documento(empresa_rut="22222222-2", tipo="33", folio=2,
                          proveedor_rut="33333333-3", proveedor_nombre="Proveedor ficticio",
                          fecha=date(2026, 10, 2), total=100, items=[{"desc": "Artículo común"}]),
            ])
            contexto = configuracion_sii.contexto_finnegans("certificado-prueba", "11111111-1")
            db.add_all([
                ProductoFinnegans(perfil_id=contexto, codigo="ALT", nombre="Producto alterno"),
                ProductoFinnegans(perfil_id="certificado-prueba", codigo="BASE", nombre="Producto base"),
            ])
            db.commit()
            maestro_equivalencias.registrar_documentos(db)
            fila_alt = router_equivalencias.listar(Response(), perfil_id="certificado-prueba", db=db,
                                                    empresa_rut="11111111-1")["filas"][0]
            fila_base = router_equivalencias.listar(Response(), perfil_id="certificado-prueba", db=db,
                                                     empresa_rut="22222222-2")["filas"][0]
            assert fila_alt["id"] == fila_base["id"]
            router_equivalencias.guardar_lote(router_equivalencias.Lote(
                perfil_esperado="certificado-prueba", empresa_rut="11111111-1",
                decisiones=[{"producto_sii_id": fila_alt["id"], "codigo": "ALT", "estado": "confirmado"}],
            ), Response(), perfil_id="certificado-prueba", db=db)
            router_equivalencias.guardar_lote(router_equivalencias.Lote(
                perfil_esperado="certificado-prueba", empresa_rut="22222222-2",
                decisiones=[{"producto_sii_id": fila_base["id"], "codigo": "BASE", "estado": "confirmado"}],
            ), Response(), perfil_id="certificado-prueba", db=db)
            assert db.get(EquivalenciaProducto, (contexto, fila_alt["id"])).producto_codigo == "ALT"
            assert db.get(EquivalenciaProducto, ("certificado-prueba", fila_base["id"])).producto_codigo == "BASE"
    finally:
        motor.dispose()


def test_equivalencias_solo_muestra_items_y_conteos_de_la_empresa_sii():
    motor = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(motor)
    try:
        with Session(motor) as db, patch.object(configuracion_sii, "_leer_perfiles", side_effect=_perfiles):
            db.add_all([
                Empresa(rut="11111111-1"), Empresa(rut="22222222-2"),
                EmpresaPerfil(perfil_id="certificado-prueba", empresa_rut="11111111-1"),
                EmpresaPerfil(perfil_id="certificado-prueba", empresa_rut="22222222-2"),
                Documento(empresa_rut="11111111-1", tipo="33", folio=1,
                          proveedor_rut="33333333-3", proveedor_nombre="Proveedor ficticio",
                          fecha=date(2026, 10, 1), total=100,
                          items=[{"desc": "Solo empresa A"}, {"desc": "Común A!"}]),
                Documento(empresa_rut="11111111-1", tipo="33", folio=2,
                          proveedor_rut="33333333-3", proveedor_nombre="Proveedor ficticio",
                          fecha=date(2026, 10, 2), total=100,
                          items=[{"desc": "Común A!"}]),
                Documento(empresa_rut="22222222-2", tipo="33", folio=3,
                          proveedor_rut="33333333-3", proveedor_nombre="Proveedor ficticio",
                          fecha=date(2026, 10, 3), total=100,
                          items=[{"desc": "Solo empresa B"}, {"desc": "Comun A!"}]),
            ])
            db.commit()
            # La primera consulta debe incorporar los ítems históricos antes de filtrarlos.
            a = router_equivalencias.listar(Response(), perfil_id="certificado-prueba", db=db,
                                            empresa_rut="11111111-1")
            b = router_equivalencias.listar(Response(), perfil_id="certificado-prueba", db=db,
                                            empresa_rut="22222222-2")
            assert {f["descripcion_original"] for f in a["filas"]} == {"Solo empresa A", "Común A!"}
            assert {f["descripcion_original"] for f in b["filas"]} == {"Solo empresa B", "Comun A!"}
            comun_a = next(f for f in a["filas"] if f["descripcion_original"] == "Común A!")
            comun_b = next(f for f in b["filas"] if f["descripcion_original"] == "Comun A!")
            assert comun_a["id"] == comun_b["id"]
            assert comun_a["apariciones"] == 2
            assert comun_b["apariciones"] == 1
            assert comun_b["primera_aparicion"] == "2026-10-03"
            id_solo_a = next(f["id"] for f in a["filas"] if f["descripcion_original"] == "Solo empresa A")
            with pytest.raises(HTTPException) as error:
                router_equivalencias.guardar_lote(router_equivalencias.Lote(
                    perfil_esperado="certificado-prueba", empresa_rut="22222222-2",
                    decisiones=[{"producto_sii_id": id_solo_a, "codigo": None,
                                 "estado": "sin_equivalencia"}],
                ), Response(), perfil_id="certificado-prueba", db=db)
            assert error.value.status_code == 403
    finally:
        motor.dispose()


def test_seleccionar_empresas_asegura_catalogos_y_guarda_relacion_sin_duplicar_consultas():
    perfiles = _perfiles()
    perfiles["perfiles"]["certificado-prueba"]["finnegans_empresas"]["22222222-2"] = {
        "usa_otra_base": True, "client_id": "id-segundo", "client_secret": "secreto-segundo",
    }
    motor = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(motor)
    consultas = []

    def catalogo(contexto, client_id, client_secret, desde=None):
        consultas.append((contexto, client_id))
        return [{"Codigo": "MISMO", "Nombre": "Producto " + client_id, "Activo": True}]

    try:
        with Session(motor) as db, patch.object(configuracion_sii, "_leer_perfiles", return_value=perfiles), \
                patch("app.productos.obtener_productos", side_effect=catalogo):
            db.add_all([
                Empresa(rut="11111111-1"), Empresa(rut="22222222-2"),
                EmpresaPerfil(perfil_id="certificado-prueba", empresa_rut="11111111-1"),
                EmpresaPerfil(perfil_id="certificado-prueba", empresa_rut="22222222-2"),
            ])
            db.commit()
            primero = asegurar_productos_empresa("11111111-1", Response(), "certificado-prueba", db)
            repetido = asegurar_productos_empresa("11111111-1", Response(), "certificado-prueba", db)
            segundo = asegurar_productos_empresa("22222222-2", Response(), "certificado-prueba", db)
            assert primero["sincronizado"] is True
            assert repetido["sincronizado"] is False
            assert segundo["sincronizado"] is True
            assert len(consultas) == 2
            contexto_a = configuracion_sii.contexto_finnegans("certificado-prueba", "11111111-1")
            contexto_b = configuracion_sii.contexto_finnegans("certificado-prueba", "22222222-2")
            assert contexto_a != contexto_b
            assert db.get(ProductoFinnegans, (contexto_a, "MISMO")).nombre == "Producto id-alterno"
            assert db.get(ProductoFinnegans, (contexto_b, "MISMO")).nombre == "Producto id-segundo"
    finally:
        motor.dispose()
