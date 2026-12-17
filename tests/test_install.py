"""Installeur en une ligne (curl ... | bash) : lancé ici avec de faux git, ely.sh, curl, open, xcode-select et plutil
qui notent leurs appels, dans un dossier personnel temporaire. Rien n'est réellement installé."""
from __future__ import annotations

import socket
import subprocess
from pathlib import Path

import pytest

INSTALLER = Path(__file__).resolve().parent.parent / "install.sh"
REPO = "https://github.com/franckolv-dev/ELY2.git"

STUBS = {
    "uname": 'echo "$FAKE_UNAME"',
    "git": '''case "$1" in
  --version) [ -e "$FAKE/no-git" ] && exit 1; echo "git version 2.47"; exit 0 ;;
  clone) echo "git clone $2 $3" >> "$FAKE/calls"; mkdir -p "$3"; cp "$FAKE/ely.sh" "$3/ely.sh"; chmod +x "$3/ely.sh"
         printf 'ELY_PORT=8000\\n' > "$3/.env.example"; echo "$2" > "$3/.fake-origin" ;;
  -C) [ "$3 $4 $5" = "remote get-url origin" ] && { cat "$2/.fake-origin" 2>/dev/null || exit 2; } ;;
esac''',
    "curl": '[ -e "$FAKE/healthy" ]',
    "open": 'echo "open $1" >> "$FAKE/calls"',
    "xdg-open": 'echo "open $1" >> "$FAKE/calls"',
    "xcode-select": '''case "$1" in
  -p) [ -e "$FAKE/no-git" ] && exit 2; echo /Library/Developer/CommandLineTools ;;
  *) echo "xcode-select $*" >> "$FAKE/calls"; rm -f "$FAKE/no-git" ;;
esac''',
    "plutil": 'case "$2" in ProgramArguments.0) echo /bin/bash ;; ProgramArguments.1) cat "$FAKE/plist-target" ;; esac',
}
FAKE_ELY = '''#!/bin/bash
cd "$(dirname "$0")"
echo "ely.sh $1" >> "$FAKE/calls"
case "$1" in
  install) [ -e "$FAKE/install-fails" ] && exit 1; [ -f .env ] || cp .env.example .env ;;
  service) touch "$FAKE/healthy" ;;
esac
'''

def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def fake(tmp_path):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name, body in STUBS.items():
        (bin_ / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_ / name).chmod(0o755)
    (tmp_path / "ely.sh").write_text(FAKE_ELY)
    (tmp_path / "home").mkdir()
    return tmp_path


def run(fake, *, uname="Darwin", lang="fr_FR.UTF-8", port=None, script=None, ely_dir_=None):
    env = {"PATH": f"{fake / 'bin'}:/usr/bin:/bin", "HOME": str(fake / "home"), "FAKE": str(fake), "FAKE_UNAME": uname,
           "LANG": lang, "ELY_INSTALL_POLL": "0", "ELY_INSTALL_HEALTH_TIMEOUT": "2", "ELY_INSTALL_GIT_TIMEOUT": "5"}
    if port is not None:
        env["ELY_PORT"] = str(port)
    if ely_dir_ is not None:
        env["ELY_DIR"] = ely_dir_
    return subprocess.run(["bash"], input=script if script is not None else INSTALLER.read_text(), env=env, text=True,
                          capture_output=True, timeout=60)


def calls(fake) -> list[str]:
    f = fake / "calls"
    return f.read_text().splitlines() if f.exists() else []


def ely_dir(fake) -> Path:
    return fake / "home" / "Ely"


def existing_clone(fake, origin=REPO, port=8123):
    d = ely_dir(fake)
    d.mkdir(parents=True)
    (d / "ely.sh").write_text(FAKE_ELY)
    (d / "ely.sh").chmod(0o755)
    (d / ".fake-origin").write_text(origin + "\n")
    (d / ".env").write_text(f"ELY_PORT={port}\n")
    return d


def test_fresh_install_clones_installs_starts_and_opens(fake):
    port = free_port()
    r = run(fake, port=port)
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls(fake) == [f"git clone {REPO} {ely_dir(fake)}", "ely.sh install", "ely.sh service",
                           f"open http://localhost:{port}"]
    assert f"ELY_PORT={port}" in (ely_dir(fake) / ".env").read_text()


def test_existing_folder_that_is_not_ely_is_left_alone(fake):
    ely_dir(fake).mkdir()
    (ely_dir(fake) / "notes.txt").write_text("à garder")
    r = run(fake, port=free_port())
    assert r.returncode != 0
    assert calls(fake) == []
    assert (ely_dir(fake) / "notes.txt").read_text() == "à garder"


def test_another_ely_service_stops_before_anything(fake):
    agents = fake / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "fr.ely.agent.plist").write_text("<plist/>")
    (fake / "plist-target").write_text("/autre/ELY2/ely.sh\n")
    r = run(fake, port=free_port())
    assert r.returncode != 0
    assert calls(fake) == [] and not ely_dir(fake).exists()
    assert "/autre/ELY2" in r.stdout
    assert (agents / "fr.ely.agent.plist").read_text() == "<plist/>"


