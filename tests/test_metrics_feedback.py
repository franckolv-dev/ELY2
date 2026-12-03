"""Une routine planifiée n'est pas une insatisfaction de l'utilisateur."""
import json

from ely.db import db, now
from ely.selfdev.metrics import collect, report


def test_metrics_distinguishes_feedback_from_scheduled_instructions(user):
    cid = db.insert("conversations", user_id=user["id"], title="Routine Gmail", created_at=now(), updated_at=now())
    for kind, text in (
        ("scheduled", "[Tâche planifiée #2] Si erreur, ne touche pas aux factures."),
        ("relaunch", "Recommence sans dire que c'est fait, si erreur."),
        ("control", "Tu n'as pas terminé la routine."),
        (None, "Tu t'es trompé sur la facture."),
    ):
        data = {"role": "user", "content": text}
        if kind:
            data["kind"] = kind
        db.insert("messages", conversation_id=cid, role="user", data=json.dumps(data), created_at=now())
    complaints = collect(1)["complaints"]
    assert len(complaints) == 1, complaints
    assert "Tu t'es trompé" in complaints[0]
    text = report(1)
    assert "Tu t'es trompé" in text
    assert "Si erreur" not in text
