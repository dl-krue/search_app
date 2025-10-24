# streamlit_app.py
# Sichere Keyword-Suche in einer hochgeladenen SQLite-DB – mit optionalem
# "gekrügert"-Workflow (separat erklärt). Die App:
#   • akzeptiert .db/.sqlite oder AES‑verschlüsseltes .zip (AES‑256 via pyzipper),
#   • verarbeitet Uploads nur zur Laufzeit (Tempdatei wird sofort gelöscht),
#   • kann Inhalte wieder „ent‑krügern“ (d. h. zuvor gekrügerte Texte zurückdrehen),
#   • zeigt Dateinamen IMMER in Original‑Darstellung,
#   • bietet Text‑Previews, Volltext‑Ansicht und CSV‑Export der Treffer.
#
# WICHTIG:
#  - „gekrügert“ ist NUR ein Begriff. Die VERFAHRENSBESCHREIBUNG (Zeichenreihenfolge umkehren)
#    ist unten in einem separaten Info‑Abschnitt erläutert, NICHT in den UI‑Begriffen selbst.
#  - Diese App nimmt KEINE dauerhafte Speicherung vor; Tempdateien werden sofort gelöscht.
#
# Benötigte Pakete:
#   streamlit, pandas, openpyxl, pyzipper
#
# Start (lokal):
#   python -m streamlit run ./streamlit_app.py
#
# Hinweis zur Rechtelage: Prüfe Lizenzbedingungen und TDM‑Regeln vor Nutzung.
# Diese App ersetzt keine Rechtsberatung.

import os
import re
import html
import sqlite3
import tempfile
from io import StringIO, BytesIO
from typing import List, Optional, Tuple

import pandas as pd
import streamlit as st
import pyzipper  # AES-256 ZIP

# -------------------------
# Page & Styles
# -------------------------
st.set_page_config(page_title="SQLite Keyword-Suche (Upload)", page_icon="🔐", layout="wide")
st.markdown(
    """
<style>
mark { background-color: #fff3a3; padding: 0 2px; border-radius: 2px; }
.preview-box { border-left: 3px solid #e5e7eb; padding: 0.4rem 0.6rem; margin: 0.25rem 0 1rem 0; background: #fafafa; }
.preview-filename { font-weight: 600; margin-top: 0.25rem; }
.codeblock { white-space: pre-wrap; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.small-note { color: #666; font-size: 0.9em; }
.badge { display:inline-block; padding:2px 6px; border-radius: 6px; background:#eef2ff; color:#3730a3; font-size:.82em; margin-left:.5rem;}
</style>
""",
    unsafe_allow_html=True,
)

st.title("🔐 Sichere Keyword-Suche in hochgeladener SQLite-DB")
st.caption(
    "Upload einer **SQLite‑DB** oder eines **AES‑verschlüsselten ZIPs** (AES‑256). "
    "Verarbeitung nur in der Session, ohne Persistenz. "
    "Dateinamen werden **immer im Original** angezeigt."
)

# -------------------------
# Helper‑Funktionen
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
    - CSV/XLSX: nimmt preferred_col oder die erste Spalte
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
    Modus:
      - 'word'      : Ganzwort (Unicode‑freundliche Grenzen via Lookarounds)
      - 'substring' : Literal‑Teilsuche (kein Regex nötig)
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
    """Kombiniert alle Keywords zu EINEM Regex für Previews/Volltext‑Highlighting."""
    if not words:
        return None
    if mode == "substring":
        parts = [re.escape(w) for w in words]
    elif mode == "word":
        parts = [rf"(?<!\w){re.escape(w)}(?!\w)" for w in words]
    elif mode == "regex":
        parts = [f"(?:{w})" for w in words]
    else:
        raise ValueError("Unbekannter Modus")
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        return re.compile("|".join(parts), flags)
    except re.error:
        return None


