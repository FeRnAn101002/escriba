---
title: "Un chatbot sobre Couchbase: el campo que no existe no da error"
published: false
description: "Construí un chatbot que consulta y modifica Couchbase Capella en lenguaje natural. SQL++ se parece tanto a SQL que el modelo lo escribe bien; el peligro está en otra parte: un campo inventado no falla, devuelve vacío."
tags: couchbase, ai, nosql, devops
cover_image: ""
---

Cuando conectas un modelo de lenguaje a una base de datos, esperas que el
problema sea la sintaxis: que el modelo escriba consultas que no compilan. Con
Couchbase ese problema casi no existe. SQL++ se parece tanto a SQL que el
modelo lo escribe bien a la primera, con `GROUP BY`, `ORDER BY` y agregados.

El problema de verdad es más silencioso, y por eso más peligroso. Una consulta
perfectamente válida sobre un campo que no existe **no da error**: devuelve
una lista vacía. El usuario lee "no hay resultados" y se lo cree.

Este artículo cuenta cómo construí un chatbot sobre Couchbase Capella que no
cae en esa trampa, y qué más hubo que poner entre el modelo y la base. La
aplicación está desplegada y conversa con la colección real.

- **Repositorio:** https://github.com/FeRnAn101002/escriba
- **Aplicación:** https://escriba-q1gt.onrender.com
- **Colección:** `vitrina`.`_default`.`productos` (el catálogo de una actividad anterior)

---

## El recorrido de una pregunta

```
"¿qué laptops tienen 16 GB de ram?"
        │
        ▼
  inventario ── qué campos existen de verdad, por categoría
        │
        ▼
  traductor ── Gemini ──▶ SELECT ... WHERE p.atributos.ram_gb = $ram
        │
        ▼
  guardia ── lista blanca + todos los campos contrastados con el inventario
        │
        ▼
  ¿escribe? ── sí ──▶ simulacro: la misma condición como SELECT
        │                 │  0 documentos  → no hay nada que confirmar
        no                │  más de 5      → rechazada
        │                 ▼
        │           el usuario ve la lista y confirma
        ▼                 ▼
     Couchbase ◀──────────┘
```

## El campo que no existe

La colección usa un esquema flexible, que es la gracia de un motor de
documentos. Cada producto lleva un subdocumento `atributos` distinto según su
categoría: una laptop tiene `ram_gb`, una bicicleta tiene `talla`, un libro
tiene `paginas`.

Ahora imagina que el modelo traduce "laptops con 16 de memoria" así:

```sql
SELECT p.nombre FROM `vitrina`.`_default`.`productos` AS p
WHERE p.atributos.memoria = 16
```

Lo ejecuté contra la colección real:

```
[]
```

Ningún error. El campo `memoria` falta en todos los documentos, la condición
evalúa a `MISSING` y la consulta devuelve vacío. En una base relacional esto
sería `column "memoria" does not exist`. Aquí es una respuesta, y una
respuesta falsa: hay una laptop con 16 GB.

## Primera defensa: el esquema no se escribe, se descubre

En Couchbase no hay un catálogo de columnas que leer. Así que al arrancar, y
después de cada escritura, la aplicación le pregunta a la propia colección qué
forma tienen sus documentos:

```sql
SELECT p.categoria AS categoria,
       ARRAY_DISTINCT(ARRAY_FLATTEN(ARRAY_AGG(OBJECT_NAMES(p.atributos)), 1)) AS campos
FROM `vitrina`.`_default`.`productos` AS p
GROUP BY p.categoria
```

El resultado va en el prompt:

```
COLECCION `vitrina`.`_default`.`productos` (11 documentos)

Atributos dentro de p.atributos, segun la categoria:
  audio: autonomia_h, cancelacion_ruido, inalambrico, resistencia_agua
  computo: estado, inalambrico, panel, procesador, pulgadas, ram_gb, ...
  deporte: material, peso_kg, talla, velocidades
  ...
```

