"""La aplicacion web: un chat que termina en sentencias SQL++.

El recorrido de una pregunta:

    texto -> traductor -> guardia -> (simulacro) -> confirmacion -> Couchbase

El simulacro es lo que distingue esta aplicacion de su gemela sobre
Cassandra. En CQL un DELETE necesita la clave completa y borra, como mucho,
una particion. En SQL++ un DELETE con un WHERE cualquiera es valido y borra
todo lo que coincida. Antes de pedir confirmacion se ejecuta la misma
condicion como SELECT, y el usuario ve exactamente que documentos va a tocar.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app import almacen as mod_almacen
from app import traductor
from app.config import get_settings
from app.esquema import Inventario, describir
from app.guardia import (
    TOPE_ESCRITURA,
    Rechazo,
    Veredicto,
    es_id_valido,
    revisar,
    revisar_documento,
)

app = FastAPI(title="escriba", docs_url="/api/docs")
app.mount("/static", StaticFiles(directory="app/static"), name="static")
plantillas = Jinja2Templates(directory="app/templates")

_ajustes = get_settings()
_almacen = mod_almacen.abrir(_ajustes)
FUENTE = _ajustes.fuente

#: El inventario se relee cada cierto tiempo y despues de cada escritura,
#: porque una escritura puede crear un atributo que antes no existia.
_VIGENCIA = 300
_cache: dict[str, Any] = {"inv": None, "leido": 0.0}


def inventario(forzar: bool = False) -> Inventario:
    vencido = time.monotonic() - _cache["leido"] > _VIGENCIA
    if forzar or vencido or _cache["inv"] is None:
        _cache["inv"] = _almacen.inventario(FUENTE)
        _cache["leido"] = time.monotonic()
    return _cache["inv"]


class Turno(BaseModel):
    rol: str
    texto: str


class Pregunta(BaseModel):
    pregunta: str = Field(min_length=1, max_length=500)
    historial: list[Turno] = Field(default_factory=list)


class Confirmacion(BaseModel):
    sentencia: str = Field(min_length=1, max_length=3000)
    parametros: dict[str, Any] = Field(default_factory=dict)


# ------------------------------------------------------------- escrituras


def _afectados(v: Veredicto, parametros: dict[str, Any]) -> list[dict[str, Any]]:
    """Ejecuta la condicion de un UPDATE/DELETE como lectura.

    La condicion ya paso por el guardia, asi que armar este SELECT con ella
    no abre nada nuevo. Se pide uno mas que el tope para saber si se pasa.
    """
    return _almacen.consultar(
        f"SELECT META(p).id AS id, p.nombre AS nombre FROM {FUENTE} AS p "
        f"WHERE {v.condicion} LIMIT {TOPE_ESCRITURA + 1}",
        parametros,
    )


def _preparar_escritura(
    v: Veredicto, parametros: dict[str, Any], inv: Inventario
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Valida una escritura y devuelve (parametros finales, lo que se le muestra).

    Se usa dos veces: al proponer y al confirmar. Entre una y otra la base
    pudo cambiar, y lo que llega a /api/ejecutar es una peticion HTTP que
    pudo escribir cualquiera.
    """
    if v.verbo == "INSERT":
        doc, nuevos = revisar_documento(parametros.get("doc"), inv)
        ident = parametros.get("id")
        # La clave la pone el programa. Si el modelo la inventa, choca con la
        # convencion producto::<uuid> o, peor, con un documento existente.
        if not es_id_valido(ident):
            ident = f"producto::{uuid.uuid4()}"
        doc = {**doc, "tipo": "producto", "creado": mod_almacen.ahora()}
        return {"id": ident, "doc": doc}, {"documento": doc, "campos_nuevos": nuevos}

    afectados = _afectados(v, parametros)
    if not afectados:
        raise Rechazo("Ningun documento cumple la condicion. No hay nada que cambiar.")
    if len(afectados) > TOPE_ESCRITURA:
        raise Rechazo(
            f"La sentencia afectaria a mas de {TOPE_ESCRITURA} documentos. "
            "Desde el chat no se hacen cambios masivos: acota la condicion."
        )
    return parametros, {"afectados": afectados, "campos_nuevos": v.campos_nuevos}


