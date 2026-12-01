"""Build the hierarchical program database from FindingMnemo run directories.

A run directory holds ``run.json`` (what was executed), ``record-db/`` (the
Mneme recording) and ``stacks/`` (launch stacks from the shim). The database is
a directory tree that mirrors the program hierarchy, so it can be browsed with
``ls``, ``tree`` and ``jq``::

    <db>/index.json, graph.json
    <db>/<program>/program.json, launches.json, graph.json
    <db>/<program>/files/<source file>/<function>/function.json, ir.ll, ...

Paths in the database are relative to it. Source files are named by their
directory (``files/<source file>-<hash>``), which holds a copy of the file;
only ``file.json`` keeps the file's original paths. Mneme records and snapshots are
relative to the program's ``run_dir``. Each program's ``graph.json`` is its
part of the database's, with the same node ids.

HIP runtime helpers (``__ockl_*``, ``__hip_get_*``, ...) and functions from
clang's own headers (``__clang_hip_math.h``, ...) are left out.
"""

import datetime
import glob
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field, replace
from typing import Dict, Iterable, List, Optional, Tuple

from mneme.recorded_execution import RecordedExecution

from . import ir, isa, preprocess, stacks

FORMAT = "findingmnemo-db/2"


@dataclass
class _Kernel:
    code: isa.KernelCode
    record: Optional[dict] = None
    record_path: Optional[str] = None
    module_ir: Optional[str] = None


@dataclass
class _Function:
    # host, kernel or device.
    kind: str
    # Linkage name.
    name: str
    display_name: str
    # Name from the debug info, which clang writes the same way for host and
    # device code, e.g. ``forall<(lambda at app.cpp:28:13)>``.
    debug_name: Optional[str]
    file: Optional[str]
    line: Optional[int]
    end_line: Optional[int] = None
    ir_fn: Optional[ir.Function] = None
    kernel: Optional[_Kernel] = None
    # The compile the debug info says the function came from, if it recorded
    # its command.
    unit: Optional[preprocess.CompileUnit] = None
    # Directory relative to the program directory, assigned before writing.
    path: str = ""
    sha1: str = ""
    file_sha1: str = ""


@dataclass
class _Edge:
    caller: _Function
    callee: _Function
    # 'stack' for host calls observed on the way to a launch, 'launch' for a
    # host function launching a kernel, and 'ir' for static device calls.
    origin: str
    file: Optional[str]
    line: Optional[int]
    # Kernel launches that went through a dynamic edge; None for static edges.
    launches: Optional[int]


_RUNTIME_PREFIXES = ("__ockl_", "__ocml_", "__ocmlpriv_", "__hip_", "_ZN24__hip_builtin", "_ZN25__hip_builtin",
                     "_ZL21__hip_", "_ZL22__hip_")
# Clang's own headers, such as __clang_hip_math.h, in <llvm>/lib/clang/19/include.
_COMPILER_HEADERS = re.compile(r"/clang/\d[^/]*/include/")


def _is_runtime_function(name: str, file: Optional[str]) -> bool:
    if name.startswith(_RUNTIME_PREFIXES):
        return True
    if not file:
        return False
    return ("/include/hip/" in file or bool(_COMPILER_HEADERS.search(file))
            or os.path.basename(file).startswith("__clang_"))


def _demangle(symbols: List[str], llvm_bin: str) -> Dict[str, str]:
    out = subprocess.run([f"{llvm_bin}/llvm-cxxfilt"], input="\n".join(symbols),
                         capture_output=True, text=True, check=True).stdout.splitlines()
    return dict(zip(symbols, out))


def _load_records(record_dir: str) -> List[Tuple[str, dict]]:
    records = []
    for path in sorted(glob.glob(os.path.join(record_dir, "*.json"))):
        with open(path) as f:
            record = json.load(f)
        if "KernelName" in record:
            records.append((path, record))
    return records


