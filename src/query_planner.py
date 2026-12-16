"""
FinSight Query Planner — Self-Querying & Query Decomposition (Phase 2)
----------------------------------------------------------------------
1. Self-Querying: Mengekstrak otomatis filter `ticker`, `year`, dan `quarter`
   dari kalimat alami pengguna apabila filter belum diisi secara eksplisit.
2. Query Decomposition: Memecah pertanyaan perbandingan multi-emiten,
   multi-periode, atau multi-topik menjadi daftar sub-query terarah agar
   setiap entitas/periode mendapat cakupan retrieval yang seimbang.
"""

import re


# Alias populer emiten BEI -> Ticker resmi
ENTITY_ALIASES = {
    "BCA": "BBCA",
    "BANK CENTRAL ASIA": "BBCA",
    "BNI": "BBNI",
    "BANK NEGARA INDONESIA": "BBNI",
    "BRI": "BBRI",
    "BANK RAKYAT INDONESIA": "BBRI",
    "MANDIRI": "BMRI",
    "BANK MANDIRI": "BMRI",
    "BTN": "BBTN",
    "BSI": "BRIS",
}


def extract_self_query_filters(
    query: str,
    available_banks: list[str] = None,
    available_years: list[str] = None,
) -> dict:
    """
    Mengekstrak ticker, tahun, dan kuartal dari teks pertanyaan alami.
    Mengembalikan dict: {"tickers": [...], "years": [...], "quarters": [...]}.
    """
    q_upper = query.upper()
    q_lower = query.lower()

    # 1. Ekstrak Ticker / Emiten
    known_banks = {b.upper() for b in (available_banks or [])}
    found_tickers = []

    for bank in sorted(known_banks):
        if re.search(rf"\b{re.escape(bank)}\b", q_upper):
            found_tickers.append(bank)

    for alias, ticker in ENTITY_ALIASES.items():
        if re.search(rf"\b{re.escape(alias)}\b", q_upper):
            if (not known_banks or ticker in known_banks) and ticker not in found_tickers:
                found_tickers.append(ticker)

    # 2. Ekstrak Tahun (4 digit, misal 2025, 2026)
    known_years = {str(y) for y in (available_years or [])}
    raw_years = re.findall(r"\b(20\d{2})\b", query)
    found_years = []
    for y in raw_years:
        if (not known_years or y in known_years) and y not in found_years:
            found_years.append(y)

    # 3. Ekstrak Kuartal / Periode
    quarter_patterns = [
        ("Q1", [r"\bq1\b", r"\bkuartal\s*1\b", r"\bkuartal\s+pertama\b", r"\btriwulan\s*1\b", r"\btw\s*1\b", r"\b31\s+maret\b"]),
        ("Q2", [r"\bq2\b", r"\bkuartal\s*2\b", r"\bkuartal\s+kedua\b", r"\btriwulan\s*2\b", r"\btw\s*2\b", r"\bsemester\s*1\b", r"\b30\s+juni\b"]),
        ("Q3", [r"\bq3\b", r"\bkuartal\s*3\b", r"\bkuartal\s+ketiga\b", r"\btriwulan\s*3\b", r"\btw\s*3\b", r"\b30\s+september\b"]),
        ("Tahunan", [r"\btahunan\b", r"\bannual\b", r"\bfull\s*year\b", r"\b31\s+desember\b", r"\bfy\s*20\d{2}\b"]),
    ]
    found_quarters = []
    for q_label, patterns in quarter_patterns:
        if any(re.search(p, q_lower) for p in patterns):
            if q_label not in found_quarters:
                found_quarters.append(q_label)

    return {
        "tickers": found_tickers,
        "years": found_years,
        "quarters": found_quarters,
    }


def _normalize_filter_to_list(val) -> list[str]:
    if not val:
        return []
    raw = val if isinstance(val, list) else str(val).split(",")
    out = []
    for item in raw:
        s = str(item).strip()
        if s and s.lower() not in {"semua", "all", "none", ""}:
            out.append(s)
    return out


