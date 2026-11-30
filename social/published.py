"""Administrator-requested updates to published posts. The original publish checkpoint is immutable."""

import re
from datetime import timedelta

import httpx
from sqlalchemy import func, select

from . import usage
from .adapters import adapter
from .adapters.base import PublishError
from .adapters.published import change, supports
from .config import profiles
from .connections import live_controls_available
from .db import now, uid
from .delivery_privacy import requires_simulation
from .facts import (
    Facts,
    active,
    caption_fact_ids,
    caption_footer,
    composed,
    content_digest,
    hashtag_line,
    part_fact_ids,
    render,
)
from .gate import check_rights, evaluate
from .human_review import lock_delivery
from .lifecycle import PostConflict, lock_post, transition
from .models import Account, FactSheet, Post, PostAvailability, RequestRecord, Transition
from .pipeline import caption_proposal
from .security import digest
from .storage import load_assets

PREFIX = "published-change-"


def records(post):
    return select(RequestRecord).where(
        RequestRecord.post_id == post.id, RequestRecord.step.startswith(PREFIX)
    )


def revision(db, post):
    last = db.scalar(
        select(func.max(RequestRecord.id)).where(
            RequestRecord.post_id == post.id,
            RequestRecord.step.startswith(PREFIX),
            RequestRecord.state == "done",
        )
    )
    return digest(
        [
            post.id,
            post.platform,
            post.account_id,
            post.remote_id,
            post.dry_run,
            post.caption,
            post.parts,
            post.status,
            last,
        ]
    )


def pending(db, post):
    return db.scalar(
        records(post)
        .where(RequestRecord.state.in_(["pending", "uncertain"]))
        .order_by(RequestRecord.id.desc())
    )


def claim(db, post, expected):
    lock_post(db, post)
    db.refresh(post)
    if post.status != "published" or revision(db, post) != expected:
        raise PostConflict("The published post changed. Reopen it to review the current version.")
    if pending(db, post):
        raise PostConflict("A previous update needs confirmation. Check its outcome first.")


def facts_for(db, post):
    return Facts.model_validate(db.get(FactSheet, post.facts_id).document)


def editable_parts(settings, post, facts):
    parts = [{"text": p["text"], "fact_ids": part_fact_ids(p)} for p in post.parts or []]
    if not parts:
        ids = post.fact_ids or []
        # Topical hashtags follow the brand hashtag on the last line; keep them editable as their own line.
        last = post.caption.rsplit("\n\n", 1)[-1]
        brand = facts.hashtags.get(post.platform, [])
        topical = [t for t in last.split() if t.lstrip("#") not in brand] if hashtag_line(last) else []
        footer = caption_footer(ids, profiles(settings)[post.platform], facts, post.platform, settings,
                                [t.lstrip("#") for t in topical])
        text = post.caption.removesuffix("\n\n" + "\n\n".join(footer)) if footer else post.caption
        return [{"text": text, "fact_ids": ids}] + ([{"text": " ".join(topical), "fact_ids": []}] if topical else [])
    if not composed(post.parts):
        parts.insert(0, {"text": profiles(settings)[post.platform].lead_in, "fact_ids": []})
    return parts


def context(db, settings, post):
    facts = facts_for(db, post)
    outstanding = pending(db, post)
    return {
        "edit_version": revision(db, post),
        "edit_parts": editable_parts(settings, post, facts),
        "edit_facts": [f for f in facts.facts if f.product in {post.product, "company"} and active(f, now())],
        "direct_caption": supports(db, post, "caption"),
        "direct_delete": supports(db, post, "delete"),
        "pending_change": outstanding,
        "can_reconcile": outstanding and reconcilable(settings, outstanding),
    }


def form_parts(form):
    result = []
    for i, value in enumerate(form.getlist("part_text")):
        if text := str(value).strip():
            ids = list(dict.fromkeys(form.getlist(f"citations_{i}")))
            # A paragraph of only #Tags is the topical hashtags line, shown after the brand hashtag.
            kind = "claim" if ids else "hashtags" if hashtag_line(text) else "copy"
            result.append({"kind": kind, "text": text, "fact_ids": ids})
    return result


def saved_preview(db, post, actor, version, step):
    entry = db.scalar(records(post).where(RequestRecord.step == step))
    if (
        entry
        and entry.state in {"prepared", "rejected"}
        and entry.request["action"] == "caption"
        and entry.request["actor"] == actor
        and entry.request["version"] == version
    ):
        return entry


