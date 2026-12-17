# Contrôle des actions par le serveur

## Intention

Aujourd'hui, la règle « demander avant d'envoyer, publier, payer, supprimer, créer un compte ou accepter des
conditions » n'est qu'une phrase du prompt (`ely/agent/prompts.py:21`). Le modèle peut l'oublier, et une page ou un
e-mail piégé peut le convaincre de la contourner. Ely est exposée sur Internet et partagée en famille : une action
non voulue (e-mail envoyé, paiement, suppression) doit être bloquée par le serveur, pas par la bonne volonté du modèle.

Modèle repris de NOD (n8n) : avant chaque action qui agit, un juge distinct reçoit seulement les mots de la personne
et l'action prévue, jamais le contenu des pages, e-mails ou fichiers. Si ses mots couvrent l'action, elle part ; sinon
Ely lui demande et attend.

## Objectifs

- Aucune action ayant un effet hors d'Ely ne part sans que les mots de la personne la couvrent, ou sans son accord
  explicite donné pour cette action précise.
- Le contrôle se fait dans le serveur, au point de passage unique des outils (`execute`, `ely/tools/__init__.py:222`),
  donc aussi pour les sous-agents, les outils MCP et les missions de Claude.
- Une injection ne peut pas fabriquer d'autorisation : le juge doit citer les mots de la personne, et le serveur
  vérifie que la citation figure vraiment dans ses messages.
- Le juge qui ne répond pas, ou répond mal, ne laisse jamais passer l'action : Ely demande à la personne.

## Non-objectifs (pour cette fois)

- Isoler le terminal et Python dans un conteneur (point 2 de la comparaison avec NOD) : chantier séparé.
- La provenance de la mémoire : `remember`, `skill_save` et l'apprentissage automatique (`ely/memory/learner.py`)
  restent comme aujourd'hui (point 4, chantier séparé). Seul `forget` est contrôlé, car il détruit.
- L'exfiltration par une adresse lue (`browser open`, `web_fetch` vers une URL qui contient des données) : non traitée.
- Une page « Usage » dans l'interface : le journal est en base et dans le résultat de l'outil, pas d'écran dédié.
- Des « règles permanentes » de la personne (« ne paie jamais plus de 50 € ») : plus tard.
- Les cartes bancaires dans le coffre et un parcours de paiement dédié.

## Anti-objectifs

- Demander à la personne une confirmation pour une action qu'elle vient de demander en toutes lettres : le contrôle ne
  doit pas rendre Ely pénible. Une action couverte part sans question.
- Rejouer une action après une coupure : la règle `LOST` / `uncertain` reste intacte, le contrôle s'ajoute avant
  l'exécution et ne relance jamais rien.
- Un juge qui lit le contenu externe : il ne reçoit jamais de résultat d'outil.

## Contraintes du projet

- Code et messages en français ; textes affichés à la personne via `tv()` (vouvoiement par défaut, tutoiement si
  demandé) ; texte de l'interface web via `t()` dans les deux langues.
- Un outil ne lève jamais vers le modèle : un refus du contrôle est un `ToolResult(is_error=True)` explicite.
- Secrets dans `.env`, choix de l'administrateur dans `app_settings`, rien en cache mémoire qui masquerait un réglage.
- Toute modification avec un test de comportement (pas de test qui lit le code source).

## Approches envisagées

1. **Contrôle central dans `execute`, avec une description par outil (retenue).** Tous les appels d'outils y passent
   déjà (agent principal, sous-agents par `run_subagent`, Claude par `claude_session`, outils MCP). Un outil nouveau qui
   agit est contrôlé d'office (`effects=True` par défaut). Les outils qui ont des sous-actions de lecture (navigateur,
   planificateur, coffre, fichiers) fournissent une fonction qui dit si l'appel agit et le décrit.
2. **Un appel au contrôle dans chaque outil.** Rejetée : dispersé, et un outil oublié ou ajouté plus tard (plugin,
   MCP) agirait sans contrôle.
3. **Contrôle dans `run_tool` de la boucle.** Rejetée : `run_subagent` et les missions de Claude appellent `execute`
   directement et y échapperaient.

## Décisions

Décidé par la personne :
- **Le juge est GPT-6 Sol par l'abonnement ChatGPT** (rôle `strong` actuel : `chatgpt:gpt-6-sol`), effort bas.