def highlight_with_mark(text: str, pattern: Optional[re.Pattern]) -> str:
    """Erzeugt HTML mit <mark>‑Hervorhebung auf Basis eines Regex‑Patterns."""
    if not pattern:
        return html.escape(text)
    start_ph, end_ph = "<<<H>>>", "<<<E>>>"
    try:
        tmp = pattern.sub(start_ph + r"\g<0>" + end_ph, text)
    except re.error:
        return html.escape(text)
    esc = html.escape(tmp)
    return esc.replace(html.escape(start_ph), "<mark>").replace(html.escape(end_ph), "</mark>")


def build_snippets(content: str, pattern: Optional[re.Pattern], n_snippets: int, ctx: int) -> str:
    """Baut bis zu n_snippets Kontext‑Ausschnitte mit je ctx Zeichen. HTML‑String mit <mark>."""
    if not content:
        return ""
    if not pattern:
        preview = content[: max(10, 2 * ctx)]
        return html.escape(preview) + ("…" if len(content) > len(preview) else "")
    out = []
    try:
        for i, m in enumerate(pattern.finditer(content)):
            if i >= n_snippets:
                break
            a, b = m.span()
            start = max(0, a - ctx)
            end = min(len(content), b + ctx)
            snippet_raw = content[start:end]
            snippet_html = highlight_with_mark(snippet_raw, pattern)
            out.append(("…" if start > 0 else "") + snippet_html + ("…" if end < len(content) else ""))
    except re.error:
        preview = content[: max(10, 2 * ctx)]
        return html.escape(preview) + ("…" if len(content) > len(preview) else "")
    if not out:
        preview = content[: max(10, 2 * ctx)]
        return html.escape(preview) + ("…" if len(content) > len(preview) else "")
    return "<br><br>".join(out)


def read_df_from_sqlite_path(db_path: str, table: str, filename_col: str, content_col: str) -> pd.DataFrame:
    """Liest die Tabelle in ein DataFrame; füllt leere Inhalte defensiv auf."""
    conn = sqlite3.connect(db_path)
    try:
        query = f'SELECT "{filename_col}" AS filename, "{content_col}" AS content FROM "{table}"'
        df = pd.read_sql_query(query, conn)
    finally:
        conn.close()
    df["filename"] = df["filename"].astype(str)
    df["content"] = df["content"].fillna("").astype(str)
    return df


def read_df_from_upload_secure(db_upload, passphrase: Optional[str], table: str, filename_col: str, content_col: str) -> pd.DataFrame:
    """
    Akzeptiert:
      - .db/.sqlite direkt
      - .zip (AES‑256 verschlüsselt; Passphrase erforderlich)
    Entschlüsselung im Speicher; für sqlite wird kurz eine Tempdatei angelegt und direkt gelöscht.
    """
    name = (db_upload.name or "").lower()

    # Direkte .db
    if name.endswith(".db") or name.endswith(".sqlite"):
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(db_upload.read())
            tmp_path = tmp.name
        try:
            df = read_df_from_sqlite_path(tmp_path, table, filename_col, content_col)
        finally:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
        return df

    # Verschlüsselte .zip (AES‑256)
    if name.endswith(".zip"):
        if not passphrase:
            raise ValueError("Passphrase für das verschlüsselte ZIP fehlt.")
        data = db_upload.read()
        with pyzipper.AESZipFile(BytesIO(data), "r") as zf:
            zf.pwd = passphrase.encode("utf-8")
            # erste .db im Archiv verwenden
            candidates = [n for n in zf.namelist() if n.lower().endswith((".db", ".sqlite"))]
            if not candidates:
                raise ValueError("Keine .db/.sqlite in der ZIP gefunden.")
            db_bytes = zf.read(candidates[0])

        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(db_bytes)
            tmp_path = tmp.name
        try:
            df = read_df_from_sqlite_path(tmp_path, table, filename_col, content_col)
        finally:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
        return df

    raise ValueError("Nicht unterstütztes Dateiformat. Erlaubt: .db/.sqlite oder AES‑verschlüsseltes .zip.")


