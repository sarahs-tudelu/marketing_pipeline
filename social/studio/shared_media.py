"""Share a finished rendition within one Studio batch, keeping one post per destination."""

from collections import Counter

from sqlalchemy import case, or_, select
from sqlalchemy.orm import aliased

from social.ads.platforms import PAID_ONLY

from ..config import PLATFORMS, REAL_MEDIA_ONLY, VIDEO_ONLY, platform_name
from ..db import now
from ..models import Account, Asset, MediaJob, Post
from .generation.video_shape import brief_shape, fits_shape, video_size

VISUAL_DIRECTION = ("concept", "direction", "use_case", "seed")
FAILED_SOURCES = ("failed", "uncertain", "cancelled")


class SharedMediaUnavailable(ValueError):
    """This destination needs to render from its own brief."""


def independent_brief(job):
    return {k: v for k, v in job.brief.items()
            if k not in {"render_peers", "shared_render_from", "shared_render_platform"}}


def media_platform(job):
    """The platform profile used to make the media. A console ad can reuse another platform's video."""
    return job.brief.get("render_platform", job.platform)


def revision_platforms(post, source):
    if post.ad_only and post.platform in PAID_ONLY:
        return [media_platform(source)]
    return list(source.brief.get("media_destinations", [post.platform]))


def set_ad_revision_profile(db, job, post, source):
    from .editing.clip_replace import source_job

    platform = media_platform(source)
    if len(post.asset_ids) == 1:
        asset_id = post.asset_ids[0]
    else:
        asset_id = next((key for key in post.asset_ids if source_job(db, post, asset_ids=[key]) == source), None)
    if not asset_id:
        raise ValueError("The ad no longer uses the source media for this revision.")
    job.brief = job.brief | {
        "render_platform": platform, "platforms": [platform], "ad_only": source.brief.get("ad_only", False),
        "replaces": job.brief["replaces"] | {"asset_id": asset_id},
    }


def restore_ad_revision_profile(db, job):
    """Recover the original rendering instructions for console revisions saved before the profile was recorded."""
    replaced = job.brief.get("replaces")
    if not replaced or job.platform not in PAID_ONLY or "render_platform" in job.brief:
        return
    post = db.get(Post, replaced["post_id"])
    if post and post.ad_only and post.platform == job.platform:
        from .editing.clip_replace import source_job

        source = source_job(db, post)
        if not source or source.id != replaced.get("media_job_id"):
            raise ValueError("The source media for this ad revision has changed. Review its draft before continuing.")
        set_ad_revision_profile(db, job, post, source)


def render_platform(platforms, profiles, *, video, shapes=None):
    """Use the strictest source policy and prefer a framing usable by most destinations: each one's own, or the
    video shape the idea asks for it (see social/studio/generation/video_shape.py)."""
    shapes = shapes or {}
    sizes = {p: video_size(v, shapes.get(p) or shapes.get("", "")) if video else (v.image_width, v.image_height)
             for p, v in profiles.items()}
    counts = Counter(sizes[p] for p in platforms)
    return min(platforms, key=lambda p: (p not in REAL_MEDIA_ONLY, -counts[sizes[p]], not (video and p == "facebook")))


def bind_destinations(db, owner, members):
    db.flush()
    if len(members) == 1:
        return
    owner.brief = owner.brief | {"media_destinations": {member.platform: member.id for member in members}}
    for member in members:
        if member.id != owner.id:
            member.state = "waiting_media"
            member.brief = {k: member.brief[k] for k in (
                "campaign", "platforms", "kind", "workflow", "ad_only", "replaces", "prompted_by", "prompted_by_label",
            ) if k in member.brief} | {"media_owner_id": owner.id}


def media_enabled(db, job):
    return any(not db.get(Account, p, populate_existing=True).paused
               for p in job.brief.get("media_destinations", [job.platform]))


def has_live_destination(db, settings, job):
    return any(settings.wants_live(p, db.get(Account, p)) for p in job.brief.get("media_destinations", [job.platform]))


def occurrence_jobs(db, member):
    """Find this version's siblings, including individually revised posts from older releases."""
    seen = set()
    while member.id not in seen:
        seen.add(member.id)
        original = (member.brief.get("replaces") or {}).get("post_id")
        if not original:
            break
        previous = db.scalar(select(MediaJob).where(MediaJob.post_id == original).order_by(MediaJob.created_at.desc()).limit(1))
        if not previous:
            break
        member = previous
    base = MediaJob.id == member.id
    if member.batch_key and member.batch_key.endswith(":" + member.platform):
        prefix = member.batch_key.rsplit(":", 1)[0]
        base = MediaJob.batch_key.in_([f"{prefix}:{p}" for p in PLATFORMS])
    family = select(MediaJob.id, MediaJob.post_id).where(base).cte(recursive=True)
    newer = select(MediaJob.id, MediaJob.post_id).join(
        family, MediaJob.brief[("replaces", "post_id")].as_string() == family.c.post_id
    ).where(MediaJob.state != "cancelled")
    return MediaJob.id.in_(select(family.union(newer).c.id))


