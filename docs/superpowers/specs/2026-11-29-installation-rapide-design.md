# Installer et configurer Ely en quelques minutes (Mac d'abord)

## Intention

Le dépôt `franckolv-dev/ELY2` est public. NOD (n8n) s'installe avec un .dmg et se configure en une dizaine de
minutes ; Ely demande aujourd'hui un `git clone`, l'édition d'un `.env` de 47 variables, un redémarrage, puis
`./ely.sh service`. Cible : quelqu'un qui n'ouvre jamais le code, et qui ne sait peut-être même pas ce qu'est le
Terminal, fait tourner Ely sur son Mac en quelques minutes : une ligne à coller, puis tout se passe dans le navigateur.

## Objectifs

- Une seule ligne collée dans Terminal installe Ely, pose le démarrage automatique et ouvre Ely dans le navigateur.
- Au premier lancement, dans le navigateur : création du compte administrateur (existe déjà), puis choix du modèle
  sans jamais ouvrir `.env`.
- Une clé d'API ajoutée plus tard se saisit aussi dans l'interface (Réglages > Modèles).
- README (français et anglais) : démarrage réécrit pour ce parcours, et liste honnête de ce qui reste manuel.
- Tests de comportement pour l'installeur, la route serveur et la page.

## Non-objectifs

- Application .dmg signée : il faut un compte développeur Apple (99 $ par an) pour signer et notariser, et empaqueter
  Python, Chromium et les mises à jour. Chantier à part.
- Fichier `.command` à double-cliquer : testé sur macOS 27.2, un `.command` téléchargé est refusé par Gatekeeper
  (`spctl` : "rejected, no usable signature"). La personne verrait l'alerte "Apple ne peut pas vérifier que ce fichier
  est exempt de logiciels malveillants" et devrait passer par Réglages Système > Confidentialité et sécurité. Un script
  ne se notarise pas seul.
- Connexion OpenAI propre à Ely pour l'abonnement ChatGPT : ce serait se faire passer pour Codex. On garde l'import de
  la session Codex (`~/.codex/auth.json`), qui existe déjà.
- Client OAuth Google partagé, publication de l'extension sur le Chrome Web Store, HTTPS automatique pour le téléphone.
- Régler les 47 variables du `.env` depuis l'interface : seules les clés de modèle y passent.
- Windows natif. Linux et WSL2 : l'installeur y fonctionne (même `ely.sh`), sans être la priorité.

## Anti-objectifs (échec même si "ça marche")

- Une page qui écrit dans `.env` accessible depuis Internet ou par un compte non administrateur.
- Une clé enregistrée sans avoir été vérifiée : la personne croirait Ely prête alors qu'elle ne répondra pas.
- Un installeur qui écrase un dossier existant, ou le service d'une autre installation.
- Un installeur qui demande `sudo` ou un mot de passe.
- Une clé renvoyée au navigateur après enregistrement, écrite dans un journal ou placée dans une adresse.
- Un champ saisi qui injecte d'autres variables dans `.env` (retour à la ligne, `#`, guillemets).

## Contraintes

- Règles de `CLAUDE.md` : texte affiché via `t()` de `ely/web/js/i18n.js`, en français vouvoyé et en anglais ;
  secrets dans `.env` (relu par `config.reload_env`) ; tout ce qui configure Ely vérifie le compte et la machine
  locale ; toute correction avec un test de comportement.
- Une autre session modifie `ely/tools/__init__.py` et `ely/agent/` : ce chantier n'y touche pas.
- macOS refuse au service launchd l'accès à Documents, Bureau et Téléchargements (voir `service()` dans `ely.sh`) :
  Ely s'installe dans `~/Ely`.
- git est indispensable (`./ely.sh update` et l'auto-amélioration). Sur un Mac neuf, `git` est un leurre qui ouvre
  la fenêtre d'installation des outils de développement d'Apple (plusieurs minutes, une fenêtre à valider).
- `curl ... | bash` : l'entrée standard est le script lui-même, donc aucune question interactive.
- Le premier compte (administrateur) ne se crée que depuis la machine d'Ely (`register` et `from_this_machine` dans
  `ely/api/chat.py`) : l'installeur ouvre `http://localhost:<port>` sur ce Mac.
- L'abonnement Claude (`CLAUDE_CODE_OAUTH_TOKEN`) ne sert qu'à l'auto-amélioration, pas à l'agent principal : la page
  ne le propose pas.

