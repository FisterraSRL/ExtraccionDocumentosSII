"""Endpoints que consume el portal (Bandeja SII).

Los nombres y la forma de estas rutas siguen el flujo ya definido en el prototipo:
listar documentos con filtros, sincronizar bajo demanda, y enviar (individual o en
lote, seleccionado por el usuario — el envío nunca es automático, ver requisitos).
"""
from __future__ import annotations

import logging
import os
from contextlib import ExitStack
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field

from app.auth import requiere_sesion
from app import configuracion_sii, limpieza_certificados, usuarios
from app.db import get_db
from app.finnegans.client import (
    FinnegansClient,
    FinnegansAPIError,
    FinnegansConfigError,
    FinnegansMapeoError,
    FinnegansSendResult,
    ajuste_importe_exento,
    referencia_comprobante_repetido,
)
from app.models import (
    CodigoEnvio,
    AsociacionItem,
    DistribucionCentroCosto,
    DescuentoGlobalDocumento,
    DescuentoGlobalLinea,
    Documento,
    Empresa,
    EmpresaPerfil,
    EmpresasPerfilEstado,
    EmpresaOut,
    EmpresaUpdate,
    DocumentoOut,
    ConfirmacionReenvio,
    EnvioLoteResult,
    EnviarLote,
    EnviarResult,
    EstadoDocumento,
    HistorialReenvio,
    ProductoFinnegans,
    SyncResult,
)
from app.config import settings
from app.descuentos import DescuentoNoConciliado, analizar_descuentos, precios_con_iva_incluido
from app.gdexpress import GDExpressClient, GDExpressError

log = logging.getLogger(__name__)


class ConfirmacionLimpiezaFolios(BaseModel):
    perfil_esperado: str
    documentos_esperados: int = Field(ge=1)


def _sii():
    """Importa el cliente del SII recién cuando se lo necesita.

    Importarlo arriba obligaría a tener instalados requests, cryptography, playwright y
    pdfplumber para levantar la API, aunque solo se quiera leer documentos. El despliegue
    en Vercel no los tiene (Chromium no entra en una función serverless), así que el
    import tiene que ser diferido o la aplicación entera no arranca allá.
    """
    from app.sii import client as modulo

    return modulo


def _sin_navegador() -> str | None:
    """Motivo por el cual este entorno no puede sincronizar, o None si sí puede.

    La sincronización necesita lanzar un Chromium real con el certificado digital. En un
    entorno serverless eso no existe, y conviene decirlo con todas las letras en vez de
    fallar con un ImportError incomprensible.
    """
    if os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"):
        return (
            "Este despliegue no puede sincronizar con el SII: la sincronización necesita "
            "abrir un navegador con el certificado digital, y en un entorno serverless "
            "no hay navegador ni disco donde mantener la sesión. Corré la sincronización "
            "desde la máquina que tiene el certificado; los documentos que traiga van a "
            "esta misma base y se ven acá."
        )
    return None

# Todo lo que sirve o modifica datos de clientes exige sesión. El login y la versión
# viven en main.py justamente porque tienen que ser accesibles sin estar autenticado.
router = APIRouter(
    prefix="/api", tags=["documentos"], dependencies=[Depends(requiere_sesion)]
)


@router.get("/documents", response_model=list[DocumentoOut])
def listar_documentos(
    empresa: str | None = None,
    estado: EstadoDocumento | None = None,
    tipo: str | None = None,
    q: str | None = None,
    db: Session = Depends(get_db),
):
    stmt = select(Documento)
    ruts_perfil = _ruts_empresas_perfil(db)
    if ruts_perfil is not None:
        stmt = stmt.where(Documento.empresa_rut.in_(ruts_perfil))
    elif usuarios.principal_actual().id is not None:
        stmt = stmt.where(Documento.id == -1)
    if empresa:
        stmt = stmt.where(Documento.empresa_rut == empresa)
    if estado:
        stmt = stmt.where(Documento.estado == estado)
    if tipo:
        stmt = stmt.where(Documento.tipo == tipo)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            (Documento.proveedor_nombre.ilike(like))
            | (Documento.proveedor_rut.ilike(like))
        )
    documentos = db.execute(stmt.order_by(Documento.fecha.desc())).scalars().all()
    descuentos = {
        fila.documento_id: fila.importe
        for fila in db.execute(select(DescuentoGlobalDocumento)).scalars()
    }
    for documento in documentos:
        documento.descuento_global = descuentos.get(documento.id)
    return documentos


def _ruts_empresas_perfil(db: Session) -> list[str] | None:
    """None conserva la lista anterior hasta la primera consulta por perfil."""
    try:
        principal = usuarios.principal_actual()
        perfil = (usuarios.exigir_perfil(principal, db) if principal.id is not None
                  else configuracion_sii.perfil_activo_id())
    except configuracion_sii.ConfiguracionSIIError:
        return [] if usuarios.principal_actual().id is not None else None
    if not perfil:
        return None
    if db.get(EmpresasPerfilEstado, perfil):
        return usuarios.ruts_sii_permitidos(usuarios.principal_actual(), db, perfil)
    # Ya existe al menos un perfil consultado: uno nuevo no debe heredar sus empresas.
    if db.execute(select(EmpresasPerfilEstado.perfil_id).limit(1)).first():
        return []
    return [] if usuarios.principal_actual().id is not None else None


def _exigir_documento_permitido(db: Session, documento: Documento) -> None:
    ruts = _ruts_empresas_perfil(db)
    if ruts is not None and documento.empresa_rut not in ruts:
        raise HTTPException(status_code=403, detail="El documento no pertenece al certificado seleccionado.")
    if ruts is None and usuarios.principal_actual().id is not None:
        raise HTTPException(status_code=403, detail="Seleccioná un certificado antes de consultar documentos.")


@router.post("/empresas/{rut}/limpiar-folios")
def limpiar_folios(rut: str, confirmacion: ConfirmacionLimpiezaFolios,
                   db: Session = Depends(get_db)):
    """Borra las copias locales pendientes y con error de la empresa seleccionada."""
    principal = usuarios.principal_actual()
    perfil = usuarios.exigir_perfil(principal, db)
    if perfil != confirmacion.perfil_esperado:
        raise HTTPException(status_code=409, detail="Cambió el certificado activo. Volvé a confirmar la limpieza.")
    rut = _norm_rut(rut)
    if rut not in usuarios.ruts_sii_permitidos(principal, db, perfil):
        raise HTTPException(status_code=403, detail="La empresa no está autorizada para este certificado.")

    perfiles = db.scalars(select(EmpresaPerfil.perfil_id).where(EmpresaPerfil.empresa_rut == rut))
    # Los documentos se comparten entre perfiles que tienen acceso a la misma empresa.
    perfiles_empresa = sorted(set(perfiles) | {perfil})
    db.rollback()
    with ExitStack() as bloqueo:
        try:
            for perfil_empresa in perfiles_empresa:
                bloqueo.callback(limpieza_certificados.tomar_bloqueo(perfil_empresa).release)
        except limpieza_certificados.OperacionPerfilEnCurso as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        ids = select(Documento.id).where(
            Documento.empresa_rut == rut,
            Documento.estado.in_((EstadoDocumento.PENDIENTE, EstadoDocumento.ERROR)),
        )
        cantidad = db.scalar(select(func.count()).select_from(ids.subquery()))
        if cantidad != confirmacion.documentos_esperados:
            raise HTTPException(status_code=409, detail="Cambió la cantidad de folios. Revisá la bandeja y volvé a confirmar.")
        eliminados = limpieza_certificados.borrar_documentos(db, ids)
        if eliminados != cantidad:
            db.rollback()
            raise HTTPException(status_code=409, detail="Los folios cambiaron durante la limpieza. Volvé a intentar.")
        db.commit()
    return {"eliminados": eliminados}


