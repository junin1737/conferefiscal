"""
Módulo de Preenchimento de Tributação via Planilha (.xlsx / .csv) para o ERP Clipp (Firebird).

Mapeia automaticamente os campos da view `V_ESTOQUE` para suas tabelas reais de gravação:
  - `TB_EST_PRODUTO`       (chave: ID_IDENTIFICADOR) -> COD_NCM, COD_CEST, CST, CSOSN, CST_IPI, IPI, MVA, CENQ, COD_BENEF, CST_CFE, CSOSN_CFE
  - `TB_ESTOQUE`           (chave: ID_ESTOQUE)       -> CFOP, CFOP_NF, CST_PIS, CST_COFINS, PIS, COFINS, ID_CTI, ID_CTI_CFE, ID_CTI_FCP
  - `TB_EST_TRIBUTOS`      (chave: ID_ESTOQUE)       -> ID_CLASS_TRIB (NF-e), DIFERIMENTO_CBS, DIFERIMENTO_IBS_UF, DIFERIMENTO_IBS_MUN
  - `TB_EST_TRIBUTOS_NFCE` (chave: ID_ESTOQUE)       -> ID_CLASS_TRIB (NFC-e), DIFERIMENTO_CBS, DIFERIMENTO_IBS_UF, DIFERIMENTO_IBS_MUN

Suporta leitura nativa de planilhas `.xlsx` (sem dependências externas) e `.csv`/`.txt`,
prévia completa (simulação antes de gravar), exportação de script `.sql` e aplicação
transacional segura no Firebird (2.5 / 5.0).
"""

import csv
import io
import os
import re
import shutil
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .database_manager import (
    _parse_marked_isql,
    _pick_isql_executable,
    _run_isql,
    inspect_fdb_ods_header,
)


def _norm_header_token(text: str) -> str:
    """Normaliza nome de coluna para comparação flexível (sem acentos, minúsculo, alfanumérico)."""
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^a-zA-Z0-9]+", " ", s).strip().lower()
    return s


def _norm_text_match(text: str) -> str:
    """Normaliza texto para comparação de condição (ex.: Descrição do Produto)."""
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"\s+", " ", s).strip().upper()
    return s


def _digits_only(val: Any) -> str:
    s = str(val or "").strip()
    # Excel às vezes exporta números inteiros como '22030000.0'
    if re.match(r"^\d+\.0+$", s):
        s = s.split(".")[0]
    return re.sub(r"\D", "", s)


def _to_decimal_str(val: Any) -> Optional[str]:
    s = str(val or "").strip().replace("%", "").strip()
    if not s:
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        num = float(s)
        return f"{num:.4f}"
    except ValueError:
        return None


def _sql_quote(val: str) -> str:
    return "'" + str(val).replace("'", "''") + "'"


# =============================================================================
# CATÁLOGO DE CAMPOS DE CONDIÇÃO E DE DESTINO (V_ESTOQUE -> TABELAS REAIS)
# =============================================================================

MATCH_CONDITION_FIELDS: List[Dict[str, Any]] = [
    {
        "key": "COD_NCM",
        "label": "NCM (COD_NCM)",
        "view_col": "COD_NCM",
        "kind": "digits_pad",
        "pad": 8,
        "aliases": ["ncm", "cod ncm", "codigo ncm", "ncm sh", "classificacao fiscal"],
    },
    {
        "key": "PROD_SERV",
        "label": "Descrição do Produto (PROD_SERV)",
        "view_col": "PROD_SERV",
        "kind": "text",
        "pad": 0,
        "aliases": ["descricao", "produto", "desc", "nome", "item", "mercadoria", "prod serv"],
    },
    {
        "key": "COD_BARRA",
        "label": "Código de Barras / EAN (COD_BARRA)",
        "view_col": "COD_BARRA",
        "kind": "digits",
        "pad": 0,
        "aliases": ["cod barra", "codigo de barras", "ean", "gtin", "barras", "codigo barra"],
    },
    {
        "key": "REFERENCIA",
        "label": "Referência (REFERENCIA)",
        "view_col": "REFERENCIA",
        "kind": "text",
        "pad": 0,
        "aliases": ["referencia", "ref", "cod ref"],
    },
    {
        "key": "ID_ESTOQUE",
        "label": "Código do Produto (ID_ESTOQUE)",
        "view_col": "ID_ESTOQUE",
        "kind": "int",
        "pad": 0,
        "aliases": ["id estoque", "codigo", "cod", "cod prod", "codigo produto", "id"],
    },
    {
        "key": "COD_CEST",
        "label": "CEST (COD_CEST)",
        "view_col": "COD_CEST",
        "kind": "digits_pad",
        "pad": 7,
        "aliases": ["cest", "cod cest", "codigo cest"],
    },
]

MATCH_FIELD_BY_KEY: Dict[str, Dict[str, Any]] = {f["key"]: f for f in MATCH_CONDITION_FIELDS}