def _detect_multi_topics(query: str) -> list[str]:
    """Mendeteksi jika 1 pertanyaan menanyakan 2 laporan utama berbeda sekaligus (misal Kas + Laba Bersih)."""
    q_lower = query.lower()
    topic_groups = [
        ("neraca", ["kas", "total aset", "liabilitas", "pinjaman", "kredit", "neraca", "posisi keuangan"]),
        ("laba_rugi", ["laba bersih", "laba rugi", "pendapatan bunga", "beban bunga", "eps", "per saham"]),
        ("arus_kas", ["arus kas", "aktivitas operasi", "aktivitas investasi", "aktivitas pendanaan"]),
        ("ekuitas", ["perubahan ekuitas", "saldo laba", "modal saham"]),
    ]
    matched_topics = []
    for name, kws in topic_groups:
        if any(kw in q_lower for kw in kws):
            if name == "neraca" and "arus kas" in q_lower and "total aset" not in q_lower and "liabilitas" not in q_lower:
                continue
            matched_topics.append(name)
    return matched_topics


def rewrite_followup_query(query: str, history: list[dict] = None) -> str:
    """
    Contextual Query Rewriting ringan (tanpa panggilan LLM ekstra) untuk
    pertanyaan lanjutan seperti "kalau tahun sebelumnya berapa?" atau
    "berapa persen kenaikannya?" berdasarkan pertanyaan user terakhir di riwayat.
    """
    if not history:
        return query

    q_clean = str(query or "").strip()
    q_lower = q_clean.lower()

    followup_cues = (
        "kalau", "bagaimana dengan", "gimana dengan", "tahun lalu",
        "tahun sebelumnya", "kuartal sebelumnya", "periode sebelumnya",
        "angka tadi", "tersebut", "itu", "nya", "kenaikannya",
        "penurunannya", "pertumbuhannya", "bandingkan dengan",
    )
    has_cue = any(cue in q_lower for cue in followup_cues)
    is_short = len(q_clean.split()) <= 6

    if not (has_cue or is_short):
        return q_clean

    # Ambil pesan user terakhir dari history
    last_user_q = ""
    for msg in reversed(history):
        if isinstance(msg, dict) and msg.get("role") == "user" and msg.get("content"):
            last_user_q = str(msg["content"]).strip()
            break

    if not last_user_q or last_user_q.lower() == q_lower:
        return q_clean

    # Gabungkan konteks topik singkat dari pertanyaan sebelumnya
    return f"{q_clean} (konteks sebelumnya: {last_user_q[:160]})"


_FINANCIAL_DOMAIN_HINTS = (
    "laba", "rugi", "aset", "liabilitas", "ekuitas", "kas", "arus kas", "neraca",
    "pendapatan", "beban", "bunga", "kredit", "pinjaman", "giro", "tabungan",
    "deposito", "dpk", "modal", "dividen", "saham", "eps", "nim", "roe", "roa",
    "ldr", "npl", "car", "bopo", "casa", "psak", "kebijakan", "akuntansi",
    "laporan", "keuangan", "finansial", "emiten", "bank", "kuartal", "tahunan",
    "periode", "sheet", "pos akun", "penyusutan", "pajak", "syariah", "wadiah",
    "wakalah", "syirkah", "bbca", "bbni", "bbri", "bmri", "bca", "bni", "bri",
    "mandiri", "bei", "idx", "rasio", "margin", "marjin", "pertumbuhan",
)

_OFF_TOPIC_PATTERNS = (
    r"\bkode\s+(python|java|js|javascript|c\+\+|php|html|css|sql)\b",
    r"\b(buatkan|bikin|tulis)\s+(kode|coding|script|program|puisi|cerpen|pantun|lirik|lagu|esai)\b",
    r"\b(resep\s+masak|resep\s+\w+|cuaca\s+hari\s+ini|ramalan\s+zodiak|film\s+bagus|main\s+game)\b",
    r"\b(programming|debugging|react|fastapi|docker|kubernetes)\b",
)