@router.get("/empresas", response_model=list[EmpresaOut])
def listar_empresas(db: Session = Depends(get_db)):
    """Empresas representadas, con cuántos documentos tiene cada una en la bandeja.

    Se ordenan poniendo primero las que ya tienen nombre, para que las empresas con las
    que se trabaja de verdad queden arriba y no perdidas entre 55 RUT sueltos.
    """
    conteos = dict(
        db.execute(
            select(Documento.empresa_rut, func.count()).group_by(Documento.empresa_rut)
        ).all()
    )
    pendientes = dict(
        db.execute(
            select(Documento.empresa_rut, func.count())
            .where(Documento.estado == EstadoDocumento.PENDIENTE)
            .group_by(Documento.empresa_rut)
        ).all()
    )
    ruts_perfil = _ruts_empresas_perfil(db)
    autorizadas = set(ruts_perfil) if ruts_perfil is not None else None
    try:
        principal = usuarios.principal_actual()
        perfil_actual = (usuarios.exigir_perfil(principal, db) if principal.id is not None
                         else configuracion_sii.perfil_activo_id())
    except configuracion_sii.ConfiguracionSIIError:
        perfil_actual = None
    portales_perfil = (
        {fila.empresa_rut: fila.en_portal_fe for fila in db.execute(
            select(EmpresaPerfil).where(EmpresaPerfil.perfil_id == perfil_actual)
        ).scalars()}
        if autorizadas is not None else {}
    )
    try:
        gdexpress_perfil = configuracion_sii.estado_gdexpress(perfil_actual) if perfil_actual else {}
    except configuracion_sii.ConfiguracionSIIError:
        gdexpress_perfil = {}
    finnegans_empresas = (
        configuracion_sii.estado_finnegans_empresas(perfil_actual) if perfil_actual else {}
    )
    salida = [
        EmpresaOut(
            rut=e.rut,
            nombre=e.nombre,
            nombre_mostrado=e.nombre_mostrado,
            autorizada=True if autorizadas is not None else e.autorizada,
            en_portal_fe=portales_perfil.get(e.rut) if autorizadas is not None else e.en_portal_fe,
            usa_gdexpress=gdexpress_perfil.get(e.rut, {}).get("usa_gdexpress", False),
            usa_otra_base_finnegans=finnegans_empresas.get(e.rut, {}).get("usa_otra_base_finnegans", False),
            ultima_sincronizacion=e.ultima_sincronizacion,
            documentos=conteos.get(e.rut, 0),
            pendientes=pendientes.get(e.rut, 0),
        )
        for e in db.execute(select(Empresa)).scalars().all()
        if autorizadas is None or e.rut in autorizadas
    ]
    salida.sort(key=lambda e: (e.nombre is None, (e.nombre or e.rut).lower()))
    return salida


@router.patch("/empresas/{rut}", response_model=EmpresaOut)
def nombrar_empresa(rut: str, datos: EmpresaUpdate, db: Session = Depends(get_db)):
    """Pone el nombre con el que el usuario conoce a la empresa.

    Hace falta porque el SII lista las empresas representadas solo por RUT: su campo de
    razón social viene vacío para todas. Sin esto, elegir entre 55 RUT es impracticable.
    """
    empresa = db.get(Empresa, rut)
    if not empresa:
        raise HTTPException(status_code=404, detail=f"No hay una empresa con RUT {rut}.")
    ruts_permitidos = _ruts_empresas_perfil(db)
    if ruts_permitidos is not None and rut not in ruts_permitidos:
        raise HTTPException(status_code=403, detail="La empresa no pertenece al certificado seleccionado.")
    empresa.nombre = datos.nombre.strip() or None
    db.commit()
    # Se devuelve la fila tal como la arma el listado, para no tener dos formas de
    # construir un EmpresaOut que puedan divergir (ya pasó: faltaba `pendientes`).
    return next(e for e in listar_empresas(db) if e.rut == rut)


@router.post("/empresas/refrescar", response_model=list[EmpresaOut])
def refrescar_empresas(db: Session = Depends(get_db)):
    try:
        perfil = configuracion_sii.perfil_activo_id()
    except configuracion_sii.ConfiguracionSIIError:
        return _refrescar_empresas(db)
    try:
        candado = limpieza_certificados.tomar_bloqueo(perfil)
    except limpieza_certificados.OperacionPerfilEnCurso as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    try:
        return _refrescar_empresas(db)
    finally:
        candado.release()


def _refrescar_empresas(db: Session):
    """Trae del SII la lista de empresas que este certificado puede consultar.

    Las que el SII ya no lista se marcan `autorizada=False` en vez de borrarse, para no
    perder los documentos que se les sincronizaron antes. Los nombres puestos a mano se
    conservan siempre.
    """
    motivo = _sin_navegador()
    if motivo:
        raise HTTPException(status_code=501, detail=motivo)
    try:
        rut, cert_path, password, perfil_consultado = configuracion_sii.credenciales_sii_activas()
    except configuracion_sii.ConfiguracionSIIError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    sii = _sii()
    client = sii.SIIClient(rut, cert_path, password, perfil=perfil_consultado)
    try:
        session = client.abrir_sesion(headless=True)
        try:
            ruts = client.get_empresas(session=session)
            if not ruts:
                raise sii.SIIRCVError(
                    "El Registro de Compras y Ventas no mostró empresas autorizadas; "
                    "la lista anterior se conserva."
                )
            nombradas = client.get_empresas_con_nombre(session=session)
        finally:
            client.cerrar_sesion(session)
    except sii.SIIBloqueadoError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except sii.SIIConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except sii.SIIAuthenticationError as exc:
        raise HTTPException(
            status_code=502, detail=f"No se pudo iniciar sesión en el SII: {exc}"
        ) from exc
    except sii.SIIRCVError as exc:
        raise HTTPException(status_code=502, detail=f"No se pudieron consultar las empresas del SII: {exc}") from exc
    finally:
        client.close()

    if configuracion_sii.perfil_activo_id() != perfil_consultado:
        raise HTTPException(
            status_code=409,
            detail="El certificado activo cambió durante la consulta. Volvé a seleccionar el certificado.",
        )

    conocidas = {e.rut: e for e in db.execute(select(Empresa)).scalars().all()}
    for r in ruts:
        if r not in conocidas:
            nueva = Empresa(rut=r, autorizada=True)
            db.add(nueva)
            conocidas[r] = nueva
    for r, empresa in conocidas.items():
        empresa.autorizada = r in ruts

    # El RCV no da razones sociales, pero el Portal de Facturación Electrónica sí.
    # Es una lista más corta (solo las empresas registradas en ese portal), así que
    # completa los nombres que puede y el resto queda para ponerlos a mano.
    en_fe = {e["rut"] for e in nombradas}
    for e in nombradas:
        empresa = conocidas.get(e["rut"])
        if empresa is None:
            empresa = Empresa(rut=e["rut"], autorizada=True)
            db.add(empresa)
            conocidas[e["rut"]] = empresa
        if e["nombre"] and not empresa.nombre:
            empresa.nombre = e["nombre"]
    for r, empresa in conocidas.items():
        empresa.en_portal_fe = r in en_fe
    if perfil_consultado:
        perfil = perfil_consultado
        db.execute(delete(EmpresaPerfil).where(EmpresaPerfil.perfil_id == perfil))
        for rut_empresa in ruts:
            db.add(EmpresaPerfil(
                perfil_id=perfil, empresa_rut=rut_empresa,
                en_portal_fe=rut_empresa in en_fe,
            ))
        db.merge(EmpresasPerfilEstado(
            perfil_id=perfil, consultado_at=datetime.now(timezone.utc),
        ))
    db.commit()
    return listar_empresas(db)


