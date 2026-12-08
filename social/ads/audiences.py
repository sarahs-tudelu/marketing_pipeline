"""Who an advertising line reaches, and what its ad copy leans into for them."""

# A line is an ad set, campaign or line item whose targeting is set on its platform. Studio records
# which audience that targeting reaches, so ad copy can speak to it and results can be compared.
AUDIENCES = {
    "general": {
        "label": "General",
        "who": "anyone planning or improving a space",
        "emphasis": "balanced",
    },
    "trade": {
        "label": "Design, construction and contracting firms",
        "who": "architects, interior designers, general contractors, builders and estimators working on "
        "clients' projects",
        "emphasis": "manufacturing",
    },
    "homeowners": {
        "label": "Homeowners and other individuals",
        "who": "people improving their own home, not buying for a business",
        "emphasis": "home improvement",
    },
    "business": {
        "label": "Businesses",
        "who": "business owners, office managers and facility teams fitting out their own offices and "
        "commercial space",
        "emphasis": "commercial space",
    },
}

# What an ad leans into. Each audience has a starting emphasis; an experiment can try another.
# An emphasis steers which approved facts and details lead. It never adds a claim of its own.
EMPHASES = {
    "balanced": "no particular lean: let the media and the strongest approved fact lead",
    "manufacturing": "lean into how the system is made and specified: the materials, fabrication, "
    "engineering, drawings and technical resources the approved facts give, told as what they mean on a "
    "project. Say nothing about where or by whom it is made unless a fact does",
    "home improvement": "lean into improving a home: how the space would look, feel and be used day to day "
    "by the people who live there",
    "commercial space": "lean into offices and commercial space: how the system serves a workplace, "
    "storefront, entrance or venue and the people who work in or visit it",
    "design": "lean into design freedom: the forms, finishes and options the approved facts give",
}

# Audiences named by earlier experiments and playbooks. Lines aren't labelled with them.
EARLIER = {"contractors": "manufacturing", "designers": "manufacturing", "owners": "balanced"}


def label(audience):
    return AUDIENCES[audience]["label"] if audience in AUDIENCES else str(audience or "General")


def readers(audience):
    """An audience named in the middle of a sentence."""
    return "a general audience" if audience in ("", "general", None) else label(audience).lower()


def default_emphasis(audience):
    """What copy for this audience leans into until an experiment or the playbook says otherwise."""
    if audience in AUDIENCES:
        return AUDIENCES[audience]["emphasis"]
    return EARLIER.get(audience, "balanced")


def listed(audience):
    if audience not in AUDIENCES:
        raise ValueError("Choose a listed audience: " + ", ".join(AUDIENCES) + ".")
    return audience


def place(value):
    """A location label for comparison: spacing and capitals don't make two places different."""
    return " ".join(str(value or "").split()).casefold()
