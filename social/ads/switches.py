"""What Studio may do without a person.

Each switch allows or withholds one kind of action. An administrator sets them under Ads Optimizer →
Automation. A switch only removes the wait for a person: every check, limit and stop that applies to
the person's own action applies to Studio's.
"""

from dataclasses import dataclass
from datetime import datetime

from ..db import now
from .data import audit, locked_policy, policy

# The name recorded when Studio acts where a person otherwise would.
ACTOR = "automation"


@dataclass(frozen=True)
class Switch:
    key: str
    group: str
    label: str
    allows: str
    default: bool = False


AGENT, REVIEWS, EXPERIMENTS = "Weekly review agent", "Reviews", "Experiments"
SWITCHES = (
    Switch("agent_experiments", AGENT, "Plan experiments",
           "The weekly review proposes experiments and has both arms' ads written and checked.", True),
    Switch("agent_test_lines", AGENT, "Create test lines",
           "The weekly review creates paused test lines on Meta, LinkedIn, X, TikTok, Pinterest, Google Ads, ChatGPT Ads and Reddit for an "
           "experiment's arms.", True),
    Switch("agent_targeting_advice", AGENT, "Recommend targeting to set up",
           "The weekly review writes down an audience or a test line for an administrator to create on an ad "
           "platform, where Studio can't create it itself.", True),
    Switch("agent_trend_media", AGENT, "Commission media from trends",
           "The weekly review orders a new paid-only image or video from a recent trend, and directs the next "
           "batch of an enabled campaign.", True),
    Switch("agent_style_guidance", AGENT, "Propose style guidance",
           "The weekly review proposes a winning experiment's style as guidance for later ads.", True),
    Switch("agent_promote", AGENT, "Promote winning experiments to core lines",
           "When an experiment's variant wins, Studio carries it into the core lines the weekly budget follows. A "
           "winning audience, location, placement or schedule keeps its test line running as a core line, when the "
           "core budget has room. A winning ad is reviewed, placed and started on the platform's core lines for its "
           "audience: on Meta, LinkedIn, Google Ads, ChatGPT Ads and Reddit. Within four weeks of the result; "
           "later, the weekly review or a person promotes it.", True),
    Switch("review_ads", REVIEWS, "Approve ads that pass every check",
           "An ad waiting for a person's review is approved once every automated check passes. It covers ads "
           "checked from the moment this is turned on. Ads a person stopped stay stopped."),
    Switch("review_posts", REVIEWS, "Approve social posts that pass every check",
           "A social post waiting for a person's review is approved and scheduled once every automated check "
           "passes. It covers posts checked from the moment this is turned on. Posts a person stopped stay stopped."),
    Switch("rewrite_held", REVIEWS, "Ask for a new caption when checks hold one",
           "When the automated checks hold a post or an ad for its caption, Studio asks for a new caption that "
           "answers them, up to twice, for captions held from the moment this is turned on. Media the visual "
           "check rejects is already made again on its own."),
    Switch("experiment_ads", EXPERIMENTS, "Write a proposed experiment's ads",
           "Each arm's ad is drafted and checked as soon as an experiment is proposed, in place of Generate and "
           "check variants."),
    Switch("line_on", EXPERIMENTS, "Turn on test lines Studio created",
           "A paused test line Studio created for an experiment is turned on, while it holds no ads, once the "
           "ad platform has saved the targeting Studio sent."),
    Switch("experiment_start", EXPERIMENTS, "Start experiments on their planned lines",
           "An experiment starts once both arms' ads are approved and both of the lines planned for it are on."),
    Switch("ad_delivery", EXPERIMENTS, "Place experiment ads on their lines",
           "Each arm's ad gets its paid-use review and is created, paused, on its test line: on Meta, LinkedIn, "
           "Google Ads, ChatGPT Ads and Reddit, where Studio sends the ad and its media itself. On Google Ads and "
           "ChatGPT Ads the ad goes into every enabled ad group of the line. On other platforms, create those "
           "ads in the platform."),
    Switch("ad_start", EXPERIMENTS, "Start experiment ads",
           "Once Studio has placed both arms' ads, it starts them together. From then the lines spend their "
           "daily budgets until the experiment ends. Meta, LinkedIn, Google Ads, ChatGPT Ads and Reddit."),
    Switch("style_guidance", EXPERIMENTS, "Adopt winning style guidance",
           "A winning style becomes guidance for later ads to the audience it was tested with."),
)
BY_KEY = {switch.key: switch for switch in SWITCHES}
# The weekly review's tools each switch governs. A tool not listed is always offered.
AGENT_TOOLS = {
    "propose_experiment": "agent_experiments", "request_variants": "agent_experiments",
    "create_test_line": "agent_test_lines",
    "recommend_targeting": "agent_targeting_advice",
    "queue_trend_draft": "agent_trend_media", "direct_next_campaign": "agent_trend_media",
    "propose_playbook_change": "agent_style_guidance",
    "promote_experiment": "agent_promote",
}


def on(db, key, state=None):
    """Whether administrators allow this kind of action now."""
    saved = (state or policy(db)).automation or {}
    return bool(saved.get(key, BY_KEY[key].default))


def since(state, key):
    """When this switch was last turned on. Reviews cover only what was checked after that."""
    stamp = (state.automation or {}).get(key + "_since")
    return datetime.fromisoformat(stamp) if stamp else None


def states(db):
    """Every switch with its current setting, in page order."""
    state = policy(db)
    return [(switch, on(db, switch.key, state)) for switch in SWITCHES]


def grouped(db):
    """The switches under their headings, as the Automation page lists them."""
    groups = {}
    for switch, enabled in states(db):
        groups.setdefault(switch.group, []).append((switch, enabled))
    return list(groups.items())


def change(db, key, enabled, actor):
    if key not in BY_KEY:
        raise ValueError("Choose a listed automation switch.")
    state = locked_policy(db)
    saved = dict(state.automation or {})
    if enabled and not on(db, key, state):
        saved[key + "_since"] = now().isoformat()
    state.automation = saved | {key: bool(enabled)}
    audit(db, actor, "switch_on" if enabled else "switch_off", key)
    return BY_KEY[key]


def change_all(db, enabled, actor):
    """Set every switch at once: everything Studio can do alone, or nothing beyond reading and reporting."""
    state = locked_policy(db)
    saved = dict(state.automation or {})
    for switch in SWITCHES:
        if enabled and not on(db, switch.key, state):
            saved[switch.key + "_since"] = now().isoformat()
        saved[switch.key] = bool(enabled)
    state.automation = saved
    audit(db, actor, "switches_all_on" if enabled else "switches_all_off", "ads")
