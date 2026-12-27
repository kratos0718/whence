"""Whence engine: dynamic program slicing for Python, standard library only.

trace() runs a program with every statement, test, read, write, element access, call and return
reporting to a Recorder. The source is rewritten with ast before it is compiled. The rewrite only
adds reports: each hook returns exactly what the program's own operation returned, so the output,
the values and the exceptions stay the same.

Scopes: each call of a def gets a serial number in a hidden local `_ws<k>`. A local uses that
serial. A free variable uses the serial of the call whose local the closure carries. Globals use
serial 0, and each class body has its own key `class<k>`, so a class attribute never shadows a
global's last writer.

Objects: a store such as d[k] = v or o.a = v records the key on the object's state. A whole change
(append, sort, a slice store, deleting a list item, any mutating method) makes one event the new
base of the object. An element read depends on its key's event, else on the last whole change,
else on the event that bound the name (or the element the object came out of).

Control: a statement is controlled by the latest test event of each if/while/for/try/match/except
that lexically encloses it (inside the same function), not by every earlier test.

Limits (not traced, or traced only in part):
- async def/await and threads. A yield inside a lambda runs untraced.
- yield from forwards only next(): send() and throw() values are not passed on (behaviour is as before),
  and a value sent with send() has no event, so `x = yield` is not linked to the sender.
- Iterators that wrap a container are followed only through plain names: enumerate(xs), zip(a, b),
  reversed(xs), d.items()/keys()/values(). Other iterator wrappers are not followed.
- A store that did not happen (an omission) has no event; only the stores that ran are sources.
- The with-block check infers a suppressed exception from the last statement that ran in the block.
- Whole-object reads walk the object, so a large container costs time on every whole read.
- Names used by the rewrite (_ws<k>, _W_) can show in locals(); sys.stdout has only write/flush.
"""
import ast
import builtins
import io
import symtable
import sys
import types
from collections import deque


# Methods that change their receiver in place. Each call of one is a whole change of the receiver.
MUTATORS = {"append", "extend", "insert", "pop", "remove", "clear", "sort", "reverse",
            "update", "add", "discard", "setdefault", "popitem", "appendleft", "popleft",
            "extendleft", "rotate", "intersection_update", "difference_update",
            "symmetric_difference_update", "__setitem__", "__delitem__"}
# Module functions that change their first argument in place (heapq, random, bisect).
FUNC_MUTATORS = {"heappush", "heappop", "heapify", "heapreplace", "heappushpop",
                 "shuffle", "insort", "insort_left", "insort_right", "setattr", "delattr"}

_KIND = {ast.Assign: "assign", ast.AnnAssign: "assign", ast.AugAssign: "augassign",
         ast.Expr: "expr", ast.Return: "return", ast.Raise: "raise",
         ast.Assert: "assert", ast.Import: "import", ast.ImportFrom: "import"}
_SCALAR_TYPES = (int, float, complex, str, bytes, bool, type(None))
# Objects whose attributes are not program data. Walking into them would visit the interpreter.
_NOT_DATA = (type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType, types.MethodType)
_NOTHING = object()  # the value of a read that failed: shown as an empty value


_MAX_ITEMS = 12
_SEQUENCES = (list, tuple, set, frozenset, deque)


def _plain_iter(o):
    """Iterates a built-in container without calling a subclass's own __iter__ (user code)."""
    for base in _SEQUENCES:
        if issubclass(type(o), base):
            return base.__iter__(o)
    return iter(())


def _text(value, depth):
    """repr-like text that never runs user code and never sorts: a user __lt__ or __repr__ would
    print or change state. Dict and set order is the order they hold."""
    if type(value) in _SCALAR_TYPES:
        return repr(value)
    if depth > 3:
        return "..."
    if issubclass(type(value), dict):
        items = list(dict.items(value))[:_MAX_ITEMS]
        body = ", ".join(f"{_text(k, depth + 1)}: {_text(v, depth + 1)}" for k, v in items)
        return "{" + body + ("..." if dict.__len__(value) > _MAX_ITEMS else "") + "}"
    if issubclass(type(value), _SEQUENCES):
        got = list(zip(range(_MAX_ITEMS + 1), _plain_iter(value)))  # one more than shown: to know if cut
        items = [_text(x, depth + 1) for _, x in got[:_MAX_ITEMS]]
        cut = ", ..." if len(got) > _MAX_ITEMS else ""
        if issubclass(type(value), (set, frozenset)):
            return "{" + ", ".join(items) + cut + "}" if items else f"{type(value).__name__}()"
        if issubclass(type(value), tuple):
            return "(" + ", ".join(items) + ("," if len(items) == 1 else "") + ")"
        return "[" + ", ".join(items) + cut + "]"
    return f"<{type(value).__qualname__} object>"


def _show(value):
    if value is _NOTHING:
        return ""
    try:
        text = _text(value, 0)
    except Exception:
        text = "<unprintable>"
    return text[:120]


def _raw_dict(obj):
    """The instance __dict__ (None for a class or an object with __slots__). Read raw: no user code."""
    if issubclass(type(obj), type):  # type(), not isinstance: isinstance may run user __class__ code
        return None
    try:
        return object.__getattribute__(obj, "__dict__")
    except (AttributeError, TypeError):
        return None


def _key(obj, key):
    """The key an element is filed under. None for a slice or an unhashable key (the whole object
    is then the source). A negative list index is made positive, so -1 and len-1 are one element."""
    if type(key) not in (int, str, bool, float, bytes):
        return None
    if type(obj) is list and type(key) is int and key < 0:
        return key + len(obj)
    return key


class _Stop(BaseException):
    """Ends a run at max_events. BaseException so a user's `except Exception` cannot catch it."""


class _Frame:
    """One running call. `cur` is its latest event; `tests` maps a header line to its latest test
    event; `ret` holds (value, return event) until the frame is left."""
    __slots__ = ("serial", "func", "call", "cur", "tests", "ret", "file")

    def __init__(self, serial, func, call, file=None):
        self.serial, self.func, self.call = serial, func, call
        self.cur = None
        self.tests = {}
        self.ret = None
        self.file = file  # source file of this call (None for the engine's own top frame)


class _Obj:
    """What changed inside one object.

    base: its last whole change. keys: the latest store per key (what element reads use).
    pending: the stores since the last whole read; summary: that whole read. A whole read depends
    on base, summary and pending, so repeated whole reads (`x in d` in a loop) stay cheap.
    """
    __slots__ = ("obj", "base", "keys", "pending", "summary")

    def __init__(self, obj):
        self.obj = obj  # kept alive, so its id cannot be reused by another object
        self.base = None
        self.keys = {}
        self.pending = []
        self.summary = None


class _Target:
    """Stands for the object of a store: d[k] = v, o.a = v, del d[k]. Each store is recorded, then done.

    It forwards to the real object, so the program sees the same operations and exceptions.
    Reads (d[k] in an augmented store) also go through it, so they are recorded too.
    """
    __slots__ = ("_wh_rec", "_wh_scope", "_wh_label", "_wh_obj")

    def __init__(self, rec, scope, label, obj):
        object.__setattr__(self, "_wh_rec", rec)
        object.__setattr__(self, "_wh_scope", scope)
        object.__setattr__(self, "_wh_label", label)
        object.__setattr__(self, "_wh_obj", obj)

    def __getitem__(self, key):
        return self._wh_rec.sub(self._wh_scope, self._wh_label, self._wh_obj, key, False)

    def __setitem__(self, key, value):
        self._wh_rec.key_store(self._wh_scope, self._wh_label, self._wh_obj, key, False)
        self._wh_obj[key] = value

    def __delitem__(self, key):
        self._wh_rec.key_store(self._wh_scope, self._wh_label, self._wh_obj, key, True)
        del self._wh_obj[key]

    def __getattr__(self, name):  # only reached when the target has no such attribute itself
        return self._wh_rec.attr(self._wh_scope, self._wh_label, self._wh_obj, name, False)

    def __setattr__(self, name, value):
        self._wh_rec.key_store(self._wh_scope, self._wh_label, self._wh_obj, name, False)
        setattr(self._wh_obj, name, value)

    def __delattr__(self, name):
        self._wh_rec.key_store(self._wh_scope, self._wh_label, self._wh_obj, name, True)
        delattr(self._wh_obj, name)


