"""Trigger detectors for tier-2 classes: each takes {rel: ast.Module} and finds the sites where a trigger fires."""

import ast
import collections
import copy
import itertools
import re
from collections import namedtuple
from pathlib import Path

from gauntlet import files as _files
from gauntlet.registry import default_production
from gauntlet.scanners import tree as _tree

Hit = namedtuple("Hit", "site line why")


def _default_tests(rel):
    return rel.startswith("tests/") and "/fixtures/" not in rel


def sources(root, tests=False, production=default_production, is_test=_default_tests, lister=None):
    root = Path(root)
    out = {}
    for path in (lister or _files.publishable)(root):
        rel = path.relative_to(root).as_posix()
        if not path.is_file() or not _files.is_python(path):
            continue
        if production(rel) or (tests and is_test(rel)):
            out[rel] = path.read_text(encoding="utf-8", errors="replace")
    return out


def parse(files):
    trees = {rel: _tree(text)[0] for rel, text in files.items()}
    return {rel: t for rel, t in trees.items() if t is not None}


def _prod(trees, production):
    return {rel: t for rel, t in trees.items() if production(rel)}


def _str(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _upper(name):
    return bool(re.fullmatch(r"_?[A-Z][A-Z0-9_]*", name or ""))


_MEMO: dict = {}
BUILDS: collections.Counter = collections.Counter()


def _per_node(build):
    # Build once per node: every detector asks the same questions of the same trees. Callers must not mutate results.
    memo = _MEMO.setdefault(build.__name__, {})

    def get(node):
        got = memo.get(id(node))
        if got is None or got[0] is not node:
            BUILDS[build.__name__] += 1
            got = memo[id(node)] = (node, build(node))
        return got[1]
    return get


@_per_node
def _walk(node):
    return list(ast.walk(node))


@_per_node
def _scopes(tree):
    # (qualname, node) for every function, so a hit can name the function it sits in.
    return list(_scope_walk(tree))


def _scope_walk(tree):
    def walk(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = prefix + child.name
                yield name, child
                yield from walk(child, name + ".")
            elif isinstance(child, ast.ClassDef):
                yield from walk(child, prefix + child.name + ".")
            else:
                yield from walk(child, prefix)
    yield from walk(tree, "")


@_per_node
def _innermost(tree):
    # node id -> qualname of the innermost function holding it, in one traversal.
    owner = {}
    stack = [(tree, "", None)]
    while stack:
        node, prefix, held = stack.pop()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = prefix + child.name
                owner[id(child)] = name
                stack.append((child, name + ".", name))
                continue
            if held is not None:
                owner[id(child)] = held
            sub = prefix + child.name + "." if isinstance(child, ast.ClassDef) else prefix
            stack.append((child, sub, held))
    return owner


def _assign_targets(tree):
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            yield stmt.targets[0].id, stmt.value, stmt.lineno
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            yield stmt.target.id, stmt.value, stmt.lineno


def closed_tables(trees, production=default_production):
    prod = _prod(trees, production)
    tables = {}
    for rel, tree in prod.items():
        for name, value, line in _assign_targets(tree):
            if (_upper(name) and isinstance(value, ast.Dict) and len(value.keys) >= 3
                    and all(_str(k) is not None for k in value.keys)):
                tables.setdefault(name, []).append((rel, line))
    out = []

    def hit(rel, recv, at, why):
        if isinstance(recv, ast.Name) and recv.id in tables:
            homes, name = [h for h in tables[recv.id] if h[0] == rel], recv.id
        elif isinstance(recv, ast.Attribute) and recv.attr in tables:
            homes, name = _module_homes(recv.value, tables[recv.attr], prod), recv.attr
        else:
            return
        out.extend(Hit(f"{home}:{name}", line, f"{why} at {rel}:{at}") for home, line in homes)

    for rel, tree in prod.items():
        parent = {id(c): p for p in _walk(tree) for c in ast.iter_child_nodes(p)}
        for n in _walk(tree):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get"
                    and n.args and _str(n.args[0]) is None):
                hit(rel, n.func.value, n.lineno, "a fixed table looked up with a fallback; an unlisted key "
                    "falls through to a default")
            elif isinstance(n, ast.Compare) and _str(n.left) is None:
                for op, table in zip(n.ops, n.comparators):
                    if isinstance(op, (ast.In, ast.NotIn)) and _quiet_miss(n, isinstance(op, ast.NotIn), parent):
                        hit(rel, table, n.lineno, "a fixed table tested for membership; an unlisted key is "
                            "dropped, skipped or defaulted")
    return out


def _module_homes(mod, homes, files):
    # `sweep_check.QUIET` is sweep_check's QUIET, not headless.QUIET; an alias (`bm`) names no file, so keep all.
    if not isinstance(mod, ast.Name):
        return homes
    named = {rel for rel in files if Path(rel).stem == mod.id or mod.id in Path(rel).parts[:-1]}
    return [h for h in homes if h[0] in named] if named else homes


def _quiet_miss(node, negated, parent):
    # Whether an unlisted key takes a quiet path: not a raise, and not kept for a report.
    top = node
    while isinstance(parent.get(id(top)), ast.BoolOp):
        top = parent[id(top)]
    up = parent.get(id(top))
    if isinstance(up, ast.If) and up.test is top:
        branch = up.body if negated else up.orelse
        return not (branch and isinstance(branch[0], ast.Raise))
    return isinstance(up, ast.IfExp) and up.test is top or not negated


_NEWEST = re.compile(r"(?is)\bORDER\s+BY\s+[^;]*?\bDESC\s+LIMIT\s+1\b(?!\s*,|\d)")


def _sql_text(node, hole=" x "):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else hole for v in node.values)
    return None


def latest_row_state(trees, production=default_production):
    out = []
    for rel, tree in _prod(trees, production).items():
        owner = _innermost(tree)
        seen = set()
        for n in _walk(tree):
            text = _sql_text(n)
            if text is None or not _NEWEST.search(text):
                continue
            scope = owner.get(id(n), "<module>")
            if scope in seen:
                continue
            seen.add(scope)
            out.append(Hit(f"{rel}:{scope}", n.lineno, "state read from the newest row of an append table"))
    return out


_UPDATE = re.compile(r"(?is)\bUPDATE\s+(\w+)\s+SET\b(.*?)(?:\bWHERE\b(.*))?$")
_HOLE = "_gauntlet_hole_"


def _state_set(columns):
    names = "|".join(re.escape(c) for c in columns)
    return re.compile(rf"(?i)(?<![\w.])(?:\w+\.)?({names})\s*=(?!=)")


def _state_writes(tree, columns=("state", "status")):
    # (node, table, column, guarded) for each UPDATE that sets a lifecycle column; a substituted WHERE is unknown.
    sets = _state_set(columns)
    parts = {id(v) for n in _walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    for n in _walk(tree):
        text = _sql_text(n, f" {_HOLE} ") if id(n) not in parts else None
        m = _UPDATE.search(text) if text else None
        if not m:
            continue
        table = "x" if m.group(1) == _HOLE else m.group(1).lower()
        where = m.group(3) or ""
        for col in {c.lower() for c in sets.findall(m.group(2))}:
            guarded = _HOLE in where or re.search(rf"(?i)\b{re.escape(col)}\w*\b", where) is not None
            yield n, table, col, guarded


def unguarded_transition(trees, production=default_production, columns=("state", "status"), movers=()):
    prod = _prod(trees, production)
    out, writers, attrs = [], {}, {}
    classes = _class_index(prod)
    cols = {c.lower() for c in columns}
    compared = _compared_attrs(prod) & cols
    for rel, tree in prod.items():
        if "/migrations/" in rel:  # a migration is a one-time rewrite, not a transition
            continue
        owner = _innermost(tree)
        for n, table, col, guarded in _state_writes(tree, columns):
            if table != "x":
                writers.setdefault(f"{table}.{col}", {}).setdefault(rel, n.lineno)
            if not guarded:
                out.append(Hit(f"{rel}:{owner.get(id(n), '<module>')}", n.lineno,
                               f"sets {table}.{col} with no WHERE on the {col} it leaves"))
        for name, fn in _scopes(tree):
            for target, stmt, guarded, entity in _attr_state_writes(rel, name, fn, compared, classes, movers):
                if entity:
                    attrs.setdefault(f"{entity}.{target.attr}", {}).setdefault(rel, stmt.lineno)
                if not guarded:
                    out.append(Hit(f"{rel}:{name}", stmt.lineno, f"sets .{target.attr} with no check of the "
                                   f"{target.attr} it leaves"))
    for key, mods in writers.items():
        if len(mods) > 1:
            rel, line = min(mods.items())
            out.append(Hit(f"table:{key}", line, f"{key} written from {len(mods)} modules: {', '.join(sorted(mods))}"))
    for key, mods in attrs.items():
        if len(mods) > 1:
            rel, line = min(mods.items())
            out.append(Hit(key, line, f"{key.partition(':')[2]} written from {len(mods)} modules: "
                           f"{', '.join(sorted(mods))}"))
    return out


_CONSTRUCT = ("__init__", "__post_init__", "__new__", "__setstate__")


def _class_index(prod):
    # {class name: [(rel, node)]} and {attribute: {(rel, class)}} for the attributes each class declares.
    by_name, declares = {}, {}
    for rel, tree in prod.items():
        for c in _walk(tree):
            if not isinstance(c, ast.ClassDef):
                continue
            by_name.setdefault(c.name, []).append((rel, c))
            for stmt in c.body:
                t = stmt.target if isinstance(stmt, ast.AnnAssign) else (
                    stmt.targets[0] if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 else None)
                if isinstance(t, ast.Name):
                    declares.setdefault(t.id, set()).add((rel, c.name))
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for n in _own(stmt):
                        if (isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store)
                                and isinstance(n.value, ast.Name) and n.value.id == "self"):
                            declares.setdefault(n.attr, set()).add((rel, c.name))
    return by_name, declares


def _compared_attrs(prod):
    # Attribute names some production code branches on: a comparison or a match subject.
    out = set()
    for tree in prod.values():
        for n in _walk(tree):
            parts = _compared(n.left, *n.comparators) if isinstance(n, ast.Compare) else (
                _compared(n.subject) if isinstance(n, ast.Match) else [])
            out.update(p.attr.lower() for p in parts if isinstance(p, ast.Attribute))
    return out


def _compared(*parts):
    return [e for p in parts for e in (p.elts if isinstance(p, ast.Tuple) else (p,))]


def _state_value(value):
    if isinstance(value, ast.Constant):
        return isinstance(value.value, str)
    if isinstance(value, ast.Attribute):
        return _upper(value.attr) or isinstance(value.value, ast.Name) and value.value.id[:1].isupper()
    return isinstance(value, ast.Name) and _upper(value.id)


def _receiver_class(recv, rel, qualname, fn, classes, attr=None):
    # The (rel, class) a receiver names: self in a method, an annotated parameter, a local built by a constructor,
    # else the one class that declares the attribute.
    by_name, declares = classes
    if not isinstance(recv, ast.Name):
        return None
    if recv.id == "self" and "." in qualname:
        kind = qualname.rsplit(".", 2)[-2]
    else:
        kind = _local_kinds(fn).get(recv.id) if fn is not None else None
    if kind is None:
        homes = declares.get(attr, set())
        return min(homes) if len(homes) == 1 else None
    homes = by_name.get(kind, [])
    if len(homes) == 1:
        return homes[0][0], kind
    same = [h for h in homes if h[0] == rel]
    return (rel, kind) if len(same) == 1 else None


@_per_node
def _local_kinds(fn):
    # {name: class name} from a parameter's annotation or a capitalised constructor call assigned to the name.
    out = {}
    for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs:
        ann = a.annotation
        ann = ann.value if isinstance(ann, ast.Constant) and isinstance(ann.value, str) else (
            ann.id if isinstance(ann, ast.Name) else ann.attr if isinstance(ann, ast.Attribute) else None)
        if ann and re.fullmatch(r"[A-Z]\w*", ann):
            out[a.arg] = ann
    for n in _own(fn):
        name = _call_name(n.value) if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call) else None
        if name and name[:1].isupper():
            out.update((t.id, name) for t in n.targets if isinstance(t, ast.Name))
    return out


def _built_here(fn):
    return {t.id for n in _own(fn) if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call)
            and (_call_name(n.value) or "")[:1].isupper() for t in n.targets if isinstance(t, ast.Name)}


def _names_moves(fn):
    return any((isinstance(n, ast.Name) and _MOVE_NAME.fullmatch(n.id))
               or (isinstance(n, ast.Attribute) and _MOVE_NAME.fullmatch(n.attr)) for n in _own(fn))


def _attr_state_writes(rel, qualname, fn, cols, classes, movers):
    # (target, stmt, guarded, "rel:Class" or None) for each `<expr>.<col> = <state>` in fn's own body.
    short = qualname.rsplit(".", 1)[-1]
    if short in _CONSTRUCT or not cols:
        return
    exempt = short in movers or qualname in movers or _names_moves(fn)
    built, body = _built_here(fn), _own(fn)
    for i, stmt in enumerate(body):
        if not isinstance(stmt, (ast.Assign, ast.AnnAssign)) or stmt.value is None:
            continue
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        for t in targets:
            if not (isinstance(t, ast.Attribute) and t.attr.lower() in cols and _state_value(stmt.value)):
                continue
            if isinstance(t.value, ast.Name) and t.value.id in built:
                continue
            want = (t.attr, ast.dump(t.value))

            def same(x):
                return isinstance(x, ast.Attribute) and (x.attr, ast.dump(x.value)) == want
            guarded = exempt or any(
                (isinstance(n, ast.Compare) and any(same(p) for p in _compared(n.left, *n.comparators)))
                or (isinstance(n, ast.Match) and any(same(p) for p in _compared(n.subject))) for n in body[:i])
            home = _receiver_class(t.value, rel, qualname, fn, classes, t.attr)
            yield t, stmt, guarded, f"{home[0]}:{home[1]}" if home else None


_MARKERS = ("_at", "done", "complete", "completed", "finished", "cancelled", "canceled", "removed", "started",
            "failed", "archived")
_NOT_STAGES = ("created_at", "updated_at", "modified_at", "inserted_at")
_INSERT = re.compile(r"(?is)\bINSERT\s+(?:OR\s+\w+\s+)?INTO\s+(\w+)\s*\(([^)]*)\)")
_SET_COL = re.compile(r"(?<![\w.])(?:\w+\.)?(\w+)\s*=(?!=)")
_NULL_TEST = re.compile(r"(?i)(?<![\w.])(?:\w+\.)?(\w+)\s+IS\s+(?:NOT\s+)?NULL\b")
_TABLE_REF = re.compile(r"(?i)\b(?:FROM|JOIN|UPDATE|INTO)\s+(\w+)")


def _marker_test(markers, ignore):
    suffixes = tuple(m for m in markers if m.startswith("_"))
    exact = {m for m in markers if not m.startswith("_")}
    ignore = set(ignore)

    def test(name):
        name = name.lower()
        if name in ignore:
            return False
        bare = name[3:] if name.startswith("is_") else name
        return bare in exact or name in exact or name.endswith(suffixes)
    return test


def _sql_entities(prod, is_marker, declared):
    # {table: {"sites": [frozenset(markers)], "line": (rel, line), "state": bool, "reads": [(rel, line, markers)]}}
    out = {}
    for rel, tree in prod.items():
        if "/migrations/" in rel:
            continue
        parts = {id(v) for n in _walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
        for n in _walk(tree):
            text = _sql_text(n, f" {_HOLE} ") if id(n) not in parts else None
            if not text:
                continue
            m, ins = _UPDATE.search(text), _INSERT.search(text)
            table, cols = None, []
            if m and m.group(1) != _HOLE:
                table, cols = m.group(1).lower(), _SET_COL.findall(m.group(2))
            elif ins and ins.group(1) != _HOLE:
                table, cols = ins.group(1).lower(), [c.strip().split(".")[-1] for c in ins.group(2).split(",")]
            if table:
                e = out.setdefault(table, {"sites": [], "line": (rel, n.lineno), "state": False, "reads": []})
                e["state"] |= any(c.lower() in declared for c in cols)
                got = frozenset(c.lower() for c in cols if is_marker(c))
                if got:
                    e["sites"].append(got)
            where = re.search(r"(?is)\bWHERE\b(.*)$", text)
            if where:
                tested = {c.lower() for c in _NULL_TEST.findall(where.group(1)) if is_marker(c)}
                if len(tested) > 1:
                    for t in {t.lower() for t in _TABLE_REF.findall(text) if t != _HOLE}:
                        out.setdefault(t, {"sites": [], "line": (rel, n.lineno), "state": False, "reads": []})
                        out[t]["reads"].append((rel, n.lineno, frozenset(tested)))
    return out


def _bool_reads(tree, is_marker):
    # (node, receiver dump, {markers}) for each and/or that tests two marker fields of one receiver.
    for n in _walk(tree):
        if not isinstance(n, ast.BoolOp):
            continue
        by = {}
        for x in _walk(n):
            name = None
            if isinstance(x, ast.Attribute) and isinstance(x.ctx, ast.Load):
                name, recv, keyed = x.attr, x.value, False
            elif isinstance(x, ast.Subscript) and _str(x.slice) is not None:
                name, recv, keyed = _str(x.slice), x.value, True
            elif (isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute) and x.func.attr == "get"
                  and x.args and _str(x.args[0]) is not None):
                name, recv, keyed = _str(x.args[0]), x.func.value, True
            if name and is_marker(name):
                by.setdefault((keyed, ast.dump(recv)), (recv, set()))[1].add(name.lower())
        for (keyed, _), (recv, names) in by.items():
            if len(names) > 1:
                yield n, recv, frozenset(names), keyed


