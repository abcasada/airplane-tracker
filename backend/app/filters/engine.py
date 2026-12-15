"""Evaluates filter expression trees. One engine serves live alerting, the dashboard preview,
funnel and "why not?", alert explanations, and backtests, so they always agree.

Missing values: positive tests (lt, in, glob, is_true, …) fail; negative tests (ne, not_in,
not_glob, contains_none, not_exists) pass, because an unknown operator is "not X".
A filter with no enabled conditions matches nothing, so a blank filter can't spam you.
"""

from __future__ import annotations

import fnmatch
import itertools
import math
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

import regex

from app.places.models import Place

from .facts import (
    ANY_PLACE_ROLE,
    ANY_PLACE_TEXT,
    ANY_VIEWPOINT,
    BOUND_PLACES,
    Binding,
    Facts,
    is_any_place,
)
from .fields import FIELDS, OPS_BY_TYPE, FieldDef
from .models import Condition, FilterDefinition, Group

MAX_REGEX_LEN = 200
REGEX_TIMEOUT_S = 0.01

OP_TEXT = {
    "lt": "<", "le": "≤", "gt": ">", "ge": "≥", "eq": "=", "ne": "≠", "between": "between",
    "exists": "is known", "not_exists": "is unknown", "in": "is", "not_in": "is not",
    "glob": "matches", "not_glob": "doesn't match", "contains": "contains",
    "regex": "matches pattern", "contains_any": "includes any of",
    "contains_all": "includes all of", "contains_none": "includes none of",
}  # fmt: skip
NEGATIVE_OPS = {"ne", "not_in", "not_glob", "contains_none", "not_exists"}


class FilterError(ValueError):
    pass


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return list(value) if isinstance(value, list | tuple) else [value]


def _upper_list(value: Any) -> list[str]:
    return [str(v).strip().upper() for v in _as_list(value) if str(v).strip()]


def _num(value: Any, what: str) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError) as e:
        raise FilterError(f"{what} needs a number") from e
    if not math.isfinite(n):
        raise FilterError(f"{what} needs a finite number")
    return n


def _make_test(fd: FieldDef, op: str, value: Any) -> Callable[[Any], bool]:
    label = fd.label
    if op not in OPS_BY_TYPE[fd.type]:
        raise FilterError(f"'{label}' can't use '{op}'")
    if op == "exists":
        return lambda v: v is not None and v != [] and v != ""
    if op == "not_exists":
        return lambda v: v is None or v == [] or v == ""
    if op == "is_true":
        return lambda v: v is True
    if op == "is_false":
        return lambda v: v is False
    if op in ("lt", "le", "gt", "ge", "eq", "ne") and fd.type == "number":
        n = _num(value, label)
        cmp: dict[str, Callable[[float], bool]] = {
            "lt": lambda v: v < n, "le": lambda v: v <= n, "gt": lambda v: v > n,
            "ge": lambda v: v >= n, "eq": lambda v: v == n, "ne": lambda v: v != n,
        }  # fmt: skip
        fn = cmp[op]
        if op == "ne":
            return lambda v: v is None or fn(v)
        return lambda v: v is not None and fn(v)
    if op == "between":
        vals = _as_list(value)
        if len(vals) != 2:
            raise FilterError(f"'{label}' between needs two numbers")
        lo, hi = _num(vals[0], label), _num(vals[1], label)
        if lo <= hi:
            return lambda v: v is not None and lo <= v <= hi
        # Wrap-around range, e.g. 22 → 6 o'clock or 350° → 10°.
        return lambda v: v is not None and (v >= lo or v <= hi)
    if op in ("in", "not_in"):
        wanted = set(_upper_list(value))
        if not wanted:
            raise FilterError(f"'{label}' needs at least one value")
        if op == "in":
            return lambda v: v is not None and str(v).upper() in wanted
        return lambda v: v is None or str(v).upper() not in wanted
    if op in ("glob", "not_glob"):
        pats = _upper_list(value)
        if not pats:
            raise FilterError(f"'{label}' needs at least one pattern")

        def globbed(v: Any) -> bool:
            s = str(v).upper()
            return any(fnmatch.fnmatchcase(s, p) for p in pats)

        if op == "glob":
            return lambda v: v is not None and globbed(v)
        return lambda v: v is None or not globbed(v)
    if op == "contains":
        parts = _upper_list(value)
        if not parts:
            raise FilterError(f"'{label}' needs some text")
        return lambda v: v is not None and any(p in str(v).upper() for p in parts)
    if op == "regex":
        pattern = str(value or "")
        if not pattern or len(pattern) > MAX_REGEX_LEN:
            raise FilterError(f"'{label}' needs a pattern of 1–{MAX_REGEX_LEN} characters")
        try:
            rx = regex.compile(pattern, regex.IGNORECASE)
        except regex.error as e:
            raise FilterError(f"'{label}': invalid pattern ({e})") from e

        def rx_test(v: Any) -> bool:
            if v is None:
                return False
            try:
                return rx.search(str(v), timeout=REGEX_TIMEOUT_S) is not None
            except TimeoutError:
                return False

        return rx_test
    if op in ("contains_any", "contains_all", "contains_none"):
        wanted = set(_upper_list(value))
        if not wanted:
            raise FilterError(f"'{label}' needs at least one value")

        def have(v: Any) -> set[str]:
            return {str(x).upper() for x in _as_list(v)}

        if op == "contains_any":
            return lambda v: bool(have(v) & wanted)
        if op == "contains_all":
            return lambda v: wanted <= have(v)
        return lambda v: not (have(v) & wanted)
    raise FilterError(f"'{label}' can't use '{op}'")


