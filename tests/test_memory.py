"""Mémoire : ce que l'apprentissage retient, et le ménage fait quand Ely n'est pas sollicitée."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from conftest import last_user_text, new_conversation
from ely import auth
from ely.api.app import create_app
from ely.db import db, now
from ely.memory import store, tidy

app = create_app()


@pytest.fixture
async def client():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ely.test") as c:
        yield c


async def login(client, email):
    r = await client.post("/api/auth/login", json={"email": email, "password": "motdepasse"})
    return {"Authorization": f"Bearer {r.json()['token']}"}


def remember(user_id: int, content: str, source: str = "auto") -> int:
    mid = db.insert("memories", user_id=user_id, content=content, source=source, created_at=now(), updated_at=now())
    db.run("INSERT INTO memories_fts(rowid, content) VALUES(?, ?)", (mid, content))
    return mid


def contents(user_id: int) -> set[str]:
    return {m["content"] for m in store.list_memories(user_id)}


async def test_a_routine_report_teaches_nothing(fake, user):
    """Le compte rendu d'une routine (« aucune facture trouvée ») ne devient ni souvenir ni compétence ; le même échange
    hors routine, si."""
    from ely.agent.runner import save_message
    from ely.memory.learner import learn_from_run

    fake.script = lambda **k: json.dumps({"profile": None, "facts": ["Aucune facture n'a été trouvée dans la boîte ce midi."],
                                          "skill": None})

    def run(channel: str) -> tuple[int, int]:
        cid = new_conversation(user)
        rid = db.insert("runs", conversation_id=cid, user_id=user["id"], status="done", objective="Nettoyage de la boîte",
                        state=json.dumps({"channel": channel}), created_at=now(), updated_at=now())
        for m in ({"role": "user", "content": "[Tâche planifiée #2] Nettoyage de la boîte mail de midi"},
                  {"role": "assistant", "content": "Boîte nettoyée : 12 messages à la corbeille, aucune facture trouvée. " * 3}):
            save_message(cid, rid, m)
        return cid, rid

    calls = len(fake.calls)
    assert await learn_from_run(user, *run("schedule")) is None
    assert len(fake.calls) == calls and not contents(user["id"])
    await learn_from_run(user, *run("web"))
    assert contents(user["id"]) == {"Aucune facture n'a été trouvée dans la boîte ce midi."}


async def test_memory_tidy_merges_and_forgets_with_a_way_back(fake, user, client):
    uid = user["id"]
    gert = auth.create_user("gert-menage@test.fr", "Gert", "motdepasse")
    doctor = remember(uid, "Le médecin traitant de Franck est le Dr Rassinoux Texier.")
    doctolib = remember(uid, "Franck consulte le Dr Rassinoux Texier, réservable sur Doctolib.")
    report = remember(uid, "La routine de nettoyage Gmail a été exécutée le 21 octobre.")
    asked = remember(uid, "Franck préfère être tutoyé.", source="utilisateur")
    theirs = remember(gert["id"], "Gert cultive des tomates.")
    store.set_profile(uid, "### Identité\n- Franck Franck Franck")
    merged = "Médecin traitant de Franck : Dr Rassinoux Texier, rendez-vous sur Doctolib."

    def tidier(model, system, messages, tools):
        assert "tomates" not in last_user_text(messages)  # chacun sa mémoire, jamais deux comptes dans le même passage
        return json.dumps({"merge": [{"ids": [doctor, doctolib], "content": merged}],
                           "delete": [{"id": report, "reason": "compte rendu de routine"}, {"id": asked, "reason": "déjà dit"},
                                      {"id": theirs, "reason": "inutile"}],
                           "profile": "### Identité\n- Franck Ollivier"})

    fake.script = tidier
    assert await tidy.tidy(user) == {"merged": 1, "removed": 2}
    assert contents(uid) == {merged, "Franck préfère être tutoyé."}  # ce que Franck a demandé de retenir reste
    assert contents(gert["id"]) == {"Gert cultive des tomates."}
    assert store.get_profile(uid) == "### Identité\n- Franck Ollivier"
    calls = len(fake.calls)
    assert await tidy.tidy(user) is None and len(fake.calls) == calls  # rien n'a bougé depuis : pas de nouveau passage

    h = await login(client, user["email"])
    trash = {m["content"]: m for m in (await client.get("/api/memory", headers=h)).json()["trash"]}
    assert trash["La routine de nettoyage Gmail a été exécutée le 21 octobre."]["reason"] == "compte rendu de routine"
    assert {"Le médecin traitant de Franck est le Dr Rassinoux Texier.",
            "Franck consulte le Dr Rassinoux Texier, réservable sur Doctolib.", "### Identité\n- Franck Franck Franck"} <= set(trash)
    routine = trash["La routine de nettoyage Gmail a été exécutée le 21 octobre."]["id"]
    other = await login(client, "gert-menage@test.fr")
    assert not (await client.post(f"/api/memory/trash/{routine}/restore", headers=other)).json()["ok"]
    assert (await client.post(f"/api/memory/trash/{routine}/restore", headers=h)).json()["ok"]
    assert "La routine de nettoyage Gmail a été exécutée le 21 octobre." in contents(uid)
    assert any(m["content"] == "La routine de nettoyage Gmail a été exécutée le 21 octobre."
               for m in await store.search_memories(uid, "routine nettoyage Gmail"))
    old = trash["### Identité\n- Franck Franck Franck"]["id"]
    assert (await client.post(f"/api/memory/trash/{old}/restore", headers=h)).json()["ok"]
    assert store.get_profile(uid) == "### Identité\n- Franck Franck Franck"
    assert "### Identité\n- Franck Ollivier" in {m["content"] for m in store.list_trash(uid)}


async def test_memory_tidy_never_empties_a_memory_at_once(fake, user):
    ids = [remember(user["id"], f"Fait numéro {i} sur Franck, assez long pour compter.") for i in range(12)]
    fake.script = lambda **k: json.dumps({"merge": [], "delete": [{"id": i, "reason": "inutile"} for i in ids], "profile": None})
    assert await tidy.tidy(user) is None
    assert len(contents(user["id"])) == 12 and not store.list_trash(user["id"])


async def test_memory_tidy_waits_until_ely_is_idle(fake, user, monkeypatch):
    from ely import scheduler

    passes = []

    async def tidy_all():
        passes.append(1)

    monkeypatch.setattr(tidy, "tidy_all", tidy_all)
    monkeypatch.setattr(scheduler, "IDLE", 0.5)
    db.set_setting("memory_tidy_day", "")
    db.insert("runs", conversation_id=new_conversation(user), user_id=user["id"], status="done", objective="Météo",
              created_at=now(), updated_at=now())
    await scheduler.memory_tidy()
    assert not passes and db.get_setting("memory_tidy_day") == ""  # une tâche vient de finir : Ely reste disponible
    await asyncio.sleep(0.6)
    await scheduler.memory_tidy()
    await scheduler.tidying
    await scheduler.memory_tidy()
    assert passes == [1]  # un passage par jour


def skill(user_id: int | None, name: str, content: str, uses: int = 0) -> int:
    sid, _ = store.save_skill(user_id, name, f"Quand il faut : {name.lower()}.", content)
    db.update("skills", "id = ?", (sid,), uses=uses)
    return sid


def skill_names(user_id: int) -> set[str]:
    return {s["name"] for s in store.list_skills(user_id)}


def forget_shared_skills(since: float) -> None:
    """Les compétences partagées servent à toute la base de test : celles d'un test ne débordent pas sur les suivants."""
    db.run("DELETE FROM skills_fts WHERE rowid IN (SELECT id FROM skills WHERE user_id IS NULL AND created_at >= ?)", (since,))
    db.run("DELETE FROM skills WHERE user_id IS NULL AND created_at >= ?", (since,))
    db.run("DELETE FROM skills_trash WHERE user_id IS NULL AND deleted_at >= ?", (since,))


