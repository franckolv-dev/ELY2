"""Modification du propre code d'Ely, en sécurité.

1. Ely travaille dans une copie git isolée (worktree, branche ely-self).
2. La suite de tests doit passer dans cette copie.
3. Les changements sont validés (commit) et proposés : branche GitHub et PR. Rien n'est activé.
4. L'administrateur relit, puis valide avec son mot de passe (Réglages, Auto-amélioration) : `apply` fusionne
   exactement le commit proposé dans la version active locale.
5. Ely redémarre quand plus personne n'a de tâche en cours ; le lanceur vérifie la santé de la nouvelle
   version et revient automatiquement à la précédente en cas de problème.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from ..config import ROOT, settings
from ..db import db, now

WORKTREE = settings.data_dir / "selfdev" / "worktree"
BRANCH = "ely-self"
RESTART_CODE = 42
RESTART_DELAY = 4  # secondes laissées à la réponse en cours avant de redémarrer
RESTART_WAIT = 15 * 60  # au plus : les tâches en cours des autres conversations se terminent avant le redémarrage
PROTECTED = {".git", ".env", "data", ".venv"}


async def git(*args: str, cwd: Path | None = None, timeout: int = 120) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec("git", *args, cwd=str(cwd or ROOT), stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    return proc.returncode, out.decode(errors="replace").strip()


async def is_repo() -> bool:
    code, _ = await git("rev-parse", "--is-inside-work-tree")
    return code == 0


async def head() -> str:
    return (await git("rev-parse", "HEAD"))[1]


async def prepare() -> str:
    """Prépare (ou remet à zéro) la copie de travail sur la version active."""
    if not await is_repo():
        raise RuntimeError(f"{ROOT} n'est pas un dépôt git : l'auto-modification du code est impossible "
                           "(les plugins, compétences et leçons restent disponibles).")
    sha = await head()
    if not (WORKTREE / ".git").exists():
        WORKTREE.parent.mkdir(parents=True, exist_ok=True)
        await git("worktree", "prune")
        code, out = await git("worktree", "add", "-f", "-B", BRANCH, str(WORKTREE), sha)
        if code:
            raise RuntimeError(f"création du worktree impossible : {out}")
    else:
        await git("checkout", "-f", "-B", BRANCH, sha, cwd=WORKTREE)
        await git("reset", "--hard", sha, cwd=WORKTREE)
        await git("clean", "-fd", cwd=WORKTREE)
    return sha


async def ensure_session() -> None:
    """Crée la copie si besoin, sans écraser un travail en cours.

    Si la copie contient des commits absents de la version active (retour arrière effectué par le
    lanceur, fusion refusée), elle est remise à niveau : on ne redéploie jamais une version rejetée.
    Une copie en retard sur la version active (améliorations fusionnées puis mises à jour) et sans travail en cours
    est aussi remise à niveau : deux sessions de suite ont vu leur déploiement refusé pour « tests disparus »."""
    if not (WORKTREE / ".git").exists():
        await prepare()
        return
    active = await head()
    code, out = await git("rev-list", "--count", f"{active}..{BRANCH}")
    if code or out.strip() != "0":
        await prepare()
        return
    code, behind = await git("rev-list", "--count", f"{BRANCH}..{active}")
    if (code or behind.strip() != "0") and not (await git("status", "--porcelain", cwd=WORKTREE))[1]:
        await prepare()


def resolve(path: str) -> Path:
    p = (WORKTREE / path).resolve()
    if not p.is_relative_to(WORKTREE.resolve()):
        raise ValueError("chemin hors du code d'Ely")
    rel = p.relative_to(WORKTREE.resolve())
    if rel.parts and rel.parts[0] in PROTECTED:
        raise ValueError(f"chemin protégé : {rel.parts[0]}")
    return p


async def diff() -> str:
    await git("add", "-A", cwd=WORKTREE)
    return (await git("diff", "--cached", "--stat", cwd=WORKTREE))[1] + "\n\n" + (await git("diff", "--cached", cwd=WORKTREE))[1][:30000]


def _test_env(data: str, code: Path) -> dict:
    """Environnement des tests d'une modification : le code testé est écrit par un modèle, il ne reçoit ni les clés
    d'Ely ni ses jetons (modèles, GitHub, Telegram, Google…) ; les tests n'appellent jamais de vrais services."""
    from ..tools.files import KEEP, SECRET_NAME

    env = {k: v for k, v in os.environ.items() if not SECRET_NAME.search(k) or k in KEEP}
    # Pas de .pyc : une retouche de même taille dans la même seconde serait testée sur l'ancien bytecode
    return {**env, "ELY_DATA_DIR": data, "PYTHONPATH": str(code), "PYTHONDONTWRITEBYTECODE": "1"}


async def collect(code: Path) -> set[str]:
    """Identifiants des tests d'une version du code (vide si la collecte échoue)."""
    tmp = tempfile.mkdtemp(prefix="ely-collect-")
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
                                                cwd=str(code), env=_test_env(tmp, code), stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 300)
    except asyncio.TimeoutError:
        proc.kill()
        return set()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {line.strip() for line in out.decode(errors="replace").splitlines() if "::" in line and " " not in line.strip()}