def compute_hits(df: pd.DataFrame, words: List[str], mode: str, case_sensitive: bool) -> pd.DataFrame:
    """Erzeugt 0/1‑Spalten je Keyword; berechnet __hits__ und __any_hit__."""
    if not words:
        return df
    case_flag = 0 if case_sensitive else re.IGNORECASE
    for term in words:
        col = term
        pattern = build_pattern(term, mode)
        if mode == "substring":
            df[col] = df["content"].str.contains(pattern, regex=False, na=False, case=case_sensitive).astype(int)
        else:
            df[col] = df["content"].str.contains(pattern, regex=True, na=False, flags=case_flag).astype(int)
    df["__hits__"] = df[words].sum(axis=1)
    df["__any_hit__"] = df["__hits__"] > 0
    return df


# -------------------------
# Sidebar / Eingaben
# -------------------------
with st.sidebar:
    st.header("1) Zugangsschutz (optional)")
    secret_gate = st.text_input("Zugangscode", type="password", help="Optionaler App‑Zugangscode (leer lassen, wenn nicht benötigt).")
    st.divider()

    st.header("2) Datenbank‑Upload")
    db_file = st.file_uploader("SQLite (.db/.sqlite) ODER verschlüsseltes .zip", type=["db", "sqlite", "zip"])
    zip_pass = st.text_input("Passphrase (nur für ZIP mit AES‑256)", type="password")
    st.caption("Empfehlung: DB vor dem Upload als **AES‑256 ZIP** verpacken (z. B. per pyzipper/7‑Zip).")

    # Begriff „gekrügert“ als UI‑Option – Beschreibung separat (unten im Info‑Abschnitt!)
    krueger_on_load = st.checkbox(
        "Daten sind vor Upload **gekrügert** (Krüger)",
        value=True,
        help="Aktiviere, wenn die Inhalte vor dem Upload 'gekrügert' wurden. (Details siehe Info‑Abschnitt unten.)",
    )

    st.divider()
    st.header("3) Tabelle & Spalten")
    table = st.text_input("Tabellenname", value="pdf_texts")
    filename_col = st.text_input("Spalte: Dateiname", value="filename")
    content_col = st.text_input("Spalte: Inhalt", value="content")

    st.divider()
    st.header("4) Keywords")
    words_text = st.text_area(
        "Keywords (eine pro Zeile oder getrennt durch , ; )",
        value="EIPA\nEINA\nEinkaufsinfosätze\nMATNR\nwe/re",
        height=140,
    )
    kw_file = st.file_uploader("Alternativ: Keywords‑Datei (.txt/.csv/.xlsx)", type=["txt", "csv", "xlsx"], key="kw")
    preferred_col = st.text_input("Spaltenname in CSV/XLSX (optional)", value="")
    mode = st.selectbox("Match‑Modus", options=["word", "substring", "regex"], index=0)
    case_sensitive = st.checkbox("Groß-/Kleinschreibung beachten", value=False)

    st.divider()
    st.header("5) Anzeige‑Optionen")
    n_snippets = st.slider("Anzahl Snippets pro Dokument", 1, 5, 2)
    ctx_chars = st.slider("Kontext‑Zeichen pro Treffer", 20, 200, 60, step=10)
    show_previews = st.checkbox("Text‑Previews anzeigen", value=True)
    show_fulltext = st.checkbox("Volltext‑Ansicht anbieten", value=False)

    st.divider()
    run = st.button("🔍 Suche starten", type="primary", use_container_width=True)


# Zugangsschutz (einfach)
if secret_gate:
    st.session_state.setdefault("_gate_ok", False)
    if not st.session_state["_gate_ok"]:
        gate_try = st.text_input("Bestätige Zugangscode", type="password")
        if st.button("Entsperren"):
            st.session_state["_gate_ok"] = (gate_try == secret_gate)
        st.stop()
else:
    st.session_state["_gate_ok"] = True