async def test_skill_tidy_merges_duplicates_into_one_with_a_way_back(fake, user, client):
    """Cinq compétences pour le seul résumé matinal de Franck, dont deux partagées : le passage de l'administrateur en
    écrit une seule, partagée ; une compétence de départ garde son nom ; chaque ancienne version revient d'un clic."""
    from ely.memory.seed import seed_skills

    start, uid = now(), user["id"]
    gert = auth.create_user("gert-competences@test.fr", "Gert", "motdepasse")
    seed_skills()
    doctolib = db.val("SELECT id FROM skills WHERE name = 'Prendre un rendez-vous médical sur Doctolib' AND user_id IS NULL")
    original = db.one("SELECT description, content FROM skills WHERE id = ?", (doctolib,))
    mine = skill(uid, "Gestion de rendez-vous Doctolib", "1. Ouvrir Doctolib.\n2. Mes rendez-vous : vérifier date et lieu.", 5)
    morning = [skill(uid, "Routine de synthèse matinale autonome", "Collecter e-mails, agenda et veille IA.", 109),
               skill(None, f"Résumé matinal partagé {uid}", "Outlook : faire défiler `.customScrollBar.jEpCF` par 250 px.", 112),
               skill(uid, "Protocole de Résumé Matinal Structuré", "Gmail : `after:` et `before:` en timestamps Unix.", 41)]
    alone = skill(uid, "Commander à La Frite Belge", "fb-foodtruck.aemporter.fr, s'arrêter à la page de paiement.")
    theirs = skill(gert["id"], "Résumé matinal de Gert", "Lire la météo de Gand avant tout.")
    merged = ("## Collecte\n- Gmail : `after:` et `before:` en timestamps Unix.\n- Outlook : faire défiler "
              "`.customScrollBar.jEpCF` par 250 px.\n## Transmission\n- notify, puis preuve d'envoi.")
    booking = original["content"] + "\n9. Mes rendez-vous : vérifier date et lieu."

    def tidier(model, system, messages, tools):
        prompt = last_user_text(messages)
        assert "fb-foodtruck" in prompt and "Gand" not in prompt  # les compétences de Gert restent à Gert
        return json.dumps({"merge": [
            {"ids": [*morning, theirs], "name": "Résumé matinal", "description": "Préparer et envoyer le résumé du matin.",
             "content": merged},
            {"ids": [mine, doctolib], "name": "Doctolib", "description": "Prendre ou vérifier un rendez-vous sur Doctolib.",
             "content": booking}]})

    fake.script = tidier
    assert await tidy.tidy_skills(user) == {"merged": 2, "removed": 3}
    names = skill_names(uid)
    assert {"Résumé matinal", "Prendre un rendez-vous médical sur Doctolib", "Commander à La Frite Belge"} <= names
    assert not names & {"Routine de synthèse matinale autonome", f"Résumé matinal partagé {uid}",
                        "Protocole de Résumé Matinal Structuré", "Gestion de rendez-vous Doctolib"}
    one = db.one("SELECT * FROM skills WHERE id = ?", (morning[0],))
    assert (one["user_id"], one["content"], one["uses"]) == (None, merged, 262)  # une partagée y était : toute la famille la garde
    assert {"Résumé matinal", "Résumé matinal de Gert"} <= skill_names(gert["id"])
    assert db.val("SELECT content FROM skills WHERE id = ?", (doctolib,)) == booking
    assert seed_skills() == 0  # la compétence de départ n'est pas recréée à côté de sa version fusionnée
    assert morning[0] in [s["id"] for s in store.relevant_skills(uid, "Prépare le résumé matinal")]
    assert db.val("SELECT content FROM skills WHERE id = ?", (alone,)) == "fb-foodtruck.aemporter.fr, s'arrêter à la page de paiement."
    calls = len(fake.calls)
    assert await tidy.tidy_skills(user) is None and len(fake.calls) == calls  # rien n'a bougé depuis : pas de nouveau passage

    h = await login(client, user["email"])
    trash = {s["name"]: s for s in (await client.get("/api/memory", headers=h)).json()["skills_trash"]}
    assert trash["Protocole de Résumé Matinal Structuré"]["reason"] == "fusionnée dans « Résumé matinal »"
    assert trash["Routine de synthèse matinale autonome"]["reason"] == "version d'avant la fusion dans « Résumé matinal »"
    assert {f"Résumé matinal partagé {uid}", "Gestion de rendez-vous Doctolib", "Prendre un rendez-vous médical sur Doctolib"} <= set(trash)
    other = await login(client, "gert-competences@test.fr")
    assert not set(trash) & {s["name"] for s in (await client.get("/api/memory", headers=other)).json()["skills_trash"]}
    for name in ("Protocole de Résumé Matinal Structuré", f"Résumé matinal partagé {uid}"):
        assert not (await client.post(f"/api/skills/trash/{trash[name]['id']}/restore", headers=other)).json()["ok"]
    restore = trash["Protocole de Résumé Matinal Structuré"]["id"]
    assert (await client.post(f"/api/skills/trash/{restore}/restore", headers=h)).json()["ok"]
    assert "Protocole de Résumé Matinal Structuré" in skill_names(uid)
    restore = trash["Prendre un rendez-vous médical sur Doctolib"]["id"]
    assert (await client.post(f"/api/skills/trash/{restore}/restore", headers=h)).json()["ok"]
    back = db.all("SELECT id, description, content FROM skills WHERE name = 'Prendre un rendez-vous médical sur Doctolib'")
    assert back == [{"id": doctolib, **original}]  # les deux versions s'échangent, sans doublon
    assert booking in {s["content"] for s in store.list_skill_trash(user)}
    forget_shared_skills(start)


