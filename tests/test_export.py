import hashlib

import pytest

from mneme.recorded_execution import RecordedExecution

from findingmnemo.export import (_assign_paths, _Function, _Names, _body, _dir_name,
                                 _is_constructor, _is_runtime_function, _lambda_lines, _launch_totals,
                                 _recorded_copy, _short_name)
from findingmnemo.ir import BasicBlock, Function, Loop


class _NoFunctions:
    functions = {}
    runtime = set()


def test_body_nests_blocks_in_loops():
    fn = Function("f", file="k.cpp", blocks=[
        BasicBlock("entry", 3, [("k.cpp", 10)]),
        BasicBlock("outer", 2, [("k.cpp", 11)]),
        BasicBlock("inner", 4, [("k.cpp", 12), ("k.cpp", 13)], [("g", ("k.cpp", 13))]),
        BasicBlock("latch", 1),
        BasicBlock("exit", 1, [("k.cpp", 15)]),
    ], loops=[
        Loop(1, "outer", ["outer", "inner", "latch"]),
        Loop(2, "inner", ["inner"], parent=0),
    ])
    assert _body(_NoFunctions(), fn) == [
        {"block": "entry", "instructions": 3, "lines": [10, 10], "calls": []},
        {"loop": "outer", "depth": 1, "body": [
            {"block": "outer", "instructions": 2, "lines": [11, 11], "calls": []},
            {"loop": "inner", "depth": 2, "body": [
                {"block": "inner", "instructions": 4, "lines": [12, 13], "calls": ["g"]},
            ]},
            {"block": "latch", "instructions": 1, "lines": None, "calls": []},
        ]},
        {"block": "exit", "instructions": 1, "lines": [15, 15], "calls": []},
    ]


def test_short_name_drops_parameters_and_return_type():
    assert _short_name("run(Inputs, SimulationData, int)") == "run"
    assert _short_name("void vecAdd_test<long>(long*, long*, unsigned long)") == "vecAdd_test<long>"
    assert _short_name("ns::Functor::operator()(int) const") == "ns::Functor::operator()"
    assert _short_name("main::'lambda'(double, int)::operator()(double, int) const") \
        == "main::'lambda'(double, int)::operator()"
    assert _short_name("std::ostream& operator<<(std::ostream&, Foo const&)") == "operator<<"
    assert _short_name("main::'lambda'(double, int)::operator()(double, int) const::'lambda'(int)"
                       "::operator()(int) const") \
        == "main::'lambda'(double, int)::operator()(double, int) const::'lambda'(int)::operator()"
    assert _short_name("operator()") == "operator()"
    assert _short_name("main") == "main"


def _fn(kind, display, debug=None, file="app.hip", line=None):
    return _Function(kind, display, display, debug, file, line)


def test_is_constructor():
    assert _is_constructor("RAJA::expt::ValLoc<double, long>::ValLoc(double)")
    assert _is_constructor("Box::Box()")
    assert _is_constructor("ns::Box<int>::Box<float>(float) const")
    assert not _is_constructor("ns::Box<int>::~Box()")
    assert not _is_constructor("ns::f(int)")
    assert not _is_constructor("f(int)")
    assert not _is_constructor("main::'lambda'(int)::operator()(int) const")


def test_dir_name_names_lambdas_by_line():
    outer = _fn("host", "main::'lambda'(double, int)::operator()(double, int) const", line=31)
    inner = _fn("device", "main::'lambda'(double, int)::operator()(double, int) const"
                "::'lambda'(int)::operator()(int) const", "operator()", line=33)
    lines = _lambda_lines([outer, inner])
    assert _dir_name(outer, lines) == "lambda@31"
    assert _dir_name(inner, lines) == "lambda@33"
    # Full DWARF gives host frames demangled names.
    assert _dir_name(_fn("host", "void launch<main::'lambda'(double, int)::operator()(double, int) "
                         "const::'lambda'(int)>(int, main::'lambda'(double, int)::operator()"
                         "(double, int) const::'lambda'(int))"), lines) == "launch[lambda@33]"
    # -gline-tables-only gives clang's own spelling.
    assert _dir_name(_fn("kernel", "void forall<main::'lambda'(int)>(int, main::'lambda'(int))",
                         "forall<(lambda at app.hip:28:13)>"), {}) == "forall[lambda@28]"
    assert _dir_name(_fn("host", "launch<(lambda at other.hip:7:3)>"), {}) \
        == "launch[lambda@other.hip-7]"
    # Without a known body, the lambda keeps its scope.
    assert _dir_name(_fn("kernel", "void forall<main::'lambda'(int)>(int, main::'lambda'(int))"),
                     {}) == "forall[main.lambda]"


def test_dir_name_abbreviates_long_template_arguments():
    name = ("forall_kernel<RAJA::policy::hip::hip_exec<RAJA::iteration_mapping::Direct, "
            "RAJA::hip::IndexGlobal<(RAJA::named_dim)0, 256, 0>, true>, "
            "RAJA::Iterators::numeric_iterator<long, long, long*>, (lambda at app.hip:41:5), long>")
    assert _dir_name(_fn("kernel", name, name), {}) == "forall_kernel[lambda@41]"


def test_runtime_functions_include_clang_headers():
    rocm = "/opt/rocm-6.4.0/lib/llvm/lib/clang/19/include/"
    assert _is_runtime_function("_ZL4fabsd", rocm + "__clang_hip_math.h")
    assert _is_runtime_function("_ZL3absd", rocm + "__clang_hip_cmath.h")
    assert _is_runtime_function("_ZL4sqrtf",
                                "/usr/lib/llvm-19/lib/clang/19.1.0/include/__clang_cuda_math.h")
    assert _is_runtime_function("f", "/opt/rocm/include/hip/amd_detail/amd_device_functions.h")
    assert _is_runtime_function("__ocml_fabs_f64", None)
    # OCML's internal helpers, which the device libraries build without debug info.
    assert _is_runtime_function("__ocmlpriv_epln_f64", None)
    assert not _is_runtime_function("_Z6kernelPd", "/src/app/kernel.hip")
    assert not _is_runtime_function("_Z1fv", "/src/clang/tools/include/f.h")
    assert not _is_runtime_function("_Z1fv", None)