# Keywords sammeln
terms_text = parse_terms(words_text)
terms_file, used_col = load_terms_from_file(kw_file, preferred_col if preferred_col.strip() else None)
words: List[str] = []
seen = set()
for w in (terms_text + terms_file):
    if w not in seen:
        seen.add(w)
        words.append(w)

# Info‑Panel
c1, c2, c3 = st.columns(3)
c1.metric("Anzahl Keywords", len(words))
c2.write(
    "**Quelle:** "
    + ("Textfeld" if kw_file is None else f"Datei ({kw_file.name})" + (f", Spalte: {used_col}" if used_col else ""))
)
c3.write(f"**Modus:** {mode} • **Case‑sensitive:** {case_sensitive}")

st.divider()

# -------------------------
# Hauptlogik
# -------------------------
if run:
    if db_file is None:
        st.error("Bitte zuerst eine Datei hochladen (.db/.sqlite oder verschlüsseltes .zip).")
        st.stop()
    if db_file.name.lower().endswith(".zip") and not zip_pass:
        st.error("Bitte Passphrase für die verschlüsselte ZIP eingeben.")
        st.stop()
    if not words:
        st.error("Bitte mindestens ein Keyword eingeben oder eine Keyword‑Datei hochladen.")
        st.stop()

    with st.spinner("Entschlüsseln (falls ZIP), laden und suchen…"):
        try:
            df = read_df_from_upload_secure(
                db_file,
                zip_pass if db_file.name.lower().endswith(".zip") else None,
                table,
                filename_col,
                content_col,
            )
        except Exception as e:
            st.exception(e)
            st.stop()

        # WICHTIG: „gekrügert“ rückgängig machen, BEVOR gesucht/angezeigt wird
        # (Beschreibung des Verfahrens NICHT hier, sondern im Info‑Abschnitt unten!)
        if krueger_on_load:
            df["content"] = df["content"].astype(str).apply(lambda s: s[::-1] if s else s)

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
        # Liste getroffener Keywords
        matches["matched_keywords"] = matches.apply(lambda r: ", ".join([w for w in words if int(r.get(w, 0)) == 1]), axis=1)

        export_cols = ["filename", "__hits__", "matched_keywords"] + words
        export_df = matches[export_cols].sort_values(["__hits__", "filename"], ascending=[False, True])

        # Dateinamen IMMER in Original‑Darstellung (keine UI‑Spielereien)
        st.dataframe(
            export_df,
            use_container_width=True,
            height=min(600, 120 + 28 * min(len(export_df), 15)),
        )

        with st.expander("Nur Dateinamen anzeigen"):
            st.write("\n".join(export_df["filename"].tolist()))

        # CSV‑Export (reale Daten)
        csv_buf = StringIO()
        export_df.to_csv(csv_buf, index=False, encoding="utf-8")
        st.download_button(
            "⬇️ Treffer als CSV herunterladen",
            data=csv_buf.getvalue().encode("utf-8"),
            file_name="treffer.csv",
            mime="text/csv",
            use_container_width=True,
        )

        # Previews
        if show_previews:
            st.subheader("🔎 Text‑Previews (kontextualisierte Ausschnitte)")
            comb_pat = compile_combined_regex(words, mode, case_sensitive)
            max_preview_docs = st.slider("Max. Dokumente mit Preview anzeigen", 1, 200, min(50, len(matches)))
            preview_subset = matches.head(max_preview_docs).copy()
            preview_subset["__preview_html__"] = preview_subset["content"].apply(
                lambda txt: build_snippets(txt, comb_pat, n_snippets=n_snippets, ctx=ctx_chars)
            )

            for _, row in preview_subset.iterrows():
                # Dateiname IMMER original
                st.markdown(
                    f'<div class="preview-filename">{html.escape(row["filename"])}</div>',
                    unsafe_allow_html=True,
                )
                st.markdown(
                    f'<div class="preview-box">{row["__preview_html__"]}</div>',
                    unsafe_allow_html=True,
                )

        # Volltext
        if show_fulltext:
            st.subheader("📄 Volltext‑Ansicht (mit Hervorhebung)")
            comb_pat_full = compile_combined_regex(words, mode, case_sensitive)
            filenames = matches["filename"].tolist()
            chosen = st.selectbox("Dokument wählen", filenames)
            max_chars = st.slider("Max. Zeichen im Volltext rendern", 5_000, 300_000, 80_000, step=5_000)

            if chosen:
                full_row = matches[matches["filename"] == chosen].iloc[0]
                content_full = full_row["content"]
                truncated = content_full[:max_chars]
                html_full = highlight_with_mark(truncated, comb_pat_full)
                if len(content_full) > max_chars:
                    html_full += "<br><br><span class='small-note'>… (gekürzt)</span>"

                with st.expander(f"Volltext: {chosen}", expanded=True):  # Dateiname ORIGINAL
                    st.markdown(f"<div class='codeblock'>{html_full}</div>", unsafe_allow_html=True)

    else:
        st.info("Keine Treffer gefunden.")