class _Program:
    """One run directory, joined into functions and call edges."""

    def __init__(self, run_dir: str, llvm_bin: str):
        self.run_dir = run_dir
        with open(os.path.join(run_dir, "run.json")) as f:
            self.run = json.load(f)
        self.functions: Dict[Tuple[str, str], _Function] = {}
        self.edges: Dict[tuple, _Edge] = {}
        # Source file -> the copy that `mneme record --copy-source` made of it.
        self.source_copies: Dict[str, str] = {}
        # Device views of source files, by compile unit.
        self.unit_views: Dict[tuple, Dict[str, preprocess.FileView]] = {}
        self.llvm_bin = llvm_bin
        self.dir = ""

        record_dir = os.path.join(run_dir, "record-db")
        records = _load_records(record_dir)
        self.launch_paths = stacks.load_launch_paths(os.path.join(run_dir, "stacks"), llvm_bin)
        kernel_names = sorted({r["KernelName"] for _, r in records}
                              | {p.kernel for p in self.launch_paths})
        self.gpu_arch, self.code = isa.disassemble_kernels(self.run["executable"], kernel_names,
                                                           llvm_bin)
        host_names = sorted({f.function for p in self.launch_paths for f in p.frames})
        self.demangled = _demangle(kernel_names + host_names, llvm_bin)

        for path, record in records:
            self._add_recorded_kernel(record, path, record_dir, llvm_bin)
        for launch in self.launch_paths:
            self._add_launch(launch)

        self.runtime = {fn.name for fn in self.functions.values()
                        if _is_runtime_function(fn.name, fn.file)}
        self.functions = {key: fn for key, fn in self.functions.items() if key[1] not in self.runtime}
        self.edges = {key: e for key, e in self.edges.items()
                      if e.caller.name not in self.runtime and e.callee.name not in self.runtime}

    @property
    def name(self) -> str:
        return self.run.get("name") or os.path.basename(self.run["executable"])

    def function(self, kind: str, name: str, display_name=None, debug_name=None,
                 file=None, line=None) -> _Function:
        key = (kind, name)
        if key not in self.functions:
            self.functions[key] = _Function(kind, name, display_name or name, debug_name,
                                            os.path.normpath(file) if file else None, line)
        return self.functions[key]

    def add_edge(self, caller: _Function, callee: _Function, origin: str,
                 file=None, line=None, launches=None):
        file = os.path.normpath(file) if file else None
        key = (caller.kind, caller.name, callee.kind, callee.name, origin, file, line)
        edge = self.edges.get(key)
        if edge is None:
            self.edges[key] = _Edge(caller, callee, origin, file, line, launches)
        elif launches is not None:
            edge.launches += launches

    def kernel_code(self, kernel: str, units: Iterable[str] = ()) -> isa.KernelCode:
        """The kernel's code, from the code object of one of ``units`` if its
        translation units compiled it differently."""
        codes = self.code.get(kernel, [])
        code = isa.choose(codes, units)
        if code is None:
            print(f"findingmnemo export: no ISA for {self.demangled.get(kernel, kernel)}: "
                  f"{len(codes)} translation units compiled it differently, and none is the "
                  f"one Mneme recorded", file=sys.stderr)
            return isa.KernelCode(None, codes[0].name, codes[0].file, codes[0].line)
        return code

    def _add_recorded_kernel(self, record: dict, record_path: str, record_dir: str,
                             llvm_bin: str):
        ir_texts, parsed, units, unit_files = [], {}, {}, []
        for module in record["Modules"]:
            text, functions = ir.analyze_bitcode(os.path.join(record_dir, module), llvm_bin)
            ir_texts.append(text)
            parsed.update(functions)
            # A module linked from several files, as in a HIP -fgpu-rdc build,
            # has a compile unit for each.
            module_units = {unit.id: unit for unit in preprocess.compile_units(text)}
            for fn in functions.values():
                units[fn.name] = module_units.get(fn.unit_id)
            unit_files += ir.compile_unit_files(text)

        name = record["KernelName"]
        self.demangled.update(_demangle([f for f in parsed if f not in self.demangled], llvm_bin))
        for fn in parsed.values():
            kind = "kernel" if fn.name == name else "device"
            node = self.function(kind, fn.name, self.demangled[fn.name], fn.display_name,
                                 fn.file, fn.line)
            # Device functions shared by several kernels appear in each module.
            if node.ir_fn is None:
                node.ir_fn = fn
                node.unit = units[fn.name]
        for fn in parsed.values():
            caller = self.functions[("kernel" if fn.name == name else "device", fn.name)]
            for callee_name, site in fn.calls:
                callee = (self.functions.get(("device", callee_name))
                          or self.functions.get(("kernel", callee_name)))
                if callee:
                    self.add_edge(caller, callee, "ir", *(site or (None, None)))

        code = self.kernel_code(name, unit_files)
        kernel = self.function("kernel", name, record["DemangledName"], code.name,
                               record.get("SourceFile") or code.file, record.get("SourceLine"))
        if record.get("SourceLine"):
            kernel.line = record["SourceLine"]
        copy = _recorded_copy(RecordedExecution.from_json(record_path))
        if copy:
            self.source_copies[kernel.file] = copy
        kernel.kernel = _Kernel(code, record, record_path, "\n".join(ir_texts))

    def build_views(self) -> None:
        """Preprocess each compile unit once for the files its functions are in."""
        wanted: Dict[tuple, Tuple[preprocess.CompileUnit, set]] = {}
        for fn in self.functions.values():
            if fn.unit and fn.file:
                wanted.setdefault(fn.unit.key, (fn.unit, set()))[1].add(fn.file)
        for key, (unit, files) in wanted.items():
            try:
                self.unit_views[key] = preprocess.preprocess(unit, files)
            except preprocess.PreprocessError as e:
                raise SystemExit(f"findingmnemo export: {e}")
        # Code inlined from other files is checked as well, against the views
        # of its function's compile, which inlined it.
        for fn in self.functions.values():
            if not fn.unit:
                continue
            for path, view in self.unit_views.get(fn.unit.key, {}).items():
                line = view.contradiction(n for block in fn.ir_fn.blocks
                                          for file, n in block.lines
                                          if os.path.normpath(file) == path)
                if line:
                    raise SystemExit(
                        f"findingmnemo export: the device source view of {path} is wrong: "
                        f"the debug info puts code of {fn.display_name} on line {line}, "
                        f"which the preprocessed file does not compile")

    def view(self, fn: "_Function") -> Tuple[preprocess.CompileUnit, preprocess.FileView]:
        """The device view of the function's file in the compile it came from."""
        if not fn.unit:
            raise SystemExit(f"findingmnemo export: the debug info of {fn.display_name} has no "
                             f"compile command; build with -grecord-command-line")
        views = self.unit_views[fn.unit.key]
        if fn.file not in views:
            raise SystemExit(f"findingmnemo export: {fn.file}, the file of {fn.display_name}, is "
                             f"not part of its recorded device compile")
        return fn.unit, views[fn.file]

    def ref(self, path: str) -> str:
        """A path in the program directory, relative to the database."""
        return posixpath.join(self.dir, path)

    def function_id(self, fn: "_Function") -> str:
        """The function's directory relative to the database, also its node id."""
        return self.ref(fn.path)

    def file_ref(self, path: Optional[str]) -> Optional[str]:
        """The file's directory, relative to the database."""
        file_dir = self.file_dirs.get(os.path.normpath(path)) if path else None
        return self.ref(file_dir) if file_dir else None

    def record_ref(self, path: str) -> str:
        """A path in the recording, relative to the run directory."""
        return os.path.relpath(path, self.run_dir)

    def file_view(self, path: Optional[str]) -> Optional[preprocess.FileView]:
        """A device view of the file, if one was built; it holds the whole file
        as the export read it after checking it against the debug info."""
        return next((views[path] for views in self.unit_views.values() if path in views), None)

    def _add_launch(self, launch: stacks.LaunchPath):
        known = self.functions.get(("kernel", launch.kernel))
        code = known.kernel.code if known and known.kernel else self.kernel_code(launch.kernel)
        kernel = self.function("kernel", launch.kernel, self.demangled[launch.kernel], code.name,
                               code.file)
        if kernel.kernel is None:
            # Launched but not recorded by Mneme, e.g. from a library not built for Mneme.
            kernel.kernel = _Kernel(code)
        frames = [self.function("host", f.function, self.demangled[f.function],
                                self.demangled[f.function], f.file, f.start_line)
                  for f in launch.frames]
        for i in range(len(frames) - 1):
            site = launch.frames[i]
            self.add_edge(frames[i], frames[i + 1], "stack", site.file, site.line, launch.count)
        if frames:
            site = launch.frames[-1]
            self.add_edge(frames[-1], kernel, "launch", site.file, site.line, launch.count)


