"""Lo que el modelo sabe de la coleccion, descubierto en vez de escrito.

En una base relacional el esquema es un hecho: esta en el catalogo y no
cambia sin un ALTER. En Couchbase no hay catalogo de columnas. Cada documento
trae los campos que quiera, y la coleccion de productos lo aprovecha: una
laptop tiene `ram_gb`, una bicicleta tiene `talla`, un libro `paginas`.

Para un traductor de lenguaje natural eso es un problema serio, y no del
tipo ruidoso. Si el modelo pregunta por `p.atributos.memoria` en vez de
`p.atributos.ram_gb`, Couchbase no protesta: el campo falta en todos los
documentos, la condicion es MISSING y la consulta devuelve una lista vacia.
El usuario lee "no hay laptops con 16 GB" y se lo cree.

Por eso el esquema no se escribe a mano: se le pregunta a la propia coleccion
al arrancar (y despues de cada escritura), y el guardia lo usa para rechazar
cualquier campo que no exista.
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: Campos que la aplicacion asigna y que nadie deberia escribir a mano.
RESERVADOS = {"tipo", "creado"}


@dataclass
class Inventario:
    #: Campos de primer nivel con un ejemplo de su tipo JSON.
    raiz: dict[str, str] = field(default_factory=dict)
    #: Atributos que usa cada categoria dentro de `atributos`.
    por_categoria: dict[str, list[str]] = field(default_factory=dict)
    documentos: int = 0

    @property
    def atributos(self) -> set[str]:
        return {a for lista in self.por_categoria.values() for a in lista}

    def existe(self, ruta: list[str]) -> bool:
        """True si p.a o p.atributos.b es un campo que algun documento tiene."""
        if not ruta:
            return False
        if len(ruta) == 1:
            return ruta[0] in self.raiz
        if ruta[0] == "atributos" and len(ruta) == 2:
            return ruta[1] in self.atributos
        return False


def _tipo(valor: object) -> str:
    if isinstance(valor, bool):
        return "booleano"
    if isinstance(valor, int | float):
        return "numero"
    if isinstance(valor, dict):
        return "objeto"
    if isinstance(valor, list):
        return "arreglo"
    return "texto"


def descubrir(consultar, fuente: str) -> Inventario:
    """Le pregunta a la coleccion que forma tienen sus documentos.

    `consultar` es una funcion (sentencia, parametros) -> filas. Asi esto
    funciona igual contra Capella que contra la base en memoria.
    """
    inv = Inventario()

    ejemplos = consultar(f"SELECT p.* FROM {fuente} AS p LIMIT 200", {})
    inv.documentos = consultar(f"SELECT RAW COUNT(*) FROM {fuente} AS p", {})[0]
    for doc in ejemplos:
        for nombre, valor in doc.items():
            inv.raiz.setdefault(nombre, _tipo(valor))

    filas = consultar(
        f"SELECT p.categoria AS categoria, "
        f"ARRAY_DISTINCT(ARRAY_FLATTEN(ARRAY_AGG(OBJECT_NAMES(p.atributos)), 1)) "
        f"AS campos FROM {fuente} AS p GROUP BY p.categoria",
        {},
    )
    for fila in filas:
        if fila.get("categoria"):
            inv.por_categoria[fila["categoria"]] = sorted(fila.get("campos") or [])
    return inv


REGLAS = """\
Reglas de SQL++ que no son opcionales:
- La coleccion se escribe siempre como {fuente} y siempre con el alias p
  (FROM {fuente} AS p, UPDATE {fuente} AS p, DELETE FROM {fuente} AS p).
- Todo campo se nombra a traves del alias: p.precio, p.atributos.ram_gb.
  Usa SOLO los campos listados arriba. Si la pregunta habla de algo que no
  existe en la lista, no lo adivines: deja la sentencia vacia y di que
  campos hay.
- Los atributos dependen de la categoria. Una pregunta por ram_gb solo tiene
  sentido en las categorias que lo tienen.
- Para buscar por nombre usa LOWER(p.nombre) LIKE "%texto%", porque los
  nombres llevan mayusculas y marcas.
- En un SELECT nombra los campos que se piden (p.nombre, p.precio, ...). Si
  se pide todo, usa p.* y nunca "SELECT p", que anida el documento.
- Los valores van como parametros con nombre ($nombre), nunca pegados.
- Para INSERT usa exactamente:
    INSERT INTO {fuente} (KEY, VALUE) VALUES ($id, $doc)
  con "id" de tipo texto (cualquier valor: la clave la pone el programa) y
  "doc" de tipo json con el documento completo: nombre, categoria, precio y
  atributos. La fecha tambien la pone el programa.
- No inventes datos. En un INSERT o un UPDATE van solo los valores que el
  usuario dijo. Si dio un dato que no tiene atributo (por ejemplo el autor de
  un libro), crealo dentro de atributos con un nombre corto en minusculas; si
  no dio un dato, no lo pongas.
- UPDATE y DELETE siempre con WHERE. No uses JOIN, NEST ni otras colecciones.
"""


def describir(inv: Inventario, fuente: str) -> str:
    """El texto que acompana a cada pregunta."""
    lineas = [f"COLECCION {fuente} ({inv.documentos} documentos)", ""]
    lineas.append("Campos de primer nivel:")
    for nombre, tipo in sorted(inv.raiz.items()):
        lineas.append(f"  p.{nombre}  ({tipo})")
    lineas.append("")
    lineas.append("Atributos dentro de p.atributos, segun la categoria:")
    for categoria, campos in sorted(inv.por_categoria.items()):
        lineas.append(f"  {categoria}: {', '.join(campos)}")
    lineas.append("")
    lineas.append(REGLAS.format(fuente=fuente))
    return "\n".join(lineas)
