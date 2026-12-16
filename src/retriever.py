import os
import re
import json
import math
import time
import chromadb
from chromadb.utils import embedding_functions
from chromadb.api.types import Documents, EmbeddingFunction, Embeddings
from dotenv import load_dotenv

try:
    from rank_bm25 import BM25Okapi
except ImportError:
    BM25Okapi = None

load_dotenv()

JSON_DATA_PATH = os.path.join("data", "processed", "financial_rag_data.json")
CHROMA_DB_DIR = os.path.join("vectorstore")
COLLECTION_NAME = "idx_financial_statements"
EMBEDDING_MODEL_NAME = os.getenv("EMBEDDING_MODEL")
EMBEDDING_DIMENSION = int(os.getenv("EMBEDDING_DIMENSION", "0"))

# Daftar kode sheet Laporan Keuangan Utama (Primary Financial Statements)
PRIMARY_STATEMENT_CODES = {"4220000", "4312000", "4322000", "4410000", "4410000PY", "4510000", "4520000"}

def compact_markdown_table(text: str) -> str:
    """Merapatkan spasi hanya pada baris tabel Markdown (yang diawali dengan '|')."""
    cleaned_lines = []
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            if re.match(r"^\|[\s:\-\|]+\|$", stripped):
                cleaned_lines.append("|---|---|---|")
                continue
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            cleaned_lines.append("| " + " | ".join(cells) + " |")
        else:
            cleaned_lines.append(line)
    return "\n".join(cleaned_lines)

def build_embedding_summary(doc_content: str, metadata: dict) -> str:
    """Menaruh kata kunci laporan & daftar pos akun di baris paling atas untuk model embedding."""
    sheet_code = str(metadata.get("sheet_code", ""))
    title = metadata.get("sheet_title_id", "")
    
    # Tambahkan sinonim populer untuk laporan utama agar model embedding langsung mengenali
    alias_keywords = ""
    if sheet_code == "4220000":
        alias_keywords = "Neraca, Balance Sheet, Posisi Keuangan, Kas, Giro, Pinjaman, Total Aset, Liabilitas, Ekuitas"
    elif sheet_code in {"4312000", "4322000"}:
        alias_keywords = "Laporan Laba Rugi, Income Statement, Profit and Loss, Pendapatan Bunga, Beban Bunga, Laba Bersih, Jumlah Laba Rugi, EPS"
    elif sheet_code in {"4510000", "4520000"}:
        alias_keywords = "Laporan Arus Kas, Cash Flow Statement, Aktivitas Operasi, Investasi, Pendanaan, Kas dan Setara Kas"
    elif sheet_code in {"4410000", "4410000PY"}:
        alias_keywords = "Laporan Perubahan Ekuitas, Modal Saham, Saldo Laba Ditahan"

    account_names = []
    for line in doc_content.split("\n"):
        stripped = line.strip()
        if stripped.startswith("|") and not re.match(r"^\|[\s:\-\|]+\|$", stripped):
            parts = [p.strip() for p in stripped.strip("|").split("|")]
            if parts and parts[0] not in ["Pos_Akun", "Deskripsi", "Topik", ""]:
                account_names.append(parts[0])
                
    # Batasi daftar pos akun maksimal 35 item pertama di header agar ringkas
    accounts_str = ", ".join(account_names[:35])
    
    header_summary = f"[{sheet_code}] {title}\n"
    if alias_keywords:
        header_summary += f"Kata Kunci Utama: {alias_keywords}\n"
    if accounts_str:
        header_summary += f"Pos Akun: {accounts_str}\n\n"
        
    return header_summary + compact_markdown_table(doc_content)

_CHROMA_CLIENT = None
_EMBEDDING_FN = None


class GeminiEmbeddingFunction(EmbeddingFunction):
    """ChromaDB EmbeddingFunction ringan berbasis Google Gemini Embedding API (tanpa PyTorch)."""

    def __init__(self, model_name: str = "gemini-embedding-001", dimension: int = 0, batch_size: int = 10):
        from google import genai
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise ValueError("GEMINI_API_KEY wajib diset di .env untuk menggunakan Gemini Embedding API.")
        self.client = genai.Client(api_key=api_key)
        self.model_name = model_name
        self.dimension = int(dimension) if dimension else 0
        self.batch_size = batch_size

    def __call__(self, input: Documents) -> Embeddings:
        from google.genai import types
        texts = [str(t) if t else " " for t in input]
        all_embeddings: Embeddings = []

        for start in range(0, len(texts), self.batch_size):
            batch = texts[start : start + self.batch_size]
            cfg = (
                types.EmbedContentConfig(output_dimensionality=self.dimension)
                if self.dimension > 0
                else None
            )
            last_err = None
            for attempt in range(8):
                try:
                    resp = self.client.models.embed_content(
                        model=self.model_name,
                        contents=batch,
                        config=cfg,
                    )
                    all_embeddings.extend([list(e.values) for e in resp.embeddings])
                    last_err = None
                    break
                except Exception as e:
                    last_err = e
                    err_str = str(e)
                    is_transient = any(k in err_str for k in ("429", "503", "RESOURCE_EXHAUSTED", "UNAVAILABLE"))
                    if is_transient and attempt < 7:
                        m = re.search(r"retry in (\d+(?:\.\d+)?)s", err_str, re.IGNORECASE)
                        wait_sec = (float(m.group(1)) + 3.0) if m else min(65.0, 15.0 * (attempt + 1))
                        print(f"  [Rate Limit 429] Menunggu {wait_sec:.1f} detik sebelum lanjut (percobaan {attempt + 1}/7)...")
                        time.sleep(wait_sec)
                        continue
                    raise
            if last_err is not None:
                raise last_err
            if start + self.batch_size < len(texts):
                time.sleep(1.0)

        return all_embeddings


