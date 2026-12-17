# Installation rapide d'Ely : plan d'implémentation

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** une ligne collée dans Terminal installe Ely sur un Mac et ouvre le navigateur, où un assistant de premier
lancement fait choisir le modèle sans jamais ouvrir `.env`.

**Architecture:** `install.sh` (bash, tout dans une fonction) enchaîne les commandes existantes d'`ely.sh`. Côté
serveur, un module `ely/api/setup.py` expose l'état, l'enregistrement vérifié d'une clé (écrite dans `.env` par une
nouvelle fonction de `ely/config.py`) et un essai réel du modèle principal. Côté page, `ely/web/js/onboarding.js`
(assistant et formulaire de clé) se branche sur le `noModel` existant d'`app.js`.

**Tech Stack:** bash, FastAPI, httpx, SDK `anthropic`, Preact + htm sans compilation, pytest (`asyncio_mode = "auto"`),
Playwright (tests d'interface ignorés sans `ELY_BROWSER_EXECUTABLE`).

**Spec:** `docs/superpowers/specs/2026-11-29-installation-rapide-design.md`

## Global Constraints

- Ne pas toucher à `ely/tools/__init__.py` ni à `ely/agent/` (une autre session y travaille).
- Tout texte affiché passe par `t()` de `ely/web/js/i18n.js`, en français vouvoyé et en anglais ; un nouveau message
  d'erreur du serveur (en français) a sa traduction dans `SERVER_EN`.
- Secrets dans `.env` seulement ; jamais de clé dans une réponse, un journal ou une adresse.
- Écrire dans `.env` exige un compte administrateur **et** `from_this_machine(request)` (`ely/api/chat.py`).
- Toute fonction ajoutée a un test de comportement (pas de test qui lit le code source).
- Pas de tirets cadratins ni de guillemets typographiques dans le code et les messages ; accents français normaux.
- Tests : `../../../.venv/bin/python -m pytest -q` depuis le worktree (le worktree n'a pas de `.venv` propre ;
  `python -m` met le worktree en tête du chemin d'import).
- Commits : `git add -- <chemins>` seulement ; message en français terminé par
  `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Appeler `mcp__sessions-paralleles__etat` avant chaque
  commit et avant la suite complète de tests.

## Review Focus

1. Clé collée avec un retour à la ligne ou des espaces autour (copier-coller depuis la console du fournisseur) : elle
   est acceptée, débarrassée de ces blancs (test dans la tâche 2).
2. `.env` sans retour à la ligne final : la nouvelle ligne ne se colle pas à la dernière (test dans la tâche 1).
3. Variable présente en commentaire (`# ANTHROPIC_API_KEY=...`) et sous la forme `export VAR=` : le commentaire reste,
   la ligne `export` est remplacée en gardant `export ` (test dans la tâche 1).
4. Installeur relancé alors qu'Ely tourne déjà depuis `~/Ely` : mise à jour, aucun changement de port, ouverture du
   port déjà réglé (test dans la tâche 4).
5. LM Studio joignable avec seulement un modèle d'embeddings : état "aucun modèle de conversation", pas de bouton
   "Utiliser" pour l'embedding (test dans la tâche 2).

---

### Task 1: Écrire une variable dans `.env`

**Files:**
- Modify: `ely/config.py` (constante `ENV_FILE`, `compat_base_url`, `set_env_var` ; `_env_stamp`, `load_dotenv`,
  `_FROM_FILE`, `reload_env` lisent `ENV_FILE` au lieu de `ROOT / ".env"` ; `openai_compat_keys` utilise
  `compat_base_url`)
- Modify: `tests/conftest.py` (fixture `setup_env`)
- Create: `tests/test_setup.py`

**Interfaces:**
- Produces:
  - `config.ENV_FILE: Path` (module, relu à chaque appel : les tests le remplacent par `monkeypatch.setattr`)
  - `config.compat_base_url(name: str) -> str` : `{NAME}_BASE_URL` de l'environnement, sinon l'adresse par défaut
    de `OPENAI_COMPAT_PROVIDERS[name]`
  - `config.set_env_var(name: str, value: str) -> None` : écrit puis appelle `reload_env()`
  - fixture `setup_env(tmp_path, monkeypatch) -> Path` (chemin du `.env` temporaire, absent au départ)

- [ ] **Step 1: Ajouter la fixture `setup_env` à `tests/conftest.py`**

Au début : `monkeypatch.setattr(config, "ENV_FILE", tmp_path / ".env")` ;
`monkeypatch.setattr(config, "_BOOT_ENV", config._BOOT_ENV - {"ANTHROPIC_API_KEY", "OPENAI_API_KEY"})` (le conftest y
range les clés du `.env` de la machine) ; tous les `model_{role}` (ROLES et `fallbacks`) remis à `"auto"` en base ;
`registry.build_providers()`, `registry.catalog = {}`, `registry.status = {}`, `registry.refreshed_at = 0`,
`registry.stalled = {}` ; `db.run("DELETE FROM usage")` ; `chatgpt_provider.disconnect()` et
`monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))` (un abonnement importé par un autre test, ou la session
Codex de la machine, changerait le modèle choisi).
À la fin : retirer de `os.environ` les clés de `config._FROM_FILE`, `config._FROM_FILE = set()`,
`config.settings.__init__()`, `registry.build_providers()`.

- [ ] **Step 2: Écrire les tests qui échouent** (`tests/test_setup.py`)

```python
def test_env_var_replaces_the_empty_line_and_keeps_the_rest(setup_env):
    setup_env.write_text("# Modèles\nANTHROPIC_API_KEY=\nELY_PORT=8000\n")
    config.set_env_var("ANTHROPIC_API_KEY", "sk-ant-1")
    assert setup_env.read_text() == "# Modèles\nANTHROPIC_API_KEY=sk-ant-1\nELY_PORT=8000\n"
    assert config.settings.anthropic_api_key == "sk-ant-1"

def test_env_var_keeps_comments_and_export(setup_env):
    setup_env.write_text("# ANTHROPIC_API_KEY=ancienne\nexport ANTHROPIC_API_KEY=a\n")
    config.set_env_var("ANTHROPIC_API_KEY", "b")
    assert setup_env.read_text() == "# ANTHROPIC_API_KEY=ancienne\nexport ANTHROPIC_API_KEY=b\n"

def test_env_var_appends_after_a_last_line_without_newline(setup_env):
    setup_env.write_text("ELY_PORT=8000")
    config.set_env_var("OPENAI_API_KEY", "k")
    assert setup_env.read_text() == "ELY_PORT=8000\nOPENAI_API_KEY=k\n"

def test_env_file_is_created_private(setup_env):
    config.set_env_var("OPENAI_API_KEY", "k")
    assert setup_env.read_text() == "OPENAI_API_KEY=k\n"
    assert setup_env.stat().st_mode & 0o777 == 0o600
```

- [ ] **Step 3: Lancer, constater l'échec**

Run: `../../../.venv/bin/python -m pytest tests/test_setup.py -q`
Expected: FAIL (`set_env_var` absent)

- [ ] **Step 4: Implémenter `ENV_FILE`, `compat_base_url`, `set_env_var`**

Remplacement de la **dernière** ligne qui correspond à `^(export\s+)?NAME=` (les lignes commentées ne correspondent
pas) ; sinon ajout en fin de fichier, précédé d'un `\n` si le contenu ne finit pas par un. Écriture atomique : fichier
`.env.tmp` dans le même dossier, droits de l'ancien fichier (600 s'il n'existait pas), puis `os.replace`.

- [ ] **Step 5: Relancer**

Run: `../../../.venv/bin/python -m pytest tests/test_setup.py tests/test_llm.py tests/test_launcher_port.py -q`
Expected: PASS

- [ ] **Step 6: Commit** `ely/config.py tests/conftest.py tests/test_setup.py` :
  "Configuration : écrire une clé dans .env sans toucher au reste"

---

### Task 2: Routes de configuration

**Files:**
- Create: `ely/api/setup.py` (routeur)
- Modify: `ely/api/app.py` (`include_router(setup.router)` à côté d'`admin.router`)
- Modify: `tests/conftest.py` (fixture `fake_vendor`)
- Modify: `tests/test_setup.py`

**Interfaces:**
- Consumes: `config.set_env_var`, `config.compat_base_url`, `config._BOOT_ENV`, `OPENAI_COMPAT_PROVIDERS`,
  `chat.from_this_machine`, `auth.admin_user`, `registry` (`ensure_catalog`, `resolve`, `reachable`, `catalog`,
  `providers`, `provider_for`, `build_providers`, `refresh`, `roles_view`, `record_usage`),
  `chatgpt_provider.status()`.
- Produces (utilisées par la tâche 3) :
  - `GET /api/admin/setup` ->
    `{"local": bool, "local_url": "http://localhost:<port>", "done": bool, "model": str,`
    ` "lmstudio": {"configured": bool, "reachable": bool, "llms": [ref, ...]},`
    ` "chatgpt": {"connected": bool, "codex_file": bool},`
    ` "providers": [{"name": str, "var": str, "set": bool}, ...]}`
    (`providers` : `anthropic` d'abord, puis l'ordre d'`OPENAI_COMPAT_PROVIDERS` ; `llms` : refs des modèles
    `kind == "llm"` du catalogue `lmstudio` ; `done` : `bool(db.val("SELECT 1 FROM usage LIMIT 1"))`)
  - `POST /api/admin/setup/key` `{"provider": str, "key": str}` -> `{"provider", "models": int, "roles"}`
  - `POST /api/admin/setup/test` -> `{"ok": true, "model": ref}` ou `{"ok": false, "error": str}` (toujours 200)
  - Messages d'erreur exacts (pour `SERVER_EN`) :
    - 403 machine distante ou proxy : `La clé se saisit sur la machine où tourne Ely`
    - 400 : `Fournisseur inconnu`
    - 400 : `Clé invalide : collez-la telle quelle, sans espace ni guillemets`
    - 409 : `Cette clé est fixée dans l'environnement qui lance Ely : modifiez-la là-bas`
    - 400 : `Clé refusée par le fournisseur`
    - 502 : `Fournisseur injoignable : réessayez dans un instant`
    - test sans modèle : `error` = `Aucun modèle principal disponible`

- [ ] **Step 1: Ajouter la fixture `fake_vendor` à `tests/conftest.py`**

Serveur FastAPI lancé par uvicorn sur un port libre (même schéma que la fixture `xtts`), avec un état
`{"good": "good-key", "quota": False}` exposé par la fixture (`fake_vendor.state`, `fake_vendor.url`) :
- `GET /openai/v1/models` : `Authorization: Bearer good-key` -> `{"data": [{"id": "gpt-5"}]}`, sinon 401 ;
- `POST /openai/v1/chat/completions` : si `quota`, 429 `{"error": {"message": "You exceeded your current quota", "code": "insufficient_quota"}}` ;
  sinon flux SSE `data: {"choices":[{"delta":{"content":"OK"}}]}` puis `data: [DONE]` ;
- `GET /anthropic/v1/models` : 401 `{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}`.
La fixture fixe `OPENAI_BASE_URL={url}/openai/v1` et `ANTHROPIC_BASE_URL={url}/anthropic` (`monkeypatch.setenv` ;
le SDK `anthropic` lit `ANTHROPIC_BASE_URL`).

- [ ] **Step 2: Écrire les tests qui échouent** (`httpx.ASGITransport`, `login()` comme `tests/test_security.py`,
  clients `client=("127.0.0.1", 4242)` et `("203.0.113.9", 4242)`)

```python
async def test_key_route_refuses_members_remote_admins_and_proxies(setup_env, user, member): ...
    # membre : 403 ; admin depuis 203.0.113.9 : 403 ; admin local avec X-Forwarded-For : 403
    # dans les trois cas : not setup_env.exists()

async def test_refused_key_leaves_env_untouched(setup_env, fake_vendor, user):
    # {"provider": "openai", "key": "bad"} -> 400 "Clé refusée par le fournisseur" ; not setup_env.exists()

async def test_anthropic_refusal_is_not_hidden_by_the_default_model_list(setup_env, fake_vendor, user):
    # {"provider": "anthropic", "key": "bad"} -> 400 ; not setup_env.exists()

async def test_unreachable_provider_is_a_502(setup_env, monkeypatch, user):
    # OPENAI_BASE_URL vers un port fermé (127.0.0.1:9) -> 502 ; not setup_env.exists()

async def test_good_key_is_saved_and_never_echoed(setup_env, fake_vendor, user):
    # .env initial "# Clés\nOPENAI_API_KEY=\nELY_PORT=8000\n" ; clé "  good-key\n" (blancs du copier-coller)
    # -> 200 ; .env == "# Clés\nOPENAI_API_KEY=good-key\nELY_PORT=8000\n" ; "good-key" not in r.text
    # ; r.json()["roles"]["main"]["effective"] == "openai:gpt-5"

@pytest.mark.parametrize("key", ["a\nANTHROPIC_API_KEY=x", "deux mots", "k#1", "k'1", 'k"1', "x" * 513, ""])
async def test_malformed_key_is_refused(setup_env, user, key):  # 400, not setup_env.exists()

async def test_key_set_in_the_shell_environment_is_a_409(setup_env, monkeypatch, user):
    # monkeypatch.setattr(config, "_BOOT_ENV", config._BOOT_ENV | {"OPENAI_API_KEY"}) -> 409

async def test_unknown_provider_is_a_400(setup_env, user):  # {"provider": "lmstudio", ...} -> 400

async def test_setup_test_reports_success_or_the_provider_message(setup_env, fake_vendor, user):
    # après une clé acceptée : POST /api/admin/setup/test -> {"ok": True, "model": "openai:gpt-5"}
    # et GET /api/admin/setup -> done True
    # fake_vendor.state["quota"] = True -> ok False, "quota" in error

async def test_setup_state(setup_env, user):
    # base neuve : model == "", done False, local True ; avec X-Forwarded-For : local False
    # catalogue lmstudio = [ModelInfo(id="nomic-embed-text", provider="lmstudio", kind="embeddings")],
    #   status "ok (1 modèles)", refreshed_at = time.time() -> lmstudio == {"configured": True, "reachable": True, "llms": []}
    # avec ModelInfo(id="mistral-7b-instruct", provider="lmstudio") -> llms == ["lmstudio:mistral-7b-instruct"], model == ""
```

- [ ] **Step 3: Lancer, constater l'échec**

Run: `../../../.venv/bin/python -m pytest tests/test_setup.py -q`
Expected: FAIL (404 sur `/api/admin/setup`)

- [ ] **Step 4: Implémenter `ely/api/setup.py`**

Ordre des contrôles de `/key` : administrateur (dépendance) ; `from_this_machine` ; fournisseur ; clé
(`key.strip()`, puis refus si vide, plus de 512 caractères, ou si elle contient un blanc, un caractère de contrôle,
`#`, `'` ou `"`) ; variable dans `config._BOOT_ENV` ; vérification ; écriture.
Vérification, dans `asyncio.wait_for(..., 15)` (`TimeoutError` -> 502) :
- Anthropic : `anthropic.AsyncAnthropic(api_key=key, max_retries=0, timeout=15).models.list(limit=1)` ;
  `AuthenticationError` ou `PermissionDeniedError` -> 400 ; autre `anthropic.APIError` -> 502.
  **Pas** `AnthropicProvider.list_models`, qui avale les erreurs.
- Compatibles OpenAI : `OpenAICompatProvider(name, config.compat_base_url(name), key).list_models()` ;
  `httpx.HTTPStatusError` de statut 400, 401 ou 403 -> 400 ; autre `httpx.HTTPError` -> 502.
Après écriture : `registry.build_providers()`, `await registry.refresh()`.
`/test` : `ref = registry.resolve("main")` après `ensure_catalog` ; sans `ref` -> `ok` faux. Sinon un seul appel
direct, sans repli ni nouvel essai (un repli qui répondrait masquerait une clé sans crédit) :
`prov, mid = registry.provider_for(ref)` puis
`await asyncio.wait_for(prov.chat(mid, [], [{"role": "user", "content": "Réponds OK."}], None, None, 256, "low"), 60)` ;
`registry.record_usage(user["id"], resp, "setup")` ; toute exception -> `{"ok": False, "error": str(e)}`.

- [ ] **Step 5: Relancer**

Run: `../../../.venv/bin/python -m pytest tests/test_setup.py tests/test_security.py tests/test_api.py -q`
Expected: PASS

- [ ] **Step 6: Commit** `ely/api/setup.py ely/api/app.py tests/conftest.py tests/test_setup.py` :
  "Configuration : enregistrer une clé vérifiée depuis la machine d'Ely, et essayer le modèle"

---

### Task 3: Assistant de premier lancement et formulaire de clé

**Files:**
- Create: `ely/web/js/onboarding.js` (exports `Onboarding`, `KeyForm`)
- Modify: `ely/web/js/util.js` (reçoit et exporte `PROVIDERS`, déplacé depuis `app.js`)
- Modify: `ely/web/js/app.js` (import de `PROVIDERS` ; état `onboarding` ; branchement ci-dessous)
- Modify: `ely/web/js/settings.js` (`KeyForm` dans la rubrique "Fournisseurs" de `Models`)
- Modify: `ely/web/js/i18n.js` (clés `onb.*`, `key.*`, `noModel.*` ; `models.providersHelp` ; `SERVER_EN`)
- Modify: CSS de l'interface (fichier où sont `.welcome` et `.banner`), classes `.onboarding`, `.onb-card`
- Create: `tests/test_onboarding_ui.py`

**Interfaces:**
- Consumes: routes de la tâche 2 ; `POST /api/admin/chatgpt` ; `POST /api/admin/models/refresh` ;
  `PUT /api/admin/models` `{main: ref}`.
- Produces:
  - `Onboarding({ me, onReady, onLater })` : charge `GET /api/admin/setup` ; racine `.onboarding`.
  - `KeyForm({ providers, local, localUrl, onSaved })` : `select[name=provider]`, `input[name=key]`
    (`type=password`, `autocomplete=off`), bouton `.key-save` (désactivé pendant l'envoi), erreur `.key-error`.
    `local` faux : seulement le texte `key.remote` avec `localUrl`.
  - Erreur de l'essai : `.onb-error` ; succès : toast `onb.ready`.

- [ ] **Step 1: Écrire les tests qui échouent** (`tests/test_onboarding_ui.py`, même schéma que
  `tests/test_interface.py` : `pytestmark` skipif, `ely_url`, cookie `ely_token`, fonction `until` ; fixtures
  `setup_env` et `fake_vendor` ; `locale="fr-FR"`)

```python
async def test_wizard_shows_then_leaves_after_a_working_key(ely_url, setup_env, fake_vendor, user):
    # .onboarding visible ; select provider "openai" ; fill key "good-key" ; click .key-save
    # until: document.querySelector('.onboarding') === null ; toast "Ely est prête" ; .welcome visible

async def test_refused_key_shows_the_error_and_keeps_the_wizard(ely_url, setup_env, fake_vendor, user):
    # key "bad" -> .key-error contient "Clé refusée" ; .onboarding toujours là

async def test_key_without_credit_shows_the_provider_message(ely_url, setup_env, fake_vendor, user):
    # fake_vendor.state["quota"] = True ; key "good-key" -> .onb-error contient "quota" ; .onboarding toujours là

async def test_after_a_first_answer_an_outage_shows_only_the_banner(ely_url, setup_env, user):
    # db.insert("usage", user_id=user["id"], model="lmstudio:x", purpose="agent", created_at=now())
    # pas de .onboarding ; .banner.warn visible ; clic sur son bouton -> .onboarding visible
```

- [ ] **Step 2: Lancer, constater l'échec** (avec `ELY_BROWSER_EXECUTABLE` fixé, voir `CLAUDE.md`)

Run: `ELY_BROWSER_EXECUTABLE=... ../../../.venv/bin/python -m pytest tests/test_onboarding_ui.py -q`
Expected: FAIL (`.onboarding` introuvable)

- [ ] **Step 3: Implémenter**

- `app.js` : quand `loadModels` trouve `noModel` et que `me.role === "admin"`, lire `GET /api/admin/setup` et
  `setOnboarding(!st.done)`, sauf si "Plus tard" a été cliqué depuis le chargement de la page (simple `useRef`).
  Rendu : `!cur && onboarding` -> `<${Onboarding}>` à la place de `.welcome`. Bouton du bandeau, administrateur :
  `setCur(null); setOnboarding(true)` au lieu de `setSettingsTab("modeles")`. `onReady` : `setOnboarding(false)`,
  `loadModels()`.
- `onboarding.js`, trois cartes (voir le croquis du design) puis "Plus tard" :
  - LM Studio, quatre états : non configuré ou injoignable (étapes `onb.lmSteps`, bouton "Vérifier à nouveau" ->
    `POST /api/admin/models/refresh` puis relecture de l'état) ; joignable sans `llms` (`onb.lmNoModel`, modèles
    recommandés `google/gemma-4-26b-a4b`, `qwen/qwen3.5-9b`) ; `llms` non vide sans `model` (liste, bouton
    "Utiliser" -> `PUT /api/admin/models {main: ref}`) ; avec un `model`, l'assistant lance l'essai.
  - ChatGPT : `codex_file` vrai -> bouton "Importer" ; sinon `gpt.step1`, `gpt.step2` existants puis "Importer".
  - Clé d'API : `KeyForm` (`local`, `local_url` de l'état).
  - Après une clé enregistrée, un import, un "Utiliser" ou une relecture qui trouve un `model` :
    `POST /api/admin/setup/test` ; `ok` -> toast `onb.ready` et `onReady()` ; sinon `.onb-error` avec `error`.
  - "Où trouver ma clé ?" : lien par fournisseur, seulement les adresses vérifiées au moment de l'écrire (page des
    clés de la console du fournisseur, ouverte avec un agent web-fetch) ; aucune autre.
- `settings.js` : `Models` lit aussi `GET /api/admin/setup` et affiche `KeyForm` sous la liste des fournisseurs ;
  `onSaved` recharge la liste.
- `i18n.js` : `noModel.text` devient `noModel.textAdmin` ("Aucun modèle ne répond : LM Studio est peut-être
  arrêté, ou la clé n'est plus valable.") et `noModel.textUser` (prévenir l'administrateur) ; aucun texte ne parle
  plus de `.env` dans ces deux clés ni dans `models.providersHelp` ; les sept messages du serveur de la tâche 2 dans
  `SERVER_EN`. Chaque clé en français et en anglais.

- [ ] **Step 4: Relancer**

Run: `ELY_BROWSER_EXECUTABLE=... ../../../.venv/bin/python -m pytest tests/test_onboarding_ui.py tests/test_interface.py -q`
Expected: PASS

- [ ] **Step 5: Vérifier à l'œil** : Ely lancée sans clé (`ELY_DATA_DIR` temporaire, `LMSTUDIO_BASE_URL`
  injoignable, port libre), compte créé ; captures de l'assistant en clair et en sombre, en français et en anglais,
  sur bureau et mobile (375 px) ; rien ne déborde, les trois cartes se lisent sans défiler horizontalement.

- [ ] **Step 6: Commit** des fichiers listés : "Interface : assistant de premier lancement et saisie d'une clé"

---

### Task 4: Installeur `install.sh`

**Files:**
- Create: `install.sh` (racine, exécutable)
- Modify: `ely.sh:40` (message après création du `.env`)
- Create: `tests/test_install.py`

**Interfaces:**
- Produces: variables d'environnement lues par l'installeur : `ELY_DIR` (défaut `$HOME/Ely`), `ELY_PORT` (défaut
  8000), et pour les tests `ELY_INSTALL_POLL` (défaut 5 s), `ELY_INSTALL_GIT_TIMEOUT` (défaut 1800 s),
  `ELY_INSTALL_HEALTH_TIMEOUT` (défaut 120 s).
- Dépôt : `https://github.com/franckolv-dev/ELY2.git` ; un dossier est un clone d'Ely si
  `git -C "$ELY_DIR" remote get-url origin` correspond à `franckolv-dev/ELY2(\.git)?$` (https ou ssh).

- [ ] **Step 1: Écrire les tests qui échouent** (`tests/test_install.py`)

Le script est passé sur l'entrée standard de `bash` (`subprocess.run(["bash"], input=script, ...)`, comme
`curl | bash`), avec `HOME=tmp_path/home` et un dossier de faux programmes en tête de `PATH`. Chaque faux programme
ajoute `nom args` à `tmp_path/calls` :
- `uname` : affiche `$FAKE_UNAME` ;
- `git` : `--version` échoue si `tmp_path/no-git` existe ; `clone URL DIR` crée `DIR` avec un faux `ely.sh`,
  `.env.example` (`ELY_PORT=8000`) et `.fake-origin` ; `-C DIR remote get-url origin` affiche `DIR/.fake-origin` ;
