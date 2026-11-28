"""El recorrido completo con el modelo sustituido y la base en memoria."""

import pytest
from fastapi.testclient import TestClient

from app import main, traductor
from app.almacen import Memoria
from app.guardia import TOPE_ESCRITURA
from app.traductor import Propuesta

F = main.FUENTE


@pytest.fixture
def cliente(monkeypatch):
    base = Memoria()
    monkeypatch.setattr(main, "_almacen", base)
    monkeypatch.setitem(main._cache, "inv", None)
    c = TestClient(main.app)
    c.base = base
    return c


def _modelo_responde(monkeypatch, propuesta: Propuesta):
    monkeypatch.setattr(traductor, "traducir", lambda *a, **k: propuesta)


def _nombres(base: Memoria) -> set[str]:
    return {d["nombre"] for d in base.docs.values()}


def test_health_dice_con_que_base_habla(cliente):
    datos = cliente.get("/health").json()
    assert datos["backend"] == "memoria"
    assert datos["documentos"] == 6
    assert "computo" in datos["categorias"]


def test_el_panel_muestra_el_inventario_real(cliente):
    html = cliente.get("/").text
    assert "ram_gb" in html
    assert "paginas" in html


def test_lectura_con_orden_y_limite(cliente, monkeypatch):
    _modelo_responde(
        monkeypatch,
        Propuesta(
            f"SELECT p.nombre, p.precio FROM {F} AS p ORDER BY p.precio DESC LIMIT 1"
        ),
    )
    datos = cliente.post("/api/preguntar", json={"pregunta": "el mas caro"}).json()
    assert datos["filas"] == [{"nombre": "Laptop Lenovo ThinkPad T480", "precio": 2300}]


def test_campo_inventado_no_llega_a_la_base(cliente, monkeypatch):
    _modelo_responde(
        monkeypatch,
        Propuesta(
            f"SELECT p.nombre FROM {F} AS p WHERE p.atributos.memoria = $m", {"m": 16}
        ),
    )
    r = cliente.post("/api/preguntar", json={"pregunta": "laptops con 16 de memoria"})
    assert r.status_code == 422
    assert "ram_gb" in r.json()["motivo"]


def test_update_muestra_el_simulacro_y_no_toca_nada(cliente, monkeypatch):
    _modelo_responde(
        monkeypatch,
        Propuesta(
            f"UPDATE {F} AS p SET p.precio = p.precio * 0.9 WHERE p.categoria = $c",
            {"c": "audio"},
        ),
    )
    datos = cliente.post("/api/preguntar", json={"pregunta": "baja 10% audio"}).json()
    assert datos["confirmar"] is True
    assert [a["nombre"] for a in datos["afectados"]] == ["Audifonos Sony WH-1000XM4"]
    audio = next(d for d in cliente.base.docs.values() if d["categoria"] == "audio")
    assert audio["precio"] == 980

    r = cliente.post(
        "/api/ejecutar",
        json={"sentencia": datos["sentencia"], "parametros": datos["parametros"]},
    )
    assert r.status_code == 200
    assert r.json()["cantidad"] == 1
    assert audio["precio"] == pytest.approx(882)


def test_escritura_que_no_coincide_con_nada_se_avisa(cliente, monkeypatch):
    _modelo_responde(
        monkeypatch,
        Propuesta(f"DELETE FROM {F} AS p WHERE p.categoria = $c", {"c": "juguetes"}),
    )
    r = cliente.post("/api/preguntar", json={"pregunta": "borra juguetes"})
    assert r.status_code == 422
    assert "Ningun documento" in r.json()["motivo"]


def test_escritura_masiva_se_rechaza(cliente, monkeypatch):
    _modelo_responde(
        monkeypatch,
        Propuesta(f"DELETE FROM {F} AS p WHERE p.precio > $min", {"min": 0}),
    )
    r = cliente.post("/api/preguntar", json={"pregunta": "borra todo lo que cueste algo"})
    assert r.status_code == 422
    assert str(TOPE_ESCRITURA) in r.json()["motivo"]
    assert len(cliente.base.docs) == 6


def test_insert_pone_clave_y_fecha_el_programa(cliente, monkeypatch):
    _modelo_responde(
        monkeypatch,
        Propuesta(
            f"INSERT INTO {F} (KEY, VALUE) VALUES ($id, $doc)",
            {
                "id": "rayuela",  # el modelo la invento: se reemplaza
                "doc": {
                    "nombre": "Rayuela",
                    "categoria": "libros",
                    "precio": 70,
                    "atributos": {"autor": "Julio Cortazar"},
                },
            },
        ),
    )
    datos = cliente.post("/api/preguntar", json={"pregunta": "agrega rayuela"}).json()
    assert datos["confirmar"] is True
    assert datos["parametros"]["id"].startswith("producto::")
    assert datos["documento"]["tipo"] == "producto"

    cliente.post(
        "/api/ejecutar",
        json={"sentencia": datos["sentencia"], "parametros": datos["parametros"]},
    )
    assert "Rayuela" in _nombres(cliente.base)


def test_confirmar_vuelve_a_pasar_por_el_guardia(cliente):
    r = cliente.post(
        "/api/ejecutar", json={"sentencia": f"DELETE FROM {F} AS p WHERE p.precio >= 0"}
    )
    assert r.status_code == 422
    assert len(cliente.base.docs) == 6


def test_confirmar_no_ejecuta_lecturas(cliente):
    r = cliente.post(
        "/api/ejecutar", json={"sentencia": "SELECT * FROM system:user_info"}
    )
    assert r.status_code == 422


def test_el_modelo_puede_decir_que_no_se_puede(cliente, monkeypatch):
    _modelo_responde(monkeypatch, Propuesta("", {}, "No hay un campo de stock."))
    datos = cliente.post("/api/preguntar", json={"pregunta": "cuanto stock hay"}).json()
    assert datos["sin_consulta"] is True


def test_modelo_caido_devuelve_503(cliente, monkeypatch):
    def falla(*a, **k):
        raise traductor.ErrorDelModelo("sin red")

    monkeypatch.setattr(traductor, "traducir", falla)
    assert cliente.post("/api/preguntar", json={"pregunta": "hola"}).status_code == 503
