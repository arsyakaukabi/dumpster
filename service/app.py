#!/usr/bin/env python3
"""
Endpoint query MariaDB — POST /tarik

Contoh:
    curl -k 'https://localhost:8000/tarik' \
      --data-raw '{"kunci":"direct","sql":"select * from latest"}'
    -> [{"PERSON":133,"TAHUN":2026}]

Body:
    kunci : mode eksekusi.
            "direct" -> jalankan field `sql` apa adanya.
            (mode lain mis. "named" disiapkan untuk ekstensi nanti)
    sql   : query SQL (untuk mode "direct").

Konfigurasi lewat environment variable (semua opsional, ada default):
    DB_HOST  DB_PORT  DB_USER  DB_PASS  DB_NAME

Driver: PyMySQL. Web: FastAPI + Uvicorn (pydantic v1).
"""

import os
import json
import sys
import time
import datetime
import decimal

import anyio
import pymysql
import pymysql.cursors
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse


def _read_body_sync(request: Request) -> str:
    """Body sebagai str di route SINKRON. Middleware (_CachedRequest) sudah
    membaca body lebih dulu, jadi await di sini aman dijalankan via anyio."""
    return anyio.from_thread.run(request.body).decode("utf-8", "replace")


def load_dotenv():
    """Loader .env minimal (stdlib). Cari di cwd, dir script, lalu parent-nya.
    Tidak menimpa env yang sudah diset."""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(os.getcwd(), ".env"),
                 os.path.join(here, ".env"),
                 os.path.join(os.path.dirname(here), ".env")):
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        return path
    return None


load_dotenv()

# ---------------------------------------------------------------------------
# Konfigurasi DB
# ---------------------------------------------------------------------------
DB_CONF = dict(
    host=os.environ.get("DB_HOST", "127.0.0.1"),
    port=int(os.environ.get("DB_PORT", "3306")),
    user=os.environ.get("DB_USER", "admin"),
    password=os.environ.get("DB_PASS", "admin"),
    database=os.environ.get("DB_NAME", "seed_random_db"),
    charset="utf8mb4",
    cursorclass=pymysql.cursors.DictCursor,
    autocommit=True,
)

# mode yang didukung field `kunci`
SUPPORTED_MODES = {"direct"}

app = FastAPI(title="Query Endpoint", version="1.0.0")


# ---------------------------------------------------------------------------
# Observability — untuk MEMVALIDASI layer anonimitas klien.
# "Apa yang server lihat" per request: IP sumber ASLI, negara, User-Agent,
# header bocoran, status, durasi, jeda antar request, dan ringkasan SQL.
# Log per-request AKTIF secara default (matikan: TARIK_REQLOG=0).
# Dump penuh header+body (seperti /inspect): TARIK_REQLOG_FULL=1.
# ---------------------------------------------------------------------------
def _env_on(name, default=False):
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in (
        "1", "true", "yes", "on")


REQLOG = _env_on("TARIK_REQLOG", True)
REQLOG_FULL = _env_on("TARIK_REQLOG_FULL", False)
_last = {"t": None}


def client_ip(request: Request) -> str:
    """IP klien SEBENARNYA. Di belakang tunnel/proxy (Cloudflare),
    request.client.host bisa jadi 127.0.0.1; IP asli ada di header CF/XFF."""
    cf = request.headers.get("cf-connecting-ip")
    if cf:
        return cf
    xff = request.headers.get("x-forwarded-for", "")
    if xff.strip():
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "?"


def _body_brief(body: str) -> str:
    """Cuplikan body untuk log 1-baris; tampilkan field `sql` untuk /tarik."""
    if not body:
        return ""
    try:
        obj = json.loads(body)
        if isinstance(obj, dict) and obj.get("sql"):
            sql = " ".join(str(obj["sql"]).split())
            return f' sql="{sql[:80]}{"…" if len(sql) > 80 else ""}"'
    except (ValueError, TypeError):
        pass
    return f" body={len(body)}B"


