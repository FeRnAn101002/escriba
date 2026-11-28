# escriba

Un chatbot que consulta y modifica una colección de **Couchbase Capella** a partir de
preguntas en español. Las preguntas se traducen a SQL++ con Gemini; antes de ejecutarse,
cada sentencia se contrasta con el inventario real de la colección, y cada escritura se
ensaya primero como lectura para mostrar exactamente qué documentos va a tocar.

| | |
|---|---|
| **Aplicación** | https://escriba-q1gt.onrender.com |
| **Artículo** | https://dev.to/fernan101002/un-chatbot-sobre-couchbase-el-campo-que-no-existe-no-da-error-26lb |
| **Base de datos** | Couchbase Capella, `vitrina`.`_default`.`productos` (la de la Actividad 1) |
| **Modelo** | Gemini 3.5 Flash-Lite, salida JSON estructurada |
| **Autor** | Luis Fernando Vilca Barrientos |

## Cómo viaja una pregunta

```
"¿qué laptops tienen 16 GB de ram?"
        │
        ▼
  inventario ── se le pregunta a la colección qué campos existen, por categoría
        │
        ▼
  traductor ── Gemini ──▶ { "sentencia": "SELECT p.nombre FROM ... AS p
        │                                 WHERE p.atributos.ram_gb = $ram",
        │                   "parametros": {"ram": 16} }
        ▼
  guardia ── ¿verbo permitido? ¿solo esta colección? ¿nada de system:? ¿funciones de
        │    la lista? ¿todos los campos existen de verdad?
        ▼
  ¿escribe? ── sí ──▶ simulacro: la misma condición como SELECT
        │                 │  0 documentos → no hay nada que confirmar
        no                │  más de 5    → rechazada, desde el chat no hay cambios masivos
        │                 ▼
        │           el usuario ve la lista y confirma
        │                 │
        ▼                 ▼  /api/ejecutar repite guardia y simulacro
     Couchbase ◀──────────┘
```

## El problema que resuelve el inventario

SQL++ se parece tanto a SQL que el modelo lo escribe bien casi siempre. El riesgo no está
en la sintaxis sino en el esquema flexible: si el modelo pregunta por
`p.atributos.memoria` en vez de `p.atributos.ram_gb`, Couchbase **no da error**. El campo
falta en todos los documentos, la condición es `MISSING` y la consulta devuelve `[]`. El
usuario lee "no hay laptops con 16 GB" y se lo cree.

Por eso el esquema no se escribe a mano. Al arrancar, y después de cada escritura, la
aplicación le pregunta a la colección qué campos tiene y qué atributos usa cada
categoría. Ese inventario va en el prompt y, sobre todo, en el guardia: un campo que no
existe se rechaza con la lista de los que sí existen.

## Lo que el guardia no deja pasar

| Regla | Por qué |
|---|---|
| Solo `SELECT`, `INSERT`, `UPDATE`, `DELETE` | Nada de `UPSERT`, `CREATE INDEX`, `DROP`, `EXECUTE FUNCTION`. |
| Solo `vitrina._default.productos` | Ni otras colecciones ni `JOIN`/`NEST`. |
| Nada de `system:` | `system:user_info` y compañía describen el clúster entero con un `SELECT` normal. |
| Funciones de una lista cerrada | `CURL()` hace peticiones HTTP desde el servidor de consultas. |
| Campos que existen | Un campo inventado devuelve vacío en silencio. |
| Atributos nuevos solo en `p.atributos`, y avisados | El esquema flexible lo permite, pero el usuario debe saberlo. |
| `tipo` y `creado` no se tocan | Los pone el programa. |
| `INSERT` con forma fija `($id, $doc)` | La clave `producto::<uuid>` la genera el programa, no el modelo. |
| `UPDATE`/`DELETE` con `WHERE`, simulacro y tope de 5 | En SQL++ un `DELETE` con un `WHERE` amplio es válido y borra todo lo que coincida. |
| Sin comentarios ni sentencias encadenadas | Un comentario puede esconder media sentencia de las demás reglas. |

## Correrlo en local

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements-dev.txt
.venv/Scripts/pytest
.venv/Scripts/uvicorn app.main:app --reload
```

Sin variables de entorno arranca con una vitrina en memoria y sin modelo. Para hablar con
Capella y Gemini:

| Variable | Qué es |
|---|---|
| `CB_CONNECTION_STRING` | `couchbases://cb.<id>.cloud.couchbase.com`. |
| `CB_USERNAME` / `CB_PASSWORD` | Credenciales de base de datos de Capella. Secretas. |
| `GEMINI_API_KEY` | Clave de Google AI Studio. Secreta. |
| `CB_BUCKET`, `CB_SCOPE`, `CB_COLLECTION` | Opcionales: `vitrina`, `_default`, `productos`. |

## Despliegue

`push` a `main` → ruff → 37 pruebas → `docker build` → deploy hook de Render → espera a
que `/health` responda **con `"backend":"couchbase"` y `"modelo":"gemini"`** → hace una
pregunta real de punta a punta. Render tiene `autoDeploy: false`: el único camino a
producción es el pipeline.

## Licencia

MIT