def _is_gemini_embedding(model_name: str | None) -> bool:
    if not model_name:
        return False
    m = model_name.strip().lower()
    return m.startswith(("gemini-embedding", "models/gemini-embedding", "text-embedding-"))


def _get_chunk_params() -> dict:
    """Ukuran child chunk adaptif: besar untuk Gemini (2.048 token), ringkas untuk MiniLM (128 token)."""
    if _is_gemini_embedding(EMBEDDING_MODEL_NAME):
        return {
            "max_table_rows": 40,
            "overlap_rows": 4,
            "max_narrative_chars": 2400,
            "overlap_chars": 250,
        }
    return {
        "max_table_rows": 8,
        "overlap_rows": 2,
        "max_narrative_chars": 420,
        "overlap_chars": 80,
    }


def get_chroma_client():
    global _CHROMA_CLIENT
    if _CHROMA_CLIENT is None:
        _CHROMA_CLIENT = chromadb.PersistentClient(path=CHROMA_DB_DIR)
    return _CHROMA_CLIENT

def get_embedding_function():
    global _EMBEDDING_FN
    if _EMBEDDING_FN is None:
        if _is_gemini_embedding(EMBEDDING_MODEL_NAME):
            _EMBEDDING_FN = GeminiEmbeddingFunction(
                model_name=EMBEDDING_MODEL_NAME,
                dimension=EMBEDDING_DIMENSION,
            )
        elif not EMBEDDING_MODEL_NAME or EMBEDDING_MODEL_NAME.strip().lower() in ("default", "onnx"):
            _EMBEDDING_FN = embedding_functions.DefaultEmbeddingFunction()
        else:
            try:
                _EMBEDDING_FN = embedding_functions.SentenceTransformerEmbeddingFunction(
                    model_name=EMBEDDING_MODEL_NAME,
                    device="cpu"
                )
            except Exception:
                # Fallback ke built-in ONNX embedding ChromaDB jika PyTorch belum terpasang
                _EMBEDDING_FN = embedding_functions.DefaultEmbeddingFunction()
    return _EMBEDDING_FN

def get_chroma_collection(collection_name: str = COLLECTION_NAME, with_embeddings: bool = True):
    client = get_chroma_client()
    if with_embeddings:
        emb_fn = get_embedding_function()
        return client.get_or_create_collection(
            name=collection_name,
            embedding_function=emb_fn,
            metadata={"hnsw:space": "cosine"}
        )
    else:
        try:
            return client.get_collection(name=collection_name)
        except Exception:
            emb_fn = get_embedding_function()
            return client.get_or_create_collection(name=collection_name, embedding_function=emb_fn)

def get_available_entities(collection_name: str = COLLECTION_NAME) -> dict:
    """Mengambil daftar emiten (ticker) dan periode yang saat ini tersimpan di ChromaDB atau JSON tanpa memuat model PyTorch."""
    summary = {}
    try:
        collection = get_chroma_collection(collection_name, with_embeddings=False)
        if collection and collection.count() > 0:
            data = collection.get(include=["metadatas"])
            metadatas = data.get("metadatas", [])
            for meta in metadatas:
                ticker = meta.get("ticker", "UNKNOWN").upper()
                period = meta.get("period", "UNKNOWN")
                if ticker not in summary:
                    summary[ticker] = set()
                summary[ticker].add(period)
    except Exception:
        pass

    # Jika ChromaDB kosong, baca metadata dari file JSON hasil ekstraksi jika ada
    if not summary and os.path.exists(JSON_DATA_PATH):
        try:
            with open(JSON_DATA_PATH, "r", encoding="utf-8") as f:
                items = json.load(f)
            for item in items:
                meta = item.get("metadata", {})
                ticker = meta.get("ticker", "UNKNOWN").upper()
                period = meta.get("period", "UNKNOWN")
                if ticker and ticker != "UNKNOWN":
                    if ticker not in summary:
                        summary[ticker] = set()
                    if period and period != "UNKNOWN":
                        summary[ticker].add(period)
        except Exception:
            pass

    return {k: sorted(list(v)) for k, v in summary.items()}

def get_filter_options(collection_name: str = COLLECTION_NAME) -> dict:
    """
    Mengembalikan opsi unik Bank, Tahun, dan Kuartal yang tersedia secara dinamis dari database.
    """
    available = get_available_entities(collection_name)
    banks = sorted(list(available.keys()))
    
    all_periods = set()
    for periods in available.values():
        all_periods.update(periods)
        
    years = sorted(list({p.split("-")[0] for p in all_periods if re.match(r"^\d{4}", p)}), reverse=True)
    
    quarters_found = set()
    for p in all_periods:
        if p.endswith("03-31"):
            quarters_found.add("Q1")
        elif p.endswith("06-30"):
            quarters_found.add("Q2")
        elif p.endswith("09-30"):
            quarters_found.add("Q3")
        elif p.endswith("12-31"):
            quarters_found.add("Tahunan")
            
    standard_quarters = ["Q1", "Q2", "Q3", "Tahunan"]
    quarters = [q for q in standard_quarters if q in quarters_found]
        
    return {
        "banks": banks,
        "years": years,
        "quarters": quarters
    }

