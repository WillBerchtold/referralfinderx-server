"""The insurance tree roll-up. Pure: no database, no request.

The tree is insurer > line > network > product (`insurance_nodes`). A clinic's plan is a LINE node; its office
answers stay where they are (`office_insurance_status`, keyed by plan). An answer on any other node (an insurer, a
network, a product) is stored once in `office_insurance_node_answers` and never fanned out; it reaches the lines here,
at read time:

  * an office's line reads its own line answer, else the answer of the nearest ancestor that has one;
  * a descendant answer that disagrees makes the line PARTIAL: the line reads accepted and a network or product below
    it is declined, or the line does not read accepted and a network or product below it is accepted. An `unknown`
    answer never disagrees, and a declined descendant under an unanswered line is not partial (it accepts nothing);
  * partial counts as accepting (filters and counts stay at insurer x line), and the wire shows a partial line as
    accepted and names it in `insurance_partial`.

With no node answers every function here hands back what it was given, so every read is unchanged.
Statuses are the strings accepted | declined | unknown (an `app.models.Status` is read as its value); None is "no
answer".
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Optional

ACCEPTED, DECLINED, UNKNOWN = "accepted", "declined", "unknown"


def _s(value) -> Optional[str]:
    if value is None:
        return None
    return getattr(value, "value", value)


class Tree:
    """Parent and child links of the nodes, from (id, parent_id) pairs."""

    def __init__(self, edges: Iterable[tuple]):
        self.parent: dict = {}
        self.children: dict = {}
        for node, parent in edges:
            self.parent[node] = parent
            if parent is not None:
                self.children.setdefault(parent, []).append(node)

    def ancestors(self, node) -> list:
        """Nearest first; stops at a node already seen (a cycle cannot loop)."""
        out, seen = [], {node}
        current = self.parent.get(node)
        while current is not None and current not in seen:
            out.append(current)
            seen.add(current)
            current = self.parent.get(current)
        return out

    def descendants(self, node) -> set:
        out: set = set()
        stack = list(self.children.get(node, ()))
        while stack:
            child = stack.pop()
            if child in out or child == node:
                continue
            out.add(child)
            stack.extend(self.children.get(child, ()))
        return out

    def related(self, node) -> set:
        """Every node whose answer can change this node's reading: its ancestors and its descendants."""
        if node is None:
            return set()
        return set(self.ancestors(node)) | self.descendants(node)


def roll_line(tree: Tree, line_id, line_answer, answers: dict) -> tuple[Optional[str], bool]:
    """(status or None, partial) of one office's line. `line_answer`: the plan's status row (None: no row);
    `answers`: the office's node answers {node id: status}. A plan typed before the lists (`line_id` None) reads
    its row only."""
    status = _s(line_answer)
    if status is None and line_id is not None:
        for node in tree.ancestors(line_id):
            if node in answers:
                status = _s(answers[node])
                break
    below = {_s(answers[d]) for d in tree.descendants(line_id) if d in answers} if line_id is not None else set()
    partial = (DECLINED in below) if status == ACCEPTED else (ACCEPTED in below)
    return status, partial


def accepting(status, partial: bool) -> bool:
    """Partial counts as accepting."""
    return bool(partial) or _s(status) == ACCEPTED


def matches(status, partial: bool, show_unknown: bool) -> bool:
    """What the `insurances` filter finds: accepting; with "show unknown" also an unknown or unanswered line (only a
    line that reads declined, and is not partial, is left out)."""
    if accepting(status, partial):
        return True
    return show_unknown and _s(status) != DECLINED


def wire_status(status, partial: bool) -> Optional[str]:
    """The value `office.insurance` carries for the line: a partial line reads accepted."""
    return ACCEPTED if partial else _s(status)


def roll_office(tree: Tree, plans, rows: dict, answers: dict) -> tuple[dict, list]:
    """(insurance, partial) for one office. `plans`: the clinic's shown plans in catalog order, [(name, line node id
    or None)]; `rows`: the office's own answers {plan name: status} (its status rows, shown plans only, in their
    order); `answers`: its node answers {node id: status}. With no node answers `rows` itself comes back, unchanged.
    A plan with neither a row nor an ancestor answer stays absent (unknown)."""
    if not answers:
        return rows, []
    out = dict(rows)
    partial = []
    for name, node in plans:
        if node is None:
            continue
        status, part = roll_line(tree, node, rows.get(name), answers)
        if part:
            partial.append(name)
        value = wire_status(status, part)
        if value is None or _s(rows.get(name)) == value:
            continue
        out[name] = _as_status(value)
    return out, partial


def _as_status(value: str):
    from .models import Status

    return Status(value)
