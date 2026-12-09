"""The weekly review in words: the analysis as short paragraphs and lists, and the recommendations apart.

The review agent writes plain text and structured fields, and it refers to Studio records by ID. Each ID
is shown as the name people see in Studio, and the full record stays available for troubleshooting.
"""

import re
from urllib.parse import quote

from sqlalchemy import select

from ..config import platform_name
from ..models import MediaCampaign
from .models import AdDecision, AdEvent, AdExperiment, AdLine, AdLineRequest, AdPlaybook, TargetingAdvice
from .platforms import PAID_ONLY

UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
# An ID with the word for its kind before it ("line 1a2b…"). A known ID's name says what it is.
NAMED_ID = re.compile(r"\b(?:(?:line|decision|experiment|test|campaign|event|ID)\s+)?(" + UUID.pattern + ")", re.I)
BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
# A sentence ends at . ! or ? followed by a space and a capital, a figure or an opening mark.
SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9$“\"(])")
SNAKE = re.compile(r"\b[a-z]+(?:_[a-z0-9]+)+\b")

# What a recommendation is about, and where in the Ads Optimizer it's acted on.
KINDS = {
    "budget": ("Budget", "/admin/ads?tab=budgets#ads-allocation"),
    "experiment": ("Test", "/admin/ads?tab=experiments#ads-experiments"),
    "targeting": ("Targeting", "/admin/ads?tab=lines#ads-lines"),
    "creative": ("Creative", "/admin/ads?tab=creative#ads-creative"),
    "convention": ("Event", "/admin/ads?tab=events#ads-conventions"),
    "tracking": ("Tracking", "/admin/ads?tab=connections#crm-leads"),
    "other": ("Other", ""),
}


def platform_label(platform):
    return PAID_ONLY.get(platform) or platform_name(platform)


def line_label(line, campaign_names):
    """A line as people know it: its platform, the Studio campaigns it runs and its reporting ID."""
    campaigns = ", ".join(campaign_names.get(c, "an unknown campaign") for c in line.campaign_ids or [])
    return f"{platform_label(line.platform)} · {campaigns or 'All Studio campaigns'} (reporting ID {line.report_id})"


def names(db):
    """Readable names for the IDs a review can mention: lines, decisions, tests, campaigns and events."""
    campaigns = {c.id: c.name for c in db.scalars(select(MediaCampaign))}
    found = {c_id: f"the {name} campaign" for c_id, name in campaigns.items()}
    lines = {line.id: line_label(line, campaigns) for line in db.scalars(select(AdLine))}
    found |= lines
    for decision in db.scalars(select(AdDecision).order_by(AdDecision.week.desc()).limit(500)):
        found[decision.id] = f"the budget change for {lines.get(decision.line_id, 'a removed line')}"
    for test in db.scalars(select(AdExperiment).order_by(AdExperiment.starts.desc()).limit(200)):
        changed = ", ".join(k.replace("_", " ") for k in test.variant if k != "copy_brief") or "ad"
        found[test.id] = f"the {platform_label(test.platform)} {changed} test"
    found |= {event.id: event.name for event in db.scalars(select(AdEvent))}
    return {key.lower(): value for key, value in found.items()}


def readable(text, found):
    """The review's text with names for IDs and without code formatting or field names."""
    text = NAMED_ID.sub(lambda m: found.get(m.group(1).lower()) or m.group(0)[:-36] + "#" + m.group(1)[:8],
                        str(text or ""))
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\*\*|__", "", text)
    text = re.sub(r"^\s*#+\s*", "", text, flags=re.M)
    return SNAKE.sub(lambda m: m.group(0).replace("_", " "), text).strip()


def paragraphs(text, size=3):
    sentences = [s for s in SENTENCE.split(text.strip()) if s]
    return [{"kind": "p", "text": " ".join(sentences[i:i + size])} for i in range(0, len(sentences), size)]


