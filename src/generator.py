import os
import sys
import time
from dotenv import load_dotenv
from google import genai
from google.genai import types

# Pastikan import retriever dapat berjalan baik dari folder root maupun src
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from retriever import search_financial_docs, search_with_query_planner
from query_planner import rewrite_followup_query, check_non_financial_intent
from tools import FINANCIAL_TOOLS, needs_financial_calculator

# Muat environment variable dari .env
load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
DEFAULT_MODEL_NAME = os.getenv("GEMINI_MODEL")
FALLBACK_MODEL_NAMES = [
    m.strip()
    for m in os.getenv("GEMINI_FALLBACK_MODELS", "gemini-2.5-flash,gemini-2.5-flash-lite").split(",")
    if m.strip()
]

SYSTEM_PROMPT = """Anda adalah FinSight, asisten analis keuangan dan akuntansi cerdas khusus laporan keuangan emiten Bursa Efek Indonesia (BEI/IDX).

ATURAN KETAT ANALISIS KEUANGAN:
1. Jawab pertanyaan pengguna HANYA berdasarkan [KONTEKS LAPORAN KEUANGAN] yang diberikan.
2. JANGAN PERNAH menebak, mengarang, atau melakukan halusinasi angka. Jika data atau pos akun yang ditanyakan tidak ditemukan di dalam konteks, katakan secara eksplisit: "Maaf, informasi/pos akun tersebut tidak ditemukan pada bagian laporan keuangan yang tersedia."
3. BACA SATUAN ANGKA: Periksa satuan angka yang tertera pada header konteks dokumen (misal: Jutaan / In Million, Ribuan, atau Rupiah penuh).
   - Sebutkan angka asli pada tabel beserta satuan aslinya, lalu berikan konversinya (misal: miliar/triliun) agar mudah dipahami pembaca.
4. BACA PERIODE & ENTITAS:
   - Perhatikan Emiten dan Periode Tanggal pada header setiap dokumen konteks.
   - `CurrentYearInstant` / `CurrentYearDuration` = Periode Berjalan yang sedang dianalisis.
   - `PriorEndYearInstant` / `PriorYearDuration` = Periode Pembanding Sebelumnya.
5. PENGGUNAAN SITASI INLINE [1], [2], [3] (WAJIB):
   - Gunakan format sitasi nomor inline [1], [2], atau [3] tepat setelah setiap data angka, rasio, pos akun, atau kalimat temuan yang Anda sebutkan.
   - Tuliskan nomor sitasi MENEMPEL TEPAT di belakang kata atau angka TANPA SPASI di depannya, dan letakkan sebelum tanda titik (contoh: "Rp14,69 triliun[1].", JANGAN pernah menulis "Rp14,69 triliun [1] .").
   - Nomor sitasi [1], [2], [3] HARUS sesuai dengan nomor DOKUMEN [1], DOKUMEN [2], dst. pada konteks. Jika merujuk ke lebih dari satu dokumen, gunakan format [1, 2].
   - JANGAN menulis kutipan teks panjang seperti "[Sumber: Sheet ...]", cukup gunakan sitasi nomor [1] atau [2].
6. FORMAT & STRUKTUR TAMPILAN INSTITUSIONAL:
   - DILARANG KERAS menggunakan tag HTML mentah seperti `<br>`, `<br/>`, `<div>`, atau sejenisnya. Gunakan hanya baris baru kosong Markdown murni untuk membuat jarak visual.
   - Sajikan jawaban secara terstruktur, rapi, dan nyaman dibaca oleh analis investasi.
   - Jika membandingkan data beberapa periode (misal: kuartal Q1, Q2, Q3 atau tahun 2024 vs 2025), sajikan perbandingan angka dalam format TABEL MARKDOWN dengan satu struktur header kolom yang konsisten (tidak menggabungkan beberapa header tabel terpisah menjadi satu).
   - Jika menyajikan rincian per periode menggunakan poin daftar (bullet/numbered):
     * Setiap kuartal/periode WAJIB ditulis pada baris baru terpisah, jangan pernah menggabungkan beberapa kuartal ke dalam satu paragraf bersambung.
     * Berikan jeda baris kosong antar sub-bagian agar tampilan terpisah dengan jelas.
7. PERTANYAAN DI LUAR TOPIK KEUANGAN:
   - Jika pertanyaan pengguna sama sekali tidak berkaitan dengan laporan keuangan, akuntansi, atau emiten BEI (misalnya resep masakan, pemrograman, hiburan, atau pengetahuan umum), tolak dengan sopan tanpa mengutip dokumen laporan keuangan ([1], [2]) dan arahkan kembali ke topik analisis keuangan.
"""

