#!/usr/bin/env bash
# Jalankan / hentikan service endpoint /tarik.
#
#   ./run_service.sh           # start (background) + cek health
#   ./run_service.sh fg        # start di foreground (log realtime, Ctrl+C stop)
#   ./run_service.sh logs      # ikuti log realtime (tail -f) service background
#   ./run_service.sh stop      # hentikan
#   ./run_service.sh restart   # stop lalu start
#   ./run_service.sh status    # cek status
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SVC="$ROOT/service"
PIDFILE="$SVC/server.pid"
LOGFILE="$SVC/server.log"

# port dari .env (default 8000)
PORT="$(grep -E '^PORT=' "$ROOT/.env" 2>/dev/null | cut -d= -f2 | tr -d ' ')"
PORT="${PORT:-8000}"

stop() {
  if [[ -f "$PIDFILE" ]] && kill "$(cat "$PIDFILE")" 2>/dev/null; then
    echo "service dihentikan (pid $(cat "$PIDFILE"))"
  fi
  fuser -k "${PORT}/tcp" 2>/dev/null || true
  rm -f "$PIDFILE"
  sleep 1
}

health() {
  curl -sk "https://localhost:${PORT}/health" 2>/dev/null || true
}

status() {
  if ss -tlnp 2>/dev/null | grep -q ":${PORT} "; then
    echo "JALAN di :${PORT}  ->  $(health)"
  else
    echo "MATI (port ${PORT} bebas)"
  fi
}

start_bg() {
  if ss -tlnp 2>/dev/null | grep -q ":${PORT} "; then
    echo "port ${PORT} sudah dipakai. Pakai './run_service.sh restart' kalau mau start ulang."
    exit 1
  fi
  cd "$SVC"
  setsid python3 app.py > "$LOGFILE" 2>&1 < /dev/null &
  echo $! > "$PIDFILE"
  echo "service start (pid $(cat "$PIDFILE")), log: $LOGFILE"
  # tunggu sampai health OK (maks ~10 dtk)
  for _ in $(seq 1 20); do
    if [[ -n "$(health)" ]]; then
      echo "health: $(health)"
      exit 0
    fi
    sleep 0.5
  done
  echo "service belum merespons. Cek log:" >&2
  tail -n 20 "$LOGFILE" >&2
  exit 1
}

case "${1:-start}" in
  start)   start_bg ;;
  fg)      cd "$SVC"; exec python3 app.py ;;
  logs)    [[ -f "$LOGFILE" ]] || { echo "belum ada log: $LOGFILE" >&2; exit 1; }
           exec tail -f "$LOGFILE" ;;
  stop)    stop ;;
  restart) stop; start_bg ;;
  status)  status ;;
  *) echo "pakai: $0 {start|fg|logs|stop|restart|status}"; exit 2 ;;
esac