def _separate(sites):
    # Two markers each written at a site that leaves the other alone.
    for a, b in itertools.combinations(sorted(set().union(*sites)) if sites else (), 2):
        if any(a in s and b not in s for s in sites) and any(b in s and a not in s for s in sites):
            yield a, b


def inferred_stage(trees, production=default_production, markers=_MARKERS, ignore=(), declared=("state", "status")):
    """An entity whose stage is read from which of several timestamp or flag fields are set, each written apart."""
    prod = _prod(trees, production)
    is_marker = _marker_test(markers, (*_NOT_STAGES, *ignore))
    declared = {d.lower() for d in declared}
    out = []
    tables = _sql_entities(prod, is_marker, declared)
    for rel, tree in prod.items():
        for n, recv, names, keyed in _bool_reads(tree, is_marker):
            for e in tables.values() if keyed else ():
                if e["sites"] and names <= set().union(*e["sites"]):
                    e["reads"].append((rel, n.lineno, names))
    for table, e in sorted(tables.items()):
        if e["state"]:
            continue
        apart = set(_separate(e["sites"]))
        read = next(((r, ln, s) for r, ln, s in e["reads"] if any({a, b} <= s for a, b in apart)), None)
        if read:
            out.append(Hit(f"table:{table}", e["line"][1], _stage_why(apart, read)))
    classes = _class_index(prod)
    written, states = {}, set()
    for rel, tree in prod.items():
        for qualname, fn in _scopes(tree):
            if qualname.rsplit(".", 1)[-1] in _CONSTRUCT:
                continue
            got = {}
            for t in _own(fn):
                if not (isinstance(t, ast.Attribute) and isinstance(t.ctx, ast.Store)):
                    continue
                home = _receiver_class(t.value, rel, qualname, fn, classes, t.attr)
                if home and t.attr.lower() in declared:
                    states.add(home)
                if home and is_marker(t.attr):
                    got.setdefault(home, set()).add(t.attr.lower())
            for home, names in got.items():
                written.setdefault(home, []).append(frozenset(names))
    reads = []
    for rel, tree in prod.items():
        fns, holder = dict(_scopes(tree)), _innermost(tree)
        for n, recv, names, keyed in _bool_reads(tree, is_marker):
            if keyed:
                continue
            q = holder.get(id(n), "")
            reads.append((rel, n.lineno, names, _receiver_class(recv, rel, q, fns.get(q), classes)))
    by_name = classes[0]
    for home, sites in sorted(written.items()):
        if home in states or any(a.lower() in declared for a in _declared_attrs(home, classes)):
            continue
        apart = set(_separate(sites))
        read = next(((r, ln, s) for r, ln, s, h in reads if (h is None or h == home)
                     and any({a, b} <= s for a, b in apart)), None)
        if read:
            line = next((c.lineno for r, c in by_name.get(home[1], []) if r == home[0]), 1)
            out.append(Hit(f"{home[0]}:{home[1]}", line, _stage_why(apart, read)))
    return out


def _declared_attrs(home, classes):
    return {a for a, homes in classes[1].items() if home in homes}


def _stage_why(apart, read):
    fields = sorted({x for pair in apart for x in pair})
    return (f"stage inferred from {', '.join(fields)}, written at separate sites and read together at "
            f"{read[0]}:{read[1]}; declare one state field with one guarded writer")


_GUARD = re.compile(r"(?:check|guard|ensure|refuse|require)_\w+")


def _referenced(trees):
    names = {}
    for rel, tree in trees.items():
        for n in _walk(tree):
            name = (n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute)
                    else n.name.split(".")[-1] if isinstance(n, ast.alias) else None)
            if name:
                names.setdefault(name, set()).add(rel)
    return names


def unreached_guards(trees, production=default_production):
    prod = _prod(trees, production)
    refs = _referenced(prod)
    out = []
    for rel, tree in prod.items():
        for name, fn in _scopes(tree):
            short = name.rsplit(".", 1)[-1]
            if not _GUARD.fullmatch(short):
                continue
            if not refs.get(short):
                out.append(Hit(f"{rel}:{short}", fn.lineno, "a guard no production path invokes"))
    return out


def _dest(call):
    flags = [_str(a) for a in call.args if _str(a)]
    longs = [f for f in flags if f.startswith("--")]
    shown = longs[0] if longs else (flags[0] if flags else None)
    dest = next((_str(k.value) for k in call.keywords if k.arg == "dest" and _str(k.value)), None)
    if dest is None and shown:
        dest = shown.lstrip("-").replace("-", "_")
    return dest, shown or dest


def _add_argument_calls(tree):
    for n in _walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "add_argument":
            yield n


def ignored_options(trees, production=default_production):
    prod = _prod(trees, production)
    declared = {id(a) for tree in prod.values() for c in _add_argument_calls(tree)
                for a in c.args + [k.value for k in c.keywords if k.arg == "dest"]}
    read = set()
    for tree in prod.values():
        for n in _walk(tree):
            if isinstance(n, ast.Attribute):
                read.add(n.attr)
            elif isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in declared:
                read.add(n.value)
    out = []
    for rel, tree in prod.items():
        for n in _add_argument_calls(tree):
            dest, shown = _dest(n)
            if dest and dest not in read:
                out.append(Hit(f"{rel}:{shown}", n.lineno, f"parsed into `{dest}` and never read"))
    return out


_PER_MEMBER = re.compile(r"(?i)ctx|context|timeout|memory|ceiling|budget|batch|steps|max_tokens|threads|"
                         r"(?:^|_)gb(?:_|$)|temperature|reserve|wait")


def member_defaults(trees, production=default_production):
    out = []
    for rel, tree in _prod(trees, production).items():
        for name, fn in _scopes(tree):
            args = fn.args
            pos = args.posonlyargs + args.args
            pairs = list(zip(pos[len(pos) - len(args.defaults):], args.defaults))
            pairs += [(a, d) for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is not None]
            for arg, d in pairs:
                const = d.id if isinstance(d, ast.Name) else d.attr if isinstance(d, ast.Attribute) else None
                if not _upper(const):
                    continue
                if _PER_MEMBER.search(arg.arg) or _PER_MEMBER.search(const):
                    out.append(Hit(f"{rel}:{name.rsplit('.', 1)[-1]}({arg.arg})", d.lineno,
                                   f"one constant {const} defaults a value that differs per model or machine"))
    return out


TERMINAL_VERDICTS = {"broken", "declined", "failed"}
_EXIT = re.compile(r"returncode|exit_?code|\bexited\b")


def _verdict_literals(nodes):
    for n in nodes:
        for m in _walk(n):
            if isinstance(m, ast.Constant) and m.value in TERMINAL_VERDICTS:
                yield m


def harness_verdicts(trees, production=default_production):
    out = []
    for rel, tree in _prod(trees, production).items():
        for name, fn in _scopes(tree):
            found = None
            for n in _walk(fn):
                if isinstance(n, ast.ExceptHandler):
                    found = found or next(_verdict_literals(n.body), None)
                elif isinstance(n, (ast.If, ast.IfExp)) and _EXIT.search(ast.unparse(n.test)):
                    body = n.body if isinstance(n.body, list) else [n.body]
                    orelse = n.orelse if isinstance(n.orelse, list) else [n.orelse]
                    found = found or next(_verdict_literals(body + orelse), None)
            inner = {id(m) for _, sub in _scopes(fn) for m in _walk(sub)}
            if found is not None and id(found) not in inner:
                out.append(Hit(f"{rel}:{name}", found.lineno,
                               "a terminal verdict written from an exception or exit status, which may be the "
                               "harness's fault rather than the subject's"))
    return out


def _literal_set(value):
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in ("frozenset", "set",
                                                                                              "tuple") \
            and len(value.args) == 1:
        value = value.args[0]
    if not isinstance(value, (ast.Tuple, ast.List, ast.Set)) or len(value.elts) < 2:
        return None
    items = [_str(e) for e in value.elts]
    if any(i is None for i in items):
        return None
    return frozenset(items)


def duplicated_literals(trees, production=default_production):
    by_value = {}
    for rel, tree in _prod(trees, production).items():
        for name, value, line in _assign_targets(tree):
            items = _literal_set(value)
            if _upper(name) and items and len(items) >= 2:
                by_value.setdefault(items, []).append((rel, name, line))
    out = []
    for items, homes in by_value.items():
        if len({rel for rel, _, _ in homes}) < 2:
            continue
        for rel, name, line in homes:
            others = ", ".join(f"{r}:{n}" for r, n, _ in homes if (r, n) != (rel, name))
            out.append(Hit(f"{rel}:{name}", line, f"the same list is written down in {others}"))
    return out


# Set by the OS or the shell, so there is no producer in this repo to agree with.
COMMON_ENV = {"HOME", "PATH", "USER", "LOGNAME", "SHELL", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "PWD",
              "TERM", "CI", "GITHUB_ACTIONS", "VIRTUAL_ENV", "PYTHONPATH", "XDG_CACHE_HOME", "XDG_CONFIG_HOME",
              "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "COLUMNS", "NO_COLOR"}


def _env_name(n):
    if isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Load) and _is_environ(n.value):
        return _str(n.slice)
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.args:
        if n.func.attr == "get" and _is_environ(n.func.value):
            return _str(n.args[0])
        if n.func.attr == "getenv" and isinstance(n.func.value, ast.Name) and n.func.value.id == "os":
            return _str(n.args[0])
    return None


def _is_environ(node):
    return (isinstance(node, ast.Attribute) and node.attr == "environ") or (
        isinstance(node, ast.Name) and node.id == "environ")


def env_seams(trees, production=default_production):
    first = {}
    for rel, tree in sorted(_prod(trees, production).items()):
        for n in _walk(tree):
            name = _env_name(n)
            if name and name not in COMMON_ENV and name not in first:
                first[name] = (rel, n.lineno)
    return [Hit(f"env:{name}", line, f"read at {rel}; whoever sets it is the other half of the seam")
            for name, (rel, line) in first.items()]


_LOOPBACK = re.compile(r"https?://(?:127\.0\.0\.1|localhost)\b")
_EQUALITY = (ast.Eq, ast.NotEq, ast.In, ast.NotIn)


def loopback_equality(trees, production=default_production):
    prod = _prod(trees, production)
    names = {name for tree in prod.values() for name, value, _ in _assign_targets(tree)
             if _upper(name) and _LOOPBACK.match(_str(value) or "")}

    def named(node):
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return next((got for e in node.elts if (got := named(e))), None)
        if isinstance(node, ast.Name) and node.id in names:
            return node.id
        if isinstance(node, ast.Attribute) and node.attr in names:
            return node.attr
        text = _str(node)
        return text if text and _LOOPBACK.match(text) else None
    out = []
    for rel, tree in sorted(prod.items()):
        owner = _innermost(tree)
        for n in _walk(tree):
            if not isinstance(n, ast.Compare) or not any(isinstance(op, _EQUALITY) for op in n.ops):
                continue
            got = next((g for g in map(named, [n.left, *n.comparators]) if g), None)
            if got:
                out.append(Hit(f"{rel}:{owner.get(id(n), '<module>')}", n.lineno,
                               f"compares an address to {got}; ask the config or the server which engine it is"))
    return out


def _names(node):
    return {n.id for n in _walk(node) if isinstance(n, ast.Name)}


def row_index_keys(trees, production=default_production):
    # A dict keyed on a string holding an enumerate() index pairs rows by list position, not by identity.
    out = []
    for rel, tree in _prod(trees, production).items():
        owner = _innermost(tree)
        for loop in _walk(tree):
            if not (isinstance(loop, (ast.For, ast.comprehension)) and isinstance(loop.iter, ast.Call)
                    and isinstance(loop.iter.func, ast.Name) and loop.iter.func.id == "enumerate"
                    and isinstance(loop.target, ast.Tuple) and isinstance(loop.target.elts[0], ast.Name)):
                continue
            index = loop.target.elts[0].id
            body = loop.body if isinstance(loop, ast.For) else []
            for n in (x for stmt in body for x in _walk(stmt)):
                key = n.slice if isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Store) else None
                if isinstance(key, ast.JoinedStr) and index in _names(key):
                    out.append(Hit(f"{rel}:{owner.get(id(loop), '<module>')}", n.lineno,
                                   "a key built from a row's position pairs two lists only if they share an order"))
    return out


_MOVE_NAME = re.compile(r"_?(?:[A-Z0-9_]*_)?(?:MOVES|TRANSITIONS)")


def _state_ref(node):
    return (isinstance(node, ast.Constant) and (node.value is None or isinstance(node.value, str))) or isinstance(
        node, (ast.Name, ast.Attribute))


def _state_pair(node):
    return isinstance(node, ast.Tuple) and len(node.elts) == 2 and all(_state_ref(e) for e in node.elts)


def _unwrap(value):
    if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
            and value.func.id in ("frozenset", "set", "dict") and len(value.args) == 1 and not value.keywords):
        return value.args[0]
    return value


def _setlike(node):
    empty = (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("frozenset", "set")
             and not node.args)
    return empty or isinstance(_unwrap(node), (ast.Set, ast.List, ast.Tuple))


def _move_shaped(value):
    value = _unwrap(value)
    if isinstance(value, (ast.Set, ast.List, ast.Tuple)):
        return bool(value.elts) and all(_state_pair(e) for e in value.elts)
    if isinstance(value, ast.Dict):
        keys = [k for k in value.keys if k is not None]
        if keys and all(_state_pair(k) for k in keys):
            return True
        return bool(keys) and all(_state_ref(k) for k in keys) and all(_setlike(v) for v in value.values)
    return False


def move_tables(trees, production=default_production):
    """Module constants named like a move table whose value is a set of (leaves, enters) pairs or a table of them."""
    out = []
    for rel, tree in _prod(trees, production).items():
        for name, value, line in _assign_targets(tree):
            if _MOVE_NAME.fullmatch(name) and _move_shaped(value):
                out.append(Hit(f"{rel}:{name}", line, "a declared move table"))
    return out


_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


@_per_node
def _own(node):
    # Every node under `node` that is not inside a nested function or class.
    out, todo = [], list(ast.iter_child_nodes(node))
    while todo:
        n = todo.pop()
        if isinstance(n, _DEFS):
            continue
        out.append(n)
        todo.extend(ast.iter_child_nodes(n))
    return sorted(out, key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0)))


def _call_name(call):
    f = call.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None


def _bodies(tree):
    # (qualname, node) for the module and each function, so a scan of own nodes covers every statement once.
    yield "<module>", tree
    yield from _scopes(tree)


def _kw(call, name):
    return next((k.value for k in call.keywords if k.arg == name), None)


def _false(node):
    return isinstance(node, ast.Constant) and node.value in (False, None, 0)


_LINK_SQL = re.compile(r"(?is)^\s*(?:INSERT|UPDATE|REPLACE)\b")
_DEDUP_SQL = re.compile(r"(?is)\bON\s+CONFLICT\b|\bINSERT\s+OR\s+(?:IGNORE|REPLACE)\b|^\s*REPLACE\b")
_DEDUP_KW = {"dedup", "dedupe", "dedup_key", "idempotency_key", "unique_key"}


def _committers(prod):
    # short name -> {rel: whether that module's definition commits}.
    out = {}
    for rel, tree in prod.items():
        for name, fn in _scopes(tree):
            commits = any(isinstance(n, ast.Call) and _call_name(n) == "commit" and not n.args for n in _own(fn))
            homes = out.setdefault(name.rsplit(".", 1)[-1], {})
            homes[rel] = homes.get(rel, False) or commits
    return out


def _from_base(rel, n):
    pkg = rel.split("/")[:-1]
    base = n.module or ""
    if n.level:
        up = pkg[:len(pkg) - (n.level - 1)] if n.level > 1 else pkg
        base = ".".join(up + ([base] if base else []))
    return base


def _bound(rel, tree, by_name):
    # local name -> (dotted module, attribute or None) for each import in the module.
    out = {}
    for n in _walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                out[a.asname or a.name.split(".")[0]] = (a.name if a.asname else a.name.split(".")[0], None)
        elif isinstance(n, ast.ImportFrom):
            base = _from_base(rel, n)
            for a in n.names:
                if a.name == "*":
                    continue
                sub = f"{base}.{a.name}" if base else a.name
                out[a.asname or a.name] = (sub, None) if sub in by_name else (base, a.name)
    return out