# Campos tributários graváveis (Mapeamento exato V_ESTOQUE -> Tabela real no Clipp)
TARGET_TAX_FIELDS: List[Dict[str, Any]] = [
    {
        "key": "CST",
        "label": "CST ICMS + CST CF-e (TB_EST_PRODUTO.CST e CST_CFE)",
        "table": "TB_EST_PRODUTO",
        "column": "CST",
        "view_col": "CST",
        "pk_col": "ID_IDENTIFICADOR",
        "kind": "digits_pad",
        "pad": 3,
        "allow_zero": True,
        "also_targets": ["CST_CFE"],
        "aliases": ["cst", "cst icms", "icms cst"],
    },
    {
        "key": "CST_SOMENTE",
        "label": "CST ICMS somente (TB_EST_PRODUTO.CST)",
        "table": "TB_EST_PRODUTO",
        "column": "CST",
        "view_col": "CST",
        "pk_col": "ID_IDENTIFICADOR",
        "kind": "digits_pad",
        "pad": 3,
        "allow_zero": True,
        "aliases": [],
    },
    {
        "key": "CSOSN",
        "label": "CSOSN ICMS (TB_EST_PRODUTO.CSOSN)",
        "table": "TB_EST_PRODUTO",
        "column": "CSOSN",
        "view_col": "CSOSN",
        "pk_col": "ID_IDENTIFICADOR",
        "kind": "digits_pad",
        "pad": 3,
        "allow_zero": False,
        "aliases": ["csosn", "csosn icms"],
    },
    {
        "key": "COD_CEST",
        "label": "CEST (TB_EST_PRODUTO.COD_CEST)",
        "table": "TB_EST_PRODUTO",
        "column": "COD_CEST",
        "view_col": "COD_CEST",
        "pk_col": "ID_IDENTIFICADOR",
        "kind": "digits_pad",
        "pad": 7,
        "allow_zero": False,
        "aliases": ["cest", "cod cest", "codigo cest"],
    },
    {
        "key": "COD_NCM",
        "label": "NCM (TB_EST_PRODUTO.COD_NCM)",
        "table": "TB_EST_PRODUTO",
        "column": "COD_NCM",
        "view_col": "COD_NCM",
        "pk_col": "ID_IDENTIFICADOR",
        "kind": "digits_pad",
        "pad": 8,
        "allow_zero": False,
        "aliases": ["ncm", "cod ncm", "codigo ncm", "novo ncm"],
    },
    {
        "key": "ID_CLASS_TRIB_NFE",
        "label": "cClassTrib NF-e + NFC-e (TB_EST_TRIBUTOS e TB_EST_TRIBUTOS_NFCE)",
        "table": "TB_EST_TRIBUTOS",
        "column": "ID_CLASS_TRIB",
        "view_col": "ID_CLASS_TRIB_NFE",
        "pk_col": "ID_ESTOQUE",
        "kind": "class_trib_code",
        "pad": 6,
        "allow_zero": False,
        "also_targets": ["ID_CLASS_TRIB_NFCE"],
        "aliases": [
            "cclasstrib", "class trib", "cclass trib", "classtrib", "cod class trib",
            "cclasstrib nfe", "class trib nfe", "cclass trib nfe", "classtrib nfe", "cod class trib nfe",
        ],
    },
    {
        "key": "ID_CLASS_TRIB_NFE_SOMENTE",
        "label": "cClassTrib NF-e somente (TB_EST_TRIBUTOS.ID_CLASS_TRIB)",
        "table": "TB_EST_TRIBUTOS",
        "column": "ID_CLASS_TRIB",
        "view_col": "ID_CLASS_TRIB_NFE",
        "pk_col": "ID_ESTOQUE",
        "kind": "class_trib_code",
        "pad": 6,
        "allow_zero": False,
        "aliases": [],
    },
    {
        "key": "ID_CLASS_TRIB_NFCE",
        "label": "cClassTrib NFC-e somente (TB_EST_TRIBUTOS_NFCE.ID_CLASS_TRIB)",
        "table": "TB_EST_TRIBUTOS_NFCE",
        "column": "ID_CLASS_TRIB",
        "view_col": "ID_CLASS_TRIB_NFCE",
        "pk_col": "ID_ESTOQUE",
        "kind": "class_trib_code",
        "pad": 6,
        "allow_zero": False,
        "aliases": ["cclasstrib nfce", "class trib nfce", "cclass trib nfce", "classtrib nfce", "cod class trib nfce"],
    },
    {
        "key": "CFOP",
        "label": "CFOP NFC-e / PDV (TB_ESTOQUE.CFOP)",
        "table": "TB_ESTOQUE",
        "column": "CFOP",
        "view_col": "CFOP",
        "pk_col": "ID_ESTOQUE",
        "kind": "digits_pad",
        "pad": 4,
        "allow_zero": False,
        "aliases": ["cfop", "cfop nfce", "cfop pdv", "cfop saida"],
    },
    {
        "key": "CFOP_NF",
        "label": "CFOP NF-e (TB_ESTOQUE.CFOP_NF)",
        "table": "TB_ESTOQUE",
        "column": "CFOP_NF",
        "view_col": "CFOP_NF",
        "pk_col": "ID_ESTOQUE",
        "kind": "digits_pad",
        "pad": 4,
        "allow_zero": False,
        "aliases": ["cfop nf", "cfop nfe"],
    },
    {
        "key": "CST_PIS",
        "label": "CST PIS (TB_ESTOQUE.CST_PIS)",
        "table": "TB_ESTOQUE",
        "column": "CST_PIS",
        "view_col": "CST_PIS",
        "pk_col": "ID_ESTOQUE",
        "kind": "digits_pad",
        "pad": 2,
        "allow_zero": True,
        "aliases": ["cst pis", "pis cst"],
    },
    {
        "key": "CST_COFINS",
        "label": "CST COFINS (TB_ESTOQUE.CST_COFINS)",
        "table": "TB_ESTOQUE",
        "column": "CST_COFINS",
        "view_col": "CST_COFINS",
        "pk_col": "ID_ESTOQUE",
        "kind": "digits_pad",
        "pad": 2,
        "allow_zero": True,
        "aliases": ["cst cofins", "cofins cst"],
    },
    {
        "key": "PIS",
        "label": "Alíquota PIS % (TB_ESTOQUE.PIS)",
        "table": "TB_ESTOQUE",
        "column": "PIS",
        "view_col": "PIS",
        "pk_col": "ID_ESTOQUE",
        "kind": "decimal",
        "pad": 0,
        "allow_zero": True,
        "aliases": ["aliq pis", "aliquota pis", "pis"],
    },
    {
        "key": "COFINS",
        "label": "Alíquota COFINS % (TB_ESTOQUE.COFINS)",
        "table": "TB_ESTOQUE",
        "column": "COFINS",
        "view_col": "COFINS",
        "pk_col": "ID_ESTOQUE",
        "kind": "decimal",
        "pad": 0,
        "allow_zero": True,
        "aliases": ["aliq cofins", "aliquota cofins", "cofins"],
    },
    {
        "key": "CST_IPI",
        "label": "CST IPI (TB_EST_PRODUTO.CST_IPI)",
        "table": "TB_EST_PRODUTO",
        "column": "CST_IPI",
        "view_col": "CST_IPI",
        "pk_col": "ID_IDENTIFICADOR",
        "kind": "digits_pad",
        "pad": 2,
        "allow_zero": True,
        "aliases": ["cst ipi", "ipi cst"],
    },
    {
        "key": "IPI",
        "label": "Alíquota IPI % (TB_EST_PRODUTO.IPI)",
        "table": "TB_EST_PRODUTO",
        "column": "IPI",
        "view_col": "IPI",
        "pk_col": "ID_IDENTIFICADOR",
        "kind": "decimal",
        "pad": 0,
        "allow_zero": True,
        "aliases": ["aliq ipi", "aliquota ipi", "ipi"],
    },
    {
        "key": "MVA",
        "label": "MVA % (TB_EST_PRODUTO.MVA)",
        "table": "TB_EST_PRODUTO",
        "column": "MVA",
        "view_col": "MVA",
        "pk_col": "ID_IDENTIFICADOR",
        "kind": "decimal",
        "pad": 0,
        "allow_zero": True,
        "aliases": ["mva", "iva", "mva st"],
    },
    {
        "key": "CENQ",
        "label": "cEnq IPI (TB_EST_PRODUTO.CENQ)",
        "table": "TB_EST_PRODUTO",
        "column": "CENQ",
        "view_col": "CENQ",
        "pk_col": "ID_IDENTIFICADOR",
        "kind": "digits_pad",
        "pad": 3,
        "allow_zero": False,
        "aliases": ["cenq", "enquadramento ipi"],
    },
    {
        "key": "COD_BENEF",
        "label": "Código Benefício Fiscal (TB_EST_PRODUTO.COD_BENEF)",
        "table": "TB_EST_PRODUTO",
        "column": "COD_BENEF",
        "view_col": "COD_BENEF",
        "pk_col": "ID_IDENTIFICADOR",
        "kind": "text_upper",
        "pad": 10,
        "allow_zero": False,
        "aliases": ["cbenef", "cod benef", "codigo beneficio"],
    },
    {
        "key": "ID_CTI",
        "label": "Código Tributação ICMS / CTI (TB_ESTOQUE.ID_CTI)",
        "table": "TB_ESTOQUE",
        "column": "ID_CTI",
        "view_col": "ID_CTI",
        "pk_col": "ID_ESTOQUE",
        "kind": "text_upper",
        "pad": 3,
        "allow_zero": False,
        "aliases": ["cti", "id cti", "tributacao icms"],
    },
    {
        "key": "CST_CFE",
        "label": "CST CF-e / SAT somente (TB_EST_PRODUTO.CST_CFE)",
        "table": "TB_EST_PRODUTO",
        "column": "CST_CFE",
        "view_col": "CST_CFE",
        "pk_col": "ID_IDENTIFICADOR",
        "kind": "digits_pad",
        "pad": 3,
        "allow_zero": True,
        "aliases": ["cst cfe", "cst sat"],
    },
    {
        "key": "CSOSN_CFE",
        "label": "CSOSN CF-e / SAT (TB_EST_PRODUTO.CSOSN_CFE)",
        "table": "TB_EST_PRODUTO",
        "column": "CSOSN_CFE",
        "view_col": "CSOSN_CFE",
        "pk_col": "ID_IDENTIFICADOR",
        "kind": "digits_pad",
        "pad": 3,
        "allow_zero": False,
        "aliases": ["csosn cfe", "csosn sat"],
    },
    {
        "key": "DIFERIMENTO_CBS_NFE",
        "label": "Diferimento CBS NF-e % (TB_EST_TRIBUTOS.DIFERIMENTO_CBS)",
        "table": "TB_EST_TRIBUTOS",
        "column": "DIFERIMENTO_CBS",
        "view_col": "DIFERIMENTO_CBS_NFE",
        "pk_col": "ID_ESTOQUE",
        "kind": "decimal",
        "pad": 0,
        "allow_zero": True,
        "aliases": ["diferimento cbs nfe", "dif cbs nfe"],
    },
    {
        "key": "DIFERIMENTO_IBS_UF_NFE",
        "label": "Diferimento IBS UF NF-e % (TB_EST_TRIBUTOS.DIFERIMENTO_IBS_UF)",
        "table": "TB_EST_TRIBUTOS",
        "column": "DIFERIMENTO_IBS_UF",
        "view_col": "DIFERIMENTO_IBS_UF_NFE",
        "pk_col": "ID_ESTOQUE",
        "kind": "decimal",
        "pad": 0,
        "allow_zero": True,
        "aliases": ["diferimento ibs uf nfe", "dif ibs uf nfe"],
    },
    {
        "key": "DIFERIMENTO_IBS_MUN_NFE",
        "label": "Diferimento IBS Mun NF-e % (TB_EST_TRIBUTOS.DIFERIMENTO_IBS_MUN)",
        "table": "TB_EST_TRIBUTOS",
        "column": "DIFERIMENTO_IBS_MUN",
        "view_col": "DIFERIMENTO_IBS_MUN_NFE",
        "pk_col": "ID_ESTOQUE",
        "kind": "decimal",
        "pad": 0,
        "allow_zero": True,
        "aliases": ["diferimento ibs mun nfe", "dif ibs mun nfe"],
    },
    {
        "key": "DIFERIMENTO_CBS_NFCE",
        "label": "Diferimento CBS NFC-e % (TB_EST_TRIBUTOS_NFCE.DIFERIMENTO_CBS)",
        "table": "TB_EST_TRIBUTOS_NFCE",
        "column": "DIFERIMENTO_CBS",
        "view_col": "DIFERIMENTO_CBS_NFCE",
        "pk_col": "ID_ESTOQUE",
        "kind": "decimal",
        "pad": 0,
        "allow_zero": True,
        "aliases": ["diferimento cbs nfce", "dif cbs nfce"],
    },
    {
        "key": "DIFERIMENTO_IBS_UF_NFCE",
        "label": "Diferimento IBS UF NFC-e % (TB_EST_TRIBUTOS_NFCE.DIFERIMENTO_IBS_UF)",
        "table": "TB_EST_TRIBUTOS_NFCE",
        "column": "DIFERIMENTO_IBS_UF",
        "view_col": "DIFERIMENTO_IBS_UF_NFCE",
        "pk_col": "ID_ESTOQUE",
        "kind": "decimal",
        "pad": 0,
        "allow_zero": True,
        "aliases": ["diferimento ibs uf nfce", "dif ibs uf nfce"],
    },
    {
        "key": "DIFERIMENTO_IBS_MUN_NFCE",
        "label": "Diferimento IBS Mun NFC-e % (TB_EST_TRIBUTOS_NFCE.DIFERIMENTO_IBS_MUN)",
        "table": "TB_EST_TRIBUTOS_NFCE",
        "column": "DIFERIMENTO_IBS_MUN",
        "view_col": "DIFERIMENTO_IBS_MUN_NFCE",
        "pk_col": "ID_ESTOQUE",
        "kind": "decimal",
        "pad": 0,
        "allow_zero": True,
        "aliases": ["diferimento ibs mun nfce", "dif ibs mun nfce"],
    },
]

