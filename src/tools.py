"""
FinSight Agentic Financial Calculator Tools (Phase 3)
-----------------------------------------------------
Fungsi perhitungan keuangan deterministik berbasis Python untuk Gemini
Function Calling (Agentic Tool-Use), dilengkapi Smart Gating agar tool
hanya dikirim ke LLM ketika pertanyaan benar-benar membutuhkan kalkulasi.
"""

import re


CALCULATION_KEYWORDS = (
    "pertumbuhan", "tumbuh", "naik", "turun", "peningkatan", "penurunan",
    "persen", "%", "selisih", "bandingkan", "perbandingan", "dibanding",
    "rasio", "roe", "roa", "nim", "ldr", "car", "bopo", "casa", "npl",
    "margin", "marjin", "hitung", "kalkulasi", "konversi", "yoy", "qoq",
    "proporsi", "pangsa", "rata-rata",
)


def needs_financial_calculator(query: str) -> bool:
    """
    Smart Gating hemat token: mengembalikan True hanya jika pertanyaan
    mengandung indikasi perhitungan, perbandingan, atau rasio keuangan.
    """
    q_lower = str(query or "").lower()
    for kw in CALCULATION_KEYWORDS:
        if kw == "%":
            if "%" in q_lower:
                return True
        elif re.search(rf"\b{re.escape(kw)}\b", q_lower):
            return True
    return False


def calculate_growth(current_val: float, prior_val: float) -> dict:
    """
    Menghitung selisih nominal dan persentase pertumbuhan (YoY / QoQ)
    antara nilai periode berjalan (current_val) dan periode sebelumnya (prior_val).
    """
    diff = float(current_val) - float(prior_val)
    if float(prior_val) == 0.0:
        pct_change = None
    else:
        pct_change = round((diff / abs(float(prior_val))) * 100.0, 2)

    if diff > 0:
        direction = "naik"
    elif diff < 0:
        direction = "turun"
    else:
        direction = "tetap"

    return {
        "current_val": float(current_val),
        "prior_val": float(prior_val),
        "diff": round(diff, 4),
        "pct_change": pct_change,
        "direction": direction,
    }


def calculate_ratio(numerator: float, denominator: float, as_percent: bool = True) -> dict:
    """
    Menghitung rasio keuangan (misal ROA, ROE, LDR, NIM, BOPO, margin laba)
    secara deterministik dengan penjagaan pembagian nol.
    """
    denom = float(denominator)
    if denom == 0.0:
        return {
            "numerator": float(numerator),
            "denominator": denom,
            "value": None,
            "unit": "%" if as_percent else "x",
            "error": "Pembagi (denominator) bernilai 0.",
        }

    raw_ratio = float(numerator) / denom
    value = round(raw_ratio * 100.0, 2) if as_percent else round(raw_ratio, 4)
    return {
        "numerator": float(numerator),
        "denominator": denom,
        "value": value,
        "unit": "%" if as_percent else "x",
    }


def convert_unit(value: float, from_unit: str, to_unit: str) -> dict:
    """
    Mengonversi satuan angka laporan keuangan (penuh, ribuan, jutaan, miliaran, triliunan).
    """
    unit_scale = {
        "penuh": 1.0,
        "rupiah": 1.0,
        "full": 1.0,
        "ribu": 1e3,
        "ribuan": 1e3,
        "thousand": 1e3,
        "juta": 1e6,
        "jutaan": 1e6,
        "million": 1e6,
        "miliar": 1e9,
        "miliaran": 1e9,
        "billion": 1e9,
        "triliun": 1e12,
        "triliunan": 1e12,
        "trillion": 1e12,
    }
    f_key = str(from_unit).strip().lower()
    t_key = str(to_unit).strip().lower()
    if f_key not in unit_scale or t_key not in unit_scale:
        return {
            "original_value": float(value),
            "converted_value": None,
            "error": f"Satuan tidak dikenali ({from_unit} -> {to_unit}).",
        }

    converted = float(value) * (unit_scale[f_key] / unit_scale[t_key])
    return {
        "original_value": float(value),
        "from_unit": from_unit,
        "to_unit": to_unit,
        "converted_value": round(converted, 4),
    }


FINANCIAL_TOOLS = [calculate_growth, calculate_ratio, convert_unit]