def _stars(rel, tree):
    # The modules a file star-imports, at module level.
    return [_from_base(rel, n) for n in tree.body
            if isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)]


def _dotted_expr(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else None


def _module_names(prod):
    by_name = {}
    for rel in prod:
        for d in _dotted(rel):
            by_name.setdefault(d, set()).add(rel)
    return by_name


def _receiver(dotted, bound):
    # (dotted path a receiver names through this file's imports, whether it is a bare module import), or (None, False).
    head, _, rest = (dotted or "").partition(".")
    mod, attr = bound.get(head, (None, None))
    if mod is None:
        return None, False
    return ".".join(p for p in (mod, attr, rest) if p), attr is None and not rest


def _module_of(dotted, bound, by_name):
    # The module a dotted receiver names through this file's imports, or None when it names something else.
    full, plain = _receiver(dotted, bound)
    return full if full is not None and (plain or full in by_name) else None


def _same_module(a, b, by_name):
    return a == b or bool(by_name.get(a, set()) & by_name.get(b, set()))


def _movers(rel, bound, by_name, writers=()):
    # (is_module(receiver), is_writer(func)) for one file: a configured "pkg.mod:fn" is a (src, dst) move.
    specs = [w.partition(":")[::2] for w in writers]

    def is_module(v):
        return _plain_os(v) or _module_of(_dotted_expr(v), bound, by_name) is not None

    def is_writer(f):
        for mod, fn in specs:
            if isinstance(f, ast.Name):
                got, attr = bound.get(f.id, (None, None))
                if (f.id == fn and got is None and rel in by_name.get(mod, ())) or (
                        attr == fn and _same_module(got, mod, by_name)):
                    return True
            elif isinstance(f, ast.Attribute) and f.attr == fn:
                got = _module_of(_dotted_expr(f.value), bound, by_name)
                if got is not None and _same_module(got, mod, by_name):
                    return True
        return False
    return is_module, is_writer


def _move_pair(call, is_module, is_writer):
    # [src, dst] of a move: replace/rename as a function or through a module, `p.replace(q)`, or a configured writer.
    f = call.func
    if is_writer(f) or (_call_name(call) in ("replace", "rename")
                        and (isinstance(f, ast.Name) or is_module(f.value))):
        return call.args[:2] if len(call.args) >= 2 else None
    if _call_name(call) in ("replace", "rename"):
        return [f.value, call.args[0]] if len(call.args) == 1 else None
    return None


def _plain_os(v):
    return ast.unparse(v) == "os"


_REEXPORT_DEPTH = 4
_HELPER_DEPTH = 2


class _Calls:
    # Resolves a callee to the (rel, short name) definitions it reaches, through imports and package re-exports.
    def __init__(self, prod):
        self.defs = _committers(prod)
        self.fns = {}
        for rel, tree in prod.items():
            for name, fn in _scopes(tree):
                self.fns.setdefault((rel, name.rsplit(".", 1)[-1]), []).append(fn)
        self.by_name = _module_names(prod)
        self.bounds = {rel: _bound(rel, tree, self.by_name) for rel, tree in prod.items()}
        self.stars = {rel: _stars(rel, tree) for rel, tree in prod.items()}

    def reach(self, rels, name, depth=_REEXPORT_DEPTH, seen=frozenset()):
        out = set()
        for r in rels:
            if r in self.defs.get(name, {}):
                out.add((r, name))
                continue
            if depth == 0 or (r, name) in seen:
                continue
            mod, attr = self.bounds[r].get(name, (None, None))
            if attr is not None:
                out |= self.reach(self.by_name.get(mod, ()), attr, depth - 1, seen | {(r, name)})
            elif name not in self.bounds[r]:
                for star in self.stars[r]:
                    out |= self.reach(self.by_name.get(star, ()), name, depth - 1, seen | {(r, name)})
        return out

    def resolve(self, rel, f):
        # (keys, every): a resolved call reaches any of keys; an unresolved receiver may be every one of them.
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
        if name is None:
            return set(), False
        homes, bound = self.defs.get(name, {}), self.bounds[rel]
        if isinstance(f, ast.Name):
            return self.reach({rel}, name, _REEXPORT_DEPTH + 1), False
        if isinstance(f.value, ast.Name) and f.value.id in ("self", "cls"):
            return ({(rel, name)} if rel in homes else set()), False
        full, _ = _receiver(_dotted_expr(f.value), bound)
        if full is None:
            return {(r, name) for r in homes}, True
        while full and full not in self.by_name:
            full = full.rpartition(".")[0]
        return self.reach(self.by_name.get(full, ()), name), False

    def holds(self, rel, f, pred, resolved=False):
        keys, every = self.resolve(rel, f)
        if every and resolved:
            return False
        return bool(keys) and (all if every else any)(pred(k) for k in keys)

    def targets(self, entry):
        # `pkg.mod:name` or `pkg/mod.py:name` -> the definitions it names; a module outside the tree names nothing.
        where, _, name = entry.rpartition(":")
        name = name.rsplit(".", 1)[-1]
        if where.endswith(".py"):
            rels = {r for r in self.bounds if r == where or r.endswith("/" + where)}
        else:
            rels = self.by_name.get(where, set())
        got = self.reach(rels, name)
        if rels and not got:
            raise ValueError(f"commit_then_link committer {entry!r} names nothing its module defines or imports")
        return got


def _sql_arg(n, fn):
    # The call's first argument as SQL text, read through a name the function assigns a string to.
    if not n.args:
        return None
    a = n.args[0]
    if isinstance(a, ast.Name) and fn is not None:
        return next((t for s in _own(fn) if isinstance(s, ast.Assign)
                     and any(isinstance(x, ast.Name) and x.id == a.id for x in s.targets)
                     for t in [_sql_text(s.value)] if t), None)
    return _sql_text(a)


def _write_call(n, fn=None):
    sql = _sql_arg(n, fn)
    return (_call_name(n) in ("execute", "executemany") and bool(sql) and bool(_LINK_SQL.search(sql))
            and not _DEDUP_SQL.search(sql))


def commit_then_link(trees, production=default_production, committers=()):
    """A helper that commits, whose returned id is then written by a second write: a death between leaves one."""
    prod = _prod(trees, production)
    calls = _Calls(prod)
    extra = {c for c in committers if ":" not in c}
    named = set().union(*(calls.targets(c) for c in committers if ":" in c))

    def resolves(rel, f):
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
        if name is None:
            return False
        if name in extra:
            return True
        return calls.holds(rel, f, commits_def)

    def deferred(call):
        flag = _kw(call, "commit")
        return (flag is not None and _false(flag)) or any(k.arg in _DEDUP_KW for k in call.keywords)

    memo, cmemo = {}, {}

    def commits_def(key, depth=_HELPER_DEPTH):
        # A definition commits in its own body, is named, or returns what a committing call gave it.
        if key in named or calls.defs[key[1]].get(key[0]):
            return True
        if depth == 0:
            return False
        if (key, depth) not in cmemo:
            cmemo[key, depth] = False
            cmemo[key, depth] = any(_returns_commit(key[0], fn, depth) for fn in calls.fns.get(key, ()))
        return cmemo[key, depth]

    def _returns_commit(rel, fn, depth):
        def inner(m):
            return isinstance(m, ast.Call) and not deferred(m) and calls.holds(
                rel, m.func, lambda k: commits_def(k, depth - 1) and sql_writes(k, _HELPER_DEPTH), resolved=True)
        nodes = _own(fn)
        got = {t.id for n in nodes if isinstance(n, ast.Assign) and any(inner(m) for m in _walk(n.value))
               for x in n.targets for t in _walk(x) if isinstance(t, ast.Name)}
        return any(isinstance(n, ast.Return) and n.value is not None
                   and any(inner(m) or (isinstance(m, ast.Name) and m.id in got) for m in _walk(n.value))
                   for n in nodes)

    def sql_writes(key, depth):
        # INSERT/UPDATE SQL in the body or within `depth` resolved calls: a commit after reads alone is not one.
        if (key, depth, "sql") not in memo:
            memo[key, depth, "sql"] = False
            memo[key, depth, "sql"] = any(
                _write_call(n, fn) or (depth > 0 and calls.holds(
                    key[0], n.func, lambda k: sql_writes(k, depth - 1), resolved=True))
                for fn in calls.fns.get(key, ()) for n in _own(fn) if isinstance(n, ast.Call))
        return memo[key, depth, "sql"]

    def writes(key, depth):
        # A helper writes when its body runs INSERT/UPDATE SQL or a committing call, or calls one that does.
        if (key, depth) in memo:
            return memo[key, depth]
        memo[key, depth] = False
        rel = key[0]
        found = any(
            _write_call(n, fn) or (not deferred(n) and resolves(rel, n.func))
            or (depth > 0 and calls.holds(rel, n.func, lambda k: writes(k, depth - 1), resolved=True))
            for fn in calls.fns.get(key, ()) for n in _own(fn) if isinstance(n, ast.Call))
        memo[key, depth] = found
        return found

    out = []
    for rel, tree in prod.items():
        for name, fn in _bodies(tree):
            short = name.rsplit(".", 1)[-1]
            nodes = _own(fn)
            aliases = set()

            def committing(f, aliases=aliases, short=short, rel=rel):
                if isinstance(f, ast.Name) and f.id in aliases:
                    return True
                got = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
                return got != short and resolves(rel, f)
            for n in nodes:
                if isinstance(n, ast.Assign) and not isinstance(n.value, ast.Call) and any(
                        isinstance(r, (ast.Name, ast.Attribute)) and committing(r) for r in _walk(n.value)):
                    aliases |= {t.id for t in n.targets if isinstance(t, ast.Name)}

            def commits(call):
                return isinstance(call, ast.Call) and committing(call.func) and not deferred(call)
            tainted, first, since, within = set(), None, {}, {}
            looped = {id(m) for loop in nodes if isinstance(loop, (ast.For, ast.AsyncFor, ast.While))
                      for m in _walk(loop)}

            def taint(n, got, tainted=tainted, since=since, within=within, looped=looped):
                tainted.update(got)
                for g in got:
                    since[g] = min(since.get(g, n.lineno), n.lineno)
                if id(n) not in looped:
                    within.update({id(m): n.lineno for m in _walk(n)})
            for n in nodes:
                value = n.value if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)) else None
                if value is not None and any(commits(m) for m in _walk(value)):
                    targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                    keys = {id(x) for t in targets for s in _walk(t) if isinstance(s, ast.Subscript)
                            for x in _walk(s.slice)}
                    taint(n, {x.id for t in targets for x in _walk(t) if isinstance(x, ast.Name) and id(x) not in keys})
                    first = first or n.lineno
                elif (isinstance(n, ast.Call) and _call_name(n) in ("append", "add", "extend")
                      and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)
                      and any(commits(m) for a in n.args for m in _walk(a))):
                    taint(n, {n.func.value.id})
                    first = first or n.lineno
            if not tainted:
                continue
            for n in nodes:
                if not isinstance(n, ast.Call) or n.lineno < first:
                    continue
                args = n.args + [k.value for k in n.keywords]
                # A statement's own assignment happens after its calls run, so it taints only later statements.
                live = {t for t in tainted if since[t] < within[id(n)]} if id(n) in within else tainted
                passed = any(live & _names(a) for a in args)
                link = _write_call(n, fn) and any(live & _names(a) for a in args[1:])
                link = link or (commits(n) and passed)
                link = link or (passed and _call_name(n) not in ("execute", "executemany")
                                and calls.holds(rel, n.func, lambda k: writes(k, _HELPER_DEPTH), resolved=True))
                if link:
                    out.append(Hit(f"{rel}:{name}", n.lineno, "a committed id written by a second, separate write; "
                                   "a death between the two leaves the first with nothing pointing at it"))
                    break
    return out


_STOPS_ON = {"ValueError", "JSONDecodeError"}


def _stop_reader(fn):
    for loop in (n for n in _own(fn) if isinstance(n, (ast.For, ast.While))):
        for t in (n for n in _own(loop) if isinstance(n, ast.Try)):
            if not any(isinstance(m, ast.Call) and _call_name(m) == "loads" for b in t.body for m in _walk(b)):
                continue
            for h in t.handlers:
                caught = {x.id if isinstance(x, ast.Name) else x.attr for x in _walk(h.type or ast.Name("BaseException"))
                          if isinstance(x, (ast.Name, ast.Attribute))}
                if caught & _STOPS_ON and any(isinstance(s, (ast.Break, ast.Return)) for b in h.body for s in _walk(b)):
                    return True
    return False


def _mode(call):
    m = _kw(call, "mode")
    if m is None:
        pos = 1 if isinstance(call.func, ast.Name) else 0
        m = call.args[pos] if len(call.args) > pos else None
    return _str(m) or ""


def _appends(fn):
    return any(isinstance(n, ast.Call) and _call_name(n) == "open" and "a" in _mode(n) and "+" not in _mode(n)
               for n in _own(fn))


def _repairs(fn):
    for n in _own(fn):
        if not isinstance(n, ast.Call):
            continue
        if _call_name(n) in ("seek", "truncate"):
            return True
        if _call_name(n) == "endswith" and n.args and isinstance(n.args[0], ast.Constant) \
                and n.args[0].value in ("\n", b"\n"):
            return True
    return False


def torn_append(trees, production=default_production):
    """An appender to a line-per-record file whose reader stops at the first bad line: a torn line hides the rest."""
    out = []
    for rel, tree in _prod(trees, production).items():
        scopes = list(_scopes(tree))
        if not any(_stop_reader(fn) for _, fn in scopes):
            continue
        for name, fn in scopes:
            if _appends(fn) and not _repairs(fn):
                out.append(Hit(f"{rel}:{name}", fn.lineno, "appends after a possibly torn last line, and the "
                               "reader in this module stops at the first line it cannot parse"))
    return out


def _new_session(call):
    if _call_name(call) != "Popen":
        return False
    sess, pre, group = _kw(call, "start_new_session"), _kw(call, "preexec_fn"), _kw(call, "process_group")
    if sess is not None and not _false(sess):
        return True
    if pre is not None and "setsid" in ast.unparse(pre):
        return True
    if group is not None and not (isinstance(group, ast.Constant) and group.value is None):
        return True
    argv = call.args[0] if call.args else _kw(call, "args")
    return isinstance(argv, (ast.List, ast.Tuple)) and bool(argv.elts) and _str(argv.elts[0]) == "setsid"


_STOP_NAME = re.compile(r"(?i)stop|kill|term|reap|shutdown|close")


def _installs_term(node):
    nodes = _walk(node)
    return (any(isinstance(n, ast.Call) and _call_name(n) == "signal" for n in nodes)
            and any((isinstance(n, ast.Name) and n.id == "SIGTERM") or (isinstance(n, ast.Attribute)
                    and n.attr == "SIGTERM") for n in nodes))


def _dotted(rel):
    mod = rel[:-3] if rel.endswith(".py") else rel
    parts = mod.split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    names = {".".join(parts)}
    for i in range(1, len(parts)):
        names.add(".".join(parts[i:]))
    return names


def _imports(rel, tree, by_name):
    pkg = rel.split("/")[:-1]
    out = set()
    for n in _walk(tree):
        mods = []
        if isinstance(n, ast.Import):
            mods = [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom):
            base = n.module or ""
            if n.level:
                up = pkg[:len(pkg) - (n.level - 1)] if n.level > 1 else pkg
                base = ".".join(up + ([base] if base else []))
            mods = [base] + [f"{base}.{a.name}" if base else a.name for a in n.names]
        for m in mods:
            while m:
                if m in by_name:
                    out |= by_name[m]
                    break
                m = m.rpartition(".")[0]
    return out


def _entry(rel, tree):
    return rel.endswith("__main__.py") or any(
        isinstance(n, ast.Compare) and isinstance(n.left, ast.Name) and n.left.id == "__name__"
        and any(_str(c) == "__main__" for c in n.comparators) for n in _walk(tree))


def _late(fn_name, node, finals):
    return fn_name.rsplit(".", 1)[-1] in ("__exit__", "__aexit__", "__del__") or id(node) in finals


def _finals(fn):
    return {id(m) for t in _own(fn) if isinstance(t, ast.Try) for s in t.finalbody for m in _walk(s)}


def _atexit_names(tree):
    return {ast.unparse(n.args[0]).rsplit(".", 1)[-1] for n in _walk(tree)
            if isinstance(n, ast.Call) and _call_name(n) == "register" and n.args
            and isinstance(n.func, ast.Attribute) and ast.unparse(n.func.value) == "atexit"}


def _stops(fn, handle):
    for n in _own(fn):
        if not isinstance(n, ast.Call):
            continue
        name = _call_name(n) or ""
        recv = n.func.value if isinstance(n.func, ast.Attribute) else None
        on_handle = recv is not None and handle(recv) and name in ("terminate", "kill", "send_signal")
        passes = _STOP_NAME.search(name) and any(handle(x) for a in n.args for x in _walk(a))
        if on_handle or passes:
            yield n


