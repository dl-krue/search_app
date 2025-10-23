# streamlit_app.py
# Laufzeit-Upload einer SQLite-DB + Keyword-Suche ohne sensible Daten im Repo.
# Features:
# - DB-Upload (.db), Auswahl von Tabelle/Spalten
# - Keywords via Text oder Datei (TXT/CSV/XLSX)
# - Match-Modus: Ganzwort | Teilstring | Regex
# - Case-Sensitivity
# - Trefferanzeige + CSV-Download
# - Keine Persistenz der DB auf dem Server (Temp wird direkt entfernt)

import os
import re
import sqlite3
import tempfile
from io import StringIO, BytesIO
from typing import List, Optional, Tuple

import pandas as pd
import streamlit as st
# -------------------------
# Helpers
# -------------------------
def parse_terms(text: str) -> List[str]:
    """Zerlegt Text in Keywords (trennt per Zeile, Komma oder Semikolon), trimmt & entdoppelt."""
    if not text:
        return []
    raw = []
    for line in text.splitlines():
        for chunk in re.split(r"[;,]", line):
            t = chunk.strip()
            if t:
                raw.append(t)
    # entdoppeln bei Beibehaltung der Reihenfolge
    seen, out = set(), []
    for t in raw:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def load_terms_from_file(upload, preferred_col: Optional[str] = None) -> Tuple[List[str], Optional[str]]:
    """
    Liest Keywords aus TXT/CSV/XLSX Upload.
    - TXT: eine Zeile pro Begriff
    - CSV: autodetect, nimmt preferred_col oder erste Spalte
    - XLSX: nimmt preferred_col oder erste Spalte
    Returns: (terms, verwendete_spalte)
    """
    if upload is None:
        return [], None

    name = (upload.name or "").lower()
    if name.endswith(".txt"):
        text = upload.read().decode("utf-8", errors="ignore")
        return parse_terms(text), None

    if name.endswith(".csv"):
        upload.seek(0)
        # engine='python' erlaubt sep-Autodetect; unterstützt ; / , / \t
        df = pd.read_csv(upload, sep=None, engine="python")
        col = preferred_col or df.columns[0]
        terms = [str(x).strip() for x in df[col].dropna() if str(x).strip()]
        # entdoppeln
        seen, out = set(), []
        for t in terms:
            if t not in seen:
                seen.add(t)
                out.append(t)
        return out, col
    if name.endswith(".xlsx"):
        upload.seek(0)
        df = pd.read_excel(upload, engine="openpyxl")
        col = preferred_col or df.columns[0]
        terms = [str(x).strip() for x in df[col].dropna() if str(x).strip()]
        seen, out = set(), []
        for t in terms:
            if t not in seen:
                seen.add(t)
                out.append(t)
        return out, col

    st.warning("Unbekanntes Dateiformat für Keywords. Erlaubt: .txt, .csv, .xlsx")
    return [], None
def build_pattern(term: str, mode: str) -> str:
    """
    mode:
      - 'word'      : Ganzwort (Unicode-freundliche Grenzen)
      - 'substring' : Literal-Teilsuche (kein Regex)
      - 'regex'     : Benutzerdefinierter Regex (unverändert)
    """
    if mode == "regex":
        return term
    elif mode == "substring":
        return term  # wird mit regex=False benutzt
    elif mode == "word":
        esc = re.escape(term)
        # Robuste Wortgrenzen via Lookarounds (besser bei Sonderzeichen als \b)
        return rf"(?<!\w){esc}(?!\w)"
    else:
        raise ValueError(f"Unbekannter Modus: {mode}")


def read_df_from_uploaded_db(db_upload, table: str, filename_col: str, content_col: str) -> pd.DataFrame:
    """
    Schreibt Upload in eine Tempdatei, liest gewünschte Spalten und löscht Temp sofort.
    """
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        tmp.write(db_upload.read())
        tmp_path = tmp.name

    try:
        conn = sqlite3.connect(tmp_path)
        query = f'SELECT "{filename_col}" AS filename, "{content_col}" AS content FROM "{table}"'
        df = pd.read_sql_query(query, conn)
        conn.close()
    finally:
        # Temp-DB direkt entfernen
        try:
            os.unlink(tmp_path)
        except Exception:
            pass

    # Defensive defaults
    df["filename"] = df["filename"].astype(str)
    df["content"] = df["content"].fillna("").astype(str)
    return df


def compute_hits(df: pd.DataFrame, words: List[str], mode: str, case_sensitive: bool) -> pd.DataFrame:
    """
    Fügt für jedes Keyword eine 0/1-Spalte hinzu, berechnet __hits__ und __any_hit__.
    """
    if not words:
        return df

    case_flag = 0 if case_sensitive else re.IGNORECASE

    for term in words:
        col = term
        pattern = build_pattern(term, mode)

        if mode == "substring":
            # Literal-Teilsuche; case=True bedeutet genauigkeits-sensitive Suche
            df[col] = df["content"].str.contains(pattern, regex=False, na=False, case=case_sensitive).astype(int)
        else:
            df[col] = df["content"].str.contains(pattern, regex=True, na=False, flags=case_flag).astype(int)

    df["__hits__"] = df[words].sum(axis=1)
    df["__any_hit__"] = df["__hits__"] > 0
    return df


def matched_keywords_row(row, words: List[str]) -> List[str]:
    return [w for w in words if int(row.get(w, 0)) == 1]