# ----------------------------------------------------------------- rutas


@app.get("/", response_class=HTMLResponse)
def panel(request: Request) -> HTMLResponse:
    inv = inventario()
    return plantillas.TemplateResponse(
        request,
        "chat.html",
        {
            "inv": inv,
            "fuente": FUENTE,
            "backend": _almacen.nombre,
            "modelo": _ajustes.gemini_model if _ajustes.modelo_listo else "sin clave",
            "tope": TOPE_ESCRITURA,
        },
    )


@app.post("/api/preguntar")
def preguntar(cuerpo: Pregunta) -> JSONResponse:
    inv = inventario()
    try:
        propuesta = traductor.traducir(
            _ajustes,
            describir(inv, FUENTE),
            cuerpo.pregunta,
            [{"rol": t.rol, "texto": t.texto} for t in cuerpo.historial],
        )
    except traductor.ErrorDelModelo as exc:
        return JSONResponse({"error": f"El modelo no respondio: {exc}"}, 503)

    if not propuesta.sentencia:
        return JSONResponse({"sin_consulta": True, "explicacion": propuesta.explicacion})

    try:
        v = revisar(propuesta.sentencia, inv, FUENTE)
    except Rechazo as exc:
        return JSONResponse(
            {"rechazada": True, "sentencia": propuesta.sentencia, "motivo": str(exc)}, 422
        )

    base = {
        "sentencia": v.sentencia,
        "explicacion": propuesta.explicacion,
        "verbo": v.verbo,
    }

    try:
        if v.escribe:
            parametros, vista = _preparar_escritura(v, propuesta.parametros, inv)
            return JSONResponse(
                {**base, "parametros": parametros, **vista, "confirmar": True}
            )
        filas = _almacen.consultar(v.sentencia, propuesta.parametros)
    except Rechazo as exc:
        return JSONResponse(
            {
                **base,
                "parametros": propuesta.parametros,
                "rechazada": True,
                "motivo": str(exc),
            },
            422,
        )
    except Exception as exc:  # noqa: BLE001 - el error de la base se muestra
        return JSONResponse(
            {
                **base,
                "parametros": propuesta.parametros,
                "error": f"Couchbase rechazo la consulta: {exc}",
            },
            400,
        )

    return JSONResponse(
        {
            **base,
            "parametros": propuesta.parametros,
            "filas": filas,
            "cantidad": len(filas),
        }
    )


@app.post("/api/ejecutar")
def ejecutar(cuerpo: Confirmacion) -> JSONResponse:
    """Ejecuta una escritura que el usuario confirmo, revisandola otra vez."""
    inv = inventario(forzar=True)
    try:
        v = revisar(cuerpo.sentencia, inv, FUENTE)
        if not v.escribe:
            raise Rechazo("Aqui solo se confirman escrituras.")
        parametros, _ = _preparar_escritura(v, cuerpo.parametros, inv)
        devueltos = _almacen.consultar(v.sentencia, parametros)
    except Rechazo as exc:
        return JSONResponse({"rechazada": True, "motivo": str(exc)}, 422)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": f"Couchbase rechazo la sentencia: {exc}"}, 400)

    inventario(forzar=True)
    if v.verbo == "INSERT":
        devueltos = [{"id": parametros["id"], "nombre": parametros["doc"]["nombre"]}]
    return JSONResponse(
        {
            "ejecutada": True,
            "verbo": v.verbo,
            "tocados": devueltos,
            "cantidad": len(devueltos),
        }
    )


@app.get("/health")
def health() -> dict[str, Any]:
    """Estado real de las dos dependencias.

    Un 200 no dice nada por si solo: la aplicacion arranca igual sin base y
    sin modelo. Lo que importa es 'backend' y 'modelo'.
    """
    inv = inventario()
    return {
        "status": "ok",
        "backend": _almacen.nombre,
        "modelo": "gemini" if _ajustes.modelo_listo else "sin clave",
        "motivo": _almacen.motivo,
        "coleccion": FUENTE,
        "documentos": inv.documentos,
        "categorias": sorted(inv.por_categoria),
    }
