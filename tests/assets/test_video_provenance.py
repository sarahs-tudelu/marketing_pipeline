import hashlib
import io
import struct

import av
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from social.adapters import ADAPTERS
from social.adapters.base import PublishError
from social.app import create_app
from social.assets.image_provenance import TYPES, declaration_xmp, inspect_xmp
from social.assets.video_provenance import (
    C2PA_UUID,
    XMP_UUID,
    declared_video,
    matches_video_declaration,
    prepare_video_declarations,
    read_video_provenance,
)
from social.facts import content_digest
from social.models import Asset, MediaJob, RequestRecord
from social.providers import Providers
from social.publishing.gate import check_disclosure, run_gate
from social.publishing.human_review import approve
from social.publishing.pipeline import draft, generate
from social.storage import ingest, storage
from social.studio.editing.clip_replace import source_job
from tests.studio.test_video_rules import HOUSE_TAGS, house_video


@pytest.fixture(scope="module")
def mp4():
    return house_video(seconds=1)


def box(kind, payload, size=None):
    return struct.pack(">I4s", 8 + len(payload) if size is None else size, kind) + payload


@pytest.mark.parametrize("source", list(TYPES))
def test_standard_packet_on_exact_mp4(mp4, source):
    checksum = hashlib.sha256(mp4).hexdigest()
    marked = declared_video(mp4, source, "video model", checksum)
    assert marked.startswith(mp4)
    result = read_video_provenance(marked)
    assert result["digital_source_type"] == TYPES[source] and not result["signature_verified"]
    assert result["derived_from"] == "urn:sha256:" + checksum and result["ai_system"] == "video model"
    with av.open(io.BytesIO(marked), options={"export_xmp": "1"}) as container:
        assert inspect_xmp(container.metadata)["digital_source_type"] == TYPES[source]
    assert declared_video(marked, source, "video model", checksum) is None


def test_only_file_level_unambiguous_xmp_can_verify(mp4):
    checksum = hashlib.sha256(mp4).hexdigest()
    xml = declaration_xmp("ai_generated", "model", checksum)
    packet = box(b"uuid", XMP_UUID + xml)
    assert not read_video_provenance(mp4 + box(b"mdat", packet))["ai_declared"]
    assert not read_video_provenance(mp4 + box(b"uuid", bytes(16) + xml))["ai_declared"]
    assert not read_video_provenance(mp4 + packet * 2)["ai_declared"]
    assert not read_video_provenance(mp4 + packet + b"truncated")["ai_declared"]
    assert not read_video_provenance(mp4 + box(b"uuid", XMP_UUID + xml, size=0xFFFFFFFF))["ai_declared"]
    extended = struct.pack(">I4sQ", 1, b"uuid", 32 + len(xml)) + XMP_UUID + xml
    assert read_video_provenance(mp4 + extended)["ai_declared"]
    zero = mp4 + box(b"free", b"padding", size=0)
    assert read_video_provenance(declared_video(zero, "ai_edited", "model", checksum))["ai_declared"]
    signed = mp4 + box(b"uuid", C2PA_UUID + b"manifest")
    assert read_video_provenance(signed)["c2pa_present"]
    assert declared_video(signed, "ai_generated", "model", checksum) is None


@pytest.fixture
def old_post(db, settings, post, mp4):
    source = ingest(
        db,
        settings,
        mp4,
        "legacy.mp4",
        source="ai_edited",
        generator="recorded-model",
        prompt="A pergola by a pool",
        rights="public",
        owner="Tudelu",
        tags=HOUSE_TAGS,
    )
    post.asset_ids, post.ai_disclosure, post.human_review_required = [source.id], True, True
    post.status = "held"
    db.commit()
    return post, source


def test_held_post_recheck_prepares_verified_copy_for_review(db, settings, old_post, mp4):
    post, source = old_post
    before = post.caption
    source.media = source.media | {
        "visual_summary": {"asset_checksum": source.checksum, "summary": "Poolside pergola."}
    }
    db.commit()
    assert not check_disclosure(post, [source], live=True, settings=settings)[0]
    with TestClient(create_app(settings)) as client:
        form = {"csrf": client.get("/api/session").json()["csrf"]}
        response = client.post(f"/forms/posts/{post.id}/check", data=form)
        assert response.status_code == 200
        db.refresh(post)
        assert post.status == "awaiting_review" and post.caption == before
        copy = db.get(Asset, post.asset_ids[0])
        assert source.id != copy.id and copy.tags["source_asset_ids"] == [source.id]
        assert (copy.generator, copy.prompt, copy.owner, copy.rights) == (
            source.generator,
            source.prompt,
            source.owner,
            source.rights,
        )
        assert copy.tags["end_card"] == source.tags["end_card"]
        assert copy.media["visual_summary"] == {
            "asset_checksum": copy.checksum,
            "source_asset_checksum": source.checksum,
            "summary": "Poolside pergola.",
        }
        assert storage(settings).read(source.storage_key) == mp4
        assert check_disclosure(post, [copy], live=True, settings=settings)[0]
        total = db.scalar(select(func.count()).select_from(Asset))
        assert client.post(f"/forms/posts/{post.id}/check", data=form).status_code == 200
        db.refresh(post)
        assert post.asset_ids == [copy.id] and db.scalar(select(func.count()).select_from(Asset)) == total
        assert not db.scalar(select(RequestRecord.id).where(RequestRecord.post_id == post.id))
        assert not post.human_approved_digest

    selected = ADAPTERS["linkedin"](settings, db, post)
    selected.dry = False
    try:
        selected.validate_payload(post)
        storage(settings).path(copy.storage_key).write_bytes(mp4)
        with pytest.raises(PublishError, match="checksum"):
            selected.validate_payload(post)
    finally:
        selected.client.close()


