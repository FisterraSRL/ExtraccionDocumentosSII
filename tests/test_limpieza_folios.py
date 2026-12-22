from datetime import date
from pathlib import Path
from urllib.parse import urlparse

import pytest
from fastapi import HTTPException
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app import limpieza_certificados
from app.db import Base
from app.models import DescuentoGlobalDocumento, Documento, Empresa, EmpresaPerfil, EstadoDocumento
from app.routers import documents


def guardar_folio(db, folio, estado, rut="11111111-1"):
    doc = Documento(
        empresa_rut=rut, tipo="33", folio=folio, proveedor_rut="33333333-3",
        proveedor_nombre="Proveedor de prueba", fecha=date(2026, 12, 1), total=150,
        estado=estado, xml_original="<DTE/>", pdf_contenido=b"%PDF-1.4",
        items=[{"desc": "Detalle anterior"}], items_observacion="Anterior",
    )
    db.add(doc)
    db.flush()
    db.add(DescuentoGlobalDocumento(documento_id=doc.id, importe=10))
    return doc.id


@pytest.fixture
def db():
    motor = create_engine("sqlite://")

    @event.listens_for(motor, "connect")
    def activar_relaciones(conexion, registro):
        conexion.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(motor)
    with Session(motor, autoflush=False) as sesion:
        yield sesion
    motor.dispose()


def test_limpieza_solo_borra_pendientes_y_errores_de_la_empresa(db, monkeypatch):
    rut = "11111111-1"
    monkeypatch.setattr(documents.usuarios, "exigir_perfil", lambda *_: "perfil")
    monkeypatch.setattr(documents.usuarios, "ruts_sii_permitidos", lambda *_: [rut])
    db.add(Empresa(rut=rut, nombre="Empresa de prueba"))
    db.flush()
    db.add_all([EmpresaPerfil(perfil_id=perfil, empresa_rut=rut) for perfil in ("perfil", "compartido")])
    pendiente = guardar_folio(db, 1, EstadoDocumento.PENDIENTE)
    error = guardar_folio(db, 2, EstadoDocumento.ERROR)
    enviado = guardar_folio(db, 3, EstadoDocumento.ENVIADO)
    enviando = guardar_folio(db, 4, EstadoDocumento.ENVIANDO)
    ajeno = guardar_folio(db, 5, EstadoDocumento.ERROR, "22222222-2")
    db.commit()

    def limpiar(cantidad, perfil="perfil", empresa=rut):
        return documents.limpiar_folios(empresa, documents.ConfirmacionLimpiezaFolios(
            perfil_esperado=perfil, documentos_esperados=cantidad,
        ), db)

    for cantidad, perfil, empresa, estado in [
        (2, "otro", rut, 409), (2, "perfil", "22222222-2", 403), (1, "perfil", rut, 409),
    ]:
        with pytest.raises(HTTPException) as fallo:
            limpiar(cantidad, perfil, empresa)
        assert fallo.value.status_code == estado
    candado = limpieza_certificados.tomar_bloqueo("compartido")
    try:
        with pytest.raises(HTTPException) as fallo:
            limpiar(2)
        assert fallo.value.status_code == 409
    finally:
        candado.release()

    assert limpiar(2) == {"eliminados": 2}
    assert set(db.scalars(select(Documento.id))) == {enviado, enviando, ajeno}
    assert db.get(DescuentoGlobalDocumento, pendiente) is None
    assert db.get(DescuentoGlobalDocumento, error) is None
    assert db.get(DescuentoGlobalDocumento, enviado) is not None


def test_rcv_descarta_detalle_gdexpress_solo_de_folios_reimportables(db):
    for estado in (EstadoDocumento.ERROR, EstadoDocumento.ENVIADO):
        folio = 10 if estado == EstadoDocumento.ERROR else 11
        id_ = guardar_folio(db, folio, estado)
        db.commit()
        fila = {
            "tipo": "33", "folio": folio, "proveedor_rut": "33333333-3",
            "proveedor_nombre": "Proveedor de prueba", "fecha": date(2026, 12, 1), "total": 200,
        }
        assert not documents._guardar_documento(db, fila, "11111111-1")
        db.commit()
        doc = db.get(Documento, id_)
        assert doc.total == 200 and doc.estado == estado
        if estado == EstadoDocumento.ERROR:
            assert doc.xml_original is None and doc.pdf_contenido is None and doc.items is None
            assert db.get(DescuentoGlobalDocumento, id_) is None
        else:
            assert doc.origen_detalle == "gdexpress" and doc.tiene_pdf


