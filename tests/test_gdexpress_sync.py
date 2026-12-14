"""GDExpress alimenta folios, ítems y PDF sin abrir el navegador del SII."""
import base64
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree as ET

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import configuracion_sii
from app.db import Base
from app.gdexpress import GDExpressClient, GDExpressError
from app.models import (AparicionProductoSII, Documento, Empresa, EmpresaPerfil,
                        EmpresasPerfilEstado, EstadoDocumento, ProductoSII)
from app.routers import documents


def _respuesta(**campos):
    return ET.fromstring("<Response><Result>0</Result>" + "".join(
        f"<{nombre}>{valor}</{nombre}>" for nombre, valor in campos.items()
    ) + "</Response>")


def test_url_base_ausente_indica_que_falta_configuracion_del_servidor():
    with pytest.raises(GDExpressError, match="URL base de GDExpress"):
        GDExpressClient(None, "CLAVE_FICTICIA")


def test_cliente_gdexpress_busca_detalle_y_pdf():
    listado = b"""<documents><document><RUTRecep>11111111-1</RUTRecep>
      <RUTEmisor>22222222-2</RUTEmisor><TipoDTE>33</TipoDTE><Folio>123</Folio>
      <TimeStamp>2026-11-10T10:00:00</TimeStamp><IssuerName>Proveedor</IssuerName>
      <MntTotal>1071</MntTotal></document></documents>"""
    dte = b"""<EnvioDTE><DTE><Documento><Encabezado>
      <IdDoc><TipoDTE>33</TipoDTE><Folio>123</Folio><FchEmis>2026-11-09</FchEmis></IdDoc>
      <Emisor><RUTEmisor>22222222-2</RUTEmisor><RznSoc>Proveedor</RznSoc></Emisor>
      <Receptor><RUTRecep>11111111-1</RUTRecep></Receptor>
      <Totales><MntNeto>900</MntNeto><IVA>171</IVA><MntTotal>1071</MntTotal></Totales>
      </Encabezado><Detalle><NroLinDet>1</NroLinDet><NmbItem>Servicio</NmbItem>
      <QtyItem>2</QtyItem><PrcItem>500</PrcItem><MontoItem>1000</MontoItem></Detalle>
      <DscRcgGlobal><TpoMov>D</TpoMov><TpoValor>$</TpoValor><ValorDR>100</ValorDR></DscRcgGlobal>
      </Documento></DTE></EnvioDTE>"""
    pdf = b"%PDF-1.4\ncontenido de prueba"
    llamadas = []
    cliente = GDExpressClient("https://gdexpress.example.test/api/Core.svc/core", "CLAVE_FICTICIA")

    def llamar(ruta, cuerpo=None):
        llamadas.append((ruta, cuerpo))
        if ruta == "PaginatedSearch":
            return _respuesta(TotalDocuments="1", Data=base64.b64encode(listado).decode())
        if ruta == "RecoverXML_V2":
            return _respuesta(Data=base64.b64encode(dte).decode())
        return _respuesta(Data=base64.b64encode(pdf).decode())

    try:
        cliente._llamar = llamar
        recibidos = cliente.buscar_recibidos("11111111-1", date(2026, 11, 1), date(2026, 11, 30))
        assert len(recibidos) == 1
        detalle = cliente.recuperar_detalle("11111111-1", recibidos[0])
        assert detalle["fila"]["neto"] == 900
        assert detalle["items"][0]["desc"] == "Servicio"
        assert detalle["descuentos_globales"] == [{"importe": 100.0}]
        assert cliente.recuperar_pdf("22222222-2", "33", 123) == pdf
        assert llamadas[0][1]["group"] == "R"
        assert llamadas[1][1]["docType"] == "33"
        assert llamadas[2][0] == "RecoverPDF_V2/P/R/22222222-2/33/123"
    finally:
        cliente.close()