def _sha1(text):
    return hashlib.sha1(text.encode()).hexdigest()


class _Prog:
    def __init__(self, functions, edge_files=(), copies=None):
        self.functions = {(fn.kind, fn.name): fn for fn in functions}
        self.edges = {i: type("Edge", (), {"file": f})() for i, f in enumerate(edge_files)}
        self.launch_paths = []
        self.source_copies = copies or {}


def test_files_are_named_by_their_contents(tmp_path):
    app, util = tmp_path / "app.hip", tmp_path / "util.h"
    app.write_text("int main() {}\n")
    util.write_text("// util\n")
    prog = _Prog([_fn("host", "main", file=str(app), line=1),
                  _fn("host", "init", file=str(tmp_path / "gone.cpp"), line=1),
                  _fn("host", "??", file=None)], [str(util)])
    names = _Names().add(prog)
    file_dirs = names.apply(prog)
    app_sha1 = _sha1(app.read_text())
    assert file_dirs == {
        str(app): f"files/app.hip-{app_sha1[:8]}",
        str(util): f"files/util.h-{_sha1(util.read_text())[:8]}",
        # No contents: the path's hash.
        str(tmp_path / "gone.cpp"): f"files/gone.cpp-{_sha1(str(tmp_path / 'gone.cpp'))[:8]}",
        None: f"files/_unknown-{_sha1('_unknown')[:8]}",
    }
    main = prog.functions[("host", "main")]
    assert main.sha1 == _sha1(f"host\0main\0{app_sha1}")
    assert main.path == f"files/app.hip-{app_sha1[:8]}/main-{main.sha1[:8]}"


def test_recorded_copy_is_hashed(tmp_path):
    app, copy = tmp_path / "app.hip", tmp_path / "copy.hip"
    app.write_text("changed since\n")
    copy.write_text("as recorded\n")
    prog = _Prog([_fn("kernel", "k", file=str(app), line=1)], copies={str(app): str(copy)})
    assert _Names().add(prog).apply(prog)[str(app)].endswith(_sha1("as recorded\n")[:8])


def test_identical_copies_share_a_directory(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    for d in "ab":
        (tmp_path / d / "x.h").write_text("same\n")
    a = _Prog([_fn("device", "g", file=str(tmp_path / "a/x.h"), line=1)])
    b = _Prog([_fn("device", "g", file=str(tmp_path / "b/x.h"), line=1)])
    names = _Names().add(a).add(b)
    names.apply(a)
    names.apply(b)
    assert a.functions[("device", "g")].path == b.functions[("device", "g")].path
    assert names.files == {_sha1("same\n"): {str(tmp_path / "a/x.h"), str(tmp_path / "b/x.h")}}


def test_paths_are_the_same_in_every_program():
    a = _Prog([_Function("host", "_Z1fi", "f(int)", None, "/src/app.hip", 5),
               _Function("host", "_Z1fd", "f(double)", None, "/src/app.hip", 9)])
    b = _Prog([_Function("host", "_Z1fd", "f(double)", None, "/src/app.hip", 9)])
    names = _Names().add(a).add(b)
    names.apply(a)
    names.apply(b)
    assert a.functions[("host", "_Z1fi")].path != a.functions[("host", "_Z1fd")].path
    assert a.functions[("host", "_Z1fd")].path == b.functions[("host", "_Z1fd")].path


def test_hash_prefix_collision_fails():
    fns = [_Function("host", n, n, None, "/src/app.hip", 1, file_sha1="f" * 40) for n in "ab"]
    files = {"f" * 40: {"/src/app.hip"}, "abcdef12" + "0" * 32: {"/x.h"}, "abcdef12" + "1" * 32: {"/y.h"}}
    with pytest.raises(SystemExit, match="same 8 digits"):
        _assign_paths(fns, files)


def test_recorded_copy_is_only_mnemes_copy(tmp_path):
    original, copy = tmp_path / "app.hip", tmp_path / "RecordedSource_app.hip"
    original.write_text("__global__ void k() {}\n")
    text = original.read_text()
    md5 = hashlib.md5(text.encode()).hexdigest()

    def execution(source_copy):
        # Only the source fields; kernel_source() reads nothing else.
        e = RecordedExecution.__new__(RecordedExecution)
        e.source_file, e.source_copy, e.source_md5 = str(original), source_copy, md5
        e.source_line = e.source_end_line = 1
        return e

    # Recorded without --copy-source: kernel_source() reads the original.
    assert execution(None).kernel_source().file == str(original)
    assert _recorded_copy(execution(None)) is None
    # The copy was deleted from the record directory.
    assert _recorded_copy(execution(str(copy))) is None
    copy.write_text(text)
    assert _recorded_copy(execution(str(copy))) == str(copy)


def test_launch_totals_come_from_the_mneme_record():
    assert _launch_totals({"TotalLaunches": 7, "TotalTimeNs": 31160, "TimingSource": "profiler"}) \
        == {"launch_count": 7, "gpu_time_ns": 31160}
    # Recorded without MNEME_KERNEL_TIMING, or by a Mneme that did not count launches.
    assert _launch_totals({"TotalLaunches": 7}) == {"launch_count": 7, "gpu_time_ns": None}
    assert _launch_totals({}) == {"launch_count": None, "gpu_time_ns": None}
