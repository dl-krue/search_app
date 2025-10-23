# streamlit_app.py
# Laufzeit-Upload einer SQLite-DB + Keyword-Suche OHNE sensible Daten im Repo.
# Neu: Text-Preview (Kontext-Snippets mit Hervorhebung) wieder eingebaut.
#
# Features:
# - DB-Upload (.db), Auswahl von Tabelle/Spalten
# - Keywords via Text oder Datei (TXT/CSV/XLSX)
# - Match-Modus: Ganzwort | Teilstring | Regex
# - Case-Sensitivity
# - Trefferanzeige + CSV-Download
# - Text-Previews (N Snippets mit X Kontextzeichen, Markierung via <mark>)
# - Optional: Volltext-Ansicht eines ausgewählten Dokuments (mit Highlight)
#
# Sicherheit:
# - Die hochgeladene DB wird nur temporär geöffnet; Temp-Datei wird direkt gelöscht.
# - Es findet keine persistente Speicherung der DB auf dem Host statt.

import os
import re
import html
import sqlite3
import tempfile
from io import StringIO
from typing import List, Optional, Tuple

import pandas as pd
import streamlit as st


# ---------------------------------
# Styling (für <mark> & Previews)
# ---------------------------------
st.set_page_config(page_title="SQLite Keyword-Suche (Upload) + Preview", page_icon="🔎", layout="wide")
st.markdown(
    """
<style>
mark { background-color: #fff3a3; padding: 0 2px; border-radius: 2px; }
.preview-box { border-left: 3px solid #e5e7eb; padding: 0.4rem 0.6rem; margin: 0.25rem 0 1rem 0; background: #fafafa; }
.preview-filename { font-weight: 600; margin-top: 0.25rem; }
.codeblock { white-space: pre-wrap; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.small-note { color: #666; font-size: 0.9em; }
</style>
""",
    unsafe_allow_html=True,
)

st.title("🔎 Keyword-Suche in hochgeladener SQLite-DB")
st.caption(
    "Die Datenbank wird **nur zur Laufzeit** verarbeitet und nicht gespeichert. "
    "Lade sie unten hoch, definiere deine Suchbegriffe und erhalte Treffer inkl. **Text-Preview**."
)