class Recorder:
    def __init__(self, max_events):
        self.max_events = max_events
        self.truncated = False
        self.events = []
        self.stdout = []
        self.last = {}      # (scope, name) -> event that last bound the name
        self.objs = {}      # id(obj) -> _Obj: the last whole change of obj and its stores by key
        self.origin = {}    # id(value) -> (value, events): where a value came out of, as an element
        self.parked = {}    # generator serial -> frame of a generator that is suspended
        self.last_return = None  # (value, return event) of the generator that finished last, for yield from
        self.frames = [_Frame(0, "<module>", None)]
        self.nscopes = 1
        self.begun = None     # latest statement event; the raiser when a run fails

    def _new(self, line, end, kind, control):
        if len(self.events) >= self.max_events:
            self.truncated = True
            raise _Stop()
        fr = self.frames[-1]
        eid = len(self.events)
        self.events.append({"id": eid, "line": line, "end_line": end, "kind": kind,
                            "func": fr.func, "frame": fr.serial, "control": control,
                            "call": fr.call, "file": fr.file, "taken": None, "reads": [], "writes": []})
        fr.cur = eid
        self.begun = eid
        return eid

    def _guard(self, guards):
        """Latest test event among the enclosing tests (header lines) in this frame."""
        tests = self.frames[-1].tests
        found = [tests[g] for g in guards if g in tests]
        return max(found) if found else None

    def _scope(self):
        self.nscopes += 1
        return self.nscopes - 1

    # --- hooks called by the rewritten program: statements and tests ---

    def stmt(self, line, end, kind, guards, is_test=False):
        eid = self._new(line, end, kind, self._guard(guards))
        if is_test:
            self.frames[-1].tests[line] = eid

    def test(self, line, end, kind, guards):
        eid = self._new(line, end, kind, self._guard(guards))
        self.frames[-1].tests[line] = eid
        return eid

    def taken(self, eid, value):
        # bool() is computed once and returned, so a user __bool__ runs only once.
        result = bool(value)
        self.events[eid]["taken"] = result
        return result

    def loop(self, eid, label, iterable, inner, watched=()):
        """Yields the items of a for loop. Each check of the loop is its own event.

        A check reads the iterable's own changes so far (an append in the body is a new item), and it
        is controlled by the latest body test on the lines in inner (the ifs that may leave the loop):
        the loop went on, or stopped, because that test went the way it did. watched holds the
        (name, object) containers the iterable is built from, such as xs in enumerate(xs)."""
        head = self.events[eid]
        it = iter(iterable)
        while True:
            # the check is the current event while next() runs, so a generator's yield is read here
            self.frames[-1].cur = eid
            for name, obj in ((label, iterable),) + tuple(watched):
                srcs = self._state_srcs(self.objs.get(id(obj)))
                if srcs:
                    self._record(name, obj, srcs)
            try:
                item = next(it)
            except StopIteration:
                self.events[eid]["taken"] = False
                return
            self.events[eid]["taken"] = True
            yield item
            # the next check depends on the same iterable as the first one, and on the body's guard
            guard = self._guard(inner)
            control = max((c for c in (head["control"], guard) if c is not None), default=None)
            eid = self._new(head["line"], head["end_line"], "for", control)
            self.frames[-1].tests[head["line"]] = eid
            self.events[eid]["reads"] = list(head["reads"])

    def catch(self, line, guards):
        """Start of an except block. It reads the exception from the statement that raised it: the
        call in this frame first, then the line that raised it inside a function that was called."""
        src = self.frames[-1].cur
        exc = sys.exc_info()[1]
        eid = self._new(line, line, "other", self._guard(guards))
        self.frames[-1].tests[line] = eid
        reads = self.events[eid]["reads"]
        reads.append({"name": "exception", "value": _show(exc), "from": src})
        raised = _user_line(exc)
        for i in range(len(self.events) - 2, -1, -1):  # the latest event on that line raised it
            if self.events[i]["line"] == raised:
                if i != src:
                    reads.append({"name": "exception", "value": _show(exc), "from": i})
                break

    # --- reads and writes of names ---

    def rd(self, scope, name, value):
        src = self.last.get((scope, name))
        if src is None and hasattr(builtins, name):
            return value  # builtins such as print are not program data
        self._record(name, value, [src] + self._deep(value))
        return value

    def wr(self, scope, name, value):
        cur = self.frames[-1].cur
        if cur is not None:
            self.last[(scope, name)] = cur
            self.events[cur]["writes"].append({"name": name, "value": _show(value)})

    def imported(self, scope, name, src_scope, value):
        """`from m import name`: the bound name depends on the last write of name in module m."""
        self._record(name, value, [self.last.get((src_scope, name))])

    def mut(self, scope, name, value):
        """A name whose object was changed in place: the write is shown, the binding stays."""
        cur = self.frames[-1].cur
        if cur is not None:
            self.events[cur]["writes"].append({"name": name, "value": _show(value)})

    def bind(self, scope, name, value):
        """(name := value): the write is recorded at the event that computes the value."""
        self.wr(scope, name, value)
        return value

    def classdone(self, ckey, lineno, cls):
        """End of a class body. The class object takes the last store of each name the body bound,
        as its own stores, and the class statement (not the last body line) binds the class name."""
        fr = self.frames[-1]
        begin = next((e["id"] for e in reversed(self.events)
                      if e["line"] == lineno and e["kind"] == "other" and e["frame"] == fr.serial), None)
        if begin is not None:
            fr.cur = begin
        st = self._slot(cls)
        for (scope, name), eid in self.last.items():
            if scope == ckey:
                st.keys[name] = eid
                st.pending.append(eid)

    def ret(self, value):
        self.frames[-1].ret = (value, self.frames[-1].cur)
        return value

    # --- reads and stores of elements and attributes ---

    def _record(self, label, value, srcs):
        cur = self.frames[-1].cur
        if cur is None:
            return
        text = _show(value)
        reads = self.events[cur]["reads"]
        for src in dict.fromkeys(srcs or [None]):
            reads.append({"name": label, "value": text, "from": src})

    def _slot(self, obj):
        st = self.objs.get(id(obj))
        if st is None:
            st = self.objs[id(obj)] = _Obj(obj)
        return st

    def _state_srcs(self, st):
        """Events a whole read of an object depends on, then the object's state is summarised by that read."""
        if st is None:
            return []
        cur = self.frames[-1].cur
        out = [e for e in (st.base, st.summary) if e is not None and e != cur] + st.pending
        if cur is not None:
            st.summary, st.pending = cur, []
        return out

    def _fallback(self, scope, label, obj):
        """Where an object came from when its own state says nothing: the event that bound its
        name, or else the element it was read out of. scope is None for an element of an element."""
        if scope is not None:
            src = self.last.get((scope, label))
            if src is not None:
                return [src]
        hit = self.origin.get(id(obj))
        return list(hit[1]) if hit else []

    def _deep(self, value):
        """Events that changed value or anything inside it, found by walking its elements and attributes."""
        out, seen, todo = [], set(), [value]
        while todo:
            o = todo.pop()
            if type(o) in _SCALAR_TYPES or issubclass(type(o), _NOT_DATA) or id(o) in seen:
                continue
            seen.add(id(o))
            out.extend(self._state_srcs(self.objs.get(id(o))))
            if issubclass(type(o), dict):  # dict.keys/values bypass a subclass's own methods (user code)
                todo.extend(dict.keys(o))
                todo.extend(dict.values(o))
            elif issubclass(type(o), _SEQUENCES):
                todo.extend(_plain_iter(o))
            else:  # an instance: its attributes live in __dict__, or in slots (read without user code)
                own = _raw_dict(o)
                if own is not None:
                    out.extend(self._state_srcs(self.objs.get(id(own))))
                    todo.extend(own.values())
                for c in type(o).__mro__:
                    for member in c.__dict__.values():
                        if issubclass(type(member), types.MemberDescriptorType):  # a __slots__ attribute
                            try:
                                todo.append(member.__get__(o, type(o)))
                            except AttributeError:
                                pass  # an unset slot
        return list(dict.fromkeys(out))

    def _srcs_for(self, scope, label, obj, k):
        """Events the element obj[k] depends on: the binding of the object (or where it came out of),
        then the key's own store, else the last whole change of the object."""
        srcs = self._fallback(scope, label, obj)
        st = self.objs.get(id(obj))
        if st is not None:
            if k in st.keys:
                return srcs + [st.keys[k]]
            if st.base is not None:
                return srcs + [st.base]
        return srcs

    def _got(self, label, value, srcs, deep):
        """Records a value that was read. deep also depends on what the value holds, for when the
        value itself is used (it is not just the base of another element read)."""
        self._record(label, value, srcs)
        if type(value) not in _SCALAR_TYPES and not issubclass(type(value), _NOT_DATA):
            self.origin[id(value)] = (value, srcs)
        if deep:
            self._record(label, value, self._deep(value))
        return value

    def sub(self, scope, label, obj, key, deep):
        k = _key(obj, key)
        if k is None:  # a slice: the result depends on the whole object
            srcs = self._fallback(scope, label, obj) + self._deep(obj)
        else:
            srcs = self._srcs_for(scope, label, obj, k)
        try:
            value = obj[key]
        except BaseException:
            self._record(label, _NOTHING, srcs)  # the statement still depends on the lookup
            raise
        return self._got(label, value, srcs, deep)

    def _attr_srcs(self, obj, name):
        """Stores that set attribute name where the lookup finds it: the object's __dict__ (vars(o)
        and o.__dict__.update change it), else the first class in the MRO that defines the name."""
        if type(name) is not str:
            return []
        out = []
        own = _raw_dict(obj)
        if own is not None:
            st = self.objs.get(id(own))
            if st is not None:
                if name in st.keys:
                    out.append(st.keys[name])
                elif st.base is not None:
                    out.append(st.base)
            if name in own:
                return out  # the instance's own value shadows any class attribute
        chain = obj.__mro__ if issubclass(type(obj), type) else type(obj).__mro__
        for c in chain:
            if name in c.__dict__:
                st = self.objs.get(id(c))
                if st is not None:
                    if name in st.keys:
                        out.append(st.keys[name])
                    elif st.base is not None:
                        out.append(st.base)
                break
        return out

    def attr(self, scope, label, obj, name, deep):
        srcs = self._srcs_for(scope, label, obj, name) + self._attr_srcs(obj, name)
        try:
            value = getattr(obj, name)
        except BaseException:
            self._record(label, _NOTHING, srcs)
            raise
        if type(value) is types.BuiltinMethodType:  # a library method may read any part of obj
            srcs = srcs + self._deep(obj)
        return self._got(label, value, srcs, deep)

    def tgt(self, scope, label, obj):
        """The object of a store. Its identity is read here; key_store records the store itself."""
        self._record(label, obj, self._fallback(scope, label, obj))
        return _Target(self, scope, label, obj)

    def key_store(self, scope, label, obj, key, delete):
        cur = self.frames[-1].cur
        k = _key(obj, key)
        if k is None or (delete and type(obj) is list):  # slices and list deletes shift other indexes
            self._whole(scope, label, obj)
        elif cur is not None:
            st = self._slot(obj)
            st.keys[k] = cur
            st.pending.append(cur)

    def _whole(self, scope, label, obj):
        """obj changed as a whole. The change depends on what obj held, then obj's state restarts here.
        Contents of nested objects are not read: their own changes stay on their own state."""
        cur = self.frames[-1].cur
        self._record(label, obj, self._fallback(scope, label, obj)
                     + self._state_srcs(self.objs.get(id(obj))))
        if cur is not None:
            st = self._slot(obj)
            st.base, st.keys, st.pending, st.summary = cur, {}, [], None

    def setattr_(self, scope, label, obj, name, value):
        """setattr(obj, name, value): the store is recorded as the store of that key, then the call runs."""
        self.key_store(scope, label, obj, name, False)
        setattr(obj, name, value)

    def delattr_(self, scope, label, obj, name):
        self.key_store(scope, label, obj, name, True)
        delattr(obj, name)

    def augdone(self, scope, label, obj):
        """x += v on a list changes the list in place, so that is a whole change of its object."""
        if type(obj) not in _SCALAR_TYPES and not issubclass(type(obj), _NOT_DATA):
            self._whole(scope, label, obj)

    def mcall(self, scope, label, obj, method):
        """obj.method for a method that changes obj in place: the change is recorded, then the call runs."""
        fn = getattr(obj, method)  # the same lookup the program makes, before its arguments
        self._whole(scope, label, obj)
        return fn

    def mutarg(self, scope, label, obj):
        """An argument that a module function (heapq.heappush, random.shuffle, ...) changes in place."""
        self._whole(scope, label, obj)
        return obj

    # --- calls, frames and generators ---

    def enter(self, name, params, line, file=None):
        """Start a traced call: push its frame and record one param event per parameter."""
        caller = self.frames[-1].cur
        serial = self._scope()
        file = file or sys._getframe(1).f_code.co_filename
        self.frames.append(_Frame(serial, name, caller, file))
        values = sys._getframe(1).f_locals
        for p in params:
            v = values[p]
            eid = self._new(line, line, "param", None)
            self._record(p, v, [caller] + self._fallback(None, p, v))
            self.events[eid]["writes"].append({"name": p, "value": _show(v)})
            self.last[(serial, p)] = eid
        return serial

    def leave(self):
        """Pop the frame. The caller's current statement reads the returned value, whoever made the call
        (the program, or a library function such as map or sorted that called it)."""
        fr = self.frames.pop()
        if fr.ret is not None:
            value, ev = fr.ret
            self._record(fr.func + "()", value, [ev])

    def yv(self, value, serial):
        """A generator hands value to its consumer. Its frame is parked, and the consumer's current
        statement reads the value from this yield."""
        if serial in self.parked:  # resumed by throw(): its frame was never put back on top
            gen = self.parked[serial]
        else:
            gen = self.frames.pop()  # the generator's frame is the innermost one while its body runs
            self.parked[serial] = gen
        self._record("gen()", value, [gen.cur])
        return value

    def yr(self, value, serial):
        """The generator resumed. Its frame goes back on top, called by the consumer's current statement."""
        gen = self.parked.pop(serial)
        gen.call = self.frames[-1].cur
        self.frames.append(gen)
        return value

    def yfrom(self, source, serial):
        """`yield from`: each item goes through yv and yr, so the frame stack stays balanced."""
        it = iter(source)
        while True:
            self.last_return = None  # so a generator that finished during an earlier step is not credited
            try:
                item = next(it)
            except StopIteration as stop:
                # the sub-generator's gen_end ran just before this: its return is the value of `yield from`
                done, self.last_return = self.last_return, None
                if done is not None:
                    self._record("gen()", stop.value, [done[1]])
                return stop.value
            yield self.yv(item, serial)
            self.yr(None, serial)

    def gen_end(self, serial):
        """The generator body ended or was closed: drop its frame, whether it was running or parked.
        The return value is kept for a yield from that is waiting for it."""
        fr = self.parked.pop(serial, None)
        if fr is None and self.frames[-1].serial == serial:
            fr = self.frames.pop()
        self.last_return = fr.ret if fr is not None else None