def test_sincronizacion_marcada_no_abre_sii_y_conserva_estado_envio():
    motor = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(motor)
    resumen = {"proveedor_rut": "22222222-2", "tipo": "33", "folio": "123",
               "proveedor_nombre": "Proveedor", "total": 1190}
    detalle = {"fila": {"tipo": "33", "folio": 123, "proveedor_rut": "22222222-2",
                         "proveedor_nombre": "Proveedor", "fecha": date(2026, 11, 9),
                         "neto": 1000, "iva": 190, "exento": 0, "total": 1190,
                         "tipo_doc_ref": None, "folio_doc_ref": None},
               "items": [{"desc": "Servicio", "cant": 2, "precio": 500, "subtotal": 1000,
                          "codigo": None, "descuento_pct": None, "descuento_monto": None,
                          "derivado": None, "cuadra": True}],
               "descuentos_globales": [], "observacion": None,
               "xml_original": "<Documento />"}

    class ClienteFalso:
        def buscar_recibidos(self, receptor, desde, hasta):
            assert receptor == "11111111-1"
            assert (desde, hasta) == (date(2026, 11, 1), date(2026, 11, 30))
            return [resumen]

        def recuperar_detalle(self, receptor, documento):
            assert documento is resumen
            return detalle

        def recuperar_pdf(self, *args):
            assert args == ("22222222-2", "33", 123)
            return b"%PDF-1.4\ncontenido de prueba"

        def close(self):
            pass

    with Session(motor, autoflush=False) as db:
        db.add(Empresa(rut="11111111-1", nombre="Empresa de prueba"))
        db.add(EmpresaPerfil(perfil_id="perfil-prueba", empresa_rut="11111111-1"))
        db.add(EmpresasPerfilEstado(perfil_id="perfil-prueba", consultado_at=datetime.now(timezone.utc)))
        db.commit()
        with patch.object(configuracion_sii, "perfil_activo_id", return_value="perfil-prueba"), patch.object(
            configuracion_sii, "detalle", return_value={"rut": "00000000-0"}
        ), patch.object(
            configuracion_sii, "authkey_gdexpress_para_empresa", return_value="CLAVE_FICTICIA"
        ), patch.object(documents, "_cliente_gdexpress", return_value=ClienteFalso()), patch.object(
            documents, "_sii", side_effect=AssertionError("No debe abrir SII")
        ), patch.object(
            documents.limpieza_certificados, "tomar_bloqueo", return_value=SimpleNamespace(release=lambda: None)
        ), patch.object(configuracion_sii, "contexto_finnegans", return_value="catalogo-alterno"), patch(
            "app.equivalencias.aplicar_confirmadas", return_value=0
        ) as aplicar:
            primero = documents.sincronizar(
                empresa="11111111-1", periodo="2026-11", meses=1, con_items=True,
                reprocesar_items=False, descargar_pdf=False, db=db,
            )
            assert primero.documentos_nuevos == 1
            documento = db.scalar(select(Documento))
            assert documento.origen_detalle == "gdexpress"
            assert documento.items[0]["desc"] == "Servicio"
            assert db.query(ProductoSII).count() == 1
            assert db.query(AparicionProductoSII).count() == 1
            aplicar.assert_called_with(db, "catalogo-alterno", "11111111-1")
            assert documento.pdf_disponible and not documento.tiene_pdf
            respuesta_pdf = documents.ver_pdf(documento.id, db)
            assert respuesta_pdf.body.startswith(b"%PDF-")
            assert db.get(Documento, documento.id).tiene_pdf
            documento.estado = EstadoDocumento.ENVIADO
            db.commit()
            segundo = documents.sincronizar(
                empresa="11111111-1", periodo="2026-11", meses=1, con_items=True,
                reprocesar_items=False, descargar_pdf=False, db=db,
            )
            assert segundo.documentos_nuevos == 0
            assert db.scalar(select(Documento)).estado == EstadoDocumento.ENVIADO
            assert db.query(Documento).count() == 1
            assert db.query(ProductoSII).count() == 1
            assert db.query(AparicionProductoSII).count() == 1


def test_empresa_sin_tilde_conserva_la_sincronizacion_sii():
    motor = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(motor)

    class SIIFalso:
        nombre_empresa = "Empresa de prueba"

        def __init__(self, *args, **kwargs):
            pass

        def abrir_sesion(self, **kwargs):
            return "sesion-ficticia"

        def get_rcv(self, periodo, **kwargs):
            assert periodo == "2026-11"
            return [{"tipo": "33", "folio": 456, "proveedor_rut": "33333333-3",
                     "proveedor_nombre": "Proveedor", "fecha": date(2026, 11, 12),
                     "neto": 100, "iva": 19, "exento": 0, "total": 119}]

        def cerrar_sesion(self, session):
            assert session == "sesion-ficticia"

        def close(self):
            pass

    modulo_sii = SimpleNamespace(SIIClient=SIIFalso)
    with Session(motor, autoflush=False) as db:
        db.add(Empresa(rut="11111111-1"))
        db.add(EmpresaPerfil(perfil_id="perfil-prueba", empresa_rut="11111111-1"))
        db.add(EmpresasPerfilEstado(perfil_id="perfil-prueba", consultado_at=datetime.now(timezone.utc)))
        db.commit()
        with patch.object(configuracion_sii, "perfil_activo_id", return_value="perfil-prueba"), patch.object(
            configuracion_sii, "detalle", return_value={"rut": "00000000-0"}
        ), patch.object(
            configuracion_sii, "authkey_gdexpress_para_empresa", return_value=None
        ), patch.object(
            configuracion_sii, "credenciales_sii_activas",
            return_value=("00000000-0", "certificado-ficticio.pfx", "CLAVE_FICTICIA", "perfil-prueba"),
        ), patch.object(documents, "_sin_navegador", return_value=None), patch.object(
            documents, "_sii", return_value=modulo_sii,
        ), patch.object(
            documents, "_cliente_gdexpress", side_effect=AssertionError("No debe usar GDExpress"),
        ), patch.object(
            documents.limpieza_certificados, "tomar_bloqueo", return_value=SimpleNamespace(release=lambda: None)
        ):
            resultado = documents.sincronizar(
                empresa="11111111-1", periodo="2026-11", meses=1, con_items=False,
                reprocesar_items=False, descargar_pdf=False, db=db,
            )
            assert resultado.documentos_nuevos == 1
            assert db.scalar(select(Documento)).origen_detalle is None