@dataclass
class PreparedCond:
    cond: Condition
    fd: FieldDef
    test: Callable[[Any], bool]
    # "Any active airport/area" this condition names, if any.
    any_place: int | None = None
    # A negative test ("is no", "is not", …) on any active airport/area means "for none of them",
    # so it's tested against every candidate and doesn't pick the place.
    universal: bool = False


@dataclass
class PreparedGroup:
    group: Group
    children: list[PreparedCond | PreparedGroup]
    # Pseudo places this group picks a concrete place for (the root and "none of" groups).
    owned: tuple[int, ...] = ()


Prepared = PreparedCond | PreparedGroup


def _prepare(node: Condition | Group, places: dict[int, Place], errors: list[str]) -> Prepared:
    if isinstance(node, Group):
        return PreparedGroup(node, [_prepare(c, places, errors) for c in node.children])
    fd = FIELDS.get(node.field)
    if fd is None:
        errors.append(f"Unknown field '{node.field}'")
        return PreparedCond(node, _unknown_field(node.field), lambda _v: False)
    any_place: int | None = None
    if fd.place and is_any_place(node.place):
        assert node.place is not None
        role = ANY_PLACE_ROLE[node.place]
        if (fd.place_roles and role not in fd.place_roles) or (
            node.place == ANY_VIEWPOINT and fd.aggregate is None
        ):
            errors.append(f"'{fd.label}' can't use '{ANY_PLACE_TEXT[node.place]}'")
        if node.place in BOUND_PLACES:
            any_place = node.place
    elif fd.place:
        place = places.get(node.place) if node.place is not None else None
        if place is None:
            errors.append(f"'{fd.label}' needs a place")
        elif fd.place_roles and place.role not in fd.place_roles:
            errors.append(f"'{fd.label}' only works with a {' or '.join(fd.place_roles)}")
    try:
        test = _make_test(fd, node.op, node.value)
    except FilterError as e:
        errors.append(str(e))
        test = _never
    universal = any_place is not None and (node.op in NEGATIVE_OPS or node.op == "is_false")
    return PreparedCond(node, fd, test, any_place, universal)


def _scope_places(node: Prepared) -> set[int]:
    """Pseudo places named by positive conditions in this scope, not inside nested "none of"
    groups (those pick their own)."""
    if isinstance(node, PreparedCond):
        return {node.any_place} if node.any_place is not None and not node.universal else set()
    out: set[int] = set()
    for c in node.children:
        if not (isinstance(c, PreparedGroup) and c.group.mode == "none"):
            out |= _scope_places(c)
    return out


def _assign_scopes(node: Prepared, is_root: bool) -> None:
    if isinstance(node, PreparedCond):
        return
    if is_root or node.group.mode == "none":
        node.owned = tuple(sorted(_scope_places(node), reverse=True))
    for c in node.children:
        _assign_scopes(c, False)


def _never(_v: Any) -> bool:
    return False


def _unknown_field(key: str) -> FieldDef:
    return FieldDef(key, key, "Unknown", "string", "", lambda _f, _p: None)