async def test_skill_tidy_of_a_family_member_stays_in_their_own_skills(fake, user):
    start = now()
    member = auth.create_user(f"membre{user['id']}-competences@test.fr", "Gert", "motdepasse")
    shared = skill(None, f"Veille prix partagée {user['id']}", "Amazon : `li[data-asin]` donne le prix de chaque variante.")
    a = skill(member["id"], "Nettoyage Gmail", "Sélectionner toute la catégorie Promotions, puis supprimer.")
    b = skill(member["id"], "Routine de nettoyage Gmail (Audit & Purge)", "Garder les e-mails des contacts, purger le reste.")

    def tidier(model, system, messages, tools):
        assert "li[data-asin]" not in last_user_text(messages)  # les partagées se décident au passage de l'administrateur
        return json.dumps({"merge": [{"ids": [a, b, shared], "name": "Nettoyage Gmail", "description": "Vider Gmail.",
                                      "content": "Sélectionner toute la catégorie Promotions, puis supprimer ; garder les contacts."}]})

    fake.script = tidier
    assert await tidy.tidy_skills(member) == {"merged": 1, "removed": 1}
    assert db.val("SELECT user_id FROM skills WHERE id = ?", (a,)) == member["id"]
    assert db.val("SELECT name FROM skills WHERE id = ?", (shared,)) == f"Veille prix partagée {user['id']}"
    assert {s["name"] for s in store.list_skill_trash(member)} == {"Nettoyage Gmail", "Routine de nettoyage Gmail (Audit & Purge)"}
    forget_shared_skills(start)