- faux `ely.sh` : note `ely.sh $1` ; `install` copie `.env.example` en `.env` s'il manque ; `service` crée
  `tmp_path/healthy` ;
- `curl` : réussit si `tmp_path/healthy` existe ;
- `open`, `xdg-open` : notent l'adresse ; `xcode-select` : note et supprime `tmp_path/no-git` ;
- `plutil` : `-extract ProgramArguments.0 raw F` affiche `/bin/bash`, `ProgramArguments.1` affiche le contenu de
  `tmp_path/plist-target`.
`ELY_PORT` est toujours un port libre choisi par le test (8000 peut être pris sur la machine qui lance les tests).

```python
def test_fresh_install_clones_installs_starts_and_opens(...):
    # calls == ["git clone https://github.com/franckolv-dev/ELY2.git <HOME>/Ely", "ely.sh install",
    #           "ely.sh service", f"open http://localhost:{port}"] (dans cet ordre, hors git --version/curl/uname)
    # "ELY_PORT={port}" in (<HOME>/Ely/.env).read_text()

def test_existing_folder_that_is_not_ely_is_left_alone(...):
    # <HOME>/Ely/notes.txt existe ; code de sortie != 0 ; aucun appel clone/ely.sh/open ; notes.txt intact

def test_another_ely_service_stops_before_anything(...):
    # FAKE_UNAME=Darwin ; plist <HOME>/Library/LaunchAgents/fr.ely.agent.plist ; plist-target "/autre/ELY2/ely.sh"
    # sortie != 0 ; aucun clone ; "/autre/ELY2" dans la sortie ; plist intact

def test_ely_answering_while_the_folder_is_missing_stops(...):
    # tmp_path/healthy existe avant le lancement ; sortie != 0 ; aucun clone

def test_rerun_updates_and_keeps_the_port(...):
    # clone existant (.fake-origin = "git@github.com:franckolv-dev/ELY2.git"), .env "ELY_PORT=8123", healthy
    # "ely.sh update" appelé, pas de clone ni de service, open http://localhost:8123, .env inchangé

def test_missing_git_on_mac_waits_for_apples_tools(...):
    # no-git existe, FAKE_UNAME=Darwin, ELY_INSTALL_POLL=0 ; "xcode-select --install" appelé, puis clone

def test_missing_git_on_linux_stops(...):  # FAKE_UNAME=Linux ; sortie != 0 ; pas de xcode-select

def test_busy_port_moves_to_the_next_free_one(...):
    # socket Python à l'écoute sur `port` (ce n'est pas Ely : curl échoue) ; ELY_PORT=port
    # .env contient ELY_PORT=<p> avec p > port ; open http://localhost:<p>

@pytest.mark.parametrize("lang,text", [("fr_FR.UTF-8", "Ely est installée"), ("en_US.UTF-8", "Ely is installed")])
def test_messages_follow_the_language(...):

def test_truncated_download_runs_nothing(...):
    # input = script[: len(script) * 2 // 3] ; tmp_path/calls absent ou vide
```

