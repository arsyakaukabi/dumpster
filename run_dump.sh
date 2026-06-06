#!/usr/bin/env bash
# Jalankan blind dump (baca via endpoint /tarik, tulis ke MariaDB tujuan).
#
#   ./run_dump.sh                  # dump DB_NAME (.env) -> DEST_DB_NAME (.env)
#   ./run_dump.sh --list           # intip saja, tanpa nulis
#   ./run_dump.sh --db lain --dest-db tujuan_lain   # override
#   ./run_dump.sh --fresh           # mulai bersih (DROP dest) — bukan resume
#   ./run_dump.sh                   # default = resume bila dest sudah ada sebagian
#
# Argumen apa pun diteruskan ke blind_dump_http.py. Kalau tak ada --db/--list,
# otomatis pakai --db dari DB_NAME (.env).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DUMP="$ROOT/dumpster"

# default source db dari .env
DB_NAME="$(grep -E '^DB_NAME=' "$ROOT/.env" 2>/dev/null | cut -d= -f2 | tr -d ' ')"
DB_NAME="${DB_NAME:-seed_random_db}"

# cek service hidup (port dari .env)
PORT="$(grep -E '^PORT=' "$ROOT/.env" 2>/dev/null | cut -d= -f2 | tr -d ' ')"
PORT="${PORT:-8000}"
if ! ss -tlnp 2>/dev/null | grep -q ":${PORT} "; then
  echo "Service di :${PORT} tidak jalan. Start dulu: ./run_service.sh" >&2
  exit 1
fi

# kalau user tidak menyebut --db dan bukan --list, tambahkan --db default
args=("$@")
if [[ ! " $* " == *" --db "* && ! " $* " == *" --list "* ]]; then
  args=(--db "$DB_NAME" "$@")
fi

cd "$DUMP"
exec python3 blind_dump_http.py "${args[@]}"