def test_bandeja_limpia_todos_los_folios_elegibles_aunque_haya_filtros():
    rut = "11111111-1"
    docs = [
        {"id": folio, "empresa_rut": rut, "folio": folio, "estado": estado, "tipo": "33",
         "proveedor_rut": "22222222-2", "proveedor_nombre": "Proveedor de prueba",
         "fecha": "2026-12-01", "total": 150, "items": []}
        for folio, estado in [(101, "pendiente"), (102, "error"), (103, "enviado")]
    ]
    solicitudes = []
    nombres = []

    def responder(ruta):
        path = urlparse(ruta.request.url).path
        if path == f"/api/empresas/{rut}/limpiar-folios":
            solicitudes.append(ruta.request.post_data_json)
            docs[:] = [doc for doc in docs if doc["estado"] == "enviado"]
            datos = {"eliminados": 2}
        elif path == f"/api/empresas/{rut}" and ruta.request.method == "PATCH":
            nombres.append(ruta.request.post_data_json["nombre"])
            datos = {"nombre": nombres[-1]}
        else:
            datos = {
                "/api/sesion": {"autenticado": True, "sin_login": True},
                "/api/certificados-disponibles": {"activo": "perfil", "perfiles": [
                    {"id": "perfil", "nombre": "Certificado de prueba"},
                ]},
                "/api/empresas": [{"rut": rut, "nombre_mostrado": "Empresa de prueba", "documentos": len(docs)}],
                "/api/documents": docs,
            }.get(path, {})
        ruta.fulfill(json=datos)

    with sync_playwright() as playwright:
        navegador = playwright.chromium.launch(headless=True)
        pagina = navegador.new_page()
        html = Path(__file__).parents[1] / "app" / "static" / "index.html"
        pagina.route("http://test.local/", lambda ruta: ruta.fulfill(path=html, content_type="text/html"))
        pagina.route("**/dialogos.js", lambda ruta: ruta.fulfill(path=html.with_name("dialogos.js")))
        pagina.route("**/dialogos.css", lambda ruta: ruta.fulfill(path=html.with_name("dialogos.css")))
        pagina.route("**/api/**", responder)
        pagina.goto("http://test.local/")
        pagina.get_by_label("Empresa a consultar").select_option(rut)
        expect(pagina.get_by_text("Folio 103")).to_be_visible()
        buscar = pagina.get_by_role("textbox", name="Buscar", exact=True)
        buscar.fill("101")
        expect(pagina.get_by_text("Folio 102")).to_have_count(0)
        pagina.get_by_role("button", name="Limpiar filtros").click()
        expect(pagina.get_by_text("Folio 102")).to_be_visible()
        buscar.fill("103")
        limpiar = pagina.get_by_role("button", name="Limpiar folios pendientes y con error")
        limpiar.click()
        dialogo = pagina.get_by_role("dialog", name="Limpiar folios pendientes y con error")
        expect(dialogo).to_contain_text("Se quitarán 2 folios")
        expect(dialogo.get_by_role("button", name="Cancelar")).to_be_focused()
        pagina.keyboard.press("Escape")
        expect(dialogo).to_be_hidden()
        assert solicitudes == []
        limpiar.click()
        dialogo.get_by_role("button", name="Limpiar folios").click()
        expect(pagina.get_by_text("2 folios eliminados", exact=False)).to_be_visible()
        assert solicitudes == [{"perfil_esperado": "perfil", "documentos_esperados": 2}]
        pagina.get_by_role("button", name="Limpiar filtros").click()
        expect(pagina.get_by_text("Folio 103")).to_be_visible()
        expect(pagina.get_by_text("Folio 101")).to_have_count(0)
        expect(pagina.get_by_text("Folio 102")).to_have_count(0)
        pagina.get_by_role("button", name="Ponerle nombre").click()
        renombrar = pagina.get_by_role("dialog", name="Ponerle nombre a la empresa")
        campo = renombrar.get_by_role("textbox", name="Nombre de la empresa")
        expect(campo).to_be_focused()
        campo.fill("Nombre editado")
        campo.press("Enter")
        expect(pagina.get_by_text("Nombre guardado.")).to_be_visible()
        assert nombres == ["Nombre editado"]
        navegador.close()