- [ ] **Step 2: Lancer, constater l'échec**

Run: `../../../.venv/bin/python -m pytest tests/test_install.py -q`
Expected: FAIL (`install.sh` absent)

- [ ] **Step 3: Implémenter `install.sh`** selon la section 1 du design, étapes 1 à 10, dans l'ordre :
  langue, système, autre installation, git, dossier, `./ely.sh install`, port (seulement après un clone neuf),
  `./ely.sh service`, attente de `/api/health` puis ouverture, message final (adresse, dossier, mise à jour,
  journal `data/ely.log`). Tout dans une fonction appelée sur la dernière ligne. Messages par une petite fonction
  `say fr en`. Port occupé : `(exec 3<>/dev/tcp/127.0.0.1/$p) 2>/dev/null` répond et `/api/health` non ; premier
  libre de `port+1` à `port+99`. `ELY_PORT` écrit dans `.env` (ligne remplacée ou ajoutée) dès qu'il diffère de la
  valeur du fichier. Jamais `sudo`.
- `ely.sh:40` : "→ fichier .env créé : choisissez le modèle dans le navigateur (ou ajoutez vos clés dans .env)."

- [ ] **Step 4: Relancer**

Run: `../../../.venv/bin/python -m pytest tests/test_install.py tests/test_launcher_port.py -q`
Expected: PASS ; puis `bash -n install.sh` sans erreur.

