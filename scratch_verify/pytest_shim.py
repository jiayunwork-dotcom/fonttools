"""Minimal pytest shim to run plain fontTools test modules without pytest."""
import contextlib
import inspect
import pathlib
import sys
import tempfile
import types


class SkipTest(Exception):
    pass


class Raises:
    def __init__(self, exc, match=None):
        self.exc = exc
        self.match = match
        self.value = None

    def __enter__(self):
        return self

    def __exit__(self, etype, evalue, tb):
        if etype is None:
            raise AssertionError("expected %s" % self.exc.__name__)
        if not issubclass(etype, self.exc):
            return False
        if self.match is not None and self.match not in str(evalue):
            raise AssertionError("pattern %r not in %r" % (self.match, str(evalue)))
        self.value = evalue
        return True


class Mark:
    def __init__(self, name, *args, **kwargs):
        self.name = name
        self.args = args
        self.kwargs = kwargs


class MarkDecorator:
    def __init__(self, mark):
        self.mark = mark

    def __call__(self, func):
        func.pytest_marks = getattr(func, "pytest_marks", []) + [self.mark]
        return func


def fixture(*args, **kwargs):
    params = kwargs.get("params")

    def deco(func):
        func.pytest_fixture = True
        func.pytest_params = params
        return func

    if args and callable(args[0]):
        return deco(args[0])
    return deco


def raises(exc, match=None):
    return Raises(exc, match)


def skip(msg=""):
    raise SkipTest(msg)


def _parametrize(*args, **kwargs):
    return MarkDecorator(Mark("parametrize", *args, **kwargs))


def _skipif(condition, *args, **kwargs):
    return MarkDecorator(Mark("skipif", condition, *args, **kwargs))


def _skip(*args, **kwargs):
    return MarkDecorator(Mark("skip", *args, **kwargs))


mark = types.SimpleNamespace(
    parametrize=_parametrize, skipif=_skipif, skip=_skip,
    xfail=MarkDecorator(Mark("xfail")),
)


def _expand(func):
    """Yield (suffix, kwargs) for each parametrize combination."""
    marks = getattr(func, "pytest_marks", [])
    combos = [({}, "")]
    for m in marks:
        if m.name != "parametrize":
            continue
        names, values = m.args[0], m.args[1]
        if isinstance(names, str):
            names = [n.strip() for n in names.split(",") if n.strip()]
        new_combos = []
        for base_kw, base_suffix in combos:
            for val in values:
                if not isinstance(val, tuple):
                    val = (val,)
                kw = dict(base_kw)
                kw.update(dict(zip(names, val)))
                suffix = base_suffix + "-" + "-".join(str(v) for v in val)
                new_combos.append((kw, suffix))
        combos = new_combos
    return combos


def _call_fixture(ffunc):
    sig = inspect.signature(ffunc)
    kw = {}
    if "tmp_path" in sig.parameters:
        kw["tmp_path"] = pathlib.Path(tempfile.mkdtemp())
    value = ffunc(**kw) if kw else ffunc()
    if inspect.isgenerator(value):
        value = next(value)
    return value


def main(module_name):
    mod = sys.modules[module_name]
    fixtures = {
        name: obj
        for name, obj in vars(mod).items()
        if inspect.isfunction(obj) and getattr(obj, "pytest_fixture", False)
    }
    tests = []
    for name, obj in list(vars(mod).items()):
        if inspect.isfunction(obj) and name.startswith("test_"):
            tests.append((name, None, obj))
        elif inspect.isclass(obj) and (name.startswith("Test") or name.endswith("Test")):
            for mname, mobj in vars(obj).items():
                if callable(mobj) and mname.startswith("test_"):
                    tests.append((name + "." + mname, obj, mobj))

    passed = failed = skipped = 0
    failures = []
    for tname, cls, func in tests:
        marks = getattr(func, "pytest_marks", [])
        if any(m.name == "skip" for m in marks):
            skipped += 1
            continue
        if any(m.name == "skipif" and m.args[0] for m in marks):
            skipped += 1
            continue
        sig = inspect.signature(func)
        # names supplied directly via @pytest.mark.parametrize take precedence
        # and must not be filled again by a same-named fixture
        parametrized_names = set()
        for m in getattr(func, "pytest_marks", []):
            if m.name == "parametrize":
                names = m.args[0]
                if isinstance(names, str):
                    names = [n.strip() for n in names.split(",") if n.strip()]
                parametrized_names.update(names)
        param_fixtures = [
            (fname, ffunc)
            for fname, ffunc in fixtures.items()
            if (
                fname in sig.parameters
                and ffunc.pytest_params is not None
                and fname not in parametrized_names
            )
        ]
        for extra_kw, suffix in _expand(func):
            try:
                base_kw = dict(extra_kw)
                if "tmp_path" in sig.parameters:
                    base_kw["tmp_path"] = pathlib.Path(tempfile.mkdtemp())
                for fname, ffunc in fixtures.items():
                    if (
                        fname in sig.parameters
                        and fname not in base_kw
                        and ffunc.pytest_params is None
                    ):
                        base_kw[fname] = _call_fixture(ffunc)

                def recurse(idx, kw):
                    if idx == len(param_fixtures):
                        if cls is not None:
                            instance = cls()
                            func(instance, **kw)
                        else:
                            func(**kw)
                        return 1
                    fname, ffunc = param_fixtures[idx]
                    count = 0
                    for param in ffunc.pytest_params:
                        kw2 = dict(kw)
                        request = types.SimpleNamespace(param=param)
                        kw2[fname] = ffunc(request)
                        count += recurse(idx + 1, kw2)
                    return count

                passed += recurse(0, base_kw)
            except SkipTest:
                skipped += 1
            except Exception:
                failed += 1
                import traceback

                failures.append((tname + suffix, traceback.format_exc()))
                # a parametrized case failed; do not let later parameters mask it
                break
    print("%d passed, %d failed, %d skipped" % (passed, failed, skipped))
    for name, tb in failures:
        print("FAIL:", name)
        print(tb)
    return 1 if failed else 0