def test_another_ely_systemd_service_stops_before_anything(fake):
    units = fake / "home" / ".config" / "systemd" / "user"
    units.mkdir(parents=True)
    (units / "ely.service").write_text('[Service]\nExecStart="/srv/ely/ely.sh"\n')
    r = run(fake, uname="Linux", port=free_port())
    assert r.returncode != 0
    assert calls(fake) == [] and "/srv/ely" in r.stdout


def test_ely_answering_while_the_folder_is_missing_stops(fake):
    (fake / "healthy").touch()
    r = run(fake, port=free_port())
    assert r.returncode != 0
    assert calls(fake) == [] and not ely_dir(fake).exists()


def test_rerun_updates_and_keeps_the_port(fake):
    d = existing_clone(fake, origin="git@github.com:franckolv-dev/ELY2.git")
    agents = fake / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "fr.ely.agent.plist").write_text("<plist/>")
    (fake / "plist-target").write_text(f"{d}/ely.sh\n")
    (fake / "healthy").touch()
    r = run(fake)
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls(fake) == ["ely.sh update", "open http://localhost:8123"]
    assert (d / ".env").read_text() == "ELY_PORT=8123\n"


def test_missing_git_on_mac_waits_for_apples_tools(fake):
    (fake / "no-git").touch()
    r = run(fake, port=free_port())
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls(fake)[:2] == ["xcode-select --install", f"git clone {REPO} {ely_dir(fake)}"]


def test_missing_git_on_linux_stops(fake):
    (fake / "no-git").touch()
    r = run(fake, uname="Linux", port=free_port())
    assert r.returncode != 0
    assert calls(fake) == []


def test_busy_port_moves_to_the_next_free_one(fake):
    other = socket.socket()
    other.bind(("127.0.0.1", 0))
    other.listen()
    port = other.getsockname()[1]
    try:
        r = run(fake, port=port)
    finally:
        other.close()
    assert r.returncode == 0, r.stdout + r.stderr
    env = (ely_dir(fake) / ".env").read_text()
    chosen = int(next(line for line in env.splitlines() if line.startswith("ELY_PORT=")).split("=")[1])
    assert port < chosen < port + 100
    assert calls(fake)[-1] == f"open http://localhost:{chosen}"


@pytest.mark.parametrize("lang,text", [("fr_FR.UTF-8", "Ely est installée"), ("en_US.UTF-8", "Ely is installed")])
def test_messages_follow_the_language(fake, lang, text):
    r = run(fake, lang=lang, port=free_port())
    assert r.returncode == 0 and text in r.stdout, r.stdout + r.stderr


def test_truncated_download_runs_nothing(fake):
    whole = INSTALLER.read_text()
    r = run(fake, port=free_port(), script=whole[: len(whole) * 2 // 3])
    assert calls(fake) == [] and not ely_dir(fake).exists()
    assert r.returncode != 0


def test_failed_installation_stops_before_the_service(fake):
    (fake / "install-fails").touch()
    r = run(fake, port=free_port())
    assert r.returncode != 0
    assert "l'installation a échoué" in r.stdout
    assert "ely.sh service" not in calls(fake)


def test_rerun_with_a_trailing_slash_is_still_the_same_install(fake):
    d = existing_clone(fake)
    agents = fake / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "fr.ely.agent.plist").write_text("<plist/>")
    (fake / "plist-target").write_text(f"{d}/ely.sh\n")
    (fake / "healthy").touch()
    r = run(fake, ely_dir_=f"{d}/")
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls(fake) == ["ely.sh update", "open http://localhost:8123"]


def test_rerun_after_an_unfinished_install_still_moves_off_a_busy_port(fake):
    other = socket.socket()
    other.bind(("127.0.0.1", 0))
    other.listen()
    port = other.getsockname()[1]
    d = existing_clone(fake, port=port)  # premier essai interrompu : cloné, pas de service
    try:
        r = run(fake)
    finally:
        other.close()
    assert r.returncode == 0, r.stdout + r.stderr
    chosen = int((d / ".env").read_text().split("ELY_PORT=")[1].split()[0])
    assert port < chosen < port + 100
    assert calls(fake) == ["ely.sh update", "ely.sh service", f"open http://localhost:{chosen}"]


def test_ely_sh_install_reports_a_failure_and_can_be_retried(tmp_path):
    """Dépendances qui ne s'installent pas (réseau coupé) : ely.sh install échoue, et ne se croit pas installé la fois
    suivante. Le .env, qui recevra des clés, n'est lisible que par son propriétaire."""
    root = Path(__file__).resolve().parent.parent
    for name in ("ely.sh", "pyproject.toml", ".env.example"):
        (tmp_path / name).write_text((root / name).read_text())
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "uv").write_text("""#!/bin/bash
case "$1" in
  venv) mkdir -p .venv/bin && printf '#!/bin/bash\\nexit 0\\n' > .venv/bin/python && chmod +x .venv/bin/python ;;
  pip) exit 1 ;;
esac
""")
    (bin_ / "uv").chmod(0o755)
    env = {"PATH": f"{bin_}:/usr/bin:/bin", "HOME": str(tmp_path)}
    r = subprocess.run(["bash", str(tmp_path / "ely.sh"), "install"], env=env, text=True, capture_output=True, timeout=60)
    assert r.returncode != 0, r.stdout + r.stderr
    assert not (tmp_path / ".venv" / ".deps").exists()
    assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600