# -------------------------
# Info‑Abschnitte (Beschreibung getrennt, wie gewünscht)
# -------------------------
with st.expander("ℹ️ Was bedeutet „gekrügert“? (Verfahrensbeschreibung)"):
    st.markdown(
        """
Das Krüger‑Verfahren: Eine formale, reversible Zeichenraumtransformation mit linearem Aufwand
Abstract
Das Krüger‑Verfahren ist eine verlustfreie, vollständig reversible Zeichenraumtransformation zur leichtgewichtigen, nutzungsnahen Modifikation textueller Datenströme. Kern des Ansatzes ist eine involutive Abbildung auf dem freien Monoid über einem endlichen Alphabet, die die Zeichenreihenfolge invertiert und damit eine semantisch neutrale Obfuskation bereitstellt. Im Gegensatz zu kryptographischen Hashfunktionen ist das Verfahren nicht präimagesicher, nicht kollisionsresistent und nicht als Sicherheitsmechanismus zu verstehen; es dient der prozessualen Markierung („gekrügert“) und der Display‑/Pipeline‑Entkopplung in Datenverarbeitungsstrecken. Die Transformation arbeitet in O(n) Zeit und O(1) zusätzlichem Speicher (streaming‑fähig).

1. Einleitung und Motivation
In datengetriebenen Arbeitsabläufen besteht häufig der Bedarf, Textinhalte prozessual von der Darstellung zu entkoppeln (z. B. zur Kennzeichnung bestimmter Verarbeitungsschritte, zur UI‑seitigen Trennung von „Rohzustand“ und „Anzeigezustand“ oder als bewusstes Easter‑Egg mit geringer kognitiver Störung der Lesbarkeit). Das Krüger‑Verfahren adressiert dies durch eine extrem einfache, deterministische und reversible Transformation: Inhalte werden gekrügert gespeichert und bei Nutzung ent‑krü gert wiedergegeben. Dadurch lassen sich Zustandswechsel klar signalisieren, ohne Semantik oder Länge der Daten zu verändern.

2. Formale Definition
Sei Σ\SigmaΣ ein endliches Alphabet (z. B. Unicode‑Codepoints) und Σ\*\Sigma^\*Σ\* die Menge aller endlichen Zeichenketten. Das Krüger‑Verfahren ist die Abbildung
K:Σ\*→Σ\*,K(s)=sRK: \Sigma^\* \rightarrow \Sigma^\*,\quad K(s) = s^RK:Σ\*→Σ\*,K(s)=sR
wobei sRs^RsR die Umkehrung der Zeichenfolge sss bezeichnet.
Eigenschaften:

Involution: K(K(s))=sK(K(s)) = sK(K(s))=s für alle s∈Σ\*s \in \Sigma^\*s∈Σ\*.
Bijektivität: KKK ist bijektiv mit K−1=KK^{-1} = KK−1=K.
Längenerhalt: ∣K(s)∣=∣s∣|K(s)| = |s|∣K(s)∣=∣s∣.
Informationsgehalt: Der Shannon‑Informationsgehalt bleibt erhalten; es findet keine Kompression/Expansion statt.
Nicht‑Hash: KKK ist kein Hash; insbesondere fehlen Kollisionsresistenz, Präimagesicherheit und Zweitpräimagesicherheit.


3. Algorithmische Realisierung
Zeit‑ und Speicherkomplexität:

Zeit: O(n)O(n)O(n) für eine Zeichenkette der Länge nnn.
Speicher: O(1)O(1)O(1) zusätzlich, etwa via Zwei‑Zeiger‑Technik (In‑Place‑Reversion) oder O(n)O(n)O(n) als Copy‑Out‑Variante (neuer Puffer).
Streaming‑Variante: Bei sequenzieller Ausgabe in umgekehrter Reihenfolge kann blockweise gearbeitet werden (Fensterung), mit stabiler Latenz und begrenztem Pufferspeicher.

Pseudocode (Copy‑Out):
Plain Textfunction KRUEGER(s):    # s: Eingabezeichenkette    n := length(s)    t := new buffer of size n    for i from 0 to n-1:        t[i] := s[n-1-i]    return tWeitere Zeilen anzeigen
Bemerkung zu Unicode:
Die Operation erfolgt auf Codepoint‑Ebene. Bei Strings mit kombinierenden Zeichen (Grapheme Clusters) kann die visuelle Darstellung nach Umkehr variieren. Für „display‑saubere“ Reversion kann optional eine Graphem‑Segmentierung (z. B. Unicode TR#29) angewendet werden.

4. Systemische Einbettung (Pipeline‑Sicht)
Krüger‑Speicherzustand („gekrügert“):

Persistierte Daten liegen gekrügert vor (d. h. Zeichenreihenfolge invertiert).
Der Zustand dient als prozessualer Marker, nicht als Sicherheitsmerkmal.

Nutzungszustand (ent‑krü gert):

Beim Lesen (z. B. Suche, Indexierung, UI‑Anzeige) wird KKK erneut angewandt, wodurch der Originaltext entsteht.
Nachgelagerte Komponenten (Volltextsuche, Previews, Export) arbeiten immer auf ent‑krü gerten Inhalten.

Dateinamen:

Immer im Original zu führen (nicht gekrügert). Dadurch bleiben Identifizierbarkeit, Nachvollziehbarkeit und Benutzerfreundlichkeit erhalten.


5. Theoretische Einordnung (Nicht‑Kryptografie)
Abgrenzung zu Hashfunktionen:

Hash: nicht‑invers, feste Ausgabelänge, Kollisionsresistenz angestrebt.
Krüger: invers, längenerhaltend, keine Sicherheitsziele.

Abgrenzung zu Verschlüsselung:

Verschlüsselung: semantische Sicherheit, Schlüsselmaterial, formale Angriffsmodelle.
Krüger: deterministische Permutation ohne Schlüssel, rein syntaktisch.

„Schein‑Sicherheit“ (Security Theater):

Das Verfahren erhöht nicht die Sicherheit, kann aber bewusst als prozessuales Signal genutzt werden (z. B. „Datensatz wurde vorprozessiert“). Für Vertraulichkeit ist echte Verschlüsselung (z. B. AES‑GCM) obligatorisch.


6. Varianten und Erweiterungen

Krüger‑n: Kn(s)K^n(s)Kn(s). Für gerade nnn: Kn(s)=sK^n(s) = sKn(s)=s; für ungerade nnn: Kn(s)=K(s)K^n(s) = K(s)Kn(s)=K(s). Praktisch ohne Mehrwert, aber analytisch nützlich (Idempotenz über Z2\mathbb{Z}_2Z2​).
Block‑Krüger: Reversion segmentweise (z. B. absatz‑ oder satzweise), falls Graphem‑Stabilität oder Metadaten‑Kohärenz gewünscht ist.
Gemischte Transform: Kombination mit Case‑Mapping (z. B. lowercasing) oder normalisierten Whitespaces – als reine Display‑Effekte, nicht zur „Härtung“.
Marker‑Einbettung: Metadatenflag „krueger_state=true“ im Datensatz; Prozessoren wenden KKK bedarfsorientiert an.


7. Evaluationsmetriken (heuristisch)

Perceptual Obfuscation Coefficient (POC): Anteil der Betrachter, die eine gekrügerte Sequenz auf Anhieb als „störend“ identifizieren; typischerweise hoch bei Fließtext.
Krüger Readability Index (KRI): Zeit bis zur semantischen Rekonstruktion beim Menschen (ohne Ent‑Krüger‑Schritt); dient nur zur Illustration, nicht zur Usability‑Optimierung.
Round‑Trip‑Fidelity (RTF): Anteil der Datensätze, die nach K∘KK \circ KK∘K bitgenau dem Ursprung entsprechen (hier 100 %, ausgenommen externe Normalisierungen).

(Diese Metriken sind rein didaktisch und haben keinen sicherheitstechnischen Aussagewert.)

8. Kompatibilität & Performance

Indexierung: Systeme, die auf ent‑krü gerten Inhalten arbeiten (z. B. Volltextsuche), funktionieren unverändert; die Reversion kann vor dem Matching erfolgen.
Streaming: Für sehr große Texte empfiehlt sich eine blockweise Reversion (z. B. 64 KiB‑Chunks) mit minimaler Latenz und begrenztem RAM‑Fußabdruck.
Komplexität: Linear in der Eingabelänge; Konstantfaktoren sind klein, die Implementierung ist trivial.


9. Sicherheit, Ethik und Governance

Das Krüger‑Verfahren ist kein Sicherheitsmechanismus und ersetzt keine Verschlüsselung oder Zugriffskontrolle.
Es darf nicht zur Umgehung vertraglicher, lizenzrechtlicher oder regulatorischer Vorgaben genutzt werden.
In Governance‑Kontexten sollte der Krüger‑Zustand transparent dokumentiert werden (z. B. Datenkatalog, Processing‑Logs).


10. Beispielhafte Referenzimplementierung (Sprach‑agnostischer Pseudocode)
Plain Text# Eingabe: Zeichenkette s# Ausgabe: gekrügerte Zeichenkette sRfunction KRUEGER(s):    return reverse(s)# Ent-Krügerung (identisch, da Involution)function DE_KRUEGER(sR):    return reverse(sR)Weitere Zeilen anzeigen

11. Fazit
Das Krüger‑Verfahren ist eine konzeptionell minimale, formal saubere und praktisch kostengünstige Methode zur prozessualen Markierung textueller Inhalte, die durch ihre Involution besticht. Es liefert keinen kryptographischen Mehrwert, ist jedoch hervorragend geeignet, Zustandswechsel in Pipelines klar und reversibel abzubilden – etwa: „gekrügert gespeichert, ent‑krü gert gesucht und angezeigt“. In Szenarien mit realen Sicherheitsanforderungen muss das Verfahren stets von echter Verschlüsselung und Zugriffskontrollen flankiert werden.
        """
    )