class _Out:
    """Stands in for sys.stdout: each write is kept with the event that made it."""

    def __init__(self, rec):
        self.rec = rec

    def write(self, text):
        if text:
            self.rec.stdout.append({"text": text, "event": self.rec.frames[-1].cur})
        return len(text)

    def flush(self):
        pass


# --- AST rewriting ---

class _Scope:
    __slots__ = ("tab", "kind", "k", "skip")

    def __init__(self, tab, kind, k=None, skip=()):
        self.tab, self.kind, self.k = tab, kind, k
        self.skip = frozenset(skip)  # names bound by an inlined comprehension (not tracked)


def _call(method, args):
    return ast.Call(func=ast.Attribute(value=ast.Name("_W_", ast.Load()), attr=method, ctx=ast.Load()),
                    args=args, keywords=[])


def _assign(name, value):
    return ast.Assign(targets=[ast.Name(name, ast.Store())], value=value)


def _var(name):
    return ast.Name(name, ast.Load())


def _scope_arg(ref):
    if ref is None:
        return ast.Constant(None)
    if ref == "0":
        return ast.Constant(0)
    if ref.startswith("_ws"):
        return ast.Name(ref, ast.Load())
    return ast.Constant(ref)  # class<k> or a module key such as mod:config


def _sym(tab, name):
    if tab is None or name not in tab.get_identifiers():
        return None
    return tab.lookup(name)