def _orphan_popens(rel, tree, protected_fn):
    atexits = _atexit_names(tree)
    owner = _innermost(tree)
    scopes = dict(_scopes(tree))
    parent = {id(c): p for p in _walk(tree) for c in ast.iter_child_nodes(p)}
    for call in (n for n in _walk(tree) if isinstance(n, ast.Call) and _new_session(n)):
        name = owner.get(id(call), "<module>")
        fn = scopes.get(name, tree)
        up = parent.get(id(call))
        var = attr = None
        if isinstance(up, ast.Assign) and len(up.targets) == 1:
            t = up.targets[0]
            var = t.id if isinstance(t, ast.Name) else None
            attr = t.attr if isinstance(t, ast.Attribute) else None
        elif isinstance(up, ast.withitem) and isinstance(up.optional_vars, ast.Name):
            var = up.optional_vars.id
        if var is None and attr is None:
            continue
        if attr is not None:
            def handle(x, a=attr):
                return isinstance(x, ast.Attribute) and x.attr == a
            homes = list(scopes.items())
        else:
            def handle(x, v=var):
                return isinstance(x, ast.Name) and x.id == v
            homes = [(name, fn)]
        stops = [(h, s) for h, f in homes for s in _stops(f, handle)]
        if not stops or protected_fn(call, fn, parent):
            continue
        if all(_late(h, s, _finals(scopes.get(h, tree))) or h.rsplit(".", 1)[-1] in atexits for h, s in stops):
            yield Hit(f"{rel}:{name}", call.lineno, "a child in its own session stopped only on the way out "
                      "(finally, __exit__, atexit); a SIGTERM or SIGKILL to the owner skips that and leaves the child")


_MARK_WRITE = ("write_text", "write_bytes", "touch")
_OWNED = re.compile(r"(?i)pid|expir|deadline|ttl|until|lease")


def _mark_key(recv):
    if isinstance(recv, ast.Name):
        return recv.id
    if isinstance(recv, ast.Attribute):
        return recv.attr
    if isinstance(recv, ast.BinOp) and isinstance(recv.op, ast.Div):
        return _str(recv.right)
    return None


def _marker_files(prod, by_name, writers=()):
    writes, lifts, moved = {}, {}, set()
    for rel, tree in sorted(prod.items()):
        movers = _movers(rel, _bound(rel, tree, by_name), by_name, writers)
        for name, fn in _bodies(tree):
            for n in _own(fn):
                pair = _move_pair(n, *movers) if isinstance(n, ast.Call) else None
                if pair is not None and _mark_key(pair[0]):
                    moved.add(_mark_key(pair[0]))
                    continue
                if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)):
                    continue
                key = _mark_key(n.func.value)
                if not key:
                    continue
                if n.func.attr in _MARK_WRITE:
                    owned = any(_OWNED.search(x.id if isinstance(x, ast.Name) else x.attr if isinstance(
                        x, ast.Attribute) else _str(x) or "") for x in _walk(fn))
                    writes.setdefault(key, []).append((rel, name, n.lineno, owned))
                elif n.func.attr == "unlink":
                    lifts.setdefault(key, set()).add((rel, name))
    for key, rows in writes.items():
        lifted = lifts.get(key, set())
        homes = {rel for rel, *_ in rows}
        if key in moved or not {r for r, _ in lifted} & homes or any(owned for *_, owned in rows) or len(lifted) > 1:
            continue
        rel, _, line, _ = rows[0]
        lifter = ":".join(next(iter(lifted)))
        yield Hit(f"{rel}:{key}", line, f"a marker file with no pid or expiry, lifted only by {lifter}; "
                  "if that path does not run, the marker stays")


def orphanable_child(trees, production=default_production, writers=()):
    """A new-session child whose only stop runs on the way out, reached from an entry point with no SIGTERM handler;
    and a marker file with no owner pid or expiry that one path alone lifts."""
    prod = _prod(trees, production)
    by_name = _module_names(prod)
    edges = {rel: _imports(rel, tree, by_name) for rel, tree in prod.items()}
    term_fns = {name.rsplit(".", 1)[-1] for tree in prod.values() for name, fn in _scopes(tree) if _installs_term(fn)}

    def reach(start):
        seen, todo = set(), [start]
        while todo:
            r = todo.pop()
            if r not in seen:
                seen.add(r)
                todo.extend(edges.get(r, ()))
        return seen
    entries = {rel: (reach(rel), _installs_term(tree)) for rel, tree in prod.items() if _entry(rel, tree)}

    out = []
    for rel, tree in prod.items():
        def protected(call, fn, parent, rel=rel):
            if _installs_term(fn):
                return True
            node = call
            while id(node) in parent:
                node = parent[id(node)]
                if isinstance(node, (ast.With, ast.AsyncWith)) and any(
                        isinstance(i.context_expr, ast.Call) and _call_name(i.context_expr) in term_fns
                        for i in node.items):
                    return True
            reaching = [term for closure, term in entries.values() if rel in closure]
            return bool(reaching) and all(reaching)
        out.extend(_orphan_popens(rel, tree, protected))
    out.extend(_marker_files(prod, by_name, writers))
    return out


_CLOCKS = {"time", "monotonic", "perf_counter", "monotonic_ns", "time_ns", "perf_counter_ns", "now", "utcnow"}
_DEADLINE_PARAM = re.compile(r"(?i)deadline|until|stop_at|expires?|timeout")


def _clocked(node, clock_vars):
    return any((isinstance(n, ast.Call) and _call_name(n) in _CLOCKS) or (isinstance(n, ast.Name)
               and n.id in clock_vars) for n in _walk(node))


def _waits(loop):
    for n in _own(loop):
        if not isinstance(n, ast.Call):
            continue
        name = _call_name(n)
        if name in ("sleep", "wait"):
            return True
        if name == "get" and isinstance(n.func, ast.Attribute) and re.search(r"(?i)queue|^q$|_q$",
                                                                             ast.unparse(n.func.value)):
            return True
    return False


def undeadlined_wait(trees, production=default_production):
    """A while loop that sleeps or waits with no clock comparison and no capped counter: it can wait forever."""
    out = []
    for rel, tree in _prod(trees, production).items():
        for name, fn in _bodies(tree):
            nodes = _own(fn)
            args = fn.args if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) else None
            params = {a.arg for a in (args.posonlyargs + args.args + args.kwonlyargs if args else [])
                      if _DEADLINE_PARAM.search(a.arg)}
            for loop in (n for n in nodes if isinstance(n, ast.While)):
                if not _waits(loop):
                    continue
                clock_vars = set(params)
                for n in nodes:
                    if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.lineno < loop.lineno and n.value is not None \
                            and _clocked(n.value, clock_vars):
                        targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                        clock_vars |= {x.id for t in targets for x in _walk(t) if isinstance(x, ast.Name)}
                body = _own(loop)
                counters = {n.target.id for n in body if isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name)}
                compares = [c for c in [*_walk(loop.test), *body] if isinstance(c, ast.Compare)]
                if any(_clocked(c, clock_vars) or counters & _names(c) for c in compares):
                    continue
                out.append(Hit(f"{rel}:{name}", loop.lineno, "a loop that waits with no deadline and no cap; "
                               "nothing ends it but the condition it waits on"))
                break
    return out


def _consts(tree):
    return {name: _str(v) for name, v, _ in _assign_targets(tree) if _str(v) is not None}


def _collections(tree):
    # {name: elements} for module constants bound to a literal collection of state names.
    out = {}
    for name, v, _ in _assign_targets(tree):
        v = _unwrap(v)
        if isinstance(v, (ast.Set, ast.List, ast.Tuple)) and v.elts and all(_state_ref(e) for e in v.elts):
            out[name] = v.elts
    return out


def _froms(node, colls):
    # The elements of a from-states collection, written inline or as a module constant; None for anything else.
    node = _unwrap(node)
    if isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        return node.elts
    ident = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None
    return colls.get(ident)


def _action_move(node, colls):
    # An action's (from-states, to-state) value: a collection of state names, then one state name.
    node = _unwrap(node)
    return (isinstance(node, (ast.Tuple, ast.List)) and len(node.elts) == 2
            and _froms(node.elts[0], colls) is not None and _state_ref(node.elts[1]))


def _action_table(value, colls):
    return isinstance(value, ast.Dict) and bool(value.values) and all(_action_move(v, colls) for v in value.values)


def _pairs(value, colls=None):
    colls = colls or {}
    value = _unwrap(value)
    if isinstance(value, (ast.Set, ast.List, ast.Tuple)):
        return [(e.elts[0], e.elts[1]) for e in value.elts if _state_pair(e)]
    if isinstance(value, ast.Dict):
        keys = [k for k in value.keys if k is not None]
        if keys and all(_state_pair(k) for k in keys):
            return [(k.elts[0], k.elts[1]) for k in keys]
        if _action_table(value, colls):
            return [(f, _unwrap(v).elts[1]) for v in value.values for f in _froms(_unwrap(v).elts[0], colls)]
        out = []
        for k, v in zip(value.keys, value.values):
            inner = _unwrap(v)
            out += [(k, e) for e in getattr(inner, "elts", [])]
            if not getattr(inner, "elts", None):
                out.append((k, None))
        return out
    return []


def _table_states(rel, tree, name, value, consts):
    # {state: frozenset(next)} and {state: names that stand for it} from a move table's literal.
    def key(node):
        if node is None:
            return None, set()
        if isinstance(node, ast.Constant):
            return node.value, set()
        ident = node.id if isinstance(node, ast.Name) else node.attr
        return consts.get(ident, ident), {ident}
    table, names = {}, {}
    for frm, to in _pairs(value, _collections(tree)):
        if not (_state_ref(frm) and (to is None or _state_ref(to))):
            continue
        (f, fn), (t, tn) = key(frm), key(to)
        names.setdefault(f, set()).update(fn)
        table.setdefault(f, set())
        if to is not None:
            names.setdefault(t, set()).update(tn)
            table[f].add(t)
            table.setdefault(t, set())
    return table, names


def _registered_tables(tables, prod):
    from gauntlet import moves
    for t in tables:
        rel, _, name = t.site.partition(":")
        tree = prod.get(rel)
        consts = _consts(tree) if tree is not None else {}
        table = moves.normalize(t.moves)
        names = {s: {c for c, v in consts.items() if v == s} for s in table}
        line = next((ln for n, _, ln in _assign_targets(tree) if n == name), 1) if tree is not None else 1
        yield rel, name, line, table, names


def _found_tables(prod):
    for rel, tree in prod.items():
        consts = _consts(tree)
        for name, value, line in _assign_targets(tree):
            if _MOVE_NAME.fullmatch(name) and _move_shaped(value):
                table, names = _table_states(rel, tree, name, value, consts)
                yield rel, name, line, table, names


@_per_node
def _state_marks(tree):
    # Each node a state can be named by, keyed by what names it, with the comparisons and attributes it sits in.
    jstr = {id(v) for n in _walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    named, around, texts = collections.defaultdict(list), {}, []
    stack = [(tree, ())]
    while stack:
        n, encl = stack.pop()
        key = (("c", n.value) if isinstance(n, ast.Constant) and isinstance(n.value, str) else
               ("n", n.id) if isinstance(n, ast.Name) else ("a", n.attr) if isinstance(n, ast.Attribute) else None)
        if key:
            named[key].append(n)
            if encl:
                around[id(n)] = encl
        text = _sql_text(n)
        if text and text.count("'") > 1:
            texts.append((n, text))
        if isinstance(n, ast.match_case):
            stack.append((n.pattern, encl + (n,)))
            stack.extend((c, encl) for c in ast.iter_child_nodes(n) if c is not n.pattern)
        else:
            inner = encl + (n,) if isinstance(n, (ast.Compare, ast.Attribute)) else encl
            stack.extend((c, inner) for c in ast.iter_child_nodes(n))
    return jstr, dict(named), around, texts


def _quoted(texts, wanted, longest):
    # {state: text nodes holding 'state'}, from the quote pairs no further apart than the longest state.
    out = collections.defaultdict(list)
    for n, text in texts:
        quotes = [m.start() for m in re.finditer("'", text)]
        held = set()
        for a, i in enumerate(quotes):
            for j in itertools.islice(quotes, a + 1, None):
                if j - i - 1 > longest:
                    break
                s = text[i + 1:j]
                if s in wanted and s not in held:
                    held.add(s)
                    out[s].append(n)
    return out


def _state_index(prod, wanted):
    # One pass over the trees: {key: [rel]}, {state: [(rel, text node)]} and each tree's mentions.
    mentions = {rel: _state_marks(tree) for rel, tree in prod.items()}
    named, quoted = collections.defaultdict(list), collections.defaultdict(list)
    longest = max(map(len, wanted), default=-1)
    for rel, (_, keyed, _, texts) in mentions.items():
        for key in keyed:
            named[key].append(rel)
        for state, nodes in _quoted(texts, wanted, longest).items():
            quoted[state] += [(rel, n) for n in nodes]
    return named, quoted, mentions


_WHERE = re.compile(r"(?is)\bWHERE\b(.*)$")


def _uses(index, state, names, home, skip):
    # ({rel: reads}, {rel: writes}): a read compares against the state or filters on it in SQL; any other mention
    # is a write. Only the nodes that name the state are visited.
    named, quoted, mentions = index
    keys = [("c", state)] if isinstance(state, str) else []
    keys += [(kind, x) for x in names for kind in ("n", "a")]
    hits = [(rel, m) for key in keys for rel in named.get(key, ()) for m in mentions[rel][1][key]]
    reads, writes = collections.Counter(), collections.Counter()
    compares, covered, mentioned = set(), set(), {}
    for rel, m in hits:
        mentioned[id(m)] = rel, m
        skipped = skip if rel == home else ()
        for c in mentions[rel][2].get(id(m), ()):
            if isinstance(c, ast.Attribute):
                mentioned[id(c)] = rel, c
            elif id(c) not in skipped:
                covered.add(id(m))
                if id(c) not in compares:
                    compares.add(id(c))
                    reads[rel] += 1
    for rel, n in quoted.get(state, ()):
        if id(n) in (skip if rel == home else ()) or id(n) in mentions[rel][0]:
            continue
        where = _WHERE.search(_sql_text(n))
        if where and f"'{state}'" in where.group(1):
            reads[rel] += 1
        else:
            writes[rel] += 1
    for rel, n in mentioned.values():
        if id(n) in (skip if rel == home else ()) or id(n) in mentions[rel][0] or id(n) in covered:
            continue
        if not (isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)):
            writes[rel] += 1
    return reads, writes


def terminal_without_reader(trees, production=default_production, tables=None):
    """A state no move leaves whose only mentions are in the modules that write it: nothing settles, expires or
    reports a row that reaches it. `tables` are registered MoveTables; without them the declared tables are read."""
    prod = _prod(trees, production)
    found = list(_registered_tables(tables, prod)) if tables else list(_found_tables(prod))
    terminal = [(row, sorted((s for s, nxt in row[3].items() if not nxt and s is not None), key=str)) for row in found]
    index = _state_index(prod, {s for _, states in terminal for s in states if isinstance(s, str)}) if found else None
    out = []
    for (rel, name, line, table, names), states in terminal:
        home = prod.get(rel)
        decl = set()
        if home is not None:
            decl = {id(m) for n, v, _ in _assign_targets(home) if n == name or n in set().union(*names.values())
                    for m in _walk(v)}
        for state in states:
            reads, writes = _uses(index, state, names.get(state, set()), rel, decl)
            readers, writers = {r for r, k in reads.items() if k}, {rel} | {r for r, k in writes.items() if k}
            if not readers - writers:
                out.append(Hit(f"{rel}:{name}:{state}", line, "no move leaves this state and nothing outside the "
                               "modules that write it reads it: a row that lands here is never settled or reported"))
    return out


_SQL_START = re.compile(r"(?s)^\s*(?:SELECT|UPDATE|DELETE|WITH|INSERT)\b")
_BY_ID = re.compile(r"(?is)\bWHERE\s+(?:\w+\.)?id\s*(?:=|\bIN\b)")
_CREATE = re.compile(r"(?is)\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)")


def _concat(node, hole=None):
    # A string chain's text, with each interpolated or concatenated expression kept as its source (or as `hole`).
    def fill(e):
        return hole if hole is not None else f" {ast.unparse(e)} "
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else fill(v.value) for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _concat(node.left, hole), _concat(node.right, hole)
        if left is None and right is None:
            return None
        return (left if left is not None else fill(node.left)) + (right if right is not None else fill(node.right))
    return None


_KEYWORDS = frozenset(
    "select insert update delete replace with into from where set values join left right inner outer cross on "
    "conflict do nothing or ignore and not null is in like glob create table alter add column drop if exists "
    "primary key unique foreign references check constraint distinct as order by group having limit returning "
    "default union all".split())
_LOWER_SQL = re.compile(r"(?s)^\s*\(?\s*(?:(?:create|alter|drop)\s+(?:table|index|unique)\b|"
                        r"(?:select|insert|update|delete|replace|with)\b(?=.*\b(?:from|into|set)\b)"
                        r"(?=.*(?:[=?*(;,]|%s|:\w|\b(?:where|values|join)\b)))")