@router.post("/empresas/asegurar", response_model=list[EmpresaOut])
def asegurar_empresas_perfil(db: Session = Depends(get_db)):
    """Carga el perfil nuevo desde el SII una vez; después reutiliza su lista guardada."""
    try:
        perfil = configuracion_sii.perfil_activo_id()
    except configuracion_sii.ConfiguracionSIIError:
        perfil = None
    if perfil and db.get(EmpresasPerfilEstado, perfil):
        tiene_empresas = db.execute(
            select(EmpresaPerfil.empresa_rut).where(EmpresaPerfil.perfil_id == perfil).limit(1)
        ).first()
        if tiene_empresas:
            return listar_empresas(db)
        # Versiones anteriores podían marcar como consultada una lista vacía
        # cuando Angular todavía no había terminado de inicializar el RCV.
    return refrescar_empresas(db)


@router.get("/documents/{documento_id}/pdf")
def ver_pdf(documento_id: int, db: Session = Depends(get_db)):
    """Devuelve el PDF guardado o lo recupera desde SII/GDExpress según su origen.

    Se sirve desde la base y no desde el SII: así funciona aunque no haya sesión con el
    SII —que es el caso del despliegue en la nube— y no se le pide el mismo archivo una
    y otra vez.
    """
    documento = db.get(Documento, documento_id)
    if not documento:
        raise HTTPException(status_code=404, detail="Documento no encontrado.")
    _exigir_documento_permitido(db, documento)

    contenido = documento.pdf_contenido
    if contenido is None:
        contenido = (_traer_pdf_gdexpress(db, documento) if documento.origen_detalle == "gdexpress"
                     else _traer_pdf_del_sii(db, documento))

    nombre = f"{documento.tipo}-{documento.folio}-{documento.proveedor_rut}.pdf"
    return Response(
        content=contenido,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{nombre}"'},
    )


def _traer_pdf_del_sii(db: Session, documento: Documento) -> bytes:
    """Va a buscar el PDF al SII en el momento y, salvo que se pida lo contrario, lo deja
    guardado para la próxima vez.

    Es el modo por defecto: así solo ocupan espacio en la base los documentos que a
    alguien le interesó abrir, en vez de los ~170 KB de cada uno de los miles que hay.
    """
    if not documento.pdf_codigo:
        raise HTTPException(
            status_code=404,
            detail=("El SII no publica el PDF de este documento: no aparece en el Portal "
                    "de Facturación Electrónica."),
        )

    motivo = _sin_navegador()
    if motivo:
        raise HTTPException(
            status_code=501,
            detail=("El PDF de este documento no está guardado y este despliegue no puede "
                    f"ir a buscarlo. {motivo}"),
        )

    try:
        rut, cert_path, password, perfil = configuracion_sii.credenciales_sii_activas()
    except configuracion_sii.ConfiguracionSIIError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    sii = _sii()
    client = sii.SIIClient(rut, cert_path, password, perfil=perfil)
    try:
        session = client.abrir_sesion(headless=True)
        page, context, browser, playwright = session
        try:
            client._entrar_portal_fe(page, documento.empresa_rut)
            contenido = client.get_pdf_documento(documento.pdf_codigo, session)
        finally:
            client.cerrar_sesion(session)
    except sii.SIIBloqueadoError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("No se pudo traer el PDF del documento %s", documento.id)
        raise HTTPException(
            status_code=502,
            detail=f"No se pudo traer el PDF desde el SII: {type(exc).__name__}: {str(exc)[:160]}",
        ) from exc
    finally:
        client.close()

    if settings.guardar_pdf_al_verlo:
        documento.pdf_contenido = contenido
        db.commit()
    return contenido


