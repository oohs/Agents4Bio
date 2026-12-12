"""Stage-1 strict Python AST hygiene linter for contributor adapters.
NOTE: Static AST linting is syntax/hygiene checking only and cannot be complete against
dynamic Python dispatch; the isolated container (--containall --network=none) is the
security boundary. Untrusted contributor adapters MUST always run inside the container,
never bare on a host/login node.
"""

from __future__ import annotations

import ast
from pathlib import Path
import string

ALLOWED_IMPORTS = {
    "math",
    "json",
    "re",
    "numpy",
    "numpy.linalg",
    "numpy.fft",
    "numpy.random",
    "numpy.ma",
    "scipy",
    "scipy.stats",
    "scipy.sparse",
    "scipy.linalg",
    "scipy.spatial",
    "scipy.signal",
    "scipy.special",
    "scipy.optimize",
    "scipy.interpolate",
    "pandas",
    "pandas.api",
    "pandas.api.types",
    "a4b",
    "a4b.sdk",
}
ALLOWED_TOP_IMPORTS = {mod.split(".")[0] for mod in ALLOWED_IMPORTS}

PACKAGE_ALLOWED_SUBMODULES = {
    "pandas.api": {"types"},
}

PACKAGE_DISALLOWED_SUBMODULES = {
    "numpy": {
        "ctypeslib", "f2py", "testing", "distutils", "core", "lib", "compat",
        "matlib", "matrixlib", "polynomial", "test", "dtypes", "exceptions",
        "typing", "rec", "char", "strings", "emath", "version",
    },
    "numpy.ma": {
        "core", "extras", "mrecords", "timer_comparison", "bench",
    },
    "numpy.random": {
        "bit_generator", "mtrand", "c_distributions",
    },
    "scipy": {
        "cluster", "constants", "datasets", "differentiate", "fft", "fftpack",
        "integrate", "io", "misc", "ndimage", "odr", "test",
    },
    "scipy.linalg": {
        "interpolative", "blas", "lapack", "cython_blas", "cython_lapack",
    },
    "scipy.signal": {
        "spline",
    },
    "pandas": {
        "io", "core", "compat", "util", "testing", "plotting", "tseries",
        "offsets", "arrays", "errors", "test",
    },
    "pandas.api": {
        "typing", "extensions", "indexers", "interchange",
    },
    "json": {
        "decoder", "encoder", "scanner",
    },
}

ALLOWED_SDK_EXPORTS = {
    "read_tsv",
    "read_csv",
    "read_excel",
    "read_10x_mtx_pseudobulk",
    "read_10x_h5_pseudobulk",
    "read_10x_mtx_sparse",
    "read_10x_h5_sparse",
    "estimate_10x_memory_mb",
    "coerce_numeric",
    "map_features",
    "pseudobulk",
    "expand_survival_event_table",
    "survival_matrix",
}

FORBIDDEN_CALLS = {
    "eval",
    "exec",
    "compile",
    "__import__",
    "open",
    "input",
    "breakpoint",
    "globals",
    "locals",
    "vars",
    "dir",
    "getattr",
    "setattr",
    "delattr",
    "hasattr",
    "type",
    "object",
    "super",
    "memoryview",
    "classmethod",
    "staticmethod",
    "property",
}
FORBIDDEN_NAMES = FORBIDDEN_CALLS | {
    "__builtins__",
    "__loader__",
    "__spec__",
    "__package__",
    "__cached__",
    "__file__",
    "__doc__",
    "__annotations__",
    "__name__",
}

