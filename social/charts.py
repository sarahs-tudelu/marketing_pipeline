"""Helpers for the dashboards' charts: sparkline geometry and value formatting shared by the templates."""


def spark(values, width=100, height=30):
    """SVG path data for a sparkline in a `0 0 width height` box, or None when there is nothing to draw.

    Missing values (None) leave a gap. The scale starts at zero unless a value is negative, so a flat
    series reads as flat rather than as a line across the middle.
    """
    present = [v for v in values if v is not None]
    if len(present) < 2:
        return None
    low, high = min(0, min(present)), max(present)
    span = (high - low) or 1
    last = (len(values) - 1) or 1

    def x(i):
        return round(i * width / last, 2)

    def y(v):
        return round(height - 1 - (v - low) / span * (height - 2), 2)

    runs, run = [], []
    for i, v in enumerate(values):
        if v is None:
            if run:
                runs.append(run)
            run = []
        else:
            run.append((i, v))
    if run:
        runs.append(run)
    line = " ".join("M" + " L".join(f"{x(i)},{y(v)}" for i, v in r) for r in runs if len(r) > 1)
    area = " ".join(
        f"M{x(r[0][0])},{height} " + " ".join(f"L{x(i)},{y(v)}" for i, v in r) + f" L{x(r[-1][0])},{height} Z"
        for r in runs
        if len(r) > 1
    )
    return {"line": line, "area": area, "width": width, "height": height} if line else None


def chart_value(value, kind):
    """A chart value as table text: money is in USD cents."""
    if value is None:
        return "—"
    if kind == "money":
        dollars = value / 100
        return f"${dollars:,.0f}" if abs(dollars) >= 1000 else f"${dollars:,.2f}"
    if kind == "percent":
        return f"{value * 100:.1f}%"
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.1f}"