def share_revision(db, post, created, actor, source):
    """Hold the current unpublished versions of this occurrence, and bind them to one revision."""
    from social.publishing.human_review import (
        UNPUBLISHED_STATES,
        delivery_reported,
        possible_delivery_requests,
        require_unpublished,
    )
    from social.publishing.lifecycle import lock_post, transition

    from .editing.clip_replace import replacement

    require_unpublished(db, post)
    created.brief = {k: v for k, v in independent_brief(created).items()
                     if k not in {"media_destinations", "media_owner_id", "rendition_of_job_id", "render_platform"}}
    if post.ad_only and post.platform in PAID_ONLY:
        set_ad_revision_profile(db, created, post, source)
        return
    member = db.scalar(select(MediaJob).where(MediaJob.post_id == post.id).order_by(MediaJob.created_at.desc()).limit(1))
    if not member:
        return

    # Capture each destination's review policy before putting its old version on hold.
    def revision_workflow(original):
        if not created.brief["replaces"].get("auto_attempt"):
            return "immediate"
        db.refresh(original, ["human_review_required", "ad_only"])
        return "immediate" if original.human_review_required or original.ad_only else "automatic"

    created.brief = created.brief | {"workflow": revision_workflow(post)}
    peers = db.scalars(select(Post).join(MediaJob, MediaJob.post_id == Post.id).where(
        occurrence_jobs(db, member), Post.id != post.id,
        Post.status.in_(UNPUBLISHED_STATES), Post.id.not_in(possible_delivery_requests())
    ).order_by(Post.id)).all()
    members = [created]
    for peer in peers:
        if delivery_reported(peer):
            continue
        # An older batch could have assigned different formats to its destinations.
        if peer.platform in REAL_MEDIA_ONLY and created.brief.get("operation") != "real":
            raise ValueError("Start this shared revision from the Pinterest real project post so every platform can use its media.")
        if peer.platform in VIDEO_ONLY and (created.brief.get("operation") == "image" or created.brief.get("real_format") == "photo"):
            raise ValueError(f"Start this shared revision from the {platform_name(peer.platform)} video so every platform can use its media.")
        lock_post(db, peer)
        require_unpublished(db, peer)
        if replacement(db, peer):
            raise ValueError("Another revision is already in progress for this idea. Open its current media job.")
        workflow = revision_workflow(peer)
        peer.human_review_required = True
        peer.human_approved_digest = peer.approved_digest = ""
        peer.scheduled_at = peer.next_attempt_at = None
        if peer.status != "held":
            transition(db, peer, "held", "Waiting for the shared media revision requested for this idea.", actor)
        destination = MediaJob(
            platform=peer.platform, campaign_id=created.campaign_id,
            batch_key=created.batch_key.rsplit(":", 1)[0] + ":" + peer.platform,
            brief={"platforms": [peer.platform], "campaign": peer.campaign, "kind": peer.kind,
                   "ad_only": peer.ad_only, "workflow": workflow,
                   "replaces": created.brief["replaces"] | {"post_id": peer.id}}, state="waiting_media",
        )
        db.add(destination)
        members.append(destination)
    if len(members) > 1:
        bind_destinations(db, created, members)


def runnable_jobs(db, limit, at):
    """Apply the tick limit only to jobs that can make progress."""
    source = aliased(MediaJob)
    destination = aliased(MediaJob)
    account = aliased(Account)
    active_destination = select(destination.id).join(account, account.platform == destination.platform).where(
        destination.brief["media_owner_id"].as_string() == MediaJob.id,
        destination.state == "waiting_media", account.paused.is_(False),
    ).exists()
    retry_at = MediaJob.brief["runway_retry_at"].as_string()
    priority = case((MediaJob.brief["workflow"].as_string() == "immediate", 0), else_=1)
    query = (
        select(MediaJob)
        .join(Account, Account.platform == MediaJob.platform)
        .outerjoin(source, source.id == MediaJob.brief["shared_render_from"].as_string())
        .where(
            or_(Account.paused.is_(False), active_destination),
            MediaJob.state.in_(["queued", "submitting", "running", "rendering"]),
            MediaJob.brief["media_owner_id"].as_string().is_(None),
            or_(source.id.is_(None), source.state.in_(("complete", *FAILED_SOURCES))),
            or_(MediaJob.state != "queued", retry_at.is_(None), retry_at <= at.isoformat()),
        )
        .order_by(priority, MediaJob.created_at)
        .limit(limit)
    )
    seen = set()
    for job in db.scalars(query).all():
        if job.brief.get("media_owner_id"):
            continue  # An earlier row in this tick adopted the old batch.
        if job.state == "queued" and job.brief.get("render_peers"):
            job = _next_shared_job(db, job)
        if job and job.id not in seen:
            seen.add(job.id)
            yield job


