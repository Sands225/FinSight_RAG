import os
import sys
import glob
import shutil
import json
import secrets
from datetime import datetime
from typing import List, Optional, Union, Dict, Any

from fastapi import FastAPI, UploadFile, File, Header, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

# Pastikan modul src dapat di-import dengan benar
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.join(BASE_DIR, "src")
if SRC_DIR not in sys.path:
    sys.path.append(SRC_DIR)

from retriever import (
    get_filter_options, 
    get_chroma_collection, 
    index_document_chunks, 
    COLLECTION_NAME,
    JSON_DATA_PATH,
    EMBEDDING_MODEL_NAME,
    EMBEDDING_DIMENSION
)
from generator import answer_query, DEFAULT_MODEL_NAME
from ingest import extract_xbrl_to_json, parse_filename_meta

# --- 1. INISIALISASI FASTAPI APP ---
app = FastAPI(
    title="FinSight API Gateway",
    description=(
        "REST API Gateway untuk sistem FinSight (Financial RAG). "
        "Dirancang untuk melayani antarmuka frontend modern seperti React JS."
    ),
    version="1.0.0"
)

# --- 2. CORS MIDDLEWARE (Wajib untuk React JS) ---
# Memungkinkan request dari localhost:3000 (Create React App), localhost:5173 (Vite), dll.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- 3. PYDANTIC SCHEMAS (Request & Response) ---
class ChatRequest(BaseModel):
    question: str = Field(..., description="Pertanyaan analisis keuangan dari pengguna")
    ticker: Optional[Union[str, List[str]]] = Field(None, description="Kode emiten (misal: BBCA, BBNI), atau list ['BBCA', 'BBNI']")
    year: Optional[Union[str, List[str]]] = Field(None, description="Tahun laporan (misal: 2026, 2025), atau list")
    quarter: Optional[Union[str, List[str]]] = Field(None, description="Kuartal laporan (misal: Q1, Q2, Tahunan), atau list")
    top_k: int = Field(3, ge=1, le=10, description="Jumlah referensi dokumen konteks yang diambil")
    history: Optional[List[Dict[str, Any]]] = Field(None, description="Riwayat percakapan singkat untuk multi-turn chat")

    class Config:
        json_schema_extra = {
            "example": {
                "question": "Berapa laba bersih pada periode berjalan dibandingkan sebelumnya?",
                "ticker": "BBCA",
                "year": "2026",
                "quarter": "Q1",
                "top_k": 3
            }
        }

class SourceItem(BaseModel):
    id: str
    sheet_code: Optional[str] = None
    sheet_title: Optional[str] = None
    ticker: Optional[str] = None
    entity_name: Optional[str] = None
    year: Optional[str] = None
    quarter: Optional[str] = None
    period: Optional[str] = None
    doc_type: Optional[str] = None
    rounding: Optional[str] = None
    hybrid_score: float
    distance: float
    snippet: str

class ChatResponse(BaseModel):
    status: str = "success"
    question: str
    filter_applied: dict
    answer: str
    sources: List[SourceItem]

class FilterOptionsData(BaseModel):
    banks: List[str]
    years: List[str]
    quarters: List[str]

class FilterResponse(BaseModel):
    status: str = "success"
    data: FilterOptionsData

class DocumentItem(BaseModel):
    filename: str
    ticker: str
    year: str
    quarter: str
    size_kb: float
    modified_at: str

class DocumentListResponse(BaseModel):
    status: str = "success"
    total_files: int
    documents: List[DocumentItem]

class UploadResponse(BaseModel):
    status: str = "success"
    message: str
    data: dict

class HealthResponse(BaseModel):
    status: str = "healthy"
    version: str = "1.0.0"
    collection_name: str
    database_docs_count: int
    timestamp: str

class AdminLoginRequest(BaseModel):
    username: str = Field(..., description="Username admin")
    password: str = Field(..., description="Password admin")


# --- 3B. AUTENTIKASI ADMIN (HARDCODED + OVERRIDE .ENV) ---
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "finsight2026")
_ACTIVE_ADMIN_TOKENS: set[str] = set()

