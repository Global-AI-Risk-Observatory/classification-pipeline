"""Tests for reading a filing from the data provider's Markdown (airo.ingest.parse_markdown)."""

from __future__ import annotations

from airo import ingest


def parse(tmp_path, text: str):
    path = tmp_path / "filing.md"
    path.write_text(text, encoding="utf-8")
    return ingest.parse(path)


COVER = """**UNITED STATES**

**FORM 10-K**

☒ ANNUAL REPORT PURSUANT TO SECTION 13 OR 15(d) OF THE SECURITIES EXCHANGE ACT OF 1934

For the fiscal year ended September 30 , 2025

ACME MINING CORP

"""


def test_paragraphs_headings_bullets_and_table_rows_become_blocks(tmp_path):
    doc, blocks = parse(tmp_path, COVER + """**Item 1. Business**

We mine *uranium* in Texas and **Wyoming**.

**Our Strategy**

• Grow output; and

• cut costs.

***Critical accounting estimates***

| Mine | **2025** |  | 2024 |
| --- | --- | --- | --- |
| Rosita | 100 |  | 90 |

# Appendix
""")

    body = [(b["kind"], b["text"]) for b in blocks if b["section"]]
    assert body == [
        ("heading", "Item 1. Business"),
        ("text", "We mine uranium in Texas and Wyoming."),
        ("heading", "Our Strategy"),
        ("text", "Grow output; and"),
        ("text", "cut costs."),
        ("heading", "Critical accounting estimates"),
        ("row", "Mine | 2025 | 2024"),
        ("row", "Rosita | 100 | 90"),
        ("heading", "Appendix"),
    ]
    assert [b["i"] for b in blocks] == list(range(len(blocks)))
    assert blocks[-2]["heading"] == "Critical accounting estimates"
    assert doc["n_blocks"] == len(blocks)
    assert doc["text_coverage"] > 0.95


def test_form_and_fiscal_period_come_from_the_cover_page(tmp_path):
    doc, _ = parse(tmp_path, COVER + "**Item 1. Business**\n\nWe mine uranium.\n")
    assert (doc["form"], doc["period_end"], doc["fiscal_year"]) == ("10-K", "2025-09-30", 2025)
    assert doc["company"] is None and doc["cik"] is None


def test_a_filing_without_a_cover_page_has_no_form_or_period(tmp_path):
    doc, _ = parse(tmp_path, "**Annual Report**\n\nWe mine uranium. For the fiscal year ended June 31, 2025 we grew.\n")
    assert (doc["form"], doc["period_end"], doc["fiscal_year"]) == (None, None, None)


def test_items_open_sections_and_contents_rows_do_not(tmp_path):
    doc, blocks = parse(tmp_path, COVER + """| Item 1. | Business | 3 |
| --- | --- | --- |
| Item 1A. | Risk Factors | 9 |

Table of Contents

**Item 1. Business**

We mine uranium. As described in Item 7 of this report, prices rose.

Table of Contents

**Item 1A. Risk Factors**

Prices may fall.
""")

    assert list(doc["sections"]) == ["Item 1", "Item 1A"]
    assert doc["sections"]["Item 1A"]["title"] == "Risk Factors"
    assert [b["kind"] for b in blocks if b["text"] == "Table of Contents"] == ["furniture", "furniture"]
    assert [b["section"] for b in blocks if b["text"].startswith("Prices may fall")] == ["Item 1A"]
    assert all(b["section"] is None for b in blocks if b["kind"] == "row")


def test_the_same_text_gives_the_same_document_id_whatever_the_file_is_called(tmp_path):
    text = COVER + "**Item 1. Business**\n\nWe mine uranium.\n"
    a = tmp_path / "1.md"
    b = tmp_path / "2.md"
    a.write_text(text, encoding="utf-8")
    b.write_text(text.replace("\n\n", "\n\n\n") + "\n", encoding="utf-8")
    assert ingest.parse(a)[0]["doc_id"] == ingest.parse(b)[0]["doc_id"]


def test_ticker_and_exchange_come_from_the_first_security_on_the_cover_page(tmp_path):
    table = """| Title of each class | Trading Symbol(s) | Name of each exchange on which registered |
| --- | --- | --- |
| Common Stock, $5.00 Par Value | BA | New York Stock Exchange |
| Depositary Shares | BA-PRA | New York Stock Exchange |

"""
    doc, _ = parse(tmp_path, COVER + table + "**Item 1. Business**\n\nWe mine uranium.\n")
    assert (doc["ticker"], doc["exchange"]) == ("BA", "New York Stock Exchange")
    assert ingest.cover_metadata(COVER + table) == {
        "company": None, "cik": None, "form": "10-K", "period_end": "2025-09-30", "fiscal_year": 2025,
        "ticker": "BA", "exchange": "New York Stock Exchange", "filer_category": None,
    }


def test_a_cover_page_without_listed_securities_has_no_ticker(tmp_path):
    table = """| Title of each class | Trading Symbol(s) | Name of each exchange on which registered |
| --- | --- | --- |
| None | N/A | N/A |

"""
    doc, _ = parse(tmp_path, COVER + table + "**Item 1. Business**\n\nWe mine uranium.\n")
    assert (doc["ticker"], doc["exchange"]) == (None, None)


# embedded files (base64 images, fonts, attached PDFs)

B64 = "iVBORw0KGgoAAAANSUhEUgAI" * 60  # 1,440 characters without a space; contains "AI"


