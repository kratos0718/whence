"""Rank the lines of one failing run by how suspicious they are.

Input: the source, the trace from whence.engine.trace(), and the event where
the wrong output was printed (optionally one variable name read by it).
Output: line numbers, most suspicious first. Uses only the standard library.

Method, in three steps:

1. Distance. Walk backwards from the wrong output through the dependence
   graph. A data link (a value read from the event that wrote it) costs 1.
   A call link costs 1. A control link (the if/while test that chose the
   branch) costs 2, so value flow is followed before control flow. Dijkstra
   gives every event its cheapest cost from the output. A line's distance is
   the cheapest cost of any event on that line.

2. Hub share. Some lines feed almost every value in the run: a config read,
   a loop header over the whole run. Those are rarely the single cause, so
   they are pushed down. For each event we keep the set of lines it depends
   on, directly or through earlier values (one bitmask per event, built in
   execution order). A line's share is the fraction of all events that
   depend on it.

3. Plumbing prior. Def headers, `return name` and empty container starts
   only move or name a value, so they get PLUMB_PENALTY added. Found in the
   source with ast. This is a guess about where bugs usually are, and the
   bench checks it.

4. Score = distance + HUB_WEIGHT * share + plumbing penalty. Sort by score,
   then line number.
   Executed lines the output never reaches are added after them in line
   order, so every executed line appears exactly once.
"""
import ast
import heapq

try:
    from .engine import argument_reads
except ImportError:  # run on its own, next to the engine
    from engine import argument_reads

DATA_COST = 1.0
CALL_COST = 1.0
CONTROL_COST = 2.0
PLUMB_PENALTY = 6.0  # 0 turns the prior off; 3 to 12 all help the evidence groups slightly
HUB_WEIGHT = 80.0  # 0 switches the hub step off; 40 to 160 give nearly the same ranking


def _causes(ev, name=None):
    """(event index, cost) pairs that ev depends on. name keeps only that variable's data reads."""
    out = []
    for r in ev["reads"]:
        if r["from"] is not None and (name is None or r["name"] == name):
            out.append((r["from"], DATA_COST))
    if name is None:
        if ev["control"] is not None:
            out.append((ev["control"], CONTROL_COST))
        if ev["call"] is not None:
            out.append((ev["call"], CALL_COST))
    return out


def _distances(events, event, name):
    """Cheapest backward cost from the output event to every event it depends on."""
    dist, returned = {event: 0.0}, False
    heap = [(0.0, event)]
    while heap:
        d, eid = heapq.heappop(heap)
        if d > dist[eid]:
            continue
        only = name if eid == event else None
        for src, cost in _causes(events[eid], only):
            nd = d + cost
            new = [(src, nd)]
            if src == event and eid != event and name is not None and not returned \
                    and any(r["from"] == event for r in events[eid]["reads"]):
                returned = True  # as in why(): on through the arguments of the call asked about
                new = [(r["from"], nd + DATA_COST) for r in argument_reads(events[event], name)]
            for i, c in new:
                if c < dist.get(i, float("inf")):
                    dist[i] = c
                    heapq.heappush(heap, (c, i))
    return dist


def _hub_share(events):
    """For each line, the fraction of events whose value depends on that line."""
    masks = []  # bit k set = the event depends on a value written on line k
    for i, ev in enumerate(events):
        mask = 0
        for src, _ in _causes(ev):
            if src < i:  # causes always run earlier, so their masks are ready
                mask |= masks[src] | (1 << events[src]["line"])
        masks.append(mask)
    counts = {}
    for mask in masks:
        while mask:
            low = mask & -mask
            line = low.bit_length() - 1
            counts[line] = counts.get(line, 0) + 1
            mask ^= low
    total = max(len(events), 1)
    return {line: n / total for line, n in counts.items()}


def _is_empty(value):
    if isinstance(value, ast.Dict):
        return not value.keys
    if isinstance(value, (ast.List, ast.Set)):
        return not value.elts
    return (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
            and value.func.id in ("dict", "list", "set") and not value.args and not value.keywords)


def _plumbing_lines(source):
    """Lines that only move or name a value: def headers, `return name`, empty containers."""
    out = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            out.add(node.lineno)
        elif isinstance(node, ast.Return) and isinstance(node.value, ast.Name):
            out.add(node.lineno)
        elif isinstance(node, ast.Assign) and _is_empty(node.value):
            out.add(node.lineno)
    return out


def rank(source, trace, event, name=None):
    """Line numbers of the run, most suspicious first."""
    events = trace["events"]
    dist = _distances(events, event, name)
    best = {}
    for eid, d in dist.items():
        line = events[eid]["line"]
        if d < best.get(line, float("inf")):
            best[line] = d
    share = _hub_share(events)
    plumb = _plumbing_lines(source)
    scores = {line: d + HUB_WEIGHT * share.get(line, 0.0) + (PLUMB_PENALTY if line in plumb else 0.0)
              for line, d in best.items()}
    ordered = sorted(scores, key=lambda line: (scores[line], line))
    seen = set(ordered)
    rest = sorted({ev["line"] for ev in events} - seen)
    return ordered + rest