def _next_shared_job(db, job):
    """The single publishing worker elects an active renderer before any paid work.

    Persist the choice across ticks and restarts. When a source stops, its remaining
    destinations elect another renderer without touching the stopped provider task.
    """
    source_id = job.brief.get("shared_render_from")
    if source_id:
        source = db.get(MediaJob, source_id)
        if source and source.state not in FAILED_SOURCES:
            return job if source.state == "complete" else None
    peers = job.brief["render_peers"]
    query = (
        select(MediaJob, Account.paused)
        .join(Account, Account.platform == MediaJob.platform)
        .where(MediaJob.id.in_(peers), MediaJob.state.in_(["planned", "queued"]))
        .order_by(MediaJob.id)
        .with_for_update(of=MediaJob)
        .execution_options(populate_existing=True)
    )
    members = [(member, paused) for member, paused in db.execute(query)
               if member.brief.get("render_peers") and member.brief.get("shared_render_from") == source_id]
    active = {member.id: member for member, paused in members if member.state == "queued" and not paused}
    source = next((active[i] for i in peers if i in active), None)
    if source is None:
        db.rollback()
        return None
    # A wholly unstarted batch with one common brief can use the new shared job.
    # Older partially rendered batches retain their recorded provider work and recovery path.
    if not source_id and len(members) == len(peers) and all(
        not (m.task_id or m.task_history or m.submitted_at or m.output_asset_id or m.post_id or m.error)
        and not any(key in m.brief for key in ("prompt_writer", "failed_tasks", "real_edit", "replaces"))
        and not m.source_asset_ids for m, _ in members
    ):
        prefix = job.batch_key.rsplit(":", 1)[0]
        all_ids = db.scalars(select(MediaJob.id).where(MediaJob.batch_key.in_([f"{prefix}:{p}" for p in PLATFORMS])))
        if set(all_ids) == set(peers):
            source = next((m for m, _ in members if m.platform in REAL_MEDIA_ONLY), source)
            source.brief = independent_brief(source)
            source.state = "queued"
            bind_destinations(db, source, [m for m, _ in members])
            db.commit()
            return source
    for member, _ in members:
        if member.id == source.id:
            member.brief = independent_brief(member)
        else:
            member.brief = member.brief | {
                "shared_render_from": source.id,
                "shared_render_platform": source.platform,
            }
    db.commit()
    return source


def check_shared_source(db, source, asset, *, live, public):
    from ..storage import load_assets
    from .editing.real_sources import _cleared

    if not asset or asset.removed_at or (asset.rights_expire_at and asset.rights_expire_at <= now()):
        raise SharedMediaUnavailable("The shared media is missing, removed, or its usage rights have expired.")
    if source.brief.get("real_edit"):
        originals = load_assets(db, source.source_asset_ids)
        if any(not a or a.removed_at or not _cleared(a, live=live, public=public) for a in originals):
            raise SharedMediaUnavailable("A source used in the shared edit is no longer eligible.")


def compatible_render(db, job, source, profile, *, live=False):
    from social.assets.provenance import real_drive_media_error
    from social.publishing.gate import media_errors

    if not source or source.state != "complete" or not source.output_asset_id:
        raise SharedMediaUnavailable("The source job has no completed output.")
    asset = db.get(Asset, source.output_asset_id)
    check_shared_source(db, source, asset, live=live or job.brief.get("execution_mode") == "live",
                        public=job.brief.get("rights") != "not_public")
    if job.platform in REAL_MEDIA_ONLY and (error := real_drive_media_error(db, [asset])):
        raise SharedMediaUnavailable(error)
    # A destination the idea asks another video shape for needs its own copy.
    wanted = brief_shape(source.brief, job.platform) if asset.media["mime"].startswith("video/") else ""
    if not media_errors([asset], profile, job.platform) and fits_shape(asset.media, wanted):
        return source, asset
    # A previous destination may already have made the alternate size this one needs.
    others = set(job.brief["render_peers"]) - {job.id, source.id}
    if others:
        query = (
            select(MediaJob, Asset)
            .join(Asset, Asset.id == MediaJob.output_asset_id)
            .where(
                MediaJob.id.in_(others),
                MediaJob.state == "complete",
                MediaJob.brief["rendition_of_job_id"].as_string() == source.id,
                MediaJob.brief["shared_render_from"].as_string().is_(None),
                Asset.removed_at.is_(None),
                or_(Asset.rights_expire_at.is_(None), Asset.rights_expire_at > now()),
            )
        )
        for peer, alternate in db.execute(query):
            if (not media_errors([alternate], profile, job.platform) and fits_shape(alternate.media, wanted)
                    and (job.platform not in REAL_MEDIA_ONLY or not real_drive_media_error(db, [alternate]))):
                return peer, alternate
    return None