Con eso el modelo ya suele acertar. A "productos con memoria de 16" respondió
con `p.atributos.ram_gb = $ram`. Y cuando no puede mapear la pregunta, lo dice
en vez de inventar. Esto es lo que contestó en producción a "productos con
memoria de 32":

> No existe el campo memoria. Los campos disponibles en computo son estado,
> inalambrico, panel, procesador, pulgadas, ram_gb, resolucion, retroiluminado
> y switches. Podrías preguntar por ram_gb en su lugar.

## Segunda defensa: el guardia no le cree al modelo

El prompt es una petición, no una garantía. El guardia extrae todas las rutas
de campo de la sentencia (`p.precio`, `p.atributos.ram_gb`) y las contrasta con
el inventario. Un campo que no existe se rechaza, y el mensaje dice cuáles sí:

```
El campo 'p.atributos.memoria' no existe en ningun documento. En Couchbase eso
no da error: la consulta devolveria vacio y pareceria una respuesta.
Campos reales: ... Atributos: ..., ram_gb, ...
```

Para que esto funcione, el guardia exige que la colección lleve siempre el
alias `p`. Sin un alias fijo no hay forma fiable de saber qué identificador es
un campo.

Hay una excepción deliberada. En un `UPDATE` se puede **crear** un atributo
nuevo, porque un esquema flexible existe para eso, pero solo dentro de
`p.atributos`, y el chat avisa antes de confirmar: "Crea atributos que hoy no
tiene ningún documento: color".

## SQL++ puede hacer más cosas, y eso también es un riesgo

Que SQL++ sea expresivo es bueno para las preguntas. "Precio promedio por
categoría" sale con un `GROUP BY` que en Cassandra ni existe. Pero esa misma
expresividad abre puertas:

- **`system:user_info`, `system:keyspaces`**: colecciones del sistema que
  describen el clúster entero, y que se consultan con un `SELECT` normal.
- **`CURL()`**: una función de SQL++ que hace peticiones HTTP desde el servidor
  de consultas.
- **Borrados masivos**: `DELETE ... WHERE p.precio > 100` es perfectamente
  válido y borra todo lo que coincida.

El guardia es de lista blanca: no busca lo peligroso, acepta solo lo conocido.

| Regla | Por qué |
|---|---|
| Solo `SELECT`, `INSERT`, `UPDATE`, `DELETE` | Ni `UPSERT`, ni `CREATE INDEX`, ni `EXECUTE FUNCTION`. |
| Solo esta colección | Ni otras colecciones, ni `JOIN`, ni `NEST`. |
| Nada de `system:` | Describe el clúster entero. |
| Funciones de una lista cerrada | `CURL()` queda fuera por no estar en la lista. |
| Campos del inventario | Un campo inventado devuelve vacío en silencio. |
| Sin comentarios ni sentencias encadenadas | Un comentario puede esconder media sentencia. |

Un detalle de implementación: antes de analizar la sentencia se vacía el
contenido de las cadenas. Si no, buscar un producto con `LIKE '%system:%'`
parecería un acceso a las colecciones del sistema, y una palabra peligrosa
escondida en una cadena se analizaría como código cuando no lo es.

## El simulacro antes de escribir

En Cassandra un `DELETE` necesita la clave completa y borra, como mucho, una
partición. En SQL++ un `DELETE` con un `WHERE` amplio es válido y borra todo
lo que coincida. Así que antes de pedir confirmación, la aplicación ejecuta la
misma condición como lectura:

```sql
SELECT META(p).id AS id, p.nombre AS nombre FROM ... AS p
WHERE <la misma condicion> LIMIT 6
```

Y decide:

- **0 documentos**: no hay nada que confirmar, se avisa.
- **Más de 5**: rechazada. Desde el chat no se hacen cambios masivos.
- **Entre 1 y 5**: el usuario ve la lista exacta y confirma.

Lo medí en producción. "Baja 10% el precio de los audífonos" mostró un único
documento, los Sony WH-1000XM4. "Borra todos los productos de cómputo" listó
los 4 que hay y esperó confirmación. "Borra todos los productos que cuesten
más de 100" se rechazó: habría tocado más de 5.