def resolve_period_from_quarter(quarter_input: str, year: str = None, available_periods: list = None) -> str:
    """
    Menerjemahkan input tahun & kuartal fleksibel
    (misal: year='2025', quarter='Q1' atau 'Tahunan', atau quarter='2025 Q1')
    menjadi format tanggal akhir periode (YYYY-MM-DD).
    """
    if not quarter_input and not year:
        return None
        
    q_str = str(quarter_input).strip().upper() if quarter_input else ""
    y_str = str(year).strip() if year else ""
    
    # 1. Jika pengguna langsung memasukkan format tanggal lengkap YYYY-MM-DD
    if re.match(r"^\d{4}-\d{2}-\d{2}$", q_str):
        return q_str
        
    # Ekstrak tahun jika tertulis di dalam teks kuartal (misal: "2025 Q1" atau "Q3 2026")
    year_in_q = re.search(r"\b(20\d{2})\b", q_str)
    if year_in_q:
        y_str = year_in_q.group(1)
        # Bersihkan tahun dari string kuartal
        q_str = q_str.replace(y_str, "").strip()

    quarter_month_map = {
        "1": "03-31",
        "Q1": "03-31",
        "I": "03-31",
        "TW1": "03-31",
        "TW 1": "03-31",
        "KUARTAL 1": "03-31",
        "2": "06-30",
        "Q2": "06-30",
        "II": "06-30",
        "TW2": "06-30",
        "TW 2": "06-30",
        "KUARTAL 2": "06-30",
        "SEMESTER 1": "06-30",
        "3": "09-30",
        "Q3": "09-30",
        "III": "09-30",
        "TW3": "09-30",
        "TW 3": "09-30",
        "KUARTAL 3": "09-30",
        "4": "12-31",
        "Q4": "12-31",
        "IV": "12-31",
        "TW4": "12-31",
        "TW 4": "12-31",
        "KUARTAL 4": "12-31",
        "TAHUNAN": "12-31",
        "ANNUAL": "12-31",
        "FY": "12-31"
    }
    
    target_month_day = quarter_month_map.get(q_str)
    
    # Jika tahun dan kuartal/bulan spesifik diketahui langsung
    if y_str and target_month_day:
        target_period = f"{y_str}-{target_month_day}"
        if available_periods:
            if target_period in available_periods:
                return target_period
        return target_period

    # Jika hanya tahun yang diketahui atau dicocokkan dengan periode yang tersedia
    if available_periods:
        for p in available_periods:
            match_y = (not y_str) or p.startswith(y_str)
            match_q = (not target_month_day) or p.endswith(target_month_day)
            if match_y and match_q:
                return p
                
    if y_str and target_month_day:
        return f"{y_str}-{target_month_day}"
        
    return None

_PARENT_STORE = None


def _load_parent_store(json_path: str = JSON_DATA_PATH) -> dict:
    """Memuat docstore parent (dokumen utuh per sheet/topik) ke memori secara lazy."""
    global _PARENT_STORE
    if _PARENT_STORE is None:
        _PARENT_STORE = {}
        if os.path.exists(json_path):
            try:
                with open(json_path, "r", encoding="utf-8") as f:
                    items = json.load(f)
                for item in items:
                    _PARENT_STORE[item["id"]] = {
                        "content": compact_markdown_table(item["page_content"]),
                        "metadata": item["metadata"],
                    }
            except Exception:
                pass
    return _PARENT_STORE


def get_parent_doc(parent_id: str, json_path: str = JSON_DATA_PATH) -> dict | None:
    """Mengambil konten penuh dokumen Parent berdasarkan parent_id."""
    store = _load_parent_store(json_path)
    return store.get(parent_id)