class CompiledFilter:
    """Pseudo places "any active airport" / "any active area" pick one concrete place per scope:
    the filter matches if some active place makes it match, with every condition that names the
    pseudo place tested against that same place. The root is one scope; each "none of" group is
    its own (it means "for no active airport, …"); a negative test on one condition ("is no",
    "is not", "≠", "is unknown", …) holds only if it holds for every active place of the role.
    Candidates are tried nearest first, so the reported place is the nearest one that matched.
    """

    def __init__(self, definition: FilterDefinition, places: dict[int, Place]) -> None:
        self.definition = definition
        self.places = places
        self.errors: list[str] = []
        root = _prepare(definition.root, places, self.errors)
        assert isinstance(root, PreparedGroup)
        _assign_scopes(root, True)
        self.root = root

    @property
    def valid(self) -> bool:
        return not self.errors

    # ---- evaluation ------------------------------------------------------------------------

    @staticmethod
    def _bindings(owned: tuple[int, ...], facts: Facts, outer: Binding) -> Iterator[Binding]:
        if not owned:
            yield outer
            return
        options: list[list[int | None]] = [[*facts.candidates(s)] or [None] for s in owned]
        for combo in itertools.product(*options):
            b = dict(outer)
            for s, pid in zip(owned, combo, strict=True):
                if pid is None:
                    b.pop(s, None)
                else:
                    b[s] = pid
            yield b

    def _cond(self, node: PreparedCond, facts: Facts, b: Binding) -> tuple[bool, Any, int | None]:
        """(result, value, concrete place for any active airport/area)."""
        c = node.cond
        if not node.fd.place:
            v = facts.get(c.field)
            return node.test(v), v, None
        s = node.any_place
        if s is None:
            v = facts.get(c.field, c.place)
            return node.test(v), v, None
        if node.universal:
            ids = facts.candidates(s)
            for pid in ids:
                v = facts.get(c.field, pid)
                if not node.test(v):
                    return False, v, pid
            if not ids:
                return node.test(None), None, None
            return True, facts.get(c.field, ids[0]), None
        bound = b.get(s)
        v = facts.get(c.field, bound) if bound is not None else None
        return node.test(v), v, bound

    def _eval(self, node: Prepared, facts: Facts, b: Binding) -> bool | None:
        """True/False, or None for an empty or disabled node (neutral)."""
        if isinstance(node, PreparedCond):
            return self._cond(node, facts, b)[0] if node.cond.enabled else None
        if not node.group.enabled:
            return None
        if node.group.mode == "none":
            r, _ = self._scope(node, facts, b, "any")
            return None if r is None else not r
        return self._combine(node, facts, b, node.group.mode)

    def _combine(self, node: PreparedGroup, facts: Facts, b: Binding, mode: str) -> bool | None:
        results = [r for c in node.children if (r := self._eval(c, facts, b)) is not None]
        if not results:
            return None
        return all(results) if mode == "all" else any(results)

    def _scope(
        self, node: PreparedGroup, facts: Facts, outer: Binding, mode: str
    ) -> tuple[bool | None, Binding]:
        """Whether some choice of the group's own pseudo places makes it true, and that choice
        (or the first one tried, if none does)."""
        result: bool | None = None
        first: Binding | None = None
        for b in self._bindings(node.owned, facts, outer):
            first = b if first is None else first
            r = self._combine(node, facts, b, mode)
            if r is True:
                return True, b
            if r is False:
                result = False
        return result, first if first is not None else outer

    def _root(self, facts: Facts) -> tuple[bool | None, Binding]:
        root = self.root
        if not root.group.enabled:
            return None, {}
        if root.group.mode == "none":
            return self._eval(root, facts, {}), {}
        return self._scope(root, facts, {}, root.group.mode)

    def matches(self, facts: Facts) -> bool:
        if self.errors:
            return False
        return self._root(facts)[0] is True

    def bound_places(self, facts: Facts) -> Binding:
        """The concrete place each "any active airport/area" matched, for a matching aircraft."""
        if self.errors:
            return {}
        r, b = self._root(facts)
        return b if r is True else {}

    def _explain_binding(self, facts: Facts) -> Binding:
        r, b = self._root(facts)
        if r is True or not self.root.owned or self.root.group.mode == "none":
            return b
        # Why not: show the place that came closest (most top-level conditions passing).
        return max(
            self._bindings(self.root.owned, facts, {}),
            key=lambda x: sum(self._eval(c, facts, x) is True for c in self.root.children),
        )

    def explain(self, facts: Facts) -> dict[str, Any]:
        return self._explain(self.root, facts, self._explain_binding(facts))

    def _explain(self, node: Prepared, facts: Facts, b: Binding) -> dict[str, Any]:
        if isinstance(node, PreparedCond):
            c = node.cond
            result, value, pid = self._cond(node, facts, b)
            return {
                "id": c.id,
                "type": "cond",
                "text": describe_condition(c, self.places, pid),
                "value": value if not isinstance(value, frozenset) else sorted(value),
                "result": result if c.enabled else None,
                "enabled": c.enabled,
                "place_id": pid,
            }
        inner = b
        if node.group.mode == "none" and node.owned and node.group.enabled:
            _, inner = self._scope(node, facts, b, "any")
        return {
            "id": node.group.id,
            "type": "group",
            "mode": node.group.mode,
            "enabled": node.group.enabled,
            "result": self._eval(node, facts, b),
            "children": [self._explain(ch, facts, inner) for ch in node.children],
        }

    def funnel(self, facts_list: list[Facts]) -> list[dict[str, Any]]:
        """For an "all" root: how many aircraft remain after each condition, in order.
        For "any"/"none" roots: how many each top-level condition matches on its own.
        With "any active airport/area", an aircraft remains while some place passes every
        condition so far."""
        steps: list[dict[str, Any]] = [
            {"id": None, "text": "Aircraft in range", "count": len(facts_list)}
        ]
        owned = self.root.owned
        alive = [(f, list(self._bindings(owned, f, {}))) for f in facts_list]
        for child in self.root.children:
            text = (
                describe_condition(child.cond, self.places)
                if isinstance(child, PreparedCond)
                else describe_group(child.group, self.places)
            )
            if self.root.group.mode == "all":
                kept = []
                for f, bs in alive:
                    ok = [b for b in bs if self._eval(child, f, b) is not False]
                    if ok:
                        kept.append((f, ok))
                alive = kept
                steps.append({"id": _node_id(child), "text": text, "count": len(kept)})
            else:
                n = sum(1 for f, bs in alive if any(self._eval(child, f, b) is True for b in bs))
                steps.append({"id": _node_id(child), "text": text, "count": n})
        return steps

    def referenced(self) -> set[tuple[str, int | None]]:
        out: set[tuple[str, int | None]] = set()

        def walk(node: Prepared) -> None:
            if isinstance(node, PreparedCond):
                out.add((node.cond.field, node.cond.place if node.fd.place else None))
            else:
                for c in node.children:
                    walk(c)

        walk(self.root)
        return out