- [ ] **Step 5: Commit** `install.sh ely.sh tests/test_install.py` : "Installeur en une ligne pour Mac (et Linux)"

---

### Task 5: README, CHANGELOG, vérification complète, PR

**Files:**
- Modify: `README.fr.md` (section "Démarrage"), `README.md` (section "Getting started"), `CHANGELOG.md` ("Non publié")

- [ ] **Step 1: README** (français et anglais, mêmes contenus) selon la section 4 du design : la ligne
  `curl -fsSL https://raw.githubusercontent.com/franckolv-dev/ELY2/main/install.sh | bash` ; ouvrir Terminal
  (Cmd+Espace, "Terminal", Entrée) ; lien vers `install.sh` ; durée ; navigateur, compte, modèle ; "Ce qui reste
  manuel" (outils Apple, extension Chrome, client OAuth Google, HTTPS pour le téléphone, `codex login`) avec des liens
  vers les sections existantes ; installation manuelle gardée (avec la variante `./ely.sh service`) ; le paragraphe
  "Le port 8000 est déjà utilisé" mentionne que l'installeur choisit un autre port tout seul.
- [ ] **Step 2: CHANGELOG** : entrée sous "Non publié" (installeur, assistant, clé dans Réglages > Modèles).
- [ ] **Step 3: Suite complète** (après `mcp__sessions-paralleles__etat`)

Run: `../../../.venv/bin/python -m pytest -q` puis la même commande avec `ELY_BROWSER_EXECUTABLE` fixé.
Expected: tout passe ; un échec dans les fichiers d'une autre session est signalé, pas corrigé.

- [ ] **Step 4: Commit** `README.md README.fr.md CHANGELOG.md docs/superpowers/plans/2026-11-29-installation-rapide.md` :
  "Documentation : installation en une ligne et ce qui reste manuel"
- [ ] **Step 5: PR** vers `main` (`gh pr create`), corps terminé par la ligne d'attribution de Claude Code ;
  puis `get_status` / `bind_pr` des outils ccd_pr.
