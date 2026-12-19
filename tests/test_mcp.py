"""Servidor MCP: filtros compartidos con search.py, rutas fijas y sin red."""
import os

import pytest

import mcp_secop

ENTIDADES = ["MINISTERIO DE DEFENSA NACIONAL", "ALCALDÍA DE BOGOTÁ", "ALCALDIA DISTRITO DE RIOHACHA"]


class ClienteFalso:
    def __init__(self, filas=None):
        self.filas = filas or []
        self.llamadas = []

    def get(self, ds, params=None):
        self.llamadas.append((ds, params))
        if "$group" in params:
            col = params["$group"]
            valores = ENTIDADES if col in ("nombre_entidad", "entidad") else ["Antioquia", "Bolívar"]
            return [{col: v} for v in valores] + [{}]
        if params.get("$select") == "count(*) as n":
            return [{"n": "596"}]
        return self.filas

    def get_metadata(self, ds):
        return {"rowsUpdatedAt": 1797613515, "rowsUpdatedBy": "mb3d-8f4b"}

    @property
    def consulta(self):
        return [p for _, p in self.llamadas if "$group" not in p][-1]


@pytest.fixture
def cliente(monkeypatch):
    c = ClienteFalso()
    monkeypatch.setattr(mcp_secop, "client", c)
    monkeypatch.setattr(mcp_secop, "_valores_cache", {})
    return c


@pytest.mark.parametrize("tool", [mcp_secop.secop_query_contracts, mcp_secop.secop_query_processes])
def test_entidad_sin_mayusculas_ni_tildes(cliente, tool):
    tool(entidad_nombre="alcaldia de bogota")
    assert "in ('ALCALDÍA DE BOGOTÁ')" in cliente.consulta["$where"]


def test_entidad_por_palabras_sueltas(cliente):
    mcp_secop.secop_query_contracts(entidad_nombre="alcaldia riohacha")
    assert "in ('ALCALDIA DISTRITO DE RIOHACHA')" in cliente.consulta["$where"]


def test_entidad_inexistente_lo_dice_y_no_consulta(cliente):
    r = mcp_secop.secop_query_contracts(entidad_nombre="zzz")
    assert "zzz" in r and "entidad" in r.lower()
    assert all("$group" in p for _, p in cliente.llamadas)


def test_demasiadas_coincidencias_usa_like(cliente, monkeypatch):
    monkeypatch.setattr(mcp_secop, "MAX_VALORES", 1)
    mcp_secop.secop_query_contracts(entidad_nombre="alcaldia")
    assert "upper(nombre_entidad) LIKE '%_LC_LD__%'" in cliente.consulta["$where"]


def test_valores_se_consultan_una_sola_vez(cliente):
    for _ in range(2):
        mcp_secop.secop_query_contracts(entidad_nombre="defensa")
    assert sum("$group" in p for _, p in cliente.llamadas) == 1


def test_filtros_de_la_app(cliente):
    mcp_secop.secop_query_contracts(texto="logistico", fecha_desde="2026-01-01", valor_min="1.000.000",
                                    departamento="bolivar", limit=5, offset=10)
    p = cliente.consulta
    assert p["$q"] == "logistico" and p["$limit"] == 5 and p["$offset"] == 10
    for parte in ("fecha_de_firma >= '2026-01-01T00:00:00'", "valor_del_contrato >= 1000000",
                  "departamento in ('Bolívar')"):
        assert parte in p["$where"]


def test_sin_fecha_van_al_final(cliente):
    mcp_secop.secop_query_contracts(nit="900123456")
    assert cliente.consulta["$order"] == "fecha_de_firma DESC NULL LAST"


def test_nit_con_puntos(cliente):
    mcp_secop.secop_query_contracts(nit="900.123.456")
    assert cliente.consulta["$where"] == "documento_proveedor='900123456'"


def test_solo_fechas_o_fecha_invalida_no_consulta(cliente):
    assert mcp_secop.secop_query_contracts(fecha_desde="2026-01-01").startswith("Error")
    assert mcp_secop.secop_query_contracts(nit="1", fecha_desde="01/01/2026").startswith("Error")
    assert cliente.llamadas == []


def test_valor_no_numerico_no_rompe_la_salida(cliente):
    cliente.filas = [{"id_contrato": "X", "valor_del_contrato": "No definido"}]
    assert "**X**" in mcp_secop.secop_query_contracts(nit="1")


def test_estado_de_datasets_con_fecha_y_conteo(cliente):
    r = mcp_secop.secop_get_dataset_info()
    assert "2026-12-18" in r and "596" in r and "mb3d-8f4b" not in r


def test_rutas_no_dependen_del_directorio_de_trabajo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    base = os.path.dirname(os.path.abspath(mcp_secop.__file__))
    for ruta in (mcp_secop.ENV_FILE, mcp_secop.HISTORIAL_FILE, mcp_secop.HISTORIAL_ENTIDADES_FILE):
        assert os.path.dirname(ruta) == base