# -------------------------
# Helper-Funktionen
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
        df = pd.read_csv(upload, sep=None, engine="python")  # autodetect ; , \t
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
      - 'word'      : Ganzwort (Unicode-freundliche Grenzen via Lookarounds)
      - 'substring' : Literal-Teilsuche (kein Regex nötig)
      - 'regex'     : Benutzerdefinierter Regex (unverändert)
    """
    if mode == "regex":
        return term
    elif mode == "substring":
        return term  # wird später mit regex=False genutzt
    elif mode == "word":
        esc = re.escape(term)
        return rf"(?<!\w){esc}(?!\w)"
    else:
        raise ValueError(f"Unbekannter Modus: {mode}")


def compile_combined_regex(words: List[str], mode: str, case_sensitive: bool) -> Optional[re.Pattern]:
    """
    Kombiniert alle Keywords zu EINEM Regex für Preview-Highlighting.
    - substring: wörtlich (re.escape), via OR verknüpft
    - word: Lookaround-geschützt, via OR
    - regex: unverändert, via OR
    """
    if not words:
        return None
    parts = []
    if mode == "substring":
        parts = [re.escape(w) for w in words]
    elif mode == "word":
        parts = [rf"(?<!\w){re.escape(w)}(?!\w)" for w in words]
    elif mode == "regex":
        parts = [f"(?:{w})" for w in words]
    else:
        raise ValueError("Unbekannter Modus")

    pattern = "|".join(parts)
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        return re.compile(pattern, flags)
    except re.error as e:
        st.warning(f"Regex konnte nicht kompiliert werden ({e}). Preview-Highlighting deaktiviert.")
        return None


def highlight_with_mark(text: str, pattern: Optional[re.Pattern]) -> str:
    """
    Erzeugt HTML mit hervorgehobenen Treffern.
    Vorgehen:
      1) Treffer mit Platzhaltern umschließen
      2) gesamten Text HTML-escapen
      3) Platzhalter durch <mark> ersetzen (so bleiben Sonderzeichen sicher)
    """
    if not pattern:
        return html.escape(text)

    start_ph = "<<<H>>>"  # Platzhalter Anfang
    end_ph = "<<<E>>>"    # Platzhalter Ende
    try:
        tmp = pattern.sub(start_ph + r"\g<0>" + end_ph, text)
    except re.error:
        # Fallback: ohne Highlight
        return html.escape(text)

    esc = html.escape(tmp)
    return esc.replace(html.escape(start_ph), "<mark>").replace(html.escape(end_ph), "</mark>")


def build_snippets(content: str, pattern: Optional[re.Pattern], n_snippets: int, ctx: int) -> str:
    """
    Baut bis zu n_snippets Kontext-Ausschnitte (jeweils ctx Zeichen vor/nach dem Treffer).
    Gibt HTML-String zurück (mit <mark>-Hervorhebung) und Ellipsen … an Schnittkanten.
    """
    if not content:
        return ""
    if not pattern:
        # kein Pattern -> einfach gekürzten Anfang als Preview
        preview = content[: max(10, 2 * ctx)]
        return html.escape(preview) + ("…" if len(content) > len(preview) else "")

    out = []
    used_spans = 0
    try:
        it = pattern.finditer(content)
        for m in it:
            if used_spans >= n_snippets:
                break
            a, b = m.span()
            start = max(0, a - ctx)
            end = min(len(content), b + ctx)
            snippet_raw = content[start:end]

            # Highlight innerhalb des Snippets (nicht im gesamten Text!)
            snippet_html = highlight_with_mark(snippet_raw, pattern)

            # Ellipsen ergänzen, falls abgeschnitten
            prefix = "…" if start > 0 else ""
            suffix = "…" if end < len(content) else ""
            out.append(f"{prefix}{snippet_html}{suffix}")
            used_spans += 1
    except re.error:
        # Fallback ohne Regex
        preview = content[: max(10, 2 * ctx)]
        return html.escape(preview) + ("…" if len(content) > len(preview) else "")

    if not out:
        # Kein Treffer (sollte bei Treffern nicht vorkommen), trotzdem etwas anzeigen
        preview = content[: max(10, 2 * ctx)]
        return html.escape(preview) + ("…" if len(content) > len(preview) else "")

    return "<br><br>".join(out)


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
            df[col] = df["content"].str.contains(
                pattern, regex=False, na=False, case=case_sensitive
            ).astype(int)
        else:
            df[col] = df["content"].str.contains(
                pattern, regex=True, na=False, flags=case_flag
            ).astype(int)

    df["__hits__"] = df[words].sum(axis=1)
    df["__any_hit__"] = df["__hits__"] > 0
    return df


def matched_keywords_row(row, words: List[str]) -> List[str]:
    return [w for w in words if int(row.get(w, 0)) == 1]


# -------------------------
# Sidebar / Eingaben
# -------------------------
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
    kw_file = st.file_uploader(
        "Alternativ: Keywords aus Datei (.txt / .csv / .xlsx)",
        type=["txt", "csv", "xlsx"],
        key="kw",
    )
    preferred_col = st.text_input("Spaltenname in CSV/XLSX (optional)", value="")
    mode = st.selectbox(
        "Match-Modus",
        options=["word", "substring", "regex"],
        index=0,
        help="word=Ganzwort; substring=Teilzeichenfolge (literal); regex=freier Regex.",
    )
    case_sensitive = st.checkbox("Groß-/Kleinschreibung beachten", value=False)

    st.divider()
    st.header("4) Preview-Optionen")
    n_snippets = st.slider("Anzahl Snippets pro Dokument", 1, 5, 2)
    ctx_chars = st.slider("Kontext-Zeichen pro Seite", 20, 200, 60, step=10)
    show_previews = st.checkbox("Text-Previews anzeigen", value=True)
    show_fulltext = st.checkbox("Volltext-Ansicht anbieten", value=False)

    st.divider()
    run = st.button("🔍 Suche starten", type="primary", use_container_width=True)


# Eingaben verarbeiten
terms_text = parse_terms(words_text)
terms_file, used_col = load_terms_from_file(
    kw_file, preferred_col if preferred_col.strip() else None
)
words: List[str] = []
seen = set()
for w in (terms_text + terms_file):
    if w not in seen:
        seen.add(w)
        words.append(w)

# Info-Panel
col_info1, col_info2, col_info3 = st.columns(3)
col_info1.metric("Anzahl Keywords", len(words))
col_info2.write(
    "**Quelle:** "
    + ("Textfeld" if kw_file is None else f"Datei ({kw_file.name})"
       + (f", Spalte: {used_col}" if used_col else ""))
)
col_info3.write(f"**Modus:** {mode} • **Case-sensitive:** {case_sensitive}")

st.divider()


# -------------------------
# Hauptlogik / Ergebnisse
# -------------------------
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
        # Kompakte Anzeige: Dateiname + getroffene Keywords
        matches["matched_keywords"] = matches.apply(
            lambda r: ", ".join(matched_keywords_row(r, words)), axis=1
        )

        export_cols = ["filename", "__hits__", "matched_keywords"] + words
        export_df = matches[export_cols].sort_values(
            ["__hits__", "filename"], ascending=[False, True]
        )

        # Tabellenanzeige (Hinweis: HTML wird in st.dataframe NICHT gerendert)
        st.dataframe(
            export_df,
            use_container_width=True,
            height=min(600, 120 + 28 * min(len(export_df), 15)),
        )

        # Dateinamen-only Ansicht
        with st.expander("Nur Dateinamen anzeigen"):
            st.write("\n".join(export_df["filename"].tolist()))

        # Download CSV
        csv_buf = StringIO()
        export_df.to_csv(csv_buf, index=False, encoding="utf-8")
        st.download_button(
            "⬇️ Treffer als CSV herunterladen",
            data=csv_buf.getvalue().encode("utf-8"),
            file_name="treffer.csv",
            mime="text/csv",
            use_container_width=True,
        )

        # -------------------------
        # Text-Preview Sektion
        # -------------------------
        if show_previews:
            st.subheader("🔎 Text-Previews (kontextualisierte Ausschnitte mit Hervorhebung)")

            comb_pat = compile_combined_regex(words, mode, case_sensitive)

            # Für Performance: nicht zu viele Previews gleichzeitig rendern
            max_preview_docs = st.slider("Max. Dokumente mit Preview anzeigen", 1, 200, min(50, len(matches)))
            preview_subset = matches.head(max_preview_docs).copy()

            # Erzeuge HTML-Preview pro Dokument
            preview_subset["__preview_html__"] = preview_subset["content"].apply(
                lambda txt: build_snippets(txt, comb_pat, n_snippets=n_snippets, ctx=ctx_chars)
            )

            for _, row in preview_subset.iterrows():
                st.markdown(f'<div class="preview-filename">{html.escape(row["filename"])}</div>', unsafe_allow_html=True)
                st.markdown(f'<div class="preview-box">{row["__preview_html__"]}</div>', unsafe_allow_html=True)

            st.markdown(
                f'<div class="small-note">Hinweis: Previews zeigen bis zu {n_snippets} Treffer-Snippets mit je {ctx_chars} Zeichen Kontext. '
                f'Bei mehr Treffern ggf. Dokument öffnen.</div>',
                unsafe_allow_html=True,
            )

        # -------------------------
        # Volltext-Ansicht (optional)
        # -------------------------
        if show_fulltext:
            st.subheader("📄 Volltext-Ansicht (mit Hervorhebung)")
            comb_pat_full = compile_combined_regex(words, mode, case_sensitive)

            filenames = matches["filename"].tolist()
            chosen = st.selectbox("Dokument wählen", filenames)
            max_chars = st.slider("Max. Zeichen im Volltext rendern (Performance)", 5_000, 300_000, 80_000, step=5_000)

            if chosen:
                full_row = matches[matches["filename"] == chosen].iloc[0]
                content_full = full_row["content"]
                truncated = content_full[:max_chars]
                html_full = highlight_with_mark(truncated, comb_pat_full)
                if len(content_full) > max_chars:
                    html_full += "<br><br><span class='small-note'>… (gekürzt)</span>"

                with st.expander(f"Volltext: {chosen}", expanded=True):
                    st.markdown(f"<div class='codeblock'>{html_full}</div>", unsafe_allow_html=True)

    else:
        st.info("Keine Treffer gefunden.")


# Fußnote / Hinweise
with st.expander("ℹ️ Hinweise zur Sicherheit & Performance"):
    st.markdown(
        """
- **Speicherung:** Die hochgeladene DB wird nur temporär verarbeitet; die Tempdatei wird **sofort nach dem Einlesen gelöscht**.
- **Sensibilität:** Die Datei wird während der Session an den Cloud-Host übertragen. Für streng vertrauliche Daten erwäge eine **interne (self-hosted) Streamlit-Instanz**.
- **Regex-Hinweis:** Im Modus *regex* werden Begriffe als Roh-Regex interpretiert. Fehlerhafte Patterns können Treffer/Preview beeinträchtigen.
- **Große Datenmengen:** Bei sehr großen Tabellen ist ein Vorfilter (SQL WHERE, FTS5) sinnvoll. Gerne helfe ich beim Ausbau.
        """
    )
