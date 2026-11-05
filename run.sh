#!/usr/bin/env bash
set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

PID_FILE="$DIR/.api.pid"
LOG_FILE="$DIR/api.log"
VENV_DIR="$DIR/.venv"
VENV_PYTHON="$VENV_DIR/bin/python"

# Read host and port from .env if present and not set by environment
if [ -f "$DIR/.env" ]; then
    ENV_HOST=$(grep -E '^HOST=' "$DIR/.env" | cut -d '=' -f2- | tr -d ' "')
    ENV_PORT=$(grep -E '^PORT=' "$DIR/.env" | cut -d '=' -f2- | tr -d ' "')
    [ -z "$HOST" ] && [ -n "$ENV_HOST" ] && HOST="$ENV_HOST"
    [ -z "$PORT" ] && [ -n "$ENV_PORT" ] && PORT="$ENV_PORT"
fi
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"

ensure_venv() {
    if [ ! -f "$VENV_PYTHON" ]; then
        echo "[INFO] Virtual environment not found. Initializing .venv..."
        python3 -m venv "$VENV_DIR"
        "$VENV_PYTHON" -m pip install --upgrade pip
        "$VENV_PYTHON" -m pip install -r "$DIR/requirements.txt"
        echo "[OK] Dependencies installed in .venv."
    fi
}

check_running() {
    if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
        return 0
    fi
    if lsof -i :"$PORT" -sTCP:LISTEN 2>/dev/null | grep -q LISTEN; then
        return 0
    fi
    return 1
}

get_active_pid() {
    if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
        cat "$PID_FILE"
        return
    fi
    if lsof -i :"$PORT" -sTCP:LISTEN 2>/dev/null | grep -q LISTEN; then
        lsof -ti :"$PORT" -sTCP:LISTEN | head -n 1
        return
    fi
}