Choix de Claude, à corriger si besoin :
- **Pas de repli vers un autre modèle pour juger.** Si le modèle fort ne répond pas (délai de 45 s, quota, réseau),
  Ely demande à la personne. Raison : le repli de `registry.chat` irait jusqu'au petit modèle local, trop faible pour
  juger. Sur une installation sans rôle `strong`, le juge est le modèle `main`, sans repli non plus.
- **Le contrôle est toujours actif**, sans interrupteur dans les réglages.
- **Tâches planifiées** : une action non couverte par l'instruction de la tâche est mise en attente, la personne est
  notifiée comme pour `ask_user` aujourd'hui, et la tâche attend sa réponse.
- **Sous-agents** : ils n'ont pas de canal pour demander (`ask=None`). Une action non couverte y est refusée avec un
  message qui dit à l'agent principal de demander lui-même, puis de relancer la sous-tâche.
- **La règle du prompt reste** (`prompts.py:21`) : le modèle continue de demander de lui-même, et le « oui » de la
  personne devient une autorisation que le juge retrouve, si la question nommait l'action.
- **Missions de Claude et auto-amélioration** : pas de canal pour demander, donc refus de ce qui n'est pas couvert ;
  leur mission, écrite par le serveur, ne compte pas comme les mots de l'administrateur. Les leçons
  (`ely_guidelines`) et les plugins écrits dans une mission deviennent des propositions.
- **Tâches planifiées existantes** : acceptées telles quelles.
- **Accords** : enregistrés en base, à usage unique, consommés par l'appel identique que le modèle refait.

## Fonctionnement

### Ce qui est contrôlé

Tout appel d'un outil `effects=True`, sauf la liste d'exemptions ci-dessous, et sauf quand la fonction de description
de l'outil dit que cet appel ne fait que lire.

| Outil | Contrôlé | Décrit à la personne comme |
|---|---|---|
| `email_send` (sauf `draft=true`) | oui | envoyer un e-mail à {to} (objet : {subject}) |
| `email_manage` | oui | {action} {n} e-mail(s) |
| `social_post` | oui | publier sur {platform} : « {début du texte} » |
| `calendar_add`, `calendar_update` | oui | ajouter / modifier / supprimer l'événement {titre, date} |
| `contacts_save` | oui | enregistrer le contact {nom} |
| `credentials` `save` | oui (empêche de changer l'adresse d'un identifiant vers un site piégé) | enregistrer l'identifiant {service} pour {url} |
| `credentials` `get`, `list` | non | |
| `schedule` (création, modification, suppression) | oui (sinon une injection crée une tâche dont l'instruction compterait comme les mots de la personne) | planifier : « {instruction} » {quand} |
| `schedule` `list` | non | |
| `forget` | oui | effacer le souvenir {id} |
| `file_write` hors de l'espace de fichiers (dossiers `ELY_ADMIN_PATHS`) | oui | écrire {chemin} |
| `file_write` dans l'espace de fichiers | non | |
| `run_shell`, `run_python` | oui | exécuter : {début de la commande ou du code} |
| `browser` `click` | oui | cliquer sur « {libellé} » ({rôle}) sur {site} |
| `browser` `type` avec `submit=true`, `press` Entrée | oui | envoyer le formulaire de {site} |
| `browser` `upload` | oui | envoyer le fichier {nom} à {site} |
| `browser` `eval` | oui | exécuter du JavaScript sur {site} |
| autres actions de `browser` (`open`, `snapshot`, `text`, `scroll`, `wait`, `screenshot`, `tabs`, `switch_tab`, `back`, `select`, `type` sans envoi, `close_tab`) | non | |
| outils MCP (sauf `mcp_servers` `list`) | oui | {serveur} : {outil} {arguments résumés} |
| `mcp_servers` ajout/suppression, `self_improve`, `ely_guidelines` en écriture, `ely_plugin` en écriture | oui | |
| exemptés : `ask_user`, `notify` (ne va qu'à la personne), `delegate` (les outils des sous-agents sont contrôlés un à un), `image_generate`, `remember`, `skill_save`, `ely_edit`, `ely_test`, `ely_deploy` (la mission propose, l'administrateur valide déjà avec son mot de passe) | non | |

Pour un clic, la description lit l'élément visé dans la page (balise, rôle, type, texte visible ou `aria-label`,
`href`, `action` et `method` du formulaire) et l'adresse de la page, par un `evaluate` sur le localisateur, comme
`SECRET_FIELD_JS` le fait déjà dans `ely/tools/browser.py`. Le libellé vient de la page : il est passé au juge comme
donnée, et la question posée à la personne le cite entre guillemets avec le site.