FORBIDDEN_STDLIB_MODULES = {
    "os", "sys", "builtins", "inspect", "operator", "importlib", "ctypes",
    "subprocess", "pathlib", "shutil", "io", "pickle", "marshal", "gc",
    "traceback", "warnings", "dataclasses", "sysconfig", "pkgutil", "runpy",
    "code", "codeop", "compileall", "dis", "ast", "tokenize", "token",
    "linecache", "pickletools", "cPickle", "posix", "nt", "posixpath",
    "ntpath", "genericpath", "stat", "st", "bdb", "pdb", "faulthandler",
    "resource", "signal", "mmap", "fcntl", "pty", "termios", "tty",
    "threading", "multiprocessing", "concurrent", "venv", "ensurepip", "site",
    "codecs", "functools", "copyreg", "enum", "contextlib", "weakref", "abc",
    "itertools", "collections", "argparse", "fileinput", "platform", "pprint",
    "textwrap", "unicodedata", "uuid", "tempfile", "glob", "fnmatch",
    "sqlite3", "socket", "ssl", "http", "urllib", "ftplib", "bz2", "lzma",
    "gzip", "tarfile", "zipfile", "csv", "charset_normalizer", "pytz",
    "zoneinfo", "numexpr", "pyarrow", "typing", "decimal", "numbers", "struct",
    "datetime",
    "jinja2",
    "matplotlib",
    # Internal module aliases exposed by numpy/pandas
    "pkl", "pa", "pc", "ne",
}
FORBIDDEN_SUBMODULE_ATTRS = {
    "np", "pd", "numpy", "pandas", "scipy",
    "ctypeslib", "f2py", "testing", "distutils", "core", "lib", "compat",
    "matlib", "matrixlib", "defmatrix", "polynomial", "test", "exceptions",
    "rec", "char", "strings", "emath",
    "cluster", "constants", "datasets", "differentiate", "fftpack",
    "integrate", "misc", "ndimage", "odr",
    "util", "plotting", "tseries", "offsets", "arrays", "errors",
    "extras", "mrecords", "timer_comparison", "bench",
    "bit_generator", "mtrand", "c_distributions",
    "interpolative", "blas", "lapack", "cython_blas", "cython_lapack", "spline",
    "extensions", "indexers", "interchange", "decoder", "encoder", "scanner",
}
FORBIDDEN_MODULE_ATTRS = FORBIDDEN_STDLIB_MODULES | FORBIDDEN_SUBMODULE_ATTRS

ALLOWED_TO_ATTRS = frozenset({"to_numpy", "to_list", "to_frame", "to_dict", "to_series"})
FORBIDDEN_IO_ATTR_PREFIXES = ("read_", "to_", "from_", "load", "save", "write_")
FORBIDDEN_IO_ATTR_EXACT = {
    "open", "memmap", "genfromtxt", "loadtxt", "fromfile", "frombuffer", "fromregex",
    "DataSource", "dump", "dumps", "tofile", "load", "loads",
    "save", "savetxt", "savez", "savez_compressed",
    "system", "popen", "spawn", "fork", "Path", "eval", "query",
    "read", "write", "writelines",
    "ExcelFile", "ExcelWriter", "HDFStore", "TextFileReader", "get_handle",
    "StataReader", "JsonReader", "SASReader", "XportReader", "SAS7BDATReader",
    "mmread", "mmwrite", "mminfo", "readsav", "netcdf_file", "wavfile",
    "hb_read", "hb_write", "FortranFile", "whosmat", "arff",
    "attrgetter", "methodcaller", "itemgetter",
    "ctypes", "ctypeslib", "f2py", "distutils", "testing", "LowLevelCallable",
    "io", "datasets", "misc", "lib", "core", "compat", "util",
    "codecs", "functools", "copyreg", "enum",
    "show_config", "show_runtime", "show_versions", "format_map",
    "style", "Styler", "env", "environment", "environment_class",
    "template_class", "template_html", "template_html_style",
    "template_html_table", "template_latex", "template_string",
    "compile_expression", "compile_templates", "render", "overlay",
    "jinja2",
    "matplotlib", "plot", "hist", "boxplot", "PlotAccessor",
    "options", "set_option", "get_option", "reset_option",
    "describe_option", "option_context",
    "print_figure", "print_png", "print_pdf", "print_svg", "print_svgz",
    "print_eps", "print_ps", "print_pgf", "print_jpeg", "print_jpg",
    "print_tif", "print_tiff", "print_webp", "print_gif", "print_avif",
    "print_raw", "print_rgba", "FontProperties", "set_file",
}
FORBIDDEN_REFLECTION_ATTR_PREFIXES = ("gi_", "cr_", "ag_")
FORBIDDEN_REFLECTION_ATTR_EXACT = {
    "f_back",
    "f_builtins",
    "f_code",
    "f_globals",
    "f_lasti",
    "f_lineno",
    "f_locals",
    "f_trace",
    "f_trace_lines",
    "f_trace_opcodes",
    "tb_frame",
    "tb_lasti",
    "tb_lineno",
    "tb_next",
}
ALLOWED_SDK_READERS = {
    "read_tsv",
    "read_csv",
    "read_excel",
    "read_10x_mtx_pseudobulk",
    "read_10x_h5_pseudobulk",
    "read_10x_mtx_sparse",
    "read_10x_h5_sparse",
}

