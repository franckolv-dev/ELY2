"""Lanceur de Qwen 4 : llama-server resté en erreur après une panne de mémoire est relancé, un arrêt normal ne l'est pas."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "qwen4.sh"


def run(tmp_path, body: str) -> tuple[int, int]:
    server = tmp_path / "llama-server"
    server.write_text(f'#!/bin/bash\necho x >> "{tmp_path}/starts"\nn=$(wc -l < "{tmp_path}/starts")\n{body}\n')
    server.chmod(0o755)
    r = subprocess.run(["bash", str(SCRIPT)], env={**os.environ, "LLAMA_SERVER": str(server), "QWEN4_RESTART_DELAY": "0"},
                       capture_output=True, timeout=20)
    return r.returncode, len((tmp_path / "starts").read_text().splitlines())


def test_a_server_stuck_in_error_is_restarted(tmp_path):
    stuck = 'if [ "$n" -eq 1 ]; then echo "ggml_metal: backend is in error state from a previous failure" >&2; exec sleep 15; fi\nexit 0'
    assert run(tmp_path, stuck) == (0, 2)


def test_a_server_that_cannot_start_is_not_restarted_in_a_loop(tmp_path):
    assert run(tmp_path, "echo modele introuvable >&2\nexit 3") == (3, 1)
