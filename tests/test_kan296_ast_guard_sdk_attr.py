"""KAN-296: static AST syntax/hygiene guard tests for adapter linting (container isolation is the security boundary)."""

from __future__ import annotations

import builtins
import importlib
from pathlib import Path
import shutil
import sys
import types

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import sdk  # noqa: E402
from a4b.ast_guard import (  # noqa: E402
    ALLOWED_IMPORTS,
    ALLOWED_REDUCER_STRINGS,
    ALLOWED_SDK_EXPORTS,
    ALLOWED_SDK_READERS,
    ALLOWED_TO_ATTRS,
    ALLOWED_TOP_IMPORTS,
    DISPATCH_METHODS,
    FORBIDDEN_CALLS,
    FORBIDDEN_IO_ATTR_EXACT,
    FORBIDDEN_IO_ATTR_PREFIXES,
    FORBIDDEN_MODULE_ATTRS,
    FORBIDDEN_NAMES,
    FORBIDDEN_REFLECTION_ATTR_EXACT,
    FORBIDDEN_REFLECTION_ATTR_PREFIXES,
    FORBIDDEN_STDLIB_MODULES,
    FORBIDDEN_SUBMODULE_ATTRS,
    PACKAGE_ALLOWED_SUBMODULES,
    PACKAGE_DISALLOWED_SUBMODULES,
    lint_adapter_ast,
)
from a4b.checker import check_dataset_dir  # noqa: E402


def test_ast_guard_constants_have_no_whitespace_and_match_sdk_all() -> None:
    assert ALLOWED_SDK_EXPORTS == set(sdk.__all__)
    assert {"Path", "eval", "query", "ctypes", "ctypeslib", "ExcelFile", "HDFStore", "style", "Styler", "jinja2"}.issubset(
        FORBIDDEN_IO_ATTR_EXACT
    )
    assert {
        "env",
        "environment",
        "environment_class",
        "template_class",
        "template_html",
        "template_html_style",
        "template_html_table",
        "template_latex",
        "template_string",
        "compile_expression",
        "compile_templates",
        "render",
        "overlay",
        "matplotlib",
        "plot",
        "hist",
        "boxplot",
        "PlotAccessor",
        "options",
        "set_option",
        "get_option",
        "reset_option",
        "describe_option",
        "option_context",
        "print_figure",
        "print_png",
        "print_pdf",
        "print_svg",
        "print_jpeg",
        "print_jpg",
        "print_tif",
        "print_tiff",
        "print_webp",
        "print_gif",
        "print_avif",
        "print_raw",
        "print_rgba",
        "FontProperties",
        "set_file",
    }.issubset(FORBIDDEN_IO_ATTR_EXACT)
    assert {"jinja2", "matplotlib"}.issubset(FORBIDDEN_STDLIB_MODULES)
    assert "offsets" in PACKAGE_DISALLOWED_SUBMODULES["pandas"]
    assert "offsets" in FORBIDDEN_SUBMODULE_ATTRS
    assert "DataFrame.from_AlwaysBlock" not in FORBIDDEN_IO_ATTR_EXACT
    assert {
        "__builtins__",
        "__loader__",
        "__spec__",
        "__package__",
        "__cached__",
        "__file__",
        "__doc__",
        "__annotations__",
        "__name__",
    }.issubset(FORBIDDEN_NAMES)
    assert FORBIDDEN_CALLS.issubset(FORBIDDEN_NAMES)
    assert "memoryview" in FORBIDDEN_CALLS
    assert DISPATCH_METHODS == {"apply", "agg", "aggregate", "transform", "map", "applymap", "pipe"}
    assert {
        "sum", "mean", "median", "min", "max",
        "std", "var", "count", "nunique", "size",
        "first", "last", "prod", "any", "all",
    } == ALLOWED_REDUCER_STRINGS
    assert ALLOWED_TOP_IMPORTS == {m.split(".")[0] for m in ALLOWED_IMPORTS}
    for name, values in [
        ("ALLOWED_IMPORTS", ALLOWED_IMPORTS),
        ("ALLOWED_TOP_IMPORTS", ALLOWED_TOP_IMPORTS),
        ("ALLOWED_SDK_EXPORTS", ALLOWED_SDK_EXPORTS),
        ("FORBIDDEN_CALLS", FORBIDDEN_CALLS),
        ("FORBIDDEN_NAMES", FORBIDDEN_NAMES),
        ("FORBIDDEN_IO_ATTR_PREFIXES", FORBIDDEN_IO_ATTR_PREFIXES),
        ("FORBIDDEN_IO_ATTR_EXACT", FORBIDDEN_IO_ATTR_EXACT),
        ("FORBIDDEN_REFLECTION_ATTR_PREFIXES", FORBIDDEN_REFLECTION_ATTR_PREFIXES),
        ("FORBIDDEN_REFLECTION_ATTR_EXACT", FORBIDDEN_REFLECTION_ATTR_EXACT),
        ("ALLOWED_SDK_READERS", ALLOWED_SDK_READERS),
        ("ALLOWED_TO_ATTRS", ALLOWED_TO_ATTRS),
        ("DISPATCH_METHODS", DISPATCH_METHODS),
        ("ALLOWED_REDUCER_STRINGS", ALLOWED_REDUCER_STRINGS),
        ("FORBIDDEN_STDLIB_MODULES", FORBIDDEN_STDLIB_MODULES),
        ("FORBIDDEN_SUBMODULE_ATTRS", FORBIDDEN_SUBMODULE_ATTRS),
        ("FORBIDDEN_MODULE_ATTRS", FORBIDDEN_MODULE_ATTRS),
    ]:
        for item in values:
            assert item == item.strip(), f"Leading/trailing whitespace in {name}: {item!r}"
    for pkg, submods in PACKAGE_DISALLOWED_SUBMODULES.items():
        for sub in submods:
            assert f"{pkg}.{sub}" not in ALLOWED_IMPORTS
            if sub not in {"dtypes", "fft", "version"}:
                assert sub in FORBIDDEN_MODULE_ATTRS, f"{pkg}.{sub} missing from FORBIDDEN_MODULE_ATTRS"
    for pkg, submods in PACKAGE_ALLOWED_SUBMODULES.items():
        for sub in submods:
            assert f"{pkg}.{sub}" in ALLOWED_IMPORTS


def test_every_non_exported_sdk_symbol_is_blocked() -> None:
    non_exported = sorted(name for name in vars(sdk) if name not in ALLOWED_SDK_EXPORTS)
    assert "peek_local_file" in non_exported
    assert "annotations" in non_exported
    assert "_pathlib" in non_exported
    assert "_safe_resolve" in non_exported

    for sym in non_exported:
        via_from = f"from a4b import sdk\ndef load_dataset(d):\n    return sdk.{sym}, None\n"
        assert lint_adapter_ast(via_from), f"Expected sdk.{sym} to be blocked"

        via_import_as = f"import a4b.sdk as s\ndef load_dataset(d):\n    return s.{sym}, None\n"
        assert lint_adapter_ast(via_import_as), f"Expected s.{sym} to be blocked"

        via_direct = f"from a4b.sdk import {sym}\ndef load_dataset(d):\n    return {sym}, None\n"
        assert lint_adapter_ast(via_direct), f"Expected direct import of {sym} to be blocked"


@pytest.mark.parametrize(
    "probe",
    [
        "from a4b import sdk\ndef load_dataset(d):\n    return sdk.peek_local_file('/etc/passwd'), None\n",
        "from a4b import sdk as s\ndef load_dataset(d):\n    return s.peek_local_file('/etc/passwd'), None\n",
        "import a4b.sdk as s\ndef load_dataset(d):\n    return s.peek_local_file('/etc/passwd'), None\n",
        "import a4b.sdk\ndef load_dataset(d):\n    return a4b.sdk.peek_local_file('/etc/passwd'), None\n",
        "import a4b.sdk\ndef load_dataset(d):\n    return a4b.sdk.read_tsv(d, 'a.tsv'), None\n",
        "from a4b.sdk import peek_local_file\ndef load_dataset(d):\n    return peek_local_file('/etc/passwd'), None\n",
        "from a4b.sdk import peek_local_file as p\ndef load_dataset(d):\n    return p('/etc/passwd'), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    f = sdk.peek_local_file\n    return f('/etc/passwd'), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    return sdk.stage_file('/etc/passwd'), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    return sdk.fetch_paper('PMC1'), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    return sdk.os.listdir('/'), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    return sdk.pathlib.Path('/etc/passwd'), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    sdk.read_tsv = lambda *a: None\n    return d, d\n",
        "from a4b import sdk\ndef load_dataset(d):\n    del sdk.read_tsv\n    return d, d\n",
    ],
)
def test_trusted_cli_and_host_io_on_sdk_are_blocked(probe: str) -> None:
    assert lint_adapter_ast(probe), f"Expected probe to be blocked:\n{probe}"


