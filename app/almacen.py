"""Ejecucion de la sentencia aprobada.

Dos implementaciones detras de la misma interfaz:

- `Capella`, que habla con Couchbase por el SDK.
- `Memoria`, que guarda los documentos en un diccionario y entiende las pocas
  formas de SQL++ que usan las pruebas y la demo sin credenciales.

La de memoria existe para que CI corra sin secretos. El riesgo de tenerla es
que un despliegue sin credenciales se vea perfecto, conversando sobre datos
de mentira; por eso /health dice siempre con cual de las dos habla y el
pipeline falla si no es Capella.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Any, Protocol

from app.config import Settings
from app.esquema import Inventario, descubrir


class Almacen(Protocol):
    nombre: str
    motivo: str

    def consultar(self, sentencia: str, parametros: dict[str, Any]) -> list[Any]: ...

    def inventario(self, fuente: str) -> Inventario: ...


# ----------------------------------------------------------------- Capella


class Capella:
    nombre = "couchbase"
    motivo = ""

    def __init__(self, s: Settings) -> None:
        from datetime import timedelta

        from couchbase.auth import PasswordAuthenticator
        from couchbase.cluster import Cluster
        from couchbase.options import ClusterOptions

        opciones = ClusterOptions(PasswordAuthenticator(s.username, s.password))
        opciones.apply_profile("wan_development")
        self._cluster = Cluster(s.connection_string, opciones)
        self._cluster.wait_until_ready(timedelta(seconds=25))

    def consultar(self, sentencia: str, parametros: dict[str, Any]) -> list[Any]:
        from datetime import timedelta

        from couchbase.options import QueryOptions

        opciones = QueryOptions(
            named_parameters=parametros, timeout=timedelta(seconds=20)
        )
        return list(self._cluster.query(sentencia, opciones))

    def inventario(self, fuente: str) -> Inventario:
        return descubrir(self.consultar, fuente)


# ----------------------------------------------------------------- memoria

_PRODUCTOS = [
    (
        "Laptop Lenovo ThinkPad T480",
        "computo",
        2300,
        {"estado": "usado", "procesador": "i7", "pulgadas": 14, "ram_gb": 16},
    ),
    (
        "Laptop HP Pavilion 15",
        "computo",
        1850,
        {"estado": "nuevo", "procesador": "i5", "pulgadas": 15, "ram_gb": 8},
    ),
    (
        "Monitor Dell 24 pulgadas",
        "computo",
        650,
        {"panel": "IPS", "pulgadas": 24, "resolucion": "1920x1080"},
    ),
    (
        "Audifonos Sony WH-1000XM4",
        "audio",
        980,
        {"autonomia_h": 30, "cancelacion_ruido": "activa", "inalambrico": "si"},
    ),
    (
        "Bicicleta Monark aro 29",
        "deportes",
        1200,
        {"aro": 29, "material": "aluminio", "talla": "M"},
    ),
    (
        "Cien anos de soledad",
        "libros",
        65,
        {"autor": "Gabriel Garcia Marquez", "paginas": 471},
    ),
]


class Memoria:
    """Interprete minimo de SQL++ sobre una lista de documentos.

    Entiende igualdades y comparaciones unidas por AND, LOWER(...) LIKE,
    ORDER BY de un campo, LIMIT, COUNT(*), UPDATE ... SET, DELETE, RETURNING
    y el INSERT con $id y $doc. No es Couchbase y no lo pretende.
    """

    nombre = "memoria"

    def __init__(self, motivo: str = "") -> None:
        self.motivo = motivo
        self.docs: dict[str, dict[str, Any]] = {}
        for nombre, categoria, precio, atributos in _PRODUCTOS:
            self.docs[f"producto::{uuid.uuid4()}"] = {
                "tipo": "producto",
                "nombre": nombre,
                "categoria": categoria,
                "precio": precio,
                "atributos": atributos,
                "creado": "2026-11-01T12:00:00+00:00",
            }

    def inventario(self, fuente: str) -> Inventario:
        inv = Inventario(documentos=len(self.docs))
        for doc in self.docs.values():
            for campo, valor in doc.items():
                inv.raiz.setdefault(campo, type(valor).__name__)
            campos = inv.por_categoria.setdefault(doc["categoria"], [])
            for atributo in doc.get("atributos", {}):
                if atributo not in campos:
                    campos.append(atributo)
        for lista in inv.por_categoria.values():
            lista.sort()
        return inv

    # -- evaluacion de expresiones -------------------------------------

    @staticmethod
    def _ruta(doc: dict[str, Any], ruta: str) -> Any:
        valor: Any = doc
        for parte in ruta.split("."):
            if not isinstance(valor, dict) or parte not in valor:
                return None
            valor = valor[parte]
        return valor

    def _valor(self, expr: str, doc: dict[str, Any], p: dict[str, Any]) -> Any:
        expr = expr.strip()
        if expr.startswith("$"):
            return p.get(expr[1:])
        if expr[:1] in "\"'":
            return expr[1:-1]
        if expr.upper() in ("TRUE", "FALSE"):
            return expr.upper() == "TRUE"
        lower = re.fullmatch(r"LOWER\((.+)\)", expr, re.I)
        if lower:
            interior = self._valor(lower.group(1), doc, p)
            return interior.lower() if isinstance(interior, str) else interior
        aritmetica = re.fullmatch(r"p\.([\w.]+)\s*([*+-])\s*(\$\w+|[\d.]+)", expr)
        if aritmetica:
            base = self._ruta(doc, aritmetica.group(1)) or 0
            otro = float(self._valor(aritmetica.group(3), doc, p))
            return {"*": base * otro, "+": base + otro, "-": base - otro}[
                aritmetica.group(2)
            ]
        if expr.startswith("p."):
            return self._ruta(doc, expr[2:])
        return float(expr) if "." in expr else int(expr)

    @staticmethod
    def _como(texto: Any, patron: Any) -> bool:
        if not isinstance(texto, str) or not isinstance(patron, str):
            return False
        regex = "^" + re.escape(patron).replace("%", ".*").replace("_", ".") + "$"
        return re.match(regex, texto, re.S) is not None

    def _cumple(self, condicion: str, doc: dict[str, Any], p: dict[str, Any]) -> bool:
        if not condicion:
            return True
        for parte in re.split(r"\s+AND\s+", condicion, flags=re.I):
            m = re.fullmatch(
                r"(.+?)\s*(==|=|!=|<=|>=|<|>|\bLIKE\b)\s*(.+)", parte.strip(), re.I
            )
            if not m:
                raise ValueError(f"la base en memoria no entiende: {parte}")
            izq = self._valor(m.group(1), doc, p)
            der = self._valor(m.group(3), doc, p)
            op = m.group(2).upper()
            if op == "LIKE":
                ok = self._como(izq, der)
            elif izq is None or der is None:
                ok = False
            else:
                ok = {
                    "=": izq == der,
                    "==": izq == der,
                    "!=": izq != der,
                    "<": izq < der,
                    "<=": izq <= der,
                    ">": izq > der,
                    ">=": izq >= der,
                }[op]
            if not ok:
                return False
        return True

    # -- ejecucion -------------------------------------------------------

    @staticmethod
    def _clausula(sentencia: str, inicio: str, fines: str) -> str:
        m = re.search(rf"\b{inicio}\b(.*?)(?=\b(?:{fines})\b|$)", sentencia, re.I | re.S)
        return m.group(1).strip() if m else ""

    def _elegidos(self, sentencia: str, p: dict[str, Any]) -> list[tuple[str, dict]]:
        condicion = self._clausula(sentencia, "WHERE", "ORDER|LIMIT|RETURNING|GROUP")
        return [(k, d) for k, d in self.docs.items() if self._cumple(condicion, d, p)]

    def _proyectar(self, lista: str, ident: str, doc: dict[str, Any]) -> dict[str, Any]:
        fila: dict[str, Any] = {}
        for item in (x.strip() for x in lista.split(",")):
            if item == "p.*":
                fila.update(doc)
                continue
            m = re.fullmatch(r"(.+?)(?:\s+AS\s+(\w+))?", item, re.I)
            expr, alias = m.group(1).strip(), m.group(2)
            if re.fullmatch(r"META\(p\)\.id", expr, re.I):
                fila[alias or "id"] = ident
            else:
                fila[alias or expr.split(".")[-1]] = self._valor(expr, doc, {})
        return fila

    def consultar(self, sentencia: str, parametros: dict[str, Any]) -> list[Any]:
        verbo = sentencia.split(None, 1)[0].upper()
        p = parametros

        if verbo == "INSERT":
            doc = dict(p["doc"])
            self.docs[p["id"]] = doc
            return []

        elegidos = self._elegidos(sentencia, p)
        devolver = self._clausula(sentencia, "RETURNING", "LIMIT")

        if verbo == "DELETE":
            for ident, _ in elegidos:
                del self.docs[ident]
            return (
                [self._proyectar(devolver, i, d) for i, d in elegidos] if devolver else []
            )

        if verbo == "UPDATE":
            asignaciones = self._clausula(sentencia, "SET", "WHERE|RETURNING")
            for _, doc in elegidos:
                nuevos = {}
                for a in asignaciones.split(","):
                    campo, expr = (x.strip() for x in a.split("=", 1))
                    nuevos[campo[2:]] = self._valor(expr, doc, p)
                for ruta, valor in nuevos.items():
                    destino = doc
                    *camino, ultimo = ruta.split(".")
                    for parte in camino:
                        destino = destino.setdefault(parte, {})
                    destino[ultimo] = valor
            return (
                [self._proyectar(devolver, i, d) for i, d in elegidos] if devolver else []
            )

        lista = self._clausula(sentencia, "SELECT", "FROM")
        orden = self._clausula(sentencia, "ORDER BY", "LIMIT")
        if orden:
            campo, *sentido = orden.split()
            elegidos.sort(
                key=lambda par: self._valor(campo, par[1], p) or 0,
                reverse=bool(sentido) and sentido[0].upper() == "DESC",
            )
        tope = re.search(r"\bLIMIT\s+(\d+)", sentencia, re.I)
        if tope:
            elegidos = elegidos[: int(tope.group(1))]

        if re.fullmatch(r"RAW\s+COUNT\(\*\)", lista, re.I):
            return [len(elegidos)]
        cuenta = re.fullmatch(r"COUNT\(\*\)\s+AS\s+(\w+)", lista, re.I)
        if cuenta:
            return [{cuenta.group(1): len(elegidos)}]
        return [self._proyectar(lista, i, d) for i, d in elegidos]


# ----------------------------------------------------------------- fabrica


def abrir(s: Settings) -> Almacen:
    """Devuelve Capella si se puede; si no, la base en memoria con el motivo."""
    if s.base_lista:
        try:
            return Capella(s)
        except Exception as exc:  # noqa: BLE001 - el motivo lo reporta /health
            return Memoria(motivo=f"{type(exc).__name__}: {exc}"[:300])
    return Memoria(motivo="no hay credenciales de Couchbase")


def ahora() -> str:
    return datetime.now(UTC).isoformat()
