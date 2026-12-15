"""Recognize quoted software interactions without discarding possible endorsements."""

import re

ATTRIBUTION = re.compile(
    r"\b(?:testimonials?\b|reviews?\b|(?:customer|client|homeowner|contractor|designer|architect)"
    r"(?:\s+(?:says?|said|loves?|wrote|asks?|asked|reports?|told|shared)|\s*:)|[1-5][ -]stars?\b)", re.I,
)
QUOTE = re.compile(r'["“]([^"“”\n]+)["”]')
UI_CONTEXT = re.compile(
    r"\b(?:click|tap|open|choose|press|select|type|enter|prompt|button|tab|menu|label|"
    r"ask(?:ed)? Tulia|tell Tulia|Tulia (?:asks|prompts|shows|displays))\s*[:,]?\s*$", re.I,
)
UI_SUFFIX = re.compile(r"^\s*(?:button|tab|menu|label|prompt|field|dialog|option)\b", re.I)
COMMAND = re.compile(
    r"^(?:Tulia[,:]?\s+)?(?:please\s+)?(?:make|give|change|set|add|remove|move|show|"
    r"create|draw|design|export|save|share|remind|rotate|undo|switch|adjust|turn|"
    r"can you|could you)\b", re.I,
)
LABELS = {"my work", "orders", "whiteboard", "shop drawings", "cut list", "bill of materials",
          "review", "undo", "3d model", "files", "design studio", "download csv", "export", "share",
          "read my plans", "help me design", "match my budget", "show me the look"}
ENDORSEMENT = re.compile(r"\b(?:loved?|amazing|recommend|best|perfect|excellent|happy|thrilled)\b", re.I)
DESIGN_REVIEW = re.compile(r"\b(?:design|engineering|engineer|site|structural) review\b", re.I)


def possible_testimonial(text, *, software):
    # Only mask recognizable UI interactions for this one check. All other checks use the full text.
    if software:
        def interaction(match):
            wording = match[1].strip()
            if wording.casefold() in LABELS:
                return " "
            if ENDORSEMENT.search(wording) or ATTRIBUTION.search(wording):
                return match[0]
            if (UI_CONTEXT.search(text[:match.start()]) or UI_SUFFIX.match(text[match.end():])
                    or COMMAND.match(wording)):
                return " "
            return match[0]

        text = DESIGN_REVIEW.sub(" ", QUOTE.sub(interaction, text))
    return bool(ATTRIBUTION.search(text) or re.search(r'["“”]', text))