def test_embedded_image_font_and_attachment_blocks_are_not_text(tmp_path):
    doc, blocks = parse(tmp_path, f"""Spółka wdraża sztuczną inteligencję.

- **img** (alt="Opis wygenerowany automatycznie", class="awimg", src="data:image/png;base64,{B64}")

- **style** (type="text/css"): @font-face {{ font-family:'Calibri'; src:url('data:application/x-font-woff;base64,{B64}') }}

Zawartosc: {" ".join(B64[i:i + 76] for i in range(0, len(B64), 76))}

Zysk netto wyniósł 12 mln PLN.
""")
    assert [b["kind"] for b in blocks] == ["text", "embedded", "embedded", "embedded", "text"]


def test_ordinary_long_paragraph_with_a_url_is_text(tmp_path):
    para = "Raport jest dostępny pod adresem https://example.com/relacje-inwestorskie/raporty/2024/roczny.pdf. " * 40
    doc, blocks = parse(tmp_path, para + "\n")
    assert [b["kind"] for b in blocks] == ["text"]


def test_embedded_block_never_hits_and_is_left_out_of_the_passage(tmp_path):
    from airo import retrieve

    doc, blocks = parse(tmp_path, f"""Wyniki roczne.

- **img** (alt="", src="data:image/png;base64,{B64}")

We use artificial intelligence in our plants.

- **img** (alt="", src="data:image/png;base64,{B64}")

Zysk netto wyniósł 12 mln PLN.
""")
    passages = retrieve.passages(doc, blocks)
    assert len(passages) == 1
    assert "base64" not in passages[0]["text"]
    assert passages[0]["text"].split("\n\n") == ["Wyniki roczne.", "We use artificial intelligence in our plants.", "Zysk netto wyniósł 12 mln PLN."]


# a filing rendered as an element list (one line per HTML or XML element)

ELEMENTS = """- **html**
  - **head**
    - **style** (type="text/css"): .awspan { position:absolute } /* artificial intelligence */
      body { margin:0 }
  - **body**
    - **div** (class="awdiv", style="left:54pt; top:121pt;")
      - **span** (class="awspan awtext001", style="font-size:10pt; left:0pt;"): Spółka
      - **span** (class="awspan awtext001", style="letter-spacing:0.16pt;")
      - **span** (class="awspan awtext001", style="font-size:10pt; left:40pt;"): wdraża
      - **span** (class="awspan awtext001", style="font-size:10pt; left:80pt;"): narzędzia sztucznej inteligencji w obsłudze
    - **div** (class="awdiv", style="left:54pt; top:133pt;")
      - **span** (class="awspan awtext001"): klientów.
    - **div** (class="awdiv", title="Zawartość wygenerowana przez sztuczną inteligencję może być niepoprawna.")
      - **img** (alt="Opis wygenerowany automatycznie", src="data:image/png;base64,AAAA")
    - **div** (class="t m0")
          Zysk
      - **span** (class="_ _11")
          netto wyniósł 12 mln PLN.
"""


def test_element_list_is_put_back_into_paragraphs_without_attributes(tmp_path):
    doc, blocks = parse(tmp_path, ELEMENTS)
    assert [b["text"] for b in blocks] == [
        "Spółka wdraża narzędzia sztucznej inteligencji w obsłudze klientów.",
        "Zysk netto wyniósł 12 mln PLN.",
    ]


def test_ordinary_markdown_with_a_few_bold_bullets_is_not_an_element_list(tmp_path):
    doc, blocks = parse(tmp_path, "Our segments:\n\n- **Mining** (Texas): uranium.\n\nWe sell to utilities.\n\nWe employ 40 people.\n\nWe pay no dividend.\n")
    assert [b["text"] for b in blocks] == ["Our segments:", "Mining (Texas): uranium.", "We sell to utilities.", "We employ 40 people.", "We pay no dividend."]


def test_wrapped_lines_join_until_a_sentence_ends():
    lines = [
        "Grupa rozwija kompetencje w zakresie analizy danych i automa-",
        "tyzacji procesów, co pozwala ograniczyć koszty obsługi klientów",
        "w kolejnych latach.",
        "Ryzyko kredytowe",
        "Grupa monitoruje ekspozycje kredytowe wobec kontrahentów.",
    ]
    assert ingest._join_wrapped(lines) == [
        "Grupa rozwija kompetencje w zakresie analizy danych i automatyzacji procesów, co pozwala ograniczyć koszty obsługi klientów w kolejnych latach.",
        "Ryzyko kredytowe",
        "Grupa monitoruje ekspozycje kredytowe wobec kontrahentów.",
    ]


def test_attached_pdf_is_read_and_its_text_follows_the_embedded_block(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "_pdf_paragraphs", lambda block: ["Spółka stosuje sztuczną inteligencję."])
    doc, blocks = parse(tmp_path, f"Nazwa: informacja_dodatkowa.pdf\n\nZawartosc: JVBERi{B64}\n")
    assert [(b["kind"], b["text"]) for b in blocks] == [
        ("text", "Nazwa: informacja_dodatkowa.pdf"),
        ("embedded", f"[embedded file: {len('Zawartosc: JVBERi' + B64)} characters]"),
        ("text", "Spółka stosuje sztuczną inteligencję."),
    ]


def test_block_that_is_no_pdf_yields_no_pdf_text():
    assert ingest._pdf_paragraphs("src=data:image/png;base64," + B64) == []


def test_element_attributes_over_several_lines_are_dropped(tmp_path):
    doc, blocks = parse(tmp_path, """- **body**
  - **div** (class="awdiv")
    - **span** (class="awspan"): Kurs akcji w 2024 roku.
  - **div** (class="awdiv", title="Obraz zawierający tekst, diagram
Zawartość wygenerowana przez sztuczną inteligencję może być niepoprawna.")
  - **div** (class="awdiv")
    - **span** (class="awspan"): Dywidenda wyniosła 3 PLN.
""")
    assert [b["text"] for b in blocks] == ["Kurs akcji w 2024 roku.", "Dywidenda wyniosła 3 PLN."]