def _sql_case(text):
    # Lowercase SQL read as SQL: its keywords uppercased, identifiers kept. Prose like "select a job from jobs" is not.
    if not _LOWER_SQL.match(text):
        return text
    return re.sub(r"\b[a-z]+\b", lambda m: m.group(0).upper() if m.group(0) in _KEYWORDS else m.group(0), text)


def _strings(tree, hole=None):
    # (qualname, line, text) for each outermost string expression: a chain is read whole, never part by part.
    owner = _innermost(tree)
    inner = set()
    out = []
    for n in _walk(tree):
        if id(n) in inner or not isinstance(n, (ast.Constant, ast.JoinedStr, ast.BinOp)):
            continue
        text = _concat(n, hole)
        if text is None:
            continue
        inner |= {id(m) for m in _walk(n) if m is not n}
        out.append((owner.get(id(n), "<module>"), n.lineno, _sql_case(text)))
    return out


def _word(names):
    return re.compile(r"(?<![\w.])(?:\w+\.)*(?:" + "|".join(map(re.escape, names)) + r")\b") if names else None


def _declared_scoped(prod, columns):
    col = _word(columns)
    out = set()
    for tree in prod.values():
        for _, _, text in _strings(tree):
            parts = _CREATE.split(text)
            for name, body in zip(parts[1::2], parts[2::2]):
                if col.search(body):
                    out.add(name.lower())
    return out


_ORM_QUERY = {"select", "query", "update", "delete"}


def _unique(call):
    return any(k.arg in ("unique", "primary_key") and isinstance(k.value, ast.Constant) and k.value.value is True
               for k in call.keywords)


def _scoped_models(prod, columns):
    # {model class: (table, its unique and key columns)} for SQLAlchemy models that map a scope column.
    out = {}
    for tree in prod.values():
        for n in _walk(tree):
            if isinstance(n, ast.ClassDef):
                table = next((_str(st.value) for st in n.body if isinstance(st, ast.Assign) and len(st.targets) == 1
                              and getattr(st.targets[0], "id", None) == "__tablename__"), None)
                mapped = _model_columns(n)
                if table and {c for c, _, _ in mapped} & set(columns):
                    keys = {"id"} | {c for c, _, st in mapped if isinstance(st.value, ast.Call) and _unique(st.value)}
                    via = {a for a, fks, _, _ in _relations(n) if set(fks or [a + "_id"]) & set(columns)}
                    out[n.name] = (table.lower(), keys, via)
    return out


def _by_key(model, keys, via):
    # A lookup by a unique or key column, or a filter on the relationship that carries the scope.
    m, k = re.escape(model), "|".join(map(re.escape, sorted(keys)))
    rx = rf"\b{m}\.(?:{k})\)?\s*==|\b{m}\.(?:{k})\.in_\(|filter_by\([^)]*\b(?:{k})\s*="
    if via:
        v = "|".join(map(re.escape, sorted(via)))
        rx += rf"|\b{m}\.(?:{v})\s*==|\b{m}\.(?:{v})\.(?:has|is_|in_)\(|filter_by\([^)]*\b(?:{v})\s*="
    return re.compile(rx)


def _orm_queries(tree, models):
    # (qualname, line, table, by-key pattern, text) for each select/query/update/delete on a model; the text is its
    # function's.
    owner, scopes = _innermost(tree), dict(_scopes(tree))
    out = []
    for n in _walk(tree):
        if not (isinstance(n, ast.Call) and _call_name(n) in _ORM_QUERY):
            continue
        targets = {getattr(a.value if isinstance(a, ast.Attribute) else a, "id", None) for a in n.args}
        for m in sorted(targets & models.keys()):
            qual = owner.get(id(n), "<module>")
            body = scopes.get(qual)
            out.append((qual, n.lineno, models[m][0], _by_key(m, *models[m][1:]),
                        ast.unparse(body if body is not None else n)))
    return out


def _helper_named(rel, qual, helpers):
    return any(h == f"{rel}:{qual}" or h == qual for h in helpers)


def unscoped_query(trees, production=default_production, columns=(), tables=(), helpers=(), null_helper=None):
    """A query on a table several scopes share that does not filter on the scope; and a scope's NULL meaning written
    anywhere but the one helper named for it. `columns` name the scope columns; `tables` add scoped tables to those
    whose CREATE TABLE or SQLAlchemy model names a scope column; `helpers` are fragments that stand for the scope
    predicate. An ORM select, query, update or delete on a scoped model is read with its whole function."""
    if not columns:
        return []
    prod = _prod(trees, production)
    models = _scoped_models(prod, columns)
    scoped = {t.lower() for t in tables} | _declared_scoped(prod, columns) | {t for t, _, _ in models.values()}
    scope = _word(tuple(columns) + tuple(helpers))
    null = re.compile(r"(?i)(?<![\w.])(?:\w+\.)?(" + "|".join(map(re.escape, columns)) + r")\s+IS\s+(?:NOT\s+)?NULL\b")
    refs = re.compile(r"\b(?:FROM|JOIN|UPDATE|INTO)\s+(?i:(" + "|".join(map(re.escape, sorted(scoped))) + r"))\b") \
        if scoped else None
    out = []
    for rel, tree in prod.items():
        for qual, line, table, by_key, text in _orm_queries(tree, models):
            if not (scope.search(text) or by_key.search(text)):
                out.append(Hit(f"{rel}:{qual}:{table}", line, f"a query on {table}, which several scopes share, "
                               "with no scope predicate: it reads or writes every scope's rows"))
        for qual, line, text in _strings(tree):
            if null.search(text) and not (null_helper and _helper_named(rel, qual, [null_helper])):
                out.append(Hit(f"{rel}:{qual}:null-scope", line, "the scope's NULL meaning written outside the one "
                               "helper that owns it; another copy can give an unstamped row another meaning"))
            if refs is None or not _SQL_START.search(text) or _CREATE.search(text):
                continue
            if re.match(r"(?s)\s*INSERT\b(?!.*\bSELECT\b)", text):
                continue
            if scope.search(text) or _BY_ID.search(text):
                continue
            for table in sorted({m.lower() for m in refs.findall(text)}):
                out.append(Hit(f"{rel}:{qual}:{table}", line, f"a query on {table}, which several scopes share, with "
                               "no scope predicate: it reads or writes every scope's rows"))
    return out


_FROM_STORE = {"read_text", "read_bytes", "read", "readline", "readlines", "load", "loads", "safe_load",
               "fetchone", "fetchall", "fetchmany", "execute", "open"}
_IDENTITY_CALLS = {"getpgid", "create_time", "cmdline", "Process", "exe"}
_IDENTITY = re.compile(r"(?i)pgid|start_?time|started|create_time|cmdline|command|\bcomm\b|boot")


def _module_aliases(tree):
    return {(a.asname or a.name).split(".")[0] for n in _walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
            for a in n.names}


def _stored_names(fn, readers=frozenset(), modules=frozenset()):
    # Names whose value came from a file, a row or a parsed record, followed through assignments, loops and withs.
    # A repo function that reads counts only when called by name or through a module, never as any object's method.
    tainted = set()

    def source(call):
        name = _call_name(call)
        if name in _FROM_STORE:
            return True
        f = call.func
        return name in readers and (isinstance(f, ast.Name) or (
            isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in modules))

    def stored(node):
        return any((isinstance(m, ast.Call) and source(m))
                   or (isinstance(m, ast.Name) and m.id in tainted) for m in _walk(node))
    nodes = _own(fn)
    for _ in range(3):
        before = len(tainted)
        for n in nodes:
            if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value is not None and stored(n.value):
                targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                tainted |= {x.id for t in targets for x in _walk(t) if isinstance(x, ast.Name)}
            elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)) and stored(n.iter):
                tainted |= {x.id for x in _walk(n.target) if isinstance(x, ast.Name)}
            elif isinstance(n, ast.withitem) and n.optional_vars is not None and stored(n.context_expr):
                tainted |= {x.id for x in _walk(n.optional_vars) if isinstance(x, ast.Name)}
            elif isinstance(n, ast.NamedExpr) and stored(n.value):
                tainted.add(n.target.id)
        if len(tainted) == before:
            break
    return stored


def _checks_identity(fn, helpers=frozenset()):
    for n in _own(fn):
        if isinstance(n, ast.Call) and (_call_name(n) in _IDENTITY_CALLS or _call_name(n) in helpers):
            return True
        if isinstance(n, ast.Compare) and any(
                _IDENTITY.search(m.id if isinstance(m, ast.Name) else m.attr if isinstance(m, ast.Attribute)
                                 else _str(m) or "") for m in _walk(n)):
            return True
    return False


def _kill_zero(call):
    return (isinstance(call, ast.Call) and _call_name(call) == "kill" and len(call.args) == 2
            and isinstance(call.args[1], ast.Constant) and call.args[1].value == 0)


def _alive_helpers(prod):
    out = set()
    for tree in prod.values():
        for name, fn in _scopes(tree):
            params = {a.arg for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs}
            if not _checks_identity(fn) and any(
                    _kill_zero(n) and isinstance(n.args[0], ast.Name) and n.args[0].id in params for n in _own(fn)):
                out.add(name.rsplit(".", 1)[-1])
    return out


def stored_pid_liveness(trees, production=default_production, alive=()):
    """A pid read back from a file or row and checked only for liveness: a reused pid reads as the same process.
    `alive` names liveness helpers the scan cannot see; a helper that only does os.kill(pid, 0) is found."""
    prod = _prod(trees, production)
    helpers = _alive_helpers(prod) | set(alive)
    readers = {name.rsplit(".", 1)[-1] for tree in prod.values() for name, fn in _scopes(tree)
               if any(isinstance(n, ast.Return) and n.value is not None for n in _own(fn))
               and any(isinstance(n, ast.Call) and _call_name(n) in _FROM_STORE for n in _own(fn))} - helpers
    checkers = {name.rsplit(".", 1)[-1] for tree in prod.values() for name, fn in _scopes(tree) if _checks_identity(fn)}
    out = []
    for rel, tree in prod.items():
        modules = _module_aliases(tree)
        for name, fn in _bodies(tree):
            stored = None
            for n in _own(fn):
                if not isinstance(n, ast.Call):
                    continue
                if _kill_zero(n):
                    pid = n.args[0]
                elif _call_name(n) in helpers and n.args:
                    pid = n.args[0]
                else:
                    continue
                stored = stored or _stored_names(fn, readers, modules)
                if stored(pid) and not _checks_identity(fn, checkers):
                    out.append(Hit(f"{rel}:{name}", n.lineno, "a stored pid checked only for liveness; once it is "
                                   "reused, any process under that pid reads as the one that was recorded"))
                    break
    return out


_CACHE_DECOS = {"cache", "lru_cache", "cached_property"}
_SUBPROCESS = {"run", "check_output", "check_call", "call", "Popen", "getoutput", "getstatusoutput"}
_STAMP = re.compile(r"(?i)mtime|version|stamp|digest|sha\d*$|etag|ctime|size|generation|^rev$|_rev$")


def _cache_deco(fn):
    for d in fn.decorator_list:
        target = d.func if isinstance(d, ast.Call) else d
        name = target.id if isinstance(target, ast.Name) else target.attr if isinstance(target, ast.Attribute) else None
        if name in _CACHE_DECOS:
            return True
    return False


def _reads_source(fn, readers=()):
    for n in _own(fn):
        if not isinstance(n, ast.Call):
            continue
        name = _call_name(n)
        recv = ast.unparse(n.func.value) if isinstance(n.func, ast.Attribute) else ""
        if (name == "open" and isinstance(n.func, ast.Name)) or name in ("read_text", "read_bytes") \
                or name in ("getoutput", "check_output", "popen") or name in readers \
                or (name in _SUBPROCESS and recv == "subprocess"):
            return True
    return False


def _params(fn):
    a = fn.args
    return [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs + [v for v in (a.vararg, a.kwarg) if v]
            if x.arg not in ("self", "cls")]