def _node_id(node: Prepared) -> str:
    return node.cond.id if isinstance(node, PreparedCond) else node.group.id


# ---- plain-English descriptions ----------------------------------------------------------------


def _fmt_value(v: Any) -> str:
    if isinstance(v, list | tuple):
        return ", ".join(str(x) for x in v)
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def place_label(p: Place | None) -> str:
    if p is None:
        return "?"
    code = p.airport_icao
    return f"{p.name} ({code})" if code and code not in p.name.upper() else p.name


def describe_condition(c: Condition, places: dict[int, Place], bound: int | None = None) -> str:
    """`bound`: the concrete place an "any active airport/area" condition was tested against."""
    fd = FIELDS.get(c.field)
    if fd is None:
        return f"unknown field {c.field}"
    label = fd.label
    if fd.place:
        if is_any_place(c.place):
            assert c.place is not None
            where = ANY_PLACE_TEXT[c.place]
            if bound is not None:
                where += f": {place_label(places.get(bound))}"
        else:
            where = place_label(places.get(c.place) if c.place is not None else None)
        label = f"{label} ({'from ' if fd.key != 'inside_area' else ''}{where})"
    unit = f" {fd.unit}" if fd.unit and fd.unit not in ("°", "h") else (fd.unit or "")
    if c.op == "is_true":
        text = label
    elif c.op == "is_false":
        text = f"not {label}"
    elif c.op in ("exists", "not_exists"):
        text = f"{label} {OP_TEXT[c.op]}"
    elif c.op == "between":
        vals = _as_list(c.value)
        lo, hi = [*vals, None, None][:2]
        text = f"{label} between {_fmt_value(lo)} and {_fmt_value(hi)}{unit}"
    elif fd.type == "number":
        text = f"{label} {OP_TEXT[c.op]} {_fmt_value(c.value)}{unit}"
    else:
        text = f"{label} {OP_TEXT[c.op]} {_fmt_value(c.value)}"
    return text if c.enabled else f"({text} — off)"


def describe_group(g: Group, places: dict[int, Place], depth: int = 0) -> str:
    parts = [
        describe_condition(ch, places)
        if isinstance(ch, Condition)
        else describe_group(ch, places, depth + 1)
        for ch in g.children
        if ch.enabled
    ]
    if not parts:
        return "(nothing)"
    joiner = {"all": " AND ", "any": " OR ", "none": " OR "}[g.mode]
    body = joiner.join(parts)
    if g.mode == "none":
        body = f"NOT ({body})"
    elif depth > 0 and len(parts) > 1:
        body = f"({body})"
    return body


def describe(definition: FilterDefinition, places: dict[int, Place]) -> str:
    return describe_group(definition.root, places)


def compile_many(
    defs: Iterable[tuple[int, FilterDefinition]], places: dict[int, Place]
) -> dict[int, CompiledFilter]:
    return {fid: CompiledFilter(d, places) for fid, d in defs}