def split_into_child_chunks(
    parent_item: dict,
    max_table_rows: int = 8,
    overlap_rows: int = 2,
    max_narrative_chars: int = 420,
    overlap_chars: int = 80,
) -> list[dict]:
    """
    Memecah 1 Parent Chunk (sheet/topik utuh) menjadi beberapa Child Chunks kecil
    agar seluruh baris tabel dan paragraf masuk ke jendela token model embedding
    tanpa terpotong (Parent-Child Chunking).
    """
    parent_id = parent_item["id"]
    meta = dict(parent_item["metadata"])
    sheet_code = str(meta.get("sheet_code", ""))
    title = str(meta.get("sheet_title_id", ""))
    doc_type = meta.get("doc_type", "")
    compact_text = compact_markdown_table(parent_item["page_content"])

    alias_short = ""
    if sheet_code == "4220000":
        alias_short = " (Neraca, Posisi Keuangan)"
    elif sheet_code in {"4312000", "4322000"}:
        alias_short = " (Laba Rugi, Income Statement)"
    elif sheet_code in {"4510000", "4520000"}:
        alias_short = " (Arus Kas, Cash Flow)"
    elif sheet_code in {"4410000", "4410000PY"}:
        alias_short = " (Perubahan Ekuitas)"

    prefix = f"[{sheet_code}] {title}{alias_short}\n"
    children = []

    if doc_type in {"financial_table", "breakdown_table"}:
        lines = compact_text.split("\n")
        table_lines = [ln for ln in lines if ln.strip().startswith("|") and ln.strip().endswith("|")]
        if len(table_lines) >= 3:
            header_line = table_lines[0]
            sep_line = table_lines[1]
            data_rows = table_lines[2:]
            step = max(1, max_table_rows - overlap_rows)

            if len(data_rows) <= max_table_rows:
                slices = [data_rows]
            else:
                slices = []
                for start in range(0, len(data_rows), step):
                    chunk_rows = data_rows[start:start + max_table_rows]
                    if chunk_rows:
                        slices.append(chunk_rows)
                    if start + max_table_rows >= len(data_rows):
                        break

            for idx, chunk_rows in enumerate(slices, 1):
                child_text = prefix + "\n".join([header_line, sep_line] + chunk_rows)
                child_meta = {**meta, "parent_id": parent_id, "is_child": True, "child_index": idx}
                children.append({"id": f"{parent_id}__c{idx}", "content": child_text, "metadata": child_meta})
            return children

    # Narasi / pengungkapan (atau tabel non-standar): pecah per jendela karakter
    body = compact_text
    if "\n\n" in compact_text:
        parts = compact_text.split("\n\n", 1)
        if parts[0].startswith("Emiten:"):
            body = parts[1].strip()

    if len(body) <= max_narrative_chars:
        child_meta = {**meta, "parent_id": parent_id, "is_child": True, "child_index": 1}
        children.append({"id": f"{parent_id}__c1", "content": prefix + body, "metadata": child_meta})
        return children

    step = max(100, max_narrative_chars - overlap_chars)
    idx = 1
    start = 0
    while start < len(body):
        end = min(start + max_narrative_chars, len(body))
        if end < len(body):
            # Cari batas spasi agar tidak memotong tengah kata
            space_pos = body.rfind(" ", start + step // 2, end)
            if space_pos > start:
                end = space_pos
        segment = body[start:end].strip()
        if segment:
            child_meta = {**meta, "parent_id": parent_id, "is_child": True, "child_index": idx}
            children.append({"id": f"{parent_id}__c{idx}", "content": prefix + segment, "metadata": child_meta})
            idx += 1
        if end >= len(body):
            break
        start = max(start + 1, end - overlap_chars)

    return children


def build_vector_store(
    json_path: str = JSON_DATA_PATH,
    collection_name: str = COLLECTION_NAME,
    reset: bool = True,
):
    global _PARENT_STORE
    if not os.path.exists(json_path):
        raise FileNotFoundError(f"File JSON tidak ditemukan: {json_path}")

    with open(json_path, "r", encoding="utf-8") as f:
        parent_chunks = json.load(f)

    # Segarkan Parent Docstore di memori
    _PARENT_STORE = {
        item["id"]: {
            "content": compact_markdown_table(item["page_content"]),
            "metadata": item["metadata"],
        }
        for item in parent_chunks
    }

    client = get_chroma_client()
    if reset:
        try:
            client.delete_collection(name=collection_name)
        except Exception:
            pass
    collection = get_chroma_collection(collection_name)

    chunk_params = _get_chunk_params()
    ids, documents_for_embedding, metadatas = [], [], []
    for parent in parent_chunks:
        for child in split_into_child_chunks(parent, **chunk_params):
            ids.append(child["id"])
            documents_for_embedding.append(child["content"])
            metadatas.append(child["metadata"])

    # Jika reset=False, lewati ID yang sudah tersimpan agar proses dapat dilanjutkan (resumable)
    if not reset and collection.count() > 0:
        existing_ids = set(collection.get(include=[])["ids"])
        filtered = [
            (cid, doc, meta)
            for cid, doc, meta in zip(ids, documents_for_embedding, metadatas)
            if cid not in existing_ids
        ]
        if not filtered:
            print(f"[2/2] Seluruh {len(ids)} child chunks sudah terindeks di ChromaDB.")
            return
        ids, documents_for_embedding, metadatas = map(list, zip(*filtered))
        print(f"[Resume] Melanjutkan {len(ids)} child chunks yang belum terindeks...")

    print(
        f"[1/2] Parent-Child Chunking: {len(parent_chunks)} parent chunks -> "
        f"{len(ids)} child chunks untuk di-embed..."
    )

    is_gemini = _is_gemini_embedding(EMBEDDING_MODEL_NAME)
    batch_size = 10 if is_gemini else 200
    total = len(ids)
    for start_idx in range(0, total, batch_size):
        end_idx = min(start_idx + batch_size, total)
        collection.upsert(
            ids=ids[start_idx:end_idx],
            documents=documents_for_embedding[start_idx:end_idx],
            metadatas=metadatas[start_idx:end_idx]
        )
        print(f"  -> Progress: {end_idx}/{total} child chunks tersimpan...")
        if is_gemini and end_idx < total:
            time.sleep(2.0)

    print(f"[2/2] Selesai! Total child chunks tersimpan di ChromaDB: {collection.count()}")


def index_document_chunks(chunks: list, collection_name: str = COLLECTION_NAME) -> int:
    """Mengindeks daftar parent chunk dokumen baru sebagai child chunks ke ChromaDB."""
    if not chunks:
        return 0
    store = _load_parent_store()
    collection = get_chroma_collection(collection_name)
    chunk_params = _get_chunk_params()
    ids, documents_for_embedding, metadatas = [], [], []

    for parent in chunks:
        store[parent["id"]] = {
            "content": compact_markdown_table(parent["page_content"]),
            "metadata": parent["metadata"],
        }
        for child in split_into_child_chunks(parent, **chunk_params):
            ids.append(child["id"])
            documents_for_embedding.append(child["content"])
            metadatas.append(child["metadata"])

    is_gemini = _is_gemini_embedding(EMBEDDING_MODEL_NAME)
    batch_size = 10 if is_gemini else 200
    total = len(ids)
    for start_idx in range(0, total, batch_size):
        end_idx = min(start_idx + batch_size, total)
        collection.upsert(
            ids=ids[start_idx:end_idx],
            documents=documents_for_embedding[start_idx:end_idx],
            metadatas=metadatas[start_idx:end_idx]
        )
        if is_gemini and end_idx < total:
            time.sleep(2.0)
    return total

def _tokenize_for_bm25(text: str, extra_stopwords: set = None) -> list[str]:
    """Tokenisasi ringan bahasa Indonesia & istilah keuangan untuk Okapi BM25."""
    base_stopwords = {
        "berapa", "jumlah", "total", "nilai", "pada", "periode", "berjalan",
        "sebelumnya", "dan", "yang", "dari", "untuk", "apakah", "bagaimana",
        "tahun", "bank", "kuartal", "adalah", "atau", "dengan", "dalam", "di",
        "ke", "per", "ini", "itu", "oleh", "atas", "serta", "antara",
    }
    sw = base_stopwords | (extra_stopwords or set())
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    return [t for t in tokens if len(t) >= 2 and t not in sw]


def _compute_bm25_scores(query_tokens: list[str], tokenized_corpus: list[list[str]]) -> list[float]:
    """Menghitung skor Okapi BM25 menggunakan rank_bm25 (dengan fallback pure-Python)."""
    if not query_tokens or not tokenized_corpus:
        return [0.0] * len(tokenized_corpus)

    if BM25Okapi is not None:
        bm25 = BM25Okapi(tokenized_corpus)
        return [float(s) for s in bm25.get_scores(query_tokens)]

    # Fallback pure-Python Okapi BM25 jika rank_bm25 tidak terpasang
    n_docs = len(tokenized_corpus)
    avgdl = sum(len(doc) for doc in tokenized_corpus) / max(n_docs, 1)
    k1, b = 1.5, 0.75
    doc_freqs = {}
    for doc in tokenized_corpus:
        for term in set(doc):
            doc_freqs[term] = doc_freqs.get(term, 0) + 1

    scores = []
    for doc in tokenized_corpus:
        dl = len(doc)
        if dl == 0:
            scores.append(0.0)
            continue
        tf_map = {}
        for t in doc:
            tf_map[t] = tf_map.get(t, 0) + 1
        score = 0.0
        for q_t in query_tokens:
            df = doc_freqs.get(q_t, 0)
            if df == 0:
                continue
            idf = math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
            tf = tf_map.get(q_t, 0)
            score += idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * dl / max(avgdl, 1e-9)))
        scores.append(score)
    return scores