def require_admin_token(x_admin_token: Optional[str]) -> str:
    if not x_admin_token or x_admin_token not in _ACTIVE_ADMIN_TOKENS:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Akses ditolak. Silakan login sebagai Admin terlebih dahulu."
        )
    return x_admin_token


# --- 4. ENDPOINTS ---

@app.get("/", include_in_schema=False)
def root():
    """Mengarahkan root URL langsung ke dokumentasi interaktif Swagger UI."""
    return RedirectResponse(url="/docs")


@app.get("/api/health", response_model=HealthResponse, tags=["System"])
def health_check():
    """Mengecek status kesehatan server dan jumlah dokumen aktif di ChromaDB."""
    collection = get_chroma_collection(with_embeddings=False)
    doc_count = collection.count() if collection else 0
    return {
        "status": "healthy",
        "version": "1.0.0",
        "collection_name": COLLECTION_NAME,
        "database_docs_count": doc_count,
        "timestamp": datetime.utcnow().isoformat()
    }


@app.get("/api/system/storage", tags=["System"])
def get_system_storage():
    """Mengambil status metrik penyimpanan vektor ChromaDB dan kapasitas disk secara dinamis."""
    try:
        collection = get_chroma_collection(with_embeddings=False)
        doc_count = collection.count() if collection else 0
    except Exception:
        doc_count = 0
    
    # Hitung ukuran riil dari folder vectorstore dan file JSON hasil ekstraksi
    vstore_path = os.path.join(BASE_DIR, "vectorstore")
    json_path = os.path.join(BASE_DIR, JSON_DATA_PATH)
    
    size_bytes = 0
    if os.path.exists(vstore_path):
        for root, _, files in os.walk(vstore_path):
            for file in files:
                try:
                    size_bytes += os.path.getsize(os.path.join(root, file))
                except OSError:
                    pass
    if os.path.exists(json_path):
        try:
            size_bytes += os.path.getsize(json_path)
        except OSError:
            pass

    # Ambil kapasitas disk riil tempat aplikasi berjalan
    try:
        disk_usage = shutil.disk_usage(BASE_DIR)
        capacity_bytes = disk_usage.free + size_bytes
    except Exception:
        capacity_bytes = 0

    if size_bytes < 1024 * 1024:
        used_kb = round(size_bytes / 1024, 2)
        storage_used_str = f"{used_kb} KB" if size_bytes > 0 else "0 MB"
    else:
        used_mb = round(size_bytes / (1024 * 1024), 2)
        used_gb = round(size_bytes / (1024 * 1024 * 1024), 2)
        storage_used_str = f"{used_mb} MB" if used_gb < 1.0 else f"{used_gb} GB"

    if capacity_bytes > 0:
        cap_gb = round(capacity_bytes / (1024 * 1024 * 1024), 1)
        storage_capacity_str = f"{cap_gb} GB"
        raw_pct = (size_bytes / capacity_bytes) * 100
        storage_percentage = round(raw_pct, 2) if size_bytes > 0 else 0
    else:
        storage_capacity_str = "N/A"
        storage_percentage = 0

    return {
        "status": "success",
        "collection_name": COLLECTION_NAME,
        "total_chunks": doc_count,
        "storage_used": storage_used_str,
        "storage_capacity": storage_capacity_str,
        "storage_percentage": storage_percentage,
        "embedding_model": EMBEDDING_MODEL_NAME,
        "dimension": EMBEDDING_DIMENSION,
        "llm_model": DEFAULT_MODEL_NAME,
        "last_updated": datetime.now().strftime("%d %b %Y, %H:%M")
    }


@app.get("/api/filters", response_model=FilterResponse, tags=["Filters"])
def get_filters():
    """
    Mengambil opsi dinamis (Bank, Tahun, Kuartal) dari dokumen yang tersedia di database.
    Digunakan oleh React untuk mengisi elemen select/dropdown.
    """
    try:
        options = get_filter_options()
        return {
            "status": "success",
            "data": options
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Gagal mengambil opsi filter: {str(e)}"
        )