def check_non_financial_intent(query: str) -> dict | None:
    """
    Guardrail cepat (0 token LLM, 0 query ChromaDB) untuk menangani:
      1. Sapaan / small-talk ("hai", "halo", "tes", dll.)
      2. Ucapan terima kasih / penutup ("makasih", "terima kasih", "oke")
      3. Pertanyaan identitas bot ("siapa kamu", "bisa apa")
      4. Permintaan jelas di luar domain keuangan (misal coding, resep, puisi)

    Mengembalikan dict {"intent": ..., "reply": ...} jika ditangani langsung,
    atau None jika pertanyaan perlu diproses oleh pipeline RAG keuangan.
    """
    q_raw = str(query or "").strip()
    if not q_raw:
        return {
            "intent": "empty",
            "reply": "Silakan masukkan pertanyaan seputar laporan keuangan emiten BEI yang ingin Anda analisis.",
        }

    q_clean = re.sub(r"[^\w\s]", "", q_raw.lower()).strip()
    words = q_clean.split()

    # Jika mengandung istilah keuangan/emiten (word-boundary), selalu teruskan ke RAG
    if any(re.search(rf"\b{re.escape(hint)}\b", q_clean) for hint in _FINANCIAL_DOMAIN_HINTS):
        return None

    # 1. Sapaan / tes koneksi
    greeting_exact = {
        "hai", "hi", "halo", "hello", "hey", "hei", "p", "ping", "tes", "test",
        "pagi", "selamat pagi", "siang", "selamat siang", "sore", "selamat sore",
        "malam", "selamat malam", "assalamualaikum", "assalamu alaikum",
        "halo finsight", "hai finsight", "hi finsight",
    }
    if q_clean in greeting_exact or (len(words) <= 3 and words and words[0] in {"hai", "hi", "halo", "hello", "hey"}):
        return {
            "intent": "greeting",
            "reply": (
                "Halo! Saya **FinSight**, asisten analisis laporan keuangan emiten Bursa Efek Indonesia (BEI).\n\n"
                "Anda dapat langsung menanyakan data atau perbandingan dari laporan keuangan yang tersedia, misalnya:\n"
                "- *Berapa laba bersih BBCA pada Q1 2026 dibandingkan periode sebelumnya?*\n"
                "- *Bandingkan total aset dan kas BBCA dan BBNI pada Q1 2026.*\n"
                "- *Bagaimana rincian pinjaman berdasarkan sektor ekonomi BBCA Q1 2026?*"
            ),
        }

    # 2. Ucapan terima kasih / penutup singkat
    thanks_exact = {
        "terima kasih", "makasih", "makasi", "thanks", "thank you", "thx", "tq",
        "oke", "ok", "okay", "sip", "siap", "mantap", "baik", "noted",
        "oke makasih", "ok terima kasih", "terima kasih banyak",
    }
    if q_clean in thanks_exact:
        return {
            "intent": "thanks",
            "reply": "Sama-sama! Jika ada pos akun, rasio, atau perbandingan laporan keuangan lain yang ingin dianalisis, silakan tanyakan kapan saja.",
        }

    # 3. Identitas / bantuan
    identity_patterns = (
        r"\bsiapa\s+(kamu|anda)\b",
        r"\b(kamu|anda)\s+siapa\b",
        r"\bapa\s+itu\s+finsight\b",
        r"\bbisa\s+(apa|bantu\s+apa)\b",
        r"^(help|bantuan|menu)$",
    )
    if any(re.search(p, q_clean) for p in identity_patterns):
        return {
            "intent": "identity",
            "reply": (
                "Saya **FinSight**, asisten AI berbasis RAG khusus analisis laporan keuangan XBRL emiten BEI.\n\n"
                "Saya dapat membantu Anda menelusuri:\n"
                "- **Laporan Keuangan Utama**: Neraca (Posisi Keuangan), Laba Rugi, Arus Kas, dan Perubahan Ekuitas.\n"
                "- **Catatan & Rincian**: Aset tetap, rincian pinjaman per sektor/tipe/mata uang, giro, tabungan, deposito, dan kebijakan akuntansi.\n"
                "- **Perbandingan & Kalkulasi**: Perbandingan lintas bank/periode serta perhitungan pertumbuhan dan rasio keuangan bersitasi."
            ),
        }

    # 4. Permintaan jelas di luar domain keuangan
    if any(re.search(p, q_raw.lower()) for p in _OFF_TOPIC_PATTERNS):
        return {
            "intent": "out_of_domain",
            "reply": (
                "Maaf, **FinSight** dirancang khusus untuk analisis laporan keuangan dan akuntansi emiten BEI, "
                "sehingga saya tidak dapat membantu permintaan di luar topik keuangan.\n\n"
                "Silakan ajukan pertanyaan terkait neraca, laba rugi, arus kas, rasio keuangan, atau catatan laporan keuangan emiten yang tersedia."
            ),
        }

    return None