def _root_name(node):
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _root_label(node):
    """Name shown for an element read: the variable at its root, or the expression text."""
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else ast.unparse(node)[:40]


def _target_names(t):
    """Names a store binds. An element or attribute store binds nothing: its object keeps its binding."""
    if isinstance(t, ast.Name):
        return [t.id]
    if isinstance(t, (ast.Tuple, ast.List)):
        return [n for e in t.elts for n in _target_names(e)]
    if isinstance(t, ast.Starred):
        return _target_names(t.value)
    return []


_SCOPE_NODES = (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
                ast.FunctionDef, ast.ClassDef)


def _walk_stmt(node):
    """ast.walk that stays out of nested scopes: their names are not this statement's."""
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        if n is not node and isinstance(n, _SCOPE_NODES):
            continue
        stack.extend(ast.iter_child_nodes(n))


def _written(s):
    """Names a simple statement binds, found before the statement is rewritten."""
    names = []
    if isinstance(s, ast.Assign):
        for t in s.targets:
            names += _target_names(t)
    elif isinstance(s, ast.AugAssign):
        names += _target_names(s.target)
    elif isinstance(s, ast.AnnAssign) and s.value is not None:
        names += _target_names(s.target)
    elif isinstance(s, ast.Import):
        names += [a.asname or a.name.split(".")[0] for a in s.names]
    elif isinstance(s, ast.ImportFrom):
        names += [a.asname or a.name for a in s.names if a.name != "*"]
    return list(dict.fromkeys(names))  # walrus targets are recorded by visit_NamedExpr


def _mutated_roots(s):
    """Names whose object is changed in place by this statement: a mutator call, an element or
    attribute store, or a del."""
    roots = set()
    for n in _walk_stmt(s):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in MUTATORS:
            r = _root_name(n.func.value)
            if r:
                roots.add(r)
        elif isinstance(n, ast.Call) and _is_func_mutator(n.func) and n.args:
            r = _root_name(n.args[0])
            if r:
                roots.add(r)
    targets = []
    if isinstance(s, ast.Assign):
        targets = s.targets
    elif isinstance(s, (ast.AugAssign, ast.AnnAssign)):
        targets = [s.target]
    elif isinstance(s, ast.Delete):
        targets = s.targets
    for t in targets:
        if isinstance(t, (ast.Attribute, ast.Subscript)):
            r = _root_name(t)
            if r:
                roots.add(r)
    return roots


def _is_func_mutator(f):
    return (isinstance(f, ast.Name) and f.id in FUNC_MUTATORS) or \
        (isinstance(f, ast.Attribute) and f.attr in FUNC_MUTATORS)


def _escapes(nodes):
    """True if the statements may leave the block early (return, raise, break, continue).
    Conservative: a jump inside a nested loop is counted too, which only adds lines to slices."""
    stack = list(nodes)
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
            return True
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        stack.extend(ast.iter_child_nodes(n))
    return False


def _guard_lines(s):
    """Lines of the ifs in s that may leave the block, or of the loop itself when its body may leave
    without an if. Statements after s ran only because none of those jumps happened."""
    lines = []
    stack = [s]
    while stack:
        n = stack.pop()
        # guards do not cross a function boundary; the rewritten function body has nodes with no line
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) or (n is not s and isinstance(n, ast.ClassDef)):
            continue
        # a loop's own header counts too: its exit test is the last check, which later statements depend on
        if isinstance(n, ast.If) and _escapes(n.body + n.orelse):
            lines.append(n.lineno)
        elif isinstance(n, (ast.For, ast.While)) and _escapes(n.body):
            lines.append(n.lineno)
        elif isinstance(n, ast.Try) and (_escapes(n.body) or any(_escapes(h.body) for h in n.handlers)):
            lines.append(n.lineno)  # the try test (the statement after it ran only if the body did not raise)
            lines += [h.lineno for h in n.handlers]  # the catch event that a handler that leaves reads
        stack.extend(ast.iter_child_nodes(n))
    return lines


WATCH_FUNCS = {"enumerate", "zip", "reversed"}  # iterators that wrap their argument
WATCH_METHODS = {"items", "keys", "values"}     # dict views that wrap their dict


def _watched(it):
    """Plain names that a for loop's iterable is built from: enumerate(xs), zip(a, b), d.items().
    The iterator holds no state of its container, so the loop checks these names' changes itself.
    Only plain names are taken, so no extra expression (with its side effects) is evaluated."""
    if not isinstance(it, ast.Call):
        return []
    f = it.func
    if isinstance(f, ast.Name) and f.id in WATCH_FUNCS:
        args = it.args
    elif isinstance(f, ast.Attribute) and f.attr in WATCH_METHODS:
        args = [f.value]
    else:
        return []
    return [a for a in args if isinstance(a, ast.Name)]


def _has_yield(nodes):
    """True if the body is a generator. Nested defs and lambdas have their own yields."""
    stack = list(nodes)
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.Yield, ast.YieldFrom)):
            return True
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        stack.extend(ast.iter_child_nodes(n))
    return False


def _is_doc(s):
    return isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str)


def _split_doc(body):
    """A docstring stays first and uninstrumented, so __doc__ is unchanged."""
    if body and _is_doc(body[0]):
        return body[:1], body[1:]
    return [], body


def _param_names(a):
    names = [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs]
    if a.vararg:
        names.append(a.vararg.arg)
    if a.kwarg:
        names.append(a.kwarg.arg)
    return names


