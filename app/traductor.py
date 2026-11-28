"""De lenguaje natural a SQL++.

El modelo no ejecuta nada ni ve la base: recibe un texto con el inventario de
la coleccion y devuelve un objeto JSON con la sentencia que propone. Todo lo
que salga de aqui es una *propuesta*, y pasa por app.guardia antes de tocar
Couchbase.

Se le pide la salida como JSON estructurado en vez de "responde solo con la
consulta". Con texto libre el modelo envuelve la sentencia en explicaciones o
en un bloque de codigo la mitad de las veces, y el programa termina haciendo
de parser de prosa.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import Settings

URL = "https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"

INSTRUCCIONES = """\
Eres un traductor de preguntas en espanol a sentencias SQL++ de Couchbase. \
No eres un asistente conversacional: tu unica salida es el objeto JSON que \
se te pide.

Trabajas sobre esta coleccion, cuyo inventario se acaba de leer de la base:

{esquema}

Como respondes:
- "sentencia": una sola sentencia SQL++, sin punto y coma final, con los \
valores como parametros con nombre ($nombre).
- "parametros": un objeto con el valor de cada parametro, sin el signo $.
- "explicacion": una frase corta, en espanol, diciendo que hace la sentencia.
- Si la pregunta no se puede responder con estos campos, deja "sentencia" \
vacia y explica en "explicacion" que campos existen y que se podria \
preguntar en su lugar.
"""

ESQUEMA_RESPUESTA = {
    "type": "object",
    "properties": {
        "sentencia": {"type": "string"},
        "parametros": {"type": "object"},
        "explicacion": {"type": "string"},
    },
    "required": ["sentencia", "explicacion"],
}


@dataclass(frozen=True)
class Propuesta:
    sentencia: str
    parametros: dict[str, Any] = field(default_factory=dict)
    explicacion: str = ""


class ErrorDelModelo(Exception):
    """El proveedor no respondio o respondio algo que no se entiende."""


def _cuerpo(
    esquema: str, pregunta: str, historial: list[dict[str, str]]
) -> dict[str, Any]:
    contenidos: list[dict[str, Any]] = []
    # El historial deja encadenar "y de esos, el mas barato". Sin el, cada
    # pregunta empieza de cero y el usuario tiene que repetirlo todo.
    for turno in historial[-6:]:
        contenidos.append({"role": turno["rol"], "parts": [{"text": turno["texto"]}]})
    contenidos.append({"role": "user", "parts": [{"text": pregunta}]})
    return {
        "systemInstruction": {"parts": [{"text": INSTRUCCIONES.format(esquema=esquema)}]},
        "contents": contenidos,
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": ESQUEMA_RESPUESTA,
        },
    }


def traducir(
    s: Settings,
    esquema: str,
    pregunta: str,
    historial: list[dict[str, str]] | None = None,
) -> Propuesta:
    if not s.modelo_listo:
        raise ErrorDelModelo("falta GEMINI_API_KEY")

    try:
        respuesta = httpx.post(
            URL.format(modelo=s.gemini_model),
            params={"key": s.gemini_key},
            json=_cuerpo(esquema, pregunta, historial or []),
            timeout=45,
        )
    except httpx.HTTPError as exc:
        raise ErrorDelModelo(f"no se pudo hablar con el modelo: {exc}") from exc

    if respuesta.status_code != 200:
        raise ErrorDelModelo(
            f"el modelo respondio HTTP {respuesta.status_code}: {respuesta.text[:200]}"
        )

    try:
        crudo = respuesta.json()["candidates"][0]["content"]["parts"][0]["text"]
        objeto = json.loads(crudo)
    except (KeyError, IndexError, ValueError) as exc:
        raise ErrorDelModelo(f"respuesta ilegible del modelo: {exc}") from exc

    return Propuesta(
        sentencia=(objeto.get("sentencia") or "").strip(),
        parametros=objeto.get("parametros") or {},
        explicacion=(objeto.get("explicacion") or "").strip(),
    )