def _cliente_gdexpress(perfil: str, rut_empresa: str) -> GDExpressClient:
    try:
        conexion = configuracion_sii.conexion_gdexpress_para_empresa(perfil, rut_empresa)
    except (configuracion_sii.ConfiguracionSIIError, GDExpressError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if conexion is None:
        raise HTTPException(status_code=409, detail="GDExpress ya no está activado para esta empresa.")
    try:
        return GDExpressClient(conexion["url"], conexion["auth_key"],
                               permitir_http=conexion["permitir_http"])
    except GDExpressError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _traer_pdf_gdexpress(db: Session, documento: Documento) -> bytes:
    try:
        perfil = configuracion_sii.perfil_activo_id()
    except configuracion_sii.ConfiguracionSIIError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    cliente = _cliente_gdexpress(perfil, documento.empresa_rut)
    try:
        contenido = cliente.recuperar_pdf(documento.proveedor_rut, documento.tipo, documento.folio)
    except GDExpressError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        cliente.close()
    if settings.guardar_pdf_al_verlo:
        documento.pdf_contenido = contenido
        db.commit()
    return contenido


@router.post("/sync", response_model=SyncResult)
def sincronizar(
    empresa: str | None = None,
    periodo: str | None = None,
    meses: int = 3,
    con_items: bool = True,
    reprocesar_items: bool = False,
    descargar_pdf: bool = False,
    db: Session = Depends(get_db),
):
    """Sincroniza cada empresa desde el SII o GDExpress según su configuración.

    Sin parámetros sincroniza los últimos `meses` períodos terminando en el actual —
    el caso normal al apretar "Sincronizar" en el portal. Con `periodo` ("AAAA-MM")
    sincroniza solo ese.

    La sincronización es idempotente: la clave natural es (tipo, folio, proveedor_rut),
    así que volver a correrla actualiza los montos de un documento ya conocido en vez de
    duplicarlo, y nunca pisa su estado de envío a Finnegans.

    Las empresas GDExpress usan sus documentos recibidos, XML y PDF; las demás
    conservan el flujo RCV + Portal FE del SII.
    """
    try:
        perfil = configuracion_sii.perfil_activo_id()
        rut = configuracion_sii.detalle(perfil)["rut"]
    except configuracion_sii.ConfiguracionSIIError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    periodos = [periodo] if periodo else _ultimos_periodos(meses)
    objetivos = _empresas_a_sincronizar(db, empresa, rut)
    gd_objetivos = []
    sii_objetivos = []
    for rut_objetivo in objetivos:
        try:
            clave = configuracion_sii.authkey_gdexpress_para_empresa(perfil, rut_objetivo)
        except configuracion_sii.ConfiguracionSIIError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        (gd_objetivos if clave else sii_objetivos).append(rut_objetivo)
    if sii_objetivos:
        motivo = _sin_navegador()
        if motivo:
            raise HTTPException(status_code=501, detail=motivo)

    nuevos = actualizados = 0
    sii = client = None
    try:
        candado_perfil = limpieza_certificados.tomar_bloqueo(perfil)
    except limpieza_certificados.OperacionPerfilEnCurso as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    try:
        for rut_objetivo in gd_objetivos:
            agregados, conocidos = _sincronizar_gdexpress(
                db, perfil, rut_objetivo, periodos, con_items, reprocesar_items, descargar_pdf,
            )
            nuevos += agregados
            actualizados += conocidos
            db.commit()

        if sii_objetivos:
            try:
                rut_cert, cert_path, password, perfil_cert = configuracion_sii.credenciales_sii_activas()
            except configuracion_sii.ConfiguracionSIIError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if perfil_cert != perfil:
                raise HTTPException(status_code=409, detail="El certificado activo cambió durante la sincronización.")
            sii = _sii()
            client = sii.SIIClient(rut_cert, cert_path, password, perfil=perfil)
            # Un solo login para las empresas SII: el portal limita la frecuencia.
            session = client.abrir_sesion(headless=True)
            try:
                for rut_objetivo in sii_objetivos:
                    client.nombre_empresa = None
                    for p in periodos:
                        for fila in client.get_rcv(p, rut_empresa=rut_objetivo, session=session):
                            if _guardar_documento(db, fila, rut_objetivo):
                                nuevos += 1
                            else:
                                actualizados += 1
                    _registrar_empresa(db, rut_objetivo, client.nombre_empresa)
                    if con_items:
                        _completar_items(
                            db, client, session, rut_objetivo, periodos,
                            reprocesar=reprocesar_items,
                            descargar_pdf=descargar_pdf,
                        )
                    # También retira las apariciones antiguas si un folio pasó de GDExpress al SII.
                    from app.equivalencias import aplicar_confirmadas, registrar_documentos
                    db.flush()
                    registrar_documentos(db, rut_objetivo)
                    if con_items:
                        aplicar_confirmadas(
                            db, configuracion_sii.contexto_finnegans(perfil, rut_objetivo), rut_objetivo,
                        )
                    # Si una empresa falla, las anteriores ya quedaron guardadas.
                    db.commit()
            finally:
                client.cerrar_sesion(session)
    except HTTPException:
        db.rollback()
        raise
    except GDExpressError as exc:
        db.rollback()
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except NotImplementedError as exc:
        db.rollback()
        raise HTTPException(status_code=501, detail=str(exc)) from exc
    except Exception as exc:
        if sii is not None:
            if isinstance(exc, sii.SIIBloqueadoError):
                db.rollback()
                raise HTTPException(status_code=429, detail=str(exc)) from exc
            if isinstance(exc, sii.SIIConnectionError):
                db.rollback()
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if isinstance(exc, sii.SIIAuthenticationError):
                db.rollback()
                raise HTTPException(status_code=502, detail=f"No se pudo iniciar sesión en el SII: {exc}") from exc
            if isinstance(exc, sii.SIIRCVError):
                db.rollback()
                raise HTTPException(status_code=502, detail=f"El SII rechazó la consulta: {exc}") from exc
        # Cualquier otra cosa (el navegador que se cae, el SII que expira) no debe salir
        # como un 500 opaco: se informa el motivo y se conserva lo ya confirmado.
        db.rollback()
        log.exception("Falló la sincronización de %s", objetivos)
        raise HTTPException(
            status_code=502,
            detail=(f"La sincronización se interrumpió: {type(exc).__name__}: "
                    f"{str(exc)[:200]}. Lo que alcanzó a traerse quedó guardado; "
                    "volvé a sincronizar para continuar."),
        ) from exc
    finally:
        try:
            if client is not None:
                client.close()
        finally:
            candado_perfil.release()

    filtro = select(func.count()).select_from(Documento)
    if len(objetivos) == 1:
        filtro = filtro.where(Documento.empresa_rut == objetivos[0])
    total = db.scalar(filtro) or 0

    rango = periodos[0] if len(periodos) == 1 else f"{periodos[-1]} a {periodos[0]}"
    quien = f"{len(objetivos)} empresas" if len(objetivos) > 1 else _nombre_de(db, objetivos[0])
    return SyncResult(
        documentos_nuevos=nuevos,
        documentos_totales=total,
        mensaje=(
            f"{quien}, período {rango}: {nuevos} documentos nuevos, "
            f"{actualizados} ya conocidos. {total} en la bandeja."
        ),
    )


def _empresas_a_sincronizar(db: Session, empresa: str | None, rut_certificado: str) -> list[str]:
    """Resuelve qué empresas sincronizar: una, todas las autorizadas, o la del certificado."""
    if empresa == "todas":
        ruts = _ruts_empresas_perfil(db)
        if ruts is None:
            ruts = list(db.execute(
                select(Empresa.rut).where(Empresa.autorizada.is_(True)).order_by(Empresa.rut)
            ).scalars())
        if not ruts:
            raise HTTPException(
                status_code=409,
                detail=(
                    "No hay empresas registradas todavía. Usá POST /api/empresas/refrescar "
                    "para traer del SII la lista de empresas representadas."
                ),
            )
        return list(ruts)
    elegido = empresa or rut_certificado.replace(".", "")
    ruts = _ruts_empresas_perfil(db)
    if ruts is not None and elegido not in ruts:
        raise HTTPException(status_code=403, detail="No podés sincronizar una empresa ajena al certificado seleccionado.")
    return [elegido]


def _nombre_de(db: Session, rut: str) -> str:
    empresa = db.get(Empresa, rut)
    return empresa.nombre_mostrado if empresa else rut


def _rango_gdexpress(periodos: list[str]) -> tuple[date, date]:
    """GDExpress filtra por fecha de recepción; el RCV agrupa por período."""
    inicios = []
    finales = []
    for periodo in periodos:
        try:
            inicio = date.fromisoformat(f"{periodo}-01")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="El período debe tener formato AAAA-MM.") from exc
        anho, mes = inicio.year, inicio.month
        siguiente = date(anho + (mes == 12), mes % 12 + 1, 1)
        inicios.append(inicio)
        finales.append(date.fromordinal(siguiente.toordinal() - 1))
    return min(inicios), max(finales)


def _guardar_descuentos_globales(db: Session, documento: Documento,
                                 lineas: list[dict], total: float | None = None) -> None:
    importe = total if total is not None else sum(linea["importe"] for linea in lineas)
    registro = db.get(DescuentoGlobalDocumento, documento.id)
    if importe > 0:
        if registro is None:
            db.add(DescuentoGlobalDocumento(documento_id=documento.id, importe=importe))
        else:
            registro.importe = importe
    elif registro is not None:
        db.delete(registro)
    anteriores = {
        linea.indice: linea for linea in db.scalars(select(DescuentoGlobalLinea).where(
            DescuentoGlobalLinea.documento_id == documento.id,
        ))
    }
    for indice, origen in enumerate(lineas):
        linea = anteriores.pop(indice, None)
        if linea is None:
            linea = DescuentoGlobalLinea(documento_id=documento.id, indice=indice)
            db.add(linea)
        linea.importe = origen["importe"]
    for sobrante in anteriores.values():
        db.delete(sobrante)


def _sincronizar_gdexpress(db: Session, perfil: str, rut_empresa: str,
                           periodos: list[str], con_items: bool,
                           reprocesar: bool, descargar_pdf: bool) -> tuple[int, int]:
    cliente = _cliente_gdexpress(perfil, rut_empresa)
    nuevos = actualizados = 0
    try:
        desde, hasta = _rango_gdexpress(periodos)
        for resumen in cliente.buscar_recibidos(rut_empresa, desde, hasta):
            existente = db.scalar(select(Documento).where(
                Documento.empresa_rut == rut_empresa,
                Documento.tipo == resumen["tipo"],
                Documento.folio == int(resumen["folio"]),
                Documento.proveedor_rut == resumen["proveedor_rut"],
            ))
            if (existente and existente.origen_detalle == "gdexpress" and not reprocesar
                    and (not con_items or existente.items is not None)
                    and resumen["total"] is not None and abs(existente.total - resumen["total"]) <= 1):
                actualizados += 1
                if ((settings.guardar_pdf_al_sincronizar or descargar_pdf)
                        and existente.pdf_contenido is None):
                    existente.pdf_contenido = cliente.recuperar_pdf(
                        existente.proveedor_rut, existente.tipo, existente.folio,
                    )
                continue
            detalle = cliente.recuperar_detalle(rut_empresa, resumen)
            fila = detalle["fila"]
            es_nuevo = _guardar_documento(db, fila, rut_empresa)
            nuevos += int(es_nuevo)
            actualizados += int(not es_nuevo)
            db.flush()
            documento = db.scalar(select(Documento).where(
                Documento.empresa_rut == rut_empresa,
                Documento.tipo == fila["tipo"],
                Documento.folio == fila["folio"],
                Documento.proveedor_rut == fila["proveedor_rut"],
            ))
            anterior = documento.origen_detalle
            if anterior != "gdexpress":
                documento.pdf_codigo = None
                documento.pdf_contenido = None
            documento.xml_original = detalle["xml_original"]
            if con_items and (reprocesar or documento.items is None or anterior != "gdexpress"):
                documento.items = detalle["items"] or None
                observaciones = [detalle["observacion"]] if detalle["observacion"] else []
                if not detalle["items"]:
                    observaciones.append("El XML de GDExpress no contiene ítems.")
                elif any(item["cuadra"] is False for item in detalle["items"]):
                    observaciones.append("Hay ítems cuyo precio por cantidad no coincide con el subtotal del XML.")
                documento.items_observacion = " ".join(observaciones) or None
                _guardar_descuentos_globales(db, documento, detalle["descuentos_globales"])
            if (settings.guardar_pdf_al_sincronizar or descargar_pdf) and documento.pdf_contenido is None:
                documento.pdf_contenido = cliente.recuperar_pdf(
                    documento.proveedor_rut, documento.tipo, documento.folio,
                )
        _registrar_empresa(db, rut_empresa, None)
        if con_items:
            from app.equivalencias import aplicar_confirmadas, registrar_documentos
            db.flush()
            registrar_documentos(db, rut_empresa)
            aplicar_confirmadas(
                db, configuracion_sii.contexto_finnegans(perfil, rut_empresa), rut_empresa,
            )
        return nuevos, actualizados
    finally:
        cliente.close()