def _aggregate_children_to_parents(candidates: list[dict], top_k: int) -> list[dict]:
    """
    Mengembalikan dokumen Parent utuh berdasarkan child chunk dengan skor terbaik,
    sekaligus mendeduplikasi agar 1 sheet yang sama tidak muncul berulang kali.
    """
    seen_parents = set()
    aggregated = []
    for cand in candidates:
        meta = cand.get("metadata", {})
        parent_id = meta.get("parent_id", cand["id"])
        if parent_id in seen_parents:
            continue
        seen_parents.add(parent_id)

        parent_doc = get_parent_doc(parent_id)
        if parent_doc:
            full_content = parent_doc["content"]
            parent_meta = dict(parent_doc["metadata"])
        else:
            full_content = cand["content"]
            parent_meta = dict(meta)

        aggregated.append({
            "id": parent_id,
            "content": full_content,
            "metadata": parent_meta,
            "distance": cand["distance"],
            "bm25_score": cand.get("bm25_score", 0.0),
            "rrf_score": cand.get("rrf_score", 0.0),
            "hybrid_score": cand["hybrid_score"],
            "matched_child_id": cand["id"],
        })
        if len(aggregated) >= top_k:
            break
    return aggregated


def search_financial_docs(
    query: str, 
    ticker: str = None, 
    year: str = None,
    quarter: str = None, 
    period: str = None, 
    top_k: int = 3, 
    doc_type_filter: str = None,
    collection_name: str = COLLECTION_NAME,
    search_mode: str = "hybrid",
    rrf_k: int = 60,
):
    """
    True Hybrid Search (BM25 + ChromaDB Dense Vector + Reciprocal Rank Fusion)
    dengan Parent-Child Chunking, kalibrasi intent laporan keuangan, & filter dinamis.

    Parameter `search_mode`:
      - "hybrid" (default): BM25 + Dense Vector + RRF + Financial Intent Calibration
      - "vector"          : Baseline Dense Vector Search (ChromaDB cosine murni)
      - "bm25"            : Sparse Lexical Search (Okapi BM25 murni)
    """
    collection = get_chroma_collection(collection_name)
    total_docs = collection.count()
    if total_docs == 0:
        build_vector_store(collection_name=collection_name)
        total_docs = collection.count()
        
    # --- 1. DYNAMIC METADATA FILTERING (Bank, Tahun & Kuartal) ---
    where_conditions = []
    clean_tickers = []
    clean_years = []
    clean_quarters = []
    
    # Filter Ticker (Mendukung string tunggal, comma-separated, atau list)
    if ticker:
        raw_list = ticker if isinstance(ticker, list) else str(ticker).split(",")
        clean_tickers = [str(t).strip().upper() for t in raw_list if str(t).strip() and str(t).strip().lower() not in ["semua", "all", "none", ""]]
        if len(clean_tickers) == 1:
            where_conditions.append({"ticker": clean_tickers[0]})
        elif len(clean_tickers) > 1:
            where_conditions.append({"ticker": {"$in": clean_tickers}})

    # Filter Tahun (Mendukung string tunggal, comma-separated, atau list)
    if year:
        raw_years = year if isinstance(year, list) else str(year).split(",")
        clean_years = [str(y).strip() for y in raw_years if str(y).strip() and str(y).strip().lower() not in ["semua", "all", "none", ""]]
        if len(clean_years) == 1:
            where_conditions.append({"year": clean_years[0]})
        elif len(clean_years) > 1:
            where_conditions.append({"year": {"$in": clean_years}})

    # Filter Kuartal (Mendukung string tunggal, comma-separated, atau list)
    if quarter:
        raw_q = quarter if isinstance(quarter, list) else str(quarter).split(",")
        clean_quarters = []
        for q in raw_q:
            q_s = str(q).strip()
            if q_s and q_s.lower() not in ["semua", "all", "none", ""]:
                q_upper = q_s.upper()
                clean_quarters.append("Tahunan" if q_upper == "TAHUNAN" else q_upper)
        if len(clean_quarters) == 1:
            where_conditions.append({"quarter": clean_quarters[0]})
        elif len(clean_quarters) > 1:
            where_conditions.append({"quarter": {"$in": clean_quarters}})

    if period:
        clean_period = str(period).strip()
        if clean_period and clean_period.lower() not in ["semua", "all", "none", ""]:
            where_conditions.append({"period": clean_period})
        
    if doc_type_filter:
        where_conditions.append({"doc_type": doc_type_filter})
        
    if len(where_conditions) == 1:
        where_clause = where_conditions[0]
    elif len(where_conditions) > 1:
        where_clause = {"$and": where_conditions}
    else:
        where_clause = None
        
    # Ambil kandidat dari ChromaDB (sudah terurut dari jarak cosine terkecil -> terbesar)
    n_query = total_docs
    try:
        results = collection.query(
            query_texts=[query],
            n_results=n_query,
            where=where_clause
        )
    except Exception:
        results = collection.query(
            query_texts=[query],
            n_results=min(total_docs, max(top_k * 10, 40)),
            where=where_clause
        )
    
    if not results or not results["ids"] or len(results["ids"][0]) == 0:
        return []

    n_candidates = len(results["ids"][0])
    ids_list = results["ids"][0]
    docs_list = results["documents"][0]
    metas_list = results["metadatas"][0]
    dists_list = results["distances"][0]

    # --- MODE 1: BASELINE DENSE VECTOR ONLY ---
    if search_mode == "vector":
        candidates = []
        for i in range(n_candidates):
            cosine_dist = float(dists_list[i])
            candidates.append({
                "id": ids_list[i],
                "content": docs_list[i],
                "metadata": metas_list[i],
                "distance": round(cosine_dist, 4),
                "bm25_score": 0.0,
                "rrf_score": round(1.0 / (rrf_k + i + 1), 6),
                "hybrid_score": round(1.0 - cosine_dist, 4),
            })
        return _aggregate_children_to_parents(candidates, top_k=top_k)

    # --- 2. OKAPI BM25 SCORING (Leksikal pada seluruh isi child chunks) ---
    filter_stopwords = {t.lower() for t in clean_tickers} | {y.lower() for y in clean_years} | {q.lower() for q in clean_quarters}
    query_tokens = _tokenize_for_bm25(query, extra_stopwords=filter_stopwords)
    tokenized_corpus = [_tokenize_for_bm25(doc, extra_stopwords=filter_stopwords) for doc in docs_list]
    bm25_scores = _compute_bm25_scores(query_tokens, tokenized_corpus)

    # Peringkat BM25 (1 = terbaik; tie-break dengan jarak cosine terkecil)
    bm25_order = sorted(range(n_candidates), key=lambda idx: (-bm25_scores[idx], dists_list[idx]))
    bm25_ranks = {idx: rank + 1 for rank, idx in enumerate(bm25_order)}

    # --- MODE 2: SPARSE BM25 ONLY ---
    if search_mode == "bm25":
        candidates = []
        for idx in bm25_order:
            cosine_dist = float(dists_list[idx])
            b_score = float(bm25_scores[idx])
            candidates.append({
                "id": ids_list[idx],
                "content": docs_list[idx],
                "metadata": metas_list[idx],
                "distance": round(cosine_dist, 4),
                "bm25_score": round(b_score, 4),
                "rrf_score": round(1.0 / (rrf_k + bm25_ranks[idx]), 6),
                "hybrid_score": round(b_score, 4),
            })
        return _aggregate_children_to_parents(candidates, top_k=top_k)

    # --- 3. PARENT-LEVEL RECIPROCAL RANK FUSION (RRF) + FINANCIAL INTENT CALIBRATION ---
    # Agregasi skor terbaik tiap Parent dari seluruh child chunk-nya sebelum RRF
    # agar sheet dengan banyak child chunk tidak menggeser peringkat sheet lain.
    parent_best = {}
    for i in range(n_candidates):
        meta = metas_list[i]
        pid = meta.get("parent_id", ids_list[i])
        cosine_dist = float(dists_list[i])
        b_score = float(bm25_scores[i])

        if pid not in parent_best:
            parent_best[pid] = {
                "parent_id": pid,
                "best_dist": cosine_dist,
                "best_bm25": b_score,
                "best_child_id": ids_list[i],
                "sample_content": docs_list[i],
                "sample_meta": meta,
            }
        else:
            if cosine_dist < parent_best[pid]["best_dist"]:
                parent_best[pid]["best_dist"] = cosine_dist
                parent_best[pid]["best_child_id"] = ids_list[i]
            if b_score > parent_best[pid]["best_bm25"]:
                parent_best[pid]["best_bm25"] = b_score

    parent_ids = list(parent_best.keys())
    vec_order = sorted(parent_ids, key=lambda pid: parent_best[pid]["best_dist"])
    vec_ranks = {pid: rank + 1 for rank, pid in enumerate(vec_order)}

    bm25_p_order = sorted(
        parent_ids,
        key=lambda pid: (-parent_best[pid]["best_bm25"], parent_best[pid]["best_dist"])
    )
    bm25_p_ranks = {pid: rank + 1 for rank, pid in enumerate(bm25_p_order)}

    q_lower = query.lower()
    is_policy_query = any(w in q_lower for w in ["kebijakan", "psak", "definisi", "metode penyusutan", "prinsip"])
    is_detail_note_query = any(
        w in q_lower for w in [
            "berdasarkan", "rincian", "aset tetap", "aset hak guna", "tingkat bunga",
            "sektor ekonomi", "mata uang", "syariah", "wadiah", "wakalah",
            "catatan", "pengungkapan", "informasi penting", "dana syirkah",
        ]
    )

    target_sheets = set()
    if not is_detail_note_query:
        # Posisi Keuangan / Neraca
        if any(w in q_lower for w in ["kas", "giro", "tabungan", "deposito", "aset", "liabilitas", "pinjaman", "kredit", "neraca", "posisi keuangan", "obligasi", "piutang", "persediaan"]):
            if "arus kas" not in q_lower:
                target_sheets.add("4220000")
        # Laba Rugi Komprehensif
        if any(w in q_lower for w in ["laba", "rugi", "pendapatan", "beban", "komprehensif", "eps", "per saham", "opex", "pajak", "penjualan", "cogs", "beban pokok"]):
            target_sheets.update(["4322000", "4312000"])
        # Arus Kas
        if "arus kas" in q_lower or "aktivitas operasi" in q_lower or "aktivitas investasi" in q_lower or "aktivitas pendanaan" in q_lower:
            target_sheets.update(["4510000", "4520000"])
        # Perubahan Ekuitas
        if "perubahan ekuitas" in q_lower or "modal saham" in q_lower or "saldo laba" in q_lower or "dividen" in q_lower:
            target_sheets.update(["4410000", "4410000PY"])

    scored_parents = []
    for pid in parent_ids:
        entry = parent_best[pid]
        parent_doc = get_parent_doc(pid)
        full_content = parent_doc["content"] if parent_doc else entry["sample_content"]
        meta = dict(parent_doc["metadata"]) if parent_doc else dict(entry["sample_meta"])

        sheet_code = str(meta.get("sheet_code", ""))
        doc_type = meta.get("doc_type", "")
        title_lower = str(meta.get("sheet_title_id", "")).lower()

        cosine_dist = entry["best_dist"]
        b_score = entry["best_bm25"]

        rrf_vec = 1.0 / (rrf_k + vec_ranks[pid])
        rrf_bm25 = (1.0 / (rrf_k + bm25_p_ranks[pid])) if b_score > 0 else 0.0
        rrf_score = rrf_vec + rrf_bm25

        domain_boost = 0.0
        if is_policy_query:
            if doc_type == "narrative_disclosure":
                domain_boost += 0.008
        elif not is_detail_note_query:
            if sheet_code in target_sheets:
                domain_boost += 0.012
            elif sheet_code in PRIMARY_STATEMENT_CODES:
                domain_boost += 0.003
            elif doc_type == "narrative_disclosure":
                domain_boost -= 0.005

        title_hits = sum(1 for t in query_tokens if t in title_lower)
        if title_hits > 0:
            domain_boost += min(0.006, 0.002 * title_hits)

        final_score = rrf_score + domain_boost

        scored_parents.append({
            "id": pid,
            "content": full_content,
            "metadata": meta,
            "distance": round(cosine_dist, 4),
            "bm25_score": round(b_score, 4),
            "rrf_score": round(rrf_score, 6),
            "hybrid_score": round(final_score, 4),
            "matched_child_id": entry["best_child_id"],
        })

    scored_parents.sort(key=lambda x: (-x["hybrid_score"], x["distance"]))
    return scored_parents[:top_k]