def _pattern_names(p):
    """Names a match pattern binds (capture, star and **rest patterns)."""
    if isinstance(p, (ast.MatchAs, ast.MatchStar)):
        return [p.name] if p.name else []
    if isinstance(p, ast.MatchMapping):
        return [p.rest] if p.rest else []
    return []


class _Rewriter(ast.NodeTransformer):
    def __init__(self, source, gkey="0"):
        self.gkey = gkey  # scope key of this module's globals
        self.scopes = [_Scope(symtable.symtable(source, "<whence>", "exec"), "module")]
        self.pools = {}   # id(table) -> (table, {(name, line): [child tables]}); table kept alive
        self.count = 0
        self.guards = []  # header lines of the enclosing if/while/for/try statements in this function
        self.classes = []  # names of the enclosing class bodies, for private-name mangling

    def _child(self, tab, name, lineno):
        """Symtable table of the scope node (name, line). Same-named scopes on one line match in order.
        Python 3.12+ inlines comprehensions, so they have no table: callers get None for them."""
        if tab is None:
            return None
        entry = self.pools.get(id(tab))
        if entry is None:
            pool = {}
            for c in tab.get_children():
                pool.setdefault((c.get_name(), c.get_lineno()), []).append(c)
            entry = self.pools[id(tab)] = (tab, pool)
        found = entry[1].get((name, lineno))
        return found.pop(0) if found else None

    def _ref(self, name):
        """Scope key for a name used here: '0' for globals, '_ws<k>' for a call, 'class<k>' for a class body,
        None to skip the name."""
        return self._resolve(len(self.scopes) - 1, name)

    def _resolve(self, i, name):
        cur = self.scopes[i]
        if cur.kind == "comp" and cur.tab is None:  # inlined comprehension: the name belongs to the enclosing scope
            if name in cur.skip:
                return None  # the comprehension's own loop variable
            return self._resolve(i - 1, name)
        if cur.kind == "module":
            return self.gkey
        s = _sym(cur.tab, name)
        if s is None:
            return None
        if s.is_local():
            if cur.kind == "class":
                return f"class{cur.k}"
            return f"_ws{cur.k}" if cur.kind == "func" else None  # comprehension/lambda locals are skipped
        if s.is_free():
            for sc in reversed(self.scopes[:i]):
                if sc.kind == "module":
                    break
                if sc.kind == "class":
                    continue  # methods cannot see class-level names
                t = _sym(sc.tab, name)
                if t is not None and t.is_local():
                    return f"_ws{sc.k}" if sc.kind == "func" else None
        return self.gkey

    def _mangle(self, name):
        """Python stores self.__x inside class C as self._C__x. The hooks must look up that stored name."""
        if not self.classes or not name.startswith("__") or name.endswith("__"):
            return name
        cls = self.classes[-1].lstrip("_")
        return f"_{cls}{name}" if cls else name

    def _rd(self, node):
        ref = self._ref(node.id)
        if ref is None:
            return node
        return _call("rd", [_scope_arg(ref), ast.Constant(node.id), node])

    def _writes(self, names, mutate=False):
        out = []
        for n in names:
            ref = self._ref(n)
            if ref is not None:
                method = "mut" if mutate else "wr"
                out.append(ast.Expr(_call(method, [_scope_arg(ref), ast.Constant(n), _var(n)])))
        return out

    def _guard_node(self):
        return ast.Tuple([ast.Constant(g) for g in self.guards], ast.Load())

    def _begin(self, s, kind, is_test=False):
        args = [ast.Constant(s.lineno), ast.Constant(s.end_lineno), ast.Constant(kind),
                self._guard_node(), ast.Constant(is_test)]
        return ast.Expr(_call("stmt", args))

    # --- expressions ---

    def _base(self, value):
        """(scope, label, expr) for the object an element is taken from or a store changes.
        A plain name is passed raw, so the hook (not a whole read) records what is used."""
        if isinstance(value, ast.Name):
            return _scope_arg(self._ref(value.id)), ast.Constant(value.id), value
        if isinstance(value, (ast.Subscript, ast.Attribute)) and isinstance(value.ctx, ast.Load):
            # an element of an element: its own state, then the element it came out of
            return ast.Constant(None), ast.Constant(_root_label(value)), self._elem(value, deep=False)
        return ast.Constant(None), ast.Constant(ast.unparse(value)[:40]), self.visit(value)

    def _elem(self, node, deep):
        """Read of obj[key] or obj.attr. deep: the result is used as a value, so its contents count too."""
        scope, label, obj = self._base(node.value)
        if isinstance(node, ast.Subscript):
            return _call("sub", [scope, label, obj, self.visit(node.slice), ast.Constant(deep)])
        return _call("attr", [scope, label, obj, ast.Constant(self._mangle(node.attr)), ast.Constant(deep)])

    def visit_Name(self, node):
        return self._rd(node) if isinstance(node.ctx, ast.Load) else node

    def visit_Subscript(self, node):
        if isinstance(node.ctx, ast.Load):
            return self._elem(node, deep=True)
        scope, label, obj = self._base(node.value)  # a store or del target
        return ast.Subscript(value=_call("tgt", [scope, label, obj]),
                             slice=self.visit(node.slice), ctx=node.ctx)

    def visit_Attribute(self, node):
        if isinstance(node.ctx, ast.Load):
            return self._elem(node, deep=True)
        scope, label, obj = self._base(node.value)
        return ast.Attribute(value=_call("tgt", [scope, label, obj]), attr=node.attr, ctx=node.ctx)

    def visit_Yield(self, node):
        if self.scopes[-1].k is None:  # a lambda has no call serial: its yield is not traced
            return self.generic_visit(node)
        serial = _var(f"_ws{self.scopes[-1].k}")  # the generator's own serial (its frame is parked on yield)
        value = self.visit(node.value) if node.value is not None else ast.Constant(None)
        return _call("yr", [ast.Yield(value=_call("yv", [value, serial])), serial])

    def visit_YieldFrom(self, node):
        if self.scopes[-1].k is None:
            return self.generic_visit(node)
        serial = _var(f"_ws{self.scopes[-1].k}")
        return ast.YieldFrom(value=_call("yfrom", [self.visit(node.value), serial]))

    def visit_Call(self, node):
        f = node.func
        if isinstance(f, ast.Name) and f.id in ("setattr", "delattr") and not node.keywords \
                and len(node.args) == (3 if f.id == "setattr" else 2) \
                and not any(isinstance(a, ast.Starred) for a in node.args):
            # setattr(o, "k", v) stores one key of o, not a whole change of o
            scope, name, obj = self._base(node.args[0])
            rest = [self.visit(a) for a in node.args[1:]]
            return _call(f.id + "_", [scope, name, obj] + rest)
        if isinstance(f, ast.Attribute) and f.attr in MUTATORS:
            scope, name, obj = self._base(f.value)
            node.func = _call("mcall", [scope, name, obj, ast.Constant(self._mangle(f.attr))])
            node.args = [self.visit(a) for a in node.args]
        else:
            node.func = self.visit(f)
            if _is_func_mutator(f) and node.args and not isinstance(node.args[0], ast.Starred):
                scope, name, obj = self._base(node.args[0])
                node.args = [_call("mutarg", [scope, name, obj])] + [self.visit(a) for a in node.args[1:]]
            else:
                node.args = [self.visit(a) for a in node.args]
        node.keywords = [self.visit(k) for k in node.keywords]
        return node

    def visit_NamedExpr(self, node):
        """(name := value) records the write where the value is computed, so a test that binds a name
        (while (n := n - 1) > 2) gives the name its own event. The Python assignment itself is kept."""
        value = self.visit(node.value)
        ref = self._ref(node.target.id)
        if ref is None:
            return ast.NamedExpr(target=node.target, value=value)
        bound = _call("bind", [_scope_arg(ref), ast.Constant(node.target.id), value])
        return ast.NamedExpr(target=node.target, value=bound)

    def visit_Lambda(self, node):
        node.args = self.visit(node.args)  # defaults only; a lambda has no annotations
        tab = self._child(self.scopes[-1].tab, "lambda", node.lineno)
        self.scopes.append(_Scope(tab, "lambda"))
        node.body = self.visit(node.body)
        self.scopes.pop()
        return node

    def _comp(self, node, label, parts):
        gens = node.generators
        gens[0].iter = self.visit(gens[0].iter)  # the first iterable is evaluated outside
        tab = self._child(self.scopes[-1].tab, label, node.lineno)
        loop_vars = [n for g in gens for n in _target_names(g.target)]
        self.scopes.append(_Scope(tab, "comp", None, loop_vars))
        for i, g in enumerate(gens):
            if i:
                g.iter = self.visit(g.iter)
            g.target = self.visit(g.target)
            g.ifs = [self.visit(x) for x in g.ifs]
        for p in parts:
            setattr(node, p, self.visit(getattr(node, p)))
        self.scopes.pop()
        return node

    def visit_ListComp(self, node):
        return self._comp(node, "listcomp", ["elt"])

    def visit_SetComp(self, node):
        return self._comp(node, "setcomp", ["elt"])

    def visit_GeneratorExp(self, node):
        return self._comp(node, "genexpr", ["elt"])

    def visit_DictComp(self, node):
        return self._comp(node, "dictcomp", ["key", "value"])

    def _test(self, s, kind, expr):
        """Wrap a test so evaluating it creates the test event and records the outcome."""
        event = _call("test", [ast.Constant(s.lineno), ast.Constant(expr.end_lineno),
                               ast.Constant(kind), self._guard_node()])
        return _call("taken", [event, self.visit(expr)])

    # --- statements ---

    def _block(self, stmts):
        out = []
        added = 0
        try:
            for s in stmts:
                new = self._stmt(s)
                for n in new:
                    if not hasattr(n, "lineno"):
                        ast.copy_location(n, s)  # inserted statements report the line they stand for
                out.extend(new)
                # `if c: return` makes every later sibling depend on c, so c guards the rest of the block
                for line in _guard_lines(s):
                    self.guards.append(line)
                    added += 1
        finally:
            for _ in range(added):
                self.guards.pop()
        return out

    def _nested(self, line, stmts):
        """Rewrite statements that run under the test on `line`."""
        self.guards.append(line)
        try:
            return self._block(stmts)
        finally:
            self.guards.pop()

    def _stmt(self, s):
        if isinstance(s, (ast.Global, ast.Nonlocal, ast.AsyncFunctionDef, ast.AsyncFor, ast.AsyncWith)):
            return [s]  # async is not instrumented: it is listed as a limitation
        if isinstance(s, ast.ImportFrom) and s.module == "__future__":
            return [s]  # must stay at the top of the file
        if isinstance(s, ast.If):
            s.test = self._test(s, "if", s.test)
            s.body = self._nested(s.lineno, s.body)
            s.orelse = self._nested(s.lineno, s.orelse)
            return [s]
        if isinstance(s, ast.While):
            inner = [ln for ln in _guard_lines(s) if ln != s.lineno]
            saved = self.guards
            self.guards = saved + inner  # each later check of the loop depends on the body's guarding ifs
            try:
                s.test = self._test(s, "while", s.test)
            finally:
                self.guards = saved
            s.body = self._nested(s.lineno, s.body)
            s.orelse = self._nested(s.lineno, s.orelse)
            return [s]
        if isinstance(s, ast.For):
            return self._for(s)
        if isinstance(s, ast.With):
            return self._with(s)
        if isinstance(s, ast.Try) or type(s).__name__ == "TryStar":
            return self._try(s)
        if type(s).__name__ == "Match":
            return self._match(s)
        if isinstance(s, ast.FunctionDef):
            return self._funcdef(s)
        if isinstance(s, ast.ClassDef):
            return self._classdef(s)
        return self._simple(s)

    def _for(self, s):
        head = _call("test", [ast.Constant(s.lineno), ast.Constant(s.iter.end_lineno),
                              ast.Constant("for"), self._guard_node()])
        inner = [ln for ln in _guard_lines(s) if ln != s.lineno]  # body ifs that may leave the loop
        guards = ast.Tuple([ast.Constant(g) for g in inner], ast.Load())
        watched = [ast.Tuple([ast.Constant(a.id), ast.Name(a.id, ast.Load())], ast.Load())
                   for a in _watched(s.iter)]
        s.iter = _call("loop", [head, ast.Constant(_root_label(s.iter)), self.visit(s.iter), guards,
                                ast.Tuple(watched, ast.Load())])
        binds = self._writes(_target_names(s.target))  # the item is written by the for event
        s.target = self.visit(s.target)
        self.guards.append(s.lineno)
        try:
            s.body = binds + self._block(s.body)
            s.orelse = self._block(s.orelse)
        finally:
            self.guards.pop()
        return [s]

    def _with(self, s):
        binds = []
        for item in s.items:
            item.context_expr = self.visit(item.context_expr)
            if item.optional_vars is not None:
                binds += self._writes(_target_names(item.optional_vars))
                item.optional_vars = self.visit(item.optional_vars)
        s.body = binds + self._block(s.body)
        return [self._begin(s, "other"), s]

    def _try(self, s):
        begin = self._begin(s, "other", is_test=True)
        s.body = self._nested(s.lineno, s.body)
        for h in s.handlers:
            if h.type is not None:
                h.type = self.visit(h.type)
            # the except block starts with a catch event, which reads the statement that raised
            catch = ast.Expr(_call("catch", [ast.Constant(h.lineno), self._guard_node()]))
            binds = self._writes([h.name]) if h.name else []
            h.body = [catch] + binds + self._nested(h.lineno, h.body)
        s.orelse = self._nested(s.lineno, s.orelse)
        s.finalbody = self._block(s.finalbody)  # finally always runs: not guarded by the try
        return [begin, s]

    def _match(self, s):
        begin = self._begin(s, "other", is_test=True)
        s.subject = self.visit(s.subject)
        for c in s.cases:
            names = [n for p in ast.walk(c.pattern) for n in _pattern_names(p)]
            if c.guard is not None:
                c.guard = self.visit(c.guard)
            c.body = self._writes(names) + self._nested(s.lineno, c.body)
        return [begin, s]

    def _funcdef(self, s):
        gen = _has_yield(s.body)
        begin = self._begin(s, "def")
        s.decorator_list = [self.visit(d) for d in s.decorator_list]
        # Defaults run in the enclosing scope. Annotations are left alone (they may be strings).
        s.args.defaults = [self.visit(d) for d in s.args.defaults]
        s.args.kw_defaults = [self.visit(d) if d is not None else None for d in s.args.kw_defaults]
        self.count += 1
        k = self.count
        tab = self._child(self.scopes[-1].tab, s.name, s.lineno)
        self.scopes.append(_Scope(tab, "func", k))
        saved, self.guards = self.guards, []  # guards do not cross a function boundary
        doc, body = _split_doc(s.body)
        try:
            inner = self._block(body) or [ast.Pass()]
        finally:
            self.guards = saved
        self.scopes.pop()
        var = f"_ws{k}"
        names = ast.Tuple([ast.Constant(n) for n in _param_names(s.args)], ast.Load())
        head = _assign(var, _call("enter", [ast.Constant(s.name), names, ast.Constant(s.lineno)]))
        # A generator's frame is pushed on each resume and parked on each yield, so it ends with gen_end
        end = _call("gen_end", [_var(var)]) if gen else _call("leave", [])
        s.body = doc + [head, ast.Try(body=inner, handlers=[], orelse=[], finalbody=[ast.Expr(end)])]
        return [begin, s] + self._writes([s.name])

    def _classdef(self, s):
        begin = self._begin(s, "other")
        s.decorator_list = [self.visit(d) for d in s.decorator_list]
        s.bases = [self.visit(b) for b in s.bases]
        s.keywords = [self.visit(k) for k in s.keywords]
        tab = self._child(self.scopes[-1].tab, s.name, s.lineno)
        self.count += 1  # a class body has its own key, so its names never meet the globals'
        self.scopes.append(_Scope(tab, "class", self.count))
        self.classes.append(s.name)
        doc, body = _split_doc(s.body)
        ckey = f"class{self.count}"
        s.body = doc + (self._block(body) or [ast.Pass()])
        self.classes.pop()
        self.scopes.pop()
        done = ast.Expr(_call("classdone", [ast.Constant(ckey), ast.Constant(s.lineno), _var(s.name)]))
        return [begin, s, done] + self._writes([s.name])

    def _simple(self, s):
        kind = _KIND.get(type(s), "other")
        begin = self._begin(s, kind)
        names = _written(s)
        mutated = [m for m in _mutated_roots(s) if m not in names]  # changed in place, binding kept
        pre = []
        if isinstance(s, ast.AugAssign) and isinstance(s.target, ast.Name):
            pre = [ast.Expr(self._rd(ast.Name(s.target.id, ast.Load())))]  # x += 1 also reads x
        if isinstance(s, ast.Return):
            value = self.visit(s.value) if s.value is not None else ast.Constant(None)
            s.value = _call("ret", [value])
        elif isinstance(s, ast.AnnAssign):
            s.target = self.visit(s.target)  # annotation is left alone
            if s.value is not None:
                s.value = self.visit(s.value)
        else:
            s = self.visit(s)
        after = []
        if isinstance(s, ast.AugAssign) and isinstance(s.target, ast.Name):
            # x += v on a list changes the list itself, so the list's state restarts at this statement
            after = [ast.Expr(_call("augdone", [_scope_arg(self._ref(s.target.id)),
                                                ast.Constant(s.target.id), _var(s.target.id)]))]
        writes = self._writes(names) + self._writes(mutated, mutate=True)
        return [begin] + pre + [s] + after + self._from_imports(s) + writes

    def _from_imports(self, s):
        """`from m import a`: the bound name records the last write of a in module m (Recorder.imported)."""
        if not isinstance(s, ast.ImportFrom) or s.level or not s.module:
            return []
        out = []
        for a in s.names:
            bound = a.asname or a.name
            ref = self._ref(bound)
            if a.name != "*" and ref is not None:
                out.append(ast.Expr(_call("imported", [_scope_arg(ref), ast.Constant(bound),
                                                       ast.Constant(f"mod:{s.module}"), _var(bound)])))
        return out