def _completar_items(
    db: Session,
    client,
    session,
    rut_empresa: str,
    periodos: list[str],
    reprocesar: bool = False,
    descargar_pdf: bool = False,
) -> None:
    """Completa el detalle de ítems leyendo el PDF de cada documento en el Portal FE.

    El RCV no publica los ítems, pero el Portal de Facturación Electrónica sí ofrece la
    representación impresa de cada documento recibido, y ese PDF lo genera el SII a
    partir del XML que guarda. Acá se cruzan las dos fuentes: el RCV da las cabeceras y
    el portal, el desglose.

    Es best-effort a propósito: una empresa puede no estar habilitada en ese portal, un
    documento puede no estar en la grilla, o un PDF puede no parsearse. Nada de eso debe
    tumbar la sincronización, que ya trajo las cabeceras — se deja el documento sin
    ítems y se sigue.
    """
    # La sesión es autoflush=False, así que los documentos recién agregados por la
    # sincronización todavía no son visibles para un SELECT. Sin este flush solo se
    # enriquecen los que ya estaban en la base de una corrida anterior, que es
    # exactamente el síntoma que apareció: una empresa nueva quedaba sin ningún ítem.
    db.flush()
    if reprocesar:
        # Se relee el PDF también de los documentos que ya tienen desglose pero incompleto
        # o que no pasa el control cantidad x precio = subtotal. Sirve para recuperar
        # documentos guardados con una versión anterior del parser.
        candidatos = db.execute(
            select(Documento).where(Documento.empresa_rut == rut_empresa)
        ).scalars().all()
        pendientes = [d for d in candidatos if _necesita_items(d)]
    else:
        pendientes = db.execute(
            select(Documento).where(
                Documento.empresa_rut == rut_empresa,
                Documento.items.is_(None),
            )
        ).scalars().all()

    if descargar_pdf:
        # Documentos a los que ya se les leyó el desglose pero de los que no se guardó
        # el archivo (se sincronizaron antes de que el portal pudiera mostrarlo).
        ya = {d.id for d in pendientes}
        faltan_pdf = db.execute(
            select(Documento).where(
                Documento.empresa_rut == rut_empresa,
                Documento.pdf_codigo.isnot(None),
                Documento.pdf_contenido.is_(None),
            )
        ).scalars().all()
        pendientes = list(pendientes) + [d for d in faltan_pdf if d.id not in ya]
    if not pendientes:
        return

    # Un rango que cubra los períodos sincronizados, con margen: el período tributario
    # del RCV agrupa por recepción y la grilla del portal filtra por emisión, así que
    # las fechas no calzan exactamente.
    mas_viejo = min(periodos)
    anho, mes = int(mas_viejo[:4]), int(mas_viejo[5:7])
    mes -= 1
    if mes == 0:
        mes, anho = 12, anho - 1
    desde = f"{anho:04d}-{mes:02d}-01"
    hasta = date.today().isoformat()

    sii = _sii()
    empresa = db.get(Empresa, rut_empresa)
    try:
        recibidos = client.listar_recibidos_portal(
            rut_empresa, desde=desde, hasta=hasta, session=session
        )
    except sii.SIIPortalFEError as exc:
        # La empresa no está en el Portal de Facturación: no hay PDF que leer. Se deja
        # anotado para que el portal pueda explicarlo en vez de mostrar filas mudas.
        log.info("Sin detalle de ítems para %s: %s", rut_empresa, exc)
        if empresa:
            empresa.en_portal_fe = False
        return
    except Exception:
        # Best-effort: la sincronización ya trajo las cabeceras y no debe caerse por
        # esto, pero el motivo tiene que quedar en el log y no desaparecer.
        log.exception("Falló el listado del Portal FE para %s", rut_empresa)
        return

    if empresa:
        empresa.en_portal_fe = True
    filas_por_emisor_folio = {
        (_norm_rut(r["rut_emisor"]), str(r["folio"]).strip()): r for r in recibidos
    }

    for documento in pendientes:
        # Si ya se sabe el código del PDF de una vez anterior, se usa directamente: la
        # grilla filtra por fecha de emisión y hay documentos que quedan fuera de la
        # ventana consultada, con lo cual un reproceso nunca los alcanzaría.
        fila = filas_por_emisor_folio.get((_norm_rut(documento.proveedor_rut), str(documento.folio)))
        codigo = documento.pdf_codigo or (fila["codigo"] if fila else None)
        if not codigo:
            continue
        try:
            pdf = client.get_pdf_documento(codigo, session)
            detalle = client.extraer_detalle_pdf(pdf)
        except Exception:
            log.warning(
                "No se pudo leer el PDF del documento %s (folio %s de %s)",
                codigo, documento.folio, documento.proveedor_rut, exc_info=True,
            )
            continue
        if documento.origen_detalle == "gdexpress":
            documento.pdf_contenido = None
            documento.xml_original = None
        documento.pdf_codigo = codigo
        if settings.guardar_pdf_al_sincronizar or descargar_pdf:
            documento.pdf_contenido = pdf
        if not detalle.items:
            continue
        documento.items = [i.como_dict() for i in detalle.items]
        documento.items_observacion = None if detalle.cuadra else detalle.observacion
        descuento = detalle.totales.get("descuento_global")
        _guardar_descuentos_globales(db, documento, detalle.descuentos_globales, descuento)


def _necesita_items(documento: Documento) -> bool:
    """¿Al desglose de este documento le falta algo que valga la pena volver a leer?"""
    if not documento.items:
        return True
    for item in documento.items:
        if item.get("cant") is None or item.get("precio") is None:
            return True
        if item.get("cuadra") is False:
            return True
        # Guardado por una versión del parser anterior al control: no trae el campo.
        if "cuadra" not in item:
            return True
    return False


def _norm_rut(rut: str) -> str:
    return (rut or "").replace(".", "").replace(" ", "").upper()


def _registrar_empresa(db: Session, rut: str, nombre: str | None) -> None:
    """Deja constancia de la empresa sincronizada y de cuándo fue.

    El nombre solo se escribe si todavía no había uno: un nombre puesto a mano por el
    usuario manda sobre la razón social que se lea del SII.
    """
    empresa = db.get(Empresa, rut)
    if not empresa:
        empresa = Empresa(rut=rut, autorizada=True)
        db.add(empresa)
    if nombre and not empresa.nombre:
        empresa.nombre = nombre
    empresa.ultima_sincronizacion = datetime.now(timezone.utc)


