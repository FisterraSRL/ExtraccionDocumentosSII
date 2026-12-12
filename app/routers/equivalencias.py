"""Administración del maestro de equivalencias."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import configuracion_sii, equivalencias
from app.auth import requiere_sesion_gestion
from app.db import get_db
from app.models import AparicionProductoSII, Documento
from app.routers.documents import _ruts_empresas_perfil
from app.routers.productos import _exigir_empresa_sii, _perfil_gestion


router = APIRouter(prefix="/api/equivalencias", tags=["equivalencias"],
                   dependencies=[Depends(requiere_sesion_gestion)])


class Decision(BaseModel):
    codigo: str | None = None
    estado: str = "confirmado"


class DecisionLote(Decision):
    producto_sii_id: int


class Lote(BaseModel):
    perfil_esperado: str
    empresa_rut: str | None = None
    decisiones: list[DecisionLote] = Field(min_length=1, max_length=5000)


def _productos_permitidos(db: Session, perfil_id: str | None = None,
                          empresa_rut: str | None = None) -> set[int] | None:
    if empresa_rut:
        _exigir_empresa_sii(db, perfil_id, empresa_rut)
        ruts = [empresa_rut]
    else:
        ruts = _ruts_empresas_perfil(db)
    if ruts is None:
        return None
    return set(db.scalars(
        select(AparicionProductoSII.producto_sii_id).join(
            Documento, Documento.id == AparicionProductoSII.documento_id
        ).where(Documento.empresa_rut.in_(ruts)).distinct()
    ))


def _detalle_productos_empresa(db: Session, perfil_id: str, empresa_rut: str) -> dict[int, dict]:
    """Usa únicamente apariciones de la empresa visible, incluso para conteos y glosas."""
    _exigir_empresa_sii(db, perfil_id, empresa_rut)
    filas = db.execute(
        select(AparicionProductoSII.producto_sii_id, Documento.fecha,
               Documento.items, AparicionProductoSII.indice)
        .join(Documento, Documento.id == AparicionProductoSII.documento_id)
        .where(Documento.empresa_rut == empresa_rut)
        .order_by(Documento.fecha, Documento.id, AparicionProductoSII.indice)
    )
    resultado: dict[int, dict] = {}
    for producto_id, fecha, items, indice in filas:
        detalle = resultado.setdefault(producto_id, {
            "apariciones": 0, "primera_aparicion": fecha,
            "ultima_aparicion": fecha, "descripcion_original": None,
        })
        detalle["apariciones"] += 1
        detalle["ultima_aparicion"] = fecha
        if detalle["descripcion_original"] is None and isinstance(items, list) and 0 <= indice < len(items):
            item = items[indice]
            if isinstance(item, dict):
                detalle["descripcion_original"] = str(item.get("desc") or "").strip() or None
    return resultado


def _exigir_productos(db: Session, ids: set[int], perfil_id: str | None = None,
                      empresa_rut: str | None = None) -> None:
    permitidos = _productos_permitidos(db, perfil_id, empresa_rut)
    if permitidos is not None and not ids.issubset(permitidos):
        raise HTTPException(status_code=403, detail="Una descripción no pertenece al certificado seleccionado.")


@router.get("")
def listar(response: Response, q: str = "", estado: str = "todos", pagina: int = 1, limite: int = 50,
           perfil_id: str = Depends(_perfil_gestion),
           db: Session = Depends(get_db), empresa_rut: str | None = None):
    try:
        equivalencias.incorporar_historicos(db)
        detalle_empresa = (_detalle_productos_empresa(db, perfil_id, empresa_rut)
                           if empresa_rut else None)
        ids = set(detalle_empresa) if detalle_empresa is not None else _productos_permitidos(db, perfil_id)
        contexto = (configuracion_sii.contexto_finnegans(perfil_id, empresa_rut)
                    if empresa_rut else perfil_id)
        resultado = equivalencias.listar(db, contexto, q[:120], estado, pagina, limite,
                                        ids, detalle_empresa)
        resultado["perfil_id"] = perfil_id
        resultado["contexto_id"] = contexto
        resultado["empresa_rut"] = empresa_rut
        response.headers["Cache-Control"] = "no-store"
        return resultado
    except equivalencias.ErrorEquivalencia as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/lote")
def guardar_lote(lote: Lote, response: Response,
                 perfil_id: str = Depends(_perfil_gestion), db: Session = Depends(get_db)):
    if lote.perfil_esperado != perfil_id:
        raise HTTPException(status_code=409, detail="Cambió el certificado activo. Revisá las selecciones antes de guardar.")
    _exigir_productos(db, {d.producto_sii_id for d in lote.decisiones}, perfil_id, lote.empresa_rut)
    contexto = (configuracion_sii.contexto_finnegans(perfil_id, lote.empresa_rut)
                if lote.empresa_rut else perfil_id)
    try:
        cantidad = equivalencias.guardar_varias(
            db, contexto,
            [(d.producto_sii_id, d.codigo, d.estado) for d in lote.decisiones],
        )
        response.headers["Cache-Control"] = "no-store"
        return {"ok": True, "guardadas": cantidad}
    except equivalencias.ErrorEquivalencia as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.put("/{producto_sii_id}")
def guardar(producto_sii_id: int, decision: Decision, response: Response,
            perfil_id: str = Depends(_perfil_gestion), db: Session = Depends(get_db),
            empresa_rut: str | None = None):
    _exigir_productos(db, {producto_sii_id}, perfil_id, empresa_rut)
    contexto = (configuracion_sii.contexto_finnegans(perfil_id, empresa_rut)
                if empresa_rut else perfil_id)
    try:
        equivalencias.guardar(db, contexto, producto_sii_id, decision.codigo, decision.estado)
        response.headers["Cache-Control"] = "no-store"
        return {"ok": True}
    except equivalencias.ErrorEquivalencia as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
