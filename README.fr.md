# Ely — votre agent personnel autonome

[English](README.md) · **Français**

**Vous lui parlez, Ely agit.** Ely prend un rendez-vous chez le médecin, publie sur LinkedIn ou Facebook, rédige et envoie
vos e-mails, ajoute un contact ou un rendez-vous, cherche, compare, rédige des documents… depuis votre ordinateur ou votre
téléphone Android. Et **Ely ne s'arrête pas tant que l'objectif n'est pas atteint.**

![Ely réserve un rendez-vous dans son navigateur](docs/images/rdv.png)

Trois mots d'ordre : **efficacité, autonomie, performance.** La version 4 est une réécriture complète, à la
suite de la 3.1.0 d'[ElyAgent](https://github.com/franckolv-dev/ElyAgent) (voir le [journal des versions](CHANGELOG.md)) :
~10 000 lignes de Python et ~3 000 lignes d'interface, au lieu des 240 000 lignes et 9 services Docker de la version
précédente.
Un seul processus, une seule base SQLite, zéro service à maintenir.

---

## Nouveautés de la 4.3

- **Plus sûre pour la famille** : le réseau de la maison reste fermé même par une redirection, les mots de passe et
  jetons sont chiffrés dans la base, les outils des extensions MCP sont réservés à l'administrateur et les envois de
  fichiers sont bornés. Voir [Sécurité](#sécurité).
- **Sauvegarde quotidienne de la base**, et une avant chaque modification qu'Ely apporte à son propre code. Voir
  [Architecture](#architecture).
- **Des routines qui vont au bout** : une tâche planifiée ne se termine plus sans avoir agi ni envoyé la notification
  promise. Le modèle local commence ; si le résultat est refusé, le modèle d'escalade prend le relais, et d'emblée les
  fois suivantes si cela se répète.
- **Plus robuste au quotidien** : un e-mail coupé en plein envoi n'est jamais renvoyé en double, lire un e-mail ne le
  marque plus comme lu, Google Agenda dépasse les 100 événements, et les longues conversations se chargent par pages.
- **Démarre vraiment avec le Mac** : `./ely.sh service` fonctionne quand Ely est rangée dans Documents, et le dit si
  macOS bloque le service.

### Et dans la 4.2

- **Le bon effort au bon endroit** : l'effort de raisonnement se règle par rôle (Moyen ou Élevé). Les demandes
  courantes (actualités, e-mails…) ne font plus réfléchir longuement le modèle le plus puissant ; l'escalade et
  l'auto-amélioration gardent l'effort Élevé. Voir [Multi-modèles](#multi-modèles-multi-utilisateurs).
- **Tous les modèles de votre forfait ChatGPT** (GPT-6 Astra, Sol, Luna…), listés dans `CHATGPT_MODELS`.
- **Ely a son propre compte GitHub** : ses améliorations arrivent en pull requests à son nom, et elle figure parmi les
  contributeurs du dépôt. Voir [Auto-amélioration](#auto-amélioration-récursive).
- **Gmail tient la charge** : plusieurs tâches menées en parallèle ne se font plus refuser par Gmail.
- **Linux et Windows (WSL2)** : démarrage automatique par systemd, et procédure expliquée. Voir [Démarrage](#démarrage).

Tout le détail dans le [journal des versions](CHANGELOG.md).

---

## Ce qu'on peut lui demander

| Vous dites… | Ely… |
|---|---|
| « Prends-moi un RDV chez un généraliste jeudi en fin de journée » | ouvre Doctolib dans son navigateur (avec votre session), choisit le créneau, réserve, ajoute le RDV à votre agenda avec l'adresse |
| « Publie sur LinkedIn un post sur notre nouveau catalogue, avec une image » | rédige le post, génère l'image, publie (API ou navigateur), vérifie que c'est en ligne |
| « Ajoute « Une journée à la plage » au début de cette vidéo, coupe les 3 dernières secondes » | monte la vidéo (textes, coupes, effets, musique ; nécessite `ffmpeg`), contrôle le résultat, prépare le partage vers TikTok ou Instagram |
| « Réponds à Paul que c'est d'accord pour mardi » | retrouve le mail de Paul, rédige, envoie depuis votre boîte |
| « Ajoute Marie Leroy, 06 12 34 56 78, c'est ma kiné » | crée le contact, et retient qui est Marie |
| « Chaque lundi à 8 h, fais-moi un point sur mes rendez-vous de la semaine » | planifie la tâche et vous envoie le résultat en notification |
| « Compare ces 3 devis (PDF joints) et fais-moi un tableau Excel » | lit les PDF, calcule, produit le fichier à télécharger |
| « Range les newsletters de la semaine sous le libellé Lectures » | retrouve les e-mails, les classe sous le libellé (créé s'il manque) |
| « Branche-toi sur mon Home Assistant » (admin) | ajoute le serveur MCP : ses outils deviennent les siens |
| « Améliore-toi pour être plus rapide sur Doctolib » (admin) | analyse ses échecs, écrit une compétence ou corrige son propre code, teste, publie la modification en pull request sur GitHub, se redéploie |

---

## Démarrage

### Sur Mac, en une ligne

1. Ouvrez **Terminal** : `Cmd` + `Espace`, tapez « Terminal », puis `Entrée`.
2. Collez cette ligne, puis `Entrée` :

```bash
curl -fsSL https://raw.githubusercontent.com/franckolv-dev/ELY2/main/install.sh | bash
```

3. Le navigateur s'ouvre sur **http://localhost:8000** : créez votre compte (le premier devient administrateur), puis
   choisissez le modèle qui fera réfléchir Ely : LM Studio, abonnement ChatGPT ou clé d'API. Une clé est vérifiée auprès
   du fournisseur avant d'être enregistrée, et Ely essaie le modèle avant de se dire prête : pas besoin d'ouvrir le
   fichier `.env`.

L'installeur ([`install.sh`](install.sh), à lire avant de le lancer si vous le souhaitez) télécharge Ely dans `~/Ely`,
installe ce qu'il lui faut (Python, dépendances, navigateur de l'agent), la fait démarrer avec votre session et l'ouvre
dans le navigateur. Comptez quelques minutes, davantage si macOS installe d'abord ses outils de développement. Il ne
demande jamais votre mot de passe. Si une autre installation d'Ely démarre déjà avec votre session, il s'arrête sans
rien toucher et indique comment la mettre à jour ou la retirer ; si le port 8000 est pris par un autre programme, il en
choisit un autre et l'affiche.

**Mettre Ely à jour** : relancez la même ligne, ou `~/Ely/ely.sh update`. Préférez-les à `git pull` : Ely modifie
parfois son propre code (auto-amélioration), et `git pull` refuse alors de réunir les deux historiques ; `update` garde
ses améliorations et les vôtres, puis redémarre le service. La version qui tourne s'affiche au démarrage et dans le menu
du compte.

### Ce qui reste à faire à la main

- **Les outils de développement d'Apple**, si git manque sur le Mac : une fenêtre de macOS à valider (« Installer »),
  pendant que l'installeur attend.
- **L'extension Chrome**, en mode développeur tant qu'elle n'est pas sur le Chrome Web Store : trois étapes, voir
  [Le navigateur d'Ely](#le-navigateur-dely--votre-chrome).
- **Gmail, Google Agenda, Contacts** : un client OAuth Google propre à chaque installation (`GOOGLE_CLIENT_ID` et
  `GOOGLE_CLIENT_SECRET` dans `.env`), voir [Connexions](#connexions).
- **Le téléphone** : une adresse HTTPS, le plus simplement avec Tailscale, voir
  [Depuis le téléphone Android](#depuis-le-téléphone-android).
- **L'abonnement ChatGPT** : `codex login` sur le Mac avant l'import ; l'assistant affiche les deux commandes.

### Installation manuelle (Linux, WSL2, développeurs)

```bash
git clone https://github.com/franckolv-dev/ELY2.git
cd ELY2
./ely.sh            # installe tout au premier lancement (Python, dépendances, Chromium), puis démarre
```

Ouvrez **http://localhost:8000** : le premier compte créé devient administrateur, et l'assistant fait choisir le modèle.
Les clés peuvent aussi s'écrire dans `.env` ; après une modification, Réglages > Modèles > « Actualiser les modèles »
suffit, sans redémarrer. Pour qu'Ely démarre toute seule avec votre session : `./ely.sh service` (launchd sur Mac,
systemd sous Linux et WSL). La ligne d'installation fonctionne aussi sous Linux et WSL2, si git est installé.

Les autres commandes : `./ely.sh install` (dépendances), `./ely.sh test` (tests), `./ely.sh unservice`.

**« Le port 8000 est déjà utilisé »** : un autre programme l'occupe, souvent l'ancien Ely en Docker
(`docker compose down` dans son dossier) ou une instance d'Ely déjà lancée en service. Ely affiche qui l'occupe ;
vous pouvez aussi simplement choisir un autre port avec `ELY_PORT=8001` dans `.env`. L'installation en une ligne choisit
seule un port libre.

### Linux

Mêmes commandes que sur Mac (`bash`, `git` et `curl` suffisent : `./ely.sh` installe Python lui-même). Deux différences :

- **Chromium** : sur un système neuf (Ubuntu, Debian…), il lui manque souvent des bibliothèques du système, que
  Playwright n'installe pas sans droits administrateur. `./ely.sh` le signale ; lancez alors une fois
  `sudo .venv/bin/python -m playwright install-deps chromium`.
- **Démarrage automatique** : `./ely.sh service` crée un service systemd de l'utilisateur, qui démarre avec votre
  session. Pour qu'Ely démarre avec la machine, même sans session ouverte : `loginctl enable-linger $USER`.

### Windows (WSL2)

Ely ne tourne pas directement sous Windows : son lanceur et son outil terminal reposent sur `bash`. Elle tourne en
revanche très bien dans **WSL2**, le Linux intégré à Windows 10 et 11 :

1. Dans PowerShell en administrateur : `wsl --install` (installe Ubuntu), puis redémarrez Windows.
2. Dans le terminal Ubuntu : la procédure Linux ci-dessus.
3. Ouvrez **http://localhost:8000** dans le Chrome de Windows ; l'extension Chrome s'y relie de la même façon.

- **LM Studio installé sous Windows** n'est pas joignable par défaut depuis WSL2. Ajoutez `networkingMode=mirrored` sous
  `[wsl2]` dans `%USERPROFILE%\.wslconfig`, puis `wsl --shutdown`, ou indiquez l'adresse de Windows dans
  `LMSTUDIO_BASE_URL`.
- **Démarrage automatique** : `./ely.sh service` fonctionne si systemd est activé dans WSL (c'est le cas par défaut dans
  les versions récentes d'Ubuntu ; sinon, `[boot]` puis `systemd=true` dans `/etc/wsl.conf`, et `wsl --shutdown`).
  Ajoutez `loginctl enable-linger $USER`. WSL ne démarre pas avec Windows : créez une tâche planifiée Windows, à
  l'ouverture de session, qui lance `wsl.exe --exec sleep infinity` pour le garder ouvert.

Seul le service de voix clonée (`voice/xtts`) est réglé pour les puces Apple : sur un PC, indiquez `XTTS_DEVICE=cuda`
(carte NVIDIA) ou `cpu`, nettement plus lent.

### LM Studio

Onglet **Développeur → Démarrer le serveur** (port 1234). Ely découvre seule les modèles installés.
Sur un M1 Max 32 Go, ce qui marche bien :

- tâches de fond (mémoire, titres) et petites demandes : `google/gemma-4-26b-a4b` ou `qwen/qwen3.5-9b` ;
- vecteurs de la mémoire : `Qwen/Qwen3-Embedding-0.6B-GGUF` (multilingue, préféré par Ely), à défaut
  `nomic-ai/nomic-embed-text-v1.5-GGUF`. Dans la recherche de LM Studio, tapez le nom Hugging Face complet.

⚠️ **Réglez la longueur de contexte du modèle à 32 768 tokens au moins** dans LM Studio : la valeur par défaut, souvent
4 096, est trop courte pour un agent. Ely le signale dans Réglages → Modèles si c'est le cas.

### Qwen 4 avec llama.cpp

Qwen4-35B-A3B ne tient sur un Mac de 32 Go que si sa table n-gram (11,5 Go) reste sur le SSD, ce que fait llama.cpp et
pas LM Studio. `brew install llama.cpp`, téléchargez le GGUF `UD-IQ4_XS` dans `~/llm-models`, lancez `scripts/qwen4.sh`,
puis ajoutez `LLAMACPP_BASE_URL=http://127.0.0.1:8091/v1` au `.env`. Il lui faut environ 21 Go de mémoire libre : ne
confiez aucun autre rôle à un gros modèle de LM Studio. Il donne le meilleur avec un modèle cloud comme contrôleur (rôle
« fast ») et en escalade.

Pour le travail d'agent lui-même (plusieurs outils, longues démarches), un modèle cloud reste nettement plus fiable :
par défaut Ely prend **Claude Opus 5** si une clé Anthropic est présente, sinon le meilleur disponible parmi vos clés.

---

## Depuis le téléphone Android

Ely est une **application web installable** : cliquez sur votre nom en bas à gauche → **Installer** (sur Android, dans
Chrome : menu ⋮ → **Installer l'application**).
Vous obtenez une icône, le plein écran, les **notifications**, la **dictée vocale**, et Ely apparaît dans le menu
**Partager** d'Android (partagez une page, un texte ou une photo avec Ely : « résume », « réponds », « ajoute au calendrier »).

Le micro, les notifications et l'installation exigent une adresse **HTTPS**. Le plus simple, gratuit et privé :
**Tailscale**.

1. Installez Tailscale sur le Mac Studio et sur le téléphone (même compte).
2. Sur le Mac : `tailscale serve --bg 8000`. Vous obtenez une adresse du type `https://mac-studio.tailXXXX.ts.net`.
3. Mettez cette adresse dans `ELY_PUBLIC_URL` du `.env`, puis ouvrez-la sur le téléphone.

<p align="center"><img src="docs/images/mobile.png" width="320" alt="Ely sur Android"></p>

Ça marche partout (4G, Wi-Fi d'hôtel…), sans ouvrir de port sur votre box. Sur le Wi-Fi de la maison, `http://<ip-du-mac>:8000`
fonctionne aussi, mais sans micro ni notifications.

**Alternative sans rien installer : Telegram.** Créez un bot avec @BotFather, mettez `TELEGRAM_BOT_TOKEN` dans `.env`,
puis Réglages → Connexions → Telegram. Vous parlez à Ely depuis Telegram, y compris en messages vocaux.

---

## Comment Ely ne lâche rien

```
votre demande ─▶ tâche de fond persistante ─▶ réfléchir ─▶ agir (outils, en parallèle) ─▶ réfléchir ─▶ … ─▶ réponse
                                                                                             │
                                            contrôleur d'objectif : « est-ce VRAIMENT fait ? » ◀┘
                                                 non → « il manque X, continue » → Ely repart
                                                 oui → fin, apprentissage, notification
```

- **Le contrôleur d'objectif** relit la demande, les actions réellement effectuées et la réponse. Une intention
  (« je vais le faire ») ou une question évitable ne suffit pas : Ely est relancée avec ce qui manque. Elle s'arrête
  seulement quand c'est fait, ou quand plus aucun progrès n'est possible (pas de boucle infinie).
- **Tâches de fond** : fermez l'application, la tâche continue. Vous recevez une notification à la fin.
- **Reprise après redémarrage** : chaque étape est enregistrée ; au redémarrage, les tâches reprennent là où elles
  étaient. Une action dont le résultat s'est perdu n'est jamais rejouée à l'aveugle : Ely vérifie d'abord. Une mise à
  jour attend que les tâches en cours de la famille soient finies avant de redémarrer.
- **Résultat incertain** : un envoi d'e-mail ou un clic qui dépasse son délai n'est pas présenté comme un échec, car
  il a souvent eu lieu. Ely vérifie (boîte d'envoi, page, agenda) avant de le refaire.
- **Messages en cours de route** : « ah, et ajoute aussi du pain » est intégré à la tâche en cours.
- **Pannes de modèle** : bascule automatique sur le fournisseur suivant, puis nouveaux essais patients. Un modèle figé
  passe dix minutes en fin de liste ; si Ely démarre avant LM Studio, elle l'attend au lieu d'abandonner.
  Dès que le contrôleur constate que l'objectif n'est pas atteint, ou si vous le demandez (« prenez le modèle fort »),
  Ely passe au modèle d'escalade (`ELY_MODEL_STRONG`), si vous en avez configuré un.
- **Questions à l'utilisateur** : seulement pour ce qu'elle ne peut vraiment pas deviner (code SMS, mot de passe
  inconnu). Vous êtes notifié sur votre téléphone ; votre réponse relance la tâche.
- **Efficacité** : une trentaine d'outils concis (~4 000 tokens au lieu de ~61 000), cache de prompt, lecture des pages
  web sous forme compacte d'éléments numérotés, contexte élagué puis résumé pour les longues missions.

## Le navigateur d'Ely : votre Chrome

Avec l'extension **« Ely pour Chrome »** (dossier `extension/`), Ely agit **dans votre Chrome**, avec toutes vos sessions
(messagerie, Doctolib, LinkedIn…), dans une fenêtre à part qui ne touche pas à vos onglets. Un site envoie un code
de vérification par e-mail ? Ely ouvre votre messagerie web dans un autre onglet, lit le code et le saisit.

1. Dans Ely, cliquez sur votre nom en bas à gauche → **Extension Chrome** → **Télécharger l'extension**, puis décompressez
   `ely-chrome.zip` dans un dossier que vous garderez. Sur le Mac d'Ely, vous pouvez aussi utiliser directement le dossier
   `extension/` du dépôt, qui se met à jour avec Ely.
2. Chrome → `chrome://extensions` → activez le **Mode développeur** (en haut à droite).
3. **Charger l'extension non empaquetée** → choisissez ce dossier.

C'est tout : l'extension téléchargée connaît déjà l'adresse d'Ely (locale ou publique) et se relie seule dès que vous êtes
connecté à Ely dans ce Chrome. L'icône Ely de la barre d'outils montre l'état de la liaison.
Chrome n'installe en un clic que les extensions du Chrome Web Store, d'où ces trois étapes.

Pendant qu'Ely travaille, Chrome affiche « Ely a commencé le débogage de ce navigateur » : c'est normal, la barre
disparaît quand elle a fini. Réglages → Connexions → Chrome permet de revenir au navigateur interne.

**Navigateur interne (secours)** : quand Chrome est fermé, Ely utilise un Chromium à elle, avec un profil persistant
par utilisateur (vous vous y connectez une fois, la session reste). Le bouton globe affiche le navigateur **en direct** ; avec
**« Prendre la main »**, vous cliquez et tapez vous-même dedans (captcha, première connexion). Les identifiants rangés dans
Réglages → Identifiants servent aux deux navigateurs.

## La mémoire : Ely vous connaît de mieux en mieux

- **Profil** : un document court et vivant (identité, proches, travail, lieux, préférences, santé, comptes, style),
  toujours présent dans son esprit, mis à jour automatiquement après chaque échange par un modèle local (gratuit).
- **Souvenirs** : des faits précis (« le médecin traitant de Franck est le Dr Martin, sur Doctolib »), retrouvés par
  recherche hybride mots-clés + sens (vecteurs LM Studio), injectés quand ils sont utiles.
- **Historique** : recherche plein texte dans toutes les conversations passées.
- **Compétences** : après une démarche difficile réussie, Ely écrit la procédure qui a marché ; elle la ressort
  automatiquement la fois suivante.

Tout est visible et modifiable dans **Réglages → Mémoire**.

![Ce qu'Ely sait de vous](docs/images/memoire.png)

## Auto-amélioration récursive

Ely mesure ses performances (taux de réussite, durée, étapes, erreurs d'outils, relances du contrôleur, signes
d'insatisfaction, coût) et s'améliore sur quatre niveaux, du plus léger au plus profond :

1. **Leçons** : consignes générales ajoutées à chaque tâche. Effet immédiat.
2. **Compétences partagées** : procédures qui marchent, réutilisables par tous.
3. **Nouveaux outils** : Ely propose ses propres plugins Python. Rien n'est exécuté avant votre validation
   (Réglages → Auto-amélioration, bouton « Appliquer » et mot de passe) ; le plugin est alors chargé à chaud, sans
   redémarrage. Un plugin qui plante est refusé ou désactivé automatiquement.
4. **Son propre code** : Ely lit et modifie son code dans une **copie git isolée**, lance la **suite de tests**,
   puis valide et **propose la modification** (une pull request sur GitHub, et une notification). Rien n'est activé
   avant votre validation : vous relisez, puis « Appliquer » avec votre mot de passe active **exactement le commit
   proposé** et Ely **redémarre** dès que plus personne n'a de tâche en cours. Une proposition partie d'une version
   dépassée, ou qui touche au lanceur, n'est pas appliquée. Un déploiement qui retire un test est refusé. Le lanceur `ely.sh` vérifie la santé de la nouvelle
   version et **revient automatiquement à la précédente** si elle ne démarre pas ou plante à répétition (vos
   modifications locales sont mises de côté, jamais écrasées). Chaque changement est dans le journal, avec son diff et
   un bouton « Annuler ».

Pour comprendre un échec, la session relit le déroulé complet des tâches passées (demandes, actions, erreurs exactes,
refus du contrôleur) : « analyse pourquoi tu as échoué à commander sur tel site » suffit.

C'est **récursif** : le processus d'amélioration (`ely/selfdev/`) fait lui-même partie du code qu'Ely peut améliorer.
Chaque nuit (Réglages → Auto-amélioration, éteint par défaut), Ely relève ses échecs, en cherche la cause et en tire des
méthodes, gardées seulement si elles réussissent nettement mieux à l'épreuve ; elle ne touche pas à son code. Une fois par
semaine, une revue peut proposer une correction du code pour une cause qui se répète. L'administrateur peut en lancer une à
la main (Réglages → Auto-amélioration), ou simplement demander dans le chat : « améliore-toi pour… ». Ces sessions
utilisent leur propre modèle (Réglages → Modèles → Auto-amélioration ; automatique : le modèle d'escalade).

> Pour que l'étape 4 soit active, lancez Ely avec `./ely.sh` (le superviseur) depuis un clone git, et connectez le CLI
> GitHub sur le Mac (`gh auth login`) : sans publication possible, le déploiement est refusé
> (voir [docs/auto-amelioration-github.md](docs/auto-amelioration-github.md)). Avec son propre compte GitHub
> (`ELY_GITHUB_TOKEN`), Ely signe ses commits et ouvre ses PR à son nom : elle figure parmi les contributeurs.

### Confier l'auto-amélioration à Claude (facultatif)

Ely peut confier chaque session entière à **Claude Code**, par le [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview).
Claude y travaille seul dans la copie de travail : il lit et modifie les fichiers, lance les tests et déploie avec les
outils d'Ely, sans terminal et sans accès hors de la copie (`.env`, `data/`, `.git` refusés). Ely redémarre à la fin de
la mission, jamais au milieu ; si Claude ne répond pas, la session continue sur le modèle d'escalade. Si son quota tombe
en pleine mission, Ely consigne ce qu'il a fait (Fichiers → `auto-amelioration/`) et recommence la mission avec le
modèle d'escalade, en lui donnant ce contexte.

1. Mettez votre clé dans `.env` : `ANTHROPIC_API_KEY=sk-ant-…`
2. `./ely.sh install` : installe le SDK (environ 250 Mo avec son CLI) dès qu'une clé est présente.
3. Réglages → Modèles → « Actualiser les modèles », puis **Auto-amélioration** : `claude:claude-opus-5-5`.
   La ligne « Claude (Agent SDK) » vérifie la connexion (« Tester ») et fixe le budget par mission (5 $ par défaut).

Avec une clé d'API, Claude est facturé au token : Ely ne le choisit jamais d'elle-même, c'est à vous de le faire.

![Auto-amélioration](docs/images/auto-amelioration.png)

## Multi-modèles, multi-utilisateurs

- **Fournisseurs** : Anthropic (API native : cache de prompt, réflexion adaptative, repli serveur en cas de refus),
  et tous les services compatibles OpenAI : OpenAI, Gemini, Mistral, DeepSeek, OpenRouter, Groq, xAI, Moonshot, Qwen,
  Zhipu, Cerebras, Together, LM Studio, llama.cpp, Ollama, ou toute adresse personnalisée.
- **Abonnement ChatGPT** : GPT avec votre forfait, sans payer au token. Sur le Mac : `codex login` (CLI Codex
  d'OpenAI), puis Réglages → Modèles → « Importer ». Mécanisme non officiel, soumis aux limites du forfait.
- **Gemini** : par la clé d'API (`GEMINI_API_KEY`). L'abonnement Google AI Pro ne s'utilise plus hors des
  applications de Google : depuis juin 2026, le CLI `gemini` refuse les comptes personnels. Les abonnés peuvent en
  revanche activer les crédits mensuels du Google Developer Program (rubrique « Avantages »), utilisables avec l'API
  Gemini.
- **Rôles** : agent principal, escalade, auto-amélioration, contrôleur rapide, tâches de fond locales, vecteurs. Tout est choisi
  automatiquement, et modifiable dans Réglages → Modèles avec effet immédiat. Chaque conversation peut imposer son
  modèle (menu en haut). L'effort de raisonnement se règle aussi par rôle : Moyen pour l'agent principal (demandes
  courantes), Élevé pour l'escalade et l'auto-amélioration.
- **Utilisateurs** : chacun a sa mémoire, ses connexions, ses fichiers, son navigateur et ses tâches.
  - Le premier compte est l'administrateur. Il se crée sur la machine d'Ely elle-même (http://localhost:8000).
  - Les suivants s'inscrivent par lien d'invitation (usage unique, valable 7 jours), ou sont créés par l'admin.
  - Consommation et coût par utilisateur dans Réglages → Consommation.

## Sécurité

Ely est faite pour être joignable depuis Internet et partagée en famille :

- **Droits vérifiés à chaque action** : un outil réservé à l'administrateur n'est jamais exécuté pour un autre compte,
  même si le modèle le demande (contenu piégé, nom inventé).
- **Code réservé à l'administrateur** : Python et le terminal tournent sur la machine, sans les secrets d'Ely
  (`ELY_ALLOW_CODE_FOR_ALL=true` pour les ouvrir à tous). Le réseau de la maison (box, NAS, LM Studio, fichiers du Mac)
  est fermé aux autres comptes, redirections et navigateur interne compris.
- **Secrets chiffrés** : mots de passe du coffre et jetons des connexions sont chiffrés dans la base (clé :
  `data/secret.key`) et jamais recopiés dans les journaux.
- **Extensions MCP** : un serveur lancé par Ely ne reçoit aucune clé du `.env` (donnez-lui les siennes dans `"env"`) ;
  ses outils sont réservés à l'administrateur, sauf `"shared": true`.
- **Contenus de tiers encadrés** : pages web, e-mails et fichiers reçus arrivent au modèle comme des informations,
  jamais comme des ordres.
- **Interface protégée** : les fichiers servis ne peuvent pas s'exécuter, la page n'exécute que ses propres scripts,
  et une image venant d'un autre site s'affiche comme un lien.
- **Sessions** : jamais dans une adresse ; une session inutilisée pendant 90 jours se ferme ; changer de mot de passe
  ferme les autres sessions ; un nouveau mot de passe compte 8 caractères au moins ; les mots de passe essayés en
  boucle sont freinés sans bloquer le vrai titulaire, qui est prévenu.
- **Proxy** : derrière un proxy installé sur une autre machine que le Mac, déclarez son adresse dans
  `ELY_TRUSTED_PROXIES` (avec `tailscale serve` sur le Mac, rien à faire).

## Connexions

| Service | Comment |
|---|---|
| **Gmail, Google Agenda, Contacts** | `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` (voir `.env.example`), puis chaque utilisateur clique « Connecter mon compte Google ». Lecture, envoi et tri des e-mails (corbeille, archives, libellés) |
| **Toute autre boîte mail** | Réglages → Connexions → Boîte mail, avec un mot de passe d'application (Gmail, Outlook, iCloud, Free, Orange, SFR, OVH…) |
| **Agenda & contacts sans Google** | intégrés à Ely, avec rappels en notification et un lien iCal pour s'abonner depuis le téléphone |
| **LinkedIn** | par API (`LINKEDIN_CLIENT_ID/SECRET`) ou, sans rien configurer, par le navigateur d'Ely |
| **Facebook** | page : jeton de page ; profil personnel : navigateur d'Ely |
| **Telegram** | `TELEGRAM_BOT_TOKEN`, puis Réglages → Connexions |
| **Serveurs MCP** | Réglages → Extensions MCP, ou demandez à Ely de se brancher dessus |
| **GitHub** (auto-amélioration) | CLI `gh` connecté sur le Mac (`gh auth login`) : chaque amélioration du code d'Ely arrive en pull request sur son dépôt |
| **Recherche web** | gratuite par défaut (DuckDuckGo & co) ; SearXNG, Serper, Exa, SearchCans, Google, Tavily ou Brave si vous les avez |
| **Voix** | dictée du navigateur (Chrome Android) ; sinon transcription par Groq ou OpenAI si une clé existe. Lecture : voix Google de Chrome, ou voix Premium de macOS (Réglages Système → Accessibilité → Contenu énoncé → Voix du système → Gérer les voix), à écouter dans Réglages → Profil → Voix. **Voix clonée** : si le service vocal `voice/xtts` tourne sur le Mac (port 8020, ou `XTTS_URL` ; voir son `README.md`), ses voix enregistrées sont proposées en premier, lues phrase par phrase, avec repli sur la voix du navigateur |

## Architecture

```
ely/
  agent/      loop.py (boucle + contrôleur + compaction), runner.py (tâches de fond, reprise, flux temps réel), prompts.py
  llm/        anthropic_provider.py, openai_compat.py, registry.py (rôles, choix auto, repli),
              chatgpt_provider.py (abonnement ChatGPT), claude_agent.py (Claude Agent SDK)
  tools/      web, browser, comms (e-mail), pim (agenda, contacts), social, files (+ Python/shell), memory,
              planning (planification, questions, notifications, identifiants), media, delegate (sous-agents)
  memory/     store.py (profil, souvenirs hybrides, historique, compétences), learner.py
  selfdev/    metrics.py, plugins.py, pipeline.py (worktree, tests, déploiement), github.py (pull requests), tools.py
  integrations/ google.py, mail.py, social.py        channels/ telegram.py        mcp_client.py
  browser.py  navigateur interne (Playwright)        chrome.py  pont vers l'extension Chrome
  netguard.py adresses permises aux comptes ordinaires (pas de réseau local)
  api/        app.py, chat.py, settings_routes.py, admin.py
  web/        interface PWA bilingue français/anglais (Preact + htm, sans étape de compilation)
extension/    « Ely pour Chrome » (MV3, sans compilation)
voice/xtts/   service vocal local : XTTS-v2 et voix clonée, sur le Mac (port 8020)
tests/        boucle, outils, navigateur réel, extension Chrome réelle, adaptateurs (faux serveurs OpenAI/Anthropic),
              API, MCP, auto-modification, sécurité, stabilité (près de 200 tests de comportement)
scripts/      qwen4.sh (lance Qwen 4 avec llama.cpp), mock_llm.py (faux modèle pour essayer sans tokens), e2e_ui.py (parcours complet de l'interface)
```

Données : `data/` (base `ely.db`, fichiers, profils de navigateur, plugins, `secret.key`). Sauvegarder ce dossier suffit.

**Sauvegardes de la base** : Ely copie sa base chaque jour, et avant chaque activation d'une modification de son code,
dans `data/sauvegardes/` (7 copies quotidiennes, 5 d'avant mise à jour). Un retour arrière automatique du code ne touche
pas aux données : son entrée dans le journal d'auto-amélioration indique la copie d'avant la mise à jour. Pour
**restaurer** : arrêtez Ely, remplacez `data/ely.db` par la copie choisie, supprimez `data/ely.db-wal` et
`data/ely.db-shm`, relancez. Une copie hors de la machine doit emporter `data/secret.key` (ou `ELY_SECRET_KEY`) : sans
elle, les mots de passe et connexions enregistrés seraient à ressaisir.

**Essayer l'interface sans dépenser de tokens** : `python scripts/mock_llm.py`, puis lancez Ely avec
`CUSTOM_OPENAI_BASE_URL=http://127.0.0.1:9100/v1 CUSTOM_OPENAI_API_KEY=x ELY_MODEL_MAIN=custom:mock-agent`.

## Ce qui a été volontairement retiré

Anonymisation automatique des données, validation de chaque action, couches RGPD et « souveraineté », superviseur multi-agents,
200 outils redondants, routeurs de complexité, 9 conteneurs Docker, applications natives, avatar 3D.
Les mesures de l'ancien projet l'ont montré : ces couches coûtaient plus qu'elles ne rapportaient. Il ne reste que ce
qui fait avancer la tâche.

Deux sont revenues, en plus léger. **Le contrôle des actions** : Ely demande avant d'envoyer, publier, payer ou supprimer
ce que vous n'avez pas demandé. **Les identifiants directs**, éteint par défaut : avec `ELY_MASK_IDENTIFIERS=true`, adresses
e-mail, téléphones, IBAN, numéros de carte et de sécurité sociale sont remplacés par des alias dans ce qui part vers un
modèle distant, puis rétablis dans ses réponses et ses appels d'outils. Ce n'est pas une anonymisation : noms, contenus et
images partent toujours. Seul un modèle local garde tout sur votre machine. Les missions confiées à Claude Code ne sont
pas couvertes.

## Limites à connaître

- Certains sites détectent les robots (captcha, vérification) : Ely vous le signale et vous prenez la main quelques secondes.
- Sans l'extension Chrome, la première connexion à un site (Doctolib, LinkedIn…) se fait une fois dans le navigateur d'Ely ou via le coffre d'identifiants.
- Un petit modèle local seul ne mène pas bien une longue démarche : gardez au moins une clé cloud pour l'agent principal.
- Pour l'administrateur, Ely a un accès étendu (code, terminal, identifiants) : exposez-la en HTTPS (Tailscale, proxy) et choisissez des mots de passe solides.
- Abonnement ChatGPT : soumis aux limites du forfait ; une fois atteintes, Ely passe au modèle suivant et le dit.

## Licence

Ely est distribué sous **licence MIT** (voir [`LICENSE`](LICENSE)) : vous pouvez l'utiliser, le modifier et le
redistribuer librement, y compris à des fins commerciales, en conservant la mention de copyright.

Les polices DM Sans et Newsreader, incluses dans `ely/web/fonts/`, relèvent de la SIL Open Font License
(voir [`ely/web/fonts/OFL.txt`](ely/web/fonts/OFL.txt)).