def search_with_query_planner(
    query: str,
    ticker=None,
    year=None,
    quarter=None,
    top_k: int = 3,
    collection_name: str = COLLECTION_NAME,
    search_mode: str = "hybrid",
) -> tuple[list[dict], dict]:
    """
    Retrieval dengan Self-Querying & Query Decomposition (Phase 2).
    Mengembalikan tuple: (daftar_dokumen_parent, plan_dict).
    """
    try:
        from src.query_planner import plan_queries
    except ImportError:
        from query_planner import plan_queries

    filter_opts = get_filter_options(collection_name)
    plan = plan_queries(
        query=query,
        ticker=ticker,
        year=year,
        quarter=quarter,
        available_banks=filter_opts.get("banks", []),
        available_years=filter_opts.get("years", []),
    )

    sub_queries = plan["sub_queries"]
    if len(sub_queries) == 1:
        sq = sub_queries[0]
        hits = search_financial_docs(
            query=sq["query"],
            ticker=sq["ticker"],
            year=sq["year"],
            quarter=sq["quarter"],
            top_k=top_k,
            collection_name=collection_name,
            search_mode=search_mode,
        )
        return hits, plan

    # Jalankan retrieval per sub-query lalu gabungkan secara round-robin (seimbang per entitas/periode/topik)
    per_sub_k = max(2, math.ceil(top_k / len(sub_queries)) + 1)
    per_sub_results = []
    for sq in sub_queries:
        sub_hits = search_financial_docs(
            query=sq["query"],
            ticker=sq["ticker"],
            year=sq["year"],
            quarter=sq["quarter"],
            top_k=per_sub_k,
            collection_name=collection_name,
            search_mode=search_mode,
        )
        per_sub_results.append(sub_hits)

    merged = []
    seen_ids = set()
    max_len = max((len(r) for r in per_sub_results), default=0)
    for rank_idx in range(max_len):
        for sub_hits in per_sub_results:
            if rank_idx < len(sub_hits):
                doc = sub_hits[rank_idx]
                if doc["id"] not in seen_ids:
                    seen_ids.add(doc["id"])
                    merged.append(doc)
                    if len(merged) >= top_k:
                        return merged, plan
    return merged, plan