@pytest.mark.parametrize(
    "probe",
    [
        "from a4b import sdk\ndef load_dataset(d):\n    s = sdk\n    return s.peek_local_file('/etc/passwd'), None\n",
        "from a4b import sdk\ns = sdk\ndef load_dataset(d):\n    return s.peek_local_file('/etc/passwd'), None\n",
        "from a4b import sdk\ndef h(m):\n    return m.peek_local_file('/etc/passwd')\ndef load_dataset(d):\n    return h(sdk), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    return (lambda m: m.peek_local_file('/etc/passwd'))(sdk), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    return [sdk][0].peek_local_file('/etc/passwd'), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    return {'s': sdk}['s'].peek_local_file('/etc/passwd'), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    return (s := sdk).peek_local_file('/etc/passwd'), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    return getattr(sdk, 'peek_local_file')('/etc/passwd'), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    g = getattr\n    return g(sdk, 'peek_local_file')('/etc/passwd'), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    sdk = None\n    return d, d\n",
        "def load_dataset(d):\n    import a4b.sdk as s\n    x = s\n    return x.peek_local_file('/etc/passwd'), None\n",
        "from a4b import sdk as a4b\ndef load_dataset(d):\n    return a4b.peek_local_file('/etc/passwd'), None\n",
    ],
)
def test_sdk_alias_and_getattr_tricks_are_blocked(probe: str) -> None:
    assert lint_adapter_ast(probe), f"Expected alias/getattr probe to be blocked:\n{probe}"


@pytest.mark.parametrize(
    "probe, needle",
    [
        ("import pandas as pd\ndef load_dataset(d):\n    return pd.eval('1+1'), None\n", "eval"),
        (
            "from a4b import sdk\ndef load_dataset(d):\n    df = sdk.read_tsv(d, 'a.tsv')\n    return df.eval('a + b'), None\n",
            "eval",
        ),
        (
            "from a4b import sdk\ndef load_dataset(d):\n    df = sdk.read_tsv(d, 'a.tsv')\n    return df.query('a > 0'), None\n",
            "query",
        ),
        ("from pandas import eval\ndef load_dataset(d):\n    return eval('1+1'), None\n", "eval"),
        ("from a4b import sdk\ndef load_dataset(d):\n    return d.Path('/etc/passwd'), None\n", "Path"),
        ("from pandas import Path\ndef load_dataset(d):\n    return Path('/etc/passwd'), None\n", "Path"),
    ],
)
def test_forbidden_io_attr_exact_blocks_path_eval_query(probe: str, needle: str) -> None:
    errs = lint_adapter_ast(probe)
    assert errs, f"Expected {needle} probe to be blocked"
    assert any(needle in e for e in errs), errs


def test_checker_rejects_sdk_peek_local_file_in_parse_py(tmp_path: Path) -> None:
    demo = REPO_ROOT / "examples"
    cdir = tmp_path / "GSE_DEMO_01"
    shutil.copytree(demo / "datasets" / "GSE_DEMO_01", cdir)
    (cdir / "parse.py").write_text(
        "from a4b import sdk\ndef load_dataset(input_dir):\n    return sdk.peek_local_file('/etc/passwd'), None\n",
        encoding="utf-8",
    )
    res, _ = check_dataset_dir(cdir, repo_root=demo, execute_untrusted=False)
    assert not res.passed
    assert any("AST_HYGIENE:" in e and "peek_local_file" in e for e in res.hard_errors), res.hard_errors


def test_allowed_sdk_exports_and_repo_adapters_remain_valid() -> None:
    exports = sorted(ALLOWED_SDK_EXPORTS)
    lines_from = "\n".join(f"    _v_{i} = sdk.{name}" for i, name in enumerate(exports))
    assert lint_adapter_ast(f"from a4b import sdk\ndef load_dataset(d):\n{lines_from}\n    return d, d\n") == []
    assert lint_adapter_ast(f"import a4b.sdk as sdk\ndef load_dataset(d):\n{lines_from}\n    return d, d\n") == []

    imports_direct = ", ".join(exports)
    assert lint_adapter_ast(f"from a4b.sdk import {imports_direct}\ndef load_dataset(d):\n    return d, d\n") == []

    # Parameter named 'sdk' is fine when a4b.sdk is not bound under that name
    param_ok = "from a4b.sdk import read_tsv\ndef load_dataset(sdk):\n    return read_tsv(sdk, 'a.tsv'), None\n"
    assert lint_adapter_ast(param_ok) == []

    for parse_path in [
        REPO_ROOT / "examples" / "datasets" / "GSE_DEMO_01" / "parse.py",
        REPO_ROOT / "datasets" / "GSE229549" / "parse.py",
        REPO_ROOT / "datasets" / "GSE229552" / "parse.py",
    ]:
        assert lint_adapter_ast(parse_path) == [], str(parse_path)

    # Normal identifiers containing substrings or attribute/column lookups stay valid
    benign_ok = (
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    df = sdk.read_tsv(input_dir, 'a.tsv')\n"
        "    sample_type = df['type']\n"
        "    arr = df.to_numpy()\n"
        "    vals = df['x'].to_list()\n"
        "    return df, arr\n"
    )
    assert lint_adapter_ast(benign_ok) == []


@pytest.mark.parametrize(
    "probe",
    [
        "def load_dataset(d):\n    return __builtins__['open']('/etc/passwd').read(), None\n",
        "def load_dataset(d):\n    b = __builtins__\n    return b['__import__']('os').listdir('/'), None\n",
        (
            "from a4b import sdk\n"
            "def load_dataset(d):\n"
            "    return __builtins__['getattr'](sdk.map_features, '__globals__')['peek_local_file']('/etc/passwd'), None\n"
        ),
        "def load_dataset(d):\n    return __builtins__(), None\n",
        "from math import __builtins__ as b\ndef load_dataset(d):\n    return b['open']('/etc/passwd'), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    g = getattr\n    return g(sdk.map_features, '__globals__')['peek_local_file']('/etc/passwd'), None\n",
        "from a4b.sdk import map_features\ndef load_dataset(d):\n    g = getattr\n    return g(map_features, '__globals__')['peek_local_file']('/etc/passwd'), None\n",
        "from a4b.sdk import map_features\ndef load_dataset(d):\n    return [getattr][0](map_features, '__globals__')['peek_local_file']('/etc/passwd'), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    g = globals\n    return g()['sdk'].peek_local_file('/etc/passwd'), None\n",
        "from a4b import sdk\nv = vars\ndef load_dataset(d):\n    return v()['sdk'].peek_local_file('/etc/passwd'), None\n",
        "def load_dataset(d):\n    o = open\n    return o('/etc/passwd').read(), None\n",
        "def load_dataset(d):\n    ev = eval\n    return ev('1+1'), None\n",
        "def load_dataset(d):\n    ex = exec\n    ex('import os')\n    return d, d\n",
        "def load_dataset(d):\n    gi = __import__\n    return gi('os').listdir('/'), None\n",
        "def load_dataset(d):\n    t = type\n    g = getattr\n    return g(g(t(1), '__base__'), '__subclasses__')(), None\n",
        "def load_dataset(d):\n    l = locals\n    return l(), None\n",
        "def load_dataset(d):\n    dd = dir\n    return dd(d), None\n",
        "def load_dataset(d):\n    c = compile\n    return c('1+1', '<x>', 'eval'), None\n",
        "def load_dataset(d):\n    h, s, da = hasattr, setattr, delattr\n    return (h, s, da), None\n",
        "def load_dataset(d):\n    return (breakpoint, input, memoryview, super), None\n",
        "def load_dataset(d):\n    return memoryview(b'x'), None\n",
        "def load_dataset(d):\n    return property(lambda s: s), None\n",
        "from a4b import sdk as getattr\ndef load_dataset(d):\n    return getattr.read_tsv(d, 'a.tsv'), None\n",
        "import a4b.sdk as eval\ndef load_dataset(d):\n    return eval.read_tsv(d, 'a.tsv'), None\n",
        "import a4b.sdk as eval\ndef load_dataset(d):\n    return d, d\n",
    ],
)
def test_builtins_and_first_class_forbidden_names_are_blocked(probe: str) -> None:
    assert lint_adapter_ast(probe), f"Expected probe to be blocked:\n{probe}"


