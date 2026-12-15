"""Install the verified Tulia Mini software claims in a new immutable sheet."""

from copy import deepcopy
from functools import cache
from pathlib import Path

import yaml

from social.facts import save_facts
from social.models import FactSheet


@cache
def capabilities():
    path = Path(__file__).parents[1] / "resources" / "tulia-capabilities.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def includes_capabilities(document):
    revision = capabilities()["revision"]
    return any(p.get("tulia_revision") == revision for p in document.get("products", []))


def with_tulia_facts(db, base):
    """Keep prior claims, limits, approval dates and product rules intact."""
    if not base or base.document.get("demo_only"):
        raise ValueError("Choose approved non-demo facts for the Tulia Mini campaign.")
    if includes_capabilities(base.document):
        return base
    data = capabilities()
    doc = deepcopy(base.document)
    product = next((p for p in doc["products"] if p.get("id") == "design_studio"), None)
    if product is None:
        product = {"id": "design_studio", "name": "AI Design Studio"}
        doc["products"].append(product)
    provenance = product.setdefault("claim_provenance", {})
    existing = {f["id"] for f in doc["facts"]} | set(provenance)
    if existing.intersection(data["claims"]):
        raise ValueError("Tulia fact IDs conflict with this facts version. Review the existing claims first.")
    product["tulia_revision"] = data["revision"]
    product["tulia_sources"] = data["sources"]
    for key, claim in data["claims"].items():
        doc["facts"].append({
            "id": key, "product": "design_studio", "kind": "claim", "text": claim["text"],
            "valid_from": data["reviewed_on"] + "T00:00:00Z",
        })
        provenance[key] = {
            "source_claim_id": key, "reviewed_on": data["reviewed_on"], "content_role": "descriptive",
            "limits": claim["limits"], "source_files": claim["evidence"], "episodes": claim["episodes"],
        }
    suffix = "-" + data["revision"]
    version = base.version if len(base.version + suffix) <= 100 else base.id
    doc["version"] = version + suffix
    return save_facts(db, doc)


def upgrade_tulia_campaign(db, campaign):
    """Only future batches pick up the new version, even for a renamed campaign."""
    if (campaign.brief.get("series") or {}).get("id") != "tulia-mini":
        raise ValueError("Choose the Tulia Mini series to add the software facts.")
    sheet = with_tulia_facts(db, db.get(FactSheet, campaign.brief["facts_id"]))
    campaign.brief = campaign.brief | {"facts_id": sheet.id}
    return sheet