## Approches

**Installeur**

| | Approche | Verdict |
|---|---|---|
| 1 | Une ligne `curl -fsSL .../install.sh \| bash` dans Terminal | **Choisie.** Rien à signer, lisible avant d'être lancée |
| 2 | Fichier `.command` à double-cliquer | Écartée : bloqué par Gatekeeper (testé), alerte plus inquiétante que le Terminal |
| 3 | Application .dmg comme NOD | Écartée pour l'instant : compte développeur Apple, empaquetage complet |

Franck a d'abord demandé le fichier à double-cliquer, pour les personnes qui ne connaissent pas Terminal ; après le
test Gatekeeper, il a choisi la ligne Terminal, accompagnée dans le README des trois gestes pour ouvrir Terminal.

Pour l'assistant, Franck a choisi "premier lancement seulement" plutôt que "à chaque fois qu'aucun modèle ne répond" :
sinon quelqu'un qui n'utilise que LM Studio verrait l'assistant à la place du chat chaque fois qu'Ely démarre avant
LM Studio (fréquent à l'ouverture de session).

**Page de premier lancement**

| | Approche | Verdict |
|---|---|---|
| A | Assistant affiché à l'administrateur après la création du compte, tant qu'aucun modèle n'a jamais répondu | **Choisie par Franck** |
| B | Bandeau dans le chat qui renvoie vers Réglages > Modèles enrichi | Écartée : le novice tombe sur un écran de réglages dense |
| C | Choisir le modèle avant de créer le compte | Écartée : écrire dans `.env` sans compte vérifié |

## Design

### 1. Installeur `install.sh` (racine du dépôt)

Commande publiée : `curl -fsSL https://raw.githubusercontent.com/franckolv-dev/ELY2/main/install.sh | bash`

Tout le script est dans une fonction appelée sur sa dernière ligne : un téléchargement coupé n'exécute rien.

1. **Langue** : français si `LC_ALL`, `LC_MESSAGES` ou `LANG` commence par `fr`, anglais sinon. Les messages de
   `./ely.sh`, qu'il appelle, restent en français (règle du serveur).
2. **Système** : macOS (priorité) ou Linux ; autre chose : message renvoyant au README (WSL2 pour Windows), arrêt.
3. **Autre installation d'Ely** (avant de toucher à quoi que ce soit) : si le service `fr.ely.agent` (Mac) ou
   `ely.service` (Linux) lance une autre copie d'Ely que `ELY_DIR`, ou si une Ely répond sur le port alors que
   `ELY_DIR` n'existe pas, l'installeur s'arrête et dit où est cette Ely et comment la mettre à jour
   (`<dossier>/ely.sh update`), ou comment la retirer avant d'installer (`<dossier>/ely.sh unservice`).
   *(Décision de Claude, relevée par la relecture : `./ely.sh service` remplacerait le service de l'autre copie, et
   les deux se disputeraient le port. C'est le cas du Mac de Franck, dont le service lance la copie de
   `~/Documents/projets/ELY2/ELY2`.)*
4. **git** : si `git --version` échoue, sur Mac : `xcode-select --install` (macOS ouvre sa fenêtre "Installer"),
   message qui explique quoi cliquer et que cela prend plusieurs minutes, puis attente jusqu'à ce que `git --version`
   réussisse (vérification toutes les 5 s, abandon après 30 min avec un message). Sur Linux : message demandant
   d'installer git avec le gestionnaire de paquets, arrêt.
5. **Dossier** : `ELY_DIR` (par défaut `$HOME/Ely`).
   - absent : `git clone https://github.com/franckolv-dev/ELY2.git "$ELY_DIR"` ;
   - présent et clone de `franckolv-dev/ELY2` (adresse du dépôt `origin`) : relancer l'installeur met Ely à jour
     (`./ely.sh update`) ;
   - présent et autre chose : arrêt, rien n'est touché, message proposant `ELY_DIR=... ` pour choisir un autre dossier.
6. **Installation** : `./ely.sh install` (uv, Python, dépendances, Chromium, `.env` copié de `.env.example`).
7. **Port** : si le port choisi (8000 par défaut) est occupé par un autre programme qu'Ely, l'installeur prend le
   premier port libre entre 8001 et 8099 et l'écrit (`ELY_PORT=`) dans `.env`. *(Décision de Claude : sur un Mac de
   développeur, 8000 est souvent pris, et la correction actuelle demande d'éditer `.env`.)*
8. **Démarrage automatique** : `./ely.sh service` (launchd sur Mac ; systemd sous Linux s'il est disponible, sinon
   message "lancez ~/Ely/ely.sh").
9. **Ouverture** : attente de `/api/health` (jusqu'à 120 s), puis `open http://localhost:<port>` (Mac) ou `xdg-open`
   s'il existe (Linux). Message final : l'adresse, le dossier, comment mettre à jour (relancer la même ligne ou
   `~/Ely/ely.sh update`), le journal (`~/Ely/data/ely.log`).
10. **Échec** : chaque étape qui échoue dit laquelle, pourquoi si on le sait, où lire le journal, et s'arrête.
   Jamais de `sudo`.

`ely.sh install` : le message "fichier .env créé : ajoutez vos clés d'API" devient une invitation à choisir le modèle
dans le navigateur.

### 2. Serveur

**Écriture d'une variable dans `.env`** (`ely/config.py`) : une fonction qui remplace la dernière ligne non commentée
`VAR=` (ou `export VAR=`) ou ajoute la ligne à la fin, en gardant le reste du fichier (commentaires, ordre) ; écriture
atomique (fichier temporaire puis remplacement) ; fichier créé s'il n'existe pas (Ely lancée par `python -m ely`),
avec les droits `600`. Puis `reload_env()`. Le chemin du `.env` devient remplaçable par les tests (aujourd'hui
`ROOT / ".env"` répété dans `config.py`).

**`GET /api/admin/setup`** (administrateur) : ce que l'assistant affiche.

```json
{
  "local": true,
  "done": false,
  "model": "",
  "lmstudio": {"reachable": false, "llms": 0},
  "chatgpt": {"connected": false, "codex_file": true},
  "providers": [{"name": "anthropic", "var": "ANTHROPIC_API_KEY", "set": false}, "..."]
}
```

`local` : `from_this_machine(request)`. `model` : modèle principal effectif (`registry.resolve("main")` après
`ensure_catalog`), vide si aucun. `done` : un modèle a déjà répondu au moins une fois, c'est-à-dire que la table `usage`
a une ligne (chaque appel réussi de `registry.complete` en écrit une, l'essai de `/api/admin/setup/test` compris).
*(Décision de Claude : pas de nouveau réglage à tenir à jour, et une installation existante qui a déjà servi est
reconnue sans migration.)*

**`POST /api/admin/setup/key`** `{provider, key}` (administrateur **et** `from_this_machine`, sinon 403) :

1. `provider` : `anthropic` ou un nom de `OPENAI_COMPAT_PROVIDERS`, sinon 400.
2. `key` sans espaces autour ; refusée (400, `.env` intact) si vide, si elle contient un espace, un caractère de
   contrôle, `#`, `'` ou `"`, ou dépasse 512 caractères.
3. Variable fixée dans l'environnement du shell (`_BOOT_ENV`) : 409, elle passerait avant `.env` et la clé ne servirait
   pas. Le message le dit.
4. **Vérification avant écriture** : un appel qui échoue vraiment sur une clé refusée, avec un délai de 15 s.
   Compatibles OpenAI : `OpenAICompatProvider(name, url, key).list_models()` (lève sur 401/403), `url` venant de
   `{NAME}_BASE_URL` ou de l'adresse par défaut, comme `openai_compat_keys`. Anthropic : **pas** `list_models`, qui
   avale les erreurs et renvoie une liste par défaut ; appeler directement l'API des modèles du client et distinguer
   une clé refusée. Clé refusée : 400 "clé refusée par <fournisseur>". Fournisseur injoignable : 502 "réessayez".
   Dans les deux cas, `.env` n'est pas touché.
5. Écriture dans `.env`, `registry.build_providers()`, `await registry.refresh()`.
6. Réponse : fournisseur, nombre de modèles, `registry.roles_view()`. Jamais la clé.

**`POST /api/admin/setup/test`** (administrateur) : une requête de quelques tokens au modèle principal
(`registry.complete`, rôle `main`). Réponse `{ok: true, model}` ou `{ok: false, error}` avec le message du
fournisseur (crédit insuffisant, quota...). *(Décision de Claude, relevée par la relecture : lister les modèles ne
coûte rien et accepte une clé valide sans crédit, cas courant d'un compte neuf ; "Ely est prête" ne s'affiche
qu'après une vraie réponse.)*

**Abonnement ChatGPT** : la route existante `POST /api/admin/chatgpt` (import de `~/.codex/auth.json`) sert telle
quelle. **LM Studio** : rien à écrire ; "Vérifier à nouveau" appelle la route existante
`POST /api/admin/models/refresh`.

### 3. Interface

Nouveau module `ely/web/js/onboarding.js` : composant `Onboarding` et formulaire `KeyForm` (réutilisé dans
Réglages > Modèles).

**Quand** (premier lancement seulement, choix de Franck) : après connexion, si le compte est administrateur, qu'aucun
modèle principal n'est disponible (le `noModel` existant d'`app.js`) et qu'aucun modèle n'a jamais répondu (`done` faux),
l'assistant remplace l'écran d'accueil du chat (barre latérale conservée). "Plus tard" le masque jusqu'au prochain
chargement de la page ; le bandeau "Aucun modèle" existant reste alors visible. Dès que l'essai réussit (voir "Prête"),
l'assistant disparaît, un message "Ely est prête" s'affiche et l'écran d'accueil revient.

Une fois `done` vrai, une panne (LM Studio pas encore lancé, clé expirée) n'affiche que le bandeau "Aucun modèle" ;
pour l'administrateur, son bouton rouvre l'assistant (au lieu de Réglages > Modèles), qui sert alors de dépannage.

```
Bienvenue, Franck. Choisissez le modèle qui fera réfléchir Ely.

  LM Studio : gratuit, sur ce Mac
    non détecté : installez LM Studio, téléchargez un modèle,
    onglet Développeur > Démarrer le serveur        [Vérifier à nouveau]

  Abonnement ChatGPT : sans payer au token
    session Codex trouvée sur ce Mac                [Importer]

  Clé d'API : facturée à l'usage par le fournisseur
    [Anthropic (recommandé) v] [************]       [Vérifier et enregistrer]
    Où trouver ma clé ?

                                                    Plus tard
```

- **LM Studio** : quatre états : non détecté (étapes ci-dessus) ; détecté sans modèle de conversation (en télécharger
  un : ceux que recommande le README, `google/gemma-4-26b-a4b` ou `qwen/qwen3.5-9b`) ; détecté avec un modèle que le
  choix automatique reconnaît (l'assistant ne s'affiche pas) ; détecté avec des modèles que le choix automatique ne
  reconnaît pas (`PREFS["main"]` de `registry.py` n'a pas de motif générique pour LM Studio) : l'assistant les liste,
  chacun avec "Utiliser", qui le fixe comme modèle principal par la route existante `PUT /api/admin/models`, et cite
  les modèles recommandés. Le registre n'est pas modifié : un petit modèle pris d'office ne saurait pas utiliser les
  outils. Mention qu'un modèle local mène moins bien les longues démarches (déjà dans le README).
- **Prête** : après une clé enregistrée, un import ChatGPT ou un modèle LM Studio choisi, la page appelle
  `POST /api/admin/setup/test`. Réponse obtenue : "Ely est prête", l'assistant disparaît. Sinon : le message du
  fournisseur s'affiche (la clé, valide, reste enregistrée : ajouter du crédit suffit) et l'assistant reste.
- **ChatGPT** : session Codex trouvée : bouton "Importer". Sinon : les étapes existantes (`gpt.step1`, `gpt.step2`)
  puis "Importer".
- **Clé d'API** : liste des fournisseurs, Anthropic en premier (choix automatique d'Ely : Claude Opus quand la clé
  existe) ; champ de type mot de passe ; lien "Où trouver ma clé ?" vers la page des clés des principaux fournisseurs.
  Erreur du serveur affichée sous le champ.
- **Administrateur connecté depuis une autre machine** (`local` faux) : le formulaire de clé est remplacé par "Pour des
  raisons de sécurité, la clé se saisit sur le Mac où tourne Ely (http://localhost:8000)". LM Studio et ChatGPT restent.
- **Compte non administrateur sans modèle** : le bandeau existant, dont le texte ne parle plus de `.env` mais renvoie à
  l'administrateur.
- **Réglages > Modèles** : `KeyForm` dans la rubrique "Fournisseurs" ; le texte d'aide (`models.providersHelp`) ne
  demande plus d'éditer `.env`.
- Tout texte via `t()`, en français vouvoyé et en anglais.

### 4. README (français et anglais) et CHANGELOG

Section Démarrage réécrite :

1. **Sur Mac** : ouvrir Terminal (Cmd+Espace, taper "Terminal", Entrée), coller la ligne, Entrée. Lien vers
   `install.sh` pour le lire avant. Ce que fait l'installeur, durée indicative (quelques minutes, plus si macOS installe
   ses outils de développement). Le navigateur s'ouvre : créer le compte administrateur, choisir le modèle.
2. **Ce qui reste manuel**, honnêtement :
   - les outils de développement d'Apple, si git manque (fenêtre de macOS à valider) ;
   - l'extension Chrome, en mode développeur (trois étapes) tant qu'elle n'est pas sur le Chrome Web Store ;
   - Google (Gmail, Agenda, Contacts) : un client OAuth propre à chaque installation ;
   - le téléphone : une adresse HTTPS (Tailscale) ;
   - l'abonnement ChatGPT : `codex login` sur le Mac avant l'import.
3. **Installation manuelle** (`git clone` puis `./ely.sh`), gardée pour Linux, WSL2 et les développeurs.

CHANGELOG : entrée sous "Non publié".

### 5. Tests de comportement

**Serveur** (`httpx.ASGITransport`, comme `tests/test_security.py`), avec un `.env` temporaire :

- clé : compte non administrateur 403 ; administrateur depuis une adresse distante 403 ; administrateur avec
  `X-Forwarded-For` 403 ; `.env` intact dans les trois cas ;
- clé refusée par le fournisseur (faux serveur compatible OpenAI qui répond 401, joint par `{NAME}_BASE_URL`) : 400,
  `.env` intact ;
- clé refusée par Anthropic : 400 (la vérification ne se laisse pas tromper par la liste par défaut) ;
- clé valide : la ligne `VAR=` vide est remplacée, commentaires et autres lignes intacts, le fournisseur est dans le
  registre, la réponse ne contient pas la clé ;
- clé avec retour à la ligne, espace ou `#` : 400, aucune variable ajoutée ;
- test : le faux fournisseur répond, `ok` vrai ; il renvoie une erreur de crédit, `ok` faux avec son message ;
- `.env` absent : créé avec la seule ligne, droits `600` ;
- état : sans modèle, `model` vide ; `local` vrai en local, faux derrière un proxy ; `done` faux sur une base neuve,
  vrai après un essai réussi.

**Installeur** (bash lancé par `subprocess`, `HOME` temporaire, faux `git`, `uname`, `open`, `xcode-select`, `curl`
et `ely.sh` en tête du `PATH` qui notent leurs appels) :

- dossier absent : clone dans `$HOME/Ely`, puis `install`, `service`, ouverture de `http://localhost:8000` ;
- dossier existant qui n'est pas Ely : arrêt, dossier intact, aucun appel ;
- service `fr.ely.agent` qui lance une autre copie d'Ely : arrêt avant tout clone, service intact ;
- clone d'Ely existant : `update` au lieu de `clone` ;
- git absent sur Mac : `xcode-select --install` appelé, attente, puis suite quand git répond (intervalle de
  vérification réduit par une variable d'environnement de test) ;
- port 8000 occupé par un autre programme : `ELY_PORT=8001` (premier libre) écrit dans `.env` et ouvert ;
- messages en français avec `LANG=fr_FR.UTF-8`, en anglais avec `LANG=en_US.UTF-8`.

**Interface** (Chromium réel, comme `tests/test_interface.py`, ignoré sans `ELY_BROWSER_EXECUTABLE`) :

- administrateur sans modèle : l'assistant s'affiche ; une clé acceptée (faux fournisseur) le fait disparaître ;
- administrateur sans modèle alors qu'un modèle a déjà répondu (ligne dans `usage`) : pas d'assistant, le bandeau
  s'affiche et son bouton ouvre l'assistant ;
- une clé refusée affiche l'erreur sous le champ, l'assistant reste ;
- une clé acceptée dont le test échoue (crédit) affiche le message du fournisseur, l'assistant reste.

## Laissé au constructeur

- Mise en page et styles de l'assistant, dans l'esprit de l'interface existante.
- Libellés exacts (dans les deux langues), ordre des fournisseurs après Anthropic.
- Adresses "Où trouver ma clé ?" : seulement celles vérifiées au moment de l'écrire ; sinon pas de lien.
- Placement exact des nouvelles routes (`ely/api/admin.py` ou module voisin), sans toucher à `ely/tools/__init__.py`
  ni à `ely/agent/`.