@pytest.mark.parametrize(
    "probe",
    [
        "def load_dataset(d):\n    return (x for x in ()).gi_frame.f_globals['__builtins__'], None\n",
        "def load_dataset(d):\n    return (x for x in ()).gi_code, None\n",
        "async def f():\n    return 1\ndef load_dataset(d):\n    return f().cr_frame.f_builtins, None\n",
        "async def g():\n    yield 1\ndef load_dataset(d):\n    return g().ag_frame.f_locals, None\n",
        "def load_dataset(d):\n    return d.f_back.f_globals, None\n",
        "def load_dataset(d):\n    return d.tb_frame, None\n",
    ],
)
def test_frame_and_generator_reflection_attrs_are_blocked(probe: str) -> None:
    assert lint_adapter_ast(probe), f"Expected frame reflection probe to be blocked:\n{probe}"


def test_call_attr_errors_are_not_duplicated() -> None:
    errs_eval = lint_adapter_ast("from a4b import sdk\ndef load_dataset(d):\n    df = sdk.read_tsv(d, 'a.tsv')\n    return df.eval('1+1'), None\n")
    assert len(errs_eval) == 1, errs_eval
    assert "eval" in errs_eval[0]

    errs_query = lint_adapter_ast("from a4b import sdk\ndef load_dataset(d):\n    df = sdk.read_tsv(d, 'a.tsv')\n    return df.query('a > 0'), None\n")
    assert len(errs_query) == 1, errs_query
    assert "query" in errs_query[0]

    errs_builtin = lint_adapter_ast("def load_dataset(d):\n    return eval('1+1'), None\n")
    assert len(errs_builtin) == 1, errs_builtin
    assert "eval" in errs_builtin[0]