def _ultimos_periodos(cantidad: int) -> list[str]:
    """['2026-09', '2026-08', '2026-07'] para cantidad=3, del más reciente al más viejo."""
    hoy = date.today()
    periodos = []
    anho, mes = hoy.year, hoy.month
    for _ in range(max(1, cantidad)):
        periodos.append(f"{anho:04d}-{mes:02d}")
        mes -= 1
        if mes == 0:
            mes, anho = 12, anho - 1
    return periodos


def _guardar_documento(db: Session, fila: dict, empresa_rut: str) -> bool:
    """Inserta o actualiza un documento del RCV. Devuelve True si era nuevo.

    Sobre un documento ya existente solo refresca los datos que vienen del SII; no toca
    estado, fecha_envio, finnegans_id ni error_detalle — esos son del ciclo de envío y
    resincronizar no debe perderlos.
    """
    existente = db.execute(
        select(Documento).where(
            Documento.empresa_rut == empresa_rut,
            Documento.tipo == fila["tipo"],
            Documento.folio == fila["folio"],
            Documento.proveedor_rut == fila["proveedor_rut"],
        )
    ).scalar_one_or_none()

    campos = {
        "proveedor_nombre": fila["proveedor_nombre"],
        "fecha": fila["fecha"],
        "neto": fila.get("neto"),
        "iva": fila.get("iva"),
        "exento": fila.get("exento"),
        "total": fila.get("total") or 0,
        "tipo_doc_ref": str(fila["tipo_doc_ref"]) if fila.get("tipo_doc_ref") else None,
        "folio_doc_ref": fila.get("folio_doc_ref"),
    }

    if existente:
        if (existente.origen_detalle == "gdexpress"
                and existente.estado in (EstadoDocumento.PENDIENTE, EstadoDocumento.ERROR)):
            # El RCV ya confirmó este folio. Su detalle deberá venir del Portal FE.
            existente.xml_original = None
            existente.pdf_contenido = None
            existente.pdf_codigo = None
            existente.items = None
            existente.items_observacion = None
            _guardar_descuentos_globales(db, existente, [])
        for k, v in campos.items():
            setattr(existente, k, v)
        return False

    db.add(Documento(
        empresa_rut=empresa_rut, tipo=fila["tipo"], folio=fila["folio"],
        proveedor_rut=fila["proveedor_rut"], estado=EstadoDocumento.PENDIENTE, **campos,
    ))
    return True


def _cliente_finnegans(perfil_esperado: str | None = None,
                       empresa_rut: str | None = None) -> FinnegansClient:
    # Import tardío: la API de lectura en serverless no instala cryptography.
    from app import configuracion_sii

    try:
        perfil, client_id, client_secret = (
            configuracion_sii.credenciales_finnegans_para_perfil(perfil_esperado)
            if perfil_esperado else configuracion_sii.credenciales_finnegans_activas()
        )
        if empresa_rut:
            perfil, client_id, client_secret = configuracion_sii.credenciales_finnegans_para_empresa(
                perfil, empresa_rut
            )
        return FinnegansClient(perfil, client_id, client_secret)
    except configuracion_sii.PerfilActivoCambiadoError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except configuracion_sii.ConfiguracionSIIError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except FinnegansConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _codigos_seleccionados(db: Session, documento: Documento,
                          perfil_id: str | None = None) -> dict[int, str]:
    """Usa las elecciones del mismo perfil que autentica contra Finnegans."""
    if not perfil_id:
        try:
            perfil_id = configuracion_sii.perfil_activo_id()
        except configuracion_sii.ConfiguracionSIIError:
            perfil_id = None
    if not documento.items or not perfil_id:
        return {}
    from app.productos import _firma

    asociaciones = db.execute(select(AsociacionItem).where(
        AsociacionItem.perfil_id == perfil_id,
        AsociacionItem.documento_id == documento.id,
    )).scalars().all()
    codigos = {}
    for asociacion in asociaciones:
        indice = asociacion.indice
        if not (0 <= indice < len(documento.items)) or not asociacion.producto_codigo:
            continue
        if asociacion.descripcion_firma != _firma(documento.items[indice]):
            continue
        producto = db.get(ProductoFinnegans, (perfil_id, asociacion.producto_codigo))
        if not producto or not producto.disponible or producto.activo is False:
            raise FinnegansMapeoError(
                f"Folio {documento.folio}: el producto seleccionado en el ítem {indice + 1} "
                "ya no está disponible. Elegí otro producto antes de enviar."
            )
        codigos[indice] = producto.codigo
    return codigos


def _centros_seleccionados(db: Session, documento: Documento,
                          perfil_id: str | None = None) -> dict[int, list[dict]]:
    if not perfil_id:
        try:
            perfil_id = configuracion_sii.perfil_activo_id()
        except configuracion_sii.ConfiguracionSIIError:
            perfil_id = None
    if not documento.items or not perfil_id:
        return {}
    from app.productos import _firma

    filas = db.execute(select(DistribucionCentroCosto).where(
        DistribucionCentroCosto.perfil_id == perfil_id,
        DistribucionCentroCosto.documento_id == documento.id,
    )).scalars().all()
    return {
        fila.indice: fila.centros
        for fila in filas
        if 0 <= fila.indice < len(documento.items)
        and fila.descripcion_firma == _firma(documento.items[fila.indice])
    }


def _productos_con_centro_requerido(
    finnegans: FinnegansClient, documento: Documento,
    codigos_por_indice: dict[int, str], descuento_global: float | list[dict] | None,
) -> set[str]:
    """Verifica en las cuentas de compra qué productos necesitan DIMCTC."""
    codigos = {
        codigos_por_indice.get(indice) or settings.finnegans_producto
        for indice in range(len(documento.items or []) or 1)
    }
    if documento.items:
        try:
            base_descuentos = (
                documento.total
                if precios_con_iva_incluido(
                    documento.items, documento.neto, documento.iva,
                    documento.exento, documento.total, descuento_global,
                ) else (documento.neto or 0) + (documento.exento or 0)
            )
            descuentos = analizar_descuentos(
                documento.items, base_descuentos,
                descuento_global, f"{documento.tipo_nombre} · folio {documento.folio}",
            ).descuentos
        except DescuentoNoConciliado as exc:
            raise FinnegansMapeoError(str(exc)) from exc
        if any(d.origen == "global" for d in descuentos):
            es_exento = bool(documento.exento and not documento.neto)
            codigo_descuento = (
                settings.finnegans_producto_descuento_exento if es_exento
                else settings.finnegans_producto_descuento_afecto
            )
            if codigo_descuento:
                codigos.add(codigo_descuento)
        if any(d.origen == "ajuste_exento" for d in descuentos):
            codigos.add(settings.finnegans_producto_ajuste_exento)
    return {codigo for codigo in codigos if codigo and finnegans.requiere_centro_costo(codigo)}


def _descuento_global(db: Session, documento: Documento) -> float | list[dict] | None:
    lineas = db.execute(select(DescuentoGlobalLinea).where(
        DescuentoGlobalLinea.documento_id == documento.id,
    ).order_by(DescuentoGlobalLinea.indice)).scalars().all()
    if lineas:
        return [{"importe": linea.importe} for linea in lineas]
    registro = db.get(DescuentoGlobalDocumento, documento.id)
    if documento.origen_detalle == "gdexpress":
        return registro.importe if registro is not None else None
    if documento.pdf_contenido is None:
        return registro.importe if registro is not None else None
    try:
        # Para documentos anteriores a la tabla nueva, el PDF guardado permite
        # reconstruir el descuento sin volver a consultar el SII.
        from app.sii.pdf_dte import DTEPdfError, extraer_detalle
    except ImportError:
        # El portal serverless no instala pdfplumber; los descuentos nuevos llegan
        # persistidos desde la máquina que sincroniza.
        return registro.importe if registro is not None else None
    try:
        detalle = extraer_detalle(documento.pdf_contenido)
        return detalle.descuentos_globales or (
            registro.importe if registro is not None
            else detalle.totales.get("descuento_global")
        )
    except DTEPdfError:
        return registro.importe if registro is not None else None