def blocks(text):
    """Short paragraphs and lists, so a dense summary reads in parts."""
    out = []
    for chunk in re.split(r"\n\s*\n", text.strip()):
        words = []
        for row in chunk.splitlines():
            if not row.strip():
                continue
            if BULLET.match(row):
                out += paragraphs(" ".join(words)) if words else []
                words = []
                item = BULLET.sub("", row).strip()
                if out and out[-1]["kind"] == "list":
                    out[-1]["items"].append(item)
                else:
                    out.append({"kind": "list", "items": [item]})
            else:
                words.append(row.strip())
        out += paragraphs(" ".join(words)) if words else []
    return out


def recommendation(kind, title, detail="", note="", href=None, **extra):
    label, link = KINDS.get(kind, KINDS["other"])
    return {"kind": kind, "label": label, "title": title, "detail": detail, "note": note,
            "href": link if href is None else href} | extra


def view(db, report):
    """The latest review for the Weekly budgets tab, or None before the first one."""
    if not report:
        return None
    data = report.data or {}
    review = data.get("allocation_review") or {}
    found = names(db)
    selected = data.get("reviewed_decisions") or {}
    recommendations = []
    for decision in db.scalars(select(AdDecision).where(AdDecision.id.in_(list(selected)))
                               .order_by(AdDecision.after.desc())):
        line = found.get(decision.line_id, "a removed line")
        if decision.after == 0:
            title = f"Pause {line}"
        else:
            title = f"{'Raise' if decision.after > decision.before else 'Lower'} the daily budget for {line}"
        recommendations.append(recommendation(
            "budget", title, before=decision.before, after=decision.after, status=decision.status))
    for item in review.get("recommendations") or []:
        about = found.get(str(item.get("entity_id") or "").lower(), "")
        recommendations.append(recommendation(
            item.get("kind") or "other", readable(item.get("action"), found), readable(item.get("why"), found),
            note=f"About {about}" if about else ""))
    for item in review.get("creative_briefs") or []:
        target = str(item.get("ad_set_id") or "")
        name = found.get(target.lower()) or next(
            (found[line.id.lower()] for line in db.scalars(select(AdLine).where(
                (AdLine.budget_id == target) | (AdLine.report_id == target)))), readable(target, found))
        recommendations.append(recommendation(
            "creative", f"New creative direction for {name}", readable(item.get("brief"), found),
            note="Based on " + readable(item.get("based_on"), found)))
    for item in review.get("convention_priorities") or []:
        event = str(item.get("event_id") or "")
        recommendations.append(recommendation(
            "convention", f"Consider an ad flight for {found.get(event.lower(), event)}",
            readable(item.get("rationale"), found), href=f"/admin/conventions?event={quote(event)}"))
    return {
        "mode": review.get("review_mode", ""),
        "analysis": blocks(readable(report.narrative, found)),
        "watch": [{"name": found.get(str(w.get("entity_id") or "").lower()) or readable(w.get("entity_id"), found),
                   "reason": readable(w.get("reason"), found)} for w in review.get("watchlist") or []],
        "assumptions": [readable(a, found) for a in review.get("assumptions") or []],
        "recommendations": recommendations,
        "waiting": waiting(db),
        "record": review,
    }


def waiting(db):
    """What the weekly review set up that now waits for a person, with where to act on it."""
    proposed = db.scalars(select(AdExperiment.id).where(AdExperiment.status.in_(("proposed", "drafted")))).all()
    playbook = db.scalars(select(AdPlaybook.id).where(AdPlaybook.status == "pending")).all()
    advice = db.scalars(select(TargetingAdvice.id).where(TargetingAdvice.status == "open")).all()
    paused = db.scalars(select(AdLineRequest.id).join(AdLine, AdLine.id == AdLineRequest.line_id)
                        .where(AdLineRequest.state == "created", AdLine.active.is_(False),
                               AdLine.deleted_at.is_(None))).all()
    return [{"count": n, "text": one if n == 1 else many, "href": href} for n, one, many, href in (
        (len(proposed), "test proposed and not started", "tests proposed and not started", KINDS["experiment"][1]),
        (len(playbook), "style guidance change to approve", "style guidance changes to approve",
         KINDS["experiment"][1]),
        (len(advice), "targeting request to set up on the ad platform",
         "targeting requests to set up on the ad platform", KINDS["targeting"][1]),
        (len(paused), "test line created paused, to check and turn on",
         "test lines created paused, to check and turn on", KINDS["targeting"][1]),
    ) if n]