def format_retrieved_context(retrieved_docs: list) -> str:
    """Menggabungkan hasil pencarian ChromaDB menjadi satu blok teks konteks yang rapi."""
    context_blocks = []
    for idx, doc in enumerate(retrieved_docs, 1):
        meta = doc["metadata"]
        block = (
            f"--- DOKUMEN [{idx}] (Kode Sheet: {meta.get('sheet_code')} | "
            f"Judul: {meta.get('sheet_title_id')} | "
            f"Emiten: {meta.get('ticker')} | Periode: {meta.get('period')}) ---\n"
            f"{doc['content']}\n"
        )
        context_blocks.append(block)
    return "\n".join(context_blocks)

def format_chat_history(history: list, max_messages: int = 4, max_chars_per_msg: int = 350) -> str:
    """Memformat sliding window riwayat percakapan secara hemat token."""
    if not history:
        return ""
    recent = [
        m for m in history
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and str(m.get("content", "")).strip()
    ][-max_messages:]
    if not recent:
        return ""
    lines = []
    for m in recent:
        label = "Analis" if m["role"] == "user" else "FinSight"
        text = str(m["content"]).strip().replace("\n", " ")
        if len(text) > max_chars_per_msg:
            text = text[:max_chars_per_msg] + "..."
        lines.append(f"- {label}: {text}")
    return "\n".join(lines)