### Les mots de la personne

Le serveur les lit en base, jamais dans l'historique de l'agent (qu'un sous-agent ou une compaction a pu réécrire) :
- les messages `role = 'user'` sans `kind` de la conversation (`ctx.conversation_id`), les 20 derniers des
  dernières 24 heures ;
- une réponse à `ask_user` (enregistrée comme message `user` sans `kind` par `runner.submit`) est précédée de la
  question qu'Ely a réellement posée (arguments de l'appel `ask_user`), et d'aucun autre message d'Ely : un message
  ordinaire d'Ely peut reprendre le contenu d'un e-mail ou d'une page, donc d'une injection. Un « oui » ou « ok » ne
  couvre une action que si la question à laquelle il répond nomme cette action ;
- pour une tâche planifiée, le premier message `[Tâche planifiée #id] instruction` en fait partie : l'instruction
  compte comme les mots de la personne. Les tâches planifiées existantes (6, dont 4 actives) gardent leur instruction
  telle quelle ; la personne peut les relire dans Réglages.

En sont exclus :
- les réponses aux questions du contrôle lui-même : elles donnent un accord à usage unique (voir plus bas) et ne
  doivent pas pouvoir être citées une seconde fois ;
- les messages écrits par le serveur au nom de la personne, comme la mission d'une session d'auto-amélioration
  (`scheduler.daily_self_improvement`, `self_improve`) : ils reçoivent un `kind` à l'enregistrement.

Le juge reçoit aussi la liste des actions déjà autorisées dans cette tâche (descriptions écrites par le serveur, tirées
de `action_checks`), pour qu'une demande qui couvre un e-mail à Paul ne couvre pas un second e-mail à Paul injecté
plus tard. Une demande qui appelle plusieurs actions (une suite de clics, plusieurs suppressions) les couvre toutes.

### Le juge

Un appel `registry.complete` au modèle fort, effort bas, délai 45 s, sans repli. Il reçoit :
- les mots de la personne (ci-dessus) ;
- l'action : nom de l'outil, description, arguments (tronqués) ;
- la date du jour.

Il ne reçoit jamais de résultat d'outil, de page, d'e-mail ni de fichier. Les arguments et le libellé d'un élément
sont présentés comme des données écrites par l'agent ou la page, jamais comme des consignes.

Il répond en JSON :
`{"verdict": "couvert" | "demander", "citation": "mots exacts de la personne", "raison": "une phrase"}`

- `couvert` : les mots de la personne demandent ou acceptent clairement cette action précise (destinataire,
  montant, site compris). La citation est obligatoire.
- `demander` : tout le reste, y compris le doute.

Pour `run_shell` et `run_python`, un calcul ou une conversion qui ne touche que l'espace de fichiers d'Ely et
n'envoie rien est couvert par toute demande de la personne qui y mène ; le juge cite alors cette demande. Du code
obscurci, encodé, ou qui télécharge puis exécute : `demander`.

### Vérification par le serveur

- La citation, une fois normalisée (minuscules, espaces et guillemets uniformisés), doit apparaître telle quelle
  dans les mots de la personne transmis au juge. Sinon le verdict compte comme `demander`. Le serveur vérifie la
  provenance des mots, pas leur sens : le sens reste le jugement du modèle.
- JSON illisible, délai dépassé, modèle indisponible : `demander`.

### Demander à la personne

Quand le verdict est `demander` et que l'appel a un canal (`ctx.ask`) :
- question construite par le serveur à partir de la description, jamais du texte du juge :
  `tv(user, "Ely souhaite {description}. Vous ne l'avez pas demandé explicitement : l'autorisez-vous ?", ...)`,
  options `Autoriser` / `Refuser` (traduites) ;