_OPERATOR = re.compile(r"operator(\(\)|<<=?|>>=?|<=>|<=?|>=?|->\*?)")
_BRACKETS = {"<": 1, "(": 1, "{": 1, ">": -1, ")": -1, "}": -1}
# A device lambda's call operator, as demangled: main::'lambda'(int)::operator().
_LAMBDA_CALL = re.compile(r"'lambda\d*'\([^()]*\)::operator\(\)$")
# A lambda in a debug-info name: forall<(lambda at app.cpp:28:13)>.
_DEBUG_LAMBDA = re.compile(r"\(lambda at ([^():]+):(\d+):\d+\)")
_DEMANGLED_LAMBDA = re.compile(r"'lambda(\d*)'\([^()]*\)")
_LONG_NAME = 80


def _depths(name: str) -> List[int]:
    """Bracket depth before each character, ignoring brackets in operator names."""
    masked = _OPERATOR.sub(lambda m: "x" * len(m.group(0)), name)
    depths, depth = [], 0
    for c in masked:
        depths.append(depth)
        depth += _BRACKETS.get(c, 0)
    return depths


def _short_name(name: str) -> str:
    """Drop the parameter list and return type from a demangled name."""
    name = re.sub(r"(\s+(const|volatile|&|&&))+$", "", name)
    depths = _depths(name)
    if name.endswith(")") and not name.endswith("operator()"):
        start = max((i for i, c in enumerate(name) if c == "(" and depths[i] == 0), default=0)
        name = name[:start] or name
        depths = depths[:len(name)]
    # The space before a qualifier inside a nested name, as in
    # main::'lambda'(int)::operator()(int) const::'lambda'(), is not the end of
    # a return type.
    start = max((i + 1 for i, c in enumerate(name) if c == " " and depths[i] == 0
                 and not name.startswith(("const", "volatile"), i + 1)), default=0)
    return name[start:] or name


def _is_constructor(name: str) -> bool:
    """Whether a demangled name, such as ns::Box<int>::Box(int), is a constructor's."""
    short = _short_name(name)
    depths = _depths(short)
    seps = [i for i in range(len(short) - 1) if short.startswith("::", i) and depths[i] == 0]
    if not seps:
        return False
    own = short[seps[-1] + 2:].split("<")[0]
    scope = short[seps[-2] + 2 if len(seps) > 1 else 0:seps[-1]].split("<")[0]
    return bool(own) and own == scope


def _abbreviate_templates(name: str) -> str:
    """Replace template arguments with the lambdas among them, or "..."."""
    depths = _depths(name)
    out, start = [], None
    for i, c in enumerate(name):
        if c == "<" and depths[i] == 0:
            start = i
        elif c == ">" and depths[i] == 1 and start is not None:
            lambdas = re.findall(r"lambda@[\w.+-]+", name[start:i])
            out.append("<" + (",".join(lambdas) or "...") + ">")
            start = None
        elif start is None:
            out.append(c)
    return "".join(out)