def _enviar(db: Session, documento: Documento, finnegans: FinnegansClient,
            empresa_codigo: str | None = None, workflow_codigo: str | None = None,
            subtipo_codigo: str | None = None,
            condicion_pago_codigo: str | None = None) -> EnviarResult:
    """Manda un documento y deja escrito en la base cómo le fue.

    Cada documento se confirma por separado: si el quinto de una selección falla, los
    cuatro anteriores ya quedaron marcados como enviados y no se reintentan —repetirlos
    crearía comprobantes duplicados en el ERP, que es mucho peor que tener que volver a
    apretar el botón.
    """
    try:
        codigos = _codigos_seleccionados(db, documento, finnegans.perfil_id)
        descuento = _descuento_global(db, documento)
        resultado = finnegans.send_document(
            documento, codigos_por_indice=codigos,
            descuento_global=descuento,
            empresa_codigo=empresa_codigo, workflow_codigo=workflow_codigo,
            subtipo_codigo=subtipo_codigo,
            condicion_pago_codigo=condicion_pago_codigo,
        )
    except (FinnegansMapeoError, FinnegansAPIError) as exc:
        resultado = FinnegansSendResult(ok=False, finnegans_id=None, error_detalle=str(exc))

    if resultado.ok:
        documento.estado = EstadoDocumento.ENVIADO
        documento.finnegans_id = resultado.finnegans_id
        documento.origen_envio = "app"
        documento.error_detalle = None
        documento.fecha_envio = datetime.now(timezone.utc)
        log.info("Documento %s folio %s → Finnegans %s",
                 documento.tipo, documento.folio, resultado.finnegans_id)
    else:
        referencia = referencia_comprobante_repetido(
            resultado.error_detalle, documento.folio, documento.tipo, subtipo_codigo,
        )
        documento.error_detalle = resultado.error_detalle
        if referencia:
            # El ERP confirmó que ya existe: reintentar el POST duplicaría el
            # comprobante. Se conserva el aviso y su referencia como evidencia.
            documento.estado = EstadoDocumento.ENVIADO
            documento.origen_envio = "externo"
            documento.finnegans_id = referencia
            documento.fecha_envio = None  # no conocemos la fecha de carga original
            log.info("Documento %s folio %s ya existente en Finnegans: %s",
                     documento.tipo, documento.folio, referencia)
        else:
            documento.estado = EstadoDocumento.ERROR
            documento.origen_envio = None
            documento.finnegans_id = None
            # También al log, y no solo a la fila: el motivo del rechazo es lo único
            # que explica qué corregir si algo pisa el campo en la base.
            log.warning("Finnegans rechazó el documento %s (%s folio %s): %s",
                        documento.id, documento.tipo, documento.folio, resultado.error_detalle)
    db.commit()

    return EnviarResult(
        id=documento.id, estado=documento.estado,
        finnegans_id=documento.finnegans_id, origen_envio=documento.origen_envio,
        error_detalle=documento.error_detalle,
    )


@router.get("/finnegans/parametros-envio")
def parametros_envio(db: Session = Depends(get_db), empresa_rut: str | None = None):
    principal = usuarios.principal_actual()
    perfil = usuarios.exigir_perfil(principal, db)
    if empresa_rut and empresa_rut not in usuarios.ruts_sii_permitidos(principal, db, perfil):
        raise HTTPException(status_code=403, detail="No tenés acceso a esta empresa del SII.")
    parametros = (configuracion_sii.parametros_finnegans_para_empresa(perfil, empresa_rut)
                  if empresa_rut else configuracion_sii.parametros_finnegans_para_perfil(perfil))
    return {"empresa_codigo": "", **parametros}