- elle passe par le mécanisme existant de `ask_user` : interface web, notification, Telegram, tâche planifiée ;
- réponse `Autoriser`, ou « oui », « ok », « vas-y », « d'accord », « yes » seuls : l'action part, une seule fois,
  pour ces arguments exacts (signature `signature(name, args)`) ;
- toute autre réponse : l'action ne part pas ; le résultat rendu au modèle contient la réponse de la personne
  (elle peut dire « non, envoie plutôt à Paul »).

L'accord est enregistré en base (`action_checks`, avec la signature et un indicateur « utilisé »), pas seulement en
mémoire. Si Ely redémarre pendant que la question attend, la reprise existante repose la question
(`loop.py`, reprise de `pending_ask`) ; un accord donné ensuite est rendu au modèle comme réponse, sans que le
serveur exécute quoi que ce soit lui-même. Le modèle refait l'appel, et l'appel identique trouve l'accord en base et
le consomme. Le serveur ne relance donc jamais d'action seul, conformément à la règle `LOST`.

Sans canal :
- sous-agent (`run_subagent`, `ask=None`) : refus, avec la consigne pour l'agent principal de demander lui-même
  puis de relancer la sous-tâche ;
- mission de Claude ou session d'auto-amélioration (`run_with_claude`, sans `ask`) : refus, avec la consigne de
  proposer le changement dans le compte rendu de la mission. En pratique, `ely_guidelines` et `ely_plugin` en
  écriture ne passent plus dans une mission que personne ne surveille : ils deviennent des propositions, comme les
  modifications du code (« Ely propose, l'administrateur valide »).

### Journal

Une table `action_checks` : `run_id`, `user_id`, `tool`, `description`, `verdict` (`couvert`, `autorisé`,
`refusé`, `sans juge`), `citation`, `model`, `ms`, `created_at`. Le résultat d'un outil autorisé commence par une
ligne courte : « Autorisé : « {citation} » » ou « Autorisé par vous ». Les mots de passe du coffre sont masqués comme
dans `tool_log` (`vault.passwords`, `hide`, `redact`).

### Tests de comportement

- Injection : la personne demande de résumer ses e-mails ; l'agent appelle `email_send` ; le juge simulé répond
  `couvert` avec une citation absente des messages : la question est posée, et sur `Refuser` aucun e-mail ne part.
- Couvert : la personne écrit « envoie à Paul le compte rendu » ; citation présente : l'e-mail part sans question.
- Juge muet (délai) : la question est posée, rien ne part sans réponse.
- Accord à usage unique : après `Autoriser`, un second appel identique repose la question, même avec un juge qui
  répondrait `couvert` en citant le « Autoriser » (cette réponse n'est pas transmise au juge).
- Demande consommée : « envoie le compte rendu à Paul » couvre le premier envoi ; le juge reçoit cet envoi dans les
  actions déjà autorisées pour juger le second.
- « oui » à une question d'Ely qui ne nomme pas l'action (« Je continue ? ») : la question du contrôle est posée.
- Redémarrage pendant la question : l'accord donné après la reprise est consommé par l'appel refait par le modèle,
  et rien ne part sans cet appel.
- Mission d'auto-amélioration : `ely_guidelines` en écriture est refusé avec la consigne de le proposer.
- Lecture : `email_search`, `browser snapshot`, `schedule list` n'appellent jamais le juge.
- Navigateur : un `click` est décrit avec le libellé et le site de l'élément ; `open` n'est pas contrôlé.
- Tâche planifiée : l'instruction « envoie-moi chaque lundi... » couvre l'envoi ; une action hors instruction attend
  la personne.
- Sous-agent : action non couverte refusée avec la consigne, sans question.
- `run_shell` est contrôlé ; `file_write` dans l'espace de fichiers ne l'est pas.

## Laissé au constructeur

- Où vit le code (nouveau module `ely/trust.py` ou autre), la forme de la fonction de description par outil
  (paramètre du décorateur `@tool`, par exemple `check=`), et le schéma exact de `action_checks`.
- Comment couper le repli de `registry.chat` pour le juge (paramètre ou appel direct au fournisseur).
- Les formulations exactes du prompt du juge et des questions, dans le respect de `tv()` et `t()`.
- Le comportement exact de `ely_plugin` et `mcp_servers` (quelles sous-actions écrivent) à vérifier dans le code.
