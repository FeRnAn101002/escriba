"""El guardia es la pieza que no puede fallar: aqui se prueba lo que rechaza."""

import pytest

from app.almacen import Memoria
from app.guardia import TOPE, Rechazo, revisar, revisar_documento

F = "`vitrina`.`_default`.`productos`"


@pytest.fixture(scope="module")
def inv():
    return Memoria().inventario(F)


def test_select_valido_recibe_tope(inv):
    v = revisar(f"SELECT p.nombre, p.precio FROM {F} AS p WHERE p.precio > $min", inv, F)
    assert not v.escribe
    assert v.sentencia.endswith(f"LIMIT {TOPE}")


def test_atributo_anidado_existente_pasa(inv):
    v = revisar(f"SELECT p.nombre FROM {F} AS p WHERE p.atributos.ram_gb = $ram", inv, F)
    assert v.verbo == "SELECT"


def test_campo_inventado_se_rechaza_en_vez_de_devolver_vacio(inv):
    with pytest.raises(Rechazo, match="no existe") as exc:
        revisar(f"SELECT p.nombre FROM {F} AS p WHERE p.atributos.memoria = 16", inv, F)
    # El mensaje tiene que decir cuales si existen, para poder corregir.
    assert "ram_gb" in str(exc.value)


def test_campo_raiz_inventado_se_rechaza(inv):
    with pytest.raises(Rechazo, match="p.marca"):
        revisar(f"SELECT p.nombre FROM {F} AS p WHERE p.marca = 'Sony'", inv, F)


@pytest.mark.parametrize(
    "sentencia",
    [
        "SELECT * FROM system:user_info",
        "SELECT RAW name FROM system:keyspaces",
        f"SELECT p.nombre FROM {F} AS p WHERE p.nombre IN "
        "(SELECT RAW u.id FROM system:user_info AS u)",
    ],
)
def test_colecciones_del_sistema_se_rechazan(inv, sentencia):
    with pytest.raises(Rechazo, match="system"):
        revisar(sentencia, inv, F)


def test_otra_coleccion_se_rechaza(inv):
    with pytest.raises(Rechazo, match="Solo se permite"):
        revisar("SELECT p.* FROM `vitrina`.`_default`.`usuarios` AS p", inv, F)


def test_curl_se_rechaza(inv):
    with pytest.raises(Rechazo, match="CURL"):
        revisar(
            f"SELECT CURL('http://169.254.169.254/latest/meta-data') FROM {F} AS p",
            inv,
            F,
        )


def test_funcion_fuera_de_la_lista_se_rechaza(inv):
    with pytest.raises(Rechazo, match="lista permitida"):
        revisar(f"SELECT ENCODE_JSON(p) FROM {F} AS p", inv, F)


def test_lo_que_va_dentro_de_una_cadena_no_cuenta_como_codigo(inv):
    v = revisar(
        f"SELECT p.nombre FROM {F} AS p WHERE LOWER(p.nombre) LIKE '%system:%'", inv, F
    )
    assert v.verbo == "SELECT"


@pytest.mark.parametrize(
    "sentencia",
    [
        f"DROP COLLECTION {F}",
        f"UPSERT INTO {F} (KEY, VALUE) VALUES ($id, $doc)",
        f"CREATE PRIMARY INDEX ON {F}",
        "EXECUTE FUNCTION algo()",
    ],
)
def test_verbos_fuera_de_la_lista_se_rechazan(inv, sentencia):
    with pytest.raises(Rechazo):
        revisar(sentencia, inv, F)


def test_comentarios_se_rechazan(inv):
    with pytest.raises(Rechazo, match="comentarios"):
        revisar(f"SELECT p.nombre FROM {F} AS p -- WHERE p.precio > 0", inv, F)


def test_varias_sentencias_se_rechazan(inv):
    with pytest.raises(Rechazo, match="varias"):
        revisar(
            f"SELECT p.nombre FROM {F} AS p; DELETE FROM {F} AS p WHERE p.precio > 0",
            inv,
            F,
        )


def test_delete_sin_where_se_rechaza(inv):
    with pytest.raises(Rechazo, match="WHERE"):
        revisar(f"DELETE FROM {F} AS p", inv, F)


def test_delete_con_where_lleva_condicion_y_returning(inv):
    v = revisar(f"DELETE FROM {F} AS p WHERE p.categoria = $cat", inv, F)
    assert v.escribe
    assert v.condicion == "p.categoria = $cat"
    assert "RETURNING" in v.sentencia


def test_update_puede_crear_un_atributo_nuevo_y_lo_avisa(inv):
    v = revisar(
        f"UPDATE {F} AS p SET p.atributos.color = $color WHERE p.nombre = $nombre", inv, F
    )
    assert v.campos_nuevos == ["color"]


def test_update_no_puede_crear_campos_de_primer_nivel(inv):
    with pytest.raises(Rechazo, match="no existe"):
        revisar(f"UPDATE {F} AS p SET p.marca = $marca WHERE p.nombre = $nombre", inv, F)


def test_update_no_toca_campos_reservados(inv):
    with pytest.raises(Rechazo, match="programa"):
        revisar(f"UPDATE {F} AS p SET p.tipo = 'otro' WHERE p.nombre = $nombre", inv, F)


def test_insert_solo_con_la_forma_fija(inv):
    v = revisar(f"INSERT INTO {F} (KEY, VALUE) VALUES ($id, $doc)", inv, F)
    assert v.escribe
    with pytest.raises(Rechazo, match="forma"):
        revisar(f"INSERT INTO {F} (KEY, VALUE) VALUES ('x', {{'nombre': 'a'}})", inv, F)


def test_documento_valido(inv):
    doc, nuevos = revisar_documento(
        {
            "nombre": "Rayuela",
            "categoria": "libros",
            "precio": 70,
            "atributos": {"autor": "Cortazar", "editorial": "Alfaguara"},
        },
        inv,
    )
    assert doc["nombre"] == "Rayuela"
    assert nuevos == ["editorial"]


def test_documento_sin_precio_o_con_campos_sueltos_se_rechaza(inv):
    with pytest.raises(Rechazo, match="precio"):
        revisar_documento({"nombre": "x", "categoria": "libros"}, inv)
    with pytest.raises(Rechazo, match="autor"):
        revisar_documento(
            {"nombre": "x", "categoria": "libros", "precio": 1, "autor": "y"}, inv
        )