@router.get("/documents/{documento_id}/finnegans")
def previsualizar_documento(documento_id: int, response: Response,
                            db: Session = Depends(get_db), empresa_codigo: CodigoEnvio | None = None,
                            workflow_codigo: CodigoEnvio | None = None):
    """El JSON exacto que se le mandaría a Finnegans, sin mandarlo.

    Sirve para revisar el mapeo antes de escribir en el ERP, que es una operación que no
    se puede deshacer desde acá.
    """
    documento = db.get(Documento, documento_id)
    if not documento:
        raise HTTPException(status_code=404, detail="Documento no encontrado.")
    _exigir_documento_permitido(db, documento)
    principal = usuarios.principal_actual()
    perfil = usuarios.exigir_perfil(principal, db)
    destino = usuarios.exigir_empresa(principal, db, perfil, empresa_codigo, documento.empresa_rut)
    parametros = configuracion_sii.parametros_finnegans_para_empresa(perfil, documento.empresa_rut)
    if workflow_codigo is not None and workflow_codigo != parametros["workflow_codigo"]:
        raise HTTPException(status_code=409, detail="Cambió el workflow del certificado. Actualizá la bandeja y revisá la vista previa.")
    finnegans = _cliente_finnegans(perfil, documento.empresa_rut)
    try:
        codigos = _codigos_seleccionados(db, documento, finnegans.perfil_id)
        descuento = _descuento_global(db, documento)
        payload = finnegans.construir_payload(
            documento, codigos_por_indice=codigos,
            descuento_global=descuento,
            empresa_codigo=destino, workflow_codigo=parametros["workflow_codigo"],
            subtipo_codigo=parametros["subtipo_codigo"],
            condicion_pago_codigo=parametros["condicion_pago_codigo"],
        )
        # El JSON depende de reglas y configuración que pueden cambiar sin que cambie
        # el id del documento. Una copia HTTP anterior no sirve para decidir un envío.
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Perfil-Finnegans"] = perfil
        response.headers["X-Ajuste-Importe-Exento"] = str(ajuste_importe_exento(documento, payload))
        return payload
    except (FinnegansMapeoError, FinnegansConfigError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except FinnegansAPIError as exc:
        raise HTTPException(
            status_code=502,
            detail="Finnegans no respondió al consultar los datos necesarios para la vista previa. Intentá nuevamente.",
        ) from exc


@router.post("/documents/{documento_id}/send", response_model=EnviarResult)
def enviar_documento(documento_id: int, db: Session = Depends(get_db),
                     empresa_codigo: CodigoEnvio | None = None, workflow_codigo: CodigoEnvio | None = None):
    documento = db.get(Documento, documento_id)
    if not documento:
        raise HTTPException(status_code=404, detail="Documento no encontrado.")
    _exigir_documento_permitido(db, documento)
    if documento.estado == EstadoDocumento.ENVIADO:
        raise HTTPException(status_code=400, detail="Este documento ya fue enviado.")
    principal = usuarios.principal_actual()
    perfil = usuarios.exigir_perfil(principal, db)
    destino = usuarios.exigir_empresa(principal, db, perfil, empresa_codigo, documento.empresa_rut)
    parametros = configuracion_sii.parametros_finnegans_para_empresa(perfil, documento.empresa_rut)
    if workflow_codigo is not None and workflow_codigo != parametros["workflow_codigo"]:
        raise HTTPException(status_code=409, detail="Cambió el workflow del certificado. Actualizá la bandeja antes de enviar.")
    identidad = _identidad_documento(documento)
    try:
        candado = limpieza_certificados.tomar_bloqueo(perfil)
    except limpieza_certificados.OperacionPerfilEnCurso as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    try:
        documento = _documentos_vigentes_para_envio(db, {documento_id: identidad})[documento_id]
        if documento.estado == EstadoDocumento.ENVIADO:
            raise HTTPException(status_code=400, detail="Este documento ya fue enviado.")
        return _enviar(db, documento, _cliente_finnegans(perfil, documento.empresa_rut), destino,
                       parametros["workflow_codigo"], parametros["subtipo_codigo"],
                       condicion_pago_codigo=parametros["condicion_pago_codigo"])
    finally:
        candado.release()


@router.post("/documents/{documento_id}/habilitar-reenvio", response_model=DocumentoOut)
def habilitar_reenvio(documento_id: int, confirmacion: ConfirmacionReenvio,
                      db: Session = Depends(get_db)):
    """Permite un nuevo envío manual tras eliminar el comprobante en Finnegans."""
    documento = db.get(Documento, documento_id, with_for_update=True)
    if not documento:
        raise HTTPException(status_code=404, detail="Documento no encontrado.")
    _exigir_documento_permitido(db, documento)
    if documento.estado != EstadoDocumento.ENVIADO:
        raise HTTPException(status_code=409, detail="Solo se puede habilitar el reenvío de un documento enviado.")
    if confirmacion.finnegans_id != documento.finnegans_id:
        raise HTTPException(status_code=409, detail="El envío del documento cambió. Actualizá la bandeja antes de continuar.")
    if not confirmacion.eliminado_en_finnegans:
        raise HTTPException(
            status_code=400,
            detail="Primero eliminá el comprobante en Finnegans y confirmá esa acción para habilitar el reenvío.",
        )

    # La aplicación no borra en Finnegans ni puede verificar esa baja. Guardamos la
    # referencia anterior para no perder el rastro al limpiar el estado vigente.
    db.add(HistorialReenvio(
        documento_id=documento.id,
        finnegans_id_anterior=documento.finnegans_id,
        origen_envio_anterior=documento.origen_envio,
        fecha_envio_anterior=documento.fecha_envio,
        habilitado_at=datetime.now(timezone.utc),
    ))
    documento.estado = EstadoDocumento.PENDIENTE
    documento.finnegans_id = None
    documento.origen_envio = None
    documento.fecha_envio = None
    documento.error_detalle = None
    db.commit()
    log.info("Reenvío habilitado para documento %s, folio %s", documento.id, documento.folio)
    return documento


@router.post("/documents/send", response_model=EnvioLoteResult)
def enviar_seleccion(lote: EnviarLote, db: Session = Depends(get_db)):
    """Registra en Finnegans los documentos que el usuario marcó en la bandeja.

    **Escribe en el ERP.** Va de a uno y en el orden pedido, con un solo cliente para
    toda la tanda: así el token y el cruce de empresas se resuelven una vez y no una vez
    por documento.
    """
    if not lote.ids:
        raise HTTPException(
            status_code=400,
            detail="No hay documentos seleccionados. Marcá al menos uno en la bandeja.",
        )

    documentos = db.execute(
        select(Documento).where(Documento.id.in_(lote.ids))
    ).scalars().all()
    if not documentos:
        raise HTTPException(status_code=404, detail="Ninguno de esos documentos existe.")

    por_id = {d.id: d for d in documentos}
    for documento in documentos:
        _exigir_documento_permitido(db, documento)
    principal = usuarios.principal_actual()
    perfil = usuarios.exigir_perfil(principal, db)
    if lote.perfil_esperado != perfil:
        raise HTTPException(status_code=409, detail="Cambió el certificado activo. Revisá la vista previa antes de enviar.")
    ruts = {documento.empresa_rut for documento in documentos}
    if len(ruts) != 1:
        raise HTTPException(status_code=422, detail="Enviá por separado los documentos de cada empresa SII.")
    empresa_rut = next(iter(ruts))
    destino = usuarios.exigir_empresa(principal, db, perfil, lote.empresa_codigo, empresa_rut)
    parametros = configuracion_sii.parametros_finnegans_para_empresa(perfil, empresa_rut)
    if lote.workflow_codigo is not None and lote.workflow_codigo != parametros["workflow_codigo"]:
        raise HTTPException(status_code=409, detail="Cambió el workflow del certificado. Actualizá la bandeja antes de enviar.")
    if (lote.subtipo_codigo_esperado is not None
            and lote.subtipo_codigo_esperado != parametros["subtipo_codigo"]):
        raise HTTPException(status_code=409, detail="Cambió el código de tipo de documento del certificado. Actualizá la bandeja antes de enviar.")
    faltan = [i for i in lote.ids if i not in por_id]
    if faltan:
        log.warning("Se pidió enviar documentos inexistentes: %s", faltan)
    identidades = {id_: _identidad_documento(documento) for id_, documento in por_id.items()}

    try:
        candado = limpieza_certificados.tomar_bloqueo(perfil)
    except limpieza_certificados.OperacionPerfilEnCurso as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    try:
        por_id = _documentos_vigentes_para_envio(db, identidades)
        return _enviar_seleccion_bajo_bloqueo(lote, db, por_id, destino)
    finally:
        candado.release()


def _identidad_documento(documento: Documento) -> tuple[str, str, int, str]:
    return documento.empresa_rut, documento.tipo, documento.folio, documento.proveedor_rut


def _documentos_vigentes_para_envio(db: Session, identidades: dict) -> dict[int, Documento]:
    # Una limpieza pudo haber terminado entre la lectura inicial y la toma del candado.
    db.rollback()
    documentos = {doc.id: doc for doc in db.scalars(
        select(Documento).where(Documento.id.in_(identidades))
    )}
    if {id_: _identidad_documento(doc) for id_, doc in documentos.items()} != identidades:
        raise HTTPException(status_code=409, detail="Los folios cambiaron. Actualizá la bandeja antes de enviar.")
    return documentos


def _enviar_seleccion_bajo_bloqueo(lote: EnviarLote, db: Session,
                                  por_id: dict[int, Documento], destino: str) -> EnvioLoteResult:
    empresa_rut = next(iter(por_id.values())).empresa_rut
    parametros = configuracion_sii.parametros_finnegans_para_empresa(lote.perfil_esperado, empresa_rut)
    if (lote.workflow_codigo is not None and lote.workflow_codigo != parametros["workflow_codigo"]
            or lote.subtipo_codigo_esperado is not None
            and lote.subtipo_codigo_esperado != parametros["subtipo_codigo"]):
        raise HTTPException(status_code=409, detail="Cambió la configuración de envío del certificado. Actualizá la bandeja antes de enviar.")
    if (lote.condicion_pago_codigo_esperado is not None
            and lote.condicion_pago_codigo_esperado != parametros["condicion_pago_codigo"]):
        raise HTTPException(status_code=409, detail="Cambió la condición de pago. Volvé a revisar la vista previa.")
    finnegans = _cliente_finnegans(lote.perfil_esperado, empresa_rut)
    resultados: list[EnviarResult] = []
    omitidos = 0
    for documento_id in lote.ids:
        documento = por_id.get(documento_id)
        if documento is None:
            continue
        if documento.estado == EstadoDocumento.ENVIADO:
            omitidos += 1
            continue
        resultados.append(_enviar(db, documento, finnegans, destino,
                                  parametros["workflow_codigo"], parametros["subtipo_codigo"],
                                  condicion_pago_codigo=parametros["condicion_pago_codigo"]))

    enviados = sum(
        1 for r in resultados if r.estado == EstadoDocumento.ENVIADO
        and r.origen_envio != "externo"
    )
    ya_existentes = sum(1 for r in resultados if r.origen_envio == "externo")
    con_error = len(resultados) - enviados - ya_existentes
    log.info("Envío a Finnegans: %s enviados, %s ya existentes, %s con error, %s omitidos.",
             enviados, ya_existentes, con_error, omitidos)
    return EnvioLoteResult(
        enviados=enviados,
        ya_existentes=ya_existentes,
        con_error=con_error,
        omitidos=omitidos,
        empresa_finnegans=None,
        resultados=resultados,
    )