def _lambda_lines(functions) -> Dict[str, int]:
    """Map each lambda's demangled closure type to the line of its body."""
    lines = {}
    for fn in functions:
        short = _short_name(fn.display_name)
        if fn.line and _LAMBDA_CALL.search(short):
            lines[short[:-len("::operator()")]] = fn.line
    return lines


def _dir_name(fn: _Function, lambda_lines: Dict[str, int]) -> str:
    """A readable directory name; lambdas become lambda@<line>."""
    if fn.line and _LAMBDA_CALL.search(_short_name(fn.display_name)):
        return f"lambda@{fn.line}"
    own_file = os.path.basename(fn.file or "")

    def lambda_at(m):
        file = os.path.basename(m.group(1))
        return f"lambda@{m.group(2)}" if file == own_file else f"lambda@{file}-{m.group(2)}"

    name = _short_name(fn.debug_name or fn.display_name)
    # Nested lambdas' closure types contain their parents', so replace them first.
    for closure in sorted(lambda_lines, key=len, reverse=True):
        name = name.replace(closure, f"lambda@{lambda_lines[closure]}")
    name = _DEMANGLED_LAMBDA.sub(r"lambda\1", _DEBUG_LAMBDA.sub(lambda_at, name))
    if len(name) > _LONG_NAME:
        name = _abbreviate_templates(name)
    return _safe_name(name)


def _safe_name(name: str) -> str:
    """Make a name usable as a directory name on any file system."""
    name = name.replace("::", ".").replace("<", "[").replace(">", "]").replace(", ", ",")
    name = re.sub(r"[^A-Za-z0-9._+@,()\[\]-]+", "_", name).rstrip("_")[:120]
    return name if name and not name.startswith(".") else "_" + name


def _unique(path: str, used: set) -> str:
    candidate, n = path, 1
    while candidate in used:
        n += 1
        candidate = f"{path}~{n}"
    used.add(candidate)
    return candidate


def _sha1(data) -> str:
    return hashlib.sha1(data if isinstance(data, bytes) else data.encode()).hexdigest()


_UNKNOWN = "_unknown"


def _recorded_copy(execution: RecordedExecution) -> Optional[str]:
    """The copy `mneme record --copy-source` made of the kernel's file, if it
    is usable. kernel_source() falls back to the original file when there is
    no copy or the copy is missing or changed; that file is read at export
    like any other, rather than counted as recorded."""
    source = execution.kernel_source()
    if source and execution.source_copy and source.file == execution.source_copy:
        return source.file
    return None


def _referenced_files(prog: _Program) -> set:
    """Files named by call sites and launch call paths."""
    files = {e.file for e in prog.edges.values()}
    files.update(f.file for p in prog.launch_paths for f in p.frames)
    return {os.path.normpath(f) for f in files if f}


def _stored_source(prog: _Program, path: str) -> Optional[str]:
    """The file whose bytes the database stores for ``path``: Mneme's copy,
    else the original file, if it can be read."""
    if path in prog.source_copies:
        return prog.source_copies[path]
    if os.path.isabs(path) and os.path.isfile(path):
        return path
    return None


def _check_prefixes(entries: Iterable[Tuple[str, str]], where: str) -> None:
    """Fail if two different hashes in one directory share their first 8 digits."""
    seen: Dict[str, Tuple[str, str]] = {}
    for sha1, name in entries:
        other = seen.setdefault(sha1[:8], (sha1, name))
        if other[0] != sha1:
            raise SystemExit(f"findingmnemo export: {other[1]} and {name} in {where} have hashes "
                             f"that start with the same 8 digits")


def _assign_paths(functions: Iterable[_Function], files: Dict[str, set]) -> Dict[str, str]:
    """Name each file's directory, by file SHA-1, and set each function's
    path and SHA-1. ``files`` maps a file SHA-1 to the paths with it."""
    dirs = {}
    for sha1, paths in files.items():
        named = sorted(p for p in paths if p)
        base = os.path.basename(named[0]) if named else _UNKNOWN
        dirs[sha1] = f"files/{_safe_name(base)}-{sha1[:8]}"
    _check_prefixes(((sha1, d) for sha1, d in dirs.items()), "files")
    order = sorted(functions, key=lambda f: (f.file or "", f.line or 0, f.name))
    lambda_lines = _lambda_lines(order)
    by_dir: Dict[str, list] = {}
    for fn in order:
        fn.sha1 = _sha1(f"{fn.kind}\0{fn.name}\0{fn.file_sha1}")
        fn.path = f"{dirs[fn.file_sha1]}/{_dir_name(fn, lambda_lines)}-{fn.sha1[:8]}"
        by_dir.setdefault(dirs[fn.file_sha1], []).append((fn.sha1, fn.path))
    for d, entries in by_dir.items():
        _check_prefixes(entries, d)
    return dirs


