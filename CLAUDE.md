# Ely — notes pour le développement

Agent personnel autonome : FastAPI + SQLite + interface PWA sans compilation. Code, commentaires et messages du serveur en français ;
l'interface est bilingue (français vouvoyé / anglais) : tout texte affiché passe par `t()` de `ely/web/js/i18n.js`, dans les deux langues.

## Commandes
- Lancer : `./ely.sh` (superviseur : redémarrage + retour arrière après auto-mise à jour) ou `python -m ely`
- Démarrage automatique : `./ely.sh service` (launchd `fr.ely.agent`, journal `data/ely.log`) ; sans lui, Ely ne repart pas après une coupure de courant (la voix XTTS est un service à part, `fr.agent-ely.xtts`)
- Tests : `.venv/bin/python -m pytest -q` (modèle simulé, aucun appel réseau réel ; tests navigateur et extension ignorés sans `ELY_BROWSER_EXECUTABLE`, par exemple le Chromium de Playwright : `~/Library/Caches/ms-playwright/chromium-*/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing`) ; en conteneur Linux : `uv venv --python 3.11 .venv && uv pip install -e ".[dev,claude]"` (extras de la CI) et le Chromium `/opt/pw-browsers/chromium-*/chrome-linux64/chrome`
- Interface sans tokens : `python scripts/mock_llm.py` + `CUSTOM_OPENAI_BASE_URL=http://127.0.0.1:9100/v1 ELY_MODEL_MAIN=custom:mock-agent`
- Parcours UI complet : `python scripts/e2e_ui.py http://127.0.0.1:8000 captures/`
- Publier une version : section dans `CHANGELOG.md`, `__version__` (`ely/__init__.py`) et `pyproject.toml`, puis `git tag vX.Y.Z && git push origin vX.Y.Z` sur `main` : le workflow `Release` publie la release avec les notes du CHANGELOG

## Repères
- Boucle d'agent : `ely/agent/loop.py` (contrôleur d'objectif `verify`, compaction, sous-agents) ; tâches de fond et flux SSE : `ely/agent/runner.py`
- Modèles : `ely/llm/registry.py` (rôles main/strong/selfdev/fast/local/embed, effort par rôle, choix auto, repli) ; réglages admin en base, relus à chaque appel
- Navigateur : `ely/chrome.py` (Chrome de l'utilisateur via l'extension `extension/`, prioritaire) et `ely/browser.py` (interne, secours) ; l'outil `browser` ne voit que l'interface commune
- Outils : décorateur `@tool` dans `ely/tools/__init__.py` ; un outil renvoie `ToolResult`, ne lève jamais vers le modèle ; les droits (`admin_only`, `available`) sont revérifiés à l'exécution ; `untrusted=True` pour tout outil qui renvoie du contenu écrit par des tiers (encadré pour le modèle)
- Garder la liste d'outils courte et les descriptions concises (coût en tokens à chaque tour)
- Format de message canonique : voir l'en-tête de `ely/llm/base.py`
- Auto-amélioration : `ely/selfdev/` (plugins à chaud dans `data/plugins/`, modifications du code via worktree + tests + `ely.sh`) ; chaque amélioration publiée garde une copie locale `ely-improvement/<sha>`, supprimée chaque jour une fois sa PR fusionnée (`prune_merged_backups`)
- Contrôleur : `ely/agent/checker.py` (vérification en lecture seule), `ely/sandbox.py` (code sans réseau ni écriture, macOS seulement)
- Apprentissage : `ely/selfdev/journal.py` (la nuit : échecs, causes, méthodes éprouvées ; aucune modification du code) et `ely/selfdev/replay.py` (rejeu d'une tâche dans un autre processus, modèles relayés, aucune clé transmise) ; revue hebdomadaire : `scheduler.WEEKLY`, limites vérifiées par `selfdev/tools.weekly_refusal`
- Claude par l'Agent SDK : `ely/llm/claude_agent.py` (SDK facultatif, extra `claude`) ; une session d'auto-amélioration dont le modèle est `claude:…` est confiée entière à Claude (`AgentLoop.run_with_claude`, mission dans `selfdev/tools.py` : outils natifs gardés par `claude_guard`, outils d'Ely par MCP, redémarrage différé ; quota épuisé en pleine mission → compte rendu markdown puis mission relancée sans Claude, `relaunch_without_claude`) ; identifiants : jeton `CLAUDE_CODE_OAUTH_TOKEN` (forfait) prioritaire sur `ANTHROPIC_API_KEY` (facturée au token), Claude pris d'office seulement avec le jeton ; consommation dans la table `usage` (`claude:…` = mission par le SDK, `anthropic:…` = API directe, `input_tokens` compte le cache)
- `.env` : relu par « Actualiser les modèles » (`config.reload_env`) et, pour Claude, dès qu'il change (`reload_if_changed`) ; une variable de l'environnement du shell passe avant le `.env`
- Serveurs MCP : `data/mcp.json`, `ely/mcp_client.py` (aucune clé d'Ely transmise, outils réservés à l'admin sauf `shared`, commande introuvable refusée à l'ajout)
- Contrôle des actions : `ely/trust.py`, appelé par `execute` avant chaque outil qui agit ; un juge (rôle strong, sinon main, sans repli, 45 s) ne lit que les mots de la personne et doit les citer, le serveur vérifie la citation, sinon Ely demande (sous-agents et missions refusent) ; verdicts et accords à usage unique dans `action_checks` ; tests : marqueur `trust`, contrôle contourné dans les autres tests

## Règles
- Une correction vise la cause commune à plusieurs tâches, jamais les mots d'un seul cas : pas de nouvelle expression régulière sur le texte d'une réponse.
- Toute correction s'accompagne d'un test de comportement (pas de test qui lit le code source).
- Ne jamais rejouer automatiquement une action dont le résultat est incertain (voir `LOST` dans loop.py).
- Vouvoiement de rigueur (interface, Ely, messages du serveur) ; tutoiement seulement si la personne le demande (`auth.tv`, réglage `address`).
- Ely est exposée sur Internet et partagée en famille : tout ce qui exécute du code ou agit au nom de quelqu'un vérifie le compte ; aucun fichier servi ne s'exécute sur l'origine d'Ely ; une adresse fournie par un compte ordinaire passe par `netguard.refusal` (pas de réseau local) ; jamais de jeton de session dans une adresse.
- Un outil qui agit (`effects=True`, par défaut) et dépasse son délai rend un résultat incertain (`uncertain`), jamais un échec à refaire.
- Un outil qui agit est contrôlé d'office (`ely/trust.py`) : lui donner `check=` pour décrire l'appel à la personne (et rendre `None` pour une sous-action qui ne fait que lire) ; `check=False` seulement pour un outil sans effet hors d'Ely ou qui ne fait que proposer.
- Pas de configuration éclatée : secrets dans `.env`, choix de l'admin dans `app_settings`, rien en cache mémoire qui masquerait un réglage.
- Extension `extension/` : suivre la compétence `chrome-extensions` de Modern Web Guidance (service worker éphémère : état dans `chrome.storage`, minuteries en `chrome.alarms`, `async/await`) et tenir à jour `extension/CHROMEWEBSTORE.md` (justification de chaque permission, données, historique des versions) à chaque modification.