def _instrument(source, gkey="0"):
    tree = ast.parse(source, "<whence>")
    rw = _Rewriter(source, gkey)
    doc, body = _split_doc(tree.body)
    tree.body = doc + rw._block(body)
    return ast.fix_missing_locations(tree)


def _user_line(exc):
    """Line in the user's code where the exception was raised (innermost frame of the program)."""
    line = None
    tb = exc.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == "<whence>":
            line = tb.tb_lineno
        tb = tb.tb_next
    return line


def trace(source, stdin="", max_events=20000):
    out = {"ok": False, "truncated": False, "error": None, "stdout": [],
           "executed_lines": [], "events": []}
    try:
        code = compile(_instrument(source), "<whence>", "exec", dont_inherit=True)
    except SyntaxError as e:
        out["error"] = {"type": type(e).__name__, "message": e.msg, "line": e.lineno, "event": None}
        return out

    rec = Recorder(max_events)
    namespace = {"__name__": "__main__", "_W_": rec, "__builtins__": builtins.__dict__}
    real_stdout, real_stdin = sys.stdout, sys.stdin
    sys.stdout = _Out(rec)
    sys.stdin = io.StringIO(stdin)  # the native input() reads from it
    error = None
    try:
        exec(code, namespace)
    except _Stop:
        pass
    except SystemExit as exc:  # sys.exit() or sys.exit(0) is a normal end; a non-zero code is an error
        if exc.code not in (None, 0):
            error = exc
    except BaseException as exc:  # the program's own error: recorded, not re-raised
        error = exc
    finally:
        sys.stdout, sys.stdin = real_stdout, real_stdin

    if error is not None:
        line = _user_line(error)
        event = rec.begun
        if line is not None:
            # the latest event on that line is the statement that raised
            for e in reversed(rec.events):
                if e["line"] == line:
                    event = e["id"]
                    break
        try:
            message = str(error)
        except Exception:
            message = ""
        if line is None and event is not None:
            line = rec.events[event]["line"]
        out["error"] = {"type": type(error).__name__, "message": message, "line": line, "event": event}

    out["truncated"] = rec.truncated
    out["events"] = rec.events
    out["stdout"] = rec.stdout
    out["executed_lines"] = sorted({e["line"] for e in rec.events})
    out["ok"] = error is None and not rec.truncated
    return out