DISPATCH_METHODS = frozenset({"apply", "agg", "aggregate", "transform", "map", "applymap", "pipe"})
ALLOWED_REDUCER_STRINGS = frozenset({
    "sum",
    "mean",
    "median",
    "min",
    "max",
    "std",
    "var",
    "count",
    "nunique",
    "size",
    "first",
    "last",
    "prod",
    "any",
    "all",
})

_FORMATTER = string.Formatter()


def _is_forbidden_identifier(name: str) -> bool:
    return name in FORBIDDEN_NAMES or name.startswith("__")


def _is_safe_literal_format_call(call_node: ast.Call) -> bool:
    """Allow `.format(...)` only on a string literal without attribute/subscript traversal."""
    func = call_node.func
    if not isinstance(func, ast.Attribute) or func.attr != "format":
        return False
    if not isinstance(func.value, ast.Constant) or not isinstance(func.value.value, str):
        return False
    try:
        parsed = list(_FORMATTER.parse(func.value.value))
    except ValueError:
        return False
    for _, field_name, format_spec, _ in parsed:
        if field_name is not None and any(ch in field_name for ch in ".[]{}"):
            return False
        if format_spec and any(ch in format_spec for ch in "{}"):
            return False
    return True


def _bound_identifier_names(node: ast.AST) -> list[str]:
    """Return non-ast.Name identifiers bound or declared by AST statements/patterns."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.arg):
        return [node.arg]
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return list(node.names)
    if isinstance(node, ast.ExceptHandler) and node.name:
        return [node.name]
    if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
        return [node.name]
    if isinstance(node, ast.MatchMapping) and node.rest:
        return [node.rest]
    type_param_cls = tuple(
        cls
        for cls in (
            getattr(ast, "TypeVar", None),
            getattr(ast, "ParamSpec", None),
            getattr(ast, "TypeVarTuple", None),
        )
        if cls is not None
    )
    if type_param_cls and isinstance(node, type_param_cls):
        return [node.name]
    return []


def _is_allowed_special_attr(node: ast.Attribute, package_aliases: dict[str, set[str]]) -> bool:
    """Allow `.types` only on `pandas.api` and `.compile` only on `re`."""
    if node.attr == "types":
        return (
            (isinstance(node.value, ast.Attribute) and node.value.attr == "api")
            or (isinstance(node.value, ast.Name) and node.value.id in package_aliases["pandas.api"])
        )
    if node.attr == "compile":
        return isinstance(node.value, ast.Name) and node.value.id in package_aliases["re"]
    return False


def _is_disallowed_pkg_attr(node: ast.Attribute, package_aliases: dict[str, set[str]]) -> bool:
    """Check package-specific disallowed submodules on imported package aliases."""
    if not isinstance(node.value, ast.Name):
        return False
    for pkg in ("numpy", "scipy", "pandas"):
        if node.value.id in package_aliases[pkg] and node.attr in PACKAGE_DISALLOWED_SUBMODULES.get(pkg, set()):
            return True
    return False


def _is_forbidden_attr_or_call(node: ast.Attribute, package_aliases: dict[str, set[str]]) -> bool:
    """Return True if an attribute access or call violates IO, module, or builtin guards."""
    attr = node.attr
    if attr.startswith(FORBIDDEN_IO_ATTR_PREFIXES) and attr not in ALLOWED_TO_ATTRS:
        return True
    if attr in FORBIDDEN_IO_ATTR_EXACT or attr in FORBIDDEN_MODULE_ATTRS:
        return True
    if (attr in FORBIDDEN_NAMES or attr == "types") and not _is_allowed_special_attr(node, package_aliases):
        return True
    return _is_disallowed_pkg_attr(node, package_aliases)


def _attr_root_name(node: ast.Attribute) -> str | None:
    """Return the root Name id of an attribute chain, or None if not rooted at a Name."""
    cur: ast.AST = node.value
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None


def _is_allowed_scipy_transform_attr(node: ast.Attribute, package_aliases: dict[str, set[str]]) -> bool:
    """Allow bare `scipy.spatial.transform` submodule references on un-reassigned module aliases."""
    if node.attr != "transform":
        return False
    if isinstance(node.value, ast.Name) and node.value.id in package_aliases["scipy.spatial"]:
        return True
    return (
        isinstance(node.value, ast.Attribute)
        and node.value.attr == "spatial"
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id in package_aliases["scipy"]
    )


def _is_package_attr_chain(
    expr: ast.AST,
    safe_pkg_roots: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str] | None = None,
) -> bool:
    """Return True if expr is a dotted attribute chain rooted at an allowed package or sdk export."""
    if not isinstance(expr, ast.Attribute):
        return False
    cur: ast.AST = expr
    depth = 0
    while isinstance(cur, ast.Attribute):
        if mutated_attrs and cur.attr in mutated_attrs:
            return False
        depth += 1
        cur = cur.value
    if not isinstance(cur, ast.Name):
        return False
    if cur.id in sdk_aliases:
        return depth == 1 and expr.attr in ALLOWED_SDK_EXPORTS
    return cur.id in safe_pkg_roots


def _is_safe_callable_expr(
    expr: ast.AST,
    safe_def_names: set[str],
    safe_pkg_roots: set[str],
    safe_import_callables: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str],
) -> bool:
    """Allow only lambdas, non-reassigned local defs/imports, or allowed package attribute chains."""
    if isinstance(expr, ast.Lambda):
        return True
    if isinstance(expr, ast.Name):
        return not _is_forbidden_identifier(expr.id) and expr.id in (safe_def_names | safe_import_callables)
    if isinstance(expr, ast.Attribute):
        return _is_package_attr_chain(expr, safe_pkg_roots, sdk_aliases, mutated_attrs)
    return False


def _is_safe_reducer_or_callable(
    expr: ast.AST,
    safe_def_names: set[str],
    safe_pkg_roots: set[str],
    safe_import_callables: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str],
) -> bool:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value in ALLOWED_REDUCER_STRINGS
    return _is_safe_callable_expr(expr, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs)


def _is_safe_reducer_list(
    expr: ast.AST,
    safe_def_names: set[str],
    safe_pkg_roots: set[str],
    safe_import_callables: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str],
) -> bool:
    return (
        isinstance(expr, ast.List)
        and bool(expr.elts)
        and all(
            not isinstance(elt, ast.Starred)
            and _is_safe_reducer_or_callable(
                elt, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
            )
            for elt in expr.elts
        )
    )


def _is_safe_dict_key(expr: ast.AST | None) -> bool:
    if isinstance(expr, ast.Constant):
        return isinstance(expr.value, (str, int)) and not isinstance(expr.value, bool)
    if isinstance(expr, ast.Tuple) and expr.elts:
        return all(isinstance(e, ast.Constant) and isinstance(e.value, (str, int)) and not isinstance(e.value, bool) for e in expr.elts)
    return False


def _is_safe_agg_or_apply_arg(
    expr: ast.AST,
    safe_def_names: set[str],
    safe_pkg_roots: set[str],
    safe_import_callables: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str],
) -> bool:
    if _is_safe_reducer_or_callable(
        expr, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
    ):
        return True
    if _is_safe_reducer_list(
        expr, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
    ):
        return True
    if isinstance(expr, ast.Dict) and expr.keys:
        for key, val in zip(expr.keys, expr.values):
            if not _is_safe_dict_key(key):
                return False
            if not (
                _is_safe_reducer_or_callable(
                    val, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
                )
                or _is_safe_reducer_list(
                    val, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
                )
            ):
                return False
        return True
    return False


def _is_safe_map_arg(
    expr: ast.AST,
    safe_pkg_roots: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str],
) -> bool:
    """Allow callable expressions, mapping Names (e.g. sdk.map_features dicts), or literal dicts on `.map()`."""
    if isinstance(expr, ast.Lambda):
        return True
    if isinstance(expr, ast.Name):
        return not _is_forbidden_identifier(expr.id)
    if isinstance(expr, ast.Dict):
        return all(key is not None for key in expr.keys)
    if isinstance(expr, ast.Attribute):
        return _is_package_attr_chain(expr, safe_pkg_roots, sdk_aliases, mutated_attrs)
    return False


def _is_safe_pipe_arg(
    expr: ast.AST,
    safe_def_names: set[str],
    safe_pkg_roots: set[str],
    safe_import_callables: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str],
) -> bool:
    if _is_safe_callable_expr(
        expr, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
    ):
        return True
    if isinstance(expr, ast.Tuple) and len(expr.elts) == 2:
        fn_node, target_kw = expr.elts
        return (
            _is_safe_callable_expr(
                fn_node, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
            )
            and isinstance(target_kw, ast.Constant)
            and isinstance(target_kw.value, str)
        )
    return False


def _check_dispatch_call(
    node: ast.Call,
    safe_def_names: set[str],
    safe_pkg_roots: set[str],
    safe_import_callables: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str],
) -> str | None:
    """Validate callable/reducer argument for apply/agg/aggregate/transform/map/applymap/pipe."""
    assert isinstance(node.func, ast.Attribute)
    attr = node.func.attr
    if _is_package_attr_chain(node.func, safe_pkg_roots, sdk_aliases):
        return f"Line {node.lineno}: Disallowed unbound package dispatch call '.{attr}()'"
    if any(isinstance(arg, ast.Starred) for arg in node.args) or any(kw.arg is None for kw in node.keywords):
        return f"Line {node.lineno}: Disallowed starred or **kwargs unpacking in '.{attr}()'"

    kw_names = ("arg", "func") if attr == "map" else ("func",)
    func_kws = [kw for kw in node.keywords if kw.arg in kw_names]
    if len(func_kws) > 1 or (node.args and func_kws):
        return f"Line {node.lineno}: Ambiguous callable/func argument in '.{attr}()'"

    if node.args:
        target = node.args[0]
    elif func_kws:
        target = func_kws[0].value
    elif attr in {"agg", "aggregate"} and node.keywords:
        named_kws = [kw for kw in node.keywords if kw.arg != "axis"]
        if named_kws and all(
            isinstance(kw.value, ast.Tuple)
            and len(kw.value.elts) == 2
            and _is_safe_dict_key(kw.value.elts[0])
            and _is_safe_reducer_or_callable(
                kw.value.elts[1], safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
            )
            for kw in named_kws
        ):
            return None
        return f"Line {node.lineno}: Disallowed keyword aggregation in '.{attr}()'; use explicit safe reducers or callables"
    else:
        return f"Line {node.lineno}: Missing callable/func argument in '.{attr}()'"

    if attr in {"apply", "agg", "aggregate", "transform"}:
        ok = _is_safe_agg_or_apply_arg(
            target, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
        )
    elif attr == "applymap":
        ok = _is_safe_callable_expr(
            target, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
        )
    elif attr == "pipe":
        ok = _is_safe_pipe_arg(
            target, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
        )
    else:
        ok = _is_safe_map_arg(target, safe_pkg_roots, sdk_aliases, mutated_attrs)

    if not ok:
        return (
            f"Line {node.lineno}: Disallowed dynamic or string-name dispatch in '.{attr}()'; "
            "use a lambda, local def, allowed package callable, or safe literal reducer"
        )
    return None


def lint_adapter_ast(code_or_path: str | Path) -> list[str]:
    """Return a list of AST hygiene violations in an adapter Python file."""
    if isinstance(code_or_path, Path):
        source = code_or_path.read_text(encoding="utf-8")
    else:
        source = code_or_path

    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"SyntaxError at line {exc.lineno}: {exc.msg}"]

    errors: list[str] = []
    has_load_dataset = False
    sdk_aliases: set[str] = set()
    direct_sdk_readers: set[str] = set()
    allowed_import_roots: set[str] = set()
    allowed_import_callables: set[str] = set()
    import_bind_counts: dict[str, int] = {}
    local_def_names: set[str] = set()
    reassigned_names: set[str] = set()
    package_aliases: dict[str, set[str]] = {
        "numpy": set(),
        "scipy": set(),
        "scipy.spatial": set(),
        "pandas": set(),
        "pandas.api": set(),
        "re": set(),
    }

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            local_def_names.add(node.name)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            reassigned_names.add(node.id)
        else:
            for ident in _bound_identifier_names(node):
                reassigned_names.add(ident)

        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                bound_name = alias.asname or top
                import_bind_counts[bound_name] = import_bind_counts.get(bound_name, 0) + 1
                if top == "a4b":
                    if alias.name != "a4b.sdk" or not alias.asname:
                        errors.append(f"Line {node.lineno}: Only 'import a4b.sdk as sdk' is allowed from a4b")
                    elif _is_forbidden_identifier(alias.asname):
                        errors.append(f"Line {node.lineno}: Disallowed alias '{alias.asname}' for a4b.sdk")
                    else:
                        sdk_aliases.add(alias.asname)
                elif alias.name not in ALLOWED_IMPORTS:
                    errors.append(f"Line {node.lineno}: Disallowed import '{alias.name}'")
                elif alias.asname and _is_forbidden_identifier(alias.asname):
                    errors.append(f"Line {node.lineno}: Disallowed alias '{alias.asname}' for '{alias.name}'")
                else:
                    bound = alias.asname or top
                    allowed_import_roots.add(bound)
                    if alias.asname:
                        if alias.name in package_aliases:
                            package_aliases[alias.name].add(bound)
                    elif top in package_aliases:
                        package_aliases[top].add(bound)

        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            top = mod.split(".")[0]
            for a in node.names:
                if a.name != "*":
                    bound_name = a.asname or a.name
                    import_bind_counts[bound_name] = import_bind_counts.get(bound_name, 0) + 1
            if node.level > 0 or mod not in ALLOWED_IMPORTS:
                errors.append(f"Line {node.lineno}: Disallowed import from '{mod}'")
            elif top == "a4b":
                imported_names = {a.name for a in node.names}
                if any(a.name == "*" for a in node.names):
                    errors.append(f"Line {node.lineno}: Wildcard imports are forbidden")
                elif mod == "a4b" and imported_names == {"sdk"}:
                    for a in node.names:
                        alias_name = a.asname or "sdk"
                        if _is_forbidden_identifier(alias_name):
                            errors.append(f"Line {node.lineno}: Disallowed alias '{alias_name}' for a4b.sdk")
                        else:
                            sdk_aliases.add(alias_name)
                elif mod == "a4b.sdk":
                    bad = imported_names - ALLOWED_SDK_EXPORTS
                    if bad:
                        errors.append(
                            f"Line {node.lineno}: Disallowed import {sorted(bad)} from a4b.sdk; "
                            f"allowed: {sorted(ALLOWED_SDK_EXPORTS)}"
                        )
                    for a in node.names:
                        if a.asname and _is_forbidden_identifier(a.asname):
                            errors.append(f"Line {node.lineno}: Disallowed alias '{a.asname}' for '{a.name}'")
                        elif a.name in ALLOWED_SDK_EXPORTS:
                            allowed_import_callables.add(a.asname or a.name)
                        if a.name in ALLOWED_SDK_READERS:
                            direct_sdk_readers.add(a.asname or a.name)
                else:
                    errors.append(f"Line {node.lineno}: Only 'a4b.sdk' exports may be imported from a4b")
            else:
                allowed_submods = PACKAGE_ALLOWED_SUBMODULES.get(mod)
                disallowed_submods = PACKAGE_DISALLOWED_SUBMODULES.get(mod, set())
                for a in node.names:
                    if allowed_submods is not None:
                        if a.name not in allowed_submods:
                            errors.append(
                                f"Line {node.lineno}: Disallowed import '{a.name}' from '{mod}'; "
                                f"allowed: {sorted(allowed_submods)}"
                            )
                        elif a.asname and _is_forbidden_identifier(a.asname):
                            errors.append(f"Line {node.lineno}: Disallowed alias '{a.asname}' in import from '{mod}'")
                        else:
                            bound = a.asname or a.name
                            allowed_import_roots.add(bound)
                            allowed_import_callables.add(bound)
                        continue
                    if (
                        a.name == "*"
                        or a.name.startswith("_")
                        or a.name.startswith(FORBIDDEN_IO_ATTR_PREFIXES)
                        or a.name in FORBIDDEN_IO_ATTR_EXACT
                        or a.name in FORBIDDEN_MODULE_ATTRS
                        or a.name == "types"
                        or (a.name in FORBIDDEN_NAMES and not (mod == "re" and a.name == "compile"))
                        or a.name.startswith(FORBIDDEN_REFLECTION_ATTR_PREFIXES)
                        or a.name in FORBIDDEN_REFLECTION_ATTR_EXACT
                        or a.name in disallowed_submods
                    ):
                        errors.append(f"Line {node.lineno}: Disallowed direct I/O or wildcard import '{a.name}' from '{mod}'")
                    elif a.asname and _is_forbidden_identifier(a.asname):
                        errors.append(f"Line {node.lineno}: Disallowed alias '{a.asname}' in import from '{mod}'")
                    else:
                        bound = a.asname or a.name
                        if mod == "pandas" and a.name == "api":
                            package_aliases["pandas.api"].add(bound)
                        elif mod == "scipy" and a.name == "spatial":
                            package_aliases["scipy.spatial"].add(bound)
                        if f"{mod}.{a.name}" in ALLOWED_IMPORTS:
                            allowed_import_roots.add(bound)
                        else:
                            allowed_import_callables.add(bound)

    colliding_imports = {name for name, count in import_bind_counts.items() if count > 1}
    reassigned_names |= colliding_imports

    for sdk_name in sorted(sdk_aliases & (colliding_imports | local_def_names | reassigned_names)):
        errors.append(f"Ambiguous or shadowed a4b.sdk alias '{sdk_name}'")

    all_non_pkg_bindings = local_def_names | allowed_import_callables | sdk_aliases | reassigned_names
    safe_def_names = local_def_names - reassigned_names - allowed_import_roots - allowed_import_callables - sdk_aliases
    safe_pkg_roots = allowed_import_roots - all_non_pkg_bindings
    safe_import_callables = (
        allowed_import_callables - reassigned_names - local_def_names - allowed_import_roots - sdk_aliases
    )
    safe_package_aliases = {k: v - all_non_pkg_bindings for k, v in package_aliases.items()}

    protected_pkg_names = set(allowed_import_roots | allowed_import_callables | sdk_aliases)
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            rhs: ast.AST | None = None
            targets: list[ast.AST] = []
            if isinstance(node, ast.Assign):
                rhs = node.value
                targets = list(node.targets)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                rhs = node.value
                targets = [node.target]
            elif isinstance(node, ast.NamedExpr):
                rhs = node.value
                targets = [node.target]
            if rhs is None:
                continue
            rhs_root = (
                rhs.id if isinstance(rhs, ast.Name)
                else (_attr_root_name(rhs) if isinstance(rhs, ast.Attribute) else None)
            )
            if rhs_root in protected_pkg_names:
                for tgt in targets:
                    for sub in ast.walk(tgt):
                        if isinstance(sub, ast.Name) and sub.id not in protected_pkg_names:
                            protected_pkg_names.add(sub.id)
                            changed = True

    mutated_attrs = {
        n.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute) and not isinstance(n.ctx, ast.Load)
    }

    sdk_attr_value_ids = {
        id(n.value)
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in sdk_aliases
    }
    call_func_ids = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    safe_format_call_func_ids = {
        id(n.func)
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and _is_safe_literal_format_call(n)
    }

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "load_dataset":
            has_load_dataset = True

        for ident in _bound_identifier_names(node):
            if _is_forbidden_identifier(ident) or ident in sdk_aliases:
                errors.append(
                    f"Line {node.lineno}: Disallowed builtin, dunder, or sdk-shadowing identifier '{ident}'"
                )

        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                fname = node.func.id
                if _is_forbidden_identifier(fname):
                    errors.append(f"Line {node.lineno}: Disallowed builtin call '{fname}()'")
                elif fname.startswith(FORBIDDEN_IO_ATTR_PREFIXES) and fname not in direct_sdk_readers:
                    errors.append(f"Line {node.lineno}: Disallowed I/O call '{fname}()'; use a4b.sdk.read_tsv / read_csv")

            elif isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                is_sdk_target = (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id in sdk_aliases
                )
                if not is_sdk_target:
                    if attr == "format" and id(node.func) not in safe_format_call_func_ids:
                        errors.append(
                            f"Line {node.lineno}: Disallowed dynamic '.format()' call; "
                            "use f-strings or literal .format() without attribute/subscript fields"
                        )
                    elif _is_forbidden_attr_or_call(node.func, safe_package_aliases):
                        errors.append(
                            f"Line {node.lineno}: Disallowed I/O or dynamic method '.{attr}()'; "
                            "all file reads must go through a4b.sdk.read_tsv / read_csv"
                        )
                    elif attr in DISPATCH_METHODS:
                        dispatch_err = _check_dispatch_call(
                            node, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
                        )
                        if dispatch_err:
                            errors.append(dispatch_err)

        elif isinstance(node, ast.Attribute):
            attr = node.attr
            if isinstance(node.value, ast.Name) and node.value.id in sdk_aliases:
                if attr not in ALLOWED_SDK_EXPORTS:
                    errors.append(
                        f"Line {node.lineno}: Disallowed attribute '.{attr}' on '{node.value.id}' (a4b.sdk); "
                        f"allowed: {sorted(ALLOWED_SDK_EXPORTS)}"
                    )
                elif not isinstance(node.ctx, ast.Load):
                    errors.append(
                        f"Line {node.lineno}: Disallowed mutation of attribute '.{attr}' on '{node.value.id}' (a4b.sdk)"
                    )
                continue
            if not isinstance(node.ctx, ast.Load):
                root_name = _attr_root_name(node)
                if root_name is None or root_name in protected_pkg_names:
                    errors.append(
                        f"Line {node.lineno}: Disallowed mutation of attribute '.{attr}'"
                    )
            if attr == "_asdict":
                continue
            if attr.startswith("__"):
                errors.append(f"Line {node.lineno}: Disallowed dunder attribute access '.{attr}'")
            elif attr.startswith("_"):
                errors.append(f"Line {node.lineno}: Disallowed private attribute access '.{attr}'")
            elif attr.startswith(FORBIDDEN_REFLECTION_ATTR_PREFIXES) or attr in FORBIDDEN_REFLECTION_ATTR_EXACT:
                errors.append(f"Line {node.lineno}: Disallowed frame/coroutine attribute access '.{attr}'")
            elif attr == "format":
                if id(node) not in call_func_ids:
                    errors.append(
                        f"Line {node.lineno}: Disallowed dynamic '.format' attribute reference; "
                        "use f-strings or literal .format() without attribute/subscript fields"
                    )
            elif attr in DISPATCH_METHODS:
                if id(node) not in call_func_ids and not _is_allowed_scipy_transform_attr(node, safe_package_aliases):
                    errors.append(
                        f"Line {node.lineno}: Disallowed non-call reference to '.{attr}'; "
                        "call it directly with an explicit callable or safe reducer"
                    )
            elif id(node) in call_func_ids and _is_forbidden_attr_or_call(node, safe_package_aliases):
                continue
            elif _is_forbidden_attr_or_call(node, safe_package_aliases):
                if attr.startswith(FORBIDDEN_IO_ATTR_PREFIXES) and attr not in ALLOWED_TO_ATTRS:
                    errors.append(
                        f"Line {node.lineno}: Disallowed I/O attribute reference '.{attr}'; "
                        "all file reads must use a4b.sdk.read_tsv / read_csv"
                    )
                else:
                    errors.append(f"Line {node.lineno}: Disallowed attribute '.{attr}'")

        elif isinstance(node, ast.Name):
            if node.id in sdk_aliases and id(node) not in sdk_attr_value_ids:
                errors.append(
                    f"Line {node.lineno}: a4b.sdk alias '{node.id}' may only be accessed directly as "
                    f"'{node.id}.<export>', not aliased, passed, or rebound"
                )
            elif _is_forbidden_identifier(node.id) and id(node) not in call_func_ids:
                errors.append(
                    f"Line {node.lineno}: Disallowed builtin or reflection reference '{node.id}'"
                )

    if not has_load_dataset:
        errors.append("Adapter must define 'def load_dataset(input_dir):'")

    return errors