@app.middleware("http")
async def log_requests(request: Request, call_next):
    if not REQLOG:
        return await call_next(request)

    now = time.monotonic()
    gap = "" if _last["t"] is None else f" gap={now - _last['t']:.3f}s"
    _last["t"] = now

    # Body aman dibaca di sini: BaseHTTPMiddleware (_CachedRequest) memutar
    # ulang body ke route lewat wrapped_receive, jadi /tarik tetap menerimanya.
    body = (await request.body()).decode("utf-8", "replace")

    t0 = time.monotonic()
    response = await call_next(request)
    dur_ms = (time.monotonic() - t0) * 1000

    ip = client_ip(request)
    country = request.headers.get("cf-ipcountry")
    ua = request.headers.get("user-agent", "-")
    # header yang dibocorkan proxy HTTP (SOCKS/Tor murni tak menambah ini)
    xff = request.headers.get("x-forwarded-for")
    via = request.headers.get("via")
    leak = (f" xff={xff}" if xff else "") + (f" via={via}" if via else "")
    geo = f" [{country}]" if country else ""

    sys.stderr.write(
        f"[REQ] {datetime.datetime.now():%H:%M:%S.%f} "
        f"{request.method} {request.url.path} -> "
        f"{response.status_code} {dur_ms:.0f}ms  "
        f"ip={ip}{geo}{gap} "
        f'ua="{ua[:60]}"'
        f"{_body_brief(body)}{leak}\n")
    if REQLOG_FULL:
        sys.stderr.write(
            "       headers: " + json.dumps(dict(request.headers)) + "\n")
        if body:
            sys.stderr.write("       body   : " + body[:500] + "\n")
    sys.stderr.flush()
    return response


@app.api_route("/inspect", methods=["GET", "POST"])
def inspect(request: Request):
    """Echo PERSIS apa yang server terima dari klien (IP + semua header)."""
    body = _read_body_sync(request)
    return {
        "client_ip": client_ip(request),
        "peer_ip": request.client.host if request.client else None,
        "method": request.method,
        "headers": dict(request.headers),
        "body": body,
        "server_time": datetime.datetime.now().isoformat(),
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def jsonify_value(v):
    """Ubah tipe non-JSON dari DB jadi tipe yang aman di-serialize."""
    if isinstance(v, decimal.Decimal):
        # tetap presisi numerik; int kalau bulat
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat()
    if isinstance(v, datetime.timedelta):
        return str(v)
    if isinstance(v, (bytes, bytearray)):
        return "0x" + v.hex()
    return v


def jsonify_rows(rows):
    return [{k: jsonify_value(val) for k, val in row.items()} for row in rows]


def run_query(sql: str):
    """Jalankan satu query. SELECT -> list baris; non-SELECT -> info affected."""
    conn = pymysql.connect(**DB_CONF)
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            if cur.description is None:
                # bukan result-set (INSERT/UPDATE/DDL/dsb)
                return {"affected_rows": cur.rowcount,
                        "last_insert_id": cur.lastrowid}
            return jsonify_rows(cur.fetchall())
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.post("/tarik")
def tarik(request: Request):
    # Baca body mentah & parse JSON sendiri, supaya tidak bergantung pada
    # header Content-Type (curl --data-raw mengirim form-urlencoded).
    raw = _read_body_sync(request).encode("utf-8")
    try:
        body = json.loads(raw or b"{}")
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"body bukan JSON valid: {e}")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body harus berupa objek JSON")

    kunci = body.get("kunci")
    sql = body.get("sql")

    if kunci not in SUPPORTED_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"kunci '{kunci}' tidak dikenal. "
                   f"didukung: {sorted(SUPPORTED_MODES)}",
        )

    if not isinstance(sql, str) or not sql.strip():
        raise HTTPException(status_code=400, detail="field 'sql' kosong/invalid")

    try:
        result = run_query(sql)
    except pymysql.MySQLError as e:
        code = e.args[0] if e.args else 0
        msg = e.args[1] if len(e.args) > 1 else str(e)
        # error SQL dari client -> 400, dengan kode error MariaDB
        raise HTTPException(status_code=400,
                            detail={"db_error_code": code, "message": msg})

    return JSONResponse(content=result)


@app.get("/health")
def health():
    try:
        conn = pymysql.connect(**DB_CONF)
        conn.close()
        return {"status": "ok", "db": DB_CONF["database"]}
    except pymysql.MySQLError as e:
        raise HTTPException(status_code=503, detail=str(e))


if __name__ == "__main__":
    import uvicorn

    cert = os.environ.get("SSL_CERT", "cert.pem")
    key = os.environ.get("SSL_KEY", "key.pem")
    ssl_args = {}
    if os.path.exists(cert) and os.path.exists(key):
        ssl_args = {"ssl_certfile": cert, "ssl_keyfile": key}

    uvicorn.run(
        app,
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
        # log [REQ] kita sudah lebih informatif -> matikan access-log uvicorn
        # yang redundan (hanya menampilkan IP peer 127.0.0.1 di balik tunnel).
        access_log=not REQLOG,
        **ssl_args,
    )