def _memo_global(fn):
    # A function that keeps its answer in a module global: `global X`, an assignment to X, and a return of X.
    names = {g for n in _own(fn) if isinstance(n, ast.Global) for g in n.names}
    if not names:
        return False
    nodes = _own(fn)
    sets = {t.id for n in nodes if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
    rets = {n.value.id for n in nodes if isinstance(n, ast.Return) and isinstance(n.value, ast.Name)}
    return bool(names & sets & rets)


def _locks(fn):
    for n in _own(fn):
        if isinstance(n, ast.Call) and _call_name(n) in ("flock", "lockf", "FileLock", "SoftFileLock", "acquire"):
            return True
        if isinstance(n, ast.withitem) and re.search(r"(?i)lock", ast.unparse(n.context_expr)):
            return True
    return False


def _json_rmw(fn, canon=ast.unparse, movers=(_plain_os, lambda f: False)):
    # (read keys, write keys) for JSON files this function reads and writes, each key the path's source text.
    nodes = _own(fn)
    assigned = {}
    for n in nodes:
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            assigned.setdefault(n.targets[0].id, []).append(n.value)

    def key(e, depth=0):
        if isinstance(e, ast.Name) and len(assigned.get(e.id, ())) == 1 and depth < 4:
            return key(assigned[e.id][0], depth + 1)
        return canon(e)
    def opened(call):
        if not (isinstance(call, ast.Call) and _call_name(call) == "open"):
            return None
        if isinstance(call.func, ast.Attribute) and ast.unparse(call.func.value) not in ("io", "builtins"):
            return call.func.value
        return call.args[0] if call.args else None
    handles = {}
    for n in nodes:
        if isinstance(n, ast.withitem) and isinstance(n.optional_vars, ast.Name) and opened(n.context_expr):
            handles[n.optional_vars.id] = (key(opened(n.context_expr)), _mode(n.context_expr))

    def target(e, writing):
        if isinstance(e, ast.Name) and e.id in handles:
            k, mode = handles[e.id]
            return k if (any(c in mode for c in "wa+") == writing) else None
        if opened(e) is not None:
            return key(opened(e)) if (any(c in _mode(e) for c in "wa+") == writing) else None
        if isinstance(e, ast.Call) and _call_name(e) in ("read_text", "read_bytes", "read") and not writing:
            recv = e.func.value if isinstance(e.func, ast.Attribute) else None
            if recv is not None:
                return handles[recv.id][0] if isinstance(recv, ast.Name) and recv.id in handles else key(recv)
        return None

    def dumps(e):
        return any(isinstance(m, ast.Call) and _call_name(m) == "dumps" for m in _walk(e))
    reads, writes = set(), set()
    for n in nodes:
        if not isinstance(n, ast.Call):
            continue
        name = _call_name(n)
        if name in ("load", "loads") and n.args:
            k = target(n.args[0], False)
            if k:
                reads.add(k)
        elif name == "dump" and len(n.args) > 1:
            k = target(n.args[1], True)
            if k:
                writes.add(k)
        elif name in ("write_text", "write_bytes") and isinstance(n.func, ast.Attribute) and any(
                dumps(a) for a in n.args):
            writes.add(key(n.func.value))
        elif name == "write" and isinstance(n.func, ast.Attribute) and any(dumps(a) for a in n.args):
            k = target(n.func.value, True)
            if k:
                writes.add(k)
    for n in nodes:
        pair = _move_pair(n, *movers) if isinstance(n, ast.Call) else None
        if pair and key(pair[0]) in writes:
            writes.add(key(pair[1]))
    return reads, writes


def _persists(call, carries):
    name = _call_name(call)
    if name in ("execute", "executemany") and call.args:
        sql = _sql_text(call.args[0])
        return bool(sql and _LINK_SQL.search(sql)) and any(carries(a) for a in call.args[1:])
    if name in ("write_text", "write_bytes", "dump", "write"):
        return any(carries(a) for a in call.args)
    return False


class _Canon(ast.NodeTransformer):
    # Rewrites module-level and imported names to "<file>:<name>", so one path names one key across the tree.
    def __init__(self, rel, top, bound, by_name, local):
        self.rel, self.top, self.bound, self.by_name, self.inner, self.scoped = rel, top, bound, by_name, local, False

    def _home(self, mod, attr):
        return f"{','.join(sorted(self.by_name.get(mod, ()))) or mod}:{attr}"

    def visit_Attribute(self, node):
        mod = _module_of(_dotted_expr(node.value), self.bound, self.by_name)
        if mod is not None and _dotted_expr(node.value).partition(".")[0] not in self.inner:
            return ast.copy_location(ast.Name(self._home(mod, node.attr)), node)
        return self.generic_visit(node)

    def visit_Name(self, node):
        if node.id in self.inner:
            self.scoped = True
        elif node.id in self.top:
            return ast.copy_location(ast.Name(f"{self.rel}:{node.id}"), node)
        elif node.id in self.bound:
            mod, attr = self.bound[node.id]
            return ast.copy_location(ast.Name(mod if attr is None else self._home(mod, attr)), node)
        return node


def _top_names(tree):
    return ({n.id for n in _own(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
            | {d.name for d in tree.body if isinstance(d, _DEFS)})


def _local_names(fn):
    a = fn.args
    return ({x.arg for x in a.posonlyargs + a.args + a.kwonlyargs + [v for v in (a.vararg, a.kwarg) if v]}
            | {n.id for n in _own(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)})


def _canon(rel, top, bound, by_name, fn):
    # A path expression's tree-wide key; one that leans on a local name is keyed within its file only.
    local = _local_names(fn)

    def canon(e):
        t = _Canon(rel, top, bound, by_name, local)
        text = ast.unparse(t.visit(copy.deepcopy(e)))
        return f"{rel}::{text}" if t.scoped else text
    return canon


def uncached_key(trees, production=default_production, writers=()):
    """A kept copy that no change to its source reaches: a cache over files or subprocesses keyed without an mtime
    or version, a JSON cache written back with no lock, and a process-lifetime cache whose value is persisted."""
    prod = _prod(trees, production)
    by_name = _module_names(prod)
    out = []
    memo = set()
    rmw = []
    for rel, tree in prod.items():
        scopes = list(_scopes(tree))
        readers = {name.rsplit(".", 1)[-1] for name, fn in scopes if _reads_source(fn)}
        for name, fn in scopes:
            cached = _cache_deco(fn)
            stamped = any(_STAMP.search(p) for p in _params(fn))
            if (cached or _memo_global(fn)) and not stamped:
                memo.add(name.rsplit(".", 1)[-1])
            if cached and not stamped and _reads_source(fn, readers - {name.rsplit(".", 1)[-1]}):
                out.append(Hit(f"{rel}:{name}", fn.lineno, "a cache over a file or a subprocess keyed without an "
                               "mtime or version: the source changes and the cache keeps the old answer"))
        bound, top = _bound(rel, tree, by_name), _top_names(tree)
        movers = _movers(rel, bound, by_name, writers)
        rmw += [(rel, name, fn) + _json_rmw(fn, _canon(rel, top, bound, by_name, fn), movers) for name, fn in scopes]
    read_where = {}
    for *_, fn, reads, _ in rmw:
        for k in reads:
            read_where.setdefault(k, []).append(fn)
    for rel, name, fn, _, writes in rmw:
        shared = [k for k in writes if k in read_where]
        if shared and not _locks(fn) and not any(_locks(r) for k in shared for r in read_where[k]):
            out.append(Hit(f"{rel}:{name}", fn.lineno, "a JSON file read and written back with no lock: two "
                           "writers each drop the other's entries"))
    for rel, tree in prod.items():
        for name, fn in _bodies(tree):
            if name.rsplit(".", 1)[-1] in memo:
                continue
            nodes = _own(fn)
            tainted = set()

            def carries(e):
                return any((isinstance(m, ast.Call) and _call_name(m) in memo)
                           or (isinstance(m, ast.Name) and m.id in tainted) for m in _walk(e))
            for n in nodes:
                if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value is not None and carries(n.value):
                    targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                    tainted |= {x.id for t in targets for x in _walk(t) if isinstance(x, ast.Name)}
            hit = next((n for n in nodes if isinstance(n, ast.Call) and _persists(n, carries)), None)
            if hit is not None:
                out.append(Hit(f"{rel}:{name}", hit.lineno, "a value cached for the life of the process written to "
                               "durable storage: a long-lived process writes back what was true when it started"))
    return out


_LIKE = re.compile(r"(?<![\w.])(?:\w+\.)?(\w+)\s+(?:NOT\s+)?(?:LIKE|GLOB)\b")
_INSTR = re.compile(r"(?i)\binstr\s*\(\s*(?:\w+\.)?(\w+)")
_ARGS = r"[^()]*(?:\([^()]*\)[^()]*)*"
_SUBSTR = re.compile(r"(?i)(?:(?:=|!=|<>)\s*)?\b(?:substr|substring|left)\s*\(\s*(?:\w+\.)?(\w+)\s*,"
                     + _ARGS + r"\)(\s*(?:=|!=|<>))?")
_SQL_EQ = re.compile(r"(?<![\w.])(?:\w+\.)?(\w+)\s*(?:=|!=|<>)\s*(?:\?|'|:\w|\$\d|%s|%\()")
_SQL_SET = re.compile(r"(?is)\bSET\b.*?(?=\bWHERE\b|$)")
_REGEX = {"search", "match", "fullmatch", "findall", "finditer"}
_SPLITS = {"split", "rsplit", "partition", "rpartition"}
_TRIMS = {"strip", "lstrip", "rstrip", "lower", "upper", "casefold"}


def _field_of(e):
    # The name a value is kept under: x, obj.x, row["x"], row.get("x"), (x or ""), x.strip().
    while isinstance(e, ast.Call) and ((isinstance(e.func, ast.Attribute) and e.func.attr in _TRIMS) or (
            isinstance(e.func, ast.Name) and e.func.id == "str" and len(e.args) == 1)):
        e = e.func.value if isinstance(e.func, ast.Attribute) else e.args[0]
    if isinstance(e, ast.BoolOp) and isinstance(e.op, ast.Or):
        return _field_of(e.values[0])
    if isinstance(e, ast.Name):
        return e.id
    if isinstance(e, ast.Attribute):
        return e.attr
    if isinstance(e, ast.Subscript):
        return _str(e.slice)
    if isinstance(e, ast.Call) and _call_name(e) == "get" and isinstance(e.func, ast.Attribute) and e.args:
        return _str(e.args[0])
    return None


def _needle(e):
    if _str(e) is not None:
        return True
    if isinstance(e, ast.Tuple):
        return bool(e.elts) and all(_needle(x) for x in e.elts)
    return isinstance(e, (ast.Name, ast.Attribute)) and _upper(e.id if isinstance(e, ast.Name) else e.attr)


def _index(e):
    if isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.USub):
        e = e.operand
    return isinstance(e, ast.Constant) and type(e.value) is int


def _sentence(e):
    # A string literal or f-string of more than one word, an interpolation counting as one.
    if _str(e) is not None:
        return len(_str(e).split()) > 1
    if isinstance(e, ast.JoinedStr):
        return sum(len(v.value.split()) if isinstance(v, ast.Constant) else 1 for v in e.values) > 1
    return False


def _prose_subject(n):
    # The expression a call, comparison, split or prefix slice reads a decision out of, or None.
    if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Slice):
        s = n.slice
        return n.value if s.lower is None and s.upper is not None and s.step is None else None
    if (isinstance(n, ast.Subscript) and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Attribute)
            and n.value.func.attr in _SPLITS and _index(n.slice)):
        return n.value.func.value
    if isinstance(n, ast.Compare) and len(n.ops) == 1 and isinstance(n.ops[0], (ast.Eq, ast.NotEq)):
        left, right = n.left, n.comparators[0]
        return right if _sentence(left) else left if _sentence(right) else None
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
        name, recv = n.func.attr, n.func.value
        if name in ("startswith", "endswith") and n.args and _needle(n.args[0]):
            return recv
        if name in _REGEX and isinstance(recv, ast.Name) and recv.id == "re" and len(n.args) >= 2:
            return n.args[1]
        if name in _REGEX and isinstance(recv, (ast.Name, ast.Attribute)) and n.args and _upper(
                recv.id if isinstance(recv, ast.Name) else recv.attr):
            return n.args[0]
    if isinstance(n, ast.Compare) and len(n.ops) == 1 and isinstance(n.ops[0], (ast.In, ast.NotIn)):
        if (_str(n.left) or "") and len(_str(n.left)) > 1:
            return n.comparators[0]
    return None


def _kept_fields(tree, fields):
    # (scope, local name) -> the configured field one plain assignment copied into it.
    owner = _innermost(tree)
    out = {}
    for n in _walk(tree):
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            field = _field_of(n.value)
            if field in fields:
                out[owner.get(id(n), "<module>"), n.targets[0].id] = field
    return out


def prose_match(trees, production=default_production, fields=(), migrations=()):
    """A decision read back out of a sentence: SQL LIKE/GLOB/instr/substr/equality, startswith/endswith, `"x" in`,
    a regex, a split, a prefix slice or a sentence equality on a field the consumer names as stored prose (`fields`,
    such as note, detail, reason). Finds nothing until told.
    Paths under `migrations` are skipped: a migration lifting old prose into a column is the fix, not the defect."""
    fields = set(fields)
    out = []
    for rel, tree in _prod(trees, production).items():
        if rel.startswith(tuple(migrations)):
            continue
        found = {}
        for qual, line, text in _strings(tree):
            if not _SQL_START.search(text):
                continue
            reads = [*_LIKE.finditer(text), *_INSTR.finditer(text), *_SQL_EQ.finditer(_SQL_SET.sub(" ", text)),
                     *(m for m in _SUBSTR.finditer(text) if m.group(0).startswith(("=", "!", "<")) or m.group(2))]
            for m in reads:
                if m.group(1) in fields:
                    found.setdefault((qual, m.group(1)), (line, "SQL"))
        owner = _innermost(tree)
        kept = _kept_fields(tree, fields)
        for n in _walk(tree):
            subject = _prose_subject(n)
            field = _field_of(subject) if subject is not None else None
            if field not in fields and isinstance(subject, ast.Name):
                field = kept.get((owner.get(id(n), "<module>"), subject.id))
            if field in fields:
                found.setdefault((owner.get(id(n), "<module>"), field), (n.lineno, "Python"))
        for (qual, field), (line, how) in sorted(found.items()):
            out.append(Hit(f"{rel}:{qual}:{field}", line, f"{how} matches words inside {field}, a sentence the code "
                           "writes as prose: rewording the writer changes the decision"))
    return out


_EMPTY_CALLS = {"set", "dict", "list", "tuple", "frozenset"}
_STORE_READS = {"execute", "executemany", "executescript", "fetchone", "fetchall", "fetchmany", "read_text",
                "read_bytes", "read", "readline", "readlines", "load", "safe_load", "connect", "query"}
_NONE_SAID = re.compile(r"(?i)\b(?:no|none|nothing|empty)\b")
_FAILED_SAID = re.compile(r"(?i)could not|cannot|can't|\bfail|\berror|unreadable|unavailable|\bdown\b|\bunknown\b")


def _empty(e):
    if e is None:
        return True
    if isinstance(e, ast.Constant):
        return e.value is None or (e.value in (0, "", b"") and e.value is not False)
    if isinstance(e, (ast.List, ast.Set, ast.Tuple)):
        return not e.elts
    if isinstance(e, ast.Dict):
        return not e.keys
    return isinstance(e, ast.Call) and _call_name(e) in _EMPTY_CALLS and isinstance(e.func, ast.Name) and not e.args


_STORE_ERRORS = {"OperationalError", "DatabaseError", "ProgrammingError", "InterfaceError", "OSError", "IOError",
                 "FileNotFoundError", "PermissionError", "JSONDecodeError"}


def _store_error(handler):
    # The handler catches an error only a store, a file or a parse of one raises (sqlite3.Error, OSError, ...).
    names = [m for m in _walk(handler.type)] if handler.type is not None else []
    return any((isinstance(m, ast.Name) and m.id in _STORE_ERRORS) or (isinstance(m, ast.Attribute) and (
        m.attr in _STORE_ERRORS or (m.attr == "Error" and isinstance(m.value, ast.Name)
                                    and m.value.id in ("sqlite3", "psycopg", "psycopg2")))) for m in names)


def _reads_store(nodes):
    return any(isinstance(n, ast.Call) and (_call_name(n) in _STORE_READS or (
        isinstance(n.func, ast.Name) and n.func.id == "open")) for n in nodes)


def _handler_empties(fn):
    # (handler, names it sets empty) for each except guarding a store or file read that returns or keeps an empty.
    returned = {n.value.id for n in _own(fn) if isinstance(n, ast.Return) and isinstance(n.value, ast.Name)}
    out = []
    for t in _own(fn):
        if not isinstance(t, ast.Try):
            continue
        reads = _reads_store([m for s in t.body for m in _walk(s)])
        for h in t.handlers:
            if not (reads or _store_error(h)):
                continue
            inside = [m for s in h.body for m in _walk(s)]
            if any(isinstance(s, ast.Raise) for s in h.body):
                continue
            names = {x.id for m in inside if isinstance(m, ast.Assign) and _empty(m.value)
                     for x in m.targets if isinstance(x, ast.Name)}
            if any(isinstance(m, ast.Return) and _empty(m.value) for m in inside) or names & returned:
                out.append((h, names))
            elif names:
                out.append((None, names))
    return out


def _says_none(node):
    texts = [_concat(m, "") for m in _walk(node) if isinstance(m, (ast.Constant, ast.JoinedStr))]
    return any(t and _NONE_SAID.search(t) and not _FAILED_SAID.search(t) for t in texts)


def _empty_test(test, names):
    # `not x`, `x is None`, `x == []`, `len(x) == 0`, `not len(x)` on one of `names`.
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = test.operand
        if isinstance(inner, ast.Call) and _call_name(inner) == "len" and inner.args:
            inner = inner.args[0]
        return isinstance(inner, ast.Name) and inner.id in names
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        left = test.left
        if isinstance(left, ast.Call) and _call_name(left) == "len" and left.args:
            left = left.args[0]
        return isinstance(left, ast.Name) and left.id in names and _empty(test.comparators[0]) \
            and isinstance(test.ops[0], (ast.Is, ast.Eq))
    return False


def empty_on_failure(trees, production=default_production, choosers=()):
    """Nothing and failed returning the same value: an except around a store or file read that returns an empty
    literal; a "none found" message shown for a value an except path made empty; and a store chosen by `choosers`
    (calls such as backend or db_path) in functions copied across more than one module."""
    prod = _prod(trees, production)
    out = []
    emptying = set()
    for rel, tree in prod.items():
        for name, fn in _scopes(tree):
            for h, _ in _handler_empties(fn):
                if h is not None:
                    emptying.add(name.rsplit(".", 1)[-1])
                    out.append(Hit(f"{rel}:{name}:except", h.lineno, "a failed read returns the same empty value as "
                                   "a read that found nothing; the caller cannot tell them apart"))
                    break
    for rel, tree in prod.items():
        modules = _module_aliases(tree)
        for name, fn in _scopes(tree):
            names = {x for _, got in _handler_empties(fn) for x in got}
            for n in _own(fn):
                if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call) and _call_name(n.value) in emptying:
                    f = n.value.func
                    if isinstance(f, ast.Name) or (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
                                                   and f.value.id in modules):
                        names |= {x.id for x in n.targets if isinstance(x, ast.Name)}
            hit = next((n for n in _own(fn) if isinstance(n, (ast.If, ast.IfExp)) and _empty_test(n.test, names)
                        and any(_says_none(b) for b in (n.body if isinstance(n.body, list) else [n.body]))), None)
            if hit is not None:
                out.append(Hit(f"{rel}:{name}:none-message", hit.lineno, "a \"none found\" message shown for a value "
                               "an except path also leaves empty: a failed read is reported as nothing there"))
    if choosers:
        homes = {rel for rel, tree in prod.items() for s in tree.body
                 if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name in choosers}
        copies = []
        for rel, tree in prod.items():
            if rel in homes:
                continue
            for name, fn in _scopes(tree):
                call = next((n for n in _own(fn) if isinstance(n, ast.Call) and _call_name(n) in choosers), None)
                if call is not None:
                    copies.append((rel, name, call.lineno))
        if len({rel for rel, _, _ in copies}) > 1:
            out += [Hit(f"{rel}:{name}:chooser", line, "a store chosen here as well as elsewhere: each copy can "
                        "settle on a different store, and the wrong one reads as empty") for rel, name, line in copies]
    return out


