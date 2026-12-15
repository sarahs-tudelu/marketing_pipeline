from copy import deepcopy
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from social.app import create_app
from social.campaigns import import_campaigns
from social.facts import Facts, active, load_facts, save_facts
from social.models import FactSheet, MediaCampaign, Post
from social.studio.planning.creative_brief import CreativeBrief
from social.studio.series import TULIA, next_slot, series_status
from social.studio.tulia_facts import capabilities, with_tulia_facts


def test_upgrade_is_additive_and_only_for_tulia(db, settings, monkeypatch):
    base = load_facts(db, Path("config/facts.tudelu-2026-11-17-builder-v2.yaml"))
    original = deepcopy(base.document)
    db.commit()
    imported = import_campaigns(db, settings, TULIA)
    mini, build = [db.get(MediaCampaign, entry["id"]) for entry in imported["campaigns"]]
    updated = db.get(FactSheet, mini.brief["facts_id"])
    assert updated.id != base.id == build.brief["facts_id"]
    assert updated == with_tulia_facts(db, base) == with_tulia_facts(db, updated)
    assert base.document == original
    assert updated.document["facts"][:len(original["facts"])] == original["facts"]
    assert updated.document["visual_guidance"] == original["visual_guidance"]
    product = next(p for p in updated.document["products"] if p["id"] == "design_studio")
    facts = Facts.model_validate(updated.document)
    new = [f for f in facts.facts if f.id in capabilities()["claims"]]
    assert len(new) == 16
    for f in new:
        record = product["claim_provenance"][f.id]
        assert record["limits"] and record["source_files"] and record["episodes"]
        assert f.product == "design_studio" and f.kind == "claim" and "$" not in f.text
        assert not active(f, datetime(2026, 12, 14))
        assert active(f, datetime(2026, 12, 15))
    monkeypatch.setattr("social.studio.series.now", lambda: datetime(2026, 12, 15))
    assert series_status(db, mini)["expires"].isoformat() == "2026-12-17"
    monkeypatch.setattr("social.studio.series.now", lambda: datetime(2027, 1, 1))
    assert series_status(db, mini)["expires"] is None
    assert next_slot(db, mini, CreativeBrief.model_validate(mini.brief))[1].product == "canopies"
    with pytest.raises(ValueError, match="current approved facts"):
        next_slot(db, build, CreativeBrief.model_validate(build.brief))


def test_existing_campaign_upgrade_preserves_position_and_checks_revision(db, settings):
    base = save_facts(db, {"version": "current", "brand_voice": "Clear", "hashtags": {}, "facts": []})
    db.commit()
    imported = import_campaigns(db, settings, TULIA)
    mini, build = [db.get(MediaCampaign, entry["id"]) for entry in imported["campaigns"]]
    mini.brief = mini.brief | {"facts_id": base.id}
    mini.sequence = 8
    db.commit()
    with TestClient(create_app(settings)) as client:
        url = f"/forms/media-campaigns/{mini.id}/tulia-facts"
        assert "Add verified Tulia facts" in client.get("/admin/media-studio").text
        assert client.post(url, data={"facts_id": base.id}).status_code == 403
        data = {"csrf": client.get("/api/session").json()["csrf"], "facts_id": base.id}
        assert client.post(url.replace(mini.id, build.id), data=data).status_code == 400
        response = client.post(url, data=data)
        assert response.status_code == 200 and "Add verified Tulia facts" not in response.text
        assert client.post(url, data=data).status_code == 409
    db.refresh(mini)
    assert not mini.enabled and mini.sequence == 8 and mini.brief["facts_id"] != base.id
    assert not db.scalar(select(Post))
    assert len(db.scalars(select(FactSheet).where(FactSheet.version.like("current%"))).all()) == 2


def test_demo_and_conflicting_claims_are_not_upgraded(db):
    base = {"brand_voice": "Clear", "hashtags": {}, "facts": []}
    demo = save_facts(db, base | {"version": "demo", "demo_only": True})
    with pytest.raises(ValueError, match="non-demo"):
        with_tulia_facts(db, demo)
    sheet = save_facts(db, base | {"version": "other", "facts": [
        {"product": "company", "id": "TM01", "text": "Existing approved wording."},
    ]})
    with pytest.raises(ValueError, match="conflict"):
        with_tulia_facts(db, sheet)