# -------------------------
# UI
# -------------------------
st.set_page_config(page_title="SQLite Keyword-Suche (Upload)", page_icon="🔎", layout="wide")
st.title("🔎 Keyword-Suche in hochgeladener SQLite-DB")
st.caption(
    "Die Datenbank wird **nur zur Laufzeit** verarbeitet und nicht gespeichert. "
    "Lade sie unten hoch und definiere deine Suchbegriffe."
)

with st.sidebar:
    st.header("1) Datenbank hochladen")
    db_file = st.file_uploader("SQLite-Datei (.db)", type=["db", "sqlite"])
    st.divider()

    st.header("2) Tabelle & Spalten")
    table = st.text_input("Tabellenname", value="pdf_texts")
    filename_col = st.text_input("Spalte: Dateiname", value="filename")
    content_col = st.text_input("Spalte: Inhalt", value="content")
    st.divider()

    st.header("3) Keywords")
    words_text = st.text_area(
        "Keywords (eine pro Zeile oder getrennt durch , ; )",
        value="EIPA\nEINA\nEinkaufsinfosätze\nMATNR\nwe/re",
        height=140,
    )
    kw_file = st.file_uploader("Alternativ: Keywords aus Datei (.txt / .csv / .xlsx)", type=["txt", "csv", "xlsx"], key="kw")
    preferred_col = st.text_input("Spaltenname in CSV/XLSX (optional)", value="")
    mode = st.selectbox("Match-Modus", options=["word", "substring", "regex"], index=0,
                        help="word=Ganzwort; substring=Teilzeichenfolge (literal); regex=freier Regex.")
    case_sensitive = st.checkbox("Groß-/Kleinschreibung beachten", value=False)

    st.divider()
    run = st.button("🔍 Suche starten", type="primary", use_container_width=True)

# Eingaben verarbeiten
terms_text = parse_terms(words_text)
terms_file, used_col = load_terms_from_file(kw_file, preferred_col if preferred_col.strip() else None)
words: List[str] = []
seen = set()
for w in (terms_text + terms_file):
    if w not in seen:
        seen.add(w)
        words.append(w)

# Info-Panel
col_info1, col_info2, col_info3 = st.columns(3)
col_info1.metric("Anzahl Keywords", len(words))
col_info2.write("**Quelle:** " + ("Textfeld" if kw_file is None else f"Datei ({kw_file.name})"
                                   + (f", Spalte: {used_col}" if used_col else "")))
col_info3.write(f"**Modus:** {mode} • **Case-sensitive:** {case_sensitive}")

st.divider()

# Hauptlogik
if run:
    if db_file is None:
        st.error("Bitte zuerst eine SQLite-DB hochladen.")
        st.stop()
    if not words:
        st.error("Bitte mindestens ein Keyword eingeben oder eine Keyword-Datei hochladen.")
        st.stop()

    with st.spinner("Lese Datenbank und suche…"):
        try:
            df = read_df_from_uploaded_db(db_file, table, filename_col, content_col)
        except Exception as e:
            st.exception(e)
            st.stop()

        df = compute_hits(df, words, mode, case_sensitive)

        total_docs = len(df)
        docs_with_hits = int(df["__any_hit__"].sum())
        total_hits_over_terms = int(df[words].to_numpy().sum())

    st.success(f"Fertig. {docs_with_hits} von {total_docs} Dokumenten enthalten ≥1 Treffer.")
    m1, m2, m3 = st.columns(3)
    m1.metric("Dokumente gesamt", total_docs)
    m2.metric("Dokumente mit Treffern", docs_with_hits)
    m3.metric("Summe Treffer über alle Keywords", total_hits_over_terms)

    st.subheader("Trefferliste")
    matches = df[df["__any_hit__"]].copy()

    if not matches.empty:
        # Kompakte Anzeige
        matches["matched_keywords"] = matches.apply(lambda r: ", ".join(matched_keywords_row(r, words)), axis=1)

        # Download-CSV vorbereiten
        export_cols = ["filename", "__hits__", "matched_keywords"] + words
        export_df = matches[export_cols].sort_values(["__hits__", "filename"], ascending=[False, True])

        # Tabellenanzeige
        st.dataframe(
            export_df,
            use_container_width=True,
            height=min(600, 120 + 28 * min(len(export_df), 15)),
        )

        # Dateinamen-only Ansicht
        with st.expander("Nur Dateinamen anzeigen"):
            st.write("\n".join(export_df["filename"].tolist()))

        # Download
        csv_buf = StringIO()
        export_df.to_csv(csv_buf, index=False, encoding="utf-8")
        st.download_button(
            "⬇️ Treffer als CSV herunterladen",
            data=csv_buf.getvalue().encode("utf-8"),
            file_name="treffer.csv",
            mime="text/csv",
            use_container_width=True,
        )
    else:
        st.info("Keine Treffer gefunden.")

# Fußnote / Hinweise
with st.expander("ℹ️ Hinweise zur Sicherheit & Performance"):
    st.markdown(
        """
- **Speicherung:** Die hochgeladene DB wird nur temporär verarbeitet; die Tempdatei wird **sofort nach dem Einlesen gelöscht**.
- **Sensibilität:** Die Datei wird während der Session an den Cloud-Host übertragen. Für streng vertrauliche Daten erwäge eine **interne (self-hosted) Streamlit-Instanz**.
- **Große Datenmengen:** Bei sehr großen Tabellen kann ein Vorfilter in SQL (oder FTS5) sinnvoll sein. Gerne helfe ich beim Ausbau.
        """
    )