Al confirmar se repite todo: el guardia y el simulacro. Entre proponer y
confirmar la colección pudo cambiar, y lo que llega al endpoint de
confirmación es una petición HTTP que pudo escribir cualquiera. Además se
agrega `RETURNING META(p).id, p.nombre`, porque Couchbase no tiene "filas
afectadas" que consultar después. Así el usuario ve exactamente qué cambió.

## El modelo inventa datos

El `INSERT` tiene una forma fija: `VALUES ($id, $doc)`. La clave
`producto::<uuid>` la genera el programa, no el modelo, y también la fecha de
creación. Aun así, la primera prueba con "agrega un libro: Rayuela, 70 soles,
de Cortázar" produjo esto:

```json
{"nombre": "Rayuela", "categoria": "libros", "precio": 70,
 "atributos": {"idioma": "español", "paginas": 600, "pasta": "blanda"}}
```

Seiscientas páginas y pasta blanda que nadie dijo. Además se perdió el autor,
el único dato real, porque no había un atributo `autor` en el inventario y el
modelo prefirió rellenar los que sí existían.

Ninguna regla del guardia puede detectar esto: los campos existen y los tipos
son correctos. Lo que lo resolvió fue una instrucción explícita, "no inventes
datos; si el usuario dio un dato sin atributo, créalo; si no lo dio, no lo
pongas", más el aviso de atributo nuevo en la confirmación:

```json
{"nombre": "Rayuela", "categoria": "libros", "precio": 70,
 "atributos": {"autor": "Cortazar"}}
```

Es la razón de fondo por la que ninguna escritura se ejecuta sin que una
persona vea el documento completo.

## Detalles que solo aparecieron con el modelo real

- **Parámetros vacíos.** El esquema de respuesta pedía los parámetros como un
  objeto libre (`{"type": "object"}`), y Gemini lo devolvía siempre vacío. Se
  piden como lista de `{nombre, valor, tipo}`, con un tipo `json` para el
  documento del `INSERT`.
- **El modelo elegido ya no existía.** `gemini-2.5-flash` respondió `404` para
  cuentas nuevas y los Flash grandes daban `503` por demanda. Con
  `gemini-3.5-flash-lite` cada pregunta tarda unos 2 segundos, y el traductor
  reintenta una vez ante `503`.
- **`SELECT p` anida el documento.** Devuelve `{"p": {...}}` en una sola
  columna. El prompt pide nombrar los campos o usar `p.*`.

## El despliegue no se conforma con un 200

Las 41 pruebas corren sin credenciales, con una colección en memoria y el
modelo sustituido. Eso permite probar en CI lo importante (qué se rechaza,
qué pide confirmación, qué hace el simulacro), pero también significa que un
despliegue sin secretos arranca, responde `200` y conversa sobre una vitrina
de mentira.

Por eso el pipeline, después de desplegar en Render, exige que `/health`
responda con `"backend":"couchbase"` y `"modelo":"gemini"`. Luego hace una
pregunta real y exige que vuelva con filas. Render tiene `autoDeploy: false`:
el único camino a producción es el pipeline.

## Lo que me llevo

- Con SQL++ el riesgo no es que el modelo escriba mal, sino que escriba bien
  sobre campos que no existen.
- En un esquema flexible, el esquema para el modelo tiene que salir de la
  propia base, no de un archivo que alguien escribió hace un mes.
- Cuanto más expresivo el lenguaje de consulta, más grande la lista de lo que
  el guardia no debe dejar pasar: colecciones del sistema, `CURL()`, borrados
  masivos.
- Hay errores que ninguna regla detecta, como un dato inventado con el tipo
  correcto. Para esos queda una persona que lee antes de confirmar.

---

*Actividad Grupal — Base de Datos II · Universidad Privada de Tacna ·
Ing. Patrick Jose Cuadros Quiroga · Luis Fernando Vilca Barrientos*
