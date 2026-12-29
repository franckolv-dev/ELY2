#!/bin/bash
# Lance Qwen4-35B-A3B avec llama.cpp (brew install llama.cpp) pour Ely : LLAMACPP_BASE_URL=http://127.0.0.1:8091/v1
# La table n-gram (11,5 Go) reste sur le SSD ; il faut environ 21 Go de mémoire libre, donc aucun autre gros modèle
# chargé dans LM Studio. Après 30 minutes sans demande, le modèle libère la mémoire et se recharge à la suivante.
set -uo pipefail
MODEL="${QWEN4_MODEL:-$HOME/llm-models/Qwen4-35B-A3B-UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf}"
SERVER="${LLAMA_SERVER:-llama-server}"
LOG="$(mktemp -d)/log"
mkfifo "$LOG"
trap 'rm -rf "$(dirname "$LOG")"' EXIT
trap 'kill "${pid:-}" 2>/dev/null; exit 0' INT TERM
while true; do
  "$SERVER" -m "$MODEL" --alias qwen4-35b-a3b --host 127.0.0.1 --port "${QWEN4_PORT:-8091}" \
    -c 65536 -np 1 -ngl 99 --load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU --jinja \
    --temp 1.0 --top-p 0.95 --top-k 20 --min-p 0 --sleep-idle-seconds 1800 > "$LOG" 2>&1 &
  pid=$!
  broken=""
  while IFS= read -r line; do
    printf '%s\n' "$line"
    # Mémoire graphique épuisée (autre modèle chargé à côté) : llama-server reste ensuite en erreur à chaque demande
    if [[ -z "$broken" && "$line" == *"backend is in error state"* ]]; then
      broken=1
      kill "$pid"
    fi
  done < "$LOG"
  wait "$pid"; code=$?
  [[ -n "$broken" ]] || exit "$code"
  echo "qwen4.sh : moteur en erreur, relance dans 10 s"
  sleep "${QWEN4_RESTART_DELAY:-10}" & wait $!
done
