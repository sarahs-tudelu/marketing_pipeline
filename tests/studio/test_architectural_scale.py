import pytest
from pydantic import ValidationError

from social.studio.generation.architectural_scale import ScaleAnchor
from social.studio.generation.product_rules import update_canopy_prompt


def anchor(basis="specified", **changes):
    fields = dict(basis=basis, member="fascia face height", landmark="clear doorway height",
                  member_span=8, landmark_span=80, member_source="8-inch fascia",
                  landmark_source="6′-8″ doorway", relationship="")
    return ScaleAnchor(**(fields | changes))


def context(idea):
    return {"system": "canopies", "request_intent": {"admin_idea": idea}, "builder": {"products": [
        {"product_id": "canopies", "rules": [{"instruction": "Selected 8-inch fascia or 4x4 profiles."}]},
        {"product_id": "partitions", "rules": [{"instruction": "A 12-inch panel."}]},
    ]}}


def test_architectural_notation_and_window_specific_dimensions():
    a = anchor()
    a.verify_sources(context("Show a 6′-8″ doorway."), "")
    assert "10%" in a.cue()
    w = anchor(member="deck edge depth", member_span=2.5, member_source="2 1/2-inch deck",
               landmark="window height", landmark_span=48, landmark_source="4 ft window")
    w.verify_sources(context("2 1/2-inch deck near a 4 ft window"), "")
    assert "5.21%" in w.cue() and "door" not in w.cue()
    with pytest.raises(ValueError, match="landmark"):
        anchor(landmark_span=8).verify_sources(context("Show a 6′-8″ doorway."), "")
    with pytest.raises(ValueError, match="landmark"):
        anchor(landmark_span=8, landmark_source="8″ doorway").verify_sources(context("6′-8″ doorway"), "")


def test_alternatives_apply_only_to_the_selected_product_and_setting():
    anchor("staged_door").verify_sources(context("New hotel entry."), "")
    with pytest.raises(ValueError, match="supplied dimensions"):
        anchor("staged_door").verify_sources(context("Existing 96-inch doorway."), "")
    with pytest.raises(ValueError, match="fictional"):
        anchor("staged_door", landmark="window height").verify_sources(context("New hotel entry."), "")
    with pytest.raises(ValueError, match="matching brief or Builder"):
        anchor(member_span=12, member_source="12-inch panel").verify_sources(context("6′-8″ doorway"), "")
    with pytest.raises(ValueError, match="matching brief"):
        anchor(member_span=42, member_source="42-inch frame").verify_sources(context("6′-8″ doorway"), "")
    with pytest.raises(ValueError, match="member dimension"):
        anchor(member="hanger rod diameter").verify_sources(context("6′-8″ doorway"), "")
    with pytest.raises(ValueError, match="landmark"):
        anchor(landmark="window height").verify_sources(context("6′-8″ doorway"), "")


def test_photo_ratios_use_only_selected_evidence_and_never_assign_physical_dimensions():
    a = anchor("photo", member_span=15, landmark_span=300, member_source="Edges of the wall-side fascia.",
               landmark_source="Head to sill beside the same wall-side edge.")
    with pytest.raises(ValueError, match="selected construction reference"):
        a.verify_sources({}, "")
    a.verify_sources({}, "selected-photo")
    assert "5%" in a.cue() and " in)" not in a.cue()
    d = anchor("drawing")
    d.verify_sources({}, "selected-drawing")
    with pytest.raises(ValueError, match="drawing labels"):
        anchor("drawing", landmark_span=96).verify_sources({}, "selected-drawing")


def test_closeup_and_repair_keep_only_the_grounded_comparison():
    a = anchor("relative", member="hanger rod", landmark="fascia face", member_span=None, landmark_span=None,
               member_source="Visible upper rod.", landmark_source="Outer face at the connection.",
               relationship="Slim at its fascia attachment")
    a.verify_sources({}, "")
    assert not any(word in a.cue() for word in ("door", "window", "%", " in)"))
    repaired = update_canopy_prompt("🎥" * 1200, "canopies", scale_cue=a.cue())
    assert len(repaired.encode("utf-16-le")) <= 2000 and repaired.count(a.cue()) == 1
    assert update_canopy_prompt(repaired, "canopies", scale_cue=a.cue()) == repaired
    with pytest.raises(ValidationError):
        anchor("relative", member_span=None, landmark_span=None, relationship="Exactly 3 inches thick")


@pytest.mark.parametrize("invalid", [0, -1, float("inf"), float("nan"), None])
def test_invalid_measured_spans_are_rejected(invalid):
    with pytest.raises(ValidationError):
        anchor(member_span=invalid)