def new_record(db, post, action, actor, version, state, **details):
    entry = RequestRecord(
        post_id=post.id,
        step=PREFIX + uid(),
        dry_run=post.dry_run,
        state=state,
        request={
            "action": action,
            "actor": actor,
            "version": version,
            "remote_id": post.remote_id,
            "previous_caption": post.caption,
            **details,
        },
    )
    db.add(entry)
    db.flush()
    return entry


@usage.for_post
def rewrite(db, settings, post, version, instructions):
    claim(db, post, version)
    if len(instructions) > 2000:
        raise ValueError("Keep rewrite instructions under 2,000 characters.")
    if None in load_assets(db, post.asset_ids):
        raise ValueError("The original media record is missing. Restore it before requesting a rewrite.")
    try:
        parts, caption = caption_proposal(
            db,
            settings,
            post,
            revision_request=instructions or "Rewrite this caption.",
            previous_caption=post.caption,
        )
    except (KeyError, TypeError) as exc:
        raise ValueError(
            "The writer returned an invalid caption. Try the rewrite again or enter your wording."
        ) from exc
    db.commit()
    return parts, caption


@usage.for_post
def preview(db, settings, post, actor, version, parts):
    claim(db, post, version)
    if None in load_assets(db, post.asset_ids):
        raise ValueError(
            "The original media record is missing. Restore it before reviewing a caption change."
        )
    facts = facts_for(db, post)
    candidate = Post(**{column.key: getattr(post, column.key) for column in Post.__table__.columns})
    candidate.parts, candidate.fact_ids = parts, caption_fact_ids(parts)
    candidate.caption = render(parts, profiles(settings)[post.platform], facts, post.platform, settings)
    if candidate.caption == post.caption:
        raise ValueError("Change the caption before previewing an update.")
    checks, assets = evaluate(db, settings, candidate, live=not post.dry_run, caption_only=True)
    failed = [c for c in checks if not c.passed]
    if failed:
        details = []
        for c in failed:
            reasons = c.details.get("unsupported_claims") or c.details.get("reasons") or []
            details.append(
                c.name.replace("_", " ") + (" — " + " ".join(map(str, reasons))[:400] if reasons else "")
            )
        db.commit()
        raise ValueError("Review the following caption checks. " + ". ".join(details))
    entry = new_record(
        db,
        post,
        "caption",
        actor,
        version,
        "prepared",
        caption=candidate.caption,
        parts=parts,
        content_digest=content_digest(candidate, assets),
        embedding=candidate.embedding,
        embedding_model=candidate.embedding_model,
    )
    db.commit()
    return entry


def finish(db, post, entry, actor, remote_id, *, native):
    data = entry.request
    origin = (
        "Simulated"
        if post.dry_run
        else "Confirmed on platform by admin"
        if native
        else "Confirmed by platform API"
    )
    if data["action"] == "delete":
        transition(db, post, "deleted", origin + " · published post deleted", actor)
    else:
        post.caption, post.parts = data["caption"], data["parts"]
        post.fact_ids = caption_fact_ids(post.parts)
        post.embedding, post.embedding_model = data["embedding"], data["embedding_model"]
        post.approved_digest = post.human_approved_digest = data["content_digest"]
        if post.platform == "x" and not post.dry_run:
            if post.remote_id != remote_id and (availability := db.get(PostAvailability, post.id)):
                db.delete(availability)
            post.remote_id = remote_id
            post.live_url = f"https://x.com/i/status/{remote_id}"
        db.add(
            Transition(
                post_id=post.id,
                from_status="published",
                to_status="published",
                actor=actor,
                reason=origin + " · caption updated",
            )
        )
    entry.state, entry.response = "done", {"remote_id": remote_id, "confirmed_by": actor, "native": native}
    db.commit()


def reconcilable(settings, entry):
    return entry.state == "uncertain" or entry.created_at < now() - timedelta(
        seconds=settings.http_timeout_seconds + 60
    )


def reconcile(db, settings, post, actor, entry_id, outcome, x_id):
    lock_post(db, post)
    db.refresh(post)
    entry = pending(db, post)
    if (
        post.status != "published"
        or not entry
        or str(entry.id) != entry_id
        or not reconcilable(settings, entry)
    ):
        raise PostConflict("Refresh the post to see the current update.")
    if outcome == "unchanged":
        entry.state, entry.response = "rejected", {"verified_unchanged_by": actor}
        db.commit()
    elif outcome == "applied":
        remote = confirmed_id(post, entry.request["action"], x_id)
        finish(db, post, entry, actor, remote, native=True)
    else:
        raise ValueError("Select the outcome you verified on the platform.")


