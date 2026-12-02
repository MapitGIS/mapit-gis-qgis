"""A web map, read and turned into QGIS rules for WFS layers (phase 2b, docs/phase-2b.md 4.6, 4.7, D64).

Plain Python, so every rule is checked on every push without QGIS; layers.py turns
the rules into a QGIS renderer and labelling on each layer, read through QGIS's WFS
provider. The portal draws a web map with Mapbox GL from the style each layer
carries (cloud-platform src/lib/web-map-style.ts, web-map-style-by.ts,
src/components/web-map-canvas.tsx); this module says the same thing in QGIS's
expression language:

    the portal (Mapbox GL)                     here
    ---------------------------------------    ------------------------------------------
    text = to-string(coalesce(get f, ""))      coalesce(to_string("f"), '')
    a number: typeof get f == "number"         "f" IS NOT NULL, for a field the layer
                                               holds as a number; never otherwise
    a field the layer does not have: null      NULL, so a rule never fails on it
    filter: all(conditions)                    every condition ANDed into every rule
    categories: match on text, Other, empty    one rule per visible class
    ranges: step on the inner breaks           one rule per class: b(k) <= "f" < b(k+1)
    setLayerZoomRange(min, max), max exclusive the layer's scale range, from those zooms

Nothing here trusts the definition: a value of the wrong type takes the portal's
default, as the portal's own cleanLayerStyle does.
"""

import json
import math
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from . import net

# Mapbox GL's zoom 0 is a 512-pixel world; the scale QGIS shows for it, at 96 dpi, is
# half the 256-pixel scale (qgstiles.cpp:241-246, qgsvectortileutils.cpp:230-235).
ZOOM_0_SCALE = 559082264.0287178 / 2
MAX_LAYERS = 25  # the portal's (src/lib/web-map.ts)
NO_SCALE_LIMIT = 0.0  # QGIS's "no limit" for a layer's minimum or maximum scale

POINT, LINE, POLYGON = "point", "line", "polygon"
NUMBER_KINDS = ("integer", "number")

_HEX = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})")


@dataclass(frozen=True)
class MapLayer:
    wfs: str  # the WFS item id, the {pub} of the service's path
    collection: str
    visible: bool
    color: str
    style: dict


@dataclass(frozen=True)
class WebMap:
    id: str
    title: str
    view: tuple | None  # (longitude, latitude, zoom)
    layers: tuple


@dataclass(frozen=True)
class Rule:
    """One class of a layer: its name in the legend, which features, and their colour."""

    name: str
    expression: str | None
    colour: str


@dataclass(frozen=True)
class Look:
    """Everything about a layer's drawing that is the same for all its rules."""

    opacity: float
    point_size: float
    point_outline: str
    point_outline_width: float
    line_width: float
    fill_opacity: float
    polygon_outline: str | None  # None: each rule's own colour, as the portal does
    polygon_outline_width: float
    label_field: str | None
    label_size: float
    label_colour: str
    halo: bool
    halo_colour: str


@dataclass(frozen=True)
class LayerStyle:
    title: str
    look: Look
    rules: tuple
    label_expression: str | None  # where labels show; None: wherever the layer draws
    labelled: bool
    min_scale: float  # the most zoomed out the layer shows, NO_SCALE_LIMIT for none
    max_scale: float  # the most zoomed in
    skipped_conditions: tuple = field(default=())


# --- reading -----------------------------------------------------------------------------


