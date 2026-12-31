"""Code lancé sans pouvoir agir : ni réseau, ni écriture hors du dossier permis, ni lecture des données personnelles.

Sert au contrôleur, qui recompte par lui-même (ely/agent/checker.py), et au rejeu d'une tâche (ely/selfdev/replay.py).
macOS seulement (`sandbox-exec`) ; ailleurs `available()` est faux : pas de calcul par le contrôleur, pas de rejeu.
"""
from __future__ import annotations

import sys
from pathlib import Path

from .config import ROOT, settings

SANDBOX = "/usr/bin/sandbox-exec"


def available() -> bool:
    return sys.platform == "darwin" and Path(SANDBOX).exists()


def _paths(paths: list[Path]) -> str:
    out = []
    for p in paths:
        text = str(p)
        if '"' in text or "\\" in text or "\n" in text:
            raise ValueError(f"chemin refusé pour le bac à sable : {text!r}")
        out.append(f'(subpath "{text}")')
    return "".join(out)


def profile(read: list[Path], write: list[Path] = (), home: Path | None = None) -> str:
    """La dernière règle qui correspond l'emporte : le dossier personnel, les disques et les données d'Ely sont fermés,
    puis rouverts au strict besoin."""
    home = (home or Path.home()).resolve()
    python = {Path(p).resolve() for p in (sys.prefix, sys.base_prefix, sys.exec_prefix)} | {Path(sys.prefix)}
    open_read = [*(Path(p).resolve() for p in read), *(Path(p).resolve() for p in write), *sorted(python)]
    rules = ["(version 1)", "(allow default)", "(deny network*)", "(deny appleevent-send)", "(deny file-write*)",
             f"(deny file-read-data {_paths([home, Path('/Volumes'), settings.data_dir.resolve(), ROOT])})", f"(allow file-read-data {_paths(open_read)})",
             '(allow file-write* (literal "/dev/null") (literal "/dev/stdout") (literal "/dev/stderr") (literal "/dev/tty"))',
             "(deny signal)", "(allow signal (target same-sandbox))"]
    if write:
        rules.append(f"(allow file-write* {_paths([Path(p).resolve() for p in write])})")
    return "\n".join(rules)


def wrap(argv: list[str], read: list[Path], write: list[Path] = ()) -> list[str]:
    if not available():
        raise RuntimeError("bac à sable indisponible sur cette machine")
    return [SANDBOX, "-p", profile(read, write), *argv]