def test_generation_lookup_follows_only_the_recorded_disclosure_source(db, settings, old_post):
    post, source = old_post
    job = MediaJob(
        platform=post.platform, batch_key="source", brief={}, output_asset_id=source.id, state="complete"
    )
    db.add(job)
    assert prepare_video_declarations(db, settings, post)
    copy = db.get(Asset, post.asset_ids[0])
    assert source_job(db, post) == job
    copy.media = copy.media | {"embedded_provenance": {"derived_from": "urn:sha256:unrelated"}}
    assert source_job(db, post) is None


def test_approval_of_unmarked_media_requires_review_of_new_digest(db, settings, old_post):
    post, source = old_post
    post.status = "awaiting_review"
    db.commit()
    old_digest = content_digest(post, [source])
    approve(db, settings, post, "reviewer", old_digest)
    assert post.status == "awaiting_review" and post.approved_digest != old_digest
    assert not post.human_approved_digest


def test_conflicting_declaration_and_checksum_are_not_repaired(db, settings, old_post, mp4):
    post, source = old_post
    marked = declared_video(mp4, "ai_generated", "other", source.checksum)
    conflicting = ingest(
        db,
        settings,
        marked,
        "conflict.mp4",
        source="ai_edited",
        generator="declared",
        prompt=source.prompt,
        rights="public",
        tags=HOUSE_TAGS,
    )
    post.asset_ids = [conflicting.id]
    assert not prepare_video_declarations(db, settings, post)
    assert not check_disclosure(post, [conflicting], live=True, settings=settings)[0]
    with pytest.raises(ValueError, match="IPTC AI declaration"):
        ingest(db, settings, marked, "misclassified.mp4", rights="public")
    post.asset_ids = [source.id]
    storage(settings).path(source.storage_key).write_bytes(marked)
    assert not prepare_video_declarations(db, settings, post)
    assert "checksum" in check_disclosure(post, [source], live=True, settings=settings)[1]["reasons"][0]


@pytest.mark.parametrize("platform", ["instagram", "facebook", "x", "tiktok", "pinterest"])
def test_other_routes_keep_original_asset(db, settings, old_post, platform):
    post, source = old_post
    post.platform = platform
    assert not prepare_video_declarations(db, settings, post) and post.asset_ids == [source.id]


@pytest.mark.parametrize("platform", ["google", "microsoft", "reddit", "youtube"])
def test_paid_destination_rechecks_the_exact_disclosure_copy(db, settings, old_post, platform):
    original_post, source = old_post
    post = draft(db, platform, original_post.campaign, [source.id], original_post.facts_id, ad_only=True)
    post.ai_disclosure = True
    assert prepare_video_declarations(db, settings, post)
    copy = db.get(Asset, post.asset_ids[0])
    assert check_disclosure(post, [copy], live=True, settings=settings)[0]
    assert matches_video_declaration(db, settings, source, copy)
    assert not prepare_video_declarations(db, settings, post)

    # A correctly declared copy used by another destination can be reused, but tags alone
    # cannot authorize different footage even when the embedded source ID is the same.
    copy.tags = copy.tags | {"rendition": copy.tags["rendition"] | {"platform": "linkedin"}}
    assert matches_video_declaration(db, settings, source, copy)
    job = MediaJob(
        platform=original_post.platform,
        batch_key="source",
        brief={},
        output_asset_id=source.id,
        state="complete",
    )
    db.add(job)
    assert source_job(db, post) == job
    copy.checksum = source.checksum
    assert not matches_video_declaration(db, settings, source, copy)


def test_paid_recheck_in_live_mode_holds_conflicting_declaration(db, settings, old_post, mp4, monkeypatch):
    original_post, source = old_post
    marked = declared_video(mp4, "ai_generated", source.generator, source.checksum)
    conflict = ingest(
        db,
        settings,
        marked,
        "conflict.mp4",
        source=source.source,
        generator=source.generator,
        prompt=source.prompt,
        rights=source.rights,
        tags=HOUSE_TAGS,
    )
    post = draft(db, "google", original_post.campaign, [conflict.id], original_post.facts_id, ad_only=True)
    generate(db, settings, post)
    providers = Providers(settings.model_copy())
    monkeypatch.setattr("social.publishing.gate.Providers", lambda _: providers)
    settings.ai_mode = "live"
    checks = run_gate(db, settings, post)
    disclosure = next(c for c in checks if c.name == "disclosure")
    assert post.status == "held" and post.asset_ids == [conflict.id]
    assert not disclosure.passed and not disclosure.details["metadata_verified"]
