"""Read-only markup and timing summaries without retaining input values."""

from html.parser import HTMLParser
import math
import re
from statistics import mean, median
from urllib.parse import urlsplit


_KANBAN_CLASSES = {
    "panel-cotizaciones-col", "kanban-col", "panel-operaciones-col", "columna-drop",
}
_CARD_ATTRIBUTES = {
    "data-panel-cotizacion-card", "data-garantia-card",
    "data-panel-operacion-card", "data-cuenta-card",
}
_LOAD_MORE_ATTRIBUTES = {
    "data-cuenta-load-more", "data-panel-cotizacion-load-more",
    "data-garantia-load-more", "data-operacion-load-more",
}


class MarkupMetrics(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms = 0
        self.hidden_inputs = 0
        self.csrf_inputs = 0
        self.buttons = 0
        self.kanban_columns = 0
        self.kanban_cards = 0
        self.load_more_buttons = 0
        self.cards_per_column = []
        self._column_stack = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "form":
            self.forms += 1
        elif tag == "input" and attributes.get("type", "").lower() == "hidden":
            self.hidden_inputs += 1
            if attributes.get("name") == "csrfmiddlewaretoken":
                self.csrf_inputs += 1
        elif tag == "button":
            self.buttons += 1
            if _LOAD_MORE_ATTRIBUTES.intersection(attributes):
                self.load_more_buttons += 1
        if tag == "div" and _KANBAN_CLASSES.intersection(attributes.get("class", "").split()):
            self.kanban_columns += 1
            self.cards_per_column.append({"cards": 0})
            self._column_stack.append((len(self.cards_per_column) - 1, 1))
        elif self._column_stack:
            index, depth = self._column_stack[-1]
            self._column_stack[-1] = (index, depth + 1)
        if _CARD_ATTRIBUTES.intersection(attributes):
            self.kanban_cards += 1
            if self._column_stack:
                self.cards_per_column[self._column_stack[-1][0]]["cards"] += 1

    def handle_endtag(self, tag):
        if self._column_stack:
            index, depth = self._column_stack[-1]
            if depth == 1:
                self._column_stack.pop()
            else:
                self._column_stack[-1] = (index, depth - 1)


class _FormMetrics(HTMLParser):
    def __init__(self):
        super().__init__()
        self.actions = []
        self.csrf_inputs = 0
        self.hidden_inputs = 0

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "form":
            action = urlsplit(attributes.get("action", "")).path
            self.actions.append(re.sub(r"(?<=/)\d+(?=/|$)", "<id>", action))
        elif tag == "input" and attributes.get("type", "").lower() == "hidden":
            self.hidden_inputs += 1
            if attributes.get("name") == "csrfmiddlewaretoken":
                self.csrf_inputs += 1


def analyze_form_fragments(html):
    parser = _FormMetrics()
    parser.feed(html)
    groups = {action: parser.actions.count(action) for action in dict.fromkeys(parser.actions)}
    return {
        "forms": len(parser.actions),
        "csrf_inputs": parser.csrf_inputs,
        "groups": groups,
        "unwrap_savings_bytes": max(0, parser.hidden_inputs * 20),
    }


def percentile(values, percentage):
    ordered = sorted(values)
    if not ordered:
        raise ValueError("No values")
    position = (len(ordered) - 1) * percentage / 100
    lower = math.floor(position)
    upper = math.ceil(position)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def summarize_runs(runs):
    values = sorted(run["total_ms"] for run in runs)
    if not values:
        raise ValueError("No runs")
    trimmed = values[1:-1] if len(values) >= 5 else values
    return {
        "median_ms": median(values),
        "trimmed_mean_ms": mean(trimmed),
        "trimmed_median_ms": median(trimmed),
    }