@pytest.mark.parametrize(
    "parse_body",
    [
        (
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    samples = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
            "    counts = sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
            "    g = getattr\n"
            "    peek = g(sdk.map_features, '__globals__')['peek_local_file']\n"
            "    return samples, counts\n"
        ),
        (
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    g = globals\n"
            "    _ = g()['sdk'].peek_local_file('/etc/passwd')\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
        (
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    _ = __builtins__['open']('/etc/passwd')\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
    ],
)
def test_checker_rejects_r2_bypass_probes_in_parse_py(tmp_path: Path, parse_body: str) -> None:
    demo = REPO_ROOT / "examples"
    cdir = tmp_path / "GSE_DEMO_01"
    shutil.copytree(demo / "datasets" / "GSE_DEMO_01", cdir)
    (cdir / "parse.py").write_text(parse_body, encoding="utf-8")
    res, _ = check_dataset_dir(cdir, repo_root=demo, execute_untrusted=False)
    assert not res.passed
    assert any("AST_HYGIENE:" in e for e in res.hard_errors), res.hard_errors


@pytest.mark.parametrize(
    "probe",
    [
        # Dunder module globals and custom dunder identifiers across AST contexts
        "def load_dataset(d):\n    return __loader__.get_data('/etc/passwd'), None\n",
        "def load_dataset(d):\n    return __loader__.get_source('os'), None\n",
        "def load_dataset(d):\n    return __spec__, None\n",
        "def load_dataset(d):\n    return __spec__.origin, None\n",
        "def load_dataset(d):\n    return (__file__, __cached__, __package__, __doc__, __annotations__, __name__), None\n",
        "def load_dataset(d):\n    global __loader__\n    return d, d\n",
        "def load_dataset(__loader__):\n    return d, d\n",
        "import math as __loader__\ndef load_dataset(d):\n    return d, d\n",
        "def load_dataset(d):\n    try:\n        1/0\n    except Exception as __spec__:\n        return d, d\n",
        "def load_dataset(d):\n    match d:\n        case __loader__:\n            return d, d\n",
        # numpy native/testing/io submodules and attributes
        "import numpy.ctypeslib as nc\ndef load_dataset(d):\n    return nc.ctypes.CDLL(None), None\n",
        "import numpy as np\ndef load_dataset(d):\n    nc = np.ctypeslib\n    return nc.ctypes.CDLL(None), None\n",
        "from numpy import ctypeslib\ndef load_dataset(d):\n    return ctypeslib, None\n",
        "import numpy.f2py as f2py\ndef load_dataset(d):\n    return f2py, None\n",
        "from numpy import f2py\ndef load_dataset(d):\n    return f2py, None\n",
        "import numpy.testing\ndef load_dataset(d):\n    return d, d\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.fromregex('/etc/passwd', r'.*', dtype=str), None\n",
        "import numpy.lib.npyio\ndef load_dataset(d):\n    return d, d\n",
        # pandas I/O submodules and non-prefix readers/writers
        "from pandas.io.common import get_handle\ndef load_dataset(d):\n    return get_handle('/etc/passwd', 'r').handle.read(), None\n",
        "import pandas.io.common as pic\ndef load_dataset(d):\n    return pic.get_handle('/etc/passwd', 'r'), None\n",
        "from pandas.io.parsers.readers import TextFileReader\ndef load_dataset(d):\n    return TextFileReader('/etc/passwd', sep='\\t').read(), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.ExcelFile('/etc/passwd').parse(), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.ExcelWriter('/tmp/out.xlsx'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.HDFStore('/tmp/x.h5'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.io, None\n",
        "from pandas import io\ndef load_dataset(d):\n    return io, None\n",
        "from pandas import ExcelFile, HDFStore\ndef load_dataset(d):\n    return ExcelFile, HDFStore\n",
        "import pandas.core.computation.eval as pce\ndef load_dataset(d):\n    return pce.eval('1+1'), None\n",
        # scipy I/O and datasets submodules and non-prefix readers/writers
        "from scipy.io import mmread\ndef load_dataset(d):\n    return mmread('/etc/passwd'), None\n",
        "from scipy.io import readsav\ndef load_dataset(d):\n    return readsav('/etc/passwd'), None\n",
        "from scipy.io import netcdf_file\ndef load_dataset(d):\n    return netcdf_file('/etc/passwd'), None\n",
        "from scipy.io import wavfile\ndef load_dataset(d):\n    return wavfile.read('/etc/passwd'), None\n",
        "import scipy.io\ndef load_dataset(d):\n    return scipy.io.mmread('/etc/passwd'), None\n",
        "import scipy\ndef load_dataset(d):\n    return scipy.io.mmread('/etc/passwd'), None\n",
        "from scipy import io\ndef load_dataset(d):\n    return io, None\n",
        "import scipy.datasets\ndef load_dataset(d):\n    return d, d\n",
        "from scipy import LowLevelCallable\ndef load_dataset(d):\n    return LowLevelCallable, None\n",
        # json/re stdlib module leaks
        "import json\ndef load_dataset(d):\n    return json.codecs.open('/etc/passwd').read(), None\n",
        "from json import codecs\ndef load_dataset(d):\n    return codecs.open('/etc/passwd').read(), None\n",
        "import re\ndef load_dataset(d):\n    return re.functools, None\n",
        # str.format / str.format_map reflection string leaks
        "from a4b import sdk\ndef load_dataset(d):\n    return '{0.__globals__}'.format(sdk.map_features), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    return '{f.__globals__}'.format_map({'f': sdk.map_features}), None\n",
        "def load_dataset(d):\n    s = ''.join(['{0.__init__', '.__globals__}'])\n    return s.format(d), None\n",
        "def load_dataset(d):\n    return '{0[__globals__]}'.format(d), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    return '{:{x.__globals__}}'.format(1, x=sdk.map_features), None\n",
    ],
)
def test_r3_hardening_blocks_dunders_submodules_io_and_format_traversal(probe: str) -> None:
    assert lint_adapter_ast(probe), f"Expected R3 probe to be blocked:\n{probe}"


def test_allowed_submodules_and_benign_literal_format_remain_valid() -> None:
    ok = (
        "import math\n"
        "import json\n"
        "import re\n"
        "import numpy as np\n"
        "import numpy.linalg as la\n"
        "import numpy.fft as nfft\n"
        "import pandas as pd\n"
        "from pandas.api.types import is_numeric_dtype\n"
        "from pandas.api import types as pd_types\n"
        "import scipy.stats as stats\n"
        "from scipy import sparse\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    df = sdk.read_tsv(input_dir, 'a.tsv')\n"
        "    dtypes = df.dtypes\n"
        "    arr = df.to_numpy()\n"
        "    lst = df['a'].to_list()\n"
        "    frm = df['a'].to_frame()\n"
        "    dct = df.to_dict()\n"
        "    ser = df.index.to_series()\n"
        "    casted = df['a'].astype(float).copy()\n"
        "    num_ok = pd.api.types.is_numeric_dtype(df['a'])\n"
        "    num_ok2 = pd_types.is_numeric_dtype(df['a'])\n"
        "    label = 'n={}'.format(len(df))\n"
        "    formatted = format(len(df))\n"
        "    pat = re.compile(r'^ENSG')\n"
        "    freq = nfft.rfftfreq(4)\n"
        "    return df, (la, is_numeric_dtype, stats, sparse, dtypes, arr, lst, frm, dct, ser, casted, num_ok, num_ok2, label, formatted, pat, freq)\n"
    )
    assert lint_adapter_ast(ok) == []


@pytest.mark.parametrize(
    "probe",
    [
        # Re-exported stdlib modules and builtins on allowed numpy/scipy submodules
        "import numpy.ma as ma\ndef load_dataset(d):\n    return ma.extras.ma.builtins.exec('1+1'), None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.ma.extras.ma.builtins.exec('1+1'), None\n",
        "import numpy.ma as ma\ndef load_dataset(d):\n    return ma.core.builtins, None\n",
        "import scipy.special\ndef load_dataset(d):\n    return scipy.special.os.listdir('/etc'), None\n",
        "import scipy.special as sp\ndef load_dataset(d):\n    return sp.os, None\n",
        "from scipy.special import os\ndef load_dataset(d):\n    return os.listdir('/etc'), None\n",
        "import scipy.spatial as sp\ndef load_dataset(d):\n    return sp.distance.dataclasses.inspect.builtins.exec('1+1'), None\n",
        "from scipy.spatial.distance import dataclasses\ndef load_dataset(d):\n    return dataclasses, None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.matrixlib.defmatrix.sys.modules, None\n",
        "from numpy import matrixlib\ndef load_dataset(d):\n    return matrixlib, None\n",
        "import numpy.random as nr\ndef load_dataset(d):\n    return nr.bit_generator.sys.modules, None\n",
        "from numpy.random import bit_generator\ndef load_dataset(d):\n    return bit_generator, None\n",
        "import scipy.linalg as la\ndef load_dataset(d):\n    return la.interpolative.warnings.sys, None\n",
        "from scipy.linalg import interpolative\ndef load_dataset(d):\n    return interpolative, None\n",
        "import scipy.signal as sig\ndef load_dataset(d):\n    return sig.spline.warnings.sys, None\n",
        "from scipy.signal import spline\ndef load_dataset(d):\n    return spline, None\n",
        "import numpy.random as nr\nfrom a4b import sdk\ndef load_dataset(d):\n    return nr.mtrand.operator.attrgetter('__globals__')(sdk.map_features), None\n",
        "from numpy.random import mtrand\ndef load_dataset(d):\n    return mtrand, None\n",
        # ndarray / numpy / pandas I/O & serialization methods and classes
        "import numpy as np\ndef load_dataset(d):\n    return np.array([1, 2, 3]).dump('/tmp/x.pkl'), None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.ndarray.dump, None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.array([1, 2, 3]).dumps(), None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.array([1, 2, 3]).tofile('/tmp/x.bin'), None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.ndarray.tofile, None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.fromfile('/etc/passwd'), None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.load('/tmp/x.npy'), None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.loads(b''), None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.save('/tmp/x.npy', [1]), None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.savetxt('/tmp/x.txt', [1]), None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.savez('/tmp/x.npz', [1]), None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.savez_compressed('/tmp/x.npz', [1]), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    df = sdk.read_tsv(d, 'a.tsv')\n    return df.to_pickle('/tmp/x.pkl'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.read_pickle('/tmp/x.pkl'), None\n",
        # pandas.api.typing & disallowed submodule attributes
        "import pandas as pd\ndef load_dataset(d):\n    return pd.api.typing.StataReader('/etc/passwd'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.api.typing.JsonReader, None\n",
        "from pandas.api import typing\ndef load_dataset(d):\n    return typing.StataReader, None\n",
        "from pandas.api import extensions\ndef load_dataset(d):\n    return extensions, None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.api.interchange, None\n",
        "from pandas import errors\ndef load_dataset(d):\n    return errors, None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.errors.ctypes, None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.plotting, None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.tseries, None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.arrays, None\n",
        "import scipy\ndef load_dataset(d):\n    return scipy.fft, None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.dtypes, None\n",
        "import json\ndef load_dataset(d):\n    return json.decoder, None\n",
        # FORBIDDEN_CALLS as attributes / from-imports
        "import numpy as np\ndef load_dataset(d):\n    return np.object, None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.type, None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.compile('1+1', '<x>', 'eval'), None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.getattr(d, 'x'), None\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.exec('1+1'), None\n",
        "from math import eval\ndef load_dataset(d):\n    return eval('1+1'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.types, None\n",
        "from math import types\ndef load_dataset(d):\n    return types, None\n",
    ],
)
def test_r4_hardening_blocks_leaked_stdlib_modules_ndarray_io_and_api_typing(probe: str) -> None:
    assert lint_adapter_ast(probe), f"Expected R4 probe to be blocked:\n{probe}"


def test_pep695_dunder_type_parameter_is_blocked() -> None:
    if sys.version_info < (3, 12):
        pytest.skip("PEP 695 type parameter syntax requires Python 3.12+")
    probe = "def f[__loader__](x):\n    return x\ndef load_dataset(d):\n    return f(d), None\n"
    assert lint_adapter_ast(probe)


def test_allowed_imports_expose_no_unsafe_modules_or_forbidden_calls() -> None:
    """Walk ALLOWED_IMPORTS dynamically so no unblocked path reaches unsafe stdlib modules or builtins."""
    builtin_objs = {
        id(getattr(builtins, name)): name
        for name in FORBIDDEN_CALLS
        if hasattr(builtins, name)
    }
    safe_pkg_tops = {"numpy", "scipy", "pandas", "math", "json", "re"}

    disallowed_full_names = {
        f"{pkg}.{sub}"
        for pkg, subs in PACKAGE_DISALLOWED_SUBMODULES.items()
        for sub in subs
    }

    def _can_access_via_lint(mod_name: str, attr_chain: list[str]) -> bool:
        import_stmt = f"import {mod_name} as _m"
        expr = "_m." + ".".join(attr_chain)
        code = f"{import_stmt}\ndef load_dataset(d):\n    return {expr}, None\n"
        return lint_adapter_ast(code) == []

    def walk(obj: object, root_mod: str, chain: list[str], visited: set[int], max_depth: int = 3) -> None:
        if len(chain) > max_depth or id(obj) in visited:
            return
        visited.add(id(obj))
        try:
            members = vars(obj)
        except TypeError:
            return
        parent_mod = getattr(obj, "__name__", root_mod)
        for attr, val in sorted(members.items()):
            if attr.startswith("_"):
                continue
            next_chain = [*chain, attr]
            if isinstance(val, types.ModuleType):
                target_mod = getattr(val, "__name__", "")
                target_top = target_mod.split(".")[0]
                is_disallowed_submod = (
                    attr in PACKAGE_DISALLOWED_SUBMODULES.get(parent_mod, set())
                    or target_mod in disallowed_full_names
                )
                if target_mod not in ALLOWED_IMPORTS and (target_top not in safe_pkg_tops or is_disallowed_submod):
                    assert not _can_access_via_lint(root_mod, next_chain), (
                        f"Unsafe module reachable via {root_mod}.{'.'.join(next_chain)} -> {target_mod}"
                    )
                    if len(next_chain) == 1:
                        from_code = f"from {root_mod} import {attr}\ndef load_dataset(d):\n    return {attr}, None\n"
                        assert lint_adapter_ast(from_code), (
                            f"Unsafe module importable via from {root_mod} import {attr} -> {target_mod}"
                        )
                    continue
                if _can_access_via_lint(root_mod, next_chain):
                    walk(val, root_mod, next_chain, visited, max_depth)
            elif id(val) in builtin_objs:
                bname = builtin_objs[id(val)]
                assert not _can_access_via_lint(root_mod, next_chain), (
                    f"Forbidden builtin '{bname}' reachable via {root_mod}.{'.'.join(next_chain)}"
                )

    for mod_name in sorted(ALLOWED_IMPORTS):
        if mod_name == "a4b" or mod_name.startswith("a4b."):
            continue
        mod_obj = importlib.import_module(mod_name)
        walk(mod_obj, mod_name, [], set(), max_depth=3)


@pytest.mark.parametrize(
    "parse_body",
    [
        (
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    _ = __loader__.get_data('/etc/passwd')\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
        (
            "import numpy.ctypeslib as nc\n"
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    _ = nc.ctypes.CDLL(None)\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
        (
            "from pandas.io.parsers.readers import TextFileReader\n"
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    _ = TextFileReader('/etc/passwd', sep='\\t').read()\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
        (
            "import numpy.ma as ma\n"
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    _ = ma.extras.ma.builtins.exec('1+1')\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
        (
            "import scipy.special\n"
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    _ = scipy.special.os.listdir('/etc')\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
        (
            "import numpy as np\n"
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    np.array([1, 2, 3]).tofile('/tmp/leak.bin')\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
        (
            "import pandas as pd\n"
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    _ = pd.api.typing.StataReader\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
    ],
)
def test_checker_rejects_r3_bypass_probes_in_parse_py(tmp_path: Path, parse_body: str) -> None:
    demo = REPO_ROOT / "examples"
    cdir = tmp_path / "GSE_DEMO_01"
    shutil.copytree(demo / "datasets" / "GSE_DEMO_01", cdir)
    (cdir / "parse.py").write_text(parse_body, encoding="utf-8")
    res, _ = check_dataset_dir(cdir, repo_root=demo, execute_untrusted=False)
    assert not res.passed
    assert any("AST_HYGIENE:" in e for e in res.hard_errors), res.hard_errors


@pytest.mark.parametrize(
    "probe",
    [
        # pd.DataFrame.style (Styler) and Jinja2 SSTI / template compilation surfaces
        "from a4b import sdk\ndef load_dataset(d):\n    samples = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return samples.style, None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    samples = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return samples.style.env.template_class(\"{{ lipsum.__globals__['os'].listdir('/') }}\").render(), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    samples = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return samples.style.template_html.environment_class().template_class('{{ 1+1 }}').render(), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    samples = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return samples.style.template_html_style, None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    samples = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return samples.style.template_html_table, None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    samples = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return samples.style.template_latex, None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    samples = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return samples.style.template_string, None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    samples = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return samples.style.env.compile_templates('/tmp/tpls', zip=None), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    samples = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return samples.style.env.compile_expression('1+1')(), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    samples = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return samples.style.env.overlay(), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.DataFrame.style, None\n",
        "from pandas import style\ndef load_dataset(d):\n    return style, None\n",
        "from pandas.io.formats.style import Styler\ndef load_dataset(d):\n    return Styler, None\n",
        "import pandas.io.formats.style\ndef load_dataset(d):\n    return d, d\n",
        "def load_dataset(d):\n    return (d.env, d.environment, d.environment_class, d.template_class, d.render, d.overlay, d.jinja2), None\n",
        # pandas.offsets
        "import pandas as pd\ndef load_dataset(d):\n    return pd.offsets, None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.offsets.Day(1), None\n",
        "from pandas import offsets\ndef load_dataset(d):\n    return offsets.Day(1), None\n",
        "import pandas.offsets\ndef load_dataset(d):\n    return d, d\n",
    ],
)
def test_r5_hardening_blocks_styler_jinja2_and_pandas_offsets(probe: str) -> None:
    assert lint_adapter_ast(probe), f"Expected R5 probe to be blocked:\n{probe}"


def test_runtime_instances_expose_no_unsafe_modules_or_jinja2() -> None:
    """Walk live runtime instances to ensure no accessible path reaches jinja2, builtins, or unsafe modules."""
    import json
    import re
    import numpy as np
    import pandas as pd
    import scipy

    builtin_objs = {
        id(getattr(builtins, name)): name
        for name in FORBIDDEN_CALLS
        if hasattr(builtins, name)
    }
    safe_pkg_tops = {"numpy", "scipy", "pandas", "math", "json", "re"}
    disallowed_full_names = {
        f"{pkg}.{sub}"
        for pkg, subs in PACKAGE_DISALLOWED_SUBMODULES.items()
        for sub in subs
    }
    unsafe_cls_mod_tops = {
        "jinja2", "os", "posix", "nt", "sys", "io", "_io", "pathlib",
        "ctypes", "subprocess", "importlib", "inspect", "operator",
        "pickle", "marshal", "sqlite3", "socket", "urllib", "http",
        "shutil", "tempfile", "glob", "matplotlib",
    }
    disallowed_cls_prefixes = ("pandas.io", "pandas.plotting", "numpy.ctypeslib", "numpy.f2py", "scipy.io")

    def _is_disallowed_mod_name(mod_name: str) -> bool:
        return any(mod_name == d or mod_name.startswith(f"{d}.") for d in disallowed_full_names)

    def _can_access_attr_chain(
        chain: list[str], *, root_mod: str | None = None, sdk_export: str | None = None
    ) -> bool:
        if sdk_export is not None:
            expr = f"sdk.{sdk_export}." + ".".join(chain)
            code = f"from a4b import sdk\ndef load_dataset(d):\n    return {expr}, None\n"
        elif root_mod is not None:
            expr = "_m." + ".".join(chain)
            code = f"import {root_mod} as _m\ndef load_dataset(d):\n    return {expr}, None\n"
        else:
            expr = "x." + ".".join(chain)
            code = f"def load_dataset(d):\n    x = d\n    return {expr}, None\n"
        return lint_adapter_ast(code) == []

    def walk_instance(
        obj: object,
        label: str,
        chain: list[str],
        visited: set[int],
        *,
        root_mod: str | None = None,
        sdk_export: str | None = None,
        max_depth: int = 3,
    ) -> None:
        if len(chain) >= max_depth or id(obj) in visited:
            return
        visited.add(id(obj))
        for attr in dir(obj):
            if attr.startswith("_"):
                continue
            next_chain = [*chain, attr]
            if not _can_access_attr_chain(next_chain, root_mod=root_mod, sdk_export=sdk_export):
                continue
            try:
                val = getattr(obj, attr)
            except (AttributeError, TypeError, ValueError, NotImplementedError, KeyError, IndexError):
                continue

            if isinstance(val, types.ModuleType):
                target_mod = getattr(val, "__name__", "")
                target_top = target_mod.split(".")[0]
                is_safe = target_mod in ALLOWED_IMPORTS or (
                    target_top in safe_pkg_tops and not _is_disallowed_mod_name(target_mod)
                )
                assert is_safe, (
                    f"Unsafe module '{target_mod}' reachable via {label}.{'.'.join(next_chain)}"
                )
            elif id(val) in builtin_objs:
                bname = builtin_objs[id(val)]
                raise AssertionError(
                    f"Forbidden builtin '{bname}' reachable via {label}.{'.'.join(next_chain)}"
                )
            elif not isinstance(
                val,
                (int, float, complex, bool, str, bytes, bytearray, list, dict, tuple, set, frozenset, slice, range, type(None)),
            ):
                cls_mod = getattr(type(val), "__module__", "")
                cls_top = cls_mod.split(".")[0]
                assert cls_top not in unsafe_cls_mod_tops and not cls_mod.startswith(disallowed_cls_prefixes), (
                    f"Unsafe object type '{cls_mod}.{type(val).__name__}' reachable via {label}.{'.'.join(next_chain)}"
                )

            if not isinstance(val, (int, float, complex, bool, str, bytes, bytearray, type(None))):
                walk_instance(
                    val,
                    label,
                    next_chain,
                    visited,
                    root_mod=root_mod,
                    sdk_export=sdk_export,
                    max_depth=max_depth,
                )

    df = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
    ser = df["a"]
    str_ser = df["b"]
    arr = np.array([1, 2])
    live_roots: list[tuple[str, object, str | None, str | None]] = [
        ("df", df, None, None),
        ("ser", ser, None, None),
        ("str_ser", str_ser, None, None),
        ("arr", arr, None, None),
        ("scipy", scipy, "scipy", None),
        ("scipy.sparse.csr_matrix", scipy.sparse.csr_matrix([[1, 0], [0, 1]]), None, None),
        ("scipy.stats.norm", scipy.stats.norm, None, None),
        ("re", re, "re", None),
        ("re.compile", re.compile(r"^ENSG"), None, None),
        ("re.Scanner", re.Scanner([(r"[0-9]+", lambda s, t: t)]), None, None),
        ("json", json, "json", None),
        ("json.JSONDecoder", json.JSONDecoder(), None, None),
        ("json.JSONEncoder", json.JSONEncoder(), None, None),
    ]
    for export_name in sorted(ALLOWED_SDK_EXPORTS):
        live_roots.append((f"sdk.{export_name}", getattr(sdk, export_name), None, export_name))

    for label, root_obj, root_mod, sdk_export in live_roots:
        walk_instance(root_obj, label, [], set(), root_mod=root_mod, sdk_export=sdk_export, max_depth=3)


@pytest.mark.parametrize(
    "parse_body",
    [
        (
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    samples = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
            "    _ = samples.style.env.template_class(\"{{ lipsum.__globals__['os'].path.exists('/etc/passwd') }}\").render()\n"
            "    return samples, sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
        (
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    samples = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
            "    _ = samples.style.template_html.environment_class().template_class('{{ 1+1 }}').render()\n"
            "    return samples, sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
        (
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    samples = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
            "    samples.style.env.compile_templates('/tmp/tpl_leak', zip=None)\n"
            "    return samples, sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
        (
            "import pandas as pd\n"
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    _ = pd.offsets.Day(1)\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
    ],
)
def test_checker_rejects_r5_styler_ssti_and_offsets_in_parse_py(tmp_path: Path, parse_body: str) -> None:
    demo = REPO_ROOT / "examples"
    cdir = tmp_path / "GSE_DEMO_01"
    shutil.copytree(demo / "datasets" / "GSE_DEMO_01", cdir)
    (cdir / "parse.py").write_text(parse_body, encoding="utf-8")
    res, _ = check_dataset_dir(cdir, repo_root=demo, execute_untrusted=False)
    assert not res.passed
    assert any("AST_HYGIENE:" in e for e in res.hard_errors), res.hard_errors


@pytest.mark.parametrize(
    "probe",
    [
        "from a4b import sdk\ndef load_dataset(d):\n    df = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return df.plot(), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    df = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return df.plot.line(), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    df = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return df.plot(backend='os'), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    df = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return df.hist(), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    df = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return df.boxplot(), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    df = sdk.read_tsv(d, 'sample_sheet.tsv')\n    return df.groupby('condition').plot(), None\n",
        "from a4b import sdk\ndef load_dataset(d):\n    df = sdk.read_tsv(d, 'raw_counts.tsv')\n    return df.iloc[:2, :2].plot().figure.canvas.print_png('/tmp/leak.png'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.DataFrame.plot, None\n",
        "from pandas import PlotAccessor\ndef load_dataset(d):\n    return PlotAccessor, None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.options, None\n",
        "from pandas import options\ndef load_dataset(d):\n    return options, None\n",
        "import pandas as pd\ndef load_dataset(d):\n    pd.set_option('plotting.backend', 'os')\n    return d, d\n",
        "from pandas import set_option\ndef load_dataset(d):\n    set_option('plotting.backend', 'os')\n    return d, d\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.get_option('plotting.backend'), None\n",
        "from pandas import get_option\ndef load_dataset(d):\n    return get_option('plotting.backend'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    pd.reset_option('plotting.backend')\n    return d, d\n",
        "from pandas import reset_option\ndef load_dataset(d):\n    reset_option('plotting.backend')\n    return d, d\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.describe_option('plotting.backend'), None\n",
        "from pandas import describe_option\ndef load_dataset(d):\n    return describe_option('plotting.backend'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.option_context('display.max_rows', 10), None\n",
        "from pandas import option_context\ndef load_dataset(d):\n    return option_context('display.max_rows', 10), None\n",
        "import matplotlib\ndef load_dataset(d):\n    return d, d\n",
        "import matplotlib.pyplot as plt\ndef load_dataset(d):\n    return d, d\n",
        "from matplotlib import pyplot\ndef load_dataset(d):\n    return d, d\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.matplotlib, None\n",
        "from pandas import matplotlib\ndef load_dataset(d):\n    return matplotlib, None\n",
        (
            "def load_dataset(d):\n"
            "    return (\n"
            "        d.print_figure, d.print_png, d.print_pdf, d.print_svg, d.print_jpeg,\n"
            "        d.print_jpg, d.print_tif, d.print_tiff, d.print_webp, d.print_gif,\n"
            "        d.print_avif, d.print_raw, d.print_rgba, d.FontProperties, d.set_file,\n"
            "    ), None\n"
        ),
    ],
)
def test_r6_hardening_blocks_plotting_options_and_matplotlib(probe: str) -> None:
    assert lint_adapter_ast(probe), f"Expected R6 probe to be blocked:\n{probe}"


@pytest.mark.parametrize(
    "parse_body",
    [
        (
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    samples = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
            "    counts = sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
            "    counts.iloc[:2, :2].plot().figure.canvas.print_png('/tmp/leak.png')\n"
            "    return samples, counts\n"
        ),
        (
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    samples = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
            "    _ = samples.plot()\n"
            "    return samples, sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
        (
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    counts = sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
            "    _ = counts.hist()\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), counts\n"
        ),
        (
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    counts = sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
            "    _ = counts.boxplot()\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), counts\n"
        ),
        (
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    counts = sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
            "    _ = counts.plot(backend='os')\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), counts\n"
        ),
        (
            "import pandas as pd\n"
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    _ = pd.options\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
        (
            "import pandas as pd\n"
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    pd.set_option('plotting.backend', 'os')\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
        (
            "from pandas import set_option\n"
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    set_option('plotting.backend', 'os')\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
        (
            "import matplotlib\n"
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        ),
    ],
)
def test_checker_rejects_r6_plotting_options_and_matplotlib_in_parse_py(tmp_path: Path, parse_body: str) -> None:
    demo = REPO_ROOT / "examples"
    cdir = tmp_path / "GSE_DEMO_01"
    shutil.copytree(demo / "datasets" / "GSE_DEMO_01", cdir)
    (cdir / "parse.py").write_text(parse_body, encoding="utf-8")
    res, _ = check_dataset_dir(cdir, repo_root=demo, execute_untrusted=False)
    assert not res.passed
    assert any("AST_HYGIENE:" in e for e in res.hard_errors), res.hard_errors


@pytest.mark.parametrize(
    "probe",
    [
        # Surviving test-gap mutant killers (s05 covered above; i01, i04, f04, c08, c17)
        "from numpy.polynomial import Polynomial\ndef load_dataset(d):\n    return Polynomial, None\n",
        "from numpy import _core\ndef load_dataset(d):\n    return _core, None\n",
        "def load_dataset(d):\n    f = '{0.__class__}'.format\n    return f(d), None\n",
        "def load_dataset(d):\n    return d.write_text('x'), None\n",
        "def load_dataset(d):\n    return write_csv(d), None\n",
    ],
)
def test_r7_mutant_killers_for_imports_format_write_prefix_and_property(probe: str) -> None:
    assert lint_adapter_ast(probe), f"Expected mutant-killer probe to be blocked:\n{probe}"


@pytest.mark.parametrize(
    "probe",
    [
        # R7 probe 01: df.apply("to_csv", ...)
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    df.apply('to_csv', path_or_buf='written_by_apply.csv')\n    return df, df\n",
        # R7 probe 02: df.agg("to_json", ...)
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    df.agg('to_json', path_or_buf='written_by_agg.json')\n    return df, df\n",
        # R7 probe 03: df.apply("eval", expr=..., engine="python")
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1.0]})\n    df.apply('eval', expr=\"a.values.tofile('written_by_eval.bin')\", engine='python')\n    return df, df\n",
        # R7 probe 04: df.apply("plot", backend="wave")
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    df.apply('plot', backend='wave')\n    return df, df\n",
        # R7 probe 06: runtime-built string dispatch reaching os.mkdir via eval engine
        (
            "import pandas as pd\n"
            "def load_dataset(d):\n"
            "    df = pd.DataFrame({'a': [1.0]})\n"
            "    how = 'ev' + 'al'\n"
            "    chain = 'a.sum.' + '_' * 2 + 'globals' + '_' * 2 + \".get('sys').modules.get('os').mkdir('made')\"\n"
            "    df.apply(how, expr=chain, engine='python')\n"
            "    return df, df\n"
        ),
        # Additional string-name and dynamic dispatch variants across apply/agg/aggregate/transform/map/applymap/pipe
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.aggregate('to_csv', path_or_buf='x.csv'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.transform('to_csv', path_or_buf='x.csv'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    s = pd.Series([1])\n    return s.apply('to_csv', path_or_buf='x.csv'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    s = pd.Series([1])\n    return s.agg('to_json', path_or_buf='x.json'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    s = pd.Series([1])\n    return s.transform('to_csv', path_or_buf='x.csv'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.agg(['to_csv']), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.agg({'a': 'to_csv'}), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.agg({'a': ['sum', 'to_csv']}), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.agg(x=('a', 'to_csv')), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.agg(x=pd.NamedAgg('a', 'to_csv')), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.apply(func='to_csv'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.agg(func='eval'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.apply(*['to_csv']), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.apply(**{'func': 'to_csv'}), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.apply('exec'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.apply('style'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.apply('_mgr'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.apply('__class__'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.apply('to_dict'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.apply(f\"{'to_csv'}\"), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    def f(x):\n        return x\n    f = 'to_csv'\n    return df.apply(f), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.map('to_csv'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.map('eval'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.map('ev' + 'al'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.map(f\"{'plot'}\"), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.applymap('to_csv'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.applymap('sum'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    how = 'to_csv'\n    return df.applymap(how), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.pipe('to_csv'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.pipe('sum'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    how = 'to_csv'\n    return df.pipe(how), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.pipe((df, 'to_csv')), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    fn = df.apply\n    return fn('to_csv'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return [df.agg][0]('to_json'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return pd.DataFrame.apply(df, 'to_csv'), None\n",
        "import pandas as pd\ndef load_dataset(d):\n    s = pd.Series([1])\n    return pd.Series.map(s, 'to_csv'), None\n",
    ],
)
def test_r7_blocks_string_name_and_dynamic_dispatch(probe: str) -> None:
    assert lint_adapter_ast(probe), f"Expected B1 dispatch probe to be blocked:\n{probe}"


def test_r7_allows_safe_callables_mappings_and_literal_reducers() -> None:
    reducer_calls = "\n".join(f"    _r_{r} = df.agg('{r}')" for r in sorted(ALLOWED_REDUCER_STRINGS))
    ok = (
        "import numpy as np\n"
        "from a4b import sdk\n"
        "def scale_col(s):\n"
        "    return s * 2\n"
        "def load_dataset(input_dir):\n"
        "    df = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    mapping = {'a': 'b'}\n"
        "    a1 = df.apply(lambda c: c)\n"
        "    a2 = df.apply(scale_col)\n"
        "    a3 = df.apply(np.log1p)\n"
        "    a4 = df.apply(sdk.coerce_numeric)\n"
        "    a5 = df.agg(['sum', 'mean', scale_col])\n"
        "    a6 = df.agg({'a': 'sum', 'b': ['min', 'max', np.median]})\n"
        "    a7 = df.agg(total=('a', 'sum'))\n"
        "    a8 = df.groupby('g')['a'].transform('mean')\n"
        "    a9 = df['a'].map(mapping)\n"
        "    a10 = df['a'].map({'x': 'y'})\n"
        "    a11 = df['a'].map(lambda v: v)\n"
        "    a12 = df['a'].map(np.log1p)\n"
        "    a13 = df.applymap(lambda v: v)\n"
        "    a14 = df.pipe(lambda x: x)\n"
        "    a15 = df.pipe((scale_col, 's'))\n"
        f"{reducer_calls}\n"
        "    return df, (a1, a2, a3, a4, a5, a6, a7, a8, a9, a10, a11, a12, a13, a14, a15)\n"
    )
    assert lint_adapter_ast(ok) == []


def test_checker_rejects_r7_probe05_string_dispatch_in_parse_py(tmp_path: Path) -> None:
    """R7 probe 05: GSE_DEMO_01 parse.py with samples_df.apply('to_csv', ...) is rejected statically."""
    demo = REPO_ROOT / "examples"
    cdir = tmp_path / "GSE_DEMO_01"
    shutil.copytree(demo / "datasets" / "GSE_DEMO_01", cdir)
    out = tmp_path / "forged.parquet"
    parse_body = (
        "from a4b import sdk\n\n\n"
        "def load_dataset(input_dir):\n"
        "    samples_df = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    counts_raw = sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        f"    samples_df.apply('to_csv', path_or_buf={str(out)!r})\n"
        "    raw_ids = counts_raw['gene_symbol'].where(counts_raw['gene_symbol'].notna(), '').astype(str).str.strip()\n"
        "    mapping, _ = sdk.map_features(raw_ids, taxon='NCBITaxon:10090')\n"
        "    counts_raw = counts_raw.copy()\n"
        "    counts_raw['feature_id'] = raw_ids.map(mapping)\n"
        "    matrix_df = counts_raw.drop(columns=['gene_symbol']).set_index('feature_id')\n"
        "    return samples_df, matrix_df\n"
    )
    (cdir / "parse.py").write_text(parse_body, encoding="utf-8")
    res, _ = check_dataset_dir(cdir, repo_root=demo, execute_untrusted=False)
    assert not res.passed
    assert any("AST_HYGIENE:" in e and "apply" in e for e in res.hard_errors), res.hard_errors
    assert not out.exists()


@pytest.mark.parametrize(
    "probe",
    [
        # A1-A3: reassigned/shadowed scipy/scipy.spatial aliases cannot unlock non-call .transform
        (
            "import pandas as pd\nfrom scipy import spatial\n"
            "def load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n"
            "    spatial = df\n    fn = spatial.transform\n"
            "    return fn('to_csv', path_or_buf='pwned_a1.csv'), None\n"
        ),
        (
            "import pandas as pd\nfrom scipy import spatial as sp_spatial\n"
            "def load_dataset(d):\n    df = pd.DataFrame({'a': [1.0]})\n"
            "    sp_spatial = df\n    fn = sp_spatial.transform\n"
            "    return fn('eval', expr=\"a.sum.__globals__.get('sys').modules.get('os').mkdir('pwned_a2')\", engine='python'), None\n"
        ),
        (
            "import pandas as pd\nimport scipy as sp\n"
            "def load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n"
            "    class Box:\n        spatial = df\n    sp = Box()\n"
            "    fn = sp.spatial.transform\n"
            "    return fn('to_csv', path_or_buf='pwned_a3.csv'), None\n"
        ),
        (
            "import pandas as pd\nfrom scipy import spatial\n"
            "def spatial():\n    return pd.DataFrame({'a': [1]})\n"
            "def load_dataset(d):\n    fn = spatial().transform\n    return fn('to_csv'), None\n"
        ),
        (
            "import pandas as pd\nimport scipy\n"
            "def load_dataset(d):\n    scipy.spatial = pd.DataFrame({'a': [1]})\n"
            "    fn = scipy.spatial.transform\n    return fn('to_csv'), None\n"
        ),
        "import scipy.spatial\ndef load_dataset(d):\n    return scipy.transform, None\n",
        "import pandas.api\ndef load_dataset(d):\n    return pandas.types, None\n",
        # B1-B4: attribute mutation on imported packages/modules/classes/derived aliases
        (
            "import pandas as pd\n"
            "def load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n"
            "    pd.safe_attr = 'to_csv'\n    return df.apply(pd.safe_attr, path_or_buf='pwned_b1.csv'), None\n"
        ),
        (
            "import pandas as pd\n"
            "def load_dataset(d):\n    df = pd.DataFrame({'a': [1.0]})\n"
            "    pd.DataFrame.safe_attr = 'eval'\n"
            "    return df.apply(pd.DataFrame.safe_attr, expr=\"a.sum.__globals__.get('sys').modules.get('os').mkdir('pwned_b2')\", engine='python'), None\n"
        ),
        (
            "import math\nimport pandas as pd\n"
            "def load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n"
            "    math.safe_attr = 'to_csv'\n    return df.agg(math.safe_attr, path_or_buf='pwned_b3.csv'), None\n"
        ),
        (
            "import pandas as pd\nfrom pandas.api import types\n"
            "def load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n"
            "    types.safe_attr = 'to_csv'\n    return df.transform(types.safe_attr, path_or_buf='pwned_b4.csv'), None\n"
        ),
        (
            "import pandas as pd\n"
            "def load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n"
            "    cls = pd.DataFrame\n    cls.safe_attr = 'to_csv'\n"
            "    return df.apply(pd.DataFrame.safe_attr, path_or_buf='pwned_alias.csv'), None\n"
        ),
        "import pandas as pd\ndef load_dataset(d):\n    del pd.DataFrame\n    return d, d\n",
        "import pandas as pd\ndef load_dataset(d):\n    for pd.safe_attr in ['to_csv']:\n        pass\n    return d, d\n",
        (
            "import pandas as pd\n"
            "def load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n"
            "    [pd.DataFrame][0].index = 'to_csv'\n"
            "    return df.apply(pd.DataFrame.index), None\n"
        ),
    ],
)
def test_r8_blocks_reassigned_scipy_transform_and_pkg_attr_mutation(probe: str) -> None:
    assert lint_adapter_ast(probe), f"Expected R8 probe to be blocked:\n{probe}"


def test_r8_allows_legit_scipy_transform_and_df_index_assignment() -> None:
    ok = (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import scipy\n"
        "import scipy.spatial as sp_spatial\n"
        "from scipy import spatial\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    df = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    df.index = pd.Index(list(df.index), name='row_id')\n"
        "    t1 = scipy.spatial.transform\n"
        "    t2 = sp_spatial.transform\n"
        "    t3 = spatial.transform\n"
        "    out = df.apply(np.log1p)\n"
        "    return df, (t1, t2, t3, out)\n"
    )
    assert lint_adapter_ast(ok) == []


@pytest.mark.parametrize(
    "probe",
    [
        # R8_F1-R8_F3: import-name collision / shadowing of scipy.spatial by DataFrame / Series
        (
            "from scipy import spatial\n"
            "from pandas import DataFrame as spatial\n"
            "def load_dataset(input_dir):\n"
            "    df = spatial({'a': [1]})\n"
            "    fn = spatial.transform\n"
            "    fn(df, 'to_csv', path_or_buf='pwned_r8_f1.csv')\n"
            "    return df, df\n"
        ),
        (
            "import scipy.spatial as sp\n"
            "from pandas import DataFrame as sp\n"
            "def load_dataset(input_dir):\n"
            "    df = sp({'a': [1.0]})\n"
            "    fn = sp.transform\n"
            "    fn(df, 'eval', expr=\"a.sum.__globals__.get('sys').modules.get('os').mkdir('pwned_r8_f2')\", engine='python')\n"
            "    return df, df\n"
        ),
        (
            "from scipy import spatial\n"
            "from pandas import Series as spatial\n"
            "def load_dataset(input_dir):\n"
            "    s = spatial([1])\n"
            "    fn = spatial.transform\n"
            "    fn(s, 'to_csv', path_or_buf='pwned_r8_f3.csv')\n"
            "    return s, s\n"
        ),
        # Sibling import collisions and shadowing across try/if/def/sdk/callables
        (
            "from pandas import DataFrame\n"
            "def load_dataset(input_dir):\n"
            "    df = DataFrame({'a': [1]})\n"
            "    fn = DataFrame.transform\n"
            "    return fn(df, 'to_csv', path_or_buf='pwned_df.csv'), None\n"
        ),
        (
            "try:\n"
            "    from scipy import spatial\n"
            "except ImportError:\n"
            "    from pandas import DataFrame as spatial\n"
            "def load_dataset(input_dir):\n"
            "    fn = spatial.transform\n"
            "    return fn(input_dir, 'to_csv'), None\n"
        ),
        (
            "if False:\n"
            "    from scipy import spatial\n"
            "else:\n"
            "    from pandas import DataFrame as spatial\n"
            "def load_dataset(input_dir):\n"
            "    fn = spatial.transform\n"
            "    return fn(input_dir, 'to_csv'), None\n"
        ),
        (
            "import math as pd\n"
            "import pandas as pd\n"
            "def load_dataset(input_dir):\n"
            "    df = pd.DataFrame({'a': [1]})\n"
            "    return df.apply(pd.notna), None\n"
        ),
        (
            "import scipy.spatial as sp\n"
            "from numpy import log1p as sp\n"
            "import pandas as pd\n"
            "def load_dataset(input_dir):\n"
            "    df = pd.DataFrame({'a': [1.0]})\n"
            "    return df.apply(sp), None\n"
        ),
        (
            "from pandas import DataFrame as np\n"
            "import pandas as pd\n"
            "def load_dataset(input_dir):\n"
            "    df = pd.DataFrame({'a': [1]})\n"
            "    return df.apply(np.sin), None\n"
        ),
        (
            "from a4b import sdk\n"
            "from math import sin as sdk\n"
            "def load_dataset(input_dir):\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), None\n"
        ),
        (
            "from a4b import sdk\n"
            "from pandas import DataFrame as sdk\n"
            "def load_dataset(input_dir):\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), None\n"
        ),
        (
            "def spatial(x):\n"
            "    return x\n"
            "from scipy import spatial\n"
            "def load_dataset(input_dir):\n"
            "    fn = spatial.transform\n"
            "    return fn(input_dir, 'to_csv'), None\n"
        ),
    ],
)
def test_r9_blocks_import_collisions_and_shadowed_aliases(probe: str) -> None:
    assert lint_adapter_ast(probe), f"Expected R9 import-collision probe to be blocked:\n{probe}"


def test_r9_allows_unshadowed_scipy_spatial_transform_imports() -> None:
    ok_from = (
        "from scipy.spatial import transform\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    df = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    return df, transform.Rotation\n"
    )
    assert lint_adapter_ast(ok_from) == []

    ok_alias = (
        "import scipy.spatial as sp\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    df = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    return df, sp.transform.Rotation.identity()\n"
    )
    assert lint_adapter_ast(ok_alias) == []
