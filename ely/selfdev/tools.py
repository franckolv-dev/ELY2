"""Outils d'auto-amélioration.

`self_improve` (administrateur) lance une session d'amélioration. Dans cette session,
Ely dispose d'outils pour mesurer ses performances, lire et modifier son propre code,
proposer des plugins, ajuster ses leçons et tester. Code et plugins sont des propositions :
l'administrateur les applique avec son mot de passe (`pipeline.apply`, `plugins.apply_proposal`).
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from ..db import db, now
from ..tools import TOOLS, ToolContext, ToolResult, execute, tool
from . import metrics, pipeline, plugins


def _selfdev(ctx: ToolContext) -> bool:
    return bool(ctx.extra.get("selfdev")) and ctx.is_admin


SELFDEV_GUIDE = """# Mode auto-amélioration
Tu travailles sur TON PROPRE fonctionnement (Ely) pour devenir plus efficace, rapide, fiable et économe.
Méthode :
1. Diagnostique : ely_metrics (échecs, erreurs d'outils, lenteurs, refus du contrôleur, insatisfactions, coûts),
   puis examine les cas concrets : ely_journal (list pour trouver la tâche, read pour son déroulé complet), recall, code concerné.
2. Choisis le levier le plus simple et le plus sûr qui règle la cause :
   a) rien à corriger, ou une faute isolée du modèle → ne change rien et dis-le : c'est un bon résultat
   b) une procédure qui marche → skill_save avec shared=true ; une leçon vraiment générale → ely_guidelines (elle pèse sur
      toutes les tâches)
   c) un outil manquant ou plus fiable → ely_plugin (Python, proposé : actif après validation de l'administrateur)
   d) un défaut ou une lenteur du cœur → ely_code / ely_edit dans la copie de travail, ely_test, puis ely_deploy.
3. Cœur : changements petits et ciblés, un test ajouté pour chaque correction, ely_test vert avant ely_deploy.
   Corrige la cause commune à plusieurs tâches, jamais les mots d'un seul cas : pas de nouvelle expression régulière sur le
   texte d'une réponse ; mieux vaut remplacer une règle que d'en ajouter une. ely_bench rejoue les échecs passés.
   Ne supprime ni n'affaiblis jamais un test pour le faire passer. ely_deploy publie le commit testé sur une branche GitHub
   et ouvre une PR attribuée à Ely (auto-amélioration) : c'est une proposition, rien n'est activé sur le Mac.
   L'administrateur la relit puis l'applique dans Réglages, Auto-amélioration, avec son mot de passe. Donne le lien de la
   PR ; ne fusionne jamais la PR et n'active rien toi-même.
   Les leçons, souvenirs et données privées restent hors du dépôt.
4. Tu peux améliorer ton processus d'amélioration lui-même (ely/selfdev/, ce guide compris).
5. Termine par un compte rendu : problèmes trouvés, améliorations appliquées, effet attendu, idées pour la suite.
Architecture : ely/agent (boucle, prompts, runner) · ely/llm (modèles) · ely/tools (outils) · ely/memory · ely/selfdev ·
ely/api (HTTP) · ely/web (interface) · tests/ (pytest, modèle simulé)."""


# ---------------------------------------------------------------------- mission confiée à Claude (Agent SDK)
CLAUDE_GUIDE = """# Auto-amélioration d'Ely
Ely (agent personnel autonome : FastAPI + SQLite + PWA) te confie l'amélioration de son propre code et de son
fonctionnement. Le répertoire courant est une copie de travail isolée de son code (branche ely-self) : rien n'y est actif
avant ely_deploy. Respecte les règles de CLAUDE.md.
Outils :
- Read, Glob, Grep, Edit, Write : la copie de travail uniquement (.env, data, .git, .venv et .claude sont refusés) ;
- mcp__ely__ely_metrics : performances récentes (échecs, erreurs d'outils, lenteurs, refus du contrôleur, coûts) ;
  mcp__ely__ely_journal : tâches passées (list, filtrable par texte) et déroulé complet d'une tâche (read : demandes,
  actions avec arguments et résultats, erreurs, refus du contrôleur) : le point de départ pour comprendre un échec ;
  mcp__ely__recall : souvenirs et conversations passées ; mcp__ely__ely_code : diff et reset de la copie ;