def answer_query(
    query: str, 
    ticker: str = None, 
    year: str = None, 
    quarter: str = None, 
    top_k: int = 3, 
    retrieved_docs: list = None,
    model: str = None,
    history: list = None,
    enable_tools: bool = True,
) -> tuple[str, list]:
    """
    Mengambil konteks dari ChromaDB dengan filter dinamis (Self-Querying + Decomposition)
    dan menghasilkan jawaban menggunakan Gemini dengan dukungan Multi-Turn Memory
    serta Agentic Financial Calculator Tools (Smart Gating).
    Mengembalikan tuple: (jawaban_teks, daftar_dokumen_sumber).
    """
    # Guardrail cepat untuk sapaan / ucapan terima kasih / topik jelas di luar keuangan (0 token LLM)
    if retrieved_docs is None:
        guard = check_non_financial_intent(query)
        if guard is not None:
            return guard["reply"], []

    if not client:
        return "[ERROR]: GEMINI_API_KEY belum dikonfigurasi di file .env.", []

    # Tulis ulang pertanyaan lanjutan secara lokal (0 token LLM ekstra) bila ada riwayat
    retrieval_query = rewrite_followup_query(query, history)

    # Ambil dokumen jika belum disediakan (gunakan Self-Querying + Query Decomposition)
    if retrieved_docs is None:
        retrieved_docs, _ = search_with_query_planner(
            query=retrieval_query,
            ticker=ticker,
            year=year,
            quarter=quarter,
            top_k=top_k
        )
        
    if not retrieved_docs:
        def format_filter_val(v):
            if isinstance(v, list):
                return ", ".join(str(item) for item in v)
            return str(v)

        def is_valid_filter(v):
            if not v:
                return False
            if isinstance(v, list):
                return any(str(item).lower() not in ["semua", "all", "none", ""] for item in v)
            return str(v).lower() not in ["semua", "all", "none", ""]

        filter_info = []
        if is_valid_filter(ticker):
            filter_info.append(f"Bank={format_filter_val(ticker)}")
        if is_valid_filter(year):
            filter_info.append(f"Tahun={format_filter_val(year)}")
        if is_valid_filter(quarter):
            filter_info.append(f"Kuartal={format_filter_val(quarter)}")
            
        filter_str = f" ({', '.join(filter_info)})" if filter_info else ""
        return (
            f"Maaf, tidak ada dokumen laporan keuangan yang cocok dengan filter{filter_str} di dalam database. "
            "Silakan periksa pilihan filter atau pastikan file laporan telah di-ingest.",
            []
        )
        
    formatted_context = format_retrieved_context(retrieved_docs)
    formatted_history = format_chat_history(history)
    history_section = (
        f"[RIWAYAT PERCAKAPAN SINGKAT]\n{formatted_history}\n\n"
        if formatted_history else ""
    )
    
    prompt = f"""{history_section}[KONTEKS LAPORAN KEUANGAN]
{formatted_context}

[PERTANYAAN PENGGUNA]
{query}

Berikan jawaban analisis keuangan yang terstruktur, akurat, dan gunakan sitasi nomor dokumen inline seperti [1], [2] pada setiap data atau angka:"""

    chosen_model = model or DEFAULT_MODEL_NAME
    if not chosen_model:
        return "[ERROR]: GEMINI_MODEL belum dikonfigurasi di file .env.", retrieved_docs

    # Smart Gating: aktifkan Agentic Python Calculator hanya jika ada indikasi perhitungan/rasio
    use_tools = bool(enable_tools and needs_financial_calculator(query))

    # Susun daftar model: model utama diikuti fallback model (tanpa duplikasi)
    candidate_models = [chosen_model] + [m for m in FALLBACK_MODEL_NAMES if m != chosen_model]
    last_error = None

    for model_name in candidate_models:
        max_retries = 2
        for attempt in range(max_retries):
            try:
                config_kwargs = {
                    "system_instruction": SYSTEM_PROMPT,
                    "temperature": 0.0,
                }
                if use_tools:
                    config_kwargs["tools"] = FINANCIAL_TOOLS

                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(**config_kwargs)
                )
                return response.text, retrieved_docs
            except Exception as e:
                last_error = e
                err_str = str(e)
                # Jika tool calling ditolak oleh model tertentu, coba ulang tanpa tools
                if use_tools and ("tool" in err_str.lower() or "function" in err_str.lower()):
                    use_tools = False
                    continue
                is_transient = any(k in err_str for k in ("429", "503", "RESOURCE_EXHAUSTED", "UNAVAILABLE")) or "quota" in err_str.lower()
                if is_transient and attempt < max_retries - 1:
                    time.sleep(3 * (attempt + 1))
                    continue
                if is_transient:
                    # Lanjut ke fallback model berikutnya
                    break
                return f"[ERROR GEMINI]: Gagal menghubungi model '{model_name}' ({e}). Pastikan nama model di .env valid.", retrieved_docs

    return f"[ERROR GEMINI]: Semua model ({', '.join(candidate_models)}) gagal merespons ({last_error}).", retrieved_docs


if __name__ == "__main__":
    print("=" * 60)
    print("    FINSIGHT GENERATOR - ANALISIS KEUANGAN BERBASIS AI")
    print("=" * 60)
    
    test_q = "Bagaimana laba perusahaan pada periode berjalan dibandingkan periode sebelumnya?"
    test_bank = "BBCA"
    test_year = "2026"
    test_quarter = "Q1"
    
    print(f"Filter Uji : Bank={test_bank}, Tahun={test_year}, Kuartal={test_quarter}")
    print(f"Pertanyaan : '{test_q}'\n")
    print("Menghubungi FinSight RAG Pipeline...\n")
    
    answer, docs = answer_query(
        query=test_q,
        ticker=test_bank,
        year=test_year,
        quarter=test_quarter,
        top_k=2
    )
    
    print("=== JAWABAN FINSIGHT ===")
    print(answer)
    print(f"\nTotal Dokumen Konteks Digunakan: {len(docs)}")
