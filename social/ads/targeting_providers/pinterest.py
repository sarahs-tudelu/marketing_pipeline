"""Read and search Pinterest ad group targeting."""

from urllib.parse import quote

from .criteria import ages, dates, described, epoch_day, genders, known, words

PLACEMENTS = {
    "ALL": "Pinterest home feed, search and related Pins",
    "SEARCH": "Pinterest search results",
    "BROWSE": "Pinterest home feed and related Pins",
    "OTHER": "Pinterest's other placements",
}
DEVICES = {
    "iphone": "iPhone", "ipad": "iPad", "android_mobile": "Android phones", "android_tablet": "Android tablets",
    "web": "Desktop web", "web_mobile": "Mobile web",
}
AUDIENCE_TYPES = {
    "CUSTOMER_LIST": "Customer list", "VISITOR": "Website visitors", "ENGAGEMENT": "Engaged with your Pins",
    "ACTALIKE": "Actalike (lookalike)", "PERSONA": "Persona",
}


def codes(rows):
    """Pinterest's code-to-name lists, which come as objects of codes or as items with an id and a name."""
    names = {}
    for item in rows if isinstance(rows, list) else [rows]:
        if isinstance(item, dict) and "name" in item and ("id" in item or "code" in item):
            names[str(item.get("id", item.get("code")))] = str(item["name"])
        elif isinstance(item, dict):
            names.update({str(key): str(value) for key, value in item.items() if isinstance(value, (str, int))})
    return names


def pages(api, path, params=None, limit=1000):
    """Every item of a bookmark-paged Pinterest list, up to a limit."""
    rows, bookmark = [], None
    while len(rows) < limit:
        data = api.request("GET", path, params=(params or {}) | ({"bookmark": bookmark} if bookmark else {}))
        rows += data.get("items") or []
        bookmark = data.get("bookmark")
        if not bookmark:
            break
    return rows[:limit]


def place_names(db, api, spec):
    """Names for the location and region codes an ad group uses, asking Pinterest for those not yet read."""
    wanted = {str(c) for key in ("LOCATION", "LOCATION_EXCLUDE", "GEO", "GEO_EXCLUDE") for c in spec.get(key) or []}
    names = known(db, "pinterest", wanted)
    learned = []
    for kind in ("LOCATION", "GEO"):
        if not any(str(c) not in names for c in (spec.get(kind) or []) + (spec.get(kind + "_EXCLUDE") or [])):
            continue
        try:
            listed = codes(api.request("GET", "/resources/targeting/" + kind))
        except ValueError:
            continue  # Codes still say where. Names are a courtesy.
        for code in wanted - set(names):
            if code in listed:
                names[code] = listed[code]
                learned.append(dict(kind="location", remote_id=code, name=listed[code], detail=words(kind)))
    return names, learned


def interest_names(db, api, ids):
    names, learned = known(db, "pinterest", ids), []
    for interest in [str(i) for i in ids if str(i) not in names][:50]:
        try:
            row = api.request("GET", "/resources/targeting/interests/" + quote(interest, safe=""))
        except ValueError:
            break
        if row.get("name"):
            names[interest] = str(row["name"])
            learned.append(dict(kind="interest", remote_id=interest, name=row["name"]))
    return names, learned


def first(value):
    """The one value of a field Pinterest may send alone or in a list."""
    return (value[0] if value else None) if isinstance(value, list) else value