async def removed_tests() -> list[str]:
    """Tests de la version active absents de la copie de travail : un test ne se supprime pas pour faire passer un
    changement (la règle ne dépend pas de la bonne volonté du modèle)."""
    active = await collect(ROOT)
    return sorted(active - await collect(WORKTREE)) if active else []


async def run_tests(pattern: str = "", timeout: int = 900) -> tuple[bool, str]:
    tmp = tempfile.mkdtemp(prefix="ely-test-")
    env = _test_env(tmp, WORKTREE)
    args = [sys.executable, "-m", "pytest", "-q", "-x", "--no-header", "-p", "no:cacheprovider"]
    if pattern:
        args += ["-k", pattern]
    proc = await asyncio.create_subprocess_exec(*args, cwd=str(WORKTREE), env=env, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return False, f"tests interrompus après {timeout} s"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    text = out.decode(errors="replace")
    return proc.returncode == 0, text[-6000:]


async def snapshot() -> str:
    """Empreinte du contenu exact de la copie de travail (fichiers suivis et nouveaux), indexé pour le commit."""
    await git("add", "-A", cwd=WORKTREE)
    return (await git("write-tree", cwd=WORKTREE))[1]


async def deploy(summary: str, restart: bool = True) -> dict:
    """Tests, commit et PR : une proposition, sans activation locale (voir `apply`).
    restart est gardé pour les appelants ; plus rien ne redémarre après un déploiement."""
    tested = await snapshot()
    ok, out = await run_tests()
    if not ok:
        return {"ok": False, "message": "Les tests échouent, déploiement refusé :\n" + out[-3000:]}
    gone = await removed_tests()
    if gone:
        return {"ok": False, "message": "Déploiement refusé : des tests de la version active ont disparu (supprimés ou "
                "renommés). Rétablissez-les ; pour changer un comportement, adaptez le test sans le retirer :\n"
                + "\n".join(f"- {t}" for t in gone[:20])}
    if await snapshot() != tested:  # seul le code testé est commité
        return {"ok": False, "message": "Déploiement refusé : la copie de travail a changé pendant les tests. "
                "Relancez le déploiement pour tester la version actuelle."}
    code, st = await git("diff", "--cached", "--quiet", cwd=WORKTREE)
    if code == 0:
        return {"ok": False, "message": "Aucune modification à déployer."}
    patch = (await git("diff", "--cached", cwd=WORKTREE))[1][:50000]
    from . import github

    try:
        name, email = await github.author()
    except RuntimeError as exc:
        return {"ok": False, "message": f"{exc} Aucun commit créé, rien n'est activé."}
    code, out = await git("-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "-m", f"ely-self: {summary}", cwd=WORKTREE)
    if code:
        return {"ok": False, "message": f"commit impossible : {out}"}
    new_sha = (await git("rev-parse", "HEAD", cwd=WORKTREE))[1]
    from .github import publish_improvement

    try:
        pr_url = await publish_improvement(summary, new_sha)
    except Exception as exc:
        return {"ok": False, "sha": new_sha,
                "message": f"Commit {new_sha} créé, mais publication GitHub non confirmée : {exc}. "
                           "Aucune activation locale. Vérifier la branche ely-improvement/" + new_sha + "."}
    # Aucune activation locale : la version active ne change qu'après validation de l'administrateur (`apply`).
    # Une modification que personne n'a relue ne tourne jamais.
    db.insert("improvements", kind="code", title=summary[:200], detail=f"PR : {pr_url}",
              diff=patch, commit_sha=new_sha, status="published", created_at=now())
    return {"ok": True, "sha": new_sha, "pr_url": pr_url, "activated": False, "restart": False,
            "message": f"Proposition publiée : {pr_url}. Rien n'est activé sur le Mac : l'administrateur relit, puis "
                       "l'applique dans Réglages, Auto-amélioration (mot de passe demandé). Ne pas fusionner la PR."}


async def apply(iid: int) -> dict:
    """Active une proposition de code validée par l'administrateur : exactement le commit testé et relu, jamais la
    copie de travail telle qu'elle est devenue depuis. Sauvegarde de la base, fusion locale sans commit de fusion,
    puis redémarrage au calme ; le lanceur vérifie la santé et revient en arrière si besoin."""
    imp = db.one("SELECT * FROM improvements WHERE id = ?", (iid,))
    sha = imp["commit_sha"]
    prev = await head()
    if (await git("cat-file", "-e", f"{sha}^{{commit}}"))[0]:
        return {"ok": False, "message": f"Commit {sha[:10]} introuvable sur le Mac : rien n'est appliqué, la proposition est à refaire."}
    if (await git("merge-base", "--is-ancestor", prev, sha))[0]:
        return {"ok": False, "message": "Cette proposition ne part plus de la version active (une autre amélioration ou une "
                "mise à jour est passée depuis) : rien n'est appliqué. Relancer une session pour la refaire."}
    code, changed = await git("diff", "--name-only", prev, sha)
    if code:
        return {"ok": False, "message": "Fichiers modifiés invérifiables : rien n'est appliqué.\n" + changed}
    # Le superviseur bash conserve ses anciennes fonctions en mémoire : un redémarrage de Python seul ne charge pas
    # un lanceur corrigé.
    if "ely.sh" in changed.splitlines():
        return {"ok": False, "message": "Cette proposition modifie le lanceur ely.sh : rien n'est appliqué ici. Fusionner la PR "
                "sur GitHub, puis lancer ./ely.sh update et relancer le service complet (pas seulement Python)."}
    try:  # le code peut revenir en arrière, pas les données : une copie de la base d'avant l'activation
        from ..backup import backup

        saved = await asyncio.to_thread(backup, "avant-mise-a-jour")
    except Exception as exc:
        return {"ok": False, "message": f"Sauvegarde de la base impossible ({exc}) : rien n'est appliqué."}
    code, out = await git("merge", "--ff-only", sha)
    if code:
        return {"ok": False, "message": f"Fusion locale impossible (modifications locales ?) : {out}. Rien n'est appliqué."}
    db.update("improvements", "id = ?", (iid,), status="deployed",
              detail=f"{imp['detail']} · appliquée : {prev[:10]} → {sha[:10]} · base sauvegardée avant : {saved.name}")
    (settings.data_dir / "selfdev").mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "selfdev" / "last_deploy.json").write_text(
        json.dumps({"prev": prev, "new": sha, "summary": imp["title"], "at": now()}))
    if os.environ.get("ELY_SUPERVISED") != "1":
        return {"ok": True, "message": "Appliquée. Redémarre Ely pour l'activer."}
    restart_soon()
    return {"ok": True, "message": "Appliquée. Ely redémarre dès que plus personne n'a de tâche en cours, puis vérifie "
                                   "sa santé (retour automatique à la version précédente en cas d'échec)."}


_waiting: set[asyncio.Task] = set()


def restart_soon(delay: float | None = None) -> None:
    """Redémarrage pour activer une nouvelle version, quand les tâches des autres conversations sont finies."""
    def start() -> None:
        task = asyncio.ensure_future(restart_when_idle())
        _waiting.add(task)
        task.add_done_callback(_waiting.discard)

    asyncio.get_running_loop().call_later(RESTART_DELAY if delay is None else delay, start)


async def restart_when_idle() -> None:
    """Attend (au plus RESTART_WAIT) que personne n'ait de tâche en plein travail hors auto-amélioration : une routine
    ou la demande d'un membre de la famille n'est pas coupée par la mise à jour d'Ely."""
    from ..agent.runner import runner

    end = time.monotonic() + RESTART_WAIT
    while runner.working(except_channel="selfdev") and time.monotonic() < end:
        await asyncio.sleep(2)
    request_restart()


def request_restart() -> None:
    """Demande au lanceur de redémarrer Ely (les tâches en cours seront reprises)."""
    import signal

    (settings.data_dir / "selfdev").mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "selfdev" / "restart_requested").write_text(str(now()))
    os.kill(os.getpid(), signal.SIGTERM)


def check_rollback() -> None:
    """Au démarrage : consigne un éventuel retour arrière effectué par le lanceur."""
    p = settings.data_dir / "selfdev" / "rollback.json"
    if p.exists():
        try:
            from ..backup import latest

            info = json.loads(p.read_text())
            # le code est revenu en arrière, pas la base : la copie d'avant la mise à jour permet de la restaurer au besoin
            if saved := latest("avant-mise-a-jour"):
                info["sauvegarde"] = str(saved)
            db.insert("improvements", kind="code", title=f"Retour arrière automatique : {info.get('reason', 'démarrage en échec')}",
                      detail=json.dumps(info, ensure_ascii=False)[:2000], commit_sha=info.get("bad", ""), status="rolled_back",
                      created_at=now())
        finally:
            p.unlink(missing_ok=True)