_DDL_SKIP = {"PRIMARY", "UNIQUE", "FOREIGN", "CHECK", "CONSTRAINT"}
_ALTER_ADD = re.compile(r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(\w+)\s+ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(\w+)")
_ALTER_DROP = re.compile(r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(\w+)\s+DROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?(\w+)")
_DROP_TABLE = re.compile(r"\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?(\w+)")
_SQL_KIND = re.compile(r"\b(INSERT|REPLACE|UPDATE|DELETE|SELECT)\b")
_SQL_TARGET = re.compile(r"\b(?:FROM|INTO|UPDATE|JOIN)\b")
_IDENT = re.compile(r"[A-Za-z_]\w*")


def _ddl_columns(body):
    # (column, is_key) for each top-level item of a CREATE TABLE body, constraints left out.
    body = re.sub(r"--[^\n]*", "", body)
    items, depth, cur = [], 0, ""
    for ch in body:
        depth += (ch == "(") - (ch == ")")
        if ch == "," and depth == 0:
            items.append(cur)
            cur = ""
        else:
            cur += ch
    items.append(cur)
    out = []
    for item in items:
        m = re.match(r"\s*[\"`\[]?(\w+)", item)
        if m and m.group(1).upper() not in _DDL_SKIP and "{}" not in m.group(1):
            out.append((m.group(1), "PRIMARY KEY" in item.upper()))
    return out


_ORM_COLUMN = {"Column", "mapped_column"}


def _is_key(call):
    return any(k.arg == "primary_key" and isinstance(k.value, ast.Constant) and k.value.value is True
               for k in call.keywords)


def _named_columns(args):
    # (column, is_key, call) for each Column("name", ...) among a call's arguments.
    return [(_str(a.args[0]), _is_key(a), a) for a in args if isinstance(a, ast.Call) and _call_name(a) in _ORM_COLUMN
            and a.args and _str(a.args[0])]


def _fills(call):
    # A column default the database or the ORM computes: its writer when no code names the column.
    return any(k.arg in ("default", "server_default", "onupdate") and not isinstance(k.value, ast.Constant)
               for k in call.keywords)


def _relations(cls):
    # (attribute, foreign key names, target class, back_populates) for each relationship() of a model class.
    out = []
    for st in cls.body:
        if not (isinstance(st, (ast.Assign, ast.AnnAssign)) and isinstance(st.value, ast.Call)
                and _call_name(st.value) == "relationship"):
            continue
        target = st.targets[0] if isinstance(st, ast.Assign) else st.target
        kw = {k.arg: k.value for k in st.value.keywords}
        fks = [getattr(e, "id", None) or getattr(e, "attr", None) or _str(e)
               for e in getattr(kw.get("foreign_keys"), "elts", [])]
        hint = st.value.args[0] if st.value.args else getattr(st, "annotation", None)
        names = [getattr(n, "id", None) or _str(n) for n in _walk(hint)] if hint is not None else []
        cls_name = next((n for n in reversed(names) if n and n[:1].isupper() and n not in ("Mapped", "Optional")), None)
        if isinstance(target, ast.Name):
            out.append((target.id, [f for f in fks if f], cls_name, _str(kw.get("back_populates"))))
    return out


def _model_columns(cls):
    # (column, is_key, statement) for each mapped attribute of a declarative model class.
    out = []
    for st in cls.body:
        target = st.targets[0] if isinstance(st, ast.Assign) and len(st.targets) == 1 else getattr(st, "target", None)
        if not isinstance(target, ast.Name) or target.id.startswith("__"):
            continue
        value = st.value
        if isinstance(value, ast.Call) and _call_name(value) in _ORM_COLUMN:
            out.append((target.id, _is_key(value), st))
        elif value is None and isinstance(st, ast.AnnAssign) and isinstance(st.annotation, ast.Subscript) \
                and getattr(st.annotation.value, "id", getattr(st.annotation.value, "attr", None)) == "Mapped":
            out.append((target.id, False, st))
    return out


def _orm(tree):
    """(events, models, declared) from SQLAlchemy models, Table(...) and Alembic op calls: events are (line, kind,
    table, column, is_key) with kind add, drop or drop_table; models maps a model class to its table."""
    events, models, declared = [], {}, set()
    for n in _walk(tree):
        if isinstance(n, ast.ClassDef):
            table = next((_str(st.value) for st in n.body if isinstance(st, ast.Assign) and len(st.targets) == 1
                          and getattr(st.targets[0], "id", None) == "__tablename__"), None)
            if table:
                models[n.name] = table
                for col, key, st in _model_columns(n):
                    filled = isinstance(st.value, ast.Call) and _fills(st.value)
                    events.append((st.lineno, "fill" if filled else "add", table, col, key))
                    declared |= {id(m) for m in _walk(st)}
                for attr, fks, target, back in _relations(n):
                    events.append((n.lineno, "relation", table, attr, (n.name, fks, target, back)))
        elif isinstance(n, ast.Call) and n.args and _str(n.args[0]):
            name, table = _call_name(n), _str(n.args[0])
            if name in ("Table", "create_table", "add_column"):
                cols = _named_columns(n.args[1:])
                events += [(n.lineno, "fill" if _fills(c) else "add", table, col, k) for col, k, c in cols]
                if cols or name != "Table":
                    declared |= {id(m) for m in _walk(n)}
            elif name == "drop_column" and len(n.args) > 1 and _str(n.args[1]):
                events.append((n.lineno, "drop", table, _str(n.args[1]), False))
            elif name == "drop_table":
                events.append((n.lineno, "drop_table", table, None, False))
    return events, models, declared


def _schema(trees, migrations):
    """({(table, column): (rel, line, is_key)}, ORM tables, {model: table}, {rel: declaration node ids}, filled
    columns, {relationship attribute: {model: columns it sets}}) from CREATE TABLE and ALTER TABLE text, SQLAlchemy
    models and Alembic op calls in the migration paths, in path and line order."""
    cols, orm_tables, models, declared, filled, rels = {}, set(), {}, {}, set(), []
    for rel in sorted(r for r in trees if r.startswith(tuple(migrations))):
        events = []
        for _, line, text in _strings(trees[rel], "{}"):
            for m in _CREATE.finditer(text):
                start = text.find("(", m.end())
                if start < 0 or text[m.end():start].strip():
                    continue
                depth, end = 0, start
                for end in range(start, len(text)):
                    depth += (text[end] == "(") - (text[end] == ")")
                    if depth == 0:
                        break
                events += [(line, "add", m.group(1), col, key) for col, key in _ddl_columns(text[start + 1:end])]
            events += [(line, "add", t, c, False) for t, c in _ALTER_ADD.findall(text)]
            events += [(line, "drop", t, c, False) for t, c in _ALTER_DROP.findall(text)]
            events += [(line, "drop_table", t, None, False) for t in _DROP_TABLE.findall(text)]
        orm, mine, declared[rel] = _orm(trees[rel])
        models.update(mine)
        orm_tables |= {t for _, kind, t, _, _ in orm if kind in ("add", "fill")}
        for line, kind, t, c, key in sorted(events + orm, key=lambda e: e[0]):
            if kind == "relation":
                rels.append((t, c, *key))
            elif kind in ("add", "fill"):
                cols.setdefault((t, c), (rel, line, key))
                if kind == "fill":
                    filled.add((t, c))
            elif kind == "drop":
                cols.pop((t, c), None)
            else:
                cols = {k: v for k, v in cols.items() if k[0] != t}
    relations = {}
    for t, attr, cls, fks, target, back in rels:
        sets = {(t, f) for f in fks} or {(t, attr + "_id")}
        if not sets & cols.keys() and target in models and back:
            sets = {(models[target], back + "_id")}
        relations.setdefault(attr, {}).setdefault(cls, set()).update(sets & cols.keys())
    return cols, orm_tables, models, declared, filled, relations


def _orm_uses(tree, skip, orm_cols, models, relations, written, read):
    """Write and read ORM-declared columns: a keyword (a read only in filter_by), an attribute store or load, a
    relationship read, set or appended to. Returns the tables a model call fills from **kwargs."""
    dynamic = set()
    for n in _walk(tree):
        if id(n) in skip:
            continue
        if isinstance(n, ast.Attribute) and n.attr in relations:
            (written if isinstance(n.ctx, ast.Store) else read).update(c for v in relations[n.attr].values() for c in v)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("append", "extend", "add") \
                and isinstance(n.func.value, ast.Attribute) and n.func.value.attr in relations:
            written.update(c for sets in relations[n.func.value.attr].values() for c in sets)
        ref = _str(n).split(".") if _str(n) and re.fullmatch(r"\w+\.\w+", _str(n)) else None
        if ref and ref[0] in models and ref[1] in orm_cols:
            read.update((t, ref[1]) for t in {models[ref[0]]} & orm_cols[ref[1]])
        if isinstance(n, ast.Attribute) and n.attr in orm_cols:
            owner = getattr(n.value, "id", None)
            hit = {models[owner]} & orm_cols[n.attr] if owner in models else orm_cols[n.attr]
            (written if isinstance(n.ctx, ast.Store) else read).update((t, n.attr) for t in hit)
        elif isinstance(n, ast.Call):
            name = _call_name(n)
            if name in models and any(k.arg is None for k in n.keywords):
                dynamic.add(models[name])
            for k in n.keywords:
                if name in models and k.arg in relations:
                    written.update(relations[k.arg].get(name, set()))
                if k.arg not in orm_cols:
                    continue
                if name in models:
                    written.update((t, k.arg) for t in {models[name]} & orm_cols[k.arg])
                elif name == "filter_by":
                    read.update((t, k.arg) for t in orm_cols[k.arg])
                else:
                    written.update((t, k.arg) for t in orm_cols[k.arg])
    return dynamic


def unpaired_column(trees, production=default_production, migrations=(), schema=()):
    """A stored column with no live writer or no live reader. The schema is the CREATE TABLE and ALTER TABLE ... ADD
    text, SQLAlchemy models and Alembic op calls in the `schema` paths (by default the `migrations` paths). A migration
    is never a write or read site; in a `schema` file only the declarations are skipped. A key read from a row anywhere
    counts as a read of a table some module selects with *. Finds nothing until told."""
    if not migrations and not schema:
        return []
    cols, orm_tables, models, declared, filled, relations = _schema(trees, tuple(schema) or tuple(migrations))
    tables = {}
    for t, c in cols:
        tables.setdefault(t, set()).add(c)
    orm_cols = {}
    for t in orm_tables & tables.keys():
        for c in tables[t]:
            orm_cols.setdefault(c, set()).add(t)
    written, read = set(filled), set()
    dynamic, starred, named, keyed = {}, {}, {}, {}
    for rel, tree in _prod(trees, production).items():
        if rel.startswith(tuple(migrations)) and not (schema and rel.startswith(tuple(schema))):
            continue
        skip = declared.get(rel, set())
        names, keys = named.setdefault(rel, set()), keyed.setdefault(rel, set())
        for t in _orm_uses(tree, skip, orm_cols, models, relations, written, read):
            dynamic.setdefault(t, set()).add(rel)
        for n in _walk(tree):
            if id(n) in skip:
                continue
            if isinstance(n, ast.Subscript) and _str(n.slice):
                keys.add(_str(n.slice))
            elif isinstance(n, ast.Call) and _call_name(n) == "get" and n.args and _str(n.args[0]):
                keys.add(_str(n.args[0]))
            elif isinstance(n, ast.keyword) and n.arg:
                names.add(n.arg)
            if _str(n) is not None and _IDENT.fullmatch(_str(n)):
                names.add(_str(n))
                if _str(n) in tables:
                    dynamic.setdefault(_str(n), set()).add(rel)
                    starred.setdefault(_str(n), set()).add(rel)
        for _, _, text in _strings(tree, "{}"):
            kind = _SQL_KIND.search(text)
            if not kind or not _SQL_TARGET.search(text) or _CREATE.search(text) or _ALTER_ADD.search(text):
                continue
            words = set(_IDENT.findall(text))
            for t in tables.keys() & words:
                mine = tables[t]
                if kind.group(1) in ("INSERT", "REPLACE"):
                    m = re.search(rf"\bINTO\s+{t}\s*\(([^)]*)\)", text)
                    if m is None or "{}" in m.group(1):
                        dynamic.setdefault(t, set()).add(rel)
                    if m is not None:
                        written.update((t, c) for c in mine & set(_IDENT.findall(m.group(1))))
                    tail = text[m.end():] if m else text
                    upsert = tail.split("DO UPDATE SET", 1)
                    if len(upsert) == 2:
                        written.update((t, c) for c in mine if re.search(rf"\b{c}\s*=(?!=)", upsert[1]))
                    if "SELECT" in upsert[0]:
                        read.update((t, c) for c in mine & set(_IDENT.findall(upsert[0])))
                elif kind.group(1) == "UPDATE" and re.search(rf"\bUPDATE\s+{t}\b", text):
                    sets, _, where = text.partition("SET")[2].partition("WHERE")
                    if "{}" in sets:
                        dynamic.setdefault(t, set()).add(rel)
                    hit = {c for c in mine if re.search(rf"(?<![\w.]){c}\s*=(?!=)", sets)}
                    written.update((t, c) for c in hit)
                    read.update((t, c) for c in mine & set(_IDENT.findall(where)))
                else:
                    if re.search(r"\bSELECT\s+(?:DISTINCT\s+)?\*|\w\.\*", text):
                        starred.setdefault(t, set()).add(rel)
                    read.update((t, c) for c in mine & words)
    out = []
    for (t, c), (rel, line, key) in sorted(cols.items()):
        if (t, c) not in written and not key and not any(c in named[r] for r in dynamic.get(t, ())):
            out.append(Hit(f"{rel}:{t}.{c}:no-writer", line, f"{t}.{c} is read or kept with nothing that writes it: "
                           "every reader sees the default, which looks like a real answer"))
        if (t, c) not in read and not key and not (starred.get(t) and any(c in k for k in keyed.values())):
            out.append(Hit(f"{rel}:{t}.{c}:no-reader", line, f"{t}.{c} is stored and nothing reads it: a control or "
                           "a record that nobody consults"))
    return out



def _names_in(node):
    # Every identifier, attribute, argument, keyword, imported name and whole string under `node`.
    out = set()
    for n in _walk(node):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, ast.Attribute):
            out.add(n.attr)
        elif isinstance(n, (ast.arg, ast.keyword)) and n.arg:
            out.add(n.arg)
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.add(n.module)
        elif _str(n) is not None:
            out.add(_str(n))
    return out


def _named(func, names):
    # The consumer name a callee or bound default matches: a bare name by its last part, a dotted one by its tail.
    if not isinstance(func, (ast.Name, ast.Attribute)):
        return None
    text = ast.unparse(func)
    last = text.rsplit(".", 1)[-1]
    return next((n for n in names if (n == last if "." not in n else text == n or text.endswith("." + n))), None)


def _mentions(node, names):
    return any((isinstance(n, ast.Name) and n.id in names) or (isinstance(n, ast.Attribute) and n.attr in names)
               for n in _walk(node))


def _module_defs(tree):
    defs = {}
    for _, fn in _scopes(tree):
        defs.setdefault(fn.name, fn)
    return defs


def _closure(defs, start):
    # `start` and every function of its module it reaches by a bare-name call, transitively.
    seen, todo = {}, [start]
    while todo:
        node = todo.pop()
        if id(node) in seen:
            continue
        seen[id(node)] = node
        todo.extend(defs[n.func.id] for n in _walk(node)
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in defs)
    return list(seen.values())


def _main_block(tree):
    return next((s for s in tree.body if isinstance(s, ast.If) and "__name__" in ast.unparse(s.test)
                 and "__main__" in ast.unparse(s.test)), None)


def _entry_points(tree, rel, names):
    # (qualname, node) for each function `names` lists bare or as "path:qualname", and "__main__" for the main block.
    for qual, fn in _scopes(tree):
        if qual in names or fn.name in names or f"{rel}:{qual}" in names:
            yield qual, fn
    main = _main_block(tree) if "__main__" in names or f"{rel}:__main__" in names else None
    if main is not None:
        yield "__main__", main


_ORDERING = {ast.Lt: "<", ast.LtE: "<", ast.Gt: ">", ast.GtE: ">"}
_FLIP = {"<": ">", ">": "<"}


def _version_aliases(fn, versions):
    # Local names assigned from a version constant or reader, so `have = stored(conn)` carries the version too.
    # A tuple assignment pairs element by element: `have, want = stored(c), 0` carries it to `have` only.
    names = set(versions)
    for _ in range(2):
        for n in _walk(fn):
            if not isinstance(n, ast.Assign):
                continue
            for t in n.targets:
                pairs = zip(t.elts, n.value.elts) if isinstance(t, ast.Tuple) and isinstance(n.value, ast.Tuple) \
                    and len(t.elts) == len(n.value.elts) else [(t, n.value)]
                names |= {x.id for x, v in pairs if isinstance(x, ast.Name) and _mentions(v, names)}
    return names


_SAYS_ONLY = {"print", "write", "debug", "info", "warning", "warn", "error", "exception", "log", "close"}


def _drops(node, names, skips):
    # `if v != VERSION:` whose body only says so and leaves: a return of nothing, of a skip helper's answer, or
    # continue; no raise and no call but logging, closing and the skip helpers.
    if not isinstance(node, ast.If):
        return False
    cmps = [c for c in _walk(node.test) if isinstance(c, ast.Compare) and len(c.ops) == 1
            and isinstance(c.ops[0], ast.NotEq) and _mentions(c, names)]
    inside = [m for s in node.body for m in _walk(s)]
    return bool(cmps) and not any(isinstance(m, ast.Raise) for m in inside) and all(
        _call_name(m) in _SAYS_ONLY | skips for m in inside if isinstance(m, ast.Call)) and any(
        (isinstance(m, ast.Return) and (_empty(m.value) or (isinstance(m.value, ast.Call)
                                                           and _call_name(m.value) in skips)))
        or isinstance(m, ast.Continue) for m in inside)


def one_sided_schema_check(trees, production=default_production, versions=(), phases=(), markers=(), skips=()):
    """A deploy that runs two releases at once: an ordering comparison against a version the consumer names
    (`versions`, such as SCHEMA_VERSION or stored_schema) that refuses one direction of skew and lets the other
    through; a `!=` against one that drops the work quietly (`skips` names helpers that log and return nothing); and
    a check entry point (`phases`) that runs before and after a switch with no phase marker (`markers`, such as
    SMOKE_PHASE) anywhere it reaches. Finds nothing until told."""
    versions, markers, skips = set(versions), set(markers), set(skips)
    out = []
    for rel, tree in _prod(trees, production).items():
        if versions:
            for qual, fn in _scopes(tree):
                names = _version_aliases(fn, versions)
                sides = {}
                for n in _own(fn):
                    if not (isinstance(n, ast.Compare) and len(n.ops) == 1 and _mentions(n, names)):
                        continue
                    left, right = ast.unparse(n.left), ast.unparse(n.comparators[0])
                    op = _ORDERING.get(type(n.ops[0]), "=" if isinstance(n.ops[0], (ast.Eq, ast.NotEq)) else None)
                    if op is not None:
                        key = tuple(sorted((left, right)))
                        sides.setdefault(key, [n.lineno, set()])[1].add(op if (left, right) == key else _FLIP.get(op, op))
                for (a, b), (line, ops) in sorted(sides.items()):
                    if ops in ({"<"}, {">"}):
                        out.append(Hit(f"{rel}:{qual}:one-sided", line, f"{a} against {b} refuses one direction "
                                       "of skew only: the other release's code passes the check"))
                        break
                dropped = next((n for n in _own(fn) if _drops(n, names, skips)), None)
                if dropped is not None:
                    out.append(Hit(f"{rel}:{qual}:drops", dropped.lineno, "a version mismatch returns nothing: the "
                                   "other release's work is dropped, not refused or kept for later"))
        if phases:
            defs = _module_defs(tree)
            for qual, node in _entry_points(tree, rel, set(phases)):
                if not any(markers & _names_in(f) for f in _closure(defs, node)):
                    out.append(Hit(f"{rel}:{qual}:both-phases", node.lineno, "this check runs before and after "
                                   "the switch and nothing it reaches asks which: new code judges old services"))
    return out


_SPAWN_ATTRS = {"run", "Popen", "check_output", "check_call", "call", "create_subprocess_exec", "execv", "execvp",
                "execvpe", "system", "spawnv", "spawnvp"}
_SPAWN_MODULES = {"subprocess", "os", "asyncio"}
_SPAWN_NAMES = {"Popen", "check_output", "check_call"}
EFFECT_BINARIES = ("osascript", "terminal-notifier", "notify-send", "say", "afplay", "launchctl", "systemctl", "ssh",
                   "scp", "rsync", "gh", "curl", "wget", "kill", "pkill", "killall", "docker", "brew")


def _argv0(arg, local, consts):
    # The program a spawn runs: the first word of a list, tuple or command string, through local or module names.
    for _ in range(3):
        if not isinstance(arg, ast.Name):
            break
        arg = local.get(arg.id, consts.get(arg.id))
    if isinstance(arg, (ast.List, ast.Tuple)) and arg.elts:
        arg = arg.elts[0]
        if isinstance(arg, ast.Name):
            arg = local.get(arg.id, consts.get(arg.id))
    text = _str(arg) if arg is not None else None
    return Path(text.split()[0]).name if text and text.split() else None


def _is_spawn(n, spawners):
    if not (isinstance(n, ast.Call) and n.args):
        return False
    f = n.func
    return (isinstance(f, ast.Attribute) and f.attr in _SPAWN_ATTRS and isinstance(f.value, ast.Name)
            and f.value.id in _SPAWN_MODULES) or (isinstance(f, ast.Name) and f.id in _SPAWN_NAMES) \
        or bool(_named(f, spawners))


def _effect_defaults(tree, effects):
    # (qualname, effect, line) for each parameter whose default is an effect function: bound when the module loads.
    for qual, fn in _scopes(tree):
        for d in fn.args.defaults + [k for k in fn.args.kw_defaults if k is not None]:
            name = _named(d, effects)
            if name:
                yield qual, name, d.lineno


def effect_reachable(trees, production=default_production, effects=(), live=(), guarded=(), binaries=EFFECT_BINARIES,
                     spawners=()):
    """An effect reachable from a run that is not the live deploy: a call to an effect the consumer names (`effects`,
    such as alert, post, push, restart) where neither the caller nor the effect's own definition consults a live-run
    predicate (`live`); an effect bound as a default argument, out of reach of any stub; and a spawn of an effect
    binary (`binaries`) that the test guard's list (`guarded`) lacks. With no `live` the first check finds nothing."""
    prod = _prod(trees, production)
    effects, live, guarded, binaries = tuple(effects), set(live), set(guarded), set(binaries)
    owners = {}  # an effect's bare name -> the modules a dotted effect names, or None when any module may define it
    for e in effects:
        mod, _, bare = e.rpartition(".")
        if owners.get(bare, ()) is not None:
            owners[bare] = None if not mod else {*owners.get(bare, ()), mod.rsplit(".", 1)[-1]}
    gated = {}
    for rel, tree in prod.items():
        for _, fn in _scopes(tree):
            if fn.name in owners and (owners[fn.name] is None or Path(rel).stem in owners[fn.name]):
                gated[fn.name] = gated.get(fn.name, True) and bool(live & _names_in(fn))
    out = []
    for rel, tree in prod.items():
        scopes = dict(_scopes(tree))
        owner = _innermost(tree)
        consts = {name: v for name, v, _ in _assign_targets(tree)}
        locals_ = {qual: {t.id: s.value for s in _own(fn) if isinstance(s, ast.Assign) for t in s.targets
                          if isinstance(t, ast.Name)} for qual, fn in scopes.items()}
        found = {}
        for n in _walk(tree):
            qual = owner.get(id(n), "<module>")
            name = _named(n.func, effects) if isinstance(n, ast.Call) else None
            if name and live:
                fn = scopes.get(qual)
                if not (gated.get(name.rsplit(".", 1)[-1]) or (fn is not None and live & _names_in(fn))):
                    found.setdefault(f"{rel}:{qual}:{name}", Hit(f"{rel}:{qual}:{name}", n.lineno, f"{name} runs "
                                     "with nothing asking whether this is the live deploy: a test, scratch home or "
                                     "branch reaches the real effect"))
            if _is_spawn(n, spawners):
                prog = _argv0(n.args[0], locals_.get(qual, {}), consts)
                if prog in binaries and prog not in guarded:
                    found.setdefault(f"{rel}:{qual}:binary:{prog}", Hit(f"{rel}:{qual}:binary:{prog}", n.lineno,
                                     f"spawns {prog}, which the test guard does not refuse: a test that takes this "
                                     "path runs the real program"))
        for qual, name, line in _effect_defaults(tree, effects):
            found.setdefault(f"{rel}:{qual}:default:{name}", Hit(f"{rel}:{qual}:default:{name}", line,
                             f"{name} is bound as a default when the module loads: a stub installed later never "
                             "reaches this call path"))
        out.extend(found.values())
    return out


_ENV_SETTERS = {"setenv", "putenv", "setdefault"}


def _key_is(node, key):
    return _str(node) == key or (isinstance(node, ast.Name) and node.id == key) or (
        isinstance(node, ast.Attribute) and node.attr == key)


def _sets_var(fn, key, consts):
    # The line where `fn` sets environment variable `key`: environ[key] =, setenv/putenv/setdefault(key, ...),
    # environ.update({key: ...}) or key=..., or a dict naming key (literal, or a module constant) fed through a
    # variable environ[k] = v.
    dynamic = False
    for n in _own(fn):
        if isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Store) and _is_environ(n.value):
            if _key_is(n.slice, key):
                return n.lineno
            dynamic = dynamic or _str(n.slice) is None
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            if n.func.attr in _ENV_SETTERS and n.args:
                if _key_is(n.args[0], key):
                    return n.lineno
                dynamic = dynamic or _str(n.args[0]) is None
            elif n.func.attr == "update" and _is_environ(n.func.value):
                if any(k.arg == key for k in n.keywords) or any(
                        isinstance(a, ast.Dict) and any(k is not None and _key_is(k, key) for k in a.keys)
                        for a in n.args):
                    return n.lineno
                dynamic = True
    if dynamic:
        for n in _own(fn):
            d = consts.get(n.id) if isinstance(n, ast.Name) else n
            if isinstance(d, ast.Dict) and any(k is not None and _key_is(k, key) for k in d.keys):
                return n.lineno
    return None