def _load(body):
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def _number(value, default, low=None, high=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return default
    if low is not None and value < low:
        return low
    if high is not None and value > high:
        return high
    return float(value)


def _colour(value, default):
    return value if isinstance(value, str) and _HEX.fullmatch(value) else default


def parse_web_map(body):
    """A WebMap from GET /api/web-maps/{id}, or None if the answer is not one."""
    data = _load(body)
    if data is None:
        return None
    item_id, title, layers = _text(data.get("id")), _text(data.get("title")), data.get("layers")
    if not item_id or not title or not isinstance(layers, list):
        return None
    view = None
    raw = data.get("view")
    if isinstance(raw, dict) and isinstance(raw.get("center"), list) and len(raw["center"]) == 2:
        lon, lat = (_number(v, None) for v in raw["center"])
        zoom = _number(raw.get("zoom"), None, 0, 24)
        if lon is not None and lat is not None and zoom is not None and -180 <= lon <= 180 and -90 <= lat <= 90:
            view = (lon, lat, zoom)
    found = []
    for layer in layers[:MAX_LAYERS]:
        if not isinstance(layer, dict):
            continue
        wfs, collection = _text(layer.get("wfs")), layer.get("collection")
        if not wfs or not net.PARAMETER_PATTERNS["item_id"].fullmatch(wfs):
            continue
        if not isinstance(collection, str) or not net.PARAMETER_PATTERNS["collection"].fullmatch(collection):
            continue
        style = layer.get("style") if isinstance(layer.get("style"), dict) else {}
        found.append(MapLayer(wfs, collection, layer.get("visible") is not False,
                              _colour(layer.get("color"), "#3b82f6"), style))
    return WebMap(item_id, title, view, tuple(found))


def parse_collections(body):
    """[(id, title)] from GET /v1/wfs/{pub}/collections, or None."""
    data = _load(body)
    rows = data.get("collections") if data else None
    if not isinstance(rows, list):
        return None
    found = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        collection = row.get("id")
        if isinstance(collection, str) and net.PARAMETER_PATTERNS["collection"].fullmatch(collection):
            found.append((collection, _text(row.get("title")) or collection))
    return found


# --- QGIS expressions ------------------------------------------------------------------------


def quote_field(name):
    return '"' + name.replace('"', '""') + '"'


def quote_text(value):
    """As QgsExpression::quotedString quotes a string."""
    escaped = value.replace("\\", "\\\\").replace("'", "''").replace("\n", "\\n").replace("\t", "\\t")
    return "'" + escaped + "'"


def number_literal(value):
    """A finite number as plain digits (QGIS's grammar has no exponent form)."""
    try:
        text = format(Decimal(repr(float(value))), "f")
    except (InvalidOperation, ValueError):
        return None
    return text.rstrip("0").rstrip(".") if "." in text else text


def _ref(name, kinds):
    """A field as an expression: NULL for one the layer does not have, as Mapbox's get is null
    (QGIS refuses a whole rule that names a missing field)."""
    return quote_field(name) if name in kinds else "NULL"


def _as_text(name, kinds):
    return f"coalesce(to_string({_ref(name, kinds)}), '')"


def _is_empty(name, kinds):
    return f"({_ref(name, kinds)} IS NULL OR {_as_text(name, kinds)} = '')"


def _is_number(name, kinds):
    return f"{quote_field(name)} IS NOT NULL" if kinds.get(name) in NUMBER_KINDS else "FALSE"


def _all(*parts):
    parts = [p for p in parts if p]
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    return " AND ".join(f"({p})" for p in parts)


def _any(parts):
    parts = [p for p in parts if p]
    if not parts:
        return "FALSE"
    return parts[0] if len(parts) == 1 else " OR ".join(f"({p})" for p in parts)


def condition(cond, kinds):
    """One filter condition as an expression; None for one the portal would not have kept."""
    if not isinstance(cond, dict):
        return None
    name, op, value = cond.get("field"), cond.get("op"), cond.get("value")
    if not isinstance(name, str) or not name:
        return None
    value = value if isinstance(value, str) else ""
    if op == "eq":
        return f"{_as_text(name, kinds)} = {quote_text(value.strip())}"
    if op == "neq":
        return f"{_as_text(name, kinds)} <> {quote_text(value.strip())}"
    if op == "in":
        values = [v.strip() for v in value.split(",") if v.strip()]
        if not values:
            return "FALSE"
        return f"{_as_text(name, kinds)} IN ({', '.join(quote_text(v) for v in values)})"
    if op in ("gt", "lt"):
        try:
            number = float(value)
        except ValueError:
            return "FALSE"
        literal = number_literal(number) if math.isfinite(number) else None
        if literal is None:
            return "FALSE"
        return _all(_is_number(name, kinds), f"{_ref(name, kinds)} {'>' if op == 'gt' else '<'} {literal}")
    if op == "empty":
        return _is_empty(name, kinds)
    if op == "notEmpty":
        return f"NOT {_is_empty(name, kinds)}"
    return None


def filter_expression(conditions, kinds):
    """(the conditions ANDed, or None), and the conditions left out as not understood."""
    if not isinstance(conditions, list):
        return None, ()
    parts, skipped = [], []
    for cond in conditions:
        expression = condition(cond, kinds)
        if expression is None:
            skipped.append(cond)
        else:
            parts.append(expression)
    return _all(*parts), tuple(skipped)


# --- classes: single, categories, ranges ------------------------------------------------------


def classes(style_by, colour, kinds):
    """[(name, expression or None, colour)] for every class drawn, hidden ones left out."""
    if not isinstance(style_by, dict):
        return [("", None, colour)]
    kind = style_by.get("kind")
    name = style_by.get("field")
    if kind == "categories" and isinstance(name, str) and name:
        return _categories(style_by, name, colour, kinds)
    if kind == "ranges" and isinstance(name, str) and name:
        return _ranges(style_by, name, colour, kinds)
    return [("", None, colour)]


def _swatch(value, colour):
    value = value if isinstance(value, dict) else {}
    return _colour(value.get("colour"), colour), value.get("visible") is not False


def _categories(style_by, name, colour, kinds):
    out = []
    listed = []
    empty = _is_empty(name, kinds)
    for category in style_by.get("categories") or []:
        if not isinstance(category, dict) or not isinstance(category.get("value"), str):
            continue
        value = category["value"]
        if value in listed:
            continue  # Mapbox's match takes the first; so does this
        listed.append(value)
        if category.get("visible") is False:
            continue
        label = _text(category.get("label")) or value
        out.append((label, f"NOT {empty} AND {_as_text(name, kinds)} = {quote_text(value)}",
                    _colour(category.get("colour"), colour)))
    other_colour, other_visible = _swatch(style_by.get("other"), colour)
    if other_visible:
        known = f" AND {_as_text(name, kinds)} NOT IN ({', '.join(quote_text(v) for v in listed)})" if listed else ""
        out.append(("Other", f"NOT {empty}{known}", other_colour))
    empty_colour, empty_visible = _swatch(style_by.get("empty"), colour)
    if empty_visible:
        out.append(("No value", empty, empty_colour))
    return out


def _ranges(style_by, name, colour, kinds):
    out = []
    field_name = _ref(name, kinds)
    number = _is_number(name, kinds)
    breaks = [b for b in (style_by.get("breaks") or []) if _number(b, None) is not None]
    colours = [_colour(c, colour) for c in (style_by.get("colours") or [])] or [colour]
    if number != "FALSE":
        inner = [number_literal(b) for b in breaks[1:-1]] if len(breaks) >= 2 else []
        if not inner:
            out.append((_range_name(breaks, 0), number, colours[0]))
        else:
            for k in range(len(inner) + 1):
                low = f"{field_name} >= {inner[k - 1]}" if k > 0 else None
                high = f"{field_name} < {inner[k]}" if k < len(inner) else None
                out.append((_range_name(breaks, k), _all(number, low, high), colours[min(k, len(colours) - 1)]))
    empty_colour, empty_visible = _swatch(style_by.get("empty"), colour)
    if empty_visible:
        out.append(("No value", f"NOT ({number})" if number != "FALSE" else None, empty_colour))
    return out


def _range_name(breaks, k):
    if len(breaks) < k + 2:
        return ""
    return f"{number_literal(breaks[k])} to {number_literal(breaks[k + 1])}"


# --- a layer's whole style ---------------------------------------------------------------------


def scale_range(zoom):
    """The portal's [min, max) zoom as a layer's (minimum, maximum) scale, NO_SCALE_LIMIT for none.

    QGIS shows a layer while minimum scale >= the map's scale > maximum scale: the
    portal's min zoom is the most zoomed out it shows, its max the first zoom it hides.
    """
    zoom = zoom if isinstance(zoom, dict) else {}
    low = _number(zoom.get("min"), 0, 0, 24)
    high = _number(zoom.get("max"), 24, 0, 24)
    minimum = view_scale(low) if low > 0 else NO_SCALE_LIMIT
    maximum = view_scale(high) if high < 24 else NO_SCALE_LIMIT
    return minimum, maximum


def look(style, colour):
    style = style if isinstance(style, dict) else {}
    point = style.get("point") if isinstance(style.get("point"), dict) else {}
    line = style.get("line") if isinstance(style.get("line"), dict) else {}
    polygon = style.get("polygon") if isinstance(style.get("polygon"), dict) else {}
    label = style.get("label") if isinstance(style.get("label"), dict) else {}
    outline = polygon.get("outlineColor")
    return Look(
        opacity=_number(style.get("opacity"), 1.0, 0, 1),
        point_size=_number(point.get("size"), 10.0, 2, 30),
        point_outline=_colour(point.get("outlineColor"), "#ffffff"),
        point_outline_width=_number(point.get("outlineWidth"), 1.5, 0, 10),
        line_width=_number(line.get("width"), 2.0, 0.5, 20),
        fill_opacity=_number(polygon.get("fillOpacity"), 0.3, 0, 1),
        polygon_outline=_colour(outline, None) if outline else None,
        polygon_outline_width=_number(polygon.get("outlineWidth"), 2.0, 0, 10),
        label_field=_text(label.get("field")),
        label_size=_number(label.get("size"), 12.0, 6, 48),
        label_colour=_colour(label.get("color"), "#1f2933"),
        halo=label.get("halo") is not False,
        halo_colour=_colour(label.get("haloColor"), "#ffffff"),
    )


def layer_style(layer, kinds):
    """A layer's classes, labels and drawing, from its web map style and the fields the
    layer holds ({name: "number" or "string"}, as QGIS reads them from the WFS)."""
    style = layer.style
    title = _text(style.get("title")) or layer.collection
    drawing = look(style, layer.color)
    filtered, skipped = filter_expression(style.get("filter"), kinds)
    minimum, maximum = scale_range(style.get("zoom"))
    drawn = classes(style.get("styleBy"), layer.color, kinds)
    rules = tuple(Rule(name, _all(filtered, expression), colour) for name, expression, colour in drawn)
    # A label shows where a feature is drawn: on any class, or everywhere when a class has
    # no condition of its own.
    conditions = [e for _n, e, _c in drawn]
    shown = None if any(e is None for e in conditions) else _any(conditions)
    labelled = bool(drawing.label_field and drawing.label_field in kinds and rules)
    return LayerStyle(title, drawing, rules, _all(filtered, shown) if labelled else None, labelled,
                      minimum, maximum, skipped)


def view_scale(zoom):
    """The map scale QGIS shows at a Mapbox GL zoom."""
    return ZOOM_0_SCALE / (2 ** zoom)