def confirmed_id(post, action, x_id):
    if not post.dry_run and post.platform == "x" and action == "caption":
        if not re.fullmatch(r"[0-9]{1,19}", x_id):
            raise ValueError("Enter the current X post ID from its permalink.")
        return x_id
    return post.remote_id


def verify_x_edit_history(db, selected, post):
    # An ID typed after a native edit must be linked to this publication before an API write.
    history = records(post).where(RequestRecord.state == "done")
    last = db.scalar(history.order_by(RequestRecord.id.desc()).limit(1))
    if not last or not last.response.get("native"):
        return
    first = db.scalar(history.order_by(RequestRecord.id).limit(1))
    try:
        body = selected.direct(
            "GET",
            f"{selected.base}/tweets/{post.remote_id}",
            params={"tweet.fields": "edit_history_tweet_ids"},
        )
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, dict) and data.get("id") == post.remote_id:
            ids = data.get("edit_history_tweet_ids")
            if isinstance(ids, list) and first.request["remote_id"] in ids and post.remote_id in ids:
                return
    except (httpx.RequestError, ValueError, PublishError):
        pass
    raise ValueError(
        "X could not verify that this ID belongs to the original post. Complete the change on X."
    )


def apply(
    db,
    settings,
    post,
    actor,
    version,
    action,
    *,
    entry_id="",
    native=False,
    confirmed=False,
    x_id="",
    client=None,
):
    if not native and not post.dry_run:
        lock_delivery(db)
    claim(db, post, version)
    if action == "caption":
        entry = saved_preview(db, post, actor, version, entry_id)
        if not entry or (entry.state == "rejected" and not native):
            raise PostConflict("Preview the caption again before applying it.")
        data = entry.request
        candidate = Post(**{col.key: getattr(post, col.key) for col in Post.__table__.columns})
        candidate.caption, candidate.parts = data["caption"], data["parts"]
        facts = facts_for(db, post)
        assets = load_assets(db, post.asset_ids)
        if None in assets:
            raise PostConflict("The original media record is missing.")
        at = now()
        rights_ok, _ = check_rights(db, assets, at, live=not post.dry_run)
        if (
            not rights_ok
            or content_digest(candidate, assets) != data["content_digest"]
            or any(not active(f, at) for f in facts.facts if f.id in caption_fact_ids(candidate.parts))
        ):
            raise PostConflict("The source media or facts changed. Preview this caption again.")
        if not post.dry_run and requires_simulation(db, post):
            raise ValueError("This post's permissions restrict it to simulation.")
    elif action == "delete":
        if not confirmed:
            raise ValueError("Confirm deletion of this published post.")
        entry = new_record(db, post, action, actor, version, "prepared")
    else:
        raise ValueError("Unknown published post action.")
    if native and not confirmed:
        raise ValueError("Confirm that you completed this change on the original platform.")
    if native or post.dry_run:
        finish(db, post, entry, actor, confirmed_id(post, action, x_id), native=native)
        return
    if not supports(db, post, action):
        raise ValueError("Complete the change on the platform, then confirm it here.")
    account = db.get(Account, post.platform)
    selected = adapter(settings, db, post, client)
    try:
        if not account.external_id or account.external_id != post.account_id or not selected.connected():
            raise ValueError("Reconnect the account that published this post.")
        if selected.dry or not live_controls_available(settings):
            raise ValueError(
                "Enable authenticated live access for the original account before changing its posts."
            )
        try:
            selected.guard()
        except PublishError as exc:
            raise ValueError(str(exc)) from None
        if post.platform == "x":
            verify_x_edit_history(db, selected, post)
        entry.state, entry.created_at = "pending", now()
        db.commit()  # Durable intent before the external mutation. A second submit cannot replay it.
        lock_post(db, post)
        db.refresh(entry)
        if entry.state != "pending":
            raise PostConflict("This update has already been handled.")
        try:
            remote = change(selected, post, action, entry.request.get("caption"))
        except PublishError as exc:
            entry.state = "uncertain" if exc.kind == "ambiguous" else "rejected"
            entry.response = {"message": str(exc)}
            db.commit()
            raise ValueError(str(exc)) from None
        finish(db, post, entry, actor, remote, native=False)
    finally:
        if client is None:
            selected.client.close()
