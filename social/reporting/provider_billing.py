"""Read billed usage from Runway, OpenAI and Anthropic."""

import functools
from datetime import date, datetime, timedelta, timezone
from importlib.resources import files

import httpx
import yaml

from ..db import now
from ..provider_errors import ProviderError

ANALYTICS_BETA = "analytics-usage-cost-2026-08-24"


@functools.cache
def prices():
    return yaml.safe_load(files("social").joinpath("resources", "pricing.yaml").read_text(encoding="utf-8"))


def credit_usd():
    return float((prices().get("runway") or {}).get("credit_usd", 0.01))


def setup_needed(settings, provider):
    """What's missing before a provider's billed costs can be read, or "" when nothing is."""
    if settings.ai_mode != "live":
        return "Billed costs are read in live mode (AI_MODE=live) only."
    if provider == "runway" and not settings.runway_api_key.get_secret_value():
        return "Add RUNWAY_API_KEY, the key the app uses for Runway."
    if provider == "openai" and not settings.openai_admin_key.get_secret_value():
        return (
            "Add OPENAI_ADMIN_KEY: an Admin key (sk-admin-…) that an organization owner creates in the OpenAI "
            "platform under Settings → Organization → Admin keys. Add OPENAI_COST_PROJECT_ID (proj_…) to count "
            "only this app's project."
        )
    if provider == "anthropic" and not anthropic_cost_key(settings):
        return "Add ANTHROPIC_API_KEY: an organization admin's personal key that isn't scoped to a workspace."
    return ""


def anthropic_cost_key(settings):
    """The key that reads Claude costs: the optional admin key, else the app's own key.

    Anthropic's cost API accepts an Admin API key, or a personal or service-account key that isn't
    scoped to a workspace, such as a key created by the organization's owner.
    """
    return settings.anthropic_admin_key.get_secret_value() or settings.anthropic_api_key.get_secret_value()


def _get_json(client, provider, url, *, headers, params):
    try:
        response = client.get(url, headers=headers, params=params)
    except httpx.HTTPError:
        raise ProviderError(f"Could not reach {provider}'s cost API.", provider=provider, category="usage") from None
    if response.status_code in (401, 403):
        hint = (
            "The key needs organization admin access and mustn't be scoped to a workspace: use an organization "
            "owner's or admin's personal key, or set ANTHROPIC_ADMIN_KEY."
            if provider == "Anthropic"
            else "Check that OPENAI_ADMIN_KEY is an organization Admin key (sk-admin-…) and still active."
        )
        raise ProviderError(
            f"{provider} refused to share cost data with this key. {hint}",
            provider=provider, category="usage", status=response.status_code,
        )
    if response.is_error:
        raise ProviderError(
            f"{provider}'s cost API returned an error ({response.status_code}).",
            provider=provider, category="usage", status=response.status_code,
        )
    try:
        result = response.json()
    except ValueError:
        result = None
    if not isinstance(result, dict):
        raise ProviderError(f"{provider}'s cost API returned an unexpected response.", provider=provider, category="usage")
    return result


def runway_costs(settings, start, end):
    from social.studio.generation.runway import Runway

    runway = Runway(settings)
    try:
        balance = runway.organization().get("creditBalance")
        rows, chunk = [], start
        while chunk < end:
            stop = min(end, chunk + timedelta(days=90))
            for day in runway.usage(chunk, stop).get("results", []):
                for used in day.get("usedCredits", []):
                    credits = used.get("amount") or 0
                    rows.append((date.fromisoformat(day["date"]), used.get("model") or "Other",
                                 credits * credit_usd(), {"credits": credits}))
            chunk = stop
    finally:
        runway.close()
    usd = balance * credit_usd() if isinstance(balance, int | float) else None
    return rows, {"credit_balance": balance, "credit_balance_usd": usd, "scope": "this Runway API project"}


def openai_costs(settings, start, end):
    epoch = lambda day: int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())  # noqa: E731
    params = {"start_time": epoch(start), "end_time": epoch(end), "bucket_width": "1d", "group_by": ["line_item"],
              "limit": 180}
    if settings.openai_cost_project_id:
        params["project_ids"] = [settings.openai_cost_project_id]
    headers = {"Authorization": "Bearer " + settings.openai_admin_key.get_secret_value()}
    rows, page = [], None
    with httpx.Client(timeout=settings.http_timeout_seconds) as client:
        for _ in range(20):
            result = _get_json(client, "OpenAI", "https://api.openai.com/v1/organization/costs", headers=headers,
                               params=params | ({"page": page} if page else {}))
            for bucket in result.get("data", []):
                day = datetime.fromtimestamp(bucket["start_time"], timezone.utc).date()
                for item in bucket.get("results", []):
                    amount = float((item.get("amount") or {}).get("value") or 0)
                    rows.append((day, item.get("line_item") or "Other", amount,
                                 {"quantity": item.get("quantity"), "unit": item.get("quantity_unit")}))
            page = result.get("next_page")
            if not result.get("has_more") or not page:
                break
    scope = f"project {settings.openai_cost_project_id}" if settings.openai_cost_project_id else "the whole organization"
    return rows, {"scope": scope}


def anthropic_costs(settings, start, end):
    headers = {
        "x-api-key": anthropic_cost_key(settings),
        "anthropic-version": settings.anthropic_api_version,
        "anthropic-beta": ANALYTICS_BETA,
    }
    rows, refreshed = [], None
    # The API takes ranges of at most 31 days, starting on or after 2026-01-01, ending no later than now.
    chunk, stop_at = max(start, date(2026, 1, 1)), now()
    with httpx.Client(timeout=settings.http_timeout_seconds) as client:
        while chunk < end:
            stop = min(end, chunk + timedelta(days=31))
            ending = min(datetime(stop.year, stop.month, stop.day), stop_at)
            params = {
                "starting_at": f"{chunk.isoformat()}T00:00:00Z",
                "ending_at": ending.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "time_bucket_width": "1d",
                "group_by[]": ["model"],
                "order_by": "time",
                "order": "asc",
                "limit": 1000,
            }
            if settings.anthropic_cost_api_key_id:
                params["api_key_ids[]"] = [settings.anthropic_cost_api_key_id]
            page = None
            for _ in range(20):
                result = _get_json(client, "Anthropic", "https://api.anthropic.com/v1/organizations/analytics/cost",
                                   headers=headers, params=params | ({"page": page} if page else {}))
                refreshed = result.get("data_refreshed_at") or refreshed
                for row in result.get("data", []):
                    cost = row.get("cost") or {}
                    # Amounts are decimal strings in cents.
                    rows.append((date.fromisoformat(row["starting_at"][:10]), (row.get("group") or {}).get("model") or "Other",
                                 float(cost.get("amount") or 0) / 100, {"requests": cost.get("requests")}))
                page = result.get("next_page")
                if not result.get("has_more") or not page:
                    break
            if ending >= stop_at:
                break
            chunk = stop
    scope = f"API key {settings.anthropic_cost_api_key_id}" if settings.anthropic_cost_api_key_id else "the whole organization"
    return rows, {"scope": scope, "data_refreshed_at": refreshed}


FETCH = {"runway": runway_costs, "openai": openai_costs, "anthropic": anthropic_costs}