class _Names:
    """Function and file directories, shared by the programs of a database.

    A file is identified by the SHA-1 of the bytes the database stores for it,
    so identical copies of a file share a directory; a file with no stored
    bytes by the SHA-1 of its path. A function is identified by its kind,
    symbol and file SHA-1."""

    def __init__(self):
        self.functions: Dict[tuple, _Function] = {}
        # File SHA-1 -> its original paths.
        self.files: Dict[str, set] = {}
        self.dirs: Optional[Dict[str, str]] = None
        self._stored: Dict[str, str] = {}

    def _file_sha1(self, prog: _Program, path: Optional[str]) -> str:
        if path is None:
            return _sha1(_UNKNOWN)
        source = _stored_source(prog, path)
        if source is None:
            return _sha1(path)
        if source not in self._stored:
            with open(source, "rb") as f:
                self._stored[source] = _sha1(f.read())
        return self._stored[source]

    def _file_hashes(self, prog: _Program) -> Dict[Optional[str], str]:
        paths = {fn.file for fn in prog.functions.values()} | _referenced_files(prog)
        return {path: self._file_sha1(prog, path) for path in paths}

    def add(self, prog) -> "_Names":
        hashes = self._file_hashes(prog)
        for path, sha1 in hashes.items():
            self.files.setdefault(sha1, set()).add(path)
        for fn in prog.functions.values():
            sha1 = hashes[fn.file]
            known = self.functions.setdefault(
                (fn.kind, fn.name, sha1),
                replace(fn, ir_fn=None, kernel=None, unit=None, file_sha1=sha1))
            if known.line is None:
                known.line = fn.line
        return self

    def apply(self, prog) -> Dict[Optional[str], str]:
        """Set the program's function paths; return the directories of its
        files, by path, and set ``prog.file_sha1``."""
        if self.dirs is None:
            self.dirs = _assign_paths(self.functions.values(), self.files)
        prog.file_sha1 = self._file_hashes(prog)
        for path, sha1 in prog.file_sha1.items():
            if sha1 not in self.dirs:
                raise SystemExit(f"findingmnemo export: {path} changed during the export")
        for fn in prog.functions.values():
            known = self.functions[(fn.kind, fn.name, prog.file_sha1[fn.file])]
            fn.path, fn.sha1, fn.file_sha1 = known.path, known.sha1, known.file_sha1
        return {path: self.dirs[sha1] for path, sha1 in prog.file_sha1.items()}


def _last_line(fn: ir.Function) -> Optional[int]:
    """The last line of the function that generated code, as Mneme finds it
    for kernels. The recorded IR is not inlined, so every location in the
    function's file belongs to the function itself."""
    lines = [ln for b in fn.blocks for f, ln in b.lines if f == fn.file]
    return max(lines + [fn.line]) if fn.line else None


def _lines(block: ir.BasicBlock, file: Optional[str]) -> Optional[List[int]]:
    own = [ln for f, ln in block.lines if f == file] or [ln for _, ln in block.lines]
    return [min(own), max(own)] if own else None


def _body(prog: _Program, fn: ir.Function) -> list:
    """Nest the function's basic blocks in its loops, in IR order."""
    loops = [{"loop": loop.header, "depth": loop.depth, "body": []} for loop in fn.loops]
    placed, top = set(), []
    for block in fn.blocks:
        # print<loops> lists outer loops before inner ones.
        containing = [i for i, loop in enumerate(fn.loops) if block.label in loop.blocks]
        for i in containing:
            if i not in placed:
                parent = fn.loops[i].parent
                (loops[parent]["body"] if parent is not None else top).append(loops[i])
                placed.add(i)
        calls = [_display(prog, c) for c in dict.fromkeys(block.callees)
                 if c not in prog.runtime and not _is_runtime_function(c, None)]
        entry = {"block": block.label, "instructions": block.instructions,
                 "lines": _lines(block, fn.file), "calls": calls}
        (loops[containing[-1]]["body"] if containing else top).append(entry)
    return top


def _display(prog: _Program, name: str) -> str:
    fn = prog.functions.get(("device", name)) or prog.functions.get(("kernel", name))
    return fn.display_name if fn else name


def _site(prog: _Program, edge: _Edge, other: _Function) -> dict:
    site = {"function": other.display_name, "function_id": prog.function_id(other),
            "file": prog.file_ref(edge.file), "line": edge.line or None}
    # Only dynamic edges count launches.
    if edge.launches is not None:
        site["launch_count"] = edge.launches
    return site


def _dumps(value, indent: int = 0) -> str:
    """Indented JSON that keeps lists of scalars, such as grid sizes, on one line."""
    pad = "  " * indent
    if isinstance(value, dict) and value:
        items = [f"{pad}  {json.dumps(k)}: {_dumps(v, indent + 1)}" for k, v in value.items()]
        return "{\n" + ",\n".join(items) + f"\n{pad}}}"
    if isinstance(value, list) and any(isinstance(v, (dict, list)) for v in value):
        items = [f"{pad}  {_dumps(v, indent + 1)}" for v in value]
        return "[\n" + ",\n".join(items) + f"\n{pad}]"
    return json.dumps(value)


def _write_json(path: str, data) -> None:
    with open(path, "w") as f:
        f.write(_dumps(data) + "\n")


def _write_text(path: str, text: Optional[str]) -> None:
    if text:
        with open(path, "w") as f:
            f.write(text)


def _source_name(file: Optional[str]) -> str:
    return "source" + (os.path.splitext(file or "")[1] or ".txt")