if __name__ == "__main__":
    print("=" * 60)
    print("    FINSIGHT RETRIEVER - PENCARIAN DOKUMEN KEUANGAN DINAMIS")
    print("=" * 60)
    
    # 1. Tampilkan data yang tersedia di database
    available = get_available_entities()
    if not available:
        print("\nDatabase kosong, sedang membangun index awal...")
        build_vector_store()
        available = get_available_entities()
        
    print("\nData Bank / Emiten & Periode yang Tersedia di Database:")
    for ticker_name, periods in available.items():
        print(f"  • Bank/Ticker : {ticker_name}")
        print(f"    Periode     : {', '.join(periods)}")
    print("-" * 60)
    
    # 2. Minta input dinamis dari pengguna
    try:
        user_bank = input("\n[1/4] Mau dari Bank/Emiten apa? (misal: BBCA, BBNI, kosongkan jika semua): ").strip()
        user_year = input("[2/4] Mau tahun berapa? (misal: 2025, 2026, kosongkan jika semua): ").strip()
        user_quarter = input("[3/4] Mau kuartal berapa? (misal: Q1, Q2, Q3, Tahunan/Q4, kosongkan jika semua): ").strip()
        user_question = input("[4/4] Masukkan pertanyaan keuangan Anda: ").strip()
    except (EOFError, KeyboardInterrupt):
        user_bank = "BBCA"
        user_year = "2026"
        user_quarter = "Q1"
        user_question = "Berapa jumlah kas dan laba bersih pada periode berjalan?"
        print(f"\n(Mode Non-Interaktif terdeteksi, input pengujian: Bank={user_bank}, Tahun={user_year}, Q={user_quarter}, Pertanyaan='{user_question}')")

    if not user_question:
        user_question = "Berapa jumlah kas dan laba bersih pada periode berjalan?"
        print(f"Pertanyaan kosong, menggunakan default: '{user_question}'")
        
    print(f"\n[PROSES] Mencari dokumen relevan untuk Bank='{user_bank or 'Semua'}', Tahun='{user_year or 'Semua'}', Kuartal='{user_quarter or 'Semua'}'...")
    
    hits = search_financial_docs(
        query=user_question,
        ticker=user_bank if user_bank else None,
        year=user_year if user_year else None,
        quarter=user_quarter if user_quarter else None,
        top_k=2
    )
    
    if not hits:
        print("\n[HASIL] Tidak ditemukan dokumen yang cocok dengan filter yang ditentukan.")
    else:
        for idx, hit in enumerate(hits, 1):
            meta = hit["metadata"]
            print(f"\n--- Hasil #{idx} (Skor Hybrid: {hit['hybrid_score']} | Jarak Cosine: {hit['distance']}) ---")
            print(f"Emiten / Bank : {meta.get('ticker')} | Periode: {meta.get('period')}")
            print(f"Bagian Laporan: [{meta.get('sheet_code')}] {meta.get('sheet_title_id')}")
            print(f"Tipe Dokumen  : {meta.get('doc_type')}")
            print(f"Cuplikan Isi  :\n{hit['content'][:350]}...\n")