def plan_queries(
    query: str,
    ticker=None,
    year=None,
    quarter=None,
    available_banks: list[str] = None,
    available_years: list[str] = None,
) -> dict:
    """
    Menghasilkan rencana eksekusi query (Self-Querying + Query Decomposition).

    Output:
      {
        "self_query_applied": bool,
        "decomposed": bool,
        "resolved_filters": {"tickers": [...], "years": [...], "quarters": [...]},
        "sub_queries": [{"query": str, "ticker": ..., "year": ..., "quarter": ...}, ...]
      }
    """
    explicit_tickers = [t.upper() for t in _normalize_filter_to_list(ticker)]
    explicit_years = _normalize_filter_to_list(year)
    explicit_quarters = [
        "Tahunan" if q.upper() == "TAHUNAN" else q.upper()
        for q in _normalize_filter_to_list(quarter)
    ]

    extracted = extract_self_query_filters(
        query,
        available_banks=available_banks,
        available_years=available_years,
    )

    self_query_applied = False
    final_tickers = explicit_tickers
    if not final_tickers and extracted["tickers"]:
        final_tickers = extracted["tickers"]
        self_query_applied = True

    final_years = explicit_years
    if not final_years and extracted["years"]:
        final_years = extracted["years"]
        self_query_applied = True

    final_quarters = explicit_quarters
    if not final_quarters and extracted["quarters"]:
        final_quarters = extracted["quarters"]
        self_query_applied = True

    sub_queries = []

    # Dekomposisi 1: Multi-Bank (misal BBCA & BBNI)
    if len(final_tickers) > 1:
        for t in final_tickers:
            sub_queries.append({
                "query": query,
                "ticker": t,
                "year": final_years if final_years else None,
                "quarter": final_quarters if final_quarters else None,
            })
    # Dekomposisi 2: Multi-Tahun atau Multi-Kuartal (misal 2025 vs 2026)
    elif len(final_years) > 1:
        for y in final_years:
            sub_queries.append({
                "query": query,
                "ticker": final_tickers[0] if final_tickers else None,
                "year": y,
                "quarter": final_quarters if final_quarters else None,
            })
    elif len(final_quarters) > 1:
        for q in final_quarters:
            sub_queries.append({
                "query": query,
                "ticker": final_tickers[0] if final_tickers else None,
                "year": final_years[0] if final_years else None,
                "quarter": q,
            })
    else:
        # Dekomposisi 3: Multi-Topik (misal "Berapa kas dan laba bersih BBCA Q1 2026?")
        topics = _detect_multi_topics(query)
        if len(topics) >= 2:
            topic_prompt_map = {
                "neraca": "posisi keuangan neraca kas aset liabilitas",
                "laba_rugi": "laporan laba rugi pendapatan bunga beban bunga laba bersih",
                "arus_kas": "laporan arus kas aktivitas operasi investasi pendanaan",
                "ekuitas": "laporan perubahan ekuitas modal saham saldo laba",
            }
            for tp in topics[:2]:
                sub_queries.append({
                    "query": f"{query} ({topic_prompt_map[tp]})",
                    "ticker": final_tickers[0] if final_tickers else None,
                    "year": final_years[0] if final_years else None,
                    "quarter": final_quarters[0] if final_quarters else None,
                })
        else:
            sub_queries.append({
                "query": query,
                "ticker": final_tickers[0] if final_tickers else None,
                "year": final_years[0] if final_years else None,
                "quarter": final_quarters[0] if final_quarters else None,
            })

    return {
        "self_query_applied": self_query_applied,
        "decomposed": len(sub_queries) > 1,
        "resolved_filters": {
            "tickers": final_tickers,
            "years": final_years,
            "quarters": final_quarters,
        },
        "sub_queries": sub_queries,
    }