def _function_source(prog: _Program, fn: _Function) -> Tuple[Optional[str], dict]:
    """The function's source as the device compiled it, updating its end line.

    Directives and lines removed by conditional compilation are blank, so line
    numbers from the debug info still apply. Only device code Mneme recorded
    has a source, and only if it was written, not made by the compiler.
    """
    if not fn.ir_fn:
        return None, {}
    if fn.ir_fn.artificial:
        return None, {"source_arch": None, "compiler_generated": True}
    if not fn.file or not fn.line:
        raise SystemExit(f"findingmnemo export: the debug info has no source location for "
                         f"{fn.display_name}")
    unit, view = prog.view(fn)
    # The IR Mneme records keeps only line tables, even from a -g build, so it
    # has no closure class to tell a lambda by, but the demangled name does.
    is_lambda = fn.ir_fn.is_lambda or bool(_LAMBDA_CALL.search(_short_name(fn.display_name)))
    start = view.function_start(fn.line, fn.ir_fn.display_name or "", is_lambda)
    if start is None:
        what = "exactly one lambda" if is_lambda else "its name"
        raise SystemExit(f"findingmnemo export: cannot find where {fn.display_name} begins: "
                         f"line {fn.line} of {fn.file} does not have {what}")
    line, column = start
    # A constructor also runs the default member initializers, whose code has
    # the lines of the class's members, so code after its closing brace does
    # not mean the end is wrong.
    last = None if _is_constructor(fn.display_name) else _last_line(fn.ir_fn)
    end = view.function_end(line, last, column)
    if not end:
        raise SystemExit(f"findingmnemo export: cannot find the closing brace of "
                         f"{fn.display_name}, which starts on line {fn.line} of {fn.file}")
    fn.end_line = end
    return view.text(fn.line, end), {"source_arch": unit.arch, "compiler_generated": False}


def _launch_totals(record: dict) -> dict:
    """The kernel's launch count and summed GPU time over the whole run, from
    the Mneme record, or None. Older Mneme versions write neither, and Mneme
    writes the time only when recording with MNEME_KERNEL_TIMING."""
    return {"launch_count": record.get("TotalLaunches"), "gpu_time_ns": record.get("TotalTimeNs")}


# The keys of function.json for each kind, after kind, label, symbol, sha1,
# file and line. All are written, None or [] when unknown or empty.
_KIND_KEYS = {
    "host": ("calls", "called_by", "launches"),
    "device": ("end_line", "source_arch", "compiler_generated", "calls", "called_by", "body"),
    "kernel": ("end_line", "source_arch", "compiler_generated", "isa_instructions", "static_hash",
               "mneme_record", "launch_count", "gpu_time_ns", "calls", "launched_by", "body"),
}
_SITE_LISTS = ("calls", "launches", "called_by", "launched_by")


def _write_function(prog: _Program, fn: _Function, source: Optional[str], source_info: dict,
                    out: str) -> None:
    fn_dir = os.path.join(out, fn.path)
    os.makedirs(fn_dir, exist_ok=True)
    k = fn.kernel
    data = {"kind": fn.kind, "label": fn.display_name, "symbol": fn.name, "sha1": fn.sha1,
            "file": prog.ref(posixpath.dirname(fn.path)), "line": fn.line}
    values = {"end_line": fn.end_line, **source_info}
    if k:
        values["isa_instructions"] = k.code.instructions
        if k.record:
            values["static_hash"] = str(k.record["StaticHash"])
            values["mneme_record"] = prog.record_ref(k.record_path)
            values.update(_launch_totals(k.record))

    out_edges = [e for e in prog.edges.values() if e.caller is fn]
    in_edges = [e for e in prog.edges.values() if e.callee is fn]
    for key, edges, other in (("calls", [e for e in out_edges if e.origin != "launch"], "callee"),
                              ("launches", [e for e in out_edges if e.origin == "launch"], "callee"),
                              ("called_by", [e for e in in_edges if e.origin != "launch"], "caller"),
                              ("launched_by", [e for e in in_edges if e.origin == "launch"], "caller")):
        values[key] = [_site(prog, e, getattr(e, other)) for e in edges]
    if fn.ir_fn:
        values["body"] = _body(prog, fn.ir_fn)
    for key in _KIND_KEYS[fn.kind]:
        data[key] = values.get(key, [] if key in _SITE_LISTS else None)
    for key in _SITE_LISTS:
        if values[key] and key not in data:
            raise SystemExit(f"findingmnemo export: {fn.display_name}, a {fn.kind} function, "
                             f"has {key}")
    _write_json(os.path.join(fn_dir, "function.json"), data)

    if fn.ir_fn:
        _write_text(os.path.join(fn_dir, "ir.ll"), fn.ir_fn.text)
    _write_text(os.path.join(fn_dir, _source_name(fn.file)), source)
    if k:
        _write_text(os.path.join(fn_dir, "module.ll"), k.module_ir)
        _write_text(os.path.join(fn_dir, "isa.s"), k.code.isa)
        if k.record and k.record.get("instances"):
            record_dir = os.path.dirname(k.record_path)
            _write_json(os.path.join(fn_dir, "instances.json"), [{
                "dynamic_hash": dyn_hash,
                "grid": [inst["GridDims"][d] for d in "xyz"],
                "block": [inst["BlockDims"][d] for d in "xyz"],
                "shared_mem": inst["SharedMem"],
                "launch_count": inst["Occurrences"],
                "prologue": prog.record_ref(os.path.join(record_dir, inst["Prologue"])),
                "epilogue": prog.record_ref(os.path.join(record_dir, inst["Epilogue"])),
            } for dyn_hash, inst in k.record["instances"].items()])