# --- questions about a trace ---

def _causes(events, eid):
    """Direct causes of one event, as (cause id, edge) pairs. An edge runs from cause to effect."""
    ev = events[eid]
    out = []
    for r in ev["reads"]:
        if r["from"] is not None:
            out.append((r["from"], {"from": r["from"], "to": eid, "name": r["name"],
                                    "value": r["value"], "type": "data"}))
    if ev["control"] is not None:
        out.append((ev["control"], {"from": ev["control"], "to": eid, "name": None,
                                    "value": None, "type": "control"}))
    if ev["call"] is not None:
        out.append((ev["call"], {"from": ev["call"], "to": eid, "name": None,
                                 "value": None, "type": "call"}))
    return out


def argument_reads(ev, name):
    """For a question about the call result `name` ("f()"): the reads that were that call's arguments.

    Reads are in the order they ran, so the arguments of f(x) sit between the read of f and the read of
    f(). A parameter gets its value from the calling line; when that line is the one being asked about,
    these reads are how the thread gets past it. Without them `print(f(x))` would lose the line that set x.
    """
    reads = ev["reads"]
    out = []
    for end, r in enumerate(reads):
        if r["name"] != name or not name.endswith("()"):
            continue
        func = [i for i in range(end) if reads[i]["name"] == name[:-2]]
        out += [a for a in reads[func[-1] + 1 if func else 0:end] if a["from"] is not None and a not in out]
    return out


