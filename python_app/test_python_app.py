import unittest
from pathlib import Path

from python_app.database_manager import (
    LocalDatabaseManager,
    ROOT_DIR,
    inspect_fdb_ods_header,
    detect_local_firebird_installations,
    normalize_iso_date,
)
from python_app.fiscal_parsers import (
    extract_xml_containers,
    extract_xml_from_folder,
    analyze_extracted_xmls,
    parse_sales_pdf_bytes,
    perform_local_ocr_pdf_bytes,
)
from python_app.reconciliation_engine import (
    run_reconciliation,
    generate_csv_export_bytes,
    generate_xlsx_export_bytes,
    generate_pdf_export_bytes,
)


class TestConfereFiscalPythonApp(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db = LocalDatabaseManager()
        cls.examples_dir = ROOT_DIR / "exemplos"

    def test_01_local_database_crud_and_seed(self) -> None:
        # 1. Restaura os 10 documentos padrão na base local
        seeded_count = self.db.seed_default_sales_data()
        self.assertEqual(seeded_count, 10)

        overview = self.db.get_database_overview()
        self.assertTrue(Path(overview["databasePath"]).exists())
        self.assertEqual(overview["totalDocuments"], 10)

        # 2. Testa inserção de um novo registro na base local
        inserted = self.db.upsert_sale_record(
            {
                "NUM_DOCUMENTO": "9901",
                "SERIE_DOC": "1",
                "MODELO_FISCAL": "65",
                "CHAVE_NFE": "35260312345678000195650010000099011000099019",
                "DT_EMISSAO": "2026-03-20T10:15:00",
                "DT_AUTORIZACAO": "2026-03-20T10:15:05",
                "VLR_TOTAL_NF": 345.67,
                "VLR_DESCONTO": 5.00,
                "DESC_MEIO_PAGTO": "PIX",
                "SITUACAO_DOC": "A",
                "CPF_CNPJ_DEST": "12345678909",
                "OBSERVACOES": "Registro inserido pelo teste automatizado Python",
            }
        )
        self.assertEqual(int(inserted["NUM_DOCUMENTO"]), 9901)
        self.assertAlmostEqual(float(inserted["VLR_TOTAL_NF"]), 345.67, places=2)

        # 3. Testa edição do registro recém-criado
        updated = self.db.upsert_sale_record(
            {
                "ID_DOC": inserted["ID_DOC"],
                "NUM_DOCUMENTO": "9901",
                "SERIE_DOC": "1",
                "MODELO_FISCAL": "65",
                "CHAVE_NFE": "35260312345678000195650010000099011000099019",
                "DT_EMISSAO": "2026-03-20T10:15:00",
                "DT_AUTORIZACAO": "2026-03-20T10:15:05",
                "VLR_TOTAL_NF": 400.00,
                "DESC_MEIO_PAGTO": "Cartão de Crédito",
                "SITUACAO_DOC": "A",
            }
        )
        self.assertAlmostEqual(float(updated["VLR_TOTAL_NF"]), 400.00, places=2)
        self.assertEqual(updated["DESC_MEIO_PAGTO"], "Cartão de Crédito")

        # 4. Testa filtro de busca e exclusão do registro temporário
        found = self.db.list_sales_records({"search": "9901"})
        self.assertEqual(len(found), 1)

        deleted = self.db.delete_sale_record(int(inserted["ID_DOC"]))
        self.assertTrue(deleted)
        self.assertEqual(self.db.get_database_overview()["totalDocuments"], 10)

    def test_02_sql_console_and_firebird_ods_inspection(self) -> None:
        # Suporte à sintaxe Firebird SELECT FIRST N
        res = self.db.execute_read_only_sql(
            "SELECT FIRST 5 ID_DOC, NUM_DOCUMENTO, VLR_TOTAL_NF, SITUACAO_DOC FROM TB_DOC_FISCAL_SAIDA ORDER BY ID_DOC"
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["rowCount"], 5)

        # Bloqueio de comandos destrutivos no console SQL
        with self.assertRaises(ValueError):
            self.db.execute_read_only_sql("DELETE FROM TB_DOC_FISCAL_SAIDA")

        # Inspeção binária de cabeçalho Firebird 2.5 (ODS 11.2) e Firebird 5.0 (ODS 13.1)
        fb25 = inspect_fdb_ods_header(str(self.examples_dir / "demo_fb25.fdb"))
        self.assertTrue(fb25["exists"])
        self.assertTrue(fb25["validHeader"])
        self.assertEqual(fb25["versionFamily"], "2.5")
        self.assertEqual(fb25["odsVersion"], "11.2")

        fb50 = inspect_fdb_ods_header(str(self.examples_dir / "demo_fb50.fdb"))
        self.assertTrue(fb50["exists"])
        self.assertTrue(fb50["validHeader"])
        self.assertEqual(fb50["versionFamily"], "5.0")
        self.assertEqual(fb50["odsVersion"], "13.1")

        # Verifica descoberta de instalações locais do Firebird
        installations = detect_local_firebird_installations()
        self.assertIsInstance(installations, list)

    def test_03_xml_zip_rar_and_db_import(self) -> None:
        zip_bytes = (self.examples_dir / "pacote_vendas_exemplo.zip").read_bytes()
        rar_bytes = (self.examples_dir / "pacote_vendas_exemplo.rar").read_bytes()

        ext_zip = extract_xml_containers([{"name": "pacote_vendas_exemplo.zip", "buffer": zip_bytes}])
        self.assertEqual(len(ext_zip["xmlEntries"]), 14)

        ext_rar = extract_xml_containers([{"name": "pacote_vendas_exemplo.rar", "buffer": rar_bytes}])
        self.assertGreaterEqual(len(ext_rar["xmlEntries"]), 13)

        ana = analyze_extracted_xmls(ext_zip["xmlEntries"])
        summary = ana["summary"]
        self.assertEqual(summary["authorizedSalesCount"], 8)
        self.assertEqual(summary["canceledCount"], 1)
        self.assertEqual(summary["deniedCount"], 1)
        self.assertEqual(summary["duplicateCount"], 1)
        self.assertEqual(summary["nonSaleCount"], 1)
        self.assertEqual(summary["invalidCount"], 1)
        self.assertEqual(summary["linkedCancelEventsCount"], 1)

        # Sincroniza os XMLs válidos de venda para dentro da Base Local Python
        stats = self.db.import_xml_documents_into_local_db(ana["documents"], replace_existing=False)
        # O Doc 1010 (presente no XML e ausente no seed inicial) deve ser inserido na base local
        self.assertGreaterEqual(stats["inserted"], 1)
        # Restaura os 10 originais para o teste de conciliação de 3 vias
        self.db.seed_default_sales_data()

    def test_04_pdf_ocr_reconciliation_and_exports(self) -> None:
        zip_bytes = (self.examples_dir / "pacote_vendas_exemplo.zip").read_bytes()
        ext_zip = extract_xml_containers([{"name": "pacote_vendas_exemplo.zip", "buffer": zip_bytes}])
        xml_docs = analyze_extracted_xmls(ext_zip["xmlEntries"])["documents"]

        pdf_bytes = (self.examples_dir / "relatorio_vendas_exemplo.pdf").read_bytes()
        pdf_res = parse_sales_pdf_bytes(pdf_bytes, "relatorio_vendas_exemplo.pdf")
        self.assertFalse(pdf_res["isScannedImagePdf"])
        self.assertEqual(len(pdf_res["records"]), 9)

        ocr_bytes = (self.examples_dir / "relatorio_digitalizado_ocr.pdf").read_bytes()
        ocr_detect = parse_sales_pdf_bytes(ocr_bytes, "relatorio_digitalizado_ocr.pdf")
        self.assertTrue(ocr_detect["isScannedImagePdf"])
        ocr_done = perform_local_ocr_pdf_bytes(ocr_bytes, "relatorio_digitalizado_ocr.pdf")
        self.assertTrue(ocr_done["ocrExecuted"])
        self.assertEqual(len(ocr_done["records"]), 9)

        fb_records = self.db.query_mapped_sales(limit=5000)["records"]
        self.assertEqual(len(fb_records), 10)

        # Conciliação por Data de Emissão (issueDate)
        rec_issue = run_reconciliation(
            xml_documents=xml_docs,
            pdf_records=pdf_res["records"],
            firebird_records=fb_records,
            options={"dateField": "issueDate", "comparePayment": True, "firebirdEnabled": True},
        )
        cats_issue = {c["code"]: c["count"] for c in rec_issue["summary"]["categories"]}
        self.assertGreaterEqual(cats_issue["CONCILIADO"], 2)
        self.assertGreaterEqual(cats_issue["SOMENTE_XML"], 1)
        self.assertGreaterEqual(cats_issue["SOMENTE_PDF"], 1)
        self.assertGreaterEqual(cats_issue["DIVERGENCIA_DATA"], 1)
        self.assertGreaterEqual(cats_issue["DIVERGENCIA_VALOR"], 1)
        self.assertGreaterEqual(cats_issue["DIVERGENCIA_IDENTIFICACAO"], 1)
        self.assertGreaterEqual(cats_issue["CANCELADO_DENEGADO_INVALIDO"], 3)
        self.assertGreaterEqual(cats_issue["POSSIVEL_DUPLICIDADE"], 1)
        self.assertGreaterEqual(cats_issue["REVISAO_MANUAL"], 1)

        # Alterna para Data de Autorização (authDate) -> Doc 1004 passa a convergir na data
        rec_auth = run_reconciliation(
            xml_documents=xml_docs,
            pdf_records=pdf_res["records"],
            firebird_records=fb_records,
            options={"dateField": "authDate", "comparePayment": True, "firebirdEnabled": True},
        )
        doc1004_issue = next(i for i in rec_issue["items"] if i["documentNumber"] == "1004")
        doc1004_auth = next(i for i in rec_auth["items"] if i["documentNumber"] == "1004")
        self.assertEqual(doc1004_issue["category"], "DIVERGENCIA_DATA")
        self.assertEqual(doc1004_auth["category"], "CONCILIADO")

        # Exportações CSV, XLSX e PDF
        csv_b = generate_csv_export_bytes(
            rec_issue["items"], rec_issue["summary"], {"executedAt": rec_issue["executedAt"]}, rec_issue.get("auditDashboard")
        )
        xlsx_b = generate_xlsx_export_bytes(
            rec_issue["items"], rec_issue["summary"], rec_issue.get("auditDashboard")
        )
        pdf_b = generate_pdf_export_bytes(
            rec_issue["items"], rec_issue["summary"], {"executedAt": rec_issue["executedAt"]}, rec_issue.get("auditDashboard")
        )

        self.assertTrue(len(csv_b) > 500)
        self.assertEqual(xlsx_b[:2], b"PK")
        self.assertTrue(pdf_b.startswith(b"%PDF-1.4"))

        # Valida estrutura do auditDashboard (KPIs, Comparativo Triplo, CFOP/NCM, 101/102 e Matriz de Divergências)
        ad = rec_issue["auditDashboard"]
        self.assertIn("kpiCards", ad)
        self.assertIn("tripleComparison", ad)
        self.assertIn("fiscalGroupings", ad)
        self.assertIn("separateEvents", ad)
        self.assertIn("divergenceMatrix", ad)
        self.assertGreater(len(ad["divergenceMatrix"]), 0)
        first_div = ad["divergenceMatrix"][0]
        for mandatory_col in ("nf_numero", "id_nfe", "dt_emissao", "data_hora_sefaz", "status_des", "valor", "origem_falha"):
            self.assertIn(mandatory_col, first_div)

    def test_05_inutilizacao_102_xml_and_clipp_audit_dataset(self) -> None:
        inut_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <procInutNFe versao="4.00" xmlns="http://www.portalfiscal.inf.br/nfe">
          <inutNFe versao="4.00">
            <infInut Id="ID35261234567800019565001000001050000001055">
              <tpAmb>1</tpAmb>
              <xServ>INUTILIZAR</xServ>
              <cUF>35</cUF>
              <ano>26</ano>
              <CNPJ>12345678000195</CNPJ>
              <mod>65</mod>
              <serie>1</serie>
              <nNFIni>1050</nNFIni>
              <nNFFin>1055</nNFFin>
              <xJust>Quebra de sequencia na numeracao do PDV</xJust>
            </infInut>
          </inutNFe>
          <retInutNFe versao="4.00">
            <infInut>
              <cStat>102</cStat>
              <xMotivo>Inutilizacao de numero homologado</xMotivo>
              <dhRecbto>2026-10-16T18:00:00-03:00</dhRecbto>
              <nProt>135260009999999</nProt>
            </infInut>
          </retInutNFe>
        </procInutNFe>"""
        ext = extract_xml_containers([{"name": "inut_1050_1055.xml", "buffer": inut_xml}])
        ana = analyze_extracted_xmls(ext["xmlEntries"])
        self.assertEqual(ana["summary"]["inutilizedCount"], 1)
        doc_inut = ana["documents"][0]
        self.assertEqual(doc_inut["status"], "INUTILIZADO")
        self.assertEqual(doc_inut["cStat"], "102")

        audit_ds = self.db.query_clipp_audit_dataset()
        self.assertIn("totalBancoEmissao", audit_ds)
        self.assertIn("totalBancoAutorizacao", audit_ds)
        self.assertIn("dPlus1Records", audit_ds)
        self.assertIn("canceledAndInutilized", audit_ds)

    def test_06_folder_extraction_and_br_date_normalization(self) -> None:
        # 1. Normalização de datas brasileiras e datas Firebird sem zero à esquerda
        self.assertEqual(normalize_iso_date("2026-2-07"), "2026-02-07")
        self.assertEqual(normalize_iso_date("2026-2-7"), "2026-02-07")
        self.assertEqual(normalize_iso_date("01/10/2026"), "2026-10-01")
        self.assertEqual(normalize_iso_date("31-10-2026"), "2026-10-31")

        # 2. Extração a partir de pasta contendo .zip/.rar e diretamente de arquivo .zip
        ext_folder = extract_xml_from_folder(str(self.examples_dir))
        self.assertIn("xmlEntries", ext_folder)
        self.assertGreaterEqual(len(ext_folder["xmlEntries"]), 14)

        ext_single_zip = extract_xml_from_folder(str(self.examples_dir / "pacote_vendas_exemplo.zip"))
        self.assertEqual(len(ext_single_zip["xmlEntries"]), 14)
        ana = analyze_extracted_xmls(ext_single_zip["xmlEntries"])
        self.assertIn("minIssueDate", ana["summary"])
        self.assertIn("maxIssueDate", ana["summary"])

    def test_07_desktop_app_initialization_and_mandatory_period_filter(self) -> None:
        import tkinter as tk
        from python_app.desktop_app import ConfereFiscalDesktopApp

        root = tk.Tk()
        root.withdraw()
        try:
            app = ConfereFiscalDesktopApp(root)
            root.update_idletasks()

            # 1. Ao abrir, valores zerados; importação sempre liberada (o período é preenchido pelos arquivos)
            self.assertFalse(app.period_filter_applied)
            self.assertTrue(app.btn_import_xml_files._enabled)
            self.assertTrue(app.btn_import_pdf._enabled)
            self.assertEqual(app.kpi_bco_emi_val.cget("text"), "R$ 0,00")
            self.assertEqual(app.kpi_bco_aut_val.cget("text"), "R$ 0,00")
            self.assertEqual(app.kpi_xml_val.cget("text"), "R$ 0,00")
            self.assertEqual(app.kpi_pdf_val.cget("text"), "R$ 0,00")

            # 2. Aplica filtro de período válido -> libera importação de XML e carrega valores reais do período
            app.var_dt_inicio.set("01/10/2026")
            app.var_dt_fim.set("31/10/2026")
            app.apply_period_filter()
            root.update_idletasks()

            self.assertTrue(app.period_filter_applied)
            self.assertTrue(app.btn_import_xml_files._enabled)
            self.assertTrue(app.btn_import_xml_folder._enabled)
            self.assertTrue(app.btn_import_pdf._enabled)
            self.assertEqual(app.applied_dt_inicio_iso, "2026-10-01")
            self.assertEqual(app.applied_dt_fim_iso, "2026-10-31")
            self.assertNotEqual(app.kpi_bco_emi_val.cget("text"), "R$ 0,00")
            self.assertNotEqual(app.kpi_bco_aut_val.cget("text"), "R$ 0,00")
            self.assertGreater(float(app.last_db_audit_data.get("totalBancoEmissao", 0.0)), 0.0)
            self.assertGreater(float(app.last_db_audit_data.get("totalBancoAutorizacao", 0.0)), 0.0)

            # 3. Alterna entre abas principais sem erros
            for tab_key in ("overview", "nfe55", "nfce65", "events", "divergences"):
                app.switch_main_tab(tab_key)
                root.update_idletasks()

            # 4. Limpa o período -> volta a R$ 0,00
            app.clear_period_filter()
            root.update_idletasks()
            self.assertFalse(app.period_filter_applied)
            self.assertEqual(app.kpi_bco_emi_val.cget("text"), "R$ 0,00")
        finally:
            root.destroy()


    def test_08_pdf_relatorio_com_fonte_identity_h(self) -> None:
        """Relatório no formato do Clipp: texto em hexadecimal (Identity-H) com tabela ToUnicode."""
        import zlib
        from python_app.fiscal_parsers import parse_sales_pdf_bytes

        def hx(text: str) -> str:  # glyph = código do caractere - 29 (como no Arial do Clipp)
            return "<" + "".join(f"{ord(c) - 29:04X}" for c in text) + ">"

        rows = [
            ["NF Número", "Série", "Mod", "Data", "CFOP", "Cliente", "Total Nota", "ICMS"],
            ["13700", "1", "65", "01/10/2026", "5102", "CLIENTES DIVERSOS", "56,590", "0,000"],
            ["13701", "1", "65", "02/10/2026", "5102", "CLIENTES DIVERSOS", "1.023,840", "0,000"],
            ["Total de documentos:", "2", "Totais:", "1.080,430"],
        ]
        xs = [30, 80, 110, 140, 200, 240, 450, 520]
        ops = []
        y = 780
        for r in rows:
            for x, cell in zip(xs, r):
                ops.append(f"BT /F1 8 Tf {x} {y} Td {hx(cell)} Tj ET")
            y -= 12
        content = zlib.compress("\n".join(ops).encode("latin1"))
        chars = sorted({c for r in rows for cell in r for c in cell})
        cmap = ("1 begincodespacerange <0000> <FFFF> endcodespacerange\n" + f"{len(chars)} beginbfchar\n"
                + "".join(f"<{ord(c) - 29:04X}> <{ord(c):04X}>\n" for c in chars) + "endbfchar")
        cmap_b = cmap.encode("latin1")
        objs = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
            b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(content) + content + b"\nendstream",
            b"<< /Type /Font /Subtype /Type0 /BaseFont /Arial /Encoding /Identity-H /ToUnicode 6 0 R >>",
            b"<< /Length %d >>\nstream\n" % len(cmap_b) + cmap_b + b"\nendstream",
        ]
        pdf = b"%PDF-1.7\n" + b"".join(b"%d 0 obj\n" % (i + 1) + o + b"\nendobj\n" for i, o in enumerate(objs))
        pdf += b"trailer\n<< /Root 1 0 R >>\n%%EOF"

        res = parse_sales_pdf_bytes(pdf, "relatorio_clipp.pdf")
        self.assertFalse(res["isScannedImagePdf"])
        self.assertEqual(len(res["records"]), 2)
        self.assertEqual(res["records"][0]["number"], "13700")
        self.assertEqual(res["records"][0]["issueDate"], "2026-10-01")
        self.assertAlmostEqual(res["records"][1]["totalValue"], 1023.84)
        self.assertEqual(res["records"][0]["customer"], "CLIENTES DIVERSOS")
        self.assertEqual(len(res["reportChecks"]), 2)
        self.assertTrue(all(c["ok"] for c in res["reportChecks"]))

    def test_09_export_deduplicated_xmls_zip(self) -> None:
        """Importa dois pacotes sobrepostos com XMLs duplicados e exporta exatamente um de cada em .zip."""
        import io
        import zipfile
        from python_app.fiscal_parsers import export_deduplicated_xmls_zip

        zip_bytes = (self.examples_dir / "pacote_vendas_exemplo.zip").read_bytes()
        ext_two = extract_xml_containers(
            [
                {"name": "lote_parte1.zip", "buffer": zip_bytes},
                {"name": "lote_parte2.zip", "buffer": zip_bytes},
            ]
        )
        # 14 entradas em cada pacote = 28 entradas ao todo
        self.assertEqual(len(ext_two["xmlEntries"]), 28)

        exp = export_deduplicated_xmls_zip(ext_two["xmlEntries"])
        self.assertEqual(exp["totalInputCount"], 28)
        # 1 XML inválido em cada pacote (2 inválidos ignorados) e 14 duplicados removidos -> 12 XMLs únicos válidos
        self.assertEqual(exp["invalidSkippedCount"], 2)
        self.assertEqual(exp["duplicatesRemovedCount"], 14)
        self.assertEqual(exp["exportedCount"], 12)

        with zipfile.ZipFile(io.BytesIO(exp["zipBytes"]), "r") as zf:
            names = zf.namelist()
            self.assertEqual(len(names), 12)
            self.assertEqual(len(set(names)), 12)
            # Reanalisa o ZIP exportado: deve ter 0 duplicados e 0 inválidos
            re_ext = extract_xml_containers([{"name": "exportado_unicos.zip", "buffer": exp["zipBytes"]}])
            re_ana = analyze_extracted_xmls(re_ext["xmlEntries"])
            self.assertEqual(re_ana["summary"]["duplicateCount"], 0)
            self.assertEqual(re_ana["summary"]["invalidCount"], 0)
            self.assertEqual(re_ana["summary"]["authorizedSalesCount"], 8)

        # Testa exportação filtrada por Data de Emissão vs. Data de Autorização (Doc 1004: emissão 15/10, autorização 16/10)
        exp_emi = export_deduplicated_xmls_zip(
            ext_two["xmlEntries"], dt_inicio="2026-10-15", dt_fim="2026-10-15", date_field="issueDate"
        )
        exp_aut = export_deduplicated_xmls_zip(
            ext_two["xmlEntries"], dt_inicio="2026-10-15", dt_fim="2026-10-15", date_field="authDate"
        )
        emi_docs = analyze_extracted_xmls(
            extract_xml_containers([{"name": "emi.zip", "buffer": exp_emi["zipBytes"]}])["xmlEntries"]
        )["documents"]
        aut_docs = analyze_extracted_xmls(
            extract_xml_containers([{"name": "aut.zip", "buffer": exp_aut["zipBytes"]}])["xmlEntries"]
        )["documents"]
        emi_nums = {d.get("number") for d in emi_docs}
        aut_nums = {d.get("number") for d in aut_docs}
        self.assertIn("1004", emi_nums)
        self.assertNotIn("1004", aut_nums)

        exp_aut_16 = export_deduplicated_xmls_zip(
            ext_two["xmlEntries"], dt_inicio="2026-10-16", dt_fim="2026-10-16", date_field="authDate"
        )
        aut16_nums = {
            d.get("number")
            for d in analyze_extracted_xmls(
                extract_xml_containers([{"name": "aut16.zip", "buffer": exp_aut_16["zipBytes"]}])["xmlEntries"]
            )["documents"]
        }
        self.assertIn("1004", aut16_nums)

        # Testa deduplicação estrita por (modelo, número) derivado dos 44 dígitos da chave,
        # mesmo quando os arquivos têm nomes diferentes e chaves diferentes (ex.: contingência vs normal)
        xml_sem_prot = b"""<?xml version="1.0" encoding="UTF-8"?>
        <NFe xmlns="http://www.portalfiscal.inf.br/nfe">
          <infNFe Id="NFe35261012345678000199650010000010019000010012" versao="4.00">
            <ide><mod>65</mod><serie>1</serie><nNF>1001</nNF><dhEmi>2026-10-15T09:15:00-03:00</dhEmi><tpNF>1</tpNF><finNFe>1</finNFe></ide>
            <emit><CNPJ>12345678000199</CNPJ><xNome>TESTE</xNome></emit>
            <total><ICMSTot><vProd>100.00</vProd><vNF>100.00</vNF></ICMSTot></total>
          </infNFe>
        </NFe>"""
        xml_autorizado = b"""<?xml version="1.0" encoding="UTF-8"?>
        <nfeProc xmlns="http://www.portalfiscal.inf.br/nfe" versao="4.00">
          <NFe>
            <infNFe Id="NFe35261012345678000199650010000010011000010015" versao="4.00">
              <ide><mod>65</mod><serie>1</serie><nNF>1001</nNF><dhEmi>2026-10-15T09:15:00-03:00</dhEmi><tpNF>1</tpNF><finNFe>1</finNFe></ide>
              <emit><CNPJ>12345678000199</CNPJ><xNome>TESTE</xNome></emit>
              <total><ICMSTot><vProd>100.00</vProd><vNF>100.00</vNF></ICMSTot></total>
            </infNFe>
          </NFe>
          <protNFe versao="4.00"><infProt><chNFe>35261012345678000199650010000010011000010015</chNFe><dhRecbto>2026-10-15T09:15:04-03:00</dhRecbto><nProt>135260000100101</nProt><cStat>100</cStat><xMotivo>Autorizado o uso da NF-e</xMotivo></infProt></protNFe>
        </nfeProc>"""
        ext_diff = extract_xml_containers(
            [
                {"name": "nomenclatura_A_contingencia.xml", "buffer": xml_sem_prot},
                {"name": "35261012345678000199650010000010011000010015-procNFe.xml", "buffer": xml_autorizado},
            ]
        )
        exp_diff = export_deduplicated_xmls_zip(ext_diff["xmlEntries"], dt_inicio="2026-10-01", dt_fim="2026-10-31", date_field="issueDate")
        self.assertEqual(exp_diff["exportedCount"], 1)
        self.assertEqual(exp_diff["duplicatesRemovedCount"], 1)
        self.assertEqual(exp_diff["exportedFileNames"], ["35261012345678000199650010000010011000010015.xml"])

        # Verifica também que analyze_extracted_xmls mantém o XML AUTORIZADO mesmo quando SEM_PROTOCOLO vem antes
        ana_diff = analyze_extracted_xmls(ext_diff["xmlEntries"])
        self.assertEqual(ana_diff["summary"]["authorizedSalesCount"], 1)
        self.assertEqual(ana_diff["summary"]["duplicateCount"], 1)

        # Verifica filtro de exportação de acordo com banco/relatório (allowed_keys + allowed_model_numbers)
        exp_ref = export_deduplicated_xmls_zip(
            ext_diff["xmlEntries"],
            dt_inicio="2026-10-01",
            dt_fim="2026-10-31",
            date_field="authDate",
            allowed_keys={"35261012345678000199650010000010011000010015"},
            allowed_model_numbers={("65", "1001")},
            only_authorized=True,
        )
        self.assertEqual(exp_ref["exportedCount"], 1)
        self.assertEqual(exp_ref["exportedFileNames"], ["35261012345678000199650010000010011000010015.xml"])

    def test_10_validation_without_database_mode(self) -> None:
        """Valida o modo 'Sem banco de dados' comparando somente XMLs × Relatório PDF."""
        import tkinter as tk
        from python_app.desktop_app import ConfereFiscalDesktopApp

        zip_bytes = (self.examples_dir / "pacote_vendas_exemplo.zip").read_bytes()
        ext_zip = extract_xml_containers([{"name": "pacote_vendas_exemplo.zip", "buffer": zip_bytes}])
        ana = analyze_extracted_xmls(ext_zip["xmlEntries"])

        pdf_bytes = (self.examples_dir / "relatorio_vendas_exemplo.pdf").read_bytes()
        pdf_res = parse_sales_pdf_bytes(pdf_bytes, "relatorio_vendas_exemplo.pdf")

        root = tk.Tk()
        root.withdraw()
        try:
            app = ConfereFiscalDesktopApp(root)
            root.update_idletasks()

            # Ativa modo sem banco
            app.var_validation_mode.set("no_db")
            app._on_validation_mode_changed()
            root.update_idletasks()
            self.assertFalse(app._use_database())
            self.assertEqual(app.db_inputs_frame.winfo_manager(), "")

            # Carrega XMLs e Relatório PDF e aplica período
            app.xml_entries = ext_zip["xmlEntries"]
            app.xml_documents = ana["documents"]
            app.xml_summary = ana["summary"]
            app.pdf_records = pdf_res["records"]
            app.var_dt_inicio.set("01/10/2026")
            app.var_dt_fim.set("31/10/2026")
            app.apply_period_filter()
            root.update_idletasks()

            # Não deve consultar/popular dados do banco
            self.assertEqual(app.last_db_audit_data, {})
            self.assertEqual(app.kpi_bco_emi_val.cget("text"), "—")
            self.assertNotEqual(app.kpi_xml_val.cget("text"), "R$ 0,00")
            self.assertNotEqual(app.kpi_pdf_val.cget("text"), "R$ 0,00")

            # Nenhuma divergência deve acusar "FALTA_BANCO" no modo sem banco
            div_rows = app.audit_dashboard.get("divergenceMatrix") or []
            self.assertTrue(all("FALTA_BANCO" not in (r.get("codigos") or []) for r in div_rows))
            # D+1 deve ser detectado pelos próprios XMLs (nota 1004: emissão 15/10, autorização 16/10)
            d1_nums = {str(d.get("nf_numero")) for d in (app.audit_dashboard.get("dPlus1Records") or [])}
            self.assertIn("1004", d1_nums)
            # Lista de notas da aba NFC-e (65) deve listar os XMLs do período
            self.assertGreater(len(app.tree_docs_65.get_children()), 0)

            # Alterna de volta para "Com banco" -> restaura campos do banco
            app.var_validation_mode.set("with_db")
            app._on_validation_mode_changed()
            root.update_idletasks()
            self.assertTrue(app._use_database())
            self.assertEqual(app.db_inputs_frame.winfo_manager(), "pack")
        finally:
            root.destroy()

    def test_11_tax_spreadsheet_mapping_and_simulation(self) -> None:
        """Valida leitura (.csv e .xlsx), auto-mapeamento, simulação SQL e aba Desktop de Tributação (Planilha)."""
        import tkinter as tk
        from python_app.desktop_app import ConfereFiscalDesktopApp
        from python_app.grid_export import build_xlsx
        from python_app.tax_spreadsheet import (
            build_sql_script_text,
            parse_tax_spreadsheet_bytes,
            simulate_tax_updates,
            suggest_column_mappings,
        )

        # 1) CSV com linhas de título de relatório antes do cabeçalho real
        csv_content = (
            "EMPRESA EXEMPLO LTDA\n"
            "Relatório de Estoque\n"
            "\n"
            "Descrição;CST;CEST;NCM;CST CBS/IBS;cClassTrib NFe;cClassTrib NFCe\n"
            "AGUA MINERAL 500ML;60;0300100;22011000;000;000001;000001\n"
            "REFRIGERANTE COLA 2L;60;0301000;22021000;200;200034;200034\n"
            "REFRIGERANTE LARANJA 2L;60;0301100;22021000;200;200034;200034\n"
        ).encode("utf-8")
        parsed_csv = parse_tax_spreadsheet_bytes(csv_content, "tributacao_contador.csv")
        self.assertEqual(parsed_csv["headerRowIndex"], 3)
        self.assertEqual(parsed_csv["totalRows"], 3)
        self.assertIn("NCM", parsed_csv["headers"])
        self.assertIn("cClassTrib NFe", parsed_csv["headers"])

        # 2) XLSX gerado em memória com build_xlsx (incluindo título/metadados acima do cabeçalho)
        xlsx_bytes = build_xlsx(
            "Planilha Tributação Contador",
            ["Empresa Exemplo"],
            [
                (
                    "Tributacao",
                    ["Descrição", "CST", "CEST", "NCM", "cClassTrib NFe", "cClassTrib NFCe"],
                    [
                        ["AGUA MINERAL 500ML", "60", "0300100", "22011000", "000001", "000001"],
                        ["REFRIGERANTE COLA 2L", "60", "0301000", "22021000", "200034", "200034"],
                    ],
                )
            ],
        )
        parsed_xlsx = parse_tax_spreadsheet_bytes(xlsx_bytes, "tributacao_contador.xlsx")
        self.assertEqual(parsed_xlsx["totalRows"], 2)
        self.assertEqual(parsed_xlsx["rows"][0]["NCM"], "22011000")

        # 3) Sugestão automática de condição (COD_NCM) e vínculo de colunas
        sug = suggest_column_mappings(parsed_csv["headers"])
        self.assertEqual(sug["matchField"], "COD_NCM")
        self.assertEqual(sug["matchColumn"], "NCM")
        self.assertEqual(sug["targetMappings"].get("CST"), "CST")
        self.assertEqual(sug["targetMappings"].get("CEST"), "COD_CEST")
        self.assertEqual(sug["targetMappings"].get("cClassTrib NFe"), "ID_CLASS_TRIB_NFE")
        self.assertEqual(sug["targetMappings"].get("cClassTrib NFCe"), "ID_CLASS_TRIB_NFCE")

        # 4) Simulação contra snapshot fictício da V_ESTOQUE + TB_CLASS_TRIB
        products = [
            {
                "ID_ESTOQUE": "10",
                "ID_IDENTIFICADOR": "10",
                "PROD_SERV": "AGUA MINERAL 500ML",
                "COD_NCM": "22011000",
                "COD_CEST": "",
                "CST": "000",
                "CST_CFE": "",
                "ID_CLASS_TRIB_NFE": "",
                "ID_CLASS_TRIB_NFE_CODE": "",
                "ID_CLASS_TRIB_NFCE": "",
                "ID_CLASS_TRIB_NFCE_CODE": "",
            },
            {
                "ID_ESTOQUE": "11",
                "ID_IDENTIFICADOR": "11",
                "PROD_SERV": "REFRIGERANTE COLA 2L",
                "COD_NCM": "22021000",
                "COD_CEST": "0301000",
                "CST": "060",
                "CST_CFE": "",
                "ID_CLASS_TRIB_NFE": "",
                "ID_CLASS_TRIB_NFE_CODE": "",
                "ID_CLASS_TRIB_NFCE": "",
                "ID_CLASS_TRIB_NFCE_CODE": "",
            },
        ]
        class_trib_map = {
            "000001": {"id": 1, "code": "000001", "cst": "000", "desc": "Tributação integral"},
            "200034": {"id": 42, "code": "200034", "cst": "200", "desc": "Alíquota reduzida"},
        }

        sim_ncm = simulate_tax_updates(
            products,
            parsed_csv["rows"],
            match_field="COD_NCM",
            match_column="NCM",
            target_mappings=sug["targetMappings"],
            class_trib_by_code=class_trib_map,
        )
        self.assertEqual(sim_ncm["summary"]["matchedProductsCount"], 2)
        self.assertEqual(sim_ncm["summary"]["productsWithChangesCount"], 2)
        self.assertGreater(sim_ncm["summary"]["conflictsCount"], 0)
        sql_blob = "\n".join(sim_ncm["sqlStatements"])
        self.assertIn("UPDATE TB_EST_PRODUTO SET", sql_blob)
        self.assertIn("COD_CEST = '0300100'", sql_blob)
        # CST '60' vira '060' com zero à esquerda e preenche tanto CST quanto CST_CFE
        self.assertIn("CST = '060'", sql_blob)
        self.assertIn("CST_CFE = '060'", sql_blob)
        self.assertIn("UPDATE TB_EST_PRODUTO SET CST_CFE = '060' WHERE ID_IDENTIFICADOR = 11;", sql_blob)
        self.assertIn("UPDATE OR INSERT INTO TB_EST_TRIBUTOS (ID_ESTOQUE, ID_CLASS_TRIB) VALUES (10, 1)", sql_blob)
        self.assertIn("UPDATE OR INSERT INTO TB_EST_TRIBUTOS_NFCE (ID_ESTOQUE, ID_CLASS_TRIB) VALUES (11, 42)", sql_blob)

        script_txt = build_sql_script_text(sim_ncm["sqlStatements"], sim_ncm["summary"])
        self.assertIn("COMMIT;", script_txt)

        # 5) Simulação com condição secundária (NCM + Descrição) elimina conflito
        sim_dual = simulate_tax_updates(
            products,
            parsed_csv["rows"],
            match_field="COD_NCM",
            match_column="NCM",
            secondary_match_field="PROD_SERV",
            secondary_match_column="Descrição",
            target_mappings=sug["targetMappings"],
            class_trib_by_code=class_trib_map,
        )
        self.assertEqual(sim_dual["summary"]["conflictsCount"], 0)
        self.assertEqual(sim_dual["summary"]["matchedProductsCount"], 2)

        # 5b) Planilha com coluna única 'cClassTrib' deve preencher automaticamente NF-e e NFC-e
        sug_single_ct = suggest_column_mappings(["NCM", "CST", "cClassTrib"])
        self.assertEqual(sug_single_ct["targetMappings"].get("cClassTrib"), "ID_CLASS_TRIB_NFE")
        sim_single_ct = simulate_tax_updates(
            products,
            [{"NCM": "22011000", "CST": "60", "cClassTrib": "000001"}],
            match_field="COD_NCM",
            match_column="NCM",
            target_mappings={"cClassTrib": "ID_CLASS_TRIB_NFE"},
            class_trib_by_code=class_trib_map,
        )
        sql_single_ct = "\n".join(sim_single_ct["sqlStatements"])
        self.assertIn("UPDATE OR INSERT INTO TB_EST_TRIBUTOS (ID_ESTOQUE, ID_CLASS_TRIB) VALUES (10, 1)", sql_single_ct)
        self.assertIn("UPDATE OR INSERT INTO TB_EST_TRIBUTOS_NFCE (ID_ESTOQUE, ID_CLASS_TRIB) VALUES (10, 1)", sql_single_ct)

        # 6) Valida inicialização da aba "Tributação (Planilha)" na interface Desktop
        root = tk.Tk()
        root.withdraw()
        try:
            app = ConfereFiscalDesktopApp(root)
            root.update_idletasks()
            self.assertIn("tax_sheet", app.tab_frames)
            app.switch_main_tab("tax_sheet")
            root.update_idletasks()
            self.assertEqual(app.active_tab_key, "tax_sheet")
        finally:
            root.destroy()

    def test_12_tax_transition_rules_and_cfop_5101_5401_protection(self) -> None:
        """Valida regras de transição CST (060→000 e outro→060) para CSOSN/CFOP e proteção de CFOP 5101/5401."""
        from python_app.tax_spreadsheet import simulate_tax_updates

        sheet_rows = [
            {"NCM": "22011000", "CST": "0", "CEST": "0300100"},    # 060 -> 000
            {"NCM": "22021000", "CST": "60", "CEST": "0301000"},   # 000 -> 060
            {"NCM": "19059090", "CST": "60", "CEST": "1706200"},   # CFOP 5101 protegido
            {"NCM": "21069090", "CST": "0", "CEST": "1709900"},    # CFOP_NF 5401 protegido
        ]
        products = [
            {
                "ID_ESTOQUE": "101", "ID_IDENTIFICADOR": "101", "PROD_SERV": "PRODUTO ST PARA TRIBUTADO",
                "COD_NCM": "22011000", "COD_CEST": "", "CST": "060", "CST_CFE": "060",
                "CSOSN": "500", "CSOSN_CFE": "500", "CFOP": "5405", "CFOP_NF": "5405",
            },
            {
                "ID_ESTOQUE": "102", "ID_IDENTIFICADOR": "102", "PROD_SERV": "PRODUTO TRIBUTADO PARA ST",
                "COD_NCM": "22021000", "COD_CEST": "", "CST": "000", "CST_CFE": "000",
                "CSOSN": "102", "CSOSN_CFE": "102", "CFOP": "5102", "CFOP_NF": "5102",
            },
            {
                "ID_ESTOQUE": "103", "ID_IDENTIFICADOR": "103", "PROD_SERV": "PRODUCAO PROPRIA 5101",
                "COD_NCM": "19059090", "COD_CEST": "", "CST": "000", "CST_CFE": "000",
                "CSOSN": "102", "CSOSN_CFE": "102", "CFOP": "5101", "CFOP_NF": "5101",
            },
            {
                "ID_ESTOQUE": "104", "ID_IDENTIFICADOR": "104", "PROD_SERV": "PRODUCAO PROPRIA ST 5401",
                "COD_NCM": "21069090", "COD_CEST": "", "CST": "060", "CST_CFE": "060",
                "CSOSN": "500", "CSOSN_CFE": "500", "CFOP": "5405", "CFOP_NF": "5401",
            },
        ]
        mappings = {"CST": "CST", "CEST": "COD_CEST"}

        # 1) Sem ajuste automático: detecta sugestões, mas não muda CSOSN/CFOP ainda
        sim_off = simulate_tax_updates(
            products, sheet_rows, "COD_NCM", "NCM", mappings, auto_adjust_csosn_cfop=False
        )
        self.assertEqual(sim_off["transitionSuggestions"]["count060To000"], 1)
        self.assertEqual(sim_off["transitionSuggestions"]["countOtherTo060"], 1)
        self.assertEqual(sim_off["transitionSuggestions"]["countTotal"], 2)
        self.assertFalse(sim_off["transitionSuggestions"]["autoAdjustApplied"])
        sql_off = "\n".join(sim_off["sqlStatements"])
        self.assertNotIn("CSOSN =", sql_off)
        self.assertNotIn("CFOP =", sql_off)

        # 2) Com ajuste automático: aplica 060->000 (CSOSN/CSOSN_CFE=102, CFOP=5102) e outro->060 (CSOSN/CSOSN_CFE=500, CFOP=5405)
        sim_on = simulate_tax_updates(
            products, sheet_rows, "COD_NCM", "NCM", mappings, auto_adjust_csosn_cfop=True
        )
        self.assertTrue(sim_on["transitionSuggestions"]["autoAdjustApplied"])
        sql_on = "\n".join(sim_on["sqlStatements"])
        self.assertIn("CSOSN = '102'", sql_on)
        self.assertIn("CSOSN_CFE = '102'", sql_on)
        self.assertIn("CFOP = '5102'", sql_on)
        self.assertIn("CFOP_NF = '5102'", sql_on)
        self.assertIn("CSOSN = '500'", sql_on)
        self.assertIn("CSOSN_CFE = '500'", sql_on)
        self.assertIn("CFOP = '5405'", sql_on)
        self.assertIn("CFOP_NF = '5405'", sql_on)

        # 3) Proteção CFOP 5101 e 5401: NÃO altera CST/CSOSN nos itens 103 e 104, mas gera relatório de conferência
        prot = sim_on["protectedCfopItems"]
        self.assertEqual(len(prot), 2)
        self.assertEqual({p["id_estoque"] for p in prot}, {"103", "104"})
        for pid in ("103", "104"):
            stmts_pid = [s for s in sim_on["sqlStatements"] if f"ID_IDENTIFICADOR = {pid};" in s or f"ID_ESTOQUE = {pid};" in s]
            joined_pid = "\n".join(stmts_pid)
            self.assertNotIn("CST =", joined_pid)
            self.assertNotIn("CST_CFE =", joined_pid)
            self.assertNotIn("CSOSN =", joined_pid)
            self.assertNotIn("CSOSN_CFE =", joined_pid)
            # CEST ainda pode ser atualizado normalmente
            self.assertIn("COD_CEST =", joined_pid)


if __name__ == "__main__":
    unittest.main(verbosity=2)