TARGET_FIELD_BY_KEY: Dict[str, Dict[str, Any]] = {f["key"]: f for f in TARGET_TAX_FIELDS}


# =============================================================================
# LEITURA DE PLANILHAS (.XLSX NATIVO E .CSV / .TXT)
# =============================================================================

def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        if "A" <= ch <= "Z":
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _read_xlsx_raw_rows(file_bytes: bytes) -> List[List[str]]:
    """Lê a primeira planilha de um arquivo .xlsx em Python puro (zipfile + ElementTree)."""
    with zipfile.ZipFile(io.BytesIO(file_bytes), "r") as zf:
        names = set(zf.namelist())
        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.iter():
                if si.tag.endswith("}si") or si.tag == "si":
                    parts = [t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t"]
                    shared_strings.append("".join(parts))

        sheet_path = "xl/worksheets/sheet1.xml"
        if sheet_path not in names:
            sheet_candidates = sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
            if not sheet_candidates:
                raise ValueError("Nenhuma aba encontrada dentro do arquivo .xlsx.")
            sheet_path = sheet_candidates[0]

        root = ET.fromstring(zf.read(sheet_path))
        rows_out: List[List[str]] = []
        for row_el in root.iter():
            if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                continue
            row_cells: Dict[int, str] = {}
            max_col = -1
            for c_el in row_el:
                if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                    continue
                ref = c_el.attrib.get("r", "")
                m_col = re.match(r"^([A-Za-z]+)", ref)
                col_idx = _col_letters_to_index(m_col.group(1)) if m_col else (max_col + 1)
                max_col = max(max_col, col_idx)
                c_type = c_el.attrib.get("t", "")
                val_txt = ""
                if c_type == "inlineStr":
                    val_txt = "".join(t.text or "" for t in c_el.iter() if t.tag.endswith("}t") or t.tag == "t")
                else:
                    v_el = next((ch for ch in c_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                    raw_v = (v_el.text or "") if v_el is not None else ""
                    if c_type == "s" and raw_v.isdigit():
                        s_idx = int(raw_v)
                        val_txt = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else raw_v
                    else:
                        val_txt = raw_v
                row_cells[col_idx] = val_txt.strip()

            if max_col >= 0:
                rows_out.append([row_cells.get(i, "") for i in range(max_col + 1)])
            else:
                rows_out.append([])
        return rows_out


def _read_csv_raw_rows(file_bytes: bytes) -> List[List[str]]:
    text = ""
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin1"):
        try:
            text = file_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        text = file_bytes.decode("utf-8", errors="replace")

    # Detecta delimitador mais provável (vírgula, ponto e vírgula ou tab)
    sample_lines = [ln for ln in text.splitlines()[:20] if ln.strip()]
    sample_txt = "\n".join(sample_lines)
    delimiter = ","
    try:
        dialect = csv.Sniffer().sniff(sample_txt, delimiters=",;\t|")
        delimiter = dialect.delimiter
    except Exception:
        counts = {d: sample_txt.count(d) for d in (";", ",", "\t")}
        delimiter = max(counts, key=counts.get)

    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    return [[str(c).strip() for c in row] for row in reader]


def _detect_header_row_index(raw_rows: List[List[str]]) -> int:
    """Detecta automaticamente a linha de cabeçalho da planilha (pulando títulos de relatório e linhas vazias)."""
    fiscal_hints = {
        "ncm", "cst", "cest", "csosn", "cfop", "descricao", "produto",
        "cclasstrib", "classtrib", "cbs", "ibs", "pis", "cofins", "ipi", "ean", "codigo",
    }
    best_idx = 0
    best_score = -1
    for idx, row in enumerate(raw_rows[:25]):
        non_empty = [c.strip() for c in row if c and c.strip()]
        if len(non_empty) < 2:
            continue
        score = len(non_empty)
        for cell in non_empty:
            tok = _norm_header_token(cell)
            if any(h in tok for h in fiscal_hints):
                score += 10
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx


def parse_tax_spreadsheet_bytes(file_bytes: bytes, file_name: str, header_row_override: Optional[int] = None) -> Dict[str, Any]:
    """Lê uma planilha .xlsx, .csv ou .txt e retorna cabeçalhos e registros normalizados."""
    ext = Path(file_name).suffix.lower()
    if ext == ".xlsx":
        raw_rows = _read_xlsx_raw_rows(file_bytes)
    else:
        raw_rows = _read_csv_raw_rows(file_bytes)

    if not raw_rows:
        raise ValueError("A planilha está vazia.")

    hdr_idx = header_row_override if (header_row_override is not None and 0 <= header_row_override < len(raw_rows)) else _detect_header_row_index(raw_rows)
    raw_headers = raw_rows[hdr_idx]

    headers: List[str] = []
    seen_h: Dict[str, int] = {}
    for col_i, h in enumerate(raw_headers):
        h_clean = re.sub(r"\s+", " ", str(h or "")).strip()
        if not h_clean:
            h_clean = f"Coluna_{col_i + 1}"
        if h_clean in seen_h:
            seen_h[h_clean] += 1
            h_clean = f"{h_clean} ({seen_h[h_clean]})"
        else:
            seen_h[h_clean] = 1
        headers.append(h_clean)

    data_rows: List[Dict[str, str]] = []
    for r in raw_rows[hdr_idx + 1 :]:
        if not any(str(c or "").strip() for c in r):
            continue
        row_dict = {}
        for i, h in enumerate(headers):
            row_dict[h] = str(r[i]).strip() if i < len(r) else ""
        data_rows.append(row_dict)

    return {
        "fileName": file_name,
        "headerRowIndex": hdr_idx,
        "headers": headers,
        "rows": data_rows,
        "totalRows": len(data_rows),
    }


def suggest_column_mappings(headers: List[str]) -> Dict[str, Any]:
    """
    Sugere automaticamente:
      - `matchField` e `matchColumn` (ex.: NCM)
      - `secondaryMatchField` e `secondaryMatchColumn` (opcional)
      - `targetMappings`: {coluna_da_planilha -> key_do_campo_no_sistema}
    """
    norm_headers = [(h, _norm_header_token(h)) for h in headers]

    def _find_best_col(aliases: List[str]) -> Optional[str]:
        # 1) Match exato
        for h, tok in norm_headers:
            if tok in aliases:
                return h
        # 2) Match parcial ordenado por especificidade do alias
        for alias in sorted(aliases, key=len, reverse=True):
            for h, tok in norm_headers:
                if alias in tok:
                    return h
        return None

    # Condição principal sugerida: NCM (se existir na planilha), senão EAN/Código/Descrição
    match_field = "COD_NCM"
    match_col = _find_best_col(MATCH_FIELD_BY_KEY["COD_NCM"]["aliases"])
    if not match_col:
        for mf in MATCH_CONDITION_FIELDS:
            c = _find_best_col(mf["aliases"])
            if c:
                match_field = mf["key"]
                match_col = c
                break

    target_mappings: Dict[str, str] = {}
    used_targets = set()

    # Ordem de prioridade: campos mais específicos primeiro (ex.: cClassTrib NFCe antes de cClassTrib genérico/NFe)
    ordered_targets = [
        "ID_CLASS_TRIB_NFCE",
        "ID_CLASS_TRIB_NFE",
        "CST_PIS",
        "CST_COFINS",
        "CST_IPI",
        "CST_CFE",
        "CSOSN_CFE",
        "CSOSN",
        "CST",
        "COD_CEST",
        "CFOP_NF",
        "CFOP",
        "PIS",
        "COFINS",
        "IPI",
        "MVA",
        "CENQ",
        "COD_BENEF",
        "ID_CTI",
        "DIFERIMENTO_CBS_NFE",
        "DIFERIMENTO_IBS_UF_NFE",
        "DIFERIMENTO_IBS_MUN_NFE",
        "DIFERIMENTO_CBS_NFCE",
        "DIFERIMENTO_IBS_UF_NFCE",
        "DIFERIMENTO_IBS_MUN_NFCE",
    ]

    for h, tok in norm_headers:
        # Evita mapear coluna de condição (ex.: NCM) como destino automático por padrão, e ignora "CST CBS/IBS" (já vinculado via cClassTrib)
        if h == match_col:
            continue
        if "cbs" in tok and "ibs" in tok and "cst" in tok:
            continue
        matched_key = None
        for t_key in ordered_targets:
            if t_key in used_targets:
                continue
            tf = TARGET_FIELD_BY_KEY[t_key]
            if tok in tf["aliases"]:
                matched_key = t_key
                break
        if not matched_key:
            for t_key in ordered_targets:
                if t_key in used_targets:
                    continue
                tf = TARGET_FIELD_BY_KEY[t_key]
                if any(a in tok for a in sorted(tf["aliases"], key=len, reverse=True) if len(a) >= 4):
                    matched_key = t_key
                    break
        if matched_key:
            target_mappings[h] = matched_key
            used_targets.add(matched_key)

    return {
        "matchField": match_field,
        "matchColumn": match_col or (headers[0] if headers else ""),
        "targetMappings": target_mappings,
    }


# =============================================================================
# LEITURA DE V_ESTOQUE E TB_CLASS_TRIB NO FIREBIRD (.FDB)
# =============================================================================

def _build_fb_dsn(fdb_path: str, host: str = "127.0.0.1", port: int = 3050) -> Tuple[Path, str]:
    clean_path = re.sub(r"^(?:localhost|127\.0\.0\.1)(?:/\d+)?:", "", str(fdb_path or "").strip(), flags=re.IGNORECASE)
    p = Path(clean_path)
    if not p.exists() or not p.is_file():
        raise FileNotFoundError(f"Arquivo Firebird não encontrado: {clean_path}")
    ods = inspect_fdb_ods_header(str(p))
    ver_fam = (ods or {}).get("versionFamily") or "2.5"
    isql = _pick_isql_executable(ver_fam)
    if isql is None:
        raise RuntimeError(
            "Não encontrei o utilitário isql.exe do Firebird nesta máquina. "
            "Verifique a instalação do Firebird 2.5 ou 5.0."
        )
    dsn = f"{host}/{port}:{p}" if host else str(p)
    return isql, dsn


def load_clipp_estoque_snapshot(
    fdb_path: str,
    host: str = "127.0.0.1",
    port: int = 3050,
    user: str = "SYSDBA",
    password: str = "masterkey",
) -> Dict[str, Any]:
    """
    Lê os produtos cadastrados na view `V_ESTOQUE` e a tabela `TB_CLASS_TRIB` (se existir)
    diretamente do banco Firebird do Clipp em modo somente-leitura.
    """
    isql, dsn = _build_fb_dsn(fdb_path, host=host, port=port)

    # Primeiro verifica se a view V_ESTOQUE possui colunas da Reforma Tributária (ID_CLASS_TRIB_NFE)
    probe_script = (
        "SET HEADING OFF;\nSET LIST OFF;\n"
        "SELECT '##COLS##' FROM RDB$DATABASE;\n"
        "SELECT TRIM(RDB$FIELD_NAME) || ASCII_CHAR(31) || '1' FROM RDB$RELATION_FIELDS WHERE RDB$RELATION_NAME = 'V_ESTOQUE';\n"
        "SELECT '##TBLS##' FROM RDB$DATABASE;\n"
        "SELECT TRIM(RDB$RELATION_NAME) || ASCII_CHAR(31) || '1' FROM RDB$RELATIONS WHERE RDB$RELATION_NAME = 'TB_CLASS_TRIB';\n"
        "EXIT;\n"
    )
    probe_out = _run_isql(isql, dsn, user, password, probe_script, timeout=45)
    probe_parsed = _parse_marked_isql(probe_out)
    v_cols = {row[0].upper() for row in probe_parsed.get("##COLS##", []) if row}
    has_class_trib_table = any(row and row[0].upper() == "TB_CLASS_TRIB" for row in probe_parsed.get("##TBLS##", []))

    if not v_cols:
        raise RuntimeError("A view V_ESTOQUE não foi encontrada neste banco de dados Firebird.")

    wanted_cols = [
        "ID_ESTOQUE",
        "ID_IDENTIFICADOR",
        "PROD_SERV",
        "COD_NCM",
        "COD_CEST",
        "CST",
        "CSOSN",
        "COD_BARRA",
        "REFERENCIA",
        "CFOP",
        "CFOP_NF",
        "CST_PIS",
        "CST_COFINS",
        "PIS",
        "COFINS",
        "CST_IPI",
        "IPI",
        "MVA",
        "CENQ",
        "COD_BENEF",
        "ID_CTI",
        "CST_CFE",
        "CSOSN_CFE",
        "ID_CLASS_TRIB_NFE",
        "ID_CLASS_TRIB_NFCE",
        "DIFERIMENTO_CBS_NFE",
        "DIFERIMENTO_IBS_UF_NFE",
        "DIFERIMENTO_IBS_MUN_NFE",
        "DIFERIMENTO_CBS_NFCE",
        "DIFERIMENTO_IBS_UF_NFCE",
        "DIFERIMENTO_IBS_MUN_NFCE",
    ]
    present_cols = [c for c in wanted_cols if c in v_cols]

    def _expr_for(col: str) -> str:
        return f"REPLACE(COALESCE(CAST({col} AS VARCHAR(200)), ''), ASCII_CHAR(31), ' ')"

    select_expr = " || ASCII_CHAR(31) || ".join(_expr_for(c) for c in present_cols)
    script_lines = [
        "SET HEADING OFF;",
        "SET LIST OFF;",
        "SELECT '##PRODS##' FROM RDB$DATABASE;",
        f"SELECT {select_expr} FROM V_ESTOQUE ORDER BY ID_ESTOQUE;",
    ]
    if has_class_trib_table:
        script_lines.append("SELECT '##CT##' FROM RDB$DATABASE;")
        script_lines.append(
            "SELECT CAST(ID_CLASS_TRIB AS VARCHAR(15)) || ASCII_CHAR(31) || TRIM(COALESCE(COD_CLASS_TRIB, '')) "
            "|| ASCII_CHAR(31) || TRIM(COALESCE(CST_CLASS_TRIB, '')) || ASCII_CHAR(31) || "
            "SUBSTRING(REPLACE(COALESCE(DESC_CLASS_TRIB, ''), ASCII_CHAR(31), ' ') FROM 1 FOR 100) "
            "FROM TB_CLASS_TRIB WHERE COALESCE(STATUS, 'A') = 'A';"
        )
    script_lines.append("EXIT;")

    out = _run_isql(isql, dsn, user, password, "\n".join(script_lines) + "\n", timeout=90)
    parsed = _parse_marked_isql(out)

    class_trib_by_code: Dict[str, Dict[str, Any]] = {}
    class_trib_by_id: Dict[int, Dict[str, Any]] = {}
    for row in parsed.get("##CT##", []):
        if len(row) >= 3 and row[0].strip().isdigit():
            ct_id = int(row[0].strip())
            ct_code = _digits_only(row[1]).zfill(6) if _digits_only(row[1]) else row[1].strip()
            ct_cst = row[2].strip()
            ct_desc = row[3].strip() if len(row) > 3 else ""
            item = {"id": ct_id, "code": ct_code, "cst": ct_cst, "desc": ct_desc}
            class_trib_by_code[ct_code] = item
            class_trib_by_id[ct_id] = item

    products: List[Dict[str, Any]] = []
    for row in parsed.get("##PRODS##", []):
        if len(row) < len(present_cols):
            row = row + [""] * (len(present_cols) - len(row))
        prod: Dict[str, Any] = {}
        for col_name, val in zip(present_cols, row):
            prod[col_name] = val.strip()
        # Converte IDs de cClassTrib para o código legível (6 dígitos) para exibição na prévia
        for ct_col in ("ID_CLASS_TRIB_NFE", "ID_CLASS_TRIB_NFCE"):
            raw_id = prod.get(ct_col, "")
            if raw_id.isdigit() and int(raw_id) in class_trib_by_id:
                prod[ct_col + "_CODE"] = class_trib_by_id[int(raw_id)]["code"]
            else:
                prod[ct_col + "_CODE"] = ""
        products.append(prod)

    return {
        "products": products,
        "availableViewColumns": sorted(v_cols),
        "hasClassTribTable": has_class_trib_table,
        "classTribByCode": class_trib_by_code,
        "classTribById": class_trib_by_id,
    }


# =============================================================================
# NORMALIZAÇÃO, SIMULAÇÃO (PRÉVIA) E GERAÇÃO DE SQL
# =============================================================================

def normalize_match_value(field_key: str, raw_val: Any) -> str:
    spec = MATCH_FIELD_BY_KEY.get(field_key)
    if not spec:
        return _norm_text_match(str(raw_val or ""))
    kind = spec["kind"]
    if kind == "digits_pad":
        d = _digits_only(raw_val)
        if not d or d == "0" * len(d):
            return ""
        return d.zfill(spec["pad"])
    if kind == "digits":
        return _digits_only(raw_val)
    if kind == "int":
        d = _digits_only(raw_val)
        return str(int(d)) if d else ""
    return _norm_text_match(str(raw_val or ""))


def format_target_value(
    field_key: str,
    raw_val: Any,
    class_trib_by_code: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[Optional[Any], str, Optional[str]]:
    """
    Formata e valida um valor vindo da planilha para um campo de destino do Clipp.
    Retorna `(sql_value, display_value, error_msg)`:
      - `sql_value`: valor pronto para SQL (str/int/decimal) ou `None` se vazio/ignorado
      - `display_value`: texto amigável para prévia
      - `error_msg`: mensagem de aviso se inválido (ex.: cClassTrib não cadastrado em TB_CLASS_TRIB)
    """
    spec = TARGET_FIELD_BY_KEY[field_key]
    raw_s = str(raw_val or "").strip()
    if not raw_s:
        return None, "", None

    kind = spec["kind"]
    if kind == "digits_pad":
        d = _digits_only(raw_s)
        if not d:
            return None, "", None
        if not spec.get("allow_zero", False) and set(d) == {"0"}:
            return None, "", None
        pad = int(spec.get("pad") or 0)
        formatted = d.zfill(pad)[:pad] if pad > 0 else d
        return formatted, formatted, None

    if kind == "decimal":
        dec = _to_decimal_str(raw_s)
        if dec is None:
            return None, "", f"Valor numérico inválido para {spec['column']}: '{raw_s}'"
        return dec, dec, None

    if kind == "text_upper":
        pad = int(spec.get("pad") or 0)
        val_u = raw_s.upper()
        if pad > 0:
            val_u = val_u[:pad]
        return val_u, val_u, None

    if kind == "class_trib_code":
        d = _digits_only(raw_s)
        if not d:
            return None, "", None
        code6 = d.zfill(6)[:6]
        ct_map = class_trib_by_code or {}
        if ct_map:
            hit = ct_map.get(code6)
            if not hit:
                return None, code6, f"cClassTrib '{code6}' não encontrado na tabela TB_CLASS_TRIB do banco."
            return hit["id"], code6, None
        # Fallback para testes sem banco carregado
        return int(code6), code6, None

    return raw_s, raw_s, None


PROTECTED_CFOPS = {"5101", "5401"}
_CST_CSOSN_PROTECTED_KEYS = {"CST", "CST_SOMENTE", "CST_CFE", "CSOSN", "CSOSN_CFE"}


def _norm_cfop4(val: Any) -> str:
    d = _digits_only(val)
    return d.zfill(4)[:4] if d else ""


def _norm_code3(val: Any) -> str:
    d = _digits_only(val)
    return d.zfill(3)[:3] if d else ""


def simulate_tax_updates(
    products: List[Dict[str, Any]],
    sheet_rows: List[Dict[str, str]],
    match_field: str,
    match_column: str,
    target_mappings: Dict[str, str],
    class_trib_by_code: Optional[Dict[str, Dict[str, Any]]] = None,
    secondary_match_field: Optional[str] = None,
    secondary_match_column: Optional[str] = None,
    only_fill_empty: bool = False,
    auto_adjust_csosn_cfop: bool = False,
) -> Dict[str, Any]:
    """
    Cruza a planilha do contador com os produtos da `V_ESTOQUE`, calcula a prévia
    exata das alterações (valor anterior -> valor novo) e gera o script SQL seguro
    para `TB_EST_PRODUTO`, `TB_ESTOQUE`, `TB_EST_TRIBUTOS` e `TB_EST_TRIBUTOS_NFCE`.
    """
    active_mappings = {
        col: tkey for col, tkey in (target_mappings or {}).items()
        if tkey and tkey in TARGET_FIELD_BY_KEY
    }
    if not active_mappings:
        raise ValueError("Vincule pelo menos uma coluna da planilha a um campo tributário do sistema.")
    if not match_field or match_field not in MATCH_FIELD_BY_KEY or not match_column:
        raise ValueError("Escolha a condição de aplicação (campo do sistema e coluna da planilha).")

    use_secondary = bool(
        secondary_match_field
        and secondary_match_field in MATCH_FIELD_BY_KEY
        and secondary_match_column
    )

    # 1. Agrupa as regras da planilha pela chave de condição
    rules_by_key: Dict[Tuple[str, ...], Dict[str, Tuple[Any, str]]] = {}
    warnings: List[str] = []
    seen_warnings = set()
    conflicts_count = 0

    def _add_warn(msg: str) -> None:
        if msg not in seen_warnings:
            seen_warnings.add(msg)
            warnings.append(msg)

    for row_idx, srow in enumerate(sheet_rows, start=1):
        k1 = normalize_match_value(match_field, srow.get(match_column, ""))
        if not k1:
            continue
        if use_secondary:
            k2 = normalize_match_value(secondary_match_field or "", srow.get(secondary_match_column or "", ""))
            if not k2:
                continue
            rule_key: Tuple[str, ...] = (k1, k2)
        else:
            rule_key = (k1,)

        parsed_vals: Dict[str, Tuple[Any, str]] = {}
        raw_by_tkey: Dict[str, Any] = {}
        for s_col, t_key in active_mappings.items():
            raw_cell = srow.get(s_col, "")
            sql_v, disp_v, err = format_target_value(t_key, raw_cell, class_trib_by_code)
            if err:
                _add_warn(err)
                continue
            if sql_v is not None:
                parsed_vals[t_key] = (sql_v, disp_v)
                raw_by_tkey[t_key] = raw_cell

        # Espelhamento automático (ex.: CST -> CST_CFE e cClassTrib NF-e -> cClassTrib NFC-e)
        # Se a coluna secundária não foi preenchida nesta linha, herda automaticamente o mesmo valor
        for t_key in list(parsed_vals.keys()):
            for extra_key in TARGET_FIELD_BY_KEY[t_key].get("also_targets") or []:
                if extra_key in TARGET_FIELD_BY_KEY and extra_key not in parsed_vals:
                    ex_sql_v, ex_disp_v, ex_err = format_target_value(extra_key, raw_by_tkey[t_key], class_trib_by_code)
                    if not ex_err and ex_sql_v is not None:
                        parsed_vals[extra_key] = (ex_sql_v, ex_disp_v)

        if not parsed_vals:
            continue

        if rule_key not in rules_by_key:
            rules_by_key[rule_key] = parsed_vals
        else:
            existing = rules_by_key[rule_key]
            for tk_k, (sv, dv) in parsed_vals.items():
                if tk_k in existing and existing[tk_k][1] != dv:
                    conflicts_count += 1
                    _add_warn(
                        f"Conflito na planilha para {match_field}={k1} no campo {tk_k}: "
                        f"'{existing[tk_k][1]}' vs '{dv}' (mantido o primeiro; se cada produto tiver regra própria, use condição por Descrição)."
                    )
                elif tk_k not in existing:
                    existing[tk_k] = (sv, dv)

    # 2. Aplica regras sobre os produtos da V_ESTOQUE
    matched_rule_keys = set()
    changes: List[Dict[str, Any]] = []
    sql_statements: List[str] = []
    protected_cfop_items: List[Dict[str, str]] = []
    matched_products_count = 0
    unchanged_products_count = 0
    trans_060_to_000_count = 0
    trans_other_to_060_count = 0

    for prod in products:
        p_k1 = normalize_match_value(match_field, prod.get(MATCH_FIELD_BY_KEY[match_field]["view_col"], ""))
        if not p_k1:
            continue
        if use_secondary:
            p_k2 = normalize_match_value(
                secondary_match_field or "",
                prod.get(MATCH_FIELD_BY_KEY[secondary_match_field or ""]["view_col"], ""),
            )
            p_key: Tuple[str, ...] = (p_k1, p_k2)
        else:
            p_key = (p_k1,)

        rule = rules_by_key.get(p_key)
        if not rule:
            continue

        matched_rule_keys.add(p_key)
        matched_products_count += 1

        id_est = prod.get("ID_ESTOQUE", "")
        id_ident = prod.get("ID_IDENTIFICADOR", "")
        if not str(id_est).isdigit():
            continue

        cur_cfop = _norm_cfop4(prod.get("CFOP", ""))
        cur_cfop_nf = _norm_cfop4(prod.get("CFOP_NF", ""))
        cur_cst_norm = _norm_code3(prod.get("CST", ""))
        cur_csosn_norm = _norm_code3(prod.get("CSOSN", ""))
        cur_csosn_cfe_norm = _norm_code3(prod.get("CSOSN_CFE", ""))

        protected_cfop_hit = ""
        if cur_cfop in PROTECTED_CFOPS:
            protected_cfop_hit = cur_cfop
        elif cur_cfop_nf in PROTECTED_CFOPS:
            protected_cfop_hit = cur_cfop_nf

        by_table_sets: Dict[str, List[Tuple[str, Any, str]]] = {}
        field_diffs: List[Dict[str, str]] = []
        blocked_tax_changes: List[str] = []
        new_cst_from_rule: Optional[str] = None
        explicitly_changed_keys = set()

        for t_key, (sql_v, disp_v) in rule.items():
            spec = TARGET_FIELD_BY_KEY[t_key]
            if spec["kind"] == "class_trib_code":
                cur_disp = str(prod.get(spec["view_col"] + "_CODE") or "").strip()
                cur_raw = str(prod.get(spec["view_col"]) or "").strip()
            else:
                cur_raw = str(prod.get(spec["view_col"]) or "").strip()
                cur_disp = cur_raw

            # Proteção CFOP 5101 / 5401: nunca alterar CST nem CSOSN
            if protected_cfop_hit and t_key in _CST_CSOSN_PROTECTED_KEYS:
                if cur_raw.upper() != str(sql_v).upper():
                    blocked_tax_changes.append(f"{spec['column']}: {cur_disp or '(vazio)'} → {disp_v}")
                continue

            if only_fill_empty and cur_raw and cur_raw.lower() != "<null>":
                continue

            # Verifica se já está igual ao novo valor
            if spec["kind"] == "class_trib_code":
                if cur_raw.isdigit() and int(cur_raw) == int(sql_v):
                    continue
            elif spec["kind"] == "decimal":
                cur_dec = _to_decimal_str(cur_raw)
                if cur_dec is not None and abs(float(cur_dec) - float(sql_v)) < 0.0001:
                    continue
            else:
                if cur_raw.upper() == str(sql_v).upper():
                    continue

            if t_key in ("CST", "CST_SOMENTE"):
                new_cst_from_rule = str(sql_v)

            explicitly_changed_keys.add(t_key)
            by_table_sets.setdefault(spec["table"], []).append((spec["column"], sql_v, spec["kind"]))
            disp_col = spec["view_col"] if spec["column"] == "ID_CLASS_TRIB" else spec["column"]
            field_diffs.append(
                {
                    "field": t_key,
                    "table": spec["table"],
                    "column": disp_col,
                    "old": cur_disp or "(vazio)",
                    "new": disp_v,
                }
            )

        if protected_cfop_hit and blocked_tax_changes:
            protected_cfop_items.append(
                {
                    "id_estoque": str(id_est),
                    "produto": str(prod.get("PROD_SERV") or "").strip(),
                    "ncm": str(prod.get("COD_NCM") or "").strip(),
                    "cfop_atual": cur_cfop or "(vazio)",
                    "cfop_nf_atual": cur_cfop_nf or "(vazio)",
                    "cst_atual": cur_cst_norm or "(vazio)",
                    "csosn_atual": cur_csosn_norm or "(vazio)",
                    "alteracao_bloqueada": "  •  ".join(blocked_tax_changes),
                    "motivo": f"CFOP {protected_cfop_hit} protegido — CST/CSOSN mantidos para conferência do cliente",
                }
            )

        # Regra inteligente de transição de CST (apenas para itens NÃO protegidos por 5101/5401):
        #   - 060 -> 000: CSOSN / CSOSN_CFE de 500 -> 102 e CFOP -> 5102 (e CFOP_NF -> 5102 se preenchido)
        #   - qualquer outro -> 060: CSOSN / CSOSN_CFE -> 500 e CFOP -> 5405 (e CFOP_NF -> 5405 se preenchido)
        if not protected_cfop_hit and new_cst_from_rule:
            auto_updates: List[Tuple[str, str, str]] = []  # (target_key, new_val, cur_disp)
            is_060_to_000 = (cur_cst_norm == "060" and new_cst_from_rule == "000")
            is_other_to_060 = (cur_cst_norm != "060" and new_cst_from_rule == "060")

            if is_060_to_000:
                if "CSOSN" not in rule and cur_csosn_norm == "500":
                    auto_updates.append(("CSOSN", "102", cur_csosn_norm))
                if "CSOSN_CFE" not in rule and cur_csosn_cfe_norm == "500":
                    auto_updates.append(("CSOSN_CFE", "102", cur_csosn_cfe_norm))
                if "CFOP" not in rule and cur_cfop != "5102":
                    auto_updates.append(("CFOP", "5102", cur_cfop))
                if "CFOP_NF" not in rule and cur_cfop_nf and cur_cfop_nf != "5102":
                    auto_updates.append(("CFOP_NF", "5102", cur_cfop_nf))
                if auto_updates:
                    trans_060_to_000_count += 1
            elif is_other_to_060:
                if "CSOSN" not in rule and cur_csosn_norm != "500":
                    auto_updates.append(("CSOSN", "500", cur_csosn_norm))
                if "CSOSN_CFE" not in rule and cur_csosn_cfe_norm != "500":
                    auto_updates.append(("CSOSN_CFE", "500", cur_csosn_cfe_norm))
                if "CFOP" not in rule and cur_cfop != "5405":
                    auto_updates.append(("CFOP", "5405", cur_cfop))
                if "CFOP_NF" not in rule and cur_cfop_nf and cur_cfop_nf != "5405":
                    auto_updates.append(("CFOP_NF", "5405", cur_cfop_nf))
                if auto_updates:
                    trans_other_to_060_count += 1

            if auto_adjust_csosn_cfop and auto_updates:
                for a_key, a_val, a_cur in auto_updates:
                    if a_key in explicitly_changed_keys:
                        continue
                    a_spec = TARGET_FIELD_BY_KEY[a_key]
                    by_table_sets.setdefault(a_spec["table"], []).append((a_spec["column"], a_val, a_spec["kind"]))
                    field_diffs.append(
                        {
                            "field": a_key,
                            "table": a_spec["table"],
                            "column": f"{a_spec['column']} (auto)",
                            "old": a_cur or "(vazio)",
                            "new": a_val,
                        }
                    )

        if not field_diffs:
            unchanged_products_count += 1
            continue

        # Gera SQL por tabela real
        for tbl_name, col_vals in by_table_sets.items():
            if tbl_name in ("TB_EST_TRIBUTOS", "TB_EST_TRIBUTOS_NFCE"):
                # Se a tabela de tributos CBS/IBS ainda não tem linha para ID_ESTOQUE, precisamos de ID_CLASS_TRIB
                cols_dict = {c: (v, k) for c, v, k in col_vals}
                if "ID_CLASS_TRIB" in cols_dict:
                    col_names = ["ID_ESTOQUE"] + list(cols_dict.keys())
                    val_exprs = [str(id_est)]
                    for c_n, (v_n, k_n) in cols_dict.items():
                        val_exprs.append(str(v_n) if k_n in ("class_trib_code", "decimal") else _sql_quote(str(v_n)))
                    sql_statements.append(
                        f"UPDATE OR INSERT INTO {tbl_name} ({', '.join(col_names)}) "
                        f"VALUES ({', '.join(val_exprs)}) MATCHING (ID_ESTOQUE);"
                    )
                else:
                    set_parts = [
                        f"{c_n} = {v_n if k_n in ('class_trib_code', 'decimal') else _sql_quote(str(v_n))}"
                        for c_n, v_n, k_n in col_vals
                    ]
                    sql_statements.append(f"UPDATE {tbl_name} SET {', '.join(set_parts)} WHERE ID_ESTOQUE = {id_est};")
            elif tbl_name == "TB_EST_PRODUTO":
                if not str(id_ident).isdigit():
                    continue
                set_parts = [
                    f"{c_n} = {v_n if k_n == 'decimal' else _sql_quote(str(v_n))}"
                    for c_n, v_n, k_n in col_vals
                ]
                sql_statements.append(
                    f"UPDATE TB_EST_PRODUTO SET {', '.join(set_parts)} WHERE ID_IDENTIFICADOR = {id_ident};"
                )
            elif tbl_name == "TB_ESTOQUE":
                set_parts = [
                    f"{c_n} = {v_n if k_n == 'decimal' else _sql_quote(str(v_n))}"
                    for c_n, v_n, k_n in col_vals
                ]
                sql_statements.append(
                    f"UPDATE TB_ESTOQUE SET {', '.join(set_parts)} WHERE ID_ESTOQUE = {id_est};"
                )

        resumo_alt = "  •  ".join(f"{d['column']}: {d['old']} → {d['new']}" for d in field_diffs)
        changes.append(
            {
                "id_estoque": id_est,
                "id_identificador": id_ident,
                "produto": prod.get("PROD_SERV", ""),
                "ncm": prod.get("COD_NCM", ""),
                "condicao": " / ".join(p_key),
                "resumo": resumo_alt,
                "diffs": field_diffs,
            }
        )

    if protected_cfop_items:
        _add_warn(
            f"{len(protected_cfop_items)} produto(s) com CFOP 5101/5401 tiveram CST/CSOSN protegidos "
            f"(não alterados). Gere o 'Relatório CFOP 5101/5401' para conferência do cliente."
        )

    unmatched_rules = len(rules_by_key) - len(matched_rule_keys)
    trans_total = trans_060_to_000_count + trans_other_to_060_count

    return {
        "changes": changes,
        "sqlStatements": sql_statements,
        "warnings": warnings,
        "protectedCfopItems": protected_cfop_items,
        "transitionSuggestions": {
            "countTotal": trans_total,
            "count060To000": trans_060_to_000_count,
            "countOtherTo060": trans_other_to_060_count,
            "autoAdjustApplied": bool(auto_adjust_csosn_cfop),
        },
        "summary": {
            "totalProductsInDb": len(products),
            "totalRulesInSheet": len(rules_by_key),
            "matchedProductsCount": matched_products_count,
            "productsWithChangesCount": len(changes),
            "unchangedProductsCount": unchanged_products_count,
            "unmatchedRulesCount": unmatched_rules,
            "sqlStatementsCount": len(sql_statements),
            "conflictsCount": conflicts_count,
            "protectedCfopCount": len(protected_cfop_items),
            "transitionSuggestionsCount": trans_total,
        },
    }


def build_sql_script_text(sql_statements: List[str], metadata_lines: Optional[List[str]] = None) -> str:
    header = [
        "-- ============================================================================",
        "-- Script de Atualização Tributária gerado pelo ConfereFiscal",
        f"-- Data/Hora: {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}",
    ]
    for ln in metadata_lines or []:
        header.append(f"-- {ln}")
    header.append("-- ============================================================================")
    header.append("")
    return "\n".join(header + sql_statements + ["", "COMMIT;", ""])


def apply_tax_updates_to_firebird(
    fdb_path: str,
    sql_statements: List[str],
    host: str = "127.0.0.1",
    port: int = 3050,
    user: str = "SYSDBA",
    password: str = "masterkey",
    create_backup: bool = True,
) -> Dict[str, Any]:
    """
    Aplica as atualizações tributárias no banco Firebird (.FDB) dentro de uma transação
    única com COMMIT ao final. Opcionalmente gera cópia de backup antes de gravar.
    """
    if not sql_statements:
        return {"ok": False, "error": "Não há alterações pendentes para aplicar no banco."}

    isql, dsn = _build_fb_dsn(fdb_path, host=host, port=port)
    clean_path = re.sub(r"^(?:localhost|127\.0\.0\.1)(?:/\d+)?:", "", str(fdb_path or "").strip(), flags=re.IGNORECASE)
    fdb_file = Path(clean_path)

    backup_path_str = ""
    if create_backup and fdb_file.exists():
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_file = fdb_file.with_name(f"{fdb_file.stem}_backup_{ts}{fdb_file.suffix}")
        shutil.copy2(fdb_file, backup_file)
        backup_path_str = str(backup_file)

    script = "SET AUTODDL OFF;\n" + "\n".join(sql_statements) + "\nCOMMIT;\nEXIT;\n"
    _run_isql(isql, dsn, user, password, script, timeout=180)

    return {
        "ok": True,
        "executedCount": len(sql_statements),
        "backupPath": backup_path_str,
    }
