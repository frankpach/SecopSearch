#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MCP Server for SECOP II Queries
Exposes tools for LLMs to query Colombian public procurement data.

NUEVO:
  - Historial de empresas desde JSON local
  - Filtros por UNSPSC y entidad compradora (nombre/NIT)
  - Busqueda general sin proveedor

Usage with Claude Desktop / Cursor / etc:
  {
    "secop": {
      "command": "python",
      "args": ["D:/.../mcp_secop.py"]
    }
  }

Or run standalone:
  python mcp_secop.py
"""

import os
import re
import sys
import json
import time
import unicodedata
from datetime import datetime, timezone
from typing import Optional

import requests
from mcp.server.fastmcp import FastMCP

from search import CAMPOS_DATASET, Filtros, condiciones, escapar_soql, orden_dataset, url_de

# =============================================================================
# CONFIG
# =============================================================================
# Junto al script (o al exe), no en el directorio de trabajo: por stdio lo arranca el
# cliente MCP desde cualquier carpeta.
BASE_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")
HISTORIAL_FILE = os.path.join(BASE_DIR, "empresas_historial.json")
HISTORIAL_ENTIDADES_FILE = os.path.join(BASE_DIR, "entidades_historial.json")
BASE_URL = "https://www.datos.gov.co/resource"
CONTRACT_URL_PREFIX = "https://community.secop.gov.co/Public/Tendering/ContractDetailView/Index?UniqueIdentifier="

DOMAINS = {
    "p6dx-8zbt": "SECOP II - Procesos de Contratacion",
    "jbjy-vk9h": "SECOP II - Contratos Electronicos",
    "rpmr-utcd": "SECOP Integrado",
    "qmzu-gj57": "SECOP II - Proveedores Registrados",
    "it5q-hg94": "SECOP II - Multas y Sanciones",
    "4n4q-k399": "SECOP I - Multas y Sanciones",
    "iaeu-rcn6": "Antecedentes SIRI (Procuraduria)",
}

# =============================================================================
# HISTORIAL - EMPRESAS
# =============================================================================

def cargar_historial():
    if os.path.exists(HISTORIAL_FILE):
        try:
            with open(HISTORIAL_FILE, "r", encoding="utf-8") as f:
                lista = json.load(f)
            return {item["nombre"]: item["nit"] for item in lista if "nombre" in item and "nit" in item}
        except Exception:
            pass
    return {}


def guardar_historial(empresas_dict):
    lista = [{"nombre": k, "nit": v, "ultima_consulta": datetime.now().isoformat()}
             for k, v in empresas_dict.items()]
    try:
        with open(HISTORIAL_FILE, "w", encoding="utf-8") as f:
            json.dump(lista, f, indent=2, ensure_ascii=False)
    except Exception as e:
        sys.stderr.write(f"[WARN] No se pudo guardar historial empresas: {e}\n")


# =============================================================================
# HISTORIAL - ENTIDADES
# =============================================================================

def cargar_historial_entidades():
    if os.path.exists(HISTORIAL_ENTIDADES_FILE):
        try:
            with open(HISTORIAL_ENTIDADES_FILE, "r", encoding="utf-8") as f:
                lista = json.load(f)
            return {item["nombre"]: item["nit"] for item in lista if "nombre" in item and "nit" in item}
        except Exception:
            pass
    return {}


def guardar_historial_entidades(entidades_dict):
    lista = [{"nombre": k, "nit": v, "ultima_consulta": datetime.now().isoformat()}
             for k, v in entidades_dict.items()]
    try:
        with open(HISTORIAL_ENTIDADES_FILE, "w", encoding="utf-8") as f:
            json.dump(lista, f, indent=2, ensure_ascii=False)
    except Exception as e:
        sys.stderr.write(f"[WARN] No se pudo guardar historial entidades: {e}\n")


# =============================================================================
# CLIENT
# =============================================================================

def leer_env():
    creds = {}
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    creds[k.strip()] = v.strip()
    return creds


class SECOPClient:
    def __init__(self, creds=None):
        if creds is None:
            creds = leer_env()
        self.session = requests.Session()
        self.auth = None
        user = creds.get("user")
        password = creds.get("password")
        if user and password:
            self.auth = (user, password)

    def get(self, dataset_id, params=None):
        url = f"{BASE_URL}/{dataset_id}.json"
        response = self.session.get(url, params=params, auth=self.auth, timeout=120)
        response.raise_for_status()
        return response.json()

    def get_metadata(self, dataset_id):
        url = f"https://www.datos.gov.co/api/views/{dataset_id}.json"
        response = self.session.get(url, auth=self.auth, timeout=30)
        response.raise_for_status()
        return response.json()


client = SECOPClient()
mcp = FastMCP("secop")


# =============================================================================
# BUSQUEDA (filtros compartidos con la app de escritorio, ver search.py)
# =============================================================================
MAX_VALORES = 100           # mas coincidencias que esto no caben en un IN (...)
VALORES_TTL = 6 * 3600      # segundos
_valores_cache = {}

# Columnas de texto que se filtran por sus valores reales: LIKE distingue tildes y recorre
# todo el dataset (~1 min); comparar aqui y filtrar por valor exacto tarda segundos.
CAMPOS_POR_VALOR = (("entidad_nombre", "entidad"), ("modalidad", "modalidad"),
                    ("estado", "estado"), ("departamento", "departamento"))


def _normalizar(txt):
    sin_tildes = unicodedata.normalize("NFKD", str(txt)).encode("ascii", "ignore").decode()
    return sin_tildes.upper()


def _valores_columna(dataset_id, col):
    """Valores distintos de una columna, en cache durante VALORES_TTL."""
    guardado = _valores_cache.get((dataset_id, col))
    if guardado and time.monotonic() - guardado[0] < VALORES_TTL:
        return guardado[1]
    filas = client.get(dataset_id, {"$select": col, "$group": col, "$limit": 50000})
    valores = [f[col] for f in filas if f.get(col)]
    _valores_cache[(dataset_id, col)] = (time.monotonic(), valores)
    return valores


def _condicion_por_valor(dataset_id, col, texto):
    """Condicion SoQL para los valores que contienen todas las palabras de `texto`, sin
    distinguir mayusculas ni tildes. None si ningun valor coincide."""
    palabras = _normalizar(texto).split()
    hallados = [v for v in _valores_columna(dataset_id, col)
                if all(p in _normalizar(v) for p in palabras)]
    if not hallados:
        return None
    if len(hallados) > MAX_VALORES:
        # '_' acepta cualquier caracter: cubre las vocales con tilde y la ene
        return " AND ".join(f"upper({col}) LIKE '%{escapar_soql(re.sub('[AEIOUN]', '_', p))}%'"
                            for p in palabras)
    return f"{col} in ({', '.join(chr(39) + escapar_soql(v) + chr(39) for v in hallados)})"


def _consultar(dataset_id, filtros, limit, offset):
    """(filas, mensaje). Si no se pudo consultar, filas es None y mensaje dice por que."""
    f = filtros.limpio()
    if f.vacio():
        return None, "Error: Debe proporcionar al menos un filtro ademas de las fechas."
    errores = f.errores()
    if errores:
        return None, "Error: " + " ".join(errores)
    if f.entidad_nit:
        f.entidad_nombre = ""       # con NIT el nombre sobra, igual que en la app

    try:
        extra = []
        for campo, etiqueta in CAMPOS_POR_VALOR:
            texto = getattr(f, campo)
            if not texto:
                continue
            cond = _condicion_por_valor(dataset_id, CAMPOS_DATASET[dataset_id][campo], texto)
            if cond is None:
                return None, f"Ningun valor de {etiqueta} coincide con '{texto}'."
            extra.append(cond)
            setattr(f, campo, "")
        conds, q_text = condiciones(dataset_id, f)
        params = {"$limit": max(1, min(int(limit), 1000)), "$offset": max(0, int(offset)),
                  "$order": orden_dataset(dataset_id, f) + " NULL LAST"}
        if conds or extra:
            params["$where"] = " AND ".join(conds + extra)
        if q_text:
            params["$q"] = q_text
        return client.get(dataset_id, params), ""
    except Exception as e:
        return None, f"Error consultando SECOP: {e}"


def _pesos(valor):
    try:
        return f"${float(valor or 0):,.0f}"
    except (TypeError, ValueError):
        return "N/A"


def _corto(texto, n=200):
    texto = " ".join(str(texto or "N/A").split())
    return texto if len(texto) <= n else texto[:n - 3] + "..."


# =============================================================================
# TOOLS
# =============================================================================

@mcp.tool()
def secop_list_companies() -> str:
    """List the companies saved in the local search history with their NIT numbers."""
    empresas = cargar_historial()
    if not empresas:
        return "# Empresas en Historial Local\n\nNo hay empresas guardadas. Use secop_search_and_save_company para agregar una."
    lines = ["# Empresas en Historial Local", ""]
    for nombre, nit in empresas.items():
        lines.append(f"- **{nombre}** | NIT: `{nit}`")
    return "\n".join(lines)


@mcp.tool()
def secop_list_entities() -> str:
    """List the buyer entities saved in the local search history with their NIT numbers."""
    entidades = cargar_historial_entidades()
    if not entidades:
        return "# Entidades en Historial Local\n\nNo hay entidades guardadas."
    lines = ["# Entidades en Historial Local", ""]
    for nombre, nit in entidades.items():
        lines.append(f"- **{nombre}** | NIT: `{nit}`")
    return "\n".join(lines)


@mcp.tool()
def secop_search_and_save_company(nit: str) -> str:
    """Search SECOP for a company by NIT and save it to local history.

    Args:
        nit: Supplier NIT (without verification digit).
    """
    try:
        data = client.get("jbjy-vk9h", {"$where": f"documento_proveedor='{escapar_soql(nit)}'", "$limit": 1})
    except Exception as e:
        return f"Error buscando empresa: {e}"

    empresas = cargar_historial()
    nombre = nit
    if data:
        nombre = data[0].get("proveedor_adjudicado", nit)
    if nombre in empresas:
        return f"Empresa '{nombre}' (NIT: {nit}) ya existe en el historial."
    empresas[nombre] = nit
    guardar_historial(empresas)
    return f"Empresa '{nombre}' (NIT: {nit}) guardada en el historial."


@mcp.tool()
def secop_search_and_save_entity(nit: Optional[str] = None, name: Optional[str] = None) -> str:
    """Save a buyer entity to local history.

    Args:
        nit: Entity NIT (optional).
        name: Entity name (optional).
    """
    if not nit and not name:
        return "Error: Debe proporcionar al menos nombre o NIT de la entidad."
    entidades = cargar_historial_entidades()
    key = name if name else nit
    if key in entidades:
        return f"Entidad '{key}' ya existe en el historial."
    entidades[key] = nit or ""
    guardar_historial_entidades(entidades)
    return f"Entidad '{key}' guardada en el historial."


@mcp.tool()
def secop_query_contracts(
    nit: Optional[str] = None,
    unspsc: Optional[str] = None,
    entidad_nombre: Optional[str] = None,
    entidad_nit: Optional[str] = None,
    limit: int = 50,
    texto: Optional[str] = None,
    fecha_desde: Optional[str] = None,
    fecha_hasta: Optional[str] = None,
    valor_min: Optional[str] = None,
    valor_max: Optional[str] = None,
    estado: Optional[str] = None,
    modalidad: Optional[str] = None,
    departamento: Optional[str] = None,
    offset: int = 0,
) -> str:
    """Query SECOP II electronic contracts, most recently signed first.

    At least one filter other than dates is required. Filters are combined with AND.

    Args:
        nit: Supplier NIT (without verification digit).
        unspsc: UNSPSC code (partial match).
        entidad_nombre: Buyer entity name; all words must match, ignoring case and accents.
        entidad_nit: Buyer entity NIT (exact match; takes precedence over the name).
        limit: Max records, 1-1000 (default 50).
        texto: Full-text search over the record. Accent-sensitive: try both "logistico" and "logístico".
        fecha_desde: Signature date from, YYYY-MM-DD.
        fecha_hasta: Signature date to, YYYY-MM-DD.
        valor_min: Minimum contract value in COP.
        valor_max: Maximum contract value in COP.
        estado: Status, e.g. "En ejecución", "Cerrado".
        modalidad: Contracting modality, e.g. "Contratación directa".
        departamento: Buyer entity department.
        offset: Records to skip, for pagination.
    """
    data, error = _consultar("jbjy-vk9h", Filtros(
        texto=texto, nit_proveedor=nit, entidad_nombre=entidad_nombre, entidad_nit=entidad_nit,
        unspsc=unspsc, fecha_desde=fecha_desde, fecha_hasta=fecha_hasta, valor_min=valor_min,
        valor_max=valor_max, modalidad=modalidad, estado=estado, departamento=departamento),
        limit, offset)
    if data is None:
        return error

    if not data:
        return "No se encontraron contratos con los filtros especificados."

    lines = [f"# Contratos SECOP II ({len(data)} registros)", ""]
    for i, r in enumerate(data, 1):
        contract_id = r.get("id_contrato", "")
        contract_url = f"{CONTRACT_URL_PREFIX}{contract_id}" if contract_id else ""
        lines.append(
            f"{i}. **{contract_id or 'N/A'}** | "
            f"Proveedor: {r.get('proveedor_adjudicado', 'N/A')} | "
            f"Entidad: {r.get('nombre_entidad', 'N/A')} | "
            f"Estado: {r.get('estado_contrato', 'N/A')} | "
            f"Valor: {_pesos(r.get('valor_del_contrato'))} | "
            f"Fecha Firma: {str(r.get('fecha_de_firma') or 'N/A')[:10]}"
        )
        lines.append(f"   Objeto: {_corto(r.get('objeto_del_contrato'))}")
        if contract_url:
            lines.append(f"   [Ver contrato en SECOP]({contract_url})")
        lines.append("")
    return "\n".join(lines)


@mcp.tool()
def secop_query_processes(
    nit: Optional[str] = None,
    unspsc: Optional[str] = None,
    entidad_nombre: Optional[str] = None,
    entidad_nit: Optional[str] = None,
    limit: int = 50,
    texto: Optional[str] = None,
    fecha_desde: Optional[str] = None,
    fecha_hasta: Optional[str] = None,
    valor_min: Optional[str] = None,
    valor_max: Optional[str] = None,
    estado: Optional[str] = None,
    modalidad: Optional[str] = None,
    departamento: Optional[str] = None,
    offset: int = 0,
) -> str:
    """Query SECOP II procurement processes (tenders), most recent first.

    At least one filter other than dates is required. Filters are combined with AND.

    Args:
        nit: Supplier NIT (without verification digit).
        unspsc: UNSPSC code (partial match).
        entidad_nombre: Buyer entity name; all words must match, ignoring case and accents.
        entidad_nit: Buyer entity NIT (exact match; takes precedence over the name).
        limit: Max records, 1-1000 (default 50).
        texto: Full-text search over the record. Accent-sensitive: try both "logistico" and "logístico".
        fecha_desde: Publication date from, YYYY-MM-DD.
        fecha_hasta: Publication date to, YYYY-MM-DD.
        valor_min: Minimum base price in COP.
        valor_max: Maximum base price in COP.
        estado: Status, e.g. "Publicado", "Seleccionado".
        modalidad: Contracting modality, e.g. "Contratación directa".
        departamento: Buyer entity department.
        offset: Records to skip, for pagination.
    """
    data, error = _consultar("p6dx-8zbt", Filtros(
        texto=texto, nit_proveedor=nit, entidad_nombre=entidad_nombre, entidad_nit=entidad_nit,
        unspsc=unspsc, fecha_desde=fecha_desde, fecha_hasta=fecha_hasta, valor_min=valor_min,
        valor_max=valor_max, modalidad=modalidad, estado=estado, departamento=departamento),
        limit, offset)
    if data is None:
        return error

    if not data:
        return "No se encontraron procesos con los filtros especificados."

    lines = [f"# Procesos SECOP II ({len(data)} registros)", ""]
    for i, r in enumerate(data, 1):
        lines.append(
            f"{i}. **{r.get('id_del_proceso', 'N/A')}** | "
            f"Proveedor: {r.get('nombre_del_proveedor', 'N/A')} | "
            f"Entidad: {r.get('entidad', 'N/A')} | "
            f"Estado: {r.get('estado_del_procedimiento', 'N/A')} | "
            f"Precio base: {_pesos(r.get('precio_base'))} | "
            f"Adjudicacion: {_pesos(r.get('valor_total_adjudicacion'))} | "
            f"Modalidad: {r.get('modalidad_de_contratacion', 'N/A')} | "
            f"Publicado: {str(r.get('fecha_de_publicacion_del') or 'N/A')[:10]}"
        )
        lines.append(f"   Objeto: {_corto(r.get('descripci_n_del_procedimiento'))}")
        url = url_de(r.get("urlproceso"))
        if url:
            lines.append(f"   [Ver proceso en SECOP]({url})")
        lines.append("")
    return "\n".join(lines)


@mcp.tool()
def secop_query_supplier(nit: str) -> str:
    """Query the SECOP II supplier registry for a given NIT.

    Args:
        nit: Supplier NIT (without verification digit).
    """
    try:
        data = client.get("qmzu-gj57", {"$where": f"nit='{escapar_soql(nit)}'", "$limit": 10})
    except Exception as e:
        return f"Error querying supplier registry: {e}"

    if not data:
        return f"No supplier registry entry found for NIT `{nit}`."

    r = data[0]
    lines = [
        f"# Proveedor Registrado (NIT: {nit})",
        "",
        f"- **Nombre:** {r.get('nombre', 'N/A')}",
        f"- **Activo:** {r.get('esta_activa', 'N/A')}",
        f"- **Departamento:** {r.get('departamento', 'N/A')}",
        f"- **Municipio:** {r.get('municipio', 'N/A')}",
        f"- **Representante Legal:** {r.get('nombre_representante_legal', 'N/A')}",
        f"- **Fecha Creacion:** {str(r.get('fecha_creacion', ''))[:10]}",
        f"- **Correo:** {r.get('correo', 'N/A')}",
        f"- **Telefono:** {r.get('telefono', 'N/A')}",
    ]
    return "\n".join(lines)


@mcp.tool()
def secop_query_sanctions(name: str, limit: int = 50) -> str:
    """Query sanctions (SECOP II, SECOP I) for a company name.

    Args:
        name: Company name (or keyword) to search.
        limit: Max records per dataset (default 50).
    """
    results = {}
    for ds_id in ("it5q-hg94", "4n4q-k399"):
        try:
            data = client.get(ds_id, {"$q": name, "$limit": limit})
            results[DOMAINS[ds_id]] = data
        except Exception as e:
            results[DOMAINS[ds_id]] = {"error": str(e)}

    lines = [f"# Sanciones para: {name}", ""]
    for ds_name, data in results.items():
        lines.append(f"## {ds_name}")
        if isinstance(data, dict) and "error" in data:
            lines.append(f"Error: {data['error']}")
        elif not data:
            lines.append("No se encontraron registros.")
        else:
            lines.append(f"Registros: {len(data)}")
            for r in data[:10]:
                if ds_name == DOMAINS["it5q-hg94"]:
                    lines.append(
                        f"- {r.get('nombre_proveedor_objeto_de', 'N/A')} | "
                        f"Tipo: {r.get('tipo_de_sancion', 'N/A')} | "
                        f"Valor: {_pesos(r.get('valor'))} | "
                        f"Estado: {r.get('estado', 'N/A')}"
                    )
                else:
                    lines.append(
                        f"- {r.get('nombre_contratista', 'N/A')} | "
                        f"Valor: {_pesos(r.get('valor_sancion'))} | "
                        f"Resolucion: {r.get('numero_de_resolucion', 'N/A')}"
                    )
        lines.append("")
    return "\n".join(lines)


@mcp.tool()
def secop_get_dataset_info() -> str:
    """Get last update date (UTC) and record count for all SECOP datasets."""
    lines = ["# Estado de Datasets SECOP", ""]
    for ds_id, ds_name in DOMAINS.items():
        try:
            meta = client.get_metadata(ds_id)
            ts = meta.get("rowsUpdatedAt")
            updated = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d") if ts else "N/A"
            count = int(client.get(ds_id, {"$select": "count(*) as n"})[0]["n"])
            lines.append(f"- **{ds_name}** | Ultima actualizacion: {updated} | Registros: {count:,}")
        except Exception as e:
            lines.append(f"- **{ds_name}** | Error: {str(e)[:60]}")
    return "\n".join(lines)


@mcp.tool()
def secop_full_due_diligence(
    nit: str,
    company_name: Optional[str] = None,
    unspsc: Optional[str] = None,
    entidad_nombre: Optional[str] = None,
    entidad_nit: Optional[str] = None,
) -> str:
    """Run a full due-diligence query across all SECOP datasets for a given NIT.

    Args:
        nit: Supplier NIT (without verification digit).
        company_name: Optional company name for sanctions search.
        unspsc: Optional UNSPSC filter for contracts/processes.
        entidad_nombre: Optional buyer entity name filter.
        entidad_nit: Optional buyer entity NIT filter.
    """
    name = company_name or nit
    lines = [f"# Debida Diligencia SECOP — {name} (NIT: {nit})", ""]

    lines.append("## 1. Registro de Proveedor")
    lines.append(secop_query_supplier(nit))
    lines.append("")

    lines.append("## 2. Contratos Electronicos")
    lines.append(secop_query_contracts(
        nit=nit, unspsc=unspsc, entidad_nombre=entidad_nombre, entidad_nit=entidad_nit, limit=100))
    lines.append("")

    lines.append("## 3. Procesos de Contratacion")
    lines.append(secop_query_processes(
        nit=nit, unspsc=unspsc, entidad_nombre=entidad_nombre, entidad_nit=entidad_nit, limit=100))
    lines.append("")

    lines.append("## 4. Sanciones")
    lines.append(secop_query_sanctions(name, limit=100))
    lines.append("")

    lines.append("## 5. Resumen de Riesgo")
    lines.append("- Revisar contratos cancelados o con altos saldos pendientes.")
    lines.append("- Verificar estado activo/inactivo en el registro de proveedores.")
    lines.append("- Revisar sanciones vigentes.")
    return "\n".join(lines)


# =============================================================================
# MAIN
# =============================================================================
if __name__ == "__main__":
    mcp.run(transport="stdio")