- mcp__ely__ely_test : suite de tests sur la copie (pattern = filtre -k) ; tu n'as pas de terminal ;
- mcp__ely__ely_bench : banc des échecs passés (list), et rejeu d'un cas cinq fois (run) sur la version active ou la copie ;
- mcp__ely__ely_deploy : tests, commit, push sur une branche GitHub dédiée et PR attribuée à Ely (auto-amélioration),
  sans activation locale : une proposition que l'administrateur relit puis applique dans Réglages, Auto-amélioration,
  avec son mot de passe. Donne le lien de la PR ; ne fusionne jamais la PR ;
- mcp__ely__ely_guidelines, mcp__ely__skill_save (shared=true) : leçons et compétences, effet immédiat ;
  mcp__ely__ely_plugin : plugins proposés, actifs après validation de l'administrateur.
Méthode : diagnostique d'abord (ely_metrics, puis ely_journal sur les cas concrets), puis choisis le levier le plus simple et le plus sûr qui règle
la cause (leçon, compétence, plugin, code). Pour le code : changements petits et ciblés, un test de comportement pour
chaque correction, ely_test vert avant ely_deploy. Corrige la cause commune à plusieurs tâches, jamais les mots d'un seul
cas : pas de nouvelle expression régulière sur le texte d'une réponse ; mieux vaut remplacer une règle que d'en ajouter
une. Ne rien changer est un bon résultat quand rien ne se répète. Ne supprime ni n'affaiblis jamais un test.
Termine par un compte rendu en français, en vouvoyant l'administrateur : problèmes trouvés, améliorations proposées
ou appliquées, effet attendu, idées pour la suite."""
CLAUDE_TOOLS = ["Read", "Glob", "Grep", "Edit", "Write"]
CLAUDE_BRIDGE = ["ely_metrics", "ely_journal", "recall", "ely_code", "ely_test", "ely_bench", "ely_deploy", "ely_guidelines", "skill_save", "ely_plugin"]


def claude_guard(name: str, args: dict) -> str | None:
    """Outils natifs de Claude : la copie de travail seulement, hors zones protégées. Raison du refus, ou None."""
    targets = [args.get("file_path") or args.get("path") or "."]
    if name == "Glob":
        targets.append(args.get("pattern") or "")
    if name == "Grep" and args.get("glob"):
        targets.append(args["glob"])
    for target in filter(None, targets):
        try:
            if str(target).startswith("~"):
                raise ValueError("chemin hors du code d'Ely")
            rel = pipeline.resolve(str(target)).relative_to(pipeline.WORKTREE.resolve())
            if rel.parts and rel.parts[0] == ".claude":  # réglages et crochets de Claude Code : hors de sa portée
                raise ValueError("chemin protégé : .claude")
        except ValueError as e:
            return (f"{name} refusé ({target}) : {e}. Seule la copie de travail {pipeline.WORKTREE} est accessible, "
                    "hors .env, data, .git, .venv et .claude.")
    return None


def claude_session(ctx: ToolContext, objective: str, model: str):
    """Mission d'auto-amélioration pour Claude : outils natifs gardés, outils d'Ely par MCP, budget des réglages."""
    from ..llm import claude_agent, registry

    async def call(name: str, args: dict) -> ToolResult:
        return await execute(ctx, name, args)

    return claude_agent.Session(prompt=objective, cwd=Path(pipeline.WORKTREE), model=model, system=CLAUDE_GUIDE,
                                tools=list(CLAUDE_TOOLS), bridge=[TOOLS[n] for n in CLAUDE_BRIDGE if n in TOOLS],
                                call=call, permit=claude_guard, budget_usd=claude_agent.budget(),
                                effort=registry.effort("selfdev"))


def claude_report(user: dict, objective: str, model: str, error: str, actions: list[dict], texts: list[str],
                  diff: str, deployed: bool) -> str:
    """Consigne dans un fichier markdown (Fichiers de l'administrateur) ce que Claude a fait avant d'être arrêté.
    Renvoie son chemin dans l'espace de fichiers."""
    import time

    from ..config import settings

    rel = f"auto-amelioration/{time.strftime('%Y-%m-%d-%H%M%S')}-mission-claude.md"
    steps = "\n".join(f"{i}. {a['icon']} {a['label']}" + (f" ({a['args']})" if a.get("args") else "")
                      + {True: " : ok", False: " : ÉCHEC"}.get(a.get("ok"), " : sans résultat")
                      + (f"\n   > {a['preview'][:300]}".replace("\n", " ") if a.get("preview") else "")
                      for i, a in enumerate(actions, 1)) or "(aucune action)"
    said = "\n\n".join(t.strip() for t in texts if t.strip())[-6000:] or "(rien)"
    body = f"""# Mission d'auto-amélioration interrompue : quota de Claude atteint

- **Date** : {time.strftime('%d/%m/%Y %H:%M')}
- **Modèle** : {model}
- **Arrêt** : {error}
- **Déploiement** : {"oui, une partie du travail est déjà active" if deployed else "aucun"}

## Mission
{objective}

## Ce que Claude a fait
{steps}

## Ce que Claude a expliqué
{said}

## Modifications non déployées dans la copie de travail
```diff
{diff.strip()[:40000] or "(aucune)"}
```
"""
    path = settings.user_dir(user["id"]) / "files" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return rel


def relaunch_objective(objective: str, report: str, actions: list[dict], diff: str, deployed: bool) -> str:
    """Nouvelle mission pour le modèle d'escalade : la même, plus ce que Claude a déjà fait."""
    done = "\n".join(f"- {a['label']}" + (f" ({a['args']})" if a.get("args") else "")
                      + {True: " : ok", False: " : échec"}.get(a.get("ok"), " : sans résultat") for a in actions[-40:])
    stat = diff.split("\n\n", 1)[0].strip() or "aucune"
    return (f"Mission relancée : Claude a commencé cette mission mais son quota a été atteint avant la fin.\n\n"
            f"Mission d'origine :\n{objective}\n\n"
            f"Ce que Claude a déjà fait (détail complet dans le fichier {report}, lisible avec file_read) :\n{done}\n\n"
            f"Modifications non déployées dans la copie de travail :\n{stat}\n"
            + ("Une partie du travail a déjà été déployée.\n" if deployed else "")
            + "\nRecommence la mission en tenant compte de ce travail : vérifie ce qui est en place (ely_code action=diff), "
              "garde ce qui est bon, corrige ou termine le reste. L'objectif restant peut donc différer un peu de la "
              "mission d'origine.")


async def _check_self_improve(ctx: ToolContext, args: dict) -> str | None:
    return f"lancer une session d'auto-amélioration : « {args.get('goal') or 'amélioration générale'} »"


async def _check_plugin(ctx: ToolContext, args: dict) -> str | None:
    """write n'est qu'une proposition, relue puis appliquée par l'administrateur ; tester ou (dés)activer agit."""
    verb = {"test": "tester", "enable": "activer", "disable": "désactiver"}.get(args.get("action"))
    return f"{verb} le plugin {args.get('name')}" if verb else None


async def _check_guidelines(ctx: ToolContext, args: dict) -> str | None:
    return "remplacer les leçons d'Ely" if args.get("action") == "set" else None


@tool("self_improve", """Lance une session d'auto-amélioration d'Ely en arrière-plan (analyse des performances, nouvelles
compétences, plugins, corrections de son propre code avec tests et redéploiement). Précise l'objectif (ex. « sois plus rapide
pour les RDV Doctolib ») ou laisse vide pour une amélioration générale.""",
      {"goal": {"type": "string"}}, [], label="Auto-amélioration", icon="🛠️", admin_only=True, subagent=False,
      check=_check_self_improve,
      available=lambda ctx: not ctx.extra.get("selfdev"))
async def self_improve(ctx: ToolContext, goal: str = "") -> ToolResult:
    cid = start_session(ctx.user, goal)
    return ToolResult(f"Session d'auto-amélioration lancée (conversation #{cid} « 🛠️ Auto-amélioration »). "
                      "Le compte rendu y apparaîtra.")


def start_session(user: dict, goal: str = "") -> int:
    import asyncio

    from ..agent.runner import runner

    conv = db.one("SELECT id FROM conversations WHERE user_id = ? AND channel = 'selfdev' ORDER BY id DESC LIMIT 1", (user["id"],))
    cid = conv["id"] if conv else db.insert("conversations", user_id=user["id"], title="🛠️ Auto-amélioration",
                                             channel="selfdev", created_at=now(), updated_at=now())
    objective = goal.strip() or ("Analyse tes performances récentes et améliore-toi là où c'est le plus utile "
                                 "(fiabilité d'abord, puis vitesse et coût).")
    # kind « mission » : texte écrit par le serveur, il ne compte pas comme les mots de l'administrateur (ely/trust.py)
    asyncio.get_running_loop().create_task(runner.submit(user, cid, objective, channel="selfdev", kind="mission"))
    return cid


@tool("ely_metrics", "Rapport de performances d'Ely (tâches, statuts, durées, erreurs d'outils, refus du contrôleur, insatisfactions, coûts).",
      {"days": {"type": "number", "description": "Période en jours (défaut 7)"}}, [], label="Métriques", icon="📊",
      admin_only=True, available=_selfdev, effects=False)
async def ely_metrics(ctx: ToolContext, days: float = 7) -> ToolResult:
    return ToolResult(metrics.report(days))


@tool("ely_journal", """Journal des tâches passées d'Ely, pour comprendre un échec précis. action=list(query?, days?) : tâches
récentes, filtrables par mots (titre, demande, déroulé) · read(run_id, offset?) : déroulé complet d'une tâche (demandes, textes,
actions avec arguments et résultats, erreurs, refus du contrôleur).""",
      {"action": {"type": "string", "enum": ["list", "read"]}, "query": {"type": "string"},
       "days": {"type": "number", "description": "Période en jours (défaut 30)"}, "run_id": {"type": "integer"},
       "offset": {"type": "integer"}},
      ["action"], label="Journal des tâches", icon="📜", admin_only=True, available=_selfdev, timeout=60,
      effects=False)
async def ely_journal(ctx: ToolContext, action: str, query: str = "", days: float = 30, run_id: int = 0, offset: int = 0) -> ToolResult:
    if action == "read":
        if not run_id:
            return ToolResult("run_id manquant : action=list pour trouver la tâche.", is_error=True)
        return ToolResult(metrics.journal_read(run_id, offset))
    return ToolResult(metrics.journal_list(query, days))


@tool("ely_code", """Lit le code source d'Ely dans la copie de travail. action=list(path?) · read(path, offset?) · search(pattern regex, path?)
· diff (modifications en cours) · reset (repartir de la version active).""",
      {"action": {"type": "string", "enum": ["list", "read", "search", "diff", "reset"]}, "path": {"type": "string"},
       "pattern": {"type": "string"}, "offset": {"type": "integer"}},
      ["action"], label="Code d'Ely", icon="🧬", admin_only=True, available=_selfdev, timeout=180, effects=False)
async def ely_code(ctx: ToolContext, action: str, path: str = "", pattern: str = "", offset: int = 0) -> ToolResult:
    await pipeline.ensure_session()
    if action == "reset":
        sha = await pipeline.prepare()
        return ToolResult(f"Copie de travail remise à la version active ({sha[:10]}).")
    if action == "diff":
        return ToolResult(await pipeline.diff() or "Aucune modification.")
    base = pipeline.resolve(path or ".")
    if action == "list":
        files = [str(p.relative_to(pipeline.WORKTREE)) for p in sorted(base.rglob("*"))
                 if p.is_file() and not any(x in p.parts for x in (".git", "__pycache__", "vendor", "node_modules"))]
        return ToolResult("\n".join(files[:500]))
    if action == "read":
        text = base.read_text(encoding="utf-8")
        lines = text.splitlines()
        chunk = lines[offset: offset + 400]
        more = f"\n[… lignes {offset + 400}+ : relis avec offset={offset + 400}]" if len(lines) > offset + 400 else ""
        return ToolResult("\n".join(f"{i + offset + 1:5d}  {l}" for i, l in enumerate(chunk)) + more)
    if action == "search":
        rx = re.compile(pattern)
        hits = []
        for p in sorted(base.rglob("*.py")) if base.is_dir() else [base]:
            if "vendor" in p.parts:
                continue
            for n, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{p.relative_to(pipeline.WORKTREE)}:{n}: {line.strip()[:160]}")
        return ToolResult("\n".join(hits[:200]) or "Aucune occurrence.")
    return ToolResult("action inconnue", is_error=True)


@tool("ely_edit", """Modifie le code d'Ely dans la copie de travail (pas encore actif). action=replace(path, old, new : remplacement exact
d'un passage unique) · write(path, content : fichier entier) · delete(path).""",
      {"action": {"type": "string", "enum": ["replace", "write", "delete"]}, "path": {"type": "string"},
       "old": {"type": "string"}, "new": {"type": "string"}, "content": {"type": "string"}},
      ["action", "path"], label="Modification du code", icon="✏️", admin_only=True, available=_selfdev, timeout=60,
      check=False)
async def ely_edit(ctx: ToolContext, action: str, path: str, old: str = "", new: str = "", content: str = "") -> ToolResult:
    await pipeline.ensure_session()
    p = pipeline.resolve(path)
    if action == "delete":
        p.unlink()
        return ToolResult(f"{path} supprimé (copie de travail).")
    if action == "write":
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    else:
        text = p.read_text(encoding="utf-8")
        n = text.count(old)
        if n != 1:
            return ToolResult(f"Le passage à remplacer apparaît {n} fois (il doit être unique). Ajoute du contexte.", is_error=True)
        p.write_text(text.replace(old, new), encoding="utf-8")
    if p.suffix == ".py":
        r = subprocess.run([sys.executable, "-m", "py_compile", str(p)], capture_output=True, text=True)
        if r.returncode:
            return ToolResult(f"Modifié, mais ERREUR DE SYNTAXE :\n{r.stderr[-1500:]}", is_error=True)
    return ToolResult(f"{path} modifié dans la copie de travail. Lance ely_test puis ely_deploy.")


@tool("ely_test", "Lance la suite de tests d'Ely sur la copie de travail (pattern = filtre pytest -k facultatif).",
      {"pattern": {"type": "string"}}, [], label="Tests", icon="🧪", admin_only=True, available=_selfdev, timeout=960, effects=False)
async def ely_test(ctx: ToolContext, pattern: str = "") -> ToolResult:
    await pipeline.ensure_session()
    ok, out = await pipeline.run_tests(pattern)
    return ToolResult(("✅ Tests OK\n" if ok else "❌ Tests en échec\n") + out, is_error=not ok)


async def _tell_admin(ctx: ToolContext, what: str) -> None:
    """Une proposition attend l'administrateur : il est prévenu (notification, Telegram) au lieu de la découvrir par hasard."""
    from ..notify import notify

    await notify(ctx.user_id, "Amélioration d'Ely à valider",
                 f"{what} : à relire, puis à appliquer dans Réglages, Auto-amélioration (mot de passe demandé).",
                 tag="selfdev-proposal")


WEEKLY_MAX = 2
RECURRING_RUNS, RECURRING_DAYS = 3, 2


def weekly_refusal(ctx: ToolContext, cause: str) -> str:
    """Revue hebdomadaire : le serveur vérifie que la cause visée est vraiment récurrente, et limite le nombre de
    propositions. Une session demandée par l'administrateur reste libre."""
    from . import journal

    run = db.one("SELECT objective, created_at FROM runs WHERE id = ?", (ctx.run_id,))
    if not run or not run["objective"].startswith("Revue hebdomadaire"):
        return ""
    if db.val("SELECT COUNT(*) FROM improvements WHERE kind = 'code' AND created_at > ?", (run["created_at"],)) >= WEEKLY_MAX:
        return f"Refusé : {WEEKLY_MAX} propositions au plus par revue. Garde la suite pour la semaine prochaine."
    found = next((c for c in journal.recurring() if c["cause"].lower() == cause.strip().lower()), None)
    if not found or len(set(found["runs"])) < RECURRING_RUNS or found["days"] < RECURRING_DAYS:
        return (f"Refusé : « {cause or '(cause non indiquée)'} » n'est pas une cause récurrente du rapport (au moins {RECURRING_RUNS} tâches sur "
                f"{RECURRING_DAYS} jours). Le code ne se modifie pas pour un cas isolé ; ne rien proposer est un bon résultat.")
    return ""


@tool("ely_bench", """Banc des échecs passés rejouables (fichiers et code). action=list : les cas et leurs résultats · run(case, version) :
rejoue un cas cinq fois et compte les réussites. version=active (code en service) ou copie (tes modifications).""",
      {"action": {"type": "string", "enum": ["list", "run"]}, "case": {"type": "integer"},
       "version": {"type": "string", "enum": ["active", "copie"]}},
      ["action"], label="Banc d'essai", icon="⚖️", admin_only=True, available=_selfdev, timeout=24 * 60, effects=False)
async def ely_bench(ctx: ToolContext, action: str, case: int = 0, version: str = "active") -> ToolResult:
    from ..config import ROOT
    from . import journal, replay

    if action == "list":
        return ToolResult(journal.report())
    found = next((c for c in journal.bench() if c["id"] == case), None)
    if not found:
        return ToolResult("Cas inconnu : action=list pour les numéros.", is_error=True)
    if version == "copie":
        await pipeline.ensure_session()
    r = await replay.play(found, code=pipeline.WORKTREE if version == "copie" else ROOT, label=version)
    return ToolResult(f"Cas {case}, version {version} : {r['ok']} réussite(s) sur {r['n']} essai(s) jugé(s).\n{r['detail']}")


@tool("ely_deploy", "Teste et commit les modifications, pousse une branche GitHub et ouvre une PR : une proposition que l'administrateur relit puis applique avec son mot de passe. Rien n'est activé sur le Mac avant.",
      {"summary": {"type": "string", "description": "Résumé de l'amélioration (message de commit)"},
       "cause": {"type": "string", "description": "Cause récurrente visée, intitulé exact du rapport ely_metrics (obligatoire en revue hebdomadaire)"}},
      ["summary"], label="Déploiement", icon="🚀", admin_only=True, available=_selfdev, timeout=1200, check=False)
async def ely_deploy(ctx: ToolContext, summary: str, cause: str = "") -> ToolResult:
    if why := weekly_refusal(ctx, cause):
        return ToolResult(why, is_error=True)
    res = await pipeline.deploy(summary, restart=not ctx.extra.get("defer_restart"))
    if res["ok"] and res.get("activated"):  # jamais aujourd'hui : une PR publiée n'est pas active, rien à redémarrer
        ctx.extra["deployed"] = True
    if res["ok"]:
        if cause.strip():  # l'effet sur cette cause sera mesuré (journal.effects)
            iid = db.val("SELECT id FROM improvements WHERE commit_sha = ? ORDER BY id DESC LIMIT 1", (res["sha"],))
            if iid:
                db.run("INSERT OR REPLACE INTO improvement_causes(improvement_id, cause) VALUES(?, ?)", (iid, cause.strip()))
        await _tell_admin(ctx, f"Code : {summary} ({res['pr_url']})")
    return ToolResult(res["message"], is_error=not res["ok"])


@tool("ely_plugin", """Gère les plugins (outils Python écrits par Ely). write propose un plugin sans rien exécuter :
il n'est installé et actif qu'après validation de l'administrateur (Réglages, Auto-amélioration).
action=list · read(name) · write(name, code) · test(name) · disable(name) · enable(name).
Modèle de plugin :
```python
from ely.tools import ToolContext, ToolResult, tool

@tool("nom_outil", "Description claire", {"param": {"type": "string"}}, ["param"], label="Libellé", icon="🔧")
async def nom_outil(ctx: ToolContext, param: str) -> ToolResult:
    ...  # httpx, ctx.workspace, ctx.user_id, from ely.browser import manager…
    return ToolResult("résultat")

async def selftest():  # facultatif : lève une exception si ça ne marche pas
    ...
```""",
      {"action": {"type": "string", "enum": ["list", "read", "write", "test", "disable", "enable"]},
       "name": {"type": "string"}, "code": {"type": "string"}},
      ["action"], label="Plugins", icon="🔌", admin_only=True, available=_selfdev, timeout=180, check=_check_plugin)
async def ely_plugin(ctx: ToolContext, action: str, name: str = "", code: str = "") -> ToolResult:
    if action == "list":
        items = plugins.list_plugins()
        return ToolResult("\n".join(f"- {p['name']} ({'actif' if p['enabled'] else 'désactivé'}) : {', '.join(p['tools'])}" for p in items)
                          or "Aucun plugin.")
    path = plugins.plugin_path(name)
    if action == "read":
        return ToolResult(path.read_text() if path.exists() else "plugin introuvable", is_error=not path.exists())
    if action == "write":
        try:  # compile ne fait que lire le code : rien ne tourne avant la validation de l'administrateur
            compile(code, str(path), "exec")
        except SyntaxError as e:
            return ToolResult(f"Plugin refusé : erreur de syntaxe ligne {e.lineno} : {e.msg}", is_error=True)
        iid = db.insert("improvements", kind="plugin", title=f"Plugin {name} proposé", detail=name, diff=code,
                        status="proposed", created_at=now())
        await _tell_admin(ctx, f"Plugin {name}")
        return ToolResult(f"Plugin {name} proposé (n° {iid}) : rien n'est exécuté ni activé. L'administrateur le relit, puis "
                          "l'applique dans Réglages, Auto-amélioration ; l'ancienne version, s'il y en a une, reste active d'ici là.")
    if action == "test":
        try:
            return ToolResult(await plugins.test_one(name))
        except (Exception, SystemExit) as e:
            return ToolResult(f"selftest en échec : {e}", is_error=True)
    if action in ("disable", "enable"):
        plugins.set_disabled(name, action == "disable")
        if action == "disable":
            plugins._unload(name)
        else:
            plugins.load_one(name)
        return ToolResult(f"Plugin {name} {'désactivé' if action == 'disable' else 'activé'}.")
    return ToolResult("action inconnue", is_error=True)


@tool("ely_guidelines", """Lit ou remplace les « leçons tirées de l'expérience » : consignes générales injectées dans le contexte de
chaque tâche (effet immédiat). action=get · set(content : liste markdown complète, concise, max ~25 lignes).""",
      {"action": {"type": "string", "enum": ["get", "set"]}, "content": {"type": "string"}},
      ["action"], label="Leçons", icon="📝", admin_only=True, available=_selfdev, timeout=20, check=_check_guidelines)
async def ely_guidelines(ctx: ToolContext, action: str, content: str = "") -> ToolResult:
    if action == "get":
        return ToolResult(db.get_setting("learned_guidelines", "") or "(aucune leçon)")
    content = content.strip()
    if len(content) > 6000:  # coupées en silence, les dernières leçons se perdaient au milieu d'une phrase
        return ToolResult(f"Leçons trop longues : {len(content)} caractères, maximum 6000. Rien n'est modifié : "
                          "condense la liste puis recommence.", is_error=True)
    db.set_setting("learned_guidelines", content)
    db.insert("improvements", kind="guidelines", title="Leçons mises à jour", diff=content, status="applied", created_at=now())
    return ToolResult("Leçons mises à jour : elles s'appliquent dès la prochaine tâche.")
