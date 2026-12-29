#!/usr/bin/env bash
# Ely : installation en une ligne (macOS d'abord, Linux aussi).
#
#   curl -fsSL https://raw.githubusercontent.com/franckolv-dev/ELY2/main/install.sh | bash
#
# Télécharge Ely dans ~/Ely (ou dans $ELY_DIR), installe ce qu'il lui faut, la fait démarrer avec la session et
# l'ouvre dans le navigateur. Relancée, la même ligne met Ely à jour. Ne demande jamais de mot de passe (pas de sudo).
# Tout est dans une fonction appelée à la dernière ligne : un téléchargement interrompu n'exécute rien.
# Compatible avec le bash 3.2 de macOS.

ely_install() {
  set -uo pipefail
  local repo="https://github.com/franckolv-dev/ELY2.git"
  local dir="${ELY_DIR:-$HOME/Ely}"
  case "$dir" in /*) ;; *) dir="$PWD/$dir" ;; esac
  while [ "${#dir}" -gt 1 ] && [ "${dir%/}" != "$dir" ]; do dir="${dir%/}"; done  # ~/Ely/ et ~/Ely : même Ely
  local poll="${ELY_INSTALL_POLL:-}"
  local lang=en os port other="" deadline
  case "${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}" in fr*) lang=fr ;; esac

  say() { if [ "$lang" = fr ]; then echo "$1"; else echo "$2"; fi; }
  fail() { say "Erreur : $1" "Error: $2"; exit 1; }
  envval() { grep -E "^(export[[:space:]]+)?$2=" "$1" 2>/dev/null | tail -1 | cut -d= -f2- | sed 's/[[:space:]]*#.*//' | tr -d "\"' "; }
  healthy() { curl -fs "http://127.0.0.1:$1/api/health" >/dev/null 2>&1; }
  listening() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

  # 1-2. système
  os=$(uname)
  case "$os" in
    Darwin | Linux) ;;
    *) fail "système non pris en charge ($os). Sous Windows, installez Ely dans WSL2 (voir le README)." \
            "unsupported system ($os). On Windows, install Ely inside WSL2 (see the README)." ;;
  esac

  port="${ELY_PORT:-$(envval "$dir/.env" ELY_PORT)}"
  case "$port" in '' | *[!0-9]*) port=8000 ;; esac

  # 3. une autre installation d'Ely : on n'y touche pas
  local plist="$HOME/Library/LaunchAgents/fr.ely.agent.plist" unit="$HOME/.config/systemd/user/ely.service"
  if [ "$os" = Darwin ] && [ -f "$plist" ]; then
    other=$(plutil -extract ProgramArguments.0 raw "$plist" 2>/dev/null)
    [ "$other" = /bin/bash ] && other=$(plutil -extract ProgramArguments.1 raw "$plist" 2>/dev/null)
  elif [ "$os" = Linux ] && [ -f "$unit" ]; then
    other=$(sed -n 's/^ExecStart=//p' "$unit" | tail -1 | tr -d '"')
  fi
  if [ -n "$other" ] && [ "$other" != "$dir/ely.sh" ]; then
    local where
    where=$(dirname "$other")
    say "Une autre installation d'Ely démarre déjà avec cette session : $where" \
        "Another Ely installation already starts with this session: $where"
    say "  Pour la mettre à jour : $where/ely.sh update" "  To update it: $where/ely.sh update"
    say "  Pour installer celle-ci à la place, retirez d'abord l'autre : $where/ely.sh unservice" \
        "  To install this one instead, remove the other one first: $where/ely.sh unservice"
    exit 1
  fi
  if [ ! -e "$dir" ] && healthy "$port"; then
    fail "une Ely répond déjà sur le port $port, hors de $dir. Mettez-la à jour avec ./ely.sh update dans son dossier, ou arrêtez-la avant d'installer." \
         "an Ely is already answering on port $port, outside $dir. Update it with ./ely.sh update in its folder, or stop it before installing."
  fi

  # 4. git (les outils de développement d'Apple sur un Mac neuf)
  if ! git --version >/dev/null 2>&1; then
    [ "$os" = Darwin ] || fail "git est nécessaire : installez-le avec le gestionnaire de paquets (par exemple sudo apt install git), puis relancez cette commande." \
                               "git is required: install it with your package manager (for example sudo apt install git), then run this command again."
    say "-> macOS va installer ses outils de développement, dont git a besoin." \
        "-> macOS will install its developer tools, which git needs."
    say "   Dans la fenêtre qui s'ouvre, cliquez « Installer » et acceptez la licence. Cela prend quelques minutes ; cette fenêtre-ci attend." \
        "   In the window that opens, click \"Install\" and accept the license. It takes a few minutes; this window waits."
    xcode-select --install >/dev/null 2>&1
    deadline=$((SECONDS + ${ELY_INSTALL_GIT_TIMEOUT:-1800}))
    until xcode-select -p >/dev/null 2>&1 && git --version >/dev/null 2>&1; do
      [ "$SECONDS" -ge "$deadline" ] && fail "les outils de développement ne sont toujours pas installés. Relancez cette commande une fois l'installation de macOS terminée." \
                                             "the developer tools are still not installed. Run this command again once macOS has finished installing them."
      sleep "${poll:-5}"
    done
  fi

  # 5-6. dossier : téléchargement, ou mise à jour d'une Ely déjà là
  if [ -e "$dir" ]; then
    local origin
    origin=$(git -C "$dir" remote get-url origin 2>/dev/null | tr '[:upper:]' '[:lower:]')
    [[ "$origin" =~ franckolv-dev/ely2(\.git)?/?$ ]] || fail "$dir existe déjà et ce n'est pas Ely : rien n'a été touché. Pour installer Ely ailleurs : curl -fsSL https://raw.githubusercontent.com/franckolv-dev/ELY2/main/install.sh | ELY_DIR=~/AutreDossier bash" \
                                                            "$dir already exists and is not Ely: nothing was touched. To install Ely elsewhere: curl -fsSL https://raw.githubusercontent.com/franckolv-dev/ELY2/main/install.sh | ELY_DIR=~/OtherFolder bash"
    say "-> Ely est déjà dans $dir : mise à jour." "-> Ely is already in $dir: updating."
    (cd "$dir" && ./ely.sh update) || fail "la mise à jour n'a pas abouti (voir ci-dessus)." "the update did not complete (see above)."
  else
    say "-> téléchargement d'Ely dans $dir" "-> downloading Ely into $dir"
    git clone "$repo" "$dir" || fail "le téléchargement a échoué (connexion à GitHub ?)." "the download failed (connection to GitHub?)."
    say "-> installation (Python, dépendances, navigateur de l'agent) : quelques minutes." \
        "-> installing (Python, dependencies, the agent's browser): a few minutes."
    (cd "$dir" && ./ely.sh install) || fail "l'installation a échoué (voir ci-dessus)." "the installation failed (see above)."
  fi

  # 7. port : 8000 souvent pris sur un Mac de développeur, par un autre programme qu'Ely (aussi quand un premier essai
  #    s'est arrêté avant le démarrage automatique)
  if [ "$other" != "$dir/ely.sh" ]; then
    if listening "$port" && ! healthy "$port"; then
      local p=$((port + 1))
      while [ "$p" -le $((port + 99)) ] && listening "$p"; do p=$((p + 1)); done
      [ "$p" -le $((port + 99)) ] || fail "aucun port libre entre $((port + 1)) et $((port + 99))." "no free port between $((port + 1)) and $((port + 99))."
      say "-> le port $port est pris par un autre programme : Ely utilisera le port $p." \
          "-> port $port is used by another program: Ely will use port $p."
      port=$p
    fi
    if [ "$(envval "$dir/.env" ELY_PORT)" != "$port" ]; then
      if grep -qE '^(export[[:space:]]+)?ELY_PORT=' "$dir/.env" 2>/dev/null; then
        sed -E "s/^(export[[:space:]]+)?ELY_PORT=.*/\\1ELY_PORT=$port/" "$dir/.env" > "$dir/.env.tmp"
      else
        { cat "$dir/.env" 2>/dev/null; echo "ELY_PORT=$port"; } > "$dir/.env.tmp"
      fi
      mv "$dir/.env.tmp" "$dir/.env"
    fi
  fi

  # 8. démarrage automatique (sauf s'il lance déjà cette Ely, que la mise à jour vient de redémarrer)
  if [ "$other" != "$dir/ely.sh" ]; then
    if ! (cd "$dir" && ./ely.sh service); then
      if [ "$os" = Linux ]; then
        say "Ely est installée dans $dir, sans démarrage automatique. Lancez-la avec $dir/ely.sh puis ouvrez http://localhost:$port" \
            "Ely is installed in $dir, without automatic start. Start it with $dir/ely.sh then open http://localhost:$port"
        exit 0
      fi
      fail "le démarrage automatique n'a pas pu être posé (voir ci-dessus et $dir/data/ely.log)." \
           "automatic start could not be set up (see above and $dir/data/ely.log)."
    fi
  fi

  # 9. ouverture dans le navigateur
  say "-> démarrage d'Ely" "-> starting Ely"
  deadline=$((SECONDS + ${ELY_INSTALL_HEALTH_TIMEOUT:-120}))
  until healthy "$port"; do
    [ "$SECONDS" -ge "$deadline" ] && fail "Ely ne répond pas sur le port $port. Journal : $dir/data/ely.log" \
                                           "Ely is not answering on port $port. Log: $dir/data/ely.log"
    sleep "${poll:-1}"
  done
  if [ "$os" = Darwin ]; then
    open "http://localhost:$port"
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "http://localhost:$port" >/dev/null 2>&1
  fi
  echo
  say "Ely est installée : http://localhost:$port" "Ely is installed: http://localhost:$port"
  say "  Dans la page ouverte, créez votre compte puis choisissez le modèle." \
      "  In the page that opened, create your account, then choose the model."
  say "  Dossier : $dir" "  Folder: $dir"
  say "  Mettre à jour : relancez la même commande, ou $dir/ely.sh update" \
      "  To update: run the same command again, or $dir/ely.sh update"
  say "  Journal : $dir/data/ely.log" "  Log: $dir/data/ely.log"
}

ely_install "$@"