def why(trace, event, name=None):
    """Backward closure from an event. With a name, start only from that read of the event."""
    events = trace["events"]
    if name is None:
        starts = _causes(events, event)
    else:
        starts = [c for c in _causes(events, event) if c[1]["type"] == "data" and c[1]["name"] == name]
    seen, returned = {event}, False
    edges, edge_keys = [], set()  # a set keeps the closure linear in the number of edges

    def add(edge):
        key = (edge["from"], edge["to"], edge["name"], edge["type"])
        if key not in edge_keys:
            edge_keys.add(key)
            edges.append(edge)

    todo = []
    for src, edge in starts:
        add(edge)
        if src not in seen:
            seen.add(src)
            todo.append(src)
    while todo:
        cur = todo.pop()
        for src, edge in _causes(events, cur):
            add(edge)
            if src not in seen:
                seen.add(src)
                todo.append(src)
            elif src == event and name is not None and edge["type"] == "data" and not returned:
                returned = True  # a parameter came from the line asked about: go on through its arguments
                for r in argument_reads(events[event], name):
                    add({"from": r["from"], "to": event, "name": r["name"], "value": r["value"], "type": "data"})
                    if r["from"] not in seen:
                        seen.add(r["from"])
                        todo.append(r["from"])
    ids = sorted(seen)
    return {"events": ids, "lines": sorted({events[i]["line"] for i in ids}), "edges": edges}


def _locate(tree, line):
    """The statement that starts on `line`, with its enclosing statements (outermost first)."""
    def walk(node, chain):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.stmt) and child.lineno == line:
                return child, chain
            nxt = chain + [child] if isinstance(child, ast.stmt) else chain
            found = walk(child, nxt)
            if found:
                return found
        return None
    return walk(tree, [])


_TEST_KIND = {ast.If: "if", ast.While: "while", ast.For: "for"}


def _caught_before(events, try_node, line):
    """Event of the statement whose exception stopped this try block, if a handler caught it."""
    handler_lines = {h.lineno for h in try_node.handlers}
    for e in reversed(events):  # the latest catch is the one that stopped the block
        if e["line"] in handler_lines:
            for r in e["reads"]:
                if r["name"] == "exception" and r["from"] is not None and events[r["from"]]["line"] < line:
                    return r["from"]
    return None


def _with_stop(events, with_node, line, func):
    """The statement inside a with block that stopped it before line. A raise there was suppressed by
    the block's context manager (the run went on past it), so that raise is the cause."""
    inside = [e for e in events if with_node.lineno < e["line"] < line and e["func"] == func]
    if not inside:
        return None
    raises = [e for e in inside if e["kind"] == "raise"]
    if raises:  # neutral wording: an outer try may have caught this exception instead
        e = raises[-1]
        return {"reason": f"the exception on line {e['line']} ended the with block on line "
                          f"{with_node.lineno}, so line {line} was skipped", "event": e["id"]}
    e = inside[-1]
    return {"reason": f"the with block on line {with_node.lineno} stopped after line {e['line']}, "
                      f"so line {line} was skipped", "event": e["id"]}


def why_not(source, trace, line):
    """Why a line never ran: a test went the other way, an earlier return/break/exception, or no call."""
    events = trace["events"]
    ran = [e["id"] for e in events if e["line"] == line]
    if ran:
        return {"reason": f"line {line} ran", "event": ran[0]}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {"reason": "the source does not parse", "event": None}
    found = _locate(tree, line)
    if found is None:
        return {"reason": f"no statement starts on line {line}", "event": None}
    stmt, ancestors = found
    funcs = [a for a in ancestors if isinstance(a, ast.FunctionDef)]
    func = funcs[-1].name if funcs else "<module>"
    if func != "<module>" and not any(e["func"] == func for e in events):
        return {"reason": f"function {func} was never called", "event": None}

    parent = ancestors[-1] if ancestors else None
    if isinstance(parent, ast.stmt) and type(parent) not in _TEST_KIND and \
            not isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and \
            not any(e["line"] == parent.lineno for e in events):
        return why_not(source, trace, parent.lineno)  # the statement around it never ran, so neither did this
    if isinstance(parent, ast.Try) and any(stmt is s for s in parent.body):
        raised = _caught_before(events, parent, line)
        if raised is not None:
            return {"reason": f"the exception on line {events[raised]['line']} was caught, "
                              f"so line {line} was skipped", "event": raised}
    if type(parent) in _TEST_KIND:
        in_body = any(stmt is s for s in parent.body)
        kind = _TEST_KIND[type(parent)]
        tests = [e for e in events if e["line"] == parent.lineno and e["kind"] == kind]
        if not tests:
            return why_not(source, trace, parent.lineno)  # the enclosing test never ran
        last = tests[-1]
        if isinstance(parent, ast.For):
            if in_body and not any(t["taken"] for t in tests):
                return {"reason": f"the loop on line {parent.lineno} had no items, so line {line} did not run",
                        "event": last["id"]}
        elif last["taken"] is not None and last["taken"] != in_body:
            word = "true" if last["taken"] else "false"
            where = "the if-branch" if in_body else "the else-branch"
            if isinstance(parent, ast.While):
                where = "the loop body" if in_body else "the else-branch"
            return {"reason": f"the test on line {parent.lineno} was {word}, so {where} did not run",
                    "event": last["id"]}

    returns = [e for e in events if e["func"] == func and e["kind"] == "return" and e["line"] < line]
    if returns:
        return {"reason": f"the return on line {returns[0]['line']} ran first, so line {line} was skipped",
                "event": returns[0]["id"]}
    lines = source.splitlines()
    jumps = [e for e in events if e["func"] == func and e["line"] < line
             and lines[e["line"] - 1].lstrip().startswith(("break", "continue"))]
    if jumps:
        return {"reason": f"the break/continue on line {jumps[0]['line']} ran first, so line {line} was skipped",
                "event": jumps[0]["id"]}
    err = trace.get("error")
    if err and err.get("event") is not None and events[err["event"]]["func"] == func \
            and (err.get("line") or 0) < line:
        return {"reason": f"an exception on line {err['line']} stopped the run first", "event": err["event"]}
    if isinstance(parent, ast.With) and any(stmt is s for s in parent.body):
        stop = _with_stop(events, parent, line, func)
        if stop is not None:
            return stop
    return {"reason": f"line {line} never ran", "event": None}


_CODE_VALUES = ("<function", "<built-in", "<module", "<class", "<bound")


def _describe(ev, name=None):
    writes = [w for w in ev["writes"] if name is None or w["name"] == name]
    # reads of functions and modules are part of the graph, but not worth a line of prose
    reads = [r for r in ev["reads"] if (name is None or r["name"] == name)
             and not r["value"].startswith(_CODE_VALUES)]
    if writes:
        head = "; ".join(f"{w['name']} became {w['value']} here" for w in writes)
    elif ev["kind"] in ("if", "while"):
        head = f"line {ev['line']} test was {'true' if ev['taken'] else 'false'}"
    elif ev["kind"] == "for":
        head = f"loop on line {ev['line']} {'took an item' if ev['taken'] else 'had no more items'}"
    else:
        head = f"line {ev['line']} ran"
    shown = list(dict.fromkeys(f"{r['name']} ({r['value']})" for r in reads))
    if shown:
        head += " from " + " and ".join(shown)
    return head


def explain(trace, event, name=None):
    """Short plain-English steps, nearest cause first (breadth-first over the slice)."""
    events = trace["events"]
    steps = []
    seen, returned = {event}, False
    queue = deque([event])
    while queue:
        eid = queue.popleft()
        ev = events[eid]
        only = name if eid == event else None
        steps.append({"event": eid, "line": ev["line"], "text": _describe(ev, only)})
        causes = _causes(events, eid)
        if only is not None:
            causes = [c for c in causes if c[1]["type"] == "data" and c[1]["name"] == only]
        for src, edge in causes:
            if src == event and name is not None and edge["type"] == "data" and not returned:
                returned = True  # as in why(): on through the arguments of the call asked about
                new = [r["from"] for r in argument_reads(events[event], name)]
            else:
                new = [src]
            for i in new:
                if i not in seen:
                    seen.add(i)
                    queue.append(i)
    return steps