def _merge_edges(prog: _Program) -> None:
    """Merge edges whose call sites are in identical copies of a file."""
    merged: Dict[tuple, _Edge] = {}
    for e in prog.edges.values():
        key = (e.caller.kind, e.caller.name, e.callee.kind, e.callee.name, e.origin,
               prog.file_ref(e.file), e.line)
        if key not in merged:
            merged[key] = e
        elif e.launches is not None:
            merged[key] = replace(merged[key], launches=merged[key].launches + e.launches)
    prog.edges = merged


def _write_program(prog: _Program, out: str, names: Optional[_Names] = None) -> None:
    names = names or _Names().add(prog)
    # Source file -> its directory, and file directory -> its copy of the
    # file, both relative to the program directory.
    file_dirs = prog.file_dirs = names.apply(prog)
    _merge_edges(prog)
    prog.file_sources = {}
    prog.build_views()
    sources = {key: _function_source(prog, fn) for key, fn in prog.functions.items()}
    for fn in prog.functions.values():
        # A kernel Mneme did not record has only its first instruction's line.
        if fn.line is None and fn.kernel and fn.kernel.code.line:
            fn.line = fn.kernel.code.line
    os.makedirs(out)
    kernels = sorted((f for f in prog.functions.values() if f.kind == "kernel"), key=lambda f: f.path)
    _write_json(os.path.join(out, "program.json"), {
        "name": prog.name,
        "executable": prog.run["executable"],
        "arguments": prog.run["arguments"],
        "hostname": prog.run.get("hostname"),
        "recorded_at": prog.run.get("recorded_at"),
        "gpu_arch": prog.gpu_arch,
        "run_dir": prog.run_dir,
        "kernels": [prog.function_id(k) for k in kernels],
    })
    _write_json(os.path.join(out, "launches.json"), [{
        "kernel": prog.functions[("kernel", p.kernel)].display_name,
        "function_id": prog.function_id(prog.functions[("kernel", p.kernel)]),
        "grid": list(p.grid),
        "block": list(p.block),
        "shared_mem": p.shared_mem,
        "launch_count": p.count,
        "call_path": [{"function": prog.functions[("host", f.function)].display_name,
                       "function_id": prog.function_id(prog.functions[("host", f.function)]),
                       "file": prog.file_ref(f.file), "line": f.line} for f in p.frames],
    } for p in prog.launch_paths])
    recorded_at = prog.run.get("recorded_at")
    # Identical copies of a file share its directory.
    copies: Dict[str, List[Optional[str]]] = {}
    for path, sha1 in prog.file_sha1.items():
        copies.setdefault(sha1, []).append(path)
    prog.dir_sha1, prog.dir_label = {}, {}
    for sha1, paths in sorted(copies.items()):
        file_dir = names.dirs[sha1]
        prog.dir_sha1[file_dir] = sha1
        os.makedirs(os.path.join(out, file_dir))
        file_info = {"sha1": sha1,
                     "original_path": sorted(p for p in names.files[sha1] if p)}
        named = sorted(p for p in paths if p)
        prog.dir_label[file_dir] = (os.path.basename(file_info["original_path"][0])
                                    if file_info["original_path"] else _UNKNOWN)
        source_rel = f"{file_dir}/{_source_name(named[0] if named else None)}"
        source = os.path.join(out, source_rel)
        copy = next((prog.source_copies[p] for p in named if p in prog.source_copies), None)
        view = next((v for v in map(prog.file_view, named) if v), None)
        original = next((p for p in named if _stored_source(prog, p)), None)
        if copy:
            shutil.copyfile(copy, source)
        elif view:
            # Mneme copies only the file that defines each kernel, so device
            # code elsewhere, such as an application lambda that a library
            # kernel template runs, comes from the file the views were cut from.
            with open(source, "w", newline="") as f:
                f.write("".join(view.lines))
        elif original:
            # Host code, and files only call sites name, have no device view
            # to check the file against, so it may have changed since.
            if recorded_at and (datetime.datetime.fromtimestamp(os.path.getmtime(original))
                                > datetime.datetime.fromisoformat(recorded_at)):
                print(f"findingmnemo export: warning: {original} changed after the recording",
                      file=sys.stderr)
            shutil.copyfile(original, source)
        if copy or view or original:
            with open(source, "rb") as f:
                if _sha1(f.read()) != sha1:
                    raise SystemExit(f"findingmnemo export: {named[0]} changed during the export")
            prog.file_sources[file_dir] = source_rel
        _write_json(os.path.join(out, file_dir, "file.json"), file_info)
    for key, fn in prog.functions.items():
        _write_function(prog, fn, *sources[key], out)