with st.expander("ℹ️ Sicherheit, Recht & Betrieb"):
    st.markdown(
        """
**Upload-Verarbeitung:** Uploads werden an den Server übertragen und **im RAM** verarbeitet; die App schreibt nur eine
kurzlebige Tempdatei für SQLite und löscht sie sofort. Es findet **keine** Persistenz statt.

**Verschlüsselung:** Wenn du ein **AES‑256 ZIP** hochlädst (z. B. mit *pyzipper* erstellt),
gib die Passphrase oben ein – die Entschlüsselung erfolgt nur zur Laufzeit.

**Rechtlicher Rahmen:** Prüfe Lizenz‑/Nutzungsbedingungen sowie ggf. TDM‑Regeln, bevor du Inhalte verarbeitest.
Diese App ersetzt **keine** Rechtsberatung.

**Best Practice:** Für streng vertrauliche Inhalte empfiehlt sich ein **self‑hosted** Deployment (on‑prem/Azure mit Private Link).
 
**Kein Rechtsrat.**  
Diese App ist ein technisches Hilfsmittel. **Sie ersetzt keine Rechtsberatung**. Wenn du juristische Fragen hast, wende dich
an **Rechtsabteilung oder Anwalt**. (Wir mögen Paragraphen – aber wir sind keine.)

**Du bleibst Verantwortlicher.**  
Du bestätigst, dass du **rechtmäßig Zugriff** auf alle hochgeladenen Inhalte hast und dass deren **Nutzung im Rahmen deiner Lizenzen**
erlaubt ist. Du prüfst selbst, ob **Nutzungsbedingungen, Lizenzklauseln oder Opt‑outs** („keine automatisierte Auswertung“) gelten.

**Keine Garantie, kein Gewährleistungszauber.**  
Die App wird „**as is**“ bereitgestellt – **ohne** Zusicherungen, **ohne** Gewährleistungen, **ohne** Versprechen auf Vollständigkeit
oder Eignung für einen bestimmten Zweck. (Wir drücken trotzdem die Daumen. Fest. Mit beiden Händen.)

**Kein Kopierservice, kein Content‑Export.**  
Die App dient dem **Auffinden** von Textstellen, nicht der **Weiterverbreitung** von Inhalten. Bitte respektiere Urheber‑ und
Leistungsschutzrechte sowie Vertragsklauseln. **Exportiert** werden nur **Trefferlisten/Metadaten**, nicht Volltexte.

**Kurzzeit‑Gedächtnis by Design.**  
Die App speichert nichts dauerhaft. **Du** bist dafür verantwortlich, etwaige **Löschpflichten** einzuhalten und keine
**kopierten** Volltexte außerhalb legitimer Zwecke zu behalten. (Wir sind flüchtig – nicht nachtragend.)

**Cloud? Nur wenn du willst.**  
Wenn du die App in einer öffentlichen Cloud ausführst, können Daten **vorübergehend** dort verarbeitet werden.
Wähle ggf. eine **self‑hosted** Variante (on‑prem/Azure mit Private Link), wenn Compliance das verlangt.
(**Du** entscheidest den Ort – wir spielen nur die Musik.)

**„gekrügert“ ≠ Kryptografie.**  
Der Ausdruck „gekrügert“ ist ein **Begriff** dieser App. Die dazugehörige **Verfahrensbeschreibung** steht separat oben.
Es ist **keine** Sicherheitsfunktion und **umgeht** keine Rechte. Es ist höchstens **technisch charmant**.

**Logs ohne Neugier.**  
Die App loggt **keine** Volltexte; wir beschränken uns auf das **Nötigste** (Fehler/Statistiken).
Wenn du erweiterte Logs einschaltest (selbst gebaut) – **deine Entscheidung, deine Verantwortlichkeit**.

**Keine Verbindung zu Verlagen.**  
Alle Marken‑ und Produktnamen gehören ihren jeweiligen Inhabern. Die App steht **in keiner Beziehung** zu Verlagen
oder Rechteinhabern und erhebt **keine Ansprüche** auf deren Inhalte.

**Use at your own risk (aber mit Stil).**  
Durch Nutzung bestätigst du, dass du diese Hinweise verstanden hast und **auf eigenes Risiko** handelst.
Wir liefern Code und Augenzwinkern – **Entscheidungen triffst du**.

**Salvatorisches Dessert.**  
Falls irgendetwas hiervon vor Gericht zerbröselt: Der Rest bleibt **lecker** (sprich: wirksam).
        """
    )