@app.post("/api/chat", response_model=ChatResponse, tags=["RAG Chat"])
def chat_query(request: ChatRequest):
    """
    Menerima pertanyaan dan filter dari frontend, lalu menghasilkan jawaban analisis keuangan 
    menggunakan Gemini Flash dengan konteks dokumen dari ChromaDB.
    """
    # Normalisasi filter dinamis (mendukung string maupun list)
    def clean_filter_input(val):
        if not val:
            return None
        if isinstance(val, list):
            cleaned = [str(v).strip() for v in val if str(v).strip() and str(v).strip().lower() not in ["semua", "all", "none", ""]]
            return cleaned if cleaned else None
        s = str(val).strip()
        return None if s.lower() in ["semua", "all", "none", ""] else s

    clean_ticker = clean_filter_input(request.ticker)
    clean_year = clean_filter_input(request.year)
    clean_quarter = clean_filter_input(request.quarter)

    try:
        answer_text, retrieved_sources = answer_query(
            query=request.question,
            ticker=clean_ticker,
            year=clean_year,
            quarter=clean_quarter,
            top_k=request.top_k,
            history=request.history
        )

        formatted_sources = []
        for src in retrieved_sources:
            meta = src.get("metadata", {})
            content = src.get("content", "")
            snippet = content[:400] + ("..." if len(content) > 400 else "")
            formatted_sources.append(SourceItem(
                id=str(src.get("id", "")),
                sheet_code=meta.get("sheet_code"),
                sheet_title=meta.get("sheet_title_id"),
                ticker=meta.get("ticker"),
                entity_name=meta.get("entity_name"),
                year=meta.get("year"),
                quarter=meta.get("quarter"),
                period=meta.get("period"),
                doc_type=meta.get("doc_type"),
                rounding=meta.get("rounding"),
                hybrid_score=float(src.get("hybrid_score", 0.0)),
                distance=float(src.get("distance", 0.0)),
                snippet=snippet
            ))

        return {
            "status": "success",
            "question": request.question,
            "filter_applied": {
                "ticker": clean_ticker or "Semua",
                "year": clean_year or "Semua",
                "quarter": clean_quarter or "Semua",
                "top_k": request.top_k
            },
            "answer": answer_text,
            "sources": formatted_sources
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Terjadi kesalahan saat memproses pertanyaan: {str(e)}"
        )


@app.get("/api/documents", response_model=DocumentListResponse, tags=["Document Management"])
def list_documents():
    """Mengambil daftar seluruh file laporan keuangan mentah (.xlsx) yang tersimpan di data/raw/."""
    raw_dir = os.path.join(BASE_DIR, "data", "raw")
    if not os.path.exists(raw_dir):
        return {"status": "success", "total_files": 0, "documents": []}

    files = glob.glob(os.path.join(raw_dir, "*.xlsx"))
    doc_items = []
    
    for f in sorted(files):
        fname = os.path.basename(f)
        year, quarter, ticker = parse_filename_meta(f)
        stat = os.stat(f)
        size_kb = round(stat.st_size / 1024, 2)
        mod_time = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")

        doc_items.append(DocumentItem(
            filename=fname,
            ticker=ticker or "UNKNOWN",
            year=year or "UNKNOWN",
            quarter=quarter or "UNKNOWN",
            size_kb=size_kb,
            modified_at=mod_time
        ))

    return {
        "status": "success",
        "total_files": len(doc_items),
        "documents": doc_items
    }


@app.post("/api/admin/login", tags=["Admin Auth"])
def admin_login(request: AdminLoginRequest):
    """Memverifikasi kredensial Admin dan menerbitkan token sesi sementara."""
    valid_user = secrets.compare_digest(request.username.strip(), ADMIN_USERNAME)
    valid_pass = secrets.compare_digest(request.password, ADMIN_PASSWORD)
    if not (valid_user and valid_pass):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Username atau password admin tidak valid."
        )
    token = secrets.token_hex(24)
    _ACTIVE_ADMIN_TOKENS.add(token)
    return {
        "status": "success",
        "token": token,
        "username": ADMIN_USERNAME
    }