def _graph(prog: _Program, nodes: list, edges: list) -> None:
    """Add the program's hierarchy and call edges to a nodes/edges graph.

    Node ids are paths in the database directory, with ``#`` for loops, blocks
    and instances inside a function directory.
    """
    def node(node_id, kind, label, **attrs):
        nodes.append({"id": node_id, "kind": kind, "label": label, **attrs})

    def edge(source, target, kind, **attrs):
        edges.append({"source": source, "target": target, "kind": kind, **attrs})

    fn_id, file_id = prog.function_id, prog.file_ref

    node(prog.dir, "program", prog.dir, arguments=prog.run["arguments"], gpu_arch=prog.gpu_arch,
         hostname=prog.run.get("hostname"))
    functions = list(prog.functions.values())
    for file_dir in sorted(set(prog.file_dirs.values())):
        source = prog.file_sources.get(file_dir)
        node(prog.ref(file_dir), "source_file", prog.dir_label[file_dir],
             sha1=prog.dir_sha1[file_dir], source=prog.ref(source) if source else None)
        edge(prog.dir, prog.ref(file_dir), "contains")

    for fn in functions:
        attrs = {"symbol": fn.name, "sha1": fn.sha1, "file": prog.ref(posixpath.dirname(fn.path)),
                 "line": fn.line}
        if fn.kind != "host":
            attrs["end_line"] = fn.end_line
        if fn.kind == "kernel":
            attrs["isa_instructions"] = fn.kernel.code.instructions if fn.kernel else None
            attrs.update(_launch_totals(fn.kernel.record if fn.kernel and fn.kernel.record else {}))
        node(fn_id(fn), f"{fn.kind}_function", fn.display_name, **attrs)
        edge(prog.ref(os.path.dirname(fn.path)), fn_id(fn), "contains")

        if fn.kernel and fn.kernel.record:
            for dyn_hash, inst in fn.kernel.record.get("instances", {}).items():
                inst_id = f"{fn_id(fn)}#instance:{dyn_hash}"
                node(inst_id, "kernel_instance", dyn_hash,
                     grid=[inst["GridDims"][d] for d in "xyz"],
                     block=[inst["BlockDims"][d] for d in "xyz"],
                     shared_mem=inst["SharedMem"], launch_count=inst["Occurrences"])
                edge(fn_id(fn), inst_id, "has_instance")

        if not fn.ir_fn:
            continue
        loop_ids = [f"{fn_id(fn)}#loop:{loop.header}" for loop in fn.ir_fn.loops]
        for loop, loop_id in zip(fn.ir_fn.loops, loop_ids):
            node(loop_id, "loop", loop.header, depth=loop.depth)
            edge(loop_ids[loop.parent] if loop.parent is not None else fn_id(fn), loop_id, "contains")
        for block in fn.ir_fn.blocks:
            containing = [i for i, loop in enumerate(fn.ir_fn.loops) if block.label in loop.blocks]
            block_id = f"{fn_id(fn)}#block:{block.label}"
            lines = _lines(block, fn.file) or [None, None]
            node(block_id, "basic_block", block.label, instructions=block.instructions,
                 first_line=lines[0], last_line=lines[1])
            edge(loop_ids[containing[-1]] if containing else fn_id(fn), block_id, "contains")

    for e in prog.edges.values():
        edge(fn_id(e.caller), fn_id(e.callee), "launches" if e.origin == "launch" else "calls",
             origin=e.origin, call_file=file_id(e.file), call_line=e.line, launch_count=e.launches)


def _write_graph(path: str, nodes: list, edges: list) -> None:
    with open(path, "w") as f:
        json.dump({"nodes": nodes, "edges": edges}, f, indent=1)


def _prepare_output(out_dir: str) -> None:
    """Replace a previous database, but never a directory that is not one."""
    if not os.path.exists(out_dir):
        return
    index = os.path.join(out_dir, "index.json")
    try:
        with open(index) as f:
            ours = str(json.load(f).get("format")).startswith("findingmnemo-db/")
    except (OSError, ValueError):
        ours = False
    if ours:
        shutil.rmtree(out_dir)
    elif os.listdir(out_dir):
        raise SystemExit(f"findingmnemo export: {out_dir} exists and is not a FindingMnemo database")


def build(run_dirs: List[str], out_dir: str, llvm_bin: str) -> str:
    """Write the database for ``run_dirs`` to ``out_dir``, one program per run."""
    for run_dir in run_dirs:
        if not os.path.isfile(os.path.join(run_dir, "run.json")):
            raise SystemExit(f"findingmnemo export: {run_dir} is not a run directory (no run.json)")
    # Name directories over all programs, so a path means the same in each.
    run_dirs = [os.path.abspath(d) for d in run_dirs]
    names, prog = _Names(), None
    for run_dir in run_dirs:
        prog = _Program(run_dir, llvm_bin)
        names.add(prog)
    _prepare_output(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    used: set = set()
    nodes, edges, index = [], [], []
    for run_dir in run_dirs:
        if len(run_dirs) > 1:
            prog = _Program(run_dir, llvm_bin)
        prog.dir = _unique(_safe_name(os.path.basename(os.path.normpath(prog.run_dir))), used)
        _write_program(prog, os.path.join(out_dir, prog.dir), names)
        prog_nodes, prog_edges = [], []
        _graph(prog, prog_nodes, prog_edges)
        _write_graph(os.path.join(out_dir, prog.dir, "graph.json"), prog_nodes, prog_edges)
        nodes += prog_nodes
        edges += prog_edges
        index.append({"dir": prog.dir, "name": prog.name, "arguments": prog.run["arguments"],
                      "gpu_arch": prog.gpu_arch})
    _write_graph(os.path.join(out_dir, "graph.json"), nodes, edges)
    _write_json(os.path.join(out_dir, "index.json"), {
        "format": FORMAT,
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "programs": index,
    })
    return out_dir
