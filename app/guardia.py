"""El filtro entre lo que el modelo escribe y lo que Couchbase ejecuta.

La regla es la misma que en cualquier sistema que ejecute texto generado:
**lista blanca**. Se acepta solo la forma que el programa sabe manejar y se
rechaza todo lo demas, aunque parezca inofensivo.

Lo particular de SQL++ es que es mucho mas expresivo que CQL, y eso abre
puertas que en Cassandra ni existen:

- `system:user_info`, `system:keyspaces` y compania son colecciones que se
  consultan con un SELECT normal y describen el cluster entero.
- `CURL()` es una funcion de SQL++ que hace peticiones HTTP desde el servidor
  de consultas.
- Un `DELETE ... WHERE p.categoria = "audio"` es perfectamente valido y borra
  todos los que coincidan. En Cassandra eso no se puede escribir; aqui si.

Y lo que no es de seguridad sino de correccion: un campo que no existe no da
error, devuelve vacio. Por eso todo campo se contrasta con el inventario real
de la coleccion.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.esquema import RESERVADOS, Inventario

VERBOS = ("SELECT", "INSERT", "UPDATE", "DELETE")

#: Limite que se le pone a cualquier SELECT que venga sin uno.
TOPE = 50

#: Cuantos documentos puede tocar como maximo una escritura desde el chat.
TOPE_ESCRITURA = 5

#: Funciones de SQL++ que la sentencia puede usar. Todo lo demas, fuera.
FUNCIONES = {
    "ARRAY_AGG",
    "ARRAY_CONTAINS",
    "ARRAY_COUNT",
    "ARRAY_DISTINCT",
    "ARRAY_FLATTEN",
    "ARRAY_LENGTH",
    "AVG",
    "CEIL",
    "CONTAINS",
    "COUNT",
    "FLOOR",
    "IFMISSING",
    "IFMISSINGORNULL",
    "IFNULL",
    "LENGTH",
    "LOWER",
    "MAX",
    "META",
    "MIN",
    "OBJECT_NAMES",
    "ROUND",
    "SUBSTR",
    "SUM",
    "TOSTRING",
    "TONUMBER",
    "TRIM",
    "UPPER",
}

#: Palabras reservadas que pueden ir seguidas de un parentesis sin ser funcion.
PALABRAS = {
    "AND",
    "ANY",
    "AS",
    "BETWEEN",
    "BY",
    "DISTINCT",
    "ELSE",
    "EVERY",
    "EXISTS",
    "FROM",
    "IN",
    "IS",
    "KEY",
    "KEYS",
    "LIKE",
    "NOT",
    "ON",
    "OR",
    "RAW",
    "RETURNING",
    "SATISFIES",
    "SELECT",
    "SET",
    "THEN",
    "VALUE",
    "VALUES",
    "WHEN",
    "WHERE",
    "WITHIN",
}

_ID = re.compile(
    r"^producto::[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


class Rechazo(Exception):
    """La sentencia no pasa el filtro. El mensaje se le muestra al usuario."""


@dataclass(frozen=True)
class Veredicto:
    sentencia: str
    verbo: str
    escribe: bool
    #: La condicion de un UPDATE o DELETE, para contar antes a quien afecta.
    condicion: str = ""
    #: Atributos que la escritura va a crear y que hoy no tiene nadie.
    campos_nuevos: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- utilidades


def _sin_cadenas(texto: str) -> str:
    """Vacia el contenido de las cadenas para analizar solo la estructura.

    Sin esto, una busqueda como LIKE "%system:%" se confundiria con un acceso
    a las colecciones del sistema, y al reves: una palabra peligrosa escondida
    en una cadena no deberia contar como codigo, porque no lo es.
    """
    return re.sub(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'', '""', texto)


def _normal(ruta: str) -> str:
    return ruta.replace("`", "").strip().lower()


def _campos(texto: str) -> list[list[str]]:
    """Rutas de campo nombradas a traves del alias p (p.a, p.atributos.b)."""
    return [
        [parte for parte in m.group(1).split(".")]
        for m in re.finditer(r"(?<![\w.`])p\.((?:\w+)(?:\.\w+)*)", texto)
    ]


def _faltante(ruta: list[str], inv: Inventario) -> str:
    existentes = ", ".join(f"p.{c}" for c in sorted(inv.raiz))
    atributos = ", ".join(sorted(inv.atributos))
    return (
        f"El campo 'p.{'.'.join(ruta)}' no existe en ningun documento. "
        "En Couchbase eso no da error: la consulta devolveria vacio y pareceria "
        f"una respuesta. Campos reales: {existentes}. Atributos: {atributos}."
    )


# ------------------------------------------------------------------ reglas


def _una_sola(texto: str) -> str:
    limpio = texto.strip().rstrip(";").strip()
    if not limpio:
        raise Rechazo("No se genero ninguna sentencia.")
    if ";" in _sin_cadenas(limpio):
        raise Rechazo("La respuesta trae varias sentencias y solo se ejecuta una.")
    if re.search(r"--|/\*", _sin_cadenas(limpio)):
        # Un comentario puede esconder media sentencia de las demas reglas.
        raise Rechazo("La sentencia trae comentarios; no se aceptan.")
    return limpio


def _verbo(estructura: str) -> str:
    primera = estructura.split(None, 1)[0].upper()
    if primera not in VERBOS:
        raise Rechazo(f"Solo se permiten {', '.join(VERBOS)}; se intento '{primera}'.")
    return primera


def _solo_la_coleccion(estructura: str, fuente: str) -> None:
    if re.search(r"\bsystem\s*:", estructura, re.IGNORECASE):
        raise Rechazo(
            "La sentencia consulta las colecciones system:, que describen el "
            "cluster entero. No se permite."
        )
    if re.search(r"\b(JOIN|NEST)\b", estructura, re.IGNORECASE):
        raise Rechazo("No se permiten JOIN ni NEST: solo se trabaja con una coleccion.")
    destinos = re.findall(
        r"\b(?:FROM|INTO|UPDATE)\s+(`[^`]+`(?:\.`[^`]+`)*|[\w.]+)", estructura, re.I
    )
    if not destinos:
        raise Rechazo("No se reconoce sobre que coleccion actua la sentencia.")
    for destino in destinos:
        if _normal(destino) != _normal(fuente):
            raise Rechazo(f"La sentencia apunta a '{destino}'. Solo se permite {fuente}.")


def _funciones(estructura: str) -> None:
    for nombre in re.findall(r"\b([A-Za-z_]\w*)\s*\(", estructura):
        alto = nombre.upper()
        if alto in PALABRAS or alto in FUNCIONES:
            continue
        if alto == "CURL":
            raise Rechazo(
                "La sentencia usa CURL(), que hace peticiones HTTP desde el "
                "servidor de base de datos. No se permite."
            )
        raise Rechazo(f"La funcion {alto}() no esta en la lista permitida.")


def _con_alias(estructura: str, fuente: str, verbo: str) -> None:
    if verbo == "INSERT":
        return
    ruta = re.escape(fuente).replace("`", "`?")
    sin_tildes = re.escape(fuente.replace("`", ""))
    patron = rf"(?:{ruta}|{sin_tildes})\s+(?:AS\s+)?p\b"
    if not re.search(patron, estructura, re.IGNORECASE):
        raise Rechazo(
            "La coleccion tiene que llevar el alias p para poder revisar los campos."
        )


def _condicion(original: str) -> str:
    partes = re.split(r"\bWHERE\b", original, maxsplit=1, flags=re.IGNORECASE)
    if len(partes) < 2:
        return ""
    return re.split(r"\b(?:RETURNING|LIMIT)\b", partes[1], flags=re.IGNORECASE)[0].strip()


def _revisar_campos(estructura: str, verbo: str, inv: Inventario) -> list[str]:
    """Devuelve los atributos nuevos que crearia un UPDATE; rechaza el resto."""
    nuevos: list[str] = []
    if verbo == "UPDATE":
        asignacion = re.split(r"\bWHERE\b", estructura, flags=re.I)[0]
        asignacion = re.split(r"\b(?:SET|UNSET)\b", asignacion, flags=re.I, maxsplit=1)
        asignados = _campos(asignacion[1]) if len(asignacion) > 1 else []
        destinos = {
            tuple(m.split("."))
            for m in re.findall(r"(?<![\w.])p\.([\w.]+)\s*=", asignacion[-1])
        }
        for ruta in asignados:
            if ruta[0] in RESERVADOS:
                raise Rechazo(
                    f"'p.{ruta[0]}' lo asigna el programa; no se cambia desde el chat."
                )
            if inv.existe(ruta):
                continue
            # Un atributo nuevo es legitimo en un esquema flexible, pero solo
            # como destino de la asignacion y dentro de p.atributos.
            if tuple(ruta) in destinos and ruta[0] == "atributos" and len(ruta) == 2:
                nuevos.append(ruta[1])
                continue
            raise Rechazo(_faltante(ruta, inv))
        resto = re.split(r"\bWHERE\b", estructura, flags=re.I, maxsplit=1)
        estructura = resto[1] if len(resto) > 1 else ""

    for ruta in _campos(estructura):
        if not inv.existe(ruta):
            raise Rechazo(_faltante(ruta, inv))
    return nuevos


def revisar_documento(doc: object, inv: Inventario) -> tuple[dict, list[str]]:
    """Valida el documento de un INSERT y devuelve (documento, atributos nuevos)."""
    if not isinstance(doc, dict):
        raise Rechazo("El documento a insertar tiene que ser un objeto JSON.")
    limpio = {k: v for k, v in doc.items() if k not in RESERVADOS}
    for obligatorio in ("nombre", "categoria", "precio"):
        if obligatorio not in limpio:
            raise Rechazo(f"Al producto le falta '{obligatorio}'.")
    if not isinstance(limpio["precio"], int | float) or limpio["precio"] < 0:
        raise Rechazo("El precio tiene que ser un numero no negativo.")
    sobrantes = [k for k in limpio if k not in inv.raiz]
    if sobrantes:
        raise Rechazo(
            "El producto trae campos que ningun documento tiene: "
            f"{', '.join(sobrantes)}. Lo propio de cada producto va en 'atributos'."
        )
    atributos = limpio.get("atributos", {})
    if not isinstance(atributos, dict):
        raise Rechazo("'atributos' tiene que ser un objeto.")
    return limpio, sorted(a for a in atributos if a not in inv.atributos)


def revisar(sentencia: str, inv: Inventario, fuente: str) -> Veredicto:
    """Aprueba la sentencia o levanta Rechazo explicando por que no."""
    original = _una_sola(sentencia)
    estructura = _sin_cadenas(original)
    verbo = _verbo(estructura)
    _solo_la_coleccion(estructura, fuente)
    _funciones(estructura)

    if verbo == "INSERT":
        forma = (
            r"^INSERT\s+INTO\s+\S+\s*\(\s*KEY\s*,\s*VALUE\s*\)"
            r"\s*VALUES\s*\(\s*\$id\s*,\s*\$doc\s*\)$"
        )
        if not re.match(forma, estructura, re.IGNORECASE):
            raise Rechazo(
                "Un INSERT solo se acepta con la forma "
                f"INSERT INTO {fuente} (KEY, VALUE) VALUES ($id, $doc)."
            )
        return Veredicto(sentencia=original, verbo=verbo, escribe=True)

    _con_alias(estructura, fuente, verbo)
    nuevos = _revisar_campos(estructura, verbo, inv)

    if verbo == "SELECT":
        final = (
            original
            if re.search(r"\bLIMIT\s+\d+", estructura, re.I)
            else (f"{original} LIMIT {TOPE}")
        )
        return Veredicto(sentencia=final, verbo=verbo, escribe=False)

    condicion = _condicion(original)
    if not condicion:
        raise Rechazo(
            f"Un {verbo} sin WHERE afectaria a toda la coleccion. No se ejecuta."
        )

    # Que devuelva lo que toco: Couchbase no tiene "filas afectadas" que leer
    # despues, pero si RETURNING, y asi el usuario ve exactamente que cambio.
    final = (
        original
        if re.search(r"\bRETURNING\b", estructura, re.I)
        else (f"{original} RETURNING META(p).id AS id, p.nombre AS nombre")
    )
    return Veredicto(
        sentencia=final,
        verbo=verbo,
        escribe=True,
        condicion=condicion,
        campos_nuevos=nuevos,
    )


def es_id_valido(valor: object) -> bool:
    return isinstance(valor, str) and bool(_ID.match(valor))