async def test_skill_tidy_never_folds_everything_at_once(fake, user):
    member = auth.create_user(f"tout{user['id']}-competences@test.fr", "Gert", "motdepasse")
    ids = [skill(member["id"], f"Procédure {i}", f"Étape unique de la procédure numéro {i}.") for i in range(12)]
    fake.script = lambda **k: json.dumps({"merge": [{"ids": ids, "name": "Tout", "description": "Tout faire.",
                                                     "content": "Faire tout ce qu'il faut, dans l'ordre, sans rien oublier."}]})
    assert await tidy.tidy_skills(member) is None
    assert db.val("SELECT COUNT(*) FROM skills WHERE user_id = ?", (member["id"],)) == 12
    assert not store.list_skill_trash(member)


async def test_daily_tidy_reaches_skills_even_when_memories_fail(fake, user, monkeypatch):
    member = auth.create_user(f"jour{user['id']}-competences@test.fr", "Gert", "motdepasse")
    a = skill(member["id"], "Classer une facture Gmail", "Ajouter à Drive depuis le message, puis archiver.")
    b = skill(member["id"], "Facture Gmail vers Drive", "Vérifier dans Drive avant d'importer : pas de doublon.")
    db.insert("skills_trash", user_id=member["id"], name="Vieille procédure", content="Plus utile.", created_at=0,
              deleted_at=now() - 31 * 86400)

    async def broken(u):
        raise RuntimeError("modèle indisponible")

    def tidier(model, system, messages, tools):
        mine = f"=== [{a}] " in last_user_text(messages)
        return json.dumps({"merge": [{"ids": [a, b], "name": "Facture Gmail vers Drive", "description": "Classer une facture.",
                                      "content": "Vérifier dans Drive avant d'importer, ajouter depuis le message, archiver."}]
                           if mine else []})

    monkeypatch.setattr(tidy, "tidy", broken)
    fake.script = tidier
    await tidy.tidy_all()
    assert {s["name"] for s in store.list_skills(member["id"]) if s["user_id"]} == {"Facture Gmail vers Drive"}
    assert "Vieille procédure" not in {s["name"] for s in store.list_skill_trash(member)}  # 30 jours, puis plus rien


async def test_skill_tidy_keeps_a_personal_login_out_of_shared_skills(fake, user):
    """La compétence Doctolib de Franck donnait son adresse de connexion : fusionnée avec la compétence partagée, elle
    l'aurait montrée à toute la famille. Une telle fusion est écartée."""
    start, uid = now(), user["id"]
    shared = skill(None, f"Doctolib partagé {uid}", "Ouvrir https://www.doctolib.fr, puis « Mes rendez-vous ».")
    mine = skill(uid, f"Doctolib de Franck {uid}", "Se connecter avec franck@exemple.fr, puis « Mes rendez-vous ».")
    leak = "Ouvrir https://www.doctolib.fr, se connecter avec franck@exemple.fr, puis « Mes rendez-vous »."
    fake.script = lambda **k: json.dumps({"merge": [{"ids": [shared, mine], "name": "Doctolib", "description": "Rendez-vous.",
                                                     "content": leak}]})
    assert await tidy.tidy_skills(user) == {"merged": 0, "removed": 0}
    assert leak not in {s["content"] for s in store.list_skills(uid)}
    assert {f"Doctolib partagé {uid}", f"Doctolib de Franck {uid}"} <= skill_names(uid)
    forget_shared_skills(start)