def pinterest_described(group, names, keywords=()):
    spec = group.get("targeting_spec") or {}

    def named(values):
        return ", ".join(names.get(str(v), str(v)) for v in values)

    places = [names.get(str(c), str(c)) for key in ("LOCATION", "GEO") for c in spec.get(key) or []]
    who = ages(first(spec.get("MINIMUM_AGE")), first(spec.get("MAXIMUM_AGE")))
    if spec.get("AGE_BUCKET"):
        who.append("Ages " + ", ".join(spec["AGE_BUCKET"]))
    who += genders(spec.get("GENDER"))
    if spec.get("LOCALE"):
        who.append("Languages: " + ", ".join(str(code).upper() for code in spec["LOCALE"]))
    if spec.get("INTEREST"):
        who.append("Interests: " + named(spec["INTEREST"]))
    if keywords:
        who.append("Keywords: " + ", ".join(keywords))
    if spec.get("AUDIENCE_INCLUDE"):
        who.append("Audiences: " + named(spec["AUDIENCE_INCLUDE"]))
    if spec.get("AUDIENCE_EXCLUDE"):
        who.append("not Audiences: " + named(spec["AUDIENCE_EXCLUDE"]))
    left = [names.get(str(c), str(c)) for key in ("LOCATION_EXCLUDE", "GEO_EXCLUDE") for c in spec.get(key) or []]
    if left:
        who.append("not in " + ", ".join(left))
    shows = [PLACEMENTS.get(group.get("placement_group") or "ALL", words(group.get("placement_group")))]
    devices = [DEVICES.get(d, words(d)) for d in spec.get("APPTYPE") or []]
    if devices and len(devices) < len(DEVICES):
        shows.append("on " + ", ".join(devices))
    notes = []
    if group.get("auto_targeting_enabled"):
        notes.append("Pinterest's Performance+ targeting is on, so Pinterest may show these ads beyond this targeting.")
    runs = dates(epoch_day(group.get("start_time")), epoch_day(group.get("end_time")))
    return described(places, who, notes, shows, runs)


def pinterest_account(db, api, lines):
    account = lines[0].account
    found = {"lines": {}, "audiences": {}, "options": [], "problems": []}
    groups, words_by_group = {}, {}
    for line in lines:
        try:
            group = api.request("GET", f"/ad_accounts/{account}/ad_groups/{line.budget_id}")
            if str(group.get("ad_account_id", account)) != account:
                raise ValueError("it belongs to another ad account")
            groups[line.id] = group
        except (ValueError, TypeError, KeyError) as exc:
            found["problems"].append(f"Ad group {line.budget_id}: {exc}")
            continue
        try:
            listed = pages(api, f"/ad_accounts/{account}/keywords", {"ad_group_id": line.budget_id, "page_size": 100})
            words_by_group[line.id] = [
                k["value"] + ("" if k.get("match_type", "BROAD") == "BROAD" else f" ({words(k['match_type']).lower()})")
                for k in listed if k.get("value") and not k.get("archived")
                and not str(k.get("match_type", "")).endswith("NEGATIVE")
            ]
        except ValueError:
            words_by_group[line.id] = []  # Keywords are optional on Pinterest.
    try:
        audiences = pages(api, f"/ad_accounts/{account}/audiences", {"page_size": 250})
        found["audiences"]["custom"] = [
            dict(remote_id=r["id"], name=r.get("name"), size=r.get("size"),
                 detail=AUDIENCE_TYPES.get(r.get("audience_type")) or words(r.get("audience_type")),
                 usable=r.get("status") == "READY")
            for r in audiences if r.get("id")
        ]
    except (ValueError, TypeError, KeyError) as exc:
        found["problems"].append(f"Audiences: {exc}")
    specs = [g.get("targeting_spec") or {} for g in groups.values()]
    names = {}
    for spec in specs:
        more, learned = place_names(db, api, spec)
        names |= more
        found["options"] += learned
    more, learned = interest_names(db, api, {str(i) for s in specs for i in s.get("INTEREST") or []})
    names |= more
    found["options"] += learned
    names |= {str(r["remote_id"]): r["name"] for r in found["audiences"].get("custom", []) if r.get("name")}
    for key, group in groups.items():
        found["lines"][key] = pinterest_described(group, names, words_by_group.get(key, []))
    return found


def pinterest_search(api, line, kind, query):
    """Pinterest lists its places whole, so Studio filters them by the words asked for."""
    if not query:
        raise ValueError("Say what to search for.")
    wanted, rows = query.casefold(), []
    for listed in ("LOCATION", "GEO"):
        for code, name in codes(api.request("GET", "/resources/targeting/" + listed)).items():
            if wanted in name.casefold():
                rows.append(dict(kind="location", remote_id=code, name=name, detail=words(listed)))
    return sorted(rows, key=lambda r: (not r["name"].casefold().startswith(wanted), len(r["name"])))[:15]