case "$1" in
    start|--daemon|-d)
        if check_running; then
            ACTIVE_PID=$(get_active_pid)
            echo "[WARN] Antigravity API is already running (PID $ACTIVE_PID) on port $PORT."
            exit 0
        fi

        ensure_venv

        echo "[INFO] Starting Antigravity API bridge in background..."
        nohup "$VENV_PYTHON" -m uvicorn app.main:app --host "$HOST" --port "$PORT" > /dev/null 2>&1 &
        echo $! > "$PID_FILE"
        sleep 1.5

        if check_running; then
            NEW_PID=$(get_active_pid)
            echo "[OK] Antigravity API started in background (PID $NEW_PID)."
            echo "     URL:     http://$HOST:$PORT"
            echo "     Swagger: http://$HOST:$PORT/docs"
            echo "     Logs:    $LOG_FILE"
            echo "     You can safely close this terminal window now."
        else
            echo "[ERROR] API failed to start. Last log entries:"
            tail -n 20 "$LOG_FILE" 2>/dev/null || true
            rm -f "$PID_FILE"
            exit 1
        fi
        ;;

    stop)
        STOPPED=0
        if [ -f "$PID_FILE" ]; then
            PID="$(cat "$PID_FILE")"
            if kill -0 "$PID" 2>/dev/null; then
                echo "[INFO] Stopping Antigravity API daemon (PID $PID)..."
                kill "$PID" 2>/dev/null || true
                STOPPED=1
            fi
            rm -f "$PID_FILE"
        fi

        if lsof -i :"$PORT" -sTCP:LISTEN 2>/dev/null | grep -q LISTEN; then
            PORT_PID=$(lsof -ti :"$PORT" -sTCP:LISTEN | head -n 1)
            echo "[INFO] Terminating listening process on port $PORT (PID $PORT_PID)..."
            kill "$PORT_PID" 2>/dev/null || true
            STOPPED=1
        fi

        sleep 1
        # Force kill if still holding port
        if lsof -i :"$PORT" -sTCP:LISTEN 2>/dev/null | grep -q LISTEN; then
            PORT_PID=$(lsof -ti :"$PORT" -sTCP:LISTEN | head -n 1)
            echo "[WARN] Port $PORT still busy; force killing PID $PORT_PID..."
            kill -9 "$PORT_PID" 2>/dev/null || true
            sleep 0.5
        fi

        if [ "$STOPPED" -eq 1 ]; then
            echo "[OK] Antigravity API stopped."
        else
            echo "[INFO] Antigravity API was not running."
        fi
        ;;

    restart)
        "$0" stop
        sleep 1
        "$0" start
        ;;

    status)
        echo "================================================================================"
        echo "                      ANTIGRAVITY API STATUS CHECK                              "
        echo "================================================================================"
        if check_running; then
            PID=$(get_active_pid)
            echo "[PROCESS] Status:   RUNNING (PID $PID)"
            echo "[PROCESS] Endpoint: http://$HOST:$PORT"
            echo "[PROCESS] Swagger:  http://$HOST:$PORT/docs"

            HEALTH_JSON=$(curl -s --max-time 2 "http://$HOST:$PORT/health" 2>/dev/null || echo "")
            if [ -n "$HEALTH_JSON" ]; then
                echo "[HEALTH]  $HEALTH_JSON"
            else
                echo "[HEALTH]  [WARN] /health endpoint not responding"
            fi

            # Check upstream rotator
            ROTATOR_STATUS=$(curl -s --max-time 2 "http://$HOST:$PORT/v1/rotator/status" 2>/dev/null || echo "")
            if [ -n "$ROTATOR_STATUS" ]; then
                echo "[ROTATOR] $ROTATOR_STATUS"
            fi
        else
            echo "[PROCESS] Status:   STOPPED (port $PORT is free)"
        fi
        echo "================================================================================"
        ;;

    logs)
        if [ -f "$LOG_FILE" ]; then
            echo "[INFO] Streaming logs from $LOG_FILE (Ctrl+C to stop)..."
            tail -n 50 -f "$LOG_FILE"
        else
            echo "[INFO] Log file does not exist yet: $LOG_FILE"
        fi
        ;;

    dev|run|foreground)
        ensure_venv
        echo "[INFO] Starting Antigravity API in foreground mode on http://$HOST:$PORT (Ctrl+C to stop)..."
        "$VENV_PYTHON" -m uvicorn app.main:app --host "$HOST" --port "$PORT" --reload
        ;;

    cleanup)
        echo "[INFO] Triggering Garbage Collection to clean API temporary sessions..."
        ensure_venv
        if curl -s -f -o /dev/null -m 2 "http://$HOST:$PORT/health"; then
            RESPONSE=$(curl -s -X POST "http://$HOST:$PORT/v1/cleanup" \
              -H "Content-Type: application/json" \
              -d '{"only_api": true}')
            echo "$RESPONSE" | python3 -m json.tool 2>/dev/null || echo "$RESPONSE"
        else
            echo "[INFO] API server is offline on http://$HOST:$PORT. Performing direct cleanup via Python..."
            "$VENV_PYTHON" -c "
import asyncio
from app.bridge import bridge

res = asyncio.run(bridge.cleanup_conversations(only_api=True))
print(f\"[OK] Deleted {res['deleted_count']} temporary API sessions.\")
for c in res['deleted_conversations']:
    print(f\"  - {c['id']}: {c['title']}\")
"
        fi
        ;;

    *)
        echo "================================================================================"
        echo "                    Antigravity API Management Script                           "
        echo "================================================================================"
        echo "Usage: $0 {start|stop|restart|status|logs|dev|cleanup}"
        echo ""
        echo "Commands:"
        echo "  start    - Start API as a background daemon (nohup, saves PID)"
        echo "  stop     - Stop background API process and free port $PORT"
        echo "  restart  - Restart the background API daemon"
        echo "  status   - Check process state, health, and rotator connectivity"
        echo "  logs     - Follow live server logs (tail -f api.log)"
        echo "  dev      - Run in foreground mode with auto-reload (for development)"
        echo "  cleanup  - Clean all temporary [API] conversations from history"
        echo "================================================================================"
        exit 1
        ;;
esac