def _import_reads(tree, reads):
    # (name, line) for each environment, home or consumer-named read a module performs while it is imported.
    main = _main_block(tree)
    stmts = []
    for s in tree.body:
        if isinstance(s, ast.ClassDef):
            stmts.extend(b for b in s.body if not isinstance(b, _DEFS))
        elif not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Import, ast.ImportFrom)) and s is not main:
            stmts.append(s)
    for s in stmts:
        for n in [s, *_own(s)]:
            env = _env_name(n)
            if env:
                yield env, n.lineno
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "home" and \
                    isinstance(n.func.value, ast.Name) and n.func.value.id == "Path":
                yield "home()", n.lineno
            elif isinstance(n, ast.Call) and _named(n.func, reads):
                yield _named(n.func, reads), n.lineno


def unchecked_order(trees, production=default_production, effects=(), reads=(), entries=(), guard=(), needs=(),
                    pairs=None):
    """An order the code needs but does not check: an effect (`effects`) bound as a default argument before any stub
    can replace it; an environment, home or consumer-named read (`reads`) performed at import; an entry point
    (`entries`, function names or "__main__") whose reach never calls the guard (`guard`, such as env.guard) in a
    module that names any of `needs`; and a function that sets a home variable without the backend it pairs with
    (`pairs`, {home: (backend, ...)})."""
    effects, reads, guard, needs, pairs = tuple(effects), tuple(reads), tuple(guard), set(needs), dict(pairs or {})
    out = []
    for rel, tree in _prod(trees, production).items():
        found = {}
        for qual, name, line in _effect_defaults(tree, effects):
            found.setdefault(f"{rel}:{qual}:default:{name}", Hit(f"{rel}:{qual}:default:{name}", line,
                             f"{name} is bound when the module loads, before any stub or setup runs"))
        for name, line in _import_reads(tree, reads):
            found.setdefault(f"{rel}:<module>:import:{name}", Hit(f"{rel}:<module>:import:{name}", line,
                             f"{name} is read at import: whatever sets it later (an env script, a fixture, a home "
                             "switch) comes too late"))
        if entries and guard and (not needs or needs & _names_in(tree)):
            defs = _module_defs(tree)
            for qual, node in _entry_points(tree, rel, set(entries)):
                if not any(isinstance(n, ast.Call) and _named(n.func, guard) for f in _closure(defs, node)
                           for n in _walk(f)):
                    found.setdefault(f"{rel}:{qual}:no-guard", Hit(f"{rel}:{qual}:no-guard", node.lineno,
                                     "this entry point never calls the guard that sets up what it reads: run any "
                                     "way but the usual launcher, it reads the wrong place"))
        consts = {name: v for name, v, _ in _assign_targets(tree)}
        for qual, fn in _scopes(tree):
            for home, backends in pairs.items():
                line = _sets_var(fn, home, consts)
                if line and not (set(backends) & _names_in(fn)):
                    found.setdefault(f"{rel}:{qual}:{home}:no-backend", Hit(f"{rel}:{qual}:{home}:no-backend", line,
                                     f"sets {home} and not {', '.join(backends)}: the backend chosen for the old "
                                     "home follows the run into the new one"))
        out.extend(found.values())
    return out


DETECTORS = {
    "one_sided_schema_check": one_sided_schema_check,
    "effect_reachable": effect_reachable,
    "unchecked_order": unchecked_order,
    "prose_match": prose_match,
    "empty_on_failure": empty_on_failure,
    "unpaired_column": unpaired_column,
    "unscoped_query": unscoped_query,
    "stored_pid_liveness": stored_pid_liveness,
    "uncached_key": uncached_key,
    "commit_then_link": commit_then_link,
    "torn_append": torn_append,
    "orphanable_child": orphanable_child,
    "undeadlined_wait": undeadlined_wait,
    "terminal_without_reader": terminal_without_reader,
    "move_tables": move_tables,
    "row_index_keys": row_index_keys,
    "closed_tables": closed_tables,
    "latest_row_state": latest_row_state,
    "unguarded_transition": unguarded_transition,
    "inferred_stage": inferred_stage,
    "unreached_guards": unreached_guards,
    "ignored_options": ignored_options,
    "member_defaults": member_defaults,
    "harness_verdicts": harness_verdicts,
    "duplicated_literals": duplicated_literals,
    "env_seams": env_seams,
    "loopback_equality": loopback_equality,
}

# The corpus class each detector holds; `gauntlet init` builds a consumer's index from it. move_tables feeds a ratchet.
CLASSES = {
    "one_sided_schema_check": "a-deploy-runs-two-releases-at-once",
    "effect_reachable": "an-effect-reachable-from-a-run-that-is-not-the-live-deploy",
    "unchecked_order": "an-order-the-code-needs-but-does-not-check",
    "prose_match": "a-decision-read-back-out-of-a-sentence-the-code-wrote",
    "empty_on_failure": "nothing-and-failed-return-the-same-value",
    "unpaired_column": "a-stored-value-with-no-live-writer-or-no-reader",
    "unscoped_query": "a-shared-store-query-with-no-scope-or-a-scope-with-its-own-idea-of-null",
    "stored_pid_liveness": "a-stored-pid-trusted-as-the-same-process",
    "uncached_key": "a-copy-whose-key-leaves-out-an-input-or-that-nothing-invalidates",
    "commit_then_link": "two-durable-writes-with-no-repair-for-the-gap",
    "torn_append": "two-durable-writes-with-no-repair-for-the-gap",
    "orphanable_child": "a-child-that-outlives-its-owner",
    "undeadlined_wait": "a-wait-with-no-deadline-owner-or-end-state",
    "terminal_without_reader": "a-wait-with-no-deadline-owner-or-end-state",
    "row_index_keys": "order-assumed-on-unordered-data",
    "closed_tables": "a-closed-table-fronting-an-open-set",
    "latest_row_state": "state-is-whichever-row-came-last",
    "unguarded_transition": "a-lifecycle-with-no-declared-state",
    "inferred_stage": "a-lifecycle-with-no-declared-state",
    "unreached_guards": "a-guard-built-and-tested-that-nothing-invokes",
    "ignored_options": "an-input-accepted-and-silently-ignored",
    "member_defaults": "one-default-tuned-for-one-member-applied-to-all",
    "harness_verdicts": "a-fact-about-the-harness-recorded-as-a-verdict-on-the-subject",
    "duplicated_literals": "one-question-two-answers",
    "env_seams": "each-half-verified-against-its-own-spec-the-seam-against-nothing",
    "loopback_equality": "identity-by-name-not-by-content",
}


def names(entry):
    """The detector names an index entry gives: one name or a list of them."""
    d = entry.get("detector")
    return (d,) if isinstance(d, str) else tuple(d or ())


def run(trees, index, production=default_production, detectors=None, config=None):
    """`config` maps a detector name to the keyword arguments a consumer supplies it (committers, tables, columns)."""
    table = {**DETECTORS, **(detectors or {})}
    config = config or {}
    out = {}
    for cid, entry in index.items():
        known = [name for name in names(entry) if name in table]
        if known:
            hits = {}
            for name in known:
                for h in table[name](trees, production, **config.get(name, {})):
                    hits.setdefault(h.site, h)
            out[cid] = sorted(hits.values())
    return out


def _marker(dec, consts):
    if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr == "gauntlet"):
        return None

    def value(node):
        return consts.get(node.id) if isinstance(node, ast.Name) else _str(node)
    cid = value(dec.args[0]) if dec.args else None
    site = next((value(k.value) for k in dec.keywords if k.arg == "site"), None)
    return (cid, site) if cid and site else None


def bindings(files, is_test=_default_tests):
    out = {}
    for rel, text in files.items():
        tree = _tree(text)[0] if is_test(rel) else None
        if tree is None:
            continue
        consts = {name: _str(v) for name, v, _ in _assign_targets(tree) if _str(v) is not None}
        for stmt in tree.body:
            tests = [(stmt.name, stmt)] if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) else []
            if isinstance(stmt, ast.ClassDef):
                tests = [(f"{stmt.name}::{f.name}", f) for f in stmt.body
                         if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))]
            for name, fn in tests:
                for dec in fn.decorator_list:
                    key = _marker(dec, consts)
                    if key:
                        out.setdefault(key, []).append(f"{rel}::{name}")
    return out


def ledger(hits, marks, index):
    out = {}
    for cid, found in hits.items():
        found_sites = [h.site for h in found]
        waivers = index.get(cid, {}).get("waivers", {})
        bound_sites = {s for c, s in marks if c == cid}
        out[cid] = {
            "bound": sorted(s for s in found_sites if s in bound_sites),
            "waived": sorted(s for s in found_sites if s in waivers and s not in bound_sites),
            "unbound": sorted(s for s in found_sites if s not in waivers and s not in bound_sites),
            "stale_bindings": sorted(s for s in bound_sites if s not in found_sites),
            "stale_waivers": sorted(s for s in waivers if s not in found_sites),
        }
    return out