@app.post("/api/admin/logout", tags=["Admin Auth"])
def admin_logout(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """Mencabut token sesi Admin aktif."""
    if x_admin_token:
        _ACTIVE_ADMIN_TOKENS.discard(x_admin_token)
    return {"status": "success", "message": "Sesi admin berakhir."}


@app.post("/api/documents/upload", response_model=UploadResponse, tags=["Document Management"])
def upload_document(
    file: UploadFile = File(..., description="File laporan keuangan (.xlsx)"),
    x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")
):
    """
    Mengunggah file laporan keuangan Excel baru (khusus Admin terautentikasi). 
    Sistem akan otomatis mengekstrak tabel & narasi, lalu langsung mengindeksnya ke ChromaDB.
    """
    require_admin_token(x_admin_token)
    # 1. Validasi ekstensi file
    if not file.filename.lower().endswith((".xlsx", ".xls", ".csv")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Format file tidak valid. Hanya berkas Excel (.xlsx / .xls) dan CSV yang didukung."
        )

    raw_dir = os.path.join(BASE_DIR, "data", "raw")
    os.makedirs(raw_dir, exist_ok=True)
    destination_path = os.path.join(raw_dir, file.filename)

    # 2. Simpan file ke data/raw/
    try:
        with open(destination_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Gagal menyimpan file: {str(e)}"
        )
    finally:
        file.file.close()

    # 3. Validasi ukuran file (hindari file kosong / corrupt)
    file_size = os.path.getsize(destination_path)
    if file_size < 1000:
        if os.path.exists(destination_path):
            os.remove(destination_path)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File terlalu kecil ({file_size} bytes) atau korup. Pastikan file Excel berisi data valid."
        )

    # 4. Ekstraksi dokumen menggunakan parser ingest.py
    try:
        new_chunks = extract_xbrl_to_json(destination_path)
        if not new_chunks:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Tidak ada lembar laporan atau pos akun yang berhasil diekstrak dari file Excel ini."
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Gagal mengekstrak struktur file Excel: {str(e)}"
        )

    # 5. Indeks langsung ke database vektor ChromaDB
    try:
        indexed_count = index_document_chunks(new_chunks)
        collection = get_chroma_collection(with_embeddings=False)
        total_db_count = collection.count() if collection else 0
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Gagal mengindeks chunk ke ChromaDB: {str(e)}"
        )

    # 6. Sinkronisasi data ke financial_rag_data.json
    try:
        if os.path.exists(JSON_DATA_PATH):
            with open(JSON_DATA_PATH, "r", encoding="utf-8") as f:
                existing_data = json.load(f)
            # Hindari duplikasi ID
            existing_ids = {item["id"] for item in existing_data}
            for chunk in new_chunks:
                if chunk["id"] not in existing_ids:
                    existing_data.append(chunk)
            with open(JSON_DATA_PATH, "w", encoding="utf-8") as f:
                json.dump(existing_data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[WARNING]: Gagal sinkronisasi ke file JSON: {e}")

    # Ambil metadata ringkasan dari chunk pertama
    meta_sample = new_chunks[0]["metadata"]
    return {
        "status": "success",
        "message": f"File '{file.filename}' berhasil diunggah dan diindeks ke ChromaDB.",
        "data": {
            "filename": file.filename,
            "ticker": meta_sample.get("ticker"),
            "entity_name": meta_sample.get("entity_name"),
            "year": meta_sample.get("year"),
            "quarter": meta_sample.get("quarter"),
            "period": meta_sample.get("period"),
            "chunks_indexed": indexed_count,
            "total_database_docs": total_db_count
        }
    }


if __name__ == "__main__":
    import uvicorn
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    print("\n" + "=" * 60)
    print("        MENJALANKAN FINSIGHT API GATEWAY (FASTAPI)")
    print("=" * 60)
    print(f" • Dokumentasi Interaktif (Swagger UI): http://localhost:{port}/docs")
    print(f" • Health Check Endpoint              : http://localhost:{port}/api/health")
    print(f" • Filters Endpoint                   : http://localhost:{port}/api/filters")
    print("=" * 60 + "\n")
    uvicorn.run("api:app", host=host, port=port, reload=True)